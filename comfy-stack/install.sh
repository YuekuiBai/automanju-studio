#!/usr/bin/env bash
# MiniMax H3 本地一键部署（NVIDIA GB10 / DGX Spark，Ubuntu 24.04 aarch64）
# 用法:
#   ./install.sh            # 全量模型（T2V + I2V + R2V，约 66GB）
#   ./install.sh --core     # 仅 T2V/I2V 所需组件（约 45GB，跳过 Ref2VA）
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$ROOT/venv"
PY="$VENV/bin/python"
LOG="$ROOT/logs"
mkdir -p "$LOG" "$ROOT/.cache"

CORE_ONLY=0
[ "${1:-}" = "--core" ] && CORE_ONLY=1

MIRROR="https://mirrors.aliyun.com/pypi/simple"
TORCH_INDEX="https://download.pytorch.org/whl/cu130"
COMFY_TAG="v0.39.2"
NCCL_VER="2.30.7"

say() { printf "\n\033[1;36m==> %s\033[0m\n" "$*"; }
warn() { printf "\033[1;33m[!] %s\033[0m\n" "$*"; }

if [ "$(uname -m)" != "aarch64" ]; then
  warn "当前架构是 $(uname -m)，本脚本按 GB10 (aarch64) 编写，继续可能导致 wheel 不匹配"
fi

# ---------------------------------------------------------------- 1. venv
say "1/8 Python 虚拟环境"
if [ ! -x "$PY" ]; then
  python3 -m venv "$VENV"
fi
"$PY" -m pip install -q --index-url "$MIRROR" --upgrade pip

# ---------------------------------------------------------------- 2. torch
say "2/8 PyTorch cu130 (GB10 sm_121)"
if "$PY" -c "import torch" >/dev/null 2>&1; then
  echo "已安装: $("$PY" -c 'import torch;print(torch.__version__)')"
else
  # 先装好非 CUDA 依赖，避免 pytorch 源上的大包/小包混下过慢
  "$PY" -m pip install -q --index-url "$MIRROR" \
    numpy pillow sympy networkx jinja2 fsspec typing_extensions filelock mpmath MarkupSafe requests

  # download.pytorch.org 上 aarch64 的 NCCL 轮子可能 403，改从 NVIDIA 源取
  if ! "$PY" -m pip show nvidia-nccl-cu13 >/dev/null 2>&1; then
    NCCL_WHL="nvidia_nccl_cu13-${NCCL_VER}-py3-none-manylinux_2_18_aarch64.whl"
    curl -sSL -o "/tmp/$NCCL_WHL" "https://pypi.nvidia.com/nvidia-nccl-cu13/$NCCL_WHL"
    "$PY" -m pip install --no-deps -q "/tmp/$NCCL_WHL"
  fi

  "$PY" -m pip install --index-url "$TORCH_INDEX" torch torchvision torchaudio
fi
"$PY" - <<'PY'
import torch
print("torch", torch.__version__, "cuda", torch.version.cuda, "available", torch.cuda.is_available(),
      "cap", torch.cuda.get_device_capability(0) if torch.cuda.is_available() else None)
PY

# ---------------------------------------------------------------- 3. ComfyUI
say "3/8 ComfyUI $COMFY_TAG（Gitee 镜像）"
if [ ! -f "$ROOT/ComfyUI/main.py" ]; then
  git clone --depth 1 --branch "$COMFY_TAG" https://gitee.com/mirrors/ComfyUI.git "$ROOT/ComfyUI"
fi

# ---------------------------------------------------------------- 4. deps
say "4/8 ComfyUI 依赖 + 工作台后端"
"$PY" -m pip install --index-url "$MIRROR" -q \
  -r "$ROOT/ComfyUI/requirements.txt" fastapi uvicorn python-multipart

# ---------------------------------------------------------------- 5. triton headers
say "5/8 Triton 编译所需的 Python 头文件（无需 root）"
if [ ! -f "$ROOT/.cache/sysroot/usr/include/python3.12/Python.h" ]; then
  ( cd /tmp
    apt-get download libpython3.12-dev python3.12-dev >/dev/null 2>&1 || \
      warn "apt-get download 失败，若 Triton 报 Python.h 缺失请手动安装 python3.12-dev"
    for deb in /tmp/libpython3.12-dev_*.deb /tmp/python3.12-dev_*.deb; do
      [ -f "$deb" ] && dpkg-deb -x "$deb" "$ROOT/.cache/sysroot"
    done
  )
fi

# ---------------------------------------------------------------- 6. models
say "6/8 从 ModelScope 下载 H3 权重"
if [ "$CORE_ONLY" = "1" ]; then
  "$PY" "$ROOT/scripts/download_core.py"
else
  "$PY" "$ROOT/scripts/download_models.py"
fi

# ---------------------------------------------------------------- 7. workflows
say "7/8 生成 fp8 工作流"
"$PY" "$ROOT/scripts/setup_workflows.py"

# ---------------------------------------------------------------- 8. done
chmod +x "$ROOT/start.sh" "$ROOT/stop.sh" "$ROOT/status.sh" 2>/dev/null || true
say "8/8 部署完成"
"$ROOT/status.sh" 2>/dev/null || true
echo
echo "启动: $ROOT/start.sh --browser"
echo "节点画布: http://127.0.0.1:8188   画布工作台: http://127.0.0.1:8100/gw（manju.service）"

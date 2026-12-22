"""全局配置：config.json + 环境变量覆盖，敏感字段对外脱敏。"""
from __future__ import annotations

import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.json"
DATA_DIR = ROOT / "data"
PROJECTS_DIR = DATA_DIR / "projects"

DEFAULTS: dict = {
    "llm": {
        "provider": "local",             # local | deepseek | openai
        # 文本模型可以和生成节点分开部署：默认调用局域网或另一台机器上的 HTTP API
        "base_url": "http://127.0.0.1:8000/v1",
        "api_key": "",
        "model": "Qwen4-35B-A3B",
        "reasoning_effort": "none",      # 仅局域网/自建模型用；关掉思考，直接输出剧本 JSON
        "temperature": 0.85,
        "timeout": 3600,
        "language": "中文",
    },
    "media": {
        # local = 只走本地工作台(8100/gw)；doubao = 只走云端服务(8002)；auto = 先本地失败再回落
        "provider": "local",
        "image_provider": "local",
        "video_provider": "local",
        "local_base_url": "http://127.0.0.1:8100/gw",
        # true = 「本地」后端改为直连 Tela HTTP 服务（serve 常驻模式），默认走 /gw 工作台
        "tela_http": False,
        "tela_base_url": "http://127.0.0.1:8767",
        "tela_api_key": "",
        "tela_image_model": "minimax-h3-image-int4.safetensors",
        "tela_video_model": "minimax-h3-fl2va-int4.safetensors",
        "tela_video_steps": 20,
        "tela_image_size": "",          # 留空按 2K 比例表；可写死如 1152x2048
        "tela_negative_prompt": "",     # 留空用默认负面提示词（仅生图，经 prompt-neg= 传入）
        "local_image_engine": "tela",    # tela | flux3
        "local_video_engine": "tela",    # tela | ltx | seedance(云端)
        "local_video_tier": "fast",
        "image_steps": 6,                # tela H3-Image 是 6 步 PDD 蒸馏，6 步即满血；生图统一最高画质
        "base_url": "http://127.0.0.1:8012",
        "api_key": "",                   # 云端媒体服务 API Key
        "admin_key": "",                 # 可选：读取服务状态用
        "image_model": "doubao-seedream-5.5",
        "video_model": "doubao-seedance-2.0-fast",
        # 可选：由云端服务按其支持的取值处理执行模式
        "execution_mode": "auto",
        "reference_source": "unspecified",  # 可选：声明参考图来源，默认不追加说明
        "duration": 15,
        "ratio": "9:16",
        "min_interval_image": 20,        # 秒，请求最小间隔
        "min_interval_video": 45,
        "max_retries": 3,
        "dry_run": True,                 # True = 本地占位素材，不发真实请求
        "video_timeout": 1200,
    },
    "app": {"host": "127.0.0.1", "port": 8100},
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load() -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))
    if CONFIG_PATH.exists():
        try:
            cfg = _deep_merge(cfg, json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    # 环境变量优先：MJ_LLM_BASE_URL / MJ_LLM_KEY / MJ_MEDIA_URL / MJ_MEDIA_KEY
    env_map = {
        ("llm", "base_url"): "MJ_LLM_BASE_URL",
        ("llm", "api_key"): "MJ_LLM_KEY",
        ("llm", "model"): "MJ_LLM_MODEL",
        ("media", "base_url"): "MJ_MEDIA_URL",
        ("media", "api_key"): "MJ_MEDIA_KEY",
    }
    for (section, key), env in env_map.items():
        if os.getenv(env):
            cfg[section][key] = os.getenv(env)
    return cfg


def save(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def public(cfg: dict) -> dict:
    """给前端看：密钥只回显是否已配置。"""
    out = json.loads(json.dumps(cfg))
    for section in ("llm", "media"):
        key = out.get(section, {}).get("api_key") or ""
        out[section]["api_key"] = ("*" * 8 + key[-4:]) if key else ""
        out[section]["api_key_set"] = bool(key)
    ak = out.get("media", {}).get("admin_key") or ""
    out["media"]["admin_key"] = ("*" * 8 + ak[-4:]) if ak else ""
    out["media"]["admin_key_set"] = bool(ak)
    tk = out.get("media", {}).get("tela_api_key") or ""
    out["media"]["tela_api_key"] = ("*" * 8 + tk[-4:]) if tk else ""
    out["media"]["tela_api_key_set"] = bool(tk)
    return out


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    PROJECTS_DIR.mkdir(parents=True, exist_ok=True)

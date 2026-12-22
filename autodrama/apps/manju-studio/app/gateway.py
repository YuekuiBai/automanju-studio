"""把本地工作台（FastAPI 媒体网关）挂载到工厂进程的 /gw 下。

合并后 8190 不再需要独立进程：
  /gw/v1/local/{models,image,video}  →  Toonflow / 工厂
  /gw/api/generate|jobs|media|upload →  队列与调试
  /gw/api/gallery|asset              →  工厂内素材库页面
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[4]
WORKBENCH_SERVER = PROJECT_ROOT / "comfy-stack" / "workbench" / "server.py"


def _load_workbench():
    if not WORKBENCH_SERVER.exists():
        return None
    spec = importlib.util.spec_from_file_location("workbench_server", WORKBENCH_SERVER)
    module = importlib.util.module_from_spec(spec)
    sys.modules["workbench_server"] = module
    spec.loader.exec_module(module)
    return module


workbench = _load_workbench()
gateway_app = workbench.app if workbench else None
gateway_lifespan = workbench.app.router.lifespan_context(workbench.app) if workbench else None

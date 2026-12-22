#!/usr/bin/env python3
"""MiniMax H3 canvas workbench: FastAPI backend in front of a local ComfyUI."""
import asyncio
import base64
import fcntl
import hashlib
import json
import mimetypes
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.parse
import uuid
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

ROOT = Path(__file__).resolve().parent.parent
COMFY = Path(os.environ.get("COMFY_DIR", ROOT / "ComfyUI"))
COMFY_URL = os.environ.get("COMFY_URL", "http://127.0.0.1:8188")
WORKBENCH = Path(__file__).resolve().parent
STATE_FILE = WORKBENCH / "jobs.json"
PROJECTS_DIR = WORKBENCH / "projects"
PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
INPUT_DIR = COMFY / "input"
OUTPUT_DIR = COMFY / "output"

MANJU_ROOT = ROOT.parent
GALLERY_ROOTS = [
    {"id": "workbench", "label": "工作台",
     "paths": [OUTPUT_DIR]},
    {"id": "factory", "label": "漫剧工厂",
     "paths": [MANJU_ROOT / "autodrama" / "apps" / "manju-studio" / "data" / "projects"]},
    {"id": "toonflow", "label": "Toonflow",
     "paths": [MANJU_ROOT / "toonflow" / "data" / "workspaces",
               MANJU_ROOT / "toonflow" / "data" / "assets"]},
    # 宣传片素材批次（tela 直出，不走 ComfyUI output）
    {"id": "preview", "label": "宣传片素材",
     "paths": [MANJU_ROOT.parent / "preview" / "jinhua_series"]},
]

# 本地文本模型：统一走 7998，35B-A3B 优先、27B 备用，常驻不卸载
VLLM_BASE = os.environ.get("QWEN38_BASE_URL", "http://127.0.0.1:7998/v1")
VLLM_MODEL = os.environ.get("QWEN38_MODEL", "nvidia/Qwen3.6-35B-A3B-NVFP4")
TEXT_BACKENDS = [
    {"key": "35b", "unit": "qwen36-35b.service",
     "base": "http://127.0.0.1:7998/v1", "model": "nvidia/Qwen3.6-35B-A3B-NVFP4"},
    {"key": "27b", "unit": "qwen38-27b.service",
     "base": "http://127.0.0.1:7998/v1", "model": "nvidia/Qwen3.8-27B-NVFP4"},
]

MODEL_FL2VA = "minimax_h3_fl2va_pruned_fp8_scaled.safetensors"
MODEL_REF2VA = "minimax_h3_ref2va_pruned_fp8_scaled.safetensors"
MODEL_TE = "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"
MODEL_VIDEO_VAE = "minimax_h3_video_vae_fp16.safetensors"
MODEL_AUDIO_VAE = "minimax_h3_audio_vae_fp32.safetensors"
LORA_FL2V = "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors"
LORA_REF2V = "minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors"

FLUX3_UNET = "flux3_image_klein_sd_int8_convrot.safetensors"
FLUX3_TE = "qwen3vl_4b_int8_convrot.safetensors"
FLUX3_VAE = "flux2-vae.safetensors"

# 模型类别：同一时间只允许一类模型驻留，图像→视频会自动卸载再加载
ENGINE_CLASS = {"tela": "video", "ltx": "video", "flux3": "image"}
IMAGE_ENGINES = {"flux3"}
VIDEO_ENGINES = {"ltx"}
last_loaded_class: Optional[str] = None
last_loaded_engine: Optional[str] = None
inflight: Dict[str, str] = {}
submit_lock = asyncio.Lock()

# 漫剧批量任务：全局同一时间只允许一个项目任务，内部复用 _submit 串行执行
project_task: Optional[Dict[str, Any]] = None
project_task_lock = asyncio.Lock()
llm_busy = False

MAX_PIXELS = 768 * 1344
CANVAS_MULTIPLE = 32
FPS = 24

sys.path.insert(0, str(ROOT / "scripts"))

jobs: Dict[str, Dict[str, Any]] = {}
ws_clients: List[WebSocket] = []
comfy_progress: Dict[str, Dict[str, Any]] = {}
active_pid: Optional[str] = None
COMFY_CLIENT_ID = f"h3-workbench-{uuid.uuid4().hex[:8]}"
state_lock = asyncio.Lock()


def align_frames(duration: float) -> int:
    n = max(5, round(float(duration) * FPS))
    while n % 17 != 5:
        n += 1
    return n


def load_state() -> None:
    if STATE_FILE.exists():
        try:
            jobs.update(json.loads(STATE_FILE.read_text()))
        except Exception:
            pass
    # 上次进程遗留的“排队/运行中”记录已不可能继续，标记为中断，避免误判为正在生成
    dirty = False
    for job in jobs.values():
        if job.get("status") in ("queued", "running"):
            job["status"] = "error"
            job["error"] = job.get("error") or "服务重启，任务已中断"
            dirty = True
    if dirty:
        save_state()


def save_state() -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(jobs, ensure_ascii=False, indent=1))
    tmp.replace(STATE_FILE)


async def broadcast(payload: Dict[str, Any]) -> None:
    dead = []
    for ws in ws_clients:
        try:
            await ws.send_json(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        if ws in ws_clients:
            ws_clients.remove(ws)


async def comfy_ws_listener() -> None:
    client_id = COMFY_CLIENT_ID
    url = COMFY_URL.replace("http://", "ws://").replace("https://", "wss://") + f"/ws?clientId={client_id}"
    while True:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(url, heartbeat=20, max_msg_size=0) as ws:
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            continue
                        try:
                            data = json.loads(msg.data)
                        except Exception:
                            continue
                        await handle_comfy_event(data)
        except Exception:
            await asyncio.sleep(3)


async def handle_comfy_event(data: Dict[str, Any]) -> None:
    global active_pid
    t = data.get("type")
    d = data.get("data") or {}
    pid = d.get("prompt_id") or active_pid
    if t == "execution_start":
        active_pid = d.get("prompt_id")
        pid = active_pid
    if t == "progress" and pid:
        p = comfy_progress.setdefault(pid, {})
        p.update({"value": d.get("value", 0), "max": d.get("max", 1)})
        if pid in jobs and jobs[pid].get("status") == "queued":
            jobs[pid]["status"] = "running"
        await broadcast({"type": "progress", "prompt_id": pid, "value": d.get("value", 0), "max": d.get("max", 1)})
    elif t == "executing" and pid:
        if d.get("node") is None:
            await refresh_job(pid)
        else:
            p = comfy_progress.setdefault(pid, {})
            p["node"] = d.get("node")
            if pid in jobs:
                jobs[pid]["node"] = d.get("node")
            await broadcast({"type": "node", "prompt_id": pid, "node": d.get("node")})
    elif t in ("execution_success", "execution_error", "execution_interrupted") and pid:
        jobs.get(pid, {})["status"] = "done" if t == "execution_success" else "error"
        await refresh_job(pid)
    elif t == "status":
        await broadcast({"type": "queue", "data": d.get("status", {})})


async def comfy_get(path: str) -> Any:
    async with aiohttp.ClientSession() as s:
        async with s.get(COMFY_URL + path, timeout=aiohttp.ClientTimeout(total=30)) as r:
            if r.status != 200:
                raise HTTPException(status_code=502, detail=f"ComfyUI {path} -> {r.status}")
            return await r.json()


async def comfy_post(path: str, payload: Dict[str, Any]) -> Any:
    async with aiohttp.ClientSession() as s:
        async with s.post(COMFY_URL + path, json=payload, timeout=aiohttp.ClientTimeout(total=60)) as r:
            text = await r.text()
            if r.status != 200:
                raise HTTPException(status_code=502, detail=f"ComfyUI {path} -> {r.status}: {text[:2000]}")
            return json.loads(text)


async def comfy_free() -> None:
    """卸载全部驻留权重并释放显存。"""
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(COMFY_URL + "/free",
                              json={"unload_models": True, "free_memory": True},
                              timeout=aiohttp.ClientTimeout(total=60)) as r:
                await r.read()
    except Exception:
        pass


async def comfy_queue_len() -> int:
    try:
        q = await comfy_get("/queue")
        return len(q.get("queue_running") or []) + len(q.get("queue_pending") or [])
    except Exception:
        return 0


def collect_outputs(history_item: Dict[str, Any]) -> List[Dict[str, str]]:
    out = []
    for node_out in (history_item.get("outputs") or {}).values():
        for key in ("videos", "gifs", "images"):
            for f in node_out.get(key, []) or []:
                name = f.get("filename", "")
                if name.lower().endswith((".mp4", ".webm", ".mkv", ".png", ".jpg", ".jpeg", ".webp")):
                    out.append({
                        "filename": name,
                        "subfolder": f.get("subfolder", ""),
                        "type": f.get("type", "output"),
                    })
    return out


async def refresh_job(pid: str) -> None:
    global last_loaded_class, last_loaded_engine
    job = jobs.get(pid)
    if not job:
        return
    try:
        hist = await comfy_get(f"/history/{pid}")
    except Exception:
        return
    item = hist.get(pid)
    if item:
        outs = collect_outputs(item)
        if outs:
            job["outputs"] = outs
        status = (item.get("status") or {}).get("status_str", "")
        if status == "success":
            job["status"] = "done"
        elif status == "error":
            job["status"] = "error"
            for m in (item.get("status") or {}).get("messages", []):
                if m and m[0] == "execution_error":
                    job["error"] = (m[1] or {}).get("exception_message", "")
        cls = inflight.pop(pid, None)
        if job.get("unload_after") or job.get("status") == "error":
            # 单张图片 / 出错后立即卸载；批量生图由执行器在阶段结束时统一卸载
            await comfy_free()
            last_loaded_class = None
            last_loaded_engine = None
            await broadcast({"type": "resident", "engine": None})
        save_state()
        await broadcast({"type": "job", "job": public_job(pid)})


def public_job(pid: str) -> Dict[str, Any]:
    j = dict(jobs.get(pid, {}))
    p = comfy_progress.get(pid, {})
    if p:
        j["progress"] = p
    return j


def safe_name(name: str) -> str:
    name = os.path.basename(name.replace("\\", "/"))
    name = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fa5]+", "_", name)
    return name[:120] or "file"


def build_prompt(p: Dict[str, Any]) -> Dict[str, Any]:
    mode = p.get("mode", "t2v")
    prompt = (p.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="提示词不能为空")
    width = int(p.get("width", 1344))
    height = int(p.get("height", 768))
    if width % CANVAS_MULTIPLE or height % CANVAS_MULTIPLE:
        raise HTTPException(status_code=400, detail="宽高必须是 32 的倍数")
    if width * height > MAX_PIXELS:
        raise HTTPException(status_code=400, detail="分辨率面积超过 H3-Base 上限（768×1344）")
    duration = float(p.get("duration", 5))
    length = align_frames(duration)
    seed = int(p.get("seed", -1))
    if seed < 0:
        seed = int.from_bytes(os.urandom(6), "big") & ((1 << 63) - 1)
    turbo = bool(p.get("turbo", False))
    if turbo:
        steps = 8 if mode != "r2v" else 4
    else:
        steps = int(p.get("steps", 20))
    steps = max(1, min(60, steps))

    g: Dict[str, Any] = {}
    g["10"] = {"class_type": "UNETLoader", "inputs": {
        "unet_name": MODEL_REF2VA if mode == "r2v" else MODEL_FL2VA,
        "weight_dtype": "default"}}
    g["11"] = {"class_type": "CLIPLoader", "inputs": {
        "clip_name": MODEL_TE, "type": "minimax", "device": "default"}}
    g["12"] = {"class_type": "VAELoader", "inputs": {"vae_name": MODEL_VIDEO_VAE}}
    g["13"] = {"class_type": "VAELoader", "inputs": {"vae_name": MODEL_AUDIO_VAE}}

    model_ref = ["10", 0]
    if turbo:
        g["14"] = {"class_type": "LoraLoaderModelOnly", "inputs": {
            "model": model_ref,
            "lora_name": LORA_REF2V if mode == "r2v" else LORA_FL2V,
            "strength_model": float(p.get("lora_strength", 1.0))}}
        model_ref = ["14", 0]

    if mode == "r2v":
        node_inputs: Dict[str, Any] = {
            "clip": ["11", 0],
            "vae": ["12", 0],
            "audio_vae": ["13", 0],
            "prompt": prompt,
            "width": width,
            "height": height,
            "length": length,
            "ref_image_size": p.get("ref_image_size", "match"),
        }
        ref_images: Dict[str, Any] = {}
        ref_audios: Dict[str, Any] = {}
        for i, name in enumerate((p.get("ref_images") or [])[:9], start=1):
            nid = str(200 + i)
            g[nid] = {"class_type": "LoadImage", "inputs": {"image": name}}
            ref_images[f"ref_image_{i}"] = [nid, 0]
        for i, name in enumerate((p.get("ref_audios") or [])[:3], start=1):
            nid = str(220 + i)
            g[nid] = {"class_type": "LoadAudio", "inputs": {"audio": name}}
            ref_audios[f"ref_audio_{i}"] = [nid, 0]
        if ref_images:
            node_inputs["ref_images"] = ref_images
        if ref_audios:
            node_inputs["ref_audios"] = ref_audios
        g["15"] = {"class_type": "MiniMaxH3ReferenceToVideo", "inputs": node_inputs}
    else:
        node_inputs = {
            "clip": ["11", 0],
            "vae": ["12", 0],
            "prompt": prompt,
            "width": width,
            "height": height,
            "length": length,
        }
        if p.get("first_frame"):
            g["16"] = {"class_type": "LoadImage", "inputs": {"image": p["first_frame"]}}
            node_inputs["first_frame"] = ["16", 0]
        if p.get("last_frame"):
            g["17"] = {"class_type": "LoadImage", "inputs": {"image": p["last_frame"]}}
            node_inputs["last_frame"] = ["17", 0]
        g["15"] = {"class_type": "MiniMaxH3ImageToVideo", "inputs": node_inputs}

    sparse_tau = p.get("sparse_tau")
    if sparse_tau:
        g["50"] = {"class_type": "BlockSparseAttention", "inputs": {
            "model": model_ref, "selection": "sol-attn", "selection.tau": float(sparse_tau),
            "start_percent": float(p.get("sparse_start", 0.0)), "end_percent": 1.0,
            "dense_blocks": "", "min_tokens": int(p.get("sparse_min_tokens", 8192)),
            "extra_tokens": 256, "sink_conditioning": "exact_kv_and_rows", "verbose": False}}
        model_ref = ["50", 0]

    g["30"] = {"class_type": "BasicScheduler", "inputs": {
        "model": model_ref, "scheduler": "simple", "steps": steps, "denoise": 1.0}}
    g["31"] = {"class_type": "BasicGuider", "inputs": {
        "model": model_ref, "conditioning": ["15", 0]}}
    g["32"] = {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}}
    g["33"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "res_multistep"}}
    g["34"] = {"class_type": "SamplerCustomAdvanced", "inputs": {
        "noise": ["32", 0], "guider": ["31", 0], "sampler": ["33", 0],
        "sigmas": ["30", 0], "latent_image": ["15", 1]}}
    g["40"] = {"class_type": "VAEDecode", "inputs": {"samples": ["34", 0], "vae": ["12", 0]}}
    g["41"] = {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["34", 0], "vae": ["13", 0]}}
    g["42"] = {"class_type": "CreateVideo", "inputs": {
        "images": ["40", 0], "audio": ["41", 0], "fps": FPS,
        "bit_depth": 8, "color_space": "sRGB"}}
    date = time.strftime("%Y%m%d")
    g["43"] = {"class_type": "SaveVideo", "inputs": {
        "video": ["42", 0],
        "filename_prefix": p.get("prefix") or f"h3/{date}/{mode}_{seed}",
        "format": "auto"}}
    return {"prompt": g, "seed": seed, "steps": steps, "length": length,
            "width": width, "height": height, "duration": length / FPS}


def build_ltx_prompt(p: Dict[str, Any]) -> Dict[str, Any]:
    """LTX-2.5 (distilled) graph, same two-stage pipeline as scripts/ltx25.py."""
    import argparse
    import ltx25

    mode = p.get("mode", "t2v")
    if mode not in ("t2v", "i2v"):
        raise HTTPException(status_code=400, detail="LTX-2.5 仅支持文生视频 / 图生视频")
    prompt = (p.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="提示词不能为空")
    width = int(p.get("width", 1280))
    height = int(p.get("height", 704))
    if width % 64 or height % 64:
        raise HTTPException(status_code=400, detail="LTX 双阶段采样要求宽高为 64 的倍数（如 1280×704）")
    if mode == "i2v" and not p.get("first_frame"):
        raise HTTPException(status_code=400, detail="LTX 图生视频需要首帧")
    seed = int(p.get("seed", -1))
    if seed < 0:
        seed = int.from_bytes(os.urandom(6), "big") & ((1 << 63) - 1)
    sparse_tau = p.get("sparse_tau")
    ns = argparse.Namespace(
        mode=mode, prompt=prompt, negative=ltx25.DEFAULT_NEG,
        image=p.get("first_frame"), image_strength=float(p.get("image_strength", 0.7)),
        width=width, height=height, duration=float(p.get("duration", 5)), fps=FPS,
        sampler="euler_ancestral", sigmas1=ltx25.SIGMAS_STAGE1, sigmas2=ltx25.SIGMAS_STAGE2,
        video_cfg=1.0, audio_cfg=1.0,
        tile=512, overlap=64, temporal_size=64, temporal_overlap=16,
        unet=ltx25.UNET, te=ltx25.TE,
        vae_video=ltx25.VAE_V, vae_audio=ltx25.VAE_A, upscaler=ltx25.UPSCALER,
        prefix="video/LTX-2.5_local",
        sparse_tau=float(sparse_tau) if sparse_tau else None,
        sparse_start=0.0, sparse_min_tokens=4096,
    )
    graph, w, h, length = ltx25.build_graph(ns, seed, seed + 1)
    graph["63"]["inputs"]["filename_prefix"] = (
        p.get("prefix") or f"ltx/{time.strftime('%Y%m%d')}/{mode}_{seed}")
    return {"prompt": graph, "seed": seed, "steps": 12, "length": length,
            "width": w, "height": h, "duration": length / FPS}


def build_image_prompt(p: Dict[str, Any], engine: str) -> Dict[str, Any]:
    """FLUX.3 Klein 文生图。"""
    prompt = (p.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="提示词不能为空")
    seed = int(p.get("seed", -1))
    if seed < 0:
        seed = int.from_bytes(os.urandom(6), "big") & ((1 << 63) - 1)
    if engine == "flux3":
        width = int(p.get("width", 1024))
        height = int(p.get("height", 1024))
        if width % 16 or height % 16:
            raise HTTPException(status_code=400, detail="宽高必须是 16 的倍数")
        steps = max(1, min(50, int(p.get("steps", 15))))
        g: Dict[str, Any] = {
            "1": {"class_type": "UNETLoader", "inputs": {"unet_name": FLUX3_UNET, "weight_dtype": "default"}},
            "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": FLUX3_TE, "type": "flux3", "device": "default"}},
            "3": {"class_type": "VAELoader", "inputs": {"vae_name": FLUX3_VAE}},
            "4": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["2", 0]}},
            "5": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 0]}},
            "6": {"class_type": "EmptyLatentImage", "inputs": {"width": width, "height": height, "batch_size": 1}},
            "7": {"class_type": "KSampler", "inputs": {
                "seed": seed, "steps": steps, "cfg": 1.0, "sampler_name": "er_sde",
                "scheduler": "simple", "denoise": 1.0, "model": ["1", 0],
                "positive": ["4", 0], "negative": ["5", 0], "latent_image": ["6", 0]}},
            "8": {"class_type": "VAEDecode", "inputs": {"samples": ["7", 0], "vae": ["3", 0]}},
            "9": {"class_type": "SaveImage", "inputs": {
                "filename_prefix": p.get("prefix") or f"img/flux3/{time.strftime('%Y%m%d')}/{seed}",
                "images": ["8", 0]}},
        }
    else:
        raise HTTPException(status_code=400, detail="不支持的图片模型")
    return {"prompt": g, "seed": seed, "steps": steps, "length": 0,
            "width": width, "height": height, "duration": 0}


app = FastAPI(title="MiniMax H3 workbench", docs_url=None, redoc_url=None)
# 只允许本机/内网来源：网关能读本机素材、能起生成任务，Allow-Origin:* 会让任意网页跨站调用
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost|192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3})(:\d+)?$",
    allow_methods=["*"], allow_headers=["*"],
)


@app.post("/api/unload")
async def unload_models():
    """Drop resident weights so the next job loads the newly selected engine."""
    global last_loaded_class, last_loaded_engine
    await comfy_free()
    last_loaded_class = None
    last_loaded_engine = None
    return {"ok": True}


@app.get("/api/health")
async def health():
    comfy = False
    queue = {}
    try:
        stats = await comfy_get("/system_stats")
        comfy = True
    except Exception:
        stats = {}
    try:
        queue = await comfy_get("/queue")
    except Exception:
        pass
    text = await _text_activity()
    return {"comfy": comfy, "stats": stats, "llm_busy": llm_busy or bool(text and (text[0] or text[1])), "queue": {
        "running": len(queue.get("queue_running", []) or []),
        "pending": len(queue.get("queue_pending", []) or []),
    }, "text": {"running": text[0], "waiting": text[1]} if text else None,
        "media_queue": media_waiters}


@app.get("/api/models")
async def models():
    def scan(sub: str):
        d = COMFY / "models" / sub
        if not d.exists():
            return []
        return sorted([f.name for f in d.iterdir() if f.is_file()])
    return {
        "diffusion_models": scan("diffusion_models"),
        "text_encoders": scan("text_encoders"),
        "vae": scan("vae"),
        "loras": scan("loras"),
    }


@app.post("/api/upload")
async def upload(file: UploadFile = File(...), kind: str = Form("image")):
    ext = os.path.splitext(file.filename or "")[1].lower()
    allowed = {
        "image": {".png", ".jpg", ".jpeg", ".webp", ".bmp"},
        "audio": {".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac"},
        "video": {".mp4", ".webm", ".mov", ".mkv"},
    }.get(kind, set())
    if ext not in allowed:
        raise HTTPException(status_code=400, detail=f"不支持的文件类型: {ext}")
    sub = "h3_uploads"
    dst_dir = INPUT_DIR / sub
    dst_dir.mkdir(parents=True, exist_ok=True)
    name = f"{uuid.uuid4().hex[:10]}_{safe_name(file.filename or 'file' + ext)}"
    if not name.lower().endswith(ext):
        name += ext
    dst = dst_dir / name
    with dst.open("wb") as f:
        while chunk := await file.read(1024 * 1024 * 8):
            f.write(chunk)
    return {"name": f"{sub}/{name}", "size": dst.stat().st_size}


async def _submit(payload: Dict[str, Any]) -> Dict[str, Any]:
    """媒体模型单任务入口：同一时间只运行一个图片/视频模型，切换前强制卸载。"""
    global last_loaded_class, last_loaded_engine
    engine = payload.get("engine", "ltx")
    if engine in IMAGE_ENGINES:
        built = build_image_prompt(payload, engine)
    elif engine == "ltx":
        built = build_ltx_prompt(payload)
    else:
        raise HTTPException(status_code=400, detail=f"未知模型: {engine}")
    cls = ENGINE_CLASS[engine]
    async with submit_lock:
        for pid, _c in list(inflight.items()):
            if jobs.get(pid, {}).get("status") in ("done", "error"):
                inflight.pop(pid, None)
        if inflight or await comfy_queue_len():
            raise HTTPException(
                status_code=409,
                detail="已有任务在运行：同一时间只允许一个模型，请等当前任务结束后再提交",
            )
        if last_loaded_engine and last_loaded_engine != engine:
            # 包括视频模型之间的切换：先卸载旧权重，保证同一时间只有一个模型驻留
            await comfy_free()
            last_loaded_class = None
        res = await comfy_post("/prompt", {"prompt": built["prompt"], "client_id": COMFY_CLIENT_ID})
        pid = res.get("prompt_id") or uuid.uuid4().hex
        inflight[pid] = cls
        last_loaded_class = cls
        last_loaded_engine = engine
    jobs[pid] = {
        "id": pid,
        "engine": engine,
        "mode": payload.get("mode", "t2i" if engine in IMAGE_ENGINES else "t2v"),
        "prompt": payload.get("prompt", ""),
        "params": {k: built[k] for k in ("seed", "steps", "length", "width", "height", "duration")},
        "turbo": bool(payload.get("turbo", False)),
        "status": "queued",
        "outputs": [],
        "created": time.time(),
        "node": None,
        "pipeline": payload.get("pipeline"),
        "project": payload.get("project"),
        "asset": payload.get("asset"),
        # 单张图片默认用完立即卸载；批量生图由执行器阶段结束时统一卸载
        "unload_after": bool(payload.get("unload_after", engine in IMAGE_ENGINES)),
    }
    save_state()
    await broadcast({"type": "job", "job": public_job(pid)})
    await broadcast({"type": "resident", "engine": engine})
    return {"prompt_id": pid, "engine": engine,
            **{k: built[k] for k in ("seed", "steps", "length", "duration")}}


async def _wait_job(pid: str, timeout: float = 2400.0) -> Dict[str, Any]:
    t0 = time.time()
    last_refresh = 0.0
    while time.time() - t0 < timeout:
        j = jobs.get(pid)
        if j and j.get("status") == "error":
            return j
        if j and j.get("status") == "done" and j.get("outputs"):
            return j
        now = time.time()
        # execution_success 事件可能早于 ComfyUI 写完 history，轮询时主动补取一次，
        # 避免把「已完成但 outputs 尚未回填」误判成失败。
        if now - last_refresh >= 2:
            last_refresh = now
            await refresh_job(pid)
            j = jobs.get(pid)
            if j and j.get("status") == "error":
                return j
            if j and j.get("status") == "done" and j.get("outputs"):
                return j
        await asyncio.sleep(1)
    return jobs.get(pid) or {"status": "error", "error": "等待任务超时"}


async def _run_pipeline(task_id: str, img_payload: Dict[str, Any], vid_payload: Dict[str, Any]) -> None:
    """先生图 → 卸载图像模型 → 用该图作首帧生成视频，全程串行单模型。"""
    try:
        img_payload = dict(img_payload)
        img_payload["pipeline"] = task_id
        res = await _submit(img_payload)
        job = await _wait_job(res["prompt_id"])
        if job.get("status") != "done" or not job.get("outputs"):
            raise RuntimeError("生图失败: " + (job.get("error") or "无输出"))
        out = job["outputs"][0]
        src = OUTPUT_DIR / (out.get("subfolder") or "") / out["filename"]
        rel_dir = Path("pipeline")
        (INPUT_DIR / rel_dir).mkdir(parents=True, exist_ok=True)
        fname = f"{task_id[:8]}_{out['filename']}"
        shutil.copy2(src, INPUT_DIR / rel_dir / fname)
        # 生图任务结束后 refresh_job 已卸载一次，这里兜底再释放，确保视频模型加载前显存干净
        await comfy_free()
        vid_payload = dict(vid_payload)
        if not (vid_payload.get("prompt") or "").strip():
            vid_payload["prompt"] = img_payload.get("prompt", "")
        vid_payload["mode"] = "i2v"
        vid_payload["first_frame"] = f"{rel_dir}/{fname}"
        vid_payload["pipeline"] = task_id
        await _submit(vid_payload)
    except Exception as exc:  # noqa: BLE001
        pid = f"pipe-{task_id}"
        jobs[pid] = {
            "id": pid, "engine": "pipeline", "mode": "pipeline",
            "prompt": img_payload.get("prompt", ""), "params": {},
            "status": "error", "error": str(exc)[:300], "outputs": [],
            "created": time.time(), "pipeline": task_id,
        }
        save_state()
        await broadcast({"type": "job", "job": public_job(pid)})


@app.post("/api/pipeline")
async def pipeline(payload: Dict[str, Any]):
    img = payload.get("image") or {}
    vid = payload.get("video") or {}
    if img.get("engine") not in IMAGE_ENGINES:
        raise HTTPException(status_code=400, detail="image.engine 必须是 flux3 或 qwen")
    if vid.get("engine") not in ("ltx",):
        raise HTTPException(status_code=400, detail="video.engine 必须是 h3/ltx/hy/wan")
    if not (img.get("prompt") or "").strip():
        raise HTTPException(status_code=400, detail="生图提示词不能为空")
    task_id = uuid.uuid4().hex
    asyncio.create_task(_run_pipeline(task_id, img, vid))
    return {"pipeline_id": task_id, "state": "started"}


@app.post("/api/generate")
async def generate(payload: Dict[str, Any]):
    return await _submit(payload)


@app.get("/api/jobs")
async def list_jobs():
    changed = False
    for pid, j in list(jobs.items())[-40:]:
        hist = None
        try:
            hist = await comfy_get(f"/history/{pid}")
        except Exception:
            pass
        if hist and pid in hist and not j.get("outputs"):
            outs = collect_outputs(hist[pid])
            if outs:
                j["outputs"] = outs
                j["status"] = "done"
                changed = True
    if changed:
        save_state()
    return {"jobs": [public_job(pid) for pid in list(jobs.keys())[-80:]]}


@app.get("/api/jobs/{pid}")
async def get_job(pid: str):
    if pid not in jobs:
        raise HTTPException(status_code=404, detail="job not found")
    await refresh_job(pid)
    return public_job(pid)


@app.post("/api/interrupt")
async def interrupt():
    await comfy_post("/interrupt", {})
    return {"ok": True}


SHOT_NAME = re.compile(r"^(?:r2v|i2v)_\d{8}(\d{2})(\d{2})_")


def shot_label(filename: str) -> str:
    """镜头号识别：S153.mp4，或 r2v_/i2v_<日期><集><镜>_00001_.mp4。"""
    direct = re.match(r"^S(\d{3})\.", filename, re.I)
    if direct:
        return f"S{direct.group(1)}"
    m = SHOT_NAME.match(filename)
    if not m:
        return ""
    ep, shot = int(m.group(1)), int(m.group(2))
    if 1 <= ep <= 8 and 1 <= shot <= 20:
        return f"S{(ep - 1) * 20 + shot:03d}"
    return ""


MEDIA_EXT = {".mp4", ".webm", ".mkv", ".png", ".jpg", ".jpeg", ".webp"}


def job_meta_for(filename: str) -> Optional[Dict[str, Any]]:
    for pid, j in jobs.items():
        for o in j.get("outputs", []):
            if o["filename"] == filename:
                return {"job": pid, "prompt": j.get("prompt", ""),
                        "mode": j.get("mode"), "engine": j.get("engine", "h3"),
                        "params": j.get("params"), "project": j.get("project"),
                        "asset": j.get("asset")}
    return None


_promo_dir_cache: Dict[str, bool] = {}


def _is_promo_dir(base: Path, rel: Path) -> bool:
    """宣传片素材：归档目录（promo_archive_*）或带 film.json 的宣传片项目。"""
    top = rel.parts[0] if len(rel.parts) > 1 else ""
    if not top:
        return False
    if top.startswith("promo_archive_"):
        return True
    key = str(base / top)
    if key not in _promo_dir_cache:
        _promo_dir_cache[key] = (base / top / "film.json").is_file()
    return _promo_dir_cache[key]


_hidden_dir_cache: Dict[str, bool] = {}


def _is_hidden_dir(base: Path, rel: Path) -> bool:
    """项目目录里有 .hidden 标记（如不外发的海外漫剧）则整目录不进素材库。"""
    top = rel.parts[0] if len(rel.parts) > 1 else ""
    if not top:
        return False
    key = str(base / top)
    if _hidden_dir_cache.get(key):
        return True
    if (base / top / ".hidden").exists():
        _hidden_dir_cache[key] = True
        return True
    return False


# 单文件屏蔽清单：每行 `source:relpath`，改完无需重启（按 mtime 自动重载）
HIDE_FILE = WORKBENCH / "gallery_hidden.txt"
_hidden_files: set = set()
_hidden_files_mtime = 0.0


def _load_hidden_files() -> None:
    global _hidden_files, _hidden_files_mtime
    try:
        mtime = HIDE_FILE.stat().st_mtime
    except OSError:
        _hidden_files, _hidden_files_mtime = set(), 0.0
        return
    if mtime != _hidden_files_mtime:
        _hidden_files = {ln.strip() for ln in HIDE_FILE.read_text(encoding="utf-8").splitlines()
                         if ln.strip() and not ln.strip().startswith("#")}
        _hidden_files_mtime = mtime


@app.get("/api/gallery")
async def gallery(request: Request):
    """统一素材库，按生产者区分：工作台 / 漫剧工厂 / Toonflow。"""
    items = []
    _load_hidden_files()
    for root in GALLERY_ROOTS:
        for base in root["paths"]:
            base = Path(base)
            if not base.exists():
                continue
            for f in base.rglob("*"):
                if not f.is_file() or f.suffix.lower() not in MEDIA_EXT:
                    continue
                rel = f.relative_to(base)
                rel_posix = rel.as_posix()
                if _is_hidden_dir(base, rel) or f"{root['id']}:{rel_posix}" in _hidden_files:
                    continue
                parent = rel.parent.as_posix()
                items.append({
                    "filename": f.name,
                    "relpath": rel_posix,
                    "subfolder": "" if parent == "." else parent,
                    "source": root["id"],
                    "source_label": root["label"],
                    "category": "promo" if (root["id"] == "preview"
                                            or (root["id"] == "factory" and _is_promo_dir(base, rel)))
                    else "drama",
                    "size": f.stat().st_size,
                    "mtime": f.stat().st_mtime,
                    "shot": shot_label(f.name),
                    "url": "%s/api/asset?source=%s&path=%s" % (request.scope.get("root_path", ""), root["id"], urllib.parse.quote(rel_posix)),
                    "thumb": "%s/api/thumb?source=%s&path=%s" % (request.scope.get("root_path", ""), root["id"], urllib.parse.quote(rel_posix)),
                    "meta": job_meta_for(f.name) if root["id"] == "workbench" else None,
                })
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return {"items": items[:4000]}


@app.get("/api/asset")
async def asset(source: str, path: str, download: bool = False):
    target = _gallery_file(source, path)
    ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return FileResponse(target, media_type=ctype,
                        filename=target.name if download else None)


THUMB_DIR = WORKBENCH / "thumbs"
thumb_locks: Dict[str, asyncio.Lock] = {}


def _gallery_file(source: str, path: str) -> Path:
    root = next((r for r in GALLERY_ROOTS if r["id"] == source), None)
    if not root:
        raise HTTPException(status_code=404, detail="未知来源")
    for base in root["paths"]:
        base = Path(base).resolve()
        target = (base / path).resolve()
        if str(target).startswith(str(base) + os.sep) and target.is_file():
            return target
    raise HTTPException(status_code=404, detail="文件不存在")


THUMB_PLACEHOLDER = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="480" height="270" viewBox="0 0 480 270">'
    '<rect width="480" height="270" fill="#14181d"/>'
    '<circle cx="240" cy="135" r="26" fill="rgba(255,255,255,.12)" stroke="#6b7785"/>'
    '<path d="M232 123 L256 135 L232 147 Z" fill="#9aa6b2"/>'
    '</svg>'
)


async def _extract_thumb(src: Path, out: Path) -> bool:
    """抽一帧存成 jpg；多取几个时间点，选信息量最大的一张。"""
    best: Optional[Path] = None
    best_size = 0
    for seek in ("1.5", "0.6", "0"):
        tmp = out.with_name(f"{out.stem}.{seek}.tmp.jpg")
        try:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-loglevel", "error", "-ss", seek, "-i", str(src),
                "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "4", str(tmp),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(proc.wait(), timeout=25)
            size = tmp.stat().st_size if tmp.exists() else 0
            if size > 800 and size > best_size:
                if best:
                    best.unlink(missing_ok=True)
                best, best_size = tmp, size
            else:
                tmp.unlink(missing_ok=True)
        except Exception:
            tmp.unlink(missing_ok=True)
    if not best:
        return False
    os.replace(best, out)
    return True


@app.get("/api/thumb")
async def thumb(source: str, path: str):
    """视频首帧缩略图：素材库只加载这张图，点播放才拉视频。"""
    target = _gallery_file(source, path)
    THUMB_DIR.mkdir(parents=True, exist_ok=True)
    st = target.stat()
    key = hashlib.sha1(f"{target}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()[:24]
    out = THUMB_DIR / f"{key}.jpg"
    if not out.exists():
        lock = thumb_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if not out.exists():
                ok = await _extract_thumb(target, out)
                if not ok:
                    # 坏文件/无 moov：给占位图，避免列表里出现黑块或 500
                    return Response(content=THUMB_PLACEHOLDER, media_type="image/svg+xml",
                                    headers={"Cache-Control": "public, max-age=300"})
        thumb_locks.pop(key, None)
    return FileResponse(out, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=604800"})


SAFE_NAME = re.compile(r"^[A-Za-z0-9._\-\u4e00-\u9fa5 ]+$")


def _asset_path(filename: str, subfolder: str) -> Path:
    path = (OUTPUT_DIR / subfolder / filename).resolve()
    base = OUTPUT_DIR.resolve()
    if not str(path).startswith(str(base)) or not path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return path


@app.post("/api/gallery/rename")
async def gallery_rename(payload: Dict[str, Any]):
    filename = str(payload.get("filename") or "")
    subfolder = str(payload.get("subfolder") or "")
    new_name = str(payload.get("new_name") or "").strip()
    src = _asset_path(filename, subfolder)
    if not new_name:
        raise HTTPException(status_code=400, detail="新名称不能为空")
    if not new_name.lower().endswith(src.suffix.lower()):
        new_name += src.suffix
    if not SAFE_NAME.match(new_name):
        raise HTTPException(status_code=400, detail="名称只能包含中文、字母、数字、空格、点、下划线和短横线")
    dst = src.with_name(new_name)
    if dst.exists():
        raise HTTPException(status_code=400, detail="同名文件已存在")
    src.rename(dst)
    for j in jobs.values():
        for o in j.get("outputs", []):
            if o.get("filename") == filename and (o.get("subfolder") or "") == subfolder:
                o["filename"] = new_name
    save_state()
    return {"ok": True, "filename": new_name, "subfolder": subfolder}


@app.delete("/api/gallery/file")
async def gallery_delete(filename: str, subfolder: str = ""):
    path = _asset_path(filename, subfolder)
    path.unlink()
    for j in jobs.values():
        j["outputs"] = [o for o in j.get("outputs", [])
                        if not (o.get("filename") == filename and (o.get("subfolder") or "") == subfolder)]
    save_state()
    return {"ok": True}


MEDIA_EXTS = (".mp4", ".webm", ".mkv", ".png", ".jpg", ".jpeg", ".webp")


@app.get("/api/media")
async def media(filename: str, subfolder: str = "", type: str = "output", download: bool = False):
    base = OUTPUT_DIR if type == "output" else INPUT_DIR
    path = (base / subfolder / filename).resolve()
    if not str(path).startswith(str(base.resolve())) or not path.is_file():
        raise HTTPException(status_code=404, detail="file not found")
    return FileResponse(path, filename=path.name if download else None)


def _new_export_zip(name: str):
    """在临时目录创建导出 ZIP，响应结束后自动清理。"""
    tmpdir = Path(tempfile.mkdtemp(prefix="manju-export-"))
    return tmpdir, tmpdir / name


def _media_entry(obj):
    """把项目条目里的 image/video 对象解析为 (绝对路径, 相对路径)。"""
    if not isinstance(obj, dict):
        return None
    fn = str(obj.get("filename") or "")
    if not fn:
        return None
    base = INPUT_DIR if obj.get("type") == "input" else OUTPUT_DIR
    path = (base / str(obj.get("subfolder") or "") / fn).resolve()
    base_resolved = base.resolve()
    if not str(path).startswith(str(base_resolved)) or not path.is_file():
        return None
    return path, str(path.relative_to(base_resolved))


@app.get("/api/gallery/zip")
async def gallery_zip(subfolder: str = "", since: float = 0, limit: int = 0):
    """把素材库（或指定子目录）打包成 ZIP 下载，可按修改时间过滤。"""
    if not OUTPUT_DIR.exists():
        raise HTTPException(status_code=404, detail="素材库为空")
    root = OUTPUT_DIR.resolve()
    if subfolder:
        root = (OUTPUT_DIR / subfolder).resolve()
        if not str(root).startswith(str(OUTPUT_DIR.resolve())) or not root.is_dir():
            raise HTTPException(status_code=404, detail="目录不存在")
    files = []
    for f in root.rglob("*"):
        if not f.is_file() or f.suffix.lower() not in MEDIA_EXTS:
            continue
        if since and f.stat().st_mtime < since:
            continue
        files.append(f)
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    if limit and limit > 0:
        files = files[:limit]
    if not files:
        raise HTTPException(status_code=404, detail="没有可导出的素材")

    stamp = time.strftime("%Y%m%d-%H%M%S")
    tmpdir, zpath = _new_export_zip(f"manju-assets-{stamp}.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED) as z:
        for f in files:
            z.write(f, str(f.relative_to(OUTPUT_DIR.resolve())))
    return FileResponse(zpath, media_type="application/zip", filename=zpath.name,
                        background=BackgroundTask(shutil.rmtree, tmpdir, True))


@app.get("/api/projects/{pid}/export")
async def project_export(pid: str):
    """导出项目：project.json + 全部已生成的图片/视频，便于在其他设备继续使用。"""
    p = load_project(pid)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    title = safe_name(str(p.get("title") or pid)) or pid
    tmpdir, zpath = _new_export_zip(f"{title}-{stamp}.zip")
    added = set()
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED) as z:
        z.writestr("project.json", json.dumps(p, ensure_ascii=False, indent=2))
        for key in ("characters", "props", "locations", "shots"):
            for item in p.get(key) or []:
                if not isinstance(item, dict):
                    continue
                for field in ("image", "video"):
                    entry = _media_entry(item.get(field))
                    if not entry:
                        continue
                    path, rel = entry
                    arc = "media/" + rel
                    if arc in added:
                        continue
                    added.add(arc)
                    z.write(path, arc)
    return FileResponse(zpath, media_type="application/zip", filename=zpath.name,
                        background=BackgroundTask(shutil.rmtree, tmpdir, True))


@app.get("/api/input_media")
async def input_media(filename: str):
    path = (INPUT_DIR / filename).resolve()
    if not str(path).startswith(str(INPUT_DIR.resolve())) or not path.is_file():
        raise HTTPException(status_code=404, detail="file not found")
    return FileResponse(path)


@app.get("/api/lastframe")
async def lastframe(filename: str, subfolder: str = ""):
    """Extract the last frame of a generated clip and register it as an input image."""
    src = (OUTPUT_DIR / subfolder / filename).resolve()
    if not str(src).startswith(str(OUTPUT_DIR.resolve())) or not src.is_file():
        raise HTTPException(status_code=404, detail="clip not found")
    try:
        import av
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"PyAV 不可用: {exc}")
    frame = None
    with av.open(str(src)) as container:
        stream = container.streams.video[0]
        for f in container.decode(stream):
            frame = f
    if frame is None:
        raise HTTPException(status_code=400, detail="无法解码最后一帧")
    dst_dir = INPUT_DIR / "h3_uploads"
    dst_dir.mkdir(parents=True, exist_ok=True)
    name = f"lastframe_{uuid.uuid4().hex[:8]}.png"
    frame.to_image().save(dst_dir / name)
    return {"name": f"h3_uploads/{name}", "url": f"/api/input_media?filename=h3_uploads/{name}"}


# ==================== 漫剧项目（剧本 / 设定图 / 分镜 / 成片） ====================

KIND_LISTS = {"character": "characters", "prop": "props", "location": "locations", "shot": "shots"}
EDIT_FIELDS = ("name", "desc", "prompt", "title", "scene", "camera", "dialogue", "summary", "location", "time")
ASSET_KIND_LABEL = {"characters": "人物", "props": "道具", "locations": "场景", "shots": "分镜"}

SPLIT_SYSTEM = """你是专业的 AI 漫剧分镜师。请把用户提供的剧本拆解成可批量生产的结构化数据。
只输出一个 JSON 对象，不要输出任何解释、Markdown 或代码块标记。JSON 结构如下：
{
  "logline": "一句话故事梗概",
  "scenes": [{"title": "场次标题", "location": "地点", "time": "日/夜/黄昏", "summary": "本场剧情梗概", "dialogue": "本场关键对白"}],
  "characters": [{"name": "角色名", "desc": "外貌、服装、年龄、气质", "prompt": "用于文生图的角色设定图提示词"}],
  "props": [{"name": "道具名", "desc": "外观描述", "prompt": "用于文生图的道具图提示词"}],
  "locations": [{"name": "场景名", "desc": "环境、光线、氛围", "prompt": "用于文生图的场景概念图提示词"}],
  "shots": [{"scene": "所属场次标题", "title": "镜头标题", "desc": "画面内容与动作", "camera": "景别与运镜", "dialogue": "该镜头对白或旁白", "duration": 5, "prompt": "用于图生视频的运动描述"}]
}
要求：角色、道具、场景去重；分镜按叙事顺序排列，每个镜头 3-8 秒，prompt 要具体、可直接用于生成。"""


def new_id(prefix: str) -> str:
    return prefix + uuid.uuid4().hex[:8]


def project_path(pid: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,40}", pid or ""):
        raise HTTPException(status_code=400, detail="非法项目 ID")
    return PROJECTS_DIR / f"{pid}.json"


def load_project(pid: str) -> Dict[str, Any]:
    path = project_path(pid)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="项目不存在")
    try:
        return json.loads(path.read_text())
    except Exception:
        raise HTTPException(status_code=500, detail="项目文件损坏")


def save_project(p: Dict[str, Any]) -> None:
    p["updated"] = time.time()
    path = project_path(p["id"])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(p, ensure_ascii=False, indent=1))
    tmp.replace(path)


def safe_project(pid: str) -> Optional[Dict[str, Any]]:
    try:
        return load_project(pid)
    except Exception:
        return None


def default_settings() -> Dict[str, Any]:
    return {"image_engine": "flux3", "video_engine": "h3", "aspect": "16:9",
            "image_ratio": "1344x768", "video_ratio": "1344x768",
            "duration": 5, "steps": 20, "style_lora": "none"}


def new_project(title: str) -> Dict[str, Any]:
    return {
        "id": new_id("p"),
        "title": (title or "").strip() or "未命名漫剧",
        "created": time.time(),
        "updated": time.time(),
        "style": "日系动画电影风格，手绘质感背景，统一人物设定，电影级构图与光影，高细节",
        "script": {"raw": "", "logline": "", "scenes": []},
        "characters": [], "props": [], "locations": [], "shots": [],
        "settings": default_settings(),
    }


def project_summary(p: Dict[str, Any]) -> Dict[str, Any]:
    thumb = None
    for key in ("shots", "characters", "locations", "props"):
        for it in p.get(key) or []:
            if it.get("image"):
                thumb = it["image"]
                break
            if it.get("video"):
                thumb = it["video"]
                break
        if thumb:
            break
    return {
        "id": p["id"], "title": p.get("title"), "updated": p.get("updated"),
        "style": p.get("style", ""),
        "counts": {
            "characters": len(p.get("characters") or []),
            "props": len(p.get("props") or []),
            "locations": len(p.get("locations") or []),
            "shots": len(p.get("shots") or []),
            "images": sum(1 for k in ("characters", "props", "locations", "shots")
                          for it in p.get(k) or [] if it.get("image")),
            "videos": sum(1 for it in p.get("shots") or [] if it.get("video")),
        },
        "thumb": thumb,
    }


def normalize_scene(raw: Dict[str, Any], idx: int) -> Dict[str, Any]:
    return {
        "id": str(raw.get("id") or new_id("s")),
        "index": idx + 1,
        "title": str(raw.get("title") or f"第 {idx + 1} 场"),
        "location": str(raw.get("location") or ""),
        "time": str(raw.get("time") or ""),
        "summary": str(raw.get("summary") or raw.get("desc") or ""),
        "dialogue": str(raw.get("dialogue") or ""),
    }


def merge_items(old_list: List[Dict[str, Any]], new_list: List[Dict[str, Any]], kind: str) -> List[Dict[str, Any]]:
    """按 id 合并：只更新可编辑文本，保留已生成的图片/视频与状态。"""
    olds = {it.get("id"): it for it in old_list or [] if it.get("id")}
    out = []
    for idx, raw in enumerate(new_list or []):
        if not isinstance(raw, dict):
            continue
        iid = str(raw.get("id") or "") or new_id(kind[0])
        item = dict(olds.get(iid) or {})
        item["id"] = iid
        for f in EDIT_FIELDS:
            if f in raw:
                item[f] = str(raw.get(f) or "")
        if "duration" in raw:
            try:
                item["duration"] = max(1.0, min(15.0, float(raw["duration"])))
            except Exception:
                pass
        if kind == "shots":
            item["index"] = idx + 1
            item.setdefault("duration", 5.0)
            item.setdefault("video", None)
        item.setdefault("status", "idle")
        item.setdefault("image", None)
        out.append(item)
    return out


def find_item(p: Dict[str, Any], kind: str, item_id: str) -> Optional[Dict[str, Any]]:
    for it in p.get(kind) or []:
        if it.get("id") == item_id:
            return it
    return None


def ratio_size(ratio: str, fallback: str) -> tuple:
    try:
        w, h = [int(x) for x in str(ratio).split("x")]
        return w, h
    except Exception:
        w, h = [int(x) for x in fallback.split("x")]
        return w, h


def asset_image_prompt(p: Dict[str, Any], kind: str, item: Dict[str, Any]) -> str:
    style = (p.get("style") or "").strip()
    name = (item.get("name") or "").strip()
    head = {
        "characters": f"角色设定图，角色：{name}",
        "props": f"道具设定图，道具：{name}",
        "locations": f"场景概念图，场景：{name}",
        "shots": f"分镜画面：{item.get('title') or ''}",
    }[kind]
    body = (item.get("prompt") or item.get("desc") or "").strip()
    parts = [x for x in (style, head, body) if x]
    if kind == "characters":
        parts.append("全身立绘，正面，干净背景，角色一致性")
    elif kind == "props":
        parts.append("单体静物，白底或纯色背景，细节清晰")
    elif kind == "locations":
        parts.append("广角，空镜，无人物，环境氛围完整")
    elif kind == "shots":
        parts.append("电影分镜构图，画面清晰，故事感")
    return "，".join(parts)


def shot_video_prompt(p: Dict[str, Any], shot: Dict[str, Any]) -> str:
    style = (p.get("style") or "").strip()
    body = (shot.get("prompt") or shot.get("desc") or "").strip()
    camera = (shot.get("camera") or "").strip()
    parts = [x for x in (style, body, camera and f"运镜：{camera}", "动作自然连贯，画面稳定") if x]
    return "，".join(parts)


def output_record(out: Dict[str, Any]) -> Dict[str, str]:
    return {"filename": out.get("filename", ""), "subfolder": out.get("subfolder", ""),
            "type": out.get("type", "output")}


def copy_output_to_input(img: Dict[str, Any], pid: str, name: str) -> str:
    src = (OUTPUT_DIR / (img.get("subfolder") or "") / img["filename"]).resolve()
    if not str(src).startswith(str(OUTPUT_DIR.resolve())) or not src.is_file():
        raise RuntimeError("分镜图文件不存在，无法生成视频")
    rel = Path("manga") / pid
    dst_dir = INPUT_DIR / rel
    dst_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst_dir / name)
    return f"manga/{pid}/{name}"


def task_item_label(kind: str, item: Dict[str, Any], media: str) -> str:
    name = item.get("name") or item.get("title") or item.get("id")
    if kind == "shots":
        return f"分镜 {item.get('index') or ''} · {name} · {'视频' if media == 'video' else '分镜图'}"
    return f"{ASSET_KIND_LABEL.get(kind, kind)} · {name}"


async def _run_job(payload: Dict[str, Any], timeout: float = 3600.0) -> Dict[str, Any]:
    res = await _submit(payload)
    return await _wait_job(res["prompt_id"], timeout=timeout)


async def _run_project_task(pid: str, stage: str, opts: Dict[str, Any]) -> None:
    """按阶段串行执行：每完成一项写回项目并广播；任何时刻只有一个模型驻留。"""
    global project_task, last_loaded_class, last_loaded_engine
    task = project_task or {}
    try:
        p = load_project(pid)
        s = p.setdefault("settings", default_settings())
        for k in ("image_engine", "video_engine", "image_ratio", "video_ratio", "aspect"):
            if opts.get(k):
                s[k] = str(opts[k])
        if opts.get("duration") is not None:
            s["duration"] = max(1.0, min(15.0, float(opts["duration"])))
        if opts.get("steps") is not None:
            s["steps"] = max(1, min(60, int(opts["steps"])))
        save_project(p)
        force = bool(opts.get("force"))

        tasks: List[Dict[str, Any]] = []
        if stage in ("setup", "full"):
            for kind in ("characters", "props", "locations"):
                for item in p.get(kind) or []:
                    tasks.append({"kind": kind, "item": item, "type": "image"})
        elif stage in ("characters", "props", "locations"):
            for item in p.get(stage) or []:
                tasks.append({"kind": stage, "item": item, "type": "image"})
        if stage in ("storyboard", "full"):
            for shot in p.get("shots") or []:
                tasks.append({"kind": "shots", "item": shot, "type": "image"})
        if stage == "videos" or stage == "full":
            for shot in p.get("shots") or []:
                tasks.append({"kind": "shots", "item": shot, "type": "video"})
        if stage == "single":
            kind = str(opts.get("kind") or "")
            item = find_item(p, KIND_LISTS.get(kind, ""), str(opts.get("item_id") or ""))
            if not item:
                raise HTTPException(status_code=404, detail="条目不存在")
            tasks = [{"kind": KIND_LISTS[kind], "item": item, "type": opts.get("media") or "image"}]

        if not force:
            filtered = []
            for t in tasks:
                item, media = t["item"], t["type"]
                if media == "image" and item.get("image"):
                    continue
                if media == "video":
                    if item.get("video"):
                        continue
                    # 单独跑视频阶段时要求已有分镜图；full 会先出图，这里不能提前跳过
                    if stage == "videos" and not item.get("image"):
                        continue
                filtered.append(t)
            tasks = filtered

        task.update({"total": len(tasks), "done": 0, "current": "准备中" if tasks else "没有待生成项",
                     "status": "running", "errors": 0, "error": None})
        await broadcast({"type": "project", "project_id": pid, "task": dict(task)})
        if not tasks:
            task.update({"status": "done", "current": "没有待生成项"})
            return

        has_video = any(t["type"] == "video" for t in tasks)
        for i, t in enumerate(tasks):
            if task.get("cancel"):
                task.update({"status": "cancelled", "current": "已取消"})
                break
            kind, item, media = t["kind"], t["item"], t["type"]
            task.update({"done": i, "current": task_item_label(kind, item, media)})
            await broadcast({"type": "project", "project_id": pid, "task": dict(task)})

            p = load_project(pid)
            live = find_item(p, kind, item.get("id")) or item
            try:
                if media == "image":
                    w, h = ratio_size(p["settings"].get("image_ratio"), "1344x768")
                    payload = {
                        "engine": p["settings"].get("image_engine", "flux3"),
                        "mode": "t2i",
                        "prompt": asset_image_prompt(p, kind, live),
                        "width": w, "height": h,
                        "steps": p["settings"].get("steps", 15),
                        "seed": -1,
                        "prefix": f"manga/{pid}/{kind[:4]}_{live['id']}",
                        "project": pid,
                        "asset": {"kind": kind, "id": live["id"], "media": "image"},
                        "unload_after": stage == "single",
                    }
                else:
                    img = live.get("image")
                    if not img:
                        raise RuntimeError("缺少分镜图，先生成分镜图")
                    w, h = ratio_size(p["settings"].get("video_ratio"), "1344x768")
                    engine = p["settings"].get("video_engine", "h3")
                    first = copy_output_to_input(img, pid, f"shot_{live.get('index')}_{live['id']}.png")
                    payload = {
                        "engine": engine,
                        "mode": "i2v",
                        "prompt": shot_video_prompt(p, live),
                        "style_lora": p["settings"].get("style_lora") or "none",
                        "width": w, "height": h,
                        "duration": float(live.get("duration") or p["settings"].get("duration") or 5),
                        "steps": 20,
                        "seed": -1,
                        "turbo": False,
                        "sparse_tau": 1.3 if engine in ("h3", "ltx") else None,
                        "first_frame": first,
                        "prefix": f"manga/{pid}/shot_{live.get('index')}_{live['id']}_v",
                        "project": pid,
                        "asset": {"kind": kind, "id": live["id"], "media": "video"},
                        "unload_after": False,
                    }
                job = await _run_job(payload)
                if job.get("status") != "done" or not job.get("outputs"):
                    raise RuntimeError(job.get("error") or "生成失败，无输出")
                out = output_record(job["outputs"][0])
                p = load_project(pid)
                live = find_item(p, kind, item.get("id"))
                if live is not None:
                    live["image" if media == "image" else "video"] = out
                    live["status"] = "done"
                    live.pop("error", None)
                save_project(p)
            except HTTPException as exc:
                if exc.status_code == 409:
                    raise
                task["errors"] = int(task.get("errors") or 0) + 1
                p = load_project(pid)
                live = find_item(p, kind, item.get("id"))
                if live is not None:
                    live["status"] = "error"
                    live["error"] = str(exc.detail)[:300]
                    save_project(p)
            except Exception as exc:  # noqa: BLE001
                task["errors"] = int(task.get("errors") or 0) + 1
                p = load_project(pid)
                live = find_item(p, kind, item.get("id"))
                if live is not None:
                    live["status"] = "error"
                    live["error"] = str(exc)[:300]
                    save_project(p)
            await broadcast({"type": "project", "project_id": pid,
                             "project": safe_project(pid), "task": dict(task)})

        if task.get("status") == "running":
            task.update({"done": task.get("total") or 0, "status": "done",
                         "current": "全部完成" if not task.get("errors") else f"完成，{task['errors']} 项失败"})
        if not has_video:
            await comfy_free()
            last_loaded_class = None
            last_loaded_engine = None
            await broadcast({"type": "resident", "engine": None})
    except HTTPException as exc:
        task.update({"status": "error", "error": str(exc.detail)[:300], "current": "已中止"})
    except Exception as exc:  # noqa: BLE001
        task.update({"status": "error", "error": str(exc)[:300], "current": "已中止"})
    finally:
        task["finished"] = time.time()
        await broadcast({"type": "project", "project_id": pid,
                         "project": safe_project(pid), "task": dict(task)})


@app.get("/api/styles")
async def styles_list():
    """画面风格 LoRA 下拉：仅返回在 nvfp4 底座上实测可加载的条目。"""
    return {"styles": [dict(s) for s in STYLE_LORAS]}


@app.get("/api/projects")
async def projects_list():
    items = []
    for f in PROJECTS_DIR.glob("*.json"):
        try:
            items.append(project_summary(json.loads(f.read_text())))
        except Exception:
            continue
    items.sort(key=lambda x: x.get("updated") or 0, reverse=True)
    return {"projects": items}


@app.post("/api/projects")
async def project_create(payload: Dict[str, Any]):
    p = new_project(str(payload.get("title") or ""))
    save_project(p)
    return p


@app.get("/api/projects/{pid}")
async def project_get(pid: str):
    return load_project(pid)


@app.put("/api/projects/{pid}")
async def project_update(pid: str, payload: Dict[str, Any]):
    p = load_project(pid)
    if "title" in payload:
        p["title"] = str(payload.get("title") or "").strip() or "未命名漫剧"
    if "style" in payload:
        p["style"] = str(payload.get("style") or "")
    if isinstance(payload.get("settings"), dict):
        s = p.setdefault("settings", default_settings())
        for k in ("image_engine", "video_engine", "aspect", "image_ratio", "video_ratio"):
            if payload["settings"].get(k):
                s[k] = str(payload["settings"][k])
        if "style_lora" in payload["settings"]:
            s["style_lora"] = str(payload["settings"].get("style_lora") or "none")
        try:
            if payload["settings"].get("duration") is not None:
                s["duration"] = max(1.0, min(15.0, float(payload["settings"]["duration"])))
            if payload["settings"].get("steps") is not None:
                s["steps"] = max(1, min(60, int(payload["settings"]["steps"])))
        except Exception:
            pass
    if isinstance(payload.get("script"), dict):
        sc = payload["script"]
        p["script"] = {
            "raw": str(sc.get("raw") or ""),
            "logline": str(sc.get("logline") or ""),
            "scenes": [normalize_scene(x, i) for i, x in enumerate(sc.get("scenes") or [])
                       if isinstance(x, dict)],
        }
    for key in ("characters", "props", "locations", "shots"):
        if key in payload:
            p[key] = merge_items(p.get(key), payload[key], key)
    save_project(p)
    return p


@app.delete("/api/projects/{pid}")
async def project_delete(pid: str):
    path = project_path(pid)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="项目不存在")
    path.unlink()
    return {"ok": True}


@app.post("/api/projects/{pid}/upload")
async def project_upload(pid: str, kind: str = Form(...), item_id: str = Form(...),
                         file: UploadFile = File(...)):
    p = load_project(pid)
    kind_list = KIND_LISTS.get(kind)
    if not kind_list:
        raise HTTPException(status_code=400, detail="未知条目类型")
    item = find_item(p, kind_list, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="条目不存在")
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
        raise HTTPException(status_code=400, detail="仅支持 png / jpg / webp 图片")
    rel = Path("manga") / pid / "uploads"
    dst_dir = OUTPUT_DIR / rel
    dst_dir.mkdir(parents=True, exist_ok=True)
    name = f"{item_id}_{safe_name(file.filename or 'image' + ext)}"
    if not name.lower().endswith(ext):
        name += ext
    with (dst_dir / name).open("wb") as f:
        while chunk := await file.read(1024 * 1024 * 8):
            f.write(chunk)
    item["image"] = {"filename": name, "subfolder": str(rel), "type": "output"}
    item["status"] = "done"
    save_project(p)
    await broadcast({"type": "project", "project_id": pid, "project": p, "task": project_task})
    return {"ok": True, "item": item}


@app.get("/api/projects/{pid}/batch")
async def project_batch_status(pid: str):
    if project_task and project_task.get("project_id") == pid:
        return {"task": project_task}
    return {"task": None}


@app.post("/api/projects/{pid}/batch")
async def project_batch(pid: str, payload: Dict[str, Any]):
    global project_task
    stage = str(payload.get("stage") or "setup")
    allowed = {"setup", "characters", "props", "locations", "storyboard", "videos", "full", "single"}
    if stage not in allowed:
        raise HTTPException(status_code=400, detail="未知阶段")
    load_project(pid)
    async with project_task_lock:
        if llm_busy:
            raise HTTPException(status_code=409, detail="本地文本模型正在运行，请稍后")
        if project_task and project_task.get("status") == "running":
            raise HTTPException(status_code=409, detail="已有漫剧任务在运行，请等它结束")
        if inflight or await comfy_queue_len():
            raise HTTPException(status_code=409, detail="已有生成任务在运行，请等它结束")
        project_task = {
            "project_id": pid, "stage": stage, "status": "running", "total": 0, "done": 0,
            "current": "准备中", "started": time.time(), "cancel": False, "error": None, "errors": 0,
        }
        asyncio.create_task(_run_project_task(pid, stage, payload))
    return {"ok": True, "task": project_task}


@app.post("/api/projects/{pid}/items/{kind}/{item_id}/generate")
async def project_item_generate(pid: str, kind: str, item_id: str,
                                payload: Optional[Dict[str, Any]] = None):
    payload = dict(payload or {})
    body = {"stage": "single", "kind": kind, "item_id": item_id,
            "media": payload.pop("media", "image"), "force": True, **payload}
    return await project_batch(pid, body)


@app.post("/api/projects/{pid}/batch/cancel")
async def project_batch_cancel(pid: str):
    if project_task and project_task.get("project_id") == pid and project_task.get("status") == "running":
        project_task["cancel"] = True
        return {"ok": True}
    raise HTTPException(status_code=404, detail="没有正在运行的漫剧任务")


@app.get("/api/llm/health")
async def llm_health():
    active = await _active_text_backend()
    return {"up": bool(active), "busy": llm_busy,
            "model": active["model"] if active else VLLM_MODEL,
            "base": active["base"] if active else VLLM_BASE}


async def _systemctl(action: str, unit: str) -> None:
    env = dict(os.environ)
    uid = os.getuid()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    env.setdefault("HOME", str(Path.home()))
    proc = await asyncio.create_subprocess_exec(
        "systemctl", "--user", action, unit,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env)
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"systemctl {action} {unit} 失败: {err.decode()[:300]}")


async def _backend_up(backend: Dict[str, str]) -> bool:
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(backend["base"] + "/models",
                             timeout=aiohttp.ClientTimeout(total=4)) as r:
                if r.status != 200:
                    return False
                data = await r.json()
                return any(m.get("id") == backend["model"] for m in data.get("data") or [])
    except Exception:
        return False


async def _active_text_backend() -> Optional[Dict[str, str]]:
    for backend in TEXT_BACKENDS:
        if await _backend_up(backend):
            return backend
    return None


async def _ensure_text_backend() -> Dict[str, str]:
    """文本模型常驻：优先 35B-A3B，启动失败再退到 27B。不会触碰图片/视频模型。"""
    active = await _active_text_backend()
    if active:
        return active
    for backend in TEXT_BACKENDS:
        await _systemctl("start", backend["unit"])
        for _ in range(150):
            if await _backend_up(backend):
                return backend
            await asyncio.sleep(4)
        await _systemctl("stop", backend["unit"])
    raise HTTPException(status_code=504, detail="本地文本模型启动失败（35B / 27B 均不可用）")


def parse_json_obj(text: str) -> Dict[str, Any]:
    t = (text or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    try:
        return json.loads(t)
    except Exception:
        i, j = t.find("{"), t.rfind("}")
        if i >= 0 and j > i:
            try:
                return json.loads(t[i:j + 1])
            except Exception:
                pass
    raise RuntimeError("AI 返回的内容不是合法 JSON，请重试")


def apply_split(p: Dict[str, Any], data: Dict[str, Any], raw_text: str) -> None:
    style = (p.get("style") or "").strip()
    p.setdefault("script", {})
    p["script"]["raw"] = raw_text
    if data.get("logline"):
        p["script"]["logline"] = str(data["logline"])
    scenes = [normalize_scene(x, i) for i, x in enumerate(data.get("scenes") or []) if isinstance(x, dict)]
    if scenes:
        p["script"]["scenes"] = scenes

    for key in ("characters", "props", "locations"):
        incoming = data.get(key) or []
        if not isinstance(incoming, list):
            continue
        olds = {str(it.get("name") or ""): it for it in p.get(key) or []}
        merged = []
        for raw in incoming:
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name") or "").strip()
            if not name:
                continue
            item = dict(olds.get(name) or {})
            item.update({"id": item.get("id") or new_id(key[0]), "name": name,
                         "desc": str(raw.get("desc") or ""),
                         "prompt": str(raw.get("prompt") or ""),
                         "status": item.get("status") or "idle",
                         "image": item.get("image")})
            if not item["prompt"]:
                item["prompt"] = "，".join(x for x in (style, name, item["desc"]) if x)
            merged.append(item)
        if merged:
            p[key] = merged

    incoming_shots = data.get("shots") or []
    if isinstance(incoming_shots, list) and incoming_shots:
        old_shots = {it.get("index"): it for it in p.get("shots") or []}
        shots = []
        for i, raw in enumerate(incoming_shots):
            if not isinstance(raw, dict):
                continue
            old = old_shots.get(i + 1) or {}
            desc = str(raw.get("desc") or "")
            keep = old if old.get("desc") == desc else {}
            try:
                duration = max(1.0, min(15.0, float(raw.get("duration") or 5)))
            except Exception:
                duration = 5.0
            shots.append({
                "id": keep.get("id") or new_id("k"),
                "index": i + 1,
                "scene": str(raw.get("scene") or ""),
                "title": str(raw.get("title") or f"镜头 {i + 1}"),
                "desc": desc,
                "camera": str(raw.get("camera") or ""),
                "dialogue": str(raw.get("dialogue") or ""),
                "duration": duration,
                "prompt": str(raw.get("prompt") or ""),
                "image": keep.get("image"),
                "video": keep.get("video"),
                "status": keep.get("status") or "idle",
            })
        if shots:
            p["shots"] = shots


@app.post("/api/projects/{pid}/split")
async def project_split(pid: str, payload: Dict[str, Any]):
    global llm_busy
    p = load_project(pid)
    text = str(payload.get("text") or (p.get("script") or {}).get("raw") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="请先填写剧本内容")
    async with project_task_lock:
        if llm_busy:
            raise HTTPException(status_code=409, detail="AI 拆分正在进行中")
        if project_task and project_task.get("status") == "running":
            raise HTTPException(status_code=409, detail="漫剧任务正在运行，请等它结束")
        if inflight or await comfy_queue_len():
            raise HTTPException(status_code=409, detail="已有生成任务在运行，请等它结束再拆分剧本")
        llm_busy = True
    try:
        backend = await _ensure_text_backend()
        user_prompt = f"【统一视觉风格】{p.get('style') or '未指定'}\n\n【剧本正文】\n{text}"
        timeout = aiohttp.ClientTimeout(total=900)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.post(backend["base"] + "/chat/completions", json={
                "model": backend["model"],
                "messages": [{"role": "system", "content": SPLIT_SYSTEM},
                             {"role": "user", "content": user_prompt}],
                "temperature": 0.2,
                "max_tokens": 8192,
                "response_format": {"type": "json_object"},
                # Qwen 混合思考模型：拆解任务不需要思维链，关闭思考以直接输出 JSON
                "chat_template_kwargs": {"enable_thinking": False},
            }) as r:
                text_body = await r.text()
                if r.status != 200:
                    raise RuntimeError(f"文本模型返回 {r.status}: {text_body[:300]}")
                msg = ((json.loads(text_body).get("choices") or [{}])[0].get("message") or {})
        content = msg.get("content") or ""
        if not content.strip():
            content = msg.get("reasoning_content") or ""
        print(f"[split] raw={content[:1500]!r}", flush=True)
        try:
            data = parse_json_obj(content)
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=f"{exc}；模型原始返回前 120 字：{content[:120]}")
        apply_split(p, data, text)
        save_project(p)
        await broadcast({"type": "project", "project_id": pid, "project": p, "task": project_task})
        return {"ok": True, "project": p}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"AI 拆分失败：{exc}")
    finally:
        llm_busy = False
        await broadcast({"type": "llm", "state": "resident"})


# ==================== Toonflow 本地模型接入 ====================
# Toonflow 的图片/视频供应商与文本供应商都经这里，单模型串行由工作台统一保证。

MEDIA_BASE = os.environ.get("WORKBENCH_PUBLIC_BASE", "http://127.0.0.1:8100/gw")


def _request_root(request: Request) -> str:
    """媒体根地址：只取挂载前缀（/gw），返回相对路径——
    同源页面（127.0.0.1 / 内网 IP / nginx 域名）都能正确解析，避免内网绝对地址泄漏到外网。"""
    return request.scope.get("root_path", "").rstrip("/")

MEDIA_SIZES: Dict[str, Dict[str, tuple]] = {
    "flux3": {"16:9": (1344, 768), "1:1": (1024, 1024), "9:16": (768, 1344), "4:3": (1024, 768)},
    "ltx": {"16:9": (1280, 704), "9:16": (704, 1280), "1:1": (1024, 1024), "3:2": (1152, 704)},
}

MODEL_CATALOG = {
    "images": [
        {"id": "tela", "label": "tela H3-Image（本地 NVFP4）",
         "ratios": ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"], "durations": []},
        {"id": "flux3", "label": "FLUX.3 Klein", "ratios": list(MEDIA_SIZES["flux3"])},
    ],
    "videos": [
        {"id": "ltx", "label": "LTX-2.5", "ratios": list(MEDIA_SIZES["ltx"]), "durations": [5, 6, 8, 10]},
        {"id": "tela", "label": "tela 引擎（本地 H3 极速）",
         "ratios": ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"], "durations": [5, 8, 10, 12, 15]},
        {"id": "seedance", "label": "Seedance 2.0 Fast（云端）",
         "ratios": ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"], "durations": [5, 8, 10, 12, 15]},
    ],
}


def _media_size(engine: str, ratio: str, size: str) -> tuple:
    table = MEDIA_SIZES.get(engine) or {}
    hit = table.get(ratio)
    if hit:
        return hit
    if size and re.fullmatch(r"\d{3,4}x\d{3,4}", size):
        w, h = (int(x) for x in size.split("x"))
        if w % CANVAS_MULTIPLE == 0 and h % CANVAS_MULTIPLE == 0:
            return w, h
    return next(iter(table.values())) if table else (1024, 1024)


def _media_url(out: Dict[str, Any], root: str = "") -> str:
    query = urllib.parse.urlencode({
        "filename": out.get("filename", ""),
        "subfolder": out.get("subfolder", ""),
        "type": out.get("type", "output"),
    })
    return f"{(root or MEDIA_BASE).rstrip('/')}/api/media?{query}"


async def _store_first_frame(payload: Dict[str, Any]) -> Optional[str]:
    raw = payload.get("first_frame")
    data: bytes = b""
    ext = "png"
    if isinstance(raw, str) and raw.strip():
        if raw.startswith("data:"):
            header, _, body = raw.partition(",")
            m = re.search(r"data:image/(\w+)", header)
            ext = (m.group(1) if m else "png").replace("jpeg", "jpg")
            data = base64.b64decode(body)
        else:
            data = base64.b64decode(raw)
    elif payload.get("first_frame_url"):
        async with aiohttp.ClientSession() as s:
            async with s.get(str(payload["first_frame_url"]),
                             timeout=aiohttp.ClientTimeout(total=60)) as r:
                if r.status != 200:
                    raise HTTPException(status_code=400, detail=f"首帧下载失败: {r.status}")
                data = await r.read()
    if not data:
        return None
    if len(data) > 40 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="首帧图片不能超过 40 MB")
    folder = INPUT_DIR / "toonflow"
    folder.mkdir(parents=True, exist_ok=True)
    name = f"ff_{uuid.uuid4().hex[:12]}.{ext}"
    (folder / name).write_bytes(data)
    return f"toonflow/{name}"


POOL_BASE = os.environ.get("CLOUD_MEDIA_URL", "http://127.0.0.1:8012")
TELA_BIN = os.environ.get("TELA_BIN", str(MANJU_ROOT / "tools" / "tela" / "build" / "tela"))
TELA_MODELS = os.environ.get("TELA_MODELS", os.path.expanduser("~/.tela/models"))
TELA_CKPT = "minimax_h3_fl2va_tela_nvfp4.safetensors"
TELA_IMG_CKPT = "minimax_h3_image_tela_nvfp4.safetensors"
TELA_REF2VA_CKPT = "minimax_h3_ref2va_tela_nvfp4.safetensors"
TELA_LORA = "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors"
TELA_REF2V_LORA = "minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors"
TELA_SIZES = {"16:9": (1376, 768), "9:16": (768, 1376), "1:1": (768, 768),
              "4:3": (1024, 768), "3:4": (768, 1024), "21:9": (1792, 768)}

# 画面风格 LoRA：只收录在平台实际精度（nvfp4 底座 + :branch）上实测可加载的条目，
# 验证脚本 experiments/h3-lora-lab/verify_loras.py，结果 verified.json。
# 字段：id（前端下拉值）/ label（中文名）/ file（~/.tela/models/loras 下文件名）/
#       trigger（自动拼到提示词开头）/ strength（默认强度）/ hint（下拉说明）
STYLE_LORAS = [
    {"id": "none", "label": "默认 · 不加风格 LoRA", "file": "", "trigger": "", "strength": 1.0,
     "hint": "原始 H3 写实画面"},
    {"id": "studio1939s", "label": "1930s 手绘动画（强）", "file": "style_studio1939_strong.safetensors",
     "trigger": "gulliv3r", "strength": 1.0, "hint": "赛璐璐平涂 + 手绘背景，偏暗"},
    {"id": "studio1939l", "label": "1930s 绘本水粉（轻）", "file": "style_studio1939_light.safetensors",
     "trigger": "gulliv3r", "strength": 1.0, "hint": "笔触更细，细节保留更好"},
    {"id": "lineart", "label": "线稿动漫", "file": "style_lineart_anime_attn.safetensors",
     "trigger": "", "strength": 1.0, "hint": "线稿 + 平涂；已裁掉 adaln 分支适配 pruned 底座"},
    {"id": "vhs", "label": "80s 录像带 VHS", "file": "style_vhs_vh5tape_comfyui.safetensors",
     "trigger": "vh5tape, worn VHS tape recording with visible tape damage", "strength": 1.0,
     "hint": "低对比、青绿偏色、磁带嘶声"},
    {"id": "pixel16", "label": "16bit 像素动画", "file": "style_pixel16bit.safetensors",
     "trigger": "16-bit pixel art", "strength": 1.0, "hint": "SNES 过场动画质感"},
    {"id": "retro70s", "label": "70s 复古卡通", "file": "style_retro_toon_70s.safetensors",
     "trigger": "70s retro cartoon", "strength": 1.0, "hint": "粗糙线条 + 有限色板"},
    {"id": "handdrawn", "label": "手绘动画", "file": "style_hand_drawn.safetensors",
     "trigger": "hand-drawn animation", "strength": 1.0, "hint": "铅笔线条 + 水彩上色"},
    {"id": "lowpoly", "label": "低多边形 3D", "file": "style_low_poly.safetensors",
     "trigger": "low poly", "strength": 1.0, "hint": "PS1 游戏过场感"},
    {"id": "anime2d", "label": "2D 赛璐璐动漫", "file": "style_anime2d.safetensors",
     "trigger": "2d anime style", "strength": 1.0, "hint": "日式 TV 动画平涂，实测效果最好"},
    {"id": "claymation", "label": "粘土定格", "file": "style_claymation.safetensors",
     "trigger": "claymation, stop motion", "strength": 1.0, "hint": "橡皮泥质感 + 定格抖动"},
    {"id": "monet", "label": "莫奈印象派油画", "file": "style_monet_oil.safetensors",
     "trigger": "monetstyle", "strength": 1.0, "hint": "可见笔触 + 柔光"},
    {"id": "horror80s", "label": "80s 恐怖片胶片", "file": "era_1980s_horror.safetensors",
     "trigger": "1980s horror movie still", "strength": 1.0, "hint": "颗粒 + 暗角 + 冷绿调"},
    {"id": "realism", "label": "真人写实（人物）", "file": "quality_realism_people.safetensors",
     "trigger": "r34l1sm", "strength": 1.0, "hint": "皮肤纹理与微表情；纯风景会压暗"},
    {"id": "facial", "label": "面部特写写实", "file": "quality_facial_realism_closeup_tela.safetensors",
     "trigger": "Facial Realism:", "strength": 0.9, "hint": "近景人脸更真"},
    {"id": "animemotion", "label": "动漫运动强化", "file": "motion_anime_i2v_tela.safetensors",
     "trigger": "", "strength": 0.8, "hint": "动漫式动势，配动漫风格用"},
    {"id": "camera", "label": "可控运镜", "file": "cam_camera_motion.safetensors",
     "trigger": "camera motion", "strength": 0.9, "hint": "推拉摇移跟，减少随机环绕"},
    {"id": "orbit", "label": "360° 环绕", "file": "cam_orbit_360_flf.safetensors",
     "trigger": "360 orbit", "strength": 1.0, "hint": "整圈环绕，适合产品/场景展示"},
    {"id": "thirdperson", "label": "第三人称视角", "file": "view_third_person.safetensors",
     "trigger": "third person view", "strength": 1.0, "hint": "过肩/游戏视角"},
    {"id": "swap", "label": "角色替换", "file": "swap_character.safetensors",
     "trigger": "", "strength": 1.0, "hint": "参考生视频下替换主角"},
    {"id": "speed", "label": "动作速度滑杆", "file": "motion_speed_slider.safetensors",
     "trigger": "", "strength": 1.0, "hint": "只改动作快慢，不改画风"},
]
STYLE_LORA_BY_ID = {s["id"]: s for s in STYLE_LORAS}


def _style_lora(name: str) -> Optional[Dict[str, Any]]:
    """按 id（也兼容传文件名）取风格 LoRA 配置；none/空返回 None。"""
    key = (name or "").strip()
    if not key or key.lower() == "none":
        return None
    if key in STYLE_LORA_BY_ID:
        cfg = STYLE_LORA_BY_ID[key]
        return cfg if cfg.get("file") else None
    stem = Path(key).stem
    for cfg in STYLE_LORAS:
        if cfg.get("file") and Path(cfg["file"]).stem == stem:
            return cfg
    return None


# 生图统一最高画质：短边 1440（2K），与视频输出尺寸分开，视频仍按上面的 TELA_SIZES 出片
TELA_IMAGE_SIZES = {"16:9": (2560, 1440), "9:16": (1440, 2560), "1:1": (2048, 2048),
                    "4:3": (2048, 1536), "3:4": (1536, 2048), "21:9": (2560, 1088)}
TELA_IMAGE_MIN_STEPS = 6      # PDD 蒸馏满血步数，低于它一律按 6 跑
# 参考图编码分辨率：1mp 会把脸压糊，2mp 是画质/耗时平衡点，可用环境变量覆盖
TELA_REF_SIZE = os.environ.get("TELA_REF_SIZE", "2mp")

# 本地模型串行闸门：tela 每渲染一次都会整份加载权重，图片、封面、视频必须排队执行，
# 否则与常驻的 Qwen4 叠加会挤爆统一内存。进程内用 asyncio 锁，多进程用文件锁兜底。
MEDIA_GATE_FILE = ROOT / "logs" / "media-gate.lock"
MEDIA_MIN_FREE_MB = int(os.environ.get("LOCAL_MIN_FREE_MB", "4096"))
# 文本模型长期常驻（大脑），与媒体模型并行，不参与媒体排队、也不允许被卸载。
# 媒体侧只做两件事：不同视频任务按提交顺序串行；图片/视频模型切换前释放上一个，避免共存 OOM。
TEXT_METRICS_URL = os.environ.get("LOCAL_TEXT_METRICS_URL", "http://127.0.0.1:8000/metrics")
media_gate = asyncio.Lock()
_gate_busy_since = 0.0
media_waiters = 0
_last_media_family: Optional[str] = None


async def _text_activity() -> Optional[tuple[int, int]]:
    """读取 vLLM 指标，返回（执行中, 排队中）请求数；读不到返回 None。"""
    try:
        timeout = aiohttp.ClientTimeout(total=2)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(TEXT_METRICS_URL) as response:
                if response.status != 200:
                    return None
                text = await response.text()
    except Exception:  # noqa: BLE001
        return None
    running = waiting = 0
    for line in text.splitlines():
        if line.startswith("vllm:num_requests_running{"):
            try:
                running += int(float(line.rsplit(" ", 1)[-1]))
            except ValueError:
                pass
        elif line.startswith("vllm:num_requests_waiting{"):
            try:
                waiting += int(float(line.rsplit(" ", 1)[-1]))
            except ValueError:
                pass
    return running, waiting


def _free_mb() -> int:
    """当前可用内存（MB）；读不到返回 0，调用方按未知处理。"""
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except Exception:  # noqa: BLE001
        pass
    return 0


@asynccontextmanager
async def media_slot(kind: str):
    """本地媒体任务全局串行：不同视频之间按提交顺序排队；图片/视频模型不共存。"""
    global _gate_busy_since, media_waiters, _last_media_family
    media_waiters += 1
    try:
        if media_gate.locked():
            print(f"[gate] {kind} 排队：等待前面的媒体任务结束", flush=True)
        async with media_gate:
            handle = None
            try:
                MEDIA_GATE_FILE.parent.mkdir(parents=True, exist_ok=True)
                handle = open(MEDIA_GATE_FILE, "a+")
                while True:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        await asyncio.sleep(1.0)
            except Exception:  # noqa: BLE001
                if handle:
                    handle.close()
                handle = None
            wait_start = time.time()
            family = "image" if kind.startswith("生图") else "video" if kind.startswith("生视频") else None
            # tela 是独立进程；启动前清掉 ComfyUI 驻留权重，避免两套媒体模型同时占显存。
            if "tela" in kind or (family and _last_media_family and family != _last_media_family):
                print(f"[gate] {kind} 先释放上一套媒体模型，避免图片/视频共存", flush=True)
                await comfy_free()
            if family:
                _last_media_family = family
            while True:
                avail = _free_mb()
                if not avail or avail >= MEDIA_MIN_FREE_MB or time.time() - wait_start > 900:
                    break
                print(f"[gate] 可用内存 {avail}MB < {MEDIA_MIN_FREE_MB}MB，等待回收…", flush=True)
                await asyncio.sleep(5)
            _gate_busy_since = time.time()
            print(f"[gate] {kind} 开始（可用内存 {_free_mb()}MB，排队 {time.time() - wait_start:.0f}s）", flush=True)
            try:
                yield
            finally:
                cost = time.time() - _gate_busy_since
                print(f"[gate] {kind} 结束，占用 {cost:.0f}s", flush=True)
                if handle:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_UN)
                    finally:
                        handle.close()
    finally:
        media_waiters -= 1


def _pool_key() -> str:
    key = (os.environ.get("CLOUD_MEDIA_API_KEY") or "").strip()
    if key:
        return key
    envf = (os.environ.get("CLOUD_MEDIA_ENV_FILE") or "").strip()
    if not envf:
        return ""
    try:
        for line in Path(envf).read_text(encoding="utf-8").splitlines():
            if line.startswith("CLOUD_MEDIA_API_KEY="):
                return line.split("=", 1)[1].split(",")[0].strip()
    except OSError:
        pass
    return ""


async def _tela_video(payload: Dict[str, Any], root: str = "") -> Dict[str, Any]:
    """本地 tela 引擎：C++/CUDA 单二进制推理，H3 720p 极速档（int8 + Spark）。"""
    import asyncio as _aio
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="提示词不能为空")
    if not Path(TELA_BIN).exists():
        raise HTTPException(status_code=502, detail=f"tela 可执行文件不存在：{TELA_BIN}")
    style = _style_lora(str(payload.get("style_lora") or ""))
    if style and style["trigger"] and style["trigger"].lower() not in prompt[:80].lower():
        prompt = f"{style['trigger']}, {prompt}"
    ratio = str(payload.get("ratio") or "16:9")
    w, h = TELA_SIZES.get(ratio, (1280, 704))
    w = max(320, (int(payload.get("width") or w) // 32) * 32)
    h = max(320, (int(payload.get("height") or h) // 32) * 32)
    try:
        duration = max(1.0, min(30.0, float(payload.get("duration") or 5)))
    except Exception:
        duration = 5.0
    frames = max(25, min(720, round(duration * 24)))
    fast = bool(payload.get("turbo")) or str(payload.get("tier", "")).lower() == "fast"
    steps = max(1, int(payload.get("steps") or (8 if fast else 20)))
    seed = payload.get("seed", -1)
    seed = int(seed) if seed not in (None, "", -1) else int(time.time() % 2_000_000_000)
    out_dir = OUTPUT_DIR / "tela"
    out_dir.mkdir(parents=True, exist_ok=True)
    name = "tela_" + uuid.uuid4().hex[:10] + ".mp4"
    cmd = [TELA_BIN, "render", "--models", TELA_MODELS, "--checkpoint", TELA_CKPT,
           "--quant", "dit=nvfp4", "--size", f"{w}x{h}", "--frames", str(frames),
           "--steps", str(steps), "--seed", str(seed), "--audio", "generate",
           "--spark", str(payload.get("spark", "on")), "-o", str(out_dir / name),
           "--prompt", prompt]
    # 单次 Spark 只到 651 帧（27.1 秒），再长会退回稠密注意力，耗时呈平方增长。
    # 30 秒（720 帧）必须显式开时间窗：显存恒定、耗时线性；窗口模式会自动关掉 StepCache。
    win = int(payload.get("window_frames") or 0)
    if not win and frames > 600:
        win = 141
    if win:
        overlap = int(payload.get("window_overlap") or 39)
        blend = str(payload.get("window_blend") or "warmup:4:5")
        cmd += ["--window-frames", str(win), "--window-overlap", str(overlap),
                "--window-blend", blend]
        print(f"[tela] 长视频开窗：{win}f / overlap {overlap}f / blend {blend}", flush=True)
    def _save_b64_png(raw: str, prefix: str) -> str:
        folder = INPUT_DIR / "tela"
        folder.mkdir(parents=True, exist_ok=True)
        f = folder / f"{prefix}_{uuid.uuid4().hex[:10]}.png"
        f.write_bytes(base64.b64decode(raw.partition(",")[2]))
        return str(f)

    first = await _store_first_frame(payload)
    first_path = None
    if first:
        fp = Path(first)
        if not fp.is_absolute():
            fp = INPUT_DIR / fp          # _store_first_frame 返回的是 ComfyUI input 的相对路径
        first_path = fp
    last = payload.get("last_frame")
    if isinstance(last, str) and last.startswith("data:"):
        cmd += ["--last-frame", str(_save_b64_png(last, "lf"))]
    ref_paths = [str(_save_b64_png(u, "ref")) for u in (payload.get("reference_images") or [])[:9]
                 if isinstance(u, str) and u.startswith("data:")]
    if ref_paths:
        # 多参考图 → r2v 模式：切换 ref2va 权重，配 4 步 ref2v turbo LoRA
        # tela 不允许 --first-frame 与 --ref 同时出现，首帧改为并入参考图
        if first_path:
            ref_paths.insert(0, str(first_path))
            first_path = None
        i = cmd.index(TELA_CKPT)
        cmd[i] = TELA_REF2VA_CKPT
        if "--lora" in cmd:
            j = cmd.index("--lora"); del cmd[j:j+2]
        if not payload.get("steps"):
            k = cmd.index("--steps")
            cmd[k + 1] = "4"
        for rp in ref_paths:
            cmd += ["--ref", f"{rp}:{TELA_REF_SIZE}"]
        cmd += ["--lora", f"{TELA_REF2V_LORA}:1.0:branch"]
    elif fast or payload.get("lora"):
        cmd += ["--lora", f"{TELA_LORA}:1.0:branch"]
    # 风格 LoRA 只在 FL2VA（文/图生视频）分支叠加：r2v 已换 ref2va 底座，风格 LoRA 与它不同源。
    if style and not ref_paths:
        cmd += ["--lora", f"{style['file']}:{style['strength']}:branch"]
        print(f"[tela] 风格 LoRA：{style['file']} @{style['strength']} branch", flush=True)
    elif style:
        print(f"[tela] 参考生视频模式忽略风格 LoRA：{style['id']}", flush=True)
    if first_path:
        cmd += ["--first-frame", str(first_path)]
    if fast:
        cmd += ["--step-cache", "tea", "--step-cache-thresh", "0.30"]
    env = dict(os.environ)
    env["PATH"] = os.path.expanduser("~/.local/bin") + ":" + env.get("PATH", "")
    env["COMFYUI_MODELS"] = str(COMFY / "models")
    proc = await _aio.create_subprocess_exec(*cmd, stdout=_aio.subprocess.PIPE,
                                             stderr=_aio.subprocess.STDOUT, env=env)
    timeout = float(payload.get("timeout") or 5400)
    try:
        out, _ = await _aio.wait_for(proc.communicate(), timeout=timeout)
    except _aio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise HTTPException(status_code=504, detail=f"tela 渲染超时（{timeout:.0f} 秒）")
    if proc.returncode != 0 or not (out_dir / name).exists():
        txt = (out or b"").decode("utf-8", "ignore")
        tail = txt[:600] + "\n……\n" + txt[-400:]
        raise HTTPException(status_code=502, detail="tela 渲染失败: " + tail)
    return {"videos": [{"url": _media_url({"filename": name, "subfolder": "tela"}, root),
                        "filename": name}]}


async def _pool_video(payload: Dict[str, Any], root: str = "") -> Dict[str, Any]:
    """云端 Seedance：转发给云端媒体服务(8002)，轮询完成后落盘到本地产出目录。"""
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="提示词不能为空")
    body: Dict[str, Any] = {
        "model": str(payload.get("model") or "doubao-seedance-2.0-fast"),
        "prompt": prompt,
        "duration": int(float(payload.get("duration") or 5)),
        "ratio": str(payload.get("ratio") or "16:9"),
    }
    first = payload.get("first_frame")
    if isinstance(first, str) and first.strip():
        body["reference_images"] = [first]
        body["image_url"] = first
    headers = {}
    key = _pool_key()
    if key:
        headers["Authorization"] = "Bearer " + key
    timeout = aiohttp.ClientTimeout(total=None, sock_read=180)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.post(POOL_BASE + "/v1/videos", json=body, headers=headers) as r:
            if r.status not in (200, 202):
                raise HTTPException(status_code=502, detail=f"云端服务受理失败 {r.status}: {(await r.text())[:200]}")
            task = await r.json()
    tid = task.get("id")
    if not tid:
        raise HTTPException(status_code=502, detail=f"云端服务受理返回异常: {task}")
    deadline = time.time() + float(payload.get("timeout") or 1800)
    while time.time() < deadline:
        await asyncio.sleep(10)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
            async with s.get(f"{POOL_BASE}/v1/videos/{tid}", headers=headers) as r:
                info = await r.json() if r.status == 200 else {}
        status = info.get("status")
        if status == "completed":
            folder = OUTPUT_DIR / "pool"
            folder.mkdir(parents=True, exist_ok=True)
            name = f"seedance_{uuid.uuid4().hex[:10]}.mp4"
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=600)) as s:
                async with s.get(f"{POOL_BASE}/v1/videos/{tid}/content", headers=headers) as r:
                    if r.status != 200:
                        raise HTTPException(status_code=502, detail=f"云端成片下载失败 {r.status}")
                    (folder / name).write_bytes(await r.read())
            return {"videos": [{"url": f"{root}/api/media?filename={name}&subfolder=pool", "filename": name}]}
        if status == "failed":
            raise HTTPException(status_code=502, detail="云端生成失败: " + str(info.get("error") or "")[:200])
    raise HTTPException(status_code=504, detail="云端生成超时")


@app.get("/v1/local/models")
async def v1_local_models():
    return MODEL_CATALOG


def _save_b64_image(raw: str, prefix: str) -> str:
    folder = INPUT_DIR / "tela"
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / f"{prefix}_{uuid.uuid4().hex[:10]}.png"
    f.write_bytes(base64.b64decode(raw.partition(",")[2]))
    return str(f)


async def _tela_image(payload: Dict[str, Any], root: str = "") -> Dict[str, Any]:
    """本地 tela 引擎生图：MiniMax-H3-Image NVFP4，6 步蒸馏满血、2K 短边直出。"""
    import asyncio as _aio
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="提示词不能为空")
    if not Path(TELA_BIN).exists():
        raise HTTPException(status_code=502, detail="tela 可执行文件不存在")
    ratio = str(payload.get("ratio") or "16:9")
    w, h = TELA_IMAGE_SIZES.get(ratio, (2048, 2048))
    w = max(320, (int(payload.get("width") or w) // 32) * 32)
    h = max(320, (int(payload.get("height") or h) // 32) * 32)
    steps = max(TELA_IMAGE_MIN_STEPS, int(payload.get("steps") or TELA_IMAGE_MIN_STEPS))
    seed = payload.get("seed", -1)
    seed = int(seed) if seed not in (None, "", -1) else int(time.time() % 2_000_000_000)
    out_dir = OUTPUT_DIR / "tela"
    out_dir.mkdir(parents=True, exist_ok=True)
    name = "tela_" + uuid.uuid4().hex[:10] + ".png"
    cmd = [TELA_BIN, "render", "--models", TELA_MODELS, "--checkpoint", TELA_IMG_CKPT,
           "--quant", "dit=nvfp4", "--image-vae", "auto", "--lora", "none",
           "--size", f"{w}x{h}", "--frames", "1", "--steps", str(steps), "--seed", str(seed),
           "-o", str(out_dir / name), "--prompt", prompt]
    ref_paths = [str(_save_b64_image(u, "ref")) for u in (payload.get("reference_images") or [])[:9]
                 if isinstance(u, str) and u.startswith("data:")]
    for rp in ref_paths:
        cmd += ["--ref", f"{rp}:{TELA_REF_SIZE}"]
    env = dict(os.environ)
    env["PATH"] = os.path.expanduser("~/.local/bin") + ":" + env.get("PATH", "")
    env["COMFYUI_MODELS"] = str(COMFY / "models")
    proc = await _aio.create_subprocess_exec(*cmd, stdout=_aio.subprocess.PIPE,
                                             stderr=_aio.subprocess.STDOUT, env=env)
    timeout = float(payload.get("timeout") or 1800)
    try:
        out, _ = await _aio.wait_for(proc.communicate(), timeout=timeout)
    except _aio.TimeoutError:
        proc.kill(); await proc.communicate()
        raise HTTPException(status_code=504, detail=f"tela 生图超时（{timeout:.0f} 秒）")
    if proc.returncode != 0 or not (out_dir / name).exists():
        txt = (out or b"").decode("utf-8", "ignore")
        raise HTTPException(status_code=502, detail="tela 生图失败: " + txt[:600] + "\n…\n" + txt[-400:])
    return {"images": [{"url": _media_url({"filename": name, "subfolder": "tela"}, root),
                        "filename": name, "width": w, "height": h}]}


@app.post("/v1/local/image")
async def v1_local_image(payload: Dict[str, Any], request: Request):
    # 平台默认统一走 MiniMax（tela H3-Image），不指定引擎时不再落到 flux3
    engine = str(payload.get("engine") or "tela")
    if engine == "tela":
        async with media_slot("生图 tela"):
            return await _tela_image(payload, _request_root(request))
    if engine not in IMAGE_ENGINES:
        raise HTTPException(status_code=400, detail=f"不支持的图片模型: {engine}")
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="提示词不能为空")
    width, height = _media_size(engine, str(payload.get("ratio") or "16:9"),
                                str(payload.get("size") or ""))
    async with media_slot(f"生图 {engine}"):
        res = await _submit({
            "engine": engine, "mode": "t2i", "prompt": prompt, "width": width, "height": height,
            "steps": int(payload.get("steps") or (15 if engine == "flux3" else 20)),
            "seed": int(payload.get("seed", -1)), "unload_after": True,
        })
        job = await _wait_job(res["prompt_id"], timeout=float(payload.get("timeout") or 1800))
    if job.get("status") != "done" or not job.get("outputs"):
        raise HTTPException(status_code=502, detail="生图失败: " + (job.get("error") or "无输出"))
    root = _request_root(request)
    images = [{"url": _media_url(o, root), "filename": o["filename"],
               "width": width, "height": height} for o in job["outputs"]]
    return {"images": images}


async def _stream_json(awaitable):
    """长任务先发响应头并持续输出空行心跳，避免客户端 5 分钟等不到响应头而超时。"""
    task = asyncio.create_task(awaitable)

    async def body():
        try:
            yield b"\n"
            while True:
                done, _ = await asyncio.wait({task}, timeout=10)
                if done:
                    break
                yield b"\n"
            try:
                yield json.dumps(task.result(), ensure_ascii=False).encode()
            except Exception as exc:  # noqa: BLE001
                yield json.dumps({"detail": str(exc)}, ensure_ascii=False).encode()
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(body(), media_type="application/json")


@app.post("/v1/local/video")
async def v1_local_video(payload: Dict[str, Any], request: Request):
    engine = str(payload.get("engine") or "h3")
    if engine == "seedance":
        return await _pool_video(payload, _request_root(request))
    if engine == "tela":
        root = _request_root(request)

        async def run():
            async with media_slot("生视频 tela"):
                return await _tela_video(payload, root)

        return await _stream_json(run())
    if engine not in VIDEO_ENGINES:
        raise HTTPException(status_code=400, detail=f"不支持的视频模型: {engine}")
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="提示词不能为空")
    first_frame = await _store_first_frame(payload)
    width, height = _media_size(engine, str(payload.get("ratio") or "16:9"),
                                str(payload.get("size") or ""))
    try:
        duration = max(1.0, min(15.0, float(payload.get("duration") or 5)))
    except Exception:
        duration = 5.0
    body: Dict[str, Any] = {
        "engine": engine, "mode": "i2v" if first_frame else "t2v", "prompt": prompt,
        "width": width, "height": height, "duration": duration,
        "steps": int(payload.get("steps") or 20), "seed": int(payload.get("seed", -1)),
        "turbo": bool(payload.get("turbo", False)),
    }
    if first_frame:
        body["first_frame"] = first_frame
    async with media_slot(f"生视频 {engine}"):
        res = await _submit(body)
        job = await _wait_job(res["prompt_id"], timeout=float(payload.get("timeout") or 3600))
    if job.get("status") != "done" or not job.get("outputs"):
        raise HTTPException(status_code=502, detail="生视频失败: " + (job.get("error") or "无输出"))
    root = _request_root(request)
    videos = [{"url": _media_url(o, root), "filename": o["filename"]} for o in job["outputs"]]
    return {"videos": videos}


@app.get("/v1/models")
async def v1_models():
    active = await _active_text_backend()
    model = active["model"] if active else TEXT_BACKENDS[0]["model"]
    return {"object": "list", "data": [
        {"id": model, "object": "model", "created": 0, "owned_by": "local"}]}


@app.post("/v1/chat/completions")
async def v1_chat_completions(payload: Dict[str, Any]):
    """OpenAI 兼容文本代理：文本模型常驻，与图片/视频模型并行，不互相卸载。"""
    backend = await _ensure_text_backend()
    body = dict(payload)
    body["model"] = backend["model"]
    # Qwen 混合思考模型：漫剧结构化输出默认关闭思维链，避免返回空 content
    body.setdefault("chat_template_kwargs", {"enable_thinking": False})
    session: Optional[aiohttp.ClientSession] = None
    resp: Optional[aiohttp.ClientResponse] = None
    try:
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_read=900))
        resp = await session.post(backend["base"] + "/chat/completions", json=body)
        if resp.status != 200:
            detail = (await resp.text())[:300]
            raise HTTPException(status_code=502, detail=f"文本模型返回 {resp.status}: {detail}")
        content_type = resp.headers.get("Content-Type", "application/json")
        if payload.get("stream"):
            async def relay():
                try:
                    async for chunk in resp.content.iter_any():
                        yield chunk
                finally:
                    resp.release()
                    await session.close()
            return StreamingResponse(relay(), media_type=content_type)
        result = await resp.read()
        resp.release()
        await session.close()
        return Response(content=result, media_type=content_type)
    except HTTPException:
        if resp is not None:
            resp.release()
        if session is not None:
            await session.close()
        raise
    except Exception as exc:  # noqa: BLE001
        if resp is not None:
            resp.release()
        if session is not None:
            await session.close()
        raise HTTPException(status_code=502, detail=f"文本代理失败: {exc}")


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    ws_clients.append(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        if ws in ws_clients:
            ws_clients.remove(ws)


if os.environ.get("WORKBENCH_UI", "1") == "1":
    app.mount("/", StaticFiles(directory=str(WORKBENCH / "static"), html=True), name="static")

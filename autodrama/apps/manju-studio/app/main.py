"""FastAPI 入口：项目管理、配置、媒体静态目录与控制台。"""
from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import hmac
import ipaddress
import json
import os
import re
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, File, UploadFile
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import config, db, genqueue, media, pipeline, poolproxy, promo, replicate, toonflow_proxy
from .gateway import gateway_app, gateway_lifespan


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _recover_interrupted()
    # 媒体网关（原 8190 工作台）与工厂同进程：一并启动/关闭
    if gateway_lifespan is None:
        yield
        return
    async with gateway_lifespan:
        yield


app = FastAPI(title="工作台", version="0.1.0", lifespan=lifespan)
WEB = config.ROOT / "web"
config.ensure_dirs()
db.init()

if gateway_app is not None:
    app.mount("/gw", gateway_app, name="gateway")

poolproxy.register(app)

MAX_ACTIVE_PROJECTS = 2
_active_lock = threading.Lock()
_active: set[str] = set()


def _recover_interrupted() -> None:
    """重启后，上一轮跑在内存线程里的项目已无人推进：标成 failed，让「继续制作」可接手。"""
    for row in db.q("SELECT id FROM projects WHERE status IN ('queued','running','paused')"):
        db.update_project(row["id"], status="failed",
                          error="服务重启导致任务中断；点「继续制作」可复用已完成的剧本与素材")
        db.log(row["id"], "服务重启：任务已中断，标记为失败，可继续制作", "warn")


def _start_pipeline(pid: str, target, *args) -> None:
    """同一项目只允许一条流水线，同时最多 MAX_ACTIVE_PROJECTS 个项目占卡。"""
    with _active_lock:
        if pid in _active:
            raise HTTPException(409, "该项目已有任务在运行")
        if len(_active) >= MAX_ACTIVE_PROJECTS:
            raise HTTPException(
                429, f"同时最多 {MAX_ACTIVE_PROJECTS} 个项目在生成，请等当前任务结束后再提交")
        _active.add(pid)

    def _run() -> None:
        try:
            target(*args)
        finally:
            with _active_lock:
                _active.discard(pid)

    threading.Thread(target=_run, daemon=True).start()

_PORTAL_SECRET_FILE = (os.environ.get("MANJU_PORTAL_SECRET_FILE") or "").strip()
_PORTAL_SECRET = Path(_PORTAL_SECRET_FILE) if _PORTAL_SECRET_FILE else None


def _portal_authed(request: Request) -> bool:
    """校验反向代理门户签发的 portal Cookie：登录后与内网用户同等可写。"""
    raw = request.cookies.get("portal") or ""
    exp, _, sig = raw.partition(".")
    if not exp or not sig or _PORTAL_SECRET is None:
        return False
    try:
        exp_at = int(exp)
    except ValueError:
        return False
    if exp_at < time.time():
        return False
    try:
        secret = _PORTAL_SECRET.read_bytes().strip()
    except OSError:
        return False
    if not secret:
        return False
    expect = hmac.new(secret, f"portal.{exp_at}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expect)


def _is_private_host(host: str) -> bool:
    """本机或内网地址视为可信直连主机。"""
    name = host.strip().lower()
    if name.startswith("["):
        name = name[1:].split("]", 1)[0]
    else:
        name = name.split(":", 1)[0]
    if name == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


@app.middleware("http")
async def guest_readonly(request: Request, call_next):
    """默认只读：仅本机/内网直连（且未声明 https 代理）放行写操作，其余需门户 Cookie。"""
    host = request.headers.get("host", "").strip().lower()
    fwd = request.headers.get("x-forwarded-proto", "").strip().lower()
    public = fwd == "https" or not _is_private_host(host)
    if public and request.method in {"POST", "PUT", "PATCH", "DELETE"} and not _portal_authed(request):
        path = request.url.path
        read_only_api = path.startswith("/toonflow/api/channel/") or \
            path in ("/toonflow/api/providers/builtin/list", "/toonflow/api/workspaces/list")
        if not read_only_api:
            return JSONResponse({"ok": False, "error": "访客模式：当前页面为只读，不能执行生成或修改操作"},
                                status_code=403)
    return await call_next(request)

toonflow_proxy.register(app)

class _MediaFiles(StaticFiles):
    """成片重拼会覆盖同名文件，必须让浏览器回源校验，否则一直播旧片。"""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        if resp.status_code in (200, 206):
            resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/media", _MediaFiles(directory=config.PROJECTS_DIR), name="media")

MAX_COVER_BYTES = 3 * 1024 * 1024
COVER_EXTS = {
    "image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/gif": "gif",
    "image/webp": "webp", "image/bmp": "bmp", "image/svg+xml": "svg",
}
_COVER_DATA_RE = re.compile(r"^data:(image/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)$", re.I | re.S)


def _meta_of(row: dict | None) -> dict:
    raw = (row or {}).get("meta") or "{}"
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _cover_url(pid: str, meta: dict | None) -> str | None:
    meta = meta or {}
    path = meta.get("cover_path")
    if path:
        return f"/media/{pid}/{Path(str(path)).name}"
    return meta.get("cover") or None


def _parse_cover(data_url: str) -> tuple[bytes, str]:
    match = _COVER_DATA_RE.match(data_url or "")
    if not match:
        raise HTTPException(400, "封面必须是 image/* 的 data URL")
    mime = match.group(1).lower()
    ext = COVER_EXTS.get(mime)
    if not ext:
        subtype = mime.split("/", 1)[-1].replace("+", "_")
        ext = re.sub(r"[^a-zA-Z0-9_]", "", subtype)[:16] or "img"
    try:
        raw = base64.b64decode(re.sub(r"\s+", "", match.group(2)), validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "封面数据不是合法的 base64")
    if not raw or len(raw) > MAX_COVER_BYTES:
        raise HTTPException(400, "封面大小需在 3MB 以内")
    return raw, ext


def _write_cover(pid: str, data_url: str) -> str:
    raw, ext = _parse_cover(data_url)
    base = config.PROJECTS_DIR / pid
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"cover.{ext}"
    path.write_bytes(raw)
    for old in base.glob("cover.*"):
        if old != path:
            old.unlink(missing_ok=True)
    meta = _meta_of(db.get_project(pid))
    meta["cover_path"] = path.name
    meta["cover"] = ""  # 不再把 base64 塞进 SQLite
    meta["cover_state"] = "done"
    meta["cover_error"] = ""
    db.update_project(pid, meta=json.dumps(meta, ensure_ascii=False))
    return path.name


def _clear_cover(pid: str) -> None:
    base = config.PROJECTS_DIR / pid
    for old in base.glob("cover.*"):
        old.unlink(missing_ok=True)
    meta = _meta_of(db.get_project(pid))
    meta.pop("cover_path", None)
    meta["cover"] = ""
    meta["cover_state"] = ""
    meta["cover_error"] = ""
    db.update_project(pid, meta=json.dumps(meta, ensure_ascii=False))


def _write_uploads(pid: str, items: list[str]) -> int:
    """素材剪辑用：把用户上传的图片落盘到 uploads/，单张限 3MB，最多 36 张。"""
    if not items:
        return 0
    base = config.PROJECTS_DIR / pid / "uploads"
    base.mkdir(parents=True, exist_ok=True)
    saved = 0
    for i, data_url in enumerate(items[:36], 1):
        try:
            raw, ext = _parse_cover(data_url)
        except HTTPException:
            continue
        (base / f"u{i:02d}.{ext}").write_bytes(raw)
        saved += 1
    return saved


def _episode_finals(pid: str) -> list[dict]:
    eps = sorted({int(r["episode"]) for r in
                  db.q("SELECT DISTINCT episode FROM shots WHERE project_id=?", (pid,))})
    base = config.PROJECTS_DIR / pid
    out = []
    for ep in eps:
        path = base / f"final_ep{ep}.mp4"
        out.append({"episode": ep, "url": f"/media/{pid}/final_ep{ep}.mp4",
                    "exists": path.is_file()})
    return out


def _delete_shot_files(pid: str, row: dict) -> None:
    base = config.PROJECTS_DIR / pid
    for key in ("image_path", "video_path"):
        if row.get(key):
            (base / str(row[key])).unlink(missing_ok=True)
    (base / "shots" / f"{row['id']}.mp4").unlink(missing_ok=True)


class ProjectIn(BaseModel):
    idea: str = Field(..., min_length=8)
    title: str = ""
    # 画面风格由 UI 的预设词 + 自定义补充拼成，最终作为 style 传给剧本模型
    style: str = ""
    style_preset: str = "cinematic anime, neon noir, high contrast"
    # 画面风格 LoRA：额外加载的风格权重 id（见工作台 /api/styles），与 style_preset 提示词独立
    style_lora: str = "none"
    language: str = "English"
    region: str = ""
    spec: str = "720p"
    storyboard: str = "standard"     # lite / standard / fine
    schedule: str = "smart"          # smart / strict
    mode: str = "batch"              # batch=一路到底 / step=逐步确认
    video_tier: str = "standard"     # batch=4步多参 / standard=8步 / premium=20步
    cover: str = ""                  # 封面 data URL，落盘到项目目录
    # 手写剧本 JSON（结构同文本模型的 SCHEMA_HINT）。非空则跳过文本模型
    script: str = ""
    episodes: int = Field(1, ge=1, le=9999)
    shots_per_episode: int = Field(4, ge=2, le=12)
    ratio: str = "9:16"
    duration: int = Field(15, ge=4, le=30)   # 30 秒仅批量剧可用；精品剧在创建时会被拒绝
    dry_run: bool = True


class ProjectSettingsIn(BaseModel):
    # 尽量放开：集数/镜数/时长都允许自定义，上游支持不了的值会在出片时报错，不会静默改数
    episodes: int | None = Field(None, ge=1, le=9999)
    shots_per_episode: int | None = Field(None, ge=1, le=9999)
    duration: int | None = Field(None, ge=1, le=30)   # tela 单镜上限 30 秒


class PromoIn(BaseModel):
    """宣传片：60 秒六章骨架，集数/镜数/时长由管线锁定，不接受外部改数。"""
    idea: str = Field(..., min_length=8)
    title: str = ""
    style_preset: str = "cinematic, natural light, fine film grain"
    style: str = ""
    style_lora: str = "none"
    ratio: str = "16:9"
    video_tier: str = "premium"      # 只保留 premium=20 步，画质优先
    cover: str = ""                  # 首章首帧用封面裁切，可选
    mode: str = "gen"                # gen=视频模型联合出片 / montage=大模型搜集素材剪辑
    image_count: int = Field(18, ge=6, le=30)   # montage 用图总数
    images: list[str] = Field(default_factory=list)  # montage 用户上传图（data URL）
    dry_run: bool = True


class PromoRebuildIn(BaseModel):
    stage: str = "merge"             # plan / render / merge / audio


class PromoChapterIn(BaseModel):
    prompt: str | None = None
    negative: str | None = None
    subtitle: str | None = None
    vo: str | None = None


class DramaTypeIn(BaseModel):
    drama_type: str   # batch=批量剧 / premium=精品剧


class CoverIn(BaseModel):
    cover: str


class MergeEpisodeIn(BaseModel):
    episode: int = Field(..., ge=1)


class ConfigIn(BaseModel):
    llm: dict | None = None
    media: dict | None = None

# 文本模型预设：选好 provider 后 url/model 自动填好，只需填 Key。
# deepseek-flash 即官方文档标注的 DeepSeek-V4.1-Flash-1017。
LLM_PRESETS = {
    "xpark": {
        "label": "xpark Qwen4（内网 API，默认）",
        "base_url": "http://192.168.20.101:8000/v1",
        "model": "Qwen4-35B-A3B",
        "key_url": "",
        "hint": "调用 xpark（ARM64、128 GB 共享内存）上的 Qwen4，文本模型不占本机显存；本机只跑图片/视频模型",
    },
    "relay": {
        "label": "中转站 zyc.token6688.com",
        "base_url": "https://zyc.token6688.com/v1",
        "model": "",
        "key_url": "https://zyc.token6688.com",
        "hint": "OpenAI 兼容中转站，填写在 zyc.token6688.com 申请的 Key 与模型名即可",
    },
    "deepseek": {
        "label": "DeepSeek 官方（内置默认）",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-flash",
        "key_url": "https://platform.deepseek.com/api_keys",
        "hint": "deepseek-flash 即 DeepSeek-V4.1-Flash-1017，只需填 API Key",
    },
    "openai": {
        "label": "自定义 OpenAI 兼容网关",
        "base_url": "",
        "model": "",
        "key_url": "",
        "hint": "填网关地址、模型名与 API Key，兼容任何 OpenAI 格式服务",
    },
    "mock": {
        "label": "mock（离线占位，不调用模型）",
        "base_url": "",
        "model": "",
        "key_url": "",
        "hint": "不需要任何 Key，用于测试流程",
    },
}


@app.get("/")
async def index():
    return FileResponse(WEB / "home.html", headers={"Cache-Control": "no-store"})


@app.get("/studio")
async def studio_page():
    return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})


LIBRARY_ROOTS = {
    "workbench": [config.ROOT.parents[2] / "comfy-stack" / "ComfyUI" / "output"],
    "factory": [config.PROJECTS_DIR],
    "toonflow": [config.ROOT.parents[2] / "toonflow" / "data" / "workspaces",
                 config.ROOT.parents[2] / "toonflow" / "data" / "assets"],
}


class RenameIn(BaseModel):
    source: str = "workbench"
    relpath: str
    name: str


@app.post("/api/library/rename")
async def library_rename(body: RenameIn):
    new_name = body.name.strip()
    if not new_name or "/" in new_name or "\\" in new_name or new_name.startswith("."):
        raise HTTPException(400, "文件名不合法")
    if Path(new_name).suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".mp4", ".webm", ".mkv"}:
        raise HTTPException(400, "请保留原扩展名")
    for base in LIBRARY_ROOTS.get(body.source, []):
        src = (base / body.relpath).resolve()
        if not str(src).startswith(str(base.resolve()) + "/") or not src.is_file():
            continue
        if Path(new_name).suffix.lower() != src.suffix.lower():
            raise HTTPException(400, "扩展名需与原文件一致")
        dst = src.with_name(new_name)
        if dst.exists():
            raise HTTPException(409, "同名文件已存在")
        src.rename(dst)
        return {"ok": True, "source": body.source,
                "relpath": str(dst.relative_to(base.resolve())).replace("\\", "/")}
    raise HTTPException(404, "素材不存在")


@app.get("/library")
async def library_page():
    return FileResponse(WEB / "library.html")


@app.get("/promo")
async def promo_page():
    return FileResponse(WEB / "promo.html", headers={"Cache-Control": "no-store"})


@app.get("/api/health")
async def health():
    return {"ok": True, "ts": time.time()}


@app.get("/api/queue")
async def queue_status(pid: str = ""):
    """本地生成队列：在跑的任务、排队数、平均耗时，以及指定项目还差几单、约等多久。"""
    return genqueue.snapshot(pid)


class ReplicateProjectIn(BaseModel):
    title: str = ""
    episodes: int = Field(1, ge=1, le=9999)
    shots_per_episode: int = Field(0, ge=0, le=999)
    mode: str = "batch"
    video_tier: str = "premium"
    ratio: str = "9:16"
    duration: int = Field(15, ge=4, le=30)
    style: str = ""


@app.post("/api/replicate/analyze")
async def replicate_analyze(file: UploadFile = File(...)):
    raw = await file.read()
    if not raw:
        raise HTTPException(400, "文件为空")
    if len(raw) > 300 * 1024 * 1024:
        raise HTTPException(400, "参考片请控制在 300MB 以内")
    rid = replicate.create_job(file.filename or "source.mp4", raw)
    replicate.start(rid)
    return {"id": rid}


@app.get("/api/replicate/jobs")
async def replicate_jobs():
    rows = db.q("""SELECT id,filename,status,stage,progress,error,duration,shot_count,
                   project_id,created_at FROM replications ORDER BY created_at DESC LIMIT 30""")
    return {"jobs": rows}


@app.get("/api/replicate/jobs/{rid}")
async def replicate_job(rid: str):
    row = db.one("SELECT * FROM replications WHERE id=?", (rid,))
    if not row:
        raise HTTPException(404, "任务不存在")
    for key in ("analysis_json", "story_json", "template_json"):
        try:
            row[key.replace("_json", "")] = json.loads(row.pop(key) or "{}")
        except Exception:
            row[key.replace("_json", "")] = {}
    return row


@app.get("/api/replicate/jobs/{rid}/frames/{name}")
async def replicate_frame(rid: str, name: str):
    base = (config.DATA_DIR / "replications" / rid / "frames").resolve()
    path = (base / name).resolve()
    if not str(path).startswith(str(base) + "/") or not path.is_file():
        raise HTTPException(404, "关键帧不存在")
    return FileResponse(path)


@app.post("/api/replicate/jobs/{rid}/create-project")
async def replicate_create_project(rid: str, body: ReplicateProjectIn):
    try:
        pid = replicate.create_project(
            rid, body.title, body.episodes, body.shots_per_episode, body.mode,
            body.video_tier, body.ratio, body.duration, body.style)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc)[:300])
    return {"id": pid}


@app.get("/api/config")
async def get_config():
    return {**config.public(config.load()), "llm_presets": LLM_PRESETS}


@app.post("/api/config")
async def set_config(body: ConfigIn):
    cfg = config.load()
    # 只改总开关时，把图片/视频后端一起对齐，避免出现「界面选云端、实际仍走本地」
    if body.media and body.media.get("provider"):
        for key in ("image_provider", "video_provider"):
            body.media.setdefault(key, body.media["provider"])
    for section in ("llm", "media"):
        incoming = getattr(body, section) or {}
        for k, v in incoming.items():
            if k.endswith("_set"):
                continue
            if k in ("api_key", "admin_key", "tela_api_key") and (v == "" or set(v) == {"*"}):
                continue  # 空值/脱敏占位不覆盖
            cfg[section][k] = v
    config.save(cfg)
    return config.public(cfg)


@app.post("/api/projects")
async def create_project(body: ProjectIn):
    if len(_active) >= MAX_ACTIVE_PROJECTS:
        raise HTTPException(
            429, f"同时最多 {MAX_ACTIVE_PROJECTS} 个项目在生成，请等当前任务结束后再提交")
    if body.mode == "step" and body.duration > 15:
        # 精品剧走 20 步 + 逐步确认，30 秒单镜会慢到不可用，直接拒绝而不是静默改数
        raise HTTPException(400, "精品剧不支持 30 秒单镜：请改用批量剧，或把单镜改回 15 秒")
    cover_raw, cover_ext = _parse_cover(body.cover) if body.cover else (None, None)
    # 风格 = 预设 + 自定义补充，去重后拼接；地区/规格只影响提示词措辞
    style_parts = [p.strip() for p in (body.style_preset, body.style) if p and p.strip()]
    style = ", ".join(dict.fromkeys(style_parts))
    if body.region:
        style += f", {body.region} setting"
    title = (body.title or "").strip() or body.idea.strip().splitlines()[0][:40]
    media_cfg = config.load().get("media", {})
    pid = db.new_project({
        "title": title,
        "idea": body.idea.strip(), "style": style, "language": body.language,
        "episodes": body.episodes, "shots_per_episode": body.shots_per_episode,
        "ratio": body.ratio, "duration": body.duration, "dry_run": body.dry_run,
        "id_suffix": uuid.uuid4().hex[:6],
        "meta": {
            "style_preset": body.style_preset, "style_extra": body.style,
            "style_lora": body.style_lora,
            "region": body.region, "spec": body.spec,
            "storyboard": body.storyboard, "schedule": body.schedule,
            "mode": body.mode, "video_tier": body.video_tier, "cover": "",
            "media_provider": media_cfg.get("provider"),
            "local_video_engine": media_cfg.get("local_video_engine"),
            "local_image_engine": media_cfg.get("local_image_engine"),
            # 剧集类型：批量剧 8 步自动合成；精品剧 20 步逐步确认，且只允许 15 秒单镜
            "drama_type": "premium" if body.mode == "step" else "batch",
            # 用户手填了剧名就不再让剧本模型改名
            "title_locked": bool((body.title or "").strip()),
            "script": (body.script or "")[:200000],
        },
    })
    if cover_raw is not None:
        base = config.PROJECTS_DIR / pid
        base.mkdir(parents=True, exist_ok=True)
        cover_name = f"cover.{cover_ext}"
        (base / cover_name).write_bytes(cover_raw)
        meta = _meta_of(db.get_project(pid))
        meta["cover_path"] = cover_name
        meta["cover"] = ""
        db.update_project(pid, meta=json.dumps(meta, ensure_ascii=False))
    db.log(pid, f"项目已创建：{title}｜{body.ratio}｜{body.duration}s×{body.shots_per_episode}镜×{body.episodes}集")
    _start_pipeline(pid, pipeline.run, pid)
    return {"id": pid}


@app.post("/api/promo/projects")
async def create_promo_project(body: PromoIn):
    """宣传片入口：两种模式共用六章定长骨架，Qwen4 写词，出片方式不同。"""
    if len(_active) >= MAX_ACTIVE_PROJECTS:
        raise HTTPException(
            429, f"同时最多 {MAX_ACTIVE_PROJECTS} 个项目在生成，请等当前任务结束后再提交")
    style_parts = [p.strip() for p in (body.style_preset, body.style) if p and p.strip()]
    style = ", ".join(dict.fromkeys(style_parts))
    title = (body.title or "").strip() or body.idea.strip().splitlines()[0][:40]
    mode = "montage" if (body.mode or "").strip().lower() == "montage" else "gen"
    pid = db.new_project({
        "title": title, "idea": body.idea.strip(), "style": style, "language": "Chinese",
        "episodes": 1, "shots_per_episode": len(promo.CHAPTER_FRAMES),
        "ratio": body.ratio, "duration": int(round(promo.TOTAL_FRAMES / promo.FPS / 6)),
        "dry_run": body.dry_run,
        "id_suffix": uuid.uuid4().hex[:6],
        "meta": {
            "promo": {"enabled": True, "stage": "queued", "chapters": [], "mode": mode,
                      "image_count": body.image_count if mode == "montage" else 0},
            "video_tier": body.video_tier,
            "mode": "promo", "drama_type": "promo",
            "style_preset": body.style_preset, "style_extra": body.style,
            "style_lora": body.style_lora,
            "title_locked": bool((body.title or "").strip()),
        },
    })
    if body.cover:
        _write_cover(pid, body.cover)
    if mode == "montage":
        uploaded = _write_uploads(pid, body.images)
        db.log(pid, f"宣传片已创建：{title}｜{body.ratio}｜60 秒六章｜素材剪辑"
                    f"（{body.image_count} 张图，上传 {uploaded} 张）")
        _start_pipeline(pid, promo.run_montage, pid)
    else:
        db.log(pid, f"宣传片已创建：{title}｜{body.ratio}｜60 秒六章｜视频模型联合出片")
        _start_pipeline(pid, promo.run, pid)
    return {"id": pid}


@app.post("/api/projects/{pid}/promo/rebuild")
async def promo_rebuild(pid: str, body: PromoRebuildIn):
    project = db.get_project(pid)
    if not project:
        raise HTTPException(404, "项目不存在")
    if not _meta_of(project).get("promo"):
        raise HTTPException(400, "不是宣传片项目")
    if project.get("status") in ("running", "paused"):
        raise HTTPException(409, "项目运行中，请等当前任务结束")
    stage = (body.stage or "merge").strip().lower()
    if stage not in ("plan", "render", "merge", "audio"):
        raise HTTPException(400, "stage 只支持 plan / render / merge / audio")
    db.update_project(pid, status="running", stage=f"promo_{stage}", progress=1, error="")
    db.log(pid, f"宣传片重跑：{stage}")
    _start_pipeline(pid, promo.rebuild, pid, stage)
    return {"ok": True, "stage": stage}


@app.post("/api/projects/{pid}/promo/chapters/{idx}")
async def promo_chapter_rebuild(pid: str, idx: int, body: PromoChapterIn):
    """改完某一章的提示词/字幕/旁白后只重出这一章，再重拼整片。"""
    project = db.get_project(pid)
    if not project:
        raise HTTPException(404, "项目不存在")
    promo_meta = _meta_of(project).get("promo") or {}
    if not promo_meta:
        raise HTTPException(400, "不是宣传片项目")
    if project.get("status") in ("running", "paused"):
        raise HTTPException(409, "项目运行中，请等当前任务结束")
    chapters = promo_meta.get("chapters") or []
    if not 0 <= idx < len(chapters):
        raise HTTPException(404, "章节不存在")
    edits = body.model_dump(exclude_unset=True)
    db.update_project(pid, status="running", stage="promo_render", progress=1, error="")
    db.log(pid, f"宣传片：重出第 {idx + 1} 章 {chapters[idx].get('chapter') or ''}")
    _start_pipeline(pid, promo.rebuild_chapter, pid, idx, edits)
    return {"ok": True, "chapter": idx + 1}


@app.get("/api/projects")
async def list_projects():
    rows = db.q("SELECT p.id,p.title,p.status,p.stage,p.progress,p.created_at,p.dry_run,p.idea,"
                "p.ratio,p.duration,p.shots_per_episode,p.episodes,p.meta,p.merged,"
                "(SELECT COUNT(*) FROM shots s WHERE s.project_id=p.id) AS shot_count,"
                "(SELECT COUNT(*) FROM shots s WHERE s.project_id=p.id AND s.video_path<>'') AS clip_count "
                "FROM projects p ORDER BY p.created_at DESC LIMIT 50")
    projects = []
    for row in rows:
        meta = _meta_of(row)
        if meta.get("hidden"):
            continue
        row["cover_url"] = _cover_url(row["id"], meta)
        row["promo"] = bool((meta.get("promo") or {}).get("enabled"))
        projects.append(row)
    return {"projects": projects}


@app.get("/api/projects/{pid}")
async def project_detail(pid: str):
    row = db.get_project(pid)
    if not row:
        raise HTTPException(404, "项目不存在")
    row["meta_data"] = _meta_of(row)
    row["cover_url"] = _cover_url(pid, row["meta_data"])
    base = f"/media/{pid}"
    assets = db.q("SELECT * FROM assets WHERE project_id=? ORDER BY kind, ord", (pid,))
    for a in assets:
        a["url"] = f"{base}/{a['path']}" if a.get("path") else None
    shots = db.q("SELECT * FROM shots WHERE project_id=? ORDER BY episode, idx", (pid,))
    for s in shots:
        s["image_url"] = f"{base}/{s['image_path']}" if s.get("image_path") else None
        s["video_url"] = f"{base}/{s['video_path']}" if s.get("video_path") else None
    logs = db.q("SELECT ts,level,message FROM logs WHERE project_id=? ORDER BY id DESC LIMIT 200", (pid,))
    final = config.PROJECTS_DIR / pid / "final.mp4"
    return {
        "project": row, "assets": assets, "shots": shots, "logs": logs[::-1],
        "final_url": f"{base}/final.mp4" if final.exists() else None,
        "cover_url": row["cover_url"], "episode_finals": _episode_finals(pid),
        "promo": promo.summary(pid),
    }


@app.patch("/api/projects/{pid}/settings")
async def update_project_settings(pid: str, body: ProjectSettingsIn):
    project = db.get_project(pid)
    if not project:
        raise HTTPException(404, "项目不存在")
    if project.get("status") in ("running", "paused"):
        raise HTTPException(409, "项目运行中，不能修改设置")

    incoming = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    old_eps = int(project.get("episodes") or 1)
    old_spe = int(project.get("shots_per_episode") or 4)
    old_dur = int(project.get("duration") or 15)
    episodes = int(incoming.get("episodes", old_eps))
    shots_per_episode = int(incoming.get("shots_per_episode", old_spe))
    duration = int(incoming.get("duration", old_dur))
    meta = project.get("meta_data") or _meta_of(project)
    dtype = meta.get("drama_type") or (
        "premium" if (meta.get("video_tier") == "premium" or meta.get("mode") == "step") else "batch")
    if dtype == "premium" and duration > 15:
        raise HTTPException(400, "精品剧不支持 30 秒单镜：请先把剧集类型改成批量剧")
    changed = (episodes, shots_per_episode, duration) != (old_eps, old_spe, old_dur)

    if changed:
        if duration != old_dur:
            db.x("UPDATE shots SET duration=? WHERE project_id=?", (duration, pid))
        target = episodes * shots_per_episode
        shots = db.q("SELECT * FROM shots WHERE project_id=? ORDER BY episode, idx", (pid,))
        kept = shots[:target]
        for extra in shots[target:]:
            _delete_shot_files(pid, extra)
            db.x("DELETE FROM shots WHERE id=?", (extra["id"],))

        if len(kept) < target:
            template = shots[-1] if shots else None
            for n in range(len(kept), target):
                ep, idx = n // shots_per_episode + 1, n % shots_per_episode
                sid = "p_" + uuid.uuid4().hex[:10] + f"_e{ep}_i{idx}"
                db.insert_shot(pid, sid, ep, idx, duration,
                               (template or {}).get("description") or f"第{ep}集第{idx+1}镜",
                               (template or {}).get("camera") or "",
                               (template or {}).get("dialogue") or "",
                               (template or {}).get("image_prompt") or "",
                               (template or {}).get("video_prompt") or "")
                if template:
                    db.update_shot(sid, refs_json=template.get("refs_json") or "[]",
                                   model=template.get("model") or "",
                                   params=template.get("params") or "")

        for i, shot in enumerate(db.q("SELECT * FROM shots WHERE project_id=? ORDER BY episode, idx", (pid,))):
            ep, idx = i // shots_per_episode + 1, i % shots_per_episode
            fields = {"duration": duration}
            if int(shot.get("episode") or 0) != ep or int(shot.get("idx") or 0) != idx:
                fields.update(episode=ep, idx=idx)
            try:
                params = json.loads(shot.get("params") or "{}")
                if not isinstance(params, dict):
                    params = {}
            except Exception:  # noqa: BLE001
                params = {}
            params["duration"] = duration
            fields["params"] = json.dumps(params, ensure_ascii=False)
            db.update_shot(shot["id"], **fields)

        # 剧本集数跟着项目设置走：不足复制最后一集，超出截断。
        manifest = dict(project.get("manifest_data") or {})
        story = manifest.get("story")
        if isinstance(story, dict) and isinstance(story.get("episodes"), list):
            eps = story["episodes"]
            if not eps:
                for ep in range(1, episodes + 1):
                    eps.append({"index": ep, "title": "", "summary": "", "shots": []})
            elif len(eps) < episodes:
                last = copy.deepcopy(eps[-1])
                while len(eps) < episodes:
                    clone = copy.deepcopy(last)
                    clone["index"] = len(eps) + 1
                    eps.append(clone)
            else:
                del eps[episodes:]
            # 每集分镜数跟着设置走：用镜头表回写剧本分镜，剧本区与分镜页条数保持一致
            by_ep: dict[int, list] = {}
            for r in db.q("SELECT * FROM shots WHERE project_id=? ORDER BY episode, idx", (pid,)):
                by_ep.setdefault(int(r["episode"] or 0), []).append(r)
            for i, ep in enumerate(eps, 1):
                ep["shots"] = [{k: (r.get(k) or "") for k in
                                ("description", "camera", "dialogue", "image_prompt", "video_prompt")}
                               for r in by_ep.get(i, [])]
            manifest["story"] = story
        manifest.pop("final", None)
        manifest.pop("episode_finals", None)

        base = config.PROJECTS_DIR / pid
        (base / "final.mp4").unlink(missing_ok=True)
        # 设置变化后旧成片全部失效，重新合成即可按新时长/集数生成。
        for old in base.glob("final_ep*.mp4"):
            old.unlink(missing_ok=True)
        db.update_project(pid, episodes=episodes, shots_per_episode=shots_per_episode,
                          duration=duration, merged=0,
                          manifest=json.dumps(manifest, ensure_ascii=False))
        db.log(pid, f"项目设置已更新：{episodes} 集 × {shots_per_episode} 镜 × {duration} 秒")

    shot_count = db.one("SELECT COUNT(*) AS n FROM shots WHERE project_id=?", (pid,))["n"]
    clip_count = db.one("SELECT COUNT(*) AS n FROM shots WHERE project_id=? AND video_path<>''",
                        (pid,))["n"]
    return {"ok": True, "episodes": episodes, "shots_per_episode": shots_per_episode,
            "duration": duration, "shot_count": shot_count, "clip_count": clip_count,
            "episode_finals": _episode_finals(pid)}


@app.patch("/api/projects/{pid}/drama-type")
async def update_drama_type(pid: str, body: DramaTypeIn):
    """给已有项目补/改剧集类型，只动 meta，不碰镜头与成片。"""
    project = db.get_project(pid)
    if not project:
        raise HTTPException(404, "项目不存在")
    if project.get("status") in ("running", "paused"):
        raise HTTPException(409, "项目运行中，不能修改剧集类型")
    dtype = str(body.drama_type or "").strip().lower()
    if dtype not in ("batch", "premium"):
        raise HTTPException(400, "剧集类型只能是 batch（批量剧）或 premium（精品剧）")
    if dtype == "premium" and int(project.get("duration") or 15) > 15:
        raise HTTPException(400, "当前项目单镜是 30 秒，精品剧不支持；请先把单镜改回 15 秒")
    meta = project.get("meta_data") or _meta_of(project)
    meta["drama_type"] = dtype
    db.update_project(pid, meta=json.dumps(meta, ensure_ascii=False))
    db.log(pid, f"剧集类型设为：{'精品剧' if dtype == 'premium' else '批量剧'}", "info")
    return {"ok": True, "drama_type": dtype}


@app.post("/api/projects/{pid}/cover")
async def upload_cover(pid: str, body: CoverIn):
    if not db.get_project(pid):
        raise HTTPException(404, "项目不存在")
    name = _write_cover(pid, body.cover)
    db.log(pid, f"封面已更新：{name}", "info")
    return {"ok": True, "cover_url": f"/media/{pid}/{name}"}


@app.post("/api/projects/{pid}/cover/generate")
async def generate_cover(pid: str, background_tasks: BackgroundTasks):
    """用素材参考图生成一张无文字的竖版封面底图（文字由前端叠）。"""
    if not db.get_project(pid):
        raise HTTPException(404, "项目不存在")
    pipeline.set_cover_state(pid, "generating")

    def _do():
        pipeline.make_cover(pid, force=True)

    background_tasks.add_task(_do)
    return {"ok": True, "generating": True}


@app.delete("/api/projects/{pid}/cover")
async def remove_cover(pid: str):
    if not db.get_project(pid):
        raise HTTPException(404, "项目不存在")
    _clear_cover(pid)
    db.log(pid, "封面已清除", "warn")
    return {"ok": True, "cover_url": None}


@app.post("/api/projects/{pid}/merge-episode")
async def merge_episode(pid: str, body: MergeEpisodeIn, background_tasks: BackgroundTasks):
    if not db.get_project(pid):
        raise HTTPException(404, "项目不存在")
    ep = body.episode
    shots = db.q("SELECT id,video_path FROM shots WHERE project_id=? AND episode=?", (pid, ep))
    if not shots:
        raise HTTPException(400, f"第{ep}集没有镜头")
    if any(not s.get("video_path") for s in shots):
        raise HTTPException(400, f"第{ep}集还有视频没生成完，不能合成")

    def _do():
        try:
            final = pipeline._merge(pid, ep)
            project = db.get_project(pid) or {}
            manifest = dict(project.get("manifest_data") or {})
            episode_finals = manifest.get("episode_finals")
            if not isinstance(episode_finals, dict):
                episode_finals = {}
            episode_finals[str(ep)] = final.name
            manifest["episode_finals"] = episode_finals
            db.update_project(pid, manifest=json.dumps(manifest, ensure_ascii=False))
            db.log(pid, f"第{ep}集合成完成：{final.name}", "ok")
        except Exception as exc:  # noqa: BLE001
            db.log(pid, f"第{ep}集合成失败：{exc}", "error")

    background_tasks.add_task(_do)
    return {"ok": True, "episode": ep}


@app.post("/api/projects/{pid}/cancel")
async def cancel_project(pid: str):
    row = db.get_project(pid)
    if not row:
        raise HTTPException(404, "项目不存在")
    if row["status"] in ("done", "failed", "cancelled"):
        return {"ok": True, "status": row["status"]}
    db.update_project(pid, status="cancelled")
    dropped = genqueue.abandon(pid)
    note = "收到取消请求，将在当前步骤结束后停止"
    if dropped:
        note += f"；已移出排队中的 {dropped} 个生成任务"
    db.log(pid, note, "warn")
    return {"ok": True, "status": "cancelled"}


@app.post("/api/projects/{pid}/pause")
async def pause_project(pid: str):
    """运行中暂停：流水线会在当前素材/视频结束后停住，等用户确认。"""
    row = db.get_project(pid)
    if not row:
        raise HTTPException(404, "项目不存在")
    if row["status"] not in ("queued", "running", "awaiting_merge", "paused"):
        return {"ok": False, "status": row["status"]}
    if row["status"] == "awaiting_merge":
        return {"ok": False, "status": row["status"], "detail": "视频已全部生成，等待确认合成"}
    db.update_project(pid, status="paused")
    db.log(pid, "用户暂停，等待继续", "warn")
    return {"ok": True, "status": "paused"}


@app.post("/api/projects/{pid}/resume")
async def resume_project(pid: str):
    """暂停 / 阶段确认后继续。"""
    row = db.get_project(pid)
    if not row:
        raise HTTPException(404, "项目不存在")
    if row["status"] != "paused":
        return {"ok": False, "status": row["status"], "detail": "项目不在等待确认状态"}
    db.update_project(pid, status="running")
    db.log(pid, "已确认，继续", "info")
    return {"ok": True, "status": "running"}


_merge_all_running: set[str] = set()
_merge_all_lock = threading.Lock()


@app.post("/api/projects/{pid}/merge-episodes")
async def merge_episodes(pid: str, background_tasks: BackgroundTasks):
    """一键合成全部分集：已合成的集直接跳过，不合成全篇。"""
    row = db.get_project(pid)
    if not row:
        raise HTTPException(404, "项目不存在")
    eps = int(row.get("episodes") or 0)
    if eps <= 0:
        raise HTTPException(400, "项目没有分集")
    with _merge_all_lock:
        if pid in _merge_all_running:
            return {"ok": True, "already": True, "episodes": eps}
        if row.get("status") == "running" and row.get("stage") != "merge":
            raise HTTPException(400, "项目正在生成，稍后再合成")
        _merge_all_running.add(pid)
    base = config.PROJECTS_DIR / pid

    def _do():
        merged, skipped, failed = [], [], []
        db.update_project(pid, status="running", stage="merge", progress=97, error="")
        db.log(pid, "一键合成开始：已合成的集将自动跳过（不合成全篇）", "info")
        try:
            for ep in range(1, eps + 1):
                final = base / f"final_ep{ep}.mp4"
                if final.exists() and final.stat().st_size > 0:
                    skipped.append(ep)
                    db.log(pid, f"第{ep}集已合成，跳过", "info")
                    continue
                shots = db.q("SELECT id,video_path FROM shots WHERE project_id=? AND episode=?",
                             (pid, ep))
                if not shots:
                    failed.append(ep)
                    db.log(pid, f"第{ep}集没有镜头，跳过", "warn")
                    continue
                if any(not s.get("video_path") or not (base / s["video_path"]).exists()
                       for s in shots):
                    failed.append(ep)
                    db.log(pid, f"第{ep}集还有视频没生成完，跳过", "warn")
                    continue
                pipeline._merge(pid, ep)
                merged.append(ep)
                db.update_project(pid, progress=97 + int(3 * (ep / eps)))
            if failed:
                db.update_project(pid, status="awaiting_merge", stage="merge", progress=96,
                                  error="第 " + "、".join(map(str, failed)) + " 集未合成")
                db.log(pid, f"一键合成结束：成功 {len(merged)} 集，跳过 {len(skipped)} 集，"
                            f"失败 {len(failed)} 集", "warn")
            else:
                db.update_project(pid, status="done", stage="done", progress=100,
                                  merged=0, error="")
                db.log(pid, f"一键合成完成：{len(merged)} 集合成，{len(skipped)} 集跳过；"
                            f"全篇未合成", "ok")
        except Exception as exc:  # noqa: BLE001
            db.update_project(pid, status="awaiting_merge", stage="merge", progress=96,
                              error=str(exc)[:1000])
            db.log(pid, f"一键合成失败：{exc}", "error")
        finally:
            with _merge_all_lock:
                _merge_all_running.discard(pid)

    background_tasks.add_task(_do)
    return {"ok": True, "episodes": eps}


@app.post("/api/projects/{pid}/merge")
async def merge_project(pid: str, background_tasks: BackgroundTasks):
    """用户确认后合成成片（不会随视频生成自动跑）。"""
    row = db.get_project(pid)
    if not row:
        raise HTTPException(404, "项目不存在")
    shots = db.q("SELECT * FROM shots WHERE project_id=? AND video_path<>''", (pid,))
    all_shots = db.q("SELECT id FROM shots WHERE project_id=?", (pid,))
    if not all_shots or len(shots) != len(all_shots):
        raise HTTPException(400, "还有视频没生成完，不能合成")
    db.update_project(pid, status="running", stage="merge", progress=97)
    db.log(pid, "用户确认合成，开始拼接", "info")

    def _do():
        try:
            final = pipeline._merge(pid)
            project = db.get_project(pid) or {}
            manifest = dict(project.get("manifest_data") or {})
            manifest["final"] = final.name
            manifest["episode_finals"] = [f["url"] for f in _episode_finals(pid) if f["exists"]]
            db.update_project(pid, status="done", stage="done", progress=100, merged=1,
                              manifest=json.dumps(manifest, ensure_ascii=False))
            db.log(pid, f"合成完成：{final.name}（含每集成片）", "ok")
        except Exception as exc:  # noqa: BLE001
            db.update_project(pid, status="failed", error=str(exc)[:1000])
            db.log(pid, f"合成失败：{exc}", "error")

    background_tasks.add_task(_do)
    return {"ok": True}




@app.get("/api/prompt-modules")
async def prompt_modules(task: str = "video"):
    """返回当前配置命中的提示词模块与全部模块清单（供前端/外部工具读取）。"""
    from .media import _load_prompt_router, prompt_engine
    router = _load_prompt_router()
    if not router:
        raise HTTPException(404, "提示词系统未安装")
    return {"detected": prompt_engine(cfg_for_prompt(), task), "modules": router.CFG["engines"],
            "task": task}


def cfg_for_prompt():
    return config.load()


@app.post("/api/projects/{pid}/continue")
async def continue_project(pid: str, background_tasks: BackgroundTasks):
    """已合并/已完成的项目继续制作：保留已有成果，只补缺失部分。"""
    row = db.get_project(pid)
    if not row:
        raise HTTPException(404, "项目不存在")
    if row["status"] not in ("done", "failed", "awaiting_merge", "cancelled"):
        raise HTTPException(409, "当前状态不能继续制作")
    db.update_project(pid, status="running", stage="assets", progress=8, merged=0, error="")
    db.log(pid, "用户要求继续制作", "info")
    _start_pipeline(pid, pipeline.continue_run, pid)
    return {"ok": True}


class AssetPatch(BaseModel):
    prompt: str | None = None
    name: str | None = None


@app.patch("/api/assets/{aid}")
async def patch_asset(aid: str, body: AssetPatch):
    row = db.one("SELECT * FROM assets WHERE id=?", (aid,))
    if not row:
        raise HTTPException(404, "素材不存在")
    fields = {}
    if body.prompt is not None:
        fields["prompt"] = body.prompt.strip()
    if body.name is not None:
        fields["name"] = body.name.strip()
    if fields:
        db.update_asset(aid, **fields)
        db.log(row["project_id"], f"修改素材提示词：{row['name']}", "info")
    return {"ok": True}


class ShotPatch(BaseModel):
    description: str | None = None
    camera: str | None = None
    image_prompt: str | None = None
    video_prompt: str | None = None


@app.patch("/api/shots/{sid}")
async def patch_shot(sid: str, body: ShotPatch):
    row = db.one("SELECT * FROM shots WHERE id=?", (sid,))
    if not row:
        raise HTTPException(404, "分镜不存在")
    fields = {}
    for k in ("description", "camera", "image_prompt", "video_prompt"):
        v = getattr(body, k)
        if v is not None:
            fields[k] = v.strip()
    if fields:
        db.update_shot(sid, **fields)
        db.log(row["project_id"], f"修改分镜内容：{sid}", "info")
    return {"ok": True}


@app.delete("/api/assets/{aid}")
async def delete_asset(aid: str):
    row = db.one("SELECT * FROM assets WHERE id=?", (aid,))
    if not row:
        raise HTTPException(404, "素材不存在")
    if (db.get_project(row["project_id"]) or {}).get("status") in ("running", "paused"):
        raise HTTPException(409, "项目运行中，不能删除素材")
    if row.get("path"):
        (config.PROJECTS_DIR / row["project_id"] / row["path"]).unlink(missing_ok=True)
    db.x("DELETE FROM assets WHERE id=?", (aid,))
    db.log(row["project_id"], f"删除素材：{row['name']}", "warn")
    return {"ok": True}


@app.post("/api/assets/{aid}/regenerate")
async def regenerate_asset(aid: str, background_tasks: BackgroundTasks):
    row = db.one("SELECT * FROM assets WHERE id=?", (aid,))
    if not row:
        raise HTTPException(404, "素材不存在")
    pid = row["project_id"]
    if (db.get_project(pid) or {}).get("status") in ("running", "paused"):
        raise HTTPException(409, "项目运行中，不能重生成")
    db.update_asset(aid, status="pending", error="")
    db.log(pid, f"重生成素材：{row['name']}", "info")

    def _do():
        cfg = pipeline.project_cfg(pid)
        base = config.PROJECTS_DIR / pid
        out = pipeline.ref_path(pid, aid)
        refs = pipeline.stored_refs(pid, row)
        prompt = row["prompt"]
        if row["kind"] != "character":
            prompt = f"{prompt}, consistent art style, cinematic lighting"
        try:
            media.generate_image(cfg, prompt, out, refs=refs, ratio=cfg["media"]["ratio"],
                                 label=f"重生成 {row['name']}")
            db.update_asset(aid, path=out.relative_to(base).as_posix(), status="done",
                            model=cfg["media"].get("image_model", ""),
                            params=json.dumps({"ratio": cfg["media"].get("ratio"), "refs": len(refs)}))
            db.log(pid, f"素材重生成完成：{row['name']}", "ok")
        except Exception as exc:  # noqa: BLE001
            db.update_asset(aid, status="failed", error=str(exc)[:500])
            db.log(pid, f"素材重生成失败：{exc}", "error")

    background_tasks.add_task(_do)
    return {"ok": True}


@app.delete("/api/shots/{sid}")
async def delete_shot(sid: str):
    row = db.one("SELECT * FROM shots WHERE id=?", (sid,))
    if not row:
        raise HTTPException(404, "分镜不存在")
    pid = row["project_id"]
    if (db.get_project(pid) or {}).get("status") in ("running", "paused"):
        raise HTTPException(409, "项目运行中，不能删除分镜")
    _delete_shot_files(pid, row)
    db.x("DELETE FROM shots WHERE id=?", (sid,))
    db.x("UPDATE projects SET merged=0 WHERE id=?", (pid,))
    db.log(pid, f"删除分镜：EP{row['episode']}-{row['idx']+1}", "warn")
    return {"ok": True}


@app.post("/api/shots/{sid}/regenerate-image")
async def regenerate_shot_image(sid: str, background_tasks: BackgroundTasks):
    row = db.one("SELECT * FROM shots WHERE id=?", (sid,))
    if not row:
        raise HTTPException(404, "分镜不存在")
    pid = row["project_id"]
    if (db.get_project(pid) or {}).get("status") in ("running", "paused"):
        raise HTTPException(409, "项目运行中，不能重生成")
    db.update_shot(sid, status="pending", error="")
    db.log(pid, f"重生成分镜图：{sid}", "info")

    def _do():
        cfg = pipeline.project_cfg(pid)
        base = config.PROJECTS_DIR / pid
        out = pipeline.keyframe_path(pid, sid)
        try:
            refs = pipeline.shot_refs(pid, row)
            prompt = row["image_prompt"] + ", consistent characters with reference, cinematic keyframe"
            media.generate_image(cfg, prompt, out, refs=refs, ratio=cfg["media"]["ratio"],
                                 label=f"重生成分镜 {sid}")
            db.update_shot(sid, image_path=out.relative_to(base).as_posix(),
                           status="image_done", video_path="", error="",
                           params=json.dumps({"ratio": cfg["media"].get("ratio"), "refs": len(refs)}))
            db.x("UPDATE projects SET merged=0 WHERE id=?", (pid,))
            db.log(pid, f"分镜图重生成完成：{sid}", "ok")
        except Exception as exc:  # noqa: BLE001
            db.update_shot(sid, status="failed", error=str(exc)[:500])
            db.log(pid, f"分镜图重生成失败：{exc}", "error")

    background_tasks.add_task(_do)
    return {"ok": True}


@app.post("/api/shots/{sid}/regenerate-video")
async def regenerate_shot_video(sid: str, background_tasks: BackgroundTasks):
    row = db.one("SELECT * FROM shots WHERE id=?", (sid,))
    if not row:
        raise HTTPException(404, "分镜不存在")
    pid = row["project_id"]
    if (db.get_project(pid) or {}).get("status") in ("running", "paused"):
        raise HTTPException(409, "项目运行中，不能重生成")
    if not row.get("image_path"):
        raise HTTPException(400, "先生成分镜图")
    db.update_shot(sid, status="video_running", error="")
    db.log(pid, f"重生成视频：{sid}", "info")

    def _do():
        cfg = pipeline.project_cfg(pid)
        base = config.PROJECTS_DIR / pid
        out = base / "shots" / f"{sid}.mp4"
        refs = pipeline.shot_refs(pid, row)
        prompt = (row["video_prompt"] or row["description"]) + ", single continuous shot, no cuts"
        style_lora = str(pipeline._meta(db.get_project(pid) or {}).get("style_lora") or "none")
        try:
            media.generate_video(cfg, prompt, out, first_frame=base / row["image_path"],
                                 refs=refs, duration=int(row["duration"]),
                                 ratio=cfg["media"]["ratio"], style_lora=style_lora)
            db.update_shot(sid, video_path=out.relative_to(base).as_posix(),
                           status="video_done", error="",
                           params=json.dumps({"duration": int(row["duration"]),
                                              "ratio": cfg["media"].get("ratio"),
                                              "refs": len(refs)}))
            db.x("UPDATE projects SET merged=0 WHERE id=?", (pid,))
            db.log(pid, f"视频重生成完成：{sid}", "ok")
        except Exception as exc:  # noqa: BLE001
            db.update_shot(sid, status="failed", error=str(exc)[:500])
            db.log(pid, f"视频重生成失败：{exc}", "error")

    background_tasks.add_task(_do)
    return {"ok": True}


@app.get("/api/resources")
async def resources():
    """只读展示云端媒体服务的运行状态（需要配置 admin_key）。"""
    cfg = config.load()
    media = cfg["media"]
    if not media.get("admin_key"):
        return {"configured": False, "accounts": []}
    base = media["base_url"].rstrip("/")
    try:
        with httpx.Client(timeout=10) as client:
            r = client.get(base + "/api/admin/accounts", headers={"X-Admin-Key": media["admin_key"]})
            r.raise_for_status()
            rows = r.json().get("accounts") or []
        return {"configured": True, "accounts": [
            {k: a.get(k) for k in ("name", "status", "group", "used_today", "remain")} for a in rows]}
    except Exception as exc:  # noqa: BLE001
        return {"configured": True, "error": str(exc)[:200], "accounts": []}


toonflow_proxy.register_api_fallback(app)

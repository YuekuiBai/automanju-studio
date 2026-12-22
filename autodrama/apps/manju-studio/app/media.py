"""媒体适配器：调用本地工作台或云端媒体服务（图片/视频），或 dry-run 本地合成占位素材。"""
from __future__ import annotations

import base64
import io
import os
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
from PIL import Image, ImageDraw

from . import config, genqueue

_last_call: dict[str, float] = {}


@contextmanager
def _gpu_slot(kind: str, out_path: Path | str):
    """本地生成统一排队：同机多项目不再抢显存，前端可显示排在第几、还要等多久。"""
    pid = ""
    try:
        rel = Path(out_path).resolve().relative_to(config.PROJECTS_DIR.resolve())
        pid = rel.parts[0]
    except (ValueError, OSError):
        pass
    genqueue.acquire(kind, pid, Path(out_path).name)
    try:
        yield
    finally:
        genqueue.release(kind)


def _size_for(ratio: str) -> tuple[int, int]:
    return {"9:16": (720, 1280), "16:9": (1280, 720), "1:1": (1024, 1024)}.get(ratio, (720, 1280))


# 生图最高画质：步数按模型满载，尺寸统一短边 1440（2K）。
# tela H3-Image 是 6 步 PDD 蒸馏，6 步即上限；flux3 走 30 步。
IMAGE_STEPS = {"tela": 6, "flux3": 30}
IMAGE_SIZES = {
    "16:9": (2560, 1440), "9:16": (1440, 2560), "1:1": (2048, 2048),
    "4:3": (2048, 1536), "3:4": (1536, 2048), "21:9": (2560, 1088),
}


def _throttle(kind: str, seconds: float) -> None:
    last = _last_call.get(kind, 0.0)
    wait = seconds - (time.time() - last)
    if wait > 0:
        time.sleep(wait)
    _last_call[kind] = time.time()


def _data_url(path: Path) -> str:
    mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode()


def _unique_data_urls(paths: list[Path] | tuple[Path, ...], limit: int = 10) -> list[str]:
    """按给定顺序转成 data URL，按内容去重，最多保留 limit 张。"""
    out: list[str] = []
    seen: set[str] = set()
    for p in paths:
        if not p:
            continue
        p = Path(p)
        if not p.exists():
            continue
        url = _data_url(p)
        if url in seen:
            continue
        seen.add(url)
        out.append(url)
        if len(out) >= limit:
            break
    return out


class MediaError(RuntimeError):
    pass


def _http_error(resp: httpx.Response) -> str:
    try:
        payload = resp.json()
        return str(payload.get("detail") or payload)[:300]
    except Exception:
        return resp.text[:300]


def generate_image(cfg: dict, prompt: str, out_path: Path, refs: list[Path] | None = None,
                   ratio: str | None = None, label: str = "") -> Path:
    media = cfg["media"]
    ratio = ratio or media.get("ratio") or "9:16"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if media.get("dry_run"):
        return _dry_image(prompt, out_path, ratio, label)

    provider = str(media.get("image_provider") or media.get("provider") or "auto").lower()
    if provider in ("local", "auto"):
        try:
            return _local_image(cfg, prompt, out_path, ratio, refs)
        except Exception as exc:
            if provider == "local":
                raise
            print(f"[media] 本地生图失败，回落到云端服务：{exc}", flush=True)

    _throttle("image", float(media.get("min_interval_image") or 0))
    body = {
        "model": media.get("image_model"),
        "prompt": prompt,
        "ratio": ratio,
        "response_format": "b64_json",
    }
    refs = [p for p in (refs or []) if p and Path(p).exists()]
    if refs:
        body["reference_images"] = _unique_data_urls(refs, limit=10)
    url = media["base_url"].rstrip("/") + "/v1/images/generations"
    headers = {"Authorization": "Bearer " + (media.get("api_key") or "")}
    try:
        with httpx.Client(timeout=300) as client:
            resp = client.post(url, headers=headers, json=body)
            if resp.status_code != 200:
                raise MediaError(f"生图失败 HTTP {resp.status_code}: {_http_error(resp)}")
            data = resp.json()
            item = (data.get("data") or [{}])[0]
            raw = base64.b64decode(item["b64_json"]) if item.get("b64_json") else None
            if raw is None and item.get("url"):
                raw = client.get(item["url"], timeout=120).content
            if not raw:
                raise MediaError("生图返回里没有图片数据")
        out_path.write_bytes(raw)
        return out_path
    except Exception as exc:
        # 云端生图失败 → 回落本地 tela H3-Image（默认云端链路的保底）
        if not media.get("image_fallback_tela", True):
            raise
        print(f"[media] 云端生图失败（{str(exc)[:120]}），回落本地 tela H3-Image", flush=True)
        return _tela_image(cfg, prompt, out_path, ratio)


def _tela_image(cfg: dict, prompt: str, out_path: Path, ratio: str | None = None) -> Path:
    """经 /gw 调用本地 tela H3-Image 生图（云端链路的保底通道）。"""
    media = cfg["media"]
    if media.get("tela_http"):
        return _tela_http_image(cfg, prompt, out_path, str(ratio or media.get("ratio") or "9:16"))
    base = _local_base(cfg)
    ratio = ratio or str(media.get("ratio") or "16:9")
    width, height = IMAGE_SIZES.get(ratio, (2048, 2048))
    payload = {"engine": "tela", "prompt": prompt, "ratio": ratio,
               "width": width, "height": height,
               "steps": IMAGE_STEPS["tela"], "seed": -1}
    with httpx.Client(timeout=1200) as client, _gpu_slot("image", out_path):
        resp = client.post(base + "/v1/local/image", json=payload)
        if resp.status_code != 200:
            raise MediaError(f"tela 生图失败 HTTP {resp.status_code}: {_http_error(resp)}")
        url = str(resp.json().get("images", [{}])[0].get("url") or "")
        if not url:
            raise MediaError("tela 生图返回缺少图片")
        if url.startswith("/"):
            url = base.split("/gw")[0] + url
        raw = client.get(url, timeout=300).content
        if not raw:
            raise MediaError("tela 生图下载为空")
    out_path.write_bytes(raw)
    return out_path



def _load_prompt_router():
    """加载仓库内通用提示词路由器（存在则返回模块，不存在则返回 None）。"""
    import importlib.util, os, sys
    root = Path(os.environ.get("MANJU_PROMPTS_DIR", str(Path(__file__).resolve().parents[4] / "prompts")))
    py = root / "router.py"
    if not py.exists():
        return None
    try:
        spec = importlib.util.spec_from_file_location("manju_prompt_router", py)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


def prompt_engine(cfg: dict, task: str) -> str:
    """当前任务应使用的提示词模块（h3-video / seedance-video / h3-image / seedream-image）。"""
    r = _load_prompt_router()
    if r:
        try:
            return r.detect_engine(cfg, task)
        except Exception:
            pass
    return "h3-image" if task == "image" else "h3-video"


def _local_base(cfg: dict) -> str:
    media = cfg["media"]
    return str(media.get("local_base_url") or "http://127.0.0.1:8100/gw").rstrip("/")


# ---- Tela HTTP 服务直连（media.tela_http = true 时启用） ----
# 适用于 Tela `serve` 已常驻的部署：图像 /v1/images/generations（带参考图走 /edits），
# 视频 /v1/videos 异步任务 + 轮询 + /content 下载。默认 20 步、不挂 LoRA。
# 视频：本地 FL2VA/Ref2VA 最大只到 768p，9:16 为 768x1344
TELA_HTTP_VIDEO_SIZES = {
    "16:9": "1344x768", "9:16": "768x1344", "1:1": "1024x1024",
    "4:3": "1152x864", "3:4": "864x1152", "21:9": "1344x576",
}
# 图片：H3-Image 静帧可到 16.82MP，这里统一按 2K 生成（约 2.36MP）
TELA_HTTP_IMAGE_SIZES = {
    "16:9": "2048x1152", "9:16": "1152x2048", "1:1": "2048x2048",
    "4:3": "2048x1536", "3:4": "1536x2048", "21:9": "2048x896",
}
TELA_DEFAULT_NEGATIVE = "模糊，低清晰度，噪点，水印，文字乱码，多余手指，五官变形，透视错误"
TELA_HTTP_VIDEO_OPTIONS = ["lora=none", "spark=on", "shift=6/3", "step-cache=liteca", "spectral=on"]


def _tela_base(cfg: dict) -> str:
    return str(cfg["media"].get("tela_base_url") or "http://127.0.0.1:8767").rstrip("/")


def _tela_headers(cfg: dict) -> dict:
    key = str(cfg["media"].get("tela_api_key") or os.environ.get("TELA_API_KEY") or "local")
    return {"Authorization": "Bearer " + key}


def _tela_http_image(cfg: dict, prompt: str, out_path: Path, ratio: str,
                     refs: list[Path] | None = None) -> Path:
    media = cfg["media"]
    base = _tela_base(cfg)
    size = str(media.get("tela_image_size") or TELA_HTTP_IMAGE_SIZES.get(ratio) or "1152x2048")
    neg = str(media.get("tela_negative_prompt") or TELA_DEFAULT_NEGATIVE).strip()
    options = ["lora=none"]
    if neg:
        options.append("prompt-neg=" + neg)
    body = {
        "model": str(media.get("tela_image_model") or "minimax-h3-image-int4.safetensors"),
        "prompt": prompt,
        "size": size,
        "n": 1,
        "response_format": "b64_json",
        "options": options,
    }
    endpoint = "/v1/images/generations"
    urls = _unique_data_urls([Path(p) for p in (refs or []) if p and Path(p).exists()], limit=3)
    if urls:
        endpoint = "/v1/images/edits"
        body["images"] = urls
    with httpx.Client(timeout=1800, headers=_tela_headers(cfg)) as client, _gpu_slot("image", out_path):
        resp = client.post(base + endpoint, json=body)
        if resp.status_code != 200:
            raise MediaError(f"Tela 生图失败 HTTP {resp.status_code}: {_http_error(resp)}")
        data = resp.json()
        item = (data.get("data") or [{}])[0]
        raw = base64.b64decode(item["b64_json"]) if item.get("b64_json") else None
        if raw is None and item.get("url"):
            raw = client.get(item["url"], timeout=300).content
        if not raw:
            raise MediaError("Tela 生图返回里没有图片数据")
    out_path.write_bytes(raw)
    return out_path


def _tela_http_video(cfg: dict, prompt: str, out_path: Path, first_frame: Path | None,
                     refs: list[Path] | None, duration: int, ratio: str,
                     steps: int | None = None, multi_ref: bool = False,
                     last_frame: Path | None = None, style_lora: str = "none") -> Path:
    media = cfg["media"]
    base = _tela_base(cfg)
    size = TELA_HTTP_VIDEO_SIZES.get(ratio, "768x1344")
    frames = max(25, round(int(duration) * 24))
    body = {
        "model": str(media.get("tela_video_model") or "minimax-h3-fl2va-int4.safetensors"),
        "prompt": prompt,
        "size": size,
        "frames": frames,
        "audio": "generate",
        "steps": max(int(steps or 0), int(media.get("tela_video_steps") or 20)),
        "sampler": "euler",
        "cfg": 1.0,
        "options": list(TELA_HTTP_VIDEO_OPTIONS),
    }
    if first_frame and Path(first_frame).exists():
        body["first_frame"] = _data_url(Path(first_frame))
    if last_frame and Path(last_frame).exists():
        body["last_frame"] = _data_url(Path(last_frame))
    if multi_ref and refs:
        extra = _unique_data_urls([Path(p) for p in refs if p], limit=3)
        if extra:
            body["refs"] = extra
    timeout = float(media.get("video_timeout") or 1200)
    with httpx.Client(timeout=120, headers=_tela_headers(cfg)) as client, _gpu_slot("video", out_path):
        resp = client.post(base + "/v1/videos", json=body)
        if resp.status_code not in (200, 202):
            raise MediaError(f"Tela 生视频失败 HTTP {resp.status_code}: {_http_error(resp)}")
        tid = (resp.json() or {}).get("id")
        if not tid:
            raise MediaError(f"Tela 视频受理返回异常: {resp.text[:200]}")
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(5)
            r = client.get(f"{base}/v1/videos/{tid}")
            if r.status_code != 200:
                continue
            info = r.json()
            status = info.get("status")
            if status == "completed":
                fr = client.get(f"{base}/v1/videos/{tid}/content", timeout=300)
                if fr.status_code != 200:
                    raise MediaError(f"下载 Tela 视频失败 HTTP {fr.status_code}")
                out_path.write_bytes(fr.content)
                return out_path
            if status == "failed":
                raise MediaError("Tela 视频生成失败：" + str(info.get("error") or "")[:300])
    raise MediaError("Tela 视频生成超时")


def _local_image(cfg: dict, prompt: str, out_path: Path, ratio: str,
                 refs: list[Path] | None = None) -> Path:
    media = cfg["media"]
    if media.get("tela_http"):
        return _tela_http_image(cfg, prompt, out_path, ratio, refs)
    base = _local_base(cfg)
    engine = media.get("local_image_engine") or "tela"
    # 生图不降档：tela H3-Image 是 6 步 PDD 蒸馏，6 步就是满血；flux3 固定 30 步。
    steps = max(int(media.get("image_steps") or 6), IMAGE_STEPS[engine])
    width, height = IMAGE_SIZES.get(ratio, (2048, 2048))
    payload = {
        "engine": engine,
        "prompt": prompt,
        "ratio": ratio,
        "width": width,
        "height": height,
        "steps": steps,
    }
    if refs:
        # 分镜图默认多参考：角色 / 场景 / 道具一起传给本地生图
        payload["reference_images"] = _unique_data_urls(refs, limit=9)
    with httpx.Client(timeout=2400) as client, _gpu_slot("image", out_path):
        resp = client.post(base + "/v1/local/image", json=payload)
        if resp.status_code != 200:
            raise MediaError(f"本地生图失败 HTTP {resp.status_code}: {_http_error(resp)}")
        images = resp.json().get("images") or []
        if not images:
            raise MediaError("本地生图没有返回图片")
        url = str(images[0].get("url") or "")
        if not url:
            raise MediaError("本地生图返回缺少 url")
        if url.startswith("/"):
            url = base.split("/gw")[0] + url   # 相对路径已含 /gw 前缀，只拼源站点
        raw = client.get(url, timeout=300).content
        if not raw:
            raise MediaError("本地生图下载为空")
    out_path.write_bytes(raw)
    return out_path


def _local_video(cfg: dict, prompt: str, out_path: Path, first_frame: Path | None,
                 refs: list[Path] | None, duration: int, ratio: str,
                 steps: int | None = None, multi_ref: bool = False,
                 last_frame: Path | None = None, style_lora: str = "none") -> Path:
    media = cfg["media"]
    if media.get("tela_http"):
        return _tela_http_video(cfg, prompt, out_path, first_frame, refs, duration, ratio,
                                steps=steps, multi_ref=multi_ref, last_frame=last_frame,
                                style_lora=style_lora)
    base = _local_base(cfg)
    payload = {
        "engine": media.get("local_video_engine") or "h3",
        "prompt": prompt,
        "duration": duration,
        "ratio": ratio,
    }
    if style_lora and style_lora != "none":
        # 画面风格 LoRA：由工作台按 id 换成对应权重，并在 nvfp4 底座上用 :branch 叠加
        payload["style_lora"] = style_lora
    steps = int(steps) if steps else None
    if steps:
        payload["steps"] = steps
        if steps == 8:
            payload["tier"] = "fast"
    elif media.get("local_video_tier") == "fast":
        payload["tier"] = "fast"
        payload["steps"] = 8
    frame = first_frame or (refs[0] if refs else None)
    if frame and Path(frame).exists():
        payload["first_frame"] = _data_url(Path(frame))
    if last_frame and Path(last_frame).exists():
        payload["last_frame"] = _data_url(Path(last_frame))
    if multi_ref and refs:
        # 多参考图：服务端会切到 ref2va 权重并走 4 步 turbo LoRA
        payload["reference_images"] = _unique_data_urls(refs, limit=9)
    with httpx.Client(timeout=4000) as client, _gpu_slot("video", out_path):
        resp = client.post(base + "/v1/local/video", json=payload)
        if resp.status_code != 200:
            raise MediaError(f"本地生视频失败 HTTP {resp.status_code}: {_http_error(resp)}")
        videos = resp.json().get("videos") or []
        if not videos:
            raise MediaError("本地生视频没有返回成片")
        url = str(videos[0].get("url") or "")
        if not url:
            raise MediaError("本地生视频返回缺少 url")
        if url.startswith("/"):
            url = base.split("/gw")[0] + url   # 相对路径已含 /gw 前缀，只拼源站点
        raw = client.get(url, timeout=600).content
        if not raw:
            raise MediaError("本地成片下载为空")
    out_path.write_bytes(raw)
    return out_path


def generate_video(cfg: dict, prompt: str, out_path: Path, first_frame: Path | None = None,
                   refs: list[Path] | None = None, duration: int | None = None,
                   ratio: str | None = None, steps: int | None = None,
                   multi_ref: bool = False, last_frame: Path | None = None,
                   style_lora: str = "none") -> Path:
    media = cfg["media"]
    ratio = ratio or media.get("ratio") or "9:16"
    duration = int(duration or media.get("duration") or 15)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if media.get("dry_run"):
        return _dry_video(prompt, out_path, ratio, duration)

    provider = str(media.get("video_provider") or media.get("provider") or "auto").lower()
    if provider in ("local", "auto"):
        try:
            return _local_video(cfg, prompt, out_path, first_frame, refs, duration, ratio,
                                steps=steps, multi_ref=multi_ref, last_frame=last_frame,
                                style_lora=style_lora)
        except Exception as exc:
            if provider == "local":
                raise
            print(f"[media] 本地生视频失败，回落到云端服务：{exc}", flush=True)

    _throttle("video", float(media.get("min_interval_video") or 0))
    body = {
        "model": media.get("video_model"),
        "prompt": prompt,
        "duration": duration,
        "ratio": ratio,
    }
    # 可选：显式声明执行模式，交给云端服务按其支持的取值处理。
    if media.get("execution_mode"):
        body["execution_mode"] = media["execution_mode"]
    # 可选：声明参考图来源。
    if media.get("reference_source"):
        body["reference_source"] = media["reference_source"]
    # 视频接口：reference_images 第一位是首帧，后面跟角色/场景/道具参考图。
    # image_url 保留为同一张首帧，兼容只认旧字段的服务端（服务端会按内容去重）。
    ordered: list[Path] = []
    has_first = bool(first_frame and Path(first_frame).exists())
    if has_first:
        ordered.append(Path(first_frame))
    ordered.extend(Path(p) for p in (refs or []) if p)
    urls = _unique_data_urls(ordered, limit=10)
    if urls:
        body["reference_images"] = urls
        if has_first:
            body["image_url"] = urls[0]
    url = media["base_url"].rstrip("/") + "/v1/videos"
    headers = {"Authorization": "Bearer " + (media.get("api_key") or "")}
    with httpx.Client(timeout=120) as client:
        resp = client.post(url, headers=headers, json=body)
        if resp.status_code not in (200, 202) and "execution_mode" in body:
            # 若服务端不接受该执行模式声明，去掉字段后重试一次
            detail = _http_error(resp)
            if any(k in detail for k in ("execution_mode", "模式", "mode")):
                body.pop("execution_mode")
                resp = client.post(url, headers=headers, json=body)
        if resp.status_code not in (200, 202):
            raise MediaError(f"视频受理失败 HTTP {resp.status_code}: {_http_error(resp)}")
        task = resp.json()
        tid = task.get("id")
        if not tid:
            raise MediaError(f"视频受理返回异常: {task}")
        deadline = time.time() + float(media.get("video_timeout") or 1200)
        while time.time() < deadline:
            time.sleep(10)
            r = client.get(f"{url}/{tid}", headers=headers)
            if r.status_code != 200:
                continue
            info = r.json()
            status = info.get("status")
            if status == "completed":
                file_resp = client.get(f"{url}/{tid}/content", headers=headers, timeout=300)
                if file_resp.status_code != 200:
                    raise MediaError(f"下载成片失败 HTTP {file_resp.status_code}")
                out_path.write_bytes(file_resp.content)
                return out_path
            if status == "failed":
                raise MediaError("视频生成失败：" + str(info.get("error") or "")[:300])
    raise MediaError("视频生成超时")


def _dry_image(prompt: str, out_path: Path, ratio: str, label: str) -> Path:
    w, h = _size_for(ratio)
    img = Image.new("RGB", (w, h), (24, 32, 58))
    draw = ImageDraw.Draw(img)
    for y in range(h):
        draw.line([(0, y), (w, y)], fill=(24 + y * 40 // h, 32 + y * 20 // h, 58 + y * 90 // h))
    draw.rectangle([w * 0.08, h * 0.08, w * 0.92, h * 0.92], outline=(255, 255, 255), width=3)
    draw.text((w * 0.12, h * 0.12), (label or "ASSET")[:32], fill=(255, 255, 255))
    draw.text((w * 0.12, h * 0.17), "DRY RUN", fill=(255, 210, 120))
    for i, line in enumerate(_wrap(prompt, 30)[:10]):
        draw.text((w * 0.12, h * 0.24 + i * 22), line, fill=(220, 225, 240))
    img.save(out_path)
    return out_path


def _dry_video(prompt: str, out_path: Path, ratio: str, duration: int) -> Path:
    w, h = _size_for(ratio)
    ffmpeg = _ffmpeg()
    color = "0x1b2a4a" if "night" in prompt.lower() else "0x2a1b4a"
    cmd = [
        ffmpeg, "-y", "-f", "lavfi", "-i", f"color=c={color}:s={w}x{h}:d={duration}:r=24",
        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-shortest",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k", str(out_path),
    ]
    subprocess.run(cmd, check=True, capture_output=True, timeout=600)
    return out_path


def _wrap(text: str, n: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        if len(cur) + len(w) + 1 > n:
            lines.append(cur)
            cur = w
        else:
            cur = (cur + " " + w).strip()
    if cur:
        lines.append(cur)
    return lines


def _ffmpeg() -> str:
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()

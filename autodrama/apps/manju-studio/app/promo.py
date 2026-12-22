"""宣传片融合方案：60 秒六章（Qwen4 写词 → 本地出片 → 硬切拼片 → 字幕版面 → 旁白混音）。

骨架固定，不让模型算时长：
  226 / 260 / 260 / 226 / 243 / 226 帧（24fps，1441 帧 ≈ 60.04s，全部落在 tela 的 17k+5 帧网格）
Qwen4 只负责每章的六段式英文提示词、中文字幕与中文旁白。

产出（data/projects/<pid>/）：
  film.json      六章提示词/字幕/旁白
  clips/cN.mp4   每章片段，可单独重跑
  base.mp4       像素层硬切拼接
  base_sub.mp4   烧入字幕与章节号
  final.mp4      成片（含旁白与环境声闪避）

已知限制（不阻断出片）：本地视频模型在人物手部、人群密集与抽象数据流镜头会出现穿模、
表意不清；换上更强的视频模型或继续收紧提示词后，同一套骨架直接复跑即可，不需要改流程。
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import httpx
from PIL import Image

from . import config, db, llm as llm_mod, media, pipeline, stock

FPS = 24
CHAPTER_FRAMES = (226, 260, 260, 226, 243, 226)
TOTAL_FRAMES = sum(CHAPTER_FRAMES)
LEAD = 0.8                      # 人声相对章节切点的延迟
TOTAL_SECONDS = round(TOTAL_FRAMES / FPS, 3)

FONT = Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc")
MANJU_ROOT = config.ROOT.parents[2]
TTS_PY = MANJU_ROOT / "tts-venv" / "bin" / "python"
TTS_SCRIPT = Path(__file__).with_name("promo_tts.py")

# ffmpeg/TTS 一律带超时：卡死的转码会永久占住项目线程
FFMPEG_TIMEOUT = 1800


def _run(cmd, **kwargs):
    kwargs.setdefault("timeout", FFMPEG_TIMEOUT)
    return subprocess.run(cmd, **kwargs)


VOICE = ("(一位四十多岁的男声在念纪录片旁白，胸腔共鸣的低沉中音，语速偏慢，"
         "句子之间留出呼吸，情绪克制而温和，不带播音腔的夸张起伏)")

SYSTEM = """你是城市/品牌宣传片导演，为 AI 生成式视频写分镜提示词。

事实只能来自用户给的 Brief，不得编造其他地名、机构、数字、人名。
写作要求：
1. 共 6 章，每章一条提示词，必须是英文，120-180 词，严格按六段式分行：
Style / Scene / Camera / Action / Audio / Negative
2. 真实电影摄影质感：写明镜头焦段、光比、景深、胶片颗粒、调色倾向。
3. 画面里绝对不能出现任何文字、字幕、招牌文字、logo、水印。
4. 每章只写一个连续镜头内的时间推进，不要写分镜序号，不要写具体秒数。
5. Audio 段只写环境声与氛围音乐（风声、机械低鸣、人群、雨、脚步、低频 pad），不写人声台词。
6. 6 章共用一套视觉母题（例如一道游走的细光带），但每章的表现方式必须不同。
7. 提示词里不要描述人脸特写和手指动作——本地视频模型在这些地方容易穿模。
8. 运镜必须服务信息：优先固定机位加缓慢推近、横向平移、升降；禁止无意义的环绕、旋转、俯冲和手持晃动。
   景深写"主体实、背景略虚"，不要通篇写 shallow depth of field——整屏发虚会让成片显糊。
9. 输出严格 JSON，不要解释：
{"title":"片名","tagline":"一句口号","chapters":[
 {"id":1,"chapter":"4-8 字中文小标题",
  "prompt":"英文六段式提示词",
  "negative":"英文负向词","subtitle":"8-14 个汉字","vo":"18-32 字中文旁白，口语化可朗读"}]}
6 章都要有，id 从 1 到 6。"""

CHAPTER_ROLES = """
章节任务（总时长 60 秒，六章等分）：
1 开场：地理与历史底色，一个能让人一眼认出这座城市的画面
2 产业：制造/生产现场，机器与人手的协作，金属与光线
3 流通：市场、人群、物流或交易场景，秩序感与规模感
4 技术：屏幕、机房、虚拟拍摄或实验室，抽象数据要落到具体物件上
5 温度：医疗、教育、社区等民生场景，暖光，情绪克制
6 收束：城市全景或夜景航拍，母题收束，镜头缓缓后拉"""

MONTAGE_SYSTEM = """你是宣传片导演兼剪辑师，用一组图片剪出 60 秒成片（不走视频模型）。

事实只能来自用户给的 Brief，不得编造其他地名、机构、数字、人名。
写作要求：
1. 共 6 章，每章约 10 秒；每章给 1 条字幕、1 句旁白、1 个找图关键词、1 条补图提示词、1 个运镜。
2. query：英文检索关键词，3-6 个词，具体名词 + 场景（例：Jinhua ancient town night alley），
   用于图库检索，不要写抽象概念，不要写"AI""未来"这类搜不到实物的词。
3. shot：英文生图提示词，一句话写清主体 / 环境 / 光线 / 构图 / 胶片质感，
   检索不到图时按它本地补拍；画面里绝对不能出现任何文字、招牌文字、logo、水印。
4. move：只能从 push（推近）/ pull（拉远）/ left（向左平移）/ right（向右平移）里选一个。
5. subtitle：8-14 个汉字；vo：18-32 字中文旁白，口语化可朗读，句子之间留呼吸。
6. 六章要有一条视觉线索（同一种光或同一种材质），但主体必须不同，不要六张相似的城市全景。
7. 输出严格 JSON，不要解释：
{"title":"片名","tagline":"一句口号","chapters":[
 {"id":1,"chapter":"4-8 字中文小标题","query":"英文检索词","shot":"英文生图提示词",
  "move":"push","subtitle":"8-14 个汉字","vo":"18-32 字中文旁白"}]}
6 章都要有，id 从 1 到 6。"""

MOVES = {"push", "pull", "left", "right"}


DURATION_PAT = re.compile(
    r"\b(?:over|in|across)\s+(?:one|a)\s+(?:continuous|unbroken|single)?\s*"
    r"(?:\w+\s+){0,3}(?:second|seconds|minute|minutes)\b[, ]*", re.I)

DEFAULT_NEG = ("text, subtitles, captions, watermark, logo, signage letters, cartoon, anime, "
               "3d render, plastic skin, distorted hands, extra fingers, duplicate people, "
               "oversaturated, low resolution")


# ---------------------------------------------------------------- 基础工具

def _pdir(pid: str) -> Path:
    return config.PROJECTS_DIR / pid


def _meta(row: dict | None) -> dict:
    raw = (row or {}).get("meta") or "{}"
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _promo_of(row: dict | None) -> dict:
    return _meta(row).get("promo") or {}


def _update_promo(pid: str, **fields) -> dict:
    """meta.promo 是宣传片的唯一事实来源：章节、阶段、成片都写在这里。"""
    row = db.get_project(pid)
    if not row:
        return {}
    meta = _meta(row)
    promo = meta.get("promo") or {}
    promo.update(fields)
    promo["updated_at"] = time.time()
    meta["promo"] = promo
    db.update_project(pid, meta=json.dumps(meta, ensure_ascii=False))
    return promo


def _update_chapter(pid: str, index: int, **fields) -> None:
    promo = _promo_of(db.get_project(pid))
    chapters = promo.get("chapters") or []
    if 0 <= index < len(chapters):
        chapters[index].update(fields)
        _update_promo(pid, chapters=chapters)


def _set(pid: str, stage: str, progress: int) -> None:
    db.update_project(pid, stage=stage, progress=max(0, min(99, progress)), status="running")


def _cancelled(pid: str) -> bool:
    row = db.get_project(pid)
    return bool(row and row.get("status") == "cancelled")


def _ffmpeg() -> str:
    return media._ffmpeg()


def _duration(path: Path) -> float:
    """用 ffmpeg -i 的 stderr 读时长，不依赖 ffprobe。"""
    out = _run([_ffmpeg(), "-hide_banner", "-i", str(path)],
                        capture_output=True, text=True).stderr or ""
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)", out)
    if not match:
        return 0.0
    h, m, s = match.groups()
    return int(h) * 3600 + int(m) * 60 + float(s)


def _has_audio(path: Path) -> bool:
    out = _run([_ffmpeg(), "-hide_banner", "-i", str(path)],
                        capture_output=True, text=True).stderr or ""
    return "Audio:" in out


def _lufs(path: Path) -> float:
    raw = _run([_ffmpeg(), "-i", str(path), "-af",
                          "loudnorm=print_format=json", "-f", "null", "-"],
                         capture_output=True, text=True).stderr or ""
    try:
        return float(json.loads(raw[raw.rindex("{"):raw.rindex("}") + 1])["input_i"])
    except (ValueError, KeyError):
        return -23.0


def _target_size(ratio: str) -> tuple[int, int]:
    """短边固定 1080，长边按比例取偶数。"""
    try:
        rw, rh = (int(x) for x in str(ratio or "16:9").split(":"))
    except Exception:  # noqa: BLE001
        rw, rh = 16, 9
    if rw >= rh:
        return int(round(1080 * rw / rh / 2) * 2), 1080
    return 1080, int(round(1080 * rh / rw / 2) * 2)


def _clean_prompt(text: str) -> str:
    """拆掉模型自己写的 Negative 段与时长描述，时长只由骨架决定。"""
    cut = re.search(r"\n\s*Negative\s*:", text or "", re.I)
    body = (text[:cut.start()] if cut else text or "").strip()
    body = DURATION_PAT.sub("", body)
    body = re.sub(r"\bthe light motif\b", "a thin cyan-blue filament", body, flags=re.I)
    body = re.sub(r"[ \t]+", " ", body)
    body = re.sub(r"\n{3,}", "\n\n", body)
    return body.strip()


def _prep_first_frame(src: Path, dst: Path) -> Path | None:
    """裁掉底部 28%：照片里的招牌/围挡喂给图生视频会变成动态乱码。"""
    try:
        im = Image.open(src).convert("RGB")
        w, h = im.size
        im.crop((0, 0, w, int(h * 0.72))).save(dst, quality=95)
        return dst
    except Exception:  # noqa: BLE001
        return None


def _cover_src(pid: str) -> Path | None:
    base = _pdir(pid)
    for name in ("cover.jpg", "cover.jpeg", "cover.png", "cover.webp"):
        path = base / name
        if path.is_file():
            return path
    return None


# ---------------------------------------------------------------- 规划：Qwen4 写六章

def _user_prompt(project: dict) -> str:
    style = (project.get("style") or "").strip()
    lines = [
        f"Brief：\n{project.get('idea') or ''}".strip(),
        CHAPTER_ROLES.strip(),
        f"全片 60 秒，6 章，每章约 10 秒；字幕为中文，旁白为中文。",
    ]
    if style:
        lines.append(f"统一视觉风格：{style}")
    return "\n\n".join(lines)


def _chat(cfg: dict, project: dict, system: str = SYSTEM, extra: str = "") -> dict:
    llm = cfg["llm"]
    if llm.get("provider") == "mock" or not llm.get("base_url"):
        raise RuntimeError("宣传片需要文本模型：当前配置是 mock，请先在设置里选一个可用模型")
    if llm.get("provider") == "local":
        llm_mod.ensure_local_llm(llm)
    url = str(llm["base_url"]).rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if llm.get("api_key"):
        headers["Authorization"] = "Bearer " + llm["api_key"]
    user = _user_prompt(project) + (("\n\n" + extra) if extra else "")
    payload = {
        "model": llm.get("model"),
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "temperature": float(llm.get("temperature") or 0.85),
        "response_format": {"type": "json_object"},
    }
    last_err = None
    for attempt in range(2):
        try:
            with httpx.Client(timeout=float(llm.get("timeout") or 900)) as client:
                resp = client.post(url, headers=headers, json=payload)
                if resp.status_code == 400 and attempt == 0:
                    payload.pop("response_format", None)   # 网关不支持 json mode
                    continue
                resp.raise_for_status()
                data = resp.json()
                msg = data["choices"][0]["message"]
                text = (msg.get("content") or "").strip() or (msg.get("reasoning_content") or "")
                start, end = text.find("{"), text.rfind("}")
                if start < 0 or end < 0:
                    raise RuntimeError("模型输出里找不到 JSON")
                return json.loads(text[start:end + 1])
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(1.5)
    raise RuntimeError(f"文本模型调用失败：{last_err}")


def _normalize_chapters(raw: dict) -> list[dict]:
    items = raw.get("chapters") or raw.get("shots") or []
    by_id: dict[int, dict] = {}
    for n, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        try:
            by_id[int(item.get("id") or n + 1)] = item
        except (TypeError, ValueError):
            continue
    out = []
    for n, frames in enumerate(CHAPTER_FRAMES, 1):
        item = by_id.get(n) or {}
        prompt = _clean_prompt(str(item.get("prompt") or ""))
        if not prompt:
            raise RuntimeError(f"第 {n} 章没有提示词，模型输出不完整")
        out.append({
            "id": n,
            "chapter": str(item.get("chapter") or f"第{n}章").strip()[:16],
            "frames": frames,
            "prompt": prompt,
            "negative": str(item.get("negative") or DEFAULT_NEG).strip(),
            "subtitle": str(item.get("subtitle") or item.get("chapter") or "").strip()[:24],
            "vo": str(item.get("vo") or "").strip()[:80],
            "status": "pending",
            "video": "",
            "seconds": round(frames / FPS, 3),
            "error": "",
        })
    return out


def _sync_shots(pid: str, chapters: list[dict]) -> None:
    """章节落到 shots 表（episode=1，idx=0..5），详情页与素材页都能直接复用。"""
    db.x("DELETE FROM shots WHERE project_id=?", (pid,))
    tag = pid.rsplit("_", 1)[-1]
    for i, ch in enumerate(chapters):
        sid = f"{tag}_c{i + 1}"
        db.insert_shot(pid, sid, 1, i, int(round(ch["frames"] / FPS)),
                       ch["chapter"], "", ch["vo"], "", ch["prompt"])
        db.update_shot(sid, params=json.dumps(
            {"frames": ch["frames"], "subtitle": ch["subtitle"], "vo": ch["vo"],
             "negative": ch["negative"]}, ensure_ascii=False))


def plan(cfg: dict, pid: str, project: dict) -> list[dict]:
    db.log(pid, "宣传片：调用文本模型写六章提示词、字幕与旁白…")
    _set(pid, "promo_plan", 3)
    raw = _chat(cfg, project)
    chapters = _normalize_chapters(raw)
    base = _pdir(pid)
    base.mkdir(parents=True, exist_ok=True)
    film = {
        "title": str(raw.get("title") or project.get("title") or "").strip()[:60],
        "tagline": str(raw.get("tagline") or "").strip()[:40],
        "fps": FPS,
        "chapters": chapters,
    }
    (base / "film.json").write_text(json.dumps(film, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
    _sync_shots(pid, chapters)
    _update_promo(pid, enabled=True, tagline=film["tagline"], chapters=chapters,
                  fps=FPS, total_seconds=TOTAL_SECONDS, stage="plan", final="")
    if film["title"] and not _meta(project).get("title_locked"):
        db.update_project(pid, title=film["title"])
    db.log(pid, f"宣传片：六章已定稿｜{film['title']}｜{film['tagline']}")
    return chapters


# ---------------------------------------------------------------- 素材剪辑：规划

def _montage_roles(total: int) -> str:
    return (CHAPTER_ROLES.strip()
            + f"\n\n全片用图约 {total} 张，六章平分（每章 2-5 张），同一个主体不要重复出现。")


def _normalize_montage(raw: dict, total: int) -> list[dict]:
    items = raw.get("chapters") or raw.get("shots") or []
    by_id: dict[int, dict] = {}
    for n, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        try:
            by_id[int(item.get("id") or n + 1)] = item
        except (TypeError, ValueError):
            continue
    total = max(6, int(total or 18))
    base, rest = divmod(total, len(CHAPTER_FRAMES))
    out = []
    for n, frames in enumerate(CHAPTER_FRAMES, 1):
        item = by_id.get(n) or {}
        query = str(item.get("query") or "").strip()[:200]
        shot = str(item.get("shot") or item.get("prompt") or "").strip()[:600]
        if not query and not shot:
            raise RuntimeError(f"第 {n} 章没有找图关键词，模型输出不完整")
        move = str(item.get("move") or "push").strip().lower()
        out.append({
            "id": n,
            "chapter": str(item.get("chapter") or f"第{n}章").strip()[:16],
            "frames": frames,
            "query": query or shot,
            "shot": shot or query,
            "move": move if move in MOVES else "push",
            "prompt": shot or query,
            "negative": "",
            "subtitle": str(item.get("subtitle") or item.get("chapter") or "").strip()[:24],
            "vo": str(item.get("vo") or "").strip()[:80],
            "images": base + (1 if n <= rest else 0),
            "image_paths": [],
            "status": "pending",
            "video": "",
            "seconds": round(frames / FPS, 3),
            "error": "",
        })
    return out


def plan_montage(cfg: dict, pid: str, project: dict) -> list[dict]:
    """六章字幕/旁白/找图关键词；不调用视频模型。"""
    promo = _promo_of(project)
    total = int(promo.get("image_count") or 18)
    db.log(pid, f"素材剪辑：调用文本模型写六章字幕、旁白与找图关键词（约 {total} 张图）…")
    _set(pid, "promo_plan", 3)
    raw = _chat(cfg, project, system=MONTAGE_SYSTEM,
                extra=_montage_roles(total))
    chapters = _normalize_montage(raw, total)
    base = _pdir(pid)
    base.mkdir(parents=True, exist_ok=True)
    film = {
        "title": str(raw.get("title") or project.get("title") or "").strip()[:60],
        "tagline": str(raw.get("tagline") or "").strip()[:40],
        "fps": FPS,
        "kind": "montage",
        "chapters": chapters,
    }
    (base / "film.json").write_text(json.dumps(film, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
    _sync_shots(pid, chapters)
    _update_promo(pid, enabled=True, mode="montage", image_count=total,
                  tagline=film["tagline"], chapters=chapters, fps=FPS,
                  total_seconds=TOTAL_SECONDS, stage="plan", final="")
    if film["title"] and not _meta(project).get("title_locked"):
        db.update_project(pid, title=film["title"])
    db.log(pid, f"素材剪辑：六章已定稿｜{film['title']}｜{film['tagline']}")
    return chapters


# ---------------------------------------------------------------- 素材剪辑：找图 / 补图

def _upload_pool(pid: str) -> list[Path]:
    base = _pdir(pid) / "uploads"
    if not base.is_dir():
        return []
    return sorted(p for p in base.iterdir()
                  if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"})


def _source_chapter(cfg: dict, pid: str, ch: dict, ratio: str,
                    uploads: list[Path], seen: set[str]) -> list[str]:
    """用户上传图优先 → 联网找图 → 本地生图补齐；返回项目内相对路径。"""
    base = _pdir(pid)
    work = base / "images" / f"c{ch['id']}"
    work.mkdir(parents=True, exist_ok=True)
    for old in work.glob("*"):
        if old.is_dir():
            shutil.rmtree(old, ignore_errors=True)
        else:
            old.unlink(missing_ok=True)
    need = max(1, int(ch.get("images") or 3))
    got: list[Path] = []

    while uploads and len(got) < need:
        src = uploads.pop(0)
        digest = hashlib.md5(src.read_bytes()).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        got.append(src)
    used_upload = len(got)

    if len(got) < need:
        found = stock.search(ch.get("query") or "", work / "web", need - len(got), seen)
        got += found
    used_web = len(got) - used_upload

    made = 0
    while len(got) < need:
        made += 1
        out = work / f"gen{made:02d}.jpg"
        try:
            media.generate_image(cfg, ch.get("shot") or ch.get("query") or "cinematic city view",
                                 out, ratio=ratio, label=f"第{ch['id']}章补图{made}")
        except Exception as exc:  # noqa: BLE001
            db.log(pid, f"第{ch['id']}章本地补图失败：{str(exc)[:160]}", "warn")
            break
        if out.exists():
            got.append(out)

    if not got:
        raise RuntimeError(f"第{ch['id']}章一张图都没拿到（联网与本地补图都失败）")
    db.log(pid, f"第{ch['id']}章素材：上传 {used_upload}｜联网 {used_web}｜补图 {len(got) - used_upload - used_web}")
    return [p.relative_to(base).as_posix() for p in got]


# ---------------------------------------------------------------- 素材剪辑：Ken Burns 剪片

def _kenburns(src: Path, dst: Path, frames: int, move: str,
              size: tuple[int, int]) -> None:
    w, h = size
    frames = max(2, int(frames))
    big_w, big_h = int(w * 1.15) // 2 * 2, int(h * 1.15) // 2 * 2
    if move in ("left", "right"):
        zoom = "1.12"
        x = (f"(iw-iw/zoom)*(on/{frames})" if move == "right"
             else f"(iw-iw/zoom)*(1-on/{frames})")
        y = "ih/2-(ih/zoom/2)"
    elif move == "pull":
        zoom = f"max(1.14-0.12*on/{frames},1.0)"
        x, y = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    else:
        zoom = f"min(1.0+0.12*on/{frames},1.14)"
        x, y = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    vf = (f"scale={big_w}:{big_h}:force_original_aspect_ratio=increase,"
          f"crop={big_w}:{big_h},"
          f"zoompan=z='{zoom}':x='{x}':y='{y}':d=1:s={w}x{h}:fps={FPS},"
          f"setsar=1,format=yuv420p")
    proc = _run([_ffmpeg(), "-y", "-v", "error", "-loop", "1",
                           "-framerate", str(FPS), "-t", f"{frames / FPS:.4f}",
                           "-i", str(src), "-vf", vf, "-c:v", "libx264",
                           "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                           "-an", str(dst)], capture_output=True, text=True)
    if proc.returncode != 0 or not dst.exists():
        raise RuntimeError("运镜片段生成失败：" + (proc.stderr or "")[-300:])


def _clip_chapter(pid: str, ch: dict, ratio: str, force: bool) -> None:
    """一章 = 若干张静帧 + 推拉平移，帧数与视频模式完全一致。"""
    out = _pdir(pid) / "clips" / f"c{ch['id']}.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    rels = ch.get("image_paths") or []
    if not rels:
        raise RuntimeError(f"第{ch['id']}章没有可用图片")
    if out.exists() and ch.get("status") == "done" and not force:
        return
    base = _pdir(pid)
    ch["status"], ch["error"] = "clipping", ""
    _update_chapter(pid, ch["id"] - 1, status="clipping", error="")
    seg_dir = base / "clips" / f"_kb{ch['id']}"
    seg_dir.mkdir(parents=True, exist_ok=True)
    frames, n = int(ch["frames"]), len(rels)
    per = max(2, frames // n)
    size = _target_size(ratio)
    files = []
    for i, rel in enumerate(rels, 1):
        seg = seg_dir / f"s{i:02d}.mp4"
        _kenburns(base / rel, seg, per if i < n else frames - per * (n - 1),
                  str(ch.get("move") or "push"), size)
        files.append(seg)
    list_file = seg_dir / "list.txt"
    list_file.write_text("\n".join(f"file '{p.as_posix()}'" for p in files), encoding="utf-8")
    proc = _run([_ffmpeg(), "-y", "-v", "error", "-f", "concat", "-safe", "0",
                           "-i", str(list_file), "-c:v", "libx264", "-preset", "veryfast",
                           "-crf", "18", "-pix_fmt", "yuv420p", "-r", str(FPS),
                           "-movflags", "+faststart", str(out)],
                          capture_output=True, text=True)
    if proc.returncode != 0 or not out.exists():
        raise RuntimeError("章节剪辑失败：" + (proc.stderr or "")[-300:])
    seconds = round(_duration(out) or frames / FPS, 3)
    rel = f"clips/c{ch['id']}.mp4"
    ch.update(status="done", video=rel, seconds=seconds, error="")
    _update_chapter(pid, ch["id"] - 1, status="done", video=rel,
                    seconds=seconds, error="", image_paths=rels,
                    images=len(rels))
    row = db.one("SELECT id FROM shots WHERE project_id=? AND idx=?", (pid, ch["id"] - 1))
    if row:
        db.update_shot(row["id"], video_path=rel, status="video_done", error="",
                       params=json.dumps({"frames": ch["frames"], "seconds": seconds,
                                          "subtitle": ch["subtitle"], "vo": ch["vo"],
                                          "images": len(rels), "move": ch.get("move")},
                                         ensure_ascii=False))
    db.log(pid, f"第{ch['id']}章 {ch['chapter']} 剪好：{seconds:.2f}s／{len(rels)} 张图")


def render_montage(cfg: dict, pid: str, chapters: list[dict], ratio: str,
                   only: int | None = None, force: bool = False) -> None:
    _set(pid, "promo_render", 5)
    uploads = _upload_pool(pid)
    seen: set[str] = set()
    todo = [ch for ch in chapters if only is None or ch["id"] - 1 == only]
    if not todo:
        raise RuntimeError("没有可剪辑的章节")
    db.log(pid, f"素材剪辑：{len(todo)} 章；上传图 {len(uploads)} 张优先，"
                f"不足的联网找图，再不足用本地生图补齐")
    for n, ch in enumerate(todo, 1):
        if _cancelled(pid):
            raise RuntimeError("已取消")
        paths = ch.get("image_paths") or []
        if force or not paths or not all((_pdir(pid) / p).is_file() for p in paths):
            ch["image_paths"] = _source_chapter(cfg, pid, ch, ratio, uploads, seen)
            ch["images"] = len(ch["image_paths"])
            _update_chapter(pid, ch["id"] - 1, image_paths=ch["image_paths"],
                            images=ch["images"])
        _clip_chapter(pid, ch, ratio, force)
        chapters[ch["id"] - 1] = ch
        _update_promo(pid, chapters=chapters)
        _set(pid, "promo_render", 5 + int(70 * n / len(todo)))



# ---------------------------------------------------------------- 出片：逐章渲染

def _render_one(cfg: dict, pid: str, ch: dict, first_frame: Path | None,
                steps: int, force: bool) -> None:
    out = _pdir(pid) / "clips" / f"c{ch['id']}.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists() and ch.get("status") == "done" and not force:
        return
    out.unlink(missing_ok=True)
    # 本地 chapters 是拼片阶段的事实来源：状态必须同时写回字典与 meta
    ch["status"], ch["error"] = "rendering", ""
    _update_chapter(pid, ch["id"] - 1, status="rendering", error="")
    started = time.time()
    dry = bool(cfg["media"].get("dry_run"))
    provider = str(cfg["media"].get("video_provider")
                   or cfg["media"].get("provider") or "auto").lower()
    ratio = str(cfg["media"].get("ratio") or "16:9")
    prompt = ch["prompt"]
    style_lora = str(_meta(db.get_project(pid) or {}).get("style_lora") or "none")

    def _call() -> Path:
        if dry or provider not in ("local", "auto"):
            # dry-run 与云端后端只认整秒时长：按骨架四舍五入，实际时长以 ffmpeg 量出来的为准
            return media.generate_video(cfg, prompt, out, first_frame=first_frame,
                                        duration=int(round(ch["frames"] / FPS)),
                                        ratio=ratio, steps=steps, style_lora=style_lora)
        # 本地 tela 走浮点时长：226/24 = 9.4167s → 服务端取整回 226 帧，正好落在 17k+5 网格
        return media._local_video(cfg, prompt, out, first_frame, None,
                                  ch["frames"] / FPS, ratio, steps=steps, multi_ref=False,
                                  style_lora=style_lora)

    last_err = None
    for attempt in range(2):
        try:
            _call()
            if out.exists() and out.stat().st_size > 0:
                break
            raise RuntimeError("生视频没有产出文件")
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if attempt == 0:
                db.log(pid, f"第{ch['id']}章渲染失败，10 秒后重试：{str(exc)[:200]}", "warn")
                time.sleep(10)
    else:
        ch["status"], ch["error"] = "failed", str(last_err)[:300]
        _update_chapter(pid, ch["id"] - 1, status="failed", error=ch["error"])
        raise RuntimeError(f"第{ch['id']}章渲染失败：{last_err}")

    seconds = _duration(out) or round(ch["frames"] / FPS, 3)
    rel = f"clips/c{ch['id']}.mp4"
    ch.update(status="done", video=rel, seconds=round(seconds, 3), error="")
    _update_chapter(pid, ch["id"] - 1, status="done", video=rel,
                    seconds=round(seconds, 3), error="")
    row = db.one("SELECT id FROM shots WHERE project_id=? AND idx=?", (pid, ch["id"] - 1))
    if row:
        db.update_shot(row["id"], video_path=rel, status="video_done", error="",
                       params=json.dumps({"frames": ch["frames"], "seconds": round(seconds, 3),
                                          "subtitle": ch["subtitle"], "vo": ch["vo"]},
                                         ensure_ascii=False))
    db.log(pid, f"第{ch['id']}章 {ch['chapter']} 出片：{seconds:.2f}s"
                f"（{time.time() - started:.0f}s）")
    pipeline._audit(pid, "promo_chapter_done", chapter=ch["id"], seconds=round(seconds, 3),
                    elapsed=round(time.time() - started, 1), steps=steps)


def render(cfg: dict, pid: str, chapters: list[dict],
           only: int | None = None, force: bool = False) -> None:
    meta = _meta(db.get_project(pid))
    steps, _ = pipeline._video_policy(meta)
    ratio = str(cfg["media"].get("ratio") or "16:9")
    cfg = json.loads(json.dumps(cfg))
    cfg["media"]["ratio"] = ratio
    _set(pid, "promo_render", 6)
    cover = _cover_src(pid)
    first = _prep_first_frame(cover, _pdir(pid) / "clips" / "ff_01.jpg") if cover and only in (None, 0) else None
    todo = [ch for ch in chapters if only is None or ch["id"] - 1 == only]
    if not todo:
        raise RuntimeError("没有可渲染的章节")
    if not cfg["media"].get("dry_run"):
        db.log(pid, f"宣传片：{len(todo)} 章逐条渲染（{steps} 步，{ratio}）")
    for n, ch in enumerate(todo, 1):
        if _cancelled(pid):
            raise RuntimeError("已取消")
        _render_one(cfg, pid, ch, first if ch["id"] == 1 else None, steps, force)
        _set(pid, "promo_render", 6 + int(78 * n / len(todo)))
        chapters[ch["id"] - 1] = ch
        _update_promo(pid, chapters=chapters)


# ---------------------------------------------------------------- 拼片与字幕版面

def _normalize(src: Path, dst: Path, vf: str) -> None:
    common = ["-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
              "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
              "-ac", "2", "-movflags", "+faststart", "-shortest"]
    if _has_audio(src):
        cmd = [_ffmpeg(), "-y", "-v", "error", "-i", str(src)] + common + [str(dst)]
    else:
        cmd = [_ffmpeg(), "-y", "-v", "error", "-i", str(src),
               "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"] + common + [str(dst)]
    proc = _run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not dst.exists():
        raise RuntimeError("片段归一化失败：" + (proc.stderr or "")[-300:])


def splice(pid: str, chapters: list[dict], ratio: str) -> tuple[Path, list[float]]:
    """按章节顺序硬切拼接，返回 (base.mp4, 每章实际时长)。"""
    base = _pdir(pid)
    w, h = _target_size(ratio)
    vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
          f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={FPS}")
    tmp = base / "clips" / "_norm"
    tmp.mkdir(parents=True, exist_ok=True)
    files, lengths = [], []
    for ch in chapters:
        src = base / ch["video"]
        if not src.is_file():
            raise RuntimeError(f"第{ch['id']}章片段缺失：{src.name}")
        dst = tmp / f"n{ch['id']}.mp4"
        _normalize(src, dst, vf)
        files.append(dst)
        lengths.append(_duration(dst) or ch["seconds"])
    list_file = base / "clips" / "concat.txt"
    list_file.write_text("\n".join(f"file '{f.resolve().as_posix()}'" for f in files),
                         encoding="utf-8")
    out = base / "base.mp4"
    proc = _run([_ffmpeg(), "-y", "-v", "error", "-f", "concat", "-safe", "0",
                           "-i", str(list_file), "-c", "copy", "-movflags", "+faststart",
                           str(out)], capture_output=True, text=True)
    if proc.returncode != 0 or not out.exists():
        raise RuntimeError("拼接失败：" + (proc.stderr or "")[-400:])
    return out, lengths


def _drawtext(txt_file: Path, font: Path, **opts) -> str:
    args = [f"fontfile='{font}'", f"textfile='{txt_file}'"]
    args += [f"{k}={v}" for k, v in opts.items()]
    return "drawtext=" + ":".join(args)


def overlay(pid: str, base_mp4: Path, chapters: list[dict], lengths: list[float]) -> Path:
    """烧入章节号与中文字幕：每章一个 drawtext，按实际时长用 enable 控制区间。"""
    base = _pdir(pid)
    txt_dir = base / "clips" / "txt"
    txt_dir.mkdir(parents=True, exist_ok=True)
    w, h = _target_size(str(db.get_project(pid).get("ratio") or "16:9"))
    filters, t0 = [], 0.0
    for ch, length in zip(chapters, lengths):
        start, end = t0, t0 + length
        t0 = end
        chap_txt = txt_dir / f"c{ch['id']}_t.txt"
        chap_txt.write_text(f"0{ch['id']}  {ch['chapter']}", encoding="utf-8")
        sub_txt = txt_dir / f"c{ch['id']}_s.txt"
        sub_txt.write_text(ch["subtitle"] or ch["chapter"], encoding="utf-8")
        filters.append(_drawtext(
            chap_txt, FONT, fontcolor="white@0.66", fontsize=int(h * 0.026),
            x=int(w * 0.055), y=int(h * 0.062),
            enable=f"'between(t,{start + 0.6:.3f},{end - 0.2:.3f})'"))
        filters.append(_drawtext(
            sub_txt, FONT, fontcolor="white@0.94", fontsize=int(h * 0.040),
            box="1", boxcolor="black@0.38", boxborderw=int(h * 0.014),
            x="(w-text_w)/2", y=f"h-text_h-{int(h * 0.085)}",
            enable=f"'between(t,{start + LEAD:.3f},{end - 0.25:.3f})'"))
    # 顶部一条极细的进度线：让 60 秒有前进感，不抢画面
    filters.append(f"drawbox=x=0:y=0:w=iw:h=2:color=white@0.18:t=fill")
    out = base / "base_sub.mp4"
    cmd = [_ffmpeg(), "-y", "-v", "error", "-i", str(base_mp4),
           "-vf", ",".join(filters), "-c:v", "libx264", "-preset", "medium",
           "-crf", "16", "-pix_fmt", "yuv420p", "-c:a", "copy",
           "-movflags", "+faststart", str(out)]
    proc = _run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not out.exists():
        raise RuntimeError("字幕版面烧入失败：" + (proc.stderr or "")[-400:])
    return out


# ---------------------------------------------------------------- 旁白：VoxCPM2 + 闪避混音

def _tts(pid: str, chapters: list[dict], lengths: list[float]) -> list[tuple[float, Path]]:
    """逐章生成旁白；模型或环境缺失时返回空，成片仍保留原生环境声。"""
    base = _pdir(pid)
    vo_dir = base / "vo"
    vo_dir.mkdir(parents=True, exist_ok=True)
    if not TTS_PY.exists() or not TTS_SCRIPT.exists():
        db.log(pid, "旁白跳过：未找到 tts-venv 或 promo_tts.py", "warn")
        return []
    if not any(ch.get("vo") for ch in chapters):
        db.log(pid, "旁白跳过：六章都没有旁白文本", "warn")
        return []
    film = base / "film.json"
    data = json.loads(film.read_text(encoding="utf-8"))
    for ch, length in zip(data.get("chapters") or [], lengths):
        ch["seconds"] = round(length, 3)
    film.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    _set(pid, "promo_voice", 93)
    db.log(pid, "旁白合成：VoxCPM2 逐章生成…")
    proc = _run([str(TTS_PY), str(TTS_SCRIPT), "--film", str(film),
                           "--out", str(vo_dir), "--takes", "2", "--skip-existing"],
                          capture_output=True, text=True, timeout=7200)
    if proc.returncode != 0:
        db.log(pid, "旁白生成失败，成片保留环境声：" + (proc.stderr or proc.stdout)[-300:], "warn")
        return []
    lines, t0 = [], 0.0
    for ch, length in zip(chapters, lengths):
        if (ch.get("vo") or "").strip():
            wav = vo_dir / f"vo_{ch['id']}.wav"
            if wav.exists():
                lines.append((t0 + LEAD, wav))
        t0 += length
    return lines


def _mix(pid: str, video: Path, lines: list[tuple[float, Path]], total: float) -> Path:
    """三段式混音：逐句响度对齐 → 人声一开口环境声退 10dB → 整体到 -14 LUFS。"""
    base = _pdir(pid)
    work = base / "vo"
    voice = work / "voice.wav"
    ff = _ffmpeg()
    vin, vf = [], []
    for i, (when, wav) in enumerate(lines, 1):
        src = work / f"_{i}_48k.wav"
        _run([ff, "-y", "-v", "error", "-i", str(wav),
                        "-ar", "48000", "-ac", "2", str(src)], check=True)
        gain = -19.0 - _lufs(src)
        vin += ["-i", str(src)]
        ms = int(when * 1000)
        vf.append(f"[{i - 1}:a]adelay={ms}|{ms},volume={gain:.2f}dB[v{i}]")
    chain = ("".join(f"[v{i}]" for i in range(1, len(lines) + 1))
             + f"amix=inputs={len(lines)}:duration=longest:normalize=0,"
               f"apad=whole_dur={total + 0.1:.2f}[v]")
    _run([ff, "-y", "-v", "error", *vin, "-filter_complex",
                    ";".join(vf) + ";" + chain, "-map", "[v]",
                    "-ar", "48000", "-ac", "2", str(voice)], check=True)

    mixwav = work / "mix.wav"
    _run([ff, "-y", "-v", "error", "-i", str(video), "-i", str(voice),
                    "-filter_complex",
                    "[0:a]aresample=48000[bed];"
                    "[bed][1:a]sidechaincompress=threshold=0.03:ratio=5:attack=20:"
                    "release=450:makeup=1.0[duck];"
                    "[duck][1:a]amix=inputs=2:duration=first:normalize=0[a]",
                    "-map", "[a]", "-ar", "48000", "-ac", "2", str(mixwav)], check=True)

    gain = -14.0 - _lufs(mixwav)
    out = base / "final.mp4"
    _run([ff, "-y", "-v", "error", "-i", str(video), "-i", str(mixwav),
                    "-filter_complex",
                    f"[1:a]volume={gain:.2f}dB,alimiter=limit=0.891:level=disabled[a]",
                    "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-ar", "48000",
                    "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
                    "-t", f"{total:.3f}", str(out)], check=True)
    db.log(pid, f"旁白混音：{len(lines)} 句，整体 {_lufs(out):.1f} LUFS")
    return out


# ---------------------------------------------------------------- 编排入口

def _post(pid: str, chapters: list[dict], ratio: str) -> Path:
    """拼片 → 字幕 → 旁白，任何一步失败都保留上一阶段产物。"""
    _set(pid, "promo_splice", 88)
    base_mp4, lengths = splice(pid, chapters, ratio)
    total = sum(lengths)
    _update_promo(pid, timeline=[round(x, 3) for x in lengths])
    _set(pid, "promo_overlay", 91)
    subbed = overlay(pid, base_mp4, chapters, lengths)
    _set(pid, "promo_voice", 93)
    lines = _tts(pid, chapters, lengths)
    if lines:
        final = _mix(pid, subbed, lines, total)
    else:
        final = _pdir(pid) / "final.mp4"
        _run([_ffmpeg(), "-y", "-v", "error", "-i", str(subbed),
                        "-c", "copy", "-movflags", "+faststart", str(final)], check=True)
    _update_promo(pid, final=final.name, total_seconds=round(total, 3), stage="done")
    pipeline._audit(pid, "promo_done", file=final.name, seconds=round(total, 3),
                    size_mb=round(final.stat().st_size / 1024 / 1024, 1),
                    voice=bool(lines))
    db.log(pid, f"宣传片成片完成：{final.name}（{total:.2f}s）", "ok")
    return final


def run(pid: str) -> None:
    """完整出片：写词 → 六章渲染 → 拼片 → 字幕 → 旁白。"""
    try:
        project = db.get_project(pid)
        if not project:
            return
        cfg = pipeline.project_cfg(pid, project)
        ratio = str(project.get("ratio") or cfg["media"].get("ratio") or "16:9")
        cfg["media"]["ratio"] = ratio
        chapters = plan(cfg, pid, project)
        render(cfg, pid, chapters)
        _post(pid, chapters, ratio)
        db.update_project(pid, status="done", stage="done", progress=100, merged=1)
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        db.update_project(pid, status="cancelled" if "已取消" in msg else "failed",
                          error=msg[:1000])
        db.log(pid, f"宣传片终止：{msg[:500]}", "error")
        pipeline._audit(pid, "promo_failed", error=msg[:500])
        _update_promo(pid, stage="failed", error=msg[:300])


def run_montage(pid: str) -> None:
    """素材剪辑：写词 → 找图/补图 → 逐章运镜剪片 → 拼片 → 字幕 → 旁白。"""
    try:
        project = db.get_project(pid)
        if not project:
            return
        cfg = pipeline.project_cfg(pid, project)
        ratio = str(project.get("ratio") or cfg["media"].get("ratio") or "16:9")
        cfg["media"]["ratio"] = ratio
        _update_promo(pid, mode="montage")
        chapters = plan_montage(cfg, pid, project)
        render_montage(cfg, pid, chapters, ratio)
        _post(pid, chapters, ratio)
        db.update_project(pid, status="done", stage="done", progress=100, merged=1)
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        db.update_project(pid, status="cancelled" if "已取消" in msg else "failed",
                          error=msg[:1000])
        db.log(pid, f"素材剪辑终止：{msg[:500]}", "error")
        pipeline._audit(pid, "promo_montage_failed", error=msg[:500])
        _update_promo(pid, stage="failed", error=msg[:300])


def _rebuild_montage(pid: str, project: dict, stage: str) -> None:
    cfg = pipeline.project_cfg(pid, project)
    ratio = str(project.get("ratio") or "16:9")
    cfg["media"]["ratio"] = ratio
    chapters = _promo_of(project).get("chapters") or []
    if stage == "plan" or not chapters:
        chapters = plan_montage(cfg, pid, project)
        if stage == "plan":
            return
    if stage == "audio":
        base_mp4 = _pdir(pid) / "base.mp4"
        if not base_mp4.is_file():
            raise RuntimeError("缺少 base.mp4，请先重新拼片")
        lengths = _promo_of(db.get_project(pid)).get("timeline") or []
        if len(lengths) != len(chapters):
            _, lengths = splice(pid, chapters, ratio)
        db.update_project(pid, status="running", stage="promo_voice", progress=93)
        _set(pid, "promo_overlay", 91)
        subbed = overlay(pid, base_mp4, chapters, lengths)
        lines = _tts(pid, chapters, lengths)
        total = sum(lengths)
        if lines:
            _mix(pid, subbed, lines, total)
        else:
            _run([_ffmpeg(), "-y", "-v", "error", "-i", str(subbed),
                            "-c", "copy", "-movflags", "+faststart",
                            str(_pdir(pid) / "final.mp4")], check=True)
        _update_promo(pid, final="final.mp4", stage="done")
        return
    render_montage(cfg, pid, chapters, ratio, force=stage == "render")
    _post(pid, chapters, ratio)


def _rebuild_montage_chapter(pid: str, project: dict, index: int,
                             edits: dict | None) -> None:
    chapters = _promo_of(project).get("chapters") or []
    if not 0 <= index < len(chapters):
        raise RuntimeError("章节不存在")
    ch = chapters[index]
    if edits:
        moved = False
        for key in ("query", "shot", "move", "subtitle", "vo"):
            if edits.get(key) is not None:
                ch[key] = str(edits[key]).strip()[:600]
                moved = moved or key in ("query", "shot", "move")
        ch["prompt"] = ch.get("shot") or ch.get("query") or ""
        if moved:
            ch["image_paths"] = []      # 关键词/运镜变了就重新找图
        ch["status"] = "pending"
        _update_chapter(pid, index, query=ch["query"], shot=ch["shot"],
                        move=ch["move"], prompt=ch["prompt"], subtitle=ch["subtitle"],
                        vo=ch["vo"], status="pending", image_paths=ch["image_paths"])
        row = db.one("SELECT id FROM shots WHERE project_id=? AND idx=?", (pid, index))
        if row:
            db.update_shot(row["id"], video_prompt=ch["prompt"], dialogue=ch["vo"],
                           params=json.dumps({"frames": ch["frames"],
                                              "subtitle": ch["subtitle"],
                                              "vo": ch["vo"], "move": ch["move"]},
                                             ensure_ascii=False))
        base = _pdir(pid)
        data = json.loads((base / "film.json").read_text(encoding="utf-8"))
        for item in data.get("chapters") or []:
            if int(item.get("id") or 0) == ch["id"]:
                item.update(query=ch["query"], shot=ch["shot"], move=ch["move"],
                            subtitle=ch["subtitle"], vo=ch["vo"], prompt=ch["prompt"])
        (base / "film.json").write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                        encoding="utf-8")
    cfg = pipeline.project_cfg(pid, project)
    ratio = str(project.get("ratio") or "16:9")
    cfg["media"]["ratio"] = ratio
    db.update_project(pid, status="running", stage="promo_render", progress=5, error="")
    render_montage(cfg, pid, chapters, ratio, only=index, force=True)
    _post(pid, chapters, ratio)
    db.update_project(pid, status="done", stage="done", progress=100, merged=1)


def rebuild(pid: str, stage: str = "merge") -> None:
    """局部重跑：plan=只重写提示词；merge=重拼片+字幕+旁白；audio=只重做字幕与旁白。"""
    try:
        project = db.get_project(pid)
        if not project:
            return
        if _promo_of(project).get("mode") == "montage":
            _rebuild_montage(pid, project, stage)
            if stage == "plan":
                db.update_project(pid, status="done", stage="plan", progress=100)
            else:
                db.update_project(pid, status="done", stage="done", progress=100, merged=1)
            return
        cfg = pipeline.project_cfg(pid, project)
        ratio = str(project.get("ratio") or "16:9")
        cfg["media"]["ratio"] = ratio
        chapters = _promo_of(project).get("chapters") or []
        if stage == "plan" or not chapters:
            chapters = plan(cfg, pid, project)
            if stage == "plan":
                db.update_project(pid, status="done", stage="plan", progress=100)
                return
        if stage == "render":
            render(cfg, pid, chapters, force=True)
        if stage == "audio":
            base_mp4 = _pdir(pid) / "base.mp4"
            if not base_mp4.is_file():
                raise RuntimeError("缺少 base.mp4，请先重新拼片")
            lengths = _promo_of(db.get_project(pid)).get("timeline") or []
            if len(lengths) != len(chapters):
                _, lengths = splice(pid, chapters, ratio)
            db.update_project(pid, status="running", stage="promo_voice", progress=93)
            _set(pid, "promo_overlay", 91)
            subbed = overlay(pid, base_mp4, chapters, lengths)
            lines = _tts(pid, chapters, lengths)
            total = sum(lengths)
            if lines:
                _mix(pid, subbed, lines, total)
            else:
                _run([_ffmpeg(), "-y", "-v", "error", "-i", str(subbed),
                                "-c", "copy", "-movflags", "+faststart",
                                str(_pdir(pid) / "final.mp4")], check=True)
            _update_promo(pid, final="final.mp4", stage="done")
        else:
            render(cfg, pid, chapters)
            _post(pid, chapters, ratio)
        db.update_project(pid, status="done", stage="done", progress=100, merged=1)
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        db.update_project(pid, status="failed", error=msg[:1000])
        db.log(pid, f"宣传片重跑失败：{msg[:500]}", "error")


def rebuild_chapter(pid: str, index: int, edits: dict | None = None) -> None:
    """只重出一章：改完提示词/字幕/旁白后跑一章，再重拼整片（实验管线的局部重渲）。"""
    try:
        project = db.get_project(pid)
        if not project:
            return
        if _promo_of(project).get("mode") == "montage":
            _rebuild_montage_chapter(pid, project, index, edits)
            return
        chapters = _promo_of(project).get("chapters") or []
        if not 0 <= index < len(chapters):
            raise RuntimeError("章节不存在")
        ch = chapters[index]
        if edits:
            if edits.get("prompt"):
                ch["prompt"] = _clean_prompt(str(edits["prompt"]))
            for key in ("negative", "subtitle", "vo"):
                if edits.get(key) is not None:
                    ch[key] = str(edits[key]).strip()[:400]
            ch["status"] = "pending"
            _update_chapter(pid, index, **{k: ch[k] for k in
                                           ("prompt", "negative", "subtitle", "vo", "status")})
            row = db.one("SELECT id FROM shots WHERE project_id=? AND idx=?", (pid, index))
            if row:
                db.update_shot(row["id"], video_prompt=ch["prompt"], dialogue=ch["vo"],
                               params=json.dumps({"frames": ch["frames"],
                                                  "subtitle": ch["subtitle"],
                                                  "vo": ch["vo"],
                                                  "negative": ch["negative"]},
                                                 ensure_ascii=False))
            base = _pdir(pid)
            data = json.loads((base / "film.json").read_text(encoding="utf-8"))
            for item in data.get("chapters") or []:
                if int(item.get("id") or 0) == ch["id"]:
                    item.update(prompt=ch["prompt"], negative=ch["negative"],
                                subtitle=ch["subtitle"], vo=ch["vo"])
            (base / "film.json").write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                            encoding="utf-8")
        cfg = pipeline.project_cfg(pid, project)
        ratio = str(project.get("ratio") or "16:9")
        cfg["media"]["ratio"] = ratio
        db.update_project(pid, status="running", stage="promo_render", progress=5, error="")
        render(cfg, pid, chapters, only=index, force=True)
        _post(pid, chapters, ratio)
        db.update_project(pid, status="done", stage="done", progress=100, merged=1)
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        db.update_project(pid, status="failed", error=msg[:1000])
        db.log(pid, f"第{index + 1}章重出失败：{msg[:500]}", "error")


def summary(pid: str) -> dict | None:
    """给详情页/宣传片页用：章节状态、成片地址与已知限制。"""
    row = db.get_project(pid)
    if not row:
        return None
    promo = _promo_of(row)
    if not promo.get("enabled"):
        return None
    base = f"/media/{pid}"
    mode = promo.get("mode") or "gen"
    chapters = []
    for ch in promo.get("chapters") or []:
        item = dict(ch)
        item["video_url"] = f"{base}/{ch['video']}" if ch.get("video") else None
        item["image_urls"] = [f"{base}/{p}" for p in ch.get("image_paths") or []]
        chapters.append(item)
    final = _pdir(pid) / "final.mp4"
    limit = ("本地视频模型在人物手部、人群密集与抽象数据流镜头仍有穿模与表意不清；"
             "换更强视频模型或继续收紧提示词后，同一骨架可直接复跑。") \
        if mode != "montage" else \
        ("素材剪辑没有人物动作，靠静帧运镜、字幕与旁白推进；联网图来自公开图库，"
         "可能带水印或与主题有偏差，可上传自己的图替换后重剪。")
    return {
        "enabled": True,
        "mode": mode,
        "image_count": promo.get("image_count") or 0,
        "tagline": promo.get("tagline") or "",
        "chapters": chapters,
        "timeline": promo.get("timeline") or [],
        "total_seconds": promo.get("total_seconds") or TOTAL_SECONDS,
        "stage": promo.get("stage") or "",
        "final_url": f"{base}/final.mp4" if final.is_file() else None,
        "limit": limit,
    }

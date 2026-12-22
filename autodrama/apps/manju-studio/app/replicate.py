"""爆款复刻：参考片 → 切镜/台词/逐镜理解 → 可编辑复刻剧本。

设计原则：
- 先用 ffmpeg 做切镜与抽帧，不依赖额外视觉库；
- 台词优先用 faster-whisper，未安装时自动降级为无台词；
- 画面理解走本地 Qwen3-VL（OpenAI 兼容），失败时用台词兜底；
- 最终剧本交给 Qwen4 汇总成可直接进现有五阶段流水线的 script.json。
"""
from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

import httpx

from . import config, db, llm, media, pipeline

REP_DIR = config.DATA_DIR / "replications"
REP_DIR.mkdir(parents=True, exist_ok=True)

VLM_BASE = "http://127.0.0.1:8001/v1"
VLM_MODEL = "Qwen3-VL-8B-Instruct"
MAX_SHOTS = 40


def _ffmpeg() -> str:
    return media._ffmpeg()


def _probe_duration(path: Path) -> float:
    proc = subprocess.run([_ffmpeg(), "-hide_banner", "-i", str(path)],
                          capture_output=True, text=True)
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr or "")
    if not m:
        return 0.0
    h, mi, s = m.groups()
    return int(h) * 3600 + int(mi) * 60 + float(s)


def _detect_shots(path: Path, duration: float) -> list[dict]:
    """用 ffmpeg 场景分数切镜；失败时整段当作一个镜头。"""
    cmd = [_ffmpeg(), "-hide_banner", "-i", str(path),
           "-filter:v", "select=gt(scene\\,0.30),showinfo", "-an", "-f", "null", "-"]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    cuts: list[float] = []
    for line in (proc.stderr or "").splitlines():
        m = re.search(r"pts_time:([0-9.]+)", line)
        if m:
            t = float(m.group(1))
            if 0.3 < t < max(0.3, duration - 0.3):
                cuts.append(t)
    cuts = sorted(set(round(t, 2) for t in cuts))
    if len(cuts) > MAX_SHOTS - 1:
        # 切得太碎时按等间隔合并，避免一次分析几十个镜头
        step = max(1, len(cuts) // (MAX_SHOTS - 1))
        cuts = cuts[::step][:MAX_SHOTS - 1]
    bounds = [0.0] + cuts + [duration]
    shots = []
    for i in range(len(bounds) - 1):
        start, end = bounds[i], bounds[i + 1]
        if end - start < 0.4:
            continue
        shots.append({"idx": len(shots) + 1, "start": round(start, 2), "end": round(end, 2)})
    return shots or [{"idx": 1, "start": 0.0, "end": duration}]


def _extract_frames(path: Path, shots: list[dict], out_dir: Path) -> None:
    for shot in shots:
        span = max(0.1, shot["end"] - shot["start"])
        for j, ratio in enumerate((0.2, 0.5, 0.8)):
            t = shot["start"] + span * ratio
            out = out_dir / f"s{shot['idx']}_{j}.jpg"
            subprocess.run([_ffmpeg(), "-y", "-ss", f"{t:.2f}", "-i", str(path),
                            "-frames:v", "1", "-vf", "scale=720:-2", "-q:v", "3", str(out)],
                           capture_output=True, text=True)


def _extract_audio(path: Path, out: Path) -> bool:
    proc = subprocess.run([_ffmpeg(), "-y", "-i", str(path), "-vn", "-ac", "1",
                           "-ar", "16000", "-c:a", "pcm_s16le", str(out)],
                          capture_output=True, text=True)
    return out.is_file() and out.stat().st_size > 1024


def _transcribe(audio: Path) -> list[dict]:
    try:
        from faster_whisper import WhisperModel
    except Exception:
        return []
    try:
        model = WhisperModel("small", device="cpu", compute_type="int8", local_files_only=True)
        segments, _ = model.transcribe(str(audio), language="zh", vad_filter=True, beam_size=1)
        return [{"start": float(s.start), "end": float(s.end), "text": (s.text or "").strip()}
                for s in segments if (s.text or "").strip()]
    except Exception:
        return []


def _dialogue_for(shot: dict, transcript: list[dict]) -> str:
    texts = []
    for seg in transcript:
        if seg["end"] > shot["start"] and seg["start"] < shot["end"]:
            texts.append(seg["text"])
    return "".join(texts)[:300]


def _vlm_analyze(frames: list[Path], dialogue: str) -> dict:
    content: list[dict] = [{
        "type": "text",
        "text": (
            "这是同一条竖屏短剧镜头的 3 个关键帧。请只输出一个 JSON 对象，不要解释。\n"
            "字段：shot_size（景别：大特写/特写/近景/中景/全景/远景）、"
            "camera_move（static/push_in/pull_out/pan_left/pan_right/tilt_up/tilt_down/zoom_in/zoom_out/track/orbit/handheld 之一）、"
            "camera_desc（中文运镜描述）、scene（场景地点与时间）、"
            "characters（数组，每个元素 {\"desc\":\"外貌+服装+动作\"}）、"
            "props（字符串数组）、action（人物动作）、emotion（情绪）、"
            "visible_text（画面内字幕/文字，没有则空字符串）。\n"
            f"已知台词：{dialogue or '无台词'}"
        )
    }]
    for f in frames:
        content.append({"type": "image_url",
                        "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(f.read_bytes()).decode()}})
    payload = {"model": VLM_MODEL, "messages": [{"role": "user", "content": content}],
               "temperature": 0.2, "max_tokens": 900,
               "chat_template_kwargs": {"enable_thinking": False}}
    with httpx.Client(timeout=300) as client:
        r = client.post(VLM_BASE.rstrip("/") + "/chat/completions", json=payload)
        r.raise_for_status()
        text = r.json()["choices"][0]["message"]["content"]
    return _json_of(text) or {}


def _json_of(text: str) -> dict:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?", "", text).strip()
    text = re.sub(r"```$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _fallback_shot(shot: dict, dialogue: str) -> dict:
    return {"shot_size": "中景", "camera_move": "static", "camera_desc": "固定机位",
            "scene": "", "characters": [], "props": [], "action": dialogue or "人物在画面中行动",
            "emotion": "", "visible_text": ""}


def _aggregate(story_seed: dict, shots: list[dict], cfg: dict) -> dict:
    """Qwen4 把逐镜结果汇总成可生成的复刻剧本；失败时本地拼一份。"""
    l = cfg["llm"]
    url = str(l.get("base_url") or "").rstrip("/") + "/chat/completions"
    brief = {
        "title_hint": story_seed["title"],
        "shots": [
            {k: s.get(k) for k in ("idx", "start", "end", "shot_size", "camera_move",
                                   "camera_desc", "scene", "characters", "props",
                                   "action", "emotion", "dialogue", "visible_text")}
            for s in shots
        ],
    }
    prompt = (
        "你是短剧复刻编剧。下面是一条参考片的逐镜拆解。请学习它的结构、节奏和情绪曲线，"
        "但必须换一套原创人物、台词与具体情节，不能照抄原片。只输出一个 JSON 对象。\n"
        "结构：{title, logline, characters:[{name,role,appearance,personality,prompt}], "
        "props:[{name,prompt}], scenes:[{name,prompt}], template:{hook,conflict,reversal,payoff,rhythm}, "
        "episodes:[{index,title,summary,shots:[{description,camera,dialogue,image_prompt,video_prompt}]}]}。\n"
        f"参考片只有 1 集，必须输出 1 集，镜头数必须等于 {len(shots)}。\n"
        "每个 image_prompt 用中文写清角色、场景、构图、光影；每个 video_prompt 120~180 字，"
        "写清台词、动作、运镜、光影，不切镜，不引入新角色。\n"
        "参考片拆解：\n" + json.dumps(brief, ensure_ascii=False)[:24000]
    )
    payload = {"model": l.get("model") or "Qwen4-35B-A3B",
               "messages": [{"role": "user", "content": prompt}],
               "temperature": 0.7, "max_tokens": 5000,
               "response_format": {"type": "json_object"},
               "chat_template_kwargs": {"enable_thinking": False}}
    try:
        with httpx.Client(timeout=600) as client:
            r = client.post(url, json=payload)
            r.raise_for_status()
            data = _json_of(r.json()["choices"][0]["message"]["content"])
        if data.get("episodes"):
            return data
    except Exception:
        pass
    return _local_story(story_seed, shots)


def _local_story(seed: dict, shots: list[dict]) -> dict:
    chars, scenes, props = [], [], []
    for s in shots:
        for c in s.get("characters") or []:
            desc = (c or {}).get("desc") if isinstance(c, dict) else str(c)
            if desc and desc not in chars:
                chars.append(desc)
        if s.get("scene") and s["scene"] not in scenes:
            scenes.append(s["scene"])
        for p in s.get("props") or []:
            if p and p not in props:
                props.append(p)
    characters = [{"name": f"角色{i+1}", "role": "protagonist" if i == 0 else "support",
                   "appearance": d, "personality": "",
                   "prompt": f"电影感动漫风格，{d}，全身像，纯色背景，无文字"}
                  for i, d in enumerate(chars[:4])] or [
        {"name": "主角", "role": "protagonist", "appearance": "原创短剧主角，外形鲜明",
         "personality": "坚定", "prompt": "电影感动漫风格，原创短剧主角，全身像，纯色背景，无文字"}]
    scene_rows = [{"name": f"场景{i+1}", "prompt": f"电影感动漫风格，{d}，空镜，无人物，无文字"}
                  for i, d in enumerate(scenes[:4])] or [
        {"name": "主场景", "prompt": "电影感动漫风格，短剧主场景，空镜，无人物，无文字"}]
    prop_rows = [{"name": f"道具{i+1}", "prompt": f"电影感动漫风格，{d}，单件物品，纯色背景，无文字"}
                 for i, d in enumerate(props[:4])]
    out_shots = []
    for s in shots:
        desc = s.get("action") or s.get("scene") or "人物在画面中行动"
        dialogue = s.get("dialogue") or ""
        out_shots.append({
            "description": desc,
            "camera": f"{s.get('shot_size','中景')}，{s.get('camera_desc','固定机位')}",
            "dialogue": dialogue,
            "image_prompt": f"电影感动漫风格，{desc}，{s.get('scene','')}，角色与参考图一致，中景，电影级光影，无文字",
            "video_prompt": (f"{desc}。{('人物说：'+dialogue+'。') if dialogue else ''}"
                             f"{s.get('camera_desc','镜头稳定')}，动作与表情自然，光影连续，画面不漂移，单镜头不切换。")[:180].ljust(100, "，"),
        })
    return {"title": seed["title"], "logline": seed.get("logline", ""),
            "characters": characters, "props": prop_rows, "scenes": scene_rows,
            "template": {"hook": out_shots[0]["description"] if out_shots else "",
                         "conflict": "", "reversal": "", "payoff": "", "rhythm": "快切"},
            "episodes": [{"index": 1, "title": "第1集", "summary": seed.get("logline", ""),
                          "shots": out_shots}]}


def _set(rid: str, **fields) -> None:
    fields["updated_at"] = time.time()
    keys = ", ".join(f"{k}=?" for k in fields)
    db.x(f"UPDATE replications SET {keys} WHERE id=?", tuple(fields.values()) + (rid,))


def analyze(rid: str) -> None:
    row = db.one("SELECT * FROM replications WHERE id=?", (rid,))
    if not row:
        return
    path = Path(row["path"])
    work = REP_DIR / rid
    frames_dir = work / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    try:
        _set(rid, status="running", stage="probe", progress=5)
        duration = _probe_duration(path)
        if duration <= 0:
            raise RuntimeError("无法读取视频时长")
        shots = _detect_shots(path, duration)
        _set(rid, stage="frames", progress=15, shot_count=len(shots))
        _extract_frames(path, shots, frames_dir)
        audio = work / "audio.wav"
        transcript = _transcribe(audio) if _extract_audio(path, audio) else []
        _set(rid, stage="understanding", progress=25)

        analyzed = []
        for i, shot in enumerate(shots):
            dialogue = _dialogue_for(shot, transcript)
            frames = [frames_dir / f"s{shot['idx']}_{j}.jpg" for j in range(3)]
            frames = [f for f in frames if f.is_file()]
            try:
                data = _vlm_analyze(frames, dialogue) if frames else {}
            except Exception:
                data = {}
            item = {**shot, **(_fallback_shot(shot, dialogue) if not data else data)}
            item["dialogue"] = dialogue
            item["thumb"] = f"/api/replicate/jobs/{rid}/frames/s{shot['idx']}_0.jpg"
            analyzed.append(item)
            _set(rid, progress=25 + int(45 * (i + 1) / max(1, len(shots))))

        _set(rid, stage="script", progress=75)
        seed = {"title": path.stem[:40] or "复刻短剧",
                "logline": "按参考片结构复刻的原创短剧"}
        story = _aggregate(seed, analyzed, config.load())
        template = story.pop("template", {})
        _set(rid, stage="done", progress=100, status="done",
             analysis_json=json.dumps({"shots": analyzed, "transcript": transcript}, ensure_ascii=False),
             story_json=json.dumps(story, ensure_ascii=False),
             template_json=json.dumps(template, ensure_ascii=False))
        (work / "analysis.json").write_text(
            json.dumps({"shots": analyzed, "transcript": transcript, "story": story,
                        "template": template}, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        _set(rid, status="failed", error=str(exc)[:600], stage="failed")


def create_job(filename: str, content: bytes) -> str:
    rid = "r_" + str(int(time.time())) + "_" + uuid.uuid4().hex[:6]
    work = REP_DIR / rid
    work.mkdir(parents=True, exist_ok=True)
    suffix = Path(filename or "source.mp4").suffix.lower()
    if suffix not in {".mp4", ".mov", ".mkv", ".webm", ".avi"}:
        suffix = ".mp4"
    path = work / ("source" + suffix)
    path.write_bytes(content)
    db.x("""INSERT INTO replications(id,filename,path,status,stage,progress,error,duration,
            shot_count,analysis_json,story_json,template_json,project_id,created_at,updated_at)
            VALUES(?,?,?,?,?,0,'',0,0,'','','','',?,?)""",
         (rid, filename, str(path), "queued", "queued", time.time(), time.time()))
    return rid


def start(rid: str) -> None:
    threading.Thread(target=analyze, args=(rid,), daemon=True).start()


def create_project(rid: str, title: str, episodes: int, shots_per_episode: int,
                   mode: str, video_tier: str, ratio: str, duration: int,
                   style: str) -> str:
    row = db.one("SELECT * FROM replications WHERE id=?", (rid,))
    if not row:
        raise ValueError("复刻任务不存在")
    if row.get("status") != "done" or not row.get("story_json"):
        raise ValueError("解析尚未完成")
    story = json.loads(row["story_json"])
    if title.strip():
        story["title"] = title.strip()
    if episodes and episodes != len(story.get("episodes") or []):
        story["episodes"] = (story.get("episodes") or [])[:episodes]
        while len(story["episodes"]) < episodes:
            story["episodes"].append(json.loads(json.dumps(story["episodes"][-1])))
        for i, ep in enumerate(story["episodes"], 1):
            ep["index"] = i
    if shots_per_episode:
        for ep in story["episodes"]:
            ep["shots"] = (ep.get("shots") or [])[:shots_per_episode]
    pid = db.new_project({
        "title": story.get("title") or "复刻短剧",
        "idea": story.get("logline") or "爆款复刻",
        "style": style or "cinematic anime, high contrast",
        "language": "中文", "episodes": episodes or len(story["episodes"]),
        "shots_per_episode": shots_per_episode or max(1, len(story["episodes"][0]["shots"])),
        "ratio": ratio, "duration": duration, "dry_run": False,
        "id_suffix": uuid.uuid4().hex[:6],
        "meta": {"style_preset": style, "spec": "768p", "mode": mode,
                 "video_tier": video_tier, "drama_type": "premium" if mode == "step" else "batch",
                 "title_locked": bool(title.strip()), "source": "replicate",
                 "replicate_id": rid, "script": json.dumps(story, ensure_ascii=False)},
    })
    _set(rid, project_id=pid)
    db.log(pid, f"由爆款复刻任务 {rid} 创建，剧本与分镜来自参考片解析")
    threading.Thread(target=pipeline.run, args=(pid,), daemon=True).start()
    return pid

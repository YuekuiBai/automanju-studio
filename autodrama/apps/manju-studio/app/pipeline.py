"""编排流水线：创意 → 剧本/设定 → 素材图 → 分镜图 → 视频片段 → 合并成片。"""
from __future__ import annotations

import copy
import json
import re
import subprocess
import threading
import time
from pathlib import Path

from PIL import Image

from . import config, db, llm, media

CONTENT_REFUSAL = ("版权", "侵权", "审核", "违规", "710082022", "无法返回该内容")

WEIGHTS = [("develop", 8), ("assets", 30), ("keyframes", 27), ("videos", 30), ("merge", 5)]

# ffmpeg 一律带超时：卡死的转码会永久占住线程和 GPU 队列
FFMPEG_TIMEOUT = 1800


def ref_filename(name: str, used: set[str]) -> str:
    """参考图短文件名：只用角色/道具/场景名，类型前缀留给界面标签。"""
    base = re.sub(r'[\\/:*?"<>|\s]+', "_", str(name or "ref").strip()).strip("_. ")
    base = re.sub(r"_{2,}", "_", base)[:40] or "ref"
    candidate = f"{base}.png"
    n = 2
    while candidate.lower() in used:
        candidate = f"{base}_{n}.png"
        n += 1
    used.add(candidate.lower())
    return candidate


def shot_filename(episode: int, idx: int, used: set[str]) -> str:
    """分镜关键帧短文件名：EP集-镜，一眼能对上。"""
    candidate = f"EP{episode}-{idx + 1}.png"
    n = 2
    while candidate.lower() in used:
        candidate = f"EP{episode}-{idx + 1}_{n}.png"
        n += 1
    used.add(candidate.lower())
    return candidate


def ref_path(pid: str, aid: str) -> Path:
    """重生成时按同一套规则找回该素材的短文件名。"""
    used: set[str] = set()
    result = None
    for row in db.q("SELECT id,name FROM assets WHERE project_id=? ORDER BY kind,ord", (pid,)):
        fname = ref_filename(row["name"], used)
        if row["id"] == aid:
            result = fname
            break
    return _pdir(pid) / "assets" / (result or f"{aid}.png")


def keyframe_path(pid: str, sid: str) -> Path:
    """重生成分镜图时按同一套规则找回短文件名。"""
    used: set[str] = set()
    result = None
    for row in db.q("SELECT id,episode,idx FROM shots WHERE project_id=? ORDER BY episode,idx", (pid,)):
        fname = shot_filename(int(row["episode"]), int(row["idx"]), used)
        if row["id"] == sid:
            result = fname
            break
    return _pdir(pid) / "shots" / (result or f"{sid}_key.png")


def _pdir(pid: str) -> Path:
    return config.PROJECTS_DIR / pid


def _audit(pid: str, event: str, **fields) -> None:
    """关键节点写入 run_record.jsonl：出片后可复盘每一步用的模型、参数与耗时。"""
    try:
        record = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "event": event, **fields}
        path = _pdir(pid) / "run_record.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def project_cfg(pid: str, project: dict | None = None) -> dict:
    """项目级配置副本：不再让一个项目的比例/时长/模式污染全局 config.json。"""
    project = project if project is not None else (db.get_project(pid) or {})
    cfg = copy.deepcopy(config.load())
    media_cfg = cfg.setdefault("media", {})
    media_cfg["ratio"] = project.get("ratio") or media_cfg.get("ratio") or "9:16"
    media_cfg["duration"] = int(project.get("duration") or media_cfg.get("duration") or 15)
    media_cfg["dry_run"] = bool(project.get("dry_run"))
    return cfg


def _safe_path(pid: str, rel: str | Path | None) -> Path | None:
    """refs_json 里的相对路径只允许落在本项目目录内。"""
    if not rel:
        return None
    base = _pdir(pid).resolve()
    path = (base / str(rel)).resolve()
    try:
        path.relative_to(base)
    except ValueError:
        return None
    return path if path.is_file() else None


def _split_sheet(pid: str, path: Path, cols: int, rows: int) -> list[Path]:
    """设定图按格切开：人物/道具 2×2，场景 3×3。裁切失败不阻断出片。"""
    try:
        im = Image.open(path).convert("RGB")
    except Exception:  # noqa: BLE001
        return []
    w, h = im.size
    out_dir = _pdir(pid) / "assets" / "parts"
    out_dir.mkdir(parents=True, exist_ok=True)
    parts: list[Path] = []
    for r in range(rows):
        for c in range(cols):
            box = (round(c * w / cols), round(r * h / rows),
                   round((c + 1) * w / cols), round((r + 1) * h / rows))
            out = out_dir / f"{path.stem}_q{r * cols + c + 1}.png"
            im.crop(box).save(out, "PNG")
            parts.append(out)
    return parts


def _sheet_parts(pid: str, path: Path) -> list[Path]:
    """读取已切好的格子，按 q1..q9 数字顺序返回。"""
    parts_dir = _pdir(pid) / "assets" / "parts"
    if not parts_dir.is_dir():
        return []
    found = []
    for p in parts_dir.glob(f"{path.stem}_q*.png"):
        try:
            found.append((int(p.stem.rsplit("_q", 1)[1]), p))
        except ValueError:
            continue
    return [p for _, p in sorted(found)]


def _asset_ref_paths(pid: str, row: dict) -> list[Path]:
    """送 ref 只用裁好的单格：人物=正面全身+正脸，道具=正面+细节，场景=大全景。"""
    path = _safe_path(pid, str(row.get("path") or ""))
    if path is None:
        return []
    kind = str(row.get("kind") or "")
    parts = _sheet_parts(pid, path)
    if kind == "character" and len(parts) >= 4:
        return [parts[0], parts[3]]
    if kind == "prop" and len(parts) >= 4:
        return [parts[0], parts[3]]
    if kind == "scene" and len(parts) >= 9:
        return [parts[0]]
    return [path]


def asset_refs(pid: str, limit: int = 10) -> list[Path]:
    """按角色 → 场景 → 道具顺序取项目素材参考图。"""
    rows = db.q(
        "SELECT kind,path FROM assets WHERE project_id=? AND path<>'' "
        "ORDER BY CASE kind WHEN 'character' THEN 0 WHEN 'scene' THEN 1 "
        "WHEN 'prop' THEN 2 ELSE 3 END, ord", (pid,))
    out: list[Path] = []
    for row in rows:
        for path in _asset_ref_paths(pid, row):
            out.append(path)
            if len(out) >= limit:
                return out
    return out


def matched_refs(pid: str, shot: dict, limit: int = 10) -> list[Path]:
    """只挑提示词里点名出现的角色/场景/道具，避免每镜塞进全部素材。"""
    text = " ".join(str(shot.get(k) or "") for k in
                    ("description", "image_prompt", "video_prompt"))
    rows = db.q(
        "SELECT name,kind,path FROM assets WHERE project_id=? AND path<>'' "
        "ORDER BY CASE kind WHEN 'character' THEN 0 WHEN 'scene' THEN 1 "
        "WHEN 'prop' THEN 2 ELSE 3 END, ord", (pid,))
    out: list[Path] = []
    for row in rows:
        name = str(row.get("name") or "")
        if not name or name not in text:
            continue
        for path in _asset_ref_paths(pid, row):
            out.append(path)
            if len(out) >= limit:
                return out
    return out or asset_refs(pid, limit)


def stored_refs(pid: str, row: dict | None, limit: int = 10) -> list[Path]:
    """读取已保存的 refs_json（素材与分镜共用），只返回仍存在的文件。"""
    out: list[Path] = []
    if not row:
        return out
    try:
        refs = json.loads(row.get("refs_json") or "[]")
    except Exception:  # noqa: BLE001
        refs = []
    if not isinstance(refs, list):
        return out
    for item in refs:
        rel = item.get("path") if isinstance(item, dict) else item
        path = _safe_path(pid, rel)
        if path is None:
            continue
        out.append(path)
        if len(out) >= limit:
            break
    return out


def shot_refs(pid: str, shot: dict, limit: int = 10) -> list[Path]:
    """分镜优先用存好的 refs_json；旧项目没有时按项目素材顺序回退。"""
    return stored_refs(pid, shot, limit) or asset_refs(pid, limit)


def refs_entries(pid: str, paths: list[Path]) -> list[dict]:
    """给 refs_json 用的 [{id,name,path}]，供详情页跳到素材卡片。"""
    base = _pdir(pid).resolve()
    rows = db.q("SELECT id,name,path FROM assets WHERE project_id=? AND path<>''", (pid,))
    lookup = {}
    for row in rows:
        path = _safe_path(pid, row["path"])
        if path:
            lookup[path.resolve()] = row
    out = []
    for path in paths:
        row = lookup.get(path.resolve())
        rel = path.relative_to(base).as_posix()
        out.append({"id": row["id"] if row else "", "name": row["name"] if row else path.stem,
                    "path": rel})
    return out


VIDEO_MIN_CHARS = 100
VIDEO_FILLER = ("画面保持写实古装电影质感，光影层次清晰，人物动作连贯自然，"
                "镜头运动平稳，无跳切、无新角色、无文字水印")


def build_video_prompt(shot: dict, ref_names: list[str]) -> str:
    """合成 15 秒视频提示词：描述 + 台词 + 运镜 + 全部参考图角色，强制不少于 100 字。"""
    base = (shot.get("video_prompt") or shot.get("description") or "").strip()
    parts = [base] if base else []
    dialogue = (shot.get("dialogue") or "").strip()
    if dialogue and dialogue not in base:
        parts.append(f"人物对白：“{dialogue}”")
    camera = (shot.get("camera") or "").strip()
    if camera and camera.lower() not in base.lower():
        parts.append(f"运镜：{camera}")
    if ref_names and not all(name in base for name in ref_names):
        parts.append("参考图中的" + "、".join(ref_names) + "，保持人物形象、服装与场景一致")
    text = "，".join(p for p in parts if p)
    if len(text) < VIDEO_MIN_CHARS:
        text += "，" + VIDEO_FILLER
    if len(text) < VIDEO_MIN_CHARS:
        text += "，动作与表情细节完整呈现，画面稳定不漂移"
    if "single continuous shot" not in text.lower():
        text += ", single continuous shot, no cuts"
    return text



def _video_policy(meta: dict) -> tuple[int, bool]:
    """视频档位：批量/标准=8 步（默认），精品=20 步，4 步仅实验。
    4 步多参考画质模糊、漂移严重，不再作为默认；多参考仅实验档启用。"""
    tier = str(meta.get("video_tier") or "").strip().lower()
    if tier in ("experimental", "4step", "4"):
        return 4, True          # 实验档：4 步 + 多参考（不推荐，UI 会标注）
    if tier == "premium":
        return 20, False
    return 8, False             # standard / batch / 未设置 一律 8 步


def _set(pid: str, stage: str, progress: int) -> None:
    db.update_project(pid, stage=stage, progress=max(0, min(99, progress)), status="running")


def _cancelled(pid: str) -> bool:
    row = db.get_project(pid)
    return bool(row and row.get("status") == "cancelled")


def _meta(project: dict) -> dict:
    try:
        return json.loads(project.get("meta") or "{}")
    except Exception:  # noqa: BLE001
        return {}


def cover_prompt(story: dict, project: dict) -> str:
    """封面提示词：按海报思路写——一个强主体、留标题区、不让模型画字。"""
    chars = [c for c in (story.get("characters") or []) if isinstance(c, dict)]
    scenes = [s for s in (story.get("scenes") or []) if isinstance(s, dict)]
    lead = (chars[0].get("appearance") or chars[0].get("name") or "protagonist") if chars else "protagonist"
    place = (scenes[0].get("name") or "") if scenes else ""
    style = (project.get("style") or "cinematic anime, neon noir").split(",")[0].strip()
    where = f"，背景是{place}的虚化环境" if place else ""
    return (
        f"电影级竖版剧集封面主视觉，{style}质感。"
        f"画面主体：{lead}，半身偏下构图，人物占画面 55%-65%，视线看向镜头，表情有戏；"
        f"顶部 25% 为干净压暗的渐变留白区，专门给标题排版，该区域不放任何细节；"
        f"{where}；单侧 45° 主光 + 背后轮廓光把人物从背景里分离，暗部保留细节；"
        f"整体只用一个冷青配品红的调色，缩到手机列表大小也能一眼看到人脸；"
        f"画面内不要任何文字、字幕、水印、logo、边框、拼图分格"
    )


def set_cover_state(pid: str, state: str, error: str = "") -> None:
    """记录封面生成状态，前端据此显示「生成中 / 失败原因」，而不是静默无反应。"""
    project = db.get_project(pid)
    if not project:
        return
    meta = _meta(project)
    meta["cover_state"] = state
    meta["cover_error"] = error
    meta["cover_state_at"] = time.time()
    db.update_project(pid, meta=json.dumps(meta, ensure_ascii=False))


def make_cover(pid: str, force: bool = False) -> Path | None:
    """生成项目封面（无文字海报底图）。已有封面时默认跳过；失败只记日志，不影响出片。"""

    def _skip(reason: str) -> None:
        db.log(pid, f"封面生成跳过：{reason}", "warn")
        set_cover_state(pid, "failed", reason)

    project = db.get_project(pid)
    if not project:
        return None
    meta = _meta(project)
    if meta.get("cover_path") and not force:
        return None
    story = (project.get("manifest_data") or {}).get("story") or {}
    if not isinstance(story, dict) or not story:
        _skip("缺少剧本")
        return None
    cfg = project_cfg(pid, project)
    if cfg["media"].get("dry_run"):
        _skip("dry-run 模式不生成封面")
        return None
    # 参考图：主角立绘 + 主场景，保证封面和正片是同一个人、同一个地方
    refs: list[Path] = []
    rows = db.q("SELECT kind, name, path FROM assets WHERE project_id=? AND path<>'' "
                "ORDER BY CASE kind WHEN 'character' THEN 0 WHEN 'scene' THEN 1 ELSE 2 END, ord", (pid,))
    for row in rows:
        path = _pdir(pid) / row["path"]
        if path.exists():
            refs.append(path)
        if len(refs) >= 2:
            break
    out = _pdir(pid) / "cover.png"
    try:
        media.generate_image(cfg, cover_prompt(story, project), out, refs=refs,
                            ratio="9:16", label="封面")
    except Exception as exc:  # noqa: BLE001
        reason = str(exc)[:300]
        db.log(pid, f"封面生成失败（不影响出片）：{reason}", "warn")
        set_cover_state(pid, "failed", reason)
        return None
    meta = _meta(db.get_project(pid) or project)
    meta["cover_path"] = out.name
    meta["cover"] = ""
    meta["cover_state"] = "done"
    meta["cover_error"] = ""
    db.update_project(pid, meta=json.dumps(meta, ensure_ascii=False))
    db.log(pid, "封面已生成：cover.png", "ok")
    return out


def _wait_if_paused(pid: str) -> None:
    """每个素材/视频生成点都检查：项目被用户暂停就原地等，直到恢复或取消。"""
    while True:
        row = db.get_project(pid) or {}
        state = row.get("status")
        if state == "paused":
            time.sleep(2)
            continue
        if state in ("cancelled", "failed"):
            raise RuntimeError("已取消")
        return


def _gate(pid: str, meta: dict, stage: str, label: str) -> None:
    """精品剧：每个阶段批量出片前都停下来等用户确认；批量剧直接放行。"""
    _wait_if_paused(pid)
    if meta.get("mode") != "step":
        return
    db.update_project(pid, status="paused", stage=stage + "_gate")
    db.log(pid, f"{label}已就绪，等待确认后再批量生成", "warn")
    started = time.time()
    while time.time() - started < 3600:
        row = db.get_project(pid) or {}
        state = row.get("status")
        if state == "running":
            db.log(pid, f"已确认，继续{label}", "info")
            return
        if state in ("cancelled", "failed"):
            raise RuntimeError("已取消")
        time.sleep(2)
    raise RuntimeError("等待确认超时（60 分钟）")


def _retry(fn, attempts: int, label: str, pid: str, backoff: int = 8):
    last = None
    for i in range(1, attempts + 1):
        if _cancelled(pid):
            raise RuntimeError("已取消")
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            last = exc
            db.log(pid, f"{label} 第 {i}/{attempts} 次失败：{msg[:300]}", "warn")
            if any(k in msg for k in CONTENT_REFUSAL):
                raise
            if i < attempts:
                time.sleep(backoff * i)
    raise RuntimeError(f"{label} 重试 {attempts} 次仍失败：{last}")


def run(pid: str) -> None:
    try:
        project = db.get_project(pid)
        if not project:
            return
        cfg = project_cfg(pid, project)
        meta = _meta(project)
        _audit(pid, "pipeline_start", title=project.get("title"),
               episodes=int(project["episodes"]), shots_per_episode=int(project["shots_per_episode"]),
               ratio=project.get("ratio"), duration=int(project["duration"]),
               mode=meta.get("mode"), video_tier=meta.get("video_tier"),
               llm=cfg["llm"].get("model"), provider=cfg["media"].get("provider"),
               image_engine=cfg["media"].get("local_image_engine"),
               image_steps=int(cfg["media"].get("image_steps") or 6),
               video_engine=cfg["media"].get("local_video_engine"))
        _set(pid, "develop", 2)
        t0 = time.time()
        story = _develop(cfg, pid, project)
        _audit(pid, "develop_done", title=story.get("title"),
               shots=sum(len(ep.get("shots") or []) for ep in story["episodes"]),
               characters=[c.get("name") for c in story.get("characters") or []],
               scenes=[s.get("name") for s in story.get("scenes") or []],
               seconds=round(time.time() - t0, 1))
        if meta.get("mode") == "step":
            _gate(pid, meta, "develop", "剧本与分镜")

        _gate(pid, meta, "assets", "角色/道具/场景设定")
        t0 = time.time()
        assets = _assets(cfg, pid, story)
        _audit(pid, "assets_done", count=len(assets), seconds=round(time.time() - t0, 1))
        # 素材齐了就顺手出封面：封面是海报底图，文字留给前端叠，避免模型把字画坏
        # 放后台线程，封面慢或失败都不拖住分镜/出片
        if not _meta(db.get_project(pid) or {}).get("cover_path"):
            threading.Thread(target=make_cover, args=(pid,), daemon=True).start()

        _gate(pid, meta, "keyframes", "分镜图")
        t0 = time.time()
        shots = _keyframes(cfg, pid, story, assets)
        _audit(pid, "keyframes_done", count=len(shots), seconds=round(time.time() - t0, 1))

        _gate(pid, meta, "videos", "视频片段")
        t0 = time.time()
        _videos(cfg, pid, shots)
        _audit(pid, "videos_done", count=len(shots), seconds=round(time.time() - t0, 1))

        if meta.get("mode") == "batch":
            # 批量剧：全部视频直接拼接
            t0 = time.time()
            final = _merge(pid)
            db.update_project(pid, status="done", stage="done", progress=100, merged=1,
                              manifest=json.dumps(_manifest(pid, story, assets, final), ensure_ascii=False))
            db.log(pid, f"完成并自动合成：{final.name}", "ok")
            _audit(pid, "merge_done", file=final.name,
                   size_mb=round(final.stat().st_size / 1024 / 1024, 1),
                   seconds=round(time.time() - t0, 1))
        else:
            # 精品剧：合成必须由用户点确认
            db.update_project(pid, status="awaiting_merge", stage="merge", progress=96, merged=0,
                              manifest=json.dumps({"story": story}, ensure_ascii=False))
            db.log(pid, "全部视频已生成，等待用户确认后合成成片", "warn")
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        status = "cancelled" if "已取消" in msg else "failed"
        db.update_project(pid, status=status, error=msg[:1000])
        db.log(pid, f"流水线终止：{msg[:500]}", "error")
        _audit(pid, "pipeline_failed", error=msg[:500])


def continue_run(pid: str) -> None:
    """继续制作：复用已有剧本/素材/分镜，只补做缺失部分，最后等用户确认合成。"""
    try:
        project = db.get_project(pid)
        if not project:
            return
        cfg = project_cfg(pid, project)
        story = (project.get("manifest_data") or {}).get("story")
        if not story:
            raise RuntimeError("没有可复用的剧本，无法继续")
        db.log(pid, "继续制作：复用已有剧本与素材，跳过已完成项")
        assets = _assets(cfg, pid, story)
        shots = _keyframes(cfg, pid, story, assets)
        _videos(cfg, pid, shots)
        db.update_project(pid, status="awaiting_merge", stage="merge", progress=96, merged=0,
                          manifest=json.dumps({"story": story}, ensure_ascii=False))
        db.log(pid, "继续制作完成，等待用户确认合成", "warn")
    except Exception as exc:  # noqa: BLE001
        db.update_project(pid, status="failed", error=str(exc)[:1000])
        db.log(pid, f"继续制作失败：{exc}", "error")


def _develop(cfg: dict, pid: str, project: dict) -> dict:
    meta = _meta(project)
    if (meta.get("script") or "").strip():
        db.log(pid, "使用手写剧本直入（跳过文本模型）")
        story = llm.load_story(meta["script"], int(project["episodes"]),
                               int(project["shots_per_episode"]))
    else:
        db.log(pid, "调用文本模型生成剧本与分镜…")
        story = llm.generate_story(
            cfg, project["idea"], project["style"], project["language"],
            int(project["episodes"]), int(project["shots_per_episode"]),
            duration=int(project["duration"]),
        )
    try:
        # 剧本原样落盘：提示词评审、复跑或换引擎时都以这份为准
        (_pdir(pid) / "script.json").write_text(
            json.dumps(story, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    if story.get("title") and not meta.get("title_locked"):
        db.update_project(pid, title=str(story["title"])[:80])
    tag = pid.rsplit("_", 1)[-1]
    for i, c in enumerate(story["characters"]):
        db.insert_asset(pid, f"{tag}_c{i}", "character", c["name"], c.get("prompt") or c["name"], i)
    for i, p in enumerate(story["props"]):
        db.insert_asset(pid, f"{tag}_p{i}", "prop", p["name"], p.get("prompt") or p["name"], i)
    for i, s in enumerate(story["scenes"]):
        db.insert_asset(pid, f"{tag}_sc{i}", "scene", s["name"], s.get("prompt") or s["name"], i)
    duration = int(project["duration"])
    for ep in story["episodes"]:
        for j, shot in enumerate(ep["shots"]):
            db.insert_shot(pid, f"{tag}_s{ep['index']}_{j}", ep["index"], j, duration,
                           shot.get("description", ""), shot.get("camera", ""),
                           shot.get("dialogue", ""), shot.get("image_prompt", ""),
                           shot.get("video_prompt", ""))
    db.update_project(pid, manifest=json.dumps({"story": story}, ensure_ascii=False))
    _set(pid, "assets", 8)
    return story


def _assets(cfg: dict, pid: str, story: dict) -> dict:
    rows = db.q("SELECT * FROM assets WHERE project_id=? ORDER BY kind, ord", (pid,))
    total = max(1, len(rows))
    img_provider = str(cfg["media"].get("image_provider")
                       or cfg["media"].get("provider") or "auto").lower()
    if img_provider in ("local", "auto"):
        engine = cfg["media"].get("local_image_engine") or "tela"
        steps = int(cfg["media"].get("image_steps") or 6)
        db.log(pid, f"启动本地生图：{engine}（{steps} 步，{total} 张素材逐张串行）")
    else:
        db.log(pid, f"启动云端生图：{cfg['media'].get('image_model')}（{total} 张）")
    mapping: dict[str, str] = {}
    used_names: set[str] = set()
    for i, row in enumerate(rows):
        _wait_if_paused(pid)
        if _cancelled(pid):
            raise RuntimeError("已取消")
        out = _pdir(pid) / "assets" / ref_filename(row["name"], used_names)
        if row.get("status") == "done" and out.exists():
            mapping[row["name"]] = str(out)
            db.log(pid, f"跳过已完成素材：{row['name']}")
            _set(pid, "assets", 8 + int(22 * (i + 1) / total))
            continue
        prompt = row["prompt"]
        if row["kind"] != "character":
            prompt = f"{prompt}, consistent art style, cinematic lighting"
        try:
            _retry(lambda: media.generate_image(cfg, prompt, out, ratio=cfg["media"]["ratio"],
                                                label=f"{row['kind']} {row['name']}"),
                   int(cfg["media"]["max_retries"]), f"素材图 {row['name']}", pid)
            db.update_asset(row["id"], path=out.relative_to(_pdir(pid)).as_posix(), status="done",
                            model=cfg["media"].get("image_model", ""),
                            params=json.dumps({"ratio": cfg["media"].get("ratio")}))
            mapping[row["name"]] = str(out)
            # 设定图切格：人物/道具 2×2，场景 3×3；refs 只用切好的单格
            cols, rows_n = (3, 3) if row["kind"] == "scene" else (2, 2)
            parts = _split_sheet(pid, out, cols, rows_n)
            if parts:
                db.log(pid, f"设定图已切格：{row['name']}（{len(parts)} 格）")
            db.log(pid, f"素材图完成：{row['kind']} / {row['name']}")
        except Exception as exc:  # noqa: BLE001
            db.update_asset(row["id"], status="failed", error=str(exc)[:500])
            db.log(pid, f"素材图失败：{row['name']}：{exc}", "error")
            raise
        _set(pid, "assets", 8 + int(22 * (i + 1) / total))
    _set(pid, "keyframes", 38)
    return mapping


def _keyframes(cfg: dict, pid: str, story: dict, assets: dict) -> list[dict]:
    shots = db.q("SELECT * FROM shots WHERE project_id=? ORDER BY episode, idx", (pid,))
    total = max(1, len(shots))
    db.log(pid, f"分镜图阶段：{total} 镜 × 2 张（首帧+尾帧），本地生成逐张排队")
    if int(cfg["media"].get("keyframe_workers") or 3) > 1:
        # 并发是给云端多账号用的；本地 tela 由网关串行闸门自动排队，不会并行加载
        db.log(pid, "本地引擎已串行化：并发线程只排队，不会同时加载图片模型")
    used_names: set[str] = set()
    todo = []
    for i, shot in enumerate(shots):
        out = _pdir(pid) / "shots" / shot_filename(int(shot["episode"]), int(shot["idx"]), used_names)
        # 已有 refs_json 的分镜沿用同一份参考图，保证图片与视频阶段一致。
        refs = stored_refs(pid, shot, limit=10) or matched_refs(pid, shot, limit=10)
        used = refs_entries(pid, refs)
        db.update_shot(shot["id"], refs_json=json.dumps(used, ensure_ascii=False),
                       params=json.dumps({"ratio": cfg["media"].get("ratio"), "refs": len(used)}))
        if shot.get("image_path") and (_pdir(pid) / shot["image_path"]).exists():
            db.log(pid, f"跳过已有分镜图：EP{shot['episode']}-{shot['idx'] + 1}")
            continue
        todo.append((i, shot, out, refs))

    # 并行生成分镜图：并发数由 keyframe_workers 控制（默认 3）。
    from concurrent.futures import ThreadPoolExecutor, as_completed
    workers = max(1, int(cfg["media"].get("keyframe_workers") or 3))
    done_count = 0
    fail_msg = ""
    def _gen(item):
        i, shot, out, refs = item
        _wait_if_paused(pid)
        if _cancelled(pid):
            raise RuntimeError("已取消")
        prompt = shot["image_prompt"] + ", consistent characters with reference, cinematic keyframe"
        db.update_shot(shot["id"], model=cfg["media"].get("image_model", ""))
        _retry(lambda: media.generate_image(cfg, prompt, out, refs=refs,
                                            ratio=cfg["media"]["ratio"],
                                            label=f"shot {shot['id']}"),
               int(cfg["media"]["max_retries"]), f"分镜图 {shot['id']}", pid)
        db.update_shot(shot["id"], image_path=out.relative_to(_pdir(pid)).as_posix(), status="image_done")
        db.log(pid, f"分镜图完成：EP{shot['episode']}-{shot['idx'] + 1}")
        # 尾帧图：同一镜头结尾状态，用于首尾帧视频，保证连贯性
        try:
            last_out = out.with_name(out.stem + "L" + out.suffix)
            if not (last_out.exists() and shot.get("last_image_path")):
                last_prompt = (shot["image_prompt"] or shot["description"]) + \
                    "，同一镜头结尾时刻，动作完成后的最终画面，构图稳定，人物与服装一致" + \
                    ", end frame of the same continuous shot, consistent character"
                _retry(lambda: media.generate_image(cfg, last_prompt, last_out, refs=refs,
                                                    ratio=cfg["media"]["ratio"],
                                                    label=f"last {shot['id']}"),
                       int(cfg["media"]["max_retries"]), f"尾帧图 {shot['id']}", pid)
                db.update_shot(shot["id"], last_image_path=last_out.relative_to(_pdir(pid)).as_posix())
                db.log(pid, f"尾帧图完成：EP{shot['episode']}-{shot['idx'] + 1}")
        except Exception as exc:  # noqa: BLE001
            db.log(pid, f"尾帧图失败（改用尾帧缺失模式）：{shot['id']}：{exc}", "warn")

    if todo:
        with ThreadPoolExecutor(max_workers=workers) as pool_ex:
            futs = {pool_ex.submit(_gen, it): it for it in todo}
            for fut in as_completed(futs):
                i, shot, out, refs = futs[fut]
                try:
                    fut.result()
                except Exception as exc:  # noqa: BLE001
                    db.update_shot(shot["id"], status="failed", error=str(exc)[:500])
                    db.log(pid, f"分镜图失败：{shot['id']}：{exc}", "error")
                    fail_msg = str(exc)[:300]
                done_count += 1
                _set(pid, "keyframes", 38 + int(25 * done_count / max(1, len(todo))))
        if fail_msg:
            raise RuntimeError(fail_msg)
    _set(pid, "videos", 65)
    # 重新查询，拿到刚写入的 image_path，供视频阶段当首帧
    return db.q("SELECT * FROM shots WHERE project_id=? ORDER BY episode, idx", (pid,))


def _videos(cfg: dict, pid: str, shots: list[dict]) -> None:
    total = max(1, len(shots))
    meta = _meta(db.get_project(pid) or {})
    steps, multi_ref = _video_policy(meta)
    if cfg["media"].get("tela_http"):
        # 直连 Tela 时默认不挂 LoRA，至少按 20 步满血运行（8 步只作带 LoRA 的测试档）
        steps = max(steps, int(cfg["media"].get("tela_video_steps") or 20))
    style_lora = str(meta.get("style_lora") or "none")
    vid_provider = str(cfg["media"].get("video_provider")
                       or cfg["media"].get("provider") or "auto").lower()
    if vid_provider in ("local", "auto"):
        engine = cfg["media"].get("local_video_engine") or "tela"
        extra = f"，风格 LoRA {style_lora}" if style_lora != "none" else ""
        db.log(pid, f"启动本地视频：{engine}（{steps} 步{extra}，{total} 镜逐条串行）")
    else:
        db.log(pid, f"启动云端视频：{cfg['media'].get('video_model')}（{total} 镜）")
    for i, shot in enumerate(shots):
        _wait_if_paused(pid)
        if _cancelled(pid):
            raise RuntimeError("已取消")
        frame = _pdir(pid) / shot["image_path"] if shot.get("image_path") else None
        out = _pdir(pid) / "shots" / f"{shot['id']}.mp4"
        if shot.get("status") == "video_done" and out.exists():
            db.log(pid, f"跳过已完成视频：EP{shot['episode']}-{shot['idx'] + 1}")
            _set(pid, "videos", 65 + int(27 * (i + 1) / total))
            continue

        refs = shot_refs(pid, shot, limit=10)
        ref_names = [e["name"] for e in refs_entries(pid, refs) if e.get("name")]
        prompt = build_video_prompt(shot, ref_names)

        def _call():
            db.update_shot(shot["id"], status="video_running", attempts=int(shot.get("attempts") or 0) + 1)
            last = _pdir(pid) / shot["last_image_path"] if shot.get("last_image_path") else None
            if last is not None and not last.exists():
                last = None
            return media.generate_video(cfg, prompt, out, first_frame=frame, last_frame=last, refs=refs,
                                        duration=int(shot["duration"]), ratio=cfg["media"]["ratio"],
                                        steps=steps, multi_ref=multi_ref, style_lora=style_lora)

        started = time.time()
        try:
            _retry(_call, int(cfg["media"]["max_retries"]), f"视频 {shot['id']}", pid, backoff=20)
            db.update_shot(shot["id"], video_path=out.relative_to(_pdir(pid)).as_posix(),
                           status="video_done", error="",
                           model=cfg["media"].get("video_model", ""),
                           params=json.dumps({"duration": shot["duration"],
                                              "ratio": cfg["media"].get("ratio"),
                                              "refs": len(refs), "steps": steps,
                                              "multi_ref": multi_ref}))
            db.log(pid, f"视频完成：EP{shot['episode']}-{shot['idx'] + 1}"
                        f"（{steps} 步{'多参考' if multi_ref else ''}，{len(ref_names)} 张参考）")
            _audit(pid, "video_done", shot=shot["id"], episode=int(shot["episode"]),
                   index=int(shot["idx"]) + 1, seconds=round(time.time() - started, 1),
                   refs=len(ref_names), steps=steps, multi_ref=multi_ref)

        except Exception as exc:  # noqa: BLE001
            db.update_shot(shot["id"], status="failed", error=str(exc)[:500])
            db.log(pid, f"视频失败：{shot['id']}：{exc}", "error")
            raise
        _set(pid, "videos", 65 + int(27 * (i + 1) / total))
    _set(pid, "merge", 94)


def _has_audio(path: Path) -> bool:
    """用 ffmpeg -i 的 stderr 判断有没有音轨（不依赖 ffprobe）。"""
    out = subprocess.run([media._ffmpeg(), "-hide_banner", "-i", str(path)],
                         capture_output=True, text=True, timeout=60).stderr or ""
    return "Audio:" in out


def _normalize_clip(src: Path, dst: Path, vf: str, has_audio: bool) -> None:
    """把片段统一成同一套编码参数；没有音轨的补静音，保证拼接时音视频流对齐。"""
    ff = media._ffmpeg()
    common = ["-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
              "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
              "-ac", "2", "-movflags", "+faststart", "-shortest"]
    if has_audio:
        cmd = [ff, "-y", "-i", str(src)] + common + [str(dst)]
    else:
        cmd = [ff, "-y", "-i", str(src), "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"] + common + [str(dst)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT)
    if proc.returncode != 0 or not dst.exists():
        raise RuntimeError("片段归一化失败：" + (proc.stderr or "")[-300:])


def _merge_one(pid: str, rows: list[dict], final: Path, ratio: str,
               suffix: str = "", label: str = "全片") -> Path:
    """把给定片段拼成一个成片；suffix 用于分集文件/临时文件隔离。"""
    base = _pdir(pid)
    # 合片尺寸按项目比例算：短边固定 768，长边按比例取偶数
    try:
        rw, rh = (int(x) for x in str(ratio).split(":"))
    except Exception:  # noqa: BLE001
        rw, rh = 9, 16
    if rw >= rh:
        h, w = 768, int(round(768 * rw / rh / 2) * 2)
    else:
        w, h = 768, int(round(768 * rh / rw / 2) * 2)
    vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
          f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=24")

    # 两步走：先把每段转成同参数（补齐音轨），再无损 concat。
    # 直接 concat 带 -vf 重编码会丢掉音频流（早期版本就是这样把声音弄没的）。
    tmp = base / ("_norm" + suffix)
    tmp.mkdir(exist_ok=True)
    norm_files: list[Path] = []
    silent = 0
    for i, r in enumerate(rows):
        src = base / r["video_path"]
        dst = tmp / f"n{i:02d}.mp4"
        has = _has_audio(src)
        silent += 0 if has else 1
        _normalize_clip(src, dst, vf, has)
        norm_files.append(dst)

    list_file = base / ("concat" + suffix + ".txt")
    list_file.write_text(
        "\n".join(f"file '{f.resolve().as_posix()}'" for f in norm_files), encoding="utf-8")
    # 先写临时文件再原子替换：中途失败不会把上一版成片写坏
    part = final.with_name(final.stem + ".part.mp4")
    cmd = [media._ffmpeg(), "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
           "-c", "copy", "-movflags", "+faststart", str(part)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT)
        if proc.returncode != 0 or not part.exists():
            raise RuntimeError(f"{label} ffmpeg 合并失败：" + (proc.stderr or "")[-400:])
        part.replace(final)
    finally:
        part.unlink(missing_ok=True)

    import shutil
    shutil.rmtree(tmp, ignore_errors=True)
    note = f"{label}合并完成：{len(rows)} 个片段，保留原声"
    if silent:
        note += f"（{silent} 段无音轨，已补静音）"
    db.log(pid, note)
    return final


def _merge(pid: str, episode: int | None = None) -> Path:
    """episode=None 拼全片（并顺带生成每集成片）；指定集只拼该集。"""
    rows = db.q("SELECT * FROM shots WHERE project_id=? AND video_path<>'' ORDER BY episode, idx", (pid,))
    if not rows:
        raise RuntimeError("没有可合并的视频片段")
    base = _pdir(pid)
    project = db.get_project(pid) or {}
    ratio = str(project.get("ratio") or "9:16")
    if episode is None:
        # 全篇合成只拼全篇；每集成片由“合成第 N 集”单独确认
        return _merge_one(pid, rows, base / "final.mp4", ratio)
    ep = int(episode)
    ep_rows = [r for r in rows if int(r["episode"]) == ep]
    if not ep_rows:
        raise RuntimeError(f"第{ep}集没有可合并的视频片段")
    return _merge_one(pid, ep_rows, base / f"final_ep{ep}.mp4", ratio,
                      suffix=f"_ep{ep}", label=f"第{ep}集")


def _manifest(pid: str, story: dict, assets: dict, final: Path) -> dict:
    rows = db.q("SELECT * FROM shots WHERE project_id=? ORDER BY episode, idx", (pid,))
    return {
        "story": story,
        "assets": {k: Path(v).name for k, v in assets.items()},
        "shots": [{k: r[k] for k in ("id", "episode", "idx", "image_path", "video_path",
                                      "description", "dialogue", "status")} for r in rows],
        "final": final.name,
    }

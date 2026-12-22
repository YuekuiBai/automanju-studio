#!/usr/bin/env python3
"""漫剧提示词路由（零依赖）：按生成引擎自动选择 4 个提示词模块之一。

用法：
  python3 router.py --engine tela --task video --slots slots.json
  python3 router.py --media config.json --task image
  python3 router.py --engine seedance --list
被其它系统引用：
  from router import resolve, render, detect_engine, validate
"""
from __future__ import annotations
import argparse, json, re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CFG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))


def resolve(engine: str, task: str | None = None) -> dict:
    """引擎名/别名 → 模块元信息；task 用于消歧（video/image）。"""
    key = str(engine or "").strip().lower()
    key = CFG["aliases"].get(key, key)
    if key not in CFG["engines"]:
        raise KeyError(f"未知引擎: {engine}（可用: {', '.join(CFG['engines'])}）")
    mod = dict(CFG["engines"][key])
    mod["name"] = key
    if task and mod["kind"] != task:
        raise ValueError(f"引擎 {key} 属于 {mod['kind']}，不能用于 {task}")
    mod["module_path"] = str(ROOT / mod["module"])
    mod["template_path"] = str(ROOT / mod["template"])
    return mod


def template(engine: str, task: str | None = None) -> str:
    return Path(resolve(engine, task)["template_path"]).read_text(encoding="utf-8")


def render(engine: str, slots: dict, task: str | None = None) -> str:
    tpl = template(engine, task)
    data = {k: str(v) for k, v in (slots or {}).items()}
    data.setdefault("dialogue", "")
    out = tpl.format_map(_Safe(data))
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def validate(engine: str, prompt: str, task: str | None = None) -> dict:
    mod = resolve(engine, task)
    text = (prompt or "").strip()
    problems = []
    if len(text) < mod["min_chars"]:
        problems.append(f"过短：{len(text)} < {mod['min_chars']}")
    if len(text) > mod["max_chars"]:
        problems.append(f"过长：{len(text)} > {mod['max_chars']}")
    for bad in CFG.get("forbidden", {}).get(mod["name"], []):
        if bad.lower() in text.lower():
            problems.append(f"包含禁用词：{bad}")
    if mod["kind"] == "video" and text.count("镜头") > 4:
        problems.append("镜头数量过多（>4）")
    return {"ok": not problems, "engine": mod["name"], "kind": mod["kind"],
            "chars": len(text), "problems": problems}


def detect_engine(media_cfg: dict, task: str) -> str:
    """根据工作流配置自动判定该用哪个模块（避免本地/云端混用）。"""
    media = media_cfg.get("media", media_cfg) if isinstance(media_cfg, dict) else {}
    if task == "image":
        provider = str(media.get("image_provider") or media.get("provider") or "auto").lower()
        return "seedream-image" if provider in ("doubao", "cloud", "seedream") else "h3-image"
    if task == "video":
        provider = str(media.get("video_provider") or media.get("provider") or "auto").lower()
        if provider in ("local", "tela", "h3"):
            return "h3-video"          # 显式本地优先，避免被 video_model 名称误导
        if provider in ("doubao", "cloud", "seedance"):
            return "seedance-video"
        model = str(media.get("video_model") or "").lower()
        return "seedance-video" if "seedance" in model else "h3-video"
    raise ValueError(f"未知任务类型: {task}")


class _Safe(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine")
    ap.add_argument("--task", choices=["video", "image"])
    ap.add_argument("--media", help="config.json 路径，用来自动判定引擎")
    ap.add_argument("--slots", help="槽位 JSON 文件")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--validate", help="校验一段提示词（配合 --engine/--task）")
    a = ap.parse_args()
    if a.list:
        print(json.dumps(CFG["engines"], ensure_ascii=False, indent=2)); return
    engine = a.engine
    if a.media:
        engine = detect_engine(json.loads(Path(a.media).read_text(encoding="utf-8")), a.task or "video")
    if not engine:
        ap.error("必须给 --engine 或 --media")
    if a.validate:
        print(json.dumps(validate(engine, a.validate, a.task), ensure_ascii=False, indent=2)); return
    slots = json.loads(Path(a.slots).read_text(encoding="utf-8")) if a.slots else {}
    print(render(engine, slots, a.task))


if __name__ == "__main__":
    main()

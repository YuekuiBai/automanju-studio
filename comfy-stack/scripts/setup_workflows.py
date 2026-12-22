#!/usr/bin/env python3
"""Copy the official MiniMax H3 ComfyUI templates and switch them to fp8 weights.

GB10 units can produce black video with the int8 ConvRot diffusion weights, so the
bundled templates are rewritten to the pruned fp8 checkpoints.
"""
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMFY = ROOT / "ComfyUI"
OUT_DIRS = [ROOT / "workflows", COMFY / "user" / "default" / "workflows"]

REPLACEMENTS = {
    "minimax_h3_fl2va_pruned_int8_convrot.safetensors": "minimax_h3_fl2va_pruned_fp8_scaled.safetensors",
    "minimax_h3_ref2va_pruned_int8_convrot.safetensors": "minimax_h3_ref2va_pruned_fp8_scaled.safetensors",
    "minimax_h3_fl2va_int8_convrot.safetensors": "minimax_h3_fl2va_pruned_fp8_scaled.safetensors",
    "minimax_h3_ref2va_int8_convrot.safetensors": "minimax_h3_ref2va_pruned_fp8_scaled.safetensors",
    "minimax_h3_video_vae_int8_convrot.safetensors": "minimax_h3_video_vae_fp16.safetensors",
    "qwen3vl_32b_minimax_h3_int8_convrot.safetensors": "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
}

TEMPLATES = [
    "video_minimax_h3_t2v.json",
    "video_minimax_h3_i2v.json",
    "video_minimax_h3_r2v.json",
    "video_minimax_h3_i2v_continuation.json",
    "video_minimax_h3_multiframe_reference.json",
]


def find_templates() -> Path:
    import comfyui_workflow_templates_json as pkg
    base = Path(pkg.__file__).resolve().parent
    for cand in (base / "templates", base):
        if (cand / "video_minimax_h3_t2v.json").exists():
            return cand
    raise SystemExit("未找到 comfyui_workflow_templates_json 里的 H3 模板")


def main():
    src = find_templates()
    for d in OUT_DIRS:
        d.mkdir(parents=True, exist_ok=True)
    for name in TEMPLATES:
        p = src / name
        if not p.exists():
            print(f"[skip] {name} 不存在")
            continue
        text = p.read_text(encoding="utf-8")
        for old, new in REPLACEMENTS.items():
            text = text.replace(old, new)
        try:
            data = json.loads(text)
        except Exception as e:
            print(f"[warn] {name} 不是合法 JSON: {e}")
            continue
        out_name = name.replace(".json", "_fp8.json")
        for d in OUT_DIRS:
            (d / out_name).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"[ok] {out_name}")


if __name__ == "__main__":
    main()

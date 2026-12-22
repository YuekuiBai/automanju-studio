#!/usr/bin/env python3
"""Download MiniMax H3 ComfyUI weights from ModelScope into ComfyUI/models."""
import os
import sys
import time

from modelscope import snapshot_download

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODELS = os.path.join(ROOT, "ComfyUI", "models")

FILES = [
    "diffusion_models/minimax_h3_fl2va_pruned_fp8_scaled.safetensors",
    "diffusion_models/minimax_h3_ref2va_pruned_fp8_scaled.safetensors",
    "text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
    "vae/minimax_h3_video_vae_fp16.safetensors",
    "vae/minimax_h3_audio_vae_fp32.safetensors",
    "loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors",
    "loras/minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors",
]

REPO = "Comfy-Org/MiniMax-H3"


def main():
    os.makedirs(MODELS, exist_ok=True)
    failed = []
    for rel in FILES:
        dst = os.path.join(MODELS, rel)
        if os.path.isfile(dst) and os.path.getsize(dst) > 0:
            print(f"[skip] {rel} ({os.path.getsize(dst)/1e9:.2f} GB)", flush=True)
            continue
        print(f"[get ] {rel}", flush=True)
        t0 = time.time()
        try:
            snapshot_download(
                REPO,
                allow_patterns=[rel],
                local_dir=MODELS,
                revision="master",
            )
            if not os.path.isfile(dst):
                raise RuntimeError(f"file not found after download: {dst}")
            print(f"[done] {rel} ({os.path.getsize(dst)/1e9:.2f} GB, {time.time()-t0:.0f}s)", flush=True)
        except Exception as e:
            print(f"[fail] {rel}: {e}", flush=True)
            failed.append(rel)
    if failed:
        print("FAILED:", failed, flush=True)
        sys.exit(1)
    print("ALL_MODELS_OK", flush=True)


if __name__ == "__main__":
    main()

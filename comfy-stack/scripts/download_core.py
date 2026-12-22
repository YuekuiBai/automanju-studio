#!/usr/bin/env python3
"""Download the components needed for a first T2V/I2V test (parallel helper)."""
import os
import sys
import time

from modelscope import snapshot_download

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODELS = os.path.join(ROOT, "ComfyUI", "models")
FILES = [
    "text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
    "vae/minimax_h3_video_vae_fp16.safetensors",
    "vae/minimax_h3_audio_vae_fp32.safetensors",
    "loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors",
    "loras/minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors",
]


def main():
    os.makedirs(MODELS, exist_ok=True)
    for rel in FILES:
        dst = os.path.join(MODELS, rel)
        if os.path.isfile(dst) and os.path.getsize(dst) > 0:
            print(f"[skip] {rel}", flush=True)
            continue
        print(f"[get ] {rel}", flush=True)
        t0 = time.time()
        snapshot_download("Comfy-Org/MiniMax-H3", allow_patterns=[rel],
                          local_dir=MODELS, revision="master")
        print(f"[done] {rel} {time.time()-t0:.0f}s", flush=True)
    print("CORE_MODELS_OK", flush=True)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Download LTX-2.5 ComfyUI weights from ModelScope into ComfyUI/models.

Primary transformer is the nvfp4 distilled build: GB10 is sm_121 (major >= 10),
so ComfyUI enables native nvfp4 matmul (comfy/model_management.py:supports_nvfp4_compute).
"""
import os
import sys
import time

from modelscope import snapshot_download

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODELS = os.path.join(ROOT, "ComfyUI", "models")

JOBS = [
    ("Lightricks/LTX-2.5", [
        "diffusion_models/ltx-2.5-22b-distilled-transformer-nvfp4.safetensors",
        "text_encoders/gemma4-12b-with-proj-ltx-2.5-comfy-int8-convrot.safetensors",
        "vae/ltx-2.5-video-vae-bf16.safetensors",
        "vae/ltx-2.5-audio-vae-bf16.safetensors",
        "latent_upscale_models/ltx-2.5-latent-spatial-upscaler-x2-bf16-1.0.safetensors",
        "model_patches/ltx-2.5-duration-head-bf16.safetensors",
    ]),
]


def main():
    os.makedirs(MODELS, exist_ok=True)
    failed = []
    for repo, files in JOBS:
        for rel in files:
            dst = os.path.join(MODELS, rel)
            if os.path.isfile(dst) and os.path.getsize(dst) > 0:
                print(f"[skip] {rel} ({os.path.getsize(dst)/1e9:.2f} GB)", flush=True)
                continue
            print(f"[get ] {repo} :: {rel}", flush=True)
            t0 = time.time()
            try:
                snapshot_download(repo, allow_patterns=[rel], local_dir=MODELS, revision="master")
                if not os.path.isfile(dst):
                    raise RuntimeError(f"file not found after download: {dst}")
                print(f"[done] {rel} ({os.path.getsize(dst)/1e9:.2f} GB, {time.time()-t0:.0f}s)", flush=True)
            except Exception as e:
                print(f"[fail] {rel}: {e}", flush=True)
                failed.append(rel)
    if failed:
        print("FAILED:", failed, flush=True)
        sys.exit(1)
    print("LTX25_MODELS_OK", flush=True)


if __name__ == "__main__":
    main()

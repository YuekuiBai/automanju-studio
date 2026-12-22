#!/usr/bin/env python3
"""LTX-2.5 text/image-to-video runner for the local ComfyUI.

Mirrors the two-stage graph from ComfyUI's official template
(video_ltx2_5_t2v.json / video_ltx2_5_i2v.json):
  stage 1: half-resolution AV latent, 8 sigmas (euler_ancestral)
  stage 2: latent spatial upscaler x2 + 4 sigmas refinement
  decode : VAEDecodeTiled + audio VAE, muxed by CreateVideo

Usage:
  python ltx25.py --prompt "..." --width 1280 --height 736 --duration 5
  python ltx25.py --mode i2v --image ref.png --prompt "..." ...
"""
import argparse
import json
import os
import time
import urllib.error
import urllib.request

COMFY = os.environ.get("COMFY_URL", "http://127.0.0.1:8188")

UNET = "ltx-2.5-22b-distilled-transformer-nvfp4.safetensors"
TE = "gemma4-12b-with-proj-ltx-2.5-comfy-int8-convrot.safetensors"
VAE_V = "ltx-2.5-video-vae-bf16.safetensors"
VAE_A = "ltx-2.5-audio-vae-bf16.safetensors"
UPSCALER = "ltx-2.5-latent-spatial-upscaler-x2-bf16-1.0.safetensors"

SIGMAS_STAGE1 = "1.0, 0.99375, 0.9875, 0.98125, 0.975, 0.909375, 0.725, 0.421875, 0.0"
SIGMAS_STAGE2 = "0.85, 0.7250, 0.4219, 0.0"
DEFAULT_NEG = "pc game, console game, video game, cartoon, childish, ugly"


def align(n, m=64):
    # two-stage pipeline halves the latent in stage 1, so both dims must be multiples of 64
    return max(m, int(round(n / m)) * m)


def build_graph(a, seed, seed2):
    w = align(a.width)
    h = align(a.height)
    length = int(round(a.duration * a.fps)) + 1  # matches template: a * b + 1

    g = {}
    g["1"] = {"class_type": "UNETLoader", "inputs": {"unet_name": a.unet, "weight_dtype": "default"}}
    g["2"] = {"class_type": "CLIPLoader", "inputs": {"clip_name": a.te, "type": "ltxv", "device": "default"}}
    g["3"] = {"class_type": "VAELoader", "inputs": {"vae_name": a.vae_video}}
    g["4"] = {"class_type": "VAELoader", "inputs": {"vae_name": a.vae_audio}}
    g["5"] = {"class_type": "LatentUpscaleModelLoader", "inputs": {"model_name": a.upscaler}}

    model_src = ["1", 0]
    if a.sparse_tau is not None:
        g["sparse"] = {"class_type": "BlockSparseAttention", "inputs": {
            "model": model_src,
            "selection": "sol-attn",
            "selection.tau": a.sparse_tau,
            "start_percent": a.sparse_start,
            "end_percent": 1.0,
            "dense_blocks": "",
            "min_tokens": a.sparse_min_tokens,
            "extra_tokens": 256,
            "sink_conditioning": "exact_kv_and_rows",
            "verbose": False,
        }}
        model_src = ["sparse", 0]

    g["10"] = {"class_type": "CLIPTextEncode", "inputs": {"text": a.prompt, "clip": ["2", 0]}}
    g["11"] = {"class_type": "CLIPTextEncode", "inputs": {"text": a.negative, "clip": ["2", 0]}}
    g["12"] = {"class_type": "LTXVConditioning", "inputs": {
        "positive": ["10", 0], "negative": ["11", 0], "frame_rate": float(a.fps)}}

    g["20"] = {"class_type": "EmptyLTXVLatentVideo", "inputs": {
        "width": w // 2, "height": h // 2, "length": length, "batch_size": 1}}
    g["21"] = {"class_type": "LTXVEmptyLatentAudio", "inputs": {
        "frames_number": length, "frame_rate": float(a.fps), "batch_size": 1, "audio_vae": ["4", 0]}}

    video_latent = ["20", 0]
    if a.mode == "i2v":
        g["13"] = {"class_type": "LoadImage", "inputs": {"image": a.image}}
        g["14"] = {"class_type": "LTXVPreprocess", "inputs": {"image": ["13", 0], "img_compression": 18}}
        g["15"] = {"class_type": "LTXVImgToVideoInplace", "inputs": {
            "vae": ["3", 0], "image": ["14", 0], "latent": ["20", 0],
            "strength": float(a.image_strength), "bypass": False}}
        video_latent = ["15", 0]

    g["22"] = {"class_type": "LTXVConcatAVLatent", "inputs": {
        "video_latent": video_latent, "audio_latent": ["21", 0]}}

    g["30"] = {"class_type": "LTXVDualCFGGuider", "inputs": {
        "model": model_src, "positive": ["12", 0], "negative": ["12", 1],
        "video_cfg": float(a.video_cfg), "audio_cfg": float(a.audio_cfg)}}
    g["31"] = {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}}
    g["32"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": a.sampler}}
    g["33"] = {"class_type": "ManualSigmas", "inputs": {"sigmas": a.sigmas1}}
    g["34"] = {"class_type": "SamplerCustomAdvanced", "inputs": {
        "noise": ["31", 0], "guider": ["30", 0], "sampler": ["32", 0],
        "sigmas": ["33", 0], "latent_image": ["22", 0]}}
    g["35"] = {"class_type": "LTXVSeparateAVLatent", "inputs": {"av_latent": ["34", 0]}}

    g["40"] = {"class_type": "LTXVLatentUpsampler", "inputs": {
        "samples": ["35", 0], "upscale_model": ["5", 0], "vae": ["3", 0]}}
    stage2_latent = ["40", 0]
    if a.mode == "i2v":
        g["41"] = {"class_type": "LTXVImgToVideoInplace", "inputs": {
            "vae": ["3", 0], "image": ["14", 0], "latent": ["40", 0],
            "strength": 1.0, "bypass": False}}
        stage2_latent = ["41", 0]
    g["42"] = {"class_type": "LTXVConcatAVLatent", "inputs": {
        "video_latent": stage2_latent, "audio_latent": ["35", 1]}}

    g["50"] = {"class_type": "LTXVDualCFGGuider", "inputs": {
        "model": model_src, "positive": ["12", 0], "negative": ["12", 1],
        "video_cfg": float(a.video_cfg), "audio_cfg": float(a.audio_cfg)}}
    g["51"] = {"class_type": "RandomNoise", "inputs": {"noise_seed": seed2}}
    g["52"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": a.sampler}}
    g["53"] = {"class_type": "ManualSigmas", "inputs": {"sigmas": a.sigmas2}}
    g["54"] = {"class_type": "SamplerCustomAdvanced", "inputs": {
        "noise": ["51", 0], "guider": ["50", 0], "sampler": ["52", 0],
        "sigmas": ["53", 0], "latent_image": ["42", 0]}}
    g["55"] = {"class_type": "LTXVSeparateAVLatent", "inputs": {"av_latent": ["54", 0]}}

    g["60"] = {"class_type": "LTXVAudioVAEDecode", "inputs": {"samples": ["55", 1], "audio_vae": ["4", 0]}}
    plain = getattr(a, "vae_plain", None)
    if plain is None:
        # tiled decode is ~25% slower but keeps peak memory bounded on long/large clips
        plain = w * h * length <= 140_000_000
    if plain:
        g["61"] = {"class_type": "VAEDecode", "inputs": {"samples": ["55", 0], "vae": ["3", 0]}}
    else:
        g["61"] = {"class_type": "VAEDecodeTiled", "inputs": {
            "samples": ["55", 0], "vae": ["3", 0],
            "tile_size": a.tile, "overlap": a.overlap,
            "temporal_size": a.temporal_size, "temporal_overlap": a.temporal_overlap}}
    g["62"] = {"class_type": "CreateVideo", "inputs": {
        "images": ["61", 0], "fps": float(a.fps), "audio": ["60", 0]}}
    g["63"] = {"class_type": "SaveVideo", "inputs": {
        "video": ["62", 0], "filename_prefix": a.prefix, "format": "auto", "codec": "auto"}}
    return g, w, h, length


def post(path, payload):
    req = urllib.request.Request(COMFY + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise SystemExit("ComfyUI 拒绝任务:\n" + e.read().decode()[:4000])


def get(path):
    with urllib.request.urlopen(COMFY + path, timeout=60) as r:
        return json.loads(r.read().decode())


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--mode", choices=["t2v", "i2v"], default="t2v")
    p.add_argument("--prompt", required=True)
    p.add_argument("--negative", default=DEFAULT_NEG)
    p.add_argument("--image")
    p.add_argument("--image-strength", type=float, default=0.7)
    p.add_argument("--width", type=int, default=1280)
    p.add_argument("--height", type=int, default=704)
    p.add_argument("--duration", type=float, default=5)
    p.add_argument("--fps", type=int, default=24)
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--sampler", default="euler_ancestral")
    p.add_argument("--sigmas1", default=SIGMAS_STAGE1)
    p.add_argument("--sigmas2", default=SIGMAS_STAGE2)
    p.add_argument("--video-cfg", dest="video_cfg", type=float, default=1.0)
    p.add_argument("--audio-cfg", dest="audio_cfg", type=float, default=1.0)
    p.add_argument("--tile", type=int, default=512)
    p.add_argument("--overlap", type=int, default=64)
    p.add_argument("--temporal-size", dest="temporal_size", type=int, default=64)
    p.add_argument("--temporal-overlap", dest="temporal_overlap", type=int, default=16)
    p.add_argument("--unet", default=UNET)
    p.add_argument("--te", default=TE)
    p.add_argument("--vae-video", dest="vae_video", default=VAE_V)
    p.add_argument("--vae-audio", dest="vae_audio", default=VAE_A)
    p.add_argument("--upscaler", default=UPSCALER)
    p.add_argument("--prefix", default="video/LTX-2.5_local")
    p.add_argument("--sparse-tau", dest="sparse_tau", type=float, default=None)
    p.add_argument("--sparse-start", dest="sparse_start", type=float, default=0.2)
    p.add_argument("--sparse-min-tokens", dest="sparse_min_tokens", type=int, default=12288)
    p.add_argument("--dump", action="store_true", help="print graph and exit")
    a = p.parse_args()

    if a.mode == "i2v" and not a.image:
        p.error("--image required for i2v")

    seed = a.seed if a.seed is not None else int.from_bytes(os.urandom(6), "big") & ((1 << 63) - 1)
    seed2 = int.from_bytes(os.urandom(6), "big") & ((1 << 63) - 1)
    graph, w, h, length = build_graph(a, seed, seed2)
    if a.dump:
        print(json.dumps(graph, ensure_ascii=False, indent=1))
        return

    t0 = time.time()
    res = post("/prompt", {"prompt": graph, "client_id": "ltx25-cli"})
    pid = res["prompt_id"]
    print(f"[queue] {pid}  {w}x{h} {length}f seed={seed} mode={a.mode}", flush=True)

    last = None
    while True:
        time.sleep(2)
        hist = get(f"/history/{pid}")
        item = hist.get(pid)
        if item:
            st = (item.get("status") or {})
            outs = []
            for node_out in (item.get("outputs") or {}).values():
                for key in ("videos", "gifs", "images"):
                    for f in node_out.get(key, []) or []:
                        if str(f.get("filename", "")).lower().endswith((".mp4", ".webm", ".mkv")):
                            outs.append(f.get("filename"))
            if st.get("completed") or st.get("status_str") in ("success", "error"):
                dt = time.time() - t0
                print(f"[{st.get('status_str')}] {dt:.1f}s  files={outs}", flush=True)
                if st.get("status_str") == "error":
                    for m in st.get("messages", []):
                        if m and m[0] == "execution_error":
                            print("ERR:", (m[1] or {}).get("exception_message", "")[:2000])
                return
        q = get("/queue")
        running = [x[1] for x in q.get("queue_running", [])]
        cur = pid in running
        if cur != last:
            print(f"[{ 'running' if cur else 'waiting'}] {time.time()-t0:.1f}s", flush=True)
            last = cur


if __name__ == "__main__":
    main()

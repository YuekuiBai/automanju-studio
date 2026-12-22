#!/usr/bin/env python3
"""Graph builders + CLI for HunyuanVideo 1.5 and Wan 2.2 A14B on the local ComfyUI.

HunyuanVideo 1.5: single-stage 720p (official template's 1080p SR stage can be
enabled later with --hy-sr). Wan 2.2 A14B: high-noise + low-noise two-stage with
optional lightx2v 4-step LoRA (turbo).
"""
import argparse
import json
import os
import time
import urllib.error
import urllib.request

COMFY = os.environ.get("COMFY_URL", "http://127.0.0.1:8188")

HY_UNET = "hunyuanvideo1.5_720p_t2v_fp16.safetensors"
HY_UNET_I2V = "hunyuanvideo1.5_720p_i2v_cfg_distilled_fp8_scaled.safetensors"
HY_TE1 = "qwen_2.5_vl_7b_fp8_scaled.safetensors"
HY_TE2 = "byt5_small_glyphxl_fp16.safetensors"
HY_VAE = "hunyuanvideo15_vae_fp16.safetensors"
HY_SIGCLIP = "sigclip_vision_patch14_384.safetensors"

WAN_HIGH = "wan2.2_t2v_high_noise_14B_fp8_scaled.safetensors"
WAN_LOW = "wan2.2_t2v_low_noise_14B_fp8_scaled.safetensors"
WAN_HIGH_I2V = "wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors"
WAN_LOW_I2V = "wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors"
WAN_TE = "umt5_xxl_fp8_e4m3fn_scaled.safetensors"
WAN_VAE = "wan_2.1_vae.safetensors"
WAN_LORA_HIGH = "wan2.2_t2v_lightx2v_4steps_lora_v1.1_high_noise.safetensors"
WAN_LORA_LOW = "wan2.2_t2v_lightx2v_4steps_lora_v1.1_low_noise.safetensors"
WAN_LORA_HIGH_I2V = "wan2.2_i2v_lightx2v_4steps_lora_v1_high_noise.safetensors"
WAN_LORA_LOW_I2V = "wan2.2_i2v_lightx2v_4steps_lora_v1_low_noise.safetensors"

DEFAULT_NEG = "色调艳丽，过曝，静态，细节模糊不清，字幕，风格，作品，画作，画面，静止，整体发灰，低质量，JPEG压缩残留，畸形，多余的手指，画得不好的手部，画得不好的脸部，静止不动的画面，杂乱的背景"


def build_hy15(a, seed):
    """HunyuanVideo 1.5 text/image-to-video, single stage 720p."""
    length = int(round(a.duration * 24)) + 1
    g = {}
    g["1"] = {"class_type": "UNETLoader", "inputs": {
        "unet_name": getattr(a, "hy_unet", HY_UNET) if a.mode == "t2v" else HY_UNET_I2V,
        "weight_dtype": "default"}}
    g["2"] = {"class_type": "DualCLIPLoader", "inputs": {
        "clip_name1": HY_TE1, "clip_name2": HY_TE2, "type": "hunyuan_video_15", "device": "default"}}
    g["3"] = {"class_type": "VAELoader", "inputs": {"vae_name": HY_VAE}}
    g["10"] = {"class_type": "CLIPTextEncode", "inputs": {"text": a.prompt, "clip": ["2", 0]}}
    g["11"] = {"class_type": "CLIPTextEncode", "inputs": {"text": a.negative, "clip": ["2", 0]}}
    g["12"] = {"class_type": "ModelSamplingSD3", "inputs": {"model": ["1", 0], "shift": 7.0}}

    latent = ["17", 0]
    g["17"] = {"class_type": "EmptyHunyuanVideo15Latent", "inputs": {
        "width": a.width, "height": a.height, "length": length, "batch_size": 1}}
    pos, neg = ["10", 0], ["11", 0]
    if a.mode == "i2v":
        g["4"] = {"class_type": "CLIPVisionLoader", "inputs": {"clip_name": HY_SIGCLIP}}
        g["5"] = {"class_type": "LoadImage", "inputs": {"image": a.image}}
        g["6"] = {"class_type": "CLIPVisionEncode", "inputs": {
            "clip_vision": ["4", 0], "image": ["5", 0], "crop": "none"}}
        g["7"] = {"class_type": "HunyuanVideo15ImageToVideo", "inputs": {
            "positive": ["10", 0], "negative": ["11", 0], "vae": ["3", 0],
            "width": a.width, "height": a.height, "length": length, "batch_size": 1,
            "start_image": ["5", 0], "clip_vision_output": ["6", 0]}}
        latent = ["7", 2]
        pos, neg = ["7", 0], ["7", 1]

    g["13"] = {"class_type": "CFGGuider", "inputs": {
        "model": ["12", 0], "positive": pos, "negative": neg, "cfg": float(a.cfg)}}
    g["14"] = {"class_type": "BasicScheduler", "inputs": {
        "model": ["12", 0], "scheduler": "simple", "steps": int(a.steps), "denoise": 1.0}}
    g["15"] = {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}}
    g["16"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}}
    g["18"] = {"class_type": "SamplerCustomAdvanced", "inputs": {
        "noise": ["15", 0], "guider": ["13", 0], "sampler": ["16", 0],
        "sigmas": ["14", 0], "latent_image": latent}}
    g["19"] = {"class_type": "VAEDecode", "inputs": {"samples": ["18", 0], "vae": ["3", 0]}}
    g["20"] = {"class_type": "CreateVideo", "inputs": {"images": ["19", 0], "fps": 24.0}}
    g["21"] = {"class_type": "SaveVideo", "inputs": {
        "video": ["20", 0], "filename_prefix": a.prefix, "format": "auto", "codec": "auto"}}
    return g, length


def build_wan22(a, seed):
    """Wan 2.2 A14B two-stage (high noise -> low noise)."""
    fps = 16
    length = 4 * (int(round(a.duration * fps)) // 4) + 1
    turbo = bool(a.turbo)
    steps = 4 if turbo else int(a.steps)
    cfg = 1.0 if turbo else float(a.cfg)
    high = WAN_HIGH if a.mode == "t2v" else WAN_HIGH_I2V
    low = WAN_LOW if a.mode == "t2v" else WAN_LOW_I2V
    lora_h = WAN_LORA_HIGH if a.mode == "t2v" else WAN_LORA_HIGH_I2V
    lora_l = WAN_LORA_LOW if a.mode == "t2v" else WAN_LORA_LOW_I2V

    g = {}
    g["1"] = {"class_type": "UNETLoader", "inputs": {"unet_name": high, "weight_dtype": "default"}}
    g["2"] = {"class_type": "UNETLoader", "inputs": {"unet_name": low, "weight_dtype": "default"}}
    g["3"] = {"class_type": "CLIPLoader", "inputs": {"clip_name": WAN_TE, "type": "wan", "device": "default"}}
    g["4"] = {"class_type": "VAELoader", "inputs": {"vae_name": WAN_VAE}}
    mh, ml = ["1", 0], ["2", 0]
    if turbo:
        g["5"] = {"class_type": "LoraLoaderModelOnly", "inputs": {
            "model": mh, "lora_name": lora_h, "strength_model": 1.0}}
        g["6"] = {"class_type": "LoraLoaderModelOnly", "inputs": {
            "model": ml, "lora_name": lora_l, "strength_model": 1.0}}
        mh, ml = ["5", 0], ["6", 0]
    g["7"] = {"class_type": "ModelSamplingSD3", "inputs": {"model": mh, "shift": 5.0}}
    g["8"] = {"class_type": "ModelSamplingSD3", "inputs": {"model": ml, "shift": 5.0}}
    g["10"] = {"class_type": "CLIPTextEncode", "inputs": {"text": a.prompt, "clip": ["3", 0]}}
    g["11"] = {"class_type": "CLIPTextEncode", "inputs": {"text": a.negative, "clip": ["3", 0]}}
    g["12"] = {"class_type": "EmptyHunyuanLatentVideo", "inputs": {
        "width": a.width, "height": a.height, "length": length, "batch_size": 1}}
    latent = ["12", 0]
    pos, neg = ["10", 0], ["11", 0]
    if a.mode == "i2v":
        g["9"] = {"class_type": "LoadImage", "inputs": {"image": a.image}}
        g["13"] = {"class_type": "WanImageToVideo", "inputs": {
            "positive": ["10", 0], "negative": ["11", 0], "vae": ["4", 0],
            "width": a.width, "height": a.height, "length": length,
            "batch_size": 1, "start_image": ["9", 0]}}
        latent = ["13", 2]
        pos, neg = ["13", 0], ["13", 1]
    half = max(1, steps // 2)
    g["14"] = {"class_type": "KSamplerAdvanced", "inputs": {
        "model": ["7", 0], "add_noise": "enable", "noise_seed": seed,
        "steps": steps, "cfg": cfg, "sampler_name": "euler", "scheduler": "simple",
        "positive": pos, "negative": neg, "latent_image": latent,
        "start_at_step": 0, "end_at_step": half, "return_with_leftover_noise": "enable"}}
    g["15"] = {"class_type": "KSamplerAdvanced", "inputs": {
        "model": ["8", 0], "add_noise": "disable", "noise_seed": seed,
        "steps": steps, "cfg": cfg, "sampler_name": "euler", "scheduler": "simple",
        "positive": pos, "negative": neg, "latent_image": ["14", 0],
        "start_at_step": half, "end_at_step": 10000, "return_with_leftover_noise": "disable"}}
    g["16"] = {"class_type": "VAEDecode", "inputs": {"samples": ["15", 0], "vae": ["4", 0]}}
    g["17"] = {"class_type": "CreateVideo", "inputs": {"images": ["16", 0], "fps": float(fps)}}
    g["18"] = {"class_type": "SaveVideo", "inputs": {
        "video": ["17", 0], "filename_prefix": a.prefix, "format": "auto", "codec": "auto"}}
    return g, length


def post(path, payload):
    req = urllib.request.Request(COMFY + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read().decode()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        raise SystemExit("ComfyUI 拒绝任务:\n" + e.read().decode()[:4000])


def get(path):
    with urllib.request.urlopen(COMFY + path, timeout=60) as r:
        return json.loads(r.read().decode())


def main():
    p = argparse.ArgumentParser()
    p.add_argument("model", choices=["hy", "wan"])
    p.add_argument("--mode", choices=["t2v", "i2v"], default="t2v")
    p.add_argument("--prompt", required=True)
    p.add_argument("--negative", default=DEFAULT_NEG)
    p.add_argument("--image")
    p.add_argument("--width", type=int, default=None)
    p.add_argument("--height", type=int, default=None)
    p.add_argument("--duration", type=float, default=5)
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--steps", type=int, default=20)
    p.add_argument("--cfg", type=float, default=6.0)
    p.add_argument("--turbo", action="store_true", help="Wan: lightx2v 4-step LoRA")
    p.add_argument("--prefix", default=None)
    p.add_argument("--dump", action="store_true")
    a = p.parse_args()

    if a.width is None:
        a.width = 1280 if a.model == "hy" else 832
    if a.height is None:
        a.height = 720 if a.model == "hy" else 480
    if a.model == "wan" and a.cfg == 6.0:
        a.cfg = 3.5
    a.prefix = a.prefix or f"video/{'HY1.5' if a.model == 'hy' else 'Wan2.2-A14B'}_{a.mode}"
    if a.mode == "i2v" and not a.image:
        p.error("--image required for i2v")

    seed = a.seed if a.seed is not None else int.from_bytes(os.urandom(6), "big") & ((1 << 63) - 1)
    graph, length = (build_hy15 if a.model == "hy" else build_wan22)(a, seed)
    if a.dump:
        print(json.dumps(graph, ensure_ascii=False, indent=1))
        return

    t0 = time.time()
    pid = post("/prompt", {"prompt": graph, "client_id": "extra-cli"})["prompt_id"]
    print(f"[queue] {pid} {a.model} {a.width}x{a.height} {length}f seed={seed}", flush=True)
    while True:
        time.sleep(2)
        item = get(f"/history/{pid}").get(pid)
        if item:
            st = item.get("status") or {}
            if st.get("completed") or st.get("status_str") in ("success", "error"):
                outs = [f.get("filename") for o in (item.get("outputs") or {}).values()
                        for k in ("videos", "gifs", "images") for f in (o.get(k) or [])]
                print(f"[{st.get('status_str')}] {time.time()-t0:.1f}s files={outs}", flush=True)
                if st.get("status_str") == "error":
                    for m in st.get("messages", []):
                        if m and m[0] == "execution_error":
                            print("ERR:", (m[1] or {}).get("exception_message", "")[:2000])
                return


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Benchmark harness for the local video stacks (H3 and LTX-2.5).

Builds the same graphs the workbench / ltx25.py use, optionally patches in
Model Sparse Attention (sol-attn), submits to ComfyUI, then reports wall time
and the sampler throughput lines ComfyUI writes to its log.

Examples:
  python bench.py h3  --width 768 --height 448 --duration 5 --steps 8
  python bench.py h3  --sparse-tau 1.3 --tag h3-sol13
  python bench.py ltx --width 1280 --height 736 --duration 5 --sparse-tau 1.3
"""
import argparse
import asyncio
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "workbench"))
sys.path.insert(0, str(ROOT / "scripts"))

COMFY = os.environ.get("COMFY_URL", "http://127.0.0.1:8188")
LOG = ROOT / "logs" / "comfyui.log"

node_times = {}
timers_lock = threading.Lock()


class EventTimers(threading.Thread):
    """Records per-node wall time from ComfyUI's websocket events."""

    daemon = True

    def __init__(self, client_id):
        super().__init__()
        self.client_id = client_id

    def run(self):
        asyncio.run(self._listen())

    async def _listen(self):
        import aiohttp
        ws_url = COMFY.replace("http://", "ws://").replace("https://", "wss://")
        while True:
            try:
                async with aiohttp.ClientSession() as s:
                    async with s.ws_connect(f"{ws_url}/ws?clientId={self.client_id}", heartbeat=20) as ws:
                        cur = {}
                        async for msg in ws:
                            if msg.type != aiohttp.WSMsgType.TEXT:
                                continue
                            try:
                                d = json.loads(msg.data)
                            except Exception:
                                continue
                            if d.get("type") != "executing":
                                continue
                            data = d.get("data") or {}
                            pid, node = data.get("prompt_id"), data.get("node")
                            now = time.time()
                            if node and pid:
                                prev = cur.get(pid)
                                if prev:
                                    with timers_lock:
                                        node_times.setdefault(pid, []).append((prev[0], prev[1], now))
                                cur[pid] = (node, now)
                            elif node is None and pid in cur:
                                n, t0 = cur.pop(pid)
                                with timers_lock:
                                    node_times.setdefault(pid, []).append((n, t0, now))
            except Exception:
                await asyncio.sleep(2)


def post(path, payload):
    req = urllib.request.Request(COMFY + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read().decode()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        raise SystemExit("submit failed:\n" + e.read().decode()[:4000])


def get(path):
    with urllib.request.urlopen(COMFY + path, timeout=60) as r:
        return json.loads(r.read().decode())


def add_sparse(g, tau, model_from="10", start=0.2, min_tokens=12288):
    """Insert BlockSparseAttention on top of node `model_from`, rewire consumers."""
    patched = ["90", 0]
    g["90"] = {"class_type": "BlockSparseAttention", "inputs": {
        "model": [model_from, 0],
        "selection": "sol-attn",
        "selection.tau": tau,
        "start_percent": start, "end_percent": 1.0,
        "dense_blocks": "", "min_tokens": min_tokens,
        "extra_tokens": 256, "sink_conditioning": "exact_kv_and_rows",
        "verbose": False}}
    src = [model_from, 0]
    for nid, node in g.items():
        if nid == "90":
            continue
        for k, v in list(node["inputs"].items()):
            if isinstance(v, list) and len(v) == 2 and v[0] == model_from and v[1] == 0:
                node["inputs"][k] = patched
    return g, src


def h3_graph(a):
    import server  # workbench/server.py
    p = {"mode": "t2v", "prompt": a.prompt, "width": a.width, "height": a.height,
         "duration": a.duration, "turbo": a.steps <= 8, "steps": a.steps,
         "seed": a.seed if a.seed is not None else int.from_bytes(os.urandom(6), "big") & ((1 << 63) - 1)}
    built = server.build_prompt(p)
    g = built["prompt"]
    model_id = "14" if "14" in g else "10"
    if a.sparse_tau is not None:
        add_sparse(g, a.sparse_tau, model_id, a.sparse_start, a.sparse_min_tokens)
    g["43"]["inputs"]["filename_prefix"] = f"bench/{a.tag or 'h3'}_{built['seed']}"
    return g


def ltx_graph(a):
    import ltx25
    ns = argparse.Namespace(**vars(a))
    ns.mode = "t2v"
    ns.image = None
    ns.fps = 24
    ns.prefix = f"bench/{a.tag or 'ltx'}"
    ns.negative = ltx25.DEFAULT_NEG
    ns.sampler = "euler_ancestral"
    ns.sigmas1 = a.sigmas1 or ltx25.SIGMAS_STAGE1
    ns.sigmas2 = a.sigmas2 or ltx25.SIGMAS_STAGE2
    ns.video_cfg = 1.0
    ns.audio_cfg = 1.0
    ns.tile, ns.overlap, ns.temporal_size, ns.temporal_overlap = (
        a.tile, a.overlap, a.temporal_size, a.temporal_overlap)
    ns.unet, ns.te = ltx25.UNET, ltx25.TE
    ns.vae_video, ns.vae_audio, ns.upscaler = ltx25.VAE_V, ltx25.VAE_A, ltx25.UPSCALER
    seed = a.seed if a.seed is not None else int.from_bytes(os.urandom(6), "big") & ((1 << 63) - 1)
    g, w, h, length = ltx25.build_graph(ns, seed, seed + 1)
    if getattr(a, "vae_plain", False):
        g["61"] = {"class_type": "VAEDecode", "inputs": {"samples": ["55", 0], "vae": ["3", 0]}}
    return g


def log_size():
    try:
        return LOG.stat().st_size
    except OSError:
        return 0


def tail_since(offset):
    try:
        with LOG.open("rb") as f:
            f.seek(offset)
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def main():
    p = argparse.ArgumentParser()
    p.add_argument("model", choices=["h3", "ltx"])
    p.add_argument("--prompt", default="A slow dolly shot through a neon-lit alley in the rain, "
                                      "steam rising from vents, reflections on wet asphalt.")
    p.add_argument("--width", type=int, default=None)
    p.add_argument("--height", type=int, default=None)
    p.add_argument("--duration", type=float, default=5)
    p.add_argument("--steps", type=int, default=8, help="H3 sampling steps (turbo when <= 8)")
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--sparse-tau", dest="sparse_tau", type=float, default=None)
    p.add_argument("--sparse-start", dest="sparse_start", type=float, default=0.2)
    p.add_argument("--sparse-min-tokens", dest="sparse_min_tokens", type=int, default=12288)
    p.add_argument("--tag", default=None)
    p.add_argument("--tile", type=int, default=512)
    p.add_argument("--overlap", type=int, default=64)
    p.add_argument("--temporal-size", dest="temporal_size", type=int, default=64)
    p.add_argument("--temporal-overlap", dest="temporal_overlap", type=int, default=16)
    p.add_argument("--free-first", action="store_true", help="unload models before the run")
    p.add_argument("--vae-plain", dest="vae_plain", action="store_true", help="LTX: use non-tiled VAEDecode")
    p.add_argument("--sigmas1", default=None)
    p.add_argument("--sigmas2", default=None)
    a = p.parse_args()

    if a.width is None:
        a.width = 768 if a.model == "h3" else 1280
    if a.height is None:
        a.height = 448 if a.model == "h3" else 704

    if a.free_first:
        post("/free", {"unload_models": True, "free_memory": True})
        time.sleep(3)

    g = h3_graph(a) if a.model == "h3" else ltx_graph(a)
    off = log_size()
    t0 = time.time()
    client_id = f"bench-{int(t0)}"
    EventTimers(client_id).start()
    time.sleep(0.6)
    res = post("/prompt", {"prompt": g, "client_id": client_id})
    pid = res["prompt_id"]
    print(f"[queue] {pid} {a.model} {a.width}x{a.height} {a.duration}s "
          f"tau={a.sparse_tau} tag={a.tag}", flush=True)

    last = None
    while True:
        time.sleep(2)
        item = get(f"/history/{pid}").get(pid)
        if item:
            st = item.get("status") or {}
            if st.get("completed") or st.get("status_str") in ("success", "error"):
                dt = time.time() - t0
                outs = [f.get("filename") for o in (item.get("outputs") or {}).values()
                        for f in (o.get("videos") or [])]
                print(f"[{st.get('status_str')}] wall={dt:.1f}s files={outs}", flush=True)
                if st.get("status_str") == "error":
                    for m in st.get("messages", []):
                        if m and m[0] == "execution_error":
                            print("ERR:", (m[1] or {}).get("exception_message", "")[:1500])
                break
        running = [x[1] for x in get("/queue").get("queue_running", [])]
        cur = pid in running
        if cur != last:
            print(f"[{'running' if cur else 'waiting'}] {time.time()-t0:.1f}s", flush=True)
            last = cur

    steps = re.findall(r"(\d+)%\|[^|]*\| (\d+)/(\d+) \[([0-9:]+)<([0-9:]+), *([0-9.]+)(s/it|it/s)\]",
                       tail_since(off))
    if steps:
        print("progress bars:", flush=True)
        for s in steps:
            print("  " + " ".join(s), flush=True)

    time.sleep(0.5)
    with timers_lock:
        rows = node_times.get(pid, [])
    if rows:
        print("node times (s):", flush=True)
        for n, s, e in sorted(rows, key=lambda r: r[2] - r[1], reverse=True)[:12]:
            ct = g.get(n, {}).get("class_type", "?")
            print(f"  {e-s:7.2f}  {n:>4} {ct}", flush=True)


if __name__ == "__main__":
    main()

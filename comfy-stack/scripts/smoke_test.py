#!/usr/bin/env python3
"""Submit a tiny 1-step H3 job through the workbench API and wait for the MP4."""
import json
import sys
import time

import requests

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8100/gw"

payload = {
    "mode": "t2v",
    "prompt": "A single red balloon rises against a clear blue sky, soft daylight, gentle camera drift. Audio: quiet wind.",
    "width": 320,
    "height": 192,
    "duration": 1,
    "steps": 1,
    "seed": 12345,
    "turbo": False,
}

r = requests.post(BASE + "/api/generate", json=payload, timeout=60)
print("submit", r.status_code, r.text[:500])
r.raise_for_status()
pid = r.json()["prompt_id"]

t0 = time.time()
while time.time() - t0 < 1800:
    j = requests.get(BASE + f"/api/jobs/{pid}", timeout=30).json()
    print(f"{time.time()-t0:6.0f}s", j.get("status"), j.get("progress", {}), j.get("outputs"))
    if j.get("status") in ("done", "error") or j.get("outputs"):
        print(json.dumps(j, ensure_ascii=False, indent=2))
        break
    time.sleep(5)
else:
    print("TIMEOUT")

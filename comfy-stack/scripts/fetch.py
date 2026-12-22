#!/usr/bin/env python3
"""Resumable multi-range downloader for ModelScope files."""
import os
import sys
import threading
import time

import requests

SESS = requests.Session()
CHUNK = 8 * 1024 * 1024


def size_of(url):
    # ModelScope 的 HEAD 常不返回长度，用 Range 探测 Content-Range
    r = SESS.get(url, headers={"Range": "bytes=0-0"}, allow_redirects=True, timeout=60, stream=True)
    cr = r.headers.get("Content-Range", "")
    if "/" in cr:
        total = int(cr.rsplit("/", 1)[1])
    else:
        total = int(r.headers.get("Content-Length", 0))
    return total, r.url


def worker(url, path, start, end, idx, report):
    part = f"{path}.part{idx}"
    done = os.path.getsize(part) if os.path.exists(part) else 0
    if done == end - start + 1:
        report[idx] = done
        return
    pos = start + done
    with open(part, "ab") as f:
        while pos <= end:
            stop = min(pos + CHUNK - 1, end)
            for attempt in range(6):
                try:
                    r = SESS.get(url, headers={"Range": f"bytes={pos}-{stop}"}, timeout=60, stream=True)
                    if r.status_code not in (200, 206):
                        raise RuntimeError(f"HTTP {r.status_code}")
                    data = r.content
                    need = stop - pos + 1
                    f.write(data[:need])
                    f.flush()
                    pos += min(len(data), need)
                    report[idx] = pos - start
                    break
                except Exception as exc:  # noqa: BLE001
                    if attempt == 5:
                        raise
                    time.sleep(2 * (attempt + 1))
                    del exc


def fetch(url, dest, workers=16):
    total, final = size_of(url)
    if os.path.exists(dest) and os.path.getsize(dest) == total:
        print(f"[skip] {dest} {total/1e9:.2f}GB", flush=True)
        return
    print(f"[get ] {dest} {total/1e9:.2f}GB workers={workers}", flush=True)
    step = total // workers
    report = [0] * workers
    threads = []
    for i in range(workers):
        start = i * step
        end = total - 1 if i == workers - 1 else (i + 1) * step - 1
        t = threading.Thread(target=worker, args=(final, dest, start, end, i, report))
        t.start()
        threads.append(t)
    t0 = time.time()
    while any(t.is_alive() for t in threads):
        time.sleep(10)
        got = sum(report)
        print(f"    {got/1e9:.2f}/{total/1e9:.2f}GB {got/1e6/max(1e-9,(time.time()-t0)):.1f}MB/s", flush=True)
    for t in threads:
        t.join()
    with open(dest, "wb") as out:
        for i in range(workers):
            with open(f"{dest}.part{i}", "rb") as part:
                while True:
                    buf = part.read(16 * 1024 * 1024)
                    if not buf:
                        break
                    out.write(buf)
    for i in range(workers):
        os.remove(f"{dest}.part{i}")
    print(f"[done] {dest} {os.path.getsize(dest)/1e9:.2f}GB {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    # usage: fetch.py dest1 url1 [dest2 url2 ...]
    args = sys.argv[1:]
    for i in range(0, len(args), 2):
        os.makedirs(os.path.dirname(os.path.abspath(args[i])), exist_ok=True)
        fetch(args[i + 1], args[i])

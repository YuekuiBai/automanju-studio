"""联网找图：Bing 图片检索，逐张校验后落盘。

只做一件事：给关键词，拿到若干张可用的本地图片。任何失败都返回已拿到的部分，
由调用方决定是否降级到本地生图。不依赖 API Key，也不走 Wikimedia（国内直连不通）。
"""
from __future__ import annotations

import hashlib
import html
import io
import re
from pathlib import Path

import httpx
from PIL import Image

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
MURL_RE = re.compile(r"murl&quot;:&quot;(.*?)&quot;")
MIN_SIDE = 640
MAX_BYTES = 16 * 1024 * 1024


def _valid(raw: bytes) -> bool:
    if not raw or len(raw) > MAX_BYTES:
        return False
    try:
        with Image.open(io.BytesIO(raw)) as im:
            im.load()
            return min(im.size) >= MIN_SIDE
    except Exception:  # noqa: BLE001
        return False


def search(query: str, out_dir: Path, want: int, seen: set[str]) -> list[Path]:
    """按关键词找图并保存为 jpg；seen 是全局 md5 集合，用来跨章节去重。"""
    got: list[Path] = []
    query = (query or "").strip()
    if not query or want <= 0:
        return got
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        with httpx.Client(headers=HEADERS, timeout=httpx.Timeout(15.0, connect=8.0),
                          follow_redirects=True) as client:
            resp = client.get("https://cn.bing.com/images/search", params={
                "q": query, "form": "HDRSC2", "first": "1",
                "count": str(max(want * 6, 20)), "qft": "+filterui:imagesize-large"})
            resp.raise_for_status()
            urls = [html.unescape(u) for u in MURL_RE.findall(resp.text)]
            for url in urls:
                if len(got) >= want:
                    break
                try:
                    raw = client.get(url, headers={"Referer": "https://cn.bing.com/"}).content
                except Exception:  # noqa: BLE001
                    continue
                if not _valid(raw):
                    continue
                digest = hashlib.md5(raw).hexdigest()
                if digest in seen:
                    continue
                seen.add(digest)
                path = out_dir / f"{digest[:12]}.jpg"
                try:
                    with Image.open(io.BytesIO(raw)) as im:
                        im.convert("RGB").save(path, "JPEG", quality=92)
                except Exception:  # noqa: BLE001
                    continue
                got.append(path)
    except Exception:  # noqa: BLE001
        return got
    return got

"""把云端媒体服务（内部 8012）整体代理到 8100/pool，对外不再暴露独立端口。"""
from __future__ import annotations

import os
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse

POOL_BASE = os.environ.get("CLOUD_MEDIA_URL", "http://127.0.0.1:8012")
_POOL_WEB_ENV = (os.environ.get("CLOUD_MEDIA_WEB") or "").strip()
POOL_WEB = Path(_POOL_WEB_ENV) if _POOL_WEB_ENV else None

HOP_HEADERS = {"host", "content-length", "connection", "transfer-encoding", "content-encoding"}


def _rewrite(html: str) -> str:
    html = html.replace('"/api/', '"/pool/api/').replace("'/api/", "'/pool/api/")
    html = html.replace('"/videos/', '"/pool/videos/').replace("'/videos/", "'/pool/videos/")
    html = html.replace('"/v/', '"/pool/v/').replace("'/v/", "'/pool/v/")
    html = html.replace('"/pool/pool/', '"/pool/').replace("'/pool/pool/", "'/pool/")
    return html


def register(app: FastAPI) -> None:
    if POOL_WEB is None or not POOL_WEB.exists():
        return

    @app.get("/pool", include_in_schema=False)
    async def pool_index() -> HTMLResponse:
        return HTMLResponse(_rewrite(POOL_WEB.read_text(encoding="utf-8")),
                            headers={"Cache-Control": "no-store"})

    @app.api_route("/pool/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                   include_in_schema=False)
    async def pool_proxy(path: str, request: Request) -> Response:
        url = f"{POOL_BASE}/{path}"
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_HEADERS}
        headers["accept-encoding"] = "identity"
        if request.client and request.client.host:
            headers["x-real-ip"] = request.client.host
        body = await request.body()
        client = httpx.AsyncClient(timeout=None, follow_redirects=False)
        req = client.build_request(request.method, url, params=request.query_params,
                                   headers=headers, content=body)
        upstream = await client.send(req, stream=True)
        resp_headers = {k: v for k, v in upstream.headers.items()
                        if k.lower() not in HOP_HEADERS}
        return StreamingResponse(
            upstream.aiter_raw(),
            status_code=upstream.status_code,
            headers=resp_headers,
            background=upstream.aclose,
        )

"""把 Toonflow（内部 3001）代理到 8100/toonflow，对外不再使用 3000 端口。"""
from __future__ import annotations

import re

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import Response, StreamingResponse

TOON_BASE = "http://127.0.0.1:3001"
HOP = {"host", "content-length", "connection", "transfer-encoding", "content-encoding"}
TEXT_TYPES = ("text/html", "javascript", "application/json", "text/css")

# 前端打包产物里写死了 /assets/，统一加挂载前缀；只匹配根路径，避免把 /api/assets/ 误改成 /api/toonflow/assets/。
REWRITES = [
    (re.compile(r"(?<![\w/])/assets/"), "/toonflow/assets/"),
]


def _rewrite(text: str) -> str:
    for pattern, repl in REWRITES:
        text = pattern.sub(repl, text)
    # 防止二次前缀
    return text.replace("/toonflow/toonflow/", "/toonflow/")


def _ensure_origin(headers: dict, request: Request) -> None:
    """补上同源 Referer。

    外层反向代理常加 Referrer-Policy: no-referrer，浏览器的同源 GET 也不带 Origin，
    Toonflow 的页面来源校验会因此 403「只允许 Toonflow 页面访问控制连接」。
    请求既然已经过本网关（鉴权在网关层），按当前服务地址补一个同源来源即可。
    """
    if headers.get("origin") or headers.get("referer"):
        return
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
    headers["referer"] = f"{scheme}://{request.headers.get('host', '127.0.0.1:8100')}/"


def register(app: FastAPI) -> None:
    @app.get("/toonflow", include_in_schema=False)
    @app.get("/toonflow/", include_in_schema=False)
    async def toonflow_index() -> Response:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.get(TOON_BASE + "/")
        body = _rewrite(r.text).encode()
        return Response(body, status_code=r.status_code,
                        media_type=r.headers.get("content-type", "text/html"))

    @app.api_route("/toonflow/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                   include_in_schema=False)
    async def toonflow_proxy(path: str, request: Request) -> Response:
        url = f"{TOON_BASE}/{path}"
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP}
        headers["host"] = request.headers.get("host", "127.0.0.1:8100")
        _ensure_origin(headers, request)
        body = await request.body()
        client = httpx.AsyncClient(timeout=None, follow_redirects=False)
        req = client.build_request(request.method, url, params=request.query_params,
                                   headers=headers, content=body)
        upstream = await client.send(req, stream=True)
        ctype = upstream.headers.get("content-type", "")
        if request.method == "GET" and any(t in ctype for t in TEXT_TYPES) \
                and "event-stream" not in ctype:
            raw = await upstream.aread()
            await upstream.aclose()
            await client.aclose()
            text = raw.decode("utf-8", "ignore")
            out = _rewrite(text) if ("/api/" in text or "/assets/" in text) else text
            return Response(out.encode(), status_code=upstream.status_code,
                            media_type=ctype, headers={"Cache-Control": "no-store"})
        resp_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in HOP}
        return StreamingResponse(upstream.aiter_raw(), status_code=upstream.status_code,
                                 headers=resp_headers, background=upstream.aclose)

    # 后端返回的媒体路径是 /assets/...，单独转发一层
    @app.api_route("/assets/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def toonflow_assets(path: str, request: Request) -> Response:
        client = httpx.AsyncClient(timeout=None)
        req = client.build_request("GET", f"{TOON_BASE}/assets/{path}",
                                   params=request.query_params)
        upstream = await client.send(req, stream=True)
        resp_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in HOP}
        return StreamingResponse(upstream.aiter_raw(), status_code=upstream.status_code,
                                 headers=resp_headers, background=upstream.aclose)


def register_api_fallback(app: FastAPI) -> None:
    """工厂自身路由优先；未命中的 /api/* 全部转发给 Toonflow。"""

    @app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                   include_in_schema=False)
    async def api_fallback(path: str, request: Request) -> Response:
        url = f"{TOON_BASE}/api/{path}"
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP}
        headers["host"] = request.headers.get("host", "127.0.0.1:8100")
        _ensure_origin(headers, request)
        body = await request.body()
        client = httpx.AsyncClient(timeout=None, follow_redirects=False)
        req = client.build_request(request.method, url, params=request.query_params,
                                   headers=headers, content=body)
        upstream = await client.send(req, stream=True)
        ctype = upstream.headers.get("content-type", "")
        if "event-stream" in ctype:
            resp_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in HOP}
            return StreamingResponse(upstream.aiter_raw(), status_code=upstream.status_code,
                                     headers=resp_headers, background=upstream.aclose)
        raw = await upstream.aread()
        headers_out = {k: v for k, v in upstream.headers.items() if k.lower() not in HOP}
        status = upstream.status_code
        await upstream.aclose()
        await client.aclose()
        if status == 404 and not path.startswith(("connection/", "assets/", "mobileLink/")):
            # 云端页面里仍有写死的 /api/...：Toonflow 未命中时回落到号码池。
            # connection/assets/mobileLink 是 Toonflow 自己的命名空间，404 必须原样返回，
            # 否则前端会把「不支持设备互联」误判成服务端 500，素材库请求也会被错误改写。
            pool = httpx.AsyncClient(timeout=None)
            try:
                r2 = await pool.request(request.method, f"http://127.0.0.1:8012/api/{path}",
                                        params=request.query_params, content=body,
                                        headers={k: v for k, v in headers.items() if k != "host"})
                return Response(r2.content, status_code=r2.status_code,
                                headers={k: v for k, v in r2.headers.items() if k.lower() not in HOP})
            finally:
                await pool.aclose()
        return Response(raw, status_code=status, headers=headers_out)

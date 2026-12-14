"""Comprehensive tests for KilatPy (HasAPI v0.2.0)."""

import asyncio
import gzip
from pathlib import Path
import httpx
import pytest

from kilatpy import (
    KilatPy,
    HasAPI,
    RouteGroup,
    FastRequest,
    FastHTMLResponse,
    FastTextResponse,
    FastRedirectResponse,
    FastSSEResponse,
    HTTPException,
    recover,
    request_id,
    cors,
    logger,
    rate_limit,
    timeout,
    compress,
    serve_static,
)


def make_client(app: HasAPI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


async def test_static_dynamic_wildcard_and_all_routes():
    app = KilatPy(docs=False)

    @app.get("/")
    async def root():
        return "Hi"

    @app.get("/json")
    async def json_ep():
        return {"message": "Hello, World!"}

    @app.get("/users/:id")
    async def user_colon(request: FastRequest):
        return {"id": request.param("id"), "q": request.query("name")}

    @app.get("/items/[item_id]")
    async def item_bracket(request: FastRequest):
        return {"item_id": request.param("item_id")}

    @app.get("/files/*filepath")
    async def files_wild(request: FastRequest):
        return {"filepath": request.param("filepath")}

    @app.all("/any")
    async def any_method(request: FastRequest):
        return {"method": request.method}

    @app.post("/echo")
    async def echo(request: FastRequest):
        return await request.json()

    async with make_client(app) as client:
        r = await client.get("/")
        assert r.status_code == 200
        assert r.text == "Hi"

        r = await client.get("/json")
        assert r.json() == {"message": "Hello, World!"}

        r = await client.get("/users/42?name=kilat")
        assert r.json() == {"id": "42", "q": "kilat"}

        r = await client.get("/items/abc")
        assert r.json() == {"item_id": "abc"}

        r = await client.get("/files/a/b/c.txt")
        assert r.json() == {"filepath": "a/b/c.txt"}

        for m in ("GET", "POST", "PUT", "DELETE", "PATCH"):
            r = await client.request(m, "/any")
            assert r.status_code == 200
            assert r.json() == {"method": m}

        r = await client.post("/echo", json={"hello": "world"})
        assert r.json() == {"hello": "world"}


async def test_route_groups_and_include_router():
    app = KilatPy(docs=False)

    v1 = app.group("/api/v1")

    @v1.get("/ping")
    async def ping():
        return {"pong": True}

    admin = RouteGroup("/admin")

    @admin.get("/stats")
    async def stats():
        return {"ok": True}

    app.include_router(admin, prefix="/internal")

    async with make_client(app) as client:
        assert (await client.get("/api/v1/ping")).json() == {"pong": True}
        assert (await client.get("/internal/admin/stats")).json() == {"ok": True}


async def test_production_middlewares_and_streaming():
    logs = []
    app = KilatPy(docs=False, max_body_bytes=64)
    app.use(recover(log_error=False))
    app.use(request_id())
    app.use(cors(allow_origins=["https://allowed.test"], allow_credentials=True))
    app.use(logger(sink=logs.append))
    app.use(rate_limit(max_requests=4, window_seconds=10.0))
    app.use(compress(min_bytes=16))
    app.use(serve_static(root=Path(__file__).parent, prefix="/static"))

    @app.get("/big")
    async def big():
        return {"data": "hello kilatpy " * 20}

    @app.get("/boom")
    async def boom():
        raise RuntimeError("kaboom")

    @app.get("/http-err")
    async def http_err():
        raise HTTPException(status_code=403, detail="forbidden")

    @app.get("/cookie")
    async def read_cookie(request: FastRequest):
        return {"sid": request.cookie("sid")}

    @app.get("/redirect")
    async def redir():
        return FastRedirectResponse("https://example.com/", status=302)

    @app.get("/sse")
    async def sse():
        async def gen():
            yield "event: token\ndata: hello\n\n"
            yield "data: world\n\n"

        return FastSSEResponse(gen())

    @app.post("/upload")
    async def upload(request: FastRequest):
        return {"len": len(await request.body())}

    async with make_client(app) as client:
        # 1. Compress + RequestID + CORS + Logger
        r1 = await client.get(
            "/big",
            headers={"Accept-Encoding": "gzip", "Origin": "https://allowed.test"},
        )
        assert r1.status_code == 200
        assert r1.headers.get("x-request-id")
        assert r1.headers.get("access-control-allow-origin") == "https://allowed.test"
        assert r1.headers.get("content-encoding") == "gzip"
        assert r1.json()["data"].startswith("hello kilatpy")
        assert len(logs) >= 1

        # 2. Recover from unhandled exception
        r2 = await client.get("/boom")
        assert r2.status_code == 500
        assert r2.json()["detail"] == "kaboom"

        # 3. HTTPException
        r3 = await client.get("/http-err")
        assert r3.status_code == 403
        assert r3.json()["detail"] == "forbidden"

        # 4. Cookie
        r4 = await client.get("/cookie", headers={"Cookie": "sid=xyz999"})
        assert r4.json() == {"sid": "xyz999"}

        # 5. Rate limit triggered on 5th request
        r5 = await client.get("/cookie")
        assert r5.status_code == 429

    # Test timeout, SSE, redirect, body limit, and static file serving on fresh app
    app2 = KilatPy(docs=False, max_body_bytes=32)
    app2.use(timeout(seconds=0.05))
    app2.use(serve_static(root=Path(__file__).parent, prefix="/static"))

    @app2.get("/slow")
    async def slow():
        await asyncio.sleep(0.2)
        return {"ok": True}

    @app2.get("/sse")
    async def sse2():
        async def gen():
            yield "data: ping\n\n"

        return FastSSEResponse(gen())

    @app2.post("/upload")
    async def upload2(request: FastRequest):
        return {"len": len(await request.body())}

    async with make_client(app2) as client:
        assert (await client.get("/slow")).status_code == 504

        r_sse = await client.get("/sse")
        assert "text/event-stream" in r_sse.headers["content-type"]
        assert "data: ping" in r_sse.text

        # Max body limit -> 413
        r_big = await client.post("/upload", content=b"x" * 100)
        assert r_big.status_code == 413

        # Static file served & path traversal blocked
        r_static = await client.get("/static/test_kilatpy.py")
        assert r_static.status_code == 200
        assert "KilatPy" in r_static.text

        r_trav = await client.get("/static/..%2fpyproject.toml")
        assert r_trav.status_code == 403

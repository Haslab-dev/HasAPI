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


async def test_extended_parity_middlewares_and_pydantic_bind():
    import base64
    from pydantic import BaseModel
    from kilatpy import (
        basic_auth,
        bearer_auth,
        secure_headers,
        etag,
        cache,
        healthcheck,
        timing,
    )

    class ItemIn(BaseModel):
        name: str
        qty: int

    app = KilatPy(docs=False)
    app.use(secure_headers())
    app.use(timing())
    app.use(healthcheck())
    app.use(etag(weak=True))

    hits = 0
    app.use(cache(ttl_seconds=10.0))

    @app.get("/cached")
    async def cached():
        nonlocal hits
        hits += 1
        return {"hits": hits}

    @app.post("/items")
    async def create_item(request: FastRequest):
        item = await request.bind_model(ItemIn)
        return {"name": item.name, "qty": item.qty}

    async with make_client(app) as client:
        # Healthcheck + secure_headers + timing
        r_live = await client.get("/livez")
        assert r_live.status_code == 200
        assert r_live.headers["x-frame-options"] == "SAMEORIGIN"
        assert "total;dur=" in r_live.headers["server-timing"]

        # Cache + ETag 200 -> 304
        c1 = await client.get("/cached")
        assert c1.status_code == 200
        assert c1.headers["x-cache"] == "MISS"
        tag = c1.headers["etag"]
        assert tag.startswith('W/"')

        c2 = await client.get("/cached")
        assert c2.headers["x-cache"] == "HIT"
        assert hits == 1

        c3 = await client.get("/cached", headers={"If-None-Match": tag})
        assert c3.status_code == 304

        # Pydantic v2 bind_model valid & invalid (422)
        ok = await client.post("/items", json={"name": "gpu", "qty": 4})
        assert ok.status_code == 200
        assert ok.json() == {"name": "gpu", "qty": 4}

        bad = await client.post("/items", json={"name": "gpu", "qty": "not-an-int"})
        assert bad.status_code == 422

    # Auth middlewares
    auth_app = KilatPy(docs=False)
    auth_app.use(basic_auth(users={"admin": "pw"}))

    @auth_app.get("/me")
    async def me(request: FastRequest):
        return {"user": request.state["username"]}

    async with make_client(auth_app) as client:
        assert (await client.get("/me")).status_code == 401
        tok = base64.b64encode(b"admin:pw").decode()
        r = await client.get("/me", headers={"Authorization": f"Basic {tok}"})
        assert r.status_code == 200
        assert r.json() == {"user": "admin"}

    bearer_app = KilatPy(docs=False)
    bearer_app.use(bearer_auth(token="k-999"))

    @bearer_app.get("/ok")
    async def ok_ep():
        return {"ok": True}

    async with make_client(bearer_app) as client:
        assert (await client.get("/ok")).status_code == 401
        assert (await client.get("/ok", headers={"Authorization": "Bearer k-999"})).status_code == 200

    # RFC 7807 ProblemResponse + CSRF + Prometheus /metrics
    from kilatpy import FastProblemResponse, csrf, metrics

    p_app = KilatPy(docs=False)
    p_app.use(metrics())
    p_app.use(csrf("https://trusted.test"))

    @p_app.get("/problem")
    async def prob():
        return FastProblemResponse(422, "Validation Error", "email required", instance="/problem")

    @p_app.post("/mutate")
    async def mutate():
        return {"ok": True}

    async with make_client(p_app) as client:
        rp = await client.get("/problem")
        assert rp.status_code == 422
        assert "application/problem+json" in rp.headers["content-type"]
        assert rp.json()["detail"] == "email required"

        assert (await client.post("/mutate")).status_code == 403
        assert (await client.post("/mutate", headers={"Origin": "https://trusted.test"})).status_code == 200

        rm = await client.get("/metrics")
        assert rm.status_code == 200
        assert "kilat_http_requests_total" in rm.text


async def test_v020_polyglot_resilience_zstd_and_range(tmp_path):
    from kilatpy import (
        trace_context,
        structured_logger,
        idempotency,
        concurrency_limiter,
        CircuitBreaker,
        deprecation,
        FastProblemResponse,
    )

    logs = []
    cb = CircuitBreaker(failure_threshold=2, reset_timeout_seconds=0.04)
    (tmp_path / "data.txt").write_bytes(b"0123456789abcdef")

    app = KilatPy(docs=False)
    app.use(trace_context())
    app.use(structured_logger(sink=logs.append))
    app.use(concurrency_limiter(max_in_flight=10, retry_after_seconds=2))
    app.use(idempotency())
    app.use(deprecation("Fri, 01 Jan 2027 00:00:00 GMT", "/v2/new"))
    app.use(compress(min_bytes=16))
    app.use(serve_static(root=tmp_path, prefix="/files"))

    order_hits = 0

    @app.post("/orders")
    async def create_order():
        nonlocal order_hits
        order_hits += 1
        return {"order": order_hits}

    @app.get("/big")
    async def big():
        return {"data": "kilatpy zstd compression " * 10}

    async with make_client(app) as client:
        # 1. W3C Trace Context + PII-redacted JSON log + RFC 8594 + Zstd compression
        r = await client.get(
            "/big",
            headers={
                "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
                "Authorization": "Bearer secret-py-token",
                "Accept-Encoding": "zstd",
            },
        )
        assert r.status_code == 200
        assert r.headers["traceparent"].startswith("00-4bf92f3577b34da6a3ce929d0e0e4736-")
        assert r.headers["deprecation"] == "true"
        assert "2027" in r.headers["sunset"]
        assert r.headers["content-encoding"] == "zstd"
        assert "secret-py-token" not in logs[0]
        assert "[REDACTED]" in logs[0]

        # 2. Idempotency replay
        ro1 = await client.post("/orders", headers={"Idempotency-Key": "ord-9"})
        ro2 = await client.post("/orders", headers={"Idempotency-Key": "ord-9"})
        assert ro1.status_code == 200 and ro2.headers.get("idempotency-replayed") == "true"
        assert order_hits == 1

        # 3. Byte-Range 206 Partial Content
        rr = await client.get("/files/data.txt", headers={"Range": "bytes=0-3"})
        assert rr.status_code == 206
        assert rr.headers["content-range"] == "bytes 0-3/16"
        assert rr.content == b"0123"

    # 4. Circuit Breaker
    cb_app = KilatPy(docs=False)
    cb_app.use(cb.middleware())
    fail = True

    @cb_app.get("/up")
    async def up():
        if fail:
            return FastProblemResponse(502, "Bad Gateway", "down")
        return {"ok": True}

    async with make_client(cb_app) as client:
        await client.get("/up")
        await client.get("/up")
        assert (await client.get("/up")).status_code == 503
        await asyncio.sleep(0.05)
        fail = False
        assert (await client.get("/up")).status_code == 200

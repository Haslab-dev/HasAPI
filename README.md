# KilatPy — Native-Accelerated Python Web API, AI & IoT Framework

[![Python](https://img.shields.io/badge/Python-3.10--3.14-blue.svg)](https://python.org)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Version](https://img.shields.io/badge/Version-0.6.0-red.svg)](https://github.com/Haslab-dev/KilatPy/releases)
[![Docs](https://img.shields.io/badge/Docs-GitHub%20Pages-black.svg)](https://haslab-dev.github.io/KilatPy/)

**KilatPy** (`hasapi`) is a native-accelerated Python web, AI, and IoT edge framework powered by **Granian RSGI** (Rust Hyper + Tokio), `orjson`, and **Pydantic v2** — delivering 70K+ req/s with built-in production resilience, LLM/RAG primitives, and an opt-in pure-stdlib IoT protocol suite.

📖 **Documentation:** [https://haslab-dev.github.io/KilatPy/](https://haslab-dev.github.io/KilatPy/)

## 🎯 Highlights

- **🚀 Granian RSGI Transport** — Native `__rsgi__` implementation skipping ASGI dictionary allocations, plus full ASGI 3.0 (`__call__`) compatibility for Uvicorn and `httpx.ASGITransport`.
- **🧬 Pydantic v2 Typed Binding** — Zero-overhead lazy request parsing with `request.bind_model(...)` backed by Rust `pydantic-core`, plus RFC 9457 `FastProblemResponse`.
- **🛡️ Production & Resilience Stack** — Built-in `recover()`, `request_id()`, `cors()`, `secure_headers()`, `csrf()`, `metrics()`, `compress()` (Zstd/Gzip/Deflate), `rate_limit()`, `timeout()`, `trace_context()`, `structured_logger()`, `idempotency()`, `concurrency_limiter()`, and `CircuitBreaker`.
- **📡 IoT Protocol Suite (`hasapi.iot`)** — Pure-stdlib embedded MQTT v3.1.1 broker (`MqttBroker` over `asyncio`), CoAP over UDP (`CoapRouter`), RFC 8949 CBOR (`cbor_encode`/`cbor_decode`), device `ShadowStore`, and OTA firmware routes (`register_ota_routes` with `206 Partial Content`).
- **🤖 AI-Native Layer** — Built-in LLM clients, RAG pipelines, embeddings, in-memory/FAISS vector stores, WebSockets, and `FastSSEResponse` token streaming.

## 📦 Installation

```bash
# Core framework
pip install kilatpy

# With AI & Vector extras
pip install "kilatpy[ai,vector]"

# Or with uv
uv add kilatpy
```

## 🏁 Quick Start

```python
from pydantic import BaseModel
from kilatpy import KilatPy, FastRequest, cors, request_id, secure_headers, metrics

app = KilatPy(title="KilatPy API")
app.use(request_id())
app.use(secure_headers())
app.use(cors())
app.use(metrics())

class CreateItem(BaseModel):
    name: str
    qty: int

@app.get("/")
async def root():
    return {"message": "Hello from KilatPy!"}

@app.post("/items")
async def create_item(request: FastRequest):
    item = await request.bind_model(CreateItem)
    return {"created": item.model_dump()}
```

Run with Granian RSGI:

```bash
granian --interface rsgi --workers 4 --host 127.0.0.1 --port 8000 app:app
```

## 📡 IoT Protocol Suite (`hasapi.iot`)

```python
from kilatpy import KilatPy, FastSSEResponse
from hasapi.iot import (
    MqttBroker,
    CoapRouter,
    ShadowStore,
    cbor_encode,
    cbor_decode,
    register_ota_routes,
)

app = KilatPy(title="KilatPy IoT Gateway")
broker = MqttBroker()
coap = CoapRouter()
shadows = ShadowStore(broker=broker)

@broker.handle("sensors/+/telemetry")
async def on_telemetry(topic: str, payload: bytes, client_id: str):
    device_id = topic.split("/")[1]
    shadows.update_reported(device_id, cbor_decode(payload))

@coap.get("/ping")
async def coap_ping(req):
    return cbor_encode({"ok": True})

@app.get("/events/iot")
async def iot_sse():
    return FastSSEResponse(broker.sse_bridge("sensors/#"))

register_ota_routes(app, prefix="/ota", firmware_dir="./firmware")
# Start in lifespan: await broker.start("0.0.0.0", 1883); await coap.start("0.0.0.0", 5683)
```

## 🛡️ Resilience & Observability

```python
from kilatpy import (
    KilatPy,
    recover,
    compress,
    csrf,
    trace_context,
    structured_logger,
    idempotency,
    concurrency_limiter,
    CircuitBreaker,
)

app = KilatPy(max_body_bytes=4 * 1024 * 1024)
app.use(recover())
app.use(trace_context())
app.use(structured_logger())
app.use(compress())  # Zstd / Gzip / Deflate
app.use(csrf())
app.use(idempotency())
app.use(concurrency_limiter(max_concurrent=256))

upstream_cb = CircuitBreaker(failure_threshold=5, recovery_timeout=30.0)
```

## ⚡ v0.4.0 Production, AI & Edge Security

- **🗄️ `hasapi.store`** — Pluggable key-value `Store` interface with TTL-backed `MemoryStore` (`get`, `set`, `delete`, `incr`, `exists`).
- **⚙️ `hasapi.jobs`** — Async `JobQueue` with retries & dead-letter queue (`dlq`), `CronScheduler` (`every` / `schedule` 5-field cron), and HMAC-SHA256 `webhook_verifier()` middleware.
- **🤖 `hasapi.mcp`** — Built-in Model Context Protocol `McpServer` (`@mcp.tool()`, `@mcp.resource()`, `@mcp.prompt()`, `mcp.mount(app, "/mcp")`) over JSON-RPC 2.0 + SSE.
- **🔐 MQTT-WS + mTLS** — Embedded MQTT-over-WebSockets via `broker.start_ws(..., ssl_context=create_mtls_context(...))` and HTTP client-cert enforcement with `mtls_auth()`.
- **📡 CBOR-RPC** — Lightweight `CborRpcServer` (`rpc.mount(app, "/rpc")`) and async `CborRpcClient` over `application/cbor`.

```python
from kilatpy import KilatPy
from hasapi.store import MemoryStore
from hasapi.jobs import JobQueue, CronScheduler, webhook_verifier
from hasapi.mcp import McpServer
from hasapi.iot import MqttBroker, create_mtls_context, mtls_auth, CborRpcServer, CborRpcClient

app = KilatPy(title="KilatPy v0.4.0")
store = MemoryStore()
queue = JobQueue(concurrency=4)
cron = CronScheduler()
mcp = McpServer()
rpc = CborRpcServer()

@mcp.tool()
async def ping(node: str) -> dict:
    return {"pong": node}

mcp.mount(app, path="/mcp")
rpc.mount(app, path="/rpc")
```

## ⚡ v0.5.0 Full-Stack Suite (KilatDB, OAuth2/RBAC, Storage, Rooms)

- **🗃️ `hasapi.db`** — Async-friendly `sqlite3` `KilatDB` with `QueryBuilder`, `Migrator`, `SqliteStore`, and Pydantic model row mapping (`fetch_all(..., model=...)`).
- **🔑 `hasapi.auth_suite`** — `OAuth2Client`, `generate_pkce()`, `JWKSVerifier`, `require_role()` / `require_permission()` RBAC guards, and `RefreshTokenManager` with reuse detection.
- **📦 `hasapi.storage`** — Unified `ObjectStorage` abstraction with `LocalStorage` and pure-stdlib AWS SigV4 `S3Storage`.
- **💬 `hasapi.rooms`** — `RoomHub` for WebSocket room join/leave, broadcasting, presence tracking, and direct messaging.

```python
from hasapi.db import KilatDB, QueryBuilder, Migrator, SqliteStore
from hasapi.auth_suite import OAuth2Client, generate_pkce, JWKSVerifier, require_role, RefreshTokenManager
from hasapi.storage import LocalStorage, S3Storage
from hasapi.rooms import RoomHub

db = KilatDB("sqlite:///app.db")
hub = RoomHub()
storage = LocalStorage("./uploads")
```

## ⚡ v0.6.0 Laravel-Style Routing & KilatView

- **🧭 Laravel-Style Routing** — Named routes (`name=...`, `app.url()`), HMAC-SHA256 `app.signed_url()` + `signed()` middleware, fluent regex constraints (`.where_number()`), optional params (`/{id?}`), `app.resource()` / `app.api_resource()`, `app.domain()` subdomain groups, `method_override()`, and `bind_model()` route-model binding.
- **🎨 `hasapi.view` (`KilatView`)** — Zero-dependency Blade-style templating engine with AST caching, auto-XSS escaping, layouts (`@extends`/`@section`), and `app.render()` / `request.render()`.

```python
from kilatpy import KilatPy, FastRequest, method_override, signed
from hasapi.db import KilatDB, bind_model
from hasapi.view import KilatView

app = KilatPy(title="KilatPy v0.6.0")
app.set_signing_secret("super-secret")
app.set_view_engine(KilatView("./views"))
app.use(method_override())

@app.get("/posts/{id?}", name="posts.show").where_number("id")
async def show_post(request: FastRequest):
    return request.render("posts/show", {"id": request.param("id", "latest")})

@app.get("/invite", name="invite.accept", middlewares=[signed("super-secret")])
async def accept_invite(request: FastRequest):
    return {"invited": True}

url = app.signed_url("invite.accept", expires_in=900)
```

## 📄 License

MIT License — See [LICENSE](LICENSE).

# Changelog — KilatPy

## [0.6.0] - 2026-12-16

### Added
- **Laravel-Style Web Routing (`hasapi.laravel_routing`, `bind_model` in `hasapi.db`)**:
  - Named routes (`name="..."` / `.name()`), `.where_number()`, `.where_alpha()`, `.where_uuid()`, `.where_in()`, `.where()`, `app.url()`, `app.signed_url()`, `signed()` middleware (`403` RFC 7807).
  - Boot-time optional params (`{id?}` / `:id?`), `app.resource()` (7 routes) / `app.api_resource()` (5 routes), `app.domain()`, `method_override()`, `app.redirect()`, `app.view()`, `app.routes()`, and `bind_model()`.
- **`KilatView` Templating Engine (`hasapi.view`)**:
  - Pluggable `ViewEngine` ABC + `app.set_view_engine()` + `app.render()` / `request.render()`.
  - Zero-dep Lexer/AST/Renderer supporting `{{ expr }}` (auto-XSS + `??`), `{!! expr !!}`, `@if/@elseif/@else/@endif`, `@for/@empty/@endfor` (`loop.index`/`first`/`last`), `@extends/@section/@endsection/@yield/@include`, `{{-- --}}`, `route()`, `signed_route()`, `csrf_field()`, `method_field()`, circular `@extends` detection, path traversal guard, and dev reload.

## [0.5.0] - 2026-12-16

### Added
- **`KilatDB` (`hasapi.db`)**: Async stdlib `sqlite3` `KilatDB` + multi-dialect `QueryBuilder` (`sqlite`, `postgres`, `mysql`, cursor pagination, soft delete, Pydantic v2 mapping), `tx()` auto-rollback + savepoints, shared `Migrator` (`_kilat_migrations`), persistent `SqliteStore`, and slow-query hook.
- **Auth & Identity (`hasapi.auth_suite`)**: `OAuth2Client` + `generate_pkce()`, `JWKSVerifier` (cached via `Store`), RBAC (`require_role`, `require_permission`), and `RefreshTokenManager` with reuse detection.
- **Unified Object Storage (`hasapi.storage`)**: `ObjectStorage` (`LocalStorage` + `S3Storage` with pure-stdlib AWS SigV4 signing & presigned URLs).
- **WebSocket Rooms (`hasapi.rooms`)**: `RoomHub` (`join`, `leave`, `broadcast`, `presence`).
- **Security Hardening**: Hardened CBOR recursion depth & WebSocket frame size guards + adversarial malformed-packet tests.

## [0.4.0] - 2026-12-16

### Added
- **Unified `Store` Interface (`hasapi.store`)**: Async `Store` ABC (`get`, `set`, `delete`, `incr`) + `MemoryStore` with TTL expiration.
- **Background Jobs, Cron & Webhooks (`hasapi.jobs`)**: `JobQueue` (asyncio worker pool, exponential backoff retry, DLQ, graceful shutdown), `CronScheduler` (`every` + 5-field `schedule`), and HMAC-SHA256 `sign_webhook` / `verify_webhook` (anti-replay) / `webhook_verifier` / `deliver_webhook`.
- **Model Context Protocol (`hasapi.mcp`)**: `McpServer` (`@mcp.tool`, `@mcp.resource`, `@mcp.prompt`, `.mount()`) serving JSON-RPC 2.0 `POST` + `GET` SSE.
- **IoT & Edge Security (`hasapi.iot`)**: RFC 6455 MQTT over WebSockets (`broker.start_ws()`, `broker.ws_handler()`) + mTLS (`create_mtls_context()`, `mtls_auth()`).
- **CBOR-RPC (`hasapi.iot`)**: `CborRpcServer` & `CborRpcClient` over `POST application/cbor`.

## [0.3.0] - 2026-12-15

### Added
- **IoT Protocol Suite (`hasapi.iot`)** — pure Python stdlib:
  - **MQTT v3.1.1 Embedded Broker**: `asyncio` TCP server + wire codec (`CONNECT`, `CONNACK`, `PUBLISH` QoS 0/1, `PUBACK`, `SUBSCRIBE`, `SUBACK`, `UNSUBSCRIBE`, `PINGREQ`, `DISCONNECT`), `+`/`#` topic wildcards, Retained Messages, Last Will & Testament (LWT), `on_auth`, `handle()` topic router, and `sse_bridge()`.
  - **CoAP over UDP (RFC 7252)**: `asyncio.DatagramProtocol` `CoapRouter` (`get`, `post`, `put`, `delete` with `:param` matching).
  - **CBOR Codec (RFC 8949)**: Pure Python `cbor_encode` / `cbor_decode`.
  - **IoT Gateway Helpers**: `ShadowStore` (desired/reported/delta with `$things/{id}/shadow/update/delta` MQTT sync) and `register_ota_routes` (`/manifest.json` + Byte-Range `206` firmware downloads).

## [0.2.0] - 2026-12-15

### Added
- **Polyglot Observability**: `trace_context()` (W3C `traceparent`/`tracestate`) and `structured_logger()` with automatic PII redaction (`redact_pii`).
- **Production Resilience**: `idempotency()`, `concurrency_limiter()` (RFC 7807 `503` + `Retry-After`), and `CircuitBreaker`.
- **Modern HTTP**: Native **Zstd** (Python 3.14 stdlib `compression.zstd`), Gzip, and Deflate in `compress()`, RFC 8594 `deprecation()`, and RFC 9110 Byte-Range (`206 Partial Content`) in `serve_static()`.

## [0.1.1] - 2026-12-15

### Added
- **RFC 7807 Problem Details**: `FastProblemResponse` / `ProblemResponse` (`application/problem+json`).
- **Security & Observability**: `csrf()` Origin validation middleware and Prometheus `metrics()` (`/metrics`) middleware.

## [0.1.0] - 2026-12-15

### Added
- **PyPI Package `kilatpy`**: Published as `kilatpy` (with full backwards-compatible `hasapi` module export).
- **Native Rust Acceleration**:
  - Granian 2.8 **RSGI (`__rsgi__`)** native Rust Hyper + Tokio interface (achieving **70K–96K req/s**, **2.65×–5.53× faster than FastAPI**).
  - Native Rust `orjson` JSON serialization and `pydantic-core` v2 validation via `request.bind_model(Model)`.
  - Full ASGI 3.0 (`__call__`) compatibility for Uvicorn and `httpx.ASGITransport`.
- **Segment Radix/Trie Router**: O(1) per-method static map + dynamic trie (`:param`, `[param]`, `{param}`, `*filepath`, `{*filepath}`, `ALL`, `RouteGroup`, `include_router`).
- **Production Middlewares**: `recover`, `request_id`, `cors`, `logger`, `rate_limit`, `timeout`, `compress`, `serve_static`, `basic_auth`, `bearer_auth`, `secure_headers`, `etag`, `cache`, `healthcheck`, `timing`, plus `max_body_bytes` (413).
- **Documentation Site**: GitHub Pages landing page, installation guide, API reference, tutorial, and examples.

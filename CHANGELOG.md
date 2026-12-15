# Changelog — KilatPy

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

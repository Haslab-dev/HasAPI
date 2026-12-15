"""
KilatPy / HasAPI Production Middlewares:
- recover: Panic/exception recovery with structured JSON errors
- request_id: X-Request-ID propagation/generation
- cors: Pre-computed CORS headers + OPTIONS preflight
- logger: Structured HTTP request logger with latency
- rate_limit: Fixed-window in-memory rate limiter
- timeout: Async request timeout (504 Gateway Timeout)
- compress: Native gzip compression
- serve_static: Static file serving with strict path-traversal protection
"""

from __future__ import annotations
import asyncio
import gzip
import mimetypes
import os
import time
import uuid
from pathlib import Path
from typing import Callable, Optional, Sequence, Union
from urllib.parse import unquote

from ..core.request import FastRequest
from ..core.response import FastResponse, FastJSONResponse
from ..exceptions import HTTPException


def recover(
    log_error: bool = True,
    on_error: Optional[Callable[[Exception], None]] = None,
) -> Callable:
    """Catch unhandled exceptions and return structured 500 JSON response."""

    async def middleware(request: FastRequest, call_next: Callable):
        try:
            return await call_next(request)
        except HTTPException as exc:
            return FastJSONResponse({"detail": exc.detail}, status=exc.status_code)
        except Exception as exc:
            if on_error:
                on_error(exc)
            elif log_error:
                print(f"[KilatPy Recover] {type(exc).__name__}: {exc}")
            return FastJSONResponse(
                {"error": "Internal Server Error", "detail": str(exc)},
                status=500,
            )

    return middleware


def request_id(
    header_name: str = "X-Request-ID",
    generator: Optional[Callable[[], str]] = None,
) -> Callable:
    """Propagate or generate a unique X-Request-ID header."""
    gen = generator or (lambda: str(uuid.uuid4()))

    async def middleware(request: FastRequest, call_next: Callable):
        rid = request.get_header(header_name) or gen()
        request.state["request_id"] = rid
        res = await call_next(request)
        if hasattr(res, "headers") and isinstance(res.headers, dict):
            res.headers[header_name] = rid
        return res

    return middleware


def cors(
    allow_origins: Union[str, Sequence[str]] = "*",
    allow_methods: Sequence[str] = ("GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"),
    allow_headers: Sequence[str] = ("Content-Type", "Authorization"),
    expose_headers: Optional[Sequence[str]] = None,
    allow_credentials: bool = False,
    max_age: int = 86400,
) -> Callable:
    """Pre-computed CORS middleware with OPTIONS preflight handling."""
    methods_str = ", ".join(allow_methods)
    headers_str = ", ".join(allow_headers)
    expose_str = ", ".join(expose_headers) if expose_headers else None
    max_age_str = str(max_age)
    origins_set = set(allow_origins) if not isinstance(allow_origins, str) else None

    def resolve_origin(req_origin: Optional[str]) -> Optional[str]:
        if allow_origins == "*":
            return "*"
        if isinstance(allow_origins, str):
            return allow_origins
        if origins_set and req_origin in origins_set:
            return req_origin
        return None

    async def middleware(request: FastRequest, call_next: Callable):
        origin = resolve_origin(request.get_header("origin"))
        if request.method == "OPTIONS":
            hdrs = {
                "Access-Control-Allow-Methods": methods_str,
                "Access-Control-Allow-Headers": headers_str,
                "Access-Control-Max-Age": max_age_str,
            }
            if origin:
                hdrs["Access-Control-Allow-Origin"] = origin
            if allow_credentials:
                hdrs["Access-Control-Allow-Credentials"] = "true"
            return FastResponse(b"", status=204, headers=hdrs, content_type="text/plain")

        res = await call_next(request)
        if hasattr(res, "headers") and isinstance(res.headers, dict):
            if origin:
                res.headers["Access-Control-Allow-Origin"] = origin
            res.headers["Access-Control-Allow-Methods"] = methods_str
            res.headers["Access-Control-Allow-Headers"] = headers_str
            if expose_str:
                res.headers["Access-Control-Expose-Headers"] = expose_str
            if allow_credentials:
                res.headers["Access-Control-Allow-Credentials"] = "true"
        return res

    return middleware


def logger(sink: Optional[Callable[[str], None]] = None) -> Callable:
    """Structured HTTP request logger with latency in milliseconds."""
    log_fn = sink or print

    async def middleware(request: FastRequest, call_next: Callable):
        start = time.perf_counter()
        res = await call_next(request)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        status = getattr(res, "status", 200)
        log_fn(f"[KilatPy] {request.method} {request.path} {status} {elapsed_ms:.2f}ms")
        return res

    return middleware


def rate_limit(
    max_requests: int = 100,
    window_seconds: float = 60.0,
    key_func: Optional[Callable[[FastRequest], str]] = None,
) -> Callable:
    """Fixed-window in-memory rate limiter."""
    buckets: dict[str, list] = {}

    def default_key(req: FastRequest) -> str:
        fwd = req.get_header("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()
        if req.client:
            return str(req.client[0])
        return "global"

    get_key = key_func or default_key

    async def middleware(request: FastRequest, call_next: Callable):
        key = get_key(request)
        now = time.monotonic()
        entry = buckets.get(key)
        if entry is None or now >= entry[1]:
            entry = [0, now + window_seconds]
            buckets[key] = entry

        entry[0] += 1
        remaining = max(0, max_requests - entry[0])

        if entry[0] > max_requests:
            retry_after = max(1, int(entry[1] - now))
            return FastJSONResponse(
                {"error": "Too Many Requests"},
                status=429,
                headers={
                    "X-RateLimit-Limit": str(max_requests),
                    "X-RateLimit-Remaining": "0",
                    "Retry-After": str(retry_after),
                },
            )

        res = await call_next(request)
        if hasattr(res, "headers") and isinstance(res.headers, dict):
            res.headers["X-RateLimit-Limit"] = str(max_requests)
            res.headers["X-RateLimit-Remaining"] = str(remaining)
        return res

    return middleware


def timeout(seconds: float = 5.0) -> Callable:
    """Abort requests exceeding `seconds` with 504 Gateway Timeout."""

    async def middleware(request: FastRequest, call_next: Callable):
        try:
            return await asyncio.wait_for(call_next(request), timeout=seconds)
        except asyncio.TimeoutError:
            return FastJSONResponse({"error": "Gateway Timeout"}, status=504)

    return middleware


def compress(min_bytes: int = 256, level: int = 6) -> Callable:
    """Multi-encoding compression (Zstd on Python 3.14+, Gzip, Deflate)."""
    import zlib
    try:
        from compression import zstd as _zstd  # Python 3.14+ stdlib
    except ImportError:
        _zstd = None

    async def middleware(request: FastRequest, call_next: Callable):
        res = await call_next(request)
        if not isinstance(res, FastResponse):
            return res
        ae = (request.get_header("accept-encoding", "") or "").lower()
        if any(k.lower() == "content-encoding" for k in res.headers):
            return res
        if len(res.body) < min_bytes:
            return res

        if "zstd" in ae and _zstd is not None:
            res.body = _zstd.compress(res.body)
            res.headers["Content-Encoding"] = "zstd"
            res.headers["Vary"] = "Accept-Encoding"
        elif "gzip" in ae:
            res.body = gzip.compress(res.body, compresslevel=level)
            res.headers["Content-Encoding"] = "gzip"
            res.headers["Vary"] = "Accept-Encoding"
        elif "deflate" in ae:
            res.body = zlib.compress(res.body, level=level)
            res.headers["Content-Encoding"] = "deflate"
            res.headers["Vary"] = "Accept-Encoding"
        return res

    return middleware


def serve_static(
    root: Union[str, os.PathLike],
    prefix: str = "/static",
    index: str = "index.html",
) -> Callable:
    """Serve static files with strict path-traversal protection."""
    root_path = Path(root).resolve()
    clean_prefix = prefix.rstrip("/")

    async def middleware(request: FastRequest, call_next: Callable):
        if request.method not in ("GET", "HEAD"):
            return await call_next(request)

        req_path = request.path
        if clean_prefix and not (
            req_path == clean_prefix or req_path.startswith(clean_prefix + "/")
        ):
            return await call_next(request)

        rel = req_path[len(clean_prefix) :] if clean_prefix else req_path
        rel = unquote(rel)

        if "\x00" in rel or ".." in rel.split("/"):
            return FastJSONResponse({"error": "Forbidden"}, status=403)

        rel_clean = rel.lstrip("/") or index
        target = (root_path / rel_clean).resolve()

        try:
            target.relative_to(root_path)
        except ValueError:
            return FastJSONResponse({"error": "Forbidden"}, status=403)

        if target.is_file():
            data = target.read_bytes()
            ctype, _ = mimetypes.guess_type(str(target))
            ct = ctype or "application/octet-stream"
            rng = request.get_header("range")
            if rng and rng.startswith("bytes=") and "-" in rng[6:]:
                total = len(data)
                s_str, e_str = rng[6:].split("-", 1)
                try:
                    start = int(s_str)
                    end = int(e_str) if e_str else total - 1
                except ValueError:
                    start, end = -1, -1
                if start < 0 or start >= total or end < start:
                    return FastResponse(
                        b"",
                        status=416,
                        headers={"Content-Range": f"bytes */{total}"},
                        content_type=ct,
                    )
                end = min(end, total - 1)
                return FastResponse(
                    body=b"" if request.method == "HEAD" else data[start : end + 1],
                    status=206,
                    headers={
                        "Accept-Ranges": "bytes",
                        "Content-Range": f"bytes {start}-{end}/{total}",
                    },
                    content_type=ct,
                )
            return FastResponse(
                body=b"" if request.method == "HEAD" else data,
                status=200,
                headers={"Accept-Ranges": "bytes"},
                content_type=ct,
            )

        return await call_next(request)

    return middleware


def basic_auth(
    users: Optional[dict[str, str]] = None,
    realm: str = "Restricted",
    verify: Optional[Callable[[str, str], bool]] = None,
) -> Callable:
    """HTTP Basic Authentication middleware with constant-time comparison."""
    import base64
    import hmac

    users_map = users or {}

    async def middleware(request: FastRequest, call_next: Callable):
        auth = request.get_header("authorization", "") or ""
        if auth.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth[6:]).decode("utf-8")
                if ":" in decoded:
                    user, pwd = decoded.split(":", 1)
                    ok = (
                        verify(user, pwd)
                        if verify
                        else (user in users_map and hmac.compare_digest(users_map[user], pwd))
                    )
                    if ok:
                        request.state["username"] = user
                        return await call_next(request)
            except Exception:
                pass
        return FastJSONResponse(
            {"error": "Unauthorized"},
            status=401,
            headers={"WWW-Authenticate": f'Basic realm="{realm}"'},
        )

    return middleware


def bearer_auth(
    token: Optional[Union[str, Sequence[str]]] = None,
    verify: Optional[Callable[[str], bool]] = None,
) -> Callable:
    """Bearer token authentication middleware."""
    allowed = {token} if isinstance(token, str) else (set(token) if token else set())

    async def middleware(request: FastRequest, call_next: Callable):
        auth = request.get_header("authorization", "") or ""
        if auth.startswith("Bearer "):
            tok = auth[7:].strip()
            ok = verify(tok) if verify else (tok in allowed)
            if ok:
                request.state["token"] = tok
                return await call_next(request)
        return FastJSONResponse({"error": "Unauthorized"}, status=401)

    return middleware


def secure_headers(
    x_frame_options: str = "SAMEORIGIN",
    referrer_policy: str = "no-referrer",
    hsts_max_age: int = 15552000,
    csp: Optional[str] = None,
) -> Callable:
    """Set standard security headers (Helmet / Hono SecureHeaders parity)."""

    async def middleware(request: FastRequest, call_next: Callable):
        res = await call_next(request)
        if hasattr(res, "headers") and isinstance(res.headers, dict):
            res.headers.setdefault("X-Content-Type-Options", "nosniff")
            res.headers.setdefault("X-Frame-Options", x_frame_options)
            res.headers.setdefault("Referrer-Policy", referrer_policy)
            res.headers.setdefault("X-XSS-Protection", "0")
            if hsts_max_age > 0:
                res.headers.setdefault(
                    "Strict-Transport-Security",
                    f"max-age={hsts_max_age}; includeSubDomains",
                )
            if csp:
                res.headers.setdefault("Content-Security-Policy", csp)
        return res

    return middleware


def etag(weak: bool = False) -> Callable:
    """SHA-256 ETag middleware with 304 Not Modified support."""
    import hashlib

    async def middleware(request: FastRequest, call_next: Callable):
        res = await call_next(request)
        if request.method not in ("GET", "HEAD") or not isinstance(res, FastResponse):
            return res
        digest = hashlib.sha256(res.body).hexdigest()[:16]
        tag = f'W/"{digest}"' if weak else f'"{digest}"'
        res.headers["ETag"] = tag
        if request.get_header("if-none-match") == tag:
            return FastResponse(b"", status=304, headers={"ETag": tag}, content_type=res.content_type)
        return res

    return middleware


def cache(ttl_seconds: float = 60.0) -> Callable:
    """In-memory GET response cache middleware."""
    store: dict[str, tuple[float, int, str, dict[str, str], bytes]] = {}

    async def middleware(request: FastRequest, call_next: Callable):
        if request.method != "GET":
            return await call_next(request)
        key = f"{request.path}?{request.query_string}"
        now = time.monotonic()
        hit = store.get(key)
        if hit and now < hit[0]:
            hdrs = dict(hit[3])
            hdrs["X-Cache"] = "HIT"
            return FastResponse(hit[4], status=hit[1], headers=hdrs, content_type=hit[2])

        res = await call_next(request)
        if isinstance(res, FastResponse) and res.status == 200:
            store[key] = (now + ttl_seconds, res.status, res.content_type, dict(res.headers), res.body)
            res.headers["X-Cache"] = "MISS"
        return res

    return middleware


def healthcheck(liveness: str = "/livez", readiness: str = "/readyz") -> Callable:
    """Kubernetes-style liveness & readiness probe middleware."""

    async def middleware(request: FastRequest, call_next: Callable):
        if request.method == "GET" and request.path in (liveness, readiness):
            return FastResponse(b"ok", status=200, content_type="text/plain; charset=utf-8")
        return await call_next(request)

    return middleware


def timing() -> Callable:
    """Add Server-Timing header with request duration in ms."""

    async def middleware(request: FastRequest, call_next: Callable):
        start = time.perf_counter()
        res = await call_next(request)
        dur = (time.perf_counter() - start) * 1000.0
        if hasattr(res, "headers") and isinstance(res.headers, dict):
            res.headers["Server-Timing"] = f"total;dur={dur:.2f}"
        return res

    return middleware


def csrf(allowed_origins: Union[str, Sequence[str]]) -> Callable:
    """CSRF Origin validation middleware for state-changing HTTP methods."""
    allowed = {allowed_origins} if isinstance(allowed_origins, str) else set(allowed_origins)

    async def middleware(request: FastRequest, call_next: Callable):
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return await call_next(request)
        origin = request.get_header("origin")
        sec_fetch = request.get_header("sec-fetch-site")
        if (origin and origin in allowed) or sec_fetch in ("same-origin", "none"):
            return await call_next(request)
        from ..core.response import FastProblemResponse

        return FastProblemResponse(403, "Forbidden", "CSRF validation failed", instance=request.path)

    return middleware


def metrics(path: str = "/metrics") -> Callable:
    """Prometheus-compatible /metrics middleware exposing request counts and durations."""
    counts: dict[tuple[str, str, int], list] = {}

    async def middleware(request: FastRequest, call_next: Callable):
        if request.method == "GET" and request.path == path:
            lines = [
                "# HELP kilat_http_requests_total Total HTTP requests processed",
                "# TYPE kilat_http_requests_total counter",
            ]
            for (m, p, st), (cnt, _) in counts.items():
                lines.append(f'kilat_http_requests_total{{method="{m}",path="{p}",status="{st}"}} {cnt}')
            lines.append("# HELP kilat_http_request_duration_seconds_sum Total HTTP request duration in seconds")
            lines.append("# TYPE kilat_http_request_duration_seconds_sum counter")
            for (m, p, st), (_, dur) in counts.items():
                lines.append(f'kilat_http_request_duration_seconds_sum{{method="{m}",path="{p}",status="{st}"}} {dur:.6f}')
            return FastResponse(
                ("\n".join(lines) + "\n").encode("utf-8"),
                status=200,
                content_type="text/plain; version=0.0.4; charset=utf-8",
            )

        start = time.perf_counter()
        res = await call_next(request)
        dur = time.perf_counter() - start
        status = getattr(res, "status", 200)
        key = (request.method, request.path, status)
        entry = counts.get(key)
        if entry is None:
            counts[key] = [1, dur]
        else:
            entry[0] += 1
            entry[1] += dur
        return res

    return middleware

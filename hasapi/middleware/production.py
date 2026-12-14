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
    """Gzip response compression when client sends Accept-Encoding: gzip."""

    async def middleware(request: FastRequest, call_next: Callable):
        res = await call_next(request)
        if not isinstance(res, FastResponse):
            return res
        ae = request.get_header("accept-encoding", "") or ""
        if "gzip" not in ae.lower():
            return res
        if any(k.lower() == "content-encoding" for k in res.headers):
            return res
        if len(res.body) < min_bytes:
            return res

        res.body = gzip.compress(res.body, compresslevel=level)
        res.headers["Content-Encoding"] = "gzip"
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
            return FastResponse(
                body=b"" if request.method == "HEAD" else data,
                status=200,
                content_type=ctype or "application/octet-stream",
            )

        return await call_next(request)

    return middleware

"""
KilatPy Polyglot Observability & Resilience Middlewares:
- trace_context: W3C Trace Context (traceparent / tracestate)
- structured_logger: JSON logging with automatic PII redaction
- idempotency: Idempotency-Key replay cache for POST/PUT/PATCH
- concurrency_limiter: Load shedding -> RFC 7807 503 + Retry-After
- CircuitBreaker: 3-state upstream circuit breaker
- deprecation: RFC 8594 Deprecation, Sunset, and successor-version Link headers
"""

from __future__ import annotations
import secrets
import time
from typing import Callable, Optional, Sequence, Dict, Any

import orjson

from ..core.request import FastRequest
from ..core.response import FastResponse, FastProblemResponse

_DEFAULT_SENSITIVE = {
    "authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "password",
    "token",
    "secret",
}


def _is_valid_hex(s: str, length: int) -> bool:
    if len(s) != length or set(s) == {"0"}:
        return False
    return all(c in "0123456789abcdef" for c in s)


def trace_context() -> Callable:
    """Propagate or initiate W3C Trace Context (`traceparent` / `tracestate`)."""

    async def middleware(request: FastRequest, call_next: Callable):
        incoming = (request.get_header("traceparent") or "").strip()
        parts = incoming.split("-")
        if (
            len(parts) == 4
            and parts[0] == "00"
            and _is_valid_hex(parts[1], 32)
            and _is_valid_hex(parts[2], 16)
            and len(parts[3]) == 2
        ):
            trace_id, parent_id, flags = parts[1], parts[2], parts[3]
        else:
            trace_id, parent_id, flags = secrets.token_hex(16), "", "01"

        span_id = secrets.token_hex(8)
        out_tp = f"00-{trace_id}-{span_id}-{flags}"
        request.state["trace_id"] = trace_id
        request.state["span_id"] = span_id
        if parent_id:
            request.state["parent_span_id"] = parent_id
        request.state["traceparent"] = out_tp

        res = await call_next(request)
        if hasattr(res, "headers") and isinstance(res.headers, dict):
            res.headers["traceparent"] = out_tp
            ts = request.get_header("tracestate")
            if ts:
                request.state["tracestate"] = ts
                res.headers["tracestate"] = ts
        return res

    return middleware


def redact_pii(data: Dict[str, str], extra_keys: Sequence[str] = ()) -> Dict[str, str]:
    sensitive = _DEFAULT_SENSITIVE | {k.lower() for k in extra_keys}
    return {
        k: "[REDACTED]" if k.lower() in sensitive else v
        for k, v in data.items()
    }


def structured_logger(
    sink: Optional[Callable[[str], None]] = None,
    sensitive_keys: Sequence[str] = (),
) -> Callable:
    """Single-line JSON structured logger with automatic PII redaction."""
    log_fn = sink or print

    async def middleware(request: FastRequest, call_next: Callable):
        start = time.perf_counter()
        res = await call_next(request)
        dur_ms = round((time.perf_counter() - start) * 1000.0, 2)
        status = getattr(res, "status", 200)

        entry: Dict[str, Any] = {
            "level": "error" if status >= 500 else "info",
            "method": request.method,
            "path": request.path,
            "status": status,
            "duration_ms": dur_ms,
            "headers": redact_pii(request.headers, sensitive_keys),
        }
        if "trace_id" in request.state:
            entry["trace_id"] = request.state["trace_id"]
        if "span_id" in request.state:
            entry["span_id"] = request.state["span_id"]
        if "request_id" in request.state:
            entry["request_id"] = request.state["request_id"]

        log_fn(orjson.dumps(entry).decode("utf-8"))
        return res

    return middleware


def idempotency(ttl_seconds: float = 86400.0, header_name: str = "Idempotency-Key") -> Callable:
    """Replay cached responses for duplicate POST/PUT/PATCH requests with `Idempotency-Key`."""
    store: dict[str, tuple[float, int, str, dict[str, str], bytes]] = {}

    async def middleware(request: FastRequest, call_next: Callable):
        if request.method not in ("POST", "PUT", "PATCH"):
            return await call_next(request)
        key = (request.get_header(header_name) or "").strip()
        if not key:
            return await call_next(request)

        cache_key = f"{request.method}:{request.path}:{key}"
        now = time.monotonic()
        hit = store.get(cache_key)
        if hit and now < hit[0]:
            hdrs = dict(hit[3])
            hdrs["Idempotency-Replayed"] = "true"
            return FastResponse(hit[4], status=hit[1], headers=hdrs, content_type=hit[2])

        res = await call_next(request)
        if isinstance(res, FastResponse):
            store[cache_key] = (
                now + ttl_seconds,
                res.status,
                res.content_type,
                dict(res.headers),
                res.body,
            )
        return res

    return middleware


def concurrency_limiter(max_in_flight: int = 100, retry_after_seconds: int = 1) -> Callable:
    """Load-shedding concurrency limiter returning RFC 7807 503 + Retry-After."""
    in_flight = 0
    retry_str = str(max(1, retry_after_seconds))

    async def middleware(request: FastRequest, call_next: Callable):
        nonlocal in_flight
        if in_flight >= max_in_flight:
            res = FastProblemResponse(
                503,
                "Service Unavailable",
                "Server concurrency limit reached; please retry",
                instance=request.path,
            )
            res.headers["Retry-After"] = retry_str
            return res
        in_flight += 1
        try:
            return await call_next(request)
        finally:
            in_flight -= 1

    return middleware


class CircuitBreaker:
    """3-state circuit breaker for protecting unstable downstream/upstream handlers."""

    def __init__(self, failure_threshold: int = 5, reset_timeout_seconds: float = 30.0) -> None:
        self.failure_threshold = max(1, failure_threshold)
        self.reset_timeout_seconds = reset_timeout_seconds
        self._failures = 0
        self._opened_at: Optional[float] = None

    def middleware(self) -> Callable:
        async def mw(request: FastRequest, call_next: Callable):
            if self._opened_at is not None:
                if time.monotonic() - self._opened_at < self.reset_timeout_seconds:
                    return FastProblemResponse(
                        503,
                        "Service Unavailable",
                        "Circuit breaker is open",
                        instance=request.path,
                    )
            try:
                res = await call_next(request)
                status = getattr(res, "status", 200)
                if status >= 500:
                    self._record_failure()
                else:
                    self._reset()
                return res
            except Exception:
                self._record_failure()
                raise

        return mw

    def _record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.failure_threshold:
            self._opened_at = time.monotonic()

    def _reset(self) -> None:
        self._failures = 0
        self._opened_at = None


def deprecation(sunset_http_date: str, successor_link: Optional[str] = None) -> Callable:
    """RFC 8594 Deprecation, Sunset, and optional Link successor-version headers."""
    link_val = f'<{successor_link}>; rel="successor-version"' if successor_link else None

    async def middleware(request: FastRequest, call_next: Callable):
        res = await call_next(request)
        if hasattr(res, "headers") and isinstance(res.headers, dict):
            res.headers["Deprecation"] = "true"
            res.headers["Sunset"] = sunset_http_date
            if link_val:
                res.headers["Link"] = link_val
        return res

    return middleware

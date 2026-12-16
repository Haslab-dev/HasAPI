"""
KilatPy Embedded Background Jobs, Cron Scheduler & Signed Webhook Engine.
Zero external dependencies — uses only Python standard library.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import json
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

from .core.request import FastRequest
from .core.response import FastJSONResponse


# ---------------------------------------------------------------------------
# 1. Background Job Queue with Exponential Backoff & Dead Letter Queue (DLQ)
# ---------------------------------------------------------------------------


@dataclass
class JobRecord:
    """Represents a queued, running, or dead-lettered background job."""

    id: str
    name: str
    payload: Any = None
    max_retries: int = 3
    attempts: int = 0
    last_error: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    failed_at: Optional[float] = None


class JobQueue:
    """
    Embedded asyncio worker pool with exponential backoff retries and a
    Dead Letter Queue (DLQ) for exhausted jobs.
    """

    def __init__(
        self,
        concurrency: int = 4,
        base_delay: float = 0.05,
        max_delay: float = 30.0,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        self.concurrency = concurrency
        self.base_delay = base_delay
        self.max_delay = max_delay
        self._handlers: Dict[str, Callable[[Any], Any]] = {}
        self._queue: asyncio.Queue[JobRecord] = asyncio.Queue()
        self._dlq: List[JobRecord] = []
        self._workers: List[asyncio.Task[None]] = []
        self._running = False

    @property
    def dlq(self) -> List[JobRecord]:
        """Inspect jobs that exhausted all retry attempts."""
        return list(self._dlq)

    def clear_dlq(self) -> int:
        """Clear the Dead Letter Queue and return the number of removed records."""
        count = len(self._dlq)
        self._dlq.clear()
        return count

    def register(
        self, name: str, fn: Optional[Callable[[Any], Any]] = None
    ) -> Callable[[Any], Any]:
        """Register a sync or async job handler. Supports decorator or direct call."""
        if fn is not None:
            self._handlers[name] = fn
            return fn

        def decorator(func: Callable[[Any], Any]) -> Callable[[Any], Any]:
            self._handlers[name] = func
            return func

        return decorator

    async def enqueue(
        self, name: str, payload: Any = None, max_retries: int = 3
    ) -> str:
        """Enqueue a job for execution and return its job ID."""
        job_id = uuid.uuid4().hex
        record = JobRecord(
            id=job_id,
            name=name,
            payload=payload,
            max_retries=max(0, int(max_retries)),
        )
        await self._queue.put(record)
        return job_id

    async def start(self) -> None:
        """Start the background worker pool."""
        if self._running:
            return
        self._running = True
        self._workers = [
            asyncio.create_task(self._worker_loop(i), name=f"kilat-job-worker-{i}")
            for i in range(self.concurrency)
        ]

    async def join(self) -> None:
        """Wait until all queued jobs (including retries) have finished."""
        await self._queue.join()

    async def shutdown(self, wait: bool = True, timeout: Optional[float] = 5.0) -> None:
        """Gracefully drain pending jobs (if `wait=True`) and stop all workers."""
        if wait and not self._queue.empty():
            try:
                await asyncio.wait_for(self._queue.join(), timeout=timeout)
            except asyncio.TimeoutError:
                pass

        self._running = False
        for task in self._workers:
            task.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    async def _execute_job(self, job: JobRecord) -> None:
        handler = self._handlers.get(job.name)
        if handler is None:
            raise KeyError(f"No handler registered for job '{job.name}'")
        res = handler(job.payload)
        if inspect.isawaitable(res):
            await res

    async def _worker_loop(self, worker_id: int) -> None:
        while self._running:
            try:
                job = await self._queue.get()
            except asyncio.CancelledError:
                break

            try:
                await self._execute_job(job)
            except asyncio.CancelledError:
                self._queue.task_done()
                break
            except Exception as exc:
                job.attempts += 1
                job.last_error = f"{type(exc).__name__}: {exc}"
                if job.attempts <= job.max_retries:
                    delay = min(
                        self.max_delay,
                        self.base_delay * (2 ** (job.attempts - 1)),
                    )
                    if delay > 0:
                        await asyncio.sleep(delay)
                    await self._queue.put(job)
                else:
                    job.failed_at = time.time()
                    self._dlq.append(job)
            finally:
                self._queue.task_done()


# ---------------------------------------------------------------------------
# 2. Cron & Interval Scheduler
# ---------------------------------------------------------------------------


def _parse_cron_field(field_str: str, min_val: int, max_val: int) -> Set[int]:
    """Parse a single 5-field cron component (`*`, `*/n`, `a-b`, `a,b,c`, `a-b/n`)."""
    values: Set[int] = set()
    for part in field_str.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"Empty cron field segment in '{field_str}'")

        if "/" in part:
            range_part, step_str = part.split("/", 1)
            step = int(step_str)
            if step <= 0:
                raise ValueError(f"Cron step must be > 0 in '{part}'")
        else:
            range_part = part
            step = 1

        if range_part == "*":
            start, end = min_val, max_val
        elif "-" in range_part:
            a_str, b_str = range_part.split("-", 1)
            start, end = int(a_str), int(b_str)
        else:
            val = int(range_part)
            start = end = val
            if "/" in part:
                end = max_val

        if start < min_val or end > max_val or start > end:
            raise ValueError(
                f"Cron value out of range [{min_val}..{max_val}] in '{part}'"
            )
        values.update(range(start, end + 1, step))
    return values


def _parse_cron_expr(expr: str) -> Tuple[Set[int], Set[int], Set[int], Set[int], Set[int]]:
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError(f"Cron expression must have 5 fields, got {len(parts)}: '{expr}'")
    minutes = _parse_cron_field(parts[0], 0, 59)
    hours = _parse_cron_field(parts[1], 0, 23)
    days = _parse_cron_field(parts[2], 1, 31)
    months = _parse_cron_field(parts[3], 1, 12)
    # Support 0-7 for day of week where 0 and 7 both mean Sunday
    raw_dow = _parse_cron_field(parts[4], 0, 7)
    dows = {0 if d == 7 else d for d in raw_dow}
    return minutes, hours, days, months, dows


def _cron_matches(
    parsed: Tuple[Set[int], Set[int], Set[int], Set[int], Set[int]],
    dt: datetime,
) -> bool:
    minutes, hours, days, months, dows = parsed
    # Python weekday(): Monday=0..Sunday=6 -> Cron: Sunday=0, Monday=1..Saturday=6
    cron_dow = (dt.weekday() + 1) % 7
    return (
        dt.minute in minutes
        and dt.hour in hours
        and dt.day in days
        and dt.month in months
        and cron_dow in dows
    )


@dataclass
class _IntervalTask:
    name: str
    seconds: float
    fn: Callable[[], Any]


@dataclass
class _CronTask:
    name: str
    expr: str
    parsed: Tuple[Set[int], Set[int], Set[int], Set[int], Set[int]]
    fn: Callable[[], Any]
    last_minute: Optional[Tuple[int, int, int, int, int]] = None


class CronScheduler:
    """Lightweight embedded interval and 5-field cron scheduler."""

    def __init__(self, check_interval: float = 0.5) -> None:
        self._check_interval = check_interval
        self._intervals: List[_IntervalTask] = []
        self._crons: List[_CronTask] = []
        self._tasks: List[asyncio.Task[None]] = []
        self._running = False

    def every(
        self,
        seconds: float,
        name: str,
        fn: Optional[Callable[[], Any]] = None,
    ) -> Callable[[], Any]:
        """Schedule `fn` to run every `seconds` seconds."""
        if seconds <= 0:
            raise ValueError("seconds must be > 0")

        def _register(func: Callable[[], Any]) -> Callable[[], Any]:
            self._intervals.append(_IntervalTask(name=name, seconds=seconds, fn=func))
            return func

        if fn is not None:
            return _register(fn)
        return _register

    def schedule(
        self,
        expr: str,
        name: str,
        fn: Optional[Callable[[], Any]] = None,
    ) -> Callable[[], Any]:
        """Schedule `fn` using a standard 5-field cron expression (UTC)."""
        parsed = _parse_cron_expr(expr)

        def _register(func: Callable[[], Any]) -> Callable[[], Any]:
            self._crons.append(_CronTask(name=name, expr=expr, parsed=parsed, fn=func))
            return func

        if fn is not None:
            return _register(fn)
        return _register

    async def start(self) -> None:
        """Start all scheduled interval and cron tasks."""
        if self._running:
            return
        self._running = True
        for item in self._intervals:
            self._tasks.append(
                asyncio.create_task(
                    self._run_interval(item),
                    name=f"kilat-interval-{item.name}",
                )
            )
        if self._crons:
            self._tasks.append(
                asyncio.create_task(self._run_crons(), name="kilat-cron-ticker")
            )

    async def stop(self) -> None:
        """Stop all scheduler tasks cleanly."""
        self._running = False
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _invoke(self, fn: Callable[[], Any]) -> None:
        res = fn()
        if inspect.isawaitable(res):
            await res

    async def _run_interval(self, item: _IntervalTask) -> None:
        while self._running:
            try:
                await asyncio.sleep(item.seconds)
                if not self._running:
                    break
                await self._invoke(item.fn)
            except asyncio.CancelledError:
                break
            except Exception:
                pass

    async def _run_crons(self) -> None:
        while self._running:
            try:
                now = datetime.now(timezone.utc)
                minute_key = (now.year, now.month, now.day, now.hour, now.minute)
                for item in self._crons:
                    if item.last_minute != minute_key and _cron_matches(item.parsed, now):
                        item.last_minute = minute_key
                        try:
                            await self._invoke(item.fn)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            pass
                await asyncio.sleep(self._check_interval)
            except asyncio.CancelledError:
                break


# ---------------------------------------------------------------------------
# 3. Signed Webhook Engine (HMAC-SHA256 + Anti-Replay)
# ---------------------------------------------------------------------------


def _to_bytes(val: Union[bytes, str]) -> bytes:
    return val.encode("utf-8") if isinstance(val, str) else val


def sign_webhook(
    payload: Union[bytes, str],
    secret: Union[bytes, str],
    timestamp: Optional[int] = None,
) -> str:
    """
    Generate an HMAC-SHA256 webhook signature header value: `t=<ts>,v1=<hex>`.
    """
    ts = int(time.time()) if timestamp is None else int(timestamp)
    body = _to_bytes(payload)
    key = _to_bytes(secret)
    signed_payload = f"{ts}.".encode("utf-8") + body
    digest = hmac.new(key, signed_payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def verify_webhook(
    payload: Union[bytes, str],
    signature_header: str,
    secret: Union[bytes, str],
    tolerance: Optional[int] = 300,
    now: Optional[int] = None,
) -> bool:
    """
    Verify a `t=<ts>,v1=<hex>` webhook signature using constant-time comparison
    and an anti-replay timestamp tolerance window (default 300s).
    """
    if not signature_header:
        return False

    ts_val: Optional[int] = None
    v1_sigs: List[str] = []

    for part in signature_header.split(","):
        part = part.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k == "t":
            try:
                ts_val = int(v)
            except ValueError:
                return False
        elif k == "v1":
            v1_sigs.append(v)

    if ts_val is None or not v1_sigs:
        return False

    current_ts = int(time.time()) if now is None else int(now)
    if tolerance is not None and abs(current_ts - ts_val) > tolerance:
        return False

    body = _to_bytes(payload)
    key = _to_bytes(secret)
    signed_payload = f"{ts_val}.".encode("utf-8") + body
    expected = hmac.new(key, signed_payload, hashlib.sha256).hexdigest()

    return any(hmac.compare_digest(expected, sig) for sig in v1_sigs)


def webhook_verifier(
    secret: Union[bytes, str],
    header_name: str = "X-Webhook-Signature",
    tolerance: Optional[int] = 300,
) -> Callable:
    """KilatPy middleware verifying incoming signed webhook requests."""

    async def middleware(request: FastRequest, call_next: Callable):
        sig = request.get_header(header_name)
        body = await request.body()
        if not sig or not verify_webhook(body, sig, secret, tolerance=tolerance):
            return FastJSONResponse({"error": "Invalid webhook signature"}, status=401)
        return await call_next(request)

    return middleware


async def deliver_webhook(
    url: str,
    payload: Union[bytes, str, Dict[str, Any], List[Any]],
    secret: Union[bytes, str],
    *,
    headers: Optional[Dict[str, str]] = None,
    header_name: str = "X-Webhook-Signature",
    timeout: float = 10.0,
) -> Tuple[int, bytes]:
    """
    Sign and deliver an HTTP POST webhook using Python stdlib `urllib.request`.
    Returns `(status_code, response_body_bytes)`.
    """
    req_headers: Dict[str, str] = dict(headers) if headers else {}
    if isinstance(payload, (dict, list)):
        body_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    else:
        body_bytes = _to_bytes(payload)
        req_headers.setdefault("Content-Type", "application/octet-stream")

    req_headers[header_name] = sign_webhook(body_bytes, secret)

    def _send() -> Tuple[int, bytes]:
        req = urllib.request.Request(
            url,
            data=body_bytes,
            headers=req_headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as err:
            return err.code, err.read()

    return await asyncio.to_thread(_send)


class Webhook:
    """Namespace wrapper around webhook signing, verification, and delivery."""

    sign = staticmethod(sign_webhook)
    verify = staticmethod(verify_webhook)
    verifier = staticmethod(webhook_verifier)
    deliver = staticmethod(deliver_webhook)


__all__ = [
    "JobRecord",
    "JobQueue",
    "CronScheduler",
    "Webhook",
    "sign_webhook",
    "verify_webhook",
    "webhook_verifier",
    "deliver_webhook",
]

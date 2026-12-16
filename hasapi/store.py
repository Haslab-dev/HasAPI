"""
KilatPy Unified Store Interface (Pure Python Stdlib).
Provides an async key-value `Store` abstraction and a thread/task-safe
in-memory `MemoryStore` with TTL expiration and atomic `incr`.
"""

from __future__ import annotations

import asyncio
import time
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple


class Store(ABC):
    """Abstract async key-value store interface."""

    @abstractmethod
    async def get(self, key: str) -> Any:
        """Return the stored value for `key`, or `None` if missing or expired."""

    @abstractmethod
    async def set(self, key: str, value: Any, ttl: Optional[float] = None) -> None:
        """Store `value` under `key` with optional `ttl` in seconds."""

    @abstractmethod
    async def delete(self, key: str) -> bool:
        """Delete `key` if present. Return `True` if a live key was removed."""

    @abstractmethod
    async def incr(self, key: str, delta: int = 1, ttl: Optional[float] = None) -> int:
        """Atomically increment integer `key` by `delta` and return the new value."""


class MemoryStore(Store):
    """
    Asyncio-safe in-memory key-value store with monotonic TTL expiration.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._data: Dict[str, Tuple[Any, Optional[float]]] = {}

    def _is_expired(self, expires_at: Optional[float], now: float) -> bool:
        return expires_at is not None and now >= expires_at

    def _purge_if_expired(self, key: str, now: float) -> bool:
        entry = self._data.get(key)
        if entry is None:
            return False
        if self._is_expired(entry[1], now):
            del self._data[key]
            return True
        return False

    async def get(self, key: str) -> Any:
        now = time.monotonic()
        async with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            value, expires_at = entry
            if self._is_expired(expires_at, now):
                del self._data[key]
                return None
            return value

    async def set(self, key: str, value: Any, ttl: Optional[float] = None) -> None:
        if ttl is not None and ttl <= 0:
            async with self._lock:
                self._data.pop(key, None)
            return
        expires_at = (time.monotonic() + ttl) if ttl is not None else None
        async with self._lock:
            self._data[key] = (value, expires_at)

    async def delete(self, key: str) -> bool:
        now = time.monotonic()
        async with self._lock:
            entry = self._data.pop(key, None)
            if entry is None:
                return False
            return not self._is_expired(entry[1], now)

    async def incr(self, key: str, delta: int = 1, ttl: Optional[float] = None) -> int:
        now = time.monotonic()
        async with self._lock:
            self._purge_if_expired(key, now)
            entry = self._data.get(key)
            if entry is None:
                new_val = int(delta)
                expires_at = (now + ttl) if ttl is not None else None
            else:
                current, existing_exp = entry
                if isinstance(current, bool) or not isinstance(current, int):
                    raise TypeError(f"Key '{key}' value is not an int: {type(current).__name__}")
                new_val = current + int(delta)
                expires_at = (now + ttl) if ttl is not None else existing_exp

            if ttl is not None and ttl <= 0:
                self._data.pop(key, None)
            else:
                self._data[key] = (new_val, expires_at)
            return new_val

    async def exists(self, key: str) -> bool:
        now = time.monotonic()
        async with self._lock:
            self._purge_if_expired(key, now)
            return key in self._data

    async def keys(self) -> List[str]:
        now = time.monotonic()
        async with self._lock:
            expired = [k for k, (_, exp) in self._data.items() if self._is_expired(exp, now)]
            for k in expired:
                del self._data[k]
            return list(self._data.keys())

    async def clear(self) -> None:
        async with self._lock:
            self._data.clear()


__all__ = ["Store", "MemoryStore"]

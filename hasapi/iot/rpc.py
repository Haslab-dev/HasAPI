"""
KilatPy CBOR-RPC: Lightweight Binary Inter-Service RPC (Pure Python Stdlib).
Uses RFC 8949 CBOR (`cbor_encode` / `cbor_decode`) over HTTP `POST application/cbor`.
"""

from __future__ import annotations

import asyncio
import inspect
import urllib.error
import urllib.request
from typing import Any, Awaitable, Callable, Dict, Optional

from ..core.request import FastRequest
from ..core.response import FastResponse
from .cbor import CborError, cbor_decode, cbor_encode


class CborRpcError(Exception):
    """Raised when a CBOR-RPC call fails on the server or transport."""

    def __init__(self, code: int, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"CBOR-RPC error {code}: {message}")


class CborRpcServer:
    """
    Lightweight CBOR-RPC server mountable on any KilatPy/HasAPI application.
    """

    def __init__(self) -> None:
        self._methods: Dict[str, Callable[..., Any]] = {}

    def register(
        self, method: str, fn: Optional[Callable[..., Any]] = None
    ) -> Callable[..., Any]:
        """Register a sync or async RPC method. Supports decorator or direct call."""
        if fn is not None:
            self._methods[method] = fn
            return fn

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            self._methods[method] = func
            return func

        return decorator

    @staticmethod
    def _encode_error(req_id: Any, code: int, message: str) -> bytes:
        return cbor_encode(
            {"id": req_id, "error": {"code": code, "message": message}}
        )

    async def dispatch(self, raw_body: bytes) -> bytes:
        """Decode a CBOR-RPC request payload, execute the method, and return CBOR bytes."""
        try:
            req = cbor_decode(raw_body)
        except CborError as exc:
            return self._encode_error(None, -32700, f"CBOR parse error: {exc}")

        if not isinstance(req, dict) or not isinstance(req.get("method"), str):
            req_id = req.get("id") if isinstance(req, dict) else None
            return self._encode_error(req_id, -32600, "Invalid CBOR-RPC request")

        req_id = req.get("id")
        method_name = req["method"]
        params = req.get("params")

        handler = self._methods.get(method_name)
        if handler is None:
            return self._encode_error(req_id, -32601, f"Method not found: {method_name}")

        try:
            if params is None:
                res = handler()
            elif isinstance(params, dict):
                res = handler(**params)
            elif isinstance(params, (list, tuple)):
                res = handler(*params)
            else:
                res = handler(params)

            if inspect.isawaitable(res):
                res = await res
            return cbor_encode({"id": req_id, "result": res})
        except TypeError as exc:
            return self._encode_error(req_id, -32602, f"Invalid params: {exc}")
        except Exception as exc:
            return self._encode_error(req_id, -32000, f"{type(exc).__name__}: {exc}")

    def mount(self, app: Any, path: str = "/rpc") -> "CborRpcServer":
        """Mount the CBOR-RPC `POST` endpoint onto `app`."""
        mount_path = path if path.startswith("/") else f"/{path}"

        @app.post(mount_path)
        async def _rpc_endpoint(request: FastRequest) -> FastResponse:
            raw = await request.body()
            resp_bytes = await self.dispatch(raw)
            return FastResponse(
                resp_bytes,
                status=200,
                content_type="application/cbor",
            )

        return self


class CborRpcClient:
    """
    Async CBOR-RPC client sending `POST application/cbor` requests via pure stdlib
    `urllib.request` or a custom async `transport(req_bytes) -> resp_bytes`.
    """

    def __init__(
        self,
        endpoint: str = "",
        *,
        transport: Optional[Callable[[bytes], Awaitable[bytes]]] = None,
        timeout: float = 10.0,
    ) -> None:
        self.endpoint = endpoint
        self._transport = transport
        self.timeout = timeout
        self._seq = 0

    async def call(self, method: str, params: Any = None) -> Any:
        """Invoke remote `method` with `params` and return the decoded result."""
        self._seq += 1
        req_id = self._seq
        payload = cbor_encode({"id": req_id, "method": method, "params": params})

        if self._transport is not None:
            raw_resp = await self._transport(payload)
        else:
            if not self.endpoint:
                raise ValueError("CborRpcClient requires an endpoint URL or transport")
            raw_resp = await asyncio.to_thread(self._http_post, payload)

        resp = cbor_decode(raw_resp)
        if not isinstance(resp, dict):
            raise CborRpcError(-32603, "Invalid CBOR-RPC response payload")

        if "error" in resp and resp["error"] is not None:
            err = resp["error"]
            raise CborRpcError(
                int(err.get("code", -32000)),
                str(err.get("message", "Unknown RPC error")),
            )

        return resp.get("result")

    def _http_post(self, payload: bytes) -> bytes:
        req = urllib.request.Request(
            self.endpoint,
            data=payload,
            headers={
                "Content-Type": "application/cbor",
                "Accept": "application/cbor",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as err:
            body = err.read()
            if body:
                return body
            raise CborRpcError(err.code, str(err.reason)) from err


__all__ = ["CborRpcError", "CborRpcServer", "CborRpcClient"]

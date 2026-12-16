"""
KilatPy Model Context Protocol (MCP) Server (Pure Python Stdlib).
Exposes tools, resources, and prompts over JSON-RPC 2.0 POST + SSE GET.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

from .core.request import FastRequest
from .core.response import FastJSONResponse, FastResponse, FastSSEResponse

MCP_PROTOCOL_VERSION = "2024-11-05"


@dataclass
class _ToolDef:
    name: str
    description: str
    input_schema: Dict[str, Any]
    fn: Callable[..., Any]


@dataclass
class _ResourceDef:
    uri: str
    name: str
    mime_type: str
    description: str
    fn: Callable[..., Any]


@dataclass
class _PromptDef:
    name: str
    description: str
    arguments: List[Dict[str, Any]] = field(default_factory=list)
    fn: Optional[Callable[..., Any]] = None


class McpServer:
    """
    Lightweight Model Context Protocol (MCP) server mountable on any KilatPy/HasAPI app.
    """

    def __init__(self, name: str = "kilatpy-mcp", version: str = "0.4.0") -> None:
        self.name = name
        self.version = version
        self._tools: Dict[str, _ToolDef] = {}
        self._resources: Dict[str, _ResourceDef] = {}
        self._prompts: Dict[str, _PromptDef] = {}
        self._sse_clients: List[asyncio.Queue[Optional[str]]] = []

    def tool(
        self,
        name: Optional[str] = None,
        description: str = "",
        input_schema: Optional[Dict[str, Any]] = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register an MCP tool."""

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            tool_name = name or fn.__name__
            schema = input_schema or {"type": "object", "properties": {}}
            self._tools[tool_name] = _ToolDef(
                name=tool_name,
                description=description or (inspect.getdoc(fn) or ""),
                input_schema=schema,
                fn=fn,
            )
            return fn

        return decorator

    def resource(
        self,
        uri: str,
        name: Optional[str] = None,
        mime_type: str = "text/plain",
        description: str = "",
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register an MCP resource."""

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            res_name = name or fn.__name__
            self._resources[uri] = _ResourceDef(
                uri=uri,
                name=res_name,
                mime_type=mime_type,
                description=description or (inspect.getdoc(fn) or ""),
                fn=fn,
            )
            return fn

        return decorator

    def prompt(
        self,
        name: Optional[str] = None,
        description: str = "",
        arguments: Optional[List[Dict[str, Any]]] = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register an MCP prompt template."""

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            prompt_name = name or fn.__name__
            self._prompts[prompt_name] = _PromptDef(
                name=prompt_name,
                description=description or (inspect.getdoc(fn) or ""),
                arguments=arguments or [],
                fn=fn,
            )
            return fn

        return decorator

    async def notify(self, event: str, data: Any) -> None:
        """Push an SSE notification event to all connected GET subscribers."""
        payload = data if isinstance(data, str) else json.dumps(data)
        frame = f"event: {event}\ndata: {payload}\n\n"
        for q in list(self._sse_clients):
            await q.put(frame)

    def close(self) -> None:
        """Close all active SSE streams cleanly."""
        for q in list(self._sse_clients):
            q.put_nowait(None)

    @staticmethod
    def _rpc_result(req_id: Any, result: Any) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _rpc_error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }

    async def _call_fn(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        res = fn(*args, **kwargs)
        if inspect.isawaitable(res):
            res = await res
        return res

    async def handle_jsonrpc(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Process a single JSON-RPC 2.0 request dict. Returns None for notifications."""
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            return self._rpc_error(None, -32600, "Invalid Request")

        method = payload.get("method")
        if not isinstance(method, str):
            return self._rpc_error(payload.get("id"), -32600, "Invalid Request")

        req_id = payload.get("id")
        params = payload.get("params") or {}

        # Notifications (no id or notifications/*)
        if method == "notifications/initialized" or req_id is None:
            return None

        if method == "initialize":
            return self._rpc_result(
                req_id,
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {
                        "tools": {},
                        "resources": {},
                        "prompts": {},
                    },
                    "serverInfo": {
                        "name": self.name,
                        "version": self.version,
                    },
                },
            )

        if method == "ping":
            return self._rpc_result(req_id, {})

        if method == "tools/list":
            tools = [
                {
                    "name": t.name,
                    "description": t.description,
                    "inputSchema": t.input_schema,
                }
                for t in self._tools.values()
            ]
            return self._rpc_result(req_id, {"tools": tools})

        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or tool_name not in self._tools:
                return self._rpc_error(req_id, -32602, f"Unknown tool: {tool_name}")
            tool_def = self._tools[tool_name]
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                return self._rpc_error(req_id, -32602, "Tool arguments must be an object")
            try:
                out = await self._call_fn(tool_def.fn, **arguments)
            except Exception as exc:
                return self._rpc_result(
                    req_id,
                    {
                        "content": [{"type": "text", "text": str(exc)}],
                        "isError": True,
                    },
                )
            if isinstance(out, dict) and "content" in out:
                return self._rpc_result(req_id, out)
            text_out = out if isinstance(out, str) else json.dumps(out)
            return self._rpc_result(
                req_id,
                {"content": [{"type": "text", "text": text_out}], "isError": False},
            )

        if method == "resources/list":
            resources = [
                {
                    "uri": r.uri,
                    "name": r.name,
                    "description": r.description,
                    "mimeType": r.mime_type,
                }
                for r in self._resources.values()
            ]
            return self._rpc_result(req_id, {"resources": resources})

        if method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or uri not in self._resources:
                return self._rpc_error(req_id, -32602, f"Unknown resource: {uri}")
            res_def = self._resources[uri]
            sig = inspect.signature(res_def.fn)
            if len(sig.parameters) >= 1:
                out = await self._call_fn(res_def.fn, uri)
            else:
                out = await self._call_fn(res_def.fn)
            if isinstance(out, bytes):
                item: Dict[str, Any] = {
                    "uri": uri,
                    "mimeType": res_def.mime_type,
                    "blob": base64.b64encode(out).decode("ascii"),
                }
            else:
                text_val = out if isinstance(out, str) else json.dumps(out)
                item = {
                    "uri": uri,
                    "mimeType": res_def.mime_type,
                    "text": text_val,
                }
            return self._rpc_result(req_id, {"contents": [item]})

        if method == "prompts/list":
            prompts = [
                {
                    "name": p.name,
                    "description": p.description,
                    "arguments": p.arguments,
                }
                for p in self._prompts.values()
            ]
            return self._rpc_result(req_id, {"prompts": prompts})

        if method == "prompts/get":
            prompt_name = params.get("name")
            if not isinstance(prompt_name, str) or prompt_name not in self._prompts:
                return self._rpc_error(req_id, -32602, f"Unknown prompt: {prompt_name}")
            p_def = self._prompts[prompt_name]
            arguments = params.get("arguments") or {}
            out = await self._call_fn(p_def.fn, **arguments) if p_def.fn else ""
            if isinstance(out, list):
                messages = out
            else:
                messages = [
                    {
                        "role": "user",
                        "content": {"type": "text", "text": str(out)},
                    }
                ]
            return self._rpc_result(
                req_id,
                {"description": p_def.description, "messages": messages},
            )

        return self._rpc_error(req_id, -32601, f"Method not found: {method}")

    def mount(self, app: Any, path: str = "/mcp") -> "McpServer":
        """Mount MCP JSON-RPC `POST` and SSE `GET` endpoints onto `app`."""
        mount_path = path if path.startswith("/") else f"/{path}"
        if len(mount_path) > 1 and mount_path.endswith("/"):
            mount_path = mount_path[:-1]

        @app.post(mount_path)
        async def _mcp_post(request: FastRequest):
            try:
                body = await request.json()
            except Exception:
                return FastJSONResponse(
                    self._rpc_error(None, -32700, "Parse error"),
                    status=400,
                )

            response = await self.handle_jsonrpc(body)
            if response is None:
                return FastResponse(b"", status=202, content_type="application/json")
            return FastJSONResponse(response, status=200)

        @app.get(mount_path)
        async def _mcp_sse(request: FastRequest):
            queue: asyncio.Queue[Optional[str]] = asyncio.Queue()
            self._sse_clients.append(queue)

            async def _stream() -> AsyncIterator[str]:
                try:
                    yield f"event: endpoint\ndata: {mount_path}\n\n"
                    while True:
                        msg = await queue.get()
                        if msg is None:
                            break
                        yield msg
                except asyncio.CancelledError:
                    pass
                finally:
                    if queue in self._sse_clients:
                        self._sse_clients.remove(queue)

            return FastSSEResponse(_stream())

        return self


__all__ = ["McpServer", "MCP_PROTOCOL_VERSION"]

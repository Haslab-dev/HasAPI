"""
KilatPy (HasAPI) - High-performance, AI-Native Python Web API Framework.

Native acceleration:
- Granian RSGI (Rust Hyper + Tokio + PyO3) native HTTP server interface (__rsgi__)
- ASGI interface (__call__) for Uvicorn / Granian ASGI / httpx testing
- uvloop + httptools built-in Python transport
- orjson (Rust) JSON serialization
- O(1) static route map + per-method segment radix/trie router
"""

from __future__ import annotations
import asyncio
import inspect
from typing import List, Callable, Optional, Dict, Any, Sequence

from .core.engine import ExecutionEngine
from .core.router import CompiledRoute, CachedRouter
from .core.request import FastRequest
from .core.response import (
    FastResponse,
    FastJSONResponse,
    FastHTMLResponse,
    FastTextResponse,
    FastRedirectResponse,
    FastStreamingResponse,
    FastSSEResponse,
)
from .middleware.production import serve_static
from .transport import create_engine, TransportConfig


def _join_paths(prefix: str, path: str) -> str:
    p1 = prefix.rstrip("/")
    p2 = path if path.startswith("/") else "/" + path
    if p2 == "/" and p1:
        return p1
    return (p1 + p2) or "/"


class RouteGroup:
    """Modular route group / sub-router (similar to FastAPI APIRouter / Fiber Group)."""

    def __init__(self, prefix: str = "", app: Optional["HasAPI"] = None) -> None:
        self.prefix = prefix.rstrip("/")
        self._app = app
        self._routes: List[tuple] = []

    def route(self, path: str, methods: Optional[List[str]] = None) -> Callable:
        methods = methods or ["GET"]
        full_path = _join_paths(self.prefix, path)

        def decorator(handler: Callable) -> Callable:
            if self._app is not None:
                self._app._engine.add_route(full_path, handler, methods)
            else:
                self._routes.append((full_path, handler, methods))
            return handler

        return decorator

    def get(self, path: str) -> Callable:
        return self.route(path, ["GET"])

    def post(self, path: str) -> Callable:
        return self.route(path, ["POST"])

    def put(self, path: str) -> Callable:
        return self.route(path, ["PUT"])

    def delete(self, path: str) -> Callable:
        return self.route(path, ["DELETE"])

    def patch(self, path: str) -> Callable:
        return self.route(path, ["PATCH"])

    def options(self, path: str) -> Callable:
        return self.route(path, ["OPTIONS"])

    def head(self, path: str) -> Callable:
        return self.route(path, ["HEAD"])

    def all(self, path: str) -> Callable:
        return self.route(path, ["ALL"])

    def group(self, prefix: str) -> "RouteGroup":
        return RouteGroup(_join_paths(self.prefix, prefix), app=self._app)


class HasAPI:
    """
    High-performance KilatPy / HasAPI application.

    Supports:
    - Granian RSGI native Rust transport (__rsgi__)
    - ASGI 3.0 transport (__call__)
    - Built-in uvloop + httptools transport
    """

    __slots__ = (
        "title",
        "version",
        "description",
        "debug",
        "docs_enabled",
        "_engine",
        "_transport_config",
        "_transport_type",
        "_startup_handlers",
        "_shutdown_handlers",
    )

    def __init__(
        self,
        title: str = "KilatPy",
        version: str = "0.1.0",
        description: Optional[str] = None,
        debug: bool = False,
        docs: bool = True,
        host: str = "127.0.0.1",
        port: int = 8000,
        max_body_bytes: int = 10 * 1024 * 1024,
    ):
        self.title = title
        self.version = version
        self.description = description
        self.debug = debug
        self.docs_enabled = docs

        self._engine = ExecutionEngine(max_body_bytes=max_body_bytes)
        self._transport_type = "granian"
        self._transport_config = TransportConfig(
            host=host,
            port=port,
            debug=debug,
        )

        self._startup_handlers: List[Callable] = []
        self._shutdown_handlers: List[Callable] = []

        if docs:
            self._setup_docs()

    @property
    def router(self) -> CachedRouter:
        return self._engine.router

    def use(self, middleware: Callable) -> "HasAPI":
        """Register a global middleware."""
        self._engine.add_middleware(middleware)
        return self

    def add_middleware(self, middleware: Callable) -> "HasAPI":
        """Alias for use()."""
        return self.use(middleware)

    def static(self, prefix: str, directory: str, index: str = "index.html") -> "HasAPI":
        """Serve static files from `directory` at `prefix` with path-traversal protection."""
        self.use(serve_static(root=directory, prefix=prefix, index=index))
        return self

    def group(self, prefix: str) -> RouteGroup:
        """Create a prefixed route group attached to this application."""
        return RouteGroup(prefix=prefix, app=self)

    def include_router(self, router: RouteGroup, prefix: str = "") -> "HasAPI":
        """Mount a standalone RouteGroup onto this application."""
        for path, handler, methods in router._routes:
            full_path = _join_paths(prefix, path) if prefix else path
            self._engine.add_route(full_path, handler, methods)
        return self

    def route(self, path: str, methods: Optional[List[str]] = None) -> Callable:
        if methods is None:
            methods = ["GET"]

        def decorator(handler: Callable) -> Callable:
            self._engine.add_route(path, handler, methods)
            return handler

        return decorator

    def get(self, path: str) -> Callable:
        return self.route(path, ["GET"])

    def post(self, path: str) -> Callable:
        return self.route(path, ["POST"])

    def put(self, path: str) -> Callable:
        return self.route(path, ["PUT"])

    def delete(self, path: str) -> Callable:
        return self.route(path, ["DELETE"])

    def patch(self, path: str) -> Callable:
        return self.route(path, ["PATCH"])

    def options(self, path: str) -> Callable:
        return self.route(path, ["OPTIONS"])

    def head(self, path: str) -> Callable:
        return self.route(path, ["HEAD"])

    def all(self, path: str) -> Callable:
        return self.route(path, ["ALL"])

    def on_error(self, handler: Callable) -> Callable:
        self._engine.set_error_handler(handler)
        return handler

    def on_not_found(self, handler: Callable) -> Callable:
        self._engine.set_not_found_handler(handler)
        return handler

    def on_startup(self, handler: Callable) -> Callable:
        self._startup_handlers.append(handler)
        return handler

    def on_shutdown(self, handler: Callable) -> Callable:
        self._shutdown_handlers.append(handler)
        return handler

    def on_event(self, event_type: str) -> Callable:
        if event_type == "startup":
            return self.on_startup
        if event_type == "shutdown":
            return self.on_shutdown
        raise ValueError(f"Unsupported event_type: {event_type}")

    async def startup(self) -> None:
        self._engine.compile()
        for handler in self._startup_handlers:
            if inspect.iscoroutinefunction(handler):
                await handler()
            else:
                handler()

    async def shutdown(self) -> None:
        for handler in self._shutdown_handlers:
            if inspect.iscoroutinefunction(handler):
                await handler()
            else:
                handler()

    def _setup_docs(self) -> None:
        @self.get("/openapi.json")
        async def openapi_spec(request: FastRequest):
            return self._generate_openapi()

        @self.get("/docs")
        async def swagger_ui(request: FastRequest):
            html = f"""<!DOCTYPE html>
<html>
<head>
    <title>{self.title} - API Docs</title>
    <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css">
</head>
<body>
    <div id="swagger-ui"></div>
    <script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
    <script>
        SwaggerUIBundle({{
            url: '/openapi.json',
            dom_id: '#swagger-ui',
            presets: [SwaggerUIBundle.presets.apis],
            layout: "BaseLayout"
        }});
    </script>
</body>
</html>"""
            return FastHTMLResponse(html)

    def _generate_openapi(self) -> Dict[str, Any]:
        def _request_body_schema(raw: Dict[str, Any]) -> Dict[str, Any]:
            # api_doc stores a raw schema; @request_body wraps it as {description, schema}
            if isinstance(raw, dict) and "schema" in raw and "description" in raw:
                return raw["schema"]
            if isinstance(raw, dict) and "schema" in raw:
                return raw["schema"]
            return raw

        paths: Dict[str, Any] = {}
        for route in self._engine.get_routes():
            if route.path.startswith("/openapi") or route.path.startswith("/docs"):
                continue

            meta: Dict[str, Any] = getattr(route.handler, "_openapi", None) or {}
            path_item: Dict[str, Any] = {}
            for method in sorted(route.methods):
                method_lower = method.lower()
                op: Dict[str, Any] = {
                    "summary": meta.get("summary") or route.handler.__name__,
                    "responses": meta.get("responses") or {
                        "200": {
                            "description": "Successful response",
                            "content": {"application/json": {"schema": {"type": "object"}}},
                        }
                    },
                }
                if meta.get("description"):
                    op["description"] = meta["description"]
                if meta.get("tags"):
                    op["tags"] = meta["tags"]
                if meta.get("security") is not None:
                    op["security"] = meta["security"]
                if meta.get("request_body") is not None:
                    op["requestBody"] = {
                        "content": {
                            "application/json": {
                                "schema": _request_body_schema(meta["request_body"])
                            }
                        }
                    }
                if route.param_names:
                    op["parameters"] = [
                        {
                            "name": param,
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                        }
                        for param in route.param_names
                    ]
                path_item[method_lower] = op
            paths[route.path] = path_item

        spec: Dict[str, Any] = {
            "openapi": "3.0.0",
            "info": {"title": self.title, "version": self.version},
            "paths": paths,
        }
        if getattr(self, "description", None):
            spec["info"]["description"] = self.description
        return spec

    def run(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
        engine: str = "python",
        workers: int = 1,
    ) -> None:
        """Run the application via native Python (uvloop+httptools), Granian RSGI, or Uvicorn."""
        if host:
            self._transport_config.host = host
        if port:
            self._transport_config.port = port

        self._engine.compile()

        if engine == "uvicorn":
            import uvicorn

            uvicorn.run(
                self,
                host=self._transport_config.host,
                port=self._transport_config.port,
                log_level="warning" if not self.debug else "info",
            )
            return

        transport = create_engine(self._transport_config)
        transport.set_execution_engine(self._engine)
        transport.run()

    async def __rsgi__(self, scope: Any, proto: Any) -> None:
        """
        Native Granian RSGI 2.x interface (Rust Hyper + Tokio).
        Avoids ASGI dict allocations on every request.
        """
        if scope.proto == "http":
            if not self._engine._compiled:
                self._engine.compile()
            request = FastRequest.from_rsgi(scope, proto)
            response = await self._engine.execute(request)
            if isinstance(response, FastStreamingResponse):
                await response.send_rsgi(proto)
            elif isinstance(response, FastResponse):
                response.send_rsgi(proto)
            else:
                FastJSONResponse(response).send_rsgi(proto)

    def __rsgi_init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._engine.compile()
        if self._startup_handlers:
            loop.run_until_complete(self.startup())

    def __rsgi_del__(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._shutdown_handlers:
            loop.run_until_complete(self.shutdown())

    async def __call__(self, scope: dict, receive: callable, send: callable) -> None:
        """ASGI 3.0 interface for Uvicorn, Granian ASGI, and httpx testing."""
        scope_type = scope["type"]
        if scope_type == "http":
            if not self._engine._compiled:
                self._engine.compile()
            request = FastRequest.from_scope(scope, receive)
            response = await self._engine.execute(request)
            await response(scope, receive, send)
        elif scope_type == "lifespan":
            while True:
                message = await receive()
                mtype = message["type"]
                if mtype == "lifespan.startup":
                    await self.startup()
                    await send({"type": "lifespan.startup.complete"})
                elif mtype == "lifespan.shutdown":
                    await self.shutdown()
                    await send({"type": "lifespan.shutdown.complete"})
                    return


# Primary alias matching Kilat Space naming
KilatPy = HasAPI

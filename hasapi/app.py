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
from typing import List, Callable, Optional, Dict, Any, Sequence, Union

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
from .laravel_routing import (
    DomainGroup,
    LaravelRouteRegistry,
    RouteDecorator,
    RouteHandle,
    RouteMeta,
)
from .view import ViewEngine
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

    def route(
        self,
        path: str,
        methods: Optional[List[str]] = None,
        name: Optional[str] = None,
    ) -> Callable:
        methods = methods or ["GET"]
        full_path = _join_paths(self.prefix, path)

        if self._app is not None:
            return self._app.route(full_path, methods, name=name)

        def decorator(handler: Callable) -> Callable:
            self._routes.append((full_path, handler, methods, name))
            return handler

        return decorator

    def get(self, path: str, name: Optional[str] = None) -> Callable:
        return self.route(path, ["GET"], name=name)

    def post(self, path: str, name: Optional[str] = None) -> Callable:
        return self.route(path, ["POST"], name=name)

    def put(self, path: str, name: Optional[str] = None) -> Callable:
        return self.route(path, ["PUT"], name=name)

    def delete(self, path: str, name: Optional[str] = None) -> Callable:
        return self.route(path, ["DELETE"], name=name)

    def patch(self, path: str, name: Optional[str] = None) -> Callable:
        return self.route(path, ["PATCH"], name=name)

    def options(self, path: str, name: Optional[str] = None) -> Callable:
        return self.route(path, ["OPTIONS"], name=name)

    def head(self, path: str, name: Optional[str] = None) -> Callable:
        return self.route(path, ["HEAD"], name=name)

    def all(self, path: str, name: Optional[str] = None) -> Callable:
        return self.route(path, ["ALL"], name=name)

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
        "_laravel_registry",
        "_view_engine",
        "_signing_secret",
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
        self._laravel_registry = LaravelRouteRegistry(self._engine)
        self._engine._laravel_registry = self._laravel_registry
        self._engine._app = self
        self._view_engine: Optional[ViewEngine] = None
        self._signing_secret: Optional[Union[str, bytes]] = None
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
        for item in router._routes:
            if len(item) == 4:
                path, handler, methods, rname = item
            else:
                path, handler, methods = item
                rname = None
            full_path = _join_paths(prefix, path) if prefix else path
            self._laravel_registry.register(
                RouteMeta(path=full_path, methods=list(methods), handler=handler, name=rname)
            )
        return self

    def route(
        self,
        path: str,
        methods: Optional[List[str]] = None,
        name: Optional[str] = None,
    ) -> RouteDecorator:
        if methods is None:
            methods = ["GET"]
        return RouteDecorator(self._laravel_registry, path=path, methods=methods, name=name)

    def get(self, path: str, name: Optional[str] = None) -> RouteDecorator:
        return self.route(path, ["GET"], name=name)

    def post(self, path: str, name: Optional[str] = None) -> RouteDecorator:
        return self.route(path, ["POST"], name=name)

    def put(self, path: str, name: Optional[str] = None) -> RouteDecorator:
        return self.route(path, ["PUT"], name=name)

    def delete(self, path: str, name: Optional[str] = None) -> RouteDecorator:
        return self.route(path, ["DELETE"], name=name)

    def patch(self, path: str, name: Optional[str] = None) -> RouteDecorator:
        return self.route(path, ["PATCH"], name=name)

    def options(self, path: str, name: Optional[str] = None) -> RouteDecorator:
        return self.route(path, ["OPTIONS"], name=name)

    def head(self, path: str, name: Optional[str] = None) -> RouteDecorator:
        return self.route(path, ["HEAD"], name=name)

    def all(self, path: str, name: Optional[str] = None) -> RouteDecorator:
        return self.route(path, ["ALL"], name=name)

    # ------------------------------------------------------------------
    # Laravel-Style Web Routing & View Helpers
    # ------------------------------------------------------------------

    def set_signing_secret(self, secret: Union[str, bytes]) -> "HasAPI":
        self._signing_secret = secret
        return self

    def url(self, name: str, params: Optional[Dict[str, Any]] = None) -> str:
        """Generate URL for a named route."""
        return self._laravel_registry.url(name, params)

    def signed_url(
        self,
        name: str,
        params: Optional[Dict[str, Any]] = None,
        expires_in: Optional[int] = 900,
        secret: Optional[Union[str, bytes]] = None,
    ) -> str:
        """Generate an HMAC-SHA256 signed URL for a named route."""
        sec = secret if secret is not None else self._signing_secret
        return self._laravel_registry.signed_url(name, params, expires_in=expires_in, secret=sec)

    def _register_resource(
        self,
        prefix: str,
        controller: Any,
        actions: Sequence[tuple],
        name: Optional[str] = None,
    ) -> "HasAPI":
        ctrl = controller() if isinstance(controller, type) else controller
        clean_prefix = "/" + prefix.strip("/") if prefix.strip("/") else ""
        res_name = name or prefix.strip("/").replace("/", ".") or "resource"
        for action, methods, suffix in actions:
            handler = getattr(ctrl, action, None)
            if callable(handler):
                full_path = f"{clean_prefix}{suffix}" or "/"
                self._laravel_registry.register(
                    RouteMeta(
                        path=full_path,
                        methods=list(methods),
                        handler=handler,
                        name=f"{res_name}.{action}",
                    )
                )
        return self

    def resource(
        self,
        prefix: str,
        controller: Any,
        name: Optional[str] = None,
    ) -> "HasAPI":
        """Register 7 Laravel-style resource routes (index, create, store, show, edit, update, destroy)."""
        actions = (
            ("index", ["GET"], ""),
            ("create", ["GET"], "/create"),
            ("store", ["POST"], ""),
            ("show", ["GET"], "/{id}"),
            ("edit", ["GET"], "/{id}/edit"),
            ("update", ["PUT", "PATCH"], "/{id}"),
            ("destroy", ["DELETE"], "/{id}"),
        )
        return self._register_resource(prefix, controller, actions, name=name)

    def api_resource(
        self,
        prefix: str,
        controller: Any,
        name: Optional[str] = None,
    ) -> "HasAPI":
        """Register 5 Laravel-style API resource routes (index, store, show, update, destroy)."""
        actions = (
            ("index", ["GET"], ""),
            ("store", ["POST"], ""),
            ("show", ["GET"], "/{id}"),
            ("update", ["PUT", "PATCH"], "/{id}"),
            ("destroy", ["DELETE"], "/{id}"),
        )
        return self._register_resource(prefix, controller, actions, name=name)

    def domain(self, host_pattern: str) -> DomainGroup:
        """Create a domain/subdomain-scoped route group."""
        return DomainGroup(self, host_pattern)

    def redirect(
        self,
        from_path: str,
        to_path: str,
        status: int = 302,
        name: Optional[str] = None,
        domain: Optional[str] = None,
    ) -> RouteHandle:
        """Register a redirect route."""
        async def _redirect_handler(request: FastRequest) -> FastRedirectResponse:
            return FastRedirectResponse(to_path, status=status)

        meta = self._laravel_registry.register(
            RouteMeta(
                path=from_path,
                methods=["GET"],
                handler=_redirect_handler,
                name=name,
                domain=domain,
            )
        )
        return RouteHandle(self._laravel_registry, meta)

    def view(
        self,
        path: str,
        template: str,
        data: Optional[Dict[str, Any]] = None,
        name: Optional[str] = None,
        domain: Optional[str] = None,
    ) -> RouteHandle:
        """Register a GET route that directly renders a template."""
        base_data = dict(data) if data else {}

        async def _view_handler(request: FastRequest) -> FastHTMLResponse:
            ctx = {**request.path_params, **base_data}
            return self.render(template, ctx)

        meta = self._laravel_registry.register(
            RouteMeta(
                path=path,
                methods=["GET"],
                handler=_view_handler,
                name=name,
                domain=domain,
            )
        )
        return RouteHandle(self._laravel_registry, meta)

    def routes(self) -> List[Dict[str, Any]]:
        """Inspect all registered routes as `[{method, path, name, domain, constraints}]`."""
        return self._laravel_registry.routes()

    def set_view_engine(self, engine: ViewEngine) -> "HasAPI":
        """Configure the application's ViewEngine (e.g. KilatView)."""
        self._view_engine = engine
        return self

    def render(
        self,
        name: str,
        data: Optional[Dict[str, Any]] = None,
        status: int = 200,
    ) -> FastHTMLResponse:
        """Render a template using the configured ViewEngine and return FastHTMLResponse."""
        if self._view_engine is None:
            raise RuntimeError("No view engine configured. Call app.set_view_engine(...) first.")
        ctx = dict(data) if data else {}
        if "route" not in ctx:
            def _route_helper(route_name: str, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> str:
                merged = dict(params) if isinstance(params, dict) else {}
                if kwargs:
                    merged.update(kwargs)
                return self.url(route_name, merged or None)
            ctx["route"] = _route_helper
        if "signed_route" not in ctx:
            def _signed_route_helper(
                route_name: str,
                params: Optional[Dict[str, Any]] = None,
                expires_in: Optional[int] = 900,
                secret: Optional[Union[str, bytes]] = None,
                **kwargs: Any,
            ) -> str:
                merged = dict(params) if isinstance(params, dict) else {}
                if kwargs:
                    merged.update(kwargs)
                return self.signed_url(route_name, merged or None, expires_in=expires_in, secret=secret)
            ctx["signed_route"] = _signed_route_helper
        html_out = self._view_engine.render(name, ctx)
        return FastHTMLResponse(html_out, status=status)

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

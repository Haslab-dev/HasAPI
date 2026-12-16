"""
KilatPy / HasAPI Execution Engine - Zero-reflection hot path with compiled middleware chain.
"""

from __future__ import annotations
import asyncio
import inspect
from typing import List, Callable, Any, Optional

from .router import CachedRouter, CompiledRoute
from .request import FastRequest
from .response import (
    FastResponse,
    FastJSONResponse,
    FastTextResponse,
    FastStreamingResponse,
)
from ..exceptions import HTTPException


class ExecutionEngine:
    """
    Request execution engine.
    - Startup: compiles static route table, segment trie, and middleware chain.
    - Runtime: O(1) static route lookup, direct handler call, native orjson serialization.
    """

    __slots__ = (
        "router",
        "middleware",
        "_compiled",
        "_pipeline",
        "_error_handler",
        "_not_found_handler",
        "max_body_bytes",
        "_laravel_registry",
        "_app",
    )

    def __init__(self, max_body_bytes: int = 10 * 1024 * 1024) -> None:
        self.router = CachedRouter()
        self.middleware: List[Callable] = []
        self._compiled = False
        self._pipeline: Optional[Callable] = None
        self._error_handler: Optional[Callable] = None
        self._not_found_handler: Optional[Callable] = None
        self.max_body_bytes = max_body_bytes
        self._laravel_registry: Any = None
        self._app: Any = None

    def add_route(
        self,
        path: str,
        handler: Callable,
        methods: List[str],
    ) -> CompiledRoute:
        return self.router.add_route(path, handler, methods)

    def add_middleware(self, middleware: Callable) -> None:
        self.middleware.append(middleware)
        if self._compiled:
            self._build_pipeline()

    def set_error_handler(self, handler: Callable) -> None:
        self._error_handler = handler

    def set_not_found_handler(self, handler: Callable) -> None:
        self._not_found_handler = handler

    def _build_pipeline(self) -> None:
        if not self.middleware:
            self._pipeline = None
            return

        async def terminal(req: FastRequest) -> Any:
            return await self._dispatch_route(req)

        nxt = terminal
        for mw in reversed(self.middleware):
            prev_next = nxt

            async def _wrapped(req: FastRequest, _mw=mw, _next=prev_next) -> Any:
                return await _mw(req, _next)

            nxt = _wrapped

        self._pipeline = nxt

    def compile(self) -> None:
        if self._compiled:
            return
        if self._laravel_registry is not None:
            self._laravel_registry.compile()
        self.router.compile()
        self._build_pipeline()
        self._compiled = True

    async def execute(self, request: FastRequest) -> Any:
        """HOT PATH."""
        if not self._compiled:
            self.compile()

        if self._app is not None:
            request._app = self._app

        # Check Content-Length limit before touching handler
        if self.max_body_bytes > 0:
            cl = request.get_header("content-length") if request._headers_raw or request._headers or request._rsgi_proto else None
            if cl is not None:
                try:
                    if int(cl) > self.max_body_bytes:
                        return FastJSONResponse(
                            {"error": "Payload Too Large"}, status=413
                        )
                except ValueError:
                    pass

        if self._pipeline is not None:
            try:
                res = await self._pipeline(request)
                return self._normalize_response(res)
            except HTTPException as exc:
                return FastJSONResponse({"detail": exc.detail}, status=exc.status_code)
            except Exception as e:
                return await self._handle_error(request, e)

        return await self._dispatch_route(request)

    async def _dispatch_route(self, request: FastRequest) -> Any:
        # Check domain-scoped routes first if any exist
        if self._laravel_registry is not None and self._laravel_registry.has_domain_routes:
            matched_domain = self._laravel_registry.match_domain(request)
            if matched_domain is not None:
                meta, entry, path_params, domain_params = matched_domain
                request.domain_params = domain_params
                combined_params = {**path_params, **domain_params}
                request.path_params = combined_params
                return await self._invoke_handler(
                    request,
                    meta.handler,
                    entry.is_async,
                    entry.takes_request,
                    entry.has_kwargs,
                    combined_params,
                )

        route, params = self.router.match(request.method, request.path)
        if route is None:
            return await self._handle_not_found(request)

        if self._laravel_registry is not None and not self._laravel_registry.check_constraints(route, params):
            return await self._handle_not_found(request)

        request.path_params = params
        return await self._invoke_handler(
            request,
            route.handler,
            route.is_async,
            route.takes_request,
            route.has_kwargs,
            params,
        )

    async def _invoke_handler(
        self,
        request: FastRequest,
        handler: Callable,
        is_async: bool,
        takes_request: bool,
        has_kwargs: bool,
        params: dict,
    ) -> Any:
        try:
            if is_async:
                if takes_request:
                    if has_kwargs:
                        result = await handler(request, **params)
                    else:
                        result = await handler(request)
                elif has_kwargs:
                    result = await handler(**params)
                else:
                    result = await handler()
            else:
                loop = asyncio.get_running_loop()
                if takes_request:
                    if has_kwargs:
                        result = await loop.run_in_executor(
                            None, lambda: handler(request, **params)
                        )
                    else:
                        result = await loop.run_in_executor(None, handler, request)
                elif has_kwargs:
                    result = await loop.run_in_executor(
                        None, lambda: handler(**params)
                    )
                else:
                    result = await loop.run_in_executor(None, handler)

            return self._normalize_response(result)
        except HTTPException as exc:
            return FastJSONResponse({"detail": exc.detail}, status=exc.status_code)
        except Exception as e:
            return await self._handle_error(request, e)

    def _normalize_response(self, result: Any) -> Any:
        if isinstance(result, (FastResponse, FastStreamingResponse)):
            return result

        if isinstance(result, (dict, list)):
            return FastJSONResponse(result)

        if isinstance(result, str):
            return FastTextResponse(result)

        if isinstance(result, bytes):
            return FastResponse(result, content_type="application/octet-stream")

        if result is None:
            return FastJSONResponse({})

        if hasattr(result, "__call__") and inspect.iscoroutinefunction(result.__call__):
            return result

        if isinstance(result, tuple):
            if len(result) == 2:
                data, status = result
                return FastJSONResponse(data, status=status)
            if len(result) == 3:
                data, status, headers = result
                return FastJSONResponse(data, status=status, headers=headers)

        return FastJSONResponse(result)

    async def _handle_not_found(self, request: FastRequest) -> Any:
        if self._not_found_handler:
            res = self._not_found_handler(request)
            if asyncio.iscoroutine(res):
                res = await res
            return self._normalize_response(res)

        return FastJSONResponse(
            {"error": "Not Found", "path": request.path},
            status=404,
        )

    async def _handle_error(self, request: FastRequest, error: Exception) -> Any:
        if self._error_handler:
            try:
                res = self._error_handler(request, error)
                if asyncio.iscoroutine(res):
                    res = await res
                return self._normalize_response(res)
            except Exception:
                pass

        return FastJSONResponse(
            {"error": "Internal Server Error", "detail": str(error)},
            status=500,
        )

    def get_routes(self) -> List[CompiledRoute]:
        return self.router.get_all_routes()

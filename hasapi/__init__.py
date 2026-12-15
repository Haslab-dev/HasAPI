"""
KilatPy (HasAPI) - High-performance, AI-Native Python Web API Framework.
"""

__version__ = "0.2.0"

from .app import HasAPI, KilatPy, RouteGroup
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
from .exceptions import HTTPException
from .middleware.production import (
    recover,
    request_id,
    cors,
    logger,
    rate_limit,
    timeout,
    compress,
    serve_static,
    basic_auth,
    bearer_auth,
    secure_headers,
    etag,
    cache,
    healthcheck,
    timing,
)

# Backwards-compatible aliases
JSONResponse = FastJSONResponse
HTMLResponse = FastHTMLResponse
TextResponse = FastTextResponse
RedirectResponse = FastRedirectResponse
StreamingResponse = FastStreamingResponse
SSEResponse = FastSSEResponse

__all__ = [
    "HasAPI",
    "KilatPy",
    "RouteGroup",
    "FastRequest",
    "FastResponse",
    "FastJSONResponse",
    "FastHTMLResponse",
    "FastTextResponse",
    "FastRedirectResponse",
    "FastStreamingResponse",
    "FastSSEResponse",
    "JSONResponse",
    "HTMLResponse",
    "TextResponse",
    "RedirectResponse",
    "StreamingResponse",
    "SSEResponse",
    "HTTPException",
    "recover",
    "request_id",
    "cors",
    "logger",
    "rate_limit",
    "timeout",
    "compress",
    "serve_static",
    "basic_auth",
    "bearer_auth",
    "secure_headers",
    "etag",
    "cache",
    "healthcheck",
    "timing",
]

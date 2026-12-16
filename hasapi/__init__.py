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
    FastProblemResponse,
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
    csrf,
    metrics,
)
from .middleware.resilience import (
    trace_context,
    structured_logger,
    redact_pii,
    idempotency,
    concurrency_limiter,
    CircuitBreaker,
    deprecation,
)
from .store import Store, MemoryStore
from .jobs import (
    JobRecord,
    JobQueue,
    CronScheduler,
    Webhook,
    sign_webhook,
    verify_webhook,
    webhook_verifier,
    deliver_webhook,
)
from .mcp import McpServer
from .db import Dialect, ExecResult, QueryBuilder, KilatDB, Migrator, SqliteStore, bind_model
from .laravel_routing import (
    DomainGroup,
    RouteDecorator,
    RouteHandle,
    method_override,
    signed,
)
from .view import (
    KilatView,
    SafeHTML,
    TemplateError,
    TemplateNotFoundError,
    TemplateSyntaxError,
    ViewEngine,
)
from .auth_suite import (
    AuthError,
    TokenVerificationError,
    RefreshTokenError,
    TokenReuseError,
    PKCEPair,
    generate_pkce,
    OAuth2Client,
    JWKSVerifier,
    require_role,
    require_permission,
    RotatedToken,
    RefreshTokenManager,
)
from .storage import ObjectMeta, ObjectStorage, LocalStorage, S3Storage
from .rooms import RoomMember, RoomHub

# Backwards-compatible aliases
JSONResponse = FastJSONResponse
HTMLResponse = FastHTMLResponse
TextResponse = FastTextResponse
RedirectResponse = FastRedirectResponse
ProblemResponse = FastProblemResponse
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
    "FastProblemResponse",
    "FastStreamingResponse",
    "FastSSEResponse",
    "JSONResponse",
    "HTMLResponse",
    "TextResponse",
    "RedirectResponse",
    "ProblemResponse",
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
    "csrf",
    "metrics",
    "trace_context",
    "structured_logger",
    "redact_pii",
    "idempotency",
    "concurrency_limiter",
    "CircuitBreaker",
    "deprecation",
    "Store",
    "MemoryStore",
    "JobRecord",
    "JobQueue",
    "CronScheduler",
    "Webhook",
    "sign_webhook",
    "verify_webhook",
    "webhook_verifier",
    "deliver_webhook",
    "McpServer",
    "Dialect",
    "ExecResult",
    "QueryBuilder",
    "KilatDB",
    "Migrator",
    "SqliteStore",
    "bind_model",
    "DomainGroup",
    "RouteDecorator",
    "RouteHandle",
    "method_override",
    "signed",
    "ViewEngine",
    "KilatView",
    "SafeHTML",
    "TemplateError",
    "TemplateSyntaxError",
    "TemplateNotFoundError",
    "AuthError",
    "TokenVerificationError",
    "RefreshTokenError",
    "TokenReuseError",
    "PKCEPair",
    "generate_pkce",
    "OAuth2Client",
    "JWKSVerifier",
    "require_role",
    "require_permission",
    "RotatedToken",
    "RefreshTokenManager",
    "ObjectMeta",
    "ObjectStorage",
    "LocalStorage",
    "S3Storage",
    "RoomMember",
    "RoomHub",
]

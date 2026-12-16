"""
KilatPy IoT & Edge Mutual TLS (mTLS) Helpers (Pure Python Stdlib).
Provides `create_mtls_context`, `create_client_mtls_context`, and `mtls_auth` middleware.
"""

from __future__ import annotations

import ssl
from typing import Callable, Optional, Sequence

from ..core.request import FastRequest
from ..core.response import FastJSONResponse


def create_mtls_context(
    certfile: str,
    keyfile: str,
    cafile: str,
    *,
    require_client_cert: bool = True,
) -> ssl.SSLContext:
    """
    Create a server `ssl.SSLContext` configured for Mutual TLS (mTLS).
    Uses `ssl.PROTOCOL_TLS_SERVER` and `ssl.CERT_REQUIRED` by default.
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
    ctx.load_verify_locations(cafile=cafile)
    ctx.verify_mode = ssl.CERT_REQUIRED if require_client_cert else ssl.CERT_OPTIONAL
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def create_client_mtls_context(
    cafile: str,
    certfile: Optional[str] = None,
    keyfile: Optional[str] = None,
    *,
    check_hostname: bool = True,
) -> ssl.SSLContext:
    """Create a client `ssl.SSLContext` for connecting to an mTLS server."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cafile=cafile)
    if certfile and keyfile:
        ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
    ctx.check_hostname = check_hostname
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _extract_client_cn(request: FastRequest, header_name: str) -> Optional[str]:
    scope = request._scope
    if isinstance(scope, dict):
        tls_ext = scope.get("extensions", {}).get("tls")
        if isinstance(tls_ext, dict):
            cn = tls_ext.get("client_cert_name") or tls_ext.get("client_cn")
            if cn:
                return str(cn)
        direct_cert = scope.get("client_cert")
        if isinstance(direct_cert, dict) and direct_cert.get("cn"):
            return str(direct_cert["cn"])
        elif isinstance(direct_cert, str) and direct_cert:
            return direct_cert

    hdr_val = request.get_header(header_name)
    if hdr_val:
        return hdr_val.strip()
    return None


def mtls_auth(
    header_name: str = "X-Client-Cert-CN",
    required: bool = True,
    allowed_cns: Optional[Sequence[str]] = None,
) -> Callable:
    """
    HTTP middleware enforcing client certificate identity via TLS scope extensions
    or reverse-proxy client-cert headers (e.g., `X-Client-Cert-CN`).
    """
    allowed_set = set(allowed_cns) if allowed_cns is not None else None

    async def middleware(request: FastRequest, call_next: Callable):
        cn = _extract_client_cn(request, header_name)
        if not cn:
            if required:
                return FastJSONResponse(
                    {"error": "Client certificate required"},
                    status=401,
                )
            return await call_next(request)

        if allowed_set is not None and cn not in allowed_set:
            return FastJSONResponse(
                {"error": "Client certificate not authorized"},
                status=403,
            )

        request.state["client_cert_cn"] = cn
        return await call_next(request)

    return middleware


__all__ = [
    "create_mtls_context",
    "create_client_mtls_context",
    "mtls_auth",
]

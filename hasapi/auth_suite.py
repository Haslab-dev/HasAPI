"""
KilatPy Auth & Identity Suite:
- OAuth2Client with PKCE (RFC 7636 S256) and provider presets (Google, GitHub, Microsoft, Keycloak)
- JWKSVerifier cached via `hasapi.store.Store` (PyJWT + HMAC)
- RBAC Middleware (`require_role`, `require_permission`)
- RefreshTokenManager backed by `Store` with rotation & reuse detection
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple, Union
from urllib.parse import urlencode

import httpx
import jwt

from .core.request import FastRequest
from .core.response import FastJSONResponse
from .store import MemoryStore, Store


class AuthError(Exception):
    """Base authentication/authorization error."""


class TokenVerificationError(AuthError):
    """Raised when a JWT or JWKS verification fails."""


class RefreshTokenError(AuthError):
    """Raised when a refresh token is invalid or expired."""


class TokenReuseError(RefreshTokenError):
    """Raised when a previously rotated refresh token is replayed."""


class PKCEPair(NamedTuple):
    """RFC 7636 PKCE verifier/challenge pair."""

    code_verifier: str
    code_challenge: str


def generate_pkce(length: int = 64) -> PKCEPair:
    """
    Generate an RFC 7636 PKCE `code_verifier` and S256 `code_challenge`.
    """
    raw = secrets.token_urlsafe(max(32, min(96, length)))
    verifier = raw[:128]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return PKCEPair(code_verifier=verifier, code_challenge=challenge)


class OAuth2Client:
    """
    OAuth 2.0 Authorization Code + PKCE client with built-in provider presets.
    """

    def __init__(
        self,
        client_id: str,
        client_secret: Optional[str] = None,
        authorize_url: str = "",
        token_url: str = "",
        redirect_uri: str = "",
        scopes: Optional[Sequence[str]] = None,
        userinfo_url: Optional[str] = None,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.authorize_url = authorize_url
        self.token_url = token_url
        self.redirect_uri = redirect_uri
        self.scopes = list(scopes) if scopes is not None else []
        self.userinfo_url = userinfo_url

    @classmethod
    def google(
        cls,
        client_id: str,
        client_secret: Optional[str] = None,
        redirect_uri: str = "",
        scopes: Optional[Sequence[str]] = None,
    ) -> "OAuth2Client":
        return cls(
            client_id=client_id,
            client_secret=client_secret,
            authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
            token_url="https://oauth2.googleapis.com/token",
            redirect_uri=redirect_uri,
            scopes=scopes or ["openid", "email", "profile"],
            userinfo_url="https://openidconnect.googleapis.com/v1/userinfo",
        )

    @classmethod
    def github(
        cls,
        client_id: str,
        client_secret: Optional[str] = None,
        redirect_uri: str = "",
        scopes: Optional[Sequence[str]] = None,
    ) -> "OAuth2Client":
        return cls(
            client_id=client_id,
            client_secret=client_secret,
            authorize_url="https://github.com/login/oauth/authorize",
            token_url="https://github.com/login/oauth/access_token",
            redirect_uri=redirect_uri,
            scopes=scopes or ["read:user", "user:email"],
            userinfo_url="https://api.github.com/user",
        )

    @classmethod
    def microsoft(
        cls,
        client_id: str,
        client_secret: Optional[str] = None,
        redirect_uri: str = "",
        tenant: str = "common",
        scopes: Optional[Sequence[str]] = None,
    ) -> "OAuth2Client":
        base = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0"
        return cls(
            client_id=client_id,
            client_secret=client_secret,
            authorize_url=f"{base}/authorize",
            token_url=f"{base}/token",
            redirect_uri=redirect_uri,
            scopes=scopes or ["openid", "email", "profile"],
            userinfo_url="https://graph.microsoft.com/oidc/userinfo",
        )

    @classmethod
    def keycloak(
        cls,
        base_url: str,
        realm: str,
        client_id: str,
        client_secret: Optional[str] = None,
        redirect_uri: str = "",
        scopes: Optional[Sequence[str]] = None,
    ) -> "OAuth2Client":
        root = base_url.rstrip("/")
        oidc = f"{root}/realms/{realm}/protocol/openid-connect"
        return cls(
            client_id=client_id,
            client_secret=client_secret,
            authorize_url=f"{oidc}/auth",
            token_url=f"{oidc}/token",
            redirect_uri=redirect_uri,
            scopes=scopes or ["openid", "email", "profile"],
            userinfo_url=f"{oidc}/userinfo",
        )

    def auth_url(
        self,
        state: Optional[str] = None,
        code_challenge: Optional[str] = None,
        code_challenge_method: str = "S256",
        redirect_uri: Optional[str] = None,
        scope: Optional[Sequence[str]] = None,
        extra_params: Optional[Dict[str, str]] = None,
    ) -> str:
        params: Dict[str, str] = {
            "response_type": "code",
            "client_id": self.client_id,
        }
        redir = redirect_uri or self.redirect_uri
        if redir:
            params["redirect_uri"] = redir
        active_scopes = list(scope) if scope is not None else self.scopes
        if active_scopes:
            params["scope"] = " ".join(active_scopes)
        if state:
            params["state"] = state
        if code_challenge:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = code_challenge_method
        if extra_params:
            params.update(extra_params)

        sep = "&" if "?" in self.authorize_url else "?"
        return f"{self.authorize_url}{sep}{urlencode(params)}"

    async def exchange_code(
        self,
        code: str,
        code_verifier: Optional[str] = None,
        redirect_uri: Optional[str] = None,
        extra_params: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, str] = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": self.client_id,
        }
        if self.client_secret:
            payload["client_secret"] = self.client_secret
        redir = redirect_uri or self.redirect_uri
        if redir:
            payload["redirect_uri"] = redir
        if code_verifier:
            payload["code_verifier"] = code_verifier
        if extra_params:
            payload.update(extra_params)

        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                self.token_url,
                data=payload,
                headers={"Accept": "application/json"},
            )
            resp.raise_for_status()
            return resp.json()


class JWKSVerifier:
    """
    JWT verifier with Store-backed JWKS caching and HMAC / asymmetric JWK support.
    """

    def __init__(
        self,
        jwks_uri: Optional[str] = None,
        store: Optional[Store] = None,
        cache_ttl: float = 300.0,
        algorithms: Optional[Sequence[str]] = None,
        audience: Optional[str] = None,
        issuer: Optional[str] = None,
        static_jwks: Optional[Dict[str, Any]] = None,
        hmac_secret: Optional[Union[str, bytes]] = None,
        fetcher: Optional[Callable[[str], Awaitable[Dict[str, Any]]]] = None,
    ) -> None:
        self.jwks_uri = jwks_uri
        self.store = store or MemoryStore()
        self.cache_ttl = cache_ttl
        self.algorithms = list(algorithms) if algorithms is not None else ["RS256", "ES256", "HS256"]
        self.audience = audience
        self.issuer = issuer
        self.static_jwks = static_jwks
        self.hmac_secret = hmac_secret
        self._fetcher = fetcher

    async def get_jwks(self, force_refresh: bool = False) -> Dict[str, Any]:
        if self.static_jwks is not None:
            return self.static_jwks
        if not self.jwks_uri:
            raise TokenVerificationError("No jwks_uri or static_jwks configured")

        cache_key = f"jwks:{self.jwks_uri}"
        if not force_refresh:
            cached = await self.store.get(cache_key)
            if isinstance(cached, dict) and "keys" in cached:
                return cached

        if self._fetcher is not None:
            jwks = await self._fetcher(self.jwks_uri)
        else:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(self.jwks_uri)
                resp.raise_for_status()
                jwks = resp.json()

        await self.store.set(cache_key, jwks, ttl=self.cache_ttl)
        return jwks

    def _decode_with_key(self, token: str, key: Any, algs: List[str]) -> Dict[str, Any]:
        options = {"verify_aud": self.audience is not None}
        return jwt.decode(
            token,
            key=key,
            algorithms=algs,
            audience=self.audience,
            issuer=self.issuer,
            options=options,
        )

    async def verify(self, token: str) -> Dict[str, Any]:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise TokenVerificationError(f"Invalid JWT header: {exc}") from exc

        alg = header.get("alg", "")
        if alg not in self.algorithms:
            raise TokenVerificationError(f"Disallowed JWT algorithm: {alg!r}")

        if alg.startswith("HS") and self.hmac_secret is not None:
            try:
                return self._decode_with_key(token, self.hmac_secret, [alg])
            except jwt.PyJWTError as exc:
                raise TokenVerificationError(f"JWT verification failed: {exc}") from exc

        kid = header.get("kid")
        jwks = await self.get_jwks(force_refresh=False)
        jwk_dict = _find_jwk(jwks, kid)
        if jwk_dict is None and self.jwks_uri and self.static_jwks is None:
            jwks = await self.get_jwks(force_refresh=True)
            jwk_dict = _find_jwk(jwks, kid)

        if jwk_dict is None:
            raise TokenVerificationError(f"No matching JWK found for kid={kid!r}")

        try:
            key = jwt.PyJWK.from_dict(jwk_dict).key
            return self._decode_with_key(token, key, [alg])
        except jwt.PyJWTError as exc:
            raise TokenVerificationError(f"JWT verification failed: {exc}") from exc


def _find_jwk(jwks: Dict[str, Any], kid: Optional[str]) -> Optional[Dict[str, Any]]:
    keys = jwks.get("keys", [])
    if not isinstance(keys, list):
        return None
    if kid is None:
        return keys[0] if len(keys) == 1 else None
    for k in keys:
        if isinstance(k, dict) and k.get("kid") == kid:
            return k
    return None


def _extract_user_attr(user: Any, claim: str, singular_fallback: Optional[str] = None) -> List[str]:
    if isinstance(user, dict):
        val = user.get(claim)
        if val is None and singular_fallback:
            val = user.get(singular_fallback)
    else:
        val = getattr(user, claim, None)
        if val is None and singular_fallback:
            val = getattr(user, singular_fallback, None)

    if val is None:
        return []
    if isinstance(val, str):
        return [val]
    if isinstance(val, (list, tuple, set, frozenset)):
        return [str(v) for v in val]
    return []


def require_role(
    *roles: str,
    user_key: str = "user",
    roles_claim: str = "roles",
) -> Callable:
    """
    RBAC middleware requiring the authenticated user in `request.state[user_key]`
    to hold at least one of `roles`.
    """
    required = set(roles)

    async def middleware(request: FastRequest, call_next: Callable):
        user = request.state.get(user_key)
        if user is None:
            return FastJSONResponse({"error": "Unauthorized"}, status=401)
        if not required:
            return await call_next(request)
        user_roles = set(_extract_user_attr(user, roles_claim, singular_fallback="role"))
        if user_roles & required:
            return await call_next(request)
        return FastJSONResponse(
            {"error": "Forbidden", "required_roles": sorted(required)},
            status=403,
        )

    return middleware


def require_permission(
    *perms: str,
    user_key: str = "user",
    perms_claim: str = "permissions",
) -> Callable:
    """
    RBAC middleware requiring the authenticated user in `request.state[user_key]`
    to hold ALL specified `perms`.
    """
    required = set(perms)

    async def middleware(request: FastRequest, call_next: Callable):
        user = request.state.get(user_key)
        if user is None:
            return FastJSONResponse({"error": "Unauthorized"}, status=401)
        user_perms = set(_extract_user_attr(user, perms_claim, singular_fallback="permission"))
        if required.issubset(user_perms):
            return await call_next(request)
        return FastJSONResponse(
            {"error": "Forbidden", "required_permissions": sorted(required)},
            status=403,
        )

    return middleware


@dataclass
class RotatedToken:
    """Result of issuing or rotating a refresh token."""

    token: str
    subject: str
    family_id: str
    generation: int
    meta: Dict[str, Any] = field(default_factory=dict)


class RefreshTokenManager:
    """
    Store-backed refresh token manager with single-use rotation and reuse detection.
    Replaying a previously rotated token immediately revokes the entire token family.
    """

    def __init__(
        self,
        store: Optional[Store] = None,
        ttl: float = 30 * 86400.0,
        prefix: str = "rt",
    ) -> None:
        self.store = store or MemoryStore()
        self.ttl = ttl
        self.prefix = prefix

    def _tok_key(self, token: str) -> str:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        return f"{self.prefix}:tok:{digest}"

    def _fam_key(self, family_id: str) -> str:
        return f"{self.prefix}:fam:{family_id}"

    async def issue(
        self,
        subject: str,
        meta: Optional[Dict[str, Any]] = None,
        ttl: Optional[float] = None,
    ) -> RotatedToken:
        effective_ttl = self.ttl if ttl is None else ttl
        family_id = secrets.token_urlsafe(16)
        token = f"rt_{secrets.token_urlsafe(32)}"
        tok_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        meta_copy = dict(meta) if meta else {}

        await self.store.set(
            self._fam_key(family_id),
            {
                "subject": subject,
                "current_hash": tok_hash,
                "generation": 1,
                "revoked": False,
                "ttl": effective_ttl,
            },
            ttl=effective_ttl,
        )
        await self.store.set(
            self._tok_key(token),
            {
                "family_id": family_id,
                "subject": subject,
                "generation": 1,
                "used": False,
                "meta": meta_copy,
                "issued_at": time.time(),
            },
            ttl=effective_ttl,
        )
        return RotatedToken(
            token=token,
            subject=subject,
            family_id=family_id,
            generation=1,
            meta=meta_copy,
        )

    async def rotate(self, token: str) -> RotatedToken:
        rec = await self.store.get(self._tok_key(token))
        if not isinstance(rec, dict):
            raise RefreshTokenError("Invalid or expired refresh token")

        family_id = rec["family_id"]
        fam = await self.store.get(self._fam_key(family_id))
        if not isinstance(fam, dict) or fam.get("revoked"):
            raise TokenReuseError("Refresh token family has been revoked")

        tok_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        if rec.get("used") or not hmac.compare_digest(fam.get("current_hash", ""), tok_hash):
            await self.revoke_family(family_id)
            raise TokenReuseError("Refresh token reuse detected; token family revoked")

        effective_ttl = fam.get("ttl", self.ttl)
        new_gen = int(fam["generation"]) + 1
        new_token = f"rt_{secrets.token_urlsafe(32)}"
        new_hash = hashlib.sha256(new_token.encode("utf-8")).hexdigest()
        meta_copy = dict(rec.get("meta") or {})

        rec["used"] = True
        await self.store.set(self._tok_key(token), rec, ttl=effective_ttl)

        fam["current_hash"] = new_hash
        fam["generation"] = new_gen
        await self.store.set(self._fam_key(family_id), fam, ttl=effective_ttl)

        await self.store.set(
            self._tok_key(new_token),
            {
                "family_id": family_id,
                "subject": fam["subject"],
                "generation": new_gen,
                "used": False,
                "meta": meta_copy,
                "issued_at": time.time(),
            },
            ttl=effective_ttl,
        )
        return RotatedToken(
            token=new_token,
            subject=fam["subject"],
            family_id=family_id,
            generation=new_gen,
            meta=meta_copy,
        )

    async def revoke_family(self, family_id: str) -> None:
        fam = await self.store.get(self._fam_key(family_id))
        if isinstance(fam, dict):
            fam["revoked"] = True
            await self.store.set(
                self._fam_key(family_id),
                fam,
                ttl=fam.get("ttl", self.ttl),
            )

    async def revoke(self, token: str) -> bool:
        rec = await self.store.get(self._tok_key(token))
        if not isinstance(rec, dict):
            return False
        await self.revoke_family(rec["family_id"])
        return True


__all__ = [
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
]

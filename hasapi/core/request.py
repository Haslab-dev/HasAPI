"""
KilatPy / HasAPI Fast Request - Minimal lazy request object for hot path.
"""

from __future__ import annotations
import orjson
from typing import Dict, Any, Optional, List, Callable
from urllib.parse import parse_qs


class FastRequest:
    """
    Minimal request object optimized for speed.
    Everything beyond method/path/query_string is lazy-loaded on first access.
    """

    __slots__ = (
        "method",
        "path",
        "query_string",
        "path_params",
        "domain_params",
        "state",
        "_headers_raw",
        "_headers",
        "_query_params",
        "_cookies",
        "_body",
        "_json",
        "_receive",
        "_scope",
        "_rsgi_proto",
        "_app",
    )

    def __init__(
        self,
        method: str,
        path: str,
        headers_raw: Optional[List[tuple]] = None,
        query_string: Any = b"",
        body: Optional[bytes] = None,
        receive: Optional[Callable] = None,
        scope: Optional[dict] = None,
        path_params: Optional[Dict[str, str]] = None,
        rsgi_proto: Any = None,
        domain_params: Optional[Dict[str, str]] = None,
    ):
        self.method = method
        self.path = path
        self.query_string = query_string
        self.path_params = path_params if path_params is not None else {}
        self.domain_params = domain_params if domain_params is not None else {}
        self.state: Dict[str, Any] = {}

        self._headers_raw = headers_raw if headers_raw is not None else []
        self._headers: Optional[Dict[str, str]] = None
        self._query_params: Optional[Dict[str, str]] = None
        self._cookies: Optional[Dict[str, str]] = None
        self._body = body
        self._json: Any = None
        self._receive = receive
        self._scope = scope
        self._rsgi_proto = rsgi_proto
        self._app: Any = None

    @classmethod
    def from_scope(cls, scope: dict, receive: Callable) -> "FastRequest":
        return cls(
            method=scope["method"],
            path=scope["path"],
            headers_raw=scope.get("headers", []),
            query_string=scope.get("query_string", b""),
            receive=receive,
            scope=scope,
        )

    @classmethod
    def from_rsgi(cls, scope: Any, proto: Any) -> "FastRequest":
        """Zero-dict-overhead constructor for Granian RSGI native Rust transport."""
        req = cls(
            method=scope.method,
            path=scope.path,
            query_string=scope.query_string,
            rsgi_proto=proto,
        )
        req._scope = scope
        return req

    @classmethod
    def from_transport(
        cls,
        method: str,
        path: str,
        headers: Dict[str, str],
        query_string: str,
        body: bytes,
        path_params: Optional[Dict[str, str]] = None,
    ) -> "FastRequest":
        req = cls(
            method=method,
            path=path,
            query_string=query_string.encode() if isinstance(query_string, str) else query_string,
            body=body,
            path_params=path_params,
        )
        req._headers = headers
        return req

    @property
    def headers(self) -> Dict[str, str]:
        if self._headers is None:
            if self._rsgi_proto is not None and self._scope is not None:
                self._headers = {k.lower(): v for k, v in self._scope.headers.items()}
            else:
                self._headers = {
                    (k.decode("latin-1") if isinstance(k, bytes) else k).lower(): (
                        v.decode("latin-1") if isinstance(v, bytes) else v
                    )
                    for k, v in self._headers_raw
                }
        return self._headers

    @property
    def query_params(self) -> Dict[str, str]:
        if self._query_params is None:
            if self.query_string:
                qs = (
                    self.query_string.decode("latin-1")
                    if isinstance(self.query_string, bytes)
                    else self.query_string
                )
                parsed = parse_qs(qs, keep_blank_values=True)
                self._query_params = {
                    k: v[0] if len(v) == 1 else v for k, v in parsed.items()
                }
            else:
                self._query_params = {}
        return self._query_params

    @property
    def cookies(self) -> Dict[str, str]:
        if self._cookies is None:
            raw = self.headers.get("cookie", "")
            cookies: Dict[str, str] = {}
            if raw:
                for part in raw.split(";"):
                    if "=" in part:
                        k, v = part.split("=", 1)
                        cookies[k.strip()] = v.strip()
            self._cookies = cookies
        return self._cookies

    def param(self, name: str, default: Optional[str] = None) -> Optional[str]:
        return self.path_params.get(name, default)

    def query(self, name: str, default: Optional[str] = None) -> Optional[str]:
        return self.query_params.get(name, default)

    def cookie(self, name: str, default: Optional[str] = None) -> Optional[str]:
        return self.cookies.get(name, default)

    async def body(self) -> bytes:
        if self._body is None:
            if self._rsgi_proto is not None:
                self._body = await self._rsgi_proto()
            elif self._receive is None:
                self._body = b""
            else:
                chunks = []
                while True:
                    message = await self._receive()
                    chunks.append(message.get("body", b""))
                    if not message.get("more_body", False):
                        break
                self._body = b"".join(chunks)
        return self._body

    async def json(self) -> Any:
        if self._json is None:
            body = await self.body()
            self._json = orjson.loads(body) if body else {}
        return self._json

    async def bind_model(self, model_cls: Any) -> Any:
        """Validate JSON body into a Pydantic v2 BaseModel (native Rust pydantic-core) or raise HTTPException(422)."""
        from ..exceptions import HTTPException

        raw = await self.body()
        try:
            if hasattr(model_cls, "model_validate_json"):
                return model_cls.model_validate_json(raw or b"{}")
            data = await self.json()
            return model_cls(**data)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc))

    async def form(self) -> Dict[str, str]:
        raw = (await self.body()).decode("utf-8", errors="replace")
        parsed = parse_qs(raw, keep_blank_values=True)
        return {k: v[0] if len(v) == 1 else v for k, v in parsed.items()}

    async def text(self) -> str:
        body = await self.body()
        return body.decode("utf-8")

    def get_header(self, name: str, default: Optional[str] = None) -> Optional[str]:
        return self.headers.get(name.lower(), default)

    def get_query(self, name: str, default: Optional[str] = None) -> Optional[str]:
        return self.query_params.get(name, default)

    def render(self, name: str, data: Optional[Dict[str, Any]] = None, status: int = 200) -> Any:
        """Render a view template using the application's configured ViewEngine."""
        if self._app is None:
            raise RuntimeError("Request is not bound to an application instance")
        return self._app.render(name, data, status=status)

    @property
    def content_type(self) -> str:
        ct = self.get_header("content-type", "") or ""
        return ct.split(";")[0].strip()

    @property
    def client(self) -> Optional[tuple]:
        if isinstance(self._scope, dict):
            return self._scope.get("client")
        if self._scope is not None and hasattr(self._scope, "client"):
            return self._scope.client
        return None

    def __repr__(self) -> str:
        return f"FastRequest({self.method} {self.path})"

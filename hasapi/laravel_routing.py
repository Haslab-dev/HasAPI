"""
KilatPy Laravel-Style Web Routing

Provides:
- Fluent route registration (`@app.get(...).name(...).where_number(...)`)
- Named route URL generation (`app.url`, `app.signed_url`) & `signed()` middleware
- Parameter constraints (`where_number`, `where_alpha`, `where_uuid`, `where_in`, `where`)
- Boot-time optional parameter expansion (`/users/{id?}` -> `/users`, `/users/{id}`)
- Resource & API resource routing (`app.resource`, `app.api_resource`)
- Domain/subdomain routing (`app.domain("{tenant}.example.com")`)
- HTTP method override middleware (`method_override()`)
- Route inspection (`app.routes()`)
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Pattern,
    Sequence,
    Tuple,
    Union,
)
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from .core.request import FastRequest
from .core.response import FastProblemResponse
from .core.router import ALL_METHODS, CompiledRoute, _inspect_handler, _normalize_segment


_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_OVERRIDE_METHODS = frozenset(("PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"))
_PARAM_TOKEN_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\??\}|:([A-Za-z_][A-Za-z0-9_]*)\??|\[([A-Za-z_][A-Za-z0-9_]*)\]")


def _is_ascii_digits(val: str) -> bool:
    return bool(val) and val.isascii() and val.isdigit()


def _is_ascii_alpha(val: str) -> bool:
    return bool(val) and val.isascii() and val.isalpha()


def _is_ascii_uuid(val: str) -> bool:
    if len(val) != 36:
        return False
    if val[8] != "-" or val[13] != "-" or val[18] != "-" or val[23] != "-":
        return False
    for i, ch in enumerate(val):
        if i in (8, 13, 18, 23):
            continue
        if ch not in _HEX_CHARS:
            return False
    return True


@dataclass(slots=True)
class _ConstraintCheck:
    kind: str  # "number" | "alpha" | "uuid" | "in" | "regex"
    spec: Any  # None | frozenset | Pattern
    raw_spec: Any = None

    def matches(self, value: str) -> bool:
        if self.kind == "number":
            return _is_ascii_digits(value)
        if self.kind == "alpha":
            return _is_ascii_alpha(value)
        if self.kind == "uuid":
            return _is_ascii_uuid(value)
        if self.kind == "in":
            return value in self.spec
        if self.kind == "regex":
            return self.spec.match(value) is not None
        return True


def _build_constraint(kind: str, raw: Any = None) -> _ConstraintCheck:
    if kind in ("number", "alpha", "uuid"):
        return _ConstraintCheck(kind=kind, spec=None, raw_spec=kind)
    if kind == "in":
        vals = frozenset(str(v) for v in raw)
        return _ConstraintCheck(kind="in", spec=vals, raw_spec=sorted(vals))
    if kind == "regex":
        compiled = re.compile(f"^(?:{raw})$")
        return _ConstraintCheck(kind="regex", spec=compiled, raw_spec=raw)
    raise ValueError(f"Unknown constraint kind: {kind}")


def expand_optional_path(path: str) -> List[str]:
    """
    Expand optional parameters at boot-time.
    e.g. '/users/{id?}' -> ['/users', '/users/{id}']
         '/users/:id?'  -> ['/users', '/users/:id']
         '/posts/{year?}/{month?}' -> ['/posts', '/posts/{year}', '/posts/{year}/{month}']
    """
    if not path.startswith("/"):
        path = "/" + path

    segments = [s for s in path.split("/") if s]
    if not segments:
        return ["/"]

    def _is_optional(seg: str) -> Tuple[bool, str]:
        if seg.startswith("{") and seg.endswith("?}") and len(seg) > 3:
            return True, "{" + seg[1:-2] + "}"
        if seg.startswith(":") and seg.endswith("?") and len(seg) > 2:
            return True, seg[:-1]
        return False, seg

    # Find first optional segment; trailing optional segments expand progressively
    opt_indices = [i for i, s in enumerate(segments) if _is_optional(s)[0]]
    if not opt_indices:
        return [path]

    first_opt = opt_indices[0]
    base_segments = segments[:first_opt]
    results: List[str] = ["/" + "/".join(base_segments) if base_segments else "/"]

    current = list(base_segments)
    for seg in segments[first_opt:]:
        _, clean_seg = _is_optional(seg)
        current.append(clean_seg)
        results.append("/" + "/".join(current))

    return results


def _compile_domain_pattern(host_pattern: str) -> Tuple[Pattern[str], Tuple[str, ...]]:
    """Compile a host pattern like '{tenant}.example.com' into a regex."""
    param_names: List[str] = []
    parts: List[str] = ["^"]
    pos = 0
    for m in re.finditer(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", host_pattern):
        parts.append(re.escape(host_pattern[pos : m.start()]))
        pname = m.group(1)
        param_names.append(pname)
        parts.append(f"(?P<{pname}>[^.]+)")
        pos = m.end()
    parts.append(re.escape(host_pattern[pos:]))
    parts.append("$")
    return re.compile("".join(parts), re.IGNORECASE), tuple(param_names)


@dataclass
class RouteMeta:
    """Metadata for a registered route (supports naming, constraints, domain, optional params)."""

    path: str
    methods: List[str]
    handler: Callable
    name: Optional[str] = None
    domain: Optional[str] = None
    constraints: Dict[str, _ConstraintCheck] = field(default_factory=dict)
    compiled_routes: List[CompiledRoute] = field(default_factory=list)
    _compiled: bool = False

    def constraint_summary(self) -> Dict[str, Any]:
        return {k: v.raw_spec for k, v in self.constraints.items()}


@dataclass(slots=True)
class _DomainRouteEntry:
    meta: RouteMeta
    domain_regex: Pattern[str]
    methods: frozenset
    path_regex: Pattern[str]
    param_names: Tuple[str, ...]
    is_async: bool
    takes_request: bool
    has_kwargs: bool


def _path_to_regex(path: str) -> Tuple[Pattern[str], Tuple[str, ...]]:
    segments = [s for s in path.split("/") if s]
    if not segments:
        return re.compile("^/$"), ()
    parts: List[str] = ["^"]
    params: List[str] = []
    for seg in segments:
        kind, val = _normalize_segment(seg)
        if kind == "wildcard":
            pname = val or "filepath"
            params.append(pname)
            parts.append(f"/(?P<{pname}>.*)")
            break
        elif kind == "param":
            pname = val or "param"
            params.append(pname)
            parts.append(f"/(?P<{pname}>[^/]+)")
        else:
            parts.append("/" + re.escape(seg))
    parts.append("$")
    return re.compile("".join(parts)), tuple(params)


class RouteDecorator:
    """
    Fluent route decorator returned by `@app.get(...)`, `@app.post(...)`, etc.
    Supports both `@app.get("/users/{id}", name="users.show")`
    and `@app.get("/users/{id}").name("users.show").where_number("id")`.
    """

    def __init__(
        self,
        registry: "LaravelRouteRegistry",
        path: str,
        methods: List[str],
        name: Optional[str] = None,
        domain: Optional[str] = None,
    ) -> None:
        self._registry = registry
        self._path = path
        self._methods = methods
        self._name = name
        self._domain = domain
        self._constraints: Dict[str, _ConstraintCheck] = {}

    def name(self, route_name: str) -> "RouteDecorator":
        self._name = route_name
        return self

    def where_number(self, *params: str) -> "RouteDecorator":
        for p in params:
            self._constraints[p] = _build_constraint("number")
        return self

    def where_alpha(self, *params: str) -> "RouteDecorator":
        for p in params:
            self._constraints[p] = _build_constraint("alpha")
        return self

    def where_uuid(self, *params: str) -> "RouteDecorator":
        for p in params:
            self._constraints[p] = _build_constraint("uuid")
        return self

    def where_in(self, param: str, values: Sequence[str]) -> "RouteDecorator":
        self._constraints[param] = _build_constraint("in", values)
        return self

    def where(
        self,
        param: Union[str, Dict[str, str]],
        pattern: Optional[str] = None,
    ) -> "RouteDecorator":
        if isinstance(param, dict):
            for k, v in param.items():
                self._constraints[k] = _build_constraint("regex", v)
        else:
            if pattern is None:
                raise ValueError("pattern is required when param is a string")
            self._constraints[param] = _build_constraint("regex", pattern)
        return self

    def __call__(self, handler: Callable) -> Callable:
        meta = RouteMeta(
            path=self._path,
            methods=list(self._methods),
            handler=handler,
            name=self._name,
            domain=self._domain,
            constraints=dict(self._constraints),
        )
        self._registry.register(meta)
        return handler


class RouteHandle:
    """Fluent handle for already-registered routes (e.g. `app.view`, `app.redirect`)."""

    def __init__(self, registry: "LaravelRouteRegistry", meta: RouteMeta) -> None:
        self._registry = registry
        self._meta = meta

    def name(self, route_name: str) -> "RouteHandle":
        self._registry.set_route_name(self._meta, route_name)
        return self

    def where_number(self, *params: str) -> "RouteHandle":
        for p in params:
            self._meta.constraints[p] = _build_constraint("number")
        return self

    def where_alpha(self, *params: str) -> "RouteHandle":
        for p in params:
            self._meta.constraints[p] = _build_constraint("alpha")
        return self

    def where_uuid(self, *params: str) -> "RouteHandle":
        for p in params:
            self._meta.constraints[p] = _build_constraint("uuid")
        return self

    def where_in(self, param: str, values: Sequence[str]) -> "RouteHandle":
        self._meta.constraints[param] = _build_constraint("in", values)
        return self

    def where(
        self,
        param: Union[str, Dict[str, str]],
        pattern: Optional[str] = None,
    ) -> "RouteHandle":
        if isinstance(param, dict):
            for k, v in param.items():
                self._meta.constraints[k] = _build_constraint("regex", v)
        else:
            if pattern is None:
                raise ValueError("pattern is required when param is a string")
            self._meta.constraints[param] = _build_constraint("regex", pattern)
        return self


class DomainGroup:
    """Domain-scoped route group created via `app.domain("{tenant}.example.com")`."""

    def __init__(self, app: Any, host_pattern: str) -> None:
        self._app = app
        self._host_pattern = host_pattern

    def route(
        self,
        path: str,
        methods: Optional[List[str]] = None,
        name: Optional[str] = None,
    ) -> RouteDecorator:
        return RouteDecorator(
            self._app._laravel_registry,
            path=path,
            methods=methods or ["GET"],
            name=name,
            domain=self._host_pattern,
        )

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

    def redirect(
        self,
        from_path: str,
        to_path: str,
        status: int = 302,
        name: Optional[str] = None,
    ) -> RouteHandle:
        return self._app.redirect(from_path, to_path, status=status, name=name, domain=self._host_pattern)

    def view(
        self,
        path: str,
        template: str,
        data: Optional[Dict[str, Any]] = None,
        name: Optional[str] = None,
    ) -> RouteHandle:
        return self._app.view(path, template, data=data, name=name, domain=self._host_pattern)


class LaravelRouteRegistry:
    """
    Central registry for Laravel-style route metadata, named URLs,
    parameter constraints, optional params, and domain routing.
    """

    def __init__(self, engine: Any) -> None:
        self._engine = engine
        self._metas: List[RouteMeta] = []
        self._named: Dict[str, RouteMeta] = {}
        self._constraints_by_route_id: Dict[int, Dict[str, _ConstraintCheck]] = {}
        self._domain_entries: List[_DomainRouteEntry] = []
        self._compiled = False

    @property
    def has_domain_routes(self) -> bool:
        return bool(self._domain_entries)

    def set_route_name(self, meta: RouteMeta, name: str) -> None:
        if meta.name and self._named.get(meta.name) is meta:
            del self._named[meta.name]
        meta.name = name
        self._named[name] = meta

    def register(self, meta: RouteMeta) -> RouteMeta:
        self._metas.append(meta)
        if meta.name:
            self._named[meta.name] = meta
        if self._compiled or self._engine._compiled:
            self._compile_meta(meta)
        return meta

    def _compile_meta(self, meta: RouteMeta) -> None:
        if meta._compiled:
            return
        meta._compiled = True
        expanded = expand_optional_path(meta.path)

        if meta.domain:
            domain_regex, _ = _compile_domain_pattern(meta.domain)
            expanded_methods = set()
            for m in meta.methods:
                mu = m.upper()
                if mu in ("ALL", "*"):
                    expanded_methods.update(ALL_METHODS)
                else:
                    expanded_methods.add(mu)
            methods_frozen = frozenset(expanded_methods)
            is_async, takes_request, has_kwargs = _inspect_handler(meta.handler)
            for p in expanded:
                path_regex, pnames = _path_to_regex(p)
                self._domain_entries.append(
                    _DomainRouteEntry(
                        meta=meta,
                        domain_regex=domain_regex,
                        methods=methods_frozen,
                        path_regex=path_regex,
                        param_names=pnames,
                        is_async=is_async,
                        takes_request=takes_request,
                        has_kwargs=has_kwargs,
                    )
                )
            return

        for p in expanded:
            cr = self._engine.router.add_route(p, meta.handler, meta.methods)
            meta.compiled_routes.append(cr)
            if meta.constraints:
                self._constraints_by_route_id[id(cr)] = meta.constraints

    def compile(self) -> None:
        for meta in self._metas:
            self._compile_meta(meta)
        self._compiled = True

    def check_constraints(self, route: CompiledRoute, params: Dict[str, str]) -> bool:
        if not params:
            return True
        checks = self._constraints_by_route_id.get(id(route))
        if not checks:
            return True
        for pname, checker in checks.items():
            if pname in params and not checker.matches(params[pname]):
                return False
        return True

    def match_domain(
        self,
        request: FastRequest,
    ) -> Optional[Tuple[RouteMeta, _DomainRouteEntry, Dict[str, str], Dict[str, str]]]:
        host = (request.get_header("host") or "").split(":", 1)[0].strip()
        if not host:
            return None
        method = request.method.upper()
        path = request.path

        for entry in self._domain_entries:
            if method not in entry.methods:
                continue
            dm = entry.domain_regex.match(host)
            if dm is None:
                continue
            pm = entry.path_regex.match(path)
            if pm is None:
                continue
            path_params = pm.groupdict()
            domain_params = dm.groupdict()
            # Validate constraints against combined params
            checks = entry.meta.constraints
            if checks:
                combined = {**domain_params, **path_params}
                ok = True
                for pname, checker in checks.items():
                    if pname in combined and not checker.matches(combined[pname]):
                        ok = False
                        break
                if not ok:
                    continue
            return entry.meta, entry, path_params, domain_params
        return None

    def url(self, name: str, params: Optional[Dict[str, Any]] = None) -> str:
        meta = self._named.get(name)
        if meta is None:
            raise KeyError(f"Route '{name}' not found")

        provided = dict(params) if params else {}
        used_keys: set[str] = set()

        segments = [s for s in meta.path.split("/") if s]
        out_segments: List[str] = []

        for seg in segments:
            # Optional {param?} or :param?
            if seg.startswith("{") and seg.endswith("?}") and len(seg) > 3:
                pname = seg[1:-2]
                if pname in provided and provided[pname] is not None:
                    out_segments.append(quote(str(provided[pname]), safe=""))
                    used_keys.add(pname)
                continue
            if seg.startswith(":") and seg.endswith("?") and len(seg) > 2:
                pname = seg[1:-1]
                if pname in provided and provided[pname] is not None:
                    out_segments.append(quote(str(provided[pname]), safe=""))
                    used_keys.add(pname)
                continue

            kind, val = _normalize_segment(seg)
            if kind == "param" and val:
                if val not in provided or provided[val] is None:
                    raise ValueError(f"Missing required parameter '{val}' for route '{name}'")
                out_segments.append(quote(str(provided[val]), safe=""))
                used_keys.add(val)
            elif kind == "wildcard" and val:
                if val not in provided or provided[val] is None:
                    raise ValueError(f"Missing required parameter '{val}' for route '{name}'")
                out_segments.append(str(provided[val]).lstrip("/"))
                used_keys.add(val)
            else:
                out_segments.append(seg)

        built_path = "/" + "/".join(out_segments) if out_segments else "/"

        extra = [(k, str(v)) for k, v in provided.items() if k not in used_keys and v is not None]
        if extra:
            return f"{built_path}?{urlencode(extra)}"
        return built_path

    def signed_url(
        self,
        name: str,
        params: Optional[Dict[str, Any]] = None,
        expires_in: Optional[int] = 900,
        secret: Optional[Union[str, bytes]] = None,
    ) -> str:
        if secret is None:
            raise ValueError("secret is required for signed_url")
        secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else secret

        base = self.url(name, params)
        parsed = urlsplit(base)
        qparams = parse_qsl(parsed.query, keep_blank_values=True)
        if expires_in is not None:
            qparams.append(("expires", str(int(time.time()) + int(expires_in))))

        canonical_qs = urlencode(sorted(qparams))
        payload = f"{parsed.path}?{canonical_qs}" if canonical_qs else parsed.path
        sig = hmac.new(secret_bytes, payload.encode("utf-8"), hashlib.sha256).hexdigest()

        qparams.append(("signature", sig))
        return f"{parsed.path}?{urlencode(qparams)}"

    def routes(self) -> List[Dict[str, Any]]:
        result: List[Dict[str, Any]] = []
        for meta in self._metas:
            constraints = meta.constraint_summary()
            expanded_methods: List[str] = []
            for m in meta.methods:
                mu = m.upper()
                if mu in ("ALL", "*"):
                    expanded_methods.extend(ALL_METHODS)
                else:
                    expanded_methods.append(mu)
            for method in expanded_methods:
                result.append(
                    {
                        "method": method,
                        "path": meta.path,
                        "name": meta.name,
                        "domain": meta.domain,
                        "constraints": dict(constraints),
                    }
                )
        return result


def signed(secret: Union[str, bytes]) -> Callable:
    """
    Middleware verifying HMAC-SHA256 signed URLs generated by `app.signed_url(...)`.
    Returns RFC 7807 `403 Forbidden` FastProblemResponse on missing, expired, or invalid signature.
    """
    secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else secret

    async def middleware(request: FastRequest, call_next: Callable) -> Any:
        signature = request.query("signature")
        if not signature or not isinstance(signature, str):
            return FastProblemResponse(
                403,
                "Forbidden",
                "Missing URL signature",
                instance=request.path,
            )

        expires = request.query("expires")
        if expires is not None:
            try:
                exp_ts = int(expires)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return FastProblemResponse(
                    403,
                    "Forbidden",
                    "Invalid URL expiration timestamp",
                    instance=request.path,
                )
            if exp_ts < int(time.time()):
                return FastProblemResponse(
                    403,
                    "Forbidden",
                    "Signed URL has expired",
                    instance=request.path,
                )

        qs_raw = (
            request.query_string.decode("latin-1")
            if isinstance(request.query_string, bytes)
            else (request.query_string or "")
        )
        qparams = [(k, v) for k, v in parse_qsl(qs_raw, keep_blank_values=True) if k != "signature"]
        canonical_qs = urlencode(sorted(qparams))
        payload = f"{request.path}?{canonical_qs}" if canonical_qs else request.path
        expected = hmac.new(secret_bytes, payload.encode("utf-8"), hashlib.sha256).hexdigest()

        if not hmac.compare_digest(signature, expected):
            return FastProblemResponse(
                403,
                "Forbidden",
                "Invalid URL signature",
                instance=request.path,
            )

        return await call_next(request)

    return middleware


def method_override() -> Callable:
    """
    Middleware allowing HTML forms / clients to tunnel PUT, PATCH, DELETE, etc.
    via `POST` + `_method` form field or `X-HTTP-Method-Override` header.
    """

    async def middleware(request: FastRequest, call_next: Callable) -> Any:
        if request.method.upper() == "POST":
            override = request.get_header("x-http-method-override")
            if not override and request.content_type in ("application/x-www-form-urlencoded", ""):
                form_data = await request.form()
                val = form_data.get("_method")
                if isinstance(val, str):
                    override = val
            if override:
                cand = override.strip().upper()
                if cand in _OVERRIDE_METHODS:
                    request.method = cand
        return await call_next(request)

    return middleware

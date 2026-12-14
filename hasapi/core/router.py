"""
KilatPy / HasAPI Segment Radix/Trie Router with O(1) Static Map

Hot path requirements:
- O(1) per-method dict lookup for static routes
- Per-method segment radix/trie for dynamic (:param, [param], {param}) and wildcard (*filepath, {*filepath}) routes
- Zero regex compilation or execution at runtime
- Pre-bound handler metadata (is_async, takes_request, param_names)
"""

from __future__ import annotations
import asyncio
import inspect
from typing import Dict, List, Callable, Optional, Tuple, Any
from dataclasses import dataclass

ALL_METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD")


@dataclass(slots=True, frozen=True)
class CompiledRoute:
    """Immutable compiled route - created at startup, never modified at runtime."""
    path: str
    handler: Callable
    methods: frozenset
    param_names: tuple
    is_async: bool = True
    takes_request: bool = True
    has_kwargs: bool = False
    is_dynamic: bool = False


class _TrieNode:
    """Segment trie node for fast dynamic & wildcard route matching."""
    __slots__ = (
        "static_children",
        "param_child",
        "param_name",
        "wildcard_route",
        "wildcard_name",
        "route",
    )

    def __init__(self) -> None:
        self.static_children: Optional[Dict[str, _TrieNode]] = None
        self.param_child: Optional[_TrieNode] = None
        self.param_name: Optional[str] = None
        self.wildcard_route: Optional[CompiledRoute] = None
        self.wildcard_name: Optional[str] = None
        self.route: Optional[CompiledRoute] = None


def _normalize_segment(seg: str) -> Tuple[str, Optional[str]]:
    """
    Classify a path segment:
    - ('wildcard', name) for *name or {*name}
    - ('param', name) for :name, [name], {name}, {name:type}
    - ('static', seg) otherwise
    """
    if seg.startswith("{*") and seg.endswith("}"):
        return "wildcard", seg[2:-1] or "filepath"
    if seg.startswith("*"):
        return "wildcard", seg[1:] or "filepath"
    if seg.startswith(":") and len(seg) > 1:
        return "param", seg[1:]
    if seg.startswith("[") and seg.endswith("]") and len(seg) > 2:
        inner = seg[1:-1]
        if inner.startswith("..."):
            return "wildcard", inner[3:] or "filepath"
        return "param", inner
    if seg.startswith("{") and seg.endswith("}") and len(seg) > 2:
        inner = seg[1:-1]
        if ":" in inner:
            inner = inner.split(":", 1)[0]
        return "param", inner
    return "static", seg


def _inspect_handler(handler: Callable) -> Tuple[bool, bool, bool]:
    """Inspect handler once at startup: (is_async, takes_request, has_kwargs)."""
    is_async = inspect.iscoroutinefunction(handler)
    try:
        sig = inspect.signature(handler)
        params = list(sig.parameters.values())
    except (ValueError, TypeError):
        return is_async, True, False

    if not params:
        return is_async, False, False

    first = params[0]
    if first.kind == inspect.Parameter.VAR_KEYWORD:
        return is_async, False, True
    if first.name in ("request", "req", "ctx"):
        return is_async, True, len(params) > 1
    return is_async, False, True


class CachedRouter:
    """
    High-performance router with O(1) static map and per-method segment trie.
    Supports :param, [param], {param}, *wildcard, {*wildcard}, and ALL methods.
    """

    __slots__ = (
        "_static_by_method",
        "_tries",
        "_compiled",
        "_all_routes",
    )

    def __init__(self) -> None:
        self._static_by_method: Dict[str, Dict[str, CompiledRoute]] = {}
        self._tries: Dict[str, _TrieNode] = {}
        self._compiled = False
        self._all_routes: List[CompiledRoute] = []

    def add_route(
        self,
        path: str,
        handler: Callable,
        methods: List[str],
    ) -> CompiledRoute:
        if not path.startswith("/"):
            path = "/" + path

        expanded_methods = set()
        for m in methods:
            mu = m.upper()
            if mu == "ALL" or mu == "*":
                expanded_methods.update(ALL_METHODS)
            else:
                expanded_methods.add(mu)

        segments = [s for s in path.split("/") if s]
        param_names: List[str] = []
        is_dynamic = False

        for seg in segments:
            kind, val = _normalize_segment(seg)
            if kind in ("param", "wildcard"):
                is_dynamic = True
                if val:
                    param_names.append(val)

        is_async, takes_request, has_kwargs = _inspect_handler(handler)

        route = CompiledRoute(
            path=path,
            handler=handler,
            methods=frozenset(expanded_methods),
            param_names=tuple(param_names),
            is_async=is_async,
            takes_request=takes_request,
            has_kwargs=has_kwargs,
            is_dynamic=is_dynamic,
        )

        self._all_routes.append(route)
        # Allow incremental registration even if compile() was called earlier
        if self._compiled:
            self._insert_route(route)
        return route

    def _insert_route(self, route: CompiledRoute) -> None:
        if not route.is_dynamic:
            for method in route.methods:
                table = self._static_by_method.get(method)
                if table is None:
                    table = {}
                    self._static_by_method[method] = table
                table[route.path] = route
            return

        segments = [s for s in route.path.split("/") if s]
        for method in route.methods:
            root = self._tries.get(method)
            if root is None:
                root = _TrieNode()
                self._tries[method] = root

            node = root
            wildcard_set = False
            for seg in segments:
                kind, val = _normalize_segment(seg)
                if kind == "wildcard":
                    node.wildcard_route = route
                    node.wildcard_name = val or "filepath"
                    wildcard_set = True
                    break
                elif kind == "param":
                    if node.param_child is None:
                        node.param_child = _TrieNode()
                        node.param_name = val
                    node = node.param_child
                else:
                    if node.static_children is None:
                        node.static_children = {}
                    nxt = node.static_children.get(seg)
                    if nxt is None:
                        nxt = _TrieNode()
                        node.static_children[seg] = nxt
                    node = nxt

            if not wildcard_set:
                node.route = route

    def compile(self) -> None:
        if self._compiled:
            return
        for route in self._all_routes:
            self._insert_route(route)
        self._compiled = True

    def match(
        self,
        method: str,
        path: str,
    ) -> Tuple[Optional[CompiledRoute], Dict[str, str]]:
        """
        HOT PATH:
        1. O(1) static dict lookup by method -> path
        2. Segment trie traversal for dynamic & wildcard routes
        """
        # 1. Static O(1) lookup
        static_table = self._static_by_method.get(method)
        if static_table is not None:
            route = static_table.get(path)
            if route is not None:
                return route, {}

        # 2. Segment trie lookup
        root = self._tries.get(method)
        if root is None:
            return None, {}

        segments = [s for s in path.split("/") if s]
        params: Dict[str, str] = {}
        matched = self._match_trie(root, segments, 0, params)
        if matched is not None:
            return matched, params
        return None, {}

    def _match_trie(
        self,
        node: _TrieNode,
        segments: List[str],
        idx: int,
        params: Dict[str, str],
    ) -> Optional[CompiledRoute]:
        if idx == len(segments):
            if node.route is not None:
                return node.route
            if node.wildcard_route is not None:
                params[node.wildcard_name or "filepath"] = ""
                return node.wildcard_route
            return None

        seg = segments[idx]

        # Static child has highest priority
        if node.static_children is not None:
            child = node.static_children.get(seg)
            if child is not None:
                res = self._match_trie(child, segments, idx + 1, params)
                if res is not None:
                    return res

        # Param child next
        if node.param_child is not None:
            pname = node.param_name or "param"
            params[pname] = seg
            res = self._match_trie(node.param_child, segments, idx + 1, params)
            if res is not None:
                return res
            params.pop(pname, None)

        # Wildcard fallback
        if node.wildcard_route is not None:
            params[node.wildcard_name or "filepath"] = "/".join(segments[idx:])
            return node.wildcard_route

        return None

    def get_all_routes(self) -> List[CompiledRoute]:
        return self._all_routes.copy()

    def get_routes_by_method(self, method: str) -> List[CompiledRoute]:
        mu = method.upper()
        return [r for r in self._all_routes if mu in r.methods]

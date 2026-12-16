"""
KilatView - Blade-inspired Templating Engine for KilatPy.

Features:
- Pure Python stdlib (zero external dependencies)
- Path-traversal protection
- Lexer + Parser -> Flat AST Nodes + `list[str]` join Renderer
- Production AST cache with optional `reload=True` mtime invalidation
- Auto-XSS escaping `{{ expr }}` (with dot-path & `??` nullish fallback)
- Raw output `{!! expr !!}`
- Control flow: `@if`, `@elseif`, `@else`, `@endif`, `@for ... @empty ... @endfor` (with `loop.index`, `loop.first`, `loop.last`)
- Layouts & Partials: `@extends`, `@section ... @endsection`, `@yield`, `@include`, `{{-- comment --}}`
- Built-in helpers: `route()`, `signed_route()`, `csrf_field()`, `method_field()`
- Circular `@extends` / `@include` detection and unclosed-tag compile errors
"""

from __future__ import annotations

import html
import re
import secrets
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union


class TemplateError(ValueError):
    """Base exception for template compilation and rendering errors."""


class TemplateSyntaxError(TemplateError):
    """Raised when a template contains invalid or unclosed syntax."""


class TemplateNotFoundError(TemplateError):
    """Raised when a template cannot be resolved."""


class SafeHTML(str):
    """String subclass that bypasses auto-XSS escaping in `{{ expr }}`."""


class _MissingType:
    __slots__ = ()

    def __bool__(self) -> bool:
        return False


_MISSING = _MissingType()


class ViewEngine(ABC):
    """Abstract base class for KilatPy view engines."""

    @abstractmethod
    def render(self, name: str, data: Optional[Dict[str, Any]] = None) -> str:
        """Render the named template with the given context data."""


# ---------------------------------------------------------------------------
# Expression Parser & Evaluator (no eval())
# ---------------------------------------------------------------------------

_EXPR_TOKEN_RE = re.compile(
    r"""
    \s*(?:
        (?P<OP>\?\?|==|!=|>=|<=|&&|\|\||[><!(),:{}\[\]])
      | (?P<STR>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')
      | (?P<NUM>\d+(?:\.\d+)?)
      | (?P<IDENT>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*)
      | (?P<EQ>=)
    )
    """,
    re.VERBOSE,
)


@dataclass(slots=True)
class _ExprParser:
    tokens: List[Tuple[str, str]]
    pos: int = 0

    def peek(self) -> Optional[Tuple[str, str]]:
        if self.pos < len(self.tokens):
            return self.tokens[self.pos]
        return None

    def consume(self) -> Tuple[str, str]:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def match(self, kind: str, val: Optional[str] = None) -> bool:
        tok = self.peek()
        if tok is None or tok[0] != kind:
            return False
        if val is not None and tok[1] != val:
            return False
        self.pos += 1
        return True


def _tokenize_expr(src: str) -> List[Tuple[str, str]]:
    tokens: List[Tuple[str, str]] = []
    pos = 0
    n = len(src)
    while pos < n:
        if src[pos].isspace():
            pos += 1
            continue
        m = _EXPR_TOKEN_RE.match(src, pos)
        if m is None:
            raise TemplateSyntaxError(f"Unexpected character in expression: {src[pos:]!r}")
        kind = m.lastgroup
        assert kind is not None
        tokens.append((kind, m.group(kind)))
        pos = m.end()
    return tokens


def _resolve_dot_path(ctx: Dict[str, Any], path: str) -> Any:
    parts = path.split(".")
    cur: Any = ctx.get(parts[0], _MISSING)
    if cur is _MISSING:
        return _MISSING
    for part in parts[1:]:
        if cur is None or cur is _MISSING:
            return _MISSING
        if isinstance(cur, dict):
            if part in cur:
                cur = cur[part]
            else:
                return _MISSING
        elif isinstance(cur, (list, tuple)) and part.isdigit():
            idx = int(part)
            if 0 <= idx < len(cur):
                cur = cur[idx]
            else:
                return _MISSING
        elif hasattr(cur, part):
            cur = getattr(cur, part)
        else:
            return _MISSING
    return cur


def _unquote(raw: str) -> str:
    inner = raw[1:-1]
    if "\\" not in inner:
        return inner
    return inner.encode("utf-8").decode("unicode_escape")


def _parse_expr_ast(src: str) -> Any:
    tokens = _tokenize_expr(src)
    if not tokens:
        raise TemplateSyntaxError("Empty expression")
    p = _ExprParser(tokens)
    node = _parse_nullish(p)
    if p.peek() is not None:
        raise TemplateSyntaxError(f"Unexpected token {p.peek()!r} in expression {src!r}")
    return node


def _parse_nullish(p: _ExprParser) -> Any:
    left = _parse_or(p)
    while p.match("OP", "??"):
        right = _parse_or(p)
        left = ("??", left, right)
    return left


def _parse_or(p: _ExprParser) -> Any:
    left = _parse_and(p)
    while p.match("OP", "||"):
        right = _parse_and(p)
        left = ("||", left, right)
    return left


def _parse_and(p: _ExprParser) -> Any:
    left = _parse_cmp(p)
    while p.match("OP", "&&"):
        right = _parse_cmp(p)
        left = ("&&", left, right)
    return left


def _parse_cmp(p: _ExprParser) -> Any:
    left = _parse_unary(p)
    tok = p.peek()
    if tok and tok[0] == "OP" and tok[1] in ("==", "!=", ">", "<", ">=", "<="):
        op = p.consume()[1]
        right = _parse_unary(p)
        return (op, left, right)
    return left


def _parse_unary(p: _ExprParser) -> Any:
    if p.match("OP", "!"):
        return ("!", _parse_unary(p))
    return _parse_primary(p)


def _parse_primary(p: _ExprParser) -> Any:
    tok = p.peek()
    if tok is None:
        raise TemplateSyntaxError("Unexpected end of expression")
    kind, val = tok

    if kind == "OP" and val == "(":
        p.consume()
        inner = _parse_nullish(p)
        if not p.match("OP", ")"):
            raise TemplateSyntaxError("Unclosed '(' in expression")
        return inner

    if kind == "OP" and val == "{":
        p.consume()
        pairs: List[Tuple[Any, Any]] = []
        if not p.match("OP", "}"):
            while True:
                k_node = _parse_nullish(p)
                if not p.match("OP", ":"):
                    raise TemplateSyntaxError("Expected ':' in dict literal")
                v_node = _parse_nullish(p)
                pairs.append((k_node, v_node))
                if p.match("OP", "}"):
                    break
                if not p.match("OP", ","):
                    raise TemplateSyntaxError("Expected ',' or '}' in dict literal")
        return ("dict", pairs)

    if kind == "OP" and val == "[":
        p.consume()
        items: List[Any] = []
        if not p.match("OP", "]"):
            while True:
                items.append(_parse_nullish(p))
                if p.match("OP", "]"):
                    break
                if not p.match("OP", ","):
                    raise TemplateSyntaxError("Expected ',' or ']' in list literal")
        return ("list", items)

    if kind == "STR":
        p.consume()
        return ("lit", _unquote(val))

    if kind == "NUM":
        p.consume()
        return ("lit", float(val) if "." in val else int(val))

    if kind == "IDENT":
        p.consume()
        if val in ("true", "True"):
            return ("lit", True)
        if val in ("false", "False"):
            return ("lit", False)
        if val in ("null", "None"):
            return ("lit", None)
        # Function call?
        if p.match("OP", "("):
            args: List[Any] = []
            kwargs: List[Tuple[str, Any]] = []
            if not p.match("OP", ")"):
                while True:
                    nxt = p.peek()
                    # Check keyword arg: IDENT = expr
                    if (
                        nxt is not None
                        and nxt[0] == "IDENT"
                        and p.pos + 1 < len(p.tokens)
                        and p.tokens[p.pos + 1] == ("EQ", "=")
                    ):
                        kw_name = p.consume()[1]
                        p.consume()  # '='
                        kw_val = _parse_nullish(p)
                        kwargs.append((kw_name, kw_val))
                    else:
                        args.append(_parse_nullish(p))
                    if p.match("OP", ")"):
                        break
                    if not p.match("OP", ","):
                        raise TemplateSyntaxError(f"Expected ',' or ')' in call to {val}")
            return ("call", val, args, kwargs)
        return ("var", val)

    raise TemplateSyntaxError(f"Unexpected token in expression: {val!r}")


def _eval_expr(node: Any, ctx: Dict[str, Any]) -> Any:
    tag = node[0]
    if tag == "lit":
        return node[1]
    if tag == "var":
        return _resolve_dot_path(ctx, node[1])
    if tag == "dict":
        return {_eval_expr(k, ctx): _eval_expr(v, ctx) for k, v in node[1]}
    if tag == "list":
        return [_eval_expr(x, ctx) for x in node[1]]
    if tag == "call":
        _, fn_name, args, kwargs = node
        fn = _resolve_dot_path(ctx, fn_name)
        if fn is _MISSING or not callable(fn):
            raise TemplateError(f"Undefined or non-callable template helper: {fn_name!r}")
        eval_args = [None if v is _MISSING else v for v in (_eval_expr(a, ctx) for a in args)]
        eval_kwargs = {k: (None if v is _MISSING else v) for k, v in ((k, _eval_expr(a, ctx)) for k, a in kwargs)}
        return fn(*eval_args, **eval_kwargs)
    if tag == "??":
        left = _eval_expr(node[1], ctx)
        if left is _MISSING or left is None:
            return _eval_expr(node[2], ctx)
        return left
    if tag == "!":
        val = _eval_expr(node[1], ctx)
        return not bool(False if val is _MISSING else val)
    if tag == "&&":
        left = _eval_expr(node[1], ctx)
        if not bool(False if left is _MISSING else left):
            return False
        right = _eval_expr(node[2], ctx)
        return bool(False if right is _MISSING else right)
    if tag == "||":
        left = _eval_expr(node[1], ctx)
        if bool(False if left is _MISSING else left):
            return True
        right = _eval_expr(node[2], ctx)
        return bool(False if right is _MISSING else right)

    # Comparisons
    left = _eval_expr(node[1], ctx)
    right = _eval_expr(node[2], ctx)
    if left is _MISSING:
        left = None
    if right is _MISSING:
        right = None
    if tag == "==":
        return left == right
    if tag == "!=":
        return left != right
    if tag == ">":
        return left is not None and right is not None and left > right
    if tag == "<":
        return left is not None and right is not None and left < right
    if tag == ">=":
        return left is not None and right is not None and left >= right
    if tag == "<=":
        return left is not None and right is not None and left <= right

    raise TemplateError(f"Unknown expression node: {tag!r}")


def _is_truthy(val: Any) -> bool:
    return False if val is _MISSING else bool(val)


# ---------------------------------------------------------------------------
# AST Nodes
# ---------------------------------------------------------------------------

@dataclass(slots=True, frozen=True)
class TextNode:
    text: str


@dataclass(slots=True, frozen=True)
class EchoNode:
    expr: Any


@dataclass(slots=True, frozen=True)
class RawEchoNode:
    expr: Any


@dataclass(slots=True, frozen=True)
class IfNode:
    branches: List[Tuple[Any, List[Any]]]  # [(cond_expr, body_nodes), ...]
    else_body: List[Any]


@dataclass(slots=True, frozen=True)
class ForNode:
    var_name: str
    iter_expr: Any
    body: List[Any]
    empty_body: List[Any]


@dataclass(slots=True, frozen=True)
class ExtendsNode:
    parent_expr: Any


@dataclass(slots=True, frozen=True)
class SectionNode:
    name_expr: Any
    body: List[Any]


@dataclass(slots=True, frozen=True)
class YieldNode:
    name_expr: Any
    default_expr: Any = None


@dataclass(slots=True, frozen=True)
class IncludeNode:
    name_expr: Any
    data_expr: Any = None


@dataclass(slots=True)
class _LoopContext:
    index: int
    first: bool
    last: bool
    count: int

    @property
    def index1(self) -> int:
        return self.index + 1


# ---------------------------------------------------------------------------
# Lexer & Parser
# ---------------------------------------------------------------------------

_DIRECTIVE_START_RE = re.compile(r"@(elseif|if|else|endif|for|empty|endfor|extends|section|endsection|yield|include)\b")


def _extract_paren_arg(src: str, pos: int, directive: str) -> Tuple[str, int]:
    """Extract balanced (...) argument starting at `pos` (skipping optional spaces)."""
    n = len(src)
    while pos < n and src[pos] in " \t":
        pos += 1
    if pos >= n or src[pos] != "(":
        raise TemplateSyntaxError(f"Expected '(' after @{directive}")
    pos += 1
    depth = 1
    start = pos
    in_quote: Optional[str] = None
    while pos < n:
        ch = src[pos]
        if in_quote is not None:
            if ch == "\\" and pos + 1 < n:
                pos += 2
                continue
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return src[start:pos].strip(), pos + 1
        pos += 1
    raise TemplateSyntaxError(f"Unclosed '(' in @{directive}")


@dataclass(slots=True, frozen=True)
class _Token:
    kind: str  # TEXT | ECHO | RAW | DIRECTIVE
    value: str
    arg: str = ""
    line: int = 1


def _tokenize(src: str) -> List[_Token]:
    tokens: List[_Token] = []
    pos = 0
    n = len(src)
    line = 1

    def _emit_text(txt: str, ln: int) -> None:
        if txt:
            tokens.append(_Token("TEXT", txt, line=ln))

    while pos < n:
        # Find earliest special marker: {{--, {{, {!, or @directive
        next_comment = src.find("{{--", pos)
        next_echo = src.find("{{", pos)
        next_raw = src.find("{!!", pos)
        m_dir = _DIRECTIVE_START_RE.search(src, pos)
        next_dir = m_dir.start() if m_dir else -1

        candidates = [c for c in (next_comment, next_echo, next_raw, next_dir) if c != -1]
        if not candidates:
            _emit_text(src[pos:], line)
            break

        earliest = min(candidates)
        if earliest > pos:
            chunk = src[pos:earliest]
            _emit_text(chunk, line)
            line += chunk.count("\n")
            pos = earliest

        if pos == next_comment:
            end = src.find("--}}", pos + 4)
            if end == -1:
                raise TemplateSyntaxError(f"Unclosed comment '{{{{--' at line {line}")
            line += src[pos : end + 4].count("\n")
            pos = end + 4
        elif pos == next_raw:
            end = src.find("!!}", pos + 3)
            if end == -1:
                raise TemplateSyntaxError(f"Unclosed raw echo '{{!!' at line {line}")
            expr_src = src[pos + 3 : end].strip()
            tokens.append(_Token("RAW", expr_src, line=line))
            line += src[pos : end + 3].count("\n")
            pos = end + 3
        elif pos == next_echo:
            end = src.find("}}", pos + 2)
            if end == -1:
                raise TemplateSyntaxError(f"Unclosed echo '{{{{' at line {line}")
            expr_src = src[pos + 2 : end].strip()
            tokens.append(_Token("ECHO", expr_src, line=line))
            line += src[pos : end + 2].count("\n")
            pos = end + 2
        else:
            assert m_dir is not None
            dname = m_dir.group(1)
            after_name = m_dir.end()
            if dname in ("else", "endif", "empty", "endfor", "endsection"):
                tokens.append(_Token("DIRECTIVE", dname, line=line))
                pos = after_name
            else:
                arg, next_pos = _extract_paren_arg(src, after_name, dname)
                tokens.append(_Token("DIRECTIVE", dname, arg=arg, line=line))
                line += src[pos:next_pos].count("\n")
                pos = next_pos

    return tokens


def _parse_block(
    tokens: List[_Token],
    pos: int,
    stop_directives: Set[str],
) -> Tuple[List[Any], int, Optional[_Token]]:
    nodes: List[Any] = []
    n = len(tokens)

    while pos < n:
        tok = tokens[pos]
        if tok.kind == "TEXT":
            nodes.append(TextNode(tok.value))
            pos += 1
        elif tok.kind == "ECHO":
            nodes.append(EchoNode(_parse_expr_ast(tok.value)))
            pos += 1
        elif tok.kind == "RAW":
            nodes.append(RawEchoNode(_parse_expr_ast(tok.value)))
            pos += 1
        elif tok.kind == "DIRECTIVE":
            d = tok.value
            if d in stop_directives:
                return nodes, pos, tok

            if d == "if":
                branches: List[Tuple[Any, List[Any]]] = []
                cond = _parse_expr_ast(tok.arg)
                body, pos, stop_tok = _parse_block(tokens, pos + 1, {"elseif", "else", "endif"})
                if stop_tok is None:
                    raise TemplateSyntaxError(f"Unclosed @if (opened at line {tok.line})")
                branches.append((cond, body))

                while stop_tok.value == "elseif":
                    e_cond = _parse_expr_ast(stop_tok.arg)
                    e_body, pos, stop_tok = _parse_block(tokens, pos + 1, {"elseif", "else", "endif"})
                    if stop_tok is None:
                        raise TemplateSyntaxError(f"Unclosed @if/@elseif (opened at line {tok.line})")
                    branches.append((e_cond, e_body))

                else_body: List[Any] = []
                if stop_tok.value == "else":
                    else_body, pos, stop_tok = _parse_block(tokens, pos + 1, {"endif"})
                    if stop_tok is None:
                        raise TemplateSyntaxError(f"Unclosed @if/@else (opened at line {tok.line})")

                pos += 1  # consume @endif
                nodes.append(IfNode(branches=branches, else_body=else_body))

            elif d == "for":
                m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s+in\s+(.+)$", tok.arg)
                if m is None:
                    raise TemplateSyntaxError(f"Invalid @for syntax {tok.arg!r} at line {tok.line}")
                var_name = m.group(1)
                iter_expr = _parse_expr_ast(m.group(2))
                body, pos, stop_tok = _parse_block(tokens, pos + 1, {"empty", "endfor"})
                if stop_tok is None:
                    raise TemplateSyntaxError(f"Unclosed @for (opened at line {tok.line})")
                empty_body: List[Any] = []
                if stop_tok.value == "empty":
                    empty_body, pos, stop_tok = _parse_block(tokens, pos + 1, {"endfor"})
                    if stop_tok is None:
                        raise TemplateSyntaxError(f"Unclosed @for/@empty (opened at line {tok.line})")
                pos += 1  # consume @endfor
                nodes.append(ForNode(var_name=var_name, iter_expr=iter_expr, body=body, empty_body=empty_body))

            elif d == "section":
                name_expr = _parse_expr_ast(tok.arg)
                body, pos, stop_tok = _parse_block(tokens, pos + 1, {"endsection"})
                if stop_tok is None:
                    raise TemplateSyntaxError(f"Unclosed @section (opened at line {tok.line})")
                pos += 1  # consume @endsection
                nodes.append(SectionNode(name_expr=name_expr, body=body))

            elif d == "extends":
                nodes.append(ExtendsNode(_parse_expr_ast(tok.arg)))
                pos += 1

            elif d == "yield":
                parts = _split_top_level_comma(tok.arg)
                name_expr = _parse_expr_ast(parts[0])
                default_expr = _parse_expr_ast(parts[1]) if len(parts) > 1 else None
                nodes.append(YieldNode(name_expr=name_expr, default_expr=default_expr))
                pos += 1

            elif d == "include":
                parts = _split_top_level_comma(tok.arg)
                name_expr = _parse_expr_ast(parts[0])
                data_expr = _parse_expr_ast(parts[1]) if len(parts) > 1 else None
                nodes.append(IncludeNode(name_expr=name_expr, data_expr=data_expr))
                pos += 1

            else:
                raise TemplateSyntaxError(f"Unexpected @{d} at line {tok.line}")

    return nodes, pos, None


def _split_top_level_comma(arg: str) -> List[str]:
    depth = 0
    in_quote: Optional[str] = None
    for i, ch in enumerate(arg):
        if in_quote is not None:
            if ch == "\\" and i + 1 < len(arg):
                continue
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch in ("(", "{", "["):
                depth += 1
            elif ch in (")", "}", "]"):
                depth -= 1
            elif ch == "," and depth == 0:
                return [arg[:i].strip(), arg[i + 1 :].strip()]
    return [arg.strip()]


@dataclass(slots=True)
class _CompiledTemplate:
    nodes: List[Any]
    mtime_ns: int = -1
    path: Optional[Path] = None


# ---------------------------------------------------------------------------
# KilatView Engine
# ---------------------------------------------------------------------------

class KilatView(ViewEngine):
    """
    Fast, zero-dependency Blade-style templating engine with AST caching,
    path-traversal protection, auto-XSS escaping, layouts, and helpers.
    """

    def __init__(
        self,
        directory: Optional[Union[str, Path]] = None,
        reload: bool = False,
        extensions: Tuple[str, ...] = (".kilat.html", ".html", ""),
    ) -> None:
        self._root: Optional[Path] = Path(directory).resolve() if directory is not None else None
        self._reload = reload
        self._extensions = extensions
        self._map: Optional[Dict[str, str]] = None
        self._cache: Dict[str, _CompiledTemplate] = {}

    @classmethod
    def from_map(cls, templates: Dict[str, str]) -> "KilatView":
        """Create an in-memory KilatView instance from a dict of `{name: source}`."""
        inst = cls(directory=None, reload=False)
        inst._map = dict(templates)
        return inst

    def _validate_name(self, name: str) -> str:
        if not name or "\x00" in name or "\\" in name or name.startswith("/"):
            raise TemplateError(f"Invalid template name: {name!r}")
        parts = name.split("/")
        if any(p in ("", ".", "..") for p in parts):
            raise TemplateError(f"Path traversal or invalid segment in template name: {name!r}")
        return name

    def _resolve_file(self, name: str) -> Path:
        assert self._root is not None
        clean = self._validate_name(name)
        for ext in self._extensions:
            candidate_rel = clean if (not ext or clean.endswith(ext)) else clean + ext
            candidate = (self._root / candidate_rel).resolve()
            if not candidate.is_relative_to(self._root):
                raise TemplateError(f"Path traversal blocked for template: {name!r}")
            if candidate.is_file():
                return candidate
        raise TemplateNotFoundError(f"Template not found: {name!r}")

    def _get_compiled(self, name: str) -> _CompiledTemplate:
        clean = self._validate_name(name)
        if self._map is not None:
            cached = self._cache.get(clean)
            if cached is not None:
                return cached
            src = self._map.get(clean)
            if src is None:
                # Try with extensions
                for ext in self._extensions:
                    if ext and (clean + ext) in self._map:
                        src = self._map[clean + ext]
                        break
            if src is None:
                raise TemplateNotFoundError(f"Template not found: {name!r}")
            nodes, _, _ = _parse_block(_tokenize(src), 0, set())
            ct = _CompiledTemplate(nodes=nodes)
            self._cache[clean] = ct
            return ct

        if self._root is None:
            raise TemplateNotFoundError(f"No template directory configured for {name!r}")

        cached = self._cache.get(clean)
        if cached is not None and not self._reload:
            return cached

        fpath = cached.path if (cached is not None and cached.path is not None) else self._resolve_file(clean)
        try:
            mtime_ns = fpath.stat().st_mtime_ns
        except FileNotFoundError:
            fpath = self._resolve_file(clean)
            mtime_ns = fpath.stat().st_mtime_ns

        if cached is not None and cached.mtime_ns == mtime_ns:
            return cached

        src = fpath.read_text(encoding="utf-8")
        nodes, _, _ = _parse_block(_tokenize(src), 0, set())
        ct = _CompiledTemplate(nodes=nodes, mtime_ns=mtime_ns, path=fpath)
        self._cache[clean] = ct
        return ct

    def render(self, name: str, data: Optional[Dict[str, Any]] = None) -> str:
        ctx: Dict[str, Any] = dict(data) if data else {}
        self._inject_default_helpers(ctx)
        return self._render_template(
            name,
            ctx,
            sections={},
            extends_chain=[],
            include_stack=set(),
        )

    def _inject_default_helpers(self, ctx: Dict[str, Any]) -> None:
        if "csrf_field" not in ctx:
            def _csrf_field() -> SafeHTML:
                tok = ctx.get("csrf_token") or secrets.token_hex(16)
                return SafeHTML(f'<input type="hidden" name="_token" value="{html.escape(str(tok), quote=True)}">')
            ctx["csrf_field"] = _csrf_field

        if "method_field" not in ctx:
            def _method_field(method: str) -> SafeHTML:
                return SafeHTML(
                    f'<input type="hidden" name="_method" value="{html.escape(str(method).upper(), quote=True)}">'
                )
            ctx["method_field"] = _method_field

    def _render_template(
        self,
        name: str,
        ctx: Dict[str, Any],
        sections: Dict[str, str],
        extends_chain: List[str],
        include_stack: Set[str],
    ) -> str:
        if name in extends_chain:
            cycle = " -> ".join(extends_chain + [name])
            raise TemplateError(f"Circular @extends detected: {cycle}")

        compiled = self._get_compiled(name)
        parent_name: Optional[str] = None
        local_sections: Dict[str, str] = dict(sections)
        chunks: List[str] = []

        for node in compiled.nodes:
            if isinstance(node, ExtendsNode):
                parent_name = str(_eval_expr(node.parent_expr, ctx))
            elif isinstance(node, SectionNode):
                sec_name = str(_eval_expr(node.name_expr, ctx))
                if sec_name not in local_sections:
                    sec_chunks: List[str] = []
                    self._render_nodes(node.body, ctx, sec_chunks, local_sections, include_stack)
                    local_sections[sec_name] = "".join(sec_chunks)
            else:
                self._render_node(node, ctx, chunks, local_sections, include_stack)

        if parent_name is not None:
            return self._render_template(
                parent_name,
                ctx,
                sections=local_sections,
                extends_chain=extends_chain + [name],
                include_stack=include_stack,
            )

        return "".join(chunks)

    def _render_nodes(
        self,
        nodes: List[Any],
        ctx: Dict[str, Any],
        chunks: List[str],
        sections: Dict[str, str],
        include_stack: Set[str],
    ) -> None:
        for node in nodes:
            self._render_node(node, ctx, chunks, sections, include_stack)

    def _render_node(
        self,
        node: Any,
        ctx: Dict[str, Any],
        chunks: List[str],
        sections: Dict[str, str],
        include_stack: Set[str],
    ) -> None:
        if isinstance(node, TextNode):
            chunks.append(node.text)
            return

        if isinstance(node, EchoNode):
            val = _eval_expr(node.expr, ctx)
            if val is _MISSING or val is None:
                return
            if isinstance(val, SafeHTML):
                chunks.append(val)
            else:
                chunks.append(html.escape(str(val), quote=True))
            return

        if isinstance(node, RawEchoNode):
            val = _eval_expr(node.expr, ctx)
            if val is _MISSING or val is None:
                return
            chunks.append(str(val))
            return

        if isinstance(node, IfNode):
            for cond_expr, body in node.branches:
                if _is_truthy(_eval_expr(cond_expr, ctx)):
                    self._render_nodes(body, ctx, chunks, sections, include_stack)
                    return
            if node.else_body:
                self._render_nodes(node.else_body, ctx, chunks, sections, include_stack)
            return

        if isinstance(node, ForNode):
            iterable = _eval_expr(node.iter_expr, ctx)
            if iterable is _MISSING or iterable is None:
                items: List[Any] = []
            else:
                items = list(iterable)

            if not items:
                if node.empty_body:
                    self._render_nodes(node.empty_body, ctx, chunks, sections, include_stack)
                return

            had_var = node.var_name in ctx
            prev_var = ctx.get(node.var_name)
            had_loop = "loop" in ctx
            prev_loop = ctx.get("loop")
            total = len(items)

            try:
                for idx, item in enumerate(items):
                    ctx[node.var_name] = item
                    ctx["loop"] = _LoopContext(
                        index=idx,
                        first=(idx == 0),
                        last=(idx == total - 1),
                        count=total,
                    )
                    self._render_nodes(node.body, ctx, chunks, sections, include_stack)
            finally:
                if had_var:
                    ctx[node.var_name] = prev_var
                else:
                    ctx.pop(node.var_name, None)
                if had_loop:
                    ctx["loop"] = prev_loop
                else:
                    ctx.pop("loop", None)
            return

        if isinstance(node, YieldNode):
            sec_name = str(_eval_expr(node.name_expr, ctx))
            if sec_name in sections:
                chunks.append(sections[sec_name])
            elif node.default_expr is not None:
                default_val = _eval_expr(node.default_expr, ctx)
                if default_val is not _MISSING and default_val is not None:
                    chunks.append(str(default_val))
            return

        if isinstance(node, IncludeNode):
            inc_name = str(_eval_expr(node.name_expr, ctx))
            if inc_name in include_stack:
                raise TemplateError(f"Circular @include detected: {inc_name!r}")
            inc_ctx = dict(ctx)
            if node.data_expr is not None:
                extra = _eval_expr(node.data_expr, ctx)
                if isinstance(extra, dict):
                    inc_ctx.update(extra)
            rendered = self._render_template(
                inc_name,
                inc_ctx,
                sections=sections,
                extends_chain=[],
                include_stack=include_stack | {inc_name},
            )
            chunks.append(rendered)
            return

        if isinstance(node, SectionNode):
            sec_name = str(_eval_expr(node.name_expr, ctx))
            if sec_name not in sections:
                sec_chunks: List[str] = []
                self._render_nodes(node.body, ctx, sec_chunks, sections, include_stack)
                sections[sec_name] = "".join(sec_chunks)
            return

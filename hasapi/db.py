"""
KilatDB - Native Async SQLite Wrapper, Multi-Dialect QueryBuilder,
Transactional Context, File-Based Migrator, and Persistent SqliteStore.
Pure Python standard library (sqlite3 + asyncio.to_thread).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    Any,
    AsyncIterator,
    Callable,
    Dict,
    List,
    Literal,
    Optional,
    Sequence,
    Tuple,
    Type,
    TypeVar,
    Union,
)

from .store import Store

Dialect = Literal["sqlite", "postgres", "mysql"]
T = TypeVar("T")

_VALID_DIALECTS = ("sqlite", "postgres", "mysql")
_MIGRATION_RE = re.compile(r"^(\d+)_(.+)\.(up|down)\.sql$")
_logger = logging.getLogger("hasapi.db")


@dataclass
class ExecResult:
    """Result metadata from a non-SELECT SQL execution."""

    rowcount: int
    lastrowid: Optional[int] = None


def _map_row(row_dict: Dict[str, Any], model_cls: Optional[Type[T]]) -> Any:
    if model_cls is None:
        return row_dict
    if hasattr(model_cls, "model_validate"):
        return model_cls.model_validate(row_dict)  # Pydantic v2
    return model_cls(**row_dict)


def _format_placeholders(sql: str, dialect: Dialect, start_index: int = 1) -> Tuple[str, int]:
    """Convert `?` placeholders in a fragment to the target dialect placeholder."""
    if dialect == "sqlite":
        return sql, start_index + sql.count("?")
    if dialect == "mysql":
        return sql.replace("?", "%s"), start_index + sql.count("?")
    # postgres: $1, $2, ...
    idx = start_index
    out: List[str] = []
    for ch in sql:
        if ch == "?":
            out.append(f"${idx}")
            idx += 1
        else:
            out.append(ch)
    return "".join(out), idx


class QueryBuilder:
    """
    Fluent multi-dialect SQL QueryBuilder with optional Pydantic v2 model mapping.
    Supports SELECT, JOIN, WHERE, ORDER BY, LIMIT/OFFSET, keyset cursor_after,
    INSERT, UPSERT, UPDATE, DELETE, and SOFT DELETE.
    """

    def __init__(
        self,
        table: Optional[str] = None,
        dialect: Dialect = "sqlite",
        model_cls: Optional[Type[T]] = None,
        db: Optional["KilatDB"] = None,
    ) -> None:
        if dialect not in _VALID_DIALECTS:
            raise ValueError(f"Unsupported dialect: {dialect!r}")
        self._table: Optional[str] = table
        self._dialect: Dialect = dialect
        self._model_cls: Optional[Type[T]] = model_cls
        self._db: Optional["KilatDB"] = db

        self._op: str = "select"
        self._columns: List[str] = ["*"]
        self._joins: List[str] = []
        self._wheres: List[Tuple[str, Tuple[Any, ...]]] = []
        self._orders: List[str] = []
        self._limit: Optional[int] = None
        self._offset: Optional[int] = None
        self._cursor: Optional[Tuple[str, Any, str]] = None

        self._insert_rows: List[Dict[str, Any]] = []
        self._update_data: Dict[str, Any] = {}
        self._conflict_cols: List[str] = []

    def from_table(self, table: str) -> "QueryBuilder":
        self._table = table
        return self

    def model(self, model_cls: Type[T]) -> "QueryBuilder":
        self._model_cls = model_cls
        return self

    def select(self, *columns: str) -> "QueryBuilder":
        self._op = "select"
        self._columns = list(columns) if columns else ["*"]
        return self

    def join(self, table: str, on: str, kind: str = "INNER") -> "QueryBuilder":
        self._joins.append(f"{kind.upper()} JOIN {table} ON {on}")
        return self

    def where(self, condition: str, *params: Any) -> "QueryBuilder":
        self._wheres.append((condition, params))
        return self

    def order_by(self, *columns: str) -> "QueryBuilder":
        self._orders.extend(columns)
        return self

    def limit(self, count: int, offset: Optional[int] = None) -> "QueryBuilder":
        self._limit = int(count)
        if offset is not None:
            self._offset = int(offset)
        return self

    def cursor_after(self, column: str, value: Any, direction: str = "ASC") -> "QueryBuilder":
        dir_upper = direction.upper()
        if dir_upper not in ("ASC", "DESC"):
            raise ValueError("direction must be 'ASC' or 'DESC'")
        self._cursor = (column, value, dir_upper)
        return self

    def insert(self, data: Union[Dict[str, Any], Sequence[Dict[str, Any]]]) -> "QueryBuilder":
        self._op = "insert"
        if isinstance(data, dict):
            self._insert_rows = [data]
        else:
            self._insert_rows = list(data)
        if not self._insert_rows:
            raise ValueError("insert() requires at least one row")
        return self

    def upsert(
        self,
        data: Dict[str, Any],
        conflict_cols: Union[str, Sequence[str]],
    ) -> "QueryBuilder":
        self._op = "upsert"
        self._insert_rows = [data]
        if isinstance(conflict_cols, str):
            self._conflict_cols = [conflict_cols]
        else:
            self._conflict_cols = list(conflict_cols)
        if not self._conflict_cols:
            raise ValueError("upsert() requires at least one conflict column")
        return self

    def update(self, data: Dict[str, Any]) -> "QueryBuilder":
        if not data:
            raise ValueError("update() requires non-empty data")
        self._op = "update"
        self._update_data = dict(data)
        return self

    def delete(self) -> "QueryBuilder":
        self._op = "delete"
        return self

    def soft_delete(
        self,
        column: str = "deleted_at",
        timestamp: Optional[Any] = None,
    ) -> "QueryBuilder":
        ts = timestamp if timestamp is not None else datetime.now(timezone.utc).isoformat()
        return self.update({column: ts})

    def _ph(self, idx: int) -> str:
        if self._dialect == "postgres":
            return f"${idx}"
        if self._dialect == "mysql":
            return "%s"
        return "?"

    def _build_where(self, start_idx: int) -> Tuple[str, List[Any], int]:
        clauses: List[str] = []
        params: List[Any] = []
        idx = start_idx

        for cond, cparams in self._wheres:
            formatted, idx = _format_placeholders(cond, self._dialect, idx)
            clauses.append(f"({formatted})")
            params.extend(cparams)

        if self._cursor is not None:
            col, val, direction = self._cursor
            op = ">" if direction == "ASC" else "<"
            clauses.append(f"({col} {op} {self._ph(idx)})")
            params.append(val)
            idx += 1

        if not clauses:
            return "", params, idx
        return " WHERE " + " AND ".join(clauses), params, idx

    def build(self) -> Tuple[str, Tuple[Any, ...]]:
        if not self._table:
            raise ValueError("Table name is required (pass table= or call .from_table())")

        idx = 1
        params: List[Any] = []

        if self._op == "select":
            cols = ", ".join(self._columns)
            sql = f"SELECT {cols} FROM {self._table}"
            if self._joins:
                sql += " " + " ".join(self._joins)
            where_sql, wparams, idx = self._build_where(idx)
            sql += where_sql
            params.extend(wparams)

            orders = list(self._orders)
            if self._cursor is not None and not orders:
                orders.append(f"{self._cursor[0]} {self._cursor[2]}")
            if orders:
                sql += " ORDER BY " + ", ".join(orders)
            if self._limit is not None:
                sql += f" LIMIT {self._limit}"
            if self._offset is not None:
                sql += f" OFFSET {self._offset}"
            return sql, tuple(params)

        if self._op in ("insert", "upsert"):
            cols = list(self._insert_rows[0].keys())
            col_list = ", ".join(cols)
            row_groups: List[str] = []
            for row in self._insert_rows:
                phs: List[str] = []
                for col in cols:
                    phs.append(self._ph(idx))
                    params.append(row[col])
                    idx += 1
                row_groups.append(f"({', '.join(phs)})")
            sql = f"INSERT INTO {self._table} ({col_list}) VALUES {', '.join(row_groups)}"

            if self._op == "upsert":
                update_cols = [c for c in cols if c not in self._conflict_cols]
                if self._dialect == "mysql":
                    if update_cols:
                        assigns = ", ".join(f"{c} = VALUES({c})" for c in update_cols)
                        sql += f" ON DUPLICATE KEY UPDATE {assigns}"
                else:
                    conflict = ", ".join(self._conflict_cols)
                    if update_cols:
                        assigns = ", ".join(f"{c} = EXCLUDED.{c}" for c in update_cols)
                        sql += f" ON CONFLICT ({conflict}) DO UPDATE SET {assigns}"
                    else:
                        sql += f" ON CONFLICT ({conflict}) DO NOTHING"
            return sql, tuple(params)

        if self._op == "update":
            assigns: List[str] = []
            for col, val in self._update_data.items():
                assigns.append(f"{col} = {self._ph(idx)}")
                params.append(val)
                idx += 1
            sql = f"UPDATE {self._table} SET {', '.join(assigns)}"
            where_sql, wparams, idx = self._build_where(idx)
            sql += where_sql
            params.extend(wparams)
            return sql, tuple(params)

        if self._op == "delete":
            sql = f"DELETE FROM {self._table}"
            where_sql, wparams, idx = self._build_where(idx)
            sql += where_sql
            params.extend(wparams)
            return sql, tuple(params)

        raise ValueError(f"Unknown operation: {self._op}")

    def to_sql(self) -> Tuple[str, Tuple[Any, ...]]:
        return self.build()

    async def all(self) -> List[Any]:
        if self._db is None:
            raise RuntimeError("QueryBuilder is not bound to a KilatDB instance")
        sql, params = self.build()
        return await self._db.fetch_all(sql, params, model_cls=self._model_cls)

    async def first(self) -> Optional[Any]:
        if self._db is None:
            raise RuntimeError("QueryBuilder is not bound to a KilatDB instance")
        sql, params = self.build()
        return await self._db.fetch_one(sql, params, model_cls=self._model_cls)

    async def execute(self) -> ExecResult:
        if self._db is None:
            raise RuntimeError("QueryBuilder is not bound to a KilatDB instance")
        sql, params = self.build()
        return await self._db.execute(sql, params)


class KilatDB:
    """
    Async SQLite wrapper powered by stdlib `sqlite3` + `asyncio.to_thread`.
    Supports `tx()` auto-rollback, slow-query logging hooks, `ping()`, and `QueryBuilder`.
    """

    def __init__(
        self,
        dsn: str = ":memory:",
        dialect: Dialect = "sqlite",
        slow_query_ms: float = 100.0,
        slow_query_logger: Optional[Callable[[str, Tuple[Any, ...], float], Any]] = None,
    ) -> None:
        if dialect not in _VALID_DIALECTS:
            raise ValueError(f"Unsupported dialect: {dialect!r}")
        self.dsn = dsn
        self.dialect: Dialect = dialect
        self.slow_query_ms = slow_query_ms
        self.slow_query_logger = slow_query_logger
        self._conn: Optional[sqlite3.Connection] = None
        self._lock = asyncio.Lock()
        self._tx_depth = 0
        self._tx_owner: Optional[asyncio.Task[Any]] = None

    def _connect_sync(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.dsn,
            check_same_thread=False,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    async def connect(self) -> "KilatDB":
        if self._conn is None:
            self._conn = await asyncio.to_thread(self._connect_sync)
        return self

    async def close(self) -> None:
        if self._conn is not None:
            conn = self._conn
            self._conn = None
            await asyncio.to_thread(conn.close)

    async def __aenter__(self) -> "KilatDB":
        return await self.connect()

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    def query(
        self,
        table: Optional[str] = None,
        model_cls: Optional[Type[T]] = None,
    ) -> QueryBuilder:
        return QueryBuilder(table=table, dialect=self.dialect, model_cls=model_cls, db=self)

    async def _log_slow_query(self, sql: str, params: Tuple[Any, ...], elapsed_ms: float) -> None:
        if elapsed_ms < self.slow_query_ms:
            return
        if self.slow_query_logger is not None:
            res = self.slow_query_logger(sql, params, elapsed_ms)
            if asyncio.iscoroutine(res):
                await res
        else:
            _logger.warning("Slow query (%.2fms): %s", elapsed_ms, sql)

    async def _run_db(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        await self.connect()
        assert self._conn is not None
        current = asyncio.current_task()
        if self._tx_depth > 0 and current is self._tx_owner:
            return await asyncio.to_thread(fn, self._conn)
        async with self._lock:
            return await asyncio.to_thread(fn, self._conn)

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> ExecResult:
        p = tuple(params)
        t0 = time.perf_counter()

        def _exec(conn: sqlite3.Connection) -> ExecResult:
            cur = conn.execute(sql, p)
            return ExecResult(rowcount=cur.rowcount, lastrowid=cur.lastrowid)

        res = await self._run_db(_exec)
        await self._log_slow_query(sql, p, (time.perf_counter() - t0) * 1000.0)
        return res

    async def execute_script(self, sql: str) -> None:
        t0 = time.perf_counter()
        await self._run_db(lambda conn: conn.executescript(sql))
        await self._log_slow_query(sql, (), (time.perf_counter() - t0) * 1000.0)

    async def fetch_all(
        self,
        sql: str,
        params: Sequence[Any] = (),
        model_cls: Optional[Type[T]] = None,
    ) -> List[Any]:
        p = tuple(params)
        t0 = time.perf_counter()

        def _fetch(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
            cur = conn.execute(sql, p)
            return [dict(row) for row in cur.fetchall()]

        rows = await self._run_db(_fetch)
        await self._log_slow_query(sql, p, (time.perf_counter() - t0) * 1000.0)
        return [_map_row(r, model_cls) for r in rows]

    async def fetch_one(
        self,
        sql: str,
        params: Sequence[Any] = (),
        model_cls: Optional[Type[T]] = None,
    ) -> Optional[Any]:
        p = tuple(params)
        t0 = time.perf_counter()

        def _fetch(conn: sqlite3.Connection) -> Optional[Dict[str, Any]]:
            cur = conn.execute(sql, p)
            row = cur.fetchone()
            return dict(row) if row is not None else None

        row = await self._run_db(_fetch)
        await self._log_slow_query(sql, p, (time.perf_counter() - t0) * 1000.0)
        if row is None:
            return None
        return _map_row(row, model_cls)

    async def fetch_val(self, sql: str, params: Sequence[Any] = ()) -> Any:
        row = await self.fetch_one(sql, params)
        if row is None:
            return None
        return next(iter(row.values()))

    async def ping(self) -> bool:
        try:
            val = await self.fetch_val("SELECT 1")
            return val == 1
        except Exception:
            return False

    @asynccontextmanager
    async def tx(self) -> AsyncIterator["KilatDB"]:
        """Transactional context manager with automatic rollback on exception."""
        await self.connect()
        assert self._conn is not None
        current = asyncio.current_task()
        nested = self._tx_depth > 0 and current is self._tx_owner

        if not nested:
            await self._lock.acquire()
            self._tx_owner = current

        self._tx_depth += 1
        sp_name = f"kilat_sp_{self._tx_depth}"
        try:
            if nested:
                await asyncio.to_thread(self._conn.execute, f"SAVEPOINT {sp_name}")
            else:
                await asyncio.to_thread(self._conn.execute, "BEGIN")
            yield self
        except BaseException:
            if nested:
                await asyncio.to_thread(self._conn.execute, f"ROLLBACK TO SAVEPOINT {sp_name}")
                await asyncio.to_thread(self._conn.execute, f"RELEASE SAVEPOINT {sp_name}")
            else:
                await asyncio.to_thread(self._conn.execute, "ROLLBACK")
            raise
        else:
            if nested:
                await asyncio.to_thread(self._conn.execute, f"RELEASE SAVEPOINT {sp_name}")
            else:
                await asyncio.to_thread(self._conn.execute, "COMMIT")
        finally:
            self._tx_depth -= 1
            if not nested:
                self._tx_owner = None
                self._lock.release()


class Migrator:
    """
    File-based SQL schema migrator using `_kilat_migrations` tracking table
    and `0001_name.up.sql` / `0001_name.down.sql` files.
    """

    def __init__(self, db: KilatDB, migrations_dir: Union[str, Path]) -> None:
        self.db = db
        self.migrations_dir = Path(migrations_dir)

    async def ensure_table(self) -> None:
        await self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS _kilat_migrations (
                version TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
            """
        )

    def _discover(self) -> Dict[str, Dict[str, Any]]:
        migrations: Dict[str, Dict[str, Any]] = {}
        if not self.migrations_dir.exists():
            return migrations
        for entry in sorted(self.migrations_dir.iterdir()):
            if not entry.is_file():
                continue
            m = _MIGRATION_RE.match(entry.name)
            if not m:
                continue
            version, name, direction = m.group(1), m.group(2), m.group(3)
            rec = migrations.setdefault(version, {"version": version, "name": name, "up": None, "down": None})
            rec[direction] = entry
        return dict(sorted(migrations.items(), key=lambda kv: kv[0]))

    async def applied(self) -> List[str]:
        await self.ensure_table()
        rows = await self.db.fetch_all("SELECT version FROM _kilat_migrations ORDER BY version ASC")
        return [r["version"] for r in rows]

    async def up(self, target: Optional[str] = None) -> List[str]:
        await self.ensure_table()
        done = set(await self.applied())
        discovered = self._discover()
        newly_applied: List[str] = []

        for version, info in discovered.items():
            if target is not None and version > target:
                break
            if version in done:
                continue
            up_path: Optional[Path] = info["up"]
            if up_path is None:
                raise FileNotFoundError(f"Missing .up.sql for migration {version}")
            sql = up_path.read_text(encoding="utf-8")
            async with self.db.tx():
                for stmt in _split_sql_statements(sql):
                    await self.db.execute(stmt)
                await self.db.execute(
                    "INSERT INTO _kilat_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                    (version, info["name"], datetime.now(timezone.utc).isoformat()),
                )
            newly_applied.append(version)
        return newly_applied

    async def down(self, steps: int = 1) -> List[str]:
        await self.ensure_table()
        applied_versions = await self.applied()
        if not applied_versions or steps <= 0:
            return []
        discovered = self._discover()
        to_rollback = list(reversed(applied_versions))[:steps]
        rolled_back: List[str] = []

        for version in to_rollback:
            info = discovered.get(version)
            if info is None or info["down"] is None:
                raise FileNotFoundError(f"Missing .down.sql for migration {version}")
            sql = info["down"].read_text(encoding="utf-8")
            async with self.db.tx():
                for stmt in _split_sql_statements(sql):
                    await self.db.execute(stmt)
                await self.db.execute(
                    "DELETE FROM _kilat_migrations WHERE version = ?",
                    (version,),
                )
            rolled_back.append(version)
        return rolled_back


def _split_sql_statements(sql: str) -> List[str]:
    """Split SQL text into executable statements using sqlite3.complete_statement."""
    statements: List[str] = []
    buf: List[str] = []
    for line in sql.splitlines(keepends=True):
        buf.append(line)
        candidate = "".join(buf)
        if sqlite3.complete_statement(candidate):
            stripped = candidate.strip()
            if stripped:
                statements.append(stripped)
            buf.clear()
    remainder = "".join(buf).strip()
    if remainder:
        statements.append(remainder)
    return statements


class SqliteStore(Store):
    """
    Persistent SQLite-backed `hasapi.store.Store` with TTL expiration and atomic `incr`.
    """

    def __init__(self, db: Union[KilatDB, str] = ":memory:", table: str = "_kilat_kv") -> None:
        self._owns_db = isinstance(db, str)
        self.db = KilatDB(db) if isinstance(db, str) else db
        self.table = table
        self._initialized = False

    async def _ensure_table(self) -> None:
        if self._initialized:
            return
        await self.db.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {self.table} (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                expires_at REAL
            )
            """
        )
        self._initialized = True

    async def get(self, key: str) -> Any:
        await self._ensure_table()
        now = time.time()
        row = await self.db.fetch_one(
            f"SELECT value, expires_at FROM {self.table} WHERE key = ?",
            (key,),
        )
        if row is None:
            return None
        exp = row["expires_at"]
        if exp is not None and now >= exp:
            await self.db.execute(f"DELETE FROM {self.table} WHERE key = ?", (key,))
            return None
        return json.loads(row["value"])

    async def set(self, key: str, value: Any, ttl: Optional[float] = None) -> None:
        await self._ensure_table()
        if ttl is not None and ttl <= 0:
            await self.db.execute(f"DELETE FROM {self.table} WHERE key = ?", (key,))
            return
        expires_at = (time.time() + ttl) if ttl is not None else None
        encoded = json.dumps(value)
        await self.db.execute(
            f"""
            INSERT INTO {self.table} (key, value, expires_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                expires_at = excluded.expires_at
            """,
            (key, encoded, expires_at),
        )

    async def delete(self, key: str) -> bool:
        await self._ensure_table()
        now = time.time()
        async with self.db.tx():
            row = await self.db.fetch_one(
                f"SELECT expires_at FROM {self.table} WHERE key = ?",
                (key,),
            )
            if row is None:
                return False
            await self.db.execute(f"DELETE FROM {self.table} WHERE key = ?", (key,))
            exp = row["expires_at"]
            return not (exp is not None and now >= exp)

    async def incr(self, key: str, delta: int = 1, ttl: Optional[float] = None) -> int:
        await self._ensure_table()
        now = time.time()
        async with self.db.tx():
            row = await self.db.fetch_one(
                f"SELECT value, expires_at FROM {self.table} WHERE key = ?",
                (key,),
            )
            if row is None or (row["expires_at"] is not None and now >= row["expires_at"]):
                new_val = int(delta)
                expires_at = (now + ttl) if ttl is not None else None
            else:
                current = json.loads(row["value"])
                if isinstance(current, bool) or not isinstance(current, int):
                    raise TypeError(f"Key '{key}' value is not an int: {type(current).__name__}")
                new_val = current + int(delta)
                expires_at = (now + ttl) if ttl is not None else row["expires_at"]

            if ttl is not None and ttl <= 0:
                await self.db.execute(f"DELETE FROM {self.table} WHERE key = ?", (key,))
            else:
                await self.db.execute(
                    f"""
                    INSERT INTO {self.table} (key, value, expires_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        expires_at = excluded.expires_at
                    """,
                    (key, json.dumps(new_val), expires_at),
                )
            return new_val

    async def close(self) -> None:
        if self._owns_db:
            await self.db.close()


_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def bind_model(
    db: KilatDB,
    table: str,
    param_name: str = "id",
    column: str = "id",
    model_cls: Optional[Type[T]] = None,
) -> Callable:
    """
    Laravel-style route model binding middleware.
    Resolves `param_name` from `request.path_params` (or router match) against `table.column`,
    attaching the record to `request.state[param_name]`, or returning 404 FastProblemResponse if not found.
    """
    if not _IDENT_RE.match(table):
        raise ValueError(f"Invalid table name: {table!r}")
    if not _IDENT_RE.match(column):
        raise ValueError(f"Invalid column name: {column!r}")

    sql = f"SELECT * FROM {table} WHERE {column} = ? LIMIT 1"

    async def middleware(request: Any, call_next: Callable) -> Any:
        from .core.response import FastProblemResponse

        params = request.path_params
        if not params and getattr(request, "_app", None) is not None:
            engine = request._app._engine
            _, matched_params = engine.router.match(request.method, request.path)
            if matched_params:
                params = matched_params

        if param_name not in params:
            return await call_next(request)

        val = params[param_name]
        row = await db.fetch_one(sql, (val,), model_cls=model_cls)
        if row is None:
            return FastProblemResponse(
                404,
                "Not Found",
                f"{table} '{val}' not found",
                instance=request.path,
            )

        request.state[param_name] = row
        bound = request.state.get("bound_models")
        if not isinstance(bound, dict):
            bound = {}
            request.state["bound_models"] = bound
        bound[param_name] = row
        return await call_next(request)

    return middleware


__all__ = [
    "Dialect",
    "ExecResult",
    "QueryBuilder",
    "KilatDB",
    "Migrator",
    "SqliteStore",
    "bind_model",
]

from __future__ import annotations

import hashlib
import logging
import os
import threading
import weakref
from collections import OrderedDict

from sqlalchemy import event

from .access import analyze
from .middleware import get_current_route
from .sql import extract_columns, extract_tables

logger = logging.getLogger("dcat_listener")

_CACHE_SIZE = 1024
_LONG_STATEMENT = 20_000


def _merge(into: dict[str, set[str]], other: dict[str, set[str]] | None) -> None:
    for table, columns in (other or {}).items():
        into.setdefault(table, set()).update(columns)


def _copy(tables: dict[str, set[str]]) -> dict[str, set[str]]:
    return {t: set(c) for t, c in tables.items()}


def _entry() -> dict:
    return {"tables": set(), "columns": {}, "reads": {}, "writes": {}}


class QueryBuffer:
    """Accumulates per (method, path, database).  Safe across threads."""

    def __init__(self, max_entries: int = 2048):
        self._max = max_entries
        self._data: OrderedDict[tuple[str, str, str], dict] = OrderedDict()
        self._lock = threading.Lock()
        self.unparsed = 0

    def record(
        self,
        method: str,
        path: str,
        tables: set[str] | None = None,
        columns: dict[str, set[str]] | None = None,
        *,
        database: str = "",
        reads: dict[str, set[str]] | None = None,
        writes: dict[str, set[str]] | None = None,
    ) -> None:
        with self._lock:
            entry = self._touch((method, path, database))
            entry["tables"].update(tables or ())
            _merge(entry["columns"], columns)
            _merge(entry["reads"], reads)
            _merge(entry["writes"], writes)

    def _touch(self, key: tuple[str, str, str]) -> dict:
        entry = self._data.get(key)
        if entry is not None:
            self._data.move_to_end(key)
            return entry
        if len(self._data) >= self._max:
            self._data.popitem(last=False)
        entry = self._data[key] = _entry()
        return entry

    def count_unparsed(self) -> None:
        with self._lock:
            self.unparsed += 1

    def get(self, method: str, path: str) -> set[str]:
        return self.snapshot().get((method, path), set())

    def get_columns(self, method: str, path: str) -> dict[str, set[str]]:
        return self.snapshot_columns().get((method, path), {})

    def snapshot(self) -> dict[tuple[str, str], set[str]]:
        out: dict[tuple[str, str], set[str]] = {}
        with self._lock:
            for (method, path, _), entry in self._data.items():
                out.setdefault((method, path), set()).update(entry["tables"])
        return out

    def snapshot_columns(self) -> dict[tuple[str, str], dict[str, set[str]]]:
        out: dict[tuple[str, str], dict[str, set[str]]] = {}
        with self._lock:
            for (method, path, _), entry in self._data.items():
                if entry["columns"]:
                    _merge(out.setdefault((method, path), {}), entry["columns"])
        return out

    def snapshot_access(self) -> dict[tuple[str, str, str], dict]:
        """``{(method, path, database): {"reads": ..., "writes": ...}}``."""
        with self._lock:
            return {
                key: {"reads": _copy(e["reads"]), "writes": _copy(e["writes"])}
                for key, e in self._data.items()
            }

    def drain(self) -> QueryBuffer:
        """Move everything into a new buffer; records made meanwhile stay here."""
        taken = QueryBuffer(max_entries=self._max)
        with self._lock:
            taken._data, self._data = self._data, OrderedDict()
        return taken

    def merge(self, other: QueryBuffer) -> None:
        for (method, path, database), e in list(other._data.items()):
            self.record(
                method, path, e["tables"], e["columns"],
                database=database, reads=e["reads"], writes=e["writes"],
            )

    def __bool__(self) -> bool:
        return True

    def __len__(self) -> int:
        return len(self._data)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


class _ParseCache:
    """Each distinct statement is parsed once.  Keys are digests, not SQL."""

    def __init__(self, size: int = _CACHE_SIZE):
        self._size = size
        self._data: OrderedDict[bytes, object] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, statement: str, kind: str, parse):
        key = hashlib.sha256(f"{kind}\0{statement}".encode("utf-8", "replace")).digest()
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
                return self._data[key]
        value = parse()
        with self._lock:
            self._data[key] = value
            while len(self._data) > self._size:
                self._data.popitem(last=False)
        return value


_hooked: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def database_name(engine) -> str:
    """The database part of the engine URL only: never host, user or password."""
    name = engine.url.database or ""
    if engine.dialect.name == "sqlite":
        return "" if name == ":memory:" else os.path.basename(name)
    return name


def install_hook(engine, buf: QueryBuffer, payload_version: int = 1) -> None:
    target = getattr(engine, "sync_engine", engine)
    buffers = _hooked.setdefault(target, weakref.WeakSet())
    if buf in buffers:
        return
    buffers.add(buf)

    database = database_name(target)
    dialect = target.dialect.name
    cache = _ParseCache()
    temp_tables: set[str] = set()

    @event.listens_for(target, "before_cursor_execute")
    def _on_execute(conn, cursor, statement, parameters, context, executemany):
        try:
            route = get_current_route()
            if route is None or not statement:
                return
            # A batched INSERT differs per batch size; its template does not.
            compiled = getattr(context, "compiled", None)
            if len(statement) > _LONG_STATEMENT and getattr(compiled, "isinsert", False):
                statement = compiled.string
            if payload_version == 1:
                tables, columns = cache.get(
                    statement,
                    "v1",
                    lambda: (extract_tables(statement), extract_columns(statement)),
                )
                if tables:
                    buf.record(route[0], route[1], tables, columns or None, database=database)
                return
            access = cache.get(statement, "v2", lambda: analyze(statement, dialect))
            if access is None:
                buf.count_unparsed()
                return
            temp_tables.update(access.temp)
            reads = {t: c for t, c in access.reads.items() if t not in temp_tables}
            writes = {t: c for t, c in access.writes.items() if t not in temp_tables}
            if reads or writes:
                buf.record(
                    route[0], route[1], database=database, reads=reads, writes=writes
                )
        except Exception:
            logger.debug("dcat lineage: a statement was skipped")

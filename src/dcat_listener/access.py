"""Reads and writes of one SQL statement, as table and column names only.

Used for payload version 2.  Nothing here keeps or logs statement text,
literals or parameters.
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field

import sqlglot
import sqlglot.expressions as exp

_DIALECTS = {"postgresql": "postgres", "sqlite": "sqlite", "mysql": "mysql"}
_SYSTEM_SCHEMAS = {"pg_catalog", "information_schema"}
_NOT_COLUMNS = {"default", "true", "false", "null"}
# Statements sqlglot cannot (or need not) model that move no data.
_HARMLESS = re.compile(
    r"^\s*(set|show|begin|commit|rollback|savepoint|release|pragma|lock|listen|notify|explain|"
    r"analyze|vacuum|discard|reset|deallocate|start)\b",
    re.IGNORECASE,
)
_REFRESH = re.compile(
    r'^\s*refresh\s+materialized\s+view\s+(?:concurrently\s+)?([\w."]+)', re.IGNORECASE
)


@dataclass
class Access:
    reads: dict[str, set[str]] = field(default_factory=dict)
    writes: dict[str, set[str]] = field(default_factory=dict)
    temp: set[str] = field(default_factory=set)


class _Quiet(logging.Filter):
    """sqlglot's warnings quote the statement; drop them while we are parsing."""

    def __init__(self):
        super().__init__()
        self.local = threading.local()

    def filter(self, record):
        return not getattr(self.local, "on", False)


_quiet = _Quiet()
logging.getLogger("sqlglot").addFilter(_quiet)


_ON_COMMIT = re.compile(r"\bon\s+commit\s+(drop|delete\s+rows|preserve\s+rows)\b", re.IGNORECASE)
_CREATE_TEMP = re.compile(r"^\s*create\s+(global\s+|local\s+)?temp(orary)?\b", re.IGNORECASE)
_STATEMENTS = (
    exp.Query, exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop,
    exp.Alter, exp.TruncateTable, exp.Transaction, exp.Commit, exp.Rollback, exp.Set, exp.Copy,
)


def analyze(sql: str, dialect: str = "postgresql") -> Access | None:
    """``None`` when the statement cannot be parsed."""
    _quiet.local.on = True
    try:
        head = sql.lstrip()
        refresh = _REFRESH.match(head)
        if refresh:
            name = ".".join(p.strip('"') for p in refresh.group(1).split("."))
            return Access(writes={name: set()})
        if _HARMLESS.match(head):
            return Access()
        if _CREATE_TEMP.match(head):
            sql = _ON_COMMIT.sub("", sql)  # not understood by sqlglot
        statements = sqlglot.parse(sql, read=_DIALECTS.get(dialect, "postgres"))
        walker = _Walker()
        for node in statements:
            if node is None:
                continue
            if not isinstance(node, _STATEMENTS):
                return None  # sqlglot's fallbacks: a command or a bare expression
            walker.statement(node)
        return walker.out
    except Exception:
        return None
    finally:
        _quiet.local.on = False


def _fold(identifier) -> str:
    """Postgres folds unquoted identifiers to lower case."""
    if not isinstance(identifier, exp.Identifier):
        return ""
    return identifier.this if identifier.quoted else identifier.this.lower()


def _arg(node: exp.Expression, name: str):
    # sqlglot renamed "from"/"with" to "from_"/"with_" between releases.
    value = node.args.get(name)
    return value if value is not None else node.args.get(f"{name}_")


def _table_name(table: exp.Expression) -> str:
    """``schema.table``; empty for functions and other non-tables."""
    if not isinstance(table, exp.Table):
        return ""
    name = _fold(table.this)
    if not name:
        return ""
    schema = _fold(table.args.get("db"))
    return f"{schema}.{name}" if schema else name


def _is_system(full: str) -> bool:
    schema, _, name = full.rpartition(".")
    return schema in _SYSTEM_SCHEMAS or name.startswith(("pg_", "sqlite_"))


def _alias(node: exp.Expression) -> str:
    alias = node.args.get("alias")
    if isinstance(alias, exp.TableAlias):
        return _fold(alias.this)
    return _fold(alias)


class _Walker:
    # A frame maps the names a column may be qualified with to a real table,
    # or to None for derived sources (CTE, subquery, function), whose columns
    # were already accounted for inside them.

    def __init__(self):
        self.out = Access()

    def _add(self, target: dict, table: str, column: str | None = None):
        if _is_system(table):
            return
        columns = target.setdefault(table, set())
        if column:
            columns.add(column)

    def statement(self, node, frames=(), ctes=frozenset()):
        ctes = self._with(node, frames, ctes)
        if isinstance(node, exp.Select):
            self._select(node, frames, ctes)
        elif isinstance(node, exp.SetOperation):
            self.statement(node.this, frames, ctes)
            self.statement(node.expression, frames, ctes)
        elif isinstance(node, exp.Subquery):
            self.statement(node.this, frames, ctes)
        elif isinstance(node, exp.Insert):
            self._insert(node, frames, ctes)
        elif isinstance(node, exp.Update):
            self._update(node, frames, ctes)
        elif isinstance(node, exp.Delete):
            self._delete(node, frames, ctes)
        elif isinstance(node, exp.Merge):
            self._merge(node, frames, ctes)
        elif isinstance(node, exp.TruncateTable):
            for table in node.expressions:
                if _table_name(table):
                    self._add(self.out.writes, _table_name(table))
        elif isinstance(node, exp.Create):
            self._create(node, frames, ctes)
        else:
            self._visit(node, frames, ctes)

    def _with(self, node, frames, ctes):
        clause = _arg(node, "with")
        if clause is None:
            return ctes
        for cte in clause.expressions:
            name = _alias(cte)
            inner = ctes | {name} if clause.args.get("recursive") else ctes
            self.statement(cte.this, frames, inner)
            ctes = ctes | {name}
        return ctes

    def _source(self, source, frame, frames, ctes):
        """Register one FROM / JOIN / USING item in ``frame``."""
        if isinstance(source, exp.Table) and _table_name(source):
            full = _table_name(source)
            alias = _alias(source)
            if not source.args.get("db") and full in ctes:
                frame[alias or full] = None
                return
            frame[alias or full.rpartition(".")[2]] = full
            if not alias:
                frame[full] = full
            self._add(self.out.reads, full)
            return
        alias = _alias(source)
        frame[alias or f"#{len(frame)}"] = None
        if isinstance(source, exp.Subquery):
            self.statement(source.this, (frame, *frames), ctes)
        else:
            for child in source.iter_expressions():
                if not isinstance(child, exp.TableAlias):
                    self._visit(child, (frame, *frames), ctes)

    def _column(self, column, frames, skip=frozenset()):
        if not isinstance(column.this, exp.Identifier):
            return  # t.*
        name = _fold(column.this)
        table = _fold(column.args.get("table"))
        if table:
            schema = _fold(column.args.get("db"))
            key = f"{schema}.{table}" if schema else table
            for frame in frames:
                if key in frame:
                    if frame[key]:
                        self._add(self.out.reads, frame[key], name)
                    return
            return
        if name in skip or name in _NOT_COLUMNS or any(name in f for f in frames):
            return  # output alias, keyword, or whole-row reference
        for frame in frames:
            if frame:
                sources = set(frame.values())
                if len(sources) == 1 and None not in sources:
                    self._add(self.out.reads, next(iter(sources)), name)
                return

    def _visit(self, node, frames, ctes, skip=frozenset()):
        """Columns and nested queries of an expression."""
        if node is None:
            return
        if isinstance(node, list):
            for item in node:
                self._visit(item, frames, ctes, skip)
        elif isinstance(node, exp.Column):
            self._column(node, frames, skip)
        elif isinstance(node, (exp.Query, exp.Insert, exp.Update, exp.Delete)):
            self.statement(node, frames, ctes)
        elif isinstance(node, exp.Expression):
            for child in node.iter_expressions():
                self._visit(child, frames, ctes, skip)

    def _select(self, node, frames, ctes):
        frame: dict = {}
        scope = (frame, *frames)
        clause = _arg(node, "from")
        if clause is not None:
            self._source(clause.this, frame, frames, ctes)
        joins = node.args.get("joins") or []
        for join in joins:
            self._source(join.this, frame, frames, ctes)
        for lateral in node.args.get("laterals") or []:
            self._source(lateral, frame, frames, ctes)
        for join in joins:
            self._visit(join.args.get("on"), scope, ctes)
            for identifier in join.args.get("using") or []:
                for table in set(frame.values()) - {None}:
                    self._add(self.out.reads, table, _fold(identifier))
        outputs = frozenset(
            _fold(e.args.get("alias")) for e in node.expressions if isinstance(e, exp.Alias)
        )
        for key, value in node.args.items():
            if key in ("from", "from_", "with", "with_", "joins", "laterals"):
                continue
            skip = outputs if key in ("order", "group", "having") else frozenset()
            self._visit(value, scope, ctes, skip)

    def _target(self, table):
        full = _table_name(table)
        alias = _alias(table)
        frame = {alias or full.rpartition(".")[2]: full}
        if not alias:
            frame[full] = full
        return full, frame

    def _assignments(self, assignments, target, frames, ctes):
        for assignment in assignments:
            if not isinstance(assignment, exp.EQ):
                self._visit(assignment, frames, ctes)
                continue
            left = assignment.this
            columns = left.expressions if isinstance(left, exp.Tuple) else [left]
            for column in columns:
                if isinstance(column, exp.Column):
                    self._add(self.out.writes, target, _fold(column.this))
            self._visit(assignment.expression, frames, ctes)

    def _returning(self, node, frames, ctes):
        returning = node.args.get("returning")
        if returning is not None:
            self._visit(list(returning.expressions), frames, ctes)

    def _insert(self, node, frames, ctes):
        this = node.this
        columns = []
        if isinstance(this, exp.Schema):
            columns, this = this.expressions, this.this
        target, frame = self._target(this)
        self._add(self.out.writes, target)
        for column in columns:
            identifier = column.this if isinstance(column, (exp.ColumnDef, exp.Column)) else column
            self._add(self.out.writes, target, _fold(identifier))
        source = node.expression
        if isinstance(source, exp.Query):
            self.statement(source, frames, ctes)
        else:
            self._visit(source, ({}, *frames), ctes)

        scope = ({**frame, "excluded": None}, *frames)
        conflict = node.args.get("conflict")
        if conflict is not None:
            for key in conflict.args.get("conflict_keys") or []:
                for identifier in [key] if isinstance(key, exp.Identifier) else key.find_all(exp.Identifier):
                    self._add(self.out.reads, target, _fold(identifier))
            self._assignments(conflict.expressions, target, scope, ctes)
            self._visit(conflict.args.get("where"), scope, ctes)
        self._returning(node, (frame, *frames), ctes)

    def _update(self, node, frames, ctes):
        target, frame = self._target(node.this)
        self._add(self.out.writes, target)
        clause = _arg(node, "from")
        if clause is not None:
            self._source(clause.this, frame, frames, ctes)
            for join in clause.this.args.get("joins") or []:
                self._source(join.this, frame, frames, ctes)
        joins = list(node.args.get("joins") or [])
        joins += list(node.this.args.get("joins") or [])
        for join in joins:
            self._source(join.this, frame, frames, ctes)
        scope = (frame, *frames)
        for join in joins:
            self._visit(join.args.get("on"), scope, ctes)
        self._assignments(node.expressions, target, scope, ctes)
        self._visit(node.args.get("where"), scope, ctes)
        self._returning(node, scope, ctes)

    def _delete(self, node, frames, ctes):
        target, frame = self._target(node.this)
        self._add(self.out.writes, target)
        for source in node.args.get("using") or []:
            self._source(source, frame, frames, ctes)
        scope = (frame, *frames)
        self._visit(node.args.get("where"), scope, ctes)
        self._returning(node, scope, ctes)

    def _merge(self, node, frames, ctes):
        target, frame = self._target(node.this)
        self._add(self.out.writes, target)
        using = node.args.get("using")
        self._source(using, frame, frames, ctes)
        scope = (frame, *frames)
        self._visit(node.args.get("on"), scope, ctes)
        whens = node.args.get("whens")
        for when in whens.expressions if whens is not None else node.expressions:
            self._visit(when.args.get("condition"), scope, ctes)
            then = when.args.get("then")
            if isinstance(then, exp.Update):
                self._assignments(then.expressions, target, scope, ctes)
            elif isinstance(then, exp.Insert):
                columns = then.this.expressions if isinstance(then.this, exp.Tuple) else []
                for column in columns:
                    identifier = column.this if isinstance(column, exp.Column) else column
                    self._add(self.out.writes, target, _fold(identifier))
                self._visit(then.expression, scope, ctes)
        self._returning(node, scope, ctes)

    def _create(self, node, frames, ctes):
        this = node.this.this if isinstance(node.this, exp.Schema) else node.this
        full = _table_name(this)
        properties = node.args.get("properties")
        temporary = properties is not None and any(
            isinstance(p, exp.TemporaryProperty) for p in properties.expressions
        )
        if temporary and full:
            self.out.temp.add(full)
        if isinstance(node.expression, exp.Query):
            if not temporary and full:
                self._add(self.out.writes, full)
            self.statement(node.expression, frames, ctes)

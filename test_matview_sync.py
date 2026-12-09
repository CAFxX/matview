#!/usr/bin/env python3
"""
test_matview_sync.py — Exhaustive Verification Suite for matview_sync.py
========================================================================

Executes 10 comprehensive test suites (6,200 materialized views, 52,633 live query
assertions) plus live database integration suites when `POSTGRES_DSN`, `MYSQL_DSN`,
or `SQLITE_COMPAT_ENGINE` is set:
  - Suite 1: Core Single-Table Algebraic, Distinct, Holistic & Window Matrix (192 views)
  - Suite 2 & 3: Joins, Set Operations, CTEs, Subqueries, Manager Lifecycle & Edge Cases (134 views)
  - Suite 4: Cross-Dialect PostgreSQL (Statement-Level Transition Tables) & MySQL Trigger Execution (132 views)
  - Suite 5: Multi-View SQL Bundles & Declarative Index Attachment (160 views)
  - Suite 6: Exhaustive ALGEBRAIC_DELTA Feature Permutations (1,552 views)
  - Suite 7: Adversarial & Multi-Dialect Algebraic Stress Matrix (1,560 views)
  - Suite 8: Massive Algebraic Permutations across Aggregates, Filters & Groupings (1,392 views)
  - Suite 9: Exhaustive Code-Path & Feature Combinations (808 views)
  - Suite 10: Complex DML & Transactional Intermediate States (SAVEPOINT / ROLLBACK / COMMIT) (250 views)
  - Unit & CLI tests (20 views)
"""

from __future__ import annotations

from decimal import Decimal, localcontext
import functools
from dataclasses import dataclass
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import sqlglot
from sqlglot import exp as sqlglot_exp
import struct
from fractions import Fraction
import tempfile
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple
import warnings

from matview_sync import (
    UnsupportedMaterializedViewError,
    BackfillInterruptedError,
    UnsafeReplacementError,
    DEFAULT_OBJECT_PREFIX,
    AggFunc,
    Dialect,
    EngineLimitationError,
    EngineSubdialect,
    EngineVersion,
    detect_engine_version,
    parse_engine_version,
    EngineLimitationWarning,
    PER_CODE_OPT_IN_LIMITATIONS,
    IncrementalViewCompiler,
    LimitationSeverity,
    MaintenanceStrategy,
    MaterializedViewManager,
    MaterializedViewPlan,
    StrictCompilationError,
    TableSchema,
    ViewIndexSpec,
    ViewSpec,
    _split_top_level,
    _strip_sql_comments,
    generate_materialized_view,
    generate_materialized_views,
    install_materialized_view_sqlite,
    introspect_database_schemas,
    introspect_sqlite_schemas,
    main as cli_main,
    parse_table_schema,
    parse_view_definition,
    parse_view_definitions,
    parse_view_index_spec,
)
import matview_sync as _matview_sync_module
from matview.dialects.emitters import mysql_read_committed_guard_sql
from matview.diagnostics import DiagnosedRefusal

# Explicit per-code acceptance used by tests that install floating-point
# SUM/AVG/VAR/STDDEV views on PostgreSQL/MySQL/MariaDB for a purpose other
# than float exactness. Views compiled with it have their order-sensitive
# columns excluded from value comparison (see _ORDER_SENSITIVE_OPT_IN_VIEWS).
# SQLite counterpart: the explicit opt-in that keeps the SQLite maintenance
# these tests exercise (non-provably-INTEGER SUM/AVG/TOTAL, VAR/STDDEV are
# refused by default). Opted-in SQLite views stay compared exactly.
SQLITE_FLOAT_OPT_IN = ("FLOAT_REASSOCIATION_ALLOWED",)

def template_sql(template: "BoundSQL") -> str:
    """A bound statement's text with ``?`` in every slot, for structural assertions."""
    return "".join(part if isinstance(part, str) else "?" for part in template.parts)


FLOAT_OPT_IN = (
    "FLOAT_REASSOCIATION_ALLOWED",
    "ORDER_SENSITIVE_AGGREGATE_NO_RACE_FREE_RECOMPUTE",
    "MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX",
)


# Deterministic plan for the original view on PostgreSQL in exactness tests of
# opted-in order-sensitive aggregates: a serial sequential scan feeding a
# HashAggregate visits each group's rows in ctid order, the order the
# best-effort recompute uses. Exactness is only claimed under this pinned
# plan (and on small single-table views on MySQL/MariaDB, whose grouping
# reads the clustered primary key without a secondary index).
PG_PINNED_PLAN_SETTINGS = (
    "SET LOCAL enable_indexscan = off",
    "SET LOCAL enable_indexonlyscan = off",
    "SET LOCAL enable_bitmapscan = off",
    "SET LOCAL enable_sort = off",
    "SET LOCAL max_parallel_workers_per_gather = 0",
)


def pin_native_plan(cur: Any, dialect: Any) -> None:
    """Apply PG_PINNED_PLAN_SETTINGS for the current transaction (PostgreSQL only)."""
    if dialect in (Dialect.POSTGRES, "postgres", "postgresql", "pg"):
        for stmt in PG_PINNED_PLAN_SETTINGS:
            cur.execute(stmt)


def engine_independent(test: Any) -> Any:
    """For a unittest test or class that compiles offline or runs on the stdlib SQLite: the CI
    live-engine jobs (MATVIEW_EMULATED_BACKENDS=skip) leave it to the SQLite job, which runs
    the same module."""
    return unittest.skipIf(
        os.environ.get("MATVIEW_EMULATED_BACKENDS") == "skip", "engine-independent: runs in the SQLite jobs"
    )(test)


def _record_opt_in(plans: Any) -> Any:
    """Note views whose plan carries FLOAT_REASSOCIATION_ALLOWED
    (they could only compile with the explicit acceptance)."""
    seq = plans if isinstance(plans, (list, tuple)) else [plans]
    for plan in seq:
        for sub in (getattr(plan, "sub_plans", None) or [plan]):
            # View names repeat across suites and engines: the latest
            # compilation of a name decides. SQLite keeps master's native
            # group recompute and has no auto-analyze: its opted-in views
            # stay compared exactly (as in _compile_plan_for_test).
            if sub.dialect != Dialect.SQLITE and any(
                l.code == "FLOAT_REASSOCIATION_ALLOWED" for l in sub.limitations
            ):
                _ORDER_SENSITIVE_OPT_IN_VIEWS.add(sub.view_name.lower())
            else:
                _ORDER_SENSITIVE_OPT_IN_VIEWS.discard(sub.view_name.lower())
    return plans


def generate_materialized_view(*args: Any, **kwargs: Any) -> Any:  # noqa: F811
    return _record_opt_in(_matview_sync_module.generate_materialized_view(*args, **kwargs))


def generate_materialized_views(*args: Any, **kwargs: Any) -> Any:  # noqa: F811
    return _record_opt_in(_matview_sync_module.generate_materialized_views(*args, **kwargs))


# -----------------------------------------------------------------------------
# Core Verification Helpers & Cross-Dialect SQLite Execution Transpilers
# -----------------------------------------------------------------------------


def _numeric_sort_key(value: Any) -> Tuple[Any, ...]:
    """Return a deterministic, precision-preserving sort key for numeric values."""
    if isinstance(value, float):
        if math.isnan(value):
            return (2, 0, 0)
        if math.isinf(value):
            return (0, -1 if value < 0 else 1, 0)
        return (1, Decimal.from_float(value))
    if isinstance(value, Decimal):
        if value.is_nan():
            return (2, 0, 0)
        if value.is_infinite():
            return (0, -1 if value.is_signed() else 1, 0)
        return (1, value)
    return (1, Decimal(value))


def _row_sort_key(row: Sequence[Any]) -> Tuple[Any, ...]:
    """Sort rows without rounding or converting exact numeric values to float."""
    keys = []
    for value in row:
        if value is None:
            keys.append((0,))
        elif isinstance(value, (bool, int, float, Decimal)):
            # Boolean results from PostgreSQL may be compared with SQLite's
            # integer 0/1 representation, so keep equivalent values adjacent.
            numeric = int(value) if isinstance(value, bool) else value
            keys.append((2,) + _numeric_sort_key(numeric))
        elif isinstance(value, (bytes, bytearray, memoryview)):
            keys.append((3, bytes(value)))
        elif isinstance(value, str):
            keys.append((4, value))
        else:
            value_type = type(value)
            keys.append((5, value_type.__module__, value_type.__qualname__, repr(value)))
    return tuple(keys)


@dataclass(frozen=True)
class NumericTolerance:
    """Explicit error budget for approximate floating-point result comparison.

    Absolute and relative bounds are combined; an optional ULP bound provides
    a scale-aware alternative for operations whose expected rounding error is
    naturally measured in representable floating-point steps.
    """

    absolute: float = 0.0
    relative: float = 0.0
    max_ulps: int = 0

    def __post_init__(self) -> None:
        if not math.isfinite(self.absolute) or self.absolute < 0:
            raise ValueError("absolute tolerance must be finite and non-negative")
        if not math.isfinite(self.relative) or self.relative < 0:
            raise ValueError("relative tolerance must be finite and non-negative")
        if type(self.max_ulps) is not int or self.max_ulps < 0:
            raise ValueError("max_ulps must be a non-negative integer")

    @classmethod
    def absolute_only(cls, value: float) -> "NumericTolerance":
        # Compatibility for existing call sites using the historical tol arg.
        return cls(absolute=value)

    def allows_float_pair(self, a: float, b: float) -> bool:
        difference = abs(a - b)
        scale = max(abs(a), abs(b))
        if difference <= self.absolute + self.relative * scale:
            return True
        if self.max_ulps:
            return _float_ulp_distance(a, b) <= self.max_ulps
        return False

    def allows_float_decimal(self, floating: float, exact: Decimal) -> bool:
        difference = abs(Decimal.from_float(floating) - exact)
        scale = max(abs(Decimal.from_float(floating)), abs(exact))
        bound = Decimal(str(self.absolute)) + Decimal(str(self.relative)) * scale
        if difference <= bound:
            return True
        if self.max_ulps:
            ulp = Decimal.from_float(math.ulp(floating))
            return difference <= self.max_ulps * ulp
        return False


@dataclass(frozen=True)
class ValueNotCompared(NumericTolerance):
    """Column policy for best-effort columns of views installed under an
    explicit per-code opt-in (FLOAT_REASSOCIATION_ALLOWED):
    the library does not claim their float values equal the original view,
    so when both values are floats only NULL-ness and the float type are
    compared -- never the value under some error budget. Non-float values in
    such columns (integer/DECIMAL results), row multiplicity and every other
    column are still compared exactly."""


VALUE_NOT_COMPARED = ValueNotCompared()


def _float_class(value: float) -> str:
    if math.isnan(value):
        return "nan"
    if math.isinf(value):
        return "+inf" if value > 0 else "-inf"
    return "finite"


def _float_ulp_distance(a: float, b: float) -> int:
    """Return the exact distance between finite IEEE-754 binary64 values."""
    sign = 1 << 63
    mask = (1 << 64) - 1

    def ordered(value: float) -> int:
        bits = struct.unpack(">Q", struct.pack(">d", value))[0]
        return (~bits & mask) if bits & sign else (bits | sign)

    return abs(ordered(a) - ordered(b))


def _coerce_numeric_tolerance(tol: float | NumericTolerance) -> NumericTolerance:
    if isinstance(tol, NumericTolerance):
        return tol
    if not math.isfinite(tol) or tol < 0:
        raise ValueError("tol must be finite and non-negative")
    return NumericTolerance.absolute_only(tol)


def _numeric_values_equal(a: Any, b: Any, tol: float | NumericTolerance) -> bool:
    """Compare exact numerics exactly and floats under an explicit error budget."""
    tolerance = _coerce_numeric_tolerance(tol)
    if isinstance(a, bool) or isinstance(b, bool):
        if isinstance(a, bool) and isinstance(b, bool):
            return a is b
        boolean = a if isinstance(a, bool) else b
        other = b if isinstance(a, bool) else a
        # PostgreSQL BOOLEAN is commonly returned as bool while SQLite-compatible
        # execution returns its 0/1 representation. Keep that one explicit bridge.
        return isinstance(other, (int, Decimal)) and not isinstance(other, bool) and other == int(boolean)

    if isinstance(a, (int, Decimal)) and isinstance(b, (int, Decimal)):
        da, db = Decimal(a), Decimal(b)
        if da.is_nan() or db.is_nan():
            return da.is_nan() and db.is_nan()
        return da == db

    if isinstance(a, float) and isinstance(b, float):
        if math.isnan(a) or math.isnan(b):
            return math.isnan(a) and math.isnan(b)
        if math.isinf(a) or math.isinf(b):
            return a == b
        return tolerance.allows_float_pair(a, b)

    floating = a if isinstance(a, float) else b
    exact = b if isinstance(a, float) else a
    if isinstance(exact, int):
        # Never round an exact integer through binary64. In particular, this
        # distinguishes adjacent integers above 2**53.
        return (
            math.isfinite(floating)
            and floating.is_integer()
            and Decimal.from_float(floating) == Decimal(exact)
        )

    # A float can only approximate a Decimal result. Decimal subtraction
    # must not inherit the process-wide precision (normally 28 digits), or a
    # small but meaningful difference at a large offset can round to zero.
    if math.isnan(floating):
        return exact.is_nan()
    if math.isinf(floating):
        return exact.is_infinite() and exact.is_signed() == (floating < 0)
    if exact.is_nan() or exact.is_infinite():
        return False
    with localcontext() as context:
        float_decimal = Decimal.from_float(floating)
        context.prec = max(
            1200,
            len(exact.as_tuple().digits) + 120,
            len(float_decimal.as_tuple().digits) + 120,
        )
        return tolerance.allows_float_decimal(floating, exact)


def _values_equal(a: Any, b: Any, tol: float | NumericTolerance) -> bool:
    if a is None or b is None:
        return a is b
    if isinstance(tol, ValueNotCompared):
        if isinstance(a, float) and isinstance(b, float):
            # Only the finite value is not compared: NaN, +inf and -inf must
            # match exactly (a best-effort sum cannot legitimately turn into
            # or out of a non-finite value).
            return _float_class(a) == _float_class(b)
        # Exact results (integers, DECIMAL/NUMERIC) of such columns are
        # still compared exactly.
        tol = NumericTolerance()

    if isinstance(a, (bool, int, float, Decimal)) and isinstance(b, (bool, int, float, Decimal)):
        return _numeric_values_equal(a, b, tol)

    if isinstance(a, (bytes, bytearray, memoryview)) and isinstance(b, (bytes, bytearray, memoryview)):
        return bytes(a) == bytes(b)

    # Do not let Python's cross-type equality (for example, True == 1) make
    # textual or engine-specific values compare equal accidentally.
    return type(a) is type(b) and a == b


# Comparison budgets. The contract is exact equality with the original view
# (AGENTS.md): SUM/TOTAL/AVG and scalar arithmetic over the materialized
# columns have no budget on any engine (SQLite folds only provably exact
# integer sums and recomputes everything else natively). On PostgreSQL/MySQL/
# MariaDB floating-point SUM/AVG/VAR/STDDEV are refused by default
# (FLOAT_REASSOCIATION_ALLOWED: the original view's value
# depends on its plan); views the battery installs under the explicit per-code
# opt-in have exactly those columns excluded from value comparison
# (ValueNotCompared: NULL-ness and type only), never compared under a budget.
#
# Every engine and aggregate (including SQLite VAR_*/STDDEV_*, which now compute
# exact multi-limb rational variance and single-rounded binary64 / integer-isqrt
# results matching the exact rational reference UDF bit-for-bit) is compared
# with zero numerical tolerance.
_SQLITE_STATISTICAL_TOLERANCE = NumericTolerance()
# Views installed only under the per-code opt-in for
# FLOAT_REASSOCIATION_ALLOWED: their order-sensitive aggregate
# columns are excluded from value comparison by name (VALUE_NOT_COMPARED).
_ORDER_SENSITIVE_OPT_IN_VIEWS: Set[str] = set()
_ORDER_SENSITIVE_FUNCTIONS = frozenset({
    "SUM", "AVG", "TOTAL", "VAR_POP", "VAR_SAMP", "VARIANCE", "VARIANCE_POP", "VARIANCE_SAMP",
    "STDDEV", "STDDEV_POP", "STDDEV_SAMP", "STD",
})


_EXACT_TYPE_RE = re.compile(
    r"(?i)^\s*(?:(?:tiny|small|medium|big)?int(?:eger)?\d?|int[248]|serial\d?|bigserial|smallserial|"
    r"numeric|decimal|dec|fixed|bool(?:ean)?)\b"
)
_STAT_FUNCTIONS = frozenset({
    "VAR_POP", "VAR_SAMP", "VARIANCE", "VARIANCE_POP", "VARIANCE_SAMP",
    "STDDEV", "STDDEV_POP", "STDDEV_SAMP", "STD",
})


def _cursor_flavor(cur: Any) -> str:
    """'postgres', 'mysql' or 'sqlite' for native and transpiled cursors."""
    ca = getattr(cur, "_ca", None)
    if ca is not None:
        return getattr(getattr(ca, "dialect", None), "value", "sqlite")
    module = type(cur).__module__.split(".")[0]
    if module in ("psycopg2", "psycopg"):
        return "postgres"
    if module in ("pymysql", "MySQLdb", "mysql", "mariadb"):
        return "mysql"
    return "sqlite"


def _column_types(cur: Any, tables: Sequence[str]) -> Dict[str, List[str]]:
    """Declared types of the columns of ``tables`` (column name -> types),
    read from the database the cursor is connected to."""
    out: Dict[str, List[str]] = {}
    ca = getattr(cur, "_ca", None)
    for table in tables:
        rows: List[Tuple[Any, ...]] = []
        try:
            if ca is not None and getattr(ca, "_sq_conn", None) is not None:
                rows = [(r[1], r[2]) for r in ca._sq_conn.execute(f'PRAGMA table_info("{table}")').fetchall()]
            elif _cursor_flavor(cur) == "postgres":
                cur.execute(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = %s",
                    (table.lower(),),
                )
                rows = cur.fetchall()
            elif _cursor_flavor(cur) == "mysql":
                cur.execute(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_schema = DATABASE() AND table_name = %s",
                    (table,),
                )
                rows = cur.fetchall()
            else:
                cur.execute(f'PRAGMA table_info("{table}")')
                rows = [(r[1], r[2]) for r in cur.fetchall()]
        except Exception:
            rows = []
        for name, data_type in rows:
            out.setdefault(str(name).lower(), []).append(str(data_type or ""))
    return out


def _order_sensitive_projection_indices(
    select_sql: str, column_types: Optional[Dict[str, List[str]]] = None, flavor: str = "postgres"
) -> Optional[Set[int]]:
    """Top-level output positions whose expression contains an order-sensitive
    aggregate: SUM/AVG/TOTAL (aggregate or window) whose argument is not
    provably exact, and VAR/STDDEV (always on MySQL/MariaDB, which compute them
    in DOUBLE). An argument is exact when it combines only exact-typed columns
    (integer, NUMERIC/DECIMAL, boolean per ``column_types``), non-exponent
    numeric literals, +, -, *, / and CAST to an exact type; anything else
    (approximate or unknown columns, exponent literals, functions) is treated
    as order-sensitive. A projection derived from an exact aggregate (e.g.
    ``SUM(k) * 1.5e0``) is NOT excluded. None when the projection list is not
    statically known (SELECT *). Independent of the library's planner."""
    frozen_types = tuple(sorted((name, tuple(types)) for name, types in (column_types or {}).items()))
    found = _order_sensitive_projection_indices_memo(select_sql, frozen_types, flavor)
    return None if found is None else set(found)


@functools.lru_cache(maxsize=8192)
def _statement_keeps_table_definitions(sql: str, dialect: Dialect) -> bool:
    """True when ``sql`` provably cannot change a table definition: it parses
    (sqlglot, in ``dialect``) into data-modification and transaction-control
    statements only. Anything else, including SQL that does not parse, is
    treated as possible DDL."""
    # sqlglot logs a warning for each statement it keeps as an opaque Command.
    sqlglot_logger = logging.getLogger("sqlglot")
    previous_level = sqlglot_logger.level
    sqlglot_logger.setLevel(logging.ERROR)
    try:
        statements = sqlglot.parse(sql, read=dialect.value, error_level=sqlglot.ErrorLevel.IGNORE)
    except Exception:
        return False
    finally:
        sqlglot_logger.setLevel(previous_level)
    for statement in statements:
        if statement is None:
            continue
        if isinstance(statement, _DATA_OR_TRANSACTION_STATEMENTS):
            continue
        if isinstance(statement, sqlglot_exp.Command) and str(statement.this).upper() in _DATA_OR_TRANSACTION_COMMANDS:
            continue
        return False
    return True


_DATA_OR_TRANSACTION_STATEMENTS = (
    sqlglot_exp.Insert, sqlglot_exp.Update, sqlglot_exp.Delete, sqlglot_exp.Merge,
    sqlglot_exp.Transaction, sqlglot_exp.Commit, sqlglot_exp.Rollback,
)
# Statements sqlglot keeps as an opaque Command (keyword only).
_DATA_OR_TRANSACTION_COMMANDS = frozenset({"SAVEPOINT", "RELEASE", "REPLACE"})


@functools.lru_cache(maxsize=8192)
def _referenced_table_names(select_sql: str) -> Tuple[str, ...]:
    """Names of the tables ``select_sql`` reads (empty when it does not parse)."""
    try:
        return tuple(t.name for t in sqlglot.parse_one(select_sql).find_all(sqlglot_exp.Table) if t.name)
    except sqlglot.errors.ParseError:
        return ()


@functools.lru_cache(maxsize=8192)
def _order_sensitive_projection_indices_memo(
    select_sql: str, frozen_types: Tuple[Tuple[str, Tuple[str, ...]], ...], flavor: str
) -> Optional[FrozenSet[int]]:
    """``_order_sensitive_projection_indices`` on hashable arguments. It is a pure
    function of them, so it is memoized: the oracle asks it the same question
    for every state of a batch."""
    try:
        tree = sqlglot.parse_one(select_sql)
    except sqlglot.errors.ParseError:
        return None
    select = tree if isinstance(tree, sqlglot_exp.Select) else tree.find(sqlglot_exp.Select)
    if select is None or not select.expressions:
        return None
    types: Dict[str, List[str]] = {name: list(declared) for name, declared in frozen_types}

    def exact(node: Any) -> bool:
        if node is None:
            return False
        if isinstance(node, (sqlglot_exp.Paren, sqlglot_exp.Neg)):
            return exact(node.this)
        if isinstance(node, sqlglot_exp.Distinct):
            return bool(node.expressions) and all(exact(e) for e in node.expressions)
        if isinstance(node, sqlglot_exp.Column):
            declared = types.get(node.name.lower())
            return bool(declared) and all(_EXACT_TYPE_RE.match(t) for t in declared)
        if isinstance(node, sqlglot_exp.Literal):
            return not node.is_string and "e" not in str(node.this).lower()
        if isinstance(node, sqlglot_exp.Boolean):
            return True
        if isinstance(node, (sqlglot_exp.Add, sqlglot_exp.Sub, sqlglot_exp.Mul, sqlglot_exp.Div)):
            return exact(node.this) and exact(node.expression)
        if isinstance(node, sqlglot_exp.Cast):
            return bool(_EXACT_TYPE_RE.match(node.to.sql())) and exact(node.this)
        return False

    out: Set[int] = set()
    for index, projection in enumerate(select.expressions):
        if isinstance(projection, sqlglot_exp.Star) or (
            isinstance(projection, sqlglot_exp.Column) and isinstance(projection.this, sqlglot_exp.Star)
        ):
            return None
        for node in projection.walk():
            if not isinstance(node, sqlglot_exp.Func):
                continue
            names = {node.sql_name().upper(), str(getattr(node, "name", "") or "").upper()}
            if not names & _ORDER_SENSITIVE_FUNCTIONS:
                continue
            if names & _STAT_FUNCTIONS and flavor == "mysql":
                out.add(index)
                break
            if not exact(node.this):
                out.add(index)
                break
    return frozenset(out)


_AGGREGATE_NUMERIC_TOLERANCES = {
    name: _SQLITE_STATISTICAL_TOLERANCE
    for name in ("VAR_POP", "VAR_SAMP", "VARIANCE", "STDDEV", "STDDEV_POP", "STDDEV_SAMP")
}


def _cursor_is_native_server(cur: Any) -> bool:
    """True for PostgreSQL/MySQL/MariaDB DB-API cursors (native aggregates);
    False for SQLite and the SQLite-backed transpiling emulation."""
    module = type(cur).__module__.split(".")[0]
    return module in ("psycopg2", "psycopg", "pymysql", "MySQLdb", "mysql", "mariadb")


@functools.lru_cache(maxsize=8192)
def _query_column_tolerances(select_sql: str, *, native_statistics: bool = False) -> Optional[Tuple[NumericTolerance, ...]]:
    """Infer conservative per-output comparison budgets from top-level SELECT expressions.

    The inference is deliberately whitelist-based: only known arithmetic
    aggregates receive a floating-point budget. COUNT, MIN/MAX, grouping keys,
    text/binary values, and unknown expressions remain exact. Callers with
    stronger input-type/scale information can supply explicit overrides.
    """
    try:
        tree = sqlglot.parse_one(select_sql)
    except sqlglot.errors.ParseError:
        return None

    select = tree if isinstance(tree, sqlglot_exp.Select) else tree.find(sqlglot_exp.Select)
    if select is None or not select.expressions:
        return None

    # A top-level star expands to an unknown number of result columns. COUNT(*)
    # is an aggregate expression, not a top-level star, and remains supported.
    for projection in select.expressions:
        if isinstance(projection, sqlglot_exp.Star):
            return None
        if (
            isinstance(projection, sqlglot_exp.Column)
            and isinstance(projection.this, sqlglot_exp.Star)
        ):
            return None

    policies: List[NumericTolerance] = []
    for projection in select.expressions:
        if native_statistics:
            policies.append(NumericTolerance())
            continue
        matching = []
        for node in projection.walk():
            if not isinstance(node, sqlglot_exp.Func):
                continue
            function_names = {node.sql_name().upper()}
            # Some supported aggregate dialect spellings are parsed as
            # Anonymous/AnonymousAggFunc nodes. sql_name() then reports the
            # generic class name, while .name retains the SQL function name.
            if type(node).__name__ in ("Anonymous", "AnonymousAggFunc"):
                raw_name = getattr(node, "name", "")
                if raw_name:
                    function_names.add(str(raw_name).upper())
            for function_name in function_names:
                normalized_name = {
                    "VARIANCE_POP": "VAR_POP",
                    "VARIANCE_SAMP": "VAR_SAMP",
                }.get(function_name, function_name)
                policy = _AGGREGATE_NUMERIC_TOLERANCES.get(normalized_name)
                if policy is not None:
                    matching.append(policy)
                    break
        if matching:
            policies.append(
                NumericTolerance(
                    absolute=max(policy.absolute for policy in matching),
                    relative=max(policy.relative for policy in matching),
                    max_ulps=max(policy.max_ulps for policy in matching),
                )
            )
        else:
            policies.append(NumericTolerance())
    return tuple(policies)


def _rows_equal(rows_a: Sequence[Sequence[Any]], rows_b: Sequence[Sequence[Any]], tol: float | NumericTolerance = NumericTolerance(), *, column_tolerances: Optional[Sequence[NumericTolerance]] = None) -> bool:
    """Compare unordered row multisets, preserving duplicates and exact numerics.

    Integers and Decimal values are compared exactly against each other. A
    NumericTolerance applies only when at least one compared value is a float.
    A sorted comparison is the fast path; ambiguous approximate matches use a
    one-to-one bipartite match so row order cannot create false negatives.
    """
    tolerance = _coerce_numeric_tolerance(tol)
    if len(rows_a) != len(rows_b):
        return False

    if column_tolerances is not None:
        policies = tuple(column_tolerances)
        if any(not isinstance(policy, NumericTolerance) for policy in policies):
            raise TypeError("column_tolerances must contain NumericTolerance values")
        if any(len(row) != len(policies) for rows in (rows_a, rows_b) for row in rows):
            return False
    else:
        policies = None

    def row_matches(row_a: Sequence[Any], row_b: Sequence[Any]) -> bool:
        if len(row_a) != len(row_b):
            return False
        return all(
            _values_equal(a, b, policies[index] if policies is not None else tolerance)
            for index, (a, b) in enumerate(zip(row_a, row_b))
        )

    sorted_a = sorted((tuple(row) for row in rows_a), key=_row_sort_key)
    sorted_b = sorted((tuple(row) for row in rows_b), key=_row_sort_key)
    if all(row_matches(row_a, row_b) for row_a, row_b in zip(sorted_a, sorted_b)):
        return True

    # Without floats, the comparison is an equivalence relation and the
    # canonical sort order is sufficient. Float tolerance is not transitive:
    # two valid pairings can cross in lexicographic row order.
    if not any(
        isinstance(value, float)
        for rows in (sorted_a, sorted_b)
        for row in rows
        for value in row
    ):
        return False

    adjacency: List[List[int]] = []
    for row_a in sorted_a:
        candidates = [
            index
            for index, row_b in enumerate(sorted_b)
            if row_matches(row_a, row_b)
        ]
        if not candidates:
            return False
        adjacency.append(candidates)

    # Find a maximum bipartite matching. Each row on the right can satisfy
    # exactly one row on the left, preserving duplicate multiplicity.
    count = len(sorted_a)
    infinity = count + 1
    pair_left = [-1] * count
    pair_right = [-1] * count
    distance = [infinity] * count

    def breadth_first_search() -> int:
        queue: List[int] = []
        for left in range(count):
            if pair_left[left] == -1:
                distance[left] = 0
                queue.append(left)
            else:
                distance[left] = infinity

        shortest = infinity
        cursor = 0
        while cursor < len(queue):
            left = queue[cursor]
            cursor += 1
            if distance[left] >= shortest:
                continue
            for right in adjacency[left]:
                mate = pair_right[right]
                if mate == -1:
                    shortest = distance[left] + 1
                elif distance[mate] == infinity:
                    distance[mate] = distance[left] + 1
                    queue.append(mate)
        return shortest

    def depth_first_search(left: int, shortest: int) -> bool:
        for right in adjacency[left]:
            mate = pair_right[right]
            if mate == -1:
                if distance[left] + 1 == shortest:
                    pair_left[left] = right
                    pair_right[right] = left
                    return True
            elif distance[mate] == distance[left] + 1 and depth_first_search(mate, shortest):
                pair_left[left] = right
                pair_right[right] = left
                return True
        distance[left] = infinity
        return False

    matched = 0
    while True:
        shortest = breadth_first_search()
        if shortest == infinity:
            break
        for left in range(count):
            if pair_left[left] == -1 and depth_first_search(left, shortest):
                matched += 1
    return matched == count


def _rewrite_pg_any_array_subqueries(sql: str) -> str:
    """Emulation only: ``x = ANY (ARRAY(<subquery>))`` -> ``x IN (<subquery>)``."""
    out: List[str] = []
    i = 0
    marker = "= ANY (ARRAY("
    while True:
        j = sql.find(marker, i)
        if j < 0:
            out.append(sql[i:])
            return "".join(out)
        out.append(sql[i:j])
        k = j + len(marker)
        depth = 1
        m = k
        while depth:
            if sql[m] == "(":
                depth += 1
            elif sql[m] == ")":
                depth -= 1
            m += 1
        out.append("IN (" + sql[k:m - 1] + ")")
        i = m + 1  # skip the closing parenthesis of ANY (...)


def _midpoint_rounded_sqrt(q: Fraction) -> float:
    """sqrt(q) of a non-negative Fraction rounded once to binary64 (nearest,
    ties to even), found by exact comparison of q with the squared rounding
    midpoints around a floating-point estimate: independent of the integer
    square-root construction matview generates."""
    if q == 0:
        return 0.0
    dmax = 1.7976931348623157e308
    ovf_mid = Fraction(dmax) + Fraction(math.ulp(dmax)) / 2
    if q >= ovf_mid * ovf_mid:
        return math.inf
    k = (q.numerator.bit_length() - q.denominator.bit_length()) // 2
    try:
        c = math.ldexp(math.sqrt(float(q / Fraction(4) ** k)), k)
    except OverflowError:
        c = dmax
    for _ in range(4):
        lo = (Fraction(math.nextafter(c, 0.0)) + Fraction(c)) / 2 if c > 0 else Fraction(0)
        hi = ovf_mid if c == dmax else (Fraction(c) + Fraction(math.nextafter(c, math.inf))) / 2
        even = (struct.unpack(">Q", struct.pack(">d", c))[0] & 1) == 0
        if lo * lo < q < hi * hi or (even and q in (lo * lo, hi * hi)):
            return c
        c = math.nextafter(c, math.inf) if q >= hi * hi else math.nextafter(c, 0.0)
    raise AssertionError(f"no correctly rounded square root found for {q}")


def _register_sqlite_compat_udfs(conn: sqlite3.Connection, dialect: Dialect = Dialect.SQLITE) -> None:
    """Registers PostgreSQL/MySQL compatibility functions & aggregates on a SQLite connection for cross-dialect testing."""
    import math

    def _create_scalar(name: str, num_args: int, function: Callable[..., Any]) -> None:
        if hasattr(conn, "create_scalar_function"):  # APSW
            conn.create_scalar_function(name, function, num_args)
        else:  # sqlite3 and SQLCipher DB-API connections
            conn.create_function(name, num_args, function)

    def _create_aggregate(name: str, aggregate_class: type) -> None:
        if hasattr(conn, "create_aggregate_function"):  # APSW
            class _ApswAggregate(aggregate_class):
                def final(self) -> Any:
                    return self.finalize()
            conn.create_aggregate_function(name, _ApswAggregate, 1)
        else:  # sqlite3 and SQLCipher DB-API connections
            conn.create_aggregate(name, 1, aggregate_class)

    _create_scalar("SQRT", 1, lambda x: math.sqrt(float(x)) if x is not None and float(x) >= 0 else None)
    _create_scalar("LEAST", 2, lambda a, b: min(a, b) if (a is not None and b is not None) else None)
    _create_scalar("GREATEST", 2, lambda a, b: max(a, b) if (a is not None and b is not None) else None)
    _create_scalar("IF", 3, lambda cond, a, b: a if cond else b)
    # PostgreSQL group-lock keys (emulation: any stable 63-bit hash).
    _create_scalar(
        "hashtextextended", 2,
        lambda text, seed: int.from_bytes(hashlib.sha256(f"{seed}:{text}".encode()).digest()[:8], "big") >> 1,
    )

    def _concat(*args: Any) -> Optional[str]:
        if any(a is None for a in args):
            return None
        return "".join(str(a) for a in args)

    def _concat_ws(sep: Any, *args: Any) -> Optional[str]:
        if sep is None:
            return None
        return str(sep).join(str(a) for a in args if a is not None)

    _create_scalar("CONCAT", -1, _concat)
    _create_scalar("CONCAT_WS", -1, _concat_ws)
    _create_scalar("OCTET_LENGTH", 1, lambda s: len(str(s).encode("utf-8")) if s is not None else None)
    try:
        conn.create_collation("utf8mb4_bin", lambda a, b: (a > b) - (a < b))
        conn.create_collation("utf8mb4_unicode_ci", lambda a, b: (a.lower() > b.lower()) - (a.lower() < b.lower()))
    except Exception:
        pass
    # MySQL/MariaDB collation-aware group keys: WEIGHT_STRING / SHA2 emulation (the
    # transpiled suites only need key equality, so the UTF-8 bytes stand in for the weights).
    _create_scalar(
        "WEIGHT_STRING", 1,
        lambda v: None if v is None else (bytes(v) if isinstance(v, (bytes, bytearray)) else str(v).encode("utf-8")),
    )
    _create_scalar(
        "SHA2", 2,
        lambda v, bits: None if v is None else hashlib.sha256(
            bytes(v) if isinstance(v, (bytes, bytearray)) else str(v).encode("utf-8")
        ).hexdigest(),
    )
    _create_scalar("RIGHT", 2, lambda v, n: None if v is None else str(v)[-int(n):] if int(n) > 0 else "")
    def _trim_trailing(v: Any, rem: Any) -> Any:
        if v is None or rem is None:
            return None
        v, rem = str(v), str(rem)
        while rem and v.endswith(rem):
            v = v[: -len(rem)]
        return v

    _create_scalar("MV_TRIM_TRAILING", 2, _trim_trailing)
    _create_scalar(
        "REGEXP_SUBSTR", 2,
        lambda v, pat: None if v is None else (lambda m: m.group(0) if m else None)(re.search(str(pat), str(v))),
    )
    _create_scalar("PG_ROW_KEY", -1, lambda *args: "(" + ",".join("" if a is None else str(a) for a in args) + ")")

    def _exact_stat(vals: Sequence[Any], *, sample: bool, std: bool) -> Optional[float]:
        from fractions import Fraction

        fr: List[Fraction] = []
        for x in vals:
            if isinstance(x, int) and not isinstance(x, bool):
                fr.append(Fraction(x))
            else:
                fx = float(x)
                if not math.isfinite(fx):
                    return None
                fr.append(Fraction(fx))
        n = len(fr)
        if n < (2 if sample else 1):
            return None
        mean = sum(fr, Fraction(0)) / n
        var = sum(((v - mean) ** 2 for v in fr), Fraction(0)) / (n - 1 if sample else n)
        if not std:
            try:
                return float(var)
            except OverflowError:
                return float("inf")
        return _midpoint_rounded_sqrt(var)

    class _VarPopAgg:
        def __init__(self) -> None:
            self.vals: List[Any] = []
        def step(self, x: Any) -> None:
            if x is not None:
                self.vals.append(x)
        def finalize(self) -> Optional[float]:
            return _exact_stat(self.vals, sample=False, std=False)

    class _VarSampAgg:
        def __init__(self) -> None:
            self.vals: List[Any] = []
        def step(self, x: Any) -> None:
            if x is not None:
                self.vals.append(x)
        def finalize(self) -> Optional[float]:
            return _exact_stat(self.vals, sample=True, std=False)

    class _StdPopAgg(_VarPopAgg):
        def finalize(self) -> Optional[float]:
            return _exact_stat(self.vals, sample=False, std=True)

    class _StdSampAgg(_VarSampAgg):
        def finalize(self) -> Optional[float]:
            return _exact_stat(self.vals, sample=True, std=True)

    class _BitAndAgg:
        def __init__(self) -> None:
            self.acc: Optional[int] = None
        def step(self, x: Any) -> None:
            if x is not None:
                self.acc = int(x) if self.acc is None else (self.acc & int(x))
        def finalize(self) -> Optional[int]:
            if self.acc is None and dialect == Dialect.MYSQL:
                return -1
            return self.acc

    class _BitOrAgg:
        def __init__(self) -> None:
            self.acc: Optional[int] = None
        def step(self, x: Any) -> None:
            if x is not None:
                self.acc = int(x) if self.acc is None else (self.acc | int(x))
        def finalize(self) -> Optional[int]:
            if self.acc is None and dialect == Dialect.MYSQL:
                return 0
            return self.acc

    class _BitXorAgg:
        def __init__(self) -> None:
            self.acc: Optional[int] = None
        def step(self, x: Any) -> None:
            if x is not None:
                self.acc = int(x) if self.acc is None else (self.acc ^ int(x))
        def finalize(self) -> Optional[int]:
            if self.acc is None and dialect == Dialect.MYSQL:
                return 0
            return self.acc

    class _BoolAndAgg:
        def __init__(self) -> None:
            self.seen = False
            self.all_true = True
        def step(self, x: Any) -> None:
            if x is not None:
                self.seen = True
                if not bool(x):
                    self.all_true = False
        def finalize(self) -> Optional[int]:
            return (1 if self.all_true else 0) if self.seen else None

    class _BoolOrAgg:
        def __init__(self) -> None:
            self.seen = False
            self.any_true = False
        def step(self, x: Any) -> None:
            if x is not None:
                self.seen = True
                if bool(x):
                    self.any_true = True
        def finalize(self) -> Optional[int]:
            return (1 if self.any_true else 0) if self.seen else None

    _create_aggregate("VAR_POP", _VarPopAgg)
    _create_aggregate("VARIANCE", _VarPopAgg)
    _create_aggregate("VAR_SAMP", _VarSampAgg)
    _create_aggregate("STDDEV_POP", _StdPopAgg)
    _create_aggregate("STDDEV", _StdPopAgg)
    _create_aggregate("STD", _StdPopAgg)
    _create_aggregate("STDDEV_SAMP", _StdSampAgg)
    _create_aggregate("BIT_AND", _BitAndAgg)
    _create_aggregate("BIT_OR", _BitOrAgg)
    _create_aggregate("BIT_XOR", _BitXorAgg)
    _create_aggregate("BOOL_AND", _BoolAndAgg)
    _create_aggregate("EVERY", _BoolAndAgg)
    _create_aggregate("BOOL_OR", _BoolOrAgg)


def _strip_row_locking_clause(s: str) -> str:
    # SQLite has no row locks (writers are serialized); emulate
    # `SELECT ... FOR UPDATE/SHARE [NOWAIT]` / `LOCK IN SHARE MODE` as a plain read.
    had_lism = bool(re.search(r"\bLOCK\s+IN\s+SHARE\s+MODE\b", s, flags=re.IGNORECASE))
    s = re.sub(r"\s+LOCK\s+IN\s+SHARE\s+MODE\b", "", s, flags=re.IGNORECASE)
    s = re.sub(
        r"\s+FOR\s+(?:UPDATE|(?:KEY\s+)?SHARE)(?:\s+NOWAIT)?\b",
        "",
        s,
        flags=re.IGNORECASE,
    )
    if had_lism and re.search(r"\b(?:UNION|INTERSECT|EXCEPT)\b", s, flags=re.IGNORECASE):
        # MySQL requires `(SELECT ... LOCK IN SHARE MODE) UNION ALL (SELECT ... LOCK IN SHARE MODE)`,
        # whereas SQLite rejects parenthesized set-operation arms. Unwrap arms whose
        # parens only enclose a SELECT adjacent to a set operator.
        from matview.sql_frontend import _tokenize_sql
        from sqlglot import TokenType as _TT

        toks = _tokenize_sql(s, read="mysql")
        setop_t = (_TT.UNION, _TT.INTERSECT, _TT.EXCEPT)
        arm_barrier_t = (
            _TT.UNION,
            _TT.INTERSECT,
            _TT.EXCEPT,
            _TT.ORDER_BY,
            _TT.LIMIT,
            _TT.OFFSET,
            _TT.FETCH,
        )
        stack: List[int] = []
        match_close: Dict[int, int] = {}
        depths: List[int] = [0] * len(toks)
        cur_d = 0
        for idx, tk in enumerate(toks):
            if tk.token_type == _TT.L_PAREN:
                depths[idx] = cur_d
                stack.append(idx)
                cur_d += 1
            elif tk.token_type == _TT.R_PAREN:
                if stack:
                    match_close[stack.pop()] = idx
                cur_d = max(0, cur_d - 1)
                depths[idx] = cur_d
            else:
                depths[idx] = cur_d
        remove_spans: List[Tuple[int, int]] = []
        for open_i, close_i in match_close.items():
            if open_i + 1 >= close_i or toks[open_i + 1].token_type != _TT.SELECT:
                continue
            inner_d = depths[open_i] + 1
            # Never unwrap arms that contain nested set operations (precedence)
            # or per-arm ORDER BY / LIMIT / OFFSET / FETCH.
            if any(
                depths[k] == inner_d and toks[k].token_type in arm_barrier_t
                for k in range(open_i + 1, close_i)
            ):
                continue
            p = open_i - 1
            while p >= 0 and toks[p].text.upper() in ("ALL", "DISTINCT"):
                p -= 1
            prev_is_setop = p >= 0 and toks[p].token_type in setop_t
            next_is_setop = close_i + 1 < len(toks) and toks[close_i + 1].token_type in setop_t
            if prev_is_setop or next_is_setop:
                remove_spans.append((toks[open_i].start, toks[open_i].end + 1))
                remove_spans.append((toks[close_i].start, toks[close_i].end + 1))
        if remove_spans:
            for start_p, end_p in sorted(remove_spans, reverse=True):
                s = s[:start_p] + s[end_p:]
    return s


def _paren_balanced_pattern(depth: int) -> str:
    """A regex for one character or parenthesized group, nested `depth` deep."""
    pat = r"[^()]"
    for _ in range(depth):
        pat = rf"(?:[^()]|\({pat}*\))"
    return pat


# Canonical keys nest calls (ROW(<key fn>(CAST(... AS TEXT)))::TEXT).
_PAREN_BALANCED = _paren_balanced_pattern(5)


def _transpile_pg_expr_to_sqlite(sql: str) -> str:
    s = _strip_row_locking_clause(sql)
    # `AGG(x ORDER BY t.ctid)` pins PostgreSQL's accumulation to sequential-scan
    # order; SQLite has no ctid (and visits a table in rowid order).
    s = re.sub(r"\s+ORDER\s+BY\s+(?:[A-Za-z0-9_]+|\"[^\"]+\")\.ctid\b", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+WITH\s*\([^)]*fillfactor[^)]*\)", "", s, flags=re.IGNORECASE)
    # SQLite does not support PostgreSQL derived-table column alias lists
    # (`AS __mv_init (c1, c2)` / `AS __mv_src (c1, c2)`).
    s = re.sub(
        r'\bAS\s+(__mv_(?:init|src))\s*\((?:[^()"]+|"(?:""|[^"])*")+\)',
        r"AS \1",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        r"\bFROM\s+generate_series\s*\(\s*(-?\d+)\s*,\s*(-?\d+)\s*\)\s+AS\s+([A-Za-z0-9_]+)\b",
        r"FROM (WITH RECURSIVE __mv_gs(\3) AS (SELECT \1 UNION ALL SELECT \3 + 1 FROM __mv_gs WHERE \3 < \2) SELECT \3 FROM __mv_gs) AS \3",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(rf"\bCAST\s*\(\s*ROW\s*\(({_PAREN_BALANCED}+)\)\s+AS\s+(?:pg_catalog\s*\.\s*)?TEXT\s*\)", r"PG_ROW_KEY(\1)", s, flags=re.IGNORECASE)
    s = re.sub(rf"\bROW\s*\(({_PAREN_BALANCED}+)\)\s*::\s*(?:pg_catalog\s*\.\s*)?TEXT\b", r"PG_ROW_KEY(\1)", s, flags=re.IGNORECASE)
    # Schema-qualified catalog names: `pg_catalog.octet_length(x)` is the byte
    # length of the text (SQLite: LENGTH of its BLOB cast); `pg_catalog.text`
    # is plain TEXT.
    s = re.sub(
        rf"\bpg_catalog\s*\.\s*octet_length\s*\(({_PAREN_BALANCED}+)\)",
        r"LENGTH(CAST(\1 AS BLOB))",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"\bpg_catalog\s*\.\s*(?=text\b)", "", s, flags=re.IGNORECASE)
    # PostgreSQL numeric division never truncates; emulate a `(x)::NUMERIC`
    # operand with REAL arithmetic rather than SQLite integer division.
    s = re.sub(r"::\s*NUMERIC\b", " * 1.0", s, flags=re.IGNORECASE)
    s = re.sub(r"::\s*(?:pg_catalog\s*\.\s*)?(?:TEXT|BIGINT|DOUBLE\s+PRECISION|INTEGER|BOOLEAN)\b", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\bIS\s+NOT\s+DISTINCT\s+FROM\b", "IS", s, flags=re.IGNORECASE)
    s = re.sub(r"\bIS\s+DISTINCT\s+FROM\b", "IS NOT", s, flags=re.IGNORECASE)
    s = re.sub(r"\bDOUBLE\s+PRECISION\b", "REAL", s, flags=re.IGNORECASE)
    s = re.sub(r"\bBOOLEAN\b", "INTEGER", s, flags=re.IGNORECASE)
    s = re.sub(r"\bTRUE\b", "1", s, flags=re.IGNORECASE)
    s = re.sub(r"\bFALSE\b", "0", s, flags=re.IGNORECASE)
    # Replace PostgreSQL bitwise XOR `#` with SQLite equivalent `((a | b) - (a & b))`
    for _ in range(3):
        s = re.sub(
            r"\(([^()#]+?)\s*#\s*(\((?:[^()]|\([^()]*\))*\)|[A-Za-z0-9_.]+)\)",
            r"((\1 | \2) - (\1 & \2))",
            s,
        )
    return s


def _rewrite_mysql_trim_trailing(sql: str) -> str:
    """``TRIM(TRAILING rem FROM str)`` (no SQLite syntax) as ``MV_TRIM_TRAILING(str, rem)``,
    which removes repeated trailing occurrences of ``rem`` like MySQL/MariaDB do. The
    arguments may nest parentheses and quoted strings."""
    pat = re.compile(r"\bTRIM\s*\(\s*TRAILING\s+", re.IGNORECASE)
    while True:
        m = pat.search(sql)
        if not m:
            return sql
        depth, i, quote, split = 1, m.end(), "", -1
        while i < len(sql) and depth:
            ch = sql[i]
            if quote:
                if ch == quote:
                    quote = ""
            elif ch in "'\"`":
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif depth == 1 and split < 0 and re.match(r"\sFROM\s", sql[i:i + 6], re.IGNORECASE):
                split = i
            i += 1
        if depth or split < 0:
            raise ValueError(f"cannot emulate TRIM(TRAILING ...) in: {sql[m.start():m.start() + 120]}")
        rem, src = sql[m.end():split].strip(), sql[split + 5:i - 1].strip()
        sql = f"{sql[:m.start()]}MV_TRIM_TRAILING({src}, {rem}){sql[i:]}"


def _transpile_mysql_expr_to_sqlite(sql: str, pk_cols: Sequence[str] = ("__mv_pk",)) -> str:
    s = _rewrite_mysql_trim_trailing(_strip_row_locking_clause(sql))
    s = re.sub(r"\bCREATE\s+ALGORITHM\s*=\s*\w+\s+VIEW\b", "CREATE VIEW", s, flags=re.IGNORECASE)
    s = re.sub(r"\bBIGINT\s+UNSIGNED\b", "INTEGER", s, flags=re.IGNORECASE)
    s = s.replace("18446744073709551615", "-1")
    s = re.sub(r"(?<!ELSE )\bBIT_XOR\s*\(\s*([^()]+?)\s*\)", r"COALESCE(BIT_XOR(\1), 0)", s, flags=re.IGNORECASE)
    s = re.sub(r"(?<!ELSE )\bBIT_OR\s*\(\s*([^()]+?)\s*\)", r"COALESCE(BIT_OR(\1), 0)", s, flags=re.IGNORECASE)
    s = re.sub(r"(?<!ELSE )\bBIT_AND\s*\(\s*([^()]+?)\s*\)", r"COALESCE(BIT_AND(\1), -1)", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+FROM\s+DUAL\b", "", s, flags=re.IGNORECASE)
    s = s.replace("<=>", " IS ")
    # Unchanged-row guard: MySQL binary-string comparison; SQLite compares
    # BLOBs bytewise (a cast to "BINARY" would get NUMERIC affinity).
    s = re.sub(r"\bAS\s+BINARY\s*\)", "AS BLOB)", s, flags=re.IGNORECASE)
    s = re.sub(r"\bCAST\s*\(([^)]+?)\s+AS\s+CHAR(?:\(\d+\))?(?:\s+CHARACTER\s+SET\s+\w+)?\s*\)", r"CAST(\1 AS TEXT)", s, flags=re.IGNORECASE)
    s = re.sub(r"\bCHARACTER\s+SET\s+\w+\b", "", s, flags=re.IGNORECASE)
    # MySQL `/` is never integer division; emulate a DECIMAL-cast dividend
    # with REAL arithmetic rather than SQLite integer division.
    s = re.sub(r"\bAS\s+DECIMAL\s*\(\s*\d+\s*,\s*\d+\s*\)\s*\)", "AS REAL)", s, flags=re.IGNORECASE)
    s = re.sub(r"\bCOLLATE\s+\w+\b", "", s, flags=re.IGNORECASE)
    # Replace MySQL bitwise XOR `^`
    for _ in range(3):
        s = re.sub(
            r"\(([^()^]+?)\s*\^\s*(\((?:[^()]|\([^()]*\))*\)|VALUES\([^)]+\)|[A-Za-z0-9_.]+)\)",
            r"((\1 | \2) - (\1 & \2))",
            s,
        )
    # Replace `VALUES(col)` with `excluded.col`
    s = re.sub(r"\bVALUES\s*\(\s*([A-Za-z0-9_]+)\s*\)", r"excluded.\1", s, flags=re.IGNORECASE)
    return s


# -----------------------------------------------------------------------------
# Live External Database Verification & 50-View x 33-Step Battery
# -----------------------------------------------------------------------------


def _is_expression_result_name(name: str) -> bool:
    """Whether a result column name was derived from an unaliased expression."""
    return any(ch in name for ch in "()*,+-/% '\"") or name.lower().startswith(("col_", "__matview_", "?column?"))


def _driver_family(cur: Any) -> str:
    module = type(cur).__module__.split(".")[0].lower()
    if module.startswith("psycopg"):
        return "postgres"
    if module in ("pymysql", "mysqldb", "mysql"):
        return "mysql"
    return module


# Known, unmodelled MySQL/MariaDB result metadata (open TODO item "Model
# MySQL/MariaDB Result Nullability, DECIMAL Precision and String Length").
# These fields are NOT compared on the MySQL family until fixed; every other
# field is. Values, Python types, Decimal scale, type codes and DECIMAL scale
# stay exact:
#   - nullability (NOT_NULL flag / IS_NULLABLE) of materialized columns,
#   - the precision (max digits) of DECIMAL aggregate/expression results
#     (MySQL derives e.g. SUM(INT) as DECIMAL(32,0); the backing column uses 65),
#   - the declared length and the meaningless "decimals" field of string
#     expression results (VARCHAR(191) column vs the derived VARCHAR(16)).
MYSQL_UNMODELLED_METADATA = ("null_ok", "decimal_precision", "string_length")
_MYSQL_STRING_TYPE_CODES = (15, 252, 253, 254)


def _result_description_mismatches(
    family: str, mv_description: Optional[Sequence[Any]], live_description: Optional[Sequence[Any]]
) -> List[str]:
    """Compare DB-API result metadata of the reader and the live SELECT.

    Column count always. Names when neither side is an unaliased expression
    (engines name those differently). Type code, scale and nullability when
    the driver reports them (SQLite drivers report None, so only row values
    and Python types are compared there). Precision for every PostgreSQL
    column (psycopg2 derives it from the type modifier, e.g. NUMERIC(18,4))
    but not for MySQL/MariaDB: PyMySQL's precision of integer and floating
    columns is the wire display width (BIGINT column 20 vs COUNT(*) 21,
    DOUBLE column 22 vs SUM 23), not a result-type property, and DECIMAL
    precision is a known unmodelled gap (MYSQL_UNMODELLED_METADATA).
    """
    if mv_description is None or live_description is None:
        return [] if mv_description is live_description else ["result description missing on one side"]
    if len(mv_description) != len(live_description):
        return [f"column count differs (materialized={len(mv_description)}, live={len(live_description)})"]
    out: List[str] = []
    for index, (mv_col, live_col) in enumerate(zip(mv_description, live_description)):
        mv_t, live_t = tuple(mv_col), tuple(live_col)
        mv_name, live_name = str(mv_t[0]), str(live_t[0])
        if (
            mv_name.lower() != live_name.lower()
            and not _is_expression_result_name(mv_name)
            and not _is_expression_result_name(live_name)
        ):
            out.append(f"column {index} name differs (materialized={mv_name!r}, live={live_name!r})")
        fields = [("type_code", 1), ("scale", 5), ("null_ok", 6)]
        if family == "postgres":
            fields.append(("precision", 4))
        if family == "mysql":
            # See MYSQL_UNMODELLED_METADATA.
            fields.remove(("null_ok", 6))
            if live_t[1] in _MYSQL_STRING_TYPE_CODES:
                fields.remove(("scale", 5))
        for field_name, pos in fields:
            a = mv_t[pos] if len(mv_t) > pos else None
            b = live_t[pos] if len(live_t) > pos else None
            if a is None and b is None:
                continue
            if a != b:
                out.append(f"column {index} ({live_name}) {field_name} differs (materialized={a!r}, live={b!r})")
    return out


def _value_representation(value: Any) -> Tuple[str, Any]:
    """Python type plus, for Decimals, the exact digits and exponent."""
    if isinstance(value, Decimal):
        return ("Decimal", str(value))
    return (type(value).__name__, None)


def _result_representation_mismatches(
    mv_rows: Sequence[Sequence[Any]], live_rows: Sequence[Sequence[Any]]
) -> List[str]:
    """Per-column multisets of value types and exact Decimal representations.

    Row matching compares numbers numerically (it bridges int/Decimal/float
    for the cross-engine comparisons); a native reader must also return the
    same Python types and the same Decimal scale (`0` vs `0.0` is a visible
    difference in text output and arithmetic) as the live query.
    """
    from collections import Counter

    if not mv_rows or not live_rows or len(mv_rows[0]) != len(live_rows[0]):
        return []
    out: List[str] = []
    for col in range(len(live_rows[0])):
        mv_c = Counter(_value_representation(r[col]) for r in mv_rows)
        live_c = Counter(_value_representation(r[col]) for r in live_rows)
        if mv_c != live_c:
            out.append(
                f"column {col} value representations differ: "
                f"materialized-only={sorted((mv_c - live_c).items())[:5]} "
                f"live-only={sorted((live_c - mv_c).items())[:5]}"
            )
    return out


def _verify_external_db_mv(
    cur,
    mv_name: str,
    select_sql: Any,
    context: str = "",
    column_types_cache: Optional[Dict[Tuple[str, ...], Dict[str, List[str]]]] = None,
) -> None:
    """Assert that ``mv_name`` returns exactly what ``select_sql`` (the live
    view) returns on the cursor's current database state.

    ``column_types_cache`` (optional) memoizes the declared column types of the
    base tables. Pass it only while the base-table DDL cannot change (run_batch
    does so per schema chunk whose mutations are DML and transaction control).
    """
    if isinstance(select_sql, NoLiveView):
        if select_sql.view_name not in NO_LIVE_VIEW_EXCLUSIONS:
            NO_LIVE_VIEW_EXCLUSIONS[select_sql.view_name] = select_sql.reason
            print(f"  [EXCLUDED] {select_sql.view_name}: {select_sql.reason}")
        return
    cur.execute(f"SELECT * FROM {mv_name}")
    mv_rows = [tuple(row) for row in cur.fetchall()]
    mv_description = getattr(cur, "description", None)
    cur.execute(select_sql)
    live_rows = [tuple(row) for row in cur.fetchall()]
    live_description = getattr(cur, "description", None)
    # Every output is compared exactly, except VAR/STDDEV on SQLite (see
    # _AGGREGATE_NUMERIC_TOLERANCES); _values_equal applies that budget only
    # when at least one returned value is a float.
    column_policies = _query_column_tolerances(
        select_sql, native_statistics=_cursor_is_native_server(cur)
    )
    if mv_name.lower() in _ORDER_SENSITIVE_OPT_IN_VIEWS:
        tables = _referenced_table_names(select_sql)
        if column_types_cache is None:
            declared_types = _column_types(cur, tables)
        else:
            if tables not in column_types_cache:
                column_types_cache[tables] = _column_types(cur, tables)
            declared_types = column_types_cache[tables]
        excluded = _order_sensitive_projection_indices(select_sql, declared_types, _cursor_flavor(cur))
        if excluded is None or column_policies is None:
            raise AssertionError(
                f"[{context}] opted-in order-sensitive view {mv_name} needs a statically known "
                f"projection list to exclude its best-effort columns by name"
            )
        # A view the library refused although the oracle finds every
        # aggregate exact keeps every column compared exactly.
        column_policies = tuple(
            VALUE_NOT_COMPARED if index in excluded else policy
            for index, policy in enumerate(column_policies)
        )
    if not _rows_equal(
        mv_rows, live_rows, column_tolerances=column_policies
    ):
        raise AssertionError(
            f"[{context}] External DB MV mismatch on {mv_name}!\n"
            f"  Query: {select_sql}\n"
            f"  MV ({len(mv_rows)} rows):   {mv_rows[:10]}\n"
            f"  Live ({len(live_rows)} rows): {live_rows[:10]}"
        )
    metadata = _result_description_mismatches(_driver_family(cur), mv_description, live_description)
    # A transpiled cursor runs PostgreSQL/MySQL-targeted SQL on SQLite: it
    # emulates the target's values, not its result types, so Python value
    # types are only meaningful on a real engine (or native SQLite).
    if type(cur).__name__ != "TranspiledCursorAdapter":
        metadata += _result_representation_mismatches(mv_rows, live_rows)
    if metadata:
        raise AssertionError(
            f"[{context}] External DB MV result metadata mismatch on {mv_name}!\n"
            f"  Query: {select_sql}\n  " + "\n  ".join(metadata)
        )


def _get_live_engine_50_view_battery(dialect: Dialect) -> Tuple[str, List[Tuple[str, str]]]:
    """
    Returns a 4-table schema (`warehouses`, `customers`, `orders`, `order_tags` with composite PK)
    and 50 comprehensive view definitions exercising every generator strategy, aggregate function,
    join topology, set operation, CTE pattern, window function, and edge case for `dialect`.
    """
    if dialect == Dialect.POSTGRES:
        schema = """
        CREATE TABLE warehouses (
            id INT PRIMARY KEY,
            w_code VARCHAR(32) NOT NULL,
            country VARCHAR(32)
        );
        CREATE TABLE customers (
            id INT PRIMARY KEY,
            w_id INT,
            name VARCHAR(100) NOT NULL,
            tier VARCHAR(32) NOT NULL
        );
        CREATE TABLE orders (
            id INT PRIMARY KEY,
            customer_id INT NOT NULL,
            region VARCHAR(32),
            category VARCHAR(32) NOT NULL,
            amount DOUBLE PRECISION,
            qty INT NOT NULL,
            flags INT NOT NULL,
            is_paid BOOLEAN NOT NULL,
            status VARCHAR(32) NOT NULL
        );
        CREATE TABLE order_tags (
            order_id INT NOT NULL,
            tag VARCHAR(32) NOT NULL,
            weight INT NOT NULL,
            PRIMARY KEY (order_id, tag)
        );
        """
    elif dialect == Dialect.MYSQL:
        schema = """
        CREATE TABLE warehouses (
            id INT PRIMARY KEY,
            w_code VARCHAR(32) NOT NULL,
            country VARCHAR(32)
        );
        CREATE TABLE customers (
            id INT PRIMARY KEY,
            w_id INT,
            name VARCHAR(100) NOT NULL,
            tier VARCHAR(32) NOT NULL
        );
        CREATE TABLE orders (
            id INT PRIMARY KEY,
            customer_id INT NOT NULL,
            region VARCHAR(32),
            category VARCHAR(32) NOT NULL,
            amount DOUBLE,
            qty INT NOT NULL,
            flags INT NOT NULL,
            is_paid INT NOT NULL,
            status VARCHAR(32) NOT NULL
        );
        CREATE TABLE order_tags (
            order_id INT NOT NULL,
            tag VARCHAR(32) NOT NULL,
            weight INT NOT NULL,
            PRIMARY KEY (order_id, tag)
        );
        """
    else:
        schema = """
        CREATE TABLE warehouses (
            id INTEGER PRIMARY KEY,
            w_code TEXT NOT NULL,
            country TEXT
        );
        CREATE TABLE customers (
            id INTEGER PRIMARY KEY,
            w_id INTEGER,
            name TEXT NOT NULL,
            tier TEXT NOT NULL
        );
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY,
            customer_id INTEGER NOT NULL,
            region TEXT,
            category TEXT NOT NULL,
            amount REAL,
            qty INTEGER NOT NULL,
            flags INTEGER NOT NULL,
            is_paid INTEGER NOT NULL,
            status TEXT NOT NULL
        );
        CREATE TABLE order_tags (
            order_id INTEGER NOT NULL,
            tag TEXT NOT NULL,
            weight INTEGER NOT NULL,
            PRIMARY KEY (order_id, tag)
        );
        """

    if dialect == Dialect.POSTGRES:
        v01 = "SELECT region, COUNT(*) AS cnt, COUNT(amount) AS ca, SUM(amount) AS s_amt, AVG(amount) AS a_amt, MIN(qty) AS mn_q, MAX(qty) AS mx_q, VAR_POP(amount) AS vp, VAR_SAMP(amount) AS vs, STDDEV_POP(amount) AS sdp, STDDEV_SAMP(amount) AS sds, BIT_AND(flags) AS ba, BIT_OR(flags) AS bo, BIT_XOR(flags) AS bx, BOOL_AND(is_paid) AS all_p, BOOL_OR(is_paid) AS any_p FROM orders WHERE status = 'settled' GROUP BY region HAVING COUNT(*) >= 1"
        v02 = "SELECT category, COUNT(*) AS cnt, COUNT(*) FILTER (WHERE is_paid) AS paid_cnt, SUM(amount) FILTER (WHERE status = 'settled') AS settled_sum, AVG(amount) FILTER (WHERE qty >= 2) AS bulk_avg FROM orders GROUP BY category"
        v10 = "SELECT region, SUM(amount) AS s_amt, AVG(amount) AS a_amt, MIN(qty) AS mn_q, MAX(qty) AS mx_q, VAR_POP(amount) AS vp, BIT_XOR(flags) AS bx, BOOL_AND(is_paid) AS all_p, BOOL_OR(is_paid) AS any_p FROM orders WHERE status = 'settled' GROUP BY region"
        v12 = "SELECT COUNT(*) AS cnt, COUNT(amount) AS ca, SUM(amount) AS s_amt, AVG(amount) AS a_amt, MIN(qty) AS mn_q, MAX(qty) AS mx_q, VAR_POP(amount) AS vp, STDDEV_SAMP(amount) AS sds, BOOL_AND(is_paid) AS all_p, BOOL_OR(is_paid) AS any_p FROM orders"
        v15 = "SELECT c.tier, o.region, COUNT(*) AS cnt, COUNT(o.amount) AS ca, SUM(o.amount * o.qty) AS rev, AVG(o.amount) AS avg_amt, MIN(o.qty) AS mnq, MAX(o.qty) AS mxq, VAR_POP(o.amount) AS vp, STDDEV_SAMP(o.amount) AS sds, BIT_XOR(o.flags) AS bx, BOOL_AND(o.is_paid) AS all_p, BOOL_OR(o.is_paid) AS any_p FROM orders o INNER JOIN customers c ON o.customer_id = c.id WHERE o.status = 'settled' GROUP BY c.tier, o.region"
        v36 = "WITH u AS (SELECT region AS k, amount AS v, flags AS f FROM orders WHERE status = 'settled' UNION ALL SELECT tier AS k, 10.0 AS v, 3 AS f FROM customers) SELECT k, COUNT(*) AS cnt, COUNT(v) AS cv, SUM(v) AS sv, AVG(v) AS av, MIN(v) AS mnv, MAX(v) AS mxv, VAR_POP(v) AS vp, STDDEV_SAMP(v) AS sds, BIT_XOR(f) AS bx FROM u GROUP BY k"
    elif dialect == Dialect.MYSQL:
        v01 = "SELECT region, COUNT(*) AS cnt, COUNT(amount) AS ca, SUM(amount) AS s_amt, AVG(amount) AS a_amt, MIN(qty) AS mn_q, MAX(qty) AS mx_q, VAR_POP(amount) AS vp, VAR_SAMP(amount) AS vs, STDDEV_POP(amount) AS sdp, STDDEV_SAMP(amount) AS sds, BIT_AND(flags) AS ba, BIT_OR(flags) AS bo, BIT_XOR(flags) AS bx FROM orders WHERE status = 'settled' GROUP BY region HAVING COUNT(*) >= 1"
        v02 = "SELECT category, COUNT(*) AS cnt, SUM(CASE WHEN is_paid = 1 THEN 1 ELSE 0 END) AS paid_cnt, SUM(CASE WHEN status = 'settled' THEN amount ELSE 0.0 END) AS settled_sum, AVG(amount) AS avg_amt FROM orders GROUP BY category"
        v10 = "SELECT region, SUM(amount) AS s_amt, AVG(amount) AS a_amt, MIN(qty) AS mn_q, MAX(qty) AS mx_q, VAR_POP(amount) AS vp, BIT_XOR(flags) AS bx FROM orders WHERE status = 'settled' GROUP BY region"
        v12 = "SELECT COUNT(*) AS cnt, COUNT(amount) AS ca, SUM(amount) AS s_amt, AVG(amount) AS a_amt, MIN(qty) AS mn_q, MAX(qty) AS mx_q, VAR_POP(amount) AS vp, STDDEV_SAMP(amount) AS sds FROM orders"
        v15 = "SELECT c.tier, o.region, COUNT(*) AS cnt, COUNT(o.amount) AS ca, SUM(o.amount * o.qty) AS rev, AVG(o.amount) AS avg_amt, MIN(o.qty) AS mnq, MAX(o.qty) AS mxq, VAR_POP(o.amount) AS vp, STDDEV_SAMP(o.amount) AS sds, BIT_XOR(o.flags) AS bx FROM orders o INNER JOIN customers c ON o.customer_id = c.id WHERE o.status = 'settled' GROUP BY c.tier, o.region"
        v36 = "WITH u AS (SELECT region AS k, amount AS v, flags AS f FROM orders WHERE status = 'settled' UNION ALL SELECT tier AS k, 10.0 AS v, 3 AS f FROM customers) SELECT k, COUNT(*) AS cnt, COUNT(v) AS cv, SUM(v) AS sv, AVG(v) AS av, MIN(v) AS mnv, MAX(v) AS mxv, VAR_POP(v) AS vp, STDDEV_SAMP(v) AS sds, BIT_XOR(f) AS bx FROM u GROUP BY k"
    else:
        v01 = "SELECT region, COUNT(*) AS cnt, COUNT(amount) AS ca, SUM(amount) AS s_amt, AVG(amount) AS a_amt, TOTAL(amount) AS tot_amt, MIN(qty) AS mn_q, MAX(qty) AS mx_q FROM orders WHERE status = 'settled' GROUP BY region HAVING COUNT(*) >= 1"
        v02 = "SELECT category, COUNT(*) AS cnt, COUNT(*) FILTER (WHERE is_paid = 1) AS paid_cnt, SUM(amount) FILTER (WHERE status = 'settled') AS settled_sum, AVG(amount) FILTER (WHERE qty >= 2) AS bulk_avg, TOTAL(amount) AS tot_a FROM orders GROUP BY category"
        v10 = "SELECT region, SUM(amount) AS s_amt, AVG(amount) AS a_amt, TOTAL(amount) AS tot_amt, MIN(qty) AS mn_q, MAX(qty) AS mx_q FROM orders WHERE status = 'settled' GROUP BY region"
        v12 = "SELECT COUNT(*) AS cnt, COUNT(amount) AS ca, SUM(amount) AS s_amt, AVG(amount) AS a_amt, TOTAL(amount) AS tot_amt, MIN(qty) AS mn_q, MAX(qty) AS mx_q FROM orders"
        v15 = "SELECT c.tier, o.region, COUNT(*) AS cnt, COUNT(o.amount) AS ca, SUM(o.amount * o.qty) AS rev, AVG(o.amount) AS avg_amt, TOTAL(o.amount) AS tot_a, MIN(o.qty) AS mnq, MAX(o.qty) AS mxq FROM orders o INNER JOIN customers c ON o.customer_id = c.id WHERE o.status = 'settled' GROUP BY c.tier, o.region"
        v36 = "WITH u AS (SELECT region AS k, amount AS v, flags AS f FROM orders WHERE status = 'settled' UNION ALL SELECT tier AS k, 10.0 AS v, 3 AS f FROM customers) SELECT k, COUNT(*) AS cnt, COUNT(v) AS cv, SUM(v) AS sv, AVG(v) AS av, TOTAL(v) AS tv, MIN(v) AS mnv, MAX(v) AS mxv FROM u GROUP BY k"

    view_specs: List[Tuple[str, str]] = [
        # --- Family 1: Tier 1 Single-Table Algebraic (14 views) ---
        ("v01_alg_full", v01),
        ("v02_alg_filter", v02),
        ("v03_alg_compound", "SELECT region, category, COUNT(*) AS cnt, COALESCE(SUM(amount * qty), 0.0) - COALESCE(SUM(amount), 0.0) AS net_rev, COALESCE(MAX(qty) - MIN(qty), 0) AS q_span FROM orders GROUP BY region, category"),
        ("v04_alg_expr_coal", "SELECT COALESCE(region, 'UNK') AS reg_norm, COUNT(*) AS cnt, SUM(amount) AS s_amt, AVG(amount) AS a_amt FROM orders GROUP BY COALESCE(region, 'UNK')"),
        ("v05_alg_expr_lower", "SELECT LOWER(category) AS l_cat, COUNT(*) AS cnt, SUM(qty) AS sq, MIN(qty) AS mnq, MAX(qty) AS mxq FROM orders GROUP BY LOWER(category)"),
        ("v06_alg_expr_case", "SELECT CASE WHEN qty >= 3 THEN 'bulk' ELSE 'small' END AS sz, COUNT(*) AS cnt, SUM(amount) AS s_amt FROM orders GROUP BY CASE WHEN qty >= 3 THEN 'bulk' ELSE 'small' END"),
        ("v07_alg_having_comp", "SELECT region, COUNT(*) AS cnt, SUM(qty) AS sq, SUM(amount) AS sa FROM orders GROUP BY region HAVING COUNT(*) >= 2 OR COALESCE(SUM(qty), 0) >= 4"),
        ("v08_alg_hidden_grp", "SELECT COUNT(*) AS cnt, SUM(amount) AS s_amt, MIN(qty) AS mnq, MAX(qty) AS mxq FROM orders WHERE status = 'settled' GROUP BY region"),
        ("v09_alg_hidden_expr_grp", "SELECT COUNT(*) AS cnt, SUM(qty) AS sq FROM orders GROUP BY COALESCE(region, 'NONE'), category"),
        ("v10_alg_no_cnt_star", v10),
        ("v11_alg_hidden_and_nocnt", "SELECT SUM(amount) AS s_amt, AVG(amount) AS a_amt, MIN(qty) AS mnq, MAX(qty) AS mxq FROM orders GROUP BY category"),
        ("v12_alg_global_full", v12),
        ("v13_alg_global_nocnt", "SELECT SUM(amount) AS s_amt, AVG(amount) AS a_amt, MIN(qty) AS mn_q, MAX(qty) AS mx_q FROM orders WHERE status = 'settled'"),
        ("v14_alg_comp_pk_tbl", "SELECT tag, COUNT(*) AS cnt, SUM(weight) AS sw, AVG(weight) AS aw, MIN(weight) AS mnw, MAX(weight) AS mxw FROM order_tags GROUP BY tag"),

        # --- Family 2: Tier 1 Multi-Table INNER & CROSS JOIN Algebraic (9 views) ---
        ("v15_join_2t_full", v15),
        ("v16_join_3t_chain", "SELECT w.country, c.tier, o.category, COUNT(*) AS cnt, SUM(o.qty) AS sq, SUM(o.amount) AS sa, MIN(o.qty) AS mnq, MAX(o.qty) AS mxq FROM orders o JOIN customers c ON o.customer_id = c.id JOIN warehouses w ON c.w_id = w.id GROUP BY w.country, c.tier, o.category"),
        ("v17_join_cross", "SELECT w.w_code, c.tier, COUNT(*) AS cnt, SUM(c.id) AS sid FROM warehouses w CROSS JOIN customers c GROUP BY w.w_code, c.tier"),
        ("v18_join_expr_having", "SELECT LOWER(c.tier) AS l_tier, COALESCE(o.region, 'NONE') AS r_norm, COUNT(*) AS cnt, COALESCE(SUM(o.amount * o.qty), 0.0) AS rev FROM orders o JOIN customers c ON o.customer_id = c.id GROUP BY LOWER(c.tier), COALESCE(o.region, 'NONE') HAVING COUNT(*) >= 1"),
        ("v19_join_hidden_grp", "SELECT c.tier, COUNT(*) AS cnt, SUM(o.amount) AS s_amt FROM orders o JOIN customers c ON o.customer_id = c.id GROUP BY c.tier, o.category"),
        ("v20_join_no_cnt", "SELECT c.tier, SUM(o.amount) AS s_amt, AVG(o.amount) AS a_amt, MIN(o.qty) AS mnq, MAX(o.qty) AS mxq FROM orders o JOIN customers c ON o.customer_id = c.id GROUP BY c.tier"),
        ("v21_join_global", "SELECT COUNT(*) AS cnt, SUM(o.amount) AS s_amt, AVG(o.amount) AS a_amt, MIN(o.qty) AS mnq, MAX(o.qty) AS mxq FROM orders o JOIN customers c ON o.customer_id = c.id WHERE o.status = 'settled'"),
        ("v22_join_global_nocnt", "SELECT SUM(o.qty) AS sq, AVG(o.amount) AS a_amt, MIN(o.qty) AS mnq, MAX(o.qty) AS mxq FROM orders o JOIN customers c ON o.customer_id = c.id"),
        ("v23_join_comp_pk", "SELECT ot.tag, o.status, COUNT(*) AS cnt, SUM(ot.weight * o.qty) AS w_qty FROM order_tags ot JOIN orders o ON ot.order_id = o.id GROUP BY ot.tag, o.status"),

        # --- Family 3: Tier 1 Z-Set Set Operations, DISTINCT & PK-Lineage Projections (12 views) ---
        ("v24_set_uall_2t", "SELECT id, region AS loc FROM orders WHERE qty > 1 UNION ALL SELECT id, tier AS loc FROM customers"),
        ("v25_set_uall_same_3b", "SELECT id, category AS label FROM orders WHERE status = 'settled' UNION ALL SELECT id, status AS label FROM orders WHERE qty >= 3 UNION ALL SELECT id, COALESCE(region, 'NA') AS label FROM orders WHERE is_paid = TRUE" if dialect == Dialect.POSTGRES else "SELECT id, category AS label FROM orders WHERE status = 'settled' UNION ALL SELECT id, status AS label FROM orders WHERE qty >= 3 UNION ALL SELECT id, COALESCE(region, 'NA') AS label FROM orders WHERE is_paid = 1"),
        ("v26_set_union_2t", "SELECT region AS code FROM orders WHERE region IS NOT NULL UNION SELECT tier AS code FROM customers"),
        ("v27_set_union_same", "SELECT region AS r FROM orders WHERE status = 'settled' AND region IS NOT NULL UNION SELECT category AS r FROM orders WHERE qty >= 2"),
        ("v28_set_inter_2t", "SELECT region AS code FROM orders WHERE region IS NOT NULL INTERSECT SELECT tier AS code FROM customers"),
        ("v29_set_inter_same", "SELECT category FROM orders WHERE status = 'settled' INTERSECT SELECT category FROM orders WHERE qty >= 2"),
        ("v30_set_except_2t", "SELECT region AS code FROM orders WHERE region IS NOT NULL EXCEPT SELECT tier AS code FROM customers"),
        ("v31_set_except_same", "SELECT category FROM orders WHERE status = 'settled' EXCEPT SELECT category FROM orders WHERE qty >= 4"),
        ("v32_dist_orders", "SELECT DISTINCT region, category, status FROM orders WHERE region IS NOT NULL"),
        ("v33_dist_comp_pk", "SELECT DISTINCT tag, weight FROM order_tags WHERE weight > 0"),
        ("v34_proj_orders", "SELECT id, customer_id, COALESCE(region, 'GLOBAL') AS eff_reg, amount * qty AS line_total FROM orders WHERE qty > 0"),
        ("v35_proj_comp_pk", "SELECT order_id, tag, weight * 10 AS scaled_w FROM order_tags WHERE weight >= 1"),

        # --- Family 4: Tier 1 UNION ALL Aggregations (6 views) ---
        ("v36_uagg_cte_full", v36),
        ("v37_uagg_subq", "SELECT k, COUNT(*) AS cnt, SUM(v) AS sv, AVG(v) AS av FROM (SELECT category AS k, qty AS v FROM orders UNION ALL SELECT tag AS k, weight AS v FROM order_tags) AS sub GROUP BY k"),
        ("v38_uagg_hidden_grp", "WITH u AS (SELECT region AS k, qty AS q FROM orders UNION ALL SELECT tier AS k, id AS q FROM customers) SELECT COUNT(*) AS cnt, SUM(q) AS sq FROM u GROUP BY k"),
        ("v39_uagg_no_cnt", "WITH u AS (SELECT region AS k, amount AS v FROM orders WHERE status = 'settled' UNION ALL SELECT tier AS k, 20.0 AS v FROM customers) SELECT k, SUM(v) AS sv, AVG(v) AS av, MIN(v) AS mnv, MAX(v) AS mxv FROM u GROUP BY k"),
        ("v40_uagg_global", "WITH u AS (SELECT qty AS q FROM orders UNION ALL SELECT weight AS q FROM order_tags) SELECT COUNT(*) AS cnt, SUM(q) AS sq, AVG(q) AS aq, MIN(q) AS mnq, MAX(q) AS mxq FROM u"),
        ("v41_uagg_same_tbl", "WITH u AS (SELECT category AS c, amount AS a FROM orders WHERE status = 'settled' UNION ALL SELECT category AS c, amount * 2.0 AS a FROM orders WHERE qty >= 3) SELECT c, COUNT(*) AS cnt, SUM(a) AS sa FROM u WHERE c IS NOT NULL GROUP BY c HAVING COUNT(*) >= 1"),

        # --- Family 5: Simple CTE Unwrapping & Tier 2 Holistic Group-Scoped (5 views) ---
        ("v42_cte_unwrap_alias", "WITH settled_o AS (SELECT customer_id AS cid, region AS reg, amount * qty AS gross FROM orders WHERE status = 'settled') SELECT reg AS region_key, COUNT(*) AS cnt, SUM(gross) AS total_gross, AVG(gross) AS avg_gross FROM settled_o WHERE cid >= 1 GROUP BY reg"),
        ("v43_t2_distinct_aggs", "SELECT region, COUNT(*) AS cnt, COUNT(DISTINCT customer_id) AS dc, SUM(DISTINCT qty) AS sdq, AVG(DISTINCT qty) AS adq, MIN(amount) AS mna, MAX(amount) AS mxa FROM orders GROUP BY region"),
        ("v44_t2_left_join_cust", "SELECT c.tier, COUNT(o.id) AS ord_cnt, COALESCE(SUM(o.qty), 0) AS tot_q, AVG(o.amount) AS avg_a FROM customers c LEFT JOIN orders o ON c.id = o.customer_id GROUP BY c.tier"),
        ("v45_t2_left_join_hidden", "SELECT COUNT(c.id) AS cust_cnt, COALESCE(SUM(o.qty), 0) AS tot_q FROM warehouses w LEFT JOIN customers c ON w.id = c.w_id LEFT JOIN orders o ON c.id = o.customer_id GROUP BY w.w_code"),
        ("v46_t2_where_exists", "SELECT tier, COUNT(*) AS cnt FROM customers c WHERE EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.id AND o.status = 'settled') GROUP BY tier"),

        # --- Family 6: Tier 3 Universal Atomic Sync (4 views) ---
        ("v47_t3_window_rank", "SELECT id, region, category, amount, RANK() OVER (PARTITION BY category ORDER BY amount DESC, id ASC) AS rnk, DENSE_RANK() OVER (ORDER BY qty DESC, id ASC) AS drnk FROM orders"),
        ("v48_t3_chained_cte", "WITH c_totals AS (SELECT customer_id, SUM(qty) AS tq FROM orders GROUP BY customer_id), ranked AS (SELECT customer_id, tq, ROW_NUMBER() OVER (ORDER BY tq DESC, customer_id ASC) AS rn FROM c_totals) SELECT c.name, r.tq, r.rn FROM ranked r JOIN customers c ON r.customer_id = c.id"),
        ("v49_t3_scalar_subq", "SELECT c.id AS cid, c.name, (SELECT COUNT(*) FROM orders o WHERE o.customer_id = c.id) AS ord_cnt FROM customers c"),
        ("v50_t3_top_n_limit", "SELECT id, category, qty, amount FROM orders ORDER BY qty DESC, id ASC LIMIT 4"),
    ]
    return schema, view_specs


def _get_complex_dml_and_tx_steps(dialect: Dialect) -> List[Tuple[str, str]]:
    """
    Returns a 34-step complex DML and transactional intermediate-state verification sequence
    for `dialect`. Used identically by both in-memory transpiled backends and live external
    database servers.
    """
    t_val = "TRUE" if dialect == Dialect.POSTGRES else "1"
    f_val = "FALSE" if dialect == Dialect.POSTGRES else "0"
    if dialect == Dialect.MYSQL:
        upsert_ord = (
            "INSERT INTO orders VALUES (1, 1, 'EU', 'sw', 35.0, 7, 9, 1, 'settled'), "
            "(9, 4, 'LATAM', 'hw', 60.0, 3, 5, 1, 'settled') "
            "ON DUPLICATE KEY UPDATE region = VALUES(region), category = VALUES(category), "
            "amount = VALUES(amount), qty = VALUES(qty), flags = VALUES(flags), is_paid = VALUES(is_paid), status = VALUES(status);"
        )
        upsert_tag = "INSERT IGNORE INTO order_tags VALUES (1, 'urgent', 999), (6, 'fresh_tag', 11);"
        replace_tag = "REPLACE INTO order_tags VALUES (1, 'p0_urgent', 25), (4, 'replaced_bulk', 19);"
        final_drain = "DELETE FROM orders;"
    elif dialect == Dialect.POSTGRES:
        upsert_ord = (
            "INSERT INTO orders VALUES (1, 1, 'EU', 'sw', 35.0, 7, 9, TRUE, 'settled'), "
            "(9, 4, 'LATAM', 'hw', 60.0, 3, 5, TRUE, 'settled') "
            "ON CONFLICT (id) DO UPDATE SET region = excluded.region, category = excluded.category, "
            "amount = excluded.amount, qty = excluded.qty, flags = excluded.flags, is_paid = excluded.is_paid, status = excluded.status;"
        )
        upsert_tag = "INSERT INTO order_tags VALUES (1, 'urgent', 999), (6, 'fresh_tag', 11) ON CONFLICT (order_id, tag) DO NOTHING;"
        replace_tag = (
            "INSERT INTO order_tags VALUES (1, 'p0_urgent', 25), (4, 'replaced_bulk', 19) "
            "ON CONFLICT (order_id, tag) DO UPDATE SET weight = excluded.weight;"
        )
        final_drain = "TRUNCATE TABLE orders;"
    else:
        upsert_ord = (
            "INSERT INTO orders VALUES (1, 1, 'EU', 'sw', 35.0, 7, 9, 1, 'settled'), "
            "(9, 4, 'LATAM', 'hw', 60.0, 3, 5, 1, 'settled') "
            "ON CONFLICT (id) DO UPDATE SET region = excluded.region, category = excluded.category, "
            "amount = excluded.amount, qty = excluded.qty, flags = excluded.flags, is_paid = excluded.is_paid, status = excluded.status;"
        )
        upsert_tag = "INSERT INTO order_tags VALUES (1, 'urgent', 999), (6, 'fresh_tag', 11) ON CONFLICT (order_id, tag) DO NOTHING;"
        replace_tag = "REPLACE INTO order_tags VALUES (1, 'p0_urgent', 25), (4, 'replaced_bulk', 19);"
        final_drain = "DELETE FROM orders;"

    return [
        # Phase 1: Complex Single-Statement DMLs (multi-row, INSERT..SELECT, Upsert, CASE swap, correlated subquery, PK mutation)
        ("ins_multi", f"INSERT INTO orders VALUES (6, 2, 'NA', 'hw', NULL, 2, 4, {t_val}, 'settled'), (7, 3, 'APAC', 'cloud', 40.0, 2, 2, {t_val}, 'settled'), (8, 1, 'NA', 'hw', 15.0, 6, 3, {f_val}, 'pending');"),
        ("ins_select", "INSERT INTO order_tags SELECT id, 'auto_tag', qty * 2 FROM orders WHERE status = 'settled' AND id >= 4;"),
        ("upsert_ord", upsert_ord),
        ("upsert_tag", upsert_tag),
        ("upd_case_swap", "UPDATE orders SET region = CASE WHEN region = 'NA' THEN 'EU' WHEN region = 'EU' THEN 'NA' ELSE region END, amount = CASE WHEN amount IS NULL THEN 12.5 ELSE amount * 1.5 END, qty = 20 - qty, status = CASE WHEN status = 'pending' THEN 'settled' ELSE status END WHERE id IN (1, 2, 3, 4, 6);"),
        ("upd_corr_subq", "UPDATE orders SET amount = COALESCE(amount, 0.0) + (SELECT COALESCE(SUM(ot.weight), 0) FROM order_tags ot WHERE ot.order_id = orders.id), qty = qty + 1 WHERE EXISTS (SELECT 1 FROM customers c WHERE c.id = orders.customer_id AND c.tier IN ('VIP', 'NA'));"),
        ("upd_comp_pk", "UPDATE order_tags SET tag = CASE WHEN tag = 'urgent' THEN 'p0_urgent' WHEN tag = 'fragile' THEN 'p1_fragile' ELSE tag END, weight = weight + 3 WHERE order_id IN (1, 2);"),
        ("replace_tag", replace_tag),
        ("upd_pk_shift", "UPDATE orders SET id = CASE WHEN id = 1 THEN 101 WHEN id = 2 THEN 102 ELSE id END WHERE id IN (1, 2);"),
        ("upd_pk_restore", "UPDATE orders SET id = CASE WHEN id = 101 THEN 1 WHEN id = 102 THEN 2 ELSE id END WHERE id IN (101, 102);"),
        ("upd_cust_multi", "UPDATE customers SET tier = CASE WHEN tier = 'NA' THEN 'VIP' WHEN tier = 'VIP' THEN 'EU' ELSE 'GOLD' END, w_id = CASE WHEN w_id = 1 THEN 2 ELSE 1 END WHERE id IN (1, 2, 3);"),
        ("upd_wh_multi", "UPDATE warehouses SET country = CASE WHEN country = 'US' THEN 'CA' WHEN country IS NULL THEN 'US' ELSE country END WHERE id IN (1, 2, 3);"),

        # Phase 2: Multi-Statement Transaction with Intermediate Verification, Nested Savepoints & Rollbacks
        ("tx1_begin", "START TRANSACTION;" if dialect == Dialect.MYSQL else "BEGIN;"),
        ("tx1_ins_in_tx", f"INSERT INTO orders VALUES (10, 2, 'NA', 'ai', 120.0, 9, 15, {t_val}, 'settled'), (11, 3, 'EU', 'ai', 80.0, 4, 6, {f_val}, 'settled');"),
        ("tx1_sp_alpha", "SAVEPOINT sp_alpha;"),
        ("tx1_sp_alpha_upd1", "UPDATE orders SET region = 'APAC', amount = 250.0, qty = 15 WHERE id IN (4, 10);"),
        ("tx1_sp_alpha_upd2", "UPDATE customers SET tier = 'PLATINUM' WHERE id = 2;"),
        ("tx1_sp_beta", "SAVEPOINT sp_beta;"),
        ("tx1_sp_beta_del1", "DELETE FROM order_tags WHERE order_id IN (1, 4);"),
        ("tx1_sp_beta_del2", "DELETE FROM orders WHERE id IN (1, 3, 7);"),
        ("tx1_rb_sp_beta", "ROLLBACK TO SAVEPOINT sp_beta;"),
        ("tx1_rb_sp_alpha", "ROLLBACK TO SAVEPOINT sp_alpha;"),
        ("tx1_post_rb_upd", "UPDATE order_tags SET weight = weight + 5 WHERE order_id = 4;"),
        ("tx1_release_sp", "RELEASE SAVEPOINT sp_alpha;"),
        ("tx1_full_rb", "ROLLBACK;"),

        # Phase 3: Multi-Statement Transaction with Intermediate Verification Before & After COMMIT
        ("tx2_begin", "START TRANSACTION;" if dialect == Dialect.MYSQL else "BEGIN;"),
        ("tx2_ins_wh", "INSERT INTO warehouses VALUES (4, 'WH_APAC', 'JP');"),
        ("tx2_ins_cust", "INSERT INTO customers VALUES (5, 4, 'Elena', 'VIP');"),
        ("tx2_ins_ord", f"INSERT INTO orders VALUES (12, 5, 'APAC', 'hw', 300.0, 10, 7, {t_val}, 'settled');"),
        ("tx2_ins_tag", "INSERT INTO order_tags VALUES (12, 'vip_order', 20);"),
        ("tx2_del_corr", "DELETE FROM orders WHERE id IN (2, 5) OR customer_id IN (SELECT id FROM customers WHERE name = 'Cara');"),
        ("tx2_del_cust", "DELETE FROM customers WHERE id = 3;"),
        ("tx2_commit", "COMMIT;"),
        ("final_drain", final_drain),
    ]


def _run_live_manager_lifecycle_check(conn, cur, dialect: Dialect) -> int:
    """
    Exercises MaterializedViewManager lifecycle methods (`fetch_schema`, `register_view`,
    `sync_views` create/unchanged/updated/dropped, `apply_schema_ddl` including `ALTER TABLE`,
    `backfill_incrementally` across `pk_range_fold`, `group_key_batch`, and `offset_batch`
    with `on_progress`, read-only MV enforcement, `RIGHT JOIN` / `FULL OUTER JOIN` live
    execution, `bulk_changes`, and `drop_view`) against a live database connection.
    """
    checks = 0
    drop_suffix = " CASCADE" if dialect == Dialect.POSTGRES else ""
    for v_n in ("v_mgr_alg", "v_mgr_dist", "v_mgr_win", "v_mgr_off", "v_mgr_right", "v_mgr_full"):
        cur.execute(f"DROP VIEW IF EXISTS __matview_{v_n}{drop_suffix};")
        cur.execute(f"DROP TABLE IF EXISTS __matview_store_{v_n}{drop_suffix};")
    cur.execute(f"DROP TABLE IF EXISTS __matview_dist_v_mgr_dist__dc{drop_suffix};")
    cur.execute(f"DROP TABLE IF EXISTS __matview_aux_v_mgr_dist_dc_1{drop_suffix};")
    cur.execute(f"DROP TABLE IF EXISTS __matview_catalog{drop_suffix};")
    cur.execute(f"DROP TABLE IF EXISTS mgr_items{drop_suffix};")
    cur.execute(f"DROP TABLE IF EXISTS mgr_comp_items{drop_suffix};")
    cur.execute(f"DROP TABLE IF EXISTS mgr_join_a{drop_suffix};")
    cur.execute(f"DROP TABLE IF EXISTS mgr_join_b{drop_suffix};")

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", EngineLimitationWarning)
        mgr = MaterializedViewManager(conn, dialect=dialect, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
        # An explicit collation keeps the text group key incremental on MySQL: its PAD SPACE
        # UCA server defaults (utf8mb4_unicode_ci) are refused as plan-dependent
        # (COLLATION_KEY_FALLBACK, see test_group_key_collation.py), which would leave the
        # backfill strategies below untested.
        grp_collation = "COLLATE utf8mb4_bin" if dialect == Dialect.MYSQL else ""
        mgr.apply_schema_ddl(
            f"""
            CREATE TABLE mgr_items (
                id INT PRIMARY KEY,
                grp VARCHAR(32) {grp_collation} NOT NULL,
                tag VARCHAR(32) {grp_collation},
                val INT NOT NULL
            );
            CREATE TABLE mgr_comp_items (
                a INT NOT NULL,
                b INT NOT NULL,
                label VARCHAR(32) NOT NULL,
                PRIMARY KEY (a, b)
            );
            """
        )
        cur.execute(
            "INSERT INTO mgr_items VALUES "
            "(1, 'A', 'x', 10), (2, 'A', 'y', 20), (3, 'B', 'x', 30), (4, 'B', 'x', 40), (5, 'C', NULL, 50);"
        )
        cur.execute(
            "INSERT INTO mgr_comp_items VALUES (1, 1, 'x'), (1, 2, 'y'), (2, 1, 'z');"
        )
        if hasattr(conn, "commit"):
            conn.commit()

        q_alg = "SELECT grp, COUNT(*) AS cnt, SUM(val) AS sv, MIN(val) AS mnv, MAX(val) AS mxv FROM mgr_items GROUP BY grp"
        q_dist = "SELECT grp, COUNT(DISTINCT tag) AS dc, SUM(val) AS sv FROM mgr_items GROUP BY grp"
        q_win = "SELECT id, grp, val, ROW_NUMBER() OVER (PARTITION BY grp ORDER BY val DESC, id ASC) AS rn FROM mgr_items"
        q_off = "SELECT a, b, label FROM mgr_comp_items"

        # 1. pk_range_fold strategy
        progress_events: List[Tuple[int, int]] = []
        p_alg = mgr.register_view(
            f"CREATE VIEW v_mgr_alg AS {q_alg};",
            incremental_backfill=True,
            batch_size=2,
            on_progress=lambda b, d: progress_events.append((b, d)),
        )
        assert p_alg.incremental_backfill_spec.mode == "pk_range_fold"
        assert len(progress_events) >= 1
        _verify_external_db_mv(cur, p_alg.view_name, q_alg, f"{dialect.value}:mgr:alg_init")
        checks += 1

        # Read-only MV enforcement across INSERT / UPDATE / DELETE
        for bad_dml in (
            f"INSERT INTO {p_alg.view_name} VALUES ('Z', 1, 10, 10, 10);",
            f"UPDATE {p_alg.view_name} SET sv = 999 WHERE grp = 'A';",
            f"DELETE FROM {p_alg.view_name} WHERE grp = 'A';",
        ):
            ro_blocked = False
            try:
                cur.execute(bad_dml)
            except Exception:
                ro_blocked = True
            assert ro_blocked, f"Expected read-only MV {p_alg.view_name} on {dialect.value} to reject: {bad_dml}"
            checks += 1

        # 2. group_key_batch strategy
        p_dist = mgr.register_view(
            f"CREATE VIEW v_mgr_dist AS {q_dist};",
            incremental_backfill=True,
            batch_size=2,
            on_progress=lambda b, d: progress_events.append((b, d)),
        )
        assert p_dist.incremental_backfill_spec.mode == "group_key_batch"
        _verify_external_db_mv(cur, p_dist.view_name, q_dist, f"{dialect.value}:mgr:dist_init")
        checks += 1

        # 3. Tier 3 refresh + progress callback
        p_win = mgr.register_view(
            f"CREATE VIEW v_mgr_win AS {q_win};",
            incremental_backfill=True,
            batch_size=2,
            on_progress=lambda b, d: progress_events.append((b, d)),
        )
        _verify_external_db_mv(cur, p_win.view_name, q_win, f"{dialect.value}:mgr:win_init")
        checks += 1

        # 4. offset_batch strategy (composite PK base table)
        p_off = mgr.register_view(
            f"CREATE VIEW v_mgr_off AS {q_off};",
            incremental_backfill=True,
            batch_size=1,
            on_progress=lambda b, d: progress_events.append((b, d)),
        )
        assert p_off.incremental_backfill_spec.mode == "offset_batch"
        _verify_external_db_mv(cur, p_off.view_name, q_off, f"{dialect.value}:mgr:off_init")
        checks += 1

        # 5. sync_views: unchanged, updated, dropped
        q_alg_v2 = "SELECT grp, COUNT(*) AS cnt, SUM(val) AS sv FROM mgr_items WHERE val >= 15 GROUP BY grp"
        if dialect == Dialect.MYSQL:
            # MySQL/MariaDB cannot replace a published view atomically (DDL
            # commits implicitly): sync_views refuses before changing anything,
            # and the caller replaces it explicitly with drop_view + register.
            try:
                mgr.sync_views([f"CREATE VIEW v_mgr_alg AS {q_alg_v2};", f"CREATE VIEW v_mgr_dist AS {q_dist};"])
            except UnsafeReplacementError:
                pass
            else:
                raise AssertionError(f"{dialect.value}: non-atomic replacement was not refused")
            _verify_external_db_mv(cur, "v_mgr_alg", q_alg, f"{dialect.value}:mgr:alg_refused_unchanged")
            mgr.drop_view("v_mgr_alg")
        st = mgr.sync_views(
            [
                f"CREATE VIEW v_mgr_alg AS {q_alg_v2};",
                f"CREATE VIEW v_mgr_dist AS {q_dist};",
            ],
            prune_removed=True,
        )
        assert st["v_mgr_alg"] == ("created" if dialect == Dialect.MYSQL else "updated")
        assert st["v_mgr_dist"] == "unchanged"
        assert st["v_mgr_win"] == "dropped"
        assert st["v_mgr_off"] == "dropped"
        _verify_external_db_mv(cur, "v_mgr_alg", q_alg_v2, f"{dialect.value}:mgr:alg_updated")
        checks += 1

        # 6. bulk_changes context manager
        with mgr.bulk_changes():
            cur.execute("INSERT INTO mgr_items VALUES (6, 'A', 'z', 100), (7, 'D', 'w', 25);")
            cur.execute("UPDATE mgr_items SET val = 35 WHERE id = 2;")
            cur.execute("DELETE FROM mgr_items WHERE id = 3;")
        _verify_external_db_mv(cur, "v_mgr_alg", q_alg_v2, f"{dialect.value}:mgr:bulk_alg")
        _verify_external_db_mv(cur, "v_mgr_dist", q_dist, f"{dialect.value}:mgr:bulk_dist")
        checks += 2

        # 7. ALTER TABLE schema migration via apply_schema_ddl + trigger rebuild
        alter_sql = "ALTER TABLE mgr_items ADD COLUMN note VARCHAR(32) DEFAULT 'ok';"
        if dialect == Dialect.MYSQL:
            # The affected views could not be replaced atomically on
            # MySQL/MariaDB, so apply_schema_ddl refuses before running the DDL.
            try:
                mgr.apply_schema_ddl(alter_sql)
            except UnsafeReplacementError:
                pass
            else:
                raise AssertionError(f"{dialect.value}: non-atomic auto-sync replacement was not refused")
            # Refused before any DDL ran: the column does not exist.
            try:
                cur.execute("SELECT note FROM mgr_items")
                cur.fetchall()
            except Exception:
                pass
            else:
                raise AssertionError(f"{dialect.value}: schema DDL was applied before the refusal")
            if hasattr(conn, "rollback"):
                conn.rollback()
            # Supported recipe: drop the affected views, apply the DDL, register again.
            entries = list(mgr.get_catalog().values())
            for entry in entries:
                mgr.drop_view(entry["view_name"])
            mgr.apply_schema_ddl(alter_sql)
            for entry in entries:
                mgr.register_view(entry["view_sql"])
        else:
            mgr.apply_schema_ddl(alter_sql)
        cur.execute("INSERT INTO mgr_items (id, grp, tag, val, note) VALUES (8, 'D', 'q', 45, 'migrated');")
        if hasattr(conn, "commit"):
            conn.commit()
        _verify_external_db_mv(cur, "v_mgr_alg", q_alg_v2, f"{dialect.value}:mgr:alter_alg")
        _verify_external_db_mv(cur, "v_mgr_dist", q_dist, f"{dialect.value}:mgr:alter_dist")
        checks += 2

        # 8. RIGHT JOIN and FULL OUTER JOIN live execution & DML verification
        mgr.apply_schema_ddl(
            """
            CREATE TABLE mgr_join_a (id INT PRIMARY KEY, k INT, aval VARCHAR(32));
            CREATE TABLE mgr_join_b (id INT PRIMARY KEY, k INT, bval VARCHAR(32));
            """
        )
        cur.execute("INSERT INTO mgr_join_a VALUES (1, 10, 'a1'), (2, 20, 'a2');")
        cur.execute("INSERT INTO mgr_join_b VALUES (100, 20, 'b2'), (200, 30, 'b3');")
        if hasattr(conn, "commit"):
            conn.commit()

        p_right = mgr.register_view(
            "CREATE VIEW v_mgr_right AS SELECT a.id AS aid, a.aval, b.id AS bid, b.bval FROM mgr_join_a a RIGHT JOIN mgr_join_b b ON a.k = b.k;"
        )
        cur.execute(f"SELECT aid, aval, bid, bval FROM {p_right.view_name} ORDER BY bid;")
        assert list(cur.fetchall()) == [(2, "a2", 100, "b2"), (None, None, 200, "b3")]
        checks += 1

        p_full = mgr.register_view(
            "CREATE VIEW v_mgr_full AS SELECT a.k AS ak, a.aval, b.k AS bk, b.bval FROM mgr_join_a a FULL OUTER JOIN mgr_join_b b ON a.k = b.k;"
        )
        cur.execute("INSERT INTO mgr_join_a VALUES (3, 30, 'a3');")
        cur.execute("DELETE FROM mgr_join_b WHERE id = 100;")
        if hasattr(conn, "commit"):
            conn.commit()
        cur.execute(f"SELECT ak, aval, bk, bval FROM {p_full.view_name};")
        full_rows = sorted([tuple(r) for r in cur.fetchall()], key=lambda x: str(x))
        assert full_rows == sorted([(10, "a1", None, None), (20, "a2", None, None), (30, "a3", 30, "b3")], key=lambda x: str(x))
        checks += 1

        # Clean up manager views
        assert mgr.drop_view("v_mgr_alg") is True
        assert mgr.drop_view("v_mgr_dist") is True
        assert mgr.drop_view("v_mgr_right") is True
        assert mgr.drop_view("v_mgr_full") is True
        assert mgr.drop_view("v_mgr_nonexistent") is False

    cur.execute(f"DROP TABLE IF EXISTS __matview_catalog{drop_suffix};")
    cur.execute(f"DROP TABLE IF EXISTS mgr_items{drop_suffix};")
    cur.execute(f"DROP TABLE IF EXISTS mgr_comp_items{drop_suffix};")
    cur.execute(f"DROP TABLE IF EXISTS mgr_join_a{drop_suffix};")
    cur.execute(f"DROP TABLE IF EXISTS mgr_join_b{drop_suffix};")
    return checks


def _open_live_postgres_connection(dsn: str):
    try:
        import psycopg2 as pg_driver  # type: ignore
    except ImportError:
        try:
            import psycopg as pg_driver  # type: ignore
        except ImportError:
            if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
                raise RuntimeError("psycopg2 or psycopg must be installed in CI when POSTGRES_DSN is set")
            return None

    from urllib.parse import urlparse, urlunparse
    try:
        conn = pg_driver.connect(dsn)
    except Exception:
        parsed_pg = urlparse(dsn)
        target_db = (parsed_pg.path or "/matview_test").lstrip("/") or "matview_test"
        admin_dsn = urlunparse(parsed_pg._replace(path="/postgres"))
        admin_conn = pg_driver.connect(admin_dsn)
        admin_conn.autocommit = True
        admin_cur = admin_conn.cursor()
        admin_cur.execute(f"SELECT 1 FROM pg_database WHERE datname = '{target_db}'")
        if not admin_cur.fetchone():
            admin_cur.execute(f"CREATE DATABASE {target_db}")
        admin_conn.close()
        conn = pg_driver.connect(dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("SET synchronous_commit = OFF;")
    return conn


def _open_live_mysql_connection(dsn: str):
    try:
        import pymysql  # type: ignore
    except ImportError:
        if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
            raise RuntimeError("pymysql must be installed in CI when MYSQL_DSN is set")
        return None, ""

    from urllib.parse import urlparse
    parsed = urlparse(dsn if "://" in dsn else f"mysql://{dsn}")
    target_db = (parsed.path or "/matview_test").lstrip("/") or "matview_test"
    conn = pymysql.connect(
        host=parsed.hostname or "127.0.0.1",
        port=parsed.port or 3306,
        user=parsed.username or "root",
        password=parsed.password or "",
        autocommit=True,
    )
    with conn.cursor() as cur:
        cur.execute(f"CREATE DATABASE IF NOT EXISTS `{target_db}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;")
        cur.execute(f"USE `{target_db}`;")
        cur.execute("SET NAMES utf8mb4 COLLATE utf8mb4_unicode_ci;")
        cur.execute("SET SESSION collation_connection = @@collation_database;")
        cur.execute("SET SESSION sql_mode = CONCAT_WS(',', REPLACE(@@SESSION.sql_mode, 'ONLY_FULL_GROUP_BY', ''), 'PIPES_AS_CONCAT');")
    return conn, target_db


class _CompatCursorAdapter:
    def __init__(self, exec_fn, query_fn):
        self._exec = exec_fn
        self._query = query_fn
        self._last_rows = []
        self.rowcount = -1

    def execute(self, sql: str, params: Any = None) -> "_CompatCursorAdapter":
        s = sql.strip()
        if not s:
            self._last_rows = []
            return self
        s_up = s.upper()
        s_up_clean = s_up.rstrip(";").strip()
        if s_up_clean.startswith("DROP SCHEMA PUBLIC") or s_up_clean == "CREATE SCHEMA PUBLIC":
            if s_up_clean.startswith("DROP SCHEMA PUBLIC"):
                objs = self._query(
                    "SELECT type, name FROM sqlite_master WHERE type IN ('view', 'table') AND name NOT LIKE 'sqlite_%'",
                    None,
                )
                for o_type, o_name in (objs or []):
                    self._exec(f"DROP {str(o_type).upper()} IF EXISTS {o_name};", None)
            self._last_rows = []
            return self
        is_query = (
            s_up.startswith("SELECT")
            or s_up.startswith("PRAGMA")
            or (
                s_up.startswith("WITH")
                and not re.search(r"\)\s*(?:INSERT|UPDATE|DELETE|REPLACE)\b", s_up)
            )
        )
        if is_query:
            res = self._query(sql, params)
            self._last_rows = list(res) if res is not None else []
        else:
            self._exec(sql, params)
            self._last_rows = []
        return self

    def fetchall(self):
        return self._last_rows

    def fetchone(self):
        return self._last_rows[0] if self._last_rows else None


class _CompatConnectionAdapter:
    def __init__(self, cursor_factory, close_fn, commit_fn=None, rollback_fn=None, in_tx_fn=None):
        self._cursor_factory = cursor_factory
        self._close_fn = close_fn
        self._commit_fn = commit_fn
        self._rollback_fn = rollback_fn
        self._in_tx_fn = in_tx_fn

    @property
    def in_transaction(self) -> bool:
        if self._in_tx_fn:
            try:
                return bool(self._in_tx_fn())
            except Exception:
                return False
        return False

    def cursor(self) -> _CompatCursorAdapter:
        return self._cursor_factory()

    def execute(self, sql: str, params: Any = None) -> _CompatCursorAdapter:
        c = self.cursor()
        c.execute(sql, params)
        return c

    def commit(self) -> None:
        if self._commit_fn:
            try:
                self._commit_fn()
            except Exception:
                pass

    def rollback(self) -> None:
        if self._rollback_fn:
            try:
                self._rollback_fn()
            except Exception:
                pass

    def close(self) -> None:
        if self._close_fn:
            self._close_fn()


def _open_sqlite_compat_connection(engine_spec: str, db_path: str) -> _CompatConnectionAdapter:
    eng = engine_spec.strip().lower()
    if eng in ("apsw", "sqlite3mc"):
        import apsw  # type: ignore
        raw_conn = apsw.Connection(db_path)
        _register_sqlite_compat_udfs(raw_conn)
        init_cur = raw_conn.cursor()
        if eng == "sqlite3mc":
            try:
                init_cur.execute("PRAGMA cipher = 'chacha20';")
                init_cur.execute("PRAGMA key = 'matview-sqlite3mc-secret';")
            except Exception:
                pass
        init_cur.execute("PRAGMA synchronous = OFF;")
        init_cur.execute("PRAGMA journal_mode = MEMORY;")
        init_cur.execute("PRAGMA temp_store = MEMORY;")
        init_cur.execute("PRAGMA recursive_triggers = ON;")

        def _make_apsw_cursor() -> _CompatCursorAdapter:
            raw_cur = raw_conn.cursor()
            def _exec(s: str, p: Any = None) -> None:
                if p is not None:
                    raw_cur.execute(s, tuple(p))
                else:
                    raw_cur.execute(s)
            def _query(q: str, p: Any = None):
                if p is not None:
                    return [tuple(r) for r in raw_cur.execute(q, tuple(p))]
                return [tuple(r) for r in raw_cur.execute(q)]
            return _CompatCursorAdapter(_exec, _query)

        return _CompatConnectionAdapter(
            _make_apsw_cursor,
            raw_conn.close,
            commit_fn=lambda: raw_conn.cursor().execute("COMMIT;") if getattr(raw_conn, "in_transaction", False) else None,
            rollback_fn=lambda: raw_conn.cursor().execute("ROLLBACK;") if getattr(raw_conn, "in_transaction", False) else None,
            in_tx_fn=lambda: getattr(raw_conn, "in_transaction", False),
        )

    elif eng == "sqlcipher":
        try:
            from sqlcipher3 import dbapi2 as sqlcipher_mod  # type: ignore
        except ImportError:
            import sqlcipher3 as sqlcipher_mod  # type: ignore
        raw_conn = sqlcipher_mod.connect(db_path, isolation_level=None)
        raw_conn.execute("PRAGMA key = 'matview-sqlcipher-secret';")
        raw_conn.execute("PRAGMA synchronous = OFF;")
        raw_conn.execute("PRAGMA journal_mode = MEMORY;")
        raw_conn.execute("PRAGMA temp_store = MEMORY;")
        raw_conn.execute("PRAGMA recursive_triggers = ON;")
        _register_sqlite_compat_udfs(raw_conn)

        def _make_cipher_cursor() -> _CompatCursorAdapter:
            def _exec(s: str, p: Any = None) -> None:
                if not s.strip():
                    return
                if p is not None:
                    raw_conn.execute(s.strip(), tuple(p))
                else:
                    raw_conn.execute(s.strip())
            def _query(q: str, p: Any = None):
                if p is not None:
                    c = raw_conn.execute(q, tuple(p))
                else:
                    c = raw_conn.execute(q)
                return [tuple(r) for r in (c.fetchall() or [])]
            return _CompatCursorAdapter(_exec, _query)

        return _CompatConnectionAdapter(
            _make_cipher_cursor,
            raw_conn.close,
            commit_fn=lambda: raw_conn.execute("COMMIT;") if getattr(raw_conn, "in_transaction", False) else (raw_conn.commit() if hasattr(raw_conn, "commit") else None),
            rollback_fn=lambda: raw_conn.execute("ROLLBACK;") if getattr(raw_conn, "in_transaction", False) else (raw_conn.rollback() if hasattr(raw_conn, "rollback") else None),
            in_tx_fn=lambda: getattr(raw_conn, "in_transaction", False),
        )

    elif eng == "sqlean":
        import sqlean  # type: ignore
        sqlean.extensions.enable_all()
        raw_conn = sqlean.connect(db_path, isolation_level=None)
        raw_conn.execute("PRAGMA synchronous = OFF;")
        raw_conn.execute("PRAGMA journal_mode = MEMORY;")
        raw_conn.execute("PRAGMA temp_store = MEMORY;")
        raw_conn.execute("PRAGMA recursive_triggers = ON;")

        def _make_sqlean_cursor() -> _CompatCursorAdapter:
            def _exec(s: str, p: Any = None) -> None:
                if not s.strip():
                    return
                if p is not None:
                    raw_conn.execute(s.strip(), tuple(p))
                else:
                    raw_conn.execute(s.strip())
            def _query(q: str, p: Any = None):
                if p is not None:
                    c = raw_conn.execute(q, tuple(p))
                else:
                    c = raw_conn.execute(q)
                return [tuple(r) for r in (c.fetchall() or [])]
            return _CompatCursorAdapter(_exec, _query)

        adapter = _CompatConnectionAdapter(
            _make_sqlean_cursor,
            raw_conn.close,
            commit_fn=lambda: raw_conn.execute("COMMIT;") if getattr(raw_conn, "in_transaction", False) else (raw_conn.commit() if hasattr(raw_conn, "commit") else None),
            rollback_fn=lambda: raw_conn.execute("ROLLBACK;") if getattr(raw_conn, "in_transaction", False) else (raw_conn.rollback() if hasattr(raw_conn, "rollback") else None),
            in_tx_fn=lambda: getattr(raw_conn, "in_transaction", False),
        )
        # Native detection on the real sqlean connection (module + PRAGMA
        # function_list); the adapter itself is not a sqlean object. Its
        # `engine_version` attribute is what detect_engine_version reads.
        detected = detect_engine_version(raw_conn)
        assert detected.sqlite_nonstandard_statistics, "sqlean stats extension not detected"
        setattr(adapter, "engine_version", detected)
        return adapter

    elif eng == "libsql":
        try:
            import libsql_experimental as libsql_mod  # type: ignore
        except ImportError:
            import libsql as libsql_mod  # type: ignore
        try:
            raw_conn = libsql_mod.connect(db_path, isolation_level=None)
        except TypeError:
            raw_conn = libsql_mod.connect(db_path)
        for pragma_sql in (
            "PRAGMA synchronous = OFF;",
            "PRAGMA journal_mode = MEMORY;",
            "PRAGMA temp_store = MEMORY;",
            "PRAGMA recursive_triggers = ON;",
        ):
            try:
                raw_conn.execute(pragma_sql)
            except Exception:
                pass
        tx_state = {"in_tx": False, "sp_depth": 0}

        def _libsql_exec(s: str, p: Any = None) -> None:
            if not s.strip():
                return
            s_up = s.strip().upper().rstrip(";").strip()
            if s_up == "BEGIN" or s_up.startswith("BEGIN "):
                if hasattr(raw_conn, "commit"):
                    try:
                        raw_conn.commit()
                    except Exception:
                        pass
                tx_state["in_tx"] = True
                tx_state["sp_depth"] = 0
                try:
                    raw_conn.execute(s.strip())
                except Exception as e:
                    if "within a transaction" not in str(e).lower():
                        raise
                return
            if s_up.startswith("SAVEPOINT "):
                tx_state["sp_depth"] += 1
                raw_conn.execute(s.strip())
                return
            if s_up.startswith("RELEASE "):
                tx_state["sp_depth"] = max(0, tx_state["sp_depth"] - 1)
                raw_conn.execute(s.strip())
                if not tx_state["in_tx"] and tx_state["sp_depth"] == 0 and hasattr(raw_conn, "commit"):
                    try:
                        raw_conn.commit()
                    except Exception:
                        pass
                return
            if s_up.startswith("ROLLBACK TO ") or s_up.startswith("ROLLBACK TRANSACTION TO "):
                raw_conn.execute(s.strip())
                return
            if s_up == "COMMIT":
                tx_state["in_tx"] = False
                tx_state["sp_depth"] = 0
                try:
                    raw_conn.execute(s.strip())
                except Exception:
                    if hasattr(raw_conn, "commit"):
                        raw_conn.commit()
                return
            if s_up == "ROLLBACK" or s_up.startswith("ROLLBACK "):
                tx_state["in_tx"] = False
                tx_state["sp_depth"] = 0
                try:
                    raw_conn.execute(s.strip())
                except Exception:
                    if hasattr(raw_conn, "rollback"):
                        raw_conn.rollback()
                return
            try:
                if p is not None:
                    raw_conn.execute(s.strip(), tuple(p))
                else:
                    raw_conn.execute(s.strip())
            except Exception:
                if not tx_state["in_tx"] and tx_state["sp_depth"] == 0 and hasattr(raw_conn, "rollback"):
                    try:
                        raw_conn.rollback()
                    except Exception:
                        pass
                raise
            if not tx_state["in_tx"] and tx_state["sp_depth"] == 0 and hasattr(raw_conn, "commit"):
                try:
                    raw_conn.commit()
                except Exception:
                    pass

        def _libsql_query(q: str, p: Any = None):
            if p is not None:
                c = raw_conn.execute(q, tuple(p))
            else:
                c = raw_conn.execute(q)
            return [tuple(r) for r in (c.fetchall() or [])]

        return _CompatConnectionAdapter(
            lambda: _CompatCursorAdapter(_libsql_exec, _libsql_query),
            lambda: raw_conn.close() if hasattr(raw_conn, "close") else None,
            commit_fn=lambda: _libsql_exec("COMMIT;") if tx_state["in_tx"] else (raw_conn.commit() if hasattr(raw_conn, "commit") else None),
            rollback_fn=lambda: _libsql_exec("ROLLBACK;") if tx_state["in_tx"] else (raw_conn.rollback() if hasattr(raw_conn, "rollback") else None),
            in_tx_fn=lambda: tx_state["in_tx"],
        )

    elif eng == "sqlite3":
        raw_conn = sqlite3.connect(db_path, isolation_level=None)
        raw_conn.execute("PRAGMA synchronous = OFF;")
        raw_conn.execute("PRAGMA journal_mode = MEMORY;")
        raw_conn.execute("PRAGMA temp_store = MEMORY;")
        raw_conn.execute("PRAGMA recursive_triggers = ON;")
        _register_sqlite_compat_udfs(raw_conn)

        def _make_sq3_cursor() -> _CompatCursorAdapter:
            def _exec(s: str, p: Any = None) -> None:
                st = s.strip()
                if not st:
                    return
                st_up = st.upper().rstrip(";").strip()
                if st_up.startswith("DROP SCHEMA PUBLIC") or st_up == "CREATE SCHEMA PUBLIC":
                    if st_up.startswith("DROP SCHEMA PUBLIC"):
                        objs = raw_conn.execute(
                            "SELECT type, name FROM sqlite_master WHERE type IN ('view', 'table') AND name NOT LIKE 'sqlite_%'"
                        ).fetchall()
                        for o_type, o_name in objs:
                            raw_conn.execute(f"DROP {o_type.upper()} IF EXISTS {o_name};")
                    return
                if p is not None:
                    raw_conn.execute(st, tuple(p))
                else:
                    raw_conn.execute(st)
            def _query(q: str, p: Any = None):
                c = raw_conn.execute(q, tuple(p)) if p is not None else raw_conn.execute(q)
                return [tuple(r) for r in (c.fetchall() or [])]
            return _CompatCursorAdapter(_exec, _query)

        return _CompatConnectionAdapter(
            _make_sq3_cursor,
            raw_conn.close,
            commit_fn=lambda: raw_conn.execute("COMMIT;") if raw_conn.in_transaction else raw_conn.commit(),
            rollback_fn=lambda: raw_conn.execute("ROLLBACK;") if raw_conn.in_transaction else raw_conn.rollback(),
            in_tx_fn=lambda: raw_conn.in_transaction,
        )

    else:
        raise ValueError(f"Unknown SQLITE_COMPAT_ENGINE: {engine_spec}")


class TranspiledCursorAdapter:
    def __init__(self, conn_adapter: "TranspiledConnectionAdapter") -> None:
        self._ca = conn_adapter
        self._last_rows: List[Tuple[Any, ...]] = []
        self.rowcount: int = -1

    def execute(self, sql: str, params: Any = None) -> "TranspiledCursorAdapter":
        rows, rc = self._ca._execute_sql(sql, params)
        self._last_rows = rows
        self.rowcount = rc
        return self

    def fetchall(self) -> List[Tuple[Any, ...]]:
        return self._last_rows

    def fetchone(self) -> Optional[Tuple[Any, ...]]:
        return self._last_rows[0] if self._last_rows else None


def _inline_pg_execute_literals(body: str) -> str:
    """Replace each PL/pgSQL ``EXECUTE $tag$<sql>$tag$;`` of a function body by
    ``<sql>;``: the emulator runs the statement directly (the dynamic EXECUTE
    only changes when PostgreSQL plans it)."""
    out: List[str] = []
    pos = 0
    upper = body.upper()
    while True:
        start = upper.find("EXECUTE $", pos)
        if start < 0:
            out.append(body[pos:])
            return "".join(out)
        tag_end = body.find("$", start + len("EXECUTE $"))
        tag = body[start + len("EXECUTE "):tag_end + 1]
        close = body.find(tag, tag_end + 1)
        if tag_end < 0 or close < 0 or not body.startswith(";", close + len(tag)):
            raise AssertionError(f"unterminated EXECUTE literal in emulated PL/pgSQL body: {body[start:start + 80]!r}")
        out.append(body[pos:start])
        out.append(body[tag_end + 1:close] + ";")
        pos = close + len(tag) + 1


class TranspiledConnectionAdapter:
    """
    A full PEP-249 DB-API 2.0 connection adapter backed by in-memory SQLite that
    accepts native PostgreSQL or MySQL DDL, triggers, PL/pgSQL DO blocks, MySQL
    stored procedures, information_schema queries, and DML so that all test
    suites and MaterializedViewManager methods run through the exact same code
    path whether connected to a live external server or in-memory SQLite.
    """

    def __init__(
        self,
        dialect: Dialect = Dialect.POSTGRES,
        engine_version: Optional[EngineVersion | str] = None,
    ) -> None:
        if isinstance(engine_version, (EngineVersion, str)) and engine_version:
            self._sim_engine_version = parse_engine_version(engine_version, default_dialect=dialect)
            dialect = self._sim_engine_version.dialect
        else:
            self._sim_engine_version = parse_engine_version(dialect)
        assert dialect in (Dialect.POSTGRES, Dialect.MYSQL)
        self.dialect = dialect
        self.autocommit = True
        self._sq_conn: Optional[sqlite3.Connection] = None
        self._pg_functions: Dict[str, str] = {}
        self._pg_fn_triggers: Dict[str, List[str]] = {}
        self._mysql_procs: Dict[str, str] = {}
        # Shared maintenance triggers (matview.mysql_shared_triggers): lower-cased name ->
        # (CREATE TRIGGER text as the manager sent it, its SQLite triggers, one per view block).
        self._mysql_shared_triggers: Dict[str, Tuple[str, List[str]]] = {}
        self._mysql_swap_guards: Set[str] = set()  # lower-cased names
        self._table_pks: Dict[str, List[str]] = {}
        self._skip_triggers: int = 0
        self._reset_sqlite()

    def _reset_sqlite(self) -> None:
        if self._sq_conn is not None:
            try:
                self._sq_conn.close()
            except Exception:
                pass
        self._sq_conn = sqlite3.connect(":memory:", isolation_level=None)
        self._sq_conn.execute("PRAGMA recursive_triggers = ON;")
        _register_sqlite_compat_udfs(self._sq_conn, dialect=self.dialect)
        self._sq_conn.create_function("__mv_skip_triggers", 0, lambda: self._skip_triggers)
        self._pg_functions.clear()
        self._pg_fn_triggers.clear()
        self._mysql_procs.clear()
        self._mysql_shared_triggers.clear()
        self._mysql_swap_guards.clear()
        self._table_pks.clear()
        self._skip_triggers = 0

    def cursor(self) -> TranspiledCursorAdapter:
        return TranspiledCursorAdapter(self)

    def execute(self, sql: str, params: Any = None) -> TranspiledCursorAdapter:
        c = self.cursor()
        c.execute(sql, params)
        return c

    @property
    def in_transaction(self) -> bool:
        # Report the emulation's real transaction state: the manager refuses
        # lifecycle operations on connections whose state it cannot observe.
        return bool(self._sq_conn is not None and self._sq_conn.in_transaction)

    def commit(self) -> None:
        # A DB-API commit ends an open transaction (e.g. one started with
        # START TRANSACTION / BEGIN by bulk_changes); idle is a no-op.
        if self._sq_conn is not None and self._sq_conn.in_transaction:
            self._sq_conn.execute("COMMIT;")

    def rollback(self) -> None:
        if self._sq_conn is not None:
            try:
                self._sq_conn.execute("ROLLBACK;")
            except Exception:
                pass

    def close(self) -> None:
        if self._sq_conn is not None:
            self._sq_conn.close()
            self._sq_conn = None

    def _record_table_pks(self, ddl: str) -> None:
        m_t = re.match(
            r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z0-9_]+)\s*\((.*)\)\s*;?$",
            ddl.strip(),
            flags=re.I | re.S,
        )
        if not m_t:
            return
        t_name = m_t.group(1)
        body = m_t.group(2)
        m_pk = re.search(r"PRIMARY\s+KEY\s*\(([^)]+)\)", body, flags=re.I)
        if m_pk:
            self._table_pks[t_name.lower()] = [c.strip() for c in m_pk.group(1).split(",")]
            return
        for part in _split_top_level(body, ","):
            if re.search(r"\bPRIMARY\s+KEY\b", part, flags=re.I):
                col_n = part.strip().split()[0].strip('"`[]')
                self._table_pks[t_name.lower()] = [col_n]
                return

    def _convert_mysql_dml_to_sqlite(self, sql: str, default_pks: Optional[Sequence[str]] = None) -> str:
        s = _transpile_mysql_expr_to_sqlite(sql, default_pks or ("__mv_pk",))
        s = re.sub(r"\bCAST\s*\(([^)]+?)\s+AS\s+CHAR(?:\(\d+\))?(?:\s+CHARACTER\s+SET\s+\w+)?\s*\)", r"CAST(\1 AS TEXT)", s, flags=re.I)
        s = re.sub(r"\bINSERT\s+IGNORE\s+INTO\b", "INSERT OR IGNORE INTO", s, flags=re.I)

        def _repl_odku(m_ins: re.Match[str]) -> str:
            tbl = m_ins.group(1)
            prefix_sql = re.split(r"\bON\s+DUPLICATE\s+KEY\s+UPDATE\b", m_ins.group(0), flags=re.I)[0].rstrip()
            assigns = m_ins.group(2)
            m_row_alias = re.search(r"\)\s+AS\s+([A-Za-z0-9_]+)\s*$", prefix_sql, flags=re.I)
            if m_row_alias and re.search(r"\bVALUES\s*\(", prefix_sql, flags=re.I):
                row_al = m_row_alias.group(1)
                prefix_sql = prefix_sql[: m_row_alias.start()] + ")"
                assigns = re.sub(rf"\b{re.escape(row_al)}\.", "excluded.", assigns)
            pks = self._table_pks.get(tbl.lower())
            if not pks:
                if "__matview_dist_" in tbl:
                    pks = [*(default_pks or ["__mv_pk"]), "__val"]
                elif "__mv_global_id" in prefix_sql:
                    pks = ["__mv_global_id"]
                else:
                    pks = list(default_pks or ["id"])
            return f"{prefix_sql}\n    ON CONFLICT ({', '.join(pks)}) DO UPDATE SET {assigns}"

        s = re.sub(
            r"INSERT\s+INTO\s+([A-Za-z0-9_]+)\s*[^;]+?\bON\s+DUPLICATE\s+KEY\s+UPDATE\s+([^;]+)",
            _repl_odku,
            s,
            flags=re.I | re.S,
        )

        def _repl_multi_upd(m_u: re.Match[str]) -> str:
            tbl, subq, on_c, set_cl = m_u.group(1), m_u.group(2), m_u.group(3), m_u.group(4)
            cleaned_assigns = [
                re.sub(rf"^\s*{re.escape(tbl)}\.", "", a_part.strip())
                for a_part in _split_top_level(set_cl, ",")
            ]
            return f"UPDATE {tbl}\n    SET {', '.join(cleaned_assigns)}\n    FROM ({subq}) AS __mv_delta\n    WHERE {on_c};"

        def _repl_param_upd(m_p: re.Match[str]) -> str:
            # `UPDATE t INNER JOIN (SELECT <bound params>) AS __mv_p ON TRUE
            # SET t.c = ... WHERE ...` (backfill-chunk native recompute).
            tbl, params, alias, set_cl, where_cl = m_p.group(1), m_p.group(2), m_p.group(3), m_p.group(4), m_p.group(5)
            cleaned_assigns = [
                re.sub(rf"^\s*{re.escape(tbl)}\.", "", a_part.strip())
                for a_part in _split_top_level(set_cl, ",")
            ]
            return f"UPDATE {tbl}\n    SET {', '.join(cleaned_assigns)}\n    FROM {params} AS {alias}\n    WHERE {where_cl};"

        def _repl_direct_join_upd(m_u: re.Match[str]) -> str:
            tbl, src_tbl, src_al, on_c, set_cl, w_cl = (
                m_u.group(1),
                m_u.group(2),
                m_u.group(3),
                m_u.group(4).strip(),
                m_u.group(5),
                (m_u.group(6) or "").strip(),
            )
            cleaned_assigns = [
                re.sub(rf"^\s*{re.escape(tbl)}\.", "", a_part.strip())
                for a_part in _split_top_level(set_cl, ",")
            ]
            where_expr = f"({on_c}) AND ({w_cl})" if w_cl else on_c
            return f"UPDATE {tbl}\n    SET {', '.join(cleaned_assigns)}\n    FROM {src_tbl} AS {src_al}\n    WHERE {where_expr};"

        def _repl_multi_del_subq(m_d: re.Match[str]) -> str:
            tbl, subq, on_c, w_cl = (
                m_d.group(1),
                m_d.group(2),
                m_d.group(3).strip(),
                m_d.group(4).strip(),
            )
            return (
                f"DELETE FROM {tbl}\n"
                f"    WHERE EXISTS (SELECT 1 FROM ({subq}) AS __mv_delta WHERE {on_c}) AND ({w_cl});"
            )

        def _repl_multi_del_direct(m_d: re.Match[str]) -> str:
            tbl, src_tbl, src_al, on_c, w_cl = (
                m_d.group(1),
                m_d.group(2),
                m_d.group(3),
                m_d.group(4).strip(),
                m_d.group(5).strip(),
            )
            return (
                f"DELETE FROM {tbl}\n"
                f"    WHERE EXISTS (SELECT 1 FROM {src_tbl} AS {src_al} WHERE ({on_c}) AND ({w_cl}));"
            )

        s = re.sub(
            r"UPDATE\s+([A-Za-z0-9_]+)\s+INNER\s+JOIN\s+(\(SELECT\s.*?\))\s+AS\s+(__mv_[pr])\s+ON\s+TRUE\s+SET\s+(.*?)\n\s*WHERE\s+([^;]*);",
            _repl_param_upd,
            s,
            flags=re.I | re.S,
        )
        s = re.sub(
            r"UPDATE\s+([A-Za-z0-9_]+)\s+INNER\s+JOIN\s*\((.*?)\)\s*AS\s+__mv_delta\s+ON\s+([^\n]+?)\s+SET\s+([^;]+);?",
            _repl_multi_upd,
            s,
            flags=re.I | re.S,
        )
        s = re.sub(
            r"UPDATE\s+([A-Za-z0-9_]+)\s+INNER\s+JOIN\s+([A-Za-z0-9_\"`]+)\s+AS\s+([A-Za-z0-9_\"`]+)\s+ON\s+([^\n]+?)\s+SET\s+([^;\n]+)(?:\s+WHERE\s+([^;]+))?;",
            _repl_direct_join_upd,
            s,
            flags=re.I | re.S,
        )
        s = re.sub(
            r"DELETE\s+([A-Za-z0-9_]+)\s+FROM\s+\1\s+INNER\s+JOIN\s*\((.*?)\)\s*AS\s+__mv_delta\s+ON\s+([^\n]+?)\s+WHERE\s+([^;]+);",
            _repl_multi_del_subq,
            s,
            flags=re.I | re.S,
        )
        s = re.sub(
            r"DELETE\s+([A-Za-z0-9_]+)\s+FROM\s+\1\s+INNER\s+JOIN\s+([A-Za-z0-9_\"`]+)\s+AS\s+([A-Za-z0-9_\"`]+)\s+ON\s+([^\n]+?)\s+WHERE\s+([^;]+);",
            _repl_multi_del_direct,
            s,
            flags=re.I | re.S,
        )
        return s

    def _exec_loop_backfill_in_sqlite(self, body: str) -> None:
        assert self._sq_conn is not None
        m_minmax = re.search(
            r"SELECT\s+MIN\(([A-Za-z0-9_]+)\),\s*MAX\([A-Za-z0-9_]+\)\s+INTO\s+__mv_min_pk,\s*__mv_max_pk\s+FROM\s+([A-Za-z0-9_]+);",
            body,
            flags=re.I,
        )
        m_bsize = re.search(r"__mv_batch_size\s+BIGINT\s*(?:DEFAULT|:=)\s*(\d+)\s*;", body, flags=re.I)
        batch_size = int(m_bsize.group(1)) if m_bsize else 2

        if m_minmax:
            pk_col, base_t = m_minmax.group(1), m_minmax.group(2)
            row = self._sq_conn.execute(f"SELECT MIN({pk_col}), MAX({pk_col}) FROM {base_t}").fetchone()
            if row and row[0] is not None and row[1] is not None:
                min_pk, max_pk = int(row[0]), int(row[1])
                cur_pk = min_pk - 1
                m_loop_ins = re.search(
                    r"(?:LOOP|DO)\s*SET\s+__mv_top_pk[^;]+;\s*(INSERT\s+INTO\s+.*?)\s*(?:SET\s+__mv_cur_pk|__mv_cur_pk\s*:=)",
                    body,
                    flags=re.I | re.S,
                )
                if not m_loop_ins:
                    m_loop_ins = re.search(
                        r"__mv_top_pk\s*:=\s*LEAST[^;]+;\s*(INSERT\s+INTO\s+.*?)\s*__mv_cur_pk\s*:=",
                        body,
                        flags=re.I | re.S,
                    )
                assert m_loop_ins is not None
                ins_tmpl = m_loop_ins.group(1).strip()
                while cur_pk < max_pk:
                    top_pk = min(max_pk, cur_pk + batch_size)
                    stmt = ins_tmpl.replace("__mv_cur_pk", str(cur_pk)).replace("__mv_top_pk", str(top_pk))
                    try:
                        # A chunk can be followed by further statements (the
                        # native recompute of order-sensitive aggregates).
                        for part in _split_top_level(stmt, ";"):
                            if part.strip():
                                self._execute_sql(part.strip() + ";")
                    except Exception as exc:
                        raise AssertionError(
                            "Translated PostgreSQL incremental-backfill batch failed. "
                            f"Exact SQL:\\n{stmt}"
                        ) from exc
                    cur_pk = top_pk
            m_tail = re.search(
                r"IF\s+NOT\s+EXISTS\s*\(\s*SELECT\s+1\s+FROM\s+([A-Za-z0-9_]+)\s*\)\s*THEN\s*(INSERT\s+INTO\s+.*?)\s*END\s+IF;",
                body,
                flags=re.I | re.S,
            )
            if m_tail:
                mv_t, tail_ins = m_tail.group(1), m_tail.group(2).strip()
                has_r = self._sq_conn.execute(f"SELECT 1 FROM {mv_t} LIMIT 1").fetchone()
                if not has_r:
                    self._execute_sql(tail_ins)
            return

        m_off_ins = re.search(
            r"(?:LOOP|REPEAT)\s*(INSERT\s+INTO\s+.*?)\s*(?:GET\s+DIAGNOSTICS|SET\s+__mv_rows)",
            body,
            flags=re.I | re.S,
        )
        assert m_off_ins is not None
        ins_tmpl = m_off_ins.group(1).strip()
        assert "ORDER BY" in ins_tmpl.upper(), f"Offset-paginated backfill query must include deterministic ORDER BY: {ins_tmpl}"
        offset = 0
        while True:
            stmt = ins_tmpl.replace("__mv_batch_size", str(batch_size)).replace("__mv_offset", str(offset))
            _, rc = self._execute_sql(stmt)
            if rc <= 0:
                break
            offset += batch_size if self.dialect == Dialect.MYSQL else rc
            if self.dialect == Dialect.POSTGRES and rc < batch_size:
                break

    _SHARED_TRIGGER_HEADER = re.compile(
        r"CREATE\s+(?:OR\s+REPLACE\s+)?TRIGGER\s+`?(\w*trgs_\w+?)`?\s+(BEFORE|AFTER)\s+(INSERT|UPDATE|DELETE)\s+ON\s+(\S+)\s+"
        r"FOR\s+EACH\s+ROW\s*(?:PRECEDES\s+\S+\s*)?\n(BEGIN\n.*\nEND);?\s*$",
        flags=re.I | re.S,
    )

    # sql_mode, character_set_client, collation_connection, collation_database (and character_set_results).
    _MYSQL_EMULATED_SESSION = ("ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION", "utf8mb4", "utf8mb4_unicode_ci", "utf8mb4_unicode_ci")

    def _drop_mysql_shared_trigger(self, name: str) -> None:
        _, parts = self._mysql_shared_triggers.pop(name.lower(), ("", []))
        for part in parts:
            self._sq_conn.execute(f"DROP TRIGGER IF EXISTS {part};")  # type: ignore[union-attr]

    def _execute_mysql_shared_trigger_sql(
        self, s: str, s_up: str, params: Any
    ) -> Optional[Tuple[List[Tuple[Any, ...]], int]]:
        """The emulation of the manager's shared per-table maintenance triggers.

        A shared trigger runs one ``BEGIN ... END`` block per view; SQLite has no
        nested blocks, so each block becomes its own SQLite trigger (exactly the
        per-view trigger text the emulation ran before), all dropped and
        recreated together. The named locks are one emulated session's.
        """
        if s_up.startswith("SELECT GET_LOCK(CONCAT('__MATVIEW_TRG:'") or s_up.startswith("SELECT GET_LOCK(CONCAT('__MATVIEW_DROP:'"):
            return [(1,)], 1
        if s_up.startswith("DO RELEASE_LOCK(CONCAT('__MATVIEW_TRG:'") or s_up.startswith("DO RELEASE_LOCK(CONCAT('__MATVIEW_DROP:'"):
            return [], 0
        m_drop = re.match(r"DROP\s+TRIGGER\s+(?:IF\s+EXISTS\s+)?`?(\w+)`?\s*;?$", s, flags=re.I)
        if m_drop and m_drop.group(1).lower() in self._mysql_swap_guards:
            self._mysql_swap_guards.discard(m_drop.group(1).lower())
            return [], 0
        if m_drop and m_drop.group(1).lower() in self._mysql_shared_triggers:
            self._drop_mysql_shared_trigger(m_drop.group(1))
            return [], 0
        m_guard = re.match(r"CREATE\s+TRIGGER\s+`?(\w*trgs_\w+_g)`?\s", s, flags=re.I)
        if m_guard:
            # The guard of a MySQL swap: one emulated session runs the whole swap, so no write
            # can meet it; only its existence (drift, repair) is emulated.
            self._mysql_swap_guards.add(m_guard.group(1).lower())
            return [], 0
        # The pinned session of a rebuild (one emulated session: its attributes are what it reads).
        if s_up.startswith(("SET SESSION SQL_MODE", "SET SESSION COLLATION_CONNECTION", "SET SESSION CHARACTER_SET_RESULTS", "SET NAMES")):
            return [], 0
        if s_up == "SHOW WARNINGS":
            return [], 0
        if s_up == "SELECT CURRENT_USER()":
            return [("root@%",)], 1
        if s_up == "SELECT @@LOWER_CASE_TABLE_NAMES":
            return [(0,)], 1
        if s_up == "SELECT @@SESSION.COLLATION_DATABASE":
            return [(self._MYSQL_EMULATED_SESSION[3],)], 1
        if s_up == "SELECT @@SESSION.CHARACTER_SET_CLIENT":
            return [("utf8mb4",)], 1
        if s_up.startswith("SELECT @@SESSION.SQL_MODE, @@SESSION.CHARACTER_SET_CLIENT, @@SESSION.COLLATION_CONNECTION, "):
            return [self._MYSQL_EMULATED_SESSION], 1
        m_show = re.match(r"SHOW\s+CREATE\s+TRIGGER\s+`?(\w+)`?\s*;?$", s, flags=re.I)
        if m_show:
            name = m_show.group(1).lower()
            entry = self._mysql_shared_triggers.get(name)
            if entry is None and name not in self._mysql_swap_guards:
                return [], 0
            ddl = entry[0] if entry else f"CREATE TRIGGER `{name}` BEFORE INSERT ON `t` FOR EACH ROW\nBEGIN\nEND;"
            shown = re.sub(r"^CREATE\s+(?:OR\s+REPLACE\s+)?TRIGGER", "CREATE DEFINER=`root`@`%` TRIGGER", ddl, flags=re.I)
            attrs = self._MYSQL_EMULATED_SESSION
            return [(m_show.group(1), attrs[0], shown, attrs[1], attrs[2], attrs[3], None)], 1
        if "INFORMATION_SCHEMA.TRIGGERS" in s_up and "ORDER BY ACTION_TIMING" in s_up:
            # (name, timing, event) of the shared triggers on the table the lookup names.
            table = str((params or [""])[-1]).strip("`").lower()
            rows = []
            for name, (ddl, _) in self._mysql_shared_triggers.items():
                m = self._SHARED_TRIGGER_HEADER.match(ddl)
                assert m is not None, ddl
                if m.group(4).strip("`").lower() == table:
                    rows.append((m.group(1), m.group(2).upper(), m.group(3).upper()))
            return rows, len(rows)
        if s_up.startswith("SELECT TRIGGER_NAME FROM INFORMATION_SCHEMA.TRIGGERS"):
            names = [(n,) for n in [*self._mysql_shared_triggers, *self._mysql_swap_guards]]
            return names, len(names)
        m_create = self._SHARED_TRIGGER_HEADER.match(s) if s_up.startswith(("CREATE TRIGGER", "CREATE OR REPLACE TRIGGER")) else None
        if m_create is None:
            return None
        name, timing, event, table, body = m_create.groups()
        inner = body[len("BEGIN\n") : -len("\nEND")]
        blocks: List[str] = []
        current: List[str] = []
        for line in inner.split("\n"):
            if line == "BEGIN":
                assert not current, "nested block start inside a shared trigger body"
            if line == "BEGIN" or current:
                current.append(line)
            if line == "END;":
                blocks.append("\n".join(current)[: -len(";")])
                current = []
        assert not current and ";\n".join(blocks) + ";" == inner, "a shared trigger body must be its views' blocks, each ending in END;"
        self._drop_mysql_shared_trigger(name)
        parts = []
        for i, block in enumerate(blocks):
            part = f"{name.replace('trgs_', 'trgp_')}__{i}"  # not a shared name: no recursion
            self._execute_sql(f"CREATE TRIGGER {part} {timing} {event} ON {table} FOR EACH ROW\n{block}")
            parts.append(part)
        self._mysql_shared_triggers[name.lower()] = (s, parts)
        return [], 0

    def _execute_sql(self, sql: str, params: Any = None) -> Tuple[List[Tuple[Any, ...]], int]:
        assert self._sq_conn is not None
        s = sql.strip()
        if not s:
            return [], 0
        s_up = s.upper().rstrip(";").strip()

        if s_up == "SHOW SERVER_VERSION_NUM":
            if self.dialect == Dialect.POSTGRES:
                return [(str(self._sim_engine_version.pg_version_num),)], 1
            raise sqlite3.OperationalError("unrecognized configuration parameter server_version_num")
        if s_up == "SELECT VERSION()":
            if self.dialect == Dialect.POSTGRES:
                raw_v = self._sim_engine_version.raw_version or f"PostgreSQL {self._sim_engine_version.version_str}"
                if "postgres" not in raw_v.lower():
                    raw_v = f"PostgreSQL {self._sim_engine_version.version_str} ({raw_v})"
                return [(raw_v,)], 1
            else:
                raw_v = self._sim_engine_version.raw_version
                if self._sim_engine_version.is_mariadb and "mariadb" not in raw_v.lower():
                    raw_v = f"{self._sim_engine_version.version_str}-MariaDB"
                elif not raw_v:
                    raw_v = self._sim_engine_version.version_str
                return [(raw_v,)], 1
        if s_up == "SELECT SQLITE_VERSION()":
            raise sqlite3.OperationalError("function sqlite_version() does not exist")
        if self.dialect == Dialect.POSTGRES and "PG_SUBSCRIPTION_REL" in s_up:
            # Logical-replication subscription probe: SQLite has none (emulation,
            # not evidence; native coverage is test_pg_logical_subscription.py).
            return [(0,)], 1
        # search_path pinning around lifecycle operations: the emulation has one
        # schema (native: test_generated_code_environment.py).
        if self.dialect == Dialect.POSTGRES and "PG_CATALOG.CURRENT_SCHEMAS(FALSE)" in s_up:
            return [('"$user", public', ["public"])], 1
        if self.dialect == Dialect.POSTGRES and s_up.startswith("SELECT PG_CATALOG.SET_CONFIG('SEARCH_PATH'"):
            return [("public, pg_temp",)], 1
        if self.dialect == Dialect.POSTGRES and "PG_CATALOG.TO_REGCLASS(PG_CATALOG.QUOTE_IDENT(" in s_up:
            return [], 0
        if self.dialect == Dialect.POSTGRES and s_up.startswith("SELECT TO_REGCLASS("):
            name = str((params or [None])[0])
            found = self._sq_conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
            ).fetchone()
            return [(found[0] if found else None,)], 1
        if self.dialect == Dialect.MYSQL and s_up.startswith("SELECT GET_LOCK(CONCAT('__MATVIEW_BYPASS:'"):
            # bulk_changes() session-bypass lock: one emulated session.
            return [(1,)], 1
        if self.dialect == Dialect.MYSQL and s_up.startswith("DO RELEASE_LOCK(CONCAT('__MATVIEW_BYPASS:'"):
            return [], 0
        if self.dialect == Dialect.POSTGRES and s_up.startswith("LOCK TABLE "):
            # SQLite serializes writers database-wide: table locks are implied.
            return [], 0
        if self.dialect == Dialect.POSTGRES and "FROM PG_CATALOG.PG_SETTINGS WHERE NAME = 'DEADLOCK_TIMEOUT'" in s_up:
            # The server default (ms); one emulated session never waits.
            return [(1000,)], 1

        if s_up.startswith("DROP SCHEMA PUBLIC") or s_up.startswith("DROP DATABASE"):
            self._reset_sqlite()
            return [], 0
        if (
            s_up.startswith("CREATE DATABASE")
            or s_up.startswith("USE ")
            or s_up.startswith("SET ")
            or s_up.startswith("START TRANSACTION WITH CONSISTENT SNAPSHOT")
            or s_up == "CREATE SCHEMA PUBLIC"
        ):
            if "MATVIEW.SKIP_TRIGGERS" in s_up or "@__MATVIEW_SKIP_TRIGGERS" in s_up:
                self._skip_triggers = 1 if ("'ON'" in s_up or "= 1" in s_up or "=1" in s_up) else 0
            return [], 0

        if "PG_GET_VIEWDEF" in s_up:
            rows_v = self._sq_conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'view' AND sql IS NOT NULL ORDER BY name"
            ).fetchall()
            out_v = [("public", r[0], r[1]) for r in rows_v]
            return out_v, len(out_v)
        if "INFORMATION_SCHEMA.VIEWS" in s_up:
            rows_v = self._sq_conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'view' AND sql IS NOT NULL ORDER BY name"
            ).fetchall()
            out_v = [("main", r[0], r[1]) for r in rows_v]
            return out_v, len(out_v)
        if self.dialect == Dialect.MYSQL:
            shared_result = self._execute_mysql_shared_trigger_sql(s, s_up, params)
            if shared_result is not None:
                return shared_result
        if "INFORMATION_SCHEMA.TRIGGERS" in s_up and "ORDER BY ACTION_ORDER" in s_up:
            # Registration's "existing triggers of this table and event"
            # lookup (PRECEDES placement): the emulation keeps no trigger
            # order, so report none (the shared triggers: see above).
            return [], 0
        if "INFORMATION_SCHEMA.PARTITIONS" in s_up:
            return [], 0
        if "INFORMATION_SCHEMA.REFERENTIAL_CONSTRAINTS" in s_up:
            schemas = introspect_sqlite_schemas(self._sq_conn)
            rows = []
            for t_name, ts in schemas.items():
                for act in ts.fk_cascade_actions:
                    if act.startswith("ON DELETE "):
                        rows.append(("main", t_name, "main", "", act[len("ON DELETE ") :], "NO ACTION", "main"))
                    elif act.startswith("ON UPDATE "):
                        rows.append(("main", t_name, "main", "", "NO ACTION", act[len("ON UPDATE ") :], "main"))
            return rows, len(rows)
        if "PG_CATALOG.PG_CONSTRAINT" in s_up:
            schemas = introspect_sqlite_schemas(self._sq_conn)
            code_map = {"CASCADE": "c", "SET NULL": "n", "SET DEFAULT": "d"}
            rows = []
            for t_name, ts in schemas.items():
                for act in ts.fk_cascade_actions:
                    if act.startswith("ON DELETE "):
                        code = code_map.get(act[len("ON DELETE ") :])
                        if code:
                            rows.append((t_name, code, "a"))
                    elif act.startswith("ON UPDATE "):
                        code = code_map.get(act[len("ON UPDATE ") :])
                        if code:
                            rows.append((t_name, "a", code))
            return rows, len(rows)
        if "INFORMATION_SCHEMA.TABLE_CONSTRAINTS" in s_up and "KEY_COLUMN_USAGE" in s_up:
            schemas = introspect_sqlite_schemas(self._sq_conn)
            rows = [
                (t_name, c_name)
                for t_name, ts in schemas.items()
                for c_name, cd in ts.columns.items()
                if cd.primary_key
            ]
            return rows, len(rows)
        if "INFORMATION_SCHEMA.COLUMNS" in s_up and "INFORMATION_SCHEMA.TABLES" in s_up:
            schemas = introspect_sqlite_schemas(self._sq_conn)
            rows = []
            for t_name, ts in schemas.items():
                if t_name.startswith("__matview_") or t_name.startswith("__mv_"):
                    continue
                for c_name, cd in ts.columns.items():
                    if self.dialect == Dialect.POSTGRES:
                        rows.append((t_name, c_name, cd.data_type, "NO" if cd.not_null else "YES", None))
                    else:
                        base_dt = cd.data_type.split("(")[0].strip()
                        rows.append(
                            (
                                t_name,
                                c_name,
                                base_dt,
                                "NO" if cd.not_null else "YES",
                                "PRI" if cd.primary_key else "",
                                cd.data_type,
                            )
                        )
            return rows, len(rows)

        if s_up.startswith("DO $MV_INSTALL$"):
            # Installs the statement triggers on every partition; SQLite has
            # no partitions or inheritance, so there is nothing to emulate.
            return [], 0
        if s_up.startswith("DO $MV_DROP$"):
            # Drops repointed triggers across PostgreSQL partition trees;
            # DROP FUNCTION ... CASCADE already removed the SQLite triggers.
            return [], 0
        if s_up.startswith("DO $MV_COLL$"):
            # Refuses nondeterministic collations, which SQLite does not have.
            return [], 0
        m_key_fn = re.match(
            r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+([A-Za-z0-9_]+)\(v\s+anyelement\)\s+RETURNS\s+text\b",
            s,
            flags=re.I,
        )
        if m_key_fn:
            # The canonical-key-text function, emulated for SQLite values:
            # values SQLite compares equal (1 and 1.0, 0.0 and -0.0) map to
            # the same text.
            def _key_text(v: Any) -> Optional[str]:
                if v is None:
                    return None
                if isinstance(v, float):
                    if v != v:
                        return "NaN"
                    if v.is_integer() and abs(v) < 2 ** 63:
                        return str(int(v))
                    return repr(v)
                if isinstance(v, (bytes, bytearray, memoryview)):
                    return bytes(v).hex()
                return str(v)

            self._sq_conn.create_function(m_key_fn.group(1), 1, _key_text)
            return [], 0
        if s_up.startswith("DO $$"):
            self._exec_loop_backfill_in_sqlite(s)
            return [], 0

        if s_up.startswith("DROP PROCEDURE"):
            return [], 0
        m_proc = re.match(
            r"CREATE\s+PROCEDURE\s+([A-Za-z0-9_]+)\s*\(\)\s*BEGIN\s*(.*)\s*END;?",
            s,
            flags=re.I | re.S,
        )
        if m_proc:
            proc_ident = m_proc.group(1)
            assert len(proc_ident) <= 64, f"MySQL procedure identifier exceeds 64-char limit ({len(proc_ident)} chars): {proc_ident}"
            self._mysql_procs[proc_ident] = m_proc.group(2).strip()
            return [], 0
        m_call = re.match(r"CALL\s+([A-Za-z0-9_]+)\s*\(\)\s*;?", s, flags=re.I)
        if m_call:
            proc_body = self._mysql_procs.get(m_call.group(1), "")
            if proc_body:
                self._exec_loop_backfill_in_sqlite(proc_body)
            return [], 0

        if self.dialect == Dialect.MYSQL and s_up.startswith("RENAME TABLE "):
            pairs_str = s[len("RENAME TABLE "):].rstrip(";").strip()
            for pair in pairs_str.split(","):
                m_p = re.match(r"^\s*([A-Za-z0-9_]+)\s+TO\s+([A-Za-z0-9_]+)\s*$", pair.strip(), flags=re.I)
                if m_p:
                    self._sq_conn.execute(f"ALTER TABLE {m_p.group(1)} RENAME TO {m_p.group(2)};")
            return [], 0

        m_rep_v = re.match(
            r"^CREATE\s+OR\s+REPLACE\s+(?:ALGORITHM\s*=\s*[A-Za-z0-9_]+\s+)?VIEW\s+([A-Za-z0-9_]+)\s+AS\s*(.*)",
            s,
            flags=re.I | re.S,
        )
        if m_rep_v:
            v_name = m_rep_v.group(1)
            v_body = m_rep_v.group(2)
            self._sq_conn.execute(f"DROP VIEW IF EXISTS {v_name};")
            s = f"CREATE VIEW {v_name} AS {v_body}"
            s_up = s.upper().rstrip(";").strip()

        m_pg_fn = re.match(
            r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+([A-Za-z0-9_]+)\(\)\s+RETURNS\s+(?:TRIGGER|VOID)\s+AS\s+\$\$(.*)\$\$\s+LANGUAGE\s+plpgsql(?:\s+SET\s+search_path\s+FROM\s+CURRENT)?;?",
            s,
            flags=re.I | re.S,
        )
        if m_pg_fn:
            fn_ident = m_pg_fn.group(1)
            assert len(fn_ident) <= 63, f"PostgreSQL function identifier exceeds 63-char NAMEDATALEN limit ({len(fn_ident)} chars): {fn_ident}"
            self._pg_functions[fn_ident[:63]] = _inline_pg_execute_literals(m_pg_fn.group(2).strip())
            return [], 0

        m_drop_fn = re.match(
            r"DROP\s+FUNCTION\s+IF\s+EXISTS\s+([A-Za-z0-9_]+)\s*(?:\(\))?\s*(?:CASCADE)?\s*;?",
            s,
            flags=re.I,
        )
        if m_drop_fn:
            fn_n = m_drop_fn.group(1)
            for tr_n in self._pg_fn_triggers.pop(fn_n, []):
                self._sq_conn.execute(f"DROP TRIGGER IF EXISTS {tr_n};")
            return [], 0

        if self.dialect == Dialect.POSTGRES and re.match(
            r"ALTER\s+TABLE\s+\S+\s+(?:ENABLE|DISABLE)(?:\s+(?:ALWAYS|REPLICA))?\s+TRIGGER\s+\S+\s*;?\s*$",
            s,
            flags=re.I,
        ):
            # PostgreSQL-only trigger enable mode (origin/replica/always vs
            # session_replication_role): SQLite has no equivalent, so the
            # emulation drops it. This adapter is not evidence for the mode's
            # semantics; those are verified natively on PostgreSQL (see
            # test_native_dml_interactions.py).
            return [], 0

        if self.dialect == Dialect.POSTGRES and s_up.startswith("CREATE TRIGGER"):
            if "AFTER TRUNCATE ON" in s_up or "BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON" in s_up:
                return [], 0
            m_ro = re.match(
                r"CREATE\s+TRIGGER\s+([A-Za-z0-9_]+)\s+INSTEAD\s+OF\s+INSERT\s+OR\s+UPDATE\s+OR\s+DELETE\s+ON\s+([A-Za-z0-9_]+)\s+FOR\s+EACH\s+ROW\s+EXECUTE\s+FUNCTION\s+([A-Za-z0-9_]+)\(\);?",
                s,
                flags=re.I | re.S,
            )
            if m_ro:
                t_name, v_name, fn_name = m_ro.group(1), m_ro.group(2), m_ro.group(3)
                created = []
                for op, suf in (("INSERT", "ins"), ("UPDATE", "upd"), ("DELETE", "del")):
                    tn = f"{t_name}_{suf}"
                    self._sq_conn.execute(
                        f"CREATE TRIGGER {tn} INSTEAD OF {op} ON {v_name} BEGIN SELECT RAISE(ABORT, 'read-only'); END;"
                    )
                    created.append(tn)
                self._pg_fn_triggers.setdefault(fn_name, []).extend(created)
                return [], 0

            m_stmt_tr = re.match(
                r"CREATE\s+TRIGGER\s+([A-Za-z0-9_]+)\s+AFTER\s+(INSERT|DELETE|UPDATE)\s+ON\s+([A-Za-z0-9_]+|\"[^\"]+\")\s+REFERENCING\s+[^\n]+\s+FOR\s+EACH\s+STATEMENT\s+EXECUTE\s+FUNCTION\s+([A-Za-z0-9_]+)\(\);?",
                s,
                flags=re.I | re.S,
            )
            if m_stmt_tr:
                t_name, op, base_t, fn_name = (
                    m_stmt_tr.group(1),
                    m_stmt_tr.group(2).upper(),
                    m_stmt_tr.group(3),
                    m_stmt_tr.group(4),
                )
                body = self._pg_functions.get(fn_name, "")
                # Strip Stage 3 multi-source bracket prelude when transpiling
                # PostgreSQL statement triggers onto SQLite (single-source only).
                body = re.sub(
                    r"/\*\s*__MV_BRACKET_START__\s*\*/.*?/\*\s*__MV_BRACKET_END__\s*\*/",
                    "",
                    body,
                    flags=re.I | re.S,
                )
                body = re.sub(
                    r"/\*\s*__MV_REPAIR_FENCE_START__\s*\*/.*?/\*\s*__MV_REPAIR_FENCE_END__\s*\*/",
                    "",
                    body,
                    flags=re.I | re.S,
                )
                # Statement-level bodies start with an early return on an
                # empty transition table; a SQLite row trigger always has
                # its one row.
                body = re.sub(
                    r"\bIF\s+NOT\s+EXISTS\s*\(\s*SELECT\s+1\s+FROM\s+__mv_(?:new|old)_rows\s*\)\s*THEN\s*RETURN\s+NULL;\s*END\s+IF;",
                    "",
                    body,
                    flags=re.I | re.S,
                )
                m_code = re.search(r"\bBEGIN\s*(.*?)\s*RETURN\s+NULL;", body, flags=re.I | re.S)
                raw_code = m_code.group(1).strip() if m_code else ""
                # table_xinfo also lists generated columns (hidden 2/3).
                cols_info = self._sq_conn.execute(f"PRAGMA table_xinfo({base_t})").fetchall()
                col_names = [r[1] for r in cols_info if r[6] != 1]

                def _conv_delete_using(m_del: re.Match[str]) -> str:
                    del_tbl = m_del.group(1)
                    using_src = m_del.group(2).strip()
                    where_clause = m_del.group(3).strip().rstrip(";")
                    return f"DELETE FROM {del_tbl} WHERE EXISTS (SELECT 1 FROM {using_src} WHERE {where_clause});"

                raw_code = re.sub(
                    r"\bDELETE\s+FROM\s+([A-Za-z0-9_]+)\s+USING\s+([^\n;]+?)\s+WHERE\s+(.+?);",
                    _conv_delete_using,
                    raw_code,
                    flags=re.I | re.S,
                )

                cols_s_new = ', '.join(f'NEW."{c}" AS "{c}"' for c in col_names)
                cols_s_old = ', '.join(f'OLD."{c}" AS "{c}"' for c in col_names)
                # `x = ANY (ARRAY(<subquery>))` becomes `x IN (<subquery>)`.
                raw_code = _rewrite_pg_any_array_subqueries(raw_code)
                raw_code = re.sub(r"\b(FROM|JOIN)\s+__mv_new_rows\s+AS\s+([A-Za-z0-9_]+)\b", rf"\1 (SELECT {cols_s_new}) AS \2", raw_code)
                raw_code = re.sub(r"\b(FROM|JOIN)\s+__mv_old_rows\s+AS\s+([A-Za-z0-9_]+)\b", rf"\1 (SELECT {cols_s_old}) AS \2", raw_code)
                raw_code = re.sub(r"\b(FROM|JOIN)\s+__mv_new_rows\b", rf"\1 (SELECT {cols_s_new}) AS __mv_new_rows", raw_code)
                raw_code = re.sub(r"\b(FROM|JOIN)\s+__mv_old_rows\b", rf"\1 (SELECT {cols_s_old}) AS __mv_old_rows", raw_code)

                def _strip_target_tbl_in_do_update(m_upsert: re.Match[str]) -> str:
                    pre = m_upsert.group(1)
                    tbl = m_upsert.group(2)
                    assignments = m_upsert.group(3)
                    out = []
                    i = 0
                    n = len(assignments)
                    while i < n:
                        if assignments[i:i+7].upper() == "(SELECT":
                            depth = 1
                            j = i + 1
                            while j < n and depth > 0:
                                if assignments[j] == "(":
                                    depth += 1
                                elif assignments[j] == ")":
                                    depth -= 1
                                j += 1
                            subq = assignments[i:j]
                            subq = re.sub(rf"\b{re.escape(tbl)}\.([A-Za-z0-9_]+)\b", r"EXCLUDED.\1", subq)
                            out.append(subq)
                            i = j
                        else:
                            out.append(assignments[i])
                            i += 1
                    assignments = "".join(out)
                    assignments = re.sub(rf"\b{re.escape(tbl)}\.", "", assignments)
                    return f"{pre}{assignments}"

                raw_code = re.sub(
                    r"(INSERT\s+INTO\s+([A-Za-z0-9_]+)\b.*?ON\s+CONFLICT\s*\(.*?\)\s*DO\s+UPDATE\s+SET\s+)([^;]+;)",
                    _strip_target_tbl_in_do_update,
                    raw_code,
                    flags=re.I | re.S,
                )
                raw_code = re.sub(
                    r"(FROM\s+[^\n;]+?)\s*\n\s*(ON\s+CONFLICT\b)",
                    r"\1\nWHERE 1=1\n\2",
                    raw_code,
                    flags=re.I,
                )
                b_clean = _transpile_pg_expr_to_sqlite(raw_code)
                self._sq_conn.execute(
                    f"CREATE TRIGGER {t_name} AFTER {op} ON {base_t} FOR EACH ROW\nBEGIN\n{b_clean}\nEND;"
                )
                self._pg_fn_triggers.setdefault(fn_name, []).append(t_name)
                return [], 0

        if self.dialect == Dialect.MYSQL and re.match(
            r"^CREATE\s+TRIGGER\s+\S+\s+BEFORE\s", s, flags=re.I
        ):
            # MySQL/MariaDB BEFORE triggers only pre-lock the backing group
            # row; SQLite serializes writers, so the emulation skips them.
            # Native runs test them.
            return [], 0

        if self.dialect == Dialect.MYSQL and s_up.startswith("CREATE TRIGGER"):
            m_tr = re.match(
                r'CREATE\s+TRIGGER\s+([A-Za-z0-9_]+)\s+AFTER\s+(INSERT|DELETE|UPDATE)\s+ON\s+([A-Za-z0-9_]+|"[^"]+"|`[^`]+`)\s+FOR\s+EACH\s+ROW\s+BEGIN\s*(.*)\s*END;?',
                s,
                flags=re.I | re.S,
            )
            if m_tr:
                t_name, op, base_t, body = (
                    m_tr.group(1),
                    m_tr.group(2).upper(),
                    m_tr.group(3),
                    m_tr.group(4).strip(),
                )
                # The leading temporary-shadow checks: the emulation has no
                # MySQL temporary tables (native: test_generated_code_environment.py).
                body = re.sub(
                    r"^(?:DO\s+\(SELECT 1 FROM `[^`]+` AS `mv1 temporary table hides [^`]*`, "
                    r"`[^`]+` AS `mv2 temporary table hides [^`]*` WHERE FALSE\);\s*"
                    r"|IF EXISTS \(SELECT 1 FROM information_schema\.TABLES [^\n]*?TABLE_TYPE = 'TEMPORARY'[^\n]*?\) "
                    r"THEN SIGNAL [^\n]*? END IF;\s*)+",
                    "",
                    body,
                )
                m_skip_wrap = re.match(
                    r"^IF\s+NOT\s+\(COALESCE\(@__matview_skip_triggers,\s*0\)\s*<>\s*0\s+AND\s+IS_USED_LOCK\("
                    r"CONCAT\('__matview_bypass:',\s*CONNECTION_ID\(\)\)\)\s*<=>\s*CONNECTION_ID\(\)\)\s+THEN\s*(.*)\s*END\s+IF;$",
                    body,
                    flags=re.I | re.S,
                )
                if m_skip_wrap:
                    body = m_skip_wrap.group(1).strip()
                m_target = re.search(
                    r"(?:INSERT\s+INTO|DELETE\s+FROM|UPDATE)\s+(__matview_store_[A-Za-z0-9_]+)",
                    body,
                    flags=re.I,
                )
                main_pks = self._table_pks.get(m_target.group(1).lower(), ["__mv_pk"]) if m_target else ["__mv_pk"]
                # MariaDB ignored-update guard (a nested IF with a locking
                # read of the source row): the emulation has no UPDATE IGNORE
                # trigger quirk and SQLite no locking reads, so drop the guard
                # and its END IF (the one closing just before the outer guard's).
                m_ign = re.search(
                    r"IF\s+[^\n]*?\bAS\s+__mv_cur\b[^\n]*?LOCK\s+IN\s+SHARE\s+MODE[^\n]*?\s+THEN\s*",
                    body,
                    flags=re.I,
                )
                if m_ign:
                    tail = body[m_ign.end():]
                    ends = [m.start() for m in re.finditer(r"END\s+IF;", tail, flags=re.I)]
                    if len(ends) >= 2:
                        cut = ends[-2]
                        tail = tail[:cut] + re.sub(r"^END\s+IF;", "", tail[cut:], count=1, flags=re.I)
                    body = body[:m_ign.start()] + tail
                # The MySQL-only fail-closed join-view isolation guard has no
                # SQLite analogue: this harness emulates the generated MySQL
                # maintenance DML, not MySQL session isolation or SIGNAL.
                for guard_major in (5, 8):
                    guard = mysql_read_committed_guard_sql(guard_major)
                    if body.lstrip().startswith(guard):
                        body = body.lstrip()[len(guard):].strip()
                b_clean = self._convert_mysql_dml_to_sqlite(body, main_pks)
                when_cl = ""
                m_outer = re.match(
                    r"^IF\s*\(([^\n]+?)\)\s*THEN\s*(.*)\s*END\s+IF;$",
                    b_clean.strip(),
                    flags=re.I | re.S,
                )
                if m_outer:
                    inner_my = m_outer.group(2).strip()
                    if m_outer.group(1).strip().upper().startswith("NOT ") or "END IF;" not in inner_my.upper():
                        when_cl = f" WHEN ({m_outer.group(1)})"
                        b_clean = inner_my

                def _guard_sqlite_stmts(st_in: str, c_in: str) -> str:
                    out_sts = []
                    for st_p in _split_top_level(st_in, ";"):
                        sp = st_p.strip()
                        if not sp:
                            continue
                        if re.match(r"^INSERT\s+INTO\b", sp, flags=re.I):
                            if re.search(r"\bWHERE\s+(?:TRUE|1)\b", sp, flags=re.I):
                                sp = re.sub(
                                    r"\bWHERE\s+(?:TRUE|1)\b",
                                    f"WHERE ({c_in})",
                                    sp,
                                    count=1,
                                    flags=re.I,
                                )
                            elif re.search(r"\n\s*VALUES\s*\(", sp, flags=re.I):
                                m_val = re.search(
                                    r"\n(\s*)VALUES\s*\((.*)\)\s*(?:AS\s+([A-Za-z0-9_]+)\s*)?\n(\s*ON\s+CONFLICT\b)",
                                    sp,
                                    flags=re.I | re.S,
                                )
                                if m_val:
                                    sp = (
                                        sp[: m_val.start()]
                                        + f"\n{m_val.group(1)}SELECT {m_val.group(2)}\n{m_val.group(1)}WHERE ({c_in})\n{m_val.group(4)}"
                                        + sp[m_val.end() :]
                                    )
                                    if m_val.group(3):
                                        sp = re.sub(
                                            rf"\b{re.escape(m_val.group(3))}\.",
                                            "excluded.",
                                            sp,
                                        )
                            else:
                                sp = re.sub(
                                    r"\n\s*WHERE\s+",
                                    f"\n    WHERE ({c_in}) AND ",
                                    sp,
                                    count=1,
                                    flags=re.I,
                                )
                        elif re.match(r"^(?:UPDATE|DELETE\s+FROM)\b", sp, flags=re.I):
                            sp = re.sub(
                                r"\n\s*WHERE\s+",
                                f"\n    WHERE ({c_in}) AND ",
                                sp,
                                count=1,
                                flags=re.I,
                            )
                        out_sts.append(sp + ";")
                    return "\n".join(out_sts)

                def _unwrap_my_if(m_inner: re.Match[str]) -> str:
                    return _guard_sqlite_stmts(m_inner.group(2).strip(), m_inner.group(1).strip())

                # Handle top-level `IF (<same_cond>) THEN <same_stmts> ELSE <else_block> END IF;`
                m_if_else = re.match(
                    r"^IF\s*\(([^\n]+?)\)\s*THEN\s*(.*?)\n\s*ELSE\s*(.*?)\n\s*END\s+IF;$",
                    b_clean.strip(),
                    flags=re.I | re.S,
                )
                if m_if_else:
                    c_same = m_if_else.group(1).strip()
                    same_part = _guard_sqlite_stmts(m_if_else.group(2).strip(), c_same)
                    else_raw = re.sub(
                        r"IF\s*\(([^\n]+?)\)\s*THEN\s*(.*?)\s*END\s+IF;",
                        _unwrap_my_if,
                        m_if_else.group(3).strip(),
                        flags=re.I | re.S,
                    )
                    else_part = _guard_sqlite_stmts(else_raw, f"COALESCE(({c_same}), 0) = 0")
                    b_clean = f"{same_part}\n{else_part}"
                else:
                    b_clean = re.sub(
                        r"IF\s*\(([^\n]+?)\)\s*THEN\s*(.*?)\s*END\s+IF;",
                        _unwrap_my_if,
                        b_clean,
                        flags=re.I | re.S,
                    )
                if when_cl:
                    when_cl = f" WHEN ({when_cl[len(' WHEN '):]}) AND (__mv_skip_triggers() = 0)"
                else:
                    when_cl = " WHEN (__mv_skip_triggers() = 0)"
                q_base_t = base_t
                if q_base_t.startswith("`") and q_base_t.endswith("`"):
                    q_base_t = '"' + q_base_t[1:-1] + '"'
                self._sq_conn.execute(
                    f"CREATE TRIGGER {t_name} AFTER {op} ON {q_base_t} FOR EACH ROW{when_cl}\nBEGIN\n{b_clean}\nEND;"
                )
                return [], 0

        if self.dialect == Dialect.POSTGRES and "UPPER(P.PRONAME) = ANY(%S)" in s_up:
            # The function-classification reads of matview.native_functions:
            # the transpiled emulation has no PostgreSQL function catalog, so
            # answer as a database without user-defined functions would (no
            # shadowing, no STABLE/VOLATILE user calls). The native postgres
            # job covers the real catalog reads, including an unreadable one.
            return [], 0

        if self.dialect == Dialect.MYSQL and re.match(
            r"^CREATE\s+ALGORITHM\s*=\s*TEMPTABLE\s+VIEW\s+([A-Za-z0-9_]+)", s, flags=re.I
        ):
            m_v = re.match(r"^CREATE\s+ALGORITHM\s*=\s*TEMPTABLE\s+VIEW\s+([A-Za-z0-9_]+)", s, flags=re.I)
            assert m_v is not None
            v_name = m_v.group(1)
            s_v = self._convert_mysql_dml_to_sqlite(s)
            self._sq_conn.execute(s_v)
            for op, suf in (("INSERT", "ins"), ("UPDATE", "upd"), ("DELETE", "del")):
                self._sq_conn.execute(
                    f"CREATE TRIGGER __ro_my_{v_name}_{suf} INSTEAD OF {op} ON {v_name} BEGIN SELECT RAISE(ABORT, 'read-only'); END;"
                )
            return [], 0

        if s_up.startswith("CREATE TABLE"):
            self._record_table_pks(s)

        if self.dialect == Dialect.POSTGRES:
            m_trunc = re.match(r"^TRUNCATE\s+TABLE\s+([A-Za-z0-9_]+)\s*;?$", s, flags=re.I)
            if m_trunc:
                s_exec = f"DELETE FROM {m_trunc.group(1)};"
            else:
                s_exec = _transpile_pg_expr_to_sqlite(s)
                if "ON CONFLICT" in s_exec.upper() and "FROM " in s_exec.upper():
                    s_exec = re.sub(
                        r"(\bFROM\s+.*?\bAS\s+[A-Za-z0-9_]+)\s+(ON\s+CONFLICT\b)",
                        r"\1 WHERE 1=1 \2",
                        s_exec,
                        flags=re.I | re.S,
                    )
                if "NULLS NOT DISTINCT" in s_exec.upper():
                    s_exec = re.sub(r"\s+NULLS\s+NOT\s+DISTINCT\b", "", s_exec, flags=re.I)
                    s_exec = re.sub(r"^CREATE\s+UNIQUE\s+INDEX\b", "CREATE INDEX", s_exec, flags=re.I)
                s_exec = re.sub(
                    r"\bDROP\s+(VIEW|TABLE)\s+IF\s+EXISTS\s+([A-Za-z0-9_]+)\s+CASCADE\s*;?",
                    r"DROP \1 IF EXISTS \2;",
                    s_exec,
                    flags=re.I,
                )
        else:
            if s_up == "START TRANSACTION":
                s_exec = "BEGIN;"
            else:
                s_exec = self._convert_mysql_dml_to_sqlite(s)
                if s_up.startswith("CREATE INDEX") or s_up.startswith("CREATE UNIQUE INDEX"):
                    s_exec = re.sub(r"\(\(\((.*?)\)\)\)", r"((\1))", s_exec)

        if params is not None:
            s_exec = s_exec.replace("%s", "?")
            cur = self._sq_conn.execute(s_exec, tuple(params))
        else:
            cur = self._sq_conn.execute(s_exec)
        rows = cur.fetchall() or []
        return rows, cur.rowcount



def _install_emulated_drop_plan() -> None:
    """Route drop_view() on emulated connections to the recorded-name plan the emulation understands.

    drop_view() resolves objects and dependents from pg_catalog /
    information_schema, which this SQLite-backed emulation does not have. For
    TranspiledConnectionAdapter connections only, drop the recorded objects
    by their unqualified names (emulation, not evidence: the native drop is
    covered by test_drop_view.py on every engine).
    """
    from matview.sql_frontend import build_drop_sql
    from matview.view_drop import DropObject

    real_plan = MaterializedViewManager._drop_plan
    real_lock = MaterializedViewManager._acquire_drop_lock

    def plan(self: Any, cur: Any, resolved: str, entry: Dict[str, Any], catalog: Any, check_dependents: bool) -> Any:
        if not isinstance(self.conn, TranspiledConnectionAdapter):
            return real_plan(self, cur, resolved, entry, catalog, check_dependents)
        d = self.dialect
        steps = [DropObject("view", resolved, build_drop_sql("VIEW", resolved, dialect=d, allow_qualified=False))]
        if d == Dialect.MYSQL:
            # Shared per-table triggers: rebuilt without this view's block, as natively.
            steps += [DropObject("shared trigger", t, "") for t in entry["trigger_names"]]
        elif d != Dialect.POSTGRES:
            steps += [
                DropObject("trigger", t, build_drop_sql("TRIGGER", t, dialect=d, allow_qualified=False))
                for t in entry["trigger_names"]
            ]
        for fn in entry["function_names"]:
            sig = fn if "(" in fn else fn + "()"
            steps.append(DropObject("function", sig, f"DROP FUNCTION IF EXISTS {sig} CASCADE;"))
        steps += [
            DropObject("table", t, build_drop_sql("TABLE", t, dialect=d, allow_qualified=False))
            for t in [entry["backing_table"], *entry["aux_tables"]]
        ]
        return [*steps, DropObject("catalog entry", resolved, "")]

    def lock(self: Any, cur: Any) -> bool:
        if isinstance(self.conn, TranspiledConnectionAdapter):
            return False  # one emulated session
        return real_lock(self, cur)

    setattr(MaterializedViewManager, "_drop_plan", plan)
    setattr(MaterializedViewManager, "_acquire_drop_lock", lock)


_install_emulated_drop_plan()

def _sqlite_compat_engine() -> str:
    return os.environ.get("SQLITE_COMPAT_ENGINE", "").strip().lower()


def _engine_has_no_variance_aggregate(dialect: Dialect) -> bool:
    """libSQL cannot register the VAR_POP UDF the other SQLite engines use as
    the live reference, so a VAR_POP view has no live view to compare with."""
    return dialect == Dialect.SQLITE and _sqlite_compat_engine() == "libsql"


class NoLiveView:
    """Named differential exclusion: the view has no live view on this engine,
    so there is nothing to compare its contents with."""

    def __init__(self, view_name: str, reason: str) -> None:
        self.view_name = view_name
        self.reason = reason


NO_LIVE_STATISTICAL_AGGREGATE = (
    "libSQL has no native statistical aggregate: no live view exists to compare against"
)
_STATISTICAL_CALL_RE = re.compile(r"(?i)\b(?:VAR_POP|VAR_SAMP|VARIANCE|STDDEV_POP|STDDEV_SAMP|STDDEV|STD)\s*\(")
# Views excluded from the differential by NoLiveView, with their reason
# (printed when first seen and asserted by the oracle tests).
NO_LIVE_VIEW_EXCLUSIONS: Dict[str, str] = {}


def _live_reference_select(plan: Any, raw_select_sql: str, dialect: Dialect) -> Any:
    """Reference query for ``plan``: the original view (rewritten only where
    the engine spells a function differently). A view with a statistical
    aggregate on libSQL, which has none (and cannot register the UDF the other
    SQLite engines use), has no live view at all: it is excluded from the
    differential by name (NoLiveView, NO_LIVE_STATISTICAL_AGGREGATE); its
    maintenance is tested against exact (Fraction) references in
    test_oracle_adversarial_boundaries.SqliteStatisticsExactReferenceTests.
    (On sqlean such views are refused at registration; see run_batch.)"""
    if _engine_has_no_variance_aggregate(dialect) and _STATISTICAL_CALL_RE.search(raw_select_sql):
        return NoLiveView(plan.view_name, NO_LIVE_STATISTICAL_AGGREGATE)
    return _rewrite_live_reference_select_for_dialect(raw_select_sql, dialect)


def _rewrite_live_reference_select_for_dialect(raw_select_sql: str, dialect: Dialect) -> str:
    if dialect == Dialect.SQLITE:
        if os.environ.get("SQLITE_COMPAT_ENGINE", "").strip().lower() not in (
            "", "sqlite3", "apsw", "sqlite3mc", "sqlcipher"
        ):
            s_sq = raw_select_sql
            # sqlean's bundled `stats` extension provides a native, numerically
            # stable VAR_POP (and STDDEV_*), so the live reference must use it.
            # The textbook E[x^2]-E[x]^2 rewrite below is only a fallback for
            # engines without one (libSQL): it cancels catastrophically for
            # large-magnitude, low-variance groups (e.g. values ~1e6 with
            # variance ~0.015 evaluate to 2**-6), which made the reference, not
            # the MV, wrong in s1_avg_native_types on sqlean.
            if os.environ.get("SQLITE_COMPAT_ENGINE", "").strip().lower() == "sqlean":
                var_pop_pattern = None
            else:
                var_pop_pattern = r"\bVAR_POP\s*\(\s*([^()]+?)\s*\)"
            s_sq = s_sq if var_pop_pattern is None else re.sub(
                var_pop_pattern,
                lambda m: (
                    f"(CASE WHEN COUNT({m.group(1)}) < 1 THEN NULL "
                    f"WHEN ((1.0 * SUM(1.0 * ({m.group(1)}) * ({m.group(1)})) - ((1.0 * SUM(1.0 * ({m.group(1)}))) * (1.0 * SUM(1.0 * ({m.group(1)})))) / COUNT({m.group(1)})) / COUNT({m.group(1)})) < 0.0 THEN 0.0 "
                    f"ELSE ((1.0 * SUM(1.0 * ({m.group(1)}) * ({m.group(1)})) - ((1.0 * SUM(1.0 * ({m.group(1)}))) * (1.0 * SUM(1.0 * ({m.group(1)})))) / COUNT({m.group(1)})) / COUNT({m.group(1)})) END)"
                ),
                s_sq,
                flags=re.IGNORECASE,
            )
            s_sq = re.sub(
                r"\bBIT_AND\s*\(\s*([^()]+?)\s*\)",
                lambda m: "(" + " | ".join(f"MIN(({m.group(1)}) & {1 << b})" for b in range(32)) + ")",
                s_sq,
                flags=re.IGNORECASE,
            )
            s_sq = re.sub(
                r"\bBIT_OR\s*\(\s*([^()]+?)\s*\)",
                lambda m: "(" + " | ".join(f"MAX(({m.group(1)}) & {1 << b})" for b in range(32)) + ")",
                s_sq,
                flags=re.IGNORECASE,
            )
            s_sq = re.sub(
                r"\bBIT_XOR\s*\(\s*([^()]+?)\s*\)",
                lambda m: "(" + " | ".join(f"((SUM((({m.group(1)}) >> {b}) & 1) & 1) << {b})" for b in range(32)) + ")",
                s_sq,
                flags=re.IGNORECASE,
            )
            return s_sq
        return raw_select_sql
    # TOTAL is SQLite-only; its emulation contract on PostgreSQL/MySQL is
    # SQLite's: a floating-point sum that is 0.0 for no input. The reference
    # therefore returns the engine's DOUBLE, not the exact SUM type.
    double = "DOUBLE PRECISION" if dialect == Dialect.POSTGRES else "DOUBLE"
    s = re.sub(
        r"\bTOTAL\s*\(\s*DISTINCT\s+((?:[^()]|\([^()]*\))+)\)",
        rf"CAST(COALESCE(1.0 * SUM(DISTINCT \1), 0.0) AS {double})",
        raw_select_sql,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        r"\bTOTAL\s*\(\s*((?:[^()]|\([^()]*\))+)\)",
        rf"CAST(COALESCE(1.0 * SUM(\1), 0.0) AS {double})",
        s,
        flags=re.IGNORECASE,
    )
    if dialect == Dialect.MYSQL:
        s = re.sub(
            r"\b(LAG|LEAD)\s*\(\s*([^,()]+?)\s*,\s*([^,()]+?)\s*,\s*([^,()]+?)\s*\)\s+OVER\s*\(([^()]*)\)",
            r"COALESCE(\1(\2, \3) OVER (\5), \4)",
            s,
            flags=re.IGNORECASE,
        )
        m_foj = re.match(
            r'^SELECT\s+(.*?)\s+FROM\s+([A-Za-z0-9_."`\[\]]+(?:\s+(?:AS\s+)?[A-Za-z0-9_"`\[\]]+)?)\s+FULL\s+(?:OUTER\s+)?JOIN\s+([A-Za-z0-9_."`\[\]]+(?:\s+(?:AS\s+)?[A-Za-z0-9_"`\[\]]+)?)\s+ON\s+(([A-Za-z0-9_."`\[\]]+)\s*=\s*[A-Za-z0-9_."`\[\]]+)$',
            s.strip().rstrip(";"),
            flags=re.IGNORECASE | re.DOTALL,
        )
        if m_foj:
            sel_p, t1_p, t2_p, on_p, lhs_col = (
                m_foj.group(1),
                m_foj.group(2),
                m_foj.group(3),
                m_foj.group(4),
                m_foj.group(5),
            )
            s = (
                f"SELECT {sel_p} FROM {t1_p} LEFT JOIN {t2_p} ON {on_p} "
                f"UNION ALL "
                f"SELECT {sel_p} FROM {t1_p} RIGHT JOIN {t2_p} ON {on_p} WHERE {lhs_col} IS NULL"
            )
    return s


def _adapt_suite_schema_for_dialect(schema_sql: str, dialect: Dialect) -> str:
    if dialect == Dialect.POSTGRES:
        return re.sub(r"\bREAL\b", "DOUBLE PRECISION", schema_sql)
    if dialect == Dialect.MYSQL:
        s = re.sub(r"\bTEXT\b", "VARCHAR(191)", schema_sql)
        s = re.sub(r"\bREAL\b", "DOUBLE PRECISION", s)
        return s
    return schema_sql


def _adapt_view_ddl_for_dialect(v_ddl: str, dialect: Dialect) -> str:
    if "WITH RECURSIVE tree(id, path, team, depth) AS (SELECT id, label, team, 1" in v_ddl:
        if dialect == Dialect.MYSQL:
            return v_ddl.replace(
                "SELECT id, label, team, 1",
                "SELECT id, CAST(label AS CHAR(191)), team, 1",
            )
        if dialect == Dialect.POSTGRES:
            return v_ddl.replace(
                "SELECT id, label, team, 1",
                "SELECT id, CAST(label AS TEXT), team, 1",
            )
    return v_ddl


def _adapt_mutation_for_dialect(m_sql: str, dialect: Dialect) -> str:
    if dialect == Dialect.MYSQL:
        s_up = m_sql.strip().upper().rstrip(";").strip()
        if s_up == "BEGIN":
            return "START TRANSACTION;"
        if "ON CONFLICT (id) DO UPDATE SET" in m_sql:
            if "INSERT INTO sales" in m_sql:
                return (
                    "INSERT INTO sales VALUES (1, 'NA', 'hw', 150.0, 4, 3.0, 1) "
                    "ON DUPLICATE KEY UPDATE region = VALUES(region), amount = sales.amount + VALUES(amount), qty = VALUES(qty);"
                )
            if "INSERT INTO invoices" in m_sql:
                return (
                    "INSERT INTO invoices VALUES (102, 20, 'cloud', 450.0, 6, 15.0, 1), (109, 30, 'sw', 220.0, 2, 0.0, 1) "
                    "ON DUPLICATE KEY UPDATE subtotal = invoices.subtotal + VALUES(subtotal), qty = VALUES(qty), discount = VALUES(discount), settled = VALUES(settled);"
                )
            if "INSERT INTO merchants" in m_sql:
                return (
                    "INSERT INTO merchants VALUES (20, 2, 'BetaLLC_EU', 'platinum', 1), (50, 3, 'DeltaJP', 'gold', 1) "
                    "ON DUPLICATE KEY UPDATE region_id = VALUES(region_id), mname = VALUES(mname), tier = VALUES(tier);"
                )
    return m_sql


def _compile_plan_for_test(
    schema_source: Any, view_ddl: str, **compile_options: Any
) -> Tuple[MaterializedViewPlan, bool, Tuple[str, ...]]:
    """Exercise default limitation enforcement before any best-effort test override.

    Returns (plan, used_override, limitation_codes). An unsupported plan is only
    executed after the default compiler rejects it and the explicit override emits
    the corresponding warning.
    """
    options = dict(compile_options)
    options.pop("ignore_limitations", None)
    try:
        with warnings.catch_warnings(record=True) as emitted:
            warnings.simplefilter("always", EngineLimitationWarning)
            plan = generate_materialized_view(
                schema_source, view_ddl, ignore_limitations=False, **options
            )
        unexpected = [
            warning for warning in emitted
            if issubclass(warning.category, EngineLimitationWarning)
        ]
        if unexpected:
            raise AssertionError(
                "Default compilation emitted EngineLimitationWarning: "
                + "; ".join(str(w.message) for w in unexpected)
            )
        if plan.limitations:
            raise AssertionError(
                "Default compilation returned a plan with limitations instead of rejecting it: "
                + ", ".join(lim.code for lim in plan.limitations)
            )
        return plan, False, ()
    except EngineLimitationError as default_error:
        expected_codes = {lim.code for lim in default_error.limitations}
        if not expected_codes or "" in expected_codes:
            raise AssertionError(
                "EngineLimitationError must expose non-empty, identifiable limitations"
            ) from default_error

        per_code = sorted(expected_codes & set(PER_CODE_OPT_IN_LIMITATIONS))
        if per_code:
            # The global override alone must not satisfy per-code limitations.
            try:
                generate_materialized_view(
                    schema_source, view_ddl, ignore_limitations=True, **options
                )
            except EngineLimitationError as global_error:
                if {lim.code for lim in global_error.limitations} != set(per_code):
                    raise AssertionError(
                        f"ignore_limitations alone refused {sorted(lim.code for lim in global_error.limitations)}, "
                        f"expected exactly the per-code limitations {per_code}"
                    ) from global_error
            else:
                raise AssertionError(
                    f"ignore_limitations alone satisfied per-code limitations {per_code}"
                )
        with warnings.catch_warnings(record=True) as emitted:
            warnings.simplefilter("always", EngineLimitationWarning)
            try:
                plan = generate_materialized_view(
                    schema_source, view_ddl, ignore_limitations=True,
                    accept_limitations=per_code, **options
                )
            except UnsupportedMaterializedViewError as refusal:
                # Documented, non-bypassable MariaDB statistics refusal of the
                # exact full refresh (fixed-decimal VAR/STDDEV results cannot
                # be reproduced from a stored double): the relaxed incremental
                # mode is the maintenance this view is offered, as before the
                # refresh default. Anything else propagates.
                float_default = getattr(getattr(refusal, "diagnostic", None), "code", "") == "FLOAT_PLAN_DEPENDENT_REFUSED"
                if "on MariaDB" not in str(refusal) and "table instances" not in str(refusal) and not float_default:
                    raise
                del emitted[:]
                plan = generate_materialized_view(
                    schema_source, view_ddl, ignore_limitations=True,
                    accept_limitations=sorted(set(per_code) | set(FLOAT_OPT_IN)), **options
                )
                expected_codes = set(expected_codes) | (
                    {lim.code for lim in plan.limitations} & set(FLOAT_OPT_IN)
                )
        limitation_warnings = [
            warning for warning in emitted
            if issubclass(warning.category, EngineLimitationWarning)
        ]
        if len(limitation_warnings) != 1:
            raise AssertionError(
                f"Expected exactly one EngineLimitationWarning for {sorted(expected_codes)}, "
                f"got {len(limitation_warnings)}"
            )
        plan_codes = {lim.code for lim in plan.limitations}
        if not expected_codes.issubset(plan_codes):
            raise AssertionError(
                f"Override plan limitations {sorted(plan_codes)} do not include "
                f"default rejection codes {sorted(expected_codes)}"
            )
        warning_text = "\n".join(str(w.message) for w in limitation_warnings)
        missing_warning_codes = expected_codes - {
            code for code in expected_codes if f"[{code}]" in warning_text
        }
        if missing_warning_codes:
            raise AssertionError(
                "Override warning omitted limitation codes: "
                + ", ".join(sorted(missing_warning_codes))
            )
        if "FLOAT_REASSOCIATION_ALLOWED" in expected_codes:
            if "BEST-EFFORT" not in warning_text:
                raise AssertionError("Opt-in warning does not state the best-effort contract")
            _ORDER_SENSITIVE_OPT_IN_VIEWS.add(plan.view_name.lower())
        return plan, True, tuple(sorted(expected_codes))
    except UnsupportedMaterializedViewError as refusal:
        # Order-sensitive floating-point aggregates are refused by default (their
        # live result is plan-dependent: FLOAT_PLAN_DEPENDENT_REFUSED), and
        # MySQL/MariaDB also refuse a floating-point sum over a multi-table query
        # under the refresh opt-in; the reassociation opt-in is the maintenance
        # the differential runs (its float columns are excluded by name).
        diag = getattr(refusal, "diagnostic", None)
        if diag is not None and diag.code == "FLOAT_PLAN_DEPENDENT_REFUSED":
            try:
                generate_materialized_view(schema_source, view_ddl, ignore_limitations=True, **options)
            except UnsupportedMaterializedViewError:
                pass
            else:
                raise AssertionError("ignore_limitations alone lifted the plan-dependent float refusal") from refusal
            if not any(r.get("kind") == "accept_limitation" for r in diag.remedies):
                raise AssertionError("the float refusal names no opt-in remedy") from refusal
        elif "table instances" not in str(refusal):
            raise
        with warnings.catch_warnings(record=True) as emitted:
            warnings.simplefilter("always", EngineLimitationWarning)
            plan = generate_materialized_view(
                schema_source, view_ddl, ignore_limitations=True,
                accept_limitations=sorted(FLOAT_OPT_IN), **options
            )
        relaxed_codes = {lim.code for lim in plan.limitations} & set(FLOAT_OPT_IN)
        if "FLOAT_REASSOCIATION_ALLOWED" not in relaxed_codes:
            raise AssertionError(f"relaxed plan lacks FLOAT_REASSOCIATION_ALLOWED: {sorted(relaxed_codes)}") from refusal
        if options.get("dialect") not in (Dialect.SQLITE, "sqlite"):
            # SQLite keeps master's native group recompute and has no
            # auto-analyze: its opted-in views stay compared exactly.
            _ORDER_SENSITIVE_OPT_IN_VIEWS.add(plan.view_name.lower())
        return plan, True, tuple(sorted(relaxed_codes))


def _is_expected_fuzz_refusal(
    refusal: UnsupportedMaterializedViewError,
    view_name: str,
    refused_items: Optional[Sequence[str]],
    engine_version: Any,
) -> bool:
    """True only for the one known false refusal the fuzzer tolerates (TODO.md).

    MySQL cannot type a set-operation derived table's column that is an expression
    in a branch. ``refused_items`` is what the generator declared for a view it
    built that way (None for every other view). The default compile must have
    refused with FLOAT_PLAN_DEPENDENT_REFUSED, and the opted-in compile must
    refuse for exactly those items and that reason: anything else fails the run.
    """
    if refused_items is None or not engine_version.is_mysql:
        return False
    default_diagnostic = getattr(refusal.__context__, "diagnostic", None)
    reasons = "; ".join(
        f"{item}: column v of a set-operation derived table is an expression in a branch"
        for item in refused_items
    )
    message = str(refusal)
    return (
        type(refusal) is UnsupportedMaterializedViewError
        and getattr(default_diagnostic, "code", None) == "FLOAT_PLAN_DEPENDENT_REFUSED"
        and message.startswith(f"View '{view_name}' needs the full refresh (floating-point aggregates)")
        and f"cannot be proven from declared base-table columns for: {reasons}. " in message
    )


# Views installed together on one live MySQL/MariaDB database (run_batch and
# the 50-view battery): their offline scripts' per-view triggers make
# per-statement trigger memory grow with the square of the views on a table
# (see the comment in _run_unified_50_view_battery).
_MYSQL_VIEWS_PER_TABLE = 16


def _run_unified_50_view_battery(
    conn: Any,
    cur: Any,
    dialect: Dialect,
    *,
    inc_mode: bool = False,
    label: str = "",
    reset_sql: Optional[str] = None,
    views: Optional[slice] = None,
) -> Tuple[int, int]:
    """
    Single unified runner for the 50-view x 35-state verification battery across
    SQLite, PostgreSQL, and MySQL (used identically for both in-memory transpiled
    runs and live external database servers). `views` selects the views
    installed together on one fresh copy of the schema; by default MySQL runs
    every view in chunks of `_MYSQL_VIEWS_PER_TABLE` (each after `reset_sql`),
    the others all at once.
    """
    schema, view_specs = _get_live_engine_50_view_battery(dialect)
    if views is None and dialect == Dialect.MYSQL and reset_sql:
        # The battery installs each view's offline script, whose triggers are
        # per view (the manager shares them per table, see
        # matview/mysql_shared_triggers.py). MySQL and MariaDB hold every
        # trigger of a table parsed once per open TABLE instance, and a
        # statement opens one instance per trigger that reads the table, so
        # all 50 views on `orders` cost O(50^2) parsed trigger bodies per DML
        # statement (MariaDB 11.8: 0.1 GB -> 5.6 GB RSS, which got the server
        # OOM-killed later in the 7 GB CI job; measured on this suite 2 after
        # the sharing, MySQL 8.4 peak 1.9 / 3.7 / 6.3 GiB at 16 / 25 / 34 views
        # per database, identical to before). Every view still sees every DML
        # step, on a fresh schema per chunk.
        totals = (0, 0)
        for start in range(0, len(view_specs), _MYSQL_VIEWS_PER_TABLE):
            v_cnt, c_cnt = _run_unified_50_view_battery(
                conn, cur, dialect, inc_mode=inc_mode, label=label, reset_sql=reset_sql,
                views=slice(start, start + _MYSQL_VIEWS_PER_TABLE),
            )
            totals = (totals[0] + v_cnt, totals[1] + c_cnt)
        return totals
    if views is not None:
        view_specs = view_specs[views]
    if reset_sql:
        for r_st in [st.strip() for st in reset_sql.split(";") if st.strip()]:
            cur.execute(r_st + ";")
    for s in [st.strip() for st in schema.split(";") if st.strip()]:
        cur.execute(s + ";")

    t_val = "TRUE" if dialect == Dialect.POSTGRES else "1"
    f_val = "FALSE" if dialect == Dialect.POSTGRES else "0"
    cur.execute("INSERT INTO warehouses VALUES (1, 'WH_US', 'US'), (2, 'WH_EU', 'EU'), (3, 'WH_GLOBAL', NULL);")
    cur.execute("INSERT INTO customers VALUES (1, 1, 'Alice', 'NA'), (2, 2, 'Bob', 'VIP'), (3, 2, 'Cara', 'EU'), (4, NULL, 'Dan', 'APAC');")
    cur.execute(
        "INSERT INTO orders VALUES "
        f"(1, 1, 'NA', 'hw', 10.0, 2, 3, {t_val}, 'settled'),"
        f"(2, 1, 'NA', 'sw', 20.0, 4, 5, {f_val}, 'settled'),"
        f"(3, 2, 'EU', 'hw', 15.0, 1, 7, {t_val}, 'pending'),"
        f"(4, 2, 'EU', 'hw', 30.0, 3, 6, {t_val}, 'settled'),"
        f"(5, 3, NULL, 'sw', 50.0, 5, 1, {f_val}, 'settled');"
    )
    cur.execute("INSERT INTO order_tags VALUES (1, 'urgent', 2), (1, 'fragile', 5), (2, 'urgent', 3), (4, 'bulk', 10);")

    # Offline-schema plans still need the live server's subdialect/version:
    # a MariaDB compatibility run must not accidentally generate MySQL-8-only
    # system-variable references just because the requested SQL dialect is MYSQL.
    live_engine_version = None
    if dialect == Dialect.MYSQL:
        detected = detect_engine_version(conn)
        if detected.dialect == Dialect.MYSQL:
            live_engine_version = detected

    plans = []
    views_installed = 0
    checks_run = 0
    supported_views = 0
    limitation_override_views = 0
    for v_idx, (v_name, v_sel) in enumerate(view_specs):
        schema_source: Any = conn if (v_idx % 2 == 1) else schema
        compile_options: Dict[str, Any] = {
            "dialect": dialect,
            "incremental_backfill": inc_mode,
            "batch_size": 2,
        }
        if live_engine_version is not None:
            compile_options["engine_version"] = live_engine_version
        p, used_override, limitation_codes = _compile_plan_for_test(
            schema_source,
            f"CREATE VIEW {v_name} AS {v_sel};",
            **compile_options,
        )
        if used_override:
            limitation_override_views += 1
            print(f"  [BEST-EFFORT] {v_name}: {', '.join(limitation_codes)}")
        else:
            supported_views += 1
        for stmt in p.all_statements():
            cur.execute(stmt)
        live_sel = _live_reference_select(p, v_sel, dialect)
        plans.append((p, live_sel))
        views_installed += 1
        _verify_external_db_mv(cur, p.view_name, live_sel, f"{label}:inc={inc_mode}:{v_name}:init")
        checks_run += 1

    ro_raised = False
    try:
        cur.execute(f"DELETE FROM {plans[0][0].view_name};")
    except Exception:
        ro_raised = True
    assert ro_raised, f"Expected {label} read-only view to block direct DELETE on MV"

    steps = _get_complex_dml_and_tx_steps(dialect)
    for step_lbl, m_sql in steps:
        cur.execute(m_sql)
        for p, live_sel in plans:
            _verify_external_db_mv(cur, p.view_name, live_sel, f"{label}:inc={inc_mode}:{p.logical_view_name}:{step_lbl}")
            checks_run += 1

    for p, _ in reversed(plans):
        for drop_st in p.drop_statements():
            cur.execute(drop_st)

    print(
        f"  [PLAN CLASSIFICATION] {label}: supported={supported_views}, "
        f"best_effort_override={limitation_override_views}"
    )
    return views_installed, checks_run


def run_live_postgres_tests_if_available(dsn: str) -> None:
    """Runs comprehensive 50-view x 2-mode (full, incremental) + manager tests against a real PostgreSQL instance."""
    conn = _open_live_postgres_connection(dsn)
    if conn is None:
        print("Skipping live PostgreSQL test: psycopg2/psycopg not installed.")
        return
    cur = conn.cursor()
    total_views = 0
    total_checks = 0
    reset_sql = "DROP SCHEMA public CASCADE; CREATE SCHEMA public;"
    for inc_mode in (False, True):
        v_cnt, c_cnt = _run_unified_50_view_battery(
            conn, cur, Dialect.POSTGRES, inc_mode=inc_mode, label="live_pg", reset_sql=reset_sql
        )
        total_views += v_cnt
        total_checks += c_cnt
    total_checks += _run_live_manager_lifecycle_check(conn, cur, Dialect.POSTGRES)
    conn.close()
    print(f"LIVE PostgreSQL server test PASSED ({total_views} views installed, {total_checks} live assertions)!")


def run_live_mysql_tests_if_available(dsn: str) -> None:
    """Runs comprehensive 50-view x 2-mode (full, incremental) + manager tests against a real MySQL/MariaDB/Percona instance."""
    conn, target_db = _open_live_mysql_connection(dsn)
    if conn is None:
        print("Skipping live MySQL test: pymysql not installed.")
        return
    cur = conn.cursor()
    total_views = 0
    total_checks = 0
    reset_sql = (
        f"DROP DATABASE IF EXISTS `{target_db}`; "
        f"CREATE DATABASE `{target_db}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci; "
        f"USE `{target_db}`; "
        "SET NAMES utf8mb4 COLLATE utf8mb4_unicode_ci; "
        "SET SESSION collation_connection = @@collation_database;"
    )
    for inc_mode in (False, True):
        v_cnt, c_cnt = _run_unified_50_view_battery(
            conn, cur, Dialect.MYSQL, inc_mode=inc_mode, label="live_mysql", reset_sql=reset_sql
        )
        total_views += v_cnt
        total_checks += c_cnt
    total_checks += _run_live_manager_lifecycle_check(conn, cur, Dialect.MYSQL)
    conn.close()
    print(f"LIVE MySQL server test PASSED ({total_views} views installed, {total_checks} live assertions)!")


def run_live_sqlite_compat_tests_if_available(engine_spec: str) -> None:
    """
    Runs comprehensive 50-view x 2-mode (full, incremental) + manager lifecycle live integration
    tests against SQLite-compatible database engines (`apsw`, `sqlite3mc`, `sqlcipher`, `sqlean`, `libsql`).
    """
    eng = engine_spec.strip().lower()
    total_views = 0
    total_checks = 0
    for inc_mode in (False, True):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = os.path.join(tmpdir, f"compat_{eng}_{int(inc_mode)}.db")
            conn = _open_sqlite_compat_connection(eng, db_file)
            cur = conn.cursor()
            try:
                v_cnt, c_cnt = _run_unified_50_view_battery(
                    conn, cur, Dialect.SQLITE, inc_mode=inc_mode, label=f"live_{eng}"
                )
                total_views += v_cnt
                total_checks += c_cnt
                if inc_mode:
                    total_checks += _run_live_manager_lifecycle_check(conn, cur, Dialect.SQLITE)
            finally:
                conn.close()
    print(f"LIVE SQLite-compatible engine ({eng}) test PASSED ({total_views} views installed, {total_checks} live assertions)!")


import sys
import time
import unittest


class MVTestRunner:
    def __init__(self, *, honor_emulated_skip: bool = False) -> None:
        self.total_views: int = 0
        self.total_assertions: int = 0
        self.supported_plans: int = 0
        self.limitation_override_plans: int = 0
        self.sqlean_statistics_refusals: int = 0
        self.expected_fuzz_refusals: int = 0
        self.pg_dsn: Optional[str] = os.environ.get("POSTGRES_DSN")
        self.mysql_dsn: Optional[str] = os.environ.get("MYSQL_DSN")
        self.sqlite_compat_engine: Optional[str] = os.environ.get("SQLITE_COMPAT_ENGINE")
        if self.pg_dsn:
            self.default_dialect = Dialect.POSTGRES
        elif self.mysql_dsn:
            self.default_dialect = Dialect.MYSQL
        else:
            self.default_dialect = Dialect.SQLITE
        # MATVIEW_EMULATED_BACKENDS=skip (CI live-engine jobs only): skip every
        # Suite 1-13 batch whose dialect has no live backend in this process, i.e. the
        # in-memory SQLite and transpiled PostgreSQL/MySQL executions. Those
        # are engine-independent emulation (not native coverage) and run
        # unchanged in the SQLite jobs, which leave this unset. Generation is
        # not skipped, so fuzz seeds and scenario streams stay identical.
        # Only the suite runner of _run_all_tests (and tests marked `engine_independent`)
        # honours it: the unittest classes build their own runners and assert batch
        # counts across all dialects.
        mode = os.environ.get("MATVIEW_EMULATED_BACKENDS", "run").strip().lower()
        if mode not in ("run", "skip"):
            raise ValueError(f"MATVIEW_EMULATED_BACKENDS must be 'run' or 'skip', not {mode!r}")
        self.skip_emulated_backends: bool = honor_emulated_skip and mode == "skip"
        self.skipped_emulated_batches: int = 0
        if self.skip_emulated_backends and not (self.pg_dsn or self.mysql_dsn or self.sqlite_compat_engine):
            raise ValueError(
                "MATVIEW_EMULATED_BACKENDS=skip requires a live backend (POSTGRES_DSN, MYSQL_DSN "
                "or SQLITE_COMPAT_ENGINE); without one it would skip every batch"
            )

    def has_live_backend(self, dialect: Dialect) -> bool:
        if dialect == Dialect.POSTGRES:
            return bool(self.pg_dsn)
        if dialect == Dialect.MYSQL:
            return bool(self.mysql_dsn)
        return dialect == Dialect.SQLITE and bool(self.sqlite_compat_engine)

    def skips_emulated(self, dialect: Dialect, what: str) -> bool:
        """True (and reports it) when `what` would run on an emulated backend that this job skips."""
        if not self.skip_emulated_backends or self.has_live_backend(dialect):
            return False
        self.skipped_emulated_batches += 1
        print(f"  [SKIP] {what} [emulated {dialect.value.upper()}]: MATVIEW_EMULATED_BACKENDS=skip (runs in the SQLite jobs)")
        return True

    def _open_backend_session(
        self, dialect: Dialect, suite_tag: str = "batch"
    ) -> Tuple[Any, Any, Optional[str], int, str, Callable[[], None]]:
        """
        Opens a unified `(conn, cur, reset_sql, chunk_size, engine_label, close_fn)` session
        for `dialect`. Every engine (live external PostgreSQL, live external MySQL/MariaDB,
        live SQLite-compatible engines, in-memory SQLite, and in-memory transpiled PostgreSQL/MySQL)
        exposes the exact same DB-API 2.0 connection/cursor interface so `run_batch` executes
        a single unified code path with zero dialect branching.
        """
        if dialect == Dialect.POSTGRES and self.pg_dsn:
            pg_conn = _open_live_postgres_connection(self.pg_dsn)
            if pg_conn is not None:
                return (
                    pg_conn,
                    pg_conn.cursor(),
                    "DROP SCHEMA public CASCADE; CREATE SCHEMA public;",
                    100,
                    "LIVE POSTGRES",
                    pg_conn.close,
                )
        if dialect == Dialect.MYSQL and self.mysql_dsn:
            my_conn, target_db = _open_live_mysql_connection(self.mysql_dsn)
            if my_conn is not None:
                reset_sql = (
                    f"DROP DATABASE IF EXISTS `{target_db}`; "
                    f"CREATE DATABASE `{target_db}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci; "
                    f"USE `{target_db}`; "
                    "SET NAMES utf8mb4 COLLATE utf8mb4_unicode_ci; "
                    "SET SESSION collation_connection = @@collation_database;"
                )
                # 16 views per database at a time: the battery installs offline
                # scripts with per-view triggers (see _run_unified_50_view_battery).
                return (
                    my_conn,
                    my_conn.cursor(),
                    reset_sql,
                    _MYSQL_VIEWS_PER_TABLE,
                    "LIVE MYSQL",
                    my_conn.close,
                )
        if dialect == Dialect.SQLITE and self.sqlite_compat_engine:
            eng = self.sqlite_compat_engine.strip().lower()
            tmpdir = tempfile.TemporaryDirectory()
            db_file = os.path.join(tmpdir.name, f"{suite_tag}.db")
            compat_conn = _open_sqlite_compat_connection(eng, db_file)

            def _close_compat() -> None:
                try:
                    compat_conn.close()
                finally:
                    tmpdir.cleanup()

            return compat_conn, compat_conn.cursor(), None, 500, f"LIVE {eng.upper()}", _close_compat

        if dialect == Dialect.SQLITE:
            sq_conn = _open_sqlite_compat_connection("sqlite3", ":memory:")
            return sq_conn, sq_conn.cursor(), None, 500, "SQLITE", sq_conn.close
        else:
            tr_conn = TranspiledConnectionAdapter(dialect)
            return (
                tr_conn,
                tr_conn.cursor(),
                "DROP SCHEMA public CASCADE;",
                500,
                f"TRANSPILED {dialect.value.upper()}",
                tr_conn.close,
            )

    @staticmethod
    def _reset_sqlite_schema(cur: Any) -> None:
        """Drop user schema objects between oversized SQLite view batches."""
        cur.execute("PRAGMA foreign_keys = OFF;")
        cur.execute(
            "SELECT type, name FROM sqlite_master "
            "WHERE type IN ('trigger', 'view', 'table') "
            "AND name NOT LIKE 'sqlite_%';"
        )
        objects = cur.fetchall()
        for object_type in ("trigger", "view", "table"):
            for row in objects:
                if str(row[0]).lower() != object_type:
                    continue
                name = str(row[1]).replace('"', '""')
                cur.execute(f'DROP {object_type.upper()} IF EXISTS "{name}";')
        cur.execute("PRAGMA foreign_keys = ON;")

    def run_batch(
        self,
        suite_name: str,
        schema_sql: str,
        views: Sequence[Tuple[str, str]],
        seed_sqls: Sequence[str],
        mutations: Sequence[Tuple[str, str]],
        *,
        dialect: Optional[Dialect] = None,
        incremental_backfill: bool = False,
        batch_size: int = 1000,
        sqlite_strict_backing: bool = False,
        expected_refusals: Optional[Mapping[str, Sequence[str]]] = None,
    ) -> None:
        eff_dialect = dialect if dialect is not None else self.default_dialect
        if self.skips_emulated(eff_dialect, suite_name):
            return
        eff_schema = _adapt_suite_schema_for_dialect(schema_sql, eff_dialect)
        eff_muts = [
            (lbl, _adapt_mutation_for_dialect(msql, eff_dialect))
            for lbl, msql in mutations
        ]
        conn, cur, reset_sql, chunk_size, engine_label, close_fn = self._open_backend_session(
            eff_dialect, suite_tag=f"suite_{abs(hash(suite_name))}"
        )
        # The SQL dialect alone cannot distinguish MySQL from MariaDB or capture
        # the server's exact version. Native engines can expose different result
        # metadata (notably MariaDB VAR/STDDEV scale), so compile every live batch
        # against the engine actually connected to. Simulated paths keep their
        # deterministic configured dialect defaults.
        engine_version = (
            detect_engine_version(conn, eff_dialect)
            if engine_label.startswith("LIVE ")
            else parse_engine_version(eff_dialect)
        )
        suite_supported = 0
        suite_overrides = 0
        suite_refused = 0
        try:
            for i in range(0, len(views), chunk_size):
                chunk = views[i : i + chunk_size]
                if reset_sql:
                    for r_st in [s.strip() for s in reset_sql.split(";") if s.strip()]:
                        cur.execute(r_st + ";")
                elif eff_dialect == Dialect.SQLITE and i > 0:
                    # SQLite batches share one connection but have no schema-reset
                    # DDL equivalent to DROP SCHEMA ... CASCADE. A new chunk must
                    # start from a clean database, just like the other dialects.
                    self._reset_sqlite_schema(cur)
                for st in [s.strip() for s in eff_schema.split(";") if s.strip()]:
                    cur.execute(st + ";")
                for s in seed_sqls:
                    cur.execute(s)
                plans_and_selects: List[Tuple[MaterializedViewPlan, str]] = []
                batch_supported = 0
                batch_overrides = 0
                for v_idx, (v_name, v_ddl) in enumerate(chunk):
                    eff_v_ddl = _adapt_view_ddl_for_dialect(v_ddl, eff_dialect)
                    schema_source: Any = conn if (v_idx % 2 == 1) else eff_schema
                    try:
                        plan, used_override, limitation_codes = _compile_plan_for_test(
                            schema_source,
                            eff_v_ddl,
                            dialect=eff_dialect,
                            engine_version=engine_version,
                            incremental_backfill=incremental_backfill,
                            batch_size=batch_size,
                            **({"sqlite_strict_backing": True} if sqlite_strict_backing else {}),
                        )
                    except UnsupportedMaterializedViewError as refusal:
                        if _is_expected_fuzz_refusal(
                            refusal, v_name, (expected_refusals or {}).get(v_name), engine_version
                        ):
                            self.expected_fuzz_refusals += 1
                            suite_refused += 1
                            print(
                                f"  [EXPECTED REFUSAL] {v_name} [{engine_label}]: FLOAT_PLAN_DEPENDENT_REFUSED, "
                                f"set-operation expression branch (false refusal, TODO.md)"
                            )
                            continue
                        if not (engine_version.sqlite_nonstandard_statistics and _STATISTICAL_CALL_RE.search(eff_v_ddl)):
                            raise
                        # The connection's own VAR_*/STDDEV_* (sqlean's stats) differ from
                        # the exact definition: refused explicitly, and not bypassable
                        # by the global override.
                        self.sqlean_statistics_refusals += 1
                        assert "this SQLite connection defines" in str(refusal), refusal
                        try:
                            generate_materialized_view(
                                schema_source, eff_v_ddl, dialect=eff_dialect,
                                engine_version=engine_version, ignore_limitations=True,
                                accept_limitations=FLOAT_OPT_IN,
                            )
                        except UnsupportedMaterializedViewError:
                            pass
                        else:
                            raise AssertionError(f"ignore_limitations bypassed the sqlean statistics refusal of {v_name}")
                        print(f"  [REFUSED] {v_name} [{engine_label}]: sqlean statistics functions")
                        continue
                    if used_override:
                        batch_overrides += 1
                        self.limitation_override_plans += 1
                        print(
                            f"  [BEST-EFFORT] {v_name} [{engine_label}]: "
                            f"{', '.join(limitation_codes)}"
                        )
                    else:
                        batch_supported += 1
                        self.supported_plans += 1
                    for stmt in plan.all_statements():
                        cur.execute(stmt)
                    v_spec = parse_view_definition(eff_v_ddl)
                    live_sel = _live_reference_select(plan, v_spec.raw_select_sql, eff_dialect)
                    plans_and_selects.append((plan, live_sel))
                    self.total_views += 1
                    _verify_external_db_mv(
                        cur, plan.view_name, live_sel, f"{suite_name}:{engine_label}:{v_name}:init"
                    )
                    self.total_assertions += 1
                # The oracle reads the base tables' declared column types; they
                # stay fixed while every mutation is DML/transaction control.
                column_types_cache: Optional[Dict[Tuple[str, ...], Dict[str, List[str]]]] = (
                    {} if all(_statement_keeps_table_definitions(m, eff_dialect) for _, m in eff_muts) else None
                )
                for step_lbl, m_sql in eff_muts:
                    cur.execute(m_sql)
                    for plan, live_sel in plans_and_selects:
                        _verify_external_db_mv(
                            cur,
                            plan.view_name,
                            live_sel,
                            f"{suite_name}:{engine_label}:{plan.logical_view_name}:{step_lbl}",
                            column_types_cache=column_types_cache,
                        )
                        self.total_assertions += 1
                suite_supported += batch_supported
                suite_overrides += batch_overrides
        finally:
            close_fn()
        print(
            f"  [PASS] {suite_name} [{engine_label}]: {len(views) - suite_refused} views x {len(mutations) + 1} states = "
            f"{(len(views) - suite_refused) * (len(mutations) + 1)} assertions "
            f"(supported={suite_supported}, best_effort_override={suite_overrides}, expected_refusals={suite_refused})"
        )


# ==============================================================================
# SUITE 1: 500 Single-Table Algebraic Aggregate Combinations
# ==============================================================================
def run_suite_1_single_table_algebraic(runner: MVTestRunner) -> None:
    schema = """
    CREATE TABLE sales (
        id INTEGER PRIMARY KEY,
        region TEXT,
        category TEXT,
        amount REAL,
        qty INTEGER,
        discount REAL,
        active INTEGER
    );
    CREATE TABLE avg_precision (
        id INTEGER PRIMARY KEY,
        grp TEXT,
        whole INTEGER,
        exact_value DECIMAL(18, 8),
        approx_value DOUBLE PRECISION
    );
    """
    seed = [
        "INSERT INTO sales VALUES (1, 'NA', 'hw', 100.0, 2, 5.0, 1);",
        "INSERT INTO sales VALUES (2, 'NA', 'sw', 200.0, 1, NULL, 1);",
        "INSERT INTO sales VALUES (3, 'EU', 'hw', 50.0, 4, 2.5, 0);",
        "INSERT INTO sales VALUES (4, NULL, 'hw', 75.0, 3, 0.0, 1);",
        "INSERT INTO sales VALUES (5, 'EU', NULL, 120.0, 2, 10.0, 1);",
        "INSERT INTO avg_precision VALUES (1, 'g1', 2, 1.12345678, 0.1);",
        "INSERT INTO avg_precision VALUES (2, 'g1', 1, 2.87654321, 0.2);",
        "INSERT INTO avg_precision VALUES (3, 'g2', 5, 1000000.12345678, 0.3);",
        "INSERT INTO avg_precision VALUES (4, 'g2', 8, 999999.87654321, 0.4);",
    ]
    mutations = [
        ("ins_batch", "INSERT INTO sales VALUES (6, 'NA', 'hw', 300.0, 5, 15.0, 1), (7, NULL, NULL, 40.0, 1, NULL, 0);"),
        ("upd_val", "UPDATE sales SET amount = amount + 25.0, qty = qty + 1 WHERE region = 'NA';"),
        ("upd_key", "UPDATE sales SET region = 'APAC', category = 'sw' WHERE id = 3;"),
        ("upd_null_to_val", "UPDATE sales SET region = 'NA', discount = 7.5 WHERE id = 4;"),
        ("del_subset", "DELETE FROM sales WHERE id IN (1, 5);"),
        ("del_group", "DELETE FROM sales WHERE region = 'APAC';"),
        ("reinsert", "INSERT INTO sales VALUES (1, 'EU', 'sw', 90.0, 3, 1.0, 1);"),
        ("tx_begin", "BEGIN;"),
        ("tx_upsert", "INSERT INTO sales VALUES (1, 'NA', 'hw', 150.0, 4, 3.0, 1) ON CONFLICT (id) DO UPDATE SET region = excluded.region, amount = sales.amount + excluded.amount, qty = excluded.qty;"),
        ("tx_sp", "SAVEPOINT sp_s1;"),
        ("tx_corr_upd", "UPDATE sales SET amount = amount * 1.5, discount = COALESCE(discount, 0.0) + 2.0 WHERE qty >= (SELECT AVG(qty) FROM (SELECT qty FROM sales WHERE active = 1) AS __sq_avg);"),
        ("tx_rb_sp", "ROLLBACK TO SAVEPOINT sp_s1;"),
        ("tx_del_subq", "DELETE FROM sales WHERE id IN (SELECT id FROM (SELECT id FROM sales WHERE active = 0) AS __sq_del);"),
        ("tx_commit", "COMMIT;"),
        ("avg_precision_insert", "INSERT INTO avg_precision VALUES (5, 'g1', 4, 1.00000009, 0.5);"),
        ("avg_precision_update", "UPDATE avg_precision SET whole = whole + 1, exact_value = exact_value + 0.00000001 WHERE id = 2;"),
        ("avg_precision_delete", "DELETE FROM avg_precision WHERE id = 3;"),
    ]

    group_patterns = [
        ("region", "region"),
        ("category", "category"),
        ("region, category", "region, category"),
        ("active", "active"),
        ("COALESCE(region, 'UNK') AS reg_clean", "COALESCE(region, 'UNK')"),
        ("CASE WHEN amount >= 100 THEN 'HIGH' ELSE 'LOW' END AS tier", "CASE WHEN amount >= 100 THEN 'HIGH' ELSE 'LOW' END"),
        ("region, active", "region, active"),
        ("category, CASE WHEN discount IS NULL THEN 0 ELSE 1 END AS has_disc", "category, CASE WHEN discount IS NULL THEN 0 ELSE 1 END"),
        ("qty % 2 AS parity", "qty % 2"),
        ("COALESCE(category, 'NONE') AS cat_clean, active", "COALESCE(category, 'NONE'), active"),
    ]

    where_patterns = [
        "",
        "WHERE active = 1",
        "WHERE amount > 60.0",
        "WHERE region IS NOT NULL",
        "WHERE discount IS NULL OR discount > 2.0",
        "WHERE qty >= 2 AND active = 1",
        "WHERE category IN ('hw', 'sw')",
        "WHERE amount BETWEEN 50.0 AND 250.0",
        "WHERE COALESCE(discount, 0.0) <= 10.0",
        "WHERE (region = 'NA' OR region = 'EU') AND qty > 0",
    ]

    agg_bundles = [
        "COUNT(*) AS c_all, SUM(amount) AS s_amt, AVG(amount) AS a_amt",
        "COUNT(discount) AS c_disc, TOTAL(amount) AS t_amt, SUM(qty) AS s_qty",
        "COUNT(*) AS c_all, SUM(amount * qty) AS gross, AVG(qty) AS a_qty",
        "SUM(CASE WHEN active = 1 THEN amount ELSE 0 END) AS active_amt, COUNT(region) AS c_reg",
        "TOTAL(discount) AS t_disc, AVG(discount) AS a_disc, COUNT(*) AS n",
    ]

    views: List[Tuple[str, str]] = []
    idx = 0
    for g_proj, g_by in group_patterns:
        for w_clause in where_patterns:
            for a_bundle in agg_bundles:
                idx += 1
                v_name = f"s1_alg_{idx:03d}"
                w_sql = f" {w_clause}" if w_clause else ""
                v_sql = f"CREATE VIEW {v_name} AS SELECT {g_proj}, {a_bundle} FROM sales{w_sql} GROUP BY {g_by};"
                views.append((v_name, v_sql))

    sqlite_compat_engine = os.environ.get("SQLITE_COMPAT_ENGINE", "").strip().lower()
    avg_native_type_view = (
        "CREATE VIEW s1_avg_native_types AS "
        "SELECT grp, SUM(whole) AS sum_integer, SUM(exact_value) AS sum_decimal, "
        "AVG(whole) AS avg_integer, AVG(exact_value) AS avg_decimal, "
        "AVG(approx_value) AS avg_approximate FROM avg_precision GROUP BY grp;"
        if sqlite_compat_engine == "libsql"
        else
        "CREATE VIEW s1_avg_native_types AS "
        "SELECT grp, SUM(whole) AS sum_integer, SUM(exact_value) AS sum_decimal, "
        "AVG(whole) AS avg_integer, AVG(exact_value) AS avg_decimal, "
        "AVG(approx_value) AS avg_approximate, VAR_POP(exact_value) AS variance_decimal, "
        "STDDEV_SAMP(exact_value) AS stddev_decimal, "
        "VAR_POP(approx_value) AS variance_approximate FROM avg_precision GROUP BY grp;"
    )
    views.append(("s1_avg_native_types", avg_native_type_view))
    runner.run_batch("Suite 1 (Single-Table Algebraic Aggregates)", schema, views, seed, mutations)


# ==============================================================================
# SUITE 2: 200 Holistic Aggregate & HAVING Combinations (MIN, MAX, HAVING)
# ==============================================================================
def run_suite_2_holistic_and_having(runner: MVTestRunner) -> None:
    schema = """
    CREATE TABLE bids (
        id INTEGER PRIMARY KEY,
        auction_id INTEGER,
        bidder TEXT,
        price REAL,
        score INTEGER,
        valid INTEGER
    );
    """
    seed = [
        "INSERT INTO bids VALUES (1, 10, 'alice', 50.0, 8, 1);",
        "INSERT INTO bids VALUES (2, 10, 'bob', 75.0, 9, 1);",
        "INSERT INTO bids VALUES (3, 10, 'cara', 60.0, 7, 0);",
        "INSERT INTO bids VALUES (4, 20, 'alice', 120.0, 10, 1);",
        "INSERT INTO bids VALUES (5, 20, 'dan', 120.0, 6, 1);",
        "INSERT INTO bids VALUES (6, NULL, 'eve', 30.0, 5, 1);",
    ]
    mutations = [
        # Delete the current MAX in auction 10 (bob=75.0) -> MAX must fall back to 60.0 or 50.0!
        ("del_max_holder", "DELETE FROM bids WHERE id = 2;"),
        # Delete one of tied MAX holders in auction 20 (id=4, price=120) -> MAX stays 120.0!
        ("del_tied_max", "DELETE FROM bids WHERE id = 4;"),
        # Delete remaining MAX holder in auction 20 -> group disappears or drops!
        ("upd_lower_max", "UPDATE bids SET price = 40.0, score = 3 WHERE id = 5;"),
        ("ins_new_extrema", "INSERT INTO bids VALUES (7, 10, 'frank', 200.0, 1, 1), (8, 30, 'grace', 15.0, 4, 1);"),
        ("upd_group_move", "UPDATE bids SET auction_id = 30, price = 10.0 WHERE id = 1;"),
        ("del_all_a10", "DELETE FROM bids WHERE auction_id = 10;"),
        ("tx_begin", "BEGIN;"),
        ("tx_ins_extrema", "INSERT INTO bids VALUES (9, 20, 'heidi', 500.0, 10, 1), (10, 20, 'ivan', 5.0, 1, 1);"),
        ("tx_sp", "SAVEPOINT sp_bids;"),
        ("tx_del_extrema", "DELETE FROM bids WHERE id IN (9, 10);"),
        ("tx_rb_sp", "ROLLBACK TO SAVEPOINT sp_bids;"),
        ("tx_upd_extrema", "UPDATE bids SET price = 250.0 WHERE id = 9;"),
        ("tx_commit", "COMMIT;"),
    ]

    group_opts = [
        ("auction_id", "auction_id"),
        ("bidder", "bidder"),
        ("valid", "valid"),
        ("auction_id, valid", "auction_id, valid"),
        ("COALESCE(auction_id, -1) AS aid", "COALESCE(auction_id, -1)"),
    ]
    where_opts = [
        "",
        "WHERE valid = 1",
        "WHERE price >= 30.0",
        "WHERE auction_id IS NOT NULL",
        "WHERE score >= 5",
    ]
    agg_having_opts = [
        ("COUNT(*) AS cnt, MIN(price) AS min_p, MAX(price) AS max_p, SUM(price) AS sum_p", ""),
        ("COUNT(*) AS cnt, MIN(score) AS min_s, MAX(score) AS max_s, AVG(price) AS avg_p", ""),
        ("COUNT(*) AS cnt, MIN(price) AS min_p, MAX(price) AS max_p", "HAVING COUNT(*) >= 2"),
        ("COUNT(*) AS cnt, SUM(price) AS sum_p, MAX(price) AS max_p", "HAVING SUM(price) > 60.0"),
        ("COUNT(*) AS cnt, MIN(price) AS min_p, MAX(score) AS max_s", "HAVING MAX(score) >= 7"),
        ("SUM(score) AS sum_s, AVG(score) AS avg_s, COUNT(*) AS cnt", "HAVING COUNT(*) >= 1 AND SUM(score) >= 6"),
        ("MIN(price) AS min_p, MAX(price) AS max_p, TOTAL(price) AS tot_p", "HAVING MIN(price) <= 100.0"),
        ("COUNT(auction_id) AS c_aid, MIN(score) AS min_s, MAX(price) AS max_p", ""),
    ]

    views: List[Tuple[str, str]] = []
    idx = 0
    for g_proj, g_by in group_opts:
        for w_clause in where_opts:
            for a_proj, h_clause in agg_having_opts:
                idx += 1
                v_name = f"s2_hol_{idx:03d}"
                w_sql = f" {w_clause}" if w_clause else ""
                h_sql = f" {h_clause}" if h_clause else ""
                v_sql = f"CREATE VIEW {v_name} AS SELECT {g_proj}, {a_proj} FROM bids{w_sql} GROUP BY {g_by}{h_sql};"
                views.append((v_name, v_sql))

    runner.run_batch("Suite 2 (Holistic MIN/MAX & HAVING Clauses)", schema, views, seed, mutations)


# ==============================================================================
# SUITE 3: 150 DISTINCT Aggregate Combinations (COUNT/SUM/AVG/TOTAL DISTINCT)
# ==============================================================================
def run_suite_3_distinct_aggregates(runner: MVTestRunner) -> None:
    schema = """
    CREATE TABLE events (
        id INTEGER PRIMARY KEY,
        tenant TEXT,
        user_id INTEGER,
        event_type TEXT,
        latency INTEGER,
        ok INTEGER
    );
    """
    seed = [
        "INSERT INTO events VALUES (1, 't1', 101, 'click', 10, 1);",
        "INSERT INTO events VALUES (2, 't1', 101, 'click', 10, 1);",
        "INSERT INTO events VALUES (3, 't1', 102, 'view', 20, 1);",
        "INSERT INTO events VALUES (4, 't2', 201, 'click', 15, 0);",
        "INSERT INTO events VALUES (5, 't2', NULL, 'purchase', 30, 1);",
        "INSERT INTO events VALUES (6, NULL, 301, 'click', 10, 1);",
    ]
    mutations = [
        # Delete one duplicate of (t1, 101, click, 10) -> distinct counts/sums must NOT change!
        ("del_dup_1", "DELETE FROM events WHERE id = 1;"),
        # Delete the second copy of (t1, 101, click, 10) -> distinct counts/sums MUST decrement!
        ("del_dup_2", "DELETE FROM events WHERE id = 2;"),
        ("ins_dups", "INSERT INTO events VALUES (7, 't1', 102, 'view', 20, 1), (8, 't1', 103, 'checkout', 50, 1);"),
        ("upd_val", "UPDATE events SET user_id = 102, latency = 20 WHERE id = 8;"),
        ("upd_tenant", "UPDATE events SET tenant = 't1' WHERE id = 4;"),
        ("del_tenant", "DELETE FROM events WHERE tenant = 't2';"),
        ("tx_begin", "BEGIN;"),
        ("tx_ins_dup", "INSERT INTO events VALUES (9, 't1', 102, 'view', 20, 1), (10, 't1', 999, 'new_ev', 77, 1);"),
        ("tx_sp", "SAVEPOINT sp_dist;"),
        ("tx_del_all_t1", "DELETE FROM events WHERE tenant = 't1';"),
        ("tx_rb_sp", "ROLLBACK TO SAVEPOINT sp_dist;"),
        ("tx_del_single_dup", "DELETE FROM events WHERE id = 9;"),
        ("tx_commit", "COMMIT;"),
    ]

    group_opts = [
        ("tenant", "tenant"),
        ("event_type", "event_type"),
        ("ok", "ok"),
        ("tenant, ok", "tenant, ok"),
        ("COALESCE(tenant, 'anon') AS t_clean", "COALESCE(tenant, 'anon')"),
    ]
    where_opts = [
        "",
        "WHERE ok = 1",
        "WHERE latency >= 15",
        "WHERE tenant IS NOT NULL",
        "WHERE user_id IS NOT NULL",
    ]
    distinct_bundles = [
        "COUNT(DISTINCT user_id) AS du, COUNT(*) AS total_ev",
        "COUNT(DISTINCT event_type) AS det, SUM(DISTINCT latency) AS sdl",
        "AVG(DISTINCT latency) AS adl, TOTAL(DISTINCT latency) AS tdl, COUNT(*) AS cnt",
        "COUNT(DISTINCT user_id) AS du, COUNT(DISTINCT event_type) AS det, SUM(latency) AS sl",
        "SUM(DISTINCT user_id) AS sdu, AVG(latency) AS al, COUNT(user_id) AS cu",
        "COUNT(DISTINCT latency) AS dl, MIN(latency) AS min_l, MAX(latency) AS max_l",
    ]

    views: List[Tuple[str, str]] = []
    idx = 0
    for g_proj, g_by in group_opts:
        for w_clause in where_opts:
            for d_bundle in distinct_bundles:
                idx += 1
                v_name = f"s3_dist_{idx:03d}"
                w_sql = f" {w_clause}" if w_clause else ""
                v_sql = f"CREATE VIEW {v_name} AS SELECT {g_proj}, {d_bundle} FROM events{w_sql} GROUP BY {g_by};"
                views.append((v_name, v_sql))

    runner.run_batch("Suite 3 (DISTINCT Aggregates & Reference Counting)", schema, views, seed, mutations)


# ==============================================================================
# SUITE 4: 50 Ungrouped Global Aggregate Combinations (Zero-Row vs Non-Empty)
# ==============================================================================
def run_suite_4_ungrouped_aggregates(runner: MVTestRunner) -> None:
    schema = """
    CREATE TABLE metrics (
        id INTEGER PRIMARY KEY,
        host TEXT,
        cpu REAL,
        mem INTEGER,
        err INTEGER
    );
    """
    seed = [
        "INSERT INTO metrics VALUES (1, 'h1', 25.0, 100, 0);",
        "INSERT INTO metrics VALUES (2, 'h1', 75.0, 200, 1);",
        "INSERT INTO metrics VALUES (3, 'h2', 50.0, NULL, 0);",
    ]
    mutations = [
        ("ins_row", "INSERT INTO metrics VALUES (4, 'h3', 90.0, 400, 2);"),
        ("upd_row", "UPDATE metrics SET cpu = 10.0, err = 0 WHERE id = 2;"),
        # Delete ALL rows -> ungrouped aggregate must still return exactly 1 row (with COUNT=0, SUM=NULL, TOTAL=0.0)!
        ("del_all", "DELETE FROM metrics;"),
        # Re-insert after empty table
        ("ins_after_empty", "INSERT INTO metrics VALUES (10, 'h9', 42.5, 512, 3);"),
        ("del_again", "DELETE FROM metrics WHERE id = 10;"),
    ]

    where_opts = [
        "",
        "WHERE err > 0",
        "WHERE cpu >= 50.0",
        "WHERE mem IS NOT NULL",
        "WHERE host = 'h1'",
    ]
    agg_opts = [
        "COUNT(*) AS c_all, SUM(cpu) AS s_cpu, AVG(cpu) AS a_cpu, TOTAL(cpu) AS t_cpu",
        "COUNT(mem) AS c_mem, SUM(mem) AS s_mem, MIN(cpu) AS min_cpu, MAX(cpu) AS max_cpu",
        "COUNT(DISTINCT host) AS d_host, SUM(DISTINCT err) AS sd_err, COUNT(*) AS n",
        "AVG(DISTINCT cpu) AS ad_cpu, TOTAL(err) AS t_err, MAX(mem) AS max_mem",
        "COUNT(*) AS c_all, SUM(cpu * err) AS weighted_err",
        "MIN(err) AS min_err, MAX(err) AS max_err, COUNT(DISTINCT mem) AS d_mem",
        "SUM(CASE WHEN err > 0 THEN 1 ELSE 0 END) AS err_rows, COUNT(*) AS total_rows",
        "TOTAL(DISTINCT mem) AS td_mem, AVG(mem) AS a_mem",
        "COUNT(*) AS c, SUM(cpu) AS s, MIN(id) AS min_id, MAX(id) AS max_id",
        "COUNT(host) AS ch, SUM(err) AS se, AVG(err) AS ae",
    ]

    views: List[Tuple[str, str]] = []
    idx = 0
    for w_clause in where_opts:
        for a_proj in agg_opts:
            idx += 1
            v_name = f"s4_uagg_{idx:03d}"
            w_sql = f" {w_clause}" if w_clause else ""
            v_sql = f"CREATE VIEW {v_name} AS SELECT {a_proj} FROM metrics{w_sql};"
            views.append((v_name, v_sql))

    runner.run_batch("Suite 4 (Ungrouped Global Aggregates & Empty Table Transitions)", schema, views, seed, mutations)


# ==============================================================================
# SUITE 5: 350 Multi-Table Join Combinations (INNER, LEFT, 3-Table, Self-Join)
# ==============================================================================
def run_suite_5_joins(runner: MVTestRunner) -> None:
    schema = """
    CREATE TABLE depts (
        id INTEGER PRIMARY KEY,
        dname TEXT,
        budget REAL
    );
    CREATE TABLE users (
        id INTEGER PRIMARY KEY,
        dept_id INTEGER,
        mgr_id INTEGER,
        uname TEXT,
        tier TEXT,
        active INTEGER
    );
    CREATE TABLE orders (
        id INTEGER PRIMARY KEY,
        user_id INTEGER,
        item TEXT,
        total REAL,
        status TEXT
    );
    """
    seed = [
        "INSERT INTO depts VALUES (10, 'Eng', 1000.0), (20, 'Sales', 500.0), (30, 'EmptyDept', 200.0);",
        "INSERT INTO users VALUES (1, 10, NULL, 'Alice', 'gold', 1), (2, 10, 1, 'Bob', 'silver', 1), (3, 20, 1, 'Cara', 'gold', 0), (4, 99, 2, 'OrphanDeptUser', 'bronze', 1), (5, NULL, NULL, 'NoDeptUser', 'silver', 1), (7, 10, NULL, 'Delta', 'diamond', 1);",
        "INSERT INTO orders VALUES (100, 1, 'laptop', 1200.0, 'paid'), (101, 1, 'mouse', 50.0, 'paid'), (102, 2, 'monitor', 300.0, 'pending'), (103, 4, 'keyboard', 80.0, 'paid'), (104, 999, 'ghost', 999.0, 'paid'), (107, 7, 'probe_a', 11.0, 'paid'), (108, 7, 'probe_null', NULL, 'paid');",
    ]
    mutations = [
        # Dedicated join-aggregate retraction sequence: retain a group, move its
        # key, remove its final matches, then recreate it. One row has NULL total.
        ("del_join_agg_one", "DELETE FROM orders WHERE id = 107;"),
        ("move_join_agg_group", "UPDATE users SET tier = 'platinum' WHERE id = 7;"),
        ("del_join_agg_group", "DELETE FROM orders WHERE user_id = 7;"),
        ("reinsert_join_agg_group", "INSERT INTO orders VALUES (109, 7, 'probe_reinsert', 23.0, 'paid');"),
        # Insert department 99 so user 4 is no longer an orphan in depts!
        ("ins_missing_dept", "INSERT INTO depts VALUES (99, 'Ops', 750.0);"),
        # Insert order for user 3 (who previously had 0 orders -> tests LEFT JOIN NULL-to-matched transition!)
        ("ins_order_for_u3", "INSERT INTO orders VALUES (105, 3, 'desk', 450.0, 'paid');"),
        # Delete all orders for user 2 -> tests LEFT JOIN matched-to-NULL transition!
        ("del_orders_for_u2", "DELETE FROM orders WHERE user_id = 2;"),
        # Update user's dept_id and tier
        ("upd_user_fk", "UPDATE users SET dept_id = 20, tier = 'platinum', active = 1 WHERE id = 2;"),
        # Update dept name
        ("upd_dept", "UPDATE depts SET dname = 'Engineering_Core', budget = 1500.0 WHERE id = 10;"),
        # Delete department 20 -> users in dept 20 lose their right-side match in LEFT JOIN!
        ("del_dept_20", "DELETE FROM depts WHERE id = 20;"),
        # Self-join manager mutation: update mgr_id
        ("upd_mgr", "UPDATE users SET mgr_id = 3 WHERE id = 5;"),
        # Delete user 1 (who is a manager for user 2 and 3, and has orders 100, 101)
        ("del_user_1", "DELETE FROM users WHERE id = 1;"),
        ("tx_begin", "BEGIN;"),
        ("tx_ins_chain", "INSERT INTO depts VALUES (40, 'R&D', 2000.0);"),
        ("tx_ins_u", "INSERT INTO users VALUES (6, 40, 2, 'Frank', 'gold', 1);"),
        ("tx_ins_o", "INSERT INTO orders VALUES (106, 6, 'server', 5000.0, 'paid');"),
        ("tx_sp", "SAVEPOINT sp_join;"),
        ("tx_upd_fk_cascade_sim", "UPDATE users SET dept_id = 99 WHERE dept_id = 40;"),
        ("tx_del_dept_40", "DELETE FROM depts WHERE id = 40;"),
        ("tx_rb_sp", "ROLLBACK TO SAVEPOINT sp_join;"),
        ("tx_commit", "COMMIT;"),
    ]

    views: List[Tuple[str, str]] = []
    idx = 0

    # 1. Two-table INNER & LEFT joins (users x orders)
    u_o_projs = [
        "u.id AS uid, u.uname, o.id AS oid, o.item, o.total",
        "u.id AS uid, u.tier, o.id AS oid, COALESCE(o.total, 0.0) AS tot",
        "u.uname, u.active, o.id AS oid, o.status",
        "u.id AS uid, o.id AS oid, u.uname || ':' || COALESCE(o.item, 'none') AS tag",
        "u.dept_id, u.uname, o.id AS oid, o.total * 1.1 AS taxed",
    ]
    u_o_wheres = [
        "",
        "WHERE u.active = 1",
        "WHERE u.tier IN ('gold', 'silver')",
        "WHERE o.status = 'paid'",
        "WHERE COALESCE(o.total, 0.0) >= 50.0",
    ]
    for j_type in ["INNER JOIN", "LEFT JOIN"]:
        for proj in u_o_projs:
            for w in u_o_wheres:
                for dist in ["", "DISTINCT "]:
                    idx += 1
                    v_name = f"s5_join_{idx:03d}"
                    w_sql = f" {w}" if w else ""
                    v_sql = f"CREATE VIEW {v_name} AS SELECT {dist}{proj} FROM users u {j_type} orders o ON u.id = o.user_id{w_sql};"
                    views.append((v_name, v_sql))

    # 2. Three-table joins (users x depts x orders) across INNER/LEFT combinations
    three_way_joins = [
        "FROM users u INNER JOIN depts d ON u.dept_id = d.id INNER JOIN orders o ON u.id = o.user_id",
        "FROM users u LEFT JOIN depts d ON u.dept_id = d.id INNER JOIN orders o ON u.id = o.user_id",
        "FROM users u INNER JOIN depts d ON u.dept_id = d.id LEFT JOIN orders o ON u.id = o.user_id",
        "FROM users u LEFT JOIN depts d ON u.dept_id = d.id LEFT JOIN orders o ON u.id = o.user_id",
        "FROM orders o INNER JOIN users u ON o.user_id = u.id LEFT JOIN depts d ON u.dept_id = d.id",
    ]
    three_way_projs = [
        "u.id AS uid, u.uname, d.dname, o.id AS oid, o.total",
        "u.uname, COALESCE(d.dname, 'NoDept') AS dept, COALESCE(o.item, 'NoItem') AS item, o.total",
        "u.id AS uid, d.id AS did, o.id AS oid, d.budget, o.status",
        "u.tier, d.dname, o.status, COALESCE(o.total, 0.0) AS tot",
        "u.id AS uid, u.active, d.dname, o.id AS oid",
    ]
    three_way_wheres = [
        "",
        "WHERE u.active = 1",
        "WHERE COALESCE(d.budget, 500.0) >= 500.0",
        "WHERE u.tier = 'gold' OR o.status = 'paid'",
    ]
    for j_from in three_way_joins:
        for proj in three_way_projs:
            for w in three_way_wheres:
                idx += 1
                v_name = f"s5_join_{idx:03d}"
                w_sql = f" {w}" if w else ""
                v_sql = f"CREATE VIEW {v_name} AS SELECT {proj} {j_from}{w_sql};"
                views.append((v_name, v_sql))

    # 3. Join + GROUP BY Aggregates (INNER & LEFT JOIN with COUNT, SUM, AVG, MIN, MAX, DISTINCT)
    join_agg_queries = [
        "SELECT u.tier, COUNT(*) AS r_cnt, COUNT(o.id) AS o_cnt, SUM(o.total) AS s_tot, AVG(o.total) AS a_tot FROM users u LEFT JOIN orders o ON u.id = o.user_id GROUP BY u.tier",
        "SELECT u.id AS uid, u.uname, COUNT(o.id) AS o_cnt, TOTAL(o.total) AS t_tot, MIN(o.total) AS min_t, MAX(o.total) AS max_t FROM users u LEFT JOIN orders o ON u.id = o.user_id GROUP BY u.id, u.uname",
        "SELECT d.dname, COUNT(u.id) AS u_cnt, COUNT(DISTINCT u.tier) AS d_tiers FROM depts d LEFT JOIN users u ON d.id = u.dept_id GROUP BY d.dname",
        "SELECT d.id AS did, d.dname, COUNT(o.id) AS o_cnt, SUM(o.total) AS rev FROM depts d LEFT JOIN users u ON d.id = u.dept_id LEFT JOIN orders o ON u.id = o.user_id GROUP BY d.id, d.dname",
        "SELECT u.tier, o.status, COUNT(*) AS cnt, SUM(o.total) AS sum_t FROM users u INNER JOIN orders o ON u.id = o.user_id GROUP BY u.tier, o.status",
        "SELECT u.tier, COUNT(*) AS joined_rows, COUNT(o.total) AS valued_rows, SUM(o.total) AS total_amount FROM users u INNER JOIN orders o ON u.id = o.user_id GROUP BY u.tier",
    ]
    for base_idx, base_q in enumerate(join_agg_queries):
        # The final query is the dedicated native regression fixture. One
        # unfiltered variant is sufficient: the deterministic mutation sequence
        # below exercises its full group lifecycle, without multiplying the
        # expensive multi-engine view matrix by nine.
        variants = (
            [("", "")]
            if base_idx == len(join_agg_queries) - 1
            else [
                (w, h)
                for w in ["", " WHERE u.active = 1", " WHERE u.id >= 1"]
                for h in ["", " HAVING COUNT(*) >= 1", " HAVING TOTAL(o.total) >= 0.0"]
                if "o.total" not in h or "o.total" in base_q
            ]
        )
        for w, h in variants:
            idx += 1
            v_name = f"s5_join_{idx:03d}"
            q = base_q.replace(" GROUP BY", f"{w} GROUP BY") + h
            views.append((v_name, f"CREATE VIEW {v_name} AS {q};"))

    # 4. Self-Join (Employee -> Manager) across INNER and LEFT JOIN
    self_join_projs = [
        "e.id AS emp_id, e.uname AS emp_name, m.id AS mgr_id, m.uname AS mgr_name",
        "e.uname AS emp, COALESCE(m.uname, 'CEO') AS boss, e.tier AS emp_tier, m.tier AS mgr_tier",
        "e.id AS eid, m.id AS mid, e.active AS e_act, m.active AS m_act",
    ]
    for j_type in ["INNER JOIN", "LEFT JOIN"]:
        for proj in self_join_projs:
            for w in ["", "WHERE e.active = 1", "WHERE e.id <> COALESCE(m.id, -1)"]:
                idx += 1
                v_name = f"s5_join_{idx:03d}"
                w_sql = f" {w}" if w else ""
                v_sql = f"CREATE VIEW {v_name} AS SELECT {proj} FROM users e {j_type} users m ON e.mgr_id = m.id{w_sql};"
                views.append((v_name, v_sql))

    runner.run_batch("Suite 5 (Multi-Table INNER, LEFT, 3-Way, Self-Join & Join-Aggregates)", schema, views, seed, mutations)


# ==============================================================================
# SUITE 6: 200 Subquery Filter Combinations (EXISTS, NOT EXISTS, IN, NOT IN)
# ==============================================================================
def run_suite_6_subqueries(runner: MVTestRunner) -> None:
    schema = """
    CREATE TABLE customers (
        id INTEGER PRIMARY KEY,
        name TEXT,
        country TEXT,
        vip INTEGER
    );
    CREATE TABLE invoices (
        id INTEGER PRIMARY KEY,
        cust_id INTEGER,
        amount REAL,
        status TEXT
    );
    CREATE TABLE blacklist (
        id INTEGER PRIMARY KEY,
        cust_id INTEGER,
        reason TEXT
    );
    """
    seed = [
        "INSERT INTO customers VALUES (1, 'Alice', 'US', 1), (2, 'Bob', 'UK', 0), (3, 'Cara', 'US', 1), (4, 'Dan', 'CA', 0);",
        "INSERT INTO invoices VALUES (10, 1, 500.0, 'paid'), (11, 1, 150.0, 'open'), (12, 2, 80.0, 'paid');",
        "INSERT INTO blacklist VALUES (100, 3, 'fraud');",
    ]
    mutations = [
        # Add invoice for Cara (id=3) -> changes EXISTS / IN results for Cara
        ("ins_inv_cara", "INSERT INTO invoices VALUES (13, 3, 900.0, 'paid');"),
        # Remove Cara from blacklist -> Cara now passes NOT EXISTS / NOT IN (blacklist)!
        ("del_bl_cara", "DELETE FROM blacklist WHERE cust_id = 3;"),
        # Add Alice to blacklist -> Alice now fails NOT EXISTS / NOT IN (blacklist)!
        ("ins_bl_alice", "INSERT INTO blacklist VALUES (101, 1, 'chargeback');"),
        # Delete Bob's only invoice -> Bob now fails EXISTS / IN (invoices)!
        ("del_inv_bob", "DELETE FROM invoices WHERE cust_id = 2;"),
        # Insert a NULL cust_id into blacklist -> critical three-valued logic test for NOT IN!
        ("ins_null_bl", "INSERT INTO blacklist VALUES (102, NULL, 'unknown_target');"),
        # Delete the NULL cust_id from blacklist -> restores NOT IN rows!
        ("del_null_bl", "DELETE FROM blacklist WHERE id = 102;"),
        # Update customer country & vip
        ("upd_cust", "UPDATE customers SET country = 'UK', vip = 1 WHERE id = 4;"),
    ]

    subq_predicates = [
        "EXISTS (SELECT 1 FROM invoices i WHERE i.cust_id = c.id)",
        "EXISTS (SELECT 1 FROM invoices i WHERE i.cust_id = c.id AND i.status = 'paid')",
        "EXISTS (SELECT 1 FROM invoices i WHERE i.cust_id = c.id AND i.amount >= 200.0)",
        "NOT EXISTS (SELECT 1 FROM blacklist b WHERE b.cust_id = c.id)",
        "NOT EXISTS (SELECT 1 FROM invoices i WHERE i.cust_id = c.id AND i.status = 'open')",
        "c.id IN (SELECT i.cust_id FROM invoices i WHERE i.status = 'paid')",
        "c.id IN (SELECT i.cust_id FROM invoices i WHERE i.amount > 100.0)",
        "c.id NOT IN (SELECT b.cust_id FROM blacklist b)",
        "c.id NOT IN (SELECT b.cust_id FROM blacklist b WHERE b.cust_id IS NOT NULL)",
        "EXISTS (SELECT 1 FROM invoices i WHERE i.cust_id = c.id) AND NOT EXISTS (SELECT 1 FROM blacklist b WHERE b.cust_id = c.id)",
    ]
    base_filters = [
        "",
        "AND c.vip = 1",
        "AND c.country = 'US'",
        "AND c.country IN ('US', 'UK')",
        "AND c.id >= 2",
    ]
    shapes = [
        ("c.id, c.name, c.country, c.vip", ""),
        ("DISTINCT c.country, c.vip", ""),
        ("c.country, COUNT(*) AS cust_cnt, SUM(c.vip) AS vip_cnt", "GROUP BY c.country"),
        ("c.vip, COUNT(*) AS cnt, MIN(c.id) AS min_id, MAX(c.id) AS max_id", "GROUP BY c.vip"),
    ]

    views: List[Tuple[str, str]] = []
    idx = 0
    for pred in subq_predicates:
        for bf in base_filters:
            for proj, grp in shapes:
                idx += 1
                v_name = f"s6_subq_{idx:03d}"
                g_sql = f" {grp}" if grp else ""
                v_sql = f"CREATE VIEW {v_name} AS SELECT {proj} FROM customers c WHERE {pred} {bf}{g_sql};".replace("  ", " ")
                views.append((v_name, v_sql))

    runner.run_batch("Suite 6 (EXISTS, NOT EXISTS, IN, NOT IN & Three-Valued Logic)", schema, views, seed, mutations)


# ==============================================================================
# SUITE 7: 150 Set Operation Combinations (UNION ALL, UNION, INTERSECT, EXCEPT)
# ==============================================================================
def run_suite_7_set_operations(runner: MVTestRunner) -> None:
    schema = """
    CREATE TABLE store_orders (
        id INTEGER PRIMARY KEY,
        sku TEXT,
        region TEXT,
        qty INTEGER
    );
    CREATE TABLE web_orders (
        id INTEGER PRIMARY KEY,
        sku TEXT,
        region TEXT,
        qty INTEGER
    );
    CREATE TABLE returns_log (
        id INTEGER PRIMARY KEY,
        sku TEXT,
        region TEXT,
        qty INTEGER
    );
    """
    seed = [
        "INSERT INTO store_orders VALUES (1, 'A', 'NA', 2), (2, 'B', 'EU', 1), (3, 'A', 'NA', 2), (4, NULL, 'NA', 5);",
        "INSERT INTO web_orders VALUES (10, 'B', 'EU', 1), (11, 'C', 'APAC', 3), (12, NULL, 'NA', 5);",
        "INSERT INTO returns_log VALUES (100, 'A', 'NA', 2);",
    ]
    mutations = [
        ("ins_web", "INSERT INTO web_orders VALUES (13, 'A', 'NA', 2), (14, 'D', 'NA', 4);"),
        # Delete one duplicate of ('A', 'NA', 2) from store_orders -> still present in store_orders & web_orders!
        ("del_store_dup1", "DELETE FROM store_orders WHERE id = 1;"),
        # Delete second copy from store_orders -> ('A', 'NA', 2) no longer in store_orders!
        ("del_store_dup2", "DELETE FROM store_orders WHERE id = 3;"),
        ("upd_web", "UPDATE web_orders SET sku = 'Z', qty = 9 WHERE id = 10;"),
        ("del_returns", "DELETE FROM returns_log WHERE id = 100;"),
        ("ins_returns", "INSERT INTO returns_log VALUES (101, 'C', 'APAC', 3);"),
        ("del_null_row", "DELETE FROM store_orders WHERE id = 4;"),
    ]

    projs = [
        "sku, region",
        "sku, qty",
        "region, qty",
        "sku, region, qty",
        "COALESCE(sku, 'UNK') AS s_clean, region",
    ]
    s_wheres = ["", "WHERE qty >= 2", "WHERE region = 'NA'", "WHERE sku IS NOT NULL", "WHERE qty <= 5"]
    w_wheres = ["", "WHERE qty >= 1", "WHERE region IN ('NA', 'EU')", "WHERE sku IS NOT NULL"]
    ops = ["UNION ALL", "UNION", "INTERSECT", "EXCEPT"]

    views: List[Tuple[str, str]] = []
    idx = 0
    for op in ops:
        for proj in projs:
            for sw in s_wheres:
                for ww in w_wheres[:2]:
                    idx += 1
                    if idx > 130:
                        break
                    v_name = f"s7_set_{idx:03d}"
                    sw_sql = f" {sw}" if sw else ""
                    ww_sql = f" {ww}" if ww else ""
                    v_sql = (
                        f"CREATE VIEW {v_name} AS "
                        f"SELECT {proj} FROM store_orders{sw_sql} "
                        f"{op} "
                        f"SELECT {proj} FROM web_orders{ww_sql};"
                    )
                    views.append((v_name, v_sql))

    # Add 20 three-branch compound set operations
    three_branch_ops = [
        ("UNION ALL", "UNION ALL"),
        ("UNION", "UNION"),
        ("UNION", "EXCEPT"),
        ("UNION ALL", "EXCEPT"),
        ("INTERSECT", "UNION"),
    ]
    for op1, op2 in three_branch_ops:
        for proj in projs[:4]:
            idx += 1
            v_name = f"s7_set_{idx:03d}"
            v_sql = (
                f"CREATE VIEW {v_name} AS "
                f"SELECT {proj} FROM store_orders "
                f"{op1} "
                f"SELECT {proj} FROM web_orders "
                f"{op2} "
                f"SELECT {proj} FROM returns_log;"
            )
            views.append((v_name, v_sql))

    runner.run_batch("Suite 7 (UNION ALL, UNION, INTERSECT, EXCEPT & Multi-Branch Sets)", schema, views, seed, mutations)


# ==============================================================================
# SUITE 8: 250 CTE, Recursive CTE, Window Function & Top-N Combinations
# ==============================================================================
def run_suite_8_ctes_windows_topn(runner: MVTestRunner) -> None:
    schema = """
    CREATE TABLE nodes (
        id INTEGER PRIMARY KEY,
        parent_id INTEGER,
        label TEXT,
        team TEXT,
        score INTEGER
    );
    """
    seed = [
        "INSERT INTO nodes VALUES (1, NULL, 'root_a', 'alpha', 50);",
        "INSERT INTO nodes VALUES (2, 1, 'child_a1', 'alpha', 80);",
        "INSERT INTO nodes VALUES (3, 1, 'child_a2', 'beta', 80);",
        "INSERT INTO nodes VALUES (4, 2, 'leaf_a1_1', 'alpha', 30);",
        "INSERT INTO nodes VALUES (5, NULL, 'root_b', 'beta', 95);",
        "INSERT INTO nodes VALUES (6, 5, 'child_b1', 'beta', 60);",
    ]
    mutations = [
        # Insert a new child under leaf 4 -> extends recursive hierarchy to depth 3!
        ("ins_deep", "INSERT INTO nodes VALUES (7, 4, 'deep_leaf', 'alpha', 110);"),
        # Re-parent node 2 from root 1 to root 5 -> shifts entire subtree (nodes 2, 4, 7)!
        ("reparent_subtree", "UPDATE nodes SET parent_id = 5, score = 85 WHERE id = 2;"),
        # Delete node 4 -> prunes nodes 4 and 7 from recursive tree and shifts window ranks/frames!
        ("del_mid_node", "DELETE FROM nodes WHERE id = 4;"),
        # Update scores to create and break ties in RANK / DENSE_RANK / Top-N
        ("upd_scores", "UPDATE nodes SET score = 95 WHERE team = 'alpha';"),
        ("del_root", "DELETE FROM nodes WHERE id = 1;"),
        ("ins_new_root", "INSERT INTO nodes VALUES (8, NULL, 'root_c', 'gamma', 70);"),
    ]

    views: List[Tuple[str, str]] = []
    idx = 0

    # 1. Non-recursive CTEs (single & chained CTEs, with joins & aggregates) - 60 views
    cte_queries = [
        "WITH active_nodes AS (SELECT id, parent_id, label, team, score FROM nodes WHERE score >= 40) SELECT id, label, team, score FROM active_nodes",
        "WITH active_nodes AS (SELECT id, parent_id, label, team, score FROM nodes WHERE score >= 40) SELECT team, COUNT(*) AS cnt, SUM(score) AS total_s, MAX(score) AS max_s FROM active_nodes GROUP BY team",
        "WITH roots AS (SELECT id, label, team FROM nodes WHERE parent_id IS NULL), children AS (SELECT id, parent_id, label, score FROM nodes WHERE parent_id IS NOT NULL) SELECT r.label AS root_lbl, c.label AS child_lbl, c.score FROM roots r INNER JOIN children c ON r.id = c.parent_id",
        "WITH roots AS (SELECT id, label, team FROM nodes WHERE parent_id IS NULL), children AS (SELECT id, parent_id, label, score FROM nodes WHERE parent_id IS NOT NULL) SELECT r.label AS root_lbl, COUNT(c.id) AS num_children, COALESCE(SUM(c.score), 0) AS child_score FROM roots r LEFT JOIN children c ON r.id = c.parent_id GROUP BY r.label",
        "WITH step1 AS (SELECT id, team, score, score * 2 AS s2 FROM nodes), step2 AS (SELECT id, team, s2 FROM step1 WHERE s2 >= 100) SELECT team, COUNT(*) AS cnt, AVG(s2) AS avg_s2 FROM step2 GROUP BY team",
    ]
    for base_cte in cte_queries:
        for thresh in [30, 40, 50, 60, 70, 80]:
            for extra in ["", " WHERE score >= 50" if "GROUP BY" not in base_cte and "roots" not in base_cte else ""]:
                idx += 1
                v_name = f"s8_cwt_{idx:03d}"
                q = base_cte.replace("40", str(thresh)) + extra
                views.append((v_name, f"CREATE VIEW {v_name} AS {q};"))

    # 2. Recursive CTEs (hierarchy traversal, depth tracking, path building, subtree rollups) - 30 views
    rec_queries = [
        "WITH RECURSIVE tree(id, parent_id, label, depth) AS (SELECT id, parent_id, label, 0 FROM nodes WHERE parent_id IS NULL UNION ALL SELECT n.id, n.parent_id, n.label, t.depth + 1 FROM nodes n INNER JOIN tree t ON n.parent_id = t.id WHERE t.depth < 10) SELECT id, parent_id, label, depth FROM tree",
        "WITH RECURSIVE tree(id, root_id, score, depth) AS (SELECT id, id, score, 0 FROM nodes WHERE parent_id IS NULL UNION ALL SELECT n.id, t.root_id, n.score, t.depth + 1 FROM nodes n INNER JOIN tree t ON n.parent_id = t.id WHERE t.depth < 10) SELECT root_id, COUNT(*) AS subtree_size, SUM(score) AS subtree_score, MAX(depth) AS max_depth FROM tree GROUP BY root_id",
        "WITH RECURSIVE tree(id, path, team, depth) AS (SELECT id, label, team, 1 FROM nodes WHERE parent_id IS NULL UNION ALL SELECT n.id, t.path || '/' || n.label, n.team, t.depth + 1 FROM nodes n INNER JOIN tree t ON n.parent_id = t.id WHERE t.depth < 10) SELECT id, path, team, depth FROM tree",
    ]
    for rq in rec_queries:
        for root_filter in [
            "parent_id IS NULL",
            "parent_id IS NULL AND score >= 50",
            "parent_id IS NULL AND team = 'alpha'",
            "parent_id IS NULL AND team IN ('alpha', 'beta')",
            "id IN (1, 5)",
        ]:
            for outer_filter in ["", " WHERE depth >= 1" if "GROUP BY" not in rq else " HAVING COUNT(*) >= 1"]:
                idx += 1
                v_name = f"s8_cwt_{idx:03d}"
                q = rq.replace("parent_id IS NULL", root_filter) + outer_filter
                views.append((v_name, f"CREATE VIEW {v_name} AS {q};"))

    # 3. Window Functions (ROW_NUMBER, RANK, DENSE_RANK, LAG, LEAD, FIRST_VALUE, running SUM/AVG) - 100 views
    win_exprs = [
        "ROW_NUMBER() OVER (PARTITION BY team ORDER BY score DESC, id ASC) AS rn",
        "RANK() OVER (PARTITION BY team ORDER BY score DESC) AS rnk",
        "DENSE_RANK() OVER (PARTITION BY team ORDER BY score DESC) AS drnk",
        "SUM(score) OVER (PARTITION BY team ORDER BY id ASC) AS running_sum",
        "AVG(score) OVER (PARTITION BY team ORDER BY id ASC) AS running_avg",
        "CASE WHEN ROW_NUMBER() OVER (PARTITION BY team ORDER BY id ASC) = 1 THEN -1 ELSE LAG(score, 1) OVER (PARTITION BY team ORDER BY id ASC) END AS prev_score",
        "CASE WHEN ROW_NUMBER() OVER (PARTITION BY team ORDER BY id DESC) = 1 THEN -1 ELSE LEAD(score, 1) OVER (PARTITION BY team ORDER BY id ASC) END AS next_score",
        "FIRST_VALUE(label) OVER (PARTITION BY team ORDER BY score DESC, id ASC) AS top_label",
        "COUNT(*) OVER (PARTITION BY team) AS team_total",
        "ROW_NUMBER() OVER (ORDER BY score DESC, id ASC) AS global_rn",
    ]
    win_wheres = [
        "",
        "WHERE score >= 40",
        "WHERE parent_id IS NOT NULL",
        "WHERE team IN ('alpha', 'beta')",
        "WHERE id <= 10",
    ]
    for w_expr in win_exprs:
        for w_clause in win_wheres:
            for extra_col in ["id, label, team, score", "id, team, score, COALESCE(parent_id, 0) AS pid"]:
                idx += 1
                v_name = f"s8_cwt_{idx:03d}"
                w_sql = f" {w_clause}" if w_clause else ""
                v_sql = f"CREATE VIEW {v_name} AS SELECT {extra_col}, {w_expr} FROM nodes{w_sql};"
                views.append((v_name, v_sql))

    # 4. Top-N Queries (ORDER BY ... LIMIT ... OFFSET ...) - 60 views
    order_clauses = [
        "ORDER BY score DESC, id ASC",
        "ORDER BY score ASC, id DESC",
        "ORDER BY team ASC, score DESC, id ASC",
        "ORDER BY COALESCE(parent_id, 0) ASC, id ASC",
    ]
    limit_clauses = [
        "LIMIT 1",
        "LIMIT 2",
        "LIMIT 3",
        "LIMIT 5",
        "LIMIT 2 OFFSET 1",
        "LIMIT 3 OFFSET 2",
    ]
    for ord_c in order_clauses:
        for lim_c in limit_clauses:
            for w_c in ["", "WHERE score >= 50", "WHERE team = 'alpha'"]:
                idx += 1
                if idx > 250:
                    break
                v_name = f"s8_cwt_{idx:03d}"
                w_sql = f" {w_c}" if w_c else ""
                v_sql = f"CREATE VIEW {v_name} AS SELECT id, label, team, score FROM nodes{w_sql} {ord_c} {lim_c};"
                views.append((v_name, v_sql))

    runner.run_batch("Suite 8 (CTEs, Recursive CTEs, Window Functions & Top-N)", schema, views, seed, mutations)


# ==============================================================================
# SUITE 9: 200 Cross-Dialect Equivalence Tests (PostgreSQL & MySQL -> SQLite Execution)
# ==============================================================================
def run_suite_9_cross_dialect_execution(runner: MVTestRunner) -> None:
    """
    Compiles 100 views with Dialect.POSTGRES and 100 views with Dialect.MYSQL
    (covering projections, DISTINCT, algebraic aggregates, holistic MIN/MAX, HAVING,
    COUNT/SUM DISTINCT, ungrouped aggregates, INNER/LEFT joins, subqueries, UNION/EXCEPT,
    window functions, and Top-N), transpiles the generated PostgreSQL/MySQL trigger DDL
    to SQLite via `_transpile_pg_stmt_to_sqlite` / `_transpile_mysql_stmt_to_sqlite`,
    executes them against real SQLite connections across full DML sequences, and asserts
    exact row-multiset parity!
    """
    schema = """
    CREATE TABLE accounts (
        id INTEGER PRIMARY KEY,
        org TEXT,
        tier TEXT,
        balance REAL,
        active INTEGER
    );
    CREATE TABLE txns (
        id INTEGER PRIMARY KEY,
        acct_id INTEGER,
        kind TEXT,
        amount REAL
    );
    """
    seed = [
        "INSERT INTO accounts VALUES (1, 'acme', 'pro', 1000.0, 1), (2, 'acme', 'free', 200.0, 1), (3, 'globex', 'pro', 500.0, 0), (4, NULL, 'ent', 1500.0, 1);",
        "INSERT INTO txns VALUES (10, 1, 'credit', 300.0), (11, 1, 'debit', 100.0), (12, 2, 'credit', 50.0), (13, 3, 'credit', 500.0);",
    ]
    mutations = [
        ("ins_acct_txn", "INSERT INTO accounts VALUES (5, 'initech', 'pro', 800.0, 1);"),
        ("ins_txn", "INSERT INTO txns VALUES (14, 5, 'credit', 250.0), (15, 2, 'credit', 50.0);"),
        ("upd_acct", "UPDATE accounts SET org = 'globex', balance = 1200.0 WHERE id = 2;"),
        ("upd_txn", "UPDATE txns SET amount = 400.0, kind = 'debit' WHERE id = 12;"),
        ("del_txn", "DELETE FROM txns WHERE id = 10;"),
        ("del_acct", "DELETE FROM accounts WHERE id = 3;"),
        ("tx_begin", "BEGIN;"),
        ("tx_ins_acct", "INSERT INTO accounts VALUES (6, 'acme', 'ent', 3000.0, 1);"),
        ("tx_ins_txn", "INSERT INTO txns VALUES (16, 6, 'credit', 1000.0);"),
        ("tx_sp", "SAVEPOINT sp_cd;"),
        ("tx_upd_all", "UPDATE accounts SET balance = balance + 100.0 WHERE org = 'acme';"),
        ("tx_del_txns", "DELETE FROM txns WHERE acct_id = 6;"),
        ("tx_rb_sp", "ROLLBACK TO SAVEPOINT sp_cd;"),
        ("tx_commit", "COMMIT;"),
    ]

    # Build 100 diverse view definitions
    view_defs: List[Tuple[str, str]] = []
    idx = 0

    # 20 projection & DISTINCT views
    for dist in ["", "DISTINCT "]:
        for proj in [
            "id, org, tier, balance",
            "org, tier, balance * 1.05 AS adj_bal",
            "COALESCE(org, 'unassigned') AS org_clean, tier, active",
            "id, CASE WHEN balance >= 1000 THEN 'whale' ELSE 'std' END AS seg",
            "org, active",
        ]:
            for w in ["", "WHERE active = 1"]:
                idx += 1
                v_name = f"s9_cd_{idx:03d}"
                w_sql = f" {w}" if w else ""
                view_defs.append((v_name, f"CREATE VIEW {v_name} AS SELECT {dist}{proj} FROM accounts{w_sql};"))

    # 30 aggregate views (algebraic, holistic MIN/MAX, HAVING, DISTINCT, ungrouped)
    agg_templates = [
        "SELECT org, COUNT(*) AS cnt, SUM(balance) AS sb, AVG(balance) AS ab FROM accounts GROUP BY org",
        "SELECT tier, COUNT(*) AS cnt, TOTAL(balance) AS tb, MIN(balance) AS minb, MAX(balance) AS maxb FROM accounts GROUP BY tier",
        "SELECT org, tier, COUNT(*) AS cnt, SUM(balance) AS sb FROM accounts WHERE active = 1 GROUP BY org, tier",
        "SELECT org, COUNT(*) AS cnt, MAX(balance) AS maxb FROM accounts GROUP BY org HAVING COUNT(*) >= 1",
        "SELECT tier, COUNT(DISTINCT org) AS d_org, SUM(DISTINCT balance) AS sdb, COUNT(*) AS cnt FROM accounts GROUP BY tier",
        "SELECT COUNT(*) AS total_accts, SUM(balance) AS global_bal, MIN(balance) AS min_b, MAX(balance) AS max_b FROM accounts",
    ]
    for tmpl in agg_templates:
        for mod in [
            "",
            " WHERE balance >= 100.0",
            " WHERE org IS NOT NULL",
            " WHERE active = 1",
            " WHERE id >= 1",
        ]:
            idx += 1
            v_name = f"s9_cd_{idx:03d}"
            if "WHERE" in tmpl and mod:
                q = tmpl.replace("WHERE active = 1", f"WHERE active = 1 AND {mod.replace(' WHERE ', '')}")
            elif "GROUP BY" in tmpl and mod:
                q = tmpl.replace(" GROUP BY", f"{mod} GROUP BY")
            else:
                q = tmpl + mod
            view_defs.append((v_name, f"CREATE VIEW {v_name} AS {q};"))

    # 25 Join & Subquery views
    join_subq_templates = [
        "SELECT a.id AS aid, a.org, t.id AS tid, t.kind, t.amount FROM accounts a INNER JOIN txns t ON a.id = t.acct_id",
        "SELECT a.id AS aid, a.org, t.id AS tid, COALESCE(t.amount, 0.0) AS amt FROM accounts a LEFT JOIN txns t ON a.id = t.acct_id",
        "SELECT a.org, COUNT(t.id) AS t_cnt, SUM(t.amount) AS t_sum FROM accounts a LEFT JOIN txns t ON a.id = t.acct_id GROUP BY a.org",
        "SELECT a.id, a.org, a.balance FROM accounts a WHERE EXISTS (SELECT 1 FROM txns t WHERE t.acct_id = a.id AND t.kind = 'credit')",
        "SELECT a.id, a.org, a.balance FROM accounts a WHERE NOT EXISTS (SELECT 1 FROM txns t WHERE t.acct_id = a.id AND t.kind = 'debit')",
    ]
    for tmpl in join_subq_templates:
        for extra in ["", " AND a.active = 1", " AND a.balance >= 200.0", " AND a.id <= 10", " AND a.tier IN ('pro', 'ent')"]:
            idx += 1
            v_name = f"s9_cd_{idx:03d}"
            if "WHERE" in tmpl:
                q = tmpl + extra
            elif "GROUP BY" in tmpl and extra:
                q = tmpl.replace(" GROUP BY", f" WHERE {extra.replace(' AND ', '')} GROUP BY")
            elif extra:
                q = tmpl + f" WHERE {extra.replace(' AND ', '')}"
            else:
                q = tmpl
            view_defs.append((v_name, f"CREATE VIEW {v_name} AS {q};"))

    # 25 Set Ops, CTEs, Windows, Top-N views
    misc_templates = [
        "SELECT acct_id AS id, kind AS label FROM txns UNION ALL SELECT id, tier AS label FROM accounts",
        "SELECT acct_id AS id FROM txns UNION SELECT id FROM accounts WHERE active = 1",
        "SELECT id FROM accounts EXCEPT SELECT acct_id AS id FROM txns WHERE kind = 'debit'",
        "SELECT id, org, balance, ROW_NUMBER() OVER (PARTITION BY org ORDER BY balance DESC, id ASC) AS rn FROM accounts",
        "SELECT id, org, balance FROM accounts ORDER BY balance DESC, id ASC LIMIT 3",
    ]
    for tmpl in misc_templates:
        for k in range(5):
            idx += 1
            v_name = f"s9_cd_{idx:03d}"
            q = tmpl.replace("LIMIT 3", f"LIMIT {k + 1}") if "LIMIT" in tmpl else tmpl
            view_defs.append((v_name, f"CREATE VIEW {v_name} AS {q};"))

    assert len(view_defs) == 100

    # 9A: PostgreSQL statement-level maintenance
    pg_views = [(f"pg_{n}", sql.replace(f"CREATE VIEW {n}", f"CREATE VIEW pg_{n}")) for n, sql in view_defs]
    runner.run_batch(
        "Suite 9A (100 PostgreSQL Statement-Level Views)",
        schema,
        pg_views,
        seed,
        mutations,
        dialect=Dialect.POSTGRES,
        incremental_backfill=False,
    )

    # 9B: PostgreSQL statement-level maintenance & incremental DO-block backfill
    pg_tr_views = [(f"pgtr_{n}", sql.replace(f"CREATE VIEW {n}", f"CREATE VIEW pgtr_{n}")) for n, sql in view_defs]
    runner.run_batch(
        "Suite 9B (100 PostgreSQL Statement-Level & Incremental Backfill Views)",
        schema,
        pg_tr_views,
        seed,
        mutations,
        dialect=Dialect.POSTGRES,
        incremental_backfill=True,
        batch_size=2,
    )

    # 9C: MySQL Standard Backfill
    my_views = [(f"my_{n}", sql.replace(f"CREATE VIEW {n}", f"CREATE VIEW my_{n}")) for n, sql in view_defs]
    runner.run_batch(
        "Suite 9C (100 MySQL Standard Trigger Views)",
        schema,
        my_views,
        seed,
        mutations,
        dialect=Dialect.MYSQL,
        incremental_backfill=False,
    )

    # 9D: MySQL Stored-Procedure Incremental Backfill
    my_inc_views = [(f"myinc_{n}", sql.replace(f"CREATE VIEW {n}", f"CREATE VIEW myinc_{n}")) for n, sql in view_defs]
    runner.run_batch(
        "Suite 9D (100 MySQL Stored-Procedure Incremental Backfill Views)",
        schema,
        my_inc_views,
        seed,
        mutations,
        dialect=Dialect.MYSQL,
        incremental_backfill=True,
        batch_size=2,
    )


# ==============================================================================
# SUITE 10: High-Concurrency & Torture-DML Combinatorial Matrix across ALL 3 Dialects
# ==============================================================================
def run_suite_10_torture_dml_and_transactions(runner: MVTestRunner) -> None:
    """
    Tests a rich 4-table relational schema across complex DML and multi-step transactions
    (SAVEPOINT, ROLLBACK TO SAVEPOINT, full ROLLBACK, UPSERT ON CONFLICT DO UPDATE,
    INSERT INTO ... SELECT, correlated UPDATE, self-referencing swaps, NULL-to-non-NULL
    group migrations, and multi-statement transactions verified at EVERY intermediate
    point inside the open transaction as well as after COMMIT/ROLLBACK) across:
      - SQLite (native + incremental backfill)
      - PostgreSQL (row-level + statement-level transition tables + incremental backfill)
      - MySQL (native + incremental backfill)
    """
    schema = """
    CREATE TABLE regions (
        id INTEGER PRIMARY KEY,
        rname TEXT NOT NULL,
        tax_rate REAL NOT NULL
    );
    CREATE TABLE merchants (
        id INTEGER PRIMARY KEY,
        region_id INTEGER,
        mname TEXT NOT NULL,
        tier TEXT,
        active INTEGER NOT NULL
    );
    CREATE TABLE invoices (
        id INTEGER PRIMARY KEY,
        merchant_id INTEGER,
        category TEXT,
        subtotal REAL,
        qty INTEGER,
        discount REAL,
        settled INTEGER NOT NULL
    );
    CREATE TABLE refunds (
        id INTEGER PRIMARY KEY,
        invoice_id INTEGER,
        reason TEXT,
        refund_amt REAL NOT NULL
    );
    """

    seed = [
        "INSERT INTO regions VALUES (1, 'AMER', 0.08), (2, 'EMEA', 0.20), (3, 'APAC', 0.10);",
        "INSERT INTO merchants VALUES (10, 1, 'AlphaCorp', 'gold', 1), (20, 1, 'BetaLLC', 'silver', 1), (30, 2, 'GammaGmbH', 'gold', 0), (40, NULL, 'GlobalNomad', 'bronze', 1);",
        "INSERT INTO invoices VALUES (100, 10, 'cloud', 500.0, 5, 25.0, 1), (101, 10, 'support', 150.0, 1, NULL, 1), (102, 20, 'cloud', 300.0, 3, 0.0, 0), (103, 30, 'hw', 800.0, 2, 50.0, 1), (104, 40, NULL, 120.0, 4, 10.0, 1), (105, 99, 'orphan_cat', 60.0, 1, 0.0, 0);",
        "INSERT INTO refunds VALUES (1000, 100, 'overcharge', 50.0), (1001, 100, 'promo', 25.0), (1002, 103, 'damaged', 200.0);",
    ]

    # Comprehensive torture DML sequence with intermediate transaction assertions at every step!
    torture_mutations = [
        # 1. Multi-row INSERT with NULLs and duplicate group/distinct values
        ("dml_multi_ins", "INSERT INTO invoices VALUES (106, 10, 'cloud', 500.0, 5, 25.0, 1), (107, 20, 'ai', 1000.0, 10, NULL, 1), (108, NULL, 'cloud', 250.0, 2, 5.0, 0);"),
        # 2. UPSERT (INSERT ... ON CONFLICT DO UPDATE) updating existing + inserting new
        ("dml_upsert_inv", "INSERT INTO invoices VALUES (102, 20, 'cloud', 450.0, 6, 15.0, 1), (109, 30, 'sw', 220.0, 2, 0.0, 1) ON CONFLICT (id) DO UPDATE SET subtotal = invoices.subtotal + excluded.subtotal, qty = excluded.qty, discount = excluded.discount, settled = excluded.settled;"),
        # 3. Self-referencing arithmetic & swapping columns across rows in a single UPDATE
        ("dml_swap_cols", "UPDATE invoices SET subtotal = COALESCE(discount, 10.0) * 10.0, discount = subtotal * 0.05, category = COALESCE(category, 'misc') WHERE settled = 1 AND qty >= 3;"),
        # 4. Correlated subquery UPDATE referencing joined parent tables
        ("dml_corr_upd", "UPDATE invoices SET subtotal = subtotal * (1.0 + COALESCE((SELECT r.tax_rate FROM merchants m INNER JOIN regions r ON m.region_id = r.id WHERE m.id = invoices.merchant_id), 0.05)) WHERE merchant_id IS NOT NULL;"),
        # 5. Foreign-key migration across groups (NULL -> valid FK, valid FK -> another FK)
        ("dml_fk_migrate", "UPDATE merchants SET region_id = 3, tier = 'gold' WHERE id = 40;"),
        ("dml_fk_orphan", "UPDATE merchants SET region_id = NULL, active = 1 WHERE id = 30;"),
        # 6. INSERT INTO ... SELECT derived from aggregate on another table
        ("dml_ins_select", "INSERT INTO refunds SELECT 2000 + id, id, 'auto_rebate', subtotal * 0.1 FROM invoices WHERE subtotal >= 600.0 AND id NOT IN (SELECT invoice_id FROM (SELECT invoice_id FROM refunds WHERE invoice_id IS NOT NULL) AS __sq_ref);"),
        # 7. Transaction 1: Multi-step DML + Nested SAVEPOINTs + Partial Rollbacks + Full Rollback
        ("tx1_begin", "BEGIN;"),
        ("tx1_ins_reg", "INSERT INTO regions VALUES (4, 'LATAM', 0.15);"),
        ("tx1_upd_merch", "UPDATE merchants SET region_id = 4, active = 0 WHERE tier = 'gold';"),
        ("tx1_sp_a", "SAVEPOINT sp_a;"),
        ("tx1_del_refunds", "DELETE FROM refunds WHERE refund_amt < 100.0;"),
        ("tx1_upd_inv_cat", "UPDATE invoices SET category = 'archived', settled = 0 WHERE merchant_id IN (10, 20);"),
        ("tx1_sp_b", "SAVEPOINT sp_b;"),
        ("tx1_del_all_inv", "DELETE FROM invoices;"),
        ("tx1_del_all_merch", "DELETE FROM merchants;"),
        # Intermediate state right here has 0 invoices and 0 merchants — all MVs must reflect empty state inside the open tx!
        ("tx1_rb_sp_b", "ROLLBACK TO SAVEPOINT sp_b;"),
        # Immediately after ROLLBACK TO SAVEPOINT sp_b, all MVs must match tx1_upd_inv_cat state!
        ("tx1_ins_after_sp_b", "INSERT INTO refunds VALUES (3001, 101, 'late_credit', 45.0);"),
        ("tx1_rb_sp_a", "ROLLBACK TO SAVEPOINT sp_a;"),
        # Immediately after ROLLBACK TO SAVEPOINT sp_a, all MVs must match tx1_upd_merch state!
        ("tx1_full_rollback", "ROLLBACK;"),
        # Immediately after full ROLLBACK, all MVs must match pre-tx1 (dml_ins_select) state!
        # 8. Transaction 2: Complex multi-table mutations committed atomically, verified at every intermediate step AND after COMMIT
        ("tx2_begin", "BEGIN;"),
        ("tx2_del_subq", "DELETE FROM invoices WHERE EXISTS (SELECT 1 FROM refunds rf WHERE rf.invoice_id = invoices.id AND rf.refund_amt >= 150.0);"),
        ("tx2_upd_region", "UPDATE regions SET rname = rname || '_V2', tax_rate = tax_rate + 0.02 WHERE id IN (1, 2);"),
        ("tx2_sp_commit", "SAVEPOINT sp_c;"),
        ("tx2_upsert_merch", "INSERT INTO merchants VALUES (20, 2, 'BetaLLC_EU', 'platinum', 1), (50, 3, 'DeltaJP', 'gold', 1) ON CONFLICT (id) DO UPDATE SET region_id = excluded.region_id, mname = excluded.mname, tier = excluded.tier;"),
        ("tx2_release_sp", "RELEASE SAVEPOINT sp_c;"),
        ("tx2_commit", "COMMIT;"),
        # 9. Complete table wipe and rebuild to verify zero-row transition and recovery
        ("dml_wipe_refunds", "DELETE FROM refunds;"),
        ("dml_wipe_invoices", "DELETE FROM invoices;"),
        ("dml_rebuild_inv", "INSERT INTO invoices VALUES (500, 10, 'enterprise', 2500.0, 25, 100.0, 1), (501, 50, 'cloud', 750.0, 8, NULL, 1);"),
        ("dml_rebuild_ref", "INSERT INTO refunds VALUES (5000, 500, 'loyalty', 125.0);"),
    ]

    views: List[Tuple[str, str]] = []
    idx = 0

    # Build 125 comprehensive views spanning all SQL features & combinations on the 4-table schema
    # A. Projections & Complex Expressions (20 views)
    proj_templates = [
        "SELECT id, category, subtotal, qty, COALESCE(discount, 0.0) AS disc, subtotal * qty - COALESCE(discount, 0.0) AS net_rev FROM invoices",
        "SELECT DISTINCT category, settled, CASE WHEN subtotal >= 500.0 THEN 'large' WHEN subtotal >= 200.0 THEN 'mid' ELSE 'small' END AS deal_size FROM invoices",
        "SELECT id, mname, COALESCE(tier, 'std') AS tier_clean, active FROM merchants",
        "SELECT DISTINCT region_id, tier, active FROM merchants",
    ]
    for pt in proj_templates:
        for wf in ["", " WHERE settled = 1", " WHERE subtotal > 150.0", " WHERE category IS NOT NULL", " WHERE qty >= 2"]:
            if "merchants" in pt:
                wf = wf.replace("settled = 1", "active = 1").replace("subtotal > 150.0", "id >= 20").replace("category IS NOT NULL", "region_id IS NOT NULL").replace("qty >= 2", "tier IN ('gold', 'platinum')")
            idx += 1
            v_name = f"s10_torture_{idx:03d}"
            views.append((v_name, f"CREATE VIEW {v_name} AS {pt}{wf};"))

    # B. Algebraic, Holistic (MIN/MAX), HAVING, DISTINCT & Ungrouped Aggregates (35 views)
    agg_templates = [
        "SELECT category, COUNT(*) AS cnt, SUM(subtotal) AS s_sub, AVG(subtotal) AS a_sub, TOTAL(discount) AS t_disc FROM invoices GROUP BY category",
        "SELECT merchant_id, settled, COUNT(*) AS cnt, SUM(subtotal * qty) AS gross, COUNT(discount) AS c_disc FROM invoices GROUP BY merchant_id, settled",
        "SELECT category, COUNT(*) AS cnt, MIN(subtotal) AS min_s, MAX(subtotal) AS max_s, MIN(qty) AS min_q, MAX(qty) AS max_q FROM invoices GROUP BY category",
        "SELECT category, COUNT(*) AS cnt, SUM(subtotal) AS s_sub, MAX(subtotal) AS max_s FROM invoices GROUP BY category HAVING COUNT(*) >= 2 OR SUM(subtotal) >= 600.0",
        "SELECT merchant_id, COUNT(DISTINCT category) AS d_cat, SUM(DISTINCT qty) AS sd_qty, AVG(DISTINCT subtotal) AS ad_sub, COUNT(*) AS n FROM invoices GROUP BY merchant_id",
        "SELECT COUNT(*) AS g_cnt, SUM(subtotal) AS g_sum, AVG(subtotal) AS g_avg, MIN(subtotal) AS g_min, MAX(subtotal) AS g_max, COUNT(DISTINCT category) AS g_dcat FROM invoices",
        "SELECT reason, COUNT(*) AS r_cnt, SUM(refund_amt) AS r_sum, MIN(refund_amt) AS r_min, MAX(refund_amt) AS r_max FROM refunds GROUP BY reason",
    ]
    for at in agg_templates:
        for wf in ["", " WHERE settled = 1", " WHERE subtotal >= 200.0", " WHERE discount IS NOT NULL", " WHERE id >= 100"]:
            if "refunds" in at:
                wf = wf.replace("settled = 1", "refund_amt >= 50.0").replace("subtotal >= 200.0", "invoice_id IS NOT NULL").replace("discount IS NOT NULL", "id >= 1000").replace("id >= 100", "refund_amt <= 500.0")
            idx += 1
            v_name = f"s10_torture_{idx:03d}"
            q = at.replace(" GROUP BY", f"{wf} GROUP BY") if " GROUP BY" in at else at + wf
            views.append((v_name, f"CREATE VIEW {v_name} AS {q};"))

    # C. Multi-Table Joins (2-table, 3-table, 4-table INNER & LEFT joins + Join Aggregates) (35 views)
    join_templates = [
        "SELECT m.id AS mid, m.mname, r.rname, r.tax_rate FROM merchants m INNER JOIN regions r ON m.region_id = r.id",
        "SELECT m.id AS mid, m.mname, COALESCE(r.rname, 'UNASSIGNED') AS reg, COALESCE(r.tax_rate, 0.0) AS tax FROM merchants m LEFT JOIN regions r ON m.region_id = r.id",
        "SELECT i.id AS iid, m.mname, r.rname, i.category, i.subtotal FROM invoices i INNER JOIN merchants m ON i.merchant_id = m.id LEFT JOIN regions r ON m.region_id = r.id",
        "SELECT m.id AS mid, m.mname, i.id AS iid, COALESCE(i.subtotal, 0.0) AS sub, rf.id AS rfid, COALESCE(rf.refund_amt, 0.0) AS ref_amt FROM merchants m LEFT JOIN invoices i ON m.id = i.merchant_id LEFT JOIN refunds rf ON i.id = rf.invoice_id",
        "SELECT r.rname, COUNT(m.id) AS m_cnt, COUNT(i.id) AS i_cnt, TOTAL(i.subtotal) AS rev, MIN(i.subtotal) AS min_inv, MAX(i.subtotal) AS max_inv FROM regions r LEFT JOIN merchants m ON r.id = m.region_id LEFT JOIN invoices i ON m.id = i.merchant_id GROUP BY r.rname",
        "SELECT m.tier, COUNT(DISTINCT i.category) AS d_cats, SUM(i.subtotal) AS sum_sub, TOTAL(rf.refund_amt) AS tot_ref FROM merchants m LEFT JOIN invoices i ON m.id = i.merchant_id LEFT JOIN refunds rf ON i.id = rf.invoice_id GROUP BY m.tier",
        "SELECT i.category, COUNT(*) AS cnt, SUM(i.subtotal * (1.0 + COALESCE(r.tax_rate, 0.0))) AS taxed_total FROM invoices i LEFT JOIN merchants m ON i.merchant_id = m.id LEFT JOIN regions r ON m.region_id = r.id GROUP BY i.category",
    ]
    for jt in join_templates:
        for wf in ["", " WHERE m.active = 1", " WHERE m.tier IN ('gold', 'platinum')", " WHERE COALESCE(i.settled, 1) = 1", " WHERE m.id >= 10"]:
            if "invoices i" not in jt:
                wf = wf.replace("COALESCE(i.settled, 1) = 1", "COALESCE(r.id, 1) >= 1")
            if "r.rname, COUNT" in jt:
                wf = wf.replace("m.active = 1", "r.tax_rate >= 0.05").replace("m.tier IN ('gold', 'platinum')", "r.id >= 1").replace("COALESCE(i.settled, 1) = 1", "r.rname IS NOT NULL").replace("m.id >= 10", "r.id <= 10")
            idx += 1
            v_name = f"s10_torture_{idx:03d}"
            q = jt.replace(" GROUP BY", f"{wf} GROUP BY") if " GROUP BY" in jt else jt + wf
            views.append((v_name, f"CREATE VIEW {v_name} AS {q};"))

    # D. Subqueries, Set Operations, CTEs, Window Functions & Top-N (35 views)
    complex_templates = [
        "SELECT m.id, m.mname, m.tier FROM merchants m WHERE EXISTS (SELECT 1 FROM invoices i WHERE i.merchant_id = m.id AND i.settled = 1)",
        "SELECT m.id, m.mname, m.tier FROM merchants m WHERE NOT EXISTS (SELECT 1 FROM invoices i WHERE i.merchant_id = m.id AND i.subtotal >= 600.0)",
        "SELECT i.id, i.category, i.subtotal FROM invoices i WHERE i.id NOT IN (SELECT rf.invoice_id FROM refunds rf WHERE rf.invoice_id IS NOT NULL)",
        "SELECT m.tier, COUNT(*) AS active_with_inv FROM merchants m WHERE m.active = 1 AND EXISTS (SELECT 1 FROM invoices i WHERE i.merchant_id = m.id) GROUP BY m.tier",
        "SELECT merchant_id AS entity_id, category AS tag FROM invoices WHERE merchant_id IS NOT NULL UNION SELECT id AS entity_id, tier AS tag FROM merchants",
        "SELECT id AS inv_id FROM invoices WHERE settled = 1 EXCEPT SELECT invoice_id AS inv_id FROM refunds WHERE invoice_id IS NOT NULL",
        "SELECT invoice_id AS inv_id FROM refunds INTERSECT SELECT id AS inv_id FROM invoices WHERE settled = 1",
        "WITH net_inv AS (SELECT i.id, i.merchant_id, i.category, i.subtotal - COALESCE(i.discount, 0.0) AS net FROM invoices i WHERE i.settled = 1) SELECT merchant_id, COUNT(*) AS cnt, SUM(net) AS total_net, MAX(net) AS max_net FROM net_inv GROUP BY merchant_id",
        "SELECT id, merchant_id, category, subtotal, ROW_NUMBER() OVER (PARTITION BY category ORDER BY subtotal DESC, id ASC) AS cat_rn, SUM(subtotal) OVER (PARTITION BY merchant_id ORDER BY id ASC) AS running_merch_rev FROM invoices",
        "SELECT id, category, subtotal, RANK() OVER (ORDER BY subtotal DESC) AS global_rnk, LAG(subtotal, 1) OVER (ORDER BY id ASC) AS prev_sub FROM invoices WHERE settled = 1",
        "SELECT id, merchant_id, category, subtotal FROM invoices ORDER BY subtotal DESC, id ASC LIMIT 4",
        "SELECT id, mname, tier, region_id FROM merchants ORDER BY mname ASC, id ASC LIMIT 3 OFFSET 1",
    ]
    for ct in complex_templates:
        for rep in range(3):
            idx += 1
            if idx > 125:
                break
            v_name = f"s10_torture_{idx:03d}"
            q = ct
            if rep == 1 and "LIMIT 4" in q:
                q = q.replace("LIMIT 4", "LIMIT 2")
            elif rep == 2 and "LIMIT 4" in q:
                q = q.replace("LIMIT 4", "LIMIT 6 OFFSET 1")
            views.append((v_name, f"CREATE VIEW {v_name} AS {q};"))

    assert len(views) == 125

    # 10A: Execute on SQLite (Standard Backfill)
    runner.run_batch(
        "Suite 10A (125 Torture-DML & Intermediate-Tx Views on SQLite Standard)",
        schema,
        views,
        seed,
        torture_mutations,
        dialect=Dialect.SQLITE,
    )

    # 10B: Execute on SQLite (Incremental Keyset/Batch Backfill)
    inc_views = [(f"inc_{n}", sql.replace(f"CREATE VIEW {n}", f"CREATE VIEW inc_{n}")) for n, sql in views]
    runner.run_batch(
        "Suite 10B (125 Torture-DML & Intermediate-Tx Views on SQLite Incremental Backfill)",
        schema,
        inc_views,
        seed,
        torture_mutations,
        dialect=Dialect.SQLITE,
        incremental_backfill=True,
        batch_size=2,
    )

    # 10C: PostgreSQL statement-level maintenance (transpiled to SQLite offline)
    pg_row_views = [(f"pgr_{n}", sql.replace(f"CREATE VIEW {n}", f"CREATE VIEW pgr_{n}")) for n, sql in views]
    runner.run_batch(
        "Suite 10C (125 Torture-DML & Intermediate-Tx Views on PostgreSQL Statement-Level)",
        schema,
        pg_row_views,
        seed,
        torture_mutations,
        dialect=Dialect.POSTGRES,
    )

    # 10D: PostgreSQL statement-level maintenance & incremental backfill
    pg_stmt_views = [(f"pgs_{n}", sql.replace(f"CREATE VIEW {n}", f"CREATE VIEW pgs_{n}")) for n, sql in views]
    runner.run_batch(
        "Suite 10D (125 Torture-DML & Intermediate-Tx Views on PostgreSQL Statement-Level + Incremental)",
        schema,
        pg_stmt_views,
        seed,
        torture_mutations,
        dialect=Dialect.POSTGRES,
        incremental_backfill=True,
        batch_size=2,
    )

    # 10E: Execute on MySQL Triggers (Transpiled to SQLite)
    my_views = [(f"mys_{n}", sql.replace(f"CREATE VIEW {n}", f"CREATE VIEW mys_{n}")) for n, sql in views]
    runner.run_batch(
        "Suite 10E (125 Torture-DML & Intermediate-Tx Views on MySQL Dialect)",
        schema,
        my_views,
        seed,
        torture_mutations,
        dialect=Dialect.MYSQL,
        incremental_backfill=True,
        batch_size=2,
    )


# ==============================================================================
# SUITE 11: Comprehensive Unit Tests for All Generator & Manager Code Paths
# ==============================================================================

def run_suite_11_live_engine_50_view_battery_across_all_dialects(runner: MVTestRunner) -> None:
    """
    Executes the 50-view x 35-state verification battery AND `_run_live_manager_lifecycle_check`
    through `runner._open_backend_session(dialect)` and `_run_unified_50_view_battery` across all
    three dialects (`Dialect.SQLITE`, `Dialect.POSTGRES`, `Dialect.MYSQL`).
    When `POSTGRES_DSN`, `MYSQL_DSN`, or `SQLITE_COMPAT_ENGINE` is set, the corresponding dialect
    executes directly against that live database engine while the remaining dialects execute
    through the unified in-memory transpiled adapters.
    """
    dialect_configs: List[Tuple[Dialect, List[bool]]] = [
        (Dialect.SQLITE, [False, True]),
        (Dialect.POSTGRES, [False, True]),
        (Dialect.MYSQL, [False, True]),
    ]
    for dialect, mode_list in dialect_configs:
        if runner.skips_emulated(dialect, f"Suite 11 (Unified 50-View Battery and Manager Lifecycle {dialect.value.upper()})"):
            continue
        conn, cur, reset_sql, _, engine_label, close_fn = runner._open_backend_session(
            dialect, suite_tag=f"s11_{dialect.value}"
        )
        eff_reset = reset_sql or "DROP SCHEMA public CASCADE; CREATE SCHEMA public;"
        try:
            for inc_mode in mode_list:
                v_cnt, c_cnt = _run_unified_50_view_battery(
                    conn,
                    cur,
                    dialect,
                    inc_mode=inc_mode,
                    label=f"s11_{dialect.value}",
                    reset_sql=eff_reset,
                )
                runner.total_views += v_cnt
                runner.total_assertions += c_cnt
                print(
                    f"  [PASS] Suite 11 (Unified 50-View Battery {dialect.value.upper()} inc={inc_mode}) [{engine_label}]: {v_cnt} views, {c_cnt} assertions"
                )
            mgr_checks = _run_live_manager_lifecycle_check(conn, cur, dialect)
            runner.total_assertions += mgr_checks
            print(
                f"  [PASS] Suite 11 (Unified Manager Lifecycle {dialect.value.upper()}) [{engine_label}]: {mgr_checks} assertions"
            )
        finally:
            close_fn()


@unittest.skipUnless(
    _sqlite_compat_engine() == "sqlean",
    "native sqlean test; runs in the SQLITE_COMPAT_ENGINE=sqlean lane",
)
class SqleanStatisticsRefusalNativeTests(unittest.TestCase):
    """Native sqlean connection (stats extension enabled): VAR_*/STDDEV_* views
    are refused explicitly, and sqlean's own statistics still diverge from the
    engine-neutral exact definition.

    The second half is the strict canary behind the refusal: it FAILS when the
    divergence disappears or changes (sqlean aligning with the SQL standard), the
    cue to drop the refusal (or, long term, to reproduce sqlean's algorithm)."""

    @staticmethod
    def _connect() -> Any:
        import sqlean  # type: ignore

        sqlean.extensions.enable_all()
        conn = sqlean.connect(":memory:", isolation_level=None)
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT NOT NULL, v REAL)")
        return conn

    def test_registration_refuses_sqlean_statistics_and_accepts_the_rest(self) -> None:
        conn = self._connect()
        self.assertEqual(
            detect_engine_version(conn).sqlite_nonstandard_statistics,
            frozenset({"var_pop", "var_samp", "stddev_pop", "stddev_samp"}),
        )
        # The statistics refusal is the reported one under the default AND under
        # each floating-point opt-in: no code lifts it, so the default float
        # refusal (whose remedies are those codes) must not hide it.
        opt_ins: Tuple[Tuple[str, ...], ...] = (
            (), ("FLOAT_REASSOCIATION_ALLOWED",), ("FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED",),
        )
        for kwargs in ({"dialect": Dialect.SQLITE}, {"engine_version": "sqlite:3.50.4"}):
            mgr = MaterializedViewManager(conn, **kwargs)
            for fn in ("VAR_POP", "VAR_SAMP", "STDDEV_POP", "STDDEV_SAMP"):
                for ignore in (False, True):
                    for accepted in opt_ins:
                        with self.subTest(fn=fn, ignore_limitations=ignore, pinned=sorted(kwargs), accepted=accepted):
                            with self.assertRaisesRegex(UnsupportedMaterializedViewError, rf"{fn}\(v\).*stats_"):
                                mgr.register_view(
                                    f"CREATE VIEW sv_{fn.lower()} AS SELECT g, {fn}(v) AS s FROM t GROUP BY g;",
                                    ignore_limitations=ignore,
                                    accept_limitations=accepted,
                                )
        # Nothing was created by the refused registrations.
        # (sqlean and the manager's catalog have tables of their own.)
        self.assertEqual(
            conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('view', 'trigger') OR instr(name, 'sv_') > 0"
            ).fetchall(),
            [],
        )
        # Other views follow their own contract: SUM over REAL meets the default
        # float refusal, and its opt-in registers.
        mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
        sum_view = "CREATE VIEW sv_sum AS SELECT g, SUM(v) AS s FROM t GROUP BY g;"
        with self.assertRaisesRegex(UnsupportedMaterializedViewError, "FLOAT_PLAN_DEPENDENT_REFUSED"):
            mgr.register_view(sum_view)
        mgr.register_view(sum_view, accept_limitations=("FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED",))
        conn.execute("INSERT INTO t VALUES (1, 'a', 0.5)")
        self.assertEqual(conn.execute("SELECT g, s FROM sv_sum").fetchall(), [("a", 0.5)])

    def test_sqlean_stats_prefixed_functions_are_maintained_equal_to_the_view(self) -> None:
        """The working alternative named by the refusal: sqlean's `stats_*`
        names are not refused, and the maintained view equals the original one
        through INSERT/UPDATE/DELETE (native recompute with the connection's own
        function; writers must have the extension loaded, like the reader)."""
        conn = self._connect()
        mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
        for fn in ("stats_var_pop", "stats_var_samp", "stats_stddev_pop", "stats_stddev_samp"):
            mgr.register_view(f"CREATE VIEW sv_{fn} AS SELECT g, {fn}(v) AS s FROM t GROUP BY g;")
        steps = [
            ("INSERT INTO t VALUES (?, ?, ?)", row)
            for row in [(1, "a", 0.1), (2, "a", 0.2), (3, "a", 0.5), (4, "b", 1.0), (5, "b", 2.0)]
        ] + [("UPDATE t SET v = 0.7 WHERE id = ?", (1,)), ("DELETE FROM t WHERE id = ?", (5,))]
        for sql, params in steps:
            conn.execute(sql, params)
            for fn in ("stats_var_pop", "stats_var_samp", "stats_stddev_pop", "stats_stddev_samp"):
                self.assertEqual(
                    conn.execute(f"SELECT g, s FROM sv_{fn} ORDER BY g").fetchall(),
                    conn.execute(f"SELECT g, {fn}(v) FROM t GROUP BY g ORDER BY g").fetchall(),
                    (fn, sql, params),
                )

    def test_sqlean_statistics_still_diverge_from_the_exact_definition(self) -> None:
        from fractions import Fraction

        conn = self._connect()
        for row in [(1, "a", 0.1), (2, "a", 0.2), (3, "a", 0.5), (4, "b", 1.0)]:
            conn.execute("INSERT INTO t VALUES (?, ?, ?)", row)
        live = dict(
            (g, (vp, ss))
            for g, vp, ss in conn.execute("SELECT g, VAR_POP(v), STDDEV_SAMP(v) FROM t GROUP BY g")
        )
        # (a) sqlean.py >= 3.54 aligned with the SQL standard here: a sample
        # statistic of one value is NULL (earlier releases returned 0.0) ...
        self.assertEqual(live["b"], (0.0, None))
        # (a') ... and so is a statistic of no value (earlier releases: 0.0).
        self.assertEqual(
            conn.execute("SELECT VAR_POP(v), STDDEV_SAMP(v) FROM t WHERE 0").fetchone(), (None, None)
        )
        # (b) the streaming accumulation is not the correctly rounded variance.
        values = [Fraction(0.1), Fraction(0.2), Fraction(0.5)]
        mean = sum(values) / 3
        exact = float(sum((x - mean) ** 2 for x in values) / 3)
        self.assertNotEqual(live["a"][0], exact)
        # (b') ... and every function misses the exact definition on the probe's
        # rounding-sensitive input, which is what still flags them since (a)
        # stopped doing so.
        from matview.engines import _SQLITE_STATISTICS_EXPECTED, _SQLITE_STATISTICS_ROUNDING_PROBE

        for name, (_, _, expected, _) in _SQLITE_STATISTICS_EXPECTED.items():
            got = conn.execute(f"SELECT {name}(x) FROM ({_SQLITE_STATISTICS_ROUNDING_PROBE})").fetchone()[0]
            self.assertIsInstance(got, float, name)
            self.assertNotEqual(got, expected, name)


class TestGeneratorAndManagerCodePaths(unittest.TestCase):
    def test_01_read_only_mv_enforcement_and_manager_lifecycle(self) -> None:
        conn = sqlite3.connect(":memory:")
        mgr = MaterializedViewManager(conn, dialect="sqlite")
        mgr.apply_schema_ddl(
            """
            CREATE TABLE items (id INTEGER PRIMARY KEY, category TEXT, price REAL);
            INSERT INTO items VALUES (1, 'book', 15.0), (2, 'book', 25.0), (3, 'game', 60.0);
            """
        )
        item_summary_ddl = "CREATE VIEW item_summary AS SELECT category, COUNT(*) AS cnt, SUM(price) AS total FROM items GROUP BY category;"
        # Default: SUM over a REAL column is plan-dependent and refused, also
        # under ignore_limitations; nothing is installed by the refusal.
        for ignore in (False, True):
            with self.assertRaises(DiagnosedRefusal) as refused:
                mgr.register_view(item_summary_ddl, ignore_limitations=ignore)
            self.assertEqual(refused.exception.diagnostic.code, "FLOAT_PLAN_DEPENDENT_REFUSED")
            self.assertTrue(refused.exception.diagnostic.remedies)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name LIKE '%item_summary%'").fetchone()[0], 0
        )
        plan = mgr.register_view(item_summary_ddl, accept_limitations=SQLITE_FLOAT_OPT_IN)
        self.assertEqual(
            [lim.code for lim in plan.limitations], ["FLOAT_REASSOCIATION_ALLOWED"]
        )
        self.assertEqual(plan.view_name, "item_summary")
        self.assertFalse(plan.view_name.startswith("__matview_"))
        self.assertIn("CREATE VIEW item_summary", plan.reader_view_ddl)
        self.assertEqual(plan.backing_table_name, "__matview_store_item_summary")

        # Reading from the read-only view works
        rows = conn.execute("SELECT category, cnt, total FROM item_summary ORDER BY category;").fetchall()
        self.assertEqual(rows, [("book", 2, 40.0), ("game", 1, 60.0)])

        # Direct INSERT / UPDATE / DELETE on the read-only view is blocked!
        for bad_dml in [
            "INSERT INTO item_summary VALUES ('music', 1, 10.0);",
            "UPDATE item_summary SET total = 999.0 WHERE category = 'book';",
            "DELETE FROM item_summary WHERE category = 'game';",
        ]:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(bad_dml)
        conn.close()

    def test_02_incremental_backfill_strategies_and_progress_callback(self) -> None:
        conn = sqlite3.connect(":memory:")
        mgr = MaterializedViewManager(conn, dialect="sqlite")
        mgr.apply_schema_ddl(
            """
            CREATE TABLE logs (id INTEGER PRIMARY KEY, svc TEXT, latency INTEGER);
            INSERT INTO logs VALUES (1, 'auth', 10), (2, 'auth', 20), (3, 'pay', 30), (4, 'pay', 40), (5, 'web', 50);
            """
        )
        # 1. pk_range_fold strategy (algebraic aggregate with single integer PK base table)
        progress_calls: List[Tuple[int, int]] = []
        p1 = mgr.register_view(
            "CREATE VIEW v_pk_fold AS SELECT svc, COUNT(*) AS cnt, SUM(latency) AS s_lat FROM logs GROUP BY svc;",
            incremental_backfill=True,
            batch_size=2,
            on_progress=lambda b, d: progress_calls.append((b, d)),
            accept_limitations=SQLITE_FLOAT_OPT_IN,
        )
        self.assertEqual(p1.incremental_backfill_spec.mode, "pk_range_fold")
        self.assertGreaterEqual(len(progress_calls), 2)
        self.assertEqual(
            conn.execute("SELECT svc, cnt, s_lat FROM v_pk_fold ORDER BY svc;").fetchall(),
            [("auth", 2, 30), ("pay", 2, 70), ("web", 1, 50)],
        )

        # Verify that incremental_backfill=True produces explicit cursor/loop SQL in generated statements
        p_full = generate_materialized_view(
            "CREATE TABLE logs (id INTEGER PRIMARY KEY, svc TEXT, latency INTEGER);",
            "CREATE VIEW v_pk_fold AS SELECT svc, COUNT(*) AS cnt, SUM(latency) AS s_lat FROM logs GROUP BY svc;",
            dialect="sqlite",
            incremental_backfill=False,
            accept_limitations=SQLITE_FLOAT_OPT_IN,
        )
        p_inc = generate_materialized_view(
            "CREATE TABLE logs (id INTEGER PRIMARY KEY, svc TEXT, latency INTEGER);",
            "CREATE VIEW v_pk_fold AS SELECT svc, COUNT(*) AS cnt, SUM(latency) AS s_lat FROM logs GROUP BY svc;",
            dialect="sqlite",
            incremental_backfill=True,
            batch_size=2,
            accept_limitations=SQLITE_FLOAT_OPT_IN,
        )
        self.assertNotEqual(p_full.all_statements(), p_inc.all_statements())
        self.assertTrue(any("__mv_batches" in s for s in p_inc.get_populate_statements()))

        # 2. group_key_batch strategy (DISTINCT aggregate in Tier 1)
        p2 = mgr.register_view(
            "CREATE VIEW v_grp_batch AS SELECT svc, COUNT(DISTINCT latency) AS dl, SUM(latency) AS s_lat FROM logs GROUP BY svc;",
            incremental_backfill=True,
            batch_size=1,
            accept_limitations=SQLITE_FLOAT_OPT_IN,
        )
        self.assertEqual(p2.incremental_backfill_spec.mode, "group_key_batch")
        self.assertEqual(
            conn.execute("SELECT svc, dl, s_lat FROM v_grp_batch ORDER BY svc;").fetchall(),
            [("auth", 2, 30), ("pay", 2, 70), ("web", 1, 50)],
        )

        # 3. offset_batch strategy (composite PK base table projection)
        mgr.apply_schema_ddl(
            """
            CREATE TABLE comp_items (a INTEGER, b INTEGER, val TEXT, PRIMARY KEY (a, b));
            INSERT INTO comp_items VALUES (1, 1, 'x'), (1, 2, 'y'), (2, 1, 'z');
            """
        )
        p3 = mgr.register_view(
            "CREATE VIEW v_off_batch AS SELECT a, b, val FROM comp_items;",
            incremental_backfill=True,
            batch_size=1,
        )
        self.assertEqual(p3.incremental_backfill_spec.mode, "offset_batch")
        self.assertEqual(
            conn.execute("SELECT a, b, val FROM v_off_batch ORDER BY a, b;").fetchall(),
            [(1, 1, "x"), (1, 2, "y"), (2, 1, "z")],
        )
        conn.close()

    def test_03_manager_sync_views_bulk_changes_and_schema_migration(self) -> None:
        conn = sqlite3.connect(":memory:")
        mgr = MaterializedViewManager(conn, dialect="sqlite")
        mgr.apply_schema_ddl(
            """
            CREATE TABLE products (id INTEGER PRIMARY KEY, dept TEXT, price REAL);
            INSERT INTO products VALUES (1, 'elec', 100.0), (2, 'elec', 200.0), (3, 'home', 50.0);
            """
        )
        status1 = mgr.sync_views(
            [
                "CREATE VIEW v_dept AS SELECT dept, COUNT(*) AS cnt, SUM(price) AS sum_p FROM products GROUP BY dept;",
                "CREATE VIEW v_expensive AS SELECT id, dept, price FROM products WHERE price >= 100.0;",
            ],
            accept_limitations=SQLITE_FLOAT_OPT_IN,
        )
        self.assertEqual(status1, {"v_dept": "created", "v_expensive": "created"})

        status2 = mgr.sync_views(
            [
                "CREATE VIEW v_dept AS SELECT dept, COUNT(*) AS cnt, SUM(price) AS sum_p FROM products GROUP BY dept;",
                "CREATE VIEW v_expensive AS SELECT id, dept, price FROM products WHERE price >= 150.0;",
            ],
            prune_removed=False,
            accept_limitations=SQLITE_FLOAT_OPT_IN,
        )
        self.assertEqual(status2["v_dept"], "unchanged")
        self.assertEqual(status2["v_expensive"], "updated")

        status3 = mgr.sync_views(
            ["CREATE VIEW v_dept AS SELECT dept, COUNT(*) AS cnt, SUM(price) AS sum_p FROM products GROUP BY dept;"],
            prune_removed=True,
            accept_limitations=SQLITE_FLOAT_OPT_IN,
        )
        self.assertEqual(status3["v_expensive"], "dropped")

        with mgr.bulk_changes():
            conn.execute("INSERT INTO products VALUES (4, 'elec', 300.0), (5, 'toys', 25.0);")
            conn.execute("DELETE FROM products WHERE id = 1;")
        self.assertEqual(
            conn.execute("SELECT dept, cnt, sum_p FROM v_dept ORDER BY dept;").fetchall(),
            [("elec", 2, 500.0), ("home", 1, 50.0), ("toys", 1, 25.0)],
        )

        mgr.apply_schema_ddl("ALTER TABLE products ADD COLUMN note TEXT DEFAULT 'ok';")
        conn.execute("INSERT INTO products (id, dept, price, note) VALUES (6, 'toys', 75.0, 'new');")
        self.assertEqual(
            conn.execute("SELECT dept, cnt, sum_p FROM v_dept ORDER BY dept;").fetchall(),
            [("elec", 2, 500.0), ("home", 1, 50.0), ("toys", 2, 100.0)],
        )
        conn.close()

    def test_04_engine_limitations_warnings_and_errors(self) -> None:
        schema = "CREATE TABLE t (id INT PRIMARY KEY, grp TEXT, val INT);"
        view = "CREATE VIEW v AS SELECT grp, COUNT(*) AS c FROM t GROUP BY grp;"

        # By default (ignore_limitations=False), MySQL raises EngineLimitationError due to TRUNCATE bypassing triggers
        with self.assertRaises(EngineLimitationError):
            generate_materialized_view(schema, view, dialect="mysql", ignore_limitations=False)

        # With ignore_limitations=True, accept_limitations=FLOAT_OPT_IN, MySQL emits EngineLimitationWarning and succeeds
        with warnings.catch_warnings(record=True) as w_rec:
            warnings.simplefilter("always", EngineLimitationWarning)
            plan = generate_materialized_view(schema, view, dialect="mysql", ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
            self.assertGreaterEqual(len(plan.limitations), 1)
            self.assertGreaterEqual(len(w_rec), 1)
            self.assertIn("CREATE ALGORITHM = TEMPTABLE VIEW", plan.reader_view_ddl)

    def test_05_non_deterministic_functions_and_right_full_join_lowering(self) -> None:
        schema = """
        CREATE TABLE a (id INTEGER PRIMARY KEY, k INTEGER, aval TEXT);
        CREATE TABLE b (id INTEGER PRIMARY KEY, k INTEGER, bval TEXT);
        """
        # Non-deterministic function rejection (raises EngineLimitationError by default; emits warning with ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
        with self.assertRaises(EngineLimitationError):
            generate_materialized_view(schema, "CREATE VIEW v_bad AS SELECT id, RANDOM() AS r FROM a;", dialect="sqlite")
        with warnings.catch_warnings(record=True) as w_nd:
            warnings.simplefilter("always", EngineLimitationWarning)
            p_nd = generate_materialized_view(
                schema,
                "CREATE VIEW v_bad AS SELECT id, RANDOM() AS r FROM a;",
                dialect="sqlite",
                ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
            )
            self.assertTrue(any(lim.code == "NONDETERMINISTIC_EXPR" for lim in p_nd.limitations))
            self.assertGreaterEqual(len(w_nd), 1)

        # RIGHT JOIN and FULL OUTER JOIN lowering + live execution verification
        conn = MaterializedViewManager.configure_sqlite_connection(sqlite3.connect(":memory:"))
        conn.executescript(schema)
        conn.executescript(
            """
            INSERT INTO a VALUES (1, 10, 'a1'), (2, 20, 'a2');
            INSERT INTO b VALUES (100, 20, 'b2'), (200, 30, 'b3');
            """
        )
        p_right = generate_materialized_view(
            schema,
            "CREATE VIEW v_right AS SELECT a.id AS aid, a.aval, b.id AS bid, b.bval FROM a RIGHT JOIN b ON a.k = b.k;",
            dialect="sqlite",
        )
        for st in p_right.all_statements():
            conn.execute(st)
        self.assertEqual(
            conn.execute("SELECT aid, aval, bid, bval FROM v_right ORDER BY bid;").fetchall(),
            [(2, "a2", 100, "b2"), (None, None, 200, "b3")],
        )

        p_full = generate_materialized_view(
            schema,
            "CREATE VIEW v_full AS SELECT a.k AS ak, a.aval, b.k AS bk, b.bval FROM a FULL OUTER JOIN b ON a.k = b.k;",
            dialect="sqlite",
        )
        for st in p_full.all_statements():
            conn.execute(st)
        conn.execute("INSERT INTO a VALUES (3, 30, 'a3');")
        conn.execute("DELETE FROM b WHERE id = 100;")
        self.assertEqual(
            sorted(conn.execute("SELECT ak, aval, bk, bval FROM v_full;").fetchall(), key=lambda x: str(x)),
            sorted([(10, "a1", None, None), (20, "a2", None, None), (30, "a3", 30, "b3")], key=lambda x: str(x)),
        )
        conn.close()

    def test_06_cli_interface_end_to_end(self) -> None:
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as tmpdir:
            schema_path = os.path.join(tmpdir, "schema.sql")
            view_path = os.path.join(tmpdir, "view.sql")
            with open(schema_path, "w", encoding="utf-8") as f:
                f.write("CREATE TABLE t (id INTEGER PRIMARY KEY, grp TEXT, val INTEGER);\n")
            with open(view_path, "w", encoding="utf-8") as f:
                f.write("CREATE VIEW v_cli AS SELECT grp, COUNT(*) AS cnt, SUM(val) AS sv FROM t GROUP BY grp;\n")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "--schema", schema_path,
                        "--view", view_path,
                        "--dialect", "postgres",
                        "--incremental-backfill",
                        "--batch-size", "500",
                    ]
                )
            self.assertEqual(rc, 0)
            generated = buf.getvalue()
            self.assertIn("__matview_store_v_cli", generated)
            self.assertIn("DO $$", generated)

    def test_07_unified_multi_dialect_test_infrastructure_parity(self) -> None:
        """
        Verifies that the unified test runner (`MVTestRunner._open_backend_session`,
        `MVTestRunner.run_batch`, and `_run_live_manager_lifecycle_check`) executes the
        exact same code path across SQLite, PostgreSQL (row-level & transition tables),
        and MySQL even when running purely in-memory without external servers.
        """
        runner = MVTestRunner()
        schema = "CREATE TABLE u_items (id INTEGER PRIMARY KEY, grp TEXT, val REAL, qty INTEGER);"
        seed = ["INSERT INTO u_items VALUES (1, 'a', 10.0, 2), (2, 'b', 20.0, 4);"]
        views = [
            (
                "v_u_alg",
                "CREATE VIEW v_u_alg AS SELECT grp, COUNT(*) AS c, SUM(val) AS sv, TOTAL(val) AS tv FROM u_items GROUP BY grp;",
            ),
            (
                "v_u_win",
                "CREATE VIEW v_u_win AS SELECT id, grp, val, CASE WHEN ROW_NUMBER() OVER (PARTITION BY grp ORDER BY id ASC) = 1 THEN -1 ELSE LAG(qty, 1) OVER (PARTITION BY grp ORDER BY id ASC) END AS prev_q FROM u_items;",
            ),
        ]
        mutations = [
            ("ins", "INSERT INTO u_items VALUES (3, 'a', 30.0, 6);"),
            ("tx_begin", "BEGIN;"),
            ("upd", "UPDATE u_items SET val = val + 5.0 WHERE grp = 'a';"),
            ("tx_commit", "COMMIT;"),
        ]
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            for inc_mode in (False, True):
                runner.run_batch(
                    f"UnifiedParityCheck({dialect.value},inc={inc_mode})",
                    schema,
                    views,
                    seed,
                    mutations,
                    dialect=dialect,
                    incremental_backfill=inc_mode,
                    batch_size=1,
                )
            conn, cur, _, _, _, close_fn = runner._open_backend_session(dialect, suite_tag=f"u_mgr_{dialect.value}")
            try:
                checks = _run_live_manager_lifecycle_check(conn, cur, dialect)
                self.assertGreaterEqual(checks, 14)
            finally:
                close_fn()

    def test_08_pull_schema_from_existing_database_across_all_dialects(self) -> None:
        """
        Exercises pulling base table schemas directly from existing databases across
        SQLite, PostgreSQL, and MySQL via `introspect_database_schemas`,
        `generate_materialized_view(conn, ...)`, `generate_materialized_views(conn, ...)`,
        `MaterializedViewManager.fetch_schema()`, and CLI `--db` without `--schema`.
        """
        runner = MVTestRunner()
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            conn, cur, reset_sql, _, _, close_fn = runner._open_backend_session(
                dialect, suite_tag=f"pull_schema_{dialect.value}"
            )
            try:
                if reset_sql:
                    for r_st in [s.strip() for s in reset_sql.split(";") if s.strip()]:
                        cur.execute(r_st + ";")
                str_t = "VARCHAR(64)" if dialect == Dialect.MYSQL else "TEXT"
                flt_t = "DOUBLE PRECISION" if dialect in (Dialect.POSTGRES, Dialect.MYSQL) else "REAL"
                cur.execute(
                    f"CREATE TABLE parent_orgs (id INTEGER PRIMARY KEY, name {str_t} NOT NULL);"
                )
                cur.execute(
                    f"CREATE TABLE child_members ("
                    f"org_id INTEGER NOT NULL, "
                    f"member_id INTEGER NOT NULL, "
                    f"role {str_t} NOT NULL, "
                    f"dues {flt_t} NOT NULL, "
                    f"PRIMARY KEY (org_id, member_id), "
                    f"FOREIGN KEY (org_id) REFERENCES parent_orgs(id) ON DELETE CASCADE"
                    f");"
                )
                cur.execute("INSERT INTO parent_orgs VALUES (1, 'Alpha'), (2, 'Beta');")
                cur.execute(
                    "INSERT INTO child_members VALUES (1, 10, 'admin', 50.0), (1, 11, 'dev', 30.0), (2, 20, 'dev', 40.0);"
                )

                # 1. Direct schema introspection via introspect_database_schemas
                pulled = introspect_database_schemas(conn, dialect=dialect)
                self.assertIn("parent_orgs", {k.lower() for k in pulled})
                self.assertIn("child_members", {k.lower() for k in pulled})
                cm_schema = next(v for k, v in pulled.items() if k.lower() == "child_members")
                self.assertEqual({c.name.lower() for c in cm_schema.columns.values() if c.primary_key}, {"org_id", "member_id"})
                self.assertIn("ON DELETE CASCADE", cm_schema.fk_cascade_actions)

                # 2. On MySQL, foreign key ON DELETE CASCADE pulled from the live database triggers EngineLimitationError
                if dialect == Dialect.MYSQL:
                    with self.assertRaises(EngineLimitationError):
                        generate_materialized_view(
                            conn,
                            "CREATE VIEW v_pulled_fk AS SELECT role, COUNT(*) AS cnt FROM child_members GROUP BY role;",
                            dialect=dialect,
                            ignore_limitations=False,
                        )

                # 3. Compile & execute single view and multi-view bundle by pulling schema directly from `conn`
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", EngineLimitationWarning)
                    plans = generate_materialized_views(
                        conn,
                        [
                            "CREATE VIEW v_pulled_role AS SELECT role, COUNT(*) AS cnt, SUM(dues) AS total_dues FROM child_members GROUP BY role;",
                            "CREATE VIEW v_pulled_join AS SELECT p.name AS org_name, COUNT(c.member_id) AS m_cnt, SUM(c.dues) AS org_dues FROM parent_orgs p LEFT JOIN child_members c ON p.id = c.org_id GROUP BY p.name;",
                        ],
                        dialect=dialect,
                        ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
                    )
                for p in plans:
                    for st in p.all_statements():
                        cur.execute(st)
                _verify_external_db_mv(
                    cur,
                    "v_pulled_role",
                    "SELECT role, COUNT(*) AS cnt, SUM(dues) AS total_dues FROM child_members GROUP BY role",
                    f"pull_schema:{dialect.value}:role_init",
                )
                _verify_external_db_mv(
                    cur,
                    "v_pulled_join",
                    "SELECT p.name AS org_name, COUNT(c.member_id) AS m_cnt, SUM(c.dues) AS org_dues FROM parent_orgs p LEFT JOIN child_members c ON p.id = c.org_id GROUP BY p.name",
                    f"pull_schema:{dialect.value}:join_init",
                )

                # 4. Alter table in database, pull updated schema from `conn`, and compile a view using the new column
                cur.execute("ALTER TABLE parent_orgs ADD COLUMN bonus INTEGER DEFAULT 5;")
                cur.execute("INSERT INTO parent_orgs (id, name, bonus) VALUES (3, 'Gamma', 15);")
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", EngineLimitationWarning)
                    p_after_alter = generate_materialized_view(
                        conn,
                        "CREATE VIEW v_pulled_bonus AS SELECT name, bonus FROM parent_orgs WHERE bonus >= 10;",
                        dialect=dialect,
                        ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
                    )
                for st in p_after_alter.all_statements():
                    cur.execute(st)
                _verify_external_db_mv(
                    cur,
                    "v_pulled_bonus",
                    "SELECT name, bonus FROM parent_orgs WHERE bonus >= 10",
                    f"pull_schema:{dialect.value}:after_alter",
                )
            finally:
                close_fn()

        # 5. CLI `--db <sqlite_file>` without `--schema` (pulls schema from existing SQLite file)
        import io
        from contextlib import redirect_stderr, redirect_stdout
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "existing.db")
            sq_c = sqlite3.connect(db_path)
            sq_c.execute("CREATE TABLE cli_sensors (id INTEGER PRIMARY KEY, zone TEXT NOT NULL, temp REAL NOT NULL);")
            sq_c.execute("INSERT INTO cli_sensors VALUES (1, 'north', 21.5), (2, 'north', 23.5);")
            sq_c.commit()
            sq_c.close()

            zone_view = "CREATE VIEW v_zone_temp AS SELECT zone, COUNT(*) AS n, AVG(temp) AS avg_t FROM cli_sensors GROUP BY zone;"
            # Default: AVG over a REAL column is refused (plan-dependent float
            # result) and nothing is applied.
            buf = io.StringIO()
            with redirect_stdout(buf), redirect_stderr(io.StringIO()) as err:
                rc = cli_main(["--db", db_path, "--view", zone_view, "--apply"])
            self.assertEqual(rc, 2)
            cli_out = buf.getvalue() + err.getvalue()
            self.assertIn("View 'v_zone_temp' refused: AVG(temp)", cli_out)
            self.assertIn("--accept-limitation FLOAT_REASSOCIATION_ALLOWED", cli_out)
            sq_c2 = sqlite3.connect(db_path)
            self.assertEqual(
                sq_c2.execute("SELECT COUNT(*) FROM sqlite_master WHERE name LIKE '%v_zone_temp%'").fetchone()[0], 0
            )
            sq_c2.close()
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "--db", db_path,
                        "--view", zone_view,
                        "--accept-limitation", "FLOAT_REASSOCIATION_ALLOWED",
                        "--apply",
                    ]
                )
            self.assertEqual(rc, 0)
            sq_c2 = sqlite3.connect(db_path)
            rows = sq_c2.execute("SELECT zone, n, avg_t FROM v_zone_temp;").fetchall()
            sq_c2.close()
            self.assertEqual(rows, [("north", 2, 22.5)])

    def test_09_differential_fuzzer_multi_seed_and_reproducibility(self) -> None:
        """
        Tests that DifferentialSQLFuzzer is deterministically reproducible for any given seed
        and verifies additional multi-seed random schemas, views, and DML sequences across
        SQLite, PostgreSQL, and MySQL.
        """
        f1 = DifferentialSQLFuzzer(seed=987654321)
        f2 = DifferentialSQLFuzzer(seed=987654321)
        for d in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            self.assertEqual(f1.generate_scenario(1, d), f2.generate_scenario(1, d))

        local_runner = MVTestRunner()
        for extra_seed in (1337, 424242):
            fz = DifferentialSQLFuzzer(seed=extra_seed)
            for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
                schema, views, seed_sqls, muts = fz.generate_scenario(1, dialect)
                local_runner.run_batch(
                    f"UnitFuzz(seed={extra_seed},{dialect.value})",
                    schema,
                    views[:12],
                    seed_sqls,
                    muts[:12],
                    dialect=dialect,
                )
        # Views refused by name (sqlean's own statistics) are generated and
        # checked for the refusal, but not installed.
        self.assertGreaterEqual(local_runner.total_views + local_runner.sqlean_statistics_refusals, 72)

    @engine_independent
    def test_09b_fuzzer_tolerates_only_the_known_mysql_false_refusal(self) -> None:
        fuzzer = DifferentialSQLFuzzer(seed=20261106)
        schema, views, seed_sqls, _ = fuzzer.generate_scenario(1, Dialect.MYSQL)
        # A server reports its string columns with a collation, which is what
        # sends this view to the full refresh (and to the false refusal).
        schema = schema.replace("TEXT", "VARCHAR(191) COLLATE utf8mb4_unicode_ci")
        (name, items), = fuzzer.mysql_false_refusals.items()
        ddl = dict(views)[name]
        mysql = parse_engine_version(Dialect.MYSQL)

        def refusal_of(view_ddl: str) -> UnsupportedMaterializedViewError:
            with self.assertRaises(UnsupportedMaterializedViewError) as raised:
                _compile_plan_for_test(schema, view_ddl, dialect=Dialect.MYSQL, engine_version=mysql)
            return raised.exception

        known = refusal_of(ddl)
        self.assertTrue(_is_expected_fuzz_refusal(known, name, items, mysql))
        # Same refusal, but not a declared view / other reason list / other engine.
        mariadb = parse_engine_version(Dialect.MYSQL, "11.4.2-MariaDB")
        self.assertTrue(mariadb.is_mariadb)
        self.assertFalse(_is_expected_fuzz_refusal(known, name, None, mysql))
        self.assertFalse(_is_expected_fuzz_refusal(known, name, items[:1], mysql))
        self.assertFalse(_is_expected_fuzz_refusal(known, name, items, mariadb))
        # Another float refusal under the declared name still fails the run:
        # allowing "any float refusal" would be caught here.
        other_ddl = ddl.replace("FROM u GROUP BY k", "FROM (SELECT k, SUM(v) AS v FROM u GROUP BY k) d GROUP BY k")
        self.assertNotEqual(other_ddl, ddl)
        self.assertFalse(_is_expected_fuzz_refusal(refusal_of(other_ddl), name, items, mysql))

        runner = MVTestRunner()
        if runner.mysql_dsn:
            return  # the batches below exercise the offline (emulated MySQL) wiring
        batch = dict(dialect=Dialect.MYSQL, expected_refusals=fuzzer.mysql_false_refusals)
        runner.run_batch("ExpectedRefusal", schema, [(name, ddl)], seed_sqls, [], **batch)
        self.assertEqual((runner.expected_fuzz_refusals, runner.total_views), (1, 0))
        with self.assertRaises(UnsupportedMaterializedViewError):
            runner.run_batch("OtherRefusal", schema, [(name, other_ddl)], seed_sqls, [], **batch)

    def test_10_fuzz_regression_corpus_invariants(self) -> None:
        """
        Verifies the structural invariants of every entry in the fuzzing regression corpus:
        - Corpus #1 compiles as ALGEBRAIC_DELTA with pure-SQLite bitwise expressions.
        - Corpus #2 includes deterministic ORDER BY in every offset_batch incremental backfill loop.
        - Corpus #3 preserves unsigned MySQL BIT_OR/BIT_XOR and BIT_AND empty-set identities with explicitly unsigned CAST literals in COALESCE.
        - Corpus #4 parses FILTER (WHERE ...) with balanced parentheses and compiles as ALGEBRAIC_DELTA.
        """
        corpus = {c["id"]: c for c in get_fuzz_regression_corpus()}
        self.assertGreaterEqual(len(corpus), 4)

        # Corpus 1: pure-SQLite bitwise expressions in group_key_batch
        c1 = corpus["corpus_01_sqlite_bitwise_distinct_and_delete_recompute"]
        p1 = generate_materialized_view(
            c1["schema"], c1["views"][0][1], dialect=Dialect.SQLITE, incremental_backfill=True, batch_size=2,
            accept_limitations=SQLITE_FLOAT_OPT_IN,
        )
        self.assertEqual(p1.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
        self.assertIn(">> 0) & 1", "\n".join(p1.initial_populate_sqls))

        # Corpus 2: deterministic ORDER BY in PostgreSQL and MySQL offset_batch loops
        c2 = corpus["corpus_02_pg_mysql_offset_join_and_group_order" if "corpus_02_pg_mysql_offset_join_and_group_order" in corpus else "corpus_02_pg_mysql_offset_batch_left_join_and_group_order"]
        for d in (Dialect.POSTGRES, Dialect.MYSQL):
            for _, vddl in c2["views"]:
                p2 = generate_materialized_view(
                    c2["schema"], vddl, dialect=d, incremental_backfill=True, batch_size=2, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN
                )
                for pop_sql in p2.initial_populate_sqls:
                    if "OFFSET" in pop_sql.upper():
                        self.assertIn("ORDER BY 1, 2", pop_sql.upper())

        # Corpus 3: MySQL empty-set bitwise identity in reader view
        c3 = corpus["corpus_03_mysql_empty_set_and_all_null_bitwise_identity"]
        p3 = generate_materialized_view(
            c3["schema"], c3["views"][0][1], dialect=Dialect.MYSQL, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN
        )
        self.assertIn("COALESCE(bx, CAST(0 AS UNSIGNED)) AS bx", p3.reader_view_ddl)
        self.assertIn("COALESCE(bo, CAST(0 AS UNSIGNED)) AS bo", p3.reader_view_ddl)
        self.assertIn("COALESCE(ba, CAST(18446744073709551615 AS UNSIGNED)) AS ba", p3.reader_view_ddl)

        # Corpus 4: FILTER (WHERE ...) compiles as ALGEBRAIC_DELTA
        c4 = corpus["corpus_04_filter_where_greedy_regex_algebraic_delta"]
        for d in (Dialect.SQLITE, Dialect.POSTGRES):
            p4 = generate_materialized_view(c4["schema"], c4["views"][0][1], dialect=d, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
            self.assertEqual(p4.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)

        # Corpus 5: PostgreSQL statement-level function & trigger names strictly <= 62 chars and distinct
        c5 = corpus["corpus_05_pg_63char_identifier_truncation_collision"]
        p5 = generate_materialized_view(
            c5["schema"], c5["views"][0][1], dialect=Dialect.POSTGRES,
            accept_limitations=FLOAT_OPT_IN,
        )
        self.assertEqual(len(set(p5.function_names)), len(p5.function_names))
        self.assertEqual(len(set(p5.trigger_names)), len(p5.trigger_names))
        for fn_n in p5.function_names:
            self.assertLessEqual(len(fn_n), 62, f"Function name too long: {fn_n}")
        for tr_n in p5.trigger_names:
            self.assertLessEqual(len(tr_n), 62, f"Trigger name too long: {tr_n}")

        # Corpus 6: a NULL left side never reaches MariaDB's NOT IN (SELECT ...)
        # in trigger SQL; MySQL runs the view's own predicate.
        c6 = corpus["corpus_06_mariadb_not_in_subquery_empty_transition_with_null_lhs"]
        for version, guarded in (("mariadb-11.8", True), ("mysql-8.4", False)):
            p6 = generate_materialized_view(
                c6["schema"], c6["views"][0][1], dialect=Dialect.MYSQL, engine_version=parse_engine_version(version),
                ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
            )
            for tr_ddl in p6.trigger_ddls:
                self.assertIn("PARENT_ID NOT IN (SELECT", tr_ddl.upper())
                self.assertEqual("CASE WHEN (PARENT_ID) IS NULL THEN IF(EXISTS (SELECT" in tr_ddl.upper(), guarded, tr_ddl)

    def test_postgres_nested_case_result_types_follow_native_common_type(self) -> None:
        schema = """
        CREATE TABLE case_types (
            id INTEGER PRIMARY KEY,
            qty INTEGER,
            wide_qty BIGINT,
            exact_qty NUMERIC(18, 4)
        );
        """
        schemas = parse_table_schema(schema)
        view = parse_view_definition(
            """
            CREATE VIEW case_results AS
            SELECT
                (CASE WHEN qty IS NULL THEN 1
                      ELSE (CASE WHEN qty IS NULL THEN 4 ELSE qty END)
                 END) AS integer_case,
                (CASE WHEN wide_qty IS NULL THEN 1 ELSE wide_qty END) AS bigint_case,
                (CASE WHEN exact_qty IS NULL THEN 1 ELSE exact_qty END) AS numeric_case
            FROM case_types;
            """,
            known_tables={name.lower() for name in schemas},
        )
        compiler = IncrementalViewCompiler(schemas, view, dialect=Dialect.POSTGRES)
        inferred = {
            item.alias: compiler._infer_expr_storage_type(item)
            for item in compiler.view.select_items
        }
        self.assertEqual(inferred["integer_case"], "INTEGER")
        self.assertEqual(inferred["bigint_case"], "BIGINT")
        self.assertEqual(inferred["numeric_case"], "NUMERIC")

    def test_mysql_live_schema_introspection_preserves_decimal_avg_scale(self) -> None:
        class FakeCursor:
            def __init__(self) -> None:
                self.sql = ""

            def execute(self, sql: str) -> None:
                self.sql = sql

            def fetchall(self) -> list[tuple[Any, ...]]:
                if "referential_constraints" in self.sql:
                    return []
                if "information_schema.columns" in self.sql:
                    return [
                        ("decimal_events", "id", "bigint", "NO", "PRI", "bigint"),
                        ("decimal_events", "tenant", "int", "NO", "", "int"),
                        ("decimal_events", "amount", "decimal", "NO", "", "decimal(20,12)"),
                    ]
                return []

        class FakeConnection:
            def cursor(self) -> FakeCursor:
                return FakeCursor()

        schemas = introspect_database_schemas(FakeConnection(), dialect=Dialect.MYSQL)
        amount_type = schemas["decimal_events"].columns["amount"].data_type
        self.assertEqual(amount_type, "DECIMAL(20,12)")

        view = parse_view_definition(
            """
            CREATE VIEW decimal_avg AS
            SELECT e.tenant, AVG(e.amount) AS avg_amount
            FROM decimal_events e
            GROUP BY e.tenant;
            """,
            known_tables={name.lower() for name in schemas},
        )
        compiler = IncrementalViewCompiler(
            schemas, view, dialect=Dialect.MYSQL, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN
        )
        avg_item = next(
            item for item in compiler.view.select_items if item.alias == "avg_amount"
        )
        self.assertEqual(compiler._exact_numeric_precision_scale("e.amount"), (20, 12))
        self.assertEqual(compiler._infer_expr_storage_type(avg_item), "DECIMAL(24, 16)")

    def test_11_independent_code_reviews_urgent_fixes(self) -> None:
        """
        Verifies all 11 urgent correctness, precision, concurrency, and robustness fixes
        identified across the 3 independent code reviews (reviews/1.md, reviews/2.md, reviews/3.md).
        """
        schema = """
            CREATE TABLE rev_items (
                tenant_id INTEGER NOT NULL,
                item_id INTEGER NOT NULL,
                category TEXT NOT NULL,
                price REAL NOT NULL,
                mask_64 INTEGER NOT NULL,
                PRIMARY KEY (tenant_id, item_id)
            );
        """

        # 1. Batch-size substitution in get_populate_statements must not corrupt user literals matching batch_size
        p_batch = generate_materialized_view(
            schema,
            "CREATE VIEW v_lit500 AS SELECT tenant_id, SUM(price) AS sp FROM rev_items WHERE price > 500 GROUP BY tenant_id;",
            dialect=Dialect.POSTGRES,
            incremental_backfill=True,
            batch_size=500, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        stmts_100 = p_batch.get_populate_statements(incremental_backfill=True, batch_size=100)
        joined_100 = "\n".join(stmts_100)
        self.assertIn("price > 500", joined_100)
        self.assertIn("__mv_batch_size BIGINT := 100", joined_100)

        # 2. _strip_sql_comments & _split_top_level handle PostgreSQL $$...$$ dollar-quoting and backtick identifiers
        raw_dq = "SELECT $$keep -- not a comment; /* also not */$$ AS a, `col--2,x` AS b -- strip this\nFROM t;"
        stripped_dq = _strip_sql_comments(raw_dq)
        self.assertIn("$$keep -- not a comment; /* also not */$$", stripped_dq)
        self.assertIn("`col--2,x`", stripped_dq)
        self.assertNotIn("strip this", stripped_dq)
        parts_dq = _split_top_level("$$a,b$$, `c,d`, 'e,f'", ",")
        self.assertEqual(len(parts_dq), 3)

        # 3. SELECT * and SELECT DISTINCT * on single-table views expand into Tier 1 ALGEBRAIC_DELTA
        p_star = generate_materialized_view(
            schema,
            "CREATE VIEW v_star AS SELECT * FROM rev_items WHERE price >= 10.0;",
            dialect=Dialect.SQLITE,
        )
        self.assertEqual(p_star.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
        self.assertEqual(p_star.user_columns, ("tenant_id", "item_id", "category", "price", "mask_64"))
        # And uses native composite primary key (tenant_id, item_id) without __mv_pk string concatenation
        self.assertIn("PRIMARY KEY (tenant_id, item_id)", p_star.backing_table_ddl)
        self.assertNotIn("__mv_pk ", p_star.backing_table_ddl)

        p_dist_star = generate_materialized_view(
            schema,
            "CREATE VIEW v_dist_star AS SELECT DISTINCT * FROM rev_items WHERE price >= 10.0;",
            dialect=Dialect.SQLITE,
        )
        self.assertEqual(p_dist_star.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)

        # 4. Native composite PKs on MySQL NOT NULL group columns and partial-PK projection views
        p_my_grp = generate_materialized_view(
            schema,
            "CREATE VIEW v_my_grp AS SELECT tenant_id, category, SUM(price) AS sp FROM rev_items GROUP BY tenant_id, category;",
            dialect=Dialect.MYSQL,
            ignore_limitations=True,
            accept_limitations=FLOAT_OPT_IN,
        )
        self.assertIn("PRIMARY KEY (tenant_id, category)", p_my_grp.backing_table_ddl)
        self.assertNotIn("__mv_pk ", p_my_grp.backing_table_ddl)

        p_proj_partial = generate_materialized_view(
            schema,
            "CREATE VIEW v_proj_partial AS SELECT tenant_id, price FROM rev_items WHERE price > 0;",
            dialect=Dialect.POSTGRES,
        )
        self.assertIn("PRIMARY KEY (tenant_id, __mv_pk_item_id)", p_proj_partial.backing_table_ddl)

        # 5. 63-bit SQLite BIT_AND, BIT_OR, BIT_XOR and nested parentheses in expressions
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema)
        v_bit64 = (
            "CREATE VIEW v_bit64 AS SELECT tenant_id, "
            "BIT_AND(COALESCE(mask_64, 0)) AS ba, "
            "BIT_OR(COALESCE(mask_64, 0)) AS bo, "
            "BIT_XOR(COALESCE(mask_64, 0)) AS bx "
            "FROM rev_items GROUP BY tenant_id;"
        )
        install_materialized_view_sqlite(conn, v_bit64)
        v1 = (1 << 52) | (1 << 40) | 7
        v2 = (1 << 60) | (1 << 40) | 3
        conn.execute("INSERT INTO rev_items VALUES (1, 10, 'A', 20.0, ?);", (v1,))
        conn.execute("INSERT INTO rev_items VALUES (1, 11, 'A', 30.0, ?);", (v2,))
        row_mv = conn.execute("SELECT ba, bo, bx FROM v_bit64 WHERE tenant_id = 1;").fetchone()
        self.assertEqual(row_mv, (v1 & v2, v1 | v2, v1 ^ v2))
        conn.execute("DELETE FROM rev_items WHERE tenant_id = 1 AND item_id = 10;")
        row_mv_after = conn.execute("SELECT ba, bo, bx FROM v_bit64 WHERE tenant_id = 1;").fetchone()
        self.assertEqual(row_mv_after, (v2, v2, v2))

        # 6. Variance & stddev on Postgres & MySQL use the engine's own
        # aggregate (recomputed after the group-row lock), never running
        # NUMERIC/DECIMAL sum-of-squares accumulators.
        p_pg_var = generate_materialized_view(
            schema,
            "CREATE VIEW v_pg_var AS SELECT tenant_id, SUM(price) AS s, VAR_POP(price) AS vp, STDDEV_SAMP(price) AS ss FROM rev_items GROUP BY tenant_id;",
            dialect=Dialect.POSTGRES, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        self.assertNotIn("__mv_sum2_", p_pg_var.backing_table_ddl)
        pg_var_triggers = "\n".join(p_pg_var.trigger_ddls)
        self.assertIn("SELECT VAR_POP(price ORDER BY rev_items.ctid)", pg_var_triggers)
        self.assertIn("SELECT STDDEV_SAMP(price ORDER BY rev_items.ctid)", pg_var_triggers)

        p_my_var = generate_materialized_view(
            schema,
            "CREATE VIEW v_my_var AS SELECT tenant_id, SUM(price) AS s, VAR_POP(price) AS vp FROM rev_items GROUP BY tenant_id;",
            dialect=Dialect.MYSQL,
            ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        self.assertNotIn("__mv_sum2_", p_my_var.backing_table_ddl)
        self.assertRegex("\n".join(p_my_var.trigger_ddls), r"SELECT SUM\(price\) AS s, VAR_POP\(price\) AS vp FROM rev_items .* LOCK IN SHARE MODE")

        # 7. strict=True raises StrictCompilationError on fallback to Tier 2 or Tier 3
        with self.assertRaises(StrictCompilationError):
            generate_materialized_view(
                schema,
                "CREATE VIEW v_t3 AS SELECT tenant_id, item_id, ROW_NUMBER() OVER (PARTITION BY tenant_id ORDER BY price) AS rn FROM rev_items;",
                dialect=Dialect.SQLITE,
                strict=True,
            )
        with self.assertRaises(StrictCompilationError):
            generate_materialized_view(
                schema,
                "CREATE VIEW v_t2 AS SELECT tenant_id, GROUP_CONCAT(category) AS gc FROM rev_items GROUP BY tenant_id;",
                dialect=Dialect.SQLITE,
                strict=True,
            )

        # 8, 9, 10, 11. Manager exception-safe bulk_changes(), check_schema_drift(), repair_view(), and CLI flags
        with tempfile.NamedTemporaryFile(suffix=".sqlite") as tmp:
            mgr = MaterializedViewManager(f"sqlite:///{tmp.name}")
            mgr.apply_schema_ddl(schema, auto_sync_views=False)
            mgr.conn.execute("INSERT INTO rev_items VALUES (1, 1, 'X', 100.0, 15);")
            mgr.conn.commit()
            mgr.register_view("CREATE VIEW v_star AS SELECT * FROM rev_items WHERE price >= 50.0;")
            self.assertEqual(mgr.check_schema_drift(), {"v_star": "ok"})

            # Exception inside bulk_changes() rolls back dirty DML and restores triggers cleanly
            with self.assertRaises(RuntimeError):
                with mgr.bulk_changes():
                    mgr.conn.execute("INSERT INTO rev_items VALUES (1, 2, 'Y', 200.0, 31);")
                    raise RuntimeError("simulated bulk failure")
            rows_after_abort = mgr.conn.execute("SELECT item_id, price FROM v_star;").fetchall()
            self.assertEqual(rows_after_abort, [(1, 100.0)])
            # And triggers are restored so subsequent normal DML works
            mgr.conn.execute("INSERT INTO rev_items VALUES (1, 3, 'Z', 300.0, 63);")
            mgr.conn.commit()
            rows_after_ins = mgr.conn.execute("SELECT item_id, price FROM v_star ORDER BY item_id;").fetchall()
            self.assertEqual(rows_after_ins, [(1, 100.0), (3, 300.0)])

            # Out-of-band schema change is detected by check_schema_drift() and repaired by repair_view()
            mgr.conn.execute("ALTER TABLE rev_items ADD COLUMN extra_note TEXT;")
            mgr.conn.commit()
            self.assertEqual(mgr.check_schema_drift(), {"v_star": "drifted"})
            rc_drift = cli_main(["--db", tmp.name, "--check-drift"])
            self.assertEqual(rc_drift, 1)
            rc_rep = cli_main(["--db", tmp.name, "--repair"])
            self.assertEqual(rc_rep, 0)
            self.assertEqual(mgr.check_schema_drift(), {"v_star": "ok"})
            mgr.conn.close()

    def test_12_engine_and_version_autodetection_and_subdialect_codegen(self) -> None:
        """
        Tests engine & version parsing (`parse_engine_version`), live database connection
        autodetection (`detect_engine_version`), subdialect differentiation (`sqlite`,
        `postgres`, `mysql`, `mariadb`), and version-specific optimal code generation.
        """
        # 1. parse_engine_version across diverse strings & subdialects
        ev_pg17 = parse_engine_version("postgres:17.2")
        self.assertEqual(ev_pg17.dialect, Dialect.POSTGRES)
        self.assertEqual(ev_pg17.subdialect, EngineSubdialect.POSTGRES)
        self.assertEqual(ev_pg17.version, (17, 2, 0))
        self.assertTrue(ev_pg17.supports_pg_statement_maintenance)
        self.assertTrue(ev_pg17.supports_pg_nulls_not_distinct)

        ev_pg14 = parse_engine_version("postgresql-14.11")
        self.assertEqual(ev_pg14.version, (14, 11, 0))
        self.assertTrue(ev_pg14.supports_pg_statement_maintenance)
        self.assertFalse(ev_pg14.supports_pg_nulls_not_distinct)

        ev_pg96 = parse_engine_version("pg9.6.24")
        self.assertEqual(ev_pg96.version, (9, 6, 24))
        self.assertFalse(ev_pg96.supports_pg_statement_maintenance)

        ev_maria = parse_engine_version("5.5.5-10.11.8-MariaDB-1:10.11.8+maria~ubu2204")
        self.assertEqual(ev_maria.dialect, Dialect.MYSQL)
        self.assertEqual(ev_maria.subdialect, EngineSubdialect.MARIADB)
        self.assertTrue(ev_maria.is_mariadb)
        self.assertEqual(ev_maria.version, (10, 11, 8))
        self.assertTrue(ev_maria.supports_mysql_window_functions)

        ev_my84 = parse_engine_version("mysql:8.4.2")
        self.assertEqual(ev_my84.dialect, Dialect.MYSQL)
        self.assertEqual(ev_my84.subdialect, EngineSubdialect.MYSQL)
        self.assertTrue(ev_my84.is_mysql)
        self.assertEqual(ev_my84.version, (8, 4, 2))
        self.assertTrue(ev_my84.supports_mysql_row_alias_upsert)

        ev_my57 = parse_engine_version("mysql:5.7.44")
        self.assertFalse(ev_my57.supports_mysql_window_functions)
        self.assertFalse(ev_my57.supports_mysql_row_alias_upsert)

        ev_sq320 = parse_engine_version("sqlite:3.20.0")
        self.assertFalse(ev_sq320.supports_sqlite_upsert)
        self.assertFalse(ev_sq320.supports_sqlite_window_functions)

        # 2. Live connection autodetection via detect_engine_version() without hint_dialect
        sq_conn = sqlite3.connect(":memory:")
        det_sq = detect_engine_version(sq_conn)
        self.assertEqual(det_sq.dialect, Dialect.SQLITE)
        self.assertEqual(det_sq.subdialect, EngineSubdialect.SQLITE)
        self.assertEqual(det_sq.version, sqlite3.sqlite_version_info[:3])
        sq_conn.close()

        tr_pg17 = TranspiledConnectionAdapter(Dialect.POSTGRES, engine_version="postgres:17.2")
        det_pg17 = detect_engine_version(tr_pg17)
        self.assertEqual(det_pg17.dialect, Dialect.POSTGRES)
        self.assertEqual(det_pg17.subdialect, EngineSubdialect.POSTGRES)
        self.assertEqual(det_pg17.version, (17, 2, 0))

        tr_maria11 = TranspiledConnectionAdapter(Dialect.MYSQL, engine_version="11.4.3-MariaDB-ubu2404")
        det_maria11 = detect_engine_version(tr_maria11)
        self.assertEqual(det_maria11.dialect, Dialect.MYSQL)
        self.assertEqual(det_maria11.subdialect, EngineSubdialect.MARIADB)
        self.assertEqual(det_maria11.version, (11, 4, 3))

        # Also test a generic DB-API 2.0 connection wrapper with NO .dialect attribute (probing via SQL)
        class _OpaqueDBWrapper:
            def __init__(self, inner: Any) -> None:
                self._inner = inner
            def cursor(self) -> Any:
                return self._inner.cursor()
            def commit(self) -> None:
                self._inner.commit()
            def rollback(self) -> None:
                self._inner.rollback()

        opaque_maria = _OpaqueDBWrapper(tr_maria11)
        det_opaque = detect_engine_version(opaque_maria)
        self.assertEqual(det_opaque.dialect, Dialect.MYSQL)
        self.assertEqual(det_opaque.subdialect, EngineSubdialect.MARIADB)
        self.assertEqual(det_opaque.version, (11, 4, 3))

        # 3. Version-specific code generation differences
        schema = """
            CREATE TABLE ev_sales (
                id INTEGER PRIMARY KEY,
                region VARCHAR(64),
                amount DOUBLE PRECISION NOT NULL
            );
        """
        view_sql = "CREATE VIEW v_ev_reg AS SELECT region, COUNT(*) AS c, SUM(amount) AS s FROM ev_sales GROUP BY region;"

        # PostgreSQL 14 vs PostgreSQL 17 on nullable GROUP BY column (`UNIQUE ... NULLS NOT DISTINCT`)
        p_pg14 = generate_materialized_view(schema, view_sql, engine_version="postgres:14.5", ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
        self.assertEqual(p_pg14.engine_version.version, (14, 5, 0))
        self.assertTrue(any("CREATE INDEX __matview_idx_v_ev_reg__grp ON" in d for d in p_pg14.index_ddls))
        self.assertFalse(any("NULLS NOT DISTINCT" in d for d in p_pg14.index_ddls))

        p_pg17 = generate_materialized_view(schema, view_sql, engine_version="postgres:17.1", ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
        self.assertEqual(p_pg17.engine_version.version, (17, 1, 0))
        self.assertTrue(
            any("CREATE UNIQUE INDEX __matview_idx_v_ev_reg__grp ON __matview_store_v_ev_reg (region) NULLS NOT DISTINCT;" in d for d in p_pg17.index_ddls)
        )
        self.assertIn("Engine: postgres 17.1.0", p_pg17.render_sql_script())

        # PostgreSQL maintenance is statement-level only: PostgreSQL < 11 (no
        # EXECUTE FUNCTION; < 10 has no transition tables) is refused.
        for old_pg in ("postgres:9.6", "postgres:10.23"):
            with self.assertRaises(EngineLimitationError) as ctx_old_pg:
                generate_materialized_view(schema, view_sql, engine_version=old_pg, accept_limitations=FLOAT_OPT_IN)
            self.assertIn("POSTGRES_VERSION_NO_STATEMENT_TRIGGERS", str(ctx_old_pg.exception))
        p_pg11 = generate_materialized_view(schema, view_sql, engine_version="postgres:11.0", accept_limitations=FLOAT_OPT_IN)
        self.assertIn("REFERENCING NEW TABLE", "\n".join(p_pg11.trigger_ddls))
        self.assertNotIn("FOR EACH ROW", "\n".join(p_pg11.trigger_ddls))

        # SQLite 3.20 (before 3.24 UPSERT) automatically selects GROUP_SCOPED_DELTA instead of ALGEBRAIC_DELTA
        p_sq320 = generate_materialized_view(schema, view_sql, engine_version="sqlite:3.20.0", accept_limitations=SQLITE_FLOAT_OPT_IN)
        self.assertEqual(p_sq320.strategy, MaintenanceStrategy.GROUP_SCOPED_DELTA)
        self.assertNotIn("ON CONFLICT", "\n".join(p_sq320.trigger_ddls))

        # Window functions on MySQL 5.7 or SQLite 3.24 raise EngineLimitationError
        win_view = "CREATE VIEW v_win AS SELECT id, region, ROW_NUMBER() OVER (PARTITION BY region ORDER BY id) AS rn FROM ev_sales;"
        with self.assertRaises(EngineLimitationError) as ctx_my57:
            generate_materialized_view(schema, win_view, engine_version="mysql:5.7")
        self.assertIn("MYSQL_VERSION_NO_WINDOW_FUNC", str(ctx_my57.exception))

        with self.assertRaises(EngineLimitationError) as ctx_sq324:
            generate_materialized_view(schema, win_view, engine_version="sqlite:3.24.0")
        self.assertIn("SQLITE_VERSION_NO_WINDOW_FUNC", str(ctx_sq324.exception))

        # 4. MaterializedViewManager autodetects dialect & version when no dialect is passed
        mgr_pg17 = MaterializedViewManager(tr_pg17)
        self.assertEqual(mgr_pg17.dialect, Dialect.POSTGRES)
        self.assertEqual(mgr_pg17.subdialect, EngineSubdialect.POSTGRES)
        self.assertEqual(mgr_pg17.engine_version.version, (17, 2, 0))
        mgr_pg17.apply_schema_ddl(schema, auto_sync_views=False)
        tr_pg17.execute("INSERT INTO ev_sales VALUES (1, 'EU', 10.0), (2, NULL, 25.0);")
        plan_reg = mgr_pg17.register_view(view_sql, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
        self.assertEqual(plan_reg.engine_version.version, (17, 2, 0))
        self.assertTrue(any("NULLS NOT DISTINCT" in d for d in plan_reg.index_ddls))
        tr_pg17.execute("INSERT INTO ev_sales VALUES (3, NULL, 15.0);")
        rows_pg17 = tr_pg17.execute("SELECT region, c, s FROM v_ev_reg ORDER BY c;").fetchall()
        self.assertEqual(rows_pg17, [("EU", 1, 10.0), (None, 2, 40.0)])
        tr_pg17.close()

        mgr_maria = MaterializedViewManager(tr_maria11, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
        self.assertEqual(mgr_maria.dialect, Dialect.MYSQL)
        self.assertEqual(mgr_maria.subdialect, EngineSubdialect.MARIADB)
        self.assertEqual(mgr_maria.engine_version.version, (11, 4, 3))
        mgr_maria.apply_schema_ddl(schema, auto_sync_views=False)
        plan_maria = mgr_maria.register_view(view_sql)
        self.assertEqual(plan_maria.subdialect, EngineSubdialect.MARIADB)
        self.assertIn("Engine: mariadb 11.4.3", plan_maria.render_sql_script())
        tr_maria11.close()

        # 5. CLI --engine-version and versioned --dialect flags
        rc_ev = cli_main([
            "--schema", schema,
            "--view", view_sql,
            "--engine-version", "postgres:17.2",
            "--ignore-limitations",
        ])
        # SUM over DOUBLE PRECISION: refused by default (exit 2), even with
        # --ignore-limitations; --accept-limitation FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED
        # selects the full refresh and FLOAT_REASSOCIATION_ALLOWED the relaxed mode.
        self.assertEqual(rc_ev, 2)
        rc_ev = cli_main([
            "--schema", schema,
            "--view", view_sql,
            "--engine-version", "postgres:17.2",
            "--ignore-limitations",
            "--accept-limitation", "FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED",
        ])
        self.assertEqual(rc_ev, 0)
        rc_ev = cli_main([
            "--schema", schema,
            "--view", view_sql,
            "--engine-version", "postgres:17.2",
            "--ignore-limitations",
            "--accept-limitation", "FLOAT_REASSOCIATION_ALLOWED",
        ])
        self.assertEqual(rc_ev, 0)
        rc_maria = cli_main([
            "--schema", schema,
            "--view", view_sql,
            "--dialect", "mariadb:11.4",
            "--ignore-limitations",
            "--accept-limitation", "FLOAT_REASSOCIATION_ALLOWED",
            "--accept-limitation", "MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX",
        ])
        self.assertEqual(rc_maria, 0)

    def test_13_p0_roadmap_features_complete(self) -> None:
        """
        Verifies all P0 roadmap features and their combinations across SQLite, PostgreSQL,
        MySQL, and MariaDB:
          1. AST-Backed SQL Parsing, Formatting & Dialect Identifier Quoting (`tokenize_sql`,
             `quote_sql_identifier`, `format_sql`, reserved keywords `"order"`, `"group"`,
             `"select"`, `"where"`, and identifiers with spaces `"unit price"`, `"unit avg"`).
          2. Welford Running-Variance (`__mv_m2_*`) & Chan Parallel Merge for IEEE-754 Float
             Engines (`VAR_POP`, `VAR_SAMP`, `STDDEV_POP`, `STDDEV_SAMP` on `1e9` and `1e12`
             offset values under single-row DML, chunked backfills, and Joins).
          3. Snapshot-Isolated & Watermark-Gated Chunked Incremental Backfills
             (`incremental_backfill=True`, `backfill_cursor_pk`, `backfill_max_pk`,
             `backfill_active`, concurrent DML between batches, and `snapshot_isolation=True`).
          4. Native Composite Keys & Leading/Secondary Group-Column Indexes for Joins,
             `UNION ALL` Z-set views, `UNION ALL` aggregate views, and PostgreSQL 15+
             `UNIQUE ... NULLS NOT DISTINCT`.
          5. Session-Scoped & Shadow-Table Swap `bulk_changes()` Isolation
             (`SET LOCAL matview.skip_triggers = 'on'`, `SET @__matview_skip_triggers = 1`,
             transactional `SAVEPOINT` rollback, and `use_shadow_swap=True`).
        """
        import pathlib as _pathlib
        import sqlglot as _sg
        import matview_sync as _mv_mod
        from matview_sync import (
            SQLTokenType,
            format_sql,
            parse_sql_ast,
            parse_view_ast,
            quote_sql_identifier,
            tokenize_sql,
        )

        # --- 1. Required `sqlglot` dependency, `requirements.txt`, AST, Formatter & Quoting ---
        self.assertFalse(hasattr(_mv_mod, "HAS_SQLGLOT"))
        self.assertIs(_mv_mod.sqlglot, _sg)
        req_file = _pathlib.Path(__file__).resolve().parent / "requirements.txt"
        self.assertTrue(req_file.is_file(), "requirements.txt must exist in repository root")
        req_contents = req_file.read_text()
        for expected_dep in ("sqlglot", "psycopg2-binary", "pymysql", "cryptography"):
            self.assertIn(expected_dep, req_contents)
        # Workflow job counts and installation-step text belong to CI validation,
        # not this product-feature test. Keep dependency declarations checked above;
        # do not couple runtime correctness to the number of matrix jobs.

        sg_expr = parse_sql_ast('SELECT "group", SUM("select") AS "unit avg" FROM "order" WHERE "select" > 10 GROUP BY "group"')
        self.assertIsInstance(sg_expr, _sg.exp.Select)
        self.assertEqual([e.output_name for e in sg_expr.expressions], ["group", "unit avg"])
        v_ast = parse_view_ast('CREATE VIEW v_ast_test AS SELECT "group", SUM("select") AS "unit avg" FROM "order" GROUP BY "group"')
        self.assertIsInstance(v_ast.sqlglot_ast, _sg.exp.Create)
        self.assertEqual(v_ast.group_by_exprs, ('"group"',))

        self.assertEqual(quote_sql_identifier("orders", Dialect.SQLITE), "orders")
        self.assertEqual(quote_sql_identifier("order", Dialect.SQLITE), '"order"')
        self.assertEqual(quote_sql_identifier("group", Dialect.POSTGRES), '"group"')
        self.assertEqual(quote_sql_identifier("select", Dialect.MYSQL), "`select`")
        self.assertEqual(quote_sql_identifier("unit price", Dialect.SQLITE), '"unit price"')
        self.assertEqual(quote_sql_identifier("unit price", Dialect.MYSQL), "`unit price`")

        toks = tokenize_sql('SELECT "group", SUM("select") AS "unit avg" FROM "order" WHERE "select" > 10;')
        self.assertTrue(any(t.kind == SQLTokenType.QUOTED_IDENT and t.unquoted == "unit avg" for t in toks))
        formatted = format_sql("SELECT   a,   b   FROM   t;", Dialect.POSTGRES)
        self.assertIn("SELECT a, b FROM t;", formatted)

        for d_mode in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            if d_mode == Dialect.SQLITE:
                conn_q: Any = sqlite3.connect(":memory:")
                _register_sqlite_compat_udfs(conn_q)
            else:
                conn_q = TranspiledConnectionAdapter(d_mode)
            # AVG over DOUBLE PRECISION is order-sensitive: refused by default on
            # PostgreSQL/MySQL, installed here under the per-code opt-in.
            mgr_q = MaterializedViewManager(
                conn_q, dialect=d_mode, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN
            )
            mgr_q.apply_schema_ddl(
                '''
                CREATE TABLE "order" (
                    "id" INTEGER PRIMARY KEY,
                    "group" VARCHAR(32) NOT NULL,
                    "select" INTEGER NOT NULL,
                    "unit price" DOUBLE PRECISION NOT NULL
                );
                ''',
                auto_sync_views=False,
            )
            conn_q.execute("""INSERT INTO "order" VALUES (1, 'A', 10, 1.5), (2, 'A', 20, 2.5), (3, 'B', 5, 4.0);""")
            conn_q.commit()
            plan_q = mgr_q.register_view(
                '''
                CREATE VIEW "order_summary" AS
                SELECT "group", COUNT(*) AS "select", SUM("select") AS "where", AVG("unit price") AS "unit avg"
                FROM "order"
                WHERE "select" > 0
                GROUP BY "group";
                '''
            )
            if d_mode == Dialect.MYSQL:
                self.assertIn("`group`", plan_q.backing_table_ddl)
                self.assertIn("`select`", plan_q.backing_table_ddl)
            else:
                self.assertIn('"group"', plan_q.backing_table_ddl)
                self.assertIn('"select"', plan_q.backing_table_ddl)

            conn_q.execute("""INSERT INTO "order" VALUES (4, 'A', 30, 5.0);""")
            conn_q.execute('UPDATE "order" SET "select" = 15, "unit price" = 3.5 WHERE "id" = 1;')
            conn_q.execute('DELETE FROM "order" WHERE "id" = 3;')
            mv_q_rows = conn_q.execute('SELECT * FROM order_summary ORDER BY "group";').fetchall()
            self.assertEqual(len(mv_q_rows), 1)
            self.assertEqual(mv_q_rows[0][0], "A")
            self.assertEqual(mv_q_rows[0][1], 3)
            self.assertEqual(mv_q_rows[0][2], 65)
            if d_mode == Dialect.SQLITE:
                live_avg = conn_q.execute(
                    """SELECT AVG("unit price") FROM "order" WHERE "select" > 0 AND "group" = 'A';"""
                ).fetchone()[0]
                self.assertEqual(mv_q_rows[0][3], live_avg)
            else:
                # Best-effort column under the opt-in: value not compared.
                self.assertIsInstance(mv_q_rows[0][3], float)
            if hasattr(conn_q, "close"):
                conn_q.close()

        # --- 2. Welford Running-Variance (M2) & Chan Parallel Merge on High-Offset Floats ---
        conn_w = sqlite3.connect(":memory:")
        _register_sqlite_compat_udfs(conn_w)
        conn_w.execute(
            "CREATE TABLE sensors (id INTEGER PRIMARY KEY, grp TEXT NOT NULL, reading REAL);"
        )
        conn_w.executemany(
            "INSERT INTO sensors VALUES (?, ?, ?);",
            [
                (1, "g1", 1e9 + 1.0),
                (2, "g1", 1e9 + 2.0),
                (3, "g1", 1e9 + 3.0),
                (4, "g1", 1e9 + 4.0),
                (5, "g2", 1e12 + 10.0),
                (6, "g2", 1e12 + 20.0),
                (7, "g2", 1e12 + 30.0),
            ],
        )
        conn_w.commit()
        mgr_w = MaterializedViewManager(conn_w)
        # Test chunked incremental backfill across chunks of size 2 on high-offset values
        plan_w = mgr_w.register_view(
            """
            CREATE VIEW sensor_stats AS
            SELECT grp,
                   COUNT(reading) AS n,
                   VAR_POP(reading) AS vp,
                   VAR_SAMP(reading) AS vs,
                   STDDEV_POP(reading) AS sp,
                   STDDEV_SAMP(reading) AS ss
            FROM sensors
            GROUP BY grp;
            """,
            incremental_backfill=True,
            batch_size=2,
            accept_limitations=SQLITE_FLOAT_OPT_IN,
        )
        self.assertIn("__mv_m2_", plan_w.backing_table_ddl)
        r_g1_init = conn_w.execute("SELECT n, vp, vs, sp, ss FROM sensor_stats WHERE grp = 'g1'").fetchone()
        self.assertEqual(r_g1_init[0], 4)
        self.assertEqual(r_g1_init[1], 1.25)
        self.assertEqual(r_g1_init[2], 5.0 / 3.0)

        # Single-row DELETE, INSERT, UPDATE transitions on high-offset values
        conn_w.execute("DELETE FROM sensors WHERE id = 4;")
        conn_w.execute("INSERT INTO sensors VALUES (8, 'g2', 1e12 + 40.0);")
        conn_w.execute("DELETE FROM sensors WHERE id = 8;")
        conn_w.execute("UPDATE sensors SET reading = 1e9 + 10.0 WHERE id = 3;")
        conn_w.execute("UPDATE sensors SET reading = 1e9 + 3.0 WHERE id = 3;")

        r_g1 = conn_w.execute("SELECT n, vp, vs, sp, ss FROM sensor_stats WHERE grp = 'g1'").fetchone()
        r_g2 = conn_w.execute("SELECT n, vp, vs, sp, ss FROM sensor_stats WHERE grp = 'g2'").fetchone()
        self.assertEqual(r_g1[0], 3)
        self.assertEqual(r_g1[1], 2.0 / 3.0)
        self.assertEqual(r_g1[2], 1.0)
        self.assertEqual(r_g2[0], 3)
        self.assertEqual(r_g2[1], 200.0 / 3.0)
        self.assertEqual(r_g2[2], 100.0)
        conn_w.close()

        # --- 3. Watermark-Gated & Snapshot-Isolated Chunked Incremental Backfills ---
        conn_wm = sqlite3.connect(":memory:")
        _register_sqlite_compat_udfs(conn_wm)
        conn_wm.execute(
            "CREATE TABLE ledger (id INTEGER PRIMARY KEY, bucket TEXT NOT NULL, amt INTEGER NOT NULL);"
        )
        conn_wm.executemany(
            "INSERT INTO ledger VALUES (?, ?, ?);",
            [(i, "B1" if i % 2 == 1 else "B2", i * 10) for i in range(1, 11)],
        )
        conn_wm.commit()
        mgr_wm = MaterializedViewManager(conn_wm)

        def _concurrent_dml_during_backfill(batch_idx: int, rows_done: int) -> None:
            if batch_idx == 1:
                # At batch_idx == 1, watermark cursor is at id = 3, max_pk = 10:
                # (a) Insert above max_pk (id = 11 > 10) -> trigger must apply immediately
                conn_wm.execute("INSERT INTO ledger VALUES (11, 'B1', 110);")
                # (b) Delete below cursor_pk (id = 2 <= 3, already folded) -> trigger must subtract immediately
                conn_wm.execute("DELETE FROM ledger WHERE id = 2;")
                # (c) Delete above cursor_pk (id = 8 in (3, 10], not yet folded) -> trigger must skip; batch 3 will not see it
                conn_wm.execute("DELETE FROM ledger WHERE id = 8;")
                # (d) Update below cursor_pk (id = 1 <= 3, already folded) -> trigger must apply delta immediately
                conn_wm.execute("UPDATE ledger SET amt = 999 WHERE id = 1;")
                # (e) Update above cursor_pk (id = 9 in (3, 10], not yet folded) -> trigger must skip; batch 3 will fold 888
                conn_wm.execute("UPDATE ledger SET amt = 888 WHERE id = 9;")

        plan_wm = mgr_wm.register_view(
            "CREATE VIEW ledger_totals AS SELECT bucket, COUNT(*) AS c, SUM(amt) AS s FROM ledger GROUP BY bucket;",
            incremental_backfill=True,
            batch_size=3,
            on_progress=_concurrent_dml_during_backfill,
            accept_limitations=SQLITE_FLOAT_OPT_IN,
        )
        cat_wm = mgr_wm.get_catalog()[plan_wm.view_name]
        self.assertEqual(cat_wm["backfill_active"], 0)
        self.assertEqual(cat_wm["backfill_cursor_pk"], 10)

        mv_wm_rows = conn_wm.execute("SELECT bucket, c, s FROM ledger_totals ORDER BY bucket;").fetchall()
        raw_wm_rows = conn_wm.execute("SELECT bucket, COUNT(*) AS c, SUM(amt) AS s FROM ledger GROUP BY bucket ORDER BY bucket;").fetchall()
        self.assertEqual(mv_wm_rows, raw_wm_rows)

        # A completed pk-range backfill must not be re-run (re-folding would
        # double-count): it is refused before touching anything.
        with self.assertRaises(BackfillInterruptedError):
            mgr_wm.backfill_incrementally(plan_wm, batch_size=4, snapshot_isolation=True)
        self.assertEqual(
            conn_wm.execute("SELECT bucket, c, s FROM ledger_totals ORDER BY bucket;").fetchall(),
            raw_wm_rows,
        )

        # Also verify snapshot_isolation=True on backfill_incrementally across
        # dialects, after an explicit manual repair (empty store + reset watermark).
        conn_wm.execute("DELETE FROM __matview_store_ledger_totals;")
        conn_wm.execute(
            "UPDATE __matview_catalog SET backfill_cursor_pk = NULL, backfill_max_pk = NULL, "
            "backfill_active = 0 WHERE view_name = 'ledger_totals';"
        )
        conn_wm.commit()
        batches_snap = mgr_wm.backfill_incrementally(plan_wm, batch_size=4, snapshot_isolation=True)
        self.assertGreaterEqual(batches_snap, 2)
        self.assertEqual(
            conn_wm.execute("SELECT bucket, c, s FROM ledger_totals ORDER BY bucket;").fetchall(),
            raw_wm_rows,
        )
        conn_wm.close()

        # --- 4. Native Composite Keys for Joins, UNION ALL & Secondary Group Indexes ---
        join_schema = """
        CREATE TABLE depts (
            id INTEGER PRIMARY KEY,
            d_code VARCHAR(32) NOT NULL,
            region VARCHAR(32) NOT NULL
        );
        CREATE TABLE emps (
            id INTEGER PRIMARY KEY,
            dept_id INTEGER NOT NULL,
            role VARCHAR(32) NOT NULL,
            salary INTEGER NOT NULL
        );
        CREATE TABLE contractors (
            id INTEGER PRIMARY KEY,
            dept_id INTEGER NOT NULL,
            role VARCHAR(32) NOT NULL,
            fee INTEGER NOT NULL
        );
        """
        # 4a. INNER JOIN with NOT NULL composite group key (d.d_code, e.role) -> native PRIMARY KEY (d_code, role), no __mv_pk
        p_join_native = generate_materialized_view(
            join_schema,
            "CREATE VIEW v_dept_role AS SELECT d.d_code, e.role, COUNT(*) AS hc, SUM(e.salary) AS payroll FROM depts d INNER JOIN emps e ON d.id = e.dept_id GROUP BY d.d_code, e.role;",
            dialect=Dialect.POSTGRES,
        )
        self.assertIn("PRIMARY KEY (d_code, role)", p_join_native.backing_table_ddl)
        self.assertNotIn("__mv_pk", p_join_native.backing_table_ddl)
        # Also creates secondary index on non-leading group column `role`
        self.assertTrue(any("ON __matview_store_v_dept_role (role);" in d for d in p_join_native.index_ddls))

        # 4b. UNION ALL Z-set view -> native composite PRIMARY KEY (__mv_branch_id, __mv_pk_0), no __mv_pk
        p_uall_native = generate_materialized_view(
            join_schema,
            "CREATE VIEW v_all_workers AS SELECT id, dept_id, role, salary AS comp FROM emps UNION ALL SELECT id, dept_id, role, fee AS comp FROM contractors;",
            dialect=Dialect.SQLITE,
        )
        self.assertIn("PRIMARY KEY (__mv_branch_id, __mv_pk_0)", p_uall_native.backing_table_ddl)
        self.assertNotIn("__mv_pk ", p_uall_native.backing_table_ddl)

        # 4c. UNION ALL aggregate view with NOT NULL group key -> native PRIMARY KEY (role), no __mv_pk
        p_uall_agg_native = generate_materialized_view(
            join_schema,
            "CREATE VIEW v_role_comp AS SELECT role, COUNT(*) AS n, SUM(comp) AS total_comp FROM (SELECT role, salary AS comp FROM emps UNION ALL SELECT role, fee AS comp FROM contractors) u GROUP BY role;",
            dialect=Dialect.MYSQL,
            ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        self.assertIn("PRIMARY KEY (role)", p_uall_agg_native.backing_table_ddl)
        self.assertNotIn("__mv_pk", p_uall_agg_native.backing_table_ddl)

        # Execute live DML on Join + UNION ALL native composite PK views across SQLite, PG, MySQL
        for d_mode in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            conn_j: Any = (
                sqlite3.connect(":memory:")
                if d_mode == Dialect.SQLITE
                else TranspiledConnectionAdapter(d_mode)
            )
            if d_mode == Dialect.SQLITE:
                _register_sqlite_compat_udfs(conn_j)
            conn_j.commit()
            mgr_j = MaterializedViewManager(conn_j, dialect=d_mode, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
            mgr_j.apply_schema_ddl(join_schema, auto_sync_views=False)
            conn_j.execute("INSERT INTO depts VALUES (1, 'ENG', 'US'), (2, 'OPS', 'EU');")
            conn_j.execute("INSERT INTO emps VALUES (1, 1, 'SWE', 100), (2, 1, 'SWE', 150), (3, 2, 'SRE', 120);")
            conn_j.execute("INSERT INTO contractors VALUES (1, 1, 'SWE', 80), (2, 2, 'QA', 90);")
            conn_j.commit()
            mgr_j.register_view(
                """
                CREATE VIEW v_dept_role AS
                SELECT d.d_code, e.role, COUNT(*) AS hc, SUM(e.salary) AS payroll
                FROM depts d INNER JOIN emps e ON d.id = e.dept_id
                GROUP BY d.d_code, e.role;
                CREATE VIEW v_all_workers AS
                SELECT id, dept_id, role, salary AS comp FROM emps
                UNION ALL
                SELECT id, dept_id, role, fee AS comp FROM contractors;
                CREATE VIEW v_role_comp AS
                SELECT role, COUNT(*) AS n, SUM(comp) AS total_comp
                FROM (SELECT role, salary AS comp FROM emps UNION ALL SELECT role, fee AS comp FROM contractors) u
                GROUP BY role;
                """
            )
            conn_j.execute("INSERT INTO emps VALUES (4, 2, 'SRE', 130);")
            conn_j.execute("UPDATE emps SET salary = 200 WHERE id = 1;")
            conn_j.execute("DELETE FROM contractors WHERE id = 1;")
            self.assertEqual(
                conn_j.execute("SELECT * FROM v_dept_role ORDER BY d_code, role;").fetchall(),
                conn_j.execute("SELECT d.d_code, e.role, COUNT(*) AS hc, SUM(e.salary) AS payroll FROM depts d INNER JOIN emps e ON d.id = e.dept_id GROUP BY d.d_code, e.role ORDER BY d.d_code, e.role;").fetchall(),
            )
            self.assertEqual(
                sorted(conn_j.execute("SELECT * FROM v_all_workers;").fetchall()),
                sorted(conn_j.execute("SELECT id, dept_id, role, salary AS comp FROM emps UNION ALL SELECT id, dept_id, role, fee AS comp FROM contractors;").fetchall()),
            )
            self.assertEqual(
                conn_j.execute("SELECT * FROM v_role_comp ORDER BY role;").fetchall(),
                conn_j.execute("SELECT role, COUNT(*) AS n, SUM(comp) AS total_comp FROM (SELECT role, salary AS comp FROM emps UNION ALL SELECT role, fee AS comp FROM contractors) u GROUP BY role ORDER BY role;").fetchall(),
            )

            # --- 5. Session-Scoped & Shadow-Table Swap bulk_changes() Isolation ---
            # bulk_changes() owns its transaction: commit the caller's work first.
            conn_j.commit()
            bulk_kwargs: Dict[str, Any] = {"use_shadow_swap": True}
            if d_mode == Dialect.MYSQL:
                # MySQL/MariaDB DDL commits implicitly: the shadow swap is
                # refused before any SQL; the DML-only mode is supported.
                with self.assertRaisesRegex(ValueError, "implicitly"):
                    with mgr_j.bulk_changes(use_shadow_swap=True):
                        self.fail("MySQL shadow swap was not refused")
                bulk_kwargs = {}
            elif d_mode == Dialect.POSTGRES:
                # PostgreSQL never suspends its statement-level maintenance:
                # the shadow swap is refused; the plain block keeps the
                # transaction contract.
                with self.assertRaisesRegex(ValueError, "statement-level"):
                    with mgr_j.bulk_changes(use_shadow_swap=True):
                        self.fail("PostgreSQL shadow swap was not refused")
                bulk_kwargs = {}
            with mgr_j.bulk_changes(**bulk_kwargs):
                conn_j.execute("INSERT INTO emps VALUES (5, 1, 'PM', 140), (6, 2, 'SRE', 110);")
                conn_j.execute("INSERT INTO contractors VALUES (3, 1, 'PM', 70);")

            self.assertEqual(
                conn_j.execute("SELECT * FROM v_dept_role ORDER BY d_code, role;").fetchall(),
                conn_j.execute("SELECT d.d_code, e.role, COUNT(*) AS hc, SUM(e.salary) AS payroll FROM depts d INNER JOIN emps e ON d.id = e.dept_id GROUP BY d.d_code, e.role ORDER BY d.d_code, e.role;").fetchall(),
            )
            self.assertEqual(
                conn_j.execute("SELECT * FROM v_role_comp ORDER BY role;").fetchall(),
                conn_j.execute("SELECT role, COUNT(*) AS n, SUM(comp) AS total_comp FROM (SELECT role, salary AS comp FROM emps UNION ALL SELECT role, fee AS comp FROM contractors) u GROUP BY role ORDER BY role;").fetchall(),
            )
            if hasattr(conn_j, "close"):
                conn_j.close()


    def test_14_differential_oracle_preserves_exact_numeric_values(self) -> None:
        # Adjacent integers beyond binary64's exact integer range must not collapse.
        self.assertFalse(_rows_equal([(2**53 + 1,)], [(float(2**53 + 1),)]))
        self.assertFalse(_rows_equal([(2**53 + 1,)], [(2**53,)]))
        self.assertTrue(_rows_equal([(2**53,)], [(float(2**53),)]))
        self.assertTrue(_rows_equal([(-(2**63),), (2**64 - 1,)], [(2**64 - 1,), (-(2**63),)]))

        # Decimal-to-Decimal comparisons retain every digit, including trailing precision.
        self.assertFalse(_rows_equal([(Decimal("1.00001"),)], [(Decimal("1.00002"),)]))
        self.assertFalse(
            _rows_equal(
                [(Decimal("12345678901234567890.123456"),)],
                [(Decimal("12345678901234567890.123457"),)],
            )
        )
        self.assertTrue(_rows_equal([(Decimal("1.25"),)], [(Decimal("1.25"),)]))

    def test_15_differential_oracle_handles_float_and_special_values(self) -> None:
        self.assertTrue(
            _rows_equal([(1.0,)], [(1.001,)], tol=NumericTolerance(absolute=1.5e-3))
        )
        self.assertFalse(_rows_equal([(1.0,)], [(1.001,)]))
        self.assertFalse(_rows_equal([(1,)], [(1.001,)]))
        self.assertTrue(
            _rows_equal([(Decimal("0.1"),)], [(0.1,)], tol=NumericTolerance(absolute=1e-16))
        )
        self.assertFalse(_rows_equal([(float("nan"),)], [(1.0,)]))
        self.assertTrue(_rows_equal([(float("nan"),)], [(float("nan"),)]))
        self.assertTrue(_rows_equal([(float("inf"),)], [(float("inf"),)]))
        self.assertFalse(_rows_equal([(float("inf"),)], [(float("-inf"),)]))
        self.assertTrue(_rows_equal([(-0.0,)], [(0.0,)]))
        self.assertTrue(_rows_equal([(Decimal("NaN"),)], [(Decimal("NaN"),)]))
        self.assertFalse(_rows_equal([(Decimal("1.0"),)], [(Decimal("1.01"),)]))

        # Approximate equality is not transitive across rows. A valid matching
        # can cross lexicographic order when different columns trade off.
        self.assertTrue(
            _rows_equal(
                [(0.0, 0.0), (0.0, 0.5)],
                [(0.0, 1.5), (0.5, 0.0)],
                tol=1.0,
            )
        )

    def test_17_differential_oracle_supports_explicit_numeric_error_budgets(self) -> None:
        absolute = NumericTolerance(absolute=1e-3)
        self.assertTrue(_rows_equal([(1.0,)], [(1.0009,)], tol=absolute))
        self.assertFalse(_rows_equal([(1.0,)], [(1.0011,)], tol=absolute))

        relative = NumericTolerance(relative=1e-9)
        self.assertTrue(_rows_equal([(1e9,)], [(1e9 + 0.5,)], tol=relative))
        self.assertFalse(_rows_equal([(1e9,)], [(1e9 + 2.0,)], tol=relative))
        self.assertFalse(_rows_equal([(1.0,)], [(1.0001,)], tol=relative))

        one_ulp = NumericTolerance(max_ulps=1)
        adjacent = math.nextafter(1.0, math.inf)
        two_steps = math.nextafter(adjacent, math.inf)
        self.assertTrue(_rows_equal([(1.0,)], [(adjacent,)], tol=one_ulp))
        self.assertFalse(_rows_equal([(1.0,)], [(two_steps,)], tol=one_ulp))

        # The approximate policy must never weaken exact integer comparison.
        self.assertFalse(
            _rows_equal([(2**53 + 1,)], [(float(2**53 + 1),)], tol=NumericTolerance(relative=1.0))
        )
        self.assertTrue(
            _rows_equal(
                [(Decimal("1000000000.05"),)],
                [(1e9,)],
                tol=NumericTolerance(relative=1e-10),
            )
        )

        with self.assertRaises(ValueError):
            NumericTolerance(absolute=float("inf"))
        with self.assertRaises(ValueError):
            NumericTolerance(relative=-1.0)
        with self.assertRaises(ValueError):
            NumericTolerance(max_ulps=-1)

    def test_18_differential_oracle_uses_independent_column_error_budgets(self) -> None:
        rows_a = [
            (3, 12.5, 0.125, "Group-A"),
            (7, 1e9, 1e-300, "Group-B"),
        ]
        tiny = 1e-300
        tiny_two_ulps = math.nextafter(math.nextafter(tiny, math.inf), math.inf)
        rows_b = [
            (3, 12.500000001, 0.12500000000000003, "Group-A"),
            (7, 1e9 + 0.25, tiny_two_ulps, "Group-B"),
        ]
        policies = (
            NumericTolerance(),  # COUNT-like exact integer output
            NumericTolerance(relative=1e-9),  # SUM-like approximate output
            NumericTolerance(max_ulps=2),  # small-magnitude arithmetic output
            NumericTolerance(),  # grouping text remains exact
        )
        self.assertTrue(_rows_equal(rows_a, rows_b, column_tolerances=policies))
        self.assertFalse(
            _rows_equal(
                rows_a,
                [(3.5, 12.500000001, 0.12500000000000003, "Group-A"),
                 (7, 1e9 + 0.25, tiny_two_ulps, "Group-B")],
                column_tolerances=policies,
            )
        )
        self.assertFalse(
            _rows_equal(
                rows_a,
                [(3, 12.500000001, 0.12500000000000003, "group-a"),
                 (7, 1e9 + 0.25, tiny_two_ulps, "Group-B")],
                column_tolerances=policies,
            )
        )
        with self.assertRaises(TypeError):
            _rows_equal([(1,)], [(1,)], column_tolerances=(1e-3,))  # type: ignore[arg-type]

    def test_query_oracle_tolerance_inference_handles_stars_and_scalar_ops(self) -> None:
        self.assertIsNone(_query_column_tolerances("SELECT * FROM items"))
        self.assertIsNone(_query_column_tolerances("SELECT i.* FROM items AS i"))
        count_policy = _query_column_tolerances("SELECT COUNT(*) FROM items")
        self.assertEqual(count_policy, (NumericTolerance(),))
        # No budget for scalar arithmetic or SUM/TOTAL/AVG on any engine.
        arithmetic = _query_column_tolerances("SELECT amount * 1.25 AS scaled FROM items")
        self.assertEqual(arithmetic, (NumericTolerance(),))
        arithmetic_aggregate = _query_column_tolerances(
            "SELECT SUM(amount * 1.25), TOTAL(amount), AVG(amount) / 3 FROM items"
        )
        self.assertEqual(arithmetic_aggregate, (NumericTolerance(),) * 3)
        # Window SUM/AVG have no budget either (floating-point window
        # aggregates are refused by default on PostgreSQL/MySQL/MariaDB and
        # excluded by name under the opt-in).
        for native in (False, True):
            self.assertEqual(
                _query_column_tolerances(
                    "SELECT id, AVG(score) OVER (PARTITION BY team ORDER BY id) AS r, SUM(score) AS s FROM nodes",
                    native_statistics=native,
                ),
                (NumericTolerance(),) * 3,
            )

    def test_query_tolerance_recognizes_native_variance_and_stddev_functions(self) -> None:
        for function_name, expected in (
            ("VAR_POP", "VAR_POP"),
            ("VAR_SAMP", "VAR_SAMP"),
            ("VARIANCE", "VARIANCE"),
            ("STDDEV", "STDDEV"),
            ("STDDEV_POP", "STDDEV_POP"),
            ("STDDEV_SAMP", "STDDEV_SAMP"),
        ):
            with self.subTest(function=function_name):
                policies = _query_column_tolerances(
                    f"SELECT {function_name}(amount) AS value FROM orders"
                )
                self.assertEqual(
                    policies,
                    (_AGGREGATE_NUMERIC_TOLERANCES[expected],),
                )

        policies = _query_column_tolerances(
            "SELECT COUNT(*) AS n, VAR_POP(amount) AS vp, "
            "STDDEV_SAMP(amount) AS sd FROM orders"
        )
        self.assertEqual(
            policies,
            (
                NumericTolerance(),
                _AGGREGATE_NUMERIC_TOLERANCES["VAR_POP"],
                _AGGREGATE_NUMERIC_TOLERANCES["STDDEV_SAMP"],
            ),
        )
        # PostgreSQL/MySQL/MariaDB evaluate VAR/STDDEV natively on both sides.
        self.assertEqual(
            _query_column_tolerances(
                "SELECT COUNT(*) AS n, VAR_POP(amount) AS vp FROM orders", native_statistics=True
            ),
            (NumericTolerance(), NumericTolerance()),
        )

    def test_20_differential_oracle_derives_tolerances_from_select_operations(self) -> None:
        policies = _query_column_tolerances(
            "SELECT region, COUNT(*) AS n, SUM(amount) AS total, "
            "AVG(amount) AS average, VAR_POP(amount) AS variance, MIN(amount) AS minimum "
            "FROM orders GROUP BY region"
        )
        self.assertIsNotNone(policies)
        assert policies is not None
        self.assertEqual(len(policies), 6)
        self.assertEqual(policies[0], NumericTolerance())
        self.assertEqual(policies[1], NumericTolerance())  # COUNT stays exact.
        self.assertEqual(policies[2], NumericTolerance())  # SUM: exact on every engine.
        self.assertEqual(policies[3], NumericTolerance())  # AVG: exact on every engine.
        self.assertEqual(policies[4], NumericTolerance())  # SQLite VAR/STDDEV is exact too.
        self.assertEqual(policies[5], NumericTolerance())  # MIN is a selection, not arithmetic.

        # Even a 1-ULP difference on VAR_POP is now a mismatch.
        self.assertFalse(
            _rows_equal(
                [("A", 10, 12.5, 1.25, 0.125, 2.0)],
                [("A", 10, 12.5, 1.25, math.nextafter(0.125, math.inf), 2.0)],
                column_tolerances=policies,
            )
        )
        # One ULP on SUM or AVG is a mismatch.
        self.assertFalse(
            _rows_equal(
                [("A", 10, 12.5, 1.25, 0.125, 2.0)],
                [("A", 10, 12.500000000000002, 1.25, 0.125, 2.0)],
                column_tolerances=policies,
            )
        )
        self.assertFalse(
            _rows_equal(
                [("A", 10, 12.5, 1.25, 0.125, 2.0)],
                [("A", 10, 12.5, 1.2500000000000002, 0.125, 2.0)],
                column_tolerances=policies,
            )
        )
        self.assertFalse(
            _rows_equal(
                [("A", 10, 12.5, 1.25, 0.125, 2.0)],
                [("A", 10, 12.5001, 1.25, 0.125, 2.0)],
                column_tolerances=policies,
            )
        )
        self.assertIsNone(_query_column_tolerances("SELECT ("))

    def test_21b_differential_oracle_compares_native_result_metadata(self) -> None:
        """The native oracle rejects metadata-only and representation-only differences.

        Rows that are numerically equal must still agree on driver type code
        (every driver family, MySQL included), scale, precision (PostgreSQL
        only: MySQL/MariaDB DECIMAL precision is a MYSQL_UNMODELLED_METADATA
        gap), nullability where reported, column count/name, Python value type
        and exact Decimal representation. A field reported on one side only
        (None vs a value) is a difference.
        """

        def fake_cursor(module: str, results: Dict[str, Tuple[List[Tuple[Any, ...]], List[Tuple[Any, ...]]]]):
            class FakeCursor:
                def __init__(self) -> None:
                    self.description: Any = None
                    self._rows: List[Tuple[Any, ...]] = []

                def execute(self, sql: str) -> None:
                    key = "mv" if sql.startswith("SELECT * FROM") else "live"
                    self._rows, self.description = results[key]

                def fetchall(self) -> List[Tuple[Any, ...]]:
                    return list(self._rows)

            FakeCursor.__module__ = module
            return FakeCursor()

        pg_num = ("v", 1700, None, None, 12, 2, None)
        pg_int = ("v", 23, None, None, None, None, None)
        my_dec = ("v", 246, None, 14, 12, 2, True)
        my_dbl = ("v", 5, None, 22, 22, 31, True)

        def check(module: str, mv: Tuple[Any, ...], live: Tuple[Any, ...]) -> None:
            cur = fake_cursor(module, {"mv": mv, "live": live})
            _verify_external_db_mv(cur, "mv_x", "SELECT v FROM t", "metadata-test")

        accepted = [
            ("psycopg2.extensions", ([(Decimal("1.50"),)], [pg_num]), ([(Decimal("1.50"),)], [pg_num])),
            # PyMySQL integer/floating precision is display width, not type.
            ("pymysql.cursors", ([(1.5,)], [my_dbl]), ([(1.5,)], [("v", 5, None, 23, 23, 31, True)])),
            # Known unmodelled MySQL-family metadata (MYSQL_UNMODELLED_METADATA):
            # DECIMAL precision, nullability, string decimals.
            ("pymysql.cursors", ([(Decimal("1.50"),)], [my_dec]),
             ([(Decimal("1.50"),)], [("v", 246, None, 22, 20, 2, True)])),
            ("pymysql.cursors", ([(1.5,)], [my_dbl]), ([(1.5,)], [("v", 5, None, 22, 22, 31, False)])),
            ("pymysql.cursors", ([("ab",)], [("v", 253, None, 64, 64, 0, True)]),
             ([("ab",)], [("v", 253, None, 64, 64, 31, True)])),
            # Unaliased live expressions are named by the engine.
            ("psycopg2.extensions", ([(1,)], [pg_int]), ([(1,)], [("?column?", 23, None, None, None, None, None)])),
            # SQLite drivers report no type metadata.
            ("sqlite3", ([(1,)], [("v", None, None, None, None, None, None)]),
             ([(1,)], [("v", None, None, None, None, None, None)])),
        ]
        for module, mv, live in accepted:
            with self.subTest(accepted=(module, live[1])):
                check(module, mv, live)

        rejected = [
            ("type_code", "psycopg2.extensions", ([(1,)], [pg_int]), ([(1,)], [("v", 20, None, None, None, None, None)])),
            # MySQL family: INT (LONG) vs BIGINT (LONGLONG) for equal values.
            ("type_code", "pymysql.cursors", ([(1,)], [("v", 3, None, 11, 11, 0, True)]),
             ([(1,)], [("v", 8, None, 20, 20, 0, True)])),
            # A field reported on one side only: unconstrained NUMERIC vs NUMERIC(12,2).
            ("precision", "psycopg2.extensions", ([(Decimal("1.50"),)], [("v", 1700, None, None, None, 2, None)]),
             ([(Decimal("1.50"),)], [pg_num])),
            ("scale", "psycopg2.extensions", ([(Decimal("1.50"),)], [pg_num]),
             ([(Decimal("1.50"),)], [("v", 1700, None, None, 12, 3, None)])),
            ("precision", "psycopg2.extensions", ([(Decimal("1.50"),)], [pg_num]),
             ([(Decimal("1.50"),)], [("v", 1700, None, None, 18, 2, None)])),
            ("scale", "pymysql.cursors", ([(Decimal("1.50"),)], [my_dec]),
             ([(Decimal("1.500"),)], [("v", 246, None, 22, 12, 3, True)])),
            ("null_ok", "otherdriver", ([(1.5,)], [my_dbl]), ([(1.5,)], [("v", 5, None, 22, 22, 31, False)])),
            ("name", "psycopg2.extensions", ([(1,)], [pg_int]), ([(1,)], [("w", 23, None, None, None, None, None)])),
            ("column count", "psycopg2.extensions", ([], [pg_int]), ([], [pg_int, pg_int])),
            # Numerically equal values of different Python types / Decimal scale.
            ("value representations", "sqlite3", ([(1,)], [("v", None, None, None, None, None, None)]),
             ([(1.0,)], [("v", None, None, None, None, None, None)])),
            ("value representations", "psycopg2.extensions", ([(Decimal("0.0"),)], [("v", 1700, None, None, None, None, None)]),
             ([(Decimal("0"),)], [("v", 1700, None, None, None, None, None)])),
            ("value representations", "psycopg2.extensions", ([(2,)], [("v", 1700, None, None, None, None, None)]),
             ([(Decimal("2"),)], [("v", 1700, None, None, None, None, None)])),
        ]
        for label, module, mv, live in rejected:
            with self.subTest(rejected=label, module=module):
                with self.assertRaises(AssertionError) as raised:
                    check(module, mv, live)
                self.assertIn("result metadata mismatch", str(raised.exception))
                self.assertIn(label, str(raised.exception))

    def test_21_differential_oracle_decimal_float_comparison_uses_full_precision(self) -> None:
        with localcontext() as context:
            context.prec = 220
            exact = Decimal.from_float(1e100) + Decimal("1e50")
        self.assertFalse(
            _rows_equal(
                [(exact,)],
                [(1e100,)],
                tol=NumericTolerance(absolute=1e40),
            )
        )

    def test_19_differential_oracle_numeric_adversarial_boundaries(self) -> None:
        exact = NumericTolerance()
        # Signed/unsigned integer extremes and adjacent large Decimal values.
        self.assertTrue(_rows_equal([(-(2**63),), (2**64 - 1,)], [(2**64 - 1,), (-(2**63),)], tol=exact))
        self.assertFalse(_rows_equal([(Decimal("1" + ("0" * 100) + "1"),)], [(Decimal("1" + ("0" * 100)),)], tol=exact))
        self.assertFalse(_rows_equal([(Decimal("1.00000000000000000001"),)], [(Decimal("1.00000000000000000002"),)], tol=exact))

        # The exact comparator must distinguish finite extrema, subnormals,
        # overflow to infinity, and adjacent representable values.
        smallest = float.fromhex("0x0.0000000000001p-1022")
        largest = float.fromhex("0x1.fffffffffffffp+1023")
        self.assertFalse(_rows_equal([(smallest,)], [(0.0,)], tol=exact))
        self.assertFalse(_rows_equal([(largest,)], [(float("inf"),)], tol=exact))
        one_ulp_apart = (
            math.nextafter(1.0, math.inf),
            math.nextafter(math.nextafter(1.0, math.inf), math.inf),
        )
        two_ulps_apart = (
            one_ulp_apart[0],
            math.nextafter(one_ulp_apart[1], math.inf),
        )
        one_ulp_budget = NumericTolerance(max_ulps=1)
        self.assertTrue(_rows_equal([(one_ulp_apart[0],)], [(one_ulp_apart[1],)], tol=one_ulp_budget))
        self.assertFalse(_rows_equal([(two_ulps_apart[0],)], [(two_ulps_apart[1],)], tol=one_ulp_budget))
        self.assertTrue(_rows_equal([(-0.0,)], [(0.0,)], tol=exact))
        self.assertTrue(_rows_equal([(float("nan"),)], [(float("nan"),)], tol=exact))

        # Cancellation and high-offset cases require a caller-selected absolute
        # budget; a relative-only tolerance cannot hide a near-zero discrepancy.
        cancellation = NumericTolerance(absolute=1e-12)
        self.assertTrue(_rows_equal([(1e-13,)], [(-1e-13,)], tol=cancellation))
        self.assertFalse(_rows_equal([(1e-13,)], [(1e-9,)], tol=cancellation))
        high_offset = NumericTolerance(relative=1e-12)
        self.assertTrue(_rows_equal([(1e12,)], [(1e12 + 0.5,)], tol=high_offset))
        self.assertFalse(_rows_equal([(1e12,)], [(1e12 + 2.0,)], tol=high_offset))

        # Collation-equivalent strings are not silently collapsed by the oracle.
        self.assertFalse(_rows_equal([("Résumé",)], [("résumé",)], tol=exact))
        self.assertFalse(_rows_equal([("é",)], [("e\\u0301",)], tol=exact))

    def test_16_differential_oracle_preserves_types_and_row_multiplicity(self) -> None:
        self.assertFalse(_rows_equal([("1",)], [(1,)]))
        self.assertFalse(_rows_equal([(True,)], [(False,)]))
        self.assertTrue(_rows_equal([(True,)], [(1,)]))
        # Equivalent bool/int values must remain pairable after row sorting.
        self.assertTrue(_rows_equal([(True,), (0,)], [(1,), (False,)]))
        self.assertTrue(_rows_equal([(b"payload",)], [(bytearray(b"payload"),)]))
        self.assertTrue(_rows_equal([("a",), ("b",), ("a",)], [("a",), ("a",), ("b",)]))
        self.assertFalse(_rows_equal([("a",), ("a",)], [("a",), ("b",)]))
        self.assertFalse(_rows_equal([("a",), ("a",)], [("a",)]))
        # Text identity is exact; case folding must not collapse distinct values.
        self.assertFalse(_rows_equal([("A",)], [("a",)]))
        with self.assertRaises(ValueError):
            _rows_equal([(1.0,)], [(1.0,)], tol=-1.0)

    def test_22_avg_backing_types_preserve_native_engine_result_families(self) -> None:
        schema = """
        CREATE TABLE avg_source (
            id INTEGER PRIMARY KEY,
            whole INTEGER,
            exact_value DECIMAL(18, 8),
            approximate_value DOUBLE PRECISION
        );
        """
        view = """
        CREATE VIEW avg_types AS
        SELECT SUM(whole) AS sum_integer,
               SUM(exact_value) AS sum_decimal,
               AVG(whole) AS avg_integer,
               AVG(exact_value) AS avg_decimal,
               AVG(approximate_value) AS avg_approximate,
               VAR_POP(exact_value) AS variance_decimal,
               STDDEV_SAMP(exact_value) AS stddev_decimal,
               VAR_POP(approximate_value) AS variance_approximate
        FROM avg_source;
        """

        mysql = generate_materialized_view(
            schema, view, dialect="mysql", ignore_limitations=True, accept_limitations=FLOAT_OPT_IN
        )
        self.assertIn("sum_integer DECIMAL(65, 0)", mysql.backing_table_ddl)
        self.assertIn("sum_decimal DECIMAL(65, 8)", mysql.backing_table_ddl)
        # Stage 4: unindexed exact AVG on MySQL is derived in the reader view
        # rather than stored and updated on every row.
        self.assertNotIn("avg_integer ", mysql.backing_table_ddl)
        self.assertNotIn("avg_decimal ", mysql.backing_table_ddl)
        self.assertIn("AS DECIMAL(65, 0)) /", mysql.reader_view_ddl)
        self.assertIn("AS DECIMAL(65, 8)) /", mysql.reader_view_ddl)
        self.assertIn("AVG_APPROXIMATE DOUBLE", mysql.backing_table_ddl.upper())
        self.assertIn("VARIANCE_DECIMAL DOUBLE", mysql.backing_table_ddl.upper())
        self.assertIn("STDDEV_DECIMAL DOUBLE", mysql.backing_table_ddl.upper())
        self.assertIn("VARIANCE_APPROXIMATE DOUBLE", mysql.backing_table_ddl.upper())

        # When AVG is explicitly indexed, it must still be stored with the
        # native DECIMAL / REAL result type in the backing table.
        indexed_avg_view = view + "\nCREATE INDEX idx_avg_cols ON avg_types (avg_integer, avg_decimal);"
        mysql_idx = generate_materialized_view(
            schema, indexed_avg_view, dialect="mysql", ignore_limitations=True, accept_limitations=FLOAT_OPT_IN
        )
        self.assertIn("avg_integer DECIMAL(14, 4)", mysql_idx.backing_table_ddl)
        self.assertIn("avg_decimal DECIMAL(22, 12)", mysql_idx.backing_table_ddl)

        postgres = generate_materialized_view(
            schema, view, dialect="postgres", accept_limitations=FLOAT_OPT_IN
        )
        self.assertIn("sum_integer BIGINT", postgres.backing_table_ddl)
        self.assertIn("sum_decimal NUMERIC", postgres.backing_table_ddl)
        self.assertIn("avg_integer NUMERIC", postgres.backing_table_ddl)
        self.assertIn("avg_decimal NUMERIC", postgres.backing_table_ddl)
        self.assertIn("avg_approximate DOUBLE PRECISION", postgres.backing_table_ddl)
        self.assertIn("variance_decimal NUMERIC", postgres.backing_table_ddl)
        self.assertIn("stddev_decimal NUMERIC", postgres.backing_table_ddl)
        self.assertIn("variance_approximate DOUBLE PRECISION", postgres.backing_table_ddl)

        sqlite = generate_materialized_view(schema, view, dialect="sqlite", accept_limitations=SQLITE_FLOAT_OPT_IN)
        # SQLite SUM is INTEGER or REAL depending on the stored values, not on
        # the declared column type: the backing column has no affinity (BLOB)
        # so an integral REAL sum is not converted to INTEGER (or vice versa).
        # Stage 4: unindexed SQLite AVG is derived in the reader view.
        self.assertIn("sum_integer BLOB", sqlite.backing_table_ddl)
        self.assertIn("sum_decimal BLOB", sqlite.backing_table_ddl)
        self.assertNotIn("avg_integer ", sqlite.backing_table_ddl)
        self.assertNotIn("avg_decimal ", sqlite.backing_table_ddl)
        self.assertNotIn("avg_approximate ", sqlite.backing_table_ddl)
        self.assertIn("AS avg_integer", sqlite.reader_view_ddl)
        self.assertIn("AS avg_decimal", sqlite.reader_view_ddl)
        self.assertIn("AS avg_approximate", sqlite.reader_view_ddl)
        self.assertIn("variance_decimal REAL", sqlite.backing_table_ddl)
        self.assertIn("stddev_decimal REAL", sqlite.backing_table_ddl)
        self.assertIn("variance_approximate REAL", sqlite.backing_table_ddl)
        sqlite_idx = generate_materialized_view(schema, indexed_avg_view, dialect="sqlite", accept_limitations=SQLITE_FLOAT_OPT_IN)
        self.assertIn("avg_integer REAL", sqlite_idx.backing_table_ddl)
        self.assertIn("avg_decimal REAL", sqlite_idx.backing_table_ddl)

        # Numeric expressions retain exactness and derive their native precision.
        expression_view = """
        CREATE VIEW avg_expression AS
        SELECT AVG(exact_value * 2) AS avg_expression,
               AVG(COALESCE(exact_value, 0)) AS avg_coalesce
        FROM avg_source;
        """
        mysql_expression = generate_materialized_view(
            schema, expression_view, dialect="mysql", ignore_limitations=True, accept_limitations=FLOAT_OPT_IN
        )
        self.assertIn("avg_expression DECIMAL(23, 12)", mysql_expression.backing_table_ddl)
        self.assertIn("avg_coalesce DECIMAL(22, 12)", mysql_expression.backing_table_ddl)

        # Exact numeric type inference must follow aliases through chained CTEs.
        cte_schema = """
        CREATE TABLE nodes (id INTEGER PRIMARY KEY, team TEXT, score INTEGER);
        """
        cte_view = """
        CREATE VIEW cte_avg AS
        WITH step1 AS (
            SELECT id, team, score, score * 2 AS s2 FROM nodes
        ), step2 AS (
            SELECT id, team, s2 FROM step1 WHERE s2 >= 100
        )
        SELECT team, COUNT(*) AS cnt, AVG(s2) AS avg_s2
        FROM step2 GROUP BY team;
        """
        pg_cte = generate_materialized_view(cte_schema, cte_view, dialect="postgres")
        self.assertIn("avg_s2 NUMERIC", pg_cte.backing_table_ddl)

        # Derived UNION ALL relations must merge every arm's exact numeric
        # precision/scale instead of inferring from only the first projection.
        union_schema = """
        CREATE TABLE orders (id INTEGER PRIMARY KEY, category TEXT, qty DECIMAL(18, 4));
        CREATE TABLE order_tags (id INTEGER PRIMARY KEY, tag TEXT, weight DECIMAL(18, 4));
        """
        union_view = """
        CREATE VIEW union_avg AS
        SELECT k, AVG(v) AS average
        FROM (
            SELECT category AS k, qty AS v FROM orders
            UNION ALL
            SELECT tag AS k, weight AS v FROM order_tags
        ) AS sub
        GROUP BY k;
        """
        union_mysql = generate_materialized_view(
            union_schema, union_view, dialect="mysql", ignore_limitations=True, accept_limitations=FLOAT_OPT_IN
        )
        self.assertIn("average DECIMAL(22, 8)", union_mysql.backing_table_ddl)
        union_mysql_triggers = "\\n".join(union_mysql.trigger_ddls).upper()
        self.assertIn("SELECT AVG(", union_mysql_triggers)
        self.assertIn("UNION ALL", union_mysql_triggers)

        # Exact-value AVG must never be forced to DOUBLE in its population SQL
        # or reader view (unindexed AVG is derived in the reader view; indexed
        # AVG populates natively via AVG(...)).
        mysql_population = "\\n".join(mysql.initial_populate_sqls)
        self.assertIn("SUM(whole)", mysql_population)
        self.assertIn("SUM(exact_value)", mysql_population)
        self.assertNotIn("AVG(1.0 *", mysql_population)
        mysql_idx_population = "\\n".join(mysql_idx.initial_populate_sqls)
        self.assertIn("AVG(whole)", mysql_idx_population)
        self.assertIn("AVG(exact_value)", mysql_idx_population)
        self.assertNotIn("AVG(1.0 *", mysql_idx_population)

    def test_23_statistical_delta_triggers_recompute_native_aggregates(self) -> None:
        single_schema = """
        CREATE TABLE measurements (
            id INTEGER PRIMARY KEY,
            grp TEXT,
            whole INTEGER,
            exact_value NUMERIC,
            value DOUBLE PRECISION
        );
        """
        single_view = """
        CREATE VIEW measurement_stats AS
        SELECT grp, AVG(whole) AS integer_average,
               AVG(exact_value) AS decimal_average,
               AVG(value) AS approximate_average,
               VAR_POP(value) AS variance,
               STDDEV_SAMP(value) AS deviation
        FROM measurements GROUP BY grp;
        """
        single = generate_materialized_view(
            single_schema, single_view, dialect="postgres", ignore_limitations=True, accept_limitations=FLOAT_OPT_IN
        )
        single_triggers = "\\n".join(single.trigger_ddls).upper()
        self.assertGreaterEqual(single_triggers.count("SELECT VAR_POP("), 2)
        self.assertGreaterEqual(single_triggers.count("SELECT AVG("), 4)
        # PostgreSQL integer AVG is numeric_div(sum::numeric, count::numeric):
        # derive it from the locked row's SUM/COUNT with NUMERIC (never
        # truncating BIGINT) division instead of a base-table recomputation,
        # whose pre-lock snapshot races with concurrent group writers.
        self.assertEqual(single_triggers.count("SELECT AVG(WHOLE)"), 0)
        self.assertIn(")::NUMERIC / (", single_triggers)
        # NUMERIC (data-dependent display scale, NaN) and approximate inputs
        # keep the native recomputation.
        # Accumulation pinned to sequential-scan order (ORDER BY ctid).
        # (Exact NUMERIC accumulation needs no ordering.)
        self.assertGreaterEqual(single_triggers.count("SELECT AVG(EXACT_VALUE)"), 2)
        self.assertGreaterEqual(single_triggers.count("SELECT AVG(VALUE ORDER BY MEASUREMENTS.CTID)"), 2)
        self.assertGreaterEqual(single_triggers.count("SELECT STDDEV_SAMP("), 2)

        # MySQL exact-value AVG (integer and fixed-point DECIMAL; MySQL NUMERIC
        # is DECIMAL(10,0)) is my_decimal_div(sum, count): derive it in the
        # reader view with the sum normalized to the native SUM scale. DOUBLE
        # keeps native recomputation.
        mysql_single = generate_materialized_view(
            single_schema, single_view, dialect="mysql", ignore_limitations=True,
            accept_limitations=FLOAT_OPT_IN,
        )
        mysql_triggers = "\\n".join(mysql_single.trigger_ddls).upper()
        self.assertEqual(mysql_triggers.count("SELECT AVG(WHOLE)"), 0)
        self.assertEqual(mysql_triggers.count("SELECT AVG(EXACT_VALUE)"), 0)
        self.assertIn("AS DECIMAL(65, 0)) /", mysql_single.reader_view_ddl.upper())
        self.assertGreaterEqual(mysql_triggers.count("SELECT AVG(VALUE)"), 2)

        # MySQL BIT_* aggregates return unsigned 64-bit integers. The reader
        # view's neutral values must preserve that signedness; otherwise
        # COALESCE can promote the public result to DECIMAL.
        bitwise_schema = """
        CREATE TABLE bitwise_values (id INTEGER PRIMARY KEY, value BIGINT);
        """
        bitwise_view = """
        CREATE VIEW bitwise_summary AS
        SELECT BIT_AND(value) AS bit_and_value,
               BIT_OR(value) AS bit_or_value,
               BIT_XOR(value) AS bit_xor_value
        FROM bitwise_values;
        """
        mysql_bitwise = generate_materialized_view(
            bitwise_schema, bitwise_view, dialect="mysql", ignore_limitations=True, accept_limitations=FLOAT_OPT_IN
        )
        reader_sql = (mysql_bitwise.reader_view_ddl or "").lower().replace("`", "")
        self.assertIn("coalesce(bit_and_value, cast(18446744073709551615 as unsigned))", reader_sql)
        self.assertIn("coalesce(bit_or_value, cast(0 as unsigned))", reader_sql)
        self.assertIn("coalesce(bit_xor_value, cast(0 as unsigned))", reader_sql)

        # MariaDB's VAR/STDDEV result metadata uses input-scale plus the
        # session div_precision_increment for exact inputs; MySQL keeps full DOUBLE.
        mariadb_variance_schema = """
        CREATE TABLE variance_values (
            id INTEGER PRIMARY KEY,
            integer_value INTEGER,
            decimal_value DECIMAL(10, 2)
        );
        """
        mariadb_variance_view = """
        CREATE VIEW variance_summary AS
        SELECT VAR_POP(integer_value) AS vp_integer,
               STDDEV_POP(integer_value) AS sd_integer,
               VAR_POP(decimal_value) AS vp_decimal
        FROM variance_values;
        """
        mariadb_variance = generate_materialized_view(
            mariadb_variance_schema,
            mariadb_variance_view,
            dialect="mysql",
            engine_version="mariadb:10.11",
            ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        mariadb_reader_sql = (mariadb_variance.reader_view_ddl or "").lower().replace("`", "")
        self.assertIn("round(vp_integer, 4) as vp_integer", mariadb_reader_sql)
        self.assertIn("round(sd_integer, 4) as sd_integer", mariadb_reader_sql)
        self.assertIn("round(vp_decimal, 6) as vp_decimal", mariadb_reader_sql)
        self.assertNotIn("@@", mariadb_reader_sql)

        class _MariaDBCursor:
            def __init__(self) -> None:
                self.row = None

            def execute(self, sql: str) -> None:
                if sql == "SELECT VERSION();":
                    self.row = ("11.8.9-MariaDB",)
                elif sql == "SELECT @@SESSION.div_precision_increment;":
                    self.row = (6,)
                else:
                    raise AssertionError(f"Unexpected engine-detection query: {sql}")

            def fetchone(self):
                return self.row

        class _MariaDBConnection:
            dialect = Dialect.MYSQL

            def cursor(self):
                return _MariaDBCursor()

        detected_mariadb = detect_engine_version(_MariaDBConnection(), Dialect.MYSQL)
        self.assertEqual(detected_mariadb.subdialect, EngineSubdialect.MARIADB)
        self.assertEqual(detected_mariadb.mariadb_div_precision_increment, 6)
        custom_mariadb = generate_materialized_view(
            mariadb_variance_schema,
            mariadb_variance_view,
            dialect="mysql",
            engine_version=detected_mariadb,
            ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        custom_reader_sql = (custom_mariadb.reader_view_ddl or "").lower().replace("`", "")
        self.assertIn("round(vp_integer, 6) as vp_integer", custom_reader_sql)
        self.assertIn("round(sd_integer, 6) as sd_integer", custom_reader_sql)
        self.assertIn("round(vp_decimal, 8) as vp_decimal", custom_reader_sql)
        self.assertNotIn("@@", custom_reader_sql)

        mysql_variance = generate_materialized_view(
            mariadb_variance_schema,
            mariadb_variance_view,
            dialect="mysql",
            engine_version="mysql:8.4",
            ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        mysql_reader_sql = (mysql_variance.reader_view_ddl or "").lower().replace("`", "")
        self.assertNotIn("round(vp_integer", mysql_reader_sql)
        self.assertNotIn("round(vp_decimal", mysql_reader_sql)

        join_schema = """
        CREATE TABLE categories (id INTEGER PRIMARY KEY, label TEXT);
        CREATE TABLE measurements (
            id INTEGER PRIMARY KEY,
            category_id INTEGER,
            value DOUBLE PRECISION
        );
        """
        join_view = """
        CREATE VIEW joined_measurement_stats AS
        SELECT c.label, AVG(m.value) AS average, VAR_POP(m.value) AS variance,
               STDDEV_SAMP(m.value) AS deviation
        FROM categories AS c
        JOIN measurements AS m ON m.category_id = c.id
        GROUP BY c.label;
        """
        # Approximate join aggregates are refused by default (even with
        # ignore_limitations); the refresh opt-in maintains them by a full
        # refresh of the original query; the relaxed mode needs both per-code
        # acceptances (join aggregates are not recomputed race-free).
        for ignore in (False, True):
            with self.assertRaises(DiagnosedRefusal):
                generate_materialized_view(join_schema, join_view, dialect="postgres", ignore_limitations=ignore)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.assertEqual(
                generate_materialized_view(
                    join_schema, join_view, dialect="postgres",
                    accept_limitations=["FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED"],
                ).strategy,
                MaintenanceStrategy.ATOMIC_QUERY_SYNC,
            )
        with self.assertRaisesRegex(EngineLimitationError, "ORDER_SENSITIVE_AGGREGATE_NO_RACE_FREE_RECOMPUTE"):
            generate_materialized_view(
                join_schema, join_view, dialect="postgres", ignore_limitations=True,
                accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"],
            )
        with self.assertWarnsRegex(EngineLimitationWarning, "FLOAT_REASSOCIATION_ALLOWED"):
            joined = generate_materialized_view(
                join_schema, join_view, dialect="postgres", ignore_limitations=True, accept_limitations=FLOAT_OPT_IN
            )
        join_triggers = "\\n".join(joined.trigger_ddls).upper()
        self.assertIn("SELECT VAR_POP(", join_triggers)
        self.assertIn("SELECT AVG(", join_triggers)
        self.assertIn("SELECT STDDEV_SAMP(", join_triggers)

        exact_schema = """
        CREATE TABLE exact_measurements (
            id INTEGER PRIMARY KEY,
            grp TEXT NOT NULL,
            whole INTEGER,
            value NUMERIC
        );
        """
        exact_view = """
        CREATE VIEW exact_measurement_stats AS
        SELECT grp, AVG(whole) AS integer_average, AVG(value) AS decimal_average,
               VAR_POP(value) AS variance, STDDEV_SAMP(value) AS deviation
        FROM exact_measurements GROUP BY grp;
        """
        exact_plan = generate_materialized_view(
            exact_schema, exact_view, dialect="postgres"
        )
        self.assertIn("variance NUMERIC", exact_plan.backing_table_ddl)
        chunk_sql = "\\n".join(
            map(template_sql, exact_plan.incremental_backfill_spec.chunk_sql_templates)
        )
        self.assertIn("SELECT VAR_POP(", chunk_sql)
        self.assertIn("SELECT STDDEV_SAMP(", chunk_sql)
        # PostgreSQL AVG(integer) returns NUMERIC; a BIGINT / BIGINT fold
        # truncates and must not be used for incremental chunk merges. The
        # chunk merge derives it with NUMERIC division of the merged SUM/COUNT.
        self.assertNotIn("SELECT AVG(whole)", chunk_sql)
        self.assertIn(")::NUMERIC / (", chunk_sql)
        self.assertIn("SELECT AVG(value)", chunk_sql)

        # MariaDB's native VAR_POP/STDDEV result can have different rounding
        # from a raw-moment fold. The chunk merge must call the native aggregate
        # for MySQL-family engines too, not only PostgreSQL.
        mysql_exact_plan = generate_materialized_view(
            exact_schema, exact_view, dialect="mysql", ignore_limitations=True, accept_limitations=FLOAT_OPT_IN
        )
        mysql_chunk_sql = "\\n".join(
            map(template_sql, mysql_exact_plan.incremental_backfill_spec.chunk_sql_templates)
        )
        self.assertIn("SELECT VAR_POP(", mysql_chunk_sql)
        self.assertIn("SELECT STDDEV_SAMP(", mysql_chunk_sql)
        self.assertNotIn("SELECT AVG(whole)", mysql_chunk_sql)
        self.assertIn("AS DECIMAL(65, 0)) /", mysql_exact_plan.reader_view_ddl.upper())

        # Chunk-fold recomputation must correlate an expression group against
        # its materialized projection alias, not a base-table column that the
        # backing table does not contain.
        derived_group_schema = """
        CREATE TABLE derived_group_rows (
            id INTEGER PRIMARY KEY,
            sub_cat TEXT,
            weight_cnt INTEGER
        );
        """
        derived_group_view = """
        CREATE VIEW derived_group_stats AS
        SELECT COALESCE(sub_cat, 'UNK') AS sc_norm,
               VAR_POP(weight_cnt) AS variance
        FROM derived_group_rows
        GROUP BY COALESCE(sub_cat, 'UNK');
        """
        derived_group_plan = generate_materialized_view(
            derived_group_schema, derived_group_view, dialect="postgres"
        )
        derived_group_chunk = "\\n".join(
            map(template_sql, derived_group_plan.incremental_backfill_spec.chunk_sql_templates)
        )
        backing_name = (
            derived_group_plan.backing_table_name.lower().replace('"', '').replace('`', '')
        )
        normalized_chunk = derived_group_chunk.lower().replace('"', '').replace('`', '')
        self.assertIn(f"{backing_name}.sc_norm", normalized_chunk)
        self.assertNotIn(f"{backing_name}.sub_cat", normalized_chunk)

    def test_24_metamorphic_mv_invariants_and_rebuild_consistency(self) -> None:
        schema = """
        CREATE TABLE invariant_items (
            id INTEGER PRIMARY KEY,
            grp TEXT NOT NULL,
            tag TEXT,
            value INTEGER NOT NULL
        );
        INSERT INTO invariant_items VALUES
            (1, 'A', 'x', 10),
            (2, 'A', 'x', 20),
            (3, 'A', 'y', 30),
            (4, 'B', 'x', 5),
            (5, 'B', NULL, 7);
        """
        view_sql = """
        CREATE VIEW invariant_summary AS
        SELECT grp, COUNT(*) AS row_count,
               COUNT(DISTINCT tag) AS distinct_tags,
               SUM(value) AS total_value,
               MIN(value) AS minimum_value,
               MAX(value) AS maximum_value
        FROM invariant_items
        GROUP BY grp;
        """
        conn = sqlite3.connect(":memory:")
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            manager = MaterializedViewManager(conn, dialect="sqlite")
            manager.apply_schema_ddl(schema)
            plan = manager.register_view(
                view_sql, incremental_backfill=True, batch_size=2,
                accept_limitations=SQLITE_FLOAT_OPT_IN,
            )

            live_sql = (
                "SELECT grp, COUNT(*) AS row_count, COUNT(DISTINCT tag) AS distinct_tags, "
                "SUM(value) AS total_value, MIN(value) AS minimum_value, "
                "MAX(value) AS maximum_value FROM invariant_items GROUP BY grp"
            )

            def assert_consistent(label: str) -> List[Tuple[Any, ...]]:
                visible = [
                    tuple(row)
                    for row in conn.execute(
                        f"SELECT grp, row_count, distinct_tags, total_value, "
                        f"minimum_value, maximum_value FROM {plan.view_name}"
                    ).fetchall()
                ]
                live = [tuple(row) for row in conn.execute(live_sql).fetchall()]
                self.assertTrue(
                    _rows_equal(visible, live),
                    f"{label}: materialized reader view diverged from the live SELECT",
                )

                backing = [
                    tuple(row)
                    for row in conn.execute(
                        f"SELECT grp, row_count, distinct_tags, total_value, "
                        f"minimum_value, maximum_value FROM {plan.backing_table_name}"
                    ).fetchall()
                ]
                self.assertTrue(
                    _rows_equal(visible, backing),
                    f"{label}: reader view and backing table diverged",
                )

                catalog = manager.get_catalog()
                self.assertIn(plan.view_name, catalog, f"{label}: catalog entry missing")
                entry = catalog[plan.view_name]
                self.assertEqual(entry["backing_table"], plan.backing_table_name)
                self.assertEqual(set(entry["aux_tables"]), set(plan.auxiliary_table_names))
                self.assertEqual(set(entry["trigger_names"]), set(plan.trigger_names))

                objects = {
                    (name, kind)
                    for name, kind in conn.execute(
                        "SELECT name, type FROM sqlite_master"
                    ).fetchall()
                }
                self.assertIn((plan.view_name, "view"), objects)
                self.assertIn((plan.backing_table_name, "table"), objects)
                for aux_name in plan.auxiliary_table_names:
                    self.assertIn((aux_name, "table"), objects)
                for trigger_name in plan.trigger_names:
                    self.assertIn((trigger_name, "trigger"), objects)

                # DISTINCT support is maintained in a reference-counted
                # auxiliary table. Every retained key must have a positive
                # count and must correspond exactly to one live (group, tag).
                # (the always-empty SQLite writer-probe table is not DISTINCT support)
                for aux_name in plan.auxiliary_table_names:
                    if aux_name.startswith("__matview_wp_"):
                        continue
                    aux_rows = conn.execute(
                        f"SELECT grp, __val, __ref_cnt FROM {aux_name}"
                    ).fetchall()
                    self.assertTrue(
                        all(int(row[2]) > 0 for row in aux_rows),
                        f"{label}: non-positive DISTINCT reference count in {aux_name}",
                    )
                    expected_aux = conn.execute(
                        "SELECT grp, tag, COUNT(*) FROM invariant_items "
                        "WHERE tag IS NOT NULL GROUP BY grp, tag"
                    ).fetchall()
                    self.assertTrue(
                        _rows_equal(
                            [(row[0], row[1], row[2]) for row in aux_rows],
                            [tuple(row) for row in expected_aux],
                        ),
                        f"{label}: DISTINCT auxiliary state diverged",
                    )
                return visible

            initial = assert_consistent("initial incremental backfill")

            # Insert followed by delete must be the identity transformation on
            # every visible aggregate and on the DISTINCT auxiliary state.
            conn.execute(
                "INSERT INTO invariant_items VALUES (10, 'A', 'z', 40)"
            )
            assert_consistent("insert before inverse delete")
            conn.execute("DELETE FROM invariant_items WHERE id = 10")
            after_inverse = assert_consistent("insert-delete restoration")
            self.assertTrue(_rows_equal(initial, after_inverse))

            # An UPDATE that assigns each column its current value is a
            # semantic no-op, including for groups and DISTINCT ref-counts.
            conn.execute("UPDATE invariant_items SET value = value, tag = tag WHERE id = 2")
            after_noop = assert_consistent("no-op update")
            self.assertTrue(_rows_equal(initial, after_noop))

            # Trigger effects and auxiliary ref-count changes must roll back
            # atomically with the base-table transaction.
            conn.commit()
            conn.execute("BEGIN")
            conn.execute("INSERT INTO invariant_items VALUES (11, 'A', 'rollback', 99)")
            conn.execute("UPDATE invariant_items SET grp = 'C', tag = 'changed' WHERE id = 1")
            conn.execute("DELETE FROM invariant_items WHERE id = 4")
            conn.rollback()
            after_rollback = assert_consistent("transaction rollback restoration")
            self.assertTrue(_rows_equal(initial, after_rollback))

            # Apply committed changes, then force a full rebuild. The rebuilt
            # materialization must equal the incrementally maintained result.
            conn.execute("UPDATE invariant_items SET value = value + 3 WHERE id IN (1, 5)")
            conn.commit()
            incremental_result = assert_consistent("committed multi-row update")
            rebuilt = manager.register_view(
                view_sql,
                incremental_backfill=False,
                force_rebuild=True,
            )
            self.assertEqual(rebuilt.view_name, plan.view_name)
            rebuilt_visible = [
                tuple(row)
                for row in conn.execute(
                    f"SELECT grp, row_count, distinct_tags, total_value, "
                    f"minimum_value, maximum_value FROM {rebuilt.view_name}"
                ).fetchall()
            ]
            rebuilt_live = [tuple(row) for row in conn.execute(live_sql).fetchall()]
            self.assertTrue(_rows_equal(rebuilt_visible, rebuilt_live))
            self.assertTrue(_rows_equal(incremental_result, rebuilt_visible))

            # The manager's catalog and all physical objects must be coherent
            # after replacement, not just the user-facing SELECT result.
            rebuilt_catalog = manager.get_catalog()[rebuilt.view_name]
            self.assertEqual(rebuilt_catalog["backing_table"], rebuilt.backing_table_name)
            rebuilt_objects = {
                (name, kind)
                for name, kind in conn.execute(
                    "SELECT name, type FROM sqlite_master"
                ).fetchall()
            }
            for trigger_name in rebuilt.trigger_names:
                self.assertIn((trigger_name, "trigger"), rebuilt_objects)
            for aux_name in rebuilt.auxiliary_table_names:
                self.assertIn((aux_name, "table"), rebuilt_objects)
        finally:
            conn.close()

    def test_filtered_projection_retracts_old_membership_on_update_and_delete(self) -> None:
        """Old-row predicate membership must govern retractions after UPDATE/DELETE."""
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(
                "CREATE TABLE filtered_source ("
                "id INTEGER PRIMARY KEY, bucket TEXT NOT NULL, amount INTEGER)"
            )
            conn.executemany(
                "INSERT INTO filtered_source VALUES (?, ?, ?)",
                [(1, "A", 12), (2, "B", 5), (3, "C", None)],
            )
            conn.commit()
            manager = MaterializedViewManager(conn, dialect="sqlite")
            view_sql = (
                "CREATE VIEW filtered_rows AS "
                "SELECT id, bucket, amount FROM filtered_source WHERE amount >= 10"
            )
            plan = manager.register_view(view_sql)
            self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)

            def assert_matches_live(label: str) -> None:
                actual = [
                    tuple(row)
                    for row in conn.execute(
                        f"SELECT id, bucket, amount FROM {plan.view_name} ORDER BY id"
                    ).fetchall()
                ]
                expected = [
                    tuple(row)
                    for row in conn.execute(
                        "SELECT id, bucket, amount FROM filtered_source "
                        "WHERE amount >= 10 ORDER BY id"
                    ).fetchall()
                ]
                self.assertEqual(
                    actual,
                    expected,
                    f"{label}: filtered materialized reader differs from live SELECT",
                )

            assert_matches_live("initial")
            conn.execute("UPDATE filtered_source SET amount = 4 WHERE id = 1")
            assert_matches_live("update out of predicate")
            conn.execute("UPDATE filtered_source SET amount = 15 WHERE id = 2")
            assert_matches_live("update into predicate")
            conn.execute("UPDATE filtered_source SET amount = 7 WHERE id = 2")
            assert_matches_live("update out of predicate again")
            conn.execute("UPDATE filtered_source SET amount = 20 WHERE id = 1")
            assert_matches_live("update back into predicate")
            conn.execute("DELETE FROM filtered_source WHERE id = 1")
            assert_matches_live("delete formerly matching row")
        finally:
            conn.close()

    def test_backfill_watermark_includes_cursor_row_update(self) -> None:
        """An UPDATE to the inclusive cursor row is already folded and must apply its delta."""
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(
                "CREATE TABLE watermark_source (id INTEGER PRIMARY KEY, bucket TEXT NOT NULL, amount INTEGER NOT NULL)"
            )
            conn.executemany(
                "INSERT INTO watermark_source VALUES (?, ?, ?)",
                [(1, "A", 10), (2, "A", 20), (3, "B", 30), (4, "B", 40)],
            )
            conn.commit()
            manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE)

            def update_inclusive_cursor(batch_idx: int, rows_done: int) -> None:
                if batch_idx == 1:
                    # With batch_size=2 the first committed chunk ends at PK=2.
                    # This row is already folded, so its UPDATE must be applied by
                    # the trigger rather than skipped by the pending-range watermark.
                    conn.execute(
                        "UPDATE watermark_source SET amount = 99 WHERE id = 2"
                    )

            plan = manager.register_view(
                "CREATE VIEW watermark_totals AS "
                "SELECT bucket, COUNT(*) AS n, SUM(amount) AS total "
                "FROM watermark_source GROUP BY bucket",
                incremental_backfill=True,
                batch_size=2,
                on_progress=update_inclusive_cursor,
                accept_limitations=SQLITE_FLOAT_OPT_IN,
            )
            actual = conn.execute(
                "SELECT bucket, n, total FROM watermark_totals ORDER BY bucket"
            ).fetchall()
            expected = conn.execute(
                "SELECT bucket, COUNT(*) AS n, SUM(amount) AS total "
                "FROM watermark_source GROUP BY bucket ORDER BY bucket"
            ).fetchall()
            self.assertEqual(
                actual,
                expected,
                "an UPDATE at the inclusive backfill cursor must not be skipped",
            )
            catalog = manager.get_catalog()[plan.view_name]
            self.assertEqual(catalog["backfill_active"], 0)
        finally:
            conn.close()

    def test_25b_commuting_dml_orders_preserve_distinct_aggregate_state(self) -> None:
        """Disjoint DML in every order: same reader rows and same DISTINCT bookkeeping (ported from PR #59).

        Each transition is checked against the live SELECT; the final reader
        rows and the DISTINCT auxiliary reference counts must be identical for
        all six permutations of an INSERT, a grouping-key/DISTINCT-value UPDATE
        and a DELETE touching disjoint rows.
        """
        import itertools

        schema = """
        CREATE TABLE commuting_items (id INTEGER PRIMARY KEY, grp TEXT NOT NULL, tag TEXT, value INTEGER NOT NULL);
        INSERT INTO commuting_items VALUES (1, 'A', 'x', 10), (2, 'A', 'x', 20), (3, 'A', 'y', 30),
            (4, 'B', 'x', 5), (5, 'B', NULL, 7);
        """
        live_sql = (
            "SELECT grp, COUNT(*) AS row_count, COUNT(DISTINCT tag) AS distinct_tags, "
            "SUM(value) AS total_value FROM commuting_items GROUP BY grp"
        )
        mutations = {
            "insert": "INSERT INTO commuting_items VALUES (10, 'A', 'z', 13)",
            "update": "UPDATE commuting_items SET grp = 'B', tag = 'z', value = 31 WHERE id = 2",
            "delete": "DELETE FROM commuting_items WHERE id = 4",
        }

        def run_order(order: Sequence[str]) -> Tuple[List[Tuple[Any, ...]], List[Tuple[Any, ...]]]:
            conn = sqlite3.connect(":memory:")
            try:
                manager = MaterializedViewManager(conn, dialect="sqlite")
                manager.apply_schema_ddl(schema)
                plan = manager.register_view(f"CREATE VIEW commuting_summary AS {live_sql};", accept_limitations=SQLITE_FLOAT_OPT_IN)
                self.assertTrue(plan.auxiliary_table_names)

                def reader() -> List[Tuple[Any, ...]]:
                    return sorted(tuple(r) for r in conn.execute(
                        f"SELECT grp, row_count, distinct_tags, total_value FROM {plan.view_name}"))

                def check(label: str) -> None:
                    live = sorted(tuple(r) for r in conn.execute(live_sql))
                    self.assertTrue(_rows_equal(reader(), live), f"{order} {label}: {reader()!r} != {live!r}")

                check("initial")
                for name in order:
                    conn.execute(mutations[name])
                    check(f"after {name}")
                aux = sorted(
                    tuple(r)
                    for a in plan.auxiliary_table_names
                    if not a.startswith("__matview_wp_")  # the SQLite writer-probe table
                    for r in conn.execute(f"SELECT grp, __val, __ref_cnt FROM {a}")
                )
                return reader(), aux
            finally:
                conn.close()

        results = {order: run_order(order) for order in itertools.permutations(mutations)}
        first_order, (first_rows, first_aux) = next(iter(results.items()))
        # Reference counts are exactly the live per-group tag multiplicities.
        self.assertEqual(
            first_aux,
            [("A", "x", 1), ("A", "y", 1), ("A", "z", 1), ("B", "z", 1)],
        )
        for order, (rows, aux) in results.items():
            with self.subTest(order=order):
                self.assertEqual(rows, first_rows, f"{order} vs {first_order}")
                self.assertEqual(aux, first_aux, f"{order} vs {first_order}")

    def test_25_join_aggregate_decrement_and_group_key_invariants(self) -> None:
        """Exercise join-delta retractions against an independent live SELECT oracle."""
        schema = """
        CREATE TABLE join_customers (
            id INTEGER PRIMARY KEY,
            segment TEXT NOT NULL
        );
        CREATE TABLE join_orders (
            id INTEGER PRIMARY KEY,
            customer_id INTEGER NOT NULL REFERENCES join_customers(id),
            amount INTEGER
        );
        INSERT INTO join_customers VALUES (1, 'A'), (2, 'A'), (3, 'B');
        INSERT INTO join_orders VALUES
            (10, 1, 11), (11, 1, 13), (12, 2, 17), (13, 3, 19),
            (14, 3, NULL), (15, 1, NULL);
        """
        view_sql = (
            "CREATE VIEW join_segment_totals AS "
            "SELECT c.segment, COUNT(*) AS joined_rows, COUNT(o.amount) AS valued_rows, "
            "SUM(o.amount) AS total_amount "
            "FROM join_customers c INNER JOIN join_orders o ON o.customer_id = c.id "
            "GROUP BY c.segment;"
        )
        live_sql = (
            "SELECT c.segment, COUNT(*) AS joined_rows, COUNT(o.amount) AS valued_rows, "
            "SUM(o.amount) AS total_amount "
            "FROM join_customers c INNER JOIN join_orders o ON o.customer_id = c.id "
            "GROUP BY c.segment"
        )
        conn = sqlite3.connect(":memory:")
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            manager = MaterializedViewManager(conn, dialect="sqlite")
            manager.apply_schema_ddl(schema)
            plan = manager.register_view(view_sql, accept_limitations=SQLITE_FLOAT_OPT_IN)
            self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)

            def assert_matches_live(label: str) -> List[Tuple[Any, ...]]:
                actual = [
                    tuple(row)
                    for row in conn.execute(
                        f"SELECT segment, joined_rows, valued_rows, total_amount "
                        f"FROM {plan.view_name} ORDER BY segment"
                    ).fetchall()
                ]
                expected = [
                    tuple(row)
                    for row in conn.execute(live_sql + " ORDER BY segment").fetchall()
                ]
                self.assertTrue(
                    _rows_equal(actual, expected),
                    f"{label}: join aggregate delta differs from live SELECT; "
                    f"actual={actual!r}, expected={expected!r}",
                )
                return actual

            initial = assert_matches_live("initial")
            # A key-changing UPDATE must retract the OLD joined tuples before
            # adding the NEW tuples. Run this first so the NEW-for-OLD mutant
            # fails by a semantic oracle assertion, not by referencing NEW in
            # a DELETE trigger where that pseudo-row does not exist.
            conn.execute(
                "UPDATE join_customers SET segment = 'B' WHERE id = 2"
            )
            after_group_move = assert_matches_live("move joined rows between groups")

            # Retraction from a group with multiple joined rows exercises SUM
            # decrement while the group remains present.
            conn.execute("DELETE FROM join_orders WHERE id = 10")
            after_one_delete = assert_matches_live("delete one contributing row")
            self.assertNotEqual(initial, after_one_delete)

            # Leave a NULL-only group after retracting its final non-NULL value.
            # SUM must become NULL while COUNT(*) remains one and COUNT(value) zero.
            conn.execute(
                "DELETE FROM join_orders WHERE customer_id = 1 AND amount IS NOT NULL"
            )
            after_null_only = assert_matches_live("retract final non-NULL value")
            self.assertIn(("A", 1, 0, None), after_null_only)
            self.assertNotEqual(after_group_move, after_null_only)

            # Restore non-NULL and NULL contributions and verify the group recovers.
            conn.execute("INSERT INTO join_orders VALUES (20, 1, 23)")
            conn.execute("INSERT INTO join_orders VALUES (21, 1, NULL)")
            assert_matches_live("reinsert into NULL-only group")
        finally:
            conn.close()

    def test_manager_register_view_enforces_limitations_before_install_and_warns_on_override(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE limitation_source (id INTEGER PRIMARY KEY, value INTEGER);")
        conn.executemany(
            "INSERT INTO limitation_source VALUES (?, ?);",
            [(1, 10), (2, 20)],
        )
        conn.commit()
        view_sql = (
            "CREATE VIEW limited_window AS "
            "SELECT id, ROW_NUMBER() OVER (ORDER BY id) AS rn "
            "FROM limitation_source;"
        )
        try:
            manager = MaterializedViewManager(conn, engine_version="sqlite:3.24.0")
            with self.assertRaises(EngineLimitationError) as raised:
                manager.register_view(view_sql)

            codes = {lim.code for lim in raised.exception.limitations}
            self.assertEqual(codes, {"SQLITE_VERSION_NO_WINDOW_FUNC"})
            self.assertNotIn("limited_window", manager.get_catalog())
            objects_after_rejection = {
                (name, kind)
                for name, kind in conn.execute(
                    "SELECT name, type FROM sqlite_master"
                ).fetchall()
            }
            self.assertNotIn(("__matview_store_limited_window", "table"), objects_after_rejection)
            self.assertNotIn(("limited_window", "view"), objects_after_rejection)

            override_manager = MaterializedViewManager(
                conn,
                engine_version="sqlite:3.24.0",
                ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
            )
            with warnings.catch_warnings(record=True) as emitted:
                warnings.simplefilter("always", EngineLimitationWarning)
                plan = override_manager.register_view(view_sql)

            limitation_warnings = [
                warning for warning in emitted
                if issubclass(warning.category, EngineLimitationWarning)
            ]
            self.assertEqual(len(limitation_warnings), 1)
            self.assertIn("SQLITE_VERSION_NO_WINDOW_FUNC", str(limitation_warnings[0].message))
            self.assertEqual(
                {lim.code for lim in plan.limitations},
                {"SQLITE_VERSION_NO_WINDOW_FUNC"},
            )
            self.assertIn(plan.view_name, override_manager.get_catalog())

            # The override really installed a usable plan on this runtime, but
            # the warning and limitation metadata remain visible to the caller.
            rows = conn.execute(
                f"SELECT id, rn FROM {plan.view_name} ORDER BY id;"
            ).fetchall()
            self.assertEqual(rows, [(1, 1), (2, 2)])
            override_manager.drop_view(plan.view_name)
            self.assertNotIn(plan.view_name, override_manager.get_catalog())

            # The declarative API must enforce the same default/override contract.
            # Reusing one compiled plan is important: compiling once to compare
            # signatures and again to install used to duplicate warnings and
            # could compute a different signature when watermark columns were
            # included for incremental backfills.
            sync_manager = MaterializedViewManager(
                conn, engine_version="sqlite:3.24.0"
            )
            with self.assertRaises(EngineLimitationError) as sync_raised:
                sync_manager.sync_views(
                    view_sql, incremental_backfill=True, batch_size=1
                )
            self.assertEqual(
                {lim.code for lim in sync_raised.exception.limitations},
                {"SQLITE_VERSION_NO_WINDOW_FUNC"},
            )
            self.assertNotIn("limited_window", sync_manager.get_catalog())

            with warnings.catch_warnings(record=True) as sync_warnings:
                warnings.simplefilter("always", EngineLimitationWarning)
                created = sync_manager.sync_views(
                    view_sql,
                    incremental_backfill=True,
                    batch_size=1,
                    ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
                )
            self.assertEqual(created, {"limited_window": "created"})
            self.assertEqual(
                sum(
                    issubclass(warning.category, EngineLimitationWarning)
                    for warning in sync_warnings
                ),
                1,
            )

            with warnings.catch_warnings(record=True) as repeat_warnings:
                warnings.simplefilter("always", EngineLimitationWarning)
                unchanged = sync_manager.sync_views(
                    view_sql,
                    incremental_backfill=True,
                    batch_size=1,
                    ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
                )
            self.assertEqual(unchanged, {"limited_window": "unchanged"})
            self.assertEqual(
                sum(
                    issubclass(warning.category, EngineLimitationWarning)
                    for warning in repeat_warnings
                ),
                1,
            )
            sync_manager.drop_view("limited_window")
        finally:
            conn.close()

    def test_snapshot_isolation_spans_group_key_and_offset_backfill_batches(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE snapshot_rows (id INTEGER, bucket TEXT NOT NULL, value INTEGER NOT NULL);"
        )
        conn.executemany(
            "INSERT INTO snapshot_rows VALUES (?, ?, ?);",
            [(i, f"b{i % 3}", i * 10) for i in range(1, 10)],
        )
        conn.commit()
        manager = MaterializedViewManager(conn)
        cases = (
            (
                "CREATE VIEW snapshot_grouped AS "
                "SELECT bucket, COUNT(DISTINCT value) AS n "
                "FROM snapshot_rows GROUP BY bucket;",
                "group_key_batch",
                "SELECT bucket, COUNT(DISTINCT value) AS n "
                "FROM snapshot_rows GROUP BY bucket;",
            ),
            (
                "CREATE VIEW snapshot_ranked AS "
                "SELECT id, ROW_NUMBER() OVER (ORDER BY id) AS row_num "
                "FROM snapshot_rows;",
                "offset_batch",
                "SELECT id, ROW_NUMBER() OVER (ORDER BY id) AS row_num "
                "FROM snapshot_rows;",
            ),
        )
        try:
            for view_sql, expected_mode, live_sql in cases:
                with self.subTest(mode=expected_mode):
                    plan = manager.register_view(view_sql, populate=False)
                    self.assertIsNotNone(plan.incremental_backfill_spec)
                    self.assertEqual(plan.incremental_backfill_spec.mode, expected_mode)
                    transaction_states: list[bool] = []

                    def on_progress(batch_idx: int, rows_done: int) -> None:
                        transaction_states.append(conn.in_transaction)

                    batches = manager.backfill_incrementally(
                        plan,
                        batch_size=2,
                        on_progress=on_progress,
                        snapshot_isolation=True,
                    )
                    self.assertGreaterEqual(batches, 2)
                    self.assertEqual(len(transaction_states), batches)
                    self.assertTrue(
                        all(transaction_states),
                        "snapshot mode committed between chunks and lost its transaction",
                    )
                    self.assertFalse(conn.in_transaction)
                    catalog_entry = manager.get_catalog()[plan.view_name]
                    self.assertEqual(catalog_entry["backfill_active"], 0)
                    self.assertIsNotNone(catalog_entry["backfill_cursor_pk"])
                    self.assertIsNotNone(catalog_entry["backfill_max_pk"])

                    actual = [
                        tuple(row)
                        for row in conn.execute(
                            f"SELECT * FROM {plan.view_name} ORDER BY 1;"
                        ).fetchall()
                    ]
                    expected = [
                        tuple(row)
                        for row in conn.execute(live_sql.rstrip(";") + " ORDER BY 1;").fetchall()
                    ]
                    self.assertEqual(actual, expected)
                    manager.drop_view(plan.view_name)
        finally:
            conn.close()

    def test_snapshot_isolation_setup_failure_is_not_silently_ignored(self) -> None:
        class FailingCursor:
            def __init__(self, fail_on: str) -> None:
                self.fail_on = fail_on
                self.statements: list[str] = []

            def execute(self, statement: str) -> None:
                self.statements.append(statement)
                if statement == self.fail_on:
                    raise RuntimeError("isolation setup rejected")

            def fetchone(self) -> None:
                return None

        class FailingConnection:
            # A driver that reports its (idle) transaction state, as the
            # manager requires before owning the transaction.
            in_transaction = False

            def __init__(self, fail_on: str) -> None:
                self.cursor_instance = FailingCursor(fail_on)
                self.rollback_calls = 0

            def cursor(self) -> FailingCursor:
                return self.cursor_instance

            def rollback(self) -> None:
                self.rollback_calls += 1

        conn = sqlite3.connect(":memory:")
        manager = MaterializedViewManager(conn)
        # Exercise the isolation-setup failure with a valid, non-composite plan.
        # Passing None tested an invalid argument and failed before the setup path.
        plan = generate_materialized_view(
            "CREATE TABLE snapshot_setup_failure_source (id INTEGER PRIMARY KEY);",
            "CREATE VIEW snapshot_setup_failure_view AS "
            "SELECT id FROM snapshot_setup_failure_source;",
            dialect=Dialect.SQLITE,
        )
        self.assertFalse(plan.sub_plans)
        original_conn = manager.conn
        original_dialect = manager.dialect
        cases = (
            (
                Dialect.POSTGRES,
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ;",
                ["SET TRANSACTION ISOLATION LEVEL REPEATABLE READ;"],
            ),
            (
                Dialect.MYSQL,
                "START TRANSACTION;",
                [
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ;",
                    "START TRANSACTION;",
                ],
            ),
            (
                Dialect.SQLITE,
                "SAVEPOINT __mv_backfill_snap;",
                ["SAVEPOINT __mv_backfill_snap;"],
            ),
        )
        try:
            for dialect, fail_on, expected_statements in cases:
                with self.subTest(dialect=dialect.value):
                    failing_conn = FailingConnection(fail_on)
                    manager.conn = failing_conn
                    manager.dialect = dialect
                    # The MySQL lock probes are derived from the schema before
                    # the snapshot starts; this test is about the snapshot.
                    manager._mysql_lock_probe_stmts = lambda *_a, **_k: []
                    with self.assertRaisesRegex(
                        RuntimeError,
                        f"Unable to establish snapshot isolation for {dialect.value} backfill",
                    ):
                        manager.backfill_incrementally(plan, snapshot_isolation=True)
                    # PostgreSQL lifecycle operations first read the
                    # connection's search_path to pin it.
                    self.assertEqual(
                        [s for s in failing_conn.cursor_instance.statements if "current_schemas" not in s],
                        expected_statements,
                    )
                    self.assertEqual(failing_conn.rollback_calls, 1)
        finally:
            manager.conn = original_conn
            manager.dialect = original_dialect
            conn.close()

    def test_limited_plan_helper_checks_default_contract_before_override(self) -> None:
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, grp TEXT, val INTEGER);"
        supported, was_overridden, codes = _compile_plan_for_test(
            schema, "CREATE VIEW v_supported AS SELECT id, val FROM t;", dialect=Dialect.SQLITE
        )
        self.assertFalse(was_overridden)
        self.assertEqual(codes, ())
        self.assertFalse(supported.limitations)

        best_effort, was_overridden, codes = _compile_plan_for_test(
            schema,
            "CREATE VIEW v_limited AS SELECT grp, COUNT(*) AS n FROM t GROUP BY grp;",
            dialect=Dialect.MYSQL,
        )
        self.assertTrue(was_overridden)
        self.assertTrue(codes)
        self.assertTrue(set(codes).issubset({lim.code for lim in best_effort.limitations}))


    def test_variable_schema_fuzzer_produces_diverse_reproducible_structures(self) -> None:
        self.assertEqual(
            VariableSchemaDifferentialFuzzer(123).generate_scenario(4),
            VariableSchemaDifferentialFuzzer(123).generate_scenario(4),
        )
        shapes = []
        topologies, table_counts = set(), set()
        expression_coverage, predicate_coverage = set(), set()
        for seed in range(64):
            schema, views, seeds, mutations, shape = VariableSchemaDifferentialFuzzer(seed).generate_scenario(1)
            shapes.append((
                shape["topology"], shape["table_count"], shape["column_counts"],
                shape["amount_types"], shape["foreign_key_count"],
                shape["composite_primary_key_tables"], shape["nullable_columns"],
            ))
            topologies.add(shape["topology"])
            table_counts.add(shape["table_count"])
            self.assertGreaterEqual(len(views), shape["table_count"])
            self.assertGreater(len(seeds), shape["table_count"])
            self.assertGreaterEqual(len(mutations), 5)
            self.assertEqual(
                set(shape["dml_statement_kinds"]),
                {"INSERT_VALUES", "INSERT_SELECT", "UPDATE", "UPDATE_KEY", "UPDATE_NOOP", "DELETE", "UPSERT"},
            )
            self.assertGreater(shape["max_expression_depth"], 0)
            self.assertGreater(shape["max_predicate_depth"], 0)
            self.assertTrue(shape["expression_nodes"])
            self.assertTrue(shape["predicate_nodes"])
            expression_coverage.update(shape["expression_nodes"])
            predicate_coverage.update(shape["predicate_nodes"])

            conn = sqlite3.connect(":memory:")
            try:
                conn.execute("PRAGMA foreign_keys = ON;")
                conn.executescript(schema)
                for seed_sql in seeds:
                    conn.execute(seed_sql)
                conn.commit()
                # Execute the complete generated DML sequence with real FK checks.
                for _, mutation_sql in mutations:
                    conn.execute(mutation_sql)
                conn.commit()
            finally:
                conn.close()
        self.assertGreaterEqual(len(topologies), 6)
        self.assertGreaterEqual(len(table_counts), 4)
        self.assertGreaterEqual(len(set(shapes)), 48)
        generated_features = set()
        action_coverage = set()
        density_coverage = set()
        for seed in range(64):
            _, _, _, _, shape = VariableSchemaDifferentialFuzzer(seed).generate_scenario(1)
            generated_features.add(shape["topology"])
            generated_features.update(shape["amount_types"])
            generated_features.add("generated" if shape["generated_columns"] else "plain")
            generated_features.add("indexed" if shape["index_count"] else "unindexed")
            action_coverage.update(shape["fk_delete_actions"])
            density_coverage.update(
                name for name, key in (("empty", "empty_tables"), ("sparse", "sparse_tables"), ("dense", "dense_tables"))
                if shape[key]
            )
        self.assertTrue({"cycle", "mixed"} <= generated_features)
        self.assertTrue({"CASCADE", "SET NULL", "RESTRICT"} <= action_coverage)
        self.assertTrue({"empty", "sparse", "dense"} <= density_coverage)

        campaign, coverage = VariableSchemaDifferentialFuzzer(991).generate_campaign(
            12, candidates_per_scenario=6
        )
        self.assertEqual(len(campaign), 12)
        self.assertGreaterEqual(coverage["distinct_structures"], 10)
        self.assertGreaterEqual(coverage["feature_count"], 15)
        # The campaign score must account for DML grammar, not just schema
        # topology. These features are collected from the selected scenarios.
        campaign_features = coverage["feature_occurrences"]
        self.assertEqual(
            coverage["dml_statement_kinds"],
            sorted(key.removeprefix("dml_kind:") for key in campaign_features
                   if key.startswith("dml_kind:")),
        )
        self.assertEqual(
            coverage["dml_expression_productions"],
            sorted(key.removeprefix("dml_expression:") for key in campaign_features
                   if key.startswith("dml_expression:")),
        )
        self.assertEqual(
            coverage["dml_predicate_productions"],
            sorted(key.removeprefix("dml_predicate:") for key in campaign_features
                   if key.startswith("dml_predicate:")),
        )
        self.assertTrue(coverage["dml_expression_depths"])
        self.assertTrue(coverage["dml_predicate_depths"])
        for kind in ("INSERT_VALUES", "INSERT_SELECT", "UPDATE", "DELETE", "UPSERT"):
            self.assertIn(kind, coverage["dml_statement_kinds"])
        self.assertTrue(
            any(key.startswith("dml_expression:") for key in campaign_features)
        )
        self.assertTrue(
            any(key.startswith("dml_predicate:") for key in campaign_features)
        )
        self.assertTrue({
            "add", "safe_subtract", "multiply", "divide", "modulo",
            "abs", "round", "case", "coalesce", "literal",
        } <= expression_coverage)
        self.assertTrue(
            {
                "and", "or", "not",
                "id_eq", "id_ne", "id_gt", "id_lt", "id_between", "id_in",
                "qty_null", "qty_not_null", "qty_ge", "qty_le", "qty_between",
                "amount_null", "amount_le", "amount_gt",
                "label_null", "label_eq", "label_ne", "label_like",
            } <= predicate_coverage
        )

    def test_variable_schema_fuzzer_executes_across_dialects(self) -> None:
        runner = MVTestRunner()
        expected_views = 0
        expected_assertions = 0
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            schema, views, seeds, mutations, shape = VariableSchemaDifferentialFuzzer(
                314159
            ).generate_scenario(2, dialect=dialect)
            self.assertEqual(
                set(shape["dml_statement_kinds"]),
                {"INSERT_VALUES", "INSERT_SELECT", "UPDATE", "UPDATE_KEY", "UPDATE_NOOP", "DELETE", "UPSERT"},
            )
            upserts = [
                mutation_sql
                for mutation_label, mutation_sql in mutations
                if "upsert" in mutation_label
            ]
            if "code VARCHAR(12)" in schema:
                generated_dml = "\\n".join(sql for _, sql in mutations)
                self.assertIn("'c0_insert_a'", generated_dml)
                self.assertNotIn("'vs2_code_insert_a'", generated_dml)
                self.assertLessEqual(len("c0_insert_a"), 12)
            if dialect == Dialect.MYSQL:
                self.assertTrue(all("ON DUPLICATE KEY UPDATE" in sql for sql in upserts))
            else:
                self.assertTrue(all("ON CONFLICT" in sql for sql in upserts))
            runner.run_batch(
                f"VariableSchema(seed=314159,{dialect.value},{shape['topology']})",
                schema, views[:8], seeds, mutations[:9], dialect=dialect,
            )
            view_count = min(8, len(views))
            mutation_count = min(9, len(mutations))
            expected_views += view_count
            expected_assertions += view_count * (mutation_count + 1)
        self.assertEqual(runner.total_views, expected_views)
        self.assertEqual(runner.total_assertions, expected_assertions)


    def test_parser_token_scanners_preserve_quoted_comment_markers(self) -> None:
        sql = (
            "SELECT '-- not a comment', '/* still a string */', "
            "`column--name`, 1 /* remove this */ -- and this\n"
            "FROM items;"
        )
        self.assertEqual(
            _strip_sql_comments(sql),
            "SELECT '-- not a comment', '/* still a string */', `column--name`, 1 FROM items;",
        )

    def test_parser_top_level_split_ignores_nested_and_quoted_separators(self) -> None:
        fragment = "COALESCE(a, 'x,y'), printf('semi;colon', b), `odd,name`"
        self.assertEqual(
            _split_top_level(fragment),
            ["COALESCE(a, 'x,y')", "printf('semi;colon', b)", "`odd,name`"],
        )
        script = "CREATE TABLE a (v TEXT DEFAULT 'semi;colon'); CREATE TABLE b (id INTEGER);"
        self.assertEqual(
            _split_top_level(script, ";"),
            [
                "CREATE TABLE a (v TEXT DEFAULT 'semi;colon')",
                "CREATE TABLE b (id INTEGER)",
            ],
        )

    def test_parser_multiple_schema_and_view_statements_preserve_literal_contents(self) -> None:
        schemas = parse_table_schema(
            "CREATE TABLE items (id INTEGER PRIMARY KEY, "
            "label TEXT DEFAULT 'semi;comma, -- literal /* text */'); "
            "CREATE TABLE other_items (id INTEGER, label TEXT);"
        )
        self.assertEqual(set(schemas), {"items", "other_items"})
        self.assertIn("label", schemas["items"].columns)

        views = parse_view_definitions(
            "CREATE VIEW item_a AS SELECT id FROM items "
            "WHERE label = 'semi;colon'; "
            "CREATE VIEW item_b AS SELECT id FROM items "
            "WHERE label = 'comma,paren() -- literal';",
            known_tables={"items"},
        )
        self.assertEqual([view.view_name for view in views], ["item_a", "item_b"])

    def test_parser_scanners_preserve_postgres_dollar_quoted_literals(self) -> None:
        fragment = "SELECT $$comma, semi; -- /* stays literal */$$, 7"
        self.assertEqual(
            _split_top_level(fragment),
            ["SELECT $$comma, semi; -- /* stays literal */$$", "7"],
        )
        script = "SELECT $body$left; -- /* right */$body$; SELECT 2;"
        self.assertEqual(
            _split_top_level(script, ";"),
            ["SELECT $body$left; -- /* right */$body$", "SELECT 2"],
        )
        commented = (
            "SELECT $body$-- keep /* keep */; $body$, 1 "
            "/* remove */ -- remove\nFROM items"
        )
        self.assertEqual(
            _strip_sql_comments(commented),
            "SELECT $body$-- keep /* keep */; $body$, 1 FROM items",
        )





import random

import secrets
from matview.bound_sql import BoundSQL

class DifferentialSQLFuzzer:
    def __init__(self, seed: int = 20261106) -> None:
        self.seed = seed

    @staticmethod
    def generate_variable_schema_scenario(
        seed: int = 20261107,
        scenario_idx: int = 1,
        dialect: Dialect = Dialect.SQLITE,
        views_count: int = 24,
        mutations_count: int = 32,
    ) -> Tuple[str, List[Tuple[str, str]], List[str], List[Tuple[str, str]], Dict[str, Any]]:
        return VariableSchemaDifferentialFuzzer(seed).generate_scenario(
            scenario_idx,
            views_count=views_count,
            mutations_count=mutations_count,
            dialect=dialect,
        )

    def generate_scenario(
        self,
        scenario_idx: int,
        dialect: Dialect = Dialect.SQLITE,
        views_count: int = 80,
        mutations_count: int = 60,
        strict: bool = False,
    ) -> Tuple[str, List[Tuple[str, str]], List[str], List[Tuple[str, str]]]:
        """Generate one scenario; ``strict`` declares every source table ``STRICT`` (SQLite only).

        The schema only uses STRICT-legal column types (INTEGER/REAL/TEXT) and the
        data and DML are identical to the non-strict scenario (same rng stream), so
        a strict run is the same workload against typed storage.
        """
        if strict and dialect != Dialect.SQLITE:
            raise ValueError("strict source tables exist only on SQLite")
        rng = random.Random((self.seed * 1000003) ^ (scenario_idx * 104729))
        p = f"fz{scenario_idx}"
        # Views of the last generated scenario that MySQL is known to refuse
        # falsely: name -> the items its refusal lists.
        self.mysql_false_refusals: Dict[str, Tuple[str, ...]] = {}

        root_names = ["sectors", "regions", "hubs", "zones", "divisions"]
        dim_names = ["orgs", "customers", "accounts", "merchants", "tenants"]
        fact_names = ["txns", "orders", "events", "records", "entries"]
        c1_names = ["tags", "badges", "labels", "flags_map"]
        c2_names = ["allocs", "splits", "tranches", "slices"]

        t_root = f"{p}_{rng.choice(root_names)}"
        t_dim = f"{p}_{rng.choice(dim_names)}"
        t_fact = f"{p}_{rng.choice(fact_names)}"
        t_comp1 = f"{p}_{rng.choice(c1_names)}"
        t_comp2 = f"{p}_{rng.choice(c2_names)}"

        cats_a = rng.sample(["alpha", "beta", "gamma", "delta", "omega", "sigma", "theta", "zeta"], 6)
        cats_b = rng.sample(["hw", "sw", "cloud", "ai", "sec", "infra", "mobile", "data"], 6)
        tiers = rng.sample(["gold", "silver", "vip", "std", "plat", "core"], 5)
        codes = rng.sample(["NA", "EU", "APAC", "LATAM", "EMEA", "ANZ"], 5)
        tag_keys = rng.sample(["urgent", "bulk", "promo", "audit", "p0", "review"], 5)
        alloc_keys = rng.sample(["A100", "B200", "C300", "D400", "E500", "F600"], 5)

        schema_sql = f"""
        CREATE TABLE {t_root} (
            id INTEGER PRIMARY KEY,
            code TEXT NOT NULL,
            country TEXT,
            active INTEGER NOT NULL
        );
        CREATE TABLE {t_dim} (
            id INTEGER PRIMARY KEY,
            root_id INTEGER,
            parent_id INTEGER,
            pname TEXT NOT NULL,
            tier TEXT,
            quota INTEGER NOT NULL,
            score REAL
        );
        CREATE TABLE {t_fact} (
            id INTEGER PRIMARY KEY,
            parent_id INTEGER,
            grp_str TEXT NOT NULL,
            sub_cat TEXT,
            val_int INTEGER,
            val_flt REAL,
            weight_cnt INTEGER NOT NULL,
            priority INTEGER NOT NULL,
            flag INTEGER NOT NULL
        );
        CREATE TABLE {t_comp1} (
            ref_id INTEGER NOT NULL,
            tag_key TEXT NOT NULL,
            pts INTEGER NOT NULL,
            bonus INTEGER,
            PRIMARY KEY (ref_id, tag_key)
        );
        CREATE TABLE {t_comp2} (
            fact_id INTEGER NOT NULL,
            alloc_code TEXT NOT NULL,
            slot_no INTEGER NOT NULL,
            amount REAL NOT NULL,
            active_flag INTEGER NOT NULL,
            PRIMARY KEY (fact_id, alloc_code, slot_no)
        );
        """

        seed_sqls: List[str] = []
        num_roots = rng.randint(4, 6)
        for rid in range(1, num_roots + 1):
            c_code = codes[(rid - 1) % len(codes)]
            c_country = "NULL" if rid == num_roots else f"'{c_code}_HQ'"
            act = 1 if rid % 2 == 1 else 0
            seed_sqls.append(f"INSERT INTO {t_root} VALUES ({rid}, '{c_code}', {c_country}, {act});")

        num_dims = rng.randint(6, 9)
        for pid in range(1, num_dims + 1):
            r_ref = "NULL" if pid == num_dims else str(((pid - 1) % num_roots) + 1)
            p_parent = "NULL" if pid <= 2 else str(((pid - 2) % 2) + 1)
            t_val = "NULL" if pid % 4 == 0 else f"'{tiers[(pid - 1) % len(tiers)]}'"
            quota = rng.randint(10, 120)
            score = "NULL" if pid % 5 == 0 else f"{rng.randint(5, 95) * 1.5:.1f}"
            seed_sqls.append(
                f"INSERT INTO {t_dim} VALUES ({pid}, {r_ref}, {p_parent}, 'ORG_{pid}', {t_val}, {quota}, {score});"
            )

        next_fact_id = 1
        num_initial_facts = rng.randint(14, 20)
        for _ in range(num_initial_facts):
            fid = next_fact_id
            next_fact_id += 1
            p_ref = "NULL" if rng.random() < 0.2 else str(rng.randint(1, num_dims))
            g_str = rng.choice(cats_a)
            s_cat = "NULL" if rng.random() < 0.25 else f"'{rng.choice(cats_b)}'"
            v_int = "NULL" if rng.random() < 0.25 else str(rng.randint(1, 60))
            v_flt = "NULL" if rng.random() < 0.2 else f"{rng.randint(1, 40) * 2.5:.1f}"
            w_cnt = rng.randint(1, 20)
            prio = rng.randint(1, 5)
            flg = rng.choice([0, 1])
            seed_sqls.append(
                f"INSERT INTO {t_fact} VALUES ({fid}, {p_ref}, '{g_str}', {s_cat}, {v_int}, {v_flt}, {w_cnt}, {prio}, {flg});"
            )
            if fid in (1, 3, 6) and next_fact_id <= num_initial_facts + 5:
                dup_id = next_fact_id
                next_fact_id += 1
                seed_sqls.append(
                    f"INSERT INTO {t_fact} VALUES ({dup_id}, {p_ref}, '{g_str}', {s_cat}, {v_int}, {v_flt}, {w_cnt}, {prio}, {flg});"
                )

        used_c1 = set()
        for _ in range(12):
            rf = rng.randint(1, 10)
            tk = rng.choice(tag_keys)
            if (rf, tk) not in used_c1:
                used_c1.add((rf, tk))
                pts = rng.randint(1, 30)
                bon = "NULL" if rng.random() < 0.3 else str(rng.randint(1, 15))
                seed_sqls.append(f"INSERT INTO {t_comp1} VALUES ({rf}, '{tk}', {pts}, {bon});")

        used_c2 = set()
        for _ in range(12):
            fid = rng.randint(1, 12)
            ac = rng.choice(alloc_keys)
            sl = rng.randint(1, 3)
            if (fid, ac, sl) not in used_c2:
                used_c2.add((fid, ac, sl))
                amt = f"{rng.randint(5, 60) * 1.5:.1f}"
                af = rng.choice([0, 1])
                seed_sqls.append(f"INSERT INTO {t_comp2} VALUES ({fid}, '{ac}', {sl}, {amt}, {af});")

        views: List[Tuple[str, str]] = []
        seen_sqls = set()
        v_idx_holder = [0]

        def add_v(tag: str, select_sql: str, mysql_refused_items: Tuple[str, ...] = ()) -> None:
            if len(views) >= views_count:
                return
            norm_s = select_sql.strip().lower()
            if norm_s in seen_sqls:
                return
            seen_sqls.add(norm_s)
            v_idx_holder[0] += 1
            vn = f"{p}_v{v_idx_holder[0]:03d}_{tag}"
            views.append((vn, f"CREATE VIEW {vn} AS {select_sql};"))
            if mysql_refused_items:
                self.mysql_false_refusals[vn] = mysql_refused_items

        w_filters = [
            "",
            "WHERE flag = 1",
            "WHERE flag = 0",
            f"WHERE weight_cnt >= {rng.randint(3, 8)}",
            f"WHERE priority >= {rng.randint(2, 4)}",
            f"WHERE grp_str IN ('{cats_a[0]}', '{cats_a[1]}', '{cats_a[2]}')",
            "WHERE sub_cat IS NOT NULL AND val_int IS NOT NULL",
            "WHERE sub_cat IS NULL OR flag = 1",
            f"WHERE (flag = 1 OR weight_cnt >= {rng.randint(4, 10)}) AND weight_cnt <= 22",
            f"WHERE priority BETWEEN 1 AND {rng.randint(3, 5)} AND weight_cnt >= 2",
        ]

        grp_candidates = [
            ("grp_str", "grp_str"),
            ("sub_cat", "sub_cat"),
            ("flag", "flag"),
            ("priority", "priority"),
            ("grp_str, sub_cat", "grp_str, sub_cat"),
            ("grp_str, flag", "grp_str, flag"),
            ("sub_cat, flag", "sub_cat, flag"),
            ("grp_str, priority", "grp_str, priority"),
            ("grp_str, sub_cat, flag", "grp_str, sub_cat, flag"),
            ("COALESCE(sub_cat, 'UNK') AS sc_norm", "COALESCE(sub_cat, 'UNK')"),
            ("LOWER(grp_str) AS l_grp", "LOWER(grp_str)"),
            ("UPPER(COALESCE(sub_cat, grp_str)) AS u_cat", "UPPER(COALESCE(sub_cat, grp_str))"),
            (f"CASE WHEN weight_cnt >= 8 THEN 'heavy' ELSE 'light' END AS w_bucket", f"CASE WHEN weight_cnt >= 8 THEN 'heavy' ELSE 'light' END"),
            (f"CASE WHEN priority >= 3 THEN 'high' WHEN priority = 2 THEN 'med' ELSE 'low' END AS p_tier", f"CASE WHEN priority >= 3 THEN 'high' WHEN priority = 2 THEN 'med' ELSE 'low' END"),
        ]

        # Family 1: Projections & SELECT DISTINCT (up to 10 views)
        for p_i in range(5):
            wf = rng.choice(w_filters[1:])
            c_mult = rng.randint(2, 5)
            add_v(
                f"proj_{p_i}",
                f"SELECT id, grp_str, COALESCE(sub_cat, 'none') AS sc, weight_cnt * {c_mult} + priority AS metric_w, COALESCE(val_int, 0) AS vi, flag FROM {t_fact} {wf}",
            )
        dist_Patterns = [
            "grp_str, sub_cat, flag",
            "COALESCE(sub_cat, grp_str) AS merged_cat, flag",
            "grp_str, priority",
            "sub_cat, priority, flag",
            "parent_id, grp_str",
        ]
        for d_i, dp in enumerate(dist_Patterns):
            wf = rng.choice(w_filters)
            w_sp = f" {wf}" if wf else ""
            add_v(f"distinct_{d_i}", f"SELECT DISTINCT {dp} FROM {t_fact}{w_sp}")

        # Family 2: Single-table Grouped Algebraic, Statistical, Bitwise, Boolean & Compound Aggregates (up to 25 views)
        base_aggs = [
            "COUNT(*) AS c_all",
            "COUNT(val_int) AS c_int",
            "COUNT(sub_cat) AS c_sc",
            "SUM(val_int) AS s_int",
            "SUM(val_flt) AS s_flt",
            "SUM(weight_cnt) AS s_w",
            "AVG(val_flt) AS a_flt",
            "AVG(val_int) AS a_int",
            "MIN(weight_cnt) AS mn_w",
            "MAX(weight_cnt) AS mx_w",
            "MIN(val_int) AS mn_vi",
            "MAX(val_int) AS mx_vi",
            "SUM(val_int * weight_cnt) AS w_sum",
            "SUM(weight_cnt * priority) AS wp_sum",
            "VAR_POP(val_flt) AS vp_flt",
            "VAR_POP(weight_cnt) AS vp_w",
            "BIT_AND(weight_cnt) AS ba_w",
            "BIT_OR(weight_cnt) AS bo_w",
            "BIT_XOR(weight_cnt) AS bx_w",
            "BIT_XOR(priority) AS bx_p",
        ]
        if dialect == Dialect.SQLITE:
            base_aggs.extend([
                "TOTAL(val_flt) AS tot_flt",
                "SUM(weight_cnt) FILTER (WHERE flag = 1) AS filt_w",
                "COUNT(*) FILTER (WHERE priority >= 3) AS filt_p",
            ])
        elif dialect == Dialect.POSTGRES:
            base_aggs.extend([
                "STDDEV_POP(val_flt) AS sdp_flt",
                "SUM(weight_cnt) FILTER (WHERE flag = 1) AS filt_w",
                "COUNT(*) FILTER (WHERE priority >= 3) AS filt_p",
            ])
        else:
            base_aggs.append("STDDEV_POP(val_flt) AS sdp_flt")

        for g_i in range(18):
            g_sel, g_by = grp_candidates[g_i % len(grp_candidates)]
            w_cl = rng.choice(w_filters)
            w_sp = f" {w_cl}" if w_cl else ""
            c_aggs = rng.sample(base_aggs, rng.randint(3, min(7, len(base_aggs))))
            hav = ""
            if g_i % 4 == 0:
                hav = f" HAVING COUNT(*) >= {rng.randint(1, 3)}"
            elif g_i % 4 == 1:
                hav = f" HAVING COALESCE(SUM(weight_cnt), 0) >= {rng.randint(5, 18)}"
            elif g_i % 4 == 2:
                hav = f" HAVING COUNT(*) >= 1 AND COALESCE(MAX(weight_cnt), 0) >= {rng.randint(4, 10)}"
            add_v(f"alg_grp_{g_i}", f"SELECT {g_sel}, {', '.join(c_aggs)} FROM {t_fact}{w_sp} GROUP BY {g_by}{hav}")

        # Hidden GROUP BY, No COUNT(*), Compound Arithmetic, Dimension & Composite PK table aggs
        add_v("alg_hidden_1", f"SELECT COUNT(*) AS cnt, SUM(val_int) AS si, MIN(weight_cnt) AS mnw, MAX(weight_cnt) AS mxw FROM {t_fact} WHERE flag = 1 GROUP BY grp_str")
        add_v("alg_hidden_2", f"SELECT SUM(weight_cnt) AS sw, AVG(val_flt) AS af FROM {t_fact} GROUP BY grp_str, sub_cat")
        add_v("alg_no_cnt_1", f"SELECT grp_str, SUM(val_flt) AS sf, AVG(val_int) AS ai, MIN(weight_cnt) AS mnw, MAX(weight_cnt) AS mxw, BIT_XOR(weight_cnt) AS bxw FROM {t_fact} GROUP BY grp_str")
        add_v("alg_no_cnt_2", f"SELECT sub_cat, SUM(val_int) AS si, VAR_POP(val_flt) AS vp, BIT_OR(weight_cnt) AS bow FROM {t_fact} GROUP BY sub_cat")
        add_v("alg_compound_1", f"SELECT grp_str, COUNT(*) AS cnt, COALESCE(SUM(val_int * weight_cnt), 0) - COALESCE(SUM(val_int), 0) AS net_v, COALESCE(MAX(weight_cnt) - MIN(weight_cnt), 0) AS span_w FROM {t_fact} GROUP BY grp_str")
        add_v("alg_compound_2", f"SELECT grp_str, flag, COUNT(*) - COUNT(val_int) AS null_vi_cnt, COALESCE(SUM(weight_cnt * priority), 0) + COALESCE(SUM(weight_cnt), 0) AS comb_w FROM {t_fact} GROUP BY grp_str, flag")
        add_v("alg_dim_tier", f"SELECT tier, COUNT(*) AS cnt, SUM(quota) AS sq, AVG(score) AS a_sc, MIN(quota) AS mnq, MAX(quota) AS mxq FROM {t_dim} GROUP BY tier")
        add_v("alg_comp_pk1", f"SELECT tag_key, COUNT(*) AS cnt, SUM(pts) AS s_pts, SUM(bonus) AS s_bon, AVG(pts) AS a_pts, MIN(pts) AS mn_p, MAX(pts) AS mx_p FROM {t_comp1} GROUP BY tag_key")
        add_v("alg_comp_pk2", f"SELECT alloc_code, active_flag, COUNT(*) AS cnt, SUM(amount) AS tot_amt, AVG(amount) AS avg_amt, MIN(amount) AS mn_a, MAX(amount) AS mx_a FROM {t_comp2} GROUP BY alloc_code, active_flag")

        # Family 3: Reference-Counted DISTINCT Aggregates (8 views)
        dist_agg_pool = [
            "COUNT(DISTINCT sub_cat) AS cd_sc",
            "COUNT(DISTINCT val_int) AS cd_vi",
            "COUNT(DISTINCT priority) AS cd_pr",
            "SUM(DISTINCT weight_cnt) AS sd_w",
            "SUM(DISTINCT val_int) AS sd_vi",
            "AVG(DISTINCT val_flt) AS ad_vf",
            "SUM(weight_cnt) AS s_w",
            "BIT_XOR(weight_cnt) AS bx_w",
            "VAR_POP(val_flt) AS vp_vf",
            "COUNT(*) AS cnt",
        ]
        for d_i in range(8):
            g_sel, g_by = grp_candidates[d_i % 8]
            w_cl = rng.choice(w_filters[:6])
            w_sp = f" {w_cl}" if w_cl else ""
            d_aggs = rng.sample(dist_agg_pool, 4)
            if not any("DISTINCT" in a for a in d_aggs):
                d_aggs[0] = "COUNT(DISTINCT sub_cat) AS cd_sc"
            add_v(f"dist_agg_{d_i}", f"SELECT {g_sel}, {', '.join(d_aggs)} FROM {t_fact}{w_sp} GROUP BY {g_by}")

        # Family 4: Ungrouped Global Aggregates (6 views)
        add_v("global_full", f"SELECT COUNT(*) AS cnt, COUNT(val_int) AS ci, SUM(val_int) AS si, AVG(val_flt) AS af, MIN(weight_cnt) AS mnw, MAX(weight_cnt) AS mxw, VAR_POP(val_flt) AS vp, BIT_XOR(weight_cnt) AS bx FROM {t_fact}")
        add_v("global_filtered_nocnt", f"SELECT SUM(val_int) AS si, AVG(val_flt) AS af, MIN(weight_cnt) AS mnw, MAX(weight_cnt) AS mxw, COUNT(DISTINCT grp_str) AS cd_g FROM {t_fact} WHERE flag = 1 AND weight_cnt >= 10")
        add_v("global_dim", f"SELECT COUNT(*) AS cnt, SUM(quota) AS sq, AVG(score) AS a_sc, MIN(quota) AS mnq, MAX(quota) AS mxq FROM {t_dim} WHERE quota >= 20")
        add_v("global_comp1", f"SELECT COUNT(*) AS cnt, SUM(pts) AS sp, COUNT(DISTINCT tag_key) AS cd_tk, MIN(pts) AS mnp, MAX(pts) AS mxp FROM {t_comp1}")
        add_v("global_comp2", f"SELECT COUNT(*) AS cnt, SUM(amount) AS sa, AVG(amount) AS aa, MIN(amount) AS mna, MAX(amount) AS mxa FROM {t_comp2} WHERE active_flag = 1")
        add_v("global_bit_only", f"SELECT BIT_OR(weight_cnt) AS bo, BIT_XOR(weight_cnt) AS bx, BIT_AND(weight_cnt) AS ba, SUM(weight_cnt) AS sw FROM {t_fact} WHERE priority >= 4")

        # Family 5: Multi-Table Joins (14 views)
        add_v("join_2t_agg_1", f"SELECT p.tier, m.grp_str, COUNT(*) AS cnt, SUM(m.weight_cnt * p.quota) AS w_quota, AVG(m.val_flt) AS af, MIN(m.weight_cnt) AS mnw, MAX(m.weight_cnt) AS mxw, BIT_XOR(m.weight_cnt) AS bx FROM {t_fact} m INNER JOIN {t_dim} p ON m.parent_id = p.id WHERE m.flag = 1 GROUP BY p.tier, m.grp_str")
        add_v("join_2t_agg_2", f"SELECT COALESCE(p.tier, 'NONE') AS t_norm, LOWER(m.grp_str) AS l_grp, COUNT(*) AS cnt, SUM(m.val_int) AS si, VAR_POP(m.val_flt) AS vp FROM {t_fact} m JOIN {t_dim} p ON m.parent_id = p.id GROUP BY COALESCE(p.tier, 'NONE'), LOWER(m.grp_str) HAVING COUNT(*) >= 1")
        add_v("join_2t_global", f"SELECT COUNT(*) AS cnt, SUM(m.weight_cnt) AS sw, AVG(p.quota) AS aq, MIN(m.weight_cnt) AS mnw, MAX(m.weight_cnt) AS mxw FROM {t_fact} m JOIN {t_dim} p ON m.parent_id = p.id WHERE m.flag = 1")
        add_v("join_3t_chain_1", f"SELECT r.code, p.tier, COUNT(*) AS cnt, SUM(m.weight_cnt) AS sw, SUM(m.val_int) AS si, MIN(m.weight_cnt) AS mnw, MAX(m.weight_cnt) AS mxw FROM {t_fact} m JOIN {t_dim} p ON m.parent_id = p.id JOIN {t_root} r ON p.root_id = r.id GROUP BY r.code, p.tier")
        add_v("join_3t_chain_2", f"SELECT r.code, m.grp_str, COUNT(*) AS cnt, SUM(c.pts * m.weight_cnt) AS w_pts FROM {t_comp1} c JOIN {t_fact} m ON c.ref_id = m.id JOIN {t_dim} p ON m.parent_id = p.id JOIN {t_root} r ON p.root_id = r.id GROUP BY r.code, m.grp_str")
        add_v("join_cross_1", f"SELECT r.code, p.tier, COUNT(*) AS cnt, SUM(p.quota) AS sq FROM {t_root} r CROSS JOIN {t_dim} p WHERE r.active = 1 GROUP BY r.code, p.tier")
        add_v("join_comp_pk1", f"SELECT c.tag_key, m.grp_str, COUNT(*) AS cnt, SUM(c.pts * m.weight_cnt) AS total_pts, MIN(c.pts) AS mnp, MAX(c.pts) AS mxp FROM {t_comp1} c JOIN {t_fact} m ON c.ref_id = m.id GROUP BY c.tag_key, m.grp_str")
        add_v("join_comp_pk2", f"SELECT a.alloc_code, m.grp_str, COUNT(*) AS cnt, SUM(a.amount) AS tot_alloc, AVG(a.amount) AS avg_alloc FROM {t_comp2} a JOIN {t_fact} m ON a.fact_id = m.id WHERE a.active_flag = 1 GROUP BY a.alloc_code, m.grp_str")
        add_v("left_join_proj", f"SELECT p.id AS pid, p.pname, m.id AS mid, m.grp_str, m.weight_cnt FROM {t_dim} p LEFT JOIN {t_fact} m ON p.id = m.parent_id")
        add_v("left_join_agg_1", f"SELECT p.pname, p.tier, COUNT(*) AS row_cnt, COUNT(m.id) AS match_cnt, SUM(m.weight_cnt) AS sum_w, MIN(m.weight_cnt) AS min_w, MAX(m.weight_cnt) AS max_w FROM {t_dim} p LEFT JOIN {t_fact} m ON p.id = m.parent_id GROUP BY p.pname, p.tier")
        add_v("left_join_agg_2", f"SELECT r.code, COUNT(*) AS row_cnt, COUNT(p.id) AS org_cnt, SUM(p.quota) AS sum_q FROM {t_root} r LEFT JOIN {t_dim} p ON r.id = p.root_id GROUP BY r.code")
        add_v("right_join_proj", f"SELECT m.id AS mid, m.grp_str, p.id AS pid, p.pname, p.tier FROM {t_fact} m RIGHT JOIN {t_dim} p ON m.parent_id = p.id")
        add_v("full_outer_join_proj", f"SELECT p.id AS pid, p.pname, r.id AS rid, r.code FROM {t_dim} p FULL OUTER JOIN {t_root} r ON p.root_id = r.id")
        add_v("self_join_tree", f"SELECT c.id AS cid, c.pname AS child_name, p.pname AS parent_name, c.quota AS child_quota, p.quota AS parent_quota FROM {t_dim} c LEFT JOIN {t_dim} p ON c.parent_id = p.id")

        # Family 6: Subqueries (EXISTS, NOT EXISTS, IN, NOT IN — 6 views)
        add_v("subq_exists_1", f"SELECT id, grp_str, weight_cnt, priority FROM {t_fact} WHERE EXISTS (SELECT 1 FROM {t_dim} p WHERE p.id = {t_fact}.parent_id AND p.quota >= 30)")
        add_v("subq_exists_2", f"SELECT id, grp_str, weight_cnt FROM {t_fact} WHERE EXISTS (SELECT 1 FROM {t_comp1} c WHERE c.ref_id = {t_fact}.id AND c.pts >= 10)")
        add_v("subq_not_exists_1", f"SELECT id, pname, tier, quota FROM {t_dim} WHERE NOT EXISTS (SELECT 1 FROM {t_fact} m WHERE m.parent_id = {t_dim}.id AND m.flag = 1)")
        add_v("subq_not_exists_2", f"SELECT id, code, country FROM {t_root} WHERE NOT EXISTS (SELECT 1 FROM {t_dim} p WHERE p.root_id = {t_root}.id AND p.quota >= 50)")
        add_v("subq_in", f"SELECT id, grp_str, weight_cnt FROM {t_fact} WHERE parent_id IN (SELECT id FROM {t_dim} WHERE quota >= 40)")
        add_v("subq_not_in", f"SELECT id, grp_str, weight_cnt FROM {t_fact} WHERE parent_id NOT IN (SELECT id FROM {t_dim} WHERE quota < 25 AND id IS NOT NULL)")

        # Family 7: Set Operations, CTEs, Window Functions & Top-N (11 views)
        add_v("set_union_all_2b", f"SELECT grp_str AS label, weight_cnt AS metric FROM {t_fact} WHERE flag = 1 UNION ALL SELECT pname AS label, quota AS metric FROM {t_dim}")
        add_v("set_union_all_3b", f"SELECT grp_str AS label, weight_cnt AS metric FROM {t_fact} WHERE flag = 1 UNION ALL SELECT pname AS label, quota AS metric FROM {t_dim} UNION ALL SELECT tag_key AS label, pts AS metric FROM {t_comp1}")
        add_v("set_union_dedup", f"SELECT grp_str AS code_lbl FROM {t_fact} UNION SELECT tier AS code_lbl FROM {t_dim} WHERE tier IS NOT NULL")
        add_v("set_intersect", f"SELECT parent_id AS ref_k FROM {t_fact} WHERE parent_id IS NOT NULL INTERSECT SELECT id AS ref_k FROM {t_dim} WHERE quota >= 20")
        add_v("set_except", f"SELECT id AS ref_key FROM {t_dim} EXCEPT SELECT parent_id AS ref_key FROM {t_fact} WHERE parent_id IS NOT NULL")
        add_v("cte_union_agg_1", f"WITH u AS (SELECT grp_str AS k, weight_cnt AS v FROM {t_fact} WHERE flag = 1 UNION ALL SELECT COALESCE(tier, 'NONE') AS k, quota AS v FROM {t_dim}) SELECT k, COUNT(*) AS cnt, SUM(v) AS sv, AVG(v) AS av, MIN(v) AS mnv, MAX(v) AS mxv FROM u GROUP BY k")
        add_v("cte_union_agg_2", f"WITH u AS (SELECT tag_key AS k, pts AS v FROM {t_comp1} UNION ALL SELECT alloc_code AS k, slot_no * 5 AS v FROM {t_comp2}) SELECT k, COUNT(*) AS cnt, SUM(v) AS sv, MIN(v) AS mnv, MAX(v) AS mxv FROM u GROUP BY k", mysql_refused_items=("SUM(v)", "MIN(v)", "MAX(v)", "v"))
        add_v("window_rank_1", f"SELECT id, grp_str, weight_cnt, ROW_NUMBER() OVER (PARTITION BY grp_str ORDER BY weight_cnt DESC, id ASC) AS rn, SUM(weight_cnt) OVER (PARTITION BY grp_str ORDER BY id ASC) AS run_w, CASE WHEN ROW_NUMBER() OVER (PARTITION BY grp_str ORDER BY id ASC) = 1 THEN 0 ELSE LAG(weight_cnt, 1) OVER (PARTITION BY grp_str ORDER BY id ASC) END AS prev_w FROM {t_fact}")
        add_v("window_rank_2", f"SELECT id, pname, tier, quota, DENSE_RANK() OVER (PARTITION BY tier ORDER BY quota DESC, id ASC) AS drk, CASE WHEN ROW_NUMBER() OVER (PARTITION BY tier ORDER BY id DESC) = 1 THEN -1 ELSE LEAD(quota, 1) OVER (PARTITION BY tier ORDER BY id ASC) END AS next_q FROM {t_dim}")
        add_v("topn_limit_1", f"SELECT id, grp_str, weight_cnt, val_int FROM {t_fact} WHERE flag = 1 ORDER BY weight_cnt DESC, id ASC LIMIT 5 OFFSET 1")
        add_v("topn_limit_2", f"SELECT id, pname, quota, score FROM {t_dim} ORDER BY quota DESC, id ASC LIMIT 4 OFFSET 0")

        views = views[:views_count]

        # Extensive Random DML + Transaction Sequence
        mutations: List[Tuple[str, str]] = []
        op_types = [
            "ins_fact_single",
            "ins_fact_multi",
            "upd_fact_val",
            "upd_fact_grp",
            "upd_fact_parent",
            "upd_fact_case_swap",
            "del_fact_row",
            "upsert_fact",
            "upsert_c1",
            "upsert_c2",
            "upd_dim_quota",
            "upd_root_active",
            "ins_select_fact",
            "del_comp_row",
        ]

        pre_tx_steps = max(10, mutations_count - 20)
        for s_idx in range(1, pre_tx_steps + 1):
            op = rng.choice(op_types)
            if op == "ins_fact_single":
                fid = next_fact_id
                next_fact_id += 1
                p_ref = "NULL" if rng.random() < 0.25 else str(rng.randint(1, num_dims))
                g_str = rng.choice(cats_a)
                s_cat = "NULL" if rng.random() < 0.3 else f"'{rng.choice(cats_b)}'"
                v_int = "NULL" if rng.random() < 0.25 else str(rng.randint(1, 70))
                v_flt = "NULL" if rng.random() < 0.2 else f"{rng.randint(1, 50) * 1.5:.1f}"
                w_cnt = rng.randint(1, 25)
                prio = rng.randint(1, 5)
                flg = rng.choice([0, 1])
                mutations.append(
                    (f"m{s_idx}_ins1", f"INSERT INTO {t_fact} VALUES ({fid}, {p_ref}, '{g_str}', {s_cat}, {v_int}, {v_flt}, {w_cnt}, {prio}, {flg});")
                )
            elif op == "ins_fact_multi":
                f1, f2 = next_fact_id, next_fact_id + 1
                next_fact_id += 2
                g1, g2 = rng.choice(cats_a), rng.choice(cats_a)
                sc1 = "NULL" if rng.random() < 0.3 else f"'{rng.choice(cats_b)}'"
                sc2 = "NULL" if rng.random() < 0.3 else f"'{rng.choice(cats_b)}'"
                w1, w2 = rng.randint(1, 20), rng.randint(1, 20)
                p1, p2 = rng.randint(1, 5), rng.randint(1, 5)
                mutations.append(
                    (
                        f"m{s_idx}_ins2",
                        f"INSERT INTO {t_fact} VALUES "
                        f"({f1}, {rng.randint(1, num_dims)}, '{g1}', {sc1}, {rng.randint(1, 40)}, 12.5, {w1}, {p1}, 1), "
                        f"({f2}, NULL, '{g2}', {sc2}, NULL, 27.5, {w2}, {p2}, 0);",
                    )
                )
            elif op == "upd_fact_val":
                lo_id = rng.randint(1, max(1, next_fact_id - 5))
                hi_id = lo_id + rng.randint(1, 4)
                delta_w = rng.randint(1, 6)
                mutations.append(
                    (
                        f"m{s_idx}_upd_val",
                        f"UPDATE {t_fact} SET val_int = CASE WHEN val_int IS NULL THEN {rng.randint(5, 35)} ELSE NULL END, "
                        f"val_flt = COALESCE(val_flt, 10.0) + 2.5, weight_cnt = weight_cnt + {delta_w}, flag = 1 - flag "
                        f"WHERE id BETWEEN {lo_id} AND {hi_id};",
                    )
                )
            elif op == "upd_fact_grp":
                target_id = rng.randint(1, next_fact_id - 1)
                new_g = rng.choice(cats_a)
                new_sc = "NULL" if rng.random() < 0.35 else f"'{rng.choice(cats_b)}'"
                new_p = "NULL" if rng.random() < 0.25 else str(rng.randint(1, num_dims))
                new_prio = rng.randint(1, 5)
                mutations.append(
                    (
                        f"m{s_idx}_upd_grp",
                        f"UPDATE {t_fact} SET grp_str = '{new_g}', sub_cat = {new_sc}, parent_id = {new_p}, priority = {new_prio} WHERE id = {target_id};",
                    )
                )
            elif op == "upd_fact_parent":
                target_id = rng.randint(1, next_fact_id - 1)
                new_p = "NULL" if rng.random() < 0.25 else str(rng.randint(1, num_dims))
                mutations.append(
                    (f"m{s_idx}_upd_par", f"UPDATE {t_fact} SET parent_id = {new_p} WHERE id = {target_id};")
                )
            elif op == "upd_fact_case_swap":
                c0, c1 = cats_a[0], cats_a[1]
                mutations.append(
                    (
                        f"m{s_idx}_swap",
                        f"UPDATE {t_fact} SET grp_str = CASE WHEN grp_str = '{c0}' THEN '{c1}' WHEN grp_str = '{c1}' THEN '{c0}' ELSE grp_str END, "
                        f"priority = CASE WHEN priority >= 5 THEN 1 ELSE priority + 1 END WHERE flag = 1;",
                    )
                )
            elif op == "del_fact_row":
                del_id = rng.randint(1, next_fact_id - 1)
                mutations.append((f"m{s_idx}_del_f", f"DELETE FROM {t_fact} WHERE id = {del_id};"))
            elif op == "upsert_fact":
                uf_id = rng.randint(1, next_fact_id)
                if uf_id == next_fact_id:
                    next_fact_id += 1
                g_s = rng.choice(cats_a)
                w_c = rng.randint(2, 18)
                pr = rng.randint(1, 5)
                if dialect == Dialect.MYSQL:
                    mutations.append(
                        (
                            f"m{s_idx}_ups_f",
                            f"INSERT INTO {t_fact} VALUES ({uf_id}, 1, '{g_s}', '{cats_b[0]}', 15, 22.0, {w_c}, {pr}, 1) "
                            f"ON DUPLICATE KEY UPDATE grp_str = VALUES(grp_str), weight_cnt = VALUES(weight_cnt), priority = VALUES(priority), flag = VALUES(flag);",
                        )
                    )
                else:
                    mutations.append(
                        (
                            f"m{s_idx}_ups_f",
                            f"INSERT INTO {t_fact} VALUES ({uf_id}, 1, '{g_s}', '{cats_b[0]}', 15, 22.0, {w_c}, {pr}, 1) "
                            f"ON CONFLICT (id) DO UPDATE SET grp_str = excluded.grp_str, weight_cnt = excluded.weight_cnt, priority = excluded.priority, flag = excluded.flag;",
                        )
                    )
            elif op == "upsert_c1":
                rf = rng.randint(1, 10)
                tk = rng.choice(tag_keys)
                pts = rng.randint(5, 35)
                bon = "NULL" if rng.random() < 0.3 else str(rng.randint(2, 12))
                if dialect == Dialect.MYSQL:
                    mutations.append(
                        (f"m{s_idx}_ups_c1", f"INSERT INTO {t_comp1} VALUES ({rf}, '{tk}', {pts}, {bon}) ON DUPLICATE KEY UPDATE pts = VALUES(pts), bonus = VALUES(bonus);")
                    )
                else:
                    mutations.append(
                        (f"m{s_idx}_ups_c1", f"INSERT INTO {t_comp1} VALUES ({rf}, '{tk}', {pts}, {bon}) ON CONFLICT (ref_id, tag_key) DO UPDATE SET pts = excluded.pts, bonus = excluded.bonus;")
                    )
            elif op == "upsert_c2":
                fid = rng.randint(1, 12)
                ac = rng.choice(alloc_keys)
                sl = rng.randint(1, 3)
                amt = f"{rng.randint(10, 80) * 1.5:.1f}"
                af = rng.choice([0, 1])
                if dialect == Dialect.MYSQL:
                    mutations.append(
                        (f"m{s_idx}_ups_c2", f"INSERT INTO {t_comp2} VALUES ({fid}, '{ac}', {sl}, {amt}, {af}) ON DUPLICATE KEY UPDATE amount = VALUES(amount), active_flag = VALUES(active_flag);")
                    )
                else:
                    mutations.append(
                        (f"m{s_idx}_ups_c2", f"INSERT INTO {t_comp2} VALUES ({fid}, '{ac}', {sl}, {amt}, {af}) ON CONFLICT (fact_id, alloc_code, slot_no) DO UPDATE SET amount = excluded.amount, active_flag = excluded.active_flag;")
                    )
            elif op == "upd_dim_quota":
                pid = rng.randint(1, num_dims)
                new_t = "NULL" if rng.random() < 0.25 else f"'{rng.choice(tiers)}'"
                new_r = "NULL" if rng.random() < 0.2 else str(rng.randint(1, num_roots))
                mutations.append(
                    (f"m{s_idx}_upd_dim", f"UPDATE {t_dim} SET tier = {new_t}, root_id = {new_r}, quota = quota + {rng.randint(5, 25)} WHERE id = {pid};")
                )
            elif op == "upd_root_active":
                rid = rng.randint(1, num_roots)
                mutations.append(
                    (f"m{s_idx}_upd_root", f"UPDATE {t_root} SET active = 1 - active WHERE id = {rid};")
                )
            elif op == "ins_select_fact":
                fid = next_fact_id
                next_fact_id += 1
                mutations.append(
                    (
                        f"m{s_idx}_ins_sel",
                        f"INSERT INTO {t_fact} SELECT {fid}, id, code, 'auto', 10, 20.0, 5, 2, 1 FROM {t_root} WHERE id = 1;",
                    )
                )
            elif op == "del_comp_row":
                rf = rng.randint(1, 10)
                tk = rng.choice(tag_keys)
                mutations.append((f"m{s_idx}_del_c1", f"DELETE FROM {t_comp1} WHERE ref_id = {rf} AND tag_key = '{tk}';"))

        # Multi-level nested savepoint trees + rollback + commit + drain + reseed
        begin_sql = "START TRANSACTION;" if dialect == Dialect.MYSQL else "BEGIN;"
        tx_fid1 = next_fact_id
        tx_fid2 = next_fact_id + 1
        tx_fid3 = next_fact_id + 2
        next_fact_id += 3

        mutations.extend([
            ("tx1_begin", begin_sql),
            ("tx1_ins", f"INSERT INTO {t_fact} VALUES ({tx_fid1}, 1, '{cats_a[0]}', '{cats_b[0]}', 42, 18.5, 9, 3, 1);"),
            ("tx1_sp1", "SAVEPOINT sp_fuzz_1;"),
            ("tx1_upd_in_sp1", f"UPDATE {t_fact} SET grp_str = '{cats_a[-1]}', weight_cnt = weight_cnt + 11 WHERE flag = 1;"),
            ("tx1_sp2", "SAVEPOINT sp_fuzz_2;"),
            ("tx1_del_in_sp2", f"DELETE FROM {t_fact} WHERE grp_str = '{cats_a[0]}';"),
            ("tx1_sp3", "SAVEPOINT sp_fuzz_3;"),
            ("tx1_drain_in_sp3", f"DELETE FROM {t_fact};"),
            ("tx1_rb_sp3", "ROLLBACK TO SAVEPOINT sp_fuzz_3;"),
            ("tx1_rb_sp2", "ROLLBACK TO SAVEPOINT sp_fuzz_2;"),
            ("tx1_rb_sp1", "ROLLBACK TO SAVEPOINT sp_fuzz_1;"),
            ("tx1_upd_after_rb", f"UPDATE {t_dim} SET quota = quota + 7 WHERE id IN (1, 2);"),
            ("tx1_rel_sp1", "RELEASE SAVEPOINT sp_fuzz_1;"),
            ("tx1_rollback", "ROLLBACK;"),
            ("tx2_begin", begin_sql),
            ("tx2_ins", f"INSERT INTO {t_fact} VALUES ({tx_fid2}, 2, '{cats_a[1]}', NULL, 19, 7.5, 14, 4, 1);"),
            ("tx2_del_c1", f"DELETE FROM {t_comp1} WHERE ref_id = 1;"),
            ("tx2_commit", "COMMIT;"),
            ("drain_fact", f"DELETE FROM {t_fact};"),
            (
                "reseed_after_drain",
                f"INSERT INTO {t_fact} VALUES "
                f"({tx_fid3}, 1, '{cats_a[0]}', '{cats_b[0]}', 100, 50.0, 12, 2, 1), "
                f"({tx_fid3 + 1}, 2, '{cats_a[1]}', NULL, NULL, 15.0, 6, 4, 0);",
            ),
        ])

        if strict:
            schema_sql = re.sub(r"\n        \);", "\n        ) STRICT;", schema_sql)
            assert schema_sql.count("STRICT;") == 5, "every generated source table must be STRICT"
        return schema_sql, views, seed_sqls, mutations




class VariableSchemaDifferentialFuzzer:
    """Deterministic schema-graph generator that supplements the legacy templates."""

    def __init__(self, seed: int = 20261107) -> None:
        self.seed = seed

    @staticmethod
    def _numeric_expr(
        rng: random.Random, column: str, depth: int, coverage: Dict[str, Any]
    ) -> Tuple[Any, ...]:
        """Build a bounded numeric-expression AST from schema-known numeric columns."""
        coverage["max_expression_depth"] = max(coverage["max_expression_depth"], depth)
        if depth <= 0:
            kind = rng.choice(["coalesce", "literal"])
            coverage["expression_nodes"].add(kind)
            if kind == "coalesce":
                return ("coalesce", ("column", column), ("literal", 0))
            return ("literal", rng.randint(1, 5))

        kind = rng.choice([
            "add", "safe_subtract", "multiply", "divide", "modulo",
            "abs", "round", "case",
        ])
        coverage["expression_nodes"].add(kind)
        if kind in ("add", "safe_subtract", "multiply", "divide", "modulo"):
            left = VariableSchemaDifferentialFuzzer._numeric_expr(
                rng, column, depth - 1, coverage
            )
            right = ("literal", rng.randint(1, 5))
            return (kind, left, right)
        if kind in ("abs", "round"):
            return (
                kind,
                VariableSchemaDifferentialFuzzer._numeric_expr(
                    rng, column, depth - 1, coverage
                ),
                2 if kind == "round" else None,
            )
        return (
            "case",
            ("is_null", ("column", column)),
            ("literal", rng.randint(1, 5)),
            VariableSchemaDifferentialFuzzer._numeric_expr(
                rng, column, depth - 1, coverage
            ),
        )

    @staticmethod
    def _predicate(
        rng: random.Random,
        prefix: str,
        table_idx: int,
        row_count: int,
        depth: int,
        coverage: Dict[str, Any],
    ) -> Tuple[Any, ...]:
        """Build a recursively composed predicate AST using only table columns."""
        coverage["max_predicate_depth"] = max(coverage["max_predicate_depth"], depth)
        if depth <= 0 or rng.random() < 0.35:
            atom = rng.choice([
                "id_eq", "id_ne", "id_gt", "id_lt", "id_between", "id_in",
                "qty_null", "qty_not_null", "qty_ge", "qty_le", "qty_between",
                "amount_null", "amount_le", "amount_gt",
                "label_null", "label_eq", "label_ne", "label_like",
            ])
            coverage["predicate_nodes"].add(atom)
            id_value = rng.randint(1, max(1, row_count) + 2)
            label_value = f"{prefix}_{table_idx}_{rng.randint(1, max(1, row_count))}"
            if atom in ("id_eq", "id_ne", "id_gt", "id_lt"):
                operator = {
                    "id_eq": "=", "id_ne": "!=", "id_gt": ">", "id_lt": "<",
                }[atom]
                return ("compare", ("column", "id"), operator, ("literal", id_value))
            if atom == "id_between":
                lo = rng.randint(1, max(1, row_count))
                return ("between", ("column", "id"), lo, lo + rng.randint(0, 3))
            if atom == "id_in":
                values = tuple(sorted({id_value, rng.randint(1, max(1, row_count) + 3)}))
                return ("in", ("column", "id"), values)
            if atom == "qty_null":
                return ("is_null", ("column", "qty"))
            if atom == "qty_not_null":
                return ("is_not_null", ("column", "qty"))
            if atom in ("qty_ge", "qty_le"):
                operator = ">=" if atom == "qty_ge" else "<="
                return (
                    "compare",
                    ("coalesce", ("column", "qty"), ("literal", 0)),
                    operator,
                    ("literal", rng.randint(0, 60)),
                )
            if atom == "qty_between":
                lo = rng.randint(0, 20)
                return ("between", ("coalesce", ("column", "qty"), ("literal", 0)), lo, lo + rng.randint(0, 20))
            if atom == "amount_null":
                return ("is_null", ("column", "amount"))
            if atom in ("amount_le", "amount_gt"):
                operator = "<=" if atom == "amount_le" else ">"
                return ("compare", ("column", "amount"), operator, ("literal", rng.randint(0, 100)))
            if atom == "label_null":
                return ("is_null", ("column", "label"))
            if atom == "label_ne":
                return ("compare", ("column", "label"), "!=", ("literal", label_value))
            if atom == "label_like":
                return ("like", ("column", "label"), ("literal", f"{prefix}_{table_idx}_%"))
            return ("compare", ("column", "label"), "=", ("literal", label_value))

        operator = rng.choice(["and", "or", "not"])
        coverage["predicate_nodes"].add(operator)
        if operator == "not":
            return (
                "not",
                VariableSchemaDifferentialFuzzer._predicate(
                    rng, prefix, table_idx, row_count, depth - 1, coverage
                ),
            )
        return (
            operator,
            VariableSchemaDifferentialFuzzer._predicate(
                rng, prefix, table_idx, row_count, depth - 1, coverage
            ),
            VariableSchemaDifferentialFuzzer._predicate(
                rng, prefix, table_idx, row_count, depth - 1, coverage
            ),
        )

    @staticmethod
    def _render_numeric_expr(node: Tuple[Any, ...]) -> str:
        kind = node[0]
        if kind == "column":
            return node[1]
        if kind == "literal":
            value = node[1]
            return "'" + value.replace("'", "''") + "'" if isinstance(value, str) else str(value)
        if kind == "coalesce":
            return (
                f"COALESCE({VariableSchemaDifferentialFuzzer._render_numeric_expr(node[1])}, "
                f"{VariableSchemaDifferentialFuzzer._render_numeric_expr(node[2])})"
            )
        if kind in ("add", "safe_subtract", "multiply", "divide", "modulo"):
            operator = {
                "add": "+", "safe_subtract": "-", "multiply": "*",
                "divide": "/", "modulo": "%",
            }[kind]
            left = VariableSchemaDifferentialFuzzer._render_numeric_expr(node[1])
            right = VariableSchemaDifferentialFuzzer._render_numeric_expr(node[2])
            if kind == "safe_subtract":
                return f"(CASE WHEN ({left}) >= ({right}) THEN ({left}) - ({right}) ELSE ({left}) END)"
            return f"({left} {operator} {right})"
        if kind == "abs":
            return f"ABS({VariableSchemaDifferentialFuzzer._render_numeric_expr(node[1])})"
        if kind == "round":
            # One-argument ROUND is supported for both exact and approximate
            # numeric inputs on SQLite, PostgreSQL, MySQL and MariaDB.
            return f"ROUND({VariableSchemaDifferentialFuzzer._render_numeric_expr(node[1])})"
        if kind == "case":
            return (
                f"(CASE WHEN {VariableSchemaDifferentialFuzzer._render_predicate(node[1])} "
                f"THEN {VariableSchemaDifferentialFuzzer._render_numeric_expr(node[2])} "
                f"ELSE {VariableSchemaDifferentialFuzzer._render_numeric_expr(node[3])} END)"
            )
        raise ValueError(f"Unknown numeric-expression AST node: {kind}")

    @staticmethod
    def _render_predicate(node: Tuple[Any, ...]) -> str:
        kind = node[0]
        if kind == "is_null":
            return f"{VariableSchemaDifferentialFuzzer._render_numeric_expr(node[1])} IS NULL"
        if kind == "is_not_null":
            return f"{VariableSchemaDifferentialFuzzer._render_numeric_expr(node[1])} IS NOT NULL"
        if kind == "like":
            return (
                f"{VariableSchemaDifferentialFuzzer._render_numeric_expr(node[1])} LIKE "
                f"{VariableSchemaDifferentialFuzzer._render_numeric_expr(node[2])}"
            )
        if kind == "in":
            values = ", ".join(
                VariableSchemaDifferentialFuzzer._render_numeric_expr(("literal", value))
                for value in node[2]
            )
            return f"{VariableSchemaDifferentialFuzzer._render_numeric_expr(node[1])} IN ({values})"
        if kind == "compare":
            return (
                f"{VariableSchemaDifferentialFuzzer._render_numeric_expr(node[1])} "
                f"{node[2]} {VariableSchemaDifferentialFuzzer._render_numeric_expr(node[3])}"
            )
        if kind == "between":
            return (
                f"{VariableSchemaDifferentialFuzzer._render_numeric_expr(node[1])} "
                f"BETWEEN {node[2]} AND {node[3]}"
            )
        if kind == "not":
            return f"(NOT {VariableSchemaDifferentialFuzzer._render_predicate(node[1])})"
        if kind in ("and", "or"):
            operator = "AND" if kind == "and" else "OR"
            return (
                f"({VariableSchemaDifferentialFuzzer._render_predicate(node[1])} "
                f"{operator} {VariableSchemaDifferentialFuzzer._render_predicate(node[2])})"
            )
        raise ValueError(f"Unknown predicate AST node: {kind}")

    def generate_scenario(
        self, scenario_idx: int, *, views_count: int = 24, mutations_count: int = 32,
        dialect: Dialect = Dialect.SQLITE
    ) -> Tuple[str, List[Tuple[str, str]], List[str], List[Tuple[str, str]], Dict[str, Any]]:
        rng = random.Random((self.seed * 1000003) ^ (scenario_idx * 104729))
        prefix = f"vs{scenario_idx}"
        count = rng.randint(2, 6)
        topology = rng.choice(["chain", "star", "disconnected", "self", "bridge", "cycle", "mixed"])
        if topology == "bridge" and count < 3:
            topology = "chain"
        names = [f"{prefix}_t{i}" for i in range(count)]

        edges: List[Tuple[int, int, str]] = []
        if topology == "chain":
            edges = [(i, i - 1, f"parent_{i - 1}_id") for i in range(1, count)]
        elif topology == "star":
            edges = [(i, 0, "parent_0_id") for i in range(1, count)]
        elif topology == "disconnected":
            edges = [(i, i - 1, f"parent_{i - 1}_id") for i in range(2, count) if i % 3 == 2]
        elif topology == "self":
            edges = [(0, 0, "parent_0_id")] + [
                (i, i - 1, f"parent_{i - 1}_id") for i in range(2, count) if i % 2 == 0
            ]
        elif topology == "bridge":
            edges = [(count - 1, 0, "ref_0_id"), (count - 1, 1, "ref_1_id")]
        elif topology == "cycle":
            edges = [(i, (i + 1) % count, f"ref_{(i + 1) % count}_id") for i in range(count)]
        else:
            for child in range(1, count):
                parents = list(range(child))
                rng.shuffle(parents)
                for parent in parents[:rng.randint(1, min(2, len(parents)))]:
                    edges.append((child, parent, f"ref_{parent}_id"))
            if rng.random() < 0.6:
                child = rng.randrange(count)
                edges.append((child, child, f"self_{child}_id"))

        fks: Dict[int, List[Tuple[int, str]]] = {i: [] for i in range(count)}
        fk_actions: Dict[Tuple[int, int, str], Tuple[str, str]] = {}
        for child, parent, col in edges:
            fks[child].append((parent, col))
            fk_actions[(child, parent, col)] = (
                rng.choice(["CASCADE", "SET NULL", "RESTRICT"]),
                rng.choice(["CASCADE", "RESTRICT", "SET NULL"]),
            )

        metas: List[Dict[str, Any]] = []
        ddls: List[str] = []
        index_ddls: List[str] = []
        if dialect == Dialect.POSTGRES:
            amount_types = ["DOUBLE PRECISION", "NUMERIC(18, 4)", "NUMERIC(38, 12)", "INTEGER", "BIGINT"]
        elif dialect == Dialect.MYSQL:
            amount_types = ["DOUBLE", "DECIMAL(18, 4)", "DECIMAL(38, 12)", "INTEGER", "BIGINT"]
        else:
            amount_types = ["REAL", "NUMERIC(18, 4)", "NUMERIC(38, 12)", "INTEGER", "BIGINT"]

        for i, name in enumerate(names):
            label_nn, qty_nn, amount_nn = (rng.choice([True, False]) for _ in range(3))
            amount_type = rng.choice(amount_types)
            # Columns targeted by a single-column FK must remain unique.
            # Put composite PKs only on tables that are not FK parents.
            referenced_parents = {parent for _, parent, _ in edges}
            composite = i not in referenced_parents and count > 2 and rng.random() < 0.35
            unique_mode = rng.choice(["none", "label", "label_qty"])
            unique_label = unique_mode == "label"
            unique_label_qty = unique_mode == "label_qty"
            check_qty, check_amount = (rng.choice([True, False]) for _ in range(2))
            generated_column = rng.random() < 0.3
            qty_type = rng.choice(["INTEGER", "BIGINT"])
            cols = [
                "id INTEGER NOT NULL",
                f"label VARCHAR(40){' NOT NULL' if label_nn else ''}",
                f"qty {qty_type}{' NOT NULL DEFAULT 0' if qty_nn else ''}",
                f"amount {amount_type}{' NOT NULL DEFAULT 0' if amount_nn else ''}",
            ]
            extras = []
            for extra_name, extra_type in rng.sample(
                [("note", "VARCHAR(48)"), ("tier", "INTEGER"), ("ratio", "REAL"),
                 ("tag", "VARCHAR(24)"), ("code", "VARCHAR(12)")],
                rng.randint(0, 3),
            ):
                nullable = rng.choice([True, False])
                default = ""
                if not nullable and rng.random() < 0.5:
                    default = " DEFAULT 0" if extra_type in ("INTEGER", "REAL") else " DEFAULT 'default'"
                cols.append(f"{extra_name} {extra_type}{' NOT NULL' if not nullable else ''}{default}")
                extras.append((extra_name, extra_type, nullable))
            if generated_column:
                cols.append("derived_qty INTEGER GENERATED ALWAYS AS (COALESCE(qty, 0) + 1) STORED")

            constraints: List[str] = []
            if composite:
                cols.append("slot INTEGER NOT NULL")
                constraints.append("PRIMARY KEY (id, slot)")
            else:
                constraints.append("PRIMARY KEY (id)")
            for parent, fk_col in fks[i]:
                on_delete, on_update = fk_actions[(i, parent, fk_col)]
                cols.append(f"{fk_col} INTEGER")
                constraints.append(
                    f"FOREIGN KEY ({fk_col}) REFERENCES {names[parent]} (id) "
                    f"ON DELETE {on_delete} ON UPDATE {on_update}"
                )
            if unique_label:
                constraints.append("UNIQUE (label)")
            elif unique_label_qty:
                constraints.append("UNIQUE (label, qty)")
            if check_qty:
                constraints.append("CHECK (qty IS NULL OR qty >= 0)")
            if check_amount:
                constraints.append("CHECK (amount IS NULL OR amount >= 0)")
            ddls.append(
                "CREATE TABLE " + name + " (" + chr(10) + "    "
                + ("," + chr(10) + "    ").join(cols + constraints)
                + chr(10) + ");"
            )
            index_cols = rng.choice([["qty"], ["label"], ["qty", "label"], [col for _, col in fks[i]][:1]])
            if index_cols and index_cols[0]:
                index_ddls.append(f"CREATE INDEX ix_{prefix}_{i} ON {name} ({', '.join(index_cols)});")
            if fks[i] and rng.random() < 0.6:
                index_ddls.append(f"CREATE INDEX ix_{prefix}_{i}_fk ON {name} ({fks[i][0][1]});")
            metas.append({
                "name": name, "label_nn": label_nn, "qty_nn": qty_nn,
                "amount_nn": amount_nn, "amount_type": amount_type,
                "amount_integer": amount_type in ("INTEGER", "BIGINT"),
                "qty_type": qty_type, "composite": composite, "extras": extras,
                "fk_cols": [col for _, col in fks[i]],
                "unique_label": unique_label, "unique_label_qty": unique_label_qty,
                "check_qty": check_qty, "check_amount": check_amount,
                "generated_column": generated_column,
            })
        ddls.extend(index_ddls)

        def _generated_string_value(
            column_name: str, column_type: str, table_idx: int, suffix: str
        ) -> str:
            """Generate a deterministic string that respects VARCHAR(n)."""
            width_match = re.search(r"\bVARCHAR\s*\(\s*(\d+)\s*\)", column_type, re.IGNORECASE)
            width = int(width_match.group(1)) if width_match else None
            candidate = f"{prefix}_{column_name}_{suffix}"
            if width is None or len(candidate) <= width:
                return candidate
            # Keep operation/table distinction while adapting to narrow columns.
            compact = f"{column_name[:1]}{table_idx}_{suffix}"
            if len(compact) <= width:
                return compact
            compact = f"{table_idx}_{suffix}"
            if len(compact) <= width:
                return compact
            raise ValueError(
                f"Cannot encode generated value for {column_name} {column_type}: "
                f"table={table_idx}, suffix={suffix!r}"
            )

        seed_sql: List[str] = []
        row_counts = [
            rng.choices([0, 1, 3, 8, 24], weights=[1, 2, 5, 3, 1], k=1)[0]
            for _ in range(count)
        ]
        while sum(row_counts) <= count:
            index = rng.randrange(count)
            row_counts[index] = max(3, row_counts[index])

        duplicate_label_rows = 0
        null_label_rows = 0
        seen_labels: Dict[int, set] = {i: set() for i in range(count)}
        for i, meta in enumerate(metas):
            nrows = row_counts[i]
            fields = ["id"] + (["slot"] if meta["composite"] else [])
            fields += ["label", "qty", "amount"] + [x[0] for x in meta["extras"]] + meta["fk_cols"]
            for rid in range(1, nrows + 1):
                vals = [str(rid)] + ([str(rid)] if meta["composite"] else [])
                if not meta["label_nn"] and rng.random() < 0.22:
                    label_value = "NULL"
                    null_label_rows += 1
                elif meta["unique_label"] or meta["unique_label_qty"]:
                    label_value = f"'{prefix}_{i}_unique_{rid}'"
                else:
                    bucket = rng.choices(["hot", "warm", "cold", "rare"], weights=[65, 20, 10, 5], k=1)[0]
                    label_value = f"'{prefix}_{i}_{bucket}'"
                    if bucket in seen_labels[i]:
                        duplicate_label_rows += 1
                    seen_labels[i].add(bucket)
                vals.append(label_value)
                vals.append("NULL" if not meta["qty_nn"] and rng.random() < 0.25 else str(rng.randint(0, 100)))
                if not meta["amount_nn"] and rng.random() < 0.2:
                    vals.append("NULL")
                elif meta["amount_integer"]:
                    vals.append(str(rng.randint(0, 100)))
                else:
                    vals.append(f"{rng.randint(0, 100) + 0.125:.3f}")
                for extra_name, extra_type, nullable in meta["extras"]:
                    null_value = nullable and rng.random() < 0.2
                    if null_value:
                        vals.append("NULL")
                    elif extra_type in ("INTEGER", "REAL"):
                        vals.append(str(rng.randint(0, 20)))
                    else:
                        string_value = _generated_string_value(
                            extra_name, extra_type, i, str(rid)
                        )
                        vals.append("'" + string_value.replace("'", "''") + "'")
                for parent, _ in fks[i]:
                    if parent == i:
                        fk_value = str(rng.randint(1, rid - 1)) if rid > 1 and rng.random() < 0.35 else "NULL"
                    elif parent < i and row_counts[parent] > 0 and rng.random() < 0.8:
                        fk_value = str(rng.randint(1, row_counts[parent]))
                    else:
                        fk_value = "NULL"
                    vals.append(fk_value)
                seed_sql.append(
                    f"INSERT INTO {meta['name']} ({', '.join(fields)}) VALUES ({', '.join(vals)});"
                )

        views: List[Tuple[str, str]] = []
        for i, meta in enumerate(metas):
            for suffix, select in [
                ("projection", f"SELECT * FROM {meta['name']}"),
                ("group", f"SELECT label, COUNT(*) AS row_count, SUM(qty) AS total_qty, "
                          f"AVG(amount) AS average_amount FROM {meta['name']} GROUP BY label"),
            ]:
                if len(views) < views_count:
                    view_name = f"{prefix}_v{i}_{suffix}"
                    views.append((view_name, f"CREATE VIEW {view_name} AS {select};"))
        for edge_idx, (child, parent, fk_col) in enumerate(edges):
            if len(views) >= views_count:
                break
            view_name = f"{prefix}_v_join_{edge_idx}"
            select = (
                f"SELECT p.id AS parent_id, c.id AS child_id, c.label, c.qty "
                f"FROM {names[parent]} p LEFT JOIN {names[child]} c ON p.id = c.{fk_col}"
            )
            views.append((view_name, f"CREATE VIEW {view_name} AS {select};"))

        dml_coverage: Dict[str, Any] = {
            "expression_nodes": set(),
            "predicate_nodes": set(),
            "max_expression_depth": 0,
            "max_predicate_depth": 0,
        }
        mutations: List[Tuple[str, str]] = []

        def fields_for(meta: Dict[str, Any]) -> List[str]:
            return ["id"] + (["slot"] if meta["composite"] else []) + [
                "label", "qty", "amount",
                *[extra[0] for extra in meta["extras"]],
                *meta["fk_cols"],
            ]

        def values_for(table_idx: int, meta: Dict[str, Any], row_id: int, suffix: str) -> List[str]:
            values = [str(row_id)] + ([str(row_id)] if meta["composite"] else [])
            values += [
                f"'{prefix}_{table_idx}_{suffix}'",
                str(rng.randint(1, 100)),
                str(rng.randint(1, 100)) if meta["amount_integer"]
                else f"{rng.randint(1, 100) + 0.375:.3f}",
            ]
            for extra_name, extra_type, nullable in meta["extras"]:
                if nullable and rng.random() < 0.15:
                    values.append("NULL")
                elif extra_type in ("INTEGER", "REAL"):
                    values.append(str(rng.randint(1, 20)))
                else:
                    string_value = _generated_string_value(
                        extra_name, extra_type, table_idx, suffix
                    )
                    values.append("'" + string_value.replace("'", "''") + "'")
            # Nullable FK columns use NULL so an earlier generated parent DELETE
            # cannot make a later child INSERT/UPSERT violate the FK constraint.
            values += ["NULL" for _ in fks[table_idx]]
            return values

        statement_kinds = set()
        # Execute generated deletes child-first. MySQL/MariaDB do not invoke
        # child-table triggers for FK-driven ON DELETE CASCADE actions; a
        # parent-first delete would therefore test that documented limitation
        # rather than the DML-trigger maintenance path under test. All tables
        # still receive generated INSERT/UPDATE/UPSERT/DELETE statements.
        for i in reversed(range(len(metas))):
            meta = metas[i]
            required_mutations = 6 + int(i == 1 and len(metas) > 1)
            if len(mutations) + required_mutations > mutations_count:
                break
            fields = fields_for(meta)
            new_id = row_counts[i] + 1
            insert_rows = [
                values_for(i, meta, new_id, "insert_a"),
                values_for(i, meta, new_id + 1, "insert_b"),
            ]
            insert_sql = (
                f"INSERT INTO {meta['name']} ({', '.join(fields)}) VALUES "
                + ", ".join("(" + ", ".join(values) + ")" for values in insert_rows)
                + ";"
            )
            mutations.append((f"{prefix}_t{i}_insert_many", insert_sql))
            statement_kinds.add("INSERT_VALUES")

            # Change a grouping/key-like attribute on a row created above.
            # The replacement is deliberately distinct and bounded by the
            # fixed VARCHAR(40) label width, and remains valid under UNIQUE.
            key_move_label = f"{prefix}_{i}_keymove"
            mutations.append((
                f"{prefix}_t{i}_key_move",
                f"UPDATE {meta['name']} SET label = '{key_move_label}' WHERE id = {new_id};",
            ))
            statement_kinds.add("UPDATE_KEY")

            # A genuine no-op UPDATE must preserve the materialized result.
            mutations.append((
                f"{prefix}_t{i}_noop",
                f"UPDATE {meta['name']} SET qty = qty WHERE id = {new_id + 1};",
            ))
            statement_kinds.add("UPDATE_NOOP")

            if i == 1 and len(mutations) < mutations_count:
                # Read the first row added above before UPDATE/DELETE can remove it.
                source_id = new_id
                target_id = new_id + 2
                select_values = [str(target_id)]
                if meta["composite"]:
                    select_values.append(str(target_id))
                select_values.append(f"'{prefix}_{i}_insert_select'")
                select_values.extend(["qty", "amount"])
                select_values.extend(extra[0] for extra in meta["extras"])
                select_values.extend(meta["fk_cols"])
                insert_select_sql = (
                    f"INSERT INTO {meta['name']} ({', '.join(fields)}) "
                    f"SELECT {', '.join(select_values)} FROM {meta['name']} "
                    f"WHERE id = {source_id} LIMIT 1;"
                )
                mutations.append((f"{prefix}_t{i}_insert_select", insert_select_sql))
                statement_kinds.add("INSERT_SELECT")

            numeric_columns = ["qty", "amount"] + [
                name for name, data_type, _ in meta["extras"]
                if data_type in ("INTEGER", "REAL")
            ]
            assignment_columns = rng.sample(
                numeric_columns, k=rng.randint(2, min(4, len(numeric_columns)))
            )
            assignments = [
                f"{column} = {self._render_numeric_expr(self._numeric_expr(rng, column, rng.randint(1, 3), dml_coverage))}"
                for column in assignment_columns
            ]
            update_predicate_ast = self._predicate(
                rng, prefix, i, row_counts[i], rng.randint(1, 3), dml_coverage
            )
            update_predicate = self._render_predicate(update_predicate_ast)
            mutations.append((
                f"{prefix}_t{i}_update",
                f"UPDATE {meta['name']} SET {', '.join(assignments)} WHERE {update_predicate};",
            ))
            statement_kinds.add("UPDATE")

            upsert_id = 1
            upsert_values = values_for(i, meta, upsert_id, "upsert")
            key_columns = ["id", "slot"] if meta["composite"] else ["id"]
            if dialect == Dialect.MYSQL:
                upsert_sql = (
                    f"INSERT INTO {meta['name']} ({', '.join(fields)}) "
                    f"VALUES ({', '.join(upsert_values)}) "
                    "ON DUPLICATE KEY UPDATE qty = VALUES(qty), amount = VALUES(amount);"
                )
            else:
                upsert_sql = (
                    f"INSERT INTO {meta['name']} ({', '.join(fields)}) "
                    f"VALUES ({', '.join(upsert_values)}) "
                    f"ON CONFLICT ({', '.join(key_columns)}) DO UPDATE SET "
                    "qty = excluded.qty, amount = excluded.amount;"
                )
            mutations.append((f"{prefix}_t{i}_upsert", upsert_sql))
            statement_kinds.add("UPSERT")

            delete_predicate_ast = self._predicate(
                rng, prefix, i, row_counts[i], rng.randint(1, 3), dml_coverage
            )
            delete_predicate = self._render_predicate(delete_predicate_ast)
            # FK cascades do not invoke child-table triggers on MySQL/MariaDB.
            # Suppress parent/self deletes in this row-trigger differential
            # scenario rather than silently treating cascade semantics as tested.
            has_referencing_children = any(
                parent_idx == i
                for child_refs in fks.values()
                for parent_idx, _ in child_refs
            )
            delete_guard = " AND 1 = 0" if has_referencing_children else ""
            mutations.append((
                f"{prefix}_t{i}_delete",
                f"DELETE FROM {meta['name']} WHERE ({delete_predicate}){delete_guard};",
            ))
            statement_kinds.add("DELETE")

        shape = {
            "topology": topology,
            "table_count": count,
            "column_counts": tuple(
                4 + len(m["extras"]) + len(m["fk_cols"]) + int(m["composite"]) + int(m["generated_column"])
                for m in metas
            ),
            "amount_types": tuple(sorted({m["amount_type"] for m in metas})),
            "qty_types": tuple(sorted({m["qty_type"] for m in metas})),
            "row_counts": tuple(row_counts),
            "empty_tables": sum(value == 0 for value in row_counts),
            "sparse_tables": sum(0 < value <= 3 for value in row_counts),
            "dense_tables": sum(value >= 8 for value in row_counts),
            "duplicate_label_rows": duplicate_label_rows,
            "null_label_rows": null_label_rows,
            "generated_columns": sum(int(m["generated_column"]) for m in metas),
            "index_count": len(index_ddls),
            "unique_label_qty_constraints": sum(int(m["unique_label_qty"]) for m in metas),
            "fk_delete_actions": tuple(sorted({actions[0] for actions in fk_actions.values()})),
            "fk_update_actions": tuple(sorted({actions[1] for actions in fk_actions.values()})),
            "relationship_cycle": topology == "cycle",
            "nullable_columns": sum(
                int(not m["label_nn"]) + int(not m["qty_nn"]) + int(not m["amount_nn"])
                for m in metas
            ),
            "foreign_key_count": len(edges),
            "composite_primary_key_tables": sum(int(m["composite"]) for m in metas),
            "unique_label_constraints": sum(int(m["unique_label"]) for m in metas),
            "check_constraints": sum(
                int(m["check_qty"]) + int(m["check_amount"]) for m in metas
            ),
            "dml_statement_kinds": tuple(sorted(statement_kinds)),
            "expression_nodes": tuple(sorted(dml_coverage["expression_nodes"])),
            "predicate_nodes": tuple(sorted(dml_coverage["predicate_nodes"])),
            "max_expression_depth": dml_coverage["max_expression_depth"],
            "max_predicate_depth": dml_coverage["max_predicate_depth"],
        }
        return "\n".join(ddls), views, seed_sql, mutations, shape

    def generate_campaign(
        self, scenario_count: int, *, candidates_per_scenario: int = 6
    ) -> Tuple[List[Tuple[str, List[Tuple[str, str]], List[str], List[Tuple[str, str]], Dict[str, Any]]], Dict[str, Any]]:
        """Generate a deterministic, structure-coverage-guided schema campaign."""
        if scenario_count < 1:
            raise ValueError("scenario_count must be positive")
        if candidates_per_scenario < 1:
            raise ValueError("candidates_per_scenario must be positive")
        tracker = SchemaCoverageTracker()
        selected = []
        for scenario_idx in range(1, scenario_count + 1):
            candidates = []
            for candidate_idx in range(candidates_per_scenario):
                candidate_seed = (
                    self.seed * 1000003
                    ^ scenario_idx * 104729
                    ^ candidate_idx * 15485863
                ) & 0xFFFFFFFF
                candidate = VariableSchemaDifferentialFuzzer(candidate_seed).generate_scenario(
                    scenario_idx
                )
                features = SchemaCoverageTracker.features(candidate[4])
                candidates.append((tracker.score(features), -candidate_idx, candidate, features))
            _, _, best, features = max(candidates, key=lambda entry: (entry[0], entry[1]))
            tracker.observe(best[4])
            selected.append(best)
        return selected, tracker.summary()


class SchemaCoverageTracker:
    """Tracks structural features and rewards under-exercised schema shapes."""

    @staticmethod
    def features(shape: Dict[str, Any]) -> Tuple[str, ...]:
        features = {
            f"topology:{shape['topology']}",
            f"tables:{shape['table_count']}",
            f"pk:composite:{shape['composite_primary_key_tables'] > 0}",
            f"generated:{shape['generated_columns'] > 0}",
            f"indexes:{shape['index_count'] > 0}",
            f"empty_tables:{shape['empty_tables'] > 0}",
            f"dense_tables:{shape['dense_tables'] > 0}",
            f"duplicate_labels:{shape['duplicate_label_rows'] > 0}",
            f"nullable_labels:{shape['null_label_rows'] > 0}",
            f"unique_label_qty:{shape['unique_label_qty_constraints'] > 0}",
            f"relationship_cycle:{shape['relationship_cycle']}",
        }
        features.update(f"amount_type:{value}" for value in shape["amount_types"])
        features.update(f"fk_delete:{value}" for value in shape["fk_delete_actions"])
        features.update(f"fk_update:{value}" for value in shape["fk_update_actions"])
        # Feed DML grammar coverage into the same deterministic candidate
        # selection loop. A candidate with an unseen assignment/predicate
        # production or DML statement kind now competes favorably even when
        # its schema topology is otherwise familiar.
        features.update(f"dml_kind:{value}" for value in shape["dml_statement_kinds"])
        features.update(f"dml_expression:{value}" for value in shape["expression_nodes"])
        features.update(f"dml_predicate:{value}" for value in shape["predicate_nodes"])
        features.add(f"dml_expression_depth:{shape['max_expression_depth']}")
        features.add(f"dml_predicate_depth:{shape['max_predicate_depth']}")
        return tuple(sorted(features))

    def __init__(self) -> None:
        self.feature_counts: Dict[str, int] = {}
        self.signatures: set = set()

    def score(self, features: Sequence[str]) -> float:
        return sum(1.0 / (1 + self.feature_counts.get(feature, 0)) for feature in features)

    def observe(self, shape: Dict[str, Any]) -> None:
        features = self.features(shape)
        for feature in features:
            self.feature_counts[feature] = self.feature_counts.get(feature, 0) + 1
        signature = (
            shape["topology"], shape["table_count"], shape["column_counts"],
            shape["amount_types"], shape["qty_types"], shape["row_counts"],
            shape["foreign_key_count"], shape["fk_delete_actions"],
            shape["fk_update_actions"], shape["generated_columns"], shape["index_count"],
            shape["unique_label_constraints"], shape["unique_label_qty_constraints"],
            shape["dml_statement_kinds"], shape["expression_nodes"],
            shape["predicate_nodes"], shape["max_expression_depth"],
            shape["max_predicate_depth"],
        )
        self.signatures.add(signature)

    def summary(self) -> Dict[str, Any]:
        # Report selected-campaign grammar coverage separately from the
        # aggregate feature count: consumers should not have to infer DML
        # productions by parsing diagnostic strings.
        features = self.feature_counts
        return {
            "distinct_structures": len(self.signatures),
            "feature_count": len(features),
            "feature_occurrences": dict(sorted(features.items())),
            "dml_statement_kinds": sorted(
                key.removeprefix("dml_kind:")
                for key in features if key.startswith("dml_kind:")
            ),
            "dml_expression_productions": sorted(
                key.removeprefix("dml_expression:")
                for key in features if key.startswith("dml_expression:")
            ),
            "dml_predicate_productions": sorted(
                key.removeprefix("dml_predicate:")
                for key in features if key.startswith("dml_predicate:")
            ),
            "dml_expression_depths": sorted(
                int(key.removeprefix("dml_expression_depth:"))
                for key in features if key.startswith("dml_expression_depth:")
            ),
            "dml_predicate_depths": sorted(
                int(key.removeprefix("dml_predicate_depth:"))
                for key in features if key.startswith("dml_predicate_depth:")
            ),
        }


def fuzz_campaign_config(
    env: Optional[Mapping[str, str]] = None,
    random_seed_source: Callable[[], int] = lambda: secrets.randbits(32),
) -> Dict[str, Any]:
    """Resolve the Suite 12 campaign parameters from environment variables.

    ``MATVIEW_FUZZ_SCALE`` defaults to 2 under CI (``CI``/``GITHUB_ACTIONS``) and 1
    elsewhere. Without ``MATVIEW_FUZZ_SEEDS`` the seed list is the fixed seeds of
    that scale followed by ``MATVIEW_FUZZ_RANDOM_SEEDS`` (default ``2 * scale``)
    fresh random seeds; ``MATVIEW_FUZZ_SEEDS`` replaces the whole list. Scenario
    count, views per schema and mutations per scenario derive from the scale
    unless set explicitly. A generated scenario depends on (seed, scenario index,
    dialect, views, mutations), so replaying a seed needs the same views and
    mutations; ``replay_command`` returns a command that pins all of them.
    """
    if env is None:
        env = os.environ
    is_ci = bool(env.get("CI") or env.get("GITHUB_ACTIONS"))
    scale = max(1, int(env.get("MATVIEW_FUZZ_SCALE", "2" if is_ci else "1")))
    seeds_env = env.get("MATVIEW_FUZZ_SEEDS")
    if seeds_env:
        seeds = [int(s.strip()) for s in seeds_env.split(",") if s.strip()]
        rand_seeds: List[int] = []
    else:
        det_seeds = [20261106, 1337]
        if scale > 1:
            extra_det = [424242, 992138513, 987654321, 104729, 314159]
            det_seeds.extend(extra_det[: min(len(extra_det), scale)])
        num_rand = int(env.get("MATVIEW_FUZZ_RANDOM_SEEDS", str(2 * scale)))
        rand_seeds = [random_seed_source() for _ in range(num_rand)]
        seeds = det_seeds + rand_seeds

    num_scenarios = max(1, int(env.get("MATVIEW_FUZZ_SCENARIOS", str(2 if scale == 1 else min(4, 1 + scale)))))
    views_count = int(env.get("MATVIEW_FUZZ_VIEWS_PER_SCHEMA", str(60 if scale == 1 else min(80, 50 + scale * 10))))
    mutations_count = int(env.get("MATVIEW_FUZZ_MUTATIONS", str(45 if scale == 1 else min(80, 40 + scale * 10))))
    return {
        "scale": scale,
        "seeds": seeds,
        "random_seeds": rand_seeds,
        "scenarios_per_seed": num_scenarios,
        "views_per_schema": views_count,
        "mutations_per_scenario": mutations_count,
    }


def fuzz_replay_env(config: Mapping[str, Any], seeds: Sequence[int]) -> Dict[str, str]:
    """Environment that makes ``fuzz_campaign_config`` reproduce ``config`` for ``seeds``."""
    return {
        "MATVIEW_FUZZ_SCALE": str(config["scale"]),
        "MATVIEW_FUZZ_SCENARIOS": str(config["scenarios_per_seed"]),
        "MATVIEW_FUZZ_VIEWS_PER_SCHEMA": str(config["views_per_schema"]),
        "MATVIEW_FUZZ_MUTATIONS": str(config["mutations_per_scenario"]),
        "MATVIEW_FUZZ_SEEDS": ",".join(str(int(s)) for s in seeds),
    }


def fuzz_replay_command(config: Mapping[str, Any], seeds: Sequence[int]) -> str:
    env = fuzz_replay_env(config, seeds)
    return " ".join(f"{k}={v}" for k, v in env.items()) + " python3 test_matview_sync.py --fuzz"


def _sqlite_supports_strict(compat_engine: Optional[str] = None) -> bool:
    """STRICT tables need SQLite >= 3.37: ask the library the test connection really uses."""
    if not compat_engine:
        return sqlite3.sqlite_version_info >= (3, 37, 0)
    try:
        conn = _open_sqlite_compat_connection(compat_engine, ":memory:")
        try:
            cur = conn.cursor()
            cur.execute("SELECT sqlite_version()")
            version = tuple(int(x) for x in str(cur.fetchone()[0]).split(".")[:3])
        finally:
            conn.close()
        return version >= (3, 37, 0)
    except Exception:
        return False


def select_seed_shard(seeds: Sequence[int], shard: str) -> List[int]:
    """Seeds of shard ``"i/n"`` (``seeds[i::n]``); every seed when ``shard`` is empty.

    CI runs Suite 12 of one campaign as n parallel processes, one per shard: the
    shards partition the seed list, so together they run exactly the campaign.
    """
    if not shard:
        return list(seeds)
    m = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", shard)
    if not m or not 0 <= int(m.group(1)) < int(m.group(2)):
        raise ValueError(f"seed shard must be 'i/n' with 0 <= i < n, not {shard!r}")
    i, n = int(m.group(1)), int(m.group(2))
    return list(seeds)[i::n]


def parse_suite_selection(spec: str) -> List[str]:
    """Parse ``--suites`` (e.g. ``"1,3-5,unit"``) into suite keys in canonical order.

    Keys are ``"1"``..``"13"`` (the combinatorial and fuzz suites) and ``"unit"`` (the
    generator/manager unittest classes). An unknown or empty selection is an error, so
    a typo can never silently run nothing or everything.
    """
    known = [str(i) for i in range(1, 14)] + ["unit"]
    chosen = set()
    for part in (p.strip() for p in spec.split(",")):
        if not part:
            raise ValueError(f"empty element in --suites {spec!r}")
        m = re.fullmatch(r"(\d+)-(\d+)", part)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2))
            if not (1 <= lo <= hi <= 13):
                raise ValueError(f"bad suite range {part!r} in --suites {spec!r}")
            chosen.update(str(i) for i in range(lo, hi + 1))
        elif part in known:
            chosen.add(part)
        else:
            raise ValueError(f"unknown suite {part!r} in --suites {spec!r} (known: 1-13, unit)")
    return [k for k in known if k in chosen]


def run_suite_12_differential_random_fuzzer(runner: MVTestRunner) -> None:
    """
    Suite 12: Extensive Multi-Order-of-Magnitude Differential Random SQL Fuzzer.
    Generates valid random 5-table schemas (single PK, 2-column & 3-column composite PKs,
    self-referential hierarchy trees, and multi-hop foreign keys), up to 80 random views
    across all 7 SQL families per schema, random seed datasets, and 45-80+ random DML
    and 3-level nested SAVEPOINT/ROLLBACK/COMMIT steps per scenario.
    Runs deterministic baseline seeds and, unless MATVIEW_FUZZ_RANDOM_SEEDS=0, fresh
    cryptographic random 32-bit seeds (logged upfront with a replay command that pins
    the seed and every size parameter; see fuzz_campaign_config).
    """
    config = fuzz_campaign_config()
    scale = config["scale"]
    seed_shard = os.environ.get("MATVIEW_SUITE12_SEED_SHARD", "")
    seeds = select_seed_shard(config["seeds"], seed_shard)
    if not seeds:
        raise ValueError(f"Suite 12 seed shard {seed_shard!r} selects none of the seeds {config['seeds']}")
    num_scenarios = config["scenarios_per_seed"]
    views_count = config["views_per_schema"]
    mutations_count = config["mutations_per_scenario"]

    manifest_path = os.environ.get("MATVIEW_FUZZ_MANIFEST", "fuzz-campaign.json")
    manifest = {
        "schema_version": 1,
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "commit": os.environ.get("GITHUB_SHA"),
        "job": os.environ.get("GITHUB_JOB"),
        "target": os.environ.get("MATVIEW_FUZZ_TARGET") or os.environ.get("GITHUB_JOB"),
        "python": __import__("sys").version.split()[0],
        "default_dialect": runner.default_dialect.value,
        "scale": scale,
        "seeds": seeds,
        "seed_shard": os.environ.get("MATVIEW_SUITE12_SEED_SHARD") or None,
        # Only the random seeds this process runs (a seed shard keeps one slot
        # of its own random draw), so the report lists exactly what ran.
        "random_seeds": [s for s in config["random_seeds"] if s in seeds],
        "scenarios_per_seed": num_scenarios,
        "views_per_schema": views_count,
        "mutations_per_scenario": mutations_count,
        "runs": [],
    }

    def write_manifest() -> None:
        tmp_path = manifest_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as manifest_file:
            json.dump(manifest, manifest_file, indent=2, sort_keys=True)
            manifest_file.write("\n")
        os.replace(tmp_path, manifest_path)

    def run_fuzz_batch(suite_name: str, schema_sql: str, views: Sequence[Tuple[str, str]],
                       seed_sqls: Sequence[str], mutations: Sequence[Tuple[str, str]], **kwargs: Any) -> None:
        dialect = kwargs.get("dialect", runner.default_dialect)
        record = {
            "suite": suite_name,
            "seed": current_seed,
            "scenario": current_scenario,
            "dialect": dialect.value,
            "incremental_backfill": bool(kwargs.get("incremental_backfill", False)),
            "status": "running",
        }
        manifest["runs"].append(record)
        if runner.skips_emulated(dialect, suite_name):
            record["status"] = "skipped-emulated"
            write_manifest()
            return
        write_manifest()
        try:
            runner.run_batch(suite_name, schema_sql, views, seed_sqls, mutations, **kwargs)
        except Exception as exc:
            record["status"] = "failed"
            record["error_type"] = type(exc).__name__
            record["error"] = str(exc)
            write_manifest()
            raise
        else:
            record["status"] = "passed"
            write_manifest()

    shard_note = f" (seed shard {seed_shard} of {config['seeds']})" if seed_shard else ""
    print(
        f"  [FUZZ CONFIG] scale={scale}, seeds={seeds}{shard_note} ({len(seeds)} seeds x {num_scenarios} schemas x {views_count} views x {mutations_count} mutations)"
    )

    current_seed = None
    current_scenario = None
    write_manifest()

    strict_ok = runner.default_dialect == Dialect.SQLITE and _sqlite_supports_strict(runner.sqlite_compat_engine)
    for s_val in seeds:
        current_seed = s_val
        print(f"  [FUZZ SEED] seed={s_val} (reproduce with: {fuzz_replay_command(config, [s_val])})")
        fuzzer = DifferentialSQLFuzzer(seed=s_val)
        for sc_idx in range(1, num_scenarios + 1):
            current_scenario = sc_idx
            # 1. Default runner dialect (SQLite locally, or live Postgres/MySQL/SQLite-compat in CI)
            # On SQLite every even scenario declares its source tables STRICT (same
            # workload, typed storage): half the scenarios, so no extra run time.
            use_strict = (
                runner.default_dialect == Dialect.SQLITE and sc_idx % 2 == 0 and strict_ok
            )
            s_def, v_def, seed_def, m_def = fuzzer.generate_scenario(
                sc_idx, runner.default_dialect, views_count=views_count, mutations_count=mutations_count,
                strict=use_strict,
            )
            run_fuzz_batch(
                f"Suite 12a (Differential Fuzzer seed={s_val} sc={sc_idx} - Default Engine"
                f"{', STRICT sources + STRICT backing tables' if use_strict else ''})",
                s_def,
                v_def,
                seed_def,
                m_def,
                dialect=runner.default_dialect,
                sqlite_strict_backing=use_strict,
                expected_refusals=fuzzer.mysql_false_refusals,
            )

            # 2. PostgreSQL dialect (statement-level maintenance, without and with incremental backfill)
            s_pg, v_pg, seed_pg, m_pg = fuzzer.generate_scenario(
                sc_idx, Dialect.POSTGRES, views_count=views_count, mutations_count=mutations_count
            )
            run_fuzz_batch(
                f"Suite 12b (Differential Fuzzer seed={s_val} sc={sc_idx} - PostgreSQL Statement-Level)",
                s_pg,
                v_pg,
                seed_pg,
                m_pg,
                dialect=Dialect.POSTGRES,
            )
            run_fuzz_batch(
                f"Suite 12c (Differential Fuzzer seed={s_val} sc={sc_idx} - PostgreSQL Statement-Level + Incremental)",
                s_pg,
                v_pg,
                seed_pg,
                m_pg,
                dialect=Dialect.POSTGRES,
                incremental_backfill=True,
                batch_size=2,
            )

            # 3. MySQL dialect (incremental backfill + stored procedures + triggers)
            s_my, v_my, seed_my, m_my = fuzzer.generate_scenario(
                sc_idx, Dialect.MYSQL, views_count=views_count, mutations_count=mutations_count
            )
            run_fuzz_batch(
                f"Suite 12d (Differential Fuzzer seed={s_val} sc={sc_idx} - MySQL Incremental & Triggers)",
                s_my,
                v_my,
                seed_my,
                m_my,
                dialect=Dialect.MYSQL,
                incremental_backfill=True,
                batch_size=2,
                expected_refusals=fuzzer.mysql_false_refusals,
            )


            # 4. Run a separately generated schema graph to exercise variable
            # table/column/key/constraint/FK structures beyond the legacy templates.
            # Coverage-guided candidates are selected once per deterministic
            # campaign; the best under-covered structure is executed each round.
            if sc_idx == 1:
                variable_campaign, variable_coverage = VariableSchemaDifferentialFuzzer(
                    seed=s_val
                ).generate_campaign(num_scenarios, candidates_per_scenario=6)
                print(
                    f"  [SCHEMA COVERAGE] seed={s_val}: "
                    f"distinct_structures={variable_coverage['distinct_structures']} "
                    f"features={variable_coverage['feature_count']} "
                    f"dml_kinds={len(variable_coverage['dml_statement_kinds'])} "
                    f"dml_expr={len(variable_coverage['dml_expression_productions'])} "
                    f"dml_predicates={len(variable_coverage['dml_predicate_productions'])} "
                    f"dml_expr_depths={variable_coverage['dml_expression_depths']} "
                    f"dml_predicate_depths={variable_coverage['dml_predicate_depths']}"
                )
            s_var, v_var, seed_var, m_var, shape_var = variable_campaign[sc_idx - 1]
            print(
                f"  [SCHEMA SHAPE] seed={s_val} scenario={sc_idx}: "
                f"tables={shape_var['table_count']} topology={shape_var['topology']} "
                f"columns={shape_var['column_counts']} fks={shape_var['foreign_key_count']} "
                f"composite_pks={shape_var['composite_primary_key_tables']}"
            )
            run_fuzz_batch(
                f"Suite 12e (Variable Schema seed={s_val} sc={sc_idx})",
                s_var, v_var, seed_var, m_var, dialect=Dialect.SQLITE,
            )
    print(f"  [FUZZ REFUSALS] expected false refusals (TODO.md): {runner.expected_fuzz_refusals}")


# ==============================================================================
# SUITE 13: Permanent Fuzzing-Discovered Regression Corpus
# ==============================================================================
def get_fuzz_regression_corpus() -> List[Dict[str, Any]]:
    """
    Returns the permanent corpus of minimal, self-contained regression scenarios
    for every failure uncovered by differential fuzzing across SQLite, PostgreSQL,
    and MySQL/MariaDB. Every entry in this corpus is executed across all applicable
    dialects and modes on every test and CI run to guarantee zero regressions.
    """
    return [
        {
            "id": "corpus_01_sqlite_bitwise_distinct_and_delete_recompute",
            "description": (
                "Discovered by DifferentialSQLFuzzer on SQLite: views combining BIT_XOR/BIT_AND/BIT_OR "
                "with SUM(DISTINCT ...)/COUNT(DISTINCT ...) (group_key_batch backfill) or DELETE recomputation "
                "previously fell through to SUM(...) in _sql_backfill_agg_expr on Dialect.SQLITE."
            ),
            "dialects": (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL),
            "schema": """
                CREATE TABLE fc1_t1 (
                    id INTEGER PRIMARY KEY,
                    grp_str TEXT NOT NULL,
                    sub_cat TEXT,
                    val_flt REAL,
                    weight_cnt INTEGER NOT NULL,
                    flag INTEGER NOT NULL
                );
            """,
            "views": [
                (
                    "fc1_v_bit_dist",
                    "CREATE VIEW fc1_v_bit_dist AS SELECT grp_str, SUM(val_flt) AS s_flt, BIT_XOR(weight_cnt) AS bx_qty, BIT_AND(weight_cnt) AS ba_qty, BIT_OR(weight_cnt) AS bo_qty, SUM(DISTINCT weight_cnt) AS sd_qty, COUNT(DISTINCT sub_cat) AS cd_sc, SUM(weight_cnt) AS s_qty FROM fc1_t1 WHERE (flag = 1 OR weight_cnt >= 4) AND weight_cnt <= 15 GROUP BY grp_str;",
                ),
            ],
            "seed": [
                "INSERT INTO fc1_t1 VALUES (1, 'alpha', 'hw', 100.0, 7, 1);",
                "INSERT INTO fc1_t1 VALUES (2, 'alpha', 'hw', 100.0, 7, 1);",
                "INSERT INTO fc1_t1 VALUES (3, 'alpha', 'sw', 50.0, 8, 1);",
                "INSERT INTO fc1_t1 VALUES (4, 'beta', NULL, 25.0, 12, 1);",
                "INSERT INTO fc1_t1 VALUES (5, 'beta', 'ai', 75.0, 5, 0);",
            ],
            "mutations": [
                ("del_dup_1", "DELETE FROM fc1_t1 WHERE id = 1;"),
                ("upd_bit", "UPDATE fc1_t1 SET weight_cnt = 11 WHERE id = 3;"),
                ("ins_new", "INSERT INTO fc1_t1 VALUES (6, 'alpha', 'cloud', 30.0, 3, 1);"),
                ("del_extrema", "DELETE FROM fc1_t1 WHERE id = 2;"),
                ("tx_begin", "BEGIN;"),
                ("tx_sp", "SAVEPOINT sp_fc1;"),
                ("tx_del_beta", "DELETE FROM fc1_t1 WHERE grp_str = 'beta';"),
                ("tx_rb", "ROLLBACK TO SAVEPOINT sp_fc1;"),
                ("tx_commit", "COMMIT;"),
            ],
        },
        {
            "id": "corpus_02_pg_mysql_offset_batch_left_join_and_group_order",
            "description": (
                "Discovered by DifferentialSQLFuzzer in CI Run #15 on PostgreSQL 14..18 (fz2_v22_left_join_proj:init): "
                "offset_batch incremental backfill loops (LIMIT batch_size OFFSET offset) over LEFT JOIN and GROUP BY "
                "queries without an explicit ORDER BY caused PostgreSQL to switch between Nested Loop and Hash Right Join "
                "mid-loop as OFFSET grew, duplicating (2, 'P_2', None, None, None) and skipping (4, 'P_4', 5, 'beta', 5)."
            ),
            "dialects": (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL),
            "schema": """
                CREATE TABLE fc2_orgs (
                    id INTEGER PRIMARY KEY,
                    pname TEXT NOT NULL,
                    tier TEXT
                );
                CREATE TABLE fc2_events (
                    id INTEGER PRIMARY KEY,
                    parent_id INTEGER,
                    grp_str TEXT NOT NULL,
                    weight_cnt INTEGER NOT NULL
                );
            """,
            "views": [
                (
                    "fc2_v_left_join_proj",
                    "CREATE VIEW fc2_v_left_join_proj AS SELECT p.id AS pid, p.pname, m.id AS mid, m.grp_str, m.weight_cnt FROM fc2_orgs p LEFT JOIN fc2_events m ON p.id = m.parent_id;",
                ),
                (
                    "fc2_v_left_join_agg",
                    "CREATE VIEW fc2_v_left_join_agg AS SELECT p.pname, p.tier, COUNT(*) AS row_cnt, COUNT(m.id) AS match_cnt, SUM(m.weight_cnt) AS sum_w, MIN(m.weight_cnt) AS min_w, MAX(m.weight_cnt) AS max_w FROM fc2_orgs p LEFT JOIN fc2_events m ON p.id = m.parent_id GROUP BY p.pname, p.tier;",
                ),
                (
                    "fc2_v_right_join_proj",
                    "CREATE VIEW fc2_v_right_join_proj AS SELECT m.id AS mid, m.grp_str, p.id AS pid, p.pname, p.tier FROM fc2_events m RIGHT JOIN fc2_orgs p ON m.parent_id = p.id;",
                ),
            ],
            "seed": [
                "INSERT INTO fc2_orgs VALUES (1, 'P_1', 'gold'), (2, 'P_2', 'silver'), (3, 'P_3', 'vip'), (4, 'P_4', NULL), (5, 'P_5', 'std');",
                "INSERT INTO fc2_events VALUES (1, 3, 'omega', 11), (2, 3, 'omega', 11), (3, 3, 'gamma', 10), (4, 3, 'gamma', 10), (5, 4, 'beta', 5), (6, 4, 'alpha', 8), (7, NULL, 'alpha', 14), (8, 1, 'beta', 13), (9, 3, 'gamma', 13), (10, 3, 'omega', 1);",
            ],
            "mutations": [
                ("ins_unmatched_org", "INSERT INTO fc2_orgs VALUES (6, 'P_6', 'gold');"),
                ("attach_to_p2", "INSERT INTO fc2_events VALUES (11, 2, 'omega', 9);"),
                ("detach_from_p4", "UPDATE fc2_events SET parent_id = NULL WHERE id = 5;"),
                ("del_p3_events", "DELETE FROM fc2_events WHERE parent_id = 3 AND weight_cnt = 10;"),
            ],
        },
        {
            "id": "corpus_03_mysql_empty_set_and_all_null_bitwise_identity",
            "description": (
                "Discovered by DifferentialSQLFuzzer in CI Run #15 on MySQL 8.4..26.10 & MariaDB 10.11..13.0 "
                "(fz1_v16_global_full:drain_main): when an ungrouped global aggregate or all-NULL group evaluates "
                "BIT_XOR/BIT_OR/BIT_AND over 0 non-null rows, MySQL/MariaDB return 0 / 0 / 18446744073709551615 "
                "whereas PostgreSQL/SQLite return NULL."
            ),
            "dialects": (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL),
            "schema": """
                CREATE TABLE fc3_txns (
                    id INTEGER PRIMARY KEY,
                    grp_str TEXT NOT NULL,
                    val_int INTEGER,
                    val_flt REAL,
                    weight_cnt INTEGER NOT NULL,
                    flag INTEGER NOT NULL
                );
            """,
            "views": [
                (
                    "fc3_v_global_full",
                    "CREATE VIEW fc3_v_global_full AS SELECT COUNT(*) AS cnt, COUNT(val_int) AS ci, SUM(val_int) AS si, AVG(val_flt) AS af, MIN(weight_cnt) AS mnw, MAX(weight_cnt) AS mxw, VAR_POP(val_flt) AS vp, BIT_XOR(weight_cnt) AS bx, BIT_OR(weight_cnt) AS bo, BIT_AND(weight_cnt) AS ba FROM fc3_txns;",
                ),
                (
                    "fc3_v_grp_nullable_bit",
                    "CREATE VIEW fc3_v_grp_nullable_bit AS SELECT grp_str, COUNT(*) AS cnt, COUNT(val_int) AS ci, BIT_XOR(val_int) AS bx_vi, BIT_OR(val_int) AS bo_vi, BIT_AND(val_int) AS ba_vi FROM fc3_txns GROUP BY grp_str;",
                ),
            ],
            "seed": [
                "INSERT INTO fc3_txns VALUES (1, 'alpha', NULL, 10.0, 6, 1);",
                "INSERT INTO fc3_txns VALUES (2, 'alpha', NULL, 20.0, 3, 1);",
                "INSERT INTO fc3_txns VALUES (3, 'beta', 12, 15.0, 5, 0);",
            ],
            "mutations": [
                ("set_alpha_nonnull", "UPDATE fc3_txns SET val_int = 9 WHERE id = 1;"),
                ("set_alpha_back_to_null", "UPDATE fc3_txns SET val_int = NULL WHERE id = 1;"),
                ("drain_all_rows", "DELETE FROM fc3_txns;"),
                ("reseed_after_drain", "INSERT INTO fc3_txns VALUES (4, 'gamma', NULL, 50.0, 12, 1);"),
                ("drain_again", "DELETE FROM fc3_txns;"),
            ],
        },
        {
            "id": "corpus_04_filter_where_greedy_regex_algebraic_delta",
            "description": (
                "Discovered by DifferentialSQLFuzzer on SQLite & PostgreSQL (fz1_v05_alg_grp_1): "
                "greedy (.*) in _parse_single_agg_expr swallowed the closing paren of fn(...) when "
                "FILTER (WHERE ...) followed, demoting the view from ALGEBRAIC_DELTA to GROUP_SCOPED_DELTA."
            ),
            "dialects": (Dialect.SQLITE, Dialect.POSTGRES),
            "schema": """
                CREATE TABLE fc4_txns (
                    id INTEGER PRIMARY KEY,
                    grp_str TEXT NOT NULL,
                    val_int INTEGER,
                    val_flt REAL,
                    weight_cnt INTEGER NOT NULL,
                    flag INTEGER NOT NULL
                );
            """,
            "views": [
                (
                    "fc4_v_filter_where_alg",
                    "CREATE VIEW fc4_v_filter_where_alg AS SELECT LOWER(grp_str) AS l_grp, COUNT(*) AS c_all, MAX(weight_cnt) AS mx_w, VAR_POP(val_flt) AS vp_flt, SUM(val_int) AS s_int, SUM(weight_cnt) FILTER (WHERE flag = 1) AS filt_w, COUNT(*) FILTER (WHERE flag = 0) AS filt_c0, BIT_XOR(weight_cnt) AS bx_w, SUM(val_int * weight_cnt) AS w_sum FROM fc4_txns GROUP BY LOWER(grp_str) HAVING COALESCE(SUM(weight_cnt), 0) >= 5;",
                ),
            ],
            "seed": [
                "INSERT INTO fc4_txns VALUES (1, 'Alpha', 10, 5.0, 4, 1);",
                "INSERT INTO fc4_txns VALUES (2, 'alpha', 20, 15.0, 6, 0);",
                "INSERT INTO fc4_txns VALUES (3, 'Beta', 5, 8.0, 3, 1);",
            ],
            "mutations": [
                ("upd_flag_flip", "UPDATE fc4_txns SET flag = 1 - flag, weight_cnt = weight_cnt + 3 WHERE id IN (1, 3);"),
                ("ins_beta", "INSERT INTO fc4_txns VALUES (4, 'BETA', 15, 12.0, 8, 1);"),
                ("del_alpha_1", "DELETE FROM fc4_txns WHERE id = 1;"),
                ("del_alpha_2", "DELETE FROM fc4_txns WHERE id = 2;"),
            ],
        },
        {
            "id": "corpus_05_pg_63char_identifier_truncation_collision",
            "description": (
                "Discovered by DifferentialSQLFuzzer in CI Run #18 on PostgreSQL 14..18 "
                "(fz3_v046_global_filtered_nocnt on fz3_records with transition tables): "
                "__matview_fn_sync_fz3_v046_global_filtered_nocnt__fz3_records_ai/_ad/_au were 64 characters long, "
                "causing PostgreSQL to truncate all three to the same 63-char identifier (..._a) and overwrite "
                "the INSERT trigger function with the UPDATE trigger function referencing __mv_old_rows."
            ),
            "dialects": (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL),
            "schema": """
                CREATE TABLE fz3_records (
                    id INTEGER PRIMARY KEY,
                    grp_str TEXT NOT NULL,
                    val_int INTEGER,
                    val_flt REAL,
                    weight_cnt INTEGER NOT NULL,
                    flag INTEGER NOT NULL
                );
            """,
            "views": [
                (
                    "fz3_v046_global_filtered_nocnt",
                    "CREATE VIEW fz3_v046_global_filtered_nocnt AS SELECT SUM(val_int) AS si, AVG(val_flt) AS af, MIN(weight_cnt) AS mnw, MAX(weight_cnt) AS mxw, COUNT(DISTINCT grp_str) AS cd_g FROM fz3_records WHERE flag = 1 AND weight_cnt >= 10;",
                ),
            ],
            "seed": [
                "INSERT INTO fz3_records VALUES (1, 'alpha', 10, 20.0, 12, 1);",
                "INSERT INTO fz3_records VALUES (2, 'beta', 30, 40.0, 5, 1);",
            ],
            "mutations": [
                ("ins_rec", "INSERT INTO fz3_records VALUES (3, 'gamma', 25, 15.0, 14, 1);"),
                ("upd_rec", "UPDATE fz3_records SET weight_cnt = 18, val_int = 50 WHERE id = 2;"),
                ("del_rec", "DELETE FROM fz3_records WHERE id = 1;"),
            ],
        },
        {
            "id": "corpus_06_mariadb_not_in_subquery_empty_transition_with_null_lhs",
            "description": (
                "Discovered by DifferentialSQLFuzzer in CI Run #18 on MariaDB 10.11 (seed=992138513, fz3_v069_subq_not_in:tx1_upd_after_rb) "
                "and MariaDB 11.4 (seed=424242, fz3_v071_subq_not_in:m23_upd_dim): when a view with `parent_id NOT IN (SELECT id FROM merchants WHERE quota < 25 AND id IS NOT NULL)` "
                "has NULL values in `parent_id` and an UPDATE on `merchants` causes the subquery to transition from 1 row to 0 rows (empty), "
                "MariaDB's cached trigger Item_in_optimizer mis-evaluates `NULL NOT IN (empty)` as FALSE instead of TRUE unless lowered to NOT EXISTS."
            ),
            "dialects": (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL),
            "schema": """
                CREATE TABLE fc6_merchants (
                    id INTEGER PRIMARY KEY,
                    pname TEXT NOT NULL,
                    tier TEXT,
                    quota INTEGER NOT NULL
                );
                CREATE TABLE fc6_events (
                    id INTEGER PRIMARY KEY,
                    parent_id INTEGER,
                    grp_str TEXT NOT NULL,
                    weight_cnt INTEGER NOT NULL
                );
            """,
            "views": [
                (
                    "fc6_v_subq_not_in",
                    "CREATE VIEW fc6_v_subq_not_in AS SELECT id, grp_str, weight_cnt FROM fc6_events WHERE parent_id NOT IN (SELECT id FROM fc6_merchants WHERE quota < 25 AND id IS NOT NULL);",
                ),
            ],
            "seed": [
                "INSERT INTO fc6_merchants VALUES (1, 'ORG_1', 'std', 63), (2, 'ORG_2', 'gold', 96), (3, 'ORG_3', 'core', 22), (4, 'ORG_4', NULL, 28);",
                "INSERT INTO fc6_events VALUES (1, 1, 'alpha', 14), (2, NULL, 'gamma', 17), (3, 3, 'zeta', 3), (4, NULL, 'sigma', 6);",
            ],
            "mutations": [
                # Updating id=3 from quota=22 to quota=38 empties the subquery (quota < 25) -> rows with parent_id IS NULL must now be INCLUDED!
                ("empty_subq_upd", "UPDATE fc6_merchants SET tier = NULL, quota = quota + 16 WHERE id = 3;"),
                # Updating id=3 back to quota=18 makes subquery non-empty again -> rows with parent_id IS NULL must now be EXCLUDED!
                ("refill_subq_upd", "UPDATE fc6_merchants SET quota = 18 WHERE id = 3;"),
                # Deleting id=3 empties the subquery again -> rows with parent_id IS NULL must be INCLUDED!
                ("del_subq_row", "DELETE FROM fc6_merchants WHERE id = 3;"),
                # Re-inserting id=3 with quota=20 makes subquery non-empty again!
                ("ins_subq_row", "INSERT INTO fc6_merchants VALUES (3, 'ORG_3', 'core', 20);"),
            ],
        },
        {
            "id": "corpus_07_sqlite_sum_after_real_values_retracted",
            "description": (
                "Discovered by VariableSchemaDifferentialFuzzer (CI seed 1586782166, scenario 3, "
                "SQLite): a BIGINT column holds REAL 0.6 after an UPDATE (SQLite stores the "
                "non-integral value as REAL). The add/retract SUM fold then kept the rounding of "
                "the removed REAL values: SUM was 7.000000000000007 instead of INTEGER 7 after "
                "they were deleted, and an INTEGER-affinity backing column turned the REAL sum "
                "10.0 into INTEGER 10. SQLite only: PostgreSQL/MySQL integer columns cannot hold 0.6."
            ),
            "dialects": (Dialect.SQLITE,),
            "schema": """
                CREATE TABLE fc7_t (
                    id INTEGER PRIMARY KEY,
                    label VARCHAR(40),
                    qty BIGINT NOT NULL DEFAULT 0,
                    amount NUMERIC(18, 4)
                );
            """,
            "views": [
                (
                    "fc7_v_group",
                    "CREATE VIEW fc7_v_group AS SELECT label, COUNT(*) AS row_count, SUM(qty) AS total_qty, AVG(amount) AS average_amount, TOTAL(qty) AS total_total FROM fc7_t GROUP BY label;",
                ),
                (
                    "fc7_v_all",
                    "CREATE VIEW fc7_v_all AS SELECT COUNT(*) AS row_count, SUM(qty) AS total_qty, AVG(qty) AS average_qty FROM fc7_t;",
                ),
            ],
            "seed": [
                "INSERT INTO fc7_t VALUES (2, 'hot', 91, NULL);",
                "INSERT INTO fc7_t VALUES (3, 'hot', 32, 65.125);",
                "INSERT INTO fc7_t VALUES (5, 'hot', 59, 5.125);",
                "INSERT INTO fc7_t VALUES (6, 'hot', 96, 86.125);",
                "INSERT INTO fc7_t VALUES (7, 'hot', 72, 36.125);",
                "INSERT INTO fc7_t VALUES (8, 'hot', 7, 49.125);",
                "INSERT INTO fc7_t VALUES (10, 'cold', 79, 14.375);",
            ],
            "mutations": [
                (
                    "store_real_in_bigint",
                    "UPDATE fc7_t SET qty = ((CASE WHEN (ROUND(4)) >= (1) THEN (ROUND(4)) - (1) ELSE (ROUND(4)) END) / 5) WHERE (NOT COALESCE(qty, 0) BETWEEN 5 AND 22);",
                ),
                ("delete_real_rows", "DELETE FROM fc7_t WHERE id < 8;"),
                ("large_then_retract_ins", "INSERT INTO fc7_t VALUES (11, 'hot', 10000000000000000, 1.5);"),
                ("large_then_retract_real", "INSERT INTO fc7_t VALUES (12, 'hot', 1.5, 0.1);"),
                ("large_then_retract_del", "DELETE FROM fc7_t WHERE id = 11;"),
            ],
        },
    ]


def run_suite_13_fuzz_regression_corpus(runner: MVTestRunner) -> None:
    """
    Suite 13: Executes every scenario in the permanent fuzzing-discovered regression
    corpus across all applicable dialects and execution modes (standard, incremental
    backfill, and PostgreSQL transition tables).
    """
    corpus = get_fuzz_regression_corpus()
    for entry in corpus:
        cid = entry["id"]
        schema = entry["schema"]
        views = entry["views"]
        seed = entry["seed"]
        muts = entry["mutations"]
        for dialect in entry["dialects"]:
            runner.run_batch(
                f"Suite 13 (Fuzz Corpus: {cid} - {dialect.value} std)",
                schema,
                views,
                seed,
                muts,
                dialect=dialect,
                incremental_backfill=False,
            )
            runner.run_batch(
                f"Suite 13 (Fuzz Corpus: {cid} - {dialect.value} inc)",
                schema,
                views,
                seed,
                muts,
                dialect=dialect,
                incremental_backfill=True,
                batch_size=2,
            )




def _run_all_tests() -> None:
    t0 = time.time()
    runner = MVTestRunner(honor_emulated_skip=True)

    fuzz_only = False
    selected: Optional[List[str]] = None
    args = list(sys.argv[1:])
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg == "--fuzz":
            fuzz_only = True
        elif arg == "--suites" and idx + 1 < len(args):
            selected = parse_suite_selection(args[idx + 1])
            idx += 1
        elif arg == "--seed-shard" and idx + 1 < len(args):
            os.environ["MATVIEW_SUITE12_SEED_SHARD"] = args[idx + 1]
            idx += 1
        elif arg == "--fuzz-scale" and idx + 1 < len(args):
            os.environ["MATVIEW_FUZZ_SCALE"] = args[idx + 1]
            idx += 1
        elif arg == "--fuzz-seeds" and idx + 1 < len(args):
            os.environ["MATVIEW_FUZZ_SEEDS"] = args[idx + 1]
            idx += 1
        elif arg == "--fuzz-scenarios" and idx + 1 < len(args):
            os.environ["MATVIEW_FUZZ_SCENARIOS"] = args[idx + 1]
            idx += 1
        elif arg == "--fuzz-views" and idx + 1 < len(args):
            os.environ["MATVIEW_FUZZ_VIEWS_PER_SCHEMA"] = args[idx + 1]
            idx += 1
        elif arg == "--fuzz-mutations" and idx + 1 < len(args):
            os.environ["MATVIEW_FUZZ_MUTATIONS"] = args[idx + 1]
            idx += 1
        else:
            raise SystemExit(f"test_matview_sync.py: unknown or incomplete argument {arg!r}")
        idx += 1
    if os.environ.get("MATVIEW_SUITE12_SEED_SHARD"):
        select_seed_shard([0], os.environ["MATVIEW_SUITE12_SEED_SHARD"])  # validate early

    if fuzz_only:
        print("=" * 84)
        print("RUNNING STANDALONE DIFFERENTIAL RANDOM SQL FUZZER (SUITES 12 & 13)")
        print("=" * 84)
        run_suite_12_differential_random_fuzzer(runner)
        run_suite_13_fuzz_regression_corpus(runner)
        elapsed = time.time() - t0
        print("=" * 84)
        print(f"FUZZER PASSED SUCCESSFULLY in {elapsed:.2f}s ({runner.total_views} views, {runner.total_assertions} assertions)!")
        print("=" * 84)
        return

    print("=" * 84)
    print("RUNNING EXHAUSTIVE COMBINATORIAL & TRANSACTIONAL MATERIALIZED VIEW TEST SUITE")
    print("=" * 84)

    suite_runners: List[Tuple[str, Callable[[MVTestRunner], None]]] = [
        ("1", run_suite_1_single_table_algebraic),
        ("2", run_suite_2_holistic_and_having),
        ("3", run_suite_3_distinct_aggregates),
        ("4", run_suite_4_ungrouped_aggregates),
        ("5", run_suite_5_joins),
        ("6", run_suite_6_subqueries),
        ("7", run_suite_7_set_operations),
        ("8", run_suite_8_ctes_windows_topn),
        ("9", run_suite_9_cross_dialect_execution),
        ("10", run_suite_10_torture_dml_and_transactions),
        ("11", run_suite_11_live_engine_50_view_battery_across_all_dialects),
        ("12", run_suite_12_differential_random_fuzzer),
        ("13", run_suite_13_fuzz_regression_corpus),
    ]
    if selected is not None:
        print(f"SELECTED SUITES: {', '.join(selected)}")
    for key, suite_fn in suite_runners:
        if selected is None or key in selected:
            suite_fn(runner)

    print("-" * 84)
    if runner.skip_emulated_backends:
        print(f"SKIPPED {runner.skipped_emulated_batches} emulated-backend batches (MATVIEW_EMULATED_BACKENDS=skip)")
    print(f"COMBINATORIAL & TRANSACTIONAL SUITES PASSED: {runner.total_views} views, {runner.total_assertions} live SQL assertions!")
    print("-" * 84)

    if selected is not None and "unit" not in selected:
        elapsed = time.time() - t0
        print(f"SELECTED SUITES PASSED in {elapsed:.2f}s ({runner.total_views} views, {runner.total_assertions} assertions)")
        return

    # Run unit tests for generator & manager API
    suite = unittest.TestSuite(
        unittest.defaultTestLoader.loadTestsFromTestCase(case)
        for case in (TestGeneratorAndManagerCodePaths, SqleanStatisticsRefusalNativeTests)
    )
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    if not res.wasSuccessful():
        sys.exit(1)

    elapsed = time.time() - t0
    print("=" * 84)
    print(f"ALL TESTS PASSED SUCCESSFULLY in {elapsed:.2f}s ({runner.total_views} views, {runner.total_assertions} assertions)!")
    print("=" * 84)


if __name__ == "__main__":
    _run_all_tests()

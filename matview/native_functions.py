"""Classify function names the SQL text alone cannot classify.

``SELECT my_agg(x) FROM t`` is an aggregate when ``my_agg`` is a user-defined
aggregate and a per-row scalar call when it is a scalar function: the two
views have different results (one row versus one row per base row), and the
SQL text does not tell them apart. At registration the manager asks the
engine's catalog about every function name that is neither a known built-in
aggregate nor modelled by sqlglot, and:

* routes true aggregates through the exact routing of unrecognized aggregates
  (``ViewSpec.native_aggregates``; group-scoped recompute or full refresh);
* leaves scalar functions as they are;
* refuses the view when the engine cannot classify a name (missing catalog
  privileges, an introspection pragma compiled out, an overload set mixing
  aggregates and scalar functions of the same arity): it never guesses.

Catalogs: PostgreSQL ``pg_proc.prokind``; SQLite ``PRAGMA function_list``
(aggregate types ``a`` and ``w``, matched by arity); MySQL
``performance_schema.user_defined_functions`` (loadable UDFs) and
``information_schema.ROUTINES`` (stored functions, never aggregates);
MariaDB ``mysql.func`` (loadable UDFs) and ``mysql.proc.aggregate`` (stored
``CREATE AGGREGATE FUNCTION``). Offline compilation (no connection) cannot
consult a catalog and keeps the text-based classification.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp
from sqlglot import TokenType as SQLGlotTokenType
from sqlglot.dialects.sqlite import SQLite as _SQLiteDialect

from .aggregate_semantics import known_aggregate_names
from .engines import Dialect, UnsupportedMaterializedViewError, _sqlglot_dialect
from .builtin_functions import MYSQL_BUILTIN_SCALAR_FUNCTIONS
from .logical_ir import SelectItem, ViewSpec
from .nondeterminism import POSTGRES_PLANNER_REFUSED_NAMES
from .sql_frontend import _FN_TO_AGG_ENUM, _STATISTICAL_ALIAS_NAMES, _tokenize_sql

AGGREGATE = "aggregate"
SCALAR = "scalar"
UNKNOWN = "unknown"
# The engine offers no catalog this connection can read (a SQLite driver or
# build without PRAGMA function_list, a MySQL/MariaDB user without access to
# the function catalogs): the call may be an aggregate or a scalar, so the
# view is maintained by the always-exact full refresh of the original query.
UNCLASSIFIABLE = "unclassifiable"
# A call that returns zero or more rows per input row (PostgreSQL ``proretset``):
# no per-row maintenance rule models its row multiplicity.
SET_RETURNING = "set_returning"

_POLYMORPHIC_PG_TYPES = frozenset(
    {"anyelement", "anyarray", "anynonarray", "anyenum", "anyrange", "anymultirange",
     "anycompatible", "anycompatiblearray", "anycompatiblenonarray", "anycompatiblerange",
     "anycompatiblemultirange", "internal", "record", "\"any\""}
)


# Row-value constructor syntax that sqlglot parses as a call: ROW is a
# reserved keyword (PostgreSQL, MySQL), so no user function can take its name.
_ROW_VALUE_CONSTRUCTORS = frozenset({"ROW"})


@dataclass(frozen=True)
class FunctionCall:
    name: str  # upper case
    arity: int
    schema: Optional[str] = None  # qualifier as written (PostgreSQL schema, MySQL database)


@dataclass(frozen=True)
class FunctionClass:
    kind: str  # AGGREGATE, SCALAR or UNKNOWN
    return_type: Optional[str] = None
    reason: str = ""


def _parse(sql: str, dialect: Any) -> Optional[sqlglot_exp.Expr]:
    """``dialect``: an engine, or a sqlglot dialect class to read it with."""
    try:
        return sqlglot.parse_one(sql, read=_sqlglot_dialect(dialect) if isinstance(dialect, Dialect) else dialect)
    except (sqlglot.errors.SqlglotError, ValueError):
        return None


def _call_of(anon: sqlglot_exp.Anonymous) -> FunctionCall:
    """The call as the catalog lookup keys it: upper-case name, arity and the
    qualifier written before it (``schema.fn(...)``)."""
    parent = anon.parent
    schema = (
        str(parent.this.name)
        if isinstance(parent, sqlglot_exp.Dot)
        and parent.expression is anon
        and isinstance(parent.this, (sqlglot_exp.Identifier, sqlglot_exp.Column))
        else None
    )
    return FunctionCall(name=str(anon.name).upper(), arity=len(anon.expressions), schema=schema)


def unclassified_calls(spec: ViewSpec, dialect: Dialect) -> List[FunctionCall]:
    """Calls in the select list and HAVING that sqlglot does not model and
    that are not known built-in aggregates (outside window functions)."""
    exprs = [it.raw_expr for it in spec.select_items]
    if spec.having_clause:
        exprs.append(spec.having_clause)
    seen: Set[FunctionCall] = set()
    out: List[FunctionCall] = []
    for raw in exprs:
        node = _parse(raw, dialect)
        if node is None:
            continue
        for anon in node.find_all(sqlglot_exp.Anonymous):
            if anon.find_ancestor(sqlglot_exp.Window) is not None:
                continue
            call = _call_of(anon)
            name, schema = call.name, call.schema
            if (
                not name
                or name in known_aggregate_names(_sqlglot_dialect(dialect))
                or name in _FN_TO_AGG_ENUM
                or name in _STATISTICAL_ALIAS_NAMES
                or name == "COUNT"
                or name in _ROW_VALUE_CONSTRUCTORS
            ):
                continue
            if schema is None and dialect == Dialect.MYSQL and name in MYSQL_BUILTIN_SCALAR_FUNCTIONS:
                # MySQL/MariaDB resolve an unqualified built-in name before any
                # stored or loadable function (verified natively on 8.4 and
                # 11.8: a stored crc32() is reachable only qualified), so the
                # name cannot be shadowed: no catalog lookup needed. PostgreSQL
                # and SQLite let user functions shadow built-ins: always ask.
                continue
            if call not in seen:
                seen.add(call)
                out.append(call)
    return out


def classify(conn: Any, dialect: Dialect, is_mariadb: bool, calls: Sequence[FunctionCall]) -> Dict[FunctionCall, FunctionClass]:
    if not calls:
        return {}
    if dialect == Dialect.POSTGRES:
        return _classify_postgres(conn, calls)
    if dialect == Dialect.SQLITE:
        return _classify_sqlite(conn, calls)
    return _classify_mysql(conn, calls, is_mariadb)


def _rows(conn: Any, sql: str, params: Sequence[Any] = ()) -> List[Tuple[Any, ...]]:
    cur = conn.cursor()
    try:
        cur.execute(sql, tuple(params)) if params else cur.execute(sql)
        return [tuple(r) for r in cur.fetchall()]
    finally:
        try:
            cur.close()
        except Exception:
            pass


# The setting the connection had before the lifecycle operation pinned its own path
# (``MaterializedViewManager._pg_pin_search_path``); empty outside one. Returns the
# path in force before it is switched.
_CALLER_PATH_SQL = (
    "SELECT pg_catalog.current_setting('search_path'), pg_catalog.set_config('search_path', "
    "COALESCE(NULLIF(pg_catalog.current_setting('matview.caller_search_path', true), ''), "
    "pg_catalog.current_setting('search_path')), true)"
)


def _pg_proc_rows(conn: Any, sql: str, names: Sequence[str]) -> List[Tuple[Any, ...]]:
    """Read ``pg_catalog.pg_proc`` for ``names``; refuse the view if that read fails.

    Without the catalog matview can tell neither whether a call is an
    aggregate nor whether it is STABLE/VOLATILE, and maintenance (full refresh
    included) equals the live view only for IMMUTABLE calls, so the view is
    refused explicitly (fail closed) rather than guessed. A failed SELECT
    aborts the caller's PostgreSQL transaction, so the read runs in a
    savepoint that is rolled back before the refusal is raised; autocommit
    connections roll the failed statement back themselves.
    """
    savepoint = f"__mv_pg_proc_{uuid.uuid4().hex[:12]}"
    use_savepoint = not bool(getattr(conn, "autocommit", False))
    cur = conn.cursor()
    try:
        prior_path: Optional[str] = None
        if use_savepoint:
            cur.execute(f"SAVEPOINT {savepoint}")
            # The names in the view are the caller's: a lifecycle operation that runs its own
            # statements with a narrower search_path reads the catalog with the caller's.
            cur.execute(_CALLER_PATH_SQL)
            prior_path = str(cur.fetchone()[0])
        try:
            cur.execute(sql, (list(names),))
            rows = [tuple(r) for r in cur.fetchall()]
        except Exception as exc:
            if use_savepoint:
                cur.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                cur.execute(f"RELEASE SAVEPOINT {savepoint}")
            raise UnsupportedMaterializedViewError(
                f"cannot read pg_catalog.pg_proc for {', '.join(names)} ({str(exc).strip()}): without it "
                f"matview cannot tell whether these calls are aggregates or scalar functions, nor whether "
                f"they are IMMUTABLE, so it cannot guarantee that the materialized view equals the view. "
                f"Grant SELECT on pg_catalog.pg_proc to this role and register again."
            ) from exc
        if use_savepoint:
            cur.execute("SELECT pg_catalog.set_config('search_path', %s, true)", (prior_path,))
            cur.execute(f"RELEASE SAVEPOINT {savepoint}")
        return rows
    finally:
        try:
            cur.close()
        except Exception:
            pass


def _classify_postgres(conn: Any, calls: Sequence[FunctionCall]) -> Dict[FunctionCall, FunctionClass]:
    names = sorted({c.name for c in calls})
    # Candidates as PostgreSQL resolves them: a qualified call looks only in
    # its schema, an unqualified one only at visible functions; a call
    # matches when its argument count is between the required and the
    # declared parameters (DEFAULT values) or reaches a VARIADIC parameter.
    rows = _pg_proc_rows(
        conn,
        "SELECT upper(p.proname), p.prokind, p.pronargs, p.provariadic <> 0, "
        "pg_catalog.format_type(p.prorettype, NULL), p.proretset, p.pronargdefaults, n.nspname, "
        "pg_catalog.pg_function_is_visible(p.oid) "
        "FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
        "WHERE upper(p.proname) = ANY(%s)",
        names,
    )

    def _matches(r: Tuple[Any, ...], call: FunctionCall) -> bool:
        if r[0] != call.name:
            return False
        if call.schema is not None:
            if r[7] != call.schema and r[7].lower() != call.schema.lower():
                return False
        elif not r[8]:
            return False
        required = r[2] - r[6]
        return required <= call.arity <= r[2] or (bool(r[3]) and call.arity >= r[2] - 1)

    out: Dict[FunctionCall, FunctionClass] = {}
    for call in calls:
        cands = [r for r in rows if _matches(r, call)]
        kinds = {r[1] for r in cands}
        if not cands:
            where = f"schema {call.schema}" if call.schema else "the search_path"
            out[call] = FunctionClass(UNKNOWN, reason=f"no function of that name and arity in {where} (pg_proc)")
        elif kinds == {"a"}:
            types = {r[4] for r in cands}
            rt = types.pop() if len(types) == 1 else None
            out[call] = FunctionClass(AGGREGATE, None if rt is None or rt in _POLYMORPHIC_PG_TYPES else rt)
        elif "a" in kinds:
            # Which overload wins depends on argument types (e.g. a user
            # md5(int) aggregate next to pg_catalog.md5(text)); either may be
            # called, so only the full refresh is exact.
            out[call] = FunctionClass(UNCLASSIFIABLE, reason="overloads of that arity are both aggregates and functions")
        elif any(r[5] for r in cands):
            # Which overload wins depends on argument types, and a set-returning
            # one changes the row count: treat the name as set-returning.
            out[call] = FunctionClass(SET_RETURNING)
        else:
            types = {r[4] for r in cands}
            rt = types.pop() if len(types) == 1 and len(cands) == 1 else None
            out[call] = FunctionClass(SCALAR, None if rt is None or rt in _POLYMORPHIC_PG_TYPES else rt)
    return out


def _resolve_sqlite_function(rows: Sequence[Tuple[Any, ...]], name: str, arity: int) -> List[Tuple[Any, ...]]:
    """The ``PRAGMA function_list`` rows an unqualified call of ``name`` with ``arity`` arguments may run. SQLite searches application-defined functions before
    built-ins (a variadic application hex() wins over the built-in hex/1), and prefers the exact arity
    within the chosen set."""
    cands = [r for r in rows if str(r[0]).upper() == name and (int(r[4]) == arity or int(r[4]) < 0)]
    user = [r for r in cands if int(r[1]) == 0]
    if user:
        cands = user
    exact = [r for r in cands if int(r[4]) == arity]
    return exact or cands


def _classify_sqlite(conn: Any, calls: Sequence[FunctionCall]) -> Dict[FunctionCall, FunctionClass]:
    try:
        rows = _rows(conn, "PRAGMA function_list")
    except Exception as e:  # compiled out (SQLITE_OMIT_INTROSPECTION_PRAGMAS) or a driver without it
        return {c: FunctionClass(UNCLASSIFIABLE, reason=f"PRAGMA function_list is unavailable ({e})") for c in calls}
    if not rows:
        return {c: FunctionClass(UNCLASSIFIABLE, reason="PRAGMA function_list returned no functions") for c in calls}
    out: Dict[FunctionCall, FunctionClass] = {}
    for call in calls:
        cands = _resolve_sqlite_function(rows, call.name, call.arity)
        kinds = {"aggregate" if str(r[2]) in ("a", "w") else "scalar" for r in cands}
        if not cands:
            out[call] = FunctionClass(UNKNOWN, reason="no function of that name and arity in PRAGMA function_list")
        elif len(kinds) > 1:
            out[call] = FunctionClass(UNCLASSIFIABLE, reason="registered both as an aggregate and as a scalar function")
        else:
            # A scalar result keeps its own storage class only in a column
            # without affinity (TEXT affinity would turn 3 into '3').
            out[call] = FunctionClass(AGGREGATE) if kinds == {"aggregate"} else FunctionClass(SCALAR, "BLOB")
    return out


def _classify_mysql(conn: Any, calls: Sequence[FunctionCall], is_mariadb: bool) -> Dict[FunctionCall, FunctionClass]:
    names = sorted({c.name for c in calls})
    ph = ", ".join(["%s"] * len(names))
    unreadable: List[str] = []

    def _try(label: str, sql: str) -> List[Tuple[Any, ...]]:
        try:
            return _rows(conn, sql, names)
        except Exception:
            unreadable.append(label)
            return []

    # Stored functions: the database of a qualified call, else the current one.
    if is_mariadb:
        udfs = _try("mysql.func", f"SELECT UPPER(name), type, ret FROM mysql.func WHERE UPPER(name) IN ({ph})")
        stored = _try(
            "mysql.proc",
            f"SELECT UPPER(name), aggregate, returns, db, db = DATABASE() FROM mysql.proc "
            f"WHERE type = 'FUNCTION' AND UPPER(name) IN ({ph})",
        )
    else:
        udfs = _try(
            "performance_schema.user_defined_functions",
            f"SELECT UPPER(UDF_NAME), UDF_TYPE, UDF_RETURN_TYPE FROM performance_schema.user_defined_functions WHERE UPPER(UDF_NAME) IN ({ph})",
        )
        stored = _try(
            "information_schema.ROUTINES",
            f"SELECT UPPER(ROUTINE_NAME), 'NONE', DTD_IDENTIFIER, ROUTINE_SCHEMA, ROUTINE_SCHEMA = DATABASE() "
            f"FROM information_schema.ROUTINES WHERE ROUTINE_TYPE = 'FUNCTION' AND UPPER(ROUTINE_NAME) IN ({ph})",
        )

    def _db_match(r: Tuple[Any, ...], call: FunctionCall) -> bool:
        db = r[3].decode() if isinstance(r[3], (bytes, bytearray)) else str(r[3])
        return db.lower() == call.schema.lower() if call.schema is not None else bool(r[4])

    out: Dict[FunctionCall, FunctionClass] = {}
    for call in calls:
        u = [r for r in udfs if r[0] == call.name] if call.schema is None else []
        s = [r for r in stored if r[0] == call.name and _db_match(r, call)]
        if u:
            is_agg = str(u[0][1]).lower() == "aggregate"
            out[call] = FunctionClass(AGGREGATE if is_agg else SCALAR)
        elif s:
            agg_flag = s[0][1]
            if isinstance(agg_flag, (bytes, bytearray)):
                agg_flag = bytes(agg_flag).decode("utf-8", "replace")
            is_agg = str(agg_flag).upper() == "GROUP"
            ret = s[0][2]
            if isinstance(ret, (bytes, bytearray)):  # MariaDB mysql.proc.returns is a BLOB
                ret = bytes(ret).decode("utf-8", "replace")
            out[call] = FunctionClass(AGGREGATE if is_agg else SCALAR, str(ret).upper() if ret else None)
        elif unreadable:
            out[call] = FunctionClass(
                UNCLASSIFIABLE, reason="this connection cannot read " + " and ".join(unreadable)
            )
        else:
            # Not a user-defined function: a built-in, and every built-in
            # aggregate of MySQL/MariaDB is modelled (known_aggregate_names).
            out[call] = FunctionClass(SCALAR)
    return out


def mark_native_aggregates(spec: ViewSpec, dialect: Dialect) -> ViewSpec:
    """Mark select items calling a catalog-classified aggregate as aggregates
    (``agg_func`` None: no algebraic rule), recursively for additional views."""
    names = frozenset(n for n, _ in spec.native_aggregates)
    if not names:
        return spec
    items: List[SelectItem] = []
    changed = False
    for it in spec.select_items:
        if not it.is_aggregate:
            node = _parse(it.raw_expr, dialect)
            if node is not None and any(
                str(a.name).upper() in names
                and a.find_ancestor(sqlglot_exp.Window) is None
                # an aggregate inside a scalar subquery aggregates the
                # subquery's rows, not the outer view's
                and a.find_ancestor(sqlglot_exp.Subquery, sqlglot_exp.Select) is None
                for a in node.find_all(sqlglot_exp.Anonymous)
            ):
                it = replace(it, is_aggregate=True, agg_func=None, arg_expr=it.raw_expr, source_col=None)
                changed = True
        items.append(it)
    return replace(spec, select_items=tuple(items)) if changed else spec


def apply_catalog_classification(
    spec: ViewSpec,
    dialect: Dialect,
    classify_calls: Callable[[Sequence[FunctionCall]], Dict[FunctionCall, FunctionClass]],
) -> ViewSpec:
    """Classify ``spec``'s unclassified calls and route its aggregates; raise
    UnsupportedMaterializedViewError for a name the catalog does not know.
    Calls the engine has no readable catalog for (``UNCLASSIFIABLE``) are
    recorded in ``unclassified_functions``: the planner maintains the view by
    full refresh (exact whatever the function is)."""
    additional = tuple(apply_catalog_classification(a, dialect, classify_calls) for a in spec.additional_views)
    if additional != spec.additional_views:
        spec = replace(spec, additional_views=additional)
    spec = replace(spec, functions_classified=True)
    calls = unclassified_calls(spec, dialect)
    if not calls:
        return spec
    classes = classify_calls(calls)
    kinds_by_name: Dict[str, Set[str]] = {}
    for c, k in classes.items():
        kinds_by_name.setdefault(c.name, set()).add(k.kind)
    for c, k in list(classes.items()):
        if AGGREGATE in kinds_by_name[c.name] and kinds_by_name[c.name] - {AGGREGATE}:
            classes[c] = FunctionClass(UNCLASSIFIABLE, reason="calls of that name resolve to both an aggregate and another function")
    unclassifiable = sorted({(c.name, k.reason) for c, k in classes.items() if k.kind == UNCLASSIFIABLE})
    if unclassifiable:
        merged_u = dict(spec.unclassified_functions)
        merged_u.update(dict(unclassifiable))
        spec = replace(spec, unclassified_functions=tuple(sorted(merged_u.items())))
    unknown = [(c, k) for c, k in classes.items() if k.kind == UNKNOWN]
    if unknown:
        listed = "; ".join(f"{c.name}/{c.arity}: {k.reason}" for c, k in unknown)
        raise UnsupportedMaterializedViewError(
            f"View {spec.view_name!r}: cannot tell whether {', '.join(sorted({c.name for c, _ in unknown}))} "
            f"is an aggregate or a scalar function ({listed}). An aggregate and a scalar call give "
            f"different results, so matview does not guess. Make the function visible in the engine's "
            f"catalog to this connection (or rename the overload) and register again."
        )
    aggs: Dict[str, Optional[str]] = {}
    scalar_types: Dict[str, str] = dict(spec.native_scalar_types)
    for c, k in classes.items():
        if k.kind == AGGREGATE:
            aggs[c.name] = k.return_type
        elif k.return_type:
            scalar_types[f"{c.name}/{c.arity}"] = k.return_type
    if scalar_types != dict(spec.native_scalar_types):
        spec = replace(spec, native_scalar_types=tuple(sorted(scalar_types.items())))
    if not aggs:
        return spec
    merged = dict(spec.native_aggregates)
    merged.update(aggs)
    return mark_native_aggregates(replace(spec, native_aggregates=tuple(sorted(merged.items()))), dialect)


def query_has_unmodelled_call(spec: ViewSpec, dialect: Dialect) -> bool:
    """True when any expression in the view query (including CTEs, derived
    tables, or set-op branches) calls a function sqlglot does not model."""
    node = _parse(spec.raw_select_sql, dialect)
    return node is not None and node.find(sqlglot_exp.Anonymous) is not None


# ------------------------------------------------------- set-returning calls
# IMMUTABLE ``pg_catalog`` functions with ``proretset`` on PostgreSQL 15, 18 and 19
# (the STABLE/VOLATILE ones are refused for that reason by
# ``enforce_pg_function_volatility``). The engine catalog is authoritative
# (``catalog_set_returning_functions``); this list serves offline generation,
# and ``test_pg_select_list_srf`` checks it against the live catalog.
PG_SET_RETURNING_BUILTINS = frozenset({
    "generate_series", "generate_subscripts", "json_array_elements", "json_array_elements_text",
    "json_each", "json_each_text", "json_object_keys", "jsonb_array_elements",
    "jsonb_array_elements_text", "jsonb_each", "jsonb_each_text", "jsonb_object_keys",
    "jsonb_path_query", "multirange_minus_multi", "pg_snapshot_xip", "range_minus_multi",
    "regexp_matches", "regexp_split_to_table",
    "string_to_table", "ts_parse", "ts_token_type", "txid_snapshot_xip", "unnest",
})
# What sqlglot models a PostgreSQL select-list ``unnest`` / ``generate_series`` as
# (in ``FROM`` it builds ``Unnest`` / ``GenerateSeries`` table nodes instead).
_MODELLED_SET_RETURNING = (sqlglot_exp.Explode, sqlglot_exp.ExplodingGenerateSeries)


def _in_from_position(node: sqlglot_exp.Expr) -> bool:
    """Whether ``node`` is a table expression of the nearest enclosing
    ``FROM`` / ``JOIN`` / ``LATERAL`` (a table function, which is not a
    select-list call) rather than part of a projection, ``GROUP BY``, ``ORDER
    BY`` or any other scalar position of a SELECT."""
    ancestor = node.parent
    while ancestor is not None:
        if isinstance(ancestor, sqlglot_exp.Select):
            return False
        if isinstance(ancestor, (sqlglot_exp.From, sqlglot_exp.Join, sqlglot_exp.Lateral, sqlglot_exp.Table)):
            return True
        ancestor = ancestor.parent
    return False


def _scalar_position_calls(root: sqlglot_exp.Expr) -> List[sqlglot_exp.Expr]:
    return [
        f
        for f in root.find_all(sqlglot_exp.Anonymous, *_MODELLED_SET_RETURNING)
        if not _in_from_position(f)
    ]


@lru_cache(maxsize=256)
def _static_set_returning(sql: str) -> Tuple[str, ...]:
    root = _parse(sql, Dialect.POSTGRES)
    if root is None:
        return ()
    names: Set[str] = set()
    for f in _scalar_position_calls(root):
        if isinstance(f, sqlglot_exp.Anonymous):
            call = _call_of(f)
            if call.schema in (None, "pg_catalog") and call.name.lower() in PG_SET_RETURNING_BUILTINS:
                names.add(call.name)
        else:
            names.add("GENERATE_SERIES" if isinstance(f, sqlglot_exp.ExplodingGenerateSeries) else "UNNEST")
    return tuple(sorted(names))


def set_returning_functions(spec: ViewSpec, dialect: Dialect) -> Tuple[str, ...]:
    """Upper-case names of the set-returning functions the view calls outside
    ``FROM`` (select lists of any nesting level, ``GROUP BY``, ``ORDER BY``,
    CTEs, subqueries, set-operation branches): the PostgreSQL built-ins and
    user functions the catalog marks ``proretset``. A call in ``FROM`` is a
    table function and is not reported here. Only PostgreSQL has them."""
    if dialect != Dialect.POSTGRES:
        return ()
    return tuple(sorted(set(_static_set_returning(spec.raw_select_sql)) | set(spec.catalog_set_returning)))


def catalog_set_returning_functions(conn: Any, spec: ViewSpec) -> Tuple[str, ...]:
    """Names of the calls of ``spec`` (select lists of any nesting level) that
    ``pg_proc`` marks ``proretset`` and the static list does not know: user
    functions, and a function a user schema shadows."""
    root = _parse(spec.raw_select_sql, Dialect.POSTGRES)
    if root is None:
        return ()
    known = set(_static_set_returning(spec.raw_select_sql))
    calls = sorted(
        {
            call
            for f in _scalar_position_calls(root)
            if isinstance(f, sqlglot_exp.Anonymous)
            for call in [_call_of(f)]
            if call.name not in known
            and call.name not in _ROW_VALUE_CONSTRUCTORS
            and call.name not in POSTGRES_PLANNER_REFUSED_NAMES
            and call.name not in known_aggregate_names("postgres")
            and call.name not in _FN_TO_AGG_ENUM
            and call.name not in _STATISTICAL_ALIAS_NAMES
            and call.name != "COUNT"
        },
        key=lambda c: (c.schema or "", c.name, c.arity),
    )
    if not calls:
        return ()
    classes = _classify_postgres(conn, calls)
    return tuple(sorted({c.name for c, k in classes.items() if k.kind == SET_RETURNING}))


def _modelled_func_head_name(f: sqlglot_exp.Func, sg_d: str) -> Optional[str]:
    toks = _tokenize_sql(f.sql(dialect=sg_d), read=sg_d)
    if not toks:
        return None
    if len(toks) == 1 or toks[1].token_type == SQLGlotTokenType.L_PAREN:
        t0 = toks[0].text
        if t0.isidentifier() and t0.isascii():
            return t0.upper()
    return None


def _modelled_function_names(spec: ViewSpec, dialect: Dialect) -> Set[str]:
    """Names of the functions sqlglot models (Func nodes other than
    Anonymous) in the select list and HAVING, as the dialect spells them."""
    exprs = [it.raw_expr for it in spec.select_items]
    if spec.having_clause:
        exprs.append(spec.having_clause)
    sg_d = _sqlglot_dialect(dialect)
    out: Set[str] = set()
    for raw in exprs:
        node = _parse(raw, dialect)
        if node is None:
            continue
        for f in node.find_all(sqlglot_exp.Func):
            if isinstance(f, sqlglot_exp.Anonymous):
                continue
            head = _modelled_func_head_name(f, sg_d)
            if head:
                out.add(head)
            key = getattr(f, "key", "")
            if key:
                out.add(str(key).upper())
    return out


_PG_CATALOG_TYPE_AWARE_STABLE_EXEMPT = frozenset({
    "PG_TYPEOF",
    "CONCAT",
    "CONCAT_WS",
    "FORMAT",
    "TO_JSON",
    "TO_JSONB",
    "JSON_BUILD_OBJECT",
    "JSONB_BUILD_OBJECT",
    "JSON_BUILD_ARRAY",
    "JSONB_BUILD_ARRAY",
    "ROW_TO_JSON",
    "ARRAY_TO_JSON",
})

def _all_pg_function_calls(spec: ViewSpec) -> List[FunctionCall]:
    """Collect every unmodelled (Anonymous) function call across the entire
    PostgreSQL view query (SELECT, WHERE, JOIN ON, GROUP BY, HAVING, ORDER BY,
    WINDOW, CTEs, subqueries, and set operations)."""
    node = _parse(spec.raw_select_sql, Dialect.POSTGRES)
    if node is None:
        return []
    seen: Set[FunctionCall] = set()
    out: List[FunctionCall] = []
    for anon in node.find_all(sqlglot_exp.Anonymous):
        call = _call_of(anon)
        name = call.name
        if (
            not name
            or name in _ROW_VALUE_CONSTRUCTORS
            or name in POSTGRES_PLANNER_REFUSED_NAMES
            or name in known_aggregate_names("postgres")
            or name in _FN_TO_AGG_ENUM
            or name in _STATISTICAL_ALIAS_NAMES
            or name == "COUNT"
        ):
            continue
        if call not in seen:
            seen.add(call)
            out.append(call)
    return out


def _all_pg_modelled_function_names(spec: ViewSpec) -> Set[str]:
    """Names of sqlglot-modelled functions across the ENTIRE PostgreSQL query
    (SELECT, WHERE, JOIN ON, GROUP BY, HAVING, ORDER BY, CTEs, subqueries)."""
    node = _parse(spec.raw_select_sql, Dialect.POSTGRES)
    if node is None:
        return _modelled_function_names(spec, Dialect.POSTGRES)
    out: Set[str] = set()
    for f in node.find_all(sqlglot_exp.Func):
        if isinstance(f, sqlglot_exp.Anonymous):
            continue
        head = _modelled_func_head_name(f, "postgres")
        if head:
            out.add(head)
        key = getattr(f, "key", "")
        if key:
            out.add(str(key).upper())
    return out


def enforce_pg_function_volatility(conn: Any, spec: ViewSpec) -> None:
    """Refuse PostgreSQL views calling STABLE or VOLATILE scalar functions
    according to ``pg_catalog.pg_proc.provolatile``.

    Polymorphic ``pg_catalog`` formatting/JSON wrappers (``concat``,
    ``to_jsonb``, etc.) and ``pg_typeof`` are handled type-accurately by the
    dialect's static AST validator so immutable argument types (such as
    ``CONCAT(text_col, 'x')``) remain accepted while session-dependent
    arguments (such as ``CONCAT(ts, '')`` or ``to_jsonb(ts)``) are refused.
    User-defined functions outside ``pg_catalog`` (including any shadowing
    a ``pg_catalog`` name) and all other ``pg_catalog`` functions whose
    matching overloads are all STABLE or VOLATILE are refused here.
    """
    for extra in spec.additional_views:
        enforce_pg_function_volatility(conn, extra)

    calls = _all_pg_function_calls(spec)
    modelled_names = {
        n for n in _all_pg_modelled_function_names(spec)
        if n not in POSTGRES_PLANNER_REFUSED_NAMES
        and n not in known_aggregate_names("postgres")
        and n not in _FN_TO_AGG_ENUM
        and n not in _STATISTICAL_ALIAS_NAMES
        and n != "COUNT"
    }
    if not calls and not modelled_names:
        return

    all_names = sorted({c.name for c in calls} | modelled_names)
    rows = _pg_proc_rows(
        conn,
        "SELECT upper(p.proname), p.prokind, p.pronargs, p.provariadic <> 0, "
        "p.pronargdefaults, n.nspname, pg_catalog.pg_function_is_visible(p.oid), "
        "p.provolatile "
        "FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
        "WHERE upper(p.proname) = ANY(%s)",
        all_names,
    )

    def _matches_call(r: Tuple[Any, ...], call: FunctionCall) -> bool:
        if r[0] != call.name or r[1] != "f":
            return False
        if call.schema is not None:
            if r[5] != call.schema and str(r[5]).lower() != call.schema.lower():
                return False
        elif not r[6]:
            return False
        required = int(r[2]) - int(r[4])
        return required <= call.arity <= int(r[2]) or (bool(r[3]) and call.arity >= int(r[2]) - 1)

    for call in calls:
        cands = [r for r in rows if _matches_call(r, call)]
        if not cands:
            continue
        user_cands = [r for r in cands if str(r[5]) != "pg_catalog"]
        if user_cands:
            # Any visible/qualified user-defined function overload that is
            # STABLE or VOLATILE cannot safely be frozen (even if pg_catalog
            # has an IMMUTABLE overload of the same name and arity).
            non_imm_user = {str(r[7]) for r in user_cands if str(r[7]) != "i"}
            if non_imm_user:
                vol_label = (
                    "VOLATILE" if non_imm_user == {"v"}
                    else ("STABLE" if non_imm_user == {"s"} else "STABLE/VOLATILE")
                )
                qual = f"{call.schema}.{call.name}" if call.schema else call.name
                raise UnsupportedMaterializedViewError(
                    f"View {spec.view_name!r}: PostgreSQL function {qual}/{call.arity} is {vol_label} "
                    f"(not IMMUTABLE); its result may depend on session settings or execution state and "
                    f"cannot be frozen in a materialized view."
                )
        vols = {str(r[7]) for r in cands}
        if "i" in vols:
            continue
        schemas = {str(r[5]) for r in cands}
        if schemas == {"pg_catalog"} and call.name in _PG_CATALOG_TYPE_AWARE_STABLE_EXEMPT:
            continue
        vol_label = "VOLATILE" if vols == {"v"} else ("STABLE" if vols == {"s"} else "STABLE/VOLATILE")
        qual = f"{call.schema}.{call.name}" if call.schema else call.name
        raise UnsupportedMaterializedViewError(
            f"View {spec.view_name!r}: PostgreSQL function {qual}/{call.arity} is {vol_label} "
            f"(not IMMUTABLE); its result may depend on session settings or execution state and "
            f"cannot be frozen in a materialized view."
        )

    # Also catch user-defined STABLE/VOLATILE functions outside pg_catalog that
    # shadow any sqlglot-modelled built-in name (e.g. VOLATILE public.lower() or
    # public.concat()) anywhere in the query.
    for name in sorted(modelled_names):
        user_cands = [
            r for r in rows
            if r[0] == name and r[1] == "f" and str(r[5]) != "pg_catalog" and bool(r[6])
        ]
        if not user_cands:
            continue
        non_imm = {str(r[7]) for r in user_cands if str(r[7]) != "i"}
        if non_imm:
            vol_label = "VOLATILE" if non_imm == {"v"} else ("STABLE" if non_imm == {"s"} else "STABLE/VOLATILE")
            raise UnsupportedMaterializedViewError(
                f"View {spec.view_name!r}: user-defined PostgreSQL function {name} is {vol_label} "
                f"(not IMMUTABLE); its result may depend on session settings or execution state and "
                f"cannot be frozen in a materialized view."
            )


# ------------------------------------------------- SQLite determinism (engine flags)
# SQLITE_DETERMINISTIC in the ``flags`` column of ``PRAGMA function_list``: the engine's own statement that a
# scalar function's result depends on its arguments alone (``deterministic=True`` of an application function;
# every built-in that is pure). Built-in and loaded-extension functions are classified by the engine, never by a
# list of ours. Aggregates and window functions carry no such flag (their result is a function of a group).
SQLITE_DETERMINISTIC = 0x800
_SQLITE_FUNCTION_LIST_FLAGS_COLUMN = 5


class _SQLiteNamedCalls(_SQLiteDialect):
    """SQLite whose every ``name(...)`` stays an ``Anonymous`` call spelled and counted as written (only CAST,
    which SQLite has as syntax, is modelled): SQLite resolves a call by that spelling and argument count, not
    by what sqlglot models it as."""

    class Parser(_SQLiteDialect.Parser):
        FUNCTIONS = {}
        FUNCTION_PARSERS = {k: v for k, v in _SQLiteDialect.Parser.FUNCTION_PARSERS.items() if k == "CAST"}


# Operators SQLite evaluates by calling the application-overridable function of that name
# (https://sqlite.org/lang_expr.html: "X LIKE Y" is like(Y,X), "X LIKE Y ESCAPE Z" is like(Y,X,Z), likewise
# GLOB, REGEXP, MATCH; ``->`` and ``->>``), with the argument count they pass.
_SQLITE_OPERATOR_CALLS: Dict[type, str] = {
    sqlglot_exp.Like: "LIKE",
    sqlglot_exp.Glob: "GLOB",
    sqlglot_exp.RegexpLike: "REGEXP",
    sqlglot_exp.Match: "MATCH",
    sqlglot_exp.JSONExtract: "->",
    sqlglot_exp.JSONExtractScalar: "->>",
}


def _sqlite_calls(spec: ViewSpec) -> List[Tuple[str, str, int]]:
    """(call as written, UPPER name, argument count) of every function call of the query, operators that
    SQLite runs as calls included, in reading order: select list, WHERE, ON, GROUP BY, HAVING, ORDER BY, CTEs,
    subqueries, set operations."""
    root = _parse(spec.raw_select_sql, _SQLiteNamedCalls)
    if root is None:
        return []
    out: List[Tuple[str, str, int]] = []
    for node in root.walk():
        if isinstance(node, sqlglot_exp.Anonymous):
            written = f"{node.name}({', '.join(arg.sql(dialect='sqlite') for arg in node.expressions)})"
            out.append((written, str(node.name).upper(), len(node.expressions)))
        elif type(node) in _SQLITE_OPERATOR_CALLS:
            arity = 3 if isinstance(node.parent, sqlglot_exp.Escape) else 2
            out.append((node.sql(dialect="sqlite"), _SQLITE_OPERATOR_CALLS[type(node)], arity))
    return out


def _sqlite_function_list(conn: Any) -> Tuple[List[Tuple[Any, ...]], str]:
    """``PRAGMA function_list`` with its ``flags`` column, and why it is unusable ('' when it is usable)."""
    try:
        rows = _rows(conn, "PRAGMA function_list")
    except Exception as exc:  # compiled out (SQLITE_OMIT_INTROSPECTION_PRAGMAS) or a driver without it
        return [], str(exc).strip()
    if not rows:
        return [], "it returned no functions"
    if any(len(r) <= _SQLITE_FUNCTION_LIST_FLAGS_COLUMN for r in rows):
        return [], "it has no flags column"
    return rows, ""


def _sqlite_resolved_calls(conn: Any, spec: ViewSpec) -> List[Tuple[str, str, List[Tuple[Any, ...]]]]:
    """(call as written, UPPER name, the ``PRAGMA function_list`` rows SQLite would run for it) of every call
    of ``spec``'s query that resolves to a function.

    Fails closed (``UnsupportedMaterializedViewError``): with a call to judge and no usable function list,
    nothing says whether the call, or an application function shadowing it (any built-in, an aggregate
    included, can be), is deterministic."""
    calls = _sqlite_calls(spec)
    if not calls:
        return []
    rows, problem = _sqlite_function_list(conn)
    if problem:
        raise UnsupportedMaterializedViewError(
            f"View {spec.view_name!r}: PRAGMA function_list is unavailable ({problem}), so matview cannot tell "
            f"whether the function calls of this view are deterministic (an application function registered "
            f"without deterministic=True, or one shadowing a built-in, returns another value at every read of the "
            f"live view). Use a SQLite build and driver that offer PRAGMA function_list, or write the view without "
            f"function calls (CAST, CASE and the arithmetic and comparison operators are no calls; LIKE, GLOB, "
            f"REGEXP, MATCH, -> and ->> are)."
        )
    return [(text, name, _resolve_sqlite_function(rows, name, arity)) for text, name, arity in calls]


def sqlite_nondeterministic_calls(conn: Any, spec: ViewSpec) -> Tuple[Tuple[str, str], ...]:
    """(call, UPPER name) of every call in ``spec``'s query the engine does not report as deterministic: the
    function SQLite would run for it is a scalar whose ``PRAGMA function_list`` flags lack SQLITE_DETERMINISTIC
    (an application function registered without ``deterministic=True``, a loaded extension's ``uuid4()`` or
    ``time_now()``, ``random()``, ``sqlite_version()``, ...). The live view runs such a call again at every
    read, so no stored value equals it."""
    found: List[Tuple[str, str]] = []
    for text, name, resolved in _sqlite_resolved_calls(conn, spec):
        scalars = [r for r in resolved if str(r[2]) == "s"]
        if any(not int(r[_SQLITE_FUNCTION_LIST_FLAGS_COLUMN]) & SQLITE_DETERMINISTIC for r in scalars):
            found.append((text, name))
    return tuple(dict.fromkeys(found))


# ``PRAGMA function_list`` type column -> the kind of an application function.
_SQLITE_FUNCTION_KINDS = {"s": "scalar", "a": "aggregate", "w": "window"}


def sqlite_application_functions(conn: Any, spec: ViewSpec) -> Tuple[Tuple[str, str], ...]:
    """(lower-case name, kind: ``scalar``, ``aggregate`` or ``window``) of the functions ``spec``'s query calls
    that are not built into SQLite (registered by the connection: an application function or a loaded
    extension; ``PRAGMA function_list`` does not say which). Every connection that writes a source table runs
    them inside the maintenance triggers, so each must define them."""
    return tuple(sorted({
        (name.lower(), _SQLITE_FUNCTION_KINDS.get(str(r[2]), str(r[2])))
        for _, name, resolved in _sqlite_resolved_calls(conn, spec)
        for r in resolved
        if int(r[1]) == 0
    }))


def with_sqlite_function_classes(conn: Any, spec: ViewSpec) -> ViewSpec:
    """``spec`` with ``nondeterministic_calls`` and ``application_functions`` recorded. (An additional view of a
    script is a spec of its own that registration classifies in turn.)"""
    nondeterministic = sqlite_nondeterministic_calls(conn, spec)
    application = sqlite_application_functions(conn, spec)
    if not (nondeterministic or application):
        return spec
    return replace(spec, nondeterministic_calls=nondeterministic, application_functions=application)


def sqlite_builtin_functions(conn: Any) -> Optional[Tuple[str, ...]]:
    """UPPER names of the SQLite built-in functions of ``conn`` that no application-defined function of any kind
    replaces, from ``PRAGMA function_list`` (``builtin`` 1 and 0). None when the catalog cannot be read."""
    try:
        rows = _rows(conn, "PRAGMA function_list")
    except Exception:
        return None
    builtin = {str(r[0]).upper() for r in rows if int(r[1]) == 1}
    application = {str(r[0]).upper() for r in rows if int(r[1]) == 0}
    return tuple(sorted(builtin - application))


def with_sqlite_builtin_functions(conn: Any, spec: ViewSpec) -> ViewSpec:
    """``spec`` with ``sqlite_builtin_functions`` recorded from ``conn``."""
    return replace(spec, sqlite_builtin_functions=sqlite_builtin_functions(conn))


def overridden_modelled_functions(conn: Any, spec: ViewSpec, dialect: Dialect) -> List[Tuple[str, str]]:
    """Built-in functions that sqlglot models (min, max, abs, lower, md5, ...)
    for which the engine also has a user-defined function of the same name
    that an unqualified call can reach: the algebraic rules assume the
    built-in, so the view needs the full refresh. PostgreSQL: visible
    functions outside pg_catalog (overloads are chosen by argument type);
    SQLite: application-defined functions (PRAGMA function_list lists both).
    MySQL/MariaDB built-ins cannot be shadowed by unqualified calls."""
    names = _modelled_function_names(spec, dialect)
    if not names or dialect == Dialect.MYSQL:
        return []
    if dialect == Dialect.POSTGRES:
        # Fails closed: without pg_proc a shadowing user function is invisible.
        rows = _pg_proc_rows(
            conn,
            "SELECT DISTINCT upper(p.proname) FROM pg_catalog.pg_proc p "
            "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
            "WHERE upper(p.proname) = ANY(%s) AND n.nspname <> 'pg_catalog' "
            "AND pg_catalog.pg_function_is_visible(p.oid)",
            sorted(names),
        )
        overridden = {str(r[0]) for r in rows}
    else:
        try:
            rows = _rows(conn, "PRAGMA function_list")
        except Exception:
            return []  # no readable catalog: unmodelled calls are unclassifiable anyway
        builtin = {str(r[0]).upper() for r in rows if int(r[1]) == 1}
        overridden = {str(r[0]).upper() for r in rows if int(r[1]) == 0} & builtin & names
    return [(n, "a user-defined function of that name can shadow the built-in") for n in sorted(overridden)]

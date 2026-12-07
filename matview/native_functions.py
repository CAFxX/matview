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

import hashlib
import uuid
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp

from .aggregate_semantics import known_aggregate_names
from .engines import Dialect, UnsupportedMaterializedViewError, _sqlglot_dialect
from .builtin_functions import MYSQL_BUILTIN_SCALAR_FUNCTIONS
from .connectivity import dbapi_transaction_state
from .logical_ir import SelectItem, ViewSpec
from .sql_frontend import _FN_TO_AGG_ENUM, _STATISTICAL_ALIAS_NAMES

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
    # Everything the engine's catalog says that decides the type of a call's
    # result (MySQL/MariaDB: declared type, length, precision, scale, character
    # set, collation, signedness); "" where there is none to read.
    type_signature: str = ""


def _parse(sql: str, dialect: Dialect) -> Optional[sqlglot_exp.Expr]:
    try:
        return sqlglot.parse_one(sql, read=_sqlglot_dialect(dialect))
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


# Clauses of a SELECT whose expressions never decide the type of an output
# column or of anything stored for the view: rows are filtered or ordered by
# them, nothing is returned or kept of them. (Not HAVING: an aggregate there is
# kept per group, typed by what it aggregates.)
_TYPE_INERT_CLAUSES = frozenset({"where", "qualify", "order"})


def has_fixed_result_type(node: sqlglot_exp.Expr) -> bool:
    """True when ``node`` is read by COUNT or EXISTS (at any depth below it):
    their result has one type, and no aggregate can be nested in them, whatever
    the expression reads."""
    return node.find_ancestor(sqlglot_exp.Count, sqlglot_exp.Exists) is not None


def reaches_output_type(node: sqlglot_exp.Expr) -> bool:
    """False when the value of ``node`` cannot decide the type (or the
    collation) of an output column of the query it is written in: it is in the
    WHERE, QUALIFY, ORDER BY or a JOIN ... ON of some SELECT (however deep a
    subquery it sits in) or read by COUNT / EXISTS (has_fixed_result_type).
    Conservative: anything else (the select list, GROUP BY, a window's
    clauses, a set operation's ORDER BY ...) reaches it, where a call is
    written does not say which column reads it once a derived table, CTE or
    plain view is flattened."""
    if has_fixed_result_type(node):
        return False
    child = node
    while child.parent is not None:
        parent = child.parent
        if isinstance(parent, sqlglot_exp.Select) and child.arg_key in _TYPE_INERT_CLAUSES:
            return False
        if isinstance(parent, sqlglot_exp.Join) and child.arg_key == "on":
            return False
        child = parent
    return True


def unclassified_calls(spec: ViewSpec, dialect: Dialect) -> List[FunctionCall]:
    """Calls in the select list and HAVING that sqlglot does not model and
    that are not known built-in aggregates (outside window functions)."""
    exprs = [it.raw_expr for it in spec.select_items]
    if spec.having_clause:
        exprs.append(spec.having_clause)
    return _unmodelled_calls([_parse(raw, dialect) for raw in exprs], dialect, windowed=False)


def query_calls(spec: ViewSpec, dialect: Dialect) -> List[FunctionCall]:
    """Every call the engine resolves in the view's whole query (CTEs, derived
    tables and the plain views inlined into them, subqueries, set-operation
    arms, window functions) that sqlglot does not model and that is not a
    known built-in, wherever it is written but where it cannot reach the type
    of an output column (reaches_output_type). The types such a call returns
    type the columns that read it."""
    sqls = [spec.raw_select_sql, *(a.raw_select_sql for a in spec.additional_views)]
    return _unmodelled_calls([_parse(sql, dialect) for sql in sqls], dialect, windowed=True, typing_only=True)


def _unmodelled_calls(
    nodes: Sequence[Optional[sqlglot_exp.Expr]], dialect: Dialect, *, windowed: bool, typing_only: bool = False
) -> List[FunctionCall]:
    seen: Set[FunctionCall] = set()
    out: List[FunctionCall] = []
    for node in nodes:
        if node is None:
            continue
        for anon in node.find_all(sqlglot_exp.Anonymous):
            if not windowed and anon.find_ancestor(sqlglot_exp.Window) is not None:
                continue
            if has_fixed_result_type(anon) or (typing_only and not reaches_output_type(anon)):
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


def _pg_proc_rows(conn: Any, sql: str, names: Sequence[str]) -> List[Tuple[Any, ...]]:
    """Read ``pg_catalog.pg_proc`` for ``names``; refuse the view if that read fails.

    Without the catalog matview can tell neither whether a call is an
    aggregate nor whether it is STABLE/VOLATILE, and maintenance (full refresh
    included) equals the live view only for IMMUTABLE calls, so the view is
    refused explicitly (fail closed) rather than guessed (_pg_catalog_read).
    """
    try:
        return _pg_catalog_read(conn, sql, (list(names),))
    except Exception as exc:
        raise UnsupportedMaterializedViewError(
            f"cannot read pg_catalog.pg_proc for {', '.join(names)} ({str(exc).strip()}): without it "
            f"matview cannot tell whether these calls are aggregates or scalar functions, nor whether "
            f"they are IMMUTABLE, so it cannot guarantee that the materialized view equals the view. "
            f"Grant SELECT on pg_catalog.pg_proc to this role and register again."
        ) from exc


def _pg_catalog_read(conn: Any, sql: str, params: Sequence[Any] = ()) -> List[Tuple[Any, ...]]:
    """Rows of a PostgreSQL catalog query; a failure is re-raised with the
    connection's transaction as it was. A failed SELECT aborts the caller's
    PostgreSQL transaction, so inside one the read runs in a savepoint that is
    rolled back before the error propagates; autocommit connections roll the
    failed statement back themselves, and on an idle connection the read
    opens (and the failure aborts) only a transaction of its own. The
    server's report decides, not the driver's: psycopg2 believes it is still
    in the transaction a ``COMMIT`` statement ended, where a SAVEPOINT would
    fail outside a transaction block."""
    savepoint = f"__mv_pg_catalog_{uuid.uuid4().hex[:12]}"
    use_savepoint = not bool(getattr(conn, "autocommit", False)) and dbapi_transaction_state(conn) is not False
    cur = conn.cursor()
    try:
        if use_savepoint:
            cur.execute(f"SAVEPOINT {savepoint}")
        try:
            cur.execute(sql, tuple(params)) if params else cur.execute(sql)
            rows = [tuple(r) for r in cur.fetchall()]
        except Exception:
            if use_savepoint:
                cur.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                cur.execute(f"RELEASE SAVEPOINT {savepoint}")
            raise
        if use_savepoint:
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


def _classify_sqlite(conn: Any, calls: Sequence[FunctionCall]) -> Dict[FunctionCall, FunctionClass]:
    try:
        rows = _rows(conn, "PRAGMA function_list")
    except Exception as e:  # compiled out (SQLITE_OMIT_INTROSPECTION_PRAGMAS) or a driver without it
        return {c: FunctionClass(UNCLASSIFIABLE, reason=f"PRAGMA function_list is unavailable ({e})") for c in calls}
    if not rows:
        return {c: FunctionClass(UNCLASSIFIABLE, reason="PRAGMA function_list returned no functions") for c in calls}
    out: Dict[FunctionCall, FunctionClass] = {}
    for call in calls:
        cands = [r for r in rows if str(r[0]).upper() == call.name and (int(r[4]) == call.arity or int(r[4]) < 0)]
        # SQLite searches application-defined functions before built-ins
        # (a variadic application hex() wins over the built-in hex/1), and
        # prefers the exact arity within the chosen set.
        user = [r for r in cands if int(r[1]) == 0]
        if user:
            cands = user
        exact = [r for r in cands if int(r[4]) == call.arity]
        if exact:
            cands = exact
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
    # information_schema.ROUTINES is what every user with EXECUTE can read and
    # says everything about the declared result type (incl. character set and
    # collation); MariaDB alone has the aggregate flag, in mysql.proc, which
    # only an administrator reads.
    routines = _try(
        "information_schema.ROUTINES",
        "SELECT UPPER(ROUTINE_NAME), DTD_IDENTIFIER, ROUTINE_SCHEMA, ROUTINE_SCHEMA = DATABASE(), "
        "DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, NUMERIC_PRECISION, NUMERIC_SCALE, DATETIME_PRECISION, "
        f"CHARACTER_SET_NAME, COLLATION_NAME FROM information_schema.ROUTINES WHERE ROUTINE_TYPE = 'FUNCTION' AND UPPER(ROUTINE_NAME) IN ({ph})",
    )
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
        stored = [(r[0], "NONE", r[1], r[2], r[3]) for r in routines]

    def _text(x: Any) -> str:
        return bytes(x).decode("utf-8", "replace") if isinstance(x, (bytes, bytearray)) else str(x)

    def _db_match(db: Any, in_current: Any, call: FunctionCall) -> bool:
        return _text(db).lower() == call.schema.lower() if call.schema is not None else bool(in_current)

    out: Dict[FunctionCall, FunctionClass] = {}
    for call in calls:
        u = [r for r in udfs if r[0] == call.name] if call.schema is None else []
        s = [r for r in stored if r[0] == call.name and _db_match(r[3], r[4], call)]
        r = [r for r in routines if r[0] == call.name and _db_match(r[2], r[3], call)]
        sig = "|".join(_text(x) for x in r[0][1:2] + r[0][4:]) if r else ""
        if u:
            is_agg = str(u[0][1]).lower() == "aggregate"
            out[call] = FunctionClass(AGGREGATE if is_agg else SCALAR, type_signature=f"udf:{_text(u[0][2])}")
        elif s:
            agg_flag = s[0][1]
            if isinstance(agg_flag, (bytes, bytearray)):
                agg_flag = bytes(agg_flag).decode("utf-8", "replace")
            is_agg = str(agg_flag).upper() == "GROUP"
            ret = s[0][2]
            if isinstance(ret, (bytes, bytearray)):  # MariaDB mysql.proc.returns is a BLOB
                ret = bytes(ret).decode("utf-8", "replace")
            out[call] = FunctionClass(AGGREGATE if is_agg else SCALAR, str(ret).upper() if ret else None, type_signature=sig)
        elif unreadable:
            out[call] = FunctionClass(
                UNCLASSIFIABLE, reason="this connection cannot read " + " and ".join(unreadable), type_signature=sig
            )
        else:
            # Not a user-defined function: a built-in, and every built-in
            # aggregate of MySQL/MariaDB is modelled (known_aggregate_names).
            out[call] = FunctionClass(SCALAR)
    return out


def types_hidden_from_connection(conn: Any, dialect: Dialect, is_mariadb: bool, spec: ViewSpec) -> bool:
    """True when the engine shows this connection too little of a function
    that types ``spec``'s columns to tell whether those types changed
    (PostgreSQL: the server will not type the query; MySQL/MariaDB: an
    unreadable function catalog, or a function it does not show to a
    connection that may not see them all)."""
    specs = (spec, *spec.additional_views)
    if dialect == Dialect.POSTGRES:
        return any(
            items_typed_by_calls(s, dialect) and prepared_result_types(conn, s.raw_select_sql) is None for s in specs
        )
    if dialect != Dialect.MYSQL:
        return False
    calls = list(dict.fromkeys(c for s in specs for c in (*unclassified_calls(s, dialect), *query_calls(s, dialect))))
    classes = classify(conn, dialect, is_mariadb, calls).values()
    if any(k.kind == UNCLASSIFIABLE for k in classes):
        return True
    return any(not k.type_signature for k in classes) and not _mysql_sees_every_function(conn, is_mariadb)


def _mysql_sees_every_function(conn: Any, is_mariadb: bool) -> bool:
    """Whether a function this connection's catalogs do not show does not
    exist: MariaDB, ``mysql.proc`` is readable; MySQL, the account holds
    global SELECT or SHOW_ROUTINE (a privilege held through a role is not
    seen: False)."""
    sql = (
        "SELECT 1 FROM mysql.proc LIMIT 1"
        if is_mariadb
        else "SELECT 1 FROM information_schema.USER_PRIVILEGES WHERE PRIVILEGE_TYPE IN ('SELECT', 'SHOW_ROUTINE') "
        "AND GRANTEE = CONCAT(QUOTE(SUBSTRING_INDEX(CURRENT_USER(), '@', 1)), '@', "
        "QUOTE(SUBSTRING_INDEX(CURRENT_USER(), '@', -1))) LIMIT 1"
    )
    try:
        rows = _rows(conn, sql)
    except Exception:
        return False
    return is_mariadb or bool(rows)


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
    # Calls elsewhere in the query (a CTE, a derived table, a plain view
    # inlined into one, a subquery) type the columns that read them once the
    # planner flattens them into the select list: their declared return types
    # are read with the select list's, and only scalar types are taken from
    # them (an aggregate there is still routed by its position).
    nested = [c for c in query_calls(spec, dialect) if c not in calls]
    if not calls and not nested:
        return spec
    every = classify_calls([*calls, *nested])
    classes = {c: every[c] for c in calls}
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
    for c in nested:
        nested_type = every[c].return_type
        if every[c].kind == SCALAR and nested_type:
            scalar_types.setdefault(f"{c.name}/{c.arity}", nested_type)
    if scalar_types != dict(spec.native_scalar_types):
        spec = replace(spec, native_scalar_types=tuple(sorted(scalar_types.items())))
    if not aggs:
        return spec
    merged = dict(spec.native_aggregates)
    merged.update(aggs)
    return mark_native_aggregates(replace(spec, native_aggregates=tuple(sorted(merged.items()))), dialect)


def native_aggregate_names(spec: ViewSpec) -> frozenset[str]:
    return frozenset(n for n, _ in spec.native_aggregates)


def items_with_unmodelled_calls(spec: ViewSpec, dialect: Dialect) -> List[SelectItem]:
    """Select items calling a function sqlglot does not model (windows included)."""
    out: List[SelectItem] = []
    for it in spec.select_items:
        node = _parse(it.raw_expr, dialect)
        if node is not None and node.find(sqlglot_exp.Anonymous) is not None:
            out.append(it)
    return out


def items_typed_by_calls(spec: ViewSpec, dialect: Dialect) -> List[SelectItem]:
    """The select items whose type a call the static model cannot type may
    decide: a call sqlglot does not model, or one of a modelled built-in's name
    that the engine resolves to a user function (``spec.unclassified_functions``),
    written anywhere but where it cannot reach an output type
    (reaches_output_type). The items that contain such a call and, when the
    query calls one anywhere else (a CTE, a derived table or a plain view
    inlined into one, a set operation's other arm), every item: which output
    column reads which inner call is the server's to say, not the static
    model's."""
    tree = _parse(spec.raw_select_sql, dialect)
    if tree is None:
        return []
    shadowed = {n for n, _ in spec.unclassified_functions}

    def typing(node: sqlglot_exp.Expr) -> List[sqlglot_exp.Func]:
        return [
            f for f in node.find_all(sqlglot_exp.Func)
            if (isinstance(f, sqlglot_exp.Anonymous) or _func_names(f) & shadowed) and reaches_output_type(f)
        ]

    calls = typing(tree)
    if not calls:
        return []
    top = tree if isinstance(tree, sqlglot_exp.Select) else None

    def in_select_list(node: sqlglot_exp.Expr) -> bool:
        while node.parent is not None and node.parent is not top:
            node = node.parent
        return top is not None and node.parent is top and node.arg_key == "expressions"

    if not all(in_select_list(c) for c in calls):
        return list(spec.select_items)
    out: List[SelectItem] = []
    for it in spec.select_items:
        node = _parse(it.raw_expr, dialect)
        if node is not None and typing(node):
            out.append(it)
    return out


def query_has_unmodelled_call(spec: ViewSpec, dialect: Dialect) -> bool:
    """True when any expression in the view query (including CTEs, derived
    tables, or set-op branches) calls a function sqlglot does not model."""
    node = _parse(spec.raw_select_sql, dialect)
    return node is not None and node.find(sqlglot_exp.Anonymous) is not None


# ------------------------------------------------------- set-returning calls
# IMMUTABLE ``pg_catalog`` functions with ``proretset`` on PostgreSQL 15 and 18
# (the STABLE/VOLATILE ones are refused for that reason by
# ``enforce_pg_function_volatility``). The engine catalog is authoritative
# (``catalog_set_returning_functions``); this list serves offline generation,
# and ``test_pg_select_list_srf`` checks it against the live catalog.
PG_SET_RETURNING_BUILTINS = frozenset({
    "generate_series", "generate_subscripts", "json_array_elements", "json_array_elements_text",
    "json_each", "json_each_text", "json_object_keys", "jsonb_array_elements",
    "jsonb_array_elements_text", "jsonb_each", "jsonb_each_text", "jsonb_object_keys",
    "jsonb_path_query", "pg_snapshot_xip", "regexp_matches", "regexp_split_to_table",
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
            and call.name not in _PG_PLANNER_NONDETERMINISTIC_NAMES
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


def probe_view_result_types(conn: Any, dialect: Dialect, spec: ViewSpec, cache: Optional[ProbeCache] = None) -> ViewSpec:
    """``spec`` typed by the server (attach_probed_result_types).

    The probe creates a temporary view (PostgreSQL) or table and may set
    session variables (MySQL/MariaDB), so the caller must have established
    that it may run here: on a provably idle connection, in a transaction
    matview owns, or right before the operation's own DDL (see
    MaterializedViewManager._probe_permitted). On PostgreSQL a transaction
    the probe itself opened is rolled back, and a probe that cannot run (a
    read-only transaction, no TEMPORARY privilege) is refused with the remedy
    instead of leaving the columns to the static model."""
    if dialect != Dialect.POSTGRES:
        return attach_probed_result_types(conn, dialect, spec, cache)
    opened = not getattr(conn, "autocommit", False) and dbapi_transaction_state(conn) is False
    try:
        _require_pg_probe_capability(conn)
        return attach_probed_result_types(conn, dialect, spec, cache)
    finally:
        if opened and dbapi_transaction_state(conn) is True:
            conn.rollback()


def _require_pg_probe_capability(conn: Any) -> None:
    """Refuse, with the remedy, a probe PostgreSQL would reject. A server
    that cannot answer the check (a PostgreSQL-compatible engine without
    these functions) leaves the outcome to the probe itself."""
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT current_setting('transaction_read_only') = 'on', "
            "has_database_privilege(current_database(), 'TEMPORARY'), current_database(), current_user"
        )
        row = cur.fetchone()
    except Exception:  # every PostgreSQL server has these functions
        return
    finally:
        close = getattr(cur, "close", None)
        if close is not None:
            close()
    if row is None:
        return
    read_only, may_temp, database, user = row
    if read_only:
        from .manager import TransactionOwnershipError

        raise TransactionOwnershipError(
            "matview reads the stored column types of a materialized view from PostgreSQL itself, "
            "through a temporary view, and this transaction is read-only. Run the operation in a "
            "read-write transaction (SET default_transaction_read_only = off, or connect to a "
            "writable server)."
        )
    if not may_temp:
        raise UnsupportedMaterializedViewError(
            f"matview reads the stored column types of a materialized view from PostgreSQL itself, "
            f"through a temporary view, and role {user} may not create temporary objects in "
            f"database {database}. GRANT TEMPORARY ON DATABASE {database} TO {user} and run the "
            f"operation again."
        )


def attach_probed_result_types(conn: Any, dialect: Dialect, spec: ViewSpec, cache: Optional[ProbeCache] = None) -> ViewSpec:
    """``spec`` (and its UNION arms) with ``native_result_types`` set to what
    the server reports for its query (see probe_ordered_result_types). Types
    are matched to the select items by position when the counts agree (the
    server names unaliased expressions differently, e.g. by the expression
    text or ``?column?``, and case-distinct aliases collide by name), else by
    name. SQLite has no static column types: unchanged."""
    additional = tuple(attach_probed_result_types(conn, dialect, a, cache) for a in spec.additional_views)
    if additional != spec.additional_views:
        spec = replace(spec, additional_views=additional)
    if dialect == Dialect.SQLITE:
        return spec
    probed = probe_ordered_result_types(conn, dialect, spec.raw_select_sql, cache=cache)
    if not probed:
        # The whole query does not run on the server (e.g. a matview-portable
        # aggregate such as TOTAL that the engine lacks): type each output
        # column the server can evaluate on its own, keeping the query's
        # FROM / WHERE / GROUP BY; the rest keep the static inference.
        probed = _probe_items_separately(conn, dialect, spec.raw_select_sql)
    if not probed:
        return spec
    items = list(spec.select_items)
    if len(probed) == len(items) and len({it.alias for it in items}) == len(items):
        pairs = [(it.alias, t) for it, (_, t) in zip(items, probed) if t is not None]
    else:
        pairs = [(n, t) for n, t in probed if t is not None]
    return replace(spec, native_result_types=tuple(pairs))


def result_types_record(spec: Any, static_signature: Optional[str] = None) -> Dict[str, Any]:
    """JSON record of the engine result types a view was compiled with (its
    own and those of its UNION arms), stored with the catalog entry, with
    the static signature they were read under (top level only; see
    MaterializedViewManager._typed_compile)."""
    record: Dict[str, Any] = {
        "types": [[n, t] for n, t in getattr(spec, "native_result_types", ()) or ()],
        "arms": [result_types_record(a) for a in getattr(spec, "additional_views", ()) or ()],
    }
    if static_signature is not None:
        record["static_signature"] = static_signature
    return record


# PostgreSQL SQLSTATE classes of failures caused by the session or server
# state rather than by the query: connection (08), transaction rollback (40),
# insufficient resources (53), object not in prerequisite state such as lock
# not available (55), operator intervention such as a statement timeout or a
# cancel (57), system error (58), internal error (XX).
_PG_ENVIRONMENT_ERROR_CLASSES = frozenset({"08", "40", "53", "55", "57", "58", "XX"})
_PG_INSUFFICIENT_PRIVILEGE = "42501"


def _probe_items_separately(conn: Any, dialect: Dialect, select_sql: str) -> List[Tuple[str, Optional[str]]]:
    """(name, type or None) of each projection of a single SELECT, probed one
    projection at a time; [] when the query is not a plain SELECT."""
    try:
        tree = sqlglot.parse_one(select_sql, read=_sqlglot_dialect(dialect))
    except sqlglot.errors.SqlglotError:
        return []
    if not isinstance(tree, sqlglot_exp.Select) or any(
        isinstance(p, sqlglot_exp.Star) or (isinstance(p, sqlglot_exp.Column) and p.is_star) for p in tree.expressions
    ):
        return []
    out: List[Tuple[str, Optional[str]]] = []
    for proj in tree.expressions:
        one = tree.copy()
        one.set("expressions", [proj.copy()])
        got = probe_ordered_result_types(conn, dialect, one.sql(dialect=_sqlglot_dialect(dialect)))
        out.append((proj.alias_or_name, got[0][1] if len(got) == 1 else None))
    return out if any(t is not None for _, t in out) else []


def prepared_result_types(conn: Any, select_sql: str) -> Optional[List[str]]:
    """PostgreSQL: the type name of every output column of ``select_sql`` in
    output order, as the server resolves the query (overloads, search_path),
    read from a prepared statement. It writes nothing, so unlike the probe
    that stores the types (probe_ordered_result_types) it runs in a read-only
    transaction and for a role without the TEMPORARY privilege: whatever the
    checker may run, it types the calls the same way. Type names only (no
    typmod, collation or domain unwrapping): they feed the static signature,
    never a stored column. None when the server will not tell this session (a
    privilege such as USAGE on a function's schema, or a transient state such
    as a lock timeout); [] when it rejects the query itself."""
    name = f"__matview_prep_{uuid.uuid4().hex[:12]}"
    body = select_sql.strip().rstrip(";")
    # The server's report decides whether a transaction is open, not the
    # driver's (see _pg_catalog_read).
    savepoint = not bool(getattr(conn, "autocommit", False)) and dbapi_transaction_state(conn) is not False
    cur = conn.cursor()
    try:
        if savepoint:
            cur.execute(f"SAVEPOINT {name}")
        try:
            cur.execute(f"PREPARE {name} AS {body}")
            try:
                cur.execute("SELECT result_types::text[] FROM pg_catalog.pg_prepared_statements WHERE name = %s", (name,))
                row = cur.fetchone()
            finally:
                cur.execute(f"DEALLOCATE {name}")
            return [str(t) for t in row[0]] if row and row[0] is not None else []
        except Exception as exc:
            if savepoint:
                cur.execute(f"ROLLBACK TO SAVEPOINT {name}")
            code = str(getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None) or "")
            withheld = code == _PG_INSUFFICIENT_PRIVILEGE or code[:2] in _PG_ENVIRONMENT_ERROR_CLASSES
            return None if withheld else []
        finally:
            if savepoint:
                cur.execute(f"RELEASE SAVEPOINT {name}")
    finally:
        cur.close()


# MySQL/MariaDB session variables that change a result's type (GROUP_CONCAT
# is VARCHAR(n) up to 512 characters, else TEXT/BLOB; a division's scale
# grows by div_precision_increment). The probe types results as a new
# session (the global value) sees them: the sessions that write the base
# tables, whose maintenance fills the stored columns, start with it.
_MYSQL_TYPE_SESSION_VARIABLES = ("group_concat_max_len", "div_precision_increment")


# Probe answers of one operation step, by query text: a probe that gave
# an answer is not asked again for the same query (MaterializedViewManager
# ._typed_compile). Never kept across operations: the catalog may change.
ProbeCache = Dict[str, List[Tuple[str, Optional[str]]]]


def probe_ordered_result_types(
    conn: Any, dialect: Dialect, select_sql: str, *, cache: Optional[ProbeCache] = None
) -> List[Tuple[str, Optional[str]]]:
    """(output column name, native type or None) of ``select_sql`` in output
    order, asked from the server without reading data; [] when the probe
    fails (the caller keeps the static inference). The probe leaves no
    object behind and restores any session variable it changes.
    """
    if cache is not None and select_sql in cache:
        return cache[select_sql]
    answer = _probe_ordered_result_types(conn, dialect, select_sql)
    if cache is not None and answer:
        cache[select_sql] = answer
    return answer


def _probe_ordered_result_types(conn: Any, dialect: Dialect, select_sql: str) -> List[Tuple[str, Optional[str]]]:
    name = f"__matview_probe_{uuid.uuid4().hex[:12]}"
    body = select_sql.strip().rstrip(";")
    try:
        if dialect == Dialect.POSTGRES:
            savepoint = not getattr(conn, "autocommit", False)
            cur = conn.cursor()
            try:
                if savepoint:
                    cur.execute(f"SAVEPOINT {name}")
                try:
                    cur.execute(f"CREATE TEMPORARY VIEW {name} AS {body}")
                    # A domain is reported as its base type (domains are unwrapped like
                    # the static inference does: a NOT NULL domain would reject the NULLs
                    # an outer join produces), a non-default collation is appended (the
                    # live view compares and sorts with it), and a pseudo-type (such as
                    # `void` or `record[]`, which PostgreSQL may allow in a view but not
                    # in a backing table) is detected and refused explicitly.
                    cur.execute(
                        "WITH RECURSIVE d(attnum, attname, typid, typmod, coll, depth) AS ("
                        "  SELECT a.attnum, a.attname, a.atttypid, a.atttypmod, a.attcollation, 0 "
                        "  FROM pg_catalog.pg_attribute a "
                        "  WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped "
                        "  UNION ALL "
                        "  SELECT d.attnum, d.attname, t.typbasetype, t.typtypmod, d.coll, d.depth + 1 "
                        "  FROM d JOIN pg_catalog.pg_type t ON t.oid = d.typid WHERE t.typtype = 'd'"
                        ") "
                        "SELECT d.attname, pg_catalog.format_type(d.typid, d.typmod), "
                        "       CASE WHEN d.coll <> 0 AND d.coll <> bt.typcollation THEN "
                        "         CASE WHEN cn.nspname = 'pg_catalog' THEN pg_catalog.quote_ident(co.collname) "
                        "              ELSE pg_catalog.quote_ident(cn.nspname) || '.' || pg_catalog.quote_ident(co.collname) END "
                        "       END, "
                        "       (bt.typtype = 'p' OR (et.oid IS NOT NULL AND et.typtype = 'p')) "
                        "FROM d JOIN pg_catalog.pg_type bt ON bt.oid = d.typid "
                        "LEFT JOIN pg_catalog.pg_type et ON et.oid = bt.typelem AND bt.typelem <> 0 AND bt.typlen = -1 "
                        "LEFT JOIN pg_catalog.pg_collation co ON co.oid = d.coll "
                        "LEFT JOIN pg_catalog.pg_namespace cn ON cn.oid = co.collnamespace "
                        "WHERE bt.typtype <> 'd' ORDER BY d.attnum",
                        (f"pg_temp.{name}",),
                    )
                    fetched = cur.fetchall()
                    cur.execute(f"DROP VIEW pg_temp.{name}")
                    for r in fetched:
                        if r[3]:
                            raise UnsupportedMaterializedViewError(
                                f"PostgreSQL materialized view column {str(r[0])!r} has pseudo-type "
                                f"{str(r[1])}; PostgreSQL does not allow pseudo-type columns in tables. "
                                f"Cast the expression to a named composite type or to TEXT."
                            )
                    rows = [
                        (r[0], f"{r[1]} COLLATE {r[2]}" if r[2] else r[1]) for r in fetched
                    ]
                except Exception as exc:
                    if savepoint:
                        cur.execute(f"ROLLBACK TO SAVEPOINT {name}")
                    if isinstance(exc, UnsupportedMaterializedViewError):
                        raise
                    pgcode = getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None)
                    if pgcode == "42P16" and "pseudo-type" in str(exc).lower():
                        raise UnsupportedMaterializedViewError(
                            f"PostgreSQL view output has a pseudo-type column ({str(exc).strip()}); "
                            f"PostgreSQL does not allow pseudo-type columns in tables or views. "
                            f"Cast the expression to a named composite type or to TEXT."
                        ) from exc
                    if str(pgcode or "")[:2] in _PG_ENVIRONMENT_ERROR_CLASSES:
                        # The query itself may be fine: the server could not
                        # run the probe now (a lock or statement timeout, a
                        # cancel, resources), and typing it statically would
                        # store guessed types. A query the server rejects (a
                        # function it lacks, such as the matview-portable
                        # TOTAL, or a definition it refuses) keeps the static
                        # model, whose compile refuses what it cannot keep.
                        raise UnsupportedMaterializedViewError(
                            f"PostgreSQL could not report the result types of the view's query "
                            f"({str(exc).strip()}); matview stores the engine's own result types and "
                            f"does not guess them. Remove the cause (e.g. a lock_timeout or "
                            f"statement_timeout too short for CREATE TEMPORARY VIEW) and run the "
                            f"operation again."
                        ) from exc
                    raise
                finally:
                    if savepoint:
                        cur.execute(f"RELEASE SAVEPOINT {name}")
            finally:
                cur.close()
            return [(str(n), str(t)) for n, t in rows]
        # MySQL/MariaDB: the result-set metadata of the query itself (a
        # CREATE TABLE ... AS SELECT widens INT results to BIGINT, so its
        # column types differ from what the live view returns).
        restore = _mysql_use_global_type_variables(conn)
        try:
            return _mysql_probe(conn, body, name)
        finally:
            if restore:
                cur = conn.cursor()
                try:
                    cur.execute(restore)
                finally:
                    cur.close()
    except UnsupportedMaterializedViewError:
        raise
    except Exception:
        return []


def _mysql_use_global_type_variables(conn: Any) -> Optional[str]:
    """Set the session's type-affecting variables to their global values;
    the statement restoring the previous values, or None when none differs."""
    cur = conn.cursor()
    try:
        cols = ", ".join(f"@@SESSION.{v}, @@GLOBAL.{v}" for v in _MYSQL_TYPE_SESSION_VARIABLES)
        cur.execute(f"SELECT {cols}")
        row = cur.fetchone()
        if row is None:
            return None
        changed = [
            (v, row[2 * i], row[2 * i + 1])
            for i, v in enumerate(_MYSQL_TYPE_SESSION_VARIABLES)
            if row[2 * i] != row[2 * i + 1]
        ]
        if not changed:
            return None
        cur.execute("SET " + ", ".join(f"SESSION {v} = {int(g)}" for v, _, g in changed))
        return "SET " + ", ".join(f"SESSION {v} = {int(cur_v)}" for v, cur_v, _ in changed)
    finally:
        cur.close()


def _mysql_probe(conn: Any, body: str, name: str) -> List[Tuple[str, Optional[str]]]:
    cur = conn.cursor()
    try:
        cur.execute(f"SELECT * FROM ({body}) AS __mv_probe_q LIMIT 0")
        desc = list(cur.description or ())
        fields = list(getattr(getattr(cur, "_result", None), "fields", None) or ())
        cur.fetchall()
    finally:
        cur.close()
    wire = [_mysql_type_from_metadata(d, fields[i] if i < len(fields) else None) for i, d in enumerate(desc)]
    # Character/binary strings, ENUM/SET, BIT and spatial results, and
    # results whose metadata the driver does not report in full: the wire
    # metadata carries neither the declared length nor the collation (it
    # reports the connection's result character set), so the column
    # definition the server derives for the result is read from a temporary
    # table created from it (no data is read; a temporary table does not
    # commit the transaction). When the temporary table is refused, the
    # wire-metadata type (if any) is kept for that column.
    needs_catalog = [t is None or d[1] in _MYSQL_STRING_CODES for d, t in zip(desc, wire)]
    catalog = _mysql_catalog_result_types(conn, body, name) if any(needs_catalog) else {}
    return [
        (str(d[0]), catalog.get(str(d[0]).lower(), t) if need else t)
        for d, t, need in zip(desc, wire, needs_catalog)
    ]


def _mysql_column_flags(desc: Sequence[Any], field: Any) -> Optional[int]:
    """Column flags of a result column: PyMySQL keeps them on the field
    packet, mysql-connector appends them to the description; None when the
    driver exposes neither."""
    if field is not None and getattr(field, "flags", None) is not None:
        return int(field.flags)
    if len(desc) > 7 and isinstance(desc[7], int):
        return int(desc[7])
    return None


# Wire type codes of character/binary string results (VARCHAR, ENUM, SET,
# TINY/MEDIUM/LONG/BLOB, VAR_STRING, STRING).
_MYSQL_STRING_CODES = frozenset({15, 247, 248, 249, 250, 251, 252, 253, 254})


def _mysql_catalog_result_types(conn: Any, body: str, name: str) -> Dict[str, str]:
    """Output column -> column definition (type with length, plus COLLATE for
    character types) that MySQL/MariaDB derive for ``body``'s result, from
    ``SHOW FULL COLUMNS`` of an empty temporary table created from it; {} when
    the server refuses the temporary table. Runs only where the probe is
    permitted (see probe_view_result_types): it never ends a transaction."""
    cur = conn.cursor()
    out: Dict[str, str] = {}
    try:
        try:
            cur.execute(f"CREATE TEMPORARY TABLE {name} AS SELECT * FROM ({body}) AS __mv_probe_q LIMIT 0")
        except Exception:
            return {}
        try:
            cur.execute(f"SHOW FULL COLUMNS FROM {name}")
            for row in cur.fetchall() or ():
                field = row[0].decode() if isinstance(row[0], bytes) else str(row[0])
                typ = row[1].decode() if isinstance(row[1], bytes) else str(row[1])
                coll = row[2].decode() if isinstance(row[2], bytes) else row[2]
                out[field.lower()] = f"{typ} COLLATE {coll}" if coll else typ
        finally:
            cur.execute(f"DROP TEMPORARY TABLE IF EXISTS {name}")
    finally:
        cur.close()
    return out


_MYSQL_UNSIGNED_FLAG = 32
_MYSQL_BINARY_CHARSET = 63
_MYSQL_INT_CODES = {1: "TINYINT", 2: "SMALLINT", 9: "MEDIUMINT", 3: "INT", 8: "BIGINT"}


def _mysql_type_from_metadata(desc: Sequence[Any], field: Any) -> Optional[str]:
    """DDL type reproducing a MySQL/MariaDB result column's protocol type, or
    None when not modelled (the static inference then applies)."""
    code = desc[1]
    flags = _mysql_column_flags(desc, field)
    if flags is None:
        return None  # signedness unknown: the temporary-table step decides
    unsigned = bool(flags & _MYSQL_UNSIGNED_FLAG)
    if code in _MYSQL_INT_CODES:
        return _MYSQL_INT_CODES[code] + (" UNSIGNED" if unsigned else "")
    if code == 4:
        return "FLOAT"
    if code == 5:
        return "DOUBLE"
    if code in (0, 246):  # DECIMAL / NEWDECIMAL: precision and scale from the metadata
        precision, scale = desc[4], desc[5]
        if precision is None or scale is None:
            return None
        digits = max(int(precision) - (1 if int(scale) > 0 else 0) - (0 if unsigned else 1), 1)
        return f"DECIMAL({min(max(digits, int(scale)), 65)}, {int(scale)})"
    if code == 10:
        return "DATE"
    if code in (7, 11, 12) and desc[5] is None:
        return None  # fractional precision not reported (mysql-connector)
    if code in (7, 12):
        fsp = int(desc[5] or 0)
        base = "TIMESTAMP" if code == 7 else "DATETIME"
        return f"{base}({fsp})" if 0 < fsp <= 6 else base
    if code == 11:
        fsp_t = int(desc[5] or 0)
        return f"TIME({fsp_t})" if 0 < fsp_t <= 6 else "TIME"
    if code == 13:
        return "YEAR"
    if code == 245:
        return "JSON"
    if code in (15, 253, 254):  # VARCHAR / VAR_STRING / STRING
        charsetnr = int(getattr(field, "charsetnr", 0) or 0) if field is not None else 0
        length = int(desc[3] or 0)
        if charsetnr == _MYSQL_BINARY_CHARSET:
            return f"VARBINARY({max(length, 1)})"
        # The metadata length is in bytes; using it as the character count
        # over-allocates but never truncates, whatever the character set.
        if not length:
            return None
        return f"VARCHAR({length})" if length <= 4096 else "LONGTEXT"
    return None


def _func_names(f: sqlglot_exp.Func) -> Set[str]:
    """The names a modelled function call (not an Anonymous one) can be written
    with (a user function of that name may shadow it)."""
    if isinstance(f, sqlglot_exp.Anonymous):
        return set()
    return {n.upper() for n in (*type(f).sql_names(), f.key)}


def _modelled_function_names(spec: ViewSpec, dialect: Dialect) -> Set[str]:
    """Names of the functions sqlglot models (Func nodes other than
    Anonymous) in the select list and HAVING, and, wherever else the query
    writes one that can reach the type of an output column (a CTE, a derived
    table, a plain view inlined into one, a set operation's arm), as the
    dialect spells them."""
    exprs = [it.raw_expr for it in spec.select_items]
    if spec.having_clause:
        exprs.append(spec.having_clause)
    out: Set[str] = set()
    for raw in exprs:
        node = _parse(raw, dialect)
        if node is not None:
            for f in node.find_all(sqlglot_exp.Func):
                out |= _func_names(f)
    for sql in (spec.raw_select_sql, *(a.raw_select_sql for a in spec.additional_views)):
        node = _parse(sql, dialect)
        if node is not None:
            for f in node.find_all(sqlglot_exp.Func):
                if reaches_output_type(f):
                    out |= _func_names(f)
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

# Handled by planner._detect_limitations() as NONDETERMINISTIC_EXPR
# (EngineLimitationError) so existing limitation-reporting contracts stay intact.
_PG_PLANNER_NONDETERMINISTIC_NAMES = frozenset({
    "RANDOM",
    "RAND",
    "UUID",
    "GEN_RANDOM_UUID",
    "NOW",
    "CLOCK_TIMESTAMP",
    "SYSDATE",
    "CURRENT_TIMESTAMP",
    "CURRENT_DATE",
    "CURRENT_TIME",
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
            or name in _PG_PLANNER_NONDETERMINISTIC_NAMES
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
        out |= _func_names(f)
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
        if n not in _PG_PLANNER_NONDETERMINISTIC_NAMES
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

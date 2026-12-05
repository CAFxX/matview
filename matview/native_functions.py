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
import re
import uuid
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp

from .aggregate_semantics import known_aggregate_names
from .engines import Dialect, UnsupportedMaterializedViewError, _sqlglot_dialect
from .builtin_functions import MYSQL_BUILTIN_AGGREGATE_AND_WINDOW_FUNCTIONS, MYSQL_BUILTIN_SCALAR_FUNCTIONS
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


def _parse(sql: str, dialect: Dialect) -> Optional[sqlglot_exp.Expr]:
    try:
        return sqlglot.parse_one(sql, read=_sqlglot_dialect(dialect))
    except (sqlglot.errors.SqlglotError, ValueError):
        return None


def unclassified_calls(spec: ViewSpec, dialect: Dialect) -> List[FunctionCall]:
    """Calls in the select list and HAVING that sqlglot does not model and
    that are not known built-in aggregates (outside window functions)."""
    exprs = [it.raw_expr for it in spec.select_items]
    if spec.having_clause:
        exprs.append(spec.having_clause)
    seen: Set[Tuple[str, str, int]] = set()
    out: List[FunctionCall] = []
    for raw in exprs:
        node = _parse(raw, dialect)
        if node is None:
            continue
        for anon in node.find_all(sqlglot_exp.Anonymous):
            if anon.find_ancestor(sqlglot_exp.Window) is not None:
                continue
            name = str(anon.name).upper()
            parent = anon.parent
            schema = (
                str(parent.this.name) if isinstance(parent, sqlglot_exp.Dot) and parent.expression is anon
                and isinstance(parent.this, (sqlglot_exp.Identifier, sqlglot_exp.Column)) else None
            )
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
            key = (schema or "", name, len(anon.expressions))
            if key not in seen:
                seen.add(key)
                out.append(FunctionCall(name=name, arity=len(anon.expressions), schema=schema))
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
        else:
            types = {r[4] for r in cands if not r[5]}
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


def query_has_unmodelled_call(spec: ViewSpec, dialect: Dialect) -> bool:
    """True when any expression in the view query (including CTEs, derived
    tables, or set-op branches) calls a function sqlglot does not model."""
    node = _parse(spec.raw_select_sql, dialect)
    return node is not None and node.find(sqlglot_exp.Anonymous) is not None


def probe_view_result_types(conn: Any, dialect: Dialect, spec: ViewSpec) -> ViewSpec:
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
        return attach_probed_result_types(conn, dialect, spec)
    opened = not getattr(conn, "autocommit", False) and dbapi_transaction_state(conn) is False
    try:
        _require_pg_probe_capability(conn)
        return attach_probed_result_types(conn, dialect, spec)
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


def attach_probed_result_types(conn: Any, dialect: Dialect, spec: ViewSpec) -> ViewSpec:
    """``spec`` (and its UNION arms) with ``native_result_types`` set to what
    the server reports for its query (see probe_ordered_result_types). Types
    are matched to the select items by position when the counts agree (the
    server names unaliased expressions differently, e.g. by the expression
    text or ``?column?``, and case-distinct aliases collide by name), else by
    name. SQLite has no static column types: unchanged."""
    additional = tuple(attach_probed_result_types(conn, dialect, a) for a in spec.additional_views)
    if additional != spec.additional_views:
        spec = replace(spec, additional_views=additional)
    if dialect == Dialect.SQLITE:
        return spec
    probed = probe_ordered_result_types(conn, dialect, spec.raw_select_sql)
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


def result_types_record(spec: Any, fingerprint: Optional[str] = None) -> Dict[str, Any]:
    """JSON record of the engine result types a view was compiled with (its
    own and those of its UNION arms), stored with the catalog entry, with
    the result_types_fingerprint they were read under (top level only)."""
    record: Dict[str, Any] = {
        "types": [[n, t] for n, t in getattr(spec, "native_result_types", ()) or ()],
        "arms": [result_types_record(a) for a in getattr(spec, "additional_views", ()) or ()],
    }
    if fingerprint is not None:
        record["fingerprint"] = fingerprint
    return record


# Clauses whose expressions never reach an output column: a function called
# only there cannot change a result type.
_NON_OUTPUT_ARGS = frozenset({"where", "group", "having", "order", "qualify", "on", "using", "limit", "offset", "partition_by"})
_MYSQL_BUILTIN_FUNCTIONS = MYSQL_BUILTIN_SCALAR_FUNCTIONS | MYSQL_BUILTIN_AGGREGATE_AND_WINDOW_FUNCTIONS
# PostgreSQL SQLSTATE classes of failures caused by the session or server
# state rather than by the query: connection (08), transaction rollback (40),
# insufficient resources (53), object not in prerequisite state such as lock
# not available (55), operator intervention such as a statement timeout or a
# cancel (57), system error (58), internal error (XX).
_PG_ENVIRONMENT_ERROR_CLASSES = frozenset({"08", "40", "53", "55", "57", "58", "XX"})


def output_function_calls(spec: ViewSpec, dialect: Dialect) -> List[str]:
    """Upper-case names of the functions whose results can reach an output
    column of the view's query: projections at any depth (derived tables,
    CTEs, scalar subqueries, set-operation arms), never calls only inside
    WHERE, JOIN ON, GROUP BY, HAVING, ORDER BY or a window's PARTITION BY.
    A call sqlglot models (e.g. ``nvl``, ``median``) contributes every name
    of its function class, since a user-defined function of that name may be
    the one the engine calls. MySQL/MariaDB resolve an unqualified built-in
    name (scalar, aggregate or window) before any stored function, so those
    are left out there: a view calling only built-ins reads no routine
    catalog (on MariaDB that read is of the non-transactional mysql.proc,
    after which the caller's transaction refuses SAVEPOINT, error 1178)."""
    names: Set[str] = set()
    for sql in (spec.raw_select_sql, *(a.raw_select_sql for a in spec.additional_views)):
        tree = _parse(sql, dialect)
        if tree is None:
            continue
        for call in tree.find_all(sqlglot_exp.Func):
            node: Optional[sqlglot_exp.Expr] = call
            reaches_output = True
            while node is not None and node.parent is not None:
                if node.arg_key in _NON_OUTPUT_ARGS:
                    reaches_output = False
                    break
                node = node.parent
            if not reaches_output:
                continue
            if isinstance(call, sqlglot_exp.Anonymous):
                candidates = [str(call.name).upper()]
                qualified = isinstance(call.parent, sqlglot_exp.Dot) and call.parent.expression is call
            elif dialect == Dialect.MYSQL:
                # MySQL/MariaDB call the function as spelled, which the token
                # scan below adds unless it is a built-in name.
                continue
            else:
                candidates = [n.upper() for n in type(call).sql_names()]
                qualified = False
            for name in candidates:
                if not name or name in _ROW_VALUE_CONSTRUCTORS:
                    continue
                if dialect == Dialect.MYSQL and not qualified and name in _MYSQL_BUILTIN_FUNCTIONS:
                    continue
                names.add(name)
        # sqlglot keeps no spelling of a modelled call (MySQL ``to_char`` is
        # parsed as a date-format node): every name written before an opening
        # parenthesis that is not a user-function call seen above is added,
        # wherever it appears (over-inclusion only adds catalog rows).
        anonymous = {str(a.name).upper() for a in tree.find_all(sqlglot_exp.Anonymous)}
        tokens = sqlglot.Dialect.get_or_raise(_sqlglot_dialect(dialect)).tokenize(sql)
        for tok, nxt in zip(tokens, tokens[1:]):
            name = tok.text.upper()
            if tok.token_type != sqlglot.TokenType.VAR or nxt.token_type != sqlglot.TokenType.L_PAREN:
                continue
            if name in anonymous or (dialect == Dialect.MYSQL and name in _MYSQL_BUILTIN_FUNCTIONS):
                continue
            names.add(name)
    return sorted(names)


def result_types_fingerprint(
    conn: Any, dialect: Dialect, spec: ViewSpec, source_columns: Sequence[str]
) -> str:
    """Digest of the catalog state a view's engine result types derive from,
    read with plain catalog queries (no temporary object, no session change,
    so it may run inside any transaction): the definitions of its source
    columns (``source_columns``: type, collation), the signatures of the
    functions it calls that can reach an output column (return type,
    character set and collation; MySQL/MariaDB loadable functions too), on
    PostgreSQL the domains it may cast to and the user-defined operators and
    casts, on MySQL/MariaDB the global value of a type-affecting variable the
    query depends on, and the definition itself as the parser normalizes it
    (string literals intact: two definitions that differ only inside a
    literal type differently, though the acceptance digest folds them).
    Equal digests mean the result types read at registration are still the
    engine's result types, so a recompile reuses them instead of probing
    again; a different digest means the view drifted. A catalog that cannot
    be read is part of the digest (fails towards "drifted")."""
    h = hashlib.sha256()
    for col in source_columns:
        h.update(f"col:{col}\n".encode("utf-8"))
    sqls = (spec.raw_select_sql, *(a.raw_select_sql for a in spec.additional_views))
    trees = [_parse(sql, dialect) for sql in sqls]
    for sql, tree in zip(sqls, trees):
        h.update(f"def:{tree.sql(dialect=_sqlglot_dialect(dialect)) if tree is not None else sql}\n".encode("utf-8"))
    names = output_function_calls(spec, dialect)
    reads: List[Tuple[str, str, Tuple[Any, ...]]] = []
    if dialect == Dialect.POSTGRES:
        if names:
            reads.append((
                "fn",
                "SELECT n.nspname, p.proname, pg_catalog.pg_get_function_identity_arguments(p.oid), "
                "pg_catalog.pg_get_function_result(p.oid), p.prokind "
                "FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
                "WHERE upper(p.proname) = ANY(%s) ORDER BY 1, 2, 3",
                (names,),
            ))
        if any(t is None or t.find(sqlglot_exp.Cast, sqlglot_exp.Binary, sqlglot_exp.Unary) for t in trees):
            # A domain's base type (a cast target dropped and recreated) and
            # user-defined operators and casts (oid >= 16384, the first
            # non-system oid) decide output types the columns do not show.
            words = sorted({
                tok.text.upper()
                for sql in sqls
                for tok in sqlglot.Dialect.get_or_raise(_sqlglot_dialect(dialect)).tokenize(sql)
                if tok.token_type in (sqlglot.TokenType.VAR, sqlglot.TokenType.IDENTIFIER)
            })
            reads += [
                ("domain",
                 "SELECT n.nspname, t.typname, pg_catalog.format_type(t.typbasetype, t.typtypmod), t.typcollation "
                 "FROM pg_catalog.pg_type t JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace "
                 "WHERE t.typtype = 'd' AND upper(t.typname) = ANY(%s) ORDER BY 1, 2",
                 (words,)),
                ("operator",
                 "SELECT o.oprnamespace::regnamespace::text, o.oprname, o.oprleft::regtype::text, "
                 "o.oprright::regtype::text, o.oprresult::regtype::text FROM pg_catalog.pg_operator o "
                 "WHERE o.oid >= 16384 ORDER BY 1, 2, 3, 4", ()),
                ("cast",
                 "SELECT c.castsource::regtype::text, c.casttarget::regtype::text, c.castfunc::regprocedure::text, "
                 "c.castcontext FROM pg_catalog.pg_cast c WHERE c.oid >= 16384 ORDER BY 1, 2", ()),
            ]
        for label, sql, params in reads:
            try:
                rows: List[Any] = _pg_catalog_read(conn, sql, params)
            except Exception as exc:
                rows = [("unreadable", type(exc).__name__)]
            for r in rows:
                h.update(f"{label}:{r!r}\n".encode("utf-8"))
    elif names and dialect == Dialect.MYSQL:
        ph = ", ".join(["%s"] * len(names))
        # Stored functions, then loadable functions (which MySQL resolves
        # before stored ones): the tables classification reads.
        for label, alternatives in (
            ("fn", ("SELECT ROUTINE_SCHEMA, ROUTINE_NAME, DTD_IDENTIFIER, CHARACTER_SET_NAME, COLLATION_NAME "
                    f"FROM information_schema.ROUTINES WHERE ROUTINE_TYPE = 'FUNCTION' AND UPPER(ROUTINE_NAME) IN ({ph}) "
                    "ORDER BY 1, 2",)),
            ("udf", (f"SELECT UDF_NAME, UDF_TYPE, UDF_RETURN_TYPE FROM performance_schema.user_defined_functions "
                     f"WHERE UPPER(UDF_NAME) IN ({ph}) ORDER BY 1",
                     f"SELECT name, type, ret FROM mysql.func WHERE UPPER(name) IN ({ph}) ORDER BY 1")),
        ):
            rows = [("unreadable",)]
            for sql in alternatives:
                try:
                    rows = _rows(conn, sql, names)
                    break
                except Exception as exc:
                    rows = [("unreadable", type(exc).__name__)]
            for r in rows:
                h.update(f"{label}:{tuple(_text(v) for v in r)!r}\n".encode("utf-8"))
    if dialect == Dialect.MYSQL:
        variables = _mysql_type_variables_used(spec)
        if variables:
            try:
                row: Any = _rows(conn, "SELECT " + ", ".join(f"@@GLOBAL.{v}" for v in variables))
            except Exception as exc:  # unreadable is part of the digest, as for the routines
                row = [("unreadable", type(exc).__name__)]
            h.update(f"globals:{list(zip(variables, row[0] if row else ()))!r}\n".encode("utf-8"))
    return h.hexdigest()


def _text(value: Any) -> Any:
    return bytes(value).decode("utf-8", "replace") if isinstance(value, (bytes, bytearray)) else value


def _mysql_type_variables_used(spec: ViewSpec) -> List[str]:
    """The _MYSQL_TYPE_SESSION_VARIABLES ``spec``'s query depends on:
    group_concat_max_len for GROUP_CONCAT, div_precision_increment for the
    division operator and AVG."""
    used: Set[str] = set()
    for sql in (spec.raw_select_sql, *(a.raw_select_sql for a in spec.additional_views)):
        tree = _parse(sql, Dialect.MYSQL)
        if tree is None:
            # Unparsable here: depend on both (fails towards "drifted").
            return list(_MYSQL_TYPE_SESSION_VARIABLES)
        if tree.find(sqlglot_exp.GroupConcat) is not None:
            used.add("group_concat_max_len")
        if tree.find(sqlglot_exp.Div, sqlglot_exp.Avg) is not None:
            used.add("div_precision_increment")
    return [v for v in _MYSQL_TYPE_SESSION_VARIABLES if v in used]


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


def probe_result_types(conn: Any, dialect: Dialect, select_sql: str) -> Dict[str, str]:
    """Output column (lower case) -> native type of ``select_sql``; see
    probe_ordered_result_types."""
    return {n.lower(): t for n, t in probe_ordered_result_types(conn, dialect, select_sql) if t is not None}


# MySQL/MariaDB session variables that change a result's type (GROUP_CONCAT
# is VARCHAR(n) up to 512 characters, else TEXT/BLOB; a division's scale
# grows by div_precision_increment). The probe types results as a new
# session (the global value) sees them: the sessions that write the base
# tables, whose maintenance fills the stored columns, start with it.
_MYSQL_TYPE_SESSION_VARIABLES = ("group_concat_max_len", "div_precision_increment")


def probe_ordered_result_types(conn: Any, dialect: Dialect, select_sql: str) -> List[Tuple[str, Optional[str]]]:
    """(output column name, native type or None) of ``select_sql`` in output
    order, asked from the server without reading data; [] when the probe
    fails (the caller keeps the static inference). The probe leaves no
    object behind and restores any session variable it changes."""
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
            head = f.sql(dialect=sg_d).split("(", 1)[0].strip().upper()
            if head and re.fullmatch(r"[A-Z_][A-Z0-9_]*", head):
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
    seen: Set[Tuple[str, str, int]] = set()
    out: List[FunctionCall] = []
    for anon in node.find_all(sqlglot_exp.Anonymous):
        name = str(anon.name).upper()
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
        parent = anon.parent
        schema = (
            str(parent.this.name)
            if isinstance(parent, sqlglot_exp.Dot)
            and parent.expression is anon
            and isinstance(parent.this, (sqlglot_exp.Identifier, sqlglot_exp.Column))
            else None
        )
        key = (schema or "", name, len(anon.expressions))
        if key not in seen:
            seen.add(key)
            out.append(FunctionCall(name=name, arity=len(anon.expressions), schema=schema))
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
        head = f.sql(dialect="postgres").split("(", 1)[0].strip().upper()
        if head and re.fullmatch(r"[A-Z_][A-Z0-9_]*", head):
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

"""PostgreSQL binder: a TEMP view inside an owned transaction that is always
rolled back; canonical text from ``pg_get_viewdef`` under an empty
``search_path``; reads from ``pg_depend`` through ``pg_rewrite``; output types
from ``pg_attribute``."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple, Union

from matview.binding import (
    BindFailure,
    BoundView,
    CannotBind,
    ColumnRead,
    FunctionRef,
    OutputColumn,
    RegistrationSession,
    RelationRef,
)
from matview.binding import _common

# Settings that change how a definition parses or binds (constant folding of
# literals included). Order matters only for readability.
_BIND_SETTINGS = (
    "search_path",
    "standard_conforming_strings",
    "DateStyle",
    "IntervalStyle",
    "TimeZone",
    "transform_null_equals",
    "array_nulls",
)

_IDENTITY_SQL = (
    "SELECT version(), current_database(), pg_postmaster_start_time()::text, "
    "current_setting('server_version'), current_user::text, pg_is_in_recovery()"
)

_RELKIND = {
    "r": "table",
    "p": "partitioned table",
    "v": "view",
    "m": "materialized view",
    "f": "foreign table",
}

_VOLATILITY = {"i": "immutable", "s": "stable", "v": "volatile"}

# Nested views are followed at most this deep (PostgreSQL itself has no limit;
# a deeper chain is reported as incomplete rather than walked without bound).
_MAX_VIEW_DEPTH = 64

_LOCK_TIMEOUT = "10s"
_STATEMENT_TIMEOUT = "60s"


def _rows(cur: Any, query: str, params: Tuple[Any, ...] = ()) -> List[Tuple[Any, ...]]:
    cur.execute(query, params)
    return list(cur.fetchall())


def capture_session(conn: Any, engine: str) -> Union[RegistrationSession, CannotBind]:
    busy = _common.caller_is_idle(conn)
    if busy is not None:
        return busy
    try:
        cur = conn.cursor()
        try:
            identity = _rows(cur, _IDENTITY_SQL)[0]
            values = _rows(cur, "SELECT " + ", ".join("current_setting(%s)" for _ in _BIND_SETTINGS), _BIND_SETTINGS)[0]
            temp = _rows(cur, "SELECT relname FROM pg_class WHERE relnamespace = pg_my_temp_schema()")
            schema = _rows(cur, "SELECT current_schema()")[0][0]
        finally:
            cur.close()
    except Exception as exc:  # a failed read is reported, never guessed around
        _restore_caller(conn)
        return CannotBind(BindFailure.CONNECTION, f"could not read the session settings: {_common.message(exc)}")
    _restore_caller(conn)
    version, database, started, server_version, role, _in_recovery = identity
    settings = tuple(zip(_BIND_SETTINGS, (str(v) for v in values))) + (("role", str(role)),)
    return RegistrationSession(
        engine="postgres",
        server_version=str(server_version),
        identity=(str(version), str(database), str(started)),
        settings=settings,
        default_schema=None if schema is None else str(schema),
        temp_relations=frozenset(str(r[0]).lower() for r in temp),
    )


def _restore_caller(conn: Any) -> None:
    try:
        _common.end_caller_read(conn)
    except Exception:  # a broken caller connection stays broken; nothing of ours is in it
        pass


def _classify(exc: BaseException) -> BindFailure:
    code = getattr(exc, "pgcode", None) or getattr(getattr(exc, "diag", None), "sqlstate", None) or ""
    if code == "42501":
        return BindFailure.PRIVILEGE
    if code == "25006":
        return BindFailure.READ_ONLY
    if code in ("55P03", "57014", "40P01"):
        return BindFailure.TIMEOUT
    if code.startswith("08") or not code:
        return BindFailure.CONNECTION
    return BindFailure.REJECTED


def bind(conn: Any, session: RegistrationSession, body: str) -> Union[BoundView, CannotBind]:
    try:
        conn.autocommit = False
    except Exception as exc:  # a driver that cannot leave autocommit cannot roll the view back
        return CannotBind(BindFailure.CONNECTION, f"the owned connection cannot open a transaction: {exc}")
    try:
        cur = conn.cursor()
        try:
            return _bind_in_transaction(cur, session, body)
        finally:
            cur.close()
    except Exception as exc:  # every engine error becomes an explicit outcome
        return CannotBind(_classify(exc), _common.message(exc))
    finally:
        try:
            conn.rollback()
        except Exception:  # the server rolls back the transaction of a lost session
            pass


def _bind_in_transaction(cur: Any, session: RegistrationSession, body: str) -> Union[BoundView, CannotBind]:
    version, database, started, _sv, _role, in_recovery = _rows(cur, _IDENTITY_SQL)[0]
    if (str(version), str(database), str(started)) != session.identity:
        return CannotBind(
            BindFailure.CONNECTION_MISMATCH,
            f"the owned connection reaches {database!s} on another server or server start than the registration "
            "session",
        )
    if in_recovery:
        return CannotBind(BindFailure.READ_ONLY, "the server is a hot standby: TEMP views cannot be created")
    # One round trip: the registration settings, then bounded waits.
    pairs = session.settings + (("lock_timeout", _LOCK_TIMEOUT), ("statement_timeout", _STATEMENT_TIMEOUT))
    cur.execute("SELECT " + ", ".join("set_config(%s, %s, true)" for _ in pairs),
                tuple(v for pair in pairs for v in pair))
    name = _common.bind_object_name()
    # The body is the user's own text, spliced verbatim (it was checked to be
    # one statement): binding it as written is the point.
    cur.execute(f'CREATE TEMP VIEW pg_temp."{name}" AS {body}')
    oid = _rows(cur, "SELECT %s::regclass::oid", (f'pg_temp."{name}"',))[0][0]
    outputs = tuple(
        OutputColumn(name=str(att), native_type=str(typ), collation=None if coll is None else str(coll),
                     nullable=None)
        for att, typ, coll in _rows(
            cur,
            "SELECT a.attname, format_type(a.atttypid, a.atttypmod), "
            "CASE WHEN a.attcollation = 0 THEN NULL "
            "WHEN a.attcollation = 'pg_catalog.default'::regcollation THEN 'default' "
            "ELSE a.attcollation::regcollation::text END "
            "FROM pg_attribute a WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum",
            (oid,),
        )
    )
    relations, reads, functions, complete = _dependencies(cur, oid)
    # Under an empty search_path the text qualifies every relation (and any
    # function or operator outside pg_catalog).
    canonical = str(_rows(cur, "SELECT set_config('search_path', '', true), pg_get_viewdef(%s::oid, false)",
                          (oid,))[0][1])
    caveats: Tuple[str, ...] = ()
    shadowed = sorted(
        r.name for r in relations if session.temp_relations and r.name.lower() in session.temp_relations
    )
    if shadowed:
        return CannotBind(
            BindFailure.SESSION_DEPENDENT,
            f"the registering session has temporary relations named {', '.join(shadowed)}, which its own reads "
            "of the definition would resolve to",
        )
    return BoundView(
        engine="postgres",
        server_version=session.server_version,
        canonical_sql=canonical,
        outputs=outputs,
        relations=relations,
        base_reads=reads,
        column_reads_complete=complete,
        functions=functions,
        settings=session.settings,
        caveats=caveats,
    )


_DEPS_SQL = (
    "SELECT d.refclassid = 'pg_class'::regclass, d.refobjid, d.refobjsubid, n.nspname, c.relname, c.relkind, "
    "a.attname, pn.nspname, p.proname, p.provolatile, p.proretset "
    "FROM pg_depend d JOIN pg_rewrite r ON d.classid = 'pg_rewrite'::regclass AND d.objid = r.oid "
    "LEFT JOIN pg_class c ON d.refclassid = 'pg_class'::regclass AND c.oid = d.refobjid "
    "LEFT JOIN pg_namespace n ON n.oid = c.relnamespace "
    "LEFT JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = d.refobjsubid AND d.refobjsubid > 0 "
    "LEFT JOIN pg_proc p ON d.refclassid = 'pg_proc'::regclass AND p.oid = d.refobjid "
    "LEFT JOIN pg_namespace pn ON pn.oid = p.pronamespace "
    "WHERE r.ev_class = %s AND d.refobjid <> %s "
    "AND d.refclassid IN ('pg_class'::regclass, 'pg_proc'::regclass)"
)


def _dependencies(
    cur: Any, view_oid: int
) -> Tuple[Tuple[RelationRef, ...], Tuple[ColumnRead, ...], Tuple[FunctionRef, ...], bool]:
    """Relations, base-column reads and functions of the view, following
    nested views. A nested view's reads are attributed wholesale (every base
    column it reads): PostgreSQL records which of the nested view's output
    columns are used, not which base columns feed them."""
    relations: Set[RelationRef] = set()
    reads: Set[ColumnRead] = set()
    functions: Set[FunctionRef] = set()
    complete = True
    seen: Set[int] = {view_oid}
    pending: List[Tuple[int, int]] = [(view_oid, 0)]
    while pending:
        oid, depth = pending.pop()
        if depth > _MAX_VIEW_DEPTH:
            complete = False
            continue
        by_relation: Dict[int, Tuple[RelationRef, Set[Optional[str]]]] = {}
        for is_rel, ref, sub, nsp, rel, kind, att, fnsp, fname, fvol, fset in _rows(cur, _DEPS_SQL, (oid, oid)):
            if not is_rel:
                if fname is not None:
                    functions.add(FunctionRef(schema=str(fnsp), name=str(fname),
                                              volatility=_VOLATILITY.get(str(fvol)), returns_set=bool(fset)))
                continue
            if kind is None or str(kind) not in _RELKIND:
                continue  # sequences, composite types, indexes: not row sources
            relation = RelationRef(schema=str(nsp), name=str(rel), kind=_RELKIND[str(kind)])
            entry = by_relation.setdefault(int(ref), (relation, set()))
            entry[1].add(None if int(sub) == 0 or att is None else str(att))
        for ref, (relation, columns) in by_relation.items():
            relations.add(relation)
            if relation.kind == "view":
                if ref not in seen:
                    seen.add(ref)
                    pending.append((ref, depth + 1))
                continue
            named = {c for c in columns if c is not None}
            for column in named or {None}:
                reads.add(ColumnRead(schema=relation.schema, table=relation.name, column=column))
    return tuple(sorted(relations)), tuple(sorted(reads, key=_read_key)), tuple(
        sorted(functions, key=lambda f: (f.schema or "", f.name))), complete


def _read_key(read: ColumnRead) -> Tuple[str, str, str]:
    return (read.schema, read.table, read.column or "")


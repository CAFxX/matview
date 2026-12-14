"""PostgreSQL binder: a TEMP view (a plain view where the role lacks TEMP),
created inside an owned transaction that is always rolled back (DDL is
transactional: nothing is committed or visible to other sessions); canonical text from ``pg_get_viewdef`` under an empty
``search_path``; reads from ``pg_depend`` through ``pg_rewrite``; output types
from ``pg_attribute``.

``pg_depend`` does not tell a whole-row reference from naming the relation, and
lists neither inheritance children nor what a function body reads: those mark
the dependencies incomplete (an IMMUTABLE function reads no table by its
declaration, which the server does not enforce). The partitions of a
partitioned table, all levels, are read from ``pg_inherits`` and listed as
relations of kind ``partition``: a write to a partition changes the view."""

from __future__ import annotations

from dataclasses import dataclass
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
    # The start time as epoch seconds: its text form follows the session's
    # TimeZone and DateStyle, which the caller may have set.
    "SELECT version(), current_database(), extract(epoch FROM pg_postmaster_start_time())::text, "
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

_CAVEAT_WHOLE_ROW = "a whole-row reference: which columns it reads is not reported"
_CAVEAT_INHERITANCE = "a table with inheritance children is read: the children are not listed"
_CAVEAT_FUNCTIONS = "a user function that is not IMMUTABLE is called: relations its body reads are not listed"
_CAVEAT_DEPTH = f"views are nested more than {_MAX_VIEW_DEPTH} deep"
REMEDIES = {
    _CAVEAT_INHERITANCE: (
        "use declarative partitioning (CREATE TABLE ... PARTITION BY, then PARTITION OF) instead of INHERITS"
    ),
    _CAVEAT_FUNCTIONS: (
        "declare the function IMMUTABLE if its result depends on its arguments only, or read the tables in the "
        "view itself (a join or subquery) instead of in the function"
    ),
    _CAVEAT_DEPTH: "read the tables through fewer nested views",
}
_PSEUDO_TYPE_REMEDY = "cast the expression to a named composite type or to TEXT"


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
    if code in ("42501", "3F000"):  # 3F000: no schema selected to create in (empty search_path)
        return BindFailure.PRIVILEGE
    if code == "25006":
        return BindFailure.READ_ONLY
    if code in ("55P03", "57014", "40P01"):
        return BindFailure.TIMEOUT
    if code == "42P16" and "pseudo-type" in str(exc).lower():
        return BindFailure.UNSTORABLE_TYPE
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
        reason = _classify(exc)
        remedy = f"; {_PSEUDO_TYPE_REMEDY}" if reason == BindFailure.UNSTORABLE_TYPE else ""
        return CannotBind(reason, _common.message(exc) + remedy)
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
        return CannotBind(BindFailure.READ_ONLY, "the server is a hot standby: no view can be created")
    # One round trip: the registration settings, then bounded waits.
    pairs = session.settings + (("lock_timeout", _LOCK_TIMEOUT), ("statement_timeout", _STATEMENT_TIMEOUT))
    cur.execute("SELECT " + ", ".join("set_config(%s, %s, true)" for _ in pairs),
                tuple(v for pair in pairs for v in pair))
    name = _common.bind_object_name()
    # The body is the user's own text, spliced verbatim (it was checked to be
    # one statement): binding it as written is the point. A TEMP view needs
    # the TEMP privilege on the database; without it a plain view is created
    # (in the first schema of the search_path, which needs CREATE there) and
    # rolled back with the transaction, so a role lacking either privilege is
    # refused only when it has neither.
    cur.execute("SAVEPOINT matview_bind")
    try:
        ref = f'pg_temp."{name}"'
        cur.execute(f"CREATE TEMP VIEW {ref} AS {body}")
    except Exception as exc:
        if _classify(exc) != BindFailure.PRIVILEGE:
            raise
        cur.execute("ROLLBACK TO SAVEPOINT matview_bind")
        ref = f'"{name}"'
        cur.execute(f"CREATE VIEW {ref} AS {body}")
    oid = _rows(cur, "SELECT %s::regclass::oid", (ref,))[0][0]
    outputs = _outputs(cur, oid)
    if isinstance(outputs, CannotBind):
        return outputs
    deps = _dependencies(cur, oid)
    if deps.row_security:
        return CannotBind(BindFailure.ROW_LEVEL_SECURITY, _row_security_detail(deps.row_security))
    # Under an empty search_path the text qualifies every relation (and any
    # function or operator outside pg_catalog).
    canonical = str(_rows(cur, "SELECT set_config('search_path', '', true), pg_get_viewdef(%s::oid, false)",
                          (oid,))[0][1])
    shadowed = sorted(
        r.name for r in deps.relations if session.temp_relations and r.name.lower() in session.temp_relations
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
        relations=deps.relations,
        relations_complete=deps.relations_complete,
        base_reads=deps.reads,
        column_reads_complete=deps.columns_complete,
        functions=deps.functions,
        settings=session.settings,
        caveats=deps.caveats,
    )


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _row_security_detail(relations: Tuple[RelationRef, ...]) -> str:
    """Why a view over tables with row-level security enabled is refused, with
    the statement per table that removes the cause. Only the table's own flag
    counts: a view reads a partitioned table through its parent, whose
    policies apply, never through the partitions' own policies."""
    statements = "; ".join(f"ALTER TABLE {_quote(r.schema)}.{_quote(r.name)} DISABLE ROW LEVEL SECURITY"
                           for r in relations)
    return (
        "the definition reads "
        + ", ".join(f"{_quote(r.schema)}.{_quote(r.name)}" for r in relations)
        + " with row-level security enabled: the maintenance statements re-read the base rows as the writing "
        "role, so a writer that row security filters recomputes groups from a subset of the rows and the stored "
        "result stops equalling the live view; the statements that remove the cause (they remove the security "
        f"policy for every role: only run them if that is acceptable) are: {statements}"
    )


# A domain chain is followed to its base type; the collation stays the column's.
_OUTPUTS_SQL = (
    "WITH RECURSIVE d(attnum, attname, typid, typmod, coll) AS ("
    "SELECT a.attnum, a.attname, a.atttypid, a.atttypmod, a.attcollation FROM pg_attribute a "
    "WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped "
    "UNION ALL "
    "SELECT d.attnum, d.attname, t.typbasetype, t.typtypmod, d.coll "
    "FROM d JOIN pg_type t ON t.oid = d.typid WHERE t.typtype = 'd') "
    "SELECT d.attname, format_type(d.typid, d.typmod), "
    "CASE WHEN d.coll = 0 THEN NULL "
    "WHEN d.coll = 'pg_catalog.default'::regcollation THEN 'default' "
    "WHEN cn.nspname = 'pg_catalog' THEN quote_ident(co.collname) "
    "ELSE quote_ident(cn.nspname) || '.' || quote_ident(co.collname) END, "
    "bt.typtype = 'p' OR COALESCE(et.typtype = 'p', false) "
    "FROM d JOIN pg_type bt ON bt.oid = d.typid "
    "LEFT JOIN pg_type et ON et.oid = bt.typelem AND bt.typlen = -1 "
    "LEFT JOIN pg_collation co ON co.oid = d.coll "
    "LEFT JOIN pg_namespace cn ON cn.oid = co.collnamespace "
    "WHERE bt.typtype <> 'd' ORDER BY d.attnum"
)


def relation_outputs(cur: Any, relation: str) -> Union[Tuple[OutputColumn, ...], CannotBind]:
    """The columns of an existing relation (``relation`` is a quoted, possibly
    qualified name), read exactly as a bound view's outputs are."""
    oid = _rows(cur, "SELECT to_regclass(%s)::oid", (relation,))[0][0]
    if oid is None:
        return CannotBind(BindFailure.CATALOG_INCOMPLETE, f"relation {relation} does not exist")
    return _outputs(cur, int(oid))


def _outputs(cur: Any, view_oid: int) -> Union[Tuple[OutputColumn, ...], CannotBind]:
    outputs: List[OutputColumn] = []
    for att, typ, coll, pseudo in _rows(cur, _OUTPUTS_SQL, (view_oid,)):
        if pseudo:
            return CannotBind(
                BindFailure.UNSTORABLE_TYPE,
                f"column {str(att)!r} has pseudo-type {typ}, which no table column can have; {_PSEUDO_TYPE_REMEDY}",
            )
        outputs.append(OutputColumn(name=str(att), native_type=str(typ),
                                    collation=None if coll is None else str(coll), nullable=None))
    return tuple(outputs)


# ``:varattno 0`` in the rule's node tree is a whole-row Var.
_DEPS_SQL = (
    "SELECT d.refclassid = 'pg_class'::regclass, d.refobjid, d.refobjsubid, n.nspname, c.relname, c.relkind, "
    "a.attname, pn.nspname, p.proname, p.provolatile, p.proretset, "
    "position(':varattno 0 ' IN r.ev_action::text) > 0, "
    "c.relkind <> 'p' AND EXISTS (SELECT 1 FROM pg_inherits i WHERE i.inhparent = c.oid), "
    "c.relrowsecurity "
    "FROM pg_depend d JOIN pg_rewrite r ON d.classid = 'pg_rewrite'::regclass AND d.objid = r.oid "
    "LEFT JOIN pg_class c ON d.refclassid = 'pg_class'::regclass AND c.oid = d.refobjid "
    "LEFT JOIN pg_namespace n ON n.oid = c.relnamespace "
    "LEFT JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = d.refobjsubid AND d.refobjsubid > 0 "
    "LEFT JOIN pg_operator o ON d.refclassid = 'pg_operator'::regclass AND o.oid = d.refobjid "
    "LEFT JOIN pg_proc p ON p.oid = CASE WHEN d.refclassid = 'pg_proc'::regclass THEN d.refobjid "
    "ELSE o.oprcode::oid END "
    "LEFT JOIN pg_namespace pn ON pn.oid = p.pronamespace "
    "WHERE r.ev_class = %s AND d.refobjid <> %s "
    "AND d.refclassid IN ('pg_class'::regclass, 'pg_proc'::regclass, 'pg_operator'::regclass)"
)


@dataclass(frozen=True)
class _Dependencies:
    relations: Tuple[RelationRef, ...]
    row_security: Tuple[RelationRef, ...]
    reads: Tuple[ColumnRead, ...]
    functions: Tuple[FunctionRef, ...]
    relations_complete: bool
    columns_complete: bool
    caveats: Tuple[str, ...]


def _dependencies(cur: Any, view_oid: int) -> _Dependencies:
    """Relations, base-column reads and functions of the view, following
    nested views. A nested view's reads are attributed wholesale (every base
    column it reads): PostgreSQL records which of the nested view's output
    columns are used, not which base columns feed them."""
    relations: Set[RelationRef] = set()
    row_security: Set[RelationRef] = set()
    reads: Set[ColumnRead] = set()
    functions: Set[FunctionRef] = set()
    # Why the relations (True) or only their columns (False) are incomplete.
    gaps: Dict[str, bool] = {}
    seen: Set[int] = {view_oid}
    partitioned: Set[int] = set()
    pending: List[Tuple[int, int]] = [(view_oid, 0)]
    while pending:
        oid, depth = pending.pop()
        if depth > _MAX_VIEW_DEPTH:
            gaps[_CAVEAT_DEPTH] = True
            continue
        by_relation: Dict[int, Tuple[RelationRef, Set[Optional[str]]]] = {}
        for is_rel, ref, sub, nsp, rel, kind, att, fnsp, fname, fvol, fset, whole_row, children, rls in _rows(
            cur, _DEPS_SQL, (oid, oid)
        ):
            if whole_row:
                gaps[_CAVEAT_WHOLE_ROW] = False
            if not is_rel:
                if fname is not None:
                    functions.add(FunctionRef(schema=str(fnsp), name=str(fname),
                                              volatility=_VOLATILITY.get(str(fvol)), returns_set=bool(fset)))
                    if str(fnsp) != "pg_catalog" and str(fvol) != "i":
                        gaps[_CAVEAT_FUNCTIONS] = True
                continue
            if kind is None or str(kind) not in _RELKIND:
                continue  # sequences, composite types, indexes: not row sources
            if children:
                gaps[_CAVEAT_INHERITANCE] = True
            relation = RelationRef(schema=str(nsp), name=str(rel), kind=_RELKIND[str(kind)])
            if rls:
                row_security.add(relation)
            entry = by_relation.setdefault(int(ref), (relation, set()))
            entry[1].add(None if int(sub) == 0 or att is None else str(att))
        for ref, (relation, columns) in by_relation.items():
            relations.add(relation)
            if relation.kind == "partitioned table":
                partitioned.add(ref)
            if relation.kind == "view":
                if ref not in seen:
                    seen.add(ref)
                    pending.append((ref, depth + 1))
                continue
            named = {c for c in columns if c is not None}
            for column in named or {None}:
                reads.add(ColumnRead(schema=relation.schema, table=relation.name, column=column))
    relations |= _partitions(cur, partitioned)
    return _Dependencies(
        relations=tuple(sorted(relations)),
        row_security=tuple(sorted(row_security)),
        reads=tuple(sorted(reads, key=_read_key)),
        functions=tuple(sorted(functions, key=lambda f: (f.schema or "", f.name))),
        relations_complete=not any(gaps.values()),
        columns_complete=not gaps,
        caveats=tuple(sorted(gaps)),
    )


_PARTITIONS_SQL = (
    "WITH RECURSIVE tree(relid) AS ("
    "SELECT inhrelid FROM pg_inherits WHERE inhparent = ANY(%s) "
    "UNION SELECT i.inhrelid FROM pg_inherits i JOIN tree t ON i.inhparent = t.relid) "
    "SELECT n.nspname, c.relname FROM tree JOIN pg_class c ON c.oid = tree.relid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace"
)


def _partitions(cur: Any, parents: Set[int]) -> Set[RelationRef]:
    """Every partition, all levels, of the partitioned tables ``parents``
    (UNION ends the recursion: the partition tree has no cycle)."""
    if not parents:
        return set()
    return {RelationRef(schema=str(nsp), name=str(rel), kind="partition")
            for nsp, rel in _rows(cur, _PARTITIONS_SQL, (sorted(parents),))}


def _read_key(read: ColumnRead) -> Tuple[str, str, str]:
    return (read.schema, read.table, read.column or "")

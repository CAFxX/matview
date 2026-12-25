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

import weakref
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple, Union

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp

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
from matview.binding._pg_guc_output import check_guc_output_in_transaction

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
    # Before the search_path is emptied below: the session's own path decides it.
    code_path = _code_search_path(cur, deps)
    if isinstance(code_path, CannotBind):
        return code_path
    guc_output_error = check_guc_output_in_transaction(cur, body, _classify)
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
        code_search_path=code_path,
        guc_output_error=guc_output_error,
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


# The identity of a function whose body is source text (not internal or C code) and
# does not pin its own search_path (a ``BEGIN ATOMIC`` body is bound when the function
# is created, so it resolves nothing at run time): it resolves the names in its body through the
# path of whoever calls it, so it needs the path of the maintenance code to be the
# one the view was registered under. NULL for anything else.
_PIN_SQL = (
    "(SELECT substr(c, 13) FROM unnest(COALESCE({p}.proconfig, '{{}}'::text[])) c "
    "WHERE c LIKE 'search_path=%%' LIMIT 1)"
)

_BODY_SQL = (
    "CASE WHEN to_jsonb({p}) ->> 'prosqlbody' IS NULL AND {p}.prolang NOT IN (SELECT oid FROM pg_language WHERE lanname IN ('internal', 'c')) "
    "AND NOT EXISTS (SELECT 1 FROM unnest(COALESCE({p}.proconfig, '{{}}'::text[])) c "
    "WHERE c LIKE 'search_path=%%') "
    "THEN (SELECT quote_ident(nn.nspname) FROM pg_namespace nn WHERE nn.oid = {p}.pronamespace) "
    "|| '.' || quote_ident({p}.proname) || '(' || pg_get_function_identity_arguments({p}.oid) || ')' END"
)

# What a rule resolved by name outside pg_catalog: the function, operator, type or
# collation, with its schema (the server resolves such a name through the
# search_path again whenever the text is run).
_NAMED_OBJECTS_SQL = (
    "SELECT n.nspname, x.what, x.body, x.pin FROM pg_depend d JOIN pg_rewrite r ON d.classid = 'pg_rewrite'::regclass "
    "AND d.objid = r.oid "
    "CROSS JOIN LATERAL ("
    "SELECT p.pronamespace AS nsp, 'function ' || p.proname AS what, " + _BODY_SQL.format(p="p") + " AS body, "
    + _PIN_SQL.format(p="p") + " AS pin "
    "FROM pg_proc p WHERE d.refclassid = 'pg_proc'::regclass AND p.oid = d.refobjid "
    "UNION ALL SELECT p.pronamespace, 'function ' || p.proname, " + _BODY_SQL.format(p="sf") + ", "
    + _PIN_SQL.format(p="sf") + " "
    "FROM pg_proc p JOIN pg_aggregate g ON g.aggfnoid = p.oid JOIN pg_proc sf ON sf.oid IN ("
    "g.aggtransfn::oid, g.aggfinalfn::oid, g.aggcombinefn::oid, g.aggserialfn::oid, g.aggdeserialfn::oid, "
    "g.aggmtransfn::oid, g.aggminvtransfn::oid, g.aggmfinalfn::oid) "
    "WHERE d.refclassid = 'pg_proc'::regclass AND p.oid = d.refobjid "
    "UNION ALL SELECT o.oprnamespace, 'operator ' || o.oprname, " + _BODY_SQL.format(p="f") + ", "
    + _PIN_SQL.format(p="f") + " "
    "FROM pg_operator o LEFT JOIN pg_proc f ON f.oid = o.oprcode::oid "
    "WHERE d.refclassid = 'pg_operator'::regclass AND o.oid = d.refobjid "
    "UNION ALL SELECT t.typnamespace, 'type ' || t.typname, NULL, NULL FROM pg_type t "
    "WHERE d.refclassid = 'pg_type'::regclass AND t.oid = d.refobjid "
    "UNION ALL SELECT c.collnamespace, 'collation ' || c.collname, NULL, NULL FROM pg_collation c "
    "WHERE d.refclassid = 'pg_collation'::regclass AND c.oid = d.refobjid) x "
    "JOIN pg_namespace n ON n.oid = x.nsp "
    "WHERE r.ev_class = %s AND n.nspname <> 'pg_catalog'"
)

# The types of the columns of the relations given, and the types they are made of
# (domain bases, array elements, range and multirange parts, composite members),
# outside pg_catalog: generated code names them when it stages or compares rows.
_COLUMN_TYPES_SQL = (
    "WITH RECURSIVE ty(oid) AS ("
    "SELECT a.atttypid FROM pg_attribute a WHERE a.attrelid = ANY(%s) AND a.attnum > 0 AND NOT a.attisdropped "
    "UNION SELECT parts.oid FROM ty JOIN pg_type t ON t.oid = ty.oid "
    "CROSS JOIN LATERAL ("
    "SELECT t.typbasetype AS oid WHERE t.typtype = 'd' "
    "UNION ALL SELECT t.typelem WHERE t.typcategory = 'A' AND t.typelem <> 0 "
    "UNION ALL SELECT g.rngsubtype FROM pg_range g WHERE g.rngtypid = t.oid "
    "UNION ALL SELECT g.rngtypid FROM pg_range g WHERE g.rngmultitypid = t.oid "
    "UNION ALL SELECT a2.atttypid FROM pg_attribute a2 WHERE t.typtype = 'c' AND a2.attrelid = t.typrelid "
    "AND a2.attnum > 0 AND NOT a2.attisdropped) parts) "
    "SELECT DISTINCT n.nspname, 'type ' || t.typname FROM ty JOIN pg_type t ON t.oid = ty.oid "
    "JOIN pg_namespace n ON n.oid = t.typnamespace WHERE n.nspname <> 'pg_catalog'"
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
    # Oids of the view and every relation it reads, nested views included.
    relation_oids: Tuple[int, ...] = ()
    # (schema, description) of every function, operator, type and collation outside
    # pg_catalog that the definition resolved by name (the nested views' too).
    named_objects: Tuple[Tuple[str, str], ...] = ()
    # Signatures of the functions among them whose source-text body resolves names
    # through the caller's search_path (no search_path of their own).
    unpinned_functions: Tuple[str, ...] = ()
    # (description, search_path setting) of the functions among them that pin their own.
    pinned_paths: Tuple[Tuple[str, str], ...] = ()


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
    named_objects: Set[Tuple[str, str]] = set()
    unpinned: Set[str] = set()
    pinned_paths: Set[Tuple[str, str]] = set()
    oids: Set[int] = {view_oid}
    pending: List[Tuple[int, int]] = [(view_oid, 0)]
    while pending:
        oid, depth = pending.pop()
        if depth > _MAX_VIEW_DEPTH:
            gaps[_CAVEAT_DEPTH] = True
            continue
        for nsp, what, body, pin in _rows(cur, _NAMED_OBJECTS_SQL, (oid,)):
            named_objects.add((str(nsp), str(what)))
            if body is not None:
                unpinned.add(str(body))
            if pin is not None:
                pinned_paths.add((f"{what} of {nsp}", str(pin)))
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
        oids.update(by_relation)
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
        relation_oids=tuple(sorted(oids)),
        named_objects=tuple(sorted(named_objects)),
        unpinned_functions=tuple(sorted(unpinned)),
        pinned_paths=tuple(sorted(pinned_paths)),
        relations=tuple(sorted(relations)),
        row_security=tuple(sorted(row_security)),
        reads=tuple(sorted(reads, key=_read_key)),
        functions=tuple(sorted(functions, key=lambda f: (f.schema or "", f.name))),
        relations_complete=not any(gaps.values()),
        columns_complete=not gaps,
        caveats=tuple(sorted(gaps)),
    )



# Who can put objects into a schema: for the schema's owner and for every grantee of
# CREATE in its ACL (``oid`` 0 is PUBLIC), the login roles that are members of it (a
# member can ``SET ROLE`` to it whether or not it inherits its privileges) and are
# neither superusers nor the registering role or a member of it (those can do
# anything the registering role can). The owner can always grant itself CREATE, so it
# counts whether or not the ACL lists it. ``pg_database_owner`` has the database
# owner as its member.
_CREATORS_SQL = (
    "SELECT n.nspname, pw.oid = 0, pw.oid = n.nspowner, "
    "CASE pw.oid WHEN 0 THEN 'PUBLIC' ELSE pg_get_userbyid(pw.oid) END, "
    "COALESCE((SELECT array_agg(r.rolname::text ORDER BY r.rolname) FROM pg_roles r "
    "WHERE r.rolcanlogin AND NOT r.rolsuper "
    "AND NOT pg_has_role(r.oid, current_user, 'MEMBER') AND NOT pg_has_role(r.oid, session_user, 'MEMBER') "
    "AND (pw.oid = 0 OR pg_has_role(r.oid, pw.oid, 'MEMBER'))), '{}'::text[]) "
    "FROM pg_namespace n CROSS JOIN LATERAL ("
    "SELECT n.nspowner AS oid UNION "
    "SELECT a.grantee FROM aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) a "
    "WHERE a.privilege_type = 'CREATE') pw "
    "WHERE n.nspname = ANY(%s) AND NOT EXISTS (SELECT 1 FROM pg_roles q WHERE q.oid = pw.oid AND q.rolsuper)"
)

_OWN_SCHEMA_REASON = "the view's maintenance tables and functions are created there"


@dataclass(frozen=True)
class _Creators:
    """Why other roles can create objects in a schema: ``public`` (PUBLIC has CREATE)
    or the roles ``who`` (login roles) that are members of ``holder``, the schema's
    owner (``owner``) or a grantee of CREATE."""

    holder: str
    owner: bool
    public: bool
    who: Tuple[str, ...]


def _code_search_path(cur: Any, deps: _Dependencies) -> Union[Tuple[str, ...], CannotBind]:
    """The schemas generated code resolves names in, after ``pg_catalog`` and
    before ``pg_temp``: the registering session's effective schemas that no
    other role can create objects in.

    The server calls the candidate whose argument types match a call exactly,
    wherever it sits on the path, so a schema others can create in lets them
    replace a catalog function or operator that a call matches only through an
    implicit conversion (``lower(varchar)`` beside ``lower(text)``). A schema
    left out of the path cannot do it; one the generated code needs (the one
    it creates its objects in, and those that hold a function, operator, type
    or collation the view resolved by name) cannot be left out, so the view is
    refused while another role can create in it. So is a view calling a function
    whose body resolves names through the caller's path, when a schema has to be
    left out: the body would resolve differently than it does for the live view.
    A function that pins a search_path of its own makes the schemas of that path
    needed too: its body is called with them, by the live view as by the
    maintenance code."""
    # The session's own order is kept, an explicit pg_catalog included: a function of an
    # earlier schema may shadow a catalog one for the live view too.
    effective = [
        str(s)
        for s in _rows(cur, "SELECT current_schemas(false)::text[]")[0][0]
        if not str(s).startswith("pg_temp")
    ]
    searched = [s for s in effective if s != "pg_catalog"]
    if not searched:
        return ()
    needed: Dict[str, List[str]] = {searched[0]: [_OWN_SCHEMA_REASON]}
    # A name the definition resolved to an object of a schema off the path is deparsed
    # qualified, but an implicit conversion is dropped from the text, so an exact-match
    # overload planted there is chosen as well: every schema of a named object counts.
    for schema, what in deps.named_objects:
        if schema != "pg_catalog":
            needed.setdefault(schema, []).append(f"the view uses {what}")
    for nsp, what in _rows(cur, _COLUMN_TYPES_SQL, (list(deps.relation_oids),)):
        if str(nsp) in searched:
            needed.setdefault(str(nsp), []).append(f"the view uses {what}")
    for signature in deps.unpinned_functions:
        for schema in searched:
            needed.setdefault(schema, []).append(
                f"the view calls {signature}, whose body resolves names through the search_path of its caller")
    for what, setting in deps.pinned_paths:
        for schema in _setting_schemas(cur, setting):
            needed.setdefault(schema, []).append(f"the view calls {what}, which runs with search_path {setting}")
    creators = _creators(cur, sorted({*searched, *needed}))
    # A view calling a function with an unpinned body needs every schema the registering
    # session searches, so any creatable one among them is a reason to refuse.
    refused = [s for s in needed if s in creators]
    if refused:
        return CannotBind(
            BindFailure.CREATABLE_SCHEMA,
            _creatable_schema_detail(
                refused, needed, creators, _registrar(cur), deps.unpinned_functions,
                [s for s in searched if s not in creators],
            ),
        )
    return tuple(s for s in effective if s not in creators)


def _setting_schemas(cur: Any, setting: str) -> List[str]:
    """The existing schemas a ``search_path`` setting names (the server expands
    ``$user``, drops what does not exist and reads the quoting), leaving the
    transaction's own setting as it was."""
    saved = str(_rows(cur, "SELECT current_setting('search_path')")[0][0])
    try:
        names = _rows(cur, "SELECT set_config('search_path', %s, true), current_schemas(false)::text[]", (setting,))[0][1]
    finally:
        cur.execute("SELECT set_config('search_path', %s, true)", (saved,))
    return [str(n) for n in names if str(n) != "pg_catalog" and not str(n).startswith("pg_temp")]


def _creators(cur: Any, schemas: Sequence[str]) -> Dict[str, List[_Creators]]:
    """Why other roles can create objects in each of ``schemas`` that they can."""
    creators: Dict[str, List[_Creators]] = {}
    for nsp, public, owner, holder, who in _rows(cur, _CREATORS_SQL, (list(schemas),)):
        if public or who:
            creators.setdefault(str(nsp), []).append(_Creators(str(holder), bool(owner), bool(public), tuple(map(str, who))))
    return creators


def creatable_schemas(cur: Any, schemas: Sequence[str]) -> FrozenSet[str]:
    """The members of ``schemas`` that another role can create objects in."""
    return frozenset(_creators(cur, [s for s in schemas if s != "pg_catalog" and not s.startswith("pg_temp")]))


def _registrar(cur: Any) -> str:
    return str(_rows(cur, "SELECT current_user::text")[0][0])


def _creatable_schema_detail(
    refused: List[str],
    needed: Dict[str, List[str]],
    creators: Dict[str, List[_Creators]],
    registrar: str,
    unpinned: Tuple[str, ...],
    trusted: List[str],
) -> str:
    """The refusal text: who can create where, and the alternatives that end it, each with
    what it costs (they are alternatives, not a sequence: any one is enough for its schema)."""
    parts: List[str] = []
    options: List[str] = []
    for schema in refused:
        who: List[str] = []
        for c in creators[schema]:
            who.extend(["every role (PUBLIC)"] if c.public else [_quote(w) for w in c.who])
            if c.public:
                options.append(f"REVOKE CREATE ON SCHEMA {_quote(schema)} FROM PUBLIC (no role without its own grant "
                               "can create there any more)")
            elif c.owner:
                options.append(f"ALTER SCHEMA {_quote(schema)} OWNER TO {_quote(registrar)} (the owner, which can "
                               "always grant itself CREATE, loses the schema)")
            else:
                options.append(f"REVOKE CREATE ON SCHEMA {_quote(schema)} FROM {_quote(c.holder)} (that role can no "
                               "longer create there)")
        reasons = sorted(set(needed[schema]))
        parts.append(f"{', '.join(dict.fromkeys(who))} can create objects in {_quote(schema)}, which its maintenance "
                     f"code depends on ({'; '.join(reasons[:3])}{'; ...' if len(reasons) > 3 else ''})")
    if unpinned and trusted:
        path = ", ".join(_quote(s) for s in trusted)
        options.append(
            "give each function whose body uses its caller's path one of its own, limited to the schemas nobody else "
            "can create in (both the view and the maintenance code then resolve its body there; names the body "
            "finds in the other schemas stop resolving): "
            + "; ".join(f"ALTER FUNCTION {sig} SET search_path = {path}" for sig in unpinned)
        )
    return (
        "; ".join(parts)
        + ". A role that creates there a function or operator whose argument types match a call exactly (for "
        "example lower(varchar) beside the catalog's lower(text), or =(integer, bigint)) is called instead of the "
        "object the view resolved to at registration, so the stored result stops equalling the live view. Run as the "
        "schema owner or a superuser, and choose by what each costs: " + "; or ".join(dict.fromkeys(options))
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


def _server_identifier_spellings(
    conn: Any, candidates: Sequence[str]
) -> Optional[Dict[str, str]]:
    """Ask the live PostgreSQL server for each candidate's ``::name::text``
    spelling, using a savepoint whenever the connection is not autocommit.
    On any driver/encoding error, roll back to the savepoint and return
    ``None`` so the caller fails open to its original text without aborting
    the caller's transaction."""
    raw = _common._innermost(conn)
    # An autocommit connection may still hold the caller's explicit BEGIN.
    guarded = getattr(raw, "autocommit", False) is not True or _common.dbapi_transaction_state(conn) is True
    with _common.restoring_idle_caller(conn):
        cur = raw.cursor()
        try:
            if guarded:
                cur.execute("SAVEPOINT __mv_canon_ident")
            cur.execute(
                "SELECT val, val::name::text FROM unnest(%s::text[]) AS t(val)",
                (list(candidates),),
            )
            result = {str(r[0]): str(r[1]) for r in (cur.fetchall() or [])}
            if guarded:
                cur.execute("RELEASE SAVEPOINT __mv_canon_ident")
            return result
        except Exception:
            if guarded:
                try:
                    cur.execute("ROLLBACK TO SAVEPOINT __mv_canon_ident")
                    cur.execute("RELEASE SAVEPOINT __mv_canon_ident")
                except Exception:
                    pass
            return None
        finally:
            cur.close()


# ``max_identifier_length`` is fixed when the server is built (NAMEDATALEN) and cannot be set, so a connection
# asks once: every registration reads it, and each read is a statement (three inside a savepoint).
_MAX_IDENTIFIER_LENGTH: "weakref.WeakKeyDictionary[Any, int]" = weakref.WeakKeyDictionary()


def _server_max_identifier_length(conn: Any) -> Optional[int]:
    """The live PostgreSQL server's ``max_identifier_length``, read once per connection (savepoint-protected
    when not autocommit); ``None`` when it cannot be read (not cached)."""
    raw = _common._innermost(conn)
    try:
        cached = _MAX_IDENTIFIER_LENGTH.get(raw)
    except TypeError:  # a connection object that cannot be weakly referenced is asked every time
        cached = None
    if cached is not None:
        return cached
    length = _read_max_identifier_length(conn, raw)
    if length is not None:
        try:
            _MAX_IDENTIFIER_LENGTH[raw] = length
        except TypeError:
            pass
    return length


def _read_max_identifier_length(conn: Any, raw: Any) -> Optional[int]:
    # An autocommit connection may still hold the caller's explicit BEGIN.
    guarded = getattr(raw, "autocommit", False) is not True or _common.dbapi_transaction_state(conn) is True
    with _common.restoring_idle_caller(conn):
        cur = raw.cursor()
        try:
            if guarded:
                cur.execute("SAVEPOINT __mv_canon_ident")
            cur.execute("SELECT current_setting('max_identifier_length')::int")
            row = cur.fetchone()
            if guarded:
                cur.execute("RELEASE SAVEPOINT __mv_canon_ident")
            return int(row[0]) if row and row[0] is not None else 63
        except Exception:
            if guarded:
                try:
                    cur.execute("ROLLBACK TO SAVEPOINT __mv_canon_ident")
                    cur.execute("RELEASE SAVEPOINT __mv_canon_ident")
                except Exception:
                    pass
            return None
        finally:
            cur.close()


def canonicalize_overlong_identifiers(conn: Any, sql: str) -> str:
    """Normalize PostgreSQL SQL identifiers exceeding the server's
    ``max_identifier_length`` using the live server's own ``::name::text`` cast
    (honoring the database's actual ``server_encoding`` and compiled
    ``NAMEDATALEN``).

    Rewrites only ``sqlglot.exp.Identifier`` AST spans whose server-canonical
    spelling differs from the written identifier, formatting each replacement
    through ``sqlglot.exp.Identifier.sql(dialect="postgres")``. Returns ``sql``
    unchanged if the connection is not PostgreSQL, if ``sql`` does not parse,
    if no identifier can exceed ``max_identifier_length``, or if the probe fails.
    """
    if not sql or _common.driver_family(conn) != "postgres":
        return sql
    try:
        trees = sqlglot.parse(sql, read="postgres")
    except sqlglot.errors.SqlglotError:
        return sql
    idents: List[Tuple[int, int, str, bool]] = []
    for tree in trees:
        if tree is None:
            continue
        for ident in tree.find_all(sqlglot_exp.Identifier):
            start, end = ident.meta.get("start"), ident.meta.get("end")
            if start is not None and end is not None:
                idents.append((start, end + 1, ident.name, bool(ident.args.get("quoted"))))
    if not idents:
        return sql
    max_len = _server_max_identifier_length(conn)
    if max_len is None:
        return sql
    # ASCII is 1 byte in every PostgreSQL server encoding; non-ASCII characters
    # can take more bytes than in UTF-8 (e.g. EUC_JP/EUC_TW), so let the server
    # decide every non-ASCII or >max_len identifier.
    candidates = list(
        dict.fromkeys(
            name for _, _, name, _ in idents if len(name) > max_len or not name.isascii()
        )
    )
    if not candidates:
        return sql
    trunc_map = _server_identifier_spellings(conn, candidates)
    if trunc_map is None:
        return sql
    spans: Dict[Tuple[int, int], str] = {}
    for start, end, name, quoted in idents:
        trunc = trunc_map.get(name)
        if trunc is None or trunc == name:
            continue
        repl = sqlglot_exp.Identifier(this=trunc, quoted=quoted).sql(dialect="postgres")
        spans[(start, end)] = repl
    if not spans:
        return sql
    for (start, end), repl in sorted(spans.items(), reverse=True):
        sql = sql[:start] + repl + sql[end:]
    return sql


def canonicalize_identifier(conn: Any, name: str) -> str:
    """Truncate a single PostgreSQL identifier string using the live server's
    ``::name::text`` cast (savepoint-protected, fails open to ``name``)."""
    if not name or _common.driver_family(conn) != "postgres":
        return name
    trunc_map = _server_identifier_spellings(conn, (name,))
    if trunc_map is None:
        return name
    return trunc_map.get(name, name)

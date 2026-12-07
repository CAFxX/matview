"""MySQL/MariaDB binder.

There are no temporary views and DDL autocommits, so the binder creates a
uniquely named ``SQL SECURITY INVOKER`` view in the registration session's
default database and drops it on every path. Its name embeds the server time
of creation: a view orphaned by a crashed client is dropped by the next bind
in that schema once it is ``STALE_BIND_VIEW_SECONDS`` old (every statement of
a bind is bounded by ``lock_wait_timeout`` and the statement time limit).

Output types and collations come from ``information_schema.COLUMNS``; the
canonical text from ``information_schema.VIEWS``; relations from
``VIEW_TABLE_USAGE`` (MySQL 8.0.13+) or the canonical text (MariaDB, which
lacks it); column reads from the canonical text, which qualifies every column.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple, Union

from matview.binding import (
    STALE_BIND_VIEW_SECONDS,
    BindFailure,
    BoundView,
    CannotBind,
    ColumnRead,
    FunctionRef,
    OutputColumn,
    RegistrationSession,
    RelationRef,
)
from matview.binding import _common, _text_deps

_COMMON_SETTINGS = (
    "sql_mode",
    "character_set_client",
    "character_set_connection",
    "collation_connection",
    "div_precision_increment",
    "group_concat_max_len",
)
_MYSQL_SETTINGS = _COMMON_SETTINGS + ("default_collation_for_utf8mb4",)
_MARIADB_SETTINGS = _COMMON_SETTINGS + ("old_mode",)

_LOCK_WAIT_TIMEOUT_SECONDS = 10
_STATEMENT_LIMIT_SECONDS = 60
_MAX_VIEW_DEPTH = 64

_PRIVILEGE_ERRORS = {1044, 1045, 1142, 1143, 1227, 1370}
_READ_ONLY_ERRORS = {1290, 1792, 1836}
_TIMEOUT_ERRORS = {1205, 1213, 3024, 1969}
_SESSION_ERRORS = {1352}

_CLIENT_MULTI_STATEMENTS = 1 << 16
_CAVEAT_TEMP_TABLES = (
    "temporary tables of the registering session are not listed by this engine: one that shadows a dependency "
    "is not detected"
)


def _quote(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def _rows(cur: Any, query: str, params: Optional[Tuple[Any, ...]] = None) -> List[Tuple[Any, ...]]:
    cur.execute(query, params)
    return list(cur.fetchall())


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, (bytes, bytearray)) else str(value)


def _engine_of(version: str) -> str:
    return "mariadb" if "mariadb" in version.lower() else "mysql"


def _version_tuple(version: str) -> Tuple[int, ...]:
    head = version.split("-")[0]
    parts: List[int] = []
    for piece in head.split(".")[:3]:
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def _identity(cur: Any, engine: str) -> Tuple[str, ...]:
    uuid_expr = "@@server_uuid" if engine == "mysql" else "''"
    row = _rows(cur, f"SELECT VERSION(), @@hostname, @@port, @@server_id, {uuid_expr}")[0]
    return tuple(_text(v) for v in row)


def capture_session(conn: Any, engine: str) -> Union[RegistrationSession, CannotBind]:
    busy = _common.caller_is_idle(conn)
    if busy is not None:
        return busy
    try:
        cur = conn.cursor()
        try:
            version = _text(_rows(cur, "SELECT VERSION()")[0][0])
            engine = _engine_of(version)
            identity = _identity(cur, engine)
            names = _MYSQL_SETTINGS if engine == "mysql" else _MARIADB_SETTINGS
            values = _rows(cur, "SELECT " + ", ".join(f"@@SESSION.{n}" for n in names))[0]
            database = _rows(cur, "SELECT DATABASE()")[0][0]
            temp: Optional[frozenset[str]] = None
            if engine == "mariadb" and _version_tuple(version) >= (11, 2):
                temp = frozenset(
                    _text(r[0]).lower()
                    for r in _rows(cur, "SELECT TABLE_NAME FROM information_schema.TABLES "
                                        "WHERE TABLE_TYPE = 'TEMPORARY'")
                )
        finally:
            cur.close()
    except Exception as exc:  # a failed read is reported, never guessed around
        _restore_caller(conn)
        return CannotBind(BindFailure.CONNECTION, f"could not read the session settings: {_common.message(exc)}")
    _restore_caller(conn)
    return RegistrationSession(
        engine=engine,
        server_version=version,
        identity=identity,
        settings=tuple(zip(names, (_text(v) for v in values))),
        default_schema=None if database is None else _text(database),
        temp_relations=temp,
    )


def _restore_caller(conn: Any) -> None:
    try:
        _common.end_caller_read(conn)
    except Exception:  # a broken caller connection stays broken; nothing of ours is in it
        pass


def _classify(exc: BaseException) -> BindFailure:
    args = getattr(exc, "args", ())
    code = args[0] if args and isinstance(args[0], int) else None
    if code is None:
        return BindFailure.CONNECTION
    if code in _PRIVILEGE_ERRORS:
        return BindFailure.PRIVILEGE
    if code in _READ_ONLY_ERRORS:
        return BindFailure.READ_ONLY
    if code in _TIMEOUT_ERRORS:
        return BindFailure.TIMEOUT
    if code in _SESSION_ERRORS:
        return BindFailure.SESSION_DEPENDENT
    if 2000 <= code < 3000:
        return BindFailure.CONNECTION
    return BindFailure.REJECTED


def _set_autocommit(conn: Any) -> None:
    attr = getattr(conn, "autocommit", None)
    if callable(attr):
        attr(True)  # PyMySQL / mysqlclient
    else:
        conn.autocommit = True  # mysql-connector, MariaDB Connector/Python


def bind(conn: Any, session: RegistrationSession, body: str) -> Union[BoundView, CannotBind]:
    if session.default_schema is None:
        return CannotBind(
            BindFailure.SESSION_DEPENDENT,
            "the registering session has no default database, where the bind view and unqualified names live",
        )
    if int(getattr(conn, "client_flag", 0) or 0) & _CLIENT_MULTI_STATEMENTS:
        return CannotBind(BindFailure.CONNECTION, "the owned connection allows multi-statements")
    try:
        _set_autocommit(conn)
        cur = conn.cursor()
    except Exception as exc:  # an unusable owned connection
        return CannotBind(BindFailure.CONNECTION, _common.message(exc))
    # Set once the view may exist: after a successful CREATE, or after a
    # CREATE whose outcome is unknown (the connection failed during it).
    view_name: Optional[str] = None
    try:
        try:
            prepared = _prepare(cur, session)
            if isinstance(prepared, CannotBind):
                return prepared
            candidate = _common.bind_object_name(prepared)
            # Probe DROP first (no object exists yet): a user who may create
            # but not drop would otherwise leave the view behind.
            cur.execute(f"DROP VIEW IF EXISTS {_quote(candidate)}")
            try:
                cur.execute(f"CREATE SQL SECURITY INVOKER VIEW {_quote(candidate)} AS {body}")
            except Exception as exc:
                if _classify(exc) == BindFailure.CONNECTION:
                    view_name = candidate
                raise
            view_name = candidate
            result: Union[BoundView, CannotBind] = _read_back(cur, session, view_name)
        except Exception as exc:  # every engine error becomes an explicit outcome
            result = CannotBind(_classify(exc), _common.message(exc))
        if view_name is not None:
            try:
                cur.execute(f"DROP VIEW IF EXISTS {_quote(view_name)}")
            except Exception as exc:  # the orphan is swept by a later bind (STALE_BIND_VIEW_SECONDS)
                return CannotBind(
                    BindFailure.CLEANUP_FAILED,
                    f"view {session.default_schema}.{view_name} could not be dropped ({_common.message(exc)}); "
                    f"a bind in that schema drops it after {STALE_BIND_VIEW_SECONDS} s",
                )
        return result
    finally:
        try:
            cur.close()
        except Exception:  # the connection is closed by bind_view next
            pass


def _prepare(cur: Any, session: RegistrationSession) -> Union[int, CannotBind]:
    """Check the server, apply the registration settings, sweep orphans;
    return the server's UNIX time for the bind view's name."""
    uuid_expr = "@@server_uuid" if session.engine == "mysql" else "''"
    row = _rows(cur, f"SELECT VERSION(), @@hostname, @@port, @@server_id, {uuid_expr}, @@GLOBAL.read_only, "
                     "UNIX_TIMESTAMP()")[0]
    if tuple(_text(v) for v in row[:5]) != session.identity:
        return CannotBind(BindFailure.CONNECTION_MISMATCH,
                          "the owned connection reaches another server than the registration session")
    # MariaDB 12 reports read_only as an enum (OFF, ON, NO_LOCK, ...).
    if _text(row[5]).upper() not in ("0", "OFF"):
        return CannotBind(BindFailure.READ_ONLY, "the server is read-only (a replica?): no view can be created")
    now = int(row[6])
    limit = ("max_statement_time", _STATEMENT_LIMIT_SECONDS) if session.engine == "mariadb" else (
        "max_execution_time", _STATEMENT_LIMIT_SECONDS * 1000)
    # One round trip. Integer variables reject a quoted value, and every
    # captured value is text.
    assignments = list(session.settings) + [("lock_wait_timeout", str(_LOCK_WAIT_TIMEOUT_SECONDS)),
                                            (limit[0], str(limit[1]))]
    cur.execute("SET " + ", ".join(f"SESSION {name} = %s" for name, _ in assignments),
                tuple(int(v) if v.isdigit() else v for _, v in assignments))
    assert session.default_schema is not None
    cur.execute(f"USE {_quote(session.default_schema)}")
    _sweep_orphans(cur, now)
    return now


def _sweep_orphans(cur: Any, now: int) -> None:
    pattern = _common.BIND_OBJECT_PREFIX.replace("_", "\\_") + "%"
    for (raw,) in _rows(cur, "SELECT TABLE_NAME FROM information_schema.VIEWS "
                             "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME LIKE %s", (pattern,)):
        view_name = _text(raw)
        stamp = view_name[len(_common.BIND_OBJECT_PREFIX):].partition("_")[0]
        if stamp.isdigit() and now - int(stamp) > STALE_BIND_VIEW_SECONDS:
            try:
                cur.execute(f"DROP VIEW IF EXISTS {_quote(view_name)}")
            except Exception:  # another session's orphan we may not drop: left for a privileged bind
                pass


def _read_back(cur: Any, session: RegistrationSession, view_name: str) -> Union[BoundView, CannotBind]:
    schema = session.default_schema
    assert schema is not None
    rows = _rows(cur, "SELECT VIEW_DEFINITION FROM information_schema.VIEWS "
                      "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s", (schema, view_name))
    if not rows or not rows[0][0]:
        return CannotBind(BindFailure.PRIVILEGE, "information_schema.VIEWS does not show the bind view's definition")
    canonical = _text(rows[0][0])
    outputs = tuple(
        OutputColumn(name=_text(n), native_type=_text(t), collation=None if c is None else _text(c),
                     nullable=_text(nl) == "YES")
        for n, t, c, nl in _rows(
            cur,
            "SELECT COLUMN_NAME, COLUMN_TYPE, COLLATION_NAME, IS_NULLABLE FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
            (schema, view_name),
        )
    )
    if not outputs:
        return CannotBind(BindFailure.CATALOG_INCOMPLETE, "information_schema.COLUMNS lists no column of the view")
    walked = _walk(cur, session, view_name, canonical)
    if isinstance(walked, CannotBind):
        return walked
    relations, reads, complete = walked
    functions = _functions(cur, session, view_name)
    caveats: Tuple[str, ...] = ()
    if session.temp_relations is None:
        caveats = (_CAVEAT_TEMP_TABLES,)
    else:
        shadowed = sorted(r.name for r in relations if r.name.lower() in session.temp_relations)
        if shadowed:
            return CannotBind(
                BindFailure.SESSION_DEPENDENT,
                f"the registering session has temporary tables named {', '.join(shadowed)}, which shadow the "
                "dependencies of its own reads",
            )
    return BoundView(
        engine=session.engine,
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


def _kinds(cur: Any, keys: Set[Tuple[str, str]]) -> Dict[Tuple[str, str], str]:
    """``table`` or ``view`` for each (schema, name) that exists, in one query."""
    if not keys:
        return {}
    ordered = sorted(keys)
    match = " OR ".join("(TABLE_SCHEMA = %s AND TABLE_NAME = %s)" for _ in ordered)
    out: Dict[Tuple[str, str], str] = {}
    for schema, name, kind in _rows(cur, f"SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE FROM information_schema.TABLES "
                                         f"WHERE {match}", tuple(v for key in ordered for v in key)):
        key = (_text(schema), _text(name))
        if key in keys:
            out[key] = "view" if _text(kind).upper() in ("VIEW", "SYSTEM VIEW") else "table"
    return out


def _walk(
    cur: Any, session: RegistrationSession, view_name: str, canonical: str
) -> Union[Tuple[Tuple[RelationRef, ...], Tuple[ColumnRead, ...], bool], CannotBind]:
    """Relations and base-column reads, following nested views (whose base
    reads are attributed wholesale, as on PostgreSQL)."""
    assert session.default_schema is not None
    relations: Set[RelationRef] = set()
    reads: Set[ColumnRead] = set()
    complete = True
    seen: Set[Tuple[str, str]] = {(session.default_schema, view_name)}
    pending: List[Tuple[str, str, int]] = [(session.default_schema, canonical, 0)]
    usage: Set[Tuple[str, str]] = set()
    while pending:
        schema, text, depth = pending.pop()
        if depth > _MAX_VIEW_DEPTH:
            complete = False
            continue
        found = _text_deps.qualified_reads(text, "mysql", schema)
        if found is None:
            if session.engine == "mariadb":
                return CannotBind(BindFailure.CATALOG_INCOMPLETE,
                                  "MariaDB reports no view dependencies and the canonical text could not be parsed")
            found = _text_deps.TextReads(relations=frozenset(), reads=frozenset(), complete=False)
        keys = set(found.relations) | {(s, t) for s, t, _ in found.reads}
        kinds = _kinds(cur, keys)
        complete = complete and found.complete and set(kinds) == keys
        if session.engine == "mysql" and depth == 0:
            usage = {(_text(s), _text(t)) for s, t in _rows(
                cur, "SELECT TABLE_SCHEMA, TABLE_NAME FROM information_schema.VIEW_TABLE_USAGE "
                     "WHERE VIEW_SCHEMA = %s AND VIEW_NAME = %s", (schema, view_name))}
        for key in keys:
            kind = kinds.get(key)
            if kind is None:
                continue  # unknown to information_schema: already marked incomplete
            relations.add(RelationRef(schema=key[0], name=key[1], kind=kind))
            if kind == "view" and key not in seen:
                seen.add(key)
                rows = _rows(cur, "SELECT VIEW_DEFINITION FROM information_schema.VIEWS "
                                  "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s", key)
                if not rows or not rows[0][0]:
                    return CannotBind(BindFailure.PRIVILEGE,
                                      f"the definition of view {key[0]}.{key[1]} is not visible (SHOW VIEW)")
                pending.append((key[0], _text(rows[0][0]), depth + 1))
        for s, t, c in found.reads:
            if kinds.get((s, t)) == "table":
                reads.add(ColumnRead(schema=s, table=t, column=c))
    # VIEW_TABLE_USAGE (MySQL) is a cross-check only: MySQL 8.4 lists the
    # ALIAS of a view read through an alias (``m1_w w`` gives ``w``), so the
    # canonical text names the relations. A listed name that is a real
    # relation the walk did not reach means the text analysis missed one.
    walked = {(r.schema, r.name) for r in relations}
    if set(_kinds(cur, usage - walked)):
        complete = False
    return (tuple(sorted(relations)), tuple(sorted(reads, key=lambda r: (r.schema, r.table, r.column or ""))),
            complete)


def _functions(cur: Any, session: RegistrationSession, view_name: str) -> Tuple[FunctionRef, ...]:
    if session.engine != "mysql":
        return ()  # MariaDB has no VIEW_ROUTINE_USAGE
    out: List[FunctionRef] = []
    for schema, name, deterministic in _rows(
        cur,
        "SELECT u.SPECIFIC_SCHEMA, u.SPECIFIC_NAME, r.IS_DETERMINISTIC FROM information_schema.VIEW_ROUTINE_USAGE u "
        "LEFT JOIN information_schema.ROUTINES r ON r.ROUTINE_SCHEMA = u.SPECIFIC_SCHEMA "
        "AND r.ROUTINE_NAME = u.SPECIFIC_NAME AND r.ROUTINE_TYPE = 'FUNCTION' "
        "WHERE u.TABLE_SCHEMA = %s AND u.TABLE_NAME = %s",
        (session.default_schema, view_name),
    ):
        volatility = None if deterministic is None else ("deterministic" if _text(deterministic) == "YES"
                                                         else "volatile")
        out.append(FunctionRef(schema=_text(schema), name=_text(name), volatility=volatility, returns_set=False))
    return tuple(sorted(out, key=lambda f: (f.schema or "", f.name)))


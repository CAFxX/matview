"""MySQL/MariaDB binder.

There are no temporary views and DDL autocommits, so the binder creates a
uniquely named ``SQL SECURITY INVOKER`` view in the registration session's
default database and drops it on every path. A view left behind by a crashed
client is never dropped by another bind, since nothing proves whose it is: once
``STALE_BIND_VIEW_SECONDS`` old (by the server time in its name) later binds in
that schema report it as a caveat.

Output types and collations come from ``information_schema.COLUMNS``; the
canonical text from ``information_schema.VIEWS``; relations from
``VIEW_TABLE_USAGE`` (MySQL 8.0.13+) or the canonical text (MariaDB, which
lacks it); column reads from the canonical text, which qualifies every column.
Stored functions (``VIEW_ROUTINE_USAGE``, on MariaDB the canonical text) always
mark the relations incomplete: what their bodies read is not listed, and the
declared SQL data access is advisory. ``information_schema.ROUTINES`` gives each
function's declared determinism (``FunctionRef.volatility``). The storage engine of each base table is
``information_schema.TABLES.ENGINE`` (``RelationRef.storage_engine``).
"""

from __future__ import annotations

from dataclasses import replace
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
_MAX_REPORTED_LEFTOVERS = 10

_PRIVILEGE_ERRORS = {1044, 1045, 1142, 1143, 1227, 1370}
_READ_ONLY_ERRORS = {1290, 1792, 1836}
_TIMEOUT_ERRORS = {1205, 1213, 3024, 1969}
_SESSION_ERRORS = {1352}

_CLIENT_MULTI_STATEMENTS = 1 << 16
_CAVEAT_FUNCTIONS = (
    "a stored function is called: the tables its body reads are not listed, and its declared SQL data access "
    "(NO SQL, CONTAINS SQL) proves nothing about them"
)
_CAVEAT_UNRESOLVED = "the canonical text names relations that could not all be resolved"
REMEDIES = {
    _CAVEAT_FUNCTIONS: (
        "inline the function body into the view, or read the tables in the view itself (a join or subquery) "
        "instead of in the function, so that the view names every table it reads"
    ),
    _CAVEAT_UNRESOLVED: "grant SHOW VIEW and SELECT on the relations the view reads",
}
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
            now, leftovers = prepared
            candidate = _common.bind_object_name(now)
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
            result: Union[BoundView, CannotBind] = _read_back(cur, session, view_name, leftovers)
        except Exception as exc:  # every engine error becomes an explicit outcome
            result = CannotBind(_classify(exc), _common.message(exc))
        if view_name is not None:
            try:
                cur.execute(f"DROP VIEW IF EXISTS {_quote(view_name)}")
            except Exception as exc:  # reported, and again by later binds once stale
                return CannotBind(
                    BindFailure.CLEANUP_FAILED,
                    f"view {session.default_schema}.{view_name} could not be dropped ({_common.message(exc)}); "
                    "drop it by hand",
                )
        return result
    finally:
        try:
            cur.close()
        except Exception:  # the connection is closed by bind_view next
            pass


def _prepare(cur: Any, session: RegistrationSession) -> Union[Tuple[int, Tuple[str, ...]], CannotBind]:
    """Check the server and apply the registration settings; return the
    server's UNIX time for the bind view's name and the leftover caveats."""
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
    return now, _leftover_caveats(cur, session.default_schema, now)


def _leftover_caveats(cur: Any, schema: str, now: int) -> Tuple[str, ...]:
    """Name the stale bind views of ``schema``. Report only: a view of that
    name shape may still be the user's."""
    prefix = _common.BIND_OBJECT_PREFIX
    names = [_text(r[0]) for r in _rows(
        cur,
        "SELECT TABLE_NAME FROM information_schema.VIEWS WHERE TABLE_SCHEMA = DATABASE() "
        "AND LEFT(TABLE_NAME, %s) = %s ORDER BY TABLE_NAME",
        (len(prefix), prefix),
    )]
    stale: List[str] = []
    for name in names:
        created = _common.bind_object_time(name)
        if created is not None and now - created > STALE_BIND_VIEW_SECONDS:
            stale.append(name)
    if not stale:
        return ()
    listed = ", ".join(stale[:_MAX_REPORTED_LEFTOVERS])
    more = f" and {len(stale) - _MAX_REPORTED_LEFTOVERS} more" if len(stale) > _MAX_REPORTED_LEFTOVERS else ""
    return (f"views left in {schema} by an interrupted bind (check and drop them by hand): {listed}{more}",)


def relation_outputs(cur: Any, schema: str, name: str) -> Union[Tuple[OutputColumn, ...], CannotBind]:
    """The columns of a table or view as a read of it returns them: the
    catalog, with integer and DECIMAL types from a read (as bound outputs)."""
    outputs = _catalog_outputs(cur, schema, name)
    return _executed_integer_types(cur, schema, name, outputs) if outputs else outputs


def _catalog_outputs(cur: Any, schema: str, name: str) -> Tuple[OutputColumn, ...]:
    # The type as MySQL 8 lists it on both engines. MariaDB also lists an
    # integer's display width (BIGINT(21) for COUNT(*), BIGINT(22) for
    # COUNT(*) + 1), which limits neither the range nor the values (MySQL 8
    # dropped it, except TINYINT(1), the boolean spelling clients map), and
    # marks a temporal value in the pre-10.1 storage format with
    # `/* mariadb-5.3 */`, which a column declared from the type does not take:
    # neither is part of the values a read returns.
    return tuple(
        OutputColumn(name=_text(n), native_type=_text(t), collation=None if c is None else _text(c),
                     nullable=_text(nl) == "YES")
        for n, t, c, nl in _rows(
            cur,
            "SELECT COLUMN_NAME, CASE WHEN DATA_TYPE IN ('tinyint', 'smallint', 'mediumint', 'int', 'bigint') "
            "AND LOCATE('zerofill', COLUMN_TYPE) = 0 AND LEFT(COLUMN_TYPE, 10) <> 'tinyint(1)' "
            "THEN CONCAT(DATA_TYPE, IF(LOCATE(' unsigned', COLUMN_TYPE) > 0, ' unsigned', '')) "
            "WHEN RIGHT(COLUMN_TYPE, 18) = ' /* mariadb-5.3 */' THEN LEFT(COLUMN_TYPE, CHAR_LENGTH(COLUMN_TYPE) - 18) "
            "ELSE COLUMN_TYPE END, COLLATION_NAME, IS_NULLABLE "
            "FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
            (schema, name),
        )
    )


# MySQL/MariaDB wire type codes of the integer types (and YEAR), and the
# catalog spelling of each.
_INTEGER_FIELD_TYPES = {1: "tinyint", 2: "smallint", 9: "mediumint", 3: "int", 8: "bigint", 13: "year"}
_INTEGER_COLUMN_TYPES = frozenset(_INTEGER_FIELD_TYPES.values()) | {"bit"}
_UNSIGNED_FLAG = 32
_FIELD_TYPE_NEWDECIMAL = 246


def _executed_integer_types(
    cur: Any, schema: str, view_name: str, outputs: Tuple[OutputColumn, ...]
) -> Union[Tuple[OutputColumn, ...], CannotBind]:
    """``outputs`` with the integer type a read of the view returns where the
    catalog lists another integer, BIT or YEAR type: MySQL lists the base
    column's type for MAX over a CTE column (a read returns BIGINT, BIT values
    as numbers) and for expressions of a GROUP BY key (a read returns INT
    where the catalog says BIGINT or YEAR), and DECIMALs of window and nested
    aggregates with another scale. A read of the view is its result, so its
    type wins."""
    try:
        cur.execute(f"SELECT * FROM {_quote(schema)}.{_quote(view_name)} LIMIT 0")
    except Exception as exc:  # the server's own error, classified below
        if _classify(exc) != BindFailure.REJECTED:
            raise
        # MySQL prints some definitions so that the stored view cannot be
        # read back (`! x IN (...)`): no read of such a view exists to
        # differ from, so the catalog's types stand.
        return outputs
    description = cur.description or ()
    fields = getattr(getattr(cur, "_result", None), "fields", None)
    cur.fetchall()
    if len(description) != len(outputs):
        return CannotBind(BindFailure.CATALOG_INCOMPLETE, "a read of the view returns other columns than its catalog")
    typed = list(outputs)
    for i, (out, desc) in enumerate(zip(outputs, description)):
        words = out.native_type.lower().split()
        family = words[0].split("(")[0]
        if desc[1] == _FIELD_TYPE_NEWDECIMAL and family == "decimal":
            if fields is None:
                return CannotBind(
                    BindFailure.CATALOG_INCOMPLETE,
                    f"column {out.name} is a DECIMAL whose precision a read of the view may give otherwise than the "
                    "catalog, and the driver does not report it (use PyMySQL for bind_connect)",
                )
            # The wire length counts the sign and the decimal point.
            unsigned = bool(fields[i].flags & _UNSIGNED_FLAG)
            scale = int(fields[i].scale)
            precision = int(fields[i].length) - (1 if scale else 0) - (0 if unsigned else 1)
            spelled = f"decimal({precision},{scale})" + (" unsigned" if unsigned else "")
            if spelled != out.native_type.lower():
                typed[i] = OutputColumn(name=out.name, native_type=spelled, collation=None, nullable=out.nullable)
            continue
        executed = _INTEGER_FIELD_TYPES.get(desc[1])
        if executed is None or family not in _INTEGER_COLUMN_TYPES or executed == family:
            continue
        if fields is None:
            return CannotBind(
                BindFailure.CATALOG_INCOMPLETE,
                f"column {out.name} reads as {executed.upper()} where the catalog lists {out.native_type}, and the "
                "driver does not report whether it is unsigned",
            )
        unsigned = executed != "year" and bool(fields[i].flags & _UNSIGNED_FLAG)
        typed[i] = OutputColumn(
            name=out.name, native_type=f"{executed} unsigned" if unsigned else executed, collation=None,
            nullable=out.nullable,
        )
    return tuple(typed)


def _read_back(
    cur: Any, session: RegistrationSession, view_name: str, leftovers: Tuple[str, ...]
) -> Union[BoundView, CannotBind]:
    schema = session.default_schema
    assert schema is not None
    rows = _rows(cur, "SELECT VIEW_DEFINITION FROM information_schema.VIEWS "
                      "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s", (schema, view_name))
    if not rows or not rows[0][0]:
        return CannotBind(BindFailure.PRIVILEGE, "information_schema.VIEWS does not show the bind view's definition")
    canonical = _text(rows[0][0])
    outputs = relation_outputs(cur, schema, view_name)
    if isinstance(outputs, CannotBind):
        return outputs
    if not outputs:
        return CannotBind(BindFailure.CATALOG_INCOMPLETE, "information_schema.COLUMNS lists no column of the view")
    walked = _walk(cur, session, view_name, canonical)
    if isinstance(walked, CannotBind):
        return walked
    relations, reads, walk_complete, complete, quoted = walked
    views = [(schema, view_name)] + [(r.schema, r.name) for r in relations if r.kind == "view"]
    functions = _declared(cur, quoted if session.engine == "mariadb" else _functions(cur, session, views))
    gaps = ((() if walk_complete else (_CAVEAT_UNRESOLVED,))
            + _function_gaps(functions))
    relations_complete = not gaps
    caveats = leftovers + gaps
    if session.temp_relations is None:
        caveats += (_CAVEAT_TEMP_TABLES,)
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
        relations_complete=relations_complete,
        base_reads=reads,
        column_reads_complete=complete and relations_complete,
        functions=functions,
        settings=session.settings,
        caveats=caveats,
    )


def _kinds(cur: Any, keys: Set[Tuple[str, str]]) -> Dict[Tuple[str, str], Tuple[str, Optional[str]]]:
    """(``table`` or ``view``, the storage engine the server reports or None) for each
    (schema, name) that exists, in one query."""
    if not keys:
        return {}
    ordered = sorted(keys)
    match = " OR ".join("(TABLE_SCHEMA = %s AND TABLE_NAME = %s)" for _ in ordered)
    out: Dict[Tuple[str, str], Tuple[str, Optional[str]]] = {}
    for schema, name, kind, engine in _rows(
        cur, f"SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE, ENGINE FROM information_schema.TABLES WHERE {match}",
        tuple(v for key in ordered for v in key),
    ):
        key = (_text(schema), _text(name))
        if key in keys:
            out[key] = ("view" if _text(kind).upper() in ("VIEW", "SYSTEM VIEW") else "table",
                        None if engine is None else _text(engine))
    return out


def _walk(
    cur: Any, session: RegistrationSession, view_name: str, canonical: str
) -> Union[Tuple[Tuple[RelationRef, ...], Tuple[ColumnRead, ...], bool, bool, Tuple[FunctionRef, ...]], CannotBind]:
    """Relations, base-column reads, whether every relation was resolved and
    whether every column read was, following nested views (whose base reads
    are attributed wholesale, as on PostgreSQL), and on MariaDB the stored
    functions those texts call."""
    assert session.default_schema is not None
    relations: Set[RelationRef] = set()
    reads: Set[ColumnRead] = set()
    calls: Set[FunctionRef] = set()
    complete = True
    relations_complete = True
    seen: Set[Tuple[str, str]] = {(session.default_schema, view_name)}
    pending: List[Tuple[str, str, int]] = [(session.default_schema, canonical, 0)]
    usage: Set[Tuple[str, str]] = set()
    while pending:
        schema, text, depth = pending.pop()
        if depth > _MAX_VIEW_DEPTH:
            complete = relations_complete = False
            continue
        if _text_deps.reads_history(text, "mysql"):
            return CannotBind(BindFailure.UNSUPPORTED_READ,
                              "the view reads a system-versioned table's history (FOR SYSTEM_TIME): its rows are not "
                              "the table's current rows, and an UPDATE or DELETE adds history the view would show")
        found = _text_deps.qualified_reads(text, "mysql", schema)
        if found is None:
            if session.engine == "mariadb":
                return CannotBind(BindFailure.CATALOG_INCOMPLETE,
                                  "MariaDB reports no view dependencies and the canonical text could not be parsed")
            found = _text_deps.TextReads(relations=frozenset(), reads=frozenset(), complete=False)
            relations_complete = False
        if session.engine == "mariadb":
            quoted = _text_deps.quoted_calls(text, "mysql")
            if quoted is None:
                return CannotBind(BindFailure.CATALOG_INCOMPLETE,
                                  "the stored functions called by the canonical text cannot be determined")
            calls.update(FunctionRef(schema=s or schema, name=name, volatility=None, returns_set=False)
                         for s, name in quoted)
        keys = set(found.relations) | {(s, t) for s, t, _ in found.reads}
        kinds = _kinds(cur, keys)
        complete = complete and found.complete and set(kinds) == keys
        # A relation named in FROM/JOIN that information_schema does not
        # list (a read qualifier that is an alias only affects the columns).
        relations_complete = relations_complete and set(found.relations) <= set(kinds)
        if session.engine == "mysql" and depth == 0:
            usage = {(_text(s), _text(t)) for s, t in _rows(
                cur, "SELECT TABLE_SCHEMA, TABLE_NAME FROM information_schema.VIEW_TABLE_USAGE "
                     "WHERE VIEW_SCHEMA = %s AND VIEW_NAME = %s", (schema, view_name))}
        for key in keys:
            listed = kinds.get(key)
            if listed is None:
                continue  # unknown to information_schema: already marked incomplete
            kind, engine = listed
            relations.add(RelationRef(schema=key[0], name=key[1], kind=kind,
                                      storage_engine=engine if kind == "table" else None))
            if kind == "view" and key not in seen:
                seen.add(key)
                rows = _rows(cur, "SELECT VIEW_DEFINITION FROM information_schema.VIEWS "
                                  "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s", key)
                if not rows or not rows[0][0]:
                    return CannotBind(BindFailure.PRIVILEGE,
                                      f"the definition of view {key[0]}.{key[1]} is not visible (SHOW VIEW)")
                pending.append((key[0], _text(rows[0][0]), depth + 1))
        for s, t, c in found.reads:
            if kinds.get((s, t), ("", None))[0] == "table":
                reads.add(ColumnRead(schema=s, table=t, column=c))
    # VIEW_TABLE_USAGE (MySQL) is a cross-check only: MySQL 8.4 lists the
    # ALIAS of a view read through an alias (``m1_w w`` gives ``w``), so the
    # canonical text names the relations. A listed name that is a real
    # relation the walk did not reach means the text analysis missed one.
    walked = {(r.schema, r.name) for r in relations}
    if set(_kinds(cur, usage - walked)):
        complete = relations_complete = False
    return (tuple(sorted(relations)), tuple(sorted(reads, key=lambda r: (r.schema, r.table, r.column or ""))),
            relations_complete, complete, tuple(sorted(calls, key=lambda f: (f.schema or "", f.name))))


def _function_gaps(functions: Tuple[FunctionRef, ...]) -> Tuple[str, ...]:
    """The caveat of every called stored function. The declared SQL data
    access (NO SQL, CONTAINS SQL, READS SQL DATA, MODIFIES SQL DATA) and
    DETERMINISTIC are advisory: the server does not stop a function declared
    NO SQL from reading a table, so no declaration shows that the body reads
    none, and a function that reads no table cannot be told from one that
    does. Nothing watches a table the view text does not name, so every
    stored function makes the relations incomplete."""
    return (_CAVEAT_FUNCTIONS,) if functions else ()


def _declared(cur: Any, functions: Tuple[FunctionRef, ...]) -> Tuple[FunctionRef, ...]:
    """``functions`` with the volatility their declaration gives (``deterministic``, or
    ``volatile`` for ``NOT DETERMINISTIC``), from ``information_schema.ROUTINES``, which
    lists the stored functions the account may execute; one it does not list (a loadable
    function, or one invisible to the account) has no volatility."""
    if not functions:
        return ()
    # The database name is compared as the catalog gives it (lower_case_table_names decides its case); the
    # function name is never case-sensitive.
    keys = sorted({(f.schema or "", f.name.lower()) for f in functions})
    match = " OR ".join("(ROUTINE_SCHEMA = %s AND LOWER(ROUTINE_NAME) = %s)" for _ in keys)
    listed = {
        (_text(s), _text(n).lower()): "deterministic" if _text(d).upper() == "YES" else "volatile"
        for s, n, d in _rows(
            cur, "SELECT ROUTINE_SCHEMA, ROUTINE_NAME, IS_DETERMINISTIC FROM information_schema.ROUTINES "
                 f"WHERE ROUTINE_TYPE = 'FUNCTION' AND ({match})", tuple(v for k in keys for v in k))
    }
    return tuple(replace(f, volatility=listed.get((f.schema or "", f.name.lower()))) for f in functions)


def _functions(cur: Any, session: RegistrationSession, views: List[Tuple[str, str]]) -> Tuple[FunctionRef, ...]:
    """Stored functions MySQL records for any of ``views`` (the bind view and
    those it reads through)."""
    match = " OR ".join("(u.TABLE_SCHEMA = %s AND u.TABLE_NAME = %s)" for _ in views)
    names = _rows(
        cur,
        "SELECT DISTINCT u.SPECIFIC_SCHEMA, u.SPECIFIC_NAME FROM information_schema.VIEW_ROUTINE_USAGE u "
        f"WHERE {match}",
        tuple(v for key in views for v in key),
    )
    return tuple(sorted((FunctionRef(schema=_text(s), name=_text(n), volatility=None, returns_set=False) for s, n in names),
                        key=lambda f: (f.schema or "", f.name)))

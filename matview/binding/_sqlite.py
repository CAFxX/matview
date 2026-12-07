"""SQLite binder.

The caller's connection is only read: its main schema (tables and views) is
replayed into a private in-memory database, where the definition becomes a
TEMP view. SQLite stores view text verbatim, so the canonical text is the
definition as written. Output names and declared types come from
``PRAGMA table_xinfo``, collations from compound-SELECT probes; reads from the authorizer callback while the view is
prepared (``SQLITE_READ`` per table and column, ``SQLITE_FUNCTION``), plus the
tables the program opens (``EXPLAIN`` ``OpenRead``) for a relation read with no
column. The authorizer does not report USING/NATURAL join columns; those are
over-approximated from the tokens (``_text_deps.join_column_names``).

Connection-scoped state of the caller (temp objects, attached databases,
application-defined functions and collations) does not exist in the private
database: a definition that needs it is ``CannotBind(SESSION_DEPENDENT)``.
"""

from __future__ import annotations

import sqlite3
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
from matview.binding import _common, _text_deps

_SQLITE_READ = 20
_SQLITE_FUNCTION = 31
_SQLITE_OK = 0
_SQLITE_DETERMINISTIC = 0x800

# Literal pairs that are duplicates under exactly one built-in collation.
_COLLATION_PROBES = (("NOCASE", "a", "A"), ("RTRIM", "a", "a "))
_BUILTIN_COLLATIONS = frozenset({"binary", "nocase", "rtrim"})

_SESSION_ERRORS = ("no such collation", "no such module", "unknown database")
_NO_SUCH_FUNCTION = "no such function: "

_CAVEAT_JOIN_COLUMNS = (
    "SQLite does not report the columns of USING/NATURAL join conditions: every same-named column of the joined "
    "tables is counted as read"
)


def _rows(conn: Any, query: str, params: Tuple[Any, ...] = ()) -> List[Tuple[Any, ...]]:
    cur = conn.cursor()
    try:
        cur.execute(query, params)
        return list(cur.fetchall())
    finally:
        cur.close()


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def capture_session(conn: Any, engine: str) -> Union[RegistrationSession, CannotBind]:
    busy = _common.caller_is_idle(conn)
    if busy is not None:
        return busy
    try:
        version = str(_rows(conn, "SELECT sqlite_version()")[0][0])
        attached = frozenset(str(r[1]).lower() for r in _rows(conn, "PRAGMA database_list")
                             if str(r[1]).lower() not in ("main", "temp"))
        temp = frozenset(str(r[0]).lower() for r in _rows(
            conn, "SELECT name FROM temp.sqlite_schema WHERE type IN ('table', 'view')"))
        functions = frozenset(str(r[0]).lower() for r in _rows(conn, "PRAGMA function_list"))
        try:
            shadow = {str(r[1]) for r in _rows(conn, "PRAGMA main.table_list") if str(r[2]) == "shadow"}
        except Exception:  # SQLite < 3.37 has no table_list (and no shadow-table marker to honour)
            shadow = set()
        schema = tuple(
            str(stmt)
            for _type, name, stmt in _rows(
                conn,
                "SELECT type, name, sql FROM main.sqlite_schema WHERE type IN ('table', 'view') "
                "AND sql IS NOT NULL AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY rowid",
            )
            if str(name) not in shadow
        )
    except Exception as exc:  # a failed read is reported, never guessed around
        return CannotBind(BindFailure.CONNECTION, f"could not read the schema: {_common.message(exc)}")
    return RegistrationSession(
        engine="sqlite",
        server_version=version,
        identity=(version,),
        settings=(),
        default_schema="main",
        temp_relations=temp,
        schema_ddl=schema,
        attached=attached,
        functions=functions,
    )


def private_connector() -> Any:
    return sqlite3.connect(":memory:", isolation_level=None)


def _classify(exc: BaseException, session_functions: frozenset[str] = frozenset()) -> BindFailure:
    text = _common.message(exc).lower()
    if text.startswith(_NO_SUCH_FUNCTION):
        # Defined on the caller's connection (create_function) but not here.
        missing = text[len(_NO_SUCH_FUNCTION):].strip()
        return BindFailure.SESSION_DEPENDENT if missing in session_functions else BindFailure.REJECTED
    if any(text.startswith(prefix) for prefix in _SESSION_ERRORS):
        return BindFailure.SESSION_DEPENDENT
    if text.startswith("not authorized"):
        return BindFailure.PRIVILEGE
    return BindFailure.REJECTED


def _replay_schema(conn: Any, schema: Tuple[str, ...]) -> Optional[CannotBind]:
    """Create the caller's tables and views; a view created before a table it
    reads is retried after the others (bounded: one pass per statement)."""
    pending = list(schema)
    for _ in range(len(pending) + 1):
        if not pending:
            return None
        failed: List[Tuple[str, BaseException]] = []
        for stmt in pending:
            try:
                conn.execute(stmt)
            except Exception as exc:  # retried in the next pass, reported if it never succeeds
                failed.append((stmt, exc))
        if len(failed) == len(pending):
            exc = failed[0][1]
            reason = _classify(exc, frozenset())
            if reason == BindFailure.REJECTED:
                reason = BindFailure.SESSION_DEPENDENT
            return CannotBind(reason, f"the schema could not be replayed privately: {_common.message(exc)}")
        pending = [stmt for stmt, _ in failed]
    return None


def bind(conn: Any, session: RegistrationSession, body: str) -> Union[BoundView, CannotBind]:
    try:
        version = str(_rows(conn, "SELECT sqlite_version()")[0][0])
        if version != session.server_version:
            return CannotBind(
                BindFailure.CONNECTION_MISMATCH,
                f"the owned connection runs SQLite {version}, the caller {session.server_version}: pass a connect() "
                "that uses the caller's SQLite library",
            )
        if _rows(conn, "SELECT count(*) FROM main.sqlite_schema")[0][0]:
            return CannotBind(BindFailure.CONNECTION_MISMATCH,
                              "the owned SQLite connection must open an empty private database")
        replayed = _replay_schema(conn, session.schema_ddl)
        if replayed is not None:
            return replayed
        name = _common.bind_object_name()
        conn.execute(f"CREATE TEMP VIEW {_quote(name)} AS {body}")
        return _read_back(conn, session, name, body)
    except Exception as exc:  # every engine error becomes an explicit outcome
        reason = _classify(exc, session.functions)
        if reason == BindFailure.REJECTED and session.attached and "no such table" in _common.message(exc):
            reason = BindFailure.SESSION_DEPENDENT
        return CannotBind(reason, _common.message(exc))


def _authorized_reads(conn: Any, name: str) -> Tuple[List[Tuple[Any, ...]], List[str]]:
    reads: List[Tuple[Any, ...]] = []
    calls: List[str] = []

    def authorizer(action: int, arg1: Any, arg2: Any, _db: Any, _source: Any) -> int:
        if action == _SQLITE_READ:
            reads.append((arg1, arg2))
        elif action == _SQLITE_FUNCTION and arg2:
            calls.append(str(arg2))
        return _SQLITE_OK

    setter = getattr(conn, "set_authorizer", None) or getattr(conn, "setauthorizer")
    setter(authorizer)
    try:
        _rows(conn, f"SELECT * FROM temp.{_quote(name)}")
    finally:
        setter(None)
    return reads, calls


def _opened_tables(conn: Any, name: str) -> Set[str]:
    roots: Dict[int, str] = {int(r[1]): str(r[0]) for r in _rows(
        conn, "SELECT tbl_name, rootpage FROM main.sqlite_schema WHERE rootpage > 0")}
    opened: Set[str] = set()
    for row in _rows(conn, f"EXPLAIN SELECT * FROM temp.{_quote(name)}"):
        opcode, p2, p3 = str(row[1]), row[3], row[4]
        if opcode == "OpenRead" and p3 == 0 and int(p2) in roots:
            opened.add(roots[int(p2)])
    return opened


def _read_back(conn: Any, session: RegistrationSession, name: str, body: str) -> Union[BoundView, CannotBind]:
    kinds = {str(r[0]).lower(): (str(r[0]), str(r[1]), r[2]) for r in _rows(
        conn, "SELECT name, type, sql FROM main.sqlite_schema WHERE type IN ('table', 'view')")}
    raw_reads, calls = _authorized_reads(conn, name)
    tables_read: Dict[str, Set[Optional[str]]] = {}
    relations: Set[RelationRef] = set()
    for table, column in raw_reads:
        entry = kinds.get(str(table).lower()) if table is not None else None
        if entry is None:
            continue  # the bind view itself, or sqlite_* internals
        relations.add(RelationRef(schema="main", name=entry[0], kind=entry[1]))
        if entry[1] == "table":
            tables_read.setdefault(entry[0], set()).add(str(column) if column else None)
    for table in _opened_tables(conn, name):
        entry = kinds.get(table.lower())
        if entry is not None:
            relations.add(RelationRef(schema="main", name=entry[0], kind=entry[1]))
            tables_read.setdefault(entry[0], set())
    shadowed = sorted(r.name for r in relations if session.temp_relations and r.name.lower() in session.temp_relations)
    if shadowed:
        return CannotBind(
            BindFailure.SESSION_DEPENDENT,
            f"the registering connection has temp objects named {', '.join(shadowed)}, which its own reads of "
            "the definition would resolve to",
        )
    foreign: Set[str] = set()
    for text in [body] + [str(kinds[r.name.lower()][2]) for r in relations]:
        named = _text_deps.collation_names(text, "sqlite")
        if named is None:
            return CannotBind(BindFailure.CATALOG_INCOMPLETE, "the collations named by the schema cannot be determined")
        foreign |= named - _BUILTIN_COLLATIONS
    if foreign:
        return CannotBind(
            BindFailure.SESSION_DEPENDENT,
            f"the output collations cannot be determined under application collations ({', '.join(sorted(foreign))})",
        )
    outputs = tuple(
        OutputColumn(name=str(r[1]), native_type=str(r[2] or ""), collation=_collation(conn, name, str(r[1])),
                     nullable=None)
        for r in _rows(conn, f"PRAGMA temp.table_xinfo({_quote(name)})")
    )
    texts = [body] + [str(kinds[r.name.lower()][2]) for r in relations if r.kind == "view"]
    caveats: Tuple[str, ...] = ()
    complete = True
    for text in texts:
        joins = _text_deps.join_column_names(text, "sqlite")
        if joins is None:
            complete = False
            continue
        if not joins.using and not joins.natural:
            continue
        caveats = (_CAVEAT_JOIN_COLUMNS,)
        _add_join_columns(conn, tables_read, joins)
    reads = tuple(sorted(
        (ColumnRead(schema="main", table=t, column=c)
         for t, cols in tables_read.items()
         for c in ({x for x in cols if x is not None} or {None})),
        key=lambda r: (r.table, r.column or ""),
    ))
    return BoundView(
        engine="sqlite",
        server_version=session.server_version,
        canonical_sql=body,
        outputs=outputs,
        relations=tuple(sorted(relations)),
        relations_complete=True,
        base_reads=reads,
        column_reads_complete=complete,
        functions=_functions(conn, calls),
        settings=(),
        caveats=caveats,
    )


def _collation(conn: Any, view: str, column: str) -> str:
    """The collation the engine compares the view's column with. In a compound
    SELECT the leftmost column's collation decides which rows are duplicates,
    also when that arm returns no row."""
    for collation, left, right in _COLLATION_PROBES:
        distinct = _rows(
            conn,
            f"SELECT count(*) FROM (SELECT v.{_quote(column)} FROM temp.{_quote(view)} AS v WHERE 0 "
            "UNION SELECT ? UNION SELECT ?)",
            (left, right),
        )[0][0]
        if distinct == 1:
            return collation
    return "BINARY"


def _add_join_columns(conn: Any, tables_read: Dict[str, Set[Optional[str]]], joins: _text_deps.JoinColumns) -> None:
    columns = {t: [str(r[1]) for r in _rows(conn, f"PRAGMA main.table_xinfo({_quote(t)})")] for t in tables_read}
    for table, names in columns.items():
        lowered = {n.lower(): n for n in names}
        for using in joins.using:
            if using in lowered:
                tables_read[table].add(lowered[using])
        if joins.natural:
            others = {n.lower() for t, ns in columns.items() if t != table for n in ns}
            tables_read[table].update(n for n in names if n.lower() in others)


def _functions(conn: Any, calls: List[str]) -> Tuple[FunctionRef, ...]:
    if not calls:
        return ()
    flags: Dict[str, int] = {}
    for row in _rows(conn, "PRAGMA function_list"):
        flags[str(row[0]).lower()] = flags.get(str(row[0]).lower(), 0) | int(row[5])
    out = {
        FunctionRef(schema=None, name=call.lower(),
                    volatility=("deterministic" if flags.get(call.lower(), 0) & _SQLITE_DETERMINISTIC
                                else "volatile") if call.lower() in flags else None,
                    returns_set=False)
        for call in calls
    }
    return tuple(sorted(out, key=lambda f: f.name))

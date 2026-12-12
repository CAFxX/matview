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

Application-defined functions and collations of the caller are replayed as
stubs with the caller's name, kind (scalar, aggregate, window), arity and
determinism: binding prepares the view, it never calls them. A stub
collation is told apart by its own probe pair (equal only under it), so an
output column's collation is still the engine's answer. Other
connection-scoped state of the caller (temp objects, attached databases)
does not exist in the private database: a definition that needs it is
``CannotBind(SESSION_DEPENDENT)``. An application function is opaque: a
table it reads through a connection of its own is not reported (caveat).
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

_CAVEAT_APPLICATION_FUNCTIONS = (
    "application-defined functions are called: a table one reads through a connection of its own is not reported"
)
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


def capture_session(conn: Any, engine: str, owned_transaction: bool = False) -> Union[RegistrationSession, CannotBind]:
    busy = None if owned_transaction else _common.caller_is_idle(conn)
    if busy is not None:
        return busy
    try:
        version = str(_rows(conn, "SELECT sqlite_version()")[0][0])
        attached = frozenset(str(r[1]).lower() for r in _rows(conn, "PRAGMA database_list")
                             if str(r[1]).lower() not in ("main", "temp"))
        temp_rows = _rows(conn, "SELECT name, sql FROM temp.sqlite_schema WHERE type IN ('table', 'view') ORDER BY rowid")
        temp = frozenset(str(r[0]).lower() for r in temp_rows)
        temp_schema = tuple(str(r[1]) for r in temp_rows if r[1] is not None)
        try:
            functions = frozenset(
                (str(r[0]).lower(), str(r[2]), int(r[4]), int(r[5])) for r in _rows(conn, "PRAGMA function_list")
                if not int(r[1])
            )
        except Exception:  # a build without PRAGMA function_list: bind stubs each function the view calls
            functions = frozenset()
        collations = frozenset(str(r[1]) for r in _rows(conn, "PRAGMA collation_list")
                               if str(r[1]).lower() not in _BUILTIN_COLLATIONS)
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
        temp_schema_ddl=temp_schema,
        attached=attached,
        functions=functions,
        collations=collations,
    )


def private_connector() -> Any:
    return sqlite3.connect(":memory:", isolation_level=None)


def _classify(exc: BaseException) -> BindFailure:
    text = _common.message(exc).lower()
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
            reason = _classify(exc)
            if reason == BindFailure.REJECTED:
                reason = BindFailure.SESSION_DEPENDENT
            return CannotBind(reason, f"the schema could not be replayed privately: {_common.message(exc)}")
        pending = [stmt for stmt, _ in failed]
    return None


def _as_temporary(create: str) -> str:
    """The CREATE statement of a temporary table or view, as sqlite_schema
    stores it (``CREATE TABLE``/``CREATE VIEW``: SQLite drops ``TEMP``), made
    temporary again."""
    assert create[:7].upper() == "CREATE ", create
    return "CREATE TEMP " + create[7:]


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
        tags = _stub_application_state(conn, session)
        replayed = _replay_schema(conn, session.schema_ddl + tuple(_as_temporary(s) for s in session.temp_schema_ddl))
        if replayed is not None:
            return replayed
        name = _common.bind_object_name()
        conn.execute(f"CREATE TEMP VIEW {_quote(name)} AS {body}")
        stubbed: Set[str] = set()
        for _ in range(_MAX_STUBBED_FUNCTIONS):
            try:
                return _read_back(conn, session, name, body, tags, stubbed)
            except Exception as exc:  # a function the caller's connection does not list: stub it, retry
                if not _stub_missing_function(conn, _common.message(exc), stubbed):
                    raise
        return CannotBind(BindFailure.REJECTED, f"the view calls more than {_MAX_STUBBED_FUNCTIONS} unlisted functions")
    except Exception as exc:  # every engine error becomes an explicit outcome
        reason = _classify(exc)
        if reason == BindFailure.REJECTED and session.attached and "no such table" in _common.message(exc):
            reason = BindFailure.SESSION_DEPENDENT
        return CannotBind(reason, _common.message(exc))


class _StubAggregate:
    def step(self, *args: Any) -> None:
        pass

    def inverse(self, *args: Any) -> None:
        pass

    def value(self) -> None:
        return None

    def finalize(self) -> None:
        return None


def _stub(*args: Any) -> None:
    return None


_MAX_STUBBED_FUNCTIONS = 64
_NO_SUCH_FUNCTION = "no such function: "
_NOT_A_WINDOW_FUNCTION = "() may not be used as a window function"
_FILTER_ON_SCALAR = "FILTER may not be used with non-aggregate "


def _stub_missing_function(conn: Any, error: str, stubbed: Set[str]) -> bool:
    """Stub the function ``error`` (the engine's own message) reports missing
    or misused, and return whether one was. A function the caller's
    connection does not list -- an aggregate matview evaluates itself (VAR_POP
    and the others SQLite lacks), or any function of a build without PRAGMA
    function_list -- is first a variadic scalar, then a variadic aggregate
    that also works as a window function where the engine reports it must be
    one. Only the tables and columns the view reads are taken from such a
    bind, never what the stub returns."""
    if error.startswith(_NO_SUCH_FUNCTION):
        name = error[len(_NO_SUCH_FUNCTION):].strip()
        conn.create_function(name, -1, _stub)
    elif error.endswith(_NOT_A_WINDOW_FUNCTION) or error.startswith(_FILTER_ON_SCALAR):
        name = error.removeprefix(_FILTER_ON_SCALAR).removesuffix(_NOT_A_WINDOW_FUNCTION).removesuffix("()")
        if name.lower() not in stubbed:
            return False
        conn.create_window_function(name, -1, _StubAggregate)
    else:
        return False
    stubbed.add(name.lower())
    return True


def _collation_tag(index: int) -> str:
    return f"\x01matview-collation-{index}\x02"


def _stub_collation(tag: str) -> Any:
    """A total order under which exactly the strings starting with ``tag``
    are equal: the probe pair (tag + "1", tag + "2") is one value under this
    collation only."""

    def key(value: str) -> str:
        return tag if value.startswith(tag) else value

    def compare(left: str, right: str) -> int:
        a, b = key(left), key(right)
        return (a > b) - (a < b)

    return compare


def _stub_application_state(conn: Any, session: RegistrationSession) -> Dict[str, str]:
    """Register the caller's application functions and collations that the
    private connection lacks as stubs; the probe tag of each collation."""
    have = {(str(r[0]).lower(), int(r[4])) for r in _rows(conn, "PRAGMA function_list")}
    for name, kind, nargs, flags in sorted(session.functions):
        if (name, nargs) in have:
            continue
        have.add((name, nargs))
        if kind == "w":
            conn.create_window_function(name, nargs, _StubAggregate)
        elif kind == "a":
            conn.create_aggregate(name, nargs, _StubAggregate)
        else:
            conn.create_function(name, nargs, _stub, deterministic=bool(flags & _SQLITE_DETERMINISTIC))
    present = {str(r[1]).lower() for r in _rows(conn, "PRAGMA collation_list")}
    tags: Dict[str, str] = {}
    for index, collation in enumerate(sorted(session.collations)):
        if collation.lower() in present:
            continue
        tags[collation] = _collation_tag(index)
        conn.create_collation(collation, _stub_collation(tags[collation]))
    return tags


def _authorized_reads(conn: Any, name: str) -> Tuple[List[Tuple[Any, ...]], List[str]]:
    reads: List[Tuple[Any, ...]] = []
    calls: List[str] = []

    def authorizer(action: int, arg1: Any, arg2: Any, db: Any, _source: Any) -> int:
        if action == _SQLITE_READ:
            reads.append((arg1, arg2, db))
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


def _read_back(
    conn: Any, session: RegistrationSession, name: str, body: str, tags: Dict[str, str], stubbed: Set[str]
) -> Union[BoundView, CannotBind]:
    kinds = {str(r[0]).lower(): (str(r[0]), str(r[1]), r[2]) for r in _rows(
        conn, "SELECT name, type, sql FROM main.sqlite_schema WHERE type IN ('table', 'view')")}
    raw_reads, calls = _authorized_reads(conn, name)
    temporary = sorted({str(t) for t, _, db in raw_reads if db == "temp" and t is not None and str(t) != name})
    if not temporary and any(
        str(row[1]) == "OpenRead" and row[4] == 1 for row in _rows(conn, f"EXPLAIN SELECT * FROM temp.{_quote(name)}")
    ):
        temporary = ["a temporary table"]  # opened without a column read (count(*))
    if temporary:
        return CannotBind(
            BindFailure.SESSION_DEPENDENT,
            f"the view reads temporary objects of the registering connection ({', '.join(temporary)})",
        )
    tables_read: Dict[str, Set[Optional[str]]] = {}
    relations: Set[RelationRef] = set()
    for table, column, _db in raw_reads:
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
    foreign: Set[str] = set()
    for text in [body] + [str(kinds[r.name.lower()][2]) for r in relations]:
        named = _text_deps.collation_names(text, "sqlite")
        if named is None:
            return CannotBind(BindFailure.CATALOG_INCOMPLETE, "the collations named by the schema cannot be determined")
        foreign |= named - _BUILTIN_COLLATIONS - {c.lower() for c in tags}
    if foreign:
        return CannotBind(
            BindFailure.SESSION_DEPENDENT,
            f"the definition names collations the registering connection does not have ({', '.join(sorted(foreign))})",
        )
    probes = _COLLATION_PROBES + tuple((c, t + "1", t + "2") for c, t in sorted(tags.items()))
    outputs = tuple(
        OutputColumn(name=str(r[1]), native_type=str(r[2] or ""), collation=_collation(conn, name, str(r[1]), probes),
                     nullable=None)
        for r in _rows(conn, f"PRAGMA temp.table_xinfo({_quote(name)})")
    )
    texts = [body] + [str(kinds[r.name.lower()][2]) for r in relations if r.kind == "view"]
    application = {n for n, _, _, _ in session.functions} | stubbed
    caveats: Tuple[str, ...] = (
        (_CAVEAT_APPLICATION_FUNCTIONS,) if any(c.lower() in application for c in calls) else ()
    )
    complete = True
    for text in texts:
        joins = _text_deps.join_column_names(text, "sqlite")
        if joins is None:
            complete = False
            continue
        if not joins.using and not joins.natural:
            continue
        caveats = tuple(dict.fromkeys(caveats + (_CAVEAT_JOIN_COLUMNS,)))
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


def _collation(conn: Any, view: str, column: str, probes: Tuple[Tuple[str, str, str], ...]) -> str:
    """The collation the engine compares the view's column with: the one
    whose probe pair is a single value. In a compound SELECT the leftmost
    column's collation decides which rows are duplicates, also when that arm
    returns no row."""
    for collation, left, right in probes:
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

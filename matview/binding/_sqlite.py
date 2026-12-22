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

The private database is opened with the caller's own driver module
(``_common.owned_connector``): the same SQLite library, so the bind is the
caller's (a library of another version is ``CONNECTION_MISMATCH``). The
database must hold exactly the objects a new one of that driver has (sqlean
with its extensions enabled opens every database with a ``sqlean_define``
table, which is neither foreign nor replayed), else ``CONNECTION_MISMATCH``:
the schema is never replayed into a database that is not private. A driver
without an authorizer (libSQL) reports the tables the prepared program opens,
not columns or function calls, and cannot be given function stubs.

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
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple, Union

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
from matview.sql_frontend import _sqlite_type_affinity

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
_CAVEAT_NO_AUTHORIZER = (
    "the driver has no authorizer: the tables the view reads are those its prepared program opens, and every column "
    "of them is counted as read"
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


def _main_objects(conn: Any) -> FrozenSet[Tuple[str, str, Optional[str]]]:
    """(type, name, sql) of every object in the main database of ``conn``."""
    return frozenset((str(t), str(n), None if q is None else str(q)) for t, n, q in _rows(
        conn, "SELECT type, name, sql FROM main.sqlite_schema"))


def _fresh_objects(conn: Any) -> FrozenSet[Tuple[str, str, Optional[str]]]:
    """The objects a new private database opened with the driver of ``conn``
    already has (sqlean with its extensions enabled opens every database with a
    ``sqlean_define`` table), read from a database opened just for this."""
    opener = _common.owned_connector(conn) or private_connector
    fresh = opener()
    try:
        return _main_objects(fresh)
    finally:
        _common.close_quietly(fresh)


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
        fresh = _fresh_objects(conn)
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
        fresh_objects=fresh,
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
        # Isolation: the schema is replayed only into a database that has exactly what a new one of the
        # driver has, so never into a database of the caller's (or anyone's) own.
        if _main_objects(conn) != session.fresh_objects:
            return CannotBind(BindFailure.CONNECTION_MISMATCH,
                              "the owned SQLite connection must open a new private database "
                              "(one with only the objects a new database of the caller's driver has)")
        tags = _stub_application_state(conn, session)
        driver_owned = {sql for _type, _name, sql in session.fresh_objects if sql is not None}
        replayed = _replay_schema(
            conn,
            tuple(stmt for stmt in session.schema_ddl if stmt not in driver_owned)
            + tuple(_as_temporary(s) for s in session.temp_schema_ddl),
        )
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

    final = finalize  # APSW's name


def _stub(*args: Any) -> None:
    return None


def _apsw_stub_aggregate() -> Tuple[None, Any, Any]:
    return None, _stub, _stub


def _can_create_functions(conn: Any) -> bool:
    return hasattr(conn, "create_function") or hasattr(conn, "create_scalar_function")


def _create_scalar(conn: Any, name: str, nargs: int, deterministic: bool) -> None:
    if hasattr(conn, "create_scalar_function"):  # APSW
        conn.create_scalar_function(name, _stub, nargs, deterministic=deterministic)
    else:
        conn.create_function(name, nargs, _stub, deterministic=deterministic)


def _create_aggregate(conn: Any, name: str, nargs: int) -> None:
    if hasattr(conn, "create_aggregate_function"):  # APSW
        conn.create_aggregate_function(name, _apsw_stub_aggregate, nargs)
    else:
        conn.create_aggregate(name, nargs, _StubAggregate)


def _create_window(conn: Any, name: str, nargs: int) -> None:
    if hasattr(conn, "create_scalar_function"):  # APSW
        conn.create_window_function(name, _StubAggregate, nargs)
    else:
        conn.create_window_function(name, nargs, _StubAggregate)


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
    if not _can_create_functions(conn):
        return False
    if error.startswith(_NO_SUCH_FUNCTION):
        name = error[len(_NO_SUCH_FUNCTION):].strip()
        _create_scalar(conn, name, -1, False)
    elif error.endswith(_NOT_A_WINDOW_FUNCTION) or error.startswith(_FILTER_ON_SCALAR):
        name = error.removeprefix(_FILTER_ON_SCALAR).removesuffix(_NOT_A_WINDOW_FUNCTION).removesuffix("()")
        if name.lower() not in stubbed:
            return False
        _create_window(conn, name, -1)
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
            _create_window(conn, name, nargs)
        elif kind == "a":
            _create_aggregate(conn, name, nargs)
        else:
            _create_scalar(conn, name, nargs, bool(flags & _SQLITE_DETERMINISTIC))
    present = {str(r[1]).lower() for r in _rows(conn, "PRAGMA collation_list")}
    tags: Dict[str, str] = {}
    for index, collation in enumerate(sorted(session.collations)):
        if collation.lower() in present:
            continue
        tags[collation] = _collation_tag(index)
        conn.create_collation(collation, _stub_collation(tags[collation]))
    return tags


def _authorized_reads(conn: Any, name: str) -> Optional[Tuple[List[Tuple[Any, ...]], List[str]]]:
    """The reads and function calls the authorizer reports while ``name`` is
    prepared; None for a driver that has no authorizer (libSQL's)."""
    setter = getattr(conn, "set_authorizer", None) or getattr(conn, "setauthorizer", None)
    if setter is None:
        return None
    reads: List[Tuple[Any, ...]] = []
    calls: List[str] = []

    def authorizer(action: int, arg1: Any, arg2: Any, db: Any, _source: Any) -> int:
        if action == _SQLITE_READ:
            reads.append((arg1, arg2, db))
        elif action == _SQLITE_FUNCTION and arg2:
            calls.append(str(arg2))
        return _SQLITE_OK

    setter(authorizer)
    try:
        _rows(conn, f"SELECT * FROM temp.{_quote(name)}")
    finally:
        setter(None)
    return reads, calls


def _reads_database_state(table: str) -> bool:
    """Whether ``table``, which is not a table or view of the database, is an eponymous virtual table
    that reports the state of the database (`pragma_page_count`, `sqlite_master`) rather than rows
    computed from its arguments."""
    return table.lower().startswith(("pragma_", "sqlite_"))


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
    authorized = _authorized_reads(conn, name)
    raw_reads, calls = authorized if authorized is not None else ([], [])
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
    state_readers = sorted({
        str(t) for t, _, _ in raw_reads
        if t is not None and str(t).lower() not in kinds and _reads_database_state(str(t))
    })
    if state_readers:
        return CannotBind(
            BindFailure.UNSUPPORTED_READ,
            f"the view reads {', '.join(state_readers)}: the rows of a PRAGMA table function or of the catalog "
            "change with the database file or its schema, not with a write to a table, so no trigger sees the change",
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
        OutputColumn(name=n, native_type=t, collation=_collation(conn, name, n, probes), nullable=None)
        for n, t in _declared_types(conn, name)
    )
    texts = [body] + [str(kinds[r.name.lower()][2]) for r in relations if r.kind == "view"]
    application = {n for n, _, _, _ in session.functions} | stubbed
    caveats: Tuple[str, ...] = (
        (_CAVEAT_APPLICATION_FUNCTIONS,) if any(c.lower() in application for c in calls) else ()
    )
    if authorized is None:
        caveats = caveats + (_CAVEAT_NO_AUTHORIZER,)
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
        column_reads_complete=complete and authorized is not None,
        functions=_functions(conn, calls),
        settings=(),
        caveats=caveats,
    )


def _declared_types(conn: Any, view: str) -> List[Tuple[str, str]]:
    """``(name, declared type)`` of each column of the temp view, the declared type being what carries its affinity.

    ``PRAGMA table_xinfo`` reports the type text of the column the value comes from, which says nothing of the
    affinity of the view's column in every SQLite version: before 3.44 it is empty for a ``CAST`` (which has the
    affinity of its target) and is the last arm's for a compound select (whose column has the first arm's, which a
    comparison uses). An empty table created from the view (``CREATE TABLE ... AS SELECT``) declares each column
    with the affinity SQLite derives for it (``TEXT``, ``INT``, ``REAL``, ``NUM``; nothing for BLOB and none), the
    same one a comparison uses, in every version. The type ``table_xinfo`` reports stands where its affinity is that one
    (so the engine's own spelling, ``VARCHAR(20)``, is kept), the derived one where it is not, and the reported one where
    it is ``BLOB`` and none was derived (3.44 on tells a BLOB column from an expression, which CTAS cannot)."""
    columns = [(str(r[1]), str(r[2] or "")) for r in _rows(conn, f"PRAGMA temp.table_xinfo({_quote(view)})")]
    copy = view + "_columns"
    conn.execute(f"CREATE TEMP TABLE {_quote(copy)} AS SELECT * FROM temp.{_quote(view)} LIMIT 0")
    try:
        by_position = [str(r[2] or "") for r in _rows(conn, f"PRAGMA temp.table_xinfo({_quote(copy)})")]
    finally:
        conn.execute(f"DROP TABLE temp.{_quote(copy)}")
    if len(by_position) != len(columns):
        return columns
    return [
        (name, reported if reported and _sqlite_type_affinity(reported) == _sqlite_type_affinity(derived) else (derived or (reported if _sqlite_type_affinity(reported) == "BLOB" else "")))
        for (name, reported), derived in zip(columns, by_position)
    ]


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

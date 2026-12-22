"""Engine-native binding of a view definition (roadmap steps M1, M2, M3).

The binder has the engine itself create the original view on a connection
matview owns, reads back what the engine resolved, and leaves nothing behind:

    session = capture_session(caller_conn)          # read-only, idle caller only
    bound = bind_view(session, select_sql, connect)  # BoundView or CannotBind

``BoundView`` is the engine's answer: canonical SQL text, every relation the
definition reads (directly or through views), the base-table columns it reads,
the functions it calls, and the output columns with their names, order, native
types and (where the engine reports one) collation. ``CannotBind`` is an
explicit refusal with a reason class; the binder never guesses.

Contract (every engine):

* Binding settings are those of the registration session: ``capture_session``
  reads the parse/bind-time settings of the caller's connection (see
  ``RegistrationSession.settings``) and the owned connection applies them
  before creating the view. Writers' sessions are not consulted.
* The caller's connection is only read, and only while it is idle (no open
  transaction): reading it inside a transaction could take its snapshot or
  fail inside an aborted transaction. A busy or unknown transaction state is
  ``CannotBind(CALLER_BUSY)``.
* The owned connection comes from ``connect`` (SQLite: a private in-memory
  database by default). It must reach the same server and database as the
  caller; a different server, database or version is
  ``CannotBind(CONNECTION_MISMATCH)``. The binder closes it on every path.
* Nothing is left behind: PostgreSQL creates a TEMP view (a plain view where the role
  lacks TEMP) inside a transaction that is always rolled back; SQLite creates a TEMP view in a private
  database; MySQL/MariaDB (whose DDL autocommits) create a uniquely named view
  that is dropped on every path, and a view orphaned by a client crash is
  dropped by the next bind on the same schema an hour later
  (``STALE_BIND_VIEW_SECONDS``). A failed drop is ``CannotBind(CLEANUP_FAILED)``.

Registration on PostgreSQL and MySQL/MariaDB stores every output column with
the bound type and collation (``OutputColumn.column_type``) and checks, before
it commits, that the installed view reads back with exactly those
(``relation_outputs``); a view that cannot be bound is refused with
``CannotBind.remedy``. On every engine the maintenance triggers go on exactly
``BoundView.base_tables`` (checked after installing them with
``trigger_relations``) and watch the columns of ``BoundView.read_columns``;
a view whose relations the engine cannot all report is refused with
``dependency_remedies``. Functions are still shadowed: tests compare them
with the Python model (see ``test_binding.py``).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Any, Callable, ContextManager, Dict, FrozenSet, List, Optional, Sequence, Tuple, Union

__all__ = [
    "BindFailure",
    "BoundView",
    "CannotBind",
    "ColumnRead",
    "FunctionRef",
    "OutputColumn",
    "RegistrationSession",
    "RelationRef",
    "STALE_BIND_VIEW_SECONDS",
    "bind_view",
    "capture_session",
    "dependency_remedies",
    "driver_family",
    "owned_connector",
    "pg_canonicalize_identifier",
    "pg_canonicalize_overlong_identifiers",
    "postgres_creatable_schemas",
    "relation_outputs",
    "resolve_relations",
    "restoring_idle_caller",
    "result_evidence",
    "trigger_relations",
]

# A MySQL/MariaDB bind view older than this is a leftover of a crashed client
# and is reported: every statement of a bind runs under lock_wait_timeout and a
# statement time limit far below it.
STALE_BIND_VIEW_SECONDS = 3600


class BindFailure(str, enum.Enum):
    """Why a view could not be bound. Never a guess: each is an explicit outcome."""

    CALLER_BUSY = "caller_busy"  # caller has an open (or unreported) transaction
    UNSUPPORTED_ENGINE = "unsupported_engine"
    CONNECTION_MISMATCH = "connection_mismatch"  # owned connection reaches another server/db/version
    CONNECTION = "connection"  # the owned connection could not be opened or used
    NOT_ONE_STATEMENT = "not_one_statement"  # the text is not exactly one SELECT statement
    REJECTED = "rejected"  # the engine rejected the definition
    PRIVILEGE = "privilege"  # TEMP / CREATE VIEW / SELECT / SHOW VIEW privilege missing
    READ_ONLY = "read_only"  # replica, hot standby or read-only server
    SESSION_DEPENDENT = "session_dependent"  # needs state private to the caller's session
    TIMEOUT = "timeout"  # lock wait or statement timeout while binding
    CATALOG_INCOMPLETE = "catalog_incomplete"  # the engine did not report something required
    UNSTORABLE_TYPE = "unstorable_type"  # an output column has a type no table column can have
    CLEANUP_FAILED = "cleanup_failed"  # the bind object could not be dropped
    UNSUPPORTED_READ = "unsupported_read"  # the definition reads rows that matview cannot maintain
    ROW_LEVEL_SECURITY = "row_level_security"  # PostgreSQL: a table read has row-level security enabled
    CREATABLE_SCHEMA = "creatable_schema"  # PostgreSQL: another role can create objects in a schema the code must search


_REMEDIES = {
    BindFailure.CALLER_BUSY: "run the operation on a connection with no open transaction",
    BindFailure.UNSUPPORTED_ENGINE: "use psycopg2, PyMySQL or sqlite3, or pass bind_connect",
    BindFailure.CONNECTION: (
        "pass bind_connect (a callable that opens a new connection to the same database) to "
        "MaterializedViewManager, or create the manager from a database URL"
    ),
    BindFailure.CONNECTION_MISMATCH: "make bind_connect open a connection to the same server and database",
    BindFailure.NOT_ONE_STATEMENT: "register exactly one SELECT statement",
    BindFailure.REJECTED: "fix the definition so that the engine accepts it as a view",
    BindFailure.PRIVILEGE: (
        "grant the registering role TEMP on the database or CREATE on the first schema of its search_path, "
        "and SELECT on the pg_catalog tables it reads (PostgreSQL), or CREATE VIEW and DROP on its default schema (MySQL/MariaDB)"
    ),
    BindFailure.READ_ONLY: "register the view on the primary server",
    BindFailure.SESSION_DEPENDENT: (
        "drop the session's temporary tables named like the view's sources, select a default database "
        "(MySQL/MariaDB), or read tables of the main database only (SQLite)"
    ),
    BindFailure.TIMEOUT: "retry when no other session holds locks on the view's tables",
    BindFailure.CATALOG_INCOMPLETE: "grant the registering role read access to the catalog of the view's sources",
    BindFailure.UNSTORABLE_TYPE: "cast the column to a type a table can store",
    BindFailure.CLEANUP_FAILED: "drop the named bind view by hand, then retry",
    BindFailure.UNSUPPORTED_READ: (
        "read the current rows of tables and views only: drop the FOR SYSTEM_TIME clause (MariaDB history), or "
        "the PRAGMA table function or catalog table (SQLite); writes to the base tables cannot maintain a view "
        "over anything else"
    ),
    BindFailure.ROW_LEVEL_SECURITY: (
        "run the ALTER TABLE ... DISABLE ROW LEVEL SECURITY statements named above, which remove the security "
        "policy for every role (NO FORCE ROW LEVEL SECURITY alone is not enough: a writing role that is not the "
        "table owner is still filtered), or do not register views over tables with row-level security"
    ),
    BindFailure.CREATABLE_SCHEMA: (
        "run one of the alternatives named above as the schema owner or a superuser (each says what it costs), or register from a schema that only "
        "the registering role can create objects in (set the connection's search_path to it, for example "
        "options=-csearch_path%3Dmy_schema in the database URL), and keep other roles from creating objects in "
        "the schemas the view's functions, operators and types live in"
    ),
}


@dataclass(frozen=True)
class CannotBind:
    reason: BindFailure
    detail: str

    def __str__(self) -> str:
        return f"cannot bind ({self.reason.value}): {self.detail}"

    @property
    def remedy(self) -> str:
        """What the user can change so that the view binds."""
        return _REMEDIES[self.reason]


@dataclass(frozen=True)
class OutputColumn:
    """One output column, in the engine's own type vocabulary.

    ``native_type`` is the type a table column stores the values in:
    ``format_type()`` on PostgreSQL, with a domain unwrapped to its base type (a
    NOT NULL domain would reject the NULLs an outer join produces),
    ``COLUMN_TYPE`` on MySQL/MariaDB and the declared type on SQLite (empty for
    an expression, which has no declared type and so no affinity).

    ``collation`` is the engine's collation name for a collatable column, None
    where the column is not collatable. PostgreSQL: ``default`` means the
    database default; other names are quoted, and schema-qualified outside
    ``pg_catalog``. SQLite: ``BINARY``, ``NOCASE`` or ``RTRIM``; ``BINARY`` also
    stands for an expression with no collation of its own.

    ``nullable`` is None where the engine does not report it (PostgreSQL and
    SQLite views)."""

    name: str
    native_type: str
    collation: Optional[str]
    nullable: Optional[bool]

    def column_type(self, engine: str) -> str:
        """The type of a table column that stores this output: the native type
        with the output's collation (none for PostgreSQL's database default)."""
        if self.collation is None or (engine == "postgres" and self.collation == "default"):
            return self.native_type
        return f"{self.native_type} COLLATE {self.collation}"


@dataclass(frozen=True, order=True)
class RelationRef:
    """A relation the definition reads, directly or through another view.

    ``kind`` is ``table``, ``view``, ``materialized view``, ``foreign table``,
    ``partitioned table`` or ``partition`` (PostgreSQL: a partition, any
    level, of a partitioned table the definition reads). ``schema`` is the
    PostgreSQL schema, the MySQL database, or ``main`` on SQLite.
    ``storage_engine`` is the engine MySQL/MariaDB report for a base table
    (``information_schema.TABLES.ENGINE``, None when it reports none), and None
    elsewhere."""

    schema: str
    name: str
    kind: str
    storage_engine: Optional[str] = None

    @property
    def is_base(self) -> bool:
        return self.kind != "view"


@dataclass(frozen=True, order=True)
class ColumnRead:
    """A base-relation column the definition reads; ``column`` None is a read
    of the relation that names no column (``count(*)``, ``EXISTS``, a join
    that only multiplies rows)."""

    schema: str
    table: str
    column: Optional[str]


@dataclass(frozen=True, order=True)
class FunctionRef:
    """A non-built-in function the engine recorded as a dependency (PostgreSQL
    ``pg_depend``, MySQL ``VIEW_ROUTINE_USAGE``, MariaDB the canonical text) or every function call
    (SQLite authorizer). ``volatility`` is ``immutable``/``stable``/``volatile``
    (SQLite: ``deterministic``/``volatile``) or None when not reported."""

    schema: Optional[str]
    name: str
    volatility: Optional[str]
    returns_set: Optional[bool]


@dataclass(frozen=True)
class BoundView:
    engine: str  # EngineSubdialect value: sqlite, postgres, mysql, mariadb
    server_version: str
    canonical_sql: str
    outputs: Tuple[OutputColumn, ...]
    relations: Tuple[RelationRef, ...]
    # False when the definition may read relations that ``relations`` and
    # ``base_reads`` do not list (a user function's body, inheritance
    # children): the set must not be used to decide what to watch.
    relations_complete: bool
    base_reads: Tuple[ColumnRead, ...]
    # False when the columns read of some relation are not known (a whole-row
    # reference, text that could not be analysed, or incomplete relations):
    # treat every column of ``base_tables`` as read.
    column_reads_complete: bool
    functions: Tuple[FunctionRef, ...]
    settings: Tuple[Tuple[str, str], ...]
    # Assumptions the engine could not verify for this bind (for example MySQL
    # temporary tables of the caller's session, which no catalog lists).
    caveats: Tuple[str, ...] = ()
    # PostgreSQL: the schemas generated code resolves names in, between
    # ``pg_catalog`` and ``pg_temp``: the registering session's effective
    # schemas that no other role can create objects in. Empty when the engine
    # has no such path or the session has no usable schema.
    code_search_path: Tuple[str, ...] = ()
    # PostgreSQL GUC-dependent text/JSON/XML output formatting refusal, if any.
    guc_output_error: Optional[str] = None

    def __post_init__(self) -> None:
        assert self.relations_complete or not self.column_reads_complete, "columns of unlisted relations are unknown"

    @property
    def output_names(self) -> Tuple[str, ...]:
        return tuple(c.name for c in self.outputs)

    @property
    def base_tables(self) -> FrozenSet[Tuple[str, str]]:
        """(schema, name) of every base relation a write to which can change
        the view, partitions included: the tables its triggers go on."""
        return frozenset((r.schema, r.name) for r in self.relations if r.is_base) | frozenset(
            (r.schema, r.table) for r in self.base_reads
        )

    @property
    def read_columns(self) -> Optional[FrozenSet[str]]:
        """Lower-case names of the base-table columns read, over all tables;
        None when the engine does not report them all (watch every column)."""
        if not self.column_reads_complete:
            return None
        return frozenset(r.column.lower() for r in self.base_reads if r.column is not None)


@dataclass(frozen=True)
class RegistrationSession:
    """What binding needs from the registering session, read from the caller's
    connection by ``capture_session``.

    ``settings`` are the parse/bind-time settings, applied on the owned
    connection: PostgreSQL ``search_path``, ``standard_conforming_strings``,
    ``DateStyle``, ``IntervalStyle``, ``TimeZone``, ``transform_null_equals``,
    ``array_nulls`` and the current role; MySQL/MariaDB ``sql_mode``, the
    client/connection character sets and collation, ``div_precision_increment``,
    ``group_concat_max_len``, ``default_collation_for_utf8mb4`` (MySQL),
    ``old_mode`` (MariaDB) and the default database. SQLite has no such
    settings: ``schema_ddl`` (the main schema's tables and views) is replayed
    into a private database instead.
    """

    engine: str
    server_version: str
    identity: Tuple[str, ...]
    settings: Tuple[Tuple[str, str], ...]
    default_schema: Optional[str]
    # Folded names of the caller session's temporary relations (lower case;
    # ASCII-only folding on SQLite to match SQLite's identifier folding); None
    # when the engine cannot list them (MySQL, MariaDB < 11.2).
    temp_relations: Optional[FrozenSet[str]]
    schema_ddl: Tuple[str, ...] = ()
    # SQLite: the CREATE statements of the caller's temporary tables and
    # views, replayed as temporary so names resolve as in the caller.
    temp_schema_ddl: Tuple[str, ...] = ()
    # SQLite: names (lower case) of databases attached to the caller; its
    # non-built-in functions as (lower-case name, kind ``s``/``a``/``w``,
    # arity, flags) and collations (``PRAGMA function_list`` and
    # ``collation_list``), replayed as stubs where the private database
    # lacks them.
    attached: FrozenSet[str] = frozenset()
    # SQLite: (type, name, sql) of the objects a new private database of the
    # caller's driver already has. The bind accepts exactly these and does
    # not replay them (the caller's schema has them too).
    fresh_objects: FrozenSet[Tuple[str, str, Optional[str]]] = frozenset()
    functions: FrozenSet[Tuple[str, str, int, int]] = frozenset()
    collations: FrozenSet[str] = frozenset()


BindResult = Union[BoundView, CannotBind]
Connector = Callable[[], Any]


def _engine_module(engine: str) -> Any:
    if engine == "postgres":
        from matview.binding import _postgres

        return _postgres
    if engine in ("mysql", "mariadb"):
        from matview.binding import _mysql

        return _mysql
    from matview.binding import _sqlite

    return _sqlite


def capture_session(
    conn: Any, owned_transaction: bool = False, engine: Optional[str] = None
) -> Union[RegistrationSession, CannotBind]:
    """Read the registration session's binding settings from ``conn``.

    Only reads, and only while ``conn`` is idle; a read that began a driver
    transaction is rolled back, so the connection is left exactly as idle as
    it was. ``owned_transaction`` (SQLite only): an open transaction on
    ``conn`` is the reader's own, so the schema is read inside it.
    ``engine``: the engine family when the caller knows it (a SQLite
    connection behind a wrapper the driver check does not recognise)."""
    from matview.binding import _common

    engine = engine or _common.driver_family(conn)
    if engine is None:
        return CannotBind(BindFailure.UNSUPPORTED_ENGINE, f"unrecognised DB-API connection {type(conn).__name__}")
    if engine == "sqlite":
        from matview.binding import _sqlite

        return _sqlite.capture_session(conn, engine, owned_transaction=owned_transaction)
    assert not owned_transaction, "only a SQLite schema is read inside a transaction"
    return _engine_module(engine).capture_session(conn, engine)


def bind_view(session: RegistrationSession, select_sql: str, connect: Optional[Connector] = None) -> BindResult:
    """Have the engine bind ``select_sql`` (the body of a CREATE VIEW) on a
    connection opened by ``connect`` and owned (and closed) by the binder."""
    from matview.binding import _common

    body = _common.single_statement_body(select_sql, session.engine)
    if isinstance(body, CannotBind):
        return body
    module = _engine_module(session.engine)
    opener: Connector
    if connect is not None:
        opener = connect
    elif session.engine == "sqlite":
        opener = module.private_connector
    else:
        return CannotBind(BindFailure.CONNECTION, "a connect() callable is required for a server engine")
    try:
        conn = opener()
    except Exception as exc:  # the connector is caller code: any failure is a connection failure
        return CannotBind(BindFailure.CONNECTION, f"could not open the owned connection: {exc}")
    try:
        return module.bind(conn, session, body)
    finally:
        _common.close_quietly(conn)


def driver_family(conn: Any) -> Optional[str]:
    """``postgres``, ``mysql`` (MySQL or MariaDB) or ``sqlite``: the DB-API
    driver of ``conn`` (through SQLAlchemy proxies), None when unrecognised."""
    from matview.binding import _common

    return _common.driver_family(conn)


def restoring_idle_caller(conn: Any) -> ContextManager[None]:
    """Context for matview's own reads on the caller's ``conn``: an idle
    connection is idle again on exit, one with a transaction of the caller's
    own is left untouched."""
    from matview.binding import _common

    return _common.restoring_idle_caller(conn)


def owned_connector(conn: Any) -> Optional[Connector]:
    """A ``connect`` for ``bind_view`` that opens connections with the
    parameters of ``conn`` (psycopg2, PyMySQL), or None where they cannot be
    read back. SQLite: a private in-memory database opened with the driver
    module of ``conn`` (sqlite3, APSW, SQLCipher, sqlean, libSQL), so that the
    binder runs on the caller's own SQLite library."""
    from matview.binding import _common

    return _common.owned_connector(conn)


def dependency_remedies(bound: BoundView) -> Tuple[str, ...]:
    """What the user can change so that the engine reports every relation
    ``bound`` reads: one remedy per caveat that makes the relations
    incomplete."""
    module = _engine_module(bound.engine)
    remedies: Dict[str, str] = getattr(module, "REMEDIES", {})
    return tuple(dict.fromkeys(remedies[c] for c in bound.caveats if c in remedies))


def resolve_relations(
    conn: Any, engine: str, relations: Sequence[str]
) -> Tuple[Optional[Tuple[str, str]], ...]:
    """(schema, name) of the table each relation SQL text of ``relations``
    names, resolved by the engine on ``conn`` (in its current transaction and
    session) as a DDL statement there would resolve it; None where it names
    no table. The texts are matview's own (``MaterializedViewPlan.trigger_sources``)."""
    if not relations:
        return ()
    cur = conn.cursor()
    try:
        if engine == "postgres":
            cur.execute(
                "SELECT n.nspname, c.relname FROM unnest(%s::text[]) WITH ORDINALITY AS x(name, ord) "
                "LEFT JOIN pg_catalog.pg_class c ON c.oid = pg_catalog.to_regclass(x.name) "
                "LEFT JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace ORDER BY x.ord",
                (list(relations),),
            )
            return tuple(None if s is None else (str(s), str(n)) for s, n in cur.fetchall())
        from sqlglot import exp

        out: List[Optional[Tuple[str, str]]] = []
        for text in relations:
            table = exp.to_table(text, dialect="mysql" if engine in ("mysql", "mariadb") else "sqlite")
            if engine == "sqlite":
                # SQLite compares identifiers ASCII-case-insensitively: NOCASE.
                cur.execute("SELECT name FROM main.sqlite_schema WHERE type = 'table' AND name = ? COLLATE NOCASE",
                            (table.name,))
                found = [("main", str(r[0])) for r in cur.fetchall()]
            else:
                cur.execute("SELECT TABLE_SCHEMA, TABLE_NAME FROM information_schema.TABLES "
                            "WHERE TABLE_SCHEMA = COALESCE(%s, DATABASE()) AND TABLE_NAME = %s "
                            "AND TABLE_TYPE IN ('BASE TABLE', 'SYSTEM VERSIONED')", (table.db or None, table.name))
                found = [(str(r[0]), str(r[1])) for r in cur.fetchall()]
            out.append(found[0] if len(found) == 1 else None)
        return tuple(out)
    finally:
        cur.close()


def trigger_relations(
    conn: Any,
    engine: str,
    trigger_names: Sequence[str],
    schemas: Sequence[str] = (),
    function_schema: Optional[str] = None,
) -> Union[FrozenSet[Tuple[str, str]], CannotBind]:
    """(schema, table) of every relation carrying a trigger named in
    ``trigger_names``, read from the engine's trigger catalog on ``conn`` (in
    its current transaction). PostgreSQL trigger names are unique per table
    only: a trigger counts when its function is in ``function_schema`` (an
    unquoted name is folded to lower case); a partition's clone of a
    partitioned table's trigger has the same name. MySQL/MariaDB trigger
    names are unique per database only: the current database and ``schemas``
    are searched."""
    names = sorted(set(trigger_names))
    if not names:
        return frozenset()
    cur = conn.cursor()
    try:
        if engine == "sqlite":
            marks = ", ".join("?" for _ in names)
            # A trigger records its table as written in CREATE TRIGGER; SQLite names the table whatever the
            # ASCII case (NOCASE folds ASCII only, like SQLite's own identifier matching).
            spelled = ("COALESCE((SELECT r.name FROM main.sqlite_schema r WHERE r.type IN ('table', 'view') "
                       "AND r.name = tr.tbl_name COLLATE NOCASE), tr.tbl_name)")
            cur.execute(f"SELECT 'main', {spelled} FROM main.sqlite_schema tr WHERE tr.type = 'trigger' AND tr.name IN ({marks}) "
                        f"UNION SELECT 'temp', {spelled} FROM temp.sqlite_schema tr WHERE tr.type = 'trigger' AND tr.name IN ({marks})",
                        tuple(names + names))  # a tuple: libSQL rejects any other sequence
        elif engine == "postgres":
            assert function_schema is not None, "PostgreSQL trigger names are unique per table only"
            cur.execute("SELECT n.nspname, c.relname FROM pg_catalog.pg_trigger t "
                        "JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
                        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                        "JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid "
                        "JOIN pg_catalog.pg_namespace pn ON pn.oid = p.pronamespace "
                        "WHERE NOT t.tgisinternal AND (t.tgname = ANY(%s) OR t.tgname = ANY(%s)) AND pn.nspname = %s",
                        (names, [n.lower() for n in names], function_schema))
        elif engine in ("mysql", "mariadb"):
            searched = sorted(set(schemas))
            cur.execute("SELECT EVENT_OBJECT_SCHEMA, EVENT_OBJECT_TABLE FROM information_schema.TRIGGERS "
                        f"WHERE (TRIGGER_SCHEMA = DATABASE() OR TRIGGER_SCHEMA IN ({', '.join(['%s'] * len(searched)) or 'NULL'})) "
                        f"AND TRIGGER_NAME IN ({', '.join('%s' for _ in names)})",
                        tuple(searched) + tuple(names))
        else:
            return CannotBind(BindFailure.UNSUPPORTED_ENGINE, f"no trigger catalog reader for {engine}")
        return frozenset((str(schema), str(table)) for schema, table in cur.fetchall())
    finally:
        cur.close()


def relation_outputs(conn: Any, engine: str, relation: str) -> Union[Tuple[OutputColumn, ...], CannotBind]:
    """The columns of an existing table or view, read on ``conn`` (in its
    current transaction) exactly as a bound view's outputs are: what a
    registration compares with the bound view's outputs. ``relation`` is the
    name as SQL text on PostgreSQL (resolved like the DDL that created it),
    the plain name in the current database on MySQL/MariaDB."""
    cur = conn.cursor()
    try:
        if engine == "postgres":
            from matview.binding import _postgres

            return _postgres.relation_outputs(cur, relation)
        if engine in ("mysql", "mariadb"):
            from matview.binding import _mysql

            cur.execute("SELECT DATABASE()")
            return _mysql.relation_outputs(cur, str(cur.fetchall()[0][0]), relation)
        return CannotBind(BindFailure.UNSUPPORTED_ENGINE, f"no catalog reader for {engine}")
    finally:
        cur.close()


def result_evidence(
    conn: Any, engine: str, tables: Sequence[Tuple[str, str]], functions: Sequence[Tuple[str, str]]
) -> Tuple[str, ...]:
    """Canonical lines for the catalog state a view's result depends on and
    that changes without a trigger firing (see ``_pg_evidence``): the labels of
    the enums the columns of ``tables`` and the followed functions use, the
    definitions of the user ``functions`` the view calls and the expressions of
    stored generated columns, read on ``conn`` in its current transaction.
    Empty on the engines whose triggers or catalogs already cover these."""
    if engine != "postgres" or not (tables or functions):
        return ()
    from matview.binding import _pg_evidence
    from matview.connectivity import dbapi_connection_layers, dbapi_transaction_state

    # Only an idle autocommit connection has no transaction to hold a local setting.
    session_level = (
        any(getattr(layer, "autocommit", None) is True for layer in dbapi_connection_layers(conn))
        and dbapi_transaction_state(conn) is False
    )
    cur = conn.cursor()
    try:
        return _pg_evidence.result_evidence(cur, tables, functions, transaction_local=not session_level)
    finally:
        cur.close()


def postgres_creatable_schemas(conn: Any, schemas: Sequence[str]) -> FrozenSet[str]:
    """Which of ``schemas`` another role can create objects in (see
    ``_postgres._code_search_path``), read on ``conn`` in its current transaction."""
    from matview.binding import _postgres

    cur = conn.cursor()
    try:
        return _postgres.creatable_schemas(cur, schemas)
    finally:
        cur.close()


def pg_canonicalize_overlong_identifiers(conn: Any, sql: str) -> str:
    """Normalize PostgreSQL identifiers exceeding the live server's
    ``max_identifier_length`` using PostgreSQL's own ``::name::text`` cast."""
    from matview.binding import _postgres

    return _postgres.canonicalize_overlong_identifiers(conn, sql)


def pg_canonicalize_identifier(conn: Any, name: str) -> str:
    """Truncate a single PostgreSQL identifier string via the live server's
    ``::name::text`` cast."""
    from matview.binding import _postgres

    return _postgres.canonicalize_identifier(conn, name)

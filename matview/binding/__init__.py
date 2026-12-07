"""Engine-native binding of a view definition (shadow mode, roadmap step M1).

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
* Nothing is left behind: PostgreSQL creates a TEMP view inside a transaction
  that is always rolled back; SQLite creates a TEMP view in a private
  database; MySQL/MariaDB (whose DDL autocommits) create a uniquely named view
  that is dropped on every path, and a view orphaned by a client crash is
  dropped by the next bind on the same schema an hour later
  (``STALE_BIND_VIEW_SECONDS``). A failed drop is ``CannotBind(CLEANUP_FAILED)``.

This module is not wired into registration yet: it runs only in tests, which
compare it with the current Python model (see ``test_binding.py``).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Any, Callable, FrozenSet, Optional, Tuple, Union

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


@dataclass(frozen=True)
class CannotBind:
    reason: BindFailure
    detail: str

    def __str__(self) -> str:
        return f"cannot bind ({self.reason.value}): {self.detail}"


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


@dataclass(frozen=True, order=True)
class RelationRef:
    """A relation the definition reads, directly or through another view.

    ``kind`` is ``table``, ``view``, ``materialized view``, ``foreign table``
    or ``partitioned table``. ``schema`` is the PostgreSQL schema, the MySQL
    database, or ``main`` on SQLite."""

    schema: str
    name: str
    kind: str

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

    def __post_init__(self) -> None:
        assert self.relations_complete or not self.column_reads_complete, "columns of unlisted relations are unknown"

    @property
    def output_names(self) -> Tuple[str, ...]:
        return tuple(c.name for c in self.outputs)

    @property
    def base_tables(self) -> FrozenSet[Tuple[str, str]]:
        return frozenset((r.schema, r.name) for r in self.relations if r.is_base) | frozenset(
            (r.schema, r.table) for r in self.base_reads
        )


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
    # Lower-case names of the caller session's temporary relations; None when
    # the engine cannot list them (MySQL, MariaDB < 11.2).
    temp_relations: Optional[FrozenSet[str]]
    schema_ddl: Tuple[str, ...] = ()
    # SQLite: names (lower case) of databases attached to the caller, and of
    # the functions it can call (``PRAGMA function_list``), which tell a
    # caller-registered function from a misspelt one.
    attached: FrozenSet[str] = frozenset()
    functions: FrozenSet[str] = frozenset()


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


def capture_session(conn: Any) -> Union[RegistrationSession, CannotBind]:
    """Read the registration session's binding settings from ``conn``.

    Only reads, and only while ``conn`` is idle; a read that began a driver
    transaction is rolled back, so the connection is left exactly as idle as
    it was."""
    from matview.binding import _common

    engine = _common.driver_family(conn)
    if engine is None:
        return CannotBind(BindFailure.UNSUPPORTED_ENGINE, f"unrecognised DB-API connection {type(conn).__name__}")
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

"""Engine-independent helpers of the binder: driver family, statement
delimiting (sqlglot tokenizer, never regex), owned-connection hygiene."""

from __future__ import annotations

import contextlib
import importlib
import secrets
import sys
from typing import Any, Callable, Dict, Iterator, Optional, Union

from sqlglot.dialects.dialect import Dialect as SqlglotDialect
from sqlglot import TokenType

from matview.binding import BindFailure, CannotBind
from matview.connectivity import dbapi_connection_layers, dbapi_transaction_state

BIND_OBJECT_PREFIX = "__matview_bind_"
_TOKEN_BYTES = 8

_SQLGLOT_DIALECT = {"sqlite": "sqlite", "postgres": "postgres", "mysql": "mysql", "mariadb": "mysql"}


def _innermost(conn: Any) -> Any:
    return dbapi_connection_layers(conn)[-1]


_SQLITE_PACKAGES = ("sqlite3", "_sqlite3", "apsw", "pysqlite3", "sqlcipher3", "sqlean", "libsql", "libsql_experimental")
# libSQL's connection class reports the module ``builtins``: recognised by being an instance of its package's class.
_BUILTIN_CLASS_PACKAGES = ("libsql_experimental", "libsql")


def _sqlite_package(raw: Any) -> Optional[Any]:
    """The imported SQLite driver module of the physical connection ``raw``, None when it is not one."""
    package = type(raw).__module__.split(".")[0]
    if package == "_sqlite3":
        package = "sqlite3"
    if package in _SQLITE_PACKAGES:
        return importlib.import_module(package)
    for name in _BUILTIN_CLASS_PACKAGES:
        klass = getattr(sys.modules.get(name), "Connection", None)
        if isinstance(klass, type) and isinstance(raw, klass):
            return sys.modules[name]
    return None


def driver_family(conn: Any) -> Optional[str]:
    """``postgres``, ``mysql`` (MySQL or MariaDB) or ``sqlite`` from the DB-API
    driver of ``conn`` (through SQLAlchemy proxies), None when unrecognised."""
    raw = _innermost(conn)
    module = type(raw).__module__.split(".")[0]
    if module in ("psycopg2", "psycopg"):
        return "postgres"
    if module in ("pymysql", "MySQLdb", "mysql", "mariadb"):
        return "mysql"
    if _sqlite_package(raw) is not None:
        return "sqlite"
    return None


def _sqlite_private_connector(package: Any) -> Callable[[], Any]:
    """Opens a private in-memory database with the driver ``package`` itself: the
    caller's own SQLite library, so the binder's parse and bind are the caller's."""
    if package.__name__ == "apsw":
        return lambda: package.Connection(":memory:")

    def connect() -> Any:
        try:
            return package.connect(":memory:", isolation_level=None)
        except TypeError:  # a driver without the keyword is in autocommit mode already
            return package.connect(":memory:")

    return connect


def owned_connector(conn: Any) -> Optional[Callable[[], Any]]:
    """A callable that opens a new connection with the parameters of ``conn``
    (through SQLAlchemy proxies), or None for a driver whose parameters cannot
    be read back. SQLite: a private in-memory database of the caller's own
    driver."""
    raw = _innermost(conn)
    module = type(raw).__module__.split(".")[0]
    package = _sqlite_package(raw)
    if package is not None:
        return _sqlite_private_connector(package)
    if module == "psycopg2":
        import psycopg2

        params = {k: v for k, v in raw.info.dsn_parameters.items() if v != ""}
        if raw.info.password:
            params["password"] = raw.info.password
        return lambda: psycopg2.connect(**params)
    if module == "pymysql":
        import pymysql

        kw: Dict[str, Any] = dict(
            host=raw.host, port=raw.port, user=raw.user, password=raw.password, database=raw.db,
            unix_socket=raw.unix_socket, charset=raw.charset, collation=raw.collation,
            connect_timeout=raw.connect_timeout,
        )
        # TLS as the caller asked for it: required (explicit SSL options) with
        # the caller's SSLContext, disabled (`ssl` unset), else PyMySQL's
        # default, preferred, which falls back to plain TCP where the server
        # has no TLS. PyMySQL before 1.2 has no preferred mode: there `ssl`
        # is set only when required.
        if not raw.ssl:
            kw["ssl_disabled"] = True
        elif getattr(raw, "_ssl_required", True):
            kw["ssl"] = raw.ctx
        return lambda: pymysql.connect(**kw)
    return None


def caller_is_idle(conn: Any) -> Optional[CannotBind]:
    """None when ``conn`` reports no open transaction, else why it is not read."""
    state = dbapi_transaction_state(conn)
    if state is None:
        return CannotBind(
            BindFailure.CALLER_BUSY,
            "the driver does not report the connection's transaction state, so reading it could disturb a transaction",
        )
    if state:
        return CannotBind(
            BindFailure.CALLER_BUSY,
            "the connection has an open transaction; binding settings are read only from an idle connection",
        )
    return None


def end_caller_read(conn: Any) -> None:
    """After reading an idle caller: end the transaction a non-autocommit
    driver began for the read, restoring the idle state."""
    if dbapi_transaction_state(conn):
        conn.rollback()


@contextlib.contextmanager
def restoring_idle_caller(conn: Any) -> Iterator[None]:
    """Run matview's own reads on ``conn`` and leave it as found. A connection
    idle on entry is idle on exit: the transaction a non-autocommit driver
    began for the reads is ended, also when they fail. A connection with an
    open (or unreported) transaction is the caller's own and is never ended."""
    was_idle = dbapi_transaction_state(conn) is False
    try:
        yield
    finally:
        if was_idle:
            try:
                end_caller_read(conn)
            except Exception:  # a broken caller connection stays broken; nothing of ours is in it
                pass


def single_statement_body(text: str, engine: str) -> Union[str, CannotBind]:
    """The text up to an optional trailing ``;``; CannotBind unless it is one
    statement. The binder splices the text after ``CREATE VIEW .. AS``, so a
    second statement would run on the owned connection."""
    try:
        tokens = SqlglotDialect.get_or_raise(_SQLGLOT_DIALECT[engine]).tokenize(text)
    except Exception as exc:  # sqlglot raises TokenError and others for unlexable text
        return CannotBind(BindFailure.NOT_ONE_STATEMENT, f"the statement boundary cannot be determined: {exc}")
    semicolons = [i for i, tok in enumerate(tokens) if tok.token_type == TokenType.SEMICOLON]
    if not semicolons:
        body = text
    else:
        first = semicolons[0]
        if any(tok.token_type != TokenType.SEMICOLON for tok in tokens[first:]):
            return CannotBind(BindFailure.NOT_ONE_STATEMENT, "the text holds more than one statement")
        body = text[: tokens[first].start]
    if not body.strip():
        return CannotBind(BindFailure.NOT_ONE_STATEMENT, "the text is empty")
    return body


def bind_object_name(server_time: Optional[int] = None) -> str:
    """A fresh bind-object name. MySQL/MariaDB embed the server's UNIX time
    of creation (``<prefix><time>_<random>``) so leftovers can be aged."""
    stamp = "" if server_time is None else f"{server_time}_"
    return f"{BIND_OBJECT_PREFIX}{stamp}{secrets.token_hex(_TOKEN_BYTES)}"


def bind_object_time(name: str) -> Optional[int]:
    """The time embedded in a name of exactly the shape ``bind_object_name``
    generates with a server time, else None."""
    if not name.startswith(BIND_OBJECT_PREFIX):
        return None
    stamp, _, token = name[len(BIND_OBJECT_PREFIX):].partition("_")
    if not (stamp.isascii() and stamp.isdigit()):
        return None
    if len(token) != 2 * _TOKEN_BYTES or not set(token) <= set("0123456789abcdef"):
        return None
    return int(stamp)


def close_quietly(conn: Any) -> None:
    try:
        conn.close()
    except Exception:  # closing a broken owned connection: the server ends its session anyway
        pass


def message(exc: BaseException) -> str:
    return " ".join(str(exc).split())

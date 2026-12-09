"""Engine-independent helpers of the binder: driver family, statement
delimiting (sqlglot tokenizer, never regex), owned-connection hygiene."""

from __future__ import annotations

import contextlib
import secrets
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


def driver_family(conn: Any) -> Optional[str]:
    """``postgres``, ``mysql`` (MySQL or MariaDB) or ``sqlite`` from the DB-API
    driver of ``conn`` (through SQLAlchemy proxies), None when unrecognised."""
    module = type(_innermost(conn)).__module__.split(".")[0]
    if module in ("psycopg2", "psycopg"):
        return "postgres"
    if module in ("pymysql", "MySQLdb", "mysql", "mariadb"):
        return "mysql"
    if module in ("sqlite3", "_sqlite3", "apsw", "pysqlite3", "sqlcipher3", "libsql", "libsql_experimental"):
        return "sqlite"
    return None


def owned_connector(conn: Any) -> Optional[Callable[[], Any]]:
    """A callable that opens a new connection with the parameters of ``conn``
    (through SQLAlchemy proxies), or None for a driver whose parameters cannot
    be read back. SQLite needs none: the binder uses a private database."""
    raw = _innermost(conn)
    module = type(raw).__module__.split(".")[0]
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

"""SQLAlchemy URL normalization, connection/proxy management, and cross-engine schema introspection."""

from __future__ import annotations

import copy
import dataclasses
import sqlite3
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from sqlglot import TokenType as SQLGlotTokenType

from sqlalchemy import create_engine as _sa_create_engine, event as _sa_event, inspect as _sa_inspect
from sqlalchemy.engine import Connection as _SAConnection, Engine as _SAEngine
from sqlalchemy.engine.url import URL as _SAURL, make_url as _sa_make_url
from sqlalchemy.pool import NullPool as _SANullPool

from .engines import (
    DEFAULT_OBJECT_PREFIX,
    normalize_object_prefix,
    Dialect,
    EngineSubdialect,
    EngineVersion,
    _extract_packaging_and_tuple,
    _extract_version_tuple,
    _read_mariadb_div_precision_increment,
    _read_mysql_connection_collation,
    with_probed_sqlite_statistics,
    parse_engine_version,
)
from .logical_ir import ColumnDef, TableIndexDef, TableSchema
from .sql_frontend import _strip_sql_comments, _tokenize_sql, parse_table_index_def, parse_table_schema
from .sql_type_text import parse_type_text

def detect_engine_version(
    conn: Any,
    hint_dialect: Optional[Dialect | str | EngineVersion] = None,
) -> EngineVersion:
    """Detect the engine of ``conn`` (see ``_detect_engine_version``) and, on SQLite,
    probe the connection for statistical aggregates that differ from the exact
    definition, whatever path (attribute, hint, pinned version) produced the
    version."""
    return with_probed_sqlite_statistics(unwrap_dbapi_connection(conn)[0], _detect_engine_version(conn, hint_dialect))


def _detect_engine_version(
    conn: Any,
    hint_dialect: Optional[Dialect | str | EngineVersion] = None,
) -> EngineVersion:
    """
    Autodetects the database engine (`Dialect`), subdialect (`sqlite`, `postgres`, `mysql`, `mariadb`),
    and exact server version `(major, minor, patch)` from a live database connection.
    """
    if isinstance(hint_dialect, EngineVersion):
        return hint_dialect

    unwrapped_conn, _, _, sa_dialect = unwrap_dbapi_connection(conn)
    if unwrapped_conn is not conn:
        return _detect_engine_version(
            unwrapped_conn,
            hint_dialect=hint_dialect if hint_dialect is not None else sa_dialect,
        )

    # 1. Explicit engine_version attribute on connection or adapter
    conn_ev = getattr(conn, "engine_version", None)
    if isinstance(conn_ev, EngineVersion):
        return conn_ev
    if isinstance(conn_ev, str) and conn_ev.strip():
        return parse_engine_version(conn_ev, default_dialect=getattr(conn, "dialect", hint_dialect))

    # 2. Determine candidate dialect from connection attributes, class/module name, or hint_dialect
    cand_dialect: Optional[Dialect] = None
    cand_sub: Optional[EngineSubdialect] = None
    if isinstance(hint_dialect, Dialect):
        cand_dialect = hint_dialect
    elif isinstance(hint_dialect, str) and hint_dialect.strip():
        parsed_hint = parse_engine_version(hint_dialect)
        # If the hint string already contains an explicit version number (e.g. 'postgres:17'), honor it if query fails
        cand_dialect = parsed_hint.dialect
        cand_sub = parsed_hint.subdialect

    conn_d = getattr(conn, "dialect", None)
    if cand_dialect is None and conn_d is not None:
        if isinstance(conn_d, Dialect):
            cand_dialect = conn_d
        elif isinstance(conn_d, str):
            cand_dialect = parse_engine_version(conn_d).dialect

    mod_cls = f"{type(conn).__module__}.{type(conn).__qualname__}".lower()
    if cand_dialect is None:
        if isinstance(conn, sqlite3.Connection) or any(
            k in mod_cls for k in ("sqlite", "apsw", "sqlcipher", "sqlean", "libsql")
        ):
            cand_dialect = Dialect.SQLITE
        elif any(k in mod_cls for k in ("psycopg", "pg8000", "asyncpg", "postgres", "pgsql")):
            cand_dialect = Dialect.POSTGRES
        elif any(k in mod_cls for k in ("pymysql", "mysqldb", "mariadb", "mysql")):
            cand_dialect = Dialect.MYSQL

    # 3. Query the live connection for its exact version string
    try:
        cur = conn.cursor()
    except Exception:
        return parse_engine_version(
            hint_dialect if isinstance(hint_dialect, str) else None,
            default_dialect=cand_dialect or Dialect.SQLITE,
        )

    try:
        if cand_dialect == Dialect.SQLITE:
            try:
                cur.execute("SELECT sqlite_version();")
                row = cur.fetchone()
                if row and row[0]:
                    v_str = str(row[0])
                    return parse_engine_version(f"sqlite:{v_str}", default_dialect=Dialect.SQLITE)
            except Exception:
                pass
            return parse_engine_version("sqlite", default_dialect=Dialect.SQLITE)

        if cand_dialect == Dialect.POSTGRES:
            raw_v = ""
            ver_tuple: Optional[Tuple[int, int, int]] = None
            try:
                cur.execute("SHOW server_version_num;")
                r_num = cur.fetchone()
                if r_num and r_num[0]:
                    num_s = str(r_num[0]).strip()
                    ver_tuple = _extract_version_tuple(num_s, (14, 0, 0))
                    raw_v = num_s
            except Exception:
                pass
            try:
                cur.execute("SELECT version();")
                r_v = cur.fetchone()
                if r_v and r_v[0]:
                    raw_v = str(r_v[0]).strip()
                    if ver_tuple is None:
                        ver_tuple = _extract_version_tuple(raw_v, (14, 0, 0))
            except Exception:
                pass
            if ver_tuple is not None:
                return EngineVersion(Dialect.POSTGRES, EngineSubdialect.POSTGRES, ver_tuple, raw_v)
            return parse_engine_version(
                hint_dialect if isinstance(hint_dialect, str) else None,
                default_dialect=Dialect.POSTGRES,
            )

        if cand_dialect == Dialect.MYSQL:
            try:
                cur.execute("SELECT VERSION();")
                row = cur.fetchone()
                if row and row[0]:
                    v_str = str(row[0]).strip()
                    if "mariadb" in v_str.lower() or cand_sub == EngineSubdialect.MARIADB:
                        ver = _extract_version_tuple(v_str, (11, 4, 0))
                        div_increment = _read_mariadb_div_precision_increment(cur)
                        return EngineVersion(
                            Dialect.MYSQL, EngineSubdialect.MARIADB, ver, v_str, div_increment,
                            mysql_connection_collation=_read_mysql_connection_collation(cur),
                        )
                    ver = _extract_version_tuple(v_str, (8, 0, 0))
                    return EngineVersion(
                        Dialect.MYSQL, EngineSubdialect.MYSQL, ver, v_str,
                        mysql_connection_collation=_read_mysql_connection_collation(cur),
                    )
            except Exception:
                pass
            return parse_engine_version(
                hint_dialect if isinstance(hint_dialect, str) else None,
                default_dialect=cand_sub.value if cand_sub else Dialect.MYSQL,
            )

        # 4. Unknown connection class with no dialect hint: probe SQLite -> Postgres -> MySQL/MariaDB
        try:
            cur.execute("SELECT sqlite_version();")
            row = cur.fetchone()
            if row and row[0]:
                v_str = str(row[0])
                return parse_engine_version(f"sqlite:{v_str}", default_dialect=Dialect.SQLITE)
        except Exception:
            pass
        try:
            cur.execute("SELECT version();")
            row = cur.fetchone()
            if row and row[0]:
                v_str = str(row[0]).strip()
                if "postgres" in v_str.lower() or "cockroach" in v_str.lower() or "yugabyte" in v_str.lower():
                    pkg_v, ver = _extract_packaging_and_tuple(v_str, (14, 0, 0))
                    return EngineVersion(
                        Dialect.POSTGRES,
                        EngineSubdialect.POSTGRES,
                        ver,
                        v_str,
                        packaging_version=pkg_v,
                    )
                if "mariadb" in v_str.lower():
                    pkg_v, ver = _extract_packaging_and_tuple(v_str, (11, 4, 0))
                    div_increment = _read_mariadb_div_precision_increment(cur)
                    return EngineVersion(
                        Dialect.MYSQL,
                        EngineSubdialect.MARIADB,
                        ver,
                        v_str,
                        div_increment,
                        packaging_version=pkg_v,
                        mysql_connection_collation=_read_mysql_connection_collation(cur),
                    )
                pkg_v, ver = _extract_packaging_and_tuple(v_str, (8, 0, 0))
                return EngineVersion(
                    Dialect.MYSQL,
                    EngineSubdialect.MYSQL,
                    ver,
                    v_str,
                    packaging_version=pkg_v,
                    mysql_connection_collation=_read_mysql_connection_collation(cur),
                )
        except Exception:
            pass
        return parse_engine_version("sqlite", default_dialect=Dialect.SQLITE)
    finally:
        close_fn = getattr(cur, "close", None)
        if callable(close_fn):
            close_fn()



def normalize_sqlalchemy_url(
    conn_or_url: str, dialect: Optional[Dialect] = None
) -> Tuple[_SAURL, Dialect, Dict[str, Any]]:
    """
    Normalize a database URL or SQLite path into a SQLAlchemy `URL`, inferred
    `Dialect`, and keyword `connect_args` for `sqlalchemy.create_engine`.
    """
    raw = conn_or_url.strip()
    u_low = raw.lower()
    connect_args: Dict[str, Any] = {}

    if "://" in raw:
        normalized_str = raw
        if u_low.startswith("postgres://"):
            normalized_str = "postgresql+psycopg2://" + raw[len("postgres://") :]
        elif u_low.startswith("postgresql://"):
            normalized_str = "postgresql+psycopg2://" + raw[len("postgresql://") :]
        elif u_low.startswith("mariadb://"):
            normalized_str = "mysql+pymysql://" + raw[len("mariadb://") :]
        elif u_low.startswith("mysql://"):
            normalized_str = "mysql+pymysql://" + raw[len("mysql://") :]
        sa_url = _sa_make_url(normalized_str)
    else:
        db_path = raw
        if db_path == ":memory:":
            sa_url = _sa_make_url("sqlite:///:memory:")
        else:
            sa_url = _SAURL.create(drivername="sqlite", database=db_path)

    backend = sa_url.get_backend_name().lower()
    if backend in ("postgresql", "postgres"):
        eff_dialect = Dialect.POSTGRES
    elif backend in ("mysql", "mariadb"):
        eff_dialect = Dialect.MYSQL
        query_map = dict(sa_url.query)
        if "unix_socket" in query_map:
            sock_val = query_map.pop("unix_socket")
            connect_args["unix_socket"] = sock_val[-1] if isinstance(sock_val, tuple) else sock_val
            sa_url = sa_url.set(query=query_map)
    else:
        eff_dialect = dialect or Dialect.SQLITE

    return sa_url, eff_dialect, connect_args


def connect_database_via_sqlalchemy(
    conn_or_url: str, dialect: Optional[Dialect] = None
) -> Tuple[Any, Dialect, _SAEngine]:
    """
    Connect to SQLite, PostgreSQL, or MySQL/MariaDB using SQLAlchemy's unified
    URL parser and `create_engine`, returning `(raw_dbapi_conn, dialect, engine)`.
    """
    sa_url, eff_dialect, connect_args = normalize_sqlalchemy_url(conn_or_url, dialect=dialect)
    engine_kwargs: Dict[str, Any] = {"poolclass": _SANullPool}
    if connect_args:
        engine_kwargs["connect_args"] = connect_args
    engine = _sa_create_engine(sa_url, **engine_kwargs)
    try:
        raw_conn = engine.raw_connection()
    except Exception:
        engine.dispose()
        raise
    return raw_conn, eff_dialect, engine


def unwrap_dbapi_connection(
    conn_or_sa: Any,
) -> Tuple[Any, Optional[_SAEngine], Optional[_SAConnection], Optional[Dialect]]:
    """
    Unwrap a SQLAlchemy `Engine`, `Connection`, or pool `_ConnectionFairy` into
    `(dbapi_conn, owned_engine_to_dispose, sa_conn_if_any, inferred_dialect)`.
    Plain DB-API connections are returned unchanged with `None` SQLAlchemy handles.
    """
    def _dialect_from_sa_name(name: str) -> Optional[Dialect]:
        n = (name or "").lower()
        if "postgres" in n:
            return Dialect.POSTGRES
        if "mysql" in n or "mariadb" in n:
            return Dialect.MYSQL
        if "sqlite" in n:
            return Dialect.SQLITE
        return None

    if isinstance(conn_or_sa, _SAEngine):
        inferred = _dialect_from_sa_name(conn_or_sa.dialect.name)
        raw_conn = conn_or_sa.raw_connection()
        return raw_conn, None, None, inferred
    if isinstance(conn_or_sa, _SAConnection):
        inferred = _dialect_from_sa_name(conn_or_sa.dialect.name)
        fairy = conn_or_sa.connection
        inner = getattr(fairy, "dbapi_connection", None) or getattr(fairy, "driver_connection", None) or fairy
        return inner, None, conn_or_sa, inferred
    if hasattr(conn_or_sa, "driver_connection") and hasattr(conn_or_sa, "detach"):
        inner = getattr(conn_or_sa, "dbapi_connection", None) or getattr(conn_or_sa, "driver_connection", None)
        if inner is not None:
            return inner, None, None, None
    return conn_or_sa, None, None, None


def dbapi_connection_layers(conn: Any) -> List[Any]:
    """Return ``conn`` followed by the physical DB-API connections it wraps.

    SQLAlchemy pool proxies (``_ConnectionFairy`` / ``PoolProxiedConnection``)
    forward attribute reads to the driver but not attribute writes, so state
    changes such as ``autocommit`` must target the physical connection.
    """
    layers: List[Any] = []
    pending = [conn]
    # Bounded: a proxy chain is at most a few layers deep, and a permissive
    # __getattr__ (mocks) must not produce an endless chain.
    while pending and len(layers) < 4:
        obj = pending.pop(0)
        if obj is None or any(obj is seen for seen in layers):
            continue
        layers.append(obj)
        for attr in ("dbapi_connection", "driver_connection"):
            try:
                inner = getattr(obj, attr, None)
            except Exception:
                inner = None
            if inner is not None and inner is not obj:
                pending.append(inner)
    return layers


def _layer_transaction_state(obj: Any) -> Optional[bool]:
    """Positively reported transaction state of one connection layer, else None.

    Recognized reports: ``in_transaction`` (sqlite3 and SQLite-compatible
    drivers, mysql-connector), ``get_transaction_status()`` (psycopg2) and
    ``info.transaction_status`` (psycopg 3), where only IDLE (0) is idle, and
    PyMySQL's ``server_status`` SERVER_STATUS_IN_TRANS bit.
    """
    try:
        flag = getattr(obj, "in_transaction", None)
    except Exception:
        flag = None
    if isinstance(flag, bool):
        return flag
    try:
        getter = getattr(obj, "get_transaction_status", None)
    except Exception:
        getter = None
    if callable(getter):
        try:
            status = getter()
        except Exception:
            status = None
        if isinstance(status, int) and not isinstance(status, bool):
            return status != 0
    try:
        info = getattr(obj, "info", None)
        status = getattr(info, "transaction_status", None)
    except Exception:
        status = None
    if isinstance(status, int) and not isinstance(status, bool):
        return int(status) != 0
    try:
        server_status = getattr(obj, "server_status", None)
    except Exception:
        server_status = None
    if isinstance(server_status, int) and not isinstance(server_status, bool):
        return bool(server_status & 0x0001)  # SERVER_STATUS_IN_TRANS
    return None


def dbapi_transaction_state(conn: Any) -> Optional[bool]:
    """Whether ``conn`` has an open transaction: True, False, or None if unknown.

    Every layer of a wrapped connection is consulted; a transaction reported
    by any layer (for example one opened directly on the raw driver behind an
    idle-looking wrapper) counts as open.
    """
    states = [_layer_transaction_state(layer) for layer in dbapi_connection_layers(conn)]
    known = [state for state in states if state is not None]
    if not known:
        return None
    return any(known)


class _NonClosingConnectionProxy:
    """
    Read-only connection proxy for SQLAlchemy schema inspection that keeps
    caller connections open and suppresses pool-level commit/rollback resets.
    """

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        return None


def _can_use_sqlalchemy_inspector(conn: Any) -> bool:
    if isinstance(conn, (_SAEngine, _SAConnection, sqlite3.Connection)):
        return True
    if hasattr(conn, "driver_connection") and hasattr(conn, "detach"):
        return True
    mod_cls = f"{type(conn).__module__}.{type(conn).__qualname__}".lower()
    return any(k in mod_cls for k in ("psycopg", "pymysql"))


def _format_sa_column_type(
    col_type: Any,
    dialect: Dialect,
    *,
    _in_array: bool = False,
) -> str:
    # A PostgreSQL domain (SQLAlchemy's postgresql.DOMAIN, possibly over
    # another domain) is stored and compared as its base type; its name is not
    # a type the backing table can be declared with. SQLAlchemy does not
    # reflect the base type's modifiers (VARCHAR(10) comes back as VARCHAR), so
    # an unconstrained VARCHAR stays VARCHAR (the result type the view reports).
    # The reflected base type also carries the domain's collation, "default"
    # for an uncollated domain, which is not a collation name; an explicit
    # collation is kept with its original spelling.
    from_domain = False
    while type(col_type).__name__ == "DOMAIN" and getattr(col_type, "data_type", None) is not None:
        col_type = col_type.data_type
        from_domain = True
    if (
        dialect == Dialect.POSTGRES
        and type(col_type).__name__ == "ARRAY"
        and getattr(col_type, "item_type", None) is not None
    ):
        item_t = col_type.item_type
        arr_collation: Optional[str] = None
        if getattr(item_t, "collation", None):
            coll_s = str(item_t.collation)
            arr_collation = None if coll_s.lower() == "default" else coll_s
            item_t = copy.copy(item_t)
            item_t.collation = None
        elem_str = _format_sa_column_type(item_t, dialect, _in_array=True)
        if elem_str.upper() == "NULL":
            return "NULL"
        dims = getattr(col_type, "dimensions", None)
        n_dims = int(dims) if isinstance(dims, int) and dims > 0 else 1
        arr_ddl = f"{elem_str}{'[]' * n_dims}"
        if arr_collation:
            quoted_coll = '"' + arr_collation.replace('"', '""') + '"'
            arr_ddl = f"{arr_ddl} COLLATE {quoted_coll}"
        return arr_ddl
    if (
        dialect == Dialect.POSTGRES
        and type(col_type).__name__ in ("ENUM", "Enum")
        and getattr(col_type, "name", None)
    ):
        enum_name = '"' + str(col_type.name).replace('"', '""') + '"'
        enum_schema = getattr(col_type, "schema", None)
        if enum_schema:
            quoted_schema = '"' + str(enum_schema).replace('"', '""') + '"'
            return f"{quoted_schema}.{enum_name}"
        return enum_name
    domain_collation: Optional[str] = None
    if from_domain and getattr(col_type, "collation", None):
        coll = str(col_type.collation)
        domain_collation = None if coll.lower() == "default" else coll
        col_type = copy.copy(col_type)
        col_type.collation = None
    precision = getattr(col_type, "precision", None)
    scale = getattr(col_type, "scale", None)
    raw_str = str(col_type).upper()
    raw_tt = parse_type_text(raw_str, dialect)
    head_words = set(raw_tt.head_words) if raw_tt is not None else set()
    first_head = raw_tt.head_words[0] if raw_tt is not None and raw_tt.head_words else ""
    if precision is not None and scale is not None and (
        "NUMERIC" in head_words or "DECIMAL" in head_words
    ):
        raw_str = f"DECIMAL({int(precision)}, {int(scale)})"
    elif (from_domain or _in_array) and first_head == "VARCHAR" and not getattr(col_type, "length", None):
        raw_str = "VARCHAR"
    elif (
        dialect == Dialect.POSTGRES and (from_domain or _in_array)
        and raw_str == "CHAR" and not getattr(col_type, "length", None)
    ):
        # CHAR without its reflected length (a domain's base type, an array
        # element) would be CHAR(1); BPCHAR is the unbounded blank-padded type
        # (same result type as CHAR(n)).
        raw_str = "BPCHAR"
    elif dialect == Dialect.POSTGRES and first_head == "VARCHAR" and not getattr(col_type, "length", None):
        raw_str = "VARCHAR"
    elif dialect == Dialect.POSTGRES and raw_str in ("TIMESTAMP", "TIME"):
        # SQLAlchemy prints TIMESTAMP(precision=p, timezone=True) as plain
        # TIMESTAMP and TIME(precision=p, timezone=True) as plain TIME.
        # Preserve explicit precision (including 0, since PG defaults to 6)
        # and timezone modifier.
        prec_str = f"({int(precision)})" if precision is not None else ""
        tz_str = " WITH TIME ZONE" if getattr(col_type, "timezone", False) else ""
        raw_str = f"{raw_str}{prec_str}{tz_str}"
    elif dialect == Dialect.POSTGRES and raw_str == "INTERVAL":
        fields = getattr(col_type, "fields", None)
        fields_str = f" {str(fields).strip().upper()}" if fields else ""
        prec_str = f"({int(precision)})" if precision is not None else ""
        raw_str = f"INTERVAL{fields_str}{prec_str}"
    elif dialect == Dialect.POSTGRES and raw_str == "BIT":
        # SQLAlchemy's PostgreSQL BIT prints as bare "BIT" without its width or
        # VARYING modifier; bare BIT in DDL means BIT(1).
        bit_len = getattr(col_type, "length", None)
        if getattr(col_type, "varying", False):
            raw_str = f"BIT VARYING({int(bit_len)})" if bit_len is not None else "BIT VARYING"
        elif bit_len is not None:
            raw_str = f"BIT({int(bit_len)})"
    elif dialect == Dialect.MYSQL and raw_str in ("TIME", "DATETIME", "TIMESTAMP"):
        # SQLAlchemy prints MySQL TIME(fsp=n)/DATETIME(fsp=n)/TIMESTAMP(fsp=n)
        # without their fractional-seconds precision, silently truncating or
        # rounding sub-second values in backing columns and MIN/MAX deltas.
        fsp = getattr(col_type, "fsp", None)
        if fsp is not None and int(fsp) > 0:
            raw_str = f"{raw_str}({int(fsp)})"
    elif (
        dialect == Dialect.MYSQL
        and raw_str in ("FLOAT", "DOUBLE", "REAL")
        and precision is not None
        and scale is not None
    ):
        # SQLAlchemy prints MySQL FLOAT(M,D)/DOUBLE(M,D) without (M,D); the
        # fixed decimals change MariaDB's VAR/STDDEV result rounding and the
        # column's result metadata, as the information_schema path keeps.
        raw_str = f"{raw_str}({int(precision)},{int(scale)})"
    elif dialect == Dialect.MYSQL and raw_str == "BIT" and getattr(col_type, "length", None):
        # SQLAlchemy's MySQL BIT prints without its width; the width decides
        # MySQL's MIN/MAX result types (BIT(1..9) vs BIT(10..64)).
        raw_str = f"BIT({int(col_type.length)})"
    elif dialect == Dialect.MYSQL and raw_str in ("ENUM", "SET"):
        # SQLAlchemy prints MySQL ENUM/SET without their members, which is
        # not valid DDL for a backing column that keeps the type.
        members = getattr(col_type, "enums", None) or getattr(col_type, "values", None)
        if members:
            raw_str = raw_str + "(" + ", ".join("'" + str(m).replace("'", "''") + "'" for m in members) + ")"
    if getattr(col_type, "unsigned", False):
        cur_tt = parse_type_text(raw_str, dialect)
        if cur_tt is None or "UNSIGNED" not in cur_tt.words:
            raw_str = f"{raw_str} UNSIGNED"
    if domain_collation:
        raw_str = f'{raw_str} COLLATE "{domain_collation}"'
    return raw_str


_PG_NATIVE_ARRAY_TYPES_SQL = """
WITH RECURSIVE unwrapped AS (
    SELECT oid, oid AS base_oid, typtypmod AS base_mod, typtype, typbasetype, typcategory, typelem, typcollation
    FROM pg_catalog.pg_type
    UNION ALL
    SELECT u.oid, p.oid,
           CASE WHEN u.base_mod <> -1 THEN u.base_mod ELSE p.typtypmod END,
           p.typtype, p.typbasetype, p.typcategory, p.typelem, p.typcollation
    FROM unwrapped u
    JOIN pg_catalog.pg_type p ON p.oid = u.typbasetype
    WHERE u.typtype = 'd'
)
SELECT cl.relname,
       a.attname,
       (CASE
           WHEN u.typcategory = 'A' AND et.typtype = 'd'
               THEN pg_catalog.format_type(
                   ue.base_oid,
                   CASE WHEN a.atttypmod <> -1 THEN a.atttypmod ELSE ue.base_mod END
               ) || '[]'
           WHEN u.base_oid = 'pg_catalog.bpchar'::pg_catalog.regtype
                AND a.atttypmod = -1 AND u.base_mod = -1
               THEN 'bpchar'
           WHEN t.typtype = 'd'
               THEN pg_catalog.format_type(
                   u.base_oid,
                   CASE WHEN a.atttypmod <> -1 THEN a.atttypmod ELSE u.base_mod END
               )
           ELSE pg_catalog.format_type(a.atttypid, a.atttypmod)
       END)
       || CASE
           WHEN co.oid IS NOT NULL
               THEN ' COLLATE ' || pg_catalog.quote_ident(cn.nspname) || '.' || pg_catalog.quote_ident(co.collname)
           ELSE ''
       END AS resolved_type
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class cl ON cl.oid = a.attrelid
JOIN pg_catalog.pg_type t ON t.oid = a.atttypid
JOIN unwrapped u ON u.oid = t.oid AND u.typtype <> 'd'
LEFT JOIN pg_catalog.pg_type et ON et.oid = u.typelem AND u.typcategory = 'A'
LEFT JOIN unwrapped ue ON ue.oid = et.oid AND ue.typtype <> 'd'
LEFT JOIN pg_catalog.pg_collation co
       ON co.oid = a.attcollation
      AND a.attcollation <> 0
      AND a.attcollation <> CASE
          WHEN u.typcategory = 'A' AND et.typtype = 'd' THEN ue.typcollation
          ELSE u.typcollation
      END
LEFT JOIN pg_catalog.pg_namespace cn ON cn.oid = co.collnamespace
WHERE pg_catalog.pg_table_is_visible(cl.oid)
  AND cl.relkind IN ('r', 'p')
  AND (
      u.typcategory = 'A'
      OR u.typtype IN ('c', 'r', 'm', 'e')
      OR co.oid IS NOT NULL
      OR (u.base_oid = 'pg_catalog.bpchar'::pg_catalog.regtype AND a.atttypmod = -1 AND u.base_mod = -1)
      OR u.base_oid = 'pg_catalog.name'::pg_catalog.regtype
      OR (
          u.base_oid IN (
              'pg_catalog.time'::pg_catalog.regtype,
              'pg_catalog.timetz'::pg_catalog.regtype,
              'pg_catalog.timestamp'::pg_catalog.regtype,
              'pg_catalog.timestamptz'::pg_catalog.regtype,
              'pg_catalog.interval'::pg_catalog.regtype
          )
          AND (a.atttypmod <> -1 OR u.base_mod <> -1)
      )
  )
  AND a.attnum > 0
  AND NOT a.attisdropped
  AND cl.relname NOT LIKE '__matview_%'
  AND cl.relname NOT LIKE '__mv_%'
"""


def _pg_introspect_nondeterministic_collations(
    conn_or_bind: Any,
) -> Tuple[FrozenSet[str], FrozenSet[Tuple[str, str]], FrozenSet[str]]:
    """Return ``(nondet_collation_names, nondet_table_columns, nondet_type_names)``
    on PostgreSQL 12+.

    ``nondet_collation_names`` contains exact-case ``schema.name`` (plus
    unqualified ``name`` only when visible on ``search_path``) of every
    collation with ``NOT pg_collation.collisdeterministic``.
    ``nondet_table_columns`` contains ``(table_lower, col_lower)`` for every
    column of a visible regular or partitioned table whose effective collation
    or any nested domain/array/range/multirange/composite field uses a
    nondeterministic collation (with outer attribute/domain ``COLLATE`` taking
    precedence over inner domain collations).
    ``nondet_type_names`` contains exact-case ``schema.name`` (plus unqualified
    ``name`` when visible on ``search_path``) of every named domain, composite,
    range, or multirange type whose own or nested collation is nondeterministic.

    Uses a SAVEPOINT when called inside an active transaction so an error on an
    older PostgreSQL release (< 12) or restricted catalog never aborts the
    caller's transaction.
    """
    coll_sql = (
        "SELECT cn.nspname, co.collname, pg_catalog.pg_collation_is_visible(co.oid) "
        "FROM pg_catalog.pg_collation co "
        "JOIN pg_catalog.pg_namespace cn ON cn.oid = co.collnamespace "
        "WHERE NOT co.collisdeterministic"
    )
    def _nondet_cols_sql(mr_arm: str) -> str:
        return (
            "WITH RECURSIVE col_types(relname, attname, type_oid, coll_oid, visited) AS ("
            "  SELECT cl.relname::pg_catalog.text, a.attname::pg_catalog.text, a.atttypid, a.attcollation, ARRAY[a.atttypid]"
            "  FROM pg_catalog.pg_attribute a"
            "  JOIN pg_catalog.pg_class cl ON cl.oid = a.attrelid"
            "  WHERE pg_catalog.pg_table_is_visible(cl.oid)"
            "    AND cl.relkind IN ('r', 'p')"
            "    AND a.attnum > 0 AND NOT a.attisdropped"
            "    AND pg_catalog.left(cl.relname, 10) <> '__matview_' AND pg_catalog.left(cl.relname, 5) <> '__mv_'"
            "  UNION ALL"
            "  SELECT ct.relname, ct.attname, nxt.type_oid, nxt.coll_oid, ct.visited || nxt.type_oid"
            "  FROM col_types ct JOIN pg_catalog.pg_type t ON t.oid = ct.type_oid"
            "  CROSS JOIN LATERAL ("
            "    SELECT t.typbasetype AS type_oid, CASE WHEN ct.coll_oid <> 0 THEN ct.coll_oid ELSE t.typcollation END AS coll_oid WHERE t.typtype = 'd'"
            "    UNION ALL SELECT t.typelem, CASE WHEN ct.coll_oid <> 0 THEN ct.coll_oid ELSE t.typcollation END WHERE t.typcategory = 'A' AND t.typelem <> 0"
            "    UNION ALL SELECT rg.rngsubtype, rg.rngcollation FROM pg_catalog.pg_range rg WHERE t.typtype = 'r' AND rg.rngtypid = t.oid"
            + mr_arm +
            "    UNION ALL SELECT fa.atttypid, fa.attcollation FROM pg_catalog.pg_attribute fa WHERE t.typtype = 'c' AND t.typrelid <> 0 AND fa.attrelid = t.typrelid AND fa.attnum > 0 AND NOT fa.attisdropped"
            "  ) AS nxt WHERE NOT (nxt.type_oid = ANY(ct.visited))"
            ") "
            "SELECT DISTINCT ct.relname, ct.attname "
            "FROM col_types ct JOIN pg_catalog.pg_collation c ON c.oid = ct.coll_oid "
            "WHERE NOT c.collisdeterministic"
        )
    cols_sql_14 = _nondet_cols_sql("    UNION ALL SELECT rg.rngtypid, 0::pg_catalog.oid FROM pg_catalog.pg_range rg WHERE t.typtype = 'm' AND rg.rngmultitypid = t.oid")
    cols_sql_12 = _nondet_cols_sql("")
    def _nondet_types_sql(mr_arm: str) -> str:
        return (
            "WITH RECURSIVE nt(root_oid, type_oid, coll_oid, visited) AS ("
            "  SELECT t0.oid, t0.oid, t0.typcollation, ARRAY[t0.oid]"
            "  FROM pg_catalog.pg_type t0"
            "  JOIN pg_catalog.pg_namespace tn0 ON tn0.oid = t0.typnamespace"
            "  WHERE t0.typtype IN ('d', 'c', 'r', 'm')"
            "    AND tn0.nspname NOT IN ('pg_catalog', 'information_schema')"
            "    AND tn0.nspname NOT LIKE 'pg_toast%'"
            "    AND (t0.typtype <> 'c' OR EXISTS ("
            "      SELECT 1 FROM pg_catalog.pg_class cl WHERE cl.oid = t0.typrelid AND cl.relkind = 'c'"
            "    ))"
            "  UNION ALL"
            "  SELECT nt.root_oid, nxt.type_oid, nxt.coll_oid, nt.visited || nxt.type_oid"
            "  FROM nt JOIN pg_catalog.pg_type t ON t.oid = nt.type_oid"
            "  CROSS JOIN LATERAL ("
            "    SELECT t.typbasetype AS type_oid, CASE WHEN nt.coll_oid <> 0 THEN nt.coll_oid ELSE t.typcollation END AS coll_oid WHERE t.typtype = 'd'"
            "    UNION ALL SELECT t.typelem, CASE WHEN nt.coll_oid <> 0 THEN nt.coll_oid ELSE t.typcollation END WHERE t.typcategory = 'A' AND t.typelem <> 0"
            "    UNION ALL SELECT rg.rngsubtype, rg.rngcollation FROM pg_catalog.pg_range rg WHERE t.typtype = 'r' AND rg.rngtypid = t.oid"
            + mr_arm +
            "    UNION ALL SELECT fa.atttypid, fa.attcollation FROM pg_catalog.pg_attribute fa WHERE t.typtype = 'c' AND t.typrelid <> 0 AND fa.attrelid = t.typrelid AND fa.attnum > 0 AND NOT fa.attisdropped"
            "  ) AS nxt WHERE NOT (nxt.type_oid = ANY(nt.visited))"
            ") "
            "SELECT DISTINCT tn.nspname, rt.typname, pg_catalog.pg_type_is_visible(rt.oid) "
            "FROM nt "
            "JOIN pg_catalog.pg_collation c ON c.oid = nt.coll_oid "
            "JOIN pg_catalog.pg_type rt ON rt.oid = nt.root_oid "
            "JOIN pg_catalog.pg_namespace tn ON tn.oid = rt.typnamespace "
            "WHERE NOT c.collisdeterministic"
        )
    types_sql_14 = _nondet_types_sql("    UNION ALL SELECT rg.rngtypid, 0::pg_catalog.oid FROM pg_catalog.pg_range rg WHERE t.typtype = 'm' AND rg.rngmultitypid = t.oid")
    types_sql_12 = _nondet_types_sql("")

    def _run_sa(sa_conn: Any) -> Tuple[List[Any], List[Any], List[Any]]:
        v_row = sa_conn.exec_driver_sql("SELECT pg_catalog.current_setting('server_version_num')::pg_catalog.int4").fetchone()
        v_num = int(v_row[0]) if v_row and v_row[0] is not None else 0
        if v_num < 120000:
            return [], [], []
        c_rows = list(sa_conn.exec_driver_sql(coll_sql).fetchall() or ())
        if not c_rows:
            return [], [], []
        tc_rows = list(sa_conn.exec_driver_sql(cols_sql_14 if v_num >= 140000 else cols_sql_12).fetchall() or ())
        tp_rows = list(sa_conn.exec_driver_sql(types_sql_14 if v_num >= 140000 else types_sql_12).fetchall() or ())
        return c_rows, tc_rows, tp_rows

    coll_rows: List[Any] = []
    col_rows: List[Any] = []
    type_rows: List[Any] = []
    try:
        if isinstance(conn_or_bind, _SAEngine):
            with conn_or_bind.connect() as sa_conn:
                coll_rows, col_rows, type_rows = _run_sa(sa_conn)
        elif isinstance(conn_or_bind, _SAConnection):
            if conn_or_bind.in_transaction():
                with conn_or_bind.begin_nested():
                    coll_rows, col_rows, type_rows = _run_sa(conn_or_bind)
            else:
                coll_rows, col_rows, type_rows = _run_sa(conn_or_bind)
        elif hasattr(conn_or_bind, "cursor"):
            cur = conn_or_bind.cursor()
            used_sp = False
            try:
                if dbapi_transaction_state(conn_or_bind) is True:
                    cur.execute("SAVEPOINT __mv_pg_nondet_coll")
                    used_sp = True
                cur.execute("SELECT pg_catalog.current_setting('server_version_num')::pg_catalog.int4")
                v_row = cur.fetchone()
                v_num = int(v_row[0]) if v_row and v_row[0] is not None else 0
                if v_num >= 120000:
                    cur.execute(coll_sql)
                    coll_rows = list(cur.fetchall() or ())
                    if coll_rows:
                        cur.execute(cols_sql_14 if v_num >= 140000 else cols_sql_12)
                        col_rows = list(cur.fetchall() or ())
                        cur.execute(types_sql_14 if v_num >= 140000 else types_sql_12)
                        type_rows = list(cur.fetchall() or ())
                if used_sp:
                    cur.execute("RELEASE SAVEPOINT __mv_pg_nondet_coll")
            except Exception:
                if used_sp:
                    try:
                        cur.execute("ROLLBACK TO SAVEPOINT __mv_pg_nondet_coll")
                        cur.execute("RELEASE SAVEPOINT __mv_pg_nondet_coll")
                    except Exception:
                        pass
                return frozenset(), frozenset(), frozenset()
            finally:
                close_fn = getattr(cur, "close", None)
                if callable(close_fn):
                    close_fn()
    except Exception:
        return frozenset(), frozenset(), frozenset()

    coll_names: Set[str] = set()
    for r in coll_rows:
        if len(r) >= 2 and r[0] and r[1]:
            ns, nm = str(r[0]), str(r[1])
            is_vis = bool(r[2]) if len(r) >= 3 else True
            coll_names.add(f"{ns}.{nm}")
            if is_vis:
                coll_names.add(nm)
    tbl_cols: Set[Tuple[str, str]] = set()
    for r in col_rows:
        if len(r) >= 2 and r[0] and r[1]:
            tbl_cols.add((str(r[0]), str(r[1])))
    type_names: Set[str] = set()
    for r in type_rows:
        if len(r) >= 2 and r[0] and r[1]:
            ns, nm = str(r[0]), str(r[1])
            is_vis = bool(r[2]) if len(r) >= 3 else True
            type_names.add(f"{ns}.{nm}")
            if is_vis:
                type_names.add(nm)
    return frozenset(coll_names), frozenset(tbl_cols), frozenset(type_names)


def with_probed_pg_nondet_collations(conn_or_bind: Any, version: EngineVersion) -> EngineVersion:
    """Return ``version`` with live PostgreSQL nondeterministic collation and type names populated."""
    if version.dialect != Dialect.POSTGRES:
        return version
    coll_names, _, type_names = _pg_introspect_nondeterministic_collations(conn_or_bind)
    if (
        coll_names == version.pg_nondeterministic_collations
        and type_names == version.pg_nondeterministic_types
    ):
        return version
    return dataclasses.replace(
        version,
        pg_nondeterministic_collations=coll_names,
        pg_nondeterministic_types=type_names,
    )


def _pg_introspect_native_array_types(conn_or_bind: Any) -> Dict[Tuple[str, str], str]:
    """Return ``(table_lower, col_lower) -> native PostgreSQL DDL type`` for
    array, composite, range, and multirange columns (including domains over
    them and arrays of domains) of visible regular and partitioned tables via
    ``pg_catalog.format_type``.

    Uses a SAVEPOINT when called inside an active transaction so an unexpected
    catalog/permission error never aborts the caller's PostgreSQL transaction.
    """
    rows: List[Any] = []
    try:
        if isinstance(conn_or_bind, _SAEngine):
            with conn_or_bind.connect() as sa_conn:
                rows = list(sa_conn.exec_driver_sql(_PG_NATIVE_ARRAY_TYPES_SQL).fetchall() or ())
        elif isinstance(conn_or_bind, _SAConnection):
            if conn_or_bind.in_transaction():
                with conn_or_bind.begin_nested():
                    rows = list(conn_or_bind.exec_driver_sql(_PG_NATIVE_ARRAY_TYPES_SQL).fetchall() or ())
            else:
                rows = list(conn_or_bind.exec_driver_sql(_PG_NATIVE_ARRAY_TYPES_SQL).fetchall() or ())
        elif hasattr(conn_or_bind, "cursor"):
            cur = conn_or_bind.cursor()
            used_sp = False
            try:
                if dbapi_transaction_state(conn_or_bind) is True:
                    cur.execute("SAVEPOINT __mv_pg_arr_introspect")
                    used_sp = True
                cur.execute(_PG_NATIVE_ARRAY_TYPES_SQL)
                rows = list(cur.fetchall() or ())
                if used_sp:
                    cur.execute("RELEASE SAVEPOINT __mv_pg_arr_introspect")
            except Exception:
                if used_sp:
                    try:
                        cur.execute("ROLLBACK TO SAVEPOINT __mv_pg_arr_introspect")
                        cur.execute("RELEASE SAVEPOINT __mv_pg_arr_introspect")
                    except Exception:
                        pass
                return {}
            finally:
                close_fn = getattr(cur, "close", None)
                if callable(close_fn):
                    close_fn()
    except Exception:
        return {}
    out: Dict[Tuple[str, str], str] = {}
    for r in rows:
        if len(r) >= 3 and r[0] and r[1] and r[2]:
            out[(str(r[0]).lower(), str(r[1]).lower())] = str(r[2])
    return out


_PG_GENERATED_COLUMNS_SQL = """
WITH RECURSIVE unwrapped AS (
    SELECT oid, oid AS base_oid, typtypmod AS base_mod, typtype, typbasetype, typcategory, typelem, typcollation
    FROM pg_catalog.pg_type
    UNION ALL
    SELECT u.oid, p.oid,
           CASE WHEN u.base_mod <> -1 THEN u.base_mod ELSE p.typtypmod END,
           p.typtype, p.typbasetype, p.typcategory, p.typelem, p.typcollation
    FROM unwrapped u
    JOIN pg_catalog.pg_type p ON p.oid = u.typbasetype
    WHERE u.typtype = 'd'
)
SELECT cl.relname,
       a.attname,
       a.attgenerated,
       pg_catalog.pg_get_expr(ad.adbin, ad.adrelid),
       CASE
           WHEN u.typcategory = 'A' AND et.typtype = 'd'
               THEN pg_catalog.format_type(
                   ue.base_oid,
                   CASE WHEN a.atttypmod <> -1 THEN a.atttypmod ELSE ue.base_mod END
               ) || '[]'
           WHEN t.typtype = 'd'
               THEN pg_catalog.format_type(
                   u.base_oid,
                   CASE WHEN a.atttypmod <> -1 THEN a.atttypmod ELSE u.base_mod END
               )
           ELSE pg_catalog.format_type(a.atttypid, a.atttypmod)
       END || CASE
           WHEN a.attcollation <> 0
            AND a.attcollation <> CASE
                WHEN u.typcategory = 'A' AND et.typtype = 'd' THEN ue.typcollation
                ELSE u.typcollation
            END
               THEN ' COLLATE ' || pg_catalog.quote_ident(cn.nspname) || '.' || pg_catalog.quote_ident(co.collname)
           ELSE ''
       END AS resolved_type
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class cl ON cl.oid = a.attrelid
JOIN pg_catalog.pg_type t ON t.oid = a.atttypid
JOIN unwrapped u ON u.oid = t.oid AND u.typtype <> 'd'
LEFT JOIN pg_catalog.pg_type et ON et.oid = u.typelem AND u.typcategory = 'A'
LEFT JOIN unwrapped ue ON ue.oid = et.oid AND ue.typtype <> 'd'
LEFT JOIN pg_catalog.pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum
LEFT JOIN pg_catalog.pg_collation co ON co.oid = a.attcollation
LEFT JOIN pg_catalog.pg_namespace cn ON cn.oid = co.collnamespace
WHERE pg_catalog.pg_table_is_visible(cl.oid)
  AND cl.relkind IN ('r', 'p')
  AND a.attgenerated IN ('v', 's')
  AND a.attnum > 0
  AND NOT a.attisdropped
  AND cl.relname NOT LIKE '__matview_%'
  AND cl.relname NOT LIKE '__mv_%'
"""


def _pg_catalog_rows(conn_or_bind: Any, sql: str, savepoint: str) -> Optional[List[Any]]:
    """Run a read-only PostgreSQL catalog query on a SQLAlchemy engine/connection
    or a DB-API connection (inside a savepoint when a transaction is open).
    Returns ``None`` when the query fails."""
    rows: List[Any] = []
    try:
        if isinstance(conn_or_bind, _SAEngine):
            with conn_or_bind.connect() as sa_conn:
                rows = list(sa_conn.exec_driver_sql(sql).fetchall() or ())
        elif isinstance(conn_or_bind, _SAConnection):
            if conn_or_bind.in_transaction():
                with conn_or_bind.begin_nested():
                    rows = list(conn_or_bind.exec_driver_sql(sql).fetchall() or ())
            else:
                rows = list(conn_or_bind.exec_driver_sql(sql).fetchall() or ())
        elif hasattr(conn_or_bind, "cursor"):
            cur = conn_or_bind.cursor()
            used_sp = False
            tx_state = dbapi_transaction_state(conn_or_bind)
            try:
                if tx_state is True:
                    cur.execute(f"SAVEPOINT {savepoint}")
                    used_sp = True
                cur.execute(sql)
                rows = list(cur.fetchall() or ())
                if used_sp:
                    cur.execute(f"RELEASE SAVEPOINT {savepoint}")
            except Exception:
                try:
                    if used_sp:
                        cur.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                        cur.execute(f"RELEASE SAVEPOINT {savepoint}")
                    elif tx_state is False:
                        # No caller transaction was open: the failed query
                        # started (and aborted) this one, so ending it loses
                        # nothing and keeps the connection usable.
                        conn_or_bind.rollback()
                except Exception:
                    pass
                return None
            finally:
                close_fn = getattr(cur, "close", None)
                if callable(close_fn):
                    close_fn()
    except Exception:
        return None
    return rows


_PG_UNVALIDATED_NOT_NULL_SQL = """
SELECT cl.relname, a.attname
FROM pg_catalog.pg_constraint con
JOIN pg_catalog.pg_class cl ON cl.oid = con.conrelid
JOIN pg_catalog.pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = ANY (con.conkey)
WHERE con.contype = 'n'
  AND NOT con.convalidated
  AND cl.relnamespace = pg_catalog.to_regnamespace(pg_catalog.current_schema())::oid
  AND cl.relkind IN ('r', 'p')
"""


def _pg_introspect_unvalidated_not_null(conn_or_bind: Any) -> Optional[Set[Tuple[str, str]]]:
    """Return ``(table_lower, col_lower)`` of columns whose NOT NULL constraint is
    ``NOT VALID`` (PostgreSQL 18+).

    PostgreSQL 18 sets ``pg_attribute.attnotnull`` (and so
    ``information_schema.columns.is_nullable = 'NO'`` and SQLAlchemy's
    ``nullable=False``) for a NOT NULL constraint added ``NOT VALID``, although
    rows that existed when it was added may still hold NULL. Such a column is
    nullable for every proof matview makes. Before PostgreSQL 18 NOT NULL is not
    a ``pg_constraint`` row, so the query returns nothing. ``None`` means the
    catalog could not be read: callers must then treat every non-key column as
    nullable.
    """
    rows = _pg_catalog_rows(conn_or_bind, _PG_UNVALIDATED_NOT_NULL_SQL, "__mv_pg_nn_introspect")
    if rows is None:
        return None
    return {(str(r[0]).lower(), str(r[1]).lower()) for r in rows if r[0] and r[1]}


def _pg_introspect_generated_columns(
    conn_or_bind: Any,
) -> Dict[Tuple[str, str], Tuple[str, Optional[str], Optional[str]]]:
    """Return ``(table_lower, col_lower) -> (attgenerated, generation_expr, resolved_type)``
    for PostgreSQL generated columns (``'v'`` virtual on PG 18+, ``'s'`` stored
    on PG 12+) of visible regular and partitioned tables.

    ``resolved_type`` uses ``pg_catalog.format_type`` (unwrapping domains and
    preserving exact-case explicit collations) so virtual column casts and
    backing DDL never receive ``USER-DEFINED`` or uppercased collation names.
    """
    rows = _pg_catalog_rows(conn_or_bind, _PG_GENERATED_COLUMNS_SQL, "__mv_pg_gen_introspect")
    if rows is None:
        return {}
    out: Dict[Tuple[str, str], Tuple[str, Optional[str], Optional[str]]] = {}
    for r in rows:
        if len(r) >= 4 and r[0] and r[1] and r[2]:
            kind = str(r[2]).strip().lower()
            expr = str(r[3]) if r[3] is not None else None
            resolved_dt = str(r[4]) if len(r) >= 5 and r[4] else None
            out[(str(r[0]).lower(), str(r[1]).lower())] = (kind, expr, resolved_dt)
    return out


def introspect_schemas_with_sqlalchemy(
    bind_or_conn: Any,
    dialect: Optional[Dialect | str | EngineVersion] = None,
    object_prefix: str = DEFAULT_OBJECT_PREFIX,
) -> Dict[str, TableSchema]:
    """
    Introspect base table schemas via `sqlalchemy.inspect(...)` across SQLite,
    PostgreSQL, and MySQL/MariaDB, enriching FK cascade metadata where needed.
    """
    eff_dialect: Optional[Dialect] = None
    if isinstance(dialect, Dialect):
        eff_dialect = dialect
    elif isinstance(dialect, EngineVersion):
        eff_dialect = dialect.dialect
    elif isinstance(dialect, str):
        eff_dialect = parse_engine_version(dialect).dialect
    else:
        eff_dialect = _detect_engine_version(bind_or_conn).dialect

    catalog_table = f"{object_prefix}catalog" if object_prefix else "matview_catalog"
    owned_engine: Optional[_SAEngine] = None
    raw_conn, _, _, _ = unwrap_dbapi_connection(bind_or_conn)

    if isinstance(bind_or_conn, (_SAEngine, _SAConnection)):
        insp_target = bind_or_conn
    else:
        url_str = {
            Dialect.POSTGRES: "postgresql+psycopg2://",
            Dialect.MYSQL: "mysql+pymysql://",
        }.get(eff_dialect, "sqlite://")
        owned_engine = _sa_create_engine(
            url_str,
            creator=lambda: _NonClosingConnectionProxy(raw_conn),
            poolclass=_SANullPool,
            pool_reset_on_return=None,
        )
        # Skip `create_engine`'s `on_connect` listener (e.g. `psycopg2.extras.register_uuid`)
        # which type-checks the raw C connection and rejects `_NonClosingConnectionProxy`.
        for _conn_fn in list(owned_engine.pool.dispatch.connect):
            if getattr(_conn_fn, "__name__", "") == "on_connect":
                _sa_event.remove(owned_engine.pool, "connect", _conn_fn)
        insp_target = owned_engine

    try:
        insp = _sa_inspect(insp_target)
        sqlite_ddl_schemas: Dict[str, TableSchema] = {}
        if eff_dialect == Dialect.SQLITE and callable(getattr(raw_conn, "cursor", None)):
            sqlite_ddl_schemas = introspect_sqlite_schemas(raw_conn, object_prefix=object_prefix)
        sqlite_low = {k.lower(): v for k, v in sqlite_ddl_schemas.items()}
        pg_array_types: Dict[Tuple[str, str], str] = (
            _pg_introspect_native_array_types(bind_or_conn if isinstance(bind_or_conn, (_SAEngine, _SAConnection)) else raw_conn)
            if eff_dialect == Dialect.POSTGRES
            else {}
        )
        pg_gen_cols: Dict[Tuple[str, str], Tuple[str, Optional[str], Optional[str]]] = (
            _pg_introspect_generated_columns(bind_or_conn if isinstance(bind_or_conn, (_SAEngine, _SAConnection)) else raw_conn)
            if eff_dialect == Dialect.POSTGRES
            else {}
        )
        # PostgreSQL 18: a NOT VALID NOT NULL constraint reports nullable=False
        # although pre-existing rows may still be NULL (None: catalog unreadable,
        # so trust no non-key NOT NULL).
        pg_unvalidated_nn: Optional[Set[Tuple[str, str]]] = (
            _pg_introspect_unvalidated_not_null(bind_or_conn if isinstance(bind_or_conn, (_SAEngine, _SAConnection)) else raw_conn)
            if eff_dialect == Dialect.POSTGRES
            else set()
        )
        pg_nondet_cols: FrozenSet[Tuple[str, str]] = (
            _pg_introspect_nondeterministic_collations(bind_or_conn if isinstance(bind_or_conn, (_SAEngine, _SAConnection)) else raw_conn)[1]
            if eff_dialect == Dialect.POSTGRES
            else frozenset()
        )

        schemas: Dict[str, TableSchema] = {}
        fk_tables_sa: Set[str] = set()
        partitioned_tables_sa: Set[str] = set()
        default_schema_low = str(getattr(insp, "default_schema_name", "") or "").strip().lower()
        if eff_dialect == Dialect.MYSQL:
            from sqlalchemy import text as _sa_text
            _my_part_sql = _sa_text(
                "SELECT DISTINCT table_name FROM information_schema.partitions "
                "WHERE table_schema = DATABASE() AND partition_name IS NOT NULL"
            )
            _my_inc_fk_sql = _sa_text(
                "SELECT DISTINCT referenced_table_name FROM information_schema.referential_constraints "
                "WHERE unique_constraint_schema = DATABASE() AND referenced_table_name IS NOT NULL"
            )
            try:
                if isinstance(insp_target, _SAConnection):
                    for r in insp_target.execute(_my_part_sql).fetchall():
                        if r and r[0]:
                            partitioned_tables_sa.add(str(r[0]).lower())
                    for r in insp_target.execute(_my_inc_fk_sql).fetchall():
                        if r and r[0]:
                            fk_tables_sa.add(str(r[0]).lower())
                else:
                    with insp_target.connect() as _tmp_c:
                        for r in _tmp_c.execute(_my_part_sql).fetchall():
                            if r and r[0]:
                                partitioned_tables_sa.add(str(r[0]).lower())
                        for r in _tmp_c.execute(_my_inc_fk_sql).fetchall():
                            if r and r[0]:
                                fk_tables_sa.add(str(r[0]).lower())
            except Exception:
                pass
        # MySQL/MariaDB: reflection does not say which columns are INVISIBLE, and cannot reflect a table
        # with a type it does not know (a VECTOR(n) column raises TypeError for every table-level call):
        # those come from information_schema, whose failure is not swallowed.
        my_catalog_cols: Dict[str, Dict[str, ColumnDef]] = {}
        my_catalog_tables: Optional[Dict[str, TableSchema]] = None
        if eff_dialect == Dialect.MYSQL:
            from sqlalchemy import text as _sa_text

            if isinstance(insp_target, _SAConnection):
                my_col_rows = insp_target.execute(_sa_text(_MYSQL_COLUMNS_SQL)).fetchall()
            else:
                with insp_target.connect() as _tmp_c:
                    my_col_rows = _tmp_c.execute(_sa_text(_MYSQL_COLUMNS_SQL)).fetchall()
            my_catalog_cols = _mysql_column_defs(my_col_rows, catalog_table, object_prefix)
        for t_name in insp.get_table_names():
            if t_name.startswith(("__matview_", "__mv_")) or (
                object_prefix and t_name.startswith(object_prefix)
            ) or t_name == catalog_table:
                continue

            if eff_dialect == Dialect.MYSQL:
                try:
                    insp.get_columns(t_name)
                except TypeError:
                    if my_catalog_tables is None:
                        catalog_cur = raw_conn.cursor()
                        try:
                            my_catalog_tables = _mysql_catalog_schemas(catalog_cur, catalog_table, object_prefix)
                        finally:
                            catalog_cur.close()
                    if t_name not in my_catalog_tables:
                        raise
                    schemas[t_name] = my_catalog_tables[t_name]
                    continue

            if eff_dialect == Dialect.SQLITE:
                sq_existing = sqlite_low.get(t_name.lower())
                if sq_existing and sq_existing.columns:
                    schemas[sq_existing.name] = sq_existing
                    continue

            pk_info = insp.get_pk_constraint(t_name) or {}
            pk_cols_seq = tuple(str(c) for c in (pk_info.get("constrained_columns") or ()))
            pk_cols_low = {c.lower() for c in pk_cols_seq}
            cols_info = insp.get_columns(t_name) or []
            col_defs: Dict[str, ColumnDef] = {}
            for col in cols_info:
                c_name = str(col["name"])
                native_arr = pg_array_types.get((t_name.lower(), c_name.lower()))
                c_type = (
                    native_arr
                    if native_arr is not None
                    else _format_sa_column_type(col.get("type", "TEXT"), eff_dialect)
                )
                is_pk = c_name.lower() in pk_cols_low
                declared_notnull = not bool(col.get("nullable", True))
                if declared_notnull and (
                    pg_unvalidated_nn is None or (t_name.lower(), c_name.lower()) in pg_unvalidated_nn
                ):
                    declared_notnull = False
                is_notnull = declared_notnull or is_pk
                gen_info = pg_gen_cols.get((t_name.lower(), c_name.lower()))
                if gen_info is not None and gen_info[2]:
                    c_type = gen_info[2]
                sa_computed = col.get("computed") if isinstance(col, dict) else None
                is_generated = gen_info is not None or bool(sa_computed)
                is_gen_virtual = (
                    (gen_info is not None and gen_info[0] == "v")
                    if gen_info is not None
                    else (bool(sa_computed) and not bool(sa_computed.get("persisted", False)) if isinstance(sa_computed, dict) else False)
                )
                gen_expr_val = (
                    gen_info[1]
                    if gen_info is not None
                    else (str(sa_computed.get("sqltext")) if isinstance(sa_computed, dict) and sa_computed.get("sqltext") else None)
                )
                col_defs[c_name] = ColumnDef(
                    name=c_name,
                    data_type=c_type,
                    not_null=is_notnull,
                    primary_key=is_pk,
                    generated=is_generated,
                    generated_virtual=is_gen_virtual,
                    generation_expr=gen_expr_val,
                    nondeterministic_collation=(t_name, c_name) in pg_nondet_cols,
                    invisible=my_catalog_cols.get(t_name, {}).get(c_name, ColumnDef(c_name, "")).invisible,
                )

            fk_actions: List[str] = []
            fk_edges_map: Dict[str, Set[str]] = {}
            sa_fks = insp.get_foreign_keys(t_name) or []
            if sa_fks:
                fk_tables_sa.add(t_name.lower())
            for fk in sa_fks:
                ref_tbl = str(fk.get("referred_table") or "").lower()
                ref_schema = str(fk.get("referred_schema") or "").strip().lower()
                same_schema_ref = bool(
                    ref_tbl and (not ref_schema or not default_schema_low or ref_schema == default_schema_low)
                )
                if same_schema_ref:
                    fk_tables_sa.add(ref_tbl)
                opts = fk.get("options") or {}
                for opt_key, sql_kw in (("ondelete", "ON DELETE"), ("onupdate", "ON UPDATE")):
                    act_val = str(opts.get(opt_key) or "").strip().upper()
                    if act_val == "CASCADE":
                        norm_act = "CASCADE"
                    elif act_val == "SET NULL" or act_val.startswith(("SET NULL (", "SET NULL(")):
                        norm_act = "SET NULL"
                    elif act_val == "SET DEFAULT" or act_val.startswith(("SET DEFAULT (", "SET DEFAULT(")):
                        norm_act = "SET DEFAULT"
                    else:
                        norm_act = ""
                    if norm_act:
                        act_str = f"{sql_kw} {norm_act}"
                        if act_str not in fk_actions:
                            fk_actions.append(act_str)
                        if same_schema_ref:
                            fk_edges_map.setdefault(ref_tbl, set()).add(act_str)
            fk_edges = tuple(sorted((t, tuple(sorted(acts))) for t, acts in fk_edges_map.items()))

            idx_defs: List[TableIndexDef] = []
            seen_idx_names = set()
            try:
                for raw_ix in (insp.get_indexes(t_name) or []):
                    ix_cols = tuple(str(c) for c in (raw_ix.get("column_names") or ()) if c)
                    ix_name = str(raw_ix.get("name") or f"idx_{t_name}_{'_'.join(ix_cols)}")
                    if not ix_cols or ix_name.lower() in seen_idx_names:
                        continue
                    seen_idx_names.add(ix_name.lower())
                    d_opts = raw_ix.get("dialect_options") or {}
                    where_c = (
                        d_opts.get("postgresql_where")
                        or d_opts.get("sqlite_where")
                        or None
                    )
                    idx_defs.append(
                        TableIndexDef(
                            name=ix_name,
                            table_name=t_name,
                            columns=ix_cols,
                            unique=bool(raw_ix.get("unique")),
                            where_clause=str(where_c) if where_c else None,
                        )
                    )
            except Exception:
                pass
            try:
                for raw_uq in (insp.get_unique_constraints(t_name) or []):
                    uq_cols = tuple(str(c) for c in (raw_uq.get("column_names") or ()) if c)
                    uq_name = str(raw_uq.get("name") or f"uq_{t_name}_{'_'.join(uq_cols)}")
                    if not uq_cols or uq_name.lower() in seen_idx_names:
                        continue
                    seen_idx_names.add(uq_name.lower())
                    idx_defs.append(
                        TableIndexDef(
                            name=uq_name,
                            table_name=t_name,
                            columns=uq_cols,
                            unique=True,
                        )
                    )
            except Exception:
                pass

            schemas[t_name] = TableSchema(
                name=t_name,
                columns=col_defs,
                fk_cascade_actions=tuple(sorted(fk_actions)),
                fk_cascade_edges=fk_edges,
                has_foreign_keys=(t_name.lower() in fk_tables_sa),
                is_partitioned=(t_name.lower() in partitioned_tables_sa),
                indexes=tuple(idx_defs),
                pk_columns=pk_cols_seq,
            )
        if fk_tables_sa:
            for t_key, existing_ts in list(schemas.items()):
                if t_key.lower() in fk_tables_sa and not existing_ts.has_foreign_keys:
                    schemas[t_key] = TableSchema(
                        name=existing_ts.name,
                        columns=existing_ts.columns,
                        fk_cascade_actions=existing_ts.fk_cascade_actions,
                        fk_cascade_edges=existing_ts.fk_cascade_edges,
                        has_foreign_keys=True,
                        is_partitioned=existing_ts.is_partitioned,
                        has_on_conflict_replace=existing_ts.has_on_conflict_replace,
                        indexes=existing_ts.indexes,
                        pk_columns=existing_ts.pk_columns,
                        without_rowid=existing_ts.without_rowid,
                        strict=existing_ts.strict,
                    )
        return schemas
    finally:
        if owned_engine is not None:
            owned_engine.dispose()


def _sqlite_table_list_strict_flags(cur: Any) -> Dict[str, bool]:
    """`{lower(table): STRICT?}` from `PRAGMA table_list`, or `{}` when the library lacks it (< 3.37)."""
    try:
        cur.execute("PRAGMA table_list")
        rows = cur.fetchall() or []
    except Exception:
        return {}
    out: Dict[str, bool] = {}
    for r in rows:
        # (schema, name, type, ncol, wr, strict)
        if len(r) >= 6 and str(r[0]).lower() == "main" and str(r[2]).lower() == "table":
            out[str(r[1]).lower()] = bool(r[5])
    return out


def introspect_sqlite_schemas(
    conn: Any,
    object_prefix: str = DEFAULT_OBJECT_PREFIX,
) -> Dict[str, TableSchema]:
    """Introspects all non-internal base tables from a live SQLite connection."""
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT type, name, sql, tbl_name FROM sqlite_master WHERE type IN ('table', 'index') AND name NOT LIKE 'sqlite_%'"
        )
        rows = cur.fetchall() or []
        ddl_parts: List[str] = []
        table_names: List[str] = []
        table_sqls: Dict[str, str] = {}
        for obj_type, name, sql, tbl_name in rows:
            if not name:
                continue
            owner_name = str(tbl_name or name)
            t_str = str(name)
            if (
                owner_name.startswith(("__matview_", "__mv_"))
                or t_str.startswith(("__matview_", "__mv_"))
                or (object_prefix and (owner_name.startswith(object_prefix) or t_str.startswith(object_prefix)))
            ):
                continue
            if str(obj_type).lower() == "table":
                table_names.append(t_str)
                if sql:
                    table_sqls[t_str.lower()] = str(sql)
            if sql:
                ddl_parts.append(str(sql).rstrip(";") + ";")
        schemas = (
            parse_table_schema("\n".join(ddl_parts), dialect=Dialect.SQLITE)
            if ddl_parts
            else {}
        )
        low_known = {k.lower(): k for k in schemas}

        # STRICT-ness: `PRAGMA table_list` (SQLite 3.37+) is authoritative; the CREATE TABLE text
        # parsed above is the fallback (older libraries have no STRICT tables and no such pragma).
        strict_flags = _sqlite_table_list_strict_flags(cur)
        for known_key, is_strict in strict_flags.items():
            parsed_key = low_known.get(known_key)
            parsed_ts = schemas.get(parsed_key) if parsed_key else None
            if parsed_key is not None and parsed_ts is not None and parsed_ts.strict != is_strict:
                schemas[parsed_key] = dataclasses.replace(parsed_ts, strict=is_strict)

        # Enrich parsed tables with authoritative live FK actions from PRAGMA foreign_key_list
        # (fail-closed: never swallow FK metadata query errors), and fall back to PRAGMA
        # table_info / index_list / foreign_key_list for tables without standard DDL.
        def _read_sqlite_fk_actions(
            table_name: str,
        ) -> Tuple[List[str], Tuple[Tuple[str, Tuple[str, ...]], ...], bool]:
            t_q = table_name.replace('"', '""')
            fk_list: List[str] = []
            fk_edges_map: Dict[str, Set[str]] = {}
            cur.execute(f'PRAGMA foreign_key_list("{t_q}")')
            fk_rows = cur.fetchall() or []
            for fk_r in fk_rows:
                ref_tbl = str(fk_r[2]).lower() if len(fk_r) > 2 and fk_r[2] else ""
                on_upd = str(fk_r[5]).upper() if len(fk_r) > 5 and fk_r[5] else ""
                on_del = str(fk_r[6]).upper() if len(fk_r) > 6 and fk_r[6] else ""
                if on_del in ("CASCADE", "SET NULL", "SET DEFAULT"):
                    act = f"ON DELETE {on_del}"
                    if act not in fk_list:
                        fk_list.append(act)
                    if ref_tbl:
                        fk_edges_map.setdefault(ref_tbl, set()).add(act)
                if on_upd in ("CASCADE", "SET NULL", "SET DEFAULT"):
                    act = f"ON UPDATE {on_upd}"
                    if act not in fk_list:
                        fk_list.append(act)
                    if ref_tbl:
                        fk_edges_map.setdefault(ref_tbl, set()).add(act)
            fk_edges = tuple(sorted((t, tuple(sorted(acts))) for t, acts in fk_edges_map.items()))
            return fk_list, fk_edges, bool(fk_rows)

        for t_str in table_names:
            known_key = low_known.get(t_str.lower(), t_str)
            existing = schemas.get(known_key)
            if existing and existing.columns:
                raw_fks, live_edges, has_any_fk = _read_sqlite_fk_actions(t_str)
                live_fks = tuple(sorted(set(raw_fks)))
                if (
                    live_fks != existing.fk_cascade_actions
                    or live_edges != existing.fk_cascade_edges
                    or (has_any_fk and not existing.has_foreign_keys)
                ):
                    schemas[known_key] = TableSchema(
                        name=existing.name,
                        columns=existing.columns,
                        fk_cascade_actions=live_fks,
                        fk_cascade_edges=live_edges,
                        has_foreign_keys=existing.has_foreign_keys or has_any_fk,
                        is_partitioned=existing.is_partitioned,
                        has_on_conflict_replace=existing.has_on_conflict_replace,
                        indexes=existing.indexes,
                        pk_columns=existing.pk_columns,
                        without_rowid=existing.without_rowid,
                        strict=existing.strict,
                    )
                continue
            t_q = t_str.replace('"', '""')
            try:
                cur.execute(f'PRAGMA table_info("{t_q}")')
                t_info = cur.fetchall() or []
            except Exception:
                continue
            if not t_info:
                continue
            pk_entries = sorted(((int(r[5]), str(r[1])) for r in t_info if int(r[5] or 0) > 0), key=lambda x: x[0])
            pk_cols_seq = tuple(name for _, name in pk_entries)
            pk_count = len(pk_cols_seq)
            raw_tbl_sql = _strip_sql_comments(table_sqls.get(t_str.lower(), ""))
            try:
                tbl_toks = _tokenize_sql(raw_tbl_sql, read="sqlite")
            except Exception:
                tbl_toks = []
            last_rparen_idx: Optional[int] = None
            for idx_t, t in enumerate(tbl_toks):
                if t.token_type == SQLGlotTokenType.R_PAREN:
                    last_rparen_idx = idx_t
            tail_toks = tbl_toks[last_rparen_idx + 1 :] if last_rparen_idx is not None else []
            fb_without_rowid = any(
                tail_toks[i].text.upper() == "WITHOUT"
                and i + 1 < len(tail_toks)
                and tail_toks[i + 1].text.upper() == "ROWID"
                for i in range(len(tail_toks))
            )
            fb_strict = any(t.text.upper() == "STRICT" for t in tail_toks)
            fb_pk_desc = False
            n_tbl_toks = len(tbl_toks)
            for idx_t in range(n_tbl_toks):
                after_pk: Optional[int] = None
                if tbl_toks[idx_t].token_type == SQLGlotTokenType.PRIMARY_KEY:
                    after_pk = idx_t + 1
                elif (
                    idx_t + 1 < n_tbl_toks
                    and tbl_toks[idx_t].text.upper() == "PRIMARY"
                    and tbl_toks[idx_t + 1].text.upper() == "KEY"
                ):
                    after_pk = idx_t + 2
                if after_pk is not None and after_pk < n_tbl_toks:
                    nxt = tbl_toks[after_pk]
                    if nxt.token_type == SQLGlotTokenType.DESC:
                        fb_pk_desc = True
                        break
                    if nxt.token_type == SQLGlotTokenType.L_PAREN:
                        k = after_pk + 1
                        while k < n_tbl_toks and tbl_toks[k].token_type != SQLGlotTokenType.R_PAREN:
                            if tbl_toks[k].token_type == SQLGlotTokenType.DESC:
                                fb_pk_desc = True
                                break
                            k += 1
                        if fb_pk_desc:
                            break
            cols: Dict[str, ColumnDef] = {}
            for r in t_info:
                c_name = str(r[1])
                c_type = str(r[2]).upper() if r[2] else "BLOB"  # no declared type: BLOB affinity
                c_pk = bool(r[5])
                c_rowid_alias = (
                    c_pk
                    and pk_count == 1
                    and not fb_without_rowid
                    and not fb_pk_desc
                    and c_type.strip().upper() == "INTEGER"
                )
                c_notnull = bool(r[3]) or (c_pk and (fb_without_rowid or c_rowid_alias))
                cols[c_name] = ColumnDef(
                    name=c_name,
                    data_type=c_type,
                    not_null=c_notnull,
                    primary_key=c_pk,
                    is_rowid_alias=c_rowid_alias,
                )
            fk_actions, fk_edges, has_any_fk = _read_sqlite_fk_actions(t_str)
            sq_idx_defs: List[TableIndexDef] = []
            try:
                cur.execute(f'PRAGMA index_list("{t_q}")')
                for il_row in (cur.fetchall() or []):
                    ix_name = str(il_row[1])
                    ix_unique = bool(il_row[2])
                    ix_origin = str(il_row[3]) if len(il_row) > 3 and il_row[3] else ""
                    if ix_origin == "pk":
                        continue
                    ix_q = ix_name.replace('"', '""')
                    cur.execute(f'PRAGMA index_info("{ix_q}")')
                    info_rows = sorted(
                        (r for r in (cur.fetchall() or []) if len(r) > 2),
                        key=lambda r: int(r[0]),
                    )
                    ix_cols = tuple(str(r[2]) for r in info_rows if r[2] is not None)
                    ix_where: Optional[str] = None
                    if any(r[2] is None for r in info_rows):
                        # An expression key has no column name in the pragma: the
                        # columns it reads are only in the index definition.
                        cur.execute(
                            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?", (ix_name,)
                        )
                        sql_row = cur.fetchone()
                        parsed = (
                            parse_table_index_def(str(sql_row[0]), Dialect.SQLITE)
                            if sql_row and sql_row[0]
                            else None
                        )
                        if parsed is not None:
                            ix_cols, ix_where = parsed.columns, parsed.where_clause
                        else:
                            # Unparsable definition: any column may be read by the key.
                            ix_cols = ix_cols + tuple(cols)
                    if ix_cols:
                        sq_idx_defs.append(
                            TableIndexDef(
                                name=ix_name,
                                table_name=t_str,
                                columns=ix_cols,
                                unique=ix_unique,
                                where_clause=ix_where,
                            )
                        )
            except Exception:
                pass
            schemas[t_str] = TableSchema(
                name=t_str,
                columns=cols,
                fk_cascade_actions=tuple(sorted(fk_actions)),
                fk_cascade_edges=fk_edges,
                has_foreign_keys=has_any_fk,
                indexes=tuple(sq_idx_defs),
                pk_columns=pk_cols_seq,
                without_rowid=fb_without_rowid,
                strict=strict_flags.get(t_str.lower(), fb_strict),
            )
        return schemas
    finally:
        close_fn = getattr(cur, "close", None)
        if callable(close_fn):
            close_fn()


def _dec(val: Any) -> str:
    """A catalog value as text (drivers may return bytes)."""
    if isinstance(val, (bytes, bytearray)):
        return val.decode("utf-8")
    return "" if val is None else str(val)


_MYSQL_COLUMNS_SQL = """
    SELECT c.table_name, c.column_name, c.data_type, c.is_nullable, c.column_key, c.column_type,
           c.collation_name, c.generation_expression, c.extra
    FROM information_schema.columns c
    JOIN information_schema.tables t
      ON c.table_schema = t.table_schema AND c.table_name = t.table_name
    WHERE c.table_schema = DATABASE()
      AND t.table_type = 'BASE TABLE'
      AND c.table_name NOT LIKE '\\_\\_matview\\_%'
      AND c.table_name NOT LIKE '\\_\\_mv\\_%'
    ORDER BY c.table_name, c.ordinal_position
"""


def _mysql_column_defs(
    rows: Sequence[Sequence[Any]], catalog_table: str, object_prefix: str
) -> Dict[str, Dict[str, ColumnDef]]:
    """``{table: {column: ColumnDef}}`` from the rows of ``_MYSQL_COLUMNS_SQL``.

    The catalog names every column of every table whatever its type, so a type the SQLAlchemy
    reflection cannot construct (``VECTOR(n)``) is described here; ``EXTRA`` also tells the
    ``INVISIBLE`` columns that ``SELECT *`` leaves out."""
    grouped: Dict[str, Dict[str, ColumnDef]] = {}
    for row in rows:
        t_name, c_name, d_type, is_null, col_key = (
            _dec(row[0]),
            _dec(row[1]),
            _dec(row[2]),
            _dec(row[3]),
            _dec(row[4]),
        )
        col_type = _dec(row[5]) if len(row) > 5 and row[5] is not None else None
        if t_name == catalog_table or (
            object_prefix and t_name.startswith(object_prefix)
        ):
            continue
        dt_up = d_type.upper()
        # information_schema.DATA_TYPE drops numeric precision/scale, integer
        # signedness, temporal fractional-seconds precision (TIME(n)/
        # DATETIME(n)/TIMESTAMP(n)), bit/binary widths, and ENUM/SET members.
        # COLUMN_TYPE is the native declaration (for example DECIMAL(20,12),
        # time(3), bit(8)); retain it so backing columns and aggregates match
        # the live server metadata and preserve fractional seconds.
        if dt_up in (
            "VARCHAR", "CHAR", "TINYINT", "DECIMAL", "NUMERIC", "DEC", "FIXED",
            "INT", "INTEGER", "SMALLINT", "MEDIUMINT", "BIGINT", "FLOAT", "DOUBLE", "REAL",
            "TIME", "DATETIME", "TIMESTAMP", "BIT", "BINARY", "VARBINARY",
        ) and col_type:
            # MariaDB appends `/* mariadb-5.3 */` comments to some temporal COLUMN_TYPE values.
            dt_up = _strip_sql_comments(col_type, dialect=Dialect.MYSQL).strip().upper()
        elif dt_up in ("ENUM", "SET") and col_type and "(" in col_type:
            # Preserve exact member literal casing inside ENUM(...)/SET(...).
            dt_up = f"{dt_up}{col_type[col_type.index('('):]}"
        is_pk = col_key.upper() == "PRI"
        coll_name = _dec(row[6]) if len(row) > 6 and row[6] is not None else None
        gen_expr_raw = _dec(row[7]).strip() if len(row) > 7 and row[7] is not None else ""
        extra_up = _dec(row[8]).upper() if len(row) > 8 and row[8] is not None else ""
        is_gen = bool(gen_expr_raw) or ("GENERATED" in extra_up)
        is_gen_virt = is_gen and ("VIRTUAL" in extra_up)
        grouped.setdefault(t_name, {})[c_name] = ColumnDef(
            name=c_name,
            data_type=dt_up,
            not_null=(str(is_null).upper() == "NO") or is_pk,
            primary_key=is_pk,
            generated=is_gen,
            generated_virtual=is_gen_virt,
            generation_expr=gen_expr_raw or None,
            collation=coll_name.upper() if coll_name else None,
            invisible="INVISIBLE" in extra_up.split(),
        )
    return grouped


def _mysql_catalog_schemas(cur: Any, catalog_table: str, object_prefix: str) -> Dict[str, TableSchema]:
    """Every base table of the connection's database from ``information_schema``: for the drivers
    SQLAlchemy does not wrap, and for the tables whose reflection it cannot do."""
    schemas: Dict[str, TableSchema] = {}

    # Fail closed when FK metadata cannot be read: swallowing errors here
    # would silently bypass MYSQL_FK_CASCADE_NO_TRIGGER.
    fk_by_table_my: Dict[str, List[str]] = {}
    fk_tables_my: Set[str] = set()
    cur.execute(
        """
        SELECT rc.constraint_schema, rc.table_name, rc.unique_constraint_schema,
               rc.referenced_table_name, rc.delete_rule, rc.update_rule, DATABASE()
        FROM information_schema.referential_constraints rc
        WHERE rc.constraint_schema = DATABASE()
           OR rc.unique_constraint_schema = DATABASE()
        """
    )
    for fk_r in (cur.fetchall() or []):
        if len(fk_r) >= 7:
            c_schema_low = _dec(fk_r[0]).lower()
            t_low = _dec(fk_r[1]).lower()
            u_schema_low = _dec(fk_r[2]).lower()
            ref_low = _dec(fk_r[3]).lower()
            del_r = _dec(fk_r[4]).upper()
            upd_r = _dec(fk_r[5]).upper()
            cur_db_low = _dec(fk_r[6]).lower()
            is_local_child = (c_schema_low == cur_db_low)
            is_local_parent = (u_schema_low == cur_db_low)
        else:
            t_low = _dec(fk_r[0]).lower()
            ref_low = ""
            del_r = _dec(fk_r[1]).upper() if len(fk_r) > 1 else ""
            upd_r = _dec(fk_r[2]).upper() if len(fk_r) > 2 else ""
            is_local_child = True
            is_local_parent = False
        if is_local_child and t_low:
            fk_tables_my.add(t_low)
            acts = fk_by_table_my.setdefault(t_low, [])
            if del_r in ("CASCADE", "SET NULL", "SET DEFAULT"):
                a_str = f"ON DELETE {del_r}"
                if a_str not in acts:
                    acts.append(a_str)
            if upd_r in ("CASCADE", "SET NULL", "SET DEFAULT"):
                a_str = f"ON UPDATE {upd_r}"
                if a_str not in acts:
                    acts.append(a_str)
        if is_local_parent and ref_low:
            fk_tables_my.add(ref_low)

    partitioned_tables_my: Set[str] = set()
    try:
        cur.execute(
            """
            SELECT DISTINCT table_name
            FROM information_schema.partitions
            WHERE table_schema = DATABASE()
              AND partition_name IS NOT NULL
            """
        )
        for p_r in (cur.fetchall() or []):
            p_low = _dec(p_r[0]).lower()
            if p_low:
                partitioned_tables_my.add(p_low)
    except Exception:
        pass

    cur.execute(_MYSQL_COLUMNS_SQL)
    grouped_my = _mysql_column_defs(cur.fetchall() or [], catalog_table, object_prefix)
    my_pk_by_table: Dict[str, List[str]] = {}
    my_idx_by_table: Dict[str, List[TableIndexDef]] = {}
    try:
        cur.execute(
            """
            SELECT table_name, index_name, non_unique, column_name
            FROM information_schema.statistics
            WHERE table_schema = DATABASE()
              AND table_name NOT LIKE '\\_\\_matview\\_%'
              AND table_name NOT LIKE '\\_\\_mv\\_%'
            ORDER BY table_name, index_name, seq_in_index
            """
        )
        raw_stats: Dict[Tuple[str, str], Tuple[bool, List[str]]] = {}
        for st_r in (cur.fetchall() or []):
            st_tbl = _dec(st_r[0])
            st_ix = _dec(st_r[1])
            st_non_uq = bool(int(st_r[2])) if st_r[2] is not None else True
            st_col = _dec(st_r[3])
            if not st_tbl or not st_ix or not st_col:
                continue
            key = (st_tbl.lower(), st_ix)
            entry = raw_stats.setdefault(key, (not st_non_uq, []))
            entry[1].append(st_col)
        for (st_tbl_low, st_ix), (is_uq, col_list) in raw_stats.items():
            if st_ix.upper() == "PRIMARY":
                my_pk_by_table[st_tbl_low] = col_list
            else:
                my_idx_by_table.setdefault(st_tbl_low, []).append(
                    TableIndexDef(
                        name=st_ix,
                        table_name=st_tbl_low,
                        columns=tuple(col_list),
                        unique=is_uq,
                    )
                )
    except Exception:
        pass

    for t_name, cols in grouped_my.items():
        schemas[t_name] = TableSchema(
            name=t_name,
            columns=cols,
            fk_cascade_actions=tuple(sorted(fk_by_table_my.get(t_name.lower(), ()))),
            has_foreign_keys=(t_name.lower() in fk_tables_my),
            is_partitioned=(t_name.lower() in partitioned_tables_my),
            indexes=tuple(my_idx_by_table.get(t_name.lower(), ())),
            pk_columns=tuple(my_pk_by_table.get(t_name.lower(), ())),
        )
    return schemas


def introspect_database_schemas(
    conn: Any,
    dialect: Optional[Dialect | str | EngineVersion] = None,
    object_prefix: str = DEFAULT_OBJECT_PREFIX,
) -> Dict[str, TableSchema]:
    """
    Introspects all non-internal base tables from a live database connection
    across SQLite, PostgreSQL, and MySQL/MariaDB. Autodetects the engine dialect
    from `conn` when `dialect` is omitted.
    """
    if dialect is None:
        dialect = _detect_engine_version(conn).dialect
    elif isinstance(dialect, EngineVersion):
        dialect = dialect.dialect
    elif isinstance(dialect, str):
        dialect = parse_engine_version(dialect).dialect
    object_prefix = normalize_object_prefix(object_prefix, dialect)
    catalog_table = f"{object_prefix}catalog" if object_prefix else "matview_catalog"

    if _can_use_sqlalchemy_inspector(conn):
        try:
            schemas = introspect_schemas_with_sqlalchemy(
                conn,
                dialect=dialect,
                object_prefix=object_prefix,
            )
            schemas.pop(catalog_table, None)
            return schemas
        except TypeError:
            # SQLAlchemy's PostgreSQL reflection parses column-collation metadata
            # via json_build_object(); raw psycopg2 connections with a custom JSON
            # loader returning str raise TypeError here. Fall back cleanly to
            # direct DB-API pg_catalog introspection when a DB-API cursor exists.
            if dialect != Dialect.POSTGRES or not hasattr(conn, "cursor"):
                raise

    if dialect == Dialect.SQLITE:
        schemas = introspect_sqlite_schemas(conn, object_prefix=object_prefix)
        schemas.pop(catalog_table, None)
        return schemas

    schemas = {}
    cur = conn.cursor()
    try:
        if dialect == Dialect.POSTGRES:
            cur.execute(
                """
                SELECT kcu.table_name, kcu.column_name
                FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage kcu
                  ON tc.constraint_name = kcu.constraint_name
                 AND tc.table_schema = kcu.table_schema
                 AND tc.table_name = kcu.table_name
                WHERE tc.constraint_type = 'PRIMARY KEY'
                  AND tc.table_schema = current_schema()
                ORDER BY kcu.table_name, kcu.ordinal_position
                """
            )
            pk_rows = cur.fetchall() or []
            pk_pairs = {(str(r[0]).lower(), str(r[1]).lower()) for r in pk_rows}
            pk_order_by_table: Dict[str, List[str]] = {}
            for r in pk_rows:
                pk_order_by_table.setdefault(str(r[0]).lower(), []).append(str(r[1]))
            pg_idx_by_table: Dict[str, List[TableIndexDef]] = {}
            try:
                cur.execute(
                    """
                    SELECT tablename, indexname, indexdef
                    FROM pg_indexes
                    WHERE schemaname = current_schema()
                      AND tablename NOT LIKE '__matview_%'
                      AND tablename NOT LIKE '__mv_%'
                    ORDER BY tablename, indexname
                    """
                )
                for ix_r in (cur.fetchall() or []):
                    t_nm, ix_nm, ix_def = str(ix_r[0]), str(ix_r[1]), str(ix_r[2] or "")
                    if not ix_def:
                        continue
                    parsed_ix = parse_table_index_def(ix_def, dialect=Dialect.POSTGRES)
                    if parsed_ix is not None:
                        pg_idx_by_table.setdefault(t_nm.lower(), []).append(
                            TableIndexDef(
                                name=ix_nm,
                                table_name=t_nm,
                                columns=parsed_ix.columns,
                                unique=parsed_ix.unique,
                                where_clause=parsed_ix.where_clause,
                            )
                        )
            except Exception:
                pass
            def _norm_pg_fk_action(val: Any) -> str:
                if isinstance(val, memoryview):
                    val = val.tobytes()
                if isinstance(val, (bytes, bytearray)):
                    val = val.decode("utf-8")
                s_val = str(val or "").strip().upper()
                return {
                    "C": "CASCADE",
                    "N": "SET NULL",
                    "D": "SET DEFAULT",
                    "CASCADE": "CASCADE",
                    "SET NULL": "SET NULL",
                    "SET DEFAULT": "SET DEFAULT",
                }.get(s_val, "")

            # Query pg_catalog.pg_constraint directly (visible to non-owner roles,
            # unlike information_schema.referential_constraints) and fail closed
            # rather than silently swallowing FK metadata query errors.
            fk_by_table: Dict[str, List[str]] = {}
            fk_tables_pg: Set[str] = set()
            cur.execute(
                """
                SELECT c.relname, con.confdeltype, con.confupdtype, rc.relname,
                       (n.nspname = current_schema()) AS child_local,
                       (rn.nspname = current_schema()) AS parent_local
                FROM pg_catalog.pg_constraint con
                JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                LEFT JOIN pg_catalog.pg_class rc ON rc.oid = con.confrelid
                LEFT JOIN pg_catalog.pg_namespace rn ON rn.oid = rc.relnamespace
                WHERE con.contype = 'f'
                  AND (n.nspname = current_schema() OR rn.nspname = current_schema())
                """
            )
            for fk_r in (cur.fetchall() or []):
                child_local = bool(fk_r[4]) if len(fk_r) > 4 else True
                parent_local = bool(fk_r[5]) if len(fk_r) > 5 else True
                t_low = str(fk_r[0]).lower()
                if child_local:
                    fk_tables_pg.add(t_low)
                    del_r = _norm_pg_fk_action(fk_r[1])
                    upd_r = _norm_pg_fk_action(fk_r[2])
                    acts = fk_by_table.setdefault(t_low, [])
                    if del_r:
                        a_str = f"ON DELETE {del_r}"
                        if a_str not in acts:
                            acts.append(a_str)
                    if upd_r:
                        a_str = f"ON UPDATE {upd_r}"
                        if a_str not in acts:
                            acts.append(a_str)
                if parent_local and len(fk_r) > 3 and fk_r[3]:
                    fk_tables_pg.add(str(fk_r[3]).lower())

            pg_array_types = _pg_introspect_native_array_types(conn)
            pg_gen_cols = _pg_introspect_generated_columns(conn)
            pg_unvalidated_nn = _pg_introspect_unvalidated_not_null(conn)
            _, pg_nondet_cols_raw, _ = _pg_introspect_nondeterministic_collations(conn)
            cur.execute(
                """
                SELECT c.table_name, c.column_name, c.data_type, c.is_nullable,
                       c.character_maximum_length, c.numeric_precision, c.numeric_scale
                FROM information_schema.columns c
                JOIN information_schema.tables t
                  ON c.table_schema = t.table_schema AND c.table_name = t.table_name
                WHERE c.table_schema = current_schema()
                  AND t.table_type = 'BASE TABLE'
                  AND c.table_name NOT LIKE '__matview_%'
                  AND c.table_name NOT LIKE '__mv_%'
                ORDER BY c.table_name, c.ordinal_position
                """
            )
            grouped: Dict[str, Dict[str, ColumnDef]] = {}
            for row in (cur.fetchall() or []):
                t_name, c_name, d_type, is_null, char_len = (
                    str(row[0]),
                    str(row[1]),
                    row[2],
                    row[3],
                    row[4],
                )
                num_prec = row[5] if len(row) > 5 else None
                num_scale = row[6] if len(row) > 6 else None
                if t_name == catalog_table or (
                    object_prefix and t_name.startswith(object_prefix)
                ):
                    continue
                native_arr = pg_array_types.get((t_name.lower(), c_name.lower()))
                if native_arr is not None:
                    dt_up = native_arr
                else:
                    dt_up = str(d_type).upper()
                    if dt_up in ("CHARACTER VARYING", "VARCHAR") and char_len:
                        dt_up = f"VARCHAR({int(char_len)})"
                    elif dt_up == "CHARACTER VARYING":
                        dt_up = "VARCHAR"
                    elif dt_up in ("CHARACTER", "CHAR") and char_len:
                        dt_up = f"CHAR({int(char_len)})"
                    elif dt_up in ("NUMERIC", "DECIMAL") and num_prec is not None:
                        if num_scale is not None:
                            dt_up = f"NUMERIC({int(num_prec)}, {int(num_scale)})"
                        else:
                            dt_up = f"NUMERIC({int(num_prec)})"
                    elif dt_up == "BIT" and char_len:
                        dt_up = f"BIT({int(char_len)})"
                    elif dt_up == "BIT VARYING" and char_len:
                        dt_up = f"BIT VARYING({int(char_len)})"
                is_pk = (t_name.lower(), c_name.lower()) in pk_pairs
                gen_info = pg_gen_cols.get((t_name.lower(), c_name.lower()))
                if gen_info is not None and gen_info[2]:
                    dt_up = gen_info[2]
                grouped.setdefault(t_name, {})[c_name] = ColumnDef(
                    name=c_name,
                    data_type=dt_up,
                    not_null=is_pk or (
                        str(is_null).upper() == "NO"
                        and pg_unvalidated_nn is not None
                        and (t_name.lower(), c_name.lower()) not in pg_unvalidated_nn
                    ),
                    primary_key=is_pk,
                    generated=gen_info is not None,
                    generated_virtual=(gen_info is not None and gen_info[0] == "v"),
                    generation_expr=(gen_info[1] if gen_info is not None else None),
                    nondeterministic_collation=(t_name, c_name) in pg_nondet_cols_raw,
                )
            for t_name, cols in grouped.items():
                schemas[t_name] = TableSchema(
                    name=t_name,
                    columns=cols,
                    fk_cascade_actions=tuple(sorted(fk_by_table.get(t_name.lower(), ()))),
                    indexes=tuple(pg_idx_by_table.get(t_name.lower(), ())),
                    pk_columns=tuple(pk_order_by_table.get(t_name.lower(), ())),
                    has_foreign_keys=(t_name.lower() in fk_tables_pg),
                )
            return schemas
        return _mysql_catalog_schemas(cur, catalog_table, object_prefix)
    finally:
        close_fn = getattr(cur, "close", None)
        if callable(close_fn):
            close_fn()


def _exec_plain_view_query(
    conn_or_bind: Any,
    sql: str,
    savepoint_name: str,
    *,
    ignore_missing_relation: bool = False,
) -> List[Any]:
    """Run a read-only view-introspection query safely across SQLAlchemy and DB-API.

    Propagates real database/permission errors fail-closed (never silently
    returning empty results on failure) while keeping idle connections idle
    and protecting open transactions via a SAVEPOINT.
    """
    def _is_missing_rel(exc: BaseException) -> bool:
        msg = str(exc).lower()
        return "no such table" in msg or "does not exist" in msg

    if isinstance(conn_or_bind, _SAEngine):
        try:
            with conn_or_bind.connect() as sa_conn:
                return list(sa_conn.exec_driver_sql(sql).fetchall() or ())
        except Exception as exc:
            if ignore_missing_relation and _is_missing_rel(exc):
                return []
            raise
    if isinstance(conn_or_bind, _SAConnection):
        started_in_tx = bool(conn_or_bind.in_transaction())
        try:
            if started_in_tx:
                with conn_or_bind.begin_nested():
                    return list(conn_or_bind.exec_driver_sql(sql).fetchall() or ())
            return list(conn_or_bind.exec_driver_sql(sql).fetchall() or ())
        except Exception as exc:
            if ignore_missing_relation and _is_missing_rel(exc):
                return []
            raise
        finally:
            if not started_in_tx and conn_or_bind.in_transaction():
                try:
                    conn_or_bind.rollback()
                except Exception:
                    pass
    if hasattr(conn_or_bind, "cursor"):
        cur = conn_or_bind.cursor()
        tx_state = dbapi_transaction_state(conn_or_bind)
        started_idle = tx_state is False
        used_sp = False
        try:
            if tx_state is True:
                cur.execute(f"SAVEPOINT {savepoint_name}")
                used_sp = True
            cur.execute(sql)
            rows = list(cur.fetchall() or ())
            if used_sp:
                cur.execute(f"RELEASE SAVEPOINT {savepoint_name}")
            return rows
        except Exception as exc:
            if used_sp:
                try:
                    cur.execute(f"ROLLBACK TO SAVEPOINT {savepoint_name}")
                    cur.execute(f"RELEASE SAVEPOINT {savepoint_name}")
                except Exception:
                    pass
            elif started_idle:
                rb = getattr(conn_or_bind, "rollback", None)
                if callable(rb):
                    try:
                        rb()
                    except Exception:
                        pass
            if ignore_missing_relation and _is_missing_rel(exc):
                return []
            raise
        finally:
            close_fn = getattr(cur, "close", None)
            if callable(close_fn):
                close_fn()
            if started_idle and dbapi_transaction_state(conn_or_bind) is True:
                rb = getattr(conn_or_bind, "rollback", None)
                if callable(rb):
                    try:
                        rb()
                    except Exception:
                        pass
    return []


def introspect_plain_views(
    conn: Any,
    dialect: Optional[Dialect | str | EngineVersion] = None,
    object_prefix: str = DEFAULT_OBJECT_PREFIX,
    exclude_views: Sequence[str] = (),
) -> Tuple[Dict[str, str], Optional[str]]:
    """Introspect non-internal plain (non-materialized) SQL views from a live database.

    Returns ``(plain_views, current_schema)`` mapping each plain view name to
    its SQL definition (``CREATE VIEW ...`` on SQLite, ``pg_get_viewdef``
    SELECT on PostgreSQL, ``VIEW_DEFINITION`` SELECT on MySQL/MariaDB), plus
    the active schema/database name when reported by the engine.

    Registered materialized views (``exclude_views``), internal
    ``object_prefix`` / ``__matview_`` / ``__mv_`` / ``sqlite_`` objects, and
    PostgreSQL native ``MATERIALIZED VIEW``s (``relkind = 'm'``) are excluded.
    """
    if dialect is None:
        eff_dialect = _detect_engine_version(conn).dialect
    elif isinstance(dialect, EngineVersion):
        eff_dialect = dialect.dialect
    elif isinstance(dialect, str):
        eff_dialect = parse_engine_version(dialect).dialect
    else:
        eff_dialect = dialect

    excluded_low = {str(n).lower() for n in exclude_views if n}
    if object_prefix:
        for n in exclude_views:
            if n:
                n_low = str(n).lower()
                if n_low.startswith(object_prefix.lower()):
                    excluded_low.add(n_low[len(object_prefix) :])
                else:
                    excluded_low.add(f"{object_prefix.lower()}{n_low}")

    def _dec(val: Any) -> str:
        if isinstance(val, memoryview):
            val = val.tobytes()
        if isinstance(val, (bytes, bytearray)):
            return val.decode("utf-8")
        return "" if val is None else str(val)

    def _should_skip(name: str) -> bool:
        if not name:
            return True
        low = name.lower()
        if low in excluded_low:
            return True
        if low.startswith(("__matview_", "__mv_", "sqlite_")):
            return True
        if object_prefix and low.startswith(object_prefix.lower()):
            return True
        return False

    views: Dict[str, str] = {}
    current_schema: Optional[str] = None

    if eff_dialect == Dialect.SQLITE:
        current_schema = "main"
        for sch_prefix, tbl_cat, sp, ign_miss in (
            ("main", "sqlite_master", "__mv_sq_pv_main", False),
            ("temp", "sqlite_temp_master", "__mv_sq_pv_temp", True),
        ):
            rows = _exec_plain_view_query(
                conn,
                f"SELECT name, sql FROM {tbl_cat} WHERE type = 'view' AND sql IS NOT NULL ORDER BY name",
                sp,
                ignore_missing_relation=ign_miss,
            )
            for row in rows:
                if len(row) < 2:
                    continue
                v_name = _dec(row[0])
                v_sql = _dec(row[1]).strip()
                if _should_skip(v_name) or not v_sql:
                    continue
                # Explicit schema-qualified key (`main.<v>` / `temp.<v>`) preserves
                # exact namespace lookup, while unqualified `<v>` lets TEMP shadow main.
                views[f"{sch_prefix}.{v_name}"] = v_sql
                for existing_k in [k for k in views if k.lower() == v_name.lower()]:
                    views.pop(existing_k, None)
                views[v_name] = v_sql
        return views, current_schema

    if eff_dialect == Dialect.POSTGRES:
        rows = _exec_plain_view_query(
            conn,
            """
            SELECT current_schema(), c.relname, pg_catalog.pg_get_viewdef(c.oid, true)
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind = 'v'
              AND n.nspname = current_schema()
            ORDER BY c.relname
            """,
            "__mv_pg_pv_introspect",
        )
        for row in rows:
            if len(row) < 3:
                continue
            sch = _dec(row[0]).strip()
            if sch and current_schema is None:
                current_schema = sch
            v_name = _dec(row[1])
            v_sql = _dec(row[2]).strip().rstrip(";").strip()
            if _should_skip(v_name) or not v_sql:
                continue
            views[v_name] = v_sql
        return views, current_schema

    # MySQL / MariaDB
    rows = _exec_plain_view_query(
        conn,
        """
        SELECT DATABASE(), TABLE_NAME, VIEW_DEFINITION
        FROM information_schema.VIEWS
        WHERE TABLE_SCHEMA = DATABASE()
        ORDER BY TABLE_NAME
        """,
        "__mv_my_pv_introspect",
    )
    for row in rows:
        if len(row) < 3:
            continue
        db_name = _dec(row[0]).strip()
        if db_name and current_schema is None:
            current_schema = db_name
        v_name = _dec(row[1])
        v_sql = _dec(row[2]).strip().rstrip(";").strip()
        if _should_skip(v_name) or not v_sql:
            continue
        views[v_name] = v_sql
    return views, current_schema


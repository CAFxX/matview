#!/usr/bin/env python3
"""A column named like a SQL keyword behaves exactly like any other column name.

Regression origin (post-merge audit of the regex-elimination change): on MySQL/MariaDB a
backing-table column named ``execute``/``prepare``/``call``/``optimize`` lost its
``NULL DEFAULT NULL`` (sqlglot reads a leading command keyword as a command and swallows the rest of the
fragment), so a nullable ``TIMESTAMP(3)`` column took the current time on a NULL under
``explicit_defaults_for_timestamp=OFF`` (wrong rows); and a GROUP BY on ``start``/``merge``/``truncate``/...
was refused ("cannot derive the comparison collation").

The keyword set is not hand-picked: it is every word the sqlglot tokenizers and parsers of the MySQL,
PostgreSQL and SQLite dialects know (token types, tokenizer keywords, constraint/property/function
parsers), and, natively, every word the server itself lists (``information_schema.KEYWORDS`` /
``pg_get_keywords()``).

Two oracles, neither derived from the generated SQL:

* offline (all four dialects): the backing-table DDL of a table whose columns carry keyword names equals,
  column by column, the DDL of the same table with neutral names (a metamorphic property: the name must not
  change anything else); and no registration is refused for a name alone.
* native (SQLite always; MySQL/MariaDB with ``MYSQL_DSN``): the materialized view equals the original
  view executed on the same database, exactly, after initial population and after DML.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import unittest
import warnings
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlparse

from matview import MaterializedViewManager, generate_materialized_view
from matview.dialects.base import DialectBaseMixin
from matview.engines import Dialect
from matview.sql_frontend import quote_sql_identifier

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def sqlglot_keywords() -> List[str]:
    """Every word the MySQL, PostgreSQL and SQLite sqlglot dialects treat specially, lower-cased and sorted."""
    from sqlglot.dialects.dialect import Dialect as SqlglotDialect
    from sqlglot.tokens import TokenType

    words = {t.name for t in TokenType}
    for name in ("mysql", "postgres", "sqlite"):
        dialect = SqlglotDialect.get_or_raise(name)
        tokenizer, parser = dialect.tokenizer_class, dialect.parser_class
        for key in tokenizer.KEYWORDS:
            words.add(key.split()[0])
        for attr in ("FUNCTIONS", "CONSTRAINT_PARSERS", "PROPERTY_PARSERS", "NO_PAREN_FUNCTIONS", "SCHEMA_UNNAMED_CONSTRAINTS"):
            words.update(key for key in getattr(parser, attr, ()) if isinstance(key, str))
    return sorted({w.lower() for w in words if _WORD.fullmatch(w) and len(w) <= 60})


KEYWORDS: List[str] = sqlglot_keywords()

# The words that broke before the fix, kept explicit so a change to the generated list cannot drop them.
KNOWN_BAD = (
    "execute", "prepare", "call", "optimize", "start", "merge", "truncate", "charset", "copy", "cache", "pivot",
    "nullable", "glob", "distinctrow", "force", "ignore", "partitioned_by", "qualify", "straight_join",
    "tablesample", "uncache", "unpivot", "_binary", "auto_increment", "begin", "commit", "rollback", "set",
    "show", "use", "describe", "fetch", "rename", "command", "timestamp", "default", "generated", "null",
    "not", "on", "update", "primary", "key", "collate", "unique", "as",
)


def _quote(name: str, engine: str) -> str:
    return f'"{name}"' if engine.split(":")[0] in ("sqlite", "postgres") else f"`{name}`"


def _chunks(items: Sequence[str], size: int) -> List[List[str]]:
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


def _column_lines(ddl: str) -> List[str]:
    """The column-definition lines of a generated ``CREATE TABLE`` (one per line, as `_create_table_ddl` emits)."""
    lines = [line.strip().rstrip(",") for line in ddl.splitlines()[1:]]
    return [line for line in lines if line and not line.startswith(")")]


def _by_column_name(lines: Sequence[str]) -> Dict[str, str]:
    """Column lines keyed by their (unquoted) leading name."""
    out: Dict[str, str] = {}
    for line in lines:
        first = line.split(" ", 1)[0]
        out[first.strip('"`')] = line
    return out


def _plan_ddl(engine: str, names: Sequence[str], column_type: str) -> List[str]:
    cols = ", ".join(f"{_quote(n, engine)} {column_type}" for n in names)
    schema = f"CREATE TABLE t (id INT PRIMARY KEY, {cols});"
    select = ", ".join(["id", *(_quote(n, engine) for n in names)])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        plan = generate_materialized_view(
            schema, f"CREATE VIEW mv AS SELECT {select} FROM t", dialect=engine, ignore_limitations=True
        )
    return _column_lines(plan.backing_table_ddl)


# Declared types of the keyword-named columns, per engine. TIMESTAMP is the MySQL/MariaDB case that produced
# wrong rows; the others pin that nothing else depends on the name either.
COLUMN_TYPES: Dict[str, Tuple[str, ...]] = {
    "sqlite": ("INTEGER NOT NULL", "TEXT"),
    "postgres:17": ("TIMESTAMP(3)",),
    "mysql:8.4": ("TIMESTAMP(3) NULL", "TIMESTAMP NOT NULL", "TIMESTAMP(6) NOT NULL", "INT NOT NULL"),
    "mariadb:11.4": ("TIMESTAMP(3) NULL", "TIMESTAMP NOT NULL"),
}


class KeywordNamedColumnDDL(unittest.TestCase):
    """The backing-table DDL does not depend on whether a column is named like a keyword."""

    def test_the_known_bad_words_are_in_the_generated_list(self) -> None:
        self.assertGreater(len(KEYWORDS), 800)
        # `auto_increment`, `nullable`, ... are parser words; the engine-reserved ones are quoted by the generator.
        missing = [w for w in KNOWN_BAD if w not in KEYWORDS and w not in ("command", "partitioned_by", "_binary")]
        self.assertEqual(missing, [])

    def test_a_nullable_timestamp_named_like_a_command_keeps_its_explicit_null_default(self) -> None:
        """MySQL/MariaDB with explicit_defaults_for_timestamp=OFF turn an unattributed TIMESTAMP into NOT NULL
        DEFAULT CURRENT_TIMESTAMP, so every nullable TIMESTAMP column is declared NULL DEFAULT NULL, whatever it is
        named (sqlglot reads a leading `execute`/`prepare` as a command and swallows the rest of the line)."""
        for engine in ("mysql:8.4", "mariadb:11.4"):
            for name in ("execute", "prepare", "plain"):
                with self.subTest(engine=engine, name=name):
                    lines = _by_column_name(_plan_ddl(engine, [name], "TIMESTAMP(3) NULL"))
                    self.assertEqual(lines[name], f"{name} TIMESTAMP(3) NULL DEFAULT NULL")

    def test_words_a_server_cannot_read_bare_are_quoted_in_the_generated_ddl(self) -> None:
        """Measured on MySQL 8.4/9.7, MariaDB 10.11-12.3 (`CREATE TABLE t (rank INT)` is a syntax error) and
        PostgreSQL 15-19 (`left`); the reserved-word list of an earlier version missed them."""
        cases = {"mysql:8.4": ("rank", "groups", "read", "system", "lead", "_utf8mb4"), "mariadb:11.4": ("rank", "write", "_latin1")}
        cases["postgres:17"] = ("left", "natural", "tablesample")
        for engine, names in cases.items():
            for name in names:
                with self.subTest(engine=engine, name=name):
                    lines = _by_column_name(_plan_ddl(engine, [name], "INT"))
                    self.assertTrue(lines[name].startswith(_quote(name, engine) + " "), lines[name])

    def _assert_same_definitions(self, engine: str) -> None:
        names_all = sorted({*KEYWORDS, *KNOWN_BAD})
        for column_type in COLUMN_TYPES[engine]:
            bad: List[Tuple[str, str, str]] = []
            plain = [f"c{i}" for i in range(100)]
            want = _by_column_name(_plan_ddl(engine, plain, column_type))  # the neutral names, planned once
            for names in _chunks(names_all, 100):
                got = _by_column_name(_plan_ddl(engine, names, column_type))
                for name, plain_name in zip(names, plain):
                    g, w = got.get(name, "<missing>"), want[plain_name]
                    # The name is spelled bare or quoted; everything after it must be identical.
                    head = next((sp for sp in (name, _quote(name, engine)) if g.startswith(sp + " ")), None)
                    if head is None or w[len(plain_name) :] != g[len(head) :]:
                        bad.append((name, g, w))
            self.assertEqual(bad[:5], [], f"{engine} {column_type}: {len(bad)} column(s) differ")

    def test_sqlite_column_definitions_do_not_depend_on_the_name(self) -> None:
        self._assert_same_definitions("sqlite")

    def test_postgres_column_definitions_do_not_depend_on_the_name(self) -> None:
        self._assert_same_definitions("postgres:17")

    def test_mysql_column_definitions_do_not_depend_on_the_name(self) -> None:
        self._assert_same_definitions("mysql:8.4")

    def test_mariadb_column_definitions_do_not_depend_on_the_name(self) -> None:
        self._assert_same_definitions("mariadb:11.4")



class _MysqlDdlHost(DialectBaseMixin):
    """The state `_create_table_ddl` reads on MySQL/MariaDB, with none of a compiler's planning."""

    def __init__(self) -> None:
        self.dialect = Dialect.MYSQL
        self.pg_fillfactor = None


class MysqlTimestampColumnDefinitions(unittest.TestCase):
    """Under ``explicit_defaults_for_timestamp=OFF`` an unattributed TIMESTAMP column silently becomes NOT NULL
    DEFAULT CURRENT_TIMESTAMP, so a backing column that must hold what the original view returns (NULL included)
    says what it is: ``NULL DEFAULT NULL`` when nullable, and an explicit ``NOT NULL DEFAULT CURRENT_TIMESTAMP[(n)]``
    for a column that is NOT NULL or part of the key. A column that already says (DEFAULT, ON UPDATE, GENERATED,
    NULL) is left alone, and so is everything that is not a TIMESTAMP column, whatever the column is called."""

    CASES: Dict[str, Tuple[Sequence[str], Optional[Sequence[str]], Sequence[str]]] = {
        "nullable": (["ts TIMESTAMP"], None, ["ts TIMESTAMP NULL DEFAULT NULL"]),
        "nullable with a precision": (["ts TIMESTAMP(3)"], None, ["ts TIMESTAMP(3) NULL DEFAULT NULL"]),
        "says NULL": (["ts TIMESTAMP NULL"], None, ["ts TIMESTAMP NULL"]),
        "NOT NULL": (["ts TIMESTAMP NOT NULL"], None, ["ts TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP"]),
        "lower case": (["ts timestamp not null"], None, ["ts timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP"]),
        "NOT NULL, precision 0 has no fractional part": (
            ["ts TIMESTAMP(0) NOT NULL"], None, ["ts TIMESTAMP(0) NOT NULL DEFAULT CURRENT_TIMESTAMP"]
        ),
        "NOT NULL keeps the words around it": (
            ["ts TIMESTAMP COMMENT 'null' NOT NULL"], None, ["ts TIMESTAMP COMMENT 'null' NOT NULL DEFAULT CURRENT_TIMESTAMP"]
        ),
        "NOT NULL with a comment between the words": (
            ["ts TIMESTAMP /* c */ NOT /* d */ NULL"], None, ["ts TIMESTAMP /* c */ NOT NULL DEFAULT CURRENT_TIMESTAMP"]
        ),
        "key written on the column": (
            ["ts TIMESTAMP PRIMARY KEY"], None, ["ts TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP PRIMARY KEY"]
        ),
        "NOT NULL key with a precision": (
            ["ts TIMESTAMP(6) NOT NULL PRIMARY KEY"], None, ["ts TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) PRIMARY KEY"]
        ),
        "key written as a table constraint": (
            ["ts TIMESTAMP", "PRIMARY KEY (ts)"],
            None,
            ["ts TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP", "PRIMARY KEY (ts)"],
        ),
        "key named by the caller": (["ts TIMESTAMP"], ["ts"], ["ts TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP"]),
        "key named by the caller, quoted and in another case": (
            ["ts TIMESTAMP"], ["`TS`"], ["ts TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP"]
        ),
        "another column is the key": (["ts TIMESTAMP", "k INT"], ["k"], ["ts TIMESTAMP NULL DEFAULT NULL", "k INT"]),
        "has a default": (["ts TIMESTAMP DEFAULT NULL"], None, ["ts TIMESTAMP DEFAULT NULL"]),
        "has a default value": (
            ["ts TIMESTAMP NOT NULL DEFAULT '2020-01-01 00:00:00'"], None, ["ts TIMESTAMP NOT NULL DEFAULT '2020-01-01 00:00:00'"]
        ),
        "has ON UPDATE": (["ts TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"], None, ["ts TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"]),
        "is generated by AS": (["ts TIMESTAMP AS (NOW()) VIRTUAL"], None, ["ts TIMESTAMP AS (NOW()) VIRTUAL"]),
        "is GENERATED": (["ts TIMESTAMP GENERATED ALWAYS AS (NOW())"], None, ["ts TIMESTAMP GENERATED ALWAYS AS (NOW())"]),
        "comment that says not null": (["ts TIMESTAMP COMMENT 'not null'"], None, ["ts TIMESTAMP NULL DEFAULT NULL COMMENT 'not null'"]),
        "trailing line comment": (["ts TIMESTAMP -- c", "x INT"], None, ["ts TIMESTAMP NULL DEFAULT NULL -- c", "x INT"]),
        "named like a command": (["`execute` TIMESTAMP"], None, ["`execute` TIMESTAMP NULL DEFAULT NULL"]),
        "named like a command, NOT NULL": (
            ["`execute` TIMESTAMP NOT NULL"], None, ["`execute` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP"]
        ),
        "named like a command, bare": (["execute TIMESTAMP"], None, ["execute TIMESTAMP NULL DEFAULT NULL"]),
        "named like a constraint": (["`unique` TIMESTAMP"], None, ["`unique` TIMESTAMP NULL DEFAULT NULL"]),
        "named like the type": (["timestamp TIMESTAMP"], None, ["timestamp TIMESTAMP NULL DEFAULT NULL"]),
        "other types are not touched": (["ts DATETIME", "d DATE"], None, ["ts DATETIME", "d DATE"]),
        "a type that only starts like it": (["ts TIMESTAMPTZ"], None, ["ts TIMESTAMPTZ"]),
        "a column that is not the TIMESTAMP one": (
            ["ts INT NOT NULL", "u TIMESTAMP NOT NULL"],
            None,
            ["ts INT NOT NULL", "u TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP"],
        ),
        "table constraints are not columns": (
            ["UNIQUE (ts)", "ts TIMESTAMP", "KEY k (ts)"],
            None,
            ["UNIQUE (ts)", "ts TIMESTAMP NULL DEFAULT NULL", "KEY k (ts)"],
        ),
    }

    def test_every_timestamp_column_says_what_it_holds(self) -> None:
        host = _MysqlDdlHost()
        for label, (lines, pk_cols, want) in self.CASES.items():
            with self.subTest(label):
                ddl = host._create_table_ddl("t", list(lines), pk_cols=pk_cols)
                self.assertEqual(ddl, "CREATE TABLE t (\n    " + ",\n    ".join(want) + "\n) ENGINE=InnoDB;")


# Where a name is emitted: a statement per position, `{w}` the word. The statements only need to parse (error
# 1064 is a syntax error), so the objects they name need not exist.
MYSQL_NAME_POSITIONS: Dict[str, str] = {
    "column definition": "CREATE TABLE pt_probe (id INT, {w} INT)",
    "select list, where, group by": "SELECT {w}, s.{w} FROM (SELECT 1 AS {w}) AS s WHERE {w} = 1 GROUP BY {w}, s.{w}",
    "table name": "CREATE TABLE {w} (id INT)",
    "view name": "CREATE VIEW {w} AS SELECT 1 AS a",
    "derived table alias": "SELECT {w}.id FROM (SELECT 1 AS id) AS {w}",
    "table alias": "SELECT 1 FROM pt_probe AS {w}",
    "qualified column": "SELECT {w}.{w} FROM (SELECT 1 AS {w}) AS {w}",
    "update": "UPDATE pt_probe SET {w} = {w} + 1 WHERE {w} IS NOT NULL",
    "insert": "INSERT INTO pt_probe ({w}, id) VALUES (1, 2)",
    "index": "CREATE INDEX {w} ON pt_probe ({w})",
    "expression arguments": "SELECT MAX({w}), COUNT({w}), {w} + 1 FROM (SELECT 1 AS {w}) AS s",
    "output alias": "SELECT COUNT(*) AS {w} FROM (SELECT 1) AS s",
    "common table expression": "WITH {w} AS (SELECT 1 AS a) SELECT a FROM {w}",
    "insert into a table": "INSERT INTO {w} VALUES (1)",
}


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "bare_unsafe_words.json"
_FAMILY_DIALECT = {"mysql": Dialect.MYSQL, "mariadb": Dialect.MYSQL, "postgres": Dialect.POSTGRES, "sqlite": Dialect.SQLITE}


def measured_bare_unsafe_words() -> Dict[str, Dict[str, Any]]:
    """``product:exact server version`` (PostgreSQL ``15.20``, MariaDB ``10.11.20``) -> the words that very version
    rejected as a bare name in some position (`MYSQL_NAME_POSITIONS`, `PG_NAME_POSITIONS`,
    `SQLITE_NAME_POSITIONS`). A patch release can make a word reserved or free again, so a record is a fact about
    its own version only."""
    return json.loads(FIXTURE.read_text())["engines"]


def _release(key: str) -> str:
    """``product:major.minor`` (PostgreSQL: ``product:major``) of a fixture key ``product:version``."""
    product, version = key.split(":")
    return f"{product}:{version.split('.')[0] if product == 'postgres' else '.'.join(version.split('.')[:2])}"


def _record_measurement(product: str, version: str, rejected: Mapping[str, str]) -> None:
    """Appends what a native probe measured to the file named by ``MATVIEW_RECORD_BARE_UNSAFE`` (one JSON line per
    server, ``{"key": "product:version", "words": [...]}``), the input for adding that version to
    ``fixtures/bare_unsafe_words.json``; does nothing when it is not set."""
    target = os.environ.get("MATVIEW_RECORD_BARE_UNSAFE")
    if target:
        with open(target, "a") as out:
            out.write(json.dumps({"key": f"{product}:{version}", "words": sorted(rejected)}) + "\n")


def _measured_for(product: str, version: str) -> Optional[List[str]]:
    """The words recorded for exactly this server version; None when this version was never measured (a newer
    patch release of a measured one included: the record says nothing about it)."""
    entry = measured_bare_unsafe_words().get(f"{product}:{version}")
    return entry["words"] if entry else None


class MeasuredBareUnsafeWords(unittest.TestCase):
    """What real servers rejected, recorded in ``fixtures/bare_unsafe_words.json`` by the native tests'
    own probes: every such word is quoted by matview, in whatever spelling it is given. Independent of
    `reserved_words.py`: the facts come from the servers, the list is only checked against them."""

    def test_every_word_a_server_rejected_is_quoted_in_every_spelling(self) -> None:
        for key, entry in measured_bare_unsafe_words().items():
            dialect = _FAMILY_DIALECT[key.split(":")[0]]
            for word in entry["words"]:
                for spelling in {word, word.upper(), word.capitalize()}:
                    with self.subTest(server=key, word=spelling):
                        self.assertNotEqual(quote_sql_identifier(spelling, dialect), spelling)

    def test_the_fixture_records_each_engine_that_was_measured(self) -> None:
        self.assertEqual(
            sorted({_release(key) for key in measured_bare_unsafe_words()}),
            sorted(
                ["mariadb:10.11", "mariadb:11.4", "mariadb:11.8", "mariadb:12.3", "mariadb:13.1", "mysql:8.4", "mysql:9.7",
                 "mysql:26.10", "postgres:15", "postgres:18", "postgres:19", "sqlite:3.46"]
            ),
        )
        for key, entry in measured_bare_unsafe_words().items():
            self.assertEqual(entry["words"], sorted(set(entry["words"])), key)
            self.assertGreater(len(entry["words"]), 50, key)

    def test_a_record_is_a_fact_about_its_own_version_only(self) -> None:
        """The native tests check that the server still rejects what its version's record lists. A patch release
        of the same release (10.11.19 -> 10.11.20 made ``row_number`` a plain name) is another version: it is
        checked against its own record, or against none."""
        for key, entry in measured_bare_unsafe_words().items():
            product, version = key.split(":")
            with self.subTest(key=key):
                self.assertEqual(_measured_for(product, version), entry["words"])
                self.assertIsNone(_measured_for(product, version + ".9999"))
                self.assertIsNone(_measured_for(product, "0." + version))


def _native_names(dsn: str) -> List[str]:
    """The generated list plus every word the MySQL/MariaDB server itself lists."""
    import pymysql

    parsed = urlparse(dsn)
    conn = pymysql.connect(
        host=parsed.hostname or "127.0.0.1", port=parsed.port or 3306, user=parsed.username or "root",
        password=parsed.password or "", database=parsed.path.lstrip("/") or None,
    )
    try:
        cur = conn.cursor()
        try:
            cur.execute("SELECT WORD FROM information_schema.KEYWORDS")
            engine_words = [str(r[0]) for r in cur.fetchall()]
        except pymysql.err.Error:  # MariaDB has no such table
            engine_words = []
    finally:
        conn.close()
    names = {w.lower() for w in engine_words if _WORD.fullmatch(w) and len(w) <= 60} | {*KEYWORDS, *KNOWN_BAD}
    return sorted(names - {"id"})  # `id` is the tests' own primary-key column


def mysql_dsn() -> Optional[str]:
    return os.environ.get("MYSQL_DSN") or None


class MysqlServerMixin:
    """A native MySQL/MariaDB connection whose TIMESTAMP columns behave as on servers configured for the legacy
    implicit defaults (``explicit_defaults_for_timestamp=OFF``), and the live-view comparison helpers."""

    _pymysql: Any
    _conn_args: Dict[str, Any]
    names: List[str]

    @classmethod
    def setUpClass(cls) -> None:
        import pymysql

        cls._pymysql = pymysql
        parsed = urlparse(mysql_dsn() or "")
        cls._conn_args = dict(
            host=parsed.hostname or "127.0.0.1", port=parsed.port or 3306, user=parsed.username or "root",
            password=parsed.password or "", database=parsed.path.lstrip("/") or None, charset="utf8mb4",
        )
        cls.names = _native_names(mysql_dsn() or "")

    def _connect(self) -> Any:
        conn = self._pymysql.connect(autocommit=False, **self._conn_args)
        conn.cursor().execute("SET SESSION explicit_defaults_for_timestamp = OFF")
        return conn

    def _equal(self, cur: Any, mv: str, live: str, tag: str) -> None:
        cur.execute(f"SELECT * FROM {mv}")
        got = sorted(cur.fetchall(), key=repr)
        cur.execute(live)
        want = sorted(cur.fetchall(), key=repr)
        unittest.TestCase().assertEqual(got, want, tag)

    def _drop(self, mgr: Any, cur: Any, view: str) -> None:
        try:
            mgr.drop_view(view)
        except Exception:  # noqa: BLE001 - cleanup of a view that may not have registered
            pass
        cur.execute("DROP TABLE IF EXISTS kw_t")


def sqlite_library_keywords() -> List[str]:
    """Every keyword SQLite itself knows (``sqlite3_keyword_name``), when the linked library can be asked;
    empty otherwise (the sqlglot words are still measured)."""
    import ctypes
    import ctypes.util

    for name in (ctypes.util.find_library("sqlite3"), "libsqlite3.so.0", None):
        try:
            lib = ctypes.CDLL(name)
            count = lib.sqlite3_keyword_count()
        except (OSError, AttributeError):
            continue
        out: List[str] = []
        text, length = ctypes.c_char_p(), ctypes.c_int()
        lib.sqlite3_keyword_name.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_int)]
        for index in range(count):
            lib.sqlite3_keyword_name(index, ctypes.byref(text), ctypes.byref(length))
            out.append((text.value or b"")[: length.value].decode().lower())
        return out
    return []


SQLITE_NAME_POSITIONS: Dict[str, Tuple[str, ...]] = {
    "column": (
        "CREATE TABLE pt ({w} INT)",
        "INSERT INTO pt ({w}) VALUES (1)",
        "SELECT {w}, pt.{w} FROM pt WHERE {w} = 1 GROUP BY {w}",
        "UPDATE pt SET {w} = {w} + 1",
        "CREATE INDEX pt_i ON pt ({w})",
    ),
    "table alias": ("CREATE TABLE pt (a INT)", "SELECT {w}.a FROM pt AS {w} WHERE {w}.a = 1"),
    "table name": ("CREATE TABLE {w} (a INT)", "INSERT INTO {w} VALUES (1)", "SELECT a FROM {w}"),
    "index name": ("CREATE TABLE pt (a INT)", "CREATE INDEX {w} ON pt (a)"),
    "view name": ("CREATE TABLE pt (a INT)", "CREATE VIEW {w} AS SELECT a FROM pt"),
    "common table expression": ("WITH {w} AS (SELECT 1 AS a) SELECT a FROM {w}",),
}


class NativeSqlite(unittest.TestCase):
    def test_every_word_sqlite_rejects_as_a_bare_name_is_quoted(self) -> None:
        """Measured on the SQLite under test, in every position a name is emitted in, for every word sqlglot
        knows and every word the library itself lists; every word the fixture recorded for this version still
        is rejected."""
        rejected: Dict[str, str] = {}
        for word in sorted({*KEYWORDS, *KNOWN_BAD, *sqlite_library_keywords()}):
            for position, statements in SQLITE_NAME_POSITIONS.items():
                conn = sqlite3.connect(":memory:")
                try:
                    for stmt in statements:
                        conn.execute(stmt.format(w=word))
                except sqlite3.Error as exc:
                    if "syntax error" in str(exc):
                        rejected[word] = position
                finally:
                    conn.close()
                if word in rejected:
                    break
        _record_measurement("sqlite", sqlite3.sqlite_version, rejected)
        self.assertGreater(len(rejected), 40)
        self.assertEqual(
            {w: p for w, p in rejected.items() if quote_sql_identifier(w, Dialect.SQLITE) == w}, {},
            "SQLite rejects these as bare names but matview emits them bare",
        )
        recorded = _measured_for("sqlite", sqlite3.sqlite_version)
        if recorded is not None:
            self.assertEqual(sorted(set(recorded) - set(rejected)), [], f"{sqlite3.sqlite_version}: recorded words accepted")



PG_NAME_POSITIONS: Dict[str, Tuple[str, ...]] = {
    "column": (
        "CREATE TEMP TABLE pt_probe (id int, {w} int)",
        "SELECT {w}, s.{w} FROM (SELECT 1 AS {w}) AS s WHERE {w} = 1 GROUP BY {w}, s.{w}",
        "UPDATE pt_probe SET {w} = {w} + 1 WHERE {w} IS NOT NULL",
        "INSERT INTO pt_probe ({w}, id) VALUES (1, 2)",
        "CREATE INDEX {w}_i ON pt_probe ({w})",
        "SELECT MAX({w}), COUNT({w}), {w} + 1 FROM (SELECT 1 AS {w}) AS s",
        "SELECT COUNT(*) AS {w} FROM (SELECT 1) AS s",
    ),
    "table alias": ("SELECT {w}.id FROM (SELECT 1 AS id) AS {w}", "SELECT 1 FROM pt_probe AS {w}"),
    "table name": ("CREATE TEMP TABLE {w} (id int)",),
    "view name": ("CREATE TEMP VIEW {w} AS SELECT 1 AS a",),
    "index name": ("CREATE INDEX {w} ON pt_probe (id)",),
    "common table expression": ("WITH {w} AS (SELECT 1 AS a) SELECT a FROM {w}", "INSERT INTO {w} VALUES (1)"),
}


@unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN not set (native PostgreSQL only)")
class NativePostgres(unittest.TestCase):
    def test_every_word_the_server_rejects_as_a_bare_name_is_quoted(self) -> None:
        """Measured on the server under test, for every word it lists (``pg_get_keywords()``)
        and the known-bad ones: SQLSTATE 42601 is a syntax error (other errors are about objects that need not exist)."""
        import psycopg2

        conn = psycopg2.connect(os.environ["POSTGRES_DSN"])
        conn.autocommit = True
        cur = conn.cursor()
        try:
            cur.execute("SELECT word FROM pg_get_keywords()")
            listed = {str(r[0]).lower() for r in cur.fetchall()}
            self.assertGreater(len(listed), 300, "the server lists its keywords")
            rejected: Dict[str, str] = {}
            for word in sorted({*listed, *KNOWN_BAD} - {"id"}):
                if not _WORD.fullmatch(word) or word != word.lower():
                    continue
                for position, statements in PG_NAME_POSITIONS.items():
                    cur.execute("DISCARD TEMP")
                    cur.execute("CREATE TEMP TABLE pt_probe (id int, v int)")
                    for stmt in statements:
                        try:
                            cur.execute(stmt.format(w=word))
                        except psycopg2.Error as exc:
                            if exc.pgcode == "42601":
                                rejected[word] = position
                                break
                    if word in rejected:
                        break
            cur.execute("SHOW server_version")
            version = str(cur.fetchone()[0])
        finally:
            conn.close()
        _record_measurement("postgres", version.split()[0], rejected)
        self.assertGreater(len(rejected), 50, "the probe found the server's reserved words")
        self.assertEqual(
            {w: p for w, p in rejected.items() if quote_sql_identifier(w, Dialect.POSTGRES) == w}, {},
            "the server rejects these as bare names but matview emits them bare",
        )
        recorded = _measured_for("postgres", version.split()[0])
        if recorded is not None:
            self.assertEqual(sorted(set(recorded) - set(rejected)), [], f"{version}: recorded words the server accepts")


@unittest.skipUnless(mysql_dsn(), "MYSQL_DSN not set (native MySQL/MariaDB only)")
class NativeMysql(MysqlServerMixin, unittest.TestCase):
    """MySQL/MariaDB: the materialized view equals the live view for every keyword-named column."""

    def test_every_word_the_server_rejects_as_a_bare_name_is_quoted(self) -> None:
        """Measured on the server under test, in every position a name is emitted in: PREPARE parses without
        executing, error 1064 is a syntax error (other errors are about objects that need not exist). Every
        word it rejects is quoted by matview, and every word the fixture recorded for this version still is
        rejected (so that the fixture holds facts)."""
        conn = self._connect()
        cur = conn.cursor()
        rejected: Dict[str, str] = {}
        try:
            cur.execute("SELECT VERSION()")
            version = str(cur.fetchone()[0])
            for word in self.names:
                for position, stmt in MYSQL_NAME_POSITIONS.items():
                    try:
                        cur.execute("PREPARE p FROM %s", (stmt.format(w=word),))
                        cur.execute("DEALLOCATE PREPARE p")
                    except self._pymysql.err.Error as exc:
                        if exc.args[0] == 1064:
                            rejected[word] = position
                            break
        finally:
            conn.close()
        product = "mariadb" if "mariadb" in version.lower() else "mysql"
        _record_measurement(product, version.split("-")[0], rejected)
        self.assertGreater(len(rejected), 200, "the probe found the server's reserved words")
        self.assertEqual(
            {w: p for w, p in rejected.items() if quote_sql_identifier(w, Dialect.MYSQL) == w}, {},
            "the server rejects these as bare names but matview emits them bare",
        )
        recorded = _measured_for("mariadb" if "mariadb" in version.lower() else "mysql", version.split("-")[0])
        if recorded is not None:
            self.assertEqual(sorted(set(recorded) - set(rejected)), [], f"{version}: recorded words the server accepts")

    def _check_timestamp_columns(self, chunk: Sequence[str], tag: str) -> None:
        """NULL stays NULL in a nullable TIMESTAMP(3)/DATETIME(3) column named by every word of `chunk`."""
        conn = self._connect()
        cur = conn.cursor()
        cur.execute("DROP TABLE IF EXISTS kw_t")
        decls = [f"`{n}` TIMESTAMP(3) NULL" if i % 2 == 0 else f"`{n}` DATETIME(3) NULL" for i, n in enumerate(chunk)]
        cur.execute(f"CREATE TABLE kw_t (id INT PRIMARY KEY, {', '.join(decls)}) ENGINE=InnoDB")
        conn.commit()
        keys = ", ".join(f"`{n}`" for n in chunk)
        live = f"SELECT id, {keys} FROM kw_t"
        mgr = MaterializedViewManager(conn, dialect=Dialect.MYSQL, ignore_limitations=True)
        try:
            cur.execute("INSERT INTO kw_t (id) VALUES (1)")  # every keyword-named column NULL
            cur.execute(
                f"INSERT INTO kw_t (id, `{chunk[0]}`, `{chunk[1]}`) VALUES (2, '2024-01-02 03:04:05.678', '2024-05-06 07:08:09.123')"
            )
            conn.commit()
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                mgr.register_view(f"CREATE VIEW kw_v AS {live};")
            self._equal(cur, "kw_v", live, f"{tag} populated")
            cur.execute("INSERT INTO kw_t (id) VALUES (3)")
            cur.execute(f"UPDATE kw_t SET `{chunk[0]}` = NULL WHERE id = 2")
            cur.execute(f"UPDATE kw_t SET `{chunk[1]}` = '2020-02-02 02:02:02.002' WHERE id = 1")
            conn.commit()
            self._equal(cur, "kw_v", live, f"{tag} after DML")
        finally:
            conn.rollback()
            self._drop(mgr, cur, "kw_v")
            conn.commit()
            conn.close()

    def test_timestamp_columns_named_like_a_command(self) -> None:
        """The audit's repro: sqlglot reads a leading `execute`/`prepare` as a command and swallows the rest of the
        column definition (`call` and `optimize` are reserved words, so they were always quoted)."""
        self._check_timestamp_columns(["execute", "prepare"], "commands")

    def test_timestamp_columns_named_like_keywords(self) -> None:
        for chunk_no, chunk in enumerate(_chunks(self.names, 90)):
            self._check_timestamp_columns(chunk, f"chunk {chunk_no}")


if __name__ == "__main__":
    unittest.main()

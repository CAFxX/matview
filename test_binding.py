#!/usr/bin/env python3
"""Engine-native binder (``matview.binding``, roadmap step M1, shadow mode).

1. Contract, per engine (SQLite always; PostgreSQL with POSTGRES_DSN;
   MySQL/MariaDB with MYSQL_DSN, detected from the server): the bound output
   names equal those of the engine's own view over the definition read
   independently (``information_schema``/``pg_attribute`` of a view the test
   creates on the caller's connection) and the result names of running the
   SELECT directly; star expansion, USING/NATURAL, CTE shadowing, quoting,
   comments, long identifiers and nested views; nothing is left behind after
   success, rejection, a mid-bind failure, a simulated client crash or
   concurrent binds; the caller's connection, transaction and session are
   untouched; registration-session settings are honoured; missing privileges
   are an explicit ``CannotBind``.
2. Spelling invariance (metamorphic): equivalent spellings of a definition
   (quoting, keyword case, comments, MySQL executable comments, CTE shadowing
   a base table, ON/USING/NATURAL) bind to the same outputs and reads.
3. Shadow comparison with the current Python model over the corpora (the
   schema-aware AST fuzzer, spelling variants, the native result-type corpus
   and hand-written adversarial views): output names/order, base tables, the
   columns the model watches, and the reader view's native types and
   collations against the bound (= live view) ones. Disagreements are
   counted per class and engine (printed; JSON to MATVIEW_BINDING_REPORT).
   The comparison registers one view per case serially, so a run compares a
   sample unless MATVIEW_BINDING_SHADOW_FULL is set (the deferred workflow).
   Real current defects found this way are pinned in ``KnownModelDefects``,
   which asserts the observed divergence, and listed in TODO.md.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sqlite3
import sys
import threading
import unittest
import uuid
import warnings
from collections import Counter
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, cast
from unittest import mock
from urllib.parse import urlparse

from sqlglot.dialects.dialect import Dialect as SqlglotDialect
from sqlglot import TokenType

from matview import MaterializedViewManager, binding
from matview.binding import BindFailure, BoundView, CannotBind, RegistrationSession
from matview.binding import _mysql as binding_mysql
from matview.dialects.base import DialectBaseMixin
from matview_sync import Dialect, UnsupportedMaterializedViewError, generate_materialized_view

REPORT_ENV = "MATVIEW_BINDING_REPORT"
SHADOW_FULL_ENV = "MATVIEW_BINDING_SHADOW_FULL"
SHADOW_SAMPLE_STRIDE = 32


# --------------------------------------------------------------------------
# Engine harnesses
# --------------------------------------------------------------------------


class Harness:
    """One engine under test: a caller connection holding the fixture schema
    and a ``connect`` callable for the binder's owned connections."""

    engine: str  # sqlite / postgres / mysql / mariadb
    label: str
    sg: str  # sqlglot dialect
    q: str  # identifier quote

    def caller(self) -> Any:
        raise NotImplementedError

    def connect(self) -> Any:
        raise NotImplementedError

    def owned(self) -> Optional[Callable[[], Any]]:
        return self.connect

    def run(self, conn: Any, stmt: str) -> List[Tuple[Any, ...]]:
        cur = conn.cursor()
        try:
            cur.execute(stmt)
            return list(cur.fetchall()) if cur.description else []
        finally:
            cur.close()

    def leftovers(self) -> List[str]:
        """Names of bind objects visible anywhere on the server."""
        raise NotImplementedError

    def live_view_outputs(self, select: str) -> List[Tuple[str, str, Optional[str]]]:
        """(name, native type, collation) of a view the test itself creates on
        a test connection: the independent oracle for bound outputs."""
        raise NotImplementedError

    def reader_outputs(self, plan: Any) -> List[Tuple[str, str, Optional[str]]]:
        """(name, native type, collation) of the model's reader view, installed
        from the plan's DDL on a test connection and removed again."""
        raise NotImplementedError

    def direct_names(self, select: str) -> List[str]:
        conn = self.caller()
        try:
            cur = conn.cursor()
            cur.execute(select)
            names = [d[0] for d in cur.description]
            cur.fetchall()
            cur.close()
            return names
        finally:
            self.release(conn)

    def release(self, conn: Any) -> None:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()

    def ident(self, name: str) -> str:
        return self.q + name.replace(self.q, self.q * 2) + self.q


class SQLiteHarness(Harness):
    engine = "sqlite"
    sg = "sqlite"
    q = '"'

    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.label = f"sqlite {sqlite3.sqlite_version}"

    def caller(self) -> Any:
        return self.conn

    def connect(self) -> Any:
        return sqlite3.connect(":memory:", isolation_level=None)

    def owned(self) -> Optional[Callable[[], Any]]:
        return None  # the binder's default private database

    def release(self, conn: Any) -> None:
        pass  # the shared in-memory database must survive

    def leftovers(self) -> List[str]:
        return [r[0] for r in self.conn.execute(
            "SELECT name FROM sqlite_temp_schema WHERE name LIKE '\\_\\_matview\\_bind%' ESCAPE '\\' "
            "UNION ALL SELECT name FROM sqlite_schema WHERE name LIKE '\\_\\_matview\\_bind%' ESCAPE '\\'")]

    def _xinfo(self, schema: str, name: str) -> List[Tuple[str, str, Optional[str]]]:
        return [(str(r[1]), str(r[2] or ""), None)
                for r in self.conn.execute(f"PRAGMA {schema}.table_xinfo({self.ident(name)})")]

    def live_view_outputs(self, select: str) -> List[Tuple[str, str, Optional[str]]]:
        name = f"m1live_{uuid.uuid4().hex[:8]}"
        self.conn.execute(f"CREATE VIEW {name} AS {select}")
        try:
            return self._xinfo("main", name)
        finally:
            self.conn.execute(f"DROP VIEW {name}")

    def reader_outputs(self, plan: Any) -> List[Tuple[str, str, Optional[str]]]:
        self.conn.execute("SAVEPOINT m1_reader")
        try:
            self.conn.execute(plan.backing_table_ddl)
            target = plan.backing_table_name
            if plan.reader_view_ddl:
                self.conn.execute(plan.reader_view_ddl)
                target = plan.db_view_name
            out = self._xinfo("main", target)
            return [o for o in out if o[0] in set(plan.user_columns)] if not plan.reader_view_ddl else out
        finally:
            self.conn.execute("ROLLBACK TO m1_reader")
            self.conn.execute("RELEASE m1_reader")


class PostgresHarness(Harness):
    engine = "postgres"
    sg = "postgres"
    q = '"'

    def __init__(self, dsn: str) -> None:
        import psycopg2

        self._psycopg2 = psycopg2
        self.dsn = dsn
        c = self.connect()
        self.label = "postgres " + str(self.run(c, "SHOW server_version")[0][0]).split()[0]
        c.close()

    def connect(self) -> Any:
        return self._psycopg2.connect(self.dsn)

    def caller(self) -> Any:
        return self.connect()

    def leftovers(self) -> List[str]:
        c = self.connect()
        try:
            return [r[0] for r in self.run(c, "SELECT relname FROM pg_class WHERE relname LIKE '\\_\\_matview\\_bind%'")]
        finally:
            c.close()

    def _attrs(self, cur: Any, rel: str, only: Optional[Sequence[str]] = None) -> List[Tuple[str, str, Optional[str]]]:
        cur.execute(
            "SELECT attname, format_type(atttypid, atttypmod), CASE WHEN attcollation = 0 THEN NULL "
            "WHEN attcollation = 'pg_catalog.default'::regcollation THEN 'default' "
            "ELSE attcollation::regcollation::text END FROM pg_attribute "
            "WHERE attrelid = to_regclass(%s) AND attnum > 0 AND NOT attisdropped ORDER BY attnum", (rel,))
        rows = [(str(a), str(b), c) for a, b, c in cur.fetchall()]
        return [r for r in rows if only is None or r[0] in only]

    def live_view_outputs(self, select: str) -> List[Tuple[str, str, Optional[str]]]:
        c = self.connect()
        try:
            cur = c.cursor()
            name = f"m1live_{uuid.uuid4().hex[:8]}"
            cur.execute(f"CREATE VIEW {name} AS {select}")
            return self._attrs(cur, name)
        finally:
            c.rollback()
            c.close()

    def reader_outputs(self, plan: Any) -> List[Tuple[str, str, Optional[str]]]:
        c = self.connect()
        try:
            cur = c.cursor()
            cur.execute(plan.backing_table_ddl)
            if plan.reader_view_ddl:
                cur.execute(plan.reader_view_ddl)
                return self._attrs(cur, self.ident(plan.db_view_name))
            return self._attrs(cur, self.ident(plan.backing_table_name), list(plan.user_columns))
        finally:
            c.rollback()
            c.close()


class MySQLHarness(Harness):
    sg = "mysql"
    q = "`"

    def __init__(self, dsn: str) -> None:
        import pymysql

        self._pymysql = pymysql
        parsed = urlparse(dsn)
        self.kw = dict(host=parsed.hostname or "127.0.0.1", port=parsed.port or 3306,
                       user=parsed.username or "root", password=parsed.password or "",
                       database=parsed.path.lstrip("/") or None)
        c = self.connect()
        version = str(self.run(c, "SELECT VERSION()")[0][0])
        c.close()
        self.engine = "mariadb" if "mariadb" in version.lower() else "mysql"
        self.label = f"{self.engine} {version.split('-')[0]}"

    def connect(self) -> Any:
        return self._pymysql.connect(autocommit=False, **self.kw)

    def caller(self) -> Any:
        return self.connect()

    def leftovers(self) -> List[str]:
        c = self.connect()
        try:
            return [str(r[0]) for r in self.run(
                c, "SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME LIKE '\\_\\_matview\\_bind%'")]
        finally:
            c.close()

    def _columns(self, cur: Any, rel: str, only: Optional[Sequence[str]] = None) -> List[Tuple[str, str, Optional[str]]]:
        """The columns' types as MySQL 8 lists them on both engines: MariaDB
        also lists an integer's display width and a `/* mariadb-5.3 */`
        storage mark, neither of which changes a value read."""
        cur.execute("SELECT COLUMN_NAME, DATA_TYPE, COLUMN_TYPE, COLLATION_NAME FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION", (rel,))
        rows = []
        for name, data_type, column_type, coll in cur.fetchall():
            ty = str(column_type).removesuffix(" /* mariadb-5.3 */")
            words = ty.split()
            if str(data_type) in self._WIRE_INTEGERS.values() and "zerofill" not in words and words[0] != "tinyint(1)":
                ty = " ".join([str(data_type), *words[1:]])
            rows.append((str(name), ty, None if coll is None else str(coll)))
        return [r for r in rows if only is None or r[0] in only]

    # MySQL/MariaDB wire codes of the integer types: a read of a view can
    # return another integer type than its catalog lists (BIGINT for integer
    # arithmetic and literals, MAX over a CTE column).
    _WIRE_INTEGERS = {1: "tinyint", 2: "smallint", 9: "mediumint", 3: "int", 8: "bigint", 13: "year"}

    def live_view_outputs(self, select: str) -> List[Tuple[str, str, Optional[str]]]:
        """The live view's columns: names and collations from its catalog,
        integer types as a read of it returns them."""
        c = self.connect()
        name = f"m1live_{uuid.uuid4().hex[:8]}"
        try:
            cur = c.cursor()
            cur.execute(f"CREATE VIEW {name} AS {select}")
            rows = self._columns(cur, name)
            cur.execute(f"SELECT * FROM {name} LIMIT 0")
            out = []
            for (col, ty, coll), desc, field in zip(rows, cur.description, cur._result.fields):
                read = self._WIRE_INTEGERS.get(desc[1])
                if read is not None and ty.split("(")[0].split()[0] in (*self._WIRE_INTEGERS.values(), "bit") \
                        and ty.split("(")[0].split()[0] != read:
                    ty = f"{read} unsigned" if read != "year" and field.flags & 32 else read
                out.append((col, ty, coll))
            return out
        finally:
            c.cursor().execute(f"DROP VIEW IF EXISTS {name}")
            c.close()

    def reader_outputs(self, plan: Any) -> List[Tuple[str, str, Optional[str]]]:
        c = self.connect()
        cur = c.cursor()
        try:
            cur.execute(plan.backing_table_ddl)
            if plan.reader_view_ddl:
                cur.execute(plan.reader_view_ddl)
                return self._columns(cur, plan.db_view_name)
            return self._columns(cur, plan.backing_table_name, list(plan.user_columns))
        finally:
            if plan.reader_view_ddl:
                cur.execute(f"DROP VIEW IF EXISTS {self.ident(plan.db_view_name)}")
            cur.execute(f"DROP TABLE IF EXISTS {self.ident(plan.backing_table_name)}")
            c.close()


def _harnesses() -> List[Harness]:
    out: List[Harness] = [SQLiteHarness()]
    if os.environ.get("POSTGRES_DSN"):
        out.append(PostgresHarness(os.environ["POSTGRES_DSN"]))
    if os.environ.get("MYSQL_DSN"):
        out.append(MySQLHarness(os.environ["MYSQL_DSN"]))
    return out


HARNESSES: List[Harness] = []

# Fixture schema (created on every engine): the AST fuzzer's two tables with a
# foreign key, a plain view over one of them, and the native result-type table.
_FIXTURE = {
    "m1_ta": "CREATE TABLE m1_ta (id INT PRIMARY KEY, g INT, label VARCHAR(20), amount DECIMAL(10,2))",
    "m1_tb": "CREATE TABLE m1_tb (id INT PRIMARY KEY, a_id INT, g INT, qty INT)",
    "m1_rt": ("CREATE TABLE m1_rt (id INT PRIMARY KEY, g INT NOT NULL, i INT, s SMALLINT, b BIGINT, "
              "d DECIMAL(12,3), f DOUBLE{dp}, v VARCHAR(16), c CHAR(3))"),
}
_FIXTURE_VIEWS = {"m1_w": "CREATE VIEW m1_w AS SELECT id, a_id, qty FROM m1_tb"}

# Typed expression corpus salvaged from the closed PR 391
# (test_native_expression_result_types.py): one table per engine family with
# every type the review found mistyped, and expressions over it.
_EXPR_TABLE = {
    "postgres": ("CREATE TABLE m1_x (id int PRIMARY KEY, g int, v int, s2 smallint, bi bigint, n numeric, "
                 "n2 numeric(10,2), h text, vc varchar(5), vu varchar, c3 char(3), d date, ts timestamp, bo boolean, "
                 "j jsonb, js json, ar int[], iv interval)"),
    "mysql": ("CREATE TABLE m1_x (id INT PRIMARY KEY, g INT, v INT, u INT UNSIGNED, ti TINYINT, dc DECIMAL(10,2), "
              "h VARCHAR(300), hb VARCHAR(10) COLLATE utf8mb4_bin, hl VARCHAR(40) CHARACTER SET latin1, tx TEXT, "
              "c3 CHAR(3), d DATE, dt DATETIME, tm TIME, y YEAR, bo BOOLEAN, j JSON, e ENUM('x','y','z'), "
              "bn VARBINARY(4))"),
}
_EXPRS = {
    "postgres": [
        "EXTRACT(YEAR FROM d)", "d + 1", "d - DATE '2024-01-01'", "v / 2", "n / 3", "n2 * n2", "round(n, 1)",
        "trunc(n2)", "floor(n2)", "v + 0.5", "power(v, 2)", "sqrt(v)", "abs(s2)", "s2 + s2", "greatest(n2, v)",
        "coalesce(n2, v)", "CASE WHEN v > 1 THEN v ELSE n2 END", "length(c3)", "c3 || 'x'", "upper(vc)",
        "left(h, 2)", "lpad(h, 4, '*')", "md5(h)", "h || v", "lower(h)", "h", "vu", "upper(vu)", "j -> 'a'",
        "j ->> 'a'", "j #> '{a}'", "js -> 'a'", "ar[1]", "iv * 2", "justify_hours(iv)", "date_trunc('month', ts)",
        "ts::date", "bo", "NOT bo", "v > 1", "v IS DISTINCT FROM 1", "starts_with(h, 'a')", "j @> '{\"a\":1}'",
        "width_bucket(v, 0, 10, 5)", "nullif(v, 1)", "bi / 2", "n::numeric(5,1)", "h::varchar(2)", "vc || vc",
    ],
    "mysql": [
        "DATE(dt)", "HOUR(dt)", "YEAR(d)", "MONTH(d)", "DATE_FORMAT(d, '%Y-%m')", "LEFT(h, 2)", "ROUND(dc, 1)",
        "TRUNCATE(dc, 1)", "FLOOR(dc)", "CEIL(dc)", "SIGN(dc)", "POW(v, 2)", "SQRT(u)", "EXP(0)", "ROUND(v / 3, 2)",
        "IFNULL(v, dc)", "GREATEST(v, dc)", "CONCAT(h, v)", "LENGTH(h)", "SUBSTRING(h, 2)", "LPAD(h, 4, '*')",
        "UPPER(hb)", "LOWER(h)", "h", "tx", "LOWER(tx)", "CONCAT(tx, '|')", "COALESCE(tx, h)", "hl",
        "CONCAT(hl, 'x')", "v DIV 2", "u - 1", "ti + 100", "v / 2", "dc / 3", "dc * dc",
        "DATE_ADD(d, INTERVAL 1 DAY)", "DATEDIFF(d, '2024-01-01')", "LAST_DAY(d)", "TIMESTAMP(d)",
        "JSON_EXTRACT(j, '$.a')", "j->>'$.a'", "v > 1", "v IS NULL", "NOT bo", "NULLIF(v, 1)", "e", "CONCAT(e)",
        "bn", "y", "y + 1", "tm", "TIME_TO_SEC(tm)", "QUARTER(d)", "TO_DAYS(d)", "EXTRACT(YEAR_MONTH FROM d)",
        "BINARY h", "HEX(h)",
    ],
}


def setUpModule() -> None:
    HARNESSES.extend(_harnesses())
    for h in HARNESSES:
        c = h.caller()
        for name in list(_FIXTURE_VIEWS) + list(_FIXTURE):
            kind = "VIEW" if name in _FIXTURE_VIEWS else "TABLE"
            h.run(c, f"DROP {kind} IF EXISTS {name}")
        for ddl in _FIXTURE.values():
            h.run(c, ddl.format(dp=" PRECISION" if h.engine == "postgres" else ""))
        for ddl in _FIXTURE_VIEWS.values():
            h.run(c, ddl)
        family = "mysql" if h.engine == "mariadb" else h.engine
        if family in _EXPR_TABLE:
            h.run(c, "DROP TABLE IF EXISTS m1_x")
            h.run(c, _EXPR_TABLE[family])
        try:
            c.commit()
        except Exception:
            pass
        h.release(c)


def tearDownModule() -> None:
    for h in HARNESSES:
        c = h.caller()
        for name in list(_FIXTURE_VIEWS) + list(_FIXTURE) + ["m1_x"]:
            kind = "VIEW" if name in _FIXTURE_VIEWS else "TABLE"
            h.run(c, f"DROP {kind} IF EXISTS {name}")
        try:
            c.commit()
        except Exception:
            pass
        h.release(c)


def _session(h: Harness) -> RegistrationSession:
    c = h.caller()
    try:
        s = binding.capture_session(c)
    finally:
        h.release(c)
    assert isinstance(s, RegistrationSession), s
    return s


def _bind(h: Harness, select: str, session: Optional[RegistrationSession] = None) -> binding.BindResult:
    return binding.bind_view(session or _session(h), select, h.owned())


def _reads(b: BoundView) -> Set[Tuple[str, Optional[str]]]:
    return {(r.table.lower(), None if r.column is None else r.column.lower()) for r in b.base_reads}


# --------------------------------------------------------------------------
# 1. Contract
# --------------------------------------------------------------------------


def _contract_views(h: Harness) -> List[Tuple[str, str]]:
    """(label, SELECT) exercising name resolution the Python model re-implements."""
    q = h.ident
    long63 = "c" * 63
    long70 = "d" * 70
    views = [
        ("star", "SELECT * FROM m1_ta"),
        ("star_join_using", "SELECT * FROM m1_ta JOIN m1_w USING (id)"),
        ("star_natural", "SELECT * FROM m1_ta NATURAL JOIN m1_tb"),
        ("using_reads_join_columns", "SELECT m1_tb.qty FROM m1_ta JOIN m1_tb USING (g)"),
        ("natural_reads_join_columns", "SELECT m1_tb.qty FROM m1_ta NATURAL JOIN m1_tb"),
        ("left_join_no_columns", "SELECT 1 AS one FROM m1_ta LEFT JOIN m1_tb USING (g)"),
        ("count_star_only", "SELECT COUNT(*) AS n FROM m1_tb"),
        ("cte_shadows_table", "WITH m1_ta AS (SELECT id, g FROM m1_tb) SELECT * FROM m1_ta"),
        ("quoted_mixed_case_alias", f"SELECT id AS {q('MiXed Case')}, g AS {q('a.b')} FROM m1_ta"),
        ("upper_unquoted", "SELECT ID, G AS Grp FROM M1_TA" if h.engine != "mysql" and h.engine != "mariadb"
         else "SELECT ID, G AS Grp FROM m1_ta"),
        ("comments", "SELECT /* c1 */ id -- c2\n , g /* c3 */ FROM m1_ta"),
        ("alias_63", f"SELECT id AS {long63} FROM m1_ta"),
        ("alias_70", f"SELECT id AS {long70} FROM m1_ta"),
        ("nested_plain_view", "SELECT w.a_id, SUM(w.qty) AS s FROM m1_w w GROUP BY w.a_id"),
        ("correlated", "SELECT a.id, (SELECT MAX(b.qty) FROM m1_tb b WHERE b.a_id = a.id) AS mq FROM m1_ta a"),
        ("inner_alias_capture", "SELECT a.id FROM m1_ta a WHERE EXISTS (SELECT 1 FROM m1_tb a WHERE a.g = 1)"),
        ("unaliased_expressions", "SELECT COUNT(*), SUM(qty), g + 1 FROM m1_tb GROUP BY g"),
    ]
    if h.engine != "sqlite":
        # SQLite resolves the inner m1_ta to the CTE itself ("circular reference").
        views.append(("cte_reads_base_of_same_name",
                      "WITH m1_ta AS (SELECT * FROM m1_ta WHERE g > 0) SELECT id FROM m1_ta"))
    if h.engine == "postgres":
        views += [
            ("pg_table_shorthand", "TABLE m1_ta"),
            ("pg_unicode_escape_ident", 'SELECT U&"\\0069d" FROM m1_ta'),
            ("pg_cast_shorthand", "SELECT id::text AS t, amount::numeric(6,1) AS a FROM m1_ta"),
        ]
    if h.engine in ("mysql", "mariadb"):
        views += [
            ("mysql_executable_comment", "SELECT id /*! , g AS g_exec */ FROM m1_ta"),
            ("mysql_versioned_comment", "SELECT id /*!80000 + 1 */ AS v FROM m1_ta"),
        ]
    return views


class BinderContractTests(unittest.TestCase):
    def test_outputs_match_the_engines_own_view_and_direct_query(self) -> None:
        for h in HARNESSES:
            session = _session(h)
            for label, select in _contract_views(h):
                with self.subTest(engine=h.label, view=label):
                    b = binding.bind_view(session, select, h.owned())
                    if label == "alias_70" and h.engine in ("mysql", "mariadb"):
                        # A view column name is at most 64 characters there.
                        assert isinstance(b, CannotBind), b
                        self.assertEqual(b.reason, BindFailure.REJECTED)
                        continue
                    self.assertIsInstance(b, BoundView, str(b))
                    assert isinstance(b, BoundView)
                    live = h.live_view_outputs(select)
                    # SQLite catalogs hold no collation: SQLiteCollationTests.
                    self.assertEqual(
                        [(o.name, o.native_type, None if h.engine == "sqlite" else o.collation) for o in b.outputs],
                        live)
                    # Running the SELECT directly names the same columns,
                    # except where a view must rename (duplicates, MySQL's
                    # generated names): checked separately below.
                    if label not in ("star_join_using", "unaliased_expressions"):
                        self.assertEqual([n.lower() for n in b.output_names],
                                         [n.lower() for n in h.direct_names(select)])
            self.assertEqual(h.leftovers(), [])

    def test_reads_are_exact_for_the_resolution_cases(self) -> None:
        cases = {
            "using_reads_join_columns": {("m1_ta", "g"), ("m1_tb", "g"), ("m1_tb", "qty")},
            "natural_reads_join_columns": {("m1_ta", "id"), ("m1_ta", "g"), ("m1_tb", "id"), ("m1_tb", "g"),
                                           ("m1_tb", "qty")},
            "left_join_no_columns": {("m1_ta", "g"), ("m1_tb", "g")},
            "count_star_only": {("m1_tb", None)},
            "cte_shadows_table": {("m1_tb", "id"), ("m1_tb", "g")},
            # The CTE's * reads every column, used outside it or not (engines record
            # the CTE's target list).
            "cte_reads_base_of_same_name": {("m1_ta", "id"), ("m1_ta", "g"), ("m1_ta", "label"), ("m1_ta", "amount")},
            "correlated": {("m1_ta", "id"), ("m1_tb", "qty"), ("m1_tb", "a_id")},
            "inner_alias_capture": {("m1_ta", "id"), ("m1_tb", "g")},
            "nested_plain_view": {("m1_tb", "a_id"), ("m1_tb", "qty"), ("m1_tb", "id")},
        }
        for h in HARNESSES:
            session = _session(h)
            views = dict(_contract_views(h))
            for label, expected in cases.items():
                if label not in views:
                    continue  # not valid on this engine (see _contract_views)
                with self.subTest(engine=h.label, view=label):
                    b = binding.bind_view(session, views[label], h.owned())
                    assert isinstance(b, BoundView), b
                    got = _reads(b)
                    self.assertEqual(got, expected)
                    self.assertTrue(b.column_reads_complete)
                    if label == "nested_plain_view":
                        self.assertIn(("m1_w", "view"), {(r.name, r.kind) for r in b.relations})

    def test_rejections_are_explicit_and_leave_nothing(self) -> None:
        for h in HARNESSES:
            session = _session(h)
            for select, reason in [
                ("SELECT * FROM m1_no_such_table", BindFailure.REJECTED),
                ("SELECT nosuchcol FROM m1_ta", BindFailure.REJECTED),
                ("SELECT 1; DROP TABLE m1_ta", BindFailure.NOT_ONE_STATEMENT),
                ("SELECT 1; SELECT 2;", BindFailure.NOT_ONE_STATEMENT),
                ("  ;", BindFailure.NOT_ONE_STATEMENT),
            ]:
                with self.subTest(engine=h.label, select=select):
                    b = binding.bind_view(session, select, h.owned())
                    self.assertIsInstance(b, CannotBind)
                    assert isinstance(b, CannotBind)
                    self.assertEqual(b.reason, reason, b.detail)
            ok = binding.bind_view(session, "SELECT id FROM m1_ta;", h.owned())
            self.assertIsInstance(ok, BoundView, "a trailing semicolon is one statement")
            self.assertEqual(h.leftovers(), [])

    def test_a_failure_after_the_view_exists_still_cleans_up(self) -> None:
        for h in HARNESSES:
            session = _session(h)
            module = binding._engine_module(session.engine)
            with self.subTest(engine=h.label), mock.patch.object(
                    module, "_read_back" if h.engine != "postgres" else "_dependencies",
                    side_effect=RuntimeError("injected")):
                b = binding.bind_view(session, "SELECT id FROM m1_ta", h.owned())
                self.assertIsInstance(b, CannotBind)
            self.assertEqual(h.leftovers(), [])

    def test_caller_in_a_transaction_is_not_read(self) -> None:
        for h in HARNESSES:
            if h.engine == "sqlite":
                c = sqlite3.connect(":memory:")  # legacy transaction control
                c.execute("CREATE TABLE t (x INT)")
                c.execute("INSERT INTO t VALUES (1)")  # opens a transaction
            else:
                c = h.caller()
                h.run(c, "INSERT INTO m1_ta (id, g) VALUES (900001, 1)")
            with self.subTest(engine=h.label):
                self.assertTrue(c.in_transaction if h.engine == "sqlite" else True)
                s = binding.capture_session(c)
                self.assertIsInstance(s, CannotBind)
                assert isinstance(s, CannotBind)
                self.assertEqual(s.reason, BindFailure.CALLER_BUSY)
                # The caller's uncommitted work is intact and still its own.
                table = "t" if h.engine == "sqlite" else "m1_ta WHERE id = 900001"
                self.assertEqual(len(h.run(c, f"SELECT * FROM {table}")), 1)
            c.rollback()
            c.close()

    def test_capture_leaves_an_idle_caller_idle_and_its_settings_unchanged(self) -> None:
        from matview.connectivity import dbapi_transaction_state

        for h in HARNESSES:
            if h.engine == "sqlite":
                continue
            c = h.caller()
            if h.engine == "postgres":
                h.run(c, "SET search_path = pg_catalog, public")
                c.commit()
                before = h.run(c, "SHOW search_path")
            else:
                h.run(c, "SET SESSION sql_mode = 'ANSI_QUOTES'")
                before = h.run(c, "SELECT @@SESSION.sql_mode")
            c.commit()
            with self.subTest(engine=h.label):
                self.assertFalse(dbapi_transaction_state(c))
                s = binding.capture_session(c)
                self.assertIsInstance(s, RegistrationSession)
                self.assertFalse(dbapi_transaction_state(c))
                after = h.run(c, "SHOW search_path" if h.engine == "postgres" else "SELECT @@SESSION.sql_mode")
                self.assertEqual(before, after)
            h.release(c)

    def test_registration_session_settings_are_applied(self) -> None:
        for h in HARNESSES:
            if h.engine == "sqlite":
                continue
            c = h.caller()
            with self.subTest(engine=h.label):
                if h.engine == "postgres":
                    schema = f"m1s_{uuid.uuid4().hex[:8]}"
                    h.run(c, f"CREATE SCHEMA {schema}")
                    h.run(c, f"CREATE TABLE {schema}.m1_ta (id BIGINT, only_here TEXT)")
                    c.commit()
                    h.run(c, f"SET search_path = {schema}, public")
                    c.commit()
                    try:
                        s = binding.capture_session(c)
                        assert isinstance(s, RegistrationSession), s
                        b = binding.bind_view(s, "SELECT * FROM m1_ta", h.owned())
                        assert isinstance(b, BoundView), b
                        self.assertEqual(b.output_names, ("id", "only_here"))
                        self.assertEqual({(r.schema, r.name) for r in b.relations}, {(schema, "m1_ta")})
                    finally:
                        h.run(c, "RESET search_path")
                        h.run(c, f"DROP SCHEMA {schema} CASCADE")
                        c.commit()
                else:
                    h.run(c, "SET SESSION sql_mode = CONCAT(@@SESSION.sql_mode, ',ANSI_QUOTES,PIPES_AS_CONCAT')")
                    h.run(c, "SET SESSION div_precision_increment = 9")
                    c.commit()
                    s = binding.capture_session(c)
                    assert isinstance(s, RegistrationSession), s
                    b = binding.bind_view(s, 'SELECT "id" || \'x\' AS cat, "g" / 3 AS q FROM m1_ta', h.owned())
                    assert isinstance(b, BoundView), b
                    types = {o.name: o.native_type for o in b.outputs}
                    self.assertTrue(types["cat"].startswith("varchar"), types)
                    self.assertTrue(types["q"].endswith(",9)"), types)
            h.release(c)

    def test_temp_relations_of_the_caller_are_session_dependent(self) -> None:
        for h in HARNESSES:
            if h.engine == "mysql" or (h.engine == "mariadb" and _session(h).temp_relations is None):
                s = _session(h)
                b = _bind(h, "SELECT id FROM m1_ta", s)
                assert isinstance(b, BoundView), b
                self.assertIn(binding_mysql._CAVEAT_TEMP_TABLES, b.caveats)
                continue
            c = h.caller() if h.engine != "sqlite" else sqlite3.connect(":memory:", isolation_level=None)
            with self.subTest(engine=h.label):
                if h.engine == "sqlite":
                    c.execute("CREATE TABLE m1_ta (id INT)")
                h.run(c, "CREATE TEMPORARY TABLE m1_ta (id INT, shadow INT)")
                if h.engine != "sqlite":
                    c.commit()
                s = binding.capture_session(c)
                assert isinstance(s, RegistrationSession), s
                b = binding.bind_view(s, "SELECT id FROM m1_ta", h.owned())
                self.assertIsInstance(b, CannotBind)
                assert isinstance(b, CannotBind)
                self.assertEqual(b.reason, BindFailure.SESSION_DEPENDENT, b.detail)
            if h.engine != "sqlite":
                h.release(c)
            else:
                c.close()

    def test_connection_to_another_server_is_a_mismatch(self) -> None:
        for h in HARNESSES:
            s = dataclasses.replace(_session(h), identity=("elsewhere",), server_version="0.0.0")
            with self.subTest(engine=h.label):
                b = binding.bind_view(s, "SELECT id FROM m1_ta", h.owned())
                assert isinstance(b, CannotBind), b
                self.assertEqual(b.reason, BindFailure.CONNECTION_MISMATCH)

    def test_sqlite_functions_the_private_database_lacks_are_stubbed(self) -> None:
        """Application functions of the caller (and functions it does not
        list at all: matview's own VAR_POP and the like) are stubbed in the
        private database, so the engine still reports what the view reads;
        a misused function is still the engine's error."""
        c = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(c.close)
        c.create_function("m1_app_fn", 1, lambda x: x)
        c.create_aggregate("m1_app_agg", 1, _CountAggregate)
        c.execute("CREATE TABLE t (x INT, y INT, z INT)")
        s = binding.capture_session(c)
        assert isinstance(s, RegistrationSession), s
        for select, read in (
            ("SELECT m1_app_fn(x) FROM t", {"x"}),
            ("SELECT m1_app_agg(y) FROM t", {"y"}),
            ("SELECT x, var_pop(y) FROM t GROUP BY x", {"x", "y"}),
            ("SELECT var_samp(y) FILTER (WHERE z > 0) FROM t", {"y", "z"}),
            ("SELECT stddev_pop(y) OVER (PARTITION BY x) FROM t", {"x", "y"}),
        ):
            with self.subTest(select=select):
                b = binding.bind_view(s, select)
                assert isinstance(b, BoundView), b
                self.assertTrue(b.relations_complete)
                self.assertEqual(b.base_tables, frozenset({("main", "t")}))
                self.assertEqual(b.read_columns, frozenset(read))
                self.assertTrue(any("application-defined functions" in c for c in b.caveats), b.caveats)
        plain = binding.bind_view(s, "SELECT x FROM t")
        assert isinstance(plain, BoundView), plain
        self.assertEqual(plain.caveats, ())
        misused = binding.bind_view(s, "SELECT m1_app_fn(x) OVER () FROM t")
        assert isinstance(misused, CannotBind), misused
        self.assertEqual(misused.reason, BindFailure.REJECTED)

    def test_sqlite_temporary_objects_resolve_as_in_the_caller(self) -> None:
        """The caller's temporary objects are replayed: a name the caller
        resolves to one is session-dependent, the main object it shadows
        (qualified) is not."""
        c = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(c.close)
        c.execute("CREATE TABLE t (x INT)")
        c.execute("CREATE VIEW tv AS SELECT x FROM t")
        c.execute("CREATE TEMP VIEW tv AS SELECT x * 10 AS x FROM t")
        c.execute("CREATE TEMP TABLE tt (y INT)")
        s = binding.capture_session(c)
        assert isinstance(s, RegistrationSession), s
        for select in ("SELECT x FROM tv", "SELECT count(*) FROM tt", "SELECT x FROM t WHERE x IN (SELECT y FROM tt)"):
            with self.subTest(select=select):
                b = binding.bind_view(s, select)
                assert isinstance(b, CannotBind), b
                self.assertEqual(b.reason, BindFailure.SESSION_DEPENDENT)
        qualified = binding.bind_view(s, "SELECT x FROM main.tv")
        assert isinstance(qualified, BoundView), qualified
        self.assertEqual(qualified.base_tables, frozenset({("main", "t")}))

    def test_concurrent_binds_are_independent_and_leave_nothing(self) -> None:
        for h in HARNESSES:
            session = _session(h)
            results: List[Any] = [None] * 6
            barrier = threading.Barrier(len(results))

            def work(i: int) -> None:
                barrier.wait()
                results[i] = binding.bind_view(session, "SELECT a.id, COUNT(*) AS n FROM m1_ta a GROUP BY a.id",
                                               h.owned())

            threads = [threading.Thread(target=work, args=(i,)) for i in range(len(results))]
            for t in threads:
                t.start()
            for t in threads:
                t.join(60)
            with self.subTest(engine=h.label):
                self.assertTrue(all(isinstance(r, BoundView) for r in results), results)
                self.assertEqual(len({r.outputs for r in results}), 1)
                self.assertEqual(h.leftovers(), [])


class _CountAggregate:
    def __init__(self) -> None:
        self.n = 0

    def step(self, value: Any) -> None:
        self.n += 1

    def finalize(self) -> int:
        return self.n


class SQLiteCollationTests(unittest.TestCase):
    """A table declared with the bound types and collations, filled from the
    live view, answers filtered reads as the live view does."""

    SCHEMA = (
        "CREATE TABLE p (id INTEGER PRIMARY KEY, nc TEXT COLLATE NOCASE, rt TEXT COLLATE \"rtrim\", bn TEXT)",
        "INSERT INTO p VALUES (1, 'abc', 'abc', 'abc'), (2, 'ABC', 'abc  ', 'ABC')",
        "CREATE VIEW pv AS SELECT nc AS x FROM p",
    )
    VIEWS = (
        "SELECT nc, rt, bn FROM p",
        "SELECT x FROM pv",
        "SELECT +nc AS a, CAST(rt AS TEXT) AS b, nc || '' AS c, nc COLLATE binary AS d, bn COLLATE nocase AS e FROM p",
        "SELECT nc, count(*) AS n FROM p GROUP BY nc",
        "SELECT max(nc) AS a, coalesce(rt, bn) AS b FROM p",
        "SELECT bn AS a FROM p UNION ALL SELECT nc FROM p",
        "SELECT nc AS a FROM p UNION ALL SELECT bn FROM p",
        "WITH k AS (SELECT rt AS a FROM p) SELECT a FROM k",
    )

    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.conn.close)
        for stmt in self.SCHEMA:
            self.conn.execute(stmt)
        session = binding.capture_session(self.conn)
        assert isinstance(session, RegistrationSession), session
        self.session = session

    def test_bound_collations_reproduce_the_live_views_comparisons(self) -> None:
        for select in self.VIEWS:
            with self.subTest(select=select):
                b = binding.bind_view(self.session, select)
                assert isinstance(b, BoundView), b
                self.conn.execute(f"CREATE TEMP VIEW live AS {select}")
                columns = ", ".join(f'"{o.name}" {o.native_type} COLLATE {o.collation}' for o in b.outputs)
                self.conn.execute(f"CREATE TEMP TABLE stored ({columns})")
                self.conn.execute("INSERT INTO stored SELECT * FROM live")
                for o in b.outputs:
                    for literal in ("abc", "AbC", "abc    "):
                        query = f'SELECT * FROM temp.{{}} WHERE "{o.name}" = ?'
                        self.assertEqual(
                            Counter(self.conn.execute(query.format("stored"), (literal,))),
                            Counter(self.conn.execute(query.format("live"), (literal,))), (o, literal))
                self.conn.execute("DROP TABLE temp.stored")
                self.conn.execute("DROP VIEW temp.live")

    def test_an_application_collation_cannot_be_bound(self) -> None:
        def connect() -> sqlite3.Connection:
            conn = sqlite3.connect(":memory:", isolation_level=None)
            conn.create_collation("mine", lambda a, b: 0)
            return conn

        b = binding.bind_view(self.session, "SELECT bn COLLATE mine AS a FROM p", connect)
        assert isinstance(b, CannotBind), b
        self.assertEqual(b.reason, BindFailure.SESSION_DEPENDENT, b.detail)


@unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN not set")
class PostgresOutputAndDependencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = next(h for h in HARNESSES if h.engine == "postgres")
        self.admin = self.h.connect()
        self.admin.autocommit = True
        self.s = f"m1d_{uuid.uuid4().hex[:8]}"
        self.addCleanup(self.admin.close)
        self.addCleanup(self.h.run, self.admin, f"DROP SCHEMA IF EXISTS {self.s} CASCADE")
        for stmt in (
            "CREATE SCHEMA {s}",
            "CREATE DOMAIN {s}.d1 AS integer NOT NULL",
            "CREATE DOMAIN {s}.d2 AS {s}.d1",
            "CREATE DOMAIN {s}.dc AS text COLLATE \"C\"",
            "CREATE COLLATION {s}.own FROM \"C\"",
            "CREATE TABLE {s}.ty (a {s}.d2, b {s}.dc, c numeric(6,2), d text COLLATE {s}.own, e text)",
            "CREATE TABLE {s}.t (id int PRIMARY KEY, v int)",
            "CREATE TABLE {s}.parent (id int)",
            "CREATE TABLE {s}.child () INHERITS ({s}.parent)",
            "CREATE VIEW {s}.over_parent AS SELECT id FROM {s}.parent",
            "CREATE TABLE {s}.parts (id int) PARTITION BY RANGE (id)",
            "CREATE TABLE {s}.part1 PARTITION OF {s}.parts FOR VALUES FROM (0) TO (10)",
            "CREATE FUNCTION {s}.f() RETURNS bigint LANGUAGE sql STABLE AS 'SELECT count(*) FROM {s}.t'",
            "CREATE FUNCTION {s}.eq(int, int) RETURNS boolean LANGUAGE sql STABLE "
            "AS 'SELECT EXISTS (SELECT 1 FROM {s}.t WHERE id = $1 + $2)'",
            "CREATE OPERATOR {s}.=== (LEFTARG = int, RIGHTARG = int, FUNCTION = {s}.eq)",
        ):
            self.h.run(self.admin, stmt.format(s=self.s))

    def test_registration_stores_the_bound_types(self) -> None:
        """Domains unwrapped to their base type, type modifiers and
        collations kept: the registered view reads back with exactly the
        engine's types (the catalog of the live view is the oracle, domains
        aside: a NOT NULL domain would reject the NULLs an outer join gives)."""
        from matview_sync import MaterializedViewManager

        select = f"SELECT t.id, a, b, c, d, e FROM {self.s}.t JOIN {self.s}.ty ON ty.a = t.id"
        b = _bind(self.h, select)
        assert isinstance(b, BoundView), b
        native = [("id", "integer", None), ("a", "integer", None), ("b", "text", '"C"'),
                  ("c", "numeric(6,2)", None), ("d", "text", f"{self.s}.own"), ("e", "text", "default")]
        self.assertEqual([(o.name, o.native_type, o.collation) for o in b.outputs], native)
        live = self.h.live_view_outputs(select)
        self.assertEqual([r for r in live if r[0] not in ("a", "b")], [r for r in native if r[0] not in ("a", "b")])
        mv = f"m2_{uuid.uuid4().hex[:6]}"
        cur = self.admin.cursor()
        cur.execute(f"SET search_path TO {self.s}")  # the manager reads the tables of its search_path
        self.admin.autocommit = False
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                MaterializedViewManager(self.admin).register_view(
                    f"CREATE VIEW {mv} AS {select.replace(self.s + '.', '')}"
                )
            cur.execute("SET LOCAL search_path TO DEFAULT")  # names read back qualified, as bound
            self.assertEqual(self.h._attrs(cur, f"{self.s}.{mv}"), native)
        finally:
            self.admin.rollback()
            self.admin.autocommit = True
            cur.execute("RESET search_path")

    def test_a_caller_time_zone_and_date_style_do_not_look_like_another_server(self) -> None:
        """The server identity is compared independent of the caller's
        TimeZone and DateStyle (they format the server start time)."""
        c = self.h.caller()
        try:
            cur = c.cursor()
            cur.execute("SET TimeZone = 'Asia/Tokyo'")
            cur.execute("SET DateStyle = 'SQL, DMY'")
            c.commit()
            session = binding.capture_session(c)
            cur.execute("RESET TimeZone")
            cur.execute("RESET DateStyle")
            c.commit()
        finally:
            self.h.release(c)
        assert isinstance(session, RegistrationSession), session
        self.assertIsInstance(_bind(self.h, f"SELECT id FROM {self.s}.t", session), BoundView)

    def test_pseudo_type_columns_are_refused_with_a_remedy(self) -> None:
        from matview_sync import MaterializedViewManager

        manager = MaterializedViewManager(self.admin)
        for select in ("SELECT pg_sleep(0) AS v", f"SELECT array_agg(ROW(id, v)) AS r FROM {self.s}.t"):
            with self.subTest(select=select):
                b = _bind(self.h, select)
                assert isinstance(b, CannotBind), b
                self.assertEqual(b.reason, BindFailure.UNSTORABLE_TYPE, b.detail)
                self.assertIn("TEXT", b.detail)
        # (pg_sleep is refused earlier, as VOLATILE)
        with self.assertRaisesRegex(UnsupportedMaterializedViewError, r"unstorable_type.*Remedy: cast"):
            manager.register_view(f"CREATE VIEW {self.s}.m2_pseudo AS SELECT array_agg(ROW(id, v)) AS r FROM {self.s}.t")
        self.assertEqual(self.h.leftovers(), [])

    def test_unreported_reads_mark_the_dependencies_incomplete(self) -> None:
        s = self.s
        # (definition, relations complete, column reads complete)
        for select, relations, columns in (
            (f"SELECT id, v FROM {s}.t", True, True),
            (f"SELECT count(*) AS n FROM {s}.parts", True, True),
            (f"SELECT x.id, row_to_json(x) AS j FROM {s}.t x", True, False),
            (f"SELECT x.id FROM {s}.t x WHERE NOT (x IS NULL)", True, False),
            (f"SELECT id FROM {s}.parent", False, False),
            (f"SELECT id FROM {s}.over_parent", False, False),
            (f"SELECT {s}.f() AS n", False, False),
            (f"SELECT id FROM {s}.t WHERE id OPERATOR({s}.===) 1", False, False),
        ):
            with self.subTest(select=select):
                b = _bind(self.h, select)
                assert isinstance(b, BoundView), b
                self.assertEqual((b.relations_complete, b.column_reads_complete), (relations, columns), b)
                self.assertEqual(bool(b.caveats), not columns, b.caveats)


@unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN not set")
class PostgresHygieneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = next(h for h in HARNESSES if h.engine == "postgres")

    def test_client_crash_mid_bind_leaves_nothing(self) -> None:
        h = self.h
        session = _session(h)
        killer = h.connect()
        self.addCleanup(killer.close)
        killer.autocommit = True
        # A bind of another session (in CI: another test file on another
        # database of the same server) caught mid-bind, its last statement
        # reading pg_rewrite. The crash must terminate this test's bind only:
        # selecting victims by query text once killed such binds and made
        # check_schema_drift() of a concurrent test report "invalid".
        bystander = h.connect()
        self.addCleanup(bystander.close)
        h.run(bystander, "SELECT count(*) FROM pg_rewrite")
        from matview.binding import _postgres

        real = _postgres._dependencies

        def crash(cur: Any, oid: int) -> Any:
            h.run(killer, f"SELECT pg_terminate_backend({int(cur.connection.get_backend_pid())})")
            return real(cur, oid)

        with mock.patch.object(_postgres, "_dependencies", side_effect=crash):
            b = binding.bind_view(session, "SELECT id FROM m1_ta", h.owned())
        self.assertIsInstance(b, CannotBind)
        self.assertEqual(h.run(bystander, "SELECT 1"), [(1,)])
        self.assertEqual(h.leftovers(), [])

    def test_bind_needs_temp_or_a_schema_to_create_in_and_leaves_nothing(self) -> None:
        h = self.h
        admin = h.connect()
        admin.autocommit = True
        role = f"m1r_{uuid.uuid4().hex[:8]}"
        schema = f"m1s_{uuid.uuid4().hex[:8]}"
        db = str(h.run(admin, "SELECT current_database()")[0][0])
        h.run(admin, f"CREATE ROLE {role} LOGIN PASSWORD 'pw'")
        h.run(admin, f"CREATE SCHEMA {schema} AUTHORIZATION {role}")
        h.run(admin, f"CREATE SCHEMA {schema}_ro")
        h.run(admin, f"GRANT USAGE ON SCHEMA {schema}_ro TO {role}")
        h.run(admin, f"REVOKE TEMPORARY ON DATABASE {db} FROM PUBLIC")
        h.run(admin, f"GRANT SELECT ON m1_ta TO {role}")
        h.run(admin, f"GRANT USAGE ON SCHEMA public TO {role}")
        try:
            import psycopg2

            parsed = urlparse(h.dsn)
            dsn = parsed._replace(netloc=f"{role}:pw@{parsed.hostname}:{parsed.port or 5432}").geturl()

            def connect(path: str):
                return psycopg2.connect(dsn, options=f"-c search_path={path}")

            # A schema the role can create in: bound without TEMP, nothing left.
            c = connect(f"{schema},public")
            s = binding.capture_session(c)
            c.close()
            assert isinstance(s, RegistrationSession), s
            b = binding.bind_view(s, "SELECT id FROM m1_ta", lambda: connect(f"{schema},public"))
            assert isinstance(b, BoundView), b
            self.assertEqual([o.name for o in b.outputs], ["id"])
            self.assertEqual(h.leftovers(), [])
            # Registration itself (the manager binds on the same terms) needs no TEMP either.
            h.run(admin, f"CREATE TABLE {schema}.m1_nt (id INT PRIMARY KEY, g INT, n NUMERIC(10,2))")
            h.run(admin, f"ALTER TABLE {schema}.m1_nt OWNER TO {role}")
            h.run(admin, f"INSERT INTO {schema}.m1_nt VALUES (1, 1, 1.5), (2, 1, 2.25)")
            c = connect(f"{schema},public")
            try:
                c.autocommit = True
                MaterializedViewManager(c, dialect="postgres").register_view(
                    "CREATE VIEW m1_nt_v AS SELECT g, SUM(n) AS s FROM m1_nt GROUP BY g")
                self.assertEqual(h.run(c, "SELECT g, s FROM m1_nt_v"), [(1, Decimal("3.75"))])
            finally:
                c.close()
            # Neither TEMP nor a schema it can create in (only USAGE on one, or an empty
            # search_path): an explicit privilege refusal.
            for path in (f"{schema}_ro", "''"):
                c = connect(path)
                s = binding.capture_session(c)
                c.close()
                assert isinstance(s, RegistrationSession), s
                b = binding.bind_view(s, "SELECT id FROM public.m1_ta", lambda: connect(path))
                assert isinstance(b, CannotBind), (path, b)
                self.assertEqual(b.reason, BindFailure.PRIVILEGE, (path, b.detail))
            # With TEMP but no schema to create in, the TEMP view binds.
            h.run(admin, f"GRANT TEMPORARY ON DATABASE {db} TO {role}")
            c = connect(f"{schema}_ro")
            s = binding.capture_session(c)
            c.close()
            assert isinstance(s, RegistrationSession), s
            b = binding.bind_view(s, "SELECT id FROM public.m1_ta", lambda: connect(f"{schema}_ro"))
            assert isinstance(b, BoundView), b
            self.assertEqual(h.leftovers(), [])
        finally:
            h.run(admin, f"GRANT TEMPORARY ON DATABASE {db} TO PUBLIC")
            h.run(admin, f"DROP OWNED BY {role}")
            h.run(admin, f"DROP SCHEMA IF EXISTS {schema}_ro")
            h.run(admin, f"DROP ROLE {role}")
            admin.close()


@unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN not set")
class MySQLHygieneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = next(h for h in HARNESSES if h.engine in ("mysql", "mariadb"))

    def test_views_named_like_bind_views_survive_and_stale_ones_are_reported(self) -> None:
        h = self.h
        c = h.caller()
        now = int(h.run(c, "SELECT UNIX_TIMESTAMP()")[0][0])
        look_alike = "__matview_bind_1_my_report"
        stale = binding._common.bind_object_name(now - binding.STALE_BIND_VIEW_SECONDS - 5)
        fresh = binding._common.bind_object_name(now)
        names = [look_alike, stale, fresh]
        try:
            for name in names:
                h.run(c, f"CREATE SQL SECURITY INVOKER VIEW {h.ident(name)} AS SELECT 1 AS x")
            b = _bind(h, "SELECT id FROM m1_ta")
            assert isinstance(b, BoundView), b
            self.assertEqual(sorted(h.leftovers()), sorted(names))
            reported = [caveat for caveat in b.caveats if "interrupted bind" in caveat]
            self.assertEqual(len(reported), 1, b.caveats)
            self.assertIn(stale, reported[0])
            self.assertNotIn(look_alike, reported[0])
            self.assertNotIn(fresh, reported[0])
        finally:
            for name in names:
                h.run(c, f"DROP VIEW IF EXISTS {h.ident(name)}")
            h.release(c)

    def test_a_stored_function_marks_the_dependencies_incomplete(self) -> None:
        """Any stored function, whatever its declared SQL data access (an
        advisory declaration: the server enforces none of them for reads)."""
        h = self.h
        c = h.caller()
        try:
            for characteristics in ("NO SQL", "CONTAINS SQL", "READS SQL DATA", "MODIFIES SQL DATA"):
                for determinism in ("DETERMINISTIC", "NOT DETERMINISTIC"):
                    fn, view = f"m1f_{uuid.uuid4().hex[:8]}", f"m1fv_{uuid.uuid4().hex[:8]}"
                    h.run(c, f"CREATE FUNCTION {fn}() RETURNS INT {determinism} {characteristics} "
                             "RETURN (SELECT COUNT(*) FROM m1_ta)")
                    h.run(c, f"CREATE VIEW {view} AS SELECT {fn}() AS n")
                    for select in (f"SELECT id, {fn}() AS n FROM m1_tb", f"SELECT n FROM {view}"):
                        with self.subTest(select=select, characteristics=characteristics, determinism=determinism):
                            b = _bind(h, select)
                            assert isinstance(b, BoundView), b
                            self.assertEqual((b.relations_complete, b.column_reads_complete), (False, False), b)
                            self.assertTrue(any("a stored function is called" in cv for cv in b.caveats), b.caveats)
                    h.run(c, f"DROP VIEW IF EXISTS {view}")
                    h.run(c, f"DROP FUNCTION IF EXISTS {fn}")
        finally:
            h.release(c)

    def test_user_without_create_view_cannot_bind(self) -> None:
        h = self.h
        assert isinstance(h, MySQLHarness)
        admin = h.connect()
        user = f"m1u_{uuid.uuid4().hex[:8]}"
        db = h.kw["database"]
        h.run(admin, f"CREATE USER '{user}'@'%' IDENTIFIED BY 'pw'")
        h.run(admin, f"GRANT SELECT ON `{db}`.* TO '{user}'@'%'")
        try:
            import pymysql

            kw = dict(h.kw, user=user, password="pw")
            c = pymysql.connect(autocommit=False, **kw)
            s = binding.capture_session(c)
            c.close()
            assert isinstance(s, RegistrationSession), s
            b = binding.bind_view(s, "SELECT id FROM m1_ta", lambda: pymysql.connect(**kw))
            assert isinstance(b, CannotBind), b
            self.assertEqual(b.reason, BindFailure.PRIVILEGE, b.detail)
        finally:
            h.run(admin, f"DROP USER '{user}'@'%'")
            admin.close()

    def test_multi_statement_connection_is_refused(self) -> None:
        h = self.h
        assert isinstance(h, MySQLHarness)
        from pymysql.constants import CLIENT

        b = binding.bind_view(_session(h), "SELECT id FROM m1_ta",
                              lambda: h._pymysql.connect(client_flag=CLIENT.MULTI_STATEMENTS, **h.kw))
        assert isinstance(b, CannotBind), b
        self.assertEqual(b.reason, BindFailure.CONNECTION)


# --------------------------------------------------------------------------
# 2. Spelling generator (token/AST transforms; no regex)
# --------------------------------------------------------------------------


def _tokens(sql: str, sg: str) -> List[Any]:
    return list(SqlglotDialect.get_or_raise(sg).tokenize(sql))


def _splice(sql: str, edits: List[Tuple[int, int, str]]) -> str:
    out = sql
    for start, end, text in sorted(edits, reverse=True):
        out = out[:start] + text + out[end + 1:]
    return out


_KEYWORDS = {getattr(TokenType, name) for name in (
    "SELECT", "FROM", "WHERE", "GROUP_BY", "ORDER_BY", "JOIN", "ON", "AND", "OR", "ALIAS", "HAVING", "DISTINCT",
    "LIMIT", "WITH", "UNION", "EXISTS", "CASE", "WHEN", "THEN", "ELSE", "END", "NOT", "IS", "NULL", "LEFT", "OVER",
    "PARTITION_BY", "EXCEPT", "INTERSECT", "ALL", "USING", "IN")}


def spelling_variants(sql: str, h: Harness, base_tables: Sequence[str]) -> List[Tuple[str, str]]:
    """Equivalent spellings of ``sql``: (variant label, SELECT)."""
    toks = _tokens(sql, h.sg)
    out: List[Tuple[str, str]] = []
    out.append(("keyword_case", _splice(sql, [(t.start, t.end, sql[t.start:t.end + 1].lower()[::-1].swapcase()[::-1])
                                              for t in toks if t.token_type in _KEYWORDS])))
    # No comment between a function name and its "(": MySQL then stops
    # reading a built-in call (IGNORE_SPACE), so that spelling is not equivalent.
    gaps = [i for i in range(1, len(toks)) if toks[i].token_type != TokenType.L_PAREN]
    out.append(("block_comments", _splice(sql, [(toks[i].start, toks[i].start - 1, " /* m1 */ ")
                                                for i in gaps if i % 2 == 1])))
    out.append(("line_comments", _splice(sql, [(toks[i - 1].end + 1, toks[i - 1].end, " -- m1;\n")
                                               for i in gaps if i % 3 == 2])))
    # Unquote identifiers that need no quotes (the fuzzer quotes everything).
    unq = [(t.start, t.end, sql[t.start + 1:t.end]) for t in toks
           if t.token_type == TokenType.IDENTIFIER and t.text.isidentifier() and t.text.islower()]
    if unq:
        out.append(("unquoted", _splice(sql, unq)))
    if h.engine in ("mysql", "mariadb"):
        out.append(("mysql_exec_comment", _splice(sql, [(t.start, t.end, f"/*!{sql[t.start:t.end + 1]}*/")
                                                        for t in toks if t.token_type == TokenType.FROM])))
    # SQLite resolves a CTE's reference to its own name as recursion (an error).
    if h.engine != "sqlite" and not any(t.token_type == TokenType.WITH for t in toks):
        for table in base_tables:
            if any(t.text == table for t in toks):
                out.append(("cte_shadows_" + table, f"WITH {h.ident(table)} AS (SELECT * FROM {h.ident(table)}) "
                                                    f"{sql}"))
                break
    return out


_JOIN_SPELLINGS = [
    ("on", "SELECT a.g, b.qty FROM m1_ta a JOIN m1_tb b ON a.g = b.g"),
    ("using", "SELECT g, b.qty FROM m1_ta a JOIN m1_tb b USING (g)"),
]


def _fuzz_queries(h: Harness, count: int) -> List[str]:
    from test_query_ast_fuzzer import ColumnInfo, SchemaAwareSelectFuzzer

    cols = {
        "m1_ta": [ColumnInfo("id", "INTEGER", True), ColumnInfo("g", "INTEGER"), ColumnInfo("label", "VARCHAR(20)"),
                  ColumnInfo("amount", "NUMERIC(10,2)")],
        "m1_tb": [ColumnInfo("id", "INTEGER", True), ColumnInfo("a_id", "INTEGER"), ColumnInfo("g", "INTEGER"),
                  ColumnInfo("qty", "INTEGER")],
    }
    dialect = {"sqlite": Dialect.SQLITE, "postgres": Dialect.POSTGRES}.get(h.engine, Dialect.MYSQL)
    out = []
    for seed in range(count):
        q = SchemaAwareSelectFuzzer(seed * 7919 + 13).generate(
            tables=list(cols), foreign_keys=[("m1_tb", "a_id", "m1_ta", "id")], columns=cols, dialect=dialect)
        out.append(q.sql)
    return out


def _spelled_names(h: Harness, b0: BoundView, b1: BoundView) -> Tuple[List[str], List[str]]:
    """Output names of two spellings up to what the engine copies from the
    spelling. SQLite and MySQL/MariaDB name an unaliased expression by its
    source text, so the variants' quotes, comments and keyword case are
    removed; MySQL/MariaDB name a view column whose expression text exceeds 64
    characters ``Name_exp_<position>``, so such a position is not compared."""
    if h.engine == "postgres":
        return list(b0.output_names), list(b1.output_names)

    def norm(name: str) -> str:
        for marker in ("/* m1 */", "-- m1;", "/*!", "*/", '"', "`"):
            name = name.replace(marker, "")
        return "".join(name.split()).lower()

    pairs = [(norm(a), norm(b)) for a, b in zip(b0.output_names, b1.output_names)
             if not (a.lower().startswith("name_exp_") or b.lower().startswith("name_exp_"))]
    if len(b0.output_names) != len(b1.output_names):
        pairs.append(("<count>", "<different count>"))
    return [a for a, _ in pairs], [b for _, b in pairs]


class SpellingInvarianceTests(unittest.TestCase):
    def test_equivalent_spellings_bind_identically(self) -> None:
        for h in HARNESSES:
            session = _session(h)
            bases = _fuzz_queries(h, 12) + [s for _, s in _JOIN_SPELLINGS]
            for base in bases:
                b0 = binding.bind_view(session, base, h.owned())
                if not isinstance(b0, BoundView):
                    continue
                for label, variant in spelling_variants(base, h, ["m1_ta", "m1_tb"]):
                    with self.subTest(engine=h.label, variant=label, base=base):
                        b1 = binding.bind_view(session, variant, h.owned())
                        assert isinstance(b1, BoundView), (b1, variant)
                        names0, names1 = _spelled_names(h, b0, b1)
                        self.assertEqual(names1, names0)
                        self.assertEqual([o.native_type for o in b1.outputs], [o.native_type for o in b0.outputs])
                        if label.startswith("cte_shadows_"):
                            # SELECT * in the CTE reads every column: a superset, never fewer.
                            self.assertLessEqual(_reads(b0), _reads(b1))
                        else:
                            self.assertEqual(_reads(b1), _reads(b0))
            on, using = (binding.bind_view(session, s, h.owned()) for _, s in _JOIN_SPELLINGS)
            assert isinstance(on, BoundView) and isinstance(using, BoundView)
            with self.subTest(engine=h.label, variant="on_vs_using"):
                self.assertEqual(_reads(on), _reads(using))
            self.assertEqual(h.leftovers(), [])


# --------------------------------------------------------------------------
# 3. Shadow comparison with the current Python model
# --------------------------------------------------------------------------

_MODEL_OPT_INS = ["FLOAT_REASSOCIATION_ALLOWED", "ORDER_SENSITIVE_AGGREGATE_NO_RACE_FREE_RECOMPUTE",
                  "MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX", "FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED"]


def shadow_corpus(h: Harness) -> List[Tuple[str, str]]:
    """(corpus/label, SELECT) for the shadow comparison."""
    from test_native_result_types import _views

    out: List[Tuple[str, str]] = []
    fuzz = _fuzz_queries(h, 40)
    out += [(f"fuzz/{i}", s) for i, s in enumerate(fuzz)]
    for i, base in enumerate(fuzz[:10]):
        out += [(f"spelling/{i}/{label}", v) for label, v in spelling_variants(base, h, ["m1_ta", "m1_tb"])]
    dialect = {"sqlite": Dialect.SQLITE, "postgres": Dialect.POSTGRES}.get(h.engine, Dialect.MYSQL)
    out += [(f"result_types/{name}", s) for name, s in _views(dialect, "m1_rt")]
    out += [(f"contract/{label}", s) for label, s in _contract_views(h)]
    family = "mysql" if h.engine == "mariadb" else h.engine
    for e in _EXPRS.get(family, []):
        out.append((f"expr391/proj/{e}", f"SELECT id, {e} AS e FROM m1_x"))
        out.append((f"expr391/key/{e}", f"SELECT {e} AS e, COUNT(*) AS c FROM m1_x GROUP BY {e}"))
    return out


@dataclasses.dataclass
class Comparison:
    engine: str
    case: str
    select: str
    classes: List[Tuple[str, str]]


def _model(h: Harness, view: str, select: str) -> Tuple[Any, Dict[str, Set[str]]]:
    asked: Dict[str, Set[str]] = {}
    original = DialectBaseMixin._referenced_columns_for_table

    def spy(self: Any, table_name: str) -> List[str]:
        cols = original(self, table_name)
        asked.setdefault(table_name.lower(), set()).update(c.lower() for c in cols)
        return cols

    conn = h.caller()
    try:
        with mock.patch.object(DialectBaseMixin, "_referenced_columns_for_table", spy), warnings.catch_warnings():
            warnings.simplefilter("ignore")
            plan = generate_materialized_view(conn, f"CREATE VIEW {view} AS {select}", ignore_limitations=True,
                                              accept_limitations=_MODEL_OPT_INS)
    finally:
        h.release(conn)
    return plan, asked


def compare(h: Harness, session: RegistrationSession, case: str, select: str, n: int) -> Comparison:
    classes: List[Tuple[str, str]] = []
    b = binding.bind_view(session, select, h.owned())
    if isinstance(b, CannotBind):
        return Comparison(h.label, case, select, [("cannot_bind:" + b.reason.value, b.detail[:160])])
    if h.engine != "sqlite":
        again = binding.bind_view(session, b.canonical_sql, h.owned())
        if not isinstance(again, BoundView):
            classes.append(("canonical_not_rebindable", str(again)[:160]))
        elif again.outputs != b.outputs or _reads(again) != _reads(b):
            classes.append(("canonical_not_fixpoint", ""))
    if not b.column_reads_complete:
        classes.append(("binder_reads_incomplete", ""))
    view = f"m1v_{n}"
    try:
        plan, asked = _model(h, view, select)
    except Exception as exc:  # the model's refusal or failure is itself a data point
        code = getattr(getattr(exc, "diagnostic", None), "code", None) or type(exc).__name__
        return Comparison(h.label, case, select, classes + [("model_refused", f"{code}: {str(exc)[:120]}")])
    try:
        reader: Optional[List[Tuple[str, str, Optional[str]]]] = h.reader_outputs(plan)
    except Exception as exc:  # the plan's own DDL failing to install is a model defect
        classes.append(("reader_ddl_failed", str(exc)[:160]))
        reader = None
    # Names as the user sees them: the installed reader's columns.
    bound_names = list(b.output_names)
    model_names = [n for n, _, _ in reader] if reader is not None else list(plan.user_columns)
    if bound_names != model_names:
        if [x.lower() for x in bound_names] == [x.lower() for x in model_names]:
            classes.append(("names_case", f"{model_names} vs engine {bound_names}"))
        else:
            classes.append(("names", f"{model_names} vs engine {bound_names}"))
    bound_tables = {t.lower() for _, t in b.base_tables}
    model_tables = {t.lower().split(".")[-1].strip('"`') for t in plan.view_spec.referenced_tables}
    if bound_tables - model_tables:
        classes.append(("tables_missing", f"{sorted(bound_tables - model_tables)}"))
    if model_tables - bound_tables:
        classes.append(("tables_extra", f"{sorted(model_tables - bound_tables)}"))
    reads = _reads(b)
    for table, watched in asked.items():
        needed = {c for t, c in reads if t == table and c is not None}
        if needed - watched:
            classes.append(("watched_columns_missing", f"{table}: {sorted(needed - watched)} not in {sorted(watched)}"))
    if reader is None:
        return Comparison(h.label, case, select, classes)
    by_name = {n.lower(): (t, c) for n, t, c in reader}
    for o in b.outputs:
        got = by_name.get(o.name.lower())
        if got is None:
            continue  # already a names disagreement
        if h.engine == "sqlite":
            if _affinity(got[0]) != _affinity(o.native_type):
                classes.append(("sqlite_affinity", f"{o.name}: model {got[0]!r} vs engine {o.native_type!r}"))
            continue
        if got[0] != o.native_type:
            classes.append(("type", f"{o.name}: model {got[0]} vs engine {o.native_type}"))
        if got[1] != o.collation:
            classes.append(("collation", f"{o.name}: model {got[1]} vs engine {o.collation}"))
    return Comparison(h.label, case, select, classes)


def _affinity(declared: str) -> str:
    """SQLite's column affinity rules (section 3.1 of the datatype doc)."""
    t = declared.upper()
    if not t:
        return "BLOB/none"
    if "INT" in t:
        return "INTEGER"
    if "CHAR" in t or "CLOB" in t or "TEXT" in t:
        return "TEXT"
    if "BLOB" in t:
        return "BLOB/none"
    if "REAL" in t or "FLOA" in t or "DOUB" in t:
        return "REAL"
    return "NUMERIC"


class GenerateOnDefaultConnectionTests(unittest.TestCase):
    """``generate_materialized_view`` on a connection in its driver's default
    mode (psycopg2 and PyMySQL are not in autocommit): the schema read opens a
    driver transaction, which must not make the bind session unreadable."""

    def test_default_mode_connection_binds(self) -> None:
        for h in HARNESSES:
            if h.engine == "sqlite":
                continue
            with self.subTest(engine=h.label):
                conn = h.caller()
                try:
                    plan = generate_materialized_view(
                        conn, "CREATE VIEW m1_dflt AS SELECT g, COUNT(*) AS n, SUM(amount) AS s FROM m1_ta GROUP BY g",
                        ignore_limitations=True)
                finally:
                    h.release(conn)
                self.assertEqual([n for n, _ in plan.view_spec.native_result_types], ["g", "n", "s"])

    def test_generating_twice_on_one_connection_leaves_it_idle(self) -> None:
        # matview's own schema read must not leave its transaction open on the
        # caller's connection: the second call would find it "busy".
        from matview.connectivity import dbapi_transaction_state

        for h in HARNESSES:
            if h.engine == "sqlite":
                continue
            with self.subTest(engine=h.label):
                conn = h.caller()
                try:
                    conn.rollback()
                    self.assertFalse(dbapi_transaction_state(conn))
                    for i in range(2):
                        plan = generate_materialized_view(
                            conn, f"CREATE VIEW m1_twice{i} AS SELECT g, COUNT(*) AS n FROM m1_ta GROUP BY g",
                            ignore_limitations=True)
                        self.assertEqual([n for n, _ in plan.view_spec.native_result_types], ["g", "n"])
                        self.assertFalse(dbapi_transaction_state(conn), f"call {i} left a transaction open")
                finally:
                    h.release(conn)

    def test_callers_own_transaction_is_refused_and_left_untouched(self) -> None:
        from matview.connectivity import dbapi_transaction_state

        for h in HARNESSES:
            if h.engine == "sqlite":
                continue
            with self.subTest(engine=h.label):
                conn = h.caller()
                try:
                    h.run(conn, "INSERT INTO m1_ta (id, g) VALUES (900002, 1)")
                    with self.assertRaisesRegex(UnsupportedMaterializedViewError, "caller_busy|open transaction"):
                        generate_materialized_view(
                            conn, "CREATE VIEW m1_busy AS SELECT g, COUNT(*) AS n FROM m1_ta GROUP BY g",
                            ignore_limitations=True)
                    self.assertTrue(dbapi_transaction_state(conn), "the caller's transaction was ended")
                    self.assertEqual(h.run(conn, "SELECT id FROM m1_ta WHERE id = 900002"), [(900002,)])
                finally:
                    h.release(conn)


class TransitionTableCollisionTests(unittest.TestCase):
    """H22-03: PostgreSQL statement-level trigger transition tables must not
    shadow user relations named ``__mv_new_rows`` or ``__mv_old_rows``, and
    joins with ``__mv_*`` / ``__matview_*`` user tables must stay exact against
    the live view across all engines."""

    def test_pg_transition_table_names_avoid_user_relation_collisions(self) -> None:
        # Normal view keeps the canonical transition table names unchanged.
        normal = generate_materialized_view(
            "CREATE TABLE t (id INT PRIMARY KEY, k INT);",
            "CREATE VIEW v_norm AS SELECT id, k FROM t;",
            dialect=Dialect.POSTGRES,
        )
        normal_sql = "\n".join(normal.trigger_ddls)
        self.assertIn("NEW TABLE AS __mv_new_rows", normal_sql)
        self.assertIn("OLD TABLE AS __mv_old_rows", normal_sql)
        self.assertNotIn("__mv_new_rows_1", normal_sql)

        # View reading __mv_new_rows (or __mv_old_rows) advances to _1.
        for colliding in ("__mv_new_rows", "__mv_old_rows"):
            with self.subTest(colliding=colliding):
                plan = generate_materialized_view(
                    f"CREATE TABLE t (id INT PRIMARY KEY, k INT); "
                    f"CREATE TABLE {colliding} (id INT PRIMARY KEY, k INT, w INT);",
                    f"CREATE VIEW v_col AS SELECT t.id, n.w FROM t JOIN {colliding} n ON n.k = t.k;",
                    dialect=Dialect.POSTGRES,
                )
                sql = "\n".join(plan.trigger_ddls)
                self.assertIn("NEW TABLE AS __mv_new_rows_1", sql)
                self.assertIn("OLD TABLE AS __mv_old_rows_1", sql)
                self.assertNotIn("NEW TABLE AS __mv_new_rows\n", sql)
                self.assertNotIn("OLD TABLE AS __mv_old_rows ", sql)

        # Chained collision (__mv_new_rows + __mv_new_rows_1) advances to _2.
        chained = generate_materialized_view(
            "CREATE TABLE t (id INT PRIMARY KEY, k INT); "
            "CREATE TABLE __mv_new_rows (id INT PRIMARY KEY, k INT, w INT); "
            "CREATE TABLE __mv_new_rows_1 (id INT PRIMARY KEY, k INT);",
            "CREATE VIEW v_chain AS SELECT t.id, a.w FROM t "
            "JOIN __mv_new_rows a ON a.k = t.k JOIN __mv_new_rows_1 b ON b.k = t.k;",
            dialect=Dialect.POSTGRES,
        )
        chained_sql = "\n".join(chained.trigger_ddls)
        self.assertIn("NEW TABLE AS __mv_new_rows_2", chained_sql)
        self.assertIn("OLD TABLE AS __mv_old_rows_2", chained_sql)

        # Non-inlined CTE named __mv_new_rows also avoids colliding with the transition table.
        cte_plan = generate_materialized_view(
            "CREATE TABLE t (id INT PRIMARY KEY, k INT, w INT);",
            "CREATE VIEW v_cte AS WITH __mv_new_rows AS (SELECT k, COUNT(*) AS c FROM t GROUP BY k) "
            "SELECT k, c FROM __mv_new_rows;",
            dialect=Dialect.POSTGRES,
        )
        cte_sql = "\n".join(cte_plan.trigger_ddls)
        self.assertIn("NEW TABLE AS __mv_new_rows_1", cte_sql)
        self.assertIn("OLD TABLE AS __mv_old_rows_1", cte_sql)

    def test_pg_every_trigger_ddl_uses_the_chosen_transition_table_names(self) -> None:
        # Contract: the names chosen by _pg_transition_table_names are the only
        # transition-table names in the generated DDL, whichever strategy
        # (signed-rows delta, staged branches, virtual-column delta, row view)
        # emits it. Forcing a non-default choice must therefore leave no
        # canonical name behind; a code path that falls back to the default
        # would read or declare the wrong (possibly user-shadowed) relation.
        import re

        from matview.dialects.pg_statement import PgStatementMaintenanceMixin

        ddl = (
            "CREATE TABLE t (id INT PRIMARY KEY, k INT NOT NULL, v INT, g INT GENERATED ALWAYS AS (v * 2) VIRTUAL);"
            "CREATE TABLE u (id INT PRIMARY KEY, k INT NOT NULL, w INT);"
        )
        views = {
            "join SUM": "SELECT t.k, SUM(u.w) AS s, COUNT(*) AS c FROM t JOIN u ON u.k = t.k GROUP BY t.k",
            "virtual generated column SUM": "SELECT k, SUM(g) AS s FROM t GROUP BY k",
            "single-table SUM": "SELECT k, SUM(v) AS s FROM t GROUP BY k",
            "row view": "SELECT id, k FROM t",
        }
        canonical_left = re.compile(r"__mv_(?:new|old)_rows(?!_1)")
        with mock.patch.object(
            PgStatementMaintenanceMixin,
            "_pg_transition_table_names",
            lambda self: ("__mv_new_rows_1", "__mv_old_rows_1"),
        ):
            for label, select in views.items():
                with self.subTest(view=label):
                    plan = generate_materialized_view(
                        ddl, f"CREATE VIEW v AS {select};", dialect=Dialect.POSTGRES
                    )
                    sql = "\n".join(plan.trigger_ddls)
                    self.assertIn("__mv_new_rows_1", sql)
                    self.assertIn("__mv_old_rows_1", sql)
                    self.assertEqual(canonical_left.findall(sql), [], sql)

    def test_pg_chain_advances_when_only_the_old_name_is_taken(self) -> None:
        # A user relation __mv_new_rows plus another named __mv_old_rows_1: the
        # first candidate pair (_1) is unusable only because of the old name, so
        # the chosen pair must be the _2 pair for both transition tables.
        plan = generate_materialized_view(
            "CREATE TABLE t (id INT PRIMARY KEY, k INT); "
            "CREATE TABLE __mv_new_rows (id INT PRIMARY KEY, k INT, w INT); "
            "CREATE TABLE __mv_old_rows_1 (id INT PRIMARY KEY, k INT, w INT);",
            "CREATE VIEW v_chain_old AS SELECT t.id, n.w, m.w AS x FROM t "
            "JOIN __mv_new_rows n ON n.k = t.k JOIN __mv_old_rows_1 m ON m.k = t.k;",
            dialect=Dialect.POSTGRES,
        )
        sql = "\n".join(plan.trigger_ddls)
        self.assertIn("NEW TABLE AS __mv_new_rows_2", sql)
        self.assertIn("OLD TABLE AS __mv_old_rows_2", sql)
        self.assertNotIn("__mv_new_rows_1", sql)

    def test_sqlite_join_with_mv_prefix_tables_matches_live_view(self) -> None:
        from matview_sync import MaterializedViewManager

        for tbl in ("__mv_new_rows", "__mv_old_rows", "__mv_x", "__matview_y"):
            with self.subTest(table=tbl):
                conn = sqlite3.connect(":memory:")
                try:
                    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, k INTEGER) STRICT")
                    conn.execute(f"CREATE TABLE {tbl} (id INTEGER PRIMARY KEY, k INTEGER, w INTEGER) STRICT")
                    conn.execute("INSERT INTO t VALUES (1, 1)")
                    conn.execute(f"INSERT INTO {tbl} VALUES (1, 1, 100)")
                    conn.commit()
                    mgr = MaterializedViewManager(conn)
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        mgr.register_view(f"CREATE VIEW mv_j AS SELECT t.id, n.w FROM t JOIN {tbl} n ON n.k = t.k")
                    conn.execute(f"CREATE VIEW live_j AS SELECT t.id, n.w FROM t JOIN {tbl} n ON n.k = t.k")
                    conn.commit()
                    self.assertEqual(
                        conn.execute("SELECT * FROM mv_j ORDER BY id, w").fetchall(),
                        conn.execute("SELECT * FROM live_j ORDER BY id, w").fetchall(),
                    )
                    conn.execute(f"INSERT INTO {tbl} VALUES (2, 1, 5)")
                    conn.execute("INSERT INTO t VALUES (2, 1)")
                    conn.commit()
                    self.assertEqual(
                        conn.execute("SELECT * FROM mv_j ORDER BY id, w").fetchall(),
                        conn.execute("SELECT * FROM live_j ORDER BY id, w").fetchall(),
                    )
                    conn.execute(f"UPDATE {tbl} SET w = 150 WHERE id = 1")
                    conn.execute(f"DELETE FROM {tbl} WHERE id = 2")
                    conn.execute("DELETE FROM t WHERE id = 2")
                    conn.commit()
                    self.assertEqual(
                        conn.execute("SELECT * FROM mv_j ORDER BY id, w").fetchall(),
                        conn.execute("SELECT * FROM live_j ORDER BY id, w").fetchall(),
                    )
                    conn.execute(f"INSERT INTO {tbl} VALUES (9, 1, 999)")
                    conn.rollback()
                    self.assertEqual(
                        conn.execute("SELECT * FROM mv_j ORDER BY id, w").fetchall(),
                        conn.execute("SELECT * FROM live_j ORDER BY id, w").fetchall(),
                    )
                finally:
                    conn.close()

    @unittest.skipUnless(
        os.environ.get("POSTGRES_DSN") or os.environ.get("MYSQL_DSN"),
        "POSTGRES_DSN or MYSQL_DSN not set",
    )
    def test_native_join_with_mv_prefix_tables_matches_live_view(self) -> None:
        from matview_sync import MaterializedViewManager

        for h in _native("postgres", "mysql", "mariadb"):
            for tbl in ("__mv_new_rows", "__mv_old_rows", "__mv_x", "__matview_y"):
                with self.subTest(engine=h.label, table=tbl):
                    tag = uuid.uuid4().hex[:8]
                    conn = h.connect()
                    try:
                        if isinstance(h, PostgresHarness):
                            conn.autocommit = True
                            cur = conn.cursor()
                            cur.execute(f"CREATE SCHEMA h2203_{tag}")
                            cur.execute(f"SET search_path TO h2203_{tag}")
                            conn.autocommit = False
                        else:
                            cur = conn.cursor()
                            cur.execute(f"CREATE DATABASE h2203_{tag}")
                            cur.execute(f"USE h2203_{tag}")
                        cur.execute("CREATE TABLE t (id INT PRIMARY KEY, k INT)")
                        cur.execute(f"CREATE TABLE {tbl} (id INT PRIMARY KEY, k INT, w INT)")
                        cur.execute("INSERT INTO t VALUES (1, 1)")
                        cur.execute(f"INSERT INTO {tbl} VALUES (1, 1, 100)")
                        conn.commit()

                        mgr = MaterializedViewManager(conn)
                        accept = ["MYSQL_NO_TRUNCATE_TRIGGER"] if h.engine in ("mysql", "mariadb") else None
                        select_sql = f"SELECT t.id, n.w FROM t JOIN {tbl} n ON n.k = t.k"
                        with warnings.catch_warnings():
                            warnings.simplefilter("ignore")
                            mgr.register_view(f"CREATE VIEW mv_j AS {select_sql}", accept_limitations=accept)
                        cur = conn.cursor()
                        cur.execute(f"CREATE VIEW live_j AS {select_sql}")
                        conn.commit()

                        def _check(step: str) -> None:
                            c = conn.cursor()
                            c.execute("SELECT id, w FROM mv_j ORDER BY id, w")
                            mv_rows = c.fetchall()
                            mv_cols = [d[0].lower() for d in c.description]
                            c.execute("SELECT id, w FROM live_j ORDER BY id, w")
                            live_rows = c.fetchall()
                            live_cols = [d[0].lower() for d in c.description]
                            self.assertEqual(mv_cols, live_cols, step)
                            self.assertEqual(mv_rows, live_rows, step)

                        _check("initial")
                        cur.execute(f"INSERT INTO {tbl} VALUES (2, 1, 5)")
                        conn.commit()
                        _check("insert_prefixed")

                        cur.execute("INSERT INTO t VALUES (2, 1)")
                        conn.commit()
                        _check("insert_t")

                        cur.execute(f"UPDATE {tbl} SET w = 150 WHERE id = 1")
                        conn.commit()
                        _check("update_prefixed")

                        cur.execute(f"DELETE FROM {tbl} WHERE id = 2")
                        cur.execute("DELETE FROM t WHERE id = 2")
                        conn.commit()
                        _check("delete_both")

                        cur.execute(f"INSERT INTO {tbl} VALUES (9, 1, 999)")
                        conn.rollback()
                        _check("rollback")

                        if isinstance(h, PostgresHarness):
                            cur.execute(f"TRUNCATE {tbl}")
                            conn.commit()
                            _check("truncate")
                            drift = mgr.check_schema_drift()
                            self.assertEqual(drift["mv_j"], "ok", drift)
                    finally:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        try:
                            if isinstance(h, PostgresHarness):
                                conn.autocommit = True
                                conn.cursor().execute(f"DROP SCHEMA IF EXISTS h2203_{tag} CASCADE")
                            else:
                                conn.cursor().execute(f"DROP DATABASE IF EXISTS h2203_{tag}")
                                conn.commit()
                        finally:
                            conn.close()

    @unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN not set")
    def test_native_pg_renamed_transition_tables_on_the_delta_path(self) -> None:
        # An inlinable CTE named __mv_new_rows forces the renamed transition
        # tables while the view is still maintained by statement-level deltas
        # (not a full refresh), so the signed-rows SQL must read the renamed
        # tables too; reading the default names fails with UndefinedTable.
        from matview_sync import MaterializedViewManager

        (h,) = _native("postgres")
        tag = uuid.uuid4().hex[:8]
        conn = h.connect()
        try:
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute(f"CREATE SCHEMA h2203d_{tag}")
            cur.execute(f"SET search_path TO h2203d_{tag}")
            conn.autocommit = False
            cur.execute("CREATE TABLE t (id INT PRIMARY KEY, k INT, v INT)")
            cur.execute("INSERT INTO t VALUES (1, 1, 10), (2, 2, 20)")
            conn.commit()
            select_sql = (
                "WITH __mv_new_rows AS (SELECT * FROM t) "
                "SELECT k, SUM(v) AS s, COUNT(*) AS c FROM __mv_new_rows GROUP BY k"
            )
            mgr = MaterializedViewManager(conn)
            mgr.register_view(f"CREATE VIEW mv_d AS {select_sql}")
            cur.execute(f"CREATE VIEW live_d AS {select_sql}")
            conn.commit()

            def _check(step: str) -> None:
                c = conn.cursor()
                c.execute("SELECT k, s, c FROM mv_d ORDER BY k")
                mv_rows, mv_types = c.fetchall(), [d[1] for d in c.description]
                c.execute("SELECT k, s, c FROM live_d ORDER BY k")
                live_rows, live_types = c.fetchall(), [d[1] for d in c.description]
                self.assertEqual(mv_types, live_types, step)
                self.assertEqual(mv_rows, live_rows, step)

            _check("initial")
            for step, sql in (
                ("insert", "INSERT INTO t VALUES (3, 1, 5), (4, 3, 7)"),
                ("update_value", "UPDATE t SET v = v + 1 WHERE k = 1"),
                ("update_key", "UPDATE t SET k = 2 WHERE id = 4"),
                ("delete", "DELETE FROM t WHERE id = 2"),
            ):
                cur.execute(sql)
                conn.commit()
                _check(step)
            cur.execute("INSERT INTO t VALUES (9, 9, 9)")
            conn.rollback()
            _check("rollback")
        finally:
            conn.rollback()
            conn.autocommit = True
            conn.cursor().execute(f"DROP SCHEMA IF EXISTS h2203d_{tag} CASCADE")
            conn.close()


class WindowKeywordClauseTests(unittest.TestCase):
    """H22-02: unquoted column ``window`` in ``WHERE`` / ``SELECT`` must not be
    misread as a trailing ``WINDOW`` clause by the clause scanner, while real
    ``WINDOW w AS (...)`` and ``LIMIT ... OFFSET ...`` clauses stay recognized."""

    # A column may carry the name of a clause keyword (`window`, `offset`, `fetch`): the scanner must keep it
    # in the clause it belongs to. Each case is (select list, expected output names, WHERE expression, tail
    # after WHERE); `{k}` is the keyword. The oracle is the SQL as written: the parsed WHERE must be the
    # fragment between WHERE and the tail, the outputs those named.
    _NAME_CASES: Tuple[Tuple[str, Tuple[str, ...], Optional[str], Optional[str]], ...] = (
        ("id", ("id",), "{k} > 1", None),
        ("id", ("id",), "{k} IS NULL", None),
        ("id", ("id",), "{k} IS NOT NULL", None),
        ("id", ("id",), "{k} IN (1, 2)", None),
        ("id", ("id",), "{k} NOT IN (1, 2)", None),
        ("id", ("id",), "{k} BETWEEN 1 AND 2", None),
        ("id", ("id",), "{k} LIKE 'a%'", None),
        ("id", ("id",), "{k} = g", None),
        ("id", ("id",), "{k} + 1 > 2", None),
        ("id", ("id",), "{k} - 1 > 0", None),
        ("id", ("id",), "{k} * 2 > 0", None),
        ("id", ("id",), "{k} AND g", None),
        ("id", ("id",), "{k} OR g", None),
        ("id", ("id",), "{k}", None),
        ("id", ("id",), "t.{k} > 1", None),
        ("id", ("id",), "g = 1 AND {k} > 1", None),
        ("id", ("id",), "g = 1 OR {k}", None),
        ("id", ("id",), "NOT {k}", None),
        ("id", ("id",), "g = {k}", None),
        ("id", ("id",), "g < {k}", None),
        ("id", ("id",), "g > {k}", None),
        ("id", ("id",), "1 + {k} > 2", None),
        ("id", ("id",), "g BETWEEN {k} AND 5", None),
        ("id", ("id",), "g BETWEEN 1 AND {k}", None),
        ("id", ("id",), "CASE WHEN {k} > 1 THEN 1 ELSE 0 END = 1", None),
        ("id", ("id",), "CASE WHEN g > 1 THEN {k} ELSE 0 END = 1", None),
        ("id", ("id",), "CASE WHEN g > 1 THEN 1 ELSE {k} END = 1", None),
        ("id", ("id",), "g + {k} - 1 > 0", None),
        ("id", ("id",), "{k} + abs(1) > 0", None),
        ("id", ("id",), "{k} + (1) > 0", None),
        ("id", ("id",), "({k}) AND g", None),
        ("id", ("id",), "{k} AND (g)", None),
        ("id", ("id",), "{k} NOT IN (1) OR {k} IS NULL", None),
        ("id, (g + {k}) AS x", ("id", "x"), None, None),
        ("id, CAST({k} AS CHAR) AS c", ("id", "c"), None, None),
        ("{k}", ("{k}",), None, None),
        ("t.{k}", ("{k}",), None, None),
        ("id, {k}", ("id", "{k}"), None, None),
        ("id, {k}, v", ("id", "{k}", "v"), None, None),
        ("DISTINCT {k}", ("{k}",), None, None),
        ("ALL {k}", ("{k}",), None, None),
        ("id, g {k}", ("id", "{k}"), None, None),
        ("id, g {k}, v", ("id", "{k}", "v"), None, None),
        ("id, g AS {k}", ("id", "{k}"), None, None),
        ("id, g + 1 {k}", ("id", "{k}"), None, None),
        ("id, g + 1 {k}, v", ("id", "{k}", "v"), None, None),
        ("id, COUNT(*) {k}, v", ("id", "{k}", "v"), None, None),
        ("id, COALESCE({k}, 0) {k}, v", ("id", "{k}", "v"), None, None),
        ("id, {k} - 1 AS x", ("id", "x"), None, None),
        ("{k} - 1 AS x", ("x",), None, None),
        ("g, COUNT(*) AS n", ("g", "n"), None, "GROUP BY {k} - 1"),
        ("id, g AS {K}", ("id", "{K}"), None, None),
        ("id, {K}", ("id", "{K}"), "{K} > 1", None),
        ("id, {k} x", ("id", "x"), None, None),
        ("id, {k} x, v", ("id", "x", "v"), None, None),
        ("id, {k} AS x, v", ("id", "x", "v"), None, None),
        ("id, CASE WHEN {k} > 1 THEN 1 END AS c", ("id", "c"), None, None),
        ("g, COUNT(*) AS n", ("g", "n"), "{k} > 1", "GROUP BY g"),
        ("{k}, COUNT(*) AS n", ("{k}", "n"), None, "GROUP BY {k}"),
        ("{k}, g, COUNT(*) AS n", ("{k}", "g", "n"), None, "GROUP BY {k}, g"),
        ("g, {k}, COUNT(*) AS n", ("g", "{k}", "n"), None, "GROUP BY g, {k}"),
        ("g, COUNT(*) AS n", ("g", "n"), None, "GROUP BY g HAVING MAX(g) > {k}"),
        ("g, COUNT(*) AS n", ("g", "n"), None, "GROUP BY g HAVING g > {k}"),
        ("id", ("id",), None, "ORDER BY {k}"),
        ("id", ("id",), None, "ORDER BY id, {k} DESC"),
        ("id", ("id",), "{k} > 1", "ORDER BY {k} LIMIT 2"),
        ("id", ("id",), "g > 0", "ORDER BY {k}, id LIMIT 2 OFFSET 1"),
        # A LIMIT inside parentheses, or of an earlier SELECT, is closed before the keyword.
        ("id", ("id",), "id IN (SELECT id FROM t LIMIT 3) AND {k} > 1", None),
        ("id", ("id",), "id IN (SELECT id FROM t LIMIT 3 OFFSET 1) AND {k} > 1", None),
        ("id, (SELECT MAX(g) FROM t LIMIT 1) {k}", ("id", "{k}"), None, None),
        ("id, (SELECT MAX(g) FROM t LIMIT 1) {k}, v", ("id", "{k}", "v"), None, None),
        ("id, {k}", ("id", "{k}"), None, "ORDER BY id LIMIT 2"),
    )
    # Operators only some engines have, with the keyword on either side.
    _NAME_OPERATOR_CASES: Dict[Dialect, Tuple[str, ...]] = {
        Dialect.MYSQL: (
            "g DIV {k} = 1", "{k} DIV 2 = 1", "g XOR {k}", "{k} XOR g", "g <=> {k}", "{k} <=> g",
            "(g & {k}) > 0", "({k} & 1) > 0", "(g | {k}) > 1", "({k} | 1) > 1", "(g ^ {k}) > 1", "({k} ^ 1) > 1",
            "s REGEXP {k}", "{k} REGEXP 'a'", "s RLIKE {k}", "g MOD {k} = 1", "{k} MOD 2 = 0", "g % {k} = 1",
            "{k} % 2 = 0", "{k} DIV (2) = 1", "{k} XOR (g)", "{k} MOD (2) = 0", "{k} REGEXP ('a')", "BINARY {k} = 1", "s = BINARY {k}", "{k} IS TRUE", "{k} <> 1", "{k} != 1",
            "{k} NOT BETWEEN 1 AND 2", "{k} NOT LIKE 'a%'",
        ),
        Dialect.SQLITE: (
            "g & {k} > 0", "{k} & 1 > 0", "g | {k} > 1", "{k} | 1 > 1", "{k} || 'x' = 'y'", "s || {k} = 'y'",
            "{k} IS g", "g IS {k}", "{k} IS NOT g", "{k} GLOB 'a*'", "s GLOB {k}", "{k} <> 1", "{k} != 1",
            "{k} == 1", "g << {k} > 1", "{k} >> 1 > 1", "{k} NOT BETWEEN 1 AND 2", "{k} NOT LIKE 'a%'",
            "{k} IS (g)", "{k} GLOB ('a*')", "{k} LIKE ('a%')", "{k} ISNULL", "{k} NOTNULL", "{k} COLLATE NOCASE = 'a'", "~{k} > 1", "-{k} > 1", "+{k} > 1",
        ),
    }
    _NAME_KEYWORDS: Dict[Dialect, Tuple[str, ...]] = {
        Dialect.MYSQL: ("window", "offset"),
        Dialect.SQLITE: ("window", "offset", "fetch"),
    }

    def test_a_keyword_starts_its_clause_only_with_the_clause_shape(self) -> None:
        """The predicate on token lists, at the boundaries a whole view does not reach: input that ends inside
        the shape, a sign without a LIMIT count before it, and a token that is none of the three keywords."""
        from matview.sql_frontend import _open_limit_flags, _starts_trailing_clause, _tokenize_sql

        def starts(fragment: str, read: str = "postgres") -> bool:
            # The prefix keeps FETCH off the start of the text, where sqlglot reads the whole text as a command.
            tokens = _tokenize_sql(f"x {fragment}", read=read)
            keyword = max(i for i, t in enumerate(tokens) if t.token_type.name in ("WINDOW", "OFFSET", "FETCH", "LIMIT"))
            return _starts_trailing_clause(tokens, keyword, _open_limit_flags(tokens))

        for clause in (
            "WINDOW w AS (x)", "OFFSET 1", "OFFSET (1)", "OFFSET ?", "OFFSET $1",
            "FETCH FIRST 1 ROWS", "FETCH NEXT ? ROW", "FETCH FIRST (1) ROWS", "FETCH FIRST ROWS", "FETCH NEXT ROW",
            "LIMIT 1 OFFSET -1", "LIMIT ? OFFSET +1", "LIMIT (1) OFFSET -1", "LIMIT n OFFSET -1",
            "LIMIT 1 OFFSET abs(1)", "LIMIT 1 OFFSET '1'", "LIMIT 1 OFFSET x", "LIMIT f(1, (2)) OFFSET x",
            "SELECT 1 LIMIT 1 OFFSET x", "(SELECT 1) LIMIT 1 OFFSET x", "(SELECT 1 LIMIT 1) UNION (SELECT 2 LIMIT 1 OFFSET x",
        ):
            with self.subTest(clause=clause):
                self.assertTrue(starts(clause))
        for name in (
            "WINDOW", "WINDOW w", "WINDOW w AS", "WINDOW w AS x", "WINDOW w x (", "WINDOW + 1 (",
            "OFFSET", "OFFSET x", "OFFSET x y (", "OFFSET IN (1)", "OFFSET abs(1)", "OFFSET - 1", "OFFSET '1'",
            "FETCH", "FETCH FIRST", "FETCH NEXT", "FETCH FIRST FROM", "FETCH x ROWS", "FETCH FIRST x",
            "LIMIT 5", "g > 1 + OFFSET - 1", "g = OFFSET + 1",
            # The LIMIT is closed (parenthesis, SELECT or statement ends) or is not a clause (a qualified name).
            "(SELECT 1 LIMIT 1) OFFSET - 1", "LIMIT 1) OFFSET - 1", "SELECT 1 LIMIT 1; SELECT OFFSET - 1",
            "(SELECT 1 LIMIT 1) UNION SELECT OFFSET - 1", "SELECT (SELECT 1 LIMIT 1) OFFSET, 2", "t.LIMIT OFFSET - 1",
            "SELECT 1 LIMIT 1; ALTER TABLE t ADD OFFSET - 1", "LIMIT 1 (OFFSET - 1",
        ):
            with self.subTest(name=name):
                self.assertFalse(starts(name))
        self.assertFalse(starts("OFFSET DIV (1)", read="mysql"))
        # No token before the keyword: the sign has no LIMIT count to follow.
        tokens = _tokenize_sql("OFFSET -1)", read="postgres")
        self.assertFalse(_starts_trailing_clause(tokens, 0, _open_limit_flags(tokens)))
        # A LIMIT that opens the text has no token before it to be a dot.
        tokens = _tokenize_sql("LIMIT OFFSET .", read="postgres")
        self.assertTrue(_starts_trailing_clause(tokens, 1, _open_limit_flags(tokens)))

    def test_names_are_quoted_for_the_engine_and_clauses_are_left_alone(self) -> None:
        """The text the parser reads: a keyword that is a name gets the engine's identifier quote (MySQL reads a
        double-quoted word as a string), a clause keyword stays as written. PostgreSQL quotes only a keyword that
        follows AS or a dot."""
        from matview.sql_frontend import _keyword_is_a_name, _open_limit_flags, _strip_sql_comments, _tokenize_sql

        def is_name(text: str, index: int, dialect: Dialect, read: str) -> bool:
            tokens = _tokenize_sql(text, read=read)
            return _keyword_is_a_name(tokens, index, dialect, _open_limit_flags(tokens))

        name_text = "SELECT id, g window, offset, t.fetch FROM t WHERE offset > 1 GROUP BY window"
        clause_text = "SELECT id FROM t WINDOW w AS (ORDER BY id) ORDER BY id LIMIT 2 OFFSET 1"
        self.assertEqual(
            _strip_sql_comments(name_text, Dialect.MYSQL),
            "SELECT id, g `window`, `offset`, t.`fetch` FROM t WHERE `offset` > 1 GROUP BY `window`",
        )
        self.assertEqual(
            _strip_sql_comments(name_text, Dialect.SQLITE),
            'SELECT id, g "window", "offset", t."fetch" FROM t WHERE "offset" > 1 GROUP BY "window"',
        )
        # PostgreSQL reserves the words: names only after AS and a dot, quoted in the lower case it folds to.
        self.assertEqual(
            _strip_sql_comments("SELECT id, g AS Window, t.OFFSET, g AS fetch FROM t WHERE t.fetch > 1", Dialect.POSTGRES),
            'SELECT id, g AS "window", t."offset", g AS "fetch" FROM t WHERE t."fetch" > 1',
        )
        self.assertEqual(_strip_sql_comments("SELECT g AS \"Window\" FROM t OFFSET 1", Dialect.POSTGRES), 'SELECT g AS "Window" FROM t OFFSET 1')
        for dialect in (Dialect.MYSQL, Dialect.SQLITE, Dialect.POSTGRES):
            self.assertEqual(_strip_sql_comments(clause_text, dialect), clause_text)

        # SQLite has no FETCH clause: even the shape of one is a name there.
        fetch_clause = "x FETCH FIRST 1 ROWS ONLY"
        for dialect, read, expected in ((Dialect.SQLITE, "sqlite", True), (Dialect.MYSQL, "mysql", False)):
            with self.subTest(dialect=dialect.name):
                self.assertEqual(is_name(fetch_clause, 1, dialect, read), expected)
        # Only the three keywords can be names: any other token is not.
        self.assertFalse(is_name("x LIMIT 1", 1, Dialect.MYSQL, "mysql"))
        # PostgreSQL: a keyword that opens the text has no AS or dot before it.
        self.assertFalse(is_name("OFFSET AS", 0, Dialect.POSTGRES, "postgres"))
        # ... and a closing parenthesis before it is not a name position either: it ends an expression, the
        # keyword that follows starts a clause (PostgreSQL `WHERE g IN (1, 2) WINDOW w AS (...)`).
        self.assertFalse(is_name("x IN (1) WINDOW w AS (ORDER BY id)", 5, Dialect.POSTGRES, "postgres"))

    def test_a_window_clause_after_a_closing_parenthesis_ends_the_where(self) -> None:
        """`)` is no name position: the WINDOW after `IN (1, 2)` is the clause on every engine."""
        from matview.sql_frontend import parse_view_definition

        sql = self._definition("id, ROW_NUMBER() OVER w AS r", "g IN (1, 2)", "WINDOW w AS (ORDER BY id)")
        for dialect in (Dialect.POSTGRES, Dialect.SQLITE, Dialect.MYSQL):
            with self.subTest(dialect=dialect.name):
                vs = parse_view_definition(sql, known_tables={"t"}, dialect=dialect)
                self.assertEqual(vs.where_clause, "g IN (1, 2)")
                self.assertEqual([it.alias.lower() for it in vs.select_items], ["id", "r"])

    def test_open_limit_flags_follow_the_backward_definition(self) -> None:
        """The one-pass flags equal the definition they replace: going back from a token at its own parenthesis
        depth and statement, a LIMIT that is not a qualified name (`t.limit` is skipped) opens it. Random token streams over the
        tokens that matter (LIMIT, qualifier dot, parentheses, `;`, a filler word)."""
        import random

        from matview.sql_frontend import _open_limit_flags, _tokenize_sql

        def backward(tokens: Sequence[Any], index: int) -> bool:
            depth = 0
            for at in range(index - 1, -1, -1):
                name = tokens[at].token_type.name
                if name == "R_PAREN":
                    depth += 1
                elif name == "L_PAREN":
                    if depth == 0:
                        return False
                    depth -= 1
                elif depth == 0 and name == "SEMICOLON":
                    return False
                elif depth == 0 and name == "LIMIT" and (at == 0 or tokens[at - 1].token_type.name != "DOT"):
                    return True
            return False

        rng = random.Random(2202)
        pieces = ("LIMIT", "LIMIT", ".", "(", ")", "(", ")", ";", "x", "1")
        for _ in range(400):
            text = " ".join(rng.choice(pieces) for _ in range(rng.randint(1, 14)))
            tokens = _tokenize_sql(text, read="postgres")
            with self.subTest(text=text):
                self.assertEqual(_open_limit_flags(tokens), [backward(tokens, i) for i in range(len(tokens))])

    def test_quoting_the_names_reads_each_token_a_bounded_number_of_times(self) -> None:
        """Many `offset` names in one text cost time linear in its tokens, not quadratic (a regression test
        by token reads, not by wall clock): 1,600 uses read each token as often as 100 do."""
        from unittest import mock

        from matview import sql_frontend
        from matview.sql_frontend import _strip_sql_comments, _tokenize_sql

        class CountingTokens(list):  # type: ignore[type-arg]
            reads = 0

            def __getitem__(self, key: Any) -> Any:
                type(self).reads += 1
                return super().__getitem__(key)

            def __iter__(self) -> Any:
                for token in super().__iter__():
                    type(self).reads += 1
                    yield token

        def reads_per_token(uses: int, dialect: Dialect, read: str) -> float:
            sql = "SELECT " + ", ".join(f"offset - {i} AS c{i}" for i in range(uses)) + " FROM t LIMIT 1"
            CountingTokens.reads = 0
            with mock.patch.object(
                sql_frontend, "_tokenize_sql", side_effect=lambda text, read: CountingTokens(_tokenize_sql(text, read=read))
            ):
                text = _strip_sql_comments(sql, dialect)
            self.assertEqual(text.count("offset"), uses)
            return CountingTokens.reads / len(_tokenize_sql(sql, read=read))

        for dialect, read in ((Dialect.SQLITE, "sqlite"), (Dialect.MYSQL, "mysql")):
            with self.subTest(dialect=dialect.name):
                small, large = reads_per_token(100, dialect, read), reads_per_token(1600, dialect, read)
                self.assertLess(large, 20)
                self.assertLess(large, small * 1.5)

    def test_postgres_keyword_after_as_or_a_dot_is_a_name(self) -> None:
        from matview.sql_frontend import parse_view_definition

        for k in ("window", "offset", "fetch"):
            sql = f"CREATE VIEW v AS SELECT id, g AS {k}, v FROM t WHERE g > 0 AND t.{k} - 1 > 0 ORDER BY id LIMIT 2 OFFSET 1"
            with self.subTest(k=k):
                vs = parse_view_definition(sql, known_tables={"t"}, dialect=Dialect.POSTGRES)
                self.assertEqual([it.alias.lower() for it in vs.select_items], ["id", k, "v"])
                self.assertEqual((vs.where_clause or "").replace('"', ""), f"g > 0 AND t.{k} - 1 > 0")

    @staticmethod
    def _definition(select: str, where: Optional[str], tail: Optional[str]) -> str:
        return f"CREATE VIEW v AS SELECT {select} FROM t" + (f" WHERE {where}" if where else "") + (f" {tail}" if tail else "")

    def test_keyword_named_column_stays_in_its_clause(self) -> None:
        from matview.sql_frontend import parse_view_definition

        for dialect, keywords in self._NAME_KEYWORDS.items():
            cases = list(self._NAME_CASES) + [("id", ("id",), w, None) for w in self._NAME_OPERATOR_CASES[dialect]]
            for k in keywords:
                for select, names, where, tail in cases:
                    names_in = {"k": k, "K": k.capitalize()}
                    sql = self._definition(select.format(**names_in), where and where.format(**names_in), tail and tail.format(**names_in))
                    with self.subTest(dialect=dialect.name, sql=sql):
                        vs = parse_view_definition(sql, known_tables={"t"}, dialect=dialect)
                        # The label keeps the case it was written in (MySQL and SQLite show it so).
                        self.assertEqual([it.alias for it in vs.select_items], [n.format(**names_in) for n in names])
                        expected_where = where and where.format(**names_in)
                        # The keyword is read quoted ("window", `window`), which names the same column.
                        got_where = vs.where_clause and vs.where_clause.replace('"', "").replace("`", "")
                        self.assertEqual(got_where, expected_where)

    # A real clause starts at its keyword; whatever the keyword's name-or-clause reading, the WHERE ends there.
    _CLAUSE_CASES: Dict[Dialect, Tuple[str, ...]] = {
        Dialect.MYSQL: (
            "WINDOW w AS (PARTITION BY g)",
            "WINDOW `w` AS (PARTITION BY g)",
            "WINDOW w AS (ORDER BY id) ORDER BY id",
            "ORDER BY id LIMIT 2 OFFSET 1",
            "ORDER BY id LIMIT 2 OFFSET ?",
            "ORDER BY id LIMIT 2 OFFSET (1)",
            "ORDER BY id LIMIT 2, 5",
            "ORDER BY id FETCH FIRST 2 ROWS ONLY",
            "ORDER BY id FETCH NEXT ROW ONLY",
        ),
        Dialect.SQLITE: (
            "WINDOW w AS (PARTITION BY g)",
            "WINDOW \"w\" AS (PARTITION BY g)",
            "WINDOW w AS (ORDER BY id) ORDER BY id",
            "ORDER BY id LIMIT 2 OFFSET 1",
            "ORDER BY id LIMIT 2 OFFSET ?",
            "ORDER BY id LIMIT 2 OFFSET (1)",
            "ORDER BY id LIMIT 2 OFFSET @n",
            "ORDER BY id LIMIT 2 OFFSET -1",
            "ORDER BY id LIMIT (2) OFFSET -1",
            "ORDER BY id LIMIT ? OFFSET -1",
            "ORDER BY id LIMIT :n OFFSET -1",
            "ORDER BY id LIMIT 2 OFFSET abs(1)",
            "ORDER BY id LIMIT 2 OFFSET '1'",
            "ORDER BY id LIMIT 2 OFFSET 0x1",
            "ORDER BY id LIMIT 2 OFFSET ~-2",
            "ORDER BY id LIMIT 2 OFFSET true",
            "ORDER BY id LIMIT 2 OFFSET NOT 0",
            "ORDER BY id LIMIT 2 OFFSET CASE WHEN 1 THEN 1 ELSE 0 END",
            "ORDER BY id LIMIT '2' OFFSET -1",
            "ORDER BY id LIMIT 0x2 OFFSET -1",
            "ORDER BY id LIMIT true OFFSET -1",
            "ORDER BY id LIMIT CASE WHEN 1 THEN 2 ELSE 3 END OFFSET -1",
            "ORDER BY id LIMIT 2, 5",
        ),
        Dialect.POSTGRES: (
            "WINDOW w AS (PARTITION BY g)",
            "WINDOW \"w\" AS (PARTITION BY g)",
            "OFFSET 1",
            "OFFSET 1 ROWS",
            "OFFSET 1 ROW",
            "OFFSET ?",
            "OFFSET (1)",
            "OFFSET -1",
            "OFFSET +1",
            "OFFSET abs(1)",
            "OFFSET CAST(1 AS INT)",
            "OFFSET $1",
            "FETCH FIRST 2 ROWS ONLY",
            "FETCH NEXT 2 ROWS ONLY",
            "FETCH FIRST ROW ONLY",
            "FETCH NEXT ROWS ONLY",
            "FETCH FIRST (2) ROWS ONLY",
            "FETCH FIRST ? ROWS ONLY",
            "OFFSET 1 ROW FETCH NEXT 1 ROW ONLY",
            "ORDER BY id FETCH FIRST 2 ROWS ONLY",
            "ORDER BY id LIMIT 2 OFFSET 1",
        ),
    }

    def test_real_trailing_clauses_end_the_where(self) -> None:
        from matview.sql_frontend import parse_view_definition

        for dialect, tails in self._CLAUSE_CASES.items():
            for tail in tails:
                select = "id, SUM(v) OVER w AS s" if tail.startswith("WINDOW") else "id"
                sql = self._definition(select, "g > 0", tail)
                with self.subTest(dialect=dialect.name, sql=sql):
                    vs = parse_view_definition(sql, known_tables={"t"}, dialect=dialect)
                    self.assertEqual(vs.where_clause, "g > 0")
                    self.assertEqual([it.alias.lower() for it in vs.select_items], ["id", "s"] if "OVER" in select else ["id"])
                    self.assertEqual(vs.referenced_tables, ("t",))

    # Native MySQL and MariaDB: the keywords a column can carry unquoted (bare) and those the server reserves,
    # which are only readable as `t.<name>`. Values are never 0 (the shapes divide by them).
    _NATIVE_KEYWORD_COLUMNS = {"mariadb": (("window",), ("offset", "fetch")), "mysql": (("offset",), ("window", "fetch"))}
    _NATIVE_EXPRESSION_SHAPES = (
        "SELECT id FROM t WHERE {e} > 1",
        "SELECT id FROM t WHERE {e} IS NULL",
        "SELECT id FROM t WHERE {e} IN (1, 2)",
        "SELECT id FROM t WHERE {e} BETWEEN 1 AND 2",
        "SELECT id FROM t WHERE g = 1 AND {e} > 1",
        "SELECT id FROM t WHERE g = {e}",
        "SELECT id FROM t WHERE g DIV {e} = 0",
        "SELECT id FROM t WHERE {e} DIV 2 = 1",
        "SELECT id FROM t WHERE g XOR {e}",
        "SELECT id FROM t WHERE {e} <=> g",
        "SELECT id FROM t WHERE (g & {e}) > 0",
        "SELECT id FROM t WHERE ({e} | 1) > 1",
        "SELECT id FROM t WHERE s REGEXP {e}",
        "SELECT id FROM t WHERE CASE WHEN {e} > 1 THEN 1 ELSE 0 END = 1",
        "SELECT g, COUNT(*) AS n FROM t WHERE {e} > 1 GROUP BY g",
        "SELECT id, {e} FROM t",
        "SELECT {e} FROM t",
    )
    _NATIVE_QUALIFIED_SHAPES = _NATIVE_EXPRESSION_SHAPES[:2] + _NATIVE_EXPRESSION_SHAPES[-2:-1]
    _NATIVE_NAME_SHAPES = (
        "SELECT id, g {k} FROM t",
        "SELECT id, g {k}, v FROM t",
        "SELECT id, g AS {K}, v FROM t",
        "SELECT id, {K} FROM t",
        "SELECT id, COUNT(*) {k}, v FROM t GROUP BY id, v",
        "SELECT id, g + 1 {k}, v FROM t",
        "SELECT id, {k} - 1 AS x FROM t",
        "SELECT g, COUNT(*) AS n FROM t GROUP BY g, {k} - 1",
        "SELECT id, {k} x, v FROM t",
        "SELECT {k}, COUNT(*) AS n FROM t GROUP BY {k}",
        "SELECT g, MAX({k}) AS m FROM t GROUP BY g",
    )
    # The real clauses, which must still end the clause before them, and the keyword after a LIMIT that is closed.
    _NATIVE_CLAUSE_SHAPES = (
        "SELECT id, SUM(v) OVER w AS s FROM t WHERE g > 0 WINDOW w AS (PARTITION BY g)",
        "SELECT id, v FROM t ORDER BY id LIMIT 2 OFFSET 1",
        "SELECT id, v FROM t ORDER BY id LIMIT 5 OFFSET 2",
        "SELECT id, v FROM t ORDER BY id LIMIT 2, 1",
        "SELECT id, g {k} FROM t ORDER BY id LIMIT 2",
        "SELECT id, (SELECT MAX(v) FROM t LIMIT 1) {k} FROM t",
        "SELECT id FROM t WHERE id IN (SELECT id FROM (SELECT id FROM t ORDER BY id LIMIT 3) s) AND {k} > 1",
        "SELECT s.id, t.{k} FROM (SELECT id FROM t ORDER BY id LIMIT 3 OFFSET 1) s JOIN t ON t.id = s.id",
    )
    _NATIVE_BATCH = 11  # views registered together: bounds the triggers on one table (a 2 GB server is enough)

    def _native_keyword_views(self, engine: str) -> List[Tuple[str, str]]:
        bare, qualified = self._NATIVE_KEYWORD_COLUMNS[engine]
        selects = [shape.format(e=k) for k in bare for shape in self._NATIVE_EXPRESSION_SHAPES]
        selects += [shape.format(k=k, K=k.capitalize()) for k in bare for shape in self._NATIVE_NAME_SHAPES]
        selects += [shape.format(e=f"t.{k}") for k in qualified for shape in self._NATIVE_QUALIFIED_SHAPES]
        selects += [shape.format(k=bare[0]) for shape in self._NATIVE_CLAUSE_SHAPES]
        return [(f"v{i}", select) for i, select in enumerate(selects)]

    def _check_native_batch(self, h: Harness, views: List[Tuple[str, str]]) -> None:
        from matview_sync import MaterializedViewManager

        tag = uuid.uuid4().hex[:8]
        conn = h.connect()
        try:
            cur = conn.cursor()
            cur.execute(f"CREATE DATABASE h2202_{tag}")
            cur.execute(f"USE h2202_{tag}")
            cur.execute(
                "CREATE TABLE t (id INT PRIMARY KEY, g INT, v INT, s VARCHAR(20), "
                "`window` INT, `offset` INT, `fetch` INT)"
            )
            cur.execute("INSERT INTO t VALUES (1, 1, 10, '1', 1, 1, 2), (2, 1, 20, '2', 2, 2, 1), (3, 2, 30, NULL, NULL, NULL, 3)")
            conn.commit()

            mgr = MaterializedViewManager(conn)
            for name, select in views:
                mgr.register_view(f"CREATE VIEW {name} AS {select}", accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"])
                cur.execute(f"CREATE VIEW live_{name} AS {select}")
            conn.commit()

            def _key(row: Tuple[Any, ...]) -> Tuple[Tuple[bool, Any], ...]:
                return tuple((x is None, x) for x in row)

            def _check(step: str) -> None:
                for name, select in views:
                    cur.execute(f"SELECT * FROM {name}")
                    mv_rows = sorted(cur.fetchall(), key=_key)
                    mv_cols = [(d[0], d[1]) for d in cur.description]  # labels compared in the case written
                    cur.execute(f"SELECT * FROM live_{name}")
                    live_rows = sorted(cur.fetchall(), key=_key)
                    live_cols = [(d[0], d[1]) for d in cur.description]
                    self.assertEqual(mv_cols, live_cols, f"{step} {select}: column names and types")
                    self.assertEqual(mv_rows, live_rows, f"{step} {select}: rows")

            _check("initial")
            cur.execute("INSERT INTO t VALUES (4, 2, 40, 'a', 3, 3, 4), (5, 2, 50, 'b', 4, 4, 5)")
            conn.commit()
            _check("insert")
            cur.execute("UPDATE t SET `window` = 5, `offset` = 5, v = 11, s = '5' WHERE id = 1")
            cur.execute("UPDATE t SET `window` = 7, `offset` = 1 WHERE id = 2")
            cur.execute("UPDATE t SET t.`offset` = 6, t.`fetch` = 7, g = 1 WHERE id = 3")
            conn.commit()
            _check("update")
            cur.execute("DELETE FROM t WHERE id = 5")
            conn.commit()
            _check("delete")
            cur.execute("INSERT INTO t VALUES (9, 9, 99, 'z', 99, 99, 99)")
            conn.rollback()
            _check("rollback")
        finally:
            try:
                conn.rollback()
            except Exception:
                pass
            try:
                conn.cursor().execute(f"DROP DATABASE IF EXISTS h2202_{tag}")
                conn.commit()
            finally:
                conn.close()

    # PostgreSQL reserves the three words as names, except after AS and after a dot.
    _POSTGRES_SHAPES = (
        "SELECT id, g AS {k} FROM t",
        "SELECT id, g AS {k}, v FROM t",
        "SELECT id, g AS {k} FROM t ORDER BY id LIMIT 2",
        "SELECT id, g AS {K} FROM t",
        "SELECT id, t.{k} FROM t",
        "SELECT t.{k} FROM t",
        "SELECT id, t.{k} AS {k} FROM t",
        "SELECT id FROM t WHERE g > 0 AND t.{k} - 1 > 0",
        "SELECT id FROM t WHERE t.{k} IS NULL",
        "SELECT t.{k}, COUNT(*) AS n FROM t GROUP BY t.{k}",
        "SELECT g, MAX(t.{k}) AS m FROM t GROUP BY g",
        "SELECT id, SUM(v) OVER w AS s FROM t WHERE g > 0 WINDOW w AS (PARTITION BY g)",
        "SELECT id, ROW_NUMBER() OVER w AS r FROM t WHERE g IN (1, 2) WINDOW w AS (ORDER BY id)",
        "SELECT id, v FROM t ORDER BY id LIMIT 2 OFFSET 1",
        "SELECT id, v FROM t ORDER BY id OFFSET 1",
        "SELECT id, v FROM t ORDER BY id OFFSET 1 ROWS FETCH FIRST 2 ROWS ONLY",
        "SELECT id, v FROM t ORDER BY id FETCH NEXT ROW ONLY",
    )

    @unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN not set")
    def test_native_postgres_keyword_aliases_and_qualified_names_match_the_live_view(self) -> None:
        from matview_sync import MaterializedViewManager

        harnesses = _native("postgres")
        if not harnesses:
            self.skipTest("no PostgreSQL server")
        selects = []
        for shape in self._POSTGRES_SHAPES:
            for k in ("window", "offset", "fetch") if "{k}" in shape or "{K}" in shape else ("",):
                selects.append(shape.format(k=k, K=k.capitalize()))
        views = [(f"v{i}", select) for i, select in enumerate(selects)]
        for h in harnesses:
            tag = uuid.uuid4().hex[:8]
            conn = h.connect()
            try:
                cur = conn.cursor()
                cur.execute(f"CREATE SCHEMA h2202_{tag}")
                cur.execute(f"SET search_path TO h2202_{tag}")
                cur.execute('CREATE TABLE t (id INT PRIMARY KEY, g INT, v INT, "window" INT, "offset" INT, "fetch" INT)')
                cur.execute("INSERT INTO t VALUES (1, 1, 10, 1, 1, 2), (2, 1, 20, 2, 2, 1), (3, 2, 30, NULL, NULL, 3)")
                conn.commit()
                mgr = MaterializedViewManager(conn)
                for name, select in views:
                    mgr.register_view(f"CREATE VIEW {name} AS {select}")
                for name, select in views:
                    cur.execute(f"CREATE VIEW live_{name} AS {select}")
                conn.commit()

                def _key(row: Tuple[Any, ...]) -> Tuple[Tuple[bool, Any], ...]:
                    return tuple((x is None, x) for x in row)

                def _check(step: str) -> None:
                    for name, select in views:
                        cur.execute(f"SELECT * FROM {name}")
                        mv_rows = sorted(cur.fetchall(), key=_key)
                        mv_cols = [(d[0], d[1]) for d in cur.description]
                        cur.execute(f"SELECT * FROM live_{name}")
                        live_rows = sorted(cur.fetchall(), key=_key)
                        live_cols = [(d[0], d[1]) for d in cur.description]
                        self.assertEqual(mv_cols, live_cols, f"{h.label} {step} {select}: column names and types")
                        self.assertEqual(mv_rows, live_rows, f"{h.label} {step} {select}: rows")

                _check("initial")
                cur.execute("INSERT INTO t VALUES (4, 2, 40, 3, 3, 4), (5, 2, 50, 4, 4, 5)")
                conn.commit()
                _check("insert")
                cur.execute('UPDATE t SET "window" = 5, "offset" = 5, v = 11 WHERE id = 1')
                cur.execute('UPDATE t SET "window" = 7, "offset" = 1, g = 2 WHERE id = 2')
                conn.commit()
                _check("update")
                cur.execute("DELETE FROM t WHERE id = 5")
                conn.commit()
                _check("delete")
                cur.execute("INSERT INTO t VALUES (9, 9, 99, 99, 99, 99)")
                conn.rollback()
                _check("rollback")
            finally:
                try:
                    conn.rollback()
                    cur = conn.cursor()
                    cur.execute(f"DROP SCHEMA IF EXISTS h2202_{tag} CASCADE")
                    conn.commit()
                finally:
                    conn.close()

    @unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN not set")
    def test_native_keyword_named_columns_match_the_live_view(self) -> None:
        harnesses = _native("mariadb", "mysql")
        if not harnesses:
            self.skipTest("no MySQL or MariaDB server")
        for h in harnesses:
            views = self._native_keyword_views(h.engine)
            for first in range(0, len(views), self._NATIVE_BATCH):
                with self.subTest(engine=h.label, views=first):
                    self._check_native_batch(h, views[first : first + self._NATIVE_BATCH])


class OrderSensitiveFullRefreshUpdateTests(unittest.TestCase):
    """H23-02: order-sensitive tier-3 full refreshes on SQLite and MySQL/MariaDB
    must watch each trigger source's scan-order columns (PK, implicit rowid, and
    index key / partial-index WHERE columns) so scan-order-changing UPDATEs stay
    exact against the live view, while order-insensitive tier-3 views and updates
    to unreferenced, unindexed columns still skip the refresh."""

    @staticmethod
    def _sqlite_trigger_watched_columns(ddl: str) -> tuple[set[str], set[str]]:
        """Extract (OF-list columns, WHEN-clause OLD/NEW columns) from a SQLite
        UPDATE trigger DDL using sqlglot tokenization and AST parsing."""
        import sqlglot
        from sqlglot import exp as sg_exp
        from matview.sql_frontend import parse_sql_ast

        toks = sqlglot.tokenize(ddl, read="sqlite")
        of_cols: set[str] = set()
        for i, tok in enumerate(toks):
            if tok.text.upper() == "UPDATE" and i + 1 < len(toks) and toks[i + 1].text.upper() == "OF":
                j = i + 2
                while j < len(toks) and toks[j].text.upper() != "ON":
                    if toks[j].text != ",":
                        of_cols.add(toks[j].text.lower())
                    j += 1
                break
        when_cols: set[str] = set()
        when_idx = next((i for i, t in enumerate(toks) if t.text.upper() == "WHEN"), None)
        begin_idx = next((i for i, t in enumerate(toks) if t.text.upper() == "BEGIN"), None)
        if when_idx is not None and begin_idx is not None and when_idx < begin_idx:
            when_sql = ddl[toks[when_idx].end + 1 : toks[begin_idx].start].strip()
            when_ast = parse_sql_ast(when_sql, dialect=Dialect.SQLITE)
            if when_ast is not None:
                for col in when_ast.find_all(sg_exp.Column):
                    if col.table.lower() in ("old", "new"):
                        when_cols.add(col.name.lower())
        return of_cols, when_cols

    def test_sqlite_tier3_scan_order_columns_guard_and_all_d1_repros(self) -> None:
        from matview_sync import MaterializedViewManager

        # 1. Live SQLite DDL check via sqlglot tokens/AST + behavioral total_changes
        # check: watched columns include referenced (g, v) + PK (id) + index entry
        # (w) + partial-index WHERE (p), and exclude unreferenced, unindexed (u).
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INT, v INT, w INT, p INT, u INT)")
            conn.execute("CREATE INDEX tw ON t(g, w)")
            conn.execute("CREATE INDEX tp ON t(g) WHERE p > 0")
            conn.execute("INSERT INTO t VALUES (1, 1, 10, 1, 1, 0), (2, 1, 20, 2, 1, 0)")
            conn.commit()
            mgr = MaterializedViewManager(conn)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                mgr.register_view("CREATE VIEW mv_gc AS SELECT g, group_concat(v) AS a FROM t GROUP BY g")
            by_name = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'").fetchall())
            bu_ddl = next(ddl for name, ddl in by_name.items() if name.endswith("__t_bu"))
            au_ddl = next(ddl for name, ddl in by_name.items() if name.endswith("__t_au"))
            bu_of, _ = self._sqlite_trigger_watched_columns(bu_ddl)
            au_of, au_when = self._sqlite_trigger_watched_columns(au_ddl)
            for col in ("g", "v", "id", "w", "p"):
                self.assertIn(col, bu_of)
                self.assertIn(col, au_of)
                self.assertIn(col, au_when)
            self.assertNotIn("u", bu_of)
            self.assertNotIn("u", au_of)
            self.assertNotIn("u", au_when)
            before = conn.total_changes
            conn.execute("UPDATE t SET u = 99 WHERE id = 2")
            conn.commit()
            self.assertEqual(conn.total_changes - before, 1, "unindexed unreferenced UPDATE must skip refresh")
        finally:
            conn.close()

        # 2. Implicit-rowid table (no declared PK): OF list keeps rowid/_rowid_/oid
        # (so unindexed u updates skip the trigger) and SET rowid/oid stays exact.
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE t_nr (g INT, v INT, u INT)")
            conn.execute("INSERT INTO t_nr VALUES (1, 10, 0), (1, 20, 0)")
            conn.commit()
            mgr = MaterializedViewManager(conn)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                mgr.register_view("CREATE VIEW mv_nr AS SELECT g, group_concat(v) AS a FROM t_nr GROUP BY g")
            conn.execute("CREATE VIEW live_nr AS SELECT g, group_concat(v) AS a FROM t_nr GROUP BY g")
            conn.commit()
            by_name = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'").fetchall())
            au_ddl = next(ddl for name, ddl in by_name.items() if name.endswith("__t_nr_au"))
            au_of, au_when = self._sqlite_trigger_watched_columns(au_ddl)
            self.assertIn("rowid", au_of)
            self.assertIn("_rowid_", au_of)
            self.assertIn("oid", au_of)
            self.assertIn("rowid", au_when)
            self.assertNotIn("u", au_of)
            self.assertNotIn("u", au_when)
            before = conn.total_changes
            conn.execute("UPDATE t_nr SET u = 99 WHERE rowid = 1")
            conn.commit()
            self.assertEqual(conn.total_changes - before, 1, "implicit-rowid table must skip unindexed UPDATE")
            conn.execute("UPDATE t_nr SET rowid = 10 WHERE rowid = 1")
            conn.commit()
            self.assertEqual(
                conn.execute("SELECT * FROM mv_nr ORDER BY g").fetchall(),
                conn.execute("SELECT * FROM live_nr ORDER BY g").fetchall(),
            )
        finally:
            conn.close()

        # 3. Order-insensitive tier-3 views must keep narrow guards even when an
        # unrelated column has a non-binary collation, or when LIMIT is over a
        # one-row aggregate, inside EXISTS, or totally ordered by the subquery's PK.
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g INT, v INT, w INT, name TEXT COLLATE NOCASE)"
            )
            conn.execute("CREATE INDEX tw ON t(w)")
            conn.execute("CREATE TABLE s (id INTEGER PRIMARY KEY, k INT)")
            conn.execute("INSERT INTO t VALUES (1, 1, 10, 1, 'a'), (2, 1, 20, 2, 'A')")
            conn.execute("INSERT INTO s VALUES (1, 1), (2, 2)")
            conn.commit()
            mgr = MaterializedViewManager(conn)
            order_insensitive_views = [
                ("mv_det_ua", "SELECT g, COUNT(*) AS n FROM t GROUP BY g UNION ALL SELECT -1, 0"),
                ("mv_det_u", "SELECT g, COUNT(*) AS n FROM t GROUP BY g UNION SELECT -1, 0"),
                ("mv_det_lim_agg", "SELECT COUNT(g) AS n FROM t LIMIT 1"),
                ("mv_det_exists_lim", "SELECT k FROM s WHERE EXISTS (SELECT 1 FROM t WHERE t.g = s.k LIMIT 1)"),
                ("mv_det_in_pk_lim", "SELECT k FROM s WHERE k IN (SELECT g FROM t ORDER BY id LIMIT 3)"),
                ("mv_det_win_rn_pk", "SELECT v, row_number() OVER (ORDER BY id) AS rn FROM t"),
                ("mv_det_win_rank", "SELECT v, rank() OVER (ORDER BY v) AS r FROM t"),
                ("mv_det_union_lim", "SELECT v FROM t WHERE g = 1 UNION SELECT v FROM t WHERE g = 2 ORDER BY 1 LIMIT 5"),
            ]
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                for vname, vsel in order_insensitive_views:
                    mgr.register_view(f"CREATE VIEW {vname} AS {vsel}")
            before = conn.total_changes
            conn.execute("UPDATE t SET w = w + 1")
            conn.commit()
            self.assertEqual(
                conn.total_changes - before,
                2,
                "order-insensitive tier-3 views must skip refresh on unreferenced indexed column UPDATE",
            )
        finally:
            conn.close()

        # 3b. Nested scopes: keyless inner table, nullable SQLite PK, CTE shadowing
        # a base table, and nested self-join qualifier matching.
        for label, ddl_stmts, seed_stmts, sel, upd_stmt in (
            (
                "nested_lim_nopk",
                ("CREATE TABLE s (id INTEGER PRIMARY KEY, x INT)", "CREATE TABLE t (id INT, g INT, v INT)"),
                ("INSERT INTO s VALUES (1, 1)", "INSERT INTO t VALUES (5, 1, 10), (5, 1, 20)"),
                "SELECT s.x, (SELECT v FROM t WHERE t.g = s.x ORDER BY id LIMIT 1) AS fv FROM s",
                "UPDATE t SET rowid = 100 WHERE v = 10",
            ),
            (
                "nested_gc_nopk",
                ("CREATE TABLE s (id INTEGER PRIMARY KEY, x INT)", "CREATE TABLE t (id INT, g INT, v INT)"),
                ("INSERT INTO s VALUES (1, 1)", "INSERT INTO t VALUES (5, 1, 10), (5, 1, 20)"),
                "SELECT s.x, (SELECT group_concat(v ORDER BY id) FROM t WHERE t.g = s.x) AS gc FROM s",
                "UPDATE t SET rowid = 100 WHERE v = 10",
            ),
            (
                "nested_nullable_pk_gc",
                ("CREATE TABLE s (id INTEGER PRIMARY KEY, x INT)", "CREATE TABLE t (id INT PRIMARY KEY, g INT, v INT)"),
                ("INSERT INTO s VALUES (1, 1)", "INSERT INTO t VALUES (NULL, 1, 10), (NULL, 1, 20)"),
                "SELECT s.x, (SELECT group_concat(v ORDER BY id) FROM t WHERE t.g = s.x) AS gc FROM s",
                "UPDATE t SET rowid = 100 WHERE v = 10",
            ),
            (
                "nested_nullable_pk_lim",
                ("CREATE TABLE t (id INT PRIMARY KEY, g INT, v INT)",),
                ("INSERT INTO t VALUES (NULL, 1, 10), (NULL, 1, 20)",),
                "SELECT v FROM (SELECT v FROM t ORDER BY id LIMIT 1) d",
                "UPDATE t SET rowid = 100 WHERE v = 10",
            ),
            (
                "nested_nullable_pk_in",
                ("CREATE TABLE s (id INTEGER PRIMARY KEY, x INT)", "CREATE TABLE t (id INT PRIMARY KEY, g INT, v INT)"),
                ("INSERT INTO s VALUES (1, 1), (2, 2)", "INSERT INTO t VALUES (NULL, 1, 10), (NULL, 1, 20)"),
                "SELECT x FROM s WHERE x IN (SELECT v / 10 FROM t ORDER BY id LIMIT 1)",
                "UPDATE t SET rowid = 100 WHERE v = 10",
            ),
            (
                "cte_shadows_base_table",
                ("CREATE TABLE t (id INTEGER PRIMARY KEY, v INT)", "CREATE TABLE t2 (id INTEGER PRIMARY KEY, v INT)"),
                ("INSERT INTO t2 VALUES (1, 10), (2, 20)",),
                "WITH t AS (SELECT v, 1 AS id FROM t2) SELECT v FROM t ORDER BY id LIMIT 1",
                "UPDATE t2 SET id = 10 WHERE id = 1",
            ),
            (
                "nested_self_join_qualifier",
                (
                    "CREATE TABLE s (id INTEGER PRIMARY KEY, x INT)",
                    "CREATE TABLE t (id INTEGER PRIMARY KEY, g INT, v INT, w INT)",
                    "CREATE INDEX tw ON t(g, w)",
                ),
                ("INSERT INTO s VALUES (1, 1)", "INSERT INTO t VALUES (1, 1, 10, 1), (2, 1, 20, 2)"),
                "SELECT s.x, (SELECT group_concat(b.v ORDER BY a.id) FROM t a JOIN t b ON a.g = b.g WHERE a.g = s.x) AS gc FROM s",
                "UPDATE t SET w = 0 WHERE id = 2",
            ),
        ):
            with self.subTest(shape=label):
                conn = sqlite3.connect(":memory:")
                try:
                    for stmt in (*ddl_stmts, *seed_stmts):
                        conn.execute(stmt)
                    conn.commit()
                    mgr = MaterializedViewManager(conn)
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        mgr.register_view(f"CREATE VIEW mv_{label} AS {sel}")
                    conn.execute(f"CREATE VIEW live_{label} AS {sel}")
                    conn.commit()
                    conn.execute(upd_stmt)
                    conn.commit()
                    self.assertEqual(
                        conn.execute(f"SELECT * FROM mv_{label}").fetchall(),
                        conn.execute(f"SELECT * FROM live_{label}").fetchall(),
                    )
                finally:
                    conn.close()

        # 4. Declared `rowid` column: implicit rowid is accessed via `_rowid_`/`oid`,
        # not the declared `rowid` column.
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE t_dr (rowid INT, g INT, v INT, u INT)")
            conn.execute("INSERT INTO t_dr VALUES (1, 1, 10, 0), (2, 1, 20, 0)")
            conn.commit()
            mgr = MaterializedViewManager(conn)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                mgr.register_view("CREATE VIEW mv_dr AS SELECT g, group_concat(v) AS a FROM t_dr GROUP BY g")
            conn.execute("CREATE VIEW live_dr AS SELECT g, group_concat(v) AS a FROM t_dr GROUP BY g")
            conn.commit()
            conn.execute("UPDATE t_dr SET oid = 100 WHERE v = 10")
            conn.commit()
            self.assertEqual(
                conn.execute("SELECT * FROM mv_dr ORDER BY g").fetchall(),
                conn.execute("SELECT * FROM live_dr ORDER BY g").fetchall(),
            )
        finally:
            conn.close()

        # 5. Generated index column (both VIRTUAL and STORED): updating the base
        # column feeding the indexed generated column must refresh the view.
        for gen_kind in ("VIRTUAL", "STORED"):
            with self.subTest(gen_kind=gen_kind):
                conn = sqlite3.connect(":memory:")
                try:
                    conn.execute(
                        f"CREATE TABLE t_gen (id INTEGER PRIMARY KEY, g INT, v INT, w INT, "
                        f"gw INT GENERATED ALWAYS AS (-w) {gen_kind}, u INT)"
                    )
                    conn.execute("CREATE INDEX tg ON t_gen(g, gw, v)")
                    conn.execute("INSERT INTO t_gen (id, g, v, w, u) VALUES (1, 1, 10, 1, 0), (2, 1, 20, 2, 0)")
                    conn.commit()
                    mgr = MaterializedViewManager(conn)
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        mgr.register_view("CREATE VIEW mv_gen AS SELECT g, group_concat(v) AS a FROM t_gen GROUP BY g")
                    conn.execute("CREATE VIEW live_gen AS SELECT g, group_concat(v) AS a FROM t_gen GROUP BY g")
                    conn.commit()
                    conn.execute("UPDATE t_gen SET w = 100 WHERE id = 1")
                    conn.commit()
                    self.assertEqual(
                        conn.execute("SELECT * FROM mv_gen ORDER BY g").fetchall(),
                        conn.execute("SELECT * FROM live_gen ORDER BY g").fetchall(),
                    )
                finally:
                    conn.close()

        # 6. Native SQLite differential regressions covering every tier-3 shape
        # across PK update, secondary-index update, unindexed column update,
        # INSERT, DELETE, and ROLLBACK.
        shapes = [
            ("gc_direct", "SELECT g, group_concat(v) AS a FROM t GROUP BY g"),
            ("gc_derived", "SELECT g, a FROM (SELECT g, group_concat(v) AS a FROM t GROUP BY g) AS d"),
            ("limit_derived", "SELECT v FROM (SELECT v FROM t LIMIT 1) AS d"),
            ("gc_cte", "WITH c AS (SELECT g, group_concat(v) AS a FROM t GROUP BY g) SELECT g, a FROM c"),
            ("gc_union_all", "SELECT g, group_concat(v) AS a FROM t GROUP BY g UNION ALL SELECT 99, 'x'"),
            (
                "gc_recursive_cte",
                "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 2) "
                "SELECT n, (SELECT group_concat(v) FROM t WHERE g = r.n) AS a FROM r",
            ),
            ("order_ties_limit_derived", "SELECT g, v FROM (SELECT g, v FROM t ORDER BY g LIMIT 1) AS d"),
            ("correlated_scalar_subq", "SELECT id, (SELECT group_concat(v) FROM t t2 WHERE t2.g = t.g) AS a FROM t"),
            ("win_rn_empty", "SELECT v, row_number() OVER () AS rn FROM t"),
            ("win_rn_ties", "SELECT g, v, row_number() OVER (ORDER BY g) AS rn FROM t"),
            ("win_fv_ties", "SELECT g, v, first_value(v) OVER (ORDER BY g) AS fv FROM t"),
            ("win_gc_empty", "SELECT v, group_concat(v) OVER () AS gc FROM t"),
        ]
        for with_idx in (False, True):
            for label, sel in shapes:
                with self.subTest(with_idx=with_idx, shape=label):
                    conn = sqlite3.connect(":memory:")
                    try:
                        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INT, v INT, w INT, u INT)")
                        if with_idx:
                            conn.execute("CREATE INDEX tw ON t(g, w)")
                        conn.execute(
                            "INSERT INTO t VALUES (1, 1, 10, 1, 0), (2, 1, 20, 2, 0), "
                            "(5, 2, 30, 3, 0), (6, 2, 40, 4, 0)"
                        )
                        conn.commit()
                        mgr = MaterializedViewManager(conn)
                        with warnings.catch_warnings():
                            warnings.simplefilter("ignore")
                            mgr.register_view(f"CREATE VIEW mv_{label} AS {sel}")
                        conn.execute(f"CREATE VIEW live_{label} AS {sel}")
                        conn.commit()

                        def _exact_rows(rows: list[tuple[object, ...]]) -> list[tuple[tuple[str, object], ...]]:
                            typed = [tuple((type(x).__name__, x) for x in r) for r in rows]
                            return sorted(typed, key=lambda r: tuple((t, v is None, str(v)) for t, v in r))

                        def _eq(step: str) -> None:
                            mv_rows = _exact_rows(conn.execute(f"SELECT * FROM mv_{label}").fetchall())
                            live_rows = _exact_rows(conn.execute(f"SELECT * FROM live_{label}").fetchall())
                            self.assertEqual(mv_rows, live_rows, f"{label} with_idx={with_idx} {step}")

                        _eq("initial")
                        conn.execute("UPDATE t SET id = 100 WHERE id = 1")
                        conn.commit()
                        _eq("pk_update")
                        conn.execute("UPDATE t SET w = 0 WHERE id = 2")
                        conn.commit()
                        _eq("idx_col_update")
                        conn.execute("UPDATE t SET u = 99 WHERE id = 2")
                        conn.commit()
                        _eq("unindexed_col_update")
                        conn.execute("INSERT INTO t VALUES (4, 1, 25, 3, 0)")
                        conn.commit()
                        _eq("insert")
                        conn.execute("DELETE FROM t WHERE id = 100")
                        conn.commit()
                        _eq("delete")
                        conn.execute("UPDATE t SET w = -5 WHERE id = 4")
                        conn.rollback()
                        _eq("rollback")
                    finally:
                        conn.close()

        # 7. Collation tie-breaking (NOCASE UNION, explicit COLLATE DISTINCT, and
        # NOCASE GROUP BY) and STRICT integer SUM overflow order sensitivity.
        for label, tbl_ddl, view_sel in (
            (
                "nocase_union",
                "CREATE TABLE t_nc (id INTEGER PRIMARY KEY, x TEXT COLLATE NOCASE, u INT)",
                "SELECT x FROM t_nc UNION SELECT x FROM t_nc",
            ),
            (
                "nocase_nested_union",
                "CREATE TABLE t_nc (id INTEGER PRIMARY KEY, x TEXT COLLATE NOCASE, u INT)",
                "SELECT x FROM t_nc UNION ALL SELECT 'q' UNION SELECT 'z'",
            ),
            (
                "nocase_union_derived_star",
                "CREATE TABLE t_nc (id INTEGER PRIMARY KEY, x TEXT COLLATE NOCASE, u INT)",
                "SELECT 'z' AS x UNION SELECT * FROM (SELECT x FROM t_nc)",
            ),
            (
                "explicit_collate_distinct",
                "CREATE TABLE t_nc (id INTEGER PRIMARY KEY, x TEXT, u INT)",
                "SELECT DISTINCT x COLLATE NOCASE AS x FROM t_nc UNION ALL SELECT 'z'",
            ),
            (
                "nocase_distinct_star",
                "CREATE TABLE t_nc (id INTEGER PRIMARY KEY, x TEXT COLLATE NOCASE, u INT)",
                "SELECT DISTINCT d.* FROM (SELECT x FROM t_nc) d UNION ALL SELECT 'z'",
            ),
            (
                "nocase_group_by",
                "CREATE TABLE t_nc (id INTEGER PRIMARY KEY, x TEXT COLLATE NOCASE, u INT)",
                "SELECT x, COUNT(*) AS n FROM t_nc GROUP BY x UNION ALL SELECT 'z', 0",
            ),
            (
                "nocase_group_by_ordinal",
                "CREATE TABLE t_nc (id INTEGER PRIMARY KEY, x TEXT COLLATE NOCASE, u INT)",
                "SELECT x AS n, COUNT(*) AS c FROM t_nc GROUP BY 1 UNION ALL SELECT 'z', 0",
            ),
            (
                "nocase_group_by_alias",
                "CREATE TABLE t_nc (id INTEGER PRIMARY KEY, x TEXT COLLATE NOCASE, u INT)",
                "SELECT x AS n, COUNT(*) AS c FROM t_nc GROUP BY n UNION ALL SELECT 'z', 0",
            ),
            (
                "nocase_min",
                "CREATE TABLE t_nc (id INTEGER PRIMARY KEY, x TEXT COLLATE NOCASE, u INT)",
                "SELECT MIN(x) AS m FROM t_nc UNION ALL SELECT 'z'",
            ),
        ):
            with self.subTest(shape=label):
                conn = sqlite3.connect(":memory:")
                try:
                    conn.execute(tbl_ddl)
                    conn.execute("INSERT INTO t_nc VALUES (1, 'a', 0), (2, 'A', 0)")
                    conn.commit()
                    mgr = MaterializedViewManager(conn)
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        mgr.register_view(f"CREATE VIEW mv_{label} AS {view_sel}")
                    conn.execute(f"CREATE VIEW live_{label} AS {view_sel}")
                    conn.commit()
                    self.assertEqual(
                        conn.execute(f"SELECT * FROM mv_{label}").fetchall(),
                        conn.execute(f"SELECT * FROM live_{label}").fetchall(),
                    )
                    conn.execute("UPDATE t_nc SET id = 10 WHERE id = 1")
                    conn.commit()
                    self.assertEqual(
                        conn.execute(f"SELECT * FROM mv_{label}").fetchall(),
                        conn.execute(f"SELECT * FROM live_{label}").fetchall(),
                    )
                finally:
                    conn.close()

        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE t_ovf (id INTEGER PRIMARY KEY, v INT) STRICT")
            conn.execute("INSERT INTO t_ovf VALUES (1, -5), (2, 9223372036854775807), (3, 5)")
            conn.commit()
            mgr = MaterializedViewManager(conn)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                mgr.register_view("CREATE VIEW mv_ovf AS SELECT SUM(v) AS s FROM t_ovf UNION ALL SELECT 0")
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("UPDATE t_ovf SET id = 100 WHERE id = 1")
            conn.rollback()
        finally:
            conn.close()

    def test_sqlite_scan_order_classification_regressions(self) -> None:
        """Minimized repros that kill faults surviving the D1 corpus: composite-PK
        coverage must need every key column, a window disqualifies the one-row
        aggregate LIMIT shortcut, a non-DISTINCT set operation needs a total ORDER
        BY under NOCASE, and a ROWS frame keeps a counting window order-sensitive."""
        base_t = (
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g INT, v INT, w INT)",
            "INSERT INTO t VALUES (1, 1, 10, 1), (2, 1, 20, 2), (3, 2, 10, 3)",
        )
        nocase_t = (
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g INT, v INT, w INT, name TEXT COLLATE NOCASE)",
            "INSERT INTO t VALUES (1, 1, 10, 1, 'a'), (2, 1, 10, 2, 'A'), (3, 2, 30, 3, 'b')",
        )
        cases = (
            (
                "composite_pk_needs_every_key_column",
                (
                    "CREATE TABLE t (a INT, b INT, v INT, PRIMARY KEY (a, b)) WITHOUT ROWID",
                    "INSERT INTO t VALUES (1, 1, 10), (1, 2, 20)",
                    "CREATE TABLE s (id INTEGER PRIMARY KEY, k INT)",
                    "INSERT INTO s VALUES (1, 10), (2, 20)",
                ),
                "SELECT k FROM s WHERE k IN (SELECT v FROM t ORDER BY a LIMIT 1)",
                ("UPDATE t SET b = 0 WHERE v = 20",),
            ),
            (
                "window_is_not_a_one_row_aggregate",
                base_t,
                "SELECT v, COUNT(*) OVER () AS n FROM t LIMIT 1",
                ("UPDATE t SET id = 0 WHERE id = 2",),
            ),
            (
                "union_all_order_by_nocase_is_not_total",
                nocase_t,
                "SELECT name, w FROM t UNION ALL SELECT 'zz', 0 ORDER BY 1, 2 LIMIT 1",
                ("UPDATE t SET w = 1", "UPDATE t SET id = 0 WHERE id = 2"),
            ),
            (
                "rows_frame_count_window_is_order_sensitive",
                base_t,
                "SELECT w, count(*) OVER (ORDER BY v ROWS UNBOUNDED PRECEDING) AS c FROM t",
                ("UPDATE t SET id = 0 WHERE id = 2", "UPDATE t SET id = 9 WHERE id = 1"),
            ),
        )
        for label, setup, sel, dml in cases:
            with self.subTest(shape=label):
                conn = sqlite3.connect(":memory:")
                try:
                    for stmt in setup:
                        conn.execute(stmt)
                    conn.commit()
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {sel}")
                    conn.execute(f"CREATE VIEW live AS {sel}")
                    conn.commit()

                    def _typed(view: str) -> list[tuple[tuple[str, object], ...]]:
                        rows = conn.execute(f"SELECT * FROM {view}").fetchall()
                        typed = [tuple((type(x).__name__, x) for x in r) for r in rows]
                        return sorted(typed, key=repr)

                    self.assertEqual(_typed("mv"), _typed("live"), f"{label} initial")
                    for stmt in dml:
                        conn.execute(stmt)
                        conn.commit()
                        self.assertEqual(_typed("mv"), _typed("live"), f"{label} after {stmt}")
                finally:
                    conn.close()

    @unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN not set")
    def test_native_mysql_mariadb_order_sensitive_full_refresh_pk_update(self) -> None:
        from matview_sync import MaterializedViewManager

        for h in _native("mysql", "mariadb"):
            with self.subTest(engine=h.label):
                tag = uuid.uuid4().hex[:8]
                conn = h.connect()
                try:
                    cur = conn.cursor()
                    cur.execute(f"CREATE DATABASE h2302_{tag}")
                    cur.execute(f"USE h2302_{tag}")
                    cur.execute("CREATE TABLE t (id INT PRIMARY KEY, g INT, v INT, w INT, u INT, KEY tw (g, w))")
                    cur.execute("INSERT INTO t VALUES (1, 1, 10, 1, 0), (2, 1, 20, 2, 0)")
                    cur.execute("CREATE TABLE t_nu (u INT UNIQUE, g INT, v INT, w INT, KEY tw (g, w))")
                    cur.execute("INSERT INTO t_nu VALUES (NULL, 1, 10, 1), (NULL, 1, 20, 2)")
                    conn.commit()

                    mgr = MaterializedViewManager(conn)
                    accept = ["MYSQL_NO_TRUNCATE_TRIGGER"]
                    views = [
                        ("mv_gc", "SELECT g, GROUP_CONCAT(v) AS a FROM t GROUP BY g"),
                        ("mv_ja", "SELECT g, JSON_ARRAYAGG(v) AS a FROM t GROUP BY g"),
                        ("mv_ug", "SELECT GROUP_CONCAT(v) AS a FROM t"),
                        ("mv_der", "SELECT g, a FROM (SELECT g, GROUP_CONCAT(v) AS a FROM t GROUP BY g) AS d"),
                        ("mv_cte", "WITH c AS (SELECT g, GROUP_CONCAT(v) AS a FROM t GROUP BY g) SELECT g, a FROM c"),
                        ("mv_nu", "SELECT g, GROUP_CONCAT(v) AS a FROM t_nu GROUP BY g"),
                    ]
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        for name, sel in views:
                            mgr.register_view(f"CREATE VIEW {name} AS {sel}", accept_limitations=accept)
                            cur.execute(f"CREATE VIEW live_{name} AS {sel}")
                    conn.commit()

                    def _check(step: str) -> None:
                        for name, _ in views:
                            cur.execute(f"SELECT * FROM {name}")
                            mv_rows = sorted(cur.fetchall())
                            cur.execute(f"SELECT * FROM live_{name}")
                            live_rows = sorted(cur.fetchall())
                            self.assertEqual(mv_rows, live_rows, f"{step} {name}")

                    _check("initial")
                    cur.execute("UPDATE t SET id = 3 WHERE id = 1")
                    conn.commit()
                    _check("pk_update")
                    cur.execute("UPDATE t SET w = 0 WHERE id = 2")
                    conn.commit()
                    _check("idx_col_update")
                    cur.execute("UPDATE t_nu SET w = 0 WHERE v = 20")
                    conn.commit()
                    _check("nullable_unique_idx_col_update")
                    cur.execute("UPDATE t SET u = 99 WHERE id = 2")
                    conn.commit()
                    _check("unindexed_col_update")
                    cur.execute("INSERT INTO t VALUES (0, 1, 5, 3, 0)")
                    conn.commit()
                    _check("insert")
                    cur.execute("DELETE FROM t WHERE id = 3")
                    conn.commit()
                    _check("delete")
                    cur.execute("UPDATE t SET id = 99 WHERE id = 0")
                    conn.rollback()
                    _check("rollback")
                finally:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    try:
                        conn.cursor().execute(f"DROP DATABASE IF EXISTS h2302_{tag}")
                        conn.commit()
                    finally:
                        conn.close()


class BindObjectNameTests(unittest.TestCase):
    def test_only_the_generated_shape_carries_a_time(self) -> None:
        names = binding._common
        self.assertEqual(names.bind_object_time(names.bind_object_name(1234)), 1234)
        prefix, token = names.BIND_OBJECT_PREFIX, "0123456789abcdef"
        for other in (names.bind_object_name(), f"{prefix}1_my_report", f"{prefix}1_{token}0", f"{prefix}1_{token[:-1]}F",
                      f"{prefix}x_{token}", f"{prefix}\u00b2_{token}", f"{prefix}_{token}", f"x{prefix}1_{token}"):
            self.assertIsNone(names.bind_object_time(other), other)

    def test_owned_pymysql_connection_keeps_the_callers_tls_mode(self) -> None:
        # Preferred (no TLS options: plain TCP where the server has no TLS,
        # as MariaDB 10.11 in CI), required and disabled TLS each stay as the
        # caller set them: the owned connection is built with PyMySQL's own
        # mode flags equal to the caller's.
        import pymysql

        real_connect = pymysql.connect
        for options in ({}, {"ssl_verify_cert": True}, {"ssl_disabled": True}):
            caller = real_connect(host="127.0.0.1", user="u", defer_connect=True, **options)
            opened: List[Any] = []
            connect = binding.owned_connector(caller)
            assert connect is not None
            with mock.patch.object(pymysql, "connect", lambda **kw: opened.append(real_connect(defer_connect=True, **kw))):
                connect()
            owned = opened[0]
            self.assertEqual((owned.ssl, getattr(owned, "_ssl_required", None)),
                             (caller.ssl, getattr(caller, "_ssl_required", None)), options)
            if caller.ssl and getattr(caller, "_ssl_required", True):
                self.assertIs(owned.ctx, caller.ctx)


class SQLiteDriverLibraryTests(unittest.TestCase):
    """The binder's private database runs on the caller's own SQLite library
    (its driver module), so the version check passes whatever driver the
    caller uses; a driver without an authorizer reports tables, not columns."""

    SCHEMA = ("CREATE TABLE t(a INTEGER PRIMARY KEY, b TEXT)", "CREATE VIEW vt AS SELECT a, b FROM t")

    @staticmethod
    def _stand_in_driver(version: Optional[str] = None, fresh_ddl: Tuple[str, ...] = ()) -> Any:
        """A ``pysqlite3``-named stand-in over sqlite3 whose library reports ``version`` when given and
        whose every new connection starts with the objects ``fresh_ddl`` creates (as sqlean's
        ``define`` extension does)."""
        import types

        class Connection(sqlite3.Connection):
            pass

        Connection.__module__ = "pysqlite3.dbapi2"

        def connect(database: str, isolation_level: Optional[str] = None) -> Any:
            conn = sqlite3.connect(database, isolation_level=isolation_level, factory=Connection)
            if version is not None:
                conn.create_function("sqlite_version", 0, lambda: version)
            for stmt in fresh_ddl:
                conn.execute(stmt)
            return conn

        module = types.ModuleType("pysqlite3")
        setattr(module, "connect", connect)
        return module

    def _bind(self, raw: Any, select: str = "SELECT a, b FROM vt", create_schema: bool = True) -> Any:
        for stmt in self.SCHEMA if create_schema else ():
            raw.cursor().execute(stmt)
        session = binding.capture_session(raw)
        assert isinstance(session, RegistrationSession), session
        return binding.bind_view(session, select, binding.owned_connector(raw))

    def test_private_database_is_opened_with_the_callers_driver(self) -> None:
        module = self._stand_in_driver(version="9.9.9")
        with mock.patch.dict(sys.modules, {"pysqlite3": module}):
            raw = getattr(module, "connect")(":memory:", isolation_level=None)
            bound = self._bind(raw)
            # The default (stdlib) private database runs another library: refused, never bound.
            session = binding.capture_session(raw)
            assert isinstance(session, RegistrationSession)
            stdlib = binding.bind_view(session, "SELECT a, b FROM vt")
        self.assertIsInstance(stdlib, CannotBind)
        self.assertEqual(cast(CannotBind, stdlib).reason, BindFailure.CONNECTION_MISMATCH)
        self.assertIsInstance(bound, BoundView, bound)
        self.assertEqual(cast(BoundView, bound).base_tables, frozenset({("main", "t")}))

    FRESH = ("CREATE TABLE drv_define(name TEXT PRIMARY KEY, body TEXT)", "CREATE VIEW drv_v AS SELECT name FROM drv_define")

    def _caller(self, module: Any) -> Any:
        raw = getattr(module, "connect")(":memory:", isolation_level=None)
        for stmt in self.SCHEMA:
            raw.execute(stmt)
        return raw

    def test_objects_every_fresh_connection_of_the_driver_has_are_not_foreign(self) -> None:
        """sqlean with its extensions enabled opens every database with a ``sqlean_define`` table: it
        is the driver's own, not a foreign object, and is not replayed into the private database."""
        module = self._stand_in_driver(fresh_ddl=self.FRESH)
        with mock.patch.dict(sys.modules, {"pysqlite3": module}):
            raw = self._caller(module)
            self.assertEqual({r[0] for r in raw.execute("SELECT name FROM sqlite_schema")},
                             {"drv_define", "sqlite_autoindex_drv_define_1", "drv_v", "t", "vt"})
            bound = self._bind(raw, create_schema=False)
            self.assertIsInstance(bound, BoundView, bound)
            self.assertEqual(cast(BoundView, bound).base_tables, frozenset({("main", "t")}))
            # A view over the driver's own table binds too: the table is there, once.
            over_driver = self._bind(raw, "SELECT name FROM drv_v", create_schema=False)
            self.assertIsInstance(over_driver, BoundView, over_driver)
            self.assertEqual(cast(BoundView, over_driver).base_tables, frozenset({("main", "drv_define")}))

    def test_a_private_database_with_other_objects_than_a_fresh_one_is_refused(self) -> None:
        """The isolation guarantee: only what a fresh connection of the driver has is accepted, so the
        schema is never replayed into a database of the caller's (or anyone's) own."""
        module = self._stand_in_driver(fresh_ddl=self.FRESH)
        foreign = (
            ("an extra table", "CREATE TABLE foreign_t(x)"),
            ("a trigger", "CREATE TRIGGER foreign_trg AFTER INSERT ON drv_define BEGIN SELECT 1; END"),
            ("the driver's table redefined", None),
        )
        with mock.patch.dict(sys.modules, {"pysqlite3": module}):
            raw = self._caller(module)
            session = binding.capture_session(raw)
            assert isinstance(session, RegistrationSession), session
            for label, ddl in foreign:
                def connect(ddl: Optional[str] = ddl) -> Any:
                    conn = getattr(module, "connect")(":memory:", isolation_level=None)
                    if ddl is None:
                        conn.execute("DROP VIEW drv_v")
                        conn.execute("DROP TABLE drv_define")
                        conn.execute("CREATE TABLE drv_define(name TEXT PRIMARY KEY, body TEXT, extra)")
                        conn.execute("CREATE VIEW drv_v AS SELECT name FROM drv_define")
                    else:
                        conn.execute(ddl)
                    return conn

                with self.subTest(label):
                    refused = binding.bind_view(session, "SELECT a, b FROM vt", connect)
                    self.assertIsInstance(refused, CannotBind)
                    self.assertEqual(cast(CannotBind, refused).reason, BindFailure.CONNECTION_MISMATCH)
        # The stdlib driver: a populated database is refused as before.
        plain = sqlite3.connect(":memory:", isolation_level=None)
        plain.execute("CREATE TABLE t(a INTEGER PRIMARY KEY, b TEXT)")
        plain_session = binding.capture_session(plain)
        assert isinstance(plain_session, RegistrationSession), plain_session
        refused = binding.bind_view(plain_session, "SELECT a, b FROM t", lambda: plain)
        self.assertEqual(cast(CannotBind, refused).reason, BindFailure.CONNECTION_MISMATCH)

    def test_sqlean_with_extensions_enabled_binds(self) -> None:
        try:
            import sqlean  # type: ignore
        except ImportError:
            self.skipTest("sqlean is not installed")
        sqlean.extensions.enable_all()
        raw = sqlean.connect(":memory:", isolation_level=None)
        try:
            self.assertIn("sqlean_define", {r[0] for r in raw.execute("SELECT name FROM sqlite_schema")})
            bound = self._bind(raw)
        finally:
            raw.close()
        self.assertIsInstance(bound, BoundView, bound)
        self.assertEqual(cast(BoundView, bound).base_tables, frozenset({("main", "t")}))

    def test_installed_drivers_bind_on_their_own_library(self) -> None:
        import importlib

        bound_by: Dict[str, Any] = {}
        for name in ("apsw", "sqlcipher3", "libsql_experimental", "sqlean"):
            try:
                module = importlib.import_module(name)
            except ImportError:
                continue
            raw = module.Connection(":memory:") if name == "apsw" else module.connect(":memory:", isolation_level=None)
            try:
                bound_by[name] = self._bind(raw)
            finally:
                raw.close()
        for name, bound in bound_by.items():
            with self.subTest(driver=name):
                self.assertIsInstance(bound, BoundView, bound)
                self.assertEqual(cast(BoundView, bound).base_tables, frozenset({("main", "t")}))
                self.assertEqual(cast(BoundView, bound).output_names, ("a", "b"))


class _TupleOnlyCursor:
    """A cursor that, like libSQL's, accepts query parameters only as a tuple."""

    def __init__(self, cursor: sqlite3.Cursor) -> None:
        self._cursor = cursor

    def execute(self, sql: str, parameters: Any = ()) -> "_TupleOnlyCursor":
        if not isinstance(parameters, tuple):
            raise TypeError(f"argument 'parameters': {type(parameters).__name__!r} object cannot be converted to 'PyTuple'")
        self._cursor.execute(sql, parameters)
        return self

    def fetchall(self) -> List[Tuple[Any, ...]]:
        return self._cursor.fetchall()

    def close(self) -> None:
        self._cursor.close()


class _TupleOnlyConnection:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def cursor(self) -> _TupleOnlyCursor:
        return _TupleOnlyCursor(self._conn.cursor())


class TupleOnlyParametersTests(unittest.TestCase):
    """libSQL rejects a list of query parameters with a TypeError: every parameter sequence the
    binder passes to the driver is a tuple."""

    def test_catalog_reads_pass_tuples(self) -> None:
        raw = sqlite3.connect(":memory:", isolation_level=None)
        raw.execute("CREATE TABLE t(a)")
        raw.execute("CREATE TRIGGER trg_a AFTER INSERT ON t BEGIN SELECT 1; END")
        raw.execute("CREATE TRIGGER trg_b AFTER DELETE ON t BEGIN SELECT 1; END")
        conn = _TupleOnlyConnection(raw)
        try:
            found = binding.trigger_relations(conn, "sqlite", ["trg_b", "trg_a", "trg_a"])
            none = binding.trigger_relations(conn, "sqlite", ["trg_none"])
            resolved = binding.resolve_relations(conn, "sqlite", ["T", "missing"])
        except TypeError as exc:
            self.fail(f"the driver rejected the parameters: {exc}")
        self.assertEqual(found, frozenset({("main", "t")}))
        self.assertEqual(none, frozenset())
        self.assertEqual(resolved, (("main", "t"), None))


class _ScriptedPostgresCursor:
    """A PostgreSQL catalog that answers the binder's reads from a script: the
    dependency rows it is built with (the shape of ``_DEPS_SQL``), the session's
    effective schemas, the (schema, object) pairs the definition resolved by
    name or stores in its columns' types, and who can create in which schema."""

    def __init__(
        self,
        dependency_rows: List[Tuple[Any, ...]],
        effective: Sequence[str] = ("public",),
        named: Sequence[Tuple[Any, ...]] = (),
        column_types: Sequence[Tuple[str, str]] = (),
        creators: Optional[Dict[str, List[Tuple[Any, ...]]]] = None,
        pins: Optional[Dict[str, List[str]]] = None,
    ) -> None:
        self.dependency_rows = dependency_rows
        self.effective = list(effective)
        self.named = list(named)
        self.column_types = list(column_types)
        # schema -> [(holder role or PUBLIC, holder is the owner, holder is PUBLIC, login roles that are members)]
        self.creators = creators or {}
        # search_path setting a function pins -> the schemas the server reads from it
        self.pins = pins or {}
        self.rows: List[Tuple[Any, ...]] = []

    def execute(self, sql: str, params: Any = ()) -> None:
        self.rows = []
        if sql.startswith("SELECT version()"):
            self.rows = [("PostgreSQL 18", "db", "1", "18.7", "owner", False)]
        elif sql.startswith("SELECT current_setting('search_path')"):
            self.rows = [("app",)]
        elif sql.startswith("SELECT set_config('search_path', %s, true), current_schemas"):
            self.rows = [("app", self.pins.get(params[0], []))]
        elif "current_schemas(false)" in sql:
            self.rows = [(self.effective,)]
        elif sql.startswith("SELECT current_user"):
            self.rows = [("registrar",)]
        elif "regclass::oid" in sql:
            self.rows = [(1,)]
        elif sql.startswith("WITH RECURSIVE d("):
            self.rows = [("k", "integer", None, False)]
        elif sql.startswith("WITH RECURSIVE ty("):
            self.rows = self.column_types
        elif "WHERE n.nspname = ANY(%s)" in sql:
            self.rows = [(s, public, owner, holder, who)
                         for s in params[0] for holder, owner, public, who in self.creators.get(s, [])]
        elif "CROSS JOIN LATERAL" in sql and "pg_rewrite" in sql:
            self.rows = [(nsp, what, *(rest + [None, None])[:2]) for nsp, what, *rest in map(list, self.named)]
        elif "FROM pg_depend d" in sql:
            self.rows = self.dependency_rows
        elif "pg_get_viewdef" in sql:
            self.rows = [(None, "SELECT k FROM public.t")]

    def fetchall(self) -> List[Tuple[Any, ...]]:
        return self.rows

    def close(self) -> None:
        pass


class _ScriptedPostgres:
    autocommit = True

    def __init__(self, dependency_rows: List[Tuple[Any, ...]], **catalog: Any) -> None:
        self._cursor = _ScriptedPostgresCursor(dependency_rows, **catalog)

    def cursor(self) -> _ScriptedPostgresCursor:
        return self._cursor

    def rollback(self) -> None:
        pass


class PostgresCodeSearchPathTests(unittest.TestCase):
    """The schemas generated functions search: the registering session's schemas
    that no other role can create objects in. A schema others can create in is
    left out when nothing the view needs lives there and refuses the view when
    something does (the schema the maintenance objects are created in, a
    function, operator, type or collation resolved by name, a column type), with
    the statements that remove the cause. The native outcome (the stored view
    equal to the live view after an attacker planted an exact-match function or
    operator) is test_pg_search_path_hijack.py."""

    @staticmethod
    def _bind(**catalog: Any) -> Any:
        from matview.binding import _postgres

        dependency = (True, 7, 0, "app", "t", "r", None, None, None, None, None, False, False, False)
        session = RegistrationSession(
            engine="postgres", server_version="18.7", identity=("PostgreSQL 18", "db", "1"), settings=(),
            default_schema="app", temp_relations=frozenset(),
        )
        return _postgres.bind(cast(Any, _ScriptedPostgres([dependency], **catalog)), session, "SELECT k FROM t")

    def _refused(self, **catalog: Any) -> CannotBind:
        bound = self._bind(**catalog)
        self.assertIsInstance(bound, CannotBind, bound)
        refused = cast(CannotBind, bound)
        self.assertEqual(refused.reason, BindFailure.CREATABLE_SCHEMA)
        return refused

    def test_schemas_nobody_else_can_create_in_make_the_path_in_the_sessions_order(self) -> None:
        bound = self._bind(effective=("app", "ext", "public"))
        self.assertIsInstance(bound, BoundView, bound)
        self.assertEqual(cast(BoundView, bound).code_search_path, ("app", "ext", "public"))

    def test_a_creatable_schema_nothing_needs_is_left_out(self) -> None:
        creatable = {"shared": [("PUBLIC", False, True, [])]}
        bound = self._bind(effective=("app", "shared"), creators=creatable)
        self.assertIsInstance(bound, BoundView, bound)
        self.assertEqual(cast(BoundView, bound).code_search_path, ("app",))
        # A group nobody but the registrant's own roles can log in through creates nothing.
        bound = self._bind(effective=("app", "shared"), creators={"shared": [("team", False, False, [])]})
        self.assertEqual(cast(BoundView, bound).code_search_path, ("app", "shared"))

    def test_the_schema_the_objects_are_created_in_cannot_be_creatable_and_the_statements_name_the_cause(self) -> None:
        refused = self._refused(effective=("app", "public"),
                                creators={"app": [("mallory", False, False, ["eve", "mallory"])]})
        self.assertIn('"eve", "mallory" can create objects in "app"', refused.detail)
        self.assertIn('REVOKE CREATE ON SCHEMA "app" FROM "mallory"', refused.detail)
        self.assertIn("lower(varchar)", refused.detail)
        self.assertIn("one of the alternatives named above", refused.remedy)
        public = self._refused(effective=("app",), creators={"app": [("PUBLIC", False, True, [])]})
        self.assertIn('every role (PUBLIC) can create objects in "app"', public.detail)
        self.assertIn('REVOKE CREATE ON SCHEMA "app" FROM PUBLIC', public.detail)
        # The owner can grant itself CREATE again, so the owner is handed over, not revoked: the
        # database owner through pg_database_owner too.
        for holder in ("mallory", "pg_database_owner"):
            with self.subTest(owner=holder):
                owned = self._refused(effective=("app",), creators={"app": [(holder, True, False, ["mallory"])]})
                self.assertIn('ALTER SCHEMA "app" OWNER TO "registrar"', owned.detail)
                self.assertNotIn("REVOKE", owned.detail)

    def test_a_creatable_schema_that_holds_something_the_view_resolved_by_name_refuses_it(self) -> None:
        creatable = {"ext": [("mallory", False, False, ["mallory"])]}
        for what, kwargs in (
            ("function shout", {"named": [("ext", "function shout")]}),
            ("operator =", {"named": [("ext", "operator =")]}),
            ("type mood", {"column_types": [("ext", "type mood")]}),
        ):
            with self.subTest(what=what):
                refused = self._refused(effective=("app", "ext"), creators=creatable, **kwargs)
                self.assertIn(f"the view uses {what}", refused.detail)
                self.assertIn('REVOKE CREATE ON SCHEMA "ext" FROM "mallory"', refused.detail)
        # The same schema, trusted, serves the view.
        bound = self._bind(effective=("app", "ext"), named=[("ext", "function shout")])
        self.assertEqual(cast(BoundView, bound).code_search_path, ("app", "ext"))

    def test_a_schema_outside_the_path_that_holds_something_the_view_names_is_checked_too(self) -> None:
        creatable = {"ext": [("mallory", False, False, ["mallory"])]}
        refused = self._refused(effective=("app",), creators=creatable, named=[("ext", "function f")])
        self.assertIn("the view uses function f", refused.detail)
        self.assertIn('REVOKE CREATE ON SCHEMA "ext" FROM "mallory"', refused.detail)
        bound = self._bind(effective=("app",), named=[("ext", "function f")])
        self.assertEqual(cast(BoundView, bound).code_search_path, ("app",))

    def test_a_function_that_pins_a_path_with_a_creatable_schema_is_refused_whatever_the_sessions_path(self) -> None:
        creatable = {"shared": [("mallory", False, False, ["mallory"])]}
        named = [("app", "function f", None, "app, shared")]
        refused = self._refused(effective=("app",), creators=creatable, named=named, pins={"app, shared": ["app", "shared"]})
        self.assertIn("which runs with search_path app, shared", refused.detail)
        self.assertIn('REVOKE CREATE ON SCHEMA "shared" FROM "mallory"', refused.detail)
        bound = self._bind(effective=("app",), named=named, pins={"app, shared": ["app", "shared"]})
        self.assertEqual(cast(BoundView, bound).code_search_path, ("app",))
        self.assertNotIn("ALTER FUNCTION", refused.detail)

    def test_an_explicit_pg_catalog_keeps_its_place_in_the_path(self) -> None:
        bound = self._bind(effective=("app", "pg_catalog", "ext"))
        self.assertEqual(cast(BoundView, bound).code_search_path, ("app", "pg_catalog", "ext"))

    def test_a_function_whose_body_uses_the_callers_path_is_refused_when_a_schema_would_be_left_out(self) -> None:
        creatable = {"shared": [("mallory", False, False, ["mallory"])]}
        signature = 'app.f(integer)'
        refused = self._refused(effective=("app", "shared"), creators=creatable,
                                named=[("app", "function f", signature)])
        self.assertIn(f"the view calls {signature}, whose body resolves names through the search_path", refused.detail)
        self.assertIn(f'ALTER FUNCTION {signature} SET search_path = "app"', refused.detail)
        self.assertNotIn('"shared"', refused.detail.split("ALTER FUNCTION")[1])  # only schemas nobody else can create in
        # With no schema of its own that a trusted path could serve, there is no such alternative.
        only = self._refused(effective=("shared",), creators=creatable, named=[("shared", "function f", signature)])
        self.assertNotIn("ALTER FUNCTION", only.detail)
        # Nothing left out, nothing to resolve differently.
        bound = self._bind(effective=("app", "shared"), named=[("app", "function f", signature)])
        self.assertEqual(cast(BoundView, bound).code_search_path, ("app", "shared"))

    def test_generated_functions_record_the_path_and_an_offline_plan_the_applying_sessions(self) -> None:
        from types import SimpleNamespace

        from matview.dialects.pg_statement import PgStatementMaintenanceMixin

        def clause(path: Tuple[str, ...]) -> str:
            return PgStatementMaintenanceMixin._pg_search_path_clause(
                cast(Any, SimpleNamespace(view=SimpleNamespace(code_search_path=path)))
            )

        self.assertEqual(clause(("app", "My S", 'q"t', "order")),
                         'SET search_path = pg_catalog, "app", "My S", "q""t", "order", pg_temp')
        self.assertEqual(clause(("app", "pg_catalog")), 'SET search_path = "app", "pg_catalog", pg_temp')
        self.assertEqual(clause(()), "SET search_path FROM CURRENT")


class PostgresRowSecurityBindTests(unittest.TestCase):
    """A table the view reads with row-level security enabled (``relrowsecurity``
    of the catalog row) is refused by the binder, naming the statement that
    removes the cause; one without it binds. The native outcome (the view equal
    to the live view once the statement ran) is test_pg_row_level_security.py."""

    @staticmethod
    def _bind(relkind: str, row_security: bool) -> Any:
        from matview.binding import _postgres

        dependency = (True, 7, 0, "s", "t", relkind, None, None, None, None, None, False, False, row_security)
        session = RegistrationSession(
            engine="postgres", server_version="18.7", identity=("PostgreSQL 18", "db", "1"), settings=(),
            default_schema="public", temp_relations=frozenset(),
        )
        return _postgres.bind(cast(Any, _ScriptedPostgres([dependency])), session, "SELECT k FROM t")

    def test_a_table_with_row_security_is_refused_with_the_statement_that_removes_it(self) -> None:
        for relkind in ("r", "p"):
            with self.subTest(relkind=relkind):
                bound = self._bind(relkind, True)
                self.assertIsInstance(bound, CannotBind)
                refused = cast(CannotBind, bound)
                self.assertEqual(refused.reason, BindFailure.ROW_LEVEL_SECURITY)
                self.assertIn('ALTER TABLE "s"."t" DISABLE ROW LEVEL SECURITY', refused.detail)
                self.assertIn("DISABLE ROW LEVEL SECURITY", refused.remedy)

    def test_a_table_without_row_security_binds(self) -> None:
        for relkind in ("r", "p"):
            with self.subTest(relkind=relkind):
                bound = self._bind(relkind, False)
                self.assertIsInstance(bound, BoundView, bound)
                self.assertEqual(cast(BoundView, bound).base_tables, frozenset({("s", "t")}))


class ShadowComparisonTests(unittest.TestCase):
    def test_shadow_comparison_with_the_python_model(self) -> None:
        report: Dict[str, Any] = {}
        for h in HARNESSES:
            session = _session(h)
            corpus = shadow_corpus(h)
            if not os.environ.get(SHADOW_FULL_ENV):
                corpus = corpus[::SHADOW_SAMPLE_STRIDE]
            results = [compare(h, session, case, select, n) for n, (case, select) in enumerate(corpus)]
            counts = Counter(cls for r in results for cls in {c for c, _ in r.classes})
            report[h.label] = {
                "views": len(results),
                "agreeing": sum(1 for r in results if not r.classes),
                "counts": dict(sorted(counts.items())),
                "cases": [dataclasses.asdict(r) for r in results if r.classes],
            }
            print(f"\n[binder shadow] {h.label}: {len(results)} views, {report[h.label]['agreeing']} agree; "
                  + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())), file=sys.stderr)
            self.assertEqual(h.leftovers(), [])
            # The binder itself must never fail on the fuzzer's views (they
            # all execute natively by construction of the generator).
            fuzz_unbound = [r for r in results if r.case.startswith("fuzz/")
                            and any(c.startswith("cannot_bind") for c, _ in r.classes)]
            self.assertEqual(fuzz_unbound, [])
        path = os.environ.get(REPORT_ENV)
        if path:
            with open(path, "w") as fh:
                json.dump(report, fh, indent=1, default=str)


# --------------------------------------------------------------------------
# Known model defects found by the shadow comparison (TODO.md, M1 findings).
# Each asserts the divergence observed today, value by value, so that nothing
# else (a refusal, a crash) satisfies it; the fix (M2/M3/M4) fails the test and
# turns it into a regression test of the correct behaviour.
# --------------------------------------------------------------------------


def _mv_vs_live(h: Harness, tables: Sequence[str], seed: Sequence[str], select: str, dml: Sequence[str],
                probe: str = "SELECT * FROM {v}") -> Tuple[Any, Any]:
    """(MV, live view) results of ``probe`` after registering ``select`` as a
    materialized view and running ``dml``: description names and rows."""
    from matview_sync import MaterializedViewManager

    conn = h.caller() if h.engine != "sqlite" else sqlite3.connect(":memory:", isolation_level=None)
    tag = uuid.uuid4().hex[:6]
    mv, live = f"m1kd_mv_{tag}", f"m1kd_live_{tag}"
    try:
        for stmt in seed:
            h.run(conn, stmt)
        if h.engine != "sqlite":
            conn.commit()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            manager = MaterializedViewManager(conn)
            manager.register_view(f"CREATE VIEW {mv} AS {select}", ignore_limitations=True,
                                  accept_limitations=_MODEL_OPT_INS)
        h.run(conn, f"CREATE VIEW {live} AS {select}")
        for stmt in dml:
            h.run(conn, stmt)
        if h.engine != "sqlite":
            conn.commit()
        out = []
        for view in (mv, live):
            cur = conn.cursor()
            cur.execute(probe.format(v=view))
            out.append(([d[0] for d in cur.description], sorted(cur.fetchall(), key=repr)))
            cur.close()
        if h.engine != "sqlite":
            conn.commit()
            manager.drop_view(mv)
            h.run(conn, f"DROP VIEW {live}")
            for table in tables:
                h.run(conn, f"DROP TABLE {table}")
            conn.commit()
        return out[0], out[1]
    finally:
        if h.engine == "sqlite":
            conn.close()
        else:
            h.release(conn)


def _native(*engines: str) -> List[Harness]:
    return [h for h in HARNESSES if h.engine in engines]


_MYSQL_TYPE_VIEWS = (
    "SELECT g, SUM(i) AS r FROM m1_rt GROUP BY g",
    "SELECT id, UPPER(v) AS r FROM m1_rt",
    "SELECT id, s + s AS r FROM m1_rt",
)


def _stored_and_native_types(h: Harness, select: str) -> Tuple[List[str], List[str]]:
    """(types of the registered materialized view as users read it, bound
    types of the definition)."""
    from matview_sync import MaterializedViewManager

    b = _bind(h, select)
    assert isinstance(b, BoundView), b
    mv = f"m2kd_{uuid.uuid4().hex[:6]}"
    conn = h.caller()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            manager = MaterializedViewManager(conn)
            manager.register_view(f"CREATE VIEW {mv} AS {select}", ignore_limitations=True,
                                  accept_limitations=_MODEL_OPT_INS)
        cur = conn.cursor()
        stored = h._attrs(cur, mv) if isinstance(h, PostgresHarness) else cast(MySQLHarness, h)._columns(cur, mv)
        conn.commit()
        manager.drop_view(mv)
        conn.commit()
    finally:
        h.release(conn)
    return [t for _, t, _ in stored], [o.native_type for o in b.outputs]


class KnownModelDefects(unittest.TestCase):
    """Minimized real defects of the current model, found by the shadow
    comparison and confirmed against the live view (TODO.md, "M1 findings").
    The USING/NATURAL and CTE-shadowing defects, fixed by M3, are regression
    tests in test_engine_dependencies.py."""

    def test_sqlite_group_key_loses_the_live_views_affinity(self) -> None:
        mv, live = _mv_vs_live(
            HARNESSES[0], ("b",),
            ["CREATE TABLE b (id INT PRIMARY KEY, a_id INT)", "INSERT INTO b VALUES (1, 5)"],
            "SELECT a_id, COUNT(*) AS n FROM b GROUP BY a_id", [], probe="SELECT * FROM {v} WHERE a_id = '5'")
        self.assertEqual((mv[1], live[1]), ([], [(5, 1)]))

    def test_unaliased_expression_columns_are_renamed(self) -> None:
        mv, live = _mv_vs_live(
            HARNESSES[0], ("b",), ["CREATE TABLE b (id INT PRIMARY KEY, a_id INT)", "INSERT INTO b VALUES (1, 5)"],
            "SELECT a_id, COUNT(*) FROM b GROUP BY a_id", [])
        self.assertEqual((mv[0], live[0]), (["a_id", "col_1"], ["a_id", "COUNT(*)"]))

    @unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN not set")
    def test_postgres_cast_keeps_its_type_modifier(self) -> None:
        """Fixed by M2 (stored types from the bound view)."""
        self.assertEqual(
            _stored_and_native_types(_native("postgres")[0], "SELECT id, amount::numeric(6,1) AS a FROM m1_ta"),
            (["integer", "numeric(6,1)"], ["integer", "numeric(6,1)"]))

    @unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN not set")
    def test_mysql_stored_types_are_the_native_types(self) -> None:
        """Fixed by M2: SUM, string and integer expressions were widened to
        decimal(65,s), varchar(191) and bigint."""
        h = _native("mysql", "mariadb")[0]
        for select in _MYSQL_TYPE_VIEWS:
            with self.subTest(select=select):
                stored, bound = _stored_and_native_types(h, select)
                self.assertEqual((stored, bound), ([t for _, t, _ in h.live_view_outputs(select)],) * 2)

if __name__ == "__main__":
    unittest.main(verbosity=2)

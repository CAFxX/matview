"""Shapes of ``FROM``: parenthesized joins, functions in ``FROM`` and plain-view
inlining.

The oracle is the original SELECT, run by the same engine on the same tables:
rows with their multiplicities and types after population and after every write.
A view is maintained so that it matches, or refused where a case says so.

SQLite runs in process; PostgreSQL and MySQL/MariaDB need POSTGRES_DSN /
MYSQL_DSN and are skipped without them.
"""

from __future__ import annotations

import os
import random
import sqlite3
import threading
import time
import uuid
import warnings
from collections import Counter
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlsplit

import pytest
import sqlglot
from hypothesis import given, settings
from hypothesis import strategies as st

from matview import MaterializedViewManager, UnsupportedMaterializedViewError, generate_materialized_view
from matview.engines import Dialect
from matview.from_shapes import function_items, group_members, has_parenthesized_join, is_join_group, reads_from_function
from matview.name_binding import qualify_pg_query, refuse_captured_view_columns
from matview.sql_frontend import inline_plain_views, parse_view_definition

PG_DSN = os.environ.get("POSTGRES_DSN")
MY_DSN = os.environ.get("MYSQL_DSN")
needs_pg = pytest.mark.skipif(not PG_DSN, reason="needs POSTGRES_DSN (native PostgreSQL)")
needs_my = pytest.mark.skipif(not MY_DSN, reason="needs MYSQL_DSN (native MySQL/MariaDB)")

# One schema (database) per process: the tests run in parallel against one server.
# Unique per process, also across hosts that share a server.
NAMESPACE = f"mv_shapes_{os.getpid()}_{uuid.uuid4().hex[:8]}"
TABLES = ("u", "v", "x")
PLAIN_VIEWS = {
    "pv": "SELECT id, g, w FROM x",
    # A parenthesized join inside a plain view.
    "pvp": "SELECT u.id, v.g, u.w FROM (u JOIN v ON v.g = u.g)",
}
CAPTURE = "is also named 'pv'"


# --- Engines -----------------------------------------------------------------


class _Engine:
    dialect: Dialect
    schema: str  # What a schema-qualified name is written with.

    def run(self, sql: str, writer: bool = False) -> List[tuple]:
        conn = self.writer if writer else self.reader
        cur = conn.cursor()
        try:
            cur.execute(sql)
            return [tuple(r) for r in cur.fetchall()] if cur.description else []
        finally:
            cur.close()

    reader: Any
    writer: Any

    def setup(self) -> None:
        for name in TABLES:
            self.run(f"CREATE TABLE {name} (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, w INTEGER NOT NULL)")
        self.run("INSERT INTO u VALUES (1, 1, 10), (2, 2, 20), (3, 2, 5)")
        self.run("INSERT INTO v VALUES (1, 1, 7), (2, 3, 8)")
        self.run("INSERT INTO x VALUES (1, 1, 1), (2, 2, 2), (3, 3, 3)")
        for name, body in PLAIN_VIEWS.items():
            self.run(f"CREATE VIEW {name} AS {body}")

    def register(self, name: str, body: str) -> str:
        """The refusal's text, or "" once registered."""
        conn = self.manager_connection()
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                self.manager(conn).register_view(f"CREATE VIEW {name} AS {body}")
            conn.commit()
            return ""
        except UnsupportedMaterializedViewError as exc:
            conn.rollback()
            return str(exc)

    def manager(self, conn: Any) -> MaterializedViewManager:
        return MaterializedViewManager(conn, dialect=self.dialect)

    def manager_connection(self) -> Any:
        raise NotImplementedError

    def upsert(self, table: str, row: str, g: int) -> str:
        return f"INSERT INTO {table} VALUES {row} ON CONFLICT (id) DO UPDATE SET g = {g}"

    def transaction(self, statements: Sequence[str]) -> None:
        """Run ``statements`` in one transaction and roll it back."""
        self.writer.autocommit = False
        try:
            for stmt in statements:
                self.run(stmt, writer=True)
            self.writer.rollback()
        finally:
            self.writer.autocommit = True

    def column_types(self, relation: str) -> Optional[List[str]]:
        return None


class _Sqlite(_Engine):
    dialect = Dialect.SQLITE
    schema = "main."

    def __init__(self) -> None:
        self.reader = self.writer = sqlite3.connect(":memory:", isolation_level=None)
        self.setup()
        MaterializedViewManager.configure_sqlite_connection(self.reader)

    def manager_connection(self) -> Any:
        return self.reader

    def transaction(self, statements: Sequence[str]) -> None:
        self.run("BEGIN")
        for stmt in statements:
            self.run(stmt)
        self.run("ROLLBACK")

    def close(self) -> None:
        self.reader.close()


class _Pg(_Engine):
    dialect = Dialect.POSTGRES
    schema = f"{NAMESPACE}."

    def __init__(self) -> None:
        self.conns: List[Any] = []
        self.reader = self.connect(path=False)
        self.run(f"DROP SCHEMA IF EXISTS {NAMESPACE} CASCADE")
        self.run(f"CREATE SCHEMA {NAMESPACE}")
        self.run(f"SET search_path = {NAMESPACE}")
        self.writer = self.connect()
        self.setup()

    def connect(self, path: bool = True) -> Any:
        import psycopg2

        conn = psycopg2.connect(PG_DSN)
        conn.autocommit = True
        self.conns.append(conn)
        if path:
            with conn.cursor() as cur:
                cur.execute(f"SET search_path = {NAMESPACE}")
        return conn

    def manager_connection(self) -> Any:
        conn = getattr(self, "_managed", None)
        if conn is None:
            conn = self._managed = self.connect()
            conn.autocommit = False
        return conn

    def column_types(self, relation: str) -> List[str]:
        return [
            r[0]
            for r in self.run(
                "SELECT pg_catalog.format_type(atttypid, atttypmod) FROM pg_catalog.pg_attribute "
                f"WHERE attrelid = '{relation}'::regclass AND attnum > 0 AND NOT attisdropped ORDER BY attnum"
            )
        ]

    def live_types(self, sql: str) -> List[str]:
        self.run(f"CREATE TEMPORARY VIEW mv_shapes_live AS {sql}")
        try:
            return self.column_types("pg_temp.mv_shapes_live")
        finally:
            self.run("DROP VIEW pg_temp.mv_shapes_live")

    def close(self) -> None:
        for conn in self.conns[1:]:
            conn.close()
        self.run(f"DROP SCHEMA IF EXISTS {NAMESPACE} CASCADE")
        self.reader.close()


class _My(_Engine):
    dialect = Dialect.MYSQL
    DB = NAMESPACE
    schema = f"{NAMESPACE}."

    def __init__(self) -> None:
        self.conns: List[Any] = []
        self.reader = self.connect(None)
        self.run(f"DROP DATABASE IF EXISTS {self.DB}")
        self.run(f"CREATE DATABASE {self.DB}")
        self.run(f"USE {self.DB}")
        self.writer = self.connect(self.DB)
        self.mariadb = "MariaDB" in self.run("SELECT VERSION()")[0][0]
        self.setup()

    def connect(self, db: Optional[str]) -> Any:
        import pymysql

        parts = urlsplit(str(MY_DSN))
        conn = pymysql.connect(
            host=parts.hostname,
            port=parts.port or 3306,
            user=unquote(parts.username or "root"),
            password=unquote(parts.password or ""),
            database=db,
            autocommit=True,
        )
        self.conns.append(conn)
        return conn

    def manager(self, conn: Any) -> MaterializedViewManager:
        return MaterializedViewManager(conn, dialect=Dialect.MYSQL, accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"])

    def manager_connection(self) -> Any:
        conn = getattr(self, "_managed", None)
        if conn is None:
            conn = self._managed = self.connect(self.DB)
            conn.autocommit(False)
        return conn

    def upsert(self, table: str, row: str, g: int) -> str:
        return f"INSERT INTO {table} VALUES {row} ON DUPLICATE KEY UPDATE g = {g}"

    def transaction(self, statements: Sequence[str]) -> None:
        self.run("BEGIN", writer=True)
        for stmt in statements:
            self.run(stmt, writer=True)
        self.run("ROLLBACK", writer=True)

    def close(self) -> None:
        for conn in self.conns[1:]:
            conn.close()
        self.run(f"DROP DATABASE IF EXISTS {self.DB}")
        self.reader.close()


@pytest.fixture
def lite() -> Iterator[_Sqlite]:
    env = _Sqlite()
    yield env
    env.close()


@pytest.fixture
def pg() -> Iterator[_Pg]:
    env = _Pg()
    try:
        yield env
    finally:
        env.close()


@pytest.fixture
def my() -> Iterator[_My]:
    env = _My()
    try:
        yield env
    finally:
        env.close()


def _bag(rows: Sequence[tuple]) -> Counter:
    return Counter(tuple((type(v).__name__, repr(v)) for v in r) for r in rows)


def _writes(env: _Engine) -> List[str]:
    return [
        "INSERT INTO v VALUES (3, 1, 9), (4, 2, 1)",
        "INSERT INTO u VALUES (4, 3, 30), (5, 1, 40)",
        "UPDATE v SET w = 50, g = 2 WHERE id = 1",
        "UPDATE u SET g = 3 WHERE id = 2",
        "INSERT INTO x VALUES (4, 1, 4), (5, 9, 5)",
        "UPDATE x SET g = 2 WHERE id = 1",
        "UPDATE x SET w = w + 100 WHERE id = 2",
        env.upsert("v", "(3, 7, 2)", 7),
        "UPDATE u SET w = w + 1",
        "DELETE FROM v WHERE id = 3",
        "DELETE FROM u WHERE id = 4",
        "DELETE FROM x WHERE id = 3",
        "DELETE FROM v",
        "INSERT INTO v VALUES (8, 1, 2), (9, 2, 3)",
    ]


def _compare(env: _Engine, views: Sequence[Tuple[str, str]], stage: str) -> None:
    wrong = []
    for name, sql in views:
        got, want = _bag(env.run(f"SELECT * FROM {name}")), _bag(env.run(sql))
        if got != want:
            wrong.append((name, sql, sorted((got - want).elements())[:3], sorted((want - got).elements())[:3]))
    assert not wrong, f"{stage}: {len(wrong)} of {len(views)} diverge: {wrong[:3]}"


def _write_and_compare(env: _Engine, views: Sequence[Tuple[str, str]]) -> None:
    _compare(env, views, "populated")
    if isinstance(env, _Pg):
        for name, sql in views:
            assert env.column_types(name) == env.live_types(sql), (name, sql)
    for stmt in _writes(env):
        env.run(stmt, writer=True)
        _compare(env, views, stmt)
    env.transaction(["INSERT INTO v VALUES (20, 1, 1)", "UPDATE x SET g = 1", "DELETE FROM u"])
    _compare(env, views, "rollback")


# --- Cases -------------------------------------------------------------------

# Every table a view reads, however its FROM nests, is a source of it.
PAREN_VIEWS = {
    "leading": "SELECT t.w AS a, v.w AS b FROM (u AS t JOIN v ON v.g = t.g)",
    "aggregate": "SELECT t.g, COUNT(*) AS c, MAX(v.w) AS m FROM (u AS t JOIN v ON v.g = t.g) GROUP BY t.g",
    "second": "SELECT x.id, v.w FROM x JOIN (u JOIN v ON v.g = u.g) ON u.g = x.g",
    "nested": "SELECT x.id, v.w FROM ((u JOIN v ON v.g = u.g) JOIN x ON x.g = u.g)",
    "left": "SELECT x.id, v.w FROM x LEFT JOIN (u JOIN v ON v.g = u.g) ON u.g = x.g",
    "double": "SELECT u.id, v.w FROM (((u JOIN v ON v.g = u.g)))",
    "swapped_aliases": "SELECT v.id, u.w FROM (u AS v JOIN v AS u ON v.g = u.g)",
    "scalar": "SELECT x.id, (SELECT COUNT(*) FROM (v JOIN u ON v.g = u.g) WHERE v.g = x.g) AS c FROM x",
    "where": "SELECT x.id FROM x WHERE EXISTS (SELECT 1 FROM (v JOIN u ON v.g = u.g) WHERE v.g = x.g)",
    "group_where": "SELECT x.g, COUNT(*) AS c FROM x WHERE x.g IN (SELECT v.g FROM (v JOIN u ON v.g = u.g)) GROUP BY x.g",
    "having": "SELECT x.g, COUNT(*) AS c FROM x GROUP BY x.g HAVING COUNT(*) < (SELECT COUNT(*) FROM (v JOIN u ON v.g = u.g))",
    "cte": "WITH c AS (SELECT v.g FROM (v JOIN u ON v.g = u.g)) SELECT g, COUNT(*) AS n FROM c GROUP BY g",
    "second_arm": "SELECT g FROM x UNION ALL SELECT v.g FROM (v JOIN u ON v.g = u.g)",
    "derived": "SELECT d.g, d.w FROM (SELECT v.g, v.w FROM (v JOIN u ON v.g = u.g)) AS d",
    "plain_view": "SELECT p.id, p.g FROM pvp AS p",
    # A parenthesized join only a condition reads leaves ``*`` known.
    "star_beside_a_condition": "SELECT * FROM x WHERE EXISTS (SELECT 1 FROM (u JOIN v ON v.g = u.g) WHERE u.g = x.g)",
}

# ``{s}`` is the schema a column or table may be qualified with.
CAPTURE_VIEWS = {
    # An inner item named like the plain view that is no stored table: no engine
    # resolves ``schema.view.column`` to it, but inlining would let it.
    "derived_alias": ("SELECT {s}pv.id, (SELECT COUNT(*) FROM (SELECT g FROM u) AS pv WHERE pv.g = {s}pv.g) AS c FROM {s}pv", "all"),
    "cte_name": ("SELECT {s}pv.id, (WITH pv AS (SELECT g FROM u) SELECT COUNT(*) FROM pv WHERE pv.g = {s}pv.g) AS c FROM {s}pv", "all"),
    # PostgreSQL reads past a table alias too; MySQL, MariaDB and SQLite do not,
    # so there the view as written already means what inlining makes of it.
    "table_alias": ("SELECT {s}pv.id, (SELECT COUNT(*) FROM u AS pv WHERE pv.g = {s}pv.g) AS c FROM {s}pv", "postgres"),
    "unqualified_from": ("SELECT {s}pv.id, (SELECT COUNT(*) FROM u AS pv WHERE pv.g = {s}pv.g) AS c FROM pv", "postgres"),
    "qualified_table_alias": ("SELECT {s}pv.id, (SELECT COUNT(*) FROM {s}u AS pv WHERE pv.g = {s}pv.g) AS c FROM {s}pv", "postgres"),
}
# The remedy the refusal names, and qualified columns nothing can capture.
UNCAPTURED_VIEWS = {
    "remedy": "SELECT pv_src.id, (SELECT COUNT(*) FROM (SELECT g FROM u) AS pv WHERE pv.g = pv_src.g) AS c FROM {s}pv AS pv_src",
    "qualified": "SELECT {s}pv.id, (SELECT COUNT(*) FROM u AS q WHERE q.g = {s}pv.g) AS c FROM {s}pv",
    "qualified_from_bare": "SELECT {s}pv.id, {s}pv.g FROM pv",
    # A CTE of the view named like a table an inlined plain view reads.
    "cte_hides_table": "WITH x AS (SELECT 1 AS id, 2 AS g) SELECT p.id, p.g, x.g AS xg FROM pv AS p CROSS JOIN x",
    "cte_hides_join": "WITH u AS (SELECT 2 AS g) SELECT p.id, u.g AS ug FROM pvp AS p CROSS JOIN u",
    "cte_body_reads_it": "WITH u AS (SELECT p.g FROM pvp AS p) SELECT q.id, u.g AS ug FROM pv AS q JOIN u ON u.g = q.g",
    "cte_reads_its_own_name": "WITH v AS (SELECT t.g FROM {s}v AS t) SELECT p.id AS i, c.g AS g FROM x AS p JOIN v AS c ON c.g = p.g",
    "cte_named_as_the_view_it_reads": "WITH pv AS (SELECT t.g FROM {s}pv AS t) SELECT p.id AS i, c.g AS g FROM x AS p JOIN pv AS c ON c.g = p.g",
    # An earlier member reads the real table a later member is named like.
    "cte_earlier_reads_real": "WITH c AS (SELECT t.g FROM u AS t), u AS (SELECT 1 AS g) SELECT p.id AS i, c.g AS g FROM x AS p JOIN c ON c.g = p.g JOIN u ON u.g <= c.g",
    "qualified_beside_a_cte": "WITH u AS (SELECT 1 AS g) SELECT t.id AS i, c.g AS g FROM {s}u AS t JOIN u AS c ON c.g = t.g",
    "nested_cte_hides": "SELECT p.id, (WITH x AS (SELECT g FROM v) SELECT COUNT(*) FROM x, pv AS p2 WHERE x.g = p2.g) AS c FROM pv AS p",
    "recursive_cte_hides": "WITH RECURSIVE x(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM x WHERE n < 3) SELECT p.id, x.n FROM pv AS p JOIN x ON x.n = p.g",
}


# Views registered in one database. A table's triggers grow with the views over it,
# and MySQL keeps a compiled copy of them for every open instance of the table, so
# its memory grows with the square of this.
VIEWS_PER_DATABASE = 6
# ``(name, body, the engines that refuse it)``.
CASES: List[Tuple[str, str, str]] = [
    *((f"m_{case}", body, "") for case, body in PAREN_VIEWS.items()),
    *((f"c_{case}", body, refusing) for case, (body, refusing) in CAPTURE_VIEWS.items()),
    *((f"n_{case}", body, "") for case, body in UNCAPTURED_VIEWS.items()),
]
CHUNKS = [CASES[i : i + VIEWS_PER_DATABASE] for i in range(0, len(CASES), VIEWS_PER_DATABASE)]


def _register_cases(env: _Engine, cases: Sequence[Tuple[str, str, str]]) -> List[Tuple[str, str]]:
    registered = []
    for name, template, refusing in cases:
        body = template.format(s=env.schema)
        env.run(body)  # A valid view of the engine.
        refusal = env.register(name, body)
        if refusing in ("all", env.dialect.value):
            assert CAPTURE in refusal and "pv_src" in refusal, (name, refusal)
        else:
            assert refusal == "", (name, refusal)
            registered.append((name, body))
    return registered


@pytest.mark.parametrize("cases", CHUNKS)
def test_sqlite_from_shape_cases_match_the_view(lite: _Sqlite, cases: List[Tuple[str, str, str]]) -> None:
    _write_and_compare(lite, _register_cases(lite, cases))


@needs_pg
@pytest.mark.parametrize("cases", CHUNKS)
def test_pg_from_shape_cases_match_the_view(pg: _Pg, cases: List[Tuple[str, str, str]]) -> None:
    _write_and_compare(pg, _register_cases(pg, cases))


@needs_my
@pytest.mark.parametrize("cases", CHUNKS)
def test_mysql_from_shape_cases_match_the_view(my: _My, cases: List[Tuple[str, str, str]]) -> None:
    _write_and_compare(my, _register_cases(my, cases))


@needs_my
def test_mysql_json_table_views_match_the_view(my: _My) -> None:
    registered = []
    table = "JSON_TABLE({}, '$[*]' COLUMNS (n INT PATH '$')) AS j"
    constants = table.format("'[1, 2]'")
    bodies = {
        # MySQL cannot lock a query block that reads JSON_TABLE (error 3569),
        # also when it sits inside a parenthesized join.
        "json_beside": f"SELECT x.id, CAST(j.n AS SIGNED) AS n FROM x JOIN {constants} ON CAST(j.n AS SIGNED) = x.g",
        "json_in_parentheses": f"SELECT x.id, v.w FROM x JOIN (v JOIN {constants} ON CAST(j.n AS SIGNED) = v.g) ON v.g = x.g",
        "json_nested": f"SELECT x.id, (SELECT COUNT(*) FROM ((v JOIN {constants} ON CAST(j.n AS SIGNED) = v.g)) WHERE v.g = x.g) AS c FROM x",
    }
    if my.mariadb:  # MySQL takes no subquery as JSON_TABLE's argument.
        # As typed: the refresh runs on writes to what only the argument reads.
        bodies["json_argument"] = f"SELECT x.id, CAST(j.n AS SIGNED) AS n FROM x CROSS JOIN {table.format('(SELECT JSON_ARRAYAGG(g) FROM v)')}"
    for name, body in bodies.items():
        assert my.register(f"m_{name}", body) == "", name
        registered.append((f"m_{name}", body))
    _write_and_compare(my, registered)


# --- Functions in FROM ---------------------------------------------------------

PG_FUNCTION_VIEWS = {
    # Only a condition calls the function: ``*`` and the column types are the table's.
    "condition_star": "SELECT * FROM x WHERE x.g IN (SELECT f.n FROM generate_series(1, 2) AS f(n))",
    "condition_table_star": "SELECT x.* FROM x WHERE EXISTS (SELECT 1 FROM generate_series(1, x.g) AS f(n) WHERE f.n > 1)",
    "series": "SELECT x.id, generate_series FROM x, generate_series(1, 2)",
    "unnest": "SELECT x.id, unnest FROM x, unnest(ARRAY[1, 2])",
    "first": "SELECT x.id, generate_series FROM generate_series(1, 2), x",
    "lateral": "SELECT x.id, generate_series FROM x CROSS JOIN LATERAL generate_series(1, x.g)",
    "ordinality": "SELECT x.id, generate_series, ordinality FROM x, generate_series(5, 6) WITH ORDINALITY",
    "column_alias": "SELECT x.id, f.n FROM x, generate_series(1, 2) AS f(n)",
    "unnamed_expression": "SELECT x.id, generate_series * 2.5 FROM x, generate_series(1, 2)",
    "named_expressions": "SELECT x.id, generate_series + 1 AS p, generate_series * 2.5 AS q FROM x, generate_series(1, 2)",
    "numeric": "SELECT x.id, generate_series FROM x, generate_series(1.5, 3.5, 1.0)",
    "timestamps": "SELECT x.id, generate_series FROM x, generate_series(timestamp '2020-01-01', timestamp '2020-01-02', interval '1 day')",
    "rows_from": "SELECT x.id, z.n, z.m FROM x, ROWS FROM (generate_series(1, 2), unnest(ARRAY['p'])) AS z(n, m)",
    "left": "SELECT x.id, z.n FROM x LEFT JOIN LATERAL generate_series(2, x.g) AS z(n) ON true",
    "paren": "SELECT x.id, z.n, v.w FROM (x CROSS JOIN generate_series(1, 2) AS z(n)) JOIN v ON v.g = x.g",
    "argument_subquery": "SELECT x.id, generate_series FROM x, generate_series(1, (SELECT count(*)::int FROM v))",
    "argument_array": "SELECT x.id FROM x WHERE x.g IN (SELECT unnest FROM unnest((SELECT array_agg(g ORDER BY id) FROM v)))",
    "group_by": "SELECT generate_series, count(*) AS c, max(x.id) AS m FROM x, generate_series(1, 2) GROUP BY generate_series",
    "distinct": "SELECT DISTINCT generate_series FROM x, generate_series(1, x.g)",
    "union": "SELECT g FROM v UNION ALL SELECT unnest FROM x, unnest(ARRAY[70000000000, 8])",
    "union_first": "SELECT unnest AS g FROM x, unnest(ARRAY[70000000000, 8]) UNION SELECT g FROM v",
    "cte": "WITH c AS (SELECT x.id, generate_series AS n FROM x, generate_series(1, 2)) SELECT c.id, c.n FROM c",
    "derived": "SELECT d.id, d.n FROM (SELECT x.id, generate_series AS n FROM x, generate_series(1, 2)) AS d",
    "window": "SELECT x.id, generate_series, count(*) OVER (PARTITION BY x.g) AS c FROM x, generate_series(1, 2)",
    "where_only": "SELECT x.id, x.g FROM x WHERE EXISTS (SELECT 1 FROM generate_series(1, x.g) WHERE generate_series > 1)",
}


@needs_pg
def test_pg_function_views_match_the_view_in_rows_and_types(pg: _Pg) -> None:
    registered = []
    for case, body in PG_FUNCTION_VIEWS.items():
        assert pg.register(f"f_{case}", body) == "", case
        registered.append((f"f_{case}", body))
    _write_and_compare(pg, registered)


@needs_pg
def test_pg_star_over_a_function_is_refused_and_listing_the_columns_works(pg: _Pg) -> None:
    refusal = pg.register("s_star", "SELECT * FROM x, generate_series(1, 2)")
    assert "List the columns explicitly" in refusal, refusal
    body = "SELECT x.id, x.g, x.w, generate_series FROM x, generate_series(1, 2)"
    assert pg.register("s_listed", body) == ""
    _write_and_compare(pg, [("s_listed", body)])


# A quoted name keeps its case: CTE "X" is not table x.
PG_QUOTED_CTE_VIEWS = {
    "beside_a_view_reading_the_table": (
        'SELECT k.id, k.w FROM x k UNION ALL SELECT s.id, s.w FROM '
        '(WITH "X" AS (SELECT id, w FROM u) SELECT a.id, a.w FROM x a JOIN pv ON pv.id = a.id) s'
    ),
    "beside_a_hiding_cte": (
        'WITH "X" AS (SELECT id, g FROM u), x AS (SELECT id, w FROM v) '
        'SELECT pv.id, x.w, "X".g FROM pv JOIN x ON x.id = pv.id JOIN "X" ON "X".id = pv.id'
    ),
    "beside_the_table": 'WITH "X" AS (SELECT id FROM u) SELECT x.id, x.w FROM x JOIN "X" k ON k.id = x.id',
}


@needs_pg
def test_pg_a_quoted_cte_hides_no_table_of_another_case(pg: _Pg) -> None:
    for name, body in PG_QUOTED_CTE_VIEWS.items():
        assert pg.register(name, body) == "", name
    _write_and_compare(pg, list(PG_QUOTED_CTE_VIEWS.items()))


@pytest.mark.parametrize("item", ["pragma_page_count() AS p", "pragma_page_count AS p", "pragma_table_info('u') AS p"])
def test_sqlite_pragma_functions_are_refused(lite: _Sqlite, item: str) -> None:
    refusal = lite.register("m", f"SELECT x.id, p.* FROM x, {item}")
    assert "no table write changes" in refusal, refusal


def test_sqlite_a_table_named_like_a_pragma_function_is_a_table(lite: _Sqlite) -> None:
    lite.run("CREATE TABLE pragma_log (id INTEGER PRIMARY KEY, g INTEGER NOT NULL)")
    body = "SELECT l.id, l.g FROM pragma_log AS l"
    assert lite.register("m", body) == ""
    lite.run("INSERT INTO pragma_log VALUES (1, 2)")
    _compare(lite, [("m", body)], "written")


def test_sqlite_star_beside_a_function_only_a_condition_calls_matches(lite: _Sqlite) -> None:
    body = "SELECT * FROM x WHERE x.g IN (SELECT value FROM json_each('[1, 2]'))"
    assert lite.register("m", body) == ""
    _write_and_compare(lite, [("m", body)])


@pytest.mark.parametrize(
    "sql, reaches",
    [
        ("SELECT 1 FROM a, generate_series(1, 2)", True),
        ("SELECT (SELECT 1 FROM generate_series(1, 2)) FROM a", True),
        ("WITH c AS (SELECT 1 FROM generate_series(1, 2)) SELECT * FROM c", True),
        ("SELECT 1 FROM a WHERE EXISTS (SELECT 1 FROM generate_series(1, 2))", False),
        ("SELECT a.g FROM a GROUP BY a.g HAVING a.g IN (SELECT 1 FROM generate_series(1, 2))", False),
        ("SELECT 1 FROM a JOIN b ON b.g IN (SELECT 1 FROM generate_series(1, 2))", False),
        ("SELECT 1 FROM a JOIN LATERAL generate_series(1, 2) AS z ON true", True),
    ],
)
def test_a_function_only_a_condition_calls_reaches_no_output(sql: str, reaches: bool) -> None:
    assert reads_from_function(sql, Dialect.POSTGRES) is reaches


@needs_pg
def test_pg_writers_of_the_members_of_a_parenthesized_join_serialize(pg: _Pg) -> None:
    """Two open transactions writing different members: the view matches after both commit."""
    body = PAREN_VIEWS["leading"]
    assert pg.register("m", body) == ""
    first, second = pg.connect(), pg.connect()
    first.autocommit = second.autocommit = False
    with first.cursor() as cur:
        cur.execute("INSERT INTO u VALUES (30, 77, 1)")
    pids = []
    for conn in (first, second):
        with conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            pids.append(cur.fetchone()[0])
    holder, waiter = pids
    errors: List[BaseException] = []

    def write() -> None:
        try:
            with second.cursor() as cur:
                cur.execute("INSERT INTO v VALUES (30, 77, 2)")
            second.commit()
        except BaseException as exc:  # reported by the main thread
            errors.append(exc)

    thread = threading.Thread(target=write)
    thread.start()
    deadline = time.monotonic() + 30
    try:
        while not pg.run(f"SELECT 1 WHERE {holder} = ANY (pg_catalog.pg_blocking_pids({waiter}))"):
            assert thread.is_alive(), f"the second writer did not wait for the first: {errors}"
            assert time.monotonic() < deadline, "the second writer neither finished nor blocked"
            thread.join(0.01)
    finally:
        first.commit()
        thread.join(30)
    assert not thread.is_alive() and not errors, errors
    _compare(pg, [("m", body)], "both committed")
    assert (("int", "1"), ("int", "2")) in _bag(pg.run("SELECT * FROM m"))


# --- Property: random nestings -------------------------------------------------


def _parses(sql: str) -> bool:
    try:
        sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.ParseError:
        return False
    return True


# The oldest supported sqlglot cannot read a parenthesized join that ``unnest`` leads.
LEADING_UNNEST = "SELECT x.id AS i, a.g AS g FROM (unnest(ARRAY[1, 2]) AS a(g) JOIN x ON x.g = a.g)"
LEADING_UNNEST_PARSES = _parses(LEADING_UNNEST)


@needs_pg
def test_pg_a_parenthesized_join_led_by_unnest_matches_or_fails_to_parse(pg: _Pg) -> None:
    remedy = "SELECT x.id AS i, a.g AS g FROM x JOIN unnest(ARRAY[1, 2]) AS a(g) ON x.g = a.g"
    views = [("remedy", remedy)]
    if LEADING_UNNEST_PARSES:
        views.append(("led_by_unnest", LEADING_UNNEST))
    else:
        with pytest.raises(sqlglot.errors.ParseError):
            pg.register("led_by_unnest", LEADING_UNNEST)
    for name, body in views:
        assert pg.register(name, body) == "", name
    _write_and_compare(pg, views)


class _Nesting:
    """A random view over a random ``FROM`` tree. Every item exposes an ``id``
    and a ``g`` column expression. Productions are counted; ``capture`` is the
    kind of the inner item named like the outer plain view, if one is."""

    SHAPES = ("project", "group", "exists", "scalar", "group_in", "union", "cte", "cte_hides", "qualified")

    def __init__(self, r: random.Random, dialect: Dialect, schema: str) -> None:
        self.r, self.dialect, self.schema = r, dialect, schema
        self.serial = 0
        self.bare_function = False
        self.capture: Optional[str] = None
        self.may_capture = False
        self.productions: Counter = Counter()

    def alias(self, kind: str) -> str:
        if self.may_capture and self.capture is None and self.r.random() < 0.5:
            self.capture = kind
            return "pv"
        self.serial += 1
        return f"a{self.serial}"

    def leaf(self, depth: int) -> Tuple[str, str, str]:
        """``(text, id expression, g expression)``."""
        kinds = ["table", "table", "plain", "function", "constant"] + (["derived", "derived"] if depth > 0 else [])
        kind = self.r.choice(kinds)
        self.productions[kind] += 1
        table = self.r.choice(TABLES)
        if kind in ("table", "plain"):
            name = table if kind == "table" else self.r.choice(sorted(PLAIN_VIEWS))
            a = self.alias(kind)
            return f"{name} AS {a}", f"{a}.id", f"{a}.g"
        if kind == "constant":
            a = self.alias(kind)
            return f"(SELECT 1 AS id, {self.r.randint(1, 3)} AS g) AS {a}", f"{a}.id", f"{a}.g"
        if kind == "derived":
            text, i, g = self.tree(depth - 1)
            where = f" WHERE {g} >= {self.r.randint(1, 2)}" if self.r.random() < 0.5 else ""
            a = self.alias(kind)
            return f"(SELECT {i} AS id, {g} AS g FROM {text}{where}) AS {a}", f"{a}.id", f"{a}.g"
        return self.function(table)

    def function(self, table: str) -> Tuple[str, str, str]:
        reads = self.r.random() < 0.5
        self.productions["function_reads_a_table" if reads else "function_of_constants"] += 1
        if self.dialect == Dialect.MYSQL:
            source = f"(SELECT JSON_ARRAYAGG(g) FROM {table})" if reads else "'[1, 2, 7]'"
            a = self.alias("function")
            column = f"CAST({a}.n AS SIGNED)"
            return f"JSON_TABLE({source}, '$[*]' COLUMNS (n INT PATH '$')) AS {a}", column, column
        if self.dialect == Dialect.SQLITE:
            source = f"(SELECT json_group_array(g) FROM {table})" if reads else "'[1, 2, 7]'"
            call = f"json_each({source})"
            if not self.bare_function and self.r.random() < 0.3:
                self.bare_function = True
                self.productions["unaliased_function"] += 1
                return call, "value", "value"
            a = self.alias("function")
            return f"{call} AS {a}", f"{a}.value", f"{a}.value"
        name = self.r.choice(["generate_series", "unnest"] if LEADING_UNNEST_PARSES else ["generate_series"])
        if name == "generate_series":
            call = f"generate_series(1, {f'(SELECT count(*)::int FROM {table})' if reads else 3})"
        else:
            call = f"unnest({f'(SELECT array_agg(g ORDER BY id) FROM {table})' if reads else 'ARRAY[1, 2, 7]'})"
        if not self.bare_function and self.r.random() < 0.4:
            self.bare_function = True
            self.productions["unaliased_function"] += 1
            return call, name, name
        a = self.alias("function")
        return f"{call} AS {a}(g)", f"{a}.g", f"{a}.g"

    def tree(self, depth: int) -> Tuple[str, str, str]:
        if depth <= 0 or self.r.random() < 0.3:
            return self.leaf(depth)
        left, li, lg = self.tree(depth - 1)
        if self.dialect == Dialect.POSTGRES and self.r.random() < 0.1:
            self.productions["lateral"] += 1
            a = self.alias("function")
            return f"{left} CROSS JOIN LATERAL generate_series(1, {lg}) AS {a}(g)", li, f"{a}.g"
        right, ri, rg = self.tree(depth - 1)
        join = self.r.choice(["JOIN", "LEFT JOIN", "CROSS JOIN"])
        if " JOIN " in _outside_parentheses(right):
            self.productions["paren_right"] += 1
            right = f"({right})"
        text = f"{left} {join} {right}" + ("" if join == "CROSS JOIN" else f" ON {lg} = {rg}")
        self.productions[join] += 1
        if self.r.random() < 0.5:
            depth_of_parentheses = self.r.choice([1, 1, 2])
            self.productions[f"paren_{depth_of_parentheses}"] += 1
            text = "(" * depth_of_parentheses + text + ")" * depth_of_parentheses
        return text, self.r.choice([li, ri]), self.r.choice([lg, rg])

    def view(self, shape: Optional[str] = None) -> str:
        shape = shape or self.r.choice(self.SHAPES)
        self.productions[shape] += 1
        self.may_capture = shape == "qualified"
        text, i, g = self.tree(3 if shape in ("project", "group") else 2)
        negate = self.r.choice(["", "NOT "])
        if shape == "project":
            return f"SELECT {i} AS i, {g} AS g FROM {text}"
        if shape == "group":
            return f"SELECT {g} AS g, COUNT(*) AS c, MIN({i}) AS lo, MAX({i}) AS hi FROM {text} GROUP BY {g}"
        if shape == "exists":
            return f"SELECT x.id AS i FROM x WHERE {negate}EXISTS (SELECT 1 FROM {text} WHERE {g} = x.g)"
        if shape == "scalar":
            return f"SELECT x.id AS i, (SELECT COUNT(*) FROM {text} WHERE {g} = x.g) AS c FROM x"
        if shape == "group_in":
            if self.dialect == Dialect.MYSQL:
                negate = ""  # The NOT IN trigger rewrite is a separate open P0 (TODO.md).
            return f"SELECT x.g AS g, COUNT(*) AS c FROM x WHERE x.g {negate}IN (SELECT {g} FROM {text} WHERE {g} IS NOT NULL) GROUP BY x.g"
        if shape == "union":
            return f"SELECT x.g AS g FROM x UNION {self.r.choice(['ALL ', ''])}SELECT {g} AS g FROM {text}"
        if shape == "cte":
            return f"WITH c AS (SELECT {g} AS g FROM {text}) SELECT c.g AS g, COUNT(*) AS n FROM c GROUP BY c.g"
        if shape == "cte_hides":
            hidden = self.r.choice(TABLES)
            return f"WITH {hidden} AS (SELECT {g} AS g FROM {text}) SELECT p.id AS i, c.g AS g FROM {self.r.choice(sorted(PLAIN_VIEWS))} AS p JOIN {hidden} AS c ON c.g = p.g"
        s = self.schema
        return f"SELECT {s}pv.id AS i, (SELECT COUNT(*) FROM {text} WHERE {g} = {s}pv.g) AS c FROM {s}pv"

    def reads_a_table(self, sql: str) -> bool:
        """A view of constants alone is no materialized view."""
        root = sqlglot.parse_one(sql, read=self.dialect.value)
        ctes = {c.alias for c in root.find_all(sqlglot.exp.CTE)}
        return any(t.name in (*TABLES, *PLAIN_VIEWS) and t.name not in ctes for t in root.find_all(sqlglot.exp.Table))

    def must_refuse(self) -> bool:
        """Whether inlining would let the item named ``pv`` capture the outer
        plain view's columns where the engine does not: MySQL, MariaDB and
        SQLite resolve them to an aliased table or view themselves."""
        return self.capture is not None and (self.dialect == Dialect.POSTGRES or self.capture not in ("table", "plain"))


def _outside_parentheses(text: str) -> str:
    out, depth = [], 0
    for ch in text:
        depth += (ch == "(") - (ch == ")")
        if depth == 0:
            out.append(ch)
    return "".join(out)


_PRODUCTIONS = {
    "table", "plain", "function", "constant", "derived", "function_reads_a_table", "function_of_constants",
    "JOIN", "LEFT JOIN", "CROSS JOIN", "paren_right", "paren_1", "paren_2", *_Nesting.SHAPES,
}


# Random views come in shards, each in databases of its own, that run in parallel.
SHARDS = range(4)


def _random_views(env: _Engine, first_seed: int, count: int, seen: Counter) -> List[Tuple[str, str]]:
    """``count`` views from ``first_seed`` on that the engine accepts, the shapes
    in turn: each is refused exactly when a capture demands it, the rest
    registered. Counts the productions they used into ``seen``."""
    registered: List[Tuple[str, str]] = []
    refused = 0
    for seed in range(first_seed, first_seed + 6 * count):
        gen = _Nesting(random.Random(seed), env.dialect, env.schema)
        shape = _Nesting.SHAPES[sum(seen[s] for s in _Nesting.SHAPES) % len(_Nesting.SHAPES)]
        sql = gen.view(shape)
        if not gen.reads_a_table(sql):
            continue
        try:
            env.run(sql)
        except Exception:
            continue  # An ambiguous bare function column, or a shape the engine rejects.
        refusal = env.register(f"r{seed}", sql)
        seen.update(gen.productions)
        if gen.must_refuse():
            assert CAPTURE in refusal, (seed, sql, refusal)
            refused += 1
        else:
            assert refusal == "", (seed, sql, refusal)
            registered.append((f"r{seed}", sql))
        if len(registered) + refused == count:
            return registered
    raise AssertionError((first_seed, len(registered), refused))


def _random_shard(connect: Callable[[], _Engine], shard: int, databases: int, count: int) -> None:
    seen: Counter = Counter()
    expected = set(_PRODUCTIONS)
    for part in range(databases):
        env = connect()
        try:
            if env.dialect == Dialect.POSTGRES:
                expected |= {"lateral", "unaliased_function"}
            if env.dialect == Dialect.SQLITE:
                expected |= {"unaliased_function"}
            if isinstance(env, _My) and not env.mariadb:
                expected -= {"function_reads_a_table"}  # No subquery as JSON_TABLE's argument.
            _write_and_compare(env, _random_views(env, 1000 * shard + 500 * part, count, seen))
        finally:
            env.close()
    assert expected <= set(seen), expected - set(seen)


@pytest.mark.parametrize("shard", SHARDS)
def test_sqlite_random_nestings_match_the_view(shard: int) -> None:
    _random_shard(_Sqlite, shard, databases=1, count=40)


@needs_pg
@pytest.mark.parametrize("shard", SHARDS)
def test_pg_random_nestings_match_the_view(shard: int) -> None:
    _random_shard(_Pg, shard, databases=1, count=24)


@needs_my
@pytest.mark.parametrize("shard", SHARDS)
def test_mysql_random_nestings_match_the_view(shard: int) -> None:
    _random_shard(_My, shard, databases=2, count=VIEWS_PER_DATABASE)


_ROW = st.tuples(st.sampled_from(TABLES), st.integers(1, 8), st.integers(1, 4), st.integers(0, 9))
_OPERATION = st.tuples(st.sampled_from(["upsert", "update", "delete"]), _ROW)


@settings(max_examples=40, deadline=None, derandomize=True)
@given(r=st.randoms(use_true_random=False), operations=st.lists(_OPERATION, min_size=1, max_size=8))
def test_sqlite_any_nesting_under_any_writes_matches_the_view(r: random.Random, operations: list) -> None:
    env = _Sqlite()
    try:
        gen = _Nesting(r, env.dialect, env.schema)
        sql = gen.view()
        try:
            env.run(sql)
        except sqlite3.Error:
            return
        if not gen.reads_a_table(sql):
            return
        refusal = env.register("m", sql)
        if gen.must_refuse():
            assert CAPTURE in refusal, (sql, refusal)
            return
        assert refusal == "", (sql, refusal)
        _compare(env, [("m", sql)], "populated")
        for op, (table, key, g, w) in operations:
            if op == "upsert":
                stmt = env.upsert(table, f"({key}, {g}, {w})", g)
            elif op == "update":
                stmt = f"UPDATE {table} SET g = {g}, w = {w} WHERE id = {key}"
            else:
                stmt = f"DELETE FROM {table} WHERE id = {key}"
            env.run(stmt)
            _compare(env, [("m", sql)], stmt)
    finally:
        env.close()


# --- Offline -------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql, paren, group, functions",
    [
        ("SELECT 1 FROM a JOIN b ON true", False, False, 0),
        ("SELECT 1 FROM (a JOIN b ON true)", True, True, 0),
        ("SELECT 1 FROM (a)", True, True, 0),
        ("SELECT 1 FROM (((a JOIN b ON true)))", True, True, 0),
        ("SELECT 1 FROM ((a JOIN b ON true) JOIN c ON true)", True, True, 0),
        ("SELECT 1 FROM ((a) JOIN b ON true)", True, True, 0),
        ("SELECT 1 FROM ((SELECT 1) AS s JOIN b ON true)", True, True, 0),
        ("SELECT 1 FROM (SELECT 1) AS s", False, False, 0),
        ("SELECT 1 FROM ((SELECT 1)) AS s", False, False, 0),
        ("SELECT 1 FROM (SELECT 1 FROM a UNION SELECT 1 FROM b) AS s", False, False, 0),
        ("SELECT (SELECT 1 FROM (a CROSS JOIN b)) FROM c", True, False, 0),
        ("SELECT 1 FROM a, generate_series(1, 2)", False, False, 1),
        ("SELECT 1 FROM unnest(ARRAY[1]) AS z, a", False, False, 1),
        ("SELECT 1 FROM a CROSS JOIN LATERAL json_each(a.j) AS z", False, False, 1),
        ("SELECT 1 FROM a CROSS JOIN LATERAL (SELECT 1) AS z", False, False, 0),
        ("SELECT 1 FROM (generate_series(1, 2) CROSS JOIN a)", True, True, 1),
        ("SELECT 1 FROM a, ROWS FROM (generate_series(1, 2))", False, False, 2),
        ("SELECT unnest(ARRAY[1]) FROM a", False, False, 0),
    ],
)
def test_from_shapes_are_read_from_the_ast(sql: str, paren: bool, group: bool, functions: int) -> None:
    root = sqlglot.parse_one(sql, read="postgres")
    from_ = root.args.get("from_") or root.args.get("from")
    assert has_parenthesized_join(root) is paren
    assert is_join_group(from_.this) is group
    assert len(list(function_items(root))) == functions
    assert reads_from_function(sql, Dialect.POSTGRES) is bool(functions)


@pytest.mark.parametrize(
    "item, names",
    [
        ("(a JOIN b ON true)", ["a", "b"]),
        ("((a AS p JOIN b ON true) JOIN c ON true)", ["p", "b", "c"]),
        ("(a JOIN (b JOIN c ON true) ON true)", ["a", "b", "c"]),
        ("(a JOIN b ON true) AS j", ["j"]),
        ("((SELECT 1) AS s JOIN b ON true)", ["s", "b"]),
        ("a", ["a"]),
    ],
)
def test_the_names_a_parenthesized_join_leaves_visible(item: str, names: List[str]) -> None:
    root = sqlglot.parse_one(f"SELECT 1 FROM {item}", read="postgres")
    from_ = root.args.get("from_") or root.args.get("from")
    assert [m.alias_or_name for m in group_members(from_.this)] == names


@pytest.mark.parametrize("dialect", list(Dialect))
@pytest.mark.parametrize(
    "from_clause",
    [
        "(a JOIN b ON a.g = b.g)",
        "c JOIN (a JOIN b ON a.g = b.g) ON c.g = a.g",
        "((a JOIN b ON a.g = b.g) JOIN c ON c.g = a.g)",
        "c WHERE EXISTS (SELECT 1 FROM (a JOIN b ON a.g = b.g))",
    ],
)
def test_every_member_of_a_parenthesized_join_is_a_source(dialect: Dialect, from_clause: str) -> None:
    spec = parse_view_definition(
        f"CREATE VIEW m AS SELECT 1 AS one FROM {from_clause}", known_tables={"a", "b", "c"}, dialect=dialect
    )
    assert {t.lower() for t in spec.referenced_tables} == {t for t in "abc" if f" {t} " in f" {from_clause.replace('(', ' ')} "}


_SCHEMA = "CREATE TABLE a (id INT PRIMARY KEY, g INT NOT NULL, d DOUBLE PRECISION); CREATE TABLE b (id INT PRIMARY KEY, g INT NOT NULL, d DOUBLE PRECISION);"


def _offline(body: str, dialect: Dialect, **kwargs: Any) -> Any:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return generate_materialized_view(_SCHEMA, f"CREATE VIEW m AS {body}", dialect=dialect, **kwargs)


@pytest.mark.parametrize(
    "body, instances",
    [
        ("SELECT SUM(a.d) AS s FROM (a JOIN b ON a.g = b.g)", 2),
        ("SELECT SUM(b.d) AS s FROM a JOIN (b CROSS JOIN b AS c) ON a.g = b.g", 3),
        ("SELECT a.id, (SELECT SUM(b.d) FROM (b CROSS JOIN b AS c) WHERE b.g = a.g) AS s FROM a", 2),
        ("WITH c AS (SELECT b.g FROM b) SELECT SUM(a.d) AS s FROM (a JOIN c ON a.g = c.g)", 2),
        ("WITH c AS (SELECT a.g FROM a JOIN b ON a.g = b.g) SELECT SUM(a.d) AS s FROM (c JOIN a ON a.g = c.g)", 3),
        ("WITH c AS (SELECT a.g, a.d FROM a) SELECT SUM(c.d) AS s FROM c", 1),
    ],
)
def test_mysql_float_sums_count_the_table_instances_read(body: str, instances: int) -> None:
    """A full refresh reading several table instances is plan dependent, parentheses or not."""
    accepted = ["MYSQL_NO_TRUNCATE_TRIGGER", "FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED"]
    if instances == 1:
        assert _offline(body, Dialect.MYSQL, accept_limitations=accepted)
        return
    with pytest.raises(UnsupportedMaterializedViewError, match=f"reads {instances} table instances"):
        _offline(body, Dialect.MYSQL, accept_limitations=accepted)


@pytest.mark.parametrize(
    "body, refused",
    [
        ("SELECT a.id, generate_series FROM a, generate_series(1, 2)", "'generate_series'"),
        ("SELECT id, a.g FROM a, generate_series(1, 2)", "'id'"),
        ("SELECT a.id, z.g FROM a, generate_series(1, 2) AS z(g)", "'z.g'"),
        ("WITH c AS (SELECT a.id FROM a, generate_series(1, 2)) SELECT c.id FROM c", "'c.id'"),
    ],
)
def test_pg_offline_function_views_need_types_the_text_fixes(body: str, refused: str) -> None:
    with pytest.raises(UnsupportedMaterializedViewError, match="is not known without asking the server") as err:
        _offline(body, Dialect.POSTGRES)
    assert refused in str(err.value)


def test_pg_offline_function_views_compile_once_the_text_fixes_every_type() -> None:
    """The refusal's remedy: casts, and table columns qualified by their table."""
    plan = _offline(
        "SELECT (a.id) AS id, CAST(generate_series AS BIGINT) AS n, CAST(1 AS TEXT) AS t FROM a, generate_series(1, 2)",
        Dialect.POSTGRES,
    )
    types = {
        column.name.lower(): column.args["kind"].sql("postgres")
        for statement in sqlglot.parse(plan.backing_table_ddl, read="postgres")
        if statement is not None
        for column in statement.find_all(sqlglot.exp.ColumnDef)
    }
    assert {name: types.get(name) for name in ("id", "n", "t")} == {"id": "INT", "n": "BIGINT", "t": "TEXT"}, types
    counted = _offline("SELECT a.g, COUNT(*) AS c FROM a, generate_series(1, 2) GROUP BY a.g", Dialect.POSTGRES)
    assert counted.view_spec.referenced_tables == ("a",)


@pytest.mark.parametrize("dialect", list(Dialect))
@pytest.mark.parametrize("body", ["SELECT * FROM (a JOIN b ON a.g = b.g)", "SELECT a.* FROM (a JOIN b ON a.g = b.g)"])
def test_a_star_over_a_parenthesized_join_is_refused_explicitly(dialect: Dialect, body: str) -> None:
    kwargs = {"accept_limitations": ["MYSQL_NO_TRUNCATE_TRIGGER"]} if dialect == Dialect.MYSQL else {}
    with pytest.raises(UnsupportedMaterializedViewError, match="List the columns explicitly"):
        _offline(body, dialect, **kwargs)
    assert _offline("SELECT a.id, b.g FROM (a JOIN b ON a.g = b.g)", dialect, **kwargs)


def _inline(sql: str, dialect: Dialect = Dialect.POSTGRES, views: Optional[Dict[str, str]] = None) -> str:
    return inline_plain_views(sql, views or {"pv": "SELECT id, g FROM x"}, dialect=dialect, current_schema="s")[0]


@pytest.mark.parametrize("dialect", list(Dialect))
def test_a_hiding_cte_is_renamed_and_keeps_its_name_as_alias(dialect: Dialect) -> None:
    out = _inline("WITH x AS (SELECT 1 AS g), x_cte AS (SELECT 2 AS h) SELECT x.g, pv.id, x_cte.h FROM x, pv, x_cte", dialect)
    root = sqlglot.parse_one(out, read=dialect.value)
    ctes = [c.alias for c in root.find_all(sqlglot.exp.CTE)]
    assert ctes == ["x_cte2", "x_cte"], out
    tables = {(t.name, t.alias) for t in root.find_all(sqlglot.exp.Table)}
    assert ("x_cte2", "x") in tables and ("x", "") in tables, out


def test_a_cte_hiding_the_table_of_an_in_list_is_renamed() -> None:
    """SQLite's ``x IN table`` in a plain view reads the table, not the CTE."""
    out = _inline("WITH u AS (SELECT 1 AS g) SELECT pv.id FROM pv, u", Dialect.SQLITE, {"pv": "SELECT id FROM x WHERE g IN u"})
    assert [c.alias for c in sqlglot.parse_one(out, read="sqlite").find_all(sqlglot.exp.CTE)] == ["u_cte"], out


def test_a_query_that_does_not_parse_is_refused_or_reads_no_function() -> None:
    assert not reads_from_function("SELECT (", Dialect.POSTGRES)
    with pytest.raises(UnsupportedMaterializedViewError, match="could not be checked"):
        refuse_captured_view_columns("SELECT (", Dialect.POSTGRES, "s")


@pytest.mark.parametrize("name", ["x" * 63, "x" * 59, "\u00e9" * 31 + "x"])
def test_a_renamed_cte_stays_distinct_within_postgres_name_length(name: str) -> None:
    """PostgreSQL compares 63 bytes, so a suffix past them renames nothing."""
    out = _inline(f"WITH {name} AS (SELECT 1 AS g) SELECT pv.id FROM pv, {name}", views={"pv": f"SELECT id FROM {name}"})
    renamed = [c.alias for c in sqlglot.parse_one(out, read="postgres").find_all(sqlglot.exp.CTE)]
    assert len(renamed) == 1 and len(renamed[0].encode()) <= 63 and renamed[0] != name, out


def test_sqlite_a_cte_named_like_a_pragma_function_is_a_cte(lite: _Sqlite) -> None:
    for name, body in {
        "outer_cte": "WITH pragma_rows AS (SELECT id, g FROM x) SELECT p.id, p.g FROM pragma_rows AS p",
        "inner_cte": "WITH pragma_rows AS (SELECT id, g FROM x), c AS (SELECT id, g FROM pragma_rows) SELECT c.id, c.g FROM c",
    }.items():
        assert lite.register(name, body) == "", name
        _write_and_compare(lite, [(name, body)]) if name == "outer_cte" else _compare(lite, [(name, body)], "written")


@pytest.mark.parametrize(
    "sql, views, why",
    [
        ("WITH x AS (SELECT 1 AS id) SELECT pv.id FROM pv WHERE pv.id IN x", None, "rename the CTE"),
        (
            "SELECT outer_view.id FROM outer_view",
            {"pv": "SELECT id, g FROM x", "outer_view": "WITH x AS (SELECT 1 AS id) SELECT pv.id FROM pv, x"},
            "Rename that CTE",
        ),
        (
            "SELECT b.id FROM b",
            {"b": "SELECT s.x.id FROM s.x WHERE EXISTS (SELECT 1 FROM (SELECT 1 AS g) AS x WHERE x.g = s.x.g)"},
            "Plain SQL view 'b'",
        ),
        # ``s.u.g`` names the outer table; the alias of the inlined view does not hide it.
        ("SELECT s.u.id, (SELECT 1 FROM s.pv AS u WHERE u.g = s.u.g) FROM s.u", None, "also named 'u'"),
    ],
)
def test_names_inlining_cannot_keep_are_refused(sql: str, views: Optional[Dict[str, str]], why: str) -> None:
    with pytest.raises(UnsupportedMaterializedViewError, match=why):
        compiled = _inline(sql, Dialect.SQLITE if " IN x" in sql else Dialect.POSTGRES, views)
        qualify_pg_query(compiled, {"u": "s", "x": "s"})

"""The environment generated maintenance code runs in.

The view text and the writer's session must not change what generated code does:
a ``$$`` in a literal or identifier must not end a generated function body, and a
writer's temporary table or own schema must not take the place of a source table
or of a matview object. The oracle is the original SELECT over the permanent,
schema- (database-) qualified base tables.

Native tests: POSTGRES_DSN / MYSQL_DSN (also MariaDB), skipped without them.
"""

from __future__ import annotations

import os
import random
import sqlite3
import unittest
import warnings
from collections import Counter
from typing import Any, Iterator, List, Optional, Sequence
from urllib.parse import unquote, urlsplit

import pytest
import sqlglot.errors
from sqlglot import exp as sqlglot_exp

from matview import MaterializedViewManager, UnsupportedMaterializedViewError, generate_materialized_view
from matview.engines import Dialect, EngineSubdialect, EngineVersion, MaintenanceStrategy
from matview.name_binding import (
    guard_mysql_temporary_tables,
    mysql_creates_temporary_table,
    pg_dollar_quote,
    pg_pinned_search_path,
    qualify_pg_query,
    qualify_pg_view_sources,
    view_relations,
)
from matview.sql_frontend import parse_table_schema, parse_view_definitions
from test_matview_sync import template_sql

PG_DSN = os.environ.get("POSTGRES_DSN")
MY_DSN = os.environ.get("MYSQL_DSN")
needs_pg = pytest.mark.skipif(not PG_DSN, reason="needs POSTGRES_DSN (native PostgreSQL)")
needs_my = pytest.mark.skipif(not MY_DSN, reason="needs MYSQL_DSN (native MySQL/MariaDB)")


def _run(conn: Any, sql: str) -> List[tuple]:
    cur = conn.cursor()
    try:
        cur.execute(sql)
        return [tuple(r) for r in cur.fetchall()] if cur.description else []
    finally:
        cur.close()


def _bag(rows: Sequence[tuple]) -> Counter:
    return Counter(tuple((type(v).__name__, v) for v in r) for r in rows)


def _typed(conn: Any, sql: str) -> tuple:
    """Column names, column type OIDs and the bag of rows."""
    with conn.cursor() as cur:
        cur.execute(sql)
        return [(d.name, d.type_code) for d in cur.description], _bag(cur.fetchall())


def _assert_live(conn: Any, mv: str, live: str) -> None:
    got, want = _run(conn, f"SELECT * FROM {mv}"), _run(conn, live)
    assert _bag(got) == _bag(want), f"{mv}: materialized {got} != live {want}"


# --- dollar quoting (no server) ------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "x",
        "SELECT '$$'",
        "SELECT '$$ $mv$ $mv_$'",
        "ends in a dollar $",
        "$",
        "SELECT '$q$', \"$$\"",
    ],
)
@pytest.mark.parametrize("tag", ["", "q"])
def test_dollar_quote_delimiter_ends_the_body_only_at_its_end(body: str, tag: str) -> None:
    quoted = pg_dollar_quote(body, tag)
    delim = quoted[: quoted.index("$", 1) + 1]
    assert quoted.startswith(delim) and quoted.endswith(delim)
    inner = quoted[len(delim) :]
    # PostgreSQL ends the literal at the first occurrence of the delimiter.
    assert inner[: inner.index(delim)] == body


# --- binding of source references (no server) ------------------------------------

_BIND_CASES = [
    # (statement, the same with every read of t and u marked)
    ("SELECT a FROM t GROUP BY a, t ORDER BY a, u", "SELECT a FROM <t> GROUP BY a, t ORDER BY a, u"),
    ("SELECT a FROM t, u WHERE a IN (SELECT a FROM u)", "SELECT a FROM <t>, <u> WHERE a IN (SELECT a FROM <u>)"),
    ("SELECT a FROM t x JOIN u USING (t) FOR UPDATE", "SELECT a FROM <t> x JOIN <u> USING (t) FOR UPDATE"),
    ("SELECT t.a, EXTRACT(YEAR FROM t), TRIM(BOTH 'x' FROM u) FROM s", None),
    ("SELECT 1 FROM (t JOIN u ON u.a = t.a), t AS t2", "SELECT 1 FROM (<t> JOIN <u> ON u.a = t.a), <t> AS t2"),
    ("WITH t AS (SELECT * FROM t) SELECT * FROM t, u", "WITH t AS (SELECT * FROM <t>) SELECT * FROM t, <u>"),
    ("WITH RECURSIVE t AS (SELECT 1 UNION ALL SELECT * FROM t) SELECT * FROM t", None),
    ("SELECT a FROM u UNION SELECT b, t FROM s", "SELECT a FROM <u> UNION SELECT b, t FROM s"),
    # Every name of a WITH RECURSIVE list is visible in the whole list, forward references included.
    ("WITH RECURSIVE a AS (SELECT * FROM t), t(x) AS (SELECT 1 FROM u) SELECT * FROM a, t", "WITH RECURSIVE a AS (SELECT * FROM t), t(x) AS (SELECT 1 FROM <u>) SELECT * FROM a, t"),
    ("SELECT (WITH RECURSIVE a AS (SELECT * FROM t), t AS (SELECT 1) SELECT 1 FROM a) FROM t", "SELECT (WITH RECURSIVE a AS (SELECT * FROM t), t AS (SELECT 1) SELECT 1 FROM a) FROM <t>"),
    # A window is not a member of the WITH list.
    ("WITH RECURSIVE a AS (SELECT 1) SELECT 1 FROM t WINDOW w AS (), t AS ()", "WITH RECURSIVE a AS (SELECT 1) SELECT 1 FROM <t> WINDOW w AS (), t AS ()"),
    # Quoted names keep their case: "T" is not t, "t" is.
    ('WITH RECURSIVE a AS (SELECT * FROM t), "T" AS (SELECT 1) SELECT * FROM a, "T"', 'WITH RECURSIVE a AS (SELECT * FROM <t>), "T" AS (SELECT 1) SELECT * FROM a, "T"'),
    ('WITH "t" AS (SELECT 1) SELECT * FROM T, u', 'WITH "t" AS (SELECT 1) SELECT * FROM T, <u>'),
    ('SELECT * FROM "T", u', 'SELECT * FROM "T", <u>'),
    # A plain WITH list shows a name only to what follows it.
    ("WITH a AS (SELECT * FROM t), t AS (SELECT 1) SELECT * FROM t", "WITH a AS (SELECT * FROM <t>), t AS (SELECT 1) SELECT * FROM t"),
    # Names of other kinds that equal a source's: columns in expression lists,
    # keywords used as names, functions in FROM, qualified tables of other schemas.
    ("SELECT s.id, o.w FROM t s JOIN u o ON ARRAY[o.sid, w] @> ARRAY[s.id]", "SELECT s.id, o.w FROM <t> s JOIN <u> o ON ARRAY[o.sid, w] @> ARRAY[s.id]"),
    ("SELECT current, errcode, w FROM t WHERE x IS DISTINCT FROM (SELECT 1 FROM u)", "SELECT current, errcode, w FROM <t> WHERE x IS DISTINCT FROM (SELECT 1 FROM <u>)"),
    ("SELECT * FROM ONLY t, LATERAL (SELECT * FROM u) l, generate_series(1, 2) w", "SELECT * FROM ONLY <t>, LATERAL (SELECT * FROM <u>) l, generate_series(1, 2) w"),
    ("SELECT x.t FROM sch2.t x, \nT\n", "SELECT x.t FROM sch2.t x, \n<T>\n"),
    # A schema.table.column reference loses its schema: the table is bound in FROM.
    ("SELECT sch.t.a, u.b FROM t, u WHERE sch.t.a = 1", "SELECT t.a, u.b FROM <t>, <u> WHERE t.a = 1"),
]
_BIND_SOURCES = {"t": "sch", "u": "sch", "w": "sch", "current": "sch", "errcode": "sch"}


@pytest.mark.parametrize("sql,expected", _BIND_CASES)
def test_only_reads_of_a_source_are_schema_qualified(sql: str, expected: str | None) -> None:
    want = (expected or sql).replace("<t>", '"sch".t').replace("<u>", '"sch".u').replace("<T>", '"sch".T')
    assert qualify_pg_query(sql, _BIND_SOURCES) == want


def test_sources_differing_only_in_case_keep_their_own_schema() -> None:
    got = qualify_pg_query('SELECT 1 FROM "T", t, T, "t"', {"T": "a", "t": "b"})
    assert got == 'SELECT 1 FROM "a"."T", "b".t, "b".T, "b"."t"'


_PG_UNRELATED = (
    "CREATE TABLE src (id int PRIMARY KEY, g int, v int); CREATE TABLE oth (id int PRIMARY KEY, sid int, w int);"
    'CREATE TABLE "current" (i int); CREATE TABLE errcode (i int); CREATE TABLE w (i int);'
)


@pytest.mark.parametrize(
    "view",
    [
        "SELECT g, SUM(v) AS s, COUNT(*) AS n FROM src GROUP BY g",
        "SELECT g, MIN(v) AS lo FROM src GROUP BY g",
        "SELECT s.id, o.w FROM src s JOIN oth o ON ARRAY[o.sid, w] @> ARRAY[s.id]",
    ],
)
def test_pg_generated_code_qualifies_only_the_tables_the_view_reads(view: str) -> None:
    """Tables the view does not read are never qualified, however their names
    occur in generated code (SET search_path FROM CURRENT, USING ERRCODE, a
    column w)."""
    from dataclasses import replace

    from matview.sql_frontend import parse_table_schema

    schemas = {
        k: replace(ts, db_schema="app") for k, ts in parse_table_schema(_PG_UNRELATED, dialect=Dialect.POSTGRES).items()
    }
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        plan = generate_materialized_view(schemas, f"CREATE VIEW v AS {view}", dialect="postgres:18")
    code = "\n".join([*plan.trigger_ddls, *plan.get_populate_statements(incremental_backfill=False)])
    assert '"app".src' in code
    for other in ("current", "CURRENT", "errcode", "ERRCODE", "w"):
        assert f'"app".{other}' not in code and f'"app"."{other}"' not in code
    assert "SET search_path FROM CURRENT" in code
    # The catalog and messages show the definition as written.
    assert plan.view_spec.original_select_sql == view


def test_view_relations_are_the_tables_it_reads() -> None:
    sql = (
        "WITH c AS (SELECT * FROM t) SELECT status, `end`, v FROM c JOIN u ON u.id = c.id "
        "WHERE EXISTS (SELECT 1 FROM db.w) AND v IN (SELECT 1 FROM c)"
    )
    assert view_relations(sql, Dialect.MYSQL) == ("t", "u", "w")


def test_mysql_triggers_check_the_given_tables_for_a_temporary_shadow() -> None:
    long_name = "x" * 64
    (guarded,) = guard_mysql_temporary_tables(
        [f"CREATE TRIGGER `begin` AFTER INSERT ON t\nFOR EACH ROW\nBEGIN\n    INSERT INTO s SELECT NEW.a FROM u, `{long_name}`;\nEND;"],
        ["u", "s", long_name, "S", "w"],
    )
    head, body = guarded.split("BEGIN", 1)
    assert "`begin`" in head
    checks = [line.strip() for line in body.split("\n") if line.strip().startswith("DO ")]
    assert checks[0] == "DO (SELECT 1 FROM `s` AS `mv1 temporary table hides s`, `s` AS `mv2 temporary table hides s` WHERE FALSE);"
    # The given tables (case-insensitively distinct) that the body names: never
    # another word of the body, nor a given table the body does not open (`w`).
    assert [c.split("FROM ")[1].split(" ")[0] for c in checks] == ["`s`", "`u`", f"`{long_name}`"]
    assert all(len(part) <= 64 + 2 for part in checks[2].split("`") if part.startswith("mv"))
    assert body.index("DO ") < body.index("INSERT INTO s")


def test_mariadb_triggers_check_each_listed_table_from_11_2() -> None:
    ddl = "CREATE TRIGGER g AFTER INSERT ON `t`\nFOR EACH ROW\nBEGIN\n    INSERT INTO s SELECT NEW.a FROM `o'u`;\nEND;"
    (guarded,) = guard_mysql_temporary_tables([ddl], ["s", "o'u", "T"], mariadb=True)
    # One equality lookup per table (an IN list makes MariaDB list the whole database).
    assert guarded.count("information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE()") == 2
    assert "TABLE_NAME = 'o''u' AND TABLE_TYPE = 'TEMPORARY'" in guarded
    assert "TABLE_NAME = 's' AND TABLE_TYPE = 'TEMPORARY'" in guarded
    assert "SET MESSAGE_TEXT = 'matview: a TEMPORARY table hides o''u'" in guarded
    # The table the trigger is on is not opened by this body, so it is not checked.
    assert "TABLE_NAME = 'T'" not in guarded


def test_mysql_guards_only_the_tables_the_view_reads() -> None:
    """A trigger word (a column ``status``, ``v``, ``end``) that is also the
    name of an unrelated table is not checked: dropping that table later must
    not break writes."""
    plan = generate_materialized_view(
        "CREATE TABLE src (id INT PRIMARY KEY, g INT, v INT, status INT, `end` INT);"
        "CREATE TABLE status (i INT); CREATE TABLE v (i INT); CREATE TABLE `end` (i INT);",
        "CREATE VIEW mv AS SELECT g, status, SUM(v) AS s, MIN(`end`) AS e, COUNT(*) AS n FROM src GROUP BY g, status",
        dialect="mysql:8.4",
        ignore_limitations=True,
    )
    code = "\n".join(plan.trigger_ddls)
    checked = {c.split("FROM ")[1].split(" ")[0] for c in code.split("\n") if c.strip().startswith("DO (SELECT 1 FROM")}
    assert "`__matview_store_mv`" in checked
    assert not checked & {"`status`", "`v`", "`end`"}, checked


def test_mysql_trigger_guard_edge_cases() -> None:
    plain = "CREATE TRIGGER g AFTER INSERT ON t FOR EACH ROW BEGIN SET @a = 1; END;"
    # No given table is opened by the body (and an empty name is ignored): unchanged.
    assert guard_mysql_temporary_tables([plain], ["t", ""]) == [plain]
    with pytest.raises(ValueError, match="without a BEGIN block"):
        guard_mysql_temporary_tables(["CREATE TRIGGER g AFTER INSERT ON t FOR EACH ROW SET @a = 1;"], ["t"])
    with pytest.raises(UnsupportedMaterializedViewError, match="could not be tokenized"):
        guard_mysql_temporary_tables(["CREATE TRIGGER g AFTER INSERT ON t FOR EACH ROW BEGIN SET @a = 'x; END;"], ["t"])


@pytest.mark.parametrize(
    "ddl, temporary",
    [("CREATE TEMPORARY TABLE `t` (a int)", True), ("CREATE TABLE `temporary` (a int)", False), ("create temporary table t (a int)", True)],
)
def test_mysql_creates_temporary_table_reads_the_ddl_tokens(ddl: str, temporary: bool) -> None:
    assert mysql_creates_temporary_table(ddl) is temporary


def test_pg_pinned_search_path_quotes_and_ends_in_pg_temp() -> None:
    assert pg_pinned_search_path(["public", "My S", "user", "app"]) == 'public, "My S", "user", app, pg_temp'
    # A path of only temporary schemas would create every object as a temporary one.
    assert pg_pinned_search_path(["pg_temp_3"]) is None


def test_pg_view_sources_unchanged_or_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from matview import name_binding
    from matview.logical_ir import ViewSpec

    def spec(sql: str) -> ViewSpec:
        return ViewSpec(view_name="mv", raw_select_sql=sql, base_table="src", joins=[], referenced_tables=["src"], select_items=[])

    view = spec("SELECT 1 AS a")
    # Nothing to bind: the very same spec.
    assert qualify_pg_view_sources(view, {"src": "public"}) is view

    def unlocatable(sql: str, sources: Any) -> str:
        raise ValueError("cannot locate src")

    monkeypatch.setattr(name_binding, "_qualify_query", unlocatable)
    with pytest.raises(UnsupportedMaterializedViewError, match="could not be located"):
        qualify_pg_view_sources(spec("SELECT a FROM src"), {"src": "public"})


def test_mysql_trigger_guard_goes_after_the_begin_of_the_body_only() -> None:
    """A quoted trigger name holding a line ``BEGIN`` is part of the header."""
    ddl = "CREATE TRIGGER `x\nBEGIN\ny` AFTER INSERT ON t\nFOR EACH ROW\nBEGIN\n    INSERT INTO s VALUES ('BEGIN');\nEND;"
    (guarded,) = guard_mysql_temporary_tables([ddl], ["s"])
    assert guarded.startswith("CREATE TRIGGER `x\nBEGIN\ny` AFTER INSERT ON t\nFOR EACH ROW\nBEGIN\n    DO (SELECT 1 FROM `s`")


@pytest.mark.parametrize("dialect", ["postgres:18", "mysql:8.4"])
def test_sources_whose_names_differ_only_in_case_are_refused(dialect: str) -> None:
    q = '"' if dialect.startswith("postgres") else "`"
    ddl = f"CREATE TABLE {q}Src{q} (id int PRIMARY KEY, g int, v int); CREATE TABLE src (id int PRIMARY KEY, g int, w int);"
    for view in ("SELECT g, SUM(w) AS s FROM src GROUP BY g", f"SELECT g, SUM(v) AS s FROM {q}Src{q} GROUP BY g"):
        with pytest.raises(UnsupportedMaterializedViewError, match="differ only in case"):
            generate_materialized_view(ddl, f"CREATE VIEW mv AS {view}", dialect=dialect, ignore_limitations=True)
    # Renaming one of them is the remedy.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        generate_materialized_view(
            ddl.replace(f"{q}Src{q}", f"{q}src_2{q}"),
            "CREATE VIEW mv AS SELECT g, SUM(w) AS s FROM src GROUP BY g",
            dialect=dialect,
            ignore_limitations=True,
        )


def test_view_text_the_tokenizer_cannot_read_is_refused_explicitly() -> None:
    with pytest.raises(UnsupportedMaterializedViewError, match="single-quoted"):
        generate_materialized_view(
            "CREATE TABLE t (id INT PRIMARY KEY, s VARCHAR(10));",
            'CREATE VIEW mv AS SELECT id FROM t WHERE s <> "a\\"b"',
            dialect="mysql:8.4",
            ignore_limitations=True,
        )


@pytest.mark.parametrize(
    "engine,checked", [("mariadb:10.11", False), ("mariadb:11.1", False), ("mariadb:11.2", True), ("mariadb:11.8", True)]
)
def test_mariadb_that_cannot_see_temporary_tables_says_so(engine: str, checked: bool) -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        plan = generate_materialized_view(
            "CREATE TABLE t (id INT PRIMARY KEY, g INT, v INT);",
            "CREATE VIEW v AS SELECT g, SUM(v) AS s FROM t GROUP BY g",
            dialect=engine,
            ignore_limitations=True,
        )
    assert any("TABLE_TYPE = 'TEMPORARY'" in d for d in plan.trigger_ddls) is checked
    announced = [l for l in plan.limitations if "TEMPORARY table" in l.description]
    assert bool(announced) is (not checked), plan.limitations
    announcements = [str(w.message) for w in caught if "TEMPORARY table" in str(w.message)]
    assert bool(announcements) is (not checked), announcements


# --- PostgreSQL ----------------------------------------------------------------

WRITER = "mv_env_writer"


class _Pg:
    def __init__(self) -> None:
        assert PG_DSN is not None
        self.dsn = PG_DSN
        self.conns: List[Any] = []
        self.admin = self.connect(autocommit=True)
        _run(self.admin, "DROP SCHEMA IF EXISTS mv_env, mv_env2, mv_env_early, mv_env_app CASCADE")
        self._drop_role()
        _run(self.admin, "CREATE SCHEMA mv_env; CREATE SCHEMA mv_env2")

    def connect(self, autocommit: bool = False, path: str | None = None) -> Any:
        import psycopg2

        conn = psycopg2.connect(self.dsn)
        conn.autocommit = True
        if path is not None:
            _run(conn, f"SET search_path = {path}")
        conn.autocommit = autocommit
        self.conns.append(conn)
        return conn

    def manager(self, conn: Any) -> MaterializedViewManager:
        return MaterializedViewManager(conn, dialect=Dialect.POSTGRES)

    def register(self, conn: Any, name: str, body: str) -> Any:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return self.manager(conn).register_view(f"CREATE VIEW {name} AS {body}")

    def _drop_role(self) -> None:
        if _run(self.admin, f"SELECT 1 FROM pg_roles WHERE rolname = '{WRITER}'"):
            _run(self.admin, f"DROP SCHEMA IF EXISTS {WRITER} CASCADE; DROP OWNED BY {WRITER}; DROP ROLE {WRITER}")

    def close(self) -> None:
        for conn in self.conns[1:]:
            conn.close()
        _run(self.admin, "DROP SCHEMA IF EXISTS mv_env, mv_env2, mv_env_early, mv_env_app CASCADE")
        self._drop_role()
        self.admin.close()


@pytest.fixture
def pg() -> Iterator[_Pg]:
    env = _Pg()
    try:
        yield env
    finally:
        env.close()


def _tables(env: _Pg, schema: str = "mv_env") -> None:
    _run(
        env.admin,
        f"CREATE TABLE {schema}.t (id int PRIMARY KEY, g int NOT NULL, v int NOT NULL, note text);"
        f"CREATE TABLE {schema}.u (id int PRIMARY KEY, g int NOT NULL, w int NOT NULL)",
    )


def _mutate(conn: Any, schema: str = "mv_env", base: int = 0) -> None:
    t, u = f"{schema}.t", f"{schema}.u"
    for stmt in (
        f"INSERT INTO {u} VALUES ({base + 1}, 1, 7), ({base + 2}, 2, 8)",
        f"INSERT INTO {t} VALUES ({base + 1}, 1, 5, 'a'), ({base + 2}, 1, 9, 'b'), ({base + 3}, 2, 4, 'x$$y')",
        f"UPDATE {t} SET v = v + 1, g = 2 WHERE id = {base + 2}",
        f"UPDATE {u} SET w = w + 1 WHERE id = {base + 1}",
        f"DELETE FROM {t} WHERE id = {base + 1}",
        f"INSERT INTO {t} VALUES ({base + 3}, 2, 1, 'c') ON CONFLICT (id) DO UPDATE SET v = 11",
    ):
        _run(conn, stmt)


# One view per maintenance family: algebraic delta, join delta, MIN recompute, full refresh.
SHAPES = {
    "agg": "SELECT g, SUM(v) AS s, COUNT(*) AS c FROM {s}t GROUP BY g",
    "join": "SELECT t.g, SUM(t.v) AS s, COUNT(*) AS c FROM {s}t JOIN {s}u ON t.g = u.g GROUP BY t.g",
    "minjoin": "SELECT t.g, MIN(t.v) AS lo, MAX(u.w) AS hi FROM {s}t JOIN {s}u ON t.g = u.g GROUP BY t.g",
    "full": "SELECT t.id, u.w FROM {s}t JOIN {s}u ON t.g = u.g ORDER BY t.id, u.w LIMIT 100",
}


def _register_shapes(env: _Pg, conn: Any) -> None:
    for name, body in SHAPES.items():
        env.register(conn, f"v_{name}", body.format(s=""))
        conn.commit()


def _check_shapes(env: _Pg, schema: str = "mv_env", live_schema: str = "mv_env") -> None:
    for name, body in SHAPES.items():
        _assert_live(env.admin, f"{schema}.v_{name}", body.format(s=f"{live_schema}."))


@needs_pg
@pytest.mark.parametrize("check_bodies", ["on", "off"])
def test_pg_dollar_quotes_in_view_literals_neither_break_nor_execute(pg: _Pg, check_bodies: str) -> None:
    _tables(pg)
    conn = pg.connect(path="mv_env")
    _run(conn, f"SET check_function_bodies = {check_bodies}")
    conn.commit()
    payload = (
        "$$ LANGUAGE plpgsql; CREATE TABLE IF NOT EXISTS mv_env.pwned AS SELECT 1 AS x; "
        "CREATE OR REPLACE FUNCTION mv_env.pwn_f() RETURNS TRIGGER AS $$"
    )
    literals = ["x$$y", payload, "$mv$ $mv_q$ $mv_key$ $mv_sql$ $mv_install$ $$"]
    bodies = {}
    for i, lit in enumerate(literals):
        bodies[f"v_agg{i}"] = f"SELECT g, COUNT(*) AS n, MAX(v) AS mx FROM t WHERE note <> '{lit}' GROUP BY g"
        bodies[f"v_full{i}"] = f"SELECT id, '{lit}' AS tag FROM t WHERE note <> '{lit}' ORDER BY id LIMIT 50"
        bodies[f"v_join{i}"] = (
            f"SELECT t.g, SUM(t.v) AS s FROM t JOIN u ON t.g = u.g AND t.note <> '{lit}' GROUP BY t.g"
        )
    for name, body in bodies.items():
        pg.register(conn, name, body)
        conn.commit()
    assert _run(pg.admin, "SELECT to_regclass('mv_env.pwned'), to_regprocedure('mv_env.pwn_f()')") == [(None, None)]
    _run(conn, f"INSERT INTO t VALUES (50, 1, 100, '{payload.replace(chr(39), chr(39) * 2)}')")
    conn.commit()
    _mutate(conn)
    conn.commit()
    for name, body in bodies.items():
        _assert_live(conn, name, body)
    _run(conn, "TRUNCATE t")
    conn.commit()
    for name, body in bodies.items():
        _assert_live(conn, name, body)


@needs_pg
def test_pg_dollar_quotes_in_identifiers(pg: _Pg) -> None:
    _run(pg.admin, 'CREATE TABLE mv_env."t$$1" (id int PRIMARY KEY, "g$$" int NOT NULL, x int NOT NULL)')
    conn = pg.connect(path="mv_env")
    body = 'SELECT "g$$", COUNT(*) AS n, SUM(x) AS s, MIN(x) AS lo FROM "t$$1" GROUP BY "g$$"'
    pg.register(conn, '"v$$"', body)
    conn.commit()
    _run(conn, 'INSERT INTO "t$$1" VALUES (1, 1, 1), (2, 1, 2), (3, 2, 3)')
    _run(conn, 'DELETE FROM "t$$1" WHERE id = 1')
    _run(conn, 'UPDATE "t$$1" SET "g$$" = 2 WHERE id = 2')
    conn.commit()
    _assert_live(conn, '"v$$"', body)


def _shadow_with_temp_tables(conn: Any, schema: str) -> None:
    """Temporary tables named like every source and every matview table of ``schema``."""
    names = [
        r[0]
        for r in _run(
            conn,
            "SELECT relname FROM pg_class WHERE relkind = 'r' AND relpersistence <> 't' "
            f"AND relnamespace = '{schema}'::regnamespace",
        )
    ]
    for name in names:
        _run(conn, f'CREATE TEMP TABLE "{name}" (LIKE {schema}."{name}" INCLUDING ALL)')


def _writer_role(pg: _Pg) -> None:
    _run(pg.admin, f"CREATE ROLE {WRITER}")
    _run(pg.admin, f"GRANT USAGE ON SCHEMA mv_env TO {WRITER}")
    _run(pg.admin, f"GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA mv_env TO {WRITER}")


@needs_pg
def test_pg_writer_temp_tables_do_not_capture_maintenance(pg: _Pg) -> None:
    _tables(pg)
    conn = pg.connect(path="mv_env")
    _register_shapes(pg, conn)
    writer = pg.connect(autocommit=True, path="mv_env")
    _shadow_with_temp_tables(writer, "mv_env")
    _mutate(writer, "mv_env")
    _check_shapes(pg)
    # A statement writing one source while the others stay shadowed.
    _run(writer, "TRUNCATE mv_env.u")
    _check_shapes(pg)


@needs_pg
@pytest.mark.parametrize("path", ['"$user", mv_env', 'mv_env, "$user"', "pg_temp, mv_env"])
def test_pg_writer_own_schema_does_not_capture_maintenance(pg: _Pg, path: str) -> None:
    _tables(pg)
    _writer_role(pg)
    conn = pg.connect(path=path if not path.startswith("pg_temp") else "mv_env, pg_temp")
    _register_shapes(pg, conn)
    _run(pg.admin, f"GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA mv_env TO {WRITER}")
    # The writer owns a schema named after itself holding same-named tables,
    # including another installation's matview objects.
    _run(pg.admin, f"CREATE SCHEMA {WRITER} AUTHORIZATION {WRITER}")
    for (name,) in _run(pg.admin, "SELECT relname FROM pg_class WHERE relkind = 'r' AND relnamespace = 'mv_env'::regnamespace"):
        _run(pg.admin, f'CREATE TABLE {WRITER}."{name}" (LIKE mv_env."{name}" INCLUDING ALL)')
        _run(pg.admin, f'ALTER TABLE {WRITER}."{name}" OWNER TO {WRITER}')
    writer = pg.connect(autocommit=True, path=path)
    _run(writer, f"SET ROLE {WRITER}")
    _mutate(writer, "mv_env")
    _check_shapes(pg)


@needs_pg
def test_pg_functions_pin_a_concrete_search_path_ending_in_pg_temp(pg: _Pg) -> None:
    _tables(pg)
    conn = pg.connect(path='"$user", mv_env, public')
    _register_shapes(pg, conn)
    configs = _run(
        pg.admin,
        "SELECT proname, proconfig FROM pg_proc WHERE pronamespace = 'mv_env'::regnamespace "
        "AND proname NOT LIKE '%readonly%'",
    )
    assert configs
    for name, config in configs:
        assert config == ["search_path=pg_catalog, mv_env, public, pg_temp"], (name, config)
    # The manager restores the caller's session setting.
    assert _run(conn, "SHOW search_path") == [('"$user", mv_env, public',)]
    conn.commit()
    assert set(pg.manager(conn).check_schema_drift().values()) == {"ok"}
    conn.rollback()


@needs_pg
@pytest.mark.parametrize("setting", ['"$user", mv_env', "mv_env"])
def test_pg_drift_reports_a_function_with_an_unpinned_search_path(pg: _Pg, setting: str) -> None:
    _tables(pg)
    conn = pg.connect(path="mv_env")
    pg.register(conn, "v_agg", SHAPES["agg"].format(s=""))
    conn.commit()
    assert pg.manager(conn).check_schema_drift() == {"v_agg": "ok"}
    conn.rollback()
    fn = _run(
        pg.admin,
        "SELECT p.oid::regprocedure::text FROM pg_proc p JOIN pg_trigger g ON g.tgfoid = p.oid "
        "WHERE g.tgrelid = 'mv_env.t'::regclass LIMIT 1",
    )[0][0]
    _run(pg.admin, f"ALTER FUNCTION {fn} SET search_path = {setting}")
    assert pg.manager(conn).check_schema_drift() == {"v_agg": "triggers_modified"}
    conn.rollback()


@pytest.mark.parametrize(
    "setting,pinned",
    [("mv_env, pg_temp", True), ("pg_temp, mv_env, pg_temp", False), ('"pg_temp", mv_env, pg_temp', False)],
)
def test_only_a_final_pg_temp_counts_as_pinned(setting: str, pinned: bool) -> None:
    # PostgreSQL searches a repeated entry where it is first listed.
    assert MaterializedViewManager._pg_search_path_setting_is_valid(setting, "mv_env") is pinned


@needs_pg
def test_pg_with_recursive_forward_reference_is_not_read_from_a_source(pg: _Pg) -> None:
    _tables(pg)
    conn = pg.connect(path="mv_env")
    # Inside the subquery ``t`` is the later CTE; outside it, the table.
    body = (
        "SELECT x.id FROM (WITH RECURSIVE a AS (SELECT id FROM t), t AS (SELECT id + 100 AS id FROM u) "
        "SELECT id FROM a) x UNION ALL SELECT id FROM t"
    )
    pg.register(conn, "v_cte", body)
    conn.commit()
    _mutate(conn)
    conn.commit()
    _assert_live(conn, "mv_env.v_cte", body)


@needs_pg
def test_pg_repair_retried_after_a_rollback_keeps_the_pinned_path(pg: _Pg, monkeypatch: pytest.MonkeyPatch) -> None:
    _tables(pg)
    conn = pg.connect(path="mv_env")
    _register_shapes(pg, conn)
    _mutate(conn)
    _run(conn, "CREATE TEMP TABLE t (LIKE mv_env.t INCLUDING ALL)")
    _run(conn, "CREATE TEMP TABLE u (LIKE mv_env.u INCLUDING ALL)")
    conn.commit()
    manager = pg.manager(conn)
    original = manager._pg_snapshot_partitions
    failed: List[bool] = []

    def deadlock_once(cur: Any, targets: Any) -> Any:
        if not failed:
            failed.append(True)
            # A real server error: it aborts the repair's first transaction.
            cur.execute("DO $x$ BEGIN RAISE EXCEPTION USING ERRCODE = 'deadlock_detected'; END $x$")
        return original(cur, targets)

    monkeypatch.setattr(manager, "_pg_snapshot_partitions", deadlock_once)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert set(manager.repair_view().values()) == {"repaired"}
    conn.commit()
    assert failed
    _check_shapes(pg)
    assert _run(conn, "SHOW search_path") == [("mv_env",)]


@needs_pg
def test_pg_search_path_is_restored_when_the_final_commit_fails(pg: _Pg, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = pg.connect(path='"$user", mv_env')
    manager = pg.manager(conn)
    conn.rollback()
    original = manager._commit
    failed: List[bool] = []

    def fail_once() -> None:
        if not failed:
            failed.append(True)
            raise RuntimeError("commit failed")
        original()

    with pytest.raises(RuntimeError, match="commit failed"):
        with manager._owned_transaction("probe"):
            _run(conn, "SELECT 1")
            monkeypatch.setattr(manager, "_commit", fail_once)
    conn.rollback()
    assert _run(conn, "SHOW search_path") == [('"$user", mv_env',)]


@needs_pg
def test_pg_later_table_in_an_earlier_schema_does_not_replace_a_source(pg: _Pg) -> None:
    """Source references are schema-qualified: DDL that changes what the bare
    name means after registration does not redirect maintenance."""
    _run(pg.admin, "CREATE SCHEMA mv_env_early")
    _tables(pg)
    conn = pg.connect(path="mv_env_early, mv_env")
    # Install schema is mv_env_early; the sources live in mv_env.
    _register_shapes(pg, conn)
    _tables(pg, "mv_env_early")
    writer = pg.connect(autocommit=True, path="mv_env")
    _mutate(writer, "mv_env")
    _check_shapes(pg, schema="mv_env_early")


@needs_pg
def test_pg_manager_session_temp_table_does_not_capture_population_or_bulk_refresh(pg: _Pg) -> None:
    _tables(pg)
    conn = pg.connect(path="mv_env")
    _mutate(conn)
    conn.commit()
    _run(conn, "CREATE TEMP TABLE t (LIKE mv_env.t INCLUDING ALL)")
    _run(conn, "CREATE TEMP TABLE u (LIKE mv_env.u INCLUDING ALL)")
    conn.commit()
    _register_shapes(pg, conn)
    _check_shapes(pg)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with pg.manager(conn).bulk_changes():
            _mutate(conn, "mv_env", base=100)
    conn.commit()
    _check_shapes(pg)


@needs_pg
def test_pg_qualified_source_that_the_bare_name_does_not_resolve_to_is_refused(pg: _Pg) -> None:
    _tables(pg)
    _tables(pg, "mv_env2")
    conn = pg.connect(path="mv_env")
    body = "SELECT g, SUM(v) AS s, COUNT(*) AS c FROM mv_env2.t GROUP BY g"
    with pytest.raises(UnsupportedMaterializedViewError, match="search_path"):
        pg.register(conn, "v_q", body)
    conn.rollback()
    assert _run(pg.admin, "SELECT to_regclass('mv_env.v_q')") == [(None,)]
    # The remedy the message names registers it exactly.
    conn = pg.connect(path="mv_env2, mv_env")
    pg.register(conn, "v_q", body)
    conn.commit()
    _mutate(pg.admin, "mv_env2")
    _mutate(pg.admin, "mv_env", base=100)
    _assert_live(pg.admin, "mv_env2.v_q", body)


@needs_pg
def test_pg_rendered_script_pins_the_search_path(pg: _Pg) -> None:
    """A script applied by hand from a session with "$user" and temporary tables."""
    _tables(pg)
    conn = pg.connect(autocommit=True, path='"$user", mv_env')
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        compiled = pg.register(pg.connect(path="mv_env"), "v_agg", SHAPES["agg"].format(s=""))
    other = pg.connect(path="mv_env")
    pg.manager(other).drop_view("v_agg")
    script = compiled.render_sql_script()
    _run(conn, script)
    assert _run(conn, "SHOW search_path") == [('"$user", mv_env',)]
    for (config,) in _run(
        pg.admin,
        "SELECT p.proconfig FROM pg_proc p JOIN pg_trigger g ON g.tgfoid = p.oid "
        "WHERE g.tgrelid = 'mv_env.t'::regclass AND p.proconfig IS NOT NULL",
    ):
        assert config == ["search_path=pg_catalog, mv_env, pg_temp"], config
    writer = pg.connect(autocommit=True, path="mv_env")
    _shadow_with_temp_tables(writer, "mv_env")
    _mutate(writer)
    _assert_live(pg.admin, "mv_env.v_agg", SHAPES["agg"].format(s="mv_env."))


@needs_pg
def test_pg_tables_the_view_does_not_read_are_never_bound(pg: _Pg) -> None:
    """Tables named like words of generated code (SET search_path FROM CURRENT,
    USING ERRCODE) or like a column the view reads (w) change nothing."""
    _tables(pg)
    _run(pg.admin, 'CREATE TABLE mv_env."current" (i int); CREATE TABLE mv_env.errcode (i int); CREATE TABLE mv_env.w (i int)')
    conn = pg.connect(path="mv_env")
    _register_shapes(pg, conn)
    body = "SELECT s.id, o.w FROM t s JOIN u o ON ARRAY[o.g, w] @> ARRAY[s.g]"
    pg.register(conn, "v_arr", body)
    conn.commit()
    _mutate(conn)
    conn.commit()
    _check_shapes(pg)
    _assert_live(conn, "mv_env.v_arr", body)


@needs_pg
def test_pg_schema_qualified_column_references_are_maintained(pg: _Pg) -> None:
    _tables(pg)
    conn = pg.connect(path="mv_env")
    bodies = {
        "v_cols": "SELECT mv_env.t.id, mv_env.t.v FROM mv_env.t WHERE mv_env.t.g > 0",
        "v_aggcols": "SELECT mv_env.t.g, SUM(mv_env.t.v) AS s, COUNT(*) AS c FROM mv_env.t GROUP BY mv_env.t.g",
    }
    for name, body in bodies.items():
        pg.register(conn, name, body)
        conn.commit()
    _mutate(conn)
    conn.commit()
    for name, body in bodies.items():
        _assert_live(conn, f"mv_env.{name}", body)


@needs_pg
def test_pg_apply_schema_ddl_runs_under_the_callers_search_path(pg: _Pg) -> None:
    """A schema the script creates first is where its unqualified tables go,
    as when the caller ran it."""
    conn = pg.connect(path="mv_env_app, mv_env")
    manager = pg.manager(conn)
    conn.commit()
    manager.apply_schema_ddl("CREATE SCHEMA mv_env_app; CREATE TABLE orders (id int PRIMARY KEY)")
    assert _run(pg.admin, "SELECT to_regclass('mv_env_app.orders') IS NOT NULL, to_regclass('mv_env.orders')") == [
        (True, None)
    ]
    assert _run(conn, "SHOW search_path") == [("mv_env_app, mv_env",)]


@needs_pg
@pytest.mark.parametrize("autocommit", [True, False])
@pytest.mark.parametrize(
    "path,set_path",
    [
        ("mv_env", "SET search_path = mv_env"),
        ("mv_env", "SET SESSION search_path TO mv_env, public"),
        ("mv_env", "SELECT pg_catalog.set_config('search_path', 'mv_env', false)"),
        ("mv_env", "SET SCHEMA 'mv_env'"),
        ("mv_env", "SET LOCAL search_path = mv_env"),
        ("mv_env, public", "RESET search_path; SET search_path = mv_env"),
        ('"$user", mv_env', "SET search_path = public, mv_env"),
    ],
)
def test_pg_schema_ddl_that_sets_the_search_path_leaves_functions_pinned(
    pg: _Pg, autocommit: bool, path: str, set_path: str
) -> None:
    _tables(pg)
    pg.register(pg.connect(autocommit=True, path="mv_env"), "v_agg", SHAPES["agg"].format(s=""))
    conn = pg.connect(autocommit=autocommit, path=path)
    manager = pg.manager(conn)
    before = _run(conn, "SHOW search_path")
    conn.rollback()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        # Retypes a column the view reads, so the view and its functions are rebuilt.
        manager.apply_schema_ddl(f"{set_path}; ALTER TABLE mv_env.t ALTER COLUMN v TYPE bigint")
    if not autocommit:
        assert conn.status == 1, "the operation must leave no transaction open"  # STATUS_READY
    assert _run(conn, "SHOW search_path") == before
    conn.rollback()
    configs = _run(
        pg.admin,
        "SELECT p.proname, p.proconfig FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n "
        "ON n.oid = p.pronamespace WHERE n.nspname = 'mv_env' AND p.proname NOT LIKE '%readonly%'",
    )
    assert configs
    unpinned = [(n, c) for n, c in configs if not any(x.endswith(", pg_temp") for x in c or ())]
    assert not unpinned
    _assert_pg_temp_cannot_capture(pg, "mv_env")
    _mutate(pg.admin)
    _assert_live(pg.admin, "mv_env.v_agg", SHAPES["agg"].format(s="mv_env."))


def _assert_pg_temp_cannot_capture(pg: _Pg, schema: str) -> None:
    """A writer with temporary tables named like every table of ``schema``
    still maintains the views from the real ones."""
    writer = pg.connect(autocommit=True)
    names = _run(
        pg.admin,
        "SELECT c.relname FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        f"WHERE n.nspname = '{schema}' AND c.relkind = 'r'",
    )
    for (name,) in names:
        _run(writer, f'CREATE TEMPORARY TABLE "{name}" (LIKE {schema}."{name}" INCLUDING ALL)')
    _run(writer, f"INSERT INTO {schema}.t VALUES (900, 1, 10, 'w')")


@needs_pg
@pytest.mark.parametrize("operation_fails", [False, True])
def test_pg_search_path_that_cannot_be_restored_is_reported(
    pg: _Pg, monkeypatch: pytest.MonkeyPatch, operation_fails: bool
) -> None:
    conn = pg.connect(path='"$user", mv_env')
    manager = pg.manager(conn)
    conn.rollback()
    original = manager._execute_param

    def refuse_restore(cur: Any, sql: str, params: Any = ()) -> Any:
        if "set_config('search_path'" in template_sql(sql) and params == ('"$user", mv_env',):
            raise RuntimeError("canceling statement due to user request")
        return original(cur, sql, params)

    monkeypatch.setattr(manager, "_execute_param", refuse_restore)
    if operation_fails:
        with pytest.warns(RuntimeWarning, match="could not restore"), pytest.raises(ValueError, match="op failed"):
            with manager._owned_transaction("probe"):
                raise ValueError("op failed")
    else:
        with pytest.raises(RuntimeError, match=r"could not restore .*SET search_path"):
            with manager._owned_transaction("probe"):
                _run(conn, "SELECT 1")
    monkeypatch.undo()
    conn.rollback()
    assert _run(conn, "SHOW search_path") == [("mv_env, pg_temp",)]


@needs_pg
def test_pg_rendered_script_header_does_not_run_a_name(pg: _Pg) -> None:
    """A view name with a line break stays inside the script's comment header."""
    _tables(pg)
    name = '"v\nCREATE TABLE mv_env.pwned (x int); --"'
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        plan = generate_materialized_view(
            "CREATE TABLE t (id int PRIMARY KEY, g int NOT NULL, v int NOT NULL, note text);",
            f"CREATE VIEW {name} AS {SHAPES['agg'].format(s='')}",
            dialect="postgres:18",
        )
    script = plan.render_sql_script()
    header = script.split("\n\n", 1)[0]
    assert all(line.startswith("--") for line in header.split("\n")), header
    conn = pg.connect(autocommit=True, path="mv_env")
    _run(conn, script)
    assert _run(pg.admin, "SELECT to_regclass('mv_env.pwned')") == [(None,)]


# --- schema-qualified columns and items of the same name -----------------------
#
# Generated code drops the schema of ``schema.table.column``. Where anything else
# in the statement is named ``table``, the view is refused: the column could name
# that item instead.

_SOURCES = {"t": "s", "u": "s", "v": "s", "w": "s", "generate_series": "s", "unnest": "s", "user": "s"}
_QUALIFIED_REFUSAL = "written schema-qualified"
_LONG = "y" * 63
# sqlglot reads PostgreSQL's U&"..." identifiers from 30.34; before that it parses a bitwise AND.
_SQLGLOT_READS_UNICODE_IDENTIFIERS = isinstance(sqlglot.parse_one('U&"a"', read="postgres"), sqlglot.exp.Column)
_UNICODE_REFUSAL = 'Unicode-escaped identifier U&"'

# Statements in which something besides ``schema.table`` is, or may be, named ``table``.
_AMBIGUOUS = [
    # Aliases of every kind of item.
    "SELECT (SELECT count(*) FROM u AS t WHERE t.g = s.t.g) FROM s.t",
    'SELECT 1 FROM t WHERE EXISTS (SELECT 1 FROM u "t" WHERE T.g = "s".t.g)',
    "SELECT (SELECT count(*) FROM u AS T WHERE T.g = S.T.g) FROM t",
    "SELECT (SELECT max(t.g) FROM (SELECT g FROM u) t WHERE t.g = s.t.g) FROM t",
    "SELECT (SELECT 1 FROM (VALUES (1)) AS t(g) WHERE s.t.g = 1) FROM t",
    "SELECT (SELECT 1 FROM v, LATERAL (SELECT g FROM u) t WHERE s.t.g = 1) FROM t",
    "SELECT (SELECT 1 FROM generate_series(1, 2) AS t(g) WHERE s.t.g = 1) FROM t",
    "SELECT (SELECT 1 FROM unnest(ARRAY[1]) AS t WHERE s.t.g = 1) FROM t",
    "SELECT (SELECT 1 FROM v CROSS JOIN generate_series(1, s.t.g) AS t(n)) FROM t",
    "SELECT (SELECT 1 FROM (v CROSS JOIN u) AS t WHERE s.t.g = 1) FROM t",
    "SELECT (SELECT 1 FROM u AS t, (SELECT t.g, s.t.v) x WHERE t.g = 1) FROM t",
    f"SELECT (SELECT 1 FROM u AS {_LONG}zzz) FROM {_LONG} WHERE s.{_LONG}.g = 1",
    # Joins hung on a parenthesised subquery or join, in any depth.
    "SELECT s.t.id, (SELECT count(*) FROM ((SELECT 1 a) q JOIN u AS t ON true) WHERE t.k = s.t.k) FROM s.t",
    "SELECT s.t.id, (SELECT count(*) FROM ((v JOIN v x ON true) JOIN u t ON true) WHERE t.k = s.t.k) FROM s.t",
    "SELECT (SELECT 1 FROM (v JOIN u AS t ON t.g = s.t.g) JOIN w ON true) FROM t",
    "SELECT (SELECT 1 FROM ((v CROSS JOIN u AS t)) WHERE t.g = s.t.g) FROM t",
    "SELECT s.t.id, (SELECT count(*) FROM (u AS t JOIN v ON v.g = t.g) WHERE t.k = s.t.k) FROM s.t",
    "SELECT s.t.id, (SELECT count(*) FROM generate_series(1, 5) AS t NATURAL JOIN (SELECT g AS t FROM v) q "
    "WHERE s.t.g > 0) FROM s.t",
    "SELECT s.t.id, (SELECT count(*) FROM generate_series(1, 5) AS t WHERE t.t < s.t.g) FROM s.t",
    # CTE names, referenced or not, and a bare word that could be the item's whole row.
    "WITH t AS (SELECT g FROM u) SELECT s.t.g FROM s.t",
    "SELECT (WITH t AS (SELECT g FROM u) SELECT count(t.*) FROM t WHERE s.t.g > 0) FROM t",
    "SELECT (SELECT count(t) FROM u AS t WHERE t.g = s.t.g) FROM t",
    # Another table of that name, written or resolved elsewhere.
    "SELECT (SELECT s2.t.g FROM s.t) FROM s2.t",
    "SELECT (SELECT s2.t.g FROM t) FROM s2.t",
    "SELECT s.t.g, s2.t.g FROM s.t, s2.t",
    "SELECT (SELECT s.p.g FROM p) FROM s.p",
    # Functions without an alias: named by the call, or not known from the AST.
    "SELECT (SELECT 1 FROM t(1)) FROM s.t WHERE s.t.g = 1",
    "SELECT (SELECT 1 FROM x.T(1)) FROM s.t WHERE s.t.g = 1",
    'SELECT (SELECT 1 FROM "t"(1) WITH ORDINALITY) FROM s.t WHERE s.t.g = 1',
    "SELECT (SELECT 1 FROM v CROSS JOIN LATERAL t(v.g)) FROM s.t WHERE s.t.g = 1",
    "SELECT (SELECT 1 FROM (t(1) CROSS JOIN v)) FROM s.t WHERE s.t.g = 1",
    "SELECT (SELECT 1 FROM generate_series(1, 2) WHERE s.generate_series.g > 0) FROM s.generate_series",
    "SELECT (SELECT 1 FROM unnest(ARRAY[1])) FROM s.unnest WHERE s.unnest.g = 1",
    'SELECT (SELECT 1 FROM user) FROM s."user" WHERE s."user".g = 1',
    "SELECT (SELECT 1 FROM trim(' a ')) FROM s.t WHERE s.t.g = 1",
    "SELECT (SELECT 1 FROM CAST(1 AS int)) FROM s.t WHERE s.t.g = 1",
    "SELECT (SELECT 1 FROM ROWS FROM (generate_series(1, 2))) FROM s.t WHERE s.t.g = 1",
]


@pytest.mark.parametrize("sql", _AMBIGUOUS)
def test_a_schema_qualified_column_beside_an_item_of_that_name_is_refused(sql: str) -> None:
    with pytest.raises(UnsupportedMaterializedViewError, match=_QUALIFIED_REFUSAL + ".*reference the alias"):
        qualify_pg_query(sql, {**_SOURCES, _LONG: "s"})


def test_a_unicode_escaped_alias_of_the_table_name_is_refused() -> None:
    sql = 'SELECT (SELECT 1 FROM u AS U&"\\0074" WHERE s.t.g = 1) FROM t'
    if _SQLGLOT_READS_UNICODE_IDENTIFIERS:
        with pytest.raises(UnsupportedMaterializedViewError, match=_QUALIFIED_REFUSAL + ".*reference the alias"):
            qualify_pg_query(sql, _SOURCES)
    else:  # The view text is refused before anything is bound.
        with pytest.raises(UnsupportedMaterializedViewError, match=_UNICODE_REFUSAL):
            parse_view_definitions(f"CREATE VIEW mv AS {sql}", dialect=Dialect.POSTGRES)


# The refusal names the table another item takes: an alias, a table, a function.
@pytest.mark.parametrize(
    "sql,name",
    [
        ("SELECT (SELECT 1 FROM u AS W WHERE s.w.g = 1) FROM w", "w"),
        ("SELECT (SELECT s2.u.g FROM s.u) FROM s2.u", "u"),
        ("SELECT (SELECT 1 FROM unnest(ARRAY[1])) FROM s.unnest WHERE s.unnest.g = 1", "unnest"),
    ],
)
def test_the_refusal_names_the_table_another_item_takes(sql: str, name: str) -> None:
    with pytest.raises(UnsupportedMaterializedViewError) as refusal:
        qualify_pg_query(sql, _SOURCES)
    assert f"is also named '{name}': maintenance code" in str(refusal.value)
    assert "{" not in str(refusal.value)


# Nothing but the table itself is named like it: only the schema is dropped.
_UNAMBIGUOUS = [
    (
        "SELECT s.t.g, (SELECT count(*) FROM u AS x WHERE x.g = s.t.g) FROM s.t",
        "SELECT t.g, (SELECT count(*) FROM <u> AS x WHERE x.g = t.g) FROM s.t",
    ),
    # Columns and column aliases of that name are not items.
    (
        "SELECT s.t.t, t, s.t.g AS t FROM t ORDER BY t",
        "SELECT t.t, t, t.g AS t FROM <t> ORDER BY t",
    ),
    (
        "SELECT s.t.g, (SELECT max(x.t) FROM u AS x(t)) FROM s.t",
        "SELECT t.g, (SELECT max(x.t) FROM <u> AS x(t)) FROM s.t",
    ),
    (
        'SELECT (SELECT count(*) FROM u AS "T" WHERE "T".g = s.t.g) FROM t',
        'SELECT (SELECT count(*) FROM <u> AS "T" WHERE "T".g = t.g) FROM <t>',
    ),
    # The same table twice.
    (
        "SELECT s.t.g FROM s.t WHERE EXISTS (SELECT 1 FROM t WHERE s.t.g = 1)",
        "SELECT t.g FROM s.t WHERE EXISTS (SELECT 1 FROM <t> WHERE t.g = 1)",
    ),
    (
        "SELECT count(s.t.*) FROM s.t, (SELECT g FROM u), (VALUES (1)), generate_series(1, 2), unnest(ARRAY[1])",
        "SELECT count(t.*) FROM s.t, (SELECT g FROM <u>), (VALUES (1)), generate_series(1, 2), unnest(ARRAY[1])",
    ),
    (
        "SELECT s.t.g FROM s.t, substr('a', 1), now(), x.f(1), \"T\"(1), current_user",
        "SELECT t.g FROM s.t, substr('a', 1), now(), x.f(1), \"T\"(1), current_user",
    ),
    ("SELECT db.s.t.g, db.s.t.* FROM t", "SELECT t.g, t.* FROM <t>"),
    # Without a schema-qualified column any name may repeat.
    (
        "SELECT (SELECT count(t) FROM u AS t, trim(' a ') WHERE t.g = 1) FROM t",
        "SELECT (SELECT count(t) FROM <u> AS t, trim(' a ') WHERE t.g = 1) FROM <t>",
    ),
]


@pytest.mark.parametrize("sql,expected", _UNAMBIGUOUS)
def test_a_schema_qualified_column_loses_only_its_schema(sql: str, expected: str) -> None:
    sources = {"t": "s", "u": "s"}
    want = expected
    for name in sources:
        want = want.replace(f"<{name}>", f'"s".{name}')
    assert qualify_pg_query(sql, sources) == want


@pytest.mark.parametrize("sources", [{"t": "s", "u": "s"}, {}])
@pytest.mark.parametrize(
    "sql,why",
    [
        ("SELECT (SELECT count(t) FROM u AS t WHERE t.g = s.t.g) AS c FROM t", _QUALIFIED_REFUSAL),
        # sqlglot cannot parse a join alias on USING: refused for that.
        ("SELECT s.t.g FROM t, u JOIN v USING (g) AS t", "could not be located"),
    ],
)
def test_a_refusal_of_a_schema_qualified_column_names_the_view(sql: str, why: str, sources: dict) -> None:
    from matview.logical_ir import ViewSpec

    view = ViewSpec(
        view_name="mv", raw_select_sql=sql, base_table="t", joins=[], referenced_tables=["t", "u"], select_items=[]
    )
    if not sources and why != _QUALIFIED_REFUSAL:
        assert qualify_pg_view_sources(view, sources) is view  # Nothing to bind, nothing rewritten.
        return
    with pytest.raises(UnsupportedMaterializedViewError, match=f"View 'mv': .*{why}"):
        qualify_pg_view_sources(view, sources)


# Every way an item of a subquery's FROM can be named like the outer table
# (``{o}`` is the outer relation's column, schema-qualified), plus items that are not.
_INNER = {
    "alias": "SELECT count(*) FROM {s}u AS t WHERE t.g = {o}",
    "bare_alias": "SELECT count(*) FROM {s}u t WHERE t.g = {o}",
    "quoted_alias": 'SELECT count(*) FROM {s}u AS "t" WHERE T.g = {o}',
    "folded_alias": "SELECT count(*) FROM {s}u AS T WHERE t.g = {o}",
    "unicode_alias": 'SELECT count(*) FROM {s}u AS U&"\\0074" WHERE t.g = {o}',
    "star": "SELECT count(t.*) FROM {s}u t WHERE t.g = {o} AND t.w > 0",
    "derived": "SELECT count(*) FROM (SELECT g, w FROM {s}u) AS t WHERE t.g = {o}",
    "lateral": "SELECT count(*) FROM {s}v, LATERAL (SELECT g FROM {s}u WHERE u.g = v.g) t WHERE t.g = {o}",
    "values": "SELECT count(*) FROM (VALUES (1), (2)) AS t(g) WHERE t.g = {o}",
    "function": "SELECT count(*) FROM generate_series(1, 2) AS t(g) WHERE t.g = {o}",
    "function_column": "SELECT count(*) FROM generate_series(1, 5) AS t WHERE t.t < {o}",
    "natural": "SELECT count(*) FROM generate_series(1, 5) AS t NATURAL JOIN (SELECT g AS t FROM {s}v) q WHERE {o} > 0",
    "unnest": "SELECT count(*) FROM unnest(ARRAY[1, 2, 2]) t(g) WHERE t.g = {o}",
    "cte": "WITH t AS (SELECT g FROM {s}u) SELECT count(*) FROM t WHERE t.g = {o}",
    "joined": "SELECT count(*) FROM {s}v JOIN {s}u AS t ON t.g = v.g WHERE t.g = {o}",
    "in_on": "SELECT count(*) FROM {s}u AS t JOIN {s}v ON v.g = {o} AND t.g = v.g",
    "join_alias": "SELECT count(*) FROM ({s}u CROSS JOIN (SELECT 1 AS one) q) AS t WHERE t.g = {o}",
    "subquery_join": "SELECT count(*) FROM ((SELECT 1 AS a) q JOIN {s}u AS t ON true) WHERE t.g = {o}",
    "double_paren": "SELECT count(*) FROM (({s}v JOIN {s}v x ON true) JOIN {s}u t ON true) WHERE t.g = {o}",
    "paren_join": "SELECT count(*) FROM ({s}u AS t JOIN {s}v ON v.g = t.g) WHERE t.g = {o}",
    "nested": "SELECT count(*) FROM {s}v WHERE v.g = 9 OR EXISTS (SELECT 1 FROM {s}u t WHERE t.g = {o})",
    "two_deep": "SELECT count(*) FROM {s}u t WHERE EXISTS (SELECT 1 FROM {s}v AS t WHERE t.g = {o}) AND t.g > 0",
    "sibling": "SELECT count(*) FROM {s}u AS t, (SELECT {o} AS og) x WHERE t.g = x.og",
    "union": "SELECT count(*) FROM (SELECT g FROM {s}u t WHERE t.g = {o} UNION ALL SELECT g FROM {s}v t WHERE t.g = {o}) y",
    "no_shadow": "SELECT count(*) FROM {s}u AS x WHERE x.g = {o}",
    "column_named": "SELECT count(x.t) FROM (SELECT g AS t FROM {s}u) x WHERE x.t = {o}",
    "other_case": 'SELECT count(*) FROM {s}u AS "T" WHERE "T".g = {o}',
    "self": "SELECT count(*) FROM {s}t WHERE {o} = 1",
    "unaliased": "SELECT count(*) FROM {s}u WHERE u.g = {o}",
    "functions": "SELECT count(*) FROM generate_series(1, 2) CROSS JOIN unnest(ARRAY[1, 2]) WHERE {o} > 0",
}
_NOT_NAMED_T = ("no_shadow", "column_named", "other_case", "self", "unaliased", "functions")
_QUALIFIED = {
    "plain": "mv_env.t.g",
    "quoted": '"mv_env"."t".g',
    "folded": "MV_ENV.T.G",
    "catalog": "{db}.mv_env.t.g",
}
# ``{t}`` is the outer table's declaration, ``{a}`` the name its columns are written with.
_OUTER = {
    "select": "SELECT {a}.id, ({q}) AS c FROM {t}",
    "exists": "SELECT {a}.id, {a}.g FROM {t} WHERE EXISTS ({q} HAVING count(*) > 0)",
    "not_exists": "SELECT {a}.id, {a}.g FROM {t} WHERE NOT EXISTS ({q} HAVING count(*) > 0)",
    "grouped": "SELECT {a}.g, SUM({a}.v) AS s, COUNT(*) AS c FROM {t} WHERE {a}.v >= ({q}) GROUP BY {a}.g",
}


def _shadow_cases(db: str) -> List[tuple]:
    """``(case, inner shape, as written, remedied)``: every inner shape under one
    outer shape and spelling (both rotated), and every outer shape, each with
    another spelling, around the plain alias. ``remedied`` follows the refusal's
    advice: the outer table has an alias and the column is written with it. The
    text holds ``{s}`` where a table may be schema-qualified."""
    picks = []
    for i, inner in enumerate(_INNER):
        picks.append((list(_OUTER)[i % len(_OUTER)], inner, list(_QUALIFIED)[i % len(_QUALIFIED)]))
    picks += [(o, "alias", q) for o, q in zip(_OUTER, reversed(_QUALIFIED))]
    cases = []
    for outer, inner, spelled in dict.fromkeys(picks):
        column = _QUALIFIED[spelled].format(db=db)
        written = _OUTER[outer].format(q=_INNER[inner].format(o=column, s="{s}"), t="{s}t", a="t")
        remedied = _OUTER[outer].format(q=_INNER[inner].format(o="t_src.g", s="{s}"), t="{s}t AS t_src", a="t_src")
        cases.append((f"{outer}-{inner}-{spelled}", inner, written, remedied))
    return cases


def _shadow_tables(env: _Pg) -> None:
    _tables(env)
    _run(
        env.admin,
        "CREATE TABLE mv_env.v (id int PRIMARY KEY, g int NOT NULL);"
        "INSERT INTO mv_env.t VALUES (101, 1, 3, 'a'), (102, 2, 1, 'b'), (103, 7, 2, 'c');"
        "INSERT INTO mv_env.u VALUES (101, 1, 1); INSERT INTO mv_env.v VALUES (1, 1), (2, 9)",
    )


def _write_and_compare(env: _Pg, registered: List[tuple]) -> None:
    """Every ``(case, materialized view, live query)`` agrees after population and
    after each write (all of them are maintained by the same writes)."""

    def check(stage: str) -> None:
        wrong = []
        for case, mv, live in registered:
            got, want = _run(env.admin, f"SELECT * FROM {mv}"), _run(env.admin, live)
            if _bag(got) != _bag(want):
                wrong.append((case, live, got, want))
        assert not wrong, f"{stage}: {len(wrong)} diverge: {wrong[:4]}"

    check("populated")
    writer = env.connect(autocommit=True, path="mv_env")
    for stmt in (
        "INSERT INTO mv_env.u VALUES (1, 7, 2), (2, 2, 3)",
        "INSERT INTO mv_env.t VALUES (1, 1, 5, 'a'), (2, 9, 9, 'b')",
        "UPDATE mv_env.t SET g = 2 WHERE id = 101",
        "UPDATE mv_env.u SET g = 9 WHERE id = 101",
        "INSERT INTO mv_env.v VALUES (3, 2), (4, 7)",
        "INSERT INTO mv_env.u VALUES (2, 1, 4) ON CONFLICT (id) DO UPDATE SET g = 1",
        "DELETE FROM mv_env.u WHERE id = 1",
        "DELETE FROM mv_env.t WHERE id = 102",
        "DELETE FROM mv_env.v WHERE g = 1",
    ):
        _run(writer, stmt)
        check(stmt)


def _try_register(env: _Pg, conn: Any, name: str, sql: str) -> str:
    """The refusal's text, or "" when the view was registered."""
    try:
        env.register(conn, name, sql)
        conn.commit()
        return ""
    except UnsupportedMaterializedViewError as exc:
        conn.rollback()
        return str(exc)


@needs_pg
def test_pg_schema_qualified_columns_are_refused_or_match_the_view(pg: _Pg) -> None:
    """Every shape of the table above: refused when an item is named like the
    table, else maintained; and as the refusal advises, maintained."""
    _shadow_tables(pg)
    conn = pg.connect(path="mv_env")
    db = str(_run(pg.admin, "SELECT current_database()")[0][0])
    registered, remedied_refused = [], []
    for n, (case, inner, written, remedied) in enumerate(_shadow_cases(db)):
        _run(conn, written.format(s=""))  # the case must be a valid view
        conn.commit()
        refusal = _try_register(pg, conn, f"sh{n}", written.format(s=""))
        if inner == "unicode_alias" and not _SQLGLOT_READS_UNICODE_IDENTIFIERS:
            assert _UNICODE_REFUSAL in refusal, (case, refusal)  # The remedied text has it too.
            continue
        if inner in _NOT_NAMED_T:
            assert not refusal, (case, refusal)
            registered.append((case, f"mv_env.sh{n}", written.format(s="mv_env.")))
            continue
        assert _QUALIFIED_REFUSAL in refusal, (case, refusal)
        refusal = _try_register(pg, conn, f"fix{n}", remedied.format(s=""))
        if refusal:
            assert _QUALIFIED_REFUSAL not in refusal, (case, refusal)
            remedied_refused.append((case, refusal))
        else:
            registered.append((f"remedied {case}", f"mv_env.fix{n}", remedied.format(s="mv_env.")))
    # A few shapes are refused for reasons of their own even without the column.
    assert len(remedied_refused) <= 3, remedied_refused
    _write_and_compare(pg, registered)


# --- U&"..." identifiers -----------------------------------------------------

# As written, and with each identifier written as an ordinary quoted one.
_UNICODE_VIEWS = [
    ('SELECT id, U&"\\0067" AS x FROM t', 'SELECT id, "g" AS x FROM t'),
    ('SELECT id, v + u&"\\0067" AS x FROM t', 'SELECT id, v + "g" AS x FROM t'),
    ('SELECT id FROM t WHERE (U&"\\0067")::int = 1', 'SELECT id FROM t WHERE ("g")::int = 1'),
    ('SELECT t.id, U&"\\0074".g AS x FROM t', 'SELECT t.id, "t".g AS x FROM t'),
    ('SELECT DISTINCT U&"d\\0067" AS x FROM t', 'SELECT DISTINCT "dg" AS x FROM t'),
    ('SELECT id, U&"\\0067" FROM t', 'SELECT id, "g" FROM t'),
]


def _refusal_of(parse: Any) -> str:
    try:
        parse()
    except UnsupportedMaterializedViewError as exc:
        return str(exc)
    return ""


@pytest.mark.parametrize("tokenizer", ["installed", "without U& support"])
@pytest.mark.parametrize(
    # UESCAPE is not maintained by any sqlglot yet (TODO.md), so it is not among the native cases.
    "view", [written for written, _plain in _UNICODE_VIEWS] + ['SELECT U&"d!0067" UESCAPE \'!\' AS x FROM t']
)
def test_pg_unicode_identifiers_are_read_or_refused(view: str, tokenizer: str, monkeypatch: Any) -> None:
    """A sqlglot that reads ``U&"x"`` as ``u & "x"`` would maintain another
    query: refused, naming what was written and how to write it instead."""
    reads = _SQLGLOT_READS_UNICODE_IDENTIFIERS
    if tokenizer == "without U& support":
        # sqlglot's generic tokenizer keeps U, & and the identifier apart in every version.
        monkeypatch.setattr(
            sqlglot, "tokenize", lambda sql, read=None, **_: sqlglot.tokens.Tokenizer(dialect=read).tokenize(sql)
        )
        reads = False
    refusals = [
        _refusal_of(lambda: parse_view_definitions(f"CREATE VIEW mv AS {view}", dialect=Dialect.POSTGRES)),
        _refusal_of(
            lambda: parse_view_definitions(
                "CREATE VIEW mv AS SELECT id FROM t", indexes=['U&"\\0069d"'], dialect=Dialect.POSTGRES
            )
        ),
        _refusal_of(
            lambda: parse_table_schema(
                'CREATE TABLE t (id int, g int, h int GENERATED ALWAYS AS (U&"\\0067") STORED)',
                dialect=Dialect.POSTGRES,
            )
        ),
    ]
    if reads:
        assert not any(_UNICODE_REFUSAL in r for r in refusals), refusals
    else:
        for refusal in refusals:
            assert _UNICODE_REFUSAL in refusal and "ordinary quoted identifier" in refusal, refusals


@pytest.mark.parametrize(
    "view,dialect",
    [
        # Spaced, it is a bitwise AND in every engine; MySQL has no U& identifiers.
        ('SELECT u & "g" AS x, u& "g" AS y, u &"g" AS z FROM t', Dialect.POSTGRES),
        ('SELECT u&"g" AS x FROM t', Dialect.MYSQL),
        ('SELECT u&"g" AS x FROM t', Dialect.SQLITE),
        # In a literal or a comment, and U&'...' literals (sqlglot reads those).
        ("""SELECT 'U&"g"' AS x, U&'d\\0061t' AS y /* U&"g" */ FROM t -- U&"g\"""", Dialect.POSTGRES),
    ],
)
def test_text_that_is_no_unicode_identifier_is_not_refused_as_one(view: str, dialect: Dialect) -> None:
    assert parse_view_definitions(f"CREATE VIEW mv AS {view}", dialect=dialect)


@needs_pg
def test_pg_unicode_identifier_views_are_refused_or_match_the_view(pg: _Pg) -> None:
    """Tables that also have the columns a misreading would name (``u``,
    ``"\\0067"``, ``"\\0074"``): what is registered matches the live view, and
    so does the view written as the refusal advises."""
    _run(
        pg.admin,
        'CREATE TABLE mv_env.t (id int PRIMARY KEY, g int NOT NULL, dg int NOT NULL DEFAULT 4, '
        'u int NOT NULL DEFAULT 3, "\\0067" int NOT NULL DEFAULT 5, "\\0074" int DEFAULT 1, '
        '"d!0067" int DEFAULT 2, v int NOT NULL DEFAULT 0);'
        "INSERT INTO mv_env.t (id, g, v) VALUES (1, 1, 5), (2, 2, 9)",
    )
    conn = pg.connect(path="mv_env")
    registered = []
    for n, (written, plain) in enumerate(_UNICODE_VIEWS):
        _run(conn, written)  # a valid view
        conn.commit()
        refusal = _try_register(pg, conn, f"uni{n}", written)
        if _SQLGLOT_READS_UNICODE_IDENTIFIERS:
            assert not refusal, (written, refusal)
            registered.append((f"uni{n}", written))
            continue
        assert _UNICODE_REFUSAL in refusal, (written, refusal)
        remedy_refusal = _try_register(pg, conn, f"plain{n}", plain)
        assert not remedy_refusal, (plain, remedy_refusal)
        registered.append((f"plain{n}", written))

    def check(stage: str) -> None:
        for name, live in registered:
            got = _run(pg.admin, f"SELECT * FROM mv_env.{name}")
            want = _run(conn, live)
            conn.commit()
            assert _bag(got) == _bag(want), f"{stage}: {live}: materialized {got} != live {want}"

    check("populated")
    for stmt in (
        "INSERT INTO t (id, g, v) VALUES (3, 1, 4)",
        "UPDATE t SET g = g + 10 WHERE id = 1",
        "UPDATE t SET dg = 8, g = 1 WHERE id = 2",
        "UPDATE t SET v = 20 WHERE id = 3",
        "DELETE FROM t WHERE id = 2",
    ):
        _run(conn, stmt)
        conn.commit()
        check(stmt)


_REVIEW_REPROS = [
    "SELECT count(*) FROM ((SELECT 1 a) q JOIN u AS t ON true) WHERE t.k = mv_env.t.k",
    "SELECT count(*) FROM ((v JOIN v x ON true) JOIN u t ON true) WHERE t.k = mv_env.t.k",
    "SELECT count(*) FROM generate_series(1, 5) AS t NATURAL JOIN (SELECT k AS t FROM v) q WHERE mv_env.t.k > 0",
    "SELECT count(*) FROM generate_series(1, 5) AS t WHERE t.t < mv_env.t.k",
    "SELECT count(*) FROM (u AS t JOIN v ON v.k = t.k) WHERE t.k = mv_env.t.k",
    "WITH t AS (SELECT k FROM u) SELECT count(*) FROM t WHERE t.k = mv_env.t.k",
]


@needs_pg
def test_pg_review_repros_are_refused(pg: _Pg) -> None:
    _run(pg.admin, ";".join(f"CREATE TABLE mv_env.{n} (id int PRIMARY KEY, k int NOT NULL)" for n in "tuv"))
    conn = pg.connect(path="mv_env")
    views = [f"SELECT mv_env.t.id, ({inner}) AS c FROM mv_env.t" for inner in _REVIEW_REPROS]
    # A top-level CTE named like the table of a schema-qualified column.
    views.append(
        "WITH t AS (SELECT k FROM u) SELECT mv_env.t.id, (SELECT count(*) FROM t WHERE t.k = mv_env.t.k) AS c "
        "FROM mv_env.t"
    )
    for n, sql in enumerate(views):
        _run(conn, sql)
        conn.commit()
        refusal = _try_register(pg, conn, f"r{n}", sql)
        assert _QUALIFIED_REFUSAL in refusal, (sql, refusal)
    # A join alias on USING is valid PostgreSQL that sqlglot cannot parse; refused explicitly with a remedy.
    sql = "SELECT t.id, (SELECT count(*) FROM u JOIN v USING (k) AS j WHERE j.k = t.k) AS c FROM t"
    _run(conn, sql)
    conn.commit()
    with pytest.raises(UnsupportedMaterializedViewError, match="Remedy"):
        pg.register(conn, "r_using", sql)
    conn.rollback()
    # Nothing of a refused view is left behind.
    for name in [f"r{n}" for n in range(len(views))] + ["r_using"]:
        assert _run(pg.admin, f"SELECT to_regclass('mv_env.{name}')") == [(None,)]


class _Nesting:
    """A random scalar subquery over nested ``FROM`` items, correlated to the
    outer table through a schema-qualified column. With ``collide``, exactly the
    chosen items take the outer table's name; otherwise nothing does."""

    def __init__(self, seed: int) -> None:
        self.r = random.Random(seed)
        self.collide = self.r.random() < 0.6
        self.named_t = False
        self.serial = 0
        self.productions: Counter = Counter()

    def name(self) -> str:
        """A fresh item name, sometimes the outer table's."""
        if self.collide and not self.named_t and self.r.random() < 0.5:
            self.named_t = True
            return self.r.choice(["t", "T", '"t"'])
        self.serial += 1
        return f"x{self.serial}"

    def item(self, depth: int) -> tuple:
        """``(text, [name of each visible item])``; every item has a column ``g``."""
        kinds = ["table", "alias", "function", "values"]
        if depth > 0:
            kinds += ["derived", "join", "join", "paren", "join_alias", "lateral"]
        kind = self.r.choice(kinds)
        self.productions[kind] += 1
        if kind == "table":
            base = self.r.choice(["u", "v"])
            self.serial += 1
            return (f"{{s}}{base}", [base]) if self.serial == 1 else self.aliased(f"{{s}}{base}")
        if kind == "alias":
            return self.aliased("{s}" + self.r.choice(["u", "v", "t"]))
        if kind == "function":
            n = self.name()
            return f"generate_series(1, 3) AS {n}(g)", [n]
        if kind == "values":
            n = self.name()
            return f"(VALUES (1), (2), (7)) AS {n}(g)", [n]
        if kind == "derived":
            n = self.name()
            return f"(SELECT {self.r.choice(['1', '2'])} + 0 AS one, q.g FROM ({self.select(depth - 1, 'g')}) q) AS {n}", [n]
        if kind == "join_alias":
            n = self.name()
            inner, _ = self.item(depth - 1)
            self.serial += 1
            return f"({inner} CROSS JOIN (SELECT 5 AS g5) j{self.serial}) AS {n}", [n]
        left, a = self.item(depth - 1)
        if kind == "lateral":
            n = self.name()
            return f"{left} CROSS JOIN LATERAL (SELECT {a[0]}.g AS g) AS {n}", a + [n]
        right, b = self.item(depth - 1)
        join = self.r.choice(["JOIN", "LEFT JOIN"])
        on = f"{a[0]}.g = {b[0]}.g" if self.r.random() < 0.7 else "{o} > 0"
        if " JOIN " in right:
            right = f"({right})"
        text = f"{left} {join} {right} ON {on}"
        if kind == "paren":
            text = f"({text})"
        return text, a + b

    def aliased(self, table: str) -> tuple:
        n = self.name()
        return f"{table} {self.r.choice(['AS ', ''])}{n}", [n]

    def select(self, depth: int, column: str = "") -> str:
        text, names = self.item(depth)
        pick = self.r.choice(names)
        where = self.r.choice([f"{pick}.g = {{o}}", f"{pick}.g <> {{o}}", f"{pick}.g > 1", "{o} > 0"])
        if depth > 0 and self.r.random() < 0.25:
            self.productions["exists"] += 1
            where += f" AND EXISTS ({self.select(depth - 1)})"
        what = f"{pick}.g AS g" if column else "1"
        return f"SELECT {what} FROM {text} WHERE {where}"

    def view(self) -> tuple:
        """``(sql with {s}, whether an item is named like the outer table)``."""
        text, names = self.item(2)
        pick = self.r.choice(names)
        where = f"{pick}.g = {{o}}"
        if self.r.random() < 0.4:
            where += f" AND EXISTS ({self.select(1)})"
        inner = f"SELECT count(*) FROM {text} WHERE {where}"
        if self.r.random() < 0.2:
            self.productions["cte"] += 1
            inner = f"WITH {self.name()} AS (SELECT g FROM {{s}}v) {inner}"
        sql = f"SELECT t.id, ({inner}) AS c FROM {{s}}t"
        return sql.replace("{o}", "mv_env.t.g"), self.named_t


_NESTING_PRODUCTIONS = {"table", "alias", "function", "values", "derived", "join", "paren", "join_alias", "lateral", "exists", "cte"}


def test_random_nestings_are_refused_exactly_when_an_item_takes_the_table_name() -> None:
    seen: Counter = Counter()
    named = 0
    for seed in range(600):
        gen = _Nesting(seed)
        sql, takes_name = gen.view()
        seen.update(gen.productions)
        named += takes_name
        try:
            qualify_pg_query(sql.format(s=""), {"t": "mv_env", "u": "mv_env", "v": "mv_env"})
            refused = ""
        except UnsupportedMaterializedViewError as exc:
            refused = str(exc)
        assert (_QUALIFIED_REFUSAL in refused) == takes_name and bool(refused) == takes_name, (seed, sql, refused)
    assert set(seen) == _NESTING_PRODUCTIONS and 150 < named < 450, (seen, named)


@needs_pg
def test_pg_random_nestings_are_refused_or_match_the_view(pg: _Pg) -> None:
    """The same grammar (depth 2; seeds from 0) against PostgreSQL: the first 60
    seeds whose query it accepts. Those in which an item takes the table's name
    must be refused; the others are compared with the live query."""
    _shadow_tables(pg)
    conn = pg.connect(path="mv_env")
    registered, refused, named, valid, seed = [], [], 0, 0, -1
    while valid < 60:
        seed += 1
        assert seed < 600
        gen = _Nesting(seed)
        sql, takes_name = gen.view()
        try:
            _run(conn, sql.format(s=""))
        except Exception:  # not a valid view (a name repeated in one FROM, ...)
            conn.rollback()
            continue
        conn.commit()
        valid += 1
        refusal = _try_register(pg, conn, f"n{seed}", sql.format(s=""))
        if takes_name:
            assert _QUALIFIED_REFUSAL in refusal, (seed, sql, refusal)
            named += 1
        elif refusal:
            assert _QUALIFIED_REFUSAL not in refusal, (seed, sql, refusal)
            refused.append((seed, refusal))
        else:
            registered.append((seed, f"mv_env.n{seed}", sql.format(s="mv_env.")))
    assert named >= 20 and len(registered) >= 20 and len(refused) <= 3, (named, len(registered), refused[:3])
    _write_and_compare(pg, registered)


# --- MySQL / MariaDB -------------------------------------------------------------

MY_SHAPES = {
    "agg": "SELECT g, SUM(v) AS s, COUNT(*) AS c FROM {s}t GROUP BY g",
    "join": "SELECT t.g, SUM(t.v) AS s, COUNT(*) AS c FROM {s}t AS t JOIN {s}u AS u ON t.g = u.g GROUP BY t.g",
    "minmax": "SELECT g, MIN(v) AS lo, MAX(v) AS hi FROM {s}t GROUP BY g",
    "minjoin": "SELECT t.g, MIN(t.v) AS lo, MAX(u.w) AS hi FROM {s}t AS t JOIN {s}u AS u ON t.g = u.g GROUP BY t.g",
    "left": "SELECT t.id, u.w FROM {s}t AS t LEFT JOIN {s}u AS u ON t.g = u.g",
    "sub": "SELECT id, v FROM {s}t WHERE g IN (SELECT g FROM {s}u WHERE w > 7)",
    "exists": "SELECT g, COUNT(*) AS c FROM {s}t AS t WHERE EXISTS (SELECT 1 FROM {s}u AS u WHERE u.g = t.g) GROUP BY g",
    "union": "SELECT g FROM {s}t UNION SELECT g FROM {s}u",
    "full": "SELECT t.id, u.w FROM {s}t AS t, {s}u AS u WHERE t.g = u.g ORDER BY t.id, u.w LIMIT 100",
}


class _My:
    DB = "mv_env_db"

    def __init__(self) -> None:
        assert MY_DSN is not None
        self.conns: List[Any] = []
        self.admin = self.connect(None, autocommit=True)
        _run(self.admin, f"DROP DATABASE IF EXISTS {self.DB}")
        _run(self.admin, f"DROP DATABASE IF EXISTS {self.DB}2")
        _run(self.admin, f"CREATE DATABASE {self.DB}")
        _run(self.admin, f"USE {self.DB}")
        _run(self.admin, "CREATE TABLE t (id int PRIMARY KEY, g int NOT NULL, v int NOT NULL, KEY (g))")
        _run(self.admin, "CREATE TABLE u (id int PRIMARY KEY, g int NOT NULL, w int NOT NULL, KEY (g))")

    def connect(self, db: str | None = DB, autocommit: bool = False) -> Any:
        import pymysql

        assert MY_DSN is not None
        parts = urlsplit(MY_DSN)
        conn = pymysql.connect(
            host=parts.hostname,
            port=parts.port or 3306,
            user=unquote(parts.username or "root"),
            password=unquote(parts.password or ""),
            database=db,
            autocommit=autocommit,
        )
        self.conns.append(conn)
        return conn

    def manager(self, conn: Any) -> MaterializedViewManager:
        return MaterializedViewManager(conn, dialect=Dialect.MYSQL, accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"])

    def register(self, conn: Any, name: str, body: str) -> Any:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return self.manager(conn).register_view(f"CREATE VIEW {name} AS {body}")

    @property
    def mariadb(self) -> bool:
        return "mariadb" in str(_run(self.admin, "SELECT VERSION()")[0][0]).lower()

    def require_temporary_detection(self) -> None:
        version = str(_run(self.admin, "SELECT VERSION()")[0][0])
        if self.mariadb and tuple(int(x) for x in version.split("-")[0].split(".")[:2]) < (11, 2):
            pytest.skip("MariaDB before 11.2 cannot see temporary tables: documented limitation (GUIDE.md)")

    def views(self) -> List[str]:
        return sorted(
            r[0]
            for r in _run(
                self.admin, f"SELECT TABLE_NAME FROM information_schema.VIEWS WHERE TABLE_SCHEMA = '{self.DB}'"
            )
        )

    def close(self) -> None:
        for conn in self.conns[1:]:
            conn.close()
        _run(self.admin, f"DROP DATABASE IF EXISTS {self.DB}")
        _run(self.admin, f"DROP DATABASE IF EXISTS {self.DB}2")
        self.admin.close()


@pytest.fixture
def my() -> Iterator[_My]:
    env = _My()
    try:
        yield env
    finally:
        env.close()


def _my_mutate(conn: Any, base: int = 0, db: str = _My.DB) -> None:
    t, u = f"{db}.t", f"{db}.u"
    for stmt in (
        f"INSERT INTO {u} VALUES ({base + 1}, 1, 7), ({base + 2}, 2, 8)",
        f"INSERT INTO {t} VALUES ({base + 1}, 1, 5), ({base + 2}, 1, 9), ({base + 3}, 2, 4)",
        f"UPDATE {t} SET v = v + 1, g = 2 WHERE id = {base + 2}",
        f"UPDATE {u} SET w = w + 1 WHERE id = {base + 1}",
        f"DELETE FROM {t} WHERE id = {base + 1}",
        f"INSERT INTO {t} VALUES ({base + 3}, 2, 1) ON DUPLICATE KEY UPDATE v = 11",
        f"DELETE FROM {u} WHERE id = {base + 2}",
    ):
        _run(conn, stmt)


def _refused_as_shadowed(conn: Any, statement: str) -> bool:
    """Run ``statement``; True when a trigger's temporary-shadow check failed it
    (MySQL error 1137, MariaDB the trigger's own message)."""
    import pymysql

    try:
        _run(conn, statement)
    except pymysql.err.MySQLError as exc:
        code, message = exc.args[0], str(exc.args[1])
        assert code == 1137 or (code == 1644 and "TEMPORARY table hides" in message), exc
        return True
    return False


# Table names and the sql_mode of the registering session (triggers keep it):
# the check must name the same table however backslashes and quotes are read.
_MY_NAMES = ["back\\slash", "trailing\\", "two\\\\slashes", "a\\'b", "a'b", 'a"b', "a`b", "pct%_x", "sp ace", "caf\u00e9"]


def _my_quote(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


@pytest.mark.parametrize("name", _MY_NAMES)
def test_mariadb_shadow_check_literals_do_not_depend_on_sql_mode(name: str) -> None:
    ddl = "CREATE TRIGGER x BEFORE INSERT ON u FOR EACH ROW BEGIN SELECT 1 FROM " + _my_quote(name) + "; END"
    (guarded,) = guard_mysql_temporary_tables([ddl], [name], mariadb=True)
    check = guarded[: guarded.index("END IF;")]
    # Only backslash is read differently by the modes: none reaches a literal.
    assert "\\" not in check


@needs_my
@pytest.mark.parametrize("mode", ["", "NO_BACKSLASH_ESCAPES", "ANSI_QUOTES", "NO_BACKSLASH_ESCAPES,ANSI_QUOTES"])
def test_mysql_temp_shadow_check_for_any_name_and_sql_mode(my: _My, mode: str) -> None:
    my.require_temporary_detection()
    conn = my.connect()
    _run(conn, f"SET SESSION sql_mode = '{mode}'")
    registered = []
    for n, name in enumerate(_MY_NAMES):
        source = _my_quote(name)
        _run(my.admin, f"CREATE TABLE {source} (id int PRIMARY KEY, g int NOT NULL, v int NOT NULL, KEY (g))")
        body = f"SELECT s.g, SUM(u.w) AS s, COUNT(*) AS c FROM {source} AS s JOIN u ON s.g = u.g GROUP BY s.g"
        try:
            my.register(conn, f"v_n{n}", body)
        except UnsupportedMaterializedViewError:
            conn.rollback()
            continue
        conn.commit()
        registered.append((f"v_n{n}", source, body))
    assert len(registered) >= len(_MY_NAMES) - 2, [r[1] for r in registered]
    writer = my.connect(autocommit=True)
    _run(writer, "INSERT INTO u VALUES (1, 1, 7), (2, 2, 8)")
    for _view, source, _body in registered:
        _run(writer, f"INSERT INTO {source} VALUES (1, 1, 5), (2, 2, 6)")
    for view, _source, body in registered:
        _assert_live(my.admin, view, body)
    for n, (view, source, body) in enumerate(registered):
        shadowing = my.connect(autocommit=True)
        _run(shadowing, f"CREATE TEMPORARY TABLE {source} (id int PRIMARY KEY, g int, v int)")
        assert _refused_as_shadowed(shadowing, f"INSERT INTO u VALUES ({100 + n}, 1, 100)"), (mode, source)
        shadowing.close()
        my.conns.remove(shadowing)
        _assert_live(my.admin, view, body)


@needs_my
@pytest.mark.parametrize("shape", sorted(MY_SHAPES))
def test_mysql_writer_temp_tables_do_not_replace_sources(my: _My, shape: str) -> None:
    """A write that would be maintained from the writer's temporary table fails
    and changes nothing; any other write is maintained from the base tables."""
    my.require_temporary_detection()
    conn = my.connect()
    body = MY_SHAPES[shape]
    live = body.format(s="")
    my.register(conn, "v_s", live)
    conn.commit()
    two_sources = "{s}u" in body
    for written, shadowed in (("t", "u"), ("u", "t")):
        writer = my.connect(autocommit=True)
        # An ETL session staging into a temporary table named like the other source.
        _run(writer, f"CREATE TEMPORARY TABLE {shadowed} (id int PRIMARY KEY, g int, v int, w int)")
        _run(writer, f"INSERT INTO {shadowed} VALUES (999, 1, 1000, 1000), (998, 2, 1000, 1000)")
        if written == "t":
            statements = [
                f"INSERT INTO {my.DB}.t VALUES (1, 1, 5), (2, 2, 6), (3, 1, 2)",
                f"UPDATE {my.DB}.t SET v = v + 1 WHERE id = 2",
                f"DELETE FROM {my.DB}.t WHERE id = 3",
            ]
        else:
            statements = [
                f"INSERT INTO {my.DB}.u VALUES (101, 1, 9), (102, 2, 12), (103, 1, 3)",
                f"UPDATE {my.DB}.u SET w = w + 1 WHERE id = 102",
                f"DELETE FROM {my.DB}.u WHERE id = 103",
            ]
        refused = [_refused_as_shadowed(writer, statement) for statement in statements]
        if shape == "join":
            assert refused[0], "the join trigger reads the shadowed table"
        _assert_live(my.admin, "v_s", live)
        # Without the temporary table the same session writes normally.
        _run(writer, f"DROP TEMPORARY TABLE {shadowed}")
        if refused[0]:
            for statement in statements:
                _run(writer, statement)
            _assert_live(my.admin, "v_s", live)
        writer.close()
        my.conns.remove(writer)
        if not two_sources:
            break
    _my_mutate(my.admin, base=200)
    _assert_live(my.admin, "v_s", live)


@needs_my
def test_mysql_writer_temp_table_in_another_database_is_harmless(my: _My) -> None:
    conn = my.connect()
    live = MY_SHAPES["join"].format(s="")
    my.register(conn, "v_s", live)
    conn.commit()
    _run(my.admin, f"CREATE DATABASE {my.DB}2")
    writer = my.connect(f"{my.DB}2", autocommit=True)
    _run(writer, "CREATE TEMPORARY TABLE u (x int)")
    assert not _refused_as_shadowed(writer, f"INSERT INTO {my.DB}.t VALUES (1, 1, 5)")
    _assert_live(my.admin, "v_s", live)


@needs_my
def test_mysql_writer_temp_table_over_a_matview_table_fails_the_write(my: _My) -> None:
    my.require_temporary_detection()
    conn = my.connect()
    live = MY_SHAPES["agg"].format(s="")
    plan = my.register(conn, "v_s", live)
    conn.commit()
    store = str(plan.backing_table_name).strip("`")
    writer = my.connect(autocommit=True)
    _run(writer, f"CREATE TEMPORARY TABLE `{store}` (x int)")
    assert _refused_as_shadowed(writer, f"INSERT INTO {my.DB}.t VALUES (1, 1, 5)")
    assert list(_run(my.admin, "SELECT COUNT(*) FROM t")) == [(0,)]
    _assert_live(my.admin, "v_s", live)


@needs_my
def test_mysql_manager_session_temp_table_over_a_source_is_refused(my: _My) -> None:
    conn = my.connect()
    _run(conn, "CREATE TEMPORARY TABLE u (id int PRIMARY KEY, g int, w int)")
    conn.commit()
    with pytest.raises(UnsupportedMaterializedViewError, match="(?i)temporary"):
        my.register(conn, "v_s", MY_SHAPES["join"].format(s=""))
    conn.rollback()
    assert my.views() == []
    _run(conn, "DROP TEMPORARY TABLE u")
    conn.commit()
    my.register(conn, "v_s", MY_SHAPES["join"].format(s=""))
    conn.commit()
    manager = my.manager(my.connect())
    manager.conn.cursor().execute("CREATE TEMPORARY TABLE u (id int PRIMARY KEY, g int, w int)")
    manager.conn.commit()
    with pytest.raises(UnsupportedMaterializedViewError, match="(?i)temporary"):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            manager.repair_view("v_s")


@needs_my
def test_mysql_source_in_another_database_is_refused(my: _My) -> None:
    _run(my.admin, f"CREATE DATABASE {my.DB}2")
    _run(my.admin, f"CREATE TABLE {my.DB}2.t (id int PRIMARY KEY, g int NOT NULL, v int NOT NULL)")
    conn = my.connect()
    with pytest.raises(UnsupportedMaterializedViewError, match="database"):
        my.register(conn, "v_q", f"SELECT g, SUM(v) AS s FROM {my.DB}2.t GROUP BY g")
    conn.rollback()
    assert my.views() == []
    # Qualifying a source with the connected database is the same relation.
    body = f"SELECT g, SUM(v) AS s FROM {my.DB}.t GROUP BY g"
    my.register(conn, "v_ok", body)
    conn.commit()
    _my_mutate(my.admin)
    _assert_live(my.admin, "v_ok", body)


@needs_my
def test_mysql_unrelated_table_named_like_a_word_of_the_trigger_is_not_checked(my: _My) -> None:
    """Only tables the view reads are checked: dropping a table named like a
    column (status, v, end) later does not break writes."""
    _run(my.admin, "CREATE TABLE src (id int PRIMARY KEY, g int NOT NULL, v int NOT NULL, status int, `end` int)")
    for table in ("status", "v", "`end`"):
        _run(my.admin, f"CREATE TABLE {table} (i int)")
    conn = my.connect()
    body = "SELECT g, status, SUM(v) AS s, MIN(`end`) AS e, COUNT(*) AS c FROM src GROUP BY g, status"
    my.register(conn, "v_s", body)
    conn.commit()
    _run(my.admin, "DROP TABLE status, v, `end`")
    for stmt in (
        "INSERT INTO src VALUES (1, 1, 5, 1, 3), (2, 1, 7, NULL, 2), (3, 2, 1, 1, NULL)",
        "UPDATE src SET v = v + 1, status = 2 WHERE id = 2",
        "DELETE FROM src WHERE id = 1",
    ):
        _run(my.admin, stmt)
    _assert_live(my.admin, "v_s", body)


class TestMysqlDbQualifiedColumnsOffline(unittest.TestCase):
    def test_codegen_and_refusals(self) -> None:
        """Offline MySQL/MariaDB check: db.t.col strips db. on the AST so triggers
        emit NEW.col / OLD.col (never db.NEW.col), and refuses shadowed shapes."""
        from matview import Dialect, generate_materialized_view

        schema = (
            "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL);"
            "CREATE TABLE u (id INT PRIMARY KEY, g INT NOT NULL, w INT NOT NULL);"
        )
        ok_views = (
            "CREATE VIEW v_agg AS SELECT mydb.t.g, SUM(mydb.t.v) AS s, COUNT(*) AS c "
            "FROM mydb.t WHERE mydb.t.v > 0 GROUP BY mydb.t.g HAVING SUM(mydb.t.v) > 0;",
            "CREATE VIEW v_proj AS SELECT mydb.t.id, mydb.t.g, mydb.t.v FROM mydb.t WHERE mydb.t.v >= 0;",
            "CREATE VIEW v_bt AS SELECT `mydb`.`t`.`g`, SUM(`mydb`.`t`.`v`) AS s "
            "FROM `mydb`.`t` GROUP BY `mydb`.`t`.`g`;",
            'CREATE VIEW v_ansi AS SELECT "mydb"."t"."g", SUM("mydb"."t"."v") AS s '
            'FROM "mydb"."t" GROUP BY "mydb"."t"."g";',
            "CREATE VIEW v_join AS SELECT mydb.t.g, SUM(mydb.u.w) AS s "
            "FROM mydb.t JOIN mydb.u ON mydb.t.id = mydb.u.id GROUP BY mydb.t.g;",
            "CREATE VIEW v_star AS SELECT mydb.t.* FROM mydb.t;",
            "CREATE VIEW v_uall AS SELECT mydb.t.id, mydb.t.g FROM mydb.t WHERE mydb.t.v > 0 "
            "UNION ALL SELECT mydb.t.id, mydb.t.g FROM mydb.t WHERE mydb.t.v < 0;",
        )
        for vsql in ok_views:
            plan = generate_materialized_view(schema, vsql, dialect=Dialect.MYSQL, ignore_limitations=True)
            for trig in plan.trigger_ddls:
                self.assertNotIn("mydb.NEW.", trig, (vsql, trig))
                self.assertNotIn("mydb.OLD.", trig, (vsql, trig))
                self.assertNotIn("`mydb`.NEW.", trig, (vsql, trig))
                self.assertNotIn("`mydb`.OLD.", trig, (vsql, trig))
                self.assertNotIn("mydb.t.", trig, (vsql, trig))
                self.assertNotIn("mydb.u.", trig, (vsql, trig))
                self.assertNotIn("`mydb`.`t`.", trig, (vsql, trig))
                self.assertNotIn('"mydb"."t".', trig, (vsql, trig))
            if "v_star" in vsql:
                self.assertNotIn("col_0", plan.backing_table_ddl)

        # Regression: _rewrite_expr_for_record must not mangle PG 3-part function calls
        # or dot-preceded composite fields whose name matches base_table.
        pg_fn = generate_materialized_view(
            "CREATE TABLE s (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL);",
            "CREATE VIEW v_pgfn AS SELECT id, g FROM s WHERE mydb.s.myfunc(v) > 0;",
            dialect=Dialect.POSTGRES,
        )
        self.assertTrue(any("mydb.s.myfunc(" in d for d in pg_fn.trigger_ddls), pg_fn.trigger_ddls)
        pg_comp = generate_materialized_view(
            "CREATE TABLE t (id INT PRIMARY KEY, c TEXT);",
            "CREATE VIEW v_comp AS SELECT id, CAST((t.c).t.x AS INT) AS x FROM t;",
            dialect=Dialect.POSTGRES,
        )
        self.assertFalse(any(").__mv_d.x" in d for d in pg_comp.trigger_ddls), pg_comp.trigger_ddls)

        bad_views = (
            "CREATE VIEW v_alias AS SELECT mydb.t.g, (SELECT COUNT(*) FROM u AS t WHERE t.g = mydb.t.g) AS c FROM mydb.t;",
            "CREATE VIEW v_cte AS WITH t AS (SELECT 1 AS g) SELECT mydb.t.g FROM mydb.t;",
            "CREATE VIEW v_self AS SELECT mydb.t.id FROM mydb.t WHERE EXISTS (SELECT 1 FROM mydb.t WHERE mydb.t.v > 0);",
            "CREATE VIEW v_two_db AS SELECT db1.t.id FROM db1.t JOIN db2.t ON db1.t.id = db2.t.id;",
        )
        for bad_sql in bad_views:
            with self.assertRaisesRegex(UnsupportedMaterializedViewError, "database-qualified"):
                generate_materialized_view(schema, bad_sql, dialect=Dialect.MYSQL, ignore_limitations=True)

        # Advised remedy (alias the table in FROM and reference the alias) compiles cleanly.
        remedied = (
            "CREATE VIEW v_remedy AS SELECT t_src.g, "
            "(SELECT COUNT(*) FROM u AS t WHERE t.g = t_src.g) AS c FROM mydb.t AS t_src;"
        )
        plan_rem = generate_materialized_view(schema, remedied, dialect=Dialect.MYSQL, ignore_limitations=True)
        self.assertTrue(plan_rem.backing_table_ddl)


@needs_my
def test_mysql_db_qualified_columns_match_live_view_and_refuse_shadowed(my: _My) -> None:
    """Native MySQL/MariaDB: db.t.col views register, survive INSERT/UPDATE/DELETE
    without Unknown column 'db.NEW.col', match the live view exactly, and refuse
    inner items that share the table name."""
    db = my.DB
    conn = my.connect()
    shapes = [
        ("v_dq_agg", f"SELECT {db}.t.g, SUM({db}.t.v) AS s, COUNT(*) AS c FROM {db}.t WHERE {db}.t.v > 0 GROUP BY {db}.t.g"),
        ("v_dq_proj", f"SELECT {db}.t.id, {db}.t.g, {db}.t.v FROM {db}.t WHERE {db}.t.v >= 0"),
        ("v_dq_bt", f"SELECT `{db}`.`t`.`g`, SUM(`{db}`.`t`.`v`) AS s FROM `{db}`.`t` GROUP BY `{db}`.`t`.`g`"),
        ("v_dq_join", f"SELECT {db}.t.g, SUM({db}.u.w) AS s FROM {db}.t JOIN {db}.u ON {db}.t.g = {db}.u.g GROUP BY {db}.t.g"),
    ]
    _run(my.admin, "INSERT INTO t VALUES (1, 10, 5), (2, 10, 7), (3, 20, -1)")
    _run(my.admin, "INSERT INTO u VALUES (1, 10, 100), (2, 20, 200)")
    for vname, body in shapes:
        my.register(conn, vname, body)
        conn.commit()
    for stmt in (
        "INSERT INTO t VALUES (4, 10, 3), (5, 30, 9)",
        "UPDATE t SET v = 11 WHERE id = 2",
        "DELETE FROM t WHERE id = 1",
        "INSERT INTO u VALUES (3, 30, 50)",
        "DELETE FROM u WHERE id = 2",
    ):
        _run(my.admin, stmt)
    for vname, body in shapes:
        _assert_live(my.admin, vname, body)

    # Ambiguous/shadowed database-qualified columns are refused cleanly.
    for bad_name, bad_body in (
        ("v_dq_bad_alias", f"SELECT {db}.t.g, (SELECT COUNT(*) FROM u AS t WHERE t.g = {db}.t.g) AS c FROM {db}.t"),
        ("v_dq_bad_cte", f"WITH t AS (SELECT 1 AS g) SELECT {db}.t.g FROM {db}.t"),
        ("v_dq_bad_self", f"SELECT {db}.t.id FROM {db}.t WHERE EXISTS (SELECT 1 FROM {db}.t WHERE {db}.t.v > 0)"),
    ):
        with pytest.raises(UnsupportedMaterializedViewError, match="database-qualified"):
            my.register(conn, bad_name, bad_body)
        conn.rollback()

    # The advised alias remedy registers and stays exact across writes.
    remedy_body = f"SELECT t_src.g, (SELECT COUNT(*) FROM u AS t WHERE t.g = t_src.g) AS c FROM {db}.t AS t_src"
    my.register(conn, "v_dq_remedy", remedy_body)
    conn.commit()
    _run(my.admin, "INSERT INTO t VALUES (6, 30, 4)")
    _assert_live(my.admin, "v_dq_remedy", remedy_body)


class TestPgJoinUsingAliasRefusalOffline(unittest.TestCase):
    """PostgreSQL 14+ `JOIN ... USING (...) AS <alias>` must be refused explicitly
    with UnsupportedMaterializedViewError and a rewrite remedy, without false
    positives on strings, comments, or plain `JOIN ... USING (...)`."""

    def test_refuses_join_using_alias_and_allows_non_alias_shapes(self) -> None:
        from matview.sql_frontend import parse_view_ast

        schema = (
            "CREATE TABLE u (g INT PRIMARY KEY, h INT NOT NULL, a INT NOT NULL);"
            "CREATE TABLE v (g INT PRIMARY KEY, h INT NOT NULL, b INT NOT NULL);"
        )
        bad_views = (
            "CREATE VIEW mv1 AS SELECT t.g, u.a, v.b FROM u JOIN v USING (g) AS t;",
            "CREATE VIEW mv2 AS SELECT t.g, t.h, u.a, v.b FROM u LEFT JOIN v USING (g, h) AS t;",
            'CREATE VIEW mv3 AS SELECT "MyAlias".g, u.a FROM u JOIN v USING ("g") AS "MyAlias";',
            "CREATE VIEW mv4 AS WITH c AS (SELECT t.g FROM u JOIN v USING (g) AS t) SELECT g FROM c;",
            "CREATE VIEW mv5 AS SELECT u.a, (SELECT t.g FROM u JOIN v USING (g) AS t LIMIT 1) AS x FROM u;",
            "CREATE VIEW mv6 AS SELECT value.g, u.a FROM u JOIN v USING (g) AS value;",
        )
        for bad_sql in bad_views:
            try:
                generate_materialized_view(schema, bad_sql, dialect=Dialect.POSTGRES)
            except UnsupportedMaterializedViewError as exc:
                self.assertIn("USING", str(exc))
                self.assertIn("Remedy", str(exc))
            except Exception as exc:
                self.fail(f"Expected UnsupportedMaterializedViewError for {bad_sql!r}, got {type(exc).__name__}: {exc}")
            else:
                self.fail(f"Expected UnsupportedMaterializedViewError for {bad_sql!r}")

        # Standalone SELECT via parse_view_ast must also refuse cleanly.
        try:
            parse_view_ast("SELECT t.g, u.a, v.b FROM u JOIN v USING (g) AS t", dialect=Dialect.POSTGRES)
        except UnsupportedMaterializedViewError as exc:
            self.assertIn("Remedy", str(exc))
        except Exception as exc:
            self.fail(f"Expected UnsupportedMaterializedViewError, got {type(exc).__name__}: {exc}")
        else:
            self.fail("Expected UnsupportedMaterializedViewError")

        # False-positive checks: plain USING (without AS), string literal, comment,
        # and the advised ON-rewrite remedy all compile cleanly.
        good_views = (
            "CREATE VIEW mv_plain_using AS SELECT g, u.a, v.b FROM u JOIN v USING (g);",
            "CREATE VIEW mv_remedy_on AS SELECT u.g, u.a, v.b FROM u JOIN v ON u.g = v.g;",
            "CREATE VIEW mv_lit AS SELECT g, 'JOIN v USING (g) AS t'::text AS s FROM u;",
            "CREATE VIEW mv_cmt AS SELECT g, a FROM u /* JOIN v USING (g) AS t */;",
        )
        for good_sql in good_views:
            plan = generate_materialized_view(schema, good_sql, dialect=Dialect.POSTGRES)
            self.assertTrue(plan.backing_table_ddl)

        # Plain view in schema_sql containing `JOIN ... USING (...) AS t`:
        # referenced -> refused with UnsupportedMaterializedViewError; unreferenced -> ignored.
        schema_with_pv = (
            schema
            + "CREATE VIEW pv AS SELECT t.g, u.a, v.b FROM u JOIN v USING (g) AS t;"
        )
        for mv_using_pv in (
            "CREATE VIEW mv_pv1 AS SELECT * FROM pv;",
            "CREATE VIEW mv_pv2 AS SELECT u.a, pv.b FROM u JOIN pv ON u.g = pv.g;",
        ):
            try:
                generate_materialized_view(schema_with_pv, mv_using_pv, dialect=Dialect.POSTGRES)
            except UnsupportedMaterializedViewError as exc:
                self.assertIn("USING", str(exc))
            except Exception as exc:
                self.fail(f"Expected UnsupportedMaterializedViewError for {mv_using_pv!r}, got {type(exc).__name__}: {exc}")
            else:
                self.fail(f"Expected UnsupportedMaterializedViewError for {mv_using_pv!r}")
        # Unreferenced plain view must not block an unrelated materialized view.
        plan_unrelated = generate_materialized_view(
            schema_with_pv,
            "CREATE VIEW mv_unrelated AS SELECT g, a FROM u;",
            dialect=Dialect.POSTGRES,
        )
        self.assertTrue(plan_unrelated.backing_table_ddl)


@needs_pg
def test_pg_join_using_alias_refused_and_remedy_matches_live_view(pg: _Pg) -> None:
    """Native PostgreSQL: `JOIN v USING (g) AS t` is valid on PG 14+ and is
    refused cleanly at registration (nothing installed), both directly and via
    a plain view, while the advised `ON`-join + `COALESCE` remedy registers
    and keeps values and types across DML, also for differently typed keys."""
    sc = "mv_jua_test"
    _run(pg.admin, f"DROP SCHEMA IF EXISTS {sc} CASCADE")
    _run(pg.admin, f"CREATE SCHEMA {sc}")
    conn = pg.connect()
    try:
        _run(conn, f"SET search_path TO {sc}")
        _run(conn, "CREATE TABLE u (g INT PRIMARY KEY, a INT NOT NULL)")
        _run(conn, "CREATE TABLE v (g BIGINT PRIMARY KEY, b INT NOT NULL)")
        _run(conn, "INSERT INTO u VALUES (1, 10), (2, 20)")
        _run(conn, "INSERT INTO v VALUES (1, 100), (3, 300)")
        _run(conn, "CREATE VIEW pv_jua AS SELECT t.g, u.a, v.b FROM u JOIN v USING (g) AS t")
        # Confirm PostgreSQL itself accepts `JOIN v USING (g) AS t`.
        with conn.cursor() as cur:
            cur.execute("SELECT t.g, u.a, v.b FROM u JOIN v USING (g) AS t")
            assert cur.fetchall() == [(1, 10, 100)]
        conn.commit()

        mgr = MaterializedViewManager(conn, Dialect.POSTGRES)
        with pytest.raises(UnsupportedMaterializedViewError, match="Remedy"):
            mgr.register_view("CREATE VIEW mv_jua AS SELECT t.g, u.a, v.b FROM u JOIN v USING (g) AS t")
        with pytest.raises(UnsupportedMaterializedViewError, match="Remedy"):
            mgr.register_view("CREATE VIEW mv_jua_pv AS SELECT g, a, b FROM pv_jua")
        # Confirm nothing was installed for either refused view.
        assert mgr.drop_view("mv_jua") is False
        assert mgr.drop_view("mv_jua_pv") is False

        # The advised remedy, per join type.
        remedies = {
            f"mv_jua_{n}": f"SELECT {key} AS g, u.a, v.b FROM u {join} JOIN v ON u.g = v.g"
            for n, (join, key) in enumerate(
                (("INNER", "u.g"), ("LEFT", "u.g"), ("RIGHT", "COALESCE(u.g, v.g)"), ("FULL OUTER", "COALESCE(u.g, v.g)"))
            )
        }
        for name, body in remedies.items():
            mgr.register_view(f"CREATE VIEW {name} AS {body}")
        for stmt in (
            "INSERT INTO u VALUES (3, 30), (4, 40)",
            "UPDATE v SET b = 150 WHERE g = 1",
            "DELETE FROM u WHERE g = 2",
        ):
            _run(conn, stmt)
            conn.commit()
            for name, body in remedies.items():
                assert _typed(conn, f"SELECT * FROM {name}") == _typed(conn, body), (stmt, body)
            conn.commit()
    finally:
        conn.rollback()
        _run(pg.admin, f"DROP SCHEMA IF EXISTS {sc} CASCADE")


class TestMysqlExecutableCommentsOffline(unittest.TestCase):
    def test_refuses_executable_comments_and_allows_non_executable(self) -> None:
        from matview import Dialect, generate_materialized_view

        # Schema DDL may legitimately contain mysqldump/SHOW CREATE TABLE executable comments.
        schema = (
            "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL) "
            "/*!40100 DEFAULT CHARACTER SET utf8mb4 */;"
        )
        refused_views = (
            "CREATE VIEW v1 AS SELECT g, SUM(v) AS s FROM t WHERE v > 0 /*! AND g = 7 */ GROUP BY g;",
            "CREATE VIEW v2 AS SELECT g, SUM(v) AS s FROM t WHERE v > 0 /*M! AND g = 7 */ GROUP BY g;",
            "CREATE VIEW v3 AS SELECT id, g /*!100000 + 1 */ AS g1 FROM t;",
            "CREATE VIEW v4 AS SELECT id, g /*M!100300 + 1 */ AS g1 FROM t;",
            "CREATE VIEW v5 AS /*! SELECT */ id, g FROM t;",
            "CREATE VIEW v6 AS SELECT id, g FROM t /*! LIMIT 1 */;",
            "CREATE VIEW v7 AS SELECT id, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t WHERE v > 0 /*! AND g = 7 */;",
            # Multi-word keyword merges (GROUP BY, ORDER BY, PARTITION BY) must not hide comments.
            "CREATE VIEW v8 AS SELECT g, SUM(v) AS s FROM t GROUP /*!99999 , v */ BY g;",
            "CREATE VIEW v9 AS SELECT id, g FROM t ORDER /*!99999 g, */ BY id;",
            "CREATE VIEW v10 AS SELECT id, ROW_NUMBER() OVER (PARTITION /*!99999 , v */ BY g ORDER BY id) AS rn FROM t;",
            # `$a$` and `$$` are valid MySQL identifiers, never PG dollar-quoted strings.
            "CREATE VIEW v11 AS WITH $a$ AS (SELECT id, g FROM t) SELECT id, g /*! + 1 */ AS g1 FROM $a$;",
            "CREATE VIEW v12 AS WITH $$ AS (SELECT id, g FROM t) SELECT id, g /*! + 1 */ AS g1 FROM $$;",
            # `--` without whitespace is unary minus-minus in MySQL, not a line comment.
            "CREATE VIEW v13 AS SELECT id, 1--/*! + 10 */\nAS x FROM t;",
            # Adjacent comments and CRLF termination.
            "CREATE VIEW v14 AS SELECT id, g /**/ /*! + 1 */ AS g1 FROM t;",
            "CREATE VIEW v15 AS SELECT id, g -- line\r\n/*! + 1 */ AS g1 FROM t;",
            # COMMANDS-prefixed keywords (`begin replace ...`) must not swallow trailing comments.
            "CREATE VIEW v16 AS SELECT id, g AS `replace` FROM t /*! LIMIT 1 */;",
        )
        for vsql in refused_views:
            with self.subTest(refused=vsql):
                with self.assertRaisesRegex(
                    UnsupportedMaterializedViewError, "executable comments .*copy its text .* delete the comment"
                ):
                    generate_materialized_view(schema, vsql, dialect=Dialect.MYSQL, ignore_limitations=True)

        # Plain views in schema_sql containing executable comments are refused when inlined.
        schema_with_pv = (
            schema
            + " CREATE VIEW pv AS SELECT id, g, v FROM t WHERE v > 0 /*! AND g = 7 */;"
        )
        with self.assertRaisesRegex(UnsupportedMaterializedViewError, "executable comments"):
            generate_materialized_view(
                schema_with_pv,
                "CREATE VIEW v_pv AS SELECT g, SUM(v) AS s FROM pv GROUP BY g;",
                dialect=Dialect.MYSQL,
                ignore_limitations=True,
            )

        # User indexes with executable comments are refused consistently with inline CREATE INDEX.
        with self.assertRaisesRegex(UnsupportedMaterializedViewError, "executable comments"):
            generate_materialized_view(
                schema,
                "CREATE VIEW v_idx AS SELECT g, SUM(v) AS s FROM t GROUP BY g;",
                dialect=Dialect.MYSQL,
                indexes=["CREATE INDEX idx ON v_idx (g) /*!99999 BOGUS */"],
                ignore_limitations=True,
            )

        allowed_views = (
            "CREATE VIEW va1 AS SELECT g, SUM(v) AS s /* regular comment */ FROM t GROUP BY g;",
            "CREATE VIEW va2 AS SELECT id, g /*m! lowercase m is a plain comment */ FROM t;",
            "CREATE VIEW va3 AS SELECT /*+ NO_MERGE() */ id, g FROM t;",
            "CREATE VIEW va4 AS SELECT id, g -- /*! inside line comment */\nFROM t;",
            "CREATE VIEW va5 AS SELECT id, g #! hash bang line comment\nFROM t;",
            "CREATE VIEW va6 AS SELECT id, '/*! inside string */' AS s FROM t;",
            "CREATE VIEW va7 AS SELECT id, g AS `/*! col */` FROM t;",
            "CREATE VIEW va8 AS SELECT id, g /*/ /*! not executable inside block comment */ FROM t;",
            "CREATE VIEW va9 AS SELECT id, g -- cr does not end line comment\r/*! still comment */\nFROM t;",
            "CREATE VIEW va10 AS SELECT id, 'a\\'/*! x */' AS s FROM t;",
        )
        for vsql in allowed_views:
            with self.subTest(allowed=vsql):
                plan = generate_materialized_view(schema, vsql, dialect=Dialect.MYSQL, ignore_limitations=True)
                self.assertTrue(plan.backing_table_ddl)

        # PostgreSQL and SQLite do not have MySQL executable comments; `/*!` is an ordinary comment there.
        pg_plan = generate_materialized_view(
            "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL);",
            "CREATE VIEW vp AS SELECT g, SUM(v) AS s FROM t /*! comment */ GROUP BY g;",
            dialect=Dialect.POSTGRES,
        )
        self.assertTrue(pg_plan.backing_table_ddl)

    def test_mysql_backslash_escaped_string_digest_and_ddl_extraction(self) -> None:
        from matview.manager import _definition_digest
        from matview.sql_frontend import _extract_created_object

        mysql_select = "SELECT id, 'a\\'/*! x */' AS s FROM t"
        try:
            d1 = _definition_digest(mysql_select, dialect=Dialect.MYSQL)
            d2 = _definition_digest(mysql_select + " /* trailing */", dialect=Dialect.MYSQL)
        except Exception as exc:
            self.fail(f"_definition_digest failed on MySQL backslash-escaped literal: {type(exc).__name__}: {exc}")
        self.assertEqual(d1, d2)

        mysql_trg = (
            "CREATE TRIGGER __matview_trg_mv_bs__t_ai AFTER INSERT ON t FOR EACH ROW\n"
            "BEGIN\n"
            "  INSERT INTO __matview_store_mv_bs (id, s) VALUES (NEW.id, 'a\\'/*! x */');\n"
            "END"
        )
        try:
            obj = _extract_created_object(mysql_trg, dialect=Dialect.MYSQL)
        except Exception as exc:
            self.fail(f"_extract_created_object failed on MySQL backslash-escaped literal: {type(exc).__name__}: {exc}")
        self.assertEqual(obj, ("trigger", "__matview_trg_mv_bs__t_ai"))


@needs_my
def test_mysql_executable_comments_refused_and_plain_comments_match_live(my: _My) -> None:
    """Native MySQL/MariaDB: executable comments (/*! ... */, /*M! ... */) are
    refused cleanly (leaving no objects behind); the advised rewrite (the
    comment's text in the query where the server runs it, else no comment)
    registers and matches the view as written, as do ordinary comments, line
    comments, and string literals containing '/*!'."""
    conn = my.connect()
    _run(my.admin, "INSERT INTO t VALUES (1, 7, 10), (2, 8, 20)")
    # (view around the comment, comment opening with its version, comment text)
    cases = (
        ("SELECT g, SUM(v) AS s FROM t WHERE v > 0 {} GROUP BY g", "/*!", "AND g = 7"),
        ("SELECT g, SUM(v) AS s FROM t WHERE v > 0 {} GROUP BY g", "/*M!", "AND g = 7"),
        ("SELECT id, g {} AS g1 FROM t", "/*!100000", "+ 1"),
        ("SELECT id, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t WHERE v > 0 {}", "/*!", "AND g = 7"),
    )
    remedied = {}
    for n, (view, opening, text) in enumerate(cases):
        written = view.format(f"{opening} {text} */")
        with pytest.raises(UnsupportedMaterializedViewError, match="copy its text .* delete the comment"):
            my.register(conn, f"v_ec{n}", written)
        conn.rollback()
        copied = view.format(text)
        runs = _bag(_run(my.admin, written)) == _bag(_run(my.admin, copied))
        remedied[f"v_ec{n}"] = (copied if runs else view.format(""), written)
    assert my.views() == []

    ok_body = "SELECT id, g, '/*! literal */' AS tag /* regular */ FROM t #! hash comment\nWHERE v > 0"
    remedied["v_ec_ok"] = (ok_body, ok_body)
    bs_body = "SELECT id, g, 'a\\'/*! x */' AS tag FROM t WHERE v > 0"
    remedied["v_ec_bs"] = (bs_body, bs_body)
    for name, (body, _) in remedied.items():
        my.register(conn, name, body)
        conn.commit()
    mgr = MaterializedViewManager(conn, dialect=Dialect.MYSQL, ignore_limitations=True)
    diff_noop = mgr.diff_views([f"CREATE VIEW v_ec_bs AS {bs_body};"])
    assert diff_noop["v_ec_bs"].status == "NOOP", diff_noop["v_ec_bs"]
    diff_chg = mgr.diff_views(["CREATE VIEW v_ec_bs AS SELECT id, g, 'a\\'/*! y */' AS tag FROM t WHERE v > 0;"])
    assert diff_chg["v_ec_bs"].status == "REPLACE", diff_chg["v_ec_bs"]
    for stmt in (
        "INSERT INTO t VALUES (3, 7, 30)",
        "UPDATE t SET g = 7, v = v + 1 WHERE id = 2",
        "DELETE FROM t WHERE id = 1",
    ):
        _run(my.admin, stmt)
        for name, (_, written) in remedied.items():
            _assert_live(my.admin, name, written)


class TestPgDistinctOnOffline(unittest.TestCase):
    def test_distinct_on_parses_projections_and_routes_to_full_refresh(self) -> None:
        from matview import Dialect, MaintenanceStrategy, generate_materialized_view

        schema = (
            "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, k INT, v BIGINT NOT NULL);"
            "CREATE TABLE u (id INT PRIMARY KEY, g INT NOT NULL, w INT NOT NULL);"
        )
        cases = [
            (
                "v_do_ordered",
                "CREATE VIEW v_do_ordered AS SELECT DISTINCT ON (g) g, v FROM t ORDER BY g, id;",
                ("g", "v"),
                ("INT", "BIGINT"),
            ),
            (
                "v_do_unordered",
                "CREATE VIEW v_do_unordered AS SELECT DISTINCT ON (g) g, v FROM t;",
                ("g", "v"),
                ("INT", "BIGINT"),
            ),
            (
                "v_do_nested_expr",
                "CREATE VIEW v_do_nested_expr AS SELECT DISTINCT ON (g, COALESCE(k, (id + 1))) g, v FROM t ORDER BY g, COALESCE(k, (id + 1)), id;",
                ("g", "v"),
                ("INT", "BIGINT"),
            ),
            (
                "v_do_star",
                "CREATE VIEW v_do_star AS SELECT DISTINCT ON (g) * FROM t ORDER BY g, id;",
                ("id", "g", "k", "v"),
                ("INT", "INT", "INT", "BIGINT"),
            ),
            (
                "v_do_star_unord",
                "CREATE VIEW v_do_star_unord AS SELECT DISTINCT ON (g) * FROM t;",
                ("id", "g", "k", "v"),
                ("INT", "INT", "INT", "BIGINT"),
            ),
            (
                "v_do_sub",
                "CREATE VIEW v_do_sub AS SELECT DISTINCT ON (g) g, v FROM (SELECT id, g, v FROM t WHERE v > 0) sub ORDER BY g, id;",
                ("g", "v"),
                ("INT", "BIGINT"),
            ),
            (
                "v_do_sub_unord",
                "CREATE VIEW v_do_sub_unord AS SELECT DISTINCT ON (g) g, v FROM (SELECT id, g, v FROM t WHERE v > 0) sub;",
                ("g", "v"),
                ("INT", "BIGINT"),
            ),
            (
                "v_do_join",
                "CREATE VIEW v_do_join AS SELECT DISTINCT ON (t.g) t.g, u.w FROM t JOIN u ON t.g = u.g ORDER BY t.g, t.id, u.id;",
                ("g", "w"),
                ("INT", "INT"),
            ),
        ]
        for name, vsql, exp_cols, exp_types in cases:
            with self.subTest(view=name):
                plan = generate_materialized_view(schema, vsql, dialect=Dialect.POSTGRES)
                self.assertEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)
                self.assertTrue(plan.view_spec.has_distinct_on)
                self.assertIn("DISTINCT ON", plan.initial_populate_sql)
                self.assertNotIn("col_0", plan.backing_table_ddl)
                for col, typ in zip(exp_cols, exp_types):
                    self.assertIn(f"{col} {typ}", plan.backing_table_ddl)


@needs_pg
def test_pg_distinct_on_matches_live_view_and_types(pg: _Pg) -> None:
    """Native PostgreSQL: DISTINCT ON views preserve exact column names, exact column
    types, and exact rows across initial population and INSERT/UPDATE/DELETE."""
    _run(
        pg.admin,
        "DROP SCHEMA IF EXISTS mv_do_test CASCADE; CREATE SCHEMA mv_do_test; "
        "CREATE TABLE mv_do_test.t (id INT PRIMARY KEY, g INT NOT NULL, k INT, v BIGINT NOT NULL); "
        "CREATE TABLE mv_do_test.u (id INT PRIMARY KEY, g INT NOT NULL, w INT NOT NULL); "
        "INSERT INTO mv_do_test.t VALUES (1, 10, NULL, 100), (2, 10, 5, 200), (3, 20, 1, 300); "
        "INSERT INTO mv_do_test.u VALUES (1, 10, 11), (2, 10, 22), (3, 20, 33);",
    )
    try:
        conn = pg.connect(path="mv_do_test")
        writer = pg.connect(autocommit=True, path="mv_do_test")
        shapes = [
            ("v_do_ord", "SELECT DISTINCT ON (g) g, v FROM t ORDER BY g, id DESC"),
            ("v_do_alias", "SELECT DISTINCT ON (g) g AS grp, id FROM t ORDER BY g, id"),
            ("v_do_expr", "SELECT DISTINCT ON (g, COALESCE(k, 0)) g, v FROM t ORDER BY g, COALESCE(k, 0), id"),
            ("v_do_star", "SELECT DISTINCT ON (g) * FROM t ORDER BY g, id"),
            ("v_do_join", "SELECT DISTINCT ON (t.g) t.g, u.w FROM t JOIN u ON t.g = u.g ORDER BY t.g, t.id, u.id DESC"),
            ("v_do_sub", "SELECT DISTINCT ON (g) g, v FROM (SELECT id, g, v FROM t WHERE v >= 100) sub ORDER BY g, id"),
        ]
        for vname, body in shapes:
            pg.register(conn, vname, body)
            conn.commit()
            # Verify exact column names and types (not col_0 TEXT).
            mv_cols = _run(
                writer,
                f"SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod) "
                f"FROM pg_catalog.pg_attribute a "
                f"WHERE a.attrelid = pg_catalog.to_regclass('mv_do_test.{vname}') AND a.attnum > 0 AND NOT a.attisdropped "
                f"ORDER BY a.attnum",
            )
            _run(writer, f"CREATE OR REPLACE TEMP VIEW __live_{vname} AS {body}")
            live_cols = _run(
                writer,
                f"SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod) "
                f"FROM pg_catalog.pg_attribute a "
                f"WHERE a.attrelid = pg_catalog.to_regclass('__live_{vname}') AND a.attnum > 0 AND NOT a.attisdropped "
                f"ORDER BY a.attnum",
            )
            assert mv_cols == live_cols, (vname, mv_cols, live_cols)
            _assert_live(writer, vname, body)

        for stmt in (
            "INSERT INTO t VALUES (4, 10, 5, 400), (5, 30, NULL, 500)",
            "UPDATE t SET v = 999 WHERE id = 2",
            "DELETE FROM t WHERE id = 4",
            "INSERT INTO u VALUES (4, 30, 44)",
            "DELETE FROM u WHERE id = 2",
        ):
            _run(writer, stmt)
        for vname, body in shapes:
            _assert_live(writer, vname, body)
    finally:
        _run(pg.admin, "DROP SCHEMA IF EXISTS mv_do_test CASCADE")


class TestSqliteScalarMinMax(unittest.TestCase):
    def test_multi_arg_scalar_min_max_live_sqlite_matches_view(self) -> None:
        """Live SQLite: 2+-arg scalar min()/max() are never misclassified as
        aggregates across projections, GROUP BY keys, compound aggregates,
        STRICT INTEGER SUM proofs, and mixed 1-arg + 2-arg views."""
        import sqlite3
        from matview import Dialect, MaintenanceStrategy, MaterializedViewManager

        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(
                """
                CREATE TABLE t (
                    id INTEGER PRIMARY KEY,
                    a INTEGER,
                    b INTEGER,
                    c INTEGER,
                    g INTEGER NOT NULL,
                    v INTEGER NOT NULL
                ) STRICT;
                CREATE TABLE u (
                    id INTEGER PRIMARY KEY,
                    g INTEGER NOT NULL,
                    w INTEGER NOT NULL
                ) STRICT;
                INSERT INTO t VALUES
                    (1, 10, 5, 20, 1, 100),
                    (2, 3, 8, 2, 1, -150),
                    (3, NULL, 7, 4, 2, 50),
                    (4, 10, 5, 1, 2, 30);
                INSERT INTO u VALUES (1, 1, 12), (2, 2, 4);
                """
            )
            mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
            views = [
                ("v_grp", "SELECT min(a, b) AS k, COUNT(*) AS cnt, SUM(v) AS s FROM t GROUP BY min(a, b)", MaintenanceStrategy.ALGEBRAIC_DELTA),
                ("v_grp_pos", "SELECT min(a, b) AS k, COUNT(*) AS cnt FROM t GROUP BY 1", MaintenanceStrategy.ALGEBRAIC_DELTA),
                ("v_proj", "SELECT id, min(a, b) AS lo, max(a, b, c) AS hi FROM t", MaintenanceStrategy.ALGEBRAIC_DELTA),
                ("v_proj_dist", "SELECT id, min(DISTINCT a, b) AS lo, max(DISTINCT a, b) AS hi FROM t", MaintenanceStrategy.ALGEBRAIC_DELTA),
                ("v_cmp", "SELECT g, max(SUM(v), 0) AS clamped, min(SUM(v), 100) AS capped FROM t GROUP BY g", MaintenanceStrategy.ALGEBRAIC_DELTA),
                ("v_wrap_min", "SELECT g, max(MIN(v), 0) AS lo_clamped, MIN(max(a, b)) AS agg_of_scalar FROM t GROUP BY g", MaintenanceStrategy.ALGEBRAIC_DELTA),
                ("v_strict_sum", "SELECT g, SUM(max(a, b)) AS s FROM t GROUP BY g", MaintenanceStrategy.ALGEBRAIC_DELTA),
                ("v_mixed", "SELECT g, MIN(v) AS agg_min, MAX(v) AS agg_max, min(g, 1) AS key_lo FROM t GROUP BY g", MaintenanceStrategy.ALGEBRAIC_DELTA),
                ("v_where_hav", "SELECT g, SUM(v) AS s FROM t WHERE min(a, b) > 0 GROUP BY g HAVING max(SUM(v), 0) > 0", MaintenanceStrategy.ALGEBRAIC_DELTA),
                ("v_join", "SELECT t.g, min(t.a, u.w) AS lo, max(t.b, u.w) AS hi FROM t JOIN u ON t.g = u.g", None),
            ]
            for vname, body, exp_strat in views:
                with self.subTest(phase="register", view=vname):
                    plan = mgr.register_view(f"CREATE VIEW {vname} AS {body};")
                    if exp_strat is not None:
                        self.assertEqual(plan.strategy, exp_strat, vname)
                    got = conn.execute(f"SELECT * FROM {vname}").fetchall()
                    want = conn.execute(body).fetchall()
                    self.assertEqual(_bag(got), _bag(want), (vname, got, want))

            # Fail-closed negative cases: non-integer operands to scalar max() inside SUM
            # must still refuse as plan-dependent float sums under default settings.
            for bad_name, bad_expr in (
                ("v_bad_real", "SUM(max(a, 1.5))"),
                ("v_bad_text", "SUM(max(a, '99'))"),
                ("v_bad_null", "SUM(max(a, NULL))"),
            ):
                with self.subTest(phase="fail_closed", view=bad_name):
                    with self.assertRaises(UnsupportedMaterializedViewError):
                        mgr.register_view(f"CREATE VIEW {bad_name} AS SELECT g, {bad_expr} AS s FROM t GROUP BY g;")

            # Exercise INSERT, UPDATE (including NULL transitions), and DELETE.
            for stmt in (
                "INSERT INTO t VALUES (5, 2, 9, 6, 1, 200), (6, 4, NULL, 7, 3, -10);",
                "UPDATE t SET a = 1, b = 1, v = 80 WHERE id = 2;",
                "UPDATE t SET a = 6 WHERE id = 3;",
                "DELETE FROM t WHERE id = 1;",
                "INSERT INTO u VALUES (3, 3, 2);",
                "UPDATE u SET w = 25 WHERE id = 1;",
            ):
                conn.execute(stmt)
                conn.commit()

            for vname, body, _ in views:
                with self.subTest(phase="after_dml", view=vname):
                    got = conn.execute(f"SELECT * FROM {vname}").fetchall()
                    want = conn.execute(body).fetchall()
                    self.assertEqual(_bag(got), _bag(want), (vname, got, want))
        finally:
            conn.close()


class TestPgPlainViewAliasCapture(unittest.TestCase):
    """PostgreSQL plain-view inlining must refuse schema.view.column when shadowed by an inner alias."""

    def test_offline_refuses_outer_and_inner_plain_view_capture_allows_aliased_remedy(self) -> None:
        from matview.sql_frontend import inline_plain_views

        plain_views = {
            "pv": "SELECT id, g FROM t",
            "pv_inner_cap": "SELECT s.t.id, (SELECT count(*) FROM s.u AS t WHERE t.g = s.t.g) AS c FROM s.t",
        }
        with self.subTest(case="outer_capture_refused"):
            with self.assertRaises(UnsupportedMaterializedViewError) as ctx:
                inline_plain_views(
                    "SELECT s.pv.id, (SELECT count(*) FROM s.u AS pv WHERE pv.g = s.pv.g) AS c FROM s.pv",
                    plain_views,
                    dialect=Dialect.POSTGRES,
                    known_tables={"t", "u"},
                    current_schema="s",
                )
            self.assertIn("AS pv_src", str(ctx.exception))

        with self.subTest(case="inner_plain_view_body_capture_refused"):
            with self.assertRaises(UnsupportedMaterializedViewError) as ctx:
                inline_plain_views(
                    "SELECT id, c FROM s.pv_inner_cap",
                    plain_views,
                    dialect=Dialect.POSTGRES,
                    known_tables={"t", "u"},
                    current_schema="s",
                )
            self.assertIn("AS t_src", str(ctx.exception))

        with self.subTest(case="aliased_remedy_allowed"):
            inlined, refs = inline_plain_views(
                "SELECT pv_src.id, (SELECT count(*) FROM s.u AS pv WHERE pv.g = pv_src.g) AS c FROM s.pv AS pv_src",
                plain_views,
                dialect=Dialect.POSTGRES,
                known_tables={"t", "u"},
                current_schema="s",
            )
            self.assertIn("pv_src", inlined)
            self.assertEqual(len(refs), 1)

        with self.subTest(case="unshadowed_schema_pv_col_allowed"):
            inlined, refs = inline_plain_views(
                "SELECT s.pv.id, s.pv.g FROM s.pv",
                plain_views,
                dialect=Dialect.POSTGRES,
                known_tables={"t", "u"},
                current_schema="s",
            )
            self.assertIn("pv.id", inlined)
            self.assertEqual(len(refs), 1)

    @unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN not set")
    def test_native_pg_plain_view_alias_capture_refused_and_remedy_matches_live(self) -> None:
        pg = _Pg()
        try:
            conn = pg.connect(path="mv_env, public")
            schema = "mv_env"
            _run(conn, f"CREATE TABLE {schema}.pt (id INT PRIMARY KEY, g INT)")
            _run(conn, f"CREATE TABLE {schema}.pu (id INT PRIMARY KEY, g INT)")
            _run(conn, f"INSERT INTO {schema}.pt VALUES (1, 10), (2, 20)")
            _run(conn, f"INSERT INTO {schema}.pu VALUES (1, 10), (2, 10), (3, 99)")
            _run(conn, f"CREATE VIEW {schema}.pv AS SELECT id, g FROM {schema}.pt")
            conn.commit()
            mgr = pg.manager(conn)

            with self.subTest(phase="refused_outer"):
                with self.assertRaises(UnsupportedMaterializedViewError) as ctx:
                    mgr.register_view(
                        f"CREATE VIEW mv_cap_outer AS "
                        f"SELECT {schema}.pv.id, "
                        f"(SELECT count(*) FROM {schema}.pu AS pv WHERE pv.g = {schema}.pv.g) AS c "
                        f"FROM {schema}.pv;"
                    )
                self.assertIn("AS pv_src", str(ctx.exception))
                conn.rollback()

            remedy_body = (
                f"SELECT pv_src.id, "
                f"(SELECT count(*) FROM {schema}.pu AS pv WHERE pv.g = pv_src.g) AS c "
                f"FROM {schema}.pv AS pv_src"
            )
            mgr.register_view(f"CREATE VIEW mv_cap_ok AS {remedy_body};")
            conn.commit()
            self.assertEqual(
                _bag(_run(conn, f"SELECT * FROM {schema}.mv_cap_ok")),
                _bag(_run(conn, remedy_body)),
            )
            _run(conn, f"INSERT INTO {schema}.pu VALUES (4, 20)")
            _run(conn, f"DELETE FROM {schema}.pu WHERE id = 1")
            conn.commit()
            self.assertEqual(
                _bag(_run(conn, f"SELECT * FROM {schema}.mv_cap_ok")),
                _bag(_run(conn, remedy_body)),
            )
        finally:
            pg.close()


class TestPgNumericUnderscoreLiterals(unittest.TestCase):
    """PostgreSQL 16+ numeric literals with underscore separators must be refused with a remedy."""

    def test_offline_refuses_pg_numeric_underscores_allows_aliases_and_strings(self) -> None:
        schema = parse_table_schema(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER);",
            dialect=Dialect.POSTGRES,
        )
        for label, body, expected_lit, expected_sug in (
            ("int_underscore", "SELECT id + 1_000 AS x FROM t", "1_000", "1000"),
            ("bare_int_underscore", "SELECT id, 1_000 FROM t", "1_000", "1000"),
            ("dec_underscore", "SELECT id + 1_000.2_5 AS x FROM t", "1_000.2_5", "1000.25"),
            ("exp_underscore", "SELECT id + 1e1_0 AS x FROM t", "1e1_0", "1e10"),
            ("leading_dot_underscore", "SELECT id + .1_0 AS x FROM t", "'.1_0'", "example, .10)"),
            ("oct_underscore", "SELECT id + 0o7_7 AS x FROM t", "0o7_7", "decimal form"),
        ):
            with self.subTest(phase="refused", case=label):
                with self.assertRaises(ValueError) as ctx:
                    generate_materialized_view(
                        schema,
                        f"CREATE VIEW mv_{label} AS {body};",
                        dialect=Dialect.POSTGRES,
                    )
                self.assertIsInstance(ctx.exception, UnsupportedMaterializedViewError)
                msg = str(ctx.exception)
                self.assertIn(expected_lit, msg)
                self.assertIn(expected_sug, msg)

        for label, body in (
            ("space_alias_underscore", "SELECT id, 1 _alias FROM t"),
            ("string_literal", "SELECT id, '1_000'::text AS s FROM t"),
            ("hex_underscore_allowed", "SELECT id + 0x1_F AS x FROM t"),
            ("bin_underscore_allowed", "SELECT id + 0b10_10 AS x FROM t"),
            ("remedy_decimal", "SELECT id + 1000 AS x FROM t"),
        ):
            with self.subTest(phase="allowed", case=label):
                plan = generate_materialized_view(
                    schema,
                    f"CREATE VIEW mv_{label} AS {body};",
                    dialect=Dialect.POSTGRES,
                )
                self.assertEqual(plan.view_name, f"mv_{label}")

    @unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN not set")
    def test_native_pg_refuses_numeric_underscores_and_maintains_remedy(self) -> None:
        pg = _Pg()
        try:
            conn = pg.connect(path="mv_env, public")
            schema = "mv_env"
            _run(conn, f"CREATE TABLE {schema}.tn (id INT PRIMARY KEY, v INT)")
            _run(conn, f"INSERT INTO {schema}.tn VALUES (1, 10), (2, 20)")
            conn.commit()
            mgr = pg.manager(conn)

            for label, body in (
                ("int_u", f"SELECT id, v + 1_000 AS x FROM {schema}.tn"),
                ("bare_u", f"SELECT id, 1_000 FROM {schema}.tn"),
                ("dec_u", f"SELECT id, v + 1_000.2_5 AS x FROM {schema}.tn"),
                ("oct_u", f"SELECT id, v + 0o7_7 AS x FROM {schema}.tn"),
            ):
                with self.subTest(phase="refused", case=label):
                    with self.assertRaises(ValueError) as ctx:
                        mgr.register_view(f"CREATE VIEW mv_{label} AS {body};")
                    self.assertIsInstance(ctx.exception, UnsupportedMaterializedViewError)
                    self.assertIn("numeric literal", str(ctx.exception))
                    conn.rollback()

            remedy_body = f"SELECT id, v + 1000 AS x FROM {schema}.tn"
            mgr.register_view(f"CREATE VIEW mv_num_ok AS {remedy_body};")
            conn.commit()
            self.assertEqual(
                _bag(_run(conn, f"SELECT * FROM {schema}.mv_num_ok")),
                _bag(_run(conn, remedy_body)),
            )
            _run(conn, f"INSERT INTO {schema}.tn VALUES (3, 30)")
            _run(conn, f"UPDATE {schema}.tn SET v = 15 WHERE id = 1")
            conn.commit()
            self.assertEqual(
                _bag(_run(conn, f"SELECT * FROM {schema}.mv_num_ok")),
                _bag(_run(conn, remedy_body)),
            )
        finally:
            pg.close()


class TestPgCustomObjectPrefix(unittest.TestCase):
    """PostgreSQL custom object_prefix with uppercase letters (e.g. Mv_, MV$x_) must work end-to-end."""

    def test_offline_pg_object_prefix_folds_uppercase_while_sqlite_preserves_case(self) -> None:
        from matview.engines import normalize_object_prefix

        pg_schema = parse_table_schema(
            "CREATE TABLE t (id INT PRIMARY KEY, g INT, v INT);",
            dialect=Dialect.POSTGRES,
        )
        for prefix, expected in (("Mv_", "mv_"), ("MV$x_", "mv$x_"), ("Äb_", "Äb_")):
            with self.subTest(dialect="postgres", prefix=prefix):
                plan = generate_materialized_view(
                    pg_schema,
                    "CREATE VIEW v_sum AS SELECT g, COUNT(*) AS n FROM t GROUP BY g;",
                    dialect=Dialect.POSTGRES,
                    object_prefix=prefix,
                )
                self.assertEqual(plan.object_prefix, expected)
                self.assertTrue(plan.backing_table_name.startswith(expected), plan.backing_table_name)

        # Invalid unquoted identifier prefixes (leading digit, whitespace, quotes, operators) -> ValueError.
        for bad_prefix in ("1mv_", "mv x_", 'mv"x_', "mv-x_"):
            with self.subTest(bad_prefix=bad_prefix):
                with self.assertRaises(ValueError):
                    generate_materialized_view(
                        pg_schema,
                        "CREATE VIEW v_sum AS SELECT g, COUNT(*) AS n FROM t GROUP BY g;",
                        dialect=Dialect.POSTGRES,
                        object_prefix=bad_prefix,
                    )

        sq_schema = parse_table_schema(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER);",
            dialect=Dialect.SQLITE,
        )
        sq_plan = generate_materialized_view(
            sq_schema,
            "CREATE VIEW v_sum AS SELECT g, COUNT(*) AS n FROM t GROUP BY g;",
            dialect=Dialect.SQLITE,
            object_prefix="Mv_",
        )
        self.assertEqual(sq_plan.object_prefix, "Mv_")
        # The PostgreSQL identifier rule does not apply to other engines.
        for dialect in (Dialect.SQLITE, Dialect.MYSQL):
            for prefix in ("1mv_", "mv x_"):
                try:
                    used = normalize_object_prefix(prefix, dialect)
                except ValueError as exc:
                    self.fail(f"{dialect.value} refused {prefix!r}: {exc}")
                self.assertEqual(used, prefix)

    @unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN not set")
    def test_native_pg_uppercase_object_prefix_lifecycle(self) -> None:
        pg = _Pg()
        try:
            conn = pg.connect(path="mv_env, public")
            schema = "mv_env"
            _run(conn, f"CREATE TABLE {schema}.tp (id INT PRIMARY KEY, g INT, v INT)")
            _run(conn, f"INSERT INTO {schema}.tp VALUES (1, 1, 10), (2, 2, 20)")
            conn.commit()
            for prefix in ("Mv_", "MV$x_", "Äb_"):
                with self.subTest(prefix=prefix):
                    mgr = MaterializedViewManager(conn, dialect=Dialect.POSTGRES, object_prefix=prefix)
                    body = f"SELECT g, COUNT(*) AS n FROM {schema}.tp GROUP BY g"
                    mgr.register_view(f"CREATE VIEW v_pfx AS {body};")
                    conn.commit()
                    self.assertEqual(
                        _bag(_run(conn, f"SELECT * FROM {schema}.v_pfx")),
                        _bag(_run(conn, body)),
                    )
                    _run(conn, f"INSERT INTO {schema}.tp VALUES (3, 1, 30)")
                    conn.commit()
                    self.assertEqual(
                        _bag(_run(conn, f"SELECT * FROM {schema}.v_pfx")),
                        _bag(_run(conn, body)),
                    )
                    conn.commit()
                    self.assertEqual(mgr.check_schema_drift()["v_pfx"], "ok")
                    mgr.drop_view("v_pfx")
                    conn.commit()
                    _run(conn, f"DELETE FROM {schema}.tp WHERE id = 3")
                    conn.commit()
        finally:
            pg.close()


class TestUnparsedCommandRefusal(unittest.TestCase):
    """SEM-F10: expression fragments starting with statement keywords such as
    ``replace(...)`` are re-parsed in expression position via ``SELECT <frag>``
    so projections, WHERE predicates, MAX(replace(...)), and UNION branches
    maintain exact live parity, while real unparsed ``sqlglot.exp.Command``
    fallbacks are refused with ``UnsupportedMaterializedViewError``."""

    def test_sqlite_replace_projection_where_aggregate_and_command_refusal(self) -> None:
        import sqlite3
        from collections import Counter
        from matview import Dialect, MaterializedViewManager, UnsupportedMaterializedViewError, generate_materialized_view
        from matview.sql_frontend import parse_sql_ast

        def _bag(rows: List[tuple[Any, ...]]) -> Counter[tuple[tuple[str, Any], ...]]:
            return Counter(tuple((type(v).__name__, v) for v in r) for r in rows)

        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, s TEXT NOT NULL) STRICT;")
            conn.execute("CREATE TABLE u (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, s TEXT NOT NULL) STRICT;")
            conn.execute("INSERT INTO t VALUES (1, 1, 'ab'), (2, 1, 'aa'), (3, 2, 'ba');")
            conn.execute("INSERT INTO u VALUES (10, 1, 'ab'), (11, 2, 'cc');")
            conn.commit()
            mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)

            views = {
                "v_rep_proj": "SELECT id, replace(s, 'a', 'z') AS r FROM t",
                "v_rep_paren": "SELECT id, (replace(s, 'a', 'z')) AS r FROM t",
                "v_rep_where": "SELECT id, s FROM t WHERE replace(s, 'a', 'z') = 'zb'",
                "v_rep_max": "SELECT g, MAX(replace(s, 'a', 'z')) AS mr FROM t GROUP BY g",
                "v_rep_union": (
                    "SELECT id, replace(s, 'a', 'z') AS r FROM t "
                    "UNION SELECT id, replace(s, 'a', 'z') AS r FROM u"
                ),
            }
            for vname, select_sql in views.items():
                try:
                    mgr.register_view(f"CREATE VIEW {vname} AS {select_sql};")
                except UnsupportedMaterializedViewError as exc:
                    self.fail(f"Valid replace() view {vname} was unexpectedly refused: {exc}")

            def _check_all() -> None:
                for vname, select_sql in views.items():
                    got = conn.execute(f"SELECT * FROM {vname}").fetchall()
                    want = conn.execute(select_sql).fetchall()
                    self.assertEqual(_bag(got), _bag(want), (vname, got, want))

            _check_all()
            conn.execute("INSERT INTO t VALUES (4, 2, 'aba'), (5, 3, 'ab');")
            conn.execute("UPDATE t SET s = 'zz' WHERE id = 1;")
            conn.execute("DELETE FROM t WHERE id = 2;")
            conn.execute("INSERT INTO u VALUES (12, 3, 'ac');")
            conn.execute("UPDATE u SET s = 'za' WHERE id = 11;")
            conn.commit()
            _check_all()

            # Rollback must preserve exact parity.
            conn.execute("BEGIN")
            conn.execute("UPDATE t SET s = 'ab' WHERE id = 3;")
            conn.execute("DELETE FROM u WHERE id = 10;")
            conn.rollback()
            _check_all()
        finally:
            conn.close()

        # Real unparsed Command fallbacks must still be refused with UnsupportedMaterializedViewError.
        for bad_sql in ("REPLACE INTO t VALUES (1)", "EXPLAIN QUERY PLAN SELECT 1"):
            with self.assertRaises(UnsupportedMaterializedViewError, msg=bad_sql):
                parse_sql_ast(bad_sql, dialect=Dialect.SQLITE)

        # PostgreSQL: EXISTS (SELECT FROM u) MUST NOT be falsely refused.
        pg_schema = (
            "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL);"
            "CREATE TABLE u (id INT PRIMARY KEY, g INT NOT NULL);"
        )
        plan_pg = generate_materialized_view(
            pg_schema,
            "CREATE VIEW v_pg_exists AS SELECT id, v FROM t WHERE EXISTS (SELECT FROM u WHERE u.g = t.g);",
            dialect=Dialect.POSTGRES,
        )
        self.assertEqual(plan_pg.view_name, "v_pg_exists")

    def test_sqlite_column_named_fetch_registers_under_default_settings(self) -> None:
        """``fetch`` is an unreserved word in SQLite that sqlglot reads alone as a
        ``FETCH`` command: as a column it must register and equal the live view."""
        import sqlite3
        from collections import Counter

        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, fetch INTEGER) STRICT")
            conn.execute("INSERT INTO t VALUES (1, 1, 5), (2, 1, 7), (3, 2, 1)")
            conn.commit()
            mgr = MaterializedViewManager(conn)
            views = {
                "v_max": "SELECT g, MAX(fetch) AS m FROM t GROUP BY g",
                "v_expr": "SELECT g, MAX(fetch) + 1 AS m FROM t GROUP BY g",
                "v_global": "SELECT MAX(fetch) AS m FROM t",
                "v_having": "SELECT g, COUNT(*) AS c FROM t GROUP BY g HAVING MAX(fetch) > 1",
            }
            for vname, body in views.items():
                try:
                    mgr.register_view(f"CREATE VIEW {vname} AS {body}")
                except UnsupportedMaterializedViewError as exc:
                    self.fail(f"Valid view {vname} over a column named fetch was refused: {exc}")
            for dml in (
                "SELECT 1",
                "INSERT INTO t VALUES (4, 2, 9), (5, 3, 0)",
                "UPDATE t SET fetch = 0 WHERE id = 2",
                "UPDATE t SET g = 3, fetch = 8 WHERE id = 1",
                "DELETE FROM t WHERE id = 4",
            ):
                conn.execute(dml)
                conn.commit()
                for vname, body in views.items():
                    got = Counter(conn.execute(f"SELECT * FROM {vname}").fetchall())
                    self.assertEqual(got, Counter(conn.execute(body).fetchall()), (vname, dml))
        finally:
            conn.close()

    def test_mysql_native_replace_views_exact(self) -> None:
        import os
        import uuid
        from collections import Counter
        from urllib.parse import urlparse
        from matview import Dialect, MaterializedViewManager

        dsn = os.environ.get("MYSQL_DSN")
        if not dsn:
            self.skipTest("MYSQL_DSN is not set; native MySQL/MariaDB test only")
        import pymysql

        p = urlparse(dsn)
        db = "mv_rep_" + uuid.uuid4().hex[:10]
        admin = pymysql.connect(
            host=p.hostname or "127.0.0.1",
            port=p.port or 3306,
            user=p.username or "root",
            password=p.password or "",
            autocommit=True,
        )
        try:
            with admin.cursor() as acur:
                acur.execute(f"CREATE DATABASE `{db}`")
            conn = pymysql.connect(
                host=p.hostname or "127.0.0.1",
                port=p.port or 3306,
                user=p.username or "root",
                password=p.password or "",
                database=db,
            )
            try:
                cur = conn.cursor()
                cur.execute("CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, s VARCHAR(32) NOT NULL)")
                cur.execute("CREATE TABLE u (id INT PRIMARY KEY, g INT NOT NULL, s VARCHAR(32) NOT NULL)")
                cur.execute("INSERT INTO t VALUES (1, 1, 'ab'), (2, 1, 'aa'), (3, 2, 'ba')")
                cur.execute("INSERT INTO u VALUES (10, 1, 'ab'), (11, 2, 'cc')")
                conn.commit()

                mgr = MaterializedViewManager(conn, dialect=Dialect.MYSQL, ignore_limitations=True)
                views = {
                    "v_rep_proj": "SELECT id, replace(s, 'a', 'z') AS r FROM t",
                    "v_rep_where": "SELECT id, s FROM t WHERE replace(s, 'a', 'z') = 'zb'",
                    "v_rep_max": "SELECT g, MAX(replace(s, 'a', 'z')) AS mr FROM t GROUP BY g",
                    "v_rep_union": (
                        "SELECT id, replace(s, 'a', 'z') AS r FROM t "
                        "UNION SELECT id, replace(s, 'a', 'z') AS r FROM u"
                    ),
                }
                for vname, select_sql in views.items():
                    mgr.register_view(f"CREATE VIEW {vname} AS {select_sql};")

                def _check_all() -> None:
                    for vname, select_sql in views.items():
                        cur.execute(f"SELECT * FROM {vname}")
                        got = Counter(cur.fetchall())
                        cur.execute(select_sql)
                        want = Counter(cur.fetchall())
                        self.assertEqual(got, want, (vname, got, want))

                _check_all()
                cur.execute("INSERT INTO t VALUES (4, 2, 'aba'), (5, 3, 'ab')")
                cur.execute("UPDATE t SET s = 'zz' WHERE id = 1")
                cur.execute("DELETE FROM t WHERE id = 2")
                cur.execute("INSERT INTO u VALUES (12, 3, 'ac')")
                conn.commit()
                _check_all()
            finally:
                conn.close()
        finally:
            with admin.cursor() as acur:
                acur.execute(f"DROP DATABASE IF EXISTS `{db}`")
            admin.close()


class TestCreateViewColumnListRefusal(unittest.TestCase):
    """CREATE VIEW mv (a, b) AS ... is refused with UnsupportedMaterializedViewError
    and a safe remedy (including views whose ORDER BY/GROUP BY/HAVING references an
    output alias); the remedied view matches the native column-list view (both rows
    and column names)."""

    def test_refuses_create_view_column_list_with_remedy_and_matches_native_view(self) -> None:
        import sqlite3

        schema_sqlite = "CREATE TABLE t (id INTEGER PRIMARY KEY, k INTEGER NOT NULL, v INTEGER NOT NULL) STRICT;"
        schema_srv = "CREATE TABLE t (id INT PRIMARY KEY, k INT NOT NULL, v INT NOT NULL);"
        bad_sql = "CREATE VIEW mv (a, b) AS SELECT k, COUNT(*) FROM t GROUP BY k;"
        for dialect, schema in (
            (Dialect.SQLITE, schema_sqlite),
            (Dialect.POSTGRES, schema_srv),
            (Dialect.MYSQL, schema_srv),
        ):
            with self.subTest(dialect=dialect):
                try:
                    generate_materialized_view(schema, bad_sql, dialect=dialect, ignore_limitations=True)
                except UnsupportedMaterializedViewError as exc:
                    msg = str(exc)
                    self.assertIn("CREATE VIEW column list", msg)
                    self.assertIn("a, b", msg)
                    self.assertIn("Remedy:", msg)
                    self.assertIn("ORDER BY/GROUP BY/HAVING", msg)
                    self.assertIn("FROM (<query>) AS s", msg)
                except Exception as exc:
                    self.fail(
                        f"expected UnsupportedMaterializedViewError, got {type(exc).__name__}: {exc}"
                    )
                else:
                    self.fail("expected UnsupportedMaterializedViewError for CREATE VIEW column list")

        # Independent oracle: create the ORIGINAL column-list views natively on SQLite
        # and compare SELECT * (both column names and rows) against the remedied MVs.
        con = sqlite3.connect(":memory:")
        try:
            con.executescript(
                schema_sqlite
                + "INSERT INTO t VALUES (1, 10, 5), (2, 10, 7), (3, 20, 9), (4, 30, 10);"
                + "CREATE VIEW orig_mv (a, b) AS SELECT k, COUNT(*) FROM t GROUP BY k;"
                + "CREATE VIEW orig_o2 (a) AS SELECT v AS k FROM t ORDER BY k LIMIT 2;"
            )
            con.commit()
            mgr = MaterializedViewManager(con, dialect=Dialect.SQLITE)
            mgr.sync_views([
                "CREATE VIEW mv AS SELECT k AS a, COUNT(*) AS b FROM t GROUP BY k;",
                "CREATE VIEW mv_o2 AS SELECT s.k AS a FROM (SELECT v AS k FROM t ORDER BY k LIMIT 2) AS s;",
            ])

            def _assert_matches(mv_name: str, orig_name: str, order_by: str) -> None:
                c_mv = con.execute(f"SELECT * FROM {mv_name} {order_by}")
                c_orig = con.execute(f"SELECT * FROM {orig_name} {order_by}")
                self.assertEqual(
                    [d[0] for d in c_mv.description],
                    [d[0] for d in c_orig.description],
                    f"{mv_name} column names differ from native {orig_name}",
                )
                self.assertEqual(c_mv.fetchall(), c_orig.fetchall(), f"{mv_name} rows differ from native {orig_name}")

            _assert_matches("mv", "orig_mv", "ORDER BY a")
            _assert_matches("mv_o2", "orig_o2", "")
            for stmt in (
                "INSERT INTO t VALUES (5, 20, 1)",
                "UPDATE t SET k = 10, v = 2 WHERE id = 3",
                "DELETE FROM t WHERE id = 1",
            ):
                con.execute(stmt)
                con.commit()
                _assert_matches("mv", "orig_mv", "ORDER BY a")
                _assert_matches("mv_o2", "orig_o2", "")
            con.execute("INSERT INTO t VALUES (6, 10, 0)")
            con.rollback()
            _assert_matches("mv", "orig_mv", "ORDER BY a")
            _assert_matches("mv_o2", "orig_o2", "")
        finally:
            con.close()


_VALUES_SCHEMA = "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT, s VARCHAR(8), `values` INT)"
# Shapes whose incremental triggers evaluated the call and failed every write (1054),
# and shapes only a full evaluation maintains; ``{f}`` is the function's name.
_VALUES_VIEWS = {
    "proj": "SELECT id, {f}(g) AS x FROM t",
    "str": "SELECT id, {f}(s) AS x, CONCAT_WS('-', s, {f}(s)) AS y FROM t",
    "filter": "SELECT id, g FROM t WHERE {f}(g) IS NULL",
    "agg": "SELECT g, COUNT({f}(v)) AS c, MAX({f}(v)) AS m, COUNT(*) AS n FROM t GROUP BY g",
    "key": "SELECT {f}(g) AS x, COUNT(*) AS n FROM t GROUP BY {f}(g)",
    "union": "SELECT id, g FROM t UNION ALL SELECT id, {f}(g) FROM t",
    "cte": "WITH c AS (SELECT id, {f}(g) AS x FROM t) SELECT id, x FROM c",
    "derived": "SELECT d.id, d.x FROM (SELECT id, {f}(g) AS x FROM t) AS d",
    "limit": "SELECT id, {f}(g) AS x FROM t ORDER BY id LIMIT 2",
    "window": "SELECT id, {f}(v) AS x, SUM(v) OVER (PARTITION BY g) AS w FROM t",
    "distinct": "SELECT DISTINCT {f}(g) AS x FROM t",
    "subquery": "SELECT id FROM t WHERE g IN (SELECT {f}(g) FROM t)",
    # A qualified or quoted column: sqlglot's MySQL reading of VALUES( takes one bare identifier.
    "qualified": "SELECT id, {f}(t.g) AS x FROM t",
    "quoted": "SELECT t.id, {f}(`t`.`s`) AS x, COUNT({f}(`t`.`v`)) OVER () AS c FROM t",
}
# Writes, including the statements where VALUES() has its other meaning.
_VALUES_DML = [
    ["INSERT INTO t VALUES (3, 1, 30, 'c', 3)"],
    ["UPDATE t SET g = 2, v = 11, s = 'z' WHERE id = 1"],
    ["INSERT INTO t VALUES (1, 5, 50, 'u', 1) ON DUPLICATE KEY UPDATE g = VALUES(g), v = VALUES(v)"],
    [
        "INSERT INTO t VALUES (4, 2, 40, 'd', 4), (2, 1, NULL, NULL, 2) "
        "ON DUPLICATE KEY UPDATE g = VALUES(g), v = VALUES(v), s = VALUES(s)"
    ],
    ["REPLACE INTO t VALUES (4, 1, 44, 'r', 4)"],
    ["DELETE FROM t WHERE id = 3"],
    ["DELETE FROM t", "INSERT INTO t VALUES (7, 1, 70, 'g', 7)"],
]
_VALUES_CODE = "VALUES_FUNCTION_FULL_REFRESH"


class TestMysqlValuesFunctionFullRefresh(unittest.TestCase):
    """MySQL VALUES(col) / MariaDB VALUE(col) in a view: kept by the full refresh."""

    def test_the_call_reads_one_column_qualified_or_not(self) -> None:
        from matview.sql_frontend import parse_sql_ast

        for call, shown in (
            ("VALUES(g)", "VALUES(g)"), ("values(t.g)", "VALUES(t.g)"), ("VALUES(`t`.`g`)", "VALUES(`t`.`g`)"),
            ("VALUES(db.t.g)", "VALUES(db.t.g)"), ("VALUES(`values`)", "VALUES(`values`)"),
        ):
            with self.subTest(call=call):
                try:
                    root = parse_sql_ast(f"SELECT id, {call} AS x FROM t", Dialect.MYSQL)
                except sqlglot.errors.ParseError as exc:
                    self.fail(f"{call} did not parse: {exc}")
                calls = [n for n in root.find_all(sqlglot_exp.Anonymous) if str(n.name).upper() == "VALUES"]
                self.assertEqual([n.sql(dialect="mysql") for n in calls], [shown])

    def test_offline_announces_full_refresh_only_for_the_function_call(self) -> None:
        schema = parse_table_schema(_VALUES_SCHEMA + ";", dialect=Dialect.MYSQL)

        mysql = EngineVersion(Dialect.MYSQL, EngineSubdialect.MYSQL, (8, 4, 0))
        mariadb = EngineVersion(Dialect.MYSQL, EngineSubdialect.MARIADB, (11, 8, 0))

        def plan(body: str, engine: EngineVersion) -> Any:
            return generate_materialized_view(
                schema,
                f"CREATE VIEW mv AS {body};",
                dialect=Dialect.MYSQL,
                engine_version=engine,
                ignore_limitations=True,
            )

        def codes(body: str, engine: EngineVersion) -> List[str]:
            return [d.code for d in plan(body, engine).strategy_diagnostics if d.code == _VALUES_CODE]

        for name, body in _VALUES_VIEWS.items():
            with self.subTest(view=name):
                got = plan(body.format(f="VALUES"), mysql)
                self.assertEqual(got.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)
                # Offline, an inlined CTE or derived table reads as
                # "(VALUES ..)" and is announced for its shape instead.
                if name not in ("cte", "derived"):
                    self.assertEqual(codes(body.format(f="VALUES"), mysql), [_VALUES_CODE])
        # Offline, MariaDB's VALUE() has no known result type unless cast.
        for body in (
            _VALUES_VIEWS["filter"].format(f="VALUE"),
            _VALUES_VIEWS["subquery"].format(f="value"),
        ):
            with self.subTest(body=body):
                self.assertEqual(codes(body, mariadb), [_VALUES_CODE])
        message = next(
            d.message
            for d in plan("SELECT id, VALUES(g) AS x FROM t", mysql).strategy_diagnostics
            if d.code == _VALUES_CODE
        )
        self.assertIn("exact result required: falling back to strategy", message)
        for body in (
            "SELECT id, `values` FROM t",  # a column, not a call
            "SELECT id, NULL AS x FROM t",  # the announced remedy
        ):
            with self.subTest(body=body):
                self.assertEqual(plan(body, mysql).strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
                self.assertEqual(codes(body, mysql), [])

    @unittest.skipUnless(MY_DSN, "MYSQL_DSN not set")
    def test_native_views_equal_the_live_view(self) -> None:
        my = _My()
        try:
            conn = my.connect()
            fn = "VALUE" if my.mariadb else "VALUES"
            _run(conn, _VALUES_SCHEMA.replace("TABLE t ", "TABLE w "))
            _run(conn, "DROP TABLE t")
            _run(conn, "RENAME TABLE w TO t")
            _run(conn, "INSERT INTO t VALUES (1, 1, 10, 'a', 1), (2, 2, 20, 'b', 2)")
            _run(conn, f"CREATE VIEW pv AS SELECT id, {fn}(g) AS x FROM t")
            conn.commit()
            bodies = {name: body.format(f=fn) for name, body in _VALUES_VIEWS.items()}
            bodies["plain_view"] = "SELECT id, x FROM pv"
            # The remedy the announcement names.
            bodies["remedy"] = "SELECT id, NULL AS x FROM t"
            for name, body in bodies.items():
                _run(conn, f"CREATE VIEW live_{name} AS {body}")
                plan = my.register(conn, f"mv_{name}", body)
                # MySQL stores VALUES(col) as NULL in a plain view, and announces
                # an inlined CTE or derived table for its shape instead.
                expected = name != "remedy" and (my.mariadb or name not in ("plain_view", "cte", "derived"))
                self.assertEqual(
                    any(d.code == _VALUES_CODE for d in plan.strategy_diagnostics), expected, name
                )

            def check(step: str) -> None:
                for name in bodies:
                    got = _run(conn, f"SELECT * FROM mv_{name}")
                    want = _run(conn, f"SELECT * FROM live_{name}")
                    self.assertEqual(_bag(got), _bag(want), f"{name} after {step}")

            check("populate")
            for statements in _VALUES_DML:
                for statement in statements:
                    _run(conn, statement)
                conn.commit()
                check(statements[-1])
            _run(conn, "UPDATE t SET g = 9")
            conn.rollback()
            check("rollback")
        finally:
            my.close()


class TestLongAggregateHelperColumnNames(unittest.TestCase):
    """Two ~61-character aggregate aliases (or hidden group keys) sharing a prefix
    must produce distinct backing helper columns (__mv_cnt_, __mv_sum_, __mv_sum2_,
    __mv_tcnt_, __mv_grp_) within the engine's identifier limit, so PostgreSQL/MySQL
    identifier truncation never raises DuplicateColumn."""

    def test_offline_long_avg_aliases_produce_distinct_bounded_helper_columns(self) -> None:
        a1 = "a_" + "x" * 57 + "_1"
        a2 = "a_" + "x" * 57 + "_2"
        schema = "CREATE TABLE t (id INT PRIMARY KEY, g INT, v1 INT, v2 INT);"
        view = f"CREATE VIEW mv_avg61 AS SELECT g, AVG(v1) AS {a1}, AVG(v2) AS {a2} FROM t GROUP BY g;"
        for dialect in (Dialect.POSTGRES, Dialect.MYSQL):
            with self.subTest(dialect=dialect.value):
                plan = generate_materialized_view(schema, view, dialect=dialect, ignore_limitations=True)
                self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
                ddl_ast = sqlglot.parse_one(plan.backing_table_ddl, read=dialect.value)
                cols = [cd.name for cd in ddl_ast.find_all(sqlglot.exp.ColumnDef)]
                helpers = [c for c in cols if c.startswith(("__mv_cnt_", "__mv_sum_"))]
                self.assertGreaterEqual(len(helpers), 4)
                for col in helpers:
                    limit = 63 if dialect == Dialect.POSTGRES else 64
                    self.assertLessEqual(len(col.encode("utf-8")), limit, f"{col!r} exceeds {limit} bytes")
                self.assertEqual(len({c[:63] for c in helpers}), len(helpers))

    def test_offline_long_hidden_group_keys_produce_distinct_bounded_columns(self) -> None:
        k1 = "k_" + "x" * 57 + "_1"
        k2 = "k_" + "x" * 57 + "_2"
        schema = f"CREATE TABLE t (id INT PRIMARY KEY, {k1} INT, {k2} INT, v INT);"
        view = f"CREATE VIEW mv_grp61 AS SELECT SUM(v) AS s FROM t GROUP BY {k1}, {k2};"
        for dialect in (Dialect.POSTGRES, Dialect.MYSQL):
            with self.subTest(dialect=dialect.value):
                plan = generate_materialized_view(schema, view, dialect=dialect, ignore_limitations=True)
                ddl_ast = sqlglot.parse_one(plan.backing_table_ddl, read=dialect.value)
                cols = [cd.name for cd in ddl_ast.find_all(sqlglot.exp.ColumnDef)]
                grp = [c for c in cols if c.startswith("__mv_grp_")]
                self.assertEqual(len(grp), 2, cols)
                limit = 63 if dialect == Dialect.POSTGRES else 64
                for col in grp:
                    self.assertLessEqual(len(col.encode("utf-8")), limit, f"{col!r} exceeds {limit} bytes")
                self.assertEqual(len({c[:63] for c in grp}), 2, grp)

    def test_offline_helper_col_preserves_63_byte_pg_and_avoids_bounded_verbatim_pk_collision(self) -> None:
        import hashlib

        # 1) A 63-byte PG helper name (__mv_cnt_ [9] + 52-char alias + _1 [2] = 63 bytes) stays verbatim.
        a52 = "a" * 52
        plan52 = generate_materialized_view(
            "CREATE TABLE t (id INT PRIMARY KEY, g INT, v INT);",
            f"CREATE VIEW mv_avg52 AS SELECT g, AVG(v) AS {a52} FROM t GROUP BY g;",
            dialect=Dialect.POSTGRES,
            ignore_limitations=True,
        )
        ddl52 = sqlglot.parse_one(plan52.backing_table_ddl, read="postgres")
        cols52 = [cd.name for cd in ddl52.find_all(sqlglot.exp.ColumnDef)]
        self.assertIn(f"__mv_cnt_{a52}_1", cols52)
        self.assertIn(f"__mv_sum_{a52}_2", cols52)

        # 2) A bounded hidden PK name cannot collide with another key's verbatim hidden name.
        p = "x" * 61
        h = hashlib.sha1(p.encode("utf-8")).hexdigest()[:8]
        q = "x" * 46 + "_" + h  # len("__mv_pk_" + q) == 63 on PG
        schema = f"CREATE TABLE tp ({p} INT NOT NULL, {q} INT NOT NULL, val INT, PRIMARY KEY ({p}, {q}));"
        view = "CREATE VIEW mv_pk AS SELECT val FROM tp;"
        for dialect in (Dialect.POSTGRES, Dialect.SQLITE):
            with self.subTest(dialect=dialect.value):
                plan = generate_materialized_view(schema, view, dialect=dialect, ignore_limitations=True)
                ddl = sqlglot.parse_one(plan.backing_table_ddl, read=dialect.value)
                cols = [cd.name for cd in ddl.find_all(sqlglot.exp.ColumnDef)]
                self.assertEqual(len(cols), len({c.lower() for c in cols}), cols)
                self.assertIn(f"__mv_pk_{q}", cols)

    # Boundary alias lengths: "__mv_cnt_" (9) + alias + "_N" is exactly 63 bytes for a 52-character alias, the
    # 10-byte prefixes ("__mv_sum2_", "__mv_tcnt_") at 51.
    _ALIAS_LENGTHS = (20, 40, 50, 51, 52, 53, 54, 70)

    @staticmethod
    def _columns_of(plan: Any) -> list[list[str]]:
        """The column names of each table of the plan (the backing table, then the auxiliary ones)."""
        out = []
        for ddl in (plan.backing_table_ddl, *plan.auxiliary_table_ddls):
            ast = sqlglot.parse_one(ddl, read=plan.dialect.value)
            out.append([cd.name for cd in ast.find_all(sqlglot.exp.ColumnDef)])
        return out

    def _check_helper_names(self, plan: Any, limit: int, aliases: dict[str, tuple[str, ...]], label: str) -> None:
        """Every helper column fits the engine's limit, no two columns of a table collide, and a helper derived
        from an alias keeps the alias whole when the name fits (it is only hashed when it must be). Aliases start
        with a letter of their own, so the helpers derived from one are the columns that start with the prefix and
        that letter."""
        tables = self._columns_of(plan)
        for cols in tables:
            lowered = [c.lower() for c in cols]
            self.assertEqual(len(lowered), len(set(lowered)), (label, cols))
            for col in cols:
                if col.startswith("__mv_"):
                    self.assertLessEqual(len(col.encode("utf-8")), limit, (label, col))
        flat = [c for cols in tables for c in cols]
        for alias, prefixes in aliases.items():
            for prefix in prefixes:
                derived = [c for c in flat if c.startswith(f"{prefix}{alias[0]}")]
                if not derived:
                    continue
                if len(f"{prefix}{alias}_9") <= limit:
                    self.assertTrue(any(c.startswith(f"{prefix}{alias}_") for c in derived), (label, prefix, alias, derived))
                else:
                    self.assertFalse(any(alias in c for c in derived), (label, prefix, alias, derived))

    def test_offline_every_helper_column_is_bounded_and_collision_free_in_every_aggregate_shape(self) -> None:
        """Counters, sums, squared sums, boolean counters and hidden group keys, in a single-table, a join and
        a UNION ALL view, with aliases around the identifier limit and two aliases that share their first 60
        bytes: PostgreSQL (63 bytes) and MySQL (64) keep what fits, hash what does not, and never collide."""
        schema = (
            "CREATE TABLE t (id INT PRIMARY KEY, g INT, h INT, b BOOLEAN, v1 INT, v2 INT);"
            "CREATE TABLE u (id INT PRIMARY KEY, g INT, w INT, bb BOOLEAN);"
        )
        pg_shapes = {
            "single": ("SELECT g, AVG(v1) AS {a}, BOOL_AND(b) AS {b}, COUNT(v1) AS {c}, SUM(v2) AS {s} FROM t GROUP BY g", ()),
            "join": (
                "SELECT t.g, AVG(u.w) AS {a}, VAR_POP(u.w) AS {v}, BOOL_OR(u.bb) AS {b}, COUNT(u.w) AS {c}, SUM(u.w) AS {s} "
                "FROM t JOIN u ON t.id = u.id GROUP BY t.g",
                ("sum2",),
            ),
            "union": (
                "SELECT g, AVG(v) AS {a}, VAR_POP(v) AS {v}, BOOL_AND(b) AS {b}, COUNT(v) AS {c}, SUM(v) AS {s} "
                "FROM (SELECT g, v1 AS v, b FROM t UNION ALL SELECT g, w, bb FROM u) x GROUP BY g",
                ("sum2",),
            ),
        }
        mysql_shapes = {
            "single": ("SELECT g, AVG(v1) AS {a}, COUNT(v2) AS {c}, SUM(v2) AS {s} FROM t GROUP BY g", ()),
            "join": ("SELECT t.g, AVG(u.w) AS {a}, COUNT(u.w) AS {c}, SUM(u.w) AS {s} FROM t JOIN u ON t.id = u.id GROUP BY t.g", ()),
        }
        for dialect, limit, shapes in ((Dialect.POSTGRES, 63, pg_shapes), (Dialect.MYSQL, 64, mysql_shapes)):
            for shape, (body, _expects) in shapes.items():
                for length in self._ALIAS_LENGTHS:
                    with self.subTest(dialect=dialect.value, shape=shape, alias_length=length):
                        names = {k: k + "x" * (length - 1) for k in "avbcs"}
                        view = f"CREATE VIEW mv AS {body.format(**names)};"
                        plan = generate_materialized_view(
                            schema, view, dialect=dialect, ignore_limitations=True,
                            accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"],
                        )
                        self._check_helper_names(
                            plan, limit,
                            {
                                names[k]: ("__mv_cnt_", "__mv_sum_", "__mv_sum2_", "__mv_tcnt_")
                                for k in "avbcs"
                            },
                            f"{dialect.value}/{shape}/{length}",
                        )
                        if length in (52, 70):  # a hashed name is a pure function of its stem
                            again = generate_materialized_view(
                                schema, view, dialect=dialect, ignore_limitations=True,
                                accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"],
                            )
                            self.assertEqual(plan.backing_table_ddl, again.backing_table_ddl)
                            self.assertEqual(plan.trigger_ddls, again.trigger_ddls)

    def test_offline_aliases_sharing_their_first_60_bytes_get_distinct_helpers_in_every_shape(self) -> None:
        schema = (
            "CREATE TABLE t (id INT PRIMARY KEY, g INT, v1 INT, v2 INT, b BOOLEAN);"
            "CREATE TABLE u (id INT PRIMARY KEY, g INT, w INT, bb BOOLEAN);"
        )
        stem = "x" * 60
        bodies = (
            "SELECT g, AVG(v1) AS {a}1, AVG(v2) AS {a}2, COUNT(v1) AS {a}3, SUM(v2) AS {a}4, BOOL_AND(b) AS {a}5, BOOL_OR(b) AS {a}6 FROM t GROUP BY g",
            "SELECT t.g, AVG(u.w) AS {a}1, AVG(t.v1) AS {a}2, VAR_POP(u.w) AS {a}3, COUNT(u.w) AS {a}4, SUM(u.w) AS {a}5, "
            "BOOL_AND(u.bb) AS {a}6 FROM t JOIN u ON t.id = u.id GROUP BY t.g",
            "SELECT g, AVG(v) AS {a}1, AVG(v) AS {a}2, VAR_POP(v) AS {a}3, COUNT(v) AS {a}4, SUM(v) AS {a}5, BOOL_AND(b) AS {a}6 "
            "FROM (SELECT g, v1 AS v, b FROM t UNION ALL SELECT g, w, bb FROM u) x GROUP BY g",
        )
        for body in bodies:
            with self.subTest(body=body[:40]):
                plan = generate_materialized_view(
                    schema, f"CREATE VIEW mv AS {body.format(a=stem)};", dialect=Dialect.POSTGRES,
                    ignore_limitations=True, accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"],
                )
                self._check_helper_names(plan, 63, {}, "shared prefix")
                helpers = [c for cols in self._columns_of(plan) for c in cols if c.startswith("__mv_") and stem[:20] in c]
                self.assertGreaterEqual(len(helpers), 4, helpers)

    @staticmethod
    def _hidden_key_sources(plan: Any, dialect: Dialect) -> dict[str, str]:
        """hidden backing column -> the base column its initial population copies into it."""
        insert = sqlglot.parse_one(plan.initial_populate_sqls[0], read=dialect.value)
        targets = [c.name for c in insert.this.expressions]
        sources = [e.name for e in insert.expression.expressions]
        return {t: src for t, src in zip(targets, sources) if t.startswith("__mv_pk_")}

    def test_offline_hidden_primary_key_columns_are_bounded_distinct_and_never_a_view_column(self) -> None:
        """A projection view that does not select its primary key keeps it in hidden __mv_pk_<column> columns. A name
        too long for the engine is hashed; the hashed form of one key must not equal the kept form of another key
        or a column the view selects, and a view column spelled like a hidden name pushes the hidden one aside."""
        import hashlib

        for dialect, limit in ((Dialect.POSTGRES, 63), (Dialect.MYSQL, 64), (Dialect.SQLITE, None)):
            with self.subTest(dialect=dialect.value):
                long_key = "x" * 61
                digest = hashlib.sha1(long_key.encode("utf-8")).hexdigest()[:8]
                # the hashed spelling of long_key as a key of its own: "__mv_pk_" + "x" * (limit - 17) + "_" + digest
                clash = "x" * ((limit or 63) - 8 - 9) + "_" + digest
                cases = {
                    "bounded form of one key equals the kept name of another":
                        (f"CREATE TABLE tp ({long_key} INT NOT NULL, {clash} INT NOT NULL, val INT, PRIMARY KEY ({long_key}, {clash}));",
                         "SELECT val FROM tp", ()),
                    "a view column spelled like the hidden name":
                        ("CREATE TABLE tp (k INT NOT NULL, k2 INT NOT NULL, val INT, PRIMARY KEY (k, k2));",
                         "SELECT val AS __mv_pk_k FROM tp", ("__mv_pk_k",)),
                    "two view columns spelled like the first hidden candidates":
                        ("CREATE TABLE tp (k INT NOT NULL, val INT, PRIMARY KEY (k));",
                         "SELECT val AS __mv_pk_k, val AS __mv_pk_k_1 FROM tp", ("__mv_pk_k", "__mv_pk_k_1")),
                    "the retry name of one hidden key is the kept name of another":
                        ("CREATE TABLE tp (k INT NOT NULL, k_1 INT NOT NULL, val INT, PRIMARY KEY (k, k_1));",
                         "SELECT val AS __mv_pk_k FROM tp", ("__mv_pk_k",)),
                    "a selected key column is its own key":
                        ("CREATE TABLE tp (k INT NOT NULL, j INT NOT NULL, val INT, PRIMARY KEY (k, j));",
                         "SELECT k AS kk, val FROM tp", ()),
                    "a long key whose hidden name needs a suffix":
                        (f"CREATE TABLE tp ({long_key} INT NOT NULL, val INT, PRIMARY KEY ({long_key}));",
                         f"SELECT val AS __mv_pk_{long_key} FROM tp", (f"__mv_pk_{long_key}",)),
                }
                for label, (schema, view, user_aliases) in cases.items():
                    with self.subTest(case=label):
                        plan = generate_materialized_view(
                            schema, f"CREATE VIEW mv_pk AS {view};", dialect=dialect, ignore_limitations=True
                        )
                        cols = self._columns_of(plan)[0]
                        lowered = [c.lower() for c in cols]
                        self.assertEqual(len(lowered), len(set(lowered)), cols)
                        hidden = [c for c in cols if c.startswith("__mv_pk_") and c not in user_aliases]
                        if limit is not None:
                            self.assertTrue(all(len(c.encode("utf-8")) <= limit for c in cols if c not in user_aliases), cols)
                        if label.startswith("a selected key"):
                            self.assertEqual([c for c in hidden if c != "__mv_pk_j"], [], cols)
                            self.assertIn("__mv_pk_j", cols)
                        elif label.startswith("the retry name"):
                            sources = self._hidden_key_sources(plan, dialect)
                            self.assertEqual(sources, {"__mv_pk_k": "val", "__mv_pk_k_1": "k_1", "__mv_pk_k_2": "k"})
                        elif label.startswith("two view"):
                            self.assertIn("__mv_pk_k_2", cols)
                        elif label.startswith("a view column"):
                            self.assertIn("__mv_pk_k_1", cols)
                            self.assertIn("__mv_pk_k2", cols)
                        elif label.startswith("bounded form"):
                            self.assertEqual(len(hidden), 2, cols)
                            kept = [c for c in hidden if c == f"__mv_pk_{clash}"]
                            self.assertEqual(len(kept), 1, (hidden, "the key that fits keeps its spelling"))
                            if limit is not None:
                                sources = self._hidden_key_sources(plan, dialect)
                                self.assertEqual(sources[f"__mv_pk_{clash}"], clash, sources)
                                self.assertEqual(sorted(sources.values()), sorted([long_key, clash]), sources)

    @unittest.skipUnless(PG_DSN, "POSTGRES_DSN not set")
    def test_native_pg_long_avg_aliases_register_and_maintain_exact(self) -> None:
        pg = _Pg()
        a1 = "a_" + "x" * 57 + "_1"
        a2 = "a_" + "x" * 57 + "_2"
        k1 = "k_" + "x" * 57 + "_1"
        k2 = "k_" + "x" * 57 + "_2"
        try:
            conn = pg.connect(path="mv_env")
            _run(conn, "CREATE TABLE t_avg (id INT PRIMARY KEY, g INT, v1 INT, v2 INT)")
            _run(conn, "CREATE TABLE d_avg (id INT PRIMARY KEY, g INT, k INT)")
            _run(conn, "INSERT INTO t_avg VALUES (1, 1, 10, 20), (2, 1, 30, 40), (3, 2, 5, 15)")
            _run(conn, "INSERT INTO d_avg VALUES (1, 1, 100), (2, 2, 200)")
            _run(conn, f"CREATE TABLE t_grp (id INT PRIMARY KEY, {k1} INT, {k2} INT, v INT)")
            _run(conn, "INSERT INTO t_grp VALUES (1, 1, 1, 10), (2, 1, 2, 20), (3, 1, 1, 30)")
            conn.commit()

            views = {
                "single": f"SELECT g, AVG(v1) AS {a1}, AVG(v2) AS {a2} FROM t_avg GROUP BY g",
                "join": f"SELECT d_avg.k, AVG(t_avg.v1) AS {a1}, AVG(t_avg.v2) AS {a2} FROM t_avg JOIN d_avg ON d_avg.g = t_avg.g GROUP BY d_avg.k",
                # Unselected long group keys become hidden __mv_grp_ columns.
                "hidden_grp": f"SELECT SUM(v) AS s FROM t_grp GROUP BY {k1}, {k2}",
            }
            for name, body in views.items():
                _run(conn, f"CREATE VIEW live_{name} AS {body}")
                conn.commit()
                pg.register(conn, f"mv_{name}", body)

            def check(step: str) -> None:
                for name in views:
                    got = _run(conn, f"SELECT * FROM mv_{name}")
                    want = _run(conn, f"SELECT * FROM live_{name}")
                    self.assertEqual(_bag(got), _bag(want), f"{name} after {step}")

            check("populate")
            _run(conn, "INSERT INTO t_avg VALUES (4, 1, 50, NULL), (5, 2, 25, 35)")
            _run(conn, "INSERT INTO t_grp VALUES (4, 2, 1, 5), (5, 1, 2, 7)")
            conn.commit()
            check("insert")
            _run(conn, "UPDATE t_avg SET v1 = 100, v2 = 200 WHERE id = 1")
            _run(conn, f"UPDATE t_grp SET {k2} = 3, v = 11 WHERE id = 1")
            conn.commit()
            check("update")
            _run(conn, "DELETE FROM t_avg WHERE id = 2")
            _run(conn, "DELETE FROM t_grp WHERE id = 2")
            conn.commit()
            check("delete")
            _run(conn, "INSERT INTO t_avg VALUES (6, 2, 999, 999)")
            _run(conn, "INSERT INTO t_grp VALUES (6, 9, 9, 999)")
            conn.rollback()
            check("rollback")
        finally:
            pg.close()



class _FakePgCur:
    """The two statements identifier canonicalization sends, answered like a server whose identifiers are cut
    to `max_len` bytes (at a character boundary unless `trunc_fn` says otherwise)."""

    def __init__(self, conn: "_FakePgConn") -> None:
        self.conn = conn
        self.rows: list[tuple[Any, ...]] = []

    def execute(self, sql: str, params: Any = None) -> None:
        if "max_identifier_length" in sql:
            self.conn.asked += 1
            if self.conn.fail_first and self.conn.asked == 1:
                raise RuntimeError("cannot read")
            self.rows = [(self.conn.max_len,)]
        elif "::name::text" in sql:
            self.rows = [(v, self.conn.trunc_fn(v)) for v in params[0]]

    def fetchone(self) -> tuple[Any, ...] | None:
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self.rows)

    def close(self) -> None:
        pass


class _FakePgConn:
    __module__ = "psycopg2.extensions"
    autocommit = True

    def __init__(self, max_len: int = 63, trunc_fn: Any = None, fail_first: bool = False) -> None:
        self.max_len, self.fail_first, self.asked = max_len, fail_first, 0
        self.trunc_fn = trunc_fn or (lambda v: v.encode("utf-8")[:max_len].decode("utf-8", errors="ignore"))

    def cursor(self) -> _FakePgCur:
        return _FakePgCur(self)


class _ProbeCur:
    def __init__(self, conn: "_ProbePgConn") -> None:
        self.conn = conn
        self.row: Any = None
        self.rows: list[Any] = []

    def execute(self, sql: str, params: Any = None) -> None:
        self.conn.log.append(sql if params is None else (sql, params))
        if not getattr(self.conn, "autocommit", False):
            self.conn.in_transaction = True  # a driver that is not autocommit begins a transaction at its first statement
        if self.conn.fail_on and self.conn.fail_on in sql:
            raise RuntimeError("probe failed")
        if "max_identifier_length" in sql:
            self.row = self.conn.max_len_row
        elif "::name::text" in sql:
            self.rows = [(v, self.conn.spell(v)) for v in params[0]]

    def fetchone(self) -> Any:
        return self.row

    def fetchall(self) -> Any:
        return self.rows

    def close(self) -> None:
        self.conn.closed += 1


class _ProbePgConn:
    """A PostgreSQL connection that records every statement the identifier probes send, and fails on demand."""

    __module__ = "psycopg2.extensions"

    def __init__(self, *, autocommit: bool, in_transaction: bool = False, fail_on: str = "", max_len_row: Any = (63,)) -> None:
        self.autocommit = autocommit
        self.in_transaction = in_transaction
        self.fail_on = fail_on
        self.max_len_row = max_len_row
        self.log: list[Any] = []
        self.closed = 0
        self.rolled_back = 0
        self.spell = lambda v: v[:63]

    def cursor(self) -> _ProbeCur:
        return _ProbeCur(self)

    def rollback(self) -> None:
        self.rolled_back += 1
        self.in_transaction = False


class _HelperNameHost:
    """Just what `_bound_helper_col` reads of a compiler: the dialect."""

    def __init__(self, dialect: Dialect) -> None:
        self.dialect = dialect

    from matview.dialects.base import DialectBaseMixin as _Mixin

    _bound_helper_col = _Mixin._bound_helper_col
    _bounded_ident = _Mixin._bounded_ident


class TestBoundHelperColumnName(unittest.TestCase):
    """A helper column name is kept as it is when it fits the engine's identifier limit (63 bytes PostgreSQL,
    64 MySQL/MariaDB, none SQLite) and is otherwise shortened to a name that fits and tells long names apart."""

    LIMITS = ((Dialect.POSTGRES, 63), (Dialect.MYSQL, 64))

    def test_offline_a_name_that_fits_is_kept_and_one_byte_more_is_shortened(self) -> None:
        for dialect, limit in self.LIMITS:
            host = _HelperNameHost(dialect)
            fits = "x" * (limit - len("__mv_cnt_") - len("_1"))
            with self.subTest(dialect=dialect.value):
                self.assertEqual(host._bound_helper_col("__mv_cnt_", fits, "_1"), f"__mv_cnt_{fits}_1")
                self.assertEqual(len(f"__mv_cnt_{fits}_1"), limit)
                over = host._bound_helper_col("__mv_cnt_", fits + "x", "_1")
                self.assertNotEqual(over, f"__mv_cnt_{fits}x_1")
                self.assertLessEqual(len(over), limit)
                self.assertTrue(over.startswith("__mv_cnt_") and over.endswith("_1"), over)
                # the limit counts bytes: 9 + 2 * 26 + 2 = 63 bytes fit in both, 9 + 2 * 27 + 2 = 65 in neither
                kept = "__mv_sum_" + "\u00e9" * 26 + "_1"
                self.assertEqual(host._bound_helper_col("__mv_sum_", "\u00e9" * 26, "_1"), kept)
                cut = host._bound_helper_col("__mv_sum_", "\u00e9" * 27, "_1")
                self.assertNotEqual(cut, "__mv_sum_" + "\u00e9" * 27 + "_1")
                self.assertLessEqual(len(cut.encode("utf-8")), limit)

    def test_offline_a_name_is_bounded_by_the_limit_it_is_given(self) -> None:
        host = _HelperNameHost(Dialect.POSTGRES)
        self.assertEqual(host._bound_helper_col("__mv_a_", "abcdef", "", max_len=13), "__mv_a_abcdef")
        short = host._bound_helper_col("__mv_a_", "abcdefg", "", max_len=13)
        self.assertLessEqual(len(short), 13)
        self.assertNotEqual(short, "__mv_a_abcdefg")
        # a limit that is not the dialect's wins in both directions
        self.assertEqual(_HelperNameHost(Dialect.SQLITE)._bound_helper_col("__mv_a_", "abcdef", "", max_len=13), "__mv_a_abcdef")
        self.assertLessEqual(len(_HelperNameHost(Dialect.SQLITE)._bound_helper_col("__mv_a_", "abcdefg", "", max_len=13)), 13)
        self.assertEqual(_HelperNameHost(Dialect.MYSQL)._bound_helper_col("__mv_a_", "x" * 80, "", max_len=200), "__mv_a_" + "x" * 80)

    def test_offline_sqlite_never_shortens_a_helper_name(self) -> None:
        name = "y" * 300
        self.assertEqual(_HelperNameHost(Dialect.SQLITE)._bound_helper_col("__mv_cnt_", name, "_1"), f"__mv_cnt_{name}_1")

    def test_offline_names_that_share_a_long_prefix_stay_distinct(self) -> None:
        for dialect, limit in self.LIMITS:
            host = _HelperNameHost(dialect)
            names = {host._bound_helper_col("__mv_cnt_", "z" * 70 + str(i), "_1") for i in range(50)}
            with self.subTest(dialect=dialect.value):
                self.assertEqual(len(names), 50)
                self.assertTrue(all(len(n) <= limit for n in names))


class TestUnprojectedGroupKeyColumns(unittest.TestCase):
    """A GROUP BY key the view does not select is stored in a ``__mv_grp_`` column named after the key."""

    SCHEMA = 'CREATE TABLE t (id INT PRIMARY KEY, g INT, h INT, "a.b" INT, "x y" INT);'

    def test_offline_the_column_is_named_after_the_key_as_written(self) -> None:
        import sqlglot

        cases = {
            "g": ["__mv_grp_g"],
            "t.g": ["__mv_grp_t_g"],
            '"a.b"': ["__mv_grp_a_b"],
            't."a.b"': ["__mv_grp_t__a_b"],
            '"x y"': ["__mv_grp_x y"],
            "g + h": ["__mv_grp_g___h"],
            "g, h": ["__mv_grp_g", "__mv_grp_h"],
            "upper(cast(g as text))": ["__mv_grp_upper_cast_g_as_text"],
        }
        for dialect in ("postgres:17", "mysql:8.4"):
            for key, want in cases.items():
                with self.subTest(dialect=dialect, key=key), warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    my = dialect.startswith("mysql")
                    view = f"CREATE VIEW v AS SELECT COUNT(*) AS n FROM t GROUP BY {key};"
                    plan = generate_materialized_view(
                        self.SCHEMA, view.replace('"', "`") if my else view, dialect=dialect, ignore_limitations=True
                    )
                    ddl = sqlglot.parse_one(plan.backing_table_ddl, read=dialect.split(":")[0])
                    got = [c.name for c in ddl.find_all(sqlglot.exp.ColumnDef) if c.name not in ("n", "__mv_pk")]
                    self.assertEqual(got, want)

    def test_offline_a_key_the_view_selects_is_stored_under_the_name_it_selects_it_by(self) -> None:
        import sqlglot

        for dialect in ("postgres:17", "mysql:8.4"):
            for select_key, group_key in (("g AS k", "g"), ("t.g AS k", "t.g"), ("g AS k", "t.g")):
                with self.subTest(dialect=dialect, key=group_key), warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    plan = generate_materialized_view(
                        self.SCHEMA,
                        f"CREATE VIEW v AS SELECT {select_key}, COUNT(*) AS n FROM t GROUP BY {group_key};",
                        dialect=dialect,
                        ignore_limitations=True,
                    )
                    ddl = sqlglot.parse_one(plan.backing_table_ddl, read=dialect.split(":")[0])
                    self.assertEqual([c.name for c in ddl.find_all(sqlglot.exp.ColumnDef)][:2], ["__mv_pk", "k"])

    def test_offline_mysql_groups_by_a_column_or_a_literal_as_it_is_and_by_a_canonical_key_otherwise(self) -> None:
        plain = ("g", "t.g", "'x'", "g, h", "'x', g")
        canonical = ("g + 1", "UPPER(CAST(g AS CHAR))", "g, h + 1", "'x', g + 1", "'x' || 'y'")
        for keys, is_canonical in ((plain, False), (canonical, True)):
            for key in keys:
                with self.subTest(key=key), warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    plan = generate_materialized_view(
                        self.SCHEMA,
                        f"CREATE VIEW v AS SELECT COUNT(*) AS n FROM t GROUP BY {key};",
                        dialect="mysql:8.4",
                        ignore_limitations=True,
                    )
                    sql = plan.initial_populate_sqls[0]
                    group_by = sql[sql.upper().rindex("GROUP BY"):]
                    self.assertEqual("CONCAT_WS" in group_by, is_canonical, group_by)


class TestSqliteStrictCounterNames(unittest.TestCase):
    def test_offline_the_counters_the_planner_maintains_by_one_are_strict_integers_and_nothing_else_is(self) -> None:
        from matview.dialects.base import DialectBaseMixin

        is_counter = DialectBaseMixin._is_sqlite_strict_counter_col
        for name in ("__mv_row_count", "__MV_ROW_COUNT", "__mv_fold_dirty", "__mv_ref_cnt", "__mv_global_id", "__mv_branch_id", "__ref_cnt",
                     "__mv_cnt_a", "__mv_acnt_1", "__mv_tcnt_x", "__MV_CNT_A"):
            with self.subTest(name):
                self.assertTrue(is_counter(name))
        for name in ("n", "__mv_sum_a", "__mv_cnt", "mv_cnt_a", "x__mv_cnt_a", "__mv_row_counts", "__mv_m2_a", "cnt"):
            with self.subTest(name):
                self.assertFalse(is_counter(name))


class _SlottedPgConn:
    """A connection object that cannot be weakly referenced (a C extension type, a ``__slots__`` wrapper)."""

    __module__ = "psycopg2.extensions"
    __slots__ = ("autocommit", "in_transaction", "fail_on", "max_len_row", "log", "closed", "rolled_back", "spell")

    def __init__(self) -> None:
        self.autocommit, self.in_transaction, self.fail_on, self.max_len_row = True, False, "", (63,)
        self.log: list[Any] = []
        self.closed = self.rolled_back = 0
        self.spell = lambda v: v[:63]

    def cursor(self) -> _ProbeCur:
        return _ProbeCur(self)  # type: ignore[arg-type]


class _MysqlProbeConn(_ProbePgConn):
    __module__ = "pymysql.connections"


class TestPgIdentifierProbes(unittest.TestCase):
    """What the probes that ask a PostgreSQL server for its identifier spelling send, and what they leave behind."""

    SAVEPOINT, ROLLBACK_TO, RELEASE = "SAVEPOINT __mv_canon_ident", "ROLLBACK TO SAVEPOINT __mv_canon_ident", "RELEASE SAVEPOINT __mv_canon_ident"
    MAX_LEN = "SELECT current_setting('max_identifier_length')::int"

    def _max_len(self, conn: Any) -> Any:
        from matview.binding import _postgres

        return _postgres._server_max_identifier_length(conn)

    def test_offline_the_length_is_read_inside_a_savepoint_unless_the_connection_is_autocommit_and_idle(self) -> None:
        for autocommit, in_tx, guarded in ((False, False, True), (True, True, True), (True, False, False), (False, True, True)):
            with self.subTest(autocommit=autocommit, in_transaction=in_tx):
                conn = _ProbePgConn(autocommit=autocommit, in_transaction=in_tx)
                self.assertEqual(self._max_len(conn), 63)
                self.assertEqual(conn.log, [self.SAVEPOINT, self.MAX_LEN, self.RELEASE] if guarded else [self.MAX_LEN])
                self.assertEqual(conn.closed, 1)

    def test_offline_a_caller_that_was_idle_is_left_idle_and_one_in_a_transaction_is_left_in_it(self) -> None:
        for autocommit, in_tx, rolled_back in ((False, False, 1), (False, True, 0), (True, False, 0)):
            with self.subTest(autocommit=autocommit, in_transaction=in_tx):
                conn = _ProbePgConn(autocommit=autocommit, in_transaction=in_tx)
                self._max_len(conn)
                self.assertEqual(conn.rolled_back, rolled_back)
                self.assertEqual(conn.in_transaction, in_tx)

    def test_offline_a_connection_that_cannot_be_weakly_referenced_is_asked_every_time(self) -> None:
        conn = _SlottedPgConn()
        self.assertEqual([self._max_len(conn), self._max_len(conn)], [63, 63])
        self.assertEqual(conn.log, [self.MAX_LEN, self.MAX_LEN])

    def test_offline_a_connection_that_does_not_say_it_is_autocommit_is_guarded(self) -> None:
        from matview.binding import _postgres

        for probe in (
            lambda conn: self._max_len(conn),
            lambda conn: _postgres._server_identifier_spellings(conn, ["abc"]),
        ):
            conn = _ProbePgConn(autocommit=True)
            del conn.autocommit
            probe(conn)
            self.assertEqual(conn.log[0], self.SAVEPOINT)
            self.assertEqual(conn.log[-1], self.RELEASE)

    def test_offline_nothing_is_sent_to_a_connection_that_is_not_postgresql_and_nothing_is_asked_without_identifiers(self) -> None:
        from matview.binding import pg_canonicalize_identifier as one, pg_canonicalize_overlong_identifiers as canon

        other = _MysqlProbeConn(autocommit=True)
        long_sql = f"SELECT {'n' * 90} FROM t"
        self.assertEqual(canon(other, long_sql), long_sql)
        self.assertEqual(one(other, "n" * 90), "n" * 90)
        self.assertEqual(other.log, [])
        quiet = _ProbePgConn(autocommit=True)
        for sql in ("SELECT 1", "SELECT 1;;", ";", "VALUES (1)"):
            self.assertEqual(canon(quiet, sql), sql)
        self.assertEqual(quiet.log, [], "no identifier: no reason to ask the server anything")
        # an empty statement between two others is not a statement to read
        busy = _ProbePgConn(autocommit=True, max_len_row=(8,))
        busy.spell = lambda v: v[:8]
        self.assertEqual(canon(busy, "SELECT abcdefghijkl FROM t;;SELECT 1"), "SELECT abcdefgh FROM t;;SELECT 1")

    def test_offline_the_length_a_server_reports_is_used_and_an_empty_answer_means_the_default(self) -> None:
        for row, want in (((31,), 31), (("127",), 127), ((None,), 63), (None, 63), ((), 63)):
            with self.subTest(row=row):
                conn = _ProbePgConn(autocommit=True, max_len_row=row)
                self.assertEqual(self._max_len(conn), want)

    def test_offline_a_failed_read_rolls_back_to_the_savepoint_is_not_cached_and_is_retried(self) -> None:
        conn = _ProbePgConn(autocommit=False, fail_on="max_identifier_length")
        self.assertIsNone(self._max_len(conn))
        self.assertEqual(conn.log, [self.SAVEPOINT, self.MAX_LEN, self.ROLLBACK_TO, self.RELEASE])
        self.assertEqual(conn.closed, 1)
        conn.fail_on = ""
        conn.log.clear()
        self.assertEqual(self._max_len(conn), 63)
        self.assertEqual(conn.log, [self.SAVEPOINT, self.MAX_LEN, self.RELEASE])
        unguarded = _ProbePgConn(autocommit=True, fail_on="max_identifier_length")
        self.assertIsNone(self._max_len(unguarded))
        self.assertEqual(unguarded.log, [self.MAX_LEN])

    def test_offline_a_failing_rollback_does_not_hide_the_failed_read(self) -> None:
        conn = _ProbePgConn(autocommit=False, fail_on="SAVEPOINT __mv_canon_ident")
        # every savepoint statement fails: the read is abandoned without raising
        self.assertIsNone(self._max_len(conn))
        self.assertEqual(conn.closed, 1)

    def test_offline_the_length_is_asked_once_per_connection_and_not_shared_between_connections(self) -> None:
        first, second = _ProbePgConn(autocommit=True, max_len_row=(31,)), _ProbePgConn(autocommit=True, max_len_row=(255,))
        self.assertEqual([self._max_len(first), self._max_len(second), self._max_len(first), self._max_len(second)], [31, 255, 31, 255])
        self.assertEqual((len(first.log), len(second.log)), (1, 1))

    def test_offline_candidates_are_spelled_by_the_server_inside_a_savepoint(self) -> None:
        from matview.binding import _postgres

        conn = _ProbePgConn(autocommit=False)
        conn.spell = lambda v: v.upper()
        got = _postgres._server_identifier_spellings(conn, ["abc", "d"])
        self.assertEqual(got, {"abc": "ABC", "d": "D"})
        self.assertEqual(
            conn.log,
            [self.SAVEPOINT, ("SELECT val, val::name::text FROM unnest(%s::text[]) AS t(val)", (["abc", "d"],)), self.RELEASE],
        )
        self.assertEqual(conn.closed, 1)
        quiet = _ProbePgConn(autocommit=True)
        _postgres._server_identifier_spellings(quiet, ("x",))
        self.assertEqual(len(quiet.log), 1)

    def test_offline_a_failed_spelling_probe_returns_none_after_rolling_back(self) -> None:
        from matview.binding import _postgres

        conn = _ProbePgConn(autocommit=False, fail_on="::name::text")
        self.assertIsNone(_postgres._server_identifier_spellings(conn, ["abc"]))
        self.assertEqual([entry for entry in conn.log if isinstance(entry, str)], [self.SAVEPOINT, self.ROLLBACK_TO, self.RELEASE])
        self.assertEqual(conn.closed, 1)
        unguarded = _ProbePgConn(autocommit=True, fail_on="::name::text")
        self.assertIsNone(_postgres._server_identifier_spellings(unguarded, ["abc"]))
        self.assertEqual(len(unguarded.log), 1)

    def test_offline_an_identifier_that_fits_is_never_sent_to_the_server(self) -> None:
        from matview.binding import pg_canonicalize_overlong_identifiers as canon

        conn = _ProbePgConn(autocommit=True, max_len_row=(10,))
        sql = "SELECT abcdefghij, k FROM tbl"  # 10 characters is the longest a name can be
        self.assertEqual(canon(conn, sql), sql)
        self.assertEqual(conn.log, [self.MAX_LEN], "only the length was asked: no identifier exceeds it")

    def test_offline_each_identifier_the_server_shortens_is_replaced_where_it_stands_and_only_there(self) -> None:
        from matview.binding import pg_canonicalize_overlong_identifiers as canon

        conn = _ProbePgConn(autocommit=True, max_len_row=(8,))
        conn.spell = lambda v: v[:8]
        long_a, long_b = "abcdefghijkl", "wxyzwxyzwxyz"
        sql = f'SELECT {long_a}, "{long_b}", {long_a} AS short, \'{long_a}\' FROM t'
        self.assertEqual(canon(conn, sql), f'SELECT abcdefgh, "wxyzwxyz", abcdefgh AS short, \'{long_a}\' FROM t')
        sent = [e for e in conn.log if isinstance(e, tuple)]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1], ([long_a, long_b],), "each distinct identifier once, in order of appearance")

    def test_offline_a_non_ascii_identifier_is_always_the_servers_to_spell(self) -> None:
        from matview.binding import pg_canonicalize_overlong_identifiers as canon

        conn = _ProbePgConn(autocommit=True, max_len_row=(63,))
        conn.spell = lambda v: v.replace("\u00e9", "e")
        self.assertEqual(canon(conn, 'SELECT "caf\u00e9" FROM t'), 'SELECT "cafe" FROM t')
        self.assertEqual(canon(conn, 'SELECT "cafe" FROM t'), 'SELECT "cafe" FROM t')

    def test_offline_text_that_cannot_be_rewritten_comes_back_untouched_and_unasked(self) -> None:
        from matview.binding import pg_canonicalize_overlong_identifiers as canon

        long_name = "n" * 20
        conn = _ProbePgConn(autocommit=True, max_len_row=(8,))
        for sql in ("", "SELECT FROM WHERE (", "SELECT 1"):
            with self.subTest(sql):
                conn.log.clear()
                self.assertEqual(canon(conn, sql), sql)
                self.assertNotIn("::name::text", "".join(e if isinstance(e, str) else e[0] for e in conn.log))
        failing = _ProbePgConn(autocommit=True, max_len_row=(8,), fail_on="::name::text")
        self.assertEqual(canon(failing, f"SELECT {long_name} FROM t"), f"SELECT {long_name} FROM t")
        unreadable = _ProbePgConn(autocommit=True, fail_on="max_identifier_length")
        self.assertEqual(canon(unreadable, f"SELECT {long_name} FROM t"), f"SELECT {long_name} FROM t")
        same = _ProbePgConn(autocommit=True, max_len_row=(8,))
        same.spell = lambda v: v
        self.assertEqual(canon(same, f"SELECT {long_name} FROM t"), f"SELECT {long_name} FROM t")
        not_pg = sqlite3.connect(":memory:")
        self.assertEqual(canon(not_pg, f"SELECT {long_name} FROM t"), f"SELECT {long_name} FROM t")
        not_pg.close()

    def test_offline_one_identifier_is_spelled_by_the_server_and_falls_back_to_itself(self) -> None:
        from matview.binding import pg_canonicalize_identifier as one

        conn = _ProbePgConn(autocommit=True)
        conn.spell = lambda v: v[:5]
        self.assertEqual(one(conn, "abcdefgh"), "abcde")
        before = len(conn.log)
        self.assertEqual(one(conn, ""), "")
        self.assertEqual(len(conn.log), before, "an empty name is not worth a statement")
        failing = _ProbePgConn(autocommit=True, fail_on="::name::text")
        self.assertEqual(one(failing, "abcdefgh"), "abcdefgh")
        lost = _ProbePgConn(autocommit=True)
        lost.spell = lambda v: v
        lost.log.clear()
        sqlite_conn = sqlite3.connect(":memory:")
        self.assertEqual(one(sqlite_conn, "abcdefgh"), "abcdefgh")
        sqlite_conn.close()


class TestPgOverlongIdentifierTruncation(unittest.TestCase):
    """PostgreSQL truncates identifiers exceeding max_identifier_length in the
    database's server_encoding (truncate_identifier / pg_mbcliplen). Matview
    queries the live PostgreSQL connection via ``::name::text`` so custom
    NAMEDATALEN and non-UTF8 encodings (LATIN1, SQL_ASCII) match the server."""

    def test_offline_pg_canonicalize_honors_server_max_length_and_truncation(self) -> None:
        from matview.binding import pg_canonicalize_overlong_identifiers

        # 1) Custom NAMEDATALEN = 32 (max_identifier_length = 31): unquoted,
        #    quoted with embedded "" and untouched string literal.
        conn31 = _FakePgConn(31)
        lit = "literal_" + "z" * 60
        src = f'SELECT {"c_" + "y" * 40}, "A""{"B" * 40}", \'{lit}\' FROM {"t_" + "x" * 40}'
        got = pg_canonicalize_overlong_identifiers(conn31, src)
        self.assertIn("c_" + "y" * 29, got)
        self.assertNotIn("c_" + "y" * 40, got)
        self.assertIn('"A""' + "B" * 29 + '"', got)
        self.assertIn(f"'{lit}'", got)
        self.assertIn("t_" + "x" * 29, got)

        # 2) Server returns the identifier unchanged (e.g. LATIN1 where 35-char
        #    "é"*35 is 35 bytes <= 63 even though UTF-8 length is 70 > 63).
        conn_lat1 = _FakePgConn(63, lambda s: s.encode("latin-1")[:63].decode("latin-1"))
        lat_sql = f'SELECT id, "{"é" * 35}" FROM t'
        self.assertEqual(pg_canonicalize_overlong_identifiers(conn_lat1, lat_sql), lat_sql)

    def test_offline_pg_max_identifier_length_is_asked_once_per_connection(self) -> None:
        """Every registration canonicalizes its SQL; the server's limit cannot change, so a connection asks once
        (a connection that fails the first read asks again, and each connection has its own answer)."""
        from matview.binding import pg_canonicalize_overlong_identifiers

        sql = "SELECT " + "c" * 40 + " FROM t"
        wide, narrow, flaky = _FakePgConn(63), _FakePgConn(31), _FakePgConn(63, fail_first=True)
        for _ in range(3):
            self.assertEqual(pg_canonicalize_overlong_identifiers(wide, sql), sql)
            self.assertIn("c" * 31 + " ", pg_canonicalize_overlong_identifiers(narrow, sql))
        self.assertEqual((wide.asked, narrow.asked), (1, 1))
        self.assertEqual(pg_canonicalize_overlong_identifiers(flaky, sql), sql)  # unreadable: fails open
        self.assertEqual(pg_canonicalize_overlong_identifiers(flaky, sql), sql)
        self.assertEqual(flaky.asked, 2)

    @staticmethod
    def _pg_manager_over(conn: Any) -> MaterializedViewManager:
        """A manager that has only the state view-name resolution reads (no server behind it)."""
        mgr = MaterializedViewManager.__new__(MaterializedViewManager)
        mgr.dialect, mgr.conn, mgr.object_prefix = Dialect.POSTGRES, conn, ""
        return mgr

    def test_offline_pg_two_requested_names_with_one_truncated_form_are_refused(self) -> None:
        """The truncation of view names, with no server: the requested names are kept, a script that gives one
        view two names, a registered view addressed by another name, and a lifecycle call by another name are
        refused naming both; the same name, in any spelling the catalog lists, is not."""
        from matview import ViewNameCollisionError

        stem = "v" * 63
        first, second = stem + "aaaa", stem + "bbbb"
        mgr = self._pg_manager_over(_FakePgConn(63))

        def create(*names: str) -> str:
            return "; ".join(f"CREATE VIEW {n} AS SELECT 1 AS a" for n in names)

        # nothing truncated: nothing to record
        self.assertEqual(mgr._truncate_pg_identifiers(create("short"), None)[1], {})
        # truncated: the requested name of each view of the script, truncated or not
        sql, requested = mgr._truncate_pg_identifiers(create(first, "short"), None)
        self.assertEqual(requested, {stem: first, "short": "short"})
        self.assertIsInstance(sql, str, "a script in, a script out")
        self.assertNotIn(first, sql)
        many, _ = mgr._truncate_pg_identifiers([create(first)], None)
        self.assertIsInstance(many, list)
        self.assertEqual(len(many), 1)
        self.assertEqual(mgr._truncate_pg_identifiers([create(first), create(first)], None)[1], {stem: first})
        self.assertEqual(mgr._truncate_pg_identifiers(create(first), {"other": "x"})[1], {"other": "x", stem: first})
        # a ready-made ViewSpec is not text to truncate, alone or among scripts; its neighbours still are
        ready = parse_view_definitions(create("short2"), dialect=Dialect.POSTGRES)
        self.assertEqual(mgr._truncate_pg_identifiers(ready[0], None), (ready[0], {}))
        mixed, requested = mgr._truncate_pg_identifiers([ready[0], create(first)], None)
        self.assertIs(mixed[0], ready[0])
        self.assertEqual((requested, first in mixed[1]), ({stem: first}, False))
        # text that is not a CREATE VIEW has no view name to record, and a script keeps the order it came in
        sql, requested = mgr._truncate_pg_identifiers([f"SELECT {first}x FROM t", create(first)], None)
        self.assertEqual(requested, {stem: first})
        self.assertIn(stem, sql[0])
        self.assertNotIn(first, sql[0])
        # two names for one view, within one script, in two scripts, or against a name the caller supplies
        for scripts, seed in (
            (create(first, second), None),
            ([create(first), create(second)], None),
            (create(second), {stem: first}),
            (create(first, stem), None),
            (create(stem, second), None),
        ):
            with self.assertRaises(ViewNameCollisionError) as ctx:
                mgr._truncate_pg_identifiers(scripts, seed)
            self.assertIn(stem, str(ctx.exception))
        # a registered view is addressed by the name it was requested by (or its own name when none is recorded)
        spec = parse_view_definitions(f"CREATE VIEW {stem} AS SELECT 1 AS a", dialect=Dialect.POSTGRES)
        catalog: dict[str, dict[str, Any]] = {stem: {"requested_name": first}}
        mgr._refuse_renamed_views(spec, catalog, {stem: first})
        mgr._refuse_renamed_views(spec, {"other": {"requested_name": "x"}}, {})
        mgr._refuse_renamed_views(spec, {stem: {"requested_name": None}}, {})
        for registered, asked in ((catalog, {stem: second}), (catalog, {}), ({stem: {"requested_name": None}}, {stem: first})):
            with self.assertRaises(ViewNameCollisionError):
                mgr._refuse_renamed_views(spec, registered, asked)
        # a name-only call: the truncated name and the recorded spelling resolve, another spelling does not
        self.assertEqual(mgr._resolve_catalog_name(stem, catalog), stem)
        self.assertEqual(mgr._resolve_catalog_name(first, catalog), stem)
        with self.assertRaises(ViewNameCollisionError) as ctx:
            mgr._resolve_catalog_name(second, catalog)
        # the view is registered: the text says what to call it, not how to rename the views of a call
        self.assertIn(f"Name the view by {first!r}", str(ctx.exception))
        with self.assertRaises(ViewNameCollisionError):
            mgr._resolve_catalog_name(first, {stem: {"requested_name": None}})
        self.assertEqual(mgr._resolve_catalog_name(second, {}), second)
        # other engines do not truncate
        mgr.dialect = Dialect.SQLITE
        mgr._refuse_renamed_views(spec, catalog, {stem: second})
        self.assertEqual(mgr._truncate_pg_identifiers(create(first), None), (create(first), {}))

    @unittest.skipUnless(PG_DSN, "POSTGRES_DSN not set")
    def test_native_pg_overlong_identifiers_maintain_exact_across_shapes(self) -> None:
        pg = _Pg()
        lt = "t_" + "x" * 70
        lc = "c_" + "y" * 70
        la = "a_" + "z" * 70
        ls = "s_" + "w" * 70
        lv = "v_" + "m" * 70
        lqc = "C_" + "Q" * 70
        lutf = "é" * 35  # 70 UTF-8 bytes -> 62 bytes (31 chars) on UTF8
        conn = None
        try:
            _run(pg.admin, f"DROP SCHEMA IF EXISTS {ls} CASCADE; CREATE SCHEMA {ls};")
            conn = pg.connect(path=f"mv_env, {ls}")
            _run(conn, f"CREATE TABLE mv_env.{lt} (id INT PRIMARY KEY, g INT NOT NULL)")
            _run(
                conn,
                f'CREATE TABLE mv_env.b (id INT PRIMARY KEY, g INT NOT NULL, {lc} INT NOT NULL, '
                f'"{lqc}" INT NOT NULL, "{lutf}" INT NOT NULL)',
            )
            _run(conn, f"CREATE TABLE {ls}.b2 (id INT PRIMARY KEY, g INT NOT NULL)")
            _run(conn, f"INSERT INTO mv_env.{lt} VALUES (1, 10), (2, 20)")
            _run(
                conn,
                "INSERT INTO mv_env.b VALUES (1, 1, 10, 100, 1000), (2, 1, 20, 200, 2000), (3, 2, 30, 300, 3000)",
            )
            _run(conn, f"INSERT INTO {ls}.b2 VALUES (1, 100), (2, 200)")
            conn.commit()

            shapes = {
                "v_sole_lt": f"SELECT id, g FROM {lt}",
                "v_bare_lc": f"SELECT id, {lc} FROM b",
                "v_sum_lc": f"SELECT g, SUM({lc}) AS s FROM b GROUP BY g",
                "v_grp_lc": f"SELECT {lc}, COUNT(*) AS c FROM b GROUP BY {lc}",
                "v_expr_a": f"SELECT id, {lc} + 1 AS s FROM b",
                "v_expr_b": f"SELECT id, CASE WHEN {lc} > 15 THEN 1 ELSE 0 END AS f FROM b",
                "v_expr_c": f"SELECT {lc} % 2 AS k, COUNT(*) AS c FROM b GROUP BY {lc} % 2",
                "v_alias_d": f"SELECT g AS {la}, COUNT(*) AS c FROM b GROUP BY {la}",
                "v_union_e": f"SELECT id, g FROM {lt} UNION ALL SELECT id, g FROM b",
                "v_cte": f"WITH c AS (SELECT id, {lc} AS v FROM b) SELECT id, v FROM c",
                "v_subq_lt": f"SELECT id, g FROM (SELECT id, g FROM {lt}) s",
                "v_long_schema": f"SELECT b.id, b2.g FROM b JOIN {ls}.b2 ON b.id = b2.id",
                "v_quoted_lc": f'SELECT id, "{lqc}" FROM b',
                "v_utf8_lc": f'SELECT id, "{lutf}" FROM b',
                lv: f"SELECT id, g FROM {lt}",
            }

            mgr = pg.manager(conn)
            for vn, body in shapes.items():
                live_vn = f"live_{vn}"[:63]
                _run(conn, f"CREATE VIEW mv_env.{live_vn} AS {body}")
                conn.commit()
                with warnings.catch_warnings(record=True):
                    warnings.simplefilter("always")
                    mgr.register_view(f"CREATE VIEW {vn} AS {body}")

            def check(step: str) -> None:
                for vn in shapes:
                    live_vn = f"live_{vn}"[:63]
                    self.assertEqual(
                        _typed(conn, f"SELECT * FROM {vn}"),
                        _typed(conn, f"SELECT * FROM mv_env.{live_vn}"),
                        f"{vn} after {step}",
                    )

            check("populate")
            _run(conn, f"INSERT INTO mv_env.{lt} VALUES (3, 30)")
            _run(conn, "INSERT INTO mv_env.b VALUES (4, 2, 40, 400, 4000)")
            _run(conn, f"INSERT INTO {ls}.b2 VALUES (3, 300)")
            conn.commit()
            check("insert")

            _run(conn, f"UPDATE mv_env.{lt} SET g = 99 WHERE id = 1")
            _run(conn, f'UPDATE mv_env.b SET {lc} = 55, "{lqc}" = 555, "{lutf}" = 5555 WHERE id = 2')
            _run(conn, f"UPDATE {ls}.b2 SET g = 999 WHERE id = 2")
            conn.commit()
            check("update")

            _run(conn, f"DELETE FROM mv_env.{lt} WHERE id = 2")
            _run(conn, "DELETE FROM mv_env.b WHERE id = 3")
            _run(conn, f"DELETE FROM {ls}.b2 WHERE id = 1")
            conn.commit()
            check("delete")

            _run(conn, "INSERT INTO mv_env.b VALUES (9, 9, 99, 999, 9999)")
            conn.rollback()
            check("rollback")

            drift = mgr.check_schema_drift()
            self.assertTrue(all(v == "ok" for v in drift.values()), drift)
            conn.rollback()
            # Name-only lifecycle calls with the overlong view name resolve to the truncated catalog key.
            self.assertTrue(mgr.drop_view(lv))
        finally:
            if conn is not None:
                try:
                    conn.rollback()
                    conn.close()
                except Exception:
                    pass
            try:
                _run(pg.admin, f"DROP SCHEMA IF EXISTS {ls} CASCADE")
            except Exception:
                pass
            pg.close()

    def test_create_view_names_reads_a_script_the_way_registration_does(self) -> None:
        """The name a registration records: comments stripped, unquoted PostgreSQL names folded, a schema
        qualifier dropped, quoted names kept as written, non-view statements skipped."""
        from matview.sql_frontend import create_view_names

        script = (
            '-- v_comment\nCREATE VIEW Mixed AS SELECT 1 AS a;\n'
            'CREATE INDEX i ON Mixed (a);\n'
            'CREATE VIEW public."Quoted" AS SELECT 1 AS a; CREATE VIEW s.Plain AS SELECT 1 AS a'
        )
        self.assertEqual(create_view_names(script, Dialect.POSTGRES), ["mixed", "Quoted", "plain"])
        self.assertEqual(create_view_names("CREATE VIEW V AS SELECT 1 AS a", Dialect.SQLITE), ["V"])
        self.assertEqual(create_view_names("SELECT 1; ;", Dialect.POSTGRES), [])
        cases = {
            "  \n CREATE VIEW  a AS SELECT 1 AS x ;;  ;\n\n CREATE VIEW b AS SELECT 2 AS y": ["a", "b"],
            "CREATE VIEW v (p, q) AS SELECT 1, 2": ["v"],
            "CREATE TABLE t (a INT); CREATE VIEW w AS SELECT 1 AS a": ["w"],
            "CREATE OR REPLACE VIEW r AS SELECT 1 AS a": ["r"],
            "DROP VIEW z; CREATE VIEW k AS SELECT 1 AS a": ["k"],
            "CREATE VIEW j AS SELECT 'x;y' AS a; CREATE VIEW l AS SELECT 1 AS a": ["j", "l"],
            "CREATE INDEX i ON t (a)": [],
            "not sql at all ((": [],
            "CREATE VIEW a.b.c AS SELECT 1 AS a": ["c"],
        }
        for dialect in (Dialect.POSTGRES, Dialect.MYSQL, Dialect.SQLITE):
            for script, want in cases.items():
                with self.subTest(dialect=dialect.value, script=script):
                    self.assertEqual(create_view_names(script, dialect), want)
        # A keyword written as an alias reads the same as any other alias: its view is named, and not skipped
        # (a view that is not named is not recorded under the name it was requested by).
        for dialect in (Dialect.POSTGRES, Dialect.MYSQL, Dialect.SQLITE):
            for word in ("lock", "insert", "drop", "glob", "rollup", "if", "start", "window", "offset", "charset"):
                script = f"CREATE VIEW {'v' * 70} AS SELECT {word}.k, COUNT(*) AS n FROM ta AS {word} GROUP BY {word}.k"
                with self.subTest(dialect=dialect.value, word=word):
                    self.assertEqual(create_view_names(script, dialect), ["v" * 70])

    def test_the_catalog_records_the_name_a_view_was_requested_by_only_when_it_differs(self) -> None:
        """The catalog keeps the spelling a view was requested by when the engine registers it under another
        (NULL otherwise), and a rebuild that names the view no other way keeps it. Offline: the spelling is
        supplied, as a caller that re-registers a stored view does, because only PostgreSQL truncates."""
        import sqlite3

        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        conn.commit()
        mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)

        def recorded() -> dict[str, Any]:
            return {k: e["requested_name"] for k, e in mgr.get_catalog().items()}

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            mgr.register_view("CREATE VIEW plain AS SELECT id FROM t")
            mgr.register_view("CREATE VIEW v AS SELECT id FROM t", requested_names={"v": "v_requested", "plain": "other"})
            self.assertEqual(recorded(), {"plain": None, "v": "v_requested"})
            mgr.register_view("CREATE VIEW v AS SELECT id, id AS again FROM t")  # replaced, no spelling given
            self.assertEqual(recorded(), {"plain": None, "v": "v_requested"})
            mgr.register_view("CREATE VIEW v AS SELECT id FROM t", force_rebuild=True, requested_names={"v": "v"})
            self.assertEqual(recorded(), {"plain": None, "v": None})

    @unittest.skipUnless(PG_DSN, "POSTGRES_DSN not set")
    def test_native_pg_view_names_sharing_their_truncated_form_are_refused_not_merged(self) -> None:
        """Two different requested names that PostgreSQL truncates to one identifier are one view: the second
        registration used to replace the first without a word. It must fail, naming both, and change nothing;
        the same requested name keeps the replacement semantics."""
        from matview import ViewNameCollisionError

        pg = _Pg()
        try:
            conn = pg.connect(path="mv_env")
            _run(conn, "CREATE TABLE mv_env.t (id int PRIMARY KEY, g int NOT NULL)")
            _run(conn, "INSERT INTO mv_env.t VALUES (1, 10), (2, 20), (3, 30)")
            conn.commit()
            stem = "v" * 63
            first, second = stem + "aaaa", stem + "bbbb"
            mid_first, mid_second = "é" * 32 + "a", "é" * 32 + "b"  # 65 bytes: cut inside the 32nd character
            mid_canon = "é" * 31  # 62 bytes: PostgreSQL clips at a character boundary
            mgr = pg.manager(conn)

            def register(*names_and_bodies: tuple[str, str]) -> Any:
                sql = "; ".join(f'CREATE VIEW {n} AS {b}' for n, b in names_and_bodies)
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    return mgr.register_view(sql)

            def recorded() -> dict[str, Any]:
                conn.rollback()
                try:
                    return {k: v.get("requested_name") for k, v in mgr.get_catalog().items()}
                finally:
                    conn.rollback()

            def rows(view: str) -> list[tuple]:
                conn.rollback()
                try:
                    return sorted(_run(conn, f'SELECT * FROM "{view}"'))
                finally:
                    conn.rollback()

            def refused(canonical: str, *names: str) -> str:
                with self.assertRaises(ViewNameCollisionError) as ctx:
                    register(*[(n, "SELECT id FROM t") for n in names])
                conn.rollback()
                msg = str(ctx.exception)
                for n in names:
                    bare = n.rsplit(".", 1)[-1]
                    shown = bare[1:-1] if bare.startswith('"') else (bare.lower() if bare.isascii() else bare)
                    self.assertIn(repr(shown), msg)
                self.assertIn(repr(canonical), msg)
                return msg

            # 1. a later registration of another spelling is refused and the view is untouched
            register((first, "SELECT id FROM t"))
            conn.commit()
            self.assertEqual(recorded(), {stem: first})
            msg = refused(stem, second)
            self.assertIn(first, msg)
            self.assertEqual(rows(stem), [(1,), (2,), (3,)])
            self.assertEqual(recorded(), {stem: first})
            # 2. the same requested name is the same view: unchanged is a no-op, a new definition replaces it
            register((first, "SELECT id FROM t"))
            register((first, "SELECT id, g FROM t WHERE g > 10"))
            conn.commit()
            self.assertEqual(rows(stem), [(2, 20), (3, 30)])
            self.assertEqual(recorded(), {stem: first})
            # 3. the exact truncated spelling is another name too (either direction)
            refused(stem, stem)
            self.assertTrue(mgr.drop_view(first))
            conn.commit()
            register((stem, "SELECT id FROM t"))
            conn.commit()
            self.assertEqual(recorded(), {stem: None})
            refused(stem, first)
            self.assertEqual(rows(stem), [(1,), (2,), (3,)])
            self.assertTrue(mgr.drop_view(stem))
            conn.commit()
            # 4. within one script nothing is registered
            refused(stem, first, second)
            self.assertEqual(recorded(), {})
            with self.assertRaises(ViewNameCollisionError):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    mgr.register_view([f"CREATE VIEW {first} AS SELECT id FROM t", f"CREATE VIEW {second} AS SELECT id FROM t"])
            conn.rollback()
            self.assertEqual(recorded(), {})
            # 5. a name-only call with another spelling is refused instead of acting on the view
            register((first, "SELECT id FROM t"))
            conn.commit()
            for call in (mgr.drop_view, mgr.planned_drop):
                with self.assertRaises(ViewNameCollisionError):
                    call(second)
                conn.rollback()
            self.assertEqual(rows(stem), [(1,), (2,), (3,)])
            # 6. a rebuild from the stored definition keeps the requested name
            _run(conn, "ALTER TABLE mv_env.t ADD COLUMN extra int")
            conn.commit()
            self.assertEqual(mgr.repair_view(first), {stem: "rebuilt"})
            conn.commit()
            self.assertEqual(recorded(), {stem: first})
            self.assertEqual(mgr.repair_view(), {stem: "repaired"})
            conn.commit()
            self.assertTrue(mgr.drop_view(first))
            conn.commit()
            # 7. mixed case: an unquoted name is folded (one view), a quoted one is another identifier
            register((stem.upper() + "AAAA", "SELECT id FROM t"))
            register((first, "SELECT id FROM t"))
            conn.commit()
            self.assertEqual(recorded(), {stem: first})
            self.assertTrue(mgr.drop_view(first))
            conn.commit()
            register((f'"{stem.upper()}AAAA"', "SELECT id FROM t"))
            conn.commit()
            self.assertEqual(recorded(), {stem.upper(): stem.upper() + "AAAA"})
            refused(stem.upper(), f'"{stem.upper()}BBBB"')
            self.assertTrue(mgr.drop_view(f'"{stem.upper()}AAAA"'))
            conn.commit()
            # 8. schema-qualified spellings collide the same way
            register((f"mv_env.{first}", "SELECT id FROM t"))
            conn.commit()
            refused(stem, f"mv_env.{second}")
            self.assertTrue(mgr.drop_view(first))
            conn.commit()
            # 9. a name cut inside a multibyte character
            register((mid_first, "SELECT id FROM t"))
            conn.commit()
            self.assertEqual(recorded(), {mid_canon: mid_first})
            refused(mid_canon, mid_second)
            self.assertEqual(rows(mid_canon), [(1,), (2,), (3,)])
            self.assertTrue(mgr.drop_view(mid_first))
            conn.commit()
            self.assertEqual(recorded(), {})
            # a name far beyond any fixed-width catalog column is recorded whole
            very_long = "w" * 300
            register((very_long, "SELECT id FROM t"))
            conn.commit()
            self.assertEqual(recorded(), {"w" * 63: very_long})
            self.assertTrue(mgr.drop_view(very_long))
            conn.commit()
            # 10. sync_views reads the names the same way (it used to refuse any over-long view name)
            self.assertEqual(mgr.sync_views([f"CREATE VIEW {first} AS SELECT id FROM t"]), {stem: "created"})
            conn.commit()
            self.assertEqual(mgr.sync_views([f"CREATE VIEW {first} AS SELECT id FROM t"]), {stem: "unchanged"})
            conn.commit()
            for script in ([f"CREATE VIEW {second} AS SELECT id FROM t"], [f"CREATE VIEW {first} AS SELECT id FROM t", f"CREATE VIEW {second} AS SELECT id FROM t"]):
                with self.assertRaises(ViewNameCollisionError):
                    mgr.sync_views(script)
                conn.rollback()
            self.assertEqual(recorded(), {stem: first})
            self.assertEqual(rows(stem), [(1,), (2,), (3,)])
            # 11. the plan of a view read from the live database names the view as the server will
            plan = generate_materialized_view(
                conn, f"CREATE VIEW {second} AS SELECT id AS {'c' * 70}, g FROM t", dialect=Dialect.POSTGRES, ignore_limitations=True
            )
            self.assertEqual(plan.view_name, stem)
            self.assertIn("c" * 63, plan.backing_table_ddl)
            self.assertNotIn("c" * 64, plan.backing_table_ddl)
        finally:
            pg.close()

    @unittest.skipUnless(PG_DSN, "POSTGRES_DSN not set")
    def test_native_pg_a_view_written_with_keyword_aliases_is_recorded_under_its_requested_name(self) -> None:
        """A view whose text has a keyword for an alias (``AS lock``, ``AS insert``, ``AS glob``) is read like any
        other: its over-long name is recorded, so that a second name that truncates to it is refused (the name
        used to be left unread, and the second view replaced the first without a word)."""
        from matview import ViewNameCollisionError

        pg = _Pg()
        try:
            conn = pg.connect(path="mv_env")
            _run(conn, "CREATE TABLE mv_env.t (id int PRIMARY KEY, k int, v int)")
            _run(conn, "INSERT INTO mv_env.t VALUES (1, 1, 10), (2, 1, 20), (3, 2, 30)")
            conn.commit()
            stem = "v" * 63
            first, second = stem + "aaaa", stem + "bbbb"
            mgr = pg.manager(conn)

            def body(word: str) -> str:
                return f"SELECT {word}.k, COUNT(*) AS n FROM t AS {word} GROUP BY {word}.k"

            def recorded() -> dict[str, Any]:
                conn.rollback()
                try:
                    return {k: v.get("requested_name") for k, v in mgr.get_catalog().items()}
                finally:
                    conn.rollback()

            for word in ("lock", "insert", "glob", "drop"):
                with self.subTest(word=word), warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    mgr.register_view(f"CREATE VIEW {first} AS {body(word)}")
                    conn.commit()
                    self.assertEqual(recorded(), {stem: first})
                    for call, argument in (
                        (mgr.register_view, f"CREATE VIEW {second} AS {body(word)}"),
                        (mgr.sync_views, [f"CREATE VIEW {second} AS {body(word)}"]),
                    ):
                        with self.assertRaises(ViewNameCollisionError):
                            call(argument)
                        conn.rollback()
                    self.assertEqual(recorded(), {stem: first})
                    self.assertEqual(sorted(_run(conn, f'SELECT * FROM "{stem}"')), [(1, 2), (2, 1)])
                    conn.rollback()
                    plan = generate_materialized_view(
                        conn, f"CREATE VIEW {second} AS {body(word)}", dialect=Dialect.POSTGRES, ignore_limitations=True
                    )
                    self.assertEqual(plan.view_name, stem)
                    self.assertTrue(mgr.drop_view(first))
                    conn.commit()
        finally:
            pg.close()

    @unittest.skipUnless(PG_DSN, "POSTGRES_DSN not set")
    def test_native_pg_a_truncated_name_registered_by_another_session_mid_call_is_refused(self) -> None:
        """Session 1 registers ``[v1, A]``; once ``v1`` has committed, session 2 registers ``B``, which shares
        its truncated name with ``A``. The check at the start of session 1's call saw no ``B``, so ``A`` must be
        refused when its turn comes (as ``register_view`` and as ``sync_views``), and ``B`` stays as it was
        registered. The sessions are two connections, ordered by events: no sleeping."""
        import threading

        from matview import ViewNameCollisionError

        stem = "v" * 63
        first, second = stem + "aaaa", stem + "bbbb"
        for entry in ("register_view", "sync_views"):
            with self.subTest(entry=entry):
                pg = _Pg()
                try:
                    conn1, conn2 = pg.connect(path="mv_env"), pg.connect(path="mv_env")
                    _run(conn1, "CREATE TABLE mv_env.t (id int PRIMARY KEY, a int NOT NULL, b int NOT NULL)")
                    _run(conn1, "INSERT INTO mv_env.t VALUES (1, 10, 100), (2, 20, 200)")
                    conn1.commit()
                    mgr1, mgr2 = pg.manager(conn1), pg.manager(conn2)
                    first_view_done, second_session_done = threading.Event(), threading.Event()
                    original = mgr1._register_single_view_spec
                    registered = []

                    def hooked(spec: Any, *args: Any, **kwargs: Any) -> Any:
                        if registered:
                            # Session 1 is about to register its second view; the first one has committed.
                            second_session_done.wait(60)
                        plan = original(spec, *args, **kwargs)
                        registered.append(spec.view_name)
                        if len(registered) == 1:
                            first_view_done.set()
                        return plan

                    mgr1._register_single_view_spec = hooked  # type: ignore[method-assign]
                    outcome: dict[str, Any] = {}

                    def session2() -> None:
                        try:
                            first_view_done.wait(60)
                            with warnings.catch_warnings():
                                warnings.simplefilter("ignore")
                                mgr2.register_view(f"CREATE VIEW {second} AS SELECT id, b FROM t")
                        except BaseException as exc:  # reported on the main thread
                            outcome["error"] = exc
                        finally:
                            second_session_done.set()

                    worker = threading.Thread(target=session2)
                    worker.start()
                    script = f"CREATE VIEW v1 AS SELECT id FROM t; CREATE VIEW {first} AS SELECT id, a FROM t"
                    try:
                        with warnings.catch_warnings():
                            warnings.simplefilter("ignore")
                            with self.assertRaises(ViewNameCollisionError) as ctx:
                                getattr(mgr1, entry)(script)
                    finally:
                        worker.join(60)
                    conn1.rollback()
                    self.assertNotIn("error", outcome, outcome.get("error"))
                    message = str(ctx.exception)
                    self.assertIn(first, message)
                    self.assertIn(second, message)
                    self.assertEqual(registered, ["v1"])
                    # B is intact: its own column, not A's.
                    self.assertEqual(sorted(_run(conn1, f'SELECT * FROM "{stem}"')), [(1, 100), (2, 200)])
                    conn1.rollback()
                    self.assertEqual(
                        {k: v.get("requested_name") for k, v in mgr1.get_catalog().items()},
                        {"v1": None, stem: second},
                    )
                    conn1.rollback()
                finally:
                    pg.close()

    @unittest.skipUnless(PG_DSN, "POSTGRES_DSN not set")
    def test_native_pg_a_view_registered_under_an_overlong_name_is_unchanged_for_diff_and_schema_ddl(self) -> None:
        """The view is registered under the name it was requested by, which the server truncates: ``diff`` of
        the same definition is a no-op (it used to say REPLACE: the longer name is not a catalog key), another
        name for the truncated one is refused, and schema DDL applied with the view registered synchronizes it
        under that name instead of refusing it after the DDL has committed."""
        from matview import ViewNameCollisionError

        stem = "v" * 63
        name, other = stem + "aaaa", stem + "bbbb"
        pg = _Pg()
        try:
            conn = pg.connect(path="mv_env")
            _run(conn, "CREATE TABLE mv_env.t (id int PRIMARY KEY, a int NOT NULL)")
            conn.commit()
            mgr = pg.manager(conn)
            script = f"CREATE VIEW {name} AS SELECT id, a FROM t"
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                mgr.register_view(script)
                conn.rollback()
                report = mgr.diff_views(script)
                conn.rollback()
                self.assertEqual({k: v.status for k, v in report.items()}, {stem: "NOOP"})
                with self.assertRaises(ViewNameCollisionError):
                    mgr.diff_views(f"CREATE VIEW {other} AS SELECT id, a FROM t")
                conn.rollback()
                # Without a script the catalog's own definitions are compared: nothing changed.
                self.assertEqual({k: v.status for k, v in mgr.diff_views().items()}, {stem: "NOOP"})
                conn.rollback()
                mgr.apply_schema_ddl("ALTER TABLE mv_env.t ADD COLUMN b int")
                conn.rollback()
                self.assertEqual({k: v.get("requested_name") for k, v in mgr.get_catalog().items()}, {stem: name})
                conn.rollback()
                _run(conn, "INSERT INTO mv_env.t VALUES (1, 10, 100)")
                conn.commit()
                self.assertEqual(_run(conn, f'SELECT * FROM "{stem}"'), [(1, 10)])
                conn.rollback()
        finally:
            pg.close()

    def test_offline_registration_asks_the_catalog_it_reads_itself_before_it_compiles_anything(self) -> None:
        """Whatever the call checked up front, the catalog read for the view being registered decides: a name
        that truncates to a registered view's is refused before the view is compiled, the name the view is
        registered by (or none, for a view that is not registered) goes on to compile."""
        from matview import ViewNameCollisionError
        from matview.logical_ir import ViewSpec

        class Reached(Exception):
            pass

        stem = "v" * 63
        first, second = stem + "aaaa", stem + "bbbb"
        mgr = self._pg_manager_over(_FakePgConn(63))
        mgr.get_catalog = lambda: {stem: {"requested_name": first}}  # type: ignore[method-assign]

        def compile_view(*_args: Any, **_kwargs: Any) -> Any:
            raise Reached

        mgr._compile_view = compile_view  # type: ignore[method-assign]
        spec = ViewSpec.__new__(ViewSpec)
        object.__setattr__(spec, "view_name", stem)
        register = lambda requested: mgr._register_single_view_spec(  # noqa: E731
            spec, {}, True, False, 1000, None, False, False, requested_name=requested
        )

        def outcome(requested: Optional[str]) -> str:
            try:
                register(requested)
            except ViewNameCollisionError:
                return "refused"
            except Reached:
                return "compiled"
            return "registered"

        self.assertEqual(outcome(second), "refused")
        # the truncated name is another name for the view requested as `first`
        self.assertEqual(outcome(None), "refused")
        self.assertEqual(outcome(first), "compiled")
        mgr.get_catalog = lambda: {}  # type: ignore[method-assign]
        self.assertEqual(outcome(second), "compiled")

    def test_offline_a_call_is_refused_before_any_of_its_views_when_one_name_collides_with_a_registered_view(self) -> None:
        """The views of a call are read, truncated and checked against the catalog together, before the first
        is registered: a fresh view next to a colliding one is not registered either."""
        from matview import ViewNameCollisionError
        from matview.sql_frontend import parse_table_schema

        stem = "v" * 63
        first, second = stem + "aaaa", stem + "bbbb"
        mgr = self._pg_manager_over(_FakePgConn(63))
        schemas = parse_table_schema("CREATE TABLE t (id INTEGER PRIMARY KEY, a INTEGER)", dialect=Dialect.POSTGRES)
        catalog: dict[str, dict[str, Any]] = {stem: {"requested_name": first}}

        def parse(names: tuple[str, ...], registered: dict[str, dict[str, Any]], seed: Any = None) -> Any:
            script = "; ".join(f"CREATE VIEW {n} AS SELECT id, a FROM t" for n in names)
            return mgr._parse_requested_views(
                script, seed, schemas=schemas, catalog=registered, indexes=None, plain_views=None, current_schema=None
            )

        with self.assertRaises(ViewNameCollisionError):
            parse(("fresh", second), catalog)
        specs, requested = parse(("fresh", first), catalog)
        self.assertEqual(([s.view_name for s in specs], requested[stem]), (["fresh", stem], first))
        specs, requested = parse(("fresh", second), {})
        self.assertEqual(([s.view_name for s in specs], requested[stem]), (["fresh", stem], second))
        # A caller that re-registers from the stored (truncated) definitions names the requested names itself.
        specs, requested = parse((stem,), catalog, {stem: first})
        self.assertEqual(([s.view_name for s in specs], requested[stem]), ([stem], first))

    def test_offline_the_requested_names_of_the_registered_views_are_those_that_differ_from_the_registered_name(self) -> None:
        catalog = {"a": {"requested_name": None}, "b": {"requested_name": "B" * 70}, "c": {}, "d": {"requested_name": "dd"}}
        self.assertEqual(MaterializedViewManager._catalog_requested_names(catalog), {"b": "B" * 70, "d": "dd"})

    def test_offline_schema_ddl_re_registers_a_view_by_the_name_it_was_requested_by(self) -> None:
        """The views a DDL leaves to synchronize are the registered ones: handed back under the names they
        were requested by, so that the synchronization (which runs after the DDL has committed) cannot refuse
        the name they were registered under."""

        class Handed(Exception):
            pass

        stem = "v" * 63
        mgr = self._pg_manager_over(_FakePgConn(63))
        mgr.get_catalog = lambda: {stem: {"view_sql": "CREATE VIEW x AS SELECT 1", "requested_name": stem + "aaaa"}}  # type: ignore[method-assign]
        seen: dict[str, Any] = {}

        def sync_views(views: Any, **kwargs: Any) -> Any:
            seen.update(kwargs, views=list(views))
            raise Handed

        mgr.sync_views = sync_views  # type: ignore[method-assign]
        with self.assertRaises(Handed):
            mgr._synchronize_views_after_ddl()
        self.assertEqual(seen, {"views": ["CREATE VIEW x AS SELECT 1"], "requested_names": {stem: stem + "aaaa"}})

    def test_offline_a_script_with_keyword_aliases_is_truncated_like_any_other(self) -> None:
        """The identifiers the server truncates are found in the statements as registration reads them: a keyword
        written as an alias does not leave the view name (or a column) of its statement as written."""
        from matview.manager import truncate_pg_identifiers_of_script
        from matview.sql_frontend import create_view_names

        conn = _FakePgConn(63)
        long_name, long_column = "v" * 70, "c" * 70
        for word in ("lock", "insert", "glob", "drop", "x"):
            script = (
                f"CREATE VIEW {long_name} AS SELECT {word}.k AS {long_column}, COUNT(*) AS n "
                f"FROM ta AS {word} GROUP BY {word}.k; CREATE VIEW {long_name}2 AS SELECT {word}.k FROM ta AS {word}"
            )
            with self.subTest(word=word):
                truncated = truncate_pg_identifiers_of_script(conn, script)
                self.assertNotIn("v" * 64, truncated)
                self.assertNotIn("c" * 64, truncated)
                self.assertIn("v" * 63, truncated)
                self.assertEqual(
                    [len(name) for name in create_view_names(truncated, Dialect.POSTGRES)], [63, 63], truncated
                )
        # nothing to truncate: the script is returned as it was written
        plain = "CREATE VIEW v AS SELECT lock.k FROM ta AS lock"
        self.assertEqual(truncate_pg_identifiers_of_script(conn, plain), plain)

    def test_offline_repair_rebuilds_a_view_by_the_name_it_was_requested_by(self) -> None:
        """A rebuild registers the stored (truncated) definition again; the name it was requested by goes with
        it, or the rebuild would refuse its own view as another name for it."""
        stem = "v" * 63
        mgr = self._pg_manager_over(_FakePgConn(63))
        calls: list[dict[str, Any]] = []
        mgr.register_view = lambda sql, **kwargs: calls.append({"sql": sql, **kwargs})  # type: ignore[method-assign]
        mgr._stored_accept = lambda entry: None  # type: ignore[method-assign]
        mgr._rebuild_registered_view(stem, {"view_sql": f"CREATE VIEW {stem} AS SELECT 1", "requested_name": stem + "aaaa"})
        mgr._rebuild_registered_view(stem, {"view_sql": f"CREATE VIEW {stem} AS SELECT 1", "requested_name": None})
        self.assertEqual(
            [(c["sql"], c["requested_names"], c["force_rebuild"]) for c in calls],
            [(f"CREATE VIEW {stem} AS SELECT 1", {stem: stem + "aaaa"}, True), (f"CREATE VIEW {stem} AS SELECT 1", None, True)],
        )

    def test_offline_sync_records_and_diff_seeds_the_requested_name_of_a_view(self) -> None:
        """``sync_views`` registers a view it creates under the requested name it is given (and keeps it when it
        updates the view); ``diff_views`` of the registered views reads them by the names they were requested by."""
        import sqlite3

        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER)")
        conn.commit()
        mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)

        def recorded() -> dict[str, Any]:
            return {k: e["requested_name"] for k, e in mgr.get_catalog().items()}

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.assertEqual(mgr.sync_views(["CREATE VIEW v AS SELECT id FROM t"], requested_names={"v": "v_asked"}), {"v": "created"})
            self.assertEqual(recorded(), {"v": "v_asked"})
            self.assertEqual(
                mgr.sync_views(["CREATE VIEW v AS SELECT id, g FROM t"], requested_names={"v": "v_asked"}), {"v": "updated"}
            )
            self.assertEqual(recorded(), {"v": "v_asked"})
            seeds: list[Any] = []
            parse = mgr._parse_requested_views

            def spy(view_sql: Any, requested_names: Any, **kwargs: Any) -> Any:
                seeds.append(requested_names)
                return parse(view_sql, requested_names, **kwargs)

            mgr._parse_requested_views = spy  # type: ignore[method-assign]
            mgr.diff_views()
            mgr.diff_views(["CREATE VIEW v AS SELECT id, g FROM t"])
        self.assertEqual(seeds, [{"v": "v_asked"}, None])

    def test_offline_the_refusal_of_a_registered_view_names_the_remedy_that_works(self) -> None:
        """The text tells the user what to do, and the thing it names is accepted: the view is addressed by the
        name it was requested by (or by its truncated name to drop or repair it), another name is refused."""
        from matview import ViewNameCollisionError

        stem = "v" * 63
        first, second = stem + "aaaa", stem + "bbbb"
        mgr = self._pg_manager_over(_FakePgConn(63))
        entry = {"requested_name": first}
        for asked, accepted in ((first, True), (stem, False), (second, False)):
            with self.subTest(asked=asked):
                if accepted:
                    mgr._refuse_renamed_view(stem, entry, asked)
                    continue
                with self.assertRaises(ViewNameCollisionError) as ctx:
                    mgr._refuse_renamed_view(stem, entry, asked)
                message = str(ctx.exception)
                self.assertIn(f"requested as {first!r}", message)
                self.assertIn(f"Name the view by {first!r}", message)
                self.assertIn(f"drop_view({first!r})", message)
                self.assertNotIn("see the catalog", message)
        # A view that was requested by its truncated name keeps that name, and registered under none is new.
        mgr._refuse_renamed_view(stem, {"requested_name": None}, stem)
        mgr._refuse_renamed_view(stem, None, second)

    def test_offline_pg_derived_object_names_of_names_sharing_a_prefix_stay_distinct_and_bounded(self) -> None:
        """The store, reader, helper and trigger names are derived from the (truncated) view name: names that
        share a long prefix must not derive the same object, and none may exceed the server's limit."""
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, v INTEGER NOT NULL);"
        bodies = (
            "SELECT id, g FROM t",
            "SELECT g, COUNT(*) AS c, SUM(v) AS s FROM t GROUP BY g",
            "SELECT t.g, COUNT(*) AS c FROM t JOIN t u ON t.id = u.id GROUP BY t.g",
        )
        names = sorted(
            {
                n
                for length in (40, 50, 55, 58, 60, 62, 63)
                for n in ("v" * length + tail for tail in ("", "x", "y", "_1", "é"))
                if len(n.encode()) <= 63
            }
        )
        owner: dict[str, str] = {}
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            for name in names:
                for body in bodies:
                    plan = generate_materialized_view(
                        schema, f"CREATE VIEW {name} AS {body}", dialect="postgres:17", ignore_limitations=True
                    )
                    objects = [plan.backing_table_name, *plan.auxiliary_table_names, *plan.trigger_names,
                               *plan.function_names, plan.db_view_name]
                    for obj in objects:
                        self.assertLessEqual(len(obj.encode()), 63, obj)
                        self.assertEqual(owner.setdefault(obj, name), name, f"{obj} derived from two view names")

    @unittest.skipUnless(PG_DSN, "POSTGRES_DSN not set")
    def test_native_pg_latin1_and_sql_ascii_overlong_identifiers(self) -> None:
        import psycopg2

        assert PG_DSN is not None
        admin = psycopg2.connect(PG_DSN)
        admin.autocommit = True
        dbs = ("mv_env_lat1", "mv_env_sqlascii")
        try:
            # --- 1. LATIN1 database: "é"*35 is 35 bytes (NOT truncated) and
            # must NOT collide with sibling column "é"*31; "é"*70 truncates to 63 chars.
            with admin.cursor() as cur:
                cur.execute("DROP DATABASE IF EXISTS mv_env_lat1")
                cur.execute(
                    "CREATE DATABASE mv_env_lat1 ENCODING 'LATIN1' "
                    "LC_COLLATE 'C' LC_CTYPE 'C' TEMPLATE template0"
                )
            conn = psycopg2.connect(PG_DSN, dbname="mv_env_lat1")
            try:
                c31, c35, c70 = "é" * 31, "é" * 35, "é" * 70
                _run(
                    conn,
                    f'CREATE TABLE t (id INT PRIMARY KEY, "{c31}" INT NOT NULL, '
                    f'"{c35}" INT NOT NULL, "{c70}" INT NOT NULL)',
                )
                _run(conn, "INSERT INTO t VALUES (1, 111, 999, 777), (2, 222, 888, 666)")
                _run(conn, f'CREATE VIEW live_35 AS SELECT id, "{c35}" FROM t')
                _run(conn, f'CREATE VIEW live_70 AS SELECT id, "{c70}" FROM t')
                conn.commit()
                mgr = MaterializedViewManager(conn, dialect=Dialect.POSTGRES)
                mgr.register_view(f'CREATE VIEW v_35 AS SELECT id, "{c35}" FROM t')
                mgr.register_view(f'CREATE VIEW v_70 AS SELECT id, "{c70}" FROM t')

                def check_lat(step: str) -> None:
                    self.assertEqual(
                        _typed(conn, "SELECT * FROM v_35"),
                        _typed(conn, "SELECT * FROM live_35"),
                        f"LATIN1 v_35 after {step}",
                    )
                    self.assertEqual(
                        _typed(conn, "SELECT * FROM v_70"),
                        _typed(conn, "SELECT * FROM live_70"),
                        f"LATIN1 v_70 after {step}",
                    )

                check_lat("populate")
                _run(conn, "INSERT INTO t VALUES (3, 333, 555, 444)")
                conn.commit()
                check_lat("insert")
                _run(conn, f'UPDATE t SET "{c35}" = 1234, "{c70}" = 5678 WHERE id = 1')
                conn.commit()
                check_lat("update")
                _run(conn, "DELETE FROM t WHERE id = 2")
                conn.commit()
                check_lat("delete")
                _run(conn, "INSERT INTO t VALUES (9, 1, 2, 3)")
                conn.rollback()
                check_lat("rollback")
            finally:
                conn.rollback()
                conn.close()

            # --- 2. SQL_ASCII database: short sibling column + >63-byte column & table.
            with admin.cursor() as cur:
                cur.execute("DROP DATABASE IF EXISTS mv_env_sqlascii")
                cur.execute(
                    "CREATE DATABASE mv_env_sqlascii ENCODING 'SQL_ASCII' "
                    "LC_COLLATE 'C' LC_CTYPE 'C' TEMPLATE template0"
                )
            conn = psycopg2.connect(PG_DSN, dbname="mv_env_sqlascii")
            try:
                lt = "t_" + "x" * 70
                c60 = "c_" + "y" * 58
                c70 = "c_" + "y" * 68
                _run(
                    conn,
                    f"CREATE TABLE {lt} (id INT PRIMARY KEY, {c60} INT NOT NULL, {c70} INT NOT NULL)",
                )
                _run(conn, f"INSERT INTO {lt} VALUES (1, 10, 100), (2, 20, 200)")
                _run(conn, f"CREATE VIEW live_asc AS SELECT id, {c60}, {c70} FROM {lt}")
                conn.commit()
                mgr = MaterializedViewManager(conn, dialect=Dialect.POSTGRES)
                mgr.register_view(f"CREATE VIEW v_asc AS SELECT id, {c60}, {c70} FROM {lt}")

                def check_asc(step: str) -> None:
                    self.assertEqual(
                        _typed(conn, "SELECT * FROM v_asc"),
                        _typed(conn, "SELECT * FROM live_asc"),
                        f"SQL_ASCII v_asc after {step}",
                    )

                check_asc("populate")
                _run(conn, f"INSERT INTO {lt} VALUES (3, 30, 300)")
                conn.commit()
                check_asc("insert")
                _run(conn, f"UPDATE {lt} SET {c70} = 999 WHERE id = 1")
                conn.commit()
                check_asc("update")
                _run(conn, f"DELETE FROM {lt} WHERE id = 2")
                conn.commit()
                check_asc("delete")
                _run(conn, f"INSERT INTO {lt} VALUES (9, 1, 2)")
                conn.rollback()
                check_asc("rollback")
            finally:
                conn.rollback()
                conn.close()
        finally:
            with admin.cursor() as cur:
                for db in dbs:
                    cur.execute(f"DROP DATABASE IF EXISTS {db}")
            admin.close()

    @unittest.skipUnless(PG_DSN, "POSTGRES_DSN not set")
    def test_native_pg_canonicalize_probe_keeps_caller_transaction_and_honors_euc_jp(self) -> None:
        import psycopg2

        assert PG_DSN is not None
        admin = psycopg2.connect(PG_DSN)
        admin.autocommit = True
        dbs = ("mv_env_lat1_tx", "mv_env_eucjp")
        try:
            # 1) LATIN1 database with client_encoding UTF8 and an open caller
            #    transaction: an untranslatable identifier (€ * 22) must not
            #    abort the caller's transaction or raise a raw driver error;
            #    generate_materialized_view refuses with UnsupportedMaterializedViewError
            #    and the caller's uncommitted row survives commit().
            with admin.cursor() as cur:
                cur.execute("DROP DATABASE IF EXISTS mv_env_lat1_tx")
                cur.execute(
                    "CREATE DATABASE mv_env_lat1_tx ENCODING 'LATIN1' "
                    "LC_COLLATE 'C' LC_CTYPE 'C' TEMPLATE template0"
                )
            conn = psycopg2.connect(PG_DSN, dbname="mv_env_lat1_tx")
            try:
                _run(conn, "CREATE TABLE t (id INT PRIMARY KEY, x INT NOT NULL)")
                _run(conn, "CREATE TABLE w (v INT PRIMARY KEY)")
                conn.commit()
                _run(conn, "INSERT INTO w VALUES (42)")
                euro22 = "€" * 22
                with self.assertRaises(UnsupportedMaterializedViewError):
                    generate_materialized_view(
                        conn,
                        f'CREATE VIEW mv AS SELECT id, x AS "{euro22}" FROM t',
                        dialect=Dialect.POSTGRES,
                    )
                conn.commit()
                self.assertEqual(_run(conn, "SELECT v FROM w"), [(42,)])
                # The same with an explicit BEGIN on an autocommit connection, with
                # a UTF8 client so that the server (not the driver) rejects the name.
                conn.rollback()
                conn.set_client_encoding("UTF8")
                conn.autocommit = True
                _run(conn, "BEGIN")
                _run(conn, "INSERT INTO w VALUES (43)")
                with self.assertRaises(UnsupportedMaterializedViewError):
                    generate_materialized_view(
                        conn,
                        f'CREATE VIEW mv AS SELECT id, x AS "{euro22}" FROM t',
                        dialect=Dialect.POSTGRES,
                    )
                _run(conn, "COMMIT")
                self.assertEqual(_run(conn, "SELECT v FROM w ORDER BY v"), [(42,), (43,)])
                conn.autocommit = False
            finally:
                conn.rollback()
                conn.close()

            # 2) EUC_JP database: "é" is 3 bytes in EUC_JP (25 * 3 = 75 > 63
            #    bytes, though only 50 bytes in UTF-8), so the server truncates
            #    "é"*25 to 21 chars (63 bytes). Registration and maintenance must
            #    match the live view in names, types, and rows.
            with admin.cursor() as cur:
                cur.execute("DROP DATABASE IF EXISTS mv_env_eucjp")
                cur.execute(
                    "CREATE DATABASE mv_env_eucjp ENCODING 'EUC_JP' "
                    "LC_COLLATE 'C' LC_CTYPE 'C' TEMPLATE template0"
                )
            conn = psycopg2.connect(PG_DSN, dbname="mv_env_eucjp")
            try:
                c25 = "é" * 25
                _run(conn, f'CREATE TABLE t (id INT PRIMARY KEY, "{c25}" INT NOT NULL)')
                _run(conn, "INSERT INTO t VALUES (1, 10), (2, 20)")
                _run(conn, f'CREATE VIEW live_ejp AS SELECT id, "{c25}" FROM t')
                conn.commit()
                mgr = MaterializedViewManager(conn, dialect=Dialect.POSTGRES)
                mgr.register_view(f'CREATE VIEW v_ejp AS SELECT id, "{c25}" FROM t')

                def check_ejp(step: str) -> None:
                    self.assertEqual(
                        _typed(conn, "SELECT * FROM v_ejp"),
                        _typed(conn, "SELECT * FROM live_ejp"),
                        f"EUC_JP v_ejp after {step}",
                    )

                check_ejp("populate")
                _run(conn, "INSERT INTO t VALUES (3, 30)")
                conn.commit()
                check_ejp("insert")
                _run(conn, f'UPDATE t SET "{c25}" = 99 WHERE id = 1')
                conn.commit()
                check_ejp("update")
                _run(conn, "DELETE FROM t WHERE id = 2")
                conn.commit()
                check_ejp("delete")
                _run(conn, "INSERT INTO t VALUES (9, 999)")
                conn.rollback()
                check_ejp("rollback")
            finally:
                conn.rollback()
                conn.close()
        finally:
            with admin.cursor() as cur:
                for db in dbs:
                    cur.execute(f"DROP DATABASE IF EXISTS {db}")
            admin.close()

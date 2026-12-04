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
import warnings
from collections import Counter
from typing import Any, Iterator, List, Sequence
from urllib.parse import unquote, urlsplit

import pytest

from matview import MaterializedViewManager, UnsupportedMaterializedViewError, generate_materialized_view
from matview.engines import Dialect
from matview.name_binding import (
    guard_mysql_temporary_tables,
    mysql_creates_temporary_table,
    pg_dollar_quote,
    pg_pinned_search_path,
    qualify_pg_query,
    qualify_pg_view_sources,
    view_relations,
)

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
        assert config == ["search_path=mv_env, public, pg_temp"], (name, config)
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
        assert config == ["search_path=mv_env, pg_temp"], config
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
        if "set_config('search_path'" in sql and params == ('"$user", mv_env',):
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


# --- schema-qualified columns under shadowing aliases ----------------------------

_SHADOW_UNIT = [
    # An inner alias named like the table of a schema-qualified column is renamed,
    # so the column still names the outer relation once its schema is dropped.
    (
        "SELECT (SELECT count(*) FROM u AS t WHERE t.g = s.t.g) FROM s.t",
        'SELECT (SELECT count(*) FROM <u> AS "mv_inner_t" WHERE "mv_inner_t".g = t.g) FROM s.t',
    ),
    (
        'SELECT 1 FROM t WHERE EXISTS (SELECT 1 FROM u "t" WHERE T.g = "s".t.g)',
        'SELECT 1 FROM <t> WHERE EXISTS (SELECT 1 FROM <u> "mv_inner_t" WHERE "mv_inner_t".g = t.g)',
    ),
    (
        "SELECT (SELECT max(t.g) FROM (SELECT g FROM u) t WHERE t.g = s.t.g) FROM t",
        'SELECT (SELECT max("mv_inner_t".g) FROM (SELECT g FROM <u>) "mv_inner_t" WHERE "mv_inner_t".g = t.g) FROM <t>',
    ),
    # A CTE reference exposes its name too: it gets an alias.
    (
        "WITH x AS (SELECT 1) SELECT (WITH t AS (SELECT g FROM u) SELECT count(t.*) FROM t WHERE s.t.g > 0) FROM t",
        'WITH x AS (SELECT 1) SELECT (WITH t AS (SELECT g FROM <u>) SELECT count("mv_inner_t".*) '
        'FROM t AS "mv_inner_t" WHERE t.g > 0) FROM <t>',
    ),
    # Shadowing aliases at two depths; a derived table's body cannot see its siblings.
    (
        "SELECT (SELECT 1 FROM u t WHERE EXISTS (SELECT 1 FROM w AS t WHERE t.g = s.t.g) AND t.g = 1) FROM t",
        'SELECT (SELECT 1 FROM <u> "mv_inner_t" WHERE EXISTS (SELECT 1 FROM <w> AS "mv_inner_t" '
        'WHERE "mv_inner_t".g = t.g) AND "mv_inner_t".g = 1) FROM <t>',
    ),
    (
        "SELECT (SELECT 1 FROM u AS t, (SELECT t.g, s.t.v) x WHERE t.g = 1) FROM t",
        "SELECT (SELECT 1 FROM <u> AS t, (SELECT t.g, t.v) x WHERE t.g = 1) FROM <t>",
    ),
    # A LATERAL one can.
    (
        "SELECT (SELECT 1 FROM u AS t, LATERAL (SELECT t.g, s.t.v) x WHERE t.g = 1) FROM t",
        'SELECT (SELECT 1 FROM <u> AS "mv_inner_t", LATERAL (SELECT "mv_inner_t".g, t.v) x WHERE "mv_inner_t".g = 1) '
        "FROM <t>",
    ),
    # A function's arguments see the items before it, not itself.
    (
        "SELECT (SELECT 1 FROM v CROSS JOIN generate_series(1, s.t.g) AS t(n)) FROM t",
        "SELECT (SELECT 1 FROM <v> CROSS JOIN generate_series(1, t.g) AS t(n)) FROM <t>",
    ),
    (
        "SELECT (SELECT 1 FROM u t CROSS JOIN generate_series(1, s.t.g) g) FROM t",
        'SELECT (SELECT 1 FROM <u> "mv_inner_t" CROSS JOIN generate_series(1, t.g) g) FROM <t>',
    ),
    # ON sees its own join, a parenthesized one included.
    (
        "SELECT (SELECT 1 FROM (v JOIN u AS t ON t.g = s.t.g) JOIN w ON true) FROM t",
        'SELECT (SELECT 1 FROM (<v> JOIN <u> AS "mv_inner_t" ON "mv_inner_t".g = t.g) JOIN <w> ON true) FROM <t>',
    ),
    # Nothing between the column and its relation exposes the name: no alias changes.
    (
        "SELECT s.t.g, (SELECT count(*) FROM u AS t WHERE t.g = 1) FROM t",
        "SELECT t.g, (SELECT count(*) FROM <u> AS t WHERE t.g = 1) FROM <t>",
    ),
    (
        "SELECT (SELECT s.t.g FROM s.t WHERE t.id = 1) FROM u AS t",
        "SELECT (SELECT t.g FROM s.t WHERE t.id = 1) FROM <u> AS t",
    ),
    (
        'SELECT (SELECT count(*) FROM u AS "T" WHERE "T".g = s.t.g) FROM t',
        'SELECT (SELECT count(*) FROM <u> AS "T" WHERE "T".g = t.g) FROM <t>',
    ),
    ("SELECT db.s.t.g, db.s.t.* FROM t", "SELECT t.g, t.* FROM <t>"),
    # Members of a parenthesized join without an alias are in scope outside it.
    (
        "SELECT (SELECT 1 FROM (v CROSS JOIN u AS t) WHERE t.g = s.t.g) FROM t",
        'SELECT (SELECT 1 FROM (<v> CROSS JOIN <u> AS "mv_inner_t") WHERE "mv_inner_t".g = t.g) FROM <t>',
    ),
    (
        "SELECT (SELECT 1 FROM ((v CROSS JOIN u AS t)) WHERE t.g = s.t.g) FROM t",
        'SELECT (SELECT 1 FROM ((<v> CROSS JOIN <u> AS "mv_inner_t")) WHERE "mv_inner_t".g = t.g) FROM <t>',
    ),
    # Items without an alias that expose no name capture nothing.
    (
        "SELECT (SELECT 1 FROM (SELECT g FROM u) WHERE s.t.g = 1) FROM t",
        "SELECT (SELECT 1 FROM (SELECT g FROM <u>) WHERE t.g = 1) FROM <t>",
    ),
    (
        "SELECT (SELECT 1 FROM (VALUES (1)) WHERE s.t.g = 1) FROM t",
        "SELECT (SELECT 1 FROM (VALUES (1)) WHERE t.g = 1) FROM <t>",
    ),
]


@pytest.mark.parametrize("sql,expected", _SHADOW_UNIT)
def test_schema_qualified_columns_keep_their_relation_under_shadowing_aliases(sql: str, expected: str) -> None:
    sources = {"t": "s", "u": "s", "v": "s", "w": "s"}
    want = expected
    for name in sources:
        want = want.replace(f"<{name}>", f'"s".{name}')
    assert qualify_pg_query(sql, sources) == want


@pytest.mark.parametrize(
    "sql",
    [
        # The shadowing item cannot be given another name, or a bare word could be its whole row.
        "SELECT (SELECT count(*) FROM generate_series(1, 2) WHERE s.generate_series.g > 0) FROM s.generate_series",
        "SELECT (SELECT count(t) FROM u AS t WHERE t.g = s.t.g) FROM t",
        'SELECT (SELECT count(*) FROM u AS t WHERE t.g = s.t.g AND 1 = "mv_inner_t".x) FROM t',
    ],
)
def test_a_shadow_that_cannot_be_renamed_is_refused(sql: str) -> None:
    with pytest.raises(UnsupportedMaterializedViewError, match="rename"):
        qualify_pg_query(sql, {"t": "s", "u": "s", "generate_series": "s"})


def test_a_shadow_refusal_names_the_view() -> None:
    from matview.logical_ir import ViewSpec

    sql = "SELECT (SELECT count(t) FROM u AS t WHERE t.g = s.t.g) AS c FROM t"
    view = ViewSpec(
        view_name="mv", raw_select_sql=sql, base_table="t", joins=[], referenced_tables=["t", "u"], select_items=[]
    )
    with pytest.raises(UnsupportedMaterializedViewError, match="View 'mv': .*rename"):
        qualify_pg_view_sources(view, {"t": "s", "u": "s"})


def test_the_new_alias_of_a_long_name_fits_an_identifier() -> None:
    name = "y" * 60
    sql = f"SELECT (SELECT 1 FROM u {name} WHERE {name}.g = s.{name}.g) FROM {name}"
    out = qualify_pg_query(sql, {name: "s", "u": "s"})
    alias = out.split('"s".u "', 1)[1].split('"', 1)[0]
    assert alias.startswith("mv_inner_") and len(alias.encode()) <= 63
    assert out == f'SELECT (SELECT 1 FROM "s".u "{alias}" WHERE "{alias}".g = {name}.g) FROM "s".{name}'


# Every way an item of a subquery's FROM can expose the name of the outer table
# (``{o}`` is the outer relation's column, schema-qualified), plus items that do not.
_INNER = {
    "alias": "SELECT count(*) FROM {s}u AS t WHERE t.g = {o}",
    "bare_alias": "SELECT count(*) FROM {s}u t WHERE t.g = {o}",
    "quoted_alias": 'SELECT count(*) FROM {s}u AS "t" WHERE T.g = {o}',
    "folded_alias": "SELECT count(*) FROM {s}u AS T WHERE t.g = {o}",
    "star": "SELECT count(t.*) FROM {s}u t WHERE t.g = {o} AND t.w > 0",
    "derived": "SELECT count(*) FROM (SELECT g, w FROM {s}u) AS t WHERE t.g = {o}",
    "lateral": "SELECT count(*) FROM {s}v, LATERAL (SELECT g FROM {s}u WHERE u.g = v.g) t WHERE t.g = {o}",
    "values": "SELECT count(*) FROM (VALUES (1), (2)) AS t(g) WHERE t.g = {o}",
    "function": "SELECT count(*) FROM generate_series(1, 2) AS t(g) WHERE t.g = {o}",
    "unnest": "SELECT count(*) FROM unnest(ARRAY[1, 2, 2]) t(g) WHERE t.g = {o}",
    "cte": "WITH t AS (SELECT g FROM {s}u) SELECT count(*) FROM t WHERE t.g = {o}",
    "joined": "SELECT count(*) FROM {s}v JOIN {s}u AS t ON t.g = v.g WHERE t.g = {o}",
    "in_on": "SELECT count(*) FROM {s}u AS t JOIN {s}v ON v.g = {o} AND t.g = v.g",
    "nested": "SELECT count(*) FROM {s}v WHERE v.g = 9 OR EXISTS (SELECT 1 FROM {s}u t WHERE t.g = {o})",
    "two_deep": "SELECT count(*) FROM {s}u t WHERE EXISTS (SELECT 1 FROM {s}v AS t WHERE t.g = {o}) AND t.g > 0",
    "sibling": "SELECT count(*) FROM {s}u AS t, (SELECT {o} AS og) x WHERE t.g = x.og",
    "union": "SELECT count(*) FROM (SELECT g FROM {s}u t WHERE t.g = {o} UNION ALL SELECT g FROM {s}v t WHERE t.g = {o}) y",
    "no_shadow": "SELECT count(*) FROM {s}u AS x WHERE x.g = {o}",
    "other_case": 'SELECT count(*) FROM {s}u AS "T" WHERE "T".g = {o}',
    "self": "SELECT count(*) FROM {s}t WHERE {o} = 1",
    "unaliased": "SELECT count(*) FROM {s}u WHERE u.g = {o}",
}
_QUALIFIED = {
    "plain": "mv_env.t.g",
    "quoted": '"mv_env"."t".g',
    "folded": "MV_ENV.T.G",
    "catalog": "{db}.mv_env.t.g",
}
_OUTER = {
    "select": "SELECT t.id, ({q}) AS c FROM {s}t",
    "exists": "SELECT t.id, t.g FROM {s}t WHERE EXISTS ({q} HAVING count(*) > 0)",
    "not_exists": "SELECT t.id, t.g FROM {s}t WHERE NOT EXISTS ({q} HAVING count(*) > 0)",
    "grouped": "SELECT t.g, SUM(t.v) AS s, COUNT(*) AS c FROM {s}t WHERE t.v >= ({q}) GROUP BY t.g",
}


def _shadow_cases(db: str, schema: str) -> List[tuple]:
    """Every inner shape under one outer shape and spelling (both rotated), and
    every outer shape and spelling with the plain shadowing alias."""
    picks = []
    for i, inner in enumerate(_INNER):
        picks.append((list(_OUTER)[i % len(_OUTER)], inner, list(_QUALIFIED)[i % len(_QUALIFIED)]))
    picks += [(o, "alias", q) for o in _OUTER for q in _QUALIFIED]
    picks += [(o, "two_deep", "plain") for o in _OUTER]
    cases = []
    for outer, inner, spelled in dict.fromkeys(picks):
        o = _QUALIFIED[spelled].format(db=db).replace("mv_env", schema).replace("MV_ENV", schema.upper())
        q = _INNER[inner].format(o=o, s="{s}")
        cases.append((f"{outer}-{inner}-{spelled}", _OUTER[outer].format(q=q, s="{s}")))
    return cases


@needs_pg
def test_pg_schema_qualified_columns_under_shadowing_aliases_match_the_view(pg: _Pg) -> None:
    """Every shape of the table above, after population and after writes, on one
    set of base tables (all the views are maintained by the same writes)."""
    _tables(pg)
    _run(
        pg.admin,
        "CREATE TABLE mv_env.v (id int PRIMARY KEY, g int NOT NULL);"
        "INSERT INTO mv_env.t VALUES (101, 1, 3, 'a'), (102, 2, 1, 'b'), (103, 7, 2, 'c');"
        "INSERT INTO mv_env.u VALUES (101, 1, 1); INSERT INTO mv_env.v VALUES (1, 1), (2, 9)",
    )
    conn = pg.connect(path="mv_env")
    db = str(_run(pg.admin, "SELECT current_database()")[0][0])
    registered, refused = [], []
    for n, (case, body) in enumerate(_shadow_cases(db, "mv_env")):
        sql = body.format(s="")
        _run(conn, sql)  # the case must be a valid view
        conn.commit()
        try:
            pg.register(conn, f"sh{n}", sql)
            conn.commit()
            registered.append((case, f"mv_env.sh{n}", body.format(s="mv_env.")))
        except UnsupportedMaterializedViewError as exc:
            conn.rollback()
            refused.append((case, str(exc)))
    # Shapes refused for reasons of their own (never the shadowing itself).
    assert not [r for r in refused if "-alias-" in r[0] or "rename" in r[1]], refused
    assert len(registered) >= len(_INNER), refused

    def check(stage: str) -> None:
        wrong = []
        for case, mv, live in registered:
            got, want = _run(pg.admin, f"SELECT * FROM {mv}"), _run(pg.admin, live)
            if _bag(got) != _bag(want):
                wrong.append((case, got, want))
        assert not wrong, f"{stage}: {len(wrong)} diverge: {wrong[:4]}"

    check("populated")
    writer = pg.connect(autocommit=True, path="mv_env")
    for stmt in (
        "INSERT INTO mv_env.u VALUES (1, 7, 2), (2, 2, 3)",
        "INSERT INTO mv_env.t VALUES (1, 1, 5, 'a'), (2, 9, 9, 'b')",
        "UPDATE mv_env.t SET g = 2 WHERE id = 101",
        "UPDATE mv_env.u SET g = 9 WHERE id = 101",
        "INSERT INTO mv_env.v VALUES (3, 2), (4, 7)",
        "DELETE FROM mv_env.u WHERE id = 1",
        "DELETE FROM mv_env.t WHERE id = 102",
    ):
        _run(writer, stmt)
        check(stmt)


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
    with pytest.raises(UnsupportedMaterializedViewError, match="TEMPORARY"):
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
    with pytest.raises(UnsupportedMaterializedViewError, match="TEMPORARY"):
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

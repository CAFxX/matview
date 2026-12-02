"""COUNT(*) reads no column: UPDATEs of unread columns must not maintain the view.

Contract: ``COUNT(*)`` counts rows, so the ``*`` of a ``COUNT(*)`` reads no
column of its source. The columns a view reads are those named in its query
(select list, WHERE, GROUP BY, HAVING, join conditions, aggregate arguments,
window clauses, ...); only a real star (``SELECT *``, ``t.*``) reads every
column. An UPDATE of a column the view does not read can change neither its
result nor its row multiplicities, so it must write nothing to the
materialized view; an UPDATE of a read column (or of the primary key) must keep
the view exactly equal to its original query.

* ``test_view_read_column_names`` pins the AST read-set function (no database).
* ``test_count_star_views_match_live_view`` is the differential oracle: the
  original SELECT executed on the same native database state, compared exactly
  (``test_native_bulk_statements.Env.check``), after INSERT/UPDATE/DELETE of
  unread columns, read columns, the primary key and a joined dimension.
* ``test_unread_column_update_writes_nothing`` counts the maintenance writes of
  an UPDATE (SQLite: ``total_changes``; MySQL/MariaDB: the handler write
  counters, against an identical table without views) and requires zero for an
  unread column and a positive count for a read one (the counter is live).
  PostgreSQL is excluded (known gap, see TODO.md): its statement-level
  transition-table triggers cannot filter by column list.

Engines: as in ``test_native_bulk_statements.py`` (``POSTGRES_DSN``,
``MYSQL_DSN``, otherwise SQLite). Runtime: one shared environment per target.
"""

from __future__ import annotations

from typing import Any, List, Optional, Set

import pytest
from sqlglot import exp as sqlglot_exp

import test_native_bulk_statements as h
from matview.engines import Dialect
from matview.sql_frontend import parse_sql_ast, view_read_column_names
from test_native_bulk_statements import Env, Target, ViewDef

# --------------------------------------------------------------------------
# The read-set function
# --------------------------------------------------------------------------

def _NOT_TEXT(_expr: Any) -> bool:
    """No MIN/MAX argument, group key or DISTINCT item can be a spelling-sensitive text."""
    return False


def _s_is_text(expr: Any) -> bool:
    """Only the column `s` is a case-insensitive text column."""
    return any(c.name.lower() == "s" for c in expr.find_all(sqlglot_exp.Column))


READ_SETS = [
    ("SELECT COUNT(*) FROM t", set()),
    ("SELECT COUNT(*) AS c FROM t GROUP BY g", {"g"}),
    ("SELECT g, COUNT(*), SUM(v) FROM t GROUP BY g", {"g", "v"}),
    ("SELECT COUNT(*) FROM t WHERE w > 0", {"w"}),
    ("SELECT g, COUNT(*) FROM t GROUP BY g HAVING SUM(v) > 1", {"g", "v"}),
    ("SELECT d.name, COUNT(*) FROM t JOIN d ON t.g = d.g GROUP BY d.name", {"name", "g"}),
    ("SELECT COUNT(*) OVER (PARTITION BY g ORDER BY v) FROM t", {"g", "v"}),
    ("SELECT COUNT(*) FILTER (WHERE w > 0) FROM t", {"w"}),
    ("SELECT COUNT(DISTINCT v), COUNT(*) FROM t", {"v"}),
    ("SELECT COUNT(*) FROM t WHERE EXISTS (SELECT 1 FROM d WHERE d.g = t.g)", {"g"}),
    ("SELECT COUNT(*) FROM (SELECT g FROM t) AS s", {"g"}),
    # Join columns named only by USING / NATURAL are read on every table of the join.
    ("SELECT COUNT(*) FROM a JOIN b USING (k)", {"k"}),
    ("SELECT COUNT(*) FROM a LEFT JOIN b USING (k)", {"k"}),
    ("SELECT COUNT(*) FROM a FULL JOIN b USING (k, j)", {"k", "j"}),
    ("SELECT t.w, COUNT(*) FROM t JOIN u USING (g) GROUP BY t.w", {"w", "g"}),
    ("SELECT COUNT(*) FROM (a JOIN b USING (k)) JOIN c USING (z)", {"k", "z"}),
    ("WITH c AS (SELECT 1 FROM a JOIN b USING (k)) SELECT COUNT(*) FROM c", {"k"}),
    ("SELECT COUNT(*) FROM t WHERE EXISTS (SELECT 1 FROM a JOIN b USING (k))", {"k"}),
    # The USING names may be spelled as string literals or quoted, in any case.
    ("SELECT COUNT(*) FROM a JOIN b USING ('c')", {"c"}),
    ('SELECT COUNT(*) FROM a JOIN b USING ("c")', {"c"}),
    ("SELECT COUNT(*) FROM a JOIN b USING (K, 'J')", {"k", "j"}),
    ("SELECT COUNT(*) FROM a LEFT JOIN b USING ('Mixed')", {"mixed"}),
    # An order-sensitive aggregate without a total order depends on the scan order
    # (PK, indexes): every column is read.
    ("SELECT a, COUNT(*), GROUP_CONCAT(b) FROM t GROUP BY a", None),
    ("SELECT a, COUNT(*), JSON_GROUP_ARRAY(b) FROM t GROUP BY a", None),
    ("SELECT COUNT(*), GROUP_CONCAT(b, ',') FROM t", None),
    ("SELECT COUNT(*) FROM t HAVING GROUP_CONCAT(b) > ''", None),
    ("SELECT COUNT(*), (SELECT GROUP_CONCAT(b) FROM u) FROM t", None),
    # A bare (neither aggregated nor grouped) column shows the value of whichever row the
    # scan meets first.
    ("SELECT g, v, COUNT(*) FROM t GROUP BY g", None),
    ("SELECT v, COUNT(*) FROM t", None),
    ("SELECT g, COUNT(*), (SELECT MAX(x) FROM u WHERE u.k = t.v) FROM t GROUP BY g", None),
    ("SELECT g + 1, COUNT(*) FROM t GROUP BY g", {"g"}),
    ("SELECT g, COUNT(*) AS n FROM t GROUP BY g HAVING n > 1", {"g", "n"}),
    ("SELECT g, COUNT(*) AS n FROM t GROUP BY g ORDER BY n, g", {"g", "n"}),
    ("SELECT t.g, COUNT(*) FROM t GROUP BY 1", {"g"}),
    # Order-dependent windows and row limits likewise.
    ("SELECT ROW_NUMBER() OVER (PARTITION BY g ORDER BY v), COUNT(*) FROM t", None),
    ("SELECT COUNT(*) OVER (ORDER BY v ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) FROM t", None),
    ("SELECT g, COUNT(*) FROM t GROUP BY g ORDER BY g LIMIT 1", None),
    ("SELECT COUNT(*) FROM a NATURAL JOIN b", None),
    ("SELECT COUNT(*) FROM a NATURAL LEFT JOIN b", None),
    ("SELECT COUNT(*) FROM t WHERE EXISTS (SELECT 1 FROM a NATURAL JOIN b)", None),
    ("SELECT * FROM t", None),
    ("SELECT t.* FROM t", None),
    ("SELECT COUNT(*), t.* FROM t GROUP BY id", None),
    ("SELECT COUNT(*) FROM (SELECT * FROM t) AS s", None),
]


@pytest.mark.parametrize("sql,expected", READ_SETS, ids=[s for s, _ in READ_SETS])
def test_view_read_column_names(sql: str, expected: Optional[Set[str]]) -> None:
    assert view_read_column_names(parse_sql_ast(sql, dialect=Dialect.SQLITE), Dialect.SQLITE, _NOT_TEXT) == expected


# MIN/MAX, group keys and DISTINCT over a spelling-sensitive text column (`s`) pick the
# spelling the scan meets first, so the view reads every column; the same shapes over
# a non-text column keep their precise read set, and with no classifier every key
# counts as unclassifiable.
TEXT_SPELLING = [
    ("SELECT g, MIN(s), COUNT(*) FROM t GROUP BY g", None),
    ("SELECT g, MAX(s), COUNT(*) FROM t GROUP BY g", None),
    ("SELECT g, MIN(v), COUNT(*) FROM t GROUP BY g", {"g", "v"}),
    ("SELECT s, COUNT(*) FROM t GROUP BY s", None),
    ("SELECT s, COUNT(*) FROM t GROUP BY 1", None),
    ("SELECT g, s, COUNT(*) FROM t GROUP BY 1, 2", None),
    ("SELECT g, COUNT(*) FROM t GROUP BY g", {"g"}),
    ("SELECT g, COUNT(*) FROM t GROUP BY 1", {"g"}),
    ("SELECT g, s, COUNT(*) FROM t GROUP BY ROLLUP (g, s)", None),
    ("SELECT DISTINCT s FROM t", None),
    ("SELECT DISTINCT g, v FROM t", {"g", "v"}),
    ("SELECT g FROM t UNION SELECT s FROM u", None),
    ("SELECT g FROM t UNION SELECT v FROM u", {"g", "v"}),
    ("SELECT g FROM t UNION ALL SELECT v FROM u", {"g", "v"}),
    ("SELECT COUNT(DISTINCT s), COUNT(*) FROM t", {"s"}),
    ("SELECT COUNT(*) FROM t WHERE s = 'x'", {"s"}),
    ("SELECT g, MIN(s), COUNT(*) OVER (PARTITION BY g) FROM t GROUP BY g, s", None),
]


@pytest.mark.parametrize("dialect", [Dialect.SQLITE, Dialect.MYSQL], ids=["sqlite", "mysql"])
@pytest.mark.parametrize("sql,expected", TEXT_SPELLING, ids=[s for s, _ in TEXT_SPELLING])
def test_view_read_column_names_text_spelling(dialect: Dialect, sql: str, expected: Optional[Set[str]]) -> None:
    ast = parse_sql_ast(sql, dialect=dialect)
    assert view_read_column_names(ast, dialect, _s_is_text) == expected


# Without a classifier every MIN/MAX argument, group key and DISTINCT item counts as
# unclassifiable; a query with none of them needs no classifier.
NO_CLASSIFIER = [
    ("SELECT g, MIN(s), COUNT(*) FROM t GROUP BY g", None),
    ("SELECT g, COUNT(*) FROM t GROUP BY g", None),
    ("SELECT DISTINCT g FROM t", None),
    ("SELECT COUNT(*) FROM t", set()),
    ("SELECT SUM(v), COUNT(*) FROM t WHERE w > 0", {"v", "w"}),
]


@pytest.mark.parametrize("sql,expected", NO_CLASSIFIER, ids=[s for s, _ in NO_CLASSIFIER])
def test_view_read_column_names_without_classifier(sql: str, expected: Optional[Set[str]]) -> None:
    assert view_read_column_names(parse_sql_ast(sql, dialect=Dialect.SQLITE), Dialect.SQLITE) == expected


# Constructs the AST does not spell as Column nodes read columns too.
READ_SETS_OTHER = [
    (Dialect.POSTGRES, "SELECT COUNT(*) FROM a AS t WHERE t IS NOT NULL", None),  # whole-row reference
    (Dialect.POSTGRES, "SELECT x, COUNT(*) FROM a AS t GROUP BY x HAVING MAX(t::text) > ''", None),
    (Dialect.POSTGRES, "SELECT COUNT(*) FROM a", set()),
    (Dialect.POSTGRES, "SELECT COUNT(*) FROM a CROSS JOIN b", set()),
    (Dialect.POSTGRES, "SELECT COUNT(*) FROM a PIVOT(SUM(x) FOR k IN (1, 2))", None),
    (Dialect.MYSQL, "SELECT COUNT(*) FROM a NATURAL RIGHT JOIN b", None),
    (Dialect.MYSQL, "SELECT COUNT(*) FROM a USE INDEX (ix)", set()),
    (Dialect.MYSQL, "SELECT COUNT(*) FROM a JOIN b USING (`C`)", {"c"}),
    (Dialect.MYSQL, "SELECT COUNT(*) FROM a JOIN b USING ('c')", {"c"}),
    (Dialect.MYSQL, "SELECT a, COUNT(*), GROUP_CONCAT(b SEPARATOR ';') FROM t GROUP BY a", None),
    (Dialect.MYSQL, "SELECT a, COUNT(*), JSON_ARRAYAGG(b) FROM t GROUP BY a", None),
    (Dialect.POSTGRES, "SELECT a, COUNT(*), STRING_AGG(b, ',') FROM t GROUP BY a", None),
    (Dialect.POSTGRES, "SELECT a, COUNT(*), ARRAY_AGG(b) FROM t GROUP BY a", None),
    (Dialect.POSTGRES, 'SELECT COUNT(*) FROM a JOIN b USING ("C")', {"c"}),
    # Order-insensitive aggregates keep their precise read set.
    (Dialect.POSTGRES, "SELECT a, COUNT(*), SUM(b), MIN(c), MAX(c), BOOL_AND(d) FROM t GROUP BY a", {"a", "b", "c", "d"}),
]


@pytest.mark.parametrize("dialect,sql,expected", READ_SETS_OTHER, ids=[s for _, s, _ in READ_SETS_OTHER])
def test_view_read_column_names_other_constructs(dialect: Dialect, sql: str, expected: Optional[Set[str]]) -> None:
    assert view_read_column_names(parse_sql_ast(sql, dialect=dialect), dialect, _NOT_TEXT) == expected


# --------------------------------------------------------------------------
# Native differential and write-counter tests
# --------------------------------------------------------------------------

_COLS = "id {i} PRIMARY KEY, g {i}, v {b}, w {i}, pad VARCHAR(20)"
_UCOLS = "id {i} PRIMARY KEY, g {i}, y {i}"
_PQCOLS = "id {i} PRIMARY KEY, k {i}, z {i}"
SCHEMA = {
    "postgres": [
        "CREATE TABLE d (g INT PRIMARY KEY, name VARCHAR(20) NOT NULL)",
        "CREATE TABLE t (" + _COLS.format(i="INT", b="BIGINT") + ")",
        "CREATE TABLE u (" + _UCOLS.format(i="INT") + ")",
        "CREATE TABLE p (" + _PQCOLS.format(i="INT") + ")",
        "CREATE TABLE q (" + _PQCOLS.format(i="INT") + ")",
    ],
    "mysql": [
        "CREATE TABLE d (g INT PRIMARY KEY, name VARCHAR(20) NOT NULL) ENGINE=InnoDB",
        "CREATE TABLE t (" + _COLS.format(i="INT", b="BIGINT") + ") ENGINE=InnoDB",
        "CREATE TABLE t0 (" + _COLS.format(i="INT", b="BIGINT") + ") ENGINE=InnoDB",
        "CREATE TABLE u (" + _UCOLS.format(i="INT") + ") ENGINE=InnoDB",
        "CREATE TABLE p (" + _PQCOLS.format(i="INT") + ") ENGINE=InnoDB",
        "CREATE TABLE q (" + _PQCOLS.format(i="INT") + ") ENGINE=InnoDB",
    ],
    "sqlite": [
        "CREATE TABLE d (g INTEGER PRIMARY KEY, name VARCHAR(20) NOT NULL)",
        "CREATE TABLE t (" + _COLS.format(i="INTEGER", b="INTEGER") + ")",
        "CREATE TABLE u (" + _UCOLS.format(i="INTEGER") + ")",
        "CREATE TABLE p (" + _PQCOLS.format(i="INTEGER") + ")",
        "CREATE TABLE q (" + _PQCOLS.format(i="INTEGER") + ")",
    ],
}

VIEWS = [
    # COUNT(*) alone: reads no column of t at all.
    ViewDef("c_all", "SELECT COUNT(*) AS c FROM t"),
    ViewDef("c_g", "SELECT g, COUNT(*) AS c FROM t GROUP BY g"),
    ViewDef("c_gs", "SELECT g, COUNT(*) AS c, SUM(v) AS s FROM t GROUP BY g"),
    ViewDef("c_wh", "SELECT g, COUNT(*) AS c FROM t WHERE w > 0 GROUP BY g"),
    ViewDef("c_hv", "SELECT g, COUNT(*) AS c FROM t GROUP BY g HAVING COUNT(*) > 1"),
    ViewDef("c_j", "SELECT d.g, COUNT(*) AS c FROM t JOIN d ON t.g = d.g GROUP BY d.g", join=True),
    # Join columns named only by USING / NATURAL are still read.
    ViewDef("c_using", "SELECT COUNT(*) AS c FROM t JOIN u USING (g)", join=True),
    # NATURAL reads every column of both tables (kept off t, whose unread column the
    # write-counter test updates).
    ViewDef("c_natural", "SELECT COUNT(*) AS c FROM p NATURAL JOIN q", join=True),
    ViewDef("c_natural_left", "SELECT COUNT(*) AS c FROM p NATURAL LEFT JOIN q", join=True),
    ViewDef("c_left_using", "SELECT COUNT(*) AS c FROM t LEFT JOIN u USING (g)", join=True),
    ViewDef("c_using_case", "SELECT COUNT(*) AS c FROM t JOIN u USING (G)", join=True),
    ViewDef("c_using_g", "SELECT t.w, COUNT(*) AS c FROM t JOIN u USING (g) GROUP BY t.w", join=True),
]

SEED_T = [
    (i, None if i % 13 == 0 else i % 6, None if i % 11 == 0 else (i * 37) % 101 - 30,
     None if i % 7 == 0 else i % 5, "init")
    for i in range(1, 41)
]


def _lit(v: Any) -> str:
    return "NULL" if v is None else (f"'{v}'" if isinstance(v, str) else str(v))


# USING spelled as a string literal, in backticks or double-quoted (engine-specific).
USING_SPELLINGS = {
    "sqlite": ["'g'", "`g`", '"g"', "'G'"],
    "mysql": ["`g`", "`G`"],
    "postgres": ['"g"'],
}


@pytest.fixture(scope="module", params=h._params())
def env(request: pytest.FixtureRequest):
    target: Target = request.param
    e = Env(target, views=VIEWS, schema_sql=SCHEMA[target.family], seed=False)
    cur = e.conn.cursor()
    cur.execute("INSERT INTO d (g, name) VALUES " + ", ".join(f"({g}, 'n{g % 3}')" for g in range(8)))
    values = ", ".join("(" + ", ".join(_lit(x) for x in r) + ")" for r in SEED_T)
    for tbl in ("t", "t0") if target.family == "mysql" else ("t",):
        cur.execute(f"INSERT INTO {tbl} (id, g, v, w, pad) VALUES {values}")
    cur.execute("INSERT INTO u (id, g, y) VALUES " + ", ".join(
        f"({i}, {i % 8}, {i})" for i in range(1, 25)))
    pq = ", ".join(f"({i}, {i % 4}, {i % 3})" for i in range(1, 13))
    cur.execute(f"INSERT INTO p (id, k, z) VALUES {pq}")
    cur.execute("INSERT INTO q (id, k, z) VALUES " + ", ".join(f"({i}, {i % 4}, {i % 2})" for i in range(2, 14)))
    e.conn.commit()
    for i, spelling in enumerate(USING_SPELLINGS[target.family]):
        vd = ViewDef(f"c_using_sp{i}", f"SELECT COUNT(*) AS c FROM t JOIN u USING ({spelling})", join=True)
        e.views.append(vd)
        e.register(vd)
    e.check("initial population")
    yield e
    e.close()


SEQUENCE: List[str] = [
    # unread column
    "UPDATE t SET pad = 'x1'",
    "UPDATE t SET pad = NULL WHERE id % 2 = 0",
    "UPDATE t SET pad = pad",
    # read columns
    "UPDATE t SET v = v + 1 WHERE id % 3 = 0",
    "UPDATE t SET v = NULL WHERE id % 5 = 0",
    "UPDATE t SET w = CASE WHEN w IS NULL THEN 1 ELSE NULL END",
    "UPDATE t SET g = (COALESCE(g, 0) + 1) % 7 WHERE id % 4 = 0",
    "UPDATE t SET g = NULL WHERE id % 6 = 0",
    # read and unread together; no-op of a read column
    "UPDATE t SET v = COALESCE(v, 0) + 2, pad = 'both' WHERE id % 9 = 0",
    "UPDATE t SET g = g, v = v, w = w",
    # primary key
    "UPDATE t SET id = id + 1000 WHERE id % 8 = 0",
    # joined dimension
    "UPDATE d SET name = 'renamed' WHERE g = 3",
    "UPDATE d SET g = g + 20 WHERE g = 4",
    # the other side of a USING / NATURAL join: join column, unread column, key
    "UPDATE u SET g = g + 1 WHERE id % 3 = 0",
    "UPDATE u SET y = y + 1",
    "UPDATE u SET g = NULL WHERE id % 5 = 0",
    "UPDATE u SET id = id + 100 WHERE id % 4 = 0",
    "UPDATE t SET g = 7 WHERE id = 1",
    "UPDATE u SET g = 3 WHERE y > 20",
    "INSERT INTO u (id, g, y) VALUES (900, 1, 1), (901, NULL, 2)",
    "DELETE FROM u WHERE id % 6 = 0",
    # NATURAL join: every column of both tables is read
    "UPDATE p SET z = z + 1 WHERE id % 2 = 0",
    "UPDATE q SET z = 1",
    "UPDATE p SET k = NULL WHERE id % 5 = 0",
    "UPDATE q SET id = id + 50 WHERE id % 4 = 0",
    "INSERT INTO p (id, k, z) VALUES (80, 1, 1), (81, NULL, NULL)",
    "DELETE FROM q WHERE id % 3 = 0",
    # row insert / delete
    "INSERT INTO t (id, g, v, w, pad) VALUES (5001, 2, 5, 1, 'new'), (5002, NULL, NULL, NULL, NULL), (5003, 99, 1, 0, 'x')",
    "DELETE FROM t WHERE id % 7 = 0",
    "DELETE FROM t",
    "INSERT INTO t (id, g, v, w, pad) VALUES (6001, 1, 1, 1, 'again'), (6002, 1, 2, 2, 'again')",
    "UPDATE t SET pad = 'last'",
]


def test_count_star_views_match_live_view(env: Env) -> None:
    for sql in SEQUENCE:
        env.execute(sql)
        env.check(sql)
    # The same statements, rolled back: the views return to the live state.
    for sql in SEQUENCE[:6]:
        env.execute(sql)
    env.rollback()
    env.check("rollback")


# Order-sensitive aggregates (no total input order) depend on the scan order -- the
# PK, a covering index -- so every column of the table counts as read.
ORD_SCHEMA = {
    "sqlite": [SCHEMA["sqlite"][1], "CREATE INDEX ix_g_pad_v ON t (g, pad, v)"],
    "mysql": [SCHEMA["mysql"][1], "CREATE INDEX ix_g_pad_v ON t (g, pad, v)"],
}
ORD_VIEWS = {
    "sqlite": [
        ViewDef("o_gc", "SELECT g, COUNT(*) AS c, GROUP_CONCAT(v) AS s FROM t GROUP BY g"),
        ViewDef("o_json", "SELECT g, COUNT(*) AS c, JSON_GROUP_ARRAY(v) AS s FROM t GROUP BY g"),
    ],
    "mysql": [
        # (CAST: the MV and the live view report different driver type codes for a bare
        # GROUP_CONCAT, an unrelated, pre-existing difference.)
        ViewDef("o_gc", "SELECT g, COUNT(*) AS c, CAST(GROUP_CONCAT(v) AS CHAR(200)) AS s FROM t GROUP BY g"),
        ViewDef("o_json", "SELECT g, COUNT(*) AS c, JSON_ARRAYAGG(v) AS s FROM t GROUP BY g"),
    ],
}
ORD_SEQUENCE = [
    "UPDATE t SET v = 2 WHERE id % 2 = 1",
    "UPDATE t SET id = id + 100 WHERE id % 4 = 0",
    "UPDATE t SET pad = CASE WHEN pad = 'init' THEN 'a' ELSE 'init' END",
    "UPDATE t SET id = id + 100 WHERE id IN (1, 4)",
    "UPDATE t SET pad = 'z' WHERE id % 3 = 0",
    "UPDATE t SET w = 9",
]


@pytest.fixture(scope="module", params=h._params(("mysql", "sqlite")))
def ord_env(request: pytest.FixtureRequest):
    target: Target = request.param
    e = Env(target, views=[], schema_sql=ORD_SCHEMA[target.family], seed=False)
    cur = e.conn.cursor()
    values = ", ".join("(" + ", ".join(_lit(x) for x in r) + ")" for r in SEED_T)
    cur.execute(f"INSERT INTO t (id, g, v, w, pad) VALUES {values}")
    e.conn.commit()
    for vd in ORD_VIEWS[target.family]:
        e.views.append(vd)
        e.register(vd, accept_limitations=["ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE"])
    e.check("initial population")
    yield e
    e.close()


def test_order_sensitive_count_star_views_match_live_view(ord_env: Env) -> None:
    for sql in ORD_SEQUENCE:
        ord_env.execute(sql)
        ord_env.check(sql)


# A case-insensitive (SQLite NOCASE/RTRIM, MySQL default _ci) text MIN/MAX, group key or
# DISTINCT returns whichever spelling the engine's scan meets first, and a covering
# index (m, g, s) decides that order: `m` is not named by the view yet its change
# can change the live result with no trigger running. Such a view reads every column.
# (A plain `GROUP BY s` key shows a stale spelling on master too: TODO.md.)
CI_SCHEMA = {
    "sqlite": [
        "CREATE TABLE t (id INTEGER PRIMARY KEY, m INTEGER, g INTEGER, s TEXT COLLATE NOCASE, pad TEXT)",
        "CREATE INDEX ix ON t (m, g, s)",
        "CREATE TABLE r (id INTEGER PRIMARY KEY, m INTEGER, g INTEGER, s TEXT COLLATE RTRIM, pad TEXT)",
        "CREATE INDEX rx ON r (m, g, s)",
    ],
    "mysql": [
        "CREATE TABLE t (id BIGINT PRIMARY KEY, m BIGINT, g BIGINT, s VARCHAR(20), pad VARCHAR(40), INDEX ix (m, g, s)) ENGINE=InnoDB",
    ],
}
CI_VIEWS = {
    "sqlite": [
        ViewDef("s_min", "SELECT g, MIN(s) AS lo, COUNT(*) AS n FROM t GROUP BY g"),
        ViewDef("s_max", "SELECT g, MAX(s) AS hi, COUNT(*) AS n FROM t GROUP BY g"),
        ViewDef("s_dst", "SELECT DISTINCT s, COUNT(*) AS n FROM t GROUP BY s, g"),
        ViewDef("r_min", "SELECT g, MIN(s) AS lo, COUNT(*) AS n FROM r GROUP BY g"),
        ViewDef("r_max", "SELECT g, MAX(s) AS hi, COUNT(*) AS n FROM r GROUP BY g"),
    ],
    "mysql": [
        ViewDef("s_min", "SELECT g, MIN(s) AS lo, COUNT(*) AS n FROM t GROUP BY g"),
        ViewDef("s_max", "SELECT g, MAX(s) AS hi, COUNT(*) AS n FROM t GROUP BY g"),
        ViewDef("s_dst", "SELECT DISTINCT s, COUNT(*) AS n FROM t GROUP BY s, g"),
    ],
}
CI_SEED = {
    "t": "(4, NULL, 1, 'b', 'x'), (34, 2, 1, 'B', 'x'), (5, 1, 2, 'a', 'x'), (6, 3, 2, 'A', 'x'), (7, NULL, 3, 'Q', 'x'), (8, 9, 3, 'q', 'x'), (9, 2, 4, 'x', 'x')",
    # RTRIM: 'b' and 'b ' compare equal
    "r": "(4, NULL, 1, 'b ', 'x'), (34, 2, 1, 'b', 'x'), (5, 1, 2, 'a', 'x'), (6, 3, 2, 'a   ', 'x')",
}
CI_SEQUENCE = [
    "UPDATE {t} SET m = 5 WHERE id = 4",
    "UPDATE {t} SET m = NULL WHERE id = 34",
    "UPDATE {t} SET m = m + 1",
    "UPDATE {t} SET m = 7 WHERE id IN (5, 7)",
    # (a bulk UPDATE of m can also leave a stale spelling on master: TODO.md)
]


@pytest.fixture(scope="module", params=h._params(("mysql", "sqlite")))
def ci_env(request: pytest.FixtureRequest):
    target: Target = request.param
    e = Env(target, views=[], schema_sql=CI_SCHEMA[target.family], seed=False)
    cur = e.conn.cursor()
    for tbl in ("t", "r") if target.family == "sqlite" else ("t",):
        cur.execute(f"INSERT INTO {tbl} (id, m, g, s, pad) VALUES {CI_SEED[tbl]}")
    e.conn.commit()
    for vd in CI_VIEWS[target.family]:
        e.views.append(vd)
        e.register(vd)
    e.check("initial population")
    yield e
    e.close()


def test_case_insensitive_text_views_match_live_view(ci_env: Env) -> None:
    for tbl in ("t", "r") if ci_env.family == "sqlite" else ("t",):
        for sql in CI_SEQUENCE:
            stmt = sql.format(t=tbl)
            ci_env.execute(stmt)
            ci_env.check(stmt)


# --------------------------------------------------------------------------
# Metamorphic soundness of the read set: a column the compiler treats as unread must
# not change the live result of the view when it changes (the PK and indexed columns
# included: they steer the scan order). Independent of every maintenance path: only the
# read set under test and the engine's own evaluation of the original SELECT.
# --------------------------------------------------------------------------


def _unread_columns_leave_live_views_unchanged(env: Env, schema_sql: List[str]) -> int:
    import matview as ms

    schemas: dict = {}
    for ddl in schema_sql:
        if ddl.upper().startswith("CREATE TABLE"):
            schemas.update(ms.parse_table_schema(ddl, dialect=env.target.dialect))
    cur = env.conn.cursor()
    checked = 0
    for vd in env.views:
        spec = ms.parse_view_definition(f"CREATE VIEW {vd.name} AS {vd.select}", dialect=env.target.dialect)
        compiler = ms.IncrementalViewCompiler(schemas, spec, dialect=env.target.dialect, ignore_limitations=True)
        _, before = h._relation(cur, vd.select)
        in_view = {t.name.lower() for t in parse_sql_ast(vd.select, dialect=env.target.dialect).find_all(sqlglot_exp.Table)}
        for tname, ts in schemas.items():
            if tname.lower() not in in_view:
                continue
            read = {c.lower() for c in compiler._referenced_columns_for_table(tname)}
            pk = next(c.name for c in ts.columns.values() if c.primary_key)
            cur.execute(f"SELECT {pk} FROM {tname} ORDER BY {pk} LIMIT 2")
            ids = [r[0] for r in cur.fetchall()]
            for col, cdef in ts.columns.items():
                if col.lower() in read:
                    continue
                is_text = any(w in (cdef.data_type or "").upper() for w in ("CHAR", "TEXT"))
                values = ["NULL", "'B'", "'b '"] if is_text else ["NULL", "77"]
                if col == pk:
                    values = [f"{pk} + 100000", f"{pk} - 100000"]
                for val in values:
                    for where in [f" WHERE {pk} = {i}" for i in ids] + [""]:
                        try:
                            env.execute(f"UPDATE {tname} SET {col} = {val}{where}")
                        except Exception:
                            env.rollback()  # a constraint (UNIQUE, NOT NULL) rejects this value
                            continue
                        _, after = h._relation(cur, vd.select)
                        assert after == before, f"{vd.name}: unread {tname}.{col} = {val}{where} changed the live result"
                        checked += 1
                        env.rollback()
    return checked


def test_unread_columns_leave_live_views_unchanged(env: Env) -> None:
    env.conn.rollback()
    assert _unread_columns_leave_live_views_unchanged(env, SCHEMA[env.family]) > 50


def test_order_sensitive_views_read_every_column(ord_env: Env) -> None:
    ord_env.conn.rollback()
    # Every view here depends on the scan order: no column is unread, nothing to perturb.
    assert _unread_columns_leave_live_views_unchanged(ord_env, ORD_SCHEMA[ord_env.family]) == 0


def test_case_insensitive_text_views_read_every_column(ci_env: Env) -> None:
    ci_env.conn.rollback()
    assert _unread_columns_leave_live_views_unchanged(ci_env, CI_SCHEMA[ci_env.family]) == 0


def _writes(env: Env, sql: str) -> int:
    """Maintenance writes caused by one UPDATE of ``t`` (a write to the source
    table itself is not counted)."""
    cur = env.conn.cursor()
    if env.family == "sqlite":
        before = env.conn.total_changes
        rows = env.execute(sql)
        return env.conn.total_changes - before - rows
    def handler() -> int:
        cur.execute(
            "SHOW SESSION STATUS WHERE Variable_name IN ('Handler_write', 'Handler_update', 'Handler_delete')"
        )
        return sum(int(v) for _, v in cur.fetchall())

    # The identical statement on a copy of `t` without views is the baseline.
    env.execute("DELETE FROM t0")
    env.execute("INSERT INTO t0 SELECT * FROM t")
    b0 = handler()
    env.execute(sql)
    on_t = handler() - b0
    b1 = handler()
    env.execute(sql.replace("UPDATE t SET", "UPDATE t0 SET", 1))
    return on_t - (handler() - b1)


def test_unread_column_update_writes_nothing(env: Env) -> None:
    if env.family == "postgres":
        pytest.skip(
            "PostgreSQL maintains with statement-level transition tables, which cannot be filtered by "
            "column list: an UPDATE of an unread column still rewrites the touched group rows "
            "(TODO.md: PostgreSQL skips no-op UPDATE rewrites)"
        )
    env.conn.rollback()
    values = ", ".join("(" + ", ".join(_lit(x) for x in (100 + r[0], *r[1:])) + ")" for r in SEED_T)
    env.execute(f"INSERT INTO t (id, g, v, w, pad) VALUES {values}")
    env.check("more rows", end_tx=False)
    # Every view of the environment ignores `pad`; a distinct value per row
    # makes every row an actual change (not a storage-level no-op).
    for i, sql in enumerate(("UPDATE t SET pad = 'w1'", "UPDATE t SET pad = 'w2' WHERE id % 2 = 0",
                             "UPDATE t SET pad = NULL")):
        assert _writes(env, sql) == 0, f"{sql} (step {i}) wrote to the materialized views"
        env.check(sql, end_tx=False)
    # A read column does maintain them (the counter is live) ...
    assert _writes(env, "UPDATE t SET g = (COALESCE(g, 0) + 1) % 7") > 0
    env.check("read column", end_tx=False)
    env.conn.commit()

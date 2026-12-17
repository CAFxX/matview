"""MySQL/MariaDB reader view: writes through it are refused, and (MySQL) reads use the store's indexes.

The reader view is what applications query, so INSERT/UPDATE/DELETE/REPLACE through it must fail rather
than reach the backing store. On MySQL the view reads the store through a derived table
(``FROM (SELECT * FROM store) AS store``): the optimizer merges it, so a join on the view, ``ORDER BY ..
LIMIT`` or ``MAX`` use the store's indexes, yet the view is neither updatable nor insertable.
``ALGORITHM = TEMPTABLE`` refused the same writes but materialized the whole store for every query the
optimizer could not push a predicate into. MariaDB keeps TEMPTABLE: its optimizer skips the updatability
check of a merged non-updatable view for an UPDATE that becomes a multi-table update (``WHERE .. IN
(subquery)``) and 11.8 and 12.3 crash on a multi-table UPDATE whose target is a view over a derived table.

Run with ``MYSQL_DSN`` (the product is read from the server). Oracle: the original ``SELECT`` on the same
native state; the guard is checked by the refusal error code (1471 not insertable, 1288 not updatable)
and by the view still equal to the original ``SELECT`` afterwards.
"""

from __future__ import annotations

from typing import Any, List, Tuple

import pytest

import test_native_bulk_statements as bulk
from test_native_bulk_statements import Env, Target, ViewDef, _params, _relation

make_env = bulk.make_env  # the shared environment fixture

MYSQL = _params(("mysql",))

# One view per reader-view shape: keyed projection (no multiplicity), filtered projection with an
# expression, keyless bag projection (the store keeps a repeat count per distinct row and the reader view
# expands it by joining a recursive number sequence), aggregate, join.
SHAPES = [
    ViewDef("v_keyed", "SELECT id, g, v FROM t"),
    ViewDef("v_expr", "SELECT id, v * 2 + 1 AS v2, g FROM t WHERE w > 0"),
    ViewDef("v_bag", "SELECT g, v FROM t WHERE w > 0"),
    ViewDef("v_agg", "SELECT g, SUM(v) AS s, COUNT(*) AS c, AVG(v) AS a FROM t GROUP BY g"),
    ViewDef("v_join", "SELECT t.id, t.v, d.name FROM t JOIN d ON t.g = d.g", join=True),
]

# Not insertable (1471) or not updatable (1288): the engine's own refusal, from any write form.
REFUSALS = {1288, 1471}


def _write_forms(view: str, cols: List[str]) -> List[Tuple[str, str]]:
    """Every DML form that could reach the store through `view`."""
    c0 = cols[0]
    col_list = ", ".join(cols)
    nulls = ", ".join("NULL" for _ in cols)
    return [
        ("insert values", f"INSERT INTO {view} ({col_list}) VALUES ({nulls})"),
        ("insert set", f"INSERT INTO {view} SET {c0} = NULL"),
        ("insert select", f"INSERT INTO {view} ({col_list}) SELECT {col_list} FROM {view}"),
        ("replace", f"REPLACE INTO {view} ({col_list}) VALUES ({nulls})"),
        ("upsert", f"INSERT INTO {view} ({col_list}) VALUES ({nulls}) ON DUPLICATE KEY UPDATE {c0} = {c0}"),
        ("update", f"UPDATE {view} SET {c0} = {c0}"),
        ("update where", f"UPDATE {view} SET {c0} = {c0} WHERE {c0} IS NOT NULL"),
        ("update in subquery", f"UPDATE {view} SET {c0} = {c0} WHERE {c0} IN (SELECT g FROM d)"),
        ("update exists", f"UPDATE {view} SET {c0} = {c0} WHERE EXISTS (SELECT 1 FROM d)"),
        ("update join", f"UPDATE {view} JOIN d ON 1 = 1 SET {view}.{c0} = {view}.{c0}"),
        ("update cross", f"UPDATE {view}, d SET {view}.{c0} = {view}.{c0}"),
        ("delete", f"DELETE FROM {view}"),
        ("delete where", f"DELETE FROM {view} WHERE {c0} IS NOT NULL"),
        ("delete in subquery", f"DELETE FROM {view} WHERE {c0} IN (SELECT g FROM d)"),
        ("delete join", f"DELETE {view} FROM {view} JOIN d ON 1 = 1"),
        ("delete using", f"DELETE FROM {view} USING {view} JOIN d ON 1 = 1"),
    ]


@pytest.mark.parametrize("target", MYSQL)
def test_every_write_form_through_the_reader_view_is_refused(make_env, target: Target) -> None:
    env: Env = make_env(target, views=SHAPES)
    cur = env.conn.cursor()
    refused = 0
    for vd in SHAPES:
        cur.execute(f"SELECT * FROM {vd.name}")
        cols = [str(d[0]) for d in cur.description]
        cur.fetchall()
        for label, sql in _write_forms(vd.name, cols):
            with pytest.raises(Exception) as err:  # noqa: PT011 - the code is asserted below
                cur.execute(sql)
            code = err.value.args[0] if err.value.args else None
            assert code in REFUSALS, (env.product, env.version, vd.name, label, repr(err.value))
            env.rollback()
            refused += 1
        # Nothing reached the store: the view still equals its original SELECT, exactly.
        env.check(f"the refused writes through {vd.name}", views=[vd.name])
    assert refused == len(SHAPES) * len(_write_forms("v", ["a"]))


@pytest.mark.parametrize("target", MYSQL)
def test_the_reader_view_is_a_source_for_other_statements(make_env, target: Target) -> None:
    """The guard is not over-broad: the view is readable as the source of writes to other tables."""
    env: Env = make_env(target, views=SHAPES[:1])
    cur = env.conn.cursor()
    env.execute("CREATE TABLE sink (id INT PRIMARY KEY, g INT, v BIGINT)")
    env.execute("INSERT INTO sink SELECT id, g, v FROM v_keyed")
    assert _relation(cur, "SELECT id, g, v FROM sink")[1] == _relation(cur, "SELECT id, g, v FROM t")[1]
    env.execute("UPDATE sink JOIN v_keyed k ON k.id = sink.id SET sink.v = k.v + 1")
    assert _relation(cur, "SELECT id, g, v FROM sink")[1] == _relation(cur, "SELECT id, g, v + 1 FROM t")[1]
    env.execute("DELETE sink FROM sink JOIN v_keyed k ON k.id = sink.id WHERE k.g IS NULL")
    assert (
        _relation(cur, "SELECT id, g, v FROM sink")[1]
        == _relation(cur, "SELECT id, g, v + 1 FROM t WHERE g IS NOT NULL")[1]
    )
    env.commit()
    env.check("reads of the view as a source")


@pytest.mark.parametrize("target", MYSQL)
def test_reader_view_algorithm_is_merged_on_mysql_and_materialized_on_mariadb(make_env, target: Target) -> None:
    env: Env = make_env(target, views=SHAPES)
    cur = env.conn.cursor()
    for vd in SHAPES:
        cur.execute(f"SHOW CREATE VIEW {vd.name}")
        ddl = str(cur.fetchone()[1])
        env.commit()
        if env.is_mariadb:
            assert "ALGORITHM=TEMPTABLE" in ddl.replace(" ", ""), ddl
        else:
            assert "ALGORITHM=TEMPTABLE" not in ddl.replace(" ", ""), ddl
            # The store is read as `(select * from store) store`: the derived table the engine merges.
            assert "from (select" in ddl.lower(), ddl


def _plan_tables(cur: Any, sql: str) -> List[Tuple[str, Any, Any]]:
    """(table, select_type, key) of every row of the traditional EXPLAIN."""
    cur.execute(f"EXPLAIN FORMAT=TRADITIONAL {sql}")
    cols = [str(d[0]).lower() for d in cur.description]
    return [(str(r[cols.index("table")]), r[cols.index("select_type")], r[cols.index("key")]) for r in cur.fetchall()]


def _examined(cur: Any, sql: str) -> int:
    """Rows the storage engine handed to the executor for `sql` (Handler_read_* deltas)."""
    names = ("Handler_read_first", "Handler_read_key", "Handler_read_last", "Handler_read_next",
             "Handler_read_prev", "Handler_read_rnd", "Handler_read_rnd_next")

    def counters() -> int:
        cur.execute("SHOW SESSION STATUS WHERE Variable_name IN (" + ", ".join(f"'{n}'" for n in names) + ")")
        return sum(int(v) for _, v in cur.fetchall())

    cur.execute(sql)  # warm: statistics, table cache
    cur.fetchall()
    before = counters()
    cur.execute(sql)
    cur.fetchall()
    after = counters()
    # `SHOW SESSION STATUS` itself reads no handler rows on a status table.
    return after - before


@pytest.mark.parametrize("target", MYSQL)
def test_reads_use_the_store_indexes_on_mysql(make_env, target: Target) -> None:
    env: Env = make_env(target, views=SHAPES[:1])
    if env.is_mariadb:
        pytest.skip("MariaDB keeps ALGORITHM = TEMPTABLE (see the module docstring)")
    cur = env.conn.cursor()
    env.execute("CREATE TABLE probe (id INT PRIMARY KEY)")
    env.execute("INSERT INTO probe VALUES (5), (7), (9)")
    env.commit()
    for sql in (
        "SELECT * FROM v_keyed WHERE id = 7",
        "SELECT k.* FROM probe p JOIN v_keyed k ON k.id = p.id",
        "SELECT MAX(id) FROM v_keyed",
        "SELECT * FROM v_keyed ORDER BY id LIMIT 3",
    ):
        plan = _plan_tables(cur, sql)
        # A merged view: no derived table or temporary table, only base tables read by an index.
        assert all(not name.startswith("<") for name, _, _ in plan), (sql, plan)
        assert all(select_type != "DERIVED" for _, select_type, _ in plan), (sql, plan)
        # Every table read goes through an index (MAX(id) is answered from the index: no table at all).
        assert plan and all(key is not None or name == "None" for name, _, key in plan), (sql, plan)


def _big_env(make_env: Any, target: Target, rows: int) -> Env:
    env: Env = make_env(target, views=[], seed=False, schema_sql=[
        "CREATE TABLE big (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL) ENGINE=InnoDB",
        "CREATE TABLE digits (i INT PRIMARY KEY) ENGINE=InnoDB",
        "CREATE TABLE probe (id INT PRIMARY KEY) ENGINE=InnoDB",
    ])
    env.execute("INSERT INTO digits VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)")
    env.execute(
        "INSERT INTO big SELECT n, n % 100, n % 7 FROM (SELECT 1 + a.i + 10 * b.i + 100 * c.i + 1000 * d.i + 10000 * e.i AS n "
        "FROM digits a, digits b, digits c, digits d, digits e) x WHERE n <= " + str(rows)
    )
    env.execute(f"INSERT INTO probe VALUES (3), (5), ({rows // 2})")
    env.commit()
    vd = ViewDef("v_big", "SELECT id, g, v FROM big")
    env.register(vd)
    env.views.append(vd)
    return env


@pytest.mark.parametrize("target", MYSQL)
def test_reader_view_read_cost_does_not_grow_with_the_table_on_mysql(make_env, target: Target) -> None:
    """A join on the view, a point read, MAX and ORDER BY .. LIMIT examine a constant number of rows."""
    small = _big_env(make_env, target, 10_000)
    if small.is_mariadb:
        pytest.skip("MariaDB keeps ALGORITHM = TEMPTABLE (see the module docstring)")
    large = _big_env(make_env, target, 100_000)
    queries = {
        "point": "SELECT * FROM v_big WHERE id = 5",
        "join": "SELECT b.* FROM probe p JOIN v_big b ON b.id = p.id",
        "max": "SELECT MAX(id) FROM v_big",
        "order limit": "SELECT * FROM v_big ORDER BY id LIMIT 10",
    }
    for label, sql in queries.items():
        low = _examined(small.conn.cursor(), sql)
        high = _examined(large.conn.cursor(), sql)
        assert high <= low + 2, (label, low, high)  # not O(table): 10x the rows, the same lookups
        assert high <= 40, (label, high)
    # The same rows as the original SELECT, exactly.
    for env in (small, large):
        env.check("the large reader view", views=["v_big"])

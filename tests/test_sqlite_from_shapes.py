#!/usr/bin/env python3
"""SQLite FROM shapes that used to end in a raw engine error or a bare ValueError.

* a parenthesized plain view (`LEFT JOIN (pv) ON ..`) is inlined like an unparenthesized one;
* a `main.`-qualified table inside a CTE of the same name in another case is the table, not the CTE;
* a `*` over a join whose stored columns cannot be named (a qualified `a.*` next to other sources, a
  subquery/CTE source, tables sharing a column name) is refused at registration with a remedy that registers,
  instead of failing the first write with `N values for M columns`;
* a view that references no known base table (only a table-valued function of constants) is refused explicitly.

The oracle is the original query run on the same database: after the initial population and after every
INSERT/UPDATE/DELETE and a rollback, the maintained table equals it exactly.
"""

from __future__ import annotations

import sqlite3
import unittest
from collections import Counter
from typing import Any, Optional, Sequence, Tuple

from matview import Dialect, MaterializedViewManager
from matview.engines import UnsupportedMaterializedViewError

SETUP = (
    "CREATE TABLE x (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER)",
    "CREATE TABLE u (id INTEGER PRIMARY KEY, k INTEGER)",
    "CREATE TABLE w (wid INTEGER PRIMARY KEY, z INTEGER)",
    "CREATE TABLE y (id INTEGER PRIMARY KEY, g INTEGER, q INTEGER)",
    "CREATE VIEW pv AS SELECT id, g FROM x",
    "INSERT INTO x VALUES (1, 1, 10), (2, 1, 20), (3, 2, 30)",
    "INSERT INTO u VALUES (1, 100), (2, 200), (4, 400)",
    "INSERT INTO w VALUES (1, 7), (3, 9)",
    "INSERT INTO y VALUES (1, 1, 5), (2, 2, 6), (4, 2, 7)",
)
MUTATIONS = (
    "INSERT INTO x VALUES (4, 2, 40), (5, 3, NULL)",
    "UPDATE x SET g = 3 WHERE id = 2",
    "UPDATE u SET k = k + 1 WHERE id = 1",
    "INSERT INTO u VALUES (5, 500)",
    "INSERT INTO w VALUES (4, 11)",
    "DELETE FROM x WHERE id = 1",
    "DELETE FROM u WHERE id = 2",
    "UPDATE y SET g = 1 WHERE id = 2",
    "INSERT INTO y VALUES (5, 3, 8)",
)


def _cell(value: Any) -> Tuple[Any, ...]:
    return (type(value).__name__, value)


def _rows(conn: sqlite3.Connection, sql: str) -> Counter[Tuple[Any, ...]]:
    return Counter(tuple(_cell(c) for c in row) for row in conn.execute(sql).fetchall())


class SqliteFromShapeTests(unittest.TestCase):
    def conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        for statement in SETUP:
            c.execute(statement)
        c.commit()
        return c

    def assert_registers_and_equals_live_view(self, select: str, mutations: Sequence[str] = MUTATIONS) -> None:
        conn = self.conn()
        try:
            plan = MaterializedViewManager(conn, dialect=Dialect.SQLITE).register_view(f"CREATE VIEW mv AS {select}")
        except Exception as exc:  # a refusal or a raw engine error
            self.fail(f"not registered: {select}: {type(exc).__name__}: {exc}")

        def check(stage: str) -> None:
            self.assertEqual(_rows(conn, f"SELECT * FROM {plan.db_view_name}"), _rows(conn, select), stage)

        check("initial population")
        for statement in mutations:
            conn.execute(statement)
            conn.commit()
            check(statement)
        conn.execute("INSERT INTO x VALUES (90, 1, 1)")
        conn.execute("DELETE FROM u WHERE id = 1")
        conn.rollback()
        check("rollback")

    def refusal(self, select: str) -> UnsupportedMaterializedViewError:
        try:
            MaterializedViewManager(self.conn(), dialect=Dialect.SQLITE).register_view(f"CREATE VIEW mv AS {select}")
        except UnsupportedMaterializedViewError as exc:
            return exc
        except Exception as exc:  # the signature of the bug: a raw engine error instead of an explicit refusal
            self.fail(f"raw {type(exc).__name__} instead of a refusal: {select}: {exc}")
        self.fail(f"registered, but it cannot be stored: {select}")

    def test_parenthesized_plain_view_is_inlined_like_a_bare_one(self) -> None:
        for select in (
            "SELECT u.id, pv.g FROM u LEFT JOIN (pv) ON pv.id = u.id",
            "SELECT u.id, pv.g FROM u JOIN (pv) ON pv.id = u.id WHERE u.k > 100",
        ):
            with self.subTest(select=select):
                self.assert_registers_and_equals_live_view(select)

    def test_schema_qualified_table_inside_a_cte_of_the_same_name_is_the_table(self) -> None:
        for select in (
            "WITH U AS (SELECT * FROM main.u) SELECT * FROM U",
            "WITH U AS (SELECT id, k FROM MAIN.u WHERE k > 100) SELECT id, k FROM U",
        ):
            with self.subTest(select=select):
                self.assert_registers_and_equals_live_view(select)

    def test_cte_that_reads_the_table_of_its_own_name_is_refused_explicitly(self) -> None:
        # SQLite itself reads `u` inside `WITH U AS (SELECT * FROM u)` as the CTE: the live view cannot run.
        self.assertIn("circular", str(self.refusal("WITH U AS (SELECT * FROM u) SELECT * FROM U")))

    def test_star_that_cannot_be_stored_is_refused_and_the_listed_columns_register(self) -> None:
        cases = (
            ("SELECT * FROM x AS a JOIN (SELECT g AS h FROM x) AS b ON b.h = a.g",
             "SELECT a.id, a.g, a.v, b.h FROM x AS a JOIN (SELECT g AS h FROM x) AS b ON b.h = a.g"),
            ("WITH c AS (SELECT id AS i2 FROM u) SELECT * FROM x JOIN c ON x.id = c.i2",
             "WITH c AS (SELECT id AS i2 FROM u) SELECT x.id, x.g, x.v, c.i2 FROM x JOIN c ON x.id = c.i2"),
            ("SELECT * FROM x AS a JOIN x AS b ON a.id = b.id",
             "SELECT a.id AS a_id, a.g AS a_g, a.v AS a_v, b.id AS b_id, b.g AS b_g, b.v AS b_v "
             "FROM x AS a JOIN x AS b ON a.id = b.id"),
            ("SELECT * FROM x AS a JOIN u ON a.id = u.id",
             "SELECT a.id AS a_id, a.g, a.v, u.id AS u_id, u.k FROM x AS a JOIN u ON a.id = u.id"),
            ("SELECT a.* FROM x AS a JOIN u ON a.id = u.id",
             "SELECT a.id, a.g, a.v FROM x AS a JOIN u ON a.id = u.id"),
            ("SELECT a.*, w.* FROM x AS a JOIN w ON a.id = w.wid",
             "SELECT a.id, a.g, a.v, w.wid, w.z FROM x AS a JOIN w ON a.id = w.wid"),
        )
        for select, listed in cases:
            with self.subTest(select=select):
                message = str(self.refusal(select))
                self.assertIn("`SELECT *` over a join cannot be stored", message)
                self.assertIn("Remedy: list the output columns", message)
                self.assert_registers_and_equals_live_view(listed)

    def test_star_over_a_join_collapses_the_using_and_natural_columns_and_registers(self) -> None:
        joins = ["JOIN", "LEFT JOIN", "NATURAL JOIN", "NATURAL LEFT JOIN"]
        if sqlite3.sqlite_version_info >= (3, 39, 0):
            joins += ["RIGHT JOIN", "FULL JOIN", "NATURAL RIGHT JOIN", "NATURAL FULL JOIN"]
        selects = []
        for join in joins:
            on = "" if join.startswith("NATURAL") else " USING (id)"
            selects.append(f"SELECT * FROM x {join} u{on}")
            on2 = "" if join.startswith("NATURAL") else " USING (id, g)"
            selects.append(f"SELECT * FROM x {join} y{on2}")
        selects.append("SELECT * FROM x JOIN u USING (id) JOIN y USING (id, g)")
        selects.append("SELECT * FROM x JOIN u USING (id) JOIN w ON w.wid = x.id")
        for select in selects:
            with self.subTest(select=select):
                self.assert_registers_and_equals_live_view(select)

    def test_star_over_a_join_still_refuses_the_shared_names_that_using_does_not_collapse(self) -> None:
        for select, shared in (
            ("SELECT * FROM x JOIN y USING (id)", "g"),
            ("SELECT * FROM x JOIN y ON x.id = y.id", "g, id"),
            ("SELECT * FROM x JOIN u USING (id) JOIN y ON y.id = u.id", "g, id"),
            ("SELECT * FROM x JOIN u USING (id) JOIN y USING (id)", "g"),
        ):
            with self.subTest(select=select):
                self.assertIn(f"share the column name(s) {shared}", str(self.refusal(select)))

    def test_star_over_a_join_of_base_tables_with_distinct_names_still_registers(self) -> None:
        for select in (
            "SELECT * FROM x AS a JOIN w ON a.id = w.wid",
            "SELECT * FROM x AS a LEFT JOIN w ON a.id = w.wid",
            "SELECT * FROM (SELECT id AS i2 FROM u) AS b",
            "SELECT * FROM x WHERE id IN (SELECT id FROM u)",
        ):
            with self.subTest(select=select):
                self.assert_registers_and_equals_live_view(select)

    def test_view_that_reads_no_base_table_is_refused_with_a_remedy_that_registers(self) -> None:
        for select in (
            "SELECT value FROM json_each('[1,2]')",
            "SELECT * FROM json_each('[1,2]')",
            "SELECT 1 AS one",
        ):
            with self.subTest(select=select):
                message = str(self.refusal(select))
                self.assertIn("does not reference any known base tables", message)
                self.assertIn("Remedy:", message)
        # the remedy: read a base table
        self.assert_registers_and_equals_live_view(
            "SELECT x.id, j.value FROM x, json_each('[1,2]') AS j"
        )


if __name__ == "__main__":
    unittest.main()

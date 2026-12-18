#!/usr/bin/env python3
"""Views naming SQLite's implicit rowid (`rowid`, `_rowid_`, `oid`) equal the live view.

No schema lists the rowid, so triggers that name a column of the row written read `NEW.`/`OLD.` only if the
emitter knows it: an unqualified `rowid` in a trigger body is "no such column". An UPDATE of the rowid alone
fires no `UPDATE OF <columns>` trigger, and VACUUM renumbers the rowid of a table without INTEGER PRIMARY KEY
without firing any.
"""

from __future__ import annotations

import sqlite3
import unittest
import warnings
from collections import Counter
from typing import Any, List

from matview import MaterializedViewManager
from matview.engines import MaintenanceStrategy

OTHER = "CREATE TABLE u (k INTEGER PRIMARY KEY, y INTEGER)"
PINNED = "CREATE TABLE t (id INTEGER PRIMARY KEY, x INTEGER, g INTEGER)"
UNPINNED = (
    "CREATE TABLE t (id TEXT PRIMARY KEY, x INTEGER, g INTEGER)",
    "CREATE TABLE t (id INTEGER, x INTEGER, g INTEGER)",
)
CODE = "UNPINNED_ROWID_FULL_REFRESH"
SEED = (
    "INSERT INTO t VALUES (10, 1, 1), (20, 2, 1), (30, 3, 2)",
    "INSERT INTO u VALUES (1, 1), (2, 7), (3, 100)",
)
WRITES = (
    "INSERT INTO t VALUES (40, 4, 2)",
    "UPDATE t SET x = x + 1 WHERE g = 1",
    "UPDATE t SET rowid = 100 WHERE x = 3",  # the rowid alone (on PINNED this moves id too)
    "DELETE FROM t WHERE x = 3",
    "INSERT INTO t VALUES (50, 1, 1)",
    "DELETE FROM t WHERE x = 2",
    "UPDATE u SET rowid = 200 WHERE k = 1",
    "INSERT OR REPLACE INTO u VALUES (2, 5)",
    "DELETE FROM u WHERE k = 3",
)

# Every one registered before and then failed every write with "no such column".
NAMES_ROWID = (
    "SELECT id FROM t WHERE rowid > 1",
    "SELECT id FROM t WHERE _rowid_ > 1",
    "SELECT id FROM t WHERE \"oid\" > 1",
    "SELECT id FROM t AS a WHERE ROWID > 1",
    "SELECT oid + 0 AS o, id FROM t",
    "SELECT x AS rowid, id FROM t WHERE rowid > 1",  # WHERE reads the column, not the alias
    "SELECT id, CASE WHEN rowid > 2 THEN 'a' ELSE 'b' END AS c FROM t",
    "SELECT g, COUNT(*) AS n FROM t WHERE rowid > 1 GROUP BY g",
    "SELECT COUNT(*) AS n FROM t WHERE rowid > 1",
    "SELECT rowid % 2 AS k, COUNT(*) AS n FROM t GROUP BY rowid % 2",
    "SELECT COUNT(*) AS n FROM t GROUP BY rowid",
    "SELECT DISTINCT g FROM t WHERE rowid > 1",
    "SELECT +id FROM t WHERE rowid > 1 UNION SELECT +y FROM u",
    "SELECT +id FROM t WHERE rowid > 1 UNION ALL SELECT +y FROM u WHERE rowid > 1",
    "SELECT id FROM t WHERE rowid IN (SELECT k FROM u)",
)
# The order of the numbers survives VACUUM: these stay incremental on every table.
ORDER_ONLY = (
    "SELECT id, x FROM t ORDER BY rowid",
    "SELECT id FROM t ORDER BY rowid LIMIT 2",
    "SELECT g, COUNT(*) AS n FROM t GROUP BY g ORDER BY MAX(rowid)",
)
# Maintained before (under unchanged rowids): a subquery's `rowid` is its own table's.
ALREADY_EXACT = (
    "SELECT x FROM t WHERE x IN (SELECT rowid FROM t)",
    "SELECT x FROM t WHERE x IN (SELECT rowid FROM u)",
    "SELECT x FROM t WHERE EXISTS (SELECT 1 FROM u WHERE rowid = t.x)",
    "SELECT x, COUNT(*) AS n FROM t WHERE x IN (SELECT oid FROM u) GROUP BY x",
    "SELECT id FROM t WHERE t.rowid > 1",
    "SELECT t.id, u.y FROM t JOIN u ON u.k = t.rowid",
)
# `rowid` inside a subquery is the subquery's own table's, in every position the subquery can take. Such
# expressions are never handed to the token rewriter that qualifies the base table's columns with NEW/OLD
# (the planner keeps a subquery out of the incremental strategies); were one handed over, an unguarded
# `rowid` would read the written row's.
SUBQUERY_ROWIDS = (
    "SELECT id, (SELECT y FROM u WHERE rowid = 2) AS s FROM t",
    "SELECT id, (SELECT MAX(rowid) FROM u) AS s FROM t",
    "SELECT g, MAX(x) AS s FROM t WHERE x > (SELECT MIN(rowid) FROM u) GROUP BY g",
    "SELECT g, COUNT(*) AS s FROM t GROUP BY g, (SELECT MAX(rowid) FROM u)",
    "SELECT g, COUNT(*) AS s FROM t GROUP BY g HAVING MAX(x) > (SELECT MIN(rowid) FROM u)",
    "SELECT id, x FROM t WHERE x > (SELECT MAX(rowid) FROM u WHERE u.k < t.x)",
    "SELECT g, SUM(CASE WHEN x IN (SELECT rowid FROM u) THEN 1 ELSE 0 END) AS n FROM t GROUP BY g",
    "SELECT (SELECT COUNT(*) FROM u WHERE rowid <= t.x) AS k, COUNT(*) AS n FROM t GROUP BY 1",
    "SELECT id, x FROM t ORDER BY (SELECT COUNT(*) FROM u WHERE rowid <= t.x), id",
)


def _rows(conn: sqlite3.Connection, sql: str) -> Counter:
    return Counter(tuple((type(v).__name__, v) for v in r) for r in conn.execute(sql))


class SqliteImplicitRowidTests(unittest.TestCase):
    def _run(self, table: str, view: str, writes: Any) -> Any:
        conn = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(conn.close)
        for sql in (table, OTHER, *SEED):
            conn.execute(sql)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            plan = MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {view}")
        self.assertEqual(_rows(conn, "SELECT * FROM mv"), _rows(conn, view), "after population")
        for sql in writes:
            try:
                conn.execute(sql)
            except sqlite3.IntegrityError:  # the write fails on the base table too (duplicate rowid/key)
                continue
            except sqlite3.OperationalError as error:  # a trigger body that does not compile
                self.fail(f"{sql}: {error}")
            self.assertEqual(_rows(conn, "SELECT * FROM mv"), _rows(conn, view), f"after {sql}")
        return plan

    def test_views_naming_the_rowid_match_the_live_view(self) -> None:
        for table in (PINNED, *UNPINNED):
            for view in NAMES_ROWID + ALREADY_EXACT + ORDER_ONLY:
                with self.subTest(table=table, view=view):
                    plan = self._run(table, view, WRITES)
                    codes = [d.code for d in plan.strategy_diagnostics]
                    if table == PINNED or view in ORDER_ONLY:
                        self.assertNotIn(CODE, codes)
                    else:
                        self.assertIn(CODE, codes)

    def test_a_subquery_rowid_is_its_own_tables_in_every_position(self) -> None:
        from unittest import mock

        from matview.dialects.base import DialectBaseMixin

        rewritten: List[str] = []
        original = DialectBaseMixin._rewrite_expr_for_record

        def spy(self: Any, expr: str, record_prefix: Any) -> str:
            rewritten.append(expr)
            return original(self, expr, record_prefix)

        for view in SUBQUERY_ROWIDS:
            with self.subTest(view=view), mock.patch.object(DialectBaseMixin, "_rewrite_expr_for_record", spy):
                self._run(PINNED, view, WRITES)
        self.assertTrue(rewritten, "the spy saw no rewrite at all: it no longer observes the generator")
        self.assertFalse([e for e in rewritten if "select" in e.lower()], rewritten)

    def test_a_without_rowid_source_joined_with_a_rowid_one(self) -> None:
        table = "CREATE TABLE t (id INTEGER NOT NULL PRIMARY KEY, x INTEGER, g INTEGER) WITHOUT ROWID"
        writes = [sql for sql in WRITES if "UPDATE t SET rowid" not in sql]  # t has none
        for view in (
            "SELECT t.id, u.y FROM t JOIN u ON u.k = t.g WHERE u.rowid > 1",
            "SELECT x FROM t WHERE x IN (SELECT rowid FROM u)",
        ):
            with self.subTest(view=view):
                self._run(table, view, writes)

    def test_a_declared_column_of_a_rowid_name_stays_incremental(self) -> None:
        for name in ("oid", "rowid", "_rowid_"):
            table = f"CREATE TABLE t ({name} INTEGER, x INTEGER, g INTEGER)"
            view = f"SELECT g, COUNT(*) AS n FROM t WHERE {name} > 7 GROUP BY g"
            writes = [sql.replace("rowid", name) for sql in WRITES]
            with self.subTest(name=name):
                plan = self._run(table, view, writes)
                self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)

    def test_a_group_key_alias_named_rowid_is_not_the_group_key(self) -> None:
        # SQLite groups by the rowid, not by the output column of that name: maintained as GROUP BY x before.
        conn = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(conn.close)
        conn.execute(PINNED)
        with self.assertRaisesRegex(ValueError, "Non-aggregated column 'x' must appear in GROUP BY"):
            MaterializedViewManager(conn).register_view("CREATE VIEW mv AS SELECT x AS rowid, COUNT(*) AS n FROM t GROUP BY rowid")

    def test_vacuum_renumbering_is_healed_by_the_next_write(self) -> None:
        # Incremental deltas would subtract rows that were never added and stay wrong for good.
        for view in ("SELECT g, COUNT(*) AS n FROM t WHERE rowid > 1 GROUP BY g",
                     "SELECT g, COUNT(*) AS n FROM t WHERE t.rowid > 1 GROUP BY g"):
            for heal in ("write", "repair_view"):
                with self.subTest(view=view, heal=heal):
                    conn = sqlite3.connect(":memory:", isolation_level=None)
                    self.addCleanup(conn.close)
                    for sql in (UNPINNED[1], OTHER, *SEED):
                        conn.execute(sql)
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        manager = MaterializedViewManager(conn)
                        manager.register_view(f"CREATE VIEW mv AS {view}")
                    conn.execute("DELETE FROM t WHERE x = 1")
                    conn.execute("VACUUM")
                    self.assertNotEqual(_rows(conn, "SELECT * FROM mv"), _rows(conn, view))  # no trigger saw it
                    if heal == "write":
                        conn.execute("DELETE FROM t WHERE x = 2")
                    else:
                        manager.repair_view()
                    self.assertEqual(_rows(conn, "SELECT * FROM mv"), _rows(conn, view))


if __name__ == "__main__":
    unittest.main()

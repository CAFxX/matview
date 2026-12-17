#!/usr/bin/env python3
"""STRICT integer aggregate maintenance omits redundant approximate-value counters."""

from __future__ import annotations

import math
import sqlite3
import unittest
from collections import Counter
from typing import Any, Tuple

from matview.diagnostics import DiagnosedRefusal
from matview import Dialect, MaterializedViewManager


STRICT_OK = sqlite3.sqlite_version_info >= (3, 37, 0)


def _cell(value: Any) -> Tuple[Any, ...]:
    if isinstance(value, float):
        return ("float", "nan" if math.isnan(value) else value.hex())
    return (type(value).__name__, value)


def _rows(conn: sqlite3.Connection, sql: str) -> Counter[Tuple[Any, ...]]:
    return Counter(tuple(_cell(value) for value in row) for row in conn.execute(sql).fetchall())


@unittest.skipUnless(STRICT_OK, "STRICT tables need SQLite >= 3.37")
class SqliteStrictIntegerAggregateTests(unittest.TestCase):
    def test_strict_bare_integer_sum_total_avg_drop_approximate_counters(self) -> None:
        for declared_type in ("INT", "INTEGER"):
            with self.subTest(declared_type=declared_type):
                conn = sqlite3.connect(":memory:")
                try:
                    conn.execute(
                        f"CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, v {declared_type}) STRICT"
                    )
                    conn.executemany(
                        "INSERT INTO t VALUES (?, ?, ?)",
                        [
                            (1, "a", 1),
                            (2, "a", 2),
                            (3, "b", None),
                            (6, "d", 9007199254740993),
                            (7, "d", 9007199254740991),
                        ],
                    )
                    conn.commit()
                    select = (
                        "SELECT g, SUM(v) AS s, TOTAL(v) AS t, AVG(v) AS a "
                        "FROM t GROUP BY g"
                    )
                    plan = MaterializedViewManager(conn, dialect=Dialect.SQLITE).register_view(
                        f"CREATE VIEW strict_integer_agg AS {select}"
                    )

                    self.assertNotIn("__mv_acnt_", plan.backing_table_ddl)
                    self.assertIn("__mv_fold_dirty", plan.backing_table_ddl)
                    self.assertTrue(any("__dirty" in sql for sql in plan.index_ddls))
                    self.assertFalse(any("__mv_acnt_" in sql for sql in plan.trigger_ddls))
                    self.assertTrue(any("__mv_fold_dirty" in sql for sql in plan.trigger_ddls))

                    def check(stage: str) -> None:
                        self.assertEqual(
                            _rows(conn, f"SELECT * FROM {plan.db_view_name}"),
                            _rows(conn, select),
                            stage,
                        )

                    check("initial")
                    mutations = [
                        "INSERT INTO t VALUES (4, 'a', 7), (5, 'c', NULL)",
                        "UPDATE t SET v = NULL WHERE id = 2",
                        "UPDATE t SET g = 'b', v = 5 WHERE id = 1",
                        "UPDATE t SET v = v + 1 WHERE id = 6",
                        "DELETE FROM t WHERE id = 4",
                        "DELETE FROM t WHERE g = 'c'",
                    ]
                    for statement in mutations:
                        conn.execute(statement)
                        conn.commit()
                        check(statement)
                finally:
                    conn.close()

    def test_strict_integer_sum_overflow_raises_on_read_like_the_live_view(self) -> None:
        # Without the approximate-value counter, an overflowing fold is the
        # only route to the native recompute: it must not reject the write but
        # make reading the view raise exactly when the original query does.
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, v INTEGER) STRICT"
            )
            conn.execute("INSERT INTO t VALUES (1, 'a', 9223372036854775807)")
            conn.execute("INSERT INTO t VALUES (2, 'b', 5)")
            conn.commit()
            select = "SELECT g, SUM(v) AS s, AVG(v) AS a FROM t GROUP BY g"
            plan = MaterializedViewManager(conn, dialect=Dialect.SQLITE).register_view(
                f"CREATE VIEW strict_integer_overflow AS {select}"
            )
            self.assertNotIn("__mv_acnt_", plan.backing_table_ddl)
            self.assertIn("__mv_fold_dirty", plan.backing_table_ddl)
            mv = f"SELECT * FROM {plan.db_view_name}"

            conn.execute("INSERT INTO t VALUES (3, 'a', 1)")
            for sql in (select, mv):
                with self.assertRaisesRegex(sqlite3.OperationalError, "integer overflow"):
                    conn.execute(sql).fetchall()
            # Groups that do not overflow stay readable on both sides.
            self.assertEqual(
                _rows(conn, mv + " WHERE g = 'b'"), _rows(conn, f"SELECT * FROM ({select}) WHERE g = 'b'")
            )
            conn.execute("UPDATE t SET v = -1 WHERE id = 3")
            self.assertEqual(_rows(conn, mv), _rows(conn, select))
        finally:
            conn.close()

    def test_incremental_backfill_merges_strict_integer_groups_with_exact_fallback(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, v INTEGER) STRICT"
            )
            conn.executemany(
                "INSERT INTO t VALUES (?, ?, ?)",
                [
                    (1, "a", 1),
                    (2, "a", 2),
                    (3, "d", 9007199254740993),
                    (4, "d", 9007199254740991),
                ],
            )
            conn.commit()
            select = (
                "SELECT g, SUM(v) AS s, TOTAL(v) AS t, AVG(v) AS a "
                "FROM t GROUP BY g"
            )
            manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
            plan = manager.register_view(
                f"CREATE VIEW strict_integer_backfill AS {select}",
                incremental_backfill=True,
                batch_size=1,
            )
            self.assertNotIn("__mv_acnt_", plan.backing_table_ddl)
            self.assertIn("__mv_fold_dirty", plan.backing_table_ddl)
            self.assertEqual(
                _rows(conn, f"SELECT * FROM {plan.db_view_name}"),
                _rows(conn, select),
                "incremental backfill must match native aggregates after cross-chunk group merges",
            )
        finally:
            conn.close()

    def test_non_strict_real_and_expression_arguments_keep_the_counter(self) -> None:
        cases = [
            (
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, v INTEGER)",
                "SELECT g, SUM(v) AS s FROM t GROUP BY g",
            ),
            (
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, v REAL) STRICT",
                "SELECT g, SUM(v) AS s FROM t GROUP BY g",
            ),
            (
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, v INTEGER) STRICT",
                "SELECT g, SUM(v + 1) AS s FROM t GROUP BY g",
            ),
        ]
        for ddl, select in cases:
            with self.subTest(ddl=ddl, select=select):
                conn = sqlite3.connect(":memory:")
                try:
                    conn.execute(ddl)
                    conn.execute("INSERT INTO t VALUES (1, 'a', 2)")
                    conn.commit()
                    mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
                    # Not provably INTEGER: refused by default (plan-dependent float
                    # sum), maintained under the explicit opt-in.
                    with self.assertRaises(DiagnosedRefusal):
                        mgr.register_view(f"CREATE VIEW guarded_agg AS {select}", ignore_limitations=True)
                    plan = mgr.register_view(
                        f"CREATE VIEW guarded_agg AS {select}", accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"]
                    )
                    self.assertIn("__mv_acnt_", plan.backing_table_ddl)
                    self.assertIn("__mv_fold_dirty", plan.backing_table_ddl)
                finally:
                    conn.close()

    def test_strict_generated_integer_column_keeps_the_counter(self) -> None:
        # SQLite 3.46 and older do not type-check STRICT generated columns:
        # this INTEGER column stores REAL values for x <= 0, and without the
        # approximate-value counter the integer fold onto the REAL accumulator
        # loses the native SUM's compensation (-0.09999999999999964 instead
        # of -0.1). Newer releases (3.51, 3.53, 3.54 measured) reject the
        # INSERT instead; the statement must then leave both sides unchanged.
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, x REAL, "
                "v INTEGER GENERATED ALWAYS AS (CASE WHEN x > 0 THEN x ELSE x * 0.1 END) VIRTUAL) STRICT"
            )
            conn.commit()
            select = "SELECT g, SUM(v) AS s, TOTAL(v) AS t, AVG(v) AS a FROM t GROUP BY g"
            mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
            # A generated column is not provably INTEGER: refused by default.
            with self.assertRaises(DiagnosedRefusal):
                mgr.register_view(f"CREATE VIEW strict_generated AS {select}", ignore_limitations=True)
            plan = mgr.register_view(
                f"CREATE VIEW strict_generated AS {select}", accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"]
            )
            self.assertIn("__mv_acnt_", plan.backing_table_ddl)
            for row in ((1, "a", -1.0), (2, "a", 7.0), (3, "a", -70.0)):
                try:
                    conn.execute("INSERT INTO t (id, g, x) VALUES (?, ?, ?)", row)
                except sqlite3.IntegrityError as exc:
                    self.assertIn("cannot store REAL value in INTEGER column", str(exc))
                self.assertEqual(
                    _rows(conn, f"SELECT * FROM {plan.db_view_name}"), _rows(conn, select), f"after {row}"
                )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

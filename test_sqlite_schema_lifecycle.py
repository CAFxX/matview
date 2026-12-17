#!/usr/bin/env python3
"""A SQLite view stays equal to the live view across out-of-band DDL of its base tables.

The oracle is the original view's SELECT run on the same database. ``repair_view()``,
``sync_views()`` and ``apply_schema_ddl()`` must agree with ``check_schema_drift()`` on what
is drifted, and leave the view maintained again (the triggers on the table now named as the
source, the column list SQLite re-expands for ``*`` at every read).
"""

from __future__ import annotations

import sqlite3
import unittest
from typing import Any, List, Tuple

from matview_sync import DriftAfterDdlError, MaterializedViewManager

GROUPED = "SELECT g, COUNT(*) AS n, SUM(v) AS s FROM t GROUP BY g"
TABLE = "CREATE TABLE {name}(id INTEGER PRIMARY KEY, g TEXT, v INTEGER) STRICT"
SWAP = (
    TABLE.format(name="t_new") + "; INSERT INTO t_new SELECT * FROM t; "
    "ALTER TABLE t RENAME TO t_old; ALTER TABLE t_new RENAME TO t"
)
DROP_AND_CREATE = "DROP TABLE t; " + TABLE.format(name="t") + "; INSERT INTO t VALUES (9, 'z', 9)"


def rows(conn: sqlite3.Connection, sql: str) -> Tuple[List[str], List[str]]:
    """The column names and the multiset of rows (values and types, exactly) of ``sql``."""
    cursor = conn.execute(sql)
    return [d[0] for d in cursor.description], sorted(repr(r) for r in cursor)


class SchemaLifecycleCase(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(TABLE.format(name="t") + "; INSERT INTO t VALUES (1,'a',1), (2,'b',2);")
        self.manager = MaterializedViewManager(self.conn)
        self.addCleanup(self.conn.close)

    def register(self, select: str = GROUPED) -> None:
        self.manager.register_view(f"CREATE VIEW mv AS {select}")
        self.select = select

    def assert_equals_live_view(self, context: str) -> None:
        self.assertEqual(rows(self.conn, "SELECT * FROM mv"), rows(self.conn, self.select), context)

    def assert_maintained(self, context: str) -> None:
        """Drift is clean and every kind of write to the source table reaches the view."""
        self.assertEqual(self.manager.check_schema_drift(), {"mv": "ok"}, context)
        self.assert_equals_live_view(f"{context}: contents")
        for step in ("INSERT INTO t(id, g, v) VALUES (100, 'b', 100)", "UPDATE t SET v = v + 1 WHERE id = 1",
                     "DELETE FROM t WHERE id = 2"):
            self.conn.execute(step)
            self.conn.commit()
            self.assert_equals_live_view(f"{context}: after {step}")

    def swap_tables(self, legacy_alter_table: bool) -> None:
        self.conn.execute(f"PRAGMA legacy_alter_table = {'ON' if legacy_alter_table else 'OFF'}")
        self.conn.executescript(SWAP)
        self.conn.execute("PRAGMA legacy_alter_table = OFF")


class RepairAfterTableSwapTests(SchemaLifecycleCase):
    def test_repair_view_moves_the_triggers_to_the_table_now_named_as_the_source(self) -> None:
        for legacy in (False, True):
            with self.subTest(legacy_alter_table=legacy):
                self.setUp()
                self.register()
                self.swap_tables(legacy)
                self.assertEqual(self.manager.check_schema_drift(), {"mv": "triggers_missing"})
                self.assertEqual(self.manager.repair_view("mv"), {"mv": "rebuilt"})
                self.assert_maintained("after repair_view")
                before = rows(self.conn, "SELECT * FROM mv")
                self.conn.execute("INSERT INTO t_old VALUES (500, 'z', 5)")
                self.assertEqual(rows(self.conn, "SELECT * FROM mv"), before, "the renamed old table is not a source")

    def test_sync_views_reports_the_swap_like_check_schema_drift(self) -> None:
        self.register()
        self.swap_tables(False)
        self.assertEqual(self.manager.sync_views(f"CREATE VIEW mv AS {GROUPED}"), {"mv": "triggers_missing"})


class ApplySchemaDdlTests(SchemaLifecycleCase):
    def test_a_table_swap_is_resynchronized(self) -> None:
        self.register()
        self.manager.apply_schema_ddl(SWAP)
        self.assert_maintained("after the swap")

    def test_a_dropped_and_recreated_table_is_resynchronized(self) -> None:
        self.register()
        self.manager.apply_schema_ddl(DROP_AND_CREATE)
        self.assertEqual(rows(self.conn, self.select)[1], [repr(("z", 1, 9))])
        self.assert_maintained("after DROP and CREATE")

    def test_a_column_added_under_select_star_reaches_the_view(self) -> None:
        self.register("SELECT * FROM t")
        self.manager.apply_schema_ddl("ALTER TABLE t ADD COLUMN x INTEGER")
        self.assertEqual(rows(self.conn, "SELECT * FROM mv")[0], ["id", "g", "v", "x"])
        self.assert_maintained("after ADD COLUMN")

    def test_an_unfinished_backfill_is_not_completed_by_unrelated_ddl(self) -> None:
        self.manager.register_view(f"CREATE VIEW mv AS {GROUPED}", populate=False)
        try:
            self.manager.apply_schema_ddl("CREATE TABLE unrelated(id INTEGER PRIMARY KEY)")
        except DriftAfterDdlError as error:
            self.fail(f"a view in the middle of its backfill is not drifted: {error}")
        self.assertEqual(self.manager.check_schema_drift(), {"mv": "backfill_incomplete"})
        self.assertEqual(rows(self.conn, "SELECT * FROM mv")[1], [])

    def test_an_unfinished_backfill_the_ddl_also_drifted_is_left_unpopulated_and_reported(self) -> None:
        # Master left such a view alone (a drifted view reported by sync_views is not repaired there):
        # a deliberate populate=False is not undone by DDL, and the view is not silently left stale.
        self.manager.register_view(f"CREATE VIEW mv AS {GROUPED}", populate=False)
        self.select = GROUPED
        with self.assertRaises(DriftAfterDdlError) as raised:
            self.manager.apply_schema_ddl(SWAP)
        message = str(raised.exception)
        self.assertIn("was applied", message)
        self.assertIn("'mv'", message)
        self.assertIn("repair_view('mv')", message)
        self.assertEqual(rows(self.conn, "SELECT * FROM mv")[1], [], "the backfill was completed")
        self.assertEqual(self.manager.check_schema_drift(), {"mv": "triggers_missing"})
        self.assertEqual(rows(self.conn, "SELECT name FROM sqlite_master WHERE name = 't_old'")[1], ["('t_old',)"])
        self.assertEqual(self.manager.repair_view("mv"), {"mv": "rebuilt"})
        self.assert_maintained("after the named repair")


class FailingRepairTests(SchemaLifecycleCase):
    """A repair that fails is reported with the DDL as applied; it does not stop the other views."""

    def setUp(self) -> None:
        super().setUp()
        self.fail_applications = False

        def fragile(x: Any) -> Any:
            if self.fail_applications:
                raise RuntimeError("fragile is down")
            return x

        self.conn.create_function("fragile", 1, fragile, deterministic=True)
        self.manager.register_view("CREATE VIEW mv_a AS SELECT id, fragile(v) AS fv FROM t")  # repaired first, fails
        self.manager.register_view(f"CREATE VIEW mv_b AS {GROUPED}")  # repaired second

    def test_every_view_is_attempted_and_the_error_names_the_ones_still_drifted(self) -> None:
        self.fail_applications = True
        with self.assertRaises(DriftAfterDdlError) as raised:
            self.manager.apply_schema_ddl(SWAP)
        message = str(raised.exception)
        self.assertIn("was applied", message)
        self.assertIn("'mv_a'", message)
        self.assertIn("repair_view('mv_a')", message)
        self.assertNotIn("'mv_b'", message, "a repaired view is not reported")
        self.assertIsInstance(raised.exception.__cause__, sqlite3.OperationalError)
        # The DDL is applied, mv_b is repaired and maintained, mv_a is exactly as it was.
        self.assertEqual(rows(self.conn, "SELECT name FROM sqlite_master WHERE name = 't_old'")[1], ["('t_old',)"])
        self.assertEqual(self.manager.check_schema_drift(), {"mv_a": "triggers_missing", "mv_b": "ok"})
        self.conn.execute("INSERT INTO t(id, g, v) VALUES (100, 'b', 100)")
        self.conn.commit()
        self.assertEqual(rows(self.conn, "SELECT * FROM mv_b"), rows(self.conn, GROUPED))
        # The named repair works once the cause is gone.
        self.fail_applications = False
        self.assertEqual(self.manager.repair_view("mv_a"), {"mv_a": "rebuilt"})
        self.assertEqual(self.manager.check_schema_drift(), {"mv_a": "ok", "mv_b": "ok"})

    def test_the_repair_of_a_view_the_ddl_did_not_touch_does_not_fail_the_ddl(self) -> None:
        self.conn.execute("DROP TRIGGER " + self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE '%mv_b%' LIMIT 1"
        ).fetchone()[0])
        self.conn.commit()
        self.assertEqual(self.manager.check_schema_drift()["mv_b"], "triggers_missing")
        self.manager.apply_schema_ddl("CREATE TABLE unrelated(id INTEGER PRIMARY KEY)")
        self.assertEqual(self.manager.check_schema_drift(), {"mv_a": "ok", "mv_b": "ok"})


class SelectStarFollowsAddColumnTests(SchemaLifecycleCase):
    """SQLite re-expands ``*`` at every read of the original view."""

    STARS = (
        "SELECT * FROM t",
        "SELECT t.* FROM t",
        "SELECT x.* FROM t AS x WHERE x.g IS NOT NULL",
        "SELECT DISTINCT * FROM t",
    )

    def test_repair_view_expands_the_star_again(self) -> None:
        for select in self.STARS:
            with self.subTest(select=select):
                self.setUp()
                self.register(select)
                self.conn.execute("ALTER TABLE t ADD COLUMN x INTEGER DEFAULT 7")
                self.assertEqual(self.manager.check_schema_drift(), {"mv": "drifted"})
                self.assertEqual(self.manager.repair_view("mv"), {"mv": "rebuilt"})
                self.assertEqual(rows(self.conn, "SELECT * FROM mv")[0], ["id", "g", "v", "x"])
                self.assert_maintained("after repair_view")

    def test_the_stored_definition_is_the_one_written(self) -> None:
        self.register("SELECT * FROM t")
        stored = self.manager.get_catalog()["mv"]["view_sql"]
        self.assertIn("*", stored)
        self.assertNotIn("AS id", stored)


if __name__ == "__main__":
    unittest.main()

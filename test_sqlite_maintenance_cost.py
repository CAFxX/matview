#!/usr/bin/env python3
"""Cost bounds of SQLite maintenance, each next to a differential test against the live view.

Cost is counted in SQLite VM steps (progress handler), never wall-clock time, so
a bound fails deterministically when an optimisation is removed. The oracle is
always the original view run on the same database: exact values, types and
multiplicities, after INSERT / UPDATE / DELETE / UPSERT / bulk statements and a
rolled-back transaction.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from typing import Any, List, Optional, Sequence, Tuple

from matview_sync import MaterializedViewManager


def vm_steps(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> int:
    """SQLite VM steps executed by ``sql`` and every trigger it fires."""
    counter = [0]

    def tick() -> int:
        counter[0] += 1
        return 0

    conn.set_progress_handler(tick, 1)
    try:
        conn.execute(sql, tuple(params)).fetchall()
    finally:
        conn.set_progress_handler(None, 1)
    return counter[0]


def typed_rows(conn: sqlite3.Connection, sql: str) -> List[Tuple[Any, ...]]:
    """Rows with their SQLite storage classes, as a sorted multiset."""
    rows = [tuple((type(v).__name__, v) for v in row) for row in conn.execute(sql).fetchall()]
    return sorted(rows, key=repr)


def new_db(schema: str, seed: Sequence[str] = ()) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(schema)
    for stmt in seed:
        conn.execute(stmt)
    conn.commit()
    return conn


class SqliteCostTestCase(unittest.TestCase):
    def assert_view_matches(self, conn: sqlite3.Connection, name: str, select_sql: str, context: str) -> None:
        self.assertEqual(typed_rows(conn, f"SELECT * FROM {name}"), typed_rows(conn, select_sql), context)

    def run_differential(
        self, conn: sqlite3.Connection, name: str, select_sql: str, statements: Sequence[str]
    ) -> None:
        """Every statement, then the same statements inside a rolled-back transaction."""
        self.assert_view_matches(conn, name, select_sql, "after registration")
        for sql in statements:
            conn.execute(sql)
            conn.commit()
            self.assert_view_matches(conn, name, select_sql, f"after {sql}")
        for sql in statements:
            conn.execute("BEGIN")
            conn.execute(sql)
            conn.execute("ROLLBACK")
            self.assert_view_matches(conn, name, select_sql, f"after rolled-back {sql}")


GUARD_SCHEMA = "CREATE TABLE t(id INTEGER PRIMARY KEY, g INTEGER, v INTEGER, w INTEGER) STRICT;"
GUARD_VIEW = "SELECT g, COUNT(*) AS n, SUM(v) AS s FROM t GROUP BY g"


class GuardTriggerCostTests(SqliteCostTestCase):
    """The writer-probe guard and the maintenance triggers of an UPDATE that sets no column the view reads."""

    ROWS = 1000

    def _db(self, rows: int) -> sqlite3.Connection:
        conn = new_db(GUARD_SCHEMA)
        conn.executemany("INSERT INTO t VALUES (?, ?, ?, 0)", [(i, i % 10, i) for i in range(rows)])
        conn.commit()
        MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {GUARD_VIEW};")
        return conn

    def test_update_of_an_unread_column_costs_the_trigger_floor(self) -> None:
        # Baseline before the fix: 108 steps per row (probe insert plus nested
        # trigger on every row); a hand-written `AFTER UPDATE OF g, v` trigger
        # costs about 11. The bound sits between, so it fails if the guard
        # again fires for every UPDATE.
        for rows in (1000, 4000):
            with self.subTest(rows=rows):
                conn = self._db(rows)
                steps = vm_steps(conn, "UPDATE t SET w = w + 1")
                self.assertLessEqual(steps, 25 * rows)
                self.assert_view_matches(conn, "mv", GUARD_VIEW, "unread column")

    def test_update_of_a_read_column_still_reaches_the_guard_and_maintenance(self) -> None:
        conn = self._db(1000)
        unread = vm_steps(conn, "UPDATE t SET w = w + 1")
        read = vm_steps(conn, "UPDATE t SET v = v + 1")
        self.assertGreater(read, 10 * unread)
        self.assert_view_matches(conn, "mv", GUARD_VIEW, "read column")


class UpdateOfCoversEveryReadColumnTests(SqliteCostTestCase):
    """A column read only through WHERE, JOIN, a subquery, ``*`` or a generated column still fires the triggers."""

    SCHEMA = (
        "CREATE TABLE d(k INTEGER PRIMARY KEY, name TEXT) STRICT;"
        "CREATE TABLE t(id INTEGER PRIMARY KEY, g INTEGER, v INTEGER, w INTEGER, x INTEGER, y INTEGER) STRICT;"
    )
    SEED = (
        "INSERT INTO d VALUES (0, 'a'), (1, 'b'), (2, 'c'), (3, 'd')",
        "INSERT INTO t VALUES (1, 0, 5, 1, 0, 1), (2, 1, 6, 0, 1, 2), (3, 1, 7, 1, 2, 9), (4, 2, 8, 0, 3, 0)",
    )
    VIEWS = {
        "group_by": "SELECT g, COUNT(*) AS n FROM t GROUP BY g",
        "where_only": "SELECT id, v FROM t WHERE w > 0",
        "join_only": "SELECT t.id, d.name FROM t JOIN d ON d.k = t.x",
        "subquery_only": "SELECT id FROM t WHERE y IN (SELECT k FROM d)",
        "star": "SELECT * FROM t",
        "expression": "SELECT id, g * 2 + v AS e FROM t",
        "aggregate_arg": "SELECT g, SUM(v) AS s, MAX(w) AS m FROM t GROUP BY g",
    }
    COLUMNS = ("g", "v", "w", "x", "y")

    def test_every_view_matches_after_updating_each_column(self) -> None:
        for name, select_sql in self.VIEWS.items():
            conn = new_db(self.SCHEMA, self.SEED)
            MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {select_sql};")
            statements = [f"UPDATE t SET {col} = {col} + 1 WHERE id % 2 = 0" for col in self.COLUMNS]
            statements += [f"UPDATE t SET {col} = {col} + 1" for col in self.COLUMNS]
            statements += ["UPDATE t SET v = 100, w = 0 WHERE id = 1", "UPDATE t SET id = id + 10 WHERE id = 4"]
            with self.subTest(view=name):
                self.run_differential(conn, "mv", select_sql, statements)

    def test_a_generated_column_read_by_the_view(self) -> None:
        conn = new_db(
            "CREATE TABLE t(id INTEGER PRIMARY KEY, a INTEGER, b INTEGER, s INTEGER GENERATED ALWAYS AS (a + b) VIRTUAL);",
            ("INSERT INTO t(id, a, b) VALUES (1, 1, 2), (2, 3, 4)",),
        )
        select_sql = "SELECT s, COUNT(*) AS n FROM t GROUP BY s"
        MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {select_sql};")
        self.run_differential(conn, "mv", select_sql, ["UPDATE t SET a = a + 5", "UPDATE t SET b = 0 WHERE id = 1"])

    def test_set_rowid_moves_a_row_of_an_integer_primary_key_table(self) -> None:
        # `SET rowid` names the rowid, not the alias column `id`, so the `OF` list names it too.
        conn = new_db(
            "CREATE TABLE t(id INTEGER PRIMARY KEY, v INTEGER, w INTEGER);",
            ("INSERT INTO t VALUES (1, 1, 1), (2, 2, 2)",),
        )
        select_sql = "SELECT id, v FROM t"
        MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {select_sql};")
        statements = ["UPDATE t SET rowid = 5 WHERE id = 1", "UPDATE t SET _rowid_ = 6 WHERE id = 2", "UPDATE t SET oid = 9 WHERE id = 5"]
        self.run_differential(conn, "mv", select_sql, statements)


class ReplaceGuardTests(unittest.TestCase):
    """``UPDATE OR REPLACE`` deletes a conflicting row without its DELETE trigger unless recursive triggers are on."""

    SCHEMA = """
        CREATE TABLE t(
            id INTEGER PRIMARY KEY, g INTEGER, v INTEGER,
            u INTEGER UNIQUE, p INTEGER, q INTEGER, e INTEGER, ph INTEGER, other INTEGER, z INTEGER, r INTEGER UNIQUE ON CONFLICT REPLACE
        ) STRICT;
        CREATE UNIQUE INDEX t_pq ON t(p, q);
        CREATE UNIQUE INDEX t_expr ON t(abs(e));
        CREATE UNIQUE INDEX t_partial ON t(ph) WHERE other > 0;
        INSERT INTO t VALUES (1, 0, 10, 1, 1, 1, 1, 1, 1, 0, 1), (2, 0, 20, 2, 2, 2, 2, 2, 0, 0, 2), (3, 1, 30, 3, 3, 3, 3, 3, 1, 0, 3);
    """
    VIEW = "SELECT g, COUNT(*) AS n, SUM(v) AS s FROM t GROUP BY g"

    def _db(self, path: str) -> sqlite3.Connection:
        setup = sqlite3.connect(path)
        setup.executescript(self.SCHEMA)
        setup.commit()
        MaterializedViewManager(setup).register_view(f"CREATE VIEW mv AS {self.VIEW};")
        return setup

    def _write(self, statement: str, configured: bool) -> Tuple[Optional[Exception], List[Tuple[Any, ...]], List[Tuple[Any, ...]]]:
        fd, path = tempfile.mkstemp(prefix="matview-replace-", suffix=".sqlite")
        os.close(fd)
        setup = writer = None
        try:
            setup = self._db(path)
            writer = sqlite3.connect(path)
            if configured:
                MaterializedViewManager.configure_sqlite_connection(writer)
            else:
                writer.execute("PRAGMA recursive_triggers = OFF;")
            error: Optional[Exception] = None
            try:
                writer.execute(statement)
                writer.commit()
            except sqlite3.IntegrityError as exc:
                error = exc
                writer.rollback()
            return error, typed_rows(setup, "SELECT * FROM mv"), typed_rows(setup, self.VIEW)
        finally:
            for conn in (writer, setup):
                if conn is not None:
                    conn.close()
            os.unlink(path)

    CONFLICTS = (
        ("unique column", "UPDATE OR REPLACE t SET u = 1 WHERE id = 2"),
        ("composite unique index", "UPDATE OR REPLACE t SET p = 1, q = 1 WHERE id = 2"),
        ("expression unique index", "UPDATE OR REPLACE t SET e = -1 WHERE id = 2"),
        ("partial unique index predicate", "UPDATE OR REPLACE t SET other = 1, ph = 1 WHERE id = 2"),
        ("partial unique index key", "UPDATE OR REPLACE t SET ph = 3 WHERE id = 1"),
        ("primary key", "UPDATE OR REPLACE t SET id = 1 WHERE id = 2"),
        ("rowid", "UPDATE OR REPLACE t SET rowid = 1 WHERE id = 2"),
        ("constraint declared ON CONFLICT REPLACE", "UPDATE t SET r = 1 WHERE id = 2"),
        ("insert or replace (insert guard)", "INSERT OR REPLACE INTO t VALUES (9, 0, 5, 1, 9, 9, 9, 9, 0, 0, 9)"),
    )

    def test_unconfigured_writer_is_refused_for_an_unread_conflicting_column(self) -> None:
        for label, statement in self.CONFLICTS:
            with self.subTest(conflict=label):
                error, view_rows, live_rows = self._write(statement, configured=False)
                self.assertIsNotNone(error, "an unconfigured connection must not delete a row silently")
                self.assertIn("configure_sqlite_connection", str(error))
                self.assertEqual(view_rows, live_rows)

    def test_configured_writer_maintains_every_conflict_path(self) -> None:
        for label, statement in self.CONFLICTS:
            with self.subTest(conflict=label):
                error, view_rows, live_rows = self._write(statement, configured=True)
                self.assertIsNone(error)
                self.assertEqual(view_rows, live_rows)

    def test_an_unconfigured_writer_may_update_a_column_that_cannot_conflict(self) -> None:
        for statement in ("UPDATE t SET z = z + 1", "UPDATE OR REPLACE t SET z = 5 WHERE id = 1"):
            with self.subTest(statement=statement):
                error, view_rows, live_rows = self._write(statement, configured=False)
                self.assertIsNone(error)
                self.assertEqual(view_rows, live_rows)

    def test_the_guard_trigger_lists_the_conflicting_columns(self) -> None:
        conn = new_db(self.SCHEMA)
        MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {self.VIEW};")
        (sql,) = conn.execute("SELECT sql FROM sqlite_master WHERE name = '__matview_trg_mv__t_bu'").fetchone()
        header = sql.split("ON", 1)[0].lower()
        for column in ("g", "v", "u", "p", "q", "e", "ph", "other", "r", "rowid", "id"):
            self.assertNotRegex(header, r"[ ,\"]z[,\" ]")
            self.assertRegex(header, rf"[ ,\"]{column}[,\" ]", column)

    def test_a_new_unique_index_changes_the_view_signature(self) -> None:
        conn = new_db(GUARD_SCHEMA)
        manager = MaterializedViewManager(conn)
        manager.register_view(f"CREATE VIEW mv AS {GUARD_VIEW};")
        self.assertEqual(manager.check_schema_drift(), {"mv": "ok"})
        conn.execute("CREATE UNIQUE INDEX t_w ON t(w)")
        self.assertNotEqual(manager.check_schema_drift(), {"mv": "ok"})


if __name__ == "__main__":
    unittest.main()

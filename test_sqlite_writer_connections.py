#!/usr/bin/env python3
"""SQLite writer connections must enable recursive triggers.

SQLite fires DELETE triggers for rows that ``INSERT OR REPLACE`` /
``REPLACE`` removes implicitly only when ``PRAGMA recursive_triggers`` is ON
on the connection executing the statement, and the PRAGMA is per connection.
``MaterializedViewManager.configure_sqlite_connection`` enables and verifies
it for any writer connection (and the manager applies it to its own
connection, failing closed). These tests use file-backed databases with an
independent writer connection.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from typing import Any, Optional

from matview_sync import MaterializedViewManager

SCHEMA = """
    CREATE TABLE source_rows (
        id INTEGER PRIMARY KEY,
        unique_code TEXT NOT NULL UNIQUE,
        unique_tag TEXT NOT NULL UNIQUE,
        bucket TEXT NOT NULL
    );
    INSERT INTO source_rows VALUES (1, 'code-1', 'tag-1', 'old');
"""
VIEW_SQL = "CREATE VIEW source_rows_materialized AS SELECT id, unique_code, unique_tag, bucket FROM source_rows;"
COUNTS_SQL = "CREATE VIEW source_bucket_counts AS SELECT bucket, COUNT(*) AS n FROM source_rows GROUP BY bucket;"


class WriterInitializerTests(unittest.TestCase):
    def _replace_through_writer(self, replacement: tuple, initialized: bool) -> tuple:
        fd, path = tempfile.mkstemp(prefix="matview-writer-", suffix=".sqlite")
        os.close(fd)
        setup: Optional[sqlite3.Connection] = None
        writer: Optional[sqlite3.Connection] = None
        try:
            setup = sqlite3.connect(path)
            setup.executescript(SCHEMA)
            setup.commit()
            manager = MaterializedViewManager(setup)
            manager.register_view(VIEW_SQL)
            manager.register_view(COUNTS_SQL)

            writer = sqlite3.connect(path)
            if initialized:
                self.assertIs(MaterializedViewManager.configure_sqlite_connection(writer), writer)
                # Idempotent, for connection-pool initialization hooks.
                MaterializedViewManager.configure_sqlite_connection(writer)
            else:
                # Force the unsafe setting independently of the build default.
                writer.execute("PRAGMA recursive_triggers = OFF;")
                self.assertEqual(writer.execute("PRAGMA recursive_triggers;").fetchone()[0], 0)
            writer.execute("INSERT OR REPLACE INTO source_rows VALUES (?, ?, ?, ?);", replacement)
            writer.commit()
            return (
                sorted(setup.execute("SELECT * FROM source_rows_materialized;").fetchall()),
                sorted(setup.execute("SELECT * FROM source_rows;").fetchall()),
                sorted(setup.execute("SELECT bucket, n FROM source_bucket_counts;").fetchall()),
                sorted(setup.execute("SELECT bucket, COUNT(*) FROM source_rows GROUP BY bucket;").fetchall()),
            )
        finally:
            for c in (writer, setup):
                if c is not None:
                    c.close()
            os.unlink(path)

    def test_initialized_writer_maintains_replace_on_every_conflict_path(self) -> None:
        # Every uniqueness path: rowid primary key and both UNIQUE constraints.
        for target, replacement in (
            ("primary key", (1, "code-2", "tag-2", "new")),
            ("unique_code", (2, "code-1", "tag-2", "new")),
            ("unique_tag", (2, "code-2", "tag-1", "new")),
        ):
            with self.subTest(conflict=target):
                mv, live, mv_counts, live_counts = self._replace_through_writer(replacement, initialized=True)
                self.assertEqual(mv, live)
                self.assertEqual(live, [replacement])
                self.assertEqual(mv_counts, live_counts)

    def test_uninitialized_writer_is_refused_on_every_conflict_path(self) -> None:
        # With recursive triggers OFF SQLite skips the implicit-conflict DELETE
        # trigger, so the views would keep the replaced row. The database-side
        # guard rejects the write before any source row changes instead.
        for target, replacement in (
            ("primary key", (1, "code-2", "tag-2", "new")),
            ("unique_code", (2, "code-1", "tag-2", "new")),
            ("unique_tag", (2, "code-2", "tag-1", "new")),
        ):
            with self.subTest(conflict=target):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "configure_sqlite_connection"):
                    self._replace_through_writer(replacement, initialized=False)

    def test_uninitialized_writer_delete_is_maintained_exactly(self) -> None:
        # DELETE never uses the REPLACE conflict algorithm, and
        # recursive_triggers=OFF only suppresses a trigger already running on
        # the trigger stack, so DELETEs from an unconfigured connection stay
        # allowed and exact: a plain DELETE, a self-referencing ON DELETE
        # CASCADE chain, and a user AFTER DELETE trigger that deletes further
        # source rows (whose own recursion SQLite suppresses natively).
        fd, path = tempfile.mkstemp(prefix="matview-writer-", suffix=".sqlite")
        os.close(fd)
        setup: Optional[sqlite3.Connection] = None
        writer: Optional[sqlite3.Connection] = None
        try:
            setup = sqlite3.connect(path)
            setup.executescript(
                """
                CREATE TABLE nodes (
                    id INTEGER PRIMARY KEY,
                    parent INTEGER REFERENCES nodes(id) ON DELETE CASCADE,
                    nxt INTEGER,
                    bucket TEXT NOT NULL
                );
                INSERT INTO nodes VALUES
                    (1, NULL, NULL, 'a'), (2, 1, NULL, 'a'), (3, 2, NULL, 'b'),
                    (10, NULL, 11, 'a'), (11, NULL, 12, 'b'), (12, NULL, 13, 'b'),
                    (13, NULL, NULL, 'c'), (20, NULL, NULL, 'c');
                CREATE TRIGGER user_chain AFTER DELETE ON nodes
                BEGIN DELETE FROM nodes WHERE id = OLD.nxt; END;
                """
            )
            setup.commit()
            manager = MaterializedViewManager(setup)
            views = {
                "node_rows": "SELECT id, parent, nxt, bucket FROM nodes",
                "node_counts": "SELECT bucket, COUNT(*) AS n FROM nodes GROUP BY bucket",
            }
            for name, sql in views.items():
                manager.register_view(f"CREATE VIEW {name} AS {sql};")

            writer = sqlite3.connect(path)
            writer.execute("PRAGMA foreign_keys = ON;")
            writer.execute("PRAGMA recursive_triggers = OFF;")
            for stmt in (
                "DELETE FROM nodes WHERE id = 20",
                "DELETE FROM nodes WHERE id = 1",
                "DELETE FROM nodes WHERE id = 10",
            ):
                writer.execute(stmt)
                writer.commit()
                for name, sql in views.items():
                    with self.subTest(stmt=stmt, view=name):
                        self.assertEqual(
                            sorted(setup.execute(f"SELECT * FROM {name};").fetchall()),
                            sorted(setup.execute(sql).fetchall()),
                        )
            # Native semantics, independent of matview: the cascade removed
            # 2 and 3; the user trigger removed 11 but its own recursion was
            # suppressed, so 12 and 13 survive.
            self.assertEqual(
                sorted(r[0] for r in setup.execute("SELECT id FROM nodes;").fetchall()), [12, 13]
            )
        finally:
            for c in (writer, setup):
                if c is not None:
                    c.close()
            os.unlink(path)

    def test_initializer_fails_closed_and_closes_its_cursor(self) -> None:
        class Cursor:
            def __init__(self, readback: Any, fail: bool = False) -> None:
                self.readback, self.fail, self.closed = readback, fail, False

            def execute(self, sql: str) -> None:
                return None  # DB-API does not require returning the cursor

            def fetchone(self) -> Any:
                if self.fail:
                    raise sqlite3.OperationalError("injected PRAGMA readback failure")
                return self.readback

            def close(self) -> None:
                self.closed = True

        class Connection:
            def __init__(self, cursor: Cursor) -> None:
                self._cursor = cursor

            def cursor(self) -> Cursor:
                return self._cursor

        ok = Cursor((1,))
        conn = Connection(ok)
        self.assertIs(MaterializedViewManager.configure_sqlite_connection(conn), conn)
        self.assertTrue(ok.closed)
        for label, cursor, error in (
            ("readback 0", Cursor((0,)), RuntimeError),
            ("no row", Cursor(None), RuntimeError),
            ("readback error", Cursor((1,), fail=True), sqlite3.OperationalError),
        ):
            with self.subTest(case=label):
                with self.assertRaises(error):
                    MaterializedViewManager.configure_sqlite_connection(Connection(cursor))
                self.assertTrue(cursor.closed)
        with self.assertRaises(TypeError):
            MaterializedViewManager.configure_sqlite_connection(object())

    _NORMALIZE_SCHEMA = """
        CREATE TABLE norm_rows (id INTEGER PRIMARY KEY, grp INTEGER NOT NULL, value TEXT);
        INSERT INTO norm_rows VALUES (1, 1, 'initial'), (2, 1, 'b'), (3, 2, NULL);
    """
    _NORMALIZE_TRIGGER = """
        CREATE TRIGGER normalize_value
        AFTER UPDATE OF value ON norm_rows
        {guard}
        BEGIN
            UPDATE norm_rows SET value = trim(NEW.value) WHERE id = NEW.id;
        END;
    """

    def test_guarded_self_updating_trigger_is_maintained_under_recursive_triggers(self) -> None:
        """README pattern: a self-updating user trigger guarded by a null-safe
        ``WHEN NEW.value IS NOT OLD.value`` terminates under the
        ``recursive_triggers = ON`` setting matview requires, and every view
        stays equal to the original query through the recursive updates."""
        views = {
            "norm_proj": "SELECT id, grp, value FROM norm_rows",
            "norm_counts": "SELECT value, COUNT(*) AS n, SUM(grp) AS s FROM norm_rows GROUP BY value",
            "norm_minmax": "SELECT grp, MIN(value) AS lo, MAX(value) AS hi, COUNT(value) AS c FROM norm_rows GROUP BY grp",
        }
        conn = sqlite3.connect(":memory:", isolation_level=None)
        try:
            conn.executescript(self._NORMALIZE_SCHEMA)
            # Created before registration: SQLite fires the newest trigger
            # first, so matview's triggers maintain the outer row change before
            # the user trigger's nested UPDATE runs (see the next test).
            conn.executescript(self._NORMALIZE_TRIGGER.format(guard="WHEN NEW.value IS NOT OLD.value"))
            manager = MaterializedViewManager(conn)
            self.assertEqual(conn.execute("PRAGMA recursive_triggers;").fetchone()[0], 1)
            for name, sql in views.items():
                manager.register_view(f"CREATE VIEW {name} AS {sql}")

            def check(step: str) -> None:
                for name, sql in views.items():
                    with self.subTest(step=step, view=name):
                        self.assertEqual(
                            sorted(conn.execute(f"SELECT * FROM {name}").fetchall(), key=repr),
                            sorted(conn.execute(sql).fetchall(), key=repr),
                        )

            conn.execute("UPDATE norm_rows SET value = '  normalized  ' WHERE id = 1")
            self.assertEqual(conn.execute("SELECT value FROM norm_rows WHERE id = 1").fetchone(), ("normalized",))
            check("single-row normalization")
            # NULL transitions both ways: IS NOT is null-safe, so the recursive
            # invocation stops instead of being skipped (!= would yield NULL).
            conn.execute("UPDATE norm_rows SET value = NULL WHERE id = 1")
            conn.execute("UPDATE norm_rows SET value = ' x ' WHERE id = 3")
            self.assertEqual(conn.execute("SELECT value FROM norm_rows ORDER BY id").fetchall(),
                             [(None,), ("b",), ("x",)])
            check("NULL transitions")
            # Multi-row statement: every row recurses once, groups merge.
            conn.execute("UPDATE norm_rows SET value = ' b' || substr('  ', 1, id)")
            self.assertEqual({r[0] for r in conn.execute("SELECT value FROM norm_rows")}, {"b"})
            check("multi-row merge")
            # REPLACE (the reason recursive triggers are on) next to the user trigger.
            conn.execute("REPLACE INTO norm_rows VALUES (2, 2, 'z')")
            check("replace")
            # A rolled-back recursive update restores views and base table.
            conn.execute("BEGIN")
            conn.execute("UPDATE norm_rows SET value = '  rolled  ' WHERE grp = 1")
            check("inside transaction")
            conn.execute("ROLLBACK")
            check("after rollback")
            self.assertEqual(set(manager.check_schema_drift().values()), {"ok"})
        finally:
            conn.close()

    def test_self_updating_trigger_created_after_registration_needs_repair(self) -> None:
        # The same guarded trigger created after registration fires before the
        # maintenance triggers and the view keeps the pre-normalization value.
        # check_schema_drift() reports it and repair_view() fixes the order.
        conn = sqlite3.connect(":memory:", isolation_level=None)
        try:
            conn.executescript(self._NORMALIZE_SCHEMA)
            manager = MaterializedViewManager(conn)
            manager.register_view("CREATE VIEW norm_proj AS SELECT id, value FROM norm_rows")
            conn.executescript(self._NORMALIZE_TRIGGER.format(guard="WHEN NEW.value IS NOT OLD.value"))
            self.assertEqual(manager.check_schema_drift(), {"norm_proj": "triggers_out_of_order"})
            conn.execute("UPDATE norm_rows SET value = '  late  ' WHERE id = 1")
            live = sorted(conn.execute("SELECT id, value FROM norm_rows").fetchall())
            self.assertNotEqual(sorted(conn.execute("SELECT * FROM norm_proj").fetchall()), live)
            self.assertEqual(manager.repair_view("norm_proj"), {"norm_proj": "rebuilt"})
            self.assertEqual(manager.check_schema_drift(), {"norm_proj": "ok"})
            conn.execute("UPDATE norm_rows SET value = '  again  ' WHERE id = 2")
            self.assertEqual(sorted(conn.execute("SELECT * FROM norm_proj").fetchall()),
                             sorted(conn.execute("SELECT id, value FROM norm_rows").fetchall()))
        finally:
            conn.close()

    def test_unguarded_self_updating_trigger_fails_under_recursive_triggers(self) -> None:
        # The limitation the README documents: SQLite's default (recursive
        # triggers OFF) fires the unguarded trigger once; the setting matview
        # requires makes it recurse to SQLITE_MAX_TRIGGER_DEPTH and fail.
        for configured in (False, True):
            with self.subTest(recursive_triggers=configured):
                conn = sqlite3.connect(":memory:")
                try:
                    conn.execute(f"PRAGMA recursive_triggers = {'ON' if configured else 'OFF'}")
                    conn.executescript(self._NORMALIZE_SCHEMA + self._NORMALIZE_TRIGGER.format(guard=""))
                    if configured:
                        with self.assertRaisesRegex(sqlite3.OperationalError, "too many levels of trigger recursion"):
                            conn.execute("UPDATE norm_rows SET value = '  n  ' WHERE id = 1")
                    else:
                        conn.execute("UPDATE norm_rows SET value = '  n  ' WHERE id = 1")
                        self.assertEqual(conn.execute("SELECT value FROM norm_rows WHERE id = 1").fetchone(), ("n",))
                finally:
                    conn.close()

    def test_manager_configures_its_own_connection_and_fails_closed(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("PRAGMA recursive_triggers = OFF;")
            MaterializedViewManager(conn)
            self.assertEqual(conn.execute("PRAGMA recursive_triggers;").fetchone()[0], 1)
        finally:
            conn.close()

        class RefusesPragma:
            """A SQLite-compatible connection on which the PRAGMA does not take effect."""

            in_transaction = False

            def __init__(self) -> None:
                self._raw = sqlite3.connect(":memory:")

            def cursor(self) -> Any:
                raw = self._raw.cursor()

                class Cursor:
                    def execute(self, sql: str, *args: Any) -> Any:
                        if sql.strip().upper().startswith("PRAGMA RECURSIVE_TRIGGERS ="):
                            return None
                        return raw.execute(sql, *args)

                    def __getattr__(self, name: str) -> Any:
                        return getattr(raw, name)

                return Cursor()

            def commit(self) -> None:
                self._raw.commit()

            def rollback(self) -> None:
                self._raw.rollback()

        fake = RefusesPragma()
        try:
            with self.assertRaisesRegex(RuntimeError, "recursive_triggers"):
                MaterializedViewManager(fake, dialect="sqlite")
        finally:
            fake._raw.close()


if __name__ == "__main__":
    unittest.main()

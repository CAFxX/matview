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
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from typing import Any, Optional

from matview_sync import MaterializedViewManager
from matview.diagnostics import DiagnosedRefusal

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
                with self.assertRaises(sqlite3.IntegrityError) as raised:
                    self._replace_through_writer(replacement, initialized=False)
                # The message names the pragma to run and why, not the library's internal API
                # (configure_sqlite_connection()); it is a literal of the generated trigger, which the
                # 100-column layout of the formatted SQL cannot break.
                message = str(raised.exception)
                self.assertIn("PRAGMA recursive_triggers = ON", message)
                self.assertIn("REPLACE", message)
                self.assertNotIn("configure_sqlite_connection", message)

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
            # SUM over a column of a non-STRICT table may accumulate REAL values:
            # the live result is plan-dependent, so the default is a refusal
            # (not lifted by ignore_limitations) and the test opts in per code.
            with self.assertRaises(DiagnosedRefusal) as refused:
                manager.register_view(f"CREATE VIEW norm_counts AS {views['norm_counts']}", ignore_limitations=True)
            self.assertEqual(refused.exception.diagnostic.code, "FLOAT_PLAN_DEPENDENT_REFUSED")
            for name, sql in views.items():
                manager.register_view(
                    f"CREATE VIEW {name} AS {sql}",
                    accept_limitations=("FLOAT_REASSOCIATION_ALLOWED",) if name == "norm_counts" else (),
                )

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
                        # SQLite 3.54 words the same SQLITE_MAX_TRIGGER_DEPTH error "triggers nested too deep".
                        depth_error = "too many levels of trigger recursion|triggers nested too deep"
                        with self.assertRaisesRegex(sqlite3.OperationalError, depth_error):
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


CONFIGURED_WRITES = (
    "INSERT INTO source_rows VALUES (2, 'code-2', 'tag-2', 'new');",
    "UPDATE source_rows SET bucket = 'mid' WHERE id = 2;",
    # REPLACE removes row 1 through its unique_code conflict.
    "INSERT OR REPLACE INTO source_rows VALUES (3, 'code-1', 'tag-3', 'rep');",
    "INSERT INTO source_rows VALUES (3, 'x', 'tag-9', 'up') ON CONFLICT (id) DO UPDATE SET bucket = excluded.bucket;",
    "INSERT INTO source_rows SELECT id + 10, unique_code || 'z', unique_tag || 'z', bucket FROM source_rows;",
    "DELETE FROM source_rows WHERE id = 2;",
)
REFUSED_WRITES = (
    "INSERT INTO source_rows VALUES (2, 'code-2', 'tag-2', 'new');",
    "UPDATE source_rows SET bucket = 'mid' WHERE id = 1;",
    "INSERT OR REPLACE INTO source_rows VALUES (1, 'code-2', 'tag-2', 'rep');",
    "REPLACE INTO source_rows VALUES (2, 'code-1', 'tag-2', 'rep');",
)


class WriterGuardTrustedSchemaTests(unittest.TestCase):
    """The writer guards must work with ``PRAGMA trusted_schema`` both OFF (the
    ``sqlite3`` shell default; SQLite then refuses virtual tables such as
    ``pragma_recursive_triggers`` inside triggers) and ON (Python's default).
    A configured writer (recursive_triggers ON) must never fail, whatever
    trusted_schema is; an unconfigured one must always be refused."""

    def setUp(self) -> None:
        fd, self.path = tempfile.mkstemp(prefix="matview-trusted-", suffix=".sqlite")
        os.close(fd)
        self.addCleanup(os.unlink, self.path)
        self._install()

    def _install(self) -> None:
        """(Re)create the source table and both registered views from scratch."""
        for suffix in ("", "-wal", "-shm", "-journal"):
            if os.path.exists(self.path + suffix):
                os.unlink(self.path + suffix)
        setup = sqlite3.connect(self.path)
        try:
            setup.executescript(SCHEMA)
            setup.commit()
            manager = MaterializedViewManager(setup)
            manager.register_view(VIEW_SQL)
            manager.register_view(COUNTS_SQL)
        finally:
            setup.close()

    def _writer(self, trusted: bool, recursive: bool) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        self.addCleanup(conn.close)
        conn.execute(f"PRAGMA trusted_schema = {'ON' if trusted else 'OFF'};")
        conn.execute(f"PRAGMA recursive_triggers = {'ON' if recursive else 'OFF'};")
        self.assertEqual(conn.execute("PRAGMA trusted_schema;").fetchone()[0], int(trusted))
        self.assertEqual(conn.execute("PRAGMA recursive_triggers;").fetchone()[0], int(recursive))
        return conn

    def _assert_views_match_live(self, conn: sqlite3.Connection) -> None:
        self.assertEqual(
            conn.execute("SELECT * FROM source_rows_materialized EXCEPT SELECT * FROM source_rows;").fetchall(), []
        )
        self.assertEqual(
            conn.execute("SELECT * FROM source_rows EXCEPT SELECT * FROM source_rows_materialized;").fetchall(), []
        )
        self.assertEqual(
            sorted(conn.execute("SELECT bucket, n FROM source_bucket_counts;").fetchall()),
            sorted(conn.execute("SELECT bucket, COUNT(*) FROM source_rows GROUP BY bucket;").fetchall()),
        )

    def _probe_tables(self, conn: sqlite3.Connection) -> list:
        return [
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE '%wp\\_%' ESCAPE '\\';")
        ]

    def test_configured_writer_never_fails_and_stays_exact(self) -> None:
        for trusted in (False, True):
            with self.subTest(trusted_schema=trusted):
                self._install()
                conn = self._writer(trusted, recursive=True)
                for stmt in CONFIGURED_WRITES:
                    conn.execute(stmt)
                    conn.commit()
                    self._assert_views_match_live(conn)
                probes = self._probe_tables(conn)
                self.assertEqual(len(probes), 2)  # one per registered view
                for table in probes:  # nothing is ever stored in a probe table
                    self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table};").fetchone()[0], 0)

    def test_unconfigured_writer_is_always_refused_without_changes(self) -> None:
        for trusted in (False, True):
            with self.subTest(trusted_schema=trusted):
                self._install()
                conn = self._writer(trusted, recursive=False)
                before = conn.execute("SELECT * FROM source_rows ORDER BY id;").fetchall()
                for stmt in REFUSED_WRITES:
                    with self.assertRaises(sqlite3.IntegrityError) as ctx:
                        conn.execute(stmt)
                    self.assertIn("PRAGMA recursive_triggers = ON", str(ctx.exception), stmt)
                    self.assertNotIn("unsafe use of virtual table", str(ctx.exception), stmt)
                conn.rollback()
                self.assertEqual(conn.execute("SELECT * FROM source_rows ORDER BY id;").fetchall(), before)
                for table in self._probe_tables(conn):  # the aborted probe row was rolled back
                    self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table};").fetchone()[0], 0)
                self._assert_views_match_live(conn)

    def test_unconfigured_writer_delete_stays_allowed_for_both_settings(self) -> None:
        for trusted in (False, True):
            with self.subTest(trusted_schema=trusted):
                self._install()
                conn = self._writer(trusted, recursive=False)
                conn.execute("DELETE FROM source_rows WHERE id = 1;")
                conn.commit()
                self._assert_views_match_live(conn)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM source_rows;").fetchone()[0], 0)
                conn.execute("DELETE FROM source_rows;")
                conn.commit()
                self._assert_views_match_live(conn)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM source_rows_materialized;").fetchone()[0], 0)
                conn.executescript("PRAGMA recursive_triggers = ON; INSERT INTO source_rows VALUES (1, 'code-1', 'tag-1', 'old');")
                conn.commit()

    def test_probe_objects_follow_the_view_lifecycle(self) -> None:
        conn = self._writer(trusted=False, recursive=True)
        manager = MaterializedViewManager(conn)

        def objects() -> list:
            return sorted(
                conn.execute(
                    "SELECT type, name FROM sqlite_master WHERE name LIKE '%\\_wp\\_%' ESCAPE '\\' OR name LIKE '%\\_bp' ESCAPE '\\';"
                ).fetchall()
            )

        installed = objects()
        self.assertEqual(sorted(t for t, _ in installed), ["table", "table", "trigger", "trigger"])
        manager.repair_view("source_rows_materialized")
        self.assertEqual(objects(), installed)
        conn.execute("INSERT INTO source_rows VALUES (7, 'code-7', 'tag-7', 'rep');")
        conn.commit()
        self._assert_views_match_live(conn)
        self.assertTrue(manager.drop_view("source_rows_materialized"))
        self.assertTrue(manager.drop_view("source_bucket_counts"))
        self.assertEqual(objects(), [])
        # With no view left, source writes are no longer guarded or maintained.
        conn.execute("INSERT INTO source_rows VALUES (8, 'code-8', 'tag-8', 'rep');")
        conn.commit()

    @unittest.skipUnless(shutil.which("sqlite3"), "the sqlite3 shell is not installed")
    def test_sqlite3_shell_writer_with_its_default_trusted_schema(self) -> None:
        # The real shell, with whatever trusted_schema default it was built
        # with and no extra pragma besides the documented one.
        def shell(script: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                ["sqlite3", self.path], input=script, capture_output=True, text=True, timeout=60, check=False
            )

        configured = shell(
            "PRAGMA recursive_triggers = ON;\n"
            "INSERT INTO source_rows VALUES (2, 'code-2', 'tag-2', 'new');\n"
            "INSERT OR REPLACE INTO source_rows VALUES (3, 'code-1', 'tag-3', 'rep');\n"
            "UPDATE source_rows SET bucket = 'mid' WHERE id = 2;\n"
        )
        self.assertEqual(configured.returncode, 0, configured.stderr)
        self.assertNotIn("unsafe use of virtual table", configured.stderr)
        conn = sqlite3.connect(self.path)
        self.addCleanup(conn.close)
        self._assert_views_match_live(conn)
        self.assertEqual(
            sorted(conn.execute("SELECT id, bucket FROM source_rows;").fetchall()), [(2, "mid"), (3, "rep")]
        )
        unconfigured = shell(
            "PRAGMA recursive_triggers = OFF;\n"
            "INSERT OR REPLACE INTO source_rows VALUES (3, 'code-9', 'tag-9', 'bad');\n"
        )
        self.assertNotEqual(unconfigured.returncode, 0)
        self.assertIn("PRAGMA recursive_triggers = ON", unconfigured.stderr)
        self.assertNotIn("unsafe use of virtual table", unconfigured.stderr)
        self._assert_views_match_live(conn)


class WriterAuthorizerTests(unittest.TestCase):
    """GUIDE.md, "SQLite writer connections": an authorizer that hides a column the
    triggers read makes SQLite substitute NULL inside the triggers, so the stored
    result diverges from the live view; hiding a column the view does not
    reference stays exact. This pins the documented requirement on native SQLite."""

    VIEW = "CREATE VIEW t_max_sum AS SELECT k, MAX(v) AS m, SUM(v) AS s FROM t GROUP BY k"
    LIVE = "SELECT k, MAX(v) AS m, SUM(v) AS s FROM t GROUP BY k ORDER BY k"

    def _delete_through_writer_hiding(self, column: str) -> tuple[list, list]:
        directory = tempfile.mkdtemp(prefix="matview-authorizer-")
        self.addCleanup(shutil.rmtree, directory)
        path = os.path.join(directory, "db.sqlite")
        setup = sqlite3.connect(path)
        self.addCleanup(setup.close)
        setup.executescript(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, k INTEGER, v INTEGER, secret INTEGER) STRICT;"
            "INSERT INTO t VALUES (1, 1, 10, 0), (2, 1, 50, 1), (3, 1, 30, 0);"
        )
        MaterializedViewManager(setup).register_view(self.VIEW)
        setup.commit()

        writer = sqlite3.connect(path)
        self.addCleanup(writer.close)
        MaterializedViewManager.configure_sqlite_connection(writer)

        def hide(action: int, table: Optional[str], col: Optional[str], _db: Optional[str], _src: Optional[str]) -> int:
            if action == sqlite3.SQLITE_READ and table == "t" and col == column:
                return sqlite3.SQLITE_IGNORE
            return sqlite3.SQLITE_OK

        writer.set_authorizer(hide)
        writer.execute("DELETE FROM t WHERE id = 2")
        writer.commit()
        return (
            setup.execute("SELECT k, m, s FROM t_max_sum ORDER BY k").fetchall(),
            setup.execute(self.LIVE).fetchall(),
        )

    def test_authorizer_hiding_a_referenced_column_diverges(self) -> None:
        stored, live = self._delete_through_writer_hiding("v")
        self.assertEqual(live, [(1, 30, 40)])
        self.assertEqual(stored, [(1, 50, 90)])

    def test_authorizer_hiding_an_unreferenced_column_stays_exact(self) -> None:
        stored, live = self._delete_through_writer_hiding("secret")
        self.assertEqual(live, [(1, 30, 40)])
        self.assertEqual(stored, live)


if __name__ == "__main__":
    unittest.main()

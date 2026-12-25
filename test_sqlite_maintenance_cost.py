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
import random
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


class RowidReadByASubqueryTests(SqliteCostTestCase):
    """A view that reads another table's implicit rowid sees `SET rowid = ...` on that table."""

    def test_set_rowid_of_a_table_without_an_alias_column(self) -> None:
        conn = new_db(
            "CREATE TABLE t(id INTEGER, x INTEGER, g INTEGER); CREATE TABLE u(k INTEGER, y INTEGER);",
            ("INSERT INTO t VALUES (10, 1, 1), (20, 2, 1)", "INSERT INTO u VALUES (1, 1), (2, 7)"),
        )
        select_sql = "SELECT x, COUNT(*) AS n FROM t WHERE x IN (SELECT oid FROM u) GROUP BY x"
        MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {select_sql};")
        self.run_differential(conn, "mv", select_sql, ["UPDATE u SET rowid = 200 WHERE k = 1", "UPDATE u SET rowid = 1 WHERE k = 1"])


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
    # No SUM: a SUM view lists every primary-key and index column in the UPDATE
    # triggers for its scan order, which would hide a guard that ignored them.
    VIEW = "SELECT g, COUNT(*) AS n, MAX(v) AS m FROM t GROUP BY g"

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
                self.assertIn("recursive_triggers = ON is required", str(error))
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

    def test_the_drift_names_a_unique_index_added_after_registration(self) -> None:
        # Cause and remedy: the new unique column is not in the installed guard, so
        # the status says so; repair_view() re-guards and returns the view to "ok".
        for column, status in (("w", "unique_index_added"), ("v", "drifted"), ("g, w", "unique_index_added")):
            with self.subTest(index_on=column):
                conn = new_db(GUARD_SCHEMA)
                manager = MaterializedViewManager(conn)
                manager.register_view(f"CREATE VIEW mv AS {GUARD_VIEW};")
                conn.execute(f"CREATE UNIQUE INDEX t_u ON t({column})")
                self.assertEqual(manager.check_schema_drift(), {"mv": status})
                manager.repair_view("mv")
                self.assertEqual(manager.check_schema_drift(), {"mv": "ok"})
        conn = new_db(GUARD_SCHEMA)
        manager = MaterializedViewManager(conn)
        manager.register_view(f"CREATE VIEW mv AS {GUARD_VIEW};")
        conn.execute("CREATE INDEX t_n ON t(w)")  # not unique: nothing to guard, no drift
        self.assertEqual(manager.check_schema_drift(), {"mv": "ok"})


class SameGroupUpdateTests(SqliteCostTestCase):
    """A row that keeps its group writes nothing; one that changes group (even only in spelling or type) still moves."""

    SCHEMA = """
        CREATE TABLE ev(id INTEGER PRIMARY KEY, page TEXT, k, t INTEGER NOT NULL, n INTEGER NOT NULL, m INTEGER);
        CREATE INDEX ev_page_t ON ev(page, t);
    """
    SEED = (
        "INSERT INTO ev VALUES (1, 'a', 1, 10, 1, 1), (2, 'A', 1, 70, 2, NULL), (3, 'b', NULL, 130, 3, 3)",
        "INSERT INTO ev VALUES (4, 'b', 1.0, 131, 4, NULL), (5, 'c', '1', 5, 5, 5), (6, 'c', 0.0, 6, 6, 6), (7, NULL, -0.0, 7, 7, 7)",
    )
    VIEWS = {
        "bucket": "SELECT page, t / 60 * 60 AS bucket, COUNT(*) AS views FROM ev GROUP BY page, bucket",
        "key": "SELECT k, COUNT(*) AS c FROM ev GROUP BY k",
        "not_null_count": "SELECT k, COUNT(n) AS c, COUNT(*) AS d FROM ev GROUP BY k",
        "nullable_count": "SELECT k, COUNT(m) AS c FROM ev GROUP BY k",
        "text_key": "SELECT page, COUNT(*) AS c FROM ev GROUP BY page",
        "expression_key": "SELECT lower(page) AS p, COUNT(*) AS c FROM ev GROUP BY lower(page)",
        "filtered": "SELECT k, COUNT(*) AS c FROM ev WHERE t > 6 GROUP BY k",
    }
    STATEMENTS = (
        "UPDATE ev SET t = t + 1",
        "UPDATE ev SET t = t + 61",
        "UPDATE ev SET t = t + 0",
        "UPDATE ev SET k = k",
        "UPDATE ev SET k = NULL WHERE id % 3 = 0",
        "UPDATE ev SET k = CAST(k AS TEXT) WHERE k IS NOT NULL",
        "UPDATE ev SET k = k * 1.0 WHERE id < 5",
        "UPDATE ev SET k = -0.0 WHERE id = 6",
        "UPDATE ev SET page = upper(page)",
        "UPDATE ev SET page = lower(page) WHERE id > 2",
        "UPDATE ev SET m = m + 1",
        "UPDATE ev SET n = n + 1",
        "DELETE FROM ev WHERE id % 2 = 0",
        "INSERT INTO ev SELECT MAX(id) + 1, 'a', 1, 11, 1, 1 FROM ev UNION ALL SELECT MAX(id) + 2, 'z', 2, 1, 1, 1 FROM ev",
        "INSERT INTO ev SELECT * FROM ev WHERE id = 1 ON CONFLICT (id) DO UPDATE SET t = t + 1",
        "INSERT INTO ev SELECT * FROM ev WHERE id = 3 ON CONFLICT (id) DO UPDATE SET page = 'q'",
        "UPDATE ev SET t = t + 1 WHERE id < 5",
    )

    def test_every_view_matches_after_every_statement_and_rollback(self) -> None:
        for name, select_sql in self.VIEWS.items():
            conn = new_db(self.SCHEMA, self.SEED)
            MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {select_sql};")
            with self.subTest(view=name):
                self.run_differential(conn, "mv", select_sql, self.STATEMENTS)

    def test_an_explicit_collation_in_a_group_key_does_not_hide_a_spelling_change(self) -> None:
        # `name COLLATE NOCASE` on the left of the identity test would make
        # 'N0' and 'n0' identical; the displayed spelling follows the update.
        for aggregate in ("COUNT(*) AS c", "SUM(v) AS c"):
            conn = new_db(
                "CREATE TABLE d(g INTEGER PRIMARY KEY, name TEXT NOT NULL, v INTEGER NOT NULL) STRICT;",
                ("INSERT INTO d VALUES (1, 'N0', 5), (2, 'x', 1)",),
            )
            select_sql = f"SELECT name COLLATE NOCASE AS nm, {aggregate} FROM d GROUP BY name COLLATE NOCASE"
            MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {select_sql};")
            with self.subTest(aggregate=aggregate):
                self.run_differential(conn, "mv", select_sql, ["UPDATE d SET name = 'n0' WHERE g = 1", "UPDATE d SET name = 'N0'"])

    def test_an_explicit_collation_in_a_projected_item_does_not_hide_a_spelling_change(self) -> None:
        # The same identity test guards a selected non-aggregate expression that is
        # not a group key (here one row per group, so the live value is determined).
        conn = new_db(
            "CREATE TABLE d(g INTEGER PRIMARY KEY, name TEXT NOT NULL, v INTEGER NOT NULL) STRICT;",
            ("INSERT INTO d VALUES (1, 'N0', 5), (2, 'x', 1)",),
        )
        select_sql = "SELECT g, name COLLATE NOCASE AS nm, COUNT(*) AS c FROM d GROUP BY g"
        MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {select_sql};")
        self.run_differential(conn, "mv", select_sql, ["UPDATE d SET name = 'n0' WHERE g = 1", "UPDATE d SET name = 'N0'"])

    def test_moving_an_event_within_its_bucket_writes_only_the_source_row(self) -> None:
        # Baseline before the fix: 4 changes and 1,306 steps (decrement, upsert,
        # empty-group cleanup, re-read of the stored bucket). The bound is
        # independent of the table size.
        view = "SELECT page, t / 60 * 60 AS bucket, COUNT(*) AS views FROM ev GROUP BY page, bucket"
        for rows in (1000, 10000):
            with self.subTest(rows=rows):
                conn = new_db(self.SCHEMA)
                conn.executemany("INSERT INTO ev VALUES (?, ?, ?, ?, 1, 1)", [(i, f"p{i % 5}", i % 7, i * 7) for i in range(rows)])
                conn.commit()
                MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {view};")
                for statement in (
                    "UPDATE ev SET t = t + 1 WHERE id = 500 AND t % 60 < 50",
                    "UPDATE ev SET n = n + 1 WHERE id = 500",
                ):
                    before = conn.total_changes
                    steps = vm_steps(conn, statement)
                    self.assertEqual(conn.total_changes - before, 1, statement)
                    self.assertLessEqual(steps, 400, statement)
                self.assert_view_matches(conn, "mv", view, "within the bucket")
                # A move to another bucket still maintains both groups.
                before = conn.total_changes
                conn.execute("UPDATE ev SET t = t + 3600 WHERE id = 10")
                self.assertGreater(conn.total_changes - before, 1)
                self.assert_view_matches(conn, "mv", view, "to another bucket")


class FullRefreshJoinProjectionStoreTests(SqliteCostTestCase):
    """A join projection without a derivable key is a rowid heap that must keep duplicate rows."""

    SCHEMA = (
        "CREATE TABLE d(k INTEGER PRIMARY KEY, name TEXT) STRICT;"
        "CREATE TABLE t(id INTEGER PRIMARY KEY, g INTEGER, v INTEGER) STRICT;"
    )
    SEED = (
        "INSERT INTO d VALUES (1, 'a'), (2, 'a'), (3, NULL)",
        "INSERT INTO t VALUES (1, 1, 5), (2, 2, 5), (3, 3, 6), (4, 9, 7)",
    )
    VIEWS = {
        "duplicate_names": "SELECT d.name FROM t JOIN d ON d.k = t.g",
        "id_and_name": "SELECT t.id, d.name FROM t JOIN d ON d.k = t.g",
        "values": "SELECT t.v, d.name FROM t JOIN d ON d.k = t.g",
    }
    STATEMENTS = (
        "INSERT INTO t SELECT MAX(id) + 1, 1, 5 FROM t",
        "UPDATE t SET g = 2 WHERE id = 1",
        "UPDATE t SET v = v + 1",
        "UPDATE d SET name = 'a' WHERE k = 3",
        "INSERT INTO d SELECT MAX(k) + 1, 'a' FROM d",
        "UPDATE t SET g = 4 WHERE id = 4",
        "DELETE FROM t WHERE id = 2",
        "DELETE FROM d WHERE k = 1",
    )

    def test_duplicates_survive_every_statement_and_rollback(self) -> None:
        for name, select_sql in self.VIEWS.items():
            conn = new_db(self.SCHEMA, self.SEED)
            MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {select_sql};")
            keys = [row[5] for row in conn.execute("PRAGMA table_info(__matview_store_mv)").fetchall()]
            self.assertEqual(sum(keys), 0, "the full-refresh store has no key: its rows repeat")
            with self.subTest(view=name):
                self.run_differential(conn, "mv", select_sql, self.STATEMENTS)


class SelfJoinGroupScopeTests(SqliteCostTestCase):
    """A group-scoped self-join recomputes the groups holding the changed row, not the whole store."""

    SCHEMA = "CREATE TABLE u(id INTEGER PRIMARY KEY, p INTEGER, x INTEGER NOT NULL) STRICT;"
    SCHEMA_Q = "CREATE TABLE u(id INTEGER PRIMARY KEY, p INTEGER, q INTEGER, g INTEGER, x INTEGER NOT NULL) STRICT;"
    SEED = (
        "INSERT INTO u VALUES (1, 2, 10), (2, 3, 20), (3, 3, 30), (4, 1, 40), (5, NULL, 50), (6, 6, 60), (7, 99, 70), (8, 2, 80)",
    )
    VIEWS = {
        "key_from_first_alias": "SELECT a.p, SUM(b.x) AS s FROM u a JOIN u b ON b.id = a.p GROUP BY a.p",
        "key_from_second_alias": "SELECT b.id, COUNT(*) AS n, SUM(a.x) AS s FROM u a JOIN u b ON b.id = a.p GROUP BY b.id",
        "three_occurrences": "SELECT a.p, COUNT(*) AS n FROM u a JOIN u b ON b.id = a.p JOIN u c ON c.id = b.p GROUP BY a.p",
        "key_expression": "SELECT a.p % 3 AS k, SUM(b.x) AS s FROM u a JOIN u b ON b.id = a.p GROUP BY a.p % 3",
        "key_over_both_aliases": "SELECT a.p, b.x, COUNT(*) AS n FROM u a JOIN u b ON b.id = a.p GROUP BY a.p, b.x",
        "left_join": "SELECT a.p, COUNT(b.id) AS n FROM u a LEFT JOIN u b ON b.id = a.p GROUP BY a.p",
        "filtered": "SELECT a.p, SUM(b.x) AS s FROM u a JOIN u b ON b.id = a.p WHERE b.x > 20 GROUP BY a.p",
    }
    STATEMENTS = (
        "UPDATE u SET x = x + 1 WHERE id = 3",
        "UPDATE u SET x = x + 1",
        "UPDATE u SET p = 3 WHERE id = 7",
        "UPDATE u SET p = id WHERE id IN (1, 8)",
        "UPDATE u SET p = NULL WHERE id = 2",
        "UPDATE u SET id = id + 100 WHERE id = 3",
        "UPDATE u SET id = 3, p = 1 WHERE id = 103",
        "UPDATE u SET p = 5, x = 0 WHERE id = 4",
        "DELETE FROM u WHERE id = 6",
        "DELETE FROM u WHERE id IN (2, 3)",
        "INSERT INTO u SELECT MAX(id) + 1, 4, 5 FROM u",
        "INSERT INTO u SELECT MAX(id) + 1, MAX(id) + 1, 5 FROM u",
        "INSERT INTO u SELECT MAX(id) + 1, NULL, 5 FROM u",
        "INSERT INTO u SELECT 1, 1, 1 WHERE true ON CONFLICT (id) DO UPDATE SET p = excluded.p",
        "UPDATE u SET x = x * 2 WHERE p IS NOT NULL",
    )

    def test_every_view_matches_after_every_statement_and_rollback(self) -> None:
        for name, select_sql in self.VIEWS.items():
            conn = new_db(self.SCHEMA, self.SEED)
            MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {select_sql};")
            with self.subTest(view=name):
                self.run_differential(conn, "mv", select_sql, self.STATEMENTS)

    def test_random_self_joins_match_the_live_view_under_random_writes(self) -> None:
        # Grammar: 2 or 3 occurrences of one table joined on a random equality
        # between two of its columns, a group key from a random column of a
        # random occurrence (plain, or `% 3`), COUNT(*) and SUM; DML: insert,
        # update of one column or several, delete, bulk update over a tiny
        # value domain so that rows collide, join to themselves and to each
        # other. Seeds are fixed (seed 35 needs the subsets of occurrences of the OLD
        # row); each failure names its seed.
        cols = ("id", "p", "q", "g")
        for seed in range(40):
            rng = random.Random(seed)
            aliases = "abc"[: rng.choice((2, 3))]
            joins = " ".join(
                f"JOIN u {alias} ON {alias}.{rng.choice(cols)} = {aliases[rng.randrange(i + 1)]}.{rng.choice(cols)}"
                for i, alias in enumerate(aliases[1:])
            )
            key = f"{rng.choice(aliases)}.{rng.choice(cols)}"
            key = f"{key} % 3" if rng.random() < 0.25 else key
            select_sql = f"SELECT {key} AS k, COUNT(*) AS n, SUM({rng.choice(aliases)}.x) AS s FROM u a {joins} GROUP BY {key}"
            conn = new_db(self.SCHEMA_Q)
            conn.executemany(
                "INSERT INTO u VALUES (?, ?, ?, ?, ?)",
                [(i, rng.choice((None, 1, 2, 3, 4)), rng.randrange(1, 5), rng.randrange(1, 5), i) for i in range(1, 7)],
            )
            conn.commit()
            MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {select_sql};")
            for step in range(30):
                column = rng.choice(("id", "p", "q", "g", "x"))
                value = rng.choice((None, 1, 2, 3, 4, 5, 6, 7)) if column != "x" else rng.randrange(0, 9)
                kind = rng.choice(("insert", "update", "update", "delete", "bulk"))
                target = rng.randrange(1, 9)
                if kind == "insert":
                    sql = f"INSERT OR IGNORE INTO u VALUES ({target + 6}, {rng.choice((1, 2, 3))}, {rng.choice((1, 2, 3))}, {rng.choice((1, 2, 3))}, 1)"
                elif kind == "update":
                    sql = f"UPDATE OR IGNORE u SET {column} = {'NULL' if value is None else value} WHERE id = {target}"
                elif kind == "delete":
                    sql = f"DELETE FROM u WHERE id = {target}"
                else:
                    sql = f"UPDATE OR IGNORE u SET {column} = {column} + 1 WHERE {rng.choice(cols)} IS NOT NULL AND id % 2 = {rng.randrange(2)}"
                if column in ("x", "id") and value is None:
                    sql = sql.replace("= NULL", "= 0")
                conn.execute(sql)
                conn.commit()
                self.assert_view_matches(conn, "mv", select_sql, f"seed {seed} step {step}: {sql}; view: {select_sql}")

    def test_a_collation_folded_group_key_keeps_the_unscoped_refresh(self) -> None:
        # A NOCASE key shows an arbitrary member's spelling; the scoped recompute
        # must not change which one the live view shows (found by review).
        conn = new_db("CREATE TABLE t(id INTEGER PRIMARY KEY, g TEXT COLLATE NOCASE, x INT, y INT, v INT) STRICT;")
        select_sql = "SELECT b.g AS g, COUNT(*) AS n, MAX(a.v) AS m FROM t a JOIN t b ON a.x = b.y GROUP BY b.g"
        MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {select_sql};")
        self.run_differential(
            conn, "mv", select_sql, [
                "INSERT INTO t SELECT COALESCE(MAX(id), 0) + 1, 'a', 0, 1, 0 FROM t",
                "INSERT INTO t SELECT COALESCE(MAX(id), 0) + 1, 'A', 1, 1, 0 FROM t",
            ]
        )

    def test_a_key_with_several_storage_classes_keeps_the_unscoped_refresh(self) -> None:
        # Equal values of different storage classes (integer 2, real 2.0, the
        # text '2.0' under `+ 0`) are one group but show one spelling: the first
        # joined row the engine meets. A recompute restricted to some groups' rows
        # meets another one first (found by review: live (2, 4), view (2.0, 4)).
        # Only keys that are a bare INTEGER- or TEXT-affinity column can not hold
        # two spellings of one value, so every other key refreshes the whole store.
        cases = {
            "mixed_storage_expression": ("k", "b.k + 0", [(1, "a", "2.0"), (2, "b", 2)]),
            "mixed_storage_bare_untyped": ("k", "b.k", [(1, "a", 1), (2, "b", 2)]),
            "real_column_signed_zero": ("k REAL", "b.k", [(1, "a", 0.0), (2, "b", -0.0)]),
            "text_vs_integer": ("k", "b.k", [(1, "a", "1"), (2, "b", 1)]),
            "real_affinity_expression": ("k REAL", "b.k + 0", [(1, "a", 2.0), (2, "b", 2.0)]),
        }
        for name, (column, key, rows) in cases.items():
            with self.subTest(case=name):
                conn = new_db(f"CREATE TABLE u(id INTEGER PRIMARY KEY, h TEXT, {column});")
                conn.executemany("INSERT INTO u VALUES (?, ?, ?)", rows)
                conn.commit()
                select_sql = f"SELECT {key} AS k, COUNT(*) AS n FROM u a JOIN u b ON b.h = a.h GROUP BY {key}"
                MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {select_sql};")
                self.run_differential(
                    conn,
                    "mv",
                    select_sql,
                    [
                        "INSERT INTO u SELECT MAX(id) + 1, 'a', 2.0 FROM u",
                        "UPDATE u SET h = 'b' WHERE id = 1",
                        "UPDATE u SET h = 'c' WHERE id = 2",
                        "UPDATE u SET h = 'c' WHERE id = 1",
                        "DELETE FROM u WHERE id = 2",
                    ],
                )

    def test_a_non_strict_integer_key_keeps_the_unscoped_refresh(self) -> None:
        # A non-STRICT INTEGER column keeps the real INT64_MIN as a REAL (it has no
        # lossless integer form there), so it can hold both that real and the equal
        # integer: one group, two spellings (found by review: live shows the real,
        # a scoped recompute the integer). Only a STRICT INTEGER column excludes it.
        low = "-9223372036854775808"
        cases = {
            "int64_min_real_and_integer": (low, low, f"{low}.0"),
            "int64_min_real_first": (f"{low}.0", low, low),
            "signed_zero": ("0", "0.0", "-0.0"),
            "two_pow_63_boundary": ("9223372036854775807", "9223372036854775808.0", "9223372036854775807"),
        }
        for name, values in cases.items():
            with self.subTest(case=name):
                conn = new_db("CREATE TABLE u(id INTEGER PRIMARY KEY, h TEXT, k INTEGER);")
                for row_id, h, value in zip((1, 2, 6), "bab", values):
                    conn.execute(f"INSERT INTO u VALUES ({row_id}, '{h}', {value})")
                conn.commit()
                select_sql = "SELECT b.k AS k, COUNT(*) AS n FROM u a JOIN u b ON b.h = a.h GROUP BY b.k"
                MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {select_sql};")
                self.run_differential(
                    conn,
                    "mv",
                    select_sql,
                    [
                        "UPDATE u SET k = 2 WHERE id = 1",
                        "UPDATE u SET h = 'b' WHERE id = 2",
                        "UPDATE u SET h = 'c' WHERE id = 6",
                        "DELETE FROM u WHERE id = 1",
                    ],
                )

    def test_a_write_touches_only_the_groups_of_the_changed_row(self) -> None:
        # Baseline before the fix, with the recommended index on u(p): every
        # write deleted and re-inserted the whole store (2,001 / 20,001 changes
        # and 38k / 380k steps at N = 1,000 / 10,000). Bounds are independent of N.
        view = "SELECT a.p, SUM(b.x) AS s FROM u a JOIN u b ON b.id = a.p GROUP BY a.p"
        for rows in (1000, 10000):
            with self.subTest(rows=rows):
                conn = new_db(self.SCHEMA + "CREATE INDEX u_p ON u(p);")
                conn.executemany("INSERT INTO u VALUES (?, ?, ?)", [(i, (i * 7) % rows, i) for i in range(rows)])
                conn.commit()
                MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {view};")
                for statement in (
                    "UPDATE u SET x = x + 1 WHERE id = 500",
                    "UPDATE u SET p = 4 WHERE id = 502",
                    "DELETE FROM u WHERE id = 501",
                    f"INSERT INTO u VALUES ({rows + 5}, 3, 7)",
                ):
                    before = conn.total_changes
                    steps = vm_steps(conn, statement)
                    self.assertLessEqual(conn.total_changes - before, 14, statement)
                    self.assertLessEqual(steps, 4000, statement)
                self.assert_view_matches(conn, "mv", view, "after the writes")


class PassedOnOperandCostTests(SqliteCostTestCase):
    """A join on ``COALESCE(t.i, 0) = u.k`` or ``CASE WHEN t.i > 5 THEN t.g ELSE '0' END = u.w`` scans ``t`` for every
    write to ``u`` (no index serves an expression). The operand holds the values of its columns and literals, which the
    conversion of the original (to the affinity of ``u.k``, ``u.w``) does not change, so the scan evaluates it as it is:
    the sixth review measured 114k and 185k steps for an insert into ``u`` at 10,000 rows where master takes 56k and 79k here,
    because the rewrite converted a value that no conversion changes."""

    SCHEMA = (
        "CREATE TABLE t(id INTEGER PRIMARY KEY, i INTEGER, g TEXT, nc TEXT COLLATE NOCASE);"
        "CREATE TABLE u(id INTEGER PRIMARY KEY, k INTEGER, w TEXT);"
    )
    VIEWS = (
        ("SELECT t.nc AS a, COUNT(*) AS b FROM t JOIN u ON COALESCE(t.i, 0) = u.k GROUP BY t.nc", "INSERT INTO u VALUES (1, 7, 'x')", 70000),
        ("SELECT t.nc AS a, COUNT(*) AS c FROM t JOIN u ON CASE WHEN t.i > 5 THEN t.g ELSE '0' END = u.w GROUP BY t.nc",
         "INSERT INTO u VALUES (1, 7, '12')", 100000),
        ("SELECT t.nc AS a, COUNT(*) AS c FROM t JOIN u ON IIF(t.i > 5, t.g, '0') = u.w GROUP BY t.nc", "INSERT INTO u VALUES (1, 7, '12')", 100000),
        ("SELECT t.nc AS a, COUNT(*) AS b FROM t JOIN u ON IFNULL(t.i, 0) = u.k GROUP BY t.nc", "INSERT INTO u VALUES (1, 7, 'x')", 70000),
        ("SELECT t.nc AS a, COUNT(*) AS b FROM t JOIN u ON CASE WHEN t.i > 5 THEN t.i END = u.k GROUP BY t.nc", "INSERT INTO u VALUES (1, 7, 'x')", 100000),
    )

    def test_an_operand_of_columns_and_literals_of_one_class_is_evaluated_as_it_is(self) -> None:
        for view, statement, bound in self.VIEWS:
            with self.subTest(view=view):
                conn = new_db(self.SCHEMA + "CREATE INDEX t_i ON t(i); CREATE INDEX u_k ON u(k);")
                conn.executemany("INSERT INTO t VALUES (?, ?, ?, ?)", [(i, i % 20, str(i % 50), f"a{i % 9}") for i in range(1, 10001)])
                conn.commit()
                MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {view};")
                self.assertLessEqual(vm_steps(conn, statement), bound, statement)
                self.assert_view_matches(conn, "mv", view, f"after {statement}")


class TextKeyProbeCostTests(SqliteCostTestCase):
    """A write to the table of an untyped column ``u.x`` that a view joins to a TEXT column ``t.g`` probes ``t`` by that
    key. The original compares them without a conversion (two columns, neither numeric), the trigger row converts its
    value to TEXT, so the probe is the comparison without the conversion: reading ``t.g`` behind a unary plus (an index
    is not used for it, a scan per write: 30,013 steps at 10,000 rows) or comparing it as it is where the value is not
    a number (``typeof(NEW.x) NOT IN ('integer', 'real')``: 28 steps), measured by the fifth review."""

    SCHEMA = "CREATE TABLE t(id INTEGER PRIMARY KEY, g TEXT, v INTEGER, c TEXT COLLATE NOCASE); CREATE TABLE u(id INTEGER PRIMARY KEY, x, w INTEGER);"
    VIEW = "SELECT t.g, COUNT(*) AS n, COUNT(u.w) AS c FROM t JOIN u ON t.g = u.x GROUP BY t.g"
    KEYS = ("'5'", "5", "5.0", "'abc'", "NULL", "x'35'", "'05'", "-3", "'-3'", "'a3'", "'A3'")

    def test_the_probe_of_an_untyped_key_into_a_text_column_uses_the_index_and_is_exact(self) -> None:
        rows = 10000
        conn = new_db(self.SCHEMA + "CREATE INDEX t_g ON t(g); CREATE INDEX u_x ON u(x);")
        conn.executemany("INSERT INTO t VALUES (?, ?, ?, ?)", [(i, str(i % 2500), i, f"a{i % 2500}") for i in range(rows)])
        conn.commit()
        MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {self.VIEW};")
        for key in self.KEYS:
            statement = f"INSERT INTO u VALUES (NULL, {key}, 1)"
            with self.subTest(statement=statement):
                self.assertLessEqual(vm_steps(conn, statement), 600, statement)
                self.assert_view_matches(conn, "mv", self.VIEW, f"after {statement}")
        self.assertLessEqual(vm_steps(conn, "INSERT INTO u VALUES (NULL, 'A3', 1)"), 600)
        for statement in ("UPDATE u SET x = '7' WHERE id = 1", "UPDATE u SET x = 7 WHERE id = 2", "DELETE FROM u WHERE id = 3"):
            with self.subTest(statement=statement):
                self.assertLessEqual(vm_steps(conn, statement), 600, statement)
                self.assert_view_matches(conn, "mv", self.VIEW, f"after {statement}")

    def test_the_probe_of_the_table_that_a_left_join_keeps_uses_the_index_too(self) -> None:
        """A LEFT JOIN is maintained by the path that probes the preserved table with the join's ON condition: the key is
        probed as in an inner join (the sixth review: 253 steps for an insert into ``u``, 24,255 when that path did not
        know that only the truth of the ON condition counts)."""
        rows = 10000
        for view in (
            "SELECT t.g, COUNT(*) AS n, COUNT(u.w) AS c FROM t LEFT JOIN u ON t.g = u.x GROUP BY t.g",
            "SELECT t.g, COUNT(*) AS n, COUNT(u.w) AS c FROM t LEFT JOIN u ON t.g = u.x AND u.w > 0 GROUP BY t.g",
        ):
            conn = new_db(self.SCHEMA + "CREATE INDEX t_g ON t(g); CREATE INDEX u_x ON u(x);")
            conn.executemany("INSERT INTO t VALUES (?, ?, ?, ?)", [(i, str(i % 2500), i, f"a{i % 2500}") for i in range(rows)])
            conn.commit()
            MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {view};")
            for key in ("'5'", "5", "'abc'", "NULL"):
                statement = f"INSERT INTO u VALUES (NULL, {key}, 1)"
                with self.subTest(view=view, statement=statement):
                    self.assertLessEqual(vm_steps(conn, statement), 2000, statement)
                    self.assert_view_matches(conn, "mv", view, f"after {statement}")

    CONDITIONS = (
        "SELECT t.g, COUNT(*) AS n FROM t JOIN u ON u.x = t.g GROUP BY t.g",
        "SELECT t.g, COUNT(*) AS n FROM t JOIN u ON (t.g = u.x) AND t.v > 3 GROUP BY t.g",
        "SELECT t.g, COUNT(*) AS n FROM t LEFT JOIN u ON t.g = u.x GROUP BY t.g",
        "SELECT t.g, COUNT(*) AS n FROM t JOIN u ON t.g = u.x OR t.v = 2 GROUP BY t.g",
        "SELECT t.g, COUNT(*) AS n FROM t JOIN u ON NOT (t.g = u.x) GROUP BY t.g",
        "SELECT t.g, COUNT(*) AS n FROM t JOIN u ON t.g = u.x AND u.w > 0 WHERE t.v < 9 GROUP BY t.g",
        "SELECT t.g, COUNT(*) AS n FROM t JOIN u ON t.g IS u.x GROUP BY t.g",
        "SELECT t.g, SUM(t.g = u.x) AS n FROM t JOIN u ON t.v = u.w GROUP BY t.g",
        "SELECT t.g, COUNT(*) AS n FROM t JOIN u ON t.c = u.x GROUP BY t.g",
        "SELECT t.g, COUNT(*) AS n FROM t JOIN u ON u.x = t.c AND u.x = 'A3' COLLATE BINARY GROUP BY t.g",
    )

    def test_a_comparison_that_does_not_decide_a_condition_keeps_its_three_valued_result(self) -> None:
        """``NOT (t.g = u.x)`` is NULL for a NULL ``t.g`` and a number for the key: the guard is only for what decides."""
        for view in self.CONDITIONS:
            with self.subTest(view=view):
                conn = new_db(self.SCHEMA + "CREATE INDEX t_g ON t(g); CREATE INDEX u_x ON u(x);")
                conn.executemany("INSERT INTO t VALUES (?, ?, ?, ?)", [(i, str(i % 5) if i % 7 else None, i % 10, f"A{i % 5}") for i in range(40)])
                conn.commit()
                MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {view};")
                for key in self.KEYS + ("'3'", "3"):
                    for statement in (f"INSERT INTO u VALUES (NULL, {key}, {len(key) % 3})", f"UPDATE u SET x = {key} WHERE id = 1", "DELETE FROM u WHERE id = 2"):
                        conn.execute(statement)
                        conn.commit()
                        self.assert_view_matches(conn, "mv", view, f"after {statement}")


class ReaderJoinReadCostTests(SqliteCostTestCase):
    """A join from the base table to the reader view reads the store by its primary key: the store's key column has the
    affinity of the view's column (a BLOB column would not be searched by ``v.k = o.k``, which applies INTEGER affinity
    to it: 114,831 steps at 20,000 rows on master, hunt 2026-12-24, showcase 03-customer_order_stats)."""

    def test_a_join_from_the_base_table_searches_the_store_by_its_key(self) -> None:
        view = "SELECT customer_id, COUNT(*) AS order_count FROM orders GROUP BY customer_id HAVING COUNT(*) >= 2"
        conn = new_db("CREATE TABLE orders(id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL) STRICT;")
        conn.executemany("INSERT INTO orders VALUES (?, ?)", [(i, i % 5000) for i in range(1, 20001)])
        conn.commit()
        MaterializedViewManager(conn).register_view(f"CREATE VIEW stats AS {view};")
        read = "SELECT o.id, v.order_count FROM orders AS o JOIN stats AS v ON v.customer_id = o.customer_id WHERE o.id BETWEEN 500 AND 520"
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + read)]
        self.assertTrue(any("USING PRIMARY KEY (customer_id=?)" in step for step in plan), plan)
        self.assertLessEqual(vm_steps(conn, read), 2000)
        self.assertEqual(typed_rows(conn, read), typed_rows(conn, read.replace("stats AS v", f"({view}) AS v")))


if __name__ == "__main__":
    unittest.main()

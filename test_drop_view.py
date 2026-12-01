#!/usr/bin/env python3
"""Native contract tests for dropping a registered materialized view.

``MaterializedViewManager.drop_view()`` and the ``drop`` CLI command must drop
exactly the objects the matview catalog records for the named view and
nothing else: base tables, their data, user triggers/indexes/views and the
other registered views (their objects, catalog rows and exactness) survive.
Unregistered names, refused drops, dry runs and declined confirmations change
nothing, which each test proves with a before/after snapshot of the engine's
own catalog (sqlite_master, pg_catalog, information_schema) and of the base
tables' rows. Surviving views are compared with their original SELECT run on
the same database (exact multisets, value types included) after
INSERT/UPDATE/DELETE.

SQLite always runs. PostgreSQL runs when POSTGRES_DSN is set (one fresh schema
per test) and MySQL/MariaDB when MYSQL_DSN is set (one fresh database per
test). Each engine runs three tests; every scenario is batched into one
database build to keep the per-engine runtime small.
"""

from __future__ import annotations

import io
import os
import sqlite3
import sys
import tempfile
import unittest
import uuid
import warnings
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from unittest.mock import patch
from urllib.parse import urlparse, urlunparse

from matview import Dialect, DropObject, MaterializedViewManager, UnsafeDropError
from matview.cli import main as cli_main

# One view per maintenance family the drop has to clean up after:
# algebraic delta (store only), DISTINCT/MIN (auxiliary tables), and a join
# (triggers on two base tables).
VIEWS: Dict[str, str] = {
    "v_sum": "SELECT cid, SUM(amt) AS s, COUNT(*) AS n FROM o GROUP BY cid",
    "v_dist": "SELECT cid, COUNT(DISTINCT amt) AS d, MIN(amt) AS mn FROM o GROUP BY cid",
    "v_join": "SELECT o.id, o.amt, cu.name FROM o JOIN cu ON cu.id = o.cid",
}

Snapshot = Tuple[frozenset, Dict[str, List[Tuple[Any, ...]]]]


class _DropContract:
    """Engine-independent scenarios; subclasses provide the engine hooks."""

    dialect: Dialect
    # Limitation codes the scenarios do not exercise (no TRUNCATE).
    accepted: Sequence[str] = ()

    # --- engine hooks -------------------------------------------------
    def _open(self) -> Any:
        raise NotImplementedError

    def _cli_db(self) -> str:
        raise NotImplementedError

    def _create_user_objects(self) -> None:
        raise NotImplementedError

    def _objects(self) -> Set[Tuple[str, str, str]]:
        """Every (kind, name, owning relation) in the test's schema, from the native catalog."""
        raise NotImplementedError

    def _qualified(self, name: str) -> str:
        raise NotImplementedError

    def _create_scratch(self) -> None:
        raise NotImplementedError

    def _drop_scratch(self) -> None:
        raise NotImplementedError

    # --- shared helpers -----------------------------------------------
    def setUp(self) -> None:  # noqa: D401 - unittest hook
        warnings.simplefilter("ignore")
        self._create_scratch()
        self.conn = self._open()
        self.q(
            "CREATE TABLE o (id INTEGER PRIMARY KEY, cid INTEGER, amt INTEGER)",
            "CREATE TABLE cu (id INTEGER PRIMARY KEY, name VARCHAR(20))",
            "CREATE TABLE audit (note VARCHAR(20))",
            "INSERT INTO cu VALUES (1, 'ann'), (2, 'bob'), (3, 'cy')",
            "INSERT INTO o VALUES (1, 1, 5), (2, 1, 7), (3, 2, NULL), (4, 2, 7), (5, 3, -2)",
            "CREATE INDEX user_o_cid ON o (cid)",
            "CREATE VIEW uv AS SELECT id, amt FROM o WHERE amt > 0",
        )
        self._create_user_objects()
        mgr = MaterializedViewManager(self.conn, dialect=self.dialect, accept_limitations=self.accepted)
        for name, select in VIEWS.items():
            mgr.register_view(f"CREATE VIEW {name} AS {select}")
        self.catalog = mgr.get_catalog()
        self.assertEqual(set(self.catalog), set(VIEWS))

    def tearDown(self) -> None:
        try:
            self.conn.close()
        finally:
            self._drop_scratch()

    def q(self, *stmts: str) -> None:
        cur = self.conn.cursor()
        try:
            for stmt in stmts:
                cur.execute(stmt)
        finally:
            cur.close()
        self.conn.commit()

    def rows(self, sql: str) -> List[Tuple[Any, ...]]:
        cur = self.conn.cursor()
        try:
            cur.execute(sql)
            out = [tuple(r) for r in cur.fetchall()]
        finally:
            cur.close()
        self.conn.commit()
        return out

    def snapshot(self) -> Snapshot:
        data = {
            t: sorted(self.rows(f"SELECT * FROM {t}"), key=repr)
            for t in ("o", "cu", "audit", "__matview_catalog")
        }
        return frozenset(self._objects()), data

    def cli(self, *args: str, stdin: Optional[io.StringIO] = None) -> Tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdin", stdin if stdin is not None else io.StringIO("")), redirect_stdout(out), redirect_stderr(err):
            rc = cli_main(["drop", "--db", self._cli_db(), *args])
        return rc, out.getvalue(), err.getvalue()

    def recorded_names(self, view: str) -> Set[str]:
        entry = self.catalog[view]
        names = {view, entry["backing_table"], *entry["aux_tables"], *entry["trigger_names"]}
        names.update(fn.split("(", 1)[0].rsplit(".", 1)[-1] for fn in entry["function_names"])
        return {n.lower() for n in names}

    def assert_exact(self, views: Sequence[str]) -> None:
        """Each view equals its original SELECT on the live tables: exact multiset, value types included."""
        for view in views:
            got = Counter(tuple((type(v).__name__, v) for v in r) for r in self.rows(f"SELECT * FROM {view}"))
            want = Counter(tuple((type(v).__name__, v) for v in r) for r in self.rows(VIEWS[view]))
            self.assertEqual(got, want, f"{view} diverged from its original SELECT")

    def exercise_dml(self) -> None:
        self.q(
            "INSERT INTO o VALUES (6, 1, 9), (7, 4, 3), (8, 2, NULL)",
            "UPDATE o SET amt = amt + 1 WHERE cid = 1",
            "UPDATE o SET cid = 3 WHERE id = 4",
            "DELETE FROM o WHERE id IN (1, 5)",
            "INSERT INTO cu VALUES (4, 'dee')",
            "UPDATE cu SET name = 'bo' WHERE id = 2",
            "DELETE FROM cu WHERE id = 3",
        )

    def assert_dropped_exactly(self, before: Snapshot, after: Snapshot, view: str) -> None:
        """``after`` is ``before`` minus the view's recorded objects (and what they own); nothing else changed."""
        recorded = self.recorded_names(view)
        objs_before, data_before = before
        objs_after, data_after = after
        self.assertLessEqual(objs_after, objs_before, "drop created objects")
        removed = objs_before - objs_after
        for kind, name, owner in removed:
            self.assertTrue(
                name.lower() in recorded or owner.lower() in recorded,
                f"drop removed {kind} {name} (on {owner}), which {view}'s catalog entry does not record",
            )
        names_before = {n.lower() for _, n, _ in objs_before}
        names_after = {n.lower() for _, n, _ in objs_after}
        self.assertEqual(names_after & recorded, set(), f"objects of {view} survived the drop")
        self.assertTrue(recorded & names_before, "the snapshot sees none of the view's objects")
        for t in ("o", "cu", "audit"):
            self.assertEqual(data_after[t], data_before[t], f"base table {t} changed")
        self.assertEqual(
            [r for r in data_before["__matview_catalog"] if r[0] != view],
            data_after["__matview_catalog"],
            "other catalog rows changed",
        )

    # --- scenarios ----------------------------------------------------
    def test_refusals_preview_and_exact_drop(self) -> None:
        s0 = self.snapshot()

        # Unregistered names: a user view, a missing name, case and schema variants.
        for name in ("uv", "nope", "V_DIST", self._qualified("v_dist")):
            rc, _, err = self.cli("--view", name, "--yes")
            self.assertEqual(rc, 1, (name, err))
            self.assertIn("not a registered materialized view", err)
        mgr = MaterializedViewManager(self.conn, dialect=self.dialect)
        for name in ("uv", "V_DIST", self._qualified("v_dist")):
            self.assertFalse(mgr.drop_view(name), name)
            self.assertIsNone(mgr.planned_drop(name), name)
        self.assertEqual(self.snapshot(), s0)
        self.assertEqual(sorted(self.rows("SELECT * FROM uv")), sorted(self.rows("SELECT id, amt FROM o WHERE amt > 0")))

        # Missing catalog (another object prefix): refused, and no catalog is created.
        rc, _, err = self.cli("--view", "v_dist", "--yes", "--object-prefix", "__mv_nocat_")
        self.assertEqual(rc, 2, err)
        self.assertIn("could not be read", err)

        # Without a TTY and without --yes; --yes with --dry-run; declined prompt.
        rc, _, err = self.cli("--view", "v_dist")
        self.assertEqual(rc, 2)
        self.assertIn("pass --yes", err)
        rc, _, err = self.cli("--view", "v_dist", "--yes", "--dry-run")
        self.assertEqual(rc, 2)
        rc, out, _ = self.cli("--view", "v_dist", stdin=_TTY("n\n"))
        self.assertEqual(rc, 0)
        self.assertIn("Cancelled; nothing was changed.", out)

        # Dry run lists every object the drop removes.
        rc, dry_out, _ = self.cli("--view", "v_dist", "--dry-run")
        self.assertEqual(rc, 0)
        planned = mgr.planned_drop("v_dist")
        assert planned is not None
        for obj in planned:
            self.assertIn(f"  {obj.kind}: {obj.name}\n", dry_out)
        self.assertEqual(self.snapshot(), s0)

        # A user view over the materialized view: refused (it would break).
        self.q("CREATE VIEW dep AS SELECT cid, s FROM v_sum")
        s_dep = self.snapshot()
        rc, _, err = self.cli("--view", "v_sum", "--yes")
        self.assertEqual(rc, 2, err)
        self.assertIn("dep", err)
        with self.assertRaises(UnsafeDropError):
            mgr.drop_view("v_sum")
        self.assertEqual(self.snapshot(), s_dep)
        self.q("DROP VIEW dep")

        # Reviewed objects no longer matching: refused.
        with self.assertRaises(UnsafeDropError):
            mgr.drop_view("v_join", expected_objects=[*planned])
        self.assertEqual(self.snapshot(), s0)

        # Interactive confirmation drops exactly v_dist's recorded objects.
        rc, out, err = self.cli("--view", "__matview_v_dist", stdin=_TTY("y\n"))
        self.assertEqual(rc, 0, err)
        self.assertIn("Dropped materialized view 'v_dist'.", out)
        s1 = self.snapshot()
        self.assert_dropped_exactly(s0, s1, "v_dist")
        self.assertEqual(set(MaterializedViewManager(self.conn, dialect=self.dialect).get_catalog()), {"v_sum", "v_join"})

        # Base-table DML still works (no dangling trigger/function), the user
        # trigger still fires, and the surviving views stay exact.
        audit_before = len(self.rows("SELECT * FROM audit"))
        self.exercise_dml()
        self.assertEqual(len(self.rows("SELECT * FROM audit")), audit_before + 3)
        self.assert_exact(["v_sum", "v_join"])

        # --yes drops a second view; the last one is still maintained exactly.
        s2 = self.snapshot()
        rc, _, err = self.cli("--view", "v_join", "--yes")
        self.assertEqual(rc, 0, err)
        self.assert_dropped_exactly(s2, self.snapshot(), "v_join")
        self.exercise_dml_more()
        self.assert_exact(["v_sum"])

    def exercise_dml_more(self) -> None:
        self.q(
            "INSERT INTO o VALUES (9, 2, 4), (10, 4, NULL)",
            "UPDATE o SET amt = NULL WHERE id = 6",
            "DELETE FROM o WHERE cid = 3",
        )

    def test_failure_mid_drop_is_reported_and_recoverable(self) -> None:
        s0 = self.snapshot()
        original_steps = MaterializedViewManager._drop_steps
        boom = DropObject("table", "__mv_drop_missing", "INSERT INTO __mv_drop_no_such_table VALUES (1)")

        def failing_steps(mgr: MaterializedViewManager, resolved: str, entry: Dict[str, Any]) -> List[DropObject]:
            steps = original_steps(mgr, resolved, entry)
            return [*steps[:-2], boom, *steps[-2:]]

        with patch.object(MaterializedViewManager, "_drop_steps", failing_steps):
            rc, _, err = self.cli("--view", "v_dist", "--yes")
        self.assertEqual(rc, 2, err)
        catalog_after = set(MaterializedViewManager(self.conn, dialect=self.dialect).get_catalog())
        self.assertIn("v_dist", catalog_after, "the catalog entry is removed last")
        if self.dialect == Dialect.MYSQL:
            self.assertIn("re-running this command finishes it", err)
        else:
            self.assertIn("nothing was changed", err)
            self.assertEqual(self.snapshot(), s0)
            self.exercise_dml()
            self.assert_exact(list(VIEWS))
        # Re-running finishes (MySQL/MariaDB) or performs (SQLite/PostgreSQL) the drop.
        rc, _, err = self.cli("--view", "v_dist", "--yes")
        self.assertEqual(rc, 0, err)
        after = self.snapshot()
        self.assertEqual(set(MaterializedViewManager(self.conn, dialect=self.dialect).get_catalog()), {"v_sum", "v_join"})
        names_after = {n.lower() for _, n, _ in after[0]}
        self.assertEqual(names_after & self.recorded_names("v_dist"), set())
        self.exercise_dml_more()
        self.assert_exact(["v_sum", "v_join"])


class _TTY(io.StringIO):
    def isatty(self) -> bool:
        return True


class SQLiteDropTest(_DropContract, unittest.TestCase):
    dialect = Dialect.SQLITE

    def _create_scratch(self) -> None:
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)

    def _drop_scratch(self) -> None:
        os.unlink(self.path)

    def _open(self) -> Any:
        return sqlite3.connect(self.path)

    def _cli_db(self) -> str:
        return self.path

    def _qualified(self, name: str) -> str:
        return f"main.{name}"

    def _create_user_objects(self) -> None:
        self.q("CREATE TRIGGER user_audit AFTER INSERT ON o BEGIN INSERT INTO audit VALUES ('ins'); END")

    def _objects(self) -> Set[Tuple[str, str, str]]:
        return {
            (str(t), str(n), str(tbl))
            for t, n, tbl in self.rows("SELECT type, name, tbl_name FROM sqlite_master")
        }

    def test_usage_errors_change_nothing(self) -> None:
        s0 = self.snapshot()
        for argv in (["drop", "--db", self.path], ["drop", "--view", "v_sum", "--yes"]):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                self.assertEqual(cli_main(argv), 2, argv)
            self.assertIn("requires --db and --view", err.getvalue())
        rc, out, err = self.cli("--view", "v_sum", stdin=_TTY("yes\n"))
        self.assertEqual(rc, 0, err)
        self.assertIn("Dropped materialized view 'v_sum'.", out)
        self.assert_dropped_exactly(s0, self.snapshot(), "v_sum")

    def test_missing_database_file_is_not_created(self) -> None:
        missing = self.path + ".missing"
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli_main(["drop", "--db", missing, "--view", "v_sum", "--yes"])
        self.assertEqual(rc, 2)
        self.assertIn("does not exist", err.getvalue())
        self.assertFalse(os.path.exists(missing))


class PostgresDropTest(_DropContract, unittest.TestCase):
    dialect = Dialect.POSTGRES

    def _create_scratch(self) -> None:
        self.dsn = os.environ.get("POSTGRES_DSN")
        if not self.dsn:
            self.skipTest("POSTGRES_DSN is not set; native PostgreSQL test only")
        import psycopg2

        self.schema = "mv_drop_" + uuid.uuid4().hex[:10]
        admin = psycopg2.connect(self.dsn)
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute(f'CREATE SCHEMA "{self.schema}"')
            cur.execute("SELECT version()")
            print(f"[native] {cur.fetchone()[0]}", file=sys.stderr)
        admin.close()

    def _drop_scratch(self) -> None:
        import psycopg2

        admin = psycopg2.connect(self.dsn)
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        admin.close()

    def _open(self) -> Any:
        import psycopg2

        return psycopg2.connect(self.dsn, options=f"-c search_path={self.schema} -c lock_timeout=20s")

    def _cli_db(self) -> str:
        assert self.dsn is not None
        sep = "&" if "?" in self.dsn else "?"
        return f"{self.dsn}{sep}options=-csearch_path%3D{self.schema}%20-clock_timeout%3D20s"

    def _qualified(self, name: str) -> str:
        return f"{self.schema}.{name}"

    def _create_user_objects(self) -> None:
        self.q(
            "CREATE FUNCTION user_audit_fn() RETURNS trigger LANGUAGE plpgsql AS "
            "$$BEGIN INSERT INTO audit VALUES ('ins'); RETURN NULL; END$$",
            "CREATE TRIGGER user_audit AFTER INSERT ON o FOR EACH ROW EXECUTE FUNCTION user_audit_fn()",
        )

    def _objects(self) -> Set[Tuple[str, str, str]]:
        ns = f"'{self.schema}'"
        rels = self.rows(
            "SELECT c.relkind::text, c.relname, COALESCE(t.relname, c.relname) FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "LEFT JOIN pg_index i ON i.indexrelid = c.oid LEFT JOIN pg_class t ON t.oid = i.indrelid "
            f"WHERE n.nspname = {ns}"
        )
        trgs = self.rows(
            "SELECT 'trigger', tg.tgname, c.relname FROM pg_trigger tg JOIN pg_class c ON c.oid = tg.tgrelid "
            f"JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = {ns} AND NOT tg.tgisinternal"
        )
        fns = self.rows(
            "SELECT 'function', p.proname, p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            f"WHERE n.nspname = {ns}"
        )
        # Row types of tables/views, TOAST and sequences follow their relation.
        return {(str(k), str(n), str(o)) for k, n, o in [*rels, *trgs, *fns]}


class MySQLDropTest(_DropContract, unittest.TestCase):
    dialect = Dialect.MYSQL
    accepted = ("MYSQL_NO_TRUNCATE_TRIGGER",)

    def _create_scratch(self) -> None:
        self.dsn = os.environ.get("MYSQL_DSN")
        if not self.dsn:
            self.skipTest("MYSQL_DSN is not set; native MySQL/MariaDB test only")
        self.db = "mv_drop_" + uuid.uuid4().hex[:10]
        admin = self._connect(None)
        with admin.cursor() as cur:
            cur.execute(f"CREATE DATABASE `{self.db}`")
            cur.execute("SELECT VERSION()")
            print(f"[native] MySQL/MariaDB {cur.fetchone()[0]}", file=sys.stderr)
        admin.close()

    def _connect(self, database: Optional[str]) -> Any:
        import pymysql

        assert self.dsn is not None
        p = urlparse(self.dsn)
        return pymysql.connect(
            host=p.hostname or "127.0.0.1",
            port=p.port or 3306,
            user=p.username or "root",
            password=p.password or "",
            database=database,
            autocommit=database is None,
            init_command="SET SESSION lock_wait_timeout = 20",
        )

    def _drop_scratch(self) -> None:
        admin = self._connect(None)
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS `{self.db}`")
        admin.close()

    def _open(self) -> Any:
        return self._connect(self.db)

    def _cli_db(self) -> str:
        assert self.dsn is not None
        return urlunparse(urlparse(self.dsn)._replace(path=f"/{self.db}"))

    def _qualified(self, name: str) -> str:
        return f"{self.db}.{name}"

    def _create_user_objects(self) -> None:
        self.q("CREATE TRIGGER user_audit AFTER INSERT ON o FOR EACH ROW INSERT INTO audit VALUES ('ins')")

    def _objects(self) -> Set[Tuple[str, str, str]]:
        db = f"'{self.db}'"
        return {
            (str(k), str(n), str(o))
            for k, n, o in [
                *self.rows(f"SELECT TABLE_TYPE, TABLE_NAME, TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = {db}"),
                *self.rows(
                    "SELECT 'trigger', TRIGGER_NAME, EVENT_OBJECT_TABLE FROM information_schema.TRIGGERS "
                    f"WHERE TRIGGER_SCHEMA = {db}"
                ),
                *self.rows(
                    "SELECT DISTINCT 'index', INDEX_NAME, TABLE_NAME FROM information_schema.STATISTICS "
                    f"WHERE TABLE_SCHEMA = {db}"
                ),
                *self.rows(
                    "SELECT ROUTINE_TYPE, ROUTINE_NAME, ROUTINE_NAME FROM information_schema.ROUTINES "
                    f"WHERE ROUTINE_SCHEMA = {db}"
                ),
            ]
        }


if __name__ == "__main__":
    unittest.main(verbosity=2)

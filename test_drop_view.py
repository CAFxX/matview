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
import json
import os
import re
import threading
import time
import sqlite3
import sys
import tempfile
import unittest
import uuid
import warnings
from collections import Counter
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from typing import Any, Callable, ContextManager, Dict, Iterator, List, Optional, Sequence, Set, Tuple
from unittest.mock import patch
from urllib.parse import urlparse, urlunparse

from matview import Dialect, DropObject, MaterializedViewManager, UnsafeDropError, view_drop
from matview.cli import main as cli_main
from test_matview_sync import template_sql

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

    def _reader_objects(self) -> List[Tuple[str, List[str], List[str]]]:
        """(label, CREATE statements, DROP statements) of user objects that read v_sum or use its objects."""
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
        rc, _, err = self.cli("--view", "uv", "--yes")
        self.assertEqual(rc, 1, err)
        self.assertIn("not a registered materialized view", err)
        mgr = MaterializedViewManager(self.conn, dialect=self.dialect)
        for name in ("uv", "nope", self._case_variant("v_dist"), self._qualified("v_dist")):
            self.assertFalse(mgr.drop_view(name), name)
            self.assertIsNone(mgr.planned_drop(name), name)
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
        rc, _, err = self.cli("--view", "v_sum", "--yes")
        self.assertEqual(rc, 2, err)
        self.assertIn("dep", err)
        self.q("DROP VIEW dep")

        # Every other kind of user object that reads v_sum or uses its
        # objects: refused (it would break or be dropped with it).
        for label, create, drop in self._reader_objects():
            self.q(*create)
            with self.assertRaises(UnsafeDropError, msg=label):
                mgr.drop_view("v_sum")
            self.conn.rollback()
            if self.dialect != Dialect.MYSQL and label in ("INSTEAD OF trigger on the view", "user trigger using a maintenance function"):
                # An atomic rebuild drops the old generation without the
                # dependency check: it must still never drop a user trigger.
                with self.assertRaises(UnsafeDropError, msg=label):
                    mgr.register_view(f"CREATE VIEW v_sum AS {VIEWS['v_sum']}", force_rebuild=True)
                self.conn.rollback()
            self.q(*drop)

        # An object recorded for two registered views: refused for both.
        join_aux = self.rows("SELECT aux_tables_json FROM __matview_catalog WHERE view_name = 'v_join'")[0][0]
        shared = json.dumps([self.catalog["v_sum"]["backing_table"]])
        self.q(f"UPDATE __matview_catalog SET aux_tables_json = '{shared}' WHERE view_name = 'v_join'")
        rc, _, err = self.cli("--view", "v_sum", "--yes")
        self.assertEqual(rc, 2, err)
        self.assertIn("as well", err)
        with self.assertRaisesRegex(UnsafeDropError, "as well"):
            mgr.drop_view("v_join")
        self.conn.rollback()
        self.q(f"UPDATE __matview_catalog SET aux_tables_json = '{join_aux}' WHERE view_name = 'v_join'")

        # Reviewed objects no longer matching: refused.
        with self.assertRaises(UnsafeDropError):
            mgr.drop_view("v_join", expected_objects=[*planned])
        # Every refusal above changed nothing.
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

    def check_catalog_row_order_is_irrelevant(self, reordered: Callable[[], ContextManager[object]]) -> None:
        """The engine returning the same objects in another order is no change; a real change is.

        ``reordered`` makes the engine's catalog queries return their rows in reverse
        order, as a different query plan may between the preview and the drop.
        """
        mgr = MaterializedViewManager(self.conn, dialect=self.dialect, accept_limitations=self.accepted)
        planned = mgr.planned_drop("v_dist")
        assert planned is not None
        triggers = [step.name for step in planned if step.kind == "trigger"]
        self.assertGreater(len(triggers), 1)
        with reordered():
            self.assertEqual(mgr.planned_drop("v_dist"), planned)
        self.q(f"DROP TRIGGER {triggers[0]}")
        s0 = self.snapshot()
        with reordered(), self.assertRaisesRegex(UnsafeDropError, "changed since they were reviewed"):
            mgr.drop_view("v_dist", expected_objects=planned)
        self.conn.rollback()
        self.assertEqual(self.snapshot(), s0)
        planned = mgr.planned_drop("v_dist")
        with reordered():
            self.assertTrue(mgr.drop_view("v_dist", expected_objects=planned))
        self.assert_dropped_exactly(s0, self.snapshot(), "v_dist")

    def check_custom_prefix_reader(self, reader_sql: str, drop_reader: str) -> None:
        """A user object named with a manager's --object-prefix is still a user object."""
        mgr = MaterializedViewManager(self.conn, dialect=self.dialect, object_prefix="app_", accept_limitations=self.accepted)
        mgr.register_view("CREATE VIEW pv AS SELECT cid, COUNT(*) AS c FROM o GROUP BY cid")
        self.q(reader_sql)
        with self.assertRaises(UnsafeDropError):
            mgr.drop_view("pv")
        self.conn.rollback()
        self.q(drop_reader)
        self.assertTrue(mgr.drop_view("pv"))

    def _quote(self, name: str) -> str:
        return '"' + name.replace('"', '""') + '"'

    def _case_variant(self, name: str) -> str:
        """The name a user would type for a view that differs from ``name`` only in case (never registered)."""
        return name.upper()

    def _user_name(self, name: str) -> str:
        """How a user names the view registered under exactly ``name``."""
        return name

    def _read_name(self, name: str) -> str:
        return name

    def _special_names(self) -> List[str]:
        """Names that differ only by spaces and quoting (and, where the engine is case-sensitive, by case)."""
        return ["sales summary", "sales_summary", "sales-summary", 'sales"summary']

    def test_names_differing_by_case_spaces_and_quoting(self) -> None:
        """Distinct objects are never shared: dropping one of such views leaves the others exact."""
        select = "SELECT cid, SUM(amt) AS s FROM o GROUP BY cid"
        mgr = MaterializedViewManager(self.conn, dialect=self.dialect, accept_limitations=self.accepted)
        names = self._special_names()
        for n in names:
            mgr.register_view(f"CREATE VIEW {self._quote(n)} AS {select}")

        def assert_exact_names(view_names: Sequence[str]) -> None:
            want = Counter(tuple((type(v).__name__, v) for v in r) for r in self.rows(select))
            for n in view_names:
                got = Counter(tuple((type(v).__name__, v) for v in r) for r in self.rows(f"SELECT * FROM {self._quote(self._read_name(n))}"))
                self.assertEqual(got, want, f"{n!r} diverged from its original SELECT")

        assert_exact_names(names)
        remaining = list(names)
        for i, victim in enumerate(names[:3]):
            before = self.snapshot()
            self.assertTrue(mgr.drop_view(self._user_name(victim)), victim)
            remaining.remove(victim)
            self.assertNotIn(victim, mgr.get_catalog())
            self.assertLess(self.snapshot()[0], before[0], f"dropping {victim!r} removed nothing")
            self.q(
                f"INSERT INTO o VALUES ({100 + i}, {1 + i}, {7 + i}), ({200 + i}, 1, NULL)",
                f"UPDATE o SET amt = amt + 1 WHERE id = {2 + i}",
                f"DELETE FROM o WHERE id = {100 + i - 1}",
            )
            assert_exact_names(remaining)
        self.assertTrue(set(remaining) <= set(mgr.get_catalog()))

    def exercise_dml_more(self) -> None:
        self.q(
            "INSERT INTO o VALUES (9, 2, 4), (10, 4, NULL)",
            "UPDATE o SET amt = NULL WHERE id = 6",
            "DELETE FROM o WHERE cid = 3",
        )

    def test_failure_mid_drop_is_reported_and_recoverable(self) -> None:
        s0 = self.snapshot()
        original_plan = MaterializedViewManager._drop_plan
        boom = DropObject("table", "__mv_drop_missing", "INSERT INTO __mv_drop_no_such_table VALUES (1)")

        def failing_plan(mgr: MaterializedViewManager, *args: Any, **kwargs: Any) -> List[DropObject]:
            steps = original_plan(mgr, *args, **kwargs)
            return [*steps[:-2], boom, *steps[-2:]]

        with patch.object(MaterializedViewManager, "_drop_plan", failing_plan):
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


class _PostgresNames:
    """PostgreSQL reads a name a user types: an unquoted one folds to lower case, a quoted one is exact (the
    other engines keep the spelling as typed, so the defaults of ``_DropContract`` apply to them)."""

    def _case_variant(self, name: str) -> str:
        return self._quote(name.upper())  # an unquoted V_DIST is v_dist

    def _user_name(self, name: str) -> str:
        return self._quote(name)  # an unquoted name folds to lower case

    @staticmethod
    def _planned_entry(mgr: MaterializedViewManager, name: str) -> Optional[str]:
        plan = mgr.planned_drop(name)
        return None if plan is None else next(o.name for o in plan if o.kind == "catalog entry")

    def test_unquoted_names_fold_and_quoted_names_are_exact(self) -> None:
        select = "SELECT cid, SUM(amt) AS s FROM o GROUP BY cid"
        mgr = MaterializedViewManager(self.conn, dialect=self.dialect, accept_limitations=self.accepted)
        mgr.register_view(f"CREATE VIEW MixedView AS {select}")  # PostgreSQL folds it to mixedview
        mgr.register_view(f'CREATE VIEW "MixedView" AS {select}')  # a different view
        mgr.register_view(f'CREATE VIEW "ONLY" AS {select}')
        self.assertEqual({"mixedview", "MixedView", "ONLY"} <= set(mgr.get_catalog()), True)
        # The CLI resolves like the API.
        rc, out, err = self.cli("--view", "MIXEDVIEW", "--dry-run")
        self.assertEqual((rc, "'mixedview'" in out), (0, True), err)
        rc, out, err = self.cli("--view", '"MixedView"', "--dry-run")
        self.assertEqual((rc, "'MixedView'" in out), (0, True), err)
        # The confirmed CLI drop removes exactly the view it previewed, whatever its spelling.
        rc, out, err = self.cli("--view", '"MixedView"', "--yes")
        self.assertEqual((rc, "Dropped materialized view 'MixedView'." in out), (0, True), err)
        self.assertEqual({"mixedview", "ONLY"} <= set(mgr.get_catalog()) and "MixedView" not in mgr.get_catalog(), True)
        mgr.register_view(f'CREATE VIEW "MixedView" AS {select}')
        self.assertEqual(self._planned_entry(mgr, "MixedView"), "mixedview")
        self.assertEqual(self._planned_entry(mgr, '"MixedView"'), "MixedView")
        self.assertIsNone(mgr.planned_drop('"mixedVIEW"'))
        self.assertEqual(self._planned_entry(mgr, "ONLY"), "ONLY")  # the catalog spelling, folded name absent
        self.assertIsNone(mgr.planned_drop('"ONLY2"'))
        # Quoted drops exactly its twin; the unquoted name drops the other one.
        self.assertTrue(mgr.drop_view('"MixedView"'))
        self.assertEqual({"mixedview", "ONLY"} <= set(mgr.get_catalog()) and "MixedView" not in mgr.get_catalog(), True)
        mgr.repair_view("MixedView")
        self.assertTrue(mgr.drop_view("MixedView"))
        self.assertNotIn("mixedview", mgr.get_catalog())
        self.assertTrue(mgr.drop_view("ONLY"))
        self.assertFalse(mgr.drop_view("MixedView"))


class _RaceContract:
    """Two independent connections: a drop and a drop + re-registration of the same name serialize."""

    def _session_id(self, conn: Any) -> int:
        raise NotImplementedError

    def _waiting_on_lock(self, observer: Any, session_id: int) -> bool:
        raise NotImplementedError

    def _observer(self) -> Any:
        raise NotImplementedError

    def test_concurrent_drop_and_reregister_serialize(self) -> None:
        t: Any = self
        new_select = "SELECT name, COUNT(*) AS c FROM cu GROUP BY name"
        mgr_a = MaterializedViewManager(t.conn, dialect=t.dialect, accept_limitations=t.accepted)
        conn_b = t._open()
        try:
            b_id = self._session_id(conn_b)
            mgr_b = MaterializedViewManager(conn_b, dialect=t.dialect, accept_limitations=t.accepted)
            paused, go = threading.Event(), threading.Event()
            original = MaterializedViewManager._drop_plan

            def pausing(mgr: MaterializedViewManager, *args: Any, **kwargs: Any) -> List[DropObject]:
                steps = original(mgr, *args, **kwargs)
                if mgr is mgr_a and not paused.is_set():
                    paused.set()
                    go.wait(30)
                return steps

            res: Dict[str, Any] = {}

            def run(key: str, fn: Any) -> None:
                try:
                    res[key] = fn()
                except Exception as exc:  # reported by the assertions below
                    res[key] = exc

            observer = self._observer()
            with patch.object(MaterializedViewManager, "_drop_plan", pausing):
                ta = threading.Thread(target=run, args=("a", lambda: mgr_a.drop_view("v_dist")))
                ta.start()
                t.assertTrue(paused.wait(30), "A never reached its drop plan")
                tb = threading.Thread(
                    target=run,
                    args=("b", lambda: (mgr_b.drop_view("v_dist"), mgr_b.register_view(f"CREATE VIEW v_dist AS {new_select}"))),
                )
                tb.start()
                deadline = time.monotonic() + 20
                while tb.is_alive() and not self._waiting_on_lock(observer, b_id) and time.monotonic() < deadline:
                    time.sleep(0.02)
                blocked = tb.is_alive() and self._waiting_on_lock(observer, b_id)
                go.set()
                ta.join(60)
                tb.join(60)
            observer.close()
            t.assertTrue(blocked, f"B was not serialized behind A's drop: {res}")
            t.assertIs(res.get("a"), True, res)
            t.assertIsInstance(res.get("b"), tuple, res)
            t.assertIs(res["b"][0], False, "A dropped v_dist first, so B had nothing to drop")
            catalog = MaterializedViewManager(t.conn, dialect=t.dialect).get_catalog()
            t.assertEqual(set(catalog), {"v_sum", "v_dist", "v_join"})
            t.q("INSERT INTO cu VALUES (5, 'ann'), (6, 'zed')", "UPDATE cu SET name = 'ann' WHERE id = 2", "DELETE FROM cu WHERE id = 3")
            got = Counter(t.rows("SELECT * FROM v_dist"))
            t.assertEqual(got, Counter(t.rows(new_select)))
            t.exercise_dml()
            t.assert_exact(["v_sum", "v_join"])
        finally:
            conn_b.close()


class SQLiteDropTest(_DropContract, unittest.TestCase):
    dialect = Dialect.SQLITE
    # SUM(amt) over a column of a non-STRICT table may accumulate REAL values,
    # which the default refuses (see test_sum_over_non_strict_column_is_refused_by_default):
    # the drop scenarios opt in to the pre-existing maintenance strategy and
    # still compare exactly.
    accepted = ("FLOAT_REASSOCIATION_ALLOWED",)

    def test_reviewed_plan_ignores_catalog_row_order(self) -> None:
        @contextmanager
        def reordered() -> Iterator[None]:
            self.q("PRAGMA reverse_unordered_selects = ON")
            try:
                yield
            finally:
                self.q("PRAGMA reverse_unordered_selects = OFF")

        self.check_catalog_row_order_is_irrelevant(reordered)

    def test_sum_over_non_strict_column_is_refused_by_default(self) -> None:
        from matview.diagnostics import DiagnosedRefusal

        mgr = MaterializedViewManager(self.conn, dialect=self.dialect)
        for ignore in (False, True):
            with self.assertRaises(DiagnosedRefusal) as refused:
                mgr.register_view(f"CREATE VIEW v_sum_default AS {VIEWS['v_sum']}", ignore_limitations=ignore)
            self.assertEqual(refused.exception.diagnostic.code, "FLOAT_PLAN_DEPENDENT_REFUSED")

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

    def _reader_objects(self) -> List[Tuple[str, List[str], List[str]]]:
        return [
            (
                "base-table trigger reading the view",
                ["CREATE TRIGGER u_reads AFTER UPDATE ON o BEGIN INSERT INTO audit SELECT 'x' FROM v_sum LIMIT 1; END"],
                ["DROP TRIGGER u_reads"],
            ),
            (
                "user trigger named with the generated-object prefix",
                ["CREATE TRIGGER __mv_u_reads AFTER DELETE ON o BEGIN INSERT INTO audit SELECT 'x' FROM v_sum LIMIT 1; END"],
                ["DROP TRIGGER __mv_u_reads"],
            ),
            (
                "INSTEAD OF trigger on the view",
                ["CREATE TRIGGER u_instead INSTEAD OF INSERT ON v_sum BEGIN SELECT 1; END"],
                ["DROP TRIGGER u_instead"],
            ),
            ("view reading it in a subquery", ["CREATE VIEW dep2 AS SELECT (SELECT MAX(s) FROM v_sum) AS m"], ["DROP VIEW dep2"]),
            ("view reading its store", [f"CREATE VIEW dep3 AS SELECT * FROM {self.catalog['v_sum']['backing_table']}"], ["DROP VIEW dep3"]),
        ]

    def test_temp_objects(self) -> None:
        """TEMP objects (visible only on this connection) neither shadow the drop nor escape the dependency check."""
        mgr = MaterializedViewManager(self.conn, dialect=self.dialect)
        self.q("CREATE TEMP VIEW t_reads AS SELECT * FROM v_sum")
        with self.assertRaises(UnsafeDropError) as ctx:
            mgr.drop_view("v_sum")
        self.assertIn("temp.t_reads", str(ctx.exception))
        self.q("DROP VIEW temp.t_reads", "CREATE TEMP TRIGGER t_trg AFTER UPDATE ON main.o BEGIN SELECT COUNT(*) FROM v_sum; END")
        with self.assertRaises(UnsafeDropError):
            mgr.drop_view("v_sum")
        self.q("DROP TRIGGER temp.t_trg")
        # A TEMP view named like the materialized view shadows it for this
        # connection: the drop removes main.v_dist, never the user's TEMP view.
        self.q("CREATE TEMP VIEW v_dist AS SELECT 42 AS answer")
        s0 = self.snapshot()
        self.assertTrue(mgr.drop_view("v_dist"))
        self.assert_dropped_exactly(s0, self.snapshot(), "v_dist")
        self.assertEqual(self.rows("SELECT * FROM temp.v_dist"), [(42,)])
        self.check_custom_prefix_reader("CREATE VIEW app_report AS SELECT * FROM pv", "DROP VIEW app_report")
        self.exercise_dml()
        self.assert_exact(["v_sum", "v_join"])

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


class PostgresDropTest(_PostgresNames, _RaceContract, _DropContract, unittest.TestCase):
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
            for schema in (self.schema, f"{self.schema}_u", f"{self.schema}_o", f"{self.schema}_t"):
                cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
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

    def _special_names(self) -> List[str]:
        # Quoted names keep their case ("SalesSummary" is not salessummary), so every one is a distinct view.
        return ["sales summary", "Sales Summary", "sales_summary", "SalesSummary", "sales-summary", 'sales"summary']

    def _session_id(self, conn: Any) -> int:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            pid = int(cur.fetchone()[0])
        conn.commit()
        return pid

    def _observer(self) -> Any:
        import psycopg2

        obs = psycopg2.connect(self.dsn)
        obs.autocommit = True
        return obs

    def _waiting_on_lock(self, observer: Any, session_id: int) -> bool:
        with observer.cursor() as cur:
            cur.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", (session_id,))
            row = cur.fetchone()
        return bool(row) and row[0] == "Lock"

    def _reader_objects(self) -> List[Tuple[str, List[str], List[str]]]:
        fn = next(f for f in self.catalog["v_sum"]["function_names"] if "(" not in f)
        other = f"{self.schema}_o"
        return [
            ("view in another schema", [f'CREATE SCHEMA "{other}"', f'CREATE VIEW "{other}".uv2 AS SELECT * FROM "{self.schema}".v_sum'], [f'DROP SCHEMA "{other}" CASCADE']),
            ("materialized view", ["CREATE MATERIALIZED VIEW u_mv AS SELECT * FROM v_sum"], ["DROP MATERIALIZED VIEW u_mv"]),
            # Functions in another schema that pin a search_path without this
            # schema yet reach v_sum at run time: each must refuse the drop.
            *[
                (
                    f"other-schema function re-resolving v_sum ({how})",
                    [f'CREATE SCHEMA "{other}"', f'CREATE FUNCTION "{other}".evade() RETURNS bigint LANGUAGE plpgsql {pin} AS $$DECLARE n bigint; BEGIN {body} RETURN n; END$$'],
                    [f'DROP SCHEMA "{other}" CASCADE'],
                )
                for how, pin, body in (
                    ("SET LOCAL", f'SET search_path = "{other}"', f'SET LOCAL search_path = "{self.schema}"; SELECT count(*) INTO n FROM v_sum;'),
                    ("set_config", f'SET search_path = "{other}"', f"PERFORM set_config('search_path', '{self.schema}', true); SELECT count(*) INTO n FROM v_sum;"),
                    ("EXECUTE literal", f'SET search_path = "{other}"', f"PERFORM set_config('search_path', '{self.schema}', true); EXECUTE 'SELECT count(*) FROM v_sum' INTO n;"),
                    ("empty pinned search_path", "SET search_path = ''", f"PERFORM set_config('search_path', '{self.schema}', true); SELECT count(*) INTO n FROM v_sum;"),
                )
            ],
            (
                "user function named with the generated-object prefix",
                ["CREATE FUNCTION __mv_u_fn() RETURNS bigint LANGUAGE plpgsql AS $$BEGIN RETURN (SELECT count(*) FROM v_sum); END$$"],
                ["DROP FUNCTION __mv_u_fn()"],
            ),
            ("rule on another table", ["CREATE TABLE r_t (x int)", "CREATE RULE u_rule AS ON INSERT TO r_t DO ALSO SELECT * FROM v_sum"], ["DROP TABLE r_t"]),
            ("SQL-standard function body", ["CREATE FUNCTION u_sql() RETURNS bigint LANGUAGE sql BEGIN ATOMIC SELECT count(*) FROM v_sum; END"], ["DROP FUNCTION u_sql()"]),
            (
                "PL/pgSQL trigger function reading the view",
                [
                    "CREATE FUNCTION u_reads_fn() RETURNS trigger LANGUAGE plpgsql AS "
                    "$$BEGIN INSERT INTO audit SELECT 'x' FROM v_sum LIMIT 1; RETURN NULL; END$$",
                    "CREATE TRIGGER u_reads AFTER UPDATE ON o FOR EACH ROW EXECUTE FUNCTION u_reads_fn()",
                ],
                ["DROP TRIGGER u_reads ON o", "DROP FUNCTION u_reads_fn()"],
            ),
            (
                "PL/pgSQL dynamic SQL naming the store",
                [
                    "CREATE FUNCTION u_dyn() RETURNS bigint LANGUAGE plpgsql AS "
                    f"$$DECLARE n bigint; BEGIN EXECUTE 'SELECT count(*) FROM {self.catalog['v_sum']['backing_table']}' INTO n; RETURN n; END$$"
                ],
                ["DROP FUNCTION u_dyn()"],
            ),
            (
                "INSTEAD OF trigger on the view",
                [
                    "CREATE FUNCTION u_noop() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN RETURN NULL; END$$",
                    "CREATE TRIGGER u_instead INSTEAD OF INSERT ON v_sum FOR EACH ROW EXECUTE FUNCTION u_noop()",
                ],
                ["DROP TRIGGER u_instead ON v_sum", "DROP FUNCTION u_noop()"],
            ),
            (
                "user trigger using a maintenance function",
                [f"CREATE TRIGGER u_uses AFTER INSERT ON audit FOR EACH STATEMENT EXECUTE FUNCTION {fn}()"],
                ["DROP TRIGGER u_uses ON audit"],
            ),
        ]

    def test_search_path_shadowing_and_server_refusal(self) -> None:
        # A dependency the pre-check misses is refused by the server; the
        # rolled-back drop is reported as UnsafeDropError.
        self.q("CREATE VIEW dep AS SELECT * FROM v_sum")
        s_dep = self.snapshot()
        with patch.object(view_drop, "dependents_postgres", lambda *a, **k: []):
            with self.assertRaises(UnsafeDropError) as ctx:
                MaterializedViewManager(self.conn, dialect=self.dialect).drop_view("v_sum")
        self.assertIn("depend", str(ctx.exception))
        self.conn.rollback()
        self.assertEqual(self.snapshot(), s_dep)
        self.q("DROP VIEW dep")

        # Same-named user objects in a schema ahead of the registered one on
        # search_path are never touched; the registered objects are dropped.
        import psycopg2

        user_schema = f"{self.schema}_u"
        store = self.catalog["v_dist"]["backing_table"]
        self.q(
            f'CREATE SCHEMA "{user_schema}"',
            f'CREATE VIEW "{user_schema}".v_dist AS SELECT 1 AS user_view',
            f'CREATE TABLE "{user_schema}"."{store}" (precious int)',
            f'INSERT INTO "{user_schema}"."{store}" VALUES (7)',
        )
        s0 = self.snapshot()
        shadowed = psycopg2.connect(self.dsn, options=f"-c search_path={user_schema},{self.schema} -c lock_timeout=20s")
        try:
            mgr = MaterializedViewManager(shadowed, dialect=self.dialect, skip_ensure_catalog=True)
            planned = mgr.planned_drop("v_dist")
            assert planned is not None
            for step in planned[:-1]:
                self.assertIn(f'"{self.schema}"', step.sql, step)
            self.assertTrue(mgr.drop_view("v_dist", expected_objects=planned))
        finally:
            shadowed.close()
        self.assert_dropped_exactly(s0, self.snapshot(), "v_dist")
        self.assertEqual(self.rows(f'SELECT * FROM "{user_schema}".v_dist'), [(1,)])
        self.assertEqual(self.rows(f'SELECT * FROM "{user_schema}"."{store}"'), [(7,)])

        # Schema per tenant: another schema's own registered v_sum (its
        # functions pin their search_path) neither blocks this drop nor is
        # touched by it.
        tenant = f"{self.schema}_t"
        self.q(f'CREATE SCHEMA "{tenant}"')
        tconn = psycopg2.connect(self.dsn, options=f"-c search_path={tenant} -c lock_timeout=20s")
        try:
            tcur = tconn.cursor()
            tcur.execute("CREATE TABLE o (id INTEGER PRIMARY KEY, cid INTEGER, amt INTEGER)")
            tcur.execute("INSERT INTO o VALUES (1, 1, 5), (2, 2, 6)")
            tconn.commit()
            MaterializedViewManager(tconn, dialect=self.dialect).register_view(f"CREATE VIEW v_sum AS {VIEWS['v_sum']}")
            s1 = self.snapshot()
            self.assertTrue(MaterializedViewManager(self.conn, dialect=self.dialect).drop_view("v_sum"))
            self.assert_dropped_exactly(s1, self.snapshot(), "v_sum")
            tcur.execute("INSERT INTO o VALUES (3, 1, 7)")
            tcur.execute("UPDATE o SET amt = 1 WHERE id = 2")
            tconn.commit()
            tcur.execute("SELECT * FROM v_sum")
            got = Counter(tcur.fetchall())
            tcur.execute(VIEWS["v_sum"])
            self.assertEqual(got, Counter(tcur.fetchall()))
            tconn.commit()
        finally:
            tconn.close()
        self.check_custom_prefix_reader(
            "CREATE FUNCTION app_report() RETURNS bigint LANGUAGE plpgsql AS $$BEGIN RETURN (SELECT count(*) FROM pv); END$$",
            "DROP FUNCTION app_report()",
        )
        self.exercise_dml()
        self.assert_exact(["v_join"])

    def test_drop_view_in_dotted_schema(self) -> None:
        """PostgreSQL: drop_view() succeeds in a schema whose name contains a dot
        (including dotted view names, cross-schema matview catalogs in another
        dotted schema, and user-function dependent refusal)."""
        s_ab = f"{self.schema}.a.b"
        s_cd = f"{self.schema}.c.d"
        import psycopg2

        q_ab = f'"{s_ab}"'
        q_cd = f'"{s_cd}"'
        conn = psycopg2.connect(self.dsn)
        try:
            with conn.cursor() as cur:
                cur.execute(f"DROP SCHEMA IF EXISTS {q_ab} CASCADE")
                cur.execute(f"DROP SCHEMA IF EXISTS {q_cd} CASCADE")
                cur.execute(f"CREATE SCHEMA {q_ab}")
                cur.execute(f"CREATE SCHEMA {q_cd}")
                cur.execute(f"CREATE TABLE {q_ab}.t (id INT PRIMARY KEY, v INT NOT NULL)")
                cur.execute(f"INSERT INTO {q_ab}.t VALUES (1, 10)")
                cur.execute(f"CREATE TABLE {q_cd}.t (id INT PRIMARY KEY, v INT NOT NULL)")
                cur.execute(f"INSERT INTO {q_cd}.t VALUES (1, 20)")
                cur.execute(f"SET search_path TO {q_cd}")
            conn.commit()
            mgr_cd = MaterializedViewManager(conn, dialect=self.dialect)
            mgr_cd.register_view("CREATE VIEW v AS SELECT id, v FROM t")

            with conn.cursor() as cur:
                cur.execute(f"SET search_path TO {q_ab}")
            conn.commit()
            mgr_ab = MaterializedViewManager(conn, dialect=self.dialect)
            mgr_ab.register_view("CREATE VIEW v AS SELECT id, v FROM t")
            mgr_ab.register_view('CREATE VIEW "my.v" AS SELECT id, v FROM t')

            with conn.cursor() as cur:
                cur.execute(
                    f"CREATE FUNCTION {q_ab}.user_reads_v() RETURNS BIGINT LANGUAGE SQL "
                    f"AS $$ SELECT COUNT(*) FROM {q_ab}.v $$"
                )
            conn.commit()
            with self.assertRaises(UnsafeDropError):
                mgr_ab.drop_view("v")
            with conn.cursor() as cur:
                cur.execute(f"DROP FUNCTION {q_ab}.user_reads_v()")
            conn.commit()

            plan_v = mgr_ab.planned_drop("v")
            self.assertTrue(any(step.kind == "function" and f'{q_ab}.' in step.sql for step in plan_v))

            self.assertTrue(mgr_ab.drop_view("v"))
            self.assertTrue(mgr_ab.drop_view("my.v"))
            self.assertFalse(mgr_ab.drop_view("v"))
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT p.proname FROM pg_catalog.pg_proc p "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
                    "WHERE n.nspname = %s",
                    (s_ab,),
                )
                self.assertEqual(cur.fetchall(), [])
                cur.execute(f"SELECT id, v FROM {q_ab}.t")
                self.assertEqual(cur.fetchall(), [(1, 10)])
                cur.execute(f"SELECT id, v FROM {q_cd}.v")
                self.assertEqual(cur.fetchall(), [(1, 20)])
            conn.commit()
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute(f"DROP SCHEMA IF EXISTS {q_ab} CASCADE")
                cur.execute(f"DROP SCHEMA IF EXISTS {q_cd} CASCADE")
            conn.commit()
            conn.close()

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


class MySQLDropTest(_RaceContract, _DropContract, unittest.TestCase):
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
            for db in (self.db, f"{self.db}_o", f"{self.db}_h", f"{self.db}_t"):
                cur.execute(f"DROP DATABASE IF EXISTS `{db}`")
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

    def _quote(self, name: str) -> str:
        return "`" + name.replace("`", "``") + "`"

    def _session_id(self, conn: Any) -> int:
        with conn.cursor() as cur:
            cur.execute("SELECT CONNECTION_ID()")
            cid = int(cur.fetchone()[0])
        conn.commit()
        return cid

    def _observer(self) -> Any:
        return self._connect(None)

    def _waiting_on_lock(self, observer: Any, session_id: int) -> bool:
        with observer.cursor() as cur:
            cur.execute("SELECT STATE FROM information_schema.PROCESSLIST WHERE ID = %s", (session_id,))
            row = cur.fetchone()
        return bool(row) and row[0] == "User lock"

    def _reader_objects(self) -> List[Tuple[str, List[str], List[str]]]:
        return [
            ("stored function", ["CREATE FUNCTION u_f() RETURNS INT READS SQL DATA RETURN (SELECT COUNT(*) FROM v_sum)"], ["DROP FUNCTION u_f"]),
            (
                "user function named with the generated-object prefix",
                ["CREATE FUNCTION __mv_u_f() RETURNS INT READS SQL DATA RETURN (SELECT COUNT(*) FROM v_sum)"],
                ["DROP FUNCTION __mv_u_f"],
            ),
            ("stored procedure", [f"CREATE PROCEDURE u_p() SELECT * FROM {self.catalog['v_sum']['backing_table']}"], ["DROP PROCEDURE u_p"]),
            (
                "base-table trigger reading the view",
                ["CREATE TRIGGER u_reads AFTER UPDATE ON o FOR EACH ROW INSERT INTO audit SELECT 'x' FROM v_sum LIMIT 1"],
                ["DROP TRIGGER u_reads"],
            ),
            ("view in another database", [f"CREATE DATABASE `{self.db}_o`", f"CREATE VIEW `{self.db}_o`.uv2 AS SELECT * FROM `{self.db}`.v_sum"], [f"DROP DATABASE `{self.db}_o`"]),
        ]

    def test_reviewed_plan_ignores_catalog_row_order(self) -> None:
        # information_schema.TRIGGERS has no inherent order: MySQL changes it with
        # the join order its optimizer picks, which follows how many triggers the
        # whole server holds.
        from pymysql.cursors import Cursor

        fetchall = Cursor.fetchall

        def reordered() -> ContextManager[object]:
            return patch.object(Cursor, "fetchall", lambda cur: list(fetchall(cur))[::-1])

        self.check_catalog_row_order_is_irrelevant(reordered)

    def test_case_variants_and_hidden_definitions(self) -> None:
        mgr = MaterializedViewManager(self.conn, dialect=self.dialect, accept_limitations=self.accepted)
        if self.rows("SELECT @@lower_case_table_names")[0][0] == 0:
            # Case-sensitive names: `V_SUM` is a different view, and it reads v_sum.
            self.q("CREATE VIEW `V_SUM` AS SELECT * FROM v_sum")
            with self.assertRaises(UnsafeDropError) as ctx:
                mgr.drop_view("v_sum")
            self.assertIn("V_SUM", str(ctx.exception))
            self.q("DROP VIEW `V_SUM`")
        # A view whose definition this user may not see: the check fails closed.
        user = "mvdrop" + uuid.uuid4().hex[:8]
        hidden = f"{self.db}_h"
        admin = self._connect(None)
        try:
            with admin.cursor() as cur:
                cur.execute(f"CREATE DATABASE `{hidden}`")
                cur.execute(f"CREATE USER '{user}'@'%' IDENTIFIED BY 'pw'")
                cur.execute(f"GRANT ALL ON `{self.db}`.* TO '{user}'@'%'")
                cur.execute(f"GRANT SELECT ON `{hidden}`.* TO '{user}'@'%'")
                cur.execute(f"CREATE SQL SECURITY INVOKER VIEW `{hidden}`.hv AS SELECT * FROM `{self.db}`.v_sum")
            import pymysql

            assert self.dsn is not None
            p = urlparse(self.dsn)
            limited = pymysql.connect(host=p.hostname or "127.0.0.1", port=p.port or 3306, user=user, password="pw", database=self.db)
            try:
                s0 = self.snapshot()
                with self.assertRaises(UnsafeDropError) as ctx:
                    MaterializedViewManager(limited, dialect=self.dialect, skip_ensure_catalog=True).drop_view("v_dist")
                self.assertIn("hidden", str(ctx.exception))
                self.assertEqual(self.snapshot(), s0)
            finally:
                limited.close()
        finally:
            with admin.cursor() as cur:
                cur.execute(f"DROP USER IF EXISTS '{user}'@'%'")
                cur.execute(f"DROP DATABASE IF EXISTS `{hidden}`")
            admin.close()

        # Database per tenant: another database's own registered v_sum (its
        # triggers name its store unqualified) neither blocks this drop nor is
        # touched by it.
        tenant = f"{self.db}_t"
        with self._connect(None).cursor() as cur:
            cur.execute(f"CREATE DATABASE `{tenant}`")
        tconn = self._connect(tenant)
        try:
            tcur = tconn.cursor()
            tcur.execute("CREATE TABLE o (id INTEGER PRIMARY KEY, cid INTEGER, amt INTEGER)")
            tcur.execute("INSERT INTO o VALUES (1, 1, 5), (2, 2, 6)")
            tconn.commit()
            MaterializedViewManager(tconn, dialect=self.dialect, accept_limitations=self.accepted).register_view(
                f"CREATE VIEW v_sum AS {VIEWS['v_sum']}"
            )
            s1 = self.snapshot()
            self.assertTrue(mgr.drop_view("v_sum"))
            self.assert_dropped_exactly(s1, self.snapshot(), "v_sum")
            tcur.execute("INSERT INTO o VALUES (3, 1, 7)")
            tcur.execute("UPDATE o SET amt = 1 WHERE id = 2")
            tconn.commit()
            tcur.execute("SELECT * FROM v_sum")
            got = Counter(tcur.fetchall())
            tcur.execute(VIEWS["v_sum"])
            self.assertEqual(got, Counter(tcur.fetchall()))
            tconn.commit()
        finally:
            tconn.close()
        self.check_custom_prefix_reader("CREATE VIEW app_report AS SELECT * FROM pv", "DROP VIEW app_report")
        self.exercise_dml()
        self.assert_exact(["v_join"])

    def test_backtick_tables_escaped_strings_sql_modes_and_trigger_privilege(self) -> None:
        """MySQL/MariaDB drop_view() analyzes SHOW CREATE TRIGGER under the trigger's
        sql_mode, handles backtick-containing table names and escaped string literals,
        and refuses when the caller lacks global visibility privileges."""
        import pymysql

        assert self.dsn is not None
        p = urlparse(self.dsn)
        other_db = f"{self.db}_bt"
        user = f"{self.db[:20]}_notrg"
        cur = self.conn.cursor()
        self.conn.commit()
        cur.execute(f"CREATE DATABASE `{other_db}`")
        try:
            # 1. A trigger in another database referencing a table with a backtick in its name
            #    must NOT block drop_view() of an unrelated view in self.db.
            cur.execute(f"CREATE TABLE `{other_db}`.`src_bt` (id INT PRIMARY KEY)")
            cur.execute(f"CREATE TABLE `{other_db}`.`a``b` (id INT PRIMARY KEY)")
            cur.execute(
                f"CREATE TRIGGER `{other_db}`.`trg_bt_other` AFTER INSERT ON `{other_db}`.`src_bt` "
                f"FOR EACH ROW BEGIN INSERT IGNORE INTO `{other_db}`.`a``b` VALUES (NEW.id); END"
            )
            self.conn.commit()
            mgr = MaterializedViewManager(self.conn, dialect=self.dialect, ignore_limitations=True)
            mgr.register_view("CREATE VIEW v_bt_ok AS SELECT cid, SUM(amt) AS s FROM o GROUP BY cid")
            self.assertTrue(mgr.drop_view("v_bt_ok"))

            # 2. A trigger, procedure, and event in self.db whose body names a backtick-containing
            #    table BEFORE AND AFTER the MV must still block drop_view() even when
            #    information_schema garbles doubled backticks.
            mgr.register_view("CREATE VIEW v_bt_dep AS SELECT cid, SUM(amt) AS s FROM o GROUP BY cid")
            cur.execute("CREATE TABLE `x``y` (id INT PRIMARY KEY)")
            cur.execute("CREATE TABLE `bt_src` (id INT PRIMARY KEY)")
            cur.execute(
                "CREATE TRIGGER `trg_bt_dep` AFTER INSERT ON `bt_src` FOR EACH ROW "
                "BEGIN SET @n = (SELECT COUNT(*) FROM `x``y` AS a JOIN v_bt_dep AS b JOIN `x``y` AS c); END"
            )
            self.conn.commit()
            with self.assertRaises(UnsafeDropError):
                mgr.drop_view("v_bt_dep")
            cur.execute("DROP TRIGGER `trg_bt_dep`")
            self.conn.commit()

            cur.execute(
                "CREATE PROCEDURE `proc_bt_dep`() "
                "BEGIN SET @n = (SELECT COUNT(*) FROM `x``y` AS a JOIN v_bt_dep AS b JOIN `x``y` AS c); END"
            )
            self.conn.commit()
            with self.assertRaises(UnsafeDropError):
                mgr.drop_view("v_bt_dep")
            cur.execute("DROP PROCEDURE `proc_bt_dep`")
            self.conn.commit()

            cur.execute(
                "CREATE EVENT `evt_bt_dep` ON SCHEDULE EVERY 1 DAY DISABLE DO "
                "SET @n = (SELECT COUNT(*) FROM `x``y` AS a JOIN v_bt_dep AS b JOIN `x``y` AS c)"
            )
            self.conn.commit()
            with self.assertRaises(UnsafeDropError):
                mgr.drop_view("v_bt_dep")
            cur.execute("DROP EVENT `evt_bt_dep`")
            self.conn.commit()

            # 3. A trigger with an escaped quote string literal ("\"") before v_bt_dep must block drop_view().
            cur.execute(
                'CREATE TRIGGER `trg_esc_str` AFTER INSERT ON `bt_src` FOR EACH ROW '
                'BEGIN SET @s = "\\"" ; SET @n = (SELECT COUNT(*) FROM v_bt_dep); END'
            )
            self.conn.commit()
            with self.assertRaises(UnsafeDropError):
                mgr.drop_view("v_bt_dep")
            cur.execute("DROP TRIGGER `trg_esc_str`")
            self.conn.commit()

            # 4. A trigger and procedure created under ANSI_QUOTES referencing "v_bt_dep" and
            #    doubled double-quote table "x""y" must block drop_view() via SHOW CREATE
            #    tokenized under the object's stored sql_mode (not default mode "").
            cur.execute("SELECT @@sql_mode")
            orig_mode = str(cur.fetchone()[0] or "")
            try:
                cur.execute("SET sql_mode = CONCAT_WS(',', NULLIF(@@sql_mode, ''), 'ANSI_QUOTES')")
                cur.execute('CREATE TABLE "x""y" (id INT PRIMARY KEY)')
                cur.execute(
                    'CREATE TRIGGER "trg_ansi_dep" AFTER INSERT ON "bt_src" FOR EACH ROW '
                    'BEGIN SET @n = (SELECT COUNT(*) FROM "x""y" AS a JOIN "v_bt_dep" AS b JOIN "x""y" AS c); END'
                )
                self.conn.commit()
            finally:
                cur.execute("SET sql_mode = %s", (orig_mode,))
            with self.assertRaises(UnsafeDropError):
                mgr.drop_view("v_bt_dep")
            cur.execute("DROP TRIGGER `trg_ansi_dep`")
            self.conn.commit()

            try:
                cur.execute("SET sql_mode = CONCAT_WS(',', NULLIF(@@sql_mode, ''), 'ANSI_QUOTES')")
                cur.execute(
                    'CREATE PROCEDURE "proc_ansi_dep"() '
                    'BEGIN SET @n = (SELECT COUNT(*) FROM "x""y" AS a JOIN "v_bt_dep" AS b JOIN "x""y" AS c); END'
                )
                self.conn.commit()
            finally:
                cur.execute("SET sql_mode = %s", (orig_mode,))
            with self.assertRaises(UnsafeDropError):
                mgr.drop_view("v_bt_dep")
            cur.execute("DROP PROCEDURE `proc_ansi_dep`")
            self.conn.commit()

            # 4b. A user view created in default mode with quote/backslash literals must still
            #     block drop_view() when the dropping session runs under NO_BACKSLASH_ESCAPES
            #     or ANSI_QUOTES,NO_BACKSLASH_ESCAPES (VIEW_DEFINITION is always stored in default mode).
            cur.execute(
                "CREATE VIEW `vdep_esc` AS "
                "SELECT '''\"' AS c0, (SELECT COUNT(*) FROM v_bt_dep) AS c1, '`\"' AS c2, '''\"' AS c3"
            )
            self.conn.commit()
            for drop_mode in ("NO_BACKSLASH_ESCAPES", "ANSI_QUOTES,NO_BACKSLASH_ESCAPES"):
                mconn = pymysql.connect(
                    host=p.hostname or "127.0.0.1",
                    port=p.port or 3306,
                    user=p.username or "root",
                    password=p.password or "",
                    database=self.db,
                )
                try:
                    with mconn.cursor() as mcur:
                        mcur.execute("SET SESSION sql_mode = %s", (drop_mode,))
                    mconn.commit()
                    mmgr = MaterializedViewManager(mconn, dialect=Dialect.MYSQL, ignore_limitations=True)
                    with self.assertRaises(UnsafeDropError, msg=drop_mode):
                        mmgr.drop_view("v_bt_dep")
                finally:
                    mconn.close()
            # vdep_esc must remain valid and queryable.
            cur.execute("SELECT c1 FROM `vdep_esc`")
            self.assertEqual(len(cur.fetchall()), 1)
            cur.execute("DROP VIEW `vdep_esc`")
            self.conn.commit()

            # 5. A user without global TRIGGER privilege cannot see triggers in other databases -> refused.
            cur.execute(f"DROP USER IF EXISTS '{user}'@'%'")
            cur.execute(f"CREATE USER '{user}'@'%' IDENTIFIED BY 'pw'")
            cur.execute(f"GRANT ALL PRIVILEGES ON `{self.db}`.* TO '{user}'@'%'")
            cur.execute(f"GRANT SHOW VIEW, EVENT, SELECT ON *.* TO '{user}'@'%'")
            self.conn.commit()
            uconn = pymysql.connect(
                host=p.hostname or "127.0.0.1", port=p.port or 3306, user=user, password="pw", database=self.db
            )
            try:
                umgr = MaterializedViewManager(uconn, dialect=Dialect.MYSQL, ignore_limitations=True)
                with self.assertRaises(UnsafeDropError) as ctx:
                    umgr.drop_view("v_bt_dep")
                self.assertIn("TRIGGER", str(ctx.exception))
            finally:
                uconn.close()

            # Clean drop once all user triggers are removed.
            self.assertTrue(mgr.drop_view("v_bt_dep"))
        finally:
            cur.execute(f"DROP USER IF EXISTS '{user}'@'%'")
            cur.execute(f"DROP DATABASE IF EXISTS `{other_db}`")
            self.conn.commit()

    def test_partial_revoke_refuses_the_drop(self) -> None:
        import pymysql

        assert self.dsn is not None
        p = urlparse(self.dsn)

        def connect(user: str, password: str, database: Optional[str] = None) -> Any:
            return pymysql.connect(
                host=p.hostname, port=p.port or 3306, user=user, password=password,
                database=database, autocommit=True,
            )

        root = connect(p.username or "root", p.password or "")
        cur = root.cursor()
        cur.execute("SHOW VARIABLES LIKE 'partial_revokes'")
        row = cur.fetchone()
        if row is None:  # MariaDB has no partial revokes
            root.close()
            self.skipTest("the server has no partial_revokes")
        db, other, user = f"{self.db}_pr", f"{self.db}_pro", f"{self.db[:20]}_pr"

        def cleanup() -> None:
            cur.execute(f"DROP DATABASE IF EXISTS {db}")
            cur.execute(f"DROP DATABASE IF EXISTS {other}")
            cur.execute(f"DROP USER IF EXISTS {user}")

        cleanup()
        try:
            cur.execute("SET GLOBAL partial_revokes = ON")
            cur.execute(f"CREATE DATABASE {db}")
            cur.execute(f"CREATE DATABASE {other}")
            cur.execute(f"CREATE TABLE {db}.o (id INT PRIMARY KEY, cid INT, amt INT)")
            cur.execute(f"CREATE TABLE {other}.src (id INT PRIMARY KEY)")
            cur.execute(f"CREATE USER {user} IDENTIFIED BY 'pw'")
            cur.execute(f"GRANT ALL ON *.* TO {user}")
            conn = connect(user, "pw", db)
            try:
                mgr = MaterializedViewManager(conn, dialect=Dialect.MYSQL, ignore_limitations=True)
                mgr.register_view("CREATE VIEW v AS SELECT cid, SUM(amt) AS s FROM o GROUP BY cid")
            finally:
                conn.close()
            cur.execute(
                f"CREATE TRIGGER {other}.reads_v AFTER INSERT ON {other}.src "
                f"FOR EACH ROW SET @n = (SELECT COUNT(*) FROM {db}.v)"
            )
            cur.execute(f"REVOKE TRIGGER ON {other}.* FROM {user}")
            conn = connect(user, "pw", db)
            try:
                mgr = MaterializedViewManager(conn, dialect=Dialect.MYSQL, ignore_limitations=True)
                with self.assertRaises(UnsafeDropError) as ctx:
                    mgr.drop_view("v")
                self.assertIn("triggers may be hidden", str(ctx.exception))
            finally:
                conn.close()
            # The named remedy lifts the partial revoke: the trigger is now seen.
            cur.execute(f"GRANT TRIGGER ON *.* TO {user}")
            conn = connect(user, "pw", db)
            try:
                mgr = MaterializedViewManager(conn, dialect=Dialect.MYSQL, ignore_limitations=True)
                with self.assertRaises(UnsafeDropError) as ctx:
                    mgr.drop_view("v")
                self.assertIn("reads_v", str(ctx.exception))
                cur.execute(f"DROP TRIGGER {other}.reads_v")
                self.assertTrue(mgr.drop_view("v"))
            finally:
                conn.close()
        finally:
            cleanup()
            cur.execute(f"SET GLOBAL partial_revokes = {'ON' if row[1] == 'ON' else 'OFF'}")
            root.close()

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


class PostgresDottedSchemaDropOfflineTest(unittest.TestCase):
    """Offline unit test verifying that PostgreSQL drop planning and cross-schema
    catalog reads do not split dotted schema, function, or catalog names at '.'
    and do not strip literal outer quotes/spaces from raw catalog names."""

    def test_plan_postgres_and_schema_catalog_preserve_dotted_identifiers(self) -> None:
        from matview import view_drop

        executed: List[str] = []
        proc_calls: List[Tuple[str, Tuple[Any, ...]]] = []

        class _FakeCur:
            def __init__(self) -> None:
                self._one: Any = None
                self._many: List[Any] = []

            def execute(self, sql: str, params: Any = None) -> None:
                executed.append(sql)
                if "SELECT function_names_json FROM" in sql:
                    self._many = [('["fn_one()"]',)]

            def fetchone(self) -> Any:
                return self._one

            def fetchall(self) -> List[Any]:
                return list(self._many)

        cur = _FakeCur()

        def fake_exec(c: Any, statement: Any, params: Any) -> None:
            sql = template_sql(statement)
            executed.append(f"{sql} | {params!r}")
            if "FROM pg_catalog.pg_class c" in sql and "c.relname::text = ANY" in sql:
                c._many = [(10, "v", "v"), (11, "__matview_store_v", "r")]
            elif "FROM pg_catalog.pg_proc p" in sql:
                proc_calls.append((sql, tuple(params)))
                c._one = (20, "my.fn", "integer")
            elif "FROM pg_catalog.pg_trigger t" in sql:
                c._many = []
            elif "has_table_privilege" in sql:
                c._many = [(99,)]

        # Standard dotted schema + dotted function name with argument list.
        plan = view_drop.plan_postgres(
            cur,
            fake_exec,
            "a.b",
            "v",
            {
                "backing_table": "__matview_store_v",
                "aux_tables": [],
                "trigger_names": [],
                "function_names": ["my.fn(integer)"],
            },
        )
        fn_steps = [s for s in plan.steps if s.kind == "function"]
        self.assertEqual(len(fn_steps), 1)
        self.assertEqual(fn_steps[0].sql, 'DROP FUNCTION "a.b"."my.fn"(integer);')
        self.assertEqual(len(proc_calls), 1)
        self.assertIn("pg_catalog.quote_ident(?) || '.' || pg_catalog.quote_ident(?) || ?", proc_calls[0][0])
        self.assertEqual(proc_calls[0][1], ("a.b", "a.b", "my.fn", "(integer)"))

        # Raw catalog schema containing literal outer quotes and spaces must be preserved verbatim.
        plan_q = view_drop.plan_postgres(
            cur,
            fake_exec,
            '"a.b"',
            "v",
            {
                "backing_table": "__matview_store_v",
                "aux_tables": [],
                "trigger_names": [],
                "function_names": ["my.fn(integer)"],
            },
        )
        fn_steps_q = [s for s in plan_q.steps if s.kind == "function"]
        self.assertEqual(fn_steps_q[0].sql, 'DROP FUNCTION """a.b"""."my.fn"(integer);')

        fns = view_drop._schema_catalog_functions(cur, fake_exec, "c.d", "my.cat")
        self.assertEqual(fns, {("fn_one", "")})
        self.assertIn('SELECT function_names_json FROM "c.d"."my.cat"', executed)

        fns_sp = view_drop._schema_catalog_functions(cur, fake_exec, " c.d ", "my.cat")
        self.assertEqual(fns_sp, {("fn_one", "")})
        self.assertIn('SELECT function_names_json FROM " c.d "."my.cat"', executed)


class MySQLDropDependencyOfflineTests(unittest.TestCase):
    """Offline tests for MySQL sql_mode tokenization, executable comments,
    global privilege verification, and SHOW CREATE fallback / concurrent drop."""

    def test_mysql_mentions_backticks_escapes_sql_modes_and_exec_comments(self) -> None:
        from matview import view_drop

        rules = view_drop.NameRules(Dialect.MYSQL, mysql_case_sensitive=True)
        targets = {"mv"}

        # Backtick-doubled identifiers around mv.
        self.assertTrue(
            view_drop.mentions("SELECT * FROM `a``b` AS x, mv, `a``b` AS y", targets, "db", rules)
        )
        # Escaped quote in string literal under default sql_mode vs NO_BACKSLASH_ESCAPES.
        self.assertTrue(
            view_drop.mentions('SELECT "\\"" FROM mv', targets, "db", rules, sql_mode="")
        )
        self.assertTrue(
            view_drop.mentions('SELECT "\\" FROM mv', targets, "db", rules, sql_mode="NO_BACKSLASH_ESCAPES")
        )
        # ANSI_QUOTES: "mv" is an identifier, not a string literal.
        self.assertTrue(
            view_drop.mentions('SELECT * FROM "mv"', targets, "db", rules, sql_mode="ANSI_QUOTES")
        )
        self.assertFalse(
            view_drop.mentions('SELECT * FROM "other"', targets, "db", rules, sql_mode="ANSI_QUOTES")
        )
        # Qualified with another schema under ANSI_QUOTES must NOT count as own schema.
        self.assertFalse(
            view_drop.mentions('SELECT * FROM "other_db"."mv"', targets, "db", rules, sql_mode="ANSI_QUOTES")
        )
        # Executable comment containing reference to mv.
        self.assertTrue(
            view_drop.mentions("SELECT /*!50003 * FROM mv */ 1", targets, "db", rules)
        )

    def test_dependents_mysql_refuses_missing_global_privileges_offline(self) -> None:
        from matview import view_drop

        class _PrivCur:
            def __init__(self, grants: List[str]) -> None:
                self._grants = grants
                self._rows: List[Any] = []
                self._one: Any = None

            def execute(self, sql: str, params: Any = None) -> None:
                u = sql.upper()
                if "SELECT @@SQL_MODE" in u:
                    self._one = ("",)
                    self._rows = []
                elif "SHOW GRANTS" in u:
                    self._rows = [(g,) for g in self._grants]
                else:
                    self._rows = []

            def fetchone(self) -> Any:
                return self._one

            def fetchall(self) -> List[Any]:
                return list(self._rows)

        plan = view_drop.DropPlan([], ["mv"], [], [], [], [])
        rules = view_drop.NameRules(Dialect.MYSQL, mysql_case_sensitive=True)
        # Missing global TRIGGER privilege -> reported as blocking.
        deps = view_drop.dependents_mysql(
            _PrivCur(["GRANT SHOW VIEW, EVENT, SELECT ON *.* TO `u`@`%`"]),
            "db", plan, {}, rules,
        )
        self.assertTrue(any("TRIGGER" in d for d in deps), deps)
        # Global ALL PRIVILEGES -> clean.
        deps_ok = view_drop.dependents_mysql(
            _PrivCur(["GRANT ALL PRIVILEGES ON *.* TO `root`@`localhost`"]),
            "db", plan, {}, rules,
        )
        self.assertEqual(deps_ok, [])

        def blocked(*grants: str) -> str:
            all_global = "GRANT ALL PRIVILEGES ON *.* TO `u`@`%`"
            return " ".join(view_drop.dependents_mysql(_PrivCur([all_global, *grants]), "db", plan, {}, rules))

        # partial_revokes=ON: a privilege revoked on a user database hides that
        # database's objects, whatever is granted globally.
        deps = blocked("REVOKE TRIGGER ON `q2`.* FROM `u`@`%`")
        self.assertIn("triggers may be hidden", deps)
        self.assertNotIn("views may be hidden", deps)
        deps = blocked("REVOKE SHOW VIEW, EVENT ON `q2`.* FROM `u`@`%`")
        self.assertIn("views may be hidden", deps)
        self.assertIn("events may be hidden", deps)
        self.assertNotIn("triggers may be hidden", deps)
        self.assertIn("routines may be hidden", blocked("REVOKE ALL PRIVILEGES ON `q2`.* FROM `u`@`%`"))
        # System databases hold no objects the drop looks for.
        self.assertEqual(blocked("REVOKE SELECT, TRIGGER ON `mysql`.* FROM `u`@`%`"), "")

    def test_dependents_mysql_skips_concurrently_dropped_but_refuses_access_denied(self) -> None:
        from matview import view_drop

        class _DbErr(Exception):
            def __init__(self, errno: int, msg: str) -> None:
                super().__init__(errno, msg)
                self.errno = errno

        class _RaceCur:
            def __init__(self, show_err: Exception) -> None:
                self._show_err = show_err
                self._rows: List[Any] = []
                self._one: Any = None

            def execute(self, sql: str, params: Any = None) -> None:
                u = sql.upper()
                if "SELECT @@SQL_MODE" in u:
                    self._one = ("",)
                elif "SHOW GRANTS" in u:
                    self._rows = [("GRANT ALL PRIVILEGES ON *.* TO `root`@`localhost`",)]
                elif "INFORMATION_SCHEMA.TRIGGERS" in u:
                    # Garbled backtick in another DB forces SHOW CREATE TRIGGER fallback.
                    self._rows = [("other_db", "trg_gone", "BEGIN INSERT INTO `a`b` VALUES (1); END", "")]
                elif "SHOW CREATE TRIGGER" in u:
                    raise self._show_err
                else:
                    self._rows = []

            def fetchone(self) -> Any:
                return self._one

            def fetchall(self) -> List[Any]:
                return list(self._rows)

        plan = view_drop.DropPlan([], ["mv"], [], [], [], [])
        rules = view_drop.NameRules(Dialect.MYSQL, mysql_case_sensitive=True)
        # 1360 = ER_TRG_DOES_NOT_EXIST -> skipped cleanly.
        self.assertEqual(
            view_drop.dependents_mysql(_RaceCur(_DbErr(1360, "Trigger does not exist")), "db", plan, {}, rules),
            [],
        )
        # 1142 = ER_TABLEACCESS_DENIED_ERROR -> fail closed.
        denied = view_drop.dependents_mysql(_RaceCur(_DbErr(1142, "Access denied")), "db", plan, {}, rules)
        self.assertTrue(any("trg_gone" in d for d in denied), denied)

    def test_dependents_mysql_views_use_default_mode_and_routines_use_show_create(self) -> None:
        from matview import view_drop

        class _ModeCur:
            def __init__(self, session_mode: str) -> None:
                self._session_mode = session_mode
                self._rows: List[Any] = []
                self._one: Any = None
                self.show_calls: List[str] = []

            def execute(self, sql: str, params: Any = None) -> None:
                u = sql.upper()
                if "SELECT @@SQL_MODE" in u:
                    self._one = (self._session_mode,)
                elif "SHOW GRANTS" in u:
                    self._rows = [("GRANT ALL PRIVILEGES ON *.* TO `root`@`localhost`",)]
                elif "INFORMATION_SCHEMA.VIEWS" in u:
                    # Stored by MySQL in default mode (backslash-escaped single quote),
                    # even when the dropping session has NO_BACKSLASH_ESCAPES.
                    self._rows = [
                        ("db", "vdep", "select '\\'\"' AS `c0`,(select count(0) from `db`.`mv`) AS `c1`,'`\"' AS `c2`,'\\'\"' AS `c3`"),
                    ]
                elif "INFORMATION_SCHEMA.ROUTINES" in u:
                    # Garbled double-quote under ANSI_QUOTES must fall back to SHOW CREATE PROCEDURE.
                    self._rows = [
                        ("db", "p_ansi", "PROCEDURE", 'BEGIN SELECT * FROM "x"y" JOIN "mv" JOIN "x"y"; END', "ANSI_QUOTES"),
                    ]
                elif "SHOW CREATE PROCEDURE" in u:
                    self.show_calls.append(sql)
                    self._one = ("p_ansi", "ANSI_QUOTES", 'CREATE PROCEDURE "p_ansi"() BEGIN SELECT * FROM "x""y" JOIN "mv" JOIN "x""y"; END')
                else:
                    self._rows = []

            def fetchone(self) -> Any:
                return self._one

            def fetchall(self) -> List[Any]:
                return list(self._rows)

        plan = view_drop.DropPlan([], ["mv"], [], [], [], [])
        rules = view_drop.NameRules(Dialect.MYSQL, mysql_case_sensitive=True)
        for sess_mode in ("NO_BACKSLASH_ESCAPES", "ANSI_QUOTES,NO_BACKSLASH_ESCAPES"):
            cur = _ModeCur(sess_mode)
            deps = view_drop.dependents_mysql(cur, "db", plan, {}, rules)
            self.assertIn("view db.vdep", deps, (sess_mode, deps))
            self.assertIn("routine db.p_ansi", deps, (sess_mode, deps))
            self.assertEqual(len(cur.show_calls), 1, cur.show_calls)


if __name__ == "__main__":
    unittest.main(verbosity=2)

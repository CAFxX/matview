#!/usr/bin/env python3
"""STRICT-aware diagnostics, introspection and drift on SQLite (>= 3.37).

* A non-STRICT source table that costs the view something gets a NOTE
  (`SQLITE_STRICT_RECOMMENDED`): in `plan.strategy_diagnostics`, in the CLI diff
  text/JSON, as a log record, and never as a Python warning (a recommendation
  changes no guarantee). STRICT sources get no note.
* STRICT-ness comes from `PRAGMA table_list` and is part of the registered
  signature: a table rebuilt in the other shape is reported as drift.
* SUM/AVG over a column of a non-STRICT table (even one declared INTEGER) is not
  provably integer, so it is refused by default (FLOAT_PLAN_DEPENDENT_REFUSED, not
  lifted by ignore_limitations); the same column of a STRICT table is accepted.
  The note is asserted on the views that opt in with FLOAT_REASSOCIATION_ALLOWED.
"""

from __future__ import annotations

import json
import sqlite3
import unittest
import warnings
from typing import Any, Dict, List

from matview import Dialect, MaterializedViewManager
from matview.connectivity import introspect_sqlite_schemas
from matview.diagnostics import (
    FLOAT_PLAN_DEPENDENT_REFUSED,
    SQLITE_STRICT_RECOMMENDED,
    DiagnosedRefusal,
    DiagnosticSeverity,
    NOTE_LEAD,
)

STRICT_OK = sqlite3.sqlite_version_info >= (3, 37, 0)
AGG_VIEW = "CREATE VIEW sv AS SELECT g, SUM(q) AS s, AVG(q) AS a, COUNT(*) AS c FROM o GROUP BY g;"
# SUM/AVG over a non-STRICT column is refused by default; these tests opt in explicitly.
OPT_IN = ["FLOAT_REASSOCIATION_ALLOWED"]


def _conn(strict: bool, extra: str = "") -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.execute(f"CREATE TABLE o (id INTEGER PRIMARY KEY, g TEXT, q INTEGER, p REAL){' STRICT' if strict else ''}{extra}")
    c.execute("INSERT INTO o VALUES (1,'a',1,0.5),(2,'a',2,1.5)")
    c.commit()
    return c


def _notes(plan: Any) -> List[Any]:
    return [d for d in plan.strategy_diagnostics if d.code == SQLITE_STRICT_RECOMMENDED]


@unittest.skipUnless(STRICT_OK, "STRICT tables need SQLite >= 3.37")
class SqliteStrictDiagnosticsTests(unittest.TestCase):
    def test_note_for_plain_source_none_for_strict_and_never_a_warning(self) -> None:
        for strict in (False, True):
            conn = _conn(strict)
            try:
                mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
                if not strict:
                    # q INTEGER of a non-STRICT table is not provably integer: refused by default, even with
                    # ignore_limitations=True; the same declaration in a STRICT table registers by default.
                    for ignore in (False, True):
                        with self.assertRaises(DiagnosedRefusal) as ctx:
                            mgr.register_view(AGG_VIEW, ignore_limitations=ignore)
                        self.assertEqual(ctx.exception.diagnostic.code, FLOAT_PLAN_DEPENDENT_REFUSED, ignore)
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    plan = mgr.register_view(AGG_VIEW, accept_limitations=None if strict else OPT_IN)
                self.assertEqual([w for w in caught if "STRICT" in str(w.message)], [], "a recommendation must not warn")
                notes = _notes(plan)
                if strict:
                    self.assertEqual(notes, [])
                    continue
                self.assertEqual(len(notes), 1)
                n = notes[0]
                self.assertIs(n.severity, DiagnosticSeverity.NOTE)
                self.assertTrue(n.message.startswith(NOTE_LEAD))
                self.assertEqual(n.columns, ("q",))  # only the integer-affinity SUM/AVG argument, not the REAL one
                for needle in ("source table o", "q INT", "STRICT", "12-step", "3.37", "never a wrong result"):
                    self.assertIn(needle, n.message)
                self.assertEqual(plan.diagnostics.details["recommendations"][0]["code"], SQLITE_STRICT_RECOMMENDED)
            finally:
                conn.close()

    def test_no_note_when_nothing_depends_on_the_type(self) -> None:
        conn = _conn(False)
        try:
            plan = MaterializedViewManager(conn, dialect=Dialect.SQLITE).register_view(
                "CREATE VIEW pv AS SELECT g, COUNT(*) AS c, MAX(p) AS m FROM o GROUP BY g;"
            )
            self.assertEqual(_notes(plan), [])
        finally:
            conn.close()

    def test_note_follows_decomposed_aggregates_and_skips_distinct(self) -> None:
        cases = {
            "SELECT g, COALESCE(SUM(q), 0) AS s FROM o GROUP BY g": 1,  # compound expr over an elementary SUM
            "SELECT g, SUM(DISTINCT q) AS s FROM o GROUP BY g": 0,  # DISTINCT always recomputes its group
        }
        for select, expected in cases.items():
            conn = _conn(False)
            try:
                plan = MaterializedViewManager(conn, dialect=Dialect.SQLITE).register_view(
                    f"CREATE VIEW dv AS {select};", accept_limitations=OPT_IN
                )
                self.assertEqual(len(_notes(plan)), expected, select)
            finally:
                conn.close()

    def test_watermark_note_only_for_integer_pk_without_rowid_with_incremental_backfill(self) -> None:
        view = "CREATE VIEW wv AS SELECT g, COUNT(*) AS c FROM w GROUP BY g;"
        # (primary key declaration, STRICT?, incremental backfill requested?) -> note expected
        cases = [
            ("id INTEGER NOT NULL PRIMARY KEY", False, True, True),
            ("id INTEGER NOT NULL PRIMARY KEY", True, True, False),  # STRICT: key is trusted, pk_range_fold
            ("id INTEGER NOT NULL PRIMARY KEY", False, False, False),  # backfill not requested
            ("id TEXT NOT NULL PRIMARY KEY", False, True, False),  # not an integer key: STRICT would not help
            ("id INTEGER NOT NULL, k INTEGER NOT NULL, PRIMARY KEY (id, k)", False, True, False),  # composite
        ]
        for pk, strict, incremental, expected in cases:
            conn = sqlite3.connect(":memory:")
            conn.execute(f"CREATE TABLE w (g TEXT, {pk}) WITHOUT ROWID" + (", STRICT" if strict else ""))
            conn.commit()
            try:
                mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
                plan = mgr.register_view(view, incremental_backfill=incremental)
                notes = _notes(plan)
                self.assertEqual(len(notes), 1 if expected else 0, (pk, strict, incremental))
                if expected:
                    self.assertIn("group_key_batch", notes[0].message)
                    self.assertEqual(plan.incremental_backfill_spec.mode, "group_key_batch")
            finally:
                conn.close()

    def test_no_note_when_the_counter_cannot_be_what_strict_removes(self) -> None:
        """The hidden non-integer counter exists only for a single-table algebraic-delta view, and only an
        aggregate over a BARE integer column can be recomputed because of a REAL/TEXT value."""
        silent = [
            "SELECT g, SUM(CASE WHEN q > 1 THEN 1 ELSE 0 END) AS s FROM o GROUP BY g",  # integer by construction
            "SELECT g, SUM(CAST(q AS INTEGER)) AS s FROM o GROUP BY g",
            "SELECT g, SUM(q * p) AS s FROM o GROUP BY g",  # REAL p: dirty whatever the declaration
            "SELECT g, SUM(q) AS s, GROUP_CONCAT(g) AS gc FROM o GROUP BY g",  # group-scoped recompute
            "SELECT g, SUM(q) AS s FROM o GROUP BY g ORDER BY s LIMIT 1",  # full refresh
            "SELECT g, SUM(q) AS s FROM o GROUP BY g UNION ALL SELECT g, SUM(q) FROM o GROUP BY g",
            "SELECT g, SUM(DISTINCT q) AS s FROM o GROUP BY g",
        ]
        for select in silent:
            conn = _conn(False)
            try:
                plan = MaterializedViewManager(conn, dialect=Dialect.SQLITE).register_view(
                    f"CREATE VIEW sl AS {select};", accept_limitations=OPT_IN
                )
                self.assertEqual(_notes(plan), [], select)
            finally:
                conn.close()

    def test_cli_compile_prints_the_note_on_stderr_and_not_in_the_script(self) -> None:
        import contextlib
        import io
        import os
        import tempfile

        from matview.cli import main

        with tempfile.TemporaryDirectory() as d:
            schema, views = os.path.join(d, "s.sql"), os.path.join(d, "v.sql")
            with open(schema, "w") as fh:
                fh.write("CREATE TABLE o (id INTEGER PRIMARY KEY, g TEXT, q INTEGER);")
            with open(views, "w") as fh:
                fh.write("CREATE VIEW sv AS SELECT g, SUM(q) AS s FROM o GROUP BY g;")
            base = ["--schema", schema, "--view", views, "--dialect", "sqlite"]
            for as_json in (False, True):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = main(base + (["--json"] if as_json else []))
                self.assertNotEqual(rc, 0, "SUM over a non-STRICT column must be refused by default")
                if as_json:
                    self.assertIn(FLOAT_PLAN_DEPENDENT_REFUSED, err.getvalue())
                else:
                    self.assertIn("refused", err.getvalue())
                    self.assertIn(OPT_IN[0], err.getvalue())
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = main(base + ["--accept-limitation", OPT_IN[0]] + (["--json"] if as_json else []))
                self.assertEqual(rc, 0)
                self.assertNotIn(SQLITE_STRICT_RECOMMENDED, out.getvalue())
                if as_json:
                    self.assertEqual(json.loads(err.getvalue())["recommendations"][0]["code"], SQLITE_STRICT_RECOMMENDED)
                else:
                    self.assertIn(f"NOTE [{SQLITE_STRICT_RECOMMENDED}]", err.getvalue())

    def test_introspection_reads_strict_and_without_rowid_from_the_live_connection(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            for name, tail in (("p", ""), ("s", " STRICT"), ("w", " WITHOUT ROWID"), ("ws", " WITHOUT ROWID, STRICT")):
                conn.execute(f"CREATE TABLE {name} (id INTEGER NOT NULL PRIMARY KEY, v TEXT){tail}")
            got = {n: (ts.strict, ts.without_rowid) for n, ts in introspect_sqlite_schemas(conn).items()}
            self.assertEqual(got, {"p": (False, False), "s": (True, False), "w": (False, True), "ws": (True, True)})
        finally:
            conn.close()

    def test_strictness_change_after_registration_is_drift_and_repair_restores_ok(self) -> None:
        for to_strict in (False, True):
            conn = _conn(not to_strict)
            try:
                mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
                # STRICT source: provably integer, registered by default; plain source: explicit opt-in
                mgr.register_view(AGG_VIEW, accept_limitations=OPT_IN if to_strict else None)
                self.assertEqual(mgr.check_schema_drift(), {"sv": "ok"})
                # the 12-step rebuild into the other shape (foreign keys off, as SQLite documents)
                tail = " STRICT" if to_strict else ""
                # (the maintenance triggers go away with the table, as in any out-of-band rebuild)
                conn.execute(f"CREATE TABLE o2 (id INTEGER PRIMARY KEY, g TEXT, q INTEGER, p REAL){tail}")
                conn.execute("INSERT INTO o2 SELECT * FROM o")
                conn.execute("DROP TABLE o")
                conn.execute("ALTER TABLE o2 RENAME TO o")
                conn.commit()
                drift = mgr.check_schema_drift()
                if to_strict:
                    self.assertEqual(drift["sv"], "drifted")
                    mgr.repair_view("sv")
                else:
                    # STRICT -> plain: SUM(q) lost its provably-integer argument, so the stored definition no
                    # longer compiles under the default (no opt-in is stored: the plan needed none) and repair
                    # is refused; re-registering with the explicit opt-in restores it
                    self.assertEqual(drift["sv"], "invalid")
                    with self.assertRaises(DiagnosedRefusal) as ctx:
                        mgr.repair_view("sv")
                    self.assertEqual(ctx.exception.diagnostic.code, FLOAT_PLAN_DEPENDENT_REFUSED)
                    mgr.register_view(AGG_VIEW, accept_limitations=OPT_IN)
                self.assertEqual(mgr.check_schema_drift(), {"sv": "ok"})
                self.assertEqual(
                    sorted(conn.execute("SELECT * FROM sv").fetchall()), sorted(conn.execute(
                        "SELECT g, SUM(q), AVG(q), COUNT(*) FROM o GROUP BY g").fetchall())
                )
            finally:
                conn.close()

    def test_cli_diff_text_and_json_carry_the_recommendation(self) -> None:
        conn = _conn(False)
        try:
            report = MaterializedViewManager(conn, dialect=Dialect.SQLITE).diff_views(
                [AGG_VIEW], schema_sql="CREATE TABLE o (id INTEGER PRIMARY KEY, g TEXT, q INTEGER, p REAL);",
                accept_limitations=OPT_IN,
            )
            text = report.render_text()
            self.assertIn("Recommendations (1):", text)
            self.assertIn(SQLITE_STRICT_RECOMMENDED, text)
            data = json.loads(report.to_json())
            recs = data["views"]["sv"]["diagnostics"]["details"]["recommendations"]
            self.assertEqual(recs[0]["severity"], "note")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

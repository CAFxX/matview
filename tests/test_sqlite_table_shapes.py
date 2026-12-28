#!/usr/bin/env python3
"""Shape of the SQLite tables matview creates: WITHOUT ROWID where nothing needs the rowid.

Rule (matview.dialects.base, measured in docs/design-sqlite-strict.md): a table is WITHOUT ROWID
when it has a NOT NULL PRIMARY KEY that is not already the rowid (a single `INTEGER PRIMARY KEY`),
no AUTOINCREMENT, and narrow rows (estimated <= 128 bytes); otherwise it keeps its rowid and the
registration says why. Exactness over every shape is covered by test_sqlite_strict_sources.py
(plain/STRICT sources x default/STRICT backing) and by the fuzzer; this file pins the rule itself.
"""

from __future__ import annotations

import unittest

from matview import Dialect, generate_materialized_view
from matview.sql_frontend import parse_table_schema

SCHEMA = """
CREATE TABLE narrow (id INTEGER PRIMARY KEY, g TEXT NOT NULL, v INTEGER);
CREATE TABLE wide (id INT NOT NULL PRIMARY KEY, a TEXT, b TEXT, c TEXT, d TEXT, e TEXT);
CREATE TABLE nopk (a INTEGER, b TEXT);
CREATE TABLE comp (x INTEGER NOT NULL, y INTEGER NOT NULL, a TEXT, b TEXT, c TEXT, d TEXT, e TEXT, PRIMARY KEY (x, y));
"""

# (view select, substring expected in the backing DDL or None, reason substring when the rowid is kept)
CASES = [
    ("SELECT g, COUNT(*) AS n, SUM(v) AS s FROM narrow GROUP BY g", "WITHOUT ROWID", None),  # __mv_pk TEXT / group key
    ("SELECT COUNT(*) AS n FROM narrow", None, "already is the rowid"),  # __mv_global_id INTEGER PRIMARY KEY
    ("SELECT id, g FROM narrow", "WITHOUT ROWID", None),  # projection keyed by the (non-alias) copy of the PK
    ("SELECT id, a, b, c, d, e FROM wide", None, "wide"),  # 8 + 5 * 32 bytes estimated > 128
    ("SELECT id, a FROM wide", "WITHOUT ROWID", None),
    ("SELECT a, b FROM nopk", None, "no PRIMARY KEY"),
    ("SELECT x, y, a, b, c, d, e FROM comp", None, "wide"),  # a composite key no longer forces WITHOUT ROWID on wide rows
    ("SELECT x, y, COUNT(*) AS n FROM comp GROUP BY x, y", "WITHOUT ROWID", None),
]


class SqliteTableShapeTests(unittest.TestCase):
    def test_without_rowid_rule(self) -> None:
        schemas = parse_table_schema(SCHEMA, dialect=Dialect.SQLITE)
        for i, (select, expect_wor, reason) in enumerate(CASES):
            # SUM(v) over a non-STRICT column is refused by default (asserted in test_sqlite_strict_sources.py);
            # this test pins the table shape, so it opts in explicitly (a no-op for the other cases)
            plan = generate_materialized_view(
                schemas, f"CREATE VIEW sh{i} AS {select};", dialect=Dialect.SQLITE,
                accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"],
            )
            ddl = plan.backing_table_ddl
            notes = [n for n in plan.diagnostics.details["performance_notes"] if n.startswith("sqlite_table_shape")]
            if expect_wor:
                self.assertIn("WITHOUT ROWID", ddl, select)
                self.assertEqual([n for n in notes if "keeps its rowid" in n], [], select)
            else:
                self.assertNotIn("WITHOUT ROWID", ddl, select)
                self.assertTrue(any("keeps its rowid" in n and reason in n for n in notes), (select, notes))

    def test_strict_backing_is_opt_in_and_per_table_provable(self) -> None:
        schemas = parse_table_schema(SCHEMA, dialect=Dialect.SQLITE)
        agg = "CREATE VIEW sa AS SELECT g, COUNT(*) AS n, MIN(v) AS m FROM narrow GROUP BY g;"
        proj = "CREATE VIEW sp AS SELECT id, g FROM narrow;"
        default = generate_materialized_view(schemas, agg, dialect=Dialect.SQLITE)
        self.assertNotIn("STRICT", default.backing_table_ddl)
        opted = generate_materialized_view(schemas, agg, dialect=Dialect.SQLITE, sqlite_strict_backing=True)
        self.assertTrue(opted.backing_table_ddl.rstrip(";").endswith("STRICT"), opted.backing_table_ddl)
        self.assertIn(" ANY", opted.backing_table_ddl)  # BLOB (no affinity) <-> ANY
        # a column copied from a base table keeps the base column's affinity: not provable, stays plain, announced
        copied = generate_materialized_view(schemas, proj, dialect=Dialect.SQLITE, sqlite_strict_backing=True)
        self.assertNotIn("STRICT", copied.backing_table_ddl)
        self.assertTrue(
            any("not STRICT although strict backing tables were requested" in n
                for n in copied.diagnostics.details["performance_notes"])
        )

    def test_opt_out_and_version_gate_and_unbounded_note(self) -> None:
        schemas = parse_table_schema(SCHEMA, dialect=Dialect.SQLITE)
        agg = "CREATE VIEW oa AS SELECT g, COUNT(*) AS n FROM narrow GROUP BY g;"
        default = generate_materialized_view(schemas, agg, dialect=Dialect.SQLITE)
        self.assertIn("WITHOUT ROWID", default.backing_table_ddl)
        # the width estimate cannot see value sizes: the note says so and names the opt-out
        notes = default.diagnostics.details["performance_notes"]
        self.assertTrue(any("estimated row width" in n and "sqlite_without_rowid=False" in n for n in notes), notes)
        off = generate_materialized_view(schemas, agg, dialect=Dialect.SQLITE, sqlite_without_rowid=False)
        self.assertNotIn("WITHOUT ROWID", off.backing_table_ddl)
        self.assertTrue(any("keeps its rowid: WITHOUT ROWID was disabled" in n for n in off.diagnostics.details["performance_notes"]))
        # STRICT needs SQLite 3.37: an older target falls back, announced, instead of emitting invalid DDL
        old = generate_materialized_view(
            schemas, agg, dialect=Dialect.SQLITE, engine_version="sqlite:3.30.0", sqlite_strict_backing=True
        )
        self.assertNotIn("STRICT", old.backing_table_ddl)
        self.assertTrue(any("STRICT tables need SQLite 3.37" in n for n in old.diagnostics.details["performance_notes"]))
        new = generate_materialized_view(
            schemas, agg, dialect=Dialect.SQLITE, engine_version="sqlite:3.45.1", sqlite_strict_backing=True
        )
        self.assertIn("STRICT", new.backing_table_ddl)

    def test_strict_backing_multiword_declared_type_and_dotted_group_col(self) -> None:
        import sqlite3
        from matview import MaterializedViewManager

        # Multi-word declared type (DOUBLE PRECISION) must not be dropped from STRICT checks.
        dp_schemas = parse_table_schema(
            "CREATE TABLE t_dp (id INTEGER PRIMARY KEY, x DOUBLE PRECISION);",
            dialect=Dialect.SQLITE,
        )
        dp_plan = generate_materialized_view(
            dp_schemas,
            "CREATE VIEW v_dp AS SELECT id, x FROM t_dp;",
            dialect=Dialect.SQLITE,
            sqlite_strict_backing=True,
        )
        self.assertNotIn("STRICT", dp_plan.backing_table_ddl)
        self.assertTrue(
            any(
                "not STRICT although strict backing tables were requested" in n
                for n in dp_plan.diagnostics.details["performance_notes"]
            )
        )

        c = sqlite3.connect(":memory:")
        c.execute('CREATE TABLE t (id INTEGER PRIMARY KEY, "a.b" TEXT, b TEXT)')
        c.execute("INSERT INTO t VALUES (1, 'x', 'y'), (2, 'x', 'y'), (3, 'z', 'y')")
        c.commit()
        mgr = MaterializedViewManager(c)
        mgr.register_view('CREATE VIEW v_dot AS SELECT b, COUNT(*) AS n FROM t GROUP BY "a.b", b')
        self.assertEqual(sorted(c.execute("SELECT b, n FROM v_dot").fetchall()), [("y", 1), ("y", 2)])
        c.execute("INSERT INTO t VALUES (4, 'z', 'y')")
        c.commit()
        self.assertEqual(sorted(c.execute("SELECT b, n FROM v_dot").fetchall()), [("y", 2), ("y", 2)])


    def test_strict_backing_identifier_type_names_stay_non_strict_and_exact_via_cli(self) -> None:
        import sqlite3
        import subprocess
        import sys
        import tempfile
        from pathlib import Path

        repo = Path(__file__).resolve().parent.parent
        for decl in ("UUID4", "my_type"):
            with self.subTest(decl=decl), tempfile.TemporaryDirectory() as d:
                db = Path(d) / "t.db"
                view = Path(d) / "v.sql"
                c = sqlite3.connect(db)
                c.execute(f"CREATE TABLE t (k TEXT PRIMARY KEY, x {decl})")
                c.execute("INSERT INTO t VALUES ('a', 1), ('b', 'two')")
                c.execute("CREATE VIEW live AS SELECT x FROM t")
                c.commit()
                c.close()
                view.write_text("CREATE VIEW v AS SELECT x FROM t;")
                res = subprocess.run(
                    [sys.executable, str(repo / "matview_sync.py"), "--db", str(db), "--view", str(view),
                     "--apply", "--sqlite-strict-backing", "--yes"],
                    capture_output=True, text=True, cwd=repo,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                c = sqlite3.connect(db)
                c.execute("PRAGMA recursive_triggers = ON")
                try:
                    ddl = c.execute(
                        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name LIKE '%store%v'"
                    ).fetchone()[0]
                    self.assertNotIn("STRICT", ddl.upper())
                    live = "SELECT x, typeof(x) FROM live ORDER BY typeof(x), x"
                    mv = "SELECT x, typeof(x) FROM v ORDER BY typeof(x), x"
                    self.assertEqual(c.execute(mv).fetchall(), c.execute(live).fetchall())
                    c.execute("INSERT INTO t VALUES ('c', x'00')")
                    c.execute("UPDATE t SET x = 3.5 WHERE k = 'a'")
                    c.execute("DELETE FROM t WHERE k = 'b'")
                    c.commit()
                    self.assertEqual(c.execute(mv).fetchall(), c.execute(live).fetchall())
                finally:
                    c.close()


if __name__ == "__main__":
    unittest.main()

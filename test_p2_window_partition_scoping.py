#!/usr/bin/env python3
"""Tests for Tier 2 group-scoped maintenance: window partition scoping and outer-join group scoping."""

from __future__ import annotations

import importlib.util
import os
import random
import re
import sqlite3
import unittest

import sqlalchemy as sa

import matview_sync as ms
from matview.diagnostics import DiagnosedRefusal


def _engine_url_for_dialect(dsn: str, dialect: ms.Dialect):
    """Choose an installed DB-API driver when a DSN leaves it implicit."""
    url = sa.engine.make_url(dsn)
    if dialect == ms.Dialect.POSTGRES and url.drivername in {"postgres", "postgresql"}:
        # SQLAlchemy 2.1 defaults bare PostgreSQL URLs to psycopg (v3), but
        # requirements.txt installs psycopg2-binary instead.
        if importlib.util.find_spec("psycopg2") is not None:
            return url.set(drivername="postgresql+psycopg2")
        if importlib.util.find_spec("psycopg") is not None:
            return url.set(drivername="postgresql+psycopg")
    if dialect == ms.Dialect.MYSQL and url.drivername == "mysql":
        # requirements.txt installs PyMySQL, not mysqlclient/MySQLdb.
        return url.set(drivername="mysql+pymysql")
    return url


class TestTier2WindowPartitionScoping(unittest.TestCase):
    SCHEMA = """
    CREATE TABLE scores (
        id INTEGER PRIMARY KEY,
        team TEXT,
        role TEXT NOT NULL,
        score INTEGER NOT NULL
    );
    CREATE TABLE teams (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL
    );
    CREATE TABLE members (
        id INTEGER PRIMARY KEY,
        team_id INTEGER NOT NULL,
        rating INTEGER NOT NULL
    );
    """

    def test_strategy_selection_partitioned_vs_unpartitioned_and_disjoint(self) -> None:
        p_part = ms.generate_materialized_view(
            self.SCHEMA,
            "CREATE VIEW mv_ranked AS SELECT id, team, ROW_NUMBER() OVER (PARTITION BY team ORDER BY score DESC, id ASC) AS rn FROM scores;",
            dialect=ms.Dialect.SQLITE,
        )
        self.assertEqual(p_part.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
        self.assertEqual(p_part.diagnostics.algebraic_mode, "window_partition")
        self.assertEqual(p_part.diagnostics.tier, 2)
        # Partition-scoped triggers do NOT unconditionally wipe backing store on INSERT/UPDATE/DELETE
        ai_trig = [t for t in p_part.trigger_ddls if "_ai" in t][0]
        self.assertIn("WHERE", ai_trig)
        self.assertNotIn("DELETE FROM __matview_store_mv_ranked;", ai_trig)

        # Nested compatible partitions: (team) & (team, role) -> common partition key is (team)
        p_nested = ms.generate_materialized_view(
            self.SCHEMA,
            """
            CREATE VIEW mv_nested AS
            SELECT id, team, role,
                   RANK() OVER (PARTITION BY team ORDER BY score DESC) AS team_rk,
                   DENSE_RANK() OVER (PARTITION BY team, role ORDER BY score DESC) AS role_drk
            FROM scores;
            """,
            dialect=ms.Dialect.SQLITE,
        )
        self.assertEqual(p_nested.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)

        # Disjoint partitions must safely fall back to Tier 3
        p_disjoint = ms.generate_materialized_view(
            self.SCHEMA,
            """
            CREATE VIEW mv_disjoint AS
            SELECT id,
                   ROW_NUMBER() OVER (PARTITION BY team ORDER BY id) AS r1,
                   ROW_NUMBER() OVER (PARTITION BY role ORDER BY id) AS r2
            FROM scores;
            """,
            dialect=ms.Dialect.SQLITE,
        )
        self.assertEqual(p_disjoint.strategy, ms.MaintenanceStrategy.ATOMIC_QUERY_SYNC)

        # Global unpartitioned window must fall back to Tier 3
        p_global = ms.generate_materialized_view(
            self.SCHEMA,
            "CREATE VIEW mv_global AS SELECT id, ROW_NUMBER() OVER (ORDER BY score DESC, id ASC) AS rn FROM scores;",
            dialect=ms.Dialect.SQLITE,
        )
        self.assertEqual(p_global.strategy, ms.MaintenanceStrategy.ATOMIC_QUERY_SYNC)

        # PostgreSQL statement-level codegen stays scoped to __mv_new_rows / __mv_old_rows
        p_pg = ms.generate_materialized_view(
            self.SCHEMA,
            "CREATE VIEW mv_pg_win AS SELECT id, team, LAG(score, 1) OVER (PARTITION BY team ORDER BY id) AS prev_s FROM scores;",
            dialect=ms.Dialect.POSTGRES,
        )
        self.assertEqual(p_pg.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
        joined_pg = "\n".join(p_pg.trigger_ddls)
        self.assertIn("__mv_new_rows", joined_pg)
        self.assertIn("__mv_old_rows", joined_pg)

    def test_live_sqlite_partitioned_windows_with_null_unprojected_and_lag_lead(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(self.SCHEMA)
            conn.executescript(
                """
                INSERT INTO scores VALUES
                    (1, 'alpha', 'eng', 100),
                    (2, 'alpha', 'eng', 80),
                    (3, 'beta',  'ops', 90),
                    (4, NULL,    'ops', 50);
                """
            )
            # View 1: Unprojected partition key (hidden __mv_grp_0) + ROW_NUMBER/RANK/LAG/LEAD/running SUM
            v1_select = """
                SELECT id, score,
                       ROW_NUMBER() OVER (PARTITION BY team ORDER BY score DESC, id ASC) AS rn,
                       RANK() OVER (PARTITION BY team ORDER BY score DESC) AS rk,
                       DENSE_RANK() OVER (PARTITION BY team ORDER BY score DESC) AS drk,
                       COALESCE(LAG(score, 1) OVER (PARTITION BY team ORDER BY id ASC), -1) AS prev_s,
                       COALESCE(LEAD(score, 1) OVER (PARTITION BY team ORDER BY id ASC), -1) AS next_s,
                       SUM(score) OVER (PARTITION BY team ORDER BY id ASC) AS run_s
                FROM scores
            """
            # View 2: Inner join with partitioned window
            v2_select = """
                SELECT m.id AS member_id, t.name AS team_name, m.rating,
                       ROW_NUMBER() OVER (PARTITION BY t.name ORDER BY m.rating DESC, m.id ASC) AS team_rn
                FROM members m
                INNER JOIN teams t ON m.team_id = t.id
            """
            conn.executescript(
                """
                INSERT INTO teams VALUES (1, 'red'), (2, 'blue');
                INSERT INTO members VALUES (10, 1, 50), (11, 1, 70), (12, 2, 40);
                """
            )

            mgr = ms.MaterializedViewManager(conn, dialect=ms.Dialect.SQLITE)
            # Windowed SUM over a non-STRICT INTEGER column is plan-dependent on
            # SQLite: refused by default, even with ignore_limitations.
            for ignore in (False, True):
                with self.assertRaises(DiagnosedRefusal) as ctx:
                    mgr.register_view(f"CREATE VIEW mv_scores_win AS {v1_select};", ignore_limitations=ignore)
                self.assertEqual(ctx.exception.diagnostic.code, "FLOAT_PLAN_DEPENDENT_REFUSED")
            p1 = mgr.register_view(
                f"CREATE VIEW mv_scores_win AS {v1_select};",
                accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"],
            )
            p2 = mgr.register_view(f"CREATE VIEW mv_members_win AS {v2_select};")
            self.assertEqual(p1.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
            self.assertEqual(p2.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)

            def assert_equiv() -> None:
                for mv_name, raw_sel in (("mv_scores_win", v1_select), ("mv_members_win", v2_select)):
                    mv_rows = sorted(conn.execute(f"SELECT * FROM {mv_name};").fetchall())
                    live_rows = sorted(conn.execute(f"{raw_sel};").fetchall())
                    self.assertEqual(mv_rows, live_rows, f"Mismatch on {mv_name}")

            assert_equiv()
            dml_steps = [
                "INSERT INTO scores VALUES (5, 'alpha', 'ops', 100), (6, NULL, 'eng', 70);",
                "UPDATE scores SET score = 120 WHERE id = 2;",
                # Move row across partitions (including NULL -> non-NULL and non-NULL -> NULL)
                "UPDATE scores SET team = 'beta' WHERE id = 4;",
                "UPDATE scores SET team = NULL WHERE id = 1;",
                "DELETE FROM scores WHERE id IN (3, 6);",
                "INSERT INTO members VALUES (13, 2, 95);",
                "UPDATE members SET team_id = 2, rating = 85 WHERE id = 10;",
                "DELETE FROM members WHERE id = 11;",
            ]
            for stmt in dml_steps:
                conn.execute(stmt)
                assert_equiv()
        finally:
            conn.close()

    def test_postgres_dsn_selects_an_installed_driver(self) -> None:
        if importlib.util.find_spec("psycopg2") is not None:
            expected_driver = "psycopg2"
        elif importlib.util.find_spec("psycopg") is not None:
            expected_driver = "psycopg"
        else:
            self.skipTest("No PostgreSQL DB-API driver is installed")

        eng = sa.create_engine(
            _engine_url_for_dialect(
                "postgresql://user:password@localhost/matview_test",
                ms.Dialect.POSTGRES,
            )
        )
        try:
            self.assertEqual(eng.dialect.name, "postgresql")
            self.assertEqual(eng.dialect.driver, expected_driver)
        finally:
            eng.dispose()

    def test_mysql_dsn_selects_the_installed_pymysql_driver(self) -> None:
        # SQLAlchemy's bare mysql:// default is mysqlclient (MySQLdb), which is
        # intentionally absent from requirements.txt. The project installs PyMySQL.
        eng = sa.create_engine(
            _engine_url_for_dialect(
                "mysql://user:password@localhost/matview_test",
                ms.Dialect.MYSQL,
            )
        )
        try:
            self.assertEqual(eng.dialect.name, "mysql")
            self.assertEqual(eng.dialect.driver, "pymysql")
        finally:
            eng.dispose()

    def _run_live_engine_window_roundtrip(self, dsn: str, dialect: ms.Dialect) -> None:
        eng = sa.create_engine(_engine_url_for_dialect(dsn, dialect))
        view_sel = (
            "SELECT id, team, score, "
            "ROW_NUMBER() OVER (PARTITION BY team ORDER BY score DESC, id ASC) AS rn, "
            "DENSE_RANK() OVER (PARTITION BY team ORDER BY score DESC) AS drk, "
            "COALESCE(LAG(score, 1) OVER (PARTITION BY team ORDER BY id ASC), -1) AS prev_s, "
            "SUM(score) OVER (PARTITION BY team ORDER BY id ASC ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS running_sum, "
            "COUNT(*) OVER (PARTITION BY team ORDER BY id ASC ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS running_count "
            "FROM p2_win_scores"
        )
        try:
            with eng.begin() as conn:
                conn.exec_driver_sql("DROP VIEW IF EXISTS mv_p2_win")
                conn.exec_driver_sql("DROP TABLE IF EXISTS __matview_store_mv_p2_win")
                conn.exec_driver_sql("DROP TABLE IF EXISTS p2_win_scores")
                conn.exec_driver_sql(
                    "CREATE TABLE p2_win_scores (id INTEGER PRIMARY KEY, team VARCHAR(32), score INTEGER NOT NULL)"
                )
                conn.exec_driver_sql(
                    "INSERT INTO p2_win_scores VALUES (1, 'a', 10), (2, 'a', 20), (3, 'b', 30), (4, NULL, 40)"
                )
            with eng.begin() as conn:
                mgr = ms.MaterializedViewManager(
                    conn,
                    dialect=dialect,
                    ignore_limitations=(dialect == ms.Dialect.MYSQL),
                )
                plan = mgr.register_view(f"CREATE VIEW mv_p2_win AS {view_sel};")
                self.assertEqual(plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
                for stmt in (
                    "INSERT INTO p2_win_scores VALUES (5, 'a', 20), (6, NULL, 5)",
                    # Change only a window ORDER BY expression while keeping the
                    # row in the same partition; every window result must converge.
                    "UPDATE p2_win_scores SET score = 5 WHERE id = 2",
                    # Change the primary-key tie-break/order expression without
                    # changing the partition or the row's other projected values.
                    "UPDATE p2_win_scores SET id = 7 WHERE id = 2",
                    # Restore a tied score after the PK/order-key change; rank and
                    # row-number semantics must still match the live query.
                    "UPDATE p2_win_scores SET score = 20 WHERE id = 7",
                    # Change only the partition key, independently of ORDER BY.
                    "UPDATE p2_win_scores SET team = 'b' WHERE id = 1",
                    "DELETE FROM p2_win_scores WHERE id = 4",
                ):
                    conn.exec_driver_sql(stmt)
                    mv_rows = sorted(conn.exec_driver_sql("SELECT * FROM mv_p2_win").fetchall())
                    live_rows = sorted(conn.exec_driver_sql(view_sel).fetchall())
                    self.assertEqual(mv_rows, live_rows)
        finally:
            # drop_view also removes the catalog entry; dropping only the
            # objects left a stale entry with the same signature, so the next
            # run's register_view was a no-op and the view stayed missing.
            with eng.begin() as conn:
                ms.MaterializedViewManager(conn, dialect=dialect).drop_view("mv_p2_win")
            with eng.begin() as conn:
                conn.exec_driver_sql("DROP TABLE IF EXISTS p2_win_scores")
            eng.dispose()

    def test_native_postgres_window_partition_scoping(self) -> None:
        dsn = os.environ.get("POSTGRES_DSN")
        if not dsn:
            self.skipTest("POSTGRES_DSN is not set; native PostgreSQL test only")
        self._run_live_engine_window_roundtrip(dsn, ms.Dialect.POSTGRES)

    def test_native_mysql_window_partition_scoping(self) -> None:
        dsn = os.environ.get("MYSQL_DSN")
        if not dsn:
            self.skipTest("MYSQL_DSN is not set; native MySQL/MariaDB test only")
        self._run_live_engine_window_roundtrip(dsn, ms.Dialect.MYSQL)


class TestTier2OuterJoinGroupScoping(unittest.TestCase):
    """Tier 2 group-scoped maintenance must refresh both matched and NULL-extended
    groups across LEFT/RIGHT/FULL OUTER JOINs, chained and sibling outer joins,
    self-joins, unqualified/quoted/keyword-named columns, FK cascades, and
    WHERE subqueries on SQLite, PostgreSQL, and MySQL/MariaDB."""

    def _assert_sqlite_outer_join(
        self,
        label: str,
        schema: str,
        view_sql: str,
        seed_stmts: list[str],
        mut_stmts: list[str],
        *,
        foreign_keys: bool = False,
        expect_scoped_tables: tuple[str, ...] = (),
        expect_fallback_tables: tuple[str, ...] = (),
    ) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            if foreign_keys:
                conn.execute("PRAGMA foreign_keys = ON;")
            conn.executescript(schema)
            for s in seed_stmts:
                conn.execute(s)
            conn.commit()
            mgr = ms.MaterializedViewManager(conn, dialect=ms.Dialect.SQLITE)
            # Some matrix views SUM non-STRICT columns (refused by default on
            # SQLite): opt in explicitly; results stay compared exactly.
            plan = mgr.register_view(
                f"CREATE VIEW mv_oj AS {view_sql};",
                accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"],
            )
            self.assertEqual(
                plan.strategy,
                ms.MaintenanceStrategy.GROUP_SCOPED_DELTA,
                f"{label}: expected Tier 2 GROUP_SCOPED_DELTA, got {plan.strategy}",
            )
            full_del = f"DELETE FROM {plan.backing_table_name};"
            for tbl in expect_scoped_tables:
                trigs = [t for t in plan.trigger_ddls if f"__{tbl}_a" in t]
                self.assertTrue(trigs, f"{label}: missing triggers for {tbl}")
                self.assertFalse(
                    any(full_del in t for t in trigs),
                    f"{label}: expected scoped trigger for {tbl}, got full refresh",
                )
            for tbl in expect_fallback_tables:
                trigs = [t for t in plan.trigger_ddls if f"__{tbl}_a" in t]
                self.assertTrue(trigs, f"{label}: missing triggers for {tbl}")
                self.assertTrue(
                    all(full_del in t for t in trigs),
                    f"{label}: expected full-refresh fallback trigger for {tbl}",
                )
            self.assertEqual(
                sorted(conn.execute("SELECT * FROM mv_oj").fetchall(), key=repr),
                sorted(conn.execute(view_sql).fetchall(), key=repr),
                f"{label}: initial mismatch",
            )
            for idx, op in enumerate(mut_stmts):
                conn.execute(op)
                conn.commit()
                mv_rows = sorted(conn.execute("SELECT * FROM mv_oj").fetchall(), key=repr)
                live_rows = sorted(conn.execute(view_sql).fetchall(), key=repr)
                self.assertEqual(
                    mv_rows,
                    live_rows,
                    f"{label} step {idx} ({op}): MV={mv_rows} LIVE={live_rows}",
                )
        finally:
            conn.close()

    def test_sqlite_left_join_parent_moves_children_between_matched_and_null_groups(self) -> None:
        schema = (
            "CREATE TABLE o (id INTEGER PRIMARY KEY, pid INTEGER, amt INTEGER NOT NULL);\n"
            "CREATE TABLE p (id INTEGER PRIMARY KEY, g TEXT);"
        )
        ops = [
            "DELETE FROM p WHERE id = 1",
            "INSERT INTO p VALUES (1, 'a')",
            "INSERT INTO p VALUES (2, 'b')",
            "UPDATE p SET g = 'c' WHERE id = 1",
            "UPDATE p SET id = 3 WHERE id = 2",
            "DELETE FROM p",
            "INSERT INTO p VALUES (1, 'a'), (2, 'b')",
            "DELETE FROM o WHERE id = 10",
            "INSERT INTO o VALUES (12, 99, 50)",
        ]
        self._assert_sqlite_outer_join(
            "left_join_group_by_p_g",
            schema,
            "SELECT p.g AS g, COUNT(*) AS cnt, SUM(o.amt) AS s FROM o LEFT JOIN p ON o.pid = p.id GROUP BY p.g",
            ["INSERT INTO p VALUES (1, 'a')", "INSERT INTO o VALUES (10, 1, 100), (11, 2, 200)"],
            ops,
        )
        self._assert_sqlite_outer_join(
            "left_join_coalesce_p_g",
            schema,
            "SELECT COALESCE(p.g, 'none') AS g, COUNT(*) AS cnt, SUM(o.amt) AS s "
            "FROM o LEFT JOIN p ON o.pid = p.id GROUP BY COALESCE(p.g, 'none')",
            ["INSERT INTO p VALUES (1, 'a')", "INSERT INTO o VALUES (10, 1, 100), (11, 2, 200)"],
            ops,
        )

    def test_sqlite_outer_join_mixed_sibling_chained_self_and_fk_cascades(self) -> None:
        schema_mix = (
            "CREATE TABLE o (id INTEGER PRIMARY KEY, k TEXT NOT NULL, pid INTEGER, amt INTEGER NOT NULL);\n"
            "CREATE TABLE p (id INTEGER PRIMARY KEY, g TEXT);"
        )
        mix_ops = [
            "DELETE FROM p WHERE id = 1",
            "INSERT INTO p VALUES (1, 'a')",
            "INSERT INTO p VALUES (2, 'b')",
            "UPDATE p SET g = 'c' WHERE id = 1",
            "UPDATE p SET id = 3 WHERE id = 2",
            "DELETE FROM p",
        ]
        self._assert_sqlite_outer_join(
            "left_join_mixed_o_k_p_g",
            schema_mix,
            "SELECT o.k AS k, p.g AS g, COUNT(*) AS cnt FROM o LEFT JOIN p ON o.pid = p.id GROUP BY o.k, p.g",
            ["INSERT INTO p VALUES (1, 'a')", "INSERT INTO o VALUES (10, 'k1', 1, 100), (11, 'k2', 2, 200)"],
            mix_ops,
        )
        self._assert_sqlite_outer_join(
            "left_join_coalesce_p_g_o_k",
            schema_mix,
            "SELECT COALESCE(p.g, o.k) AS grp, COUNT(*) AS cnt FROM o LEFT JOIN p ON o.pid = p.id GROUP BY COALESCE(p.g, o.k)",
            ["INSERT INTO p VALUES (1, 'a')", "INSERT INTO o VALUES (10, 'k1', 1, 100), (11, 'k2', 2, 200)"],
            mix_ops,
        )

        # Sibling LEFT JOINs: deleting p must NOT nullify q in COALESCE(p.g, q.label)
        self._assert_sqlite_outer_join(
            "sibling_left_joins_coalesce_p_q",
            "CREATE TABLE o (id INTEGER PRIMARY KEY, pid INTEGER, qid INTEGER);\n"
            "CREATE TABLE p (id INTEGER PRIMARY KEY, g TEXT);\n"
            "CREATE TABLE q (id INTEGER PRIMARY KEY, label TEXT);",
            "SELECT COALESCE(p.g, q.label) AS grp, COUNT(*) AS cnt "
            "FROM o LEFT JOIN p ON o.pid = p.id LEFT JOIN q ON o.qid = q.id "
            "GROUP BY COALESCE(p.g, q.label)",
            ["INSERT INTO p VALUES (1, 'pg1')", "INSERT INTO q VALUES (10, 'lbl1')", "INSERT INTO o VALUES (1, 1, 10)"],
            [
                "DELETE FROM p WHERE id = 1",
                "INSERT INTO p VALUES (1, 'pg1')",
                "DELETE FROM q WHERE id = 10",
                "DELETE FROM p WHERE id = 1",
                "INSERT INTO q VALUES (10, 'lbl2')",
            ],
        )

        # Chained LEFT JOIN: o -> p -> q grouped by q.label
        self._assert_sqlite_outer_join(
            "chained_left_join_o_p_q",
            "CREATE TABLE o (id INTEGER PRIMARY KEY, pid INTEGER);\n"
            "CREATE TABLE p (id INTEGER PRIMARY KEY, qid INTEGER);\n"
            "CREATE TABLE q (id INTEGER PRIMARY KEY, label TEXT);",
            "SELECT q.label AS lbl, COUNT(*) AS cnt "
            "FROM o LEFT JOIN p ON o.pid = p.id LEFT JOIN q ON p.qid = q.id GROUP BY q.label",
            ["INSERT INTO q VALUES (100, 'top')", "INSERT INTO p VALUES (1, 100)", "INSERT INTO o VALUES (10, 1), (11, 2)"],
            [
                "DELETE FROM p WHERE id = 1",
                "INSERT INTO p VALUES (1, 100)",
                "DELETE FROM q WHERE id = 100",
                "INSERT INTO q VALUES (100, 'new_top')",
                "UPDATE p SET qid = NULL WHERE id = 1",
                "UPDATE p SET qid = 100 WHERE id = 1",
            ],
        )

        # Dependent non-strict ON condition after LEFT JOIN fails closed safely on p while o stays scoped
        self._assert_sqlite_outer_join(
            "dependent_coalesce_on_after_left_join",
            "CREATE TABLE o (id INTEGER PRIMARY KEY, pid INTEGER, qid INTEGER);\n"
            "CREATE TABLE p (id INTEGER PRIMARY KEY, g TEXT, qid INTEGER);\n"
            "CREATE TABLE q (id INTEGER PRIMARY KEY, label TEXT);",
            "SELECT p.g AS g, q.label AS lbl, COUNT(*) AS cnt "
            "FROM o LEFT JOIN p ON o.pid = p.id "
            "INNER JOIN q ON COALESCE(p.qid, o.qid) = q.id "
            "GROUP BY p.g, q.label",
            ["INSERT INTO q VALUES (10, 'q10'), (20, 'q20')", "INSERT INTO p VALUES (1, 'a', 10)", "INSERT INTO o VALUES (1, 1, 20)"],
            ["DELETE FROM p WHERE id = 1", "INSERT INTO p VALUES (1, 'a', 10)"],
            expect_scoped_tables=("o",),
            expect_fallback_tables=("p",),
        )

        # Self LEFT JOIN: nodes n LEFT JOIN nodes p GROUP BY p.g (scoped) and GROUP BY n.g, p.g (self-loop fallback)
        self._assert_sqlite_outer_join(
            "self_left_join_p_g",
            "CREATE TABLE nodes (id INTEGER PRIMARY KEY, parent_id INTEGER, g TEXT);",
            "SELECT p.g AS pg, COUNT(*) AS cnt FROM nodes n LEFT JOIN nodes p ON n.parent_id = p.id GROUP BY p.g",
            ["INSERT INTO nodes VALUES (1, NULL, 'root'), (2, 1, 'child1'), (3, 1, 'child2')"],
            [
                "UPDATE nodes SET g = 'ROOT2' WHERE id = 1",
                "DELETE FROM nodes WHERE id = 1",
                "INSERT INTO nodes VALUES (1, NULL, 'reborn')",
                "UPDATE nodes SET parent_id = 2 WHERE id = 3",
            ],
        )
        self._assert_sqlite_outer_join(
            "self_left_join_both_n_g_and_p_g_with_self_loop",
            "CREATE TABLE nodes (id INTEGER PRIMARY KEY, parent_id INTEGER, g TEXT);",
            "SELECT n.g AS ng, p.g AS pg, COUNT(*) AS cnt FROM nodes n LEFT JOIN nodes p ON n.parent_id = p.id GROUP BY n.g, p.g",
            ["INSERT INTO nodes VALUES (1, 1, 'loop'), (2, 1, 'child1'), (3, NULL, 'root')"],
            [
                "UPDATE nodes SET g = 'loop_v2' WHERE id = 1",
                "UPDATE nodes SET g = g || '_all'",
                "DELETE FROM nodes WHERE id = 1",
                "INSERT INTO nodes VALUES (1, 1, 'reborn')",
            ],
            expect_fallback_tables=("nodes",),
        )
        self._assert_sqlite_outer_join(
            "multi_alias_same_nullable_table_in_group_by",
            "CREATE TABLE o (id INTEGER PRIMARY KEY, p1 INTEGER, p2 INTEGER);\n"
            "CREATE TABLE p (id INTEGER PRIMARY KEY, pg TEXT);",
            "SELECT p1t.pg AS g1, p2t.pg AS g2, COUNT(*) AS cnt "
            "FROM o LEFT JOIN p p1t ON o.p1 = p1t.id LEFT JOIN p p2t ON o.p2 = p2t.id "
            "GROUP BY p1t.pg, p2t.pg",
            ["INSERT INTO p VALUES (1, 'A')", "INSERT INTO o VALUES (10, 1, 1)"],
            ["UPDATE p SET pg = 'B' WHERE id = 1", "DELETE FROM p WHERE id = 1", "INSERT INTO p VALUES (1, 'C')"],
            expect_scoped_tables=("o",),
            expect_fallback_tables=("p",),
        )

        # Foreign-key cascades (ON DELETE SET NULL, ON DELETE CASCADE, ON UPDATE CASCADE)
        self._assert_sqlite_outer_join(
            "fk_on_delete_set_null_mixed_group",
            "CREATE TABLE p (id INTEGER PRIMARY KEY, g TEXT);\n"
            "CREATE TABLE o (id INTEGER PRIMARY KEY, k TEXT NOT NULL, pid INTEGER REFERENCES p(id) ON DELETE SET NULL);",
            "SELECT o.k AS k, p.g AS g, COUNT(*) AS cnt FROM o LEFT JOIN p ON o.pid = p.id GROUP BY o.k, p.g",
            ["INSERT INTO p VALUES (1, 'a')", "INSERT INTO o VALUES (10, 'k1', 1)"],
            ["DELETE FROM p WHERE id = 1", "INSERT INTO p VALUES (2, 'b')", "UPDATE o SET pid = 2 WHERE id = 10"],
            foreign_keys=True,
        )
        self._assert_sqlite_outer_join(
            "fk_on_delete_and_update_cascade_mixed_group",
            "CREATE TABLE p (id INTEGER PRIMARY KEY, g TEXT);\n"
            "CREATE TABLE o (id INTEGER PRIMARY KEY, k TEXT NOT NULL, pid INTEGER REFERENCES p(id) ON DELETE CASCADE ON UPDATE CASCADE);",
            "SELECT o.k AS k, p.g AS g, COUNT(*) AS cnt FROM o LEFT JOIN p ON o.pid = p.id GROUP BY o.k, p.g",
            ["INSERT INTO p VALUES (1, 'a')", "INSERT INTO o VALUES (10, 'k1', 1)"],
            ["UPDATE p SET id = 3, g = 'new_g' WHERE id = 1", "DELETE FROM p WHERE id = 3"],
            foreign_keys=True,
        )

    def test_sqlite_unqualified_quoted_keyword_subquery_and_shared_col_edge_cases(self) -> None:
        # Unqualified GROUP BY columns in multi-table join must not shadow inner EXISTS
        self._assert_sqlite_outer_join(
            "unqualified_group_by_in_left_join",
            "CREATE TABLE o (id INTEGER PRIMARY KEY, k TEXT NOT NULL, pid INTEGER);\n"
            "CREATE TABLE p (id INTEGER PRIMARY KEY, grp TEXT);",
            "SELECT grp, k, COUNT(*) AS cnt FROM o LEFT JOIN p ON o.pid = p.id GROUP BY grp, k",
            ["INSERT INTO p VALUES (1, 'a'), (2, 'b')", "INSERT INTO o VALUES (10, 'k1', 1), (11, 'k2', 2)"],
            ["INSERT INTO o VALUES (12, 'k3', 1)", "DELETE FROM p WHERE id = 1", "INSERT INTO p VALUES (1, 'a')"],
        )

        # Quoted reserved-keyword table and column names
        self._assert_sqlite_outer_join(
            "quoted_reserved_identifiers_in_left_join",
            'CREATE TABLE "order" (id INTEGER PRIMARY KEY, pid INTEGER, "group" TEXT);\n'
            'CREATE TABLE p (id INTEGER PRIMARY KEY, "select" TEXT);',
            'SELECT "order"."group" AS og, p."select" AS ps, COUNT(*) AS cnt '
            'FROM "order" LEFT JOIN p ON "order".pid = p.id '
            'GROUP BY "order"."group", p."select"',
            ['INSERT INTO p VALUES (1, \'s1\')', 'INSERT INTO "order" VALUES (10, 1, \'g1\')'],
            ["DELETE FROM p WHERE id = 1", "INSERT INTO p VALUES (1, 's2')", 'INSERT INTO "order" VALUES (11, 2, \'g2\')'],
        )

        # Keyword-named columns (text, "end") referenced inside CAST / CASE expressions
        self._assert_sqlite_outer_join(
            "keyword_named_columns_with_cast_and_case",
            'CREATE TABLE o (id INTEGER PRIMARY KEY, pid INTEGER);\n'
            'CREATE TABLE p (id INTEGER PRIMARY KEY, text TEXT, "end" TEXT);',
            'SELECT CAST(p.text AS TEXT) AS ct, CASE WHEN p."end" IS NULL THEN \'x\' ELSE p."end" END AS ke, COUNT(*) AS cnt '
            'FROM o LEFT JOIN p ON o.pid = p.id '
            'GROUP BY CAST(p.text AS TEXT), CASE WHEN p."end" IS NULL THEN \'x\' ELSE p."end" END',
            ["INSERT INTO p VALUES (1, 't1', 'e1')", "INSERT INTO o VALUES (10, 1), (11, 2)"],
            ["DELETE FROM p WHERE id = 1", "INSERT INTO p VALUES (1, 't2', 'e2')"],
            expect_scoped_tables=("o", "p"),
        )

        # Subqueries in WHERE, HAVING, SELECT list, and JOIN ON clauses fail closed on referenced table
        self._assert_sqlite_outer_join(
            "where_scalar_subquery_on_joined_table",
            "CREATE TABLE o (id INTEGER PRIMARY KEY, pid INTEGER, amt INTEGER);\n"
            "CREATE TABLE p (id INTEGER PRIMARY KEY, g TEXT, val INTEGER);",
            "SELECT p.g AS g, COUNT(*) AS cnt "
            "FROM o LEFT JOIN p ON o.pid = p.id "
            "WHERE o.amt > (SELECT MIN(val) FROM p) GROUP BY p.g",
            ["INSERT INTO p VALUES (1, 'a', 50), (2, 'b', 50)", "INSERT INTO o VALUES (1, 1, 100), (2, 2, 100), (3, 2, 20)"],
            ["INSERT INTO p VALUES (3, 'c', 10)", "DELETE FROM p WHERE id = 3"],
            expect_fallback_tables=("p",),
        )
        self._assert_sqlite_outer_join(
            "having_subquery_on_joined_table",
            "CREATE TABLE o (id INTEGER PRIMARY KEY, pid INTEGER);\n"
            "CREATE TABLE p (id INTEGER PRIMARY KEY, g TEXT, val INTEGER);",
            "SELECT p.g AS g, COUNT(*) AS cnt "
            "FROM o LEFT JOIN p ON o.pid = p.id "
            "GROUP BY p.g HAVING COUNT(*) >= (SELECT MAX(val) FROM p)",
            ["INSERT INTO p VALUES (1, 'a', 1), (2, 'b', 1)", "INSERT INTO o VALUES (10, 1), (11, 1), (12, 2)"],
            ["INSERT INTO p VALUES (3, 'c', 5)", "DELETE FROM p WHERE id = 3"],
            expect_fallback_tables=("p",),
        )
        self._assert_sqlite_outer_join(
            "select_list_subquery_on_joined_table",
            "CREATE TABLE o (id INTEGER PRIMARY KEY, pid INTEGER);\n"
            "CREATE TABLE p (id INTEGER PRIMARY KEY, g TEXT, bonus INTEGER);",
            "SELECT p.g AS g, COUNT(*) AS cnt, (SELECT MAX(bonus) FROM p) AS max_b "
            "FROM o LEFT JOIN p ON o.pid = p.id GROUP BY p.g",
            ["INSERT INTO p VALUES (1, 'a', 10), (2, 'b', 5)", "INSERT INTO o VALUES (10, 1), (11, 2)"],
            ["INSERT INTO p VALUES (3, 'c', 99)", "DELETE FROM p WHERE id = 3"],
            expect_fallback_tables=("p",),
        )
        self._assert_sqlite_outer_join(
            "own_on_subquery_on_joined_table",
            "CREATE TABLE o (id INTEGER PRIMARY KEY, pid INTEGER, amt INTEGER);\n"
            "CREATE TABLE p (id INTEGER PRIMARY KEY, g TEXT, thresh INTEGER);",
            "SELECT p.g AS g, COUNT(*) AS cnt "
            "FROM o LEFT JOIN p ON o.pid = p.id AND o.amt > (SELECT COALESCE(MAX(p2.thresh), 0) FROM p p2) "
            "GROUP BY p.g",
            ["INSERT INTO p VALUES (1, 'a', 10)", "INSERT INTO o VALUES (10, 1, 50), (11, 9, 50)"],
            ["INSERT INTO p VALUES (2, 'b', 200)", "DELETE FROM p WHERE id = 2"],
            expect_fallback_tables=("p",),
        )
        self._assert_sqlite_outer_join(
            "later_on_subquery_on_joined_table",
            "CREATE TABLE o (id INTEGER PRIMARY KEY, pid INTEGER, amt INTEGER, ok TEXT);\n"
            "CREATE TABLE p (pid_pk INTEGER PRIMARY KEY, qid INTEGER, thresh INTEGER, pg TEXT);\n"
            "CREATE TABLE q (qid_pk INTEGER PRIMARY KEY, qg TEXT);",
            "SELECT o.ok, p.pg, q.qg, COUNT(*) AS cnt "
            "FROM o LEFT JOIN p ON o.pid = p.pid_pk "
            "LEFT JOIN q ON p.qid = q.qid_pk AND o.amt > COALESCE((SELECT thresh FROM p WHERE pg = 'P2'), 0) "
            "GROUP BY o.ok, p.pg, q.qg",
            [
                "INSERT INTO q VALUES (10, 'Q1')",
                "INSERT INTO p VALUES (1, 10, 5, 'P1')",
                "INSERT INTO o VALUES (100, 1, 50, 'O1')",
            ],
            ["INSERT INTO p VALUES (2, 10, 1000, 'P2')", "DELETE FROM p WHERE pid_pk = 2"],
            expect_fallback_tables=("p",),
        )

        # Shared unprojected column name (o.g projected, p.g unprojected in GROUP BY)
        self._assert_sqlite_outer_join(
            "shared_column_name_unprojected_group_by",
            "CREATE TABLE o (id INTEGER PRIMARY KEY, pid INTEGER, g TEXT);\n"
            "CREATE TABLE p (id INTEGER PRIMARY KEY, g TEXT);",
            "SELECT o.g AS og, COUNT(*) AS cnt FROM o LEFT JOIN p ON o.pid = p.id GROUP BY o.g, p.g",
            ["INSERT INTO p VALUES (1, 'p1')", "INSERT INTO o VALUES (10, 1, 'o1')"],
            ["UPDATE p SET g = 'p2' WHERE id = 1", "DELETE FROM p WHERE id = 1", "INSERT INTO p VALUES (1, 'p3')"],
        )

    def test_sqlite_right_and_full_outer_join_scoping(self) -> None:
        if sqlite3.sqlite_version_info < (3, 39, 0):
            self.skipTest("RIGHT/FULL OUTER JOIN requires SQLite >= 3.39.0")
        schema = (
            "CREATE TABLE o (id INTEGER PRIMARY KEY, pid INTEGER, g TEXT);\n"
            "CREATE TABLE p (id INTEGER PRIMARY KEY, name TEXT);"
        )
        self._assert_sqlite_outer_join(
            "right_join_group_by_o_g",
            schema,
            "SELECT o.g AS og, COUNT(*) AS cnt FROM o RIGHT JOIN p ON o.pid = p.id GROUP BY o.g",
            ["INSERT INTO p VALUES (1, 'p1'), (2, 'p2')", "INSERT INTO o VALUES (10, 1, 'x')"],
            [
                "DELETE FROM o WHERE id = 10",
                "INSERT INTO o VALUES (10, 1, 'x')",
                "INSERT INTO p VALUES (3, 'p3')",
                "DELETE FROM p WHERE id = 2",
                "UPDATE o SET g = 'y' WHERE id = 10",
            ],
        )
        self._assert_sqlite_outer_join(
            "full_outer_join_coalesce_o_g_p_name",
            schema,
            "SELECT COALESCE(o.g, p.name) AS grp, COUNT(*) AS cnt "
            "FROM o FULL OUTER JOIN p ON o.pid = p.id GROUP BY COALESCE(o.g, p.name)",
            ["INSERT INTO p VALUES (1, 'p1'), (2, 'p2')", "INSERT INTO o VALUES (10, 1, 'x'), (11, 9, 'z')"],
            [
                "DELETE FROM o WHERE id = 10",
                "INSERT INTO o VALUES (10, 1, 'x')",
                "DELETE FROM p WHERE id = 1",
                "INSERT INTO p VALUES (1, 'p1')",
                "DELETE FROM p",
            ],
        )
        # RIGHT JOIN + LEFT JOIN: deleting o must NOT nullify q
        self._assert_sqlite_outer_join(
            "right_join_then_left_join_coalesce",
            "CREATE TABLE o (id INTEGER PRIMARY KEY, pid INTEGER, g TEXT);\n"
            "CREATE TABLE p (id INTEGER PRIMARY KEY, qid INTEGER);\n"
            "CREATE TABLE q (id INTEGER PRIMARY KEY, label TEXT);",
            "SELECT COALESCE(o.g, q.label) AS grp, COUNT(*) AS cnt "
            "FROM o RIGHT JOIN p ON o.pid = p.id LEFT JOIN q ON p.qid = q.id "
            "GROUP BY COALESCE(o.g, q.label)",
            ["INSERT INTO q VALUES (100, 'L1')", "INSERT INTO p VALUES (1, 100)", "INSERT INTO o VALUES (10, 1, 'x')"],
            ["DELETE FROM o WHERE id = 10", "INSERT INTO o VALUES (10, 1, 'x')", "DELETE FROM q WHERE id = 100"],
        )
        # LEFT JOIN + RIGHT JOIN: deleting p nullifies BOTH o and p
        self._assert_sqlite_outer_join(
            "left_join_then_right_join",
            "CREATE TABLE o (id INTEGER PRIMARY KEY, pid INTEGER, ok TEXT);\n"
            "CREATE TABLE p (id INTEGER PRIMARY KEY, qid INTEGER, pg TEXT);\n"
            "CREATE TABLE q (id INTEGER PRIMARY KEY, label TEXT);",
            "SELECT o.ok AS ok, p.pg AS pg, q.label AS lbl, COUNT(*) AS cnt "
            "FROM o LEFT JOIN p ON o.pid = p.id RIGHT JOIN q ON p.qid = q.id "
            "GROUP BY o.ok, p.pg, q.label",
            ["INSERT INTO q VALUES (100, 'L1')", "INSERT INTO p VALUES (1, 100, 'P1')", "INSERT INTO o VALUES (10, 1, 'O1')"],
            ["DELETE FROM p WHERE id = 1", "INSERT INTO p VALUES (1, 100, 'P1')"],
        )
        # INNER JOIN / CROSS JOIN upstream of RIGHT JOIN and 3-table FULL OUTER JOIN
        inner_cross_schema = (
            "CREATE TABLE o (id INTEGER PRIMARY KEY, pid INTEGER, ok TEXT);\n"
            "CREATE TABLE q (id INTEGER PRIMARY KEY, oid INTEGER, qid INTEGER, qg TEXT);\n"
            "CREATE TABLE p (id INTEGER PRIMARY KEY, pg TEXT);"
        )
        self._assert_sqlite_outer_join(
            "inner_join_before_right_join",
            inner_cross_schema,
            "SELECT o.ok, p.pg, q.qg, COUNT(*) AS cnt "
            "FROM o INNER JOIN q ON o.id = q.oid RIGHT JOIN p ON o.pid = p.id "
            "GROUP BY o.ok, p.pg, q.qg",
            ["INSERT INTO p VALUES (1, 'P1')", "INSERT INTO o VALUES (10, 1, 'O1')", "INSERT INTO q VALUES (100, 10, 1, 'Q1')"],
            ["DELETE FROM q WHERE id = 100", "INSERT INTO q VALUES (100, 10, 1, 'Q1')"],
            expect_scoped_tables=("o", "q", "p"),
        )
        self._assert_sqlite_outer_join(
            "cross_join_before_right_join",
            inner_cross_schema,
            "SELECT o.ok, p.pg, q.qg, COUNT(*) AS cnt "
            "FROM o CROSS JOIN q RIGHT JOIN p ON o.pid = p.id "
            "GROUP BY o.ok, p.pg, q.qg",
            ["INSERT INTO p VALUES (1, 'P1')", "INSERT INTO o VALUES (10, 1, 'O1')", "INSERT INTO q VALUES (100, 10, 1, 'Q1')"],
            ["DELETE FROM q WHERE id = 100", "INSERT INTO q VALUES (100, 10, 1, 'Q1')"],
            expect_scoped_tables=("o", "q", "p"),
        )
        self._assert_sqlite_outer_join(
            "cross_join_before_full_outer_join",
            inner_cross_schema,
            "SELECT o.ok, q.qg, p.pg, COUNT(*) AS cnt "
            "FROM o CROSS JOIN q FULL OUTER JOIN p ON q.qid = p.id "
            "GROUP BY o.ok, q.qg, p.pg",
            ["INSERT INTO p VALUES (1, 'P1')", "INSERT INTO o VALUES (10, 1, 'O1')", "INSERT INTO q VALUES (100, 10, 1, 'Q1')"],
            ["DELETE FROM o WHERE id = 10", "INSERT INTO o VALUES (10, 1, 'O1')"],
            expect_fallback_tables=("o", "q", "p"),
        )
        self._assert_sqlite_outer_join(
            "inner_join_before_full_outer_join",
            inner_cross_schema,
            "SELECT o.ok, q.qg, p.pg, COUNT(*) AS cnt "
            "FROM o INNER JOIN q ON o.id = q.oid FULL OUTER JOIN p ON o.pid = p.id "
            "GROUP BY o.ok, q.qg, p.pg",
            ["INSERT INTO p VALUES (1, 'P1')", "INSERT INTO o VALUES (10, 1, 'O1')", "INSERT INTO q VALUES (100, 10, 1, 'Q1')"],
            ["DELETE FROM q WHERE id = 100", "INSERT INTO q VALUES (100, 10, 1, 'Q1')"],
            expect_fallback_tables=("o", "q", "p"),
        )

    def test_postgres_and_mysql_outer_join_codegen_contracts(self) -> None:
        # 1. PostgreSQL: uppercase unquoted aliases/columns must not get erroneously quoted
        pg_schemas = {
            "o": ms.TableSchema("o", {
                "id": ms.ColumnDef("id", "INTEGER", not_null=True, primary_key=True),
                "pid": ms.ColumnDef("pid", "INTEGER"),
                "ok": ms.ColumnDef("ok", "TEXT"),
                "amt": ms.ColumnDef("amt", "INTEGER", not_null=True),
            }),
            "p": ms.TableSchema("p", {
                "id": ms.ColumnDef("id", "SERIAL", not_null=True, primary_key=True),
                "pg": ms.ColumnDef("pg", "TEXT"),
                "num": ms.ColumnDef("num", "INTEGER"),
                "arr": ms.ColumnDef("arr", "INTEGER[]"),
                "mood": ms.ColumnDef("mood", "USER-DEFINED"),
            }),
        }

        def _compile(view_sql: str, dialect: ms.Dialect = ms.Dialect.POSTGRES) -> ms.MaterializedViewPlan:
            views = ms.parse_view_definitions(
                view_sql,
                known_tables=set(pg_schemas.keys()),
                dialect=dialect,
            )
            return ms.IncrementalViewCompiler(
                pg_schemas,
                views[0],
                dialect=dialect,
                ignore_limitations=(dialect == ms.Dialect.MYSQL),
            ).compile()

        plan_upper = _compile(
            "CREATE VIEW mv_u AS SELECT O.ok, P.pg, COUNT(*) AS cnt "
            "FROM o O LEFT JOIN p P ON O.pid = P.id GROUP BY O.ok, P.pg;"
        )
        trig_sql = "\n".join(plan_upper.trigger_ddls)
        self.assertNotIn('"O".', trig_sql)
        self.assertNotIn('"P".', trig_sql)

        # 2. PostgreSQL: SERIAL column projected/grouped becomes nullable INTEGER in backing table
        plan_serial = _compile(
            "CREATE VIEW mv_ser AS SELECT p.id AS pid_out, COUNT(*) AS cnt "
            "FROM o LEFT JOIN p ON o.pid = p.id GROUP BY p.id;"
        )
        self.assertNotIn("SERIAL", plan_serial.backing_table_ddl.upper())
        self.assertIn("INTEGER", plan_serial.backing_table_ddl.upper())

        # 3. PostgreSQL: unprojected & whitespace-mismatched expressions infer native types (not TEXT)
        plan_unproj = _compile(
            "CREATE VIEW mv_unp AS SELECT COUNT(*) AS cnt, SUM(o.amt) AS s "
            "FROM o LEFT JOIN p ON o.pid = p.id GROUP BY ABS(p.num);"
        )
        self.assertIn("__mv_grp_0 INTEGER", plan_unproj.backing_table_ddl)
        plan_ws = _compile(
            "CREATE VIEW mv_ws AS SELECT COALESCE(p.num, 0) AS x, SUM(o.amt) AS s "
            "FROM o LEFT JOIN p ON o.pid = p.id GROUP BY COALESCE(p.num,0);"
        )
        self.assertNotIn("__mv_grp_0", plan_ws.backing_table_ddl)

        # 4. PostgreSQL: boolean/comparison GROUP BY keys are parenthesized and typed BOOLEAN
        plan_bool = _compile(
            "CREATE VIEW mv_b AS SELECT p.num > 0 AS pos, p.num IS NULL AS isn, COUNT(*) AS cnt "
            "FROM o LEFT JOIN p ON o.pid = p.id GROUP BY p.num > 0, p.num IS NULL;"
        )
        self.assertIn("pos BOOLEAN", plan_bool.backing_table_ddl)
        self.assertIn("isn BOOLEAN", plan_bool.backing_table_ddl)
        bool_trigs = "\n".join(plan_bool.trigger_ddls)
        self.assertIn("(p.num > 0) = ANY", bool_trigs)
        self.assertIn("(p.num IS NULL) = ANY", bool_trigs)

        # 5. PostgreSQL: ARRAY group key uses IN (SELECT ...) instead of forbidden ARRAY(SELECT ...)
        plan_arr = _compile(
            "CREATE VIEW mv_arr AS SELECT p.arr AS arr, COUNT(*) AS cnt "
            "FROM o LEFT JOIN p ON o.pid = p.id GROUP BY p.arr;"
        )
        arr_trigs = "\n".join(plan_arr.trigger_ddls)
        self.assertNotIn("ARRAY(SELECT", arr_trigs)
        self.assertIn("IN (SELECT __mv_kset.__mv_k0", arr_trigs)

        # 6. PostgreSQL: USER-DEFINED enum inside COALESCE fails closed on p
        plan_enum = _compile(
            "CREATE VIEW mv_enum AS SELECT COALESCE(p.mood, 'sad') AS m, COUNT(*) AS cnt "
            "FROM o LEFT JOIN p ON o.pid = p.id GROUP BY COALESCE(p.mood, 'sad');"
        )
        p_enum_trigs = [t for t in plan_enum.trigger_ddls if "__p_" in t]
        self.assertTrue(any(f"DELETE FROM {plan_enum.backing_table_name};" in t for t in p_enum_trigs))

        # 7. PostgreSQL: schema-qualified tables preserved in inner join graph
        plan_schema = _compile(
            "CREATE VIEW mv_sch AS SELECT o.ok, p.pg, COUNT(*) AS cnt "
            "FROM sales.o o LEFT JOIN sales.p p ON o.pid = p.id GROUP BY o.ok, p.pg;"
        )
        self.assertIn("sales.p AS __mv_j_1", "\n".join(plan_schema.trigger_ddls))

        # 8. MySQL: grouped FULL OUTER JOIN is explicitly rejected rather than emitting invalid SQL
        with self.assertRaises(ms.UnsupportedMaterializedViewError):
            _compile(
                "CREATE VIEW mv_my_full AS SELECT o.ok, p.pg, COUNT(*) AS cnt "
                "FROM o FULL OUTER JOIN p ON o.pid = p.id GROUP BY o.ok, p.pg;",
                dialect=ms.Dialect.MYSQL,
            )

        # 9. MySQL: `||` under PIPES_AS_CONCAT must not be inferred as BOOLEAN/INTEGER
        plan_my_pipe = _compile(
            "CREATE VIEW mv_my_pipe AS SELECT o.ok || ':' || COALESCE(p.pg, 'none') AS tag, COUNT(*) AS cnt "
            "FROM o LEFT JOIN p ON o.pid = p.id GROUP BY o.ok || ':' || COALESCE(p.pg, 'none');",
            dialect=ms.Dialect.MYSQL,
        )
        self.assertIn("tag VARCHAR", plan_my_pipe.backing_table_ddl)

    def _run_native_outer_join_matrix(self, dsn: str, dialect: ms.Dialect) -> None:
        eng = sa.create_engine(_engine_url_for_dialect(dsn, dialect))
        is_pg = dialect == ms.Dialect.POSTGRES
        cases: list[tuple[str, tuple[str, ...], list[str], list[str], str, list[str]]] = [
            (
                "mv_oj_pg_g",
                ("oj_o", "oj_p"),
                [
                    "CREATE TABLE oj_p (id INTEGER PRIMARY KEY, g VARCHAR(32))",
                    "CREATE TABLE oj_o (id INTEGER PRIMARY KEY, pid INTEGER, amt INTEGER NOT NULL)",
                ],
                ["INSERT INTO oj_p VALUES (1, 'a')", "INSERT INTO oj_o VALUES (10, 1, 100), (11, 2, 200)"],
                "SELECT p.g AS g, COUNT(*) AS cnt, SUM(o.amt) AS s "
                "FROM oj_o o LEFT JOIN oj_p p ON o.pid = p.id GROUP BY p.g",
                [
                    "DELETE FROM oj_p WHERE id = 1",
                    "INSERT INTO oj_p VALUES (1, 'a')",
                    "INSERT INTO oj_p VALUES (2, 'b')",
                    "UPDATE oj_p SET g = 'c' WHERE id = 1",
                    "UPDATE oj_p SET id = 3 WHERE id = 2",
                    "DELETE FROM oj_p",
                ],
            ),
            (
                "mv_oj_coal",
                ("oj_o", "oj_p"),
                [
                    "CREATE TABLE oj_p (id INTEGER PRIMARY KEY, g VARCHAR(32))",
                    "CREATE TABLE oj_o (id INTEGER PRIMARY KEY, k VARCHAR(32) NOT NULL, pid INTEGER)",
                ],
                ["INSERT INTO oj_p VALUES (1, 'a')", "INSERT INTO oj_o VALUES (10, 'k1', 1), (11, 'k2', 2)"],
                "SELECT COALESCE(p.g, o.k) AS grp, COUNT(*) AS cnt "
                "FROM oj_o o LEFT JOIN oj_p p ON o.pid = p.id GROUP BY COALESCE(p.g, o.k)",
                [
                    "DELETE FROM oj_p WHERE id = 1",
                    "INSERT INTO oj_p VALUES (1, 'a')",
                    "INSERT INTO oj_p VALUES (2, 'b')",
                    "DELETE FROM oj_p",
                ],
            ),
            (
                "mv_oj_abs",
                ("oj_o", "oj_p"),
                [
                    "CREATE TABLE oj_p (id SERIAL PRIMARY KEY, num INTEGER)" if is_pg
                    else "CREATE TABLE oj_p (id INTEGER PRIMARY KEY, num INTEGER)",
                    "CREATE TABLE oj_o (id INTEGER PRIMARY KEY, pid INTEGER)",
                ],
                ["INSERT INTO oj_p (id, num) VALUES (1, -5)", "INSERT INTO oj_o VALUES (10, 1), (11, 2)"],
                "SELECT ABS(p.num) AS an, COUNT(*) AS cnt "
                "FROM oj_o o LEFT JOIN oj_p p ON o.pid = p.id GROUP BY ABS(p.num)",
                [
                    "DELETE FROM oj_p WHERE id = 1",
                    "INSERT INTO oj_p (id, num) VALUES (1, -5)",
                    "INSERT INTO oj_p (id, num) VALUES (2, -9)",
                    "DELETE FROM oj_p",
                ],
            ),
            (
                "mv_oj_self",
                ("oj_nodes",),
                ["CREATE TABLE oj_nodes (id INTEGER PRIMARY KEY, parent_id INTEGER, g VARCHAR(32))"],
                ["INSERT INTO oj_nodes VALUES (1, NULL, 'root'), (2, 1, 'c1'), (3, 1, 'c2')"],
                "SELECT n.g AS ng, p.g AS pg, COUNT(*) AS cnt "
                "FROM oj_nodes n LEFT JOIN oj_nodes p ON n.parent_id = p.id GROUP BY n.g, p.g",
                [
                    "UPDATE oj_nodes SET g = 'ROOT2' WHERE id = 1",
                    "UPDATE oj_nodes SET g = CONCAT(g, '_v2')",
                    "DELETE FROM oj_nodes WHERE id = 1",
                    "INSERT INTO oj_nodes VALUES (1, NULL, 'reborn')",
                ],
            ),
            (
                "mv_oj_sib",
                ("oj_o", "oj_p", "oj_q"),
                [
                    "CREATE TABLE oj_p (id INTEGER PRIMARY KEY, g VARCHAR(32))",
                    "CREATE TABLE oj_q (id INTEGER PRIMARY KEY, label VARCHAR(32))",
                    "CREATE TABLE oj_o (id INTEGER PRIMARY KEY, pid INTEGER, qid INTEGER)",
                ],
                ["INSERT INTO oj_p VALUES (1, 'pg1')", "INSERT INTO oj_q VALUES (10, 'lbl1')", "INSERT INTO oj_o VALUES (1, 1, 10)"],
                "SELECT COALESCE(p.g, q.label) AS grp, COUNT(*) AS cnt "
                "FROM oj_o o LEFT JOIN oj_p p ON o.pid = p.id LEFT JOIN oj_q q ON o.qid = q.id "
                "GROUP BY COALESCE(p.g, q.label)",
                ["DELETE FROM oj_p WHERE id = 1", "INSERT INTO oj_p VALUES (1, 'pg1')", "DELETE FROM oj_q WHERE id = 10"],
            ),
            (
                "mv_oj_rj",
                ("oj_o", "oj_p"),
                [
                    "CREATE TABLE oj_p (id INTEGER PRIMARY KEY, name VARCHAR(32))",
                    "CREATE TABLE oj_o (id INTEGER PRIMARY KEY, pid INTEGER, g VARCHAR(32))",
                ],
                ["INSERT INTO oj_p VALUES (1, 'p1'), (2, 'p2')", "INSERT INTO oj_o VALUES (10, 1, 'x')"],
                "SELECT o.g AS og, COUNT(*) AS cnt "
                "FROM oj_o o RIGHT JOIN oj_p p ON o.pid = p.id GROUP BY o.g",
                ["DELETE FROM oj_o WHERE id = 10", "INSERT INTO oj_o VALUES (10, 1, 'x')", "INSERT INTO oj_p VALUES (3, 'p3')"],
            ),
        ]
        if is_pg:
            cases.extend(
                [
                    (
                        "mv_oj_full",
                        ("oj_o", "oj_p"),
                        [
                            "CREATE TABLE oj_p (id INTEGER PRIMARY KEY, name VARCHAR(32))",
                            "CREATE TABLE oj_o (id INTEGER PRIMARY KEY, pid INTEGER, g VARCHAR(32))",
                        ],
                        ["INSERT INTO oj_p VALUES (1, 'p1'), (2, 'p2')", "INSERT INTO oj_o VALUES (10, 1, 'x'), (11, 9, 'z')"],
                        "SELECT COALESCE(o.g, p.name) AS grp, COUNT(*) AS cnt "
                        "FROM oj_o o FULL OUTER JOIN oj_p p ON o.pid = p.id GROUP BY COALESCE(o.g, p.name)",
                        ["DELETE FROM oj_o WHERE id = 10", "INSERT INTO oj_o VALUES (10, 1, 'x')", "DELETE FROM oj_p WHERE id = 1"],
                    ),
                    (
                        "mv_oj_fk",
                        ("oj_o", "oj_p"),
                        [
                            "CREATE TABLE oj_p (id INTEGER PRIMARY KEY, g VARCHAR(32))",
                            "CREATE TABLE oj_o (id INTEGER PRIMARY KEY, k VARCHAR(32) NOT NULL, pid INTEGER REFERENCES oj_p(id) ON DELETE SET NULL)",
                        ],
                        ["INSERT INTO oj_p VALUES (1, 'a')", "INSERT INTO oj_o VALUES (10, 'k1', 1)"],
                        "SELECT o.k AS k, p.g AS g, COUNT(*) AS cnt "
                        "FROM oj_o o LEFT JOIN oj_p p ON o.pid = p.id GROUP BY o.k, p.g",
                        ["DELETE FROM oj_p WHERE id = 1", "INSERT INTO oj_p VALUES (2, 'b')", "UPDATE oj_o SET pid = 2 WHERE id = 10"],
                    ),
                    (
                        "mv_oj_pg_expr_bool_upper",
                        ("oj_o", "oj_p"),
                        [
                            "CREATE TABLE oj_p (id SERIAL PRIMARY KEY, num INTEGER, g VARCHAR(32))",
                            "CREATE TABLE oj_o (id INTEGER PRIMARY KEY, pid INTEGER, amt INTEGER NOT NULL)",
                        ],
                        [
                            "INSERT INTO oj_p (id, num, g) VALUES (1, 5, 'a'), (2, -3, 'b')",
                            "INSERT INTO oj_o VALUES (10, 1, 100), (11, 2, 200), (12, 3, 50)",
                        ],
                        "SELECT P.num > 0 AS pos, P.num IS NULL AS isn, COUNT(*) AS cnt, SUM(O.amt) AS s "
                        "FROM oj_o O LEFT JOIN oj_p P ON O.pid = P.id GROUP BY P.num > 0, P.num IS NULL",
                        [
                            "UPDATE oj_p SET num = -num",
                            "DELETE FROM oj_p WHERE id IN (1, 2)",
                            "INSERT INTO oj_p (id, num, g) VALUES (1, 10, 'a'), (3, -2, 'c')",
                        ],
                    ),
                    (
                        "mv_oj_pg_unproj_abs_serial",
                        ("oj_o", "oj_p"),
                        [
                            "CREATE TABLE oj_p (id SERIAL PRIMARY KEY, num INTEGER)",
                            "CREATE TABLE oj_o (id INTEGER PRIMARY KEY, pid INTEGER, amt INTEGER NOT NULL)",
                        ],
                        [
                            "INSERT INTO oj_p (id, num) VALUES (1, -7), (2, 7)",
                            "INSERT INTO oj_o VALUES (10, 1, 10), (11, 2, 20), (12, 9, 30)",
                        ],
                        "SELECT COUNT(*) AS cnt, SUM(o.amt) AS s "
                        "FROM oj_o o LEFT JOIN oj_p p ON o.pid = p.id GROUP BY ABS(p.num)",
                        [
                            "DELETE FROM oj_p WHERE id = 1",
                            "INSERT INTO oj_p (id, num) VALUES (9, -7)",
                            "DELETE FROM oj_p",
                        ],
                    ),
                    (
                        "mv_oj_pg_inner_right",
                        ("oj_o", "oj_q", "oj_p"),
                        [
                            "CREATE TABLE oj_p (id INTEGER PRIMARY KEY, pg VARCHAR(32))",
                            "CREATE TABLE oj_o (id INTEGER PRIMARY KEY, pid INTEGER, ok VARCHAR(32))",
                            "CREATE TABLE oj_q (id INTEGER PRIMARY KEY, oid INTEGER, qg VARCHAR(32))",
                        ],
                        [
                            "INSERT INTO oj_p VALUES (1, 'P1')",
                            "INSERT INTO oj_o VALUES (10, 1, 'O1')",
                            "INSERT INTO oj_q VALUES (100, 10, 'Q1')",
                        ],
                        "SELECT o.ok, p.pg, q.qg, COUNT(*) AS cnt "
                        "FROM oj_o o INNER JOIN oj_q q ON o.id = q.oid RIGHT JOIN oj_p p ON o.pid = p.id "
                        "GROUP BY o.ok, p.pg, q.qg",
                        [
                            "DELETE FROM oj_q WHERE id = 100",
                            "INSERT INTO oj_q VALUES (100, 10, 'Q1')",
                        ],
                    ),
                ]
            )
        try:
            for vname, tbls, ddls, seeds, view_sql, ops in cases:
                with self.subTest(view=vname, dialect=dialect.value):
                    try:
                        with eng.begin() as conn:
                            ms.MaterializedViewManager(conn, dialect=dialect).drop_view(vname)
                    except Exception:
                        pass
                    with eng.begin() as conn:
                        conn.exec_driver_sql(f"DROP VIEW IF EXISTS {vname}")
                        conn.exec_driver_sql(f"DROP TABLE IF EXISTS __matview_store_{vname}")
                        for t in tbls:
                            conn.exec_driver_sql(f"DROP TABLE IF EXISTS {t}")
                        for d in ddls:
                            if dialect == ms.Dialect.MYSQL:
                                # Byte-exact text keys: MySQL PAD SPACE UCA server defaults (CI:
                                # utf8mb4_unicode_ci) make them an announced full refresh
                                # (test_group_key_collation.py), not the group-scoped path tested here.
                                d = re.sub(r"VARCHAR\((\d+)\)", r"VARCHAR(\1) COLLATE utf8mb4_bin", d)
                            conn.exec_driver_sql(d)
                        for s in seeds:
                            conn.exec_driver_sql(s)
                    try:
                        with eng.begin() as conn:
                            mgr = ms.MaterializedViewManager(
                                conn,
                                dialect=dialect,
                                ignore_limitations=(dialect == ms.Dialect.MYSQL),
                            )
                            plan = mgr.register_view(f"CREATE VIEW {vname} AS {view_sql};")
                            self.assertEqual(plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
                            for op in ops:
                                conn.exec_driver_sql(op)
                                mv_rows = sorted(conn.exec_driver_sql(f"SELECT * FROM {vname}").fetchall(), key=repr)
                                live_rows = sorted(conn.exec_driver_sql(view_sql).fetchall(), key=repr)
                                self.assertEqual(mv_rows, live_rows, f"{vname} ({op}): MV={mv_rows} LIVE={live_rows}")
                    finally:
                        with eng.begin() as conn:
                            ms.MaterializedViewManager(conn, dialect=dialect).drop_view(vname)
                        with eng.begin() as conn:
                            for t in tbls:
                                conn.exec_driver_sql(f"DROP TABLE IF EXISTS {t}")
        finally:
            eng.dispose()

    def test_native_postgres_outer_join_scoping(self) -> None:
        dsn = os.environ.get("POSTGRES_DSN")
        if not dsn:
            self.skipTest("POSTGRES_DSN is not set; native PostgreSQL test only")
        self._run_native_outer_join_matrix(dsn, ms.Dialect.POSTGRES)

    def test_native_mysql_outer_join_scoping(self) -> None:
        dsn = os.environ.get("MYSQL_DSN")
        if not dsn:
            self.skipTest("MYSQL_DSN is not set; native MySQL/MariaDB test only")
        self._run_native_outer_join_matrix(dsn, ms.Dialect.MYSQL)

    def test_sqlite_right_join_writes_stay_o1_and_exact(self) -> None:
        """Writes to the null-extended table of a RIGHT JOIN must only touch the
        matching right-side groups (O(1) store writes, not O(view))."""
        conn = sqlite3.connect(":memory:")
        ms.MaterializedViewManager.configure_sqlite_connection(conn)
        conn.execute("CREATE TABLE a (id INTEGER PRIMARY KEY, k INTEGER, y INTEGER) STRICT")
        conn.execute("CREATE TABLE b (id INTEGER PRIMARY KEY, k INTEGER, x INTEGER) STRICT")
        conn.execute("CREATE INDEX a_k ON a(k)")
        conn.execute("CREATE INDEX b_k ON b(k)")
        n_rows = 400
        conn.executemany("INSERT INTO a VALUES (?, ?, ?)", [(i, i, i) for i in range(1, n_rows + 1)])
        conn.executemany("INSERT INTO b VALUES (?, ?, ?)", [(i, i, i) for i in range(1, n_rows + 1)])
        # Unmatched right-side rows (including a NULL join key) must stay exact.
        conn.executemany("INSERT INTO b VALUES (?, ?, ?)", [(n_rows + 1, n_rows + 1, 0), (n_rows + 2, None, 0)])
        conn.commit()

        view = "SELECT b.k, COUNT(a.y) AS n FROM a RIGHT JOIN b ON a.k = b.k GROUP BY b.k"
        mgr = ms.MaterializedViewManager(conn)
        plan = mgr.register_view(f"CREATE VIEW v_rj AS {view};")
        self.assertEqual(plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
        a_triggers = "\n".join(t for t in plan.trigger_ddls if "ON a" in t)
        self.assertIn("INNER JOIN", a_triggers.upper())

        def _check(sql: str, max_changes: int) -> None:
            ch0 = conn.total_changes
            conn.execute(sql)
            delta = conn.total_changes - ch0
            self.assertLessEqual(delta, max_changes, f"{sql}: total_changes={delta} > {max_changes}")
            mv = sorted(conn.execute("SELECT k, n FROM v_rj").fetchall(), key=repr)
            live = sorted(conn.execute(view).fetchall(), key=repr)
            self.assertEqual(mv, live, sql)

        _check("UPDATE a SET y = y + 1 WHERE id = 9", 5)
        _check("INSERT INTO a VALUES (9999, 9, 42)", 5)
        _check("UPDATE a SET k = 10 WHERE id = 9999", 7)
        _check("DELETE FROM a WHERE id = 9999", 5)
        _check("INSERT INTO a VALUES (9998, NULL, 7)", 5)
        _check("DELETE FROM a WHERE id = 9998", 5)

        # Rollback restoration.
        conn.commit()
        conn.execute("UPDATE a SET y = NULL WHERE id = 9")
        conn.rollback()
        self.assertEqual(
            sorted(conn.execute("SELECT k, n FROM v_rj").fetchall(), key=repr),
            sorted(conn.execute(view).fetchall(), key=repr),
        )
        conn.close()

        # Chained RIGHT JOIN and mixed LEFT + RIGHT JOIN stay O(1) and exact.
        for label, chain_view in (
            (
                "chained_right",
                "SELECT c.m, COUNT(a.y) AS n FROM a RIGHT JOIN b ON a.k = b.k "
                "RIGHT JOIN c ON b.m = c.m GROUP BY c.m",
            ),
            (
                "left_then_right",
                "SELECT c.m, COUNT(a.y) AS n FROM a LEFT JOIN b ON a.k = b.k "
                "RIGHT JOIN c ON b.m = c.m GROUP BY c.m",
            ),
        ):
            with self.subTest(shape=label):
                c2 = sqlite3.connect(":memory:")
                ms.MaterializedViewManager.configure_sqlite_connection(c2)
                c2.execute("CREATE TABLE a (id INTEGER PRIMARY KEY, k INTEGER, y INTEGER) STRICT")
                c2.execute("CREATE TABLE b (id INTEGER PRIMARY KEY, k INTEGER, m INTEGER) STRICT")
                c2.execute("CREATE TABLE c (id INTEGER PRIMARY KEY, m INTEGER) STRICT")
                c2.executemany("INSERT INTO a VALUES (?, ?, ?)", [(i, i, i) for i in range(1, 101)])
                c2.executemany("INSERT INTO b VALUES (?, ?, ?)", [(i, i, i) for i in range(1, 101)])
                c2.executemany("INSERT INTO c VALUES (?, ?)", [(i, i) for i in range(1, 106)])
                c2.commit()
                m2 = ms.MaterializedViewManager(c2)
                p2 = m2.register_view(f"CREATE VIEW v_ch AS {chain_view};")
                self.assertEqual(p2.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
                for op in (
                    "UPDATE a SET y = y + 1 WHERE id = 5",
                    "INSERT INTO a VALUES (999, 5, 11)",
                    "DELETE FROM a WHERE id = 999",
                    "UPDATE b SET m = 102 WHERE id = 6",
                ):
                    ch0 = c2.total_changes
                    c2.execute(op)
                    self.assertLessEqual(c2.total_changes - ch0, 7, f"{label} {op}")
                    self.assertEqual(
                        sorted(c2.execute("SELECT m, n FROM v_ch").fetchall(), key=repr),
                        sorted(c2.execute(chain_view).fetchall(), key=repr),
                        f"{label} {op}",
                    )
                c2.close()

    def test_sqlite_right_join_keeps_collation_representatives(self) -> None:
        """The recompute keeps the written join order: with the operands swapped,
        a NOCASE tie picks the other spelling than the live view."""
        for view in (
            "SELECT b.x, MIN(b.g) AS m, COUNT(a.y) AS n FROM a RIGHT JOIN b ON a.k = b.k GROUP BY b.x",
            "SELECT b.g, COUNT(a.y) AS n FROM a RIGHT JOIN b ON a.k = b.k GROUP BY b.g",
        ):
            with self.subTest(view=view):
                conn = sqlite3.connect(":memory:")
                ms.MaterializedViewManager.configure_sqlite_connection(conn)
                conn.execute("CREATE TABLE a (id INTEGER PRIMARY KEY, k INTEGER, y INTEGER) STRICT")
                conn.execute(
                    "CREATE TABLE b (id INTEGER PRIMARY KEY, k INTEGER, g TEXT COLLATE NOCASE, x INTEGER) STRICT"
                )
                conn.execute("CREATE INDEX a_k ON a(k)")
                conn.execute("CREATE INDEX b_k ON b(k)")
                conn.execute("CREATE INDEX b_x ON b(x)")
                conn.execute("INSERT INTO a VALUES (1, 2, 20), (2, 1, 10)")
                conn.execute("INSERT INTO b VALUES (1, 1, 'a', 100), (2, 2, 'A', 100)")
                conn.commit()
                plan = ms.MaterializedViewManager(conn).register_view(f"CREATE VIEW v AS {view};")
                self.assertEqual(plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
                conn.execute("UPDATE a SET y = NULL WHERE id = 1")
                self.assertEqual(
                    conn.execute("SELECT * FROM v").fetchall(), conn.execute(view).fetchall()
                )
                conn.close()

    def _assert_sqlite_join_matches_live(
        self, label: str, tables: list[str], view: str, seed: list[str], steps: list[str]
    ) -> ms.MaterializedViewPlan:
        """Register ``view`` on SQLite and compare it with the live view (exact values and
        types) after the seed and every step; return the plan."""
        conn = sqlite3.connect(":memory:")
        try:
            ms.MaterializedViewManager.configure_sqlite_connection(conn)
            for ddl in tables + seed:
                conn.execute(ddl)
            conn.commit()
            plan = ms.MaterializedViewManager(conn).register_view(f"CREATE VIEW v AS {view};")
            for step in [""] + steps:
                if step:
                    try:
                        conn.execute(step)
                    except sqlite3.Error as exc:
                        self.fail(f"{label}: {step}: {exc}")
                    conn.commit()
                self.assertEqual(
                    sorted(conn.execute("SELECT * FROM v").fetchall(), key=repr),
                    sorted(conn.execute(view).fetchall(), key=repr),
                    f"{label}: after {step or 'registration'}",
                )
            return plan
        finally:
            conn.close()

    def test_sqlite_join_key_collation_mix_matches_live_view(self) -> None:
        """A column compared under two collations (a.k = b.k binary, b.k = c.k NOCASE) must
        not let SQLite probe an automatic index under the wrong one."""
        tables = [
            "CREATE TABLE a (id INTEGER PRIMARY KEY, k TEXT) STRICT",
            "CREATE TABLE b (id INTEGER PRIMARY KEY, k TEXT COLLATE NOCASE) STRICT",
            "CREATE TABLE c (id INTEGER PRIMARY KEY, k TEXT) STRICT",
        ]
        seed = ["INSERT INTO a VALUES (1, 'B')", "INSERT INTO b VALUES (1, 'B')", "INSERT INTO c VALUES (1, 'b')"]
        steps = ["UPDATE c SET k = 'a'", "UPDATE c SET k = 'b'", "INSERT INTO c VALUES (2, 'B')", "DELETE FROM c WHERE id = 1"]
        view = (
            "SELECT COALESCE(a.k, b.k) AS gk, COUNT(*) AS n FROM a LEFT JOIN b ON a.k = b.k "
            "INNER JOIN c ON b.k = c.k GROUP BY COALESCE(a.k, b.k)"
        )
        plan = self._assert_sqlite_join_matches_live("collation_mix", tables, view, seed, steps)
        self.assertEqual(plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
        self.assertFalse(any("__mv_k" in t for t in plan.trigger_ddls), "mixed collations must keep the correlated predicate")

    def test_sqlite_join_key_affinity_mix_matches_live_view(self) -> None:
        """The trigger row joins with its table's column affinity: an INTEGER column matches
        the text '1' stored in an ANY column, on either side of an outer join (inner-only joins
        are maintained by the algebraic strategy; see TODO.md "SQLite trigger-row affinity")."""
        tables = [
            "CREATE TABLE a (id INTEGER PRIMARY KEY, k INTEGER, x INTEGER) STRICT",
            "CREATE TABLE b (id INTEGER PRIMARY KEY, k ANY, g TEXT) STRICT",
        ]
        seed = ["INSERT INTO b VALUES (1, '1', 'x'), (2, 1, 'y'), (3, 1.0, 'z')"]
        steps = [
            "INSERT INTO a VALUES (1, 1, 5)",
            "UPDATE a SET k = 2 WHERE id = 1",
            "UPDATE a SET k = 1 WHERE id = 1",
            "INSERT INTO b VALUES (4, '1', 'x')",
            "UPDATE b SET k = '2' WHERE id = 4",
            "DELETE FROM a WHERE id = 1",
        ]
        for join in ("a RIGHT JOIN b", "b LEFT JOIN a", "a LEFT JOIN b"):
            with self.subTest(join=join):
                view = f"SELECT b.g, COUNT(a.x) AS n FROM {join} ON a.k = b.k GROUP BY b.g"
                plan = self._assert_sqlite_join_matches_live(join, tables, view, seed, steps)
                self.assertEqual(plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)

    def test_sqlite_trigger_row_join_with_without_rowid_and_shadowed_rowid_tables(self) -> None:
        """The trigger row keeps its table's affinity for a WITHOUT ROWID table (composite key)
        and for a table whose columns shadow every rowid alias."""
        steps = [
            "INSERT INTO a VALUES (1, 1, 5)",
            "UPDATE a SET k = 2 WHERE id = 1",
            "UPDATE a SET k = 1 WHERE id = 1",
            "INSERT INTO b VALUES (4, '1', 'x', 0, 0, 0)",
            "DELETE FROM a WHERE id = 1",
        ]
        seed = ["INSERT INTO b VALUES (1, '1', 'x', 1, 2, 3), (2, 1, 'y', 4, 5, 6)"]
        for label, a_ddl in (
            ("rowid table", "CREATE TABLE a (id INTEGER PRIMARY KEY, k INTEGER, x INTEGER) STRICT"),
            (
                "without rowid",
                "CREATE TABLE a (id INTEGER, k INTEGER, x INTEGER, PRIMARY KEY (id, x)) STRICT, WITHOUT ROWID",
            ),
        ):
            for view in (
                "SELECT b.g, COUNT(a.x) AS n FROM a RIGHT JOIN b ON a.k = b.k GROUP BY b.g",
                "SELECT b.g, COUNT(a.x) AS n FROM b LEFT JOIN a ON a.k = b.k GROUP BY b.g",
            ):
                with self.subTest(a=label, view=view):
                    tables = [
                        a_ddl,
                        "CREATE TABLE b (id INTEGER PRIMARY KEY, k ANY, g TEXT, "
                        '"rowid" INTEGER, "_rowid_" INTEGER, "oid" INTEGER) STRICT',
                    ]
                    plan = self._assert_sqlite_join_matches_live(label, tables, view, seed, steps)
                    self.assertEqual(plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)

    def test_sqlite_random_join_key_collation_and_affinity_mixes_match_live_view(self) -> None:
        """Random 2- and 3-table joins whose key columns mix declared types and collations,
        under random inserts, updates and deletes of values that collide only under some
        affinity or collation (seeded: a failing case reruns by its seed)."""
        if sqlite3.sqlite_version_info < (3, 39, 0):
            self.skipTest("RIGHT JOIN requires SQLite >= 3.39.0")
        # Few values per type, so that rows on both sides collide under some affinity or collation.
        key_types = {
            "TEXT": ("a", "A", "1", "a ", None),
            "TEXT COLLATE NOCASE": ("a", "A", "1", None),
            "TEXT COLLATE RTRIM": ("a", "a ", "A", None),
            "INTEGER": (1, 2, None),
            "REAL": (1.0, 2.5, None),
            "ANY": (1, "1", 1.0, "a", "A", None),
            "ANY COLLATE NOCASE": (1, "1", "a", "A", None),
        }
        type_names = sorted(key_types)
        accepted = fast = 0
        for seed in range(80):
            rng = random.Random(seed)
            n_tables = rng.choice((2, 3))
            types = [rng.choice(type_names) for _ in range(n_tables)]
            tables = [
                f"CREATE TABLE t{i} (id INTEGER PRIMARY KEY, k {types[i]}, g TEXT) STRICT" for i in range(n_tables)
            ]
            join_types = [rng.choice(("JOIN", "LEFT JOIN", "RIGHT JOIN")) for _ in range(1, n_tables)]
            if set(join_types) == {"JOIN"}:
                # Inner-only joins use the algebraic strategy, which inlines the trigger row
                # without its affinity (TODO.md "SQLite trigger-row affinity"): not yet exact.
                join_types[-1] = "LEFT JOIN"
            joins = ["t0"]
            for i in range(1, n_tables):
                a, b = rng.sample((f"t{rng.randrange(i)}.k", f"t{i}.k"), 2)
                joins.append(f"{join_types[i - 1]} t{i} ON {a} = {b}")
            group = rng.choice(("t0.g", f"t{n_tables - 1}.g", "t0.k", f"t{n_tables - 1}.k", "COALESCE(t0.k, t1.k)"))
            view = (
                f"SELECT {group} AS gk, COUNT(t{n_tables - 1}.id) AS n, COUNT(t0.id) AS m "
                f"FROM {' '.join(joins)} GROUP BY {group}"
            )
            next_id = [100]

            def _value(i: int) -> str:
                v = rng.choice(key_types[types[i]])
                return "NULL" if v is None else repr(v)

            seed_stmts = [
                f"INSERT INTO t{i} VALUES ({10 * i + r}, {_value(i)}, {rng.choice(('NULL', repr('x'), repr('y')))})"
                for i in range(n_tables)
                for r in range(3)
            ]
            steps: list[str] = []
            for _ in range(12):
                i = rng.randrange(n_tables)
                row = 10 * i + rng.randrange(3)
                op = rng.choice(("insert", "update_k", "update_g", "delete"))
                if op == "insert":
                    next_id[0] += 1
                    steps.append(f"INSERT INTO t{i} VALUES ({next_id[0]}, {_value(i)}, 'x')")
                elif op == "update_k":
                    steps.append(f"UPDATE t{i} SET k = {_value(i)} WHERE id = {row}")
                elif op == "update_g":
                    steps.append(f"UPDATE t{i} SET g = {rng.choice(('NULL', repr('x'), repr('y')))} WHERE id = {row}")
                else:
                    steps.append(f"DELETE FROM t{i} WHERE id = {row}")
            try:
                plan = self._assert_sqlite_join_matches_live(f"seed {seed}: {view}", tables, view, seed_stmts, steps)
            except ms.UnsupportedMaterializedViewError:
                continue
            if plan.strategy != ms.MaintenanceStrategy.GROUP_SCOPED_DELTA:
                continue
            accepted += 1
            fast += any("__mv_k" in t for t in plan.trigger_ddls)
        self.assertGreaterEqual(accepted, 20, "too few shapes registered to exercise the join keys")
        self.assertGreater(fast, 0, "no shape used the key-set predicates")
        self.assertLess(fast, accepted, "no shape fell back to the correlated predicates")

    def test_native_postgres_right_join_writes_stay_o1(self) -> None:
        dsn = os.environ.get("POSTGRES_DSN")
        if not dsn:
            self.skipTest("POSTGRES_DSN is not set; native PostgreSQL test only")
        sa = __import__("sqlalchemy")
        eng = sa.create_engine(_engine_url_for_dialect(dsn, ms.Dialect.POSTGRES))
        try:
            with eng.begin() as conn:
                for stmt in (
                    "DROP VIEW IF EXISTS mv_rj_o1",
                    "DROP TABLE IF EXISTS __matview_store_mv_rj_o1",
                    "DROP TABLE IF EXISTS rj_o1_a",
                    "DROP TABLE IF EXISTS rj_o1_b",
                    "CREATE TABLE rj_o1_a (id INT PRIMARY KEY, k INT, y INT)",
                    "CREATE TABLE rj_o1_b (id INT PRIMARY KEY, k INT, x INT)",
                    "CREATE INDEX rj_o1_a_k ON rj_o1_a(k)",
                    "CREATE INDEX rj_o1_b_k ON rj_o1_b(k)",
                ):
                    conn.exec_driver_sql(stmt)
                conn.exec_driver_sql(
                    "INSERT INTO rj_o1_a SELECT i, i, i FROM generate_series(1, 400) AS i"
                )
                conn.exec_driver_sql(
                    "INSERT INTO rj_o1_b SELECT i, i, i FROM generate_series(1, 402) AS i"
                )
            view = "SELECT b.k, COUNT(a.y) AS n FROM rj_o1_a AS a RIGHT JOIN rj_o1_b AS b ON a.k = b.k GROUP BY b.k"
            with eng.begin() as conn:
                mgr = ms.MaterializedViewManager(conn, dialect=ms.Dialect.POSTGRES)
                plan = mgr.register_view(f"CREATE VIEW mv_rj_o1 AS {view};")
                self.assertEqual(plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
                store = plan.backing_table_name
            for op in (
                "UPDATE rj_o1_a SET y = y + 1 WHERE id = 9",
                "INSERT INTO rj_o1_a VALUES (999, 9, 42)",
                "DELETE FROM rj_o1_a WHERE id = 999",
            ):
                with eng.begin() as conn:
                    w0 = conn.exec_driver_sql(
                        "SELECT pg_stat_get_xact_tuples_inserted(oid) + pg_stat_get_xact_tuples_deleted(oid) "
                        "FROM pg_class WHERE relname = %s",
                        (store,),
                    ).scalar()
                    conn.exec_driver_sql(op)
                    w1 = conn.exec_driver_sql(
                        "SELECT pg_stat_get_xact_tuples_inserted(oid) + pg_stat_get_xact_tuples_deleted(oid) "
                        "FROM pg_class WHERE relname = %s",
                        (store,),
                    ).scalar()
                    self.assertLessEqual(w1 - w0, 4, f"PG {op}: store tuples written={w1 - w0}")
                    mv = sorted(conn.exec_driver_sql("SELECT k, n FROM mv_rj_o1").fetchall(), key=repr)
                    live = sorted(conn.exec_driver_sql(view).fetchall(), key=repr)
                    self.assertEqual(mv, live, op)
        finally:
            with eng.begin() as conn:
                ms.MaterializedViewManager(conn, dialect=ms.Dialect.POSTGRES).drop_view("mv_rj_o1")
                conn.exec_driver_sql("DROP TABLE IF EXISTS rj_o1_a")
                conn.exec_driver_sql("DROP TABLE IF EXISTS rj_o1_b")
            eng.dispose()

    def test_native_mysql_right_join_writes_stay_o1(self) -> None:
        """A write left of a RIGHT JOIN touches O(1) rows whatever the table size.

        The handler write+delete count (it includes the engine's internal
        temp-table writes, which differ by engine and version) must not grow
        when the tables are ten times larger.
        """
        dsn = os.environ.get("MYSQL_DSN")
        if not dsn:
            self.skipTest("MYSQL_DSN is not set; native MySQL/MariaDB test only")
        sa = __import__("sqlalchemy")
        eng = sa.create_engine(_engine_url_for_dialect(dsn, ms.Dialect.MYSQL))
        view = "SELECT b.k, COUNT(a.y) AS n FROM rj_o1_a AS a RIGHT JOIN rj_o1_b AS b ON a.k = b.k GROUP BY b.k"
        ops = (
            "UPDATE rj_o1_a SET y = y + 1 WHERE id = 9",
            "INSERT INTO rj_o1_a VALUES (999999, 9, 42)",
            "DELETE FROM rj_o1_a WHERE id = 999999",
        )

        def handler_cost_per_op(n_rows: int) -> dict[str, int]:
            try:
                with eng.begin() as conn:
                    for stmt in (
                        "DROP TABLE IF EXISTS rj_o1_a",
                        "DROP TABLE IF EXISTS rj_o1_b",
                        "CREATE TABLE rj_o1_a (id INT PRIMARY KEY, k INT, y INT, KEY a_k (k))",
                        "CREATE TABLE rj_o1_b (id INT PRIMARY KEY, k INT, x INT, KEY b_k (k))",
                    ):
                        conn.exec_driver_sql(stmt)
                    vals_a = ", ".join(f"({i}, {i}, {i})" for i in range(1, n_rows + 1))
                    vals_b = ", ".join(f"({i}, {i}, {i})" for i in range(1, n_rows + 3))
                    conn.exec_driver_sql(f"INSERT INTO rj_o1_a VALUES {vals_a}")
                    conn.exec_driver_sql(f"INSERT INTO rj_o1_b VALUES {vals_b}")
                with eng.begin() as conn:
                    mgr = ms.MaterializedViewManager(conn, dialect=ms.Dialect.MYSQL, ignore_limitations=True)
                    plan = mgr.register_view(f"CREATE VIEW mv_rj_o1 AS {view};")
                    self.assertEqual(plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
                cost: dict[str, int] = {}
                with eng.begin() as conn:

                    def _hw() -> int:
                        w = int(conn.exec_driver_sql("SHOW SESSION STATUS LIKE 'Handler_write'").fetchone()[1])
                        d = int(conn.exec_driver_sql("SHOW SESSION STATUS LIKE 'Handler_delete'").fetchone()[1])
                        return w + d

                    for op in ops:
                        h0 = _hw()
                        conn.exec_driver_sql(op)
                        cost[op] = _hw() - h0
                        mv = sorted(conn.exec_driver_sql("SELECT k, n FROM mv_rj_o1").fetchall(), key=repr)
                        live = sorted(conn.exec_driver_sql(view).fetchall(), key=repr)
                        self.assertEqual(mv, live, op)
                return cost
            finally:
                with eng.begin() as conn:
                    ms.MaterializedViewManager(conn, dialect=ms.Dialect.MYSQL).drop_view("mv_rj_o1")
                    conn.exec_driver_sql("DROP TABLE IF EXISTS rj_o1_a")
                    conn.exec_driver_sql("DROP TABLE IF EXISTS rj_o1_b")

        try:
            small = handler_cost_per_op(400)
            large = handler_cost_per_op(4000)
        finally:
            eng.dispose()
        for op in ops:
            with self.subTest(op=op):
                self.assertLessEqual(
                    large[op],
                    small[op] + 2,
                    f"MySQL {op}: handler writes+deletes grew from {small[op]} (400 rows) to {large[op]} (4000 rows)",
                )

    def test_sqlite_tier2_join_writes_stay_o1_index_driven(self) -> None:
        """Writes to the joined table of a Tier 2 group-scoped/window view must
        use O(1) index lookups on both the backing store and source table (no
        O(store + table) correlated-EXISTS full scans)."""
        shapes = (
            ("left_join", "SELECT a.k, COUNT(b.x) AS c FROM a LEFT JOIN b ON a.k = b.k GROUP BY a.k"),
            ("inner_distinct", "SELECT a.k, COUNT(DISTINCT b.x) AS c FROM a INNER JOIN b ON a.k = b.k GROUP BY a.k"),
            ("window_join", "SELECT a.id, a.k, SUM(b.x) OVER (PARTITION BY a.k) AS s FROM a JOIN b ON a.k = b.k"),
        )
        for label, view in shapes:
            with self.subTest(shape=label):
                steps_by_n: dict[int, int] = {}
                for n_rows in (200, 1000):
                    conn = sqlite3.connect(":memory:")
                    ms.MaterializedViewManager.configure_sqlite_connection(conn)
                    conn.execute("CREATE TABLE a (id INTEGER PRIMARY KEY, k INTEGER, y INTEGER) STRICT")
                    conn.execute("CREATE TABLE b (id INTEGER PRIMARY KEY, k INTEGER, x INTEGER) STRICT")
                    conn.execute("CREATE INDEX a_k ON a(k)")
                    conn.execute("CREATE INDEX b_k ON b(k)")
                    conn.executemany("INSERT INTO a VALUES (?, ?, ?)", [(i, i, i) for i in range(1, n_rows + 1)])
                    conn.executemany("INSERT INTO b VALUES (?, ?, ?)", [(i, i, i) for i in range(1, n_rows + 1)])
                    conn.execute("INSERT INTO a VALUES (?, NULL, 0)", (n_rows + 1,))
                    conn.commit()
                    mgr = ms.MaterializedViewManager(conn)
                    plan = mgr.register_view(f"CREATE VIEW v_sarg AS {view};")
                    self.assertEqual(plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
                    steps = [0]
                    conn.set_progress_handler(lambda: steps.__setitem__(0, steps[0] + 1) or 0, 1)
                    conn.execute("UPDATE b SET x = x + 1 WHERE id = 7")
                    conn.set_progress_handler(None, 0)
                    steps_by_n[n_rows] = steps[0]
                    self.assertEqual(
                        sorted(conn.execute("SELECT * FROM v_sarg").fetchall(), key=repr),
                        sorted(conn.execute(view).fetchall(), key=repr),
                        f"{label} N={n_rows} after UPDATE",
                    )
                    if n_rows == 200:
                        for op in (
                            "INSERT INTO b VALUES (9999, 7, 42)",
                            "UPDATE b SET k = 8 WHERE id = 9999",
                            "DELETE FROM b WHERE id = 9999",
                            "INSERT INTO b VALUES (9998, NULL, 5)",
                            "DELETE FROM b WHERE id = 9998",
                        ):
                            conn.execute(op)
                            self.assertEqual(
                                sorted(conn.execute("SELECT * FROM v_sarg").fetchall(), key=repr),
                                sorted(conn.execute(view).fetchall(), key=repr),
                                f"{label} {op}",
                            )
                        conn.commit()
                        conn.execute("UPDATE b SET x = 12345 WHERE id = 7")
                        conn.rollback()
                        self.assertEqual(
                            sorted(conn.execute("SELECT * FROM v_sarg").fetchall(), key=repr),
                            sorted(conn.execute(view).fetchall(), key=repr),
                            f"{label} rollback",
                        )
                    conn.close()
                # O(1) cost: 5x larger table must stay well under 2,000 VM steps
                # (was ~98,000 at N=1,000) and not grow linearly with N.
                self.assertLess(steps_by_n[1000], 2000, f"{label}: {steps_by_n}")
                self.assertLessEqual(
                    steps_by_n[1000],
                    steps_by_n[200] + 200,
                    f"{label} grew with N: {steps_by_n}",
                )

    def test_native_mysql_tier2_join_writes_stay_o1_index_driven(self) -> None:
        dsn = os.environ.get("MYSQL_DSN")
        if not dsn:
            self.skipTest("MYSQL_DSN is not set; native MySQL/MariaDB test only")
        sa = __import__("sqlalchemy")
        eng = sa.create_engine(_engine_url_for_dialect(dsn, ms.Dialect.MYSQL))
        try:
            for label, view in (
                ("left_join", "SELECT a.k, COUNT(b.x) AS c FROM sarg_a AS a LEFT JOIN sarg_b AS b ON a.k = b.k GROUP BY a.k"),
                ("inner_distinct", "SELECT a.k, COUNT(DISTINCT b.x) AS c FROM sarg_a AS a INNER JOIN sarg_b AS b ON a.k = b.k GROUP BY a.k"),
            ):
                with self.subTest(shape=label):
                    with eng.begin() as conn:
                        for stmt in (
                            "DROP VIEW IF EXISTS mv_sarg_o1",
                            "DROP TABLE IF EXISTS __matview_store_mv_sarg_o1",
                            "DROP TABLE IF EXISTS sarg_a",
                            "DROP TABLE IF EXISTS sarg_b",
                            "CREATE TABLE sarg_a (id INT PRIMARY KEY, k INT, y INT, KEY a_k (k))",
                            "CREATE TABLE sarg_b (id INT PRIMARY KEY, k INT, x INT, KEY b_k (k))",
                        ):
                            conn.exec_driver_sql(stmt)
                        vals_a = ", ".join(f"({i}, {i}, {i})" for i in range(1, 601))
                        vals_b = ", ".join(f"({i}, {i}, {i})" for i in range(1, 601))
                        conn.exec_driver_sql(f"INSERT INTO sarg_a VALUES {vals_a}")
                        conn.exec_driver_sql(f"INSERT INTO sarg_b VALUES {vals_b}")
                        conn.exec_driver_sql("ANALYZE TABLE sarg_a, sarg_b")
                    try:
                        with eng.begin() as conn:
                            mgr = ms.MaterializedViewManager(conn, dialect=ms.Dialect.MYSQL, ignore_limitations=True)
                            plan = mgr.register_view(f"CREATE VIEW mv_sarg_o1 AS {view};")
                            self.assertEqual(plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
                        with eng.begin() as conn:
                            def _rnd() -> int:
                                return int(conn.exec_driver_sql("SHOW SESSION STATUS LIKE 'Handler_read_rnd_next'").fetchone()[1])

                            for op in (
                                "UPDATE sarg_b SET x = x + 1 WHERE id = 7",
                                "INSERT INTO sarg_b VALUES (999, 7, 42)",
                                "DELETE FROM sarg_b WHERE id = 999",
                            ):
                                r0 = _rnd()
                                conn.exec_driver_sql(op)
                                r1 = _rnd()
                                self.assertLess(r1 - r0, 80, f"MySQL {label} {op}: Handler_read_rnd_next={r1 - r0}")
                                mv = sorted(conn.exec_driver_sql("SELECT k, c FROM mv_sarg_o1").fetchall(), key=repr)
                                live = sorted(conn.exec_driver_sql(view).fetchall(), key=repr)
                                self.assertEqual(mv, live, f"{label} {op}")
                    finally:
                        with eng.begin() as conn:
                            ms.MaterializedViewManager(conn, dialect=ms.Dialect.MYSQL).drop_view("mv_sarg_o1")
        finally:
            with eng.begin() as conn:
                ms.MaterializedViewManager(conn, dialect=ms.Dialect.MYSQL).drop_view("mv_sarg_o1")
                conn.exec_driver_sql("DROP TABLE IF EXISTS sarg_a")
                conn.exec_driver_sql("DROP TABLE IF EXISTS sarg_b")
            eng.dispose()


class TestTier2SemiJoinGroupScoping(unittest.TestCase):
    """P1: Semi-join views (EXISTS / NOT EXISTS / IN / NOT NULL NOT IN) stay
    O(group) on writes to both the outer table and the subquery table, while
    unscopable subquery shapes fall back to per-table full refresh and emit
    TIER2_SOURCE_TABLE_FULL_REFRESH."""

    def test_sqlite_semijoin_group_scoping_o1_and_exact(self) -> None:
        schema = """
        CREATE TABLE a (
            id INTEGER PRIMARY KEY,
            k INTEGER NOT NULL,
            v INTEGER NOT NULL
        ) STRICT;
        CREATE INDEX idx_a_k ON a(k);
        CREATE TABLE b (
            id INTEGER PRIMARY KEY,
            k INTEGER NOT NULL,
            flag INTEGER NOT NULL DEFAULT 1
        ) STRICT;
        CREATE INDEX idx_b_k ON b(k);
        """
        views = [
            (
                "v_sj_exists",
                "SELECT a.k, COUNT(*) AS cnt, SUM(a.v) AS s FROM a "
                "WHERE EXISTS (SELECT 1 FROM b WHERE b.k = a.k AND b.flag = 1) GROUP BY a.k",
            ),
            (
                "v_sj_not_exists",
                "SELECT a.k, COUNT(*) AS cnt, SUM(a.v) AS s FROM a "
                "WHERE NOT EXISTS (SELECT 1 FROM b WHERE b.k = a.k AND b.flag = 1) GROUP BY a.k",
            ),
            (
                "v_sj_in",
                "SELECT a.k, COUNT(*) AS cnt, SUM(a.v) AS s FROM a "
                "WHERE a.k IN (SELECT b.k FROM b WHERE b.flag = 1) GROUP BY a.k",
            ),
            (
                "v_sj_not_in_nn",
                "SELECT a.k, COUNT(*) AS cnt, SUM(a.v) AS s FROM a "
                "WHERE a.k NOT IN (SELECT b.k FROM b WHERE b.flag = 1) GROUP BY a.k",
            ),
        ]
        n = 1000
        for vname, view_sql in views:
            with self.subTest(view=vname):
                plan = ms.generate_materialized_view(
                    schema, f"CREATE VIEW {vname} AS {view_sql};", dialect=ms.Dialect.SQLITE
                )
                self.assertEqual(plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
                self.assertEqual(plan.strategy_diagnostics, ())
                self.assertNotIn(") AS __mv_src", "\n".join(plan.trigger_ddls))

                con = sqlite3.connect(":memory:")
                try:
                    con.executescript(schema)
                    con.executemany(
                        "INSERT INTO a VALUES (?, ?, ?)",
                        [(i, i, i * 10) for i in range(1, n + 1)],
                    )
                    con.executemany(
                        "INSERT INTO b VALUES (?, ?, ?)",
                        [(i, i, 1 if i <= n // 2 else 0) for i in range(1, n + 1)],
                    )
                    con.commit()
                    mgr = ms.MaterializedViewManager(con, dialect=ms.Dialect.SQLITE)
                    mgr.sync_views([f"CREATE VIEW {vname} AS {view_sql};"])

                    def _assert_matches(label: str) -> None:
                        mv_rows = con.execute(f"SELECT * FROM {vname} ORDER BY k").fetchall()
                        live_rows = con.execute(f"SELECT * FROM ({view_sql}) ORDER BY k").fetchall()
                        self.assertEqual(mv_rows, live_rows, f"{vname} mismatch after {label}")

                    _assert_matches("initial")

                    # Single-row writes to b and a must stay O(1) (<= 5 changes, not 2*N).
                    ops = [
                        ("insert b matching existing group", "INSERT INTO b VALUES (9001, 250, 1)"),
                        ("insert b enabling new group", "INSERT INTO b VALUES (9002, 750, 1)"),
                        ("update b flag 1->0", "UPDATE b SET flag = 0 WHERE id = 9002"),
                        ("update b key", "UPDATE b SET k = 751, flag = 1 WHERE id = 9002"),
                        ("delete b", "DELETE FROM b WHERE id = 9002"),
                        ("insert a", "INSERT INTO a VALUES (9001, 250, 5)"),
                        ("update a", "UPDATE a SET v = 99 WHERE id = 9001"),
                        ("delete a", "DELETE FROM a WHERE id = 9001"),
                    ]
                    for label, stmt in ops:
                        before = con.total_changes
                        con.execute(stmt)
                        delta = con.total_changes - before
                        con.commit()
                        self.assertLessEqual(
                            delta,
                            6,
                            f"{vname}: {label} touched {delta} rows (expected O(1) group-scoped, not full refresh)",
                        )
                        _assert_matches(label)

                    # Rollback restores exact state.
                    con.execute("INSERT INTO b VALUES (9003, 752, 1)")
                    con.rollback()
                    _assert_matches("rollback")
                finally:
                    con.close()

        # Multi-column GROUP BY with EXISTS correlating both keys.
        mc_schema = """
        CREATE TABLE a2 (id INTEGER PRIMARY KEY, k1 INTEGER NOT NULL, k2 INTEGER NOT NULL, v INTEGER NOT NULL) STRICT;
        CREATE INDEX idx_a2_k ON a2(k1, k2);
        CREATE TABLE b2 (id INTEGER PRIMARY KEY, k1 INTEGER NOT NULL, k2 INTEGER NOT NULL) STRICT;
        """
        mc_sql = (
            "SELECT a2.k1, a2.k2, COUNT(*) AS cnt FROM a2 "
            "WHERE EXISTS (SELECT 1 FROM b2 WHERE b2.k1 = a2.k1 AND b2.k2 = a2.k2) GROUP BY a2.k1, a2.k2"
        )
        mc_plan = ms.generate_materialized_view(
            mc_schema, f"CREATE VIEW v_mc AS {mc_sql};", dialect=ms.Dialect.SQLITE
        )
        self.assertEqual(mc_plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
        self.assertEqual(mc_plan.strategy_diagnostics, ())
        con = sqlite3.connect(":memory:")
        try:
            con.executescript(mc_schema)
            con.executemany("INSERT INTO a2 VALUES (?, ?, ?, ?)", [(i, i, i % 5, 1) for i in range(1, 201)])
            con.executemany("INSERT INTO b2 VALUES (?, ?, ?)", [(i, i, i % 5) for i in range(1, 101)])
            con.commit()
            ms.MaterializedViewManager(con, dialect=ms.Dialect.SQLITE).sync_views([f"CREATE VIEW v_mc AS {mc_sql};"])
            before = con.total_changes
            con.execute("INSERT INTO b2 VALUES (900, 150, 0)")
            delta = con.total_changes - before
            con.commit()
            self.assertLessEqual(delta, 5)
            self.assertEqual(
                con.execute("SELECT * FROM v_mc ORDER BY k1, k2").fetchall(),
                con.execute(f"SELECT * FROM ({mc_sql}) ORDER BY k1, k2").fetchall(),
            )
        finally:
            con.close()

    def test_sqlite_semijoin_unsafe_shapes_fallback_and_announce(self) -> None:
        # 1) Nullable b.k in NOT IN: inserting NULL into b flips every group to empty.
        schema_null_b = """
        CREATE TABLE a (id INTEGER PRIMARY KEY, k INTEGER NOT NULL, v INTEGER NOT NULL) STRICT;
        CREATE TABLE b (id INTEGER PRIMARY KEY, k INTEGER) STRICT;
        """
        sql_not_in = "SELECT a.k, COUNT(*) AS cnt FROM a WHERE a.k NOT IN (SELECT b.k FROM b) GROUP BY a.k"
        plan = ms.generate_materialized_view(
            schema_null_b, f"CREATE VIEW v_nin_nb AS {sql_not_in};", dialect=ms.Dialect.SQLITE
        )
        self.assertEqual(plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
        self.assertEqual([d.code for d in plan.strategy_diagnostics], ["TIER2_SOURCE_TABLE_FULL_REFRESH"])
        self.assertTrue(
            plan.strategy_diagnostics[0].message.startswith("exact result required: falling back to strategy full refresh")
        )
        self.assertEqual(plan.strategy_diagnostics[0].details.get("full_refresh_tables"), ("b",))
        con = sqlite3.connect(":memory:")
        try:
            con.executescript(schema_null_b)
            con.executemany("INSERT INTO a VALUES (?, ?, ?)", [(1, 1, 10), (2, 2, 20), (3, 3, 30)])
            con.execute("INSERT INTO b VALUES (1, 1)")
            con.commit()
            ms.MaterializedViewManager(con, dialect=ms.Dialect.SQLITE).sync_views(
                [f"CREATE VIEW v_nin_nb AS {sql_not_in};"]
            )
            con.execute("INSERT INTO b VALUES (2, NULL)")
            con.commit()
            self.assertEqual(
                con.execute("SELECT * FROM v_nin_nb ORDER BY k").fetchall(),
                con.execute(f"SELECT * FROM ({sql_not_in}) ORDER BY k").fetchall(),
            )
            self.assertEqual(con.execute("SELECT * FROM v_nin_nb").fetchall(), [])
        finally:
            con.close()

        # 2) Nullable a.k in NOT IN (even with NOT NULL b.k): emptying b flips a.k IS NULL from FALSE to TRUE.
        schema_null_a = """
        CREATE TABLE a (id INTEGER PRIMARY KEY, k INTEGER, v INTEGER NOT NULL) STRICT;
        CREATE TABLE b (id INTEGER PRIMARY KEY, k INTEGER NOT NULL) STRICT;
        """
        plan_na = ms.generate_materialized_view(
            schema_null_a, f"CREATE VIEW v_nin_na AS {sql_not_in};", dialect=ms.Dialect.SQLITE
        )
        self.assertEqual([d.code for d in plan_na.strategy_diagnostics], ["TIER2_SOURCE_TABLE_FULL_REFRESH"])
        con = sqlite3.connect(":memory:")
        try:
            con.executescript(schema_null_a)
            con.executemany("INSERT INTO a VALUES (?, ?, ?)", [(1, None, 10), (2, 2, 20)])
            con.execute("INSERT INTO b VALUES (1, 1)")
            con.commit()
            ms.MaterializedViewManager(con, dialect=ms.Dialect.SQLITE).sync_views(
                [f"CREATE VIEW v_nin_na AS {sql_not_in};"]
            )
            con.execute("DELETE FROM b WHERE id = 1")
            con.commit()
            self.assertEqual(
                con.execute("SELECT * FROM v_nin_na ORDER BY k").fetchall(),
                con.execute(f"SELECT * FROM ({sql_not_in}) ORDER BY k").fetchall(),
            )
            self.assertEqual(con.execute("SELECT * FROM v_nin_na ORDER BY k").fetchall(), [(None, 1), (2, 1)])
        finally:
            con.close()

        # 3) Uncorrelated scalar subquery, LIMIT subquery, and collation mismatch all fall back and announce.
        schema_nn = """
        CREATE TABLE a (id INTEGER PRIMARY KEY, k INTEGER NOT NULL, v INTEGER NOT NULL) STRICT;
        CREATE TABLE b (id INTEGER PRIMARY KEY, k INTEGER NOT NULL) STRICT;
        """
        for vname, vsql in [
            (
                "v_uncorr",
                "SELECT a.k, COUNT(*) AS cnt FROM a WHERE a.v > (SELECT COALESCE(MAX(b.k), 0) FROM b) GROUP BY a.k",
            ),
            (
                "v_limit",
                "SELECT a.k, COUNT(*) AS cnt FROM a WHERE a.k IN (SELECT b.k FROM b ORDER BY b.id LIMIT 5) GROUP BY a.k",
            ),
        ]:
            with self.subTest(view=vname):
                p = ms.generate_materialized_view(
                    schema_nn, f"CREATE VIEW {vname} AS {vsql};", dialect=ms.Dialect.SQLITE
                )
                self.assertEqual([d.code for d in p.strategy_diagnostics], ["TIER2_SOURCE_TABLE_FULL_REFRESH"])
                self.assertEqual(p.strategy_diagnostics[0].details.get("full_refresh_tables"), ("b",))

        schema_coll = """
        CREATE TABLE a (id INTEGER PRIMARY KEY, k TEXT NOT NULL COLLATE BINARY) STRICT;
        CREATE TABLE b (id INTEGER PRIMARY KEY, bk TEXT NOT NULL COLLATE NOCASE) STRICT;
        """
        sql_coll = "SELECT a.k, COUNT(*) AS cnt FROM a WHERE EXISTS (SELECT 1 FROM b WHERE b.bk = a.k) GROUP BY a.k"
        p_coll = ms.generate_materialized_view(
            schema_coll, f"CREATE VIEW v_coll AS {sql_coll};", dialect=ms.Dialect.SQLITE
        )
        self.assertEqual([d.code for d in p_coll.strategy_diagnostics], ["TIER2_SOURCE_TABLE_FULL_REFRESH"])
        con = sqlite3.connect(":memory:")
        try:
            con.executescript(schema_coll)
            con.execute("INSERT INTO a VALUES (1, 'abc')")
            con.commit()
            ms.MaterializedViewManager(con, dialect=ms.Dialect.SQLITE).sync_views(
                [f"CREATE VIEW v_coll AS {sql_coll};"]
            )
            con.execute("INSERT INTO b VALUES (1, 'ABC')")
            con.commit()
            self.assertEqual(
                con.execute("SELECT * FROM v_coll ORDER BY k").fetchall(),
                con.execute(f"SELECT * FROM ({sql_coll}) ORDER BY k").fetchall(),
            )
        finally:
            con.close()

        # 4) SQLite type-affinity mismatches (all 4 shapes: TEXT/INTEGER and INTEGER/TEXT, EXISTS and IN):
        #    comparing INTEGER 5 with TEXT '5' and '05' matches BOTH under numeric affinity, so scoping
        #    by NEW.k would miss '05' and diverge on INSERT/DELETE. Must fall back and announce.
        affinity_cases = [
            (
                "v_aff_txt_int_ex",
                "CREATE TABLE a (id INTEGER PRIMARY KEY, k TEXT); CREATE TABLE b (id INTEGER PRIMARY KEY, k INTEGER);",
                "SELECT a.k, COUNT(*) AS c FROM a WHERE EXISTS (SELECT 1 FROM b WHERE b.k = a.k) GROUP BY a.k",
                [("INSERT INTO a VALUES (1, '5'), (2, '05')",), ("INSERT INTO b VALUES (1, 5)",), ("DELETE FROM b WHERE id = 1",)],
            ),
            (
                "v_aff_txt_int_in",
                "CREATE TABLE a (id INTEGER PRIMARY KEY, k TEXT); CREATE TABLE b (id INTEGER PRIMARY KEY, k INTEGER);",
                "SELECT a.k, COUNT(*) AS c FROM a WHERE a.k IN (SELECT b.k FROM b) GROUP BY a.k",
                [("INSERT INTO a VALUES (1, '5'), (2, '05')",), ("INSERT INTO b VALUES (1, 5)",), ("DELETE FROM b WHERE id = 1",)],
            ),
            (
                "v_aff_int_txt_ex",
                "CREATE TABLE a (id INTEGER PRIMARY KEY, k INTEGER); CREATE TABLE b (id INTEGER PRIMARY KEY, k TEXT);",
                "SELECT a.k, COUNT(*) AS c FROM a WHERE EXISTS (SELECT 1 FROM b WHERE b.k = a.k) GROUP BY a.k",
                [("INSERT INTO a VALUES (1, 5)",), ("INSERT INTO b VALUES (1, '5'), (2, '05')",), ("DELETE FROM b WHERE id = 1",)],
            ),
            (
                "v_aff_int_txt_in",
                "CREATE TABLE a (id INTEGER PRIMARY KEY, k INTEGER); CREATE TABLE b (id INTEGER PRIMARY KEY, k TEXT);",
                "SELECT a.k, COUNT(*) AS c FROM a WHERE a.k IN (SELECT b.k FROM b) GROUP BY a.k",
                [("INSERT INTO a VALUES (1, 5)",), ("INSERT INTO b VALUES (1, '5'), (2, '05')",), ("DELETE FROM b WHERE id = 1",)],
            ),
        ]
        for vname, sch, vsql, steps in affinity_cases:
            with self.subTest(affinity=vname):
                p_aff = ms.generate_materialized_view(
                    sch, f"CREATE VIEW {vname} AS {vsql};", dialect=ms.Dialect.SQLITE
                )
                self.assertEqual([d.code for d in p_aff.strategy_diagnostics], ["TIER2_SOURCE_TABLE_FULL_REFRESH"])
                con = sqlite3.connect(":memory:")
                try:
                    con.executescript(sch)
                    con.execute(steps[0][0])
                    con.commit()
                    ms.MaterializedViewManager(con, dialect=ms.Dialect.SQLITE).sync_views(
                        [f"CREATE VIEW {vname} AS {vsql};"]
                    )
                    for (stmt,) in steps[1:]:
                        con.execute(stmt)
                        con.commit()
                        self.assertEqual(
                            con.execute(f"SELECT * FROM {vname} ORDER BY k").fetchall(),
                            con.execute(f"SELECT * FROM ({vsql}) ORDER BY k").fetchall(),
                            f"{vname} diverged after {stmt}",
                        )
                finally:
                    con.close()

        # 5) Partial multi-key correlation (GROUP BY k1, k2 with only b.k1 = a.k1) must fall back & announce.
        partial_sch = (
            "CREATE TABLE a (id INTEGER PRIMARY KEY, k1 INTEGER NOT NULL, k2 INTEGER NOT NULL) STRICT;"
            "CREATE TABLE b (id INTEGER PRIMARY KEY, k1 INTEGER NOT NULL) STRICT;"
        )
        partial_sql = (
            "SELECT a.k1, a.k2, COUNT(*) AS c FROM a "
            "WHERE EXISTS (SELECT 1 FROM b WHERE b.k1 = a.k1) GROUP BY a.k1, a.k2"
        )
        p_part = ms.generate_materialized_view(
            partial_sch, f"CREATE VIEW v_part AS {partial_sql};", dialect=ms.Dialect.SQLITE
        )
        self.assertEqual([d.code for d in p_part.strategy_diagnostics], ["TIER2_SOURCE_TABLE_FULL_REFRESH"])
        con = sqlite3.connect(":memory:")
        try:
            con.executescript(partial_sch)
            con.executemany("INSERT INTO a VALUES (?, ?, ?)", [(1, 1, 10), (2, 1, 20), (3, 2, 10)])
            con.commit()
            ms.MaterializedViewManager(con, dialect=ms.Dialect.SQLITE).sync_views(
                [f"CREATE VIEW v_part AS {partial_sql};"]
            )
            for stmt in ("INSERT INTO b VALUES (1, 1)", "DELETE FROM b WHERE id = 1"):
                con.execute(stmt)
                con.commit()
                self.assertEqual(
                    con.execute("SELECT * FROM v_part ORDER BY k1, k2").fetchall(),
                    con.execute(f"SELECT * FROM ({partial_sql}) ORDER BY k1, k2").fetchall(),
                )
        finally:
            con.close()

        # 6) Unqualified inner column shadowing outer column (`WHERE b.k = k` resolves to `b.k = b.k`,
        #    uncorrelated): b empty->non-empty must flip ALL groups of a and emit TIER2_SOURCE_TABLE_FULL_REFRESH.
        shadow_sql = "SELECT a.k, COUNT(*) AS c FROM a WHERE EXISTS (SELECT 1 FROM b WHERE b.k = k) GROUP BY a.k"
        p_sh = ms.generate_materialized_view(
            schema_nn, f"CREATE VIEW v_sh AS {shadow_sql};", dialect=ms.Dialect.SQLITE
        )
        self.assertEqual([d.code for d in p_sh.strategy_diagnostics], ["TIER2_SOURCE_TABLE_FULL_REFRESH"])
        con = sqlite3.connect(":memory:")
        try:
            con.executescript(schema_nn)
            con.executemany("INSERT INTO a VALUES (?, ?, ?)", [(1, 1, 10), (2, 2, 20)])
            con.commit()
            ms.MaterializedViewManager(con, dialect=ms.Dialect.SQLITE).sync_views(
                [f"CREATE VIEW v_sh AS {shadow_sql};"]
            )
            con.execute("INSERT INTO b VALUES (1, 99)")
            con.commit()
            self.assertEqual(
                con.execute("SELECT * FROM v_sh ORDER BY k").fetchall(),
                con.execute(f"SELECT * FROM ({shadow_sql}) ORDER BY k").fetchall(),
            )
            self.assertEqual(con.execute("SELECT * FROM v_sh ORDER BY k").fetchall(), [(1, 1), (2, 1)])
        finally:
            con.close()

    def test_native_postgres_semijoin_group_scoping(self) -> None:
        dsn = os.environ.get("POSTGRES_DSN")
        if not dsn:
            self.skipTest("POSTGRES_DSN is not set; native PostgreSQL test only")
        eng = sa.create_engine(_engine_url_for_dialect(dsn, ms.Dialect.POSTGRES))
        schema_sql = """
        CREATE TABLE t2_sj_a (id INT PRIMARY KEY, k INT NOT NULL, v INT NOT NULL);
        CREATE INDEX idx_t2_sj_a_k ON t2_sj_a(k);
        CREATE TABLE t2_sj_b (id INT PRIMARY KEY, k INT NOT NULL);
        CREATE INDEX idx_t2_sj_b_k ON t2_sj_b(k);
        """
        try:
            with eng.begin() as conn:
                conn.exec_driver_sql("DROP TABLE IF EXISTS t2_sj_a CASCADE")
                conn.exec_driver_sql("DROP TABLE IF EXISTS t2_sj_b CASCADE")
                for stmt in schema_sql.strip().split(";"):
                    if stmt.strip():
                        conn.exec_driver_sql(stmt)
                conn.exec_driver_sql("INSERT INTO t2_sj_a SELECT g, g, g * 10 FROM generate_series(1, 400) g")
                conn.exec_driver_sql("INSERT INTO t2_sj_b SELECT g, g FROM generate_series(1, 200) g")

            cases = [
                (
                    "mv_t2_sj_ex",
                    "SELECT t2_sj_a.k, COUNT(*) AS cnt, SUM(t2_sj_a.v) AS s FROM t2_sj_a "
                    "WHERE EXISTS (SELECT 1 FROM t2_sj_b WHERE t2_sj_b.k = t2_sj_a.k) GROUP BY t2_sj_a.k",
                    True,
                ),
                (
                    "mv_t2_sj_in",
                    "SELECT t2_sj_a.k, COUNT(*) AS cnt, SUM(t2_sj_a.v) AS s FROM t2_sj_a "
                    "WHERE t2_sj_a.k IN (SELECT t2_sj_b.k FROM t2_sj_b) GROUP BY t2_sj_a.k",
                    True,
                ),
                (
                    "mv_t2_sj_unc",
                    "SELECT t2_sj_a.k, COUNT(*) AS cnt, SUM(t2_sj_a.v) AS s FROM t2_sj_a "
                    "WHERE t2_sj_a.v > (SELECT COALESCE(MAX(t2_sj_b.k), 0) FROM t2_sj_b) GROUP BY t2_sj_a.k",
                    False,
                ),
            ]
            for vname, vsql, expect_scoped in cases:
                with self.subTest(view=vname):
                    try:
                        with eng.begin() as conn:
                            mgr = ms.MaterializedViewManager(conn, dialect=ms.Dialect.POSTGRES)
                            plan = mgr.register_view(f"CREATE VIEW {vname} AS {vsql};")
                            self.assertEqual(plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
                            if expect_scoped:
                                self.assertEqual(plan.strategy_diagnostics, ())
                            else:
                                self.assertEqual(
                                    [d.code for d in plan.strategy_diagnostics],
                                    ["TIER2_SOURCE_TABLE_FULL_REFRESH"],
                                )
                            mv_tbl = plan.backing_table_name
                        with eng.begin() as conn:
                            before = (
                                conn.exec_driver_sql(
                                    "SELECT COALESCE(n_tup_ins + n_tup_upd + n_tup_del, 0) "
                                    "FROM pg_stat_xact_user_tables WHERE relname = %s",
                                    (mv_tbl,),
                                ).scalar()
                                or 0
                            )
                            conn.exec_driver_sql("INSERT INTO t2_sj_b VALUES (9001, 250)")
                            ins, upd, dels = conn.exec_driver_sql(
                                "SELECT COALESCE(n_tup_ins, 0), COALESCE(n_tup_upd, 0), COALESCE(n_tup_del, 0) "
                                "FROM pg_stat_xact_user_tables WHERE relname = %s",
                                (mv_tbl,),
                            ).fetchone()
                            writes = (ins + upd + dels) - before
                            if expect_scoped:
                                self.assertLessEqual(
                                    writes,
                                    6,
                                    f"{vname}: expected O(1) writes, got {writes} (ins={ins}, upd={upd}, del={dels}, before={before})",
                                )
                            mv_rows = conn.exec_driver_sql(f"SELECT * FROM {vname} ORDER BY k").fetchall()
                            live_rows = conn.exec_driver_sql(f"SELECT * FROM ({vsql}) _l ORDER BY k").fetchall()
                            self.assertEqual(mv_rows, live_rows)
                        with eng.begin() as conn:
                            conn.exec_driver_sql("DELETE FROM t2_sj_b WHERE id = 9001")
                    finally:
                        with eng.begin() as conn:
                            ms.MaterializedViewManager(conn, dialect=ms.Dialect.POSTGRES).drop_view(vname)
        finally:
            with eng.begin() as conn:
                conn.exec_driver_sql("DROP TABLE IF EXISTS t2_sj_a CASCADE")
                conn.exec_driver_sql("DROP TABLE IF EXISTS t2_sj_b CASCADE")
            eng.dispose()

    def test_native_mysql_semijoin_group_scoping(self) -> None:
        dsn = os.environ.get("MYSQL_DSN")
        if not dsn:
            self.skipTest("MYSQL_DSN is not set; native MySQL/MariaDB test only")
        eng = sa.create_engine(_engine_url_for_dialect(dsn, ms.Dialect.MYSQL))
        try:
            with eng.begin() as conn:
                conn.exec_driver_sql("DROP TABLE IF EXISTS t2_sj_a")
                conn.exec_driver_sql("DROP TABLE IF EXISTS t2_sj_b")
                conn.exec_driver_sql(
                    "CREATE TABLE t2_sj_a (id INT PRIMARY KEY, k INT NOT NULL, v INT NOT NULL, KEY idx_a_k (k))"
                )
                conn.exec_driver_sql(
                    "CREATE TABLE t2_sj_b (id INT PRIMARY KEY, k INT NOT NULL, KEY idx_b_k (k))"
                )
                a_vals = ", ".join(f"({i}, {i}, {i * 10})" for i in range(1, 401))
                b_vals = ", ".join(f"({i}, {i})" for i in range(1, 201))
                conn.exec_driver_sql(f"INSERT INTO t2_sj_a VALUES {a_vals}")
                conn.exec_driver_sql(f"INSERT INTO t2_sj_b VALUES {b_vals}")

            cases = [
                (
                    "mv_t2_sj_ex",
                    "SELECT t2_sj_a.k, COUNT(*) AS cnt, SUM(t2_sj_a.v) AS s FROM t2_sj_a "
                    "WHERE EXISTS (SELECT 1 FROM t2_sj_b WHERE t2_sj_b.k = t2_sj_a.k) GROUP BY t2_sj_a.k",
                    True,
                ),
                (
                    "mv_t2_sj_in",
                    "SELECT t2_sj_a.k, COUNT(*) AS cnt, SUM(t2_sj_a.v) AS s FROM t2_sj_a "
                    "WHERE t2_sj_a.k IN (SELECT t2_sj_b.k FROM t2_sj_b) GROUP BY t2_sj_a.k",
                    True,
                ),
                (
                    "mv_t2_sj_unc",
                    "SELECT t2_sj_a.k, COUNT(*) AS cnt, SUM(t2_sj_a.v) AS s FROM t2_sj_a "
                    "WHERE t2_sj_a.v > (SELECT COALESCE(MAX(t2_sj_b.k), 0) FROM t2_sj_b) GROUP BY t2_sj_a.k",
                    False,
                ),
            ]
            for vname, vsql, expect_scoped in cases:
                with self.subTest(view=vname):
                    try:
                        with eng.begin() as conn:
                            mgr = ms.MaterializedViewManager(
                                conn, dialect=ms.Dialect.MYSQL, ignore_limitations=True
                            )
                            plan = mgr.register_view(f"CREATE VIEW {vname} AS {vsql};")
                            self.assertEqual(plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
                            if expect_scoped:
                                self.assertEqual(plan.strategy_diagnostics, ())
                            else:
                                self.assertEqual(
                                    [d.code for d in plan.strategy_diagnostics],
                                    ["TIER2_SOURCE_TABLE_FULL_REFRESH"],
                                )
                        with eng.begin() as conn:
                            for stmt in (
                                "INSERT INTO t2_sj_b VALUES (9001, 250)",
                                "INSERT INTO t2_sj_a VALUES (9001, 250, 7)",
                            ):
                                conn.exec_driver_sql("FLUSH STATUS")
                                conn.exec_driver_sql(stmt)
                                status = dict(
                                    conn.exec_driver_sql(
                                        "SHOW SESSION STATUS WHERE Variable_name IN "
                                        "('Handler_write', 'Handler_delete', 'Handler_read_rnd_next')"
                                    ).fetchall()
                                )
                                writes = int(status.get("Handler_write", 0)) + int(status.get("Handler_delete", 0))
                                rnd = int(status.get("Handler_read_rnd_next", 0))
                                if expect_scoped or "t2_sj_a" in stmt:
                                    self.assertLessEqual(
                                        writes, 12, f"{vname} ({stmt}): writes={writes}, rnd={rnd}"
                                    )
                                    self.assertLessEqual(
                                        rnd, 20, f"{vname} ({stmt}): writes={writes}, rnd={rnd}"
                                    )
                            mv_rows = conn.exec_driver_sql(f"SELECT * FROM {vname} ORDER BY k").fetchall()
                            live_rows = conn.exec_driver_sql(f"SELECT * FROM ({vsql}) _l ORDER BY k").fetchall()
                            self.assertEqual(mv_rows, live_rows)
                            conn.exec_driver_sql("DELETE FROM t2_sj_b WHERE id = 9001")
                            conn.exec_driver_sql("DELETE FROM t2_sj_a WHERE id = 9001")
                    finally:
                        with eng.begin() as conn:
                            ms.MaterializedViewManager(
                                conn, dialect=ms.Dialect.MYSQL, ignore_limitations=True
                            ).drop_view(vname)
        finally:
            with eng.begin() as conn:
                conn.exec_driver_sql("DROP TABLE IF EXISTS t2_sj_a")
                conn.exec_driver_sql("DROP TABLE IF EXISTS t2_sj_b")
            eng.dispose()

    def test_semijoin_column_alias_list_and_having_subquery_diagnostic(self) -> None:
        schema = (
            "CREATE TABLE a (id INT PRIMARY KEY, k INT NOT NULL, v INT NOT NULL);"
            "CREATE TABLE b (x INT PRIMARY KEY, k INT NOT NULL);"
            "CREATE TABLE c (id INT PRIMARY KEY, v INT NOT NULL);"
        )
        # 1) Positional column-alias list renames b's columns (q.k -> b.x), so
        #    semi-join scoping must not scope b writes by b.k.
        plan_col_alias = ms.generate_materialized_view(
            schema,
            "CREATE VIEW mv_ca AS SELECT a.k, COUNT(*) AS n FROM a "
            "WHERE EXISTS (SELECT 1 FROM b AS q(k, x) WHERE q.k = a.k) GROUP BY a.k;",
            dialect=ms.Dialect.POSTGRES,
        )
        self.assertEqual(plan_col_alias.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
        self.assertIn(
            "TIER2_SOURCE_TABLE_FULL_REFRESH",
            [d.code for d in plan_col_alias.strategy_diagnostics],
        )

        # 2) A view with both a non-scoped WHERE subquery on b and a HAVING
        #    scalar subquery on c must announce both fallbacks.
        plan_both = ms.generate_materialized_view(
            schema,
            "CREATE VIEW mv_hb AS SELECT a.k, COUNT(*) AS n FROM a "
            "WHERE a.v > (SELECT COALESCE(MAX(b.k), 0) FROM b) "
            "GROUP BY a.k HAVING COUNT(*) > (SELECT COALESCE(MAX(c.v), 0) FROM c);",
            dialect=ms.Dialect.POSTGRES,
        )
        self.assertEqual(plan_both.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
        codes = {d.code for d in plan_both.strategy_diagnostics}
        self.assertIn("HAVING_SUBQUERY_AGGREGATE_FALLBACK", codes)
        self.assertIn("TIER2_SOURCE_TABLE_FULL_REFRESH", codes)


if __name__ == "__main__":
    unittest.main(verbosity=2)

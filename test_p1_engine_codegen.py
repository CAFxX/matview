"""
Comprehensive tests for Engine & Version-Specific Optimal Code Generation:
1. P1 Bug #11: PostgreSQL NULLIF variance division-by-zero guards & live evaluation.
2. P1 Bug #13: MySQL 8.0.19+/8.4/9.7 row-alias upsert syntax vs MySQL 5.7 vs MariaDB VALUES().
3. PostgreSQL 15+ MERGE atomic set-based refresh/backfill & FILLFACTOR.
4. SQLite clustered composite-PK WITHOUT ROWID backing/aux tables & RETURNING in drop_view.
"""

import math
import os
import random
import sqlite3
import unittest
import warnings
from dataclasses import replace

import sqlglot
from typing import Any, Dict, Optional, Set, Tuple
from urllib.parse import urlparse

from sqlglot import exp

from test_matview_sync import FLOAT_OPT_IN, SQLITE_FLOAT_OPT_IN, pin_native_plan
from matview_sync import (
    Dialect,
    EngineVersion,
    IncrementalViewCompiler,
    MaintenanceStrategy,
    MaterializedViewManager,
    TableSchema,
    UnsupportedMaterializedViewError,
    generate_materialized_view,
    generate_materialized_views,
    parse_engine_version,
    parse_table_schema,
)
from matview.diagnostics import DiagnosedRefusal, Strategy


def _pg_distinct_aux_ddls(ddls: list[str]) -> list[str]:
    """The DISTINCT auxiliary CREATE TABLE statements (by table name, from the sqlglot AST)."""
    out = []
    for ddl in ddls:
        table = sqlglot.parse_one(ddl, read="postgres").find(exp.Table)
        if table is not None and table.name.startswith("__matview_dist_"):
            out.append(ddl)
    return out


def _pg_fillfactor(ddl: str) -> Optional[int]:
    """The fillfactor storage parameter of a PostgreSQL CREATE TABLE, from the sqlglot AST."""
    props = sqlglot.parse_one(ddl, read="postgres").args.get("properties")
    for prop in props.expressions if props is not None else ():
        if isinstance(prop, exp.Property) and prop.name.lower() == "fillfactor":
            return int(prop.args["value"].name)
    return None


class TestPostgresVarianceNullifGuards(unittest.TestCase):
    """Verifies P1 Bug #11: PostgreSQL NULLIF division-by-zero guards in variance formulas."""

    def test_postgres_variance_sql_contains_nullif_guards(self):
        """PG variance SQL from _variance_formula_sql must contain NULLIF({cnt}, 0) and NULLIF({denom}, 0)."""
        schema_sql = "CREATE TABLE metrics (id INT PRIMARY KEY, grp INT, val DOUBLE PRECISION);"
        schemas = parse_table_schema(schema_sql)
        view_sql = "CREATE VIEW mv_var AS SELECT grp, VAR_SAMP(val) AS metric_val FROM metrics GROUP BY grp;"
        plan = generate_materialized_view(schemas, view_sql, dialect=Dialect.POSTGRES, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
        compiler = IncrementalViewCompiler(schemas, plan.view_spec, dialect=Dialect.POSTGRES, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)

        # 1. PostgreSQL sample variance & stddev
        pg_var_samp = compiler._variance_formula_sql("new_cnt", "new_sum", "new_sum2", is_sample=True, is_stddev=False)
        self.assertIn("NULLIF(new_cnt, 0)", pg_var_samp)
        self.assertIn("NULLIF((new_cnt - 1), 0)", pg_var_samp)
        self.assertIn("DOUBLE PRECISION", pg_var_samp)

        pg_std_samp = compiler._variance_formula_sql("new_cnt", "new_sum", "new_sum2", is_sample=True, is_stddev=True)
        self.assertIn("SQRT(", pg_std_samp)
        self.assertIn("NULLIF((new_cnt - 1), 0)", pg_std_samp)

        # 2. PostgreSQL population variance & stddev
        pg_var_pop = compiler._variance_formula_sql("new_cnt", "new_sum", "new_sum2", is_sample=False, is_stddev=False)
        self.assertIn("NULLIF(new_cnt, 0)", pg_var_pop)

        # 3. MySQL safe guards
        compiler_mysql = IncrementalViewCompiler(schemas, plan.view_spec, dialect=Dialect.MYSQL, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
        my_var = compiler_mysql._variance_formula_sql("c", "s", "s2", is_sample=True, is_stddev=False)
        self.assertIn("NULLIF(c, 0)", my_var)
        self.assertIn("NULLIF((c - 1), 0)", my_var)

        # 4. SQLite safe guards
        compiler_sqlite = IncrementalViewCompiler(
            schemas, plan.view_spec, dialect=Dialect.SQLITE, accept_limitations=SQLITE_FLOAT_OPT_IN
        )
        sq_var = compiler_sqlite._variance_formula_sql("c", "s", "s2", is_sample=True, is_stddev=False)
        self.assertIn("NULLIF((c - 1), 0)", sq_var)

    def test_sqlite_live_sample_variance_evaluation_boundaries(self):
        """Live evaluation of variance/stddev at N=0, N=1, N=2 rows without division-by-zero errors."""
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE sample_data (id INTEGER PRIMARY KEY, grp INTEGER, val REAL);")

        view_sql = (
            "CREATE VIEW mv_stats AS "
            "SELECT grp, "
            "       COUNT(val) AS cnt, "
            "       SUM(val) AS total, "
            "       VAR_POP(val) AS v_pop, "
            "       VAR_SAMP(val) AS v_samp, "
            "       STDDEV_POP(val) AS s_pop, "
            "       STDDEV_SAMP(val) AS s_samp "
            "FROM sample_data GROUP BY grp;"
        )

        manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
        manager.register_view(view_sql, populate=True, accept_limitations=SQLITE_FLOAT_OPT_IN)

        # 1. N = 0 rows: query view, must return empty (no groups)
        rows = conn.execute("SELECT * FROM mv_stats;").fetchall()
        self.assertEqual(len(rows), 0)

        # 2. Insert 1 row: N = 1 (denom = 0 for sample variance)
        conn.execute("INSERT INTO sample_data VALUES (1, 100, 42.0);")
        row = conn.execute("SELECT cnt, total, v_pop, v_samp, s_pop, s_samp FROM mv_stats WHERE grp = 100;").fetchone()
        self.assertIsNotNone(row)
        cnt, total, v_pop, v_samp, s_pop, s_samp = row
        self.assertEqual(cnt, 1)
        self.assertEqual(total, 42.0)
        self.assertEqual(v_pop, 0.0)
        self.assertEqual(s_pop, 0.0)
        self.assertIsNone(v_samp, "VAR_SAMP with N=1 must be NULL, not division by zero")
        self.assertIsNone(s_samp, "STDDEV_SAMP with N=1 must be NULL, not division by zero")

        # 3. Insert 2nd row: N = 2
        conn.execute("INSERT INTO sample_data VALUES (2, 100, 48.0);")
        row = conn.execute("SELECT cnt, total, v_pop, v_samp, s_pop, s_samp FROM mv_stats WHERE grp = 100;").fetchone()
        cnt, total, v_pop, v_samp, s_pop, s_samp = row
        self.assertEqual(cnt, 2)
        self.assertEqual(total, 90.0)
        # vals: 42, 48. mean = 45. diffs: -3, +3. sq diffs: 9, 9.
        # sum sq diffs = 18.
        # pop var = 18 / 2 = 9.0, pop stddev = 3.0
        # samp var = 18 / 1 = 18.0, samp stddev = sqrt(18) = 4.24264...
        self.assertEqual(v_pop, 9.0)
        self.assertEqual(s_pop, 3.0)
        self.assertEqual(v_samp, 18.0)
        self.assertEqual(s_samp, math.sqrt(18.0))

        # 4. Delete 1 row: back to N = 1
        conn.execute("DELETE FROM sample_data WHERE id = 2;")
        row = conn.execute("SELECT cnt, total, v_pop, v_samp, s_pop, s_samp FROM mv_stats WHERE grp = 100;").fetchone()
        cnt, total, v_pop, v_samp, s_pop, s_samp = row
        self.assertEqual(cnt, 1)
        self.assertEqual(total, 42.0)
        self.assertEqual(v_pop, 0.0)
        self.assertIsNone(v_samp)
        self.assertIsNone(s_samp)

        # 5. Delete last row: back to N = 0
        conn.execute("DELETE FROM sample_data WHERE id = 1;")
        rows = conn.execute("SELECT * FROM mv_stats;").fetchall()
        self.assertEqual(len(rows), 0)
        conn.close()


class TestMySQLRowAliasUpsertCodegen(unittest.TestCase):
    """Verifies P1 Bug #13: modern row-alias upsert syntax in MySQL 8.0.19+ vs MySQL 5.7 vs MariaDB."""

    def setUp(self):
        self.schema_sql = (
            "CREATE TABLE sales (\n"
            "    id INT PRIMARY KEY,\n"
            "    dept VARCHAR(32) NOT NULL,\n"
            "    region VARCHAR(32) NOT NULL,\n"
            "    amount DECIMAL(10, 2) NOT NULL\n"
            ");"
        )
        self.schemas = parse_table_schema(self.schema_sql)

    def test_mysql_84_and_97_row_alias_projection_views(self):
        """MySQL >= 8.0.19 emits VALUES (...) AS __mv_new ON DUPLICATE KEY UPDATE col = __mv_new.col."""
        view_sql = "CREATE VIEW mv_proj AS SELECT id, dept, region, amount FROM sales;"
        for ver_str in ("mysql:8.0.20", "mysql:8.4.0", "mysql:9.7.0"):
            plan = generate_materialized_view(
                self.schemas,
                view_sql,
                dialect=Dialect.MYSQL,
                engine_version=ver_str,
                ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
            )
            trigger_sql = "\n".join(plan.trigger_ddls)
            self.assertIn("AS __mv_new", trigger_sql, f"Expected row alias in {ver_str}")
            self.assertIn("__mv_new.", trigger_sql, f"Expected __mv_new column reference in {ver_str}")
            self.assertNotIn("VALUES(", trigger_sql, f"Deprecated VALUES() found in {ver_str}")

    def test_mysql_84_and_97_row_alias_union_all_views(self):
        """MySQL >= 8.0.19 emits SELECT * FROM (...) AS __mv_new for UNION ALL triggers."""
        schema_sql = (
            "CREATE TABLE branch_a (id INT PRIMARY KEY, val INT NOT NULL);\n"
            "CREATE TABLE branch_b (id INT PRIMARY KEY, val INT NOT NULL);"
        )
        schemas = parse_table_schema(schema_sql)
        view_sql = "CREATE VIEW mv_union AS SELECT id, val FROM branch_a UNION ALL SELECT id, val FROM branch_b;"
        for ver_str in ("mysql:8.4.0", "mysql:9.7.0"):
            plan = generate_materialized_view(
                schemas,
                view_sql,
                dialect=Dialect.MYSQL,
                engine_version=ver_str,
                ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
            )
            trigger_sql = "\n".join(plan.trigger_ddls)
            self.assertIn("AS __mv_new", trigger_sql, f"Expected row alias in {ver_str}")
            self.assertIn("__mv_new.val", trigger_sql, f"Expected __mv_new.val in {ver_str}")
            self.assertNotIn("VALUES(", trigger_sql, f"Deprecated VALUES() found in {ver_str}")

    def test_mysql_84_and_97_backfill_chunk_upsert_derived_table_alias(self):
        """MySQL >= 8.0.19 chunk backfill wraps SELECT in derived table AS __mv_src."""
        view_sql = "CREATE VIEW mv_agg AS SELECT dept, SUM(amount) AS total FROM sales GROUP BY dept;"
        for ver_str in ("mysql:8.4.0", "mysql:9.7.0"):
            plan = generate_materialized_view(
                self.schemas,
                view_sql,
                dialect=Dialect.MYSQL,
                engine_version=ver_str,
                incremental_backfill=True,
                ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
            )
            self.assertIsNotNone(plan.incremental_backfill_spec)
            chunk_sql = "\n".join(plan.incremental_backfill_spec.chunk_sql_templates)
            self.assertIn("AS __mv_src", chunk_sql, f"Expected derived table alias in {ver_str}")
            self.assertIn("__mv_src.", chunk_sql, f"Expected __mv_src column reference in {ver_str}")
            self.assertNotIn("VALUES(", chunk_sql, f"Deprecated VALUES() found in {ver_str}")

    def test_mysql_84_and_97_incremental_populate_statements_use_mv_init_alias(self):
        """MySQL >= 8.0.19 get_populate_statements uses __mv_src (pk_range_fold) or __mv_init (offset_batch) without VALUES()."""
        # Non-INT PK projection exercises offset_batch (__mv_init)
        schemas_str_pk = parse_table_schema(
            "CREATE TABLE sales_str (id VARCHAR(32) PRIMARY KEY, dept VARCHAR(32), amount INT);"
        )
        view_str = "CREATE VIEW mv_proj_str AS SELECT id, dept, amount FROM sales_str;"
        # INT PK projection exercises pk_range_fold (__mv_src)
        view_int = "CREATE VIEW mv_proj AS SELECT id, dept, amount FROM sales;"
        for ver_str in ("mysql:8.4.0", "mysql:9.7.0"):
            plan_str = generate_materialized_view(
                schemas_str_pk,
                view_str,
                dialect=Dialect.MYSQL,
                engine_version=ver_str,
                incremental_backfill=True,
                ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
            )
            pop_str = "\n".join(plan_str.get_populate_statements(incremental_backfill=True))
            self.assertIn("__mv_init.", pop_str, f"Expected __mv_init column reference in {ver_str}")
            self.assertNotIn("VALUES(", pop_str, f"Deprecated VALUES() found in {ver_str}")

            plan_int = generate_materialized_view(
                self.schemas,
                view_int,
                dialect=Dialect.MYSQL,
                engine_version=ver_str,
                incremental_backfill=True,
                ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
            )
            pop_int = "\n".join(plan_int.get_populate_statements(incremental_backfill=True))
            self.assertIn("AS __mv_src", pop_int, f"Expected __mv_src derived alias in {ver_str}")
            self.assertIn("__mv_src.", pop_int, f"Expected __mv_src column reference in {ver_str}")
            self.assertNotIn("__mv_new.", pop_int, f"Dangling __mv_new in chunk SELECT in {ver_str}")
            self.assertNotIn("VALUES(", pop_int, f"Deprecated VALUES() found in {ver_str}")

    def test_mysql_and_mariadb_omit_native_statistic_self_assignments(self):
        """Native-stat columns are recomputed after the locking write, not self-assigned.

        Inspects the parsed (sqlglot) statements before they are wrapped in trigger
        bodies, and the incremental-backfill chunk templates."""
        import sqlglot
        from unittest import mock
        from sqlglot import exp as sqlglot_exp
        from matview.dialects.emitters import DialectEmitMixin

        view_sql = (
            "CREATE VIEW mv_stats AS "
            "SELECT dept, VAR_POP(amount) AS variance, "
            "STDDEV_POP(amount) AS deviation "
            "FROM sales GROUP BY dept;"
        )
        deferred = {"variance", "deviation"}
        store = "__matview_store_mv_stats"

        def assignments(stmt: str):
            """(target column, value) of every SET / ON DUPLICATE KEY UPDATE assignment."""
            tree = sqlglot.parse_one(stmt, read="mysql")
            for eq in tree.find_all(sqlglot_exp.EQ):
                parent = eq.parent
                if isinstance(parent, (sqlglot_exp.Update, sqlglot_exp.OnConflict)) and isinstance(eq.this, sqlglot_exp.Column):
                    yield eq.this.name, eq.expression

        for ver_str in ("mysql:8.4.0", "mariadb:11.8.0"):
            captured = []
            emit = DialectEmitMixin._emit_dialect_triggers_for_table

            def spy(self, *args, **kwargs):
                captured.append(kwargs)
                return emit(self, *args, **kwargs)

            with mock.patch.object(DialectEmitMixin, "_emit_dialect_triggers_for_table", spy):
                plan = generate_materialized_view(
                    self.schemas,
                    view_sql,
                    dialect=Dialect.MYSQL,
                    engine_version=ver_str,
                    incremental_backfill=True,
                    ignore_limitations=True,
                    accept_limitations=FLOAT_OPT_IN,
                )
            self.assertEqual(len(captured), 1, ver_str)
            stmts = [
                stmt
                for key in ("ins_stmts", "del_stmts", "upd_old_stmts", "upd_new_stmts")
                for stmt in captured[0][key] or []
            ]
            # Chunk templates are bound with (cursor_pk, upper_pk), like the backfill does.
            stmts += [tmpl % ("0", "1000") for tmpl in plan.incremental_backfill_spec.chunk_sql_templates]
            self.assertGreater(len(stmts), 4, ver_str)
            assigned = [(stmt, col, val) for stmt in stmts for col, val in assignments(stmt)]
            self_assigned = [
                (col, stmt) for stmt, col, val in assigned
                if col in deferred
                and isinstance(val, sqlglot_exp.Column)
                and val.name == col
                and val.table in ("", store)
            ]
            self.assertEqual(self_assigned, [], ver_str)
            # The follow-up native recompute still writes every deferred column,
            # and the hidden row counter keeps every upsert clause non-empty.
            recomputed = {col for _, col, val in assigned if col in deferred}
            self.assertEqual(recomputed, deferred, ver_str)
            self.assertIn("__mv_row_count", {col for _, col, _ in assigned}, ver_str)

    def test_mysql_57_retains_legacy_values_syntax(self):
        """MySQL 5.7 (which lacks row alias upsert) must retain VALUES() for compatibility."""
        view_sql = "CREATE VIEW mv_proj AS SELECT id, dept, region, amount FROM sales;"
        plan = generate_materialized_view(
            self.schemas,
            view_sql,
            dialect=Dialect.MYSQL,
            engine_version="mysql:5.7.0",
            ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        trigger_sql = "\n".join(plan.trigger_ddls)
        self.assertIn("VALUES(", trigger_sql, "Expected legacy VALUES() in MySQL 5.7")
        self.assertNotIn("AS __mv_new", trigger_sql, "MySQL 5.7 must not emit modern row alias")

    def test_mariadb_1011_and_118_retains_values_syntax(self):
        """MariaDB does not support MySQL row alias upsert syntax and must retain VALUES()."""
        view_sql = "CREATE VIEW mv_proj AS SELECT id, dept, region, amount FROM sales;"
        for ver_str in ("mariadb:10.11.0", "mariadb:11.8.0", "mariadb:12.3.0"):
            plan = generate_materialized_view(
                self.schemas,
                view_sql,
                dialect=Dialect.MYSQL,
                engine_version=ver_str,
                ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
            )
            trigger_sql = "\n".join(plan.trigger_ddls)
            self.assertIn("VALUES(", trigger_sql, f"Expected VALUES() in {ver_str}")
            self.assertNotIn("AS __mv_new", trigger_sql, f"{ver_str} must not emit MySQL row alias")


class TestPostgresMergeAndFillfactor(unittest.TestCase):
    """Verifies PostgreSQL 15+ MERGE codegen and configurable FILLFACTOR on backing tables."""

    def setUp(self):
        self.schema_sql = (
            "CREATE TABLE events (\n"
            "    id INT PRIMARY KEY,\n"
            "    category VARCHAR(64) NOT NULL,\n"
            "    metric DOUBLE PRECISION NOT NULL\n"
            ");"
        )
        self.schemas = parse_table_schema(self.schema_sql)

    def test_postgres_15_and_18_uses_merge_for_chunk_backfill(self):
        """PostgreSQL 15+ uses atomic MERGE INTO ... USING (...) AS __mv_src for chunk backfill."""
        view_sql = "CREATE VIEW mv_events AS SELECT category, SUM(metric) AS total FROM events GROUP BY category;"
        for ver_str in ("postgres:15.0", "postgres:16.0", "postgres:17.0", "postgres:18.0"):
            plan = generate_materialized_view(
                self.schemas,
                view_sql,
                dialect=Dialect.POSTGRES,
                engine_version=ver_str,
                incremental_backfill=True, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
            )
            self.assertIsNotNone(plan.incremental_backfill_spec)
            chunk_sql = "\n".join(plan.incremental_backfill_spec.chunk_sql_templates)
            self.assertIn("MERGE INTO", chunk_sql, f"Expected MERGE INTO in {ver_str}")
            self.assertIn("USING (", chunk_sql, f"Expected USING (...) in {ver_str}")
            self.assertIn("AS __mv_src", chunk_sql, f"Expected source alias __mv_src in {ver_str}")
            self.assertIn("WHEN MATCHED THEN", chunk_sql, f"Expected WHEN MATCHED in {ver_str}")
            self.assertIn("WHEN NOT MATCHED THEN", chunk_sql, f"Expected WHEN NOT MATCHED in {ver_str}")
            self.assertNotIn("ON CONFLICT", chunk_sql, f"PostgreSQL 15+ chunk backfill should use MERGE, not ON CONFLICT")

    def test_postgres_14_retains_on_conflict_for_chunk_backfill(self):
        """PostgreSQL 14 retains ON CONFLICT DO UPDATE for chunk backfill."""
        view_sql = "CREATE VIEW mv_events AS SELECT category, SUM(metric) AS total FROM events GROUP BY category;"
        plan = generate_materialized_view(
            self.schemas,
            view_sql,
            dialect=Dialect.POSTGRES,
            engine_version="postgres:14.0",
            incremental_backfill=True, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        self.assertIsNotNone(plan.incremental_backfill_spec)
        chunk_sql = "\n".join(plan.incremental_backfill_spec.chunk_sql_templates)
        self.assertIn("ON CONFLICT", chunk_sql, "Expected ON CONFLICT in PostgreSQL 14")
        self.assertNotIn("MERGE INTO", chunk_sql, "PostgreSQL 14 does not support MERGE")

    def test_postgres_15_populate_statements_use_merge(self):
        """PostgreSQL 15+ batched initial populate loop uses MERGE INTO."""
        view_sql = "CREATE VIEW mv_events AS SELECT category, SUM(metric) AS total FROM events GROUP BY category;"
        plan = generate_materialized_view(
            self.schemas,
            view_sql,
            dialect=Dialect.POSTGRES,
            engine_version="postgres:15.0",
            incremental_backfill=True, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        pop_stmts = plan.get_populate_statements(incremental_backfill=True)
        pop_sql = "\n".join(pop_stmts)
        self.assertIn("MERGE INTO", pop_sql, "Expected MERGE INTO in PG 15 populate statements")
        self.assertIn("WHEN MATCHED THEN", pop_sql)
        self.assertIn("WHEN NOT MATCHED THEN", pop_sql)

    def test_postgres_fillfactor_on_backing_and_distinct_aux_tables(self):
        """Mutable backing and DISTINCT auxiliary tables share the configured fillfactor."""
        schema_sql = "CREATE TABLE items (id INT PRIMARY KEY, grp INT, tag VARCHAR(32));"
        schemas = parse_table_schema(schema_sql)
        # View with DISTINCT aggregate produces both backing and auxiliary tables.
        view_sql = "CREATE VIEW mv_items AS SELECT grp, COUNT(DISTINCT tag) AS d_cnt FROM items GROUP BY grp;"

        plan = generate_materialized_view(
            schemas,
            view_sql,
            dialect=Dialect.POSTGRES,
            engine_version="postgres:15.0",
            pg_fillfactor=80,
        )

        self.assertEqual(_pg_fillfactor(plan.backing_table_ddl), 80)
        self.assertTrue(_pg_distinct_aux_ddls(plan.auxiliary_table_ddls))
        for aux_ddl in _pg_distinct_aux_ddls(plan.auxiliary_table_ddls):
            self.assertEqual(_pg_fillfactor(aux_ddl), 80, f"Aux table should have fillfactor: {aux_ddl}")
        # Reader view is a view, not a mutable heap table.
        self.assertNotIn("fillfactor", plan.reader_view_ddl or "")

    def test_postgres_configurable_fillfactor(self):
        """pg_fillfactor parameter is configurable and respects None."""
        view_sql = "CREATE VIEW mv_events AS SELECT category, SUM(metric) AS total FROM events GROUP BY category;"

        # Configurable to 90
        plan90 = generate_materialized_view(
            self.schemas,
            view_sql,
            dialect=Dialect.POSTGRES,
            pg_fillfactor=90, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        self.assertEqual(_pg_fillfactor(plan90.backing_table_ddl), 90)

        # Disabled via None
        plan_none = generate_materialized_view(
            self.schemas,
            view_sql,
            dialect=Dialect.POSTGRES,
            pg_fillfactor=None, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        self.assertIsNone(_pg_fillfactor(plan_none.backing_table_ddl))

        # DISTINCT auxiliary tables are updated in place too: leave page space
        # for __ref_cnt updates, using the same setting as the main backing store.
        distinct_sql = (
            "CREATE VIEW mv_distinct AS "
            "SELECT category, COUNT(DISTINCT metric) AS distinct_metrics "
            "FROM events GROUP BY category;"
        )
        plan_distinct = generate_materialized_view(
            self.schemas,
            distinct_sql,
            dialect=Dialect.POSTGRES,
            pg_fillfactor=90,
            ignore_limitations=True,
            accept_limitations=FLOAT_OPT_IN,
        )
        self.assertTrue(_pg_distinct_aux_ddls(plan_distinct.auxiliary_table_ddls))
        for ddl in _pg_distinct_aux_ddls(plan_distinct.auxiliary_table_ddls):
            self.assertEqual(_pg_fillfactor(ddl), 90)

        plan_distinct_none = generate_materialized_view(
            self.schemas,
            distinct_sql,
            dialect=Dialect.POSTGRES,
            pg_fillfactor=None,
            ignore_limitations=True,
            accept_limitations=FLOAT_OPT_IN,
        )
        self.assertTrue(_pg_distinct_aux_ddls(plan_distinct_none.auxiliary_table_ddls))
        for ddl in _pg_distinct_aux_ddls(plan_distinct_none.auxiliary_table_ddls):
            self.assertIsNone(_pg_fillfactor(ddl))


class TestSQLiteWithoutRowidAndReturning(unittest.TestCase):
    """Verifies SQLite clustered composite-PK WITHOUT ROWID backing/aux tables & RETURNING in drop_view."""

    def test_sqlite_composite_pk_backing_tables_emit_without_rowid(self):
        """SQLite backing tables with composite PK (len >= 2) and NOT NULL columns emit WITHOUT ROWID."""
        schema_sql = (
            "CREATE TABLE order_items (\n"
            "    order_id INT NOT NULL,\n"
            "    item_id INT NOT NULL,\n"
            "    price REAL NOT NULL,\n"
            "    PRIMARY KEY (order_id, item_id)\n"
            ");"
        )
        schemas = parse_table_schema(schema_sql)

        # 1. Group-by view on composite key (order_id, item_id)
        view_sql = (
            "CREATE VIEW mv_comp AS "
            "SELECT order_id, item_id, SUM(price) AS total "
            "FROM order_items GROUP BY order_id, item_id;"
        )
        plan = generate_materialized_view(schemas, view_sql, dialect=Dialect.SQLITE, accept_limitations=SQLITE_FLOAT_OPT_IN)
        self.assertIn("WITHOUT ROWID", plan.backing_table_ddl)

        # 2. Distinct aux table with composite PK also emits WITHOUT ROWID
        view_dist_sql = (
            "CREATE VIEW mv_dist AS "
            "SELECT order_id, COUNT(DISTINCT item_id) AS d_items "
            "FROM order_items GROUP BY order_id;"
        )
        plan_dist = generate_materialized_view(schemas, view_dist_sql, dialect=Dialect.SQLITE, accept_limitations=SQLITE_FLOAT_OPT_IN)
        self.assertTrue(len(plan_dist.auxiliary_table_ddls) > 0)
        probe_ddls = [d for d in plan_dist.auxiliary_table_ddls if "probe_key" in d]
        # The writer-probe table is keyed by `INTEGER PRIMARY KEY` (already its rowid, see below).
        self.assertEqual(len(probe_ddls), 1)
        self.assertIn("probe_key INTEGER PRIMARY KEY", probe_ddls[0])
        self.assertNotIn("WITHOUT ROWID", probe_ddls[0])
        for aux_ddl in plan_dist.auxiliary_table_ddls:
            if aux_ddl not in probe_ddls:
                self.assertIn("WITHOUT ROWID", aux_ddl)

    def test_sqlite_single_pk_backing_tables_emit_without_rowid(self):
        """Single-column NOT NULL non-rowid-alias PK stores are WITHOUT ROWID (one b-tree per row instead of two);
        a store keyed by a single `INTEGER PRIMARY KEY` already is its rowid and keeps it
        (the full rule is table-driven in test_sqlite_table_shapes.py)."""
        schema_sql = "CREATE TABLE users (id INTEGER PRIMARY KEY, dept TEXT, score REAL);"
        schemas = parse_table_schema(schema_sql)
        view_sql = "CREATE VIEW mv_users AS SELECT dept, SUM(score) AS total FROM users GROUP BY dept;"
        plan = generate_materialized_view(schemas, view_sql, dialect=Dialect.SQLITE, accept_limitations=SQLITE_FLOAT_OPT_IN)
        self.assertIn("WITHOUT ROWID", plan.backing_table_ddl)  # __mv_pk TEXT NOT NULL PRIMARY KEY
        glob = generate_materialized_view(
            schemas, "CREATE VIEW mv_glob AS SELECT COUNT(*) AS n FROM users;", dialect=Dialect.SQLITE
        )
        self.assertNotIn("WITHOUT ROWID", glob.backing_table_ddl)  # __mv_global_id INTEGER PRIMARY KEY

    def test_sqlite_live_without_rowid_dml_and_drift_check(self):
        """Live SQLite test: WITHOUT ROWID backing table maintains DML and passes check_schema_drift()."""
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE sales (\n"
            "    store_id INTEGER NOT NULL,\n"
            "    dept_id INTEGER NOT NULL,\n"
            "    amount REAL NOT NULL,\n"
            "    PRIMARY KEY (store_id, dept_id)\n"
            ");"
        )

        view_sql = (
            "CREATE VIEW mv_sales AS "
            "SELECT store_id, dept_id, SUM(amount) AS total, COUNT(*) AS cnt "
            "FROM sales GROUP BY store_id, dept_id;"
        )

        manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=SQLITE_FLOAT_OPT_IN)
        plan = manager.register_view(view_sql, populate=True)

        # Verify backing table in sqlite_master has WITHOUT ROWID
        master_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?;",
            (plan.backing_table_name,),
        ).fetchone()
        self.assertIsNotNone(master_row)
        self.assertIn("WITHOUT ROWID", master_row[0])

        # Perform live DML: INSERT, UPDATE, DELETE
        conn.execute("INSERT INTO sales VALUES (1, 10, 100.0);")
        conn.execute("INSERT INTO sales VALUES (1, 20, 200.0);")
        conn.execute("INSERT INTO sales VALUES (2, 10, 300.0);")

        rows = conn.execute("SELECT store_id, dept_id, total, cnt FROM mv_sales ORDER BY store_id, dept_id;").fetchall()
        self.assertEqual(len(rows), 3)

        # Update an existing row
        conn.execute("UPDATE sales SET amount = 150.0 WHERE store_id = 1 AND dept_id = 10;")
        val = conn.execute("SELECT total FROM mv_sales WHERE store_id = 1 AND dept_id = 10;").fetchone()[0]
        self.assertEqual(val, 150.0)

        # Delete a row
        conn.execute("DELETE FROM sales WHERE store_id = 2 AND dept_id = 10;")
        rows_after = conn.execute("SELECT * FROM mv_sales WHERE store_id = 2 AND dept_id = 10;").fetchall()
        self.assertEqual(len(rows_after), 0)

        # Verify check_schema_drift() returns "ok"
        drift = manager.check_schema_drift()
        self.assertEqual(drift.get("mv_sales"), "ok")
        conn.close()

    def test_sqlite_returning_in_drop_view(self):
        """SQLite 3.35+ drop_view uses RETURNING view_name to confirm catalog deletion."""
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v INT);")

        manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
        manager.register_view("CREATE VIEW mv_test AS SELECT id, v FROM t;", populate=True)

        # drop_view on existing view returns True
        res = manager.drop_view("mv_test")
        self.assertTrue(res)

        # Catalog record must be gone
        cat_count = conn.execute(f"SELECT COUNT(*) FROM {manager.catalog_table} WHERE view_name = 'mv_test';").fetchone()[0]
        self.assertEqual(cat_count, 0)

        # drop_view on non-existent view returns False
        res_nonexistent = manager.drop_view("mv_nonexistent")
        self.assertFalse(res_nonexistent)
        conn.close()


class TestDerivedAliasContractValidation(unittest.TestCase):
    """Validates via sqlglot AST that every __mv_src / __mv_new ref matches an inner SELECT alias."""

    def _assert_subquery_aliases_cover_refs(self, sql_stmt: str, alias_name: str, sg_dialect: str) -> None:
        import re
        import sqlglot
        from sqlglot import exp

        parsed = sqlglot.parse_one(sql_stmt.replace("%s", "0"), read=sg_dialect)
        subq = None
        for node in parsed.find_all(exp.Subquery):
            if node.alias == alias_name:
                subq = node
                break
        self.assertIsNotNone(subq, f"Missing subquery alias {alias_name} in:\n{sql_stmt}")
        sel = subq.this
        self.assertIsInstance(sel, exp.Select, f"Expected SELECT inside {alias_name}:\n{sql_stmt}")
        projected_aliases = {expr.alias for expr in sel.expressions if expr.alias}
        refs = set(re.findall(rf"\b{re.escape(alias_name)}\.([A-Za-z_][A-Za-z0-9_]*|`[^`]+`|\"[^\"]+\")", sql_stmt))
        cleaned_refs = {r.strip('`"') for r in refs}
        self.assertGreater(len(cleaned_refs), 0, f"Expected column references to {alias_name} in:\n{sql_stmt}")
        self.assertTrue(
            cleaned_refs.issubset(projected_aliases),
            f"Missing inner aliases for {alias_name}: refs={cleaned_refs}, aliases={projected_aliases}\nSQL:\n{sql_stmt}",
        )

    def test_mysql_84_derived_table_aliases_and_global_having_placement(self) -> None:
        schemas = parse_table_schema(
            "CREATE TABLE items (id INT PRIMARY KEY, grp VARCHAR(32) NOT NULL, tag VARCHAR(32), val INT NOT NULL);"
        )
        # 1. pk_range_fold
        p_grp = generate_materialized_view(
            schemas,
            "CREATE VIEW mv_grp AS SELECT grp, SUM(val) AS tot FROM items GROUP BY grp;",
            dialect=Dialect.MYSQL,
            engine_version="mysql:8.4.0",
            incremental_backfill=True,
            ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        self._assert_subquery_aliases_cover_refs(p_grp.incremental_backfill_spec.chunk_sql_templates[0], "__mv_src", "mysql")

        # 2. global aggregate incremental populate HAVING placement
        p_glob = generate_materialized_view(
            schemas,
            "CREATE VIEW mv_glob AS SELECT SUM(val) AS tot FROM items;",
            dialect=Dialect.MYSQL,
            engine_version="mysql:8.4.0",
            incremental_backfill=True,
            ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        pop_sql = "\n".join(p_glob.get_populate_statements(incremental_backfill=True))
        self.assertIn("HAVING COUNT(*) > 0\n) AS __mv_src\nON DUPLICATE KEY UPDATE", pop_sql)
        self.assertNotIn(") AS __mv_src\nHAVING COUNT(*) > 0", pop_sql)

        # 3. group_key_batch distinct aux + main
        p_dist = generate_materialized_view(
            schemas,
            "CREATE VIEW mv_dist AS SELECT grp, COUNT(DISTINCT tag) AS dc, SUM(val) AS sv FROM items GROUP BY grp;",
            dialect=Dialect.MYSQL,
            engine_version="mysql:8.4.0",
            incremental_backfill=True,
            ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        for tmpl in p_dist.incremental_backfill_spec.chunk_sql_templates:
            self._assert_subquery_aliases_cover_refs(tmpl.format(placeholders="'A'"), "__mv_src", "mysql")

    def test_postgres_15_merge_using_aliases_across_pk_and_group_key_batch(self) -> None:
        schemas = parse_table_schema(
            "CREATE TABLE items (id INT PRIMARY KEY, grp VARCHAR(32) NOT NULL, tag VARCHAR(32), val INT NOT NULL);"
        )
        for view_sql, fmt_ph in (
            ("CREATE VIEW mv_grp AS SELECT grp, SUM(val) AS tot FROM items GROUP BY grp;", False),
            ("CREATE VIEW mv_dist AS SELECT grp, COUNT(DISTINCT tag) AS dc, SUM(val) AS sv FROM items GROUP BY grp;", True),
        ):
            plan = generate_materialized_view(
                schemas,
                view_sql,
                dialect=Dialect.POSTGRES,
                engine_version="postgres:15.0",
                incremental_backfill=True,
            )
            for tmpl in plan.incremental_backfill_spec.chunk_sql_templates:
                sql = tmpl.format(placeholders="'A'") if fmt_ph else tmpl
                self._assert_subquery_aliases_cover_refs(sql, "__mv_src", "postgres")

    def test_mysql_84_projection_chunk_upsert_aliases(self) -> None:
        schemas = parse_table_schema(
            "CREATE TABLE items (id INT PRIMARY KEY, grp VARCHAR(32) NOT NULL, val INT NOT NULL);"
        )
        schemas_no_pk = parse_table_schema(
            "CREATE TABLE logs (grp VARCHAR(32) NOT NULL, val INT NOT NULL);"
        )
        p_proj = generate_materialized_view(
            schemas,
            "CREATE VIEW mv_proj_pk AS SELECT id, grp, val FROM items;",
            dialect=Dialect.MYSQL,
            engine_version="mysql:8.4.0",
            incremental_backfill=True,
            ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        self._assert_subquery_aliases_cover_refs(p_proj.incremental_backfill_spec.chunk_sql_templates[0], "__mv_src", "mysql")
        p_proj_bag = generate_materialized_view(
            schemas,
            "CREATE VIEW mv_proj_bag AS SELECT grp, val FROM items;",
            dialect=Dialect.MYSQL,
            engine_version="mysql:8.4.0",
            incremental_backfill=True,
            ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        self._assert_subquery_aliases_cover_refs(p_proj_bag.incremental_backfill_spec.chunk_sql_templates[0], "__mv_src", "mysql")
        p_no_pk = generate_materialized_view(
            schemas_no_pk,
            "CREATE VIEW mv_proj_npk AS SELECT grp, val FROM logs;",
            dialect=Dialect.MYSQL,
            engine_version="mysql:8.4.0",
            incremental_backfill=True,
            ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
        )
        pop_sql = "\n".join(p_no_pk.get_populate_statements(incremental_backfill=True))
        self.assertIn("AS __mv_init", pop_sql)
        self.assertNotIn("VALUES(", pop_sql)


class TestNativeEngineCodegenExecution(unittest.TestCase):
    """Live PostgreSQL & MySQL/MariaDB native codegen verification when DSN env vars are set."""

    def test_native_mysql_row_alias_upsert_and_codegen_dml(self) -> None:
        dsn = os.environ.get("MYSQL_DSN")
        if not dsn:
            self.skipTest("MYSQL_DSN is not set; skipping live MySQL/MariaDB codegen execution test")

        import pymysql

        parsed = urlparse(dsn)
        conn = pymysql.connect(
            host=parsed.hostname or "127.0.0.1",
            port=parsed.port or 3306,
            user=parsed.username or "root",
            password=parsed.password or "",
            database=parsed.path.lstrip("/"),
            autocommit=False,
        )
        base_tbl = "t_cg_my_sales"
        mv_proj = "t_cg_my_mv_proj"
        mv_agg = "t_cg_my_mv_agg"
        mgr = MaterializedViewManager(conn, dialect=Dialect.MYSQL, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
        cur = conn.cursor()
        try:
            for vn in (mv_proj, mv_agg):
                try:
                    mgr.drop_view(vn)
                except Exception:
                    pass
                cur.execute(f"DROP VIEW IF EXISTS {vn};")
                cur.execute(f"DROP TABLE IF EXISTS {mgr.object_prefix}store_{vn};")
            cur.execute(f"DROP TABLE IF EXISTS {base_tbl};")
            cur.execute(
                f"CREATE TABLE {base_tbl} (id INT PRIMARY KEY, dept VARCHAR(32) NOT NULL, tag VARCHAR(32), amount INT NOT NULL);"
            )
            cur.executemany(
                f"INSERT INTO {base_tbl} VALUES (%s, %s, %s, %s);",
                [(1, "eng", "t1", 10), (2, "eng", "t1", 30), (3, "eng", "t2", 20), (4, "ops", "t1", 50), (5, "hr", None, 100)],
            )
            conn.commit()

            p_proj = mgr.register_view(
                f"CREATE VIEW {mv_proj} AS SELECT id, dept, amount FROM {base_tbl};",
                populate=True,
                incremental_backfill=True,
                batch_size=2,
            )
            p_agg = mgr.register_view(
                f"CREATE VIEW {mv_agg} AS SELECT dept, SUM(amount) AS s, STDDEV_SAMP(amount) AS sd, COUNT(DISTINCT tag) AS dc FROM {base_tbl} GROUP BY dept;",
                populate=True,
                incremental_backfill=True,
                batch_size=2,
            )

            ev = mgr.engine_version
            if ev.supports_mysql_row_alias_upsert:
                self.assertIn("AS __mv_new", "\n".join(p_proj.trigger_ddls))
                self.assertIn("AS __mv_src", "\n".join(p_proj.incremental_backfill_spec.chunk_sql_templates))
                self.assertIn("AS __mv_init", "\n".join(p_agg.get_populate_statements(incremental_backfill=True)))
                self.assertNotIn("VALUES(", "\n".join(p_proj.trigger_ddls))
            else:
                self.assertIn("VALUES(", "\n".join(p_proj.trigger_ddls))

            cur.execute(f"INSERT INTO {base_tbl} VALUES (6, 'ops', 't2', 90), (7, 'hr', 't9', 200);")
            cur.execute(f"UPDATE {base_tbl} SET amount = 40 WHERE id = 1;")
            cur.execute(f"DELETE FROM {base_tbl} WHERE id = 5;")
            conn.commit()

            cur.execute(f"SELECT id, dept, amount FROM {mv_proj} ORDER BY id;")
            mv_proj_rows = cur.fetchall()
            cur.execute(f"SELECT id, dept, amount FROM {base_tbl} ORDER BY id;")
            self.assertEqual(mv_proj_rows, cur.fetchall())

            cur.execute(f"SELECT dept, s, sd, dc FROM {mv_agg} ORDER BY dept;")
            mv_agg_rows = cur.fetchall()
            # Small single-table view, no secondary index: the original view
            # reads in the recompute's order (PostgreSQL: pinned plan).
            pin_native_plan(cur, mgr.dialect)
            cur.execute(
                f"SELECT dept, SUM(amount) AS s, STDDEV_SAMP(amount) AS sd, COUNT(DISTINCT tag) AS dc FROM {base_tbl} GROUP BY dept ORDER BY dept;"
            )
            ora_agg_rows = cur.fetchall()
            self.assertEqual(len(mv_agg_rows), len(ora_agg_rows))
            for r_mv, r_ora in zip(mv_agg_rows, ora_agg_rows):
                self.assertEqual(r_mv[0], r_ora[0])
                self.assertEqual(r_mv[1], r_ora[1])
                self.assertEqual(r_mv[3], r_ora[3])
                if r_ora[2] is None:
                    self.assertIsNone(r_mv[2])
                else:
                    self.assertEqual(r_mv[2], r_ora[2])
        finally:
            try:
                conn.rollback()
            except Exception:
                pass
            for vn in (mv_proj, mv_agg):
                try:
                    mgr.drop_view(vn)
                except Exception:
                    pass
            try:
                cur.execute(f"DROP TABLE IF EXISTS {base_tbl};")
                conn.commit()
            except Exception:
                pass
            cur.close()
            conn.close()

    def test_native_postgres_merge_and_nullif_variance_execution(self) -> None:
        dsn = os.environ.get("POSTGRES_DSN")
        if not dsn:
            self.skipTest("POSTGRES_DSN is not set; skipping live PostgreSQL codegen execution test")

        import psycopg2

        conn = psycopg2.connect(dsn)
        base_tbl = "t_cg_pg_sales"
        mv_proj = "t_cg_pg_mv_proj"
        mv_agg = "t_cg_pg_mv_agg"
        mgr = MaterializedViewManager(conn, dialect=Dialect.POSTGRES, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
        cur = conn.cursor()
        try:
            for vn in (mv_proj, mv_agg):
                try:
                    mgr.drop_view(vn)
                except Exception:
                    pass
                cur.execute(f"DROP VIEW IF EXISTS {vn} CASCADE;")
                cur.execute(f"DROP TABLE IF EXISTS {mgr.object_prefix}store_{vn} CASCADE;")
            cur.execute(f"DROP TABLE IF EXISTS {base_tbl} CASCADE;")
            cur.execute(
                f"CREATE TABLE {base_tbl} (id INT PRIMARY KEY, dept TEXT NOT NULL, tag TEXT, amount DOUBLE PRECISION NOT NULL);"
            )
            cur.executemany(
                f"INSERT INTO {base_tbl} VALUES (%s, %s, %s, %s);",
                [(1, "eng", "t1", 10.0), (2, "eng", "t1", 30.0), (3, "eng", "t2", 20.0), (4, "ops", "t1", 50.0), (5, "hr", None, 100.0)],
            )
            conn.commit()

            mgr.register_view(
                f"CREATE VIEW {mv_proj} AS SELECT id, dept, amount FROM {base_tbl};",
                populate=True,
                incremental_backfill=True,
                batch_size=2,
            )
            p_agg = mgr.register_view(
                f"CREATE VIEW {mv_agg} AS SELECT dept, SUM(amount) AS s, STDDEV_SAMP(amount) AS sd, COUNT(DISTINCT tag) AS dc FROM {base_tbl} GROUP BY dept;",
                populate=True,
                incremental_backfill=True,
                batch_size=2,
            )

            if mgr.engine_version.supports_pg_merge:
                self.assertIn("MERGE INTO", "\n".join(p_agg.incremental_backfill_spec.chunk_sql_templates))
                self.assertIn("fillfactor = 80", p_agg.backing_table_ddl)

            cur.execute(f"INSERT INTO {base_tbl} VALUES (6, 'ops', 't2', 90.0), (7, 'solo', 's1', 42.0);")
            cur.execute(f"UPDATE {base_tbl} SET amount = 40.0 WHERE id = 1;")
            cur.execute(f"DELETE FROM {base_tbl} WHERE id = 5;")
            conn.commit()

            cur.execute(f"SELECT id, dept, amount FROM {mv_proj} ORDER BY id;")
            mv_proj_rows = cur.fetchall()
            cur.execute(f"SELECT id, dept, amount FROM {base_tbl} ORDER BY id;")
            self.assertEqual(mv_proj_rows, cur.fetchall())

            cur.execute(f"SELECT dept, s, sd, dc FROM {mv_agg} ORDER BY dept;")
            mv_agg_rows = cur.fetchall()
            # Small single-table view, no secondary index: the original view
            # reads in the recompute's order (PostgreSQL: pinned plan).
            pin_native_plan(cur, mgr.dialect)
            cur.execute(
                f"SELECT dept, SUM(amount) AS s, STDDEV_SAMP(amount) AS sd, COUNT(DISTINCT tag) AS dc FROM {base_tbl} GROUP BY dept ORDER BY dept;"
            )
            ora_agg_rows = cur.fetchall()
            self.assertEqual(len(mv_agg_rows), len(ora_agg_rows))
            for r_mv, r_ora in zip(mv_agg_rows, ora_agg_rows):
                self.assertEqual(r_mv[0], r_ora[0])
                self.assertEqual(r_mv[1], r_ora[1])
                self.assertEqual(r_mv[3], r_ora[3])
                if r_ora[2] is None:
                    self.assertIsNone(r_mv[2])
                else:
                    self.assertEqual(r_mv[2], r_ora[2])
        finally:
            try:
                conn.rollback()
            except Exception:
                pass
            for vn in (mv_proj, mv_agg):
                try:
                    mgr.drop_view(vn)
                except Exception:
                    pass
            try:
                cur.execute(f"DROP TABLE IF EXISTS {base_tbl} CASCADE;")
                conn.commit()
            except Exception:
                pass
            cur.close()
            conn.close()

    def test_native_mysql_backfill_unreferenced_pk_update(self) -> None:
        """Native MySQL/MariaDB: mid-backfill UPDATE changing an unreferenced integer
        PK across watermark boundaries on an independent connection stays exact for
        SUM-only grouped views, native-PK projections, and aliased incremental populate."""
        dsn = os.environ.get("MYSQL_DSN")
        if not dsn:
            self.skipTest("MYSQL_DSN is not set; skipping live MySQL/MariaDB unreferenced PK backfill test")
        import threading
        from urllib.parse import urlparse
        import pymysql

        parsed = urlparse(dsn)

        def _connect():
            return pymysql.connect(
                host=parsed.hostname or "127.0.0.1",
                port=parsed.port or 3306,
                user=parsed.username or "root",
                password=parsed.password or "",
                database=parsed.path.lstrip("/"),
                autocommit=False,
            )

        conn = _connect()
        base_tbl = "t_cg_my_unref_pk"
        mv_agg = "v_cg_my_unref_agg"
        mv_proj = "v_cg_my_unref_proj"
        mv_alias = "v_cg_my_unref_alias"
        mgr = MaterializedViewManager(conn, dialect=Dialect.MYSQL, ignore_limitations=True)
        cur = conn.cursor()
        try:
            for vn in (mv_agg, mv_proj, mv_alias):
                try:
                    mgr.drop_view(vn)
                except Exception:
                    pass
                cur.execute(f"DROP VIEW IF EXISTS {vn};")
                cur.execute(f"DROP TABLE IF EXISTS {mgr.object_prefix}store_{vn};")
            cur.execute(f"DROP TABLE IF EXISTS {base_tbl};")
            cur.execute(
                f"CREATE TABLE {base_tbl} (id INT PRIMARY KEY, grp VARCHAR(32) COLLATE utf8mb4_bin NOT NULL, val INT NOT NULL, note VARCHAR(32));"
            )
            cur.executemany(
                f"INSERT INTO {base_tbl} VALUES (%s, %s, %s, %s);",
                [(i, f"g{i % 3}", i * 10, f"n{i}") for i in range(1, 11)],
            )
            conn.commit()

            agg_sql = f"SELECT grp, SUM(val) AS s FROM {base_tbl} GROUP BY grp"
            proj_sql = f"SELECT val FROM {base_tbl}"
            p_agg = mgr.register_view(f"CREATE VIEW {mv_agg} AS {agg_sql};", populate=False)
            p_proj = mgr.register_view(f"CREATE VIEW {mv_proj} AS {proj_sql};", populate=False)

            def _run_with_moves(plan, moves: tuple[str, ...]) -> None:
                worker_errors: list[BaseException] = []

                def on_progress(batch_idx: int, _rows_done: int) -> None:
                    if batch_idx != 1:
                        return
                    done = threading.Event()

                    def worker() -> None:
                        try:
                            c2 = _connect()
                            try:
                                cur2 = c2.cursor()
                                for st in moves:
                                    cur2.execute(st)
                                c2.commit()
                                cur2.close()
                            finally:
                                c2.close()
                        except BaseException as exc:
                            worker_errors.append(exc)
                        finally:
                            done.set()

                    th = threading.Thread(target=worker, daemon=True)
                    th.start()
                    self.assertTrue(done.wait(timeout=15), "MySQL worker timed out")
                    th.join(timeout=1)
                    if worker_errors:
                        raise worker_errors[0]

                batches = mgr.backfill_incrementally(
                    plan, batch_size=3, on_progress=on_progress, snapshot_isolation=False
                )
                self.assertGreaterEqual(batches, 2)

            _run_with_moves(
                p_agg,
                (
                    f"UPDATE {base_tbl} SET note = 'x' WHERE id = 3;",
                    f"UPDATE {base_tbl} SET id = 100 WHERE id = 8;",
                    f"UPDATE {base_tbl} SET id = 0 WHERE id = 7;",
                    f"UPDATE {base_tbl} SET id = 7 WHERE id = 2;",
                ),
            )
            _run_with_moves(
                p_proj,
                (
                    f"UPDATE {base_tbl} SET id = 105 WHERE id = 9;",
                    f"UPDATE {base_tbl} SET id = 9 WHERE id = 1;",
                ),
            )

            # Aliased projection incremental populate procedure executes cleanly
            p_alias = mgr.register_view(
                f"CREATE VIEW {mv_alias} AS SELECT s.val FROM {base_tbl} AS s WHERE s.val >= 20;",
                populate=False,
            )
            for stmt in p_alias.get_populate_statements(incremental_backfill=True):
                cur.execute(stmt)
            conn.commit()

            cur.execute(f"SELECT grp, s FROM {mv_agg} ORDER BY grp;")
            got_agg = cur.fetchall()
            cur.execute(f"{agg_sql} ORDER BY grp;")
            self.assertEqual(got_agg, cur.fetchall())

            cur.execute(f"SELECT val FROM {mv_proj} ORDER BY val;")
            got_proj = cur.fetchall()
            cur.execute(f"{proj_sql} ORDER BY val;")
            self.assertEqual(got_proj, cur.fetchall())

            cur.execute(f"SELECT val FROM {mv_alias} ORDER BY val;")
            got_alias = cur.fetchall()
            cur.execute(f"SELECT s.val FROM {base_tbl} AS s WHERE s.val >= 20 ORDER BY s.val;")
            self.assertEqual(got_alias, cur.fetchall())
        finally:
            try:
                conn.rollback()
            except Exception:
                pass
            for vn in (mv_agg, mv_proj, mv_alias):
                try:
                    mgr.drop_view(vn)
                except Exception:
                    pass
            try:
                cur.execute(f"DROP TABLE IF EXISTS {base_tbl};")
                conn.commit()
            except Exception:
                pass
            cur.close()
            conn.close()

    def test_native_postgres_backfill_unreferenced_pk_update(self) -> None:
        """Native PostgreSQL: mid-backfill UPDATE changing an unreferenced integer PK
        across watermark boundaries on an independent connection stays exact for
        SUM-only grouped views, native-PK projections, and aliased incremental populate."""
        dsn = os.environ.get("POSTGRES_DSN")
        if not dsn:
            self.skipTest("POSTGRES_DSN is not set; skipping live PostgreSQL unreferenced PK backfill test")
        import threading
        import psycopg2

        conn = psycopg2.connect(dsn)
        base_tbl = "t_cg_pg_unref_pk"
        mv_agg = "v_cg_pg_unref_agg"
        mv_proj = "v_cg_pg_unref_proj"
        mv_alias = "v_cg_pg_unref_alias"
        mgr = MaterializedViewManager(conn, dialect=Dialect.POSTGRES)
        cur = conn.cursor()
        try:
            for vn in (mv_agg, mv_proj, mv_alias):
                try:
                    mgr.drop_view(vn)
                except Exception:
                    pass
                cur.execute(f"DROP VIEW IF EXISTS {vn} CASCADE;")
                cur.execute(f"DROP TABLE IF EXISTS {mgr.object_prefix}store_{vn} CASCADE;")
            cur.execute(f"DROP TABLE IF EXISTS {base_tbl} CASCADE;")
            cur.execute(
                f"CREATE TABLE {base_tbl} (id INTEGER PRIMARY KEY, grp TEXT NOT NULL, val INTEGER NOT NULL, note TEXT);"
            )
            cur.executemany(
                f"INSERT INTO {base_tbl} VALUES (%s, %s, %s, %s);",
                [(i, f"g{i % 3}", i * 10, f"n{i}") for i in range(1, 11)],
            )
            conn.commit()

            agg_sql = f"SELECT grp, SUM(val) AS s FROM {base_tbl} GROUP BY grp"
            proj_sql = f"SELECT val FROM {base_tbl}"
            p_agg = mgr.register_view(f"CREATE VIEW {mv_agg} AS {agg_sql};", populate=False)
            p_proj = mgr.register_view(f"CREATE VIEW {mv_proj} AS {proj_sql};", populate=False)

            def _run_with_moves(plan, moves: tuple[str, ...]) -> None:
                worker_errors: list[BaseException] = []

                def on_progress(batch_idx: int, _rows_done: int) -> None:
                    if batch_idx != 1:
                        return
                    done = threading.Event()

                    def worker() -> None:
                        try:
                            c2 = psycopg2.connect(dsn)
                            try:
                                cur2 = c2.cursor()
                                for st in moves:
                                    cur2.execute(st)
                                c2.commit()
                                cur2.close()
                            finally:
                                c2.close()
                        except BaseException as exc:
                            worker_errors.append(exc)
                        finally:
                            done.set()

                    th = threading.Thread(target=worker, daemon=True)
                    th.start()
                    self.assertTrue(done.wait(timeout=15), "PostgreSQL worker timed out")
                    th.join(timeout=1)
                    if worker_errors:
                        raise worker_errors[0]

                batches = mgr.backfill_incrementally(
                    plan, batch_size=3, on_progress=on_progress, snapshot_isolation=False
                )
                self.assertGreaterEqual(batches, 2)

            _run_with_moves(
                p_agg,
                (
                    f"UPDATE {base_tbl} SET note = 'x' WHERE id = 3;",
                    f"UPDATE {base_tbl} SET id = 100 WHERE id = 8;",
                    f"UPDATE {base_tbl} SET id = 0 WHERE id = 7;",
                    f"UPDATE {base_tbl} SET id = 7 WHERE id = 2;",
                ),
            )
            _run_with_moves(
                p_proj,
                (
                    f"UPDATE {base_tbl} SET id = 105 WHERE id = 9;",
                    f"UPDATE {base_tbl} SET id = 9 WHERE id = 1;",
                ),
            )

            # Aliased projection incremental populate DO block executes cleanly
            p_alias = mgr.register_view(
                f"CREATE VIEW {mv_alias} AS SELECT s.val FROM {base_tbl} AS s WHERE s.val >= 20;",
                populate=False,
            )
            for stmt in p_alias.get_populate_statements(incremental_backfill=True):
                cur.execute(stmt)
            conn.commit()

            cur.execute(f"SELECT grp, s FROM {mv_agg} ORDER BY grp;")
            got_agg = cur.fetchall()
            cur.execute(f"{agg_sql} ORDER BY grp;")
            self.assertEqual(got_agg, cur.fetchall())

            cur.execute(f"SELECT val FROM {mv_proj} ORDER BY val;")
            got_proj = cur.fetchall()
            cur.execute(f"{proj_sql} ORDER BY val;")
            self.assertEqual(got_proj, cur.fetchall())

            cur.execute(f"SELECT val FROM {mv_alias} ORDER BY val;")
            got_alias = cur.fetchall()
            cur.execute(f"SELECT s.val FROM {base_tbl} AS s WHERE s.val >= 20 ORDER BY s.val;")
            self.assertEqual(got_alias, cur.fetchall())
        finally:
            try:
                conn.rollback()
            except Exception:
                pass
            for vn in (mv_agg, mv_proj, mv_alias):
                try:
                    mgr.drop_view(vn)
                except Exception:
                    pass
            try:
                cur.execute(f"DROP TABLE IF EXISTS {base_tbl} CASCADE;")
                conn.commit()
            except Exception:
                pass
            cur.close()
            conn.close()


    def test_postgres_join_views_emit_pre_join_view_lock(self) -> None:
        """PostgreSQL algebraic and group-scoped multi-source join views must create
        their per-view lock table and acquire the exclusive view lock row (__mv_id = 0)
        in a separate statement BEFORE joining their transition delta with other sources,
        while single-FROM-item group-scoped views retain per-group locking, and trigger
        names keep a table-independent firing order across sources."""
        schemas = parse_table_schema(
            "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL);"
            "CREATE TABLE d (g INT PRIMARY KEY, name TEXT NOT NULL);",
            dialect=Dialect.POSTGRES,
        )

        # 1. Algebraic join view (Tier 1B)
        alg_plan = generate_materialized_view(
            schemas,
            "CREATE VIEW v_alg_j AS SELECT d.name, SUM(t.v) AS s, COUNT(*) AS c "
            "FROM t JOIN d ON t.g = d.g GROUP BY d.name;",
            dialect=Dialect.POSTGRES,
        )
        self.assertEqual(alg_plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
        lock_tbl = "__matview_lock_v_alg_j"
        self.assertEqual(
            alg_plan.auxiliary_table_names,
            (lock_tbl, "__matview_stg_v_alg_j__t", "__matview_stg_v_alg_j__d"),
        )
        self.assertTrue(
            any(f"CREATE TABLE {lock_tbl}" in ddl for ddl in alg_plan.auxiliary_table_ddls),
            alg_plan.auxiliary_table_ddls,
        )
        fn_ddls = [
            d
            for d in alg_plan.trigger_ddls
            if "CREATE OR REPLACE FUNCTION __matview_fn_sync_" in d and "_bs()" not in d
        ]
        self.assertEqual(len(fn_ddls), 8)  # 2 sources x (ai, au, ad, trunc)
        for ddl in fn_ddls:
            lock_pos = ddl.find(f"INSERT INTO {lock_tbl} (__mv_id, __mv_n) VALUES (0, 1)")
            self.assertNotEqual(lock_pos, -1, f"missing pre-join view lock in:\n{ddl}")
            store_pos = ddl.find(alg_plan.backing_table_name)
            self.assertNotEqual(store_pos, -1, ddl)
            self.assertLess(lock_pos, store_pos, f"view lock must precede backing-store access:\n{ddl}")

        # 2. Group-scoped multi-source join view (Tier 2): exclusive view lock before kset,
        #    NOT FOR SHARE + pre-lock hash, while keeping scoped DELETE/INSERT.
        t2_join_plan = generate_materialized_view(
            schemas,
            "CREATE VIEW v_t2_lj AS SELECT d.name, SUM(t.v) AS s, COUNT(t.v) AS c "
            "FROM d LEFT JOIN t ON t.g = d.g GROUP BY d.name;",
            dialect=Dialect.POSTGRES,
        )
        self.assertEqual(t2_join_plan.strategy, MaintenanceStrategy.GROUP_SCOPED_DELTA)
        t2_lock_tbl = "__matview_lock_v_t2_lj"
        self.assertEqual(tuple(t2_join_plan.auxiliary_table_names), tuple([t2_lock_tbl]))
        t2_fn_ddls = [
            d
            for d in t2_join_plan.trigger_ddls
            if "CREATE OR REPLACE FUNCTION __matview_fn_sync_" in d and "_bs()" not in d
        ]
        self.assertEqual(len(t2_fn_ddls), 8)
        for ddl in t2_fn_ddls:
            lock_pos = ddl.find(f"INSERT INTO {t2_lock_tbl} (__mv_id, __mv_n) VALUES (0, 1)")
            self.assertNotEqual(lock_pos, -1, ddl)
            self.assertNotIn("FOR SHARE", ddl)
            del_pos = ddl.find(f"DELETE FROM {t2_join_plan.backing_table_name}")
            self.assertLess(lock_pos, del_pos, ddl)

        # 3. Single-table group-scoped view must use bounded hash buckets (1..1024),
        #    fillfactor = 50, NO FOR SHARE on row 0, and full-bucket locks on TRUNCATE
        #    or non-base-table (subquery) triggers.
        t2_single_plan = generate_materialized_view(
            schemas,
            "CREATE VIEW v_t2_single AS SELECT g, STRING_AGG(CAST(id AS TEXT), ',' ORDER BY id) AS ids "
            "FROM t GROUP BY g;",
            dialect=Dialect.POSTGRES,
        )
        self.assertEqual(t2_single_plan.strategy, MaintenanceStrategy.GROUP_SCOPED_DELTA)
        self.assertTrue(
            any("WITH (fillfactor = 50)" in d for d in t2_single_plan.auxiliary_table_ddls),
            t2_single_plan.auxiliary_table_ddls,
        )
        self.assertTrue(
            any("generate_series(0, 1024)" in d for d in t2_single_plan.auxiliary_table_ddls),
            t2_single_plan.auxiliary_table_ddls,
        )
        single_ai = next(
            d for d in t2_single_plan.trigger_ddls if "CREATE OR REPLACE FUNCTION __matview_fn_sync_v_t2_single__t_ai" in d
        )
        self.assertNotIn("FOR SHARE", single_ai)
        self.assertIn("((hashtextextended(", single_ai)
        self.assertIn("& 1023) + 1)", single_ai)
        self.assertIn("ORDER BY 1", single_ai)
        single_trunc = next(
            d for d in t2_single_plan.trigger_ddls if "CREATE OR REPLACE FUNCTION __matview_fn_sync_v_t2_single__t_trunc" in d
        )
        self.assertIn("generate_series(0, 1024)", single_trunc)
        self.assertIn("ORDER BY 1", single_trunc)

        # 3b. Subquery-filtered single-source group-scoped view: writes to t use bounded
        #     group buckets, while writes to u (full refresh) lock all buckets 0..1024.
        sub_schemas = parse_table_schema(
            "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL);"
            "CREATE TABLE u (g INT PRIMARY KEY);",
            dialect=Dialect.POSTGRES,
        )
        t2_sub_plan = generate_materialized_view(
            sub_schemas,
            "CREATE VIEW v_t2_sub AS SELECT g, STRING_AGG(CAST(id AS TEXT), ',' ORDER BY id) AS ids "
            "FROM t WHERE g IN (SELECT g FROM u) GROUP BY g;",
            dialect=Dialect.POSTGRES,
        )
        self.assertTrue(
            any("generate_series(0, 1024)" in d for d in t2_sub_plan.auxiliary_table_ddls),
            t2_sub_plan.auxiliary_table_ddls,
        )
        sub_t_ai = next(
            d for d in t2_sub_plan.trigger_ddls if "CREATE OR REPLACE FUNCTION __matview_fn_sync_v_t2_sub__t_ai" in d
        )
        sub_u_ai = next(
            d for d in t2_sub_plan.trigger_ddls if "CREATE OR REPLACE FUNCTION __matview_fn_sync_v_t2_sub__u_ai" in d
        )
        self.assertNotIn("FOR SHARE", sub_t_ai)
        self.assertIn("& 1023) + 1)", sub_t_ai)
        self.assertIn("generate_series(0, 1024)", sub_u_ai)
        self.assertIn("ORDER BY 1", sub_u_ai)

        # 3c. Self-subquery Tier 2 view (base_table also appears in subquery): never uses
        #     per-group buckets, so it must seed and lock only row 0 (not 0..1024).
        t2_self_sub_plan = generate_materialized_view(
            sub_schemas,
            "CREATE VIEW v_t2_self_sub AS SELECT g, STRING_AGG(CAST(id AS TEXT), ',' ORDER BY id) AS ids "
            "FROM t WHERE v > (SELECT AVG(v) FROM t) GROUP BY g;",
            dialect=Dialect.POSTGRES,
        )
        self.assertTrue(
            any("VALUES (0, 0)" in d for d in t2_self_sub_plan.auxiliary_table_ddls),
            t2_self_sub_plan.auxiliary_table_ddls,
        )
        self.assertFalse(
            any("generate_series(0, 1024)" in d for d in t2_self_sub_plan.auxiliary_table_ddls),
            t2_self_sub_plan.auxiliary_table_ddls,
        )
        self_sub_ai = next(
            d for d in t2_self_sub_plan.trigger_ddls if "CREATE OR REPLACE FUNCTION __matview_fn_sync_v_t2_self_sub__t_ai" in d
        )
        self.assertIn("VALUES (0, 1)", self_sub_ai)
        self.assertNotIn("generate_series", self_sub_ai)

        # 3d. HAVING and SELECT-list subqueries: external table u uses full-bucket lock while
        #     base table t uses bounded group buckets; self-subquery in HAVING uses row 0 only.
        t2_having_u = generate_materialized_view(
            sub_schemas,
            "CREATE VIEW v_t2_hav_u AS SELECT g, STRING_AGG(CAST(id AS TEXT), ',' ORDER BY id) AS ids "
            "FROM t GROUP BY g HAVING COUNT(*) > (SELECT COUNT(*) FROM u);",
            dialect=Dialect.POSTGRES,
        )
        self.assertTrue(
            any("generate_series(0, 1024)" in d for d in t2_having_u.auxiliary_table_ddls),
            t2_having_u.auxiliary_table_ddls,
        )
        hav_u_ai = next(
            d for d in t2_having_u.trigger_ddls if "CREATE OR REPLACE FUNCTION __matview_fn_sync_v_t2_hav_u__u_ai" in d
        )
        self.assertIn("generate_series(0, 1024)", hav_u_ai)

        t2_having_self = generate_materialized_view(
            sub_schemas,
            "CREATE VIEW v_t2_hav_self AS SELECT g, STRING_AGG(CAST(id AS TEXT), ',' ORDER BY id) AS ids "
            "FROM t GROUP BY g HAVING SUM(v) > (SELECT AVG(v) FROM t);",
            dialect=Dialect.POSTGRES,
        )
        self.assertFalse(
            any("generate_series(0, 1024)" in d for d in t2_having_self.auxiliary_table_ddls),
            t2_having_self.auxiliary_table_ddls,
        )

        # 4. Trigger firing order between any two views must be identical across every
        #    source table (including underscore/case boundaries and long shared prefixes).
        case_schemas = parse_table_schema(
            'CREATE TABLE "Orders" (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL);'
            "CREATE TABLE dim (g INT PRIMARY KEY, name TEXT NOT NULL);",
            dialect=Dialect.POSTGRES,
        )
        pairs = [
            (
                case_schemas,
                "Orders",
                "dim",
                'CREATE VIEW v AS SELECT dim.name, COUNT(*) AS c FROM "Orders" JOIN dim ON "Orders".g = dim.g GROUP BY dim.name;',
                'CREATE VIEW v_ AS SELECT dim.name, SUM("Orders".v) AS s FROM "Orders" JOIN dim ON "Orders".g = dim.g GROUP BY dim.name;',
            ),
            (
                schemas,
                "t",
                "d",
                "CREATE VIEW very_long_shared_prefix_for_join_view_alpha_one AS "
                "SELECT d.name, COUNT(*) AS c FROM t JOIN d ON t.g = d.g GROUP BY d.name;",
                "CREATE VIEW very_long_shared_prefix_for_join_view_alpha_two AS "
                "SELECT d.name, SUM(t.v) AS s FROM t JOIN d ON t.g = d.g GROUP BY d.name;",
            ),
        ]
        for sc, tbl1, tbl2, sql1, sql2 in pairs:
            p1 = generate_materialized_view(sc, sql1, dialect=Dialect.POSTGRES)
            p2 = generate_materialized_view(sc, sql2, dialect=Dialect.POSTGRES)
            t1_p1 = next(t for t in p1.trigger_names if t.endswith("_ai") and tbl1.lower() in next(d for d in p1.trigger_ddls if f"CREATE TRIGGER {t} " in d).lower())
            t1_p2 = next(t for t in p2.trigger_names if t.endswith("_ai") and tbl1.lower() in next(d for d in p2.trigger_ddls if f"CREATE TRIGGER {t} " in d).lower())
            t2_p1 = next(t for t in p1.trigger_names if t.endswith("_au") and tbl2.lower() in next(d for d in p1.trigger_ddls if f"CREATE TRIGGER {t} " in d).lower())
            t2_p2 = next(t for t in p2.trigger_names if t.endswith("_au") and tbl2.lower() in next(d for d in p2.trigger_ddls if f"CREATE TRIGGER {t} " in d).lower())
            self.assertEqual(t1_p1.lower() < t1_p2.lower(), t2_p1.lower() < t2_p2.lower(), (t1_p1, t1_p2, t2_p1, t2_p2))

    def test_postgres_18_virtual_generated_columns_parsing_codegen_and_fail_closed(self) -> None:
        from matview.engines import UnsupportedMaterializedViewError
        from matview.logical_ir import ColumnDef

        ddl = (
            'CREATE TABLE gv ('
            '  id INT PRIMARY KEY,'
            '  "a b" INT,'
            '  x NUMERIC(10, 2),'
            '  bv BIT VARYING(8),'
            '  v_explicit INT GENERATED ALWAYS AS ("a b" * 2 + 1) VIRTUAL,'
            '  v_default NUMERIC(12, 2) GENERATED ALWAYS AS (x * 1.5),'
            '  v_stored INT GENERATED ALWAYS AS ("a b" + 10) STORED'
            ');'
        )
        schemas = parse_table_schema(ddl, dialect=Dialect.POSTGRES)
        self.assertIn("gv", schemas)
        cols = schemas["gv"].columns
        self.assertTrue(cols["v_explicit"].generated and cols["v_explicit"].generated_virtual)
        self.assertIn('"a b"', cols["v_explicit"].generation_expr or "")
        self.assertTrue(cols["v_default"].generated and cols["v_default"].generated_virtual)
        self.assertIn("1.5", cols["v_default"].generation_expr or "")
        self.assertTrue(cols["v_stored"].generated and not cols["v_stored"].generated_virtual)

        # Trigger functions must NOT expand __mv_n.* / __mv_o.*, and must compute
        # virtual columns via CAST over non-virtual transition columns.
        plan = generate_materialized_view(
            schemas,
            "CREATE VIEW v_gv AS SELECT v_explicit, SUM(v_default) AS s, COUNT(*) AS c FROM gv GROUP BY v_explicit;",
            dialect=Dialect.POSTGRES,
        )
        fn_ddls = [
            d for d in plan.trigger_ddls
            if "CREATE OR REPLACE FUNCTION __matview_fn_sync_" in d
            and "_trunc" not in d.splitlines()[0]
            and "_bs()" not in d.splitlines()[0]
        ]
        self.assertEqual(len(fn_ddls), 3)
        for fn in fn_ddls:
            self.assertNotIn("__mv_n.*", fn)
            self.assertNotIn("__mv_o.*", fn)
            self.assertIn('AS "v_explicit"', fn)
            self.assertIn('AS "v_default"', fn)

        # Standalone PG 18 default-virtual DDL (no VIRTUAL keyword, no BIT VARYING)
        # and partitioned DDL with trailing PARTITION BY LIST (g) must also parse as virtual.
        default_only = parse_table_schema(
            "CREATE TABLE gv_def (id INT PRIMARY KEY, a INT, v INT GENERATED ALWAYS AS (a * 2));"
            "CREATE TABLE gv_p (id INT NOT NULL, g INT NOT NULL, a INT, "
            "v INT GENERATED ALWAYS AS (a + 1) VIRTUAL, PRIMARY KEY (g, id)) PARTITION BY LIST (g);",
            dialect=Dialect.POSTGRES,
        )
        self.assertTrue(default_only["gv_def"].columns["v"].generated_virtual)
        self.assertEqual(default_only["gv_def"].columns["v"].generation_expr, "a * 2")
        self.assertTrue(default_only["gv_p"].columns["v"].generated_virtual)
        self.assertEqual(default_only["gv_p"].columns["v"].generation_expr, "a + 1")

        # Missing generation_expr: unreferenced virtual column (including COUNT(*)) is
        # safely omitted; referenced virtual column fails closed at compile time.
        no_expr_schemas = {
            "gv": TableSchema(
                name="gv",
                columns={
                    "id": ColumnDef("id", "INTEGER", not_null=True, primary_key=True),
                    "g": ColumnDef("g", "INTEGER"),
                    "v": ColumnDef("v", "INTEGER"),
                    "gx": ColumnDef("gx", "INTEGER", generated=True, generated_virtual=True, generation_expr=None),
                },
                pk_columns=("id",),
            )
        }
        for v_sql in (
            "CREATE VIEW v_unref AS SELECT g, SUM(v) AS s FROM gv GROUP BY g;",
            "CREATE VIEW v_cnt_only AS SELECT COUNT(*) AS c FROM gv;",
        ):
            plan_unref = generate_materialized_view(no_expr_schemas, v_sql, dialect=Dialect.POSTGRES)
            for fn in plan_unref.trigger_ddls:
                if "CREATE OR REPLACE FUNCTION __matview_fn_sync_" in fn and "_trunc" not in fn:
                    self.assertNotIn("__mv_n.*", fn)
                    self.assertNotIn("__mv_o.*", fn)
                    self.assertNotIn("gx", fn)

        with self.assertRaises(UnsupportedMaterializedViewError):
            generate_materialized_view(
                no_expr_schemas,
                "CREATE VIEW v_ref_missing AS SELECT g, SUM(gx) AS s FROM gv GROUP BY g;",
                dialect=Dialect.POSTGRES,
            )

    def test_postgres_stage3_multi_source_inclusion_exclusion_codegen(self) -> None:
        """Stage 3: PostgreSQL multi-source algebraic joins emit BEFORE/AFTER
        bracket triggers, minimal-column staging tables, and exact inclusion-
        exclusion reconcile functions (3 terms for 2 tables, 7 terms for 3 tables,
        full-refresh overlap fallback for 5+ tables)."""
        schemas = parse_table_schema(
            "CREATE TABLE d (g INT PRIMARY KEY, name TEXT NOT NULL, unused_col BYTEA);"
            "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL, extra_unused TEXT);"
            "CREATE TABLE u (uid INT PRIMARY KEY, tid INT NOT NULL, x INT NOT NULL);"
            "CREATE TABLE p4 (p4id INT PRIMARY KEY, uid INT NOT NULL);"
            "CREATE TABLE p5 (p5id INT PRIMARY KEY, p4id INT NOT NULL);",
            dialect=Dialect.POSTGRES,
        )

        # 2-table join: 3 inclusion-exclusion terms (+Δt⋈d, +t⋈Δd, -(Δt⋈Δd))
        p2 = generate_materialized_view(
            schemas,
            "CREATE VIEW v_s3_2 AS SELECT d.name, COUNT(*) AS c, SUM(t.v) AS s, MIN(t.v) AS mn "
            "FROM t JOIN d ON t.g = d.g GROUP BY d.name;",
            dialect=Dialect.POSTGRES,
        )
        reconcile_ddls = [d for d in p2.trigger_ddls if "__matview_fn_s3_" in d and "RETURNS VOID" in d]
        self.assertEqual(len(reconcile_ddls), 1, p2.trigger_ddls)
        rec2 = reconcile_ddls[0]
        # Must include the negative pair correction -(t.__mv_s * d.__mv_s)
        self.assertIn("-(t.__mv_s * d.__mv_s)", rec2)
        self.assertIn("__matview_stg_v_s3_2__t", rec2)
        self.assertIn("__matview_stg_v_s3_2__d", rec2)
        # Unused columns must not be copied into staging tables.
        stg_ddls = "\n".join(d for d in p2.auxiliary_table_ddls if "__matview_stg_" in d)
        self.assertNotIn("unused_col", stg_ddls)
        self.assertNotIn("extra_unused", stg_ddls)
        # BEFORE bracket trigger must be installed on parent AND partitions.
        before_trigs = [
            d
            for d in p2.trigger_ddls
            if d.startswith("CREATE TRIGGER") and "BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON" in d
        ]
        self.assertEqual(len(before_trigs), 2)
        install_blocks = [d for d in p2.trigger_ddls if d.startswith("DO $mv_install$")]
        self.assertEqual(len(install_blocks), 2)
        for blk in install_blocks:
            self.assertIn("BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON %s", blk)

        # 3-table join: 7 inclusion-exclusion terms including 3 negative pairs and 1 positive triple.
        p3 = generate_materialized_view(
            schemas,
            "CREATE VIEW v_s3_3 AS SELECT d.name, COUNT(*) AS c, SUM(u.x) AS sx "
            "FROM d JOIN t ON t.g = d.g JOIN u ON u.tid = t.id GROUP BY d.name;",
            dialect=Dialect.POSTGRES,
        )
        rec3 = next(d for d in p3.trigger_ddls if "__matview_fn_s3_" in d and "RETURNS VOID" in d)
        self.assertIn("-(d.__mv_s * t.__mv_s)", rec3)
        self.assertIn("-(d.__mv_s * u.__mv_s)", rec3)
        self.assertIn("-(t.__mv_s * u.__mv_s)", rec3)
        self.assertIn("d.__mv_s * t.__mv_s * u.__mv_s", rec3)

        # 5-table join: overlap falls back to locked full refresh without staging tables.
        p5 = generate_materialized_view(
            schemas,
            "CREATE VIEW v_s3_5 AS SELECT d.name, COUNT(*) AS c "
            "FROM d JOIN t ON t.g = d.g JOIN u ON u.tid = t.id "
            "JOIN p4 ON p4.uid = u.uid JOIN p5 ON p5.p4id = p4.p4id GROUP BY d.name;",
            dialect=Dialect.POSTGRES,
        )
        self.assertEqual(tuple(p5.auxiliary_table_names), tuple(["__matview_lock_v_s3_5"]))
        self.assertFalse(any("__matview_fn_s3_" in d for d in p5.trigger_ddls))
        self.assertEqual(
            sum(
                d.startswith("CREATE TRIGGER") and "BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON" in d
                for d in p5.trigger_ddls
            ),
            5,
        )

    def test_stage4_lean_row_triggers_codegen_sqlite_and_mysql(self) -> None:
        """Stage 4: row-trigger bodies on SQLite/MySQL/MariaDB restrict join
        empty-group deletes to touched keys, inline single-row derived tables,
        derive unindexed AVG in the reader view, use VALUES upserts, and emit
        same-group UPDATE fast paths."""
        import re
        import sqlite3
        from matview_sync import MaterializedViewManager

        schema = """
        CREATE TABLE d (g INT PRIMARY KEY, name VARCHAR(20) NOT NULL);
        CREATE TABLE d_str (code VARCHAR(20) PRIMARY KEY, label VARCHAR(20) NOT NULL);
        CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL, w INT, code VARCHAR(20));
        CREATE TABLE u (uid INT PRIMARY KEY, tid INT NOT NULL, x INT NOT NULL);
        """
        unrestricted_del_re = re.compile(
            r"DELETE\s+FROM\s+\S+\s+WHERE\s+\S+\.\S+\s*<=\s*0\s*;",
            re.IGNORECASE,
        )

        # 1. Join views: no unrestricted DELETE, no single-row derived tables,
        #    and 2-table unique-PK-lookup drops GROUP BY / __mv_delta.
        for engine in ("sqlite", "mysql:8.4", "mariadb:10.11"):
            with self.subTest(engine=engine, shape="join_pk"):
                plan = generate_materialized_view(
                    schema,
                    "CREATE VIEW v_j AS SELECT d.name, SUM(t.v) AS s, COUNT(*) AS c "
                    "FROM t JOIN d ON t.g = d.g GROUP BY d.name;",
                    dialect=engine,
                    ignore_limitations=True,
                    accept_limitations=SQLITE_FLOAT_OPT_IN if engine == "sqlite" else (),
                )
                all_trigs = "\n".join(plan.trigger_ddls)
                self.assertIsNone(unrestricted_del_re.search(all_trigs), all_trigs)
                self.assertNotIn("(SELECT NEW.", all_trigs)
                self.assertNotIn("(SELECT OLD.", all_trigs)
                self.assertNotIn("FROM DUAL", all_trigs)
                t_trigs = [d for d in plan.trigger_ddls if "__t_" in d]
                self.assertTrue(t_trigs)
                for td in t_trigs:
                    self.assertNotIn("GROUP BY", td, td)
                    self.assertNotIn("__mv_delta", td, td)
                d_ad = next(d for d in plan.trigger_ddls if "__d_ad" in d)
                self.assertIn("OLD.name", d_ad)

            # Non-integer VARCHAR PK joined to INT must NOT assume unique 1-row
            # match on MySQL/MariaDB (e.g. '01' = 1 and '1' = 1).
            with self.subTest(engine=engine, shape="join_varchar_pk_keeps_groupby"):
                plan_str = generate_materialized_view(
                    schema,
                    "CREATE VIEW v_js AS SELECT d_str.label, COUNT(*) AS c "
                    "FROM t JOIN d_str ON t.g = d_str.code GROUP BY d_str.label;",
                    dialect=engine,
                    ignore_limitations=True,
                    accept_limitations=SQLITE_FLOAT_OPT_IN if engine == "sqlite" else (),
                )
                all_str = "\n".join(plan_str.trigger_ddls)
                self.assertIsNone(unrestricted_del_re.search(all_str), all_str)
                self.assertNotIn("(SELECT NEW.", all_str)
                t_ai = next(d for d in plan_str.trigger_ddls if "__t_ai" in d)
                self.assertIn("GROUP BY", t_ai)

            # 3-table join and composite-PK join: inlined, key-restricted delete.
            with self.subTest(engine=engine, shape="join_3t_and_composite"):
                p3 = generate_materialized_view(
                    schema,
                    "CREATE VIEW v_j3 AS SELECT d.name, t.w, COUNT(*) AS c "
                    "FROM d JOIN t ON t.g = d.g JOIN u ON u.tid = t.id "
                    "GROUP BY d.name, t.w;",
                    dialect=engine,
                    ignore_limitations=True,
                    accept_limitations=SQLITE_FLOAT_OPT_IN if engine == "sqlite" else (),
                )
                all_p3 = "\n".join(p3.trigger_ddls)
                self.assertIsNone(unrestricted_del_re.search(all_p3), all_p3)
                self.assertNotIn("(SELECT NEW.", all_p3)
                self.assertNotIn("(SELECT OLD.", all_p3)
                self.assertNotIn("FROM DUAL", all_p3)
                self.assertNotIn("CROSS JOIN", all_p3)

            # 2. Single-table agg: reader-derived AVG, NOT NULL count reuse,
            #    VALUES upsert, and same-group UPDATE fast path.
            with self.subTest(engine=engine, shape="single_agg"):
                p_agg = generate_materialized_view(
                    schema,
                    "CREATE VIEW v_agg AS SELECT g, SUM(v) AS s, COUNT(*) AS c, AVG(v) AS a "
                    "FROM t GROUP BY g;",
                    dialect=engine,
                    ignore_limitations=True,
                    accept_limitations=SQLITE_FLOAT_OPT_IN if engine == "sqlite" else (),
                )
                self.assertNotIn("\n    a ", p_agg.backing_table_ddl)
                self.assertNotIn("__mv_cnt_", p_agg.backing_table_ddl)
                self.assertIn("AS a", p_agg.reader_view_ddl)
                t_ai = next(d for d in p_agg.trigger_ddls if d.startswith("CREATE TRIGGER") and "__t_ai" in d)
                self.assertIn("VALUES (", t_ai)
                self.assertNotIn("FROM DUAL", t_ai)
                self.assertNotIn("WHERE TRUE", t_ai)
                if engine == "sqlite":
                    self.assertTrue(any("__t_aus" in d for d in p_agg.trigger_ddls))
                else:
                    self.assertEqual(len(p_agg.trigger_ddls), 3)
                    t_au = next(d for d in p_agg.trigger_ddls if "__t_au" in d)
                    self.assertIn("ELSE", t_au)

            # Compound AVG expression + HAVING AVG(...): still reader-derived.
            with self.subTest(engine=engine, shape="compound_having_avg"):
                p_comp = generate_materialized_view(
                    schema,
                    "CREATE VIEW v_comp AS SELECT g, AVG(v) * 2 AS a2, COUNT(*) AS c "
                    "FROM t GROUP BY g HAVING AVG(v) > 5;",
                    dialect=engine,
                    ignore_limitations=True,
                    accept_limitations=SQLITE_FLOAT_OPT_IN if engine == "sqlite" else (),
                )
                self.assertNotIn("__mv_elem_", p_comp.backing_table_ddl)
                self.assertIn("AS a2", p_comp.reader_view_ddl)
                self.assertIn("WHERE", p_comp.reader_view_ddl.upper())

            # MariaDB projection trigger uses VALUES without FROM DUAL WHERE TRUE.
            if engine == "mariadb:10.11":
                p_proj = generate_materialized_view(
                    schema,
                    "CREATE VIEW v_proj AS SELECT id, g, v FROM t;",
                    dialect=engine,
                    ignore_limitations=True,
                    accept_limitations=SQLITE_FLOAT_OPT_IN if engine == "sqlite" else (),
                )
                ai_proj = next(d for d in p_proj.trigger_ddls if "__t_ai" in d)
                self.assertIn("VALUES (", ai_proj)
                self.assertNotIn("FROM DUAL", ai_proj)
                self.assertNotIn("WHERE TRUE", ai_proj)

        # 3. Live SQLite EXPLAIN QUERY PLAN check & adversarial edge cases:
        #    join empty-group DELETE and refresh_grp_stmts use indexed SEARCH
        #    (never SCAN); one-row SUM(d.x)/TOTAL(d.x)/FILTER(WHERE d.x > 0)
        #    never emit phantom rows on unmatched inserts; user index modifiers
        #    / partial / expression / quoted aliases keep AVG stored; AST
        #    reader-view substitution never corrupts CAST types, IS NOT NULL,
        #    or escaped alias quotes; swapped aliases and 4-trigger lifecycle.
        con = sqlite3.connect(":memory:")
        try:
            MaterializedViewManager.configure_sqlite_connection(con)
            con.executescript(
                "CREATE TABLE d (g INTEGER PRIMARY KEY, name TEXT NOT NULL, x INTEGER);"
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, v INTEGER NOT NULL);"
                "INSERT INTO d VALUES (1, 'A', 10);"
            )
            mgr = MaterializedViewManager(con, dialect="sqlite", accept_limitations=SQLITE_FLOAT_OPT_IN)
            plan_live = mgr.register_view(
                "CREATE VIEW mv_j_eqp AS SELECT d.name, COUNT(*) AS c "
                "FROM t JOIN d ON t.g = d.g GROUP BY d.name;"
            )
            for tr in plan_live.trigger_ddls:
                if "_ad" not in tr and "_au" not in tr:
                    continue
                body = tr.split("BEGIN", 1)[1].rsplit("END", 1)[0]
                for stmt in body.split(";"):
                    st = stmt.strip()
                    if not st.upper().startswith("DELETE"):
                        continue
                    probe = (
                        st.replace("OLD.g", "1")
                        .replace("OLD.name", "'x'")
                        .replace("OLD.id", "1")
                        .replace("OLD.v", "1")
                    )
                    eqp_lines = [r[3] for r in con.execute("EXPLAIN QUERY PLAN " + probe).fetchall()]
                    eqp_text = "\n".join(eqp_lines)
                    self.assertNotIn(f"SCAN {plan_live.backing_table_name}", eqp_text)
                    self.assertIn(f"SEARCH {plan_live.backing_table_name}", eqp_text)

            # One-row SQLite SUM/TOTAL/FILTER referencing joined table `d` must
            # not turn the enclosing `FROM d` SELECT into an ungrouped aggregate.
            # Test GROUP BY t.g first so dropping the subquery scope produces a
            # phantom row caught by assertEqual (killing the curated mutant via
            # assertion rather than IntegrityError on NOT NULL d.name).
            mgr.register_view(
                "CREATE VIEW mv_j_tg AS SELECT t.g, SUM(d.x) AS sx, COUNT(*) AS c "
                "FROM t JOIN d ON t.g = d.g GROUP BY t.g;"
            )
            con.execute("INSERT INTO t VALUES (1, 99, 5);")  # unmatched in d
            con.commit()
            self.assertEqual(con.execute("SELECT * FROM mv_j_tg").fetchall(), [])
            mgr.register_view(
                "CREATE VIEW mv_j_dsum AS SELECT d.name, SUM(d.x) AS sx, TOTAL(d.x) AS tx, "
                "SUM(t.v) FILTER (WHERE d.x > 0) AS sf, COUNT(*) AS c "
                "FROM t JOIN d ON t.g = d.g GROUP BY d.name;"
            )
            con.execute("INSERT INTO t VALUES (10, 99, 5);")  # unmatched in d
            con.commit()
            self.assertEqual(con.execute("SELECT * FROM mv_j_dsum").fetchall(), [])
            con.execute("INSERT INTO t VALUES (2, 1, 7);")   # matched in d
            con.commit()
            self.assertEqual(
                con.execute("SELECT * FROM mv_j_dsum ORDER BY name").fetchall(),
                con.execute(
                    "SELECT d.name, SUM(d.x), TOTAL(d.x), SUM(t.v) FILTER (WHERE d.x > 0), COUNT(*) "
                    "FROM t JOIN d ON t.g = d.g GROUP BY d.name ORDER BY d.name"
                ).fetchall(),
            )

            # User indexes with DESC, partial WHERE, expression, and quoted
            # reserved alias must keep AVG stored in the backing table.
            for vname, vsql in (
                (
                    "mv_idx_desc",
                    "CREATE VIEW mv_idx_desc AS SELECT g, AVG(v) AS a FROM t GROUP BY g;\n"
                    "CREATE INDEX idx_d ON mv_idx_desc (a DESC);",
                ),
                (
                    "mv_idx_part",
                    "CREATE VIEW mv_idx_part AS SELECT g, AVG(v) AS a FROM t GROUP BY g;\n"
                    "CREATE INDEX idx_p ON mv_idx_part (g) WHERE a > 5;",
                ),
                (
                    "mv_idx_expr",
                    "CREATE VIEW mv_idx_expr AS SELECT g, AVG(v) AS a FROM t GROUP BY g;\n"
                    "CREATE INDEX idx_e ON mv_idx_expr ((a * 2));",
                ),
                (
                    "mv_idx_quot",
                    'CREATE VIEW mv_idx_quot AS SELECT g, AVG(v) AS "order" FROM t GROUP BY g;\n'
                    'CREATE INDEX idx_q ON mv_idx_quot ("order");',
                ),
            ):
                p_idx = mgr.register_view(vsql)
                self.assertEqual(
                    con.execute(f"SELECT * FROM {vname} ORDER BY 1").fetchall(),
                    con.execute("SELECT g, AVG(v) FROM t GROUP BY g ORDER BY 1").fetchall(),
                    vname,
                )
                self.assertTrue(p_idx.index_ddls)

            # AST-based reader substitution must not corrupt CAST types,
            # IS NOT NULL, or escaped double-quoted aliases.
            mgr.register_view(
                'CREATE VIEW mv_ast_real AS SELECT g, AVG(v) AS "real", '
                'CAST(SUM(v) AS REAL) AS s_real FROM t GROUP BY g;'
            )
            mgr.register_view(
                'CREATE VIEW mv_ast_null AS SELECT g, AVG(v) AS "null", '
                'SUM(v) AS s FROM t GROUP BY g HAVING SUM(v) IS NOT NULL;'
            )
            mgr.register_view(
                'CREATE VIEW mv_ast_esc AS SELECT g, AVG(v) AS av, '
                'AVG(v) * 2 AS "my ""av""" FROM t GROUP BY g;'
            )
            self.assertEqual(
                con.execute("SELECT * FROM mv_ast_real ORDER BY g").fetchall(),
                con.execute("SELECT g, AVG(v), CAST(SUM(v) AS REAL) FROM t GROUP BY g ORDER BY g").fetchall(),
            )
            self.assertEqual(
                con.execute("SELECT * FROM mv_ast_null ORDER BY g").fetchall(),
                con.execute("SELECT g, AVG(v), SUM(v) FROM t GROUP BY g HAVING SUM(v) IS NOT NULL ORDER BY g").fetchall(),
            )
            self.assertEqual(
                con.execute("SELECT * FROM mv_ast_esc ORDER BY g").fetchall(),
                con.execute("SELECT g, AVG(v), AVG(v) * 2 FROM t GROUP BY g ORDER BY g").fetchall(),
            )

            # Swapped table/alias names (`FROM t AS d JOIN d AS t`).
            mgr.register_view(
                "CREATE VIEW mv_swap_al AS SELECT t.name, SUM(d.v) AS sv, COUNT(*) AS c "
                "FROM t AS d JOIN d AS t ON d.g = t.g GROUP BY t.name;"
            )
            self.assertEqual(
                con.execute("SELECT * FROM mv_swap_al ORDER BY name").fetchall(),
                con.execute(
                    "SELECT t.name, SUM(d.v), COUNT(*) FROM t AS d JOIN d AS t ON d.g = t.g GROUP BY t.name ORDER BY t.name"
                ).fetchall(),
            )

            # 4-trigger SQLite lifecycle (register, bulk_changes, repair_view, drop_view).
            p_life = mgr.register_view(
                "CREATE VIEW mv_life AS SELECT g, SUM(v) AS s, COUNT(*) AS c, AVG(v) AS a FROM t GROUP BY g;"
            )
            self.assertTrue(any("_aus" in tn for tn in p_life.trigger_names))
            with mgr.bulk_changes(["mv_life"]):
                con.execute("INSERT INTO t VALUES (3, 1, 13);")
            mgr.repair_view("mv_life")
            self.assertEqual(
                con.execute("SELECT g, s, c, a FROM mv_life ORDER BY g").fetchall(),
                con.execute("SELECT g, SUM(v), COUNT(*), AVG(v) FROM t GROUP BY g ORDER BY g").fetchall(),
            )
            mgr.drop_view("mv_life")
            leftover = con.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE '%mv_life%'"
            ).fetchall()
            self.assertEqual(leftover, [])
        finally:
            con.close()

    def test_stage4_mysql_filtered_union_all_agg_preserves_branch_where_guard(self) -> None:
        """Regression: MySQL VALUES (...) upserts in filtered UNION ALL aggregate
        branches must still be guarded by the branch WHERE predicate via IF (...)."""
        schema = parse_table_schema(
            """
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                region VARCHAR(32),
                status VARCHAR(32),
                amount INTEGER
            );
            CREATE TABLE customers (
                id INTEGER PRIMARY KEY,
                tier VARCHAR(32)
            );
            """,
            dialect=Dialect.MYSQL,
        )
        plan = generate_materialized_view(
            schema,
            """
            CREATE VIEW v_uagg_filt AS
            WITH u AS (
                SELECT region AS k, amount AS v FROM orders WHERE status = 'settled'
                UNION ALL
                SELECT tier AS k, 10 AS v FROM customers
            )
            SELECT k, COUNT(*) AS cnt, SUM(v) AS sv FROM u GROUP BY k;
            """,
            dialect=Dialect.MYSQL,
            ignore_limitations=True,
        )
        orders_ai = next(t for t in plan.trigger_ddls if "AFTER INSERT ON orders" in t)
        orders_au = next(t for t in plan.trigger_ddls if "AFTER UPDATE ON orders" in t)
        self.assertRegex(orders_ai, r"IF \(NEW\.`?status`? = 'settled'\) THEN")
        self.assertIn("VALUES (", orders_ai)
        self.assertRegex(orders_au, r"IF \(NEW\.`?status`? = 'settled'\) THEN")
        self.assertNotIn("FROM DUAL", orders_ai)

    def test_postgres_repair_snapshot_fence_codegen(self) -> None:
        schema = """
        CREATE TABLE orders (
            id BIGINT PRIMARY KEY,
            d_id BIGINT NOT NULL,
            region TEXT NOT NULL,
            amount BIGINT NOT NULL
        );
        CREATE TABLE dims (
            id BIGINT PRIMARY KEY,
            label TEXT NOT NULL
        );
        """
        # 1. Standalone CLI / generate_materialized_view() without repair_fence_catalog_table
        #    stays self-contained with no catalog dependency.
        standalone = generate_materialized_view(
            schema,
            "CREATE VIEW v_plain AS SELECT region, SUM(amount) AS total FROM orders GROUP BY region;",
            dialect=Dialect.POSTGRES,
        )
        self.assertNotIn("__MV_REPAIR_FENCE_START__", "\n".join(standalone.trigger_ddls))
        self.assertNotIn("FOR SHARE", "\n".join(standalone.trigger_ddls))

        # 2. Single-table view with repair_fence_catalog_table emits the fence in
        #    all statement + truncate functions.
        fenced = generate_materialized_view(
            schema,
            "CREATE VIEW v_fence AS SELECT region, SUM(amount) AS total FROM orders GROUP BY region;",
            dialect=Dialect.POSTGRES,
            repair_fence_catalog_table="__matview_catalog",
        )
        fn_ddls = [
            d for d in fenced.trigger_ddls
            if d.lstrip().startswith("CREATE OR REPLACE FUNCTION")
            and not any(s in d.splitlines()[0] for s in ("_bs()", "_reconcile()"))
        ]
        self.assertEqual(len(fn_ddls), 4)
        for fn in fn_ddls:
            self.assertIn("__MV_REPAIR_FENCE_START__", fn)
            self.assertIn("pg_catalog.current_setting('transaction_isolation') IN ('repeatable read', 'serializable')", fn)
            self.assertIn("PERFORM 1 FROM __matview_catalog WHERE view_name = 'v_fence' FOR SHARE;", fn)
            self.assertIn("USING ERRCODE = 'serialization_failure'", fn)

        # 3. Stage 3 bracketed multi-source join emits the fence on overlap staging,
        #    truncate overlap, single-source fast path, and bracketed truncate.
        fenced_join = generate_materialized_view(
            schema,
            "CREATE VIEW v_j AS SELECT d.label, SUM(o.amount) AS total FROM orders o JOIN dims d ON d.id = o.d_id GROUP BY d.label;",
            dialect=Dialect.POSTGRES,
            repair_fence_catalog_table="__matview_catalog",
        )
        stmt_fns = [
            d for d in fenced_join.trigger_ddls
            if d.lstrip().startswith("CREATE OR REPLACE FUNCTION")
            and not any(s in d.splitlines()[0] for s in ("_bs()", "_trunc()", "_reconcile()"))
        ]
        trunc_fns = [
            d for d in fenced_join.trigger_ddls
            if d.lstrip().startswith("CREATE OR REPLACE FUNCTION") and "_trunc()" in d.splitlines()[0]
        ]
        self.assertEqual(len(stmt_fns), 6)
        self.assertEqual(len(trunc_fns), 2)
        for fn in stmt_fns:
            self.assertEqual(fn.count("__MV_REPAIR_FENCE_START__"), 3)
            self.assertIn("PERFORM 1 FROM __matview_catalog WHERE view_name = 'v_j' FOR SHARE;", fn)
            # The closing bracket (IF __mv_nd = 0 THEN) fences BOTH trunc_refresh_sql
            # and overlap_close_sql (not only IF __mv_tr <> 0).
            close_idx = fn.index("IF __mv_nd = 0 THEN")
            trunc_branch_idx = fn.index("IF __mv_tr <> 0 THEN", close_idx)
            self.assertIn("__MV_REPAIR_FENCE_START__", fn[close_idx:trunc_branch_idx])
        for fn in trunc_fns:
            self.assertEqual(fn.count("__MV_REPAIR_FENCE_START__"), 1)
            self.assertIn("PERFORM 1 FROM __matview_catalog WHERE view_name = 'v_j' FOR SHARE;", fn)

        # 4. Quoted view name with single quote and custom object_prefix catalog table.
        fenced_quoted = generate_materialized_view(
            schema,
            'CREATE VIEW "v\'s fence" AS SELECT region, COUNT(*) AS cnt FROM orders GROUP BY region;',
            dialect=Dialect.POSTGRES,
            object_prefix="custom_mv_",
            repair_fence_catalog_table="custom_mv_catalog",
        )
        quoted_fns = [
            d for d in fenced_quoted.trigger_ddls
            if d.lstrip().startswith("CREATE OR REPLACE FUNCTION")
            and not any(s in d.splitlines()[0] for s in ("_bs()", "_reconcile()"))
        ]
        self.assertTrue(quoted_fns)
        for fn in quoted_fns:
            self.assertIn("PERFORM 1 FROM custom_mv_catalog WHERE view_name = 'v''s fence' FOR SHARE;", fn)

        # 5. Multi-view script propagates repair_fence_catalog_table to additional_views
        #    and generate_materialized_views() forwards it symmetrically.
        multi_sql = (
            "CREATE VIEW v_m1 AS SELECT region, COUNT(*) AS c FROM orders GROUP BY region;\n"
            "CREATE VIEW v_m2 AS SELECT label, COUNT(*) AS c FROM dims GROUP BY label;"
        )
        multi = generate_materialized_view(
            schema,
            multi_sql,
            dialect=Dialect.POSTGRES,
            repair_fence_catalog_table="__matview_catalog",
        )
        self.assertEqual(len(multi.sub_plans), 2)
        self.assertIn("WHERE view_name = 'v_m1' FOR SHARE;", "\n".join(multi.sub_plans[0].trigger_ddls))
        self.assertIn("WHERE view_name = 'v_m2' FOR SHARE;", "\n".join(multi.sub_plans[1].trigger_ddls))
        multi_list = generate_materialized_views(
            schema,
            multi_sql,
            dialect=Dialect.POSTGRES,
            repair_fence_catalog_table="__matview_catalog",
        )
        self.assertEqual(len(multi_list), 2)
        self.assertIn("WHERE view_name = 'v_m1' FOR SHARE;", "\n".join(multi_list[0].trigger_ddls))
        self.assertIn("WHERE view_name = 'v_m2' FOR SHARE;", "\n".join(multi_list[1].trigger_ddls))

        # 6. Non-PostgreSQL dialects ignore repair_fence_catalog_table cleanly.
        for non_pg in (Dialect.SQLITE, Dialect.MYSQL):
            plan = generate_materialized_view(
                schema,
                "CREATE VIEW v_nonpg AS SELECT region, COUNT(*) AS c FROM orders GROUP BY region;",
                dialect=non_pg,
                ignore_limitations=(non_pg == Dialect.MYSQL),
                repair_fence_catalog_table="__matview_catalog",
            )
            self.assertNotIn("__MV_REPAIR_FENCE_START__", "\n".join(plan.trigger_ddls))

    def test_postgres_minmax_varchar_collation_name_and_numeric_group_rep_codegen(self) -> None:
        """PostgreSQL MIN/MAX over collated VARCHAR/CHAR, NAME, and explicit COLLATE
        expressions resolve to TEXT/BPCHAR with preserved collation; unconstrained
        NUMERIC group keys emit variable-scale representative refresh while
        fixed-scale NUMERIC(p, s) and integer keys do not."""
        schema = parse_table_schema(
            """
            CREATE TABLE items (
                id BIGINT PRIMARY KEY,
                g INT NOT NULL,
                vc VARCHAR(20),
                vc_c VARCHAR(20) COLLATE "C",
                ch_c CHAR(5) COLLATE "C",
                nm NAME,
                vca VARCHAR(20)[] COLLATE "C",
                num NUMERIC,
                num_nn NUMERIC NOT NULL,
                num_fixed NUMERIC(10, 2)
            );
            """,
            dialect=Dialect.POSTGRES,
        )
        # 1. MIN/MAX over collated VARCHAR, CHAR, NAME, explicit COLLATE, array, and window.
        p_mm = generate_materialized_view(
            schema,
            """
            CREATE VIEW mv_pg_mm AS
            SELECT
                g,
                MIN(vc) AS mn_vc,
                MIN(vc_c) AS mn_vcc,
                MAX(ch_c) AS mx_chc,
                MIN(nm) AS mn_nm,
                MIN(vc COLLATE "C") AS mn_expr_c,
                MAX(vc_c COLLATE "POSIX") AS mx_override,
                MIN(vca) AS mn_vca
            FROM items GROUP BY g;
            """,
            dialect=Dialect.POSTGRES,
        )
        ddl = p_mm.backing_table_ddl
        self.assertRegex(ddl, r"\bmn_vc\s+TEXT\b")
        self.assertRegex(ddl, r'\bmn_vcc\s+TEXT\s+COLLATE\s+"C"')
        self.assertRegex(ddl, r'\bmx_chc\s+BPCHAR\s+COLLATE\s+"C"')
        self.assertRegex(ddl, r'\bmn_nm\s+TEXT\s+COLLATE\s+"C"')
        self.assertRegex(ddl, r'\bmn_expr_c\s+TEXT\s+COLLATE\s+"C"')
        self.assertRegex(ddl, r'\bmx_override\s+TEXT\s+COLLATE\s+"POSIX"')
        self.assertRegex(ddl, r'\bmn_vca\s+VARCHAR\[\]\s+COLLATE\s+"C"')

        p_win = generate_materialized_view(
            schema,
            "CREATE VIEW mv_pg_win_mm AS SELECT id, MIN(vc_c) OVER (PARTITION BY g) AS mn_w FROM items;",
            dialect=Dialect.POSTGRES,
        )
        self.assertRegex(p_win.backing_table_ddl, r'\bmn_w\s+TEXT\s+COLLATE\s+"C"')

        p_proj_coll = generate_materialized_view(
            schema,
            'CREATE VIEW mv_pg_proj_coll AS SELECT id, vc COLLATE "C" AS vc_lit_c FROM items;',
            dialect=Dialect.POSTGRES,
        )
        self.assertRegex(p_proj_coll.backing_table_ddl, r'\bvc_lit_c\s+VARCHAR\s+COLLATE\s+"C"')

        # 2. Unconstrained NUMERIC group key emits representative refresh on UPDATE/DELETE
        #    (without excluding same-scale UPDATEs whose physical ctid moves) and on INSERT
        #    (when a different representation is inserted), while fixed-scale NUMERIC(10, 2)
        #    and INT do not.
        p_num = generate_materialized_view(
            schema,
            "CREATE VIEW mv_num AS SELECT num, COUNT(*) AS c FROM items GROUP BY num;",
            dialect=Dialect.POSTGRES,
        )
        num_au = "\n".join(t for t in p_num.trigger_ddls if "_au()" in t)
        num_ad = "\n".join(t for t in p_num.trigger_ddls if "_ad()" in t)
        num_ai = "\n".join(t for t in p_num.trigger_ddls if "_ai()" in t)
        self.assertIn("__mv_gd0", num_au)
        self.assertIn("__mv_gd0", num_ad)
        self.assertNotIn("__mv_gd0", num_ai)
        self.assertIn("@> __mv_r.__mv_gi0", num_au)
        self.assertNotIn("AND NOT (ROW(", num_au)
        self.assertIn("__mv_gi0", num_ai)
        self.assertIn("@> __mv_r.__mv_gi0", num_ai)

        p_num_nn = generate_materialized_view(
            schema,
            "CREATE VIEW mv_num_nn AS SELECT num_nn, COUNT(*) AS c FROM items GROUP BY num_nn;",
            dialect=Dialect.POSTGRES,
        )
        self.assertIn("__mv_gd0", "\n".join(t for t in p_num_nn.trigger_ddls if "_au()" in t))

        p_fixed = generate_materialized_view(
            schema,
            "CREATE VIEW mv_num_fixed AS SELECT num_fixed, COUNT(*) AS c FROM items GROUP BY num_fixed;",
            dialect=Dialect.POSTGRES,
        )
        self.assertNotIn("__mv_gd0", "\n".join(p_fixed.trigger_ddls))
        self.assertNotIn("__mv_gi0", "\n".join(p_fixed.trigger_ddls))

        p_int = generate_materialized_view(
            schema,
            "CREATE VIEW mv_int AS SELECT g, COUNT(*) AS c FROM items GROUP BY g;",
            dialect=Dialect.POSTGRES,
        )
        self.assertNotIn("__mv_gd0", "\n".join(p_int.trigger_ddls))
        self.assertNotIn("__mv_gi0", "\n".join(p_int.trigger_ddls))

        # 3. Adversarial regressions: ARRAY[vc_c, vc_c], COALESCE(MIN(DISTINCT vc_c), 'x'),
        #    COALESCE(vc_c, 'long'), CTE MIN(vc_c), non-decomposed MIN(vc) COLLATE "C",
        #    string expressions over collated columns, NUMERIC[][]/NUMRANGE[], quoted
        #    table/column names, and multi-column correlated LATERAL refresh.
        adv_schema = parse_table_schema(
            """
            CREATE TABLE items (
                id BIGINT PRIMARY KEY,
                g INT NOT NULL,
                vc VARCHAR(20),
                vc_c VARCHAR(20) COLLATE "C",
                vc30_c VARCHAR(30) COLLATE "C",
                num NUMERIC,
                num2 NUMERIC,
                num2d NUMERIC[][],
                nra NUMRANGE[],
                v INT
            );
            CREATE TABLE "order" (id INT PRIMARY KEY, g INT NOT NULL, num NUMERIC);
            CREATE TABLE "my dim" (g INT PRIMARY KEY, tag TEXT);
            CREATE TABLE t_sp ("my key" NUMERIC PRIMARY KEY, "my num" NUMERIC, v INT);
            CREATE TABLE t_sp2 ("my num" NUMERIC, v INT);
            CREATE TABLE t_int (id INT PRIMARY KEY, num INT, v INT);
            """,
            dialect=Dialect.POSTGRES,
        )
        p_arr = generate_materialized_view(
            adv_schema,
            "CREATE VIEW mv_arr_c AS SELECT id, ARRAY[vc_c, vc_c] AS a FROM items;",
            dialect=Dialect.POSTGRES,
        )
        self.assertNotIn('COLLATE "C"[]', p_arr.backing_table_ddl)
        self.assertRegex(p_arr.backing_table_ddl, r'\ba\s+VARCHAR\[\]\s+COLLATE\s+"C"')

        p_coal_d = generate_materialized_view(
            adv_schema,
            "CREATE VIEW mv_coal_d AS SELECT g, COALESCE(MIN(DISTINCT vc_c), 'x') AS mn FROM items GROUP BY g;",
            dialect=Dialect.POSTGRES,
        )
        self.assertRegex(p_coal_d.backing_table_ddl, r'\bmn\s+TEXT\s+COLLATE\s+"C"')

        p_coal_v = generate_materialized_view(
            adv_schema,
            "CREATE VIEW mv_coal_v AS SELECT id, COALESCE(vc_c, 'a_very_long_string_exceeding_20_chars') AS x FROM items;",
            dialect=Dialect.POSTGRES,
        )
        self.assertRegex(p_coal_v.backing_table_ddl, r'\bx\s+VARCHAR\s+COLLATE\s+"C"')

        p_cte_mm = generate_materialized_view(
            adv_schema,
            'CREATE VIEW mv_cte_mm AS WITH c AS (SELECT g, MIN(vc) AS mn, MIN(vc_c) AS mnc, MIN(vc COLLATE "C") AS mnx FROM items GROUP BY g) SELECT g, mn, mnc, mnx FROM c;',
            dialect=Dialect.POSTGRES,
        )
        self.assertRegex(p_cte_mm.backing_table_ddl, r"\bmn\s+TEXT\b")
        self.assertRegex(p_cte_mm.backing_table_ddl, r'\bmnc\s+TEXT\s+COLLATE\s+"C"')
        self.assertRegex(p_cte_mm.backing_table_ddl, r'\bmnx\s+TEXT\s+COLLATE\s+"C"')

        p_lim_coll = generate_materialized_view(
            adv_schema,
            'CREATE VIEW mv_lim_c AS SELECT g, MIN(vc) COLLATE "C" AS mn, MIN(vc_c) COLLATE "POSIX" AS mnp FROM items GROUP BY g ORDER BY g LIMIT 5;',
            dialect=Dialect.POSTGRES,
        )
        self.assertRegex(p_lim_coll.backing_table_ddl, r'\bmn\s+TEXT\s+COLLATE\s+"C"')
        self.assertRegex(p_lim_coll.backing_table_ddl, r'\bmnp\s+TEXT\s+COLLATE\s+"POSIX"')

        p_str_expr = generate_materialized_view(
            adv_schema,
            "CREATE VIEW mv_str_e AS SELECT g, MIN(UPPER(vc_c)) AS mu, MIN(vc_c || 'x') AS mc, MIN(CASE WHEN id > 0 THEN vc_c ELSE 'z' END) AS mcase FROM items GROUP BY g;",
            dialect=Dialect.POSTGRES,
        )
        self.assertRegex(p_str_expr.backing_table_ddl, r'\bmu\s+TEXT\s+COLLATE\s+"C"')
        self.assertRegex(p_str_expr.backing_table_ddl, r'\bmc\s+TEXT\s+COLLATE\s+"C"')
        self.assertRegex(p_str_expr.backing_table_ddl, r'\bmcase\s+TEXT\s+COLLATE\s+"C"')

        p_uall_coll = generate_materialized_view(
            adv_schema,
            "CREATE VIEW mv_uall_c AS WITH u AS (SELECT g, vc_c AS s FROM items UNION ALL SELECT g, vc30_c AS s FROM items) SELECT g, MIN(s) AS ms FROM u GROUP BY g;",
            dialect=Dialect.POSTGRES,
        )
        self.assertRegex(p_uall_coll.backing_table_ddl, r'\bms\s+TEXT\s+COLLATE\s+"C"')

        # Multi-dimensional NUMERIC[][] and NUMRANGE[] get representative refresh.
        for vn, col in (("mv_n2d", "num2d"), ("mv_nra", "nra")):
            p_arr_n = generate_materialized_view(
                adv_schema,
                f"CREATE VIEW {vn} AS SELECT {col}, COUNT(*) AS c FROM items GROUP BY {col};",
                dialect=Dialect.POSTGRES,
            )
            self.assertIn("__mv_gd0", "\n".join(t for t in p_arr_n.trigger_ddls if "_au()" in t), vn)

        # Quoted/keyword/space table & column names in join, projection, and UNION.
        p_kw_j = generate_materialized_view(
            adv_schema,
            'CREATE VIEW mv_kw_j AS SELECT "order".num, COUNT(*) AS c FROM "order" JOIN "my dim" ON "my dim".g = "order".g GROUP BY "order".num;',
            dialect=Dialect.POSTGRES,
        )
        kw_au = "\n".join(t for t in p_kw_j.trigger_ddls if "_au()" in t)
        self.assertIn("__mv_j_0", kw_au)
        self.assertIn("__mv_j_1", kw_au)
        self.assertNotIn("AS __mv_j_my dim", kw_au)

        p_sp_pk = generate_materialized_view(
            adv_schema,
            'CREATE VIEW mv_sp_pk AS SELECT "my key", v FROM t_sp;',
            dialect=Dialect.POSTGRES,
        )
        self.assertIn('"my key" = EXCLUDED."my key"', "\n".join(p_sp_pk.trigger_ddls))

        p_sp_un = generate_materialized_view(
            adv_schema,
            'CREATE VIEW mv_sp_un AS SELECT "my num" FROM t_sp UNION SELECT "my num" FROM t_sp2;',
            dialect=Dialect.POSTGRES,
        )
        sp_un_au = "\n".join(t for t in p_sp_un.trigger_ddls if "_au()" in t)
        sp_un_ai = "\n".join(t for t in p_sp_un.trigger_ddls if "_ai()" in t)
        self.assertIn("__mv_vd0", sp_un_au)
        self.assertIn("@> __mv_r.__mv_vi0", sp_un_au)
        self.assertNotIn("AND NOT (ROW(", sp_un_au)
        self.assertIn("__mv_vi0", sp_un_ai)
        self.assertIn("@> __mv_r.__mv_vi0", sp_un_ai)
        self.assertNotIn("__mv_vd0", sp_un_ai)

        p_int_un = generate_materialized_view(
            adv_schema,
            "CREATE VIEW mv_int_un AS SELECT num FROM t_int UNION SELECT v AS num FROM t_sp2;",
            dialect=Dialect.POSTGRES,
        )
        self.assertNotIn("__mv_vd0", "\n".join(p_int_un.trigger_ddls))
        self.assertNotIn("__mv_vi0", "\n".join(p_int_un.trigger_ddls))

        # Multi-column variable-scale GROUP BY emits correlated single-row LATERAL refresh.
        p_multi = generate_materialized_view(
            adv_schema,
            "CREATE VIEW mv_multi_n AS SELECT num, num2, COUNT(*) AS c FROM items GROUP BY num, num2;",
            dialect=Dialect.POSTGRES,
        )
        self.assertIn("LEFT JOIN LATERAL", "\n".join(t for t in p_multi.trigger_ddls if "_au()" in t))

        # Widened UNION ALL INT + NUMERIC with extra projected `num + 0` refreshes both columns.
        p_widen = generate_materialized_view(
            adv_schema,
            "CREATE VIEW mv_widen AS WITH u AS (SELECT num, v FROM t_int UNION ALL SELECT num, v FROM items) SELECT num AS a, num + 0 AS c_num, SUM(v) AS s FROM u GROUP BY num;",
            dialect=Dialect.POSTGRES,
        )
        widen_au = "\n".join(t for t in p_widen.trigger_ddls if "_au()" in t)
        self.assertIn("__mv_gd0", widen_au)
        self.assertIn("__mv_gd1", widen_au)
        self.assertIn("LEFT JOIN LATERAL", widen_au)

    def test_postgres_registration_expr_type_probing_complex_shapes_codegen(self) -> None:
        """PostgreSQL _pg_collation_guard_ddl emits registration-time pg_typeof
        probes for CTEs, compound set operations, FROM subqueries, JOIN ... USING,
        GROUPING SETS, DISTINCT ON, named WINDOW clauses, and MIN/MAX."""
        schema = parse_table_schema(
            """
            CREATE TABLE cp1 (id INT PRIMARY KEY, a INT, v INT);
            CREATE TABLE cp2 (id INT PRIMARY KEY, b INT, w INT);
            """,
            dialect=Dialect.POSTGRES,
        )
        cases = [
            (
                "mv_cte_ni",
                "CREATE VIEW mv_cte_ni AS WITH c AS (SELECT DISTINCT id, ROW(a, v) AS rk, v FROM cp1) "
                "SELECT COUNT(*) AS n FROM c GROUP BY rk;",
                ("WITH c AS", "FROM c\nWHERE false", ", true, false)"),
            ),
            (
                "mv_sub_ni",
                "CREATE VIEW mv_sub_ni AS SELECT COUNT(*) AS n "
                "FROM (SELECT DISTINCT id, ROW(a, v) AS rk, v FROM cp1) AS sub GROUP BY rk;",
                ("AS sub\nWHERE false", "(rk) AS __mv_k", ", true, false)"),
            ),
            (
                "mv_using",
                "CREATE VIEW mv_using AS SELECT COUNT(*) AS n "
                "FROM cp1 JOIN cp2 USING (id) GROUP BY ROW(cp1.a, cp2.b);",
                ("cp1 JOIN cp2 USING (id)", "ROW(cp1.a, cp2.b)", ", true, false)"),
            ),
            (
                "mv_union",
                "CREATE VIEW mv_union AS SELECT ROW(a, v)::pair_t AS r FROM cp1 UNION SELECT ROW(b, w)::pair_t AS r FROM cp2;",
                ("AS __mv_v(__mv_c0)", "pg_typeof(q.__mv_c0)", ", true, true)"),
            ),
            (
                "mv_uall_br",
                "CREATE VIEW mv_uall_br AS SELECT COUNT(*) AS n FROM cp1 GROUP BY ROW(a, v) "
                "UNION ALL SELECT COUNT(*) AS n FROM cp2 GROUP BY ROW(b, w);",
                ("ROW(a, v)", "ROW(b, w)", ", true, false)"),
            ),
            (
                "mv_gsets",
                "CREATE VIEW mv_gsets AS SELECT COUNT(*) AS n FROM cp1 GROUP BY GROUPING SETS ((ROW(a, v)), ());",
                ("ROW(a, v)", ", true, false)"),
            ),
            (
                "mv_dston",
                "CREATE VIEW mv_dston AS SELECT DISTINCT ON (1) ROW(a, v)::pair_t AS r, id FROM cp1 ORDER BY 1, id;",
                ("CAST(ROW(a, v) AS pair_t)", ", true, false)"),
            ),
            (
                "mv_named_win",
                "CREATE VIEW mv_named_win AS SELECT id, SUM(v) OVER w AS s FROM cp1 WINDOW w AS (PARTITION BY ROW(a, v));",
                ("ROW(a, v)", "FROM cp1\nWHERE false", ", true, false)"),
            ),
            (
                "mv_cnt_dist",
                "CREATE VIEW mv_cnt_dist AS SELECT a, COUNT(DISTINCT ROW(a, v)) AS c FROM cp1 GROUP BY a;",
                ("ROW(a, v)", ", true, true)"),
            ),
            (
                "mv_minmax",
                "CREATE VIEW mv_minmax AS SELECT a, MIN(ROW(a, v)::pair_t)::TEXT AS m FROM cp1 GROUP BY a;",
                ("CAST(ROW(a, v) AS pair_t)", ", false, true)"),
            ),
        ]
        for vname, view_sql, expected_fragments in cases:
            plan = generate_materialized_view(schema, view_sql, dialect=Dialect.POSTGRES)
            guards = [d for d in plan.trigger_ddls if "FOR probe_rec IN" in d]
            self.assertEqual(len(guards), 1, f"{vname}: expected registration probe block in trigger_ddls")
            probe_section = guards[0].split("FOR probe_rec IN", 1)[1].split("END LOOP;", 1)[0]
            for frag in expected_fragments:
                self.assertIn(frag, probe_section, f"{vname}: missing {frag!r} in probe block")

    def test_postgres_nondeterministic_collation_codegen_and_pg14_fallback(self) -> None:
        """Offline PostgreSQL codegen for nondeterministic ICU collations:
        - PG 15/18 uses UNIQUE NULLS NOT DISTINCT + IS NOT DISTINCT FROM (no __mv_pk
          or _pg_key_text_fn) for Tier 1 GROUP BY, SELECT DISTINCT, COUNT(DISTINCT),
          JOIN, UNION/INTERSECT/EXCEPT, and hash_record_extended for Tier 2;
        - PG 14 (no NULLS NOT DISTINCT) falls back cleanly to ATOMIC_QUERY_SYNC with
          COLLATION_KEY_FALLBACK;
        - Explicit COLLATE "C" override and WHERE-only filters keep normal keys;
        - Unaware offline schemas emit pg_collation_for fail-closed probes without
          raw-SQL column-name regex scanning."""
        from matview.planner import COLLATION_KEY_FALLBACK

        schema_sql = (
            "CREATE COLLATION mv_ci (provider = icu, locale = 'und-u-ks-level2', deterministic = false);"
            "CREATE TABLE tc (id INT PRIMARY KEY, c TEXT COLLATE mv_ci, d TEXT, v INT);"
            "CREATE TABLE tc2 (id INT PRIMARY KEY, c TEXT COLLATE mv_ci, w INT);"
        )
        # 1. PG 15 & PG 18 Tier 1, DISTINCT, COUNT(DISTINCT), JOIN, UNION/INTERSECT/EXCEPT, Tier 2.
        for pg_ver in ("postgres:15", "postgres:18"):
            p_grp = generate_materialized_view(
                schema_sql,
                "CREATE VIEW v_grp AS SELECT c, COUNT(*) AS n, SUM(v) AS s FROM tc GROUP BY c;",
                dialect=pg_ver,
                incremental_backfill=True,
            )
            self.assertEqual(p_grp.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
            self.assertIn("UNIQUE NULLS NOT DISTINCT (c)", p_grp.backing_table_ddl)
            self.assertNotIn("__mv_pk", p_grp.backing_table_ddl)
            self.assertFalse(any("__matview_key_" in fn for fn in p_grp.function_names))
            all_trigs = "\n".join(p_grp.trigger_ddls)
            self.assertIn("IS NOT DISTINCT FROM", all_trigs)
            self.assertIn("IS NOT DISTINCT FROM", "\n".join(p_grp.initial_populate_sqls))

            p_dst = generate_materialized_view(
                schema_sql,
                "CREATE VIEW v_dst AS SELECT DISTINCT c FROM tc;",
                dialect=pg_ver,
            )
            self.assertEqual(p_dst.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
            self.assertIn("UNIQUE NULLS NOT DISTINCT (c)", p_dst.backing_table_ddl)
            self.assertFalse(any("__matview_key_" in fn for fn in p_dst.function_names))

            p_cd = generate_materialized_view(
                schema_sql,
                "CREATE VIEW v_cd AS SELECT c, COUNT(DISTINCT d COLLATE mv_ci) AS dc FROM tc GROUP BY c;",
                dialect=pg_ver,
            )
            self.assertEqual(p_cd.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
            self.assertIn("UNIQUE NULLS NOT DISTINCT (c)", p_cd.backing_table_ddl)
            self.assertTrue(any("UNIQUE NULLS NOT DISTINCT (c, __val)" in d for d in p_cd.auxiliary_table_ddls))
            self.assertFalse(any("__matview_key_" in fn for fn in p_cd.function_names))

            p_t2 = generate_materialized_view(
                schema_sql,
                "CREATE VIEW v_t2 AS SELECT c, STRING_AGG(d, ',' ORDER BY id) AS a FROM tc GROUP BY c;",
                dialect=pg_ver,
            )
            self.assertEqual(p_t2.strategy, MaintenanceStrategy.GROUP_SCOPED_DELTA)
            self.assertIn("pg_catalog.hash_record_extended(ROW(", "\n".join(p_t2.trigger_ddls))
            self.assertFalse(any("__matview_key_" in fn for fn in p_t2.function_names))

            for op_sql in ("UNION", "INTERSECT", "EXCEPT"):
                p_set = generate_materialized_view(
                    schema_sql,
                    f"CREATE VIEW v_s AS SELECT c FROM tc {op_sql} SELECT c FROM tc2;",
                    dialect=pg_ver,
                )
                self.assertEqual(p_set.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
                self.assertIn("UNIQUE NULLS NOT DISTINCT (c)", p_set.backing_table_ddl)
                self.assertFalse(any("__matview_key_" in fn for fn in p_set.function_names))

            # Explicit deterministic COLLATE "C" override and WHERE-only filter keep normal __mv_pk.
            p_ovr = generate_materialized_view(
                schema_sql,
                'CREATE VIEW v_ovr AS SELECT c COLLATE "C" AS cb, COUNT(*) AS n FROM tc GROUP BY c COLLATE "C";',
                dialect=pg_ver,
            )
            self.assertNotIn("UNIQUE NULLS NOT DISTINCT", p_ovr.backing_table_ddl)
            p_wh = generate_materialized_view(
                schema_sql,
                "CREATE VIEW v_wh AS SELECT d, COUNT(*) AS n FROM tc WHERE c = 'a' GROUP BY d;",
                dialect=pg_ver,
            )
            self.assertNotIn("UNIQUE NULLS NOT DISTINCT", p_wh.backing_table_ddl)
            guard_wh = next(d for d in p_wh.trigger_ddls if d.startswith("DO $mv_coll$"))
            self.assertIn("pg_collation_for(", guard_wh)
            self.assertNotIn("attrelid = ANY", guard_wh)

        # Grouped expressions over a nondeterministic key take the key's member
        # row (window first_value, refreshed together with the key), and
        # NULL-safe key matches keep an index-usable `=` / `IS NULL` arm.
        p_dep = generate_materialized_view(
            schema_sql,
            'CREATE VIEW v_dep AS SELECT c, c COLLATE "C" AS cb, COUNT(*) AS n FROM tc GROUP BY c;',
            dialect="postgres:18",
        )
        dep_trigs = "\n".join(p_dep.trigger_ddls)
        self.assertIn("pg_catalog.first_value(__mv_w.__mv_x0) OVER __mv_win AS __mv_x0", dep_trigs)
        self.assertIn("(c, cb) = (SELECT", dep_trigs)
        self.assertNotIn(" c = (SELECT CASE", dep_trigs)
        # Leaving spellings are read per row (raw), not through the one-member-per-group window.
        self.assertIn("pg_catalog.array_agg(DISTINCT ROW(__mv_p.__mv_rk0)::pg_catalog.text)", dep_trigs)
        self.assertIn(
            "(__matview_store_v_dep.c = __mv_r.__mv_key0 OR (__matview_store_v_dep.c IS NULL AND __mv_r.__mv_key0 IS NULL))",
            dep_trigs,
        )
        self.assertIn("((tc.c) = (__matview_store_v_dep.c) OR ((tc.c) IS NULL AND (__matview_store_v_dep.c) IS NULL))", dep_trigs)

        # 2. PG 14 lacks UNIQUE NULLS NOT DISTINCT -> clean full-refresh fallback with COLLATION_KEY_FALLBACK.
        for view_sql in (
            "CREATE VIEW v14_g AS SELECT c, COUNT(*) AS n FROM tc GROUP BY c;",
            "CREATE VIEW v14_d AS SELECT DISTINCT c FROM tc;",
            "CREATE VIEW v14_u AS SELECT c FROM tc UNION SELECT c FROM tc2;",
        ):
            p14 = generate_materialized_view(schema_sql, view_sql, dialect="postgres:14")
            self.assertEqual(p14.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)
            self.assertTrue(
                any(d.code == COLLATION_KEY_FALLBACK for d in p14.strategy_diagnostics),
                p14.strategy_diagnostics,
            )

        # 3. Regression checks:
        #    - Explicit COLLATE "C" overrides implicit nondet collation in COALESCE / || / UNION;
        #    - SELECT DISTINCT with non-int PK offset_batch uses MERGE INTO ... IS NOT DISTINCT FROM;
        #    - Dot (pg_catalog.lower(c), (lf).s) and Cast (CAST(d AS ci_dom), ROW(...)::ci_leaf)
        #      propagate nondet collation on PG 15+ and fall back cleanly on PG 14;
        #    - Custom composite with non-hashable JSON field in Tier 2 uses view lock, not hash_record_extended;
        #    - Quoted mixed-case and schema-qualified collations do not poison deterministic collations;
        #    - Signature hash changes when nondeterministic_collation flips on a column.
        ext_schema = (
            "CREATE COLLATION mv_ci (provider = icu, locale = 'und-u-ks-level2', deterministic = false);"
            "CREATE COLLATION s2.mycoll (provider = icu, locale = 'und-u-ks-level2', deterministic = false);"
            "CREATE DOMAIN ci_dom AS TEXT COLLATE mv_ci;"
            "CREATE TYPE ci_leaf AS (n INT, s TEXT COLLATE mv_ci);"
            "CREATE TYPE ci_json AS (s TEXT COLLATE mv_ci, j JSON);"
            "CREATE TABLE tc (id INT PRIMARY KEY, c TEXT COLLATE mv_ci, d TEXT, v INT);"
            "CREATE TABLE tc2 (id INT PRIMARY KEY, c TEXT COLLATE mv_ci, w INT);"
            "CREATE TABLE t_str (id TEXT PRIMARY KEY, c TEXT COLLATE mv_ci);"
            "CREATE TABLE t_ext (id INT PRIMARY KEY, lf ci_leaf, cj ci_json, d TEXT, dom_c ci_dom COLLATE \"C\");"
        )
        # Explicit COLLATE "C" wins over implicit nondet c on PG 14 (stays incremental, no fallback).
        for view_sql in (
            'CREATE VIEW v14_coal AS SELECT COALESCE(d COLLATE "C", c) AS k, COUNT(*) AS n FROM tc GROUP BY COALESCE(d COLLATE "C", c);',
            'CREATE VIEW v14_cat AS SELECT c || (d COLLATE "C") AS k, COUNT(*) AS n FROM tc GROUP BY c || (d COLLATE "C");',
            'CREATE VIEW v14_uc AS SELECT c FROM tc UNION SELECT d COLLATE "C" FROM tc;',
            'CREATE VIEW v14_dom_c AS SELECT dom_c, COUNT(*) AS n FROM t_ext GROUP BY dom_c;',
        ):
            p14_det = generate_materialized_view(ext_schema, view_sql, dialect="postgres:14")
            self.assertEqual(p14_det.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA, view_sql)
            self.assertNotIn("UNIQUE NULLS NOT DISTINCT", p14_det.backing_table_ddl, view_sql)

        # SELECT DISTINCT offset_batch on non-integer PK emits MERGE INTO ... IS NOT DISTINCT FROM.
        p_dst_off = generate_materialized_view(
            ext_schema,
            "CREATE VIEW v_dst_off AS SELECT DISTINCT c FROM t_str;",
            dialect="postgres:18",
            incremental_backfill=True,
        )
        inc_sql = "\n".join(p_dst_off.initial_populate_sqls)
        self.assertIn("MERGE INTO", inc_sql)
        self.assertIn("IS NOT DISTINCT FROM", inc_sql)

        # A composite field's collation is not known statically: the backing column
        # could not be declared with it, so the view is fully refreshed (announced);
        # an explicit COLLATE declares it.
        p_dot = generate_materialized_view(
            ext_schema, "CREATE VIEW v_dot_f AS SELECT (lf).s AS fs, COUNT(*) AS n FROM t_ext GROUP BY (lf).s;",
            dialect="postgres:18",
        )
        self.assertEqual(p_dot.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)
        self.assertIn(COLLATION_KEY_FALLBACK, {d.code for d in p_dot.strategy_diagnostics})
        self.assertIn("explicit COLLATE", " ".join(d.message for d in p_dot.strategy_diagnostics))
        # Casts to built-in collatable types keep the operand's collation.
        p_cast_t = generate_materialized_view(
            ext_schema, "CREATE VIEW v_cast_t AS SELECT c::VARCHAR(9) AS k, COUNT(*) AS n FROM tc GROUP BY c::VARCHAR(9);",
            dialect="postgres:18",
        )
        self.assertIn("COLLATE mv_ci", p_cast_t.backing_table_ddl)
        self.assertIn("UNIQUE NULLS NOT DISTINCT (k)", p_cast_t.backing_table_ddl)
        # Dot / Cast target types use UNIQUE NULLS NOT DISTINCT on PG 15+ and fall back on PG 14.
        for view_sql in (
            "CREATE VIEW v_dot_f AS SELECT (lf).s COLLATE mv_ci AS fs, COUNT(*) AS n FROM t_ext GROUP BY (lf).s COLLATE mv_ci;",
            "CREATE VIEW v_cast_d AS SELECT CAST(d AS ci_dom) AS cd, COUNT(*) AS n FROM t_ext GROUP BY CAST(d AS ci_dom);",
            "CREATE VIEW v_cast_l AS SELECT ROW(id, d)::ci_leaf AS cl, COUNT(*) AS n FROM t_ext GROUP BY ROW(id, d)::ci_leaf;",
        ):
            p18_dc = generate_materialized_view(ext_schema, view_sql, dialect="postgres:18")
            self.assertEqual(p18_dc.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA, view_sql)
            self.assertIn("UNIQUE NULLS NOT DISTINCT", p18_dc.backing_table_ddl, view_sql)
            self.assertFalse(any("__matview_key_" in fn for fn in p18_dc.function_names), view_sql)
            p14_dc = generate_materialized_view(ext_schema, view_sql, dialect="postgres:14")
            self.assertEqual(p14_dc.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC, view_sql)
        # Schema-qualified function call `pg_catalog.lower(c)` propagates nondet collation (Dot(Func)),
        # and signature hashing distinguishes nondeterministic_collation flips on identical data_type.
        from dataclasses import replace as _dc_replace
        from matview.compiler import IncrementalViewCompiler
        from matview.manager import MaterializedViewManager, _apply_pg_offline_nondet_metadata
        from matview.sql_frontend import parse_view_definition

        ext_schemas_p, ext_ev_p = _apply_pg_offline_nondet_metadata(
            ext_schema, parse_table_schema(ext_schema, dialect=Dialect.POSTGRES), parse_engine_version("postgres:18")
        )
        comp_dot = IncrementalViewCompiler(
            ext_schemas_p,
            parse_view_definition("CREATE VIEW v_dot_fn AS SELECT c, COUNT(*) AS n FROM tc GROUP BY c;", dialect=Dialect.POSTGRES),
            dialect=Dialect.POSTGRES,
            engine_version=ext_ev_p,
        )
        self.assertTrue(comp_dot._pg_expr_has_nondet_collation("pg_catalog.lower(c)"))
        self.assertFalse(comp_dot._pg_expr_has_nondet_collation("pg_catalog.length(c)"))

        mgr_sig = MaterializedViewManager.__new__(MaterializedViewManager)
        mgr_sig.dialect = Dialect.POSTGRES
        mgr_sig.subdialect = ext_ev_p.subdialect
        p_sig = generate_materialized_view(
            ext_schema,
            "CREATE VIEW v_sig_lf AS SELECT lf, COUNT(*) AS n FROM t_ext GROUP BY lf;",
            dialect="postgres:18",
        )
        ts_nd = ext_schemas_p["t_ext"]
        ts_det = _dc_replace(
            ts_nd,
            columns={
                k: (_dc_replace(v, nondeterministic_collation=False) if k == "lf" else v)
                for k, v in ts_nd.columns.items()
            },
        )
        self.assertNotEqual(
            mgr_sig._compute_signature(p_sig, {"t_ext": ts_nd}),
            mgr_sig._compute_signature(p_sig, {"t_ext": ts_det}),
        )

        # Tier 2 custom composite containing non-hashable JSON falls back to view lock (no hash_record_extended).
        p_cj = generate_materialized_view(
            ext_schema,
            "CREATE VIEW v_cj AS SELECT id, COUNT(*) OVER (PARTITION BY cj) AS n FROM t_ext;",
            dialect="postgres:18",
        )
        self.assertEqual(p_cj.strategy, MaintenanceStrategy.GROUP_SCOPED_DELTA)
        self.assertNotIn("hash_record_extended", "\n".join(p_cj.trigger_ddls))
        self.assertFalse(any("__matview_key_" in fn for fn in p_cj.function_names))

        # Schema-qualified nondet s2.mycoll must NOT poison deterministic s1.mycoll or unqualified mycoll.
        p_s1 = generate_materialized_view(
            ext_schema + "CREATE TABLE t_s1 (id INT PRIMARY KEY, a TEXT COLLATE s1.mycoll, b TEXT COLLATE mycoll);",
            "CREATE VIEW v_s1 AS SELECT a, b, COUNT(*) AS n FROM t_s1 GROUP BY a, b;",
            dialect="postgres:18",
        )
        self.assertNotIn("UNIQUE NULLS NOT DISTINCT", p_s1.backing_table_ddl)

        # Guard uses pg_collation_is_visible on unqualified matches and anchors pg_catalog.replace on __mv_one.
        guard_s1 = next(d for d in p_s1.trigger_ddls if d.startswith("DO $mv_coll$"))
        self.assertIn("pg_collation_is_visible(c.oid)", guard_s1)
        self.assertIn("FROM (SELECT 1) AS __mv_one ", guard_s1)

        # PG 12/13 do not have hash_record_extended (added in PG 14): Tier 2 must use whole-view lock.
        p_t2_13 = generate_materialized_view(
            ext_schema,
            "CREATE VIEW v_t2_13 AS SELECT id, COUNT(*) OVER (PARTITION BY c) AS n FROM tc;",
            dialect="postgres:13",
        )
        self.assertNotIn("hash_record_extended", "\n".join(p_t2_13.trigger_ddls))
        p_t2_15 = generate_materialized_view(
            ext_schema,
            "CREATE VIEW v_t2_15 AS SELECT id, COUNT(*) OVER (PARTITION BY c) AS n FROM tc;",
            dialect="postgres:15",
        )
        self.assertIn("hash_record_extended", "\n".join(p_t2_15.trigger_ddls))

        # Native EXCEPT/INTERSECT population prefers branch-0 spelling and triggers avoid pairwise N^2 IS NOT DISTINCT FROM joins.
        p_exc = generate_materialized_view(
            ext_schema,
            "CREATE VIEW v_exc AS SELECT c FROM tc EXCEPT SELECT c FROM tc2;",
            dialect="postgres:18",
        )
        self.assertIn("(__mv_b0 > 0) DESC", "\n".join(p_exc.initial_populate_sqls))
        exc_trigs = "\n".join(p_exc.trigger_ddls)
        self.assertIn("OVER (PARTITION BY", exc_trigs)
        self.assertNotIn("__mv_rep.__mv_c0 IS NOT DISTINCT FROM __mv_g.__mv_c0", exc_trigs)

        # Pre-15 remedy text matches the specific fallback reason and mode.
        p14_dst = generate_materialized_view(
            ext_schema,
            "CREATE VIEW v14_dst AS SELECT DISTINCT c FROM tc;",
            dialect="postgres:14",
        )
        dst_msg = " ".join(d.message for d in p14_dst.strategy_diagnostics)
        self.assertNotIn("NOT NULL", dst_msg)
        p14_dot = generate_materialized_view(
            ext_schema,
            "CREATE VIEW v14_dot AS SELECT (lf).s AS fs, COUNT(*) AS n FROM t_ext GROUP BY (lf).s;",
            dialect="postgres:14",
        )
        dot14_msg = " ".join(d.message for d in p14_dot.strategy_diagnostics)
        self.assertIn("explicit COLLATE", dot14_msg)
        self.assertNotIn("run PostgreSQL 15+", dot14_msg)

    def test_postgres_maintenance_triggers_are_enabled_always_on_root_and_partitions(self):
        schema_sql = (
            "CREATE TABLE t (id INT PRIMARY KEY, g INT, v INT);"
            "CREATE TABLE d (g INT PRIMARY KEY, name TEXT NOT NULL);"
        )
        schemas = parse_table_schema(schema_sql, dialect=Dialect.POSTGRES)
        plans = (
            generate_materialized_view(
                schemas,
                "CREATE VIEW v_projection AS SELECT id, v FROM t;",
                dialect=Dialect.POSTGRES,
            ),
            generate_materialized_view(
                schemas,
                "CREATE VIEW v_join AS SELECT d.name, COUNT(*) AS c "
                "FROM t JOIN d ON t.g = d.g GROUP BY d.name;",
                dialect=Dialect.POSTGRES,
            ),
        )
        for plan in plans:
            with self.subTest(view=plan.view_name):
                root_triggers = [d for d in plan.trigger_ddls if d.startswith("CREATE TRIGGER ")]
                self.assertTrue(root_triggers, plan.trigger_ddls)
                partition_install_sql = "\n".join(
                    d for d in plan.trigger_ddls if d.startswith("DO $mv_install$")
                )
                self.assertTrue(partition_install_sql, plan.trigger_ddls)
                root_always_ddls = {
                    d for d in plan.trigger_ddls
                    if d.startswith("ALTER TABLE ") and " ENABLE ALWAYS TRIGGER " in d
                }
                for ddl in root_triggers:
                    trigger_name = ddl.split("CREATE TRIGGER ", 1)[1].split()[0]
                    table_name = ddl.split(" ON ", 1)[1].split()[0]
                    self.assertIn(
                        f"ALTER TABLE {table_name} ENABLE ALWAYS TRIGGER {trigger_name};",
                        root_always_ddls,
                    )
                    self.assertIn(
                        f"ALTER TABLE %s ENABLE ALWAYS TRIGGER {trigger_name}",
                        partition_install_sql,
                    )

    def test_postgres_reentrant_nested_trigger_bracket_codegen(self) -> None:
        schema = """
        CREATE TABLE t (
            id INT PRIMARY KEY,
            g INT,
            v BIGINT,
            w INT
        );
        CREATE TABLE t_npk (
            g INT,
            v INT
        );
        CREATE TABLE u (
            id INT PRIMARY KEY,
            g INT,
            v BIGINT
        );
        CREATE TABLE u_str (
            code TEXT PRIMARY KEY,
            g INT,
            v BIGINT
        );
        """
        # 1. Single-table algebraic aggregate with COUNT(DISTINCT) and MIN/MAX:
        #    distinct aux stays auxiliary_table_names[0], staging table is appended,
        #    bracket tracks __mv_re, and reconcile forces extreme recompute.
        p_alg = generate_materialized_view(
            schema,
            "CREATE VIEW v_alg AS SELECT g, COUNT(*) AS c, SUM(v) AS s, MIN(v) AS lo, COUNT(DISTINCT w) AS dw FROM t GROUP BY g;",
            dialect=Dialect.POSTGRES,
        )
        self.assertEqual(len(p_alg.auxiliary_table_names), 2)
        self.assertTrue(p_alg.auxiliary_table_names[0].startswith("__matview_dist_"))
        self.assertEqual(p_alg.auxiliary_table_names[1], "__matview_stg_v_alg__t")
        alg_sql = "\n".join(p_alg.trigger_ddls)
        self.assertIn("__mv_re := GREATEST(__mv_re, 1);", alg_sql)
        self.assertIn(
            "__mv_overlap BOOLEAN := ((__mv_m & (__mv_m - 1)) <> 0) OR (__mv_re >= 2) OR (__mv_re <> 0 AND __mv_nd > 0);",
            alg_sql,
        )
        self.assertIn("PERFORM __matview_fn_s3_v_alg_reconcile();", alg_sql)
        self.assertIn("INSERT INTO __matview_stg_v_alg__t", alg_sql)
        rec_alg = next(d for d in p_alg.trigger_ddls if "__matview_fn_s3_v_alg_reconcile()" in d.splitlines()[0])
        self.assertIn("SELECT MIN(", rec_alg)
        self.assertIn("DELETE FROM __matview_stg_v_alg__t", rec_alg)

        # 2. Single-table Tier 2 group-scoped (with buckets) appends staging table after lock table;
        #    Tier 2 global window (without buckets) and Tier 3 use overlap_refresh_sql with no staging table.
        p_t2g = generate_materialized_view(
            schema,
            "CREATE VIEW v_t2g AS SELECT g, STRING_AGG(CAST(id AS TEXT), ',' ORDER BY id) AS ids FROM t GROUP BY g;",
            dialect=Dialect.POSTGRES,
        )
        self.assertEqual(tuple(p_t2g.auxiliary_table_names), tuple(["__matview_lock_v_t2g", "__matview_stg_v_t2g__t"]))
        self.assertIn("PERFORM __matview_fn_s3_v_t2g_reconcile();", "\n".join(p_t2g.trigger_ddls))

        p_t2w = generate_materialized_view(
            schema,
            "CREATE VIEW v_t2w AS SELECT id, SUM(v) OVER (ORDER BY id) AS rs FROM t;",
            dialect=Dialect.POSTGRES,
        )
        self.assertEqual(tuple(p_t2w.auxiliary_table_names), tuple(["__matview_lock_v_t2w"]))
        self.assertIn("__mv_re <> 0", "\n".join(p_t2w.trigger_ddls))

        p_t3 = generate_materialized_view(
            schema,
            "CREATE VIEW v_t3 AS SELECT id, v FROM t ORDER BY v DESC LIMIT 5;",
            dialect=Dialect.POSTGRES,
        )
        self.assertEqual(tuple(p_t3.auxiliary_table_names), tuple(["__matview_lock_v_t3"]))
        self.assertIn("__mv_re <> 0", "\n".join(p_t3.trigger_ddls))

        # 3. Native-PK projection, DISTINCT, UNION/EXCEPT/UNION ALL, and UNION ALL agg
        #    all emit per-source staging tables and a shared reconcile function.
        for vname, vsql, exp_aux in (
            ("v_pk", "CREATE VIEW v_pk AS SELECT id, g, v FROM t WHERE v > 0;", ["__matview_stg_v_pk__t"]),
            ("v_dst", "CREATE VIEW v_dst AS SELECT DISTINCT g, v FROM t;", ["__matview_stg_v_dst__t"]),
            ("v_u", "CREATE VIEW v_u AS SELECT g, v FROM t UNION SELECT g, v FROM u;", ["__matview_stg_v_u__t", "__matview_stg_v_u__u"]),
            ("v_ex", "CREATE VIEW v_ex AS SELECT g, v FROM t EXCEPT SELECT g, v FROM u;", ["__matview_stg_v_ex__t", "__matview_stg_v_ex__u"]),
            ("v_ua", "CREATE VIEW v_ua AS SELECT g, v FROM t UNION ALL SELECT g, v FROM u;", ["__matview_stg_v_ua__t", "__matview_stg_v_ua__u"]),
            ("v_uam", "CREATE VIEW v_uam AS SELECT g, v FROM t UNION ALL SELECT g, v FROM u_str;", ["__matview_stg_v_uam__t", "__matview_stg_v_uam__u_str"]),
            (
                "v_uagg",
                "CREATE VIEW v_uagg AS SELECT g, SUM(v) AS s, COUNT(*) AS c FROM (SELECT g, v FROM t UNION ALL SELECT g, v FROM u) AS x GROUP BY g;",
                ["__matview_stg_v_uagg__t", "__matview_stg_v_uagg__u"],
            ),
        ):
            plan = generate_materialized_view(schema, vsql, dialect=Dialect.POSTGRES)
            self.assertEqual(tuple(plan.auxiliary_table_names), tuple(exp_aux), vname)
            all_tr = "\n".join(plan.trigger_ddls)
            self.assertIn(f"PERFORM __matview_fn_s3_{vname}_reconcile();", all_tr, vname)
            self.assertIn("__mv_re <> 0", all_tr, vname)

        # Keyless bag projection uses Tier 3 overlap refresh bracket.
        p_bag = generate_materialized_view(
            schema, "CREATE VIEW v_bag AS SELECT g, v FROM t_npk;", dialect=Dialect.POSTGRES
        )
        self.assertEqual(tuple(p_bag.auxiliary_table_names), tuple(["__matview_lock_v_bag"]))
        bag_tr = "\n".join(p_bag.trigger_ddls)
        self.assertIn("__mv_re <> 0", bag_tr)
        self.assertIn("ELSIF __mv_dirty THEN", bag_tr)

        # 4. COUNT(*) stages zero user columns (only metadata __mv_tx/__mv_seq/__mv_s);
        #    mixed-case, case-differing ("val"/"Val"), and dotted ("a.b") columns are
        #    preserved and properly quoted in staging DDL and staging INSERTs;
        #    staging metadata column name collision fails closed.
        special_schema = """
        CREATE TABLE t_sp (
            id INT PRIMARY KEY,
            "Grp" INT,
            "Amount" INT,
            "a.b" INT,
            "val" INT,
            "Val" INT,
            wide_blob TEXT
        );
        CREATE TABLE t_meta (
            id INT PRIMARY KEY,
            __mv_tx INT,
            v INT
        );
        """
        p_cnt = generate_materialized_view(
            special_schema, "CREATE VIEW v_cnt AS SELECT COUNT(*) AS c FROM t_sp;", dialect=Dialect.POSTGRES
        )
        stg_cnt_ddl = next(d for d in p_cnt.auxiliary_table_ddls if "__matview_stg_v_cnt__t_sp" in d)
        self.assertNotIn("wide_blob", stg_cnt_ddl)
        self.assertNotIn("Amount", stg_cnt_ddl)

        p_sp = generate_materialized_view(
            special_schema,
            'CREATE VIEW v_sp AS SELECT "Grp", SUM("Amount") AS sa, SUM("a.b") AS sab, SUM("val") AS sv1, SUM("Val") AS sv2 FROM t_sp GROUP BY "Grp";',
            dialect=Dialect.POSTGRES,
        )
        stg_sp_ddl = next(d for d in p_sp.auxiliary_table_ddls if "__matview_stg_v_sp__t_sp" in d)
        for col_q in ('"Grp"', '"Amount"', '"a.b"', '"val" INT', '"Val"'):
            self.assertIn(col_q, stg_sp_ddl)
        self.assertNotIn("wide_blob", stg_sp_ddl)
        sp_tr = "\n".join(p_sp.trigger_ddls)
        self.assertIn('__mv_n."Amount"', sp_tr)
        self.assertIn('__mv_n."a.b"', sp_tr)
        self.assertIn('__mv_n."Val"', sp_tr)
        self.assertIn("__mv_blk.__mv_bseq", sp_tr)
        self.assertIn("1::smallint", sp_tr)

        from matview.engines import UnsupportedMaterializedViewError

        with self.assertRaises(UnsupportedMaterializedViewError):
            generate_materialized_view(
                special_schema,
                "CREATE VIEW v_meta AS SELECT __mv_tx, SUM(v) AS s FROM t_meta GROUP BY __mv_tx;",
                dialect=Dialect.POSTGRES,
            )

        # 5. Case-insensitive table reference deduplication in UNION ALL aggregate
        #    emits one staging table (not duplicate __t and __T).
        p_uagg_ci = generate_materialized_view(
            schema,
            "CREATE VIEW v_uagg_ci AS SELECT g, SUM(v) AS s FROM ("
            "SELECT g, v FROM t WHERE w > 0 UNION ALL SELECT g, v FROM T WHERE w <= 0"
            ") AS x GROUP BY g;",
            dialect=Dialect.POSTGRES,
        )
        self.assertEqual(tuple(p_uagg_ci.auxiliary_table_names), tuple(["__matview_stg_v_uagg_ci__t"]))

    def test_mysql_join_delta_match_uses_nullsafe_eq_only_on_mysql_proper(self) -> None:
        """MySQL proper must join `__mv_delta` using `<=>` (avoiding MySQL 8.4
        cached-trigger `Item_equal` corruption on 1213/1205 retry), while
        MariaDB and SQLite must keep `=` (MariaDB falls back to `ALL` table
        scans on `<=>`)."""
        schema = """
        CREATE TABLE t1 (id INT PRIMARY KEY, k1 INT NOT NULL, amt INT NOT NULL, INDEX(k1));
        CREATE TABLE t2 (k1 INT NOT NULL, k2 INT NOT NULL, w INT NOT NULL);
        CREATE TABLE t3 (id INT PRIMARY KEY, k2 INT NOT NULL, grp INT NOT NULL, grp2 INT NOT NULL, ngrp INT NULL, INDEX(k2));
        """
        views = [
            (
                "3tbl_keyless_single_pk",
                "CREATE VIEW v_j3 AS SELECT c.grp, COUNT(*) AS cnt, SUM(a.amt * b.w) AS s "
                "FROM t1 a JOIN t2 b ON a.k1 = b.k1 JOIN t3 c ON b.k2 = c.k2 GROUP BY c.grp;",
            ),
            (
                "3tbl_composite_pk",
                "CREATE VIEW v_jc AS SELECT c.grp, c.grp2, COUNT(*) AS cnt "
                "FROM t1 a JOIN t2 b ON a.k1 = b.k1 JOIN t3 c ON b.k2 = c.k2 GROUP BY c.grp, c.grp2;",
            ),
            (
                "3tbl_global_agg",
                "CREATE VIEW v_jg AS SELECT COUNT(*) AS cnt, SUM(a.amt * b.w) AS s "
                "FROM t1 a JOIN t2 b ON a.k1 = b.k1 JOIN t3 c ON b.k2 = c.k2;",
            ),
            (
                "3tbl_nullable_grp",
                "CREATE VIEW v_jn AS SELECT c.ngrp, COUNT(*) AS cnt "
                "FROM t1 a JOIN t2 b ON a.k1 = b.k1 JOIN t3 c ON b.k2 = c.k2 GROUP BY c.ngrp;",
            ),
            (
                "2tbl_keyless",
                "CREATE VIEW v_j2 AS SELECT b.k2, COUNT(*) AS cnt, SUM(a.amt) AS s "
                "FROM t1 a JOIN t2 b ON a.k1 = b.k1 GROUP BY b.k2;",
            ),
        ]
        for engine, expect_ns in (
            ("mysql", True),
            ("mysql:8.4", True),
            ("mysql:9.7", True),
            ("mariadb:10.11", False),
            ("mariadb:11.8", False),
            ("mariadb:12.3", False),
            ("sqlite", False),
        ):
            # SUM over INT columns is exact on MySQL/MariaDB; on SQLite the columns
            # are non-STRICT (possibly REAL), refused by default: opt in explicitly.
            accept = SQLITE_FLOAT_OPT_IN if engine == "sqlite" else ()
            for label, vsql in views:
                with self.subTest(engine=engine, shape=label):
                    plan = generate_materialized_view(
                        schema, vsql, dialect=engine, ignore_limitations=True,
                        accept_limitations=accept,
                    )
                    all_trigs = "\n".join(plan.trigger_ddls)
                    self.assertIn("__mv_delta", all_trigs)
                    if expect_ns:
                        self.assertIn("<=> __mv_delta.", all_trigs, all_trigs)
                        self.assertNotIn(" = __mv_delta.", all_trigs, all_trigs)
                    else:
                        self.assertIn(" = __mv_delta.", all_trigs, all_trigs)
                        self.assertNotIn("<=> __mv_delta.", all_trigs, all_trigs)

            # 2-table unique-PK-lookup fast path (`direct_pk_match_old`, no `__mv_delta`):
            # also uses `<=>` on MySQL proper and `=` on MariaDB/SQLite.
            with self.subTest(engine=engine, shape="2tbl_unique_pk_lookup"):
                plan_u2 = generate_materialized_view(
                    schema,
                    "CREATE VIEW v_u2 AS SELECT c.grp, COUNT(*) AS cnt, SUM(a.amt) AS s "
                    "FROM t1 a JOIN t3 c ON a.k1 = c.id GROUP BY c.grp;",
                    dialect=engine,
                    ignore_limitations=True,
                    accept_limitations=accept,
                )
                a_au = next(d for d in plan_u2.trigger_ddls if "__t1_au" in d)
                self.assertNotIn("__mv_delta", a_au)
                if expect_ns:
                    self.assertIn("<=> (c.grp)", a_au, a_au)
                    self.assertNotIn(" = (c.grp)", a_au, a_au)
                else:
                    self.assertIn(" = (c.grp)", a_au, a_au)
                    self.assertNotIn("<=> (c.grp)", a_au, a_au)


def detect_version_for(conn):
    from matview.connectivity import detect_engine_version

    return detect_engine_version(conn, "sqlite")


class TestNonstandardSqliteStatisticsRefusal(unittest.TestCase):
    """SQLite has no built-in VAR_*/STDDEV_*. A connection that defines them
    (sqlean's `stats` extension, a loaded extension, an application-defined
    function) supplies what the ORIGINAL view calls; when it differs from the
    exact definition matview maintains, a view using it is refused explicitly.
    Detection is behavioural (the functions are evaluated on known values), so
    it does not depend on the driver class, wrappers, a pinned engine version or
    how the function got there; conforming functions are accepted."""

    SCHEMA = "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT NOT NULL, v REAL)"
    STAT_NAMES = ("var_pop", "var_samp", "stddev_pop", "stddev_samp")

    @staticmethod
    def _correctly_rounded_sqrt(q):
        """The binary64 value nearest to sqrt(q) for a non-negative Fraction q
        (ties to even), by exact comparison with the rounding midpoints."""
        from fractions import Fraction

        if q == 0:
            return 0.0
        r = math.sqrt(float(q))
        for cand in (math.nextafter(r, 0), r, math.nextafter(r, math.inf)):
            lo = (Fraction(math.nextafter(cand, 0)) + Fraction(cand)) / 2
            hi = (Fraction(cand) + Fraction(math.nextafter(cand, math.inf))) / 2
            if lo * lo < q < hi * hi:
                return cand
        raise AssertionError(q)

    @classmethod
    def _aggregate(cls, kind: str, conforming: bool):
        """A statistical aggregate. Conforming ones are the exact definition
        (the correctly rounded statistic of the exact values, in rational
        arithmetic). Non-conforming ones differ from it: 0.0 (not NULL) for a
        sample statistic of one value, and the sample divisor for the
        population statistics. (Python aggregates are not finalized for an
        empty input, so sqlean's 0.0-for-no-rows is not reproducible here.)"""
        from fractions import Fraction

        sample = kind.endswith("samp")
        root = kind.startswith("stddev")
        crsqrt = cls._correctly_rounded_sqrt

        class Agg:
            def __init__(self) -> None:
                self.vals = []

            def step(self, x) -> None:
                if x is not None:
                    self.vals.append(float(x))

            def finalize(self):
                n = len(self.vals)
                if n < (2 if sample else 1):
                    return None if conforming else 0.0
                if conforming:
                    exact = [Fraction(v) for v in self.vals]
                    mean_q = sum(exact, Fraction(0)) / n
                    var_q = sum(((v - mean_q) ** 2 for v in exact), Fraction(0)) / (n - 1 if sample else n)
                    return crsqrt(var_q) if root else float(var_q)
                mean = sum(self.vals) / n
                divisor = n - 1 if (sample or n > 1) else n
                var = sum((v - mean) ** 2 for v in self.vals) / divisor
                return math.sqrt(var) if root else var

        return Agg

    @staticmethod
    def _two_pass(kind: str) -> type:
        """The textbook two-pass floating-point evaluation (mean first, then the
        sum of squared deviations; STDDEV as sqrt of the rounded variance). It
        agrees with the exact definition on 1..5, one value, no value and on
        0.1, 0.2, 0.3, but not in general (e.g. 0.1, 0.2, 0.4)."""
        sample = kind.endswith("samp")
        root = kind.startswith("stddev")

        class TwoPass:
            def __init__(self) -> None:
                self.vals = []

            def step(self, x) -> None:
                if x is not None:
                    self.vals.append(float(x))

            def finalize(self):
                n = len(self.vals)
                if n < (2 if sample else 1):
                    return None
                mean = sum(self.vals) / n
                var = sum((v - mean) ** 2 for v in self.vals) / (n - 1 if sample else n)
                return math.sqrt(var) if root else var

        return TwoPass

    def _connect(self, conforming: Optional[bool], names=STAT_NAMES, cls=sqlite3.Connection):
        conn = sqlite3.connect(":memory:", isolation_level=None, factory=cls)
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT NOT NULL, v REAL)")
        if conforming is not None:
            for name in names:
                conn.create_aggregate(name, 1, self._aggregate(name, conforming))
        return conn

    def test_probe_distinguishes_missing_conforming_and_divergent_functions(self) -> None:
        from matview.engines import probe_sqlite_nonstandard_statistics as probe

        self.assertEqual(probe(self._connect(None)), frozenset())
        self.assertEqual(probe(self._connect(True)), frozenset())
        self.assertEqual(probe(self._connect(False)), frozenset(self.STAT_NAMES))
        self.assertEqual(probe(self._connect(False, names=("var_samp",))), frozenset({"var_samp"}))
        # An application-defined scalar function of the same name (repro: MV 0.0288889 vs live 42.0).
        conn = self._connect(None)
        conn.create_function("var_pop", 1, lambda x: 42.0)
        self.assertEqual(probe(conn), frozenset({"var_pop"}))
        # A function that errors cannot be shown to conform.
        conn = self._connect(None)
        conn.create_function("stddev_pop", 1, lambda x: 1 / 0)
        self.assertEqual(probe(conn), frozenset({"stddev_pop"}))

    @staticmethod
    def _welford(kind: str) -> type:
        """sqlean.py >= 3.54's stats algorithm (it reproduces sqlean's results
        bit for bit): NULL for a sample statistic of one value and for no value,
        so it agrees with the exact definition on 1..5 and on one value, but its
        running accumulation rounds differently on other inputs."""
        sample = kind.endswith("samp")
        root = kind.startswith("stddev")

        class Welford:
            def __init__(self) -> None:
                self.n, self.mean, self.m2 = 0, 0.0, 0.0

            def step(self, x) -> None:
                if x is not None:
                    self.n += 1
                    delta = float(x) - self.mean
                    self.mean += delta / self.n
                    self.m2 += delta * (float(x) - self.mean)

            def finalize(self):
                if self.n < (2 if sample else 1):
                    return None
                var = self.m2 / (self.n - 1 if sample else self.n)
                return math.sqrt(var) if root else var

        return Welford

    def test_probe_flags_a_running_accumulation_that_agrees_on_exact_inputs(self) -> None:
        """Regression (deferred sqlean lane, sqlean.py 3.54.1.0): sqlean's stats
        started returning NULL for one sample value and for no value, so the probe
        on 1..5 / one value no longer told them apart while the MV still diverged
        from the view (VAR_POP of 0.1, 0.2, 0.5: live 0.02888888888888889). The
        rounding-sensitive probe input flags every function."""
        from matview.engines import probe_sqlite_nonstandard_statistics as probe

        conn = self._connect(None)
        for name in self.STAT_NAMES:
            conn.create_aggregate(name, 1, self._welford(name))  # pyright: ignore[reportArgumentType]  # sqlite3 aggregate protocol
        for name, many, one in (
            ("var_pop", 2.0, 0.0), ("var_samp", 2.5, None),
            ("stddev_pop", math.sqrt(2.0), 0.0), ("stddev_samp", math.sqrt(2.5), None),
        ):
            # It does agree on the earlier probe points ...
            self.assertEqual(
                conn.execute(f"SELECT {name}(column1) FROM (VALUES (1), (2), (3), (4), (5))").fetchone(), (many,)
            )
            self.assertEqual(conn.execute(f"SELECT {name}(column1) FROM (VALUES (1))").fetchone(), (one,))
            self.assertEqual(conn.execute(f"SELECT {name}(column1) FROM (VALUES (1)) WHERE 0").fetchone(), (None,))
        # ... and is still flagged.
        self.assertEqual(probe(conn), frozenset(self.STAT_NAMES))

    def test_probe_flags_the_textbook_two_pass_evaluation(self) -> None:
        """The two-pass floating-point evaluation agrees with the exact
        definition on 1..5, one value, no value and 0.1, 0.2, 0.3, but it is not
        correctly rounded (0.1, 0.2, 0.4 separates every function), so the MV
        (the correctly rounded statistic) could not equal a view calling it."""
        from matview.engines import probe_sqlite_nonstandard_statistics as probe

        conn = self._connect(None)
        for name in self.STAT_NAMES:
            conn.create_aggregate(name, 1, self._two_pass(name))  # pyright: ignore[reportArgumentType]  # sqlite3 aggregate protocol
        self.assertEqual(probe(conn), frozenset(self.STAT_NAMES))

    def test_rounding_probe_expectations_are_the_correctly_rounded_statistics(self) -> None:
        """The probe's expected values are the exact definition (computed here
        from a rational reference, independent of the probe), and the probe
        input evaluates to exactly 0.1, 0.2, 0.3 on SQLite."""
        from fractions import Fraction

        from matview.engines import (
            _SQLITE_STATISTICS_EXPECTED,
            _SQLITE_STATISTICS_ROUNDING_PROBE,
            _SQLITE_STATISTICS_TWO_PASS_PROBE,
        )

        conn = self._connect(None)
        self.assertEqual(conn.execute(_SQLITE_STATISTICS_ROUNDING_PROBE).fetchall(), [(0.1,), (0.2,), (0.3,)])

        def correctly_rounded_sqrt(q: Fraction) -> float:
            r = math.sqrt(float(q))
            for cand in (math.nextafter(r, 0), r, math.nextafter(r, math.inf)):
                lo = (Fraction(math.nextafter(cand, 0)) + Fraction(cand)) / 2
                hi = (Fraction(cand) + Fraction(math.nextafter(cand, math.inf))) / 2
                if lo * lo < q < hi * hi:
                    return cand
            raise AssertionError(q)

        xs = [Fraction(0.1), Fraction(0.2), Fraction(0.3)]
        mean = sum(xs) / 3
        ss = sum((x - mean) ** 2 for x in xs)
        exact = {
            "var_pop": float(ss / 3),
            "var_samp": float(ss / 2),
            "stddev_pop": correctly_rounded_sqrt(ss / 3),
            "stddev_samp": correctly_rounded_sqrt(ss / 2),
        }
        self.assertEqual({k: v[2] for k, v in _SQLITE_STATISTICS_EXPECTED.items()}, exact)
        # The input separates the definitions: a running accumulation misses every one.
        for name in self.STAT_NAMES:
            agg = self._welford(name)()
            for x in (0.1, 0.2, 0.3):
                agg.step(x)
            self.assertNotEqual(agg.finalize(), exact[name], name)
        # The two-pass input: 0.1, 0.2, 0.4 exactly, its expected values the exact
        # definition, and the textbook two-pass evaluation misses every one.
        self.assertEqual(conn.execute(_SQLITE_STATISTICS_TWO_PASS_PROBE).fetchall(), [(0.1,), (0.2,), (0.4,)])
        xs = [Fraction(0.1), Fraction(0.2), Fraction(0.4)]
        mean = sum(xs) / 3
        ss = sum((x - mean) ** 2 for x in xs)
        exact = {
            "var_pop": float(ss / 3),
            "var_samp": float(ss / 2),
            "stddev_pop": correctly_rounded_sqrt(ss / 3),
            "stddev_samp": correctly_rounded_sqrt(ss / 2),
        }
        self.assertEqual({k: v[3] for k, v in _SQLITE_STATISTICS_EXPECTED.items()}, exact)
        for name in self.STAT_NAMES:
            agg = self._two_pass(name)()
            for x in (0.1, 0.2, 0.4):
                agg.step(x)
            self.assertNotEqual(agg.finalize(), exact[name], name)

    def test_every_detection_path_flags_the_connection(self) -> None:
        """Pinned versions, wrappers and subclasses of a driver connection, and
        extensions loaded into a stock connection (simulated by registering the
        function on a stock connection) are all detected: the probe never looks
        at the driver class or at how the version was obtained."""
        from matview.connectivity import detect_engine_version

        class Subclass(sqlite3.Connection):
            pass

        Subclass.__module__ = "sqlean.dbapi2"

        class Proxy:
            def __init__(self, inner) -> None:
                self._inner = inner

            def cursor(self):
                return self._inner.cursor()

            def __getattr__(self, name):
                return getattr(self._inner, name)

        flagged = frozenset(self.STAT_NAMES)
        for label, conn in (
            ("stock+extension", self._connect(False)),
            ("subclass", self._connect(False, cls=Subclass)),
            ("proxy", Proxy(self._connect(False))),
        ):
            for hint in (None, "sqlite", "sqlite:3.50.4", parse_engine_version("sqlite:3.50.4")):
                with self.subTest(conn=label, hint=hint):
                    self.assertEqual(detect_engine_version(conn, hint).sqlite_nonstandard_statistics, flagged)
        # Conforming functions and no functions: nothing flagged.
        for conn in (self._connect(None), self._connect(True)):
            self.assertEqual(detect_engine_version(conn, "sqlite:3.50.4").sqlite_nonstandard_statistics, frozenset())

    def test_registration_refuses_divergent_functions_even_with_a_pinned_version(self) -> None:
        from matview_sync import UnsupportedMaterializedViewError

        view = "CREATE VIEW sv AS SELECT g, var_pop(v) AS vp FROM t GROUP BY g;"
        # No code lifts this refusal, so it is the one reported under the default
        # too: the default float refusal would offer opt-ins that cannot help.
        refusal = r"var_pop\(v\).*No limitation code.*stats_var_pop"
        opt_ins = (None, SQLITE_FLOAT_OPT_IN, ("FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED",))
        for pin in ({}, {"engine_version": "sqlite:3.50.4"}, {"dialect": "sqlite:3.50.4"}):
            for ignore in (False, True):
                for accepted in opt_ins:
                    with self.subTest(pin=pin, ignore_limitations=ignore, accepted=accepted):
                        conn = self._connect(False)
                        with self.assertRaisesRegex(UnsupportedMaterializedViewError, refusal):
                            MaterializedViewManager(
                                conn, **({"dialect": Dialect.SQLITE} if not pin else pin)
                            ).register_view(view, ignore_limitations=ignore, accept_limitations=accepted)
                        with self.assertRaisesRegex(UnsupportedMaterializedViewError, refusal):
                            generate_materialized_view(
                                conn, view, ignore_limitations=ignore, accept_limitations=accepted, **pin
                            )
        # The conforming functions of the test harness / a correct UDF are accepted.
        conn = self._connect(True)
        MaterializedViewManager(conn, dialect=Dialect.SQLITE).register_view(
            view, accept_limitations=SQLITE_FLOAT_OPT_IN
        )

    def test_every_spelling_and_shape_is_refused_and_unflagged_names_are_not(self) -> None:
        from matview_sync import UnsupportedMaterializedViewError

        schemas = parse_table_schema(self.SCHEMA)
        all_flagged = EngineVersion(
            Dialect.SQLITE, parse_engine_version("sqlite:3.50.4").subdialect, (3, 50, 4),
            sqlite_nonstandard_statistics=frozenset(self.STAT_NAMES),
        )
        for fn in ("VAR_POP", "var_samp", "Stddev_Pop", "STDDEV_SAMP"):
            for shape in (
                f"SELECT g, {fn}(v) AS s FROM t GROUP BY g",
                f"SELECT g, 1 + {fn}(v) AS s FROM t GROUP BY g",
                f"SELECT g, COUNT(*) AS c FROM t GROUP BY g HAVING {fn}(v) > 1",
                f"WITH c AS (SELECT g, {fn}(v) AS s FROM t GROUP BY g) SELECT g, s FROM c",
            ):
                with self.subTest(shape=shape):
                    for ignore in (False, True):
                        # The message shows the user's spelling, not sqlglot's rendering.
                        with self.assertRaisesRegex(UnsupportedMaterializedViewError, rf"{fn}\(v\)"):
                            generate_materialized_view(
                                schemas, f"CREATE VIEW v AS {shape}", dialect=Dialect.SQLITE,
                                engine_version=all_flagged, ignore_limitations=ignore,
                                accept_limitations=FLOAT_OPT_IN,
                            )
        # Only the flagged names are refused; other views are unaffected.
        only_pop = EngineVersion(
            Dialect.SQLITE, all_flagged.subdialect, (3, 50, 4), sqlite_nonstandard_statistics=frozenset({"var_pop"})
        )
        generate_materialized_view(
            schemas, "CREATE VIEW v AS SELECT g, STDDEV_POP(v) AS s, SUM(v) AS t FROM t GROUP BY g",
            dialect=Dialect.SQLITE, engine_version=only_pop, accept_limitations=SQLITE_FLOAT_OPT_IN,
        )
        generate_materialized_view(
            schemas, "CREATE VIEW v AS SELECT g, SUM(v) AS s FROM t GROUP BY g",
            dialect=Dialect.SQLITE, engine_version=all_flagged, accept_limitations=SQLITE_FLOAT_OPT_IN,
        )

    def test_probe_checks_every_result_aspect(self) -> None:
        """Conforming everywhere except one aspect: the empty-set result (an
        aggregate that yields 0.0 for no row, as sqlean's did before 3.54; a
        Python UDF cannot, so a scripted connection supplies it), the result
        type (an integer where the exact definition is a float) and the
        rounding of each rounding-sensitive input."""
        from matview.engines import (
            _SQLITE_STATISTICS_EXPECTED,
            _SQLITE_STATISTICS_ROUNDING_PROBE,
            _SQLITE_STATISTICS_TWO_PASS_PROBE,
        )
        from matview.engines import probe_sqlite_nonstandard_statistics as probe

        class Scripted:
            def __init__(self, many, one, none, rounding, two_pass) -> None:
                self.answers = {"many": many, "one": one, "none": none, "rounding": rounding, "two_pass": two_pass}

            def cursor(self):
                answers = self.answers

                class Cursor:
                    row = None

                    def execute(self, sql):
                        if sql.endswith("WHERE 0"):
                            key = "none"
                        elif _SQLITE_STATISTICS_ROUNDING_PROBE in sql:
                            key = "rounding"
                        elif _SQLITE_STATISTICS_TWO_PASS_PROBE in sql:
                            key = "two_pass"
                        elif "UNION ALL" in sql:
                            key = "many"
                        else:
                            key = "one"
                        self.row = (answers[key],)

                    def fetchone(self):
                        return self.row

                return Cursor()

        exact = {"var_pop": (2.0, 0.0), "var_samp": (2.5, None), "stddev_pop": (math.sqrt(2.0), 0.0),
                 "stddev_samp": (math.sqrt(2.5), None)}

        def run(name, many, one, none, rounding=None, two_pass=None):
            if rounding is None:
                rounding = _SQLITE_STATISTICS_EXPECTED[name][2]
            if two_pass is None:
                two_pass = _SQLITE_STATISTICS_EXPECTED[name][3]
            conn = Scripted(many, one, none, rounding, two_pass)
            # Only `name` is defined: the others report no such function.
            cur_factory = conn.cursor

            class OnlyOne:
                def cursor(self):
                    cur = cur_factory()
                    inner = cur.execute

                    def execute(sql):
                        called = sql.split("(")[0].split()[-1]
                        if called != name:
                            raise sqlite3.OperationalError(f"no such function: {called}")
                        inner(sql)

                    cur.execute = execute
                    return cur

            return probe(OnlyOne())

        many, one = exact["var_samp"]
        self.assertEqual(run("var_samp", many, one, None), frozenset())
        self.assertEqual(run("var_samp", many, one, 0.0), frozenset({"var_samp"}))  # empty set
        self.assertEqual(run("var_samp", 2, one, None), frozenset({"var_samp"}))  # int, not float
        rounded = _SQLITE_STATISTICS_EXPECTED["var_samp"][2]
        self.assertEqual(  # one ulp off on the rounding-sensitive input
            run("var_samp", many, one, None, math.nextafter(rounded, 0)), frozenset({"var_samp"})
        )
        two_pass = _SQLITE_STATISTICS_EXPECTED["var_samp"][3]
        self.assertEqual(  # one ulp off on the two-pass-sensitive input
            run("var_samp", many, one, None, two_pass=math.nextafter(two_pass, math.inf)), frozenset({"var_samp"})
        )
        self.assertEqual(run("var_pop", 2.0, 0, None), frozenset({"var_pop"}))

    def test_unprobeable_connection_is_not_assumed_exact(self) -> None:
        """A connection whose cursor cannot be obtained (another thread, a
        stub) cannot be probed: views using VAR_*/STDDEV_* are refused with that
        reason, other views are unaffected."""
        import threading

        from matview_sync import UnsupportedMaterializedViewError

        holder = {}
        thread = threading.Thread(target=lambda: holder.setdefault("conn", sqlite3.connect(":memory:")))
        thread.start()
        thread.join()
        foreign = holder["conn"]  # created in another thread: cursor() raises here
        with self.assertRaises(Exception):
            foreign.cursor()
        for accepted in (None, SQLITE_FLOAT_OPT_IN):
            with self.subTest(accepted=accepted), self.assertRaisesRegex(
                UnsupportedMaterializedViewError, "could not be probed"
            ):
                generate_materialized_view(
                    parse_table_schema(self.SCHEMA), "CREATE VIEW v AS SELECT g, VAR_POP(v) AS s FROM t GROUP BY g",
                    dialect=Dialect.SQLITE,
                    engine_version=detect_version_for(foreign),
                    accept_limitations=accepted,
                )
        generate_materialized_view(
            parse_table_schema(self.SCHEMA), "CREATE VIEW v AS SELECT g, SUM(v) AS s FROM t GROUP BY g",
            dialect=Dialect.SQLITE, engine_version=detect_version_for(foreign),
            accept_limitations=SQLITE_FLOAT_OPT_IN,
        )

    def test_message_names_only_the_functions_the_view_uses(self) -> None:
        from matview_sync import UnsupportedMaterializedViewError

        conn = self._connect(False)
        with self.assertRaises(UnsupportedMaterializedViewError) as ctx:
            generate_materialized_view(
                conn, "CREATE VIEW v AS SELECT g, var_pop(v) AS s FROM t GROUP BY g", ignore_limitations=True,
                accept_limitations=SQLITE_FLOAT_OPT_IN,
            )
        message = str(ctx.exception)
        self.assertIn("defines var_pop ", message)
        for other in ("var_samp", "stddev_pop", "stddev_samp"):
            self.assertNotIn(other, message.replace("stats_" + other, ""))


class TestMariaDBUpdateIgnoreGuard(unittest.TestCase):
    """Offline codegen and native MariaDB edge-case tests for the ignored-update guard."""

    _MARIADB = parse_engine_version(Dialect.MYSQL, "11.8.9-MariaDB")
    _MYSQL = parse_engine_version(Dialect.MYSQL, "8.4.13")

    def test_mariadb_update_ignore_guard_codegen_shapes(self) -> None:
        # 1. PK / UNIQUE NOT NULL: O(1) keyed SUM(IF(...)) = 0 in AFTER UPDATE, NO BEFORE UPDATE trigger.
        for ddl in (
            "CREATE TABLE t (id INT PRIMARY KEY, g INT, v INT);",
            "CREATE TABLE t (id INT NOT NULL UNIQUE, g INT, v INT);",
        ):
            plan = generate_materialized_view(
                parse_table_schema(ddl, dialect=Dialect.MYSQL),
                "CREATE VIEW v_t AS SELECT g, SUM(v) AS s, COUNT(*) AS c FROM t GROUP BY g",
                dialect=Dialect.MYSQL,
                engine_version=self._MARIADB,
                ignore_limitations=True,
            )
            self.assertFalse(any(t.endswith("_bu") for t in plan.trigger_names), plan.trigger_names)
            au_ddl = next(s for s in plan.trigger_ddls if "AFTER UPDATE" in s)
            self.assertIn("SELECT COALESCE(SUM(IF(", au_ddl)
            self.assertIn("FROM t AS __mv_cur WHERE __mv_cur.id = OLD.id LOCK IN SHARE MODE) = 0", au_ddl)
            self.assertNotIn("@__mv_oc_", au_ddl)

        # 2. Single nullable UNIQUE key: BEFORE UPDATE captures @__mv_oc_<hash> on OLD.u IS NULL
        #    using WHERE __mv_cur.u IS NULL (never __mv_cur.u <=> OLD.u), and AFTER UPDATE uses
        #    CASE WHEN OLD.u IS NOT NULL THEN (...) = 0 ELSE ... < @__mv_oc_<hash>.
        plan_nu = generate_materialized_view(
            parse_table_schema("CREATE TABLE nu (u INT UNIQUE, g INT, v INT);", dialect=Dialect.MYSQL),
            "CREATE VIEW v_nu AS SELECT g, SUM(v) AS s, COUNT(*) AS c FROM nu GROUP BY g",
            dialect=Dialect.MYSQL,
            engine_version=self._MARIADB,
            ignore_limitations=True,
        )
        self.assertTrue(any(t.endswith("_bu") for t in plan_nu.trigger_names), plan_nu.trigger_names)
        bu_nu = next(s for s in plan_nu.trigger_ddls if "BEFORE UPDATE" in s)
        au_nu = next(s for s in plan_nu.trigger_ddls if "AFTER UPDATE" in s)
        self.assertIn("OLD.u IS NULL", bu_nu)
        self.assertIn("INTO @__mv_oc_", bu_nu)
        self.assertIn("WHERE __mv_cur.u IS NULL LOCK IN SHARE MODE", bu_nu)
        self.assertIn("WHEN OLD.u IS NOT NULL THEN (SELECT COALESCE(SUM(IF(", au_nu)
        self.assertIn("NEW.u IS NULL", au_nu)
        self.assertIn("< @__mv_oc_", au_nu)

        # 3. Two nullable UNIQUE keys: BOTH keys get WHEN branches and BEFORE UPDATE checks BOTH NULL.
        plan_nu2 = generate_materialized_view(
            parse_table_schema("CREATE TABLE nu2 (u1 INT UNIQUE, u2 INT UNIQUE, g INT, v INT);", dialect=Dialect.MYSQL),
            "CREATE VIEW v_nu2 AS SELECT g, SUM(v) AS s FROM nu2 GROUP BY g",
            dialect=Dialect.MYSQL,
            engine_version=self._MARIADB,
            ignore_limitations=True,
        )
        bu_nu2 = next(s for s in plan_nu2.trigger_ddls if "BEFORE UPDATE" in s)
        au_nu2 = next(s for s in plan_nu2.trigger_ddls if "AFTER UPDATE" in s)
        self.assertIn("(OLD.u1 IS NULL) AND (OLD.u2 IS NULL)", bu_nu2)
        self.assertIn("WHEN OLD.u1 IS NOT NULL THEN (SELECT COALESCE(SUM(IF(", au_nu2)
        self.assertIn("WHEN OLD.u2 IS NOT NULL THEN (SELECT COALESCE(SUM(IF(", au_nu2)

        # 4. Composite nullable UNIQUE(a, b): WHEN checks both non-NULL, BEFORE checks either NULL.
        plan_nuc = generate_materialized_view(
            parse_table_schema("CREATE TABLE nuc (a INT, b INT, g INT, v INT, UNIQUE (a, b));", dialect=Dialect.MYSQL),
            "CREATE VIEW v_nuc AS SELECT g, SUM(v) AS s FROM nuc GROUP BY g",
            dialect=Dialect.MYSQL,
            engine_version=self._MARIADB,
            ignore_limitations=True,
        )
        bu_nuc = next(s for s in plan_nuc.trigger_ddls if "BEFORE UPDATE" in s)
        au_nuc = next(s for s in plan_nuc.trigger_ddls if "AFTER UPDATE" in s)
        self.assertIn("OLD.a IS NULL OR OLD.b IS NULL", bu_nuc)
        self.assertIn("WHEN OLD.a IS NOT NULL AND OLD.b IS NOT NULL THEN (SELECT COALESCE(SUM(IF(", au_nuc)

        # 5. Keyless table with FK: BEFORE UPDATE + AFTER UPDATE count-drop guard emitted.
        plan_fk = generate_materialized_view(
            parse_table_schema(
                "CREATE TABLE p (id INT PRIMARY KEY);"
                "CREATE TABLE c (pid INT, g INT, v INT, FOREIGN KEY (pid) REFERENCES p(id));",
                dialect=Dialect.MYSQL,
            ),
            "CREATE VIEW v_c AS SELECT g, SUM(v) AS s FROM c GROUP BY g",
            dialect=Dialect.MYSQL,
            engine_version=self._MARIADB,
            ignore_limitations=True,
        )
        self.assertTrue(any(t.endswith("_bu") for t in plan_fk.trigger_names), plan_fk.trigger_names)
        bu_fk = next(s for s in plan_fk.trigger_ddls if "BEFORE UPDATE" in s)
        au_fk = next(s for s in plan_fk.trigger_ddls if "AFTER UPDATE" in s)
        self.assertIn("INTO @__mv_oc_", bu_fk)
        self.assertIn("< @__mv_oc_", au_fk)

        # 6. Keyless table WITHOUT any unique key or FK: no guard, no BEFORE UPDATE.
        plan_nk = generate_materialized_view(
            parse_table_schema("CREATE TABLE nk (g INT, v INT);", dialect=Dialect.MYSQL),
            "CREATE VIEW v_nk AS SELECT g, SUM(v) AS s FROM nk GROUP BY g",
            dialect=Dialect.MYSQL,
            engine_version=self._MARIADB,
            ignore_limitations=True,
        )
        self.assertFalse(any(t.endswith("_bu") for t in plan_nk.trigger_names))
        au_nk = next(s for s in plan_nk.trigger_ddls if "AFTER UPDATE" in s)
        self.assertNotIn("__mv_cur", au_nk)
        self.assertNotIn("@__mv_oc_", au_nk)

        # 7. mysql_prelock (MIN/MAX) + nullable UNIQUE key: single combined _bu trigger,
        #    mv_table prelock BEFORE base_t count, and count outside changed_guard.
        plan_mm = generate_materialized_view(
            parse_table_schema("CREATE TABLE nu (u INT UNIQUE, g INT, v INT);", dialect=Dialect.MYSQL),
            "CREATE VIEW v_mm AS SELECT g, MIN(v) AS mn FROM nu GROUP BY g",
            dialect=Dialect.MYSQL,
            engine_version=self._MARIADB,
            ignore_limitations=True,
        )
        bu_triggers = [s for s in plan_mm.trigger_ddls if "BEFORE UPDATE" in s]
        self.assertEqual(len(bu_triggers), 1)
        bu_mm = bu_triggers[0]
        self.assertLess(bu_mm.index("UPDATE "), bu_mm.index("INTO @__mv_oc_"))

        # 8. TIMESTAMP(3) columns omit CAST(... AS BINARY) to avoid MariaDB's
        #    cond_equal constant-propagation bug stripping fractional seconds.
        plan_ts = generate_materialized_view(
            parse_table_schema(
                "CREATE TABLE ts_t (u INT UNIQUE, ts TIMESTAMP(3) NULL, g INT, v INT);",
                dialect=Dialect.MYSQL,
            ),
            "CREATE VIEW v_ts AS SELECT ts, SUM(v) AS s FROM ts_t GROUP BY ts",
            dialect=Dialect.MYSQL,
            engine_version=self._MARIADB,
            ignore_limitations=True,
        )
        bu_ts = next(s for s in plan_ts.trigger_ddls if "BEFORE UPDATE" in s)
        au_ts = next(s for s in plan_ts.trigger_ddls if "AFTER UPDATE" in s)
        self.assertIn("(__mv_cur.ts <=> OLD.ts)", bu_ts)
        self.assertNotIn("CAST(__mv_cur.ts AS BINARY)", bu_ts)
        self.assertNotIn("CAST(__mv_cur.ts AS BINARY)", au_ts)

        # 9. Keyless partitioned table: BEFORE/AFTER count-drop guard emitted.
        plan_part = generate_materialized_view(
            parse_table_schema(
                "CREATE TABLE p1 (g INT, v INT) ENGINE=InnoDB "
                "PARTITION BY RANGE (g) (PARTITION p0 VALUES LESS THAN (10));",
                dialect=Dialect.MYSQL,
            ),
            "CREATE VIEW v_p1 AS SELECT g, SUM(v) AS s FROM p1 GROUP BY g",
            dialect=Dialect.MYSQL,
            engine_version=self._MARIADB,
            ignore_limitations=True,
        )
        self.assertTrue(any(t.endswith("_bu") for t in plan_part.trigger_names))
        bu_part = next(s for s in plan_part.trigger_ddls if "BEFORE UPDATE" in s)
        au_part = next(s for s in plan_part.trigger_ddls if "AFTER UPDATE" in s)
        self.assertIn("INTO @__mv_oc_", bu_part)
        self.assertIn("< @__mv_oc_", au_part)

        # 10. Nullable UNIQUE + FK or partitioned: MUST NOT take the `NEW.u IS NULL` short-circuit.
        for ddl in (
            "CREATE TABLE p (id INT PRIMARY KEY);"
            "CREATE TABLE nu_fk (u INT UNIQUE, pid INT, g INT, v INT, FOREIGN KEY (pid) REFERENCES p(id));",
            "CREATE TABLE nu_p (u INT, g INT, v INT, UNIQUE (u, g)) ENGINE=InnoDB "
            "PARTITION BY RANGE (g) (PARTITION p0 VALUES LESS THAN (10));",
        ):
            tbl = "nu_fk" if "nu_fk" in ddl else "nu_p"
            plan_nk = generate_materialized_view(
                parse_table_schema(ddl, dialect=Dialect.MYSQL),
                f"CREATE VIEW v_{tbl} AS SELECT g, SUM(v) AS s FROM {tbl} GROUP BY g",
                dialect=Dialect.MYSQL,
                engine_version=self._MARIADB,
                ignore_limitations=True,
            )
            au_nk = next(s for s in plan_nk.trigger_ddls if "AFTER UPDATE" in s)
            self.assertNotIn("NEW.u IS NULL", au_nk)
            self.assertIn("< @__mv_oc_", au_nk)

        # 11. Offline `CREATE UNIQUE INDEX ... ON t (u(5))` prefix index is recognized and guarded.
        for idx_sql in (
            "CREATE UNIQUE INDEX uq_u ON pfx (u(5));",
            "CREATE UNIQUE INDEX uq_u ON pfx (`u`(5) DESC);",
        ):
            plan_pfx = generate_materialized_view(
                parse_table_schema(
                    f"CREATE TABLE pfx (u VARCHAR(20), g INT, v INT); {idx_sql}",
                    dialect=Dialect.MYSQL,
                ),
                "CREATE VIEW v_pfx AS SELECT g, SUM(v) AS s FROM pfx GROUP BY g",
                dialect=Dialect.MYSQL,
                engine_version=self._MARIADB,
                ignore_limitations=True,
            )
            self.assertTrue(any(t.endswith("_bu") for t in plan_pfx.trigger_names))
            au_pfx = next(s for s in plan_pfx.trigger_ddls if "AFTER UPDATE" in s)
            self.assertIn("WHEN OLD.u IS NOT NULL THEN", au_pfx)
            self.assertIn("< @__mv_oc_", au_pfx)

        # 12. MySQL (non-MariaDB) emits neither guard nor _bu count trigger.
        plan_my = generate_materialized_view(
            parse_table_schema("CREATE TABLE nu (u INT UNIQUE, g INT, v INT);", dialect=Dialect.MYSQL),
            "CREATE VIEW v_nu AS SELECT g, SUM(v) AS s FROM nu GROUP BY g",
            dialect=Dialect.MYSQL,
            engine_version=self._MYSQL,
            ignore_limitations=True,
        )
        self.assertFalse(any(t.endswith("_bu") for t in plan_my.trigger_names))
        au_my = next(s for s in plan_my.trigger_ddls if "AFTER UPDATE" in s)
        self.assertNotIn("__mv_cur", au_my)
        self.assertNotIn("@__mv_oc_", au_my)

    def test_native_mariadb_update_ignore_nullable_unique_and_keyless_fk_edge_cases(self) -> None:
        dsn = os.environ.get("MYSQL_DSN")
        if not dsn:
            self.skipTest("MYSQL_DSN not set")
        import uuid
        import pymysql
        from typing import Any

        parsed = urlparse(dsn)
        def _connect() -> Any:
            return pymysql.connect(
                host=parsed.hostname or "127.0.0.1",
                port=parsed.port or 3306,
                user=parsed.username or "root",
                password=parsed.password or "",
                database=parsed.path.lstrip("/"),
                autocommit=False,
            )

        conn = _connect()
        cur = conn.cursor()
        cur.execute("SELECT VERSION()")
        ver_str = str((cur.fetchone() or ("",))[0])
        if "mariadb" not in ver_str.lower():
            cur.close()
            conn.close()
            self.skipTest("MariaDB-specific test")

        tag = f"mdui_{uuid.uuid4().hex[:8]}"
        t_ty = f"{tag}_ty"
        t_bu = f"{tag}_bu"
        t_par = f"{tag}_par"
        t_chd = f"{tag}_chd"
        t_dr = f"{tag}_dr"
        t_j = f"{tag}_j"
        views = [
            f"{tag}_v_ty", f"{tag}_v_ty_dist", f"{tag}_v_bu",
            f"{tag}_v_par", f"{tag}_v_dr", f"{tag}_v_join", f"{tag}_v_un",
        ]
        mgr = MaterializedViewManager(conn, dialect=Dialect.MYSQL, ignore_limitations=True)
        try:
            # 1. Case-insensitive VARCHAR UNIQUE + TIMESTAMP(3) + FLOAT + DISTINCT + JOIN + UNION
            cur.execute(
                f"CREATE TABLE {t_ty} ("
                f"u VARCHAR(16) COLLATE utf8mb4_general_ci UNIQUE, "
                f"ts TIMESTAMP(3) NULL, f FLOAT, g INT, v INT) ENGINE=InnoDB"
            )
            cur.execute(f"CREATE TABLE {t_j} (g INT PRIMARY KEY, lbl VARCHAR(16)) ENGINE=InnoDB")
            cur.execute(f"INSERT INTO {t_j} VALUES (1, 'one'), (2, 'two')")
            cur.execute(
                f"INSERT INTO {t_ty} VALUES "
                f"(NULL, '2024-03-05 12:00:00.123', 0.8, 1, 5), "
                f"(NULL, '2024-03-05 12:00:00.123', 0.8, 1, 5), "
                f"('a',  '2024-03-05 12:00:00.456', 1.5, 2, 7)"
            )
            # 2. User BEFORE UPDATE trigger mutating NEW.v on nullable UNIQUE table
            cur.execute(f"CREATE TABLE {t_bu} (u INT UNIQUE, g INT, v INT, pad INT) ENGINE=InnoDB")
            cur.execute(f"INSERT INTO {t_bu} VALUES (NULL, 1, 5, 0), (NULL, 1, 5, 0), (2, 2, 7, 0)")
            # 3. Incoming FK on keyless parent table (non-unique index)
            cur.execute(f"CREATE TABLE {t_par} (k INT, g INT, v INT, INDEX (k)) ENGINE=InnoDB")
            cur.execute(
                f"CREATE TABLE {t_chd} (pid INT, FOREIGN KEY (pid) REFERENCES {t_par}(k)) ENGINE=InnoDB"
            )
            cur.execute(f"INSERT INTO {t_par} VALUES (1, 1, 5), (1, 1, 5)")
            cur.execute(f"INSERT INTO {t_chd} VALUES (1)")
            # 4. Drift detection when a nullable UNIQUE index is added out-of-band to a keyless table
            cur.execute(f"CREATE TABLE {t_dr} (u INT, g INT, v INT) ENGINE=InnoDB")
            cur.execute(f"INSERT INTO {t_dr} VALUES (NULL, 1, 5), (NULL, 1, 5), (2, 2, 7)")
            # 5. Primary-key table with TIMESTAMP(3) + UNIQUE collision (regression for MariaDB
            #    WHERE-clause cond_equal bug on TIMESTAMP(n))
            t_pkts = f"{tag}_pkts"
            cur.execute(
                f"CREATE TABLE {t_pkts} (id INT PRIMARY KEY, u INT UNIQUE, ts TIMESTAMP(3) NULL, g INT, v INT) ENGINE=InnoDB"
            )
            cur.execute(
                f"INSERT INTO {t_pkts} VALUES "
                f"(1, 10, '2024-03-05 12:00:00.123', 1, 5), "
                f"(2, 20, '2024-03-05 12:00:00.456', 2, 7)"
            )
            conn.commit()

            view_sqls = {
                f"{tag}_v_ty": f"SELECT g, SUM(v) AS s, COUNT(*) AS c FROM {t_ty} GROUP BY g",
                f"{tag}_v_ty_dist": f"SELECT DISTINCT g, v FROM {t_ty}",
                f"{tag}_v_bu": f"SELECT g, SUM(v) AS s, COUNT(*) AS c FROM {t_bu} GROUP BY g",
                f"{tag}_v_par": f"SELECT g, SUM(v) AS s, COUNT(*) AS c FROM {t_par} GROUP BY g",
                f"{tag}_v_dr": f"SELECT g, SUM(v) AS s, COUNT(*) AS c FROM {t_dr} GROUP BY g",
                f"{tag}_v_pkts": f"SELECT ts, SUM(v) AS s, COUNT(*) AS c FROM {t_pkts} GROUP BY ts",
                f"{tag}_v_join": (
                    f"SELECT j.lbl, SUM(t.v) AS s, COUNT(*) AS c "
                    f"FROM {t_ty} t JOIN {t_j} j ON t.g = j.g GROUP BY j.lbl"
                ),
                f"{tag}_v_un": f"SELECT g, v FROM {t_ty} UNION SELECT g, v FROM {t_bu}",
            }
            views.append(f"{tag}_v_pkts")
            for vn, sql in view_sqls.items():
                mgr.register_view(f"CREATE VIEW {vn} AS {sql};")
            conn.commit()

            # Install a user BEFORE UPDATE trigger AFTER registration that mutates NEW.v
            cur.execute(
                f"CREATE TRIGGER {tag}_usr_bu BEFORE UPDATE ON {t_bu} FOR EACH ROW "
                f"SET NEW.v = OLD.v + 10;"
            )
            conn.commit()

            def _assert_all_exact(label: str) -> None:
                for vn, sql in view_sqls.items():
                    cur.execute(f"SELECT * FROM {vn}")
                    got = sorted(cur.fetchall(), key=lambda r: tuple("" if x is None else str(x) for x in r))
                    cur.execute(sql)
                    exp = sorted(cur.fetchall(), key=lambda r: tuple("" if x is None else str(x) for x in r))
                    self.assertEqual(got, exp, f"{label}: view {vn} diverged")

            # Case-insensitive collision ('A' collides with 'a') + case-only update ('a' -> 'A')
            # + FLOAT subtle change + TIMESTAMP(3) fractional seconds
            for stmt in (
                f"UPDATE IGNORE {t_ty} SET u = 'A', v = 9 WHERE u IS NULL",
                f"UPDATE {t_ty} SET u = 'A', f = 0.8 * 1.0000001 WHERE u = 'a'",
                f"UPDATE IGNORE {t_ty} SET u = 'b', v = 11 WHERE u IS NULL",
                # User BEFORE UPDATE mutates NEW.v even when only pad changes; both skipped & applied!
                f"UPDATE IGNORE {t_bu} SET u = 2, pad = 1 WHERE u IS NULL",
                f"UPDATE {t_bu} SET pad = 2 WHERE u IS NULL LIMIT 1",
                # Keyless parent table with incoming FK: UPDATE IGNORE fails FK RESTRICT on twins!
                f"UPDATE IGNORE {t_par} SET k = 2, v = 9",
                f"UPDATE {t_par} SET v = 6 WHERE k = 1 LIMIT 1",
                # PK table with TIMESTAMP(3): skipped UPDATE IGNORE must NOT be applied!
                f"UPDATE IGNORE {t_pkts} SET u = 20, v = 99 WHERE id = 1",
                f"UPDATE {t_pkts} SET v = 6 WHERE id = 1",
            ):
                cur.execute(stmt)
                _assert_all_exact(stmt)
            conn.commit()
            _assert_all_exact("post-commit")

            # Out-of-band ADD UNIQUE on previously keyless table -> check_schema_drift reports drifted
            # and re-registering (drop_view + register_view on MariaDB) installs the MariaDB guard.
            cur.execute(f"ALTER TABLE {t_dr} ADD UNIQUE (u)")
            conn.commit()
            self.assertEqual(mgr.check_schema_drift().get(f"{tag}_v_dr"), "drifted")
            conn.commit()
            mgr.drop_view(f"{tag}_v_dr")
            mgr.register_view(f"CREATE VIEW {tag}_v_dr AS {view_sqls[f'{tag}_v_dr']};")
            conn.commit()
            cur.execute(f"UPDATE IGNORE {t_dr} SET u = 2, v = 9 WHERE u IS NULL")
            conn.commit()
            _assert_all_exact("after drift re-register + UPDATE IGNORE")
        finally:
            conn.rollback()
            try:
                cur.execute(f"DROP TRIGGER IF EXISTS {tag}_usr_bu")
            except Exception:
                conn.rollback()
            for vn in views:
                try:
                    mgr.drop_view(vn)
                except Exception:
                    conn.rollback()
            for tbl in (t_chd, t_par, t_ty, t_j, t_bu, t_dr, f"{tag}_pkts"):
                try:
                    cur.execute(f"DROP TABLE IF EXISTS {tbl}")
                except Exception:
                    conn.rollback()
            conn.commit()
            cur.close()
            conn.close()


def _sqlite_rebuilding_triggers(schema_ddl: str, plan: Any) -> Set[Tuple[str, str]]:
    """``{(table, event)}`` of the plan's triggers whose body deletes every row
    of the backing store (an unconditional ``DELETE FROM <store>``, i.e. a
    rebuild), read back from a native SQLite install and parsed with sqlglot."""
    import sqlglot
    from sqlglot import TokenType, exp
    from sqlglot.dialects.sqlite import SQLite

    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(schema_ddl)
        for stmt in plan.all_statements():
            conn.execute(stmt)
        found: Set[Tuple[str, str]] = set()
        rows = conn.execute("SELECT tbl_name, sql FROM sqlite_master WHERE type = 'trigger'").fetchall()
        for tbl_name, trg_sql in rows:
            toks = SQLite().tokenize(trg_sql)
            words = [t.text.upper() for t in toks]
            if "BEFORE" in words[: words.index("ON")]:
                continue  # the writer guards (BEFORE INSERT/UPDATE) never rebuild
            i_when = words.index("AFTER") if "AFTER" in words else words.index("INSTEAD") + 1
            event = words[i_when + 1]
            i_begin = next(i for i, t in enumerate(toks) if t.token_type == TokenType.BEGIN or words[i] == "BEGIN")
            body = trg_sql[toks[i_begin].end + 1 : toks[-1].start]
            for stmt_ast in sqlglot.parse(body, read="sqlite"):
                if (
                    isinstance(stmt_ast, exp.Delete)
                    and stmt_ast.this.name == plan.backing_table_name
                    and stmt_ast.args.get("where") is None
                ):
                    found.add((tbl_name, event))
        return found
    finally:
        conn.close()


class TestSqliteFkCascadeJoinExactness(unittest.TestCase):
    """Verify SQLite FK referential actions connecting join sources stay exact:
    a Tier 1 join keeps its algebraic triggers and rebuilds only in the cascade
    parents' AFTER UPDATE/DELETE triggers, a Tier 2 self-join falls back to a
    full refresh (both announced as SQLITE_FK_CASCADE_JOIN_FULL_REFRESH),
    across direct, transitive, and self-join cascades, while unrelated FKs,
    NO ACTION/RESTRICT FKs, and single-table views stay on plain Tier 1."""

    def test_sqlite_fk_cascade_targets_and_routing_contracts(self) -> None:
        ddl = (
            'CREATE TABLE "my parent" (id INTEGER PRIMARY KEY, label TEXT NOT NULL);\n'
            'CREATE TABLE d (g INTEGER PRIMARY KEY, name TEXT NOT NULL, note TEXT);\n'
            'CREATE TABLE x (xid INTEGER PRIMARY KEY, tag TEXT NOT NULL);\n'
            'CREATE TABLE mid (mid INTEGER PRIMARY KEY, did INTEGER REFERENCES d(g) ON UPDATE CASCADE ON DELETE CASCADE);\n'
            'CREATE TABLE leaf (lid INTEGER PRIMARY KEY, mid INTEGER REFERENCES mid(mid) ON DELETE CASCADE, v INTEGER);\n'
            'CREATE TABLE t (\n'
            '    id INTEGER PRIMARY KEY,\n'
            '    g INTEGER REFERENCES d(g) ON UPDATE CASCADE ON DELETE SET NULL,\n'
            '    xid INTEGER REFERENCES x(xid) ON DELETE NO ACTION,\n'
            '    mp INTEGER REFERENCES "my parent" ON DELETE SET DEFAULT,\n'
            '    v INTEGER\n'
            ');\n'
            'CREATE TABLE nodes (\n'
            '    id INTEGER PRIMARY KEY,\n'
            '    pid INTEGER REFERENCES nodes(id) ON UPDATE CASCADE ON DELETE CASCADE,\n'
            '    name TEXT NOT NULL,\n'
            '    v INTEGER\n'
            ');\n'
            'CREATE TABLE nd (\n'
            '    id INTEGER PRIMARY KEY ON CONFLICT REPLACE,\n'
            '    g INTEGER REFERENCES d(g) ON UPDATE CASCADE NOT DEFERRABLE INITIALLY IMMEDIATE,\n'
            '    v INTEGER\n'
            ');\n'
        )
        schemas = parse_table_schema(ddl, dialect=Dialect.SQLITE)
        self.assertEqual(schemas["t"].fk_cascade_targets, ("d", "my parent"))
        self.assertEqual(
            schemas["t"].fk_cascade_edges,
            (("d", ("ON DELETE SET NULL", "ON UPDATE CASCADE")), ("my parent", ("ON DELETE SET DEFAULT",))),
        )
        self.assertEqual(schemas["mid"].fk_cascade_targets, ("d",))
        self.assertEqual(schemas["leaf"].fk_cascade_targets, ("mid",))
        self.assertEqual(schemas["nodes"].fk_cascade_targets, ("nodes",))
        # Valid SQLite tables with NOT DEFERRABLE / ON CONFLICT REPLACE are not dropped.
        self.assertIn("nd", schemas)
        self.assertTrue(schemas["nd"].has_on_conflict_replace)
        self.assertEqual(schemas["nd"].fk_cascade_edges, (("d", ("ON UPDATE CASCADE",)),))

        # Direct, transitive, CROSS JOIN, 3-table JOIN and quoted-parent
        # cascading FKs keep Tier 1: only the cascade parent's AFTER triggers
        # of the events whose FK actions reach another source rebuild
        # (SQLITE_FK_CASCADE_JOIN_FULL_REFRESH); an UPDATE fires only ON
        # UPDATE actions and a DELETE only ON DELETE actions.
        # SUM over a column of a non-STRICT table may accumulate REAL values,
        # so those views are refused by default (FLOAT_PLAN_DEPENDENT_REFUSED,
        # asserted below) and opt in to FLOAT_REASSOCIATION_ALLOWED here, which
        # adds exactly one FLOAT_RELAXED_MAINTENANCE diagnostic after the
        # cascade one; COUNT-only views are unaffected by the opt-in.
        both = ["UPDATE", "DELETE"]
        relaxed = ["FLOAT_RELAXED_MAINTENANCE"]
        for v_sql, parent, events, float_codes in (
            ("CREATE VIEW v_j AS SELECT d.name, COUNT(*) AS c, SUM(t.v) AS s FROM t JOIN d ON t.g = d.g GROUP BY d.name;", "d", both, relaxed),
            ("CREATE VIEW v_cross AS SELECT d.name, COUNT(*) AS c FROM t CROSS JOIN d GROUP BY d.name;", "d", both, []),
            ("CREATE VIEW v_3way AS SELECT x.tag, COUNT(*) AS c FROM t JOIN d ON t.g = d.g JOIN x ON t.xid = x.xid GROUP BY x.tag;", "d", both, []),
            # t -> "my parent" has only ON DELETE SET DEFAULT.
            ('CREATE VIEW v_qp AS SELECT p.label, COUNT(*) AS c FROM t JOIN "my parent" p ON t.mp = p.id GROUP BY p.label;', "my parent", ["DELETE"], []),
            # Transitive 2-hop cascade d -> mid -> leaf with mid absent from the
            # view: a d UPDATE updates mid (whose leaf FK is ON DELETE only),
            # so only DELETE reaches leaf.
            ("CREATE VIEW v_trans AS SELECT d.name, COUNT(*) AS c, SUM(leaf.v) AS s FROM leaf JOIN d ON leaf.lid = d.g GROUP BY d.name;", "d", ["DELETE"], relaxed),
            # NOT DEFERRABLE + ON CONFLICT REPLACE table joined to parent (ON UPDATE only).
            ("CREATE VIEW v_nd AS SELECT d.name, COUNT(*) AS c FROM nd JOIN d ON nd.g = d.g GROUP BY d.name;", "d", ["UPDATE"], []),
        ):
            plan = generate_materialized_view(schemas, v_sql, dialect=Dialect.SQLITE, accept_limitations=SQLITE_FLOAT_OPT_IN)
            self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA, v_sql)
            self.assertEqual(
                [d.code for d in plan.strategy_diagnostics],
                ["SQLITE_FK_CASCADE_JOIN_FULL_REFRESH", *float_codes],
                v_sql,
            )
            diag = plan.strategy_diagnostics[0]
            self.assertEqual(diag.strategy, Strategy.CASCADE_PARENT_REBUILD, v_sql)
            self.assertTrue(
                diag.message.startswith(
                    "exact result required: falling back to strategy rebuild on cascading parent UPDATE/DELETE. "
                ),
                v_sql,
            )
            self.assertIn(f"Only {' and '.join(events)} on {parent} rebuild the view", diag.message)
            self.assertIn("every INSERT", diag.message)
            self.assertIn("NO ACTION/RESTRICT", diag.message)
            self.assertEqual(diag.to_dict()["details"]["rebuild_tables"], [parent], v_sql)
            self.assertEqual(diag.to_dict()["details"]["rebuild_events"], {parent: events}, v_sql)
            if "UPDATE" in events:
                # Every view here reads COUNT(*), so every column of the parent
                # counts as read: the diagnostic must not promise a skip.
                self.assertIn(f"an UPDATE of {parent} rebuilds unless it leaves every column", diag.message)
                self.assertNotIn("unchanged is skipped", diag.message)
            assert plan.diagnostics is not None and plan.diagnostics.fallback_reason is not None
            self.assertIn("foreign-key referential actions", plan.diagnostics.fallback_reason, v_sql)
            # Structurally (installed natively, trigger bodies parsed): only the
            # parent's triggers of those events rebuild; no child trigger and
            # no INSERT trigger does.
            self.assertEqual(
                _sqlite_rebuilding_triggers(ddl, plan),
                {(parent, ev) for ev in events},
                v_sql,
            )

        # Without COUNT(*)/*, an UPDATE leaving the read columns unchanged is skipped.
        p_cols = generate_materialized_view(
            schemas,
            "CREATE VIEW v_cols AS SELECT d.name, SUM(t.v) AS s FROM t JOIN d ON t.g = d.g GROUP BY d.name;",
            dialect=Dialect.SQLITE,
            accept_limitations=SQLITE_FLOAT_OPT_IN,
        )
        self.assertIn(
            "an UPDATE of d leaving the columns the view reads from it (g, name) unchanged is skipped",
            p_cols.strategy_diagnostics[0].message,
        )

        # A Tier 2 self-INNER join over a self-referencing cascading FK keeps the
        # whole-view full refresh (every write re-runs the query).
        p_self = generate_materialized_view(
            schemas,
            "CREATE VIEW v_self_agg AS SELECT b.name AS parent_name, COUNT(*) AS c, SUM(a.v) AS s FROM nodes a JOIN nodes b ON a.pid = b.id GROUP BY b.name;",
            dialect=Dialect.SQLITE,
            accept_limitations=SQLITE_FLOAT_OPT_IN,
        )
        self.assertEqual(p_self.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)
        self.assertEqual(
            [d.code for d in p_self.strategy_diagnostics],
            ["SQLITE_FK_CASCADE_JOIN_FULL_REFRESH", "FLOAT_RELAXED_REFRESH"],
        )
        self.assertEqual(p_self.strategy_diagnostics[0].strategy, Strategy.FULL_REFRESH)
        self.assertEqual(
            p_self.strategy_diagnostics[0].to_dict()["details"]["rebuild_events"], {"nodes": ["INSERT", "UPDATE", "DELETE"]}
        )
        self.assertIn("every write to a joined table re-runs the view query", p_self.strategy_diagnostics[0].message)
        assert p_self.diagnostics is not None and p_self.diagnostics.fallback_reason is not None
        self.assertIn("foreign-key referential actions", p_self.diagnostics.fallback_reason)

        # Verify exact per-edge diagnostic attribution: v_j (t JOIN d) must NOT
        # leak the unrelated ON DELETE SET DEFAULT action from t -> "my parent".
        p_vj = generate_materialized_view(
            schemas,
            "CREATE VIEW v_j AS SELECT d.name, COUNT(*) AS c, SUM(t.v) AS s FROM t JOIN d ON t.g = d.g GROUP BY d.name;",
            dialect=Dialect.SQLITE,
            accept_limitations=SQLITE_FLOAT_OPT_IN,
        )
        msg_vj = p_vj.strategy_diagnostics[0].message
        self.assertIn("d -> t (ON DELETE SET NULL, ON UPDATE CASCADE)", msg_vj)
        self.assertNotIn("SET DEFAULT", msg_vj)

        # Transitive chain diagnostic attributes each hop accurately.
        p_trans = generate_materialized_view(
            schemas,
            "CREATE VIEW v_trans AS SELECT d.name, COUNT(*) AS c, SUM(leaf.v) AS s FROM leaf JOIN d ON leaf.lid = d.g GROUP BY d.name;",
            dialect=Dialect.SQLITE,
            accept_limitations=SQLITE_FLOAT_OPT_IN,
        )
        self.assertIn(
            "d -> mid (ON DELETE CASCADE, ON UPDATE CASCADE) -> leaf (ON DELETE CASCADE)",
            p_trans.strategy_diagnostics[0].message,
        )

        # Views already naturally Tier 3 on SQLite (join projection, join DISTINCT)
        # keep FULL_REFRESH_FALLBACK without diagnostic hijacking.
        for t3_sql in (
            "CREATE VIEW v_pj AS SELECT t.id, d.name, t.v FROM t JOIN d ON t.g = d.g;",
            "CREATE VIEW v_dist AS SELECT DISTINCT d.name, t.v FROM t JOIN d ON t.g = d.g;",
        ):
            p_t3 = generate_materialized_view(schemas, t3_sql, dialect=Dialect.SQLITE)
            self.assertEqual(p_t3.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC, t3_sql)
            self.assertEqual([d.code for d in p_t3.strategy_diagnostics], ["FULL_REFRESH_FALLBACK"], t3_sql)

        # Negative controls: single-table views, NO ACTION/RESTRICT FKs,
        # unrelated FKs, and PostgreSQL joins stay Tier 1.
        for v_sql, dial in (
            ("CREATE VIEW v_agg AS SELECT g, COUNT(*) AS c, SUM(v) AS s FROM t GROUP BY g;", Dialect.SQLITE),
            ("CREATE VIEW v_nsingle AS SELECT pid, COUNT(*) AS c FROM nodes GROUP BY pid;", Dialect.SQLITE),
            ("CREATE VIEW v_noact AS SELECT x.tag, COUNT(*) AS c FROM t JOIN x ON t.xid = x.xid GROUP BY x.tag;", Dialect.SQLITE),
            ("CREATE VIEW v_self_other AS SELECT x.tag, COUNT(*) AS c FROM nodes JOIN x ON nodes.id = x.xid GROUP BY x.tag;", Dialect.SQLITE),
            ("CREATE VIEW v_pg_j AS SELECT d.name, COUNT(*) AS c, SUM(t.v) AS s FROM t JOIN d ON t.g = d.g GROUP BY d.name;", Dialect.POSTGRES),
        ):
            plan = generate_materialized_view(
                schemas, v_sql, dialect=dial,
                accept_limitations=SQLITE_FLOAT_OPT_IN if dial is Dialect.SQLITE else (),
            )
            self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA, (dial, v_sql))

        # Default (no opt-in): SUM over a non-STRICT SQLite column is refused,
        # for the cascade join and the plain single-table view alike.
        for v_sql in (
            "CREATE VIEW v_j AS SELECT d.name, COUNT(*) AS c, SUM(t.v) AS s FROM t JOIN d ON t.g = d.g GROUP BY d.name;",
            "CREATE VIEW v_agg AS SELECT g, COUNT(*) AS c, SUM(v) AS s FROM t GROUP BY g;",
        ):
            with self.assertRaises(DiagnosedRefusal, msg=v_sql) as ctx:
                generate_materialized_view(schemas, v_sql, dialect=Dialect.SQLITE)
            self.assertEqual(ctx.exception.diagnostic.code, "FLOAT_PLAN_DEPENDENT_REFUSED", v_sql)

        # Manually constructed TableSchema with fk_cascade_actions but no
        # fk_cascade_edges fails closed on SQLite joins.
        from matview.logical_ir import ColumnDef

        manual_schemas = {
            "d": TableSchema("d", {"g": ColumnDef("g", "INTEGER", not_null=True, primary_key=True, is_rowid_alias=True), "name": ColumnDef("name", "TEXT", not_null=True)}, pk_columns=("g",)),
            "t": TableSchema("t", {"id": ColumnDef("id", "INTEGER", not_null=True, primary_key=True, is_rowid_alias=True), "g": ColumnDef("g", "INTEGER"), "v": ColumnDef("v", "INTEGER")}, fk_cascade_actions=("ON DELETE CASCADE",), pk_columns=("id",)),
        }
        p_manual = generate_materialized_view(
            manual_schemas,
            "CREATE VIEW v_man AS SELECT d.name, COUNT(*) AS c FROM t JOIN d ON t.g = d.g GROUP BY d.name;",
            dialect=Dialect.SQLITE,
        )
        # (Every other join occurrence counts as its cascade parent.)
        self.assertEqual(p_manual.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
        self.assertEqual([d.code for d in p_manual.strategy_diagnostics], ["SQLITE_FK_CASCADE_JOIN_FULL_REFRESH"])
        self.assertEqual(p_manual.strategy_diagnostics[0].to_dict()["details"]["rebuild_tables"], ["d"])
        # (Only a DELETE can fire an ON DELETE action, whatever the parent.)
        self.assertEqual(p_manual.strategy_diagnostics[0].to_dict()["details"]["rebuild_events"], {"d": ["DELETE"]})
        self.assertEqual(
            _sqlite_rebuilding_triggers(
                "CREATE TABLE d (g INTEGER PRIMARY KEY, name TEXT NOT NULL);\n"
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER);",
                p_manual,
            ),
            {("d", "DELETE")},
        )
        # An unrecognised recorded action fails closed (both events rebuild).
        manual_odd = dict(manual_schemas)
        manual_odd["t"] = replace(manual_schemas["t"], fk_cascade_actions=("ON DELETE FROB",))
        p_odd = generate_materialized_view(
            manual_odd,
            "CREATE VIEW v_man AS SELECT d.name, COUNT(*) AS c FROM t JOIN d ON t.g = d.g GROUP BY d.name;",
            dialect=Dialect.SQLITE,
        )
        self.assertEqual(p_odd.strategy_diagnostics[0].to_dict()["details"]["rebuild_events"], {"d": ["UPDATE", "DELETE"]})

    def test_sqlite_pragma_and_sqlalchemy_fk_edge_introspection(self) -> None:
        import sqlite3
        from matview.connectivity import introspect_sqlite_schemas

        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(
                """
                CREATE TABLE d (g INTEGER PRIMARY KEY, name TEXT NOT NULL);
                CREATE TABLE x (xid INTEGER PRIMARY KEY);
                CREATE TABLE "my parent" (id INTEGER PRIMARY KEY);
                CREATE TABLE child_mixed (
                    id INTEGER PRIMARY KEY,
                    g INTEGER REFERENCES d(g) ON UPDATE CASCADE ON DELETE SET NULL,
                    xid INTEGER REFERENCES x(xid) ON DELETE NO ACTION,
                    mp INTEGER REFERENCES "my parent"(id) ON DELETE CASCADE
                );
                CREATE TABLE child_noact (
                    id INTEGER PRIMARY KEY,
                    xid INTEGER REFERENCES x(xid) ON DELETE NO ACTION
                );
                """
            )
            conn.commit()
            live = introspect_sqlite_schemas(conn)
            self.assertEqual(
                live["child_mixed"].fk_cascade_edges,
                (("d", ("ON DELETE SET NULL", "ON UPDATE CASCADE")), ("my parent", ("ON DELETE CASCADE",))),
            )
            self.assertEqual(live["child_mixed"].fk_cascade_targets, ("d", "my parent"))
            self.assertTrue(live["child_mixed"].has_foreign_keys)
            self.assertEqual(live["child_noact"].fk_cascade_edges, ())
            self.assertTrue(live["child_noact"].has_foreign_keys)
        finally:
            conn.close()

        # Also exercise SQLAlchemy reflection path on SQLite when SQLAlchemy is available.
        from matview.connectivity import introspect_schemas_with_sqlalchemy

        try:
            import sqlalchemy as sa
        except ImportError:
            return
        eng = sa.create_engine("sqlite:///:memory:")
        try:
            with eng.begin() as sa_conn:
                sa_conn.execute(sa.text("CREATE TABLE d (g INTEGER PRIMARY KEY, name TEXT NOT NULL)"))
                sa_conn.execute(sa.text('CREATE TABLE "my parent" (id INTEGER PRIMARY KEY)'))
                sa_conn.execute(
                    sa.text(
                        'CREATE TABLE child_sa ('
                        'id INTEGER PRIMARY KEY, '
                        'g INTEGER REFERENCES d(g) ON UPDATE CASCADE ON DELETE SET NULL, '
                        'mp INTEGER REFERENCES "my parent"(id) ON DELETE CASCADE)'
                    )
                )
                sa_schemas = introspect_schemas_with_sqlalchemy(sa_conn, Dialect.SQLITE)
            self.assertEqual(
                sa_schemas["child_sa"].fk_cascade_edges,
                (("d", ("ON DELETE SET NULL", "ON UPDATE CASCADE")), ("my parent", ("ON DELETE CASCADE",))),
            )
            self.assertTrue(sa_schemas["child_sa"].has_foreign_keys)
        finally:
            eng.dispose()

    def test_sqlite_fk_cascade_join_live_exactness_direct_transitive_self_and_rollback(self) -> None:
        import sqlite3
        from matview.manager import MaterializedViewManager

        for rec_triggers in (0, 1):
            with self.subTest(recursive_triggers=rec_triggers):
                conn = sqlite3.connect(":memory:")
                try:
                    conn.execute("PRAGMA foreign_keys = ON;")
                    conn.execute(f"PRAGMA recursive_triggers = {rec_triggers};")
                    conn.executescript(
                        """
                        CREATE TABLE d (g INTEGER PRIMARY KEY, name TEXT NOT NULL);
                        CREATE TABLE t (
                            id INTEGER PRIMARY KEY,
                            g INTEGER DEFAULT 99 REFERENCES d(g) ON UPDATE CASCADE ON DELETE SET NULL,
                            v INTEGER NOT NULL
                        );
                        CREATE TABLE t_def (
                            id INTEGER PRIMARY KEY,
                            g INTEGER DEFAULT 99 REFERENCES d(g) ON UPDATE CASCADE ON DELETE SET DEFAULT,
                            v INTEGER NOT NULL
                        );
                        CREATE TABLE a (aid INTEGER PRIMARY KEY, label TEXT NOT NULL);
                        CREATE TABLE b (bid INTEGER PRIMARY KEY, aid INTEGER UNIQUE REFERENCES a(aid) ON DELETE CASCADE ON UPDATE CASCADE);
                        CREATE TABLE c (cid INTEGER PRIMARY KEY, aid_b INTEGER REFERENCES b(aid) ON DELETE CASCADE ON UPDATE CASCADE, v INTEGER NOT NULL);
                        CREATE TABLE nodes (
                            id INTEGER PRIMARY KEY,
                            pid INTEGER REFERENCES nodes(id) ON UPDATE CASCADE ON DELETE CASCADE,
                            name TEXT NOT NULL,
                            v INTEGER NOT NULL
                        );
                        INSERT INTO d VALUES (1, 'alpha'), (2, 'beta'), (3, 'gamma'), (99, 'fallback');
                        INSERT INTO t VALUES (10, 1, 5), (11, 1, 7), (12, 2, 11), (13, 3, 13);
                        INSERT INTO t_def VALUES (20, 3, 17), (21, 1, 19);
                        INSERT INTO a VALUES (1, 'a1'), (2, 'a2');
                        INSERT INTO b VALUES (10, 1), (20, 2);
                        INSERT INTO c VALUES (100, 1, 4), (101, 1, 6), (102, 2, 9);
                        INSERT INTO nodes VALUES (1, NULL, 'root', 10), (2, 1, 'child', 20), (3, 2, 'leaf', 30);
                        """
                    )
                    conn.commit()
                    mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=SQLITE_FLOAT_OPT_IN)
                    views = {
                        "v_j": "SELECT d.name, COUNT(*) AS c, SUM(t.v) AS s FROM t JOIN d ON t.g = d.g GROUP BY d.name",
                        "v_pj": "SELECT t.id, d.name, t.v FROM t JOIN d ON t.g = d.g",
                        "v_dist": "SELECT DISTINCT d.name, t.v FROM t JOIN d ON t.g = d.g",
                        "v_def": "SELECT d.name, COUNT(*) AS c, SUM(t_def.v) AS s FROM t_def JOIN d ON t_def.g = d.g GROUP BY d.name",
                        # 2-hop transitive ON UPDATE CASCADE + ON DELETE CASCADE (a -> b -> c) with b absent from view!
                        "v_trans": "SELECT a.label, COUNT(*) AS c, SUM(c.v) AS s FROM c JOIN a ON c.aid_b = a.aid GROUP BY a.label",
                        "v_self": "SELECT ch.id, pa.name AS pname, ch.v + pa.v AS total FROM nodes ch JOIN nodes pa ON ch.pid = pa.id",
                        "v_self_agg": "SELECT pa.name AS pname, COUNT(*) AS c, SUM(ch.v) AS s FROM nodes ch JOIN nodes pa ON ch.pid = pa.id GROUP BY pa.name",
                        "v_agg": "SELECT g, COUNT(*) AS c, SUM(v) AS s FROM t GROUP BY g",
                    }
                    plans = {}
                    for vn, q in views.items():
                        # SUM over non-STRICT columns: opt in (refused by default;
                        # asserted in test_sqlite_fk_cascade_targets_and_routing_contracts).
                        plans[vn] = mgr.register_view(f"CREATE VIEW {vn} AS {q};", accept_limitations=SQLITE_FLOAT_OPT_IN)
                    # MaterializedViewManager configures recursive_triggers = ON; restore
                    # and verify the setting under test so rec_triggers=0 is genuinely exercised.
                    conn.execute(f"PRAGMA recursive_triggers = {rec_triggers};")
                    self.assertEqual(conn.execute("PRAGMA recursive_triggers").fetchone()[0], rec_triggers)
                    # Tier 1 joins keep the algebraic delta (parent UPDATE/DELETE rebuild);
                    # join projections/DISTINCT are Tier 3 anyway and the Tier 2
                    # self-join falls back to a full refresh on every write.
                    for vn in ("v_agg", "v_j", "v_def", "v_trans"):
                        self.assertEqual(plans[vn].strategy, MaintenanceStrategy.ALGEBRAIC_DELTA, vn)
                    for vn in ("v_pj", "v_dist", "v_self", "v_self_agg"):
                        self.assertEqual(plans[vn].strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC, vn)

                    def _assert_all_exact(step: str) -> None:
                        for vn, q in views.items():
                            mv_rows = sorted(conn.execute(f"SELECT * FROM {vn}").fetchall(), key=lambda r: tuple((x is None, str(x)) for x in r))
                            lv_rows = sorted(conn.execute(q).fetchall(), key=lambda r: tuple((x is None, str(x)) for x in r))
                            self.assertEqual(mv_rows, lv_rows, f"{vn} diverged at {step}")

                    _assert_all_exact("initial")
                    for sql in (
                        "UPDATE d SET g = g + 100 WHERE g IN (1, 2)",
                        "DELETE FROM d WHERE g = 3",
                        "UPDATE a SET aid = 10 WHERE aid = 1",
                        "DELETE FROM a WHERE aid = 2",
                        "UPDATE nodes SET id = 11 WHERE id = 1",
                        "DELETE FROM nodes WHERE id = 11",
                    ):
                        # With recursive_triggers OFF the writer guard refuses every
                        # INSERT/UPDATE on a source table, including the child
                        # UPDATEs an FK action (ON UPDATE CASCADE, ON DELETE SET
                        # NULL/SET DEFAULT) performs; pure ON DELETE CASCADE
                        # chains stay allowed and exact.
                        refused = rec_triggers == 0 and (
                            sql.startswith("UPDATE") or sql == "DELETE FROM d WHERE g = 3"
                        )
                        if refused:
                            with self.assertRaisesRegex(sqlite3.IntegrityError, "configure_sqlite_connection"):
                                conn.execute(sql)
                        else:
                            conn.execute(sql)
                        _assert_all_exact(f"in-tx {sql}")
                        conn.commit()
                        _assert_all_exact(f"committed {sql}")

                    # Verify ROLLBACK restores exact state across cascading updates/deletes.
                    conn.execute("DELETE FROM d WHERE g = 101")
                    _assert_all_exact("before rollback")
                    conn.rollback()
                    _assert_all_exact("after rollback")
                    self.assertEqual(mgr.check_schema_drift(), {vn: "ok" for vn in views})
                finally:
                    conn.close()


    def test_sqlite_fk_cascade_hybrid_randomized_differential(self) -> None:
        """Seeded random DML over cascading FKs (parent key UPDATE, multi-row
        key UPDATE, DELETE with SET NULL and CASCADE, non-key UPDATE, INSERT,
        INSERT OR REPLACE and UPSERT of a parent; INSERT/UPDATE/DELETE of both
        children), committed or rolled back, with each Tier 1 join view
        compared with its original SELECT on the same database after every
        step and after every COMMIT/ROLLBACK (values and storage classes,
        multiset)."""
        import random

        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.executescript(
                """
                CREATE TABLE d (g INTEGER PRIMARY KEY, name TEXT NOT NULL, k INTEGER);
                CREATE TABLE t (
                    id INTEGER PRIMARY KEY,
                    g INTEGER REFERENCES d(g) ON UPDATE CASCADE ON DELETE SET NULL,
                    v INTEGER,
                    u INTEGER
                );
                CREATE TABLE e (
                    id INTEGER PRIMARY KEY,
                    g INTEGER REFERENCES d(g) ON UPDATE CASCADE ON DELETE CASCADE,
                    x INTEGER
                );
                """
            )
            conn.commit()
            mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
            views = {
                # Grouped by a parent column, by a child column, by both (with a
                # parent filter and MIN/MAX), and a 3-way join with two children.
                "rv_parent": "SELECT d.name, COUNT(*) AS c, SUM(t.v) AS s FROM t JOIN d ON t.g = d.g GROUP BY d.name",
                "rv_child": "SELECT t.u, COUNT(*) AS c, SUM(d.k) AS sk, SUM(t.v) AS sv FROM t JOIN d ON t.g = d.g GROUP BY t.u",
                "rv_mixed": (
                    "SELECT t.u, d.name, COUNT(*) AS c, MIN(t.v) AS mn, MAX(d.k) AS mx "
                    "FROM t JOIN d ON t.g = d.g WHERE d.k > 0 GROUP BY t.u, d.name"
                ),
                "rv_3way": (
                    "SELECT d.name, e.x, COUNT(*) AS c, SUM(t.v) AS s "
                    "FROM t JOIN d ON t.g = d.g JOIN e ON e.g = d.g GROUP BY d.name, e.x"
                ),
            }
            for vn, q in views.items():
                # SUM over non-STRICT columns: opt in (refused by default); the
                # opt-in adds one FLOAT_RELAXED_MAINTENANCE diagnostic to the
                # SUM views (rv_mixed reads only COUNT/MIN/MAX).
                plan = mgr.register_view(f"CREATE VIEW {vn} AS {q};", accept_limitations=SQLITE_FLOAT_OPT_IN)
                self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA, vn)
                self.assertEqual(
                    [
                        (d.code, d.to_dict()["details"].get("rebuild_tables"))
                        for d in plan.strategy_diagnostics
                    ],
                    [("SQLITE_FK_CASCADE_JOIN_FULL_REFRESH", ["d"])]
                    + ([("FLOAT_RELAXED_MAINTENANCE", None)] if "SUM(" in q else []),
                    vn,
                )
            # INSERT OR REPLACE deletes through the DELETE trigger only with
            # recursive_triggers ON, which the manager configures.
            self.assertEqual(conn.execute("PRAGMA recursive_triggers").fetchone()[0], 1)

            def _rows(sql: str) -> list:
                return sorted(
                    (tuple((type(v).__name__, v) for v in r) for r in conn.execute(sql).fetchall()), key=repr
                )

            def _assert_exact(where: str) -> None:
                for vn, q in views.items():
                    self.assertEqual(_rows(f"SELECT * FROM {vn}"), _rows(q), f"{vn} diverged {where}")

            names = ("n0", "n1", "n2")

            def _keys(rnd: random.Random) -> list:
                return [r[0] for r in conn.execute("SELECT g FROM d ORDER BY g")] or [1]

            def _ids(tbl: str) -> list:
                return [r[0] for r in conn.execute(f"SELECT id FROM {tbl} ORDER BY id")] or [0]

            def _maybe(rnd: random.Random, val: object) -> object:
                return None if rnd.random() < 0.15 else val

            ops = {
                "parent_key_update": lambda r: ("UPDATE d SET g = (SELECT MAX(g) + 1 FROM d) WHERE g = ?", (r.choice(_keys(r)),)),
                "parent_multi_key_update": lambda r: ("UPDATE d SET g = g + 100 WHERE g IN (?, ?)", (r.choice(_keys(r)), r.choice(_keys(r)))),
                "parent_delete": lambda r: ("DELETE FROM d WHERE g = ?", (r.choice(_keys(r)),)),
                "parent_nonkey_update": lambda r: ("UPDATE d SET name = ?, k = ? WHERE g = ?", (r.choice(names), _maybe(r, r.randint(0, 3)), r.choice(_keys(r)))),
                "parent_insert": lambda r: ("INSERT INTO d (g, name, k) VALUES ((SELECT COALESCE(MAX(g), 0) + 1 FROM d), ?, ?)", (r.choice(names), r.randint(0, 3))),
                "parent_replace": lambda r: ("INSERT OR REPLACE INTO d (g, name, k) VALUES (?, ?, ?)", (r.choice(_keys(r)), r.choice(names), r.randint(0, 3))),
                "parent_upsert": lambda r: ("INSERT INTO d (g, name, k) VALUES (?, ?, ?) ON CONFLICT (g) DO UPDATE SET g = excluded.g + 50, k = excluded.k", (r.choice(_keys(r)), r.choice(names), r.randint(0, 3))),
                "child_insert": lambda r: ("INSERT INTO t (g, v, u) VALUES (?, ?, ?)", (_maybe(r, r.choice(_keys(r))), _maybe(r, r.randint(-3, 9)), _maybe(r, r.randint(0, 2)))),
                "child_key_update": lambda r: ("UPDATE t SET g = ? WHERE id % 3 = ?", (_maybe(r, r.choice(_keys(r))), r.randint(0, 2))),
                "child_value_update": lambda r: ("UPDATE t SET v = ?, u = ? WHERE id = ?", (_maybe(r, r.randint(-3, 9)), r.randint(0, 2), r.choice(_ids("t")))),
                "child_delete": lambda r: ("DELETE FROM t WHERE g = ?", (r.choice(_keys(r)),)),
                "child2_insert": lambda r: ("INSERT INTO e (g, x) VALUES (?, ?)", (_maybe(r, r.choice(_keys(r))), r.randint(0, 2))),
                "child2_update": lambda r: ("UPDATE e SET g = ?, x = ? WHERE id = ?", (r.choice(_keys(r)), r.randint(0, 2), r.choice(_ids("e")))),
                "child2_delete": lambda r: ("DELETE FROM e WHERE id = ?", (r.choice(_ids("e")),)),
            }
            applied = {name: 0 for name in ops}
            rollbacks = 0
            for seed in range(6):
                rnd = random.Random(seed)
                conn.execute("DELETE FROM e")
                conn.execute("DELETE FROM t")
                conn.execute("DELETE FROM d")
                conn.executemany("INSERT INTO d VALUES (?, ?, ?)", [(i, rnd.choice(names), rnd.randint(0, 3)) for i in range(1, 6)])
                conn.executemany("INSERT INTO t (g, v, u) VALUES (?, ?, ?)", [(_maybe(rnd, rnd.randint(1, 5)), _maybe(rnd, rnd.randint(-3, 9)), rnd.randint(0, 2)) for _ in range(20)])
                conn.executemany("INSERT INTO e (g, x) VALUES (?, ?)", [(rnd.randint(1, 5), rnd.randint(0, 2)) for _ in range(12)])
                conn.commit()
                _assert_exact(f"seed={seed} after reset")
                for step in range(30):
                    op = rnd.choice(sorted(ops))
                    sql, params = ops[op](rnd)
                    where = f"seed={seed} step={step} {op} {sql} {params}"
                    try:
                        cur = conn.execute(sql, params)
                    except sqlite3.IntegrityError:
                        pass  # statement rolled back by SQLite
                    else:
                        if cur.rowcount:
                            applied[op] += 1
                    _assert_exact(where)
                    if rnd.random() < 0.2:
                        conn.rollback()
                        rollbacks += 1
                        _assert_exact(f"after ROLLBACK of {where}")
                    else:
                        conn.commit()
                # A rolled-back transaction of several cascading statements.
                k_first, k_last = _keys(rnd)[0], _keys(rnd)[-1]
                conn.execute("INSERT INTO t (g, v, u) VALUES (?, 4, 1)", (k_first,))
                conn.execute("UPDATE d SET g = g + 1000 WHERE g = ?", (k_first,))
                conn.execute("DELETE FROM d WHERE g = ?", (k_last,))
                _assert_exact(f"seed={seed} in multi-statement transaction")
                conn.rollback()
                _assert_exact(f"seed={seed} after multi-statement ROLLBACK")
            # Every DML kind changed rows at least once (no vacuous coverage).
            self.assertEqual([op for op, n in applied.items() if n == 0], [])
            self.assertGreater(rollbacks, 0)
        finally:
            conn.close()

    def test_sqlite_fk_cascade_event_aware_rebuild_randomized_differential(self) -> None:
        """Per-event rebuilds: ON DELETE-only edges rebuild only on the parent's
        DELETE, ON UPDATE-only edges only on its UPDATE, a transitive path whose
        ON DELETE SET NULL hop turns a parent DELETE into an intermediate UPDATE
        that cascades on (ON UPDATE CASCADE) rebuilds on both, and a path that
        cannot reach the other source (ON DELETE CASCADE then ON UPDATE-only)
        stays plain Tier 1. Routing is checked on the installed triggers, and
        seeded random DML (FK violations included, committed or rolled back)
        is compared with the original SELECT after every step."""
        import random

        ddl = """
            CREATE TABLE pd (id INTEGER PRIMARY KEY, name TEXT NOT NULL, k INTEGER);
            CREATE TABLE pu (id INTEGER PRIMARY KEY, name TEXT NOT NULL, k INTEGER);
            CREATE TABLE p (id INTEGER PRIMARY KEY, name TEXT NOT NULL, k INTEGER);
            CREATE TABLE c_del (id INTEGER PRIMARY KEY, pid INTEGER REFERENCES pd(id) ON DELETE CASCADE, v INTEGER);
            CREATE TABLE c_sn (id INTEGER PRIMARY KEY, pid INTEGER REFERENCES pd(id) ON DELETE SET NULL, v INTEGER);
            CREATE TABLE m2 (id INTEGER PRIMARY KEY, pid INTEGER REFERENCES pd(id) ON DELETE CASCADE);
            CREATE TABLE leaf2 (id INTEGER PRIMARY KEY, pid INTEGER REFERENCES m2(id) ON UPDATE CASCADE, v INTEGER);
            CREATE TABLE c_upd (id INTEGER PRIMARY KEY, pid INTEGER REFERENCES pu(id) ON UPDATE CASCADE, v INTEGER);
            CREATE TABLE m (id INTEGER PRIMARY KEY, pid INTEGER UNIQUE REFERENCES p(id) ON DELETE SET NULL ON UPDATE CASCADE);
            CREATE TABLE leaf (id INTEGER PRIMARY KEY, pid INTEGER REFERENCES m(pid) ON UPDATE CASCADE, v INTEGER);
        """
        views = {
            "ev_del": ("SELECT pd.name, COUNT(*) AS c, SUM(c_del.v) AS s FROM c_del JOIN pd ON c_del.pid = pd.id GROUP BY pd.name", {"pd": ["DELETE"]}),
            "ev_sn": ("SELECT pd.name, COUNT(*) AS c, SUM(c_sn.v) AS s FROM c_sn JOIN pd ON c_sn.pid = pd.id GROUP BY pd.name", {"pd": ["DELETE"]}),
            "ev_nopath": ("SELECT pd.name, COUNT(*) AS c, SUM(leaf2.v) AS s FROM leaf2 JOIN pd ON leaf2.pid = pd.id GROUP BY pd.name", None),
            "ev_upd": ("SELECT pu.name, SUM(c_upd.v) AS s FROM c_upd JOIN pu ON c_upd.pid = pu.id GROUP BY pu.name", {"pu": ["UPDATE"]}),
            "ev_mixed": ("SELECT p.name, COUNT(*) AS c, SUM(leaf.v) AS s FROM leaf JOIN p ON leaf.pid = p.id GROUP BY p.name", {"p": ["UPDATE", "DELETE"]}),
            "ev_3way": (
                "SELECT p.name, COUNT(*) AS c, SUM(leaf.v) AS s FROM leaf JOIN m ON leaf.pid = m.pid JOIN p ON m.pid = p.id GROUP BY p.name",
                {"p": ["UPDATE", "DELETE"], "m": ["UPDATE"]},
            ),
        }
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.executescript(ddl)
            conn.commit()
            mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
            # Every view sums a non-STRICT column: opt in (refused by default).
            plans = {
                vn: mgr.register_view(f"CREATE VIEW {vn} AS {q};", accept_limitations=SQLITE_FLOAT_OPT_IN)
                for vn, (q, _events) in views.items()
            }
            conn.commit()

            def _rows(sql: str) -> list:
                return sorted(
                    (tuple((type(v).__name__, v) for v in r) for r in conn.execute(sql).fetchall()), key=repr
                )

            def _assert_exact(where: str) -> None:
                for vn, (q, _events) in views.items():
                    self.assertEqual(_rows(f"SELECT * FROM {vn}"), _rows(q), f"{vn} diverged {where}")

            def _ids(tbl: str, col: str = "id") -> list:
                return [r[0] for r in conn.execute(f"SELECT {col} FROM {tbl} WHERE {col} IS NOT NULL ORDER BY 1")] or [0]

            names = ("n0", "n1", "n2")
            ops: Dict[str, Any] = {}
            for par in ("pd", "pu", "p"):
                ops[f"{par}_key_update"] = lambda r, par=par: (f"UPDATE {par} SET id = (SELECT MAX(id) + 1 FROM {par}) WHERE id = ?", (r.choice(_ids(par)[-4:]),))
                ops[f"{par}_delete"] = lambda r, par=par: (f"DELETE FROM {par} WHERE id = ?", (r.choice(_ids(par)),))
                ops[f"{par}_nonkey_update"] = lambda r, par=par: (f"UPDATE {par} SET name = ?, k = ? WHERE id = ?", (r.choice(names), r.randint(0, 3), r.choice(_ids(par))))
                ops[f"{par}_insert"] = lambda r, par=par: (f"INSERT INTO {par} (id, name, k) VALUES ((SELECT COALESCE(MAX(id), 0) + 1 FROM {par}), ?, ?)", (r.choice(names), r.randint(0, 3)))
            for child, par, pcol in (("c_del", "pd", "id"), ("c_sn", "pd", "id"), ("m2", "pd", "id"), ("leaf2", "m2", "id"), ("c_upd", "pu", "id"), ("m", "p", "id"), ("leaf", "m", "pid")):
                has_v = child not in ("m", "m2")
                ops[f"{child}_insert"] = (
                    lambda r, child=child, par=par, pcol=pcol, has_v=has_v: (
                        f"INSERT INTO {child} (pid{', v' if has_v else ''}) VALUES (?{', ?' if has_v else ''})",
                        (None if r.random() < 0.2 else r.choice(_ids(par, pcol)),) + ((r.randint(-3, 9),) if has_v else ()),
                    )
                )
                ops[f"{child}_fk_update"] = lambda r, child=child, par=par, pcol=pcol: (f"UPDATE {child} SET pid = ? WHERE id = ?", (None if r.random() < 0.3 else r.choice(_ids(par, pcol)), r.choice(_ids(child))))
                ops[f"{child}_delete"] = lambda r, child=child: (f"DELETE FROM {child} WHERE id = ?", (r.choice(_ids(child)),))
            applied = {name: 0 for name in ops}
            rollbacks = 0
            for seed in range(6):
                rnd = random.Random(seed)
                for tbl in ("leaf", "m", "c_upd", "leaf2", "m2", "c_sn", "c_del", "p", "pu", "pd"):
                    conn.execute(f"DELETE FROM {tbl}")
                for par in ("pd", "pu", "p"):
                    conn.executemany(f"INSERT INTO {par} VALUES (?, ?, ?)", [(i, rnd.choice(names), rnd.randint(0, 3)) for i in range(1, 9)])
                for child, par in (("c_del", 6), ("c_sn", 6), ("c_upd", 6), ("leaf", 0)):
                    if par:
                        conn.executemany(f"INSERT INTO {child} (pid, v) VALUES (?, ?)", [(rnd.choice([None, 1, 2, 3, 4, 5, 6]), rnd.randint(-3, 9)) for _ in range(8)])
                conn.executemany("INSERT INTO m (pid) VALUES (?)", [(i,) for i in rnd.sample(range(1, 7), 4)])
                conn.executemany("INSERT INTO leaf (pid, v) VALUES (?, ?)", [(rnd.choice(_ids("m", "pid") + [None]), rnd.randint(-3, 9)) for _ in range(8)])
                conn.executemany("INSERT INTO m2 (pid) VALUES (?)", [(rnd.randint(1, 6),) for _ in range(3)])
                conn.executemany("INSERT INTO leaf2 (pid, v) VALUES (?, ?)", [(rnd.choice(_ids("m2") + [None]), rnd.randint(-3, 9)) for _ in range(3)])
                conn.commit()
                _assert_exact(f"seed={seed} after reset")
                for step in range(60):
                    op = rnd.choice(sorted(ops))
                    sql, params = ops[op](rnd)
                    where = f"seed={seed} step={step} {op} {sql} {params}"
                    try:
                        cur = conn.execute(sql, params)
                    except sqlite3.IntegrityError:
                        pass  # FK/UNIQUE violation: statement rolled back by SQLite
                    else:
                        if cur.rowcount:
                            applied[op] += 1
                    _assert_exact(where)
                    if rnd.random() < 0.15:
                        conn.rollback()
                        rollbacks += 1
                        _assert_exact(f"after ROLLBACK of {where}")
                    else:
                        conn.commit()
            # Every DML kind changed rows at least once (no vacuous coverage).
            self.assertEqual([op for op, n in applied.items() if n == 0], [])
            self.assertGreater(rollbacks, 0)
            # Routing (checked last, so that a routing fault is first caught
            # by the differential comparison above).
            for vn, (q, events) in views.items():
                plan = plans[vn]
                self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA, vn)
                # Every view sums a column: the float opt-in adds its announcement
                # after the routing diagnostic (present only when events is not None).
                self.assertEqual(
                    [(d.code, d.to_dict()["details"].get("rebuild_events")) for d in plan.strategy_diagnostics],
                    ([("SQLITE_FK_CASCADE_JOIN_FULL_REFRESH", events)] if events is not None else [])
                    + [("FLOAT_RELAXED_MAINTENANCE", None)],
                    vn,
                )
                self.assertEqual(
                    _sqlite_rebuilding_triggers(ddl, plan),
                    {(t, ev) for t, evs in (events or {}).items() for ev in evs},
                    vn,
                )
        finally:
            conn.close()

    def test_sqlite_fk_cascade_intermediate_table_edge_change_is_drift(self) -> None:
        """Adding a cascading FK on a table outside the view that completes a
        cascade path between two join sources (p -> x -> c) changes the plan;
        check_schema_drift() must report it, and repair_view() restores
        exactness. An unrelated cascading FK elsewhere is not drift."""
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.executescript(
                """
                CREATE TABLE p (id INTEGER PRIMARY KEY, name TEXT);
                CREATE TABLE x (pid INTEGER UNIQUE);
                CREATE TABLE c (id INTEGER PRIMARY KEY, pid INTEGER REFERENCES x(pid) ON UPDATE CASCADE ON DELETE CASCADE, v INTEGER);
                CREATE TABLE q (id INTEGER PRIMARY KEY);
                INSERT INTO p VALUES (1, 'a'), (2, 'b');
                INSERT INTO x VALUES (1), (2);
                INSERT INTO c VALUES (1, 1, 5), (2, 1, 6), (3, 2, 7);
                """
            )
            conn.commit()
            mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
            q = "SELECT p.name, COUNT(*) AS n, SUM(c.v) AS s FROM c JOIN p ON c.pid = p.id GROUP BY p.name"
            # SUM over a non-STRICT column: opt in (refused by default); no
            # cascade diagnostic yet, only the opt-in's relaxed one.
            plan = mgr.register_view(f"CREATE VIEW v3 AS {q};", accept_limitations=SQLITE_FLOAT_OPT_IN)
            self.assertEqual([d.code for d in plan.strategy_diagnostics], ["FLOAT_RELAXED_MAINTENANCE"])

            def _assert_exact(where: str) -> None:
                self.assertEqual(sorted(conn.execute("SELECT * FROM v3")), sorted(conn.execute(q)), where)

            # Unrelated cascading FK (not reachable from p or c): no drift.
            conn.execute("CREATE TABLE z (id INTEGER PRIMARY KEY, qid INTEGER REFERENCES q(id) ON DELETE CASCADE)")
            conn.commit()
            self.assertEqual(mgr.check_schema_drift(), {"v3": "ok"})
            # 12-step rebuild of x with a cascading FK to p: p -> x -> c.
            conn.execute("PRAGMA foreign_keys = OFF;")
            conn.executescript(
                """
                CREATE TABLE x_new (pid INTEGER UNIQUE REFERENCES p(id) ON UPDATE CASCADE ON DELETE CASCADE);
                INSERT INTO x_new SELECT pid FROM x;
                DROP TABLE x;
                ALTER TABLE x_new RENAME TO x;
                """
            )
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.commit()
            self.assertEqual(mgr.check_schema_drift(), {"v3": "drifted"})
            self.assertEqual(mgr.repair_view("v3"), {"v3": "rebuilt"})
            self.assertEqual(mgr.check_schema_drift(), {"v3": "ok"})
            _assert_exact("after repair")
            for sql in ("UPDATE p SET id = 3 WHERE id = 1", "DELETE FROM p WHERE id = 2", "INSERT INTO p VALUES (2, 'b')", "INSERT INTO x VALUES (2)", "INSERT INTO c VALUES (4, 2, 1)", "DELETE FROM p WHERE id = 3"):
                conn.execute(sql)
                conn.commit()
                _assert_exact(sql)
        finally:
            conn.close()

    def test_sqlite_constraint_clause_stripping_is_token_based(self) -> None:
        """The sqlglot fallback for SQLite DDL drops only real [NOT] DEFERRABLE
        [INITIALLY ...] and ON CONFLICT <resolution> clauses: a quoted column
        name or string literal spelling those words is kept, and ON CONFLICT
        REPLACE is detected only as a clause."""
        ddl = (
            "CREATE TABLE d (g INTEGER PRIMARY KEY, name TEXT);\n"
            'CREATE TABLE t (id INTEGER PRIMARY KEY ON CONFLICT REPLACE, "not deferrable x" INTEGER, "deferrable" INTEGER, '
            "g INTEGER REFERENCES d(g) ON DELETE CASCADE NOT DEFERRABLE);\n"
            "CREATE TABLE lit (id INTEGER PRIMARY KEY, note TEXT CHECK (note <> 'on conflict replace'), "
            "\"on conflict replace\" INTEGER, \"deferrable\" INTEGER, g INTEGER REFERENCES d(g) DEFERRABLE INITIALLY DEFERRED);\n"
        )
        schemas = parse_table_schema(ddl, dialect=Dialect.SQLITE)
        self.assertEqual(list(schemas["t"].columns), ["id", "not deferrable x", "deferrable", "g"])
        self.assertTrue(schemas["t"].has_on_conflict_replace)
        self.assertEqual(schemas["t"].fk_cascade_edges, (("d", ("ON DELETE CASCADE",)),))
        self.assertEqual(list(schemas["lit"].columns), ["id", "note", "on conflict replace", "deferrable", "g"])
        self.assertFalse(schemas["lit"].has_on_conflict_replace)

        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(ddl)
            conn.executescript("INSERT INTO d VALUES (1, 'a'); INSERT INTO t VALUES (1, 4, 0, 1), (2, 5, 0, 1), (3, NULL, 0, NULL);")
            conn.commit()
            mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
            q = 'SELECT t.g, SUM(t."not deferrable x") AS s FROM t GROUP BY t.g'
            # SUM over a non-STRICT column: opt in (refused by default).
            mgr.register_view(f"CREATE VIEW v1 AS {q};", accept_limitations=SQLITE_FLOAT_OPT_IN)
            mgr.register_view(f"CREATE VIEW v1x AS {q};", schema_sql=ddl, accept_limitations=SQLITE_FLOAT_OPT_IN)
            conn.execute("INSERT INTO t VALUES (1, 9, 0, 1)")  # ON CONFLICT REPLACE
            for vn in ("v1", "v1x"):
                self.assertEqual(sorted(conn.execute(f"SELECT * FROM {vn}"), key=repr), sorted(conn.execute(q), key=repr), vn)
        finally:
            conn.close()


class TestSqliteJoinGroupKeys(unittest.TestCase):
    """Regressions for multi-table join group keys with identical column names
    across joined tables (`_group_col_alias` qualifier awareness) and SQLite
    case-insensitive / RTRIM join & single-table group-key spelling refresh
    (including explicit `COLLATE NOCASE`/`COLLATE RTRIM` expressions)."""

    CASES = {
        "same_name_keys": (
            "CREATE TABLE gp (id INTEGER PRIMARY KEY, name TEXT);"
            "CREATE TABLE pm (id INTEGER PRIMARY KEY, name TEXT);"
            "CREATE TABLE ch (id INTEGER PRIMARY KEY, pid INTEGER, gid INTEGER, v INTEGER);"
            "INSERT INTO gp VALUES (1, 'x'); INSERT INTO pm VALUES (1, 'y'); INSERT INTO ch VALUES (1, 1, 1, 4);",
            "SELECT gp.name, pm.name AS pn, SUM(ch.v) AS s FROM ch JOIN pm ON ch.pid = pm.id "
            "JOIN gp ON ch.gid = gp.id GROUP BY gp.name, pm.name",
            "UPDATE ch SET v = 8 WHERE id = 1",
        ),
        "nocase_spelling": (
            "CREATE TABLE d (g INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE);"
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER);"
            "INSERT INTO d VALUES (1, 'N0'), (4, 'N0'); INSERT INTO t VALUES (7, 1, 3), (9, 4, 0);",
            "SELECT d.name, COUNT(*) AS c FROM t JOIN d ON t.g = d.g GROUP BY d.name",
            "UPDATE d SET name = 'n0' WHERE g = 1",
        ),
    }

    def _run(self, case: str, apply_dml: bool) -> None:
        ddl, q, dml = self.CASES[case]
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(ddl)
            conn.commit()
            mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
            # SUM over a non-STRICT column is refused by default (asserted in
            # test_preconditions_tier1_and_exact_after_population): opt in, so
            # that the expected failures are the known divergences, not a refusal.
            plan = mgr.register_view(f"CREATE VIEW v AS {q};", accept_limitations=SQLITE_FLOAT_OPT_IN)
            if not apply_dml:
                self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA, case)
                self.assertEqual(sorted(conn.execute("SELECT * FROM v")), sorted(conn.execute(q)), case)
                return
            conn.execute(dml)
            conn.commit()
            self.assertEqual(sorted(conn.execute("SELECT * FROM v")), sorted(conn.execute(q)), dml)
        finally:
            conn.close()

    def test_preconditions_tier1_and_exact_after_population(self) -> None:
        for case in self.CASES:
            self._run(case, apply_dml=False)
        ddl, q, _dml = self.CASES["same_name_keys"]
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(ddl)
            with self.assertRaises(DiagnosedRefusal) as ctx:
                MaterializedViewManager(conn, dialect=Dialect.SQLITE).register_view(f"CREATE VIEW v AS {q};")
            self.assertEqual(ctx.exception.diagnostic.code, "FLOAT_PLAN_DEPENDENT_REFUSED")
        finally:
            conn.close()

    def test_join_group_keys_with_same_column_name_on_two_tables(self) -> None:
        # Original 3-table repro (nullable keys) + additional DML transitions.
        self._run("same_name_keys", apply_dml=True)

        # Expanded multi-table same-name group-key differential suite:
        # 1) NOT NULL same-name keys (composite native PK: name, pn)
        # 2) Quoted vs unquoted qualifier/column mismatch (gp."name" vs gp.name)
        # 3) Unprojected second same-name key (SELECT gp.name ... GROUP BY gp.name, pm.name)
        # 4) Swapped table aliases with asymmetric nullability (FROM ch JOIN gp AS pm ... JOIN pm AS gp)
        # 5) Quoted table/alias containing literal dots ("t.1".name, "p.m".name)
        # 6) Parenthesized group key ((gp.name), pm.name)
        # 7) Self-join same-name keys (a.name AS an, b.name AS bn)
        shapes = [
            (
                "not_null_same_name",
                "CREATE TABLE gp (id INTEGER PRIMARY KEY, name TEXT NOT NULL);"
                "CREATE TABLE pm (id INTEGER PRIMARY KEY, name TEXT NOT NULL);"
                "CREATE TABLE ch (id INTEGER PRIMARY KEY, pid INTEGER NOT NULL, gid INTEGER NOT NULL, v INTEGER);"
                "INSERT INTO gp VALUES (1, 'x'), (2, 'x2');"
                "INSERT INTO pm VALUES (1, 'y'), (2, 'y2');"
                "INSERT INTO ch VALUES (1, 1, 1, 4), (2, 2, 1, 10);",
                "SELECT gp.name, pm.name AS pn, SUM(ch.v) AS s, COUNT(*) AS c "
                "FROM ch JOIN pm ON ch.pid = pm.id JOIN gp ON ch.gid = gp.id GROUP BY gp.name, pm.name",
                [
                    "UPDATE ch SET v = 8 WHERE id = 1",
                    "UPDATE pm SET name = 'y_new' WHERE id = 1",
                    "UPDATE gp SET name = 'x_new' WHERE id = 1",
                    "INSERT INTO ch VALUES (3, 1, 1, 7)",
                    "DELETE FROM ch WHERE id = 2",
                    "DELETE FROM ch WHERE id = 1",
                ],
                True,
            ),
            (
                "quoted_vs_unquoted",
                "CREATE TABLE gp (id INTEGER PRIMARY KEY, name TEXT);"
                "CREATE TABLE pm (id INTEGER PRIMARY KEY, name TEXT);"
                "CREATE TABLE ch (id INTEGER PRIMARY KEY, pid INTEGER, gid INTEGER, v INTEGER);"
                "INSERT INTO gp VALUES (1, 'a'), (2, NULL);"
                "INSERT INTO pm VALUES (1, 'b'), (2, NULL);"
                "INSERT INTO ch VALUES (1, 1, 1, 5), (2, 2, 2, 9);",
                'SELECT gp."name", pm."name" AS pn, SUM(ch.v) AS s '
                "FROM ch JOIN pm ON ch.pid = pm.id JOIN gp ON ch.gid = gp.id GROUP BY gp.name, pm.name",
                [
                    "UPDATE ch SET v = 12 WHERE id = 1",
                    "UPDATE pm SET name = 'b2' WHERE id = 1",
                    "UPDATE gp SET name = 'a2' WHERE id = 2",
                    "DELETE FROM ch WHERE id = 1",
                ],
                True,
            ),
            (
                "unprojected_second_same_name",
                "CREATE TABLE gp (id INTEGER PRIMARY KEY, name TEXT NOT NULL);"
                "CREATE TABLE pm (id INTEGER PRIMARY KEY, name TEXT NOT NULL);"
                "CREATE TABLE ch (id INTEGER PRIMARY KEY, pid INTEGER NOT NULL, gid INTEGER NOT NULL, v INTEGER);"
                "INSERT INTO gp VALUES (1, 'x');"
                "INSERT INTO pm VALUES (1, 'y1'), (2, 'y2');"
                "INSERT INTO ch VALUES (1, 1, 1, 4), (2, 2, 1, 6);",
                "SELECT gp.name, SUM(ch.v) AS s "
                "FROM ch JOIN pm ON ch.pid = pm.id JOIN gp ON ch.gid = gp.id GROUP BY gp.name, pm.name",
                [
                    "UPDATE ch SET v = 9 WHERE id = 1",
                    "INSERT INTO ch VALUES (3, 2, 1, 11)",
                    "DELETE FROM ch WHERE id = 1",
                ],
                True,
            ),
            (
                "swapped_aliases_asymmetric_nullability",
                "CREATE TABLE gp (id INTEGER PRIMARY KEY, name TEXT NOT NULL);"
                "CREATE TABLE pm (id INTEGER PRIMARY KEY, name TEXT);"
                "CREATE TABLE ch (id INTEGER PRIMARY KEY, pid INTEGER NOT NULL, gid INTEGER NOT NULL, v INTEGER);"
                "INSERT INTO gp VALUES (1, 'g1'); INSERT INTO pm VALUES (1, NULL); INSERT INTO ch VALUES (1, 1, 1, 3);",
                "SELECT pm.name AS g_out, gp.name AS p_out, SUM(ch.v) AS s "
                "FROM ch JOIN gp AS pm ON ch.gid = pm.id JOIN pm AS gp ON ch.pid = gp.id "
                "GROUP BY pm.name, gp.name",
                [
                    "UPDATE ch SET v = 15 WHERE id = 1",
                    "UPDATE gp SET name = 'g2' WHERE id = 1",
                    "UPDATE pm SET name = 'p2' WHERE id = 1",
                    "UPDATE pm SET name = NULL WHERE id = 1",
                ],
                True,
            ),
            (
                "quoted_dot_table_and_alias",
                'CREATE TABLE "t.1" (id INTEGER PRIMARY KEY, name TEXT NOT NULL);'
                "CREATE TABLE pm (id INTEGER PRIMARY KEY, name TEXT NOT NULL);"
                "CREATE TABLE ch (id INTEGER PRIMARY KEY, pid INTEGER NOT NULL, gid INTEGER NOT NULL, v INTEGER);"
                'INSERT INTO "t.1" VALUES (1, \'d1\'); INSERT INTO pm VALUES (1, \'d2\'); INSERT INTO ch VALUES (1, 1, 1, 4);',
                'SELECT "t.1".name, "p.m".name AS pn, SUM(ch.v) AS s '
                'FROM ch JOIN pm AS "p.m" ON ch.pid = "p.m".id JOIN "t.1" ON ch.gid = "t.1".id '
                'GROUP BY "t.1".name, "p.m".name',
                [
                    "UPDATE ch SET v = 14 WHERE id = 1",
                    'UPDATE "t.1" SET name = \'d1b\' WHERE id = 1',
                    "UPDATE pm SET name = 'd2b' WHERE id = 1",
                ],
                True,
            ),
            (
                "parenthesized_group_key",
                "CREATE TABLE gp (id INTEGER PRIMARY KEY, name TEXT NOT NULL);"
                "CREATE TABLE pm (id INTEGER PRIMARY KEY, name TEXT NOT NULL);"
                "CREATE TABLE ch (id INTEGER PRIMARY KEY, pid INTEGER NOT NULL, gid INTEGER NOT NULL, v INTEGER);"
                "INSERT INTO gp VALUES (1, 'p1'); INSERT INTO pm VALUES (1, 'p2'); INSERT INTO ch VALUES (1, 1, 1, 2);",
                "SELECT (gp.name) AS gn, pm.name AS pn, SUM(ch.v) AS s "
                "FROM ch JOIN pm ON ch.pid = pm.id JOIN gp ON ch.gid = gp.id "
                "GROUP BY (gp.name), pm.name",
                [
                    "UPDATE ch SET v = 10 WHERE id = 1",
                    "UPDATE gp SET name = 'p1b' WHERE id = 1",
                    "UPDATE pm SET name = 'p2b' WHERE id = 1",
                ],
                True,
            ),
            (
                "self_join_same_name",
                "CREATE TABLE node (id INTEGER PRIMARY KEY, pid INTEGER, name TEXT NOT NULL, v INTEGER);"
                "INSERT INTO node VALUES (1, 1, 'root', 2), (2, 1, 'leaf', 5);",
                "SELECT a.name AS an, b.name AS bn, SUM(a.v) AS s "
                "FROM node a JOIN node b ON a.pid = b.id GROUP BY a.name, b.name",
                [
                    "UPDATE node SET v = 11 WHERE id = 2",
                    "UPDATE node SET name = 'root2' WHERE id = 1",
                    "DELETE FROM node WHERE id = 2",
                ],
                False,
            ),
        ]
        for label, ddl, q, dmls, require_tier1 in shapes:
            with self.subTest(shape=label):
                conn = sqlite3.connect(":memory:")
                try:
                    conn.executescript(ddl)
                    conn.commit()
                    mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=SQLITE_FLOAT_OPT_IN)
                    plan = mgr.register_view(f"CREATE VIEW v AS {q};")
                    if require_tier1:
                        self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA, label)
                    sort_key = lambda row: tuple((x is None, str(x)) for x in row)
                    self.assertEqual(
                        sorted(conn.execute("SELECT * FROM v"), key=sort_key),
                        sorted(conn.execute(q), key=sort_key),
                        (label, "initial"),
                    )
                    for dml in dmls:
                        conn.execute(dml)
                        conn.commit()
                        self.assertEqual(
                            sorted(conn.execute("SELECT * FROM v"), key=sort_key),
                            sorted(conn.execute(q), key=sort_key),
                            (label, dml),
                        )
                finally:
                    conn.close()

        # Cross-dialect offline codegen check: PostgreSQL and MySQL also preserve distinct
        # group-key aliases (`name` vs `pn`) in Tier 1 join backing tables and triggers,
        # including 3-part schema-qualified references (`public.gp.name`).
        for dial in (Dialect.POSTGRES, Dialect.MYSQL):
            with self.subTest(dialect=dial.value):
                schema_ddl = (
                    "CREATE TABLE gp (id INT PRIMARY KEY, name VARCHAR(32) NOT NULL);"
                    "CREATE TABLE pm (id INT PRIMARY KEY, name VARCHAR(32) NOT NULL);"
                    "CREATE TABLE ch (id INT PRIMARY KEY, pid INT NOT NULL, gid INT NOT NULL, v INT);"
                )
                view_sql = (
                    "CREATE VIEW v_sn AS SELECT gp.name, pm.name AS pn, SUM(ch.v) AS s "
                    "FROM ch JOIN pm ON ch.pid = pm.id JOIN gp ON ch.gid = gp.id GROUP BY gp.name, pm.name;"
                )
                plan = generate_materialized_view(
                    schema_ddl, view_sql, dialect=dial, ignore_limitations=True
                )
                self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
                self.assertIn("PRIMARY KEY (name, pn)", plan.backing_table_ddl)
                trig_sql = "\n".join(plan.trigger_ddls)
                self.assertIn("pn", trig_sql)
                self.assertNotIn("PRIMARY KEY (name, name)", plan.backing_table_ddl)
        for dial, sch_prefix in ((Dialect.POSTGRES, "public"), (Dialect.SQLITE, '"main"')):
            with self.subTest(dialect=dial.value, kind="three_part_schema_qualified"):
                plan_3p = generate_materialized_view(
                    "CREATE TABLE gp (id INT PRIMARY KEY, name VARCHAR(32) NOT NULL);"
                    "CREATE TABLE pm (id INT PRIMARY KEY, name VARCHAR(32) NOT NULL);"
                    "CREATE TABLE ch (id INT PRIMARY KEY, pid INT NOT NULL, gid INT NOT NULL, v INT);",
                    f"CREATE VIEW v_sn3 AS SELECT {sch_prefix}.gp.name, {sch_prefix}.pm.name AS pn, SUM(ch.v) AS s "
                    f"FROM ch JOIN {sch_prefix}.pm ON ch.pid = {sch_prefix}.pm.id "
                    f"JOIN {sch_prefix}.gp ON ch.gid = {sch_prefix}.gp.id "
                    f"GROUP BY {sch_prefix}.gp.name, {sch_prefix}.pm.name;",
                    dialect=dial,
                    ignore_limitations=True,
                    accept_limitations=SQLITE_FLOAT_OPT_IN if dial == Dialect.SQLITE else (),
                )
                self.assertEqual(plan_3p.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
                self.assertIn("PRIMARY KEY (name, pn)", plan_3p.backing_table_ddl)

    def test_join_nocase_group_key_spelling_follows_parent_update(self) -> None:
        # 1. Original 2-row NOCASE join scenario:
        #    - After updating g=1 ('N0' -> 'n0') while joined g=4 still has 'N0',
        #      folded group key + count match live AND the displayed spelling is a
        #      current joined member spelling ({'N0', 'n0'}).
        #    - Once g=4 is also updated to 'n0' (or t.id=9 is deleted so no joined
        #      member still has 'N0'), the MV refreshes immediately to 'n0'.
        ddl, q, dml = self.CASES["nocase_spelling"]
        for exhaust_dml, exp_cnt in (
            ("UPDATE d SET name = 'n0' WHERE g = 4", 2),
            ("DELETE FROM t WHERE id = 9", 1),
        ):
            with self.subTest(exhaust=exhaust_dml):
                conn = sqlite3.connect(":memory:")
                try:
                    conn.executescript(ddl)
                    conn.commit()
                    mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=SQLITE_FLOAT_OPT_IN)
                    plan = mgr.register_view(f"CREATE VIEW v AS {q};")
                    self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
                    conn.execute(dml)
                    conn.commit()
                    mv_mid = conn.execute("SELECT * FROM v").fetchall()
                    live_mid = conn.execute(q).fetchall()
                    self.assertEqual([(r[0].lower(), r[1]) for r in mv_mid], [(r[0].lower(), r[1]) for r in live_mid])
                    members = {
                        r[0] for r in conn.execute("SELECT d.name FROM t JOIN d ON t.g = d.g")
                    }
                    self.assertIn(mv_mid[0][0], members)
                    conn.execute(exhaust_dml)
                    conn.commit()
                    self.assertEqual(conn.execute("SELECT * FROM v").fetchall(), [("n0", exp_cnt)])
                    self.assertEqual(conn.execute("SELECT * FROM v").fetchall(), conn.execute(q).fetchall())
                finally:
                    conn.close()

        # 2. Explicit `COLLATE NOCASE` / `COLLATE RTRIM` expressions in BOTH join
        #    and single-table views: SQLite's left-operand explicit COLLATE precedence
        #    must NOT defeat the BINARY member-existence check, including when COLLATE
        #    appears only in GROUP BY (omitted in SELECT) and on multi-row exhaustion
        #    and child DELETE (`one_row_old` path).
        explicit_cases = [
            (
                "join_explicit_nocase",
                "CREATE TABLE d (g INTEGER PRIMARY KEY, name TEXT NOT NULL);"
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER);"
                "INSERT INTO d VALUES (1, 'N0'); INSERT INTO t VALUES (7, 1, 3);",
                "SELECT d.name COLLATE NOCASE AS nm, COUNT(*) AS c FROM t JOIN d ON t.g = d.g GROUP BY d.name COLLATE NOCASE",
                ["UPDATE d SET name = 'n0' WHERE g = 1"],
                [("n0", 1)],
            ),
            (
                "join_explicit_nocase_groupby_only",
                "CREATE TABLE d (g INTEGER PRIMARY KEY, name TEXT NOT NULL);"
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER);"
                "INSERT INTO d VALUES (1, 'N0'); INSERT INTO t VALUES (7, 1, 3);",
                "SELECT d.name, COUNT(*) AS c FROM t JOIN d ON t.g = d.g GROUP BY d.name COLLATE NOCASE",
                ["UPDATE d SET name = 'n0' WHERE g = 1"],
                [("n0", 1)],
            ),
            (
                "join_explicit_nocase_multi_row_child_delete",
                "CREATE TABLE d (g INTEGER PRIMARY KEY, name TEXT NOT NULL);"
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER);"
                "INSERT INTO d VALUES (1, 'N0'), (2, 'n0'); INSERT INTO t VALUES (7, 1, 3), (8, 2, 4);",
                "SELECT d.name COLLATE NOCASE AS nm, COUNT(*) AS c FROM t JOIN d ON t.g = d.g GROUP BY d.name COLLATE NOCASE",
                ["DELETE FROM t WHERE id = 7"],
                [("n0", 1)],
            ),
            (
                "join_explicit_rtrim",
                "CREATE TABLE d (g INTEGER PRIMARY KEY, name TEXT NOT NULL);"
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER);"
                "INSERT INTO d VALUES (1, 'N0  '); INSERT INTO t VALUES (7, 1, 3);",
                "SELECT d.name COLLATE RTRIM AS nm, COUNT(*) AS c FROM t JOIN d ON t.g = d.g GROUP BY d.name COLLATE RTRIM",
                ["UPDATE d SET name = 'N0' WHERE g = 1"],
                [("N0", 1)],
            ),
            (
                "single_explicit_nocase",
                "CREATE TABLE d (g INTEGER PRIMARY KEY, name TEXT NOT NULL);"
                "INSERT INTO d VALUES (1, 'N0');",
                "SELECT name COLLATE NOCASE AS nm, COUNT(*) AS c FROM d GROUP BY name COLLATE NOCASE",
                ["UPDATE d SET name = 'n0' WHERE g = 1"],
                [("n0", 1)],
            ),
            (
                "single_explicit_nocase_groupby_only",
                "CREATE TABLE d (g INTEGER PRIMARY KEY, name TEXT NOT NULL);"
                "INSERT INTO d VALUES (1, 'N0'), (2, 'n0');",
                "SELECT (name) AS nm, COUNT(*) AS c FROM d GROUP BY name COLLATE NOCASE",
                ["DELETE FROM d WHERE g = 1"],
                [("n0", 1)],
            ),
            (
                "single_explicit_nocase_multi_row_delete",
                "CREATE TABLE d (g INTEGER PRIMARY KEY, name TEXT NOT NULL);"
                "INSERT INTO d VALUES (1, 'N0'), (2, 'n0');",
                "SELECT name COLLATE NOCASE AS nm, COUNT(*) AS c FROM d GROUP BY name COLLATE NOCASE",
                ["DELETE FROM d WHERE g = 1"],
                [("n0", 1)],
            ),
            (
                "same_name_nocase_join",
                "CREATE TABLE gp (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE);"
                "CREATE TABLE pm (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE);"
                "CREATE TABLE ch (id INTEGER PRIMARY KEY, pid INTEGER NOT NULL, gid INTEGER NOT NULL);"
                "INSERT INTO gp VALUES (1, 'G0'); INSERT INTO pm VALUES (1, 'P0'); INSERT INTO ch VALUES (1, 1, 1);",
                "SELECT gp.name, pm.name AS pn, COUNT(*) AS c "
                "FROM ch JOIN pm ON ch.pid = pm.id JOIN gp ON ch.gid = gp.id GROUP BY gp.name, pm.name",
                ["UPDATE pm SET name = 'p0' WHERE id = 1"],
                [("G0", "p0", 1)],
            ),
        ]
        for label, c_ddl, c_q, c_dmls, expected in explicit_cases:
            with self.subTest(case=label):
                conn = sqlite3.connect(":memory:")
                try:
                    conn.executescript(c_ddl)
                    conn.commit()
                    mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=SQLITE_FLOAT_OPT_IN)
                    plan = mgr.register_view(f"CREATE VIEW v AS {c_q};")
                    self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA, label)
                    for c_dml in c_dmls:
                        conn.execute(c_dml)
                        conn.commit()
                    self.assertEqual(conn.execute("SELECT * FROM v").fetchall(), expected, label)
                    self.assertEqual(
                        conn.execute("SELECT * FROM v").fetchall(),
                        conn.execute(c_q).fetchall(),
                        label,
                    )
                finally:
                    conn.close()


def _counter_columns(plan, dialect: Dialect) -> list:
    """Hidden non-NULL counter columns (`__mv_cnt_*`) of the backing table, from its syntax tree."""
    read = {Dialect.SQLITE: "sqlite", Dialect.POSTGRES: "postgres", Dialect.MYSQL: "mysql"}[dialect]
    ddl = sqlglot.parse_one(plan.backing_table_ddl, read=read)
    return [c.name for c in ddl.find_all(sqlglot.exp.ColumnDef) if c.name.startswith("__mv_cnt_")]


def _sqlite_float_accept(dialect) -> tuple:
    """Explicit float opt-in for SQLite only (PostgreSQL/MySQL integer SUM is exact)."""
    return SQLITE_FLOAT_OPT_IN if dialect == Dialect.SQLITE else ()


class TestUnionAllNonNullCounterReuse(unittest.TestCase):
    def _plan(self, nullable_second_branch: bool, dialect: Dialect):
        nullability = "" if nullable_second_branch else " NOT NULL"
        schema_sql = (
            "CREATE TABLE branch_a (id INT PRIMARY KEY, k INT NOT NULL, x INT NOT NULL);"
            f" CREATE TABLE branch_b (id INT PRIMARY KEY, k INT NOT NULL, x INT{nullability});"
        )
        schemas = parse_table_schema(schema_sql, dialect=dialect)
        view_sql = (
            "CREATE VIEW v AS "
            "SELECT k, COUNT(*) AS n, SUM(u.x) AS s, AVG(u.x) AS a "
            "FROM (SELECT k, x FROM branch_a UNION ALL SELECT k, x FROM branch_b) AS u "
            "GROUP BY k"
        )
        return generate_materialized_view(
            schemas, view_sql, dialect=dialect, ignore_limitations=True, accept_limitations=_sqlite_float_accept(dialect)
        )

    def test_sqlite_sum_over_non_strict_column_is_refused_by_default(self):
        # SUM over non-STRICT INT columns may accumulate REAL values (refused, also
        # under ignore_limitations); PostgreSQL/MySQL integer SUM is exact and needs no opt-in.
        schemas = parse_table_schema(
            "CREATE TABLE branch_a (id INT PRIMARY KEY, k INT NOT NULL, x INT NOT NULL);"
            " CREATE TABLE branch_b (id INT PRIMARY KEY, k INT NOT NULL, x INT NOT NULL);",
            dialect=Dialect.SQLITE,
        )
        view_sql = (
            "CREATE VIEW v AS SELECT k, COUNT(*) AS n, SUM(u.x) AS s "
            "FROM (SELECT k, x FROM branch_a UNION ALL SELECT k, x FROM branch_b) AS u GROUP BY k"
        )
        for ignore in (False, True):
            with self.assertRaises(DiagnosedRefusal) as refused:
                generate_materialized_view(schemas, view_sql, dialect=Dialect.SQLITE, ignore_limitations=ignore)
            self.assertEqual(refused.exception.diagnostic.code, "FLOAT_PLAN_DEPENDENT_REFUSED")

    def test_not_null_argument_reuses_count_star_for_every_branch_and_dialect(self):
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            with self.subTest(dialect=dialect):
                plan = self._plan(nullable_second_branch=False, dialect=dialect)
                self.assertFalse(_counter_columns(plan, dialect))

    def test_nullable_argument_in_any_branch_keeps_dedicated_counter(self):
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            with self.subTest(dialect=dialect):
                plan = self._plan(nullable_second_branch=True, dialect=dialect)
                self.assertTrue(_counter_columns(plan, dialect))

    def test_expression_argument_does_not_reuse_row_count(self):
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            with self.subTest(dialect=dialect):
                schemas = parse_table_schema(
                    "CREATE TABLE branch_a (id INT PRIMARY KEY, k INT NOT NULL, x INT NOT NULL);"
                    " CREATE TABLE branch_b (id INT PRIMARY KEY, k INT NOT NULL, x INT NOT NULL);",
                    dialect=dialect,
                )
                view_sql = (
                    "CREATE VIEW v AS SELECT k, COUNT(*) AS n, SUM(u.x + 1) AS s "
                    "FROM (SELECT k, x FROM branch_a UNION ALL SELECT k, x FROM branch_b) AS u "
                    "GROUP BY k"
                )
                plan = generate_materialized_view(
                    schemas, view_sql, dialect=dialect, ignore_limitations=True,
                    accept_limitations=_sqlite_float_accept(dialect),
                )
                self.assertTrue(_counter_columns(plan, dialect))

    def test_filtered_argument_does_not_reuse_row_count(self):
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            with self.subTest(dialect=dialect):
                schemas = parse_table_schema(
                    "CREATE TABLE branch_a (id INT PRIMARY KEY, k INT NOT NULL, x INT NOT NULL);"
                    " CREATE TABLE branch_b (id INT PRIMARY KEY, k INT NOT NULL, x INT NOT NULL);",
                    dialect=dialect,
                )
                view_sql = (
                    "CREATE VIEW v AS SELECT k, COUNT(*) AS n, "
                    "SUM(u.x) FILTER (WHERE u.x > 0) AS s "
                    "FROM (SELECT k, x FROM branch_a UNION ALL SELECT k, x FROM branch_b) AS u "
                    "GROUP BY k"
                )
                plan = generate_materialized_view(
                    schemas, view_sql, dialect=dialect, ignore_limitations=True,
                    accept_limitations=_sqlite_float_accept(dialect),
                )
                self.assertTrue(_counter_columns(plan, dialect))

    def test_casefold_ambiguous_branch_alias_keeps_counter(self):
        schemas = parse_table_schema(
            "CREATE TABLE branch_a (id INT PRIMARY KEY, k INT NOT NULL, x INT NOT NULL);"
            " CREATE TABLE branch_b (id INT PRIMARY KEY, k INT NOT NULL, x INT NOT NULL);",
            dialect=Dialect.POSTGRES,
        )
        view_sql = (
            'CREATE VIEW v AS SELECT k, COUNT(*) AS n, SUM(u."X") AS s '
            'FROM (SELECT k, x AS "X", x AS "x" FROM branch_a '
            'UNION ALL SELECT k, x AS "X", x AS "x" FROM branch_b) AS u '
            "GROUP BY k"
        )
        plan = generate_materialized_view(
            schemas, view_sql, dialect=Dialect.POSTGRES, ignore_limitations=True
        )
        self.assertTrue(_counter_columns(plan, Dialect.POSTGRES))

    def _positional_plan(self, dialect: Dialect, second_branch_select: str):
        schemas = parse_table_schema(
            "CREATE TABLE branch_a (id INT PRIMARY KEY, k INT NOT NULL, x INT NOT NULL, y INT NOT NULL);"
            " CREATE TABLE branch_b (id INT PRIMARY KEY, k INT NOT NULL, n INT, m INT NOT NULL);",
            dialect=dialect,
        )
        view_sql = (
            "CREATE VIEW v AS SELECT k, COUNT(*) AS c, SUM(u.x) AS s FROM "
            f"(SELECT k, x, y FROM branch_a UNION ALL {second_branch_select}) AS u GROUP BY k"
        )
        return generate_materialized_view(
            schemas, view_sql, dialect=dialect, ignore_limitations=True, accept_limitations=_sqlite_float_accept(dialect)
        )

    def test_union_columns_are_matched_by_position_not_by_branch_alias(self):
        # u.x is the second column: branch_b contributes nullable n there even
        # though it names its NOT NULL m "x" at another position.
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            with self.subTest(dialect=dialect):
                plan = self._positional_plan(dialect, "SELECT k, n AS y, m AS x FROM branch_b")
                self.assertTrue(_counter_columns(plan, dialect))
                # Differently named but positionally NOT NULL columns qualify.
                plan = self._positional_plan(dialect, "SELECT k, m AS other, n AS x FROM branch_b")
                self.assertFalse(_counter_columns(plan, dialect))

class TestJoinNonNullAggregateCountReuse(unittest.TestCase):
    """The joined-row count is also the non-NULL count for proven-safe arguments."""

    _SCHEMA = """
        CREATE TABLE orders (
            id INT PRIMARY KEY,
            customer_id INT NOT NULL,
            amount INT NOT NULL
        );
        CREATE TABLE customers (
            id INT PRIMARY KEY,
            region TEXT NOT NULL
        );
    """

    def _plan(self, select: str, *, amount_nullable: bool = False):
        schema_sql = self._SCHEMA.replace(
            "amount INT NOT NULL",
            "amount INT" if amount_nullable else "amount INT NOT NULL",
        )
        schemas = parse_table_schema(schema_sql, dialect=Dialect.POSTGRES)
        return generate_materialized_view(
            schemas,
            "CREATE VIEW mv_join_count AS " + select,
            dialect=Dialect.POSTGRES,
            ignore_limitations=True,
        )

    def test_inner_join_reuses_hidden_row_count_without_count_star_output(self) -> None:
        plan = self._plan(
            "SELECT c.region, SUM(o.amount) AS total, AVG(o.amount) AS mean "
            "FROM orders o JOIN customers c ON c.id = o.customer_id "
            "GROUP BY c.region"
        )
        self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
        backing = sqlglot.parse_one(plan.backing_table_ddl, read="postgres")
        self.assertIn("__mv_row_count", [c.name for c in backing.find_all(sqlglot.exp.ColumnDef)])
        self.assertFalse(_counter_columns(plan, Dialect.POSTGRES))

    def test_inner_join_reuses_selected_count_star_alias(self) -> None:
        plan = self._plan(
            "SELECT c.region, COUNT(*) AS n, SUM(o.amount) AS total, AVG(o.amount) AS mean "
            "FROM orders o JOIN customers c ON c.id = o.customer_id "
            "GROUP BY c.region"
        )
        self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
        backing = sqlglot.parse_one(plan.backing_table_ddl, read="postgres")
        columns = [c.name for c in backing.find_all(sqlglot.exp.ColumnDef)]
        self.assertIn("n", columns)
        self.assertNotIn("__mv_row_count", columns)
        self.assertFalse([c for c in columns if c.startswith("__mv_cnt_")], columns)

    def test_nullable_filtered_and_distinct_arguments_keep_separate_counts(self) -> None:
        nullable = self._plan(
            "SELECT c.region, SUM(o.amount) AS total "
            "FROM orders o JOIN customers c ON c.id = o.customer_id "
            "GROUP BY c.region",
            amount_nullable=True,
        )
        filtered = self._plan(
            "SELECT c.region, SUM(o.amount) FILTER (WHERE o.amount > 0) AS total "
            "FROM orders o JOIN customers c ON c.id = o.customer_id "
            "GROUP BY c.region"
        )
        # (SUM(DISTINCT) over a join is group-scoped: it keeps no counters.)
        for plan in (nullable, filtered):
            self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
            self.assertTrue(_counter_columns(plan, Dialect.POSTGRES))

class TestMySqlReadCommittedJoinGuardCodegen(unittest.TestCase):
    """Cross-source MySQL join maintenance must reject READ COMMITTED."""

    def test_guard_is_emitted_only_for_mysql_join_views(self):
        schemas = parse_table_schema(
            "CREATE TABLE jt (id INT PRIMARY KEY, g VARCHAR(16) NOT NULL, amt INT NOT NULL);"
            "CREATE TABLE jd (g VARCHAR(16) PRIMARY KEY, label VARCHAR(32) NOT NULL);"
        )
        view_sqls = (
            "CREATE VIEW mv_join_guard AS "
            "SELECT d.label, COUNT(*) AS cnt, SUM(t.amt) AS total "
            "FROM jt t JOIN jd d ON d.g = t.g GROUP BY d.label;",
            "CREATE VIEW mv_join_guard AS "
            "SELECT d.label, COUNT(*) AS cnt "
            "FROM jt t LEFT JOIN jd d ON d.g = t.g GROUP BY d.label;",
            "CREATE VIEW mv_join_guard AS WITH q AS ("
            "SELECT d.label, t.amt FROM jt t JOIN jd d ON d.g = t.g) "
            "SELECT label, amt FROM q ORDER BY amt LIMIT 5;",
        )
        union_sql = (
            "CREATE VIEW mv_join_guard AS SELECT id, g, amt FROM jt "
            "UNION ALL SELECT 100 + 0, g, 0 FROM jd"
        )
        for version, expected_variable in (
            ("mysql:5.7.44", "@@tx_isolation"),
            ("mysql:8.4.0", "@@transaction_isolation"),
            ("mysql:9.7.0", "@@transaction_isolation"),
        ):
            with self.subTest(version=version):
                compatible_views = view_sqls[:2] if version == "mysql:5.7.44" else view_sqls
                for view_sql in compatible_views:
                    plan = generate_materialized_view(
                        schemas, view_sql, dialect=Dialect.MYSQL, engine_version=version,
                        ignore_limitations=True,
                    )
                    trigger_sql = "\n".join(plan.trigger_ddls)
                    expected_strategy = (
                        MaintenanceStrategy.ALGEBRAIC_DELTA,
                        MaintenanceStrategy.GROUP_SCOPED_DELTA,
                        MaintenanceStrategy.ATOMIC_QUERY_SYNC,
                    )[view_sqls.index(view_sql)]
                    self.assertEqual(plan.strategy, expected_strategy)
                    self.assertEqual(trigger_sql.count("SIGNAL SQLSTATE '45000'"), 6)
                    self.assertEqual(trigger_sql.count(expected_variable), 6)
                    self.assertIn("READ-COMMITTED", trigger_sql)
        for view_sql in view_sqls:
            maria = generate_materialized_view(
                schemas, view_sql, dialect=Dialect.MYSQL, engine_version="mariadb:11.8",
                ignore_limitations=True,
            )
            # (MariaDB's temporary-table checks signal too; no other signal.)
            maria_sql = "\n".join(maria.trigger_ddls)
            self.assertEqual(
                maria_sql.count("SIGNAL SQLSTATE '45000'"), maria_sql.count("'matview: a TEMPORARY table hides ")
            )
            self.assertNotIn("READ-COMMITTED", maria_sql)
            pg = generate_materialized_view(
                schemas, view_sql, dialect=Dialect.POSTGRES, engine_version="postgres:18",
                ignore_limitations=True,
            )
            self.assertNotIn("SIGNAL SQLSTATE '45000'", "\n".join(pg.trigger_ddls))
        mysql_union = generate_materialized_view(
            schemas, union_sql, dialect=Dialect.MYSQL, engine_version="mysql:8.4",
            ignore_limitations=True,
        )
        self.assertNotIn("SIGNAL SQLSTATE '45000'", "\n".join(mysql_union.trigger_ddls))
        # Semi-joins and self-joins read another table occurrence without a JOIN.
        for view_sql, triggers in (
            ("CREATE VIEW mv_join_guard AS SELECT t.id, t.g FROM jt t "
             "WHERE EXISTS (SELECT 1 FROM jd d WHERE d.g = t.g);", 6),
            ("CREATE VIEW mv_join_guard AS SELECT t.id FROM jt t WHERE t.g IN (SELECT d.g FROM jd d);", 6),
            ("CREATE VIEW mv_join_guard AS SELECT x.id FROM jt x "
             "WHERE EXISTS (SELECT 1 FROM jt y WHERE y.g = x.g AND y.id <> x.id);", 3),
        ):
            with self.subTest(view=view_sql):
                plan = generate_materialized_view(
                    schemas, view_sql, dialect=Dialect.MYSQL, engine_version="mysql:8.4.0",
                    ignore_limitations=True,
                )
                self.assertEqual("\n".join(plan.trigger_ddls).count("SIGNAL SQLSTATE '45000'"), triggers)

    def test_multi_source_scope_detection(self):
        """The guard's AST rule: one SELECT scope reading two or more table
        occurrences; set-operation branches and a sole derived/CTE source are
        judged separately (each measured natively on MySQL 8.4 under READ COMMITTED)."""
        import sqlglot
        from matview.dialects.emitters import _has_multi_source_scope

        cases = {
            "SELECT a.id FROM a JOIN b ON a.k = b.k": True,
            "SELECT a.id FROM a, b WHERE a.k = b.k": True,
            "SELECT x.id FROM a x JOIN a y ON x.k = y.k": True,
            "SELECT id FROM a WHERE EXISTS (SELECT 1 FROM b WHERE b.k = a.k)": True,
            "SELECT id FROM a WHERE k IN (SELECT k FROM b)": True,
            "SELECT id, (SELECT COUNT(*) FROM b) AS n FROM a": True,
            "SELECT x.id FROM a x WHERE EXISTS (SELECT 1 FROM a y WHERE y.k = x.k)": True,
            "WITH c AS (SELECT k FROM b) SELECT a.id FROM a JOIN c ON a.k = c.k": True,
            "WITH c AS (SELECT b.k FROM b JOIN d ON b.k = d.k) SELECT k FROM c": True,
            "SELECT * FROM (SELECT a.k FROM a JOIN b ON a.k = b.k) AS q": True,
            "SELECT * FROM (SELECT k FROM a UNION ALL SELECT k FROM b) AS u WHERE EXISTS (SELECT 1 FROM c)": True,
            "SELECT k FROM a UNION ALL SELECT a.k FROM a JOIN b ON a.k = b.k": True,
            "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r WHERE n < 3) SELECT a.id FROM a, r": True,
            "SELECT k FROM a UNION ALL SELECT k FROM b": False,
            "SELECT k FROM a UNION SELECT k FROM b": False,
            "SELECT k FROM a EXCEPT SELECT k FROM b": False,
            "SELECT k FROM a INTERSECT SELECT k FROM b": False,
            "SELECT COUNT(*) AS n FROM (SELECT k FROM a UNION ALL SELECT k FROM b) AS u": False,
            "WITH c AS (SELECT k FROM b) SELECT k FROM a UNION ALL SELECT k FROM c": False,
            "WITH c AS (SELECT k FROM b) SELECT k FROM c": False,
            "SELECT g, COUNT(*) AS n FROM a GROUP BY g": False,
        }
        for sql, expected in cases.items():
            with self.subTest(sql=sql):
                self.assertEqual(_has_multi_source_scope(sqlglot.parse_one(sql, read="mysql"), {}), expected)


class TestSQLiteWriterConnectionGuards(unittest.TestCase):
    def test_source_table_gets_recursive_trigger_guards(self) -> None:
        schemas = parse_table_schema(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER)"
        )
        plan = generate_materialized_view(
            schemas,
            "CREATE VIEW v AS SELECT g, SUM(v) AS s FROM t GROUP BY g",
            dialect=Dialect.SQLITE,
            accept_limitations=SQLITE_FLOAT_OPT_IN,
        )
        # The guards never read a pragma table-valued function: SQLite refuses
        # it inside a trigger on a connection with trusted_schema OFF.
        self.assertFalse(any("pragma_" in ddl.lower() for ddl in plan.trigger_ddls))
        guards = [
            ddl for ddl in plan.trigger_ddls
            if "BEFORE " in ddl.upper() and " ON T" in ddl.upper() and "FOR EACH ROW" in ddl.upper()
        ]
        self.assertEqual(len(guards), 2)
        for event in ("INSERT", "UPDATE"):
            matching = [ddl for ddl in guards if f"BEFORE {event} ON" in ddl.upper()]
            self.assertEqual(len(matching), 1, event)
        probes = [ddl for ddl in plan.trigger_ddls if "RAISE(ABORT" in ddl and "RAISE(IGNORE)" in ddl]
        self.assertEqual(len(probes), 1)
        self.assertIn("configure_sqlite_connection", probes[0])
        # DELETE never takes the REPLACE path, so it is not refused.
        self.assertFalse(any("BEFORE DELETE ON" in ddl.upper() for ddl in plan.trigger_ddls))
        for suffix in ("_bi", "_bu", "_bp"):
            self.assertTrue(any(name.endswith(suffix) for name in plan.trigger_names), suffix)


class TestSqliteJoinGroupKeysDifferential(unittest.TestCase):
    """Seeded randomized differential test (original view = oracle) for SQLite
    group keys over joins, self-joins and single tables: same-named key columns
    on several tables, swapped/quoted/parenthesized qualifiers, per-column and
    explicit ``COLLATE`` (NOCASE/RTRIM/BINARY) keys, projected or not, then random
    INSERT/UPDATE/DELETE (including key and foreign-key updates).

    Rows must be equal exactly, except that under a collation-folded key the
    engine shows an arbitrary member's spelling (documented contract): there a
    row may differ from the live view only in the spelling of a key column, and
    every displayed spelling must still be held by some current base row.
    Grammar: 3 families (join of 3 tables, self-join, single table), 1-2 group
    keys of 7 spellings each, 4 aggregate sets, 10 DML kinds; not exhaustive."""

    # The eight seeds below diverged from the live view before the fix (found in a
    # 400-seed sweep); range(16) keeps a small fresh sample. A 400-seed sweep of the
    # fixed code (26 s) and a 500-seed APSW sweep found no divergence.
    SEEDS = (190, 202, 235, 288, 303, 326, 382, 399, *range(16))
    VALS = ("a", "A", "a ", "b", "ab", None)

    def _gen(self, rng: random.Random) -> Tuple[str, list, str, list, Tuple[str, ...]]:
        v = self.VALS
        coll = lambda: rng.choice(("", "", " COLLATE NOCASE", " COLLATE RTRIM"))  # noqa: E731
        fam = rng.choice(("join", "join", "join", "join", "self", "single"))
        kinds = ("{c}", "{c}", "({c})", "{c} COLLATE NOCASE", "{c} COLLATE RTRIM", "{c} COLLATE BINARY")
        q = lambda ident: rng.choice((ident, f'"{ident}"'))  # noqa: E731
        if fam == "single":
            ddl = f"CREATE TABLE t (id INTEGER PRIMARY KEY, a TEXT{coll()}, b TEXT{coll()}, v INTEGER);"
            ka = rng.choice(kinds).format(c=q("a"))
            kb = rng.choice(kinds).format(c=q("b"))
            gks = [ka] if rng.random() < 0.5 else [ka, kb]
            sel = [f"{ka} AS x"] + ([f"{kb} AS y"] if len(gks) == 2 else [])
            query = f"SELECT {', '.join(sel)}, COUNT(*) AS c, SUM(v) AS s FROM t GROUP BY {', '.join(gks)}"
            ins = [("INSERT INTO t VALUES (?,?,?,?)", (i, rng.choice(v), rng.choice(v), rng.choice((1, 2, None)))) for i in range(1, 6)]
            dml = []
            for n in range(10, 16):
                dml.append(
                    rng.choice(
                        (
                            ("UPDATE t SET a=? WHERE id=?", (rng.choice(v), rng.randint(1, 8))),
                            ("UPDATE t SET b=? WHERE id=?", (rng.choice(v), rng.randint(1, 8))),
                            ("INSERT INTO t VALUES (?,?,?,?)", (n, rng.choice(v), rng.choice(v), 4)),
                            ("DELETE FROM t WHERE id=?", (rng.randint(1, 8),)),
                        )
                    )
                )
            return ddl, ins, query, dml, ("t",)
        if fam == "self":
            ddl = f"CREATE TABLE n (id INTEGER PRIMARY KEY, name TEXT{coll()}, par INTEGER);"
            ka = rng.choice(kinds).format(c=f"{q('a')}.{q('name')}")
            kb = rng.choice(kinds).format(c=f"{q('b')}.{q('name')}")
            query = f"SELECT {ka} AS an, {kb} AS bn, COUNT(*) AS c FROM n AS a JOIN n AS b ON a.par = b.id GROUP BY {ka}, {kb}"
            ins = [("INSERT INTO n VALUES (?,?,?)", (i, rng.choice(v), rng.randint(1, 5))) for i in range(1, 6)]
            dml = []
            for n in range(10, 16):
                dml.append(
                    rng.choice(
                        (
                            ("UPDATE n SET name=? WHERE id=?", (rng.choice(v), rng.randint(1, 8))),
                            ("UPDATE n SET par=? WHERE id=?", (rng.randint(1, 5), rng.randint(1, 8))),
                            ("INSERT INTO n VALUES (?,?,?)", (n, rng.choice(v), rng.randint(1, 5))),
                            ("DELETE FROM n WHERE id=?", (rng.randint(1, 8),)),
                        )
                    )
                )
            return ddl, ins, query, dml, ("n",)
        nn = rng.choice(("", " NOT NULL"))
        nv = [x for x in v if x is not None] if nn else list(v)
        ddl = (
            f"CREATE TABLE gp (id INTEGER PRIMARY KEY, name TEXT{nn}{coll()});"
            f"CREATE TABLE pm (id INTEGER PRIMARY KEY, name TEXT{nn}{coll()});"
            "CREATE TABLE ch (id INTEGER PRIMARY KEY, pid INTEGER NOT NULL, gid INTEGER NOT NULL, v INTEGER);"
        )
        alias_a, alias_b, from_a, from_b = rng.choice(
            (
                ("gp", "pm", "gp", "pm"),
                ("x", "y", "gp AS x", "pm AS y"),
                ("x", "y", "gp AS x", "pm AS y"),
                ("pm", "gp", "gp AS pm", "pm AS gp"),
            )
        )
        ka = rng.choice(kinds).format(c=f"{q(alias_a)}.{q('name')}")
        kb = rng.choice(kinds).format(c=f"{q(alias_b)}.{q('name')}")
        gks = [ka, kb] if rng.random() < 0.5 else [kb, ka]
        sel = rng.choice(([f"{ka} AS ka", f"{kb} AS kb"], [f"{ka} AS ka"], [f"{kb} AS kb"]))
        sel = sel if rng.random() < 0.5 else sel[:1]
        aggs = rng.choice((["SUM(ch.v) AS s", "COUNT(*) AS c"], ["COUNT(*) AS c"], ["MIN(ch.v) AS mn", "MAX(ch.v) AS mx"]))
        query = (
            f"SELECT {', '.join(sel + aggs)} FROM ch JOIN {from_b} ON ch.pid = {alias_b}.id "
            f"JOIN {from_a} ON ch.gid = {alias_a}.id GROUP BY {', '.join(gks)}"
        )
        ins = [(f"INSERT INTO {t} VALUES (?, ?)", (i, rng.choice(nv))) for t in ("gp", "pm") for i in (1, 2, 3)]
        ins += [("INSERT INTO ch VALUES (?,?,?,?)", (i, rng.randint(1, 3), rng.randint(1, 3), rng.choice((1, 2, None)))) for i in range(1, 5)]
        dml = []
        for n in range(10, 17):
            dml.append(
                rng.choice(
                    (
                        ("UPDATE gp SET name=? WHERE id=?", (rng.choice(nv), rng.randint(1, 3))),
                        ("UPDATE pm SET name=? WHERE id=?", (rng.choice(nv), rng.randint(1, 3))),
                        ("UPDATE ch SET pid=?, gid=? WHERE id=?", (rng.randint(1, 3), rng.randint(1, 3), rng.randint(1, 6))),
                        ("UPDATE ch SET v=? WHERE id=?", (rng.choice((5, None)), rng.randint(1, 6))),
                        ("INSERT INTO ch VALUES (?,?,?,?)", (n, rng.randint(1, 3), rng.randint(1, 3), 7)),
                        ("DELETE FROM ch WHERE id=?", (rng.randint(1, 6),)),
                        ("DELETE FROM gp WHERE id=?", (rng.randint(1, 3),)),
                        ("INSERT INTO pm VALUES (?,?)", (n, rng.choice(nv))),
                    )
                )
            )
        return ddl, ins, query, dml, ("gp", "pm")

    @staticmethod
    def _norm(rows: Any) -> list:
        return sorted(([(type(x).__name__, x) for x in r] for r in rows), key=repr)

    def _check(self, conn: sqlite3.Connection, query: str, text_tables: Tuple[str, ...], tag: Any) -> None:
        got = self._norm(conn.execute("SELECT * FROM v"))
        want = self._norm(conn.execute(query))
        if sorted(map(repr, got)) == sorted(map(repr, want)):
            return
        fold = lambda rows: sorted(  # noqa: E731
            repr([(t, x.lower().rstrip(" ") if isinstance(x, str) else x) for t, x in r]) for r in rows
        )
        self.assertEqual(fold(got), fold(want), f"{tag}: not even equal up to spelling: {query}")
        held = set()
        for t in text_tables:
            cols = [c[1] for c in conn.execute(f"PRAGMA table_info({t})") if (c[2] or "").upper() == "TEXT"]
            for c in cols:
                held.update(r[0] for r in conn.execute(f'SELECT "{c}" FROM {t}'))
        for r in got:
            for t, x in r:
                if t == "str":
                    self.assertIn(x, held, f"{tag}: displayed spelling {x!r} is held by no base row: {query}")

    def test_seeded_differential_against_the_original_view(self) -> None:
        for seed in self.SEEDS:
            ddl, ins, query, dml, text_tables = self._gen(random.Random(seed))
            with self.subTest(seed=seed, query=query):
                conn = sqlite3.connect(":memory:")
                try:
                    conn.executescript(ddl)
                    for stmt, params in ins:
                        conn.execute(stmt, params)
                    conn.commit()
                    mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=SQLITE_FLOAT_OPT_IN)
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        mgr.register_view(f"CREATE VIEW v AS {query};")
                    self._check(conn, query, text_tables, "initial")
                    for stmt, params in dml:
                        try:
                            conn.execute(stmt, params)
                            conn.commit()
                        except sqlite3.IntegrityError:
                            conn.rollback()
                            continue
                        self._check(conn, query, text_tables, (stmt, params))
                finally:
                    conn.close()


class TestTier3SelectStarExpansion(unittest.TestCase):
    """Tier 3 SELECT * / qual.* expansion over derived tables, CTEs, window
    subqueries, JOIN ... USING, and set operations across PostgreSQL, MySQL,
    and SQLite, plus fail-closed refusal of duplicate or unresolvable stars."""

    def test_offline_postgres_and_mysql_select_star_window_and_cte_codegen(self) -> None:
        schema_ddl = (
            "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL);"
            "CREATE TABLE u (id INT PRIMARY KEY, g INT NOT NULL, label VARCHAR(32) NOT NULL);"
        )
        cases = [
            (
                "derived_row_number",
                "CREATE VIEW v_sub AS SELECT * FROM "
                "(SELECT id, g, v, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v, id) AS rn FROM t) q;",
                ["id", "g", "v", "rn"],
                "rn BIGINT",
            ),
            (
                "cte_rank",
                "CREATE VIEW v_cte AS WITH q AS "
                "(SELECT id, g, v, RANK() OVER (PARTITION BY g ORDER BY v) AS rk FROM t) SELECT * FROM q;",
                ["id", "g", "v", "rk"],
                "rk BIGINT",
            ),
            (
                "cte_column_list_rename",
                "CREATE VIEW v_cte_ren AS WITH q(rid, grp, val, rn) AS "
                "(SELECT id, g, v, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v, id) FROM t) SELECT * FROM q;",
                ["rid", "grp", "val", "rn"],
                "rn BIGINT",
            ),
            (
                "outer_cte_alias_column_list",
                "CREATE VIEW v_cte_outer_ren AS WITH q AS "
                "(SELECT id, g, v, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v, id) AS rn FROM t) "
                "SELECT * FROM q AS q2(a, b, c, d);",
                ["a", "b", "c", "d"],
                "d BIGINT",
            ),
            (
                "nested_two_level_subquery",
                "CREATE VIEW v_nest2 AS SELECT * FROM "
                "(SELECT id, rn FROM (SELECT id, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t) sub1) sub2;",
                ["id", "rn"],
                "rn BIGINT",
            ),
            (
                "nested_two_level_subquery_renamed",
                "CREATE VIEW v_nest2_ren AS SELECT * FROM "
                "(SELECT id, r_num FROM (SELECT id, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t) sub1(id, r_num)) sub2;",
                ["id", "r_num"],
                "r_num BIGINT",
            ),
            (
                "natural_join_star",
                "CREATE VIEW v_nat AS SELECT * FROM "
                "(SELECT id, g, v, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v, id) AS rn FROM t) q "
                "NATURAL JOIN u;",
                ["id", "g", "v", "rn", "label"],
                "rn BIGINT",
            ),
            (
                "chained_cte_star",
                "CREATE VIEW v_chain AS WITH c1 AS "
                "(SELECT id, g, v, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v, id) AS rn FROM t), "
                "c2 AS (SELECT * FROM c1) SELECT * FROM c2;",
                ["id", "g", "v", "rn"],
                "rn BIGINT",
            ),
            (
                "qualified_star_plus_extra",
                "CREATE VIEW v_qstar AS SELECT q.*, q.v * 2 AS v2 FROM "
                "(SELECT id, g, v, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v, id) AS rn FROM t) q;",
                ["id", "g", "v", "rn", "v2"],
                "rn BIGINT",
            ),
            (
                "join_using_star",
                "CREATE VIEW v_using AS SELECT * FROM "
                "(SELECT id, g, v, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v, id) AS rn FROM t) q "
                "JOIN u USING (id, g);",
                ["id", "g", "v", "rn", "label"],
                "rn BIGINT",
            ),
            (
                "union_star",
                "CREATE VIEW v_u AS "
                "SELECT * FROM (SELECT id, g, v, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v, id) AS rn FROM t WHERE g = 1) q1 "
                "UNION ALL "
                "SELECT * FROM (SELECT id, g, v, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v, id) AS rn FROM t WHERE g = 2) q2;",
                ["id", "g", "v", "rn"],
                "rn BIGINT",
            ),
        ]
        for dial in (Dialect.POSTGRES, Dialect.MYSQL):
            for label, view_sql, exp_cols, exp_col_def in cases:
                with self.subTest(dialect=dial.value, case=label):
                    try:
                        plan = generate_materialized_view(
                            schema_ddl, view_sql, dialect=dial, ignore_limitations=True
                        )
                    except UnsupportedMaterializedViewError as exc:
                        self.fail(f"{dial.value}/{label} should compile: {exc}")
                    self.assertEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)
                    for col in exp_cols:
                        self.assertRegex(
                            plan.backing_table_ddl,
                            rf"\b{col}\b",
                            f"{dial.value}/{label}: missing {col} in {plan.backing_table_ddl}",
                        )
                    if exp_col_def is not None:
                        self.assertIn(exp_col_def, plan.backing_table_ddl)
                    col_list = ", ".join(exp_cols)
                    self.assertIn(f"({col_list})", plan.initial_populate_sql)

    def test_select_star_duplicate_and_unresolvable_refused_cleanly(self) -> None:
        schema_ddl = (
            "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL);"
            "CREATE TABLE u (id INT PRIMARY KEY, g INT NOT NULL, label TEXT NOT NULL);"
        )
        dup_sql = (
            "CREATE VIEW v_dup AS SELECT * FROM "
            "(SELECT id, g, ROW_NUMBER() OVER (PARTITION BY g ORDER BY id) AS rn FROM t) q "
            "JOIN u ON q.id = u.id;"
        )
        unnamed_sql = (
            "CREATE VIEW v_unnamed AS SELECT * FROM "
            "(SELECT id + 1, ROW_NUMBER() OVER (PARTITION BY g ORDER BY id) AS rn FROM t) q;"
        )
        for dial in (Dialect.POSTGRES, Dialect.MYSQL, Dialect.SQLITE):
            with self.subTest(dialect=dial.value, kind="duplicate"):
                with self.assertRaises(UnsupportedMaterializedViewError):
                    generate_materialized_view(schema_ddl, dup_sql, dialect=dial, ignore_limitations=True)
            with self.subTest(dialect=dial.value, kind="unnamed"):
                with self.assertRaises(UnsupportedMaterializedViewError):
                    generate_materialized_view(schema_ddl, unnamed_sql, dialect=dial, ignore_limitations=True)
            with self.subTest(dialect=dial.value, kind="simple_derived_duplicate"):
                with self.assertRaises(UnsupportedMaterializedViewError):
                    generate_materialized_view(
                        schema_ddl,
                        "CREATE VIEW v_sdup AS SELECT * FROM (SELECT id, id FROM t) q;",
                        dialect=dial,
                        ignore_limitations=True,
                    )
        # PostgreSQL duplicate unaliased calls in simple derived * and * EXCLUDE are refused cleanly.
        for bad_sql in (
            "CREATE VIEW v_dup_fn AS SELECT * FROM (SELECT id, COALESCE(g, 0), COALESCE(v, 0) FROM t) q;",
            "CREATE VIEW v_excl AS SELECT * EXCLUDE (v) FROM (SELECT id, g, v, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t) q;",
        ):
            with self.subTest(bad_sql=bad_sql):
                with self.assertRaises(UnsupportedMaterializedViewError):
                    generate_materialized_view(schema_ddl, bad_sql, dialect=Dialect.POSTGRES, ignore_limitations=True)

    def test_select_star_adversarial_edge_cases_and_indexes(self) -> None:
        from matview.logical_ir import ViewIndexSpec

        schema_ddl = (
            "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL);"
            "CREATE TABLE u (id BIGINT PRIMARY KEY, g INT NOT NULL, f REAL, label TEXT NOT NULL);"
            "CREATE TABLE p (id INT PRIMARY KEY, val INT NOT NULL);"
            'CREATE TABLE tc ("ID" INT PRIMARY KEY, "id" INT NOT NULL, v INT);'
        )
        # 1. User indexes validate against AST-expanded columns for * and qual.*.
        p_idx1 = generate_materialized_view(
            schema_ddl,
            "CREATE VIEW vi1 AS SELECT * FROM (SELECT id, g, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t) q;",
            dialect=Dialect.POSTGRES,
            indexes=(ViewIndexSpec(columns=("rn",), name="idx_rn"),),
        )
        self.assertTrue(any("idx_rn" in d and "(rn)" in d for d in p_idx1.index_ddls))
        p_idx2 = generate_materialized_view(
            schema_ddl,
            "CREATE VIEW vi2 AS SELECT q.*, q.v * 2 AS v2 FROM (SELECT id, g, v, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t) q;",
            dialect=Dialect.POSTGRES,
            indexes=(ViewIndexSpec(columns=("id",), name="idx_id"),),
        )
        self.assertTrue(any("idx_id" in d and "(id)" in d for d in p_idx2.index_ddls))
        with self.assertRaises(ValueError):
            generate_materialized_view(
                schema_ddl,
                "CREATE VIEW vi3 AS SELECT * FROM (SELECT id, g AS x, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t) q;",
                dialect=Dialect.POSTGRES,
                indexes=(ViewIndexSpec(columns=("g",), name="idx_bad"),),
            )

        # 2. Nested subquery expression evaluates in its defining scope (v + 0.5 -> NUMERIC, so v2 is NUMERIC).
        p_nest_expr = generate_materialized_view(
            schema_ddl,
            "CREATE VIEW vn4 AS SELECT * FROM "
            "(SELECT sub1.*, sub1.v * 2 AS v2 FROM (SELECT id, v + 0.5 AS v, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t) sub1) sub2;",
            dialect=Dialect.POSTGRES,
        )
        self.assertIn("v2 NUMERIC", p_nest_expr.backing_table_ddl)

        # 3. Inner CTE shadowing outer CTE name does not clobber outer CTE column types.
        p_shadow = generate_materialized_view(
            schema_ddl,
            "CREATE VIEW vsc AS WITH c AS (SELECT id, v + 0.5 AS x, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t) "
            "SELECT c.*, s.id AS sid FROM c JOIN (WITH c AS (SELECT id, 1 AS x FROM u) SELECT * FROM c) s ON c.id = s.id;",
            dialect=Dialect.POSTGRES,
        )
        self.assertIn("x NUMERIC", p_shadow.backing_table_ddl)

        # 4. Schema-qualified table `public.p` is not hidden by CTE `p` in referenced_tables / triggers.
        p_sch = generate_materialized_view(
            schema_ddl,
            "CREATE VIEW vcsbw AS WITH p AS (SELECT id, label, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM u) SELECT * FROM public.p;",
            dialect=Dialect.POSTGRES,
        )
        self.assertIn("p", [t.lower() for t in p_sch.view_spec.referenced_tables])
        self.assertTrue(any("__p_" in tn.lower() for tn in p_sch.trigger_names))

        # 5. Set-op arm 1+ unnamed expression and duplicate column name still widen types.
        p_u_unnamed = generate_materialized_view(
            schema_ddl,
            "CREATE VIEW vu3 AS SELECT * FROM (SELECT id, v AS x, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t) q1 "
            "UNION ALL SELECT * FROM (SELECT id, f + 0.5, ROW_NUMBER() OVER (ORDER BY id) FROM u) q2;",
            dialect=Dialect.POSTGRES,
        )
        self.assertIn("x DOUBLE PRECISION", p_u_unnamed.backing_table_ddl)
        p_u_dup = generate_materialized_view(
            schema_ddl,
            "CREATE VIEW vu4 AS SELECT * FROM (SELECT id, v AS x, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t) q1 "
            "UNION ALL SELECT * FROM (SELECT id, f, id FROM u) q2;",
            dialect=Dialect.POSTGRES,
        )
        self.assertIn("x REAL", p_u_dup.backing_table_ddl)

        # 6. RIGHT JOIN ... USING widens coalesced column type across both sides (SMALLINT vs BIGINT -> BIGINT).
        p_rusing = generate_materialized_view(
            schema_ddl,
            "CREATE VIEW vrj AS SELECT * FROM "
            "(SELECT CAST(id AS SMALLINT) AS id, v, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t) q1 "
            "RIGHT JOIN u USING (id);",
            dialect=Dialect.POSTGRES,
        )
        self.assertIn("id BIGINT", p_rusing.backing_table_ddl)

        # 7. DISTINCT ON (...) *, nested WHERE IN (UNION ALL), unused set-op CTE, WITH RECURSIVE,
        #    and PostgreSQL quoted mixed-case identifiers all expand cleanly.
        p_don = generate_materialized_view(
            schema_ddl,
            "CREATE VIEW vdon AS SELECT DISTINCT ON (g) * FROM "
            "(SELECT id, g, v, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t) q ORDER BY g, id;",
            dialect=Dialect.POSTGRES,
        )
        self.assertIn("rn BIGINT", p_don.backing_table_ddl)
        p_win = generate_materialized_view(
            schema_ddl,
            "CREATE VIEW vu5 AS SELECT * FROM (SELECT id, g, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t "
            "WHERE id IN (SELECT id FROM t UNION ALL SELECT id FROM u)) q;",
            dialect=Dialect.POSTGRES,
        )
        self.assertIn("rn BIGINT", p_win.backing_table_ddl)
        p_unused = generate_materialized_view(
            schema_ddl,
            "CREATE VIEW vu6 AS WITH unused AS (SELECT id FROM t UNION ALL SELECT id FROM u) "
            "SELECT * FROM (SELECT id, g, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t) q;",
            dialect=Dialect.POSTGRES,
        )
        self.assertIn("rn BIGINT", p_unused.backing_table_ddl)
        p_rec = generate_materialized_view(
            schema_ddl,
            "CREATE VIEW vrec AS WITH RECURSIVE cte AS ("
            "SELECT id, g, 1 AS lvl FROM t WHERE id = 1 UNION ALL "
            "SELECT c.id + 1, t.g, c.lvl + 1 FROM cte c JOIN t ON t.id = c.id + 1"
            ") SELECT *, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM cte;",
            dialect=Dialect.POSTGRES,
        )
        self.assertIn("rn BIGINT", p_rec.backing_table_ddl)
        p_mc = generate_materialized_view(
            schema_ddl,
            'CREATE VIEW vmc AS SELECT * FROM (SELECT "ID", "id", ROW_NUMBER() OVER (ORDER BY "ID") AS rn FROM tc) q;',
            dialect=Dialect.POSTGRES,
        )
        self.assertIn('"ID" INT', p_mc.backing_table_ddl)
        self.assertIn("id INT", p_mc.backing_table_ddl)

    def test_sqlite_live_select_star_window_subquery_and_cte_exact(self) -> None:
        ddl = (
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, v INTEGER NOT NULL);"
            "CREATE TABLE u (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, label TEXT NOT NULL);"
            "INSERT INTO t VALUES (1, 1, 10), (2, 1, 10), (3, 1, 20), (4, 2, 5);"
            "INSERT INTO u VALUES (1, 1, 'a'), (2, 1, 'b'), (3, 2, 'c'), (4, 2, 'd');"
        )
        queries = [
            ("v_sub", "SELECT * FROM (SELECT id, g, v, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v, id) AS rn FROM t) q"),
            ("v_cte", "WITH q AS (SELECT id, g, v, RANK() OVER (PARTITION BY g ORDER BY v) AS rk FROM t) SELECT * FROM q"),
            ("v_cte_ren", "WITH q(rid, grp, val, rn) AS (SELECT id, g, v, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v, id) FROM t) SELECT * FROM q"),
            ("v_chain", "WITH c1 AS (SELECT id, g, v, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v, id) AS rn FROM t), c2 AS (SELECT * FROM c1) SELECT * FROM c2"),
            ("v_qstar", "SELECT q.*, q.v * 2 AS v2 FROM (SELECT id, g, v, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v, id) AS rn FROM t) q"),
            ("v_using", "SELECT * FROM (SELECT id, g, v, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v, id) AS rn FROM t) q JOIN u USING (id, g)"),
        ]
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(ddl)
            conn.commit()
            mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
            for vn, q in queries:
                plan = mgr.register_view(f"CREATE VIEW {vn} AS {q};")
                self.assertEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC, vn)
            for dml in (
                None,
                "INSERT INTO t VALUES (5, 1, 15)",
                "INSERT INTO u VALUES (5, 1, 'e')",
                "UPDATE t SET v = 1 WHERE id = 3",
                "DELETE FROM t WHERE id = 2",
            ):
                if dml is not None:
                    conn.execute(dml)
                    conn.commit()
                for vn, q in queries:
                    self.assertEqual(
                        sorted(conn.execute(f"SELECT * FROM {vn}").fetchall()),
                        sorted(conn.execute(q).fetchall()),
                        (vn, dml),
                    )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

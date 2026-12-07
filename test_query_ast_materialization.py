#!/usr/bin/env python3
"""Differentially exercise generated SELECTs as maintained materialized views across native engines."""

from __future__ import annotations

import os
import random
import re
import sqlite3
import unittest
import urllib.parse
import uuid
import warnings
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from operator import eq, ge, gt, le, lt, ne
from typing import AbstractSet, Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Set, Tuple
import sqlglot
from sqlglot import exp as sqlglot_exp

from matview.diagnostics import DiagnosedRefusal
from matview_sync import (
    DEFAULT_OBJECT_PREFIX,
    Dialect,
    EngineLimitationError,
    EngineLimitationWarning,
    EngineSubdialect,
    MaterializedViewManager,
    UnsupportedMaterializedViewError,
    detect_engine_version,
    generate_materialized_view,
    parse_engine_version,
)
from matview.dialects.mysql import guard_mysql_quantified_comparisons
from matview.sql_frontend import _spell_sqlite_in_relation, parse_sql_ast
from test_matview_sync import (
    DifferentialSQLFuzzer,
    NumericTolerance,
    VariableSchemaDifferentialFuzzer,
    _query_column_tolerances,
    _register_sqlite_compat_udfs,
    _rows_equal,
    engine_independent,
)
from test_query_ast_fuzzer import GeneratedQuery, SchemaAwareSelectFuzzer


def _dbapi_description_field(column_descriptor: Any, field_name: str, index: int) -> Any:
    """Extract a named or indexed field from a DB-API cursor.description column tuple/object."""
    if hasattr(column_descriptor, field_name):
        return getattr(column_descriptor, field_name)
    if isinstance(column_descriptor, (tuple, list)) and len(column_descriptor) > index:
        return column_descriptor[index]
    return None


def _is_expression_column_name(name: str) -> bool:
    """Check whether a column name represents an expression or compiler-assigned auto-alias."""
    return any(ch in name for ch in "()*,+-/% ") or name.lower().startswith("col_") or name.lower().startswith("__matview_")


def _result_description_mismatches(
    mv_description: Optional[Sequence[Any]],
    live_description: Optional[Sequence[Any]],
) -> list[str]:
    """Compare result column metadata and types where exposed by DB-API cursor.description.

    SQLite's DB-API driver does not expose result type codes (reporting None), so unavailable
    type codes are deliberately skipped. When both sides expose a type code or field, however,
    it must match. Column count must always match exactly.
    """
    if mv_description is None or live_description is None:
        return []
    if len(mv_description) != len(live_description):
        return [
            f"column count differs (materialized={len(mv_description)}, live={len(live_description)})"
        ]

    mismatches: list[str] = []
    # Compare semantic identity/type/scale fields; exclude PEP 249 `precision`
    # (index 4) because MySQL/PyMySQL populates it from wire-protocol display width
    # (e.g. BIGINT=20 vs COUNT(*)=21, DOUBLE=22 vs SUM/AVG=23) or widened DECIMAL(65, s).
    fields = (
        ("name", 0),
        ("type_code", 1),
        ("scale", 5),
    )
    for index, (mv_column, live_column) in enumerate(
        zip(mv_description, live_description)
    ):
        for field_name, tuple_index in fields:
            mv_value = _dbapi_description_field(mv_column, field_name, tuple_index)
            live_value = _dbapi_description_field(live_column, field_name, tuple_index)
            if mv_value is None or live_value is None:
                continue

            if field_name == "name":
                mv_s = str(mv_value).strip().lower()
                live_s = str(live_value).strip().lower()
                if mv_s != live_s:
                    if not (_is_expression_column_name(mv_s) or _is_expression_column_name(live_s)):
                        mismatches.append(
                            f"column {index} {field_name} differs (materialized={mv_value!r}, live={live_value!r})"
                        )
            elif mv_value != live_value:
                mismatches.append(
                    f"column {index} {field_name} differs (materialized={mv_value!r}, live={live_value!r})"
                )
    return mismatches


def _assert_rows_match(
    actual: Sequence[Sequence[Any]],
    expected: Sequence[Sequence[Any]],
    select_sql: str,
    context: str = "",
    *,
    native_statistics: bool = False,
) -> None:
    """Compare materialized view rows against live query rows exactly (the
    only inferred budget is VAR/STDDEV on SQLite, see test_matview_sync)."""
    column_policies = _query_column_tolerances(select_sql, native_statistics=native_statistics)
    if not _rows_equal(actual, expected, column_tolerances=column_policies):
        raise AssertionError(
            f"[{context}] Materialized view rows do not match live query!\n"
            f"  Query: {select_sql}\n"
            f"  Actual MV ({len(actual)} rows):   {list(actual)[:10]}\n"
            f"  Expected Live ({len(expected)} rows): {list(expected)[:10]}"
        )


class QueryASTMaterializedViewTests(unittest.TestCase):
    def test_generated_selects_match_materialized_views_through_dml(self) -> None:
        """Native SQLite differential execution for recursive query AST materialization."""
        supported = 0
        explicitly_limited = 0
        refused_by_default = 0
        dml_transitions = 0
        observed_features: set[str] = set()
        ast_signatures: set[tuple[Any, ...]] = set()

        for schema_seed in range(8):
            schema, _, seed_sql, mutations, _ = (
                DifferentialSQLFuzzer.generate_variable_schema_scenario(
                    schema_seed, scenario_idx=1, dialect=Dialect.SQLITE
                )
            )
            for query_index in range(4):
                conn = sqlite3.connect(":memory:")
                try:
                    conn.execute("PRAGMA foreign_keys = ON;")
                    _register_sqlite_compat_udfs(conn)
                    conn.executescript(schema)
                    for statement in seed_sql:
                        conn.execute(statement)
                    conn.commit()

                    generated = SchemaAwareSelectFuzzer(
                        schema_seed * 1009 + query_index
                    ).generate(conn, dialect=Dialect.SQLITE)
                    observed_features.update(generated.features)
                    ast_signatures.add(generated.shape)
                    view_name = f"ast_mv_{schema_seed}_{query_index}"
                    view_sql = f"CREATE VIEW {view_name} AS {generated.sql};"
                    manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE)

                    try:
                        try:
                            plan = manager.register_view(view_sql, ignore_limitations=False)
                        except DiagnosedRefusal as refusal:
                            # Default contract: a plan-dependent float aggregate
                            # (SUM/AVG/TOTAL not provably INTEGER, VAR/STDDEV) is
                            # refused; the per-code opt-in keeps the previous
                            # maintenance, still compared exactly below.
                            self.assertEqual(
                                refusal.diagnostic.code, "FLOAT_PLAN_DEPENDENT_REFUSED", str(refusal)
                            )
                            refused_by_default += 1
                            plan = manager.register_view(
                                view_sql,
                                ignore_limitations=False,
                                accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"],
                            )
                    except EngineLimitationError as exc:
                        codes = {lim.code for lim in exc.limitations}
                        self.assertTrue(
                            codes and all(codes),
                            f"unsupported generated plan lacked stable limitation codes: {exc}",
                        )
                        explicitly_limited += 1
                        continue

                    supported += 1

                    def assert_matches(stage: str) -> None:
                        c_mv = conn.execute(f"SELECT * FROM {plan.db_view_name}")
                        mv_desc = c_mv.description
                        actual = c_mv.fetchall()

                        c_live = conn.execute(generated.sql)
                        live_desc = c_live.description
                        expected = c_live.fetchall()

                        metadata_diffs = _result_description_mismatches(mv_desc, live_desc)
                        self.assertFalse(
                            metadata_diffs,
                            f"metadata mismatch at {stage}: {'; '.join(metadata_diffs)}; "
                            f"seed={schema_seed}, query={query_index}, SQL={generated.sql!r}",
                        )
                        _assert_rows_match(
                            actual,
                            expected,
                            generated.sql,
                            context=f"sqlite:{schema_seed}:{query_index}:{stage}",
                        )

                    assert_matches("initial population")
                    for mutation_index, (_, statement) in enumerate(mutations):
                        conn.execute(statement)
                        conn.commit()
                        assert_matches(f"mutation {mutation_index}: {statement}")
                        dml_transitions += 1
                finally:
                    conn.close()

        self.assertGreater(supported, 0, "no generated SELECT was tested as a materialized view")
        self.assertEqual(supported + explicitly_limited, 8 * 4)
        self.assertTrue(observed_features)
        self.assertTrue(ast_signatures)
        print(
            f"[NATIVE ENGINE: SQLITE] supported={supported}, explicitly_limited={explicitly_limited}, "
            f"float_refused_by_default={refused_by_default}, "
            f"ast_signatures={len(ast_signatures)}, dml_transitions={dml_transitions}, "
            f"features={','.join(sorted(observed_features))}"
        )

    def _connect_native(self, dialect: Dialect, dsn: str):
        """Open a live connection to PostgreSQL or MySQL with autocommit and standard settings."""
        parsed = urllib.parse.urlparse(dsn if "://" in dsn else f"{dialect.value}://{dsn}")
        if dialect == Dialect.POSTGRES:
            try:
                import psycopg2
                conn = psycopg2.connect(dsn)
            except ImportError:
                import psycopg
                conn = psycopg.connect(dsn)
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("SET synchronous_commit = OFF;")
            return conn

        import pymysql
        conn = pymysql.connect(
            host=parsed.hostname or "127.0.0.1",
            port=parsed.port or 3306,
            user=parsed.username or "root",
            password=parsed.password or "",
            database=parsed.path.lstrip("/") or None,
            autocommit=True,
        )
        with conn.cursor() as cur:
            cur.execute("SET SESSION collation_connection = @@collation_database;")
            cur.execute(
                "SET SESSION sql_mode = CONCAT_WS(',', REPLACE(@@SESSION.sql_mode, 'ONLY_FULL_GROUP_BY', ''), 'PIPES_AS_CONCAT', 'ANSI_QUOTES');"
            )
        return conn

    def _run_native_query_ast_suite(self, dialect: Dialect, dsn: str) -> None:
        """Exercise generated variable schemas and recursive SELECT ASTs on a live database."""
        conn = self._connect_native(dialect, dsn)
        version_info = detect_engine_version(conn, hint_dialect=dialect)
        engine_label = f"native {version_info.label} ({version_info.raw_version})"

        suffix = uuid.uuid4().hex[:8]
        pg_root_schema = f"ast_pg_{suffix}"
        supported = 0
        limitation_rejected = 0
        dml_transitions = 0
        observed_features: set[str] = set()
        ast_signatures: set[tuple[Any, ...]] = set()

        num_schemas = 4
        num_queries = 2
        mutations_count = 8

        try:
            cur = conn.cursor()
            orig_mysql_db: Optional[str] = None
            if dialect == Dialect.POSTGRES:
                cur.execute(f'CREATE SCHEMA "{pg_root_schema}";')
                cur.execute(f'SET search_path TO "{pg_root_schema}";')
            elif dialect == Dialect.MYSQL:
                cur.execute("SELECT DATABASE();")
                row = cur.fetchone()
                orig_mysql_db = str(row[0]) if row and row[0] else None

            for schema_seed in range(num_schemas):
                schema, _, seed_sql, mutations, _ = (
                    DifferentialSQLFuzzer.generate_variable_schema_scenario(
                        seed=schema_seed,
                        scenario_idx=schema_seed + 1,
                        dialect=dialect,
                        mutations_count=mutations_count,
                    )
                )

                for query_index in range(num_queries):
                    query_pg_schema = f"{pg_root_schema}_{schema_seed}_{query_index}"
                    query_mysql_db = f"ast_mysql_{suffix}_{schema_seed}_{query_index}"
                    manager: Optional[MaterializedViewManager] = None
                    plan: Any = None

                    try:
                        if dialect == Dialect.POSTGRES:
                            cur.execute(f'CREATE SCHEMA "{query_pg_schema}";')
                            cur.execute(f'SET search_path TO "{query_pg_schema}";')
                        elif dialect == Dialect.MYSQL:
                            cur.execute(
                                f"CREATE DATABASE `{query_mysql_db}` "
                                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"
                            )
                            cur.execute(f"USE `{query_mysql_db}`;")

                        # Execute base table DDL and seed statements
                        for stmt in [s.strip() for s in schema.split(";") if s.strip()]:
                            cur.execute(stmt + ";")
                        for stmt in seed_sql:
                            cur.execute(stmt)

                        generated = SchemaAwareSelectFuzzer(
                            schema_seed * 1009 + query_index
                        ).generate(conn, dialect=dialect)
                        observed_features.update(generated.features)
                        ast_signatures.add(generated.shape)

                        view_name = f"ast_mv_{schema_seed}_{query_index}"
                        view_sql = f"CREATE VIEW {view_name} AS {generated.sql};"
                        manager = MaterializedViewManager(conn, dialect=dialect)

                        # Step 1: Attempt compilation with default limitation enforcement
                        try:
                            plan = manager.register_view(view_sql, ignore_limitations=False)
                        except EngineLimitationError as exc:
                            codes = {lim.code for lim in exc.limitations}
                            self.assertTrue(
                                codes and all(codes),
                                f"unsupported {dialect.value} plan lacked stable limitation codes: {exc}",
                            )
                            # On MySQL-family engines: if the only limitations are base-table trigger limitations
                            # (MYSQL_NO_TRUNCATE_TRIGGER, MYSQL_FK_CASCADE_NO_TRIGGER), verify default rejection
                            # first, then recompile with ignore_limitations=True and assert EngineLimitationWarning.
                            if dialect == Dialect.MYSQL and codes.issubset({
                                "MYSQL_NO_TRUNCATE_TRIGGER", "MYSQL_FK_CASCADE_NO_TRIGGER"
                            }):
                                with warnings.catch_warnings(record=True) as emitted:
                                    warnings.simplefilter("always", EngineLimitationWarning)
                                    plan = manager.register_view(view_sql, ignore_limitations=True)
                                lim_warnings = [
                                    w for w in emitted if issubclass(w.category, EngineLimitationWarning)
                                ]
                                self.assertGreaterEqual(
                                    len(lim_warnings), 1,
                                    f"MySQL limitation override for {codes} did not emit EngineLimitationWarning",
                                )
                                warn_text = " ".join(str(w.message) for w in lim_warnings)
                                for code in codes:
                                    self.assertIn(code, warn_text)
                            else:
                                limitation_rejected += 1
                                continue

                        supported += 1

                        def assert_matches(stage: str) -> None:
                            cur.execute(f"SELECT * FROM {plan.db_view_name}")
                            mv_desc = cur.description
                            actual = cur.fetchall()

                            cur.execute(generated.sql)
                            live_desc = cur.description
                            expected = cur.fetchall()

                            metadata_diffs = _result_description_mismatches(mv_desc, live_desc)
                            self.assertFalse(
                                metadata_diffs,
                                f"[{dialect.value}] metadata mismatch at {stage}: {'; '.join(metadata_diffs)}; "
                                f"seed={schema_seed}, query={query_index}, SQL={generated.sql!r}",
                            )
                            _assert_rows_match(
                                actual,
                                expected,
                                generated.sql,
                                context=f"{dialect.value}:{schema_seed}:{query_index}:{stage}",
                                native_statistics=dialect in (Dialect.POSTGRES, Dialect.MYSQL),
                            )

                        assert_matches("initial population")
                        for mutation_index, (_, statement) in enumerate(mutations):
                            cur.execute(statement)
                            assert_matches(f"mutation {mutation_index}: {statement}")
                            dml_transitions += 1

                    finally:
                        if dialect == Dialect.POSTGRES:
                            cur.execute(f'SET search_path TO "{pg_root_schema}";')
                            cur.execute(f'DROP SCHEMA IF EXISTS "{query_pg_schema}" CASCADE;')
                        elif dialect == Dialect.MYSQL:
                            if manager is not None and plan is not None:
                                try:
                                    manager.drop_view(plan.view_name)
                                except Exception:
                                    pass
                            try:
                                if orig_mysql_db:
                                    cur.execute(f"USE `{orig_mysql_db}`;")
                                cur.execute(f"DROP DATABASE IF EXISTS `{query_mysql_db}`;")
                            except Exception:
                                pass

        finally:
            try:
                cur = conn.cursor()
                if dialect == Dialect.POSTGRES:
                    cur.execute("SET search_path TO public;")
                    cur.execute(f'DROP SCHEMA IF EXISTS "{pg_root_schema}" CASCADE;')
                elif dialect == Dialect.MYSQL and orig_mysql_db:
                    cur.execute(f"USE `{orig_mysql_db}`;")
            except Exception:
                pass
            conn.close()

        self.assertGreater(supported, 0, f"no generated SELECT was tested as a materialized view on {dialect.value}")
        self.assertEqual(supported + limitation_rejected, num_schemas * num_queries)
        self.assertTrue(ast_signatures)
        print(
            f"[NATIVE ENGINE: {dialect.value.upper()}] engine={engine_label}, "
            f"supported={supported}, limitation_rejected={limitation_rejected}, "
            f"ast_signatures={len(ast_signatures)}, dml_transitions={dml_transitions}, "
            f"features={','.join(sorted(observed_features))}"
        )

    def test_native_postgres_generated_selects_match_materialized_views_through_dml(self) -> None:
        """Native PostgreSQL differential execution for recursive query AST materialization."""
        dsn = os.environ.get("POSTGRES_DSN")
        if not dsn:
            self.skipTest("POSTGRES_DSN is not set; native PostgreSQL test only")
        self._run_native_query_ast_suite(Dialect.POSTGRES, dsn)

    def test_native_mysql_generated_selects_match_materialized_views_through_dml(self) -> None:
        """Native MySQL/MariaDB differential execution for recursive query AST materialization."""
        dsn = os.environ.get("MYSQL_DSN")
        if not dsn:
            self.skipTest("MYSQL_DSN is not set; native MySQL/MariaDB test only")
        self._run_native_query_ast_suite(Dialect.MYSQL, dsn)

    def test_deterministic_variable_schema_scenario_generation_across_dialects(self) -> None:
        """Verify scenario generation and compilation across SQLite, PostgreSQL, and MySQL dialects."""
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            schema, _, seed_sql, mutations, shape = (
                DifferentialSQLFuzzer.generate_variable_schema_scenario(
                    seed=42, scenario_idx=1, dialect=dialect, mutations_count=6
                )
            )
            self.assertTrue(schema)
            self.assertTrue(seed_sql)
            self.assertGreater(len(mutations), 0)
            self.assertIn("topology", shape)

            # Check dialect-appropriate column types and upsert syntax
            if dialect == Dialect.POSTGRES:
                self.assertTrue(any(t in schema for t in ["DOUBLE PRECISION", "NUMERIC", "INTEGER", "BIGINT"]))
                self.assertTrue(any("ON CONFLICT" in m[1] for m in mutations))
            elif dialect == Dialect.MYSQL:
                self.assertTrue(any(t in schema for t in ["DOUBLE", "DECIMAL", "INTEGER", "BIGINT"]))
                self.assertTrue(any("ON DUPLICATE KEY UPDATE" in m[1] for m in mutations))
            else:
                self.assertTrue(any("ON CONFLICT" in m[1] for m in mutations))

            # Verify SchemaAwareSelectFuzzer generates valid SQL for this dialect
            fuzzer = SchemaAwareSelectFuzzer(12345)
            query = fuzzer.generate(
                tables=["vs1_t0", "vs1_t1"],
                foreign_keys=[("vs1_t1", "parent_0_id", "vs1_t0")],
                dialect=dialect,
            )
            self.assertTrue(query.sql.startswith("SELECT") or query.sql.startswith("WITH"))
            self.assertTrue(query.features)
            self.assertTrue(query.shape)
            if dialect == Dialect.MYSQL:
                self.assertIn("`vs1_t", query.sql)
            else:
                self.assertIn('"vs1_t', query.sql)

    def test_deterministic_limitation_enforcement_and_override_contract(self) -> None:
        """Verify default limitation rejection and explicit warning emission on MySQL-family overrides."""
        schema_my, _, _, _, _ = (
            DifferentialSQLFuzzer.generate_variable_schema_scenario(
                seed=0, scenario_idx=1, dialect=Dialect.MYSQL
            )
        )
        fuzzer = SchemaAwareSelectFuzzer(0)
        query = fuzzer.generate(
            tables=["vs1_t0", "vs1_t1", "vs1_t2"],
            foreign_keys=[("vs1_t1", "parent_0_id", "vs1_t0"), ("vs1_t2", "ref_1_id", "vs1_t1")],
            dialect=Dialect.MYSQL,
        )
        view_sql = f"CREATE VIEW v_test_lim AS {query.sql};"

        # Default compilation must reject base-table trigger limitations
        with self.assertRaises(EngineLimitationError) as ctx:
            generate_materialized_view(
                schema_my, view_sql, dialect=Dialect.MYSQL, ignore_limitations=False
            )
        codes = {lim.code for lim in ctx.exception.limitations}
        self.assertTrue(codes)
        self.assertTrue(codes.issubset({"MYSQL_NO_TRUNCATE_TRIGGER", "MYSQL_FK_CASCADE_NO_TRIGGER"}))

        # Explicit override must emit EngineLimitationWarning with the codes
        with warnings.catch_warnings(record=True) as emitted:
            warnings.simplefilter("always", EngineLimitationWarning)
            plan = generate_materialized_view(
                schema_my, view_sql, dialect=Dialect.MYSQL, ignore_limitations=True
            )
            self.assertIsNotNone(plan)
            lim_warnings = [w for w in emitted if issubclass(w.category, EngineLimitationWarning)]
            self.assertGreaterEqual(len(lim_warnings), 1)
            warn_msg = " ".join(str(w.message) for w in lim_warnings)
            for code in codes:
                self.assertIn(code, warn_msg)

    def test_deterministic_result_description_and_row_matching_oracle(self) -> None:
        """Verify DB-API description matching and exact/tolerant row multiset verification."""
        # 1. Matching columns with exact metadata
        desc_a = (("id", 23, None, None, 10, 0, None), ("val", 701, None, None, None, None, None))
        desc_b = (("id", 23, None, None, 10, 0, None), ("val", 701, None, None, None, None, None))
        self.assertEqual(_result_description_mismatches(desc_a, desc_b), [])

        # 2. SQLite-style None type codes pass when column count matches
        desc_lite_a = (("id", None, None, None, None, None, None),)
        desc_lite_b = (("id", None, None, None, None, None, None),)
        self.assertEqual(_result_description_mismatches(desc_lite_a, desc_lite_b), [])

        # 3. Mismatches detected
        desc_diff_count = (("id", 23, None, None, 10, 0, None),)
        self.assertTrue(_result_description_mismatches(desc_a, desc_diff_count))

        desc_diff_type = (("id", 23, None, None, 10, 0, None), ("val", 1700, None, None, None, None, None))
        self.assertTrue(_result_description_mismatches(desc_a, desc_diff_type))

        desc_diff_name = (("other_id", 23, None, None, 10, 0, None), ("val", 701, None, None, None, None, None))
        self.assertTrue(_result_description_mismatches(desc_a, desc_diff_name))

        # 4. Row matching oracle: exact integers
        _assert_rows_match([(1, 10), (2, 20)], [(2, 20), (1, 10)], "SELECT id, qty FROM t")
        with self.assertRaises(AssertionError):
            _assert_rows_match([(1, 10)], [(1, 11)], "SELECT id, qty FROM t")

        # 5. Row matching oracle: floating aggregates are exact (no budget)
        _assert_rows_match([(1, 10.0)], [(1, 10.0)], "SELECT id, AVG(amount) FROM t GROUP BY id")
        with self.assertRaises(AssertionError):
            _assert_rows_match(
                [(1, 10.000000000001)], [(1, 10.0)],
                "SELECT id, AVG(amount) FROM t GROUP BY id",
            )

    def test_deterministic_schema_introspection_across_dialects(self) -> None:
        """Verify SchemaAwareSelectFuzzer introspection and AST generation across simulated schemas."""
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE vs1_t0 (id INTEGER PRIMARY KEY, label TEXT, qty INTEGER, amount REAL);")
            conn.execute(
                "CREATE TABLE vs1_t1 (id INTEGER PRIMARY KEY, parent_0_id INTEGER REFERENCES vs1_t0(id), "
                "label TEXT, qty INTEGER, amount REAL);"
            )
            tables, fks = SchemaAwareSelectFuzzer._schema(conn)
            self.assertEqual(tables, ["vs1_t0", "vs1_t1"])
            self.assertEqual(len(fks), 1)
            self.assertEqual(fks[0][0], "vs1_t1")
            self.assertEqual(fks[0][1], "parent_0_id")
            self.assertEqual(fks[0][2], "vs1_t0")

            query = SchemaAwareSelectFuzzer(777).generate(conn)
            self.assertTrue(query.sql)
            self.assertTrue(query.features)
        finally:
            conn.close()

    def test_schema_introspection_filters_views_and_grouped_order_by(self) -> None:
        """Ensure _schema excludes views/LIKE wildcards and grouped ORDER BY avoids ungrouped id."""
        for dialect, version_str in (
            (Dialect.POSTGRES, "PostgreSQL 18.1"),
            (Dialect.MYSQL, "8.4.4-MySQL"),
        ):
            executed: list[str] = []

            class _FakeCursor:
                def execute(self, sql: str) -> None:
                    executed.append(sql)
                    self._last = sql

                def fetchall(self):
                    sql_up = self._last.upper()
                    if "VERSION()" in sql_up:
                        return [(version_str,)]
                    if "INFORMATION_SCHEMA.TABLES" in sql_up:
                        return [("vs1_t0",), ("vs1_t1",)]
                    return []

                def fetchone(self):
                    rows = self.fetchall()
                    return rows[0] if rows else None

                def close(self) -> None:
                    pass

            class _FakeConn:
                def cursor(self):
                    return _FakeCursor()

            tables, _ = SchemaAwareSelectFuzzer._schema(_FakeConn())
            self.assertEqual(tables, ["vs1_t0", "vs1_t1"])
            table_queries = [q for q in executed if "information_schema.tables" in q.lower()]
            self.assertEqual(len(table_queries), 1, f"expected table lookup query for {dialect}")
            self.assertIn("BASE TABLE", table_queries[0])
            self.assertIn("vs%#_t%", table_queries[0])
            self.assertIn("ESCAPE '#'", table_queries[0])

        for seed in range(64):
            for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
                q = SchemaAwareSelectFuzzer(seed).generate(
                    tables=["vs1_t0", "vs1_t1"],
                    foreign_keys=[("vs1_t1", "parent_0_id", "vs1_t0")],
                    dialect=dialect,
                )
                if "group_by" in q.features:
                    # Top-level grouped query must not reference ungrouped `id` in ORDER BY.
                    order_idx = q.sql.rfind("ORDER BY ")
                    if order_idx != -1:
                        self.assertNotIn("id", q.sql[order_idx:].lower(), q.sql)

    def test_mariadb_nested_case_int_branch_preserves_int_type(self) -> None:
        """MariaDB returns INT (not BIGINT) for nested CASE combining INT columns and small int literals."""
        schema = "CREATE TABLE t (id INT PRIMARY KEY, qty INT);"
        view = "CREATE VIEW v_case AS SELECT id, (CASE WHEN qty IS NULL THEN 1 ELSE (CASE WHEN qty IS NULL THEN 4 ELSE qty END) END) AS qv FROM t;"
        p_maria = generate_materialized_view(
            schema, view, dialect=Dialect.MYSQL, engine_version=parse_engine_version("mariadb-12.3"), ignore_limitations=True
        )
        self.assertRegex(p_maria.backing_table_ddl, r"(?i)[`\"]?qv[`\"]?\s+INT\b")
        p_mysql = generate_materialized_view(
            schema, view, dialect=Dialect.MYSQL, engine_version=parse_engine_version("mysql-8.4"), ignore_limitations=True
        )
        self.assertRegex(p_mysql.backing_table_ddl, r"(?i)[`\"]?qv[`\"]?\s+BIGINT\b")


# --- Membership predicates over generated subqueries ---------------------------
#
# ``lhs [NOT] IN (subquery)``, the quantified comparisons, and SQLite's
# ``lhs [NOT] IN table``. Every view is compared exactly with its own SELECT
# after each transition, which empties, refills and NULLs the subqueries' tables:
# the answer for a NULL left side depends on whether the subquery has rows.

_MEMBERSHIP_SUBQUERIES = {
    "plain": "SELECT v.g FROM v",
    "where": "SELECT v.g FROM v WHERE v.g < 3",
    "never": "SELECT v.g FROM v WHERE v.g > 100",
    "correlated": "SELECT v.g FROM v WHERE v.id = x.w",
    "join": "SELECT v.g FROM v JOIN u ON u.id = v.id",
    "left_join": "SELECT u.g FROM v LEFT JOIN u ON u.id = v.g",
    "derived": "SELECT d.g FROM (SELECT g FROM v WHERE id > 1) AS d",
    "group_having": "SELECT v.g FROM v GROUP BY v.g HAVING COUNT(*) > 1",
    "aggregate": "SELECT MAX(v.g) FROM v",
    # MariaDB answers a SUM or AVG left side wrongly against a DECIMAL-valued subquery: an
    # expression, or an aggregate (SUM and AVG yield DECIMAL), grouped or not.
    "decimal": "SELECT v.g + 0.0 FROM v",
    "sum_grouped": "SELECT SUM(v.g) FROM v GROUP BY v.id",
    "max_grouped": "SELECT MAX(v.g) FROM v GROUP BY v.id",
    "count_grouped": "SELECT COUNT(v.g) FROM v GROUP BY v.id",
    "distinct": "SELECT DISTINCT v.g FROM v",
    "union": "SELECT v.g FROM v UNION SELECT u.g FROM u",
    "union_all": "SELECT v.g FROM v WHERE v.id > 1 UNION ALL SELECT u.g FROM u WHERE u.g IS NULL",
    "except": "SELECT v.g FROM v EXCEPT SELECT u.g FROM u",
    "intersect": "SELECT v.g FROM v INTERSECT SELECT u.g FROM u",
    "nested": "SELECT v.g FROM v WHERE v.g NOT IN (SELECT u.g FROM u WHERE u.id > 1)",
    "cte": "WITH c AS (SELECT g FROM v) SELECT c.g FROM c",
}
_MEMBERSHIP_ROW_SUBQUERIES = {
    "row_plain": "SELECT v.g, v.id FROM v",
    "row_join": "SELECT u.g, v.g FROM u JOIN v ON v.id = u.id",
    "row_union": "SELECT v.g, v.id FROM v UNION SELECT u.g, u.id FROM u",
}
# SQLite's `IN name`: a table, a quoted/qualified spelling of it, a plain view.
_MEMBERSHIP_RELATIONS = {"table": "s1", "quoted": '"s1"', "qualified": "main.s1", "string": "'s1'", "view": "pv"}
_MEMBERSHIP_UNCORRELATED_LHS = "(SELECT MAX(u.g) FROM u)"
_MEMBERSHIP_INPUT_LHS = ("x.g", "x.w + x.g", "COALESCE(x.g, x.w)", "(x.g)", "NULL")
# Aggregates in subqueries: not inside the projection of an aggregated view.
_MEMBERSHIP_LHS = _MEMBERSHIP_INPUT_LHS + ("(SELECT MAX(u.g) FROM u WHERE u.id <= x.id)", _MEMBERSHIP_UNCORRELATED_LHS)
_MEMBERSHIP_ROW_LHS = ("(x.g, x.w)", "(x.g, NULL)", "(x.g, x.id)")
# Left sides over the rows of `GROUP BY x.w`, and of a single global group.
_MEMBERSHIP_GROUP_LHS = {
    "grouped": (
        ("MAX(x.g)", "SUM(x.g)", "COUNT(*)", "x.w", "x.w + 1", "x.w * 1.5", "-1", "NULL"),
        ("(MAX(x.g), x.w)", "(x.w, x.w + 1)"),
    ),
    "global": (("MAX(x.g)", "SUM(x.g)", "COUNT(*)", "MIN(x.w)", "1.5", "NULL"), ("(MAX(x.g), MIN(x.w))", "(1, NULL)")),
    # A HAVING tests aggregates: SUM and AVG (DECIMAL) are the left sides MariaDB answers by the subquery's type.
    "having": (("MAX(x.g)", "SUM(x.g)", "AVG(x.g)", "COUNT(*)"), ("(MAX(x.g), x.w)", "(x.w, x.w + 1)")),
    "global_having": (
        ("MAX(x.g)", "SUM(x.g)", "AVG(x.g)", "COUNT(*)", "MIN(x.w)"), ("(MAX(x.g), MIN(x.w))", "(1, NULL)"),
    ),
}
_MEMBERSHIP_OPERATORS = ("IN", "NOT IN", "= ANY", "<> ALL", "= SOME", "> ALL", "<= ANY")
_MEMBERSHIP_CONTEXTS = {
    "where": "SELECT x.id FROM x WHERE {p}",
    "where_not": "SELECT x.id FROM x WHERE NOT ({p})",
    "where_or": "SELECT x.id FROM x WHERE x.w = 1 OR {p}",
    "item": "SELECT x.id, {p} AS f FROM x",
    "case": "SELECT x.id, CASE WHEN {p} THEN 1 WHEN NOT ({p}) THEN 2 ELSE 3 END AS f FROM x",
    "group_where": "SELECT x.w, COUNT(*) AS n FROM x WHERE {p} GROUP BY x.w",
    "group_item": "SELECT x.w, COUNT(*) AS n, {a} AS f FROM x GROUP BY x.w",
    "having": "SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING NOT ({a})",
    "global_having": "SELECT COUNT(*) AS n FROM x HAVING NOT ({a})",
    "global": "SELECT COUNT(*) AS n, {a} AS f FROM x",
    "order": "SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w ORDER BY CASE WHEN {a} THEN 0 ELSE 1 END, x.w LIMIT 2",
    # Predicates over input rows, inside an aggregate's argument or beside a window.
    "group_argument": "SELECT x.w, COUNT(CASE WHEN {r} THEN 1 END) AS n FROM x GROUP BY x.w",
    "argument": "SELECT COUNT(CASE WHEN {r} THEN 1 END) AS n, MAX(CASE WHEN NOT ({r}) THEN x.id END) AS m FROM x",
    "window": "SELECT x.id, ROW_NUMBER() OVER (ORDER BY x.id) AS r, {p} AS f FROM x",
}
# Contexts with left sides of their own, for what MySQL 8.4 folds into a constant when the comparison does
# not depend on a scanned row (a one-row derived table, a table read by its primary key): there it kept its
# answer across trigger executions. (template, left sides, whether the subquery must not aggregate, whether
# `guard_mysql_quantified_comparisons` has to keep the comparison fresh: its table may be const.) The
# scanned ones differ from the const ones only by where the tables are tied to a value.
_MEMBERSHIP_LHS_CONTEXTS = {
    "scanned_where": ("SELECT x.id FROM x WHERE {p}", ("x.g", "g", "x.w + g", "COALESCE(x.g, w)", "(x.g)"), False, False),
    "scanned_not": ("SELECT id FROM x WHERE NOT ({p})", ("g", "x.w"), False, False),
    "scanned_on": ("SELECT x.id, u.id AS k FROM x JOIN u ON u.g <= x.g AND {p}", ("x.g", "u.g"), False, False),
    "scanned_having": ("SELECT w, COUNT(*) AS n FROM x GROUP BY w HAVING {p}", ("w", "x.w + 1", "x.w * 1.5"), True, False),
    "scanned_having_filter": (
        "SELECT x.w, COUNT(*) AS n FROM x WHERE x.id > 0 GROUP BY x.w HAVING {p}", ("x.w", "w"), True, False,
    ),
    "free_literal": ("SELECT x.id FROM x WHERE {p}", ("3", "NULL", "(SELECT MAX(u.g) FROM u)"), False, False),
    "free_correlated": ("SELECT x.id FROM x WHERE {p}", ("(SELECT MAX(u.g) FROM u WHERE u.id <= x.id)",), False, False),
    "pinned_where": ("SELECT x.id FROM x WHERE x.w = 1 AND {p}", ("x.g", "g", "x.w"), False, True),
    "scanned_join": ("SELECT x.id FROM x JOIN u ON u.id = x.id WHERE {p}", ("u.g", "x.g", "x.w + 1"), False, False),
    "pinned_chain": ("SELECT x.id FROM x JOIN u ON u.id = x.w WHERE x.id = 1 AND {p}", ("u.g", "x.g", "x.w + 1"), False, True),
    "pinned_in": ("SELECT x.id FROM x WHERE x.id IN (1, 2) AND {p}", ("g", "x.g"), False, True),
    "const_derived": (
        "SELECT x.id FROM x CROSS JOIN (SELECT MAX(u.g) AS m FROM u) AS d WHERE {p}",
        ("d.m", "d.m + 1", "COALESCE(d.m, 0)", "(d.m)", "d.m * 1.5", "m"), False, True,
    ),
    "const_literal": ("SELECT x.id FROM x, (SELECT 3 AS m) AS d WHERE NOT ({p})", ("d.m", "d.m - 1"), False, True),
    "const_or": (
        "SELECT x.id FROM x CROSS JOIN (SELECT COUNT(*) AS m FROM u) AS d WHERE x.w = 1 OR {p}", ("d.m", "d.m + 1"), False, True,
    ),
    "const_on": (
        "SELECT x.id, d.m FROM x JOIN (SELECT MIN(u.g) AS m FROM u) AS d ON {p}", ("d.m", "COALESCE(d.m, 2)"), False, True,
    ),
    "const_key": ("SELECT x.id FROM x, u WHERE u.id = 1 AND {p}", ("u.g", "u.g + 1", "COALESCE(u.g, 0)"), False, True),
    "const_key_on": ("SELECT x.id FROM x JOIN u ON u.id = 1 AND {p}", ("u.g", "COALESCE(u.g, 3)"), False, True),
    "const_rows": ("SELECT x.id FROM x, (SELECT u.g AS m FROM u) AS d WHERE {p}", ("d.m",), False, True),
    "const_cte": (
        "WITH d AS (SELECT MIN(u.g) AS m FROM u) SELECT x.id FROM x, d WHERE NOT ({p})", ("d.m", "m"), False, True,
    ),
    "const_nested": ("SELECT x.id FROM x WHERE x.w IN (SELECT u.g FROM u WHERE u.id = 1 AND {p})", ("u.g",), False, True),
    # A HAVING, though, is evaluated after the join: its comparison was never folded.
    "const_having": (
        "SELECT x.w, COUNT(*) AS n FROM x, (SELECT 3 AS m) AS d GROUP BY x.w, d.m HAVING {p}", ("d.m", "m"), True, False,
    ),
}
_MEMBERSHIP_ORDERING_OPERATORS = tuple(
    f"{operator} {quantifier}" for operator in ("<", "<=", ">", ">=") for quantifier in ("ANY", "SOME", "ALL")
)
_MEMBERSHIP_TRANSITIONS: Sequence[Sequence[str]] = (
    ("INSERT INTO v VALUES (4, 4), (5, NULL)",),
    ("INSERT INTO u VALUES (3, 3), (4, 2)", "INSERT INTO s1 VALUES (7)", "INSERT INTO s2 VALUES (7, 1)"),
    ("DELETE FROM v", "DELETE FROM s1"),
    ("INSERT INTO x VALUES (6, NULL, NULL)",),
    ("INSERT INTO v VALUES (1, 1), (2, 2), (3, 2)", "INSERT INTO s1 VALUES (1), (NULL)"),
    ("UPDATE v SET g = NULL WHERE id = 1", "UPDATE s1 SET c = 2 WHERE c = 1"),
    ("DELETE FROM u", "DELETE FROM s2"),
    ("INSERT INTO u VALUES (1, 1), (2, 2)", "INSERT INTO s2 VALUES (1, 0), (2, 1), (NULL, 3)"),
    ("UPDATE x SET g = 2, w = 1 WHERE id = 5", "DELETE FROM x WHERE id = 1"),
    # Group sums 3 and 4 and a total of 7, each also in the subquery: aggregate left sides find a match.
    ("DELETE FROM x", "INSERT INTO x VALUES (1, 2, 1), (2, 1, 1), (3, 4, 2)", "DELETE FROM v",
     "INSERT INTO v VALUES (1, 1), (2, 3), (3, 4), (4, 7)"),
    ("DELETE FROM v WHERE g IS NOT NULL",),
    ("DELETE FROM v",),
)


# An aggregate inside a subquery of an aggregated projection is an explicit refusal; a HAVING keeps them.
_MEMBERSHIP_HAVING_SUBQUERIES = tuple(name for name in _MEMBERSHIP_SUBQUERIES if name != "correlated")
_MEMBERSHIP_GROUPABLE = tuple(
    name for name in _MEMBERSHIP_HAVING_SUBQUERIES
    if sqlglot.parse_one(_MEMBERSHIP_SUBQUERIES[name], read="mysql").find(sqlglot_exp.AggFunc) is None
)


# Minimized failures, in the generator's (view, aggregate left side) form.
_MEMBERSHIP_REGRESSIONS = (
    # MariaDB: a token rewrite of NOT IN dropped JOIN, GROUP BY/HAVING and all but
    # the last token of the left side, and failed on a derived table.
    ("SELECT x.id FROM x WHERE x.g NOT IN (SELECT v.g FROM v JOIN u ON u.id = v.id)", False),
    ("SELECT x.id FROM x WHERE x.g NOT IN (SELECT v.g FROM v GROUP BY v.g HAVING COUNT(*) > 1)", False),
    ("SELECT x.id FROM x WHERE x.w + x.g NOT IN (SELECT v.g FROM v)", False),
    ("SELECT x.id, x.g NOT IN (SELECT d.g FROM (SELECT g FROM v) d) AS f FROM x", False),
    # MariaDB: the answer for a NULL left side was cached across trigger executions.
    ("SELECT x.id, x.g IN (SELECT v.g FROM v) AS f, NULL IN (SELECT v.g FROM v) AS n FROM x", False),
    ("SELECT x.id FROM x WHERE NOT (x.g IN (SELECT v.g FROM v WHERE v.g IN (SELECT u.g FROM u)))", False),
    # MariaDB: the aggregate left sides it answers wrongly are refused; the derived table is the remedy.
    ("SELECT x.w, SUM(x.g) IN (SELECT v.g FROM v) AS f FROM x GROUP BY x.w", True),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING COUNT(*) NOT IN (SELECT v.g FROM v)", True),
    ("SELECT d.w, d.s IN (SELECT v.g FROM v) AS f FROM (SELECT x.w AS w, SUM(x.g) AS s FROM x GROUP BY x.w) AS d", False),
    ("SELECT d.w, d.n FROM (SELECT x.w AS w, COUNT(*) AS n FROM x GROUP BY x.w) AS d "
     "WHERE d.n NOT IN (SELECT v.g FROM v)", False),
    # The same without GROUP BY, in ORDER BY and over a window result.
    ("SELECT SUM(x.g) IN (SELECT v.g FROM v) AS f FROM x", True),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w ORDER BY SUM(x.g) NOT IN (SELECT v.g FROM v), x.w LIMIT 1", True),
    ("SELECT x.id, SUM(x.g) OVER () IN (SELECT v.g FROM v) AS f FROM x", True),
    ("SELECT d.s IN (SELECT v.g FROM v) AS f FROM (SELECT SUM(x.g) AS s FROM x) AS d", False),
    # In a HAVING, an aggregate left side is maintained unless MariaDB's live answer is wrong for it
    # (IN, = ANY and their negations over a COUNT, MIN or MAX).
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING SUM(x.g) IN (SELECT v.g FROM v)", False),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING AVG(x.g) NOT IN (SELECT v.g FROM v)", False),
    ("SELECT x.w, COUNT(*) AS n FROM x JOIN u ON u.id = x.id GROUP BY x.w HAVING SUM(u.g) IN (SELECT v.g FROM v)", False),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING MAX(x.g) IN (SELECT v.g FROM v)", True),
    # Whatever the strategy: a join aggregate's HAVING is read from the stored aggregates, but the live view is wrong.
    ("SELECT x.w, COUNT(*) AS n FROM x JOIN u ON u.id <= x.id GROUP BY x.w HAVING COUNT(*) IN (SELECT v.g FROM v)", True),
    ("SELECT x.w, MAX(u.g) AS m FROM x JOIN u ON u.id <= x.id GROUP BY x.w HAVING MIN(x.g) NOT IN (SELECT v.g FROM v)", True),
    ("SELECT x.w, COUNT(*) AS n FROM x JOIN u ON u.id <= x.id GROUP BY x.w HAVING AVG(u.g) NOT IN (SELECT v.g FROM v)", False),
    # An aggregate predicate that is not a boolean term of the HAVING is refused (TODO.md: over-refusal for SUM and AVG).
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING (SUM(x.g) IN (SELECT v.g FROM v)) IS NULL", True),
    # Evaluated over input rows, or never NULL: maintained.
    ("SELECT x.w, COUNT(CASE WHEN COALESCE(x.g, 0) IN (SELECT v.g FROM v) THEN 1 END) AS s FROM x GROUP BY x.w", False),
    ("SELECT x.w, 1 IN (SELECT v.g FROM v) AS f, COUNT(*) AS n FROM x GROUP BY x.w", False),
    # Subqueries the algebraic strategies did not read: arm items, JOIN ON, join HAVING.
    ("SELECT x.id, x.g IN (SELECT v.g FROM v) AS f FROM x UNION ALL SELECT u.id, u.g > 1 FROM u", False),
    ("SELECT x.w, COUNT(*) AS n FROM x JOIN u ON u.id = x.id AND x.g IN (SELECT v.g FROM v) GROUP BY x.w", False),
    ("SELECT x.w, COUNT(*) AS n FROM x JOIN u ON u.id = x.id GROUP BY x.w "
     "HAVING COUNT(*) > (SELECT COUNT(*) FROM v)", False),
    ("SELECT d.f, COUNT(*) AS n FROM (SELECT x.g IN (SELECT v.g FROM v) AS f FROM x UNION ALL SELECT u.g > 1 FROM u) AS d "
     "GROUP BY d.f", False),
    # Group-scoped delta could not name an unaliased expression.
    ("SELECT x.w, COUNT(*) FROM x WHERE x.g IN (SELECT v.g FROM v) GROUP BY x.w", False),
    # MariaDB: the value of an uncorrelated scalar left side was kept; derived tables are the remedy.
    ("SELECT x.id, (SELECT MAX(u.g) FROM u) IN (SELECT v.g FROM v) AS f FROM x", True),
    ("SELECT x.id, d.m NOT IN (SELECT v.g FROM v) AS f FROM x CROSS JOIN (SELECT (SELECT MAX(u.g) FROM u) AS m) AS d", False),
    # Where NULL and FALSE filter alike, the predicate is not guarded and the left side is kept fresh.
    ("SELECT x.id FROM x WHERE (SELECT MAX(u.g) FROM u) IN (SELECT v.g FROM v)", False),
    ("SELECT x.id FROM x WHERE (SELECT MAX(u.g) FROM u) NOT IN (SELECT v.g FROM v)", True),
    ("SELECT x.id, d.m IN (SELECT v.g FROM v) AS f FROM x "
     "CROSS JOIN (SELECT (SELECT u.g FROM u ORDER BY u.id LIMIT 1) AS m) AS d", False),
    # Arithmetic or a function around that subquery is evaluated afresh.
    ("SELECT x.id, ((SELECT MAX(u.g) FROM u) + 0) NOT IN (SELECT v.g FROM v) AS f, "
     "COALESCE((SELECT MAX(u.g) FROM u), 3) IN (SELECT v.g FROM v) AS h FROM x", False),
    # A COUNT is no exception, though never NULL and without GROUP BY: over a join it goes stale.
    ("SELECT COUNT(x.g) NOT IN (SELECT v.g FROM v) AS f, SUM(x.g) AS s FROM x JOIN u ON u.id = x.id", True),
)
# SQLite: writes to the relation of `IN name` were missed, also through plain views.
_MEMBERSHIP_SQLITE_REGRESSIONS = (
    ("SELECT x.id FROM x WHERE x.g IN s1", False),
    ("SELECT x.id, x.g NOT IN main.s1 AS f FROM x", False),
    ("SELECT x.id FROM x WHERE (x.g, x.id) IN s2", False),
    ("SELECT x.id FROM x WHERE x.g IN pv", False),
    ("SELECT id FROM pin", False),
    ("SELECT x.w, COUNT(*) AS n FROM x WHERE x.g IN s1 GROUP BY x.w", False),
    ("SELECT x.id FROM x WHERE x.g IN s1 UNION SELECT v.g FROM v WHERE v.g NOT IN 's1'", False),
    # The FROM of IS [NOT] DISTINCT FROM was taken as the end of the select list.
    ("SELECT x.w, MAX(x.g) IS DISTINCT FROM 1 AS q FROM x WHERE x.g IN s1 GROUP BY x.w", False),
    ("SELECT COUNT(*), MAX(x.g) IS NOT DISTINCT FROM 2 FROM x WHERE x.g IN s1 GROUP BY x.w", False),
)


# MariaDB/MySQL spellings the guard has to locate in the view text.
_MEMBERSHIP_MYSQL_SYNTAX = (
    # MySQL 8.4: the guard of a quantified comparison that may be constant (the generated contexts do the rest).
    # Not a left side it cannot fold: a grouped column of a HAVING, qualified or not, beside a filter or not.
    ("SELECT w, COUNT(*) AS n FROM x GROUP BY w HAVING w >= ANY (SELECT g FROM v)", False),
    # A parenthesized comparison before the quantified one (the remedy for a refused chain), and a doubly
    # parenthesized subquery, are guarded like any other left side.
    ("SELECT x.id FROM x CROSS JOIN (SELECT MAX(u.g) AS m FROM u) AS d WHERE (d.m <=> 4) > ALL (SELECT v.g FROM v)", False),
    ("SELECT x.id FROM x CROSS JOIN (SELECT MAX(u.g) AS m FROM u) AS d WHERE (d.m = 4) > ALL (SELECT v.g FROM v)", False),
    ("SELECT x.id FROM x CROSS JOIN (SELECT MAX(u.g) AS m FROM u) AS d WHERE d.m > ALL ((SELECT v.g FROM v))", False),
    # MariaDB 11.8 too kept the answer here after the inner subquery's table was emptied.
    ("SELECT x.id FROM x WHERE x.w IN (SELECT u.g FROM u WHERE u.id = 1 AND u.g <= ALL (SELECT v.g FROM v))", False),
    ("SELECT x.w, COUNT(*) AS n FROM x WHERE x.id > 0 GROUP BY x.w HAVING x.w > ALL (SELECT v.g FROM v)", False),
    ("SELECT x.id FROM x, (SELECT 3 AS m) AS d WHERE d.m < ALL (SELECT v.g FROM v WHERE v.id = x.w) OR x.w = 9", False),
    ("SELECT x.id FROM x CROSS JOIN (SELECT 3 AS m) AS d WHERE d.m <= ALL (SELECT v.g FROM v WHERE d.m > ALL (SELECT u.g FROM u))", False),
    ("SELECT x.w, COUNT(*) AS n FROM x CROSS JOIN (SELECT 3 AS m) AS d GROUP BY x.w, d.m HAVING d.m > ALL (SELECT v.g FROM v)", False),
    ("SELECT x.id, ROW(x.g, x.w) NOT IN (SELECT v.g, v.id FROM v) AS f, ((x.g, x.w)) IN (SELECT v.g, v.id FROM v) AS h "
     "FROM x", False),
    ("SELECT x.id, ! x.g IN (SELECT v.g FROM v) AS f, x.g = x.w IN (SELECT v.g FROM v) AS h, "
     "(x.g IN (SELECT v.g FROM v)) IN (SELECT u.g FROM u) AS i FROM x", False),
    ("SELECT x.id, x.g /* a ( */ NOT /* b */ IN (SELECT v.g FROM v WHERE v.g <> LENGTH('))')) AS f, "
     "x.g IN ((SELECT v.g FROM v) UNION (SELECT u.g FROM u)) AS h, x.g NOT IN (((SELECT v.g FROM v WHERE v.g > 100))) AS i "
     "FROM x", False),
    ("SELECT x.id FROM x LEFT JOIN u ON u.id = x.id AND x.g NOT IN (SELECT v.g FROM v WHERE v.id > 1)", False),
    # MariaDB answers ANY/ALL over EXCEPT/INTERSECT differently inside an expression than as a filter.
    ("SELECT x.id FROM x WHERE NOT (x.g > ANY (SELECT v.g FROM v INTERSECT SELECT u.g FROM u))", False),
    ("SELECT x.id FROM x WHERE x.g > ALL (SELECT v.g FROM v INTERSECT SELECT u.g FROM u)", False),
    ("SELECT x.id FROM x WHERE x.w = 9 OR NOT (x.g <= ALL (SELECT v.g FROM v EXCEPT SELECT u.g FROM u))", False),
    ("SELECT x.id, x.g < ALL (SELECT v.g FROM v EXCEPT SELECT u.g FROM u) AS f FROM x "
     "WHERE x.id <= ALL (SELECT v.g FROM v WHERE v.g > 100 INTERSECT SELECT u.g FROM u) OR x.w = 1", False),
    # Aggregate left sides: the quantified comparisons MariaDB answers correctly are maintained.
    # An aggregate that is no boolean term of the HAVING is refused: kept so, a COUNT is wrong after the subquery changes.
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING (COUNT(*) <= ANY (SELECT v.g FROM v)) IS NULL", True),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING COUNT(DISTINCT x.g) > ANY (SELECT v.g FROM v)", False),
    ("SELECT x.w, COUNT(*) AS n FROM x JOIN u ON u.id <= x.id GROUP BY x.w HAVING COUNT(DISTINCT x.g) = ANY (SELECT v.g FROM v)", True),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING COUNT(*) > ALL (SELECT v.g FROM v)", False),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING MIN(x.g) <= ANY (SELECT v.g FROM v)", False),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING MAX(x.g) + 0 < ALL (SELECT v.g FROM v)", False),
    ("SELECT COUNT(*) AS n FROM x HAVING SUM(x.g) > ANY (SELECT v.g FROM v)", False),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING MIN(x.g) <> ALL (SELECT v.g FROM v)", True),
    ("SELECT x.w, COUNT(x.g) = ANY (SELECT v.g FROM v) AS f FROM x GROUP BY x.w", True),
    ("SELECT COALESCE(MAX(x.g), 0) < ALL (SELECT v.g FROM v) AS f FROM x", True),
    ("SELECT x.w, COUNT(*) > ALL (SELECT v.g FROM v) AS f FROM x GROUP BY x.w", True),
    ("SELECT x.id FROM x WHERE (SELECT MAX(u.g) FROM u) = ANY (SELECT v.g FROM v) OR x.w = 1", False),
    # The parenthesized remedies for operands MariaDB binds differently than the parser.
    ("SELECT x.id, (x.g BETWEEN 0 AND 3) IN (SELECT v.g FROM v) AS f, x.g BETWEEN 0 AND (3 IN (SELECT v.g FROM v)) AS h, "
     "x.g LIKE ('1' NOT IN (SELECT v.g FROM v)) AS i, (x.g NOT BETWEEN 5 AND x.w) = ANY (SELECT v.g FROM v) AS j FROM x",
     False),
    ("SELECT x.id, (x.g = x.w) < ALL (SELECT v.g FROM v) AS f, x.g = (x.w < ALL (SELECT v.g FROM v)) AS h, "
     "x.g = x.w IN (SELECT v.g FROM v) AS i, x.g < x.w = ANY (SELECT v.g FROM v) AS j, "
     "x.g REGEXP '1' = ANY (SELECT v.g FROM v) AS k FROM x", False),
)


# Spellings only MariaDB's grammar accepts.
_MEMBERSHIP_MARIADB_SYNTAX = (
    ("SELECT x.id, x.g IN (SELECT v.g FROM v) IN (SELECT u.g FROM u) AS f FROM x", False),
    ("SELECT x.id, x.g LIKE '1' IN (SELECT v.g FROM v) AS f, x.g NOT LIKE x.w IN (SELECT v.g FROM v) AS h, "
     "x.g REGEXP '1' IN (SELECT v.g FROM v) AS i FROM x", False),
)


class _AggregatePredicate(NamedTuple):
    """``lhs operator (subquery)`` with an aggregate left side, over the rows of ``source``,
    in the HAVING of a grouped (``GROUP BY x.w``) or global query block, or (``derived``)
    tested outside the block that computes the left side: the remedy."""

    lhs: str
    operator: str
    subquery: str
    grouped: bool
    source: str = "x"
    derived: bool = False

    def groups_sql(self) -> str:
        """The groups and their left-side values."""
        return (f"SELECT x.w, {self.lhs} FROM {self.source} GROUP BY x.w" if self.grouped
                else f"SELECT 0, {self.lhs} FROM {self.source}")

    def _block(self, extra: str = "") -> str:
        """The block that computes the left side as ``s``, with the group key as ``w``."""
        return (f"SELECT x.w AS w, {extra}{self.lhs} AS s FROM {self.source} GROUP BY x.w" if self.grouped
                else f"SELECT 0 AS w, {extra}{self.lhs} AS s FROM {self.source}")

    def keys_sql(self) -> str:
        """The group keys the server's own answer keeps."""
        test = f"{self.operator} ({self.subquery})"
        if self.derived:
            return f"SELECT d.w FROM ({self._block()}) AS d WHERE d.s {test}"
        return (f"SELECT x.w FROM {self.source} GROUP BY x.w HAVING {self.lhs} {test}" if self.grouped
                else f"SELECT 0 FROM {self.source} HAVING {self.lhs} {test}")

    def view_sql(self) -> str:
        """The view to maintain: the same, with a COUNT(*) column."""
        test = f"{self.operator} ({self.subquery})"
        if self.derived:
            return f"SELECT d.w, d.n FROM ({self._block('COUNT(*) AS n, ')}) AS d WHERE d.s {test}"
        return (f"SELECT x.w, COUNT(*) AS n FROM {self.source} GROUP BY x.w HAVING {self.lhs} {test}" if self.grouped
                else f"SELECT COUNT(*) AS n FROM {self.source} HAVING {self.lhs} {test}")


# operator -> (comparison, quantifier, negated)
_OPERATOR_MEANING = {
    "IN": (eq, "ANY", False), "NOT IN": (eq, "ANY", True), "= ANY": (eq, "ANY", False),
    "= SOME": (eq, "ANY", False), "<> ALL": (ne, "ALL", False), "> ALL": (gt, "ALL", False),
    "<= ANY": (le, "ANY", False), "< ANY": (lt, "ANY", False), ">= ALL": (ge, "ALL", False),
}
_EQUALITY_OPERATORS = ("IN", "NOT IN", "= ANY", "= SOME", "<> ALL")
_HAVING_CONTEXTS = ("having", "global_having")


_MYSQL_MULTI_STATEMENTS = 1 << 16  # the client protocol's CLIENT_MULTI_STATEMENTS


def _mysql_connect(database: Optional[str] = None, **options: Any) -> Any:
    import pymysql

    parsed = urllib.parse.urlparse(os.environ["MYSQL_DSN"])
    return pymysql.connect(
        host=parsed.hostname or "127.0.0.1", port=parsed.port or 3306, user=parsed.username or "root",
        password=parsed.password or "", database=database, autocommit=False, **options,
    )


def _transactions(conn: Any, transactions: Sequence[Sequence[str]], end: str = "COMMIT") -> List[List[Any]]:
    """Runs each group of statements, ended by ``end``, and returns every statement's rows (none
    for a write). A connection opened with several statements per query sends them all in one round
    trip; the server still parses, plans and runs each on its own."""
    cur = conn.cursor()
    rows: List[List[Any]] = []
    if getattr(conn, "client_flag", 0) & _MYSQL_MULTI_STATEMENTS:
        script = [statement for group in transactions for statement in (*group, end)]
        cur.execute("\n;\n".join(script))
        for index, statement in enumerate(script):
            if index and not cur.nextset():
                raise AssertionError(f"no result for {statement!r}")
            if statement != end:
                rows.append(list(cur.fetchall()))
        return rows
    for group in transactions:
        for statement in group:
            cur.execute(statement)
            rows.append(list(cur.fetchall()) if cur.description else [])
        conn.rollback() if end == "ROLLBACK" else conn.commit()
    return rows


def _assert_views_match(test: unittest.TestCase, views: Sequence[str], rows: Sequence[List[Any]], context: str) -> None:
    """``rows`` are those of `_view_queries`: each materialized view's, then its SELECT's."""
    for i, sql in enumerate(views):
        maintained, live = (sorted(repr(tuple(row)) for row in rows[2 * i + side]) for side in (0, 1))
        test.assertEqual(maintained, live, f"{sql}\nafter {context}")


def _view_queries(views: Sequence[str]) -> List[str]:
    return [query for i, sql in enumerate(views) for query in (f"SELECT * FROM mv{i}", sql)]


def _exact(value: Any) -> Optional[Decimal]:
    return None if value is None else Decimal(str(value))


def _having_keeps(left: Any, rows: Sequence[Any], operator_text: str) -> bool:
    """SQL's three-valued ``left <operator> (rows)``, from the standard alone: whether a
    HAVING keeps the group (the predicate is TRUE; FALSE and NULL drop it)."""
    compare, quantifier, negated = _OPERATOR_MEANING[operator_text]
    left = _exact(left)
    answers = [None if left is None or row is None else compare(left, row) for row in map(_exact, rows)]
    if quantifier == "ANY":
        result = True if True in answers else None if None in answers else False
    else:
        result = False if False in answers else None if None in answers else True
    return result is not None and result != negated


def _measure_aggregate_predicates(
    conn: Any, predicates: AbstractSet[_AggregatePredicate], transitions: Sequence[Sequence[str]]
) -> Tuple[Set[_AggregatePredicate], Set[_AggregatePredicate]]:
    """Where does the server's own answer to a HAVING predicate with an aggregate left
    side differ from the standard's? Returns (the predicates it answered wrongly in some
    state, the predicates whose states keep some group and drop another, or whose
    subquery never has a row). Each state is the loaded rows, then after each transition. The
    expected answer is computed in Python from the plain left-side and subquery results,
    so no predicate is evaluated by the engine under test, and no maintenance code runs."""
    wrong: Set[_AggregatePredicate] = set()
    kept: Dict[_AggregatePredicate, int] = dict.fromkeys(predicates, 0)
    dropped: Dict[_AggregatePredicate, int] = dict.fromkeys(predicates, 0)
    subquery_rows: Dict[_AggregatePredicate, int] = dict.fromkeys(predicates, 0)
    queries = list(dict.fromkeys(q for p in predicates for q in (p.groups_sql(), p.subquery, p.keys_sql())))
    for statements in ((), *transitions):  # the loaded rows, then each state
        answers = dict(zip(queries, _transactions(conn, (statements, queries))[len(statements):]))
        for predicate in predicates:
            groups = [(key, left) for key, left in answers[predicate.groups_sql()]]
            rows = [row[0] for row in answers[predicate.subquery]]
            expected = sorted(repr(key) for key, left in groups if _having_keeps(left, rows, predicate.operator))
            kept[predicate] += len(expected)
            dropped[predicate] += len(groups) - len(expected)
            subquery_rows[predicate] += len(rows)
            if sorted(repr(row[0]) for row in answers[predicate.keys_sql()]) != expected:
                wrong.add(predicate)
    # A subquery that never has a row has nothing to be wrong about: every group is alike.
    return wrong, {p for p in predicates if (kept[p] and dropped[p]) or not subquery_rows[p]}


def _aggregate_calls(expression: str) -> List[sqlglot_exp.Expr]:
    return [n for n in sqlglot.parse_one(expression, read="mysql").walk()
            if isinstance(n, (sqlglot_exp.AggFunc, sqlglot_exp.Window))]


def _mariadb_refuses_by_policy(context: str, lhs: str, operator_text: str) -> bool:
    """The refusals GUIDE.md states whatever the server answers: an aggregate or window
    result outside a HAVING (a cached trigger statement keeps it), IN/ANY/ALL equality over a
    COUNT, MIN or MAX (wrong in too many plans to tell them apart), and a MIN or MAX in a
    HAVING without GROUP BY (read from an index)."""
    calls = _aggregate_calls(lhs)
    if not calls:
        return False
    if context not in _HAVING_CONTEXTS:
        return True
    extremes = any(isinstance(c, (sqlglot_exp.Min, sqlglot_exp.Max)) for c in calls)
    counted = any(isinstance(c, sqlglot_exp.Count) for c in calls)
    return (operator_text in _EQUALITY_OPERATORS and (extremes or counted)) or (context == "global_having" and extremes)


class _Deck:
    """Deals each named list of productions round-robin from a seeded shuffle, so all are reached,
    and records the ``name:production`` pairs dealt."""

    def __init__(self, seed: int) -> None:
        self._rng = random.Random(seed)
        self._decks: dict = {}
        self.used: Set[str] = set()

    def deal(self, name: str, options: Sequence[str]) -> str:
        if not self._decks.get(name):
            self._decks[name] = self._rng.sample(list(options), len(options))
        self.used.add(f"{name}:{self._decks[name][-1]}")
        return self._decks[name].pop()


class _GeneratedView(NamedTuple):
    sql: str
    uncorrelated: bool  # MariaDB refuses an uncorrelated scalar left side (where the guard applies)
    policy: bool  # MariaDB refuses it by policy: see `_mariadb_refuses_by_policy`
    aggregate: Optional[_AggregatePredicate]  # a scalar aggregate predicate in a HAVING: the refusal is measured


def _membership_views(seed: int, count: int, sqlite: bool) -> Tuple[List[_GeneratedView], Set[str]]:
    """``count`` generated views and the productions they use."""
    deck = _Deck(seed)
    deal, used = deck.deal, deck.used

    def predicate(
        grouping: Optional[str], groupable: bool = False, having: bool = False, own_lhs: Sequence[str] = ()
    ) -> Tuple[str, str, str, Optional[str]]:
        """The predicate with its left side, operator and (for a scalar one) subquery."""
        shape = deal("shape", ("scalar",) * 4 + ("row",) + (("relation",) if sqlite else ()))
        if own_lhs:  # the context's own left sides, over every comparison
            shape = "scalar"
        if sqlite:
            operator = deal("operator", ("IN", "NOT IN"))
        elif own_lhs:
            operator = deal("lhs_operator", _MEMBERSHIP_OPERATORS + _MEMBERSHIP_ORDERING_OPERATORS)
        elif shape == "row":
            operator = deal("row_operator", ("IN", "NOT IN", "= ANY", "<> ALL"))
        else:
            operator = deal("operator", _MEMBERSHIP_OPERATORS)
        if shape == "row":
            lhs = (
                deal(f"{grouping}_row_lhs", _MEMBERSHIP_GROUP_LHS[grouping][1]) if grouping
                else deal("row_lhs", _MEMBERSHIP_ROW_LHS)
            )
            if sqlite and deal("row_target", ("subquery", "relation")) == "relation":
                return f"{lhs} {operator} s2", lhs, operator, None
            sub = _MEMBERSHIP_ROW_SUBQUERIES[deal("row_sub", list(_MEMBERSHIP_ROW_SUBQUERIES))]
            return f"{lhs} {operator} ({sub})", lhs, operator, None
        if own_lhs:
            lhs = deal("lhs:" + "|".join(own_lhs), own_lhs)
        elif grouping:
            lhs = deal(f"{grouping}_lhs", _MEMBERSHIP_GROUP_LHS[grouping][0])
        else:
            lhs = deal("input_lhs", _MEMBERSHIP_INPUT_LHS) if groupable else deal("lhs", _MEMBERSHIP_LHS)
        if shape == "relation":
            return f"{lhs} {operator} {_MEMBERSHIP_RELATIONS[deal('relation', list(_MEMBERSHIP_RELATIONS))]}", lhs, operator, None
        deck, names = (
            ("having_sub", _MEMBERSHIP_HAVING_SUBQUERIES) if having
            else ("group_sub", _MEMBERSHIP_GROUPABLE) if grouping or groupable
            else ("sub", list(_MEMBERSHIP_SUBQUERIES))
        )
        sub = _MEMBERSHIP_SUBQUERIES[deal(deck, names)]
        return f"{lhs} {operator} ({sub})", lhs, operator, sub

    def aggregate_view(context: str, sql: str, lhs: str, operator: str, sub: Optional[str]) -> _GeneratedView:
        policy = _mariadb_refuses_by_policy(context, lhs, operator)
        aggregate = None
        if context in _HAVING_CONTEXTS and sub is not None and not policy and _aggregate_calls(lhs):
            aggregate = _AggregatePredicate(lhs, operator, sub, context != "global_having")
        return _GeneratedView(sql, False, policy, aggregate)

    views = []
    for _ in range(count):
        context = deal("context", list(_MEMBERSHIP_CONTEXTS) + list(_MEMBERSHIP_LHS_CONTEXTS))
        template, own_lhs, own_groupable, _ = _MEMBERSHIP_LHS_CONTEXTS.get(
            context, (_MEMBERSHIP_CONTEXTS.get(context), (), False, False)
        )
        if own_lhs:
            rows, *_ = predicate(None, groupable=own_groupable, own_lhs=own_lhs)
            views.append(_GeneratedView(template.format(p=rows), False, False, None))
            continue
        if "{a}" not in template:
            rows, _, operator, _ = predicate(None, groupable="{r}" in template)
            # MariaDB also refuses an uncorrelated scalar left side, where the guard applies: not to
            # IN and ANY directly in a WHERE condition, where NULL and FALSE filter alike.
            unguarded = context in ("where", "where_or", "group_where") and operator in ("IN", "= ANY", "= SOME", "<= ANY")
            views.append(_GeneratedView(
                template.format(p=rows, r=rows), rows.startswith(_MEMBERSHIP_UNCORRELATED_LHS) and not unguarded, False, None,
            ))
            continue
        grouping = "global" if context == "global" else "global_having" if context == "global_having" else (
            "having" if context in _HAVING_CONTEXTS else "grouped"
        )
        text, lhs, operator, sub = predicate(grouping, having=context in _HAVING_CONTEXTS)
        views.append(aggregate_view(context, template.format(a=text), lhs, operator, sub))
    # Combinations the deal may leave out: the left sides MariaDB answers by the subquery's type
    # against subqueries of each type, in a HAVING.
    for lhs, sub_name in (
        ("SUM(x.g)", "decimal"), ("AVG(x.g)", "sum_grouped"), ("SUM(x.g)", "count_grouped"), ("AVG(x.g)", "plain"),
    ):
        operator = deal("boundary_operator", ("IN", "NOT IN") if sqlite else ("IN", "NOT IN", "= ANY", "<> ALL"))
        sub = _MEMBERSHIP_SUBQUERIES[sub_name]
        views.append(aggregate_view("having", _MEMBERSHIP_CONTEXTS["having"].format(a=f"{lhs} {operator} ({sub})"), lhs, operator, sub))
    return views, used


# The text of an expression is not the guard's to change: generated SQL expressions, each with whether
# its outermost operator binds looser than a comparison (it is then parenthesized as a left side).
_EXPRESSION_COLUMN_ATOMS = {
    "w": "x.w", "s": "x.s", "f": "x.f", "d": "x.d", "dt": "x.dt", "b": "x.b", "g": "x.g", "quoted": "`x`.`w`", "bare": "w",
}
_EXPRESSION_LITERAL_ATOMS = {
    "dq": '"dq"', "dq_named": '"w"', "sq_doubled": "'it''s'", "sq_backslash": "'a\\\\b'", "dq_doubled": '"say ""hi"""',
    "hex": "0xAB", "hex_x": "X'4142'", "bit": "b'101'", "bit_0b": "0b101", "introducer": "_utf8mb4'é'",
    "binary_introducer": "_binary'ab'", "national": "N'nat'", "sci": "1e3", "frac": ".5", "sci_neg": "1.5e-2",
    "null": "NULL", "true": "TRUE",
}
_EXPRESSION_FORMS = {  # name -> (template, loose)
    "cast_real": ("CAST({a} AS REAL)", False), "cast_float": ("CAST({a} AS FLOAT)", False),
    "cast_double": ("CAST({a} AS DOUBLE)", False), "cast_signed": ("CAST({a} AS SIGNED)", False),
    "cast_unsigned": ("CAST({a} AS UNSIGNED)", False), "cast_char": ("CAST({a} AS CHAR(5))", False),
    "cast_decimal": ("CAST({a} AS DECIMAL(10, 2))", False), "cast_date": ("CAST({a} AS DATE)", False),
    "cast_json": ("CAST({a} AS JSON)", False), "convert_type": ("CONVERT({a}, CHAR)", False),
    "convert_using": ("CONVERT({a} USING utf8mb4)", False), "interval": ("INTERVAL({a}, 1, 15)", False),
    "ifnull_str": ("IFNULL({a}, 'z')", False), "ifnull_dq": ('IFNULL({a}, "z")', False), "ifnull_int": ("IFNULL({a}, 0)", False),
    "coalesce": ('COALESCE({a}, "q", 0)', False), "concat": ('CONCAT({a}, "s")', False), "if": ("IF({a}, \"t\", 'f')", False),
    "case": ("CASE WHEN {a} THEN \"a\" ELSE 'b' END", False), "case_value": ('CASE {a} WHEN "a" THEN 1 WHEN 2 THEN "two" END', False),
    "trim": ('TRIM(BOTH "a" FROM {a})', False), "extract": ("EXTRACT(YEAR FROM {a})", False),
    "date_add": ("DATE_ADD({a}, INTERVAL 1 DAY)", False), "json_extract": ('JSON_EXTRACT({a}, "$.a")', False),
    "greatest": ('GREATEST({a}, "b")', False), "negate": ("-({a})", False), "bit_not": ("~({a})", False),
    "not": ("!({a})", False), "binary": ("BINARY ({a})", False), "collate": ("({a}) COLLATE utf8mb4_bin", False),
    "plus_dq": ('({a}) + "3"', False), "div": ("({a}) DIV 1", False), "mod": ("({a}) MOD 3", False),
    "percent": ("({a}) % 3", False), "shift": ("({a}) << 1", False), "bit_or": ("({a}) | 1", False),
    "paren": ("({a})", False), "comment": ("/* c */ {a}", False),
    "or_pipes": ("{a} || 0", True), "and_amp": ("{a} && 1", True), "null_safe": ("{a} <=> 1", True),
    "in_list": ('{a} IN (10, "w")', True), "between": ("{a} BETWEEN \"a\" AND 'b'", True), "like": ('{a} LIKE "a%"', True),
    "regexp": ('{a} REGEXP "^a"', True), "is_null": ("{a} IS NULL", True), "equals_dq": ('{a} = "dq"', True),
}


def _expression_space(
    seed: int, count: int, atoms: Dict[str, str], commented: bool
) -> Tuple[List[Tuple[str, bool]], Set[str]]:
    """``count`` expressions (with whether the outermost operator is loose) over ``atoms``, each atom
    and form reached, and the productions used. Up to two forms deep; ``commented`` allows a comment."""
    deck = _Deck(seed)
    forms = {name: form for name, form in _EXPRESSION_FORMS.items() if commented or name != "comment"}
    expressions: List[Tuple[str, bool]] = []
    for _ in range(count):
        text, loose = atoms[deck.deal("atom", tuple(atoms))], False
        for _ in range(1 + (deck.deal("depth", ("flat", "nested", "nested")) == "nested")):
            template, outer_loose = forms[deck.deal("form", tuple(forms))]
            text, loose = template.format(a=f"({text})" if loose else text), outer_loose
        expressions.append((text, loose))
    return expressions, deck.used


_GUARD_WRAPPER = "IF(RAND() < 0, NULL, "  # what the guard puts before a left side (and ")" after it)


class MariaDBAggregateLeftSideTests(unittest.TestCase):
    """Where MariaDB answers a HAVING predicate with a bare aggregate left side wrongly, is
    refused; elsewhere it is maintained exactly. Which is which is measured here, against the
    standard, in Python (`_measure_aggregate_predicates`), never read off the implementation:
    it depends on the type of the subquery's output against the type of the aggregate."""

    TABLES = (
        "CREATE TABLE x (id INT PRIMARY KEY, g INT, w INT, d DECIMAL(10,2), f DOUBLE)",
        "CREATE TABLE v (id INT PRIMARY KEY, g INT, d DECIMAL(10,2), f DOUBLE, s VARCHAR(10), b BIGINT, t TIME)",
        "CREATE TABLE u (id INT PRIMARY KEY, g INT)",
    )
    # (left side, operator, subquery, source, MariaDB 10.11 to 12.3 answers it wrongly)
    JOIN = "x JOIN u ON u.id <= x.id"
    CASES: Tuple[Tuple[str, str, str, str, bool], ...] = (
        # A DECIMAL-valued subquery against SUM or AVG of integers or decimals: an expression, a column, an aggregate.
        ("SUM(x.g)", "IN", "SELECT v.g + 0.0 FROM v", "x", True),
        ("SUM(x.g)", "NOT IN", "SELECT v.g + 0.0 FROM v", "x", True),
        ("AVG(x.g)", "<> ALL", "SELECT v.g + 0.0 FROM v", "x", True),
        ("SUM(x.g)", "IN", "SELECT v.d FROM v", "x", True),
        ("SUM(x.d)", "NOT IN", "SELECT v.d FROM v", "x", True),
        ("SUM(x.g)", "= ANY", "SELECT SUM(v.g) FROM v GROUP BY v.id", "x", True),
        ("SUM(x.g)", "<> ALL", "SELECT SUM(v.g) FROM v", "x", True),
        ("AVG(x.g)", "IN", "SELECT AVG(v.g) FROM v GROUP BY v.id", "x", True),
        ("SUM(x.g)", "IN", "SELECT v.g + 0.0 FROM v", JOIN, True),
        # A time in decimal arithmetic is a decimal (not a double); a column list says which output is which.
        ("SUM(x.g)", "NOT IN", "SELECT v.t + 0.0 FROM v", "x", True),
        ("AVG(x.g)", "IN", "SELECT v.t * 1.0 FROM v", "x", True),
        ("SUM(x.g)", "<> ALL", "WITH c(k, hd) AS (SELECT v.d + 0 AS hd, v.g AS k FROM v) SELECT c.k FROM c", "x", True),
        # A BIGINT rounded to a column-valued scale is a decimal; to a non-negative literal one it stays an integer.
        ("SUM(x.g)", "NOT IN", "SELECT ROUND(v.b, v.id - v.id) FROM v", "x", True),
        ("SUM(x.g)", "NOT IN", "SELECT ROUND(v.b, 1) FROM v", "x", False),
        # An integer against BIT_OR (floating-point left sides are refused as plan dependent before this matters).
        ("BIT_OR(x.g)", "NOT IN", "SELECT v.g FROM v", "x", True),
        # Another type, or an integer subquery (a column, a MAX, a cast, a string), is answered correctly.
        ("SUM(x.g)", "IN", "SELECT v.g FROM v", "x", False),
        ("SUM(x.g)", "NOT IN", "SELECT v.g FROM v", "x", False),
        ("SUM(x.g)", "IN", "SELECT v.b FROM v", "x", False),
        ("AVG(x.g)", "<> ALL", "SELECT v.g FROM v", "x", False),
        ("SUM(x.g)", "= ANY", "SELECT MAX(v.g) FROM v GROUP BY v.id", "x", False),
        ("SUM(x.g)", "NOT IN", "SELECT CAST(SUM(v.g) AS SIGNED) FROM v GROUP BY v.id", "x", False),
        ("SUM(x.g)", "IN", "SELECT DISTINCT v.g FROM v", "x", False),
        ("SUM(x.g)", "IN", "SELECT v.f FROM v", "x", False),
        ("SUM(x.g)", "IN", "SELECT v.s FROM v", "x", False),
        ("SUM(x.g)", "IN", "SELECT v.t + 1e0 FROM v", "x", False),
        ("SUM(x.g)", "= ANY", "WITH c(hd, k) AS (SELECT v.d + 0 AS hd, v.g AS k FROM v) SELECT c.k FROM c", "x", False),
        ("BIT_OR(x.g)", "IN", "SELECT v.d FROM v", "x", False),
        # The same aggregates DISTINCT, wrapped in anything, or under an ordering comparison.
        ("SUM(DISTINCT x.g)", "IN", "SELECT v.g + 0.0 FROM v", "x", False),
        ("SUM(x.g) + 0", "IN", "SELECT v.g + 0.0 FROM v", "x", False),
        ("SUM(x.g)", "> ALL", "SELECT v.g + 0.0 FROM v", "x", False),
        ("SUM(x.g)", "<= ANY", "SELECT SUM(v.g) FROM v GROUP BY v.id", "x", False),
    )
    # Without GROUP BY (one group) the server answers them correctly: nothing to refuse.
    GLOBAL_CASES = (
        ("SUM(x.g)", "NOT IN", "SELECT v.g + 0.0 FROM v"),
        ("AVG(x.g)", "IN", "SELECT SUM(v.g) FROM v GROUP BY v.id"),
    )
    SEED_ROWS = (
        "INSERT INTO x VALUES (103, 4, 1, 4, 4), (1, 1, 3, 1, 1), (2, 1, 3, 1, 1)",
        "INSERT INTO v VALUES (9, 1, 1, 1, '1', 1, '00:00:01'), (10, 2, 2, 2, '2', 2, '00:00:02'), (102, 4, 4, 4, '4', 4, '00:00:04')",
        "INSERT INTO u VALUES (1, 1), (2, 2), (3, NULL)",
    )

    @classmethod
    def transitions(cls) -> List[Tuple[str, ...]]:
        """Rewrites of x and v from a seeded draw of small values (some NULL), so that group sums
        and subquery values meet; then single-row writes."""
        rng = random.Random(20261206)

        def value() -> str:
            return "NULL" if rng.random() < 0.15 else str(rng.randrange(0, 5))

        states: List[Tuple[str, ...]] = []
        for _ in range(10):
            xs = ", ".join(
                f"({i}, {g}, {rng.randrange(1, 4)}, {g}, {g})" for i, g in enumerate((value() for _ in range(rng.randrange(3, 8))), 1)
            )
            vs = ", ".join(
                f"({i}, {g}, {g}, {g}, {'NULL' if g == 'NULL' else repr(g)}, {g}, {'NULL' if g == 'NULL' else repr(f'00:00:0{g}')})"
                for i, g in enumerate((value() for _ in range(rng.randrange(1, 5))), 1)
            )
            states.append(("DELETE FROM x", f"INSERT INTO x VALUES {xs}", "DELETE FROM v", f"INSERT INTO v VALUES {vs}"))
        states += [
            ("INSERT INTO v VALUES (50, 3, 3, 3, '3', 3, '00:00:03')",),
            ("UPDATE x SET g = 3 WHERE id = 1",),
            ("DELETE FROM v",),
            ("INSERT INTO x VALUES (60, NULL, 1, NULL, NULL)",),
        ]
        return states

    def _tables(self, cur: Any) -> None:
        for ddl in self.TABLES:
            cur.execute(ddl)

    def _compile(self, sql: str, version: str = "mariadb-11.8") -> Any:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return generate_materialized_view(
                ";\n".join(self.TABLES), f"CREATE VIEW mv AS {sql}", dialect=Dialect.MYSQL,
                engine_version=parse_engine_version(version), ignore_limitations=True,
            )

    @engine_independent
    def test_refusals_follow_the_measured_boundary(self) -> None:
        """Each case's label was measured natively below; here the compiler agrees with it,
        offline and on every engine's grammar: refused with the derived-table remedy, which compiles."""
        for lhs, operator, subquery, source, wrong in self.CASES:
            predicate = _AggregatePredicate(lhs, operator, subquery, grouped=True, source=source)
            with self.subTest(sql=predicate.view_sql()):
                if wrong:
                    with self.assertRaisesRegex(UnsupportedMaterializedViewError, "derived table"):
                        self._compile(predicate.view_sql())
                    self._compile(predicate._replace(derived=True).view_sql())
                else:
                    self._compile(predicate.view_sql())
                self._compile(predicate.view_sql(), "mysql-8.4")  # MySQL answers them correctly
        for lhs, operator, subquery in self.GLOBAL_CASES:
            self._compile(_AggregatePredicate(lhs, operator, subquery, grouped=False).view_sql())

    @engine_independent
    def test_subquery_output_types_are_read_through_aliases_and_set_operations(self) -> None:
        """The type of what a subquery yields, from the declared column types and MariaDB's
        result types: an alias, a derived table, a CTE, an arm of a set operation; what cannot be
        read (an unknown table, a column of the outer query, a function) is refused, not admitted."""
        refused = (
            "SELECT q.d FROM v AS q",
            "SELECT t.k FROM (SELECT v.d AS k FROM v) AS t",
            "SELECT t.k FROM (SELECT v.g + 0.5 AS k FROM v) AS t",
            "WITH c AS (SELECT v.d AS k FROM v) SELECT c.k FROM c",
            "SELECT v.g FROM v UNION SELECT v.d FROM v",
            "SELECT v.d FROM v EXCEPT SELECT u.g FROM u",
            "SELECT COALESCE(v.d, 0) FROM v",
            "SELECT IF(v.g > 1, v.d, 0) FROM v",
            "SELECT CASE WHEN v.g > 1 THEN v.d ELSE 0 END FROM v",
            "SELECT v.g / 2 FROM v",
            "SELECT AVG(v.g) FROM v",
            "SELECT -v.d FROM v",
            "SELECT UNKNOWN_FUNCTION(v.s) FROM v",  # an unknown function: not read, so refused
            "SELECT v.g + x.g FROM v",  # x.g is the outer query's: not read, so refused
        )
        maintained = (
            "SELECT q.g FROM v AS q",
            "SELECT t.k FROM (SELECT v.g AS k FROM v) AS t",
            "WITH c AS (SELECT v.g AS k FROM v) SELECT c.k FROM c",
            "SELECT v.g FROM v UNION ALL SELECT u.g FROM u",
            "SELECT v.g * 2 FROM v",
            "SELECT IFNULL(v.g, 0) FROM v",
            "SELECT IF(v.g > 1, v.g, 0) FROM v",
            "SELECT v.g DIV 2 FROM v",
            "SELECT CASE WHEN v.g > 1 THEN v.g ELSE 0 END FROM v",
            "SELECT COUNT(*) + 1 FROM v GROUP BY v.id",
            "SELECT v.s FROM v",
            "SELECT UPPER(v.s) FROM v",
            "SELECT CAST(v.d AS CHAR) FROM v",
            "SELECT v.g > 1 FROM v",
            "SELECT NULL",
            "SELECT 7",
        )
        for subquery, expect_refused in [(q, True) for q in refused] + [(q, False) for q in maintained]:
            sql = f"SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING SUM(x.g) IN ({subquery})"
            with self.subTest(subquery=subquery):
                if expect_refused:
                    with self.assertRaisesRegex(UnsupportedMaterializedViewError, "derived table"):
                        self._compile(sql)
                else:
                    self._compile(sql)

    @unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN is not set; native MySQL/MariaDB test only")
    def test_native_aggregate_left_sides_are_refused_where_the_server_is_wrong(self) -> None:
        prefix = f"matview_aggl_{uuid.uuid4().hex[:8]}"

        def connect(batch: int) -> Any:
            """A fresh database's connection, which sends several statements per query."""
            conn = _mysql_connect(client_flag=_MYSQL_MULTI_STATEMENTS)
            cur = conn.cursor()
            cur.execute(f"CREATE DATABASE {prefix}_{batch + 1}")
            cur.execute(f"USE {prefix}_{batch + 1}")
            self._tables(cur)
            for sql in self.SEED_ROWS:
                cur.execute(sql)
            conn.commit()
            return conn

        def drop(conn: Any, batch: int) -> None:
            conn.rollback()
            conn.cursor().execute(f"DROP DATABASE {prefix}_{batch + 1}")
            conn.close()

        transitions = self.transitions()
        predicates = [
            _AggregatePredicate(lhs, operator, subquery, grouped=True, source=source)
            for lhs, operator, subquery, source, _ in self.CASES
        ]
        globals_ = [_AggregatePredicate(lhs, operator, subquery, grouped=False) for lhs, operator, subquery in self.GLOBAL_CASES]
        predicates += globals_
        scratch = connect(-1)
        try:
            mariadb = "mariadb" in scratch.server_version.lower()
            remedies = [p._replace(derived=True) for p in predicates]
            wrong, informative = _measure_aggregate_predicates(scratch, {*predicates, *remedies}, transitions)
        finally:
            drop(scratch, -1)
        self.assertEqual({*predicates, *remedies} - informative, set(), "predicates the states cannot tell apart from a wrong answer")
        self.assertEqual({p for p in remedies if p in wrong}, set(), "the derived-table remedy is answered wrongly")
        if mariadb:
            for case, predicate in zip(self.CASES, predicates):
                self.assertEqual(predicate in wrong, case[4], f"measured: {predicate}")
            self.assertEqual(wrong & set(globals_), set())
        else:  # MySQL 8.4 answers them all correctly
            self.assertEqual({p for p in predicates if p in wrong}, set())

        def check(batch: int, batch_predicates: Sequence[_AggregatePredicate]) -> None:
            driver = connect(batch)  # writes and reads; the manager gets a connection as users open it
            conn = _mysql_connect(f"{prefix}_{batch + 1}")
            try:
                manager = MaterializedViewManager(conn, ignore_limitations=True)
                views: List[str] = []
                for predicate in batch_predicates:
                    refused = mariadb and predicate in wrong
                    sql = predicate.view_sql()
                    if refused:
                        with self.assertRaisesRegex(UnsupportedMaterializedViewError, "derived table", msg=sql):
                            manager.register_view(f"CREATE VIEW mv{len(views)} AS {sql}")
                        conn.rollback()
                        # The remedy it names registers, and is maintained exactly.
                        sql = predicate._replace(derived=True).view_sql()
                    manager.register_view(f"CREATE VIEW mv{len(views)} AS {sql}")
                    views.append(sql)
                conn.commit()
                queries = _view_queries(views)
                _assert_views_match(self, views, _transactions(driver, [queries]), "population")
                for statements in transitions:
                    rows = _transactions(driver, [statements, queries])[len(statements):]
                    _assert_views_match(self, views, rows, "; ".join(statements))
            finally:
                conn.close()
                drop(driver, batch)

        per_batch = 8
        batches = [predicates[i : i + per_batch] for i in range(0, len(predicates), per_batch)]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda args: check(*args), enumerate(batches)))


class MembershipPredicateTests(unittest.TestCase):
    """Generated membership predicates must equal their live SELECT."""

    TABLES = (
        "CREATE TABLE x (id INTEGER PRIMARY KEY, g INTEGER, w INTEGER){0}",
        "CREATE TABLE v (id INTEGER PRIMARY KEY, g INTEGER){0}",
        "CREATE TABLE u (id INTEGER PRIMARY KEY, g INTEGER){0}",
        "CREATE TABLE s1 (c INTEGER){0}",
        "CREATE TABLE s2 (a INTEGER, b INTEGER){0}",
    )
    SEED_ROWS = (
        "INSERT INTO x VALUES (1, 1, 0), (2, 2, 1), (3, NULL, 0), (4, 4, NULL), (5, 7, 1), (7, NULL, 2)",
        "INSERT INTO v VALUES (1, 1), (2, 2), (3, 2)",
        "INSERT INTO u VALUES (1, 1), (2, NULL)",
        "INSERT INTO s1 VALUES (1)",
        "INSERT INTO s2 VALUES (1, 0)",
    )

    def _run_batch(
        self, conn: Any, driver: Any, generated: Sequence[Tuple[str, bool]], mariadb: bool,
        seed_rows: Sequence[str] = SEED_ROWS, transitions: Sequence[Sequence[str]] = _MEMBERSHIP_TRANSITIONS,
    ) -> None:
        """Registers the views over ``conn``; ``driver`` (the same connection or another to the
        same database) writes and reads."""
        _transactions(conn, [seed_rows])
        manager = MaterializedViewManager(conn, ignore_limitations=True)
        views: List[str] = []
        for sql, grouped_aggregate in generated:
            if mariadb and grouped_aggregate:
                with self.assertRaisesRegex(UnsupportedMaterializedViewError, "derived table", msg=sql):
                    manager.register_view(f"CREATE VIEW mv{len(views)} AS {sql}")
                conn.rollback()
                continue
            try:
                manager.register_view(f"CREATE VIEW mv{len(views)} AS {sql}")
            except Exception as exc:
                raise AssertionError(f"registration of {sql!r} failed: {exc}") from exc
            views.append(sql)
        conn.commit()

        queries = _view_queries(views)
        _assert_views_match(self, views, _transactions(driver, [queries]), "population")
        for statements in transitions:  # each statement its own transaction
            rows = _transactions(driver, [*([statement] for statement in statements), queries])[len(statements):]
            _assert_views_match(self, views, rows, "; ".join(statements))
        rolled_back = ("INSERT INTO v VALUES (8, NULL)", "DELETE FROM u", "UPDATE x SET g = NULL")
        _transactions(driver, [rolled_back], end="ROLLBACK")
        _assert_views_match(self, views, _transactions(driver, [queries]), "rollback")

    def _run_generated(
        self, connect: Callable[[int], Any], sqlite: bool, generated: int, per_batch: int,
        drop: Optional[Callable[[Any, int], None]] = None, extra: Sequence[Tuple[str, bool]] = (),
        mariadb: bool = False, drive: Optional[Callable[[int], Any]] = None,
    ) -> None:
        """Generated views and the regressions, in batches that each get their own
        connection (and namespace); native batches run concurrently. ``drive`` opens a
        second connection to a batch's namespace that sends several statements per query."""
        generated_views, used = _membership_views(20261205, generated, sqlite)
        expected = {f"context:{c}" for c in (*_MEMBERSHIP_CONTEXTS, *_MEMBERSHIP_LHS_CONTEXTS)} | {f"sub:{s}" for s in _MEMBERSHIP_SUBQUERIES}
        expected |= {f"row_sub:{s}" for s in _MEMBERSHIP_ROW_SUBQUERIES}
        expected |= {f"operator:{o}" for o in (("IN", "NOT IN") if sqlite else _MEMBERSHIP_OPERATORS)}
        if sqlite:
            expected |= {f"relation:{r}" for r in _MEMBERSHIP_RELATIONS} | {"row_target:relation"}
        self.assertEqual(expected - used, set(), "productions the batches never reach")

        # The aggregate predicates MariaDB refuses are the ones its own answer gets wrong, as
        # measured against the standard in this very schema and these very states.
        wrong: Set[_AggregatePredicate] = set()
        predicates = {v.aggregate for v in generated_views if v.aggregate is not None}
        if mariadb and predicates:
            scratch = connect(-1)
            driver = drive(-1) if drive is not None else scratch
            try:
                _transactions(driver, [self.SEED_ROWS])
                wrong, informative = _measure_aggregate_predicates(driver, predicates, _MEMBERSHIP_TRANSITIONS)
            finally:
                if driver is not scratch:
                    driver.close()
                if drop is not None:
                    scratch.rollback()
                    drop(scratch, -1)
                scratch.close()
            self.assertEqual(predicates - informative, set(), "predicates the states cannot tell apart from a wrong answer")
        views = [(v.sql, v.uncorrelated or v.policy or v.aggregate in wrong) for v in generated_views]
        views += list(_MEMBERSHIP_REGRESSIONS) + list(_MEMBERSHIP_SQLITE_REGRESSIONS if sqlite else extra)
        self._run_views(connect, views, sqlite, per_batch, drop, drive=drive)

    def _run_views(
        self, connect: Callable[[int], Any], views: Sequence[Tuple[str, bool]], sqlite: bool, per_batch: int,
        drop: Optional[Callable[[Any, int], None]] = None, seed_rows: Sequence[str] = SEED_ROWS,
        transitions: Sequence[Sequence[str]] = _MEMBERSHIP_TRANSITIONS, drive: Optional[Callable[[int], Any]] = None,
    ) -> None:
        batches = (len(views) + per_batch - 1) // per_batch

        def run(batch: int) -> None:
            conn = connect(batch)
            driver = conn
            try:
                mariadb = "mariadb" in str(getattr(conn, "server_version", "")).lower()
                driver = drive(batch) if drive is not None else conn
                batch_views = views[batch * per_batch : (batch + 1) * per_batch]
                self._run_batch(conn, driver, batch_views, mariadb, seed_rows, transitions)
            finally:
                if driver is not conn:
                    driver.close()
                try:
                    if drop is not None:
                        conn.rollback()
                        drop(conn, batch)
                finally:
                    conn.close()

        with warnings.catch_warnings():  # process-wide, so set outside the workers
            warnings.simplefilter("ignore")
            if sqlite:
                for batch in range(batches):
                    run(batch)
            else:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    list(pool.map(run, range(batches)))

    def _tables(self, cur: Any, suffix: str = "") -> None:
        for ddl in self.TABLES:
            cur.execute(ddl.format(suffix))
        cur.execute("CREATE VIEW pv AS SELECT g FROM v")
        if suffix:
            cur.execute("CREATE VIEW pin AS SELECT id FROM x WHERE g IN s1")

    @engine_independent
    def test_sqlite_generated_membership_predicates(self) -> None:
        def connect(_batch: int) -> sqlite3.Connection:
            conn = sqlite3.connect(":memory:")
            self._tables(conn.cursor(), " STRICT")
            return conn

        self._run_generated(connect, sqlite=True, generated=160, per_batch=16)

    @unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN is not set; native MySQL/MariaDB test only")
    def test_native_mysql_generated_membership_predicates(self) -> None:
        prefix = f"matview_member_{uuid.uuid4().hex[:8]}"

        def connect(batch: int) -> Any:
            conn = _mysql_connect()
            cur = conn.cursor()
            cur.execute(f"CREATE DATABASE {prefix}_{batch + 1}")
            cur.execute(f"USE {prefix}_{batch + 1}")
            self._tables(cur)
            conn.commit()
            return conn

        def drop(conn: Any, batch: int) -> None:
            conn.cursor().execute(f"DROP DATABASE {prefix}_{batch + 1}")

        probe = _mysql_connect()
        mariadb = "mariadb" in probe.server_version.lower()
        probe.close()
        extra = _MEMBERSHIP_MYSQL_SYNTAX + (_MEMBERSHIP_MARIADB_SYNTAX if mariadb else ())
        self._run_generated(
            connect, sqlite=False, generated=96, per_batch=8, drop=drop, extra=extra, mariadb=mariadb,
            drive=lambda batch: _mysql_connect(f"{prefix}_{batch + 1}", client_flag=_MYSQL_MULTI_STATEMENTS),
        )


    @engine_independent
    def test_mysql_guard_applies_to_comparisons_that_may_be_constant(self) -> None:
        """The guard wraps the left side of an ordering ANY/ALL in a WHERE or JOIN .. ON, and only that
        left side, exactly where it may be a column of a const table; the other predicates, a left side
        that surely varies, and any comparison in a HAVING are the engine's (the native tests show the
        guard is needed there and not elsewhere)."""
        body = "SELECT v.g FROM v"
        for context, (template, left_sides, _, guarded) in _MEMBERSHIP_LHS_CONTEXTS.items():
            for lhs in left_sides:
                for operator in _MEMBERSHIP_ORDERING_OPERATORS:
                    sql = template.format(p=f"{lhs} {operator} ({body})")
                    # Byte for byte the text it was, plus the wrapper around the left side.
                    expected = template.format(p=f"{_GUARD_WRAPPER}{lhs}) {operator} ({body})") if guarded else sql
                    self.assertEqual(guard_mysql_quantified_comparisons(sql), expected, context)
                for operator in ("IN", "NOT IN", "= ANY", "= SOME", "<> ALL"):
                    sql = template.format(p=f"{lhs} {operator} ({body})")
                    self.assertEqual(guard_mysql_quantified_comparisons(sql), sql, f"{context}: {sql}")
        cases = {  # what the review of the first guard found wrong, and the ways a table gets tied to a value
            "SELECT a, COUNT(*) AS n FROM x GROUP BY a HAVING a >= ANY (SELECT g FROM v)": False,
            "SELECT x.w, COUNT(*) AS n FROM x WHERE x.id = 1 GROUP BY x.w HAVING x.w > ALL (SELECT v.g FROM v)": False,
            "SELECT id FROM x WHERE a > ALL (SELECT g FROM v)": False,
            "SELECT x.id FROM x WHERE IF(x.k = 1, 'y', 'n') = 'y' AND x.a > ALL (SELECT v.g FROM v)": True,
            "SELECT x.id FROM x JOIN y ON y.k = x.k WHERE a > ALL (SELECT g FROM v)": False,
            "SELECT x.id FROM x JOIN y ON y.k = x.k WHERE x.k = 1 AND a > ALL (SELECT g FROM v)": True,
            "SELECT x.id FROM x JOIN y ON y.k = x.k JOIN z ON z.k = y.k, (SELECT 1 AS m) AS d WHERE d.m = x.k AND z.g > ALL (SELECT g FROM v)": True,
            "SELECT x.id FROM x JOIN y ON y.k = x.k JOIN z ON z.k = y.j WHERE x.k > 1 AND z.g > ALL (SELECT g FROM v)": False,
            "SELECT x.id FROM x JOIN u ON u.id = (SELECT MAX(v.id) FROM v) WHERE u.g > ALL (SELECT g FROM v)": True,
            "SELECT x.id FROM x WHERE x.k IN (SELECT 1) AND x.g > ALL (SELECT g FROM v)": True,
            "SELECT x.id FROM x JOIN u USING (id) WHERE u.g > ALL (SELECT v.g FROM v)": True,
            "SELECT x.id FROM x NATURAL JOIN u WHERE g > ALL (SELECT v.g FROM v)": True,
            "SELECT x.id FROM x WHERE x.g > ALL (SELECT v.g FROM v) AND x.id <=> 1": True,
            "SELECT x.id FROM x, u WHERE x.g > ALL (SELECT v.g FROM v) AND u.id = 1": False,  # u is tied, x is not
            "SELECT x.id FROM x, u WHERE u.id = 1 AND (x.g + u.g) > ALL (SELECT v.g FROM v)": False,
            # An outer scanned row makes a correlated left side vary; a name that two scopes bind resolves to the inner.
            "SELECT x.id FROM x WHERE EXISTS (SELECT 1 FROM u WHERE x.g > ALL (SELECT v.g FROM v))": False,
            "SELECT x.id FROM x WHERE EXISTS (SELECT 1 FROM u WHERE u.id = 1 AND u.g > ALL (SELECT v.g FROM v))": True,
            "SELECT d.id FROM (SELECT x.id FROM x WHERE x.id = 1) AS d, x WHERE x.g > ALL (SELECT v.g FROM v)": False,
            "SELECT x.id FROM x, (SELECT u.g AS m FROM u) AS d WHERE d.m + x.g > ALL (SELECT v.g FROM v)": False,
            "SELECT x.id FROM x WHERE (SELECT d.m FROM (SELECT 3 AS m) AS d) > ALL (SELECT v.g FROM v)": False,
            "SELECT x.id FROM x, (SELECT 3 AS m) AS d WHERE (SELECT d.m + 0) > ALL (SELECT v.g FROM v)": True,
        }
        for sql, guarded in cases.items():
            self.assertEqual(guard_mysql_quantified_comparisons(sql) != sql, guarded, sql)
        for chain in ("d.m = 4", "d.m <> 0", "d.m <=> 4"):
            with self.subTest(chain=chain), self.assertRaisesRegex(UnsupportedMaterializedViewError, "Parenthesize"):
                guard_mysql_quantified_comparisons(f"SELECT x.id FROM x, (SELECT 3 AS m) AS d WHERE {chain} > ALL ({body})")
            # The parenthesized forms the refusal asks for are accepted, whichever comparison is meant.
            for meant in (f"({chain}) > ALL ({body})", f"{chain.split()[0]} {chain.split()[1]} ({chain.split()[2]} > ALL ({body}))"):
                guard_mysql_quantified_comparisons(f"SELECT x.id FROM x, (SELECT 3 AS m) AS d WHERE {meant}")

    def test_mysql_guard_wraps_exactly_the_left_side_the_text_shows(self) -> None:
        """Where a left side starts and ends is decided by the text, not by what else parses: the longest
        operand, nested and repeated comparisons, parentheses, comments, CASE, a subquery as the left side
        and a row (not rewritten by the server, so not wrapped)."""
        w = _GUARD_WRAPPER
        d = "FROM x, (SELECT MAX(u.g) AS m FROM u) AS d WHERE"
        cases = {
            f"SELECT x.id {d} 1 + d.m > ALL (SELECT v.g FROM v) AND d.m > ALL (SELECT v.g FROM v)":
                f"SELECT x.id {d} {w}1 + d.m) > ALL (SELECT v.g FROM v) AND {w}d.m) > ALL (SELECT v.g FROM v)",
            f"SELECT x.id {d} x.id = 1 AND NOT d.m >= SOME (SELECT v.g FROM v) OR x.w < 2":
                f"SELECT x.id {d} x.id = 1 AND NOT {w}d.m) >= SOME (SELECT v.g FROM v) OR x.w < 2",
            f"SELECT x.id {d} d.m > ALL (SELECT v.g FROM v) AND d.m > ALL (SELECT v.g FROM v)":
                f"SELECT x.id {d} {w}d.m) > ALL (SELECT v.g FROM v) AND {w}d.m) > ALL (SELECT v.g FROM v)",
            f"SELECT x.id {d} (d.m) /* c */ <= ALL (SELECT v.g FROM v)":
                f"SELECT x.id {d} {w}(d.m)) /* c */ <= ALL (SELECT v.g FROM v)",
            f"SELECT x.id {d} /* c */ CASE WHEN d.m THEN 1 END -- c\n > ALL (SELECT v.g FROM v)":
                f"SELECT x.id {d} /* c */ {w}CASE WHEN d.m THEN 1 END) -- c\n > ALL (SELECT v.g FROM v)",
            f"SELECT x.id {d} (SELECT MAX(v.g) FROM v WHERE d.m > ALL (SELECT 1)) > ALL (SELECT v.g FROM v)":
                f"SELECT x.id {d} {w}(SELECT MAX(v.g) FROM v WHERE {w}d.m) > ALL (SELECT 1))) > ALL (SELECT v.g FROM v)",
            f"SELECT x.id {d} d.m BETWEEN 1 AND 5 AND (d.m, 1) > ALL (SELECT v.g, 1 FROM v)":
                f"SELECT x.id {d} d.m BETWEEN 1 AND 5 AND (d.m, 1) > ALL (SELECT v.g, 1 FROM v)",
            f"SELECT IF(d.m > ALL (SELECT v.g FROM v), 1, 2) {d[:-5]} WHERE x.id > 0":
                f"SELECT IF(d.m > ALL (SELECT v.g FROM v), 1, 2) {d[:-5]} WHERE x.id > 0",  # a select list is the engine's
        }
        for sql, expected in cases.items():
            self.assertEqual(guard_mysql_quantified_comparisons(sql), expected)

    def test_mysql_guard_refuses_what_it_cannot_place_and_checks_what_it_wrote(self) -> None:
        """A comparison the guard cannot locate in the text, or a result that does not parse back to
        the view it started from, is refused with the derived-table remedy, which itself is guarded."""
        from unittest import mock

        from matview.dialects import mysql as mysql_dialect

        sql = "SELECT x.id FROM x, (SELECT MAX(u.g) AS m FROM u) AS d WHERE d.m + 1 > ALL (SELECT v.g FROM v)"
        with mock.patch.object(mysql_dialect, "_locate_left_sides", return_value=[]):
            with self.assertRaisesRegex(UnsupportedMaterializedViewError, "derived table"):
                guard_mysql_quantified_comparisons(sql)
        node = next(n for n in parse_sql_ast(sql, dialect=Dialect.MYSQL).walk() if isinstance(n, sqlglot_exp.GT))
        with mock.patch.object(mysql_dialect, "_locate_left_sides", return_value=[(0, 6, node)]):  # "SELECT": not a left side
            with self.assertRaisesRegex(UnsupportedMaterializedViewError, "derived table"):
                guard_mysql_quantified_comparisons(sql)
        remedy = "SELECT x.id FROM x, (SELECT d.m + 1 AS k FROM (SELECT MAX(u.g) AS m FROM u) AS d) AS e WHERE e.k > ALL (SELECT v.g FROM v)"
        self.assertEqual(
            guard_mysql_quantified_comparisons(remedy), remedy.replace("WHERE e.k", f"WHERE {_GUARD_WRAPPER}e.k)"),
        )

    # Views over generated expressions, by where the expression stands: in the select list, in a subquery's
    # select list, or as the left side of the guarded comparison ({l}).
    _EXPRESSION_VIEWS = {
        "select": "SELECT x.id, {e} AS e FROM x CROSS JOIN (SELECT MAX(u.g) AS m FROM u) AS d WHERE {l} > ALL (SELECT v.g FROM v)",
        "where": "SELECT x.id FROM x CROSS JOIN (SELECT MAX(u.g) AS m FROM u) AS d WHERE {l} > ALL (SELECT v.g FROM v)",
        "on": "SELECT x.id FROM x JOIN (SELECT MAX(u.g) AS m FROM u) AS d ON {l} <= ANY (SELECT v.g FROM v)",
        "body": "SELECT x.id FROM x CROSS JOIN (SELECT MAX(u.g) AS m FROM u) AS d WHERE {l} < ALL (SELECT {e} FROM v)",
    }
    # The select items that regenerating the view's SQL used to break (review of the first guard).
    _EXPRESSION_REGRESSIONS = (
        '"dq"', 'CONCAT(x.id, "w")', 'CONCAT(x.s, "s")', "CAST(x.f AS REAL)",
    )
    # Binary-string literals as a select item are typed as text by the view's table (TODO.md: expression
    # result types), whatever the guard does: the native test leaves them out, the text test keeps them.
    _BINARY_ATOMS = frozenset({"hex", "hex_x", "bit", "bit_0b", "binary_introducer"})

    @staticmethod
    def _expression_views(seed: int, per_view: int, native: bool = False) -> Tuple[List[Tuple[str, str, str, str]], Set[str]]:
        """(position, expression, view, the view as guarded) for every generated expression in each
        position: in the select list and a subquery's (the guard must leave it alone), and as the left
        side (where it is wrapped)."""
        columns = {
            name: atom for name, atom in (_EXPRESSION_COLUMN_ATOMS | _EXPRESSION_LITERAL_ATOMS).items()
            if not (native and name in MembershipPredicateTests._BINARY_ATOMS)
        }
        outer, used = _expression_space(seed, per_view, columns, commented=True)
        left, used_left = _expression_space(seed + 1, per_view, {"m": "d.m", "quoted": "`d`.`m`"}, commented=False)
        views: List[Tuple[str, str, str, str]] = []
        templates = MembershipPredicateTests._EXPRESSION_VIEWS
        selected = [e for e, _ in outer] + list(MembershipPredicateTests._EXPRESSION_REGRESSIONS)
        for e, (lhs, loose) in zip(selected, left * 2):
            lhs = f"({lhs})" if loose else lhs
            for position, template in templates.items():
                left_side = "d.m" if position in ("select", "body") else lhs
                views.append((
                    position, e, template.format(e=e, l=left_side), template.format(e=e, l=f"{_GUARD_WRAPPER}{left_side})"),
                ))
        return views, used | {f"left_{u}" for u in used_left}

    def test_mysql_guard_leaves_every_byte_outside_the_left_side_alone(self) -> None:
        """Regenerating the SQL changes what it means (``"w"`` becomes a column, ``CAST(x AS REAL)`` a
        ``FLOAT``, ``INTERVAL(x, 1, 15)`` a syntax error): the result is the original text with the
        wrapper around the left side, for generated expressions anywhere around and inside it."""
        views, used = self._expression_views(20261206, 150)
        wanted = {f"atom:{a}" for a in (*_EXPRESSION_COLUMN_ATOMS, *_EXPRESSION_LITERAL_ATOMS)}
        wanted |= {f"form:{f}" for f in _EXPRESSION_FORMS}
        self.assertEqual(wanted - used, set(), "productions never reached")
        self.assertGreater(len(views), 500)
        for _, _, sql, expected in views:
            self.assertEqual(guard_mysql_quantified_comparisons(sql), expected)

    @unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN is not set; native MySQL/MariaDB test only")
    def test_native_mysql_guarded_views_with_generated_expressions_match_the_live_view(self) -> None:
        """The views of the test above, the expressions in the select list and as the left side (the
        subquery's own text is the server's to evaluate, and byte-identical by the test above), are
        registered and equal to the live view (rows, values, Python types) after population and every
        transition, except those the server cannot run as a statement and those whose select item already
        differs without any guard (TODO.md): each select item is first tried in a view of its own."""
        import pymysql

        parsed = urllib.parse.urlparse(os.environ["MYSQL_DSN"])
        prefix = f"matview_expr_{uuid.uuid4().hex[:8]}"
        tables = (
            "CREATE TABLE x (id INT PRIMARY KEY, g INT, w INT, s VARCHAR(20), f DOUBLE, d DECIMAL(10, 3), dt DATETIME(3), b VARBINARY(10))",
            "CREATE TABLE u (id INT PRIMARY KEY, g INT)", "CREATE TABLE v (id INT PRIMARY KEY, g INT)",
        )
        seed_rows = (
            "INSERT INTO x VALUES (1, 1, 1, 'a', 0.1, 1.5, '2020-01-31 10:00:00.5', 'A'), (2, 2, 0, 'Ab\\\\c', 1e300, -2.25, "
            "'1999-12-31 23:59:59', x'00ff'), (3, NULL, NULL, NULL, NULL, NULL, NULL, NULL), (4, 4, -7, '10', -0.0, 0.001, "
            "'2020-02-29 00:00:00', ''), (5, 7, 63, 'é ', 3.3, 999999.999, '2000-01-01', 'a ')",
            "INSERT INTO v VALUES (1, 1), (2, 2), (3, 2)", "INSERT INTO u VALUES (1, 1), (2, NULL)",
        )
        transitions = (
            ("INSERT INTO v VALUES (4, 4), (5, NULL)",), ("DELETE FROM v",), ("INSERT INTO u VALUES (3, 3)",),
            ("INSERT INTO x VALUES (6, NULL, 5, 'dq', 0.1, 0.5, NULL, NULL)", "UPDATE x SET s = 'w', f = 2.5 WHERE id = 1"),
            ("INSERT INTO v VALUES (1, 1), (2, 2)",), ("DELETE FROM u",), ("DELETE FROM v WHERE g = 1",), ("DELETE FROM v",),
        )

        def connect(batch: int) -> Any:
            conn = pymysql.connect(
                host=parsed.hostname or "127.0.0.1", port=parsed.port or 3306, user=parsed.username or "root",
                password=parsed.password or "", autocommit=False,
            )
            cur = conn.cursor()
            cur.execute(f"CREATE DATABASE {prefix}_{batch}")
            cur.execute(f"USE {prefix}_{batch}")
            for ddl in tables:
                cur.execute(ddl)
            conn.commit()
            return conn

        def drop(conn: Any, batch: int) -> None:
            conn.cursor().execute(f"DROP DATABASE {prefix}_{batch}")

        views, _ = self._expression_views(20261207, 32, native=True)
        probe = connect(9999)
        try:
            if "mariadb" in probe.server_version.lower():
                self.skipTest("the guard is MySQL's; MariaDB has its own")
            cur = probe.cursor()
            for sql in seed_rows:
                cur.execute(sql)
            candidates = list(views)
            # A view the server fails to run as a statement in some state (a text compared with a number
            # in strict mode, say) cannot be maintained by a trigger either: what it rejects says nothing.
            for statements in ((), *transitions):
                for statement in statements:
                    cur.execute(statement)
                for view in list(candidates):
                    try:
                        cur.execute(f"CREATE TEMPORARY TABLE probe AS {view[2]}")
                    except pymysql.MySQLError:
                        candidates.remove(view)
                    else:
                        cur.execute("DROP TEMPORARY TABLE probe")
        finally:
            drop(probe, 9999)
            probe.close()

        items = sorted({e for position, e, _, _ in candidates if position == "select"} - set(self._EXPRESSION_REGRESSIONS))

        def maintained_alone(index: int) -> bool:
            conn = connect(index)
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    self._run_batch(conn, conn, [(f"SELECT x.id, {items[index]} AS e FROM x", False)], False, seed_rows, transitions)
                return True
            except (AssertionError, pymysql.MySQLError):
                return False
            finally:
                conn.rollback()
                drop(conn, index)
                conn.close()

        with ThreadPoolExecutor(max_workers=4) as pool:
            typed_wrongly = {e for e, ok in zip(items, pool.map(maintained_alone, range(len(items)))) if not ok}
        self.assertGreaterEqual(len(items) - len(typed_wrongly), 8, f"too few select items are maintained alone: {typed_wrongly}")
        pinned = set(self._EXPRESSION_REGRESSIONS)  # the shapes the review broke stay in, whatever they do alone
        accepted = [
            (sql, False) for position, e, sql, _ in candidates
            if position in ("where", "on") or (position == "select" and (e in pinned or e not in typed_wrongly))
        ]
        self.assertGreater(len(accepted), 0.3 * len(views), "the generated expressions must mostly be valid")
        self._run_views(connect, accepted, sqlite=False, per_batch=8, drop=drop, seed_rows=seed_rows, transitions=transitions)

    @unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN is not set; native MySQL/MariaDB test only")
    def test_native_mysql_membership_writes_stay_linear(self) -> None:
        """A write reads a number of rows that grows with the tables, not with their product: no
        guard may re-run the subquery per row of a scanned table. Each view's rows read by one write
        (counted by the server, so not timing) are taken at two table sizes; linear growth doubles
        them, a quadratic plan quadruples them."""
        views = {
            "all": "SELECT x.id FROM x WHERE x.g > ALL (SELECT v.g FROM v)",
            "unqualified": "SELECT id FROM x WHERE g > ALL (SELECT g FROM v)",
            "not_any": "SELECT x.id FROM x WHERE NOT (x.g > ANY (SELECT v.g FROM v))",
            "and_all": "SELECT x.id FROM x WHERE x.w = 1 AND x.g < ALL (SELECT v.g FROM v)",
            "pinned": "SELECT id FROM x WHERE w = 1 AND g >= ANY (SELECT g FROM v)",
            "joined": "SELECT x.id FROM x JOIN v ON v.id = x.id WHERE x.g > ALL (SELECT v2.g FROM v AS v2)",
            "key": "SELECT x.id FROM x, v WHERE v.id = 1 AND v.g > ALL (SELECT v2.g FROM v AS v2)",
            "having": "SELECT w, COUNT(*) AS n FROM x GROUP BY w HAVING w < ALL (SELECT g FROM v)",
            "not_in": "SELECT x.id FROM x WHERE x.g NOT IN (SELECT v.g FROM v)",
            "derived": "SELECT d.w, d.s FROM (SELECT x.w, SUM(x.g) AS s FROM x GROUP BY x.w) AS d "
            "WHERE d.s > ALL (SELECT v.g FROM v)",
        }

        def rows_read(case: Tuple[str, int]) -> int:
            """Rows the server reads to maintain the view named by ``case`` for one write to each table."""
            name, x_rows = case
            v_rows = x_rows // 10
            database = f"matview_cost_{uuid.uuid4().hex[:8]}"
            conn = _mysql_connect()
            cur = conn.cursor()
            cur.execute(f"CREATE DATABASE {database}")
            try:
                cur.execute(f"USE {database}")
                cur.execute("CREATE TABLE x (id INT PRIMARY KEY, g INT, w INT, KEY (g), KEY (w))")
                cur.execute("CREATE TABLE v (id INT PRIMARY KEY, g INT, KEY (g))")
                rng = random.Random(1)
                cur.executemany(
                    "INSERT INTO x VALUES (%s, %s, %s)",
                    [(i, None if i % 50 == 0 else rng.randrange(10000), i % (x_rows // 20)) for i in range(x_rows)],
                )
                cur.executemany("INSERT INTO v VALUES (%s, %s)", [(i, rng.randrange(10000)) for i in range(v_rows)])
                conn.commit()
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    MaterializedViewManager(conn, ignore_limitations=True).register_view(f"CREATE VIEW mv AS {views[name]}")
                conn.commit()
                total = 0
                for statement in (f"INSERT INTO v VALUES ({v_rows}, 5000)", f"INSERT INTO x VALUES ({x_rows}, 5000, 1)"):
                    cur.execute("SHOW SESSION STATUS LIKE 'Handler_read%'")
                    before = {key: int(value) for key, value in cur.fetchall()}
                    cur.execute(statement)
                    conn.commit()
                    cur.execute("SHOW SESSION STATUS LIKE 'Handler_read%'")
                    total += sum(int(value) - before[key] for key, value in cur.fetchall())
                cur.execute("SELECT * FROM mv")
                maintained = sorted(map(repr, cur.fetchall()))
                cur.execute(views[name])
                self.assertEqual(maintained, sorted(map(repr, cur.fetchall())), views[name])
                return total
            finally:
                conn.rollback()
                cur.execute(f"DROP DATABASE {database}")
                conn.close()

        sizes = (500, 1000)
        cases = [(name, size) for name in views for size in sizes]
        with ThreadPoolExecutor(max_workers=4) as pool:
            reads = dict(zip(cases, pool.map(rows_read, cases)))
        # Reading a few rows per row of the tables is linear (the plans differ by an index choice; the
        # statistics move it between runs); re-running the subquery for each row of a scanned table
        # reads about x_rows * v_rows / 10 rows, more than 4 times this at both sizes.
        for (name, size), read in reads.items():
            self.assertLess(read, 12 * size, f"{views[name]} read {read} rows for one write to each table of {size} rows")

    @unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN is not set; native MySQL/MariaDB test only")
    def test_native_mysql_quantified_subqueries_are_registered_as_the_server_accepts_them(self) -> None:
        """A view is registered exactly when the server accepts its SELECT, and then maintained: bodies a
        quantified comparison takes that a derived table does not (an unaggregated column under GROUP BY,
        DISTINCT with an ORDER BY of another column), and one it rejects (LIMIT), in a WHERE the guard
        keeps fresh and in one it leaves alone."""
        import pymysql

        parsed = urllib.parse.urlparse(os.environ["MYSQL_DSN"])
        bodies = (
            "SELECT v.g FROM v", "SELECT v.g FROM v GROUP BY v.id % 2", "SELECT v.g FROM v GROUP BY v.g",
            "SELECT DISTINCT v.g FROM v ORDER BY v.id", "SELECT v.g FROM v ORDER BY v.id",
            "SELECT v.g FROM v ORDER BY v.g LIMIT 2", "SELECT v.g FROM v LIMIT 1", "SELECT v.g FROM v WHERE v.id = x.w LIMIT 1",
            "SELECT v.g FROM v UNION SELECT u.g FROM u ORDER BY 1", "SELECT v.g FROM v UNION ALL SELECT u.g FROM u LIMIT 3",
            "SELECT MAX(v.g) FROM v", "SELECT v.g FROM v WHERE v.id = x.w", "SELECT v.g, v.id FROM v",
            "SELECT v.g FROM v GROUP BY v.g HAVING COUNT(*) > 1 ORDER BY v.g",
        )
        contexts = (
            "SELECT x.id FROM x WHERE x.w = 1 AND x.g > ANY ({b})",
            "SELECT x.id FROM x, (SELECT 3 AS m) AS d WHERE NOT (d.m <= ALL ({b}))",
            "SELECT x.id FROM x WHERE x.g < ALL ({b})",
        )
        prefix = f"matview_body_{uuid.uuid4().hex[:8]}"

        def in_database(index: int, work: Callable[[Any, Any], None]) -> None:
            conn = pymysql.connect(
                host=parsed.hostname or "127.0.0.1", port=parsed.port or 3306, user=parsed.username or "root",
                password=parsed.password or "", autocommit=False,
            )
            cur = conn.cursor()
            cur.execute(f"CREATE DATABASE {prefix}_{index}")
            try:
                cur.execute(f"USE {prefix}_{index}")
                self._tables(cur)
                conn.commit()
                work(conn, cur)
            finally:
                conn.rollback()
                cur.execute(f"DROP DATABASE {prefix}_{index}")
                conn.close()

        accepted: List[Tuple[str, bool]] = []
        rejected: List[str] = []

        def probe(_conn: Any, cur: Any) -> None:
            for template in contexts:
                for body in bodies:
                    sql = template.format(b=body)
                    try:
                        cur.execute(sql)
                        cur.fetchall()
                        accepted.append((sql, False))
                    except pymysql.MySQLError:
                        rejected.append(sql)

        def refuse(conn: Any, cur: Any) -> None:
            manager = MaterializedViewManager(conn, ignore_limitations=True)
            for index, sql in enumerate(rejected):
                with self.assertRaises(Exception, msg=sql):
                    manager.register_view(f"CREATE VIEW rejected{index} AS {sql}")
                conn.rollback()
                cur.execute("SHOW TABLES LIKE %s", (f"%rejected{index}",))
                self.assertEqual(cur.fetchall(), (), sql)

        in_database(0, probe)
        # The bodies must cover both outcomes, or the test would prove nothing.
        self.assertTrue(any("LIMIT 2" in sql for sql in rejected) and any("GROUP BY v.id % 2" in sql for sql, _ in accepted))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            chunk = 8  # a connection keeps every view's triggers: bound them
            for index in range(0, len(accepted), chunk):
                in_database(1 + index // chunk, lambda conn, _cur, views=accepted[index : index + chunk]: self._run_batch(conn, conn, views, mariadb=False))
            in_database(999, refuse)

    @engine_independent
    def test_mariadb_guard_leaves_filters_and_mysql_alone(self) -> None:
        """Only MariaDB gets the guard, and not where NULL and FALSE filter alike. A
        quantified comparison that is a condition keeps its predicate there (the
        engine's own plan of ``> ALL``); any other predicate is guarded by a CASE."""
        schema = "CREATE TABLE x (id INT PRIMARY KEY, g INT, __mv_probe INT); CREATE TABLE v (id INT PRIMARY KEY, g INT);"
        # (CASE guards, condition guards); also beside a column named like the guard's probe.
        views = {
            "SELECT x.__mv_probe FROM x WHERE x.g > ALL (SELECT v.g FROM v INTERSECT SELECT v.g FROM v)": (0, 1),
            "SELECT x.id FROM x WHERE x.g IN (SELECT v.g FROM v) AND (x.id = ANY (SELECT v.id FROM v) OR x.id = 1)": (0, 0),
            "SELECT x.id FROM x WHERE x.g > ALL (SELECT v.g FROM v)": (0, 1),
            "SELECT x.id FROM x WHERE NOT (x.g > ANY (SELECT v.g FROM v)) AND x.g <> ALL (SELECT v.g FROM v)": (0, 2),
            "SELECT x.id FROM x WHERE NOT (x.g IN (SELECT v.g FROM v))": (1, 0),
            "SELECT x.id, x.g > ALL (SELECT v.g FROM v) AS f FROM x": (1, 0),
            "SELECT x.id, x.g IN (SELECT v.g FROM v) AS f FROM x WHERE x.g NOT IN (SELECT v.g FROM v)": (2, 0),
            "SELECT x.id, x.g IN (1, 2) AS a, x.g IN (SELECT v.g FROM v) AS b FROM x": (1, 0),
        }
        for sql, (case_guards, condition_guards) in views.items():
            for version in ("mariadb-11.8", "mysql-8.4"):
                mariadb = version.startswith("mariadb")
                plan = generate_materialized_view(
                    schema, f"CREATE VIEW mv AS {sql}", dialect=Dialect.MYSQL,
                    engine_version=parse_engine_version(version), ignore_limitations=True,
                )
                self.assertEqual(plan.initial_populate_sql.count("CASE WHEN ("), case_guards if mariadb else 0, f"{version} {sql}")
                self.assertEqual(
                    plan.initial_populate_sql.count("OR (NOT ((x.g) IS NULL) AND"), condition_guards if mariadb else 0,
                    f"{version} {sql}",
                )

    @engine_independent
    def test_mariadb_refuses_predicates_it_reads_or_bounds_differently(self) -> None:
        """Operands MariaDB binds differently than the parser, and unbounded guard
        nesting, are refused (the parenthesized remedies run in the native test)."""
        schema = "CREATE TABLE x (id INT PRIMARY KEY, g INT); CREATE TABLE v (id INT PRIMARY KEY, g INT);"
        subquery = "(SELECT v.g FROM v)"
        nested = f"x.g IN {subquery}"
        for _ in range(6):
            nested = f"x.g IN (SELECT {nested} FROM v)"
        refused = {
            f"x.g BETWEEN 0 AND 3 IN {subquery}": "Parenthesize",
            f"x.g NOT BETWEEN 5 AND x.id NOT IN {subquery}": "Parenthesize",
            f"x.g LIKE '1' NOT IN {subquery}": "Parenthesize",
            f"x.g = x.id < ALL {subquery}": "Parenthesize",
            f"x.g <=> x.id >= ANY {subquery}": "Parenthesize",
            f"x.g <> x.id + 1 <= SOME {subquery}": "Parenthesize",
            f"(SELECT MAX(v.g) FROM v) IN {subquery}": "derived table",
            f"((SELECT v.g FROM v ORDER BY v.id LIMIT 1)) > ALL {subquery}": "derived table",
            f"COUNT(*) IN {subquery}": "derived table",
            f"MAX(x.g) NOT IN {subquery}": "derived table",
            f"MIN(x.g) > ALL {subquery}": "derived table",  # no GROUP BY: read from an index
            f"SUM(x.g) IN {subquery}": "derived table",  # outside a HAVING
            f"COUNT(*) > ALL {subquery}": "derived table",
            f"COUNT(DISTINCT x.g) IN {subquery}": "derived table",
            f"JSON_ARRAYAGG(x.g) IN {subquery}": "derived table",
            f"(SELECT SUM(x.g)) IN {subquery}": "derived table",
            nested: "nested more than 6 deep",
        }

        def generate(item: str) -> None:
            generate_materialized_view(
                schema, f"CREATE VIEW mv AS SELECT {item} AS f FROM x", dialect=Dialect.MYSQL,
                engine_version=parse_engine_version("mariadb-11.8"), ignore_limitations=True,
            )

        for item, remedy in refused.items():
            with self.subTest(item=item), self.assertRaisesRegex(UnsupportedMaterializedViewError, remedy):
                generate(item)
        for item in (
            f"(SELECT MAX(v.g) FROM v WHERE v.id = x.id) IN {subquery}",  # correlated, with its own aggregate
            f"x.g = x.id IN {subquery}",
            f"x.g < x.id = ANY {subquery}",
            f"x.g LIKE '1' IN {subquery}",
        ):
            with self.subTest(item=item):
                generate(item)

        def generate_having(condition: str) -> None:
            generate_materialized_view(
                schema, f"CREATE VIEW mv AS SELECT x.id AS k, COUNT(*) AS n FROM x GROUP BY x.id HAVING {condition}",
                dialect=Dialect.MYSQL, engine_version=parse_engine_version("mariadb-11.8"), ignore_limitations=True,
            )

        for condition in (
            f"COUNT(*) IN {subquery}", f"MAX(x.g) <> ALL {subquery}", f"NOT (MIN(x.g) = ANY {subquery})",
            f"COALESCE(MAX(x.g), 0) IN {subquery}",
            f"COUNT(DISTINCT x.g) = ANY {subquery}",
        ):
            with self.subTest(having=condition), self.assertRaisesRegex(UnsupportedMaterializedViewError, "derived table"):
                generate_having(condition)
        for condition in (
            f"SUM(x.g) IN {subquery}", f"AVG(x.g) NOT IN {subquery}", f"COUNT(DISTINCT x.g) > ANY {subquery}",
            f"COUNT(*) > ALL {subquery}", f"MIN(x.g) <= ANY {subquery}", f"NOT (MAX(x.g) + 0 < ALL {subquery})",
            f"SUM(x.g) IN {subquery} AND COUNT(*) > 1",
        ):
            with self.subTest(having=condition):
                generate_having(condition)

    @engine_independent
    def test_sqlite_in_relation_spellings(self) -> None:
        """The spellings this SQLite build cannot run: table-valued functions of one column."""
        spelled = {
            "SELECT g IN series(1, (2)) FROM t": "SELECT g IN (SELECT * FROM series(1, (2))) FROM t",
            "SELECT g NOT IN main.f((SELECT x IN s1), 2) FROM t":
                "SELECT g NOT IN (SELECT * FROM main.f((SELECT x IN (SELECT * FROM s1)), 2)) FROM t",
            "SELECT 'a IN s1', g IN (1) FROM t -- g IN s1": "SELECT 'a IN s1', g IN (1) FROM t -- g IN s1",
        }
        for written, read in spelled.items():
            self.assertEqual(_spell_sqlite_in_relation(written, Dialect.SQLITE), read, written)
        self.assertEqual(_spell_sqlite_in_relation("SELECT g IN s1", Dialect.POSTGRES), "SELECT g IN s1")

    @engine_independent
    def test_sqlite_in_table_keeps_the_rewrite_remedies(self) -> None:
        def remedies(where: str) -> str:
            conn = sqlite3.connect(":memory:")
            try:
                conn.executescript("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, r REAL); CREATE TABLE s1 (c INTEGER);")
                with self.assertRaises(UnsupportedMaterializedViewError) as raised:
                    MaterializedViewManager(conn).register_view(
                        f"CREATE VIEW mv AS SELECT g, SUM(r) AS s FROM t WHERE {where} GROUP BY g"
                    )
                return str(raised.exception).partition("Remedies:")[2]
            finally:
                conn.close()

        spelled = remedies("g IN (SELECT c FROM s1)")
        self.assertIn("rewrite SUM(r)", spelled)
        self.assertEqual(remedies("g IN s1"), spelled)

    @engine_independent
    def test_sqlite_join_aggregate_having_subquery(self) -> None:
        """A subquery in the HAVING of a join aggregate is read by the reader view,
        so the algebraic strategy keeps it and a write costs the same at any table
        size (VM steps, not time). A correlated one whose inner table has a column
        of the outer column's name must not have it captured: such a view is
        maintained some other way, and equals its SELECT after every write."""
        join = "SELECT x.w, COUNT(*) AS n FROM x JOIN u ON u.id = x.id GROUP BY x.w HAVING "
        tables = (
            "CREATE TABLE x (id INTEGER PRIMARY KEY, g INTEGER, w INTEGER) STRICT",
            "CREATE TABLE u (id INTEGER PRIMARY KEY, g INTEGER) STRICT",
            "CREATE TABLE v (id INTEGER PRIMARY KEY, g INTEGER) STRICT",
            "CREATE TABLE z (id INTEGER PRIMARY KEY, w INTEGER) STRICT",
        )
        transitions = (
            "INSERT INTO v VALUES (3, 3)", "INSERT INTO u VALUES (9000, 1)", "INSERT INTO x VALUES (9000, 2, 1)",
            "UPDATE z SET w = 1 WHERE id = 2", "DELETE FROM v", "INSERT INTO z VALUES (4, 2)", "UPDATE x SET w = 2",
        )
        maintained = {
            join + "x.w IN (SELECT v.g FROM v)": True,
            join + "x.w NOT IN (SELECT v.g FROM v)": True,
            join + "EXISTS (SELECT 1 FROM v WHERE v.g = x.w)": True,
            join + "EXISTS (SELECT 1 FROM v WHERE v.g = x.w AND v.id IN (SELECT u.id FROM u WHERE u.g = 1))": True,
            join + "EXISTS (SELECT 1 FROM z WHERE z.id = x.w)": False,
            join + "EXISTS (SELECT 1 FROM z WHERE z.w = x.w)": False,
            join + "x.w IN (SELECT z.id FROM z WHERE z.w > x.w)": False,
            join + "EXISTS (SELECT 1 FROM v WHERE v.g = x.w AND v.id IN (SELECT z.id FROM z WHERE z.w = x.w))": False,
        }

        def connect(rows: int) -> sqlite3.Connection:
            conn = sqlite3.connect(":memory:")
            for ddl in tables:
                conn.execute(ddl)
            conn.executemany("INSERT INTO x VALUES (?, ?, ?)", [(i, i % 5, i % 7) for i in range(1, rows + 1)])
            conn.executemany("INSERT INTO u VALUES (?, ?)", [(i, i % 3) for i in range(1, rows + 1)])
            conn.executemany("INSERT INTO v VALUES (?, ?)", [(1, 1), (2, 2)])
            conn.executemany("INSERT INTO z VALUES (?, ?)", [(1, 5), (2, 9), (3, 0)])
            conn.commit()
            return conn

        def vm_steps(conn: sqlite3.Connection, statement: str) -> int:
            steps = [0]

            def count() -> int:
                steps[0] += 1
                return 0

            conn.set_progress_handler(count, 1)
            conn.execute(statement)
            conn.set_progress_handler(None, 1)
            conn.commit()
            return steps[0]

        for sql, algebraic in maintained.items():
            with self.subTest(sql=sql), warnings.catch_warnings():
                warnings.simplefilter("ignore")
                steps = {}
                for rows in (200, 2000):
                    conn = connect(rows)
                    plan = MaterializedViewManager(conn, ignore_limitations=True).register_view(f"CREATE VIEW mv AS {sql}")
                    conn.commit()
                    steps[rows] = vm_steps(conn, "UPDATE u SET g = 9 WHERE id = 7")
                    if rows == 200:
                        for statement in transitions:
                            conn.execute(statement)
                            conn.commit()
                            self.assertEqual(
                                sorted(map(repr, conn.execute("SELECT * FROM mv"))),
                                sorted(map(repr, conn.execute(sql))),
                                statement,
                            )
                    conn.close()
                if algebraic:
                    self.assertEqual(plan.strategy.name, "ALGEBRAIC_DELTA")
                    self.assertLess(steps[2000], 2 * steps[200], f"a write costs more at 10x the rows: {steps}")

    @unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN is not set; native PostgreSQL test only")
    def test_native_postgres_generated_membership_predicates(self) -> None:
        import psycopg2

        prefix = f"matview_member_{uuid.uuid4().hex[:8]}"

        def connect(batch: int) -> Any:
            conn = psycopg2.connect(os.environ["POSTGRES_DSN"])
            cur = conn.cursor()
            cur.execute(f"CREATE SCHEMA {prefix}_{batch}")
            cur.execute(f"SET search_path TO {prefix}_{batch}")
            self._tables(cur)
            conn.commit()
            return conn

        def drop(conn: Any, batch: int) -> None:
            conn.cursor().execute(f"DROP SCHEMA {prefix}_{batch} CASCADE")
            conn.commit()

        self._run_generated(connect, sqlite=False, generated=64, per_batch=8, drop=drop)


if __name__ == "__main__":
    unittest.main(verbosity=2)

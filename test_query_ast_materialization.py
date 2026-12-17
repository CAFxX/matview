#!/usr/bin/env python3
"""Differentially exercise generated SELECTs as maintained materialized views across native engines."""

from __future__ import annotations

import os
import random
import sqlite3
import unittest
from unittest import mock
import urllib.parse
import uuid
import warnings
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from operator import eq, ge, gt, le, lt, ne
from typing import AbstractSet, Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple
import sqlglot
from sqlglot import exp as sqlglot_exp

import matview.dialects.mysql as mysql_dialect
from matview.diagnostics import DiagnosedRefusal
from matview_sync import (
    Dialect,
    EngineLimitationError,
    EngineLimitationWarning,
    MaterializedViewManager,
    UnsupportedMaterializedViewError,
    detect_engine_version,
    generate_materialized_view,
    parse_engine_version,
)
from matview.engines import MaintenanceStrategy
from matview.sql_frontend import _spell_sqlite_in_relation
from test_matview_sync import (
    DifferentialSQLFuzzer,
    _query_column_tolerances,
    _register_sqlite_compat_udfs,
    _rows_equal,
    engine_independent,
)
from test_query_ast_fuzzer import SchemaAwareSelectFuzzer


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

                        try:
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
                        except UnsupportedMaterializedViewError as exc:
                            # MariaDB refuses a subquery predicate that is no IN or ANY filter term (GUIDE.md).
                            if "MariaDB keeps the answer of" not in str(exc):
                                raise
                            self.assertIn("in_subquery", generated.features, generated.sql)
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
    # A HAVING tests aggregates.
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
    ("SELECT x.id FROM x WHERE x.g NOT IN (SELECT v.g FROM v JOIN u ON u.id = v.id)", True),
    ("SELECT x.id FROM x WHERE x.g NOT IN (SELECT v.g FROM v GROUP BY v.g HAVING COUNT(*) > 1)", True),
    ("SELECT x.id FROM x WHERE x.w + x.g NOT IN (SELECT v.g FROM v)", True),
    ("SELECT x.id, x.g NOT IN (SELECT d.g FROM (SELECT g FROM v) d) AS f FROM x", True),
    # MariaDB: the answer for a NULL left side was cached across trigger executions.
    ("SELECT x.id, x.g IN (SELECT v.g FROM v) AS f, NULL IN (SELECT v.g FROM v) AS n FROM x", True),
    ("SELECT x.id FROM x WHERE NOT (x.g IN (SELECT v.g FROM v WHERE v.g IN (SELECT u.g FROM u)))", True),
    # MariaDB: the aggregate left sides it answers wrongly are refused; the derived table is the remedy.
    ("SELECT x.w, SUM(x.g) IN (SELECT v.g FROM v) AS f FROM x GROUP BY x.w", True),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING COUNT(*) NOT IN (SELECT v.g FROM v)", True),
    ("SELECT d.w, d.s IN (SELECT v.g FROM v) AS f FROM (SELECT x.w AS w, SUM(x.g) AS s FROM x GROUP BY x.w) AS d", True),
    ("SELECT d.w, d.n FROM (SELECT x.w AS w, COUNT(*) AS n FROM x GROUP BY x.w) AS d "
     "WHERE d.n NOT IN (SELECT v.g FROM v)", True),
    # The same without GROUP BY, in ORDER BY and over a window result.
    ("SELECT SUM(x.g) IN (SELECT v.g FROM v) AS f FROM x", True),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w ORDER BY SUM(x.g) NOT IN (SELECT v.g FROM v), x.w LIMIT 1", True),
    ("SELECT x.id, SUM(x.g) OVER () IN (SELECT v.g FROM v) AS f FROM x", True),
    ("SELECT d.s IN (SELECT v.g FROM v) AS f FROM (SELECT SUM(x.g) AS s FROM x) AS d", True),
    # Every predicate of a HAVING is refused on MariaDB, also where its live answer is right.
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING SUM(x.g) IN (SELECT v.g FROM v)", True),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING AVG(x.g) NOT IN (SELECT v.g FROM v)", True),
    ("SELECT x.w, COUNT(*) AS n FROM x JOIN u ON u.id = x.id GROUP BY x.w HAVING SUM(u.g) IN (SELECT v.g FROM v)", True),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING MAX(x.g) IN (SELECT v.g FROM v)", True),
    # Whatever the strategy: a join aggregate's HAVING is read from the stored aggregates, but the live view is wrong.
    ("SELECT x.w, COUNT(*) AS n FROM x JOIN u ON u.id <= x.id GROUP BY x.w HAVING COUNT(*) IN (SELECT v.g FROM v)", True),
    ("SELECT x.w, MAX(u.g) AS m FROM x JOIN u ON u.id <= x.id GROUP BY x.w HAVING MIN(x.g) NOT IN (SELECT v.g FROM v)", True),
    ("SELECT x.w, COUNT(*) AS n FROM x JOIN u ON u.id <= x.id GROUP BY x.w HAVING AVG(u.g) NOT IN (SELECT v.g FROM v)", True),
    # An aggregate predicate that is not a boolean term of the HAVING is refused (TODO.md: over-refusal for SUM and AVG).
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING (SUM(x.g) IN (SELECT v.g FROM v)) IS NULL", True),
    # Evaluated over input rows, or never NULL: maintained.
    ("SELECT x.w, COUNT(CASE WHEN COALESCE(x.g, 0) IN (SELECT v.g FROM v) THEN 1 END) AS s FROM x GROUP BY x.w", True),
    ("SELECT x.w, 1 IN (SELECT v.g FROM v) AS f, COUNT(*) AS n FROM x GROUP BY x.w", True),
    # Subqueries the algebraic strategies did not read: arm items, JOIN ON, join HAVING.
    ("SELECT x.id, x.g IN (SELECT v.g FROM v) AS f FROM x UNION ALL SELECT u.id, u.g > 1 FROM u", True),
    ("SELECT x.w, COUNT(*) AS n FROM x JOIN u ON u.id = x.id AND x.g IN (SELECT v.g FROM v) GROUP BY x.w", False),
    ("SELECT x.w, COUNT(*) AS n FROM x JOIN u ON u.id = x.id GROUP BY x.w "
     "HAVING COUNT(*) > (SELECT COUNT(*) FROM v)", False),
    ("SELECT d.f, COUNT(*) AS n FROM (SELECT x.g IN (SELECT v.g FROM v) AS f FROM x UNION ALL SELECT u.g > 1 FROM u) AS d "
     "GROUP BY d.f", True),
    # Group-scoped delta could not name an unaliased expression.
    ("SELECT x.w, COUNT(*) FROM x WHERE x.g IN (SELECT v.g FROM v) GROUP BY x.w", False),
    # MariaDB: the value of an uncorrelated scalar left side was kept; derived tables are the remedy.
    ("SELECT x.id, (SELECT MAX(u.g) FROM u) IN (SELECT v.g FROM v) AS f FROM x", True),
    ("SELECT x.id, d.m NOT IN (SELECT v.g FROM v) AS f FROM x CROSS JOIN (SELECT (SELECT MAX(u.g) FROM u) AS m) AS d", True),
    # Where NULL and FALSE filter alike, the predicate is not guarded and the left side is kept fresh.
    ("SELECT x.id FROM x WHERE (SELECT MAX(u.g) FROM u) IN (SELECT v.g FROM v)", True),
    ("SELECT x.id FROM x WHERE (SELECT MAX(u.g) FROM u) NOT IN (SELECT v.g FROM v)", True),
    ("SELECT x.id, d.m IN (SELECT v.g FROM v) AS f FROM x "
     "CROSS JOIN (SELECT (SELECT u.g FROM u ORDER BY u.id LIMIT 1) AS m) AS d", True),
    # Arithmetic or a function around that subquery is evaluated afresh.
    ("SELECT x.id, ((SELECT MAX(u.g) FROM u) + 0) NOT IN (SELECT v.g FROM v) AS f, "
     "COALESCE((SELECT MAX(u.g) FROM u), 3) IN (SELECT v.g FROM v) AS h FROM x", True),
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
    ("SELECT x.id, ROW(x.g, x.w) NOT IN (SELECT v.g, v.id FROM v) AS f, ((x.g, x.w)) IN (SELECT v.g, v.id FROM v) AS h "
     "FROM x", True),
    ("SELECT x.id, ! x.g IN (SELECT v.g FROM v) AS f, x.g = x.w IN (SELECT v.g FROM v) AS h, "
     "(x.g IN (SELECT v.g FROM v)) IN (SELECT u.g FROM u) AS i FROM x", True),
    ("SELECT x.id, x.g /* a ( */ NOT /* b */ IN (SELECT v.g FROM v WHERE v.g <> LENGTH('))')) AS f, "
     "x.g IN ((SELECT v.g FROM v) UNION (SELECT u.g FROM u)) AS h, x.g NOT IN (((SELECT v.g FROM v WHERE v.g > 100))) AS i "
     "FROM x", True),
    ("SELECT x.id FROM x LEFT JOIN u ON u.id = x.id AND x.g NOT IN (SELECT v.g FROM v WHERE v.id > 1)", True),
    # MariaDB answers ANY/ALL over EXCEPT/INTERSECT differently inside an expression than as a filter.
    ("SELECT x.id FROM x WHERE NOT (x.g > ANY (SELECT v.g FROM v INTERSECT SELECT u.g FROM u))", True),
    ("SELECT x.id FROM x WHERE x.g > ALL (SELECT v.g FROM v INTERSECT SELECT u.g FROM u)", True),
    ("SELECT x.id FROM x WHERE x.w = 9 OR NOT (x.g <= ALL (SELECT v.g FROM v EXCEPT SELECT u.g FROM u))", True),
    ("SELECT x.id, x.g < ALL (SELECT v.g FROM v EXCEPT SELECT u.g FROM u) AS f FROM x "
     "WHERE x.id <= ALL (SELECT v.g FROM v WHERE v.g > 100 INTERSECT SELECT u.g FROM u) OR x.w < 2", True),
    # Aggregate left sides are refused. A COUNT that is no boolean term of the HAVING is wrong after the subquery changes.
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING (COUNT(*) <= ANY (SELECT v.g FROM v)) IS NULL", True),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING COUNT(DISTINCT x.g) > ANY (SELECT v.g FROM v)", True),
    ("SELECT x.w, COUNT(*) AS n FROM x JOIN u ON u.id <= x.id GROUP BY x.w HAVING COUNT(DISTINCT x.g) = ANY (SELECT v.g FROM v)", True),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING COUNT(*) > ALL (SELECT v.g FROM v)", True),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING MIN(x.g) <= ANY (SELECT v.g FROM v)", True),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING MAX(x.g) + 0 < ALL (SELECT v.g FROM v)", True),
    ("SELECT COUNT(*) AS n FROM x HAVING SUM(x.g) > ANY (SELECT v.g FROM v)", True),
    ("SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING MIN(x.g) <> ALL (SELECT v.g FROM v)", True),
    ("SELECT x.w, COUNT(x.g) = ANY (SELECT v.g FROM v) AS f FROM x GROUP BY x.w", True),
    ("SELECT COALESCE(MAX(x.g), 0) < ALL (SELECT v.g FROM v) AS f FROM x", True),
    ("SELECT x.w, COUNT(*) > ALL (SELECT v.g FROM v) AS f FROM x GROUP BY x.w", True),
    ("SELECT x.id FROM x WHERE (SELECT MAX(u.g) FROM u) = ANY (SELECT v.g FROM v) OR x.w = 1", True),
    # The parenthesized remedies for operands MariaDB binds differently than the parser.
    ("SELECT x.id, (x.g BETWEEN 0 AND 3) IN (SELECT v.g FROM v) AS f, x.g BETWEEN 0 AND (3 IN (SELECT v.g FROM v)) AS h, "
     "x.g LIKE ('1' NOT IN (SELECT v.g FROM v)) AS i, (x.g NOT BETWEEN 5 AND x.w) = ANY (SELECT v.g FROM v) AS j FROM x",
     True),
    ("SELECT x.id, (x.g = x.w) < ALL (SELECT v.g FROM v) AS f, x.g = (x.w < ALL (SELECT v.g FROM v)) AS h FROM x", True),
    ("SELECT x.id, x.g = x.w IN (SELECT v.g FROM v) AS i, x.g < x.w = ANY (SELECT v.g FROM v) AS j, "
     "x.g REGEXP '1' = ANY (SELECT v.g FROM v) AS k FROM x", True),
    # Both in one view.
    ("SELECT x.id, (x.g = x.w) < ALL (SELECT v.g FROM v) AS f, x.g = (x.w < ALL (SELECT v.g FROM v)) AS h, "
     "x.g = x.w IN (SELECT v.g FROM v) AS i, x.g < x.w = ANY (SELECT v.g FROM v) AS j, "
     "x.g REGEXP '1' = ANY (SELECT v.g FROM v) AS k FROM x", True),
)


# Spellings only MariaDB's grammar accepts.
_MEMBERSHIP_MARIADB_SYNTAX = (
    ("SELECT x.id, x.g IN (SELECT v.g FROM v) IN (SELECT u.g FROM u) AS f FROM x", True),
    # An ALL over a derived aggregate in a filter: MariaDB refuses it (MySQL 8.4 goes stale on it: TODO.md).
    ("SELECT x.id FROM x CROSS JOIN (SELECT MAX(u.g) AS m FROM u) AS d WHERE d.m > ALL (SELECT v.g FROM v)", True),
    ("SELECT x.id, x.g LIKE '1' IN (SELECT v.g FROM v) AS f, x.g NOT LIKE x.w IN (SELECT v.g FROM v) AS h, "
     "x.g REGEXP '1' IN (SELECT v.g FROM v) AS i FROM x", True),
)


class _AggregatePredicate(NamedTuple):
    """``lhs operator (subquery)`` with an aggregate left side, over the rows of ``source``,
    in the HAVING of a grouped (``GROUP BY x.w``) or global query block, or (``derived``)
    tested outside the block that computes the left side, an ``ALL`` or ``NOT IN`` as ``NOT
    EXISTS``: the remedy."""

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

    def _derived_test(self) -> str:
        """The test of ``d.s``; an ``ALL`` or ``NOT IN``, which MariaDB refuses, as ``NOT EXISTS``."""
        if not (self.operator.endswith(" ALL") or self.operator == "NOT IN"):
            return f"d.s {self.operator} ({self.subquery})"
        query = sqlglot.parse_one(self.subquery, read="mysql")
        query.selects[0].replace(sqlglot_exp.alias_(query.selects[0].copy(), "c"))
        comparison, kept = ("=", "IS NOT FALSE") if self.operator == "NOT IN" else (self.operator[:-4], "IS NOT TRUE")
        return (f"NOT EXISTS (SELECT 1 FROM ({query.sql(dialect='mysql')}) AS t "
                f"WHERE (d.s {comparison} t.c) {kept})")

    def literal_derived_sql(self) -> str:
        """The derived-table view with the comparison as written, an ``ALL`` or ``NOT IN`` too."""
        test = f"d.s {self.operator} ({self.subquery})"
        return self._replace(derived=True).view_sql().replace(self._derived_test(), test)

    def keys_sql(self) -> str:
        """The group keys the server's own answer keeps."""
        test = f"{self.operator} ({self.subquery})"
        if self.derived:
            return f"SELECT d.w FROM ({self._block()}) AS d WHERE {self._derived_test()}"
        return (f"SELECT x.w FROM {self.source} GROUP BY x.w HAVING {self.lhs} {test}" if self.grouped
                else f"SELECT 0 FROM {self.source} HAVING {self.lhs} {test}")

    def view_sql(self) -> str:
        """The view to maintain: the same, with a COUNT(*) column."""
        test = f"{self.operator} ({self.subquery})"
        if self.derived:
            return f"SELECT d.w, d.n FROM ({self._block('COUNT(*) AS n, ')}) AS d WHERE {self._derived_test()}"
        return (f"SELECT x.w, COUNT(*) AS n FROM {self.source} GROUP BY x.w HAVING {self.lhs} {test}" if self.grouped
                else f"SELECT COUNT(*) AS n FROM {self.source} HAVING {self.lhs} {test}")


# The remedy of a predicate with an aggregate left side, which no subquery's WHERE can read.
_LEFT_SIDE_STEP = "ompute the left side in a derived table"


# operator -> (comparison, quantifier, negated)
_QUANTIFIED_TABLES = (
    "CREATE TABLE x (id INT PRIMARY KEY, w INT, k INT)", "CREATE TABLE u (id INT PRIMARY KEY, g INT, k INT)",
    "CREATE TABLE v (id INT PRIMARY KEY, g INT, h INT)",
)
_QUANTIFIED_FROM = "SELECT x.id FROM x CROSS JOIN (SELECT MAX(u.g) AS m FROM u) AS d WHERE"
_QUANTIFIED_IN = "SELECT x.id FROM x WHERE x.w {} (SELECT u.k FROM u WHERE u.id = 1 AND {})"


def _not_exists(left: str, operator: str, kept: str = "IS NOT TRUE", source: str = "v", where: str = "") -> str:
    """The rewrite the refusal names: ``left <operator> ALL`` (``IS NOT TRUE``) or a negated ``ANY``."""
    column = "q.c" if source != "v" else "v.g"
    return f"NOT EXISTS (SELECT 1 FROM {source} WHERE {where}({left} {operator} {column}) {kept})"


class _Quantified(NamedTuple):
    """A view the server would keep stale, its rewrite, and whether its trigger-cached answer shows that."""

    view: str
    rewrite: str
    stale: Optional[bool] = True  # None: the cached answer differs on some server versions only
    server_wrong: bool = False  # MariaDB answers the view wrongly in the live view itself: the rewrite is its oracle


_QUANTIFIED_MYSQL = (
    _Quantified(f"{_QUANTIFIED_FROM} d.m > ALL (SELECT v.g FROM v)", f"{_QUANTIFIED_FROM} {_not_exists('d.m', '>')}"),
    _Quantified(
        f"{_QUANTIFIED_FROM} x.id = 1 OR NOT (d.m < ANY (SELECT v.g FROM v))",
        f"{_QUANTIFIED_FROM} x.id = 1 OR {_not_exists('d.m', '<', 'IS NOT FALSE')}",
    ),
    _Quantified(
        "SELECT x.id FROM x, u WHERE u.id BETWEEN 1 AND 1 AND u.g >= ALL ((SELECT v.g FROM v))",
        f"SELECT x.id FROM x, u WHERE u.id BETWEEN 1 AND 1 AND {_not_exists('u.g', '>=')}",
    ),
    _Quantified(
        f"{_QUANTIFIED_FROM} d.m = 4 <= ALL (SELECT v.g FROM v)", f"{_QUANTIFIED_FROM} {_not_exists('(d.m = 4)', '<=')}",
    ),
    _Quantified(
        f"{_QUANTIFIED_FROM} d.m > ALL (SELECT MAX(v.g) FROM v GROUP BY v.h)",
        f"{_QUANTIFIED_FROM} {_not_exists('d.m', '>', source='(SELECT MAX(v.g) AS c FROM v GROUP BY v.h) AS q')}",
    ),
    # A semijoin: a left side made non-constant is evaluated for the first row of u only.
    _Quantified(
        f"{_QUANTIFIED_FROM} EXISTS (SELECT 1 FROM u WHERE d.m > ALL (SELECT v.g FROM v WHERE v.h = u.k))",
        f"{_QUANTIFIED_FROM} EXISTS (SELECT 1 FROM u WHERE {_not_exists('d.m', '>', where='v.h = u.k AND ')})",
        stale=False,
    ),
)
# MariaDB refuses every quantified ALL and every ANY under a NOT, with no regard for what the left side is tied to (the
# server goes stale where an equality fixes it, and the text does not show reliably where). Each view here is also
# refused when nothing ties its left side; `stale` says whether this DML sequence shows the cached answer differing
# from the live view (`_FIXED_LEFT_SIDE_CASES` shows the divergence of the maintained views with its own sequence).
_QUANTIFIED_FIXED = "SELECT x.id FROM x WHERE x.w = 2 AND "
_QUANTIFIED_HAVING = "SELECT x.id FROM x GROUP BY x.id, x.w HAVING x.w = 2 AND "
_SCALAR_TIE = "x.k = (SELECT MAX(u.k) FROM u)"


def _value_form(
    view: str, predicate: str, universal: bool, comparison: str, negation: str, tie: str = _SCALAR_TIE,
    server_wrong: bool = False,
) -> _Quantified:
    """``predicate`` as a value in ``view`` (after the ``tie`` of x.k), under ``negation``, and the ``CASE WHEN
    EXISTS`` form the refusal offers for it."""
    decided, other, undecided = ("IS FALSE", "0", "1") if universal else ("IS TRUE", "1", "0")
    case = (f"CASE WHEN EXISTS (SELECT 1 FROM v WHERE ({comparison}) {decided}) THEN {other} WHEN EXISTS "
            f"(SELECT 1 FROM v WHERE ({comparison}) IS NULL) THEN NULL ELSE {undecided} END")
    tied = f"SELECT x.id FROM x WHERE {tie} AND "
    return _Quantified(
        tied + view.format(p=negation + (f"({predicate})" if negation else predicate)),
        tied + view.format(p=f"{negation}({case})" if negation else case), None, server_wrong,
    )


_QUANTIFIED_MARIADB = (
    _Quantified(
        _QUANTIFIED_IN.format("IN", "u.g > ALL (SELECT v.g FROM v)"), _QUANTIFIED_IN.format("IN", _not_exists("u.g", ">")),
    ),
    _Quantified(
        _QUANTIFIED_IN.format("= ANY", "NOT (u.g < ANY (SELECT v.g FROM v))"),
        _QUANTIFIED_IN.format("= ANY", _not_exists("u.g", "<", "IS NOT FALSE")),
    ),
    _Quantified(f"{_QUANTIFIED_FIXED}x.w > ALL (SELECT v.g FROM v)", f"{_QUANTIFIED_FIXED}{_not_exists('x.w', '>')}"),
    _Quantified(
        f"{_QUANTIFIED_FIXED}NOT (x.w <= ANY (SELECT v.g FROM v))", f"{_QUANTIFIED_FIXED}{_not_exists('x.w', '<=', 'IS NOT FALSE')}",
    ),
    # The constant reaches the left side through an ON, a merged derived table.
    _Quantified(
        "SELECT x.id FROM x JOIN u ON u.k = 2 AND u.k < ALL (SELECT v.g FROM v)",
        f"SELECT x.id FROM x JOIN u ON u.k = 2 AND {_not_exists('u.k', '<')}",
    ),
    _Quantified(
        "SELECT d.id FROM (SELECT x.id, x.w FROM x WHERE x.w = 2) AS d WHERE d.w > ALL (SELECT v.g FROM v)",
        f"SELECT d.id FROM (SELECT x.id, x.w FROM x WHERE x.w = 2) AS d WHERE {_not_exists('d.w', '>')}",
    ),
    # In a HAVING every membership predicate and every ordering comparison counts, a bare column or not.
    # (The cached answer of the membership predicates differs from the live view with this sequence of changes of v on
    # some versions only; the maintained views of `_FIXED_LEFT_SIDE_CASES` show on all that they go stale.)
    *(
        _Quantified(f"{_QUANTIFIED_HAVING}{view}", f"{_QUANTIFIED_HAVING}{rewrite}", stale)
        for view, rewrite, stale in (
            ("x.w <> ALL (SELECT v.g FROM v)", _not_exists("x.w", "<>"), None),
            ("x.w NOT IN (SELECT v.g FROM v)", _not_exists("x.w", "=", "IS NOT FALSE"), None),
            ("x.w IN (SELECT v.g FROM v)", "EXISTS (SELECT 1 FROM v WHERE (x.w = v.g) IS TRUE)", None),
            ("x.w = ANY (SELECT v.g FROM v)", "EXISTS (SELECT 1 FROM v WHERE (x.w = v.g) IS TRUE)", None),
            ("x.w + 0 <= ALL (SELECT v.g FROM v)", _not_exists("x.w + 0", "<="), True),
            ("NOT (x.w + 0 < ANY (SELECT v.g FROM v))", _not_exists("x.w + 0", "<", "IS NOT FALSE"), True),
        )
    ),
    # The equality may be spelled any way.
    _Quantified(
        "SELECT x.id FROM x WHERE x.w IN (2, 2) AND x.w > ALL (SELECT v.g FROM v)",
        f"SELECT x.id FROM x WHERE x.w IN (2, 2) AND {_not_exists('x.w', '>')}",
    ),
    _Quantified(
        "SELECT x.id FROM x WHERE NOT NOT (x.w = 2) AND x.w > ALL (SELECT v.g FROM v)",
        f"SELECT x.id FROM x WHERE NOT NOT (x.w = 2) AND {_not_exists('x.w', '>')}",
    ),
    # Measured answered afresh, refused all the same (the text does not show the column types or the plan).
    _Quantified(
        f"{_QUANTIFIED_FIXED.replace('= 2', '= 2.0')}x.w > ALL (SELECT v.g FROM v)",
        f"{_QUANTIFIED_FIXED.replace('= 2', '= 2.0')}{_not_exists('x.w', '>')}", stale=False,
    ),
    _Quantified(
        f"{_QUANTIFIED_FIXED}x.w > ALL (SELECT MAX(v.g) FROM v)",
        f"{_QUANTIFIED_FIXED}{_not_exists('x.w', '>', source='(SELECT MAX(v.g) AS c FROM v) AS q')}", stale=False,
    ),
    # Ties an analysis of the text missed in earlier designs of the refusal (found by reviews: a CTE with a column list,
    # a semijoin around the quantifier, the comparison as a value, `SELECT *` in a derived table, several USING columns,
    # `<> ALL` and a negated `= ANY` with a tie to an aggregate), refused all the same. A `stale=False` view is shown
    # diverging by `_FIXED_LEFT_SIDE_CASES`, not by this table's DML.
    _Quantified(
        "WITH c (t) AS (SELECT u.g FROM u WHERE u.g = 2) SELECT x.id FROM x JOIN c ON c.t = x.w "
        "WHERE x.w <= ALL (SELECT v.g FROM v WHERE v.h = 1)",
        "WITH c (t) AS (SELECT u.g FROM u WHERE u.g = 2) SELECT x.id FROM x JOIN c ON c.t = x.w "
        f"WHERE {_not_exists('x.w', '<=', where='v.h = 1 AND ')}",
        stale=False,
    ),
    _Quantified(
        "SELECT x.id FROM x WHERE x.w = 2 AND x.w IN (SELECT u.g FROM u WHERE u.g <= ALL (SELECT v.g FROM v WHERE v.h = 1))",
        f"SELECT x.id FROM x WHERE x.w = 2 AND x.w IN (SELECT u.g FROM u WHERE {_not_exists('u.g', '<=', where='v.h = 1 AND ')})",
        stale=False,
    ),
    _Quantified(
        "SELECT x.id FROM x WHERE x.k = (SELECT MIN(u.k) FROM u WHERE u.k = 2) AND IF(x.k > ALL (SELECT v.g FROM v), 1, 0) = 1",
        "SELECT x.id FROM x WHERE x.k = (SELECT MIN(u.k) FROM u WHERE u.k = 2) AND IF(CASE WHEN EXISTS (SELECT 1 FROM v "
        "WHERE (x.k > v.g) IS FALSE) THEN 0 WHEN EXISTS (SELECT 1 FROM v WHERE (x.k > v.g) IS NULL) THEN NULL ELSE 1 END, 1, 0) = 1",
        stale=False,
    ),
    _Quantified(
        "SELECT d.id FROM (SELECT * FROM x WHERE x.w = 2) AS d WHERE d.w > ALL (SELECT v.g FROM v)",
        f"SELECT d.id FROM (SELECT * FROM x WHERE x.w = 2) AS d WHERE {_not_exists('d.w', '>')}",
    ),
    _Quantified(
        "SELECT x.id FROM x JOIN u USING (id, k) WHERE u.k = 2 AND x.k >= ALL (SELECT v.g FROM v)",
        f"SELECT x.id FROM x JOIN u USING (id, k) WHERE u.k = 2 AND {_not_exists('x.k', '>=')}",
    ),
    _Quantified(
        "SELECT x.id FROM x WHERE x.w = 2 AND x.w <> ALL (SELECT v.g FROM v)",
        f"SELECT x.id FROM x WHERE x.w = 2 AND {_not_exists('x.w', '<>')}",
        stale=False,
    ),
    _Quantified(
        "SELECT x.id FROM x WHERE x.w = 2 AND NOT (x.w = ANY (SELECT v.g FROM v))",
        f"SELECT x.id FROM x WHERE x.w = 2 AND {_not_exists('x.w', '=', 'IS NOT FALSE')}",
        stale=False,
    ),
    # A value context: each remedy the refusal offers there, maintained and compared with the ORIGINAL view.
    _value_form("IF({p}, 1, 0) = 1", "x.k > ANY (SELECT v.g FROM v)", False, "x.k > v.g", ""),
    _value_form("IF({p}, 1, 0) = 1", "x.k IN (SELECT v.g + 0 FROM v)", False, "x.k = v.g + 0", ""),
    # Under the scalar tie the server answers a negated predicate (NOT, IS FALSE) wrongly in the live view itself.
    _value_form("({p}) IS FALSE", "x.k <= ALL (SELECT v.g FROM v)", True, "x.k <= v.g", "", server_wrong=True),
    _value_form("NOT (SELECT {p})", "x.k > ANY (SELECT v.g FROM v)", False, "x.k > v.g", "", server_wrong=True),
    _value_form("COALESCE({p}, 1) = 1", "x.k IN (SELECT v.g FROM v)", False, "x.k = v.g", "NOT ", "x.k = 2"),
    _Quantified(
        "SELECT x.w, x.w = ANY (SELECT v.g FROM v WHERE v.h = 1) AS b FROM x GROUP BY x.w HAVING x.w IN (2) AND NOT b",
        "SELECT x.w, CASE WHEN EXISTS (SELECT 1 FROM v WHERE v.h = 1 AND (x.w = v.g) IS TRUE) THEN 1 WHEN EXISTS "
        "(SELECT 1 FROM v WHERE v.h = 1 AND (x.w = v.g) IS NULL) THEN NULL ELSE 0 END AS b FROM x GROUP BY x.w "
        "HAVING x.w IN (2) AND NOT b", None, server_wrong=True,
    ),
    # The derived table the refusal names for a scalar subquery on the left, compared with the ORIGINAL view.
    *(_Quantified(
        f"SELECT x.id FROM x WHERE ({scalar}) {test} (SELECT v.g FROM v)",
        f"SELECT x.id FROM x CROSS JOIN (SELECT ({scalar}) AS m) AS d WHERE d.m {test} (SELECT v.g FROM v)", None,
    ) for scalar, test in (
        ("SELECT y.k FROM u AS y ORDER BY y.id LIMIT 1", "<> ANY"), ("SELECT y.k FROM u AS y WHERE y.id = 1", "IN"),
        ("SELECT MAX(y.k) FROM u AS y", "> ANY"),
    )),
    # A NOT IN, and a negated ANY, under a NOT in a filter.
    _Quantified(
        f"{_QUANTIFIED_FIXED}x.w NOT IN (SELECT v.g FROM v)", f"{_QUANTIFIED_FIXED}{_not_exists('x.w', '=', 'IS NOT FALSE')}", None,
    ),
)
class _FixedLeftSide(NamedTuple):
    """A view with a quantified comparison in a filter, and whether the maintained view left the live view in
    `_FIXED_LEFT_SIDE_STEPS` when MariaDB's maintenance SQL kept the comparison as written (measured on 10.11, 11.8,
    12.3). With the comparison written as NOT EXISTS (the code under test) every view equals the live view."""

    view: str
    diverges: bool


def _fixed(where: str) -> str:
    return f"SELECT x.id FROM x WHERE {where}"


_ALL_V = "x.w > ALL (SELECT v.g FROM v)"
_FIXED_LEFT_SIDE_CASES: Tuple[_FixedLeftSide, ...] = (
    # An equality of the block gives every column of the left side a constant: the answer goes stale.
    *(_FixedLeftSide(_fixed(where), True) for where in (
        f"x.w = 2 AND {_ALL_V}", f"{_ALL_V} AND x.w = 2", f"2 = x.w AND {_ALL_V}", f"x.w IN (2) AND {_ALL_V}",
        f"NOT (x.w <> 2) AND {_ALL_V}", f"x.w = 1 + 1 AND {_ALL_V}", f"x.w = CAST(2 AS SIGNED) AND {_ALL_V}",
        f"x.w = (SELECT 2) AND {_ALL_V}", f"x.w = (SELECT u.k FROM u WHERE u.id = 2) AND {_ALL_V}",
        f"x.w = 2 AND x.id > 0 AND {_ALL_V}", f"x.w = 2 AND ({_ALL_V} OR x.id = 1)",
        f"x.w = 2 AND x.w >= ALL (SELECT v.g FROM v)", f"x.w = 2 AND x.w < ALL (SELECT v.g FROM v)",
        f"x.w = 2 AND x.w <= ALL (SELECT v.g FROM v)", "x.w = 2 AND NOT (x.w <= ANY (SELECT v.g FROM v))",
        "x.w = 2 AND NOT (x.w < ANY (SELECT v.g FROM v))", "x.w = 2 AND NOT (x.w >= SOME (SELECT v.g FROM v))",
        "x.w = 2 AND ABS(x.w) > ALL (SELECT v.g FROM v)",
        f"x.w = 2 AND {_ALL_V.replace('SELECT v.g FROM v', 'SELECT v.g FROM v WHERE v.id > 0')}",
        f"x.w = 2 AND {_ALL_V.replace('SELECT v.g FROM v', 'SELECT v.g FROM v GROUP BY v.g')}",
        f"x.w = 2 AND {_ALL_V.replace('SELECT v.g FROM v', 'SELECT DISTINCT v.g FROM v')}",
        f"x.w = 2 AND {_ALL_V.replace('SELECT v.g FROM v', 'SELECT d.g FROM (SELECT v.g FROM v) AS d')}",
    )),
    _FixedLeftSide("SELECT x.id FROM x JOIN u ON u.k = 2 AND u.k > ALL (SELECT v.g FROM v)", True),
    # Answered afresh by the server (a LEFT JOIN, a constant of another type, a subquery that is correlated, filters
    # its output or is not a plain select) although the left side is tied: written as NOT EXISTS all the same.
    _FixedLeftSide(f"SELECT x.id FROM x LEFT JOIN u ON u.id = 1 AND {_ALL_V} WHERE x.w = 2", False),
    _FixedLeftSide(f"SELECT x.id FROM x WHERE EXISTS (SELECT 1 FROM u WHERE u.k = 2 AND u.k > ALL (SELECT v.g FROM v))", True),
    _FixedLeftSide(f"SELECT x.id FROM x WHERE x.w = 2 AND {_ALL_V} UNION SELECT u.id FROM u", True),
    _FixedLeftSide(f"SELECT d.id FROM (SELECT x.id, x.w FROM x WHERE x.w = 2) AS d WHERE d.w > ALL (SELECT v.g FROM v)", True),
    _FixedLeftSide(f"SELECT d.id FROM (SELECT x.id, x.w AS z FROM x WHERE x.w = 2) AS d WHERE d.z > ALL (SELECT v.g FROM v)", True),
    _FixedLeftSide(f"WITH d AS (SELECT x.id, x.w FROM x WHERE x.w = 2) SELECT d.id FROM d WHERE d.w > ALL (SELECT v.g FROM v)", True),
    *(_FixedLeftSide(_fixed(where), False) for where in (
        f"x.w = 2.0 AND {_ALL_V}", f"x.w = '2' AND {_ALL_V}",
        f"x.w = 2 AND {_ALL_V.replace('SELECT v.g FROM v', 'SELECT v.g FROM v WHERE v.id <> x.id')}",
        f"x.w = 2 AND {_ALL_V.replace('SELECT v.g FROM v', 'SELECT v.g FROM v WHERE v.g IS NOT NULL')}",
        f"x.w = 2 AND {_ALL_V.replace('SELECT v.g FROM v', 'SELECT MAX(v.g) FROM v')}",
        f"x.w = 2 AND {_ALL_V.replace('SELECT v.g FROM v', 'SELECT v.g FROM v UNION SELECT u.k FROM u')}",
        f"x.w = 2 AND {_ALL_V.replace('SELECT v.g FROM v', 'SELECT v.g FROM v JOIN u ON u.id = v.id')}",
    )),
    # No fixed left side, other quantifiers or polarity, other equalities, a comparison that is not a filter term.
    *(_FixedLeftSide(_fixed(where), False) for where in (
        _ALL_V, f"x.w = 2 AND x.id > ALL (SELECT v.g FROM v)", "x.w = 2 AND x.w + x.id > ALL (SELECT v.g FROM v)",
        "x.w = 2 AND x.w = ALL (SELECT v.g FROM v)", "x.w = 2 AND x.w <> ALL (SELECT v.g FROM v)",
        "x.w = 2 AND x.w > ANY (SELECT v.g FROM v)", "x.w = 2 AND NOT (x.w > ALL (SELECT v.g FROM v))",
        "x.w = 2 AND NOT (x.w = ANY (SELECT v.g FROM v))", "x.w = 2 AND x.w IN (SELECT v.g FROM v)",
        "x.w = 2 AND x.w NOT IN (SELECT v.g FROM v)", "x.w BETWEEN 2 AND 2 AND x.w > ALL (SELECT v.g FROM v)",
        "x.w <=> 2 AND x.w > ALL (SELECT v.g FROM v)", "x.w >= 2 AND x.w <= 2 AND x.w > ALL (SELECT v.g FROM v)",
        "x.w IN (2, 3) AND x.w > ALL (SELECT v.g FROM v)", "(x.w = 2 OR x.id = 1) AND x.w > ALL (SELECT v.g FROM v)",
        "x.w = x.id AND x.w > ALL (SELECT v.g FROM v)",
        "x.w = 2 AND 2 > ALL (SELECT v.g FROM v)",
        "x.w = 2 AND CASE WHEN x.w > ALL (SELECT v.g FROM v) THEN 1 END = 1",
        "x.w = 2 AND (x.w > ALL (SELECT v.g FROM v)) IS TRUE",
        "x.w = 2 AND EXISTS (SELECT 1 FROM u WHERE x.w > ALL (SELECT v.g FROM v))",
    )),
    _FixedLeftSide("SELECT x.w > ALL (SELECT v.g FROM v) FROM x WHERE x.w = 2", False),
    _FixedLeftSide("SELECT x.w FROM x WHERE x.w = 2 GROUP BY x.w HAVING x.w > ALL (SELECT v.g FROM v)", False),
    # A table read once by its fixed unique key keeps no answer of its own: the server evaluates the block afresh
    # unless another table is tied by a column that is not a key; then it keeps the answer.
    *(_FixedLeftSide(view, False) for view in (
        "SELECT x.id FROM x WHERE x.id = 2 AND x.id > ALL (SELECT v.g FROM v)",
        "SELECT x.id FROM x WHERE x.w = x.id AND x.id = 2 AND x.w > ALL (SELECT v.g FROM v)",
        "SELECT x.id FROM x WHERE x.w = 2 AND x.id = 2 AND x.w + x.id > ALL (SELECT v.g FROM v)",
        "SELECT x.id FROM x JOIN u ON u.id = 1 WHERE u.k = 2 AND u.k > ALL (SELECT v.g FROM v)",
        "SELECT x.id FROM x, u WHERE u.id = 1 AND u.k > ALL (SELECT v.g FROM v)",
        "SELECT x.id FROM x, u WHERE x.id = 2 AND u.id = 1 AND u.g > ALL (SELECT v.g FROM v)",
    )),
    *(_FixedLeftSide(view, True) for view in (
        "SELECT x.id FROM x JOIN u ON u.id = 1 AND x.w = 2 AND u.k > ALL (SELECT v.g FROM v)",
        "SELECT x.id FROM x, u WHERE x.w = 2 AND u.id = 1 AND u.k > ALL (SELECT v.g FROM v)",
        "SELECT x.id FROM x, u WHERE x.id = 2 AND u.g = 4 AND x.w > ALL (SELECT v.g FROM v)",
        "SELECT x.id FROM x JOIN u ON u.id = x.id WHERE x.w = 2 AND u.k = 2 AND x.w > ALL (SELECT v.g FROM v)",
    )),
    # A tie to an aggregate scalar subquery: the live view itself drops rows on MariaDB (see TODO.md); refused all the same.
    *(_FixedLeftSide(_fixed(f"x.w = (SELECT MAX(u.k) FROM u) AND {c}"), c != "x.w NOT IN (SELECT v.g FROM v)") for c in (
        _ALL_V, "x.w <> ALL (SELECT v.g FROM v)", "x.w NOT IN (SELECT v.g FROM v)", "NOT (x.w < ANY (SELECT v.g FROM v))",
        "x.w > ALL (SELECT v.g FROM v WHERE v.id <> x.id)",
    )),
    # Two NOTs in a position that is no filter: the server misreads them (the live view too) and keeps the answer.
    *(_FixedLeftSide(view, True) for view in (
        "SELECT x.id, NOT NOT (x.w > ANY (SELECT v.g FROM v)) AS b FROM x WHERE x.w = 2",
        "SELECT x.id, NOT (NOT (x.w = ALL (SELECT v.g FROM v))) AS b FROM x WHERE x.w BETWEEN 2 AND 2",
        "SELECT x.id, NOT NOT (x.id > ANY (SELECT v.g FROM v)) AS b FROM x WHERE x.id = 2",
    )),
    # The existential class of an aggregate tie is exact.
    *(_FixedLeftSide(_fixed(f"x.w = (SELECT MAX(u.k) FROM u) AND {c}"), False) for c in (
        "x.w IN (SELECT v.g FROM v)", "x.w = ANY (SELECT v.g FROM v)", "NOT (x.w <> ALL (SELECT v.g FROM v))",
    )),
    # The tie reaches the left side through USING, NATURAL JOIN, or a derived table or CTE output an ON equality chains to it.
    *(_FixedLeftSide(view, True) for view in (
        f"SELECT x.id FROM x JOIN u USING (k) WHERE u.k = 2 AND x.k > ALL (SELECT v.g FROM v)",
        f"SELECT x.id FROM x NATURAL JOIN u WHERE u.k = 2 AND x.k > ALL (SELECT v.g FROM v)",
        f"SELECT x.id FROM x NATURAL JOIN (SELECT u.id, u.k FROM u) AS n WHERE n.k = 2 AND x.k > ALL (SELECT v.g FROM v)",
        f"SELECT x.id FROM x JOIN (SELECT u.g FROM u WHERE u.g = 2) AS c ON c.g = x.w WHERE x.w <= ALL (SELECT v.g FROM v)",
        f"WITH c AS (SELECT u.g FROM u WHERE u.g = 2) SELECT x.id FROM x JOIN c ON c.g = x.w WHERE x.w <= ALL (SELECT v.g FROM v)",
        f"SELECT x.id FROM x JOIN (SELECT u.g, u.k FROM u WHERE u.g = 2) AS c ON c.g = x.k WHERE x.k > ALL (SELECT v.g FROM v)",
    )),
    *(_FixedLeftSide(view, False) for view in (
        f"SELECT x.id FROM x JOIN u USING (k) WHERE x.k > ALL (SELECT v.g FROM v)",
        f"SELECT x.id FROM x JOIN (SELECT u.g, u.k FROM u WHERE u.g = 2) AS c ON c.k = x.k WHERE x.w > ALL (SELECT v.g FROM v)",
    )),
    # A derived table or CTE that is not merged (GROUP BY, aggregate, LIMIT) hides its equality from the server.
    _FixedLeftSide("SELECT d.w FROM (SELECT x.w FROM x WHERE x.w = 2 GROUP BY x.w) AS d WHERE d.w > ALL (SELECT v.g FROM v)", False),
    _FixedLeftSide("SELECT d.w FROM (SELECT MAX(x.w) AS w FROM x WHERE x.w = 2) AS d WHERE d.w > ALL (SELECT v.g FROM v)", False),
    _FixedLeftSide("SELECT d.id FROM (SELECT x.id, x.w FROM x WHERE x.w = 2 ORDER BY x.id LIMIT 5) AS d WHERE d.w > ALL (SELECT v.g FROM v)", False),
    _FixedLeftSide("WITH d AS (SELECT x.w FROM x WHERE x.w = 2 GROUP BY x.w) SELECT d.w FROM d WHERE d.w > ALL (SELECT v.g FROM v)", False),
    # An equality spelled other than `col = constant`, and the comparison in a HAVING, a derived table or unqualified.
    *(_FixedLeftSide(_fixed(f"{tie} AND {_ALL_V}"), True) for tie in (
        "x.w IN (2, 2)", "x.w IN (2, 1 + 1)", "NOT NOT (x.w = 2)", "NOT (x.w <> 2 OR FALSE)", "x.w IN (SELECT 2)",
        "x.w = ANY (SELECT 2)",
    )),
    _FixedLeftSide("SELECT x.id FROM x WHERE w = 2 AND w > ALL (SELECT g FROM v)", True),
    _FixedLeftSide("SELECT x.id FROM x WHERE x.w = 2 AND x.w > ALL (SELECT v.g FROM v EXCEPT SELECT v.h FROM v)", True),
    # The remedy of the refusal of an aggregate subquery tie : answered afresh.
    *(_FixedLeftSide(f"SELECT x.id FROM x CROSS JOIN (SELECT MAX(u.k) AS m FROM u) AS d WHERE x.w = d.m AND {c}", False) for c in (
        _ALL_V, "x.w <> ALL (SELECT v.g FROM v)", "x.w NOT IN (SELECT v.g FROM v)", "NOT (x.w < ANY (SELECT v.g FROM v))",
    )),
    _FixedLeftSide("SELECT d.id FROM (SELECT u.id, u.k, u.g FROM u WHERE u.k = 2) AS d WHERE d.g > ALL (SELECT v.g FROM v)", False),
    _FixedLeftSide("SELECT d.id FROM (SELECT x.id, x.w FROM x WHERE x.id = 2) AS d WHERE d.w > ALL (SELECT v.g FROM v)", False),
    *(_FixedLeftSide(f"SELECT x.id FROM x GROUP BY x.id, x.w HAVING {tie}x.w {predicate}", with_tie) for tie, with_tie in (
        ("x.w = 2 AND ", True), ("", False),
    ) for predicate in (
        "<> ALL (SELECT v.g FROM v)", "= ANY (SELECT v.g FROM v)", "IN (SELECT v.g FROM v)", "NOT IN (SELECT v.g FROM v)",
        "+ 0 <= ALL (SELECT v.g FROM v)",
    )),
    # Tied, but answered afresh by the server.
    _FixedLeftSide("SELECT x.id FROM x GROUP BY x.id, x.w HAVING x.w = 2 AND x.w + 0 > ALL (SELECT v.g FROM v WHERE v.h IS NULL)", False),
    _FixedLeftSide("SELECT x.id FROM x GROUP BY x.id, x.w HAVING x.w = 2 AND x.w IN (SELECT v.g FROM v UNION SELECT v.h FROM v)", False),
    _FixedLeftSide("SELECT x.id FROM x GROUP BY x.id, x.w HAVING x.w = 2 AND NOT (x.w + 0 < ANY (SELECT v.g FROM v))", True),
    _FixedLeftSide("SELECT x.id FROM x GROUP BY x.id, x.w HAVING x.w = 2 AND NOT (x.w NOT IN (SELECT v.g FROM v))", True),
    # Ties the verdict never looks at (every one found by a review of an earlier, tie-reading rule).
    _FixedLeftSide(
        "WITH c (t) AS (SELECT u.g FROM u WHERE u.g = 2) SELECT x.id FROM x JOIN c ON c.t = x.w "
        "WHERE x.w <= ALL (SELECT v.g FROM v WHERE v.h = 1)", True,
    ),
    _FixedLeftSide(
        "SELECT x.id FROM x WHERE x.w = 2 AND x.w IN (SELECT u.g FROM u WHERE u.g <= ALL (SELECT v.g FROM v WHERE v.h = 1))", True,
    ),
    _FixedLeftSide(
        "SELECT x.id FROM x WHERE x.k = (SELECT MIN(u.k) FROM u WHERE u.k = 2) AND IF(x.k > ALL (SELECT v.g FROM v), 1, 0) = 1", True,
    ),
    _FixedLeftSide("SELECT d.id FROM (SELECT * FROM x WHERE x.w = 2) AS d WHERE d.w > ALL (SELECT v.g FROM v)", True),
    _FixedLeftSide("SELECT x.id FROM x JOIN u USING (id, k) WHERE u.k = 2 AND x.k >= ALL (SELECT v.g FROM v)", True),
    _FixedLeftSide("SELECT x.id FROM x WHERE x.w = 2 AND NOT (x.w = ANY (SELECT v.g FROM v))", False),
    # An IN or ANY that is no filter term: the answer goes stale all the same.
    *(_FixedLeftSide(f"SELECT x.id FROM x WHERE x.k = (SELECT MAX(u.k) FROM u) AND {term}", True) for term in (
        "IF(x.k > ANY (SELECT v.g FROM v), 1, 0) = 1", "IF(x.k IN (SELECT v.g + 0 FROM v), 1, 0) = 1",
        "NOT (SELECT x.k > ANY (SELECT v.g FROM v))",
    )),
    _FixedLeftSide(
        "SELECT x.w, x.w = ANY (SELECT v.g FROM v WHERE v.h = 1) AS b FROM x GROUP BY x.w HAVING x.w IN (2) AND NOT b", True,
    ),
    # A filter term whose left side is a scalar subquery: a constant of the statement, so its answer is kept.
    _FixedLeftSide("SELECT x.id FROM x WHERE (SELECT y.k FROM u AS y ORDER BY y.id LIMIT 1) <> ANY (SELECT v.g FROM v)", True),
    _FixedLeftSide(
        "SELECT x.id, u.id AS uid FROM x LEFT JOIN u ON u.id = x.id AND (SELECT y.k FROM u AS y WHERE y.id = 1) "
        "> ANY (SELECT v.g FROM v)", True,
    ),
)
def _fixed_left_side_steps() -> Tuple[Tuple[Tuple[str, ...], bool], ...]:
    """Seeded changes: v emptied and refilled around a left side of 2, NULLs included (what the cached answer of a
    trigger misses), then also changes to x and u in single and multi-row statements, each committed or rolled back
    (a rolled-back change must leave the maintained view as it was)."""
    rng = random.Random(20261215)

    def value() -> str:
        return rng.choice(("NULL", "0", "1", "2", "2", "3", "5", "9"))

    def refill() -> Tuple[str, ...]:
        """v emptied and filled with the rows around a left side of 2: what the cached answer of a trigger misses."""
        rows = rng.choice(((), (5,), (None,), (0,), (9, None), (1, 5), (0, 1), (1,), (2, 3), (3,)))
        return ("DELETE FROM v", *(f"INSERT INTO v VALUES ({100 + n}, {'NULL' if g is None else g}, 1)" for n, g in enumerate(rows)))

    def step() -> Tuple[str, ...]:
        return rng.choice((
            refill, refill,
            lambda: ("DELETE FROM v",),
            lambda: (f"INSERT IGNORE INTO v VALUES ({rng.randint(1, 9)}, {value()}, 1), ({rng.randint(10, 19)}, {value()}, 1)",),
            lambda: (f"UPDATE v SET g = {value()}",),
            lambda: (f"INSERT IGNORE INTO x VALUES ({rng.randint(1, 9)}, {value()}, {value()})",),
            lambda: (f"UPDATE x SET w = {value()}, k = {value()} WHERE id = {rng.randint(1, 9)}",),
            lambda: (f"DELETE FROM x WHERE id = {rng.randint(1, 9)}",),
            lambda: (f"UPDATE u SET k = {value()}, g = {value()} WHERE id = {rng.randint(1, 3)}",),
            lambda: (f"INSERT IGNORE INTO u VALUES ({rng.randint(4, 9)}, {value()}, {value()})",),
        ))()

    return (*((refill(), True) for _ in range(40)), *((step(), rng.random() >= 0.2) for _ in range(60)))


_FIXED_LEFT_SIDE_STEPS = _fixed_left_side_steps()

# Empty, NULL and mixed subquery results, and a left side that changes or disappears.
_QUANTIFIED_DML = (
    "DELETE FROM v", "INSERT INTO v VALUES (3, 9, 1)", "DELETE FROM v", "INSERT INTO v VALUES (4, NULL, 1)",
    "INSERT INTO v VALUES (5, 2, 2)", "DELETE FROM v", "UPDATE u SET g = NULL WHERE id = 1", "INSERT INTO v VALUES (6, 0, 1)",
    "DELETE FROM v", "UPDATE u SET g = 8 WHERE id = 1", "INSERT INTO v VALUES (7, 8, 1), (8, 3, 2)",
    "INSERT INTO x VALUES (4, 2, 2)", "DELETE FROM u WHERE id = 1", "DELETE FROM v",
)


_OPERATOR_MEANING = {
    "IN": (eq, "ANY", False), "NOT IN": (eq, "ANY", True), "= ANY": (eq, "ANY", False),
    "= SOME": (eq, "ANY", False), "<> ALL": (ne, "ALL", False), "> ALL": (gt, "ALL", False),
    "<= ANY": (le, "ANY", False), "< ANY": (lt, "ANY", False), ">= ALL": (ge, "ALL", False),
}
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


# The contexts of `_MEMBERSHIP_CONTEXTS` whose predicate is a filter term.
_FILTER_CONTEXTS = ("where", "where_or", "group_where")


def _mariadb_refuses(context: str, operator_text: str, predicate: str, lhs: str) -> bool:
    """GUIDE.md: MariaDB admits only an IN or ANY filter term (a NOT IN has a NOT around its IN, in the
    subquery too) with no subquery on its left."""
    return (
        context not in _FILTER_CONTEXTS or operator_text.endswith(" ALL") or "NOT IN" in predicate or "(SELECT" in lhs
    )


def _membership_views(seed: int, count: int, sqlite: bool) -> Tuple[List[Tuple[str, bool]], Set[str]]:
    """``count`` generated views, each with whether MariaDB refuses it, and the productions they use; each list of
    productions is dealt round-robin from a seeded shuffle, so all are reached."""
    rng = random.Random(seed)
    decks: dict = {}

    def deal(name: str, options: Sequence[str]) -> str:
        if not decks.get(name):
            decks[name] = rng.sample(list(options), len(options))
        used.add(f"{name}:{decks[name][-1]}")
        return decks[name].pop()

    def predicate(grouping: Optional[str], groupable: bool = False, having: bool = False) -> Tuple[str, str, str, Optional[str]]:
        """The predicate with its left side, operator and (for a scalar one) subquery."""
        shape = deal("shape", ("scalar",) * 4 + ("row",) + (("relation",) if sqlite else ()))
        if sqlite:
            operator = deal("operator", ("IN", "NOT IN"))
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
        if grouping:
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

    used: Set[str] = set()
    views = []
    for _ in range(count):
        context = deal("context", list(_MEMBERSHIP_CONTEXTS))
        template = _MEMBERSHIP_CONTEXTS[context]
        if "{a}" not in template:
            rows, lhs, operator, _ = predicate(None, groupable="{r}" in template)
            views.append((template.format(p=rows, r=rows), _mariadb_refuses(context, operator, rows, lhs)))
            continue
        grouping = "global" if context == "global" else "global_having" if context == "global_having" else (
            "having" if context in _HAVING_CONTEXTS else "grouped"
        )
        text, lhs, operator, _ = predicate(grouping, having=context in _HAVING_CONTEXTS)
        views.append((template.format(a=text), _mariadb_refuses(context, operator, text, lhs)))
    # Combinations the deal may leave out: an aggregate left side against subqueries of each type, in a HAVING.
    for lhs, sub_name in (
        ("SUM(x.g)", "decimal"), ("AVG(x.g)", "sum_grouped"), ("SUM(x.g)", "count_grouped"), ("AVG(x.g)", "plain"),
    ):
        operator = deal("boundary_operator", ("IN", "NOT IN") if sqlite else ("IN", "NOT IN", "= ANY", "<> ALL"))
        text = f"{lhs} {operator} ({_MEMBERSHIP_SUBQUERIES[sub_name]})"
        views.append((_MEMBERSHIP_CONTEXTS["having"].format(a=text), _mariadb_refuses("having", operator, text, lhs)))
    return views, used


class MariaDBAggregateLeftSideTests(unittest.TestCase):
    """A HAVING predicate with an aggregate left side is refused on MariaDB, and its derived-table
    remedy is maintained exactly. Where the server's own answer is wrong, the diagnostic says so:
    that is measured here, against the standard, in Python (`_measure_aggregate_predicates`), never
    read off the implementation, and depends on the type of the subquery's output against the type
    of the aggregate."""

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
    # Without GROUP BY (one group) the server's own answer is correct (the view is still refused).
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
        """Every case is refused on MariaDB, offline and on every engine's grammar, with the
        derived-table remedy, which compiles. The diagnostic says the server is wrong where its
        native label (measured below) does, else that the answer would be kept."""
        cases = [(_AggregatePredicate(lhs, operator, subquery, grouped=True, source=source), wrong)
                 for lhs, operator, subquery, source, wrong in self.CASES]
        cases += [(_AggregatePredicate(*case, grouped=False), False) for case in self.GLOBAL_CASES]
        for predicate, wrong in cases:
            with self.subTest(sql=predicate.view_sql()):
                reason = "answers it wrongly" if wrong else "keeps the answer"
                with self.assertRaisesRegex(UnsupportedMaterializedViewError, reason) as caught:
                    self._compile(predicate.view_sql())
                self.assertRegex(str(caught.exception), _LEFT_SIDE_STEP)
                derived = predicate._replace(derived=True).view_sql()
                self._compile(derived)
                if (literal := predicate.literal_derived_sql()) != derived:  # an ALL or NOT IN stays refused there ..
                    with self.assertRaisesRegex(UnsupportedMaterializedViewError, "NOT EXISTS"):
                        self._compile(literal, "mariadb-10.11")
                    self.assertTrue(self._compile(literal).trigger_temporary_tables)  # .. or refreshed afresh on 11.8
                self._compile(predicate.view_sql(), "mysql-8.4")  # MySQL answers them correctly

    @engine_independent
    def test_subquery_output_types_are_read_through_aliases_and_set_operations(self) -> None:
        """The type of what a subquery yields, from the declared column types and MariaDB's
        result types: an alias, a derived table, a CTE, an arm of a set operation; what cannot be
        read (an unknown table, a column of the outer query, a function) may be the same type. It
        picks the diagnostic of the refusal."""
        same_type = (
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
        other_type = (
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
        for subquery, reason in [(q, "answers it wrongly") for q in same_type] + [(q, "keeps the answer") for q in other_type]:
            sql = f"SELECT x.w, COUNT(*) AS n FROM x GROUP BY x.w HAVING SUM(x.g) IN ({subquery})"
            with self.subTest(subquery=subquery), self.assertRaisesRegex(UnsupportedMaterializedViewError, reason) as caught:
                self._compile(sql)
            self.assertRegex(str(caught.exception), _LEFT_SIDE_STEP)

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
            version = parse_engine_version(scratch.server_version, default_dialect="mysql")
            fresh_series = mariadb and mysql_dialect.mariadb_fresh_refresh_series(version.version)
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
                    sql = predicate.view_sql()
                    if mariadb:
                        with self.assertRaisesRegex(UnsupportedMaterializedViewError, "derived table", msg=sql):
                            manager.register_view(f"CREATE VIEW mv{len(views)} AS {sql}")
                        conn.rollback()
                        # The remedy it names registers, and is maintained exactly.
                        sql = predicate._replace(derived=True).view_sql()
                        if (literal := predicate.literal_derived_sql()) != sql:  # an ALL or NOT IN stays refused there
                            if fresh_series:  # .. but on 11.8 and 12.3, refreshed afresh: maintained exactly too
                                manager.register_view(f"CREATE VIEW mv{len(views)} AS {literal}")
                                views.append(literal)
                            else:
                                with self.assertRaisesRegex(UnsupportedMaterializedViewError, "NOT EXISTS", msg=literal):
                                    manager.register_view(f"CREATE VIEW mv{len(views)} AS {literal}")
                                conn.rollback()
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


_QUANTIFIED_FILTERS = {  # the comparison is a filter term of its SELECT
    "where": "SELECT x.id FROM x WHERE {tie}{cmp}",
    "or": "SELECT x.id FROM x WHERE {tie}({cmp} OR x.id = 1)",
    "on": "SELECT x.id FROM x JOIN u ON {tie}{cmp}",
    "left join on": "SELECT x.id FROM x LEFT JOIN u ON {tie}{cmp}",
    "semijoin": "SELECT x.id FROM x WHERE {tie}x.w IN (SELECT u.g FROM u WHERE {cmp_u})",
    "exists": "SELECT x.id FROM x WHERE {tie}EXISTS (SELECT 1 FROM u WHERE {cmp_u})",
    "not exists": "SELECT x.id FROM x WHERE {tie}NOT EXISTS (SELECT 1 FROM u WHERE {cmp_u})",
    "in a scalar subquery's where": "SELECT x.id FROM x WHERE {tie}x.w = (SELECT MAX(u.g) FROM u WHERE {cmp_u})",
    "derived table": "SELECT d.id FROM (SELECT x.id, x.w FROM x WHERE {tie}{cmp}) AS d",
    "cte": "WITH d AS (SELECT x.id, x.w FROM x WHERE {tie}{cmp}) SELECT d.id FROM d",
    "union": "SELECT x.id FROM x WHERE {tie}{cmp} UNION SELECT u.id FROM u",
    "where of a block with having": "SELECT x.id FROM x WHERE {tie}{cmp} GROUP BY x.id HAVING COUNT(*) > 0",
    "in a having's subquery": "SELECT x.w FROM x GROUP BY x.w HAVING EXISTS (SELECT 1 FROM u WHERE {cmp_u})",
}
_QUANTIFIED_VALUES = {  # the comparison is read as a value
    "select list": "SELECT x.id, {cmp} AS f FROM x WHERE {tie}x.id > 0",
    "if": "SELECT x.id FROM x WHERE {tie}IF({cmp}, 1, 0) = 1",
    "case": "SELECT x.id FROM x WHERE {tie}CASE WHEN {cmp} THEN 1 END = 1",
    "is true": "SELECT x.id FROM x WHERE {tie}({cmp}) IS TRUE",
    "coalesce": "SELECT x.id FROM x WHERE {tie}COALESCE({cmp}, 0) = 1",
    "compared": "SELECT x.id FROM x WHERE {tie}({cmp}) = 1",
    "xor": "SELECT x.id FROM x WHERE {tie}({cmp} XOR x.id = 1)",
    "scalar subquery": "SELECT x.id FROM x WHERE {tie}(SELECT {cmp})",
    "on, if": "SELECT x.id FROM x JOIN u ON {tie}IF({cmp}, 1, 0) = 1",
    "having": "SELECT x.id FROM x GROUP BY x.id, x.w HAVING {tie}{cmp}",
    "having alias": "SELECT x.id, x.w, {cmp} AS b FROM x GROUP BY x.id, x.w HAVING {tie}b",
    "group by": "SELECT COUNT(*) AS n FROM x GROUP BY {cmp}",
    "order by": "SELECT x.id FROM x WHERE {tie}x.id > 0 ORDER BY {cmp}, x.id LIMIT 3",
    "window": "SELECT x.id, SUM({cmp}) OVER () AS n FROM x WHERE {tie}x.id > 0",
    "filter clause": "SELECT COUNT(*) FILTER (WHERE {tie}{cmp}) AS n FROM x",
}
# The positions the MariaDB fresh refresh admits (`_fresh_refresh_position`): measured equal to the live view.
_FRESH_POSITIONS = (frozenset(_QUANTIFIED_FILTERS) - {"where of a block with having", "in a having's subquery"}) | {
    "select list", "if", "case", "is true", "coalesce", "compared", "xor", "on, if",
}


def _shape_admits(position: str, left: str, quantifier: str, nots: int) -> bool:
    """What every MariaDB series admits (`_mariadb_refusal`): an IN or ANY filter term, no subquery on its left."""
    return position in _QUANTIFIED_FILTERS and quantifier != "ALL" and nots == 0 and "SELECT" not in left


def _quantified_grammar() -> Any:
    """(position, view, left side, quantifier, NOTs above it) for every position of `_QUANTIFIED_FILTERS` and
    `_QUANTIFIED_VALUES`, around every quantifier, operator, left side and tie of the left side (none, a constant,
    IN, a scalar subquery, an aggregate subquery)."""
    sub = "(SELECT v.g FROM v)"
    ties = (
        "", "x.w = 2 AND ", "x.w IN (2) AND ", "x.w = (SELECT MIN(u.k) FROM u WHERE u.k = 2) AND ",
        "x.w = (SELECT u.g FROM u WHERE u.id = 1) AND ",
    )
    for position, template in {**_QUANTIFIED_FILTERS, **_QUANTIFIED_VALUES}.items():
        for tie in ties:
            if "{tie}" not in template and tie:
                continue
            for operator in ("<", "<=", ">", ">=", "=", "<>"):
                for quantifier in ("ALL", "ANY", "SOME"):
                    for nots in (0, 1, 2):
                        for left in (
                            "x.w", "x.w + 0", "x.id", "2", "(SELECT 2)", "(SELECT u.k FROM u WHERE u.id = 1)",
                            "COALESCE((SELECT MAX(u.k) FROM u), 2)", "(SELECT u.k FROM u WHERE u.id = x.id)",
                        ):
                            if "cmp_u" in template and left != "x.w":
                                continue
                            comparison = f"{'NOT ' * nots}({left} {operator} {quantifier} {sub})"
                            view = template.format(tie=tie, cmp=comparison, cmp_u=comparison.replace(left, "u.g"))
                            yield position, view, left, quantifier, nots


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

    def _run_batch(self, conn: Any, driver: Any, generated: Sequence[Tuple[str, bool]], mariadb: bool) -> None:
        """Registers the views over ``conn``; ``driver`` (the same connection or another to the
        same database) writes and reads."""
        _transactions(conn, [self.SEED_ROWS])
        manager = MaterializedViewManager(conn, ignore_limitations=True)
        views: List[str] = []
        fresh_series = mariadb and mysql_dialect.mariadb_fresh_refresh_series(
            parse_engine_version(conn.server_version, default_dialect="mysql").version
        )
        for sql, refused in generated:
            if mariadb and refused:
                try:
                    manager.register_view(f"CREATE VIEW mv{len(views)} AS {sql}")
                except UnsupportedMaterializedViewError as refusal:
                    self.assertRegex(str(refusal), "derived table|pair of NOTs|not measured exact", sql)
                    conn.rollback()
                    continue
                # 11.8 and 12.3 refresh what the shape rule refuses afresh: then maintained like the rest
                self.assertTrue(fresh_series, f"{sql} is not refused")
                views.append(sql)
                continue
            try:
                manager.register_view(f"CREATE VIEW mv{len(views)} AS {sql}")
            except Exception as exc:
                raise AssertionError(f"registration of {sql!r} failed: {exc}") from exc
            views.append(sql)
        conn.commit()

        queries = _view_queries(views)
        _assert_views_match(self, views, _transactions(driver, [queries]), "population")
        for statements in _MEMBERSHIP_TRANSITIONS:  # each statement its own transaction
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
        expected = {f"context:{c}" for c in _MEMBERSHIP_CONTEXTS} | {f"sub:{s}" for s in _MEMBERSHIP_SUBQUERIES}
        expected |= {f"row_sub:{s}" for s in _MEMBERSHIP_ROW_SUBQUERIES}
        expected |= {f"operator:{o}" for o in (("IN", "NOT IN") if sqlite else _MEMBERSHIP_OPERATORS)}
        if sqlite:
            expected |= {f"relation:{r}" for r in _MEMBERSHIP_RELATIONS} | {"row_target:relation"}
        self.assertEqual(expected - used, set(), "productions the batches never reach")

        views = list(generated_views)
        views += list(_MEMBERSHIP_REGRESSIONS) + list(_MEMBERSHIP_SQLITE_REGRESSIONS if sqlite else extra)
        batches = (len(views) + per_batch - 1) // per_batch

        def run(batch: int) -> None:
            conn = connect(batch)
            driver = conn
            try:
                mariadb = "mariadb" in str(getattr(conn, "server_version", "")).lower()
                driver = drive(batch) if drive is not None else conn
                self._run_batch(conn, driver, views[batch * per_batch : (batch + 1) * per_batch], mariadb)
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

        self._run_generated(connect, sqlite=True, generated=112, per_batch=16)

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
            connect, sqlite=False, generated=64, per_batch=8, drop=drop, extra=extra, mariadb=mariadb,
            drive=lambda batch: _mysql_connect(f"{prefix}_{batch + 1}", client_flag=_MYSQL_MULTI_STATEMENTS),
        )

    @unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN is not set; native MySQL/MariaDB test only")
    def test_native_mysql_membership_writes_stay_linear(self) -> None:
        """A write reads a number of rows that grows with the tables, not with their
        product: a guard must leave the engine's own plan of ``> ALL`` (a lookup of
        the subquery's MIN/MAX) alone. Rows read are counted by the server, so the
        bound does not depend on timing. MariaDB refuses those predicates (11.8 and
        12.3 refresh them afresh instead) and keeps ``IN`` and ``ANY`` filters in the
        plain refresh, checked with a bound of their own."""
        views = {
            "all": "SELECT x.id FROM x WHERE x.g > ALL (SELECT v.g FROM v)",
            "not_any": "SELECT x.id FROM x WHERE NOT (x.g > ANY (SELECT v.g FROM v))",
            "and_all": "SELECT x.id FROM x WHERE x.w = 1 AND x.g < ALL (SELECT v.g FROM v)",
            "not_in": "SELECT x.id FROM x WHERE x.g NOT IN (SELECT v.g FROM v)",
            "derived": "SELECT d.w, d.s FROM (SELECT x.w, SUM(x.g) AS s FROM x GROUP BY x.w) AS d "
            "WHERE d.s > ALL (SELECT v.g FROM v)",
        }
        filters = {
            "in": "SELECT x.id FROM x WHERE x.g IN (SELECT v.g FROM v)",
            "any": "SELECT x.id FROM x WHERE x.g > ANY (SELECT v.g FROM v)",
        }
        conn = _mysql_connect()
        try:
            version = parse_engine_version(conn.server_version, default_dialect="mysql")
            if version.subdialect.value != "mariadb":
                del views["and_all"], views["derived"]  # refused there: the left side may read a const table
                self._assert_writes_stay_linear(conn, views)
            elif mysql_dialect.mariadb_fresh_refresh_series(version.version):
                # 11.8 and 12.3 refresh every one afresh: still a pass over x and v per write
                self._assert_writes_stay_linear(conn, views, fresh=True)
                self._assert_writes_stay_linear(conn, filters)
            else:  # every ALL and every negation is refused
                self._assert_writes_stay_linear(conn, filters, refused=views)
        finally:
            conn.close()

    def _assert_writes_stay_linear(
        self, conn: Any, views: Mapping[str, str], *, refused: Mapping[str, str] = {}, fresh: bool = False
    ) -> None:
        """Registers ``views`` (``refused`` must not register) over fresh tables, then bounds the rows one write of
        each base table reads by a few passes over both, and compares every view with its query."""
        database = f"matview_cost_{uuid.uuid4().hex[:8]}"
        x_rows, v_rows = 2000, 200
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
            manager = MaterializedViewManager(conn, ignore_limitations=True)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                for name, sql in refused.items():
                    with self.assertRaisesRegex(UnsupportedMaterializedViewError, "NOT EXISTS", msg=sql):
                        manager.register_view(f"CREATE VIEW mv_{name} AS {sql}")
                    conn.rollback()
                for name, sql in views.items():
                    plan = manager.register_view(f"CREATE VIEW mv_{name} AS {sql}")
                    self.assertEqual(bool(plan.trigger_temporary_tables), fresh, sql)
            conn.commit()

            def rows_read(statement: str) -> int:
                cur.execute("SHOW SESSION STATUS LIKE 'Handler_read%'")
                before = {key: int(value) for key, value in cur.fetchall()}
                cur.execute(statement)
                conn.commit()
                cur.execute("SHOW SESSION STATUS LIKE 'Handler_read%'")
                return sum(int(value) - before[key] for key, value in cur.fetchall())

            # One write maintains every view: a few passes over x and v in all.
            # The quadratic plan reads about x_rows * v_rows / 10 per view.
            budget = 6 * len(views) * (x_rows + v_rows)
            for statement in (f"INSERT INTO x VALUES ({x_rows + 1}, 5000, 1)", f"INSERT INTO v VALUES ({v_rows + 1}, 5000)"):
                read = rows_read(statement)
                self.assertLess(read, budget, f"{statement} read {read} rows over {len(views)} views")
            for name, sql in views.items():
                cur.execute(f"SELECT * FROM mv_{name}")
                maintained = sorted(map(repr, cur.fetchall()))
                cur.execute(sql)
                self.assertEqual(maintained, sorted(map(repr, cur.fetchall())), sql)
        finally:
            conn.rollback()
            cur.execute(f"DROP DATABASE {database}")

    @engine_independent
    def test_quantified_comparisons_the_server_keeps_stale_are_refused(self) -> None:
        """Refused whatever is ignored. MySQL: for the polarity and left sides measured stale (the native test shows
        it) and no other: ``ALL`` and a negated ``ANY`` that filter, over a table that may be read once. MariaDB: by
        the shape alone, every quantified ``ALL`` and every ``ANY`` that is no filter term, whatever its left side
        is (see `test_mariadb_refusal_is_decided_by_the_shape_of_the_comparison`)."""
        every, none = (True, True), (False, False)
        maria = (False, True)  # refused on MariaDB only: a stale answer there needs no const table
        d, body = _QUANTIFIED_FROM, "(SELECT v.g FROM v)"
        pinned = "SELECT x.id FROM x, u WHERE {} AND u.g > ALL " + body
        cases = {  # view -> (refused on MySQL, refused on MariaDB)
            f"{d} d.m > ALL {body}": every,
            f"{d} NOT d.m >= SOME {body}": every,
            f"{d} NOT (x.id = 1 OR d.m <= ANY {body})": every,
            f"{d} NOT NOT d.m < ALL {body}": every,
            f"{d} d.m <=> 4 > ALL {body}": every,
            f"SELECT x.id FROM x JOIN (SELECT MAX(u.g) AS m FROM u) AS d ON d.m > ALL {body}": every,
            f"{d} d.m > ANY {body}": none,
            f"SELECT x.id FROM x WHERE x.w >= ALL ({body})": maria,  # sqlglot reads ALL ((..)) as a function call
            f"{d} NOT d.m > ALL {body}": maria,
            f"{d} CASE WHEN d.m > ALL {body} THEN 1 END = 1": maria,
            f"{d} (d.m > ALL {body}) IS TRUE": maria,
            f"{d} d.m <=> (4 > ALL {body})": maria,
            f"SELECT x.id, d.m > ALL {body} AS f FROM x, (SELECT MAX(u.g) AS m FROM u) AS d": maria,
            f"SELECT x.id FROM x WHERE x.w > ALL {body}": maria,
            f"SELECT x.id FROM x WHERE 4 > ALL {body}": maria,
            f"SELECT x.id FROM x WHERE (SELECT MAX(u.g) FROM u) > ALL {body}": maria,
            pinned.format("u.id = 1"): every,
            pinned.format("u.id IN (1)"): every,
            pinned.format("u.id BETWEEN 1 AND 1"): every,
            pinned.format("NOT (u.id <> 1)"): every,
            pinned.format("u.id BETWEEN 1 AND 2"): maria,
            pinned.format("u.id <> 1"): maria,
            **{_QUANTIFIED_IN.format(host, f"u.g > ALL {body}"): every for host in ("IN", "NOT IN", "= ANY", "<> ALL")},
            f"SELECT x.id FROM x WHERE EXISTS (SELECT 1 FROM u WHERE u.id = 1 AND u.g > ALL {body})": every,
        }
        # refused on MariaDB by the rule for an aggregate on its left side first
        aggregate_left_side = {f"{d} d.m <=> 4 > ALL {body}", f"SELECT x.id FROM x WHERE (SELECT MAX(u.g) FROM u) > ALL {body}"}
        for sql, refused in cases.items():
            # (11.4: a series without the fresh refresh, `test_mariadb_fresh_refresh_admits_by_position` covers 11.8)
            for version in ("mysql-8.4", "mysql-9.7", "mariadb-10.11", "mariadb-11.4"):
                with self.subTest(sql=sql, version=version):
                    expected = refused[version.startswith("mariadb")]
                    if not expected:
                        self._compile_view(sql, version)
                        continue
                    remedy = "NOT EXISTS|CASE WHEN EXISTS"
                    if version.startswith("mariadb"):
                        remedy = "Remove the pair of NOTs" if "NOT NOT" in sql else "." if sql in aggregate_left_side else remedy
                    with self.assertRaisesRegex(UnsupportedMaterializedViewError, remedy):
                        self._compile_view(sql, version)

    @unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN is not set; native MySQL/MariaDB test only")
    def test_native_stale_quantified_comparisons_are_refused_and_their_rewrites_match(self) -> None:
        """The defect, shown without matview (a trigger's cached answer to the view differs from a
        fresh one), the refusal, and the NOT EXISTS rewrite maintained equal to the refused view."""
        database = f"matview_quant_{uuid.uuid4().hex[:8]}"
        admin = _mysql_connect()
        admin.cursor().execute(f"CREATE DATABASE {database}")
        conn = _mysql_connect(database)
        try:
            cur = conn.cursor()
            cases = _QUANTIFIED_MARIADB if "mariadb" in conn.server_version.lower() else _QUANTIFIED_MYSQL
            for statement in (
                *_QUANTIFIED_TABLES, "CREATE TABLE tick (n INT)", "INSERT INTO x VALUES (1, 1, 2), (2, 2, 2), (3, NULL, 1)",
                "INSERT INTO u VALUES (1, 3, 1), (2, 4, 2)", "INSERT INTO v VALUES (1, 1, 1), (2, 5, 1)",
                *(f"CREATE TABLE cached{i} AS {case.view}" for i, case in enumerate(cases)),
            ):
                cur.execute(statement)
            cur.execute(
                "CREATE TRIGGER cache AFTER INSERT ON tick FOR EACH ROW BEGIN "
                + "".join(f"DELETE FROM cached{i}; INSERT INTO cached{i} {case.view}; " for i, case in enumerate(cases))
                + "END"
            )
            conn.commit()
            # MariaDB 11.8 and 12.3 admit a view itself where the fresh refresh measured exact (compiled here for this
            # server; `test_mariadb_fresh_refresh.py` maintains those views against the live view, a few per table).
            version = parse_engine_version(conn.server_version, default_dialect="mysql")
            fresh_series = version.subdialect.value == "mariadb" and mysql_dialect.mariadb_fresh_refresh_series(version.version)
            fresh: Set[int] = set()
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                manager = MaterializedViewManager(conn, ignore_limitations=True)
                for i, case in enumerate(cases):
                    try:
                        if fresh_series:
                            plan = generate_materialized_view(
                                ";\n".join(_QUANTIFIED_TABLES), f"CREATE VIEW refused{i} AS {case.view}",
                                dialect=Dialect.MYSQL, engine_version=version, ignore_limitations=True,
                            )
                            self.assertTrue(plan.trigger_temporary_tables, case.view)
                            fresh.add(i)
                        else:
                            manager.register_view(f"CREATE VIEW refused{i} AS {case.view}")
                            self.fail(f"admitted: {case.view}")
                    except UnsupportedMaterializedViewError as refusal:
                        self.assertIn("EXISTS", str(refusal), case.view)
                        conn.rollback()
                    manager.register_view(f"CREATE VIEW mv{i} AS {case.rewrite}")
            conn.commit()
            self.assertEqual(bool(fresh), fresh_series, fresh)
            stale: Set[int] = set()
            wrong: Set[int] = set()
            for step in (None, *_QUANTIFIED_DML):
                if step:
                    cur.execute(step)
                cur.execute("INSERT INTO tick VALUES (1)")
                conn.commit()
                for i, case in enumerate(cases):
                    rows = []
                    for query in (case.view, f"SELECT * FROM mv{i}", f"SELECT * FROM cached{i}", case.rewrite):
                        cur.execute(query)
                        rows.append(sorted(cur.fetchall()))
                    live, maintained, cached, rewritten = rows
                    if case.server_wrong:
                        if live != rewritten:
                            wrong.add(i)
                        live = rewritten
                    self.assertEqual(maintained, live, f"{case.rewrite}\nafter {step}")
                    if cached != live:
                        stale.add(i)
                conn.commit()
            unknown = {i for i, case in enumerate(cases) if case.stale is None}
            self.assertEqual(stale - unknown, {i for i, case in enumerate(cases) if case.stale})
            # (the server's defect is still there: otherwise the view itself is the oracle again)
            self.assertEqual(wrong, {i for i, case in enumerate(cases) if case.server_wrong})
        finally:
            conn.close()
            admin.cursor().execute(f"DROP DATABASE {database}")
            admin.close()

    @staticmethod
    def _compile_view(view: str, version: str) -> Any:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return generate_materialized_view(
                ";\n".join(_QUANTIFIED_TABLES), f"CREATE VIEW mv AS {view}", dialect=Dialect.MYSQL,
                engine_version=parse_engine_version(version), ignore_limitations=True,
            )

    @engine_independent
    def test_mariadb_refuses_every_view_whose_answer_it_keeps_stale(self) -> None:
        """Soundness: every view of `_FIXED_LEFT_SIDE_CASES` that the native test measured diverging when maintained
        unprotected is refused, on every MariaDB version, with a remedy that names the NOT EXISTS form."""
        for case in _FIXED_LEFT_SIDE_CASES:
            if not case.diverges:
                continue
            for version in ("mariadb-10.11", "mariadb-11.4", "mariadb-13.1"):  # 11.8 and 12.3 refresh them afresh
                with self.subTest(sql=case.view, version=version):
                    with self.assertRaisesRegex(UnsupportedMaterializedViewError, "keeps the answer|misreads") as caught:
                        self._compile_view(case.view, version)
                    self.assertRegex(str(caught.exception), r"EXISTS \(SELECT 1 FROM|Remove the pair of NOTs|CASE WHEN EXISTS")

    @engine_independent
    def test_mariadb_refusal_names_the_exists_form_that_keeps_the_rows(self) -> None:
        """The remedy states the form for the polarity (UNKNOWN filters like FALSE under an even number of NOTs); the
        native test registers each form and compares it with the live view."""
        having = "SELECT x.id FROM x GROUP BY x.id, x.w HAVING x.w = 2 AND "
        forms = {
            _fixed(f"x.w = 2 AND {_ALL_V}"): "becomes NOT EXISTS (SELECT 1 FROM t WHERE (p) AND (a > c) IS NOT TRUE)",
            # a negated ANY: the NOT stays around the leaf, whose EXISTS test keeps UNKNOWN
            _fixed("x.w = 2 AND NOT (x.w <= ANY (SELECT v.g FROM v))"): "becomes EXISTS (SELECT 1 FROM t WHERE (p) AND (a <= c) IS NOT FALSE)",
            having + "x.w <> ALL (SELECT v.g FROM v)": "becomes NOT EXISTS (SELECT 1 FROM t WHERE (p) AND (a <> c) IS NOT TRUE)",
            having + "x.w IN (SELECT v.g FROM v)": "becomes EXISTS (SELECT 1 FROM t WHERE (p) AND (a = c) IS TRUE)",
            having + "x.w NOT IN (SELECT v.g FROM v)": "becomes EXISTS (SELECT 1 FROM t WHERE (p) AND (a = c) IS NOT FALSE)",
            having + "NOT (x.w + 0 > ALL (SELECT v.g FROM v))": "becomes NOT EXISTS (SELECT 1 FROM t WHERE (p) AND (a > c) IS FALSE)",
            # as a value (select list, IF, CASE) the three outcomes are written out; a NOT stays around the CASE
            "SELECT x.id FROM x WHERE x.w = 2 AND IF(x.w > ALL (SELECT v.g FROM v), 1, 0) = 1": (
                "becomes CASE WHEN EXISTS (SELECT 1 FROM t WHERE (p) AND (a > c) IS FALSE) THEN 0 WHEN EXISTS "
                "(SELECT 1 FROM t WHERE (p) AND (a > c) IS NULL) THEN NULL ELSE 1 END"
            ),
            _fixed("x.w = 2 AND x.w NOT IN (SELECT v.g FROM v)"): "becomes EXISTS (SELECT 1 FROM t WHERE (p) AND (a = c) IS NOT FALSE)",
            "SELECT x.id, x.w IN (SELECT v.g FROM v) AS b FROM x WHERE x.w = 2": (
                "becomes CASE WHEN EXISTS (SELECT 1 FROM t WHERE (p) AND (a = c) IS TRUE) THEN 1 WHEN EXISTS "
                "(SELECT 1 FROM t WHERE (p) AND (a = c) IS NULL) THEN NULL ELSE 0 END"
            ),
            "SELECT x.id, NOT (x.w < ANY (SELECT v.g FROM v)) AS b FROM x WHERE x.w = 2": (
                "becomes CASE WHEN EXISTS (SELECT 1 FROM t WHERE (p) AND (a < c) IS TRUE) THEN 1 WHEN EXISTS "
                "(SELECT 1 FROM t WHERE (p) AND (a < c) IS NULL) THEN NULL ELSE 0 END"
            ),
            # an aggregate on the left of a filter IN: tested outside the block that computes it
            "SELECT x.w FROM x GROUP BY x.w HAVING SUM(x.k) IN (SELECT v.g FROM v)": "the predicate as written",
            _fixed("NOT (NOT (x.w IN (SELECT v.g FROM v)))"): "Remove the pair of NOTs",
            _fixed("(SELECT u.k FROM u WHERE u.id = 1) > ANY (SELECT v.g FROM v)"): "then WHERE d.m > ANY (SELECT ..)",
            _fixed("(SELECT u.k FROM u WHERE u.id = 1) IN (SELECT v.g FROM v)"): "then WHERE d.m IN (SELECT ..)",
        }
        for view, form in forms.items():
            with self.subTest(sql=view), self.assertRaises(UnsupportedMaterializedViewError) as caught:
                self._compile_view(view, "mariadb-10.11")
            self.assertIn(form, str(caught.exception))
            if "EXISTS (" in form or "d.m" in form:
                self.assertIn("when a and c have the same data type and collation", str(caught.exception))

    @engine_independent
    def test_mariadb_refusal_is_decided_by_the_shape_of_the_comparison(self) -> None:
        """MariaDB admits a quantified comparison only as an ANY or SOME that AND, OR and parentheses alone join to the
        WHERE or JOIN .. ON of its own SELECT, with no subquery on its left, whatever that is tied to. Every position of the grammar is built
        around every quantifier and every tie of the left side (none, a constant, IN, a scalar subquery, an aggregate
        subquery): no tie changes the verdict."""
        for position, view, left, quantifier, nots in _quantified_grammar():
            with self.subTest(position=position, sql=view):
                if _shape_admits(position, left, quantifier, nots):
                    mysql_dialect.refuse_stale_quantified_comparisons(view, mariadb=True)
                else:
                    with self.assertRaises(UnsupportedMaterializedViewError):
                        mysql_dialect.refuse_stale_quantified_comparisons(view, mariadb=True)
        # the compile path applies it, on every version without the fresh refresh
        for version in ("mariadb-10.11", "mariadb-11.4", "mariadb-13.1"):
            with self.assertRaises(UnsupportedMaterializedViewError):
                self._compile_view(_fixed(f"x.w = 2 AND {_ALL_V}"), version)
        # a predicate under a NOT is refused also as a column of a derived table or CTE that is filtered outside
        column = "SELECT id, NOT (w IN (SELECT g FROM v)) AS f FROM x"
        for view in (f"SELECT d.id FROM ({column}) d WHERE d.f", f"WITH d AS ({column}) SELECT d.id FROM d WHERE d.f"):
            with self.subTest(sql=view), self.assertRaises(UnsupportedMaterializedViewError):
                mysql_dialect.refuse_stale_quantified_comparisons(view, mariadb=True)

    @engine_independent
    def test_mariadb_fresh_refresh_admits_by_position(self) -> None:
        """MariaDB 11.8 and 12.3 refresh a view the shape rule refuses by its original query prepared afresh: the
        refresh admits a subquery predicate by its position alone (`_FRESH_POSITIONS`: WHERE, ON or select list of a
        SELECT without HAVING, at any depth of expression), whatever its quantifier, NOTs, left side or tie, and
        refuses the rest, and every predicate over a subquery with a window function, with the reason it is not
        measured exact. The native differential tests measure the admitted positions."""
        for position, view, left, quantifier, nots in _quantified_grammar():
            with self.subTest(position=position, sql=view):
                if position in _FRESH_POSITIONS or _shape_admits(position, left, quantifier, nots):
                    mysql_dialect.refuse_stale_quantified_comparisons(view, mariadb=True, fresh_refresh=True)
                else:
                    with self.assertRaisesRegex(UnsupportedMaterializedViewError, "not measured exact for this predicate: its position"):
                        mysql_dialect.refuse_stale_quantified_comparisons(view, mariadb=True, fresh_refresh=True)
        windowed = "(SELECT FIRST_VALUE(v.g) OVER (ORDER BY v.id) FROM v)"
        for view in (
            _fixed(f"x.w > ALL {windowed}"), _fixed(f"IF(x.w IN {windowed}, 1, 0) = 1"),
            f"SELECT x.id, x.w = ANY {windowed} AS b FROM x",
        ):
            with self.subTest(sql=view), self.assertRaisesRegex(UnsupportedMaterializedViewError, "a window function in its subquery"):
                mysql_dialect.refuse_stale_quantified_comparisons(view, mariadb=True, fresh_refresh=True)

    @engine_independent
    def test_mariadb_fresh_refresh_by_series(self) -> None:
        """The fresh refresh is chosen on the server series that re-prepare it (11.8, 12.3: an allow-list, whatever
        the server string spells around the version) and only for a view the shape rule refuses; it reads the
        original query, with no NULL guard, into a temporary table created afresh, announced as a full-refresh
        fallback. Every other series keeps the refusal, and MySQL and an admitted filter term keep the plain
        refresh."""
        view = _fixed(f"x.w = 2 AND {_ALL_V}")
        for version in ("mariadb-11.8", "mariadb-12.3", "mariadb-5.5.5-11.8.2-MariaDB-log", "mariadb-12.3.3-MariaDB-ubu2404-log"):
            with self.subTest(version=version):
                plan = self._compile_view(view, version)
                self.assertEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)
                self.assertEqual([d.code for d in plan.strategy_diagnostics], ["MARIADB_FRESH_FULL_REFRESH"])
                self.assertIn("exact result required: falling back to strategy", plan.strategy_diagnostics[0].message)
                self.assertEqual(plan.trigger_temporary_tables, ("__matview_fresh_mv",))
                body = " ".join(plan.trigger_ddls)
                self.assertIn("CREATE TEMPORARY TABLE __matview_fresh_mv LIKE __matview_store_mv", body)
                # a table of that name the writer made is signalled, not dropped
                self.assertRegex(body, "(?s)IF NOT COALESCE\\(FIND_IN_SET\\(HEX\\(DATABASE\\(\\)\\), @`__matview_fresh_mv`\\), 0\\) AND EXISTS.*"
                                 "DROP TEMPORARY TABLE IF EXISTS `__matview_fresh_mv`")
                # the marker adds and removes this database only: the session's other databases keep theirs
                marker = "@`__matview_fresh_mv`"
                self.assertIn(f"SET {marker} = IF(FIND_IN_SET(HEX(DATABASE()), {marker}), {marker}, "
                              f"CONCAT_WS(',', {marker}, HEX(DATABASE())));", body)
                self.assertIn(f"SET {marker} = NULLIF(TRIM(BOTH ',' FROM REPLACE(CONCAT(',', {marker}, ','), "
                              "CONCAT(',', HEX(DATABASE()), ','), ',')), '');", body)
                # the original query as written, in the population and in every refresh: no NULL guard
                self.assertIn(
                    "INSERT INTO __matview_fresh_mv (id)\n    SELECT x.id FROM x WHERE x.w = 2 AND x.w > ALL (SELECT v.g FROM v "
                    "LOCK IN SHARE MODE) LOCK IN SHARE MODE;", body,
                )  # every scope a locking read, as in the plain refresh
                self.assertNotIn("IS NULL", body)
                self.assertTrue(plan.initial_populate_sqls[0].endswith(f"\n{view};"), plan.initial_populate_sqls[0])
        for version in ("mariadb-10.11", "mariadb-11.4", "mariadb-12.0", "mariadb-13.1", "mariadb-5.5.5-10.11.8-MariaDB-log"):
            with self.subTest(version=version), self.assertRaisesRegex(UnsupportedMaterializedViewError, "keeps the answer"):
                self._compile_view(view, version)
        for version, admitted in (("mysql-8.4", _fixed("x.w IN (SELECT v.g FROM v)")), ("mariadb-11.8", _fixed("x.w IN (SELECT v.g FROM v)"))):
            with self.subTest(version=version, sql=admitted):
                plan = self._compile_view(admitted, version)
                self.assertEqual(plan.trigger_temporary_tables, ())
                self.assertNotIn("CREATE TEMPORARY TABLE", " ".join(plan.trigger_ddls))
        self.assertTrue(mysql_dialect.mariadb_fresh_refresh_series((11, 8, 0)))
        self.assertFalse(mysql_dialect.mariadb_fresh_refresh_series((11, 80, 0)))
        self.assertFalse(mysql_dialect.mariadb_fresh_refresh_series((1, 18, 0)))

    @engine_independent
    def test_mariadb_refusal_admits_what_it_measured_exact(self) -> None:
        """IN and ANY filter terms, and what is no subquery predicate: answered afresh."""
        admitted = (
            _fixed("x.w = 2 AND x.w > ANY (SELECT v.g FROM v)"), _fixed("x.w = 2 AND x.w = ANY (SELECT v.g FROM v)"),
            _fixed("x.w = 2 AND x.w <> ANY (SELECT v.g FROM v)"), _fixed("x.w = 2 AND x.w IN (SELECT v.g FROM v)"),
            _fixed("(x.w = 2 AND x.w IN (SELECT v.g FROM v)) OR x.id = 1"),
            "SELECT x.id FROM x JOIN u ON u.id = x.id AND x.w IN (SELECT v.g FROM v)",
            _fixed("x.w = 2 AND x.w > (SELECT MAX(v.g) FROM v)"), _fixed("x.w = 2 AND NOT (x.w > (SELECT MAX(v.g) FROM v))"),
            _fixed("x.w = 2 AND EXISTS (SELECT 1 FROM v WHERE v.g < x.w)"),
            "SELECT x.id FROM x GROUP BY x.id, x.w HAVING x.w > 1 AND SUM(x.k) > 1",
            "SELECT x.id FROM x WHERE x.w IN (SELECT u.g FROM u WHERE u.k > ANY (SELECT v.g FROM v))",
        )
        for view in admitted:
            for version in ("mariadb-10.11", "mariadb-12.3"):
                with self.subTest(sql=view, version=version):
                    try:
                        self._compile_view(view, version)
                    except UnsupportedMaterializedViewError as refusal:
                        self.fail(f"refused a view without an ordering ALL or negated ANY: {refusal}")

    @unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN is not set; native MySQL/MariaDB test only")
    def test_native_mariadb_fixed_left_sides_diverge_only_where_refused(self) -> None:
        """Every view of `_FIXED_LEFT_SIDE_CASES` is registered unprotected (the refusal switched off: what master did)
        and compared with the live view after every step of `_FIXED_LEFT_SIDE_STEPS` (v, x and u changed by single and
        multi-row statements, committed and rolled back; the fresh refresh switched off too): it diverges exactly where
        the table says, and the real registration refuses every view that does, except on MariaDB 11.8 and 12.3, which
        refresh it afresh. A view the registration lets through is maintained equal to the live view
        after every step (the oracle is the live view on the same server state). The views go in batches of a
        database each: every view adds triggers that the server keeps in memory per connection."""
        admin = _mysql_connect()
        try:
            if "mariadb" not in admin.server_version.lower():
                self.skipTest("a MariaDB defect")
            diverged: Set[str] = set()
            for first in range(0, len(_FIXED_LEFT_SIDE_CASES), 6):
                diverged |= self._fixed_left_side_divergences(admin, _FIXED_LEFT_SIDE_CASES[first : first + 6])
        finally:
            admin.close()
        self.assertEqual(diverged, {case.view for case in _FIXED_LEFT_SIDE_CASES if case.diverges})

    def _fixed_left_side_divergences(self, admin: Any, cases: Sequence[_FixedLeftSide]) -> Set[str]:
        """The views of `cases` whose unprotected maintenance left the live view; the refusal must cover each, and the
        views it admits must stay equal."""
        database = f"matview_fixed_{uuid.uuid4().hex[:8]}"
        admin.cursor().execute(f"CREATE DATABASE {database}")
        conn = _mysql_connect(database)
        try:
            cur = conn.cursor()
            for statement in (
                *_QUANTIFIED_TABLES, "INSERT INTO x VALUES (1, 1, 2), (2, 2, 2), (3, NULL, 1), (4, 2, 3), (5, 3, 2)",
                "INSERT INTO u VALUES (1, 3, 1), (2, 4, 2), (3, 2, 2)", "INSERT INTO v VALUES (1, 1, 1), (2, 5, 1)",
            ):
                cur.execute(statement)
            conn.commit()
            refused: Set[str] = set()
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                manager = MaterializedViewManager(conn, ignore_limitations=True)
                for i, case in enumerate(cases):
                    try:
                        manager.register_view(f"CREATE VIEW mv{i} AS {case.view}")
                    except UnsupportedMaterializedViewError:
                        conn.rollback()
                        refused.add(case.view)
                    with mock.patch.object(mysql_dialect, "refuse_stale_quantified_comparisons"), mock.patch.object(
                        mysql_dialect, "needs_mariadb_fresh_refresh", return_value=False
                    ):
                        manager.register_view(f"CREATE VIEW raw{i} AS {case.view}")
            conn.commit()
            diverged: Set[str] = set()
            for number, (statements, commit) in enumerate((((), True), *_FIXED_LEFT_SIDE_STEPS)):
                for statement in statements:
                    cur.execute(statement)
                conn.commit() if commit else conn.rollback()
                for i, case in enumerate(cases):
                    cur.execute(case.view)
                    live = sorted(map(repr, cur.fetchall()))
                    for table in (f"mv{i}", f"raw{i}"):
                        if table.startswith("mv") and case.view in refused:
                            continue
                        cur.execute(f"SELECT * FROM {table}")
                        if sorted(map(repr, cur.fetchall())) != live:
                            if table.startswith("mv"):
                                self.fail(f"{case.view}\nadmitted, but differs from the live view after step {number}: {statements}")
                            diverged.add(case.view)
                conn.commit()
            version = parse_engine_version(conn.server_version, default_dialect="mysql")
            if not mysql_dialect.mariadb_fresh_refresh_series(version.version):
                self.assertLessEqual(diverged, refused, "a diverging view is not refused")
            return diverged
        finally:
            conn.close()
            admin.cursor().execute(f"DROP DATABASE {database}")

    @unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN is not set; native MySQL/MariaDB test only")
    def test_native_mariadb_wrong_subquery_answers_are_maintained_equal_to_the_live_view(self) -> None:
        """MariaDB answers these subquery predicates wrongly (window-function subquery under IN: never a row; NOT IN and
        <> ALL over a materialized derived table of integers: a fractional left side is rounded onto the integer,
        11.8 and 12.3), the same way at every execution. The maintained view must equal what the server answers
        for the live query after every change (the contract is the live view, not the SQL standard)."""
        database = f"matview_wrong_{uuid.uuid4().hex[:8]}"
        admin = _mysql_connect()
        admin.cursor().execute(f"CREATE DATABASE {database}")
        conn = _mysql_connect(database)
        try:
            if "mariadb" not in conn.server_version.lower():
                self.skipTest("a MariaDB defect")
            cur = conn.cursor()
            views = (
                "SELECT x.id FROM x WHERE x.gi IN (SELECT SUM(v.hi) OVER (PARTITION BY v.k) FROM v)",
                "SELECT x.id FROM x WHERE x.d IN (SELECT t.s FROM (SELECT SUM(v.g) AS s FROM v GROUP BY v.id) AS t)",
                "SELECT x.id FROM x WHERE x.d IN (SELECT t.g FROM (SELECT DISTINCT v.g FROM v) AS t)",
            )
            for statement in (
                "CREATE TABLE x (id INT PRIMARY KEY, gi INT, d DECIMAL(10, 1))",
                "CREATE TABLE v (id INT PRIMARY KEY, g INT, hi INT, k INT)",
                "INSERT INTO x VALUES (1, 1, 0.5), (2, 3, 2.5), (3, NULL, 1.0), (4, 2, NULL)",
                "INSERT INTO v VALUES (1, 1, 1, 1), (2, 3, 3, 1), (3, 1, 2, 2)",
            ):
                cur.execute(statement)
            conn.commit()
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                manager = MaterializedViewManager(conn, ignore_limitations=True)
                for i, view in enumerate(views):
                    manager.register_view(f"CREATE VIEW mv{i} AS {view}")
            conn.commit()
            rng = random.Random(20261215)
            answers: Dict[int, Set[Tuple[Any, ...]]] = {i: set() for i in range(len(views))}
            for step in range(60):
                key = rng.randint(1, 6)
                n = lambda: rng.choice(("NULL", "0", "1", "2", "3", "5"))  # noqa: E731
                cur.execute(rng.choice((
                    f"INSERT IGNORE INTO v VALUES ({key}, {n()}, {n()}, {rng.randint(1, 2)})",
                    f"UPDATE v SET g = {n()}, hi = {n()} WHERE id = {key}",
                    f"DELETE FROM v WHERE id = {key}",
                    f"INSERT IGNORE INTO x VALUES ({key}, {n()}, {rng.choice(('NULL', '0.5', '1.0', '2.5', '3.0'))})",
                    f"UPDATE x SET gi = {n()} WHERE id = {key}",
                    f"DELETE FROM x WHERE id = {key}",
                )))
                conn.commit()
                for i, view in enumerate(views):
                    live, maintained = [], []
                    for query, rows in ((view, live), (f"SELECT * FROM mv{i}", maintained)):
                        cur.execute(query)
                        rows.extend(sorted(cur.fetchall()))
                    self.assertEqual(maintained, live, f"{view}\nafter step {step}")
                    answers[i].add(tuple(live))
            # The steps move the derived-table views between empty and non-empty answers, so equality is not the empty
            # set matching itself (the window view answers no row at all on the affected servers).
            self.assertTrue(all(len(answers[i]) >= 2 for i in (1, 2)), answers)
        finally:
            conn.close()
            admin.cursor().execute(f"DROP DATABASE {database}")
            admin.close()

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
            for version in ("mariadb-10.11", "mysql-8.4"):  # 11.8 and 12.3 refresh these afresh, unguarded
                mariadb = version.startswith("mariadb")
                # The shape refusal of these predicates (tested on its own) is switched off: this is the guard's SQL.
                with mock.patch.object(mysql_dialect, "refuse_stale_quantified_comparisons"):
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
        nesting, are refused where the NULL guard rewrites the predicate (the
        parenthesized remedies run in the native test). MariaDB 11.8 and 12.3 refresh
        such a view by its original text, with no guard: what the server binds
        is the live view's own reading (`test_native_mariadb_fresh_refresh_equals_the_live_view`)."""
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
            # A value, not a filter term, whatever its left side is.
            f"(SELECT MAX(v.g) FROM v WHERE v.id = x.id) IN {subquery}": "derived table",
            f"x.g = x.id IN {subquery}": "CASE WHEN EXISTS",
            f"x.g < x.id = ANY {subquery}": "CASE WHEN EXISTS",
            f"x.g LIKE '1' IN {subquery}": "CASE WHEN EXISTS",
            nested: "nested more than 6 deep",
        }

        def generate(item: str) -> None:
            generate_materialized_view(
                schema, f"CREATE VIEW mv AS SELECT {item} AS f FROM x", dialect=Dialect.MYSQL,
                engine_version=parse_engine_version("mariadb-10.11"), ignore_limitations=True,
            )

        for item, remedy in refused.items():
            with self.subTest(item=item), self.assertRaisesRegex(UnsupportedMaterializedViewError, remedy):
                generate(item)
        for condition in (
            f"x.g < x.id = ANY {subquery}",
            f"x.g LIKE '1' IN {subquery}",
        ):
            with self.subTest(condition=condition):
                generate_materialized_view(
                    schema, f"CREATE VIEW mv AS SELECT x.id FROM x WHERE {condition}", dialect=Dialect.MYSQL,
                    engine_version=parse_engine_version("mariadb-10.11"), ignore_limitations=True,
                )
        # A subquery on the left, correlated too: refused, with the EXISTS form.
        with self.assertRaisesRegex(UnsupportedMaterializedViewError, "left side is a constant.*EXISTS"):
            generate_materialized_view(
                schema, f"CREATE VIEW mv AS SELECT x.id FROM x WHERE (SELECT MAX(v.g) FROM v WHERE v.id = x.id) IN {subquery}",
                dialect=Dialect.MYSQL, engine_version=parse_engine_version("mariadb-10.11"), ignore_limitations=True,
            )
        # MariaDB reads this as ``x.g = (x.id IN ..)``: a value.
        with self.assertRaisesRegex(UnsupportedMaterializedViewError, "CASE WHEN EXISTS"):
            generate_materialized_view(
                schema, f"CREATE VIEW mv AS SELECT x.id FROM x WHERE x.g = x.id IN {subquery}", dialect=Dialect.MYSQL,
                engine_version=parse_engine_version("mariadb-10.11"), ignore_limitations=True,
            )

        for item, remedy in refused.items():
            if remedy in ("Parenthesize", "nested more than 6 deep"):
                with self.subTest(fresh=item):
                    plan = generate_materialized_view(
                        schema, f"CREATE VIEW mv AS SELECT {item} AS f FROM x", dialect=Dialect.MYSQL,
                        engine_version=parse_engine_version("mariadb-11.8"), ignore_limitations=True,
                    )
                    self.assertTrue(plan.trigger_temporary_tables)

        def generate_having(condition: str) -> None:
            generate_materialized_view(
                schema, f"CREATE VIEW mv AS SELECT x.id AS k, COUNT(*) AS n FROM x GROUP BY x.id HAVING {condition}",
                dialect=Dialect.MYSQL, engine_version=parse_engine_version("mariadb-10.11"), ignore_limitations=True,
            )

        for condition in (
            f"COUNT(*) IN {subquery}", f"MAX(x.g) <> ALL {subquery}", f"NOT (MIN(x.g) = ANY {subquery})",
            f"COALESCE(MAX(x.g), 0) IN {subquery}", f"COUNT(DISTINCT x.g) = ANY {subquery}",
            f"SUM(x.g) IN {subquery}", f"AVG(x.g) NOT IN {subquery}", f"COUNT(DISTINCT x.g) > ANY {subquery}",
            f"COUNT(*) > ALL {subquery}", f"MIN(x.g) <= ANY {subquery}", f"NOT (MAX(x.g) + 0 < ALL {subquery})",
            f"SUM(x.g) IN {subquery} AND COUNT(*) > 1",
        ):
            with self.subTest(having=condition), self.assertRaisesRegex(UnsupportedMaterializedViewError, _LEFT_SIDE_STEP):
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

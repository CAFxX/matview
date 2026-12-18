#!/usr/bin/env python3
"""Native result types of materialized projections and aggregates.

Each view below is materialized and compared with a live view of the same
SELECT on the real engine -- the only oracle -- through population and
INSERT/UPDATE/DELETE/rollback: rows exactly (Python types, floats bit-for-bit,
Decimal digits and scale) and result metadata (DB-API description and the
catalog column type of the reader view vs the live view).

The expression matrix targets result-type rules that differ per engine:
integer arithmetic width and `%` (PostgreSQL keeps int2/int4, MySQL widens),
CASE/COALESCE common types with untyped literals, string types
(varchar/bpchar/text), MIN/MAX type modifiers, SUM/BIT_* result families,
aggregates nested in expressions, window aggregates and one-row AVG scale.
Offline tests pin the planned storage types for the PostgreSQL rules, which
were each confirmed natively.

Native engines: POSTGRES_DSN and/or MYSQL_DSN (MySQL or MariaDB, detected
from the server).
"""

from __future__ import annotations

import os
import unittest
import uuid
import warnings
from typing import Any, Dict, FrozenSet, List, Sequence, Tuple

from matview_sync import (
    Dialect,
    EngineLimitationError,
    EngineLimitationWarning,
    MatviewDiagnosticWarning,
    MaintenanceStrategy,
    MaterializedViewManager,
    UnsupportedMaterializedViewError,
    generate_materialized_view,
)
from mixed_case_sweep import (
    SWEEP_DML as SWEEP_PG_DML,
    SWEEP_NAMINGS,
    SWEEP_VIEWS as SWEEP_PG_VIEWS,
)
from matview.diagnostics import FLOAT_PLAN_DEPENDENT_REFUSED, FLOAT_RELAXED_REFRESH, DiagnosedRefusal
from test_matview_sync import FLOAT_OPT_IN, engine_independent

REFRESH_OPT_IN = ["FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED"]
from test_native_statistical_aggregates import (
    _catalog_types,
    _connect,
    _description,
    _exact,
    _metadata_mismatches,
    _native_engines,
)


def _assert_float_refused_or_refreshed(test: unittest.TestCase, schema: str, select: str, dialect: str,
                                      **kw: Any) -> None:
    """A floating-point order-sensitive aggregate (never misclassified as
    exact) is refused by default (FLOAT_PLAN_DEPENDENT_REFUSED, also with
    ignore_limitations), and maintained by the full refresh of the original
    query only under the per-code FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED opt-in,
    announced by a FLOAT_RELAXED_REFRESH diagnostic."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", MatviewDiagnosticWarning)
        warnings.simplefilter("ignore", EngineLimitationWarning)
        with test.assertRaises(DiagnosedRefusal, msg=select) as ctx:
            generate_materialized_view(schema, f"CREATE VIEW v AS {select};", dialect=dialect,
                                       **{**kw, "ignore_limitations": True})
        test.assertEqual(ctx.exception.diagnostic.code, FLOAT_PLAN_DEPENDENT_REFUSED, select)
        plan = generate_materialized_view(schema, f"CREATE VIEW v AS {select};", dialect=dialect,
                                          accept_limitations=REFRESH_OPT_IN, **kw)
    test.assertEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC, select)
    test.assertIn(FLOAT_RELAXED_REFRESH, [d.code for d in plan.strategy_diagnostics], select)

_TABLE = (
    "CREATE TABLE {t} (id INT PRIMARY KEY, g INT NOT NULL, i INT, s SMALLINT, b BIGINT, "
    "d DECIMAL(12,3), f DOUBLE{dp}, v VARCHAR(16), c CHAR(3))"
)

_SEED = [
    (1, 1, 5, 2, 10, "1.250", 0.5, "ab", "x"),
    (2, 1, -3, 7, 20, "2.500", 1.25, None, "yy"),
    (3, 2, None, 1, None, None, None, "cd", None),
    (4, 2, 8, 4, 40, "-0.125", 3.0, "ef", "z"),
    (5, 3, 0, 0, 0, "0.000", 0.0, "", "w"),
]

_DML = [
    ("insert", "INSERT INTO {t} (id, g, i, s, b, d, f, v, c) VALUES (6, 3, 4, 3, 7, 9.875, 2.5, 'gh', 'q')"),
    ("insert new group", "INSERT INTO {t} (id, g, i, s, b, d, f, v, c) VALUES (7, 4, 50, 5, 9, 1.5, 0.25, 'zz', 'k')"),
    ("update", "UPDATE {t} SET i = i + 1, d = d * 2, v = 'upd' WHERE id IN (1, 4)"),
    ("move group", "UPDATE {t} SET g = 3 WHERE id = 2"),
    ("to null", "UPDATE {t} SET i = NULL, s = NULL, d = NULL, v = NULL WHERE id = 5"),
    ("delete", "DELETE FROM {t} WHERE id = 3"),
]

# (name, projection over {t} rows) -- non-aggregate projections keep id.
_PROJECTIONS = [
    ("int_arith", "i * 2 + s"),
    ("small_arith", "s + s"),
    ("int_mod", "i % 3"),
    ("big_arith", "b + 1"),
    ("dec_mod", "d % 2"),
    ("dec_mul", "d * 2"),
    ("case_lit", "CASE WHEN i > 0 THEN 1 ELSE 0 END"),
    ("case_col_neg", "CASE WHEN i > 0 THEN i ELSE -1 END"),
    ("case_nested", "CASE WHEN i > 0 THEN CASE WHEN s > 1 THEN s ELSE 2 END ELSE i END"),
    ("coalesce_int", "COALESCE(i, 0)"),
    ("coalesce_dec", "COALESCE(d, 0)"),
    ("coalesce_varchar", "COALESCE(v, 'none')"),
    ("case_varchar", "CASE WHEN i > 0 THEN v ELSE 'neg' END"),
    ("upper_varchar", "UPPER(v)"),
    ("win_sum", "SUM(i) OVER (PARTITION BY g)"),
    ("win_min_dec", "MIN(d) OVER (PARTITION BY g)"),
    ("win_count", "COUNT(i) OVER (PARTITION BY g)"),
    ("win_max_small", "MAX(s) OVER (PARTITION BY g)"),
    ("win_min_int", "MIN(i) OVER (PARTITION BY g)"),
    ("win_max_big", "MAX(b) OVER (PARTITION BY g)"),
]

_AGGREGATES = [
    ("sum_mul", "SUM(i * s)"),
    ("sum_case", "SUM(CASE WHEN i > 0 THEN 1 ELSE 0 END)"),
    ("min_dec", "MIN(d)"),
    ("max_varchar", "MAX(v)"),
    ("bit_and_int", "BIT_AND(i)"),
    ("bit_or_small", "BIT_OR(s)"),
    ("bit_xor_big", "BIT_XOR(b)"),
    ("avg_int", "AVG(i)"),
    ("avg_distinct_int", "AVG(DISTINCT i)"),
    ("coalesce_sum", "COALESCE(SUM(i), 0)"),
    ("scaled_sum", "1.0 * SUM(i)"),
    ("count_plus", "COUNT(*) + 1"),
    ("sum_dec_expr", "SUM(d * 2)"),
]


# Grouped aggregate views whose MySQL/MariaDB column nullability is compared
# despite the general MYSQL_UNMODELLED_METADATA exclusion (expression group
# keys such as a CASE that is never NULL are part of the open gap).
_NULLABILITY_CHECKED = {
    "sum_mul", "sum_case", "min_dec", "max_varchar", "bit_and_int", "bit_or_small", "bit_xor_big",
    "avg_int", "avg_distinct_int", "count_plus", "sum_dec_expr",
}


def _views(engine: Dialect, t: str) -> List[Tuple[str, str]]:
    views = [(name, f"SELECT id, {expr} AS r FROM {t}") for name, expr in _PROJECTIONS]
    views += [(name, f"SELECT g, {expr} AS r FROM {t} GROUP BY g") for name, expr in _AGGREGATES]
    views += [
        # Grouped through a temporary table (MySQL sends INT, not BIGINT).
        ("grouped_case_key", f"SELECT CASE WHEN i IS NULL THEN 0 ELSE 1 END AS k, COUNT(*) AS c FROM {t} "
                             f"GROUP BY CASE WHEN i IS NULL THEN 0 ELSE 1 END"),
        # Aggregates read through a CTE / derived UNION ALL.
        ("cte_max_int", f"WITH a AS (SELECT g, i FROM {t} WHERE id > 0) SELECT g, MAX(i) AS r FROM a GROUP BY g"),
        ("cte_coalesce_sum", f"WITH a AS (SELECT g, i FROM {t}) SELECT g, COALESCE(SUM(i), 0) AS r FROM a GROUP BY g"),
        # Not decomposable (LEFT JOIN): the compound expression is stored.
        ("leftjoin_coalesce_sum", f"WITH a AS (SELECT g, i FROM {t}) SELECT d.id, COALESCE(SUM(a.i), 0) AS r "
                                  f"FROM {t} d LEFT JOIN a ON a.g = d.id GROUP BY d.id"),
        ("recursive_cte_depth", f"WITH RECURSIVE tr(id, depth) AS (SELECT id, 0 FROM {t} WHERE g = 1 "
                                f"UNION ALL SELECT x.id, tr.depth + 1 FROM {t} x JOIN tr ON x.g = tr.id + 1 "
                                f"WHERE tr.depth < 3) SELECT id, depth FROM tr"),
        # MIN/MAX of a recursive CTE's integer column (a bare column, not an
        # expression: MariaDB keeps INT; MySQL's derived-table rule gives BIGINT).
        ("recursive_cte_max_depth", f"WITH RECURSIVE tr(id, depth) AS (SELECT id, 0 FROM {t} WHERE g = 1 "
                                    f"UNION ALL SELECT x.id, tr.depth + 1 FROM {t} x JOIN tr ON x.g = tr.id + 1 "
                                    f"WHERE tr.depth < 3) SELECT id, MAX(depth) AS r FROM tr GROUP BY id"),
        ("union_sum", f"SELECT g, SUM(v) AS r FROM (SELECT g, i AS v FROM {t} UNION ALL SELECT g, s AS v FROM {t}) AS u GROUP BY g"),
    ]
    views += [
        # String CASE/COALESCE resolution order (PostgreSQL: CASE resolves its
        # ELSE first; MySQL/MariaDB: common VARCHAR).
        ("case_varchar_char", f"SELECT id, CASE WHEN g = 1 THEN v ELSE c END AS r FROM {t}"),
        ("case_char_varchar", f"SELECT id, CASE WHEN g = 1 THEN c ELSE v END AS r FROM {t}"),
        ("coalesce_char_varchar", f"SELECT id, COALESCE(c, v) AS r FROM {t}"),
    ]
    views += [
        # Window MIN/MAX over CHAR (MySQL returns VARCHAR, PostgreSQL bpchar).
        ("win_max_char", f"SELECT id, MAX(c) OVER (PARTITION BY g) AS r FROM {t}"),
        # MIN/MAX over a recursive CTE's SMALLINT column (MySQL keeps the type;
        # a non-recursive CTE sends BIGINT, see cte_max_int).
        ("recursive_cte_min_s", f"WITH RECURSIVE tr(id, s, depth) AS (SELECT id, s, 0 FROM {t} WHERE g = 1 "
                                f"UNION ALL SELECT x.id, x.s, tr.depth + 1 FROM {t} x JOIN tr ON x.g = tr.id + 1 "
                                f"WHERE tr.depth < 3) SELECT depth, MIN(s) AS r FROM tr GROUP BY depth"),
    ]
    if engine == Dialect.MYSQL:
        views.append(("win_max_enum", f"SELECT id, MAX(e) OVER () AS r FROM {t}"))
    if engine == Dialect.POSTGRES:
        views.append(("min_char", f"SELECT g, MIN(c) AS r FROM {t} GROUP BY g"))
        views.append(("coalesce_char", f"SELECT id, COALESCE(c, 'q') AS r FROM {t}"))
    return views


@engine_independent
class PostgresPlannedResultTypeTests(unittest.TestCase):
    """Offline: planned PostgreSQL storage types follow the native rules."""

    SCHEMA = _TABLE.format(t="t", dp=" PRECISION") + ";"

    def _col_type(self, select: str) -> str:
        plan = generate_materialized_view(self.SCHEMA, f"CREATE VIEW v AS {select};", dialect="postgres:18")
        for line in plan.backing_table_ddl.splitlines():
            parts = line.strip().rstrip(",").split(" ", 1)
            if parts[0] == "r":
                return parts[1]
        raise AssertionError(plan.backing_table_ddl)

    def test_native_postgres_types(self) -> None:
        expected = {
            "SELECT id, i * 2 + s AS r FROM t": "INTEGER",
            "SELECT id, s + s AS r FROM t": "SMALLINT",
            "SELECT id, i % 3 AS r FROM t": "INTEGER",
            "SELECT id, b + 1 AS r FROM t": "BIGINT",
            "SELECT id, COALESCE(v, 'none') AS r FROM t": "VARCHAR",
            "SELECT id, COALESCE(c, 'q') AS r FROM t": "BPCHAR",
            "SELECT id, UPPER(v) AS r FROM t": "TEXT",
            "SELECT id, CASE WHEN g = 1 THEN v ELSE c END AS r FROM t": "BPCHAR",
            "SELECT id, CASE WHEN g = 1 THEN c ELSE v END AS r FROM t": "VARCHAR",
            "SELECT id, CASE WHEN g = 1 THEN v ELSE 'z' END AS r FROM t": "VARCHAR",
            "SELECT id, COALESCE(c, v) AS r FROM t": "BPCHAR",
            "SELECT id, SUM(i) OVER (PARTITION BY g) AS r FROM t": "BIGINT",
            "SELECT id, MIN(d) OVER (PARTITION BY g) AS r FROM t": "NUMERIC",
            "SELECT g, SUM(i * s) AS r FROM t GROUP BY g": "BIGINT",
            "SELECT g, SUM(CASE WHEN i > 0 THEN 1 ELSE 0 END) AS r FROM t GROUP BY g": "BIGINT",
            "SELECT g, MIN(d) AS r FROM t GROUP BY g": "NUMERIC",
            "SELECT g, MAX(v) AS r FROM t GROUP BY g": "TEXT",
            "SELECT g, MIN(c) AS r FROM t GROUP BY g": "BPCHAR",
            "SELECT g, BIT_AND(i) AS r FROM t GROUP BY g": "INTEGER",
            "SELECT g, BIT_OR(s) AS r FROM t GROUP BY g": "SMALLINT",
            "SELECT g, BIT_XOR(b) AS r FROM t GROUP BY g": "BIGINT",
        }
        for select, col_type in expected.items():
            with self.subTest(select=select):
                self.assertEqual(self._col_type(select), col_type)

    def test_compound_aggregate_expressions_are_typed(self) -> None:
        plan = generate_materialized_view(
            self.SCHEMA,
            "CREATE VIEW v AS WITH c AS (SELECT g, i FROM t) SELECT g, COALESCE(SUM(i), 0) AS r "
            "FROM c GROUP BY g ORDER BY g LIMIT 5;",
            dialect="postgres:18",
        )
        self.assertIn("r BIGINT", plan.backing_table_ddl)

    def test_recursive_cte_literal_column_is_integer(self) -> None:
        plan = generate_materialized_view(
            self.SCHEMA,
            "CREATE VIEW v AS WITH RECURSIVE tr(id, depth) AS (SELECT id, 0 FROM t WHERE g = 1 "
            "UNION ALL SELECT t.id, tr.depth + 1 FROM t JOIN tr ON t.g = tr.id WHERE tr.depth < 3) "
            "SELECT id, depth FROM tr;",
            dialect="postgres:18",
        )
        self.assertIn("depth INTEGER", plan.backing_table_ddl)

    def test_sum_integer_expression_types_pg_and_mysql(self) -> None:
        import re

        pg_schema = (
            "CREATE TABLE ik (id INT PRIMARY KEY, g INT, i INT4, s INT2, b INT8, "
            "d NUMERIC(12, 3), f4 FLOAT4, f8 DOUBLE PRECISION);"
        )
        pg_cases = {
            "SELECT g, SUM(i % 3) AS r FROM ik GROUP BY g": "BIGINT",
            "SELECT g, SUM(MOD(i, 3)) AS r FROM ik GROUP BY g": "BIGINT",
            "SELECT g, SUM(s + s) AS r FROM ik GROUP BY g": "BIGINT",
            "SELECT g, SUM(-i) AS r FROM ik GROUP BY g": "BIGINT",
            "SELECT g, SUM(i / 2) AS r FROM ik GROUP BY g": "BIGINT",
            "SELECT g, SUM(b) AS r FROM ik GROUP BY g": "NUMERIC",
            "SELECT g, SUM(b + 1) AS r FROM ik GROUP BY g": "NUMERIC",
            "SELECT g, SUM(i % b) AS r FROM ik GROUP BY g": "NUMERIC",
            "SELECT g, SUM(CASE WHEN i > 0 THEN i ELSE NULL END) AS r FROM ik GROUP BY g": "BIGINT",
            "SELECT g, SUM(COALESCE(NULL, i)) AS r FROM ik GROUP BY g": "BIGINT",
            "SELECT g, SUM(NULLIF(i, 0)) AS r FROM ik GROUP BY g": "BIGINT",
            "SELECT g, SUM(NULLIF(i, b)) AS r FROM ik GROUP BY g": "BIGINT",
            "SELECT g, SUM(NULLIF(NULL, i)) AS r FROM ik GROUP BY g": "BIGINT",
            "SELECT g, SUM(GREATEST(i, 0)) AS r FROM ik GROUP BY g": "BIGINT",
            "SELECT g, SUM(LEAST(b, 10)) AS r FROM ik GROUP BY g": "NUMERIC",
            "SELECT g, SUM(ABS(i)) AS r FROM ik GROUP BY g": "BIGINT",
            "SELECT g, SUM(FLOOR(d)) AS r FROM ik GROUP BY g": "NUMERIC",
            "SELECT g, SUM(ROUND(d, 1)) AS r FROM ik GROUP BY g": "NUMERIC",
        }
        for select, expected_type in pg_cases.items():
            with self.subTest(dialect="postgres", select=select):
                plan = generate_materialized_view(pg_schema, f"CREATE VIEW v AS {select};", dialect="postgres:18")
                m = re.search(r'"?r"?\s+([A-Z][A-Z0-9_ ()]*?)(?:\s+NOT\s+NULL)?\s*(?:,|\))', plan.backing_table_ddl)
                assert m is not None, plan.backing_table_ddl
                self.assertEqual(m.group(1).strip(), expected_type)

        # Bare FLOAT4, f4 + f4, and NULLIF(f4, f8) keep REAL under opt-in;
        # NULLIF(i, f4), NULLIF(i, f8), and FLOOR/CEIL/ROUND/TRUNC/SIGN(int) are DOUBLE PRECISION: refused by default, full refresh under the refresh opt-in.
        for opt_select, opt_type in (
            ("SELECT g, SUM(f4) AS r FROM ik GROUP BY g", "REAL"),
            ("SELECT g, SUM(f4 + f4) AS r FROM ik GROUP BY g", "REAL"),
            ("SELECT g, SUM(NULLIF(f4, f8)) AS r FROM ik GROUP BY g", "REAL"),
            ("SELECT g, SUM(NULLIF(i, f4)) AS r FROM ik GROUP BY g", "DOUBLE PRECISION"),
            ("SELECT g, SUM(FLOOR(i)) AS r FROM ik GROUP BY g", "DOUBLE PRECISION"),
        ):
            with self.subTest(dialect="postgres_float", select=opt_select):
                _assert_float_refused_or_refreshed(self, pg_schema, opt_select, "postgres:18")
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", EngineLimitationWarning)
                    plan_fl = generate_materialized_view(
                        pg_schema,
                        f"CREATE VIEW v AS {opt_select};",
                        dialect="postgres:18",
                        accept_limitations=FLOAT_OPT_IN,
                    )
                self.assertIn(f"r {opt_type}", plan_fl.backing_table_ddl)
        for pg_refused in (
            "SELECT g, SUM(NULLIF(i, f8)) AS r FROM ik GROUP BY g",
            "SELECT g, SUM(CEIL(i)) AS r FROM ik GROUP BY g",
            "SELECT g, SUM(ROUND(i)) AS r FROM ik GROUP BY g",
            "SELECT g, SUM(TRUNC(i)) AS r FROM ik GROUP BY g",
            "SELECT g, SUM(SIGN(i)) AS r FROM ik GROUP BY g",
        ):
            with self.subTest(dialect="postgres_refused", select=pg_refused):
                _assert_float_refused_or_refreshed(self, pg_schema, pg_refused, "postgres:18")

        mysql_schema = (
            "CREATE TABLE ik (id INT PRIMARY KEY, g INT, i INT, s SMALLINT, b BIGINT, "
            "ti TINYINT, mi MEDIUMINT, u INT UNSIGNED, d DECIMAL(12, 3), f DOUBLE, du DOUBLE UNSIGNED);"
        )
        mysql_exact = {
            "SELECT g, SUM(i % 3) AS r FROM ik GROUP BY g": "DECIMAL(65, 0)",
            "SELECT g, SUM(MOD(i, 3)) AS r FROM ik GROUP BY g": "DECIMAL(65, 0)",
            "SELECT g, SUM(i DIV 2) AS r FROM ik GROUP BY g": "DECIMAL(65, 0)",
            "SELECT g, SUM(s + s) AS r FROM ik GROUP BY g": "DECIMAL(65, 0)",
            "SELECT g, SUM(-i) AS r FROM ik GROUP BY g": "DECIMAL(65, 0)",
            "SELECT g, SUM(u % 7) AS r FROM ik GROUP BY g": "DECIMAL(65, 0)",
            "SELECT g, SUM(CASE WHEN i > 0 THEN i ELSE NULL END) AS r FROM ik GROUP BY g": "DECIMAL(65, 0)",
            "SELECT g, SUM(COALESCE(NULL, i)) AS r FROM ik GROUP BY g": "DECIMAL(65, 0)",
            "SELECT g, SUM(NULLIF(i, 0)) AS r FROM ik GROUP BY g": "DECIMAL(65, 0)",
            "SELECT g, SUM(GREATEST(i, 0)) AS r FROM ik GROUP BY g": "DECIMAL(65, 0)",
            "SELECT g, SUM(IF(i > 0, i, 0)) AS r FROM ik GROUP BY g": "DECIMAL(65, 0)",
            "SELECT g, SUM(CAST(ABS(i) AS UNSIGNED)) AS r FROM ik GROUP BY g": "DECIMAL(65, 0)",
            "SELECT g, SUM(FLOOR(d)) AS r FROM ik GROUP BY g": "DECIMAL(65, 0)",
            "SELECT g, SUM(ROUND(d, 1)) AS r FROM ik GROUP BY g": "DECIMAL(65, 1)",
            "SELECT g, SUM(TRUNCATE(d, 1)) AS r FROM ik GROUP BY g": "DECIMAL(65, 1)",
        }
        for select, expected_type in mysql_exact.items():
            with self.subTest(dialect="mysql", select=select):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", EngineLimitationWarning)
                    plan = generate_materialized_view(
                        mysql_schema,
                        f"CREATE VIEW v AS {select};",
                        dialect="mysql:8.4",
                        ignore_limitations=True,
                    )
                self.assertIn(expected_type, plan.backing_table_ddl)

        # MySQL exact AVG(u) (INT UNSIGNED): unindexed AVG is derived in the reader
        # view with exact scale 0+4=4, while an indexed AVG keeps its DECIMAL(14, 4)
        # backing column.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", EngineLimitationWarning)
            avg_unindexed = generate_materialized_view(
                mysql_schema,
                "CREATE VIEW v AS SELECT g, AVG(u) AS r FROM ik GROUP BY g;",
                dialect="mysql:8.4",
                ignore_limitations=True,
            )
            avg_indexed = generate_materialized_view(
                mysql_schema,
                "CREATE VIEW v AS SELECT g, AVG(u) AS r FROM ik GROUP BY g;",
                dialect="mysql:8.4",
                indexes=["CREATE INDEX idx_v_r ON v (r);"],
                ignore_limitations=True,
            )
        self.assertIn("DECIMAL(65, 0)", avg_unindexed.reader_view_ddl)
        self.assertIn(") AS r", avg_unindexed.reader_view_ddl)
        self.assertIn("DECIMAL(14, 4)", avg_indexed.backing_table_ddl)

        # Float branch inside CASE/IF and DOUBLE UNSIGNED must be classified as approximate (never misclassified as exact): refused by default, full refresh under the refresh opt-in.
        for approx_select in (
            "SELECT g, SUM(CASE WHEN i > 0 THEN f ELSE NULL END) AS r FROM ik GROUP BY g",
            "SELECT g, SUM(IF(i > 0, f, 0)) AS r FROM ik GROUP BY g",
            "SELECT g, SUM(du) AS r FROM ik GROUP BY g",
            "SELECT g, SUM(du + 1) AS r FROM ik GROUP BY g",
            "SELECT g, AVG(du) AS r FROM ik GROUP BY g",
        ):
            with self.subTest(dialect="mysql_refused", select=approx_select):
                _assert_float_refused_or_refreshed(
                    self, mysql_schema, approx_select, "mysql:8.4", ignore_limitations=True
                )


@engine_independent
class MySQLPlannedResultTypeTests(unittest.TestCase):
    """Offline guards for MySQL's GROUP BY expression result metadata."""

    SCHEMA = (
        "CREATE TABLE ik (id INT PRIMARY KEY, i INT, s SMALLINT, b BIGINT, "
        "ti TINYINT, mi MEDIUMINT, u INT UNSIGNED, su SMALLINT UNSIGNED, "
        "tu TINYINT UNSIGNED, mu MEDIUMINT UNSIGNED, bu BIGINT UNSIGNED, "
        "sz SMALLINT UNSIGNED ZEROFILL, bl BOOL);"
    )

    def _key_type(self, dialect: str, select_tail: str, expr: str) -> str:
        import re

        plan = generate_materialized_view(
            self.SCHEMA,
            f"CREATE VIEW v AS SELECT {expr} AS k, COUNT(*) AS c FROM ik {select_tail};",
            dialect=dialect,
            ignore_limitations=True,
        )
        match = re.search(
            r'(?im)^\s*[\x60"]?k[\x60"]?\s+([A-Z]+(?:\(\d+(?:,\s*\d+)?\))?(?:\s+UNSIGNED)?)',
            plan.backing_table_ddl,
        )
        self.assertIsNotNone(match, plan.backing_table_ddl)
        assert match is not None
        return match.group(1)

    def test_grouped_integer_arithmetic_follows_the_length_rule(self) -> None:
        import re

        # Exact MySQL 8.4/9.7 GROUP BY key length/signedness/conditional/NULL
        # rules (verified natively against MySQL 8.4/9.7 in
        # test_mysql_group_key_integer_type_matches_the_length_model).
        cases = {
            "s % 2": "INT",
            "ti % 2": "INT",
            "mi % 2": "INT",
            "s + s": "INT",
            "s - s": "INT",
            "s * 2": "INT",
            "su + su": "INT UNSIGNED",
            "su + s": "INT UNSIGNED",
            "mi + tu": "INT UNSIGNED",
            "s - su": "INT UNSIGNED",
            "sz + sz": "INT UNSIGNED",
            "-s": "INT",
            "-mi": "INT",
            "-i": "BIGINT",
            "(s + s) % 3": "INT",
            "(su + su) % 3": "INT UNSIGNED",
            "(mu + mu) % 3": "BIGINT UNSIGNED",
            "(u + u) % 3": "BIGINT UNSIGNED",
            "s DIV 2": "INT",
            "s DIV su": "INT UNSIGNED",
            "bu DIV 1": "BIGINT UNSIGNED",
            "s DIV NULL": "INT",
            "bu DIV NULL": "BIGINT UNSIGNED",
            "s + 123456": "INT",
            "i % 3": "BIGINT",
            "s * s": "BIGINT",
            "mi + mi": "BIGINT",
            "i + 1": "BIGINT",
            "b % 2": "BIGINT",
            "s + NULL": "DOUBLE",
            "ti * NULL": "DOUBLE",
            "s % NULL": "DOUBLE",
            "ABS(s)": "INT",
            "ABS(su)": "INT UNSIGNED",
            "ABS(mi)": "INT",
            "ABS(i)": "BIGINT",
            "ABS(bu)": "BIGINT UNSIGNED",
            "ABS(100)": "BIGINT",
            "COALESCE(s, 0)": "INT",
            "COALESCE(su, 0)": "INT",
            "COALESCE(i, 0)": "BIGINT",
            "COALESCE(s, su)": "INT",
            "COALESCE(bu, 0)": "DECIMAL(20, 0)",
            "COALESCE(s, 123456789)": "BIGINT",
            "COALESCE(su, 123456789)": "BIGINT",
            "COALESCE(ti, 100000000)": "BIGINT",
            "COALESCE(s, 99999999)": "INT",
            "COALESCE(s, 99999999) + 1": "BIGINT",
            "COALESCE(ti, 123456) * 100": "BIGINT",
            "COALESCE(s, ABS(su))": "DECIMAL(5, 0)",
            "COALESCE(i, su + 1)": "DECIMAL(10, 0)",
            "COALESCE(b, su + 1)": "DECIMAL(19, 0)",
            "COALESCE(bu, 0) % 7": "DECIMAL(20, 0)",
            "-COALESCE(bu, 0)": "DECIMAL(20, 0)",
            "ABS(COALESCE(bu, 0))": "DECIMAL(20, 0)",
            "COALESCE(CAST(s AS UNSIGNED), 0)": "DECIMAL(21, 0)",
            "COALESCE(CAST(s AS SIGNED), bu)": "DECIMAL(20, 0)",
            "CAST(s AS UNSIGNED) DIV 1": "BIGINT UNSIGNED",
            "CAST(s AS UNSIGNED) + 1": "BIGINT UNSIGNED",
            "CAST(s AS UNSIGNED) + NULL": "DOUBLE",
            "-(-s)": "INT",
            "-(-mi)": "INT",
            "-(-i)": "BIGINT",
            "s + -(-1)": "DECIMAL(6, 0)",
            "s + -9223372036854775809": "DECIMAL(20, 0)",
            "s + -9223372036854775808": "BIGINT",
            "s + (-NULL)": "DOUBLE",
            "s + ABS(NULL)": "DOUBLE",
            "NULL DIV s": "INT",
            "NULL DIV su": "INT UNSIGNED",
            "s DIV 1.5": "INT",
            "su DIV 1.5": "INT UNSIGNED",
            "bl + bl": "INT",
            "COALESCE(bl, 0)": "INT",
            "COALESCE(7, (7 - 100))": "BIGINT",
            "(123456 * COALESCE((mu + 100), (i + ti)))": "DECIMAL(17, 0)",
            "IFNULL(s, 0)": "INT",
            "IF(s > 0, s, 0)": "INT",
            "CASE WHEN s > 0 THEN s ELSE 0 END": "INT",
            "GREATEST(ti, s)": "INT",
            "LEAST(s, su)": "INT",
        }
        for dialect in ("mysql:8.4", "mysql:9.7"):
            for expr, expected_type in cases.items():
                with self.subTest(dialect=dialect, expr=expr):
                    self.assertEqual(self._key_type(dialect, f"GROUP BY {expr}", expr), expected_type)

        # Plain projections keep BIGINT [UNSIGNED] on MySQL, DOUBLE for NULL arithmetic,
        # DECIMAL(p, 0) for signed+unsigned64 conditionals, and narrow column types for
        # column-only conditionals (never VARCHAR(255) or signed BIGINT overflow).
        for dialect in ("mysql:8.4", "mysql:9.7"):
            for expr, expected_type in (
                ("bu DIV 1", "BIGINT UNSIGNED"),
                ("ABS(bu)", "BIGINT UNSIGNED"),
                ("s + NULL", "DOUBLE"),
                ("s + su", "BIGINT UNSIGNED"),
                ("COALESCE(bu, 0)", "DECIMAL(20, 0)"),
                ("COALESCE(0, bu)", "DECIMAL(20, 0)"),
                ("COALESCE(b, bu)", "DECIMAL(20, 0)"),
                ("COALESCE(s, bu)", "DECIMAL(20, 0)"),
                ("LEAST(s, su)", "MEDIUMINT"),
                ("CAST(s AS UNSIGNED) DIV 1", "BIGINT UNSIGNED"),
                ("COALESCE(CAST(s AS UNSIGNED), 0)", "DECIMAL(21, 0)"),
            ):
                with self.subTest(dialect=dialect, plain_expr=expr):
                    plan = generate_materialized_view(
                        self.SCHEMA,
                        f"CREATE VIEW v AS SELECT id, {expr} AS k FROM ik;",
                        dialect=dialect,
                        ignore_limitations=True,
                    )
                    m = re.search(
                        r'(?im)^\s*[\x60"]?k[\x60"]?\s+([A-Z]+(?:\(\d+(?:,\s*\d+)?\))?(?:\s+UNSIGNED)?)',
                        plan.backing_table_ddl,
                    )
                    self.assertIsNotNone(m, plan.backing_table_ddl)
                    assert m is not None
                    self.assertEqual(m.group(1), expected_type)

            # SELECT DISTINCT uses the same temp-table typing as GROUP BY.
            for expr, expected_type in (
                ("s + s", "INT"),
                ("COALESCE(bu, 0)", "DECIMAL(20, 0)"),
            ):
                with self.subTest(dialect=dialect, distinct_expr=expr):
                    plan = generate_materialized_view(
                        self.SCHEMA,
                        f"CREATE VIEW v AS SELECT DISTINCT {expr} AS k FROM ik;",
                        dialect=dialect,
                        ignore_limitations=True,
                    )
                    m = re.search(
                        r'(?im)^\s*[\x60"]?k[\x60"]?\s+([A-Z]+(?:\(\d+(?:,\s*\d+)?\))?(?:\s+UNSIGNED)?)',
                        plan.backing_table_ddl,
                    )
                    self.assertIsNotNone(m, plan.backing_table_ddl)
                    assert m is not None
                    self.assertEqual(m.group(1), expected_type)

            # Qualifier/paren normalization in GROUP BY matching and CTE column shadowing.
            with self.subTest(dialect=dialect, case="qualified_select_unqualified_groupby"):
                plan = generate_materialized_view(
                    self.SCHEMA,
                    "CREATE VIEW v AS SELECT ik.s + ik.s AS k, COUNT(*) AS c FROM ik GROUP BY s + s;",
                    dialect=dialect,
                    ignore_limitations=True,
                )
                self.assertRegex(plan.backing_table_ddl, r'(?im)^\s*[\x60"]?k[\x60"]?\s+INT\b')
            with self.subTest(dialect=dialect, case="cte_shadows_narrow_base_col"):
                plan = generate_materialized_view(
                    self.SCHEMA,
                    "CREATE VIEW v AS WITH c AS (SELECT id, b AS s FROM ik) "
                    "SELECT c.s + 1 AS k, COUNT(*) AS cnt FROM c JOIN ik g ON g.id = c.id GROUP BY c.s + 1;",
                    dialect=dialect,
                    ignore_limitations=True,
                )
                self.assertRegex(plan.backing_table_ddl, r'(?im)^\s*[\x60"]?k[\x60"]?\s+BIGINT\b')
            with self.subTest(dialect=dialect, case="base_table_qualified_not_shadowed_by_cte"):
                plan = generate_materialized_view(
                    self.SCHEMA,
                    "CREATE VIEW v AS WITH c AS (SELECT id, b AS bu FROM ik) "
                    "SELECT t.bu DIV 1 AS kb, c.bu DIV 1 AS kc, COUNT(*) AS cnt "
                    "FROM ik t JOIN c ON c.id = t.id GROUP BY t.bu DIV 1, c.bu DIV 1;",
                    dialect=dialect,
                    ignore_limitations=True,
                )
                self.assertRegex(plan.backing_table_ddl, r'(?im)^\s*[\x60"]?kb[\x60"]?\s+BIGINT UNSIGNED\b')
                self.assertRegex(plan.backing_table_ddl, r'(?im)^\s*[\x60"]?kc[\x60"]?\s+BIGINT(?!\s+UNSIGNED)\b')
            # Decimal-literal DIV fractional scale widens MySQL result length.
            for div_expr, exp_div_type in (
                ("s DIV 1.000", "INT"),
                ("s DIV 1.0000", "BIGINT"),
                ("su DIV 1.0000", "INT UNSIGNED"),
                ("su DIV 1.00000", "BIGINT UNSIGNED"),
            ):
                with self.subTest(dialect=dialect, div_expr=div_expr):
                    self.assertEqual(self._key_type(dialect, f"GROUP BY {div_expr}", div_expr), exp_div_type)

        for expr, expected_type in (
            ("mi + tu", "INT UNSIGNED"),
            ("(mu + mu) % 3", "INT UNSIGNED"),
            ("-mi", "BIGINT"),
            ("-(-i)", "BIGINT"),
            ("s + -(-1)", "INT"),
            ("bu DIV 1", "BIGINT UNSIGNED"),
            ("CAST(s AS UNSIGNED) DIV 1", "BIGINT UNSIGNED"),
            ("COALESCE(CAST(s AS UNSIGNED), 0)", "DECIMAL(20, 0)"),
            ("s + NULL", "DOUBLE"),
            ("ABS(s)", "INT"),
            ("ABS(bu)", "BIGINT UNSIGNED"),
            ("COALESCE(bu, 0)", "DECIMAL(20, 0)"),
            ("-COALESCE(bu, 0)", "DECIMAL(21, 0)"),
            ("bl + bl", "INT"),
        ):
            with self.subTest(dialect="mariadb:11.8", expr=expr):
                self.assertEqual(self._key_type("mariadb:11.8", f"GROUP BY {expr}", expr), expected_type)

    def test_mysql_generated_index_key_diagnostic_offline(self) -> None:
        """MySQL registration must emit MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT
        when a source table has an index on a generated column whose expression
        matches a grouped integer key narrowed to INT, and stay silent otherwise."""
        import warnings
        from matview.diagnostics import (
            MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT,
            MatviewDiagnosticWarning,
        )

        schema = (
            "CREATE TABLE gk ("
            "id INT PRIMARY KEY, "
            "s SMALLINT NOT NULL, "
            "i INT NOT NULL, "
            "g_s_mod INT GENERATED ALWAYS AS (s % 2) STORED, "
            "g_paren INT GENERATED ALWAYS AS (((`s` + `s`) % 3)) STORED, "
            "g_neg INT GENERATED ALWAYS AS ((-(`s`))) STORED, "
            "g_unindexed INT GENERATED ALWAYS AS (s + s) STORED, "
            "g_big INT GENERATED ALWAYS AS (i % 2) STORED, "
            "KEY idx_s_mod (g_s_mod), "
            "KEY idx_paren (g_paren), "
            "KEY idx_neg (g_neg), "
            "KEY idx_big (g_big)"
            ") ENGINE=InnoDB;"
        )
        # 1. Matching indexed generated columns on MySQL 8.4 and later (9.7, 26.7, 26.10) (including
        #    MySQL-formatted inner parens / backticks and qualified keys) emit diagnostic + warning.
        for dialect in ("mysql:8.4", "mysql:9.7", "mysql:26.7", "mysql:26.10"):
            for view_sql, exp_col, exp_ix in (
                ("CREATE VIEW v_hit AS SELECT gk.s % 2 AS k, COUNT(*) AS c FROM gk GROUP BY gk.s % 2;", "g_s_mod", "idx_s_mod"),
                ("CREATE VIEW v_par AS SELECT (gk.s + gk.s) % 3 AS k, COUNT(*) AS c FROM gk GROUP BY (gk.s + gk.s) % 3;", "g_paren", "idx_paren"),
                ("CREATE VIEW v_neg AS SELECT -s AS k, COUNT(*) AS c FROM gk GROUP BY -s;", "g_neg", "idx_neg"),
                ("CREATE VIEW v_dist AS SELECT DISTINCT gk.s % 2 AS k FROM gk;", "g_s_mod", "idx_s_mod"),
            ):
                with self.subTest(dialect=dialect, exp_col=exp_col):
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always", MatviewDiagnosticWarning)
                        plan = generate_materialized_view(
                            schema, view_sql, dialect=dialect, ignore_limitations=True,
                        )
                    diags = [
                        d for d in plan.strategy_diagnostics
                        if d.code == MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT
                    ]
                    self.assertEqual(len(diags), 1, plan.strategy_diagnostics)
                    self.assertEqual(diags[0].details.get("generated_column"), exp_col)
                    self.assertEqual(diags[0].details.get("index"), exp_ix)
                    self.assertTrue(
                        any(
                            isinstance(w.message, MatviewDiagnosticWarning)
                            and w.message.diagnostic.code == MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT
                            for w in caught
                        )
                    )

        # 2. Must NOT fire for: unindexed generated column, precedence-different expression
        #    (s + s % 3 != (s + s) % 3), BIGINT key, plain projection, or MariaDB.
        silent_cases = (
            ("mysql:8.4", "CREATE VIEW v_unidx AS SELECT s + s AS k, COUNT(*) AS c FROM gk GROUP BY s + s;"),
            ("mysql:8.4", "CREATE VIEW v_prec AS SELECT s + s % 3 AS k, COUNT(*) AS c FROM gk GROUP BY s + s % 3;"),
            ("mysql:8.4", "CREATE VIEW v_big AS SELECT i % 2 AS k, COUNT(*) AS c FROM gk GROUP BY i % 2;"),
            ("mysql:8.4", "CREATE VIEW v_plain AS SELECT id, s % 2 AS k FROM gk;"),
            ("mariadb:11.8", "CREATE VIEW v_mdb AS SELECT s % 2 AS k, COUNT(*) AS c FROM gk GROUP BY s % 2;"),
            # Below 8.4 the rule is not claimed: the projection typing stays.
            ("mysql:8.0", "CREATE VIEW v_old AS SELECT gk.s % 2 AS k, COUNT(*) AS c FROM gk GROUP BY gk.s % 2;"),
        )
        for dialect, view_sql in silent_cases:
            with self.subTest(dialect=dialect, view_sql=view_sql):
                plan = generate_materialized_view(
                    schema, view_sql, dialect=dialect, ignore_limitations=True
                )
                diags = [
                    d for d in plan.strategy_diagnostics
                    if d.code == MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT
                ]
                self.assertEqual(diags, [])

        # 3. Multi-table join must not conflate t1.s % 2 with t2's generated column s % 2.
        join_schema = (
            "CREATE TABLE t1 (id INT PRIMARY KEY, s SMALLINT NOT NULL) ENGINE=InnoDB;"
            "CREATE TABLE t2 (id INT PRIMARY KEY, s SMALLINT NOT NULL, "
            "g_s_mod INT GENERATED ALWAYS AS (s % 2) STORED, KEY idx_t2 (g_s_mod)) ENGINE=InnoDB;"
        )
        plan_j = generate_materialized_view(
            join_schema,
            "CREATE VIEW v_j AS SELECT t1.s % 2 AS k, COUNT(*) AS c FROM t1 JOIN t2 ON t1.id = t2.id GROUP BY t1.s % 2;",
            dialect="mysql:8.4",
            ignore_limitations=True,
        )
        self.assertEqual(
            [d for d in plan_j.strategy_diagnostics if d.code == MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT],
            [],
        )

        # 4. FULLTEXT, prefix, and INVISIBLE inline indexes must NOT be parsed as
        #    active plain B-tree indexes (must not suppress
        #    MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX or trigger the generated-index diagnostic).
        from matview import EngineLimitationError

        for idx_def in ("FULLTEXT KEY ft_v (v)", "KEY pfx_v (v(10))", "KEY inv_v (v) INVISIBLE"):
            with self.subTest(idx_def=idx_def):
                ft_schema = (
                    f"CREATE TABLE ft_t (id INT PRIMARY KEY, v VARCHAR(100) NOT NULL, "
                    f"f DOUBLE NOT NULL, {idx_def}) ENGINE=InnoDB;"
                )
                # SUM over DOUBLE is refused by default (asserted below); opt in
                # to FLOAT_REASSOCIATION_ALLOWED only, so that the group-index
                # limitation under test is still the one raised.
                with self.assertRaises(EngineLimitationError) as ctx:
                    generate_materialized_view(
                        ft_schema,
                        "CREATE VIEW v_ft AS SELECT v, SUM(f) AS s FROM ft_t GROUP BY v;",
                        dialect="mysql:8.4",
                        accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"],
                        ignore_limitations=True,
                    )
                self.assertIn("MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX", str(ctx.exception))
                # Default (no float opt-in): refused, and ignore_limitations does not lift it.
                with self.assertRaises(DiagnosedRefusal) as ref_ctx:
                    generate_materialized_view(
                        ft_schema,
                        "CREATE VIEW v_ft AS SELECT v, SUM(f) AS s FROM ft_t GROUP BY v;",
                        dialect="mysql:8.4",
                        accept_limitations=[],
                        ignore_limitations=True,
                    )
                self.assertEqual(ref_ctx.exception.diagnostic.code, FLOAT_PLAN_DEPENDENT_REFUSED)

        # 5. String-literal case in generated-column expressions is preserved when
        #    canonicalizing, and INVISIBLE indexes on generated columns do not trigger
        #    MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT.
        lit_schema = (
            "CREATE TABLE gk_lit ("
            "id INT PRIMARY KEY, "
            "s SMALLINT NOT NULL, "
            "tag VARCHAR(8) NOT NULL, "
            "g_lit INT GENERATED ALWAYS AS (CASE WHEN tag = 'A' THEN s ELSE 0 END) STORED, "
            "g_inv INT GENERATED ALWAYS AS (s % 2) STORED, "
            "KEY idx_lit (g_lit), "
            "KEY idx_inv (g_inv) INVISIBLE"
            ") ENGINE=InnoDB;"
        )
        plan_lit_diff = generate_materialized_view(
            lit_schema,
            "CREATE VIEW v_lit_diff AS SELECT CASE WHEN tag = 'a' THEN s ELSE 0 END AS k, COUNT(*) AS c "
            "FROM gk_lit GROUP BY CASE WHEN tag = 'a' THEN s ELSE 0 END;",
            dialect="mysql:8.4",
            ignore_limitations=True,
        )
        self.assertEqual(
            [d for d in plan_lit_diff.strategy_diagnostics if d.code == MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT],
            [],
        )
        plan_inv = generate_materialized_view(
            lit_schema,
            "CREATE VIEW v_inv AS SELECT s % 2 AS k, COUNT(*) AS c FROM gk_lit GROUP BY s % 2;",
            dialect="mysql:8.4",
            ignore_limitations=True,
        )
        self.assertEqual(
            [d for d in plan_inv.strategy_diagnostics if d.code == MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT],
            [],
        )

    def test_unsigned_casts_and_div_are_never_stored_as_strings(self) -> None:
        # CAST(x AS UNSIGNED) and DIV over unsigned columns used to fall through
        # to VARCHAR(255): readers got strings instead of integers (MySQL and MariaDB).
        for dialect in ("mysql:8.4", "mysql:9.7", "mariadb:11.8"):
            for expr in ("CAST(s AS UNSIGNED)", "CAST(i AS UNSIGNED INTEGER)", "u DIV 2", "i DIV u", "s DIV 2"):
                with self.subTest(dialect=dialect, expr=expr):
                    stored = self._key_type(dialect, f"GROUP BY {expr}", expr)
                    self.assertIn(stored.split()[0], ("INT", "BIGINT"), stored)

    def test_grouped_key_matched_through_alias_and_ordinal(self) -> None:
        for dialect in ("mysql:8.4", "mysql:9.7"):
            with self.subTest(dialect=dialect, how="ordinal"):
                self.assertEqual(self._key_type(dialect, "GROUP BY 1", "s % 2"), "INT")
            with self.subTest(dialect=dialect, how="alias"):
                self.assertEqual(self._key_type(dialect, "GROUP BY k", "s % 2"), "INT")
            with self.subTest(dialect=dialect, how="not grouped"):
                plan = generate_materialized_view(
                    self.SCHEMA, "CREATE VIEW v AS SELECT id, s % 2 AS k FROM ik;",
                    dialect=dialect, ignore_limitations=True,
                )
                self.assertRegex(plan.backing_table_ddl, r'(?im)^\s*[\x60"]?k[\x60"]?\s+BIGINT\b')

    def test_temporal_precision_introspection_and_expression_types(self) -> None:
        from unittest import mock
        from sqlalchemy.dialects import mysql as sa_mysql, postgresql as sa_pg

        from matview.connectivity import _format_sa_column_type, introspect_database_schemas

        # 1. SQLAlchemy type formatting preserves fractional-seconds precision.
        self.assertEqual(_format_sa_column_type(sa_mysql.TIME(fsp=3), Dialect.MYSQL), "TIME(3)")
        self.assertEqual(_format_sa_column_type(sa_mysql.TIME(fsp=0), Dialect.MYSQL), "TIME")
        self.assertEqual(_format_sa_column_type(sa_mysql.TIME(), Dialect.MYSQL), "TIME")
        self.assertEqual(_format_sa_column_type(sa_mysql.DATETIME(fsp=6), Dialect.MYSQL), "DATETIME(6)")
        self.assertEqual(_format_sa_column_type(sa_mysql.TIMESTAMP(fsp=4), Dialect.MYSQL), "TIMESTAMP(4)")
        self.assertEqual(_format_sa_column_type(sa_pg.TIME(precision=3), Dialect.POSTGRES), "TIME(3)")
        self.assertEqual(_format_sa_column_type(sa_pg.TIMESTAMP(precision=0), Dialect.POSTGRES), "TIMESTAMP(0)")
        self.assertEqual(
            _format_sa_column_type(sa_pg.TIMESTAMP(timezone=True, precision=3), Dialect.POSTGRES),
            "TIMESTAMP(3) WITH TIME ZONE",
        )
        self.assertEqual(_format_sa_column_type(sa_pg.INTERVAL(precision=3), Dialect.POSTGRES), "INTERVAL(3)")
        self.assertEqual(
            _format_sa_column_type(sa_pg.INTERVAL(precision=3, fields="day to second"), Dialect.POSTGRES),
            "INTERVAL DAY TO SECOND(3)",
        )
        self.assertEqual(
            _format_sa_column_type(sa_pg.INTERVAL(fields="year to month"), Dialect.POSTGRES),
            "INTERVAL YEAR TO MONTH",
        )

        # 1b. PostgreSQL live-reflected SA types (TIMESTAMP(p) WITH TIME ZONE,
        #     TIME(p) WITH TIME ZONE, INTERVAL DAY TO SECOND(p)) must preserve
        #     timezone/type family in CASE/COALESCE/NULLIF/GREATEST/ARRAY and
        #     drop typmods cleanly in polymorphic aggregates (ARRAY_AGG/ANY_VALUE/MODE).
        from matview.logical_ir import ColumnDef, TableSchema

        pg_sa_schemas = {
            "t_pg": TableSchema(
                name="t_pg",
                columns={
                    "id": ColumnDef(name="id", data_type="INTEGER", not_null=True, primary_key=True),
                    "g": ColumnDef(name="g", data_type="INTEGER"),
                    "ts3": ColumnDef(name="ts3", data_type="TIMESTAMP(3)"),
                    "tstz3": ColumnDef(name="tstz3", data_type="TIMESTAMP(3) WITH TIME ZONE"),
                    "tstz4": ColumnDef(name="tstz4", data_type="TIMESTAMP(4) WITH TIME ZONE"),
                    "tm3": ColumnDef(name="tm3", data_type="TIME(3)"),
                    "tmtz3": ColumnDef(name="tmtz3", data_type="TIME(3) WITH TIME ZONE"),
                    "tmtz4": ColumnDef(name="tmtz4", data_type="TIME(4) WITH TIME ZONE"),
                    "iv3": ColumnDef(name="iv3", data_type="INTERVAL DAY TO SECOND(3)"),
                    "iv_lbl": ColumnDef(name="iv_lbl", data_type="interval_label"),
                },
                pk_columns=("id",),
            )
        }
        pg_proj = generate_materialized_view(
            pg_sa_schemas,
            "CREATE VIEW v_pg_sa AS SELECT id, "
            "CASE WHEN g = 1 THEN tstz3 ELSE tstz3 END AS c_tstz, "
            "CASE WHEN g = 1 THEN tmtz3 ELSE tmtz3 END AS c_tmtz, "
            "COALESCE(tstz3, tstz4) AS co_ts, "
            "COALESCE(tmtz3, tmtz4) AS co_tm, "
            "NULLIF(tstz3, tstz4) AS nf_tstz, "
            "GREATEST(tstz3, tstz4) AS gr_ts, "
            "ARRAY[tstz3, tstz4] AS arr_tstz, "
            "-iv3 AS neg_iv, "
            "iv3 + iv3 AS add_iv, "
            "iv3 - iv3 AS sub_iv "
            "FROM t_pg;",
            dialect="postgres:18",
        )
        self.assertIn("c_tstz TIMESTAMP WITH TIME ZONE", pg_proj.backing_table_ddl)
        self.assertIn("c_tmtz TIME WITH TIME ZONE", pg_proj.backing_table_ddl)
        self.assertIn("co_ts TIMESTAMP WITH TIME ZONE", pg_proj.backing_table_ddl)
        self.assertIn("co_tm TIME WITH TIME ZONE", pg_proj.backing_table_ddl)
        self.assertIn("nf_tstz TIMESTAMP WITH TIME ZONE", pg_proj.backing_table_ddl)
        self.assertIn("gr_ts TIMESTAMP WITH TIME ZONE", pg_proj.backing_table_ddl)
        self.assertIn("arr_tstz TIMESTAMP WITH TIME ZONE[]", pg_proj.backing_table_ddl)
        self.assertIn("neg_iv INTERVAL", pg_proj.backing_table_ddl)
        self.assertIn("add_iv INTERVAL", pg_proj.backing_table_ddl)
        self.assertIn("sub_iv INTERVAL", pg_proj.backing_table_ddl)
        # Mixing timezone-naive and timezone-aware columns relies on PostgreSQL's
        # STABLE session-TimeZone coercion and must be refused.
        for bad_mix in (
            "COALESCE(ts3, tstz3)",
            "COALESCE(tm3, tmtz3)",
            "GREATEST(ts3, tstz3)",
            "ARRAY[ts3, tstz3]",
        ):
            with self.assertRaises(UnsupportedMaterializedViewError, msg=bad_mix):
                generate_materialized_view(
                    pg_sa_schemas,
                    f"CREATE VIEW v_pg_mix AS SELECT id, {bad_mix} AS x FROM t_pg;",
                    dialect="postgres:18",
                )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", MatviewDiagnosticWarning)
            pg_poly = generate_materialized_view(
                pg_sa_schemas,
                "CREATE VIEW v_pg_poly AS SELECT g, "
                "ARRAY_AGG(tstz3 ORDER BY id) AS a_tstz, "
                "MODE() WITHIN GROUP (ORDER BY tmtz3) AS m_tmtz, "
                "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY iv3) AS p_iv, "
                "ARRAY_AGG(iv_lbl ORDER BY id) AS a_ivlbl "
                "FROM t_pg GROUP BY g;",
                dialect="postgres:18",
            )
        self.assertIn("a_tstz TIMESTAMP WITH TIME ZONE[]", pg_poly.backing_table_ddl)
        self.assertIn("m_tmtz TIME WITH TIME ZONE", pg_poly.backing_table_ddl)
        self.assertIn("p_iv INTERVAL", pg_poly.backing_table_ddl)
        self.assertIn("a_ivlbl interval_label[]", pg_poly.backing_table_ddl)
        self.assertNotIn("TIMESTAMP(3) WITH TIME ZONE[]", pg_poly.backing_table_ddl)
        self.assertNotIn("TIME(3) WITH TIME ZONE", pg_poly.backing_table_ddl)

        # 2. Raw DB-API MySQL/MariaDB information_schema introspection retains
        #    COLUMN_TYPE precision/widths for temporal, bit, binary, and ENUM/SET columns.
        class _StubMySQLCursor:
            def __init__(self) -> None:
                self._rows: List[Tuple[Any, ...]] = []

            def execute(self, sql: str, params: Any = None) -> None:
                low = sql.lower()
                if "referential_constraints" in low:
                    self._rows = []
                elif "information_schema.columns" in low:
                    self._rows = [
                        ("t", "id", "int", "NO", "PRI", "int(11)", None),
                        ("t", "tm3", "time", "YES", "", "time(3)", None),
                        ("t", "tm0", "time", "YES", "", "time", None),
                        ("t", "dt6", "datetime", "YES", "", "datetime(6)", None),
                        ("t", "ts4", "timestamp", "YES", "", "timestamp(4)", None),
                        ("t", "b8", "bit", "YES", "", "bit(8)", None),
                        ("t", "bin16", "binary", "YES", "", "binary(16)", None),
                        ("t", "vbin32", "varbinary", "YES", "", "varbinary(32)", None),
                        ("t", "en", "enum", "YES", "", "enum('a','B')", "utf8mb4_0900_ai_ci"),
                        ("t", "st", "set", "YES", "", "set('x','Y')", "utf8mb4_0900_ai_ci"),
                    ]
                elif "information_schema.statistics" in low:
                    self._rows = [("t", "PRIMARY", 0, "id")]
                else:
                    self._rows = []

            def fetchall(self) -> List[Tuple[Any, ...]]:
                return list(self._rows)

            def close(self) -> None:
                pass

        class _StubMySQLConn:
            def cursor(self) -> _StubMySQLCursor:
                return _StubMySQLCursor()

        with mock.patch("matview.connectivity._can_use_sqlalchemy_inspector", return_value=False):
            introspected = introspect_database_schemas(_StubMySQLConn(), dialect=Dialect.MYSQL)
        cols = introspected["t"].columns
        self.assertEqual(cols["tm3"].data_type, "TIME(3)")
        self.assertEqual(cols["tm0"].data_type, "TIME")
        self.assertEqual(cols["dt6"].data_type, "DATETIME(6)")
        self.assertEqual(cols["ts4"].data_type, "TIMESTAMP(4)")
        self.assertEqual(cols["b8"].data_type, "BIT(8)")
        self.assertEqual(cols["bin16"].data_type, "BINARY(16)")
        self.assertEqual(cols["vbin32"].data_type, "VARBINARY(32)")
        self.assertEqual(cols["en"].data_type, "ENUM('a','B')")
        self.assertEqual(cols["st"].data_type, "SET('x','Y')")

        # 3. Codegen preserves TIME(n)/DATETIME(n)/TIMESTAMP(n) across MIN/MAX,
        #    COALESCE/CASE/CAST, typed temporal literals, UNION ALL, window,
        #    arithmetic/mixed-type fallbacks, and explicit NULL/DEFAULT on TIMESTAMP.
        schema = (
            "CREATE TABLE t (id INT PRIMARY KEY, g INT, tm TIME(3), tm6 TIME(6), "
            "dt DATETIME(3), dt6 DATETIME(6), ts TIMESTAMP(4) NULL, ts_nn TIMESTAMP(3) NOT NULL, "
            "d DATE, s VARCHAR(20), s500 VARCHAR(500), txt TEXT);"
        )
        for dialect in ("mysql:8.4", "mysql:9.7", "mariadb:11.8"):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", EngineLimitationWarning)
                p_mm = generate_materialized_view(
                    schema,
                    "CREATE VIEW v AS SELECT g, MAX(tm) AS m_tm, MIN(tm) AS n_tm, "
                    "MAX(dt6) AS m_dt, MIN(ts) AS n_ts FROM t GROUP BY g;",
                    dialect=dialect,
                    ignore_limitations=True,
                )
                p_expr = generate_materialized_view(
                    schema,
                    "CREATE VIEW v AS SELECT id, COALESCE(tm, tm6) AS c_tm, "
                    "COALESCE(dt, dt6) AS c_dt, COALESCE(dt, d) AS c_dtd, "
                    "COALESCE(tm, TIME '00:00:00.123456') AS c_tlit, "
                    "COALESCE(tm, s) AS c_tms, COALESCE(s500, dt) AS c_s500dt, "
                    "COALESCE(txt, dt) AS c_txtdt, COALESCE(tm, dt6) AS c_tmdt, "
                    "COALESCE(tm, d) AS c_tmd, "
                    "CASE WHEN g = 1 THEN tm ELSE tm6 END AS k_tm, "
                    "CASE WHEN g = 1 THEN dt ELSE ts END AS k_dt, "
                    "CASE WHEN g = 1 THEN tm ELSE NULL END AS kn_tm, "
                    "CAST(tm AS TIME(5)) AS ct_tm, CAST(dt AS DATETIME(5)) AS ct_dt, "
                    "CAST(s AS CHAR(191)) AS ct_ch191, "
                    "ABS(CAST(id AS UNSIGNED)) AS abs_u, "
                    "tm + tm6 AS add_tm, ABS(tm) AS abs_tm, -tm AS neg_tm FROM t;",
                    dialect=dialect,
                    ignore_limitations=True,
                )
                p_mm_expr = generate_materialized_view(
                    schema,
                    "CREATE VIEW v AS SELECT g, MAX(COALESCE(tm, tm6)) AS m_tm, "
                    "MIN(COALESCE(dt, dt6)) AS n_dt FROM t GROUP BY g;",
                    dialect=dialect,
                    ignore_limitations=True,
                )
                p_win = generate_materialized_view(
                    schema,
                    "CREATE VIEW v AS SELECT id, MAX(tm) OVER (PARTITION BY g) AS w_tm, "
                    "MIN(dt6) OVER (PARTITION BY g) AS w_dt, MAX(ts) OVER (PARTITION BY g) AS w_ts FROM t;",
                    dialect=dialect,
                    ignore_limitations=True,
                )
                p_union = generate_materialized_view(
                    schema,
                    "CREATE VIEW v AS WITH u AS ("
                    "SELECT g, tm AS tv, ts AS tsv, tm AS mix_td, tm AS mix_ts, s500 AS mix_s500 FROM t UNION ALL "
                    "SELECT g, tm6 AS tv, ts_nn AS tsv, dt6 AS mix_td, s AS mix_ts, dt AS mix_s500 FROM t"
                    ") SELECT g, MAX(tv) AS m_tv, MIN(tsv) AS n_tsv, MAX(mix_td) AS m_td, "
                    "MAX(mix_ts) AS m_ts, MAX(mix_s500) AS m_s500 FROM u GROUP BY g;",
                    dialect=dialect,
                    ignore_limitations=True,
                )
                p_grp_ts = generate_materialized_view(
                    schema,
                    "CREATE VIEW v AS SELECT ts_nn, COUNT(*) AS c FROM t GROUP BY ts_nn;",
                    dialect=dialect,
                    ignore_limitations=True,
                )
                p_pk_ts = generate_materialized_view(
                    "CREATE TABLE tp (ts TIMESTAMP(3) PRIMARY KEY, v INT);",
                    "CREATE VIEW v AS SELECT ts, v FROM tp;",
                    dialect=dialect,
                    ignore_limitations=True,
                )
            with self.subTest(dialect=dialect):
                self.assertEqual(p_mm.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
                self.assertIn("m_tm TIME(3)", p_mm.backing_table_ddl)
                self.assertIn("n_tm TIME(3)", p_mm.backing_table_ddl)
                self.assertIn("m_dt DATETIME(6)", p_mm.backing_table_ddl)
                self.assertIn("n_ts TIMESTAMP(4) NULL DEFAULT NULL", p_mm.backing_table_ddl)
                self.assertIn("SELECT SQL_BIG_RESULT", p_mm.full_populate_sqls[0])

                self.assertIn("c_tm TIME(6)", p_expr.backing_table_ddl)
                self.assertIn("c_dt DATETIME(6)", p_expr.backing_table_ddl)
                self.assertIn("c_dtd DATETIME(3)", p_expr.backing_table_ddl)
                self.assertIn("c_tlit TIME(6)", p_expr.backing_table_ddl)
                self.assertIn("c_tms VARCHAR(255)", p_expr.backing_table_ddl)
                self.assertIn("c_s500dt VARCHAR(500)", p_expr.backing_table_ddl)
                self.assertIn("c_txtdt MEDIUMTEXT", p_expr.backing_table_ddl)
                self.assertIn("c_tmdt DATETIME(6)", p_expr.backing_table_ddl)
                self.assertIn("c_tmd DATETIME(3)", p_expr.backing_table_ddl)
                self.assertIn("k_tm TIME(6)", p_expr.backing_table_ddl)
                self.assertIn("k_dt DATETIME(4)", p_expr.backing_table_ddl)
                self.assertIn("kn_tm TIME(3)", p_expr.backing_table_ddl)
                self.assertIn("ct_tm TIME(5)", p_expr.backing_table_ddl)
                self.assertIn("ct_dt DATETIME(5)", p_expr.backing_table_ddl)
                self.assertIn("ct_ch191 VARCHAR(191)", p_expr.backing_table_ddl)
                self.assertIn("abs_u BIGINT UNSIGNED", p_expr.backing_table_ddl)
                # Arithmetic / ABS / unary negation on TIME must never stay TIME.
                self.assertNotIn("add_tm TIME", p_expr.backing_table_ddl)
                self.assertNotIn("abs_tm TIME", p_expr.backing_table_ddl)
                self.assertNotIn("neg_tm TIME", p_expr.backing_table_ddl)

                self.assertIn("m_tm TIME(6)", p_mm_expr.backing_table_ddl)
                self.assertIn("n_dt DATETIME(6)", p_mm_expr.backing_table_ddl)

                self.assertIn("w_tm TIME(3)", p_win.backing_table_ddl)
                self.assertIn("w_dt DATETIME(6)", p_win.backing_table_ddl)
                self.assertIn("w_ts TIMESTAMP(4) NULL DEFAULT NULL", p_win.backing_table_ddl)

                self.assertIn("m_tv TIME(6)", p_union.backing_table_ddl)
                self.assertIn("n_tsv TIMESTAMP(4) NULL DEFAULT NULL", p_union.backing_table_ddl)
                self.assertIn("m_td DATETIME(6)", p_union.backing_table_ddl)
                self.assertIn("m_ts VARCHAR(255)", p_union.backing_table_ddl)
                self.assertIn("m_s500 VARCHAR(500)", p_union.backing_table_ddl)
                self.assertIn("SELECT SQL_BIG_RESULT", p_union.full_populate_sqls[0])

                self.assertIn("ts_nn TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)", p_grp_ts.backing_table_ddl)
                self.assertIn("ts TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)", p_pk_ts.backing_table_ddl)
                self.assertNotIn("NULL DEFAULT NULL", p_pk_ts.backing_table_ddl)


class NativeResultTypeTests(unittest.TestCase):
    # Views registered on one base table at a time: per-statement trigger
    # memory grows quadratically with the views on a table on MySQL/MariaDB
    # (see test_native_statistical_aggregates._VIEWS_PER_TABLE).
    VIEWS_PER_TABLE = 16

    def _run(self, engine: Dialect, dsn: str, chunk: slice) -> List[str]:
        conn = _connect(engine, dsn)
        cur = conn.cursor()
        cur.execute("SELECT VERSION()")
        version = str(cur.fetchone()[0])
        is_mariadb = "mariadb" in version.lower()
        conn.commit()
        tag = uuid.uuid4().hex[:8]
        schema, t = f"rt_{tag}", f"t_{tag}"
        failures: List[str] = []
        try:
            if engine == Dialect.POSTGRES:
                cur.execute(f'CREATE SCHEMA "{schema}"')
                cur.execute(f'SET search_path TO "{schema}"')
            dp = " PRECISION" if engine == Dialect.POSTGRES else ""
            cur.execute(_TABLE.format(t=t, dp=dp) + (" ENGINE=InnoDB" if engine == Dialect.MYSQL else ""))
            cur.executemany(f"INSERT INTO {t} VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)", _SEED)
            if engine == Dialect.MYSQL:
                # ENUM (MySQL family only) for the window MIN/MAX string cases.
                cur.execute(f"ALTER TABLE {t} ADD COLUMN e ENUM('a', 'bb') NULL")
                cur.execute(f"UPDATE {t} SET e = IF(id % 2 = 1, 'a', 'bb')")
            conn.commit()
            manager = MaterializedViewManager(conn, dialect=engine)
            pairs = []
            for name, select in _views(engine, t)[chunk]:
                mv, live = f"mv_{name}_{tag}", f"live_{name}_{tag}"
                cur.execute(f"CREATE VIEW {live} AS {select}")
                conn.commit()
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    if engine == Dialect.MYSQL:
                        with self.assertRaises(EngineLimitationError):
                            manager.register_view(f"CREATE VIEW {mv} AS {select};", accept_limitations=FLOAT_OPT_IN)
                        conn.rollback()
                        manager.register_view(f"CREATE VIEW {mv} AS {select};", ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
                        codes = [str(w.message) for w in caught if issubclass(w.category, EngineLimitationWarning)]
                        self.assertEqual(len(codes), 1)
                        self.assertIn("MYSQL_NO_TRUNCATE_TRIGGER", codes[0])
                    else:
                        manager.register_view(f"CREATE VIEW {mv} AS {select};", accept_limitations=FLOAT_OPT_IN)
                conn.commit()
                pairs.append((name, mv, live))
                mv_cat = [r[1:] for r in _catalog_types(engine, cur, mv)]
                live_cat = [r[1:] for r in _catalog_types(engine, cur, live)]
                if engine == Dialect.MYSQL and name in _NULLABILITY_CHECKED:
                    # Nullability is a documented MYSQL_UNMODELLED_METADATA gap
                    # in general; for grouped aggregates (NOT NULL group key,
                    # COUNT, nullable SUM/MIN/MAX/AVG/BIT_*) the materialized
                    # columns must already agree with the live view.
                    nulls = []
                    for view in (mv, live):
                        cur.execute(
                            "SELECT COLUMN_NAME, IS_NULLABLE FROM information_schema.COLUMNS "
                            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
                            (view,),
                        )
                        nulls.append([tuple(r) for r in cur.fetchall()])
                    if nulls[0] != nulls[1]:
                        failures.append(f"{version} {name}: nullability {nulls[0]} != {nulls[1]}")
                conn.commit()
                if engine == Dialect.MYSQL and not is_mariadb:
                    # MySQL reports some results as `int` in information_schema
                    # but sends them as BIGINT (LONGLONG) on the wire (CASE over
                    # integer literals, SMALLINT arithmetic, MAX of an INT read
                    # through a CTE; checked natively); no stored column type
                    # matches both. The catalog compares int and bigint as one
                    # family here; the exact wire type code (what readers get)
                    # is compared for every step below.
                    mv_cat = [tuple("bigint" if x == "int" else x for x in r) for r in mv_cat]
                    live_cat = [tuple("bigint" if x == "int" else x for x in r) for r in live_cat]
                if mv_cat != live_cat:
                    failures.append(f"{version} {name}: catalog {mv_cat} != {live_cat}")

            def check(step: str) -> None:
                for name, mv, live in pairs:
                    cur.execute(f"SELECT * FROM {mv}")
                    a = sorted((tuple(_exact(x) for x in r) for r in cur.fetchall()), key=repr)
                    da = _description(cur)
                    cur.execute(f"SELECT * FROM {live}")
                    b = sorted((tuple(_exact(x) for x in r) for r in cur.fetchall()), key=repr)
                    db = _description(cur)
                    conn.commit()
                    if a != b:
                        failures.append(f"{version} {name} {step}: rows {a} != {b}")
                    meta = _metadata_mismatches(engine, da, db)
                    if meta:
                        failures.append(f"{version} {name} {step}: {meta}")

            check("initial")
            for step, stmt in _DML:
                try:
                    cur.execute(stmt.format(t=t))
                    conn.commit()
                except Exception as exc:  # a maintenance trigger failing the DML is a defect
                    conn.rollback()
                    failures.append(f"{version} {step}: DML failed: {exc!r}")
                    continue
                check(step)
            cur.execute(f"UPDATE {t} SET i = 100, v = 'rb' WHERE id = 1")
            conn.rollback()
            check("rollback")
        finally:
            conn.rollback()
            if engine == Dialect.POSTGRES:
                cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            else:
                cur.execute(
                    "SELECT TABLE_NAME, TABLE_TYPE FROM information_schema.TABLES "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME LIKE %s",
                    (f"%{tag}%",),
                )
                objs = cur.fetchall()
                for name, kind in sorted(objs, key=lambda o: o[1] != "VIEW"):
                    cur.execute(f"DROP {'VIEW' if kind == 'VIEW' else 'TABLE'} IF EXISTS `{name}`")
            conn.commit()
            conn.close()
        return failures

    def test_mysql_group_key_integer_type_matches_the_length_model(self) -> None:
        """Generated integer arithmetic, conditional, NULL, and ZEROFILL group keys:
        the type and signedness the compiler stores must equal the wire type
        MySQL sends for the live GROUP BY query with zero mismatches and zero
        conservative fallbacks across the full modeled subset."""
        import random
        import re

        mysql_engines = [(engine, dsn) for engine, dsn in _native_engines() if engine == Dialect.MYSQL]
        if not mysql_engines:
            self.skipTest("set MYSQL_DSN for native MySQL GROUP BY result-type tests")
        cols = ["ti", "tu", "s", "su", "mi", "mu", "i", "iu", "b", "bu", "tz", "sz", "mz"]
        decl = {"ti": "TINYINT", "tu": "TINYINT UNSIGNED", "s": "SMALLINT", "su": "SMALLINT UNSIGNED",
                "mi": "MEDIUMINT", "mu": "MEDIUMINT UNSIGNED", "i": "INT", "iu": "INT UNSIGNED",
                "b": "BIGINT", "bu": "BIGINT UNSIGNED",
                "tz": "TINYINT UNSIGNED ZEROFILL", "sz": "SMALLINT UNSIGNED ZEROFILL",
                "mz": "MEDIUMINT UNSIGNED ZEROFILL"}
        rng = random.Random(20261123)

        def gen(depth: int) -> str:
            if depth == 0 or rng.random() < 0.3:
                return rng.choice(cols) if rng.random() < 0.75 else str(rng.choice([1, 2, 7, 100, 123456]))
            r = rng.random()
            if r < 0.12:
                return f"ABS({gen(depth - 1)})"
            if r < 0.24:
                return f"COALESCE({gen(depth - 1)}, {gen(depth - 1)})"
            op = rng.choice(["+", "-", "*", "%", "+", "-"])
            return f"({gen(depth - 1)} {op} {gen(depth - 1)})"

        exprs = [e for e in (gen(rng.randint(1, 3)) for _ in range(180)) if re.search(r"[a-z].*[-+*%]|[-+*%].*[a-z]|ABS\(|COALESCE\(", e)][:60]
        # Boundaries of the length, signedness, conditional, NULL, and ZEROFILL rules.
        exprs += ["s - s", "s * 2", "-s", "-mi", "-su", "-(-s)", "-(-mi)", "-5 + s", "su + su", "su + s",
                  "(s + s) % 3", "(su + su) % 3", "mi + mi", "mi + tu", "mi % 2", "mu + mu",
                  "mu - mu", "i + 1", "i % 2", "iu + 1", "b % 2", "ti * ti", "ti * mi",
                  "s DIV 2", "i DIV 2", "bu DIV 1", "b DIV bu", "s DIV NULL", "bu DIV NULL",
                  "NULL DIV s", "NULL DIV su", "s DIV 1.5", "su DIV 1.5",
                  "s DIV 1.000", "s DIV 1.0000", "su DIV 1.0000", "su DIV 1.00000",
                  "CAST(s AS UNSIGNED) DIV 1", "CAST(s AS UNSIGNED) + 1", "CAST(s AS UNSIGNED) + NULL",
                  "s + 123456", "s * 123456", "tu - tu", "ti + 99999", "s - su",
                  "(mu + mu) % 3", "(ti + ti) * (ti + ti)", "s % su", "su % s", "iu DIV 2",
                  "s DIV su", "CAST(s AS UNSIGNED)", "CAST(i AS SIGNED)",
                  "tz + tz", "sz + sz", "mz + mi", "s + NULL", "ti * NULL", "s % NULL",
                  "s + (-NULL)", "s + ABS(NULL)", "s + -(-1)", "s + -9223372036854775809",
                  "ABS(ti)", "ABS(s)", "ABS(mi)", "ABS(mu)", "ABS(i)", "ABS(bu)",
                  "COALESCE(s, 0)", "COALESCE(su, 0)", "COALESCE(i, 0)", "COALESCE(s, su)",
                  "COALESCE(s, 123456789)", "COALESCE(su, 123456789)", "COALESCE(s, 99999999) + 1",
                  "COALESCE(ti, 123456) * 100", "COALESCE(s, ABS(su))", "COALESCE(i, su + 1)",
                  "COALESCE(bu, 0)", "COALESCE(b, bu)", "COALESCE(bu, 0) % 7",
                  "-COALESCE(bu, 0)", "ABS(COALESCE(bu, 0))",
                  "COALESCE(CAST(s AS UNSIGNED), 0)", "COALESCE(CAST(s AS SIGNED), bu)",
                  "IFNULL(s, 0)", "IF(s > 0, s, 0)",
                  "CASE WHEN s > 0 THEN s ELSE 0 END", "CASE WHEN s > 0 THEN ti ELSE mi END",
                  "GREATEST(ti, s)", "GREATEST(s, su)", "LEAST(s, su)"]
        exprs = sorted(set(exprs))
        schema = "CREATE TABLE gl (" + ", ".join(f"{c} {decl[c]}" for c in cols) + ");"
        type_code_map = {3: "INT", 5: "DOUBLE", 8: "BIGINT", 246: "DECIMAL"}
        ran_mysql = False
        for engine, dsn in mysql_engines:
            conn = _connect(engine, dsn)
            cur = conn.cursor()
            try:
                cur.execute("SELECT VERSION()")
                version = str(cur.fetchone()[0])
                if "mariadb" in version.lower():
                    continue
                ran_mysql = True
                m = re.match(r"(\d+)\.(\d+)", version)
                assert m is not None
                dialect = f"mysql:{m.group(1)}.{m.group(2)}"
                table = f"gl_{uuid.uuid4().hex[:8]}"
                cur.execute(schema.replace("gl", table, 1))
                # No rows: the result metadata does not depend on them, and
                # unsigned subtraction over real values would overflow.
                conn.commit()
                wrong = []
                # Compile time grows quadratically with the number of keys of one
                # view (TODO.md), so the expressions are checked in small views:
                # 20 keys per view cost five times as much as 5.
                for start in range(0, len(exprs), 5):
                    chunk = exprs[start:start + 5]
                    keys = ", ".join(chunk)
                    cur.execute(f"SELECT {keys} FROM {table} GROUP BY {keys}")
                    fields = getattr(getattr(cur, "_result", None), "fields", None)
                    actual = []
                    for idx_d, d in enumerate(cur.description):
                        base = type_code_map.get(d[1], str(d[1]))
                        is_u = bool(fields[idx_d].flags & 32) if fields is not None else False
                        if base == "DECIMAL" and fields is not None:
                            dec_scale = int(getattr(fields[idx_d], "scale", 0) or 0)
                            # Signed DECIMAL(P, S) wire length = P + (0 if unsigned else 1) + (1 if S > 0 else 0).
                            dec_p = max(
                                1,
                                int(fields[idx_d].length)
                                - (0 if is_u else 1)
                                - (1 if dec_scale > 0 else 0),
                            )
                            actual.append(f"DECIMAL({dec_p}, {dec_scale})")
                        elif base in ("INT", "BIGINT") and is_u:
                            actual.append(f"{base} UNSIGNED")
                        else:
                            actual.append(base)
                    plan = generate_materialized_view(
                        schema.replace("gl", table, 1),
                        "CREATE VIEW v AS SELECT "
                        + ", ".join(f"{e} AS k{n}" for n, e in enumerate(chunk))
                        + f", COUNT(*) AS c FROM {table} GROUP BY {keys};",
                        dialect=dialect,
                        ignore_limitations=True,
                    )
                    ddl_types = dict(
                        re.findall(
                            r"(?m)^\s*[`\"]?(k\d+)[`\"]?\s+([A-Z]+(?:\(\d+,\s*\d+\))?(?:\s+UNSIGNED)?)",
                            plan.backing_table_ddl,
                        )
                    )
                    for n, e in enumerate(chunk):
                        stored = ddl_types[f"k{n}"]
                        if stored != actual[n]:
                            wrong.append((e, stored, actual[n]))
                self.assertEqual(wrong, [], f"{version}: group-key type/signedness mismatches")
                cur.execute(f"DROP TABLE {table}")
                conn.commit()
            finally:
                conn.close()
        if not ran_mysql:
            self.skipTest("No MySQL (non-MariaDB) DSN configured")

    def test_mysql_group_key_integer_type_is_plan_dependent_engine_behaviour(self) -> None:
        mysql_engines = [(engine, dsn) for engine, dsn in _native_engines() if engine == Dialect.MYSQL]
        if not mysql_engines:
            self.skipTest("set MYSQL_DSN for native MySQL GROUP BY result-type tests")

        tested_mysql = False
        for engine, dsn in mysql_engines:
            conn = _connect(engine, dsn)
            cur = conn.cursor()
            try:
                cur.execute("SELECT VERSION()")
                version = str(cur.fetchone()[0])
                if "mariadb" in version.lower():
                    continue
                tested_mysql = True
                table = f"gk_{uuid.uuid4().hex[:8]}"
                cur.execute(
                    f"CREATE TEMPORARY TABLE {table} ("
                    "s SMALLINT NOT NULL, ti TINYINT NOT NULL, mi MEDIUMINT NOT NULL, "
                    "g_s_mod INT GENERATED ALWAYS AS (s % 2) STORED, "
                    "g_ti_mod INT GENERATED ALWAYS AS (ti % 2) STORED, "
                    "g_mi_mod INT GENERATED ALWAYS AS (mi % 2) STORED, "
                    "g_s_add INT GENERATED ALWAYS AS (s + s) STORED, "
                    "KEY idx_s_mod (g_s_mod), KEY idx_ti_mod (g_ti_mod), "
                    "KEY idx_mi_mod (g_mi_mod), KEY idx_s_add (g_s_add)"
                    ") ENGINE=InnoDB"
                )
                rows = [
                    (n % 65536 - 32768, n % 256 - 128, n % 16777216 - 8388608)
                    for n in range(1, 41)
                ]
                cur.executemany(
                    f"INSERT INTO {table} (s, ti, mi) VALUES (%s, %s, %s)",
                    rows,
                )
                conn.commit()

                cases = (
                    ("s % 2", "g_s_mod", "idx_s_mod"),
                    ("ti % 2", "g_ti_mod", "idx_ti_mod"),
                    ("mi % 2", "g_mi_mod", "idx_mi_mod"),
                    ("s + s", "g_s_add", "idx_s_add"),
                )
                all_indexes = "idx_s_mod, idx_ti_mod, idx_mi_mod, idx_s_add"
                for expr, generated_col, index_name in cases:
                    cur.execute(f"SELECT {expr} AS k FROM {table} LIMIT 0")
                    projection_type = cur.description[0][1]
                    cur.execute(f"SELECT {generated_col} AS k FROM {table} LIMIT 0")
                    expected_group_type = cur.description[0][1]
                    self.assertNotEqual(
                        projection_type,
                        expected_group_type,
                        f"{version}: plain projection unexpectedly has the generated INT type for {expr}",
                    )

                    access_results = []
                    for hint, expected_key in (
                        (f"IGNORE INDEX ({all_indexes})", None),
                        (f"FORCE INDEX ({index_name})", index_name),
                    ):
                        query = (
                            f"SELECT {expr} AS k, COUNT(*) AS c FROM {table} "
                            f"{hint} GROUP BY {expr}"
                        )
                        # Plain EXPLAIN is the tree format on MySQL 9.7, so the
                        # tabular form is requested explicitly and its columns
                        # are selected by name.
                        cur.execute("EXPLAIN FORMAT=TRADITIONAL " + query)
                        explain_names = [str(col[0]).lower() for col in cur.description]
                        key_position = explain_names.index("key")
                        explain_rows = cur.fetchall()
                        observed_keys = {row[key_position] for row in explain_rows}
                        if expected_key is None:
                            self.assertEqual(observed_keys, {None}, f"{version}: {query}")
                        else:
                            self.assertIn(expected_key, observed_keys, f"{version}: {query}")

                        cur.execute(query)
                        description = tuple(cur.description[0][:7])
                        actual_rows = sorted(cur.fetchall(), key=repr)
                        # Engine behaviour (MySQL 8.4 and 9.7, measured natively):
                        # the wire type of the SAME live GROUP BY query depends
                        # on the access path. Without a matching generated-column
                        # index the key is INT (the type the materialized reader
                        # stores); when the optimizer serves the GROUP BY from the
                        # index on the generated column that matches the key
                        # expression, the key is reported as BIGINT. No stored
                        # type matches both; the compiler follows the plan
                        # without such an index (documented exclusion in TODO.md).
                        # Values are identical either way.
                        if index_name in observed_keys:
                            self.assertEqual(
                                description[1],
                                projection_type,
                                f"{version}: grouped {expr} under {hint} (served by {index_name})",
                            )
                        else:
                            self.assertEqual(
                                description[1],
                                expected_group_type,
                                f"{version}: grouped {expr} metadata changed under {hint}",
                            )
                        access_results.append((description, actual_rows))

                    self.assertEqual(
                        access_results[0][1],
                        access_results[1][1],
                        f"{version}: grouped {expr} values depend on the access path",
                    )
                    # The no-matching-index plan is the one the reader mirrors.
                    self.assertEqual(access_results[0][0][1], expected_group_type, f"{version}: {expr}")
            finally:
                try:
                    conn.rollback()
                except Exception:
                    pass
                conn.close()

        if not tested_mysql:
            self.skipTest("MYSQL_DSN resolves to MariaDB; this MySQL-only type rule is not applicable")

    def test_native_mysql_bigint_unsigned_div_and_generated_index_diagnostic(self) -> None:
        """Native MySQL/MariaDB verification for:
        1. `bu DIV 1` storing values > 2^63-1 as BIGINT UNSIGNED without overflow.
        2. Live schema introspection populating MySQL generated-column metadata
           and emitting MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT on MySQL
           (and staying silent on MariaDB)."""
        from matview.diagnostics import MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT

        mysql_engines = [(engine, dsn) for engine, dsn in _native_engines() if engine == Dialect.MYSQL]
        if not mysql_engines:
            self.skipTest("set MYSQL_DSN for native MySQL/MariaDB integer-expression tests")

        for engine, dsn in mysql_engines:
            conn = _connect(engine, dsn)
            cur = conn.cursor()
            suffix = uuid.uuid4().hex[:8]
            t_u = f"bu_div_{suffix}"
            v_u = f"v_bu_div_{suffix}"
            t_g = f"gix_{suffix}"
            v_g = f"v_gix_{suffix}"
            mgr = MaterializedViewManager(conn, dialect=Dialect.MYSQL)
            try:
                cur.execute("SELECT VERSION()")
                is_mariadb = "mariadb" in str(cur.fetchone()[0]).lower()
                cur.execute(
                    f"CREATE TABLE {t_u} (id INT PRIMARY KEY, bu BIGINT UNSIGNED NOT NULL, s SMALLINT) ENGINE=InnoDB"
                )
                huge = (1 << 63) + 5
                cur.executemany(
                    f"INSERT INTO {t_u} VALUES (%s, %s, %s)",
                    [(1, huge, 4), (2, huge, None), (3, (1 << 64) - 1, -2)],
                )
                conn.commit()
                plan_u = mgr.register_view(
                    f"CREATE VIEW {v_u} AS SELECT bu DIV 1 AS k, COUNT(*) AS c FROM {t_u} GROUP BY bu DIV 1;",
                    ignore_limitations=True,
                )
                self.assertIn("BIGINT UNSIGNED", plan_u.backing_table_ddl.upper())
                cur.execute(f"SELECT k, c FROM {v_u} ORDER BY k")
                mv_rows = cur.fetchall()
                cur.execute(f"SELECT bu DIV 1 AS k, COUNT(*) AS c FROM {t_u} GROUP BY bu DIV 1 ORDER BY k")
                live_rows = cur.fetchall()
                self.assertEqual(mv_rows, live_rows)
                # Live DML above 2^63 must succeed without out-of-range error.
                cur.execute(f"INSERT INTO {t_u} VALUES (4, %s, 7)", ((1 << 63) + 99,))
                conn.commit()
                cur.execute(f"SELECT k, c FROM {v_u} ORDER BY k")
                mv_rows2 = cur.fetchall()
                cur.execute(f"SELECT bu DIV 1 AS k, COUNT(*) AS c FROM {t_u} GROUP BY bu DIV 1 ORDER BY k")
                self.assertEqual(mv_rows2, cur.fetchall())

                # Live introspection + generated-column index diagnostic.
                cur.execute(
                    f"CREATE TABLE {t_g} ("
                    "id INT PRIMARY KEY, s SMALLINT NOT NULL, "
                    "g_mod INT GENERATED ALWAYS AS (s % 2) STORED, "
                    "KEY idx_g_mod (g_mod)"
                    ") ENGINE=InnoDB"
                )
                cur.execute(f"INSERT INTO {t_g} (id, s) VALUES (1, 3), (2, 4)")
                conn.commit()
                plan_g = mgr.register_view(
                    f"CREATE VIEW {v_g} AS SELECT s % 2 AS k, COUNT(*) AS c FROM {t_g} GROUP BY s % 2;",
                    ignore_limitations=True,
                )
                g_diags = [
                    d for d in plan_g.strategy_diagnostics
                    if d.code == MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT
                ]
                if is_mariadb:
                    self.assertEqual(g_diags, [])
                else:
                    self.assertEqual(len(g_diags), 1, plan_g.strategy_diagnostics)
                    self.assertEqual(g_diags[0].details.get("generated_column"), "g_mod")
                    self.assertEqual(g_diags[0].details.get("index"), "idx_g_mod")
            finally:
                for vn in (v_u, v_g):
                    try:
                        mgr.drop_view(vn)
                    except Exception:
                        conn.rollback()
                for tn in (t_u, t_g):
                    try:
                        cur.execute(f"DROP TABLE IF EXISTS {tn}")
                        conn.commit()
                    except Exception:
                        conn.rollback()
                conn.close()

    def test_native_result_types_match_live_views(self) -> None:
        engines = _native_engines()
        if not engines:
            self.skipTest("set POSTGRES_DSN and/or MYSQL_DSN for native result-type tests")
        for engine, dsn in engines:
            total, step = len(_views(engine, "t")), self.VIEWS_PER_TABLE
            for start in range(0, total, step):
                with self.subTest(engine=engine.value, views=f"{start}:{start + step}"):
                    failures = self._run(engine, dsn, slice(start, start + step))
                    self.assertEqual(failures, [], "\n".join(failures))


_INT_FAMILY = [
    "TINYINT", "TINYINT UNSIGNED", "SMALLINT", "SMALLINT UNSIGNED", "MEDIUMINT", "MEDIUMINT UNSIGNED",
    "INT", "INT UNSIGNED", "BIGINT", "BIGINT UNSIGNED", "YEAR", "BIT(8)", "BIT(16)", "BOOL", "TINYINT(1)",
]


_SUBQUERY_AGG_VIEWS = [
    "SELECT g, COUNT(*) AS n FROM {t} GROUP BY g HAVING COUNT(*) > (SELECT SUM(i) FROM {t}) - 100",
    "SELECT g, COUNT(*) AS n FROM {t} a GROUP BY g HAVING COUNT(*) > (SELECT SUM(b.i) FROM {t} b WHERE b.g = a.g)",
    "SELECT g, COUNT(*) AS n FROM {t} GROUP BY g HAVING MAX(i) < (SELECT AVG(i) FROM {t}) + 10",
]


class ScalarSubqueryAggregateFallbackTests(unittest.TestCase):
    """An aggregate inside a scalar subquery in HAVING is not decomposed.

    It used to be rewritten to the outer group's stored value: a reader with
    `(select __mv_elem_1 + 0 from t)` ("Subquery returns more than 1 row", or
    silently wrong on a one-row table); the correlated form failed with 1054.
    Now the HAVING clause is left whole and the view takes a fallback
    strategy, which must match the live view after every DML step (the
    uncorrelated subquery depends on every row of the table, not only on the
    touched groups).
    """

    @engine_independent
    def test_not_decomposed_offline(self) -> None:
        schema = _TABLE.format(t="t", dp=" PRECISION") + ";"
        for engine in ("sqlite", "postgres:18", "mysql:8.4", "mariadb:10.11"):
            for view in _SUBQUERY_AGG_VIEWS:
                with self.subTest(engine=engine, view=view):
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", EngineLimitationWarning)
                        plan = generate_materialized_view(
                            schema.replace("DOUBLE PRECISION", "DOUBLE") if not engine.startswith("postgres") else schema,
                            f"CREATE VIEW v AS {view.format(t='t')};",
                            dialect=engine,
                            ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
                        )
                    self.assertNotEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
                    self.assertNotIn("__mv_elem", plan.reader_view_ddl or "")

    def test_fallback_is_announced(self) -> None:
        schema = _TABLE.format(t="t", dp=" PRECISION") + ";"
        view = _SUBQUERY_AGG_VIEWS[0].format(t="t")
        for engine in ("sqlite", "postgres:18", "mysql:8.4", "mariadb:10.11"):
            with self.subTest(engine=engine):
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    plan = generate_materialized_view(
                        schema.replace("DOUBLE PRECISION", "DOUBLE") if not engine.startswith("postgres") else schema,
                        f"CREATE VIEW v AS {view};", dialect=engine, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
                    )
                lead = "exact result required: falling back to strategy group-scoped recompute. "
                msgs = [w.message.diagnostic.message for w in caught if issubclass(w.category, MatviewDiagnosticWarning)]
                # SQLite: SUM(i) of a non-STRICT INT column is not provably
                # INTEGER, so the FLOAT_OPT_IN view is also announced as relaxed.
                relaxed = engine == "sqlite"
                self.assertEqual(len(msgs), 2 if relaxed else 1, msgs)
                fallback = [m for m in msgs if m.startswith(lead)]
                self.assertEqual(len(fallback), 1, msgs)
                if relaxed:
                    self.assertEqual(
                        [m for m in msgs if m.startswith("relaxed result allowed: using strategy group-scoped recompute. ")],
                        [m for m in msgs if m not in fallback], msgs,
                    )
                self.assertEqual(
                    [d.code for d in plan.strategy_diagnostics],
                    ["HAVING_SUBQUERY_AGGREGATE_FALLBACK", *(["FLOAT_RELAXED_MAINTENANCE"] if relaxed else [])],
                )
                self.assertTrue(plan.strategy_diagnostics[0].message.startswith(lead))
                self.assertIn("To change it:", plan.strategy_diagnostics[0].message)
                self.assertEqual("deadlock" in fallback[0], not engine.startswith(("sqlite", "postgres")))
        # The SQLite default (no opt-in) refuses the same view, also with
        # ignore_limitations=True.
        with self.assertRaises(DiagnosedRefusal) as ctx:
            generate_materialized_view(
                schema.replace("DOUBLE PRECISION", "DOUBLE"), f"CREATE VIEW v AS {view};",
                dialect="sqlite", ignore_limitations=True,
            )
        self.assertEqual(ctx.exception.diagnostic.code, "FLOAT_PLAN_DEPENDENT_REFUSED")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            generate_materialized_view(schema, "CREATE VIEW v AS SELECT g, COUNT(*) AS n FROM t GROUP BY g HAVING COUNT(*) > 1;",
                                       dialect="postgres:18")
        self.assertFalse([w for w in caught if issubclass(w.category, MatviewDiagnosticWarning)])

    def test_projected_subquery_aggregates_stay_refused(self) -> None:
        # Their result types are not derived (a fallback stored
        # SUM(x) + (SELECT MAX(v) ..) as DOUBLE where engines return BIGINT/DECIMAL).
        schema = _TABLE.format(t="t", dp=" PRECISION") + ";"
        for engine in ("sqlite", "postgres:18", "mysql:8.4", "mariadb:10.11"):
            for view in (
                "SELECT g, SUM(i) + (SELECT MAX(b) FROM t) AS s FROM t GROUP BY g",
                "SELECT g, COALESCE(MAX(i) + (SELECT SUM(b) FROM t), -1) AS s FROM t GROUP BY g",
                "SELECT g, SUM(i + (SELECT MAX(i) FROM t)) AS s FROM t GROUP BY g",
            ):
                with self.subTest(engine=engine, view=view):
                    with self.assertRaises(UnsupportedMaterializedViewError):
                        generate_materialized_view(
                            schema.replace("DOUBLE PRECISION", "DOUBLE") if not engine.startswith("postgres") else schema,
                            f"CREATE VIEW v AS {view};", dialect=engine, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
                        )

    def test_matches_live_view_natively(self) -> None:
        engines = _native_engines()
        if not engines:
            self.skipTest("set POSTGRES_DSN and/or MYSQL_DSN")
        steps = [
            ("initial", None),
            ("insert into a group", "INSERT INTO {t} (id, g, i) VALUES (100, 1, 40)"),
            ("insert elsewhere", "INSERT INTO {t} (id, g, i) VALUES (101, 7, 1)"),
            ("update elsewhere", "UPDATE {t} SET i = i + 60 WHERE id = 101"),
            ("delete", "DELETE FROM {t} WHERE id IN (100, 101)"),
        ]
        for engine, dsn in engines:
            conn = _connect(engine, dsn)
            cur = conn.cursor()
            tag = uuid.uuid4().hex[:8]
            t = f"sq_{tag}"
            try:
                if engine == Dialect.POSTGRES:
                    cur.execute(f'CREATE SCHEMA "{t}"')
                    cur.execute(f'SET search_path TO "{t}"')
                dp = " PRECISION" if engine == Dialect.POSTGRES else ""
                cur.execute(_TABLE.format(t=t, dp=dp))
                cur.executemany(f"INSERT INTO {t} VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)", _SEED)
                conn.commit()
                manager = MaterializedViewManager(conn, dialect=engine)
                for n, view in enumerate(_SUBQUERY_AGG_VIEWS):
                    sql = view.format(t=t)
                    mv, live = f"mv{n}_{tag}", f"lv{n}_{tag}"
                    cur.execute(f"CREATE VIEW {live} AS {sql}")
                    conn.commit()
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", EngineLimitationWarning)
                        manager.register_view(f"CREATE VIEW {mv} AS {sql};", ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
                    conn.commit()
                    for step, stmt in steps:
                        if stmt:
                            cur.execute(stmt.format(t=t))
                            conn.commit()
                        with self.subTest(engine=engine.value, view=view, step=step):
                            cur.execute(f"SELECT g, n FROM {mv} ORDER BY g")
                            got = list(cur.fetchall())
                            cur.execute(f"SELECT g, n FROM {live} ORDER BY g")
                            self.assertEqual(got, list(cur.fetchall()))
                        conn.commit()
                    manager.drop_view(mv)
                    cur.execute(f"DROP VIEW {live}")
                    conn.commit()
            finally:
                conn.rollback()
                if engine == Dialect.POSTGRES:
                    cur.execute(f'DROP SCHEMA IF EXISTS "{t}" CASCADE')
                else:
                    cur.execute(f"DROP TABLE IF EXISTS {t}")
                conn.commit()
                conn.close()


_MINMAX_CONTEXT_TABLE = (
    "CREATE TABLE {t} (id INT PRIMARY KEY, g INT NOT NULL, ti TINYINT, tu TINYINT UNSIGNED, s SMALLINT, "
    "m MEDIUMINT UNSIGNED, i INT, iu INT UNSIGNED, b BIGINT, y YEAR, bt BIT(4), bo BOOL)"
)
_MINMAX_NARROW = ("ti", "tu", "s", "m", "y", "bt", "bo")
_MINMAX_CONTEXTS = {
    "grpco": "SELECT g, COALESCE(MAX({c}), 0) AS a FROM {t} GROUP BY g",
    "grpp": "SELECT g, MAX({c}) + 0 AS a FROM {t} GROUP BY g",
    "winco": "SELECT id, COALESCE(MIN({c}) OVER (PARTITION BY g), 0) AS a FROM {t}",
    "winp": "SELECT id, MAX({c}) OVER (PARTITION BY g) + 1 AS a FROM {t}",
    "dwin": "SELECT d.id, MAX(d.{c}) OVER (PARTITION BY d.g) AS a FROM (SELECT id, g, {c} FROM {t}) d",
    "plain": "SELECT g, MIN({c}) AS a, MAX({c}) AS z FROM {t} GROUP BY g",
    "having": "SELECT g, COUNT(*) AS n FROM {t} GROUP BY g HAVING MAX({c}) + 0 >= 0",
}


def _minmax_refused(mariadb: bool, col: str, ctx: str) -> bool:
    """The measured rule (see MySQLDialectMixin._mysql_untyped_minmax_uses)."""
    if ctx in ("plain", "having"):
        return False
    if mariadb:
        return ctx in ("winco", "winp") and (col in _MINMAX_NARROW or col == "iu")
    return col in _MINMAX_NARROW


def _minmax_context_views() -> List[Tuple[str, str, str]]:
    return [(col, ctx, sql) for col in _MINMAX_NARROW + ("i", "iu", "b") for ctx, sql in _MINMAX_CONTEXTS.items()]


class MinMaxContextTypingTests(unittest.TestCase):
    """MIN/MAX of integer-like arguments: exact where typed, refused where the server types by context.

    Matrix: argument type (TINYINT, TINYINT UNSIGNED, SMALLINT, MEDIUMINT
    UNSIGNED, YEAR, BIT(4), BOOL, INT, INT UNSIGNED, BIGINT) x context
    (COALESCE/arithmetic around grouped and window MIN/MAX, window over a
    derived table, plain projection, HAVING). Natively every view must be
    exactly what `_minmax_refused` predicts: refused (not bypassable), or
    exact in rows and wire type codes through DML.
    """

    @engine_independent
    def test_offline_decisions(self) -> None:
        schema = _MINMAX_CONTEXT_TABLE.format(t="t") + ";"
        for engine in ("mysql:8.4.13", "mysql:9.7.4", "mariadb:10.11"):
            for col, ctx, sql in _minmax_context_views():
                with self.subTest(engine=engine, col=col, ctx=ctx):
                    compile_ = lambda: generate_materialized_view(
                        schema, f"CREATE VIEW v AS {sql.format(c=col, t='t')};", dialect=engine,
                        ignore_limitations=True, accept_limitations=FLOAT_OPT_IN,
                    )
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", EngineLimitationWarning)
                        if _minmax_refused(engine.startswith("mariadb"), col, ctx):
                            with self.assertRaises(UnsupportedMaterializedViewError):
                                compile_()
                        else:
                            compile_()

    def test_native_exact_or_refused(self) -> None:
        engines = [(e, d) for e, d in _native_engines() if e == Dialect.MYSQL]
        if not engines:
            self.skipTest("set MYSQL_DSN")
        for engine, dsn in engines:
            # One fresh table per chunk of views (see NativeResultTypeTests.VIEWS_PER_TABLE).
            all_views = list(enumerate(_minmax_context_views()))
            per_table = NativeResultTypeTests.VIEWS_PER_TABLE
            for start in range(0, len(all_views), per_table):
                with self.subTest(views=f"{start}:{start + per_table}"):
                    conn = _connect(engine, dsn)
                    cur = conn.cursor()
                    cur.execute("SELECT VERSION()")
                    mariadb = "mariadb" in str(cur.fetchone()[0]).lower()
                    conn.commit()
                    tag = uuid.uuid4().hex[:8]
                    t = f"mc_{tag}"
                    failures: List[str] = []
                    try:
                        cur.execute(_MINMAX_CONTEXT_TABLE.format(t=t))
                        cur.execute(
                            f"INSERT INTO {t} VALUES (1, 1, -3, 200, 7, 5, 5, 4000000000, 9, 2001, b'101', 1), "
                            f"(2, 1, 4, 3, -2, 1, -8, 1, -7, 1999, b'1', 0), "
                            f"(3, 2, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL)"
                        )
                        conn.commit()
                        manager = MaterializedViewManager(conn, dialect=engine)
                        pairs = []
                        for n, (col, ctx, sql_t) in all_views[start:start + per_table]:
                            sql = sql_t.format(c=col, t=t)
                            refused = _minmax_refused(mariadb, col, ctx)
                            mv, live = f"mv{n}_{tag}", f"lv{n}_{tag}"
                            try:
                                with warnings.catch_warnings():
                                    warnings.simplefilter("ignore", EngineLimitationWarning)
                                    manager.register_view(f"CREATE VIEW {mv} AS {sql};", ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
                            except UnsupportedMaterializedViewError:
                                conn.rollback()
                                if not refused:
                                    failures.append(f"unexpected refusal: {sql}")
                                continue
                            conn.commit()
                            if refused:
                                failures.append(f"not refused: {sql}")
                            cur.execute(f"CREATE VIEW {live} AS {sql}")
                            conn.commit()
                            pairs.append((sql, mv, live))
                        for step, stmt in (
                            ("initial", None),
                            ("insert", f"INSERT INTO {t} VALUES (4, 2, 0, 0, 0, 0, 0, 0, 0, 2000, b'0', 1), "
                                       f"(5, 1, 100, 250, 30000, 16000000, 2000000000, 4294967295, 5, 2155, b'1111', 0)"),
                            ("update", f"UPDATE {t} SET g = 2 WHERE id = 1"),
                            ("delete", f"DELETE FROM {t} WHERE id = 2"),
                        ):
                            if stmt:
                                cur.execute(stmt)
                                conn.commit()
                            for sql, mv, live in pairs:
                                cur.execute(f"SELECT * FROM {mv}")
                                a = sorted((tuple(_exact(x) for x in r) for r in cur.fetchall()), key=repr)
                                da = _description(cur)
                                cur.execute(f"SELECT * FROM {live}")
                                b = sorted((tuple(_exact(x) for x in r) for r in cur.fetchall()), key=repr)
                                db = _description(cur)
                                conn.commit()
                                if a != b:
                                    failures.append(f"{step} {sql}: rows {a[:3]} != {b[:3]}")
                                meta = _metadata_mismatches(engine, da, db)
                                if meta:
                                    failures.append(f"{step} {sql}: {meta}")
                    finally:
                        conn.rollback()
                        cur.execute(
                            "SELECT TABLE_NAME, TABLE_TYPE FROM information_schema.TABLES "
                            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME LIKE %s", (f"%{tag}%",),
                        )
                        for name, kind in sorted(cur.fetchall(), key=lambda o: o[1] != "VIEW"):
                            cur.execute(f"DROP {'VIEW' if kind == 'VIEW' else 'TABLE'} IF EXISTS `{name}`")
                        conn.commit()
                        conn.close()
                    self.assertEqual(failures, [], "\n".join(failures))


class MySQLBitWindowVersionGateTests(unittest.TestCase):
    """Offline: window MIN/MAX over BIT is typed only for measured MySQL releases."""

    SCHEMA = "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, b BIT(8));"
    VIEW = "CREATE VIEW v AS SELECT id, MAX(b) OVER (PARTITION BY g) AS r FROM t;"

    def _col(self, engine: str) -> str:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", EngineLimitationWarning)
            plan = generate_materialized_view(self.SCHEMA, self.VIEW, dialect=engine, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
        return next(l.strip().rstrip(",") for l in plan.backing_table_ddl.splitlines() if l.strip().startswith("r "))

    def test_measured_releases_are_typed(self) -> None:
        self.assertEqual(self._col("mysql:8.4.13"), "r INT UNSIGNED")
        self.assertEqual(self._col("mysql:9.7.4"), "r BIT(8)")
        self.assertEqual(self._col("mariadb:10.11"), "r BIT(8)")

    def test_unmeasured_releases_are_refused(self) -> None:
        for engine in ("mysql", "mysql:8.0.40", "mysql:9.1", "mysql:9.6.0", "mysql:9.8", "mysql:10.0"):
            with self.subTest(engine=engine):
                with self.assertRaises(UnsupportedMaterializedViewError):
                    self._col(engine)


class NativeMySQLIntegerMinMaxTests(unittest.TestCase):
    """Window / CTE / grouped MIN and MAX over every MySQL integer-like type.

    MySQL widens these results (and MariaDB does not); the materialized view
    must return the type readers of the live view receive.
    """

    def test_integer_minmax_types_match_live_views(self) -> None:
        engines = [(e, d) for e, d in _native_engines() if e == Dialect.MYSQL]
        if not engines:
            self.skipTest("set MYSQL_DSN for the MySQL integer MIN/MAX matrix")
        for engine, dsn in engines:
            # Three or four views per type on one fresh table per type group
            # (see NativeResultTypeTests.VIEWS_PER_TABLE).
            for start in range(0, len(_INT_FAMILY), 4):
                with self.subTest(types=_INT_FAMILY[start:start + 4]):
                    failures = self._run(engine, dsn, range(start, min(start + 4, len(_INT_FAMILY))))
                    self.assertEqual(failures, [], "\n".join(failures))

    def _run(self, engine: Dialect, dsn: str, type_indexes: range) -> List[str]:
        conn = _connect(engine, dsn)
        cur = conn.cursor()
        cur.execute("SELECT VERSION()")
        version = str(cur.fetchone()[0])
        is_mariadb = "mariadb" in version.lower()
        conn.commit()
        tag = uuid.uuid4().hex[:8]
        t = f"im_{tag}"
        cols = ", ".join(f"c{i} {ty}" for i, ty in enumerate(_INT_FAMILY))

        def value(ty: str, n: int) -> str:
            if ty == "YEAR":
                return str(2000 + n)
            if ty.startswith("BIT"):
                return f"b'{n:b}'"
            if ty in ("BOOL", "TINYINT(1)"):
                return str(n % 2)
            return str(n)

        def row(rid: int, g: int, n: int) -> str:
            return f"({rid}, {g}, " + ", ".join(value(ty, n) for ty in _INT_FAMILY) + ")"

        failures: List[str] = []
        try:
            cur.execute(f"CREATE TABLE {t} (id INT PRIMARY KEY, g INT NOT NULL, {cols}) ENGINE=InnoDB")
            cur.execute(f"INSERT INTO {t} VALUES " + ", ".join(row(i, i % 2, i * 3 % 7 + 1) for i in range(1, 7)))
            conn.commit()
            manager = MaterializedViewManager(conn, dialect=engine)
            pairs = []
            for i in type_indexes:
                ty = _INT_FAMILY[i]
                for kind, select in (
                    ("winmin", f"SELECT id, MIN(c{i}) OVER (PARTITION BY g) AS r FROM {t}"),
                    ("winmax", f"SELECT id, MAX(c{i}) OVER (PARTITION BY g) AS r FROM {t}"),
                    ("ctemax", f"WITH a AS (SELECT g, c{i} FROM {t}) SELECT g, MAX(c{i}) AS r FROM a GROUP BY g"),
                    ("grpmin", f"SELECT g, MIN(c{i}) AS r FROM {t} GROUP BY g"),
                ):
                    if kind == "grpmin" and ty.startswith("BIT"):
                        # Pre-existing, loud: grouped MIN(BIT) fails to register
                        # ("Data too long"); recorded in TODO.md.
                        continue
                    name = f"{kind}_{i}"
                    mv, live = f"mv_{name}_{tag}", f"lv_{name}_{tag}"
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", EngineLimitationWarning)
                        manager.register_view(f"CREATE VIEW {mv} AS {select};", ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
                    conn.commit()
                    cur.execute(f"CREATE VIEW {live} AS {select}")
                    conn.commit()
                    pairs.append((f"{ty} {kind}", mv, live))

            def check(step: str) -> None:
                for label, mv, live in pairs:
                    cur.execute(f"SELECT * FROM {mv}")
                    a = sorted((tuple(_exact(x) for x in r) for r in cur.fetchall()), key=repr)
                    da = _description(cur)
                    cur.execute(f"SELECT * FROM {live}")
                    b = sorted((tuple(_exact(x) for x in r) for r in cur.fetchall()), key=repr)
                    db = _description(cur)
                    conn.commit()
                    if a != b:
                        failures.append(f"{version} {label} {step}: rows {a[:3]} != {b[:3]}")
                    meta = _metadata_mismatches(engine, da, db)
                    if meta:
                        failures.append(f"{version} {label} {step}: {meta}")

            check("initial")
            for step, stmt in (
                ("insert", f"INSERT INTO {t} VALUES " + row(20, 0, 6) + ", " + row(21, 1, 0)),
                ("update", f"UPDATE {t} SET g = 1 - g WHERE id = 2"),
                ("delete", f"DELETE FROM {t} WHERE id IN (1, 20)"),
            ):
                cur.execute(stmt)
                conn.commit()
                check(step)
        finally:
            conn.rollback()
            cur.execute(
                "SELECT TABLE_NAME, TABLE_TYPE FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME LIKE %s", (f"%{tag}%",),
            )
            for name, kind in sorted(cur.fetchall(), key=lambda o: o[1] != "VIEW"):
                cur.execute(f"DROP {'VIEW' if kind == 'VIEW' else 'TABLE'} IF EXISTS `{name}`")
            conn.commit()
            conn.close()
        del is_mariadb
        return failures


def _exact_deep(value: Any) -> Any:
    """``_exact`` that also compares array elements exactly (Decimal scale, float bits, types)."""
    if isinstance(value, (list, tuple)):
        return ("array", tuple(_exact_deep(v) for v in value))
    return _exact(value)


class SetopCommonTypesPgCatalogAndNameTests(unittest.TestCase):
    """Offline and native verification for:
    1. Set-op and UNION ALL aggregate common column types across branches,
    2. PostgreSQL pg_catalog.<agg>(...) parsing and compound/HAVING decomposition,
    3. PostgreSQL NAME result types in COALESCE/CASE/NULLIF.
    """

    @engine_independent
    def test_setop_and_union_all_agg_common_types_offline(self) -> None:

        pg_schema = (
            "CREATE TABLE a (id INT PRIMARY KEY, k SMALLINT NOT NULL, x SMALLINT, d NUMERIC(6, 2), s VARCHAR(5), "
            "tm TIMETZ(2), tm_notz TIME, arr SMALLINT[], b BIT(2), n NAME);"
            "CREATE TABLE b (id INT PRIMARY KEY, k BIGINT NOT NULL, y BIGINT, f DOUBLE PRECISION, d NUMERIC(12, 4), "
            "s VARCHAR(50), tm TIMETZ(4), arr BIGINT[], b BIT(8), tx TEXT);"
        )
        p_uall = generate_materialized_view(
            pg_schema,
            "CREATE VIEW v_u AS SELECT id, x, d, s, tm, arr, b FROM a UNION ALL SELECT id, y, d, s, tm, arr, b FROM b;",
            dialect="postgres:18",
        )
        self.assertRegex(p_uall.backing_table_ddl, r"\bx BIGINT\b")
        self.assertRegex(p_uall.backing_table_ddl, r"\bd NUMERIC\b")
        self.assertRegex(p_uall.backing_table_ddl, r"\bs VARCHAR\b")
        self.assertRegex(p_uall.backing_table_ddl, r"\btm TIMETZ\b")
        self.assertRegex(p_uall.backing_table_ddl, r"\barr BIGINT\[\]")
        self.assertRegex(p_uall.backing_table_ddl, r'\bb pg_catalog\."bit"(?=[,\s\)])')
        with self.assertRaises(UnsupportedMaterializedViewError):
            generate_materialized_view(
                pg_schema,
                "CREATE VIEW v_u_tz_mix AS SELECT id, tm_notz AS tm FROM a UNION ALL SELECT id, tm FROM b;",
                dialect="postgres:18",
            )

        # Positional alignment with differing branch column names (a.x vs b.y),
        # MIN/MAX typmod dropping, BIT_XOR, AVG, compound expressions, and large literals.
        p_uagg = generate_materialized_view(
            pg_schema,
            "CREATE VIEW v_ua AS WITH u AS (SELECT k, x, s, d, b FROM a UNION ALL SELECT k, y, s, d, b FROM b) "
            "SELECT k, MIN(x) AS mnx, MAX(x) AS mxx, SUM(x) AS sx, MIN(s) AS mns, MIN(d) AS mnd, "
            "BIT_XOR(x) AS bx, MIN(x + 1) AS mnx1 FROM u GROUP BY k;",
            dialect="postgres:18",
        )
        self.assertRegex(p_uagg.backing_table_ddl, r"\bk BIGINT\b")
        self.assertRegex(p_uagg.backing_table_ddl, r"\bmnx BIGINT\b")
        self.assertRegex(p_uagg.backing_table_ddl, r"\bmxx BIGINT\b")
        self.assertRegex(p_uagg.backing_table_ddl, r"\bsx NUMERIC\b")
        self.assertRegex(p_uagg.backing_table_ddl, r"\bmns TEXT\b")
        self.assertRegex(p_uagg.backing_table_ddl, r"\bmnd NUMERIC\b")
        self.assertRegex(p_uagg.backing_table_ddl, r"\bbx BIGINT\b")
        self.assertRegex(p_uagg.backing_table_ddl, r"\bmnx1 BIGINT\b")

        # A float branch in a UNION ALL agg makes SUM/AVG/VAR_POP floating point
        # (DOUBLE PRECISION): refused by default, the full refresh under the
        # refresh opt-in, and the
        # relaxed incremental mode under the explicit per-code opt-in.
        float_uagg_body = (
            "WITH u AS (SELECT k, x FROM a UNION ALL SELECT k, f FROM b) "
            "SELECT k, SUM(x) AS sx, AVG(x) AS ax, VAR_POP(x) AS vp FROM u GROUP BY k"
        )
        float_uagg_sql = f"CREATE VIEW v_uf AS {float_uagg_body};"
        _assert_float_refused_or_refreshed(self, pg_schema, float_uagg_body, "postgres:18")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", EngineLimitationWarning)
            warnings.simplefilter("ignore", MatviewDiagnosticWarning)
            p_uf = generate_materialized_view(
                pg_schema,
                float_uagg_sql,
                dialect="postgres:18",
                accept_limitations=FLOAT_OPT_IN,
            )
        self.assertNotEqual(p_uf.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)
        self.assertRegex(p_uf.backing_table_ddl, r"\bsx DOUBLE PRECISION\b")
        self.assertRegex(p_uf.backing_table_ddl, r"\bax DOUBLE PRECISION\b")
        self.assertRegex(p_uf.backing_table_ddl, r"\bvp DOUBLE PRECISION\b")

        # NULL, (NULL), typmod dropping, untyped string literal + NAME, and Tier 3 ORDER BY set-op widening.
        p_null = generate_materialized_view(
            pg_schema,
            "CREATE VIEW v_un AS SELECT id, (NULL) AS x, NULL AS d, 'lit' AS n FROM a "
            "UNION ALL SELECT id, y, d, n FROM b JOIN a a2 ON a2.id = b.id;",
            dialect="postgres:18",
        )
        self.assertRegex(p_null.backing_table_ddl, r"\bx BIGINT\b")
        self.assertRegex(p_null.backing_table_ddl, r"\bd NUMERIC\b")
        self.assertRegex(p_null.backing_table_ddl, r"\bn NAME\b")

        p_t3 = generate_materialized_view(
            pg_schema,
            "CREATE VIEW v_t3 AS SELECT id, x FROM a UNION ALL SELECT id, y FROM b ORDER BY id;",
            dialect="postgres:18",
        )
        self.assertRegex(p_t3.backing_table_ddl, r"\bx BIGINT\b")

        my_schema = (
            "CREATE TABLE a (id INT PRIMARY KEY, k SMALLINT NOT NULL, x SMALLINT, u INT UNSIGNED, "
            "bu BIGINT UNSIGNED, z BIGINT ZEROFILL, fl BOOL, bt BIT(4), d DECIMAL(8, 2), s VARCHAR(5), "
            "s500 VARCHAR(500), dt DATE);"
            "CREATE TABLE b (id INT PRIMARY KEY, k BIGINT NOT NULL, y BIGINT, u INT, bu BIGINT, z INT, "
            "fl BIGINT, bt BIT(16), d DECIMAL(12, 6), s TEXT, tt TINYTEXT, dt DATETIME(6));"
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", EngineLimitationWarning)
            pm_uall = generate_materialized_view(
                my_schema,
                "CREATE VIEW v_u AS SELECT id, x, u, bu, z, fl, bt, d, s, s500, dt FROM a "
                "UNION ALL SELECT id, y, u, bu, z, fl, bt, d, s, tt, dt FROM b;",
                dialect="mysql:8.4",
                ignore_limitations=True,
            )
            pm_uagg = generate_materialized_view(
                my_schema,
                "CREATE VIEW v_ua AS WITH u AS (SELECT k, x, d FROM a UNION ALL SELECT k, y, d FROM b) "
                "SELECT k, MIN(x) AS mnx, MAX(x) AS mxx, SUM(x) AS sx, AVG(d) AS ad FROM u GROUP BY k;",
                dialect="mysql:8.4",
                ignore_limitations=True,
            )
            pm_numstr = generate_materialized_view(
                my_schema,
                "CREATE VIEW v_ns AS SELECT id, x FROM a UNION ALL SELECT id, s500 FROM a;",
                dialect="mysql:8.4",
                ignore_limitations=True,
            )
            pm_uagg_int = generate_materialized_view(
                "CREATE TABLE a (id INT PRIMARY KEY, k INT NOT NULL, x SMALLINT);"
                "CREATE TABLE b (id INT PRIMARY KEY, k INT NOT NULL, y INT);",
                "CREATE VIEW v_uai AS WITH u AS (SELECT k, x FROM a UNION ALL SELECT k, y FROM b) "
                "SELECT k, MIN(x) AS mnx, MAX(x) AS mxx FROM u GROUP BY k;",
                dialect="mysql:8.4",
                ignore_limitations=True,
            )
        self.assertRegex(pm_uall.backing_table_ddl, r"\bx BIGINT\b")
        self.assertRegex(pm_uall.backing_table_ddl, r"\bu BIGINT\b")
        self.assertRegex(pm_uall.backing_table_ddl, r"\bbu DECIMAL\(20, 0\)")
        self.assertRegex(pm_uall.backing_table_ddl, r"\bz DECIMAL\(20, 0\)")
        self.assertRegex(pm_uall.backing_table_ddl, r"\bfl BIGINT\b")
        self.assertRegex(pm_uall.backing_table_ddl, r"\bbt BIT\(16\)")
        self.assertRegex(pm_uall.backing_table_ddl, r"\bd DECIMAL\(12, 6\)")
        self.assertRegex(pm_uall.backing_table_ddl, r"\bs TEXT\b")
        self.assertRegex(pm_uall.backing_table_ddl, r"\bs500 TEXT\b")
        self.assertRegex(pm_uall.backing_table_ddl, r"\bdt DATETIME\(6\)")
        self.assertRegex(pm_uagg.backing_table_ddl, r"\bk BIGINT\b")
        self.assertRegex(pm_uagg.backing_table_ddl, r"\bmnx BIGINT\b")
        self.assertRegex(pm_uagg.backing_table_ddl, r"\bmxx BIGINT\b")
        self.assertRegex(pm_uagg.backing_table_ddl, r"\bsx DECIMAL\(65, 0\)")
        self.assertRegex(pm_uagg.backing_table_ddl, r"\bad DECIMAL\(16, 10\)")
        self.assertRegex(pm_numstr.backing_table_ddl, r"\bx VARCHAR\(500\)")
        # MySQL materializes UNION ALL CTEs, keeping the widened INT type for MIN/MAX (not BIGINT).
        self.assertRegex(pm_uagg_int.backing_table_ddl, r"\bmnx INT\b")
        self.assertRegex(pm_uagg_int.backing_table_ddl, r"\bmxx INT\b")

    @engine_independent
    def test_pg_catalog_aggregates_and_name_coalesce_offline(self) -> None:
        from matview import MaintenanceStrategy, UnsupportedMaterializedViewError, parse_view_definition

        pg_schema = "CREATE TABLE t (id INT PRIMARY KEY, g INT, x INT, f DOUBLE PRECISION, n NAME, c CHAR(4), vc VARCHAR(8), tx TEXT);"

        # Elementary, FILTER, parenthesized, and compound pg_catalog.<agg>(...) calls,
        # including SQLite-default pre-parsed ViewSpec.
        view_sql = (
            "CREATE VIEW v_pgcat AS SELECT g, pg_catalog.var_pop(x) AS vp, pg_catalog.variance(x) AS vs, "
            'pg_catalog."stddev"(x) AS sd, COALESCE(pg_catalog.sum(x), 0) AS cs, '
            "pg_catalog.sum(x) FILTER (WHERE x > 0) AS sf, "
            "COALESCE(pg_catalog.sum(x) FILTER (WHERE x > 0), 0) AS csf "
            "FROM t GROUP BY g HAVING pg_catalog.count(*) > 0 AND pg_catalog.sum(x) FILTER (WHERE x > 0) >= 0;"
        )
        for v_input in (view_sql, parse_view_definition(view_sql)):
            plan = generate_materialized_view(pg_schema, v_input, dialect="postgres:18")
            self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
            self.assertNotIn("pg_catalog.__mv_elem", plan.reader_view_ddl)
            self.assertNotIn("pg_catalog.", plan.reader_view_ddl)
            self.assertIn("VAR_POP", plan.initial_populate_sql)
            self.assertIn("VAR_SAMP", plan.initial_populate_sql)
            self.assertIn("STDDEV_SAMP", plan.initial_populate_sql)
            self.assertRegex(plan.backing_table_ddl, r"\bsf BIGINT\b")

        # pg_catalog.<agg>(...) inside scalar subqueries must trigger HAVING fallback / outer+subquery refusal.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            p_hav_sub = generate_materialized_view(
                pg_schema,
                "CREATE VIEW v_hs AS SELECT g, COUNT(*) AS c FROM t GROUP BY g "
                "HAVING COUNT(*) > (SELECT pg_catalog.count(*) FROM t);",
                dialect="postgres:18",
            )
        self.assertEqual(p_hav_sub.strategy, MaintenanceStrategy.GROUP_SCOPED_DELTA)
        with self.assertRaises(UnsupportedMaterializedViewError):
            generate_materialized_view(
                pg_schema,
                "CREATE VIEW v_mix AS SELECT g, SUM(x) + (SELECT pg_catalog.max(x) FROM t) AS s FROM t GROUP BY g;",
                dialect="postgres:18",
            )

        # pg_catalog.<agg>(...) OVER (...) on DOUBLE is still classified as floating point.
        _assert_float_refused_or_refreshed(
            self, pg_schema, "SELECT id, pg_catalog.sum(f) OVER (PARTITION BY g) AS s FROM t", "postgres:18"
        )

        # Non-decomposed Tier 3 pg_catalog.<agg>(...) preserves exact result types.
        p_t3_pgcat = generate_materialized_view(
            pg_schema,
            "CREATE VIEW v_t3_pgcat AS SELECT g, COALESCE(pg_catalog.sum(x), 0) AS cs, "
            "pg_catalog.var_pop(x) + pg_catalog.stddev(x) AS sv FROM t GROUP BY g ORDER BY g LIMIT 5;",
            dialect="postgres:18",
        )
        self.assertRegex(p_t3_pgcat.backing_table_ddl, r"\bcs BIGINT\b")
        self.assertRegex(p_t3_pgcat.backing_table_ddl, r"\bsv NUMERIC\b")

        # pg_catalog.std(x) is undefined on PostgreSQL and must be refused
        with self.assertRaises(UnsupportedMaterializedViewError):
            generate_materialized_view(
                pg_schema,
                "CREATE VIEW v_bad_std AS SELECT g, pg_catalog.std(x) AS s FROM t GROUP BY g;",
                dialect="postgres:18",
            )

        # PostgreSQL NAME result types in COALESCE, CASE, NULLIF, GREATEST/LEAST, and MIN/MAX
        p_name = generate_materialized_view(
            pg_schema,
            "CREATE VIEW v_name AS SELECT id, "
            "COALESCE(n, c) AS n_c, "
            "COALESCE(c, n) AS c_n, "
            "COALESCE(vc, n) AS vc_n, "
            "COALESCE(tx, n) AS tx_n, "
            "CASE WHEN id > 0 THEN c ELSE n END AS case_else_n, "
            "CASE WHEN id > 0 THEN n ELSE tx END AS case_else_tx, "
            "NULLIF(n, c) AS nif_nc, "
            "NULLIF(c, n) AS nif_cn, "
            "NULLIF(vc, n) AS nif_vcn, "
            "NULLIF(vc, c) AS nif_vcc, "
            "NULLIF('lit', n) AS nif_litn, "
            "GREATEST(c, n) AS gr_cn, "
            "LEAST(n, tx) AS ls_ntx, "
            "GREATEST(tx, n) AS gr_txn, "
            "GREATEST(c, vc) AS gr_cvc "
            "FROM t;",
            dialect="postgres:18",
        )
        self.assertRegex(p_name.backing_table_ddl, r"\bn_c NAME\b")
        self.assertRegex(p_name.backing_table_ddl, r"\bc_n NAME\b")
        self.assertRegex(p_name.backing_table_ddl, r"\bvc_n NAME\b")
        self.assertRegex(p_name.backing_table_ddl, r"\btx_n TEXT\b")
        self.assertRegex(p_name.backing_table_ddl, r"\bcase_else_n NAME\b")
        self.assertRegex(p_name.backing_table_ddl, r"\bcase_else_tx TEXT\b")
        self.assertRegex(p_name.backing_table_ddl, r"\bnif_nc NAME\b")
        self.assertRegex(p_name.backing_table_ddl, r"\bnif_cn TEXT\b")
        self.assertRegex(p_name.backing_table_ddl, r"\bnif_vcn TEXT\b")
        self.assertRegex(p_name.backing_table_ddl, r"\bnif_vcc BPCHAR\b")
        self.assertRegex(p_name.backing_table_ddl, r"\bnif_litn NAME\b")
        self.assertRegex(p_name.backing_table_ddl, r"\bgr_cn NAME\b")
        self.assertRegex(p_name.backing_table_ddl, r"\bls_ntx NAME\b")
        self.assertRegex(p_name.backing_table_ddl, r"\bgr_txn TEXT\b")
        self.assertRegex(p_name.backing_table_ddl, r"\bgr_cvc BPCHAR\b")

        p_mm_name = generate_materialized_view(
            pg_schema,
            "CREATE VIEW v_mm_n AS SELECT g, MIN(n) AS mnn, MAX(n) AS mxn FROM t GROUP BY g;",
            dialect="postgres:18",
        )
        self.assertRegex(p_mm_name.backing_table_ddl, r"\bmnn TEXT\b")
        self.assertRegex(p_mm_name.backing_table_ddl, r"\bmxn TEXT\b")

    @engine_independent
    def test_postgres_cross_branch_union_array_scalar_and_collation_widening_offline(self) -> None:
        pg_schema = (
            "CREATE TABLE a ("
            "  id INT PRIMARY KEY, "
            "  ai2 SMALLINT[], ai2_2d SMALLINT[][], ai4 INT[], "
            "  avc5 VARCHAR(5)[], ach4 CHAR(4)[], atxt TEXT[], at_c TEXT[] COLLATE \"C\", "
            "  ab4 BIT(4)[], avb VARBIT(8)[], "
            "  ad DATE[], ats2 TIMESTAMP(2) WITH TIME ZONE[], atm2 TIME(2) WITH TIME ZONE[], "
            "  ats2_notz TIMESTAMP(2) WITHOUT TIME ZONE[], "
            "  aiv2 INTERVAL(2)[], acidr CIDR[], "
            "  vc5 VARCHAR(5), ch4 CHAR(4), txt TEXT, t_c TEXT COLLATE \"C\", "
            "  b4 BIT(4), vb VARBIT(8), d DATE, ts2 TIMESTAMP(2) WITHOUT TIME ZONE, "
            "  tm2 TIME(2) WITHOUT TIME ZONE, num NUMERIC(6, 2), cidr_c CIDR, "
            "  vc_unb VARCHAR, avc255 VARCHAR(255)[], x SMALLINT"
            ");"
            "CREATE TABLE b ("
            "  id INT PRIMARY KEY, "
            "  ai8 BIGINT[], ai8_2d BIGINT[][], anum NUMERIC(10, 2)[], af4 REAL[], af8 DOUBLE PRECISION[], "
            "  avc20 VARCHAR(20)[], ach4 CHAR(4)[], atxt TEXT[], at_c TEXT[] COLLATE \"C\", anm NAME[], "
            "  ab8 BIT(8)[], avb VARBIT[], "
            "  ats4 TIMESTAMP(4) WITHOUT TIME ZONE[], atstz4 TIMESTAMP(4) WITH TIME ZONE[], atmtz4 TIME(4) WITH TIME ZONE[], "
            "  aiv4 INTERVAL(4)[], ainet INET[], "
            "  vc20 VARCHAR(20), txt TEXT, t_c TEXT COLLATE \"C\", nm NAME, "
            "  b8 BIT(8), vb VARBIT, ts4 TIMESTAMP(4) WITHOUT TIME ZONE, "
            "  tstz4 TIMESTAMP(4) WITH TIME ZONE, tmtz4 TIME(4) WITH TIME ZONE, "
            "  inet_c INET, vc_unb VARCHAR, avc255 VARCHAR(255)[], y BIGINT"
            ");"
        )

        # 1. Mixed array dimensions, element widening, unknown literals, bit/temporal/network arrays,
        #    and single-branch non-default collation propagation.
        p1 = generate_materialized_view(
            pg_schema,
            "CREATE VIEW v_u1 AS "
            "SELECT id, ai2_2d AS arr_dim, ai4 AS arr_num, ai4 AS arr_f4, ai4 AS arr_lit, "
            "  avc5 AS avc_lit, avc5 AS avc_ch, ach4 AS ach_vc, atxt AS atxt_nm, avc5 AS avc_nm, "
            "  at_c AS at_coll, t_c AS t_coll, vc5 AS vc_coll, "
            "  ab4 AS ab_b, ab4 AS ab_vb, avb AS avb_b, b4 AS b_vb, vb AS vb_b, "
            "  ad AS ad_ts, ats2 AS ats_tz, atm2 AS atm_tz, aiv2 AS aiv, acidr AS anet, cidr_c AS net, "
            "  vc5 AS vc_lit, num AS num_lit, vc_unb, avc255 "
            "FROM a "
            "UNION ALL "
            "SELECT id, ai8, anum, af4, '{1,2}', "
            "  '{abcdef}', ach4, avc20, anm, anm, "
            "  atxt, txt, t_c, "
            "  ab8, avb, ab8, vb, b8, "
            "  ats4, atstz4, atmtz4, aiv4, ainet, inet_c, "
            "  'abcdef', '1234567.891', vc_unb, avc255 "
            "FROM b;",
            dialect="postgres:18",
        )
        ddl1 = p1.backing_table_ddl
        self.assertRegex(ddl1, r"\barr_dim BIGINT\[\]")
        self.assertRegex(ddl1, r"\barr_num NUMERIC\[\]")
        self.assertRegex(ddl1, r"\barr_f4 REAL\[\]")
        self.assertRegex(ddl1, r"\barr_lit INT(?:EGER)?\[\]")
        self.assertRegex(ddl1, r"\bavc_lit VARCHAR\[\]")
        self.assertRegex(ddl1, r"\bavc_ch VARCHAR\[\]")
        self.assertRegex(ddl1, r"\bach_vc BPCHAR\[\]")
        self.assertRegex(ddl1, r'\batxt_nm TEXT\[\] COLLATE "C"')
        self.assertRegex(ddl1, r"\bavc_nm NAME\[\]")
        self.assertRegex(ddl1, r'\bat_coll TEXT\[\] COLLATE "C"')
        self.assertRegex(ddl1, r'\bt_coll TEXT COLLATE "C"')
        self.assertRegex(ddl1, r'\bvc_coll VARCHAR COLLATE "C"')
        self.assertRegex(ddl1, r'\bab_b pg_catalog\."bit"\[\]')
        self.assertRegex(ddl1, r'\bab_vb pg_catalog\."bit"\[\]')
        self.assertRegex(ddl1, r"\bavb_b BIT VARYING\[\]")
        self.assertRegex(ddl1, r'\bb_vb pg_catalog\."bit"(?=[,\s\)])')
        self.assertRegex(ddl1, r"\bvb_b BIT VARYING\b")
        self.assertRegex(ddl1, r"\bad_ts TIMESTAMP\[\]")
        self.assertRegex(ddl1, r"\bats_tz TIMESTAMPTZ\[\]")
        self.assertRegex(ddl1, r"\batm_tz TIMETZ\[\]")
        self.assertRegex(ddl1, r"\baiv INTERVAL\[\]")
        self.assertRegex(ddl1, r"\banet INET\[\]")
        self.assertRegex(ddl1, r"\bnet INET\b")
        self.assertRegex(ddl1, r"\bvc_lit VARCHAR\b")
        self.assertRegex(ddl1, r"\bnum_lit NUMERIC\b")
        self.assertRegex(ddl1, r"\bvc_unb VARCHAR\b")
        self.assertNotIn("VARCHAR(255),", ddl1)
        self.assertRegex(ddl1, r"\bavc255 VARCHAR\(255\)\[\]")

        # 2. UNION trigger bodies must cast widened / unknown-literal branches to the
        #    common type before canonical key computation.
        p_un = generate_materialized_view(
            pg_schema,
            "CREATE VIEW v_un_cast AS "
            "SELECT d AS dt, ai2_2d AS arr, ch4 AS s FROM a "
            "UNION "
            "SELECT ts4, '{1,2}', vc20 FROM b;",
            dialect="postgres:18",
        )
        self.assertRegex(p_un.backing_table_ddl, r"\bdt TIMESTAMP\b")
        self.assertRegex(p_un.backing_table_ddl, r"\barr SMALLINT\[\]")
        self.assertRegex(p_un.backing_table_ddl, r"\bs BPCHAR\b")
        reconcile_sql_un = "\n".join(d for d in p_un.trigger_ddls if "_reconcile()" in d.splitlines()[0])
        direct_trig_sql_un = "\n".join(d for d in p_un.trigger_ddls if "_reconcile()" not in d.splitlines()[0])
        for label_un, sql_part in (("direct", direct_trig_sql_un), ("reconcile", reconcile_sql_un)):
            self.assertIn("CAST((__mv_d.d) AS TIMESTAMP)", sql_part, label_un)
            self.assertIn("CAST(('{1,2}') AS SMALLINT[])", sql_part, label_un)
            self.assertIn("CAST((__mv_d.vc20) AS BPCHAR)", sql_part, label_un)

        # 3. CTE / derived-subquery UNION widening must not be short-circuited by branch-0 aliases,
        #    and UNION ALL GROUP BY must cast widened branch columns.
        p_cte = generate_materialized_view(
            pg_schema,
            "CREATE VIEW v_cte_arr AS "
            "WITH u AS (SELECT id, ai2_2d AS arr, b4 AS bt FROM a UNION ALL SELECT id, ai8 AS arr, b8 AS bt FROM b) "
            "SELECT id, arr, bt FROM u ORDER BY id;",
            dialect="postgres:18",
        )
        self.assertRegex(p_cte.backing_table_ddl, r"\barr BIGINT\[\]")
        self.assertRegex(p_cte.backing_table_ddl, r'\bbt pg_catalog\."bit"(?=[,\s\)])')

        p_sub = generate_materialized_view(
            pg_schema,
            "CREATE VIEW v_sub_arr AS "
            "SELECT id, arr FROM (SELECT id, ai2_2d AS arr FROM a UNION ALL SELECT id, ai8 AS arr FROM b) AS sub ORDER BY id;",
            dialect="postgres:18",
        )
        self.assertRegex(p_sub.backing_table_ddl, r"\barr BIGINT\[\]")

        p_uagg_arr = generate_materialized_view(
            pg_schema,
            "CREATE VIEW v_uagg_arr AS "
            "WITH u AS (SELECT ai2_2d AS g, ai2 AS a, x FROM a UNION ALL SELECT ai8 AS g, ai8 AS a, y FROM b) "
            "SELECT g, MIN(a) AS mna, SUM(x) AS sx FROM u GROUP BY g;",
            dialect="postgres:18",
        )
        self.assertRegex(p_uagg_arr.backing_table_ddl, r"\bg BIGINT\[\]")
        self.assertRegex(p_uagg_arr.backing_table_ddl, r"\bmna BIGINT\[\]")
        self.assertRegex(p_uagg_arr.backing_table_ddl, r"\bsx NUMERIC\b")
        self.assertIn("CAST((__mv_d.ai2_2d) AS BIGINT[])", "\n".join(p_uagg_arr.trigger_ddls))
        self.assertIn("CAST((__mv_d.ai2) AS BIGINT[])", "\n".join(p_uagg_arr.trigger_ddls))

        # 4. Tier 3 SELECT * UNION widens positionally across branches.
        star_schema = (
            "CREATE TABLE s1 (id INT PRIMARY KEY, arr SMALLINT[][], dt DATE);"
            "CREATE TABLE s2 (id INT PRIMARY KEY, arr BIGINT[], dt TIMESTAMP);"
            "CREATE TABLE s3 (id INT PRIMARY KEY, arr BIGINT[], dt TIMESTAMPTZ);"
        )
        p_star = generate_materialized_view(
            star_schema,
            "CREATE VIEW v_star_u AS SELECT * FROM s1 UNION SELECT * FROM s2;",
            dialect="postgres:18",
        )
        self.assertRegex(p_star.backing_table_ddl, r"\barr BIGINT\[\]")
        self.assertRegex(p_star.backing_table_ddl, r"\bdt TIMESTAMP\b")
        # Mixing DATE and TIMESTAMPTZ (or TIMESTAMP[] and TIMESTAMPTZ[]) across
        # set-operation arms performs PostgreSQL's STABLE session-TimeZone coercion.
        with self.assertRaises(UnsupportedMaterializedViewError):
            generate_materialized_view(
                star_schema,
                "CREATE VIEW v_star_tz AS SELECT * FROM s1 UNION SELECT * FROM s3;",
                dialect="postgres:18",
            )
        with self.assertRaises(UnsupportedMaterializedViewError):
            generate_materialized_view(
                pg_schema,
                "CREATE VIEW v_arr_tz AS SELECT id, ats2_notz AS a FROM a UNION ALL SELECT id, atstz4 FROM b;",
                dialect="postgres:18",
            )

        # 5. ARRAY[...] element widening across strings, NAME, temporal, network, and nested arrays.
        p_arr_expr = generate_materialized_view(
            pg_schema,
            "CREATE VIEW v_arr_expr AS SELECT id, "
            "  ARRAY[vc5, ch4] AS a_vc_ch, "
            "  ARRAY[ch4, vc5] AS a_ch_vc, "
            "  ARRAY[vc5, nm] AS a_vc_nm, "
            "  ARRAY[txt, nm] AS a_txt_nm, "
            "  ARRAY[d, ts2] AS a_d_ts, "
            "  ARRAY[cidr_c, inet_c] AS a_net "
            "FROM a JOIN b USING (id);",
            dialect="postgres:18",
        )
        self.assertRegex(p_arr_expr.backing_table_ddl, r"\ba_vc_ch VARCHAR\[\]")
        self.assertRegex(p_arr_expr.backing_table_ddl, r"\ba_ch_vc BPCHAR\[\]")
        self.assertRegex(p_arr_expr.backing_table_ddl, r"\ba_vc_nm NAME\[\]")
        self.assertRegex(p_arr_expr.backing_table_ddl, r'\ba_txt_nm TEXT\[\] COLLATE "C"')
        self.assertRegex(p_arr_expr.backing_table_ddl, r"\ba_d_ts TIMESTAMP\[\]")
        self.assertRegex(p_arr_expr.backing_table_ddl, r"\ba_net INET\[\]")

        # 6. Adversarial edge cases:
        #    (a) Column names colliding with type / collation tokens in UNION ALL GROUP BY triggers.
        coll_schema = (
            'CREATE TABLE a (id INT PRIMARY KEY, c TEXT COLLATE "C", name NAME, dt DATE, x INT);'
            "CREATE TABLE b (id INT PRIMARY KEY, c TEXT, name VARCHAR(20), dt TIMESTAMP, y BIGINT);"
        )
        p_col_hit = generate_materialized_view(
            coll_schema,
            "CREATE VIEW v_col_hit AS "
            "WITH u AS (SELECT c AS g, name AS nm, dt, x FROM a UNION ALL SELECT c, name, dt, y FROM b) "
            "SELECT g, nm, dt, SUM(x) AS sx FROM u GROUP BY g, nm, dt;",
            dialect="postgres:18",
        )
        trig_hit = "\n".join(p_col_hit.trigger_ddls)
        self.assertNotIn("COLLATE __mv_d.c", trig_hit)
        self.assertNotIn("AS __mv_d.name", trig_hit)
        self.assertIn('COLLATE "C"', trig_hit)
        self.assertIn("AS NAME", trig_hit)

        #    (b) Recursive CTEs must not recurse infinitely across PostgreSQL, MySQL, and MariaDB.
        rec_schema = "CREATE TABLE a (id INT PRIMARY KEY, x SMALLINT);"
        rec_view = (
            "CREATE VIEW v_rec AS "
            "WITH RECURSIVE r(id, depth) AS ("
            "  SELECT id, 0 FROM a UNION ALL SELECT id, depth + 1 FROM r WHERE depth < 5"
            ") SELECT id, depth FROM r;"
        )
        for d_name in ("postgres:18", "mysql:8.4", "mariadb:11.4"):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                p_rec = generate_materialized_view(
                    rec_schema, rec_view, dialect=d_name, ignore_limitations=True
                )
            self.assertIn("depth", p_rec.backing_table_ddl)

        #    (c) Multi-CTE qualifier disambiguation, nested set-op CTE widening, and outer alias shadowing.
        p_multi_cte = generate_materialized_view(
            pg_schema,
            "CREATE VIEW v_mcte AS "
            "WITH u1 AS (SELECT id, ai2 AS v FROM a UNION ALL SELECT id, ai8 AS v FROM b), "
            "     u2 AS (SELECT id, txt AS v FROM b UNION ALL SELECT id, txt AS v FROM b) "
            "SELECT u1.v AS v1, u2.v AS v2 FROM u1 JOIN u2 ON u1.id = u2.id;",
            dialect="postgres:18",
        )
        self.assertRegex(p_multi_cte.backing_table_ddl, r"\bv1 BIGINT\[\]")
        self.assertRegex(p_multi_cte.backing_table_ddl, r"\bv2 TEXT\b")

        p_nested_cte = generate_materialized_view(
            pg_schema,
            "CREATE VIEW v_ncte AS "
            "WITH u1 AS (SELECT id, ai2 AS v FROM a UNION ALL SELECT id, ai8 AS v FROM b), "
            "     u2 AS (SELECT id, v FROM u1 UNION ALL SELECT id, anum AS v FROM b) "
            "SELECT id, v FROM u2;",
            dialect="postgres:18",
        )
        self.assertRegex(p_nested_cte.backing_table_ddl, r"\bv NUMERIC\[\]")

        p_shadow = generate_materialized_view(
            pg_schema,
            "CREATE VIEW v_shadow AS "
            "WITH u AS (SELECT id, txt FROM a UNION ALL SELECT id, txt FROM b) "
            "SELECT id, txt FROM (SELECT id, COUNT(*) AS txt FROM u GROUP BY id) AS s;",
            dialect="postgres:18",
        )
        self.assertRegex(p_shadow.backing_table_ddl, r"\btxt BIGINT\b")

        #    (d) Asymmetric Tier 3 SELECT col UNION SELECT * widens symmetrically.
        p_star_asym = generate_materialized_view(
            star_schema,
            "CREATE VIEW v_star_asym AS SELECT id, arr, dt FROM s1 UNION SELECT * FROM s2;",
            dialect="postgres:18",
        )
        self.assertRegex(p_star_asym.backing_table_ddl, r"\barr BIGINT\[\]")
        self.assertRegex(p_star_asym.backing_table_ddl, r"\bdt TIMESTAMP\b")

        #    (e) Explicit COLLATE overrides implicit collation; collatable custom domains keep COLLATE;
        #        BIT + BIT(1) keeps BIT(1); TIMESTAMP(2) + NULL drops typmod.
        extra_schema = (
            'CREATE TABLE e1 (id INT PRIMARY KEY, t_c TEXT COLLATE "C", nm NAME, b BIT, d_c my_dom COLLATE "C", ts2 TIMESTAMP(2) WITHOUT TIME ZONE);'
            "CREATE TABLE e2 (id INT PRIMARY KEY, txt TEXT, b1 BIT(1), d_c my_dom COLLATE \"C\");"
        )
        p_extra = generate_materialized_view(
            extra_schema,
            'CREATE VIEW v_extra AS '
            'SELECT id, t_c AS c_exp, nm AS nm_exp, b AS b_one, d_c, ts2 AS ts_null FROM e1 '
            'UNION ALL '
            'SELECT id, txt COLLATE "POSIX", txt COLLATE "POSIX", b1, d_c, NULL FROM e2;',
            dialect="postgres:18",
        )
        self.assertRegex(p_extra.backing_table_ddl, r'\bc_exp TEXT COLLATE "POSIX"')
        self.assertRegex(p_extra.backing_table_ddl, r'\bnm_exp NAME COLLATE "POSIX"')
        self.assertRegex(p_extra.backing_table_ddl, r"\bb_one BIT(?:\(1\))?(?=[,\s\)])")
        self.assertRegex(p_extra.backing_table_ddl, r'\bd_c my_dom COLLATE "C"')
        self.assertRegex(p_extra.backing_table_ddl, r"\bts_null TIMESTAMP(?=[,\s\)])")

        #    (f) Incompatible PostgreSQL UNION / UNION ALL mixes fail closed offline.
        for bad_sql in (
            "CREATE VIEW v_bad1 AS SELECT txt AS v FROM a UNION ALL SELECT ai4 FROM a;",
            "CREATE VIEW v_bad2 AS SELECT ai4 AS v FROM a UNION ALL SELECT x FROM a;",
            "CREATE VIEW v_bad3 AS SELECT txt AS v FROM a UNION ALL SELECT x FROM a;",
            "CREATE VIEW v_bad4 AS SELECT ai4 AS v FROM a UNION ALL SELECT atxt FROM a;",
        ):
            with self.assertRaises(UnsupportedMaterializedViewError):
                generate_materialized_view(pg_schema, bad_sql, dialect="postgres:18")

    @engine_independent
    def test_postgres_set_operation_quantifiers_nested_collation_and_arm_chain_offline(self) -> None:
        schema = (
            'CREATE TABLE a (id INT PRIMARY KEY, s TEXT, i INT, r REAL, d DOUBLE PRECISION, n BIGINT);'
            'CREATE TABLE b (id DOUBLE PRECISION PRIMARY KEY, s TEXT COLLATE "C", n DOUBLE PRECISION);'
        )
        # An ALL / DISTINCT quantifier must not hide the second arm's types from Tier 3 widening.
        for op in ("EXCEPT ALL", "INTERSECT ALL", "EXCEPT DISTINCT", "UNION DISTINCT"):
            with self.subTest(op=op):
                plan = generate_materialized_view(
                    schema,
                    f"CREATE VIEW v_q AS SELECT id, n FROM a {op} SELECT id, n FROM b;",
                    dialect="postgres:18",
                )
                self.assertRegex(plan.backing_table_ddl, r"\bid DOUBLE PRECISION\b")
                self.assertRegex(plan.backing_table_ddl, r"\bn DOUBLE PRECISION\b")
        plan_star = generate_materialized_view(
            "CREATE TABLE a (id BIGINT PRIMARY KEY); CREATE TABLE b (id DOUBLE PRECISION PRIMARY KEY);",
            "CREATE VIEW v_qs AS SELECT * FROM a EXCEPT ALL SELECT * FROM b;",
            dialect="postgres:18",
        )
        self.assertRegex(plan_star.backing_table_ddl, r"\bid DOUBLE PRECISION\b")

        # An explicit COLLATE below a string function wins over the other arm's implicit collation.
        plan_c = generate_materialized_view(
            schema,
            'CREATE VIEW v_c AS SELECT lower(s COLLATE "POSIX") AS v FROM a UNION ALL SELECT s FROM b;',
            dialect="postgres:18",
        )
        self.assertRegex(plan_c.backing_table_ddl, r'\bv TEXT COLLATE "POSIX"')

        # PostgreSQL converts arms pairwise (INTEGER -> REAL -> DOUBLE PRECISION): refused, not modelled.
        for op in ("UNION", "UNION ALL"):
            with self.subTest(chain=op), self.assertRaises(UnsupportedMaterializedViewError):
                generate_materialized_view(
                    schema,
                    f"CREATE VIEW v_ch AS SELECT i AS v FROM a {op} SELECT r FROM a {op} SELECT d FROM a;",
                    dialect="postgres:18",
                )

    def test_native_postgres_cross_branch_union_array_and_scalar_widening(self) -> None:
        import os

        dsn = os.environ.get("POSTGRES_DSN")
        if not dsn:
            self.skipTest("POSTGRES_DSN not set")
        tag = f"uwide_{uuid.uuid4().hex[:8]}"
        ta, tb, ts1, ts2, tcol = f"ua_{tag}", f"ub_{tag}", f"us1_{tag}", f"us2_{tag}", f"uc_{tag}"
        tcol2 = f"uc2_{tag}"
        conn = _connect(Dialect.POSTGRES, dsn)
        cur = conn.cursor()
        mv_names: List[str] = []
        lv_names: List[str] = []
        try:
            cur.execute("SELECT VERSION()")
            ver_row = cur.fetchone()
            self.assertIsNotNone(ver_row)
            assert ver_row is not None
            self.assertIn("PostgreSQL", str(ver_row[0]))

            cur.execute(
                f"CREATE TABLE {ta} ("
                "  id INT PRIMARY KEY, "
                "  x SMALLINT, "
                "  ai2 SMALLINT[], "
                "  ai2_2d SMALLINT[][], "
                "  ai4 INT[], "
                "  avc5 VARCHAR(5)[], "
                "  ach4 CHAR(4)[], "
                "  atxt TEXT[], "
                '  at_c TEXT[] COLLATE "C", '
                "  ab4 BIT(4)[], "
                "  avb VARBIT(8)[], "
                "  ad DATE[], "
                "  ats2 TIMESTAMP(2) WITH TIME ZONE[], "
                "  atm2 TIME(2) WITH TIME ZONE[], "
                "  aiv2 INTERVAL(2)[], "
                "  acidr CIDR[], "
                "  vc5 VARCHAR(5), "
                "  ch4 CHAR(4), "
                "  txt TEXT, "
                '  t_c TEXT COLLATE "C", '
                "  b4 BIT(4), "
                "  vb VARBIT(8), "
                "  d DATE, "
                "  ts2 TIMESTAMP(2) WITHOUT TIME ZONE, "
                "  tm2 TIME(2) WITHOUT TIME ZONE, "
                "  iv2 INTERVAL(2), "
                "  num NUMERIC(6, 2), "
                "  cidr_c CIDR"
                ")"
            )
            cur.execute(
                f"CREATE TABLE {tb} ("
                "  id INT PRIMARY KEY, "
                "  y BIGINT, "
                "  ai8 BIGINT[], "
                "  anum NUMERIC(10, 2)[], "
                "  af4 REAL[], "
                "  avc20 VARCHAR(20)[], "
                "  atxt TEXT[], "
                "  anm NAME[], "
                "  ab8 BIT(8)[], "
                "  avb VARBIT[], "
                "  atstz4 TIMESTAMP(4) WITH TIME ZONE[], "
                "  atmtz4 TIME(4) WITH TIME ZONE[], "
                "  aiv4 INTERVAL(4)[], "
                "  ainet INET[], "
                "  vc20 VARCHAR(20), "
                "  txt TEXT, "
                "  nm NAME, "
                "  b8 BIT(8), "
                "  vb VARBIT, "
                "  ts4 TIMESTAMP(4) WITHOUT TIME ZONE, "
                "  tstz4 TIMESTAMP(4) WITH TIME ZONE, "
                "  tmtz4 TIME(4) WITH TIME ZONE, "
                "  iv4 INTERVAL(4), "
                "  inet_c INET"
                ")"
            )
            cur.execute(f"CREATE TABLE {ts1} (id INT PRIMARY KEY, arr SMALLINT[][], dt DATE)")
            cur.execute(f"CREATE TABLE {ts2} (id INT PRIMARY KEY, arr BIGINT[], dt TIMESTAMP)")
            cur.execute(f'CREATE TABLE {tcol} (id INT PRIMARY KEY, c TEXT COLLATE "C", name NAME, x INT)')
            cur.execute(f"CREATE TABLE {tcol2} (id INT PRIMARY KEY, c TEXT, name VARCHAR(20), y BIGINT)")

            cur.execute(
                f"INSERT INTO {ta} VALUES ("
                "  1, 10, ARRAY[1, 2]::smallint[], ARRAY[ARRAY[1, 2]]::smallint[][], ARRAY[1, 2], "
                "  ARRAY['hi']::varchar(5)[], ARRAY['ab']::char(4)[], ARRAY['t1'], ARRAY['c1'], "
                "  ARRAY[B'1010'], ARRAY[B'101'], ARRAY[DATE '2026-01-01'], "
                "  ARRAY[TIMESTAMPTZ '2026-01-01 00:00:00.12+00'], ARRAY[TIMETZ '12:30:00.12+00'], "
                "  ARRAY[INTERVAL '1 hour'], "
                "  ARRAY['10.0.0.0/8'::cidr], 'ab', 'ab', 't1', 'c1', "
                "  B'1010', B'101', DATE '2026-01-01', TIMESTAMP '2026-01-01 00:00:00', "
                "  TIME '12:30:00.12', INTERVAL '1 hour', 12.34, '10.0.0.0/8'::cidr"
                "), ("
                "  2, 20, ARRAY[3, 4]::smallint[], ARRAY[ARRAY[3, 4]]::smallint[][], ARRAY[5, 6], "
                "  NULL, ARRAY['cd']::char(4)[], ARRAY['t2'], ARRAY['c2'], "
                "  ARRAY[B'0101'], ARRAY[B'11'], ARRAY[DATE '2026-02-02'], "
                "  ARRAY[TIMESTAMPTZ '2026-02-02 01:02:03.45+00'], ARRAY[TIMETZ '08:00:00+00'], "
                "  ARRAY[INTERVAL '2 hours'], "
                "  ARRAY['172.16.0.0/12'::cidr], 'xy', 'xy', 't2', 'c2', "
                "  B'0101', B'11', DATE '2026-02-02', TIMESTAMP '2026-02-02 00:00:00', "
                "  TIME '08:00:00', INTERVAL '2 hours', 56.78, '172.16.0.0/12'::cidr"
                ")"
            )
            cur.execute(
                f"INSERT INTO {tb} VALUES ("
                "  1, 5000000000, ARRAY[1, 2]::bigint[], ARRAY[1.00, 2.00]::numeric(10,2)[], ARRAY[1.5]::real[], "
                "  ARRAY['ab  ']::varchar(20)[], ARRAY['t1'], ARRAY['n1']::name[], "
                "  ARRAY[B'10101010'], ARRAY[B'10101010'], "
                "  ARRAY[TIMESTAMPTZ '2026-01-01 00:00:00+00'], ARRAY[TIMETZ '12:30:00+00'], "
                "  ARRAY[INTERVAL '30 minutes'], "
                "  ARRAY['10.0.0.0/8'::inet], 'ab  ', 't1', 'n1'::name, "
                "  B'10101010', B'10101010', TIMESTAMP '2026-01-01 00:00:00', "
                "  TIMESTAMPTZ '2026-01-01 00:00:00+00', TIMETZ '12:30:00+00', INTERVAL '30 minutes', '10.0.0.0/8'::inet"
                "), ("
                "  2, 6000000000, ARRAY[9000000000, 10]::bigint[], ARRAY[7.25, 8.50]::numeric(10,2)[], ARRAY[2.5]::real[], "
                "  ARRAY['longervalue']::varchar(20)[], ARRAY['t3'], ARRAY['n2']::name[], "
                "  ARRAY[B'11110000'], ARRAY[B'11110000'], "
                "  ARRAY[TIMESTAMPTZ '2026-03-03 00:00:00+00'], ARRAY[TIMETZ '09:15:00+00'], "
                "  ARRAY[INTERVAL '45 minutes'], "
                "  ARRAY['192.168.1.5/24'::inet], 'zz', 't3', 'n2'::name, "
                "  B'11110000', B'11110000', TIMESTAMP '2026-03-03 00:00:00', "
                "  TIMESTAMPTZ '2026-03-03 00:00:00+00', TIMETZ '09:15:00+00', INTERVAL '45 minutes', '192.168.1.5/24'::inet"
                ")"
            )
            cur.execute(
                f"INSERT INTO {ts1} VALUES (1, ARRAY[ARRAY[1, 2]]::smallint[][], DATE '2026-01-01')"
            )
            cur.execute(
                f"INSERT INTO {ts2} VALUES (2, ARRAY[5000000000]::bigint[], TIMESTAMP '2026-04-04 00:00:00')"
            )
            cur.execute(f"INSERT INTO {tcol} VALUES (1, 'k1', 'n1'::name, 10)")
            cur.execute(f"INSERT INTO {tcol2} VALUES (1, 'k1', 'n1', 5000000000)")
            conn.commit()

            mgr = MaterializedViewManager(conn, dialect=Dialect.POSTGRES)
            specs = [
                (
                    "uall_all",
                    f"SELECT id, ai2_2d AS arr_dim, ai4 AS arr_num, ai4 AS arr_f4, ai4 AS arr_lit, "
                    f"  avc5 AS avc_lit, avc5 AS avc_null, atxt AS atxt_nm, avc5 AS avc_nm, "
                    f"  at_c AS at_coll, t_c AS t_coll, t_c AS t_exp_coll, "
                    f"  b4 AS b_b, ab4 AS ab_vb, avb AS avb_b, "
                    f"  ad AS ad_ts, ats2 AS ats_tz, atm2 AS atm_tz, ts2 AS ts_null, "
                    f"  iv2 AS iv_mix, aiv2 AS aiv_mix, "
                    f"  acidr AS anet, cidr_c AS net, vc5 AS vc_lit, num AS num_lit "
                    f"FROM {ta} "
                    f"UNION ALL "
                    f"SELECT id, ai8, anum, af4, '{{1,2}}', "
                    f"  '{{toolongfor5}}', NULL, anm, anm, "
                    f"  atxt, txt, txt COLLATE \"POSIX\", "
                    f"  b8, avb, ab8, "
                    f"  ARRAY[ts4], atstz4, atmtz4, NULL, "
                    f"  iv4, aiv4, "
                    f"  ainet, inet_c, 'longstring', '12345678.901' "
                    f"FROM {tb}",
                ),
                (
                    "un_arr_dim",
                    f"SELECT ai2_2d AS arr FROM {ta} UNION SELECT ai8 FROM {tb}",
                ),
                (
                    "un_arr_num",
                    f"SELECT ai4 AS arr FROM {ta} UNION SELECT anum FROM {tb}",
                ),
                (
                    "un_arr_lit",
                    f"SELECT ai4 AS arr FROM {ta} UNION SELECT '{{1,2}}' FROM {tb}",
                ),
                (
                    "un_date_ts",
                    f"SELECT d AS dt FROM {ta} UNION SELECT ts4 FROM {tb}",
                ),
                (
                    "un_ch_vc",
                    f"SELECT ch4 AS s FROM {ta} UNION SELECT vc20 FROM {tb}",
                ),
                (
                    "un_vc_ch",
                    f"SELECT vc20 AS s FROM {tb} UNION SELECT ch4 FROM {ta}",
                ),
                (
                    "un_net",
                    f"SELECT cidr_c AS net FROM {ta} UNION SELECT inet_c FROM {tb}",
                ),
                (
                    "un_coll",
                    f"SELECT t_c AS s FROM {ta} UNION SELECT txt FROM {tb}",
                ),
                (
                    "inter_mix",
                    f"SELECT d AS dt, ai2 AS arr FROM {ta} INTERSECT SELECT ts4, ai8 FROM {tb}",
                ),
                (
                    "inter_num_bp_arr",
                    f"SELECT ai4 AS arr, ach4 AS s FROM {ta} INTERSECT SELECT anum, avc20 FROM {tb}",
                ),
                (
                    "except_num_bp",
                    f"SELECT ai4 AS arr, ch4 AS s FROM {ta} EXCEPT SELECT anum, vc20 FROM {tb}",
                ),
                (
                    "except_lit",
                    f"SELECT ai4 AS arr FROM {ta} EXCEPT SELECT '{{1,2}}' FROM {tb}",
                ),
                (
                    "uagg_arr",
                    f"WITH u AS ("
                    f"  SELECT ai2 AS g, ai2 AS a, x FROM {ta} "
                    f"  UNION ALL "
                    f"  SELECT ai8 AS g, ai8 AS a, y FROM {tb}"
                    f") SELECT g, COUNT(*) AS cnt, SUM(x) AS sx, MIN(a) AS mna, MAX(a) AS mxa FROM u GROUP BY g",
                ),
                (
                    "uagg_dt_null",
                    f"WITH u AS ("
                    f"  SELECT d AS g, x FROM {ta} "
                    f"  UNION ALL "
                    f"  SELECT ts4 AS g, NULL AS x FROM {tb}"
                    f") SELECT g, COUNT(*) AS cnt, SUM(x) AS sx FROM u GROUP BY g",
                ),
                (
                    "uagg_col_hit",
                    f"WITH u AS ("
                    f"  SELECT c AS g, name AS nm, x FROM {tcol} "
                    f"  UNION ALL "
                    f"  SELECT c, name, y FROM {tcol2}"
                    f") SELECT g, nm, SUM(x) AS sx FROM u GROUP BY g, nm",
                ),
                (
                    "rec_cte",
                    f"WITH RECURSIVE r(id, depth) AS ("
                    f"  SELECT id, 0 FROM {tcol} "
                    f"  UNION ALL "
                    f"  SELECT id, depth + 1 FROM r WHERE depth < 2"
                    f") SELECT id, depth FROM r",
                ),
                (
                    "cte_sub",
                    f"WITH u AS ("
                    f"  SELECT id, ai2_2d AS arr, b4 AS bt FROM {ta} "
                    f"  UNION ALL "
                    f"  SELECT id, ai8 AS arr, b8 AS bt FROM {tb}"
                    f") SELECT id, arr, bt FROM u ORDER BY id, arr",
                ),
                (
                    "derived_sub",
                    f"SELECT id, arr FROM ("
                    f"  SELECT id, ai2_2d AS arr FROM {ta} "
                    f"  UNION ALL "
                    f"  SELECT id, ai8 AS arr FROM {tb}"
                    f") AS sub ORDER BY id, arr",
                ),
                (
                    "star_u",
                    f"SELECT * FROM {ts1} UNION SELECT * FROM {ts2}",
                ),
                (
                    "star_asym",
                    f"SELECT id, arr, dt FROM {ts1} UNION SELECT * FROM {ts2}",
                ),
                # ALL / DISTINCT quantifiers on Tier 3 `SELECT *` set operations must not hide
                # the second arm's column types from the widening.
                ("star_except_all", f"SELECT * FROM {ts1} EXCEPT ALL SELECT * FROM {ts2}"),
                ("star_intersect_all", f"SELECT * FROM {ts1} INTERSECT ALL SELECT * FROM {ts2}"),
                ("star_union_distinct", f"SELECT * FROM {ts1} UNION DISTINCT SELECT * FROM {ts2}"),
                # An explicit COLLATE below a string function still wins over the other arm's
                # implicit non-default collation.
                ("lower_explicit_collate", f'SELECT lower(c COLLATE "POSIX") AS v FROM {tcol2} UNION ALL SELECT c FROM {tcol}'),
            ]
            pairs = []
            for label, sel in specs:
                mv, lv = f"mv_{label}_{tag}", f"lv_{label}_{tag}"
                mgr.register_view(f"CREATE VIEW {mv} AS {sel};")
                conn.commit()
                mv_names.append(mv)
                cur.execute(f"CREATE VIEW {lv} AS {sel}")
                conn.commit()
                lv_names.append(lv)
                pairs.append((label, mv, lv))

            def _pg_view_attr_sig(view_name: str) -> List[Tuple[str, str, int, int, str]]:
                cur.execute(
                    "SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod), "
                    "       a.atttypid::int, a.atttypmod::int, COALESCE(co.collname, '-') "
                    "FROM pg_catalog.pg_attribute a "
                    "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
                    "LEFT JOIN pg_catalog.pg_collation co ON co.oid = a.attcollation "
                    "WHERE c.relname = %s AND pg_catalog.pg_table_is_visible(c.oid) "
                    "  AND a.attnum > 0 AND NOT a.attisdropped "
                    "ORDER BY a.attnum",
                    (view_name,),
                )
                return [(str(r[0]), str(r[1]), int(r[2]), int(r[3]), str(r[4])) for r in cur.fetchall()]

            def check(step: str) -> None:
                for label, mv, lv in pairs:
                    cur.execute(f"SELECT * FROM {mv}")
                    got = sorted((tuple(_exact_deep(v) for v in r) for r in cur.fetchall()), key=repr)
                    da = _description(cur)
                    cur.execute(f"SELECT * FROM {lv}")
                    exp = sorted((tuple(_exact_deep(v) for v in r) for r in cur.fetchall()), key=repr)
                    db = _description(cur)
                    mv_sig = _pg_view_attr_sig(mv)
                    lv_sig = _pg_view_attr_sig(lv)
                    conn.commit()
                    self.assertEqual(got, exp, f"PG {label} {step}: {got} != {exp}")
                    self.assertEqual(_metadata_mismatches(Dialect.POSTGRES, da, db), [], f"PG {label} {step} description")
                    self.assertEqual(mv_sig, lv_sig, f"PG {label} {step} pg_attribute type/mod/collation")

            check("initial")

            # Mutate across INSERT, UPDATE, and DELETE on all tables (including overlapping
            # widened keys, array scale changes, trailing spaces, CIDR/INET, INTERVAL, and NULLs).
            cur.execute(
                f"INSERT INTO {ta} VALUES ("
                "  3, 30, ARRAY[9000, 10]::smallint[], ARRAY[ARRAY[9, 10]]::smallint[][], ARRAY[7, 8], "
                "  ARRAY['ok']::varchar(5)[], ARRAY['zz']::char(4)[], ARRAY['t3'], ARRAY['c3'], "
                "  ARRAY[B'1100'], ARRAY[B'1'], ARRAY[DATE '2026-03-03'], "
                "  ARRAY[TIMESTAMP '2026-03-03 00:00:00'], ARRAY[TIME '09:15:00'], "
                "  ARRAY[INTERVAL '15 minutes'], "
                "  ARRAY['10.0.0.0/8'::cidr], 'zz', 'zz', 't3', 'c3', "
                "  B'1100', B'1', DATE '2026-03-03', TIMESTAMP '2026-03-03 00:00:00', "
                "  TIME '09:15:00', INTERVAL '15 minutes', 99.99, '10.0.0.0/8'::cidr"
                ")"
            )
            cur.execute(
                f"UPDATE {tb} SET ai8 = ARRAY[3, 4]::bigint[], anum = ARRAY[5.00, 6.00]::numeric(10,2)[], "
                "  avc20 = ARRAY['cd  ']::varchar(20)[], "
                "  ts4 = TIMESTAMP '2026-02-02 00:00:00', vc20 = 'cd  ', inet_c = '172.16.0.0/12'::inet "
                "WHERE id = 2"
            )
            cur.execute(f"DELETE FROM {ta} WHERE id = 1")
            cur.execute(f"DELETE FROM {tb} WHERE id = 1")
            cur.execute(f"INSERT INTO {ts1} VALUES (3, ARRAY[ARRAY[5, 6]]::smallint[][], DATE '2026-05-05')")
            cur.execute(f"DELETE FROM {ts2} WHERE id = 2")
            cur.execute(f"INSERT INTO {tcol} VALUES (2, 'k2', 'n2'::name, 20)")
            cur.execute(f"UPDATE {tcol2} SET c = 'k2', name = 'n2', y = 7000000000 WHERE id = 1")
            conn.commit()
            check("after_dml")

            # Negative fail-closed checks: mixing typed array with typed scalar or incompatible
            # scalar categories in UNION / UNION ALL must fail cleanly and roll back.
            for idx, bad_sel in enumerate((
                f"SELECT ai4 AS v FROM {ta} UNION SELECT x FROM {ta}",
                f"SELECT txt AS v FROM {ta} UNION ALL SELECT ai4 FROM {ta}",
                f"SELECT txt AS v FROM {ta} UNION ALL SELECT x FROM {ta}",
                # PostgreSQL pairs arms left to right (int -> REAL -> DOUBLE PRECISION): refused, not
                # silently mis-converted (16777217 would survive instead of becoming 16777216).
                f"SELECT x::int AS v FROM {ta} UNION SELECT x::real FROM {ta} UNION SELECT x::float8 FROM {ta}",
                f"SELECT x::int AS v FROM {ta} UNION ALL SELECT x::real FROM {ta} UNION ALL SELECT x::float8 FROM {ta}",
                # Mixing timezone-naive DATE/TIMESTAMP/TIME with timezone-aware TIMESTAMPTZ/TIMETZ
                # performs PostgreSQL's STABLE session-TimeZone coercion and must be refused.
                f"SELECT d AS dt FROM {ta} UNION SELECT tstz4 FROM {tb}",
                f"SELECT tm2 AS tm FROM {ta} UNION ALL SELECT tmtz4 FROM {tb}",
            )):
                bad_mv = f"mv_bad_u_{idx}_{tag}"
                with self.assertRaises(UnsupportedMaterializedViewError, msg=bad_sel):
                    mgr.register_view(f"CREATE VIEW {bad_mv} AS {bad_sel};")
                conn.rollback()
                cur.execute(
                    "SELECT 1 FROM pg_catalog.pg_class WHERE relname = %s AND pg_catalog.pg_table_is_visible(oid)",
                    (bad_mv,),
                )
                self.assertIsNone(cur.fetchone(), f"Failed registration {bad_mv} must roll back cleanly")
                conn.rollback()  # end the catalog read's transaction before the next registration
        finally:
            conn.rollback()
            for mv in mv_names:
                try:
                    MaterializedViewManager(conn, dialect=Dialect.POSTGRES).drop_view(mv)
                except Exception:
                    conn.rollback()
            for lv in lv_names:
                cur.execute(f"DROP VIEW IF EXISTS {lv} CASCADE")
            for tbl in (ta, tb, ts1, ts2, tcol, tcol2):
                cur.execute(f"DROP TABLE IF EXISTS {tbl} CASCADE")
            conn.commit()
            conn.close()

    _TREE_SCHEMA = (
        "CREATE TABLE a (id INT PRIMARY KEY, s TEXT, i4 INT, i2 SMALLINT, r REAL, d DOUBLE PRECISION, n BIGINT, "
        "nu NUMERIC(6,2), ci CITEXT, arrt TEXT[], e TEXT, c TEXT COLLATE \"C\", vc VARCHAR(5), ach CHAR(4)[], aci CITEXT[]);"
        "CREATE TABLE b (id INT PRIMARY KEY, z TEXT COLLATE \"POSIX\", e TEXT);"
    )
    # (view body, accepted?) -- accepted iff no arm reaches the final type through a lossy REAL pair.
    _TREE_VIEWS = [
        # right-nested / parenthesised forms: the inner set operation is itself an operand, so its
        # (DOUBLE PRECISION) result type is what the left arm joins; only a REAL pair that
        # contains the exact arm is lossy.
        ("SELECT i4 AS v FROM a UNION ALL (SELECT r FROM a UNION ALL SELECT d FROM a)", True),
        ("SELECT i4 AS v FROM a UNION (SELECT r FROM a UNION ALL SELECT d FROM a)", True),
        ("SELECT i4 AS v FROM a INTERSECT (SELECT r FROM a UNION ALL SELECT d FROM a)", True),
        ("SELECT n AS v FROM a UNION ALL (SELECT r FROM a UNION ALL SELECT d FROM a)", True),
        ("SELECT nu AS v FROM a UNION ALL (SELECT r FROM a UNION ALL SELECT d FROM a)", True),
        ("SELECT i2 AS v FROM a UNION ALL (SELECT r FROM a UNION ALL SELECT d FROM a)", True),
        ("SELECT i4 AS v FROM a UNION ALL (SELECT d FROM a UNION ALL SELECT r FROM a)", True),
        ("SELECT r AS v FROM a UNION ALL (SELECT i4 FROM a UNION ALL SELECT d FROM a)", True),
        ("SELECT d AS v FROM a UNION ALL (SELECT r FROM a UNION ALL SELECT i4 FROM a)", False),
        ("SELECT d AS v FROM a UNION ALL (SELECT i4 FROM a UNION ALL SELECT r FROM a)", False),
        ("SELECT d AS v FROM a UNION (SELECT r FROM a INTERSECT SELECT n FROM a)", False),
        # flat left-to-right chains
        ("SELECT i4 AS v FROM a UNION ALL SELECT r FROM a UNION ALL SELECT d FROM a", False),
        ("SELECT i4 AS v FROM a UNION SELECT r FROM a UNION SELECT d FROM a", False),
        ("SELECT d AS v FROM a UNION ALL SELECT i4 FROM a UNION ALL SELECT r FROM a", True),
        ("SELECT r AS v FROM a UNION ALL SELECT d FROM a UNION ALL SELECT i4 FROM a", True),
        ("SELECT i4 AS v FROM a UNION ALL SELECT d FROM a UNION ALL SELECT r FROM a UNION ALL SELECT i2 FROM a", True),
        ("SELECT i2 AS v FROM a UNION ALL SELECT r FROM a UNION ALL SELECT d FROM a", True),
        ("SELECT max(v) AS m FROM (SELECT d AS v FROM a UNION ALL SELECT i4 FROM a UNION ALL SELECT r FROM a) q", True),
        ("SELECT max(v) AS m FROM (SELECT i4 AS v FROM a UNION ALL SELECT r FROM a UNION ALL SELECT d FROM a) q", False),
        ("SELECT d AS v FROM a UNION ALL SELECT i4 FROM a UNION ALL SELECT r FROM a ORDER BY 1", True),
    ]

    # A CTE / derived-table OUTPUT column may carry the name of a base-table column of another type:
    # the arm is typed through the relation's own scope (DOUBLE PRECISION here), never from the table.
    _SHADOW_VIEWS = [
        "WITH u AS (SELECT d AS i2 FROM a) SELECT i4 AS w FROM a UNION ALL SELECT i2 FROM u",
        "WITH u AS (SELECT d AS i2 FROM a) SELECT i4 AS w FROM a UNION ALL SELECT u.i2 FROM u",
        "SELECT i4 AS w FROM a UNION ALL SELECT x.i2 FROM (SELECT d AS i2 FROM a) x",
        "SELECT i4 AS w FROM a UNION ALL SELECT i2 FROM (SELECT d AS i2 FROM a) x",
        "WITH u AS (SELECT d + 1 AS i2 FROM a) SELECT i4 AS w FROM a UNION ALL SELECT i2 FROM u",
        "WITH u AS (SELECT d AS i2, id AS uid FROM a) SELECT i4 AS w FROM a UNION ALL SELECT u.i2 FROM u JOIN a p ON p.id = u.uid",
        "WITH u AS (SELECT d AS i2 FROM a) SELECT i2 AS w FROM u UNION ALL SELECT i4 FROM a",
    ]

    @engine_independent
    def test_postgres_set_operation_pairwise_tree_type_resolution_offline(self) -> None:
        """PostgreSQL resolves set-operation column types pairwise over the parse tree; only a
        lossy REAL intermediate (INTEGER/BIGINT/NUMERIC -> REAL -> DOUBLE PRECISION) is refused."""
        for body, accepted in self._TREE_VIEWS:
            with self.subTest(view=body):
                if accepted:
                    plan = generate_materialized_view(
                        self._TREE_SCHEMA, f"CREATE VIEW mv AS {body};", dialect="postgres:18"
                    )
                    if "max(v)" not in body:
                        self.assertRegex(plan.backing_table_ddl, r"\bv DOUBLE PRECISION\b")
                else:
                    with self.assertRaises(UnsupportedMaterializedViewError):
                        generate_materialized_view(
                            self._TREE_SCHEMA, f"CREATE VIEW mv AS {body};", dialect="postgres:18"
                        )
        for body in self._SHADOW_VIEWS:
            with self.subTest(shadow=body):
                plan = generate_materialized_view(
                    self._TREE_SCHEMA, f"CREATE VIEW mv AS {body};", dialect="postgres:18"
                )
                self.assertRegex(plan.backing_table_ddl, r"\bw DOUBLE PRECISION\b")
        # The accepted nested form widens to the final type of the tree (DOUBLE PRECISION), not the
        # first nested SELECT's REAL.
        plan = generate_materialized_view(
            self._TREE_SCHEMA,
            "CREATE VIEW mv AS SELECT i2 AS v FROM a UNION ALL (SELECT r FROM a UNION ALL SELECT d FROM a);",
            dialect="postgres:18",
        )
        self.assertRegex(plan.backing_table_ddl, r"\bv DOUBLE PRECISION\b")

    @engine_independent
    def test_postgres_array_scalar_inference_collation_and_unmodelled_arms_offline(self) -> None:
        schema = self._TREE_SCHEMA
        # Array-valued functions and ARRAY[] over an extension-typed column are arrays, so they
        # unify with array arms (no false "cannot mix array and scalar" refusal).
        for sel in (
            "SELECT ARRAY[s] AS v FROM a INTERSECT ALL SELECT string_to_array(e, 'b') FROM a",
            "SELECT arrt AS v FROM a UNION ALL SELECT ARRAY[ci] FROM a",
            "SELECT ARRAY[ci] AS v FROM a UNION ALL SELECT arrt FROM a",
        ):
            with self.subTest(sel=sel):
                plan = generate_materialized_view(schema, f"CREATE VIEW mv AS {sel};", dialect="postgres:18")
                self.assertRegex(plan.backing_table_ddl, r"\bv TEXT\[\]")
        # A function sqlglot does not model (regexp_split_to_array) as a de-duplicating set
        # operation arm: its type is not derived, and the server is asked only for the view's
        # output columns, not for an arm's, so it is refused (exact routing), offline and
        # natively (TODO.md: ask the server for set-operation types).
        with self.assertRaisesRegex(UnsupportedMaterializedViewError, "without asking the server"):
            generate_materialized_view(
                schema,
                "CREATE VIEW mv AS SELECT arrt AS v FROM a UNION SELECT regexp_split_to_array(e, 'b') FROM a;",
                dialect="postgres:18",
            )
        # citext only casts implicitly to text: any other string arm resolves to text.
        plan = generate_materialized_view(
            schema, "CREATE VIEW mv AS SELECT ci AS v FROM a UNION ALL SELECT s FROM a;", dialect="postgres:18"
        )
        self.assertRegex(plan.backing_table_ddl, r"\bv TEXT\b")
        # A numeric literal with an exponent is NUMERIC in PostgreSQL.
        for lit in ("1.5e0", "1e2", "2.5E-3"):
            plan = generate_materialized_view(
                schema, f"CREATE VIEW mv AS SELECT {lit} AS v FROM a;", dialect="postgres:18"
            )
            self.assertRegex(plan.backing_table_ddl, r"\bv NUMERIC\b", lit)
            plan = generate_materialized_view(
                schema, f"CREATE VIEW mv AS WITH u AS (SELECT id, {lit} AS v FROM a) SELECT id, v FROM u;", dialect="postgres:18"
            )
            self.assertRegex(plan.backing_table_ddl, r"\bv NUMERIC\b", f"derived {lit}")
            plan = generate_materialized_view(
                schema,
                f"CREATE VIEW mv AS WITH u AS (SELECT {lit} AS v FROM a UNION ALL SELECT 2.5 FROM a) SELECT v FROM u;",
                dialect="postgres:18",
            )
            self.assertRegex(plan.backing_table_ddl, r"\bv NUMERIC\b", f"cte union {lit}")
        # Arms whose result types the compiler does not model at all are refused, not guessed as TEXT.
        for sel in (
            "SELECT to_jsonb(s) AS v FROM a UNION ALL SELECT to_jsonb(e) FROM b",
            "SELECT e::bytea || '\\x00'::bytea AS v FROM a UNION ALL SELECT e::bytea || '\\x01'::bytea FROM b",
        ):
            with self.subTest(sel=sel), self.assertRaises(UnsupportedMaterializedViewError):
                generate_materialized_view(schema, f"CREATE VIEW mv AS {sel};", dialect="postgres:18")
        # An explicit cast has exactly its target type, modelled or not.
        plan = generate_materialized_view(
            schema,
            "CREATE VIEW mv AS SELECT e::bytea AS v FROM a UNION ALL SELECT e::bytea FROM b;",
            dialect="postgres:18",
        )
        self.assertRegex(plan.backing_table_ddl, r"\bv BYTEA\b")
        # ...while known text-valued expressions keep working.
        for sel in (
            "SELECT s || 'x' AS v FROM a UNION ALL SELECT e || 'y' FROM b",
            "SELECT md5(s) AS v FROM a UNION ALL SELECT md5(e) FROM b",
        ):
            with self.subTest(sel=sel):
                generate_materialized_view(schema, f"CREATE VIEW mv AS {sel};", dialect="postgres:18")
        # An explicit COLLATE names a collation, never a column: the set-operation trigger bodies must
        # not qualify it as a record field (`__mv_d.c COLLATE __mv_d.c`).
        plan = generate_materialized_view(
            schema,
            'CREATE VIEW mv AS SELECT c COLLATE "C" AS v FROM a UNION SELECT z FROM b;',
            dialect="postgres:18",
        )
        trigger_sql = "\n".join(str(t) for t in plan.trigger_ddls)
        self.assertNotRegex(trigger_sql, r"COLLATE\s+__mv_d\.")
        self.assertRegex(trigger_sql, r'__mv_d\.c COLLATE "C"')
        # citext with char(n)/varchar (scalar or array) resolves to the other arm's type, not text: refused.
        for sel in (
            "SELECT ci AS v FROM a UNION ALL SELECT vc FROM a",
            "SELECT vc AS v FROM a UNION SELECT ci FROM a",
            "SELECT ach AS v FROM a UNION ALL (SELECT aci FROM a UNION ALL SELECT arrt FROM a)",
        ):
            with self.subTest(sel=sel), self.assertRaises(UnsupportedMaterializedViewError):
                generate_materialized_view(schema, f"CREATE VIEW mv AS {sel};", dialect="postgres:18")
        # An unmodelled arm named in a refusal is reported as assumed text, not as a bogus type.
        with self.assertRaisesRegex(UnsupportedMaterializedViewError, r"could not be inferred"):
            generate_materialized_view(
                "CREATE TABLE a (id INT PRIMARY KEY, iv INTERVAL, i4 INT);",
                "CREATE VIEW mv AS SELECT iv * 2 AS v FROM a UNION ALL SELECT i4 FROM a;",
                dialect="postgres:18",
            )
        # Clear refusals instead of raw parse/driver errors.
        for sel in (
            "(SELECT i4 AS v FROM a UNION ALL SELECT r FROM a) UNION ALL SELECT d FROM a",
            "SELECT * FROM (SELECT i4 AS x FROM a UNION SELECT i2 FROM a) q",
            "WITH u AS (SELECT i4 AS x FROM a UNION SELECT i2 FROM a) SELECT * FROM u",
            "SELECT p.id, x.* FROM a p LEFT JOIN (SELECT s AS v0 FROM a UNION SELECT e FROM b) x ON x.v0 = p.s",
        ):
            with self.subTest(sel=sel), self.assertRaises(UnsupportedMaterializedViewError):
                generate_materialized_view(schema, f"CREATE VIEW mv AS {sel};", dialect="postgres:18")

    def test_native_postgres_set_operation_tree_types_arrays_and_collate(self) -> None:
        """Native: every accepted view is compared with the live view (values bit-for-bit, pg_attribute
        type/typmod/collation) after population and DML; refused views leave nothing behind."""
        import os
        import re

        dsn = os.environ.get("POSTGRES_DSN")
        if not dsn:
            self.skipTest("POSTGRES_DSN not set")
        tag = f"utree_{uuid.uuid4().hex[:8]}"
        ta, tb = f"a_{tag}", f"b_{tag}"
        conn = _connect(Dialect.POSTGRES, dsn)
        cur = conn.cursor()
        mv_names: List[str] = []
        lv_names: List[str] = []
        created_citext = False
        try:
            cur.execute("SELECT VERSION()")
            ver_row = cur.fetchone()
            assert ver_row is not None
            self.assertIn("PostgreSQL", str(ver_row[0]))
            cur.execute("SELECT 1 FROM pg_catalog.pg_extension WHERE extname = 'citext'")
            had_citext = cur.fetchone() is not None
            try:
                cur.execute("CREATE EXTENSION IF NOT EXISTS citext")
                conn.commit()
                ci_type = "CITEXT"
                created_citext = not had_citext
            except Exception:
                conn.rollback()
                ci_type = "TEXT"
            cur.execute(
                f"CREATE TABLE {ta} (id INT PRIMARY KEY, s TEXT, i4 INT, i2 SMALLINT, r REAL, d DOUBLE PRECISION, "
                f'n BIGINT, nu NUMERIC(6,2), ci {ci_type}, arrt TEXT[], e TEXT, c TEXT COLLATE "C", vc VARCHAR(5))'
            )
            cur.execute(f'CREATE TABLE {tb} (id INT PRIMARY KEY, z TEXT COLLATE "POSIX", e TEXT)')
            cur.execute(
                f"INSERT INTO {ta} VALUES "
                "(1,'a',16777217,3,1.5,2.25,16777217,12.34,'Ab',ARRAY['x','y'],'xbyb','Y'),"
                "(2,'b',5,4,16777217,3e10,9007199254740993,1.00,'cd',ARRAY['z'],'q','z')"
            )
            cur.execute(f"INSERT INTO {tb} VALUES (1,'Z','abc'),(2,'a','b')")
            conn.commit()

            def sub(body: str) -> str:
                return re.sub(r"\b(FROM|JOIN) a\b", rf"\1 {ta}", re.sub(r"\b(FROM|JOIN) b\b", rf"\1 {tb}", body))

            accepted = [sub(b) for b, ok in self._TREE_VIEWS if ok]
            accepted += [sub(b) for b in self._SHADOW_VIEWS]
            accepted += [
                sub(b)
                for b in (
                    "SELECT ARRAY[s] AS v FROM a INTERSECT ALL SELECT string_to_array(e, 'b') FROM a",
                    "SELECT arrt AS v FROM a UNION ALL SELECT ARRAY[ci] FROM a",
                    "SELECT ARRAY[ci] AS v FROM a UNION ALL SELECT arrt FROM a",
                    "SELECT ci AS v FROM a UNION ALL SELECT s FROM a",
                    "SELECT s AS v FROM a UNION ALL SELECT ci FROM a",
                    "SELECT 1.5e0 AS v FROM a",
                    'SELECT c COLLATE "C" AS v FROM a UNION SELECT z FROM b',
                    'SELECT c COLLATE "C" AS v FROM a UNION ALL SELECT z FROM b',
                    "SELECT s || 'x' AS v FROM a UNION ALL SELECT e || 'y' FROM b",
                )
            ]
            refused = [sub(b) for b, ok in self._TREE_VIEWS if not ok] + [
                sub("SELECT to_jsonb(s) AS v FROM a UNION ALL SELECT to_jsonb(e) FROM b"),
                sub("(SELECT i4 AS v FROM a UNION ALL SELECT r FROM a) UNION ALL SELECT d FROM a"),
                sub("SELECT arrt AS v FROM a UNION SELECT regexp_split_to_array(e, 'b') FROM a"),
            ]
            refused.append(sub("SELECT p.id, x.* FROM a p LEFT JOIN (SELECT s AS v0 FROM a UNION SELECT e FROM b) x ON x.v0 = p.s"))
            if ci_type == "CITEXT":
                refused.append(sub("SELECT ci AS v FROM a UNION ALL SELECT vc FROM a"))
            if ci_type != "CITEXT":
                accepted = [v for v in accepted if "ci" not in v.replace("nu", "")]
            # citext defines the aggregate max(citext), so MAX is overloaded by a user-defined
            # aggregate: the catalog classification routes every max() view to the exact full
            # refresh of the original query (UNCLASSIFIED_FUNCTION_FULL_REFRESH), whose column
            # type is the server-reported one. PostgreSQL itself then evaluates the lossy REAL
            # chain, so the refusal (which guards the incremental casts) does not apply.
            shadowed_max = [v for v in refused if "max(v)" in v] if ci_type == "CITEXT" else []
            self.assertEqual(len(shadowed_max), 1 if ci_type == "CITEXT" else 0, refused)
            refused = [v for v in refused if v not in shadowed_max]
            accepted += shadowed_max
            mgr = MaterializedViewManager(conn, dialect=Dialect.POSTGRES)
            pairs = []
            for idx, sel in enumerate(accepted):
                mv, lv = f"mv{idx}_{tag}", f"lv{idx}_{tag}"
                plan = mgr.register_view(f"CREATE VIEW {mv} AS {sel};")
                conn.commit()
                if sel in shadowed_max:
                    self.assertEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC, sel)
                    self.assertEqual(
                        [d.code for d in plan.strategy_diagnostics], ["UNCLASSIFIED_FUNCTION_FULL_REFRESH"], sel
                    )
                mv_names.append(mv)
                cur.execute(f"CREATE VIEW {lv} AS {sel}")
                conn.commit()
                lv_names.append(lv)
                pairs.append((sel, mv, lv))

            def attr_sig(name: str) -> List[Tuple[str, str, int, int, str]]:
                cur.execute(
                    "SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod), a.atttypid::int, "
                    "       a.atttypmod::int, COALESCE(co.collname, '-') "
                    "FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
                    "LEFT JOIN pg_catalog.pg_collation co ON co.oid = a.attcollation "
                    "WHERE c.relname = %s AND pg_catalog.pg_table_is_visible(c.oid) AND a.attnum > 0 "
                    "  AND NOT a.attisdropped ORDER BY a.attnum",
                    (name,),
                )
                return [(str(r[0]), str(r[1]), int(r[2]), int(r[3]), str(r[4])) for r in cur.fetchall()]

            def check(step: str) -> None:
                for sel, mv, lv in pairs:
                    cur.execute(f"SELECT * FROM {mv}")
                    got = sorted((tuple(_exact_deep(v) for v in r) for r in cur.fetchall()), key=repr)
                    cur.execute(f"SELECT * FROM {lv}")
                    exp = sorted((tuple(_exact_deep(v) for v in r) for r in cur.fetchall()), key=repr)
                    mv_sig, lv_sig = attr_sig(mv), attr_sig(lv)
                    conn.commit()
                    self.assertEqual(got, exp, f"{step}: {sel}")
                    self.assertEqual(mv_sig, lv_sig, f"{step}: pg_attribute type/typmod/collation of {sel}")

            check("initial")
            for dml in (
                f"INSERT INTO {ta} VALUES (3,'c',16777219,1,16777219,1e20,16777219,99.99,'Ab',ARRAY['x'],'bb','C')",
                f"UPDATE {ta} SET i4 = 16777221, r = 3.5, c = 'k', ci = 'ZZ' WHERE id = 2",
                f"DELETE FROM {tb} WHERE id = 1",
                f"INSERT INTO {tb} VALUES (3,'zz','xbb')",
                f"DELETE FROM {ta} WHERE id = 1",
                # The maximum now comes from the INTEGER arm, which PostgreSQL converts through
                # REAL (16777221 -> 16777220): a max() view must show the rounded value.
                f"UPDATE {ta} SET r = 0, d = 0",
            ):
                cur.execute(dml)
                conn.commit()
                check(dml[:20])

            for idx, bad in enumerate(refused):
                bad_mv = f"mvbad{idx}_{tag}"
                with self.assertRaises(UnsupportedMaterializedViewError, msg=bad):
                    mgr.register_view(f"CREATE VIEW {bad_mv} AS {bad};")
                conn.rollback()
                cur.execute(
                    "SELECT 1 FROM pg_catalog.pg_class WHERE relname = %s AND pg_catalog.pg_table_is_visible(oid)",
                    (bad_mv,),
                )
                self.assertIsNone(cur.fetchone(), f"Failed registration {bad_mv} must roll back cleanly")
                conn.rollback()
        finally:
            conn.rollback()
            for mv in mv_names:
                try:
                    MaterializedViewManager(conn, dialect=Dialect.POSTGRES).drop_view(mv)
                except Exception:
                    conn.rollback()
            for lv in lv_names:
                cur.execute(f"DROP VIEW IF EXISTS {lv} CASCADE")
            for tbl in (ta, tb):
                cur.execute(f"DROP TABLE IF EXISTS {tbl} CASCADE")
            if created_citext:
                # Leave the database as found: citext's min/max(citext) change how every
                # later min()/max() view is classified.
                cur.execute("DROP EXTENSION IF EXISTS citext")
            conn.commit()
            conn.close()

    def test_native_postgres_setop_pg_catalog_and_name_types(self) -> None:
        import os

        dsn = os.environ.get("POSTGRES_DSN")
        if not dsn:
            self.skipTest("POSTGRES_DSN not set")
        tag = f"rtfix_{uuid.uuid4().hex[:8]}"
        ta, tb, tn = f"a_{tag}", f"b_{tag}", f"n_{tag}"
        conn = _connect(Dialect.POSTGRES, dsn)
        cur = conn.cursor()
        try:
            cur.execute(f"CREATE TABLE {ta} (id INT PRIMARY KEY, k SMALLINT NOT NULL, x SMALLINT)")
            cur.execute(f"CREATE TABLE {tb} (id INT PRIMARY KEY, k BIGINT NOT NULL, y BIGINT)")
            cur.execute(f"CREATE TABLE {tn} (id INT PRIMARY KEY, g INT, x INT, n NAME, c CHAR(4), vc VARCHAR(8), tx TEXT)")
            cur.execute(f"INSERT INTO {ta} VALUES (1, 1, 10), (2, 2, 20)")
            cur.execute(f"INSERT INTO {tb} VALUES (1, 5000000000, 10000000000), (2, 2, 30000000000)")
            cur.execute(
                f"INSERT INTO {tn} VALUES "
                "(1, 1, 10, 'alpha', 'ab', 'v1', 't1'), "
                "(2, 1, 20, NULL, 'cd', 'v2', 't2'), "
                "(3, 2, 30, 'beta', 'ef', NULL, NULL)"
            )
            conn.commit()

            mgr = MaterializedViewManager(conn, dialect=Dialect.POSTGRES)
            specs = [
                ("uall", f"SELECT id, x FROM {ta} UNION ALL SELECT id, y FROM {tb}"),
                ("uagg", f"WITH u AS (SELECT k, x FROM {ta} UNION ALL SELECT k, y FROM {tb}) SELECT k, MIN(x) AS mnx, MAX(x) AS mxx, SUM(x) AS sx, BIT_XOR(x) AS bx FROM u GROUP BY k"),
                ("pgcat", f"SELECT g, pg_catalog.var_pop(x) AS vp, pg_catalog.variance(x) AS vs, COALESCE(pg_catalog.sum(x), 0) AS cs, pg_catalog.sum(x) FILTER (WHERE x > 15) AS sf FROM {tn} GROUP BY g HAVING pg_catalog.count(*) > 0"),
                ("name", f"SELECT id, COALESCE(n, c) AS n_c, COALESCE(c, n) AS c_n, COALESCE(vc, n) AS vc_n, COALESCE(tx, n) AS tx_n, CASE WHEN id > 1 THEN c ELSE n END AS case_n, CASE WHEN id > 1 THEN n ELSE tx END AS case_tx, NULLIF(n, c) AS nif_nc, NULLIF(c, n) AS nif_cn, NULLIF(vc, c) AS nif_vcc, GREATEST(c, n) AS gr_cn, LEAST(n, tx) AS ls_ntx FROM {tn}"),
                ("mmn", f"SELECT g, MIN(n) AS mnn, MAX(n) AS mxn FROM {tn} GROUP BY g"),
            ]
            pairs = []
            for label, sel in specs:
                mv, lv = f"mv_{label}_{tag}", f"lv_{label}_{tag}"
                mgr.register_view(f"CREATE VIEW {mv} AS {sel};")
                conn.commit()
                cur.execute(f"CREATE VIEW {lv} AS {sel}")
                conn.commit()
                pairs.append((label, mv, lv))

            def check(step: str) -> None:
                for label, mv, lv in pairs:
                    cur.execute(f"SELECT * FROM {mv}")
                    got = sorted((tuple(_exact(v) for v in r) for r in cur.fetchall()), key=repr)
                    da = _description(cur)
                    cur.execute(f"SELECT * FROM {lv}")
                    exp = sorted((tuple(_exact(v) for v in r) for r in cur.fetchall()), key=repr)
                    db = _description(cur)
                    conn.commit()
                    self.assertEqual(got, exp, f"PG {label} {step}: {got} != {exp}")
                    self.assertEqual(_metadata_mismatches(Dialect.POSTGRES, da, db), [], f"PG {label} {step} metadata")

            check("initial")
            cur.execute(f"INSERT INTO {tb} VALUES (3, 9000000000, 40000000000)")
            cur.execute(f"UPDATE {tb} SET y = 50000000000 WHERE id = 1")
            cur.execute(f"DELETE FROM {ta} WHERE id = 1")
            cur.execute(f"INSERT INTO {tn} VALUES (4, 2, 50, NULL, 'gh', 'v4', 't4')")
            cur.execute(f"UPDATE {tn} SET x = 40, n = 'gamma' WHERE id = 2")
            cur.execute(f"DELETE FROM {tn} WHERE id = 1")
            conn.commit()
            check("after_dml")
        finally:
            conn.rollback()
            for label in ("uall", "uagg", "pgcat", "name", "mmn"):
                try:
                    MaterializedViewManager(conn, dialect=Dialect.POSTGRES).drop_view(f"mv_{label}_{tag}")
                except Exception:
                    conn.rollback()
                cur.execute(f"DROP VIEW IF EXISTS lv_{label}_{tag} CASCADE")
            for tbl in (ta, tb, tn):
                cur.execute(f"DROP TABLE IF EXISTS {tbl} CASCADE")
            conn.commit()
            conn.close()

    def test_native_postgres_minmax_shadowed_by_user_aggregate_full_refresh_types(self) -> None:
        """A user-defined aggregate overloading MIN/MAX (citext's min/max(citext)) makes every
        min()/max() call unclassifiable, so the view is a full refresh of the original query
        (UNCLASSIFIED_FUNCTION_FULL_REFRESH). Every backing column must then have the type the
        server reports for the live view: a CTE set-operation column the server widens
        (SMALLINT/BIGINT -> BIGINT) and SUM over it (NUMERIC) were typed statically from the
        first arm (registration failed with "smallint out of range", SUM read back as int).
        The server type keeps a non-default collation and unwraps a domain (a NOT NULL
        domain column through an outer join holds NULLs)."""
        import os

        dsn = os.environ.get("POSTGRES_DSN")
        if not dsn:
            self.skipTest("POSTGRES_DSN not set")
        tag = f"shmx_{uuid.uuid4().hex[:8]}"
        ta, tb, tc, dom = f"a_{tag}", f"b_{tag}", f"c_{tag}", f"pos_{tag}"
        conn = _connect(Dialect.POSTGRES, dsn)
        cur = conn.cursor()
        created_citext = False
        names: List[str] = []
        try:
            cur.execute("SELECT 1 FROM pg_catalog.pg_extension WHERE extname = 'citext'")
            if cur.fetchone() is None:
                try:
                    cur.execute("CREATE EXTENSION citext")
                    conn.commit()
                    created_citext = True
                except Exception:
                    conn.rollback()
                    self.skipTest("the citext extension is not available")
            cur.execute(f"CREATE TABLE {ta} (id INT PRIMARY KEY, k SMALLINT NOT NULL, x SMALLINT)")
            cur.execute(f"CREATE TABLE {tb} (id INT PRIMARY KEY, k BIGINT NOT NULL, y BIGINT)")
            cur.execute(f"INSERT INTO {ta} VALUES (1, 1, 10), (2, 2, 20)")
            cur.execute(f"INSERT INTO {tb} VALUES (1, 5000000000, 10000000000), (2, 2, 30000000000)")
            cur.execute(f"CREATE DOMAIN {dom} AS INT NOT NULL CHECK (VALUE > 0)")
            cur.execute(f'CREATE TABLE {tc} (id INT PRIMARY KEY, n TEXT COLLATE "C", dv {dom})')
            cur.execute(f"INSERT INTO {tc} VALUES (1, 'b', 7), (3, 'B', 9)")
            conn.commit()
            mgr = MaterializedViewManager(conn, dialect=Dialect.POSTGRES)
            specs = [
                f"WITH u AS (SELECT k, x FROM {ta} UNION ALL SELECT k, y FROM {tb}) "
                f"SELECT k, MIN(x) AS mnx, MAX(x) AS mxx, SUM(x) AS sx FROM u GROUP BY k",
                f"SELECT MAX(v) AS m, SUM(v) AS s FROM (SELECT x AS v FROM {ta} UNION ALL SELECT y FROM {tb}) q",
                f"SELECT n, MIN(id) AS m FROM {tc} GROUP BY n",
                f"SELECT a.id, c.dv, MAX(a.x) AS m FROM {ta} a LEFT JOIN {tc} c ON c.id = a.id GROUP BY a.id, c.dv",
            ]
            pairs = []
            for idx, sel in enumerate(specs):
                mv, lv = f"mv{idx}_{tag}", f"lv{idx}_{tag}"
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    plan = mgr.register_view(f"CREATE VIEW {mv} AS {sel};")
                conn.commit()
                names.append(mv)
                self.assertEqual(
                    [d.code for d in plan.strategy_diagnostics], ["UNCLASSIFIED_FUNCTION_FULL_REFRESH"], sel
                )
                cur.execute(f"CREATE VIEW {lv} AS {sel}")
                conn.commit()
                pairs.append((sel, mv, lv))

            def collations(name: str) -> List[Tuple[str, str]]:
                cur.execute(
                    "SELECT a.attname, COALESCE(co.collname, '-') FROM pg_catalog.pg_attribute a "
                    "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
                    "LEFT JOIN pg_catalog.pg_collation co ON co.oid = a.attcollation "
                    "WHERE c.relname = %s AND pg_catalog.pg_table_is_visible(c.oid) AND a.attnum > 0 "
                    "AND NOT a.attisdropped ORDER BY a.attnum",
                    (name,),
                )
                return [(str(r[0]), str(r[1])) for r in cur.fetchall()]

            for sel, mv, lv in pairs:
                self.assertEqual(collations(mv), collations(lv), f"collations: {sel}")
            conn.commit()

            def check(step: str) -> None:
                for sel, mv, lv in pairs:
                    cur.execute(f"SELECT * FROM {mv}")
                    got = sorted((tuple(_exact(v) for v in r) for r in cur.fetchall()), key=repr)
                    da = _description(cur)
                    cur.execute(f"SELECT * FROM {lv}")
                    exp = sorted((tuple(_exact(v) for v in r) for r in cur.fetchall()), key=repr)
                    db = _description(cur)
                    conn.commit()
                    self.assertEqual(got, exp, f"{step}: {sel}")
                    self.assertEqual(_metadata_mismatches(Dialect.POSTGRES, da, db), [], f"{step} metadata: {sel}")

            check("initial")
            cur.execute(f"INSERT INTO {tb} VALUES (3, 9000000000, 40000000000)")
            cur.execute(f"UPDATE {tb} SET y = 50000000000 WHERE id = 1")
            cur.execute(f"DELETE FROM {ta} WHERE id = 1")
            cur.execute(f"INSERT INTO {tc} VALUES (2, 'a', 3)")
            conn.commit()
            check("after_dml")
        finally:
            conn.rollback()
            for mv in names:
                try:
                    MaterializedViewManager(conn, dialect=Dialect.POSTGRES).drop_view(mv)
                except Exception:
                    conn.rollback()
            for idx in range(4):
                cur.execute(f"DROP VIEW IF EXISTS lv{idx}_{tag} CASCADE")
            for tbl in (ta, tb, tc):
                cur.execute(f"DROP TABLE IF EXISTS {tbl} CASCADE")
            cur.execute(f"DROP DOMAIN IF EXISTS {dom}")
            if created_citext:
                cur.execute("DROP EXTENSION IF EXISTS citext")
            conn.commit()
            conn.close()

    def test_native_mysql_setop_common_types(self) -> None:
        import os

        dsn = os.environ.get("MYSQL_DSN")
        if not dsn:
            self.skipTest("MYSQL_DSN not set")
        tag = f"rtfix_{uuid.uuid4().hex[:8]}"
        ta, tb = f"a_{tag}", f"b_{tag}"
        conn = _connect(Dialect.MYSQL, dsn)
        cur = conn.cursor()
        try:
            cur.execute(f"CREATE TABLE {ta} (id INT PRIMARY KEY, k SMALLINT NOT NULL, x SMALLINT, z SMALLINT) ENGINE=InnoDB")
            cur.execute(f"CREATE TABLE {tb} (id INT PRIMARY KEY, k BIGINT NOT NULL, x BIGINT, z INT) ENGINE=InnoDB")
            cur.execute(f"INSERT INTO {ta} VALUES (1, 1, 10, 100), (2, 2, 20, 200)")
            cur.execute(f"INSERT INTO {tb} VALUES (1, 5000000000, 10000000000, 100000), (2, 2, 30000000000, 200000)")
            conn.commit()

            mgr = MaterializedViewManager(conn, dialect=Dialect.MYSQL)
            specs = [
                ("uall", f"SELECT id, x FROM {ta} UNION ALL SELECT id, x FROM {tb}"),
                ("uagg", f"WITH u AS (SELECT k, x, z FROM {ta} UNION ALL SELECT k, x, z FROM {tb}) SELECT k, MIN(x) AS mnx, MAX(x) AS mxx, MIN(z) AS mnz, MAX(z) AS mxz, SUM(x) AS sx FROM u GROUP BY k"),
            ]
            pairs = []
            for label, sel in specs:
                mv, lv = f"mv_{label}_{tag}", f"lv_{label}_{tag}"
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", EngineLimitationWarning)
                    mgr.register_view(f"CREATE VIEW {mv} AS {sel};", ignore_limitations=True)
                conn.commit()
                cur.execute(f"CREATE VIEW {lv} AS {sel}")
                conn.commit()
                pairs.append((label, mv, lv))

            def check(step: str) -> None:
                for label, mv, lv in pairs:
                    cur.execute(f"SELECT * FROM {mv}")
                    got = sorted((tuple(_exact(v) for v in r) for r in cur.fetchall()), key=repr)
                    da = _description(cur)
                    cur.execute(f"SELECT * FROM {lv}")
                    exp = sorted((tuple(_exact(v) for v in r) for r in cur.fetchall()), key=repr)
                    db = _description(cur)
                    conn.commit()
                    self.assertEqual(got, exp, f"MySQL {label} {step}: {got} != {exp}")
                    self.assertEqual(_metadata_mismatches(Dialect.MYSQL, da, db), [], f"MySQL {label} {step} metadata")

            check("initial")
            cur.execute(f"INSERT INTO {tb} VALUES (3, 9000000000, 40000000000, 300000)")
            cur.execute(f"UPDATE {tb} SET x = 50000000000, z = 400000 WHERE id = 1")
            cur.execute(f"DELETE FROM {ta} WHERE id = 1")
            conn.commit()
            check("after_dml")
        finally:
            conn.rollback()
            for label in ("uall", "uagg"):
                try:
                    MaterializedViewManager(conn, dialect=Dialect.MYSQL).drop_view(f"mv_{label}_{tag}")
                except Exception:
                    conn.rollback()
                cur.execute(f"DROP VIEW IF EXISTS lv_{label}_{tag}")
            for tbl in (ta, tb):
                cur.execute(f"DROP TABLE IF EXISTS {tbl}")
            conn.commit()
            conn.close()

    def test_native_mysql_temporal_precision_minmax_and_expressions(self) -> None:
        import os
        from unittest import mock

        from matview.connectivity import introspect_database_schemas

        dsn = os.environ.get("MYSQL_DSN")
        if not dsn:
            self.skipTest("MYSQL_DSN not set")
        tag = f"tmpfsp_{uuid.uuid4().hex[:8]}"
        t = f"t_{tag}"
        conn = _connect(Dialect.MYSQL, dsn)
        cur = conn.cursor()
        specs = [
            (
                "repro_time_minmax",
                f"SELECT g, MAX(tm) AS m, MIN(tm) AS n FROM {t} GROUP BY g",
            ),
            (
                "all_temporal_minmax",
                f"SELECT g, MAX(tm) AS m_tm, MIN(tm) AS n_tm, MAX(tm6) AS m_tm6, MIN(tm6) AS n_tm6, "
                f"MAX(dt) AS m_dt, MIN(dt) AS n_dt, MAX(dt6) AS m_dt6, MIN(dt6) AS n_dt6, "
                f"MAX(ts) AS m_ts, MIN(ts) AS n_ts FROM {t} GROUP BY g",
            ),
            (
                "temporal_expr_minmax",
                f"SELECT g, MAX(COALESCE(tm, tm6)) AS m_ctm, MIN(COALESCE(dt, dt6)) AS n_cdt FROM {t} GROUP BY g",
            ),
            (
                "temporal_proj_exprs",
                f"SELECT id, COALESCE(tm, tm6) AS c_tm, COALESCE(ts, ts_nn) AS c_ts, "
                f"COALESCE(tm, dt6) AS c_tmdt, COALESCE(s500, dt) AS c_s500dt, "
                f"CASE WHEN g = 1 THEN dt ELSE ts END AS k_dt, "
                f"CASE WHEN g = 1 THEN ts ELSE ts_nn END AS k_ts, "
                f"CAST(tm AS TIME(5)) AS ct_tm, CAST(dt AS DATETIME(5)) AS ct_dt FROM {t}",
            ),
            (
                "temporal_win_minmax",
                f"SELECT id, MAX(tm) OVER (PARTITION BY g) AS w_tm, MIN(dt6) OVER (PARTITION BY g) AS w_dt FROM {t}",
            ),
            (
                "temporal_union_minmax",
                f"WITH u AS (SELECT g, tm AS tv, ts AS tsv FROM {t} UNION ALL "
                f"SELECT g, tm6 AS tv, ts_nn AS tsv FROM {t}) "
                f"SELECT g, MAX(tv) AS m_tv, MIN(tv) AS n_tv, MAX(tsv) AS m_tsv, MIN(tsv) AS n_tsv "
                f"FROM u GROUP BY g",
            ),
            (
                "group_by_ts_nn",
                f"SELECT ts_nn, COUNT(*) AS c FROM {t} GROUP BY ts_nn",
            ),
            (
                "group_by_tm_dt6",
                f"SELECT tm, dt6, COUNT(*) AS c FROM {t} GROUP BY tm, dt6",
            ),
        ]
        long_s = "x" * 300
        try:
            cur.execute(
                f"CREATE TABLE {t} ("
                "id INT PRIMARY KEY, g INT, tm TIME(3), tm6 TIME(6), "
                "dt DATETIME(3), dt6 DATETIME(6), ts TIMESTAMP(4) NULL, "
                "ts_nn TIMESTAMP(3) NOT NULL DEFAULT '2026-01-01 00:00:00.000', "
                "s500 VARCHAR(500)"
                ") ENGINE=InnoDB"
            )
            cur.execute(
                f"INSERT INTO {t} VALUES "
                f"(1, 1, '10:00:00.123', '10:00:00.123456', '2026-03-01 10:00:00.123', '2026-03-01 10:00:00.123456', '2026-03-01 10:00:00.1234', '2026-03-01 08:00:00.250', '{long_s}'), "
                "(2, 1, '09:00:00.500', '09:00:00.500001', '2026-03-01 09:00:00.500', '2026-03-01 09:00:00.500001', '2026-03-01 09:00:00.5001', '2026-03-01 08:00:00.250', 'short'), "
                "(3, 2, '-01:02:03.456', '-01:02:03.456789', '2026-02-28 23:59:59.999', '2026-02-28 23:59:59.999999', NULL, '2026-03-01 09:00:00.750', NULL), "
                "(4, 3, NULL, NULL, NULL, NULL, NULL, '2026-03-01 09:00:00.750', NULL), "
                # tm/dt NULL while tm6/dt6 carry 6-digit fractional values so COALESCE(tm, tm6)
                # and COALESCE(dt, dt6) actually exercise sub-millisecond fallback precision.
                "(7, 1, NULL, '10:30:00.654321', NULL, '2026-03-01 08:30:00.111222', NULL, '2026-03-01 08:00:00.250', 'mid')"
            )
            conn.commit()

            # Verify live raw DB-API introspection (bypassing SQLAlchemy) preserves all FSP modifiers.
            with mock.patch("matview.connectivity._can_use_sqlalchemy_inspector", return_value=False):
                raw_schemas = introspect_database_schemas(conn, dialect=Dialect.MYSQL)
            conn.commit()
            raw_cols = raw_schemas[t].columns
            self.assertEqual(raw_cols["tm"].data_type, "TIME(3)")
            self.assertEqual(raw_cols["tm6"].data_type, "TIME(6)")
            self.assertEqual(raw_cols["dt"].data_type, "DATETIME(3)")
            self.assertEqual(raw_cols["dt6"].data_type, "DATETIME(6)")
            self.assertEqual(raw_cols["ts"].data_type, "TIMESTAMP(4)")
            self.assertEqual(raw_cols["ts_nn"].data_type, "TIMESTAMP(3)")

            mgr = MaterializedViewManager(conn, dialect=Dialect.MYSQL)
            pairs = []
            for label, sel in specs:
                mv, lv = f"mv_{label}_{tag}", f"lv_{label}_{tag}"
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", EngineLimitationWarning)
                    plan = mgr.register_view(f"CREATE VIEW {mv} AS {sel};", ignore_limitations=True)
                if label in ("repro_time_minmax", "all_temporal_minmax"):
                    self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
                conn.commit()
                cur.execute(f"CREATE VIEW {lv} AS {sel}")
                conn.commit()
                pairs.append((label, mv, lv))

            def check(step: str) -> None:
                for label, mv, lv in pairs:
                    cur.execute(f"SELECT * FROM {mv}")
                    got = sorted((tuple(_exact(v) for v in r) for r in cur.fetchall()), key=repr)
                    da = _description(cur)
                    cur.execute(f"SELECT * FROM {lv}")
                    exp = sorted((tuple(_exact(v) for v in r) for r in cur.fetchall()), key=repr)
                    db = _description(cur)
                    cat_mv = _catalog_types(Dialect.MYSQL, cur, mv)
                    cat_lv = _catalog_types(Dialect.MYSQL, cur, lv)
                    conn.commit()
                    self.assertEqual(got, exp, f"MySQL {label} {step}: {got} != {exp}")
                    self.assertEqual(_metadata_mismatches(Dialect.MYSQL, da, db), [], f"MySQL {label} {step} metadata")
                    self.assertEqual(cat_mv, cat_lv, f"MySQL {label} {step} catalog: {cat_mv} != {cat_lv}")

            check("initial")
            # Insert a new non-extreme row (also bumps COUNT(*) for ts_nn group,
            # verifying MariaDB does not mutate ts_nn via implicit ON UPDATE CURRENT_TIMESTAMP).
            cur.execute(
                f"INSERT INTO {t} VALUES "
                "(5, 1, '09:30:00.001', '09:30:00.000001', '2026-03-01 09:30:00.001', '2026-03-01 09:30:00.000001', '2026-03-01 09:30:00.9999', '2026-03-01 08:00:00.250', 'ins5')"
            )
            conn.commit()
            check("after_insert_non_extreme")

            # Insert a new high extreme and update an extreme down (triggers extreme recompute).
            cur.execute(
                f"INSERT INTO {t} VALUES "
                "(6, 1, '12:34:56.789', '12:34:56.789012', '2026-03-01 12:34:56.789', '2026-03-01 12:34:56.789012', '2026-03-01 12:34:56.7891', '2026-03-01 12:00:00.005', 'ins6')"
            )
            cur.execute(
                f"UPDATE {t} SET tm = '08:00:00.999', dt6 = '2026-03-01 08:00:00.999999', ts = '2026-03-01 08:00:00.9999' WHERE id = 6"
            )
            conn.commit()
            check("after_insert_and_extreme_update")

            # Rolled-back write must leave every view unchanged.
            cur.execute(
                f"INSERT INTO {t} VALUES "
                "(99, 1, '23:59:59.999', '23:59:59.999999', '2026-12-31 23:59:59.999', '2026-12-31 23:59:59.999999', '2026-12-31 23:59:59.9999', '2026-12-31 23:59:59.999', 'rb99')"
            )
            conn.rollback()
            check("after_rollback")

            # Delete extremes and set all values in a group to NULL.
            cur.execute(f"DELETE FROM {t} WHERE id IN (1, 6)")
            cur.execute(f"UPDATE {t} SET tm = NULL, tm6 = NULL, dt = NULL, dt6 = NULL, ts = NULL WHERE id = 3")
            conn.commit()
            check("after_extreme_delete_and_null_group")

            # Verify check_schema_drift reports every view we registered as "ok"
            # (other tests sharing the database may leave unrelated catalog entries).
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", EngineLimitationWarning)
                drift = mgr.check_schema_drift()
            own_drift = {mv: drift.get(mv) for _, mv, _ in pairs}
            self.assertEqual(own_drift, {mv: "ok" for _, mv, _ in pairs}, f"Unexpected schema drift: {own_drift}")
        finally:
            conn.rollback()
            for label, _ in specs:
                try:
                    MaterializedViewManager(conn, dialect=Dialect.MYSQL).drop_view(f"mv_{label}_{tag}")
                except Exception:
                    conn.rollback()
                cur.execute(f"DROP VIEW IF EXISTS lv_{label}_{tag}")
            cur.execute(f"DROP TABLE IF EXISTS {t}")
            conn.commit()
            conn.close()


class ExactWindowExpressionTypesTests(unittest.TestCase):
    """Exact storage-type inference and native SQLite preservation for window
    SUM/AVG over expressions, nested aggregates, CTE passthroughs, and derived
    tables (covering SQLite >2**53 integers and MySQL/MariaDB/PostgreSQL exact
    window expressions while keeping approximate inputs refused by default)."""

    def test_sqlite_window_sum_preserves_int64_above_2_53_and_mixed_storage_classes(self) -> None:
        import sqlite3

        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, b INTEGER, r REAL)")
            conn.executemany(
                "INSERT INTO t VALUES (?, ?, ?, ?)",
                [
                    (1, "a", 2**53, 1.5),
                    (2, "a", 1, 2.5),
                    (3, "a", 2, 3.0),
                    (4, "b", 2**60, 0.5),
                    (5, "b", 3, 0.5),
                    (6, "c", None, None),
                ],
            )
            conn.commit()

            mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
            views = [
                (
                    "v_win_t2",
                    "SELECT id, g, SUM(b) OVER (PARTITION BY g ORDER BY id) AS s_run, "
                    "SUM(b) OVER (PARTITION BY g) AS s_part, SUM(b) OVER () AS s_all FROM t",
                ),
                (
                    "v_win_expr",
                    "SELECT id, g, COALESCE(SUM(b) OVER (PARTITION BY g), 0) AS s_coal, "
                    "SUM(b) OVER (PARTITION BY g) + 1 AS s_add FROM t",
                ),
                (
                    "v_win_cte",
                    "WITH c AS (SELECT id, g, SUM(b) OVER (PARTITION BY g) AS s_cte FROM t) "
                    "SELECT id, g, s_cte FROM c",
                ),
                (
                    "v_win_grp",
                    "SELECT g, SUM(COUNT(*)) OVER () AS s_cnt, SUM(SUM(b)) OVER () AS s_sum "
                    "FROM t GROUP BY g",
                ),
            ]
            # SUM over a non-STRICT INTEGER column (which can hold REAL, as
            # exercised below) is refused by default, also with
            # ignore_limitations; this test exercises maintenance, so it opts
            # in explicitly and still compares exactly with the live view.
            with self.assertRaises(DiagnosedRefusal) as ctx:
                mgr.register_view(f"CREATE VIEW {views[0][0]} AS {views[0][1]};", ignore_limitations=True)
            self.assertEqual(ctx.exception.diagnostic.code, FLOAT_PLAN_DEPENDENT_REFUSED)
            conn.rollback()
            for vn, q in views:
                mgr.register_view(f"CREATE VIEW {vn} AS {q};", accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"])

            def _check(step: str) -> None:
                for vn, q in views:
                    got = conn.execute(f"SELECT * FROM {vn} ORDER BY 1").fetchall()
                    exp = conn.execute(f"{q} ORDER BY 1").fetchall()
                    self.assertEqual(got, exp, f"SQLite {vn} {step}: {got!r} != {exp!r}")
                    got_types = [[type(v) for v in row] for row in got]
                    exp_types = [[type(v) for v in row] for row in exp]
                    self.assertEqual(got_types, exp_types, f"SQLite {vn} {step} types: {got_types!r} != {exp_types!r}")

            _check("initial")
            # Confirm exact 2**53 + 1 and 2**60 + 3 integer values (not rounded floats).
            row_id2 = conn.execute("SELECT s_run, s_part FROM v_win_t2 WHERE id = 2").fetchone()
            self.assertEqual(row_id2, (2**53 + 1, 2**53 + 3))
            self.assertIs(type(row_id2[0]), int)
            self.assertIs(type(row_id2[1]), int)

            # DML: INSERT above 2**53, UPDATE, DELETE, and mixed REAL value in INTEGER column.
            conn.execute("INSERT INTO t VALUES (7, 'a', ?, 1.0)", (2**53 + 5,))
            conn.commit()
            _check("after_insert")
            conn.execute("UPDATE t SET b = ? WHERE id = 2", (2**53 + 7,))
            conn.commit()
            _check("after_update")
            conn.execute("INSERT INTO t VALUES (8, 'b', 10.0, 2.0)")
            conn.commit()
            _check("after_real_into_int_col")
            conn.execute("DELETE FROM t WHERE id = 8")
            conn.commit()
            _check("after_delete_real_back_to_int")
        finally:
            conn.close()

    @engine_independent
    def test_exact_window_expression_types_and_fail_closed_offline(self) -> None:
        import re

        my_schema = (
            "CREATE TABLE t (id INT PRIMARY KEY, g VARCHAR(10), i INT, b BIGINT, "
            "d DECIMAL(10, 2), s VARCHAR(20), dt DATE, tm6 TIME(6), bin VARBINARY(16), f DOUBLE);"
            "CREATE TABLE t2 (id INT PRIMARY KEY, g VARCHAR(10), x DOUBLE);"
        )
        pg_schema = (
            "CREATE TABLE t (id INT PRIMARY KEY, g VARCHAR(10), i INT, b BIGINT, "
            "d NUMERIC(10, 2), s VARCHAR(20), dt DATE, b1 BIT(4), b2 BIT(4), f DOUBLE PRECISION);"
            "CREATE TABLE t2 (id INT PRIMARY KEY, g VARCHAR(10), x DOUBLE PRECISION);"
        )

        def _col_type(plan: Any, col: str) -> str:
            m = re.search(
                rf'(?m)^\s*"?{re.escape(col)}"?\s+([A-Z][A-Z0-9_ (),]*?)(?:\s+NOT\s+NULL)?\s*,?\s*$',
                plan.backing_table_ddl,
            )
            assert m is not None, f"column {col!r} not found in:\n{plan.backing_table_ddl}"
            return m.group(1).strip()

        mysql_cases = [
            ("SELECT id, SUM(i > 0) OVER (PARTITION BY g) AS w FROM t", {"w": "DECIMAL(65, 0)"}),
            ("SELECT id, AVG(i > 0) OVER (PARTITION BY g) AS w FROM t", {"w": "DECIMAL(5, 4)"}),
            ("SELECT id, SUM(i / 2) OVER (PARTITION BY g) AS w FROM t", {"w": "DECIMAL(65, 4)"}),
            ("SELECT id, AVG(i / 2) OVER (PARTITION BY g) AS w FROM t", {"w": "DECIMAL(18, 8)"}),
            ("SELECT id, SUM(LENGTH(s)) OVER (PARTITION BY g) AS w FROM t", {"w": "DECIMAL(65, 0)"}),
            ("SELECT id, SUM(YEAR(dt)) OVER (PARTITION BY g) AS w FROM t", {"w": "DECIMAL(65, 0)"}),
            ("SELECT id, SUM(DATEDIFF(dt, dt)) OVER (PARTITION BY g) AS w FROM t", {"w": "DECIMAL(65, 0)"}),
            ("SELECT id, SUM(i & 7) OVER (PARTITION BY g) AS w FROM t", {"w": "DECIMAL(65, 0)"}),
            ("SELECT id, ~i AS w FROM t", {"w": "BIGINT UNSIGNED"}),
            ("SELECT id, AVG(BIT_COUNT(bin)) OVER (PARTITION BY g) AS w FROM t", {"w": "DECIMAL(23, 4)"}),
            ("SELECT id, SUM(ROUND(d, -1)) OVER (PARTITION BY g) AS w FROM t", {"w": "DECIMAL(65, 0)"}),
            ("SELECT id, SUM(TRUNCATE(d, -1)) OVER (PARTITION BY g) AS w FROM t", {"w": "DECIMAL(65, 0)"}),
            ("SELECT id, SUM(ROUND(d, 5)) OVER (PARTITION BY g) AS w FROM t", {"w": "DECIMAL(65, 2)"}),
            ("SELECT id, COALESCE(SUM(d) OVER (PARTITION BY g), 0) AS w FROM t", {"w": "DECIMAL(65, 2)"}),
            ("SELECT id, SUM(d) OVER (PARTITION BY g) + 1 AS w FROM t", {"w": "DECIMAL(65, 2)"}),
            ("SELECT id, COALESCE(AVG(i) OVER (PARTITION BY g), 0) AS w FROM t", {"w": "DECIMAL(65, 4)"}),
            ("SELECT g, SUM(COUNT(*)) OVER () AS w FROM t GROUP BY g", {"w": "DECIMAL(65, 0)"}),
            ("SELECT g, AVG(COUNT(*)) OVER () AS w FROM t GROUP BY g", {"w": "DECIMAL(23, 4)"}),
            ("SELECT g, SUM(AVG(d)) OVER () AS w FROM t GROUP BY g", {"w": "DECIMAL(65, 6)"}),
            (
                "WITH c AS (SELECT id, SUM(d) OVER (PARTITION BY g) AS w, AVG(i) OVER (PARTITION BY g) AS a FROM t) "
                "SELECT id, w, a FROM c",
                {"w": "DECIMAL(65, 2)", "a": "DECIMAL(14, 4)"},
            ),
            (
                "WITH w AS (SELECT id, g, LAG(d, 1, 0) OVER (PARTITION BY g ORDER BY id) AS prev_d, "
                "ROW_NUMBER() OVER (PARTITION BY g ORDER BY id) AS rn FROM t) "
                "SELECT id, SUM(prev_d) OVER (PARTITION BY g) AS w, SUM(rn) OVER (PARTITION BY g) AS a FROM w",
                {"w": "DECIMAL(65, 2)", "a": "DECIMAL(65, 0)"},
            ),
            (
                "SELECT id, SUM(d) OVER (PARTITION BY g) AS w FROM (SELECT a.id, a.g, a.i * 2 AS d FROM t a) sub",
                {"w": "DECIMAL(65, 0)"},
            ),
            (
                "WITH c1 AS (SELECT id, g, i * 2 AS x FROM t), c2 AS (SELECT id, g, x + 1 AS y FROM c1) "
                "SELECT id, SUM(y) OVER (PARTITION BY g) AS w, y / 2 AS a FROM c2",
                {"w": "DECIMAL(65, 0)", "a": "DECIMAL(16, 4)"},
            ),
            (
                "WITH c(id, g, x) AS (SELECT id, g, i * 2 FROM t) SELECT id, SUM(x) OVER (PARTITION BY g) AS w FROM c",
                {"w": "DECIMAL(65, 0)"},
            ),
            (
                "WITH c AS (SELECT id, g, LAG(i, 1, 0.5) OVER (PARTITION BY g ORDER BY id) AS w FROM t) "
                "SELECT id, w FROM c",
                {"w": "DECIMAL(11, 1)"},
            ),
            (
                "WITH c AS (SELECT id, g, g AS x FROM t) SELECT id, x AS w, COUNT(*) OVER () AS x FROM c",
                {"w": "VARCHAR(10)"},
            ),
            (
                "WITH RECURSIVE r AS (SELECT id, 1 AS n FROM t UNION ALL SELECT id, n + 1 FROM r WHERE n < 5) "
                "SELECT id, n + 1 AS w FROM r",
                {"w": "BIGINT"},
            ),
        ]
        for q, expected in mysql_cases:
            with self.subTest(engine="mysql:8.4", select=q):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", EngineLimitationWarning)
                    plan = generate_materialized_view(
                        my_schema,
                        f"CREATE VIEW v AS {q};",
                        dialect="mysql:8.4",
                        accept_limitations=("MYSQL_NO_TRUNCATE_TRIGGER",),
                    )
                for col, exp_t in expected.items():
                    self.assertEqual(_col_type(plan, col), exp_t)

        pg_cases = [
            ("SELECT id, SUM(LENGTH(s)) OVER (PARTITION BY g) AS w FROM t", {"w": "BIGINT"}),
            ("SELECT id, SUM(i & 7) OVER (PARTITION BY g) AS w FROM t", {"w": "BIGINT"}),
            ("SELECT id, SUM((i / 2) & 7) OVER (PARTITION BY g) AS w FROM t", {"w": "BIGINT"}),
            ("SELECT id, b1 & b2 AS w FROM t", {"w": "BIT(4)"}),
            ("SELECT id, SUM(b & 7) OVER (PARTITION BY g) AS w FROM t", {"w": "NUMERIC"}),
            ("SELECT id, COALESCE(SUM(d) OVER (PARTITION BY g), 0) AS w FROM t", {"w": "NUMERIC"}),
            ("SELECT id, SUM(d) OVER (PARTITION BY g) + 1 AS w FROM t", {"w": "NUMERIC"}),
            ("SELECT g, SUM(COUNT(*)) OVER () AS w FROM t GROUP BY g", {"w": "NUMERIC"}),
            ("SELECT g, AVG(COUNT(*)) OVER () AS w FROM t GROUP BY g", {"w": "NUMERIC"}),
            ("SELECT g, SUM(AVG(d)) OVER () AS w FROM t GROUP BY g", {"w": "NUMERIC"}),
            (
                "WITH c AS (SELECT id, SUM(d) OVER (PARTITION BY g) AS w, AVG(i) OVER (PARTITION BY g) AS a FROM t) "
                "SELECT id, w, a FROM c",
                {"w": "NUMERIC", "a": "NUMERIC"},
            ),
            (
                "SELECT id, SUM(d) OVER (PARTITION BY g) AS w FROM (SELECT a.id, a.g, a.i * 2 AS d FROM t a) sub",
                {"w": "BIGINT"},
            ),
            (
                "WITH c1 AS (SELECT id, g, i * 2 AS x FROM t), c2 AS (SELECT id, g, x + 1 AS y FROM c1) "
                "SELECT id, SUM(y) OVER (PARTITION BY g) AS w FROM c2",
                {"w": "BIGINT"},
            ),
            (
                "WITH c(id, g, x) AS (SELECT id, g, i * 2 FROM t) SELECT id, SUM(x) OVER (PARTITION BY g) AS w FROM c",
                {"w": "BIGINT"},
            ),
            (
                "WITH c AS (SELECT id, g, LAG(i, 1, 0.5) OVER (PARTITION BY g ORDER BY id) AS w FROM t) "
                "SELECT id, w FROM c",
                {"w": "NUMERIC"},
            ),
            (
                "WITH c AS (SELECT id, g, g AS x FROM t) SELECT id, x AS w, COUNT(*) OVER () AS x FROM c",
                {"w": "VARCHAR(10)"},
            ),
            (
                "WITH RECURSIVE r AS (SELECT id, 1 AS n FROM t UNION ALL SELECT id, n + 1 FROM r WHERE n < 5) "
                "SELECT id, n + 1 AS w FROM r",
                {"w": "INTEGER"},
            ),
        ]
        for q, expected in pg_cases:
            with self.subTest(engine="postgres:18", select=q):
                plan = generate_materialized_view(pg_schema, f"CREATE VIEW v AS {q};", dialect="postgres:18")
                for col, exp_t in expected.items():
                    self.assertEqual(_col_type(plan, col), exp_t)

        # Approximate or unprovably exact expressions MUST remain refused by default.
        for q in (
            "SELECT id, SUM(f) OVER (PARTITION BY g) AS w FROM t",
            "SELECT id, SUM(SQRT(i)) OVER (PARTITION BY g) AS w FROM t",
            "SELECT id, SUM(ROUND(f, 1)) OVER (PARTITION BY g) AS w FROM t",
            "SELECT id, SUM(i & f) OVER (PARTITION BY g) AS w FROM t",
            "SELECT id, SUM(f) FILTER (WHERE i > 0) OVER (PARTITION BY g) AS w FROM t",
            "WITH u AS (SELECT id, g, i AS x FROM t UNION ALL SELECT * FROM t2) "
            "SELECT id, SUM(x) OVER (PARTITION BY g) AS w FROM u",
            "SELECT id, SUM(x) OVER (PARTITION BY g) AS w "
            "FROM (SELECT id, g, i AS x FROM t UNION ALL SELECT id, g, f FROM t) sub",
        ):
            with self.subTest(refused_pg=q):
                with self.assertRaises(DiagnosedRefusal):
                    generate_materialized_view(pg_schema, f"CREATE VIEW v AS {q};", dialect="postgres:18")
            with self.subTest(refused_my=q):
                with self.assertRaises(DiagnosedRefusal):
                    generate_materialized_view(
                        my_schema,
                        f"CREATE VIEW v AS {q};",
                        dialect="mysql:8.4",
                        accept_limitations=("MYSQL_NO_TRUNCATE_TRIGGER",),
                    )
        # MySQL/MariaDB-specific fail-closed cases: MariaDB TIME_TO_SEC returns DOUBLE,
        # MySQL BIT_AND(VARBINARY) returns VARBINARY -> SUM converts to DOUBLE,
        # and `||` inside a CTE is string concatenation under PIPES_AS_CONCAT.
        for my_dialect, my_refused in (
            ("mariadb:10.11", "SELECT id, SUM(TIME_TO_SEC(tm6)) OVER (PARTITION BY g) AS w FROM t"),
            ("mysql:8.4", "SELECT g, SUM(BIT_AND(bin)) OVER () AS w FROM t GROUP BY g"),
            ("mysql:8.4", "WITH c AS (SELECT id, g, s || 'x' AS flag FROM t) SELECT id, SUM(flag) OVER (PARTITION BY g) AS w FROM c"),
        ):
            with self.subTest(refused_dialect=my_dialect, select=my_refused):
                with self.assertRaises(DiagnosedRefusal):
                    generate_materialized_view(
                        my_schema,
                        f"CREATE VIEW v AS {my_refused};",
                        dialect=my_dialect,
                        accept_limitations=("MYSQL_NO_TRUNCATE_TRIGGER",),
                    )


class PostgresPseudotypeOutputRefusalTests(unittest.TestCase):
    """PostgreSQL forbids pseudo-type columns (such as anonymous ``record`` /
    ``record[]`` from ``ROW(v, g)`` or ``(v, g)``) in tables and views; matview
    must refuse them explicitly instead of silently storing a ``TEXT`` column."""

    @engine_independent
    def test_postgres_row_and_pseudotype_outputs_refused_offline(self) -> None:
        from matview.sql_frontend import _unwrap_outer_parens

        self.assertEqual(_unwrap_outer_parens("(SUM(id), COUNT(*))", dialect=Dialect.POSTGRES), "(SUM(id), COUNT(*))")
        self.assertEqual(_unwrap_outer_parens("((SUM(id), COUNT(*)))", dialect=Dialect.POSTGRES), "(SUM(id), COUNT(*))")
        self.assertEqual(_unwrap_outer_parens("((a + b))", dialect=Dialect.POSTGRES), "a + b")

        schema = (
            "CREATE TABLE t (id INT PRIMARY KEY, g INT, v TEXT);"
            "CREATE TABLE nopk (g INT, v TEXT);"
        )
        refused = (
            "SELECT id, ROW(v, g) AS r FROM t",
            "SELECT id, ROW(v) AS r FROM t",
            "SELECT id, (v, g) AS r FROM t",
            "SELECT id, ((v, g)) AS r FROM t",
            "SELECT id, ROW() AS r FROM t",
            "SELECT id, ARRAY[ROW(v, g)] AS r FROM t",
            "SELECT id, ARRAY[ROW(v, g)] || ARRAY[ROW('a', 1)] AS r FROM t",
            "SELECT id, ARRAY[ROW(v, g)] || ROW('a', 1) AS r FROM t",
            "SELECT id, ROW('a', 1) || ARRAY[ROW(v, g)] AS r FROM t",
            "SELECT id, ARRAY_PREPEND(ROW('a', 1), ARRAY[ROW(v, g)]) AS r FROM t",
            "SELECT id, COALESCE(ROW(v, g), ROW('a', 1)) AS r FROM t",
            "SELECT id, CASE WHEN g > 0 THEN ROW(v, g) ELSE NULL END AS r FROM t",
            "SELECT id, NULLIF(ROW(v, g), ROW('a', 1)) AS r FROM t",
            "SELECT g, MIN(ROW(v, g)) AS r FROM t GROUP BY g",
            "SELECT g, MAX(ROW(v, g)) AS r FROM t GROUP BY g",
            "SELECT g, ARRAY_AGG(ROW(v, g) ORDER BY id) AS r FROM t GROUP BY g",
            "SELECT g, COALESCE(MIN(ROW(v, g)), ROW('a', 1)) AS r FROM t GROUP BY g",
            "SELECT g, CASE WHEN COUNT(*) > 0 THEN MIN(ROW(v, g)) ELSE NULL END AS r FROM t GROUP BY g",
            "SELECT g, COALESCE(pg_catalog.min(ROW(v, g)), ROW('a', 1)) AS r FROM t GROUP BY g",
            "SELECT g, COALESCE(ARRAY_AGG(ROW(v, g) ORDER BY id), ARRAY[ROW('a', 1)]) AS r FROM t GROUP BY g",
            "SELECT g, (SUM(id), COUNT(*)) AS r FROM t GROUP BY g",
            "SELECT g, ((SUM(id), COUNT(*))) AS r FROM t GROUP BY g",
            "SELECT g, (g, COUNT(*)) AS r FROM t GROUP BY g",
            "SELECT id, LAG(ROW(v, g)) OVER (PARTITION BY g ORDER BY id) AS r FROM t",
            "SELECT id, MIN(ROW(v, g)) OVER (PARTITION BY g) AS r FROM t",
            "SELECT id, MAX(ROW(v, g)) OVER () AS r FROM t",
            "SELECT id, ARRAY_AGG(ROW(v, g)) OVER (PARTITION BY g) AS r FROM t",
            "SELECT id, ANY_VALUE(ROW(v, g)) OVER (PARTITION BY g) AS r FROM t",
            "SELECT id, (SELECT ROW(v, g) FROM t t2 WHERE t2.id = t.id) AS r FROM t",
            "SELECT id, (SELECT MIN(ROW(v, g)) FROM t) AS r FROM t",
            "SELECT DISTINCT ON (g) ROW(v, g) AS r, id FROM t ORDER BY g, id",
            "SELECT id, CAST(v AS record) AS r FROM t",
            "SELECT id, CAST(v AS record[]) AS r FROM t",
            "SELECT id, CAST(v AS _record) AS r FROM t",
            'SELECT id, CAST(v AS "record") AS r FROM t',
            'SELECT id, CAST(v AS "record"[]) AS r FROM t',
            'SELECT id, CAST(v AS pg_catalog."record") AS r FROM t',
            'SELECT id, CAST(v AS "pg_catalog"."record") AS r FROM t',
            "SELECT id, CAST(v AS pg_catalog.record) AS r FROM t",
            "SELECT id, CAST(v AS void) AS r FROM t",
            'SELECT id, CAST(v AS "void") AS r FROM t',
            "SELECT id, CAST(v AS pg_ddl_command) AS r FROM t",
            "WITH c AS (SELECT id, ROW(v, g) AS rk FROM t) SELECT id, rk FROM c",
            "WITH c AS (SELECT DISTINCT id, ROW(v, g) AS rk FROM t) SELECT * FROM c",
            "WITH c AS (SELECT DISTINCT id, ROW(v, g) AS rk FROM t) SELECT DISTINCT * FROM c",
            "WITH c AS (SELECT g, MIN(ROW(v, g)) AS rk FROM t GROUP BY g) SELECT g, rk FROM c",
            "WITH c AS (SELECT g, ARRAY_AGG(ROW(v, g) ORDER BY id) AS rk FROM t GROUP BY g) SELECT g, rk FROM c",
            "SELECT NULL AS r FROM t UNION SELECT ROW(v, g) AS r FROM t",
            "WITH c AS (SELECT id, ROW(v, g) AS rk FROM t) SELECT id, NULL AS r FROM t UNION SELECT id, rk AS r FROM c",
            "SELECT id, NULL AS r FROM t UNION SELECT id, ROW(v, g) AS r FROM t ORDER BY id LIMIT 5",
            "SELECT id, NULL AS r FROM t UNION SELECT id, NULL AS r FROM t UNION ALL SELECT id, ROW(v, g) AS r FROM t",
            "SELECT g, NULL AS r FROM nopk UNION ALL SELECT g, ROW(v, g) AS r FROM nopk",
            "SELECT t.id, NULL AS r FROM t JOIN t t2 ON t.id = t2.id UNION SELECT id, ROW(v, g) AS r FROM t",
            "SELECT id, NULL AS r FROM t UNION ALL SELECT id, LAG(ROW(v, g)) OVER (ORDER BY id) AS r FROM t",
            "SELECT id, NULL AS r FROM t UNION SELECT * FROM (SELECT id, ROW(v, g) AS r FROM t) s",
        )
        for sel in refused:
            with self.subTest(refused=sel):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    with self.assertRaises(UnsupportedMaterializedViewError) as ctx:
                        generate_materialized_view(schema, f"CREATE VIEW v AS {sel};", dialect="postgres:18")
                self.assertIn("pseudo-type", str(ctx.exception).lower())

        # Valid casts, custom types, schema-qualified `row()`, non-output ROW()
        # in GROUP BY / COUNT(DISTINCT), and boolean comparisons over ROW(...)
        # must remain supported with their exact PostgreSQL storage types.
        allowed = (
            ("SELECT id, ROW(v, g)::my_pair AS r FROM t", "r my_pair"),
            ("SELECT id, (v, g)::my_pair AS r FROM t", "r my_pair"),
            ("SELECT id, CASE WHEN g > 0 THEN v::my_pair ELSE v::MY_PAIR END AS r FROM t", "r my_pair"),
            ("SELECT id, ROW(v, g)::text AS r FROM t", "r TEXT"),
            ("SELECT id, (ROW(v, g) = ROW('a', 1)) AS r FROM t", "r BOOLEAN"),
            ("SELECT id, ((v, g) IN (('a', 1), ('b', 2))) AS r FROM t", "r BOOLEAN"),
            ("SELECT id, ROW(v, g) IS NULL AS r FROM t", "r BOOLEAN"),
            ("SELECT id, NULL AS r FROM t", "r TEXT"),
            ("SELECT id, my_schema.row(v) AS r FROM t", "r TEXT"),
            ("SELECT g, COUNT(DISTINCT ROW(v, g)) AS r FROM t GROUP BY g", "r BIGINT"),
            ("SELECT COUNT(*) AS r FROM t GROUP BY ROW(v, g)", "r BIGINT"),
            ('SELECT id, v::"RECORD" AS r FROM t', 'r "RECORD"'),
        )
        for sel, exp_col_ddl in allowed:
            with self.subTest(allowed=sel):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    plan = generate_materialized_view(schema, f"CREATE VIEW v AS {sel};", dialect="postgres:18")
                self.assertIn(exp_col_ddl, plan.backing_table_ddl)

    def test_native_postgres_row_and_pseudotype_outputs_refused_and_named_composite_exact(self) -> None:
        import os

        dsn = os.environ.get("POSTGRES_DSN")
        if not dsn:
            self.skipTest("POSTGRES_DSN not set")
        tag = f"pgrec_{uuid.uuid4().hex[:8]}"
        t = f"t_{tag}"
        pair_t = f"pair_{tag}"
        fn_rec = f"mk_rec_{tag}"
        fn_void = f"mk_void_{tag}"
        conn = _connect(Dialect.POSTGRES, dsn)
        cur = conn.cursor()
        created_mvs: List[str] = []
        created_lvs: List[str] = []
        try:
            cur.execute("SHOW server_version_num")
            pg_ver = int(cur.fetchone()[0])
            cur.execute(f"CREATE TYPE {pair_t} AS (v text, g int)")
            cur.execute(f"CREATE TABLE {t} (id INT PRIMARY KEY, g INT, v TEXT)")
            cur.execute(
                f"CREATE FUNCTION {fn_rec}(int) RETURNS record LANGUAGE sql IMMUTABLE "
                f"AS $$ SELECT ROW($1, 'x') $$"
            )
            cur.execute(
                f"CREATE FUNCTION {fn_void}(int) RETURNS void LANGUAGE sql IMMUTABLE "
                f"AS $$ SELECT NULL::void $$"
            )
            cur.execute(f"INSERT INTO {t} VALUES (1, 10, 'a'), (2, 20, 'b'), (3, NULL, NULL)")
            conn.commit()

            mgr = MaterializedViewManager(conn, dialect=Dialect.POSTGRES)
            bad_sels: List[str] = [
                f"SELECT id, ROW(v, g) AS r FROM {t}",
                f"SELECT id, (v, g) AS r FROM {t}",
                f"SELECT id, ARRAY[ROW(v, g)] AS r FROM {t}",
                f"SELECT id, {fn_rec}(id) AS r FROM {t}",
                f"SELECT id, COALESCE({fn_rec}(id), NULL) AS r FROM {t}",
                f"WITH c AS (SELECT id, {fn_rec}(id) AS r FROM {t}) SELECT id, r FROM c",
                f"SELECT id, {fn_void}(id) AS r FROM {t}",
                f"SELECT id, public.{fn_void}(id) AS r FROM {t}",
                f"WITH c AS (SELECT id, {fn_void}(id) AS r FROM {t}) SELECT id, r FROM c",
                f"SELECT id, pg_catalog.void_in('') AS r FROM {t}",
            ]
            # MIN(record) and MIN(composite) -> record were added in PostgreSQL
            # 18; before, the engine itself rejects the view.
            min_record = [f"SELECT g, MIN(ROW(v, g)) AS r FROM {t} GROUP BY g",
                          f"SELECT g, MIN(ROW(v, g)::{pair_t}) AS r FROM {t} GROUP BY g"]
            if pg_ver >= 180000:
                bad_sels.extend(min_record)
            else:
                for idx, bad_sel in enumerate(min_record):
                    with self.subTest(rejected_by_engine=bad_sel):
                        with self.assertRaises(UnsupportedMaterializedViewError) as ctx:
                            mgr.register_view(f"CREATE VIEW mv_old_{idx}_{tag} AS {bad_sel};")
                        conn.rollback()
                        self.assertIn("function min(", str(ctx.exception).lower())
            for idx, bad_sel in enumerate(bad_sels):
                with self.subTest(refused_native=bad_sel):
                    with self.assertRaises(UnsupportedMaterializedViewError) as ctx:
                        mgr.register_view(f"CREATE VIEW mv_bad_{idx}_{tag} AS {bad_sel};")
                    conn.rollback()
                    self.assertIn("pseudo-type", str(ctx.exception).lower())

            # Volatile pg_catalog void-returning function is refused up front by the
            # PostgreSQL volatility guard (cannot be frozen in a materialized view).
            with self.subTest(refused_native_volatile=f"SELECT id, pg_catalog.pg_sleep(0) AS r FROM {t}"):
                with self.assertRaises(UnsupportedMaterializedViewError) as ctx:
                    mgr.register_view(f"CREATE VIEW mv_bad_sleep_{tag} AS SELECT id, pg_catalog.pg_sleep(0) AS r FROM {t};")
                conn.rollback()
                self.assertIn("volatile", str(ctx.exception).lower())

            good_specs = [
                ("named_comp", f"SELECT id, ROW(v, g)::{pair_t} AS r FROM {t}"),
                ("row_text", f"SELECT id, ROW(v, g)::text AS rt FROM {t}"),
                ("row_eq", f"SELECT id, (ROW(v, g) = ROW('a', 10)) AS eq FROM {t}"),
            ]
            pairs = []
            for label, sel in good_specs:
                mv, lv = f"mv_{label}_{tag}", f"lv_{label}_{tag}"
                mgr.register_view(f"CREATE VIEW {mv} AS {sel};")
                conn.commit()
                created_mvs.append(mv)
                cur.execute(f"CREATE VIEW {lv} AS {sel}")
                conn.commit()
                created_lvs.append(lv)
                pairs.append((label, mv, lv))

            def check(step: str) -> None:
                for label, mv, lv in pairs:
                    cur.execute(f"SELECT * FROM {mv} ORDER BY id")
                    got = [tuple(_exact(v) for v in r) for r in cur.fetchall()]
                    da = _description(cur)
                    cur.execute(f"SELECT * FROM {lv} ORDER BY id")
                    exp = [tuple(_exact(v) for v in r) for r in cur.fetchall()]
                    db = _description(cur)
                    cat_mv = _catalog_types(Dialect.POSTGRES, cur, mv)
                    cat_lv = _catalog_types(Dialect.POSTGRES, cur, lv)
                    conn.commit()
                    self.assertEqual(got, exp, f"PG {label} {step}: {got} != {exp}")
                    self.assertEqual(_metadata_mismatches(Dialect.POSTGRES, da, db), [], f"PG {label} {step} meta")
                    self.assertEqual(cat_mv, cat_lv, f"PG {label} {step} catalog: {cat_mv} != {cat_lv}")

            check("initial")
            cur.execute(f"INSERT INTO {t} VALUES (4, 30, 'c')")
            cur.execute(f"UPDATE {t} SET v = 'aa', g = 11 WHERE id = 1")
            conn.commit()
            check("after_ins_upd")
            cur.execute(f"INSERT INTO {t} VALUES (99, 99, 'rb')")
            conn.rollback()
            check("after_rollback")
            cur.execute(f"DELETE FROM {t} WHERE id = 2")
            conn.commit()
            check("after_delete")
        finally:
            conn.rollback()
            for mv in created_mvs:
                try:
                    MaterializedViewManager(conn, dialect=Dialect.POSTGRES).drop_view(mv)
                except Exception:
                    conn.rollback()
            for lv in created_lvs:
                cur.execute(f"DROP VIEW IF EXISTS {lv}")
            cur.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
            cur.execute(f"DROP FUNCTION IF EXISTS {fn_rec}(int)")
            cur.execute(f"DROP FUNCTION IF EXISTS {fn_void}(int)")
            cur.execute(f"DROP TYPE IF EXISTS {pair_t}")
            conn.commit()
            conn.close()


class PostgresWholeRowAndSystemColumnRefusalTests(unittest.TestCase):
    """PostgreSQL whole-row references and system columns must be refused
    explicitly at compilation/registration across all query clauses."""

    @engine_independent
    def test_postgres_whole_row_and_system_columns_refused_offline(self) -> None:
        schema = (
            'CREATE TABLE t (id INT PRIMARY KEY, g INT, junk INT, "CTID" INT, "Ctid" INT, "T" INT);'
            "CREATE TABLE t2 (id INT PRIMARY KEY, x INT);"
        )
        refused = (
            ("whole-row", "SELECT id, to_jsonb(t)::text AS e FROM t"),
            ("whole-row", "SELECT id, to_jsonb(t.*)::text AS e FROM t"),
            ("whole-row", "SELECT id, row_to_json(t)::text AS e FROM t"),
            ("whole-row", "SELECT id, (t).junk AS e FROM t"),
            ("whole-row", "SELECT id, ((t)).junk AS e FROM t"),
            ("whole-row", "SELECT id, (t).* FROM t"),
            ("whole-row", "SELECT id, junk(t) AS e FROM t"),
            ("whole-row", "SELECT id, t::text AS e FROM t"),
            ("whole-row", "SELECT id, t IS NULL AS e FROM t"),
            ("whole-row", "SELECT t FROM t"),
            ("whole-row", "SELECT COUNT(t.*) AS c FROM t"),
            ("whole-row", "SELECT a.id FROM t a WHERE (a).junk > 0"),
            ("whole-row", "SELECT id FROM t WHERE to_jsonb(t)::text <> ''"),
            ("whole-row", "SELECT g, COUNT(*) AS c FROM t GROUP BY g HAVING COUNT(to_jsonb(t)) > 0"),
            ("whole-row", "SELECT id, (SELECT to_jsonb(t)::text) AS e FROM t"),
            ("whole-row", "WITH c AS (SELECT id, to_jsonb(t)::text AS e FROM t) SELECT id, e FROM c"),
            ("whole-row", "WITH c AS (SELECT id, g FROM t) SELECT id, to_jsonb(c)::text AS e FROM c"),
            ("whole-row", "SELECT id, to_jsonb(s)::text AS e FROM (SELECT id, g FROM t) s"),
            # LATERAL / UNNEST / ROWS FROM / VALUES / parenthesized joins / outer modifiers
            ("whole-row", "SELECT t.id, x.k FROM t CROSS JOIN LATERAL jsonb_each(to_jsonb(t)) AS x(k, v)"),
            ("whole-row", "SELECT t.id, x.k FROM t, LATERAL jsonb_each(to_jsonb(t)) AS x(k, v)"),
            ("whole-row", "SELECT t.id, x.k FROM t LEFT JOIN LATERAL jsonb_each(to_jsonb(t)) AS x(k, v) ON true"),
            ("whole-row", "SELECT t.id, x.k FROM t, ROWS FROM (jsonb_each(to_jsonb(t))) AS x(k, v)"),
            ("whole-row", "SELECT t.id, to_jsonb(s)::text AS e FROM t, LATERAL (SELECT t.g) AS s"),
            ("whole-row", 'SELECT t.id, to_jsonb(x)::text AS e FROM t CROSS JOIN LATERAL jsonb_each_text(\'{"a":"1"}\'::jsonb) AS x(k, v)'),
            ("whole-row", "SELECT id FROM t UNION SELECT id FROM t OFFSET (SELECT COUNT(to_jsonb(t)) FROM t)"),
            ("whole-row", "SELECT t.id, to_jsonb(t)::text AS e FROM (t JOIN t2 ON t.id = t2.id)"),
            ("whole-row", "SELECT t.id, to_jsonb(t2)::text AS e FROM t JOIN (t2 JOIN t t3 ON t2.id = t3.id) ON t.id = t2.id"),
            ("whole-row", "SELECT a.id, to_jsonb(a)::text AS e FROM (t AS a)"),
            ("whole-row", 'SELECT a.id, to_jsonb(a)::text AS e FROM t AS a(id, "A", junk)'),
            ("whole-row", 'SELECT id, to_jsonb("t")::text AS e FROM t'),
            ("whole-row", "SELECT id AS t, COUNT(*) AS c FROM t GROUP BY (t)"),
            ("system column", "SELECT id, ctid FROM t"),
            ("system column", "SELECT id, ctid::text AS e FROM t"),
            ("system column", "SELECT g, COUNT(ctid) AS c FROM t GROUP BY g"),
            ("system column", "SELECT COUNT(*) AS c FROM t GROUP BY ctid"),
            ("system column", "SELECT id, t.ctid::text AS e FROM t"),
            ("system column", "SELECT id, public.t.ctid::text AS e FROM public.t"),
            ("system column", 'SELECT id, "ctid"::text AS e FROM t'),
            ("system column", "SELECT id, xmin::text AS e FROM t"),
            ("system column", "SELECT id, xmax::text AS e FROM t"),
            ("system column", "SELECT id, cmin::text AS e FROM t"),
            ("system column", "SELECT id, cmax::text AS e FROM t"),
            ("system column", "SELECT id, tableoid::regclass::text AS e FROM t"),
            ("system column", "SELECT a.id FROM t a WHERE a.ctid > '(0,0)'"),
            ("system column", "SELECT id, ROW_NUMBER() OVER (ORDER BY ctid) AS rn FROM t"),
            ("system column", "SELECT a.id FROM t a JOIN t2 b ON a.id = b.id AND a.xmin::text <> ''"),
            ("system column", "WITH c AS (SELECT id, ctid FROM t) SELECT id FROM c"),
            ("system column", "SELECT id FROM t UNION SELECT id FROM t WHERE xmax::text <> ''"),
            ("system column", "SELECT t.id, x.v FROM t, LATERAL unnest(ARRAY[ctid::text]) AS x(v)"),
            ("system column", "SELECT t.id, x.v FROM t, unnest(ARRAY[ctid::text]) AS x(v)"),
            ("system column", "SELECT t.id, v.x FROM t CROSS JOIN LATERAL (VALUES (ctid::text)) AS v(x)"),
            ("system column", "SELECT t.id, v.x FROM t, LATERAL (VALUES (t.ctid::text)) v(x)"),
            ("system column", "WITH c(x) AS (VALUES ((SELECT COUNT(ctid) FROM t))) SELECT t.id FROM t CROSS JOIN c"),
            ("system column", "SELECT id FROM t UNION SELECT id FROM t ORDER BY (SELECT COUNT(ctid) FROM t)"),
            ("system column", "SELECT id FROM t UNION SELECT id FROM t LIMIT (SELECT COUNT(ctid) FROM t)"),
            ("system column", "SELECT id FROM t UNION SELECT id FROM t FETCH FIRST (SELECT COUNT(ctid) FROM t) ROWS ONLY"),
            ("system column", "SELECT s.id FROM (SELECT id FROM t UNION SELECT id FROM t LIMIT (SELECT COUNT(ctid) FROM t)) s"),
            ("system column", "SELECT s.id FROM ((SELECT id FROM t) ORDER BY (SELECT COUNT(ctid) FROM t)) s"),
            ("system column", "SELECT t.id, t.ctid::text AS e FROM (t JOIN t2 ON t.id = t2.id)"),
            ("system column", "SELECT t.id FROM (t JOIN t2 ON t.id = t2.id AND t.ctid > '(0,0)')"),
            ("system column", "SELECT t.id, t2.ctid::text AS e FROM t JOIN (t2 JOIN t t3 ON t2.id = t3.id) ON t.id = t2.id"),
            ("system column", "WITH c AS (SELECT id, g AS ctid FROM t) SELECT c.id, (SELECT ctid::text FROM t2 WHERE t2.id = c.id) AS e FROM c"),
            ("system column", "WITH c AS (SELECT id, g AS ctid FROM t) SELECT c.id FROM c WHERE EXISTS (SELECT 1 FROM t2 WHERE ctid > '(0,0)')"),
            ("system column", 'WITH "T" AS (SELECT id, x FROM t2) SELECT t.id, t.ctid::text AS e FROM t JOIN t2 ON t.id = t2.id'),
            ("system column", 'WITH c(id, "CTID") AS (SELECT id, g FROM t) SELECT c.id, ctid::text AS e FROM c JOIN t ON c.id = t.id'),
            ("system column", 'SELECT a.id, ctid::text AS e FROM t AS a(id, "CTID", junk)'),
            ("system column", 'SELECT s.id, ctid::text AS e FROM (SELECT id, g AS "CTID" FROM t) s JOIN t ON s.id = t.id'),
        )
        for expected_phrase, sel in refused:
            with self.subTest(refused=sel):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    with self.assertRaises(UnsupportedMaterializedViewError) as ctx:
                        generate_materialized_view(schema, f"CREATE VIEW v AS {sel};", dialect="postgres:18")
                self.assertIn(expected_phrase, str(ctx.exception).lower())

        # Positive controls must remain allowed.
        pos_schema = (
            'CREATE TABLE t (id INT PRIMARY KEY, t INT, s INT, a INT, g INT, "CTID" INT, p my_pair);'
            "CREATE TABLE t2 (id INT PRIMARY KEY, g INT);"
        )
        allowed = (
            "SELECT * FROM t",
            "SELECT t.* FROM t",
            "SELECT id, t, to_jsonb(t)::text AS jt FROM t",
            'SELECT id, "CTID" AS c FROM t',
            "SELECT id, (p).a AS pa FROM t",
            "SELECT COUNT(*) AS c FROM t",
            "SELECT id AS t2 FROM t2 ORDER BY t2",
            "SELECT id AS t FROM t ORDER BY t",
            "SELECT id AS t2, COUNT(*) AS c FROM t2 GROUP BY ROLLUP (t2)",
            "SELECT id AS t2, COUNT(*) AS c FROM t2 GROUP BY CUBE (t2)",
            "SELECT id AS t2, COUNT(*) AS c FROM t2 GROUP BY GROUPING SETS ((t2), ())",
            "SELECT id, s FROM (SELECT * FROM t) s",
            "WITH s AS (SELECT * FROM t) SELECT id, s FROM s",
            "SELECT id, s FROM (SELECT t.* FROM t) s",
            "SELECT id, t FROM (SELECT * FROM t) t",
            "SELECT a.x, a FROM t AS a(x) JOIN t2 ON a.x = t2.id",
            "WITH c1 AS (SELECT id, g AS ctid FROM t), c2 AS (SELECT * FROM c1) SELECT c2.id, ctid AS x FROM c2 JOIN t2 ON c2.id = t2.id",
            "WITH c1 AS (SELECT id, g AS t2 FROM t), c2 AS (SELECT * FROM c1) SELECT c2.id, t2 AS x FROM c2 JOIN t2 ON c2.id = t2.id",
            "SELECT s.id, t2 AS x FROM (SELECT * FROM (SELECT id, g AS t2 FROM t) inner_s) s JOIN t2 ON s.id = t2.id",
            "WITH lower AS (SELECT DISTINCT id, LOWER(g::text) FROM t) SELECT id, lower FROM lower",
            "WITH c AS (SELECT id, g AS ctid FROM t) SELECT id, ctid FROM c",
            "WITH c AS (SELECT id, g AS ctid FROM t) SELECT c.id, c.ctid FROM c",
            "SELECT t.id, t2.g FROM t JOIN t2 USING (id)",
        )
        for sel in allowed:
            with self.subTest(allowed=sel):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    plan = generate_materialized_view(pos_schema, f"CREATE VIEW v AS {sel};", dialect="postgres:18")
                self.assertTrue(plan.backing_table_ddl)


class PostgresStableAndSessionDependentExprRefusalTests(unittest.TestCase):
    """Offline coverage for PostgreSQL STABLE / session-dependent expression refusal."""

    @engine_independent
    def test_postgres_stable_and_session_dependent_exprs_refused_offline(self) -> None:
        schema = (
            "CREATE TABLE t ("
            "  id INT PRIMARY KEY, g INT, v INT, s TEXT, s_arr TEXT[], "
            "  ts TIMESTAMPTZ, ts2 TIMESTAMPTZ, ts_no TIMESTAMP, ts_no2 TIMESTAMP, "
            "  d DATE, d2 DATE, tm TIME, tmtz TIMETZ, iv INTERVAL, iv2 INTERVAL, "
            "  m MONEY, m_arr MONEY[], ts_arr TIMESTAMPTZ[], d_arr DATE[], v_arr INT[], "
            "  ts_rng TSTZRANGE, ts_mrng TSTZMULTIRANGE, rc REGCLASS, o OID, "
            '  "user" INT, "current_role" INT'
            ");"
            "CREATE TABLE u ("
            "  id INT PRIMARY KEY, ts TIMESTAMPTZ, ts_no TIMESTAMP, d DATE, tm TIME, tmtz TIMETZ, s TEXT"
            ");"
        )
        refused = (
            # Explicit temporal casts depending on TimeZone
            ("timezone", "SELECT id, CAST(ts AS DATE) AS e FROM t"),
            ("timezone", "SELECT id, ts::date AS e FROM t"),
            ("timezone", "SELECT id, date(ts) AS e FROM t"),
            ("timezone", "SELECT id, pg_catalog.date(ts) AS e FROM t"),
            ("timezone", "SELECT id, ts::timestamp AS e FROM t"),
            ("timezone", "SELECT id, ts::timestamp without time zone AS e FROM t"),
            ("timezone", "SELECT id, timestamp(ts) AS e FROM t"),
            ("timezone", "SELECT id, ts::time AS e FROM t"),
            ("timezone", "SELECT id, time(ts) AS e FROM t"),
            ("timezone", "SELECT id, ts::timetz AS e FROM t"),
            ("timezone", "SELECT id, timetz(ts) AS e FROM t"),
            ("timezone", "SELECT id, d::timestamptz AS e FROM t"),
            ("timezone", "SELECT id, timestamptz(d) AS e FROM t"),
            ("timezone", "SELECT id, ts_no::timestamptz AS e FROM t"),
            ("timezone", "SELECT id, tm::timetz AS e FROM t"),
            # Text formatting casts (TimeZone / DateStyle / IntervalStyle / lc_monetary)
            ("text", "SELECT id, CAST(ts AS TEXT) AS e FROM t"),
            ("text", "SELECT id, ts::varchar(50) AS e FROM t"),
            ("text", "SELECT id, ts::char(30) AS e FROM t"),
            ("text", "SELECT id, ts::bpchar AS e FROM t"),
            ("text", "SELECT id, ts::name AS e FROM t"),
            ("text", "SELECT id, text(ts) AS e FROM t"),
            ("text", "SELECT id, ts_no::text AS e FROM t"),
            ("text", "SELECT id, d::text AS e FROM t"),
            ("text", "SELECT id, iv::text AS e FROM t"),
            ("text", "SELECT id, m::text AS e FROM t"),
            ("text", "SELECT id, (ts AT TIME ZONE 'UTC')::text AS e FROM t"),
            ("text", "SELECT id, ts_arr::text AS e FROM t"),
            ("text", "SELECT id, ARRAY[ts]::text AS e FROM t"),
            ("text", "SELECT id, ts_rng::text AS e FROM t"),
            ("text", "SELECT id, tstzrange(ts, ts2)::text AS e FROM t"),
            ("text", "SELECT id, ts_mrng::text AS e FROM t"),
            ("text", "SELECT id, ROW(id, ts)::text AS e FROM t"),
            ("text", "SELECT id, (id, ts)::text AS e FROM t"),
            ("text", "SELECT id, ARRAY_AGG(ts ORDER BY id)::text AS e FROM t GROUP BY id"),
            # Non-literal / ambiguous text parsing casts
            ("parsing", "SELECT id, s::date AS e FROM t"),
            ("parsing", "SELECT id, s::timestamp AS e FROM t"),
            ("parsing", "SELECT id, s::timestamptz AS e FROM t"),
            ("parsing", "SELECT id, s::time AS e FROM t"),
            ("parsing", "SELECT id, s::timetz AS e FROM t"),
            ("parsing", "SELECT id, s::interval AS e FROM t"),
            ("parsing", "SELECT id, s::money AS e FROM t"),
            ("parsing", "SELECT id, s::xml AS e FROM t"),
            ("parsing", "SELECT id, s::regclass AS e FROM t"),
            ("parsing", "SELECT id, '2024-03-05 20:00:00'::timestamptz AS e FROM t"),
            ("parsing", "SELECT id, '05/03/2024'::date AS e FROM t"),
            ("parsing", "SELECT id, 'today'::date AS e FROM t"),
            ("parsing", "SELECT id, 'now'::timestamptz AS e FROM t"),
            ("parsing", "SELECT id, ('2024-03-05'::text)::date AS e FROM t"),
            # Numeric <-> MONEY (lc_monetary)
            ("lc_monetary", "SELECT id, v::money AS e FROM t"),
            ("lc_monetary", "SELECT id, m::numeric AS e FROM t"),
            # Implicit mixed-timezone coercions
            ("timezone", "SELECT id, COALESCE(ts_no, ts) AS e FROM t"),
            ("timezone", "SELECT id, COALESCE(d, ts) AS e FROM t"),
            ("timezone", "SELECT id, COALESCE(tm, tmtz) AS e FROM t"),
            ("timezone", "SELECT id, NULLIF(ts, ts_no) AS e FROM t"),
            ("timezone", "SELECT id, GREATEST(ts, ts_no) AS e FROM t"),
            ("timezone", "SELECT id, LEAST(ts, d) AS e FROM t"),
            ("timezone", "SELECT id, ARRAY[ts, ts_no] AS e FROM t"),
            ("timezone", "SELECT id, CASE WHEN g = 1 THEN ts ELSE ts_no END AS e FROM t"),
            ("timezone", "SELECT id, CASE ts WHEN ts_no THEN 1 ELSE 0 END AS e FROM t"),
            ("timezone", "SELECT id FROM t WHERE ts = ts_no"),
            ("timezone", "SELECT id FROM t WHERE ts > d"),
            ("timezone", "SELECT id FROM t WHERE ts IS DISTINCT FROM ts_no"),
            ("timezone", "SELECT id FROM t WHERE ts BETWEEN ts_no AND ts_no2"),
            ("timezone", "SELECT id FROM t WHERE ts IN (ts_no, ts_no2)"),
            ("timezone", "SELECT id FROM t WHERE ts IN (SELECT ts_no FROM u)"),
            ("timezone", "SELECT t.id FROM t JOIN u ON t.ts = u.ts_no"),
            ("timezone", "SELECT id, ts FROM t UNION SELECT id, ts_no FROM u"),
            ("timezone", "SELECT id, d FROM t UNION ALL SELECT id, ts FROM u"),
            ("timezone", "SELECT id, tm FROM t INTERSECT SELECT id, tmtz FROM u"),
            # Temporal / formatting / JSON functions
            ("date_trunc", "SELECT id, DATE_TRUNC('day', ts) AS e FROM t"),
            ("date_trunc", "SELECT id, pg_catalog.date_trunc('day', ts) AS e FROM t"),
            ("extract", "SELECT id, EXTRACT(DAY FROM ts) AS e FROM t"),
            ("extract", "SELECT id, DATE_PART('day', ts) AS e FROM t"),
            ("date_part", "SELECT id, pg_catalog.date_part('day', ts) AS e FROM t"),
            ("to_char", "SELECT id, TO_CHAR(ts, 'YYYY-MM-DD') AS e FROM t"),
            ("to_char", "SELECT id, TO_CHAR(v, '999') AS e FROM t"),
            ("to_char", "SELECT id, pg_catalog.to_char(ts, 'YYYY-MM-DD') AS e FROM t"),
            ("to_date", "SELECT id, TO_DATE(s, 'YYYY-MM-DD') AS e FROM t"),
            ("to_timestamp", "SELECT id, TO_TIMESTAMP(s, 'YYYY-MM-DD') AS e FROM t"),
            ("date_add", "SELECT id, DATE_ADD(ts, INTERVAL '1 day') AS e FROM t"),
            ("date_subtract", "SELECT id, DATE_SUBTRACT(ts, INTERVAL '1 day') AS e FROM t"),
            ("age", "SELECT id, AGE(ts) AS e FROM t"),
            ("timezone", "SELECT id, TIMEZONE(ts) AS e FROM t"),
            ("time zone", "SELECT id, tmtz AT TIME ZONE 'America/New_York' AS e FROM t"),
            ("timezone", "SELECT id, pg_catalog.timezone('America/New_York', tmtz) AS e FROM t"),
            ("interval", "SELECT id, ts + INTERVAL '1 day' AS e FROM t"),
            ("interval", "SELECT id, INTERVAL '1 day' + ts AS e FROM t"),
            ("interval", "SELECT id, ts - iv AS e FROM t"),
            ("make_timestamptz", "SELECT id, MAKE_TIMESTAMPTZ(2024, 3, 5, 20, 0, 0) AS e FROM t"),
            ("generate_series", "SELECT t.id, gs.x FROM t, LATERAL generate_series(t.ts, t.ts2, INTERVAL '1 day') AS gs(x)"),
            ("session", "SELECT id, CONCAT(ts, '') AS e FROM t"),
            ("session", "SELECT id, CONCAT_WS(',', id, ts) AS e FROM t"),
            ("session", "SELECT id, FORMAT('%s', ts) AS e FROM t"),
            ("session", "SELECT id, ts || '!' AS e FROM t"),
            ("session", "SELECT id, d || '!' AS e FROM t"),
            ("session", "SELECT id, TO_JSON(ts) AS e FROM t"),
            ("session", "SELECT id, TO_JSONB(ts) AS e FROM t"),
            ("session", "SELECT id, TO_JSONB(iv) AS e FROM t"),
            ("session", "SELECT id, JSONB_BUILD_OBJECT('t', ts) AS e FROM t"),
            ("session", "SELECT id, JSONB_BUILD_ARRAY(ts) AS e FROM t"),
            ("session", "SELECT g, JSON_AGG(ts ORDER BY id) AS e FROM t GROUP BY g"),
            ("session", "SELECT g, JSONB_AGG(ts ORDER BY id) AS e FROM t GROUP BY g"),
            ("session", "SELECT g, JSONB_OBJECT_AGG(id, ts) AS e FROM t GROUP BY g"),
            # Session value / state functions
            ("session", "SELECT id, CURRENT_USER AS e FROM t"),
            ("session", "SELECT id, SESSION_USER AS e FROM t"),
            ("session", "SELECT id, CURRENT_ROLE AS e FROM t"),
            ("session", "SELECT id, CURRENT_CATALOG AS e FROM t"),
            ("session", "SELECT id, CURRENT_SCHEMA AS e FROM t"),
            ("session", "SELECT id, CURRENT_DATABASE() AS e FROM t"),
            ("session", "SELECT id, LOCALTIMESTAMP AS e FROM t"),
            ("session", "SELECT id, LOCALTIME AS e FROM t"),
            ("session", "SELECT id, CURRENT_SETTING('timezone') AS e FROM t"),
            ("session", "SELECT id, TXID_CURRENT() AS e FROM t"),
            ("session", "SELECT id, STATEMENT_TIMESTAMP() AS e FROM t"),
            ("session", "SELECT id, TRANSACTION_TIMESTAMP() AS e FROM t"),
            # Propagation across clauses, CTEs, derived tables, aggregates, ranges, arrays, UNNEST
            ("timezone", "SELECT id FROM t WHERE CAST(ts AS DATE) = DATE '2024-03-05'"),
            ("timezone", "SELECT CAST(ts AS DATE) AS d_out, COUNT(*) AS c FROM t GROUP BY CAST(ts AS DATE)"),
            ("timezone", "SELECT g, COUNT(*) AS c FROM t GROUP BY g HAVING MIN(ts)::date > DATE '2024-01-01'"),
            ("timezone", "SELECT id, ts FROM t ORDER BY ts::date"),
            ("timezone", "SELECT DISTINCT ON (ts::date) id, ts FROM t ORDER BY ts::date, id"),
            ("timezone", "WITH c AS (SELECT id, ts FROM t) SELECT id, c.ts::date AS d_out FROM c"),
            ("timezone", "WITH c(a, b) AS (SELECT id, ts FROM t) SELECT a, b::date AS d_out FROM c"),
            ("timezone", "SELECT sub.ts::date AS d_out FROM (SELECT id, ts FROM t) AS sub"),
            ("timezone", "SELECT id, (SELECT u.ts FROM u WHERE u.id = t.id LIMIT 1)::date AS d_out FROM t"),
            ("timezone", "SELECT id, lower(ts_rng)::date AS d_out FROM t"),
            ("timezone", "SELECT id, ts_arr[1]::date AS d_out FROM t"),
            ("timezone", "SELECT t.id, u_el.x::date AS d_out FROM t, UNNEST(t.ts_arr) AS u_el(x)"),
            ("timezone", "SELECT g, MIN(ts)::date AS d_out FROM t GROUP BY g"),
            ("timezone", "SELECT id, ((ts_no AT TIME ZONE 'UTC'))::date AS d_out FROM t"),
            ("timezone", "SELECT id, DATE_TRUNC('day', ts, 'UTC')::date AS d_out FROM t"),
            # Array casts, preferred-type promotions, string/window/array propagation,
            # OVERLAPS, ANY/ALL, RANGE INTERVAL window frames, untyped literals, LATERAL VALUES
            ("text", "SELECT id, ts_arr::text[] AS e FROM t"),
            ("timezone", "SELECT id, ts_arr::date[] AS e FROM t"),
            ("timezone", "SELECT id, ARRAY[ts]::date[] AS e FROM t"),
            ("timezone", "SELECT id, d_arr::timestamptz[] AS e FROM t"),
            ("parsing", "SELECT id, s_arr::date[] AS e FROM t"),
            ("lc_monetary", "SELECT id, v_arr::money[] AS e FROM t"),
            ("lc_monetary", "SELECT id, m_arr::numeric[] AS e FROM t"),
            ("timezone", "SELECT id, (ts_arr || ts)::date[] AS e FROM t"),
            ("timezone", "SELECT id, d AT TIME ZONE 'UTC' AS e FROM t"),
            ("timezone", "SELECT id, tm AT TIME ZONE 'UTC' AS e FROM t"),
            ("timezone", "SELECT id, tm AT TIME ZONE INTERVAL '2 hours' AS e FROM t"),
            ("time zone", "SELECT id, tmtz AT TIME ZONE TRIM(s) AS e FROM t"),
            ("timezone", "SELECT id, DATE_TRUNC('day', d) AS e FROM t"),
            ("timezone", "SELECT id, DATE_TRUNC('day', d, 'UTC') AS e FROM t"),
            ("timezone", "SELECT id, DATE_TRUNC('day', ts_no, 'UTC') AS e FROM t"),
            ("timezone", "SELECT id, DATE_ADD(d, INTERVAL '1 day') AS e FROM t"),
            ("timezone", "SELECT id, DATE_ADD(d, INTERVAL '1 day', 'UTC') AS e FROM t"),
            ("timezone", "SELECT id, DATE_ADD(ts_no, INTERVAL '1 day', 'UTC') AS e FROM t"),
            ("timezone", "SELECT id, DATE_BIN(INTERVAL '1 hour', d, d2) AS e FROM t"),
            ("timezone", "SELECT id, DATE_BIN(INTERVAL '1 hour', ts_no, ts) AS e FROM t"),
            ("timezone", "SELECT t.id, gs.x FROM t, LATERAL generate_series(t.d, t.d2, INTERVAL '1 day') AS gs(x)"),
            ("timezone", "SELECT t.id, gs.x FROM t, LATERAL generate_series(t.ts_no, t.ts_no2, INTERVAL '1 day', 'UTC') AS gs(x)"),
            ("timezone", "SELECT id, tstzrange(d, d2) AS e FROM t"),
            ("timezone", "SELECT id, AGE(d, ts) AS e FROM t"),
            ("timezone", "SELECT id, timestamptz(d, tm) AS e FROM t"),
            ("overlaps", "SELECT id, (ts, iv) OVERLAPS (ts2, iv2) AS e FROM t"),
            ("timezone", "SELECT id, (d, d2) OVERLAPS (ts, ts2) AS e FROM t"),
            ("parsing", "SELECT id, TRIM(s)::date AS e FROM t"),
            ("parsing", "SELECT id, SUBSTRING(s, 1, 10)::timestamptz AS e FROM t"),
            ("parsing", "SELECT id, REPLACE(s, '/', '-')::date AS e FROM t"),
            ("parsing", "SELECT id, LEFT(s, 10)::date AS e FROM t"),
            ("parsing", "SELECT id, SPLIT_PART(s, ',', 1)::date AS e FROM t"),
            ("parsing", "SELECT id, BTRIM(s)::date AS e FROM t"),
            ("timezone", "SELECT id, LAG(ts) OVER (ORDER BY id)::date AS e FROM t"),
            ("timezone", "SELECT id, FIRST_VALUE(ts) OVER (ORDER BY id)::date AS e FROM t"),
            ("text", "SELECT id, ARRAY_APPEND(ts_arr, ts)::text AS e FROM t"),
            ("text", "SELECT id, ARRAY_PREPEND(ts, ts_arr)::text AS e FROM t"),
            ("text", "SELECT id, ARRAY_CAT(ts_arr, ts_arr)::text AS e FROM t"),
            ("timezone", "SELECT id, (d + tmtz)::date AS e FROM t"),
            ("timezone", "SELECT id, (d + tm)::timestamptz AS e FROM t"),
            ("text", "SELECT id, (d + tm)::text AS e FROM t"),
            ("text", "SELECT id, CHAR(ts) AS e FROM t"),
            ("array_to_string", "SELECT id, ARRAY_TO_STRING(ts_arr, ',') AS e FROM t"),
            ("quote_literal", "SELECT id, QUOTE_LITERAL(ts) AS e FROM t"),
            ("json", "SELECT id, JSON_OBJECT('a': ts) AS e FROM t"),
            ("json", "SELECT g, JSON_OBJECTAGG(id: ts) AS e FROM t GROUP BY g"),
            ("json", "SELECT g, JSON_ARRAYAGG(ts) AS e FROM t GROUP BY g"),
            ("text", "SELECT id, rc::text AS e FROM t"),
            ("text", "SELECT id, o::regclass::text AS e FROM t"),
            ("parsing", "SELECT id, '2024-03-05'::timestamptz AS e FROM t"),
            ("parsing", "SELECT id, '2024-03-05 20:00:00 UTC'::timestamptz AS e FROM t"),
            ("parsing", "SELECT id, d FROM t WHERE d = '05/03/2024'"),
            ("parsing", "SELECT id, ts FROM t WHERE ts = '2024-03-05 20:00:00'"),
            ("timezone", "SELECT id FROM t WHERE ts = ANY(ARRAY[ts_no])"),
            ("timezone", "SELECT id FROM t WHERE ts = ANY(SELECT ts_no FROM u)"),
            ("timezone", "SELECT id FROM t WHERE ts > ALL(SELECT d FROM u)"),
            ("timezone", "SELECT t.id FROM (t JOIN u ON t.ts = u.ts_no)"),
            ("timezone", "SELECT t.id, v.x::date AS e FROM t CROSS JOIN LATERAL (VALUES (t.ts)) AS v(x)"),
            ("range window", "SELECT id, SUM(v) OVER (ORDER BY ts RANGE BETWEEN INTERVAL '1 day' PRECEDING AND CURRENT ROW) AS e FROM t"),
            ("session", "SELECT id, user AS e FROM t"),
        )
        for expected_kw, sel in refused:
            with self.subTest(refused=sel):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    with self.assertRaises(UnsupportedMaterializedViewError) as ctx:
                        generate_materialized_view(schema, f"CREATE VIEW v AS {sel};", dialect="postgres:18")
                self.assertIn(expected_kw, str(ctx.exception).lower())

        # Positive controls: IMMUTABLE temporal / formatting expressions must stay allowed.
        allowed = (
            "SELECT id, ts, ts_no, d, tm, tmtz, iv, m FROM t",
            "SELECT g, MIN(ts) AS mn_ts, MAX(ts) AS mx_ts, COUNT(*) AS c FROM t GROUP BY g",
            "SELECT id, ts AT TIME ZONE 'UTC' AS ts_utc FROM t",
            "SELECT id, CAST(ts AT TIME ZONE 'UTC' AS DATE) AS d_utc FROM t",
            "SELECT id, (ts AT TIME ZONE 'UTC')::time AS tm_utc FROM t",
            "SELECT id, DATE_TRUNC('day', ts, 'UTC') AS dt3 FROM t",
            "SELECT id, DATE_TRUNC('day', ts AT TIME ZONE 'UTC') AS dt_utc FROM t",
            "SELECT id, DATE_TRUNC('day', ts_no) AS dt_no FROM t",
            "SELECT id, DATE_TRUNC('hour', iv) AS dt_iv FROM t",
            "SELECT id, EXTRACT(DAY FROM ts AT TIME ZONE 'UTC') AS ext_utc FROM t",
            "SELECT id, EXTRACT(DAY FROM d) AS ext_d FROM t",
            "SELECT id, EXTRACT(HOUR FROM ts_no) AS ext_tsno FROM t",
            "SELECT id, EXTRACT(HOUR FROM tm) AS ext_tm FROM t",
            "SELECT id, EXTRACT(HOUR FROM tmtz) AS ext_tmtz FROM t",
            "SELECT id, EXTRACT(EPOCH FROM iv) AS ext_iv FROM t",
            "SELECT id, DATE_ADD(ts, INTERVAL '1 day', 'UTC') AS da3 FROM t",
            "SELECT id, CAST(DATE_SUBTRACT(ts, INTERVAL '1 day', 'UTC') AS TIMESTAMPTZ) AS ds3 FROM t",
            "SELECT id, DATE_BIN(INTERVAL '1 hour', ts, '2024-01-01 00:00:00+00'::timestamptz) AS db FROM t",
            "SELECT id, ts - ts2 AS diff_ts FROM t",
            "SELECT id, ts_no + iv AS add_tsno FROM t",
            "SELECT id, d + iv AS add_div FROM t",
            "SELECT id, d + 7 AS add_dint FROM t",
            "SELECT id, iv + iv2 AS add_iv FROM t",
            "SELECT id, CAST(AGE(ts, ts2) AS INTERVAL) AS age2 FROM t",
            "SELECT id, CAST(TIMEZONE('UTC', ts) AS TIMESTAMP) AS tz2 FROM t",
            "SELECT id, tmtz AT TIME ZONE INTERVAL '2 hours' AS tmtz_iv FROM t",
            "SELECT id, TO_TIMESTAMP(v) AS ut FROM t",
            "SELECT id, ts::timestamptz(0) AS ts0 FROM t",
            "SELECT id, ts_no::date AS tsno_d FROM t",
            "SELECT id, ts_no::time AS tsno_tm FROM t",
            "SELECT id, d::timestamp AS d_tsno FROM t",
            "SELECT id, tmtz::time AS tmtz_tm FROM t",
            "SELECT id, COALESCE(ts, ts2) AS co_ts FROM t",
            "SELECT id, COALESCE(d, ts_no) AS co_dts FROM t",
            "SELECT id, ARRAY[ts, ts2] AS arr_ts FROM t",
            "SELECT id, ts_arr || ARRAY[ts] AS cat_arr FROM t",
            "SELECT id, CONCAT(s, 'x') AS cat_s FROM t",
            "SELECT id, CONCAT_WS(',', s, id::text) AS catws_s FROM t",
            "SELECT id, FORMAT('%s:%s', s, id) AS fmt_s FROM t",
            "SELECT id, s || '!' AS dpipe_s FROM t",
            "SELECT id, ROW(id, v)::text AS row_int_txt FROM t",
            "SELECT id, TO_JSONB(d)::jsonb AS jb_d, TO_JSONB(ts_no)::jsonb AS jb_tsno, TO_JSONB(v)::jsonb AS jb_v FROM t",
            "SELECT id, ts FROM t WHERE ts > '2024-03-05 20:00:00+00'::timestamptz AND d >= '2024-03-05'::date",
            "WITH c AS (SELECT id, ts AT TIME ZONE 'UTC' AS ts_u FROM t) SELECT id, ts_u::date AS d_u FROM c",
            "SELECT id, d FROM t UNION SELECT id, ts_no FROM u",
            "SELECT id, ts FROM t UNION SELECT id, ts FROM u",
            'SELECT id, "user" AS u_col, "current_role" AS cr_col FROM t',
            "SELECT id, d + tm AS d_tm, d + tmtz AS d_tmtz, d - d2 AS d_diff, d + v AS d_plus FROM t",
            "SELECT id, (d, d2) OVERLAPS (ts_no, ts_no2) AS ov1, (ts, ts2) OVERLAPS (ts, ts2) AS ov2 FROM t",
            "SELECT id, ARRAY_TO_STRING(s_arr, ',') AS s_join, CHR(65) AS c_a FROM t",
        )
        for sel in allowed:
            with self.subTest(allowed=sel):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    plan = generate_materialized_view(schema, f"CREATE VIEW v AS {sel};", dialect="postgres:18")
                self.assertTrue(plan.backing_table_ddl)

        # Verify exact PostgreSQL temporal expression storage-type inference
        # (never silently falling back to TEXT for short- or long-form spellings).
        p_types = generate_materialized_view(
            schema,
            "CREATE VIEW v_pg_tt AS SELECT id, "
            "ts AT TIME ZONE 'UTC' AS atz_ts, "
            "ts_no AT TIME ZONE 'UTC' AS atz_tstz, "
            "tmtz AT TIME ZONE INTERVAL '2 hours' AS atz_tmtz, "
            "DATE_TRUNC('day', ts, 'UTC') AS dt_tstz, "
            "DATE_TRUNC('day', ts_no) AS dt_ts, "
            "DATE_ADD(ts, iv, 'UTC') AS da_tstz, "
            "ts - ts2 AS sub_tstz, "
            "d - d2 AS sub_d, "
            "d + v AS add_dv, "
            "d + tm AS add_dtm, "
            "d + tmtz AS add_dtmtz, "
            "EXTRACT(DAY FROM d) AS ext_d, "
            "DATE_PART('day', d) AS dp_d "
            "FROM t;",
            dialect="postgres:18",
        )
        ddl_tt = p_types.backing_table_ddl
        self.assertRegex(ddl_tt, r"\batz_ts TIMESTAMP\b")
        self.assertRegex(ddl_tt, r"\batz_tstz TIMESTAMP WITH TIME ZONE\b")
        self.assertRegex(ddl_tt, r"\batz_tmtz TIME WITH TIME ZONE\b")
        self.assertRegex(ddl_tt, r"\bdt_tstz TIMESTAMP WITH TIME ZONE\b")
        self.assertRegex(ddl_tt, r"\bdt_ts TIMESTAMP\b")
        self.assertRegex(ddl_tt, r"\bda_tstz TIMESTAMP WITH TIME ZONE\b")
        self.assertRegex(ddl_tt, r"\bsub_tstz INTERVAL\b")
        self.assertRegex(ddl_tt, r"\bsub_d INT(?:EGER)?\b")
        self.assertRegex(ddl_tt, r"\badd_dv DATE\b")
        self.assertRegex(ddl_tt, r"\badd_dtm TIMESTAMP\b")
        self.assertRegex(ddl_tt, r"\badd_dtmtz TIMESTAMP WITH TIME ZONE\b")
        self.assertRegex(ddl_tt, r"\bext_d NUMERIC\b")
        self.assertRegex(ddl_tt, r"\bdp_d DOUBLE PRECISION\b")

    @engine_independent
    def test_pg_guc_output_server_classifier_and_fail_closed_offline(self) -> None:
        """Offline unit test for matview.binding._pg_guc_output: recursive pg_type
        classification (including container targets text[], composites, regtype, timetz,
        JSON_OBJECT), fail-closed on unprobeable OIDs and parse errors, and timeout
        propagation via BindFailure."""
        from types import SimpleNamespace
        from matview.binding import BindFailure
        from matview.binding._pg_guc_output import check_guc_output_in_transaction

        # OIDs: 25=text, 701=float8, 1083=time, 1266=timetz, 2206=regtype,
        # 1009=text[], 1022=float8[], 9001=mood(enum), 9002=text_dom(domain->text),
        # 9003=ct(composite with text field), 23=int4
        type_rows = {
            23: [("b", "pg_catalog", "int4", 4, 0)],
            25: [("b", "pg_catalog", "text", -1, 0)],
            701: [("b", "pg_catalog", "float8", 8, 0)],
            1009: [("b", "pg_catalog", "_text", -1, 25), ("b", "pg_catalog", "text", -1, 0)],
            1022: [("b", "pg_catalog", "_float8", -1, 701), ("b", "pg_catalog", "float8", 8, 0)],
            1083: [("b", "pg_catalog", "time", 8, 0)],
            1266: [("b", "pg_catalog", "timetz", 12, 0)],
            2206: [("b", "pg_catalog", "regtype", 4, 0)],
            9001: [("e", "public", "mood", 4, 0)],
            9002: [("d", "public", "text_dom", -1, 0), ("b", "pg_catalog", "text", -1, 0)],
            9003: [("c", "public", "ct", -1, 0), ("b", "pg_catalog", "text", -1, 0)],
        }

        class _TimeoutErr(RuntimeError):
            pgcode = "57014"

        def _classify(exc: BaseException) -> BindFailure:
            if getattr(exc, "pgcode", "") == "57014":
                return BindFailure.TIMEOUT
            return BindFailure.REJECTED

        class _StubCur:
            def __init__(self, probe_oids: Dict[str, Any], fail_exc: Any = None) -> None:
                self._probe_oids = probe_oids
                self._fail_exc = fail_exc
                self.description: Any = None
                self._rows: List[Any] = []

            def execute(self, sql: str, params: Any = None) -> None:
                if sql.startswith(("SAVEPOINT", "ROLLBACK TO", "RELEASE")):
                    return
                if "pg_catalog.pg_range" in sql:
                    self._rows = []
                    for oid in params[0]:
                        for tt, ns, tn, tlen, telem in type_rows.get(oid, []):
                            self._rows.append((oid, tt, ns, tn, tlen, telem))
                    return
                if self._fail_exc is not None:
                    raise self._fail_exc
                # Keys name aliased probe columns, not the view's own select list.
                self.description = []
                for key, oid in self._probe_oids.items():
                    if key in sql:
                        self.description.append(SimpleNamespace(type_code=oid))

            def fetchall(self) -> List[Any]:
                return list(self._rows)

        # 1. float8 cast to text_dom, text[], and composite ct -> all refused.
        err_dom = check_guc_output_in_transaction(
            _StubCur({"CAST(f AS text_dom) AS __mv_p0": 9002, "f AS __mv_p1": 701}),
            "SELECT CAST(f AS text_dom) AS s FROM t",
            _classify,
        )
        self.assertIsNotNone(err_dom)
        self.assertIn("float8", str(err_dom))

        err_arr = check_guc_output_in_transaction(
            _StubCur({"CAST(ar AS TEXT[]) AS __mv_p0": 1009, "ar AS __mv_p1": 1022}),
            "SELECT ar::text[] AS s FROM t",
            _classify,
        )
        self.assertIsNotNone(err_arr)
        self.assertIn("float8", str(err_arr))

        err_ct = check_guc_output_in_transaction(
            _StubCur({"CAST(ROW(f) AS ct) AS __mv_p0": 9003, "f AS __mv_p1": 701}),
            "SELECT ROW(f)::ct AS s FROM t",
            _classify,
        )
        self.assertIsNotNone(err_ct)

        # 2. regtype cast to text -> refused (search_path-dependent).
        err_reg = check_guc_output_in_transaction(
            _StubCur({"CAST(PG_TYPEOF(e) AS TEXT) AS __mv_p0": 25, "PG_TYPEOF(e) AS __mv_p1": 2206}),
            "SELECT pg_typeof(e)::text AS s FROM t",
            _classify,
        )
        self.assertIsNotNone(err_reg)
        self.assertIn("regtype", str(err_reg))

        # 3. Unprobeable argument OID (BindFailure.REJECTED) -> refused fail-closed.
        err_unp = check_guc_output_in_transaction(
            _StubCur({}, fail_exc=RuntimeError("probe rejected")),
            "SELECT to_json(myf(f)) AS j FROM t",
            _classify,
        )
        self.assertIsNotNone(err_unp)
        self.assertIn("could not be determined", str(err_unp))

        # 4. Timeout/connection errors propagate directly (never turned into "could not be determined").
        with self.assertRaises(_TimeoutErr):
            check_guc_output_in_transaction(
                _StubCur({}, fail_exc=_TimeoutErr("canceling statement due to statement timeout")),
                "SELECT to_json(f) AS j FROM t",
                _classify,
            )

        # 5. sqlglot parse error fails closed (returns error string, never None).
        err_parse = check_guc_output_in_transaction(
            _StubCur({}),
            "SELECT ((( FROM WHERE",
            _classify,
        )
        self.assertIsNotNone(err_parse)
        self.assertIn("could not parse", str(err_parse))

        # 6. Enum, time, timetz, and JSON_OBJECT('a' VALUE n) over int4 -> allowed.
        self.assertIsNone(
            check_guc_output_in_transaction(
                _StubCur({"CAST(e AS TEXT) AS __mv_p0": 25, "e AS __mv_p1": 9001}),
                "SELECT e::text AS s FROM t",
                _classify,
            )
        )
        self.assertIsNone(
            check_guc_output_in_transaction(
                _StubCur({"CAST(tm AS TEXT) AS __mv_p0": 25, "tm AS __mv_p1": 1083}),
                "SELECT tm::text AS s FROM t",
                _classify,
            )
        )
        self.assertIsNone(
            check_guc_output_in_transaction(
                _StubCur({"CAST(tmz AS TEXT) AS __mv_p0": 25, "tmz AS __mv_p1": 1266}),
                "SELECT tmz::text AS s FROM t",
                _classify,
            )
        )
        self.assertIsNone(
            check_guc_output_in_transaction(
                _StubCur({"n AS __mv_p0": 23}),
                "SELECT JSON_OBJECT('a' VALUE n) AS j FROM t",
                _classify,
            )
        )

    @engine_independent
    def test_pg_guc_probe_keeps_group_by_referents_offline(self) -> None:
        """Every GROUP BY ordinal or output alias in a grouped probe names the
        same select-list item as in the view, so the server can type the probe."""
        import sqlglot
        from sqlglot import exp as sqlglot_exp
        from matview.binding import BindFailure
        from matview.binding._pg_guc_output import check_guc_output_in_transaction

        probes: List[str] = []

        class _Recorder:
            description: Any = None

            def execute(self, sql: str, params: Any = None) -> None:
                if sql.startswith("SELECT"):
                    probes.append(sql)

            def fetchall(self) -> List[Any]:
                return []

        for view in (
            "SELECT g, SUM(n)::text AS c FROM t GROUP BY 1",
            "SELECT SUM(n)::text AS c, g AS k FROM t GROUP BY k",
            "SELECT g % 2 AS k, concat(MAX(s), SUM(id)) AS c FROM t GROUP BY 1",
            "SELECT g, b, COUNT(*) || 'x' AS c FROM t GROUP BY 1, 2",
        ):
            with self.subTest(view=view):
                probes.clear()
                check_guc_output_in_transaction(_Recorder(), view, lambda exc: BindFailure.REJECTED)
                original = sqlglot.parse_one(view, read="postgres")
                grouped = sqlglot.parse_one(probes[0], read="postgres")
                assert isinstance(original, sqlglot_exp.Select) and isinstance(grouped, sqlglot_exp.Select)
                for key in grouped.args["group"].expressions:
                    if isinstance(key, sqlglot_exp.Literal):
                        at = int(key.this) - 1
                        self.assertEqual(grouped.expressions[at], original.expressions[at], probes[0])
                    elif isinstance(key, sqlglot_exp.Column) and key.name == "k":
                        self.assertIn("k", [e.alias for e in grouped.expressions], probes[0])

    def test_native_pg_guc_output_grouped_views_register_and_match_live(self) -> None:
        """GROUP BY ordinals and output aliases, and named windows:
        GUC-independent formatting registers and equals the live view after
        DML; GUC-dependent types are still refused by name."""
        dsn = os.environ.get("POSTGRES_DSN")
        if not dsn:
            self.skipTest("POSTGRES_DSN not set; skipping native PostgreSQL GUC output test")

        import uuid
        import psycopg2

        conn = psycopg2.connect(dsn)
        schema_name = f"mv_guc_{uuid.uuid4().hex[:8]}"
        allowed = (
            "SELECT g, SUM(n)::text AS c FROM t GROUP BY 1",
            "SELECT g AS k, COUNT(*)::text AS c FROM t GROUP BY k",
            "SELECT g, AVG(n)::text AS c FROM t GROUP BY 1",
            "SELECT g, array_agg(n ORDER BY id)::text AS c FROM t GROUP BY 1",
            "SELECT g % 2 AS k, bool_and(b)::text AS c FROM t GROUP BY k",
            "SELECT g, concat(MAX(s), SUM(id)) AS c FROM t GROUP BY 1",
            "SELECT SUM(n)::text AS c, g FROM t GROUP BY 2",
            "SELECT g, b, concat_ws(',', g, COUNT(*)) AS c FROM t GROUP BY 1, 2",
            "SELECT g, SUM(n) AS c FROM t GROUP BY 1 HAVING SUM(n)::text <> '0'",
            "SELECT n::text AS c, COUNT(*) AS k FROM t GROUP BY 1",
            "SELECT id, (SUM(n) OVER w)::text AS c FROM t WINDOW w AS (PARTITION BY g)",
        )
        refused = (
            "SELECT g, SUM(f)::text AS c FROM t GROUP BY 1",
            "SELECT g AS k, concat(g, MAX(f)) AS c FROM t GROUP BY k",
            "SELECT d::text AS c, COUNT(*) AS k FROM t GROUP BY 1",
        )
        try:
            cur = conn.cursor()
            cur.execute(f'CREATE SCHEMA "{schema_name}"')
            cur.execute(f'SET search_path TO "{schema_name}"')
            cur.execute(
                "CREATE TABLE t (id int PRIMARY KEY, g int NOT NULL, n int NOT NULL, s text NOT NULL, "
                "b boolean NOT NULL, f float8, d date)"
            )
            cur.execute("INSERT INTO t VALUES (1,1,5,'a',true,0.5,'2024-01-02'), (2,1,7,'b',false,1.5,'2024-02-03')")
            conn.commit()
            mgr = MaterializedViewManager(conn, dialect=Dialect.POSTGRES)
            for i, sql in enumerate(refused):
                with self.subTest(refused=sql):
                    with self.assertRaises(UnsupportedMaterializedViewError) as ctx:
                        mgr.register_view(f"CREATE VIEW mv_bad_{i} AS {sql};")
                    self.assertNotIn("could not be determined", str(ctx.exception))
                    conn.rollback()
            for i, sql in enumerate(allowed):
                with self.subTest(allowed=sql):
                    mgr.register_view(f"CREATE VIEW mv_ok_{i} AS {sql};")
                    conn.commit()
            for dml in (
                "INSERT INTO t VALUES (3,2,1,'c',true,2.5,'2024-03-04'), (4,3,9,'d',false,3.5,'2024-04-05')",
                "UPDATE t SET n = 0, s = 'z' WHERE id = 2",
                "UPDATE t SET g = 3 WHERE id = 1",
                "DELETE FROM t WHERE id = 4",
            ):
                cur.execute(dml)
                conn.commit()
                for i, sql in enumerate(allowed):
                    with self.subTest(dml=dml, parity=sql):
                        cur.execute(f"SELECT * FROM mv_ok_{i}")
                        got = sorted(map(repr, cur.fetchall()))
                        cur.execute(sql)
                        self.assertEqual(got, sorted(map(repr, cur.fetchall())))
        finally:
            try:
                conn.rollback()
                with conn.cursor() as cur:
                    cur.execute(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE')
                conn.commit()
            finally:
                conn.close()

    def test_native_pg_guc_output_server_pg_type_refusal_and_allowlist(self) -> None:
        """Native PostgreSQL test verifying server-backed pg_type refusal on GUC-dependent
        formatting (including container targets text[]/varchar[]/domains/composites, bpchar,
        regtype, CTE/correlated/LATERAL shapes, user functions, percentile_cont, unnest,
        json_agg, bytea, interval, money), exact support for enum/time/timetz/JSON_OBJECT,
        and writer-vs-reader DML parity under flipped session GUCs."""
        dsn = os.environ.get("POSTGRES_DSN")
        if not dsn:
            self.skipTest("POSTGRES_DSN not set; skipping native PostgreSQL GUC output test")

        import uuid
        import psycopg2

        conn = psycopg2.connect(dsn)
        writer = psycopg2.connect(dsn)
        schema_name = f"mv_guc_{uuid.uuid4().hex[:8]}"
        try:
            cur = conn.cursor()
            cur.execute(f'CREATE SCHEMA "{schema_name}"')
            cur.execute(f'SET search_path TO "{schema_name}"')
            cur.execute("CREATE TYPE mood AS ENUM ('ok', 'bad')")
            cur.execute("CREATE DOMAIN text_dom AS text")
            cur.execute("CREATE DOMAIN tarr AS text[]")
            cur.execute("CREATE TYPE comp_f AS (a float8, b int4)")
            cur.execute("CREATE TYPE ct AS (a text)")
            cur.execute(
                "CREATE FUNCTION myf(x float8) RETURNS float8 LANGUAGE sql IMMUTABLE AS $$ SELECT x + 1.0 $$"
            )
            cur.execute(
                "CREATE TABLE t (id int PRIMARY KEY, g int, f float8, d date, ts timestamp, "
                "tstz timestamptz, tm time, tmz timetz, iv interval, b bytea, m money, e mood, "
                "c comp_f, ar float8[], ari int4[])"
            )
            cur.execute(
                "INSERT INTO t VALUES (1, 1, 0.1234567890123456, '2024-03-15', '2024-03-15 10:20:30', "
                "'2024-03-15 10:20:30+00', '10:20:30', '10:20:30+02', '1 day', E'\\\\xdeadbeef', "
                "12.34, 'ok', ROW(0.1234567890123456, 7), ARRAY[0.1234567890123456], ARRAY[1, 2])"
            )
            conn.commit()
            mgr = MaterializedViewManager(conn, dialect=Dialect.POSTGRES)

            must_refuse = (
                "SELECT id, myf(f)::text AS s FROM t",
                "SELECT id, CAST(f AS text_dom) AS s FROM t",
                "SELECT g, (percentile_cont(0.5) WITHIN GROUP (ORDER BY f))::text AS s FROM t GROUP BY g",
                "SELECT id, (c).a::text AS s FROM t",
                "SELECT id, unnest(ar)::text AS s FROM t",
                "SELECT id, f::text AS s FROM t",
                "SELECT id, to_json(f) AS j FROM t",
                "SELECT id, to_jsonb(b) AS j FROM t",
                "SELECT id, to_jsonb(iv) AS j FROM t",
                "SELECT id, to_jsonb(tstz) AS j FROM t",
                "SELECT id, c::text AS s FROM t",
                "SELECT id, b::text AS s FROM t",
                "SELECT id, m::text AS s FROM t",
                "SELECT id, d::text AS s FROM t",
                "SELECT id, ts::text AS s FROM t",
                "SELECT id, f || 'x' AS s FROM t",
                "SELECT g, json_agg(f ORDER BY id) AS j FROM t GROUP BY g",
                # Container targets, bpchar(), regtype, CTE, correlated, and LATERAL shapes:
                "SELECT id, ar::text[] AS s FROM t",
                "SELECT id, ARRAY[f]::text[] AS s FROM t",
                "SELECT id, ar::varchar[] AS s FROM t",
                "SELECT id, ar::tarr AS s FROM t",
                "SELECT id, ROW(f)::ct AS s FROM t",
                "SELECT id, (ROW(f)::ct).a AS s FROM t",
                "SELECT id, ARRAY[b]::text[] AS s FROM t",
                "SELECT id, array_to_json(ar::text[]) AS j FROM t",
                "SELECT id, bpchar(f) AS s FROM t",
                "SELECT id, pg_typeof(e)::text AS s FROM t",
                "WITH c AS (SELECT id, f FROM t) SELECT id, c.f::text AS s FROM c",
                "SELECT t.id, (SELECT t.f::text) AS s FROM t",
                "SELECT t.id, x.s FROM t CROSS JOIN LATERAL (SELECT t.f::text AS s) AS x",
            )
            for i, sql in enumerate(must_refuse):
                with self.subTest(refused=sql):
                    with self.assertRaises(UnsupportedMaterializedViewError):
                        mgr.register_view(f"CREATE VIEW mv_bad_{i} AS {sql};")
                    conn.rollback()

            must_allow = [
                "SELECT id, e::text AS s FROM t",
                "SELECT id, to_jsonb(e) AS j FROM t",
                "SELECT id, e || 'x' AS s FROM t",
                "SELECT g, string_agg(e::text, ',' ORDER BY id) AS s FROM t GROUP BY g",
                "SELECT id, tm::text AS s FROM t",
                "SELECT id, tmz::text AS s FROM t",
                "SELECT id, to_jsonb(d) AS j FROM t",
                "SELECT id, to_jsonb(ts) AS j FROM t",
                "SELECT id, (c).b::text AS s FROM t",
                "SELECT id, unnest(ari)::text AS s FROM t",
                "SELECT id, f::numeric::text AS s FROM t",
                "SELECT id, encode(b, 'hex') AS s FROM t",
                "WITH c AS (SELECT id, e FROM t) SELECT id, c.e::text AS s FROM c",
                "SELECT t.id, x.s FROM t CROSS JOIN LATERAL (SELECT t.e::text AS s) AS x",
            ]
            # JSON_OBJECT('a' VALUE g) requires PostgreSQL 16+.
            cur.execute("SHOW server_version_num")
            pg_ver = int(cur.fetchone()[0])
            conn.commit()
            if pg_ver >= 160000:
                must_allow.append("SELECT id, JSON_OBJECT('a' VALUE g) AS j FROM t")
                with self.subTest(refused="JSON_OBJECT('a' VALUE f)"):
                    with self.assertRaises(UnsupportedMaterializedViewError):
                        mgr.register_view("CREATE VIEW mv_bad_json_obj AS SELECT id, JSON_OBJECT('a' VALUE f) AS j FROM t;")
                    conn.rollback()

            for i, sql in enumerate(must_allow):
                with self.subTest(allowed=sql):
                    mgr.register_view(f"CREATE VIEW mv_ok_{i} AS {sql};")
                    conn.commit()

            # Writer-vs-reader DML test: writer flips all formatting GUCs and runs
            # INSERT/UPDATE/DELETE; reader compares MV vs live query under default GUCs
            # AND under flipped GUCs.
            with writer.cursor() as wcur:
                wcur.execute(f'SET search_path TO "{schema_name}"')
                wcur.execute(
                    "SET DateStyle = 'German, DMY'; SET IntervalStyle = 'iso_8601'; "
                    "SET extra_float_digits = 0; SET bytea_output = 'escape'; SET TimeZone = 'America/New_York';"
                )
                wcur.execute(
                    "INSERT INTO t VALUES (2, 2, 0.8, '2025-11-05', '2025-11-05 14:30:00', "
                    "'2025-11-05 14:30:00+00', '14:30:00', '14:30:00-05', '2 hours', E'\\\\x010203', "
                    "99.50, 'bad', ROW(0.8, 42), ARRAY[0.8], ARRAY[3, 4])"
                )
                wcur.execute("UPDATE t SET f = 0.3, e = 'bad', g = 3 WHERE id = 1")
                wcur.execute("DELETE FROM t WHERE id = 2")
                wcur.execute(
                    "INSERT INTO t VALUES (3, 1, 0.7, '2026-01-20', '2026-01-20 08:15:00', "
                    "'2026-01-20 08:15:00+00', '08:15:00', '08:15:00+00', '3 days', E'\\\\xabcdef', "
                    "5.00, 'ok', ROW(0.7, 9), ARRAY[0.7], ARRAY[5, 6])"
                )
            writer.commit()

            for mode, setup_sql in (
                ("default_reader", None),
                (
                    "flipped_reader",
                    "SET DateStyle = 'German, DMY'; SET IntervalStyle = 'iso_8601'; "
                    "SET extra_float_digits = -2; SET bytea_output = 'escape'; SET TimeZone = 'America/New_York';",
                ),
            ):
                if setup_sql:
                    cur.execute(setup_sql)
                for i, sql in enumerate(must_allow):
                    with self.subTest(mode=mode, parity=sql):
                        cur.execute(f"SELECT * FROM mv_ok_{i} ORDER BY 1")
                        got = cur.fetchall()
                        cur.execute(f"SELECT * FROM ({sql}) AS q ORDER BY 1")
                        self.assertEqual(got, cur.fetchall())
        finally:
            try:
                writer.close()
            except Exception:
                pass
            try:
                conn.rollback()
            except Exception:
                pass
            try:
                with conn.cursor() as c:
                    c.execute(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE')
                conn.commit()
            finally:
                conn.close()



# ---------------------------------------------------------------------------
# Expression result types (salvaged from closed PR 391; TODO.md M1 findings):
# every stored column takes the engine's bound type (roadmap step M2), so a
# date, decimal, long text or JSON expression returns what the live view does.
# ---------------------------------------------------------------------------

LONG = 300  # characters: longer than any length matview used to invent (191/255)

_PG_DDL = (
    "CREATE TABLE {t} (id int PRIMARY KEY, g int, v int, s2 smallint, bi bigint, n numeric, n2 numeric(10,2), "
    "h text, vc varchar(5), vu varchar, c3 char(3), d date, ts timestamp, bo boolean, j jsonb, js json, "
    "ar int[], iv interval)"
)
_PG_ROWS = [
    "(1, 1, 2, 3, 9000000000, 1.50, 1.25, repeat('a', {L}), 'ab', repeat('u', {L}), 'ab', '2024-02-29', "
    "'2024-03-01 10:11:12', true, '{{\"a\": 1}}', '{{\"a\": 1.0}}', '{{1,2}}', '1 day')",
    "(2, 1, NULL, -3, NULL, -2.500, -2.50, 'B', 'b ', 'x', 'a  ', '2023-12-31', '2023-12-31 23:59:59', false, "
    "'{{\"a\": \"s\"}}', '{{\"a\": \"s\"}}', '{{}}', '25 hours')",
    "(3, 2, 5, 16000, -1, 0.000, 0.00, 'ab ', NULL, NULL, NULL, NULL, NULL, NULL, '{{\"a\": [1, 2]}}', NULL, NULL, NULL)",
]
_PG_DML = [
    "UPDATE {t} SET v = v + 1, n = n * 2, n2 = n2 * 2, h = h || repeat('x', {L}), vu = vu || 'x' WHERE id = 1",
    "DELETE FROM {t} WHERE id = 2",
    "INSERT INTO {t} (id, g, v, n, n2, h, vu, d, ts, bo) VALUES (4, 2, 0, 3.10, 3.10, repeat('A', {L}), "
    "repeat('w', {L}), '2000-01-01', '2000-01-01 00:00:00', true)",
    "UPDATE {t} SET g = 1, h = 'z' WHERE id = 3",
]
_PG_EXPRS = [
    "EXTRACT(YEAR FROM d)", "d + 1", "d - DATE '2024-01-01'", "v / 2", "n / 3", "n2 * n2", "round(n, 1)",
    "trunc(n2)", "floor(n2)", "v + 0.5", "power(v, 2)", "sqrt(v)", "abs(s2)", "s2 + s2", "greatest(n2, v)",
    "coalesce(n2, v)", "CASE WHEN v > 1 THEN v ELSE n2 END", "length(c3)", "c3 || 'x'", "upper(vc)",
    "left(h, 2)", "lpad(h, 4, '*')", "md5(h)", "h || v", "lower(h)", "h", "vu", "upper(vu)", "j -> 'a'",
    "j ->> 'a'", "j #> '{a}'", "js -> 'a'", "ar[1]", "iv * 2", "justify_hours(iv)", "date_trunc('month', ts)",
    "ts::date", "bo", "NOT bo", "v > 1", "v IS DISTINCT FROM 1", "starts_with(h, 'a')", "j @> '{\"a\":1}'",
    "width_bucket(v, 0, 10, 5)", "nullif(v, 1)", "bi / 2", "n::numeric(5,1)", "h::varchar(2)", "vc || vc",
]

_MY_DDL = (
    "CREATE TABLE {t} (id INT PRIMARY KEY, g INT, v INT, u INT UNSIGNED, ti TINYINT, dc DECIMAL(10,2), "
    "h VARCHAR(300), hb VARCHAR(10) COLLATE utf8mb4_bin, hl VARCHAR(40) CHARACTER SET latin1, tx TEXT, "
    "c3 CHAR(3), d DATE, dt DATETIME, tm TIME, y YEAR, bo BOOLEAN, j JSON, e ENUM('x','y','z'), bn VARBINARY(4)) "
    "ENGINE=InnoDB"
)
_MY_ROWS = [
    "(1, 1, 2, 3, -4, 1.25, REPEAT('a', {L}), 'A', 'l', REPEAT('t', {L}), 'ab', '2024-02-29', "
    "'2024-03-01 10:11:12', '10:00:00', 2024, 1, '{{\"a\": 1}}', 'y', x'00ff')",
    "(2, 1, NULL, 7, 127, -2.50, 'B', 'b', 'L', 'x', 'a  ', '2023-12-31', '2023-12-31 23:59:59', '-01:00:00', "
    "1999, 0, '{{\"a\": \"s\"}}', 'x', x'61')",
    "(3, 2, 5, 4294967295, -128, 0.00, 'ab ', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, "
    "'{{\"a\": [1, 2]}}', NULL, NULL)",
]
_MY_DML = [
    "UPDATE {t} SET v = v + 1, dc = dc * 2, h = CONCAT(LEFT(h, 10), REPEAT('x', {L} - 10)), "
    "tx = CONCAT(tx, REPEAT('y', {L})) WHERE id = 1",
    "DELETE FROM {t} WHERE id = 2",
    "INSERT INTO {t} (id, g, v, dc, h, tx, d, dt) VALUES (4, 2, 0, 3.10, REPEAT('A', {L}), REPEAT('T', {L}), "
    "'2000-01-01', '2000-01-01 00:00:00')",
    "UPDATE {t} SET g = 1, h = 'z', tx = 'z' WHERE id = 3",
]
_MY_EXPRS = [
    "DATE(dt)", "HOUR(dt)", "YEAR(d)", "MONTH(d)", "DATE_FORMAT(d, '%Y-%m')", "LEFT(h, 2)", "ROUND(dc, 1)",
    "TRUNCATE(dc, 1)", "FLOOR(dc)", "CEIL(dc)", "SIGN(dc)", "POW(v, 2)", "SQRT(u)", "EXP(0)", "ROUND(v / 3, 2)",
    "IFNULL(v, dc)", "GREATEST(v, dc)", "CONCAT(h, v)", "LENGTH(h)", "SUBSTRING(h, 2)",
    "LPAD(h, 4, '*')", "UPPER(hb)", "LOWER(h)", "h", "tx", "LOWER(tx)",
    "CONCAT(tx, '|')", "COALESCE(tx, h)", "hl", "CONCAT(hl, 'x')", "v DIV 2", "u - 1", "ti + 100", "v / 2",
    "dc / 3", "dc * dc", "DATE_ADD(d, INTERVAL 1 DAY)", "DATEDIFF(d, '2024-01-01')", "LAST_DAY(d)",
    "TIMESTAMP(d)", "JSON_EXTRACT(j, '$.a')", "j->>'$.a'", "v > 1",
    "v IS NULL", "NOT bo", "NULLIF(v, 1)", "e", "CONCAT(e)", "bn", "y", "y + 1", "tm", "TIME_TO_SEC(tm)",
    "QUARTER(d)", "TO_DAYS(d)", "EXTRACT(YEAR_MONTH FROM d)", "BINARY h", "HEX(h)",
]

# Must register (never refused): the shapes the review found diverging.
_MUST_REGISTER = {
    Dialect.POSTGRES: {"power(v, 2)", "sqrt(v)", "lpad(h, 4, '*')", "j -> 'a'", "j ->> 'a'", "v > 1", "vu", "h"},
    Dialect.MYSQL: {"DATE(dt)", "FLOOR(dc)", "ROUND(dc, 1)", "tx", "LOWER(h)", "LOWER(tx)", "DATE_FORMAT(d, '%Y-%m')",
                    "LPAD(h, 4, '*')", "j->>'$.a'", "h", "hl"},
}

# Known exclusions (pre-existing, recorded in TODO.md, not result-type
# defects): MySQL REPLACE(...) is re-rendered invalidly by the SQL generator
# (raw syntax error at registration); MySQL returns a CASE/IF mixing INT and
# DECIMAL branches with the scale of the branch taken (Decimal('3') next to
# Decimal('2.50')), which no DECIMAL column reproduces.

_SHAPES = (
    ("proj", "SELECT id, {e} AS e FROM {t}"),
    # Unaliased: the engine names the column by the expression text (MySQL) or
    # ?column? (PostgreSQL); the stored type must still be the engine's.
    ("bare", "SELECT id, {e} FROM {t}"),
    ("key", "SELECT {e} AS e, COUNT(*) AS c FROM {t} GROUP BY {e}"),
    ("max", "SELECT g, MAX({e}) AS e FROM {t} GROUP BY g"),
)
# MAX is swept over a subset (per-type representatives) to bound the runtime.
_MAX_EXPRS = {
    "h", "tx", "LOWER(tx)", "hl", "DATE(dt)", "FLOOR(dc)", "ROUND(dc, 1)", "SQRT(u)", "j->>'$.a'", "e", "bn",
    "YEAR(d)", "TIMESTAMP(d)", "lower(h)", "vu", "power(v, 2)", "j -> 'a'", "ts::date", "n::numeric(5,1)",
    "round(n, 1)", "h::varchar(2)", "v > 1", "c3 || 'x'", "justify_hours(iv)",
}

# Views per base table: keeps the trigger count per table (and per DML) small.
# MySQL/MariaDB trigger memory grows with the square of the views on a table:
# at 24 this sweep alone held 1.5 GiB of MySQL 8.4 server memory (and the
# MySQL 8.4 CI job was OOM-killed twice), at 8 it holds 0.55 GiB in the same
# time; the CI workflow bounds every native suite to 16 views per table.
_VIEWS_PER_TABLE = 8


def _catalog(engine: Dialect, cur: Any, view: str, mariadb: bool) -> List[Tuple[Any, ...]]:
    """Catalog type of each column: PostgreSQL format_type plus collation; MySQL
    COLUMN_TYPE (with length) plus character set and collation."""
    if engine == Dialect.POSTGRES:
        cur.execute(
            "SELECT format_type(atttypid, atttypmod), attcollation::regcollation::text FROM pg_attribute "
            "WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped ORDER BY attnum",
            (view,),
        )
        return [tuple(r) for r in cur.fetchall()]
    cur.execute(
        "SELECT DATA_TYPE, COLUMN_TYPE, CHARACTER_SET_NAME, COLLATION_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
        (view,),
    )
    out = []
    for data_type, column_type, cs, coll in cur.fetchall():
        dt = str(data_type).lower()
        ct = str(column_type).lower()
        if dt in ("tinyint", "smallint", "mediumint", "int", "bigint"):
            # Integer display widths are cosmetic; on MySQL `int` and `bigint`
            # are one family here because the server reports some results as
            # `int` in the catalog but sends them as BIGINT on the wire (no
            # stored column matches both); the wire type is compared exactly.
            unsigned = " unsigned" in ct
            fam = dt if mariadb or dt not in ("int", "bigint") else "int|bigint"
            ct = fam + (" unsigned" if unsigned else "")
        elif dt in ("float", "double") and mariadb:
            ct = dt  # MariaDB prints the result's display width as double(M,D)
        elif mariadb and ct.endswith(" /* mariadb-5.3 */"):
            # MariaDB marks a temporal column kept in the pre-10.0 storage
            # format (a CREATE ... AS SELECT of TIMESTAMP(d)); the SQL type,
            # values and wire type are the same.
            ct = ct[: -len(" /* mariadb-5.3 */")]
        elif dt == "decimal":
            # DECIMAL precision of expressions is a documented unmodelled gap
            # (test_matview_sync.MYSQL_UNMODELLED_METADATA); the scale is kept.
            ct = "decimal(*," + ct.rsplit(",", 1)[-1]
        out.append((ct, cs, coll))
    return out


def _catalog_quirk(engine: Dialect, mv_cat: Sequence[Any], live_cat: Sequence[Any]) -> bool:
    """MySQL lists a grouped YEAR() result as `year` in a view's catalog but
    sends it as INT UNSIGNED (wire LONG, checked natively: no YEAR column
    reproduces that); the wire type and values are compared exactly below."""
    if engine != Dialect.MYSQL or len(mv_cat) != len(live_cat):
        return False
    return all(
        m == lv or (lv[0] == "year" and m[0] == "int|bigint unsigned") for m, lv in zip(mv_cat, live_cat)
    )


# MySQL string wire codes: VARCHAR/VAR_STRING (15, 253) and the BLOB family
# (249-252). The server sends an expression result by its maximum length
# (TINY/MEDIUM/LONG_BLOB, or VAR_STRING for a long VARCHAR the catalog lists as
# TEXT) but a stored TEXT/BLOB column always as BLOB (252); no stored column
# reproduces those codes. Within this family the catalog types (compared
# exactly above), the decoded Python types and the rows are compared exactly.
_MY_STRING_WIRE = (15, 249, 250, 251, 252, 253)


def _wire_mismatches(engine: Dialect, mv: Sequence[Any], live: Sequence[Any], mv_cat: Any, live_cat: Any) -> List[str]:
    meta = _metadata_mismatches(engine, mv, live)
    if engine != Dialect.MYSQL or not meta or mv_cat != live_cat:
        return meta
    out = []
    for m in meta:
        codes = [int(x) for x in m.split("materialized=", 1)[1].rstrip(")").split(", live=")] if "materialized=" in m else []
        if "type_code differs" in m and len(codes) == 2 and all(c in _MY_STRING_WIRE for c in codes):
            continue
        if "scale differs" in m and len(codes) == 2 and codes[1] in (31, 39) and codes[0] in (0, codes[1]):
            # NOT_FIXED_DEC (31 MySQL, 39 MariaDB) is the "decimals" of a
            # string/JSON expression result: no scale (see
            # MYSQL_UNMODELLED_METADATA string scale).
            continue
        out.append(m)
    return out



class NativeExpressionResultTypesTest(unittest.TestCase):
    def test_expression_result_types_match_live_view(self) -> None:
        engines = _native_engines()
        if not engines:
            self.skipTest("set POSTGRES_DSN and/or MYSQL_DSN")
        for engine, dsn in engines:
            with self.subTest(engine=engine.value):
                self._run_engine(engine, dsn)

    def test_set_operation_arithmetic_column_types(self) -> None:
        """Aggregates over a UNION ALL derived table whose arms widen the type
        (SMALLINT vs c*5 over BIGINT, NUMERIC vs INT, UNSIGNED, YEAR; a third
        arm; an arm aliased as another arm's table): the stored columns take
        the engine's own types, so a write that only fits the wider type (or
        changes the scale) keeps MV == live view. Refusals are allowed only as
        explicit refusals; a raw error or any divergence fails."""
        engines = _native_engines()
        if not engines:
            self.skipTest("set POSTGRES_DSN and/or MYSQL_DSN")
        pairs = {
            Dialect.POSTGRES: [("smallint", "bigint", 10_000_000_000), ("numeric(10,2)", "int", 300_000_000),
                               ("int", "bigint", 10_000_000_000)],
            Dialect.MYSQL: [("SMALLINT", "BIGINT", 10_000_000_000), ("DECIMAL(10,2)", "INT", 300_000_000),
                            ("INT UNSIGNED", "BIGINT", 10_000_000_000), ("YEAR", "INT", 300_000_000)],
        }
        for engine, dsn in engines:
            with self.subTest(engine=engine.value):
                self._run_set_operation_types(engine, dsn, pairs[engine])

    def _run_set_operation_types(self, engine: Dialect, dsn: str, pairs: Sequence[Tuple[str, str, int]]) -> None:
        conn = _connect(engine, dsn)
        cur = conn.cursor()
        mariadb = False
        if engine == Dialect.MYSQL:
            cur.execute("SELECT VERSION()")
            row = cur.fetchone()
            mariadb = row is not None and "mariadb" in str(row[0]).lower()
        manager = MaterializedViewManager(conn, dialect=engine)
        accept = ["MYSQL_NO_TRUNCATE_TRIGGER"] if engine == Dialect.MYSQL else []
        failures: List[str] = []
        refused: List[str] = []
        created: List[Tuple[str, str]] = []
        try:
            for p_i, (ta, tb, big) in enumerate(pairs):
                tag = uuid.uuid4().hex[:6]
                a, b = f"sa{p_i}_{tag}", f"sb{p_i}_{tag}"
                cur.execute(f"CREATE TABLE {a} (id INT PRIMARY KEY, k INT, c {ta})")
                cur.execute(f"CREATE TABLE {b} (id INT PRIMARY KEY, k INT, c {tb})")
                a_val = 1999 if ta.upper() == "YEAR" else 7
                cur.execute(f"INSERT INTO {a} VALUES (1, 1, {a_val}), (2, 2, NULL)")
                cur.execute(f"INSERT INTO {b} VALUES (1, 1, 3)")
                conn.commit()
                created.append(("TABLE", a))
                created.append(("TABLE", b))
                arms = {
                    "two": f"SELECT k, c AS x FROM {a} UNION ALL SELECT k, c * 5 FROM {b}",
                    "three": f"SELECT k, c AS x FROM {a} UNION ALL SELECT k, c * 5 FROM {b} UNION ALL SELECT k, c FROM {a}",
                    "alias": f"SELECT k, c AS x FROM {a} UNION ALL SELECT a.k, a.c * 5 FROM {b} AS a",
                }
                views: List[Tuple[str, str, str]] = []
                shapes = [(arm, agg) for arm in arms for agg in ("MIN(x) AS lo, MAX(x) AS hi", "SUM(x) AS s", "AVG(x) AS av")]
                for i, (arm_name, agg) in enumerate(shapes):
                    body = arms[arm_name]
                    select = f"SELECT k, {agg} FROM ({body}) u GROUP BY k"
                    live, mv = f"lso{p_i}_{i}_{tag}", f"mso{p_i}_{i}_{tag}"
                    label = f"{ta}/{tb} {arm_name} {agg.split('(')[0]}"
                    cur.execute(f"CREATE VIEW {live} AS {select}")
                    conn.commit()
                    created.insert(0, ("VIEW", live))
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        try:
                            manager.register_view(f"CREATE VIEW {mv} AS {select};", accept_limitations=accept)
                            conn.commit()
                        except (UnsupportedMaterializedViewError, EngineLimitationError) as exc:
                            conn.rollback()
                            refused.append(f"{label}: {str(exc).splitlines()[0][:120]}")
                            continue
                        except Exception as exc:
                            conn.rollback()
                            failures.append(f"{label}: registration failed with {type(exc).__name__}: {exc}")
                            continue
                    views.append((label, mv, live))
                steps = [
                    ("initial", None),
                    ("insert wide", f"INSERT INTO {b} VALUES (2, 2, {big})"),
                    ("update", f"UPDATE {b} SET c = c - 1 WHERE id = 2"),
                    ("delete", f"DELETE FROM {a} WHERE id = 1"),
                ]
                for step, dml in steps:
                    if dml is not None:
                        try:
                            cur.execute(dml)
                            conn.commit()
                        except Exception as exc:
                            conn.rollback()
                            failures.append(f"{ta}/{tb} {step}: base write failed with {type(exc).__name__}: {exc}")
                            continue
                    for label, mv, live in views:
                        rows = []
                        for q in (f"SELECT * FROM {mv}", f"SELECT * FROM {live}"):
                            cur.execute(q)
                            rows.append(sorted((tuple(_exact(x) for x in r) for r in cur.fetchall()), key=repr))
                        if rows[0] != rows[1]:
                            failures.append(f"{label} {step}: rows {rows[0]} != live {rows[1]}")
                        mv_cat = _catalog(engine, cur, mv, mariadb)
                        live_cat = _catalog(engine, cur, live, mariadb)
                        conn.commit()
                        if mv_cat != live_cat and not _catalog_quirk(engine, mv_cat, live_cat):
                            failures.append(f"{label} {step}: catalog {mv_cat} != live {live_cat}")
                for label, mv, _ in views:
                    manager.drop_view(mv)
                    conn.commit()
        finally:
            conn.rollback()
            for kind, name in created:
                try:
                    cur.execute(f"DROP {kind} IF EXISTS {name}")
                    conn.commit()
                except Exception:
                    conn.rollback()
            conn.close()
        if refused:
            print(f"[{engine.value}] explicitly refused: " + "; ".join(refused))
        self.assertEqual(failures, [], "\n".join(failures))


    def _run_engine(self, engine: Dialect, dsn: str) -> None:
        conn = _connect(engine, dsn)
        cur = conn.cursor()
        mariadb = False
        server_version: Tuple[int, ...] = ()
        if engine == Dialect.MYSQL:
            cur.execute("SELECT VERSION()")
            version_row = cur.fetchone()
            mariadb = version_row is not None and "mariadb" in str(version_row[0]).lower()
            if version_row is not None:
                server_version = tuple(int(x) for x in str(version_row[0]).split("-", 1)[0].split(".")[:2])
        tag = uuid.uuid4().hex[:8]
        schema = f"rx_{tag}"
        ddl, rows, dml, exprs = (
            (_PG_DDL, _PG_ROWS, _PG_DML, _PG_EXPRS) if engine == Dialect.POSTGRES
            else (_MY_DDL, _MY_ROWS, _MY_DML, _MY_EXPRS)
        )
        accept = ["MYSQL_NO_TRUNCATE_TRIGGER"] if engine == Dialect.MYSQL else []
        failures: List[str] = []
        refused: Dict[str, str] = {}
        # (expr, shape, mv, live, select, catalog types of mv and live): the
        # catalog types are fixed by the DDL, so they are read once.
        pairs: List[Tuple[str, str, str, str, str, Tuple[Any, Any]]] = []
        tables: List[str] = []
        lives: List[str] = []
        if engine == Dialect.POSTGRES:
            cur.execute(f'CREATE SCHEMA "{schema}"')
            cur.execute(f'SET search_path TO "{schema}"')
            conn.commit()
        manager = MaterializedViewManager(conn, dialect=engine)
        try:
            candidates = [
                (e, shape, tmpl) for e in exprs for shape, tmpl in _SHAPES if shape not in ("max", "bare") or e in _MAX_EXPRS
            ]
            for i, (expr, shape, tmpl) in enumerate(candidates):
                if i % _VIEWS_PER_TABLE == 0:
                    t = f"t{len(tables)}_{tag}"
                    tables.append(t)
                    cur.execute(ddl.format(t=t))
                    for r in rows:
                        cur.execute(f"INSERT INTO {t} VALUES {r.format(L=LONG)}")
                    conn.commit()
                t = tables[-1]
                select = tmpl.format(e=expr, t=t)
                live, mv = f"lv{i}_{tag}", f"mv{i}_{tag}"
                try:
                    cur.execute(f"CREATE VIEW {live} AS {select}")
                    conn.commit()
                    lives.append(live)
                except Exception:
                    conn.rollback()  # not a valid view on this engine/version
                    continue
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    try:
                        manager.register_view(f"CREATE VIEW {mv} AS {select};", accept_limitations=accept)
                        conn.commit()
                    except (UnsupportedMaterializedViewError, EngineLimitationError) as exc:
                        conn.rollback()
                        refused[f"{shape} {expr}"] = str(exc).splitlines()[0][:160]
                        continue
                    except Exception as exc:  # a raw driver error is a defect, not a refusal
                        conn.rollback()
                        if (
                            engine == Dialect.MYSQL
                            and not mariadb
                            and server_version >= (9, 7)
                            and f"{shape} {expr}" == "max DATE(dt)"
                            and "1292" in str(exc)
                        ):
                            # MySQL 9.7 server defect (TODO.md "MySQL 9.7 INSERT ... SELECT
                            # MAX(DATE(x))"): the population INSERT ... SELECT raises
                            # "Incorrect date value '0000-00-00'" for a group whose MAX is
                            # NULL; the registration fails and installs nothing.
                            continue
                        failures.append(f"{shape} {expr}: registration failed with {type(exc).__name__}: {exc}")
                        continue
                mv_cat = _catalog(engine, cur, mv, mariadb)
                live_cat = _catalog(engine, cur, live, mariadb)
                conn.commit()
                if mv_cat != live_cat and not _catalog_quirk(engine, mv_cat, live_cat):
                    failures.append(f"{shape} {expr}: catalog {mv_cat} != live {live_cat}")
                pairs.append((expr, shape, mv, live, select, (mv_cat, live_cat)))

            for expr in sorted(_MUST_REGISTER[engine]):
                for shape, _ in _SHAPES:
                    if f"{shape} {expr}" in refused and shape != "max":
                        failures.append(f"{shape} {expr}: refused ({refused[f'{shape} {expr}']})")

            def check(step: str) -> None:
                for expr, shape, mv, live, _, cats in pairs:
                    cur.execute(f"SELECT * FROM {mv}")
                    a = sorted((tuple(_exact(x) for x in r) for r in cur.fetchall()), key=repr)
                    da = _description(cur)
                    cur.execute(f"SELECT * FROM {live}")
                    b = sorted((tuple(_exact(x) for x in r) for r in cur.fetchall()), key=repr)
                    db = _description(cur)
                    conn.commit()
                    if a != b:
                        failures.append(f"{step} {shape} {expr}: rows {a} != live {b}")
                        continue
                    meta = _wire_mismatches(engine, da, db, *cats)
                    if meta:
                        failures.append(f"{step} {shape} {expr}: {meta}")

            check("initial")
            for k, stmt in enumerate(dml):
                for t in tables:
                    try:
                        cur.execute(stmt.format(t=t, L=LONG))
                        conn.commit()
                    except Exception as exc:  # maintenance rejecting a valid write is a defect
                        conn.rollback()
                        failures.append(f"dml{k} on {t}: {type(exc).__name__}: {exc}")
                check(f"dml{k}")
        finally:
            conn.rollback()
            try:
                if engine == Dialect.POSTGRES:
                    cur.execute(f'DROP SCHEMA "{schema}" CASCADE')
                else:
                    for _, _, mv, _, _, _ in pairs:
                        manager.drop_view(mv)
                    for live in lives:
                        cur.execute(f"DROP VIEW IF EXISTS {live}")
                    for t in tables:
                        cur.execute(f"DROP TABLE IF EXISTS {t}")
                conn.commit()
            finally:
                conn.close()
        if os.environ.get("MATVIEW_SWEEP_VERBOSE"):
            print(f"{engine.value}: {len(pairs)} views compared, {len(refused)} refused: {sorted(refused)}")
        self.assertEqual(failures, [], f"{len(failures)} divergences from the live view:\n" + "\n".join(failures))




@unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN not set")
class PostgresNativeNamesAndStoredTypesTests(unittest.TestCase):
    """PostgreSQL: names keep their catalog spelling, stored types come from the server.

    Oracle: the original SELECT executed on the same connection, compared with
    the materialized view by result column names, type OIDs and exact rows
    (Python type and value) after population and after each DML statement and a
    rolled-back statement.

    * Identifiers (TODO "CREATE VIEW "UP" creates relation up", "quoted column
      "G" next to g", "columns with upper-case or case-differing names"):
      PostgreSQL folds an unquoted name to lower case and keeps a quoted one,
      so the view, its columns and the generated code use the catalog spelling
      and quote every name that is not lower case. Columns that differ only in
      case cannot be told apart by matview's case-insensitive lookups: a view
      over such a table is refused with a remedy, never maintained from the
      wrong column.
    * Stored types: a function item in FROM and operator results (``^``, ``@``,
      hex literals) take the type the server reports.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.conn = _connect(Dialect.POSTGRES, os.environ["POSTGRES_DSN"])

    @classmethod
    def tearDownClass(cls) -> None:
        cls.conn.close()

    def setUp(self) -> None:
        self.schema = f"nt_{uuid.uuid4().hex[:10]}"
        cur = self.conn.cursor()
        cur.execute(f'CREATE SCHEMA "{self.schema}"')
        cur.execute(f'SET search_path TO "{self.schema}"')
        self.conn.commit()
        self.manager = MaterializedViewManager(self.conn, dialect=Dialect.POSTGRES)

    def tearDown(self) -> None:
        self.conn.rollback()
        cur = self.conn.cursor()
        cur.execute("RESET search_path")
        cur.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        self.conn.commit()

    def _register(self, view_sql: str) -> Any:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            plan = self.manager.register_view(view_sql)
        self.conn.commit()
        return plan

    def _snapshot(self, sql: str) -> Tuple[Any, Any]:
        cur = self.conn.cursor()
        cur.execute(sql)
        shape = [(c[0], c[1]) for c in cur.description]
        rows = sorted((tuple(_exact(x) for x in r) for r in cur.fetchall()), key=repr)
        return shape, rows

    def _assert_equal(self, relation: str, select: str, label: str) -> None:
        got, want = self._snapshot(f"SELECT * FROM {relation}"), self._snapshot(select)
        self.assertEqual(got[0], want[0], f"{label}: result columns of {relation} for {select}")
        self.assertEqual(got[1], want[1], f"{label}: rows of {relation} for {select}")

    def _differential(
        self, ddls: Sequence[str], create_view: str, relation: str, select: str, dml: Sequence[str],
        rolled_back: str = "",
    ) -> None:
        cur = self.conn.cursor()
        for ddl in ddls:
            cur.execute(ddl)
        self.conn.commit()
        self._register(create_view)
        self._assert_equal(relation, select, "after registration")
        for stmt in dml:
            cur.execute(stmt)
            self.conn.commit()
            self._assert_equal(relation, select, stmt)
        if rolled_back:
            cur.execute(rolled_back)
            self.conn.rollback()
            self._assert_equal(relation, select, "after a rolled-back " + rolled_back)

    # -- identifiers --------------------------------------------------------
    CASED = (
        'CREATE TABLE tab (id INTEGER PRIMARY KEY, "G" INTEGER, "Name" TEXT, v INTEGER)',
        "INSERT INTO tab VALUES (1, 1, 'a', 10), (2, 1, 'b', 20), (3, 2, 'a', 30)",
    )
    CASED_DML = (
        "INSERT INTO tab VALUES (4, 2, 'c', 40), (5, 3, 'a', NULL)",
        "UPDATE tab SET \"Name\" = 'z' WHERE id = 1",
        'UPDATE tab SET "G" = "G" + 1, v = v + 1 WHERE id % 2 = 1',
        "UPDATE tab SET id = id + 10 WHERE id = 3",
        "DELETE FROM tab WHERE id = 2",
    )

    def test_quoted_mixed_case_columns_are_exact(self) -> None:
        for select in (
            'SELECT id, "G", "Name" FROM tab',
            'SELECT id, "Name" AS "Out", "G" + v AS s FROM tab',
            'SELECT "G", SUM(v) AS s, COUNT(*) AS c FROM tab GROUP BY "G"',
            'SELECT "Name", MIN(v) AS lo, MAX(v) AS hi FROM tab GROUP BY "Name"',
            'SELECT id, SUM(v) OVER (PARTITION BY "G") AS w FROM tab',
            'SELECT id, "G" AS x FROM tab UNION ALL SELECT id, v FROM tab',
            'SELECT DISTINCT "Name" FROM tab',
            'SELECT a.id, b."Name" FROM tab a JOIN tab b ON a."G" = b."G" AND a.id < b.id',
        ):
            with self.subTest(select=select):
                self.tearDown()
                self.setUp()
                self._differential(
                    self.CASED, f"CREATE VIEW mv AS {select}", "mv", select, self.CASED_DML,
                    'UPDATE tab SET v = v + 1000, "Name" = \'rb\'',
                )

    def test_unquoted_upper_case_names_fold_to_lower_case(self) -> None:
        ddls = (
            "CREATE TABLE lc (id INTEGER PRIMARY KEY, name TEXT, v INTEGER)",
            "INSERT INTO lc VALUES (1, 'a', 1), (2, 'b', 2)",
        )
        dml = ("INSERT INTO lc VALUES (3, 'c', 3)", "UPDATE lc SET name = 'z', v = v * 2 WHERE id = 1", "DELETE FROM lc WHERE id = 2")
        select = "SELECT ID, NAME AS Nm, SUM(V) OVER (PARTITION BY NAME) AS W FROM LC"
        self._differential(ddls, f"CREATE VIEW Mv AS {select}", "mv", select, dml, "UPDATE lc SET name = 'rb'")
        self.assertEqual([c[0] for c in self._snapshot("SELECT * FROM mv")[0]], ["id", "nm", "w"])

    def test_quoted_view_name_keeps_its_case(self) -> None:
        ddls = ("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER)", "INSERT INTO t VALUES (1, 1)")
        dml = ("INSERT INTO t VALUES (2, 2)", "UPDATE t SET v = v + 1", "DELETE FROM t WHERE id = 1")
        select = "SELECT id, v FROM t"
        self._differential(ddls, f'CREATE VIEW "UP" AS {select}', '"UP"', select, dml, "UPDATE t SET v = 99")
        cur = self.conn.cursor()
        cur.execute("SELECT relname FROM pg_class WHERE relnamespace = %s::regnamespace AND relkind = 'v'", (self.schema,))
        self.assertEqual([r[0] for r in cur.fetchall()], ["UP"])

    def test_views_named_apart_only_by_case_coexist(self) -> None:
        cur = self.conn.cursor()
        cur.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER)")
        cur.execute("INSERT INTO t VALUES (1, 1)")
        self.conn.commit()
        self._register('CREATE VIEW "UP" AS SELECT id, v FROM t')
        self._register("CREATE VIEW up AS SELECT id, v * 2 AS v FROM t")
        self._register("CREATE VIEW Mixed AS SELECT id FROM t")
        for stmt in ("INSERT INTO t VALUES (2, 5)", "UPDATE t SET v = v + 1", "DELETE FROM t WHERE id = 1"):
            cur.execute(stmt)
            self.conn.commit()
            self._assert_equal('"UP"', "SELECT id, v FROM t", stmt)
            self._assert_equal("up", "SELECT id, v * 2 AS v FROM t", stmt)
            self._assert_equal("mixed", "SELECT id FROM t", stmt)
        self.conn.commit()
        for name in ("UP", "up", "Mixed"):
            self.manager.drop_view(name)

    def test_columns_differing_only_in_case_are_refused_with_a_remedy(self) -> None:
        cur = self.conn.cursor()
        cur.execute('CREATE TABLE tw (id INTEGER PRIMARY KEY, "G" INTEGER, g INTEGER, "Val" INTEGER, val INTEGER)')
        cur.execute("CREATE TABLE other (id INTEGER PRIMARY KEY, v INTEGER)")
        cur.execute("INSERT INTO tw VALUES (1, 10, 20, 30, 40)")
        self.conn.commit()
        for select in (
            'SELECT id, "G" AS a, g AS b FROM tw',
            "SELECT * FROM tw",
            'SELECT id, "val", "Val" AS v2 FROM tw',
            'SELECT "G", SUM(val) AS s FROM tw GROUP BY "G"',
        ):
            with self.subTest(select=select):
                with self.assertRaises(UnsupportedMaterializedViewError) as ctx:
                    self._register(f"CREATE VIEW mv AS {select}")
                self.conn.rollback()
                message = str(ctx.exception)
                self.assertIn("case", message)
                self.assertTrue("Rename" in message or "Remedy" in message, message)
        # A view that reads neither spelling is unaffected, whatever happens to them.
        self._differential(
            (), "CREATE VIEW mt AS SELECT id FROM tw", "mt", "SELECT id FROM tw",
            ('UPDATE tw SET "G" = 1, g = 2', "INSERT INTO tw VALUES (2, 1, 2, 3, 4)", 'UPDATE tw SET "Val" = 9, val = 8'),
            'UPDATE tw SET "G" = 100',
        )
        # A view that does not read the table is unaffected.
        self._differential((), "CREATE VIEW mo AS SELECT id, v FROM other", "mo", "SELECT id, v FROM other", ("INSERT INTO other VALUES (1, 1)",))

    def test_plain_view_with_quoted_mixed_case_names_is_inlined_exactly(self) -> None:
        ddls = (
            'CREATE TABLE "Foo" ("Id" INTEGER PRIMARY KEY, "Val" INTEGER)',
            "INSERT INTO \"Foo\" VALUES (1, 10), (2, 20)",
            'CREATE VIEW "Pv"("K", "V") AS SELECT "Id", "Val" FROM "Foo" ORDER BY "Val"',
        )
        select = 'SELECT "K", "V" FROM "Pv"'
        dml = ('INSERT INTO "Foo" VALUES (3, 30)', 'UPDATE "Foo" SET "Val" = "Val" + 1', 'DELETE FROM "Foo" WHERE "Id" = 1')
        self._differential(ddls, f"CREATE VIEW mv AS {select}", "mv", select, dml, 'UPDATE "Foo" SET "Val" = 0')

    def test_user_index_on_an_unquoted_upper_case_column(self) -> None:
        cur = self.conn.cursor()
        cur.execute("CREATE TABLE foo (id INTEGER PRIMARY KEY, n INTEGER)")
        cur.execute("INSERT INTO foo VALUES (1, 1), (2, 2)")
        self.conn.commit()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.manager.register_view("CREATE VIEW Mv AS SELECT Id, SUM(N) AS Tot FROM Foo GROUP BY Id", indexes=["Tot"])
        self.conn.commit()
        for stmt in ("INSERT INTO foo VALUES (3, 3)", "UPDATE foo SET n = n + 1"):
            cur.execute(stmt)
            self.conn.commit()
            self._assert_equal("mv", "SELECT id, SUM(n) AS tot FROM foo GROUP BY id", stmt)
        self.conn.commit()
        self.manager.drop_view("mv")  # `CREATE VIEW Mv` registered the folded name
        cur.execute("SELECT to_regclass('mv')")
        self.assertIsNone(cur.fetchone()[0])

    # -- stored types ---------------------------------------------------------
    TYPED = (
        "CREATE TABLE t (id INTEGER PRIMARY KEY, x INTEGER, g INTEGER, s TEXT, d DATE)",
        "INSERT INTO t VALUES (1, 3, 3, 'abc', '2020-01-01'), (2, -4, 4, 'xbx', '2021-12-31')",
    )
    TYPED_DML = (
        "INSERT INTO t VALUES (3, 0, 9, 'b', '2022-02-03')",
        "UPDATE t SET x = -x - 1, g = g + 1, s = s || 'b', d = d + 1 WHERE id <> 3",
        "DELETE FROM t WHERE id = 1",
    )

    def test_views_not_reading_a_twin_column_stay_exact_under_dml_on_it(self) -> None:
        ddls = (
            'CREATE TABLE tab (id INT PRIMARY KEY, "G" INT, g INT, v INT, s TEXT)',
            "CREATE TABLE o (id INT PRIMARY KEY, g INT)",
            "INSERT INTO tab VALUES (1, 1, 2, 10, 'a'), (2, 1, 3, 20, 'a'), (3, 2, 2, 30, 'b')",
            "INSERT INTO o VALUES (1, 5), (2, 5), (3, 6)",
        )
        dml = (
            'UPDATE tab SET "G" = "G" + 10, g = g + 1',
            "INSERT INTO tab VALUES (4, 7, 7, 40, 'b'), (5, 7, 7, NULL, NULL)",
            "INSERT INTO o VALUES (4, 6), (5, 7)",
            "UPDATE tab SET v = v + 1 WHERE id IN (1, 4)",
            "UPDATE o SET g = g + 1",
            "DELETE FROM tab WHERE id = 2",
            'UPDATE tab SET s = \'z\', "G" = 0 WHERE id = 3',
        )
        for select in (
            "SELECT s, SUM(v) AS sv, COUNT(*) AS n FROM tab GROUP BY s",
            "SELECT tab.id, o.g AS og FROM tab JOIN o ON o.id = tab.id",
            "SELECT o.g AS og, SUM(tab.v) AS sv FROM tab JOIN o ON o.id = tab.id GROUP BY o.g",
            "SELECT d.g FROM (SELECT g FROM o) d JOIN tab ON tab.id = d.g",
            "SELECT COUNT(*) AS n FROM tab",
        ):
            with self.subTest(select=select):
                self.tearDown()
                self.setUp()
                self._differential(ddls, f"CREATE VIEW mv AS {select}", "mv", select, dml, "UPDATE tab SET v = v + 1")

    # -- mixed-case names x every maintenance strategy ------------------------
    NAMINGS = SWEEP_NAMINGS
    SWEEP_VIEWS = SWEEP_PG_VIEWS
    SWEEP_DML = SWEEP_PG_DML

    def test_mixed_case_aliases_and_names_are_maintained_by_every_strategy(self) -> None:
        for naming, (t, i, g, v, w, b, s) in self.NAMINGS.items():
            names = {"T": t, "ID": i, "G": g, "V": v, "W": w, "B": b, "S": s}
            for view in self.SWEEP_VIEWS:
                select = view.format(**names)
                with self.subTest(naming=naming, select=select):
                    self.tearDown()
                    self.setUp()
                    ddls = (
                        f"CREATE TABLE {t} ({i} INTEGER PRIMARY KEY, {g} INTEGER, {v} INTEGER, {w} BIGINT, {b} BOOLEAN, {s} TEXT)",
                        f"INSERT INTO {t} VALUES (1, 1, 10, 100, TRUE, 'a'), (2, 1, 20, 200, FALSE, 'b'), "
                        "(3, 2, 30, 300, TRUE, NULL), (4, 2, NULL, NULL, NULL, 'd'), (5, 3, 50, 500, FALSE, 'e')",
                    )
                    self._differential(
                        ddls, f'CREATE VIEW "MvName" AS {select}', '"MvName"', select,
                        [d.format(**names) for d in self.SWEEP_DML],
                        "UPDATE {T} SET {V} = {V} + 1, {G} = {G} + 1".format(**names),
                    )

    def test_distinct_over_a_grouped_query_equals_the_live_view(self) -> None:
        ddls = (
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER, w INTEGER)",
            "INSERT INTO t VALUES (1, 1, 1, 1), (2, 1, 1, 2), (3, 2, 1, 3), (4, 2, 2, 4), (5, NULL, NULL, NULL)",
        )
        dml = (
            "INSERT INTO t VALUES (10, 1, 1, 5), (11, 3, 7, 5), (12, 3, 7, NULL)",
            "UPDATE t SET v = 2 WHERE id IN (1, 11)",
            "UPDATE t SET g = g + 1 WHERE id % 2 = 0",
            "DELETE FROM t WHERE id IN (2, 12)",
            "DELETE FROM t",
            "INSERT INTO t VALUES (1, 1, 1, 1), (2, 1, 1, 1), (3, 2, 2, 1)",
        )
        for select in (
            "SELECT DISTINCT v, COUNT(*) AS c FROM t GROUP BY id",
            "SELECT DISTINCT COUNT(*) AS c FROM t GROUP BY id",
            "SELECT DISTINCT g, COUNT(*) AS c FROM t GROUP BY id, g",
            "SELECT DISTINCT SUM(v) AS c FROM t GROUP BY g",
            "SELECT DISTINCT v, COUNT(*) AS c FROM t GROUP BY id ORDER BY v, c LIMIT 2",
            "SELECT DISTINCT ON (g) g, COUNT(*) AS c FROM t GROUP BY g, id ORDER BY g, c",
            "SELECT DISTINCT g, SUM(v) AS c FROM t GROUP BY g",
            "SELECT DISTINCT (g + w) AS k, COUNT(*) AS c FROM t GROUP BY g + w",
        ):
            with self.subTest(select=select):
                self.tearDown()
                self.setUp()
                self._differential(ddls, f"CREATE VIEW mv AS {select}", "mv", select, dml, "UPDATE t SET v = v + 1")

    def test_function_items_in_from_are_typed_by_the_server(self) -> None:
        for select in (
            "SELECT t.id, generate_series FROM t, generate_series(1, 2)",
            "SELECT t.id, unnest FROM t, unnest(ARRAY[1, 2])",
            "SELECT t.id, generate_series FROM {sch}.t, generate_series(1, 2)",
            "SELECT t.id, ceil FROM t, ceil(t.g / 2.0)",
            "SELECT t.id, floor FROM t, floor(t.g / 2.0)",
            "SELECT t.id, f.f FROM t, ceil(t.g / 2.0) AS f",
            "SELECT t.id, p.p FROM t, position('b' IN t.s) AS p",
            "SELECT t.id, position FROM t, position('b' IN t.s)",
            "SELECT t.id, extract FROM t, extract(year FROM t.d)",
            "SELECT t.id, e.e FROM t, extract(year FROM t.d) AS e",
            "SELECT t.id, date_part FROM t, date_part('year', t.d)",
        ):
            with self.subTest(select=select):
                self.tearDown()
                self.setUp()
                select = select.replace("{sch}", f'"{self.schema}"')
                self._differential(
                    self.TYPED, f"CREATE VIEW mv AS {select}", "mv", select, self.TYPED_DML, "UPDATE t SET x = x + 1000, g = g + 1",
                )

    def test_operator_results_are_typed_by_the_server(self) -> None:
        cur = self.conn.cursor()
        cur.execute("SHOW server_version_num")
        pg_ver = int(cur.fetchone()[0])
        self.conn.commit()
        selects = [
            "SELECT id, x ^ 2 AS p FROM t",
            "SELECT id, 2 ^ x AS p FROM t",
            "SELECT id, @ x AS a FROM t",
            "SELECT id, x ^ 2 + @ x AS m FROM t",
        ]
        if pg_ver >= 160000:  # hexadecimal integer literals are PostgreSQL 16+
            selects += ["SELECT id, 0x1F + id AS h FROM t", "SELECT id, 0x1F + x AS h FROM t"]
        for select in selects:
            with self.subTest(select=select):
                self.tearDown()
                self.setUp()
                self._differential(
                    self.TYPED, f"CREATE VIEW mv AS {select}", "mv", select, self.TYPED_DML, "UPDATE t SET x = x + 1000, g = g + 1",
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)

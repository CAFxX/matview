#!/usr/bin/env python3
"""Fail-closed provability of the exact floating-point refresh default.

Under the default (exact) mode a view with an order-sensitive floating-point
aggregate is maintained by a full refresh of its ORIGINAL query, so every stored
column type must equal the type the engine gives the original query. The types
are derived from declared base-table columns; matview.scope_resolver is the ONE
resolver deciding, for every nesting level and join form, whether an aggregate's
argument columns are provably declared base-table columns. Everything not
provable is refused (UnsupportedMaterializedViewError), never guessed.

Four independent adversarial reviews each found the same class in a different
shape (an aggregate argument that could not be proven to be a base column was
classified approximate but its stored type was derived wrongly). The cases below
are the minimal repros of those reviews plus the shapes a schema-aware
generator found (same-named columns of different types in different tables;
aggregates at every nesting level, windows, USING/NATURAL/ON joins, set
operations, scalar/correlated/EXISTS/IN subqueries; PostgreSQL 18, MySQL 8.4,
MariaDB 11.8).

* Offline (no database): the resolver verdicts and the plan decision of every
  case on PostgreSQL 18, MySQL 8.4 and MariaDB 11.8.
* Native (POSTGRES_DSN / MYSQL_DSN): every ACCEPTED shape is compared with the
  original view after population and after DML (values, Python types, column
  type family); every refused shape is refused through the manager with a
  clear message, never a raw error.
"""

from __future__ import annotations

import unittest
import warnings
from types import SimpleNamespace
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

import sqlglot
from hypothesis import HealthCheck, given, settings, strategies as st
import sqlglot.tokens
from sqlglot import TokenType as SQLGlotTokenType
from sqlglot import exp as sqlglot_exp

from matview_sync import (
    Dialect,
    EngineLimitationWarning,
    MaterializedViewManager,
    UnsupportedMaterializedViewError,
    MaintenanceStrategy,
    generate_materialized_view,
    parse_table_schema,
)
from matview.diagnostics import (
    EXACT_LEAD,
    FLOAT_PLAN_DEPENDENT_REFUSED,
    FLOAT_RELAXED_MAINTENANCE,
    FLOAT_RELAXED_REFRESH,
    RELAXED_LEAD,
    DiagnosedRefusal,
)
from matview.engines import _sqlglot_dialect
from matview.dialects.base import DialectBaseMixin
from matview.scope_resolver import (BASE, CONFLICT, UNKNOWN, ScopeResolver, integer_arithmetic_type,
                                    reads_one_set_operation)
from matview.sql_frontend import parse_sql_ast
from test_avg_concurrent_maintenance import _connect, _native_engines

# ta.x INT, tb.x DOUBLE, tc.x DECIMAL: the same column NAME with different TYPES.
_SCHEMAS = {
    "pg": (Dialect.POSTGRES, "postgresql 18",
           "CREATE TABLE ta (id BIGINT PRIMARY KEY, g INT, x INTEGER, y DOUBLE PRECISION);"
           "CREATE TABLE tb (id BIGINT PRIMARY KEY, g INT, x DOUBLE PRECISION, y NUMERIC(12,3));"
           "CREATE TABLE tc (id BIGINT PRIMARY KEY, g INT, x NUMERIC(12,3), y INTEGER);"
           "CREATE TABLE te (id BIGINT PRIMARY KEY, g BIGINT, y DOUBLE PRECISION);"),
    "mysql": (Dialect.MYSQL, "mysql 8.4",
              "CREATE TABLE ta (id BIGINT PRIMARY KEY, g INT, x INT, y DOUBLE);"
              "CREATE TABLE tb (id BIGINT PRIMARY KEY, g INT, x DOUBLE, y DECIMAL(12,3));"
              "CREATE TABLE tc (id BIGINT PRIMARY KEY, g INT, x DECIMAL(12,3), y INT);"
              "CREATE TABLE te (id BIGINT PRIMARY KEY, g BIGINT, y DOUBLE);"),
    "mariadb": (Dialect.MYSQL, "mariadb 11.8",
                "CREATE TABLE ta (id BIGINT PRIMARY KEY, g INT, x INT, y DOUBLE);"
                "CREATE TABLE tb (id BIGINT PRIMARY KEY, g INT, x DOUBLE, y DECIMAL(12,3));"
                "CREATE TABLE tc (id BIGINT PRIMARY KEY, g INT, x DECIMAL(12,3), y INT);"
                "CREATE TABLE te (id BIGINT PRIMARY KEY, g BIGINT, y DOUBLE);"),
}


REFRESH_OPT_IN = ("FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED",)


def _plan(kind: str, select: str, accept: Sequence[str] = REFRESH_OPT_IN) -> Any:
    """Compile under the full-refresh opt-in (the fail-closed typing of the
    refresh is what this module tests); ``accept=()`` is the default."""
    dialect, version, ddl = _SCHEMAS[kind]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return generate_materialized_view(
            parse_table_schema(ddl, dialect=dialect), f"CREATE VIEW v AS {select};",
            dialect=dialect, engine_version=version, ignore_limitations=True,
            accept_limitations=tuple(accept),
        )


def _resolver(select: str, kind: str = "pg") -> Tuple[Any, ScopeResolver]:
    dialect, _, ddl = _SCHEMAS[kind]
    root = sqlglot.parse_one(select, read="postgres" if dialect == Dialect.POSTGRES else "mysql")
    return root, ScopeResolver(root, parse_table_schema(ddl, dialect=dialect), common_type=lambda ts, has_null: next((t for t in ts if "DOUBLE" in t), ts[0]), literal_type=lambda lit: "INT")


class ResolverVerdicts(unittest.TestCase):
    """The resolver alone: scope chain, shadowing, derived columns, USING."""

    def status(self, select: str, column: str, table: str = "") -> Tuple[str, str]:
        root, rs = _resolver(select)
        cols = [c for c in root.find_all(sqlglot_exp.Column) if c.name == column and (c.table or "") == table]
        r = rs.resolve(cols[0])
        return r.status, (f"{r.table}.{r.column.data_type}" if r.column is not None else r.reason)

    def test_table_driven(self) -> None:
        cases = [
            # (select, column, qualifier, expected status, expected type/table fragment)
            ("SELECT SUM(t.x) FROM ta t", "x", "t", BASE, "ta.INT"),
            ("SELECT SUM(x) FROM ta", "x", "", BASE, "ta.INT"),
            # An alias that is also an alias in a subquery is resolved in its OWN scope.
            ("SELECT t.g, (SELECT SUM(t.x) FROM tb t WHERE t.id = 1) FROM ta t", "x", "t", BASE, "tb.DOUBLE PRECISION"),
            ("WITH q AS (SELECT t.id AS id, AVG(t.x) OVER (PARTITION BY t.g) AS w FROM tb t) "
             "SELECT SUM(t.x) FROM ta t JOIN q ON q.id = t.id", "x", "t", BASE, "ta.INT"),
            # Derived-table / CTE columns: only a bare pass-through column is provable.
            ("SELECT SUM(d.x) FROM (SELECT g, x FROM tb) d", "x", "d", BASE, "tb.DOUBLE PRECISION"),
            ("WITH c AS (SELECT g, x FROM ta) SELECT SUM(c.x) FROM c", "x", "c", BASE, "ta.INT"),
            ("SELECT SUM(d.n) FROM (SELECT g, COUNT(*) AS n FROM ta GROUP BY g) d", "n", "d", UNKNOWN, "expression"),
            ("SELECT SUM(d.s) FROM (SELECT g, SUM(x) AS s FROM ta GROUP BY g) d", "s", "d", UNKNOWN, "expression"),
            ("SELECT SUM(d.w) FROM (SELECT AVG(x) OVER (PARTITION BY g) AS w FROM tb) d", "w", "d", UNKNOWN, "expression"),
            ("SELECT SUM(d.x) FROM (SELECT * FROM ta) d", "x", "d", UNKNOWN, ""),
            ("WITH RECURSIVE r(n, v) AS (SELECT 1, 1 UNION ALL SELECT n + 1, v * 2 FROM r WHERE n < 3) SELECT SUM(r.v) FROM r",
             "v", "r", UNKNOWN, "recursive CTE"),
            # USING / NATURAL / ambiguity: provable only when every source has the identical declared type.
            ("SELECT SUM(x) FROM ta JOIN tb USING (g, x)", "x", "", CONFLICT, "different types"),
            ("SELECT SUM(x) FROM tb RIGHT JOIN ta USING (g, x)", "x", "", CONFLICT, "different types"),
            ("SELECT SUM(x) FROM ta NATURAL JOIN tb", "x", "", CONFLICT, "different types"),
            ("SELECT SUM(g) FROM ta JOIN tb USING (g)", "g", "", BASE, "INT"),
            ("SELECT SUM(a.x) FROM ta a JOIN tb b USING (g)", "x", "a", BASE, "ta.INT"),
            # Correlated reference to the OUTER query.
            ("SELECT g FROM ta t WHERE EXISTS (SELECT 1 FROM tb u GROUP BY u.g HAVING SUM(t.x) > 0)", "x", "t", BASE, "ta.INT"),
            # Set-operation derived table: the common type of bare base columns.
            ("SELECT SUM(u.x) FROM (SELECT x FROM ta UNION ALL SELECT x FROM tb) u", "x", "u", BASE, "None.DOUBLE PRECISION"),
            ("SELECT SUM(u.x) FROM (SELECT x * 2 AS x FROM ta UNION ALL SELECT x FROM tb) u", "x", "u", UNKNOWN, "expression"),
            # Recursive CTE: an anchor/step pair of the same base type, a depth counter
            # (integer literal anchor, `previous + 1` step) and a pass-through are provable.
            ("WITH RECURSIVE r(id, root_id, score, depth) AS (SELECT id, id, x, 0 FROM ta UNION ALL "
             "SELECT n.id, t.root_id, n.x, t.depth + 1 FROM ta n JOIN r t ON n.g = t.id WHERE t.depth < 3) "
             "SELECT root_id, SUM(score), MAX(depth) FROM r GROUP BY root_id", "score", "", BASE, "None.INT"),
            ("WITH RECURSIVE r(id, root_id, score, depth) AS (SELECT id, id, x, 0 FROM ta UNION ALL "
             "SELECT n.id, t.root_id, n.x, t.depth + 1 FROM ta n JOIN r t ON n.g = t.id WHERE t.depth < 3) "
             "SELECT root_id, SUM(score), MAX(depth) FROM r GROUP BY root_id", "depth", "", BASE, "None.INT"),
            # ... a step that changes the type (`v * 1.5`) or reads another table's column is not.
            ("WITH RECURSIVE r(n, v) AS (SELECT 1, 1 UNION ALL SELECT n + 1, v * 1.5 FROM r WHERE n < 3) SELECT SUM(v) FROM r",
             "v", "", UNKNOWN, "recursive CTE"),
            ("WITH RECURSIVE r(n, v) AS (SELECT 1, x FROM ta UNION ALL SELECT n + 1, b.x FROM r JOIN tb b ON b.id = r.n) "
             "SELECT SUM(v) FROM r", "v", "", BASE, "None.DOUBLE PRECISION"),
            # Table function / unknown relation.
            ("SELECT SUM(s.v) FROM generate_series(1, 3) AS s(v)", "v", "s", UNKNOWN, ""),
            ("SELECT SUM(zz) FROM ta", "zz", "", UNKNOWN, ""),
        ]
        for select, column, qual, want_status, want_frag in cases:
            with self.subTest(select=select):
                status, detail = self.status(select, column, qual)
                self.assertEqual(status, want_status, detail)
                self.assertIn(want_frag, detail)


# (label, select, reason fragment). Refused on every engine, with a clear message.
_REFUSED: List[Tuple[str, str, str]] = [
    # Review 4 (HIGH 1): aggregate over a derived-table / CTE column of unknown type.
    ("derived_sum_of_float", "SELECT d.g AS k, AVG(d.s) AS o FROM (SELECT g, SUM(x) AS s FROM tb GROUP BY g) d GROUP BY d.g",
     "expression"),
    ("cte_stddev_of_int", "WITH c AS (SELECT g, STDDEV_POP(x) AS s FROM ta GROUP BY g) SELECT g, SUM(c.s) AS o FROM c GROUP BY g",
     "expression"),
    # Review 4 (HIGH 2): a shadowed alias resolved through the OUTER scope in a window / CTE.
    ("shadowed_alias_window",
     "WITH q AS (SELECT t.id AS id, AVG(t.x) OVER (PARTITION BY t.g) AS w FROM tb t) "
     "SELECT t.g AS g, SUM(q.w) AS s FROM ta t JOIN q ON q.id = t.id GROUP BY t.g", "expression"),
    # Review 4 (HIGH 3): a USING/NATURAL-merged column typed from the first table.
    ("using_conflict", "SELECT g, SUM(x) AS s FROM ta JOIN tb USING (g, x) GROUP BY g", "different types"),
    ("using_right_join", "SELECT g, SUM(x) AS s FROM tb RIGHT JOIN ta USING (g, x) GROUP BY g", "different types"),
    # MAX is not order-sensitive: only the strategy-independent conflict refusal catches it.
    ("using_conflict_minmax", "SELECT g, MAX(x) AS m FROM ta JOIN tb USING (g, x) GROUP BY g", "different types"),
    ("natural_conflict", "SELECT g, SUM(x) AS s FROM ta NATURAL JOIN tb GROUP BY g", "different types"),
    # Window function over an unprovable column.
    ("window_over_derived", "SELECT d.id AS id, SUM(d.w) OVER (PARTITION BY d.g) AS s "
     "FROM (SELECT id, g, SUM(x) OVER (PARTITION BY g) AS w FROM tb) d", "expression"),
    # Round 3: a recursive CTE column.
    ("recursive_cte", "WITH RECURSIVE r(n, v) AS (SELECT 1, 1.5 UNION ALL SELECT n + 1, v * 2 FROM r WHERE n < 3) "
     "SELECT a.g AS g, SUM(r.v) AS s FROM tb a CROSS JOIN r GROUP BY a.g", "recursive CTE"),
    # An aggregate nested in a derived table / CTE / subquery projection feeding a stored column.
    ("nested_aggregate_in_derived", "SELECT d.g AS g, d.s AS s, SUM(b.x) AS t FROM "
     "(SELECT g, MAX(x) AS s FROM ta GROUP BY g) d JOIN tb b ON b.g = d.g GROUP BY d.g, d.s", "derived table, CTE"),
    ("scalar_subquery_over_derived_expression", "SELECT g, SUM(x) AS s, "
     "(SELECT MAX(d.y) FROM (SELECT y * 2 AS y FROM tc) d) AS m FROM tb GROUP BY g", "expression"),
    # A compound item whose type is not provable (decimal scale of AVG * 2).
    ("compound_decimal", "SELECT g, AVG(x) * 2 AS a, SUM(y) AS s FROM ta GROUP BY g", "larger expression"),
    # A column the stored-type derivation cannot confirm (non-first set-operation branch of a derived union).
    ("derived_union_expression", "SELECT u.g AS g, SUM(u.x) AS s FROM "
     "(SELECT g, x * 2 AS x FROM ta UNION ALL SELECT g, x FROM tb) u GROUP BY u.g", "expression"),
    # Only the class of check each of these exercises can reject them (mutation-tested):
    ("setop_branch_types_differ", "SELECT g, SUM(x) AS s FROM ta GROUP BY g UNION ALL SELECT g, SUM(x) AS s FROM tb GROUP BY g",
     "identical types"),
    ("shadowed_scalar_subquery_derived_expression",
     "SELECT g, (SELECT SUM(x) FROM (SELECT x * 2 AS x FROM tb) d) AS q FROM ta GROUP BY g",
     "derived table or CTE column x is an expression"),
    ("minmax_decimal_integer_expression",
     "SELECT t.g AS g, MIN(c.x + c.y) AS m, SUM(t.y) AS s FROM ta t JOIN tc c ON t.g = c.g GROUP BY t.g",
     "MIN/MAX over an expression"),
    ("same_text_two_types", "SELECT t.g AS g, SUM(t.y) AS s, (SELECT MAX(t.y) FROM tb t) AS m FROM ta t GROUP BY t.g",
     "different types"),
]

# Accepted by the full refresh of the original query, announced on every engine.
_REFRESHED: List[Tuple[str, str]] = [
    ("plain_float", "SELECT g, SUM(y) AS s, AVG(y) AS a, COUNT(*) AS c FROM ta GROUP BY g"),
    ("qualified_other_table", "SELECT t.g AS g, SUM(u.x) AS s FROM ta t JOIN tb u ON t.g = u.g GROUP BY t.g"),
    ("same_name_exact_vs_float", "SELECT t.g AS g, SUM(t.x) AS si, SUM(u.x) AS sf FROM ta t JOIN tb u ON t.g = u.g GROUP BY t.g"),
    ("shadowed_alias_in_subquery", "SELECT t.g AS g, SUM(t.y) AS s FROM ta t "
     "WHERE t.g IN (SELECT t.g FROM tb t WHERE t.x > 0) GROUP BY t.g"),
    ("where_subquery_float", "SELECT g, COUNT(*) AS c FROM ta WHERE x > (SELECT AVG(w.x) FROM tb w) GROUP BY g"),
    ("using_same_type", "SELECT g, SUM(a.y) AS s, COUNT(*) AS c FROM ta a JOIN tc c USING (g) GROUP BY g"),
    ("derived_passthrough", "SELECT d.g AS k, SUM(d.x) AS s FROM (SELECT g, x FROM tb) d GROUP BY d.g"),
    ("derived_union_common_type", "SELECT u.g AS g, SUM(u.x) AS s FROM "
     "(SELECT g, x FROM ta UNION ALL SELECT g, x FROM tb) u GROUP BY u.g"),
    ("scalar_subquery_projection", "SELECT g, SUM(x) AS s, (SELECT MAX(w.y) FROM tc w) AS m FROM tb GROUP BY g"),
    ("setop_same_typed_shape", "SELECT g, SUM(y) AS s FROM ta GROUP BY g UNION ALL SELECT g, SUM(x) AS s FROM tb GROUP BY g"),
    ("recursive_passthrough", "WITH RECURSIVE r(id, g, y, d) AS (SELECT id, g, y, 0 FROM ta UNION ALL "
     "SELECT n.id, n.g, r.y, r.d + 1 FROM ta n JOIN r ON n.g = r.id WHERE r.d < 2) SELECT g, SUM(y) AS s FROM r GROUP BY g"),
    ("float_compound", "SELECT g, COALESCE(SUM(y), 0) - COALESCE(SUM(y * 2), 0) AS d FROM ta GROUP BY g"),
]


# Shapes whose float aggregate reads 2+ table instances: refused on MySQL/MariaDB
# (plan dependence), announced full refresh on PostgreSQL.
_MULTI_TABLE = {
    "qualified_other_table", "same_name_exact_vs_float", "shadowed_alias_in_subquery", "using_same_type",
    "scalar_subquery_projection", "recursive_passthrough",
}
# Refusal cases whose type-provability reason is reported on MySQL/MariaDB too
# (the aggregate reads one table instance, or the type check runs first).
_TYPE_REASON_ON_MYSQL = {"derived_sum_of_float", "compound_decimal",
                         "setop_branch_types_differ", "using_conflict", "using_right_join", "natural_conflict",
                         "using_conflict_minmax"}


# Views with no floating-point aggregate that master's derived-table / CTE
# typing types exactly (AVG over a COUNT column is an exact NUMERIC/DECIMAL):
# not float views, so the float guard does not apply; they keep master's full
# refresh and are checked natively below like the refreshed shapes.
_EXACT_NON_FLOAT: List[Tuple[str, str]] = [
    ("derived_count", "SELECT d.g AS k, AVG(d.n) AS o FROM (SELECT g, COUNT(*) AS n FROM ta GROUP BY g) d GROUP BY d.g"),
]


class OfflinePlanDecisions(unittest.TestCase):
    def test_exact_non_float_derived_shapes_are_not_float_refreshes(self) -> None:
        for kind in _SCHEMAS:
            for label, select in _EXACT_NON_FLOAT:
                with self.subTest(engine=kind, case=label):
                    plan = _plan(kind, select)
                    self.assertEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)
                    self.assertNotIn(FLOAT_RELAXED_REFRESH, [d.code for d in plan.strategy_diagnostics])
                    self.assertEqual(_backing_columns(plan)[0], ("k", "INT"))

    def test_unprovable_types_are_refused_on_every_engine(self) -> None:
        # PostgreSQL states the exact reason (type provability); MySQL/MariaDB
        # refuse multi-table float sums earlier (plan dependence), so there the
        # case must be refused, whatever the reason.
        for kind in _SCHEMAS:
            for label, select, fragment in _REFUSED:
                with self.subTest(engine=kind, case=label):
                    with self.assertRaises(UnsupportedMaterializedViewError) as ctx:
                        _plan(kind, select)
                    if kind == "pg" or label in _TYPE_REASON_ON_MYSQL:
                        self.assertIn(fragment, str(ctx.exception))

    def test_alias_cycle_never_recurses_and_types_by_scope(self) -> None:
        # A derived-table alias equal to an inner table alias (u) used to recurse
        # without end in the name-based column resolution (an exact view, no float).
        # The scoped set-operation/derived-table typing resolves each column in
        # its own scope: the view compiles (full refresh) with the scope-proven
        # types (k: tb.g INT; a0: MAX(ta.x), INTEGER on PostgreSQL), never a
        # RecursionError; a refusal would also be acceptable, a wrong type is not.
        select = ("SELECT u.k AS k, MAX(u.a0) AS a0 FROM ta d LEFT JOIN "
                  "(SELECT b.g AS k, MAX(u.x) AS a0 FROM tb b JOIN ta u ON b.g = u.g GROUP BY b.g) u "
                  "ON d.g = u.k GROUP BY u.k")
        for kind in _SCHEMAS:
            with self.subTest(engine=kind):
                plan = _plan(kind, select)
                self.assertEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)
                cols = _backing_columns(plan)
                self.assertEqual(cols[0][0], "k")
                self.assertEqual(cols[0][1].split()[0], "INT")
                if kind == "pg":
                    self.assertEqual((cols[1][0], cols[1][1].split()[0]), ("a0", "INT"))

    def test_set_operation_arm_over_a_conflicting_using_column_is_refused(self) -> None:
        # ta.x INTEGER and tb.x DOUBLE PRECISION merged by USING: PostgreSQL types
        # the merged column double precision; the arm must not be skipped (typing
        # k from the other arm, INT, would round 1.5 to 2 and merge groups).
        select = ("SELECT k, COUNT(*) AS c FROM (SELECT x AS k FROM ta FULL JOIN tb USING (x) "
                  "UNION ALL SELECT x FROM ta) d GROUP BY k")
        with self.assertRaisesRegex(UnsupportedMaterializedViewError, "different types"):
            _plan("pg", select)

    def test_derived_key_is_typed_by_its_own_table(self) -> None:
        # d.k is te.g (BIGINT), not the joined ta.g (INT): stored as BIGINT on
        # PostgreSQL (exact float refresh); MySQL/MariaDB refuse the 2-table
        # float sum (plan-dependent order) before typing matters.
        select = "SELECT d.k AS k, SUM(a.y) AS s FROM ta a JOIN (SELECT g AS k FROM te) d ON a.g = d.k GROUP BY d.k"
        for kind in _SCHEMAS:
            with self.subTest(engine=kind):
                if kind != "pg":
                    with self.assertRaisesRegex(UnsupportedMaterializedViewError, "table instances"):
                        _plan(kind, select)
                    continue
                plan = _plan(kind, select)
                self.assertEqual([d.code for d in plan.strategy_diagnostics], [FLOAT_RELAXED_REFRESH])
                cols = _backing_columns(plan)
                self.assertEqual(cols, [("k", "BIGINT"), ("s", "DOUBLE PRECISION")])

    def test_provable_shapes_use_the_announced_full_refresh(self) -> None:
        for kind in _SCHEMAS:
            for label, select in _REFRESHED:
                with self.subTest(engine=kind, case=label):
                    if kind != "pg" and label in _MULTI_TABLE:
                        with self.assertRaisesRegex(UnsupportedMaterializedViewError, "table instances"):
                            _plan(kind, select)
                        continue
                    plan = _plan(kind, select)
                    self.assertEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)
                    self.assertEqual([d.code for d in plan.strategy_diagnostics], [FLOAT_RELAXED_REFRESH])

    def test_mysql_multi_table_float_sum_is_not_exact_by_construction(self) -> None:
        # Measured on MySQL 8.4 (seed 7, 30 random writes): the refresh gave
        # ...4000000000001p+55, a later SELECT / CTAS / INSERT..SELECT ...002.
        select = "SELECT ta.g AS g, SUM(tb.x) AS s FROM ta JOIN tb USING (g, x) GROUP BY ta.g"
        for kind in ("mysql", "mariadb"):
            with self.subTest(engine=kind):
                with self.assertRaisesRegex(UnsupportedMaterializedViewError, "table instances"):
                    _plan(kind, select)
                # The relaxed opt-in stays available and is announced.
                dialect, version, ddl = _SCHEMAS[kind]
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    plan = generate_materialized_view(
                        parse_table_schema(ddl, dialect=dialect), f"CREATE VIEW v AS {select};",
                        dialect=dialect, engine_version=version, ignore_limitations=True,
                        accept_limitations=(
                            "FLOAT_REASSOCIATION_ALLOWED", "ORDER_SENSITIVE_AGGREGATE_NO_RACE_FREE_RECOMPUTE",
                            "MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX",
                        ),
                    )
                self.assertTrue(plan.strategy_diagnostics)
        # PostgreSQL keeps the announced full refresh.
        self.assertEqual(_plan("pg", select).strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)

    def test_relaxed_full_refresh_over_joins_is_announced_relaxed_not_exact(self) -> None:
        # Under the opt-in these MySQL/MariaDB shapes still re-run the query, but
        # their float result depends on the join order (measured: MV ...0001p+55,
        # live ...0002p+55 at step 16): the announcement must be the relaxed one.
        shapes = [
            "SELECT ta.g AS g, SUM(tb.x) AS s FROM ta JOIN tb USING (g, x) GROUP BY ta.g",
            "SELECT d.g AS g, SUM(d.x) AS s FROM (SELECT ta.g AS g, tb.x AS x FROM ta JOIN tb ON ta.g = tb.g) d GROUP BY d.g",
            "SELECT ta.g AS g, SUM(tb.x) AS s FROM ta JOIN tb ON ta.g = tb.g GROUP BY ta.g "
            "UNION ALL SELECT g, SUM(y) AS s FROM ta GROUP BY g",
        ]
        opt_in = ("FLOAT_REASSOCIATION_ALLOWED", "ORDER_SENSITIVE_AGGREGATE_NO_RACE_FREE_RECOMPUTE",
                  "MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX")
        for kind in _SCHEMAS:
            dialect, version, ddl = _SCHEMAS[kind]
            for select in shapes:
                with self.subTest(engine=kind, select=select):
                    if kind == "pg":
                        plan = _plan(kind, select)
                        (d,) = plan.strategy_diagnostics
                        self.assertEqual(d.code, FLOAT_RELAXED_REFRESH)
                        self.assertTrue(d.message.startswith(RELAXED_LEAD), d.message)
                        continue
                    with self.assertRaisesRegex(UnsupportedMaterializedViewError, "table instances"):
                        _plan(kind, select)
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        plan = generate_materialized_view(
                            parse_table_schema(ddl, dialect=dialect), f"CREATE VIEW v AS {select};",
                            dialect=dialect, engine_version=version, ignore_limitations=True,
                            accept_limitations=opt_in,
                        )
                    codes = [d.code for d in plan.strategy_diagnostics]
                    self.assertEqual(codes, [FLOAT_RELAXED_MAINTENANCE], [str(d) for d in plan.strategy_diagnostics])
                    msg = plan.strategy_diagnostics[0].message
                    self.assertTrue(msg.startswith(RELAXED_LEAD), msg)
                    self.assertNotIn(EXACT_LEAD, msg)
                    self.assertIn("table instances", msg)
                    self.assertIn("FLOAT_REASSOCIATION_ALLOWED", {lim.code for lim in plan.limitations})

    def test_default_refuses_with_computed_remedies_on_every_engine(self) -> None:
        # The live float result is plan-dependent: refused by default, not lifted
        # by ignore_limitations, with the two opt-in codes and AST-computed CASTs.
        casts = {"pg": "CAST(y AS DECIMAL)", "mysql": "CAST(y AS DECIMAL(65, 20))",
                 "mariadb": "CAST(y AS DECIMAL(65, 20))"}
        for kind in _SCHEMAS:
            with self.subTest(engine=kind):
                with self.assertRaises(DiagnosedRefusal) as ctx:
                    _plan(kind, "SELECT g, SUM(y) AS s, COUNT(*) AS c FROM ta GROUP BY g", accept=())
                d = ctx.exception.diagnostic
                self.assertEqual(d.code, FLOAT_PLAN_DEPENDENT_REFUSED)
                self.assertIn("plan", d.message)
                self.assertIn("ANALYZE", d.message)
                codes = [r["code"] for r in d.remedies if r["kind"] == "accept_limitation"]
                self.assertEqual(codes, ["FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED", "FLOAT_REASSOCIATION_ALLOWED"])
                (rw,) = [r for r in d.remedies if r["kind"] == "rewrite"]
                self.assertEqual((rw["target"], rw["replacement"]), ("SUM(y)", f"SUM({casts[kind]})"))
                self.assertIn("result type", rw["note"])
                self.assertIn(f"SUM({casts[kind]}) AS s", rw["view_sql"])
                for text in (rw["replacement"], "FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED", "FLOAT_REASSOCIATION_ALLOWED"):
                    self.assertIn(text, str(ctx.exception))
                self.assertEqual(d.to_dict()["remedies"][0]["kind"], "accept_limitation")
        # MySQL/MariaDB VAR/STDDEV stay DOUBLE whatever the argument: no CAST offered.
        with self.assertRaises(DiagnosedRefusal) as ctx:
            _plan("mysql", "SELECT g, VAR_POP(y) AS v FROM ta GROUP BY g", accept=())
        self.assertEqual([r["kind"] for r in ctx.exception.diagnostic.remedies], ["accept_limitation"] * 2)

    def test_review_findings_refusal_and_remedy_edges(self) -> None:
        def refusal(dialect: Dialect, ddl: str, select: str, **kw: Any) -> Any:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                with self.assertRaises(DiagnosedRefusal) as ctx:
                    generate_materialized_view(parse_table_schema(ddl, dialect=dialect), f"CREATE VIEW v AS {select};",
                                               dialect=dialect, ignore_limitations=True, **kw)
            return ctx.exception.diagnostic

        def accepted(dialect: Dialect, ddl: str, select: str) -> Any:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                return generate_materialized_view(parse_table_schema(ddl, dialect=dialect),
                                                  f"CREATE VIEW v AS {select};", dialect=dialect)

        lite = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INT, r REAL, n INT);"
        # SQLite CAST uses the affinity of the type name as written: LONG is NUMERIC (1.5 stays REAL).
        refusal(Dialect.SQLITE, lite, "SELECT g, SUM(CAST(r AS LONG)) AS s FROM t GROUP BY g")
        accepted(Dialect.SQLITE, lite, "SELECT g, SUM(CAST(r AS BIGINT)) AS s, SUM(-9223372036854775808) AS m FROM t GROUP BY g")
        # A literal outside int64 is REAL in SQLite.
        refusal(Dialect.SQLITE, lite, "SELECT g, SUM(9223372036854775808) AS s FROM t GROUP BY g")
        # The scaled rewrite wraps the whole FILTER call and recompiles under the default.
        d = refusal(Dialect.SQLITE, lite, "SELECT g, SUM(r) FILTER (WHERE n > 0) AS s FROM t GROUP BY g")
        for r in [r for r in d.remedies if r["kind"] == "rewrite"]:
            accepted(Dialect.SQLITE, lite, r["view_sql"])
        pg = "CREATE TABLE t (id INT PRIMARY KEY, g INT, x DOUBLE PRECISION, y NUMERIC(10,2)); CREATE TABLE u (id INT PRIMARY KEY, x NUMERIC(10,2));"
        # PostgreSQL CORR/COVAR/REGR are computed in float8 whatever the argument: refused, no CAST offered.
        d = refusal(Dialect.POSTGRES, pg, "SELECT g, CORR(y, y) AS c, REGR_SLOPE(y, y) AS rs FROM t GROUP BY g")
        self.assertEqual([r["kind"] for r in d.remedies], ["accept_limitation"] * 2)
        # Only the flagged call is rewritten (not an exact SUM(x) with the same text elsewhere).
        d = refusal(Dialect.POSTGRES, pg, "SELECT g, SUM(x) AS s, (SELECT SUM(x) FROM u) AS su FROM t GROUP BY g")
        (rw,) = [r for r in d.remedies if r["kind"] == "rewrite"]
        self.assertIn("(SELECT SUM(x) FROM u)", rw["view_sql"])
        # A flattened derived table: no rewrite of the planner's text (names would change).
        d = refusal(Dialect.POSTGRES, pg, 'SELECT q."G", SUM(q."X") AS "Tot" FROM (SELECT g AS "G", x AS "X" FROM t) q GROUP BY q."G"')
        self.assertEqual([r["kind"] for r in d.remedies], ["accept_limitation"] * 2)
        my = "CREATE TABLE t (id INT PRIMARY KEY, g INT, x DOUBLE(100,10), z DOUBLE, KEY(g));"
        # MySQL DECIMAL precision is clamped to 65; a view that keeps an unrewritable STDDEV gets no view_sql.
        d = refusal(Dialect.MYSQL, my, "SELECT g, SUM(x) AS s, STDDEV(z) AS sd FROM t GROUP BY g")
        (rw,) = [r for r in d.remedies if r["kind"] == "rewrite"]
        self.assertEqual(rw["replacement"], "SUM(CAST(x AS DECIMAL(65, 10)))")
        self.assertNotIn("view_sql", rw)
        self.assertIn("stays refused", rw["note"])

    def test_setop_cte_column_of_exact_casts_is_not_a_float_aggregate(self) -> None:
        # A UNION ALL CTE column whose branches are CAST(... AS DECIMAL(p,0))
        # has an exact type: SUM over it is not refused (regression: MariaDB
        # test_native_function_classification r_numeric); a DOUBLE cast still is.
        exact = ("WITH u AS (SELECT id, CAST(1 AS DECIMAL(5,0)) AS x FROM ta UNION ALL "
                 "SELECT id, CAST(2 AS DECIMAL(12,0)) AS x FROM ta) SELECT id, MIN(x) AS mn, SUM(x) AS total FROM u GROUP BY id")
        for kind in _SCHEMAS:
            with self.subTest(engine=kind):
                plan = _plan(kind, exact, accept=())
                self.assertFalse([d for d in plan.strategy_diagnostics if d.code.startswith("FLOAT")])
                with self.assertRaises(DiagnosedRefusal):
                    _plan(kind, exact.replace("DECIMAL(12,0)", "DOUBLE"), accept=())

    def test_computed_rewrite_is_accepted_by_default(self) -> None:
        for kind in _SCHEMAS:
            # (a DECIMAL AVG on MySQL/MariaDB is recomputed per group and needs a
            # group-key index: MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX, see the native test)
            for select in ("SELECT g, SUM(y) AS s, SUM(DISTINCT y) AS sd FROM ta GROUP BY g",
                           "SELECT id, SUM(x) OVER (PARTITION BY g) AS w FROM tb"):
                with self.subTest(engine=kind, select=select):
                    with self.assertRaises(DiagnosedRefusal) as ctx:
                        _plan(kind, select, accept=())
                    view_sql = [r for r in ctx.exception.diagnostic.remedies if r["kind"] == "rewrite"][0]["view_sql"]
                    plan = _plan(kind, view_sql, accept=())
                    self.assertEqual([d.code for d in plan.strategy_diagnostics if d.code.startswith("FLOAT")], [])

    def test_single_table_float_sums_use_the_relaxed_full_refresh_on_every_engine(self) -> None:
        for kind in _SCHEMAS:
            for select in ("SELECT g, SUM(y) AS s, AVG(y) AS a FROM ta GROUP BY g",
                           "SELECT id, SUM(x) OVER (PARTITION BY g) AS w FROM tb"):
                with self.subTest(engine=kind, select=select):
                    plan = _plan(kind, select)
                    self.assertEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)
                    self.assertEqual([d.code for d in plan.strategy_diagnostics], [FLOAT_RELAXED_REFRESH])

    def test_conflicting_types_are_refused_even_for_exact_looking_columns(self) -> None:
        # The first table's INTEGER x used to classify this as exact and type
        # the sum NUMERIC/DECIMAL while the engine's merged column is DOUBLE.
        for kind in _SCHEMAS:
            with self.subTest(engine=kind):
                with self.assertRaisesRegex(UnsupportedMaterializedViewError, "different types"):
                    _plan(kind, "SELECT g, SUM(x) AS s FROM ta JOIN tb USING (g, x) GROUP BY g")

    def test_conflicting_types_are_refused_under_the_relaxed_opt_in_too(self) -> None:
        # The conflict refusal is independent of the strategy: the first
        # table's INT must not type the merged column under any mode.
        dialect, version, ddl = _SCHEMAS["pg"]
        for kind in _SCHEMAS:
            dialect, version, ddl = _SCHEMAS[kind]
            with self.subTest(engine=kind):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    with self.assertRaisesRegex(UnsupportedMaterializedViewError, "different types"):
                        generate_materialized_view(
                            parse_table_schema(ddl, dialect=dialect),
                            "CREATE VIEW v AS SELECT g, SUM(x) AS s FROM ta JOIN tc USING (g, x) GROUP BY g;",
                            dialect=dialect, engine_version=version, ignore_limitations=True,
                            accept_limitations=(
                                "FLOAT_REASSOCIATION_ALLOWED", "ORDER_SENSITIVE_AGGREGATE_NO_RACE_FREE_RECOMPUTE",
                                "MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX",
                            ),
                        )

    def test_exact_views_keep_their_incremental_strategy(self) -> None:
        for kind in _SCHEMAS:
            with self.subTest(engine=kind):
                plan = _plan(kind, "SELECT g, SUM(x) AS s, COUNT(*) AS c FROM ta GROUP BY g")
                self.assertEqual(plan.strategy_diagnostics, ())
                self.assertNotEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)

    def test_where_only_float_aggregates_keep_the_views_own_type_derivation(self) -> None:
        # A float aggregate that only filters (WHERE/HAVING/EXISTS) changes no
        # stored type: a view master accepted keeps being accepted.
        for kind in _SCHEMAS:
            with self.subTest(engine=kind):
                plan = _plan(kind, "SELECT t.g AS g, COUNT(*) AS c FROM ta t WHERE EXISTS "
                                   "(SELECT 1 FROM tb u WHERE u.g = t.g GROUP BY u.g HAVING SUM(u.x) > 1) GROUP BY t.g")
                self.assertEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)


# ---------------------------------------------------------------------------
# Native differential
# ---------------------------------------------------------------------------

_NATIVE_TYPES = {
    Dialect.POSTGRES: {"int": "INTEGER", "dbl": "DOUBLE PRECISION", "dec": "NUMERIC(12,3)"},
    Dialect.MYSQL: {"int": "INT", "dbl": "DOUBLE", "dec": "DECIMAL(12,3)"},
}
_TABLES = {"ta": ("int", "dbl"), "tb": ("dbl", "dec"), "tc": ("dec", "int")}
_HOSTILE = {
    "int": [None, 1, -3, 7, 2147483000],
    "dbl": [None, 0.1, 0.2, 0.3, 1e16, -1e16, 1.5, 2.0 ** 55, -2.5],
    "dec": [None, Decimal("0.100"), Decimal("1.500"), Decimal("-2.250"), Decimal("99999.999")],
}
# (recursive CTE sources: NativeRecursiveCteSources; `te`: offline only.)
def _backing_columns(plan: Any) -> List[Tuple[str, str]]:
    """(name, declared type) of every column of the plan's backing table, from its DDL's AST."""
    ddl = parse_sql_ast(plan.backing_table_ddl, dialect=plan.dialect)
    return [
        (col.name, col.args["kind"].sql(dialect=_sqlglot_dialect(plan.dialect)).upper())
        for col in ddl.find_all(sqlglot_exp.ColumnDef)
    ]


def _table_names(sql: str) -> set:
    """Names of the tables a SELECT reads (sqlglot AST)."""
    return {t.name for t in sqlglot.parse_one(sql).find_all(sqlglot_exp.Table)}


def _rename_tables(sql: str, names: Dict[str, str]) -> str:
    """Replace the identifier tokens ``ta``/``tb``/``tc`` (table names and
    qualifiers) by their per-run names, keeping the rest of the text as is."""
    out = sql
    for tok in reversed(sqlglot.tokens.Tokenizer().tokenize(sql)):
        if tok.token_type == SQLGlotTokenType.VAR and tok.text in names:
            out = out[:tok.start] + names[tok.text] + out[tok.end + 1:]
    return out


_NATIVE_REFUSED = [(l, s) for l, s, _ in _REFUSED if l != "recursive_cte" and "te" not in _table_names(s)]
# MariaDB has no LATERAL; the shapes above use none.


def _exact(v: Any) -> Any:
    if isinstance(v, float):
        return ("float", v.hex())
    if isinstance(v, Decimal):
        return ("decimal", v.as_tuple())
    return (type(v).__name__, v)


def _family(engine: Dialect, code: Any) -> str:
    if engine == Dialect.POSTGRES:
        return {20: "int", 21: "int", 23: "int", 700: "float", 701: "float", 1700: "decimal"}.get(code, str(code))
    if code in (0, 246):
        return "decimal"
    if code in (4, 5):
        return "float"
    return "int" if code in (1, 2, 3, 8, 9) else str(code)


# Order-sensitive float shapes whose refusal offers a CAST rewrite (every engine;
# VAR_POP only on PostgreSQL, where VAR_POP(numeric) is exact).
_REWRITABLE: List[Tuple[str, str]] = [
    ("sum_avg_double", "SELECT g, SUM(y) AS s, AVG(y) AS a, COUNT(*) AS c FROM ta GROUP BY g"),
    ("window_sum_double", "SELECT id, g, SUM(x) OVER (PARTITION BY g) AS w FROM tb"),
]
_REWRITABLE_PG: List[Tuple[str, str]] = [
    ("var_pop_double", "SELECT g, VAR_POP(y) AS v, STDDEV_SAMP(y) AS sd FROM ta GROUP BY g"),
]


class NativeDifferential(unittest.TestCase):
    maxDiff = None

    def _snapshot(self, engine: Dialect, conn: Any, sql: str) -> Tuple[List[Any], List[str]]:
        cur = conn.cursor()
        cur.execute(sql)
        rows = sorted((tuple(_exact(v) for v in r) for r in cur.fetchall()), key=repr)
        fams = [_family(engine, d[1]) for d in cur.description]
        conn.commit()
        return rows, fams

    def test_accepted_shapes_equal_the_original_view_and_refusals_are_clear(self) -> None:
        engines = _native_engines()
        if not engines:
            self.skipTest("POSTGRES_DSN / MYSQL_DSN not set; native engine test only")
        for engine, dsn in engines:
            with self.subTest(engine=engine.value):
                self._run(engine, dsn)

    def _run(self, engine: Dialect, dsn: str) -> None:
        import random
        import uuid

        conn = _connect(engine, dsn)
        sfx = uuid.uuid4().hex[:8]
        schema = f"mv_fc_{sfx}"
        names = {k: f"{k}_{sfx}" for k in _TABLES}
        cur = conn.cursor()
        if engine == Dialect.POSTGRES:
            cur.execute(f'CREATE SCHEMA "{schema}"')
            cur.execute(f'SET search_path TO "{schema}"')
        ty = _NATIVE_TYPES[engine]
        for k, (tx, tyy) in _TABLES.items():
            cur.execute(f"CREATE TABLE {names[k]} (id BIGINT PRIMARY KEY, g INT, x {ty[tx]}, y {ty[tyy]})")
            # A group-key index: MySQL/MariaDB recompute a DECIMAL AVG per group
            # with a locking read (MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX).
            cur.execute(f"CREATE INDEX {names[k]}_g ON {names[k]} (g)")
        conn.commit()
        mgr = MaterializedViewManager(conn, dialect=engine)
        rng = random.Random(255)
        counters = {k: 0 for k in _TABLES}

        def insert(k: str) -> Tuple[str, Tuple[Any, ...]]:
            counters[k] += 1
            tx, tyy = _TABLES[k]
            return (f"INSERT INTO {names[k]} (id, g, x, y) VALUES (%s, %s, %s, %s)",
                    (counters[k], rng.choice([None, 1, 2, 2, 3]), rng.choice(_HOSTILE[tx]), rng.choice(_HOSTILE[tyy])))

        def render(sql: str) -> str:
            return _rename_tables(sql, names)

        registered: List[Tuple[str, str, Any]] = []
        try:
            for _ in range(10):
                for k in _TABLES:
                    cur.execute(*insert(k))
            conn.commit()
            for i, (label, select) in enumerate([*_REFRESHED, *_EXACT_NON_FLOAT]):
                sql = render(select)
                if engine == Dialect.MYSQL and label in _MULTI_TABLE:
                    # Plan-dependent float order over a join: refused on MySQL/MariaDB.
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        with self.assertRaisesRegex(UnsupportedMaterializedViewError, "table instances"):
                            mgr.register_view(f"CREATE VIEW v{i}_{sfx} AS {sql};", ignore_limitations=True,
                                              accept_limitations=REFRESH_OPT_IN)
                    conn.rollback()
                    continue
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    plan = mgr.register_view(f"CREATE VIEW v{i}_{sfx} AS {sql};", ignore_limitations=True,
                                             accept_limitations=REFRESH_OPT_IN)
                conn.commit()
                self.assertEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC, label)
                registered.append((label, sql, plan))
            # The default refuses; the refusal's computed CAST rewrite registers
            # under the default and is maintained exactly (checked below).
            rewritable = list(_REWRITABLE) + (list(_REWRITABLE_PG) if engine == Dialect.POSTGRES else [])
            for i, (label, select) in enumerate(rewritable):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    with self.assertRaises(DiagnosedRefusal) as ctx:
                        mgr.register_view(f"CREATE VIEW d{i}_{sfx} AS {render(select)};", ignore_limitations=True)
                conn.rollback()
                rewrites = [r for r in ctx.exception.diagnostic.remedies if r["kind"] == "rewrite"]
                self.assertTrue(rewrites, label)
                sql = rewrites[0]["view_sql"]
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    # (MySQL/MariaDB: the generic MYSQL_NO_TRUNCATE_TRIGGER needs the global override)
                    plan = mgr.register_view(f"CREATE VIEW c{i}_{sfx} AS {sql};",
                                             ignore_limitations=engine == Dialect.MYSQL)
                conn.commit()
                self.assertFalse([w for w in caught if "FLOAT" in str(w.message)], label)
                self.assertLessEqual({lim.code for lim in plan.limitations}, {"MYSQL_NO_TRUNCATE_TRIGGER"}, label)
                registered.append((f"rewrite:{label}", sql, plan))
            # Refusals through the manager: clear message, not a raw error.
            for label, select in _NATIVE_REFUSED:
                with self.subTest(refused=label):
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        with self.assertRaises(UnsupportedMaterializedViewError):
                            mgr.register_view(f"CREATE VIEW r_{label}_{sfx} AS {render(select)};", ignore_limitations=True)
                    conn.rollback()
            if engine == Dialect.MYSQL:
                # The measured MySQL 8.4 repro (refresh ...4000000000001p+55, later read ...002).
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    with self.assertRaisesRegex(UnsupportedMaterializedViewError, "table instances"):
                        mgr.register_view(
                            f"CREATE VIEW r_plan_{sfx} AS " + render(
                                "SELECT ta.g AS g, SUM(tb.x) AS s FROM ta JOIN tb USING (g, x) GROUP BY ta.g;"),
                            ignore_limitations=True, accept_limitations=REFRESH_OPT_IN,
                        )
                conn.rollback()
            ops: List[Tuple[str, Tuple[Any, ...]]] = []
            for _ in range(12):
                ops.append(insert(rng.choice(list(_TABLES))))
            for k in _TABLES:
                ops.append((f"UPDATE {names[k]} SET x = %s WHERE id = %s", (rng.choice(_HOSTILE[_TABLES[k][0]]), 2)))
                ops.append((f"UPDATE {names[k]} SET g = %s WHERE id = %s", (3, 3)))
                ops.append((f"DELETE FROM {names[k]} WHERE id = %s", (1,)))
            for step in range(len(ops) + 1):
                if step:
                    cur.execute(*ops[step - 1])
                    conn.commit()
                for label, sql, plan in registered:
                    mv = self._snapshot(engine, conn, f"SELECT * FROM {plan.view_name}")
                    live = self._snapshot(engine, conn, sql)
                    self.assertEqual(mv, live, f"{engine.value} {label} step {step}: {ops[step - 1] if step else 'population'}")
        finally:
            conn.rollback()
            cur = conn.cursor()
            if engine == Dialect.POSTGRES:
                cur.execute("SET search_path TO public")
                cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            else:
                for _, _, plan in registered:
                    try:
                        mgr.drop_view(plan.view_name)
                    except Exception:
                        conn.rollback()
                for n in names.values():
                    cur.execute(f"DROP TABLE IF EXISTS {n}")
            conn.commit()
            conn.close()


# Integer arithmetic in a set-operation branch (deferred scale-3 fuzz view
# cte_union_agg_2) is provably integer: the view is not a floating-point view,
# and its set-operation columns have the branches' common type.
_PG, _MY = Dialect.POSTGRES, Dialect.MYSQL
# (dialect, expression, declared column types, type or None if not provable)
_INT_ARITHMETIC = [
    (_PG, "a + b", {"a": "SMALLINT", "b": "INT2"}, "SMALLINT"),
    (_PG, "(a - b) * a", {"a": "SMALLINT", "b": "INTEGER"}, "INTEGER"),
    (_PG, "a + 1", {"a": "SMALLINT"}, "INTEGER"),  # an integer literal is int4
    (_PG, "a * 5000000000", {"a": "SMALLINT"}, "BIGINT"),
    (_PG, "a * b", {"a": "SMALLINT", "b": "INT8"}, "BIGINT"),
    (_MY, "a * 5", {"a": "INT"}, "BIGINT"),
    (_MY, "a + b", {"a": "MEDIUMINT", "b": "INT(11)"}, "BIGINT"),
    (_MY, "a - b", {"a": "TINYINT", "b": "BIGINT"}, "BIGINT"),
    (_MY, "a * 5", {"a": "TINYINT"}, None),  # MariaDB: INT
    (_MY, "a * a", {"a": "MEDIUMINT"}, None),
    (_MY, "a * 5", {"a": "INT(3)"}, None),  # MariaDB sizes the result by display width
    (Dialect.SQLITE, "a * 5", {"a": "INTEGER"}, None),  # overflows into REAL
    (_PG, "a / 2", {"a": "INTEGER"}, None),
    (_PG, "a % 2", {"a": "INTEGER"}, None),
    (_PG, "-a", {"a": "INTEGER"}, None),
    (_PG, "a * 1.5", {"a": "INTEGER"}, None),
    (_PG, "a * '5'", {"a": "INTEGER"}, None),
    (_PG, "a + ABS(a)", {"a": "INTEGER"}, None),
    (_PG, "1 + 2", {}, None),
    (_MY, "((a))", {"a": "TINYINT"}, None),  # no arithmetic: not BIGINT
    (_PG, "a * 18446744073709551615", {"a": "INTEGER"}, None),
    (_PG, "a + missing", {"a": "INTEGER"}, None),
    (_PG, "a * 5", {"a": "NUMERIC(10,2)"}, None),
    (_PG, "a * 5", {"a": "DOUBLE PRECISION"}, None),
    (_PG, "a * 5", {"a": "INTEGER[]"}, None),
    (_PG, "a * 5", {"a": "TEXT"}, None),
    (_PG, "a * 5", {"a": ""}, None),
    (_MY, "a * 5", {"a": "INT UNSIGNED"}, None),
    (_MY, "a * 5", {"a": "INT(10) ZEROFILL"}, None),
    (_MY, "a - 1", {"a": "BIGINT UNSIGNED"}, None),
]
# column types of the property test, and which columns make arithmetic provable
_INT_TYPES = {_PG: ("SMALLINT", "INTEGER", "BIGINT"),
              _MY: ("TINYINT", "SMALLINT", "MEDIUMINT", "INT(3)", "INT", "INT(11)", "BIGINT")}
_INT_PROVING = {_PG: ("p0", "p1", "p2"), _MY: ("p4", "p5", "p6")}


def _int_trees(columns: int) -> Any:
    """+ - * trees over columns p0..p<n-1> and small/large literals, also bare
    parenthesized columns. The left operand always reads a column, so no engine
    folds (and overflows) literals."""
    return st.recursive(
        st.integers(0, columns - 1).map("p{}".format) | st.integers(0, columns - 1).map("(p{})".format),
        lambda tree: st.builds(
            lambda left, op, right, paren: f"({left} {op} {right})" if paren else f"{left} {op} {right}",
            tree, st.sampled_from("+-*"), tree | st.sampled_from(("0", "1", "3", "40000", "3000000000")),
            st.booleans()),
        max_leaves=5)


_ARMS = "SELECT k FROM a UNION ALL SELECT k FROM b"
# (query over tables a and b, reads_one_set_operation)
_SOLE_SOURCE_SHAPES = [
    (f"WITH u AS ({_ARMS}) SELECT k FROM u", True),
    (f"WITH u AS ({_ARMS}) SELECT x.k FROM u AS x WHERE x.k > 0", True),
    (f"SELECT k FROM ({_ARMS}) u", True),
    (f"SELECT k FROM (({_ARMS}) UNION SELECT k FROM a) u", True),
    (_ARMS, False),
    ("SELECT k FROM a", False),
    ("SELECT k FROM (SELECT k FROM a) u", False),
    ("WITH u AS (SELECT k FROM a) SELECT k FROM u", False),
    (f"WITH u AS ({_ARMS}) SELECT u.k FROM u JOIN a ON a.k = u.k", False),
    (f"WITH u AS ({_ARMS}) SELECT k FROM a", False),
    (f"WITH u AS ({_ARMS}) SELECT k FROM s.u", False),
    (f"WITH u AS ({_ARMS}), t AS (SELECT k FROM u) SELECT k FROM u", False),
    (f"WITH RECURSIVE u AS ({_ARMS}) SELECT k FROM u", False),
    (f"WITH u AS ({_ARMS}) SELECT k FROM u WHERE k IN (SELECT k FROM a)", False),
    ("SELECT k FROM (SELECT a.k FROM a JOIN b ON a.k = b.k UNION ALL SELECT k FROM b) u", False),
    ("SELECT k FROM (SELECT k FROM (SELECT k FROM a) z UNION ALL SELECT k FROM b) u", False),
    ("SELECT k FROM (SELECT 1 AS k UNION ALL SELECT k FROM b) u", False),
    ("SELECT k FROM (SELECT k FROM missing UNION ALL SELECT k FROM b) u", False),
    ("WITH a AS (SELECT k FROM a UNION ALL SELECT k FROM b) SELECT k FROM a", False),
]
# End to end: column v<i> is read from a.v<i> in the first branch (a base column
# named like the set-operation column, of another type) and from the case's
# expression over b.c<i> in the second.
_INT_UNION_ARMS = "SELECT k, {left} FROM {a} UNION ALL SELECT k, {right} FROM {b}"
_INT_UNION_FORMS = ("WITH u AS ({arms}) SELECT k, {items} FROM u GROUP BY k",
                    "SELECT k, {items} FROM ({arms}) u GROUP BY k")
# Group key: MySQL's PAD SPACE collation sends the view to the full refresh of
# the original query (the failing fuzz path); an integer key stays incremental.
_INT_UNION_KEYS = {_PG: ("VARCHAR(20)", "INTEGER"), _MY: ("VARCHAR(20) COLLATE utf8mb4_unicode_ci", "INTEGER")}
# (a.v type, b.c type, b's branch expression, large value of c, stored MIN/MAX type)
_INT_UNION_CASES = {
    _PG: [
        ("INTEGER", "INTEGER", "{c} * 5", 10**8, "INT"),
        ("SMALLINT", "SMALLINT", "{c} + {c}", 10**4, "SMALLINT"),
        ("SMALLINT", "INTEGER", "{c} * 5000000000", 10**8, "BIGINT"),
        ("SMALLINT", "BIGINT", "{c}", 10**12, "BIGINT"),
    ],
    _MY: [
        ("INT", "INT", "{c} * 5", 10**9, "BIGINT"),
        ("SMALLINT", "INT", "({c} * {c}) - 1", 3 * 10**4, "BIGINT"),
        ("TINYINT", "BIGINT", "{c}", 10**12, "BIGINT"),
    ],
}


def _int_union_ddl(engine: Dialect, key: str, a: str = "a", b: str = "b") -> List[str]:
    cases = _INT_UNION_CASES[engine]
    return [f"CREATE TABLE {a} (id INT PRIMARY KEY, k {key}, "
            + ", ".join(f"v{i} {c[0]}" for i, c in enumerate(cases)) + ")",
            f"CREATE TABLE {b} (id INT PRIMARY KEY, k {key}, "
            + ", ".join(f"c{i} {c[1]}" for i, c in enumerate(cases)) + ")"]


def _int_union(exprs: Sequence[str], form: int = 0, a: str = "a", b: str = "b") -> str:
    arms = _INT_UNION_ARMS.format(
        a=a, b=b, left=", ".join(f"v{i}" for i in range(len(exprs))),
        right=", ".join(f"{e} AS v{i}" for i, e in enumerate(exprs)))
    items = ", ".join(f"SUM(v{i}) AS s{i}, MIN(v{i}) AS lo{i}, MAX(v{i}) AS hi{i}" for i in range(len(exprs)))
    return _INT_UNION_FORMS[form].format(arms=arms, items=f"COUNT(*) AS n, {items}")


def _case_exprs(engine: Dialect) -> List[str]:
    return [c[2].format(c=f"c{i}") for i, c in enumerate(_INT_UNION_CASES[engine])]


class IntegerSetOpArithmetic(unittest.TestCase):
    def _compile(self, kind: str, ddl: Sequence[str], select: str, accept: Sequence[str] = ()) -> Any:
        dialect, version, _ = _SCHEMAS[kind]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return generate_materialized_view(
                parse_table_schema(";".join(ddl), dialect=dialect), f"CREATE VIEW m AS {select};",
                dialect=dialect, engine_version=version, ignore_limitations=True, accept_limitations=tuple(accept))

    def test_integer_arithmetic_type_table(self) -> None:
        for dialect, text, columns, expected in _INT_ARITHMETIC:
            with self.subTest(dialect=dialect.value, expr=text, columns=columns):
                node = sqlglot.parse_one(f"SELECT {text}", read=_sqlglot_dialect(dialect)).selects[0]
                self.assertEqual(integer_arithmetic_type(node, lambda c: columns.get(c.name), dialect), expected)

    def test_sole_set_operation_source_shapes(self) -> None:
        schemas = parse_table_schema("CREATE TABLE a (k INT); CREATE TABLE b (k INT);", dialect=_PG)
        for sql, expected in _SOLE_SOURCE_SHAPES:
            with self.subTest(sql=sql):
                self.assertEqual(reads_one_set_operation(sqlglot.parse_one(sql, read="postgres"), schemas), expected)

    def test_sole_set_operation_column_lookup_of_unparseable_sql_is_none(self) -> None:
        stub: Any = SimpleNamespace(view=SimpleNamespace(raw_select_sql="SELECT ("), dialect=_PG)
        self.assertIsNone(DialectBaseMixin._sole_setop_col_def(stub, "v"))

    def test_offline_provably_integer_views_need_no_float_opt_in(self) -> None:
        # (engine, group key, query form, accepted codes): both query forms, the
        # default and the fuzz harness's opt-in
        for kind, key, form, accept in (("pg", 0, 0, ()), ("mysql", 0, 1, ()),
                                        ("mariadb", 0, 0, ("FLOAT_REASSOCIATION_ALLOWED",))):
            dialect = _SCHEMAS[kind][0]
            with self.subTest(engine=kind, form=form, accept=accept):
                ddl = _int_union_ddl(dialect, _INT_UNION_KEYS[dialect][key])
                plan = self._compile(kind, ddl, _int_union(_case_exprs(dialect), form), accept)
                self.assertFalse([x.code for x in plan.limitations if "FLOAT" in x.code])
                types = dict(_backing_columns(plan))
                for i, case in enumerate(_INT_UNION_CASES[dialect]):
                    self.assertEqual((types[f"lo{i}"], types[f"hi{i}"]), (case[4], case[4]), case)

    def test_offline_unprovable_or_mixed_columns_are_still_refused(self) -> None:
        # division in the branch; integer arithmetic in a column another branch makes DOUBLE
        for anchor, expr in (("INT", "c / 2"), ("DOUBLE PRECISION", "c * 5")):
            with self.subTest(anchor=anchor, expr=expr):
                ddl = [f"CREATE TABLE a (id INT PRIMARY KEY, k INT, v0 {anchor})",
                       "CREATE TABLE b (id INT PRIMARY KEY, k INT, c INT)"]
                with self.assertRaisesRegex(UnsupportedMaterializedViewError, "is an expression in a branch"):
                    self._compile("pg", ddl, _int_union([expr]), REFRESH_OPT_IN)

    def test_offline_other_shapes_over_integer_arithmetic_stay_refused(self) -> None:
        # Elsewhere a column name can be typed from the wrong relation.
        arms = "SELECT k, v FROM a UNION ALL SELECT k, c * 5 AS v FROM b"
        ddl = ["CREATE TABLE a (id INT PRIMARY KEY, k INT, v INT)", "CREATE TABLE b (id INT PRIMARY KEY, k INT, c INT)"]
        for kind, select in (("pg", "SELECT k, SUM(w) AS s FROM (SELECT k, v AS w FROM u) t GROUP BY k"),
                             ("mysql", "SELECT u.k, SUM(u.v) AS s FROM u JOIN a ON a.id = u.k GROUP BY u.k"),
                             ("mariadb", "SELECT k, SUM(v) AS s FROM u WHERE k IN (SELECT k FROM a) GROUP BY k")):
            with self.subTest(engine=kind, select=select):
                with self.assertRaises(UnsupportedMaterializedViewError):
                    self._compile(kind, ddl, f"WITH u AS ({arms}) {select}")

    def test_sqlite_integer_arithmetic_is_still_refused(self) -> None:
        # SQLite integer arithmetic overflows into REAL, also in STRICT tables.
        ddl = ("CREATE TABLE a (id INTEGER PRIMARY KEY, k INTEGER, v0 INTEGER) STRICT;"
               "CREATE TABLE b (id INTEGER PRIMARY KEY, k INTEGER, c INTEGER) STRICT;")
        with self.assertRaises(DiagnosedRefusal) as ctx:
            generate_materialized_view(parse_table_schema(ddl, dialect=Dialect.SQLITE),
                                       f"CREATE VIEW m AS {_int_union(['c * 5'])};", dialect=Dialect.SQLITE)
        self.assertEqual(ctx.exception.diagnostic.code, FLOAT_PLAN_DEPENDENT_REFUSED)

    def test_native_arithmetic_type_equals_the_engine(self) -> None:
        """Property: a random integer + - * tree is provable exactly when it
        does arithmetic (on MySQL/MariaDB: over a full-width INT or BIGINT), and
        its type is then the one the engine itself gives the branch inside a set
        operation."""
        engines = _native_engines()
        if not engines:
            self.skipTest("POSTGRES_DSN / MYSQL_DSN not set; native engine test only")
        for engine, dsn in engines:
            self._check_types_against_engine(engine, dsn)

    def _check_types_against_engine(self, engine: Dialect, dsn: str) -> None:
        import uuid

        types = _INT_TYPES[engine]
        declared = {f"p{i}": t for i, t in enumerate(types)}
        conn = _connect(engine, dsn)
        cur = conn.cursor()
        # not TEMPORARY: MySQL cannot read a temporary table twice in one query
        source, result = (f"mv_iu_{x}_{uuid.uuid4().hex[:8]}" for x in "pr")
        cur.execute(f"CREATE TABLE {source} (" + ", ".join(f"{n} {t}" for n, t in declared.items()) + ")")
        conn.commit()

        @settings(derandomize=True, database=None, deadline=None, max_examples=10,
                  suppress_health_check=[HealthCheck.too_slow])
        @given(st.lists(_int_trees(len(types)), min_size=1, max_size=30))
        def check(exprs: List[str]) -> None:
            proven = [integer_arithmetic_type(sqlglot.parse_one(f"SELECT {e}", read=_sqlglot_dialect(engine)).selects[0],
                                              lambda c: declared.get(c.name), engine) for e in exprs]
            # the other branch is the narrowest column, so the union's type is the expression's
            cur.execute(f"CREATE TABLE {result} AS SELECT "
                        + ", ".join(f"{e} AS x{i}" for i, e in enumerate(exprs))
                        + f" FROM {source} UNION ALL SELECT " + ", ".join(["p0"] * len(exprs)) + f" FROM {source}")
            if engine == _PG:
                cur.execute("SELECT format_type(atttypid, NULL) FROM pg_attribute "
                            "WHERE attrelid = %s::regclass AND attnum > 0 ORDER BY attnum", (result,))
                native = [str(r[0]).upper() for r in cur.fetchall()]
            else:
                cur.execute(f"SHOW COLUMNS FROM {result}")
                native = [str(r[1]).partition("(")[0].upper() for r in cur.fetchall()]
            cur.execute(f"DROP TABLE {result}")
            conn.commit()
            expected = [t if any(op in e for op in "+-*") and any(c in e for c in _INT_PROVING[engine]) else None
                        for e, t in zip(exprs, native)]
            self.assertEqual(proven, expected, exprs)

        try:
            check()
        finally:
            conn.rollback()
            cur.execute(f"DROP TABLE IF EXISTS {result}")
            cur.execute(f"DROP TABLE {source}")
            conn.commit()
            conn.close()

    def test_native_rows_and_column_types_equal_the_original_view(self) -> None:
        engines = _native_engines()
        if not engines:
            self.skipTest("POSTGRES_DSN / MYSQL_DSN not set; native engine test only")
        for engine, dsn in engines:
            self._run_native(engine, dsn)

    def _run_native(self, engine: Dialect, dsn: str) -> None:
        import uuid

        conn = _connect(engine, dsn)
        cur = conn.cursor()
        suffix = uuid.uuid4().hex[:8]
        schema = f"mv_iu_{suffix}"
        if engine == _PG:
            cur.execute(f'CREATE SCHEMA "{schema}"')
            cur.execute(f'SET search_path TO "{schema}"')
            conn.commit()
        mgr = MaterializedViewManager(conn, dialect=engine)
        views: List[str] = []
        tables: List[str] = []

        def rows(sql: str) -> List[Any]:
            cur.execute(sql)
            out = sorted((tuple(_exact(v) for v in r) for r in cur.fetchall()), key=repr)
            conn.commit()
            return out

        def column_types(relation: str) -> List[Any]:
            if engine == _PG:
                cur.execute("SELECT attname, format_type(atttypid, NULL) FROM pg_attribute "
                            "WHERE attrelid = %s::regclass AND attnum > 0 ORDER BY attnum", (relation,))
            else:  # data type and scale: SUM's DECIMAL precision is not part of the value type
                cur.execute("SELECT column_name, data_type, numeric_scale FROM information_schema.columns "
                            "WHERE table_schema = DATABASE() AND table_name = %s ORDER BY ordinal_position",
                            (relation,))
            return [tuple(r) for r in cur.fetchall()]

        cases = _INT_UNION_CASES[engine]
        names = ", ".join(f"c{i}" for i in range(len(cases)))

        try:
            for key, form in ((0, 0), (1, 1)):
                a, b, view, ctas = (f"{x}_{suffix}_{key}" for x in "abmc")
                tables += [ctas, a, b]
                for statement in _int_union_ddl(engine, _INT_UNION_KEYS[engine][key], a, b):
                    cur.execute(statement)
                if engine == _MY:
                    for table in (a, b):
                        cur.execute(f"CREATE INDEX {table}_k ON {table} (k)")
                k1, k2 = ("'x'", "'y'") if key == 0 else ("1", "2")
                lead = ", ".join(f"v{i}" for i in range(len(cases)))

                def b_row(ident: int, k: str, values: Sequence[int]) -> str:
                    return f"INSERT INTO {b} (id, k, {names}) VALUES ({ident}, {k}, {', '.join(map(str, values))})"

                for ident, k, value in ((1, k1, "3"), (2, k2, "NULL")):
                    cur.execute(f"INSERT INTO {a} (id, k, {lead}) VALUES ({ident}, {k}, "
                                f"{', '.join([value] * len(cases))})")
                cur.execute(b_row(1, k1, [3] * len(cases)))
                cur.execute(b_row(2, k2, [-3] * len(cases)))
                conn.commit()
                sql = _int_union(_case_exprs(engine), form, a, b)
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    # MySQL/MariaDB: the generic MYSQL_NO_TRUNCATE_TRIGGER needs the global override
                    plan = mgr.register_view(f"CREATE VIEW {view} AS {sql};", ignore_limitations=engine == _MY)
                conn.commit()
                views.append(plan.view_name)
                self.assertLessEqual({x.code for x in plan.limitations}, {"MYSQL_NO_TRUNCATE_TRIGGER"})
                large = ", ".join(f"c{i} = -{c[3]}" for i, c in enumerate(cases))
                for step in (None, b_row(3, k2, [c[3] for c in cases]), f"UPDATE {b} SET {large} WHERE id = 1",
                             f"DELETE FROM {b} WHERE id = 3"):
                    if step:
                        cur.execute(step)
                        conn.commit()
                    self.assertEqual(rows(f"SELECT * FROM {view}"), rows(sql), f"{engine.value} {sql}: {step}")
                cur.execute(f"CREATE TABLE {ctas} AS {sql}")
                self.assertEqual(column_types(view), column_types(ctas), f"{engine.value} {sql}")
                conn.commit()
        finally:
            conn.rollback()
            if engine == _PG:
                cur.execute("SET search_path TO public")
                cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            else:
                for view in views:
                    mgr.drop_view(view)
                for table in tables:
                    cur.execute(f"DROP TABLE IF EXISTS {table}")
            conn.commit()
            conn.close()


class SqliteRefusalAndRemedies(unittest.TestCase):
    """SQLite (native, in-process): SUM/AVG/TOTAL over a value that can be
    REAL are refused by default (ANALYZE alone can change the plan's row
    order and the floating-point result); STRICT INTEGER columns and
    CAST(... AS INTEGER) are provably integer and accepted; each computed
    rewrite registers under the default and equals the live view through DML
    with fractional and TEXT inputs in a non-STRICT table."""

    VIEWS = [
        "SELECT g, SUM(x) AS s, AVG(x) AS a, TOTAL(x) AS t, COUNT(*) AS c FROM t GROUP BY g",
        "SELECT id, g, SUM(x) OVER (PARTITION BY g) AS w FROM t",
        "SELECT SUM(DISTINCT x) AS sd FROM t",
    ]

    def _conn(self) -> Any:
        import sqlite3

        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INT, x REAL)")
        conn.execute("CREATE TABLE s (id INTEGER PRIMARY KEY, g INT, n INTEGER) STRICT")
        conn.commit()
        return conn

    @staticmethod
    def _rows(conn: Any, sql: str) -> List[Tuple[Any, ...]]:
        return sorted((tuple((type(v).__name__, v) for v in r) for r in conn.execute(sql).fetchall()), key=repr)

    def test_strict_integer_and_integer_casts_are_accepted(self) -> None:
        conn = self._conn()
        mgr = MaterializedViewManager(conn)
        for i, sql in enumerate((
            "SELECT g, SUM(n) AS s, AVG(n) AS a, TOTAL(n) AS t FROM s GROUP BY g",
            "SELECT g, SUM(CAST(x AS INTEGER)) AS s, SUM(1) AS one FROM t GROUP BY g",
        )):
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                mgr.register_view(f"CREATE VIEW ok{i} AS {sql}")
            self.assertFalse([w for w in caught if "FLOAT" in str(w.message)], sql)

    def test_refused_by_default_and_every_rewrite_stays_exact(self) -> None:
        import random

        for vi, view in enumerate(self.VIEWS):
            with self.subTest(view=view):
                conn = self._conn()
                mgr = MaterializedViewManager(conn)
                for ignore in (False, True):
                    with self.assertRaises(DiagnosedRefusal) as ctx:
                        mgr.register_view(f"CREATE VIEW d{vi} AS {view}", ignore_limitations=ignore)
                d = ctx.exception.diagnostic
                self.assertEqual(d.code, FLOAT_PLAN_DEPENDENT_REFUSED)
                self.assertIn("SQLite", d.message)
                kinds = [r["kind"] for r in d.remedies]
                self.assertEqual(kinds[:2], ["accept_limitation", "accept_limitation"])
                self.assertIn("schema_change", kinds)
                rewrites = [r for r in d.remedies if r["kind"] == "rewrite"]
                self.assertTrue(any("CAST(x AS INTEGER)" in r["replacement"] for r in rewrites))
                self.assertTrue(any("ROUND((x) * 100)" in r["replacement"] for r in rewrites))
                self.assertTrue(all("your choice" in r["note"] for r in rewrites))
                registered = []
                for k, sql in enumerate(dict.fromkeys(r["view_sql"] for r in rewrites)):
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always")
                        plan = mgr.register_view(f"CREATE VIEW c{vi}_{k} AS {sql}")
                    self.assertFalse([w for w in caught if "FLOAT" in str(w.message)], sql)
                    registered.append((plan, sql))
                self.assertEqual(len(registered), 2)
                rng = random.Random(vi)
                hostile = [None, 0.1, 0.2, 0.3, 1.5, -2.5, 1e16, -1e16, 7, "12", "3.75", "abc", 2.0 ** 55]
                ids = list(range(1, 25))
                for step in range(60):
                    op = rng.random()
                    if op < 0.5:
                        conn.execute("INSERT OR REPLACE INTO t VALUES (?, ?, ?)",
                                     (rng.choice(ids), rng.choice([1, 2, None]), rng.choice(hostile)))
                    elif op < 0.8:
                        conn.execute("UPDATE t SET x = ? WHERE id = ?", (rng.choice(hostile), rng.choice(ids)))
                    else:
                        conn.execute("DELETE FROM t WHERE id = ?", (rng.choice(ids),))
                    conn.commit()
                    for plan, sql in registered:
                        self.assertEqual(self._rows(conn, f"SELECT * FROM {plan.view_name}"), self._rows(conn, sql),
                                         f"step {step}: {sql}")
                conn.close()


if __name__ == "__main__":
    unittest.main()

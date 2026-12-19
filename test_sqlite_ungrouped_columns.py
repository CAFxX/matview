#!/usr/bin/env python3
"""SQLite: a grouped SELECT that reads a column outside every aggregate and GROUP BY key.

SQLite accepts `SELECT g, a + b FROM t GROUP BY g` and returns, per group, the columns of an arbitrary
row of the group. Which row depends on the plan's row order, and a plan changes with no write (an index is
created, ANALYZE runs), so no maintenance strategy can keep the view equal to every read of the live view.
matview refuses such a view (code SQLITE_UNGROUPED_COLUMN_REFUSED) unless the column is determined: it
belongs to a table whose whole primary key is a GROUP BY key, so each group is one row of that table.

The oracle is always the live SELECT on the same native SQLite connection, compared exactly (values and
storage classes). Master (before this change) accepted `count(*), a + b` and kept the first row's value
(3 where the live view read 15 after one INSERT) and registered `sum(v) + a` and `HAVING a > 1` as views
that could not be read at all ("no such column: a").
"""

from __future__ import annotations

import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
import warnings
from typing import Any, List, Optional, Tuple

import sqlglot
from hypothesis import HealthCheck, given, settings, strategies as st

from matview import install_materialized_view_sqlite
from matview.cli import main as cli_main
from matview.aggregate_semantics import BaseTableInfo, ungrouped_columns
from matview.diagnostics import EXACT_LEAD, DiagnosedRefusal
from matview.engines import EngineLimitationError
from matview.manager import MaterializedViewManager

SCHEMA = """
CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, a INTEGER, b INTEGER, v INTEGER) STRICT;
CREATE TABLE u (id INTEGER PRIMARY KEY, tid INTEGER, w INTEGER) STRICT;
CREATE TABLE e (id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE, n TEXT UNIQUE, a INTEGER) STRICT;
CREATE TABLE f (id INTEGER PRIMARY KEY, k TEXT NOT NULL, a INTEGER) STRICT;
CREATE TABLE wr (k TEXT PRIMARY KEY, u TEXT, a INTEGER) WITHOUT ROWID;
CREATE UNIQUE INDEX wr_u ON wr (u);
CREATE UNIQUE INDEX f_k ON f (k) WHERE a > 0;
"""
ROWS_T = [(1, "x", 1, 2, 3), (2, "x", 5, 1, 4), (3, "y", 2, 2, 1)]
ROWS_U = [(1, 1, 5), (2, 1, 6), (3, 2, 7)]
ROWS_W = [("a", None, 2), ("b", None, 1), ("c", "x", 3)]
ROWS_E = [(1, "p@x", "n1", 1), (2, "q@x", None, 2), (3, "r@x", None, 3)]
# Statements that move rows in and out of every group, change the bare columns and the keys; the last
# one INSERTs a row whose bare columns differ from the group's first row (what master's count(*) + a + b missed).
DML = [
    "INSERT INTO t VALUES (0, 'x', 7, 8, 1)",
    "INSERT INTO t VALUES (4, 'x', 9, 9, 9)",
    "INSERT INTO u VALUES (4, 4, 1)",
    "UPDATE t SET a = 100 WHERE id = 2",
    "UPDATE t SET a = 11 WHERE id = 1",
    "UPDATE u SET w = 50 WHERE id = 1",
    "UPDATE u SET tid = 2 WHERE id = 1",
    "UPDATE t SET g = 'y' WHERE id = 4",
    "DELETE FROM t WHERE id = 1",
    "DELETE FROM t",
    "INSERT INTO t VALUES (9, 'z', 1, 1, 1)",
    "INSERT INTO e VALUES (4, 's@x', 'n4', 4)",
    "UPDATE e SET a = a + 10, email = 'p2@x' WHERE id = 1",
    "DELETE FROM e WHERE id = 2",
]

# view select -> the ungrouped columns the rule must report (as written), () when the view is supported.
REFUSED = {
    "plus": ("SELECT g, a + b AS s FROM t GROUP BY g", ("a", "b")),
    "scalar_max": ("SELECT g, max(a, b) AS m FROM t GROUP BY g", ("a", "b")),
    "sum_plus_bare": ("SELECT g, sum(v) + a AS s FROM t GROUP BY g", ("a",)),
    "count_plus": ("SELECT g, count(*) AS c, a + b AS s FROM t GROUP BY g", ("a", "b")),
    "count_function": ("SELECT g, count(*) AS c, abs(a) AS x FROM t GROUP BY g", ("a",)),
    "count_case": ("SELECT g, count(*) AS c, CASE WHEN a > 1 THEN 1 ELSE 0 END AS x FROM t GROUP BY g", ("a",)),
    "global_aggregate": ("SELECT count(*) AS c, a + b AS s FROM t", ("a", "b")),
    "having": ("SELECT g, count(*) AS c FROM t GROUP BY g HAVING a > 1", ("a",)),
    # SQLite resolves `v` in HAVING to the column (an arbitrary row's), not to the alias of SUM(v).
    "having_alias_named_like_a_column": ("SELECT g, sum(v) AS v FROM t GROUP BY g HAVING v >= 4", ("v",)),
    "no_aggregate": ("SELECT g, a AS x FROM t GROUP BY g", ("a",)),
    "key_is_not_the_column": ("SELECT a, count(*) AS c FROM t GROUP BY a + b", ("a",)),
    "window_over_bare": ("SELECT g, max(v) AS m, count(*) OVER (PARTITION BY a) AS n FROM t GROUP BY g", ("a",)),
    "order_with_limit": ("SELECT g, count(*) AS c FROM t GROUP BY g ORDER BY a LIMIT 1", ("a",)),
    "correlated_unqualified_outer_column": (
        "SELECT g, count(*) AS c, (SELECT count(*) FROM u WHERE u.tid = a) AS m FROM t GROUP BY g", ("a",)),
    "having_correlated_unqualified": (
        "SELECT g, count(*) AS c FROM t GROUP BY g HAVING (SELECT max(w) FROM u WHERE u.tid = a) > 6", ("a",)),
    "inner_aggregate_over_outer_column": (
        "SELECT g, count(*) AS c, (SELECT max(u.w + t.a) FROM u) AS m FROM t GROUP BY g", ("t.a",)),
    "collated_key_does_not_identify_the_row": ("SELECT id, a AS x FROM t GROUP BY id COLLATE NOCASE", ("a",)),
    "windowed_aggregate_with_filter": (
        "SELECT g, count(*) AS c, max(a) FILTER (WHERE g IS NOT NULL) OVER () AS s FROM t GROUP BY g", ("a",)),
    "joined_table_key_is_not_in_the_group_key": (
        "SELECT t.id, u.id AS uid FROM t JOIN u ON u.tid = t.id GROUP BY t.id", ("u.id",)),
    "nullable_unique_does_not_identify_the_row": ("SELECT n, a AS x FROM e GROUP BY n", ("a",)),
    "partial_unique_does_not_identify_the_row": ("SELECT k, a AS x FROM f GROUP BY k", ("a",)),
    "derived_table_key_is_not_in_the_group_key": (
        "SELECT d.m, d.g AS x FROM (SELECT g, max(a) AS m FROM t GROUP BY g) AS d GROUP BY d.m", ("d.g",)),
    "unique_index_of_a_without_rowid_table_admits_nulls": ("SELECT u, a AS x FROM wr GROUP BY u", ("a",)),
    "union_arm": (
        "SELECT g AS k, count(*) AS c FROM t GROUP BY g UNION ALL SELECT g, a + b FROM t GROUP BY g", ("a", "b")),
    "derived_table": ("SELECT s FROM (SELECT g, a + b AS s FROM t GROUP BY g)", ("a", "b")),
    "cte": ("WITH d AS (SELECT g, a + b AS s FROM t GROUP BY g) SELECT s FROM d", ("a", "b")),
    "join_other_table": (
        "SELECT t.id, u.w + 1 AS x, count(*) AS c FROM t JOIN u ON u.tid = t.id GROUP BY t.id", ("u.w",)),
    "subquery_correlated_to_bare": (
        "SELECT g, (SELECT max(w) FROM u WHERE u.tid = t.a) AS m FROM t GROUP BY g", ("t.a",)),
    "pk_of_other_table_only": (
        "SELECT u.id, t.a + 1 AS x, count(*) AS c FROM t JOIN u ON u.tid = t.id GROUP BY u.id", ("t.a",)),
}
SUPPORTED = {
    "group_key": "SELECT g, count(*) AS c, upper(g) AS ug FROM t GROUP BY g",
    "key_expression": "SELECT a + b AS s, count(*) AS c, (a + b) * 2 AS d FROM t GROUP BY a + b",
    "key_alias": "SELECT g AS k, count(*) AS c FROM t GROUP BY k",
    "key_ordinal_under_collate": "SELECT substr(g, 1, 1) AS gp, count(*) AS c FROM t GROUP BY 1 COLLATE NOCASE",
    "key_quoted_differently": 'SELECT "g", count(*) AS c, upper(G) AS u FROM t GROUP BY g',
    "key_ordinal": "SELECT g, count(*) AS c FROM t GROUP BY 1",
    "primary_key_group_expression": "SELECT t.id, t.a + t.b AS s, count(*) AS c FROM t GROUP BY t.id",
    "primary_key_group_bare_column_next_to_an_aggregate": "SELECT t.id, t.a, count(*) AS c FROM t GROUP BY t.id",
    "primary_key_group_no_aggregate": "SELECT t.id, t.a + t.b AS s FROM t GROUP BY t.id",
    "primary_key_group_join": (
        "SELECT t.id, t.a + t.b AS s, count(u.id) AS c FROM t JOIN u ON u.tid = t.id GROUP BY t.id"),
    "unique_not_null_key": "SELECT email, a + 1 AS x FROM e GROUP BY email",
    "unique_not_null_key_with_aggregate": "SELECT email, a + 1 AS x, count(*) AS c FROM e GROUP BY email",
    "binary_collation_on_the_primary_key": "SELECT id, a + b AS s FROM t GROUP BY id COLLATE BINARY",
    "grouped_derived_table_key": "SELECT d.g, d.m + 1 AS x FROM (SELECT g, max(a) AS m FROM t GROUP BY g) AS d GROUP BY d.g",
    "grouped_cte_key": "WITH d AS (SELECT g, max(a) AS m FROM t GROUP BY g) SELECT d.g, d.m + 1 AS x FROM d GROUP BY d.g",
    # A primary-key group's bare column next to an aggregate through a join: maintained per key group.
    "determined_bare_column_next_to_an_aggregate_in_a_join": (
        "SELECT t.id, t.a, count(*) AS c FROM t JOIN u ON u.tid = t.id GROUP BY t.id"),
    "determined_bare_column_of_the_joined_table_next_to_an_aggregate": (
        "SELECT t.id, u.w, count(*) AS c FROM t JOIN u ON u.id = t.id GROUP BY t.id"),
    "determined_bare_column_next_to_max_of_the_other_table": (
        "SELECT t.id, t.a AS x, max(u.w) AS m FROM t JOIN u ON u.tid = t.id GROUP BY t.id"),
    "determined_bare_column_of_a_left_join_next_to_sum": (
        "SELECT t.id, u.w, t.a, sum(t.b) AS sb FROM t LEFT JOIN u ON u.id = t.a GROUP BY t.id"),
    "join_on_primary_key": "SELECT t.id, u.w + 0 AS w, t.a + 1 AS x, count(*) AS c FROM t JOIN u ON u.id = t.id GROUP BY t.id",
    "join_on_primary_key_no_aggregate": "SELECT t.id, u.w FROM t JOIN u ON u.id = t.id GROUP BY t.id",
    "join_using_primary_key": "SELECT t.id, u.w + 0 AS w, count(*) AS c FROM t JOIN u USING (id) GROUP BY t.id",
    "join_using_unqualified_key": "SELECT id, t.a + 1 AS x, count(*) AS c FROM t JOIN u USING (id) GROUP BY id",
    "left_join_to_a_rowid_alias": "SELECT t.id, u.w, t.a + 1 AS x FROM t LEFT JOIN u ON u.id = t.a GROUP BY t.id",
    "left_outer_join_to_a_rowid_alias": "SELECT t.id, u.w + 1 AS x, count(*) AS c FROM t LEFT OUTER JOIN u ON u.id = t.a GROUP BY t.id",
    "main_qualified_tables": "SELECT t.id, t.a + 1 AS x FROM main.t JOIN main.u ON u.tid = main.t.id GROUP BY main.t.id",
    "unique_index_of_a_without_rowid_table_on_its_primary_key": "SELECT k, a + 1 AS x FROM wr GROUP BY k",
    "unary_plus_key": "SELECT id, a + b AS s FROM t GROUP BY +id",
    "outer_aggregate_in_subquery": "SELECT g, (SELECT max(t.a) FROM u) AS m FROM t GROUP BY g",
    "correlated_to_a_key": "SELECT g, count(*) AS c, (SELECT count(*) FROM u WHERE u.tid = length(g)) AS m FROM t GROUP BY g",
    "inner_scope_shadows_an_outer_source": (
        "SELECT t.g, count(*) AS c FROM t JOIN u ON u.id = t.id GROUP BY t.g "
        "HAVING EXISTS (SELECT 1 FROM t AS t2 WHERE t2.g = t.g AND t2.id IN (SELECT u.id FROM u WHERE u.w > 5))"),
    "aggregates_only": "SELECT g, sum(v) + 1 AS s, count(*) AS c, max(a) + min(b) AS m FROM t GROUP BY g",
    "having_aggregate": "SELECT g, count(*) AS c FROM t GROUP BY g HAVING count(*) > 1 AND g IS NOT NULL",
    "having_alias": "SELECT g, count(*) AS c FROM t GROUP BY g HAVING c > 1",
    "order_without_limit": "SELECT g, count(*) AS c FROM t GROUP BY g ORDER BY a",
    "no_grouping": "SELECT id, a + b AS s FROM t WHERE v > 1",
    "window_without_grouping": "SELECT id, sum(a) OVER (PARTITION BY g) AS s FROM t",
    "aggregate_in_window_spec": "SELECT g, max(v) AS m, count(*) OVER (PARTITION BY max(a)) AS n FROM t GROUP BY g",
    "aggregate_in_subquery": "SELECT g, (SELECT max(w) FROM u WHERE u.tid = 1) AS m FROM t GROUP BY g",
    "union_of_groups": "SELECT g AS k, count(*) AS c FROM t GROUP BY g UNION ALL SELECT g, sum(v) FROM t GROUP BY g",
}


# Refused shapes for which no rewrite is offered because none registers: wrapping the outer column inside the
# subquery's aggregate would nest two aggregates (invalid SQL), and a GROUP BY key under COLLATE NOCASE trips the
# older "Non-aggregated column must appear in GROUP BY" check. A refusal never offers a rewrite it has not verified.
NO_REMEDY = {"inner_aggregate_over_outer_column", "collated_key_does_not_identify_the_row"}


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA)
    conn.executemany("INSERT INTO t VALUES (?,?,?,?,?)", ROWS_T)
    conn.executemany("INSERT INTO u VALUES (?,?,?)", ROWS_U)
    conn.executemany("INSERT INTO e VALUES (?,?,?,?)", ROWS_E)
    conn.executemany("INSERT INTO wr VALUES (?,?,?)", ROWS_W)
    conn.commit()
    return conn


def _install(conn: sqlite3.Connection, select: str, name: str = "v") -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        install_materialized_view_sqlite(conn, f"CREATE VIEW {name} AS {select};", schema_sql=SCHEMA)


def _rows(conn: sqlite3.Connection, sql: str) -> List[Tuple[Any, ...]]:
    return sorted(
        (tuple((type(x).__name__, x) for x in row) for row in conn.execute(sql).fetchall()), key=repr
    )


def _offline(select: str) -> List[str]:
    """The columns (as written) the rule reports for ``select`` with the real tables' keys."""
    info = {
        "t": BaseTableInfo(frozenset({"id", "g", "a", "b", "v"}), (("id",),), "id"),
        "u": BaseTableInfo(frozenset({"id", "tid", "w"}), (("id",),), "id"),
        "e": BaseTableInfo(frozenset({"id", "email", "n", "a"}), (("id",), ("email",)), "id"),
        "f": BaseTableInfo(frozenset({"id", "k", "a"}), (("id",),), "id"),
        "wr": BaseTableInfo(frozenset({"k", "u", "a"}), (("k",),)),
    }
    root = sqlglot.parse_one(select, read="sqlite")
    return sorted({c.sql(dialect="sqlite") for c in ungrouped_columns(
        root, frozenset(), "sqlite", lambda table: info.get(table.name.lower()), lambda call: True)})


class UngroupedColumnRuleTests(unittest.TestCase):
    """The AST rule alone (offline): exactly the listed columns, nothing else."""

    def test_refused_shapes_report_their_columns(self) -> None:
        for name, (select, columns) in REFUSED.items():
            with self.subTest(name):
                self.assertEqual(_offline(select), sorted(columns), select)

    def test_supported_shapes_report_nothing(self) -> None:
        for name, select in SUPPORTED.items():
            with self.subTest(name):
                self.assertEqual(_offline(select), [], select)

    def test_unmodelled_function_over_columns_may_be_an_aggregate(self) -> None:
        # A function sqlglot does not model may be a user-defined aggregate (sqlean's stats_var): its columns
        # are not bare. With the catalog (is_scalar_call) the same call is a scalar and they are.
        root = sqlglot.parse_one("SELECT g, stats_var(a) AS s, my_scalar(b) AS m FROM t GROUP BY g", read="sqlite")
        info = BaseTableInfo(frozenset({"id", "g", "a", "b"}), (("id",),))
        call = lambda scalar: sorted(c.name for c in ungrouped_columns(  # noqa: E731
            root, frozenset(), "sqlite", lambda table: info, lambda fn: fn.name.lower() in scalar))
        self.assertEqual(call(set()), [])
        self.assertEqual(call({"my_scalar"}), ["b"])
        self.assertEqual(call({"stats_var", "my_scalar"}), ["a", "b"])

    def test_primary_key_that_admits_duplicates_does_not_determine_the_row(self) -> None:
        root = sqlglot.parse_one("SELECT id, a + 1 AS x FROM t GROUP BY id", read="sqlite")
        for identity, expected in (((("id",),), []), ((), ["a"])):
            info = BaseTableInfo(frozenset({"id", "a"}), identity)
            found = sorted(c.name for c in ungrouped_columns(
                root, frozenset(), "sqlite", lambda table: info, lambda fn: True))
            self.assertEqual(found, expected, identity)


class UngroupedColumnNativeTests(unittest.TestCase):
    def _assert_exact_through_dml(self, conn: sqlite3.Connection, select: str, context: str) -> None:
        self.assertEqual(_rows(conn, "SELECT * FROM v"), _rows(conn, select), f"{context}: initial")
        for stmt in DML:
            conn.execute(stmt)
            conn.commit()
            self.assertEqual(_rows(conn, "SELECT * FROM v"), _rows(conn, select), f"{context}: after {stmt}")

    def test_refusal_names_the_columns_the_reason_and_remedies_that_equal_the_live_view(self) -> None:
        for name, (select, columns) in REFUSED.items():
            with self.subTest(name):
                conn = _connect()
                objects = conn.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE '%matview%' ORDER BY name").fetchall()
                with self.assertRaises(DiagnosedRefusal) as caught:
                    _install(conn, select)
                diag = caught.exception.diagnostic
                self.assertEqual(diag.code, "SQLITE_UNGROUPED_COLUMN_REFUSED")
                self.assertEqual(sorted(diag.expressions), sorted(columns))
                self.assertIn("arbitrary row of the group", diag.message)
                self.assertIn("no maintenance strategy can keep the view equal", diag.message)
                self.assertNotIn(EXACT_LEAD, diag.message)  # a refusal, not a fallback
                self.assertEqual(  # nothing but the catalog is created by the refused registration
                    conn.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE '%matview%' ORDER BY name").fetchall(), objects)
                # ignore_limitations does not lift it.
                with self.assertRaises(DiagnosedRefusal):
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        install_materialized_view_sqlite(
                            conn, f"CREATE VIEW v AS {select};", schema_sql=SCHEMA, ignore_limitations=True)
                self.assertEqual(len(diag.remedies), 0 if name in NO_REMEDY else 1, diag.remedies)
                for remedy in diag.remedies:
                    fresh = _connect()
                    remedy_sql = remedy["view_sql"]
                    # The remedy registers and equals its own live view through every DML.
                    try:
                        _install(fresh, remedy_sql)
                    except DiagnosedRefusal as refused:
                        self.fail(f"{name}: the remedy is refused: {refused.diagnostic.message}")
                    self._assert_exact_through_dml(fresh, remedy_sql, f"{name} remedy {remedy['replacement']}")

    def test_supported_shapes_register_and_equal_the_live_view_through_dml(self) -> None:
        for name, select in SUPPORTED.items():
            with self.subTest(name):
                conn = _connect()
                try:
                    _install(conn, select)
                except DiagnosedRefusal as refused:
                    self.fail(f"{name} is supported but refused: {refused.diagnostic.message}")
                self._assert_exact_through_dml(conn, select, name)

    def test_the_divergence_on_master_is_real_without_the_refusal(self) -> None:
        # Documents why the rule exists, on the live SELECT alone (no matview involved): a plan change with
        # no write changes the arbitrary row SQLite picks, so a copy taken earlier is no longer equal.
        index_t = "CREATE INDEX t_g_a ON t (g, a DESC)"
        for select, index in (
            (REFUSED["plus"][0], index_t),
            (REFUSED["scalar_max"][0], index_t),
            (REFUSED["no_aggregate"][0], index_t),
            (REFUSED["joined_table_key_is_not_in_the_group_key"][0], "CREATE INDEX u_tid_id ON u (tid, id DESC)"),
            (REFUSED["nullable_unique_does_not_identify_the_row"][0], "CREATE INDEX e_n_a ON e (n, a DESC)"),
        ):
            with self.subTest(select):
                conn = _connect()
                conn.execute("INSERT INTO t VALUES (10, 'x', 3, 3, 3)")
                before = _rows(conn, select)
                conn.execute(index)
                self.assertNotEqual(_rows(conn, select), before, "the index changed no row SQLite picks")

    def test_every_offered_remedy_of_a_refused_corpus_registers_and_equals_the_live_view(self) -> None:
        """A remedy is offered only after a dry run registered it. Over a corpus of refused views (select items x
        GROUP BY keys x HAVING, a fixed deterministic sample) each offered remedy registers by default and equals
        its live view through DML; the sample is large enough that a dry run which rejected everything fails."""
        items = [
            "a + b", "max(a, b)", "abs(a)", "CASE WHEN a > 1 THEN 1 ELSE 0 END", "sum(v) + a", "count(*) + b",
            "(SELECT count(*) FROM u WHERE u.tid = t.id)", "(SELECT max(u.w + t.a) FROM u)",
            "EXISTS (SELECT 1 FROM u WHERE u.tid = t.id)", "max(a) FILTER (WHERE b > 1) OVER ()",
            "count(*) OVER (PARTITION BY a)", "coalesce(a, 0) * 2", "length(g) + a", "a",
        ]
        keys = ["g", "g, b", "v", "g COLLATE NOCASE", "t.g", "a + b"]
        havings = ["", " HAVING count(*) > 1", " HAVING a > 1", " HAVING max(b) > 1 AND a < 9"]
        corpus = [
            f"SELECT {key.split(',')[0]} AS k, count(*) AS c, {item} AS x FROM t GROUP BY {key}{having}"
            for item in items for key in keys for having in havings
        ][::3]
        # Joins: key-determined columns read bare next to an aggregate, through inner and LEFT joins, with UPDATEs
        # of both tables in the DML. A view the rule accepts must equal the live view; a refused one has a remedy.
        corpus += [
            f"SELECT t.id, {item} AS x, {agg} AS c FROM t {join} GROUP BY t.id"
            for item in ("t.a", "u.w", "t.g", "t.a + 1", "u.w + 0", "coalesce(u.w, 0)")
            for agg in ("count(*)", "max(u.w)", "sum(v)", "count(u.id)")
            for join in ("JOIN u ON u.tid = t.id", "JOIN u ON u.id = t.id", "LEFT JOIN u ON u.id = t.a")
        ]
        refused = offered = 0
        for select in corpus:
            conn = _connect()
            try:
                _install(conn, select)
            except DiagnosedRefusal as caught:
                diag = caught.diagnostic
            except ValueError:
                continue  # the older "Non-aggregated column" check (recorded in TODO.md)
            else:
                if " JOIN " in select:
                    self._assert_exact_through_dml(conn, select, f"accepted {select}")
                continue
            if diag.code != "SQLITE_UNGROUPED_COLUMN_REFUSED":
                continue
            refused += 1
            for remedy in diag.remedies:
                offered += 1
                fresh = _connect()
                try:
                    _install(fresh, remedy["view_sql"])
                except Exception as exc:  # any failure of an offered remedy is the defect
                    self.fail(f"{select}: the offered remedy {remedy['view_sql']} does not register: {exc}")
                self._assert_exact_through_dml(fresh, remedy["view_sql"], f"remedy of {select}")
        self.assertGreaterEqual(refused, 100)
        self.assertGreaterEqual(offered, 60)


class UngroupedColumnWithNondeterministicCallTests(unittest.TestCase):
    """A call the engine reports as not deterministic is refused first (NONDETERMINISTIC_EXPR, lifted only by
    ignore_limitations); once lifted, the ungrouped column is still refused, and no rewrite is offered for it:
    the rewrite keeps the call and would be refused the same way."""

    def test_no_remedy_is_offered_for_a_view_calling_a_nondeterministic_function(self) -> None:
        for call, offered in (("length(sqlite_version())", 0), ("length('abc')", 1)):
            with self.subTest(call):
                select = f"SELECT g, {call} + a AS x FROM t GROUP BY g"
                conn = _connect()
                if not offered:
                    with self.assertRaises(EngineLimitationError) as limited:
                        _install(conn, select)
                    self.assertIn("NONDETERMINISTIC_EXPR", str(limited.exception))
                with self.assertRaises(DiagnosedRefusal) as caught, warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    install_materialized_view_sqlite(
                        conn, f"CREATE VIEW v AS {select};", schema_sql=SCHEMA, ignore_limitations=True)
                self.assertEqual(caught.exception.diagnostic.code, "SQLITE_UNGROUPED_COLUMN_REFUSED")
                self.assertEqual(len(caught.exception.diagnostic.remedies), offered)


class GroupKeyReadabilityKnownDefect(unittest.TestCase):
    """Known defect (TODO.md, also on master, every engine): a GROUP BY key that is not projected but is read
    by an aggregate-mixed select item or by HAVING is not stored, so the reader view names a column the backing
    table lacks. PostgreSQL and MySQL refuse the CREATE VIEW; SQLite registers it and fails at the first read
    ("no such column: a"). Not a bare column (the key is determined), so the rule above does not apply."""

    @unittest.expectedFailure
    def test_group_key_read_only_by_a_mixed_expression_or_having_is_readable(self) -> None:
        for select in (
            "SELECT g, SUM(v) + a AS s FROM t GROUP BY g, a",
            "SELECT g, count(*) AS c FROM t GROUP BY g, a HAVING a > 1",
        ):
            conn = _connect()
            _install(conn, select)
            self.assertEqual(_rows(conn, "SELECT * FROM v"), _rows(conn, select), select)


class UngroupedColumnCliTests(unittest.TestCase):
    """The CLI is the product surface: the refusal, its remedy text, and the remedy applied through the CLI."""

    def test_cli_refuses_with_the_rewrite_and_applies_the_rewrite(self) -> None:
        select = "SELECT g, a + b AS s FROM t GROUP BY g"
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "db.sqlite")
            conn = sqlite3.connect(path)
            conn.executescript(SCHEMA)
            conn.executemany("INSERT INTO t VALUES (?,?,?,?,?)", ROWS_T)
            conn.commit()
            conn.close()
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                rc = cli_main(["--db", path, "--view", f"CREATE VIEW v AS {select};", "--apply"])
            self.assertEqual(rc, 2)
            text = err.getvalue()
            self.assertIn("ERROR: [SQLITE_UNGROUPED_COLUMN_REFUSED] view v:", text)
            self.assertIn("arbitrary row of the group", text)
            self.assertIn("rewrite a, b as MAX(a), MAX(b)", text)
            remedy = "SELECT g, MAX(a) + MAX(b) AS s FROM t GROUP BY g"
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc = cli_main(["--db", path, "--view", f"CREATE VIEW v AS {remedy};", "--apply"])
            self.assertEqual(rc, 0)
            conn = sqlite3.connect(path)
            MaterializedViewManager.configure_sqlite_connection(conn)
            self.assertEqual(_rows(conn, "SELECT * FROM v"), _rows(conn, remedy))
            for stmt in DML:
                conn.execute(stmt)
                conn.commit()
                self.assertEqual(_rows(conn, "SELECT * FROM v"), _rows(conn, remedy), stmt)
            conn.close()


def _grouped_select(draw: Any) -> str:
    """A grouped SELECT over t built from a small expression grammar (columns g, a, b, v; subqueries over u that
    read outer columns, FILTER, windows over the groups)."""
    col = st.sampled_from(["g", "a", "b", "v", "t.a", "t.id"])
    agg = st.sampled_from(["count(*)", "sum(v)", "max(a)", "min(b)", "count(a)", "total(v)"])
    leaf = st.one_of(col, agg, st.integers(0, 3).map(str))
    expr = st.recursive(
        leaf,
        lambda inner: st.one_of(
            st.tuples(inner, st.sampled_from(["+", "-", "*"]), inner).map(lambda p: f"({p[0]} {p[1]} {p[2]})"),
            inner.map(lambda e: f"abs({e})"),
            inner.map(lambda e: f"coalesce({e}, 0)"),
            st.tuples(inner, inner).map(lambda p: f"max({p[0]}, {p[1]})"),
            st.tuples(inner, inner).map(lambda p: f"CASE WHEN {p[0]} > 1 THEN {p[1]} ELSE 0 END"),
            inner.map(lambda e: f"(SELECT count(*) FROM u WHERE u.tid = {e})"),
            inner.map(lambda e: f"(SELECT max(u.w + {e}) FROM u)"),
            inner.map(lambda e: f"(SELECT max({e}) FROM u)"),
            st.tuples(inner, inner).map(lambda p: f"count({p[0]}) FILTER (WHERE {p[1]} > 1)"),
            st.tuples(inner, inner).map(lambda p: f"max({p[0]}) FILTER (WHERE {p[1]} > 1) OVER ()"),
            inner.map(lambda e: f"min({e}) OVER ()"),
            inner.map(lambda e: f"count(*) OVER (PARTITION BY {e})"),
        ),
        max_leaves=4,
    )
    items = draw(st.lists(expr, min_size=1, max_size=3))
    keys = draw(st.sampled_from(["g", "g, a", "a + b", "id", "g, id", "+id", "t.id", "g COLLATE NOCASE"]))
    having = draw(st.sampled_from(
        ["", " HAVING count(*) > 1", " HAVING a > 1", " HAVING max(a) > 1", " HAVING (SELECT max(w) FROM u WHERE u.tid = a) > 6"]
    ))
    select = ", ".join(f"{e} AS c{i}" for i, e in enumerate(items))
    return f"SELECT {select} FROM t GROUP BY {keys}{having}"


@st.composite
def grouped_selects(draw: Any) -> str:
    return _grouped_select(draw)


class AcceptedViewsAreIndependentOfThePlanTests(unittest.TestCase):
    """The rule from the oracle's side: a select the rule accepts has one live result however the plan reads
    the rows. The same rows are read without an index and with each of several indexes that change which row of
    a group SQLite visits last; an accepted select whose live result moved is a bare column the rule missed."""

    INDEXES = (
        None, "CREATE INDEX i1 ON t (g, a DESC)", "CREATE INDEX i2 ON t (a DESC)", "CREATE INDEX i3 ON t (g, b DESC, a)",
        "CREATE INDEX i4 ON t (g COLLATE NOCASE, v DESC)",
    )

    @staticmethod
    def _live(select: str, index: Optional[str]) -> List[Tuple[Any, ...]]:
        conn = sqlite3.connect(":memory:")
        conn.executescript(SCHEMA)
        conn.executemany(
            "INSERT INTO t VALUES (?,?,?,?,?)",
            [(1, "x", 1, 2, 3), (2, "x", 5, 1, 4), (3, "y", 2, 2, 1), (4, "x", 3, 9, 7), (5, "y", 8, 2, 2), (6, "X", 5, 5, 5)],
        )
        conn.executemany("INSERT INTO u VALUES (?,?,?)", [(1, 1, 5), (2, 1, 6), (3, 3, 7), (4, 5, 9)])
        if index:
            conn.execute(index)
        try:
            return _rows(conn, select)
        except sqlite3.Error:
            return [("error",)]

    @settings(max_examples=250, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow])
    @given(grouped_selects())
    def test_accepted_select_does_not_depend_on_the_indexes(self, select: str) -> None:
        if _offline(select):
            return
        results = {repr(self._live(select, index)) for index in self.INDEXES}
        self.assertEqual(len(results), 1, select)


if __name__ == "__main__":
    unittest.main()

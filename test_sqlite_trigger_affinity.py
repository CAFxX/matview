"""A comparison in a view is evaluated by SQLite on the columns it names, which gives each operand its affinity: ``g = 5``
on a TEXT column ``g`` holding '5' is true (5 is converted to the text '5'). The maintenance evaluates the same
comparison on the trigger row (``NEW.g``, ``OLD.g``), which has no affinity, and on stored columns, which have another
one than the aggregate they hold (``HAVING COUNT(*) > '1'`` is false: a count has none). A materialized view must
select the rows its view selects: the view is the oracle, row for row and type for type.

Every comparison operator, every position an expression can stand in, every column affinity and a spread of operands
(integers, text, reals, numeric-looking text, NULL) run through INSERT, UPDATE, DELETE, UPSERT, bulk statements and a
rolled-back transaction.
"""

from __future__ import annotations

import itertools
import random
import sqlite3
import unittest
import warnings
from typing import Any, Dict, List, Optional, Sequence, Tuple

import sqlglot
from sqlglot import TokenType
from matview import Dialect, MaterializedViewManager
from matview.engines import UnsupportedMaterializedViewError
from matview.sqlite_trigger_affinity import AffinityUnresolved, CarriedColumn, ExpressionTooLarge, exact_comparisons
from matview.sqlite_expression import parse_expression

SCHEMA = """
CREATE TABLE t (id INTEGER PRIMARY KEY, gi INTEGER, gt TEXT, gr REAL, gn NUMERIC, gb BLOB, gx, v INTEGER);
CREATE TABLE u (id INTEGER PRIMARY KEY, k, w TEXT, n NUMERIC);
"""
# Per column: what a row can hold (the stored values are what the column's affinity made of them): numbers, numeric
# text, text, NULL, a BLOB. Which of these a column converts on its own is the point.
VALUES: Dict[str, Tuple[Any, ...]] = {
    "gi": (5, "5", "05", 5.5, "a", None, 0, 16, -5, "-5", 9007199254740993),
    "gt": ("5", 5, "05", 5.0, "a", None, b"5", "16", "-5", "9007199254740993", "inf", "5a"),
    "gr": (5.0, 5, "5", "5.5", "a", None, -0.0),
    "gn": ("5", 5, "05", 5.5, "a", None, "1e1", "16", -5),
    "gb": (b"5", "5", 5, 5.5, "a", None, "05"),
    "gx": ("5", 5, "05", 5.5, "a", None, b"5", "5a"),
}
U_ROWS = [(5, "5", 5), ("5", 5, "5"), ("05", "a", "05"), (None, "5", None), ("a", None, "a"), (5.0, "05", 5.0), ("5a", "5a", "5a")]
COLUMNS = tuple(VALUES)
OPERANDS = ("5", "'5'", "5.0", "'a'", "NULL")
OPERATORS = ("=", "<>", "<", "<=", ">", ">=", "IS", "IS NOT")
ACCEPT = ["FLOAT_REASSOCIATION_ALLOWED"]


def rows(conn: sqlite3.Connection, relation: str) -> List[str]:
    """The rows of ``relation`` with their storage classes, in a canonical order."""
    return sorted(repr(row) for row in conn.execute(f"SELECT * FROM {relation}"))


class Case:
    """``select`` registered as ``mv`` next to the live view ``lv``, compared after each statement of ``script``."""

    def __init__(self, test: unittest.TestCase, select: str) -> None:
        self.test = test
        self.select = select
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.conn.executescript(SCHEMA)
        self.manager = MaterializedViewManager(self.conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.manager.register_view(view_sql=f"CREATE VIEW mv AS {select}")
        self.conn.execute(f"CREATE TEMP VIEW lv AS {select}")
        self.next_id = 1

    def check(self, stage: str) -> None:
        mv, lv = rows(self.conn, "mv"), rows(self.conn, "lv")
        self.test.assertEqual(mv, lv, f"{self.select}\n  after {stage}")

    def insert_t(self, column: str, value: Any) -> None:
        self.conn.execute(f"INSERT INTO t (id, {column}, v) VALUES (?, ?, 1)", (self.next_id, value))
        self.next_id += 1

    def run(self) -> None:
        self.check("registration")
        for column, pool in VALUES.items():
            for value in pool:
                self.insert_t(column, value)
        for i, (k, w, n) in enumerate(U_ROWS, 1):
            self.conn.execute("INSERT INTO u VALUES (?, ?, ?, ?)", (i, k, w, n))
        self.check("insert")
        for column, pool in VALUES.items():
            for i, value in enumerate(pool[:4]):
                self.conn.execute(f"UPDATE t SET {column} = ? WHERE id = ?", (value, 1 + (i + len(column)) % self.next_id))
        self.check("update t")
        for i, (k, w, n) in enumerate([("5", 5, "5"), (5, "a", 5), (None, None, None)], 1):
            self.conn.execute("UPDATE u SET k = ?, w = ?, n = ? WHERE id = ?", (k, w, n, i))
        self.check("update u")
        self.conn.execute("BEGIN")
        self.insert_t("gt", "5")
        self.conn.execute("DELETE FROM t WHERE id % 3 = 0")
        self.conn.execute("ROLLBACK")
        self.check("rollback")
        self.conn.execute("DELETE FROM t WHERE id % 2 = 0")
        self.conn.execute("DELETE FROM u WHERE id % 2 = 1")
        self.check("delete")
        for values in (("5", 5, "5", 5), (5, "5", 5, "5"), ("5a", 5, 5, 5), ("5.0", 5, "5", 5.0)):
            self.conn.execute(
                "INSERT INTO t (id, gt, gi, gn, gr, v) VALUES (1000, ?, ?, ?, ?, 1) "
                "ON CONFLICT (id) DO UPDATE SET gt = excluded.gt, gi = excluded.gi, gn = excluded.gn",
                values,
            )
            self.check("upsert")
        self.conn.executemany(
            "INSERT INTO t (gt, gi, gn, gr, v) VALUES (?, ?, ?, ?, 2)", [(str(i), str(i), i, i) for i in range(3, 9)]
        )
        self.conn.execute("UPDATE t SET gi = gi + 0, gt = gt || '' WHERE v = 2")
        self.check("bulk")
        self.conn.execute("DELETE FROM t WHERE v = 2")
        self.check("bulk delete")
        self.conn.close()


class ComparisonTests(unittest.TestCase):
    def run_all(self, selects: Sequence[str]) -> None:
        for select in selects:
            with self.subTest(select=select):
                try:
                    Case(self, select).run()
                except UnsupportedMaterializedViewError as exc:
                    self.fail(f"{select}: refused: {exc}")

    def test_every_operator_on_every_column_against_every_operand(self) -> None:
        self.run_all([
            f"SELECT id FROM t WHERE {column} {op} {operand}"
            for column in COLUMNS for op in OPERATORS for operand in OPERANDS
        ])

    def test_the_operand_on_the_left(self) -> None:
        self.run_all([f"SELECT id FROM t WHERE {operand} {op} {column}" for column in COLUMNS for op in ("=", "<", ">=") for operand in OPERANDS])

    def test_two_columns_of_different_affinities(self) -> None:
        self.run_all([
            f"SELECT id FROM t WHERE {a} {op} {b}"
            for a in COLUMNS for b in COLUMNS if a != b for op in ("=", "<")
        ])

    def test_in_between_and_case(self) -> None:
        selects = []
        for column in COLUMNS:
            selects += [
                f"SELECT id FROM t WHERE {column} IN (5, 'a')",
                f"SELECT id FROM t WHERE {column} NOT IN ('5', 5.0)",
                f"SELECT id FROM t WHERE {column} BETWEEN 1 AND '9'",
                f"SELECT id FROM t WHERE {column} NOT BETWEEN '1' AND 9",
                f"SELECT id, CASE {column} WHEN 5 THEN 'x' WHEN '5' THEN 'y' ELSE 'z' END AS c FROM t",
                f"SELECT id, CASE WHEN {column} = 5 THEN 1 ELSE 0 END AS c FROM t",
                f"SELECT id FROM t WHERE NOT ({column} = '5') OR {column} IS NULL",
                f"SELECT id FROM t WHERE ({column}) = (5)",
                f"SELECT id FROM t WHERE {column} COLLATE NOCASE = 'A'",
                f"SELECT id FROM t WHERE {column} COLLATE NOCASE = '5'",
                f"SELECT id FROM t WHERE 5 = {column} COLLATE BINARY",
                # a bound that equals the value (both bounds are inclusive), in either spelling
                f"SELECT id FROM t WHERE {column} BETWEEN 1 AND '5'",
                f"SELECT id FROM t WHERE {column} BETWEEN '5' AND 9",
                f"SELECT id FROM t WHERE {column} BETWEEN 5 AND '5'",
                f"SELECT id FROM t WHERE {column} = CAST('5' AS INTEGER)",
                f"SELECT id FROM t WHERE {column} = CAST(5 AS TEXT)",
                f"SELECT id FROM t WHERE {column} = +5",
                f"SELECT id FROM t WHERE {column} IN (gt, 5)",
                f"SELECT id FROM t WHERE {column} IN (gi, gr)",
                # no function keeps the affinity of its argument, likely() included (EngineFactTests)
                f"SELECT id FROM t WHERE likely({column}) = 5",
                f"SELECT id FROM t WHERE unlikely({column}) = '5'",
                f"SELECT id FROM t WHERE 5 = likelihood({column}, 0.5)",
                f"SELECT id FROM t WHERE coalesce({column}, 0) >= '5'",
                # literals the rewrite folds (an integer to its text, a text of an integer to the number) and those it must not
                f"SELECT id FROM t WHERE {column} = 0x10",
                f"SELECT id FROM t WHERE {column} = -5 OR {column} = '-5' OR {column} = '-0' OR {column} = -0",
                f"SELECT id FROM t WHERE {column} = '9007199254740993' OR {column} = 9007199254740993",
                f"SELECT id FROM t WHERE {column} = 'inf' OR {column} = 'nan' OR {column} = 'e' OR {column} = '5e0'",
            ]
        self.run_all(selects)

    def test_a_text_expression_of_the_row_against_a_number_of_the_same_row(self) -> None:
        # the text of another column ('5a', '5.0') is converted only when it is the number it spells
        self.run_all([
            f"SELECT id FROM t WHERE {number} {op} {text}"
            for number in ("gi", "gn", "gr") for op in ("=", "<")
            for text in ("CAST(gt AS TEXT)", "gt || ''", "+gt", "(gt)")
        ])

    def test_a_text_of_the_trigger_row_against_a_column_of_another_table(self) -> None:
        # text that starts like a number but is not one ('5a') must not be read as the number it starts with
        self.run_all([
            f"SELECT t.id, u.id AS uid FROM t JOIN u ON t.{column} {op} u.{other}"
            for column in COLUMNS for other in ("k", "w", "n") for op in ("=", "<")
        ])

    def test_every_position_of_an_expression(self) -> None:
        self.run_all([
            "SELECT id, gt = 5 AS c FROM t",
            "SELECT id, gi = '5' AS c, gn = 5 AS d FROM t",
            "SELECT gi = '5' AS k, COUNT(*) AS n FROM t GROUP BY gi = '5'",
            "SELECT gt, SUM(CASE WHEN gi = '5' THEN 1 ELSE 0 END) AS s FROM t GROUP BY gt",
            "SELECT gt, SUM(gi = '5') AS s FROM t GROUP BY gt",
            "SELECT gt, COUNT(*) FILTER (WHERE gi = '5') AS c FROM t GROUP BY gt",
            "SELECT gt, MAX(v) AS m FROM t WHERE gr = '5' GROUP BY gt",
            "SELECT COUNT(*) AS c FROM t WHERE gn = 5",
            "SELECT gt, SUM(v) AS s, COUNT(*) AS c FROM t WHERE gi = gt GROUP BY gt",
            "SELECT DISTINCT gi FROM t WHERE gi = '5'",
            "SELECT gi, MIN(gt) AS m FROM t WHERE gt >= 5 GROUP BY gi",
            "SELECT id FROM t WHERE gx = 5 OR gn = '5'",
            "SELECT id FROM t WHERE gt = 5 AND (gi = '5' OR gr = '5')",
        ])

    def test_having_compares_aggregates_without_an_affinity_and_keys_with_the_one_of_their_column(self) -> None:
        self.run_all([
            "SELECT gt, COUNT(*) AS n FROM t GROUP BY gt HAVING COUNT(*) > '1'",
            "SELECT gi, COUNT(*) AS n FROM t GROUP BY gi HAVING COUNT(*) > '1'",
            "SELECT gi, COUNT(*) AS n FROM t GROUP BY gi HAVING n > '1'",
            "SELECT gt, COUNT(*) AS n, SUM(v) AS s FROM t GROUP BY gt HAVING SUM(v) > '1' AND n < '3'",
            "SELECT gt, COUNT(*) AS n FROM t GROUP BY gt HAVING gt = 5",
            "SELECT gi, COUNT(*) AS n FROM t WHERE gt = 5 GROUP BY gi HAVING gi = '5'",
            "SELECT gn, COUNT(*) AS n FROM t GROUP BY gn HAVING gn = '5' OR COUNT(*) = 1",
            "SELECT gt, MAX(gi) AS m FROM t GROUP BY gt HAVING MAX(gi) = '5'",
            "SELECT gt, COUNT(*) AS n FROM t GROUP BY gt HAVING COUNT(*) IN ('1', 2)",
            "SELECT t.gt, COUNT(*) AS n FROM t JOIN u ON u.id = t.id GROUP BY t.gt HAVING EXISTS (SELECT 1 FROM u AS z WHERE z.w = t.gt)",
            "SELECT gt, COUNT(*) AS n FROM t GROUP BY gt HAVING COUNT(*) IN (SELECT w FROM u)",
            "SELECT t.gi, COUNT(*) AS n FROM t JOIN u ON u.id = t.id GROUP BY t.gi HAVING EXISTS (SELECT 1 FROM u AS z WHERE z.k = t.gi)",
            "SELECT gi, COUNT(*) AS n FROM t GROUP BY gi HAVING gi IN (SELECT k FROM u)",
            "WITH w AS (SELECT gt AS c, gi AS a FROM t UNION ALL SELECT gt, gi FROM t WHERE v > 1) "
            "SELECT c, COUNT(*) AS cnt, SUM(a) AS sa FROM w WHERE c IS NOT NULL GROUP BY c HAVING COUNT(*) >= 1",
            "WITH w AS (SELECT gt AS c, gi AS a FROM t) SELECT COUNT(*) AS cnt FROM w GROUP BY c HAVING c = 5",
            "SELECT COUNT(*) AS cnt FROM t GROUP BY gt HAVING gt = 5",
            "SELECT COUNT(*) AS cnt FROM t GROUP BY gi + 0 HAVING COUNT(*) > '1'",
        ])

    def test_joins(self) -> None:
        self.run_all([
            "SELECT t.id, u.w FROM t JOIN u ON u.k = t.gi WHERE t.gt = 5",
            "SELECT t.id, u.w FROM t JOIN u ON u.w = t.gi",
            "SELECT t.id, u.id AS uid FROM t JOIN u ON u.n = t.gt",
            "SELECT t.id, u.id AS uid FROM t JOIN u ON t.gx = u.k",
            "SELECT t.gt, COUNT(*) AS c FROM t JOIN u ON u.k = t.gt GROUP BY t.gt",
            "SELECT t.gt, SUM(t.v) AS s FROM t JOIN u ON u.n = t.gt WHERE u.w = 5 GROUP BY t.gt",
            "SELECT t.id, u.id AS uid FROM t JOIN u ON u.k = t.gn AND t.gb = u.w",
            "SELECT t.id, u.id AS uid FROM t JOIN u ON 5 = t.gt WHERE u.n = '5'",
        ])


    def test_other_shapes_of_view(self) -> None:
        self.run_all([
            "SELECT t.id, u.w FROM t LEFT JOIN u ON u.k = t.gi",
            "SELECT t.id, u.w FROM t LEFT JOIN u ON u.k = t.gt WHERE u.id IS NULL",
            *(
                []
                if sqlite3.sqlite_version_info < (3, 46, 0)
                # the derived table that presents the trigger row of u to a join (_trigger_row_derived_table) does not
                # give its columns the declared affinity on 3.37.2, 3.40.1 and 3.44.0 (3.45 not tested; 3.46.1 and
                # 3.54.1 do): on master too, the group of '05' is not refreshed by an insert into u; an open item
                else ["SELECT t.gt, COUNT(u.id) AS c FROM t LEFT JOIN u ON u.n = t.gt GROUP BY t.gt"]
            ),
            "SELECT t.id, u.id AS uid FROM t, u WHERE u.k = t.gt",
            "SELECT id FROM t WHERE gi = '5' UNION ALL SELECT id FROM u WHERE k = 5",
            "SELECT id FROM t WHERE gt = 5 UNION SELECT id FROM u WHERE w = 5",
            "SELECT id, ROW_NUMBER() OVER (PARTITION BY gi ORDER BY id) AS rn FROM t WHERE gt = 5",
            "SELECT gi, SUM(v) OVER (PARTITION BY gt) AS s FROM t WHERE gi = '5'",
            "SELECT id FROM t WHERE gt = 5 ORDER BY id LIMIT 3",
            "SELECT id, IIF(gt = 5, 1, 0) AS f FROM t",
            "SELECT id, gt = gi AS e FROM t",
            "SELECT gt, COUNT(DISTINCT gi) AS c FROM t WHERE gi = '5' GROUP BY gt",
            "SELECT gt, AVG(v) AS a FROM t WHERE gt = 5 GROUP BY gt",
            "SELECT gt, GROUP_CONCAT(gi) AS g FROM t WHERE gt = 5 GROUP BY gt",
            "SELECT id FROM t WHERE gi IN (SELECT k FROM u)",
            "SELECT id FROM t WHERE EXISTS (SELECT 1 FROM u WHERE u.k = t.gi)",
            "SELECT id FROM t WHERE gt = (SELECT MAX(k) FROM u)",
        ])

    def test_row_values_are_compared_element_by_element(self) -> None:
        self.run_all([
            *(
                f"SELECT id FROM t WHERE (gt, gi) {op} (5, '5')"
                for op in ("=", "<>", "<", "<=", ">", ">=", "IS", "IS NOT")
            ),
            "SELECT id FROM t WHERE (gi, gt, gn) = ('5', 5, '5')",
            "SELECT id FROM t WHERE (5, gt) < (gi, '5')",
            "SELECT id FROM t WHERE (gt, gi) IN ((5, '5'), ('a', 5))",
            "SELECT id FROM t WHERE (gt, gi) NOT IN ((5, '5'), ('a', 5))",
            "SELECT id, (gt, gn) = (gi, 5) AS c FROM t",
            "SELECT gt, COUNT(*) AS n FROM t WHERE (gi, gn) >= (5, '5') GROUP BY gt",
            "SELECT t.id, u.id AS uid FROM t JOIN u ON (t.gt, t.gi) = (u.k, u.w)",
            "SELECT t.id, u.id AS uid FROM t JOIN u ON (u.n, u.w) < (t.gi, t.gt)",
            "SELECT t.gt, COUNT(*) AS c FROM t JOIN u ON (t.gt, t.gn) = (u.w, u.n) GROUP BY t.gt",
        ])

    def test_a_between_is_rewritten_next_to_a_comparison_that_is_too(self) -> None:
        """A BETWEEN whose bounds are converted, in an expression where another comparison was converted before it."""
        self.run_all([
            "SELECT id FROM t WHERE gi BETWEEN '1' AND '9' AND gt = 5",
            "SELECT id FROM t WHERE gt = 5 AND gi BETWEEN '1' AND '9'",
            "SELECT id FROM t WHERE gt = 5 OR gi NOT BETWEEN '1' AND '9'",
            "SELECT id, gt = 5 AS a, gi BETWEEN '1' AND '9' AS b FROM t",
        ])

    def test_row_values_in_between_and_case_are_compared_element_by_element(self) -> None:
        self.run_all([
            "SELECT id FROM t WHERE (gt, gi) BETWEEN (5, 1) AND (5, 9)",
            "SELECT id FROM t WHERE (gt, gi) BETWEEN ('5', '1') AND ('5', '9')",
            "SELECT id FROM t WHERE (gt, gi) NOT BETWEEN (5, 1) AND (5, 9)",
            "SELECT id FROM t WHERE (5, 5) BETWEEN (gt, gi) AND (gt, gi)",
            "SELECT id, CASE (gt, gi) WHEN (5, 5) THEN 1 WHEN ('5', 5) THEN 2 ELSE 0 END AS c FROM t",
            "SELECT id, CASE (5, 5) WHEN (gt, gi) THEN 1 ELSE 0 END AS c FROM t",
        ])

    def test_a_condition_of_the_join_the_group_probe_reads_the_trigger_row_through(self) -> None:
        """The groups a change to ``u`` touches are found by joining the changed row (a derived table, which has no
        TEXT affinity) with the other tables by the ON conditions of the view: ``u.w = 5`` must still be true for a TEXT
        ``w`` holding '5' (reviewer, round 4: the group was not recomputed, live (5, 1), MV [])."""
        self.run_all([
            "SELECT t.gt AS k, COUNT(DISTINCT u.k) AS n FROM t JOIN u ON t.gi = u.k AND u.w = 5 GROUP BY t.gt",
            "SELECT t.gt AS k, COUNT(DISTINCT u.k) AS n FROM t JOIN u ON u.w = 5 AND t.gi = u.k GROUP BY t.gt",
            "SELECT t.gt AS k, COUNT(DISTINCT u.k) AS n FROM t LEFT JOIN u ON t.gi = u.k AND u.w = 5 GROUP BY t.gt",
            "SELECT t.gt AS k, COUNT(DISTINCT u.k) AS n FROM t JOIN u ON t.gi = u.k AND u.w = t.gx GROUP BY t.gt",
            "SELECT t.gx AS k, COUNT(DISTINCT u.w) AS n FROM t JOIN u ON t.gt = u.k AND t.gi = '5' GROUP BY t.gx",
            "SELECT t.gt AS k, COUNT(DISTINCT u.k) AS n FROM t JOIN u ON t.gi = u.k AND (t.gt, t.gn) = (u.w, u.n) GROUP BY t.gt",
            "SELECT t.gt AS k, t.gx AS j, COUNT(DISTINCT u.k) AS n FROM t JOIN u ON t.gi = u.k AND u.w = 5 GROUP BY t.gt, t.gx",
            "SELECT lower(t.gt) AS k, COUNT(DISTINCT u.k) AS n FROM t JOIN u ON t.gi = u.k AND u.w = 5 GROUP BY lower(t.gt)",
            "SELECT t.gx AS k, COUNT(DISTINCT u.w) AS n FROM t JOIN u ON t.gi = u.k AND t.gt = 5 GROUP BY t.gx",
            "SELECT a.gt AS k, COUNT(*) AS n FROM t AS a JOIN t AS b ON a.gi = b.gi AND b.gt = 5 GROUP BY a.gt",
            "SELECT a.gt AS k, COUNT(*) AS n FROM t AS a JOIN t AS b ON a.gi = b.gi AND b.gn = '5' GROUP BY a.gt",
            # a condition whose comparison cannot be rewritten (an explicit COLLATE inside an expression): the groups are
            # not scoped, all are recomputed, and the view is registered
            "SELECT t.gt AS k, COUNT(DISTINCT u.k) AS n FROM t JOIN u ON t.gi = u.k AND lower(t.gt COLLATE NOCASE) = u.w GROUP BY t.gt",
        ])

    def test_a_comparison_in_a_group_key_the_group_probe_evaluates_on_the_trigger_row(self) -> None:
        """The group key is evaluated on the derived table of the trigger row too, to find the group the changed row
        is in: ``t.gt = 5`` there must be true for a TEXT ``gt`` holding '5' (found by the generated differential,
        round 4: the group of the new row was not recomputed; on master too)."""
        self.run_all([
            "SELECT CASE WHEN t.gt = 5 THEN u.k ELSE t.id END AS k, COUNT(*) AS n FROM t LEFT JOIN u ON t.id = u.k"
            " GROUP BY CASE WHEN t.gt = 5 THEN u.k ELSE t.id END",
            "SELECT CASE WHEN t.gt IN (5) THEN u.k ELSE t.id END AS k, COUNT(*) AS n FROM t LEFT JOIN u ON t.id = u.k"
            " GROUP BY CASE WHEN t.gt IN (5) THEN u.k ELSE t.id END",
            "SELECT CASE WHEN u.w = 5 THEN t.id ELSE u.id END AS k, COUNT(*) AS n FROM t JOIN u ON t.gi = u.k"
            " GROUP BY CASE WHEN u.w = 5 THEN t.id ELSE u.id END",
            "SELECT (t.gt = 5) AS k, COUNT(DISTINCT u.k) AS n FROM t JOIN u ON t.gi = u.k GROUP BY (t.gt = 5)",
            # a key of two columns is found by the probe, not compared with the row directly
            "SELECT CASE WHEN t.gt = 5 THEN u.k ELSE t.id END AS k, u.w AS j, COUNT(*) AS n FROM t LEFT JOIN u ON t.id = u.k"
            " GROUP BY CASE WHEN t.gt = 5 THEN u.k ELSE t.id END, u.w",
        ])

    def test_a_row_value_compared_with_a_subquery_stays_equal_to_the_live_view(self) -> None:
        self.run_all([
            "SELECT id FROM t WHERE (gt, gi) = (SELECT w, k FROM u LIMIT 1)",
            "SELECT id FROM t WHERE (gt, gi) IN (SELECT w, k FROM u)",
        ])


COLLATION_SCHEMA = """
CREATE TABLE t (id INTEGER PRIMARY KEY, nc TEXT COLLATE NOCASE, rt TEXT COLLATE RTRIM, bn TEXT, i INTEGER, v INTEGER);
CREATE TABLE u (id INTEGER PRIMARY KEY, nc TEXT COLLATE NOCASE, bn TEXT, i INTEGER, k INTEGER);
"""
# Two spellings of one word, a trailing blank, a number written as text and a NULL: the values on which BINARY, NOCASE
# and RTRIM disagree, and on which an INTEGER column converts or not.
COLLATION_ROWS = [
    ("abc", "a", "ABC", "ABC", 1),
    ("ABC", "A", "abc", 5, 1),
    ("Abc ", "a ", "abc ", "ABC", 2),
    ("5", "a  ", "5", 5, 2),
    (None, None, None, None, 3),
]
COLLATION_OPERANDS = (
    "nc", "rt", "bn", "i", "'ABC'", "'abc '", "nc COLLATE BINARY", "bn COLLATE NOCASE", "i COLLATE NOCASE", "(rt)", "+nc",
)


class CollationCase(Case):
    """Like ``Case``, over columns of three collations: the rewrite of a comparison must keep the collation the engine
    chose for the original (explicit COLLATE, then the left operand's column, then the right's)."""

    def __init__(self, test: unittest.TestCase, select: str) -> None:
        self.test = test
        self.select = select
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.conn.executescript(COLLATION_SCHEMA)
        self.manager = MaterializedViewManager(self.conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.manager.register_view(view_sql=f"CREATE VIEW mv AS {select}")
        self.conn.execute(f"CREATE TEMP VIEW lv AS {select}")

    def run(self) -> None:
        conn = self.conn
        self.check("registration")
        for n, (nc, rt, bn, i, v) in enumerate(COLLATION_ROWS, 1):
            conn.execute("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?)", (n, nc, rt, bn, i, v))
            self.check(f"insert t {n}")
        for n, (nc, _, bn, i, k) in enumerate(COLLATION_ROWS, 1):
            conn.execute("INSERT INTO u VALUES (?, ?, ?, ?, ?)", (n, nc, bn, i, k))
            self.check(f"insert u {n}")
        for n in range(1, 6):
            nc, rt, bn, i, v = COLLATION_ROWS[(n * 2) % 5]
            conn.execute("UPDATE t SET nc = ?, rt = ?, bn = ?, i = ? WHERE id = ?", (nc, rt, bn, i, n))
            self.check(f"update t {n}")
            conn.execute("UPDATE u SET nc = ?, bn = ?, i = ? WHERE id = ?", (nc, bn, i, n))
            self.check(f"update u {n}")
        conn.execute("DELETE FROM u WHERE id % 2 = 1")
        self.check("delete u")
        conn.execute("DELETE FROM t WHERE id % 2 = 0")
        self.check("delete t")
        conn.close()


class CollationTests(unittest.TestCase):
    def run_all(self, selects: Sequence[str]) -> None:
        for select in selects:
            with self.subTest(select=select):
                CollationCase(self, select).run()

    def test_a_comparison_of_every_pair_of_operands(self) -> None:
        self.run_all([
            f"SELECT id FROM t WHERE {a} {op} {b}"
            for a in COLLATION_OPERANDS for b in COLLATION_OPERANDS for op in ("=", "<", "IS NOT")
            if (a, b) != ("'ABC'", "'abc '")
        ])

    def test_the_collation_of_a_column_is_seen_through_a_unary_plus_and_a_cast(self) -> None:
        """SQLite takes the collation of the column an operand is behind a unary plus, a CAST and parentheses, on
        either side of the comparison."""
        self.run_all([
            f"SELECT id FROM t WHERE {a} {op} {b}"
            for a, b in (
                ("+nc", "i"), ("i", "+nc"), ("CAST(nc AS TEXT)", "i"), ("i", "CAST(nc AS TEXT)"),
                ("CAST(+(nc) AS TEXT)", "i"), ("rt", "+i"), ("+rt", "i"),
            )
            for op in ("=", "<", "IS NOT")
        ])

    def test_a_boolean_element_of_a_row_value_is_the_number_it_stands_for(self) -> None:
        """TRUE and FALSE are the numbers 1 and 0: rewritten element by element, ``d IS NOT TRUE`` would be the boolean
        test (false for every non-zero d) instead of the ``d IS NOT 1`` that the row value compares (found by the
        generated views, round 4: it needs an INTEGER column of a collation other than BINARY, which is rewritten
        whatever its operand)."""
        for op in ("IS", "IS NOT"):
            for value in ("TRUE", "FALSE", "(TRUE)"):
                select = f"SELECT id FROM t WHERE (c, d) {op} (c, {value})"
                with self.subTest(select=select):
                    conn = sqlite3.connect(":memory:", isolation_level=None)
                    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, c REAL, d INTEGER COLLATE NOCASE)")
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT).register_view(
                            view_sql=f"CREATE VIEW mv AS {select}"
                        )
                    conn.execute(f"CREATE TEMP VIEW lv AS {select}")
                    for n, d in enumerate((5, 1, 0, None, "a", "5"), 1):
                        conn.execute("INSERT INTO t VALUES (?, 1.5, ?)", (n, d))
                        self.assertEqual(rows(conn, "mv"), rows(conn, "lv"), f"{select} after the insert of {d!r}")
                    conn.execute("UPDATE t SET d = 1 - d WHERE id IN (1, 2, 3)")
                    self.assertEqual(rows(conn, "mv"), rows(conn, "lv"), f"{select} after the update")
                    conn.close()

    def test_every_position_of_a_comparison(self) -> None:
        self.run_all([
            "SELECT id, nc = i AS c FROM t",
            "SELECT id, i = nc AS c FROM t",
            "SELECT v, SUM(nc = i) AS s FROM t GROUP BY v",
            "SELECT v, SUM(CASE WHEN rt = i THEN 1 ELSE 0 END) AS s FROM t GROUP BY v",
            "SELECT id, CASE nc WHEN i THEN 'y' WHEN 'ABC' THEN 'n' ELSE 'z' END AS c FROM t",
            "SELECT id FROM t WHERE nc IS i",
            "SELECT id FROM t WHERE nc BETWEEN i AND 'zzz'",
            "SELECT id FROM t WHERE nc NOT BETWEEN 'a' AND i",
            "SELECT id FROM t WHERE nc IN (i, 'abc')",
            "SELECT id FROM t WHERE rt IN (i, 'a')",
            "SELECT id FROM t WHERE bn COLLATE NOCASE IN (i, 'ABC')",
            "SELECT id FROM t WHERE bn IN (i, 'ABC')",
            "SELECT id FROM t WHERE nc = i AND rt = i OR bn = i",
        ])

    def test_joins_and_aggregates_over_two_tables(self) -> None:
        self.run_all([
            "SELECT t.v, COUNT(*) AS n FROM t JOIN u ON t.nc = u.i GROUP BY t.v",
            "SELECT t.v, COUNT(*) AS n FROM t JOIN u ON u.i = t.nc GROUP BY t.v",
            "SELECT t.id, u.id AS uid FROM t JOIN u ON t.bn = u.nc",
            "SELECT t.id, u.id AS uid FROM t JOIN u ON u.nc = t.bn",
            "SELECT t.id, u.id AS uid FROM t JOIN u ON t.rt = u.nc AND t.i = u.bn",
            "SELECT t.v, COUNT(*) AS n FROM t JOIN u ON t.nc = u.i WHERE u.nc = t.i GROUP BY t.v",
            "SELECT t.v, COUNT(u.id) AS n FROM t LEFT JOIN u ON t.nc = u.i GROUP BY t.v",
        ])

    def test_a_stored_group_key_of_another_collation_in_having(self) -> None:
        self.run_all([
            "SELECT bn, COUNT(*) AS n FROM t GROUP BY bn HAVING bn = 'ABC' COLLATE NOCASE",
            "SELECT bn, MAX(nc) AS m FROM t GROUP BY bn HAVING bn = MAX(nc)",
            "SELECT bn, MAX(nc) AS m FROM t GROUP BY bn HAVING MAX(nc) = bn",
            "SELECT bn, MAX(rt) AS m FROM t GROUP BY bn HAVING bn = m",
            "SELECT i, MAX(nc) AS m FROM t GROUP BY i HAVING i = m",
            "SELECT i, MAX(nc) AS m FROM t GROUP BY i HAVING m = i",
            "SELECT bn, COUNT(*) AS n FROM t GROUP BY bn HAVING COUNT(*) = bn",
            # group keys the view does not output, compared in HAVING by the collation of their column
            "SELECT COUNT(*) AS n FROM t GROUP BY nc, i HAVING nc = i",
            "SELECT COUNT(*) AS n FROM t GROUP BY rt, i HAVING rt = i",
            "SELECT COUNT(*) AS n FROM t GROUP BY nc, bn HAVING nc = bn",
        ])


LEAK_SCHEMA = """
CREATE TABLE t (id INTEGER PRIMARY KEY, nc TEXT COLLATE NOCASE, rt TEXT COLLATE RTRIM, i INTEGER, g TEXT, k INTEGER);
"""
# nc, rt, i, g, k: the two spellings of a word under NOCASE, a trailing blank under RTRIM, a number that is an integer
# in one row and text in another, and NULLs. Where g is compared by the enclosing expression, 'abc' and 'ABC' differ
# under BINARY and not under NOCASE.
LEAK_ROWS = [
    ("a", "a ", "a", "abc", 1),
    ("a", "A", "A", "ABC", 0),
    ("A", "a", "a", "abc", None),
    ("5", "5 ", 5, "ABC", 1),
    ("abc", "abc", "ABC", "Abc  ", 0),
    (None, None, None, None, None),
]
# Comparisons that are rewritten (the trigger row has not the affinity of the column) and whose collation the engine
# chose by the rules of the original: it is NOCASE or RTRIM for the comparison, and the comparison is a value that has
# no collation for the expression around it.
LEAK_COMPARISONS = (
    "nc = i", "i = nc", "rt = i", "nc <> i", "nc < i", "nc IS i", "nc BETWEEN i AND i", "nc IN (i)", "nc = i + 0",
    "i + 0 = rt", "CASE nc WHEN i THEN 1 ELSE 0 END", "(nc = i)", "NOT nc = i",
)
# Positions where the collation of an operand shows: grouping keys, DISTINCT, comparisons, IN, NULLIF.
LEAK_POSITIONS = (
    "SELECT CASE WHEN {c} THEN g ELSE 'x' END AS c, COUNT(*) AS n FROM t GROUP BY 1",
    "SELECT id FROM t WHERE iif({c}, g, 'x') = 'ABC'",
    "SELECT DISTINCT iif({c}, g, 'x') AS c FROM t",
    "SELECT id, NULLIF(iif({c}, g, 'x'), 'ABC') AS c FROM t",
    "SELECT id FROM t WHERE iif({c}, 1, 0) = k",
    "SELECT id FROM t WHERE ({c}) = (g = 'ABC')",
    "SELECT id FROM t WHERE iif({c}, g, 'x') IN ('ABC', 'Abc')",
    "SELECT g, COUNT(*) AS n FROM t WHERE iif({c}, g, 'x') = 'abc' GROUP BY g",
)


class LeakCase(Case):
    """Like ``Case``, over ``LEAK_SCHEMA``."""

    def __init__(self, test: unittest.TestCase, select: str) -> None:
        self.test = test
        self.select = select
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.conn.executescript(LEAK_SCHEMA)
        self.manager = MaterializedViewManager(self.conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.manager.register_view(view_sql=f"CREATE VIEW mv AS {select}")
        self.conn.execute(f"CREATE TEMP VIEW lv AS {select}")

    def run(self) -> None:
        conn = self.conn
        self.check("registration")
        for n, row in enumerate(LEAK_ROWS, 1):
            conn.execute("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?)", (n, *row))
            self.check(f"insert {n}")
        for n in range(1, 7):
            conn.execute("UPDATE t SET nc = ?, rt = ?, i = ?, g = ?, k = ? WHERE id = ?", (*LEAK_ROWS[(n * 4) % 6], n))
            self.check(f"update {n}")
        conn.execute("DELETE FROM t WHERE id % 2 = 0")
        self.check("delete")
        conn.close()


class CollationLeakTests(unittest.TestCase):
    """A comparison is a number: the collation its operands were compared by is not the collation of the expression it
    stands in. A rewrite that names a collation with COLLATE would hand it to that expression
    (``sqlite3ExprCollSeq`` takes the collation of the first COLLATE in an operand, a function argument or a CASE branch,
    however deep)."""

    def test_the_collation_of_a_rewritten_comparison_stays_in_the_comparison(self) -> None:
        for position in LEAK_POSITIONS:
            for comparison in LEAK_COMPARISONS:
                select = position.format(c=comparison)
                with self.subTest(select=select):
                    LeakCase(self, select).run()

    def test_the_original_view_does_see_a_collation_that_the_user_wrote(self) -> None:
        """The oracle's own behaviour, so that this test class cannot pass because nothing leaks anywhere: an explicit
        COLLATE does reach the enclosing expression in the original, and the rewrite keeps exactly that."""
        for select in (
            "SELECT id FROM t WHERE iif(nc COLLATE NOCASE = i, g, 'x') = 'ABC'",
            "SELECT id FROM t WHERE iif(g = nc COLLATE NOCASE, g, 'x') = 'ABC'",
            "SELECT id FROM t WHERE iif(nc = i COLLATE RTRIM, g, 'x') = 'ABC'",
            "SELECT id FROM t WHERE iif(i COLLATE RTRIM = nc COLLATE NOCASE, g, 'x') = 'ABC'",
            "SELECT id FROM t WHERE iif(i COLLATE NOCASE = nc COLLATE RTRIM, g, 'x') = 'abc'",
            "SELECT id FROM t WHERE iif(nc COLLATE RTRIM = i COLLATE NOCASE, g, 'x') = 'ABC'",
        ):
            with self.subTest(select=select):
                LeakCase(self, select).run()


def nested(depth: int) -> str:
    """``depth`` comparisons, each an operand of the next one: ``iif((iif(nc = i, g, nc)) = i, g, nc)``."""
    expression = "nc"
    for _ in range(depth):
        expression = f"iif(({expression}) = i, g, nc)"
    return expression


class RewriteSizeTests(unittest.TestCase):
    """The conversion of an operand repeats it, so a comparison that is an operand of another one is repeated too: the
    text grew five-fold per level (six levels: 1 MB of trigger text for 190 bytes of view, master 2.8 kB). The growth of
    an expression by the rewrite has an upper bound, and what would exceed it is refused with a remedy."""

    @staticmethod
    def carried(column: Any) -> Optional[CarriedColumn]:
        if column.table != "NEW":
            return None
        return CarriedColumn("INTEGER" if column.name == "i" else "TEXT", "NONE", "NOCASE" if column.name == "nc" else "BINARY")

    def test_the_text_a_rewrite_makes_is_bounded_and_what_would_exceed_it_is_refused(self) -> None:
        sizes = []
        for depth in range(1, 7):
            written = nested(depth).replace("nc", "NEW.nc").replace(" i", " NEW.i").replace("g,", "NEW.g,")
            try:
                sizes.append(len(exact_comparisons(written, self.carried)))
            except AffinityUnresolved as exc:
                self.assertIsInstance(exc, ExpressionTooLarge)
                break
        self.assertGreaterEqual(len(sizes), 3, "three nested comparisons are within the bound")
        self.assertLess(len(sizes), 6, "four nested comparisons are not")
        self.assertLess(max(sizes), 20_000)

    # (comparison, the operand it repeats, a column to start from, how to make the operand larger): each place where the rewrite
    # copies an operand has the bound (one test per place, because the bound is checked at each).
    REPEATED = {
        "text conversion": ("NEW.g = ({x})", "({x})", "NEW.i", "+ 1"),
        "numeric conversion": ("NEW.i = ({x})", "({x})", "NEW.g", "|| 'a'"),
        "BETWEEN": ("({x}) BETWEEN NEW.i AND 9", "({x})", "NEW.g", "|| 'a'"),
        "CASE": ("CASE ({x}) WHEN NEW.i THEN 1 END", "({x})", "NEW.g", "|| 'a'"),
        "row IN": ("(({x}), NEW.i) IN ((1, 2))", "(({x}), NEW.i)", "NEW.g", "|| 'a'"),
        # no conversion is needed: only the copying of the pairs is bounded (the conversions of the others have their own bound)
        "row comparison": ("(({x}), 1) < (5, 2)", "({x})", "NEW.g", "|| 'a'"),
    }

    def test_an_operand_the_rewrite_repeats_may_have_the_bound_nodes_and_not_one_more_in_every_place_it_is_repeated(self) -> None:
        def nodes(sql: str) -> int:
            return sum(1 for _ in parse_expression(sql).walk())

        for place, (comparison, repeated, start, grow) in self.REPEATED.items():
            for size, outcome in ((400, "accepted"), (401, "refused")):
                # each growth adds an operator and an operand; a parenthesis adds the odd node
                step = nodes(repeated.format(x=f"{start} {grow}")) - nodes(repeated.format(x=start))
                steps, odd = divmod(size - nodes(repeated.format(x=start)), step)
                operand = start + f" {grow}" * steps
                operand = "(" * odd + operand + ")" * odd
                self.assertEqual(nodes(repeated.format(x=operand)), size, place)
                with self.subTest(place=place, size=size):
                    try:
                        exact_comparisons(comparison.format(x=operand), self.carried)
                    except ExpressionTooLarge:
                        self.assertEqual(outcome, "refused")
                    else:
                        self.assertEqual(outcome, "accepted")

    def test_many_comparisons_side_by_side_are_not_nested_ones(self) -> None:
        wide = " AND ".join(f"NEW.g = {n}" for n in range(300))
        branches = " ".join(f"WHEN {n} THEN {n}" for n in range(300))
        for written in (wide, f"CASE NEW.g {branches} END", f"NEW.g IN ({', '.join(map(str, range(300)))})"):
            with self.subTest(written=written[:40]):
                try:
                    rewritten = exact_comparisons(written, self.carried)
                except AffinityUnresolved as exc:
                    self.fail(f"refused: {exc!r}")
                self.assertIn("'299'", rewritten)  # the last number is the text the column holds

    def test_a_view_with_nested_comparisons_registers_up_to_the_bound_and_is_refused_with_a_remedy_beyond(self) -> None:
        for depth in (1, 2, 3):
            select = f"SELECT id FROM t WHERE {nested(depth)} = 'abc'"
            with self.subTest(select=select):
                LeakCase(self, select).run()
        select = f"SELECT id FROM t WHERE {nested(6)} = 'abc'"
        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.executescript(LEAK_SCHEMA)
        manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT)
        with self.assertRaises(UnsupportedMaterializedViewError) as raised:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                manager.register_view(view_sql=f"CREATE VIEW mv AS {select}")
        self.assertIn("Remedy", str(raised.exception))
        self.assertIn("generated column of the table", str(raised.exception))
        self.assertNotIn("subquery column", str(raised.exception))
        self.assertEqual(conn.execute("SELECT count(*) FROM sqlite_master WHERE type = 'trigger'").fetchone()[0], 0)

    def test_the_remedy_of_a_refused_nested_comparison_registers_and_is_exact(self) -> None:
        """The inner expression in a generated column of the table: the view compares a column."""
        inner = nested(4)
        schema = LEAK_SCHEMA.replace("k INTEGER)", f"k INTEGER, e TEXT GENERATED ALWAYS AS ({inner}) VIRTUAL)")
        select = "SELECT id FROM t WHERE e = 'abc'"
        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.executescript(schema)
        manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            manager.register_view(view_sql=f"CREATE VIEW mv AS {select}")
        conn.execute(f"CREATE TEMP VIEW lv AS {select}")
        for row in LEAK_ROWS:
            conn.execute("INSERT INTO t (nc, rt, i, g, k) VALUES (?, ?, ?, ?, ?)", row)
            self.assertEqual(rows(conn, "mv"), rows(conn, "lv"))
        conn.close()


class InnerJoinAffinityTests(unittest.TestCase):
    """The trigger row of an inner join is compared as the column it stands for (STRICT ``INTEGER`` against ``ANY`` holding
    the text '1'): formerly the delta inlined it without an affinity and the view held no row (TODO.md, closed here)."""

    def test_an_integer_row_joins_the_any_column_that_holds_its_text(self) -> None:
        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.executescript(
            "CREATE TABLE a(id INTEGER PRIMARY KEY, k INTEGER, x INTEGER) STRICT;"
            "CREATE TABLE b(id INTEGER PRIMARY KEY, k ANY, g TEXT) STRICT; INSERT INTO b VALUES (1, '1', 'x');"
        )
        select = "SELECT b.g, COUNT(a.x) AS n FROM a JOIN b ON a.k = b.k GROUP BY b.g"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT).register_view(
                view_sql=f"CREATE VIEW mv AS {select}"
            )
        conn.execute(f"CREATE TEMP VIEW lv AS {select}")
        for statement in ("INSERT INTO a VALUES (1, 1, 5)", "INSERT INTO a VALUES (2, 2, 6)", "UPDATE a SET k = 1 WHERE id = 2", "DELETE FROM a WHERE id = 1"):
            conn.execute(statement)
            self.assertEqual(rows(conn, "mv"), rows(conn, "lv"), statement)
        conn.close()


class WriteCostTests(unittest.TestCase):
    """The rewrite must not turn an index lookup of the maintenance into a scan: the VM steps of one write may not grow
    with the number of rows (a unary plus on an indexed column disables its index)."""

    JOIN_SCHEMA = (
        "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, i INTEGER, k INTEGER, lo INTEGER, hi INTEGER);"
        "CREATE TABLE u (id INTEGER PRIMARY KEY, k INTEGER, w TEXT);"
        "CREATE INDEX u_k ON u (k); CREATE INDEX t_k ON t (k);"
    )

    @staticmethod
    def steps(conn: sqlite3.Connection, statement: str) -> int:
        count = [0]

        def tick() -> int:
            count[0] += 1
            return 0

        conn.set_progress_handler(tick, 1)
        conn.execute(statement)
        conn.set_progress_handler(None, 0)
        return count[0]

    def measure(self, select: str, rows: int) -> Tuple[int, int]:
        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.executescript(self.JOIN_SCHEMA)
        conn.execute("BEGIN")
        conn.executemany("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?)", [(n, str(n % 7), n % 50, n, n, n + 3) for n in range(1, rows + 1)])
        conn.executemany("INSERT INTO u VALUES (?, ?, ?)", [(n, n, str(n)) for n in range(1, rows + 1)])
        conn.execute("COMMIT")
        conn.execute("ANALYZE")
        manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            manager.register_view(view_sql=f"CREATE VIEW mv AS {select}")
        into_t = self.steps(conn, f"INSERT INTO t VALUES ({rows + 1}, '5', 5, 3, 3, 6)")
        into_u = self.steps(conn, f"INSERT INTO u VALUES ({rows + 1}, 3, '5')")
        conn.close()
        return into_t, into_u

    def test_the_steps_of_a_write_do_not_grow_with_the_rows(self) -> None:
        for select in (
            "SELECT t.g, COUNT(*) AS n FROM t JOIN u ON u.k IN (t.lo, t.hi) GROUP BY t.g",
            "SELECT t.g, COUNT(*) AS n FROM t JOIN u ON u.k BETWEEN t.lo AND t.hi GROUP BY t.g",
            "SELECT t.g, COUNT(*) AS n FROM t JOIN u ON u.k IN (t.lo, 5) WHERE t.i BETWEEN 1 AND 49 GROUP BY t.g",
        ):
            with self.subTest(select=select):
                small, large = self.measure(select, 400), self.measure(select, 3200)
                # an indexed lookup of u costs the same at any size, a scan 8 times as much; t has no index on lo, hi:
                # the write into u scans t as on master, so only the write into t is bounded
                self.assertLess(large[0], small[0] * 1.5, f"insert into t: {small[0]} steps at 400 rows, {large[0]} at 3200")


class PointedTests(unittest.TestCase):
    """Each case is one state in which a missing conversion shows: the live view is the oracle."""

    def compare(self, schema: str, select: str, statements: Sequence[str]) -> None:
        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.executescript(schema)
        manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            manager.register_view(view_sql=f"CREATE VIEW mv AS {select}")
        conn.execute(f"CREATE TEMP VIEW lv AS {select}")
        for statement in statements:
            conn.execute(statement)
            self.assertEqual(rows(conn, "mv"), rows(conn, "lv"), f"{select}\n  after {statement}")
        conn.close()

    def test_a_column_that_keeps_its_affinity_is_read_without_it_when_the_original_applies_none(self) -> None:
        # BLOB column against TEXT column: no conversion in the view; the TEXT column would convert the trigger row's 5
        self.compare(
            "CREATE TABLE a (id INTEGER PRIMARY KEY, k INTEGER, gb BLOB); "
            "CREATE TABLE b (id INTEGER PRIMARY KEY, k INTEGER, w TEXT);",
            "SELECT a.k, COUNT(*) AS n FROM a JOIN b ON b.k = a.k AND a.gb = b.w GROUP BY a.k",
            ["INSERT INTO b VALUES (1, 1, '5')", "INSERT INTO a VALUES (1, 1, 5)", "INSERT INTO a VALUES (2, 1, '5')",
             "UPDATE a SET gb = 5 WHERE id = 2", "DELETE FROM a WHERE id = 1"],
        )
        # the same where the comparison does not decide the condition (under NOT it is not the TEXT probe of an index):
        # the column is read without its affinity, and a NULL stays NULL
        self.compare(
            "CREATE TABLE a (id INTEGER PRIMARY KEY, k INTEGER, gb BLOB); "
            "CREATE TABLE b (id INTEGER PRIMARY KEY, k INTEGER, w TEXT);",
            "SELECT a.k, COUNT(*) AS n FROM a JOIN b ON b.k = a.k AND NOT (a.gb <> b.w) GROUP BY a.k",
            ["INSERT INTO b VALUES (1, 1, '5')", "INSERT INTO b VALUES (2, 1, NULL)", "INSERT INTO a VALUES (1, 1, 5)",
             "INSERT INTO a VALUES (2, 1, '5')", "INSERT INTO a VALUES (3, 1, NULL)", "UPDATE a SET gb = 5 WHERE id = 2",
             "DELETE FROM a WHERE id = 1"],
        )

    def test_a_group_key_is_strict_when_its_own_table_is_not_when_another_has_the_same_definition(self) -> None:
        """A STRICT ``ANY`` column keeps the value as it was written, a non-strict one has no type to convert by: the stored
        key of a grouped view is compared by the affinity of its column, so it must be read from the table the column is
        of (the sixth review: a column of an equal definition in a STRICT table made a non-strict key strict, the HAVING
        found nothing; a STRICT key was taken as non-strict when its table was not the one found first)."""
        statements = ["INSERT INTO t VALUES (1, 5)", "INSERT INTO u VALUES (1, 5)", "INSERT INTO t VALUES (2, '5')",
                      "INSERT INTO u VALUES (2, '5')", "INSERT INTO t VALUES (3, 5.0)", "INSERT INTO u VALUES (3, 5.0)",
                      "UPDATE t SET a = 5.0 WHERE id = 2", "DELETE FROM u WHERE id = 1"]
        for t_strict, u_strict in ((False, True), (True, False), (True, True), (False, False)):
            schema = (
                f"CREATE TABLE t (id INTEGER PRIMARY KEY, a ANY){' STRICT' if t_strict else ''}; "
                f"CREATE TABLE u (id INTEGER PRIMARY KEY, a ANY){' STRICT' if u_strict else ''};"
            )
            for key in ("t.a", "u.a"):
                for having in ("= '5'", "= 5", "IS NOT NULL", "> '4'"):
                    with self.subTest(t_strict=t_strict, u_strict=u_strict, key=key, having=having):
                        self.compare(
                            schema,
                            f"SELECT COUNT(*) AS n FROM t JOIN u ON t.id = u.id GROUP BY {key} HAVING {key} {having}",
                            statements,
                        )

    def test_an_on_condition_the_probe_cannot_resolve_is_not_probed_as_written(self) -> None:
        """The condition of the ON of a LEFT JOIN is probed for the rows of the preserved table with the trigger row's
        values in place of ``u``'s columns. One the rewrite cannot make exact (a list of rows with a column among its values,
        compared by the affinities of the last row) must send the maintenance to the path that does not probe, not be probed
        as written, where the row of ``u`` that was just inserted does not match the row it is compared with (sixth review)."""
        self.compare(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, x); CREATE TABLE u (uid INTEGER PRIMARY KEY, w TEXT, k INTEGER);",
            "SELECT t.id, COUNT(u.uid) AS n FROM t LEFT JOIN u ON (t.x, 5) IN ((u.w, u.k), (u.k, 5)) GROUP BY t.id",
            ["INSERT INTO t VALUES (1, 7)", "INSERT INTO u VALUES (1, '7', 5)", "INSERT INTO u VALUES (2, 'a', 7)",
             "UPDATE t SET x = '7' WHERE id = 1", "DELETE FROM u WHERE uid = 1", "UPDATE u SET w = 'z', k = 7 WHERE uid = 2",
             "INSERT INTO t VALUES (2, 7)", "INSERT INTO u VALUES (3, 7, 5)"],
        )

    def test_a_stored_aggregate_is_compared_with_a_subquery_as_the_original_does(self) -> None:
        # COUNT(*) has no affinity: against the TEXT column w it is converted to text ('5' = '05' is false), where the
        # INTEGER column that stores it would convert w to a number (5 = 5). A join aggregate keeps such a HAVING in
        # its reader view.
        schema = (
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT); CREATE TABLE u (id INTEGER PRIMARY KEY); "
            "CREATE TABLE z (id INTEGER PRIMARY KEY, w TEXT);"
        )
        statements = ["INSERT INTO z VALUES (1, '05')"]
        for i in range(1, 6):
            statements += [f"INSERT INTO t VALUES ({i}, 'x')", f"INSERT INTO u VALUES ({i})"]
        statements += ["INSERT INTO z VALUES (2, 'x')", "DELETE FROM u WHERE id = 5"]
        for having in (
            "COUNT(*) IN (SELECT w FROM z)",
            "COUNT(*) = (SELECT MIN(w) FROM z)",
            "EXISTS (SELECT 1 FROM z WHERE z.w = t.g)",
            "EXISTS (SELECT 1 FROM z WHERE z.w = n)",
        ):
            with self.subTest(having=having):
                self.compare(
                    schema,
                    f"SELECT t.g, COUNT(*) AS n FROM t JOIN u ON u.id = t.id GROUP BY t.g HAVING {having}",
                    statements,
                )


class OperatorGroupingTests(unittest.TestCase):
    """SQLite groups operators written without parentheses by its own ranking (``a = x BETWEEN 0 AND 9`` is
    ``(a = x) BETWEEN 0 AND 9``), sqlglot by another: a view whose comparison the maintenance must edit and whose operators
    the two rank differently is refused with the remedy of writing the grouping; its parenthesized form is maintained."""

    DISAGREEING = (
        "gt = gx BETWEEN 0 AND 9", "gt = gx IN (0, 1)", "gt = gx LIKE 1", "gi <> gx NOT IN (0, 1)",
        "gt LIKE gx < 5", "gx BETWEEN 0 AND 9 >= gt",
    )

    def test_the_operators_sqlglot_ranks_otherwise_are_refused_with_the_remedy(self) -> None:
        for condition in self.DISAGREEING:
            with self.subTest(condition=condition):
                with self.assertRaises(UnsupportedMaterializedViewError) as raised:
                    Case(self, f"SELECT id FROM t WHERE {condition}")
                self.assertIn("parenthes", str(raised.exception))

    def run_all(self, selects: Sequence[str]) -> None:
        ComparisonTests.run_all(self, selects)  # type: ignore[arg-type]  # a method of no state but ``subTest``

    def test_the_parenthesized_grouping_of_the_engine_is_maintained(self) -> None:
        self.run_all([
            "SELECT id FROM t WHERE (gt = gx) BETWEEN 0 AND 9",
            "SELECT id FROM t WHERE (gt = gx) IN (0, 1)",
            "SELECT id FROM t WHERE (gt = gx) LIKE 1",
            "SELECT id FROM t WHERE (gi <> gx) NOT IN (0, 1)",
            "SELECT id FROM t WHERE (gt LIKE gx) < 5",
            "SELECT id FROM t WHERE (gx BETWEEN 0 AND 9) >= gt",
        ])

    def test_operators_that_sqlglot_ranks_as_the_engine_does_are_maintained(self) -> None:
        self.run_all([
            "SELECT id FROM t WHERE gt = 5 AND gi BETWEEN 1 AND 9 OR gx IN (5, '5')",
            "SELECT id FROM t WHERE gi + gx * 2 = 7 OR gt || gi = '55' OR gt < gx = 1",
            "SELECT id FROM t WHERE NOT gt = 5 AND gi <> gx",
            "SELECT id FROM t WHERE gt = gx COLLATE NOCASE OR gi < gx + 1",
        ])


class TruthTestViewTests(unittest.TestCase):
    """``col IS [NOT] [DISTINCT FROM] TRUE`` tests the truth of the column (a number other than 0, text converted first):
    the view and its materialization agree whatever affinity the column has (the expression-level evidence, on the engine,
    is ``test_sqlite_expression_fidelity.TruthTestTests``)."""

    def test_every_column_against_every_spelling_of_a_test_of_truth(self) -> None:
        selects = [
            f"SELECT id FROM t WHERE {column} {operator} {operand}"
            for column in COLUMNS
            for operator in ("IS NOT DISTINCT FROM", "IS DISTINCT FROM", "IS NOT")
            for operand in ("TRUE", "(FALSE)", "TRUE COLLATE NOCASE")
        ]
        selects += [f"SELECT id, {column} IS NOT TRUE COLLATE NOCASE AS b FROM t" for column in ("gt", "gi", "gx")]
        ComparisonTests.run_all(self, selects)  # type: ignore[arg-type]  # a method of no state but ``subTest``

    def test_in_empty_and_not_in_empty_on_the_right_are_the_keywords_the_parser_makes_of_them(self) -> None:
        """``x IN ()`` and ``x NOT IN ()`` are the constants 0 and 1 for the parser, and ``a IS (b IN ())`` a test of truth
        of ``a``; ``NOT (b IN ())`` and ``NOT b IN ()`` are an ordinary operand (reviewer, fifth review)."""
        selects = [
            f"SELECT id FROM t WHERE {column} {operator} {right}"
            for column in ("gt", "gi", "gx")
            for operator in ("IS", "IS NOT", "IS NOT DISTINCT FROM", "IS DISTINCT FROM")
            for right in ("(gi IN ())", "(gt NOT IN ())", "((gx IN ())) COLLATE NOCASE", "(NOT gi IN ())", "NOT (gt NOT IN ())", "NOT gt NOT IN ()")
        ]
        ComparisonTests.run_all(self, selects)  # type: ignore[arg-type]  # a method of no state but ``subTest``


class ReaderFilterCastTests(unittest.TestCase):
    """The reader view of a grouped view applies the HAVING to the store: its text is built from the filter, which must
    keep the type of a CAST as it was written (``CAST('1' AS STRING)`` has the NUMERIC affinity, sqlglot reads it as TEXT;
    ``DATE`` and ``JSON`` it reads as calls of functions): the fifth review's N3, with every type name that SQLite takes."""

    TYPES = (
        "STRING", "JSON", "DATE", "DATETIME", "TIMESTAMP", "TIME", "BYTEA", "BINARY", "VARBINARY(4)", "TEXT", "INTEGER", "INT", "REAL",
        "NUMERIC", "BLOB", "VARCHAR(5)", "DOUBLE PRECISION", "DECIMAL(10, 2)", "BOOLEAN", "FLOAT", "CLOB", "XML", "UUID",
    )

    def test_a_having_that_compares_with_a_cast_of_any_type_is_kept_as_written(self) -> None:
        ComparisonTests.run_all(self, [  # type: ignore[arg-type]  # a method of no state but ``subTest``
            f"SELECT gi, COUNT(*) AS c FROM t GROUP BY gi HAVING COUNT(*) {operator} CAST({value} AS {kind})"
            for kind in self.TYPES
            for operator, value in (("=", "'1'"), ("IS", "1"))
        ])


class JsonKeyViewTests(unittest.TestCase):
    """``j ->> 'a.b'`` reads the member named ``a.b`` (sixth review's NEW-1: the rewrite printed ``'$.a.b'``, a path, in the
    WHERE, the group key and the FILTER of a view, and the HAVING of its reader view): the key is kept as written in every
    position, for every shape of key and both arrows."""

    SCHEMA = "CREATE TABLE t (id INTEGER PRIMARY KEY, j TEXT, n INTEGER);"
    KEYS = ("'a'", "'a.b'", "'a[0]'", "'a:b'", "'a b'", "'0'", "'$.a'", "'$.a.b'", "'$[0]'", "'it''s'", "0")
    POSITIONS = (
        "SELECT id FROM t WHERE j {arrow} {key} = n",
        "SELECT id, j {arrow} {key} = n AS m FROM t",
        "SELECT j {arrow} {key} = n AS k, COUNT(*) AS c FROM t GROUP BY j {arrow} {key} = n",
        "SELECT n, COUNT(*) FILTER (WHERE j {arrow} {key} = n) AS c FROM t GROUP BY n",
        "SELECT j, COUNT(*) AS c FROM t GROUP BY j HAVING j {arrow} {key} = 5",
        "SELECT id, CASE WHEN j {arrow} {key} = n THEN 1 ELSE 0 END AS m FROM t",
    )
    DOCUMENTS = (
        '{"a.b": 5}', '{"a": {"b": 5}}', '{"a[0]": 5}', '{"a": [5]}', '{"a:b": 5}', '{"a b": 5}', '{"": 5}', '{"0": 5}',
        '{"$.a": 5}', '{"a": 5}', '[5]', '{"it\'s": 5}', '{"$": 5}',
    )

    def test_a_json_key_is_kept_as_written(self) -> None:
        checked = 0
        for position in self.POSITIONS:
            for arrow in ("->", "->>"):
                for key in self.KEYS:
                    select = position.format(arrow=arrow, key=key)
                    conn = sqlite3.connect(":memory:", isolation_level=None)
                    conn.executescript(self.SCHEMA)
                    manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT)
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        manager.register_view(view_sql=f"CREATE VIEW mv AS {select}")
                    conn.execute(f"CREATE TEMP VIEW lv AS {select}")
                    with self.subTest(select=select):
                        for number, document in enumerate(self.DOCUMENTS, 1):
                            conn.execute("INSERT INTO t VALUES (?, ?, 5)", (number, document))
                            self.assertEqual(rows(conn, "mv"), rows(conn, "lv"), f"after inserting {document}")
                        conn.execute("UPDATE t SET j = '{\"a.b\": 5, \"a\": {\"b\": 5}}' WHERE id % 2 = 0")
                        self.assertEqual(rows(conn, "mv"), rows(conn, "lv"), "after update")
                        conn.execute("DELETE FROM t WHERE id % 3 = 0")
                        self.assertEqual(rows(conn, "mv"), rows(conn, "lv"), "after delete")
                    conn.close()
                    checked += 1
        self.assertEqual(checked, len(self.POSITIONS) * 2 * len(self.KEYS))


class PassedOnOperandTests(unittest.TestCase):
    """An operand that is a COALESCE, IFNULL, IIF or CASE passes on the value of one of its results, without an affinity
    of its own: the engine converts it as the affinity of the other operand says, and the trigger row (which has none)
    does not. It needs the conversion spelled out only when the value can be one that the conversion changes (a number
    that is the text of a TEXT column, a text that is a number of a numeric column): the sixth review measured twice
    the writes of master for ``COALESCE(t.i, 0) = u.k`` of two INTEGER columns, which hold neither."""

    SCHEMA = (
        "CREATE TABLE t (id INTEGER PRIMARY KEY, i INTEGER, g TEXT, r REAL, n NUMERIC, b, nc TEXT COLLATE NOCASE);"
        "CREATE TABLE u (id INTEGER PRIMARY KEY, k INTEGER, w TEXT, rr REAL, nn NUMERIC, x, uc TEXT COLLATE NOCASE);"
    )
    OPERANDS = (
        "COALESCE(t.i, 0)", "COALESCE(t.g, 0)", "COALESCE(t.i, '5')", "COALESCE(t.b, 0)", "IFNULL(t.g, '0')",
        "COALESCE(t.i, t.r, t.n)", "COALESCE(t.i, t.g)", "COALESCE(COALESCE(t.i, 0), t.n)", "COALESCE(t.i, NULL)",
        "CASE WHEN t.i > 5 THEN t.g ELSE '0' END", "CASE WHEN t.i > 5 THEN t.i ELSE t.g END", "CASE WHEN t.i > 5 THEN t.i END",
        "CASE t.i WHEN 1 THEN t.n WHEN 2 THEN 7 ELSE t.r END", "IIF(t.i > 5, t.g, 5)", "IIF(t.i > 5, t.n, t.r)", "IIF(t.i > 5, t.g)",
        "COALESCE(t.nc, 'a')", "COALESCE(t.g, t.nc)",
    )
    KEYS = ("k", "w", "rr", "nn", "x", "uc")
    VALUES = ("NULL", "0", "5", "5.0", "'5'", "'5.0'", "' 5'", "'abc'", "'ABC'", "x'35'", "7", "'0'", "-1", "'1e1'")

    def statements(self) -> List[str]:
        out = []
        for n, value in enumerate(self.VALUES, 1):
            out.append(f"INSERT INTO t VALUES ({n}, {value}, {value}, {value}, {value}, {value}, {value})")
            out.append(f"INSERT INTO u VALUES ({n}, {value}, {value}, {value}, {value}, {value}, {value})")
        out += ["UPDATE t SET i = 6 WHERE id = 3", "UPDATE t SET g = '5' WHERE id = 6", "UPDATE u SET w = 5 WHERE id = 2",
                "UPDATE u SET k = '7' WHERE id = 4", "UPDATE t SET b = 5.0 WHERE id = 8", "DELETE FROM u WHERE id < 4", "DELETE FROM t WHERE id > 12"]
        return out

    def test_every_operand_that_passes_a_value_on_is_compared_as_the_original_does(self) -> None:
        registered = 0
        for operand in self.OPERANDS:
            for key in self.KEYS:
                select = f"SELECT t.id AS a, COUNT(*) AS c FROM t JOIN u ON {operand} = u.{key} GROUP BY t.id"
                with self.subTest(select=select):
                    try:
                        PointedTests.compare(self, self.SCHEMA, select, self.statements())  # type: ignore[arg-type]
                    except UnsupportedMaterializedViewError:
                        continue  # a refusal is a decision, not a wrong result
                    registered += 1
        self.assertGreater(registered, 70, "most of the shapes register")


class EmptyListTests(unittest.TestCase):
    """``x IS (y NOT IN ())``: SQLite 3.46 reads the empty list as the constant that it is (a test of truth, ``x IS TRUE``);
    3.54 does so only where ``y`` holds no function call and otherwise evaluates ``y`` and compares ``x`` with it (measured:
    ``5.0 IS (MIN(k) NOT IN ())`` is 1 on 3.46.1 and 0 on 3.54.1, ``5.0 IS (k NOT IN ())`` is 1 on both). The stored column
    of a HAVING stands for an aggregate (a function call) of the original: found by the sixth review's generator
    (seed 25152 of its ``inc`` mode, 3.54.1: the view had a row where the live view had none). A list whose operand is a call, or
    may be one, is refused on every version, with the test of truth as the remedy, and one that is not is kept."""

    SCHEMA = "CREATE TABLE t (id INTEGER PRIMARY KEY, i INTEGER, g TEXT); CREATE TABLE u (id INTEGER PRIMARY KEY, k INTEGER);"
    STATEMENTS = (
        "SELECT 1", "INSERT INTO t VALUES (1, 5, '5')", "INSERT INTO t VALUES (2, 0, 'a')", "INSERT INTO t VALUES (3, NULL, NULL)",
        "INSERT INTO u VALUES (1, 5)", "UPDATE t SET g = '0' WHERE id = 2", "INSERT INTO t VALUES (4, 1, '1')", "DELETE FROM t WHERE id = 1",
        "INSERT INTO u VALUES (2, 0)", "UPDATE u SET k = 1 WHERE id = 1", "DELETE FROM t",
    )
    REFUSED = (  # (view, the test of truth its remedy names)
        ("SELECT COUNT(*) AS n FROM t HAVING 5.0 IS (MIN(i) NOT IN ())", "5.0 IS TRUE"),
        ("SELECT COUNT(*) AS n FROM t HAVING 1 IS (MAX(i) IN ())", "1 IS FALSE"),
        ("SELECT g, COUNT(*) AS n FROM t GROUP BY g HAVING g IS (abs(g) NOT IN ())", "g IS TRUE"),
        ("SELECT g, MAX(i) AS s FROM t GROUP BY g HAVING MAX(i) IS NOT (COUNT(*) NOT IN ())", "s IS NOT TRUE"),
        ("SELECT g, MAX(i) AS s FROM t GROUP BY g HAVING MAX(i) IS NOT (COUNT(*) IN ())", "s IS NOT FALSE"),
        ("SELECT g, COUNT(*) AS n FROM t GROUP BY g HAVING g IS (g LIKE 'a' NOT IN ())", "g IS TRUE"),
        ("SELECT id, COUNT(*) OVER (PARTITION BY g IS (coalesce(i, 1) NOT IN ())) AS c FROM t", "g IS TRUE"),
    )
    KEPT = (
        "SELECT g, COUNT(*) AS n FROM t GROUP BY g HAVING g IS (g NOT IN ())",
        "SELECT g, COUNT(*) AS n FROM t GROUP BY g HAVING g IS NOT (g IN ())",
        "SELECT g, COUNT(*) AS n FROM t GROUP BY g HAVING g IS (g + 1 NOT IN ())",
        "SELECT g, COUNT(*) AS n FROM t GROUP BY g HAVING g IS (CAST(g AS TEXT) NOT IN ())",
        "SELECT g, COUNT(*) AS n FROM t GROUP BY g HAVING g IS (CASE WHEN g THEN 1 END IN ())",
        # a key of the view is evaluated by the engine as written, in the trigger as in the original
        "SELECT t.g IS (abs(t.i) NOT IN ()) AS k, COUNT(u.id) AS n FROM t LEFT JOIN u ON t.i = u.k GROUP BY t.g IS (abs(t.i) NOT IN ())",
        "SELECT g, COUNT(*) AS n FROM t GROUP BY g HAVING COUNT(*) IS (g || 'a' NOT IN ())",
        "SELECT t.g IS (t.i NOT IN ()) AS k, COUNT(u.id) AS n FROM t LEFT JOIN u ON t.i = u.k GROUP BY t.g IS (t.i NOT IN ())",
        "SELECT id, COUNT(*) OVER (PARTITION BY g IS (i NOT IN ())) AS c FROM t",
    )

    def test_a_list_whose_operand_may_hold_a_call_is_refused_with_the_test_of_truth_as_remedy(self) -> None:
        for select, test_of_truth in self.REFUSED:
            with self.subTest(select=select):
                conn = sqlite3.connect(":memory:", isolation_level=None)
                conn.executescript(self.SCHEMA)
                with self.assertRaises(UnsupportedMaterializedViewError) as raised:
                    MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT).register_view(
                        view_sql=f"CREATE VIEW mv AS {select}"
                    )
                self.assertEqual(str(raised.exception).split("Remedy: write the test of truth, ", 1)[1], test_of_truth + ".")

    def test_a_list_whose_operand_is_no_call_is_kept_and_exact(self) -> None:
        for select in self.KEPT:
            with self.subTest(select=select):
                try:
                    PointedTests.compare(self, self.SCHEMA, select, self.STATEMENTS)  # type: ignore[arg-type]
                except UnsupportedMaterializedViewError as refusal:
                    self.fail(f"refused: {refusal}")


class ReaderProjectionTests(unittest.TestCase):
    """The reader view of a grouped view projects the store's columns: an aggregate under a CAST of any type name registers
    and equals the live view (sixth review: ``CAST(MAX(a) AS DATE)`` and nine other type names were refused when the
    projection was read as ``sqlglot`` reads a type)."""

    def test_a_cast_of_an_aggregate_of_any_type_is_stored_and_read_as_written(self) -> None:
        ComparisonTests.run_all(self, [  # type: ignore[arg-type]  # a method of no state but ``subTest``
            f"SELECT gi, CAST({aggregate} AS {kind}) AS m, COUNT(*) AS c FROM t GROUP BY gi"
            for kind in ReaderFilterCastTests.TYPES
            for aggregate in ("MAX(gt)", "MIN(gi)", "COUNT(gx)")
        ])


class WrittenSqlViewTests(unittest.TestCase):
    """Every path that reads the text of a view and prints it back prints the expression the user wrote (sixth review: the
    group key of a view with a LEFT JOIN, a window's PARTITION BY and an ON condition printed ``CAST(a AS DATE)`` as
    ``DATE(a)`` and ``CAST(a AS STRING)`` as ``CAST(a AS TEXT)``; ``b IS (b NOT IN ())`` of a HAVING and of a LEFT JOIN key
    as ``b IS (NOT b IN ())``): the dialect of ``sqlglot`` that ``matview`` registers keeps them (``sqlite_dialect``)."""

    SCHEMA = "CREATE TABLE t (id INTEGER PRIMARY KEY, a TEXT, b INTEGER); CREATE TABLE u (id INTEGER PRIMARY KEY, k);"
    STATEMENTS = (
        "INSERT INTO t VALUES (1, '5', 5)", "INSERT INTO u VALUES (1, 5)", "INSERT INTO t VALUES (2, '5.0', 5)",
        "INSERT INTO u VALUES (2, '5.0')", "INSERT INTO t VALUES (3, 'x', NULL)", "INSERT INTO t VALUES (4, '2024-01-02', 7)",
        "UPDATE t SET a = '6' WHERE id = 1", "INSERT INTO u VALUES (3, '2024-01-02')", "DELETE FROM u WHERE id = 1",
        "UPDATE t SET b = 6 WHERE id = 2",
    )
    SHAPES = (
        "SELECT CAST(t.a AS {k}) AS k, COUNT(u.id) AS n FROM t LEFT JOIN u ON t.b = u.k GROUP BY CAST(t.a AS {k})",
        "SELECT t.id, COUNT(u.id) AS n FROM t LEFT JOIN u ON CAST(t.a AS {k}) = u.k GROUP BY t.id",
        "SELECT id, COUNT(*) OVER (PARTITION BY CAST(a AS {k})) AS c FROM t",
        "SELECT id, ROW_NUMBER() OVER (ORDER BY CAST(a AS {k}), id) AS c FROM t",
        "SELECT CAST(CAST(t.a AS INTEGER) AS {k}) AS k, COUNT(u.id) AS n FROM t LEFT JOIN u ON t.b = u.k GROUP BY CAST(CAST(t.a AS INTEGER) AS {k})",
        "SELECT id, COUNT(*) OVER (PARTITION BY CAST(CAST(a AS INTEGER) AS {k})) AS c FROM t",
    )
    QUOTED = ('"my type"', "VARCHAR ( 10 )", '"DATE"', '"group"')

    def compare(self, schema: str, select: str, statements: Sequence[str]) -> None:
        """A view that registers and equals the live view; a text that prints as another expression often does not run."""
        try:
            PointedTests.compare(self, schema, select, statements)  # type: ignore[arg-type]  # a method of no state
        except AssertionError:
            raise
        except Exception as exc:  # a failure to register or to run is a failure of the printed text, not of the test
            self.fail(f"{select}: {type(exc).__name__}: {exc}")

    def test_a_cast_of_any_type_is_printed_as_written_in_every_path(self) -> None:
        for kind in (*ReaderFilterCastTests.TYPES, *self.QUOTED):
            for shape in self.SHAPES:
                select = shape.format(k=kind)
                with self.subTest(select=select):
                    self.compare(self.SCHEMA, select, self.STATEMENTS)

    def test_an_empty_not_in_as_the_right_operand_of_is_is_printed_as_written_in_every_path(self) -> None:
        for select in (
            "SELECT t.a IS (t.b NOT IN ()) AS k, COUNT(u.id) AS n FROM t LEFT JOIN u ON t.b = u.k GROUP BY t.a IS (t.b NOT IN ())",
            "SELECT t.a IS (t.b IN ()) AS k, COUNT(u.id) AS n FROM t LEFT JOIN u ON t.b = u.k GROUP BY t.a IS (t.b IN ())",
            "SELECT a, COUNT(*) AS n FROM t GROUP BY a HAVING a IS (a NOT IN ())",
            "SELECT b, COUNT(*) AS n FROM t GROUP BY b HAVING b IS NOT (b NOT IN ())",
            "SELECT id, COUNT(*) OVER (PARTITION BY a IS (b NOT IN ())) AS c FROM t",
            "SELECT t.id, COUNT(u.id) AS n FROM t LEFT JOIN u ON t.a IS (t.b NOT IN ()) GROUP BY t.id",
        ):
            with self.subTest(select=select):
                self.compare(self.SCHEMA, select, self.STATEMENTS)

    def test_a_type_respelled_in_a_having_is_the_group_key_it_names(self) -> None:
        """SQLite reads a type name without regard to the case of its letters (``CAST(a AS text)`` is ``CAST(a AS TEXT)``),
        and the key the HAVING of a view names is matched to the group key by what it is, not by how it is spelled (seventh
        review: ``GROUP BY CAST(a AS TEXT) HAVING CAST(a AS text) > '1'`` was refused as 'no such column: a')."""
        for key, having in (
            ("TEXT", "text"), ("text", "TEXT"), ("Text", "tExT"), ("VARCHAR(10)", "varchar(10)"), ("VARCHAR ( 10 )", "varchar(10)"),
            ("INTEGER", "integer"), ("DATE", "date"), ('"my type"', '"MY TYPE"'),
        ):
            for shape in (
                "SELECT CAST(a AS {k}) AS g, COUNT(*) AS n FROM t GROUP BY CAST(a AS {k}) HAVING CAST(a AS {h}) > '1'",
                "SELECT CAST(a AS {k}) AS g, COUNT(*) AS n FROM t GROUP BY 1 HAVING CAST(a AS {h}) IS NOT NULL",
                "SELECT COUNT(*) AS n FROM t GROUP BY CAST(a AS {k}) HAVING CAST(a AS {h}) = '5'",
            ):
                select = shape.format(k=key, h=having)
                with self.subTest(select=select):
                    self.compare(self.SCHEMA, select, self.STATEMENTS)

    def test_a_json_key_is_printed_as_written_in_every_path(self) -> None:
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, j TEXT, n INTEGER); CREATE TABLE u (id INTEGER PRIMARY KEY, k);"
        documents = ('{"a.b": 5}', '{"a": {"b": 5}}', '{"a[0]": 5}', '{"a": [5]}', '{"a:b": 5}')
        statements = [f"INSERT INTO t VALUES ({n}, '{document}', 5)" for n, document in enumerate(documents, 1)]
        statements += ["INSERT INTO u VALUES (1, 5)", "UPDATE t SET n = 6 WHERE id = 1", "DELETE FROM t WHERE id = 2"]
        for key in ("'a.b'", "'a[0]'", "'a:b'", "'$.a.b'"):
            for select in (
                f"SELECT t.j ->> {key} AS k, COUNT(u.id) AS c FROM t LEFT JOIN u ON t.n = u.k GROUP BY t.j ->> {key}",
                f"SELECT id, COUNT(*) OVER (PARTITION BY j ->> {key}) AS c FROM t",
                f"SELECT t.id, COUNT(u.id) AS c FROM t LEFT JOIN u ON t.j ->> {key} = u.k GROUP BY t.id",
            ):
                with self.subTest(select=select):
                    self.compare(schema, select, statements)


class JsonOperandViewTests(unittest.TestCase):
    """``->`` and ``->>`` are binary operators of the tier of ``||`` (left to right, tighter than ``*``), whatever their
    operands are: a function, a CAST, a column, a signed number, ``||`` or an arithmetic operator next to them (seventh
    review's NEW-A: the dialect parsed them as the postfix operators of a column, so a key that was not a literal
    registered, failed on every write with 'no such column: t.j' or kept a stale group)."""

    SCHEMA = (
        "CREATE TABLE t (id INTEGER PRIMARY KEY, j TEXT, a TEXT, n INTEGER); CREATE TABLE u (id INTEGER PRIMARY KEY, n INTEGER);"
    )
    OPERANDS = (
        "t.j ->> lower(t.a)", "t.j -> lower(t.a)", "t.j ->> CAST(t.a AS TEXT)", "t.j -> t.a ->> 'b'", "t.j ->> +0 || t.n",
        "'[' || t.n || ']' ->> 0", "lower(t.j) ->> t.a", "CAST(t.j AS TEXT) ->> 0", "t.j ->> CASE WHEN t.n > 1 THEN 'a' ELSE 0 END",
        "t.j ->> t.a || t.n", "t.j -> 'a' -> 0 || '!'", "(t.j ->> 0) * 2", "t.j ->> 0 * 2", "t.j ->> 0 + 1", "t.n + t.j ->> 0",
        "t.j ->> t.n", "t.j -> t.a -> 0", "'[' || t.n || ']' -> 0 || t.a", "t.j ->> (t.a || 'b')", "t.j ->> t.a COLLATE NOCASE",
    )
    SHAPES = (
        "SELECT {e} AS k, COUNT(u.id) AS c FROM t LEFT JOIN u ON t.n = u.n GROUP BY {e}",
        "SELECT t.id, {e} AS k FROM t WHERE {e} IS NOT NULL",
        "SELECT {e} AS k, COUNT(*) AS c FROM t GROUP BY {e} HAVING {e} IS NOT NULL",
        "SELECT t.id, COUNT(*) OVER (PARTITION BY {e}) AS c FROM t",
    )
    STATEMENTS = (
        "INSERT INTO t VALUES (1, '{\"a\": 5}', 'A', 1)", "INSERT INTO t VALUES (2, '[7, 8]', 'a', 1)",
        "INSERT INTO u VALUES (1, 1)", "INSERT INTO t VALUES (3, '{\"a\": {\"b\": 5}}', 'a', 2)",
        "INSERT INTO t VALUES (4, '{\"A\": 1, \"a\": [3], \"ab\": 2}', 'q', 1)", "INSERT INTO t VALUES (5, NULL, 'a', NULL)",
        "INSERT INTO u VALUES (2, 2)", "INSERT INTO u VALUES (3, 1)", "UPDATE t SET a = 'b' WHERE id = 3",
        "UPDATE u SET n = 3 WHERE id = 2", "DELETE FROM t WHERE id = 1", "DELETE FROM u WHERE id = 1",
        "UPDATE t SET j = '[1, 2, 3]', n = 2 WHERE id = 2",
    )

    def test_an_operand_next_to_an_arrow_is_parsed_and_printed_as_the_engine_reads_it(self) -> None:
        for e in self.OPERANDS:
            for shape in self.SHAPES:
                select = shape.format(e=e)
                with self.subTest(select=select):
                    try:
                        PointedTests.compare(self, self.SCHEMA, select, self.STATEMENTS)  # type: ignore[arg-type]
                    except AssertionError:
                        raise
                    except Exception as exc:  # a view that does not register or fails on a write is a failure of the text
                        self.fail(f"{select}: {type(exc).__name__}: {exc}")


class OperatorTableTests(unittest.TestCase):
    """The operators the dialect of ``sqlglot`` knows are read and printed as the engine reads them (seventh review: the
    registered dialect put ``->`` and ``->>`` into the table of the postfix operators of a column, which no test of a
    literal key could see). The operators are not listed here: they are the tokens of the operator tables of ``sqlglot``'s
    SQLite parser, written as its tokenizer spells them, so an operator that a version of ``sqlglot`` adds, moves or drops
    is tried the day it does. The engine is the judge of what each is: an operator it does not run in a shape has no
    expected value there (and a view that holds it must not register); one it runs is read, printed and maintained to the
    value it gives."""

    TABLES = (
        "CONCAT_OPERATORS", "COLUMN_OPERATORS", "DISJUNCTION", "CONJUNCTION", "EQUALITY", "COMPARISON", "BITWISE", "TERM",
        "FACTOR", "RANGE_PARSERS", "UNARY_PARSERS",
    )
    SCHEMA = "CREATE TABLE t (id INTEGER PRIMARY KEY, a TEXT, b INTEGER, j TEXT); CREATE TABLE u (id INTEGER PRIMARY KEY, b INTEGER);"
    ROWS = (
        "(1, 'x', 2, '{\"a\": 1, \"x\": 2}')", "(2, '5', NULL, '[1, 2]')", "(3, '', 0, NULL)",
        "(4, 'a b', -3, '{\"a\": {\"b\": 2}}')", "(5, 'X', 7, '1')", "(6, '[1]', 2, '{\"a\": null}')",
    )
    FILL = "".join(f"INSERT INTO t VALUES {row};" for row in ROWS) + "INSERT INTO u VALUES (10, 2), (11, 0), (12, NULL);"
    #: where an operator stands: {op} is its text
    SHAPES = (
        "t.b {op} 2", "t.a {op} 'x'", "t.j {op} 'a'", "t.j {op} t.a", "t.j {op} lower(t.a)", "t.j {op} CAST(t.b AS TEXT)",
        "t.j {op} +0", "{op} t.b", "{op} t.a", "t.b {op} 1 AND 3", "t.b {op} (1, 2)", "t.a {op} 'a' || 'b'",
        "'[' || t.b || ']' {op} 0", "lower(t.j) {op} t.a", "t.b {op} t.id", "t.a {op} t.a",
    )
    OPERANDS = ("t.b", "t.a", "t.j", "2", "'a'", "lower(t.a)", "CAST(t.b AS TEXT)", "+0", "'[' || t.b || ']'")

    @classmethod
    def operators(cls) -> List[str]:
        from sqlglot.parsers.sqlite import SQLiteParser

        from matview.sqlite_dialect import SQLite

        spelled: Dict[Any, List[str]] = {}
        for table in (SQLite.Tokenizer.KEYWORDS, SQLite.Tokenizer.SINGLE_TOKENS):
            for text, token in table.items():
                spelled.setdefault(token, []).append(text)
        found = {text for name in cls.TABLES for token in getattr(SQLiteParser, name) for text in spelled.get(token, [])}
        return sorted(found)

    @classmethod
    def engine(cls) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.executescript(cls.SCHEMA + cls.FILL)
        return conn

    @staticmethod
    def values(conn: sqlite3.Connection, expression: str) -> Optional[List[Tuple[Any, ...]]]:
        """What the engine gives for ``expression`` on each row (value and storage class), None where it does not run."""
        try:
            return conn.execute(f"SELECT {expression}, typeof({expression}) FROM t ORDER BY id").fetchall()
        except sqlite3.Error:
            return None

    @classmethod
    def runnable(cls, conn: sqlite3.Connection) -> List[Tuple[str, str]]:
        """The (operator, expression) pairs that the engine runs."""
        return [
            (op, expression)
            for op in cls.operators()
            for expression in (shape.format(op=op) for shape in cls.SHAPES)
            if cls.values(conn, expression) is not None
        ]

    #: spelled with a token of ``sqlglot`` that SQLite does not have: the engine reads ``~~ x`` as two ``~`` and ``sqlglot`` as
    #: the operator LIKE with no left operand, so the text does not parse (loud: a view that holds it does not register)
    UNREAD = ("~~", "~~~")

    @staticmethod
    def printed(expression: str) -> str:
        return sqlglot.parse_one(f"SELECT {expression}", read="sqlite").expressions[0].sql(dialect="sqlite")

    def test_a_parser_that_reads_the_arrows_in_another_table_is_refused_at_import(self) -> None:
        from matview.sqlite_dialect import require_arrows_in_the_concat_tier

        class Moved:
            CONCAT_OPERATORS = {TokenType.DPIPE: None}
            COLUMN_OPERATORS = {TokenType.ARROW: None, TokenType.DARROW: None}

        with self.assertRaises(RuntimeError):
            require_arrows_in_the_concat_tier(Moved)
        from sqlglot.parsers.sqlite import SQLiteParser

        require_arrows_in_the_concat_tier(SQLiteParser)

    def test_the_operators_are_those_of_the_tables_of_sqlglot(self) -> None:
        found = self.operators()
        for text in ("||", "->", "->>", "=", "<>", "IS", "BETWEEN", "IN", "LIKE", "GLOB", "AND", "OR", "+", "-", "*", "/", "%", "&", "|"):
            self.assertIn(text, found)
        conn = self.engine()
        runnable = self.runnable(conn)
        ran = {op for op, _ in runnable}
        for text in ("||", "->", "->>", "=", "IS", "BETWEEN", "IN", "LIKE", "GLOB", "AND", "OR", "+", "-", "*", "/", "%", "&", "|"):
            self.assertIn(text, ran, f"no shape of {text} runs on the engine: the shapes of this test are what is wrong")
        self.assertGreater(len(runnable), 100)

    def test_every_operator_is_printed_as_the_engine_reads_it(self) -> None:
        conn = self.engine()
        for op, expression in self.runnable(conn):
            if op in self.UNREAD:
                with self.assertRaises(sqlglot.errors.ParseError):
                    self.printed(expression)
                continue
            with self.subTest(expression=expression):
                self.assertEqual(self.values(conn, self.printed(expression)), self.values(conn, expression), self.printed(expression))

    def test_not_in_is_printed_as_written_whatever_follows_it(self) -> None:
        """Only the empty list is a test of truth: ``x NOT IN ()`` is printed back as written, and no other ``NOT IN`` is
        (seventh review: a query, a table or a list that holds a value printed as ``NOT IN ()`` was not seen by any view)."""
        conn = self.engine()
        ran = 0
        for right in ("()", "(1)", "(2, 0)", "(NULL)", "(SELECT b FROM u)", "(SELECT b FROM u WHERE b > 1)", "(SELECT 1 WHERE 0)", "u", "(VALUES (2), (3))"):
            for form in ("t.b NOT IN {r}", "NOT t.b IN {r}", "t.b IS (t.b NOT IN {r})", "t.b IS NOT (t.b IN {r})", "(t.b NOT IN {r}) IS TRUE"):
                expression = form.format(r=right)
                if self.values(conn, expression) is None:
                    continue
                ran += 1
                with self.subTest(expression=expression):
                    printed = self.printed(expression)
                    self.assertEqual(self.values(conn, printed), self.values(conn, expression), printed)
                    if right != "()":
                        self.assertNotIn("IN ()", printed)
        self.assertGreater(ran, 35)

    def test_every_two_operators_of_the_tables_are_printed_as_the_engine_reads_them(self) -> None:
        conn = self.engine()
        binary = [op for op in self.operators() if op not in self.UNREAD and self.values(conn, f"t.b {op} 2") is not None or self.values(conn, f"t.j {op} 'a'") is not None]
        self.assertIn("->>", binary)
        rng = random.Random("two-operators")
        ran = 0
        for _ in range(3000):
            first, second = rng.choice(binary), rng.choice(binary)
            x, y, z = (rng.choice(self.OPERANDS) for _ in range(3))
            expression = f"{x} {first} {y} {second} {z}"
            if self.values(conn, expression) is None:
                continue
            ran += 1
            with self.subTest(expression=expression):
                self.assertEqual(self.values(conn, self.printed(expression)), self.values(conn, expression), self.printed(expression))
        self.assertGreater(ran, 600)

    def test_a_view_that_holds_an_operator_registers_and_is_exact_or_is_refused_and_one_the_engine_rejects_never_registers(self) -> None:
        conn = self.engine()
        runnable = self.runnable(conn)
        by_operator: Dict[str, List[str]] = {}
        for op, expression in runnable:
            by_operator.setdefault(op, []).append(expression)
        statements = [f"INSERT INTO t VALUES ({n}, '{a}', {b}, NULL)" for n, a, b in ((11, "x", 2), (12, "y", 3), (13, "", 0))]
        statements += ["INSERT INTO u VALUES (1, 2)", "INSERT INTO u VALUES (2, 0)", "UPDATE t SET b = 3 WHERE id = 11", "DELETE FROM u WHERE id = 1"]
        shapes = (
            "SELECT {e} AS k, COUNT(u.id) AS c FROM t LEFT JOIN u ON t.b = u.b GROUP BY {e}",
            "SELECT t.id, {e} AS k FROM t WHERE {e} IS NOT NULL",
            "SELECT {e} AS k, COUNT(*) AS c FROM t GROUP BY {e} HAVING {e} IS NOT NULL",
        )
        registered = refused = 0
        for op, expressions in by_operator.items():
            for number, expression in enumerate(expressions):
                # each expression stands in one of the positions (in turn: all of them for every operator)
                select = shapes[(number + len(op)) % len(shapes)].format(e=expression)
                with self.subTest(select=select):
                    if op in self.UNREAD:
                        self.assert_does_not_register(select)
                        continue
                    try:
                        PointedTests.compare(self, self.SCHEMA + self.FILL, select, statements)  # type: ignore[arg-type]
                        registered += 1
                    except UnsupportedMaterializedViewError:
                        refused += 1
                    except AssertionError:
                        raise
                    except Exception as exc:  # a view that registers and then fails on a write is a failure of the text
                        self.fail(f"{select}: {type(exc).__name__}: {exc}")
        self.assertGreater(registered, 4 * refused, "most views register")
        for op in self.operators():
            if op in by_operator:
                continue
            for shape in self.SHAPES[:3]:
                expression = shape.format(op=op)
                with self.subTest(rejected=expression):
                    self.assert_does_not_register(
                        f"SELECT {expression} AS k, COUNT(u.id) AS c FROM t LEFT JOIN u ON t.b = u.b GROUP BY {expression}"
                    )

    def assert_does_not_register(self, select: str) -> None:
        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.executescript(self.SCHEMA)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with self.assertRaises(Exception):
                MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT).register_view(
                    view_sql=f"CREATE VIEW mv AS {select}"
                )
        conn.close()


class RemedyTests(unittest.TestCase):
    """A refusal names a remedy, and the remedy is a view that registers and is exact (fifth review: the remedy 'a column of
    the same table or CAST' did not work for a VALUES with a column in it, for a REAL operand against a VALUES or a list of
    rows, nor for a list of rows with a column)."""

    # (refused view, text its remedy contains, the view the remedy describes)
    CASES = (
        (
            "SELECT id FROM t WHERE gi IN (VALUES (gx))",
            "gi = gx",
            "SELECT id FROM t WHERE gi = gx",
        ),
        (
            "SELECT id FROM t WHERE gi IN (VALUES (gx), (gt))",
            "gi = gx OR gi = gt",
            "SELECT id FROM t WHERE gi = gx OR gi = gt",
        ),
        (
            "SELECT id FROM t WHERE gr IN (VALUES (5), ('5'))",
            "gr = 5 OR gr = '5'",
            "SELECT id FROM t WHERE gr = 5 OR gr = '5'",
        ),
        (
            "SELECT id FROM t WHERE (gr, gi) IN ((5, 1), (6, 2))",
            "(gr, gi) = (5, 1) OR (gr, gi) = (6, 2)",
            "SELECT id FROM t WHERE (gr, gi) = (5, 1) OR (gr, gi) = (6, 2)",
        ),
        (
            "SELECT id FROM t WHERE (gt, gi) IN ((7, 0), (gx, 0))",
            "(gt, gi) = (7, 0) OR (gt, gi) = (gx, 0)",
            "SELECT id FROM t WHERE (gt, gi) = (7, 0) OR (gt, gi) = (gx, 0)",
        ),
    )

    def test_every_refusal_names_a_remedy_and_the_remedy_is_exact(self) -> None:
        for refused, text, remedy in self.CASES:
            with self.subTest(refused=refused):
                with self.assertRaises(UnsupportedMaterializedViewError) as raised:
                    Case(self, refused)
                message = str(raised.exception)
                self.assertIn("Remedy:", message)
                self.assertIn(text, message.split("Remedy:", 1)[1])
                self.assertNotIn("CAST(...", message)  # the CAST of the general remedy is refused in these shapes
                Case(self, remedy).run()


class JoinRemedyTests(unittest.TestCase):
    """The remedy of a refusal of a view that joins two tables names the written table as the user wrote it (the sixth
    review: ``(5, y.a) = (id, y.id)`` for ``x.id``, which is ambiguous in a join, and ``NEW.id`` in the refused
    comparison): pasted into the view it registers and is exact."""

    SCHEMA = "CREATE TABLE x (id INTEGER PRIMARY KEY, a REAL, g TEXT); CREATE TABLE y (id INTEGER PRIMARY KEY, a REAL, g TEXT);"
    STATEMENTS = (
        "INSERT INTO x VALUES (1, 5.0, '5')", "INSERT INTO y VALUES (1, 5, '5')", "INSERT INTO x VALUES (5, 5, 'a')",
        "INSERT INTO y VALUES (5, 1.0, '1')", "INSERT INTO y VALUES (2, 2, '2')", "INSERT INTO x VALUES (2, 2, 'b')",
        "UPDATE x SET a = 1 WHERE id = 5", "UPDATE y SET a = 5.0 WHERE id = 1", "DELETE FROM y WHERE id = 5", "DELETE FROM x WHERE id = 1",
    )
    # (view with the refused list, the text its remedy contains, the same view with the remedy for the list)
    CASES = (
        (
            "SELECT x.id AS i, COUNT(*) AS c FROM x JOIN y ON y.id = x.id WHERE (5, y.a) IN ((x.id, y.id)) GROUP BY x.id",
            "(5, y.a) = (x.id, y.id)",
            "SELECT x.id AS i, COUNT(*) AS c FROM x JOIN y ON y.id = x.id WHERE (5, y.a) = (x.id, y.id) GROUP BY x.id",
        ),
        (
            "SELECT p.id AS i, COUNT(*) AS c FROM x AS p JOIN y ON y.id = p.id WHERE (p.a, y.a) IN ((p.id, y.id), (1, 2)) GROUP BY p.id",
            "(p.a, y.a) = (p.id, y.id) OR (p.a, y.a) = (1, 2)",
            "SELECT p.id AS i, COUNT(*) AS c FROM x AS p JOIN y ON y.id = p.id "
            "WHERE (p.a, y.a) = (p.id, y.id) OR (p.a, y.a) = (1, 2) GROUP BY p.id",
        ),
        (
            "SELECT x.id AS i, COUNT(*) AS c FROM x JOIN y ON (x.a, y.a) IN ((x.id, y.id), (1, 2)) GROUP BY x.id",
            "(x.a, y.a) = (x.id, y.id) OR (x.a, y.a) = (1, 2)",
            "SELECT x.id AS i, COUNT(*) AS c FROM x JOIN y ON (x.a, y.a) = (x.id, y.id) OR (x.a, y.a) = (1, 2) GROUP BY x.id",
        ),
        (
            "SELECT y.id AS i, COUNT(*) AS c FROM x JOIN y ON x.id = y.id WHERE y.a IN (VALUES (x.id), (3)) GROUP BY y.id",
            "y.a = x.id OR y.a = 3",
            "SELECT y.id AS i, COUNT(*) AS c FROM x JOIN y ON x.id = y.id WHERE y.a = x.id OR y.a = 3 GROUP BY y.id",
        ),
    )

    def test_a_remedy_names_the_written_table_and_is_exact(self) -> None:
        for refused, text, remedy in self.CASES:
            with self.subTest(refused=refused):
                conn = sqlite3.connect(":memory:", isolation_level=None)
                conn.executescript(self.SCHEMA)
                with self.assertRaises(UnsupportedMaterializedViewError) as raised:
                    MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT).register_view(
                        view_sql=f"CREATE VIEW mv AS {refused}"
                    )
                message = str(raised.exception)
                self.assertIn(text, message.split("Remedy:", 1)[1])
                for trigger_row in ("NEW.", "OLD."):
                    self.assertNotIn(trigger_row, message)
                PointedTests.compare(self, self.SCHEMA, remedy, self.STATEMENTS)  # type: ignore[arg-type]


class RowListViewTests(unittest.TestCase):
    """``(a, b) IN ((1, 2), (x, 3))``: the engine compares every row by the affinities of the last one, so a list with a
    column or a CAST among its values is refused and a list of plain values is kept (evidence at the expression level:
    ``test_sqlite_expression_fidelity.InListTests``)."""

    def test_a_list_of_rows_with_a_value_of_an_affinity_of_its_own_is_refused_and_one_without_is_kept(self) -> None:
        for select in (
            "SELECT id FROM t WHERE (gt, gi) IN ((7, 0), (gx, 0))",
            "SELECT id FROM t WHERE (gt, gi) IN ((7, 0), (CAST(8 AS INTEGER), 0))",
            "SELECT id FROM t WHERE (gt, gi) NOT IN ((gi, 0), (7, 0))",
        ):
            with self.subTest(select=select), self.assertRaises(UnsupportedMaterializedViewError):
                Case(self, select)
        ComparisonTests.run_all(self, [  # type: ignore[arg-type]  # a method of no state but ``subTest``
            "SELECT id FROM t WHERE (gt, gi) IN ((7, 0), ('7', 5), (NULL, 1 + 1))",
            "SELECT id FROM t WHERE (gi, gt) NOT IN ((5, '5'), (-1, 'a'))",
            "SELECT id FROM t WHERE (gt, gx) IN ((5, 7))",
        ])


class EngineFactTests(unittest.TestCase):
    """What the rewrite relies on of the engine, probed on the engine in use so that a change of SQLite fails loudly."""

    def test_no_scalar_function_keeps_the_affinity_or_the_collation_of_its_argument(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE t (g TEXT, nc TEXT COLLATE NOCASE)")
        conn.execute("INSERT INTO t VALUES ('5', 'ABC')")
        functions = sorted(set(conn.execute("SELECT name, narg FROM pragma_function_list WHERE type = 's' AND builtin = 1")))
        keeps_affinity, keeps_collation, identity = set(), set(), set()
        for name, narg in functions:
            for arity in (1, 2, 3) if narg == -1 else (narg,):
                if arity < 1:
                    continue
                for first in ("g", "nc"):
                    for rest in itertools.islice(itertools.product(("1", "'x'", "g", "0.5", "NULL"), repeat=arity - 1), 12):
                        call = f"{name}({', '.join((first,) + rest)})"
                        try:
                            kind, is_five, is_abc, value = conn.execute(
                                f"SELECT typeof({call}), {call} = 5, {call} = 'abc', {call} FROM t"
                            ).fetchone()
                        except sqlite3.Error:
                            continue
                        # g is the text '5': equal to the number 5 only if the call has the affinity of g;
                        # nc is 'ABC': equal to 'abc' only if the call has the collation of nc
                        if first == "g" and kind == "text" and is_five:
                            keeps_affinity.add(name)
                        if first == "nc" and value == "ABC":
                            identity.add(name)
                            if is_abc:
                                keeps_collation.add(name)
        self.assertEqual(keeps_affinity, set())
        self.assertEqual(keeps_collation, set())
        # the probe reaches the functions that return their argument (a probe that tried none would prove nothing)
        self.assertLessEqual({"likely", "unlikely", "likelihood", "ifnull"}, identity)


class RewriteTests(unittest.TestCase):
    """The rewrite itself, for what the databases above cannot reach."""

    @staticmethod
    def columns(column: Any) -> Optional[CarriedColumn]:
        if column.table != "NEW":
            return None
        return CarriedColumn({"gt": "TEXT", "gi": "INTEGER", "gb": "BLOB"}.get(column.name.lower()) or "NONE", "NONE")

    def test_a_comparison_without_a_trigger_row_is_left_as_it_is(self) -> None:
        self.assertEqual(exact_comparisons("a = 5 AND lower(b) = 'x'", self.columns), "a = 5 AND lower(b) = 'x'")

    def test_the_row_of_a_text_column_is_compared_as_text(self) -> None:
        self.assertEqual(exact_comparisons("NEW.gt = 5", self.columns), "NEW.gt = '5'")  # the text of the integer
        self.assertEqual(exact_comparisons("NEW.gt = -7", self.columns), "NEW.gt = '-7'")
        # what is not a plain integer is converted by the engine at run time: 5.0 is the text '5.0', 1e3 is '1000.0'
        for literal in ("5.0", "1e3", "9007199254740993", "-0"):
            self.assertIn("CAST", exact_comparisons(f"NEW.gt = {literal}", self.columns))

    def test_a_literal_that_the_conversion_would_not_change_is_not_wrapped(self) -> None:
        self.assertEqual(exact_comparisons("NEW.gi = 5", self.columns), "NEW.gi = 5")  # a number under NUMERIC
        self.assertEqual(exact_comparisons("NEW.gt = 'a'", self.columns), "NEW.gt = 'a'")  # text under TEXT
        self.assertEqual(exact_comparisons("NEW.gi = '5'", self.columns), "NEW.gi = 5")  # the number of the text
        self.assertEqual(exact_comparisons("NEW.gi = 'abc'", self.columns), "NEW.gi = 'abc'")  # a word stays text
        for literal in ("'05'", "'1e3'", "' 5'", "'5.0'", "'0x10'", "'-0'", "'9007199254740993'", "'Ab1'"):
            self.assertIn("CAST", exact_comparisons(f"NEW.gi = {literal}", self.columns))

    def test_a_comparison_the_engine_converts_as_the_original_is_not_rewritten(self) -> None:
        """Unary plus on a column disables its index: only a comparison that would convert differently is rewritten."""

        def carried(column: Any) -> Optional[CarriedColumn]:
            if column.table == "NEW":
                return CarriedColumn({"id": "INTEGER", "gt": "TEXT"}[column.name], "NONE")
            affinity = {"id": "INTEGER", "k": "NONE", "w": "TEXT"}[column.name]
            return CarriedColumn(affinity, affinity)

        for same in ("u.id = NEW.id", "u.id = NEW.gt", "u.w = NEW.gt", "u.k = 5", "u.id = 5", "NEW.id = u.id"):
            self.assertEqual(exact_comparisons(same, carried), same)
        # a number (signed or not) is the same under every numeric conversion: the trigger row keeps its comparison
        for number in ("NEW.id = 5", "NEW.id >= -9223372036854775808.0", "NEW.id < +2.5", "NEW.id IS NULL"):
            self.assertEqual(exact_comparisons(number, carried), number)
        for rewritten in ("u.k = NEW.id", "u.w = NEW.id", "u.k = NEW.gt", "NEW.gt = 5"):
            self.assertNotEqual(exact_comparisons(rewritten, carried), rewritten)

    def test_the_rewrite_names_no_collation_of_its_own(self) -> None:
        """The collation of the original comparison is not spelled with a COLLATE of the rewrite's own: it would be
        seen by the expression around the comparison, which the original comparison's collation is not (that is
        ``CollationLeakTests`` on the engine). What the user wrote stays as it was written."""
        collations = {"nc": "NOCASE", "rt": "RTRIM"}

        def carried(column: Any) -> Optional[CarriedColumn]:
            if column.table != "NEW":
                return None
            return CarriedColumn("TEXT" if column.name in collations or column.name == "bn" else "INTEGER", "NONE", collations.get(column.name, "BINARY"))

        for implicit in ("NEW.nc = NEW.i", "NEW.i = NEW.nc", "NEW.bn = NEW.i", "NEW.nc = 'x'", "lower(NEW.i) = NEW.nc", "NEW.nc IN (NEW.i, 'a')"):
            with self.subTest(implicit=implicit):
                self.assertNotIn("COLLATE", exact_comparisons(implicit, carried))
        for explicit in ("NEW.i = NEW.nc COLLATE RTRIM", "NEW.nc COLLATE BINARY = NEW.i COLLATE RTRIM", "(+CAST(NEW.nc COLLATE RTRIM AS TEXT)) = NEW.i"):
            with self.subTest(explicit=explicit):
                self.assertIn("COLLATE", exact_comparisons(explicit, carried))
    def test_what_the_rewrite_cannot_resolve_is_refused(self) -> None:
        collations = {"nc": "NOCASE", "rt": "RTRIM"}

        def carried(column: Any) -> Optional[CarriedColumn]:
            if column.table != "NEW":
                return None
            return CarriedColumn("TEXT" if column.name in collations or column.name == "bn" else "INTEGER", "NONE", collations.get(column.name, "BINARY"))

        # an explicit COLLATE inside an expression is not resolved
        with self.assertRaises(AffinityUnresolved):
            exact_comparisons("lower(NEW.nc COLLATE BINARY) = NEW.i", carried)
        with self.assertRaises(AffinityUnresolved):
            exact_comparisons("NEW.bn IN (NEW.i, 'a' COLLATE NOCASE)", carried)
        # a row value that is not compared with another of its size (a subquery) is not resolved
        with self.assertRaises(AffinityUnresolved):
            exact_comparisons("(NEW.i, NEW.bn) = (SELECT 1, 'a')", carried)
        with self.assertRaises(AffinityUnresolved):
            exact_comparisons("(NEW.i, NEW.bn) = (1, 'a', 3)", carried)
        with self.assertRaises(AffinityUnresolved):
            exact_comparisons("(NEW.i, NEW.bn) IN (SELECT 1, 'a')", carried)
        with self.assertRaises(AffinityUnresolved):
            exact_comparisons("(NEW.i, NEW.bn) BETWEEN (SELECT 1, 'a') AND (2, 'b')", carried)

    def test_an_in_list_and_a_between_the_engine_converts_as_the_original_are_not_rewritten(self) -> None:
        def carried(column: Any) -> Optional[CarriedColumn]:
            if column.table == "NEW":
                return CarriedColumn("INTEGER", "NONE")
            return CarriedColumn("INTEGER", "INTEGER")

        # the values of a list have no affinity and the operand keeps its own: the engine does what the original does,
        # with the index on the operand
        self.assertEqual(exact_comparisons("u.k IN (NEW.lo, NEW.hi)", carried), "u.k IN (NEW.lo, NEW.hi)")
        # the row is the operand and the values are columns of an INTEGER affinity: they hold numbers, nothing to convert
        self.assertEqual(exact_comparisons("NEW.k IN (t.lo, t.hi)", carried), "NEW.k IN (t.lo, t.hi)")
        self.assertEqual(exact_comparisons("u.k BETWEEN NEW.lo AND NEW.hi", carried), "u.k BETWEEN NEW.lo AND NEW.hi")
        self.assertEqual(exact_comparisons("NEW.i BETWEEN 1 AND 5", carried), "NEW.i BETWEEN 1 AND 5")
        self.assertIn("BETWEEN", exact_comparisons("NEW.i BETWEEN 1 AND 5 AND NEW.i = '5'", carried))  # not split
        # an upper bound that is text converts differently: the bound alone is rewritten
        out = exact_comparisons("NEW.i BETWEEN 1 AND '5'", carried)
        self.assertNotEqual(out, "NEW.i BETWEEN 1 AND '5'")
        self.assertIn("<=", out)

    def test_the_reader_filter_leaves_the_columns_of_a_subquery_alone(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.executescript(SCHEMA)
        manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT)
        plan = manager.register_view(
            view_sql="CREATE VIEW mv AS SELECT t.gi, COUNT(*) AS n FROM t JOIN u ON u.id = t.id GROUP BY t.gi "
            "HAVING EXISTS (SELECT 1 FROM u AS z WHERE z.k = t.gi)"
        )
        self.assertIn("z.k = gi", plan.reader_view_ddl or "")
        conn.close()

    def test_a_join_view_keeps_the_indexes_of_the_joined_table(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            "CREATE TABLE x (id INTEGER PRIMARY KEY, g INTEGER, w INTEGER); CREATE TABLE u (id INTEGER PRIMARY KEY, g INTEGER);"
        )
        manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT)
        plan = manager.register_view(
            view_sql="CREATE VIEW mv AS SELECT x.w, COUNT(*) AS n FROM x JOIN u ON u.id = x.id AND u.g = x.g GROUP BY x.w"
        )
        self.assertFalse([ddl for ddl in plan.readonly_trigger_ddls + tuple(plan.trigger_ddls) if "+(" in ddl])
        conn.close()

    def test_an_operand_the_engine_alone_can_resolve_is_left_to_it_and_the_carried_one_read_as_the_original(self) -> None:
        def carried(column: Any) -> Optional[CarriedColumn]:
            found = {"n": ("NONE", "STORED"), "t": ("TEXT", "NONE"), "i": ("INTEGER", "INTEGER")}.get(column.name)
            return None if found is None else CarriedColumn(*found)

        # an aggregate has no affinity in the original: read behind a unary plus, the engine converts as it did
        self.assertEqual(exact_comparisons("n = (SELECT MIN(w) FROM z)", carried), "+(n) = (SELECT MIN(w) FROM z)")
        self.assertEqual(exact_comparisons("(SELECT MIN(w) FROM z) >= n", carried), "(SELECT MIN(w) FROM z) >= +(n)")
        self.assertEqual(exact_comparisons("i = (SELECT MIN(w) FROM z)", carried), "i = (SELECT MIN(w) FROM z)")
        # a column with another affinity than the original's cannot be read as the original is without knowing the other
        with self.assertRaises(AffinityUnresolved):
            exact_comparisons("t = (SELECT MIN(w) FROM z)", carried)

    def test_a_row_value_is_compared_by_element(self) -> None:
        self.assertEqual(
            exact_comparisons("(NEW.gt, NEW.gi) = (5, '5')", self.columns), "(NEW.gt = '5' AND NEW.gi = 5)"
        )
        self.assertEqual(exact_comparisons("(NEW.gt, NEW.gi) <> (5, 5)", self.columns), "(NEW.gt <> '5' OR NEW.gi <> 5)")
        out = exact_comparisons("(NEW.gt, NEW.gi) <= (5, '5')", self.columns)
        self.assertEqual(out, "(NEW.gt < '5' OR (NEW.gt = '5' AND (NEW.gi <= 5)))")
        self.assertEqual(
            exact_comparisons("(NEW.gt, NEW.gi) IN ((5, 5), ('a', 6))", self.columns),
            "((NEW.gt = '5' AND NEW.gi = 5) OR (NEW.gt = 'a' AND NEW.gi = 6))",
        )
        # nothing to do for a row value without a trigger row
        self.assertEqual(exact_comparisons("(a, b) = (5, '5')", self.columns), "(a, b) = (5, '5')")

    def test_an_operand_of_unknown_affinity_is_refused(self) -> None:
        with self.assertRaises(AffinityUnresolved):
            exact_comparisons("NEW.gt = (SELECT MAX(k) FROM u)", self.columns)
        with self.assertRaises(AffinityUnresolved):
            exact_comparisons("NEW.gt IN (SELECT k FROM u)", self.columns)


if __name__ == "__main__":
    unittest.main()

"""The SQLite text of an expression that ``matview`` prints is the user's expression, not sqlglot's reading of it.

sqlglot rewrites while it parses (``CAST(x AS DATE)`` is ``DATE(x)``, ``log10(x)`` is ``LOG(10, x)``, ``mod(x, 5)`` is
``x % 5``, ``CAST(x AS STRING)`` is ``CAST(x AS TEXT)``): each is another expression in SQLite. The oracle is the engine:
the text printed by ``matview.sqlite_expression`` must evaluate, on the engine, to the same value of the same storage
class as the text it was parsed from, for every function, operator and CAST type the engine has.
"""

from __future__ import annotations

import itertools
import sqlite3
import unittest
import warnings
from typing import List, Sequence

from matview import Dialect, MaterializedViewManager
from matview.sqlite_trigger_affinity import original_affinity
from matview.sqlite_expression import parse_expression, print_expression

ARGUMENTS = ("5", "'5.5'", "'abc'", "-2.5", "NULL", "'2024-01-02'", "'{\"a\":[1,2]}'", "'$.a'", "'%Y'", "x'35'")
# Functions the corpus does not evaluate: not deterministic, or they read or write something outside the expression.
SKIPPED = frozenset({
    "random", "randomblob", "changes", "total_changes", "last_insert_rowid", "load_extension", "sqlite_log", "readfile",
    "writefile", "edit", "fts5", "current_timestamp", "current_time", "current_date", "rowid", "fts3_tokenizer",
    "subtype", "match", "sqlite_offset", "rtreecheck", "rtreedepth", "rtreenode", "geopoly_debug", "optimize", "snippet",
    "offsets", "matchinfo",
})
OPERATORS = (
    "5 = 5 = 1", "1 < 3 = 0", "NOT 5 = 5", "-5 || 'a'", "1 - (2 - 3)", "5 IS 5 IS 1", "5 NOTNULL", "5 / 2", "5 / 2.0",
    "7 >> 1 + 1", "~5", "- -5", "5 NOT IN (1,2)", "'a' COLLATE NOCASE = 'A'", "0x1F", "1e3", ".5", "5.", "TRUE",
    "'a' IS DISTINCT FROM NULL", "'{\"a\":5}' -> '$.a'", "'{\"a\":5}' ->> 'a'", "5 BETWEEN 1 AND 6 = 1", "1 | 2 & 3",
    "CASE 5 WHEN '5' THEN 1 ELSE 2 END", "9223372036854775808", "x'00ff'", "'it''s'", "5 % 3 * 2", "1 + 2 || 3",
    "'a' LIKE 'A' ESCAPE '!'", "(1,2) < (1,3)", "5 IS NOT NULL = 1", "+'5' || 1", "1 COLLATE BINARY",
)
# Every type name a CAST may take: SQLite reads any name and takes its affinity from the name (datatype3.html, 3.1).
CAST_TYPES = (
    "BOOLEAN", "BINARY", "VARBINARY(3)", "STRING", "DATE", "DATETIME", "TIMESTAMP", "JSON", "TIME", "BYTEA", "UUID",
    "MONEY", "NUMBER", "BIT", "DECIMAL(10,2)", "NUMERIC", "YEAR", "INTERVAL", "CHARACTER(5)", "CLOB", "NONE",
    "DOUBLE PRECISION", "FLOAT", "INT8", "UNSIGNED BIG INT", "MEDIUMTEXT", "XML", "TIMESTAMPTZ", "SMALLINT", "NCHAR(5)",
    "CHAR(2)", "ENUM", "INET", "POINT", "NAME", "INTEGER", "TEXT", "REAL", "BLOB", '"my type"', "VARCHAR ( 10 )",
)
CAST_VALUES = ("5", "'5.5'", "'2024-01-02'", "-2.5", "x'352e35'", "'1e3'")


def evaluate(conn: sqlite3.Connection, expression: str) -> str:
    """The value of ``expression`` with its storage class, or the engine's error."""
    try:
        value = conn.execute(f"SELECT {expression}").fetchone()[0]
    except sqlite3.Error as exc:
        return f"error: {exc}"
    return f"{type(value).__name__} {value!r}"


def corpus(conn: sqlite3.Connection) -> List[str]:
    """Every scalar function of the engine called with one to three of ``ARGUMENTS`` (a third of the three-argument
    calls), the operators, and every CAST type of a few values."""
    expressions = list(OPERATORS)
    functions = conn.execute("SELECT DISTINCT name, narg FROM pragma_function_list WHERE type = 's' ORDER BY 1, 2").fetchall()
    for name, narg in functions:
        if name.lower() in SKIPPED or not name[0].isalpha():
            continue
        for arity in [narg] if narg >= 0 else [1, 2, 3]:
            if arity > 3:
                continue
            for index, args in enumerate(itertools.product(ARGUMENTS, repeat=arity)):
                if arity == 3 and index % 3:
                    continue
                expressions.append(f"{name}({', '.join(args)})")
    expressions += [f"CAST({value} AS {type_name})" for type_name in CAST_TYPES for value in CAST_VALUES]
    return expressions


class PrintedExpressionTests(unittest.TestCase):
    def test_every_function_operator_and_cast_type_prints_as_it_was_written(self) -> None:
        conn = sqlite3.connect(":memory:")
        checked, different = 0, []
        for written in corpus(conn):
            expected = evaluate(conn, written)
            if expected.startswith("error"):
                continue  # not an expression the engine takes (a function called with arguments it rejects)
            checked += 1
            printed = print_expression(parse_expression(written))
            if evaluate(conn, printed) != expected:
                different.append(f"{written} -> {printed}")
        self.assertGreater(checked, 5000, "the corpus must exercise the engine's functions, not skip them")
        self.assertEqual(different, [])

    def test_the_types_and_functions_sqlglot_transpiles(self) -> None:
        """The cases the corpus above found in sqlglot 30.33: each was printed as another expression."""
        for written in (
            "CAST(x AS DATE)", "CAST(x AS DATETIME)", "CAST(x AS TIMESTAMP)", "CAST(x AS TIME)", "CAST(x AS BOOLEAN)",
            "CAST(x AS BINARY)", "CAST(x AS VARBINARY(3))", "CAST(x AS STRING)", "CAST(x AS BYTEA)", "CAST(x AS JSON)",
            "log10(x)", "log2(x)", "mod(x, 5)", "CAST(x AS UNSIGNED BIG INT)",
        ):
            with self.subTest(written=written):
                self.assertEqual(print_expression(parse_expression(written)).replace(" ", "").upper(), written.replace(" ", "").upper())


class CastAffinityTests(unittest.TestCase):
    def test_the_affinity_of_a_cast_is_that_of_the_type_as_written(self) -> None:
        """``CAST(x AS STRING)`` has NUMERIC affinity in SQLite (the name has no TEXT, CHAR or CLOB in it), not the TEXT
        that sqlglot's ``CAST(x AS TEXT)`` has: the engine's own treatment of a column declared with the type is the
        oracle (a column that converts '5' to a number has a numeric affinity)."""
        conn = sqlite3.connect(":memory:")
        for name in CAST_TYPES:
            with self.subTest(type=name):
                conn.execute(f"CREATE TABLE z (c {name})")
                conn.execute("INSERT INTO z VALUES ('5')")
                converts = conn.execute("SELECT typeof(c) FROM z").fetchone()[0] in ("integer", "real")
                conn.execute("DROP TABLE z")
                affinity = original_affinity(f"CAST(x AS {name})")
                self.assertEqual(affinity in ("INTEGER", "REAL", "NUMERIC"), converts, affinity)


class RewrittenComparisonTests(unittest.TestCase):
    """Next to a comparison that is rewritten (``gt = 5``: a trigger row has not the TEXT affinity of ``gt``), every
    other part of the expression stays what the user wrote."""

    SCHEMA = "CREATE TABLE t (id INTEGER PRIMARY KEY, gt TEXT, gx, v INTEGER)"
    ROWS = ((1, "abc", "2024-01-02"), (2, "abc", 5.5), (3, "abc", 1000), (4, "5", "5"), (5, "x", None), (6, "5", -2.5))
    LATER = ((7, "abc", "2024"), (8, "5", 16), (9, "abc", 8))

    def run_case(self, select: str) -> None:
        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.execute(self.SCHEMA)
        conn.executemany("INSERT INTO t VALUES (?, ?, ?, 1)", self.ROWS[:3])
        manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"])
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            manager.register_view(view_sql=f"CREATE VIEW mv AS {select}")
        conn.execute(f"CREATE TEMP VIEW lv AS {select}")

        def same(stage: str) -> None:
            mv = sorted(repr(r) for r in conn.execute("SELECT * FROM mv"))
            lv = sorted(repr(r) for r in conn.execute("SELECT * FROM lv"))
            self.assertEqual(mv, lv, f"{select}\n  after {stage}")

        same("registration")
        conn.executemany("INSERT INTO t VALUES (?, ?, ?, 1)", self.ROWS[3:])
        same("insert")
        conn.executemany("INSERT INTO t VALUES (?, ?, ?, 2)", self.LATER)
        conn.execute("UPDATE t SET gx = gx WHERE id % 2 = 0")
        conn.execute("UPDATE t SET gt = '5' WHERE id IN (2, 7)")
        same("update")
        conn.execute("DELETE FROM t WHERE v = 2")
        same("delete")
        conn.close()

    def selects(self, expressions: Sequence[str]) -> List[str]:
        out = []
        for e in expressions:
            out.append(f"SELECT id, CASE WHEN gt = 5 THEN 'five' ELSE {e} END AS c FROM t")
            out.append(f"SELECT id FROM t WHERE ({e}) IS NOT NULL AND ({e}) = ({e}) OR gt = 5")
        return out

    def test_every_cast_type_next_to_a_rewritten_comparison(self) -> None:
        # (a multi-word type name is not read by the view parser: a refusal of the view itself, not of its comparisons)
        for select in self.selects([f"CAST(gx AS {name})" for name in CAST_TYPES if " " not in name.replace(" ( ", "(")]):
            with self.subTest(select=select):
                self.run_case(select)

    def test_the_functions_sqlglot_spells_otherwise_next_to_a_rewritten_comparison(self) -> None:
        for select in self.selects(["log10(gx)", "log2(gx)", "mod(gx, 5) || ''", "log(10, gx)", "gx % 5"]):
            with self.subTest(select=select):
                self.run_case(select)

    def test_the_reviewers_examples(self) -> None:
        for select in (
            "SELECT id FROM t WHERE CAST(gx AS DATE) = 2024 OR gt = 5",
            "SELECT id FROM t WHERE CAST(gx AS BOOLEAN) = 5.5 OR gt = 5",
            "SELECT id FROM t WHERE log10(gx) = 3 OR gt = 5",
            "SELECT id FROM t WHERE mod(gx, 5) || '' = '0.0' OR gt = 5",
            "SELECT id, CAST(gx AS JSON) AS c FROM t WHERE gt = 5 OR id > 0",
        ):
            with self.subTest(select=select):
                self.run_case(select)


if __name__ == "__main__":
    unittest.main()

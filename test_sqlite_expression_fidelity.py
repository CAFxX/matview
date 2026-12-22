"""The SQLite text of an expression that ``matview`` prints is the user's expression, not sqlglot's reading of it.

sqlglot rewrites while it parses (``CAST(x AS DATE)`` is ``DATE(x)``, ``log10(x)`` is ``LOG(10, x)``, ``mod(x, 5)`` is
``x % 5``, ``CAST(x AS STRING)`` is ``CAST(x AS TEXT)``): each is another expression in SQLite. The oracle is the engine:
the text printed by ``matview.sqlite_expression`` must evaluate, on the engine, to the same value of the same storage
class as the text it was parsed from, for every function, operator and CAST type the engine has.
"""

from __future__ import annotations

import collections
import itertools
import random
import sqlite3
import unittest
import warnings
from typing import Any, List, Optional, Sequence

from matview import Dialect, MaterializedViewManager
from matview.sqlite_trigger_affinity import AffinityUnresolved, CarriedColumn, exact_comparisons, original_affinity
from matview.sqlite_expression import (
    SQLITE_PRECEDENCE, UnfaithfulReading, parse_expression, print_expression, require_sqlite_grouping,
)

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

COMPARING = ("=", "==", "<>", "!=", "LIKE", "NOT LIKE", "GLOB", "NOT GLOB", "REGEXP", "NOT REGEXP", "MATCH", "NOT MATCH")
ARITHMETIC = ("&", "|", "<<", ">>", "+", "-", "*", "/", "%", "||", "->", "->>")
# Pairs for which no grid value tells the two groupings apart: the associative ones (``OR``, ``AND``, ``|``, ``&``,
# ``+``, ``*``, ``||``, and ``+`` then ``-``), a COLLATE after an operator that compares no text by collation (a connective,
# LIKE, GLOB, REGEXP and MATCH, arithmetic); the pair of two JSON operators is left to the engine (the operands of one kind
# are not those of the other).
INDISTINGUISHABLE_PAIRS = frozenset(
    {(op, op) for op in ("OR", "AND", "|", "&", "+", "*", "||")}
    | {("+", "-")}
    | {(a, b) for a in ("->", "->>") for b in ("->", "->>")}
    | {(first, "COLLATE") for first in ("OR", "AND") + COMPARING[4:] + ARITHMETIC}
)


class PrecedenceTableTests(unittest.TestCase):
    """``SQLITE_PRECEDENCE`` is data about the engine, not about sqlglot: every pair of operators written without
    parentheses is grouped by the engine as the table says (the operator of the higher level binds its operands, one of
    the same level groups to the left). The oracle is the engine: ``a o1 b o2 c`` against ``(a o1 b) o2 c`` and
    ``a o1 (b o2 c)`` over a grid of values, for which the two groupings differ in at least one row."""

    GENERAL = (None, 0, 1, 5, "0", "a", "A", "", 1.5)
    DOCUMENTS = (None, '{"a":{"a":1}}', '{"a":5}', "5", 1)  # a JSON operator takes JSON on its left and a path on its right
    LABELS = (None, "a", "$.a", 0, "5")
    ARROWS = ("->", "->>")
    BINARY = (
        "OR", "AND", "=", "==", "<>", "!=", "IS", "IS NOT", "IS DISTINCT FROM", "IS NOT DISTINCT FROM", "LIKE", "NOT LIKE",
        "GLOB", "NOT GLOB", "REGEXP", "NOT REGEXP", "MATCH", "NOT MATCH", "<", "<=", ">", ">=", "&", "|", "<<", ">>", "+",
        "-", "*", "/", "%", "||", "->", "->>",
    )
    # what follows the left operand of an operator; {r} is its right operand
    TAILS = {
        **{name: f"{name} {{r}}" for name in BINARY},
        "BETWEEN": "BETWEEN 0 AND {r}",
        "NOT BETWEEN": "NOT BETWEEN 0 AND {r}",
    }
    CLOSED = {  # a postfix that takes no right operand
        "IN": "IN (0, 1)", "NOT IN": "NOT IN (0, 1)", "ISNULL": "ISNULL", "NOTNULL": "NOTNULL", "NOT NULL": "NOT NULL",
        "COLLATE": "COLLATE NOCASE",
    }
    PREFIX = {"NOT": "NOT", "-": "~", "+": "~", "~": "~"}  # the spelling, and the table's name for the level
    INDISTINGUISHABLE = INDISTINGUISHABLE_PAIRS

    @classmethod
    def setUpClass(cls) -> None:
        cls.conn = sqlite3.connect(":memory:")
        # REGEXP and MATCH are operators that call an application function: any total function serves as the oracle
        cls.conn.create_function("regexp", 2, lambda pattern, value: None if None in (pattern, value) else int(str(pattern) == str(value)))
        cls.conn.create_function("match", 2, lambda pattern, value: None if None in (pattern, value) else int(str(pattern) <= str(value)))
        for name, values in (("general", cls.GENERAL), ("documents", cls.DOCUMENTS), ("labels", cls.LABELS)):
            cls.conn.execute(f"CREATE TEMP TABLE {name} (v)")
            cls.conn.executemany(f"INSERT INTO {name} VALUES (?)", [(v,) for v in values])

    def grouping(self, grids: Sequence[str], unparenthesized: str, left: str, right: str) -> str:
        """``left``, ``right``, ``same`` (the two groupings are one) or ``unknown``: how the engine groups
        ``unparenthesized``. ``grids`` name the table of each of the operands a, b, c."""
        source = ", ".join(f"(SELECT v AS {name} FROM {grid})" for name, grid in zip("abc", grids))
        try:
            rows, reads_left, reads_right, differ = self.conn.execute(
                f"SELECT count(*), sum(u IS l), sum(u IS r), sum(l IS NOT r) FROM "
                f"(SELECT ({unparenthesized}) AS u, ({left}) AS l, ({right}) AS r FROM {source})"
            ).fetchone()
        except sqlite3.OperationalError:
            return "error"  # a JSON operator given what is not JSON in one of the groupings
        if not differ:
            return "same"
        if reads_left == rows:
            return "left"
        return "right" if reads_right == rows else "unknown"

    def expected(self, inner: str, outer: str) -> str:
        return "right" if SQLITE_PRECEDENCE[outer] > SQLITE_PRECEDENCE[inner] else "left"

    def test_two_operators_without_parentheses_group_as_the_table_says(self) -> None:
        wrong, same, errors = [], set(), set()
        for first, first_tail in self.TAILS.items():
            for second, second_tail in {**self.TAILS, **self.CLOSED}.items():
                grids = (
                    "documents" if first in self.ARROWS else "general",
                    "labels" if first in self.ARROWS else "documents" if second in self.ARROWS else "general",
                    "labels" if second in self.ARROWS else "general",
                )
                tail = second_tail.format(r="c")
                inner = f"(b {tail})"
                unparenthesized = f"a {first_tail.format(r='b')} {tail}"
                found = self.grouping(
                    grids, unparenthesized, f"(a {first_tail.format(r='b')}) {tail}", f"a {first_tail.format(r=inner)}"
                ) if not (first in self.ARROWS and second in self.ARROWS) else "same"
                if found == "error":
                    errors.add((first, second))
                elif found == "same":
                    same.add((first, second))
                elif found != self.expected(first, second):
                    wrong.append((first, second, found))
        self.assertEqual(wrong, [])
        self.assertEqual(same ^ self.INDISTINGUISHABLE, set(), "the pairs that the grid cannot tell apart")
        self.assertEqual({pair for pair in errors if not set(pair) & set(self.ARROWS)}, set())
        self.assertGreater(len(self.TAILS) * (len(self.TAILS) + len(self.CLOSED)) - len(same) - len(errors), 1300)

    def test_a_prefix_operator_before_an_operator_groups_as_the_table_says(self) -> None:
        wrong = []
        for prefix, level in self.PREFIX.items():
            for second, second_tail in {**self.TAILS, **self.CLOSED}.items():
                grids = ("documents", "general", "labels" if second in self.ARROWS else "general")
                tail = second_tail.format(r="c")
                found = self.grouping(grids, f"{prefix} a {tail}", f"({prefix} a) {tail}", f"{prefix} (a {tail})")
                if found not in ("same", self.expected(level, second)):
                    wrong.append((prefix, second, found))
        self.assertEqual(wrong, [])

    def test_the_table_names_exactly_the_operators_probed(self) -> None:
        probed = set(self.TAILS) | set(self.CLOSED) | set(self.PREFIX.values())
        self.assertEqual(probed, set(SQLITE_PRECEDENCE))


class RowOracle:
    """An expression over a trigger row (``NEW.g``: the value of the TEXT column ``g``, without its affinity) against
    the same expression over the table itself: the engine, evaluating the original expression, is the oracle."""

    COLUMNS = (("g", "TEXT", "BINARY"), ("i", "INTEGER", "BINARY"), ("nc", "TEXT", "NOCASE"), ("x", "", "BINARY"))
    VALUES = (None, 0, 1, 5, "5", "05", "a", "A", "", 5.5, "1e1", " 5", -1)

    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        columns = ", ".join(f"{name} {kind} COLLATE {collation}" for name, kind, collation in self.COLUMNS)
        self.conn.execute(f"CREATE TABLE t (id INTEGER PRIMARY KEY, {columns})")
        rng = random.Random(3)
        rows = [(n + 1, a, b, rng.choice(self.VALUES), rng.choice(self.VALUES)) for n, (a, b) in enumerate(itertools.product(self.VALUES, repeat=2))]
        self.conn.executemany("INSERT INTO t VALUES (?, ?, ?, ?, ?)", rows)
        # the original reads the columns of the table; the maintenance reads a trigger row, whose values have no affinity
        self.original = "(SELECT * FROM t)"
        self.trigger_row = "(SELECT id, " + ", ".join(f"+{name} AS {name}" for name, _, _ in self.COLUMNS) + " FROM t)"

    @staticmethod
    def carried(column: Any) -> Optional[CarriedColumn]:
        kinds = {"g": "TEXT", "i": "INTEGER", "nc": "TEXT", "x": "BLOB"}
        collations = {"nc": "NOCASE"}
        if column.table.upper() != "NEW" or column.name.lower() not in kinds:
            return None
        return CarriedColumn(kinds[column.name.lower()], "NONE", collations.get(column.name.lower(), "BINARY"))

    def values(self, source: str, expression: str) -> List[str]:
        query = f"SELECT id, ({expression}), typeof({expression}) FROM {source} AS NEW ORDER BY id"
        return [repr(row) for row in self.conn.execute(query)]

    def judge(self, expression: str) -> str:
        """``invalid`` (the engine rejects it), ``refused`` (the rewrite does), ``same`` or the first difference."""
        try:
            wanted = self.values(self.original, expression)
        except sqlite3.Error:
            return "invalid"
        try:
            rewritten = exact_comparisons(expression, self.carried)
        except (AffinityUnresolved, UnfaithfulReading):
            return "refused"
        found = self.values(self.trigger_row, rewritten)
        if wanted == found:
            return "same"
        row = next(i for i, (w, f) in enumerate(zip(wanted, found)) if w != f)
        return f"{expression}  ->  {rewritten}: {wanted[row]} instead of {found[row]}"


class TruthTestTests(unittest.TestCase):
    """``x IS TRUE`` is not the comparison ``x IS 1``: SQLite reads ``IS`` and ``IS NOT`` (and the ``IS [NOT] DISTINCT FROM``
    that are the same operators) with ``TRUE`` or ``FALSE`` on the right, through any parentheses and COLLATE, as a test of the
    truth of ``x`` (a number other than 0 is true, text is converted first). The rewrite of a comparison with a trigger row
    must leave it alone, whatever the affinity of the operand."""

    KEYWORDS = ("TRUE", "FALSE")
    FORMS = ("{k}", "({k})", "(({k}))", "{k} COLLATE NOCASE", "{k} COLLATE BINARY", "({k} COLLATE NOCASE)", "({k}) COLLATE NOCASE")
    OPERANDS = ("NEW.g", "NEW.i", "NEW.nc", "NEW.x", "(NEW.g)", "NEW.g COLLATE NOCASE", "CAST(NEW.x AS INTEGER)", "NEW.i + 0", "5", "'5'", "NULL")

    def test_the_engine_reads_the_right_operand_through_parentheses_and_collate_as_a_test(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE v (x)")
        conn.executemany("INSERT INTO v VALUES (?)", [(x,) for x in (None, 0, 1, 5, -1, "0", "1", "5", "a", "", 5.5, 0.0, b"5", "05", " 5")])

        def rows(sql: str) -> List[Any]:
            return [row[0] for row in conn.execute(f"SELECT {sql} FROM v")]

        for keyword, number in (("TRUE", 1), ("FALSE", 0)):
            for form in self.FORMS:
                for operator in ("IS", "IS NOT"):
                    written = form.format(k=keyword)
                    with self.subTest(written=written, operator=operator):
                        self.assertEqual(rows(f"x {operator} {written}"), rows(f"x {operator} {keyword}"))
                        self.assertNotEqual(rows(f"x {operator} {written}"), rows(f"x {operator} {number}"))  # a test, not a comparison
            # the other spellings of the operators, and the number that a unary plus makes of the keyword
            self.assertEqual(rows(f"x IS NOT DISTINCT FROM {keyword}"), rows(f"x IS {keyword}"))
            self.assertEqual(rows(f"x IS DISTINCT FROM {keyword}"), rows(f"x IS NOT {keyword}"))
            self.assertEqual(rows(f"x IS +{keyword}"), rows(f"x IS {number}"))
            self.assertEqual(rows(f"x IS (+{keyword})"), rows(f"x IS {number}"))

    def test_a_test_of_truth_is_evaluated_as_the_original_is(self) -> None:
        oracle = RowOracle()
        wrong, refused = [], 0
        for keyword in self.KEYWORDS:
            for form in self.FORMS:
                for operator in ("IS", "IS NOT", "IS NOT DISTINCT FROM", "IS DISTINCT FROM"):
                    for operand in self.OPERANDS:
                        for around in ("{e}", "NOT ({e})", "({e}) = 1", "{e} AND NEW.i = '5'", "NEW.g = 5 OR {e}"):
                            expression = around.format(e=f"{operand} {operator} {form.format(k=keyword)}")
                            outcome = oracle.judge(expression)
                            refused += outcome == "refused"
                            if outcome not in ("same", "refused", "invalid"):
                                wrong.append(outcome)
        self.assertEqual(wrong[:3], [])
        self.assertEqual(refused, 0, "a test of truth is neither refused nor rewritten")


class InListTests(unittest.TestCase):
    """``x IN ()`` is false whatever x is and compares nothing; ``x IN (VALUES (1), (2))`` and ``(a, b) IN (VALUES (1, 2))``
    compare as the lists ``IN (1, 2)`` and ``IN ((1, 2))`` do (the values of a VALUES have no affinity): all evaluated by the
    engine before and after the rewrite, for every operand affinity."""

    OPERANDS = ("NEW.g", "NEW.i", "NEW.nc", "NEW.x", "NEW.g COLLATE NOCASE", "5", "'5'", "NULL")
    LISTS = (
        "()", "(5)", "('5')", "(5, '5', 'a')", "(NULL)", "(5.0, NULL)", "(VALUES (5))", "(VALUES ('5'), ('a'))",
        "(VALUES (5), ('5'), (NULL))", "(VALUES (1 + 4), (NEW.i))", "(SELECT 5)", "(SELECT i FROM t)",
    )

    def test_a_list_that_is_empty_or_a_values_is_evaluated_as_the_original_is(self) -> None:
        oracle = RowOracle()
        wrong, refused = [], set()
        for operand in self.OPERANDS:
            for negation in ("", "NOT "):
                for values in self.LISTS:
                    for around in ("{e}", "{e} AND NEW.i IS NOT NULL", "NOT {e}"):
                        outcome = oracle.judge(around.format(e=f"{operand} {negation}IN {values}"))
                        if outcome == "refused":
                            refused.add(values)
                        elif outcome not in ("same", "invalid"):
                            wrong.append(outcome)
        self.assertEqual(wrong[:3], [])
        # what is not resolved: a value that has an affinity of its own, and a subquery that reads a table
        self.assertLessEqual(refused, {"(VALUES (1 + 4), (NEW.i))", "(SELECT i FROM t)", "(SELECT 5)"})
        for expression in ("NEW.i IN ()", "NEW.g NOT IN ()", "NEW.nc IN (VALUES ('a'), ('B'))", "(NEW.i, NEW.g) IN (VALUES (5, '5'), (1, 'a'))"):
            self.assertEqual(oracle.judge(expression), "same", expression)

    def test_a_row_value_in_a_values_is_compared_by_element(self) -> None:
        oracle = RowOracle()
        for row in ("(NEW.i, NEW.g)", "(NEW.g, NEW.i)", "(NEW.nc, NEW.x, NEW.i)", "(NEW.i, 5)"):
            width = row.count(",") + 1
            for values in (
                "(VALUES " + ", ".join("(" + ", ".join(rest) + ")" for rest in (("5", "'5'", "'a'", "NULL", "5.0")[:width], ("'5'", "5", "'A'", "5", "NULL")[:width])) + ")",
                "(VALUES " + "(" + ", ".join(("5", "'5'", "'a'")[:width]) + "))",
            ):
                for negation in ("", "NOT "):
                    expression = f"{row} {negation}IN {values}"
                    with self.subTest(expression=expression):
                        self.assertEqual(oracle.judge(expression), "same")


class OperatorMixTests(unittest.TestCase):
    """Operators written without parentheses are grouped by SQLite, not by sqlglot (``a = x BETWEEN 0 AND 9`` is
    ``(a = x) BETWEEN 0 AND 9`` for the engine): a rewrite of the operand sqlglot sees would edit another expression. Every
    mix of two operators, in both orders, with every kind of operand, is evaluated by the engine before and after the
    rewrite (``PrecedenceTableTests`` shows that the table the guard uses is the engine's)."""

    BINARY = tuple(operator for operator in PrecedenceTableTests.BINARY if operator not in ("REGEXP", "NOT REGEXP", "MATCH", "NOT MATCH", "->", "->>"))
    POSTFIX = (
        "ISNULL", "NOTNULL", "NOT NULL", "IS NULL", "IS NOT NULL", "IS TRUE", "IS NOT TRUE", "IS FALSE", "IS NOT FALSE",
        "IS NOT DISTINCT FROM TRUE", "IS DISTINCT FROM FALSE", "COLLATE NOCASE",
    )
    CLOSED = ("IN (0, 1)", "NOT IN (0, 1)", "LIKE 'a' ESCAPE '!'")

    @classmethod
    def tails(cls, operand: str) -> List[str]:
        return [f"{op} {operand}" for op in cls.BINARY] + ["BETWEEN 0 AND 9", "NOT BETWEEN 0 AND 9", *cls.CLOSED, *cls.POSTFIX]

    @classmethod
    def mixes(cls) -> List[str]:
        left = ("NEW.g", "NEW.i", "NEW.nc")
        mixes = []
        for n, (first, second) in enumerate(itertools.product(cls.tails("NEW.x"), cls.tails("NEW.i"))):
            mixes.append(f"{left[n % 3]} {first} {second}")
            mixes.append(f"{left[(n + 1) % 3]} {cls.tails(repr('5'))[n % len(cls.tails('5'))]} {second}")
        for n, (prefix, tail) in enumerate(itertools.product(("NOT", "-", "+", "~"), cls.tails("NEW.x"))):
            mixes.append(f"{prefix} {left[n % 3]} {tail}")
            mixes.append(f"{left[n % 3]} {tail} {prefix} NEW.i")
        return mixes

    def test_every_mix_of_two_operators_is_evaluated_as_the_original_is_or_refused(self) -> None:
        oracle = RowOracle()
        outcomes = collections.Counter()
        different = []
        for expression in self.mixes():
            outcome = oracle.judge(expression)
            outcomes[outcome if outcome in ("same", "refused", "invalid") else "different"] += 1
            if outcome not in ("same", "refused", "invalid"):
                different.append(outcome)
        self.assertEqual(different[:5], [])
        # the guard refuses the mixes that sqlglot groups otherwise and no others of consequence: most are kept
        self.assertGreater(outcomes["same"], 6 * outcomes["refused"])
        self.assertGreater(outcomes["same"], 2500)


if __name__ == "__main__":
    unittest.main()

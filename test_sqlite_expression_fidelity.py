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

from sqlglot import errors as sqlglot_errors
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

    def test_the_right_operand_of_a_json_arrow_is_printed_as_written(self) -> None:
        """sqlglot reads the key literal of ``->`` and ``->>`` as a JSON path (``'a.b'`` is ``'$.a.b'``): in SQLite 3.45 and
        later a text that does not start with ``$`` is a key (``'a.b'`` is the member of that name), so the printed text read
        another member (sixth review's NEW-1). Every shape of operand of both arrows, evaluated on a document that holds each."""
        conn = sqlite3.connect(":memory:")
        members = '{"a":{"b":7,"c":[8,9]},"a.b":2,"a[0]":3,"a:b":4,"a b":5,"":6,"0":[7,8],"$.a":9,"it\'s":1}'
        document = "'" + members.replace("'", "''") + "'"
        operands = (
            "'a'", "'a.b'", "'a[0]'", "'a:b'", "'a b'", "''", "'0'", "'$.a'", "'$.a.b'", "'$.a.c[1]'", "'$[0]'", "'$'", "'it''s'",
            "0", "1", "-1", "NULL", "5 - 4", "('a' || '.b')", "x'61'", "'a' COLLATE NOCASE", "CAST('a' AS TEXT)", "'$.' || 'a'",
        )
        checked = 0
        for arrow in ("->", "->>"):
            for operand in operands:
                for written in (
                    f"{document} {arrow} {operand}", f"({document} {arrow} {operand}) = 7", f"{document} {arrow} {operand} {arrow} 1",
                    f"json({document}) {arrow} {operand} IS NULL",
                ):
                    expected = evaluate(conn, written)
                    printed = print_expression(parse_expression(written))
                    with self.subTest(written=written):
                        self.assertEqual(evaluate(conn, printed), expected, printed)
                    checked += 1 if not expected.startswith("error") else 0
        self.assertGreater(checked, 60, "most operands must be ones the engine takes")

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

    COLUMNS = (("g", "TEXT", "BINARY"), ("i", "INTEGER", "BINARY"), ("nc", "TEXT", "NOCASE"), ("x", "", "BINARY"), ("rt", "TEXT", "RTRIM"))
    VALUES = (None, 0, 1, 5, "5", "05", "a", "A", "", 5.5, "1e1", " 5", -1, "5 ")

    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        columns = ", ".join(f"{name} {kind} COLLATE {collation}" for name, kind, collation in self.COLUMNS)
        self.conn.execute(f"CREATE TABLE t (id INTEGER PRIMARY KEY, {columns})")
        rng = random.Random(3)
        rows = [
            (n + 1, a, b, *(rng.choice(self.VALUES) for _ in self.COLUMNS[2:]))
            for n, (a, b) in enumerate(itertools.product(self.VALUES, repeat=2))
        ]
        self.conn.executemany(f"INSERT INTO t VALUES (?{', ?' * len(self.COLUMNS)})", rows)
        # the original reads the columns of the table; the maintenance reads a trigger row, whose values have no affinity
        self.original = "(SELECT * FROM t)"
        self.trigger_row = "(SELECT id, " + ", ".join(f"+{name} AS {name}" for name, _, _ in self.COLUMNS) + " FROM t)"

    KINDS = {"g": "TEXT", "i": "INTEGER", "nc": "TEXT", "x": "BLOB", "rt": "TEXT"}

    @classmethod
    def carried(cls, column: Any) -> Optional[CarriedColumn]:
        collations = {"nc": "NOCASE", "rt": "RTRIM"}
        if column.table.upper() != "NEW" or column.name.lower() not in cls.KINDS:
            return None
        return CarriedColumn(cls.KINDS[column.name.lower()], "NONE", collations.get(column.name.lower(), "BINARY"))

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
        try:
            found = self.values(self.trigger_row, rewritten)
        except sqlite3.Error as error:
            return f"{expression}  ->  {rewritten}: the engine rejects it ({error})"
        if wanted == found:
            return "same"
        row = next(i for i, (w, f) in enumerate(zip(wanted, found)) if w != f)
        return f"{expression}  ->  {rewritten}: {wanted[row]} instead of {found[row]}"


class NumericOracle(RowOracle):
    """``RowOracle`` over REAL and NUMERIC columns, and numbers that only some conversions keep (above 2**53, text that
    converts to an integer under one affinity and to a float under another)."""

    COLUMNS = (("r", "REAL", "BINARY"), ("n", "NUMERIC", "BINARY"), ("g", "TEXT", "BINARY"), ("x", "", "BINARY"))
    KINDS = {"r": "REAL", "n": "NUMERIC", "g": "TEXT", "x": "BLOB"}
    VALUES = (None, 0, 5, "5", 5.5, "5.0", 9007199254740992.0, 9007199254740993, "9007199254740993", "9007199254740992", "1e3", "0x10", -0.0)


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


class TruthTestOperandTests(unittest.TestCase):
    """What the engine reads as a test of truth is decided by the parser, not by the value of the right operand: ``IS`` with
    ``TRUE``, ``FALSE``, ``x IN ()`` and ``x NOT IN ()`` (``IN ()`` and ``NOT IN ()`` are the constants 0 and 1, which the
    parser reads like the keywords), through any parentheses and COLLATE. Every other right operand, whatever its value
    (``NOT (x IN ())``, ``NOT x IN ()``, ``EXISTS (...)``, ``1 = 1``, ``CASE ...``, a number), is compared as ``IS`` compares.
    Probed on the engine: the rewrite must leave the first class alone and convert for the second."""

    # ``{c}`` is a column of the row: x for the engine facts, a trigger row's column for the rewrite
    TESTS = (
        "TRUE", "FALSE", "{c} IN ()", "{c} NOT IN ()", "1 IN ()", "NULL IN ()", "NULL NOT IN ()", "TRUE IN ()", "{c} IN () IN ()",
        "(SELECT 1) IN ()", "{c} IN () COLLATE NOCASE",
    )
    ORDINARY = (
        "NOT 0", "NOT TRUE", "NOT FALSE", "NOT {c} IN ()", "NOT ({c} IN ())", "NOT {c} NOT IN ()", "NOT ({c} NOT IN ())", "EXISTS (SELECT 1)",
        "NOT EXISTS (SELECT 1)", "1 = 1", "1 = 2", "CASE WHEN 1 THEN 1 END", "{c} IN (1)", "{c} NOT IN (1)", "{c} IN (SELECT 1 WHERE 0)",
        "{c} NOT IN (SELECT 1 WHERE 0)", "{c} IN () = 0", "({c} IN ()) IS NULL", "{c} IN () AND 1", "+({c} IN ())", "-({c} NOT IN ())",
        "~({c} IN ())", "CAST({c} IN () AS INTEGER)", "(SELECT {c} IN ())", "{c} BETWEEN 0 AND 0", "{c} LIKE 'b'", "{c} IS NULL", "1", "0", "'1'",
        "+TRUE", "NOT NEW.i IN ()",
    )
    FORMS = ("({r})", "(({r}))", "({r}) COLLATE NOCASE", "(({r}) COLLATE BINARY)")

    @staticmethod
    def rows(conn: sqlite3.Connection, sql: str) -> List[Any]:
        return [row[0] for row in conn.execute(f"SELECT {sql} FROM v")]

    def conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE v (x)")
        conn.executemany("INSERT INTO v VALUES (?)", [(x,) for x in (None, 0, 1, 5, -1, "0", "1", "5", "a", "", 5.5, 0.0, b"5", "05", " 5")])
        return conn

    def test_the_engine_reads_as_a_test_of_truth_what_the_parser_makes_of_true_false_and_in_empty(self) -> None:
        conn = self.conn()
        truth = {keyword: self.rows(conn, f"x IS {keyword}") for keyword in ("TRUE", "FALSE")}
        for operand in (r.format(c="x") for r in self.TESTS):
            constant = self.rows(conn, f"x IS ({operand})")
            self.assertIn(constant, truth.values(), operand)
            for form in self.FORMS:
                self.assertEqual(self.rows(conn, "x IS " + form.format(r=operand)), constant, (operand, form))
                self.assertEqual(self.rows(conn, "x IS NOT " + form.format(r=operand)), self.rows(conn, f"x IS NOT ({operand})"), (operand, form))
        for operand in (r.format(c="x") for r in self.ORDINARY if "NEW" not in r):
            self.assertNotIn(self.rows(conn, f"x IS ({operand})"), truth.values(), operand)

    def test_a_test_of_truth_is_left_alone_and_a_comparison_with_the_same_value_is_converted(self) -> None:
        oracle = RowOracle()
        wrong, outcomes = [], {"same": 0, "refused": 0}
        for column in ("NEW.g", "NEW.i"):
            for operand in ("NEW.g", "NEW.i", "NEW.nc", "NEW.x", "NEW.g COLLATE NOCASE", "5", "'5'"):
                for operator in ("IS", "IS NOT", "IS NOT DISTINCT FROM", "IS DISTINCT FROM"):
                    for right in self.TESTS + self.ORDINARY:
                        for form in self.FORMS[:2] if column == "NEW.i" else self.FORMS[2:]:
                            test = f"{operand} {operator} " + form.format(r=right.format(c=column))
                            # next to a comparison the rewrite changes, the whole expression is printed again
                            outcome = oracle.judge(test if "5" in operand else f"NEW.g = 5 AND {test}")
                            if outcome in outcomes:
                                outcomes[outcome] += 1
                            elif outcome != "invalid":
                                wrong.append(outcome)
        self.assertEqual(wrong[:3], [])
        self.assertGreater(outcomes["same"], 1000)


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

    def test_a_list_of_row_values_is_compared_by_the_affinities_of_its_last_row(self) -> None:
        """The engine turns ``(a, b) IN ((1, 2), (x, 2))`` into a compound select and compares every row by the affinity
        of the LAST row's elements (a column of that row decides for the rows before it), not by that of its own; the
        rewrite as ``(a, b) = (1, 2) OR (a, b) = (x, 2)`` compares each by its own. Where a row has an element with an
        affinity of its own (a column, a CAST) the list is refused; a list of values without one is rewritten."""
        oracle = RowOracle()
        pairs = (("5", "'a'"), ("'7.0'", "NULL"), ("'5'", "5.5"))
        own = ("NEW.x", "NEW.i", "NEW.g", "NEW.nc", "CAST(8 AS INTEGER)", "CAST('8' AS TEXT)", "CAST(8 AS NUMERIC)", "CAST(NEW.x AS TEXT)", "1 + 1", "'7'")
        different, outcomes = [], collections.Counter()
        for row in ("(NEW.g, NEW.i)", "(NEW.nc, NEW.x)", "(NEW.x, 5)"):
            for n, (first, second) in enumerate(pairs):
                for element in own:
                    for m, lists in enumerate((
                        f"(({first}, {second}), ({element}, {second}))",
                        f"(({first}, {second}), ({second}, {element}))",
                        f"(({element}, {first}), ({first}, {second}))",
                        f"(({first}, {second}), ({first}, {first}), ({element}, {second}))",
                    )):
                        outcome = oracle.judge(f"{row} {'NOT ' if (n + m) % 2 else ''}IN {lists}")
                        kind = outcome if outcome in ("same", "refused", "invalid") else "different"
                        outcomes[kind] += 1
                        if kind == "different":
                            different.append(outcome)
        self.assertEqual(different[:3], [])
        self.assertGreater(outcomes["same"], 40)
        self.assertGreater(outcomes["refused"], 100)
        # a subquery as an element of the list: refused where the engine takes it (3.40 does not parse it: invalid)
        try:
            sqlite3.connect(":memory:").execute("SELECT (1, 2) IN ((SELECT 1, 2))")
            engine_takes_it = True
        except sqlite3.Error:
            engine_takes_it = False
        self.assertEqual(oracle.judge("(NEW.g, NEW.i) IN ((SELECT 1, 2))"), "refused" if engine_takes_it else "invalid")
        # lists of values that have no affinity of their own are rewritten, not refused
        for expression in ("(NEW.g, NEW.i) IN ((5, 7), ('5', NULL))", "(NEW.i, NEW.g) NOT IN ((1 + 1, '5'), (-1, 'a'))", "(NEW.nc, NEW.x) IN ((5, 7))"):
            self.assertEqual(oracle.judge(expression), "same", expression)

    def test_a_real_operand_compared_with_a_values_or_a_row_list_is_exact_or_refused(self) -> None:
        """The engine converts the text of a number above 2**53 to the integer for ``r = '9007199254740993'`` and for a
        list, and to the float for the rows of a VALUES (which is what a list of row values is): the others are rewritten,
        a REAL operand is refused there."""
        oracle = NumericOracle()
        operands = ("NEW.r", "NEW.n", "NEW.g", "NEW.x", "(NEW.r, 5)", "(NEW.n, 5)", "(NEW.g, NEW.r)", "(NEW.x, NEW.n)")
        different, outcomes = [], {}
        for operand in operands:
            width = 2 if operand.startswith("(") else 1
            for negation in ("", "NOT "):
                for number in ("'9007199254740993'", "9007199254740993", "'9007199254740992'", "5", "'5'", "'1e3'", "-0.0", "'0x10'"):
                    row = f"({number}, {number})" if width == 2 else number
                    for values in (f"(VALUES ({number}))" if width == 1 else f"(VALUES {row})", f"({row})", f"({row}, {row})", f"(VALUES {row}, {row})"):
                        expression = f"{operand} {negation}IN {values}"
                        outcome = oracle.judge(expression)
                        outcomes.setdefault(outcome if outcome in ("same", "refused", "invalid") else "different", []).append(expression)
                        if outcome not in ("same", "refused", "invalid"):
                            different.append(outcome)
        self.assertEqual(different[:3], [])
        self.assertGreater(len(outcomes["same"]), 200)
        # what is refused involves a REAL operand and a VALUES or a row value, and nothing else
        for expression in outcomes["refused"]:
            self.assertIn("NEW.r", expression.split(" IN ")[0])


class CastTests(unittest.TestCase):
    """The parser reads the type of a CAST as SQLite does (any run of names, quoted names, a size in parentheses; the value
    is any expression, comparisons and bit operators included) and the rewrite writes it back as it was."""

    TYPES = (
        "TEXT", "INTEGER", '"select"', '"INT"', '"my type"', "UNSIGNED BIG INT", "VARCHAR(10)", "DECIMAL(10, 5)", '"VARCHAR"(10)',
        "DOUBLE PRECISION", "NATIVE CHARACTER(70)", "[blob]", "`REAL`", "x y z", "BLOB", "NUMERIC",
    )
    VALUES = (
        "NEW.g", "NEW.i", "1.5", "1 = 1", "NEW.i = 1", "NEW.i & 1 = 1", "NEW.i IN (1, 2)", "NEW.i BETWEEN 1 AND 5", "(NEW.i)",
        "NEW.g || 'x'", "NEW.i IS NOT NULL", "NEW.g LIKE '5%'", "NOT NEW.i", "NEW.i + 1 < 3", "(NEW.i, 1) = (1, 1)", "CASE WHEN NEW.i = 1 THEN 1 END",
    )

    def test_a_cast_of_any_type_and_value_is_read_and_written_back_as_the_engine_reads_it(self) -> None:
        oracle = RowOracle()
        compared = collections.Counter()
        for kind in self.TYPES:
            for value in self.VALUES:
                for other in ("NEW.i", "NEW.g", "NEW.nc"):
                    expression = f"CAST({value} AS {kind}) = {other}"
                    outcome = oracle.judge(expression)
                    compared["invalid" if outcome == "invalid" else "judged"] += 1
                    if outcome not in ("same", "invalid"):  # nothing in the grid is ambiguous or unresolved
                        self.fail(f"{expression}: {outcome}")
        self.assertGreater(compared["judged"], 400)  # most of the grid is valid SQL


class RewrittenGroupingTests(unittest.TestCase):
    """The rewrite copies an operand into a new operator (a CASE base into ``base = value``, the operand of a BETWEEN into
    ``>=`` and ``<=``): printed as the tree says, ``CASE NOT x WHEN FALSE`` became ``NOT x = FALSE``, which SQLite groups
    as ``NOT (x = FALSE)``. The text of every rewrite is printed with the parentheses the grouping of SQLite needs."""

    LOOSE = (
        "NOT NEW.rt", "NOT NEW.i", "NEW.g = NEW.i", "NEW.i IS NEW.g", "NEW.g < NEW.i", "NEW.i AND NEW.g", "NEW.i OR NEW.g",
        "NEW.g IS NOT NEW.i", "NEW.i NOT IN (1, 2)", "NEW.g IS NULL", "NEW.i LIKE '5'", "NEW.g <> NEW.nc", "NEW.i != 5",
        "NEW.i BETWEEN 1 AND 5", "NEW.g || NEW.i", "NEW.i + NEW.g", "NEW.i & NEW.g", "-NEW.i", "NEW.nc COLLATE NOCASE",
        "NEW.i ISNULL", "NEW.g NOTNULL", "NEW.i IS NOT DISTINCT FROM NEW.g",
    )
    VALUES = ("FALSE", "1", "'1'", "NEW.i", "NEW.g", "NEW.nc", "NULL", "5.0")

    def test_a_loose_operand_copied_into_a_new_operator_keeps_its_grouping(self) -> None:
        oracle = RowOracle()
        different, judged = [], 0
        for operand in self.LOOSE:
            forms = [f"CASE {operand} WHEN {value} THEN 1 ELSE 0 END" for value in self.VALUES]
            forms += [f"CASE {value} WHEN {operand} THEN 1 ELSE 0 END" for value in self.VALUES]
            forms += [f"{operand} BETWEEN {value} AND {value}" for value in self.VALUES]
            forms += [f"{operand} NOT BETWEEN {value} AND 9" for value in self.VALUES]
            forms += [f"{operand} IN ({value}, 1)" for value in self.VALUES]
            forms += [f"({operand}, 1) = ({value}, 1)" for value in self.VALUES]
            forms += [f"({operand}, 1) < ({value}, 2)" for value in self.VALUES]
            # a rewritten operand that is inside another rewritten comparison is printed, and parsed again, in between
            forms += [f"NEW.rt = CASE {operand} WHEN {value} THEN 1 WHEN NEW.rt THEN 1e3 END" for value in self.VALUES]
            forms += [f"NEW.g = iif({operand} BETWEEN {value} AND 9, NEW.nc, 1)" for value in self.VALUES]
            for form in forms:
                outcome = oracle.judge(form)
                judged += outcome != "invalid"
                if outcome not in ("same", "refused", "invalid"):
                    different.append(outcome)
        self.assertEqual(different[:3], [])
        self.assertGreater(judged, 800)


class RowCollationTests(unittest.TestCase):
    """The comparison of two rows is a value with no collation; the comparisons of the pairs it is rewritten as would have
    the explicit COLLATE of an operand (the engine hands it to the expression around), so a COLLATE inside a row is
    refused where a column of the row is rewritten, and exact where it is not."""

    ROWS = (
        "(NEW.i, NEW.g COLLATE NOCASE) <> (1, 'A')", "(NEW.i, (NEW.g) COLLATE NOCASE) <> ('5', NEW.nc COLLATE RTRIM)",
        "(NEW.g COLLATE NOCASE, NEW.i) = ('A', 5)", "(NEW.i, NEW.g) < (5, NEW.nc COLLATE NOCASE)",
        "(NEW.i, 1) IN ((5, 1), (1, 1 COLLATE NOCASE))", "(NEW.g COLLATE NOCASE, NEW.i) NOT IN (('a', 5))",
        "(1, 2 COLLATE NOCASE) = (1, 2)", "(NEW.i, NEW.x) IS (5, NEW.x COLLATE RTRIM)",
    )
    AROUND = (
        "NEW.g <= printf('%s', {r})", "printf('%s|%s', NEW.i, {r}) >= NEW.g", "NEW.nc < ({r} || '')", "NEW.g BETWEEN 'a' AND printf('%s', {r})",
        "CASE WHEN {r} THEN NEW.g ELSE NEW.nc END = 'A'", "coalesce({r}, NEW.g) = 'a'", "NEW.x = iif({r}, NEW.g, NEW.nc)",
    )

    def test_a_collate_in_a_row_does_not_reach_the_expression_around_it(self) -> None:
        oracle = RowOracle()
        different, refused, same = [], 0, 0
        for row in self.ROWS:
            for around in self.AROUND:
                outcome = oracle.judge(around.format(r=row))
                if outcome == "refused":
                    refused += 1
                elif outcome == "same":
                    same += 1
                elif outcome != "invalid":
                    different.append(outcome)
        self.assertEqual(different[:3], [])
        self.assertGreater(refused, 20)
        self.assertGreater(same, 0)


class ExplicitCollationTests(unittest.TestCase):
    """The explicit COLLATE of an operand decides the comparison, whether or not the rewrite replaces the operand: the
    integer literal in ``rt = 5 COLLATE NOCASE`` becomes the text '5', and keeps the collation (RTRIM of ``rt`` would
    have made '5 ' equal to it)."""

    OPERATORS = ("=", "<", "IS NOT", "IS NOT DISTINCT FROM")
    LITERALS = ("5", "-5", "'5'", "5.0", "'5 '", "NULL")
    WRAPS = ("{x} COLLATE {c}", "({x} COLLATE {c})", "CAST({x} AS TEXT) COLLATE {c}")

    def test_a_literal_the_rewrite_converts_keeps_its_collate(self) -> None:
        oracle = RowOracle()
        different, judged = [], 0
        for column in ("NEW.rt", "NEW.nc", "NEW.g", "NEW.i"):
            for operator in self.OPERATORS:
                for literal in self.LITERALS:
                    for wrap in self.WRAPS:
                        for collation in ("NOCASE", "RTRIM", "BINARY"):
                            operand = wrap.format(x=literal, c=collation)
                            for expression in (
                                f"{column} {operator} {operand}",
                                f"{operand} {operator} {column}",
                                # the collation of a comparison is that of its operands: the value is compared by it outside
                                f"({column} {operator} {operand}) || 'A' = '1a'",
                                f"({operand} {operator} {column}) || 'A' IN ('1a', '0a')",
                            ):
                                outcome = oracle.judge(expression)
                                judged += outcome != "invalid"
                                if outcome not in ("same", "refused", "invalid"):
                                    different.append(outcome)
        self.assertEqual(different[:3], [])
        self.assertGreater(judged, 1000)


class BetweenCollationTests(unittest.TestCase):
    """``x BETWEEN lo AND hi`` is one value for the expression around it, with the collation of ``x`` only; rewritten as the
    ``AND`` of two comparisons it would have the explicit COLLATE of a bound as well, which decides the comparison of the
    value of ``iif`` or ``coalesce`` over it."""

    BETWEENS = (
        "NEW.x {n}BETWEEN ((NEW.rt) COLLATE RTRIM) AND 5", "NEW.x {n}BETWEEN 1 AND (NEW.rt COLLATE NOCASE)",
        "(NEW.x COLLATE NOCASE) {n}BETWEEN NEW.rt AND NEW.g", "NEW.i {n}BETWEEN 1 AND '5' COLLATE RTRIM",
        "NEW.g {n}BETWEEN NEW.nc AND NEW.rt COLLATE BINARY", "NEW.i {n}BETWEEN NEW.x AND (NEW.nc COLLATE RTRIM)",
        "NEW.g {n}BETWEEN 'a' COLLATE NOCASE AND 9", "NEW.i {n}BETWEEN 0 AND '5' COLLATE NOCASE", "NEW.g {n}BETWEEN 'A' COLLATE RTRIM AND NEW.nc",
    )
    AROUND = (
        "iif({b}, NEW.rt, NEW.g) {n2}BETWEEN '5' AND NEW.x", "iif({b}, NEW.rt, NEW.nc) = 'A '", "coalesce({b}, NEW.rt) < NEW.nc",
        "iif({b}, NEW.rt, NEW.g) IN ('5', NEW.nc)", "printf('%s', NEW.rt) = iif({b}, NEW.rt, NEW.nc)", "({b}) = NEW.rt",
        "({b}) || 'A' IN ('1a', '0a')", "({b}) || 'A' = '1A'",
    )

    def test_a_collate_of_a_bound_does_not_reach_the_expression_around_the_between(self) -> None:
        oracle = RowOracle()
        different, refused = [], 0
        for between in self.BETWEENS:
            for negation in ("", "NOT "):
                for around in self.AROUND:
                    for n2 in ("", "NOT "):
                        outcome = oracle.judge(around.format(b=between.format(n=negation), n2=n2))
                        refused += outcome == "refused"
                        if outcome not in ("same", "refused", "invalid"):
                            different.append(outcome)
        self.assertEqual(different[:3], [])
        self.assertGreater(refused, 0)


class UnaryChainTests(unittest.TestCase):
    """A chain of prefix operators is printed so that it reads back as the same chain: sqlglot prints ``~ ~ b`` as ``~~b``,
    which its own tokenizer reads as the operator LIKE of PostgreSQL (the fifth review: ``- ~ ~ b = a`` was a ParseError of
    the rewrite, not a refusal), and ``- -b`` as it is, as ``--b`` would be a comment."""

    PREFIXES = ("-", "+", "~", "NOT", "- -", "~ ~", "- ~ ~", "~ - ~", "+ ~ ~", "NOT ~ ~", "~ ~ ~", "- + -")

    def test_every_chain_of_prefix_operators_is_evaluated_as_the_original_is_or_refused(self) -> None:
        oracle = RowOracle()
        different, judged = [], 0
        for prefix in self.PREFIXES:
            for operand in ("NEW.g", "NEW.i", "NEW.x"):
                for expression in (
                    f"{prefix} {operand} = NEW.g",
                    f"NEW.g = {prefix} {operand}",
                    f"{prefix} {operand} < 5",
                    f"CASE WHEN {prefix} {operand} IS NULL THEN 1 ELSE {prefix} {operand} = 3 END",
                ):
                    try:
                        outcome = oracle.judge(expression)
                    except sqlglot_errors.ParseError as error:  # the rewrite printed what it cannot read back
                        outcome = f"{expression}: {str(error).splitlines()[0]}"
                    judged += outcome != "invalid"
                    if outcome not in ("same", "refused", "invalid"):
                        different.append(outcome)
        self.assertEqual(different[:3], [])
        self.assertGreater(judged, 100)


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

    def test_chains_of_three_operators_are_evaluated_as_the_original_is_or_refused(self) -> None:
        """The guard reads the tree of sqlglot, which adds parentheses of its own where it groups otherwise than the text
        does: three operators in a row, each with an operand of its own, include the groupings that a pair cannot show
        (``a = x NOT BETWEEN l AND h IS 1``)."""
        rng = random.Random("three-operators")
        oracle = RowOracle()
        left = ("NEW.g", "NEW.i", "NEW.nc", "NEW.x")
        operands = ("NEW.x", "NEW.i", "NEW.g", "'5'", "5", "NULL")
        different, outcomes = [], collections.Counter()
        for _ in range(4000):
            tails = []
            for _ in range(3):
                operand = rng.choice(operands)
                # the operator and its operand, or the operator and a NOT in front of its operand
                tails.append(rng.choice(self.tails(operand) + [f"{op} NOT {operand}" for op in self.BINARY]))
            outcome = oracle.judge(f"{rng.choice(left)} {' '.join(tails)}")
            outcomes[outcome if outcome in ("same", "refused", "invalid") else "different"] += 1
            if outcome not in ("same", "refused", "invalid"):
                different.append(outcome)
        self.assertEqual(different[:5], [])
        self.assertGreater(outcomes["same"], 3 * outcomes["refused"])

    def test_a_not_in_front_of_the_right_operand_is_read_as_the_engine_reads_it(self) -> None:
        """``f = NOT d`` is valid and ``NOT`` takes, as its operand, everything to its right that binds tighter than it
        (``f = NOT d = 5`` is ``f = NOT (d = 5)``), in sqlglot's tree too: such a NOT is not a misgrouping, whatever comes
        after it (the operand it has is checked where it stands)."""
        oracle = RowOracle()
        different, outcomes = [], collections.Counter()
        for operator in self.BINARY:
            for left in ("NEW.g", "NEW.i", "NEW.nc"):
                plain = oracle.judge(f"{left} {operator} NOT NEW.x")
                self.assertIn(plain, ("same", "invalid"), f"{left} {operator} NOT NEW.x")
                for tail in self.tails("NEW.i") + self.tails("'5'"):
                    outcome = oracle.judge(f"{left} {operator} NOT NEW.x {tail}")
                    outcomes[outcome if outcome in ("same", "refused", "invalid") else "different"] += 1
                    if outcome not in ("same", "refused", "invalid"):
                        different.append(outcome)
        self.assertEqual(different[:5], [])
        self.assertGreater(outcomes["same"], 4 * outcomes["refused"])

    def test_the_bounds_of_a_between_may_hold_the_operators_of_the_engine(self) -> None:
        """SQLite reads ``x BETWEEN a IS b AND c`` with ``a IS b`` as the low bound; sqlglot reads ``IS`` there as a name:
        a tree that has no operator for it, which the table cannot place (refused, not rewritten)."""
        oracle = RowOracle()
        different, refused, same = [], 0, 0
        for negation in ("", "NOT "):
            for low in self.tails("NEW.i"):
                for high in ("AND NEW.g", "AND NEW.i + 1"):
                    for left in ("NEW.g", "NEW.i", "NEW.x"):
                        outcome = oracle.judge(f"{left} {negation}BETWEEN NEW.x {low} {high}")
                        sign = oracle.judge(f"{left} {negation}BETWEEN NEW.x IS -1 {high}")
                        if sign not in ("same", "refused", "invalid"):
                            different.append(sign)
                        refused += outcome == "refused"
                        same += outcome == "same"
                        if outcome not in ("same", "refused", "invalid"):
                            different.append(outcome)
        self.assertEqual(different[:3], [])
        self.assertGreater(refused, 100)
        self.assertGreater(same, 100)


if __name__ == "__main__":
    unittest.main()

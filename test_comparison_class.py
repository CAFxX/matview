#!/usr/bin/env python3
"""The comparison class of a MariaDB expression (`matview.dialects.comparison_class`).

Contract: for an expression or subquery output the classifier returns every class the value
may have (integer, exact decimal, approximate real, string, temporal); anything it cannot work
out is every class. It may over-approximate (the caller then refuses a view it could have
maintained) but must never leave out the class the server gives, because the caller admits a
view whose classes cannot meet (MariaDB answers `SUM(x) IN (subquery of the same class)` wrongly).

Oracle: the SERVER. Each generated expression or query is sent to MariaDB and the protocol type
of its result column is read back (`cursor.description`); the classifier, which sees only the SQL
text and the declared column types, must contain it, and the refusal built on it must fire for
every aggregate/subquery pair whose result classes are the same number class on the server
(`ComparisonClassServerOracleTests`). The space is schema-aware: every column type, every
operator and function family against every column type, CASE / COALESCE / IF / CAST, aliases,
derived tables, CTEs (with column lists), set operations, scalar subqueries, aggregates (seeded
random queries up to depth 3 on top of the exhaustive family cross product). Where the classifier
is wrong the fix is a wider answer, never a narrower one; where it answers "every class" too
often the precision bounds fail. Run natively on MariaDB 10.11, 11.8 and 12.3.

The offline tests pin the shapes the review of PR 395 found wrong and the shapes that must stay
precise so that views MariaDB answers correctly keep their maintenance.
"""

from __future__ import annotations

import contextlib
import itertools
import multiprocessing
import os
import queue
import random
import unittest
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, FrozenSet, Iterator, List, Optional, Sequence, Tuple

import sqlglot.errors

from matview.dialects.comparison_class import ANY_CLASS, NUMERIC_CLASSES, ComparisonClass, ComparisonClasses
from matview.dialects.mysql import refuse_mariadb_aggregate_left_sides
from matview.sql_frontend import parse_sql_ast
from matview_sync import Dialect, UnsupportedMaterializedViewError

INT, DEC, REAL, STR, TEMPORAL = (
    ComparisonClass.INT, ComparisonClass.DECIMAL, ComparisonClass.REAL, ComparisonClass.STRING, ComparisonClass.TEMPORAL,
)

# name -> declared type: one column per type the grammar knows. Both tables have them all (x is the
# outer query's, v the subquery's) next to an INT key `id`.
COLUMNS: Dict[str, str] = {
    "ti": "TINYINT", "si": "SMALLINT", "i": "INT", "bi": "BIGINT", "bu": "BIGINT UNSIGNED", "dm": "DECIMAL(10,2)",
    "d0": "DECIMAL(10,0)", "fl": "FLOAT", "db": "DOUBLE", "ch": "CHAR(5)", "vc": "VARCHAR(10)", "tx": "TEXT",
    "vb": "VARBINARY(8)", "dt": "DATE", "tm": "TIME", "tm3": "TIME(3)", "dtm": "DATETIME", "dtm6": "DATETIME(6)",
    "ts": "TIMESTAMP", "yr": "YEAR", "bt": "BIT(5)", "en": "ENUM('a','b')", "js": "JSON", "ip": "INET6",
}
TABLES = ("v", "x")
DDLS = [f"CREATE TABLE {t} (id INT PRIMARY KEY, " + ", ".join(f"{n} {d}" for n, d in COLUMNS.items()) + ")" for t in TABLES]


def column_type(table: str, column: str) -> Optional[str]:
    if table not in TABLES:
        return None
    return "INT" if column == "id" else COLUMNS.get(column)


def classify_output(sql: str) -> FrozenSet[ComparisonClass]:
    root = parse_sql_ast(sql, dialect=Dialect.MYSQL)
    return ComparisonClasses(root, column_type, frozenset()).of_output(root)


# ---------------------------------------------------------------------------------------------
# The grammar (schema-aware, seeded). Productions produce the SQL text of one scalar expression or
# of a query with one output column.

LITERALS = (
    "1", "-3", "18446744073709551615", "1.5", "0.0", "1e0", "'a'", "'12'", "'1.5'", "NULL", "DATE '2020-01-02'",
    "TIME '10:11:12'",
)
BINARY_OPERATORS = ("+", "-", "*", "/", "%", "DIV", "&", "|", "^", "<<", ">>", "=", "<")
UNARY_FUNCTIONS = (
    "ABS({})", "ROUND({})", "ROUND({}, 1)", "FLOOR({})", "CEIL({})", "TRUNCATE({}, 1)", "SIGN({})", "LENGTH({})",
    "CHAR_LENGTH({})", "YEAR({})", "MONTH({})", "DAY({})", "DAYOFWEEK({})", "HOUR({})", "MINUTE({})", "SECOND({})",
    "QUARTER({})", "WEEK({})", "ASCII({})", "ORD({})", "UPPER({})", "LOWER({})", "TRIM({})", "REVERSE({})",
    "HEX({})", "MD5({})", "LEFT({}, 2)", "REPEAT({}, 2)", "SUBSTRING({}, 1, 2)", "BIT_COUNT({})", "EXP({})",
    "SQRT({})", "LN({})", "UNIX_TIMESTAMP({})", "DATE({})", "TIME({})", "TO_DAYS({})", "CRC32({})", "-({})", "~({})",
    "NOT ({})", "({}) IS NULL", "DATE_FORMAT({}, '%Y')", "REPLACE({}, 'a', 'b')", "SHA2({}, 256)",
)
BINARY_FUNCTIONS = (
    "CONCAT({}, {})", "CONCAT_WS(',', {}, {})", "IFNULL({}, {})", "NULLIF({}, {})", "COALESCE({}, {}, 1)",
    "GREATEST({}, {})", "LEAST({}, {})", "IF(1 > 0, {}, {})", "CASE WHEN 1 > 0 THEN {} ELSE {} END",
    "CASE WHEN 1 > 0 THEN {} WHEN 2 > 1 THEN {} END", "CASE WHEN 1 > 0 THEN {} WHEN 2 > 1 THEN 1 ELSE {} END",
    "DATEDIFF({}, {})", "LOCATE({}, {})", "INSTR({}, {})", "POW({}, {})", "COALESCE(NULL, {}, {})",
)
CAST_TYPES = (
    "SIGNED", "UNSIGNED", "DECIMAL(10,2)", "DOUBLE", "FLOAT", "CHAR", "BINARY", "DATE", "DATETIME", "TIME", "JSON",
)
AGGREGATES = (
    "SUM({})", "AVG({})", "MIN({})", "MAX({})", "COUNT({})", "COUNT(DISTINCT {})", "SUM(DISTINCT {})",
    "AVG(DISTINCT {})", "BIT_OR({})", "BIT_AND({})", "BIT_XOR({})", "STDDEV({})", "STDDEV_SAMP({})", "VARIANCE({})",
    "VAR_SAMP({})", "GROUP_CONCAT({})", "JSON_ARRAYAGG({})", "SUM({}) OVER ()", "MAX({}) OVER (PARTITION BY v.i)",
)
QUERY_FORMS = (
    "plain", "derived", "derived_star", "cte", "cte_list", "cte_list_star", "union", "derived_union",
    "cte_union_list", "join",
)


class Grammar:
    """Draws scalar expressions and whole queries from the productions above."""

    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)

    def leaf(self) -> str:
        if self.rng.random() < 0.75:
            return f"v.{self.rng.choice(list(COLUMNS))}"
        return self.rng.choice(LITERALS)

    def scalar(self, depth: int, aggregates: bool = True) -> str:
        """An expression of at most ``depth`` nested productions (aggregates not inside aggregates)."""
        if depth == 0:
            return self.leaf()
        kind = self.rng.choice(("binary", "binary", "unary", "function2", "cast", "aggregate", "subquery", "leaf"))

        def inner() -> str:
            return self.scalar(depth - 1, aggregates)

        if kind == "binary":
            return f"({inner()} {self.rng.choice(BINARY_OPERATORS)} {inner()})"
        if kind == "unary":
            return self.rng.choice(UNARY_FUNCTIONS).format(inner())
        if kind == "function2":
            return self.rng.choice(BINARY_FUNCTIONS).format(inner(), inner(), inner())
        if kind == "cast":
            return f"CAST({inner()} AS {self.rng.choice(CAST_TYPES)})"
        if kind == "aggregate" and aggregates:
            return self.rng.choice(AGGREGATES).format(self.scalar(depth - 1, False))
        if kind == "subquery":
            wrapper = self.rng.choice(("MAX({})", "MIN({})", "SUM({})", "{}"))
            return f"(SELECT {wrapper.format(self.scalar(depth - 1, False))} FROM v)"
        return self.leaf()

    def projections(self, count: int, depth: int, names: Sequence[str]) -> List[str]:
        return [f"{self.scalar(self.rng.randrange(depth + 1))} AS {names[i]}" for i in range(count)]

    def query(self, depth: int = 2) -> str:
        """A query with one output column: plain, derived table, CTE (with or without a column list), set
        operation, or a mix, reading one of several named outputs."""
        rng = self.rng
        form = rng.choice(QUERY_FORMS)
        names = ("a", "b", "c")
        count = rng.randrange(1, 4)
        picked = rng.randrange(count)
        listed = list(reversed(names[:count]))  # a column list names the outputs by position, whatever the aliases
        inner = f"SELECT {', '.join(self.projections(count, depth, names))} FROM v"
        other = f"SELECT {', '.join(self.projections(count, depth, names))} FROM v"
        operator = rng.choice(("UNION", "UNION ALL", "INTERSECT", "EXCEPT"))
        if form == "plain":
            return f"SELECT {self.scalar(depth)} FROM v"
        if form == "derived":
            return f"SELECT t.{names[picked]} FROM ({inner}) AS t"
        if form == "derived_star":
            return f"SELECT t.a FROM (SELECT v.*, {self.scalar(depth)} AS a FROM v) AS t"
        if form == "cte":
            return f"WITH t AS ({inner}) SELECT t.{names[picked]} FROM t"
        if form == "cte_list":
            return f"WITH t({', '.join(listed)}) AS ({inner}) SELECT t.{listed[picked]} FROM t"
        if form == "cte_list_star":  # the star takes the first positions of the list
            starred = [f"c{i}" for i in range(len(COLUMNS) + 1)] + ["last"]
            return f"WITH t({', '.join(starred)}) AS (SELECT v.*, {self.scalar(depth)} FROM v) SELECT t.{rng.choice(starred)} FROM t"
        if form == "union":
            return f"SELECT {self.scalar(depth)} FROM v {operator} SELECT {self.scalar(depth)} FROM v"
        if form == "derived_union":
            return f"SELECT t.{names[picked]} FROM ({inner} {operator} {other}) AS t"
        if form == "cte_union_list":
            return f"WITH t({', '.join(listed)}) AS ({inner} {operator} {other}) SELECT t.{listed[picked]} FROM t"
        first, second = (f"SELECT {self.scalar(depth, False)} AS a FROM v" for _ in range(2))
        return f"SELECT {rng.choice(('t1', 't2'))}.a FROM ({first}) AS t1 JOIN ({second}) AS t2 ON 1 = 1"


def exhaustive_flat_expressions() -> Iterator[str]:
    """Every operator over every pair of columns, every function over every column, every aggregate over
    every column, every CAST, and each of them against each literal: the family cross product."""
    columns = [f"v.{name}" for name in COLUMNS]
    operands = columns + list(LITERALS)
    # (INET6 is rejected by nearly every operator and function, so it only meets a few partners.)
    pairs = [(a, b) for a, b in itertools.product(columns, columns) if "v.ip" not in (a, b)]
    pairs += [(a, b) for a in ("v.i", "v.vc", "v.dm", "v.ip") for b in ("v.ip",) if a != b] + [("v.ip", "v.i")]
    for left, right in pairs:
        for operator in BINARY_OPERATORS:
            yield f"({left} {operator} {right})"
        for function in BINARY_FUNCTIONS:
            yield function.format(left, right, right)
    for literal, column in itertools.product(LITERALS, columns):
        for operator in BINARY_OPERATORS:
            yield f"({column} {operator} {literal})"
            yield f"({literal} {operator} {column})"
        for function in BINARY_FUNCTIONS:
            yield function.format(literal, column, column)
            yield function.format(column, literal, literal)
    for operand, family in itertools.product(operands, (*UNARY_FUNCTIONS, *AGGREGATES)):
        yield family.format(operand)
    for operand, cast_type in itertools.product(operands, CAST_TYPES):
        yield f"CAST({operand} AS {cast_type})"


# ---------------------------------------------------------------------------------------------
# The server's answer: the class of the protocol type of a result column (MySQL type codes).

_PROTOCOL_CLASS: Dict[int, ComparisonClass] = {
    **dict.fromkeys((0, 246), DEC),
    **dict.fromkeys((1, 2, 3, 8, 9, 13, 16), INT),  # (YEAR and BIT compare as integers)
    **dict.fromkeys((4, 5), REAL),
    **dict.fromkeys((7, 10, 11, 12, 14), TEMPORAL),
    **dict.fromkeys((15, 245, 247, 248, 249, 250, 251, 252, 253, 254), STR),
}  # 6 (NULL) and 255 (geometry) have no class


def server_classes(cur: Any, expressions: Sequence[str]) -> Optional[List[Optional[ComparisonClass]]]:
    """The class of each expression's result column, or None where the server rejects the batch."""
    try:
        cur.execute(f"SELECT {', '.join(expressions)} FROM v LIMIT 0")
    except Exception:  # noqa: BLE001  the server rejects an expression that is not valid SQL (a type error, say)
        return None
    return [_PROTOCOL_CLASS.get(column[1]) for column in cur.description]


def accepted_expressions(cur: Any, expressions: Sequence[str]) -> Iterator[Tuple[str, Optional[ComparisonClass]]]:
    """(expression, class) for every expression the server accepts, bisecting a rejected batch."""
    if not expressions:
        return
    classes = server_classes(cur, expressions)
    if classes is not None:
        yield from zip(expressions, classes)
    elif len(expressions) > 1:
        middle = len(expressions) // 2
        yield from accepted_expressions(cur, expressions[:middle])
        yield from accepted_expressions(cur, expressions[middle:])


def accepted_queries(cur: Any, queries: Sequence[str]) -> Iterator[Tuple[str, Optional[ComparisonClass]]]:
    for sql in queries:
        try:
            cur.execute(sql)
        except Exception:  # noqa: BLE001  the server rejects it (a type error, an unsupported form)
            continue
        yield sql, _PROTOCOL_CLASS.get(cur.description[0][1])


@contextlib.contextmanager
def connections(parsed: urllib.parse.ParseResult, database: str, count: int = 4) -> Iterator[Callable[..., List[Any]]]:
    """``ask(function, items)``: ``list(function(cursor, item))`` for each item, over ``count`` connections
    (each its own session, so the statements overlap on the server)."""
    import pymysql

    opened = [
        pymysql.connect(
            host=parsed.hostname or "127.0.0.1", port=parsed.port or 3306, user=parsed.username or "root",
            password=parsed.password or "", autocommit=True, database=database,
        )
        for _ in range(count)
    ]
    idle: "queue.Queue[Any]" = queue.Queue()
    for conn in opened:
        conn.cursor().execute("SET SESSION sql_mode = ''")
        idle.put(conn.cursor())

    def one(function: Callable[[Any, Any], Iterator[Any]], item: Any) -> List[Any]:
        cur = idle.get()
        try:
            return list(function(cur, item))
        finally:
            idle.put(cur)

    try:
        with ThreadPoolExecutor(count) as pool:
            yield lambda function, items: list(pool.map(lambda item: one(function, item), items))
    finally:
        for conn in opened:
            conn.close()


def _in_parallel(function: Callable[[Any], Any], chunks: Sequence[Any]) -> List[Any]:
    """``function`` over each chunk, in forked workers where the platform has them (pure CPU work)."""
    if "fork" not in multiprocessing.get_all_start_methods() or len(chunks) < 2:
        return [function(chunk) for chunk in chunks]
    with multiprocessing.get_context("fork").Pool(min(4, os.cpu_count() or 1)) as pool:
        return pool.map(function, chunks)


def _chunks(items: Sequence[Any], count: int = 8) -> List[Sequence[Any]]:
    return [items[i::count] for i in range(count)]


# What the classifier says against what the server says (one chunk of (query, server class)).


def _soundness_of_chunk(chunk: Sequence[Tuple[str, Optional[ComparisonClass]]]) -> Tuple[int, int, int, List[str]]:
    """(parsed, answered with one class, not parsed by the front end, unsound answers)."""
    parsed = precise = unparsed = 0
    wrong: List[str] = []
    for sql, server in chunk:
        try:
            classes = classify_output(sql)
        except sqlglot.errors.ParseError:  # the front end rejects it before any class matters
            unparsed += 1
            continue
        parsed += 1
        precise += len(classes) == 1
        if server is not None and classes and server not in classes:  # (NULL, an empty set, has nothing to contradict)
            wrong.append(f"{sql}: server {server.name}, classifier {sorted(c.name for c in classes)}")
    return parsed, precise, unparsed, wrong


# The decision built on the classes: an aggregate left side against a subquery.
LEFT_SIDES = (
    *(f"{aggregate}(x.{column})" for aggregate in ("SUM", "AVG") for column in COLUMNS if column not in ("js", "ip")),
    "STDDEV(x.i)", "VARIANCE(x.dm)", "BIT_OR(x.i)", "BIT_AND(x.bu)", "STDDEV_SAMP(x.db)", "VAR_POP(x.tm)",
)
OPERATORS = ("IN", "NOT IN", "= ANY", "<> ALL")


def _view(left: str, operator: str, subquery: str) -> str:
    return f"SELECT x.id FROM x GROUP BY x.id HAVING {left} {operator} ({subquery})"


def _refused(view: str) -> Optional[bool]:
    """Whether the view is refused for its subquery predicate (None: the front end does not parse it)."""
    try:
        refuse_mariadb_aggregate_left_sides(view, frozenset(), column_type)
    except UnsupportedMaterializedViewError:
        return True
    except sqlglot.errors.ParseError:
        return None
    return False


def _decisions_of_chunk(chunk: Sequence[Tuple[str, str, Optional[ComparisonClass], Optional[ComparisonClass]]]) -> Tuple[int, List[str]]:
    """(pairs of equal numeric server classes, those the refusal let through)."""
    required = 0
    missed: List[str] = []
    for left, subquery, left_class, subquery_class in chunk:
        if left_class is None or left_class != subquery_class or left_class not in NUMERIC_CLASSES:
            continue
        operator = OPERATORS[len(subquery) % len(OPERATORS)]  # (all four, deterministically spread)
        view = _view(left, operator, subquery)
        refused = _refused(view)
        if refused is None:
            continue
        required += 1
        if not refused:
            missed.append(f"{view}: both {left_class.name} on the server, not refused")
    return required, missed


class ComparisonClassOfflineTests(unittest.TestCase):
    """The answers pinned by hand, each measured on the server by the oracle tests below."""

    EXACT = (
        # N1: a temporal value in decimal arithmetic is exact (an integer only for a scale-0 decimal), not a real.
        ("SELECT v.tm + 0.0 FROM v", {INT, DEC}),
        ("SELECT v.dt * 1.0 FROM v", {INT, DEC}),
        ("SELECT v.tm - v.dm FROM v", {INT, DEC}),
        ("SELECT v.tm + 1e0 FROM v", {REAL}),
        ("SELECT v.tm + 1 FROM v", {INT, DEC}),  # fractional seconds give a decimal
        ("SELECT -v.tm FROM v", {INT, DEC}),
        ("SELECT v.yr - 2000 FROM v", {INT}),
        ("SELECT v.bt + 0 FROM v", {INT}),
        ("SELECT v.i + v.en FROM v", {INT, REAL}),  # an ENUM is its index, or text read as a double
        # A string (or NULL) in arithmetic is a double, however many.
        ("SELECT v.vc + 1 FROM v", {REAL}),
        ("SELECT v.vc + v.ch FROM v", {REAL}),
        ("SELECT v.vc + 0.0 FROM v", {REAL}),
        ("SELECT -v.vc FROM v", {REAL}),
        ("SELECT v.i + NULL FROM v", {REAL}),
        ("SELECT NULL + v.i FROM v", {REAL}),
        ("SELECT NULL + v.vc FROM v", {REAL}),
        # A division is a decimal or a double, never an integer.
        ("SELECT v.i / v.i FROM v", {DEC}),
        ("SELECT v.bt / 2 FROM v", {DEC}),
        # The functions that over-refused views master maintained exactly.
        ("SELECT LENGTH(v.vc) FROM v", {INT}),
        ("SELECT YEAR(v.dt) FROM v", {INT}),
        ("SELECT v.bt FROM v", {INT}),
        ("SELECT v.yr FROM v", {INT}),
        ("SELECT CONCAT(v.i, '') FROM v", {STR}),
        ("SELECT UPPER(v.vc) FROM v", {STR}),
        ("SELECT ABS(v.i) FROM v", {INT}),
        ("SELECT ABS(v.dm) FROM v", {DEC}),
        ("SELECT ROUND(v.db, 1) FROM v", {REAL}),
        ("SELECT GROUP_CONCAT(v.i) FROM v", {STR}),
        ("SELECT JSON_ARRAYAGG(v.i) FROM v", {STR}),
        # Aggregates.
        ("SELECT SUM(v.i) FROM v", {DEC}),
        ("SELECT SUM(v.fl) FROM v", {REAL}),  # a float sum is approximate
        ("SELECT AVG(v.fl) FROM v", {REAL}),
        ("SELECT SUM(v.vc) FROM v", {REAL}),
        ("SELECT SUM(v.tm) FROM v", {DEC}),  # a sum of times is an exact decimal, not a double
        ("SELECT AVG(v.dt) FROM v", {DEC}),
        ("SELECT STDDEV(v.i) FROM v", {REAL}),
        ("SELECT BIT_OR(v.i) FROM v", {INT}),
        ("SELECT MAX(v.dm) FROM v", {DEC}),
        # CASE: every arm counts, the ELSE too; an unsigned 64-bit integer beside a signed one is a decimal.
        ("SELECT CASE WHEN v.i > 1 THEN v.i ELSE v.dm END FROM v", {DEC}),
        ("SELECT CASE WHEN v.i > 1 THEN v.i ELSE v.db END FROM v", {REAL}),
        ("SELECT CASE WHEN v.i > 1 THEN v.i ELSE v.vc END FROM v", {STR}),
        ("SELECT CASE WHEN v.i > 1 THEN v.i END FROM v", {INT}),
        ("SELECT CASE WHEN v.i > 1 THEN v.i ELSE v.i END FROM v", {INT}),
        ("SELECT CASE WHEN v.i > 1 THEN v.i ELSE v.bu END FROM v", {INT, DEC, STR}),
        ("SELECT CASE WHEN v.i > 1 THEN BIT_OR(v.i) ELSE v.i END FROM v", {INT, DEC, STR}),  # BIT_OR is unsigned
        ("SELECT GREATEST(v.i, v.vc) FROM v", {STR, REAL}),
        # An output column is found by position and name, not by the first projection.
        ("SELECT t.b FROM (SELECT v.i AS a, v.dm AS b FROM v) AS t", {DEC}),
        ("SELECT t.a FROM (SELECT v.i AS a, v.dm AS b FROM v) AS t", {INT}),
        ("SELECT t.c FROM (SELECT v.i AS a, v.vc AS b, v.dm AS c FROM v) AS t", {DEC}),
        # N2: a column list renames the outputs by position, in a CTE and in a derived table.
        ("WITH t(g, hd) AS (SELECT v.dm AS hd, v.i AS g FROM v) SELECT t.g FROM t", {DEC}),
        ("WITH t(g, hd) AS (SELECT v.dm AS hd, v.i AS g FROM v) SELECT t.hd FROM t", {INT}),
        ("WITH t(p, q) AS (SELECT v.i, v.dm FROM v UNION SELECT v.dm, v.i FROM v) SELECT t.p FROM t", {DEC}),
        ("SELECT t.p FROM (SELECT v.i, v.dm FROM v) AS t(p, q)", {INT}),
        ("SELECT t.q FROM (SELECT v.i, v.dm FROM v) AS t(p, q)", {DEC}),
        # Set operations take the wider class of their arms.
        ("SELECT v.i FROM v UNION SELECT v.dm FROM v", {DEC}),
        ("SELECT v.i FROM v UNION SELECT v.db FROM v", {REAL}),
    )
    WIDE = (
        # What cannot be read stays every class.
        "SELECT v.ip FROM v",  # a type sqlglot cannot parse (N3)
        "SELECT t.a FROM (SELECT v.*, v.i AS a FROM v) AS t",  # a star hides the positions
        "SELECT t.a FROM (SELECT * FROM v) AS t",
        "WITH t(a, b) AS (SELECT v.*, v.dm FROM v) SELECT t.b FROM t",  # the star takes the first positions
        "SELECT UNKNOWN_FUNCTION(v.i) FROM v",
        "SELECT w.i FROM w",  # an unknown table
        "SELECT v.i FROM v UNION SELECT v.tm FROM v",  # a temporal beside another kind
    )

    def test_exact_answers(self) -> None:
        for sql, expected in self.EXACT:
            with self.subTest(sql=sql):
                self.assertEqual(classify_output(sql), frozenset(expected))

    def test_what_cannot_be_read_is_every_class(self) -> None:
        for sql in self.WIDE:
            with self.subTest(sql=sql):
                self.assertEqual(classify_output(sql), ANY_CLASS)

    def test_arithmetic_on_what_cannot_be_read_is_a_number(self) -> None:
        for sql in ("SELECT v.ip + 0 FROM v", "SELECT v.i + w.i FROM v JOIN w ON 1"):
            with self.subTest(sql=sql):
                self.assertEqual(classify_output(sql), NUMERIC_CLASSES)

    def test_a_declared_type_that_does_not_parse_is_every_class(self) -> None:
        root = parse_sql_ast("SELECT v.x FROM v", dialect=Dialect.MYSQL)
        for declared in ("INET6", "INET4", "POINT", "GEOMETRY", "SOMETHING NEW(1)"):
            with self.subTest(declared=declared):
                self.assertEqual(ComparisonClasses(root, lambda t, c: declared, frozenset()).of_output(root), ANY_CLASS)


class MariaDBRefusalDecisionTests(unittest.TestCase):
    """The refusal of `SUM(x) IN (subquery)` and its kin, on the shapes the review found, offline."""

    REFUSED = (
        # N1: a time or date in decimal arithmetic is a decimal, as SUM and AVG of integers are.
        ("SUM(x.i)", "NOT IN", "SELECT v.tm + 0.0 FROM v"),
        ("SUM(x.i)", "IN", "SELECT v.tm + 0.0 FROM v"),
        ("AVG(x.i)", "NOT IN", "SELECT v.tm * 1.0 FROM v"),
        ("SUM(x.i)", "= ANY", "SELECT v.dt + 0.0 FROM v"),
        # SUM and AVG of a time or date are decimals too.
        ("SUM(x.tm)", "NOT IN", "SELECT v.dm + 0 FROM v"),
        ("AVG(x.dt)", "<> ALL", "SELECT v.i + 0.0 FROM v"),
        ("SUM(x.i)", "IN", "SELECT SUM(v.tm) FROM v GROUP BY v.id"),
        # N2: the CTE's column list says which output is which.
        ("SUM(x.i)", "IN", "WITH t(g, hd) AS (SELECT v.dm + 0 AS hd, v.i AS g FROM v) SELECT t.g FROM t"),
        ("SUM(x.i)", "NOT IN", "SELECT t.p FROM (SELECT v.dm, v.i FROM v) AS t(p, q)"),
        # What it did before: a decimal column, a float against a float sum.
        ("SUM(x.i)", "IN", "SELECT v.dm FROM v"),
        ("SUM(x.fl)", "IN", "SELECT v.db FROM v"),
        ("BIT_OR(x.i)", "NOT IN", "SELECT v.i FROM v"),
        ("SUM(x.i)", "IN", "SELECT CASE WHEN v.i > 1 THEN v.i ELSE v.dm END FROM v"),
        # What cannot be read is refused (INET6 does not parse as a type; the remedy is the same).
        ("SUM(x.i)", "IN", "SELECT v.ip FROM v"),
        ("SUM(x.ip)", "IN", "SELECT v.dm FROM v"),
        ("MIN(x.ip)", "IN", "SELECT v.ip FROM v"),  # N3: the refusal, not a parse error of the type
    )
    MAINTAINED = (
        # Different classes: master maintained these exactly and so must we (they over-refused before).
        ("SUM(x.i)", "IN", "SELECT CONCAT(v.i, '') FROM v"),
        ("SUM(x.i)", "IN", "SELECT v.yr - 2000 FROM v"),
        ("SUM(x.i)", "<> ALL", "SELECT v.bt FROM v"),
        ("SUM(x.i)", "<> ALL", "SELECT ABS(v.i) FROM v"),
        ("SUM(x.i)", "= ANY", "SELECT LENGTH(v.vc) FROM v"),
        ("AVG(x.i)", "IN", "SELECT v.bt + 0 FROM v"),
        ("SUM(x.i)", "IN", "SELECT UPPER(v.vc) FROM v"),
        ("SUM(x.i)", "IN", "SELECT v.tm FROM v"),
        ("SUM(x.tm)", "NOT IN", "SELECT v.i + 0 FROM v"),
        ("SUM(x.i)", "IN", "WITH t(g, hd) AS (SELECT v.dm + 0 AS hd, v.i AS g FROM v) SELECT t.hd FROM t"),
        ("SUM(x.i)", "IN", "SELECT t.q FROM (SELECT v.dm, v.i FROM v) AS t(p, q)"),
        ("GROUP_CONCAT(x.i)", "IN", "SELECT v.dm FROM v"),
        ("JSON_ARRAYAGG(x.i)", "NOT IN", "SELECT v.i FROM v"),
        ("SUM(x.i)", "IN", "SELECT v.fl FROM v"),
        ("SUM(DISTINCT x.i)", "IN", "SELECT v.dm FROM v"),  # a DISTINCT argument is answered correctly
        ("SUM(x.i) + 0", "IN", "SELECT v.dm FROM v"),  # so is a wrapped left side
    )

    def test_refusals(self) -> None:
        for left, operator, subquery in self.REFUSED:
            view = _view(left, operator, subquery)
            with self.subTest(view=view):
                with self.assertRaisesRegex(UnsupportedMaterializedViewError, "derived table"):
                    refuse_mariadb_aggregate_left_sides(view, frozenset(), column_type)

    def test_maintained(self) -> None:
        for left, operator, subquery in self.MAINTAINED:
            view = _view(left, operator, subquery)
            with self.subTest(view=view):
                refuse_mariadb_aggregate_left_sides(view, frozenset(), column_type)


@unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN is not set; native MariaDB test only")
class ComparisonClassServerOracleTests(unittest.TestCase):
    """The classifier, and the refusal built on it, against the server's own result types."""

    SEED = 20261207
    RANDOM_QUERIES = 2500
    BATCH = 400
    SUBQUERIES_PER_LEFT_SIDE = 220

    flat: List[Tuple[str, Optional[ComparisonClass]]]
    random_queries: List[Tuple[str, Optional[ComparisonClass]]]
    left_classes: Dict[str, Optional[ComparisonClass]]

    @classmethod
    def setUpClass(cls) -> None:
        import pymysql

        parsed = urllib.parse.urlparse(os.environ["MYSQL_DSN"])
        conn = pymysql.connect(
            host=parsed.hostname or "127.0.0.1", port=parsed.port or 3306, user=parsed.username or "root",
            password=parsed.password or "", autocommit=True,
        )
        cur = conn.cursor()
        database = f"matview_cc_{os.getpid()}"
        try:
            cur.execute("SELECT VERSION()")
            if "mariadb" not in str(cur.fetchone()[0]).lower():
                raise unittest.SkipTest("the classifier models MariaDB")
            cur.execute(f"CREATE DATABASE {database}")
            cur.execute(f"USE {database}")
            cur.execute("SET SESSION sql_mode = ''")  # (aggregates beside plain columns are fine)
            for ddl in DDLS:
                cur.execute(ddl)
            expressions = list(exhaustive_flat_expressions())
            # Asked over several connections: the server's time per statement dominates.
            with connections(parsed, database) as ask:
                batches = [expressions[i:i + cls.BATCH] for i in range(0, len(expressions), cls.BATCH)]
                flat_results = ask(accepted_expressions, batches)
                cls.flat = [(f"SELECT {e} FROM v", c) for part in flat_results for e, c in part]
                grammar = Grammar(cls.SEED)
                queries = [grammar.query(depth=3) for _ in range(cls.RANDOM_QUERIES)]
                cls.random_queries = [each for part in ask(accepted_queries, _chunks(queries, 16)) for each in part]
            on_v = dict(accepted_expressions(cur, [left.replace("x.", "v.") for left in LEFT_SIDES]))
            cls.left_classes = {left: on_v.get(left.replace("x.", "v.")) for left in LEFT_SIDES}
        finally:
            cur.execute(f"DROP DATABASE IF EXISTS {database}")
            conn.close()

    def test_flat_expressions_over_every_family_and_type(self) -> None:
        results = _in_parallel(_soundness_of_chunk, _chunks(self.flat))
        parsed, precise, unparsed = (sum(r[i] for r in results) for i in range(3))
        wrong = [w for r in results for w in r[3]]
        self.assertEqual(wrong[:20], [], f"{len(wrong)} of {parsed} accepted expressions have a class the classifier leaves out")
        self.assertGreater(parsed, 30000)
        self.assertEqual(unparsed, 0)
        self.assertGreater(precise / parsed, 0.5, "the classifier answers 'every class' too often to be of use")

    def test_random_queries_with_derived_tables_ctes_and_set_operations(self) -> None:
        results = _in_parallel(_soundness_of_chunk, _chunks(self.random_queries))
        parsed, precise, unparsed = (sum(r[i] for r in results) for i in range(3))
        wrong = [w for r in results for w in r[3]]
        self.assertEqual(wrong[:10], [], f"{len(wrong)} of {parsed}")
        self.assertGreater(parsed, self.RANDOM_QUERIES // 2)
        self.assertLess(unparsed, parsed // 100)
        self.assertGreater(precise / parsed, 0.4, "the classifier answers 'every class' too often to be of use")

    def test_refusal_fires_wherever_the_server_gives_both_sides_the_same_number_class(self) -> None:
        """MariaDB answers the predicate wrongly exactly when the aggregate and the subquery have the same
        numeric class (measured natively in test_query_ast_materialization): the refusal must cover each
        such pair, which the server's own result types say."""
        subqueries = self.flat[:: max(1, len(self.flat) // self.SUBQUERIES_PER_LEFT_SIDE)] + self.random_queries[::5]
        chunks = [
            [(left, subquery, self.left_classes[left], server) for subquery, server in subqueries[i::4]]
            for left in LEFT_SIDES
            for i in range(4)
        ]
        results = _in_parallel(_decisions_of_chunk, chunks)
        required = sum(r[0] for r in results)
        missed = [m for r in results for m in r[1]]
        self.assertEqual(missed[:10], [], f"{len(missed)} of {required}")
        self.assertGreater(required, 1000, "too few same-class pairs: the property would be vacuous")


if __name__ == "__main__":
    unittest.main()

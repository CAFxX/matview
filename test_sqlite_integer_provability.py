#!/usr/bin/env python3
"""SQLite: SUM/AVG/TOTAL over an argument that is provably an INTEGER registers by default.

SQLite adds floating-point values in the plan's row order, so a SUM over REAL values is refused by default
(FLOAT_PLAN_DEPENDENT_REFUSED). An argument that is an integer in every row (an integer-only CASE, a
comparison, LENGTH, COUNT, a rowid, a column derived from those through a subquery or CTE, a STRICT INTEGER
column read through a `main.` qualifier) has an exact, order-independent sum: refusing it is a false refusal.

The oracle is the original view run on the same database: after the initial population and after every
INSERT/UPDATE/DELETE and a rollback, the maintained table equals it exactly (values and storage classes).
"""

from __future__ import annotations

import sqlite3
import unittest
from collections import Counter
from typing import Any, List, Optional, Sequence, Tuple

from matview import Dialect, MaterializedViewManager, generate_materialized_view, parse_table_schema
from matview.diagnostics import FLOAT_PLAN_DEPENDENT_REFUSED, DiagnosedRefusal
from matview.engines import UnsupportedMaterializedViewError

STRICT_OK = sqlite3.sqlite_version_info >= (3, 37, 0)


def _strict_enforces_generated_column_types() -> bool:
    """Whether this SQLite refuses a REAL that is not a whole number in a STRICT table's INTEGER generated column.

    Older libraries (3.46.1) stored it unchecked, newer ones (3.53.1, 3.54.1) raise IntegrityError on the INSERT, so
    the generated-column tests below must not seed such a value there. Probed, not keyed on the version number."""
    if not STRICT_OK:
        return False
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE p (w REAL, f INTEGER AS (w * 2)) STRICT")
        conn.execute("INSERT INTO p (w) VALUES (2.25)")
    except sqlite3.IntegrityError:
        return True
    finally:
        conn.close()
    return False


STRICT_ENFORCES_GENERATED = _strict_enforces_generated_column_types()

PLAIN = "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, v INTEGER, w REAL, s TEXT)"
STRICT = "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, v INTEGER, w REAL, s TEXT) STRICT"
NO_ALIAS = "CREATE TABLE t (id INT PRIMARY KEY, g TEXT, v INTEGER, w REAL, s TEXT)"
NO_ROWID = "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, v INTEGER, w REAL, s TEXT) WITHOUT ROWID"
SEED_INT = (
    "INSERT INTO t (id, g, v, w, s) VALUES (1, 'a', 1, 2, 'xx'), (2, 'a', 2, 3, 'yyy'), (3, 'b', NULL, NULL, NULL),"
    " (4, 'b', 5, 7, ''), (5, 'c', 9007199254740993, 9, 'zzzz')"
)
MUTATIONS_INT = (
    "INSERT INTO t (id, g, v, w, s) VALUES (6, 'a', 7, 4, 'q'), (7, 'd', NULL, NULL, 'r')",
    "UPDATE t SET v = NULL, s = 'longer text' WHERE id = 2",
    "UPDATE t SET g = 'b', v = 4, w = 1 WHERE id = 1",
    "DELETE FROM t WHERE id = 6",
    "DELETE FROM t WHERE g = 'c'",
)
SEED = (
    "INSERT INTO t (id, g, v, w, s) VALUES (1, 'a', 1, 0.5, 'xx'), (2, 'a', 2, 1.5, 'yyy'), (3, 'b', NULL, NULL, NULL),"
    " (4, 'b', 5, 2.25, ''), (5, 'c', 9007199254740993, 1e16, 'zzzz')"
)
MUTATIONS = (
    "INSERT INTO t (id, g, v, w, s) VALUES (6, 'a', 7, 3.5, 'q'), (7, 'd', NULL, NULL, 'r')",
    "UPDATE t SET v = NULL, s = 'longer text' WHERE id = 2",
    "UPDATE t SET g = 'b', v = 4, w = 0.25 WHERE id = 1",
    "DELETE FROM t WHERE id = 6",
    "DELETE FROM t WHERE g = 'c'",
)


def _cell(value: Any) -> Tuple[Any, ...]:
    if isinstance(value, float):
        return ("float", value.hex() if value == value else "nan")
    return (type(value).__name__, value)


def _rows(conn: sqlite3.Connection, sql: str) -> Counter[Tuple[Any, ...]]:
    return Counter(tuple(_cell(c) for c in row) for row in conn.execute(sql).fetchall())


def _register(conn: sqlite3.Connection, select: str, **kw: Any) -> Any:
    return MaterializedViewManager(conn, dialect=Dialect.SQLITE).register_view(
        f"CREATE VIEW mv AS {select}", **kw
    )


def _refusal(conn: sqlite3.Connection, select: str) -> Optional[DiagnosedRefusal]:
    try:
        _register(conn, select)
    except DiagnosedRefusal as exc:
        return exc
    return None


class IntegerProvabilityBase(unittest.TestCase):
    def conn(self, ddl: str, *extra_ddl: str, seed: str = "") -> sqlite3.Connection:
        c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        c.execute(ddl)
        for statement in extra_ddl:
            c.execute(statement)
        c.execute(seed or SEED)
        c.commit()
        return c

    def assert_registers_and_equals_live_view(
        self, ddl: str, select: str, mutations: Sequence[str] = MUTATIONS, seed: str = ""
    ) -> None:
        conn = self.conn(ddl, seed=seed)
        try:
            plan = _register(conn, select)
        except Exception as exc:  # a refusal (DiagnosedRefusal, UnsupportedMaterializedViewError) or a raw engine error
            self.fail(f"not registered: {select}: {type(exc).__name__}: {exc}")

        def check(stage: str) -> None:
            self.assertEqual(_rows(conn, f"SELECT * FROM {plan.db_view_name}"), _rows(conn, select), stage)

        check("initial population")
        for statement in mutations:
            conn.execute(statement)
            conn.commit()
            check(statement)
        conn.execute("INSERT INTO t (id, g, v, w, s) VALUES (90, 'a', 11, 9, 'rolled back')")
        conn.execute("UPDATE t SET v = 99 WHERE id = 4")
        conn.rollback()
        check("rollback")

    # 1e308 + 1e308 - 1e308 is inf or 1e308 depending on the order the plan reads the rows (an index changes it).
    SEED_REAL = "INSERT INTO t (id, g, v, w, s) VALUES (1, 'a', 1, 1e308, 'x'), (3, 'a', 2, 1e308, 'y')"

    WRITES = ("INSERT INTO t (id, g, v, w, s) VALUES (2, 'a', 3, -1e308, 'z')", "CREATE INDEX ix ON t (g, w DESC)")

    def assert_refused_or_exact(self, select: str, setup: Any = None, seed: str = "", writes: Sequence[str] = WRITES) -> None:
        """Refusing the view is right, and so is an exact result through a write and a plan change; a registered
        view that diverges from the live view (a REAL column read as an integer: its sum depends on the plan) is the
        bug. ``setup`` prepares the connection (application functions) before registration; a registration that
        fails for any other reason is a refusal."""
        conn = self.conn(PLAIN, seed=seed or self.SEED_REAL)
        if setup is not None:
            setup(conn)
        try:
            plan = _register(conn, select)
        except Exception:
            return
        for statement in writes:
            conn.execute(statement)
            conn.commit()
        self.assertEqual(_rows(conn, f"SELECT * FROM {plan.db_view_name}"), _rows(conn, select), select)

    def assert_refused_as_float(self, ddl: str, select: str, seed: str = "") -> None:
        refusal = _refusal(self.conn(ddl, seed=seed), select)
        self.assertIsNotNone(refusal, select)
        assert refusal is not None
        self.assertEqual(refusal.diagnostic.code, FLOAT_PLAN_DEPENDENT_REFUSED, select)


PROVABLE_SELECTS: List[Tuple[str, str]] = [
    ("integer-only CASE", "SELECT g, SUM(CASE WHEN v > 1 THEN 1 ELSE 0 END) AS n FROM t GROUP BY g"),
    ("CASE without ELSE", "SELECT g, SUM(CASE WHEN v IS NULL THEN 1 END) AS n, TOTAL(CASE WHEN g = 'a' THEN 2 END) AS m FROM t GROUP BY g"),
    ("CASE with a NULL result", "SELECT g, SUM(CASE WHEN v > 1 THEN NULL ELSE 1 END) AS n FROM t GROUP BY g"),
    ("nested CASE", "SELECT g, AVG(CASE WHEN v > 1 THEN CASE WHEN v > 4 THEN 3 ELSE -2 END ELSE NULL END) AS a FROM t GROUP BY g"),
    ("comparison", "SELECT g, SUM(v > 1) AS n, SUM(s LIKE 'y%') AS m, SUM(w IS NULL) AS k FROM t GROUP BY g"),
    ("LENGTH", "SELECT g, SUM(LENGTH(s)) AS n, TOTAL(LENGTH(s)) AS m FROM t GROUP BY g"),
    ("INSTR/UNICODE", "SELECT g, SUM(INSTR(s, 'y')) AS n, SUM(UNICODE(s)) AS m FROM t GROUP BY g"),
    ("COALESCE of integers", "SELECT g, SUM(COALESCE(LENGTH(s), 0)) AS n FROM t GROUP BY g"),
    ("rowid alias", "SELECT g, SUM(id) AS n, AVG(id) AS a FROM t GROUP BY g"),
    ("implicit rowid", "SELECT g, SUM(rowid) AS n FROM t GROUP BY g"),
    ("qualified implicit rowid", "SELECT x.g, SUM(x._rowid_) AS n FROM t AS x GROUP BY x.g"),
    ("COUNT in a derived table", "SELECT SUM(c) AS n FROM (SELECT g, COUNT(*) AS c FROM t GROUP BY g)"),
    ("COUNT in a CTE", "WITH x AS (SELECT g, COUNT(v) AS c FROM t GROUP BY g) SELECT SUM(c) AS n, AVG(c) AS a FROM x"),
    ("derived CASE through two levels", "SELECT SUM(k) AS n FROM (SELECT j AS k FROM (SELECT CASE WHEN v > 1 THEN 1 ELSE 0 END AS j FROM t))"),
    ("UNION ALL of integers", "SELECT SUM(c) AS n FROM (SELECT COUNT(*) AS c FROM t UNION ALL SELECT LENGTH(s) FROM t)"),
]


class TestProvablyIntegerArgumentsRegister(IntegerProvabilityBase):
    def test_provably_integer_arguments_register_and_equal_the_live_view(self) -> None:
        for label, select in PROVABLE_SELECTS:
            for ddl in (PLAIN,) + ((STRICT,) if STRICT_OK else ()):
                with self.subTest(label=label, strict=ddl is STRICT):
                    if label == "implicit rowid" or label == "qualified implicit rowid":
                        if ddl is STRICT:
                            continue
                    self.assert_registers_and_equals_live_view(ddl, select)

    def test_strict_table_with_schema_qualifier_keeps_its_integer_typing(self) -> None:
        if not STRICT_OK:
            self.skipTest("STRICT tables need SQLite >= 3.37")
        for qualifier in ("main.t", "MAIN.t", "main.t AS x", "main.t AS x JOIN main.t AS y ON y.id = x.id"):
            select = f"SELECT {'x.' if ' x' in qualifier else ''}g, SUM({'x.' if ' x' in qualifier else ''}v) AS s FROM {qualifier} GROUP BY 1"
            with self.subTest(qualifier=qualifier):
                self.assert_registers_and_equals_live_view(STRICT, select)



def _generated_data(strict: str) -> Tuple[str, Tuple[str, ...]]:
    """(seed, mutations) for GENERATED_DDL, whose ``f`` is ``w * 2`` in an INTEGER column: a STRICT table that
    enforces generated-column types only stores a whole-number ``w * 2`` (2.25 -> 2.5, 0.25 -> 0.5)."""
    if strict and STRICT_ENFORCES_GENERATED:
        return SEED.replace("2.25", "2.5"), tuple(m.replace("w = 0.25", "w = 0.5") for m in MUTATIONS)
    return SEED, MUTATIONS


GENERATED_DDL = (
    "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, v INTEGER, w REAL, s TEXT, "
    "n INTEGER AS (LENGTH(s)), m INTEGER GENERATED ALWAYS AS (CASE WHEN v > 1 THEN 1 ELSE 0 END) STORED, "
    "q INTEGER AS (n + 1), r INTEGER AS (n), rr REAL AS (m), f INTEGER AS (w * 2), x TEXT AS (CAST(LENGTH(s) AS TEXT))){strict}"
)


class TestGeneratedColumns(IntegerProvabilityBase):
    def test_generated_column_is_an_integer_when_its_expression_is(self) -> None:
        for strict in ("", " STRICT") if STRICT_OK else ("",):
            for select in (
                "SELECT g, SUM(m) AS b, AVG(m) AS c FROM t GROUP BY g",
                "SELECT g, TOTAL(m) AS a FROM t GROUP BY g",
            ):
                with self.subTest(strict=strict, select=select):
                    seed, mutations = _generated_data(strict)
                    self.assert_registers_and_equals_live_view(
                        GENERATED_DDL.format(strict=strict), select, mutations, seed)

    def test_generated_column_with_an_unprovable_expression_or_another_affinity_is_refused(self) -> None:
        for strict in ("", " STRICT") if STRICT_OK else ("",):
            # n and r call LENGTH: a generated column's stored expression is rendered by sqlglot, which renames
            # application functions (char_length -> LENGTH), so no call in it is trusted by name
            for column in ("q", "f", "x", "rr", "n", "r"):
                with self.subTest(strict=strict, column=column):
                    self.assert_refused_as_float(
                        GENERATED_DDL.format(strict=strict), f"SELECT g, SUM({column}) AS a FROM t GROUP BY g",
                        _generated_data(strict)[0],
                    )

REMEDY_SELECTS = [
    "SELECT g, SUM(v) AS n FROM t GROUP BY g",
    "SELECT g, SUM(w) AS n, AVG(v) AS a FROM t GROUP BY g",
    "SELECT SUM(DISTINCT v) AS n FROM t",
    "SELECT g, SUM(v) OVER (PARTITION BY g) AS n FROM t",
    "SELECT g, TOTAL(w) AS n FROM t GROUP BY g",
    "SELECT g, SUM(v + 1) AS n FROM t GROUP BY g",
    "SELECT g, SUM(v) FILTER (WHERE w > 1) AS n FROM t GROUP BY g",
    "SELECT g, SUM(v) AS n, SUM(w) AS m FROM t GROUP BY g",
    "SELECT g, SUM(v) AS n, SUM(v + 1) AS m FROM t GROUP BY g",
    "SELECT SUM(a) AS n FROM (SELECT g, SUM(v) AS a FROM t GROUP BY g)",
    "WITH x AS (SELECT g, v FROM t) SELECT g, AVG(v) AS a FROM x GROUP BY g",
]


class TestPrintedRemediesRegister(IntegerProvabilityBase):
    """Every remedy a SQLite float refusal prints is itself accepted, and they are ordered by fidelity."""

    def test_every_printed_remedy_registers_and_equals_the_live_view(self) -> None:
        for select in REMEDY_SELECTS:
            refusal = _refusal(self.conn(PLAIN), select)
            assert refusal is not None, select
            kinds = [r["kind"] for r in refusal.diagnostic.remedies]
            for remedy in refusal.diagnostic.remedies:
                with self.subTest(select=select, kind=remedy["kind"], replacement=remedy.get("replacement")):
                    if remedy["kind"] == "accept_limitation":
                        try:
                            _register(self.conn(PLAIN), select, accept_limitations=[remedy["code"]])
                        except ValueError as exc:
                            self.fail(f"printed remedy refused in turn: {remedy['code']}: {exc}")
                    elif remedy["kind"] == "rewrite":
                        self.assertIn("view_sql", remedy, "a rewrite of one call of several must say what remains")
                        self.assert_registers_and_equals_live_view(PLAIN, remedy["view_sql"])
                    elif STRICT_OK:
                        self.assertEqual(remedy["kind"], "schema_change")
                        # the remedy declares every offending column INTEGER: the data must fit
                        self.assert_registers_and_equals_live_view(
                            STRICT.replace("w REAL", "w INTEGER"), select, MUTATIONS_INT, SEED_INT
                        )
            # schema change (view unchanged), then definition rewrites, then the opt-ins that relax the guarantee
            rank = {"schema_change": 0, "rewrite": 1, "accept_limitation": 2}
            self.assertEqual(kinds, sorted(kinds, key=rank.__getitem__), select)
            if "schema_change" in kinds:
                self.assertEqual(kinds[0], "schema_change", select)


class TestUnprovableArgumentsStayRefused(IntegerProvabilityBase):
    def test_unprovable_arguments_are_still_refused_as_float(self) -> None:
        cases = [
            (PLAIN, "SELECT g, SUM(CASE WHEN v > 1 THEN v ELSE 0 END) AS n FROM t GROUP BY g"),
            (PLAIN, "SELECT g, SUM(CASE WHEN v > 1 THEN 1 ELSE 0.5 END) AS n FROM t GROUP BY g"),
            (PLAIN, "SELECT g, SUM(CASE WHEN v > 1 THEN 1.0 ELSE 0 END) AS n FROM t GROUP BY g"),
            (PLAIN, "SELECT g, SUM(CASE WHEN v > 1 THEN 1 ELSE w END) AS n FROM t GROUP BY g"),
            (PLAIN, "SELECT g, SUM(w) AS n FROM t GROUP BY g"),
            (PLAIN, "SELECT g, SUM(v) AS n FROM t GROUP BY g"),
            (PLAIN, "SELECT g, SUM(LENGTH(s) + 1) AS n FROM t GROUP BY g"),
            # ABS raises "integer overflow" on INT64_MIN in the trigger that evaluates it, not on a read
            (PLAIN, "SELECT g, SUM(ABS(id)) AS n FROM t GROUP BY g"),
            (PLAIN, "SELECT g, SUM(ABS(LENGTH(s))) AS n FROM t GROUP BY g"),
            (PLAIN, "SELECT SUM(a) AS n FROM (SELECT g, SUM(id) AS a FROM t GROUP BY g)"),
            (PLAIN, "SELECT g, SUM(COALESCE(LENGTH(s), w)) AS n FROM t GROUP BY g"),
            (NO_ALIAS, "SELECT g, SUM(id) AS n FROM t GROUP BY g"),
            (NO_ROWID, "SELECT g, SUM(id) AS n FROM t GROUP BY g"),
            (PLAIN, "SELECT SUM(a) AS n FROM (SELECT g, AVG(v) AS a FROM t GROUP BY g)"),
            (PLAIN, "SELECT SUM(a) AS n FROM (SELECT g, SUM(v) AS a FROM t GROUP BY g)"),
            (PLAIN, "SELECT SUM(a) AS n FROM (SELECT COUNT(*) AS a FROM t UNION ALL SELECT w FROM t)"),
            (PLAIN, "SELECT SUM(v) AS n FROM (SELECT * FROM t LIMIT 100)"),
            (PLAIN, "SELECT SUM(v) AS n FROM (SELECT * FROM t UNION ALL SELECT * FROM t)"),
            (PLAIN, "WITH RECURSIVE r AS (SELECT id AS a FROM t UNION SELECT a FROM r WHERE a < 0) SELECT SUM(a) AS n FROM r"),
        ]
        for ddl, select in cases:
            with self.subTest(select=select, ddl=ddl[:60]):
                self.assert_refused_as_float(ddl, select)


class TestLexicalCteScope(IntegerProvabilityBase):
    """A CTE name hides a table only where the CTE is visible: in the statement that declares it and below."""

    def test_cte_declared_in_a_nested_scope_does_not_hide_the_table_outside_it(self) -> None:
        for select in (
            "SELECT g, SUM(t.w) AS s FROM t WHERE EXISTS (WITH t AS (SELECT 1 AS w) SELECT 1 FROM t) GROUP BY g",
            "SELECT g, SUM(w) AS s, (WITH t AS (SELECT 1 AS w) SELECT w FROM t) AS k FROM t GROUP BY g",
            "SELECT g, SUM(w) AS s FROM t WHERE v IN (WITH t AS (SELECT 1 AS v) SELECT v FROM t) GROUP BY g",
            "SELECT g, SUM(w) AS s FROM t JOIN (WITH t AS (SELECT 1 AS q) SELECT q FROM t) AS d ON d.q = t.v GROUP BY g",
            # a sibling CTE of another name hides nothing
            "WITH a AS (SELECT 1 AS w) SELECT g, SUM(t.w) AS s FROM t GROUP BY g",
        ):
            with self.subTest(select=select):
                self.assert_refused_as_float(PLAIN, select)

    def test_a_cte_is_visible_to_every_cte_of_its_with_even_a_later_one(self) -> None:
        # SQLite resolves `t` inside `a` to the later CTE: a column of it is the integer literal
        self.assert_registers_and_equals_live_view(
            PLAIN,
            "WITH a AS (SELECT w FROM t), t AS (SELECT 1 AS w) SELECT SUM(a.w) AS n FROM a, main.t AS r",
        )

    def test_cte_visible_in_its_own_scope_still_resolves_to_the_cte(self) -> None:
        # the CTE `t` (not the table) is read here: its column is an integer, so the sum registers and is exact
        self.assert_registers_and_equals_live_view(
            PLAIN,
            "WITH c AS (SELECT g, LENGTH(s) AS x FROM t) SELECT g, SUM(x) AS n FROM c GROUP BY g",
        )
        self.assert_registers_and_equals_live_view(
            PLAIN,
            "SELECT g, SUM(c.x) AS n FROM (WITH c AS (SELECT g, LENGTH(s) AS x FROM t) SELECT g, x FROM c) AS c GROUP BY g",
        )

    def test_star_projecting_set_operation_body_does_not_hide_a_real_column(self) -> None:
        # a set operation is not inlined: the classifier reads the body, whose `t.*` lists the REAL column `w`
        # before the literal `1 AS w`, so the outer `w` is the REAL one
        for select in (
            "SELECT g, SUM(w) AS s FROM (SELECT t.*, 1 AS w FROM t UNION ALL SELECT t.*, 1 FROM t) GROUP BY g",
            "WITH c AS (SELECT t.*, 1 AS w FROM t UNION ALL SELECT t.*, 1 FROM t) SELECT g, SUM(w) AS s FROM c GROUP BY g",
        ):
            with self.subTest(select=select):
                self.assert_refused_as_float(PLAIN, select)

    @unittest.expectedFailure
    def test_star_projecting_cte_or_derived_table_inlined_with_a_repeated_name(self) -> None:
        """Known pre-existing divergence (master too, in the CTE / derived-table inlining, not the classifier):
        the outer `w` is the REAL column of `t.*`, the inlined view reads the literal. Recorded, not fixed here."""
        self.assert_refused_or_exact("WITH c AS (SELECT t.*, 1 AS w FROM t) SELECT g, SUM(w) AS s FROM c GROUP BY g")

    @unittest.expectedFailure
    def test_table_alias_shadowing_a_cte_name_is_read_as_the_table(self) -> None:
        """Known pre-existing divergence (master too, not a classifier matter): the population reads the CTE
        `c` where the live view reads the aliased table `t AS c`. Recorded, not fixed here."""
        self.assert_refused_or_exact(
            "WITH c AS (SELECT g, 1 AS w FROM t) SELECT c.g, SUM(c.w) AS s FROM t AS c GROUP BY c.g"
        )


class TestNameAndFunctionResolution(IntegerProvabilityBase):
    """Every name-based trust decision of the classifier is resolved the way SQLite resolves it: identifiers fold
    ASCII case only, a built-in replaced by an application function is not the built-in, and a keyword-like word is
    a literal only where no column has that name. All the views below sum a REAL column, so they stay refused."""

    def refused(self, conn: sqlite3.Connection, select: str) -> None:
        refusal = _refusal(conn, select)
        self.assertIsNotNone(refusal, select)
        assert refusal is not None
        self.assertEqual(refusal.diagnostic.code, FLOAT_PLAN_DEPENDENT_REFUSED, select)

    def test_a_cte_named_like_a_table_up_to_non_ascii_case_is_not_the_table(self) -> None:
        # SQLite folds ASCII case only: the CTE "Ä" and the table "ä" are different names.
        conn = self.conn(
            'CREATE TABLE "ä" (id INTEGER PRIMARY KEY, g TEXT, x REAL)',
            "CREATE TABLE t2 (g TEXT PRIMARY KEY)",
            seed="INSERT INTO t2 VALUES ('a')",
        )
        conn.execute('INSERT INTO "ä" VALUES (1, \'a\', 1e308), (3, \'a\', 1e308)')
        conn.commit()
        self.refused(
            conn,
            'WITH "Ä" AS (SELECT 1 AS x) SELECT "ä".g, SUM("ä".x) AS s FROM "ä" JOIN t2 ON t2.g = "ä".g GROUP BY "ä".g',
        )

    def test_tables_named_alike_up_to_non_ascii_case_keep_their_own_schemas(self) -> None:
        real = 'CREATE TABLE "ä" (id INTEGER PRIMARY KEY, g TEXT, x REAL)'
        strict = 'CREATE TABLE "Ä" (id INTEGER PRIMARY KEY, g TEXT, x INTEGER) STRICT'
        for ddls in ((real, strict), (strict, real)):
            with self.subTest(order=ddls[0][:16]):
                conn = self.conn(ddls[0], ddls[1], seed='INSERT INTO "ä" VALUES (1, \'a\', 1e308), (3, \'a\', 1e308)')
                self.refused(conn, 'SELECT g, SUM(x) AS s FROM "ä" GROUP BY g')

    def test_ascii_case_variants_of_a_cte_name_are_the_cte(self) -> None:
        self.assert_registers_and_equals_live_view(
            PLAIN, "WITH A AS (SELECT 1 AS w) SELECT SUM(a.w) AS n FROM a, main.t AS r"
        )

    def test_application_function_replacing_a_built_in_is_not_trusted(self) -> None:
        class MaxOfArgument:
            def __init__(self) -> None:
                self.best: Any = None

            def step(self, value: Any) -> None:
                self.best = value if self.best is None or (value is not None and value > self.best) else self.best

            def finalize(self) -> Any:
                return self.best

        scalars = [
            ("like", 2, "SELECT g, SUM(g LIKE w) AS s FROM t GROUP BY g"),
            ("glob", 2, "SELECT g, SUM(g GLOB w) AS s FROM t GROUP BY g"),
            ("regexp", 2, "SELECT g, SUM(g REGEXP w) AS s FROM t GROUP BY g"),
            ("length", 1, "SELECT g, SUM(LENGTH(w)) AS s FROM t GROUP BY g"),
            ("instr", 2, "SELECT g, SUM(INSTR(s, g)) AS n FROM t GROUP BY g"),
            ("unicode", 1, "SELECT g, SUM(UNICODE(s)) AS n FROM t GROUP BY g"),
            ("coalesce", 2, "SELECT g, SUM(COALESCE(v, 1)) AS n FROM t GROUP BY g"),
            ("ifnull", 2, "SELECT g, SUM(IFNULL(v, 1)) AS n FROM t GROUP BY g"),
            ("iif", 3, "SELECT g, SUM(IIF(v > 1, 1, 2)) AS n FROM t GROUP BY g"),
            ("nullif", 2, "SELECT g, SUM(NULLIF(1, v)) AS n FROM t GROUP BY g"),
            ("min", 2, "SELECT g, SUM(MIN(1, 2)) AS n FROM t GROUP BY g"),
            ("max", 2, "SELECT g, SUM(MAX(1, 2)) AS n FROM t GROUP BY g"),
        ]
        for name, narg, select in scalars:
            with self.subTest(function=name, arity=narg, select=select):
                conn = self.conn(PLAIN)
                conn.create_function(name, narg, lambda *a: 1.5, deterministic=True)
                self.refused(conn, select)
        aggregates = [
            ("count", 1, "SELECT SUM(c) AS s FROM (SELECT g, COUNT(w) AS c FROM t GROUP BY g)"),
            ("count", 1, "WITH x AS (SELECT g, COUNT(w) AS c FROM t GROUP BY g) SELECT SUM(c) AS s FROM x"),
            ("max", 1, "SELECT SUM(m) AS s FROM (SELECT g, MAX(w) AS m FROM t GROUP BY g)"),
        ]
        for name, narg, select in aggregates:
            with self.subTest(aggregate=name, select=select):
                conn = self.conn(PLAIN)
                conn.create_aggregate(name, narg, MaxOfArgument)
                self.refused(conn, select)

    def test_like_with_an_escape_clause_is_implemented_by_the_three_argument_function_and_not_provable(self) -> None:
        # like(y, x, z) can be replaced as well (a 3-argument replacement also breaks the engine's own catalog
        # queries, so the replacement itself cannot be exercised): the form is never trusted.
        self.refused(self.conn(PLAIN), "SELECT g, SUM(g LIKE w ESCAPE 'x') AS s FROM t GROUP BY g")

    def test_application_functions_that_replace_other_built_ins_do_not_block_the_view(self) -> None:
        select = "SELECT g, SUM(g LIKE 'a%') AS n, SUM(LENGTH(s)) AS m FROM t GROUP BY g"
        conn = self.conn(PLAIN)
        conn.create_function("upper", 1, lambda a: a, deterministic=True)  # replaces a built-in the view never calls
        conn.create_function("my_fn", 1, lambda a: a, deterministic=True)  # a name that is no built-in's
        try:
            plan = _register(conn, select)
        except Exception as exc:
            self.fail(f"not registered: {type(exc).__name__}: {exc}")
        self.assertEqual(_rows(conn, f"SELECT * FROM {plan.db_view_name}"), _rows(conn, select))

    def test_true_and_false_are_literals_only_where_no_column_has_that_name(self) -> None:
        ddl = 'CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, "true" REAL, "False" REAL, v INTEGER)'
        seed = "INSERT INTO t VALUES (1, 'a', 1e308, 1e308, 1), (3, 'a', 1e308, 1e308, 2)"
        for select in (
            "SELECT g, SUM(true) AS s FROM t GROUP BY g",
            "SELECT g, SUM(TRUE) AS s FROM t GROUP BY g",
            "SELECT g, SUM(false) AS s FROM t GROUP BY g",
            "SELECT g, SUM(CASE WHEN v > 1 THEN true ELSE 1 END) AS s FROM t GROUP BY g",
            "SELECT g, SUM(COALESCE(false, 1)) AS s FROM t GROUP BY g",
        ):
            with self.subTest(select=select):
                self.refused(self.conn(ddl, seed=seed), select)

    def test_true_and_false_stay_literals_when_a_column_is_named_otherwise(self) -> None:
        self.assert_registers_and_equals_live_view(
            PLAIN, "SELECT g, SUM(true) AS a, SUM(CASE WHEN v > 1 THEN FALSE ELSE true END) AS b FROM t GROUP BY g"
        )

    def test_a_column_list_renames_the_columns_of_a_cte_by_position(self) -> None:
        for select in (
            # b is the second column of the body (the REAL w), whichever name the body gives its columns; the
            # set operations keep the CTE from being inlined
            "WITH c(a, b) AS (SELECT 1 AS b, w AS a FROM t UNION ALL SELECT 2, w FROM t) SELECT SUM(b) AS s FROM c",
            "WITH c(a, b) AS (SELECT 1 AS b, w AS a FROM t UNION ALL SELECT 2, w FROM t) SELECT SUM(c.b) AS s FROM c",
            "WITH c(a, b) AS (SELECT 1 AS b, w AS a FROM t) SELECT SUM(b) AS s FROM c",
        ):
            with self.subTest(select=select):
                self.refused(self.conn(PLAIN), select)

    def test_true_and_false_are_columns_where_an_alias_or_a_column_list_names_them(self) -> None:
        for select in (
            'SELECT g, SUM(true) AS s FROM (SELECT g, w AS "true" FROM t UNION ALL SELECT g, w FROM t) GROUP BY g',
            'WITH c("false", g) AS (SELECT w, g FROM t UNION ALL SELECT w, g FROM t) SELECT g, SUM(false) AS s FROM c GROUP BY g',
        ):
            with self.subTest(select=select):
                self.refused(self.conn(PLAIN), select)

    def test_offline_generation_assumes_no_built_in_to_be_the_one_that_runs(self) -> None:
        # without a connection the function catalog is unknown: an application function may replace any built-in
        for select in (
            "SELECT g, SUM(LENGTH(s)) AS n FROM t GROUP BY g",
            "SELECT g, SUM(g LIKE 'a%') AS n FROM t GROUP BY g",
            "SELECT g, SUM(COALESCE(v, 1)) AS n FROM t GROUP BY g",
        ):
            with self.subTest(select=select):
                with self.assertRaises(DiagnosedRefusal) as caught:
                    generate_materialized_view(
                        parse_table_schema(PLAIN, dialect=Dialect.SQLITE),
                        f"CREATE VIEW v AS {select};",
                        dialect=Dialect.SQLITE,
                    )
                self.assertEqual(caught.exception.diagnostic.code, FLOAT_PLAN_DEPENDENT_REFUSED)


def _sqlglot_names_read_into_trusted_classes() -> List[str]:
    """Every function name sqlglot reads (generic dialect, SQLite dialect, parsers of special syntax) into a class
    the classifier may trust. Derived from sqlglot, so that a name added by a sqlglot upgrade is covered."""
    import sqlglot
    from sqlglot import exp
    from sqlglot.dialects.sqlite import SQLite
    from sqlglot.parser import Parser
    from matview.planner import PlannerMixin

    trusted = {c for classes in PlannerMixin._SQLITE_BUILTIN_CALLS.values() for c in classes}
    candidates = set(Parser.FUNCTIONS) | set(SQLite.Parser.FUNCTIONS) | set(Parser.FUNCTION_PARSERS)
    candidates |= set(Parser.NO_PAREN_FUNCTION_PARSERS)
    found = []
    for name in sorted(candidates):
        for call in (f"{name}(w)", f"{name}(w, 1)", f"{name}(w, 1, 2)"):
            try:
                node = sqlglot.parse_one(f"SELECT {call}", read="sqlite").expressions[0]
            except (sqlglot.errors.SqlglotError, IndexError):
                continue
            if isinstance(node, exp.Func) and type(node) in trusted:
                found.append(name)
                break
    return found


class _Passthrough:
    """An application aggregate that returns its first argument's largest value (REAL for REAL input)."""

    def __init__(self) -> None:
        self.best: Any = None

    def step(self, *args: Any) -> None:
        value = args[0]
        if self.best is None or (value is not None and value > self.best):
            self.best = value

    def finalize(self) -> Any:
        return self.best


class TestApplicationFunctionsUnderEveryName(IntegerProvabilityBase):
    """The classifier trusts a call by the name it is WRITTEN with, never by the class sqlglot reads it into: for
    every name sqlglot reads into a class the classifier may trust, an application function of that name that
    returns REAL values must leave the view refused or exactly equal to the live view (1e308 + 1e308 - 1e308
    through a write and an index)."""

    REQUIRED = {"CHAR_LENGTH", "CHARACTER_LENGTH", "LEN", "LOCATE", "STRPOS", "CHARINDEX", "NVL", "GREATEST", "IF",
                "POSITION", "LENGTH", "COUNT", "COALESCE", "IFNULL", "MIN", "MAX"}

    def test_the_names_exercised_include_the_known_spellings(self) -> None:
        names = set(_sqlglot_names_read_into_trusted_classes())
        self.assertLessEqual(self.REQUIRED, names)

    def test_an_application_function_under_any_such_name_never_diverges_from_the_live_view(self) -> None:
        for name in _sqlglot_names_read_into_trusted_classes():
            for kind in ("scalar", "aggregate"):
                def setup(conn: sqlite3.Connection, name: str = name, kind: str = kind) -> None:
                    if kind == "scalar":
                        conn.create_function(name, -1, lambda *a: a[0], deterministic=True)
                    else:
                        conn.create_aggregate(name, -1, _Passthrough)

                for call in (f"{name}(w)", f"{name}(w, 1)"):
                    with self.subTest(name=name, kind=kind, call=call):
                        self.assert_refused_or_exact(f"SELECT g, SUM({call}) AS s FROM t GROUP BY g", setup)
                        self.assert_refused_or_exact(
                            f"SELECT SUM(c) AS s FROM (SELECT g, {call} AS c FROM t GROUP BY g)", setup
                        )

    def test_syntax_that_sqlite_implements_through_functions_never_diverges_from_the_live_view(self) -> None:
        def setup(conn: sqlite3.Connection) -> None:
            for name in ("like", "glob", "regexp", "match"):
                conn.create_function(name, 2, lambda a, b: a, deterministic=True)

        for expression in (
            "w IS DISTINCT FROM 1", "w IS NOT DISTINCT FROM 1", "g || s", "s -> '$.a'", "s ->> '$.a'",
            "CASE WHEN v > 1 THEN w ELSE 1 END", "CASE v WHEN 1 THEN 1 ELSE w END", "IIF(v > 1, w, 1)",
            "w BETWEEN 1 AND 2", "w IN (1, 2)", "w IN (SELECT 1)", "CAST(v AS INTEGER)", "CAST(w AS REAL)",
            "CAST(w AS NUMERIC)", "g COLLATE NOCASE", "g GLOB w", "g LIKE w", "LIKE(w, g)", "GLOB(w, g)", "g NOT LIKE w", "g REGEXP w",
            "g MATCH w", "g LIKE w ESCAPE 'x'", "NOT (w > 1)", "w > 1 AND v < 2", "w > 1 OR v < 2", "EXISTS (SELECT 1)",
            "w IS NULL", "w IS NOT NULL", "w IS 1", "w = 1", "w <> 1", "w <= 1", "w >= 1", "w < 1", "true", "false",
            "w + 1", "-w", "ABS(w)", "ROUND(w)", "w", "NULL",
        ):
            with self.subTest(expression=expression):
                self.assert_refused_or_exact(f"SELECT g, SUM({expression}) AS s FROM t GROUP BY g", setup)

    def test_a_call_inside_a_generated_column_is_not_trusted_by_name(self) -> None:
        for strict in ("", " STRICT") if STRICT_OK else ("",):
            with self.subTest(strict=strict):
                conn = sqlite3.connect(":memory:")
                self.addCleanup(conn.close)
                conn.create_function("char_length", 1, lambda a: a, deterministic=True)
                conn.execute(
                    "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, w REAL, n INTEGER AS (char_length(w)))" + strict
                )
                # 1e308 is not storable in the INTEGER column of a STRICT table that checks generated columns
                big = "1e15" if strict and STRICT_ENFORCES_GENERATED else "1e308"
                conn.execute(f"INSERT INTO t (id, g, w) VALUES (1, 'a', {big}), (3, 'a', {big})")
                conn.commit()
                refusal = _refusal(conn, "SELECT g, SUM(n) AS s FROM t GROUP BY g")
                self.assertIsNotNone(refusal)

    def test_a_plain_view_is_inlined_under_the_name_sqlglot_renders_so_no_call_in_it_is_trusted(self) -> None:
        for views, select in (
            (("CREATE VIEW v0 AS SELECT g, char_length(w) AS n FROM t",), "SELECT g, SUM(n) AS s FROM v0 GROUP BY g"),
            (
                ("CREATE VIEW v0 AS SELECT g, char_length(w) AS n FROM t", "CREATE VIEW v1 AS SELECT g, n FROM v0"),
                "SELECT g, SUM(n) AS s FROM v1 GROUP BY g",
            ),
            (("CREATE VIEW v0 AS SELECT g, nvl(w, 1) AS n FROM t",), "SELECT g, SUM(n) AS s FROM v0 GROUP BY g"),
            (("CREATE VIEW v0 AS SELECT g, w AS n FROM t",), "SELECT g, SUM(char_length(n)) AS s FROM v0 GROUP BY g"),
            # sqlglot renders the CAST type LONG (NUMERIC affinity in SQLite) as BIGINT (INTEGER affinity)
            (("CREATE VIEW v0 AS SELECT g, CAST(w AS LONG) AS n FROM t",), "SELECT g, SUM(n) AS s FROM v0 GROUP BY g"),
        ):
            with self.subTest(select=select, views=views):
                def setup(conn: sqlite3.Connection, views: Any = views) -> None:
                    conn.create_function("char_length", 1, lambda a: a, deterministic=True)
                    conn.create_function("nvl", 2, lambda a, b: a, deterministic=True)
                    for view in views:
                        conn.execute(view)
                    conn.commit()

                self.assert_refused_or_exact(select, setup)

    def test_a_call_in_the_text_of_an_inlined_plain_view_is_not_trusted_by_the_name_that_sqlglot_renders(self) -> None:
        """The text matview maintains a view from is regenerated when a plain view is inlined, and sqlglot renames
        ``char_length`` to the built-in ``LENGTH`` when it renders: an application function of that name (here the
        identity, which returns the REAL 1e16) must not be read as the integer-valued built-in, however the outer text
        calls ``LENGTH`` itself (seventh review: the count of trusted names in the outer text does not tell the two
        apart) or casts the result (a CAST type is sqlglot's rendering, too): refused, or equal to the live view (1e16)."""

        def setup(conn: sqlite3.Connection) -> None:
            conn.create_function("char_length", 1, lambda a: a, deterministic=True)
            conn.execute("CREATE VIEW v0 AS SELECT g, s, char_length(w) AS n FROM t")
            conn.commit()

        for select in (
            "SELECT g, SUM(n) AS s FROM (SELECT g, n, LENGTH(s) AS q FROM v0) AS d GROUP BY g",
            "SELECT g, SUM(CAST(n AS INTEGER)) AS s FROM v0 GROUP BY g",
        ):
            with self.subTest(select=select):
                self.assert_refused_or_exact(
                    select, setup, seed="INSERT INTO t (id, g, v, w, s) VALUES (1, 'b', 1, 2, 'x')",
                    writes=("INSERT INTO t (id, g, v, w, s) VALUES (2, 'a', 3, 1e16, 'zz')",),
                )

    def test_a_plain_view_over_built_ins_registers_when_nothing_is_replaced_but_is_not_trusted(self) -> None:
        # the inlined text is sqlglot's rendering, never the user's: its calls are not trusted, whatever they are
        conn = self.conn(PLAIN, "CREATE VIEW v0 AS SELECT g, LENGTH(s) AS n FROM t")
        refusal = _refusal(conn, "SELECT g, SUM(n) AS s FROM v0 GROUP BY g")
        self.assertIsNotNone(refusal)

    def test_a_cte_or_derived_table_keeps_the_spelling_of_the_calls_it_inlines(self) -> None:
        # the planner rewrites these into one SELECT: a call is trusted only while it is written as often as in
        # the user's text (a duplicated or dropped call, or a rename, breaks that)
        for select in (
            "WITH c AS (SELECT g, char_length(w) AS n FROM t) SELECT g, SUM(n) AS s FROM c GROUP BY g",
            "SELECT g, SUM(n) AS s FROM (SELECT g, char_length(w) AS n FROM t) GROUP BY g",
            "WITH c AS (SELECT g, char_length(w) AS n FROM t) SELECT g, SUM(n) AS s, AVG(n) AS a FROM c GROUP BY g",
            "WITH c AS (SELECT g, nvl(w, 1) AS n FROM t) SELECT g, SUM(n) AS s FROM c GROUP BY g",
        ):
            with self.subTest(select=select):
                def setup(conn: sqlite3.Connection) -> None:
                    conn.create_function("char_length", 1, lambda a: a, deterministic=True)
                    conn.create_function("nvl", 2, lambda a, b: a, deterministic=True)

                self.assert_refused_or_exact(select, setup)

    def test_text_that_matview_rewrote_names_the_users_calls_only_while_every_trusted_name_keeps_its_count(self) -> None:
        from types import SimpleNamespace

        from matview.planner import PlannerMixin

        class Rewritten(PlannerMixin):
            def __init__(self, user_sql: str, maintained_sql: str) -> None:
                self.raw_view = SimpleNamespace(
                    referenced_plain_views=(), original_select_sql=None, raw_select_sql=user_sql
                )
                self.view = SimpleNamespace(raw_select_sql=maintained_sql)

        user = "WITH c AS (SELECT g, char_length(w) AS n, LENGTH(s) AS k FROM t) SELECT g, SUM(n), SUM(k) FROM c"
        for maintained, expected in (
            (user, True),
            ("SELECT g, SUM((char_length(w))), SUM((LENGTH(s))) FROM t", True),  # restructured, calls as written
            ("SELECT g, SUM((LENGTH(w))), SUM((LENGTH(s))) FROM t", False),  # char_length rendered as LENGTH
            ("SELECT g, SUM((char_length(w))) FROM t", False),  # a trusted call dropped
            ("SELECT g, SUM((char_length(w))), SUM((LENGTH(s))), SUM((LENGTH(s))) FROM t", False),  # one duplicated
        ):
            with self.subTest(maintained=maintained):
                self.assertEqual(Rewritten(user, maintained)._sqlite_text_names_the_users_calls(), expected)

    def test_an_unreadable_function_catalog_is_refused(self) -> None:
        # an authorizer that IGNOREs the pragma makes it return no row: registration stops there, and the
        # classifier trusts no call from an empty or missing catalog either (see the offline test above)
        conn = self.conn(PLAIN)
        conn.set_authorizer(
            lambda action, arg1, *_: sqlite3.SQLITE_IGNORE
            if action == sqlite3.SQLITE_PRAGMA and arg1 == "function_list"
            else sqlite3.SQLITE_OK
        )
        with self.assertRaises(UnsupportedMaterializedViewError):
            _register(conn, "SELECT g, SUM(LENGTH(s)) AS n FROM t GROUP BY g")


class TestRefusalWording(IntegerProvabilityBase):
    def test_refusal_message_names_the_missing_proof_and_leads_with_strict(self) -> None:
        refusal = _refusal(self.conn(PLAIN), "SELECT g, SUM(v) AS n FROM t GROUP BY g")
        assert refusal is not None
        self.assertIn("cannot prove the argument is always an integer", str(refusal))
        self.assertIn("STRICT", str(refusal).split("Remedies:")[0])


if __name__ == "__main__":
    unittest.main()

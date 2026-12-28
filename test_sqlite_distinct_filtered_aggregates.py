#!/usr/bin/env python3
"""SQLite DISTINCT / FILTER on emulated VAR_*/STDDEV_*/BIT_*/BOOL_* aggregates.

SQLite has no native variance, bitwise or boolean aggregate, so the project
lowers them (``_rewrite_sqlite_total_in_sql`` plus the Tier 1 fold). This file
checks the lowered/maintained result against the ORIGINAL view executed
natively by SQLite on an independent mirror database: every base-table
transaction is applied to both databases and, after every checkpoint of the
deterministic scenarios and after every randomized transaction (a transaction
may hold several statements; a rolled-back one is applied to the materialized
database only), each materialized reader must equal the original ``SELECT`` -- same rows, same
multiplicity, same values, same Python/SQLite storage class (``int`` vs
``float``), same sign of zero. There is no tolerance anywhere in this file.

Oracle. The mirror connection carries *reference* aggregates registered as
application-defined functions (SQLite itself applies DISTINCT and FILTER to
them): BIT_*/BOOL_* in Python integer arithmetic, VAR_*/STDDEV_* as the exact
rational variance rounded once (``fractions.Fraction``; exact integer square
root of the scaled rational variance for STDDEV, rounded once to binary64). The
mirror never sees the materialized-view machinery and the materialized-view
connection never sees the reference functions, so a lowering that leaked a call
to them would fail at install time rather than pass silently.

Exact rounding. SQLite VAR_*/STDDEV_* lower to exact multi-limb rational
accumulation and single-rounded binary64 / integer-isqrt evaluation (no
``SQRT()`` function required), so every group size and arbitrary decimal/float
values must match the rational reference bit-for-bit with no domain guard.

Limits: CPython ``sqlite3`` and SQLCipher only (the reference aggregates need
a DB-API ``create_aggregate``; APSW and libSQL skip), one base table family
(``t``, ``d``, ``tc``), about twenty hand-picked view shapes, seeded random
DML (``MATVIEW_DISTINCT_FILTER_SEEDS`` seeds, default 2, 40 transactions each).
"""

from __future__ import annotations

import math
import os
import random
import re
import sqlite3
import unittest
import warnings
from fractions import Fraction
from typing import Any, Dict, List, Optional, Sequence, Tuple

from matview import EngineLimitationWarning, MaterializedViewManager
from matview.diagnostics import (
    FLOAT_PLAN_DEPENDENT_REFUSED,
    DiagnosedRefusal,
    MatviewDiagnosticWarning,
    Strategy as DiagnosticStrategy,
)
from matview_sync import Dialect, MaintenanceStrategy, UnsupportedMaterializedViewError

def _connect() -> Any:
    """In-memory connection of the driver under test: CPython's ``sqlite3`` by
    default, SQLCipher with ``SQLITE_COMPAT_ENGINE=sqlcipher``. APSW and libSQL
    have no DB-API ``create_aggregate`` for the reference aggregates, so those
    engines skip this file (they are exercised by ``test_matview_sync.py``)."""
    engine = os.environ.get("SQLITE_COMPAT_ENGINE", "").strip().lower()
    if engine == "sqlcipher":
        from sqlcipher3 import dbapi2 as sqlcipher_mod  # type: ignore[import-not-found]  # optional driver

        conn = sqlcipher_mod.connect(":memory:")
        conn.execute("PRAGMA key = 'matview-sqlcipher-secret';")
        return conn
    if engine not in ("", "sqlite3", "sqlite"):
        raise unittest.SkipTest(f"reference aggregates cannot be registered on SQLITE_COMPAT_ENGINE={engine}")
    return sqlite3.connect(":memory:")


SCHEMA = """
CREATE TABLE d (g INTEGER PRIMARY KEY, label TEXT NOT NULL);
CREATE TABLE t (
    id INTEGER PRIMARY KEY,
    g INTEGER,
    x REAL,
    b INTEGER,
    flag INTEGER,
    active INTEGER NOT NULL
);
CREATE TABLE tc (id INTEGER PRIMARY KEY, g TEXT, x REAL);
"""

# VAR_*/STDDEV_* (any argument) and SUM/AVG/TOTAL over a non-STRICT column are refused by default
# (FLOAT_PLAN_DEPENDENT_REFUSED, asserted in test_default_refuses_float_plan_dependent_aggregates).
# The maintenance tests here opt in explicitly to the strategy they always tested and stay exact.
OPT_IN = ("FLOAT_REASSOCIATION_ALLOWED",)


def _same_value(a: Any, b: Any) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, float):
        if math.isnan(a) or math.isnan(b):
            return math.isnan(a) and math.isnan(b)
        return a == b and math.copysign(1.0, a) == math.copysign(1.0, b)
    return bool(a == b)


def _same_rows(mv: Sequence[Sequence[Any]], live: Sequence[Sequence[Any]]) -> bool:
    if len(mv) != len(live):
        return False
    a = sorted((tuple(r) for r in mv), key=repr)
    b = sorted((tuple(r) for r in live), key=repr)
    return all(len(x) == len(y) and all(_same_value(p, q) for p, q in zip(x, y)) for x, y in zip(a, b))


# --------------------------------------------------------------------------
# Reference aggregates (oracle only)
# --------------------------------------------------------------------------

def _exact_variance(vals: Sequence[float], sample: bool) -> Optional[Fraction]:
    n = len(vals)
    if n == 0 or (sample and n < 2):
        return None
    fr = [Fraction(v) for v in vals]
    mean = sum(fr, Fraction(0)) / n
    m2 = sum(((f - mean) ** 2 for f in fr), Fraction(0))
    return m2 / (n - 1 if sample else n)


def _round_sqrt(q: Fraction) -> float:
    """sqrt(q) of a non-negative Fraction rounded once to binary64 (nearest,
    ties to even), found by exact comparison of q with the squared rounding
    midpoints around a floating-point estimate: independent of the integer
    square-root construction matview generates."""
    import struct

    if q == 0:
        return 0.0
    dmax = 1.7976931348623157e308
    ovf_mid = Fraction(dmax) + Fraction(math.ulp(dmax)) / 2
    if q >= ovf_mid * ovf_mid:
        return math.inf
    k = (q.numerator.bit_length() - q.denominator.bit_length()) // 2
    try:
        c = math.ldexp(math.sqrt(float(q / Fraction(4) ** k)), k)
    except OverflowError:
        c = dmax
    for _ in range(4):
        lo = (Fraction(math.nextafter(c, 0.0)) + Fraction(c)) / 2 if c > 0 else Fraction(0)
        hi = ovf_mid if c == dmax else (Fraction(c) + Fraction(math.nextafter(c, math.inf))) / 2
        even = (struct.unpack(">Q", struct.pack(">d", c))[0] & 1) == 0
        if lo * lo < q < hi * hi or (even and q in (lo * lo, hi * hi)):
            return c
        c = math.nextafter(c, math.inf) if q >= hi * hi else math.nextafter(c, 0.0)
    raise AssertionError(f"no correctly rounded square root found for {q}")


def _stat_class(sample: bool, std: bool) -> type:
    class _Stat:
        def __init__(self) -> None:
            self.vals: List[float] = []

        def step(self, x: Any) -> None:
            if x is not None:
                self.vals.append(x if isinstance(x, int) and not isinstance(x, bool) else float(x))

        def finalize(self) -> Optional[float]:
            v = _exact_variance(self.vals, sample)
            if v is None:
                return None
            if std:
                return _round_sqrt(v)
            try:
                return float(v)
            except OverflowError:
                return float("inf")

    return _Stat


def _sqlite_int(v: Any) -> int:
    """SQLite's operand coercion for ``&``, ``|`` and ``>>``: INTEGER stays, REAL truncates
    toward zero, TEXT uses its leading integer digits (0 when there are none)."""
    if isinstance(v, (bytes, bytearray)):
        v = bytes(v).decode("utf-8", "replace")
    if isinstance(v, str):
        m = re.match(r"\s*[+-]?\d+", v)
        return int(m.group(0)) if m else 0
    return int(v)


def _bit_class(op: str) -> type:
    class _Bit:
        def __init__(self) -> None:
            self.acc: Optional[int] = None

        def step(self, x: Any) -> None:
            if x is None:
                return
            v = _sqlite_int(x)
            if self.acc is None:
                self.acc = v
            elif op == "and":
                self.acc &= v
            elif op == "or":
                self.acc |= v
            else:
                self.acc ^= v

        def finalize(self) -> Optional[int]:
            return self.acc

    return _Bit


_NUMERIC_PREFIX = re.compile(r"\s*[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")


def _sqlite_truth(v: Any) -> bool:
    """SQLite's own boolean coercion (``WHERE v`` / ``CASE WHEN v``): the value is
    converted with NUMERIC affinity and is true iff the result is not zero. Text
    uses its longest leading numeric prefix, so '0', '0.0', '', 'abc' are false
    and '2x', ' 1', '1e0' are true; this is NOT Python's ``bool()``."""
    if isinstance(v, (bytes, bytearray)):
        v = bytes(v).decode("utf-8", "replace")
    if isinstance(v, str):
        m = _NUMERIC_PREFIX.match(v)
        return bool(m) and float(m.group(0)) != 0.0
    return bool(v != 0)


def _bool_class(any_: bool) -> type:
    class _Bool:
        def __init__(self) -> None:
            self.truth: List[bool] = []

        def step(self, x: Any) -> None:
            if x is not None:
                self.truth.append(_sqlite_truth(x))

        def finalize(self) -> Optional[int]:
            if not self.truth:
                return None
            return int(any(self.truth) if any_ else all(self.truth))

    return _Bool


def register_reference_aggregates(conn: Any) -> None:
    for name, cls in (
        ("VAR_POP", _stat_class(False, False)),
        ("VAR_SAMP", _stat_class(True, False)),
        ("STDDEV_POP", _stat_class(False, True)),
        ("STDDEV_SAMP", _stat_class(True, True)),
        ("BIT_AND", _bit_class("and")),
        ("BIT_OR", _bit_class("or")),
        ("BIT_XOR", _bit_class("xor")),
        ("BOOL_AND", _bool_class(False)),
        ("BOOL_OR", _bool_class(True)),
    ):
        conn.create_aggregate(name, 1, cls)


# --------------------------------------------------------------------------
# View shapes
# --------------------------------------------------------------------------

def stat(fn: str, arg: str = "x", flt: Optional[str] = None) -> str:
    """VAR/STDDEV over DISTINCT ``arg`` (optionally FILTERed) with no domain guard."""
    f = f" FILTER (WHERE {flt})" if flt else ""
    return f"{fn}(DISTINCT {arg}){f}"


def _four_stats(arg: str = "x", flt: Optional[str] = None) -> str:
    return ", ".join(
        f"{stat(fn, arg, flt)} AS {al}"
        for fn, al in (("VAR_POP", "vp"), ("VAR_SAMP", "vs"), ("STDDEV_POP", "sp"), ("STDDEV_SAMP", "ss"))
    )


_BIT_BOOL_DISTINCT = (
    "BIT_XOR(DISTINCT b) AS bx, BIT_AND(DISTINCT b) AS ba, BIT_OR(DISTINCT b) AS bo, "
    "BOOL_AND(DISTINCT flag) AS bl_and, BOOL_OR(DISTINCT flag) AS bl_or"
)

VIEWS: Dict[str, str] = {
    # Global aggregates (one row even over an empty table).
    "mv_glob": (
        f"SELECT COUNT(*) AS c, {_four_stats()}, {_BIT_BOOL_DISTINCT}, "
        f"COALESCE({stat('VAR_POP')}, -1.0) AS vp_coal FROM t"
    ),
    "mv_grp": f"SELECT g, {_four_stats()}, {_BIT_BOOL_DISTINCT} FROM t GROUP BY g",
    "mv_filt": (
        f"SELECT g, {stat('VAR_POP', 'x', 'active = 1')} AS vp_f, "
        f"{stat('STDDEV_SAMP', 'x', 'active = 1')} AS ss_f, "
        "BIT_XOR(DISTINCT b) FILTER (WHERE active = 1) AS bx_f, "
        "BIT_AND(b) FILTER (WHERE active = 1) AS ba_f, "
        "BIT_OR(DISTINCT b) FILTER (WHERE active = 0) AS bo_f0, "
        "BOOL_AND(flag) FILTER (WHERE active = 1) AS bla_f, "
        "BOOL_OR(DISTINCT flag) FILTER (WHERE active = 1) AS blo_f, "
        "BOOL_AND(flag) FILTER (WHERE 0) AS bl_never "
        "FROM t GROUP BY g"
    ),
    "mv_filt_glob": (
        "SELECT BIT_XOR(DISTINCT b) FILTER (WHERE active = 1 AND g = 99) AS bx_none, "
        f"{stat('VAR_POP', 'x', 'active = 1 AND g = 99')} AS vp_none, "
        "BOOL_OR(flag) FILTER (WHERE active = 1) AS blo FROM t"
    ),
    "mv_having": f"SELECT g, {stat('VAR_POP')} AS vp FROM t GROUP BY g HAVING {stat('VAR_POP')} > 0.5",
    "mv_expr_g": f"SELECT g + 10 AS gp, {stat('VAR_POP')} AS vp FROM t WHERE g IS NOT NULL GROUP BY gp",
    "mv_ord_g": f"SELECT g, {stat('VAR_SAMP')} AS vs, BIT_XOR(DISTINCT b) AS bx FROM t GROUP BY 1",
    "mv_lj": (
        f"SELECT d.g, d.label, {stat('VAR_POP', 't.x')} AS vp, BIT_XOR(DISTINCT t.b) AS bx "
        "FROM d LEFT JOIN t ON t.g = d.g AND t.active = 1 GROUP BY d.g, d.label"
    ),
    "mv_lj_all": (
        f"SELECT d.g, {stat('STDDEV_POP', 't.x')} AS sp, "
        "BIT_OR(t.b) FILTER (WHERE t.active = 1) AS bo_f, BOOL_OR(DISTINCT t.flag) AS blo "
        "FROM d LEFT JOIN t ON t.g = d.g GROUP BY d.g"
    ),
    "mv_cte": (
        "WITH act AS (SELECT DISTINCT g, x, b FROM t WHERE active = 1) "
        f"SELECT g, {stat('VAR_POP')} AS vp, BIT_XOR(DISTINCT b) AS bx FROM act GROUP BY g"
    ),
    "mv_cte_all": (
        "WITH c AS (SELECT DISTINCT g AS k, x AS val FROM t) "
        f"SELECT k + 1 AS x, {stat('VAR_POP', 'val')} AS vp FROM c GROUP BY x"
    ),
    "mv_cte_every": (
        "WITH every(a, b) AS (SELECT DISTINCT g, x FROM t WHERE g IS NOT NULL) "
        "SELECT a, SUM(b) AS s FROM every GROUP BY a"
    ),
    "mv_corr_sel": (
        f"SELECT d.g, (SELECT {stat('VAR_POP', 't.x')} FROM t WHERE t.g = d.g) AS vp, "
        "(SELECT BIT_XOR(DISTINCT t.b) FROM t WHERE t.g = d.g) AS bx FROM d"
    ),
    "mv_corr_whr": (
        f"SELECT d.g FROM d WHERE (SELECT {stat('VAR_POP', 't.x')} FROM t WHERE t.g = d.g) > 0.5"
    ),
    "mv_nested_from": (
        "SELECT g, BIT_XOR(DISTINCT bo) AS ox, BOOL_OR(DISTINCT ba) AS ob FROM ("
        "SELECT g, active, BIT_OR(b) AS bo, BOOL_AND(flag) AS ba FROM t GROUP BY g, active"
        ") AS sub GROUP BY g"
    ),
    "mv_nested_whr": (
        f"SELECT g, {stat('VAR_POP')} AS vp FROM t "
        f"WHERE x > (SELECT COALESCE({stat('VAR_POP')}, -1.0) FROM t WHERE g = 1) GROUP BY g"
    ),
    "mv_alias": (
        f"SELECT a.g, COUNT(DISTINCT a.id) AS c, {stat('VAR_POP', 'a.x', 'a.active = 1')} AS vp, "
        "BIT_XOR(ALL a.b) AS bx FROM t AS a GROUP BY a.g"
    ),
    "mv_t1_bit_bool": (
        "SELECT g, BIT_AND(b) AS ba, BIT_OR(b) AS bo, BIT_XOR(b) AS bx, "
        "BOOL_AND(flag) AS bland, BOOL_OR(flag) AS blor FROM t GROUP BY g"
    ),
    "mv_t1_glob_filt": (
        "SELECT BIT_AND(b) FILTER (WHERE active = 1) AS ba, BOOL_AND(flag) FILTER (WHERE active = 0) AS bla FROM t"
    ),
}

COLLATED_VIEWS: Dict[str, str] = {
    "mv_coll_ord": f"SELECT SUBSTR(g, 1, 1) AS gp, {stat('VAR_POP')} AS vp FROM tc GROUP BY 1 COLLATE NOCASE",
    "mv_coll_al": f"SELECT SUBSTR(g, 1, 1) AS gp, {stat('VAR_POP')} AS vp FROM tc GROUP BY gp COLLATE NOCASE",
    # The select item is the key expression itself: a bare `id % 2` next to GROUP BY gp + 1 is determined by
    # the key only by arithmetic (not provable in general, so SQLITE_UNGROUPED_COLUMN_REFUSED).
    "mv_al_expr": f"SELECT id % 2 + 1 AS gp, {stat('VAR_POP')} AS vp FROM tc GROUP BY id % 2 + 1",
}


class _Env:
    """A materialized-view database and an independent oracle mirror."""

    def __init__(self, views: Dict[str, str], seed_rows: bool = True) -> None:
        self.mv = _connect()
        self.live = _connect()
        MaterializedViewManager.configure_sqlite_connection(self.mv)
        self.mv.executescript(SCHEMA)
        self.live.executescript(SCHEMA)
        register_reference_aggregates(self.live)
        self.views = dict(views)
        if seed_rows:
            for conn in (self.mv, self.live):
                conn.executemany("INSERT INTO d VALUES (?, ?)", [(1, "one"), (2, "two"), (3, "three"), (4, "four")])
            self.mv.commit()
            self.live.commit()
        self.mgr = MaterializedViewManager(self.mv, dialect=Dialect.SQLITE)
        self.plans: Dict[str, Any] = {}
        self.diagnostics: List[Any] = []

    def register(self) -> None:
        """Register every view; the announced diagnostics are collected, not printed. The only other
        warning allowed is the announcement of the explicit float opt-in (EngineLimitationWarning)."""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for name, select_sql in self.views.items():
                self.plans[name] = self.mgr.register_view(f"CREATE VIEW {name} AS {select_sql};", accept_limitations=OPT_IN)
        self.diagnostics = [w.message.diagnostic for w in caught if isinstance(w.message, MatviewDiagnosticWarning)]
        other = [
            w for w in caught
            if not isinstance(w.message, MatviewDiagnosticWarning)
            and not (
                isinstance(w.message, EngineLimitationWarning)
                and "with accept_limitations: [FLOAT_REASSOCIATION_ALLOWED]" in str(w.message)
            )
        ]
        assert not other, [str(w.message) for w in other]

    def close(self) -> None:
        self.mv.close()
        self.live.close()

    def apply(self, stmts: Sequence[Tuple[str, Sequence[Any]]], commit: bool = True) -> None:
        """Run ``stmts`` as one transaction on the MV database; mirror it on the
        oracle only when committed (a rolled-back transaction changes nothing)."""
        for sql, params in stmts:
            self.mv.execute(sql, params)
        if commit:
            self.mv.commit()
            for sql, params in stmts:
                self.live.execute(sql, params)
            self.live.commit()
        else:
            self.mv.rollback()

    def check(self, tc: unittest.TestCase, step: str, key: Optional[Any] = None) -> None:
        for name, select_sql in self.views.items():
            got = self.mv.execute(f"SELECT * FROM {name}").fetchall()
            want = self.live.execute(select_sql).fetchall()
            if key is not None:
                got = [key(r) for r in got]
                want = [key(r) for r in want]
            tc.assertTrue(
                _same_rows(got, want),
                f"{step}: {name}\n  MV   {sorted(got, key=repr)}\n  LIVE {sorted(want, key=repr)}\n  SQL  {select_sql}",
            )


def _ins(i: int, g: Any, x: Any, b: Any, flag: Any, active: int) -> Tuple[str, Tuple[Any, ...]]:
    return ("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?)", (i, g, x, b, flag, active))


class TestSumOverflowOnTheDriverUnderTest(unittest.TestCase):
    """SUM overflow on the driver under test (sqlite3, or SQLCipher in the
    sqlite-compat job): writes never fail, reading raises "integer overflow"
    exactly when the original view does (see test_sqlite_exact_float_aggregates.py
    TestIntegerOverflow for the full matrix)."""

    def test_overflowing_write_succeeds_and_reads_raise_like_the_view(self) -> None:
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x BIGINT);"
        view = "SELECT g, SUM(x) AS s, AVG(x) AS a FROM t GROUP BY g"
        conn = _connect()

        def outcome(sql: str) -> Any:
            try:
                return ("rows", sorted(tuple(r) for r in conn.execute(sql).fetchall()))
            except Exception as exc:  # driver-specific exception class
                self.assertIn("integer overflow", str(exc))
                return ("error",)

        conn.execute(schema)
        conn.commit()
        # Not provably INTEGER (non-STRICT column): refused by default, then opted in.
        with self.assertRaises(DiagnosedRefusal):
            MaterializedViewManager(conn).register_view(f"CREATE VIEW v AS {view};", ignore_limitations=True)
        MaterializedViewManager(conn).register_view(f"CREATE VIEW v AS {view};", accept_limitations=OPT_IN)
        m64 = 2**63 - 1
        for sql, expected in (
            (f"INSERT INTO t VALUES (1, 1, {m64}), (2, 2, 7)", "rows"),
            ("INSERT INTO t VALUES (3, 1, 1)", "error"),
            ("INSERT INTO t VALUES (4, 1, -1)", "error"),
            ("UPDATE t SET x = 0.5 WHERE id = 4", "rows"),
            ("DELETE FROM t WHERE id = 4", "error"),
            ("DELETE FROM t WHERE id = 3", "rows"),
        ):
            conn.execute(sql)
            conn.commit()
            mv, live = outcome("SELECT * FROM v"), outcome(view)
            self.assertEqual(mv, live, sql)
            self.assertEqual(live[0], expected, sql)
        conn.close()


class TestDistinctAndFilteredStatBitBool(unittest.TestCase):
    env: _Env

    @classmethod
    def setUpClass(cls) -> None:
        # Registration dominates the runtime (about 0.2 s per view): register
        # once on an EMPTY base table (global views must install over it) and
        # let each test start from an emptied ``t``.
        cls.env = _Env(VIEWS)
        cls.env.register()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.env.close()

    def setUp(self) -> None:
        self.env.apply([("DELETE FROM t", ())])

    def test_exact_differential_deterministic_scenarios(self) -> None:
        """Hand-written transitions. The data are chosen so that deduplication
        changes the result (duplicate values in every group) and so that every
        retraction of a duplicate leaves the DISTINCT value, or removes it."""
        env = self.env
        # Global aggregates over an EMPTY table: one row of NULLs / -1.0.
        self.assertEqual(
            env.mv.execute("SELECT * FROM mv_glob").fetchall(),
            env.live.execute(VIEWS["mv_glob"]).fetchall(),
        )
        env.check(self, "empty")
        env.apply(
            [
                _ins(1, 1, 1.0, 3, 1, 1),
                _ins(2, 1, 1.0, 3, 1, 1),  # duplicate of id 1
                _ins(3, 1, 3.0, 5, 1, 1),
                _ins(4, 1, 3.0, 5, 0, 0),  # inactive duplicate value
                _ins(5, 1, None, None, None, 1),  # NULL inputs
                _ins(6, 2, 0.5, 7, 1, 1),
                _ins(7, 2, 0.5, 7, 1, 1),
                _ins(8, 2, 2.5, 7, 1, 1),
                _ins(9, 2, -3.5, 7, 1, 1),
                _ins(10, 3, 4.0, 12, 0, 1),  # single distinct value, FALSE flags
                _ins(11, 3, 4.0, 12, 0, 1),
                _ins(12, 4, None, None, None, 1),  # all-NULL group
                _ins(13, None, 7.25, -9223372036854775808, 1, 1),  # NULL group key, int64 min
                _ins(14, None, 7.25, -1, 1, 1),
                _ins(15, None, -3.5, 2**62 + 1, 3, 1),
                _ins(16, 5, 1.0, 1, 1, 1),  # TRUE and NULL flags only: BOOL_AND must ignore the NULL
                _ins(17, 5, None, None, None, 1),
                _ins(18, 5, 1.0, 1, 1, 1),
                _ins(19, 6, 1.0, 1, "abc", 1),  # TEXT flags use SQLite's numeric coercion, not Python bool()
                _ins(20, 6, 2.5, 1, "2x", 1),
                _ins(21, 7, 1.0, 1, "0.0", 1),
                _ins(22, 7, 1.0, 1, "", 1),
                _ins(23, 7, 0.5, 1, 0.5, 1),
                _ins(24, 8, 1.0, "abc", 1, 1),  # sole row of a group holds a non-integer bit operand
                _ins(25, 9, 2.0, 2.5, 1, 1),
            ]
        )
        env.check(self, "after seed rows")
        # Delete one of two duplicates: DISTINCT result must not move.
        env.apply([("DELETE FROM t WHERE id = ?", (2,))])
        env.check(self, "delete one duplicate")
        # Delete the last copy: the distinct value disappears.
        env.apply([("DELETE FROM t WHERE id = ?", (1,))])
        env.check(self, "delete last copy")
        env.apply([("DELETE FROM t WHERE id IN (3, 4)", ())])
        env.check(self, "group 1 reduced to NULL inputs only")
        # Group move that keeps a value in the old group via a duplicate.
        env.apply([("UPDATE t SET g = 3 WHERE id = 7", ())])  # group 2 keeps id 6's 0.5; group 3 gains it
        env.check(self, "group move of a duplicate")
        env.apply([("UPDATE t SET x = 4.0, b = -2, flag = 2, active = 1 WHERE id = 6", ())])
        env.check(self, "update of aggregate inputs")
        env.apply([("UPDATE t SET active = 0 WHERE g = 2", ())])
        env.check(self, "FILTER predicate flips for a whole group")
        # Rolled-back transaction: nothing may change, MV must still equal the oracle.
        env.apply(
            [
                ("DELETE FROM t WHERE g = 2", ()),
                _ins(100, 2, 1.5, 1, 0, 1),
            ],
            commit=False,
        )
        env.check(self, "after rollback")
        # UPSERT / REPLACE / bulk.
        env.apply(
            [
                (
                    "INSERT INTO t VALUES (6, 3, 0.5, 1, 0, 1) ON CONFLICT(id) DO UPDATE "
                    "SET g = excluded.g, x = excluded.x, b = excluded.b",
                    (),
                ),
                ("INSERT OR REPLACE INTO t VALUES (10, 4, 2.0, 6, NULL, 0)", ()),
                ("INSERT INTO t SELECT id + 1000, g, x, b, flag, active FROM t WHERE id % 2 = 1", ()),
            ]
        )
        env.check(self, "upsert, replace and bulk insert")
        env.apply([("DELETE FROM t", ())])
        env.check(self, "all rows deleted")
        env.apply([_ins(200, 1, 2.0, 1, 1, 1)])
        env.check(self, "single row after empty")

    def test_exact_differential_randomized(self) -> None:
        """Seeded random DML (INSERT, UPDATE, DELETE, UPSERT, bulk, rollback,
        multi-statement transactions) checked after every transaction."""
        seeds = range(int(os.environ.get("MATVIEW_DISTINCT_FILTER_SEEDS", "2")))
        xs: List[Any] = [None, -12.34, -3.5, -1.0, 0.0, 0.1, 0.2, 0.3, 0.5, 2.0, 2.5, 4.0, 7.25, 56.78]
        bs: List[Any] = [None, -(2**63), -9, -2, -1, 0, 3, 5, 7, 12, 2**62 + 1, "abc", "", 2.5]
        flags: List[Any] = [None, 0, 1, 2, 3, 10, 0.5, "abc", "", "2x", "0.0 ", " 1"]
        gs: List[Any] = [1, 2, 3, 4, None]
        for seed in seeds:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                env = self.env
                env.apply([("DELETE FROM t", ())])
                nid = 1

                def row() -> Tuple[Any, ...]:
                    nonlocal nid
                    nid += 1
                    return (nid, rng.choice(gs), rng.choice(xs), rng.choice(bs), rng.choice(flags), rng.randint(0, 1))

                env.apply([("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?)", row()) for _ in range(rng.randint(0, 6))])
                for step in range(40):
                    ids = [r[0] for r in env.live.execute("SELECT id FROM t")]
                    stmts: List[Tuple[str, Tuple[Any, ...]]] = []
                    for _ in range(rng.choice((1, 1, 1, 2, 3))):
                        k = rng.random()
                        if k < 0.30 or not ids:
                            stmts.append(("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?)", row()))
                        elif k < 0.45:
                            stmts.append(("DELETE FROM t WHERE id = ?", (rng.choice(ids),)))
                        elif k < 0.58:
                            stmts.append(
                                ("UPDATE t SET x = ?, b = ?, flag = ? WHERE id = ?",
                                 (rng.choice(xs), rng.choice(bs), rng.choice(flags), rng.choice(ids)))
                            )
                        elif k < 0.70:
                            stmts.append(
                                ("UPDATE t SET g = ?, active = ? WHERE id = ?",
                                 (rng.choice(gs), rng.randint(0, 1), rng.choice(ids)))
                            )
                        elif k < 0.78:
                            stmts.append(("UPDATE t SET x = -x WHERE g IS ?", (rng.choice(gs),)))
                        elif k < 0.84:
                            stmts.append(("DELETE FROM t WHERE g IS ? AND active = ?", (rng.choice(gs), rng.randint(0, 1))))
                        elif k < 0.90:
                            r = row()
                            stmts.append(
                                ("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE "
                                 "SET x = excluded.x, g = excluded.g, active = excluded.active",
                                 (rng.choice(ids),) + r[1:])
                            )
                        elif k < 0.95:
                            stmts.append(("INSERT OR REPLACE INTO t VALUES (?, ?, ?, ?, ?, ?)", (rng.choice(ids),) + row()[1:]))
                        else:
                            base = nid  # every existing id is <= nid: copies land in (nid, 2 * nid]
                            nid = 2 * base
                            stmts.append(
                                ("INSERT INTO t SELECT id + ?, g, x, b, flag, active FROM t WHERE id % 3 = ?",
                                 (base, rng.randint(0, 2)))
                            )
                    env.apply(stmts, commit=rng.random() > 0.15)
                    env.check(self, f"seed {seed} step {step}: {stmts}")

    def test_initial_population_over_existing_rows(self) -> None:
        """Views registered over a populated table (initial population / backfill
        SQL, a different code path from trigger maintenance) equal the original
        view, and keep doing so under further DML."""
        names = ("mv_grp", "mv_filt", "mv_filt_glob", "mv_lj", "mv_t1_bit_bool", "mv_t1_glob_filt")
        rng = random.Random(11)
        xs: List[Any] = [None, -3.5, 0.0, 0.5, 2.5, 4.0]
        bs: List[Any] = [None, -(2**63), -2, 3, 5, 12, 2**62 + 1, "abc", ""]
        flags: List[Any] = [None, 0, 1, 2, "abc", "2x", ""]
        rows = [
            (i, rng.choice([1, 2, 3, None]), rng.choice(xs), rng.choice(bs), rng.choice(flags), rng.randint(0, 1))
            for i in range(1, 41)
        ]
        # A group whose only non-NULL flags are TRUE (BOOL_AND must ignore NULL, not read it as FALSE).
        rows += [(41, 4, 1.0, 1, 1, 1), (42, 4, None, None, None, 1), (43, 4, 1.0, 1, 1, 1)]
        env = _Env({n: VIEWS[n] for n in names})
        try:
            for conn in (env.mv, env.live):
                conn.executemany("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?)", rows)
                conn.commit()
            env.register()
            env.check(self, "initial population")
            env.apply([("DELETE FROM t WHERE id = 42", ()), _ins(100, 4, None, None, None, 1)])
            env.check(self, "after DML")
        finally:
            env.close()

    def test_adversarial_names_aliases_and_derived_stars(self) -> None:
        """Shapes the lowering must keep exact or refuse loudly: a derived-table
        ``SELECT *`` whose hidden column collides with a GROUP BY alias, user
        columns named like the generated ones, and any alias named OLD/NEW
        (trigger-record names; a column alias of that name stays fine)."""
        schema = (
            "CREATE TABLE ck (id INTEGER PRIMARY KEY, k INTEGER, x INTEGER);"
            "CREATE TABLE sh (id INTEGER PRIMARY KEY, __mv_g0 INTEGER, __mv_dv INTEGER, x INTEGER);"
            "CREATE TABLE oa (id INTEGER PRIMARY KEY, g INTEGER, x INTEGER);"
        )
        views = {
            "v_star": (
                "SELECT x AS k, BIT_XOR(DISTINCT x) AS bx FROM "
                "(SELECT * FROM ck UNION ALL SELECT * FROM ck WHERE 0) AS d GROUP BY k"
            ),
            "v_shadow": "SELECT __mv_g0, BIT_XOR(DISTINCT x) AS bx, BIT_XOR(DISTINCT __mv_dv) AS bd FROM sh GROUP BY __mv_g0",
            "v_oldcol": "SELECT g AS new, MIN(x) AS m, COUNT(DISTINCT x) AS c FROM oa GROUP BY g",
        }
        mv, live = _connect(), _connect()
        try:
            MaterializedViewManager.configure_sqlite_connection(mv)
            for c in (mv, live):
                c.executescript(schema)
            register_reference_aggregates(live)
            rows = [
                ("INSERT INTO ck VALUES (?, ?, ?)", (1, 1, 1)),
                ("INSERT INTO ck VALUES (?, ?, ?)", (2, 1, 2)),
                ("INSERT INTO sh VALUES (?, ?, ?, ?)", (1, 1, 1, 1)),
                ("INSERT INTO sh VALUES (?, ?, ?, ?)", (2, 2, 4, 2)),
                ("INSERT INTO oa VALUES (?, ?, ?)", (1, 1, 1)),
                ("INSERT INTO oa VALUES (?, ?, ?)", (2, 1, 5)),
                ("INSERT INTO oa VALUES (?, ?, ?)", (3, 2, 0)),
            ]
            for sql, p in rows:
                mv.execute(sql, p)
                live.execute(sql, p)
            mv.commit()
            live.commit()
            mgr = MaterializedViewManager(mv, dialect=Dialect.SQLITE)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", MatviewDiagnosticWarning)
                for name, sel in views.items():
                    mgr.register_view(f"CREATE VIEW {name} AS {sel};", accept_limitations=OPT_IN)

            def check(step: str) -> None:
                for name, sel in views.items():
                    got = mv.execute(f"SELECT * FROM {name}").fetchall()
                    want = live.execute(sel).fetchall()
                    self.assertTrue(
                        _same_rows(got, want), f"{step}: {name}\n  MV   {sorted(got, key=repr)}\n  LIVE {sorted(want, key=repr)}"
                    )

            check("initial")
            for sql in (
                "DELETE FROM oa WHERE id = 1",
                "UPDATE sh SET x = 3 WHERE id = 1",
                "INSERT INTO ck VALUES (3, 1, 6)",
                "UPDATE oa SET x = 7 WHERE id = 3",
            ):
                mv.execute(sql)
                live.execute(sql)
                mv.commit()
                live.commit()
                check(sql)
            # Loud refusals instead of silently wrong results: any table/join/subquery/CTE alias
            # named OLD or NEW (any case, any quoting, qualified or not, whatever the aggregate),
            # a FROM-less aggregate with WHERE, and window forms of the emulated aggregates.
            refused = [
                "SELECT g, VAR_POP(DISTINCT x) AS v FROM oa AS NEW GROUP BY g",
                "SELECT new.g AS g, BOOL_OR(DISTINCT new.x) AS r FROM oa AS new GROUP BY new.g",
                "SELECT old.g, BIT_OR(DISTINCT old.x) AS r FROM oa AS old GROUP BY old.g",
                "SELECT OLD.g, MAX(OLD.x) AS m FROM oa AS OLD GROUP BY OLD.g",
                'SELECT g, SUM("new".x) AS s FROM oa AS "new" GROUP BY g',
                "SELECT g, VAR_POP(old.x) AS s FROM oa AS `old` GROUP BY g",
                "SELECT a.g, COUNT(*) AS c FROM oa AS a JOIN oa AS New ON New.id = a.id GROUP BY a.g",
                "SELECT d.g, SUM(d.x) AS s FROM (SELECT g, x FROM oa) AS d GROUP BY d.g HAVING SUM(d.x) > (SELECT MAX(x) FROM oa AS old)",
                "SELECT g, EXISTS (SELECT BIT_XOR(DISTINCT 7) WHERE 0) AS e FROM oa",
                "SELECT id, BOOL_OR(x) OVER w AS r FROM oa WINDOW w AS (PARTITION BY g)",
                "SELECT id, VAR_POP(x) OVER (PARTITION BY g) AS r FROM oa",
                "SELECT id, BIT_XOR(x) OVER (PARTITION BY g) AS r FROM oa",
            ]
            # (with the float opt-in, so the refusal is the OLD/NEW or window one, not the float one)
            for sel in refused:
                with self.assertRaises(UnsupportedMaterializedViewError, msg=sel) as ctx:
                    mgr.register_view(f"CREATE VIEW v_refused AS {sel};", accept_limitations=OPT_IN)
                self.assertNotEqual(getattr(ctx.exception, "diagnostic", None) and ctx.exception.diagnostic.code,
                                    FLOAT_PLAN_DEPENDENT_REFUSED, sel)
            # A base table literally named old/new (any case, any quoting) is refused too.
            for tname in ('"old"', "New", '"NEW"', "`old`"):
                mv.execute(f"CREATE TABLE {tname} (id INTEGER PRIMARY KEY, g INTEGER, x INTEGER)")
                mv.commit()
                for sel in (
                    f"SELECT g, MAX(x) AS m FROM {tname} GROUP BY g",
                    f"SELECT g, BIT_XOR(DISTINCT x) AS b FROM {tname} GROUP BY g",
                    f"SELECT a.g, COUNT(*) AS c FROM oa AS a JOIN {tname} AS o ON o.id = a.id GROUP BY a.g",
                ):
                    with self.assertRaises(UnsupportedMaterializedViewError, msg=sel):
                        mgr.register_view(f"CREATE VIEW v_refused AS {sel};", accept_limitations=OPT_IN)
                mv.execute(f"DROP TABLE {tname}")
                mv.commit()
        finally:
            mv.close()
            live.close()

    def test_collated_and_expression_group_by(self) -> None:
        """GROUP BY ordinal/alias with COLLATE NOCASE and an expression alias.

        The key of a NOCASE group is the value of an arbitrary member row (SQL
        leaves it unspecified), so keys are compared case-folded; values are
        compared exactly."""
        env = _Env(COLLATED_VIEWS, seed_rows=False)
        try:
            for conn in (env.mv, env.live):
                conn.executemany(
                    "INSERT INTO tc VALUES (?, ?, ?)",
                    [(1, "a", 1.0), (2, "A", 1.0), (3, "A", 3.0), (4, "b", 0.5), (5, "B", 4.0)],
                )
                conn.commit()
            env.register()

            def fold(r: Tuple[Any, ...]) -> Tuple[Any, ...]:
                return (r[0].lower() if isinstance(r[0], str) else r[0],) + tuple(r[1:])

            env.check(self, "initial", key=fold)
            env.apply([("INSERT INTO tc VALUES (6, 'a', 2.5)", ())])
            env.check(self, "insert into collated group", key=fold)
            env.apply([("DELETE FROM tc WHERE id = 2", ())])
            env.check(self, "delete one of two duplicates in a collated group", key=fold)
            env.apply([("UPDATE tc SET g = 'B' WHERE id = 1", ())])
            env.check(self, "move between collated groups", key=fold)
        finally:
            env.close()

    def test_aliased_base_table_incremental_backfill(self) -> None:
        """The backfill chunk filter is qualified like the group recompute that
        embeds it (`FROM t AS a`): a bare `t.id` failed the backfill with
        "no such column"."""
        for views in (
            {"mv_al_sum": "SELECT a.g, SUM(a.x) AS s, COUNT(*) AS c FROM tc AS a GROUP BY a.g"},
            {"mv_al_var": "SELECT a.g, VAR_POP(DISTINCT a.x) AS v, COUNT(*) AS c FROM tc AS a GROUP BY a.g"},
        ):
            env = _Env(views, seed_rows=False)
            try:
                for conn in (env.mv, env.live):
                    conn.executemany(
                        "INSERT INTO tc VALUES (?, ?, ?)", [(i, "abc"[i % 3], i * 0.25) for i in range(1, 9)]
                    )
                    conn.commit()
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    for name, select_sql in views.items():
                        env.mgr.register_view(
                            f"CREATE VIEW {name} AS {select_sql};", incremental_backfill=True, accept_limitations=OPT_IN
                        )
                env.check(self, "after backfill")
                env.apply([("INSERT INTO tc VALUES (20, 'a', 2.5)", ()), ("DELETE FROM tc WHERE id = 1", ())])
                env.check(self, "after DML")
            finally:
                env.close()

    def test_maintenance_strategy_per_shape(self) -> None:
        """The strategy actually chosen is part of the contract (tier standing
        order: never worse than recorded here). Grouped DISTINCT/FILTER
        VAR/STDDEV/BIT/BOOL are maintained by group-scoped recompute (Tier 2,
        history independent); non-DISTINCT shapes by the Tier 1 fold. Global
        DISTINCT aggregates and views with CTEs, derived tables or correlated
        subqueries are recomputed from the original query on every write
        (Tier 3, exact by construction): a known exclusion (TODO.md, SQLite
        DISTINCT VAR/STDDEV/BIT maintenance tiers) that must shrink, never
        grow, and that is announced at registration (never silent)."""
        tier3 = {
            # Global DISTINCT statistical/bitwise aggregates are known algebraic
            # families that cannot be folded without GROUP BY; they take
            # FULL_REFRESH_FALLBACK (never a misnamed UNRECOGNIZED_AGGREGATE_FULL_REFRESH).
            "mv_glob": "global aggregate (no GROUP BY)",
            "mv_filt_glob": "global aggregate (no GROUP BY)",
            "mv_cte": "uses a CTE",
            "mv_cte_all": "uses a CTE",
            "mv_cte_every": "uses a CTE",
            "mv_corr_sel": "correlated) scalar subquery",
            "mv_corr_whr": "correlated) scalar subquery",
            "mv_nested_from": "derived table",
        }
        # Every view but these three aggregates VAR/STDDEV or SUM over the non-STRICT REAL x, so it
        # registered only under the explicit float opt-in and carries its limitation; a float view on
        # the full-refresh path announces FLOAT_RELAXED_REFRESH instead of FULL_REFRESH_FALLBACK.
        float_free = {"mv_nested_from", "mv_t1_bit_bool", "mv_t1_glob_filt"}
        for name, plan in self.env.plans.items():
            self.assertEqual(
                "FLOAT_REASSOCIATION_ALLOWED" in {lim.code for lim in plan.limitations}, name not in float_free, name
            )
        codes: Dict[str, str] = {n: "FLOAT_RELAXED_REFRESH" for n in tier3 if n not in float_free}
        relaxed_full_lead = "relaxed result allowed: using strategy full refresh of the original query. "
        # Cheaper is fine (the set may shrink); a new Tier 3 fallback must fail.
        got = {n for n, p in self.env.plans.items() if p.strategy == MaintenanceStrategy.ATOMIC_QUERY_SYNC}
        self.assertLessEqual(got, set(tier3), "new Tier 3 (atomic_query_sync) fallback")
        lead = "exact result required: falling back to strategy full refresh of the original query. "
        for name, reason in tier3.items():
            if name not in got:
                self.assertEqual(tuple(self.env.plans[name].strategy_diagnostics), (), name)
                continue
            diags = self.env.plans[name].strategy_diagnostics
            self.assertEqual([d.code for d in diags], [codes.get(name, "FULL_REFRESH_FALLBACK")], name)
            self.assertEqual(diags[0].view, name)
            self.assertEqual(diags[0].strategy, DiagnosticStrategy.FULL_REFRESH, name)
            self.assertIn("Cost:", diags[0].message, name)
            if name in codes:
                self.assertTrue(diags[0].message.startswith(relaxed_full_lead), diags[0].message)
                self.assertIn("FLOAT_REASSOCIATION_ALLOWED", diags[0].message, name)
                continue
            self.assertTrue(diags[0].message.startswith(lead), diags[0].message)
            self.assertIn(reason, diags[0].message, name)
            self.assertIn("To change it:", diags[0].message, name)
        # Emitted at registration as Python warnings carrying the Diagnostic, once per fallback view.
        # mv_nested_whr is Tier 2 with a self-referencing scalar subquery on t, so writes to t
        # fall back to full refresh and are announced with TIER2_SOURCE_TABLE_FULL_REFRESH.
        full = [(d.view, d.code) for d in self.env.diagnostics if d.strategy == DiagnosticStrategy.FULL_REFRESH]
        expected_full = [(n, codes.get(n, "FULL_REFRESH_FALLBACK")) for n in got]
        if "mv_nested_whr" in self.env.plans:
            expected_full.append(("mv_nested_whr", "TIER2_SOURCE_TABLE_FULL_REFRESH"))
        self.assertEqual(sorted(full), sorted(expected_full))
        for d in self.env.diagnostics:
            if d.strategy == DiagnosticStrategy.FULL_REFRESH:
                continue
            self.assertEqual(d.strategy, DiagnosticStrategy.GROUP_SCOPED_RECOMPUTE, d.view)
            self.assertEqual(self.env.plans[d.view].strategy, MaintenanceStrategy.GROUP_SCOPED_DELTA, d.view)
            if d.code == "FLOAT_RELAXED_MAINTENANCE":
                self.assertTrue(d.message.startswith("relaxed result allowed: using strategy "), d.message)
                continue
            self.assertTrue(d.message.startswith("exact result required: falling back to strategy "), d.message)
        # Every Tier 2 grouped DISTINCT view is announced consistently with
        # DISTINCT_AGGREGATE_GROUP_RECOMPUTE (never misnamed UNRECOGNIZED_AGGREGATE_GROUP_RECOMPUTE,
        # never silent).
        group_lead = "exact result required: falling back to strategy group-scoped recompute. "
        for name in ("mv_grp", "mv_filt", "mv_lj", "mv_lj_all", "mv_alias", "mv_having", "mv_expr_g", "mv_ord_g"):
            plan = self.env.plans[name]
            self.assertEqual(plan.strategy, MaintenanceStrategy.GROUP_SCOPED_DELTA, name)
            self.assertEqual(
                [d.code for d in plan.strategy_diagnostics],
                ["DISTINCT_AGGREGATE_GROUP_RECOMPUTE", "FLOAT_RELAXED_MAINTENANCE"],
                f"{name}: {plan.strategy_diagnostics!r}",
            )
            relaxed = plan.strategy_diagnostics[1]
            self.assertEqual(relaxed.strategy, DiagnosticStrategy.GROUP_SCOPED_RECOMPUTE, name)
            self.assertTrue(
                relaxed.message.startswith("relaxed result allowed: using strategy group-scoped recompute. "),
                relaxed.message,
            )
            diag = plan.strategy_diagnostics[0]
            self.assertEqual(diag.strategy, DiagnosticStrategy.GROUP_SCOPED_RECOMPUTE, name)
            self.assertTrue(diag.message.startswith(group_lead), diag.message)
            self.assertNotIn("VARIANCE_POP", diag.message, name)
            self.assertTrue(diag.expressions, name)
        for name in ("mv_t1_bit_bool", "mv_t1_glob_filt"):
            self.assertEqual(self.env.plans[name].strategy, MaintenanceStrategy.ALGEBRAIC_DELTA, name)
            self.assertEqual(tuple(self.env.plans[name].strategy_diagnostics), (), name)

    def test_distinct_group_recompute_diagnostics_consistent_across_aggregates_and_dialects(self) -> None:
        """Every grouped DISTINCT aggregate routed to group-scoped recompute gets
        DISTINCT_AGGREGATE_GROUP_RECOMPUTE naming the DISTINCT calls -- never
        misnamed UNRECOGNIZED_AGGREGATE_GROUP_RECOMPUTE and never silent."""
        from matview_sync import generate_materialized_view

        sqlite_cases = [
            ("SELECT g, VAR_POP(DISTINCT x) AS r FROM t GROUP BY g", ("VAR_POP(DISTINCT x)",)),
            ("SELECT g, VARIANCE_POP(DISTINCT x) AS r FROM t GROUP BY g", ("VAR_POP(DISTINCT x)",)),
            ("SELECT g, VAR_SAMP(DISTINCT x) AS r FROM t GROUP BY g", ("VAR_SAMP(DISTINCT x)",)),
            ("SELECT g, VARIANCE_SAMP(DISTINCT x) AS r FROM t GROUP BY g", ("VAR_SAMP(DISTINCT x)",)),
            ("SELECT g, STDDEV_POP(DISTINCT x) AS r FROM t GROUP BY g", ("STDDEV_POP(DISTINCT x)",)),
            ("SELECT g, STDDEV_SAMP(DISTINCT x) AS r FROM t GROUP BY g", ("STDDEV_SAMP(DISTINCT x)",)),
            ("SELECT g, BIT_AND(DISTINCT b) AS r FROM t GROUP BY g", ("BIT_AND(DISTINCT b)",)),
            ("SELECT g, BIT_OR(DISTINCT b) AS r FROM t GROUP BY g", ("BIT_OR(DISTINCT b)",)),
            ("SELECT g, BIT_XOR(DISTINCT b) AS r FROM t GROUP BY g", ("BIT_XOR(DISTINCT b)",)),
            ("SELECT g, BOOL_AND(DISTINCT flag) AS r FROM t GROUP BY g", ("BOOL_AND(DISTINCT flag)",)),
            ("SELECT g, BOOL_OR(DISTINCT flag) AS r FROM t GROUP BY g", ("BOOL_OR(DISTINCT flag)",)),
            ("SELECT g, MIN(DISTINCT x) AS r FROM t GROUP BY g", ("MIN(DISTINCT x)",)),
            ("SELECT g, COUNT(DISTINCT x) FILTER (WHERE active = 1) AS r FROM t GROUP BY g", ("COUNT(DISTINCT x) FILTER (WHERE active = 1)",)),
            ("SELECT g, SUM(x) AS s FROM t GROUP BY g HAVING VAR_POP(DISTINCT x) > 0", ("VAR_POP(DISTINCT x)",)),
            ("SELECT d.g, COUNT(DISTINCT t.x) AS r FROM d JOIN t ON d.g = t.g GROUP BY d.g", ("COUNT(DISTINCT t.x)",)),
            (
                "SELECT g, VAR_POP(DISTINCT x) AS vp, STDDEV_SAMP(DISTINCT x) AS ss, BIT_XOR(DISTINCT b) AS bx FROM t GROUP BY g",
                ("BIT_XOR(DISTINCT b)", "STDDEV_SAMP(DISTINCT x)", "VAR_POP(DISTINCT x)"),
            ),
        ]
        # VAR/STDDEV (any argument) and SUM over the non-STRICT REAL x are refused by default, even with
        # ignore_limitations=True; under the explicit opt-in they keep the same strategy and add the
        # FLOAT_RELAXED_MAINTENANCE announcement. BIT/BOOL/MIN/COUNT need no opt-in.
        float_free = {
            "SELECT g, BIT_AND(DISTINCT b) AS r FROM t GROUP BY g",
            "SELECT g, BIT_OR(DISTINCT b) AS r FROM t GROUP BY g",
            "SELECT g, BIT_XOR(DISTINCT b) AS r FROM t GROUP BY g",
            "SELECT g, BOOL_AND(DISTINCT flag) AS r FROM t GROUP BY g",
            "SELECT g, BOOL_OR(DISTINCT flag) AS r FROM t GROUP BY g",
            "SELECT g, MIN(DISTINCT x) AS r FROM t GROUP BY g",
            "SELECT g, COUNT(DISTINCT x) FILTER (WHERE active = 1) AS r FROM t GROUP BY g",
            "SELECT d.g, COUNT(DISTINCT t.x) AS r FROM d JOIN t ON d.g = t.g GROUP BY d.g",
            "SELECT g, COUNT(DISTINCT x) AS c FROM t GROUP BY g",
        }

        def compile_sqlite(sel: str) -> Any:
            view = f"CREATE VIEW v AS {sel};"
            if sel in float_free:
                return generate_materialized_view(SCHEMA, view, dialect=Dialect.SQLITE)
            for ignore in (False, True):
                with self.assertRaises(DiagnosedRefusal) as ctx:
                    generate_materialized_view(SCHEMA, view, dialect=Dialect.SQLITE, ignore_limitations=ignore)
                self.assertEqual(ctx.exception.diagnostic.code, FLOAT_PLAN_DEPENDENT_REFUSED, (sel, ignore))
            return generate_materialized_view(SCHEMA, view, dialect=Dialect.SQLITE, accept_limitations=OPT_IN)

        for sel, exp_exprs in sqlite_cases:
            with self.subTest(dialect="sqlite", sel=sel):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", MatviewDiagnosticWarning)
                    warnings.simplefilter("ignore", EngineLimitationWarning)
                    plan = compile_sqlite(sel)
                self.assertEqual(plan.strategy, MaintenanceStrategy.GROUP_SCOPED_DELTA)
                self.assertEqual(
                    [d.code for d in plan.strategy_diagnostics],
                    ["DISTINCT_AGGREGATE_GROUP_RECOMPUTE"] + ([] if sel in float_free else ["FLOAT_RELAXED_MAINTENANCE"]),
                )
                self.assertEqual(plan.strategy_diagnostics[0].expressions, exp_exprs)
                self.assertIsNotNone(plan.diagnostics)
                assert plan.diagnostics is not None
                self.assertEqual(plan.diagnostics.fallback_reason, plan.strategy_diagnostics[0].message)
                for e in exp_exprs:
                    self.assertIn(e, plan.strategy_diagnostics[0].message)
                self.assertNotIn("VARIANCE_POP", plan.strategy_diagnostics[0].message)
                self.assertNotIn("VARIANCE(", plan.strategy_diagnostics[0].message)

        # Single-table COUNT(DISTINCT)/SUM(DISTINCT) stay Tier 1 algebraic with no fallback diagnostic.
        for sel in (
            "SELECT g, COUNT(DISTINCT x) AS c FROM t GROUP BY g",
            "SELECT g, SUM(DISTINCT x) AS s FROM t GROUP BY g",
        ):
            with self.subTest(dialect="sqlite_tier1", sel=sel):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", EngineLimitationWarning)
                    plan = compile_sqlite(sel)
                self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
                # No fallback diagnostic; SUM over the non-STRICT REAL x only carries the announcement of
                # the explicit float opt-in used by compile_sqlite.
                self.assertEqual(
                    [d.code for d in plan.strategy_diagnostics],
                    [] if sel in float_free else ["FLOAT_RELAXED_MAINTENANCE"],
                )

        # PostgreSQL & MySQL grouped DISTINCT non-algebraic shapes also announce DISTINCT_AGGREGATE_GROUP_RECOMPUTE.
        pg_schema = "CREATE TABLE t (id INT PRIMARY KEY, g INT, x INT, b INT, active INT);"
        for dialect, sel, exp_exprs in (
            (Dialect.POSTGRES, "SELECT g, MIN(DISTINCT x) AS r FROM t GROUP BY g", ("MIN(DISTINCT x)",)),
            (Dialect.POSTGRES, "SELECT g, BIT_XOR(DISTINCT b) AS r FROM t GROUP BY g", ("BIT_XOR(DISTINCT b)",)),
            (Dialect.POSTGRES, "SELECT g, COUNT(DISTINCT x) FILTER (WHERE active = 1) AS r FROM t GROUP BY g", ("COUNT(DISTINCT x) FILTER (WHERE active = 1)",)),
            ("mysql:8.4", "SELECT g, MIN(DISTINCT x) AS r FROM t GROUP BY g", ("MIN(DISTINCT x)",)),
            ("mysql:8.4", "SELECT g, BIT_XOR(DISTINCT b) AS r FROM t GROUP BY g", ("BIT_XOR(DISTINCT b)",)),
        ):
            with self.subTest(dialect=dialect, sel=sel):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    plan = generate_materialized_view(
                        pg_schema,
                        f"CREATE VIEW v AS {sel};",
                        dialect=dialect,
                        ignore_limitations=True,
                    )
                self.assertEqual(plan.strategy, MaintenanceStrategy.GROUP_SCOPED_DELTA)
                self.assertEqual([d.code for d in plan.strategy_diagnostics], ["DISTINCT_AGGREGATE_GROUP_RECOMPUTE"])
                self.assertEqual(plan.strategy_diagnostics[0].expressions, exp_exprs)

    def test_float_statistics_are_correctly_rounded(self) -> None:
        """Over ordinary two-decimal inputs and arbitrary group cardinalities,
        both DISTINCT/FILTER and non-DISTINCT VAR_*/STDDEV_* views must be
        bit-identical to the exact rational reference (single rounding)."""
        views = {
            "mv_dec": (
                "SELECT g, VAR_POP(DISTINCT x) AS vp, VAR_SAMP(DISTINCT x) AS vs, "
                "STDDEV_POP(DISTINCT x) AS sp, STDDEV_SAMP(DISTINCT x) AS ss FROM t GROUP BY g"
            ),
            "mv_dec_f": "SELECT g, VAR_POP(DISTINCT x) FILTER (WHERE active = 1) AS vp_f FROM t GROUP BY g",
            "mv_dec_plain": (
                "SELECT g, VAR_POP(x) AS vp, VAR_SAMP(x) AS vs, "
                "STDDEV_POP(x) AS sp, STDDEV_SAMP(x) AS ss FROM t GROUP BY g"
            ),
        }
        rng = random.Random(7)
        env = _Env(views)
        try:
            env.register()
            for i in range(1, 40):
                env.apply([_ins(i, rng.choice([1, 2]), round(rng.uniform(-100, 100), 2), None, None, rng.randint(0, 1))])
                env.check(self, f"decimal insert {i}")
            # Exercise UPDATE and DELETE retraction over non-dyadic decimals too.
            env.apply([("UPDATE t SET x = 0.1 WHERE id IN (1, 3, 5)", ())])
            env.check(self, "decimal update")
            env.apply([("DELETE FROM t WHERE id % 3 = 0", ())])
            env.check(self, "decimal delete")
        finally:
            env.close()


if __name__ == "__main__":
    unittest.main()

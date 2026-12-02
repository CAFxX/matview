#!/usr/bin/env python3
"""Exhaustive Adversarial Boundary and Precision Verification for the Differential Oracle.

Covers all remaining P0 differential oracle contracts:
1. Severe floating-point cancellation (1e15 + delta - 1e15, catastrophic subtraction in SUM/AVG deltas).
2. High offsets with tiny increments, signed zero (-0.0 vs +0.0), NaN/Inf handling, overflow/underflow boundaries.
3. Subnormal / tiny magnitudes (1e-308, 1e-12, underflow to zero, ULP tracking across zero).
4. Large aggregates (10^9-10^15 SUM/AVG bounds, exact integer vs float vs Decimal precision boundaries across
   PostgreSQL NUMERIC, MySQL DECIMAL, SQLite REAL).
5. Values differing only beyond current rounding precision vs values differing strictly within tolerance
   (proving the oracle rejects meaningful mismatches while handling approximate-float tolerances intentionally
   without silent false positives).
"""

from __future__ import annotations

from decimal import Decimal, localcontext
import math
import sqlite3
import struct
import sys
import unittest
from typing import Any, List, Optional, Sequence, Tuple

from matview.diagnostics import DiagnosedRefusal
from matview_sync import (
    parse_table_schema,
    Dialect,
    generate_materialized_view,
    install_materialized_view_sqlite,
)
from test_matview_sync import (
    FLOAT_OPT_IN,
    VALUE_NOT_COMPARED,
    NumericTolerance,
    _ORDER_SENSITIVE_OPT_IN_VIEWS,
    _verify_external_db_mv,
    _order_sensitive_projection_indices,
    _float_ulp_distance,
    _numeric_values_equal,
    _values_equal,
    _rows_equal,
    _query_column_tolerances,
    _AGGREGATE_NUMERIC_TOLERANCES,
    _statement_keeps_table_definitions,
    Dialect,
)

# The differential oracle no longer applies any budget to SUM/TOTAL/AVG
# (exact on every engine). These tests verify the NumericTolerance mechanism
# itself with an explicit SUM-like budget, as a caller could still supply one.
_SUM_LIKE_BUDGET = NumericTolerance(absolute=1e-12, relative=4.5e-16, max_ulps=8)
# SQLite SUM/AVG/TOTAL not provably INTEGER (and VAR/STDDEV) are refused by
# default (FLOAT_PLAN_DEPENDENT_REFUSED): maintenance tests opt in per code.
SQLITE_FLOAT_ACCEPT = ["FLOAT_REASSOCIATION_ALLOWED"]


class NoLiveStatisticsExclusionTests(unittest.TestCase):
    """libSQL has no native statistical aggregate (and cannot register the
    UDF the other SQLite engines use), so a VAR/STDDEV view has no live view
    there: such views are excluded from the libSQL differential by name, with
    that reason. Everything else on libSQL, and every engine, is compared."""

    def test_exclusion_is_named_and_limited(self) -> None:
        import os
        from unittest import mock

        from test_matview_sync import NO_LIVE_STATISTICAL_AGGREGATE, NoLiveView, _live_reference_select

        schema = parse_table_schema("CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, w INTEGER)")
        # Non-STRICT SQLite: these aggregates are refused by default; opt in.
        accept = ["FLOAT_REASSOCIATION_ALLOWED"]
        stat = generate_materialized_view(
            schema, "CREATE VIEW v AS SELECT g, VAR_POP(w) AS vp FROM t GROUP BY g", accept_limitations=accept
        )
        sd = generate_materialized_view(
            schema, "CREATE VIEW v2 AS SELECT g, STDDEV_SAMP(w) AS sd FROM t GROUP BY g", accept_limitations=accept
        )
        plain = generate_materialized_view(
            schema, "CREATE VIEW v3 AS SELECT g, SUM(w) AS s FROM t GROUP BY g", accept_limitations=accept
        )
        with mock.patch.dict(os.environ, {"SQLITE_COMPAT_ENGINE": "libsql"}):
            for plan in (stat, sd):
                ref = _live_reference_select(plan, plan.view_spec.raw_select_sql, Dialect.SQLITE)
                self.assertIsInstance(ref, NoLiveView)
                self.assertEqual(ref.reason, NO_LIVE_STATISTICAL_AGGREGATE)
            self.assertIsInstance(_live_reference_select(plain, plain.view_spec.raw_select_sql, Dialect.SQLITE), str)
        for engine in ("", "apsw", "sqlcipher"):
            with mock.patch.dict(os.environ, {"SQLITE_COMPAT_ENGINE": engine}):
                self.assertIsInstance(_live_reference_select(stat, stat.view_spec.raw_select_sql, Dialect.SQLITE), str)


class PgCatalogTranspileTests(unittest.TestCase):
    """The SQLite emulation of PostgreSQL statement-level bodies must understand
    the schema-qualified spellings the planner emits (`pg_catalog.text`,
    `pg_catalog.octet_length`): the scale-3 fuzz seed 20261106 failed on SQLite,
    APSW and (through the transpiled batch) MySQL 8.4 with a syntax error on a
    UNION ALL key `ROW(...)::pg_catalog.text`."""

    def test_row_key_and_catalog_names_run_on_sqlite(self) -> None:
        from test_matview_sync import _transpile_pg_expr_to_sqlite

        sql = _transpile_pg_expr_to_sqlite(
            "SELECT ROW(('V:' || pg_catalog.octet_length(CAST('B0' AS pg_catalog.text)) || ':' || "
            "CAST('B0' AS pg_catalog.text)), (x)::pg_catalog.text)::pg_catalog.text FROM (SELECT 'abc' AS x)"
        )
        self.assertNotIn("pg_catalog", sql)
        self.assertNotIn("ROW(", sql.upper())
        conn = sqlite3.connect(":memory:")
        conn.create_function("PG_ROW_KEY", -1, lambda *a: "(" + ",".join(map(str, a)) + ")")
        self.assertEqual(conn.execute(sql).fetchall(), [("(V:2:B0,abc)",)])


class SqliteStatisticsExactReferenceTests(unittest.TestCase):
    """SQLite VAR/STDDEV maintenance against exact references: the variance
    over the exact row values in rational arithmetic (fractions.Fraction),
    rounded once to the nearest binary64 float (STDDEV: exact integer square
    root of the scaled exact rational variance, rounded once without double
    rounding). Deterministic datasets whose correctly rounded result the
    maintained value must reproduce bit-for-bit."""

    @staticmethod
    def _exact(values, sample: bool, sqrt: bool):
        from fractions import Fraction

        vals = []
        for v in values:
            if v is None:
                continue
            if isinstance(v, float) and not math.isfinite(v):
                return None
            vals.append(Fraction(v))
        n = len(vals)
        if n == 0 or (sample and n < 2):
            return None
        mean = sum(vals, Fraction(0)) / n
        var = sum(((v - mean) ** 2 for v in vals), Fraction(0)) / (n - 1 if sample else n)
        if not sqrt:
            try:
                return float(var)
            except OverflowError:
                return float("inf")
        if var == 0:
            return 0.0
        p, q = var.numerator, var.denominator
        e_v = p.bit_length() - q.bit_length()
        if (p << max(0, -e_v)) < (q << max(0, e_v)):
            e_v -= 1
        e_s = e_v // 2
        if e_s > 1023:
            return float("inf")
        l_s = max(e_s - 52, -1074)
        shift = -2 * (l_s - 1)
        num, den = (p << shift, q) if shift >= 0 else (p, q << (-shift))
        w, rem_div = divmod(num, den)
        y = math.isqrt(w)
        rem_sqrt = w - y * y
        sig, rbit = y >> 1, y & 1
        sticky = 1 if (rem_sqrt > 0 or rem_div > 0) else 0
        inc = 1 if (rbit == 1 and (sticky == 1 or (sig & 1) == 1)) else 0
        try:
            return math.ldexp(float(sig + inc), l_s)
        except OverflowError:
            return float("inf")

    @staticmethod
    def _exact_rational_var(values, sample: bool):
        from fractions import Fraction

        vals = []
        for v in values:
            if v is None:
                continue
            if isinstance(v, float) and not math.isfinite(v):
                return None
            vals.append(Fraction(v))
        n = len(vals)
        if n == 0 or (sample and n < 2):
            return None
        mean = sum(vals, Fraction(0)) / n
        return sum(((v - mean) ** 2 for v in vals), Fraction(0)) / (n - 1 if sample else n)

    def _assert_ieee_interval_exact(self, got, values, sample: bool, is_stddev: bool, ctx) -> None:
        """Independent IEEE-754 binary64 rounding check using exact rational
        midpoint intervals (no math.isqrt shared with the implementation)."""
        import struct
        import sys
        from fractions import Fraction

        exact_v = self._exact_rational_var(values, sample)
        if exact_v is None:
            self.assertIsNone(got, ctx)
            return
        self.assertIsInstance(got, float, ctx)
        self.assertFalse(math.isnan(got), ctx)
        self.assertGreaterEqual(got, 0.0, ctx)
        max_f = sys.float_info.max
        ovf_mid = Fraction(max_f) + Fraction(math.ulp(max_f)) / 2
        ovf_bound = ovf_mid * ovf_mid if is_stddev else ovf_mid
        if math.isinf(got):
            # max_f has odd significand LSB 1, so the tie at ovf_mid rounds to +Inf.
            self.assertGreaterEqual(exact_v, ovf_bound, ctx)
            return
        self.assertLess(exact_v, ovf_bound, ctx)
        if got == 0.0:
            self.assertGreater(math.copysign(1.0, got), 0.0, ctx)
            hi_mid = Fraction(math.nextafter(0.0, math.inf)) / 2
            hi_bound = hi_mid * hi_mid if is_stddev else hi_mid
            self.assertLessEqual(exact_v, hi_bound, ctx)
            return
        bits = struct.unpack(">Q", struct.pack(">d", got))[0]
        lsb_even = (bits & 1) == 0
        lo_mid = (Fraction(math.nextafter(got, -math.inf)) + Fraction(got)) / 2
        hi_mid = (
            ovf_mid
            if got == max_f
            else (Fraction(got) + Fraction(math.nextafter(got, math.inf))) / 2
        )
        lo_bound = lo_mid * lo_mid if is_stddev else lo_mid
        hi_bound = hi_mid * hi_mid if is_stddev else hi_mid
        if lsb_even:
            self.assertGreaterEqual(exact_v, lo_bound, ctx)
            self.assertLessEqual(exact_v, hi_bound, ctx)
        else:
            self.assertGreater(exact_v, lo_bound, ctx)
            self.assertLess(exact_v, hi_bound, ctx)

    def test_maintained_statistics_equal_exact_references(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, w INTEGER)")
            conn.commit()
            from matview_sync import MaterializedViewManager

            mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=SQLITE_FLOAT_ACCEPT)
            plan = mgr.register_view(
                "CREATE VIEW v AS SELECT g, VAR_POP(w) AS vp, VAR_SAMP(w) AS vs, STDDEV_POP(w) AS sp, "
                "STDDEV_SAMP(w) AS ss FROM t GROUP BY g;"
            )
            # SQLite STDDEV lowering uses exact integer isqrt and never calls SQRT().
            from sqlglot import TokenType
            from matview.sql_frontend import _tokenize_sql

            def calls_sqrt(sql: str) -> bool:
                toks = _tokenize_sql(sql, read="sqlite")
                return any(
                    tok.text.upper() == "SQRT" and nxt.token_type == TokenType.L_PAREN
                    for tok, nxt in zip(toks, toks[1:])
                )

            self.assertFalse(calls_sqrt(plan.initial_populate_sql))
            for trig in plan.trigger_ddls:
                self.assertFalse(calls_sqrt(trig))

            def apply(sql, params=()):
                conn.execute(sql, params)
                conn.commit()

            steps = [("INSERT INTO t VALUES (?, ?, ?)", (i, i % 3, (i * 7) % 11 - 5)) for i in range(1, 25)]
            steps += [("UPDATE t SET w = w * 2 + 1 WHERE id = ?", (i,)) for i in range(1, 25, 5)]
            steps += [("DELETE FROM t WHERE id = ?", (i,)) for i in range(2, 25, 6)]
            steps += [("UPDATE t SET g = (g + 1) % 3 WHERE id = ?", (i,)) for i in range(3, 25, 7)]
            for sql, params in steps:
                apply(sql, params)
                rows = {}
                for g, w in conn.execute("SELECT g, w FROM t"):
                    rows.setdefault(g, []).append(w)
                got_rows = conn.execute("SELECT g, vp, vs, sp, ss FROM v").fetchall()
                self.assertEqual(len(got_rows), len(rows), (sql, params))
                got = {r[0]: r[1:] for r in got_rows}
                self.assertEqual(set(got), set(rows), sql)
                for g, vals in rows.items():
                    expected = (
                        self._exact(vals, False, False), self._exact(vals, True, False),
                        self._exact(vals, False, True), self._exact(vals, True, True),
                    )
                    self.assertEqual(got[g], expected, (sql, params, g, vals))
        finally:
            conn.close()

    def test_exact_rounding_decimals_extremes_ties_double_rounding_and_infinities(self) -> None:
        """Exercises decimals, catastrophic cancellation, extreme exponents,
        subnormals, DBL_MAX overflow (where VAR overflows to +Inf while
        STDDEV_POP stays finite), full int64, mixed INTEGER/REAL, exact
        round-to-nearest-even midpoint ties, STDDEV double-rounding traps,
        anti-shadowing column names, +/-Inf inputs, and chunked backfill."""
        from fractions import Fraction
        from matview_sync import MaterializedViewManager

        # Confirm our double-rounding trap genuinely differs under SQRT(fl(V)):
        # For [0, 1, 2, 5]: mean = 2, M2 = 4+1+0+9 = 14, VAR_SAMP = 14/3.
        trap_vals = [0, 1, 2, 5]
        trap_var = Fraction(14, 3)
        trap_double = math.sqrt(float(trap_var))
        trap_exact = self._exact(trap_vals, True, True)
        if trap_double == trap_exact:
            # Find a small deterministic integer set where math.sqrt(float(V)) != exact sqrt(V).
            for c in range(1, 30):
                cand = [0, 1, c]
                mv = sum((Fraction(x) - Fraction(sum(cand), 3)) ** 2 for x in cand) / 2
                if math.sqrt(float(mv)) != self._exact(cand, True, True):
                    trap_vals = cand
                    trap_double = math.sqrt(float(mv))
                    trap_exact = self._exact(cand, True, True)
                    break
        self.assertNotEqual(trap_double, trap_exact)

        datasets = {
            "dec_0123": [0.1, 0.2, 0.3],
            "cancel_1e12": [1e12 + 0.1, 1e12 + 0.2, 1e12 + 0.3],
            "huge_1e200": [1e200, 1e200 + 1e185, 1e200 + 2e185],
            "tiny_1e_200": [1e-200, 2e-200, 3e-200],
            "subnormal": [5e-324, 1e-323, 1.5e-323],
            "subnormal_tie_even": [0.0, 5e-324],
            "subnormal_tie_odd": [0.0, 1.5e-323],
            "subnormal_var_below_half": [0.0] * 6 + [2.0**-536],
            "subnormal_var_samp_below_half": [0.0, 0.0, 2.0**-537],
            "subnormal_var_samp_tie_even": [0.0, 2.0**-537],
            "subnormal_var_above_half": [0.0, 2.0**-537, 2.0**-537],
            "subnormal_stddev_below_half": [0.0, 0.0, 5e-324],
            "normal_tie_even": [0, (1 << 53) + 1],
            "normal_tie_odd": [0, (1 << 53) + 3],
            "int64_extremes": [-(1 << 63), (1 << 63) - 1],
            "int64_2_62": [1 << 62, (1 << 62) + 1, (1 << 62) + 2],
            "mixed_int_real": [(1 << 53) + 1, float(1 << 53)],
            "dbl_max_overflow": [1.7976931348623157e308, -1.7976931348623157e308],
            "stddev_carryout_inf": [1.7976931348623157e308, -1.7976931348623157e308, 1.5 * (2.0**998)],
            "double_round_trap": trap_vals,
            "single_inf": [float("inf")],
            "multi_inf": [float("-inf"), 1.0, 2.0],
            "single_finite": [0.1],
            "all_null": [None, None],
        }
        # Exponent-ladder start buckets of the exact value decomposition
        # (|x| in [2^-16, 2^16), [2^-64, 2^64), [2^-128, 2^128), the rest): each
        # bucket edge with its neighbours, so every value's limbs matter.
        for edge_exp in (16, -16, 64, -64, 128, -128):
            edge = 2.0 ** edge_exp
            datasets[f"ladder_edge_{edge_exp}"] = [
                math.nextafter(edge, 0.0), edge, math.nextafter(edge, math.inf), -edge,
            ]

        conn = sqlite3.connect(":memory:")
        try:
            # Deliberately name columns `a`, `e`, `st` to verify internal CTE
            # columns can never shadow user columns.
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, st TEXT NOT NULL, a, e)")
            conn.execute("CREATE TABLE j (id INTEGER PRIMARY KEY, st TEXT NOT NULL, k INTEGER NOT NULL)")
            rid = 1
            for grp, vals in datasets.items():
                conn.execute("INSERT INTO j VALUES (?, ?, 1)", (rid, grp))
                for v in vals:
                    conn.execute("INSERT INTO t VALUES (?, ?, ?, ?)", (rid, grp, v, v))
                    rid += 1
            conn.commit()

            mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=SQLITE_FLOAT_ACCEPT)
            mgr.register_view(
                "CREATE VIEW v_t1 AS SELECT st, VAR_POP(a) AS vp, VAR_SAMP(a) AS vs, "
                "STDDEV_POP(e) AS sp, STDDEV_SAMP(e) AS ss FROM t GROUP BY st;",
                incremental_backfill=True,
                batch_size=3,
            )
            mgr.register_view(
                "CREATE VIEW v_join AS SELECT j.st, VAR_POP(t.a) AS vp, STDDEV_SAMP(t.e) AS ss "
                "FROM j JOIN t ON t.st = j.st GROUP BY j.st;"
            )
            mgr.register_view(
                "CREATE VIEW v_uall AS SELECT st, VAR_POP(a) AS vp, STDDEV_POP(e) AS sp FROM ("
                "SELECT st, a, e FROM t WHERE id % 2 = 0 UNION ALL SELECT st, a, e FROM t WHERE id % 2 = 1"
                ") AS u GROUP BY st;"
            )

            def assert_all_match(step_label: str) -> None:
                live_groups = {}
                for grp, val in conn.execute("SELECT st, a FROM t"):
                    live_groups.setdefault(grp, []).append(val)
                rows_t1 = conn.execute("SELECT st, vp, vs, sp, ss FROM v_t1").fetchall()
                rows_join = conn.execute("SELECT st, vp, ss FROM v_join").fetchall()
                rows_uall = conn.execute("SELECT st, vp, sp FROM v_uall").fetchall()
                self.assertEqual(len(rows_t1), len(live_groups), (step_label, "t1_count"))
                self.assertEqual(len(rows_join), len(live_groups), (step_label, "join_count"))
                self.assertEqual(len(rows_uall), len(live_groups), (step_label, "uall_count"))
                got_t1 = {r[0]: r[1:] for r in rows_t1}
                got_join = {r[0]: r[1:] for r in rows_join}
                got_uall = {r[0]: r[1:] for r in rows_uall}
                self.assertEqual(set(got_t1), set(live_groups), step_label)
                self.assertEqual(set(got_join), set(live_groups), step_label)
                self.assertEqual(set(got_uall), set(live_groups), step_label)
                for grp, vals in live_groups.items():
                    exp_vp = self._exact(vals, False, False)
                    exp_vs = self._exact(vals, True, False)
                    exp_sp = self._exact(vals, False, True)
                    exp_ss = self._exact(vals, True, True)
                    self.assertEqual(got_t1[grp], (exp_vp, exp_vs, exp_sp, exp_ss), (step_label, "t1", grp, vals))
                    self.assertEqual(got_join[grp], (exp_vp, exp_ss), (step_label, "join", grp, vals))
                    self.assertEqual(got_uall[grp], (exp_vp, exp_sp), (step_label, "uall", grp, vals))
                    for got_v, smp, is_sd in (
                        (got_t1[grp][0], False, False),
                        (got_t1[grp][1], True, False),
                        (got_t1[grp][2], False, True),
                        (got_t1[grp][3], True, True),
                    ):
                        self._assert_ieee_interval_exact(
                            got_v, vals, smp, is_sd, (step_label, grp, smp, is_sd)
                        )

            assert_all_match("initial_backfill")

            # Live trigger DML: insert into new group with +Inf, insert into
            # existing decimal/tie groups, update, delete, rollback.
            conn.execute("INSERT INTO j VALUES (900, 'new_inf', 1)")
            conn.execute("INSERT INTO t VALUES (900, 'new_inf', 1e999, 1e999)")
            conn.execute("INSERT INTO t VALUES (901, 'dec_0123', 0.4, 0.4)")
            conn.execute("UPDATE t SET a = 1e12 + 0.4, e = 1e12 + 0.4 WHERE st = 'cancel_1e12' AND a = ?", (1e12 + 0.3,))
            conn.execute("DELETE FROM t WHERE st = 'subnormal' AND a = 1e-323")
            conn.commit()
            assert_all_match("after_dml")

            conn.execute("INSERT INTO t VALUES (902, 'dec_0123', 99.99, 99.99)")
            conn.rollback()
            assert_all_match("after_rollback")

            # Constant / non-column-correlated statistical expressions (both
            # grouped and global, including FILTER and >1024-row small-int).
            conn.execute("CREATE TABLE tc_const (id INTEGER PRIMARY KEY, g INTEGER NOT NULL)")
            conn.executemany(
                "INSERT INTO tc_const VALUES (?, ?)",
                [(i, 1 if i <= 3 else 2) for i in range(1, 1029)],
            )
            conn.commit()
            mgr.register_view(
                "CREATE VIEW v_const_grp AS SELECT g, "
                "STDDEV_POP(1.5) AS sp, STDDEV_SAMP(1.5) AS ss, "
                "VAR_POP(100000) AS vp, VAR_SAMP(100000) AS vs, "
                "VAR_SAMP(1) AS vs1, "
                "STDDEV_SAMP(1.5) FILTER (WHERE 1 = 1) AS ssf "
                "FROM tc_const GROUP BY g;"
            )
            mgr.register_view(
                "CREATE VIEW v_const_glob AS SELECT "
                "STDDEV_SAMP(1.5) AS ss, VAR_SAMP(100000) AS vs, VAR_SAMP(1) AS vs1 "
                "FROM tc_const;"
            )
            self.assertEqual(
                conn.execute(
                    "SELECT g, sp, ss, vp, vs, vs1, ssf FROM v_const_grp ORDER BY g"
                ).fetchall(),
                [
                    (1, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
                    (2, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
                ],
            )
            self.assertEqual(
                conn.execute("SELECT ss, vs, vs1 FROM v_const_glob").fetchall(),
                [(0.0, 0.0, 0.0)],
            )
            # Adding a singleton group must return NULL for sample stats and 0.0 for pop stats.
            conn.execute("INSERT INTO tc_const VALUES (2000, 3)")
            conn.commit()
            self.assertEqual(
                conn.execute(
                    "SELECT sp, ss, vp, vs, vs1, ssf FROM v_const_grp WHERE g = 3"
                ).fetchone(),
                (0.0, None, 0.0, None, None, None),
            )
            conn.execute("INSERT INTO tc_const VALUES (2001, 3)")
            conn.commit()
            self.assertEqual(
                conn.execute(
                    "SELECT sp, ss, vp, vs, vs1, ssf FROM v_const_grp WHERE g = 3"
                ).fetchone(),
                (0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            )
        finally:
            conn.close()

    def test_chunked_backfill_concurrent_delete_does_not_corrupt_sqlite_statistics(self) -> None:
        """During SQLite pk_range_fold chunked backfill, chunk merge recomputation
        for VAR_*/STDDEV_* must only read rows folded so far (<= upper_pk or
        above backfill_max_pk). Otherwise a concurrent writer deleting an
        unprocessed future row leaves that deleted row's variance baked in."""
        import os
        import tempfile
        from matview_sync import MaterializedViewManager

        fd, db_path = tempfile.mkstemp(prefix="mv_stat_chunk_", suffix=".db")
        os.close(fd)
        c1 = sqlite3.connect(db_path, timeout=10)
        c2 = sqlite3.connect(db_path, timeout=10)
        try:
            c1.execute("PRAGMA journal_mode=WAL;")
            c1.execute("PRAGMA busy_timeout=10000;")
            c2.execute("PRAGMA busy_timeout=10000;")
            c1.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INT NOT NULL, x REAL NOT NULL);")
            c1.executemany(
                "INSERT INTO t VALUES (?, ?, ?);",
                [(1, 1, 10.0), (2, 1, 20.0), (3, 1, 100.0)],
            )
            c1.commit()

            deleted = False

            def on_progress(batches_run: int, _rows: int) -> None:
                nonlocal deleted
                if batches_run == 2 and not deleted:
                    deleted = True
                    # Row 3 is still inside (cursor_pk, backfill_max_pk]: the
                    # writer's trigger watermark guard skips it, and chunk 3
                    # sees zero rows in (2, 3].
                    c2.execute("DELETE FROM t WHERE id = 3;")
                    c2.commit()

            mgr = MaterializedViewManager(c1, dialect=Dialect.SQLITE, accept_limitations=SQLITE_FLOAT_ACCEPT)
            mgr.register_view(
                "CREATE VIEW v AS SELECT g, COUNT(*) AS n, SUM(x) AS s, "
                "VAR_POP(x) AS vp, VAR_SAMP(x) AS vs, "
                "STDDEV_POP(x) AS sp, STDDEV_SAMP(x) AS ss "
                "FROM t GROUP BY g;",
                incremental_backfill=True,
                batch_size=1,
                on_progress=on_progress,
            )
            self.assertTrue(deleted)
            row = c1.execute("SELECT g, n, s, vp, vs, sp, ss FROM v").fetchone()
            self.assertEqual(
                row,
                (
                    1,
                    2,
                    30.0,
                    self._exact([10.0, 20.0], False, False),
                    self._exact([10.0, 20.0], True, False),
                    self._exact([10.0, 20.0], False, True),
                    self._exact([10.0, 20.0], True, True),
                ),
            )
        finally:
            c1.close()
            c2.close()
            for suffix in ("", "-wal", "-shm"):
                p = db_path + suffix
                if os.path.exists(p):
                    os.unlink(p)

    def test_standalone_sqlite_incremental_script_and_large_group_exactness(self) -> None:
        """Standalone SQLite incremental populate scripts must have zero unbound
        `?2` placeholders (including on ON CONFLICT), and large groups (>1024
        rows bypassing the small-integer fast path) must split tokens in
        O(N log N) time without quadratic tail-string copying."""
        from matview_sync import generate_materialized_view

        ddl = "CREATE TABLE big_t (id INTEGER PRIMARY KEY, g INT NOT NULL, x INT NOT NULL);"
        view_sql = (
            "CREATE VIEW v_big AS SELECT g, COUNT(*) AS n, "
            "VAR_POP(x) AS vp, STDDEV_POP(x) AS sp FROM big_t GROUP BY g;"
        )
        # VAR/STDDEV over a column of a non-STRICT table is refused by default
        # (not lifted by ignore_limitations); the scenario opts in explicitly.
        from matview.diagnostics import DiagnosedRefusal

        with self.assertRaises(DiagnosedRefusal) as refused:
            generate_materialized_view(ddl, view_sql, dialect=Dialect.SQLITE, ignore_limitations=True)
        self.assertEqual(refused.exception.diagnostic.code, "FLOAT_PLAN_DEPENDENT_REFUSED")
        plan = generate_materialized_view(
            ddl, view_sql, dialect=Dialect.SQLITE, incremental_backfill=True, batch_size=500,
            accept_limitations=SQLITE_FLOAT_ACCEPT,
        )
        inc_sqls = plan.get_populate_statements(incremental_backfill=True)
        self.assertTrue(inc_sqls)
        from sqlglot import TokenType
        from matview.sql_frontend import _tokenize_sql

        def has_numbered_param_2(sql: str) -> bool:
            toks = _tokenize_sql(sql, read="sqlite")
            return any(
                a.token_type == TokenType.PLACEHOLDER and b.token_type == TokenType.NUMBER
                and b.text == "2" and b.start == a.end + 1
                for a, b in zip(toks, toks[1:])
            )

        for stmt in inc_sqls:
            self.assertFalse(has_numbered_param_2(stmt), stmt[:500])

        conn = sqlite3.connect(":memory:")
        conn.execute("PRAGMA recursive_triggers = ON")  # the SQLite writer guard requires it
        try:
            conn.execute(ddl)
            conn.execute(plan.backing_table_ddl)
            for idx_ddl in plan.index_ddls:
                conn.execute(idx_ddl)
            if plan.reader_view_ddl:
                conn.execute(plan.reader_view_ddl)
            # 20,000 alternating rows in one group bypasses the COUNT <= 1024 fast path.
            conn.executemany(
                "INSERT INTO big_t VALUES (?, 1, ?)",
                [(i, 1 if i % 2 else 3) for i in range(1, 20001)],
            )
            conn.commit()
            # Execute standalone incremental populate with ZERO bound parameters.
            for stmt in inc_sqls:
                conn.execute(stmt)
            self.assertEqual(
                conn.execute("SELECT g, n, vp, sp FROM v_big").fetchall(),
                [(1, 20000, 1.0, 1.0)],
            )
            # Re-running with an existing group row exercises the ON CONFLICT path
            # with zero bound parameters.
            for stmt in inc_sqls:
                conn.execute(stmt)
            self.assertEqual(
                conn.execute("SELECT g, vp, sp FROM v_big").fetchall(),
                [(1, 1.0, 1.0)],
            )

            # A string literal containing `<= ?2` in the view predicate must be
            # preserved verbatim while actual `?2` placeholder tokens are replaced.
            lit_ddl = (
                "CREATE TABLE lit_t (id INTEGER PRIMARY KEY, g INT NOT NULL, "
                "x INT NOT NULL, note TEXT NOT NULL);"
            )
            lit_view = (
                "CREATE VIEW v_lit AS SELECT g, COUNT(*) AS n, VAR_POP(x) AS vp "
                "FROM lit_t WHERE note = '<= ?2' GROUP BY g;"
            )
            lit_plan = generate_materialized_view(
                lit_ddl, lit_view, dialect=Dialect.SQLITE, incremental_backfill=True, batch_size=2,
                accept_limitations=SQLITE_FLOAT_ACCEPT,
            )
            lit_inc = lit_plan.get_populate_statements(incremental_backfill=True)
            self.assertTrue(
                any(
                    tok.token_type == TokenType.STRING and tok.text == "<= ?2"
                    for stmt in lit_inc
                    for tok in _tokenize_sql(stmt, read="sqlite")
                ),
                lit_inc,
            )
            self.assertFalse(any(has_numbered_param_2(stmt) for stmt in lit_inc), lit_inc)
            conn.execute(lit_ddl)
            conn.execute(lit_plan.backing_table_ddl)
            for idx_ddl in lit_plan.index_ddls:
                conn.execute(idx_ddl)
            if lit_plan.reader_view_ddl:
                conn.execute(lit_plan.reader_view_ddl)
            conn.executemany(
                "INSERT INTO lit_t VALUES (?, ?, ?, ?)",
                [
                    (1, 1, 1, "<= ?2"),
                    (2, 1, 3, "<= ?2"),
                    (3, 1, 100, "other"),
                    (4, 2, 10, "<= ?2"),
                    (5, 2, 14, "<= ?2"),
                ],
            )
            for stmt in lit_inc:
                conn.execute(stmt)
            self.assertEqual(
                conn.execute("SELECT g, n, vp FROM v_lit ORDER BY g").fetchall(),
                [(1, 2, 1.0), (2, 2, 4.0)],
            )

            # DISTINCT VAR_*/STDDEV_* must deduplicate duplicates ([1, 1, 3] -> VAR_POP = 1.0,
            # VAR_SAMP = 2.0, never 8/9 or 4/3) across initial populate and incremental writes.
            dist_ddl = "CREATE TABLE dist_t (id INTEGER PRIMARY KEY, g INT NOT NULL, x INT NOT NULL);"
            dist_view = (
                "CREATE VIEW v_dist AS SELECT g, "
                "VAR_POP(DISTINCT x) AS vp, VAR_SAMP(DISTINCT x) AS vs, "
                "STDDEV_POP(DISTINCT x) AS sp, STDDEV_SAMP(DISTINCT x) AS ss "
                "FROM dist_t GROUP BY g;"
            )
            dist_plan = generate_materialized_view(
                dist_ddl, dist_view, dialect=Dialect.SQLITE, accept_limitations=SQLITE_FLOAT_ACCEPT
            )
            conn.execute(dist_ddl)
            conn.execute("INSERT INTO dist_t VALUES (1, 1, 1), (2, 1, 1), (3, 1, 3)")
            conn.execute(dist_plan.backing_table_ddl)
            for idx_ddl in dist_plan.index_ddls:
                conn.execute(idx_ddl)
            for stmt in dist_plan.initial_populate_sqls:
                conn.execute(stmt)
            for aux_ddl in dist_plan.auxiliary_table_ddls:  # includes the SQLite writer-probe table
                conn.execute(aux_ddl)
            for trg in dist_plan.trigger_ddls:
                conn.execute(trg)
            if dist_plan.reader_view_ddl:
                conn.execute(dist_plan.reader_view_ddl)
            row = conn.execute("SELECT g, vp, vs, sp, ss FROM v_dist").fetchone()
            self.assertEqual(row[:4], (1, 1.0, 2.0, 1.0))
            self._assert_ieee_interval_exact(row[4], [1, 3], sample=True, is_stddev=True, ctx="dist_init")
            conn.execute("INSERT INTO dist_t VALUES (4, 1, 3)")
            row2 = conn.execute("SELECT g, vp, vs, sp, ss FROM v_dist").fetchone()
            self.assertEqual(row2[:4], (1, 1.0, 2.0, 1.0))
            self._assert_ieee_interval_exact(row2[4], [1, 3], sample=True, is_stddev=True, ctx="dist_dup_ins")
            conn.execute("DELETE FROM dist_t WHERE id = 1")
            row3 = conn.execute("SELECT g, vp, vs, sp, ss FROM v_dist").fetchone()
            self.assertEqual(row3[:4], (1, 1.0, 2.0, 1.0))
            self._assert_ieee_interval_exact(row3[4], [1, 3], sample=True, is_stddev=True, ctx="dist_dup_del")

            # Regression: emitters._build_offset_batch_populate must ignore commas inside
            # square brackets (e.g. PostgreSQL ARRAY[1,2]) so unaliased projections keep
            # their generated column alias (`col_1`).
            arr_plan = generate_materialized_view(
                "CREATE TABLE arr_t (id INT PRIMARY KEY, v INT);",
                "CREATE VIEW v_arr AS SELECT ARRAY[1,2] IS NOT NULL AS ok, v + 1 FROM arr_t ORDER BY v;",
                dialect=Dialect.POSTGRES,
                incremental_backfill=True,
                batch_size=10,
            )
            arr_inc = "\n".join(arr_plan.get_populate_statements(incremental_backfill=True))
            self.assertIn("v + 1 AS col_1", arr_inc)
        finally:
            conn.close()


class OptedInColumnExclusionTests(unittest.TestCase):
    """Columns of views installed under the per-code float opt-in are not
    value-compared, but only when both values are floats: NULL-ness, exact
    (integer/Decimal) values and every other column stay exact."""

    def test_value_not_compared_policy(self) -> None:
        self.assertTrue(_values_equal(1.5, 2.0, VALUE_NOT_COMPARED))
        self.assertTrue(_values_equal(None, None, VALUE_NOT_COMPARED))
        self.assertFalse(_values_equal(None, 1.5, VALUE_NOT_COMPARED))
        self.assertFalse(_values_equal(1.5, None, VALUE_NOT_COMPARED))
        self.assertFalse(_values_equal(1, 2, VALUE_NOT_COMPARED))
        self.assertFalse(_values_equal(Decimal("1.5"), Decimal("1.50001"), VALUE_NOT_COMPARED))
        self.assertTrue(_values_equal(Decimal("1.5"), Decimal("1.5"), VALUE_NOT_COMPARED))
        self.assertFalse(_values_equal("a", "b", VALUE_NOT_COMPARED))
        self.assertFalse(_values_equal(2.0, 3, VALUE_NOT_COMPARED))
        # Non-finite classes must match exactly.
        nan, inf = float("nan"), float("inf")
        for a, b, same in (
            (nan, nan, True), (inf, inf, True), (-inf, -inf, True), (1.0, -2.5, True),
            (nan, 1.0, False), (1.0, nan, False), (inf, 1.0, False), (1.0, -inf, False),
            (inf, -inf, False), (nan, inf, False), (-inf, nan, False),
        ):
            with self.subTest(a=a, b=b):
                self.assertEqual(_values_equal(a, b, VALUE_NOT_COMPARED), same)

    def test_verify_compares_exact_derived_float_columns_of_opted_in_views(self) -> None:
        conn = sqlite3.connect(":memory:")
        cur = conn.cursor()
        cur.execute("CREATE TABLE t2 (g INT, x REAL, k INTEGER)")
        cur.executemany("INSERT INTO t2 VALUES (?, ?, ?)", [(1, 1.5, 2), (1, 2.5, 3)])
        live = "SELECT g, SUM(x) AS s, SUM(k) * 1.5e0 AS sk FROM t2 GROUP BY g"
        for name, rows, ok in (
            ("same", [(1, 4.0, 7.5)], True),
            ("float_sum_differs", [(1, 4.000000000000001, 7.5)], True),
            ("exact_derived_differs", [(1, 4.0, 7.500000000000001)], False),
            ("float_sum_nan", [(1, float("nan"), 7.5)], False),
        ):
            with self.subTest(case=name):
                mv = f"mv2_{name}"
                cur.execute(f"CREATE TABLE {mv} (g INT, s REAL, sk REAL)")
                cur.executemany(f"INSERT INTO {mv} VALUES (?, ?, ?)", rows)
                _ORDER_SENSITIVE_OPT_IN_VIEWS.add(mv)
                try:
                    if ok:
                        _verify_external_db_mv(cur, mv, live, name)
                    else:
                        with self.assertRaises(AssertionError):
                            _verify_external_db_mv(cur, mv, live, name)
                finally:
                    _ORDER_SENSITIVE_OPT_IN_VIEWS.discard(mv)

    def test_exclusion_is_limited_to_order_sensitive_aggregates(self) -> None:
        types = {"x": ["DOUBLE PRECISION"], "k": ["BIGINT"], "d": ["NUMERIC(12,3)"], "g": ["INTEGER"]}
        sql = (
            "SELECT g, SUM(x) AS s, SUM(k) * 1.5e0 AS sk, AVG(d) AS ad, SUM(k + 1) AS sk1, "
            "SUM(k * 1.5e0) AS skf, VAR_POP(k) AS vk, AVG(x) OVER (PARTITION BY g) AS w FROM t GROUP BY g"
        )
        self.assertEqual(_order_sensitive_projection_indices(sql, types, "postgres"), {1, 5, 7})
        self.assertEqual(_order_sensitive_projection_indices(sql, types, "mysql"), {1, 5, 6, 7})
        # Unknown column types are treated as order-sensitive.
        self.assertEqual(_order_sensitive_projection_indices("SELECT SUM(z) AS s FROM t", types), {0})

    def test_verify_excludes_only_order_sensitive_columns_of_opted_in_views(self) -> None:
        conn = sqlite3.connect(":memory:")
        cur = conn.cursor()
        cur.execute("CREATE TABLE t (g INT, x REAL, k INT)")
        cur.executemany("INSERT INTO t VALUES (?, ?, ?)", [(1, 1.5, 2), (1, 2.5, 3), (2, 4.0, 5)])
        live = "SELECT g, COUNT(*) AS c, SUM(x) AS s, MAX(k) AS mk FROM t GROUP BY g"
        good = [(1, 2, 4.0, 3), (2, 1, 4.0, 5)]
        cases = {
            "float_differs": ([(1, 2, 4.000000000000001, 3), (2, 1, 4.0, 5)], True),
            "count_differs": ([(1, 3, 4.0, 3), (2, 1, 4.0, 5)], False),
            "other_column_differs": ([(1, 2, 4.0, 4), (2, 1, 4.0, 5)], False),
            "null_instead_of_float": ([(1, 2, None, 3), (2, 1, 4.0, 5)], False),
            "group_missing": ([(1, 2, 4.0, 3)], False),
            "extra_duplicate": (good + [(2, 1, 4.0, 5)], False),
        }
        for name, (rows, accepted_when_opted_in) in cases.items():
            for opted_in in (False, True):
                with self.subTest(case=name, opted_in=opted_in):
                    mv = f"mv_{name}_{int(opted_in)}"
                    cur.execute(f"CREATE TABLE {mv} (g INT, c INT, s REAL, mk INT)")
                    cur.executemany(f"INSERT INTO {mv} VALUES (?, ?, ?, ?)", rows)
                    if opted_in:
                        _ORDER_SENSITIVE_OPT_IN_VIEWS.add(mv)
                    try:
                        if opted_in and accepted_when_opted_in:
                            _verify_external_db_mv(cur, mv, live, name)
                        else:
                            with self.assertRaises(AssertionError):
                                _verify_external_db_mv(cur, mv, live, name)
                    finally:
                        _ORDER_SENSITIVE_OPT_IN_VIEWS.discard(mv)


class OraclePolicyMemoizationTests(unittest.TestCase):
    """The oracle memoizes its per-view comparison policy (it is asked the same
    question for every state of a batch). The memo must never change an answer."""

    def test_memoized_exclusion_depends_on_column_types_and_returns_fresh_sets(self) -> None:
        sql = "SELECT g, SUM(k) AS s FROM t GROUP BY g"
        exact = _order_sensitive_projection_indices(sql, {"k": ["BIGINT"]}, "postgres")
        approximate = _order_sensitive_projection_indices(sql, {"k": ["DOUBLE PRECISION"]}, "postgres")
        self.assertEqual((exact, approximate), (set(), {1}))
        approximate.add(0)  # a caller mutating its result must not poison the memo
        self.assertEqual(_order_sensitive_projection_indices(sql, {"k": ["DOUBLE PRECISION"]}, "postgres"), {1})
        self.assertIsNone(_order_sensitive_projection_indices("SELECT * FROM t", {"k": ["BIGINT"]}))

    def test_only_dml_and_transaction_control_keep_the_column_type_cache(self) -> None:
        keeps = [
            ("INSERT INTO t VALUES (1)", Dialect.SQLITE),
            ("UPDATE t SET a = 1 WHERE b IN (SELECT b FROM u)", Dialect.POSTGRES),
            ("DELETE FROM t", Dialect.MYSQL),
            ("INSERT INTO t VALUES (1) ON DUPLICATE KEY UPDATE a = VALUES(a);", Dialect.MYSQL),
            ("INSERT INTO t VALUES (1) ON CONFLICT (id) DO UPDATE SET a = excluded.a;", Dialect.POSTGRES),
            ("REPLACE INTO t VALUES (1)", Dialect.MYSQL),
            ("BEGIN;", Dialect.SQLITE), ("START TRANSACTION;", Dialect.MYSQL), ("COMMIT;", Dialect.POSTGRES),
            ("SAVEPOINT sp_1;", Dialect.POSTGRES), ("ROLLBACK TO SAVEPOINT sp_1;", Dialect.MYSQL),
            ("RELEASE SAVEPOINT sp_1;", Dialect.SQLITE), ("ROLLBACK;", Dialect.SQLITE),
        ]
        drops = [
            ("ALTER TABLE t ADD COLUMN x INT", Dialect.POSTGRES),
            ("ALTER TABLE t MODIFY COLUMN k DOUBLE", Dialect.MYSQL),
            ("DROP TABLE t", Dialect.SQLITE),
            ("CREATE TABLE u (a INT)", Dialect.POSTGRES),
            ("UPDATE t SET a = 1; ALTER TABLE t ALTER COLUMN k TYPE float8", Dialect.POSTGRES),
            ("not sql at all (((", Dialect.POSTGRES),
        ]
        for sql, dialect in keeps:
            with self.subTest(sql=sql):
                self.assertTrue(_statement_keeps_table_definitions(sql, dialect))
        for sql, dialect in drops:
            with self.subTest(sql=sql):
                self.assertFalse(_statement_keeps_table_definitions(sql, dialect))

    def test_column_type_cache_is_reused_and_decides_the_exclusion(self) -> None:
        conn = sqlite3.connect(":memory:")
        cur = conn.cursor()
        cur.execute("CREATE TABLE t (g INT, k REAL)")
        cur.execute("INSERT INTO t VALUES (1, 2.5)")
        cur.execute("CREATE TABLE mv_cache (g INT, s REAL)")
        cur.execute("INSERT INTO mv_cache VALUES (1, 2.5000000000000004)")  # 1 ulp off
        live = "SELECT g, SUM(k) AS s FROM t GROUP BY g"
        _ORDER_SENSITIVE_OPT_IN_VIEWS.add("mv_cache")
        try:
            # k is REAL: SUM(k) of an opted-in view is excluded, cache or not.
            _verify_external_db_mv(cur, "mv_cache", live, "uncached")
            cache: dict = {}
            _verify_external_db_mv(cur, "mv_cache", live, "first", column_types_cache=cache)
            self.assertEqual(cache, {("t",): {"g": ["INT"], "k": ["REAL"]}})
            # The oracle uses the cached types (the cache is the caller's
            # promise that the DDL did not change): an exact cached type keeps
            # SUM(k) compared, so the 1-ulp difference is reported.
            cache[("t",)] = {"g": ["INT"], "k": ["INTEGER"]}
            with self.assertRaises(AssertionError):
                _verify_external_db_mv(cur, "mv_cache", live, "cached", column_types_cache=cache)
        finally:
            _ORDER_SENSITIVE_OPT_IN_VIEWS.discard("mv_cache")


class FloatingPointCancellationTests(unittest.TestCase):
    """Verifies floating-point cancellation behaviors and delta trigger resilience."""

    def test_01_catastrophic_cancellation_subtraction_at_1e15_boundary(self) -> None:
        # At 1e15, 1 ULP is exactly 0.125 in IEEE-754 binary64.
        self.assertEqual(math.ulp(1e15), 0.125)

        # Delta at or above 1 ULP is representable:
        for delta in (0.125, 0.25, 0.5, 1.0, 2.0):
            with self.subTest(delta=delta):
                cancelled = (1e15 + delta) - 1e15
                self.assertEqual(cancelled, delta)
                # Matches exact Decimal expectation under float tolerance:
                self.assertTrue(
                    _rows_equal(
                        [(cancelled,)],
                        [(Decimal(str(delta)),)],
                        tol=_SUM_LIKE_BUDGET,
                    )
                )

        # Delta below 1 ULP (e.g. 0.0625 = 0.5 ULP) is rounded away completely in binary64:
        vanished = (1e15 + 0.0625) - 1e15
        self.assertEqual(vanished, 0.0)

        # The oracle MUST reject 0.0 against the mathematical Decimal expectation Decimal("0.0625"),
        # because 0.0625 exceeds the SUM tolerance floor (1e-12).
        self.assertFalse(
            _rows_equal(
                [(vanished,)],
                [(Decimal("0.0625"),)],
                tol=_SUM_LIKE_BUDGET,
            )
        )

        # However, tiny differences below the documented 1e-12 noise floor must be accepted:
        near_floor_within = 0.9e-12
        near_floor_exceed = 1.1e-12
        sum_tol = _SUM_LIKE_BUDGET
        self.assertTrue(_rows_equal([(0.0,)], [(near_floor_within,)], tol=sum_tol))
        self.assertFalse(_rows_equal([(0.0,)], [(near_floor_exceed,)], tol=sum_tol))

    def test_02_opposite_sign_cancellation_in_aggregates(self) -> None:
        # Sum of massive opposite terms leaving a small non-zero remainder:
        val_pos = 1e15 + 0.5
        val_neg = -1e15
        accumulated = val_pos + val_neg  # exactly 0.5
        self.assertEqual(accumulated, 0.5)

        # When comparing against live aggregate result, exact tolerance verifies exact match:
        self.assertTrue(_rows_equal([(accumulated,)], [(0.5,)], tol=NumericTolerance()))

        # If catastrophic cancellation in an unsafe calculation corrupted 0.5 to 0.0,
        # the oracle detects and rejects the false equality:
        self.assertFalse(
            _rows_equal(
                [(0.0,)],
                [(0.5,)],
                tol=_SUM_LIKE_BUDGET,
            )
        )

        # Catastrophic cancellation where a small increment is wiped out by 1e16 offset:
        # At 1e16, math.ulp(1e16) == 2.0. Adding 1.0 collapses:
        self.assertEqual(math.ulp(1e16), 2.0)
        collapsed = (1e16 + 1.0) - 1e16
        self.assertEqual(collapsed, 0.0)
        self.assertFalse(
            _rows_equal(
                [(collapsed,)],
                [(1.0,)],
                tol=_SUM_LIKE_BUDGET,
            )
        )

    def test_03_sqlite_materialized_view_sum_cancellation_deltas(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(
                "CREATE TABLE cancel_src (id INTEGER PRIMARY KEY, grp TEXT, amount REAL);"
            )
            view_sql = (
                "CREATE VIEW cancel_mv AS "
                "SELECT grp, COUNT(*) AS cnt, SUM(amount) AS total, AVG(amount) AS avg_amt "
                "FROM cancel_src GROUP BY grp;"
            )
            # SUM/AVG over REAL: refused by default (even with
            # ignore_limitations); the per-code opt-in keeps the maintenance,
            # still compared exactly against the live view below.
            for ignore in (False, True):
                with self.assertRaises(DiagnosedRefusal) as ctx:
                    install_materialized_view_sqlite(conn, view_sql, ignore_limitations=ignore)
                self.assertEqual(ctx.exception.diagnostic.code, "FLOAT_PLAN_DEPENDENT_REFUSED")
            plan = install_materialized_view_sqlite(conn, view_sql, accept_limitations=SQLITE_FLOAT_ACCEPT)
            self.assertIsNotNone(plan)

            # Insert huge offsetting numbers plus a modest offset:
            conn.execute("INSERT INTO cancel_src VALUES (1, 'G1', 1e14);")
            conn.execute("INSERT INTO cancel_src VALUES (2, 'G1', -1e14);")
            conn.execute("INSERT INTO cancel_src VALUES (3, 'G1', 3.75);")

            live_sql = (
                "SELECT grp, COUNT(*) AS cnt, SUM(amount) AS total, AVG(amount) AS avg_amt "
                "FROM cancel_src GROUP BY grp;"
            )
            policies = _query_column_tolerances(live_sql)
            self.assertIsNotNone(policies)

            mv_rows = conn.execute("SELECT grp, cnt, total, avg_amt FROM cancel_mv;").fetchall()
            live_rows = conn.execute(live_sql).fetchall()
            self.assertTrue(_rows_equal(mv_rows, live_rows, column_tolerances=policies))

            # Incremental UPDATE causing delta trigger calculation:
            conn.execute("UPDATE cancel_src SET amount = 1e14 + 1.25 WHERE id = 1;")
            mv_rows = conn.execute("SELECT grp, cnt, total, avg_amt FROM cancel_mv;").fetchall()
            live_rows = conn.execute(live_sql).fetchall()
            self.assertTrue(_rows_equal(mv_rows, live_rows, column_tolerances=policies))
            self.assertAlmostEqual(mv_rows[0][2], 5.0, places=9)

            # Incremental DELETE and INSERT:
            conn.execute("DELETE FROM cancel_src WHERE id = 2;")
            conn.execute("INSERT INTO cancel_src VALUES (4, 'G1', -1e14);")
            mv_rows = conn.execute("SELECT grp, cnt, total, avg_amt FROM cancel_mv;").fetchall()
            live_rows = conn.execute(live_sql).fetchall()
            self.assertTrue(_rows_equal(mv_rows, live_rows, column_tolerances=policies))
        finally:
            conn.close()

    def test_04_sqlite_materialized_view_avg_cancellation_under_reweighting(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(
                "CREATE TABLE avg_cancel_src (id INTEGER PRIMARY KEY, grp TEXT, val REAL);"
            )
            view_sql = (
                "CREATE VIEW avg_cancel_mv AS "
                "SELECT grp, COUNT(*) AS n, AVG(val) AS mean_val "
                "FROM avg_cancel_src GROUP BY grp;"
            )
            install_materialized_view_sqlite(conn, view_sql, accept_limitations=SQLITE_FLOAT_ACCEPT)

            # Insert alternating positive and negative large values:
            rows = [
                (1, "A", 1e12),
                (2, "A", -1e12 + 0.5),
                (3, "A", 1e12),
                (4, "A", -1e12 + 0.5),
                (5, "A", 2.0),
            ]
            conn.executemany("INSERT INTO avg_cancel_src VALUES (?, ?, ?);", rows)

            live_sql = (
                "SELECT grp, COUNT(*) AS n, AVG(val) AS mean_val "
                "FROM avg_cancel_src GROUP BY grp;"
            )
            policies = _query_column_tolerances(live_sql)
            mv_rows = conn.execute("SELECT grp, n, mean_val FROM avg_cancel_mv;").fetchall()
            live_rows = conn.execute(live_sql).fetchall()
            self.assertTrue(_rows_equal(mv_rows, live_rows, column_tolerances=policies))

            # Delete a large term:
            conn.execute("DELETE FROM avg_cancel_src WHERE id = 1;")
            mv_rows = conn.execute("SELECT grp, n, mean_val FROM avg_cancel_mv;").fetchall()
            live_rows = conn.execute(live_sql).fetchall()
            self.assertTrue(_rows_equal(mv_rows, live_rows, column_tolerances=policies))

            # Update another large term:
            conn.execute("UPDATE avg_cancel_src SET val = -1e12 + 1.0 WHERE id = 2;")
            mv_rows = conn.execute("SELECT grp, n, mean_val FROM avg_cancel_mv;").fetchall()
            live_rows = conn.execute(live_sql).fetchall()
            self.assertTrue(_rows_equal(mv_rows, live_rows, column_tolerances=policies))
        finally:
            conn.close()

    def test_05_cancellation_in_scalar_floating_arithmetic(self) -> None:
        # Scalar arithmetic is evaluated identically by the reader and the
        # original view: no inferred budget.
        policies = _query_column_tolerances("SELECT amount - (amount - 0.125) AS delta FROM items;")
        self.assertEqual(policies, (NumericTolerance(),))
        # The mechanism with an explicit 4-ULP budget, as a caller could supply:
        scalar_policy = NumericTolerance(absolute=1e-12, relative=4.5e-16, max_ulps=4)

        # At scale 1e15 (where absolute=1e-12 and relative=4.5e-16*1e15=0.45 are binding),
        # 1 ULP is 0.125. Exactly 4 ULPs away is 0.5 (which exceeds relative 0.45, but is allowed by max_ulps=4):
        val = 1e15
        step_4 = val
        for _ in range(4):
            step_4 = math.nextafter(step_4, math.inf)
        self.assertEqual(step_4 - val, 0.5)
        self.assertTrue(_rows_equal([(val,)], [(step_4,)], tol=scalar_policy))

        # 5 ULPs away (0.625) exceeds both relative bound (0.45) and max_ulps=4, and is rejected:
        step_5 = math.nextafter(step_4, math.inf)
        self.assertEqual(step_5 - val, 0.625)
        self.assertFalse(_rows_equal([(val,)], [(step_5,)], tol=scalar_policy))

    def test_06_variance_catastrophic_cancellation_in_naive_vs_two_pass_or_welford(self) -> None:
        # Textbook catastrophic cancellation in sample variance:
        # For [1e9 + 1, 1e9 + 2, 1e9 + 3], population variance is exactly 2/3 (~0.6666666666666666).
        true_variance = 2.0 / 3.0
        # In single-pass naive formula (E[X^2] - (E[X])^2) using float64:
        # (1e9)^2 = 1e18, whose ULP is 128.0. The small variance (2/3) is completely lost in cancellation!
        naive_variance = (
            ((1e9 + 1.0) ** 2 + (1e9 + 2.0) ** 2 + (1e9 + 3.0) ** 2) / 3.0
            - ((1e9 + 2.0) ** 2)
        )
        self.assertEqual(naive_variance, 0.0)

        # The oracle's exact VAR_POP tolerance (zero tolerance) MUST reject
        # the corrupted naive variance against the true variance:
        var_tol = _AGGREGATE_NUMERIC_TOLERANCES["VAR_POP"]
        self.assertFalse(
            _rows_equal([(naive_variance,)], [(true_variance,)], tol=var_tol)
        )

        # A numerically stable computation (e.g. Welford or two-pass) matches true variance:
        shifts = [-1.0, 0.0, 1.0]
        stable_variance = sum(s**2 for s in shifts) / 3.0
        self.assertTrue(
            _rows_equal([(stable_variance,)], [(true_variance,)], tol=var_tol)
        )


class HighOffsetsAndSpecialValuesTests(unittest.TestCase):
    """Verifies high offsets, signed zero, NaNs, infinities, and overflow/underflow boundaries."""

    def test_01_high_offsets_with_tiny_increments(self) -> None:
        # Offset 1e12 with delta 0.5: relative error = 0.5 / 1e12 = 5e-13.
        base_1e12 = 1e12
        inc_1e12 = base_1e12 + 0.5
        self.assertTrue(
            _rows_equal([(base_1e12,)], [(inc_1e12,)], tol=NumericTolerance(relative=1e-12))
        )
        self.assertFalse(
            _rows_equal([(base_1e12,)], [(inc_1e12,)], tol=NumericTolerance(relative=1e-13))
        )

        # Offset 1e14 with delta 1.0: relative error = 1.0 / 1e14 = 1e-14.
        base_1e14 = 1e14
        inc_1e14 = base_1e14 + 1.0
        self.assertTrue(
            _rows_equal([(base_1e14,)], [(inc_1e14,)], tol=NumericTolerance(relative=1e-13))
        )
        self.assertFalse(
            _rows_equal([(base_1e14,)], [(inc_1e14,)], tol=NumericTolerance(relative=1e-15))
        )

        # Decimal exact comparison at high offsets must NEVER round away tiny differences:
        d_base = Decimal("1000000000000000.0000000000000001")
        d_diff = Decimal("1000000000000000.0000000000000002")
        self.assertFalse(_rows_equal([(d_base,)], [(d_diff,)], tol=NumericTolerance()))

    def test_02_signed_zero_representation_and_bipartite_matching(self) -> None:
        neg_zero = -0.0
        pos_zero = 0.0

        # Bit patterns differ, but value comparison equates them:
        self.assertNotEqual(struct.pack(">d", neg_zero), struct.pack(">d", pos_zero))
        self.assertTrue(_numeric_values_equal(neg_zero, pos_zero, tol=NumericTolerance()))
        self.assertTrue(_values_equal(neg_zero, pos_zero, tol=NumericTolerance()))
        self.assertTrue(_rows_equal([(neg_zero,)], [(pos_zero,)]))

        # Duplicate multisets with mixed signed zero:
        left = [(neg_zero,), (pos_zero,)]
        right = [(pos_zero,), (neg_zero,)]
        self.assertTrue(_rows_equal(left, right))
        self.assertTrue(_rows_equal([(neg_zero,), (neg_zero,)], [(pos_zero,), (pos_zero,)]))

        # Decimal signed zero:
        d_neg_zero = Decimal("-0.0")
        d_pos_zero = Decimal("0.0")
        self.assertTrue(_rows_equal([(d_neg_zero,)], [(d_pos_zero,)]))
        self.assertTrue(_rows_equal([(Decimal("-0"),)], [(Decimal("0"),)]))

        # Cross-type signed zero:
        self.assertTrue(_values_equal(d_neg_zero, pos_zero, tol=NumericTolerance()))
        self.assertTrue(_values_equal(d_pos_zero, neg_zero, tol=NumericTolerance()))
        self.assertTrue(_rows_equal([(d_neg_zero,)], [(pos_zero,)]))
        self.assertTrue(_rows_equal([(neg_zero,)], [(d_pos_zero,)]))

        # SQLite execution with signed zero:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE sz_table (id INT PRIMARY KEY, val REAL);")
            conn.execute("INSERT INTO sz_table VALUES (1, -0.0), (2, 0.0);")
            conn.commit()
            view_sql = "CREATE VIEW sz_mv AS SELECT id, val FROM sz_table;"
            install_materialized_view_sqlite(conn, view_sql)
            mv_rows = conn.execute("SELECT id, val FROM sz_mv ORDER BY id;").fetchall()
            live_rows = conn.execute("SELECT id, val FROM sz_table ORDER BY id;").fetchall()
            self.assertTrue(_rows_equal(mv_rows, live_rows))
        finally:
            conn.close()

    def test_03_nan_and_infinity_deliberate_handling(self) -> None:
        nan_float = float("nan")
        nan_dec = Decimal("NaN")
        inf_pos = float("inf")
        inf_neg = float("-inf")
        inf_dec_pos = Decimal("Infinity")
        inf_dec_neg = Decimal("-Infinity")

        # NaN equality across representations:
        self.assertTrue(_values_equal(nan_float, nan_float, tol=NumericTolerance()))
        self.assertTrue(_values_equal(nan_dec, nan_dec, tol=NumericTolerance()))
        self.assertTrue(_values_equal(nan_float, nan_dec, tol=NumericTolerance()))
        self.assertTrue(_values_equal(nan_dec, nan_float, tol=NumericTolerance()))

        # NaN is never equal to finite numbers or NULL:
        self.assertFalse(_values_equal(nan_float, 0.0, tol=NumericTolerance(absolute=1e10)))
        self.assertFalse(_values_equal(nan_float, None, tol=NumericTolerance()))
        self.assertFalse(_values_equal(nan_dec, Decimal("0"), tol=NumericTolerance()))
        self.assertFalse(_values_equal(nan_float, inf_pos, tol=NumericTolerance()))

        # Infinities:
        self.assertTrue(_values_equal(inf_pos, inf_pos, tol=NumericTolerance()))
        self.assertTrue(_values_equal(inf_neg, inf_neg, tol=NumericTolerance()))
        self.assertFalse(_values_equal(inf_pos, inf_neg, tol=NumericTolerance()))
        self.assertTrue(_values_equal(inf_pos, inf_dec_pos, tol=NumericTolerance()))
        self.assertTrue(_values_equal(inf_neg, inf_dec_neg, tol=NumericTolerance()))
        self.assertFalse(_values_equal(inf_pos, inf_dec_neg, tol=NumericTolerance()))

        # Infinity is NEVER collapsed into finite maximum float, even with huge tolerance:
        self.assertFalse(
            _values_equal(
                inf_pos,
                sys.float_info.max,
                tol=NumericTolerance(absolute=sys.float_info.max, relative=1.0),
            )
        )
        self.assertFalse(_values_equal(inf_pos, None, tol=NumericTolerance()))

    def test_04_overflow_and_underflow_boundary_limits(self) -> None:
        max_f = sys.float_info.max  # ~ 1.7976931348623157e+308
        min_f = sys.float_info.min  # ~ 2.2250738585072014e-308 (smallest normal)
        subnormal_smallest = 5e-324  # math.ulp(0.0)

        # Overflow:
        self.assertEqual(math.nextafter(max_f, math.inf), math.inf)
        self.assertFalse(_rows_equal([(max_f,)], [(math.inf,)]))

        # 1 ULP below maximum finite float:
        one_ulp_below_max = math.nextafter(max_f, 0.0)
        self.assertTrue(
            _rows_equal([(max_f,)], [(one_ulp_below_max,)], tol=NumericTolerance(max_ulps=1))
        )
        self.assertFalse(
            _rows_equal([(max_f,)], [(one_ulp_below_max,)], tol=NumericTolerance(max_ulps=0))
        )

        # Normal to subnormal transition:
        subnormal_largest = math.nextafter(min_f, 0.0)
        self.assertTrue(
            _rows_equal([(min_f,)], [(subnormal_largest,)], tol=NumericTolerance(max_ulps=1))
        )
        self.assertFalse(
            _rows_equal([(min_f,)], [(subnormal_largest,)], tol=NumericTolerance(max_ulps=0))
        )

        # Underflow to zero:
        self.assertFalse(_rows_equal([(subnormal_smallest,)], [(0.0,)], tol=NumericTolerance()))
        self.assertTrue(
            _rows_equal([(subnormal_smallest,)], [(0.0,)], tol=NumericTolerance(max_ulps=1))
        )
        self.assertTrue(
            _rows_equal([(subnormal_smallest,)], [(0.0,)], tol=NumericTolerance(absolute=1e-300))
        )
        # Relative-only tolerance with zero absolute floor cannot match subnormal to zero:
        self.assertFalse(
            _rows_equal([(subnormal_smallest,)], [(0.0,)], tol=NumericTolerance(relative=1e-5))
        )

    def test_05_null_and_boolean_cross_dialect_oracle_contracts(self) -> None:
        # NULL semantics: NULL equals NULL, but never equals 0, empty string, or NaN:
        self.assertTrue(_rows_equal([(None,)], [(None,)]))
        self.assertFalse(_rows_equal([(None,)], [(0,)]))
        self.assertFalse(_rows_equal([(None,)], [(0.0,)]))
        self.assertFalse(_rows_equal([(None,)], [("",)]))
        self.assertFalse(_rows_equal([(None,)], [(float("nan"),)]))
        self.assertFalse(_rows_equal([(None,)], [(Decimal("NaN"),)]))

        # Multiset containing NULL and valid values:
        self.assertTrue(
            _rows_equal([(1, None, 1.25), (2, "x", None)], [(2, "x", None), (1, None, 1.25)])
        )

        # Boolean bridge: PostgreSQL returns bool True/False, SQLite returns 1/0:
        self.assertTrue(_rows_equal([(True,)], [(1,)]))
        self.assertTrue(_rows_equal([(False,)], [(0,)]))
        self.assertTrue(_rows_equal([(True,)], [(Decimal("1"),)]))
        self.assertTrue(_rows_equal([(False,)], [(Decimal("0"),)]))
        self.assertFalse(_rows_equal([(True,)], [(False,)]))
        self.assertFalse(_rows_equal([(True,)], [(2,)]))
        self.assertFalse(_rows_equal([(False,)], [(2,)]))

        # Boolean must NOT be equated with floating point 1.0 or 0.0:
        self.assertFalse(_rows_equal([(True,)], [(1.0,)]))
        self.assertFalse(_rows_equal([(False,)], [(0.0,)]))


class SubnormalAndTinyMagnitudeTests(unittest.TestCase):
    """Verifies subnormal floats, ULP distances across zero, and noise floors."""

    def test_01_subnormal_numbers_and_ulp_distances_across_zero(self) -> None:
        smallest = 5e-324
        step2 = 1.0e-323
        step3 = 1.5e-323

        # ULP distances around 0:
        self.assertEqual(_float_ulp_distance(0.0, smallest), 1)
        self.assertEqual(_float_ulp_distance(-0.0, smallest), 2)  # via +0.0
        self.assertEqual(_float_ulp_distance(-smallest, 0.0), 2)
        self.assertEqual(_float_ulp_distance(-smallest, smallest), 3)

        # ULP distances between positive subnormals:
        self.assertEqual(_float_ulp_distance(smallest, step2), 1)
        self.assertEqual(_float_ulp_distance(smallest, step3), 2)

        # Exact ULP tolerance matching:
        self.assertTrue(
            _rows_equal([(smallest,)], [(step3,)], tol=NumericTolerance(max_ulps=2))
        )
        self.assertFalse(
            _rows_equal([(smallest,)], [(step3,)], tol=NumericTolerance(max_ulps=1))
        )

    def test_02_tiny_magnitude_noise_floor_at_1e12(self) -> None:
        # Arithmetic aggregates require an absolute noise floor (1e-12) to absorb cancelation.
        # Within the noise floor:
        val1 = 5e-13
        val2 = -4e-13  # diff = 9e-13 <= 1e-12
        self.assertTrue(
            _rows_equal([(val1,)], [(val2,)], tol=_SUM_LIKE_BUDGET)
        )

        # Exceeding the noise floor:
        val3 = 7e-13
        val4 = -6e-13  # diff = 1.3e-12 > 1e-12
        self.assertFalse(
            _rows_equal([(val3,)], [(val4,)], tol=_SUM_LIKE_BUDGET)
        )

        # Relative tolerance alone breaks down on tiny values:
        t1 = 1e-15
        t2 = 2e-15  # 50% relative difference!
        self.assertFalse(
            _rows_equal([(t1,)], [(t2,)], tol=NumericTolerance(relative=1e-9))
        )
        # But succeeds when combined with absolute noise floor:
        self.assertTrue(
            _rows_equal([(t1,)], [(t2,)], tol=NumericTolerance(absolute=1e-12, relative=1e-9))
        )

    def test_03_sqlite_materialized_view_with_subnormal_and_tiny_values(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(
                "CREATE TABLE tiny_src (id INTEGER PRIMARY KEY, tag TEXT, val REAL);"
            )
            view_sql = (
                "CREATE VIEW tiny_mv AS "
                "SELECT tag, COUNT(*) AS cnt, SUM(val) AS sum_val, AVG(val) AS avg_val "
                "FROM tiny_src GROUP BY tag;"
            )
            install_materialized_view_sqlite(conn, view_sql, accept_limitations=SQLITE_FLOAT_ACCEPT)

            conn.execute("INSERT INTO tiny_src VALUES (1, 'T', 1e-300);")
            conn.execute("INSERT INTO tiny_src VALUES (2, 'T', 2e-300);")
            conn.execute("INSERT INTO tiny_src VALUES (3, 'T', 3e-300);")

            live_sql = (
                "SELECT tag, COUNT(*) AS cnt, SUM(val) AS sum_val, AVG(val) AS avg_val "
                "FROM tiny_src GROUP BY tag;"
            )
            policies = _query_column_tolerances(live_sql)
            mv_rows = conn.execute("SELECT tag, cnt, sum_val, avg_val FROM tiny_mv;").fetchall()
            live_rows = conn.execute(live_sql).fetchall()
            self.assertTrue(_rows_equal(mv_rows, live_rows, column_tolerances=policies))

            # Incremental DELETE:
            conn.execute("DELETE FROM tiny_src WHERE id = 2;")
            mv_rows = conn.execute("SELECT tag, cnt, sum_val, avg_val FROM tiny_mv;").fetchall()
            live_rows = conn.execute(live_sql).fetchall()
            self.assertTrue(_rows_equal(mv_rows, live_rows, column_tolerances=policies))
        finally:
            conn.close()

    def test_04_gradual_underflow_decay_and_negative_zero_underflow(self) -> None:
        # Gradual underflow starting at smallest normal float (sys.float_info.min):
        current = sys.float_info.min
        steps = []
        for _ in range(52):  # exactly 52 subnormal steps down to 5e-324
            current = current / 2.0
            steps.append(current)

        # The last non-zero subnormal is 5e-324:
        self.assertEqual(steps[-1], 5e-324)
        # Next halving underflows to +0.0:
        underflow_zero = steps[-1] / 2.0
        self.assertEqual(underflow_zero, 0.0)

        # Negative subnormal underflow to -0.0:
        neg_subnormal = -5e-324
        neg_zero = neg_subnormal / 2.0
        self.assertEqual(neg_zero, -0.0)
        self.assertEqual(math.copysign(1.0, neg_zero), -1.0)

        # Oracle equates underflowed signed zeros:
        self.assertTrue(_rows_equal([(underflow_zero,)], [(neg_zero,)]))
        # But distinguishes non-zero subnormal underflow from zero under exact policy:
        self.assertFalse(_rows_equal([(steps[-1],)], [(underflow_zero,)], tol=NumericTolerance()))


class LargeAggregatesAndCrossDialectPrecisionTests(unittest.TestCase):
    """Verifies large aggregates (10^9 to 10^15), exact int vs float vs Decimal, and DDL types."""

    def test_01_exact_integer_aggregates_at_and_above_2_pow_53(self) -> None:
        two_53 = 2**53  # 9007199254740992
        two_53_plus_1 = two_53 + 1
        two_53_plus_2 = two_53 + 2

        # In float, two_53_plus_1 is coerced to two_53:
        self.assertEqual(float(two_53_plus_1), float(two_53))

        # The oracle MUST preserve integer distinctness:
        self.assertFalse(_rows_equal([(two_53_plus_1,)], [(two_53,)]))
        self.assertFalse(_rows_equal([(two_53_plus_2,)], [(two_53_plus_1,)]))
        self.assertTrue(_rows_equal([(two_53_plus_1,)], [(two_53_plus_1,)]))

        # Integer vs float comparison MUST NEVER round exact integers:
        self.assertFalse(_rows_equal([(two_53_plus_1,)], [(float(two_53_plus_1),)]))
        # Even with generous floating tolerance, exact integer semantics remain strict:
        self.assertFalse(
            _rows_equal(
                [(two_53_plus_1,)],
                [(float(two_53_plus_1),)],
                tol=NumericTolerance(relative=1.0),
            )
        )

        # 64-bit integer signed and unsigned extremes:
        min_i64 = -(2**63)
        max_i64 = 2**63 - 1
        max_u64 = 2**64 - 1
        self.assertTrue(
            _rows_equal(
                [(min_i64,), (max_i64,), (max_u64,)],
                [(max_u64,), (min_i64,), (max_i64,)],
            )
        )
        self.assertFalse(_rows_equal([(max_i64,)], [(max_i64 - 1,)]))

    def test_02_large_aggregates_bounds_1e9_to_1e15(self) -> None:
        # Sum of 1,000 items of 10^12 gives 10^15:
        sum_1e15 = 1000 * (10**12)
        d_1e15 = Decimal("1000000000000000")
        f_1e15 = 1e15

        # Exact int vs Decimal:
        self.assertTrue(_rows_equal([(sum_1e15,)], [(d_1e15,)]))
        self.assertFalse(_rows_equal([(sum_1e15 + 1,)], [(d_1e15,)]))

        # Float vs exact Decimal under SUM aggregate budget:
        sum_tol = _SUM_LIKE_BUDGET
        self.assertTrue(_rows_equal([(f_1e15,)], [(d_1e15,)], tol=sum_tol))

        # Modifying float by 8 ULPs (8 * 0.125 = 1.0) is allowed under max_ulps=8:
        f_1e15_within_ulps = f_1e15 + 1.0
        self.assertTrue(_rows_equal([(f_1e15_within_ulps,)], [(d_1e15,)], tol=sum_tol))

        # Modifying float by 9 ULPs (9 * 0.125 = 1.125) exceeds max_ulps=8 and relative 4.5e-16 (0.45):
        f_1e15_exceed = f_1e15 + 1.125
        self.assertFalse(_rows_equal([(f_1e15_exceed,)], [(d_1e15,)], tol=sum_tol))

    def test_03_high_precision_decimal_to_float_cross_type_evaluations(self) -> None:
        # When comparing Decimal (from PostgreSQL NUMERIC / MySQL DECIMAL) to float (from SQLite REAL):
        exact_dec = Decimal("1000000000000.0000000000")
        f_val = 1e12

        # Matches within tight relative tolerance:
        self.assertTrue(
            _rows_equal([(f_val,)], [(exact_dec,)], tol=NumericTolerance(relative=1e-9))
        )

        # Exceeds relative tolerance:
        exact_dec_off = Decimal("1000000002000.0000000000")  # relative diff = 2e-9 > 1e-9
        self.assertFalse(
            _rows_equal([(f_val,)], [(exact_dec_off,)], tol=NumericTolerance(relative=1e-9))
        )

        # 65-digit exact Decimals differing only in trailing digits:
        d1 = Decimal("9" * 60 + ".12345")
        d2 = Decimal("9" * 60 + ".12346")
        self.assertFalse(_rows_equal([(d1,)], [(d2,)], tol=NumericTolerance()))

    def test_04_compiler_preserves_native_types_for_large_aggregates(self) -> None:
        schema = """
        CREATE TABLE large_src (
            id INTEGER PRIMARY KEY,
            grp TEXT,
            int_val INTEGER,
            big_val BIGINT,
            dec_val DECIMAL(38, 10),
            real_val DOUBLE PRECISION
        );
        """
        view = """
        CREATE VIEW large_mv AS
        SELECT grp,
               COUNT(*) AS cnt,
               SUM(int_val) AS sum_int,
               SUM(big_val) AS sum_big,
               AVG(big_val) AS avg_big,
               SUM(dec_val) AS sum_dec,
               AVG(dec_val) AS avg_dec,
               SUM(real_val) AS sum_real,
               AVG(real_val) AS avg_real
        FROM large_src GROUP BY grp;
        """

        # PostgreSQL DDL preserves native exact types (SUM(int) -> BIGINT, SUM(bigint) -> NUMERIC):
        pg_plan = generate_materialized_view(schema, view, dialect="postgres", ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
        self.assertIn("sum_int BIGINT", pg_plan.backing_table_ddl)
        self.assertIn("sum_big NUMERIC", pg_plan.backing_table_ddl)
        self.assertIn("avg_big NUMERIC", pg_plan.backing_table_ddl)
        self.assertIn("sum_dec NUMERIC", pg_plan.backing_table_ddl)
        self.assertIn("avg_dec NUMERIC", pg_plan.backing_table_ddl)
        self.assertIn("sum_real DOUBLE PRECISION", pg_plan.backing_table_ddl)
        self.assertIn("avg_real DOUBLE PRECISION", pg_plan.backing_table_ddl)

        # MySQL DDL preserves native exact types; Stage 4 derives unindexed
        # exact AVG columns in the reader view from exact DECIMAL(65, s) SUM/COUNT
        # accumulators and stores them with native precision when indexed:
        mysql_plan = generate_materialized_view(
            schema, view, dialect="mysql", ignore_limitations=True, accept_limitations=FLOAT_OPT_IN
        )
        self.assertIn("sum_int DECIMAL(65, 0)", mysql_plan.backing_table_ddl)
        self.assertIn("sum_big DECIMAL(65, 0)", mysql_plan.backing_table_ddl)
        self.assertIn("sum_dec DECIMAL(65, 10)", mysql_plan.backing_table_ddl)
        self.assertNotIn("avg_big ", mysql_plan.backing_table_ddl)
        self.assertNotIn("avg_dec ", mysql_plan.backing_table_ddl)
        self.assertIn("AS avg_big", mysql_plan.reader_view_ddl)
        self.assertIn("AS avg_dec", mysql_plan.reader_view_ddl)
        self.assertIn("DECIMAL(65, 0)", mysql_plan.reader_view_ddl)
        self.assertIn("DECIMAL(65, 10)", mysql_plan.reader_view_ddl)
        self.assertIn("SUM_REAL DOUBLE", mysql_plan.backing_table_ddl.upper())
        self.assertIn("AVG_REAL DOUBLE", mysql_plan.backing_table_ddl.upper())
        mysql_indexed = generate_materialized_view(
            schema,
            view,
            dialect="mysql",
            indexes=["avg_big", "avg_dec"],
            ignore_limitations=True,
            accept_limitations=FLOAT_OPT_IN,
        )
        self.assertIn("avg_big DECIMAL(23, 4)", mysql_indexed.backing_table_ddl)
        self.assertIn("avg_dec DECIMAL(42, 14)", mysql_indexed.backing_table_ddl)

        # SQLite DDL uses affinities. SUM over non-REAL inputs is stored
        # without affinity (BLOB): its result is INTEGER or REAL depending on
        # the stored values, and an affinity would convert one into the other.
        # Stage 4 derives unindexed AVG columns in the reader view and stores
        # them as REAL when indexed.
        # Non-STRICT SQLite SUM/AVG are refused by default; the opt-in keeps
        # the previous plan, whose DDL types are checked here.
        with self.assertRaises(DiagnosedRefusal) as ctx:
            generate_materialized_view(schema, view, dialect="sqlite")
        self.assertEqual(ctx.exception.diagnostic.code, "FLOAT_PLAN_DEPENDENT_REFUSED")
        sqlite_plan = generate_materialized_view(schema, view, dialect="sqlite", accept_limitations=SQLITE_FLOAT_ACCEPT)
        self.assertIn("sum_int BLOB", sqlite_plan.backing_table_ddl)
        self.assertIn("sum_big BLOB", sqlite_plan.backing_table_ddl)
        self.assertNotIn("avg_big ", sqlite_plan.backing_table_ddl)
        self.assertIn("sum_dec BLOB", sqlite_plan.backing_table_ddl)
        self.assertNotIn("avg_dec ", sqlite_plan.backing_table_ddl)
        self.assertIn("sum_real REAL", sqlite_plan.backing_table_ddl)
        self.assertNotIn("avg_real ", sqlite_plan.backing_table_ddl)
        self.assertIn("AS avg_big", sqlite_plan.reader_view_ddl)
        self.assertIn("AS avg_dec", sqlite_plan.reader_view_ddl)
        self.assertIn("AS avg_real", sqlite_plan.reader_view_ddl)
        sqlite_indexed = generate_materialized_view(
            schema,
            view,
            dialect="sqlite",
            indexes=["avg_big", "avg_dec", "avg_real"],
            accept_limitations=SQLITE_FLOAT_ACCEPT,
        )
        self.assertIn("avg_big REAL", sqlite_indexed.backing_table_ddl)
        self.assertIn("avg_dec REAL", sqlite_indexed.backing_table_ddl)
        self.assertIn("avg_real REAL", sqlite_indexed.backing_table_ddl)

        # Inferred column tolerances: every column exact (SUM/AVG have no
        # budget on any engine; only SQLite VAR/STDDEV keep one):
        policies = _query_column_tolerances(view)
        self.assertIsNotNone(policies)
        assert policies is not None
        self.assertEqual(len(policies), 9)
        self.assertEqual(policies[0], NumericTolerance())  # grp exact
        self.assertEqual(policies[1], NumericTolerance())  # cnt exact
        self.assertEqual(policies[2], NumericTolerance())
        self.assertEqual(policies[3], NumericTolerance())
        self.assertEqual(policies[4], NumericTolerance())
        self.assertEqual(policies[5], NumericTolerance())
        self.assertEqual(policies[6], NumericTolerance())
        self.assertEqual(policies[7], NumericTolerance())
        self.assertEqual(policies[8], NumericTolerance())

    def test_05_negative_large_aggregates_and_64bit_overflow_boundaries(self) -> None:
        # Large negative sums: -10^15
        neg_1e15 = -1000 * (10**12)
        d_neg_1e15 = Decimal("-1000000000000000")
        f_neg_1e15 = -1e15

        # Exact equality for ints and Decimals:
        self.assertTrue(_rows_equal([(neg_1e15,)], [(d_neg_1e15,)]))
        self.assertFalse(_rows_equal([(neg_1e15 - 1,)], [(d_neg_1e15,)]))

        # Float negative match under SUM tolerance:
        sum_tol = _SUM_LIKE_BUDGET
        self.assertTrue(_rows_equal([(f_neg_1e15,)], [(d_neg_1e15,)], tol=sum_tol))

        # Rejection when negative float diverges beyond 8 ULPs:
        # At -1e15, 9 ULPs is 1.125
        f_neg_diverged = f_neg_1e15 - 1.125
        self.assertFalse(_rows_equal([(f_neg_diverged,)], [(d_neg_1e15,)], tol=sum_tol))

        # 64-bit integer overflow boundary:
        # In SQLite, integer SUM beyond 2^63 - 1 overflows to REAL (float).
        # In PostgreSQL/MySQL, SUM(bigint) produces NUMERIC / DECIMAL(65, 0).
        max_int64 = 2**63 - 1  # 9223372036854775807
        overflowed_sum_dec = Decimal(max_int64) + Decimal(100)  # exact Decimal above 2^63 - 1
        float_approx = float(overflowed_sum_dec)

        # Oracle cross-type comparison evaluates Decimal vs float:
        # With SUM tolerance (which allows bounded float approximation):
        self.assertTrue(
            _rows_equal([(float_approx,)], [(overflowed_sum_dec,)], tol=sum_tol)
        )
        # But under exact policy (which applies when comparing exact columns), it fails:
        self.assertFalse(
            _rows_equal([(float_approx,)], [(overflowed_sum_dec,)], tol=NumericTolerance())
        )


class ToleranceBoundarySensitivityAndRejectionTests(unittest.TestCase):
    """Verifies strict boundary sensitivity and intentional rejection without silent false positives."""

    def test_01_absolute_tolerance_strict_boundary(self) -> None:
        tol = NumericTolerance(absolute=1e-7)
        val_base = 5.0
        val_within = val_base + 0.999999e-7
        val_exceed = val_base + 1.000001e-7

        self.assertTrue(_rows_equal([(val_base,)], [(val_within,)], tol=tol))
        self.assertFalse(_rows_equal([(val_base,)], [(val_exceed,)], tol=tol))

    def test_02_relative_tolerance_strict_boundary(self) -> None:
        tol = NumericTolerance(relative=1e-8)
        val_base = 2e8  # bound = 1e-8 * 2e8 = 2.0
        val_within = val_base + 1.99999
        val_exceed = val_base + 2.00001

        self.assertTrue(_rows_equal([(val_base,)], [(val_within,)], tol=tol))
        self.assertFalse(_rows_equal([(val_base,)], [(val_exceed,)], tol=tol))

    def test_03_max_ulps_strict_boundary(self) -> None:
        tol = NumericTolerance(max_ulps=5)
        val = 2.0
        step = val
        for _ in range(5):
            step = math.nextafter(step, math.inf)
        self.assertTrue(_rows_equal([(val,)], [(step,)], tol=tol))

        step_6 = math.nextafter(step, math.inf)
        self.assertFalse(_rows_equal([(val,)], [(step_6,)], tol=tol))

    def test_04_multiset_duplicate_matching_and_bipartite_resolution(self) -> None:
        # Row count mismatch:
        self.assertFalse(_rows_equal([(1.0,), (1.0,)], [(1.0,)]))
        self.assertFalse(_rows_equal([(1.0,)], [(1.0,), (1.0,)]))

        # Collation and string mismatch:
        self.assertFalse(_rows_equal([("CASE",)], [("case",)]))
        self.assertFalse(_rows_equal([("1",)], [(1,)]))

        # Hopcroft-Karp bipartite matching must resolve ambiguous candidate trade-offs:
        # Left: Row A = (10.0,), Row B = (10.5,)
        # Right: Row C = (10.3,), Row D = (9.8,)
        # With tol absolute = 0.6:
        # Row A matches C (diff 0.3) and D (diff 0.2).
        # Row B matches C (diff 0.2) but NOT D (diff 0.7).
        # A greedy matcher assigning A -> C would fail B -> D.
        # Hopcroft-Karp pairs A -> D and B -> C successfully.
        left = [(10.0,), (10.5,)]
        right = [(10.3,), (9.8,)]
        self.assertTrue(_rows_equal(left, right, tol=NumericTolerance(absolute=0.6)))

        # When two left rows compete for a single right candidate within tolerance:
        right_incompatible = [(10.3,), (9.7,)]
        # Row A matches C (0.3) and D (0.3).
        # With tol = 0.25, neither matches D (diffs 0.3 and 0.8), both require C.
        self.assertFalse(
            _rows_equal(left, right_incompatible, tol=NumericTolerance(absolute=0.25))
        )

    def test_05_column_tolerances_reject_grouping_or_exact_mismatches(self) -> None:
        select_sql = (
            "SELECT dept, COUNT(*) AS c, SUM(salary) AS s "
            "FROM emps GROUP BY dept;"
        )
        policies = _query_column_tolerances(select_sql)
        self.assertIsNotNone(policies)
        assert policies is not None

        row_ref = [("Engineering", 10, 500000.0)]

        # SUM has no budget: even a 1-ULP float variation is rejected.
        row_float_delta = [("Engineering", 10, math.nextafter(500000.0, math.inf))]
        self.assertFalse(_rows_equal(row_ref, row_float_delta, column_tolerances=policies))
        self.assertTrue(_rows_equal(row_ref, [("Engineering", 10, 500000.0)], column_tolerances=policies))

        # Excessive float variation in SUM column rejected:
        row_float_bad = [("Engineering", 10, 500000.1)]
        self.assertFalse(_rows_equal(row_ref, row_float_bad, column_tolerances=policies))

        # Grouping key mismatch rejected:
        row_group_bad = [("engineering", 10, 500000.0)]
        self.assertFalse(_rows_equal(row_ref, row_group_bad, column_tolerances=policies))

        # COUNT mismatch by 1 rejected:
        row_cnt_bad = [("Engineering", 11, 500000.0)]
        self.assertFalse(_rows_equal(row_ref, row_cnt_bad, column_tolerances=policies))

        # COUNT mismatch by tiny float rejected (COUNT is exact):
        row_cnt_float = [("Engineering", 10.00001, 500000.0)]
        self.assertFalse(_rows_equal(row_ref, row_cnt_float, column_tolerances=policies))

    def test_06_metamorphic_properties_symmetry_identity_and_dimension_checks(self) -> None:
        # Reflexive identity:
        rows = [("a", 1, 10.5, Decimal("100.5")), ("b", 2, 20.25, Decimal("200.75"))]
        self.assertTrue(_rows_equal(rows, rows))

        # Empty relations:
        self.assertTrue(_rows_equal([], []))
        self.assertTrue(_rows_equal([()], [()]))
        self.assertFalse(_rows_equal([], [()]))
        self.assertFalse(_rows_equal([()], []))

        # Symmetric equivalence:
        rows_permuted = [("b", 2, 20.25, Decimal("200.75")), ("a", 1, 10.5, Decimal("100.5"))]
        self.assertTrue(_rows_equal(rows, rows_permuted))
        self.assertTrue(_rows_equal(rows_permuted, rows))

        # Approximate symmetric equivalence under tolerance:
        tol = NumericTolerance(absolute=0.1)
        rows_approx = [("a", 1, 10.55, Decimal("100.5")), ("b", 2, 20.21, Decimal("200.75"))]
        self.assertEqual(
            _rows_equal(rows, rows_approx, tol=tol),
            _rows_equal(rows_approx, rows, tol=tol),
        )

        # Dimension and shape mismatches:
        self.assertFalse(_rows_equal([(1, 2)], [(1,)]))
        self.assertFalse(_rows_equal([(1, 2)], [(1, 2, 3)]))
        self.assertFalse(_rows_equal([(1,)], [(1, 2)]))

        # Column tolerances length mismatch with row width:
        with self.assertRaises(TypeError):
            _rows_equal([(1, 2)], [(1, 2)], column_tolerances=(1e-5, 1e-5))  # type: ignore[arg-type]
        self.assertFalse(
            _rows_equal(
                [(1, 2)],
                [(1, 2)],
                column_tolerances=(NumericTolerance(),),  # length 1 vs row width 2
            )
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)

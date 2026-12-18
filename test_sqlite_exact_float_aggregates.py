#!/usr/bin/env python3
"""SQLite SUM/TOTAL/AVG maintenance must equal the original view exactly.

Contract: the materialized reader returns exactly what the original view
returns over the current base rows -- same value, same storage class (INTEGER
vs REAL), same sign of zero. There is no numeric tolerance anywhere in this
file: every comparison is exact value + exact Python type.

SQLite accumulates integer inputs exactly and switches to binary floating point
as soon as one input is not an INTEGER; every SQLite column can store REAL
values regardless of its declared type. An add/retract fold over such values
depends on values that were added and later removed (1e16 + 1.5 - 1e16 == 2.0),
so it is not equivalent to the native aggregate. Regression origin: CI fuzz
seed 1586782166 scenario 3 (BIGINT column holding REAL 0.6 after an UPDATE;
SUM 7.000000000000007 vs 7 after deleting the REAL rows).

Every source table here is non-STRICT, so no SUM/AVG/TOTAL argument is provably
INTEGER and each view is refused by default (FLOAT_PLAN_DEPENDENT_REFUSED; the
provability boundary is asserted in test_sqlite_strict_sources.py and
test_float_refresh_fail_closed.py). This module tests the maintenance itself, so
every install opts in explicitly with FLOAT_REASSOCIATION_ALLOWED (the strategy
it always tested) and still compares exactly against the live view.
"""

from __future__ import annotations

import itertools
import math
import os
import random
import sqlite3
import tempfile
import unittest
import unittest.mock
from typing import Any, List, Optional, Sequence, Tuple

from matview import install_materialized_view_sqlite
from matview.diagnostics import DiagnosedRefusal
from matview.manager import MaterializedViewManager


def _same_value(a: Any, b: Any) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, float):
        if math.isnan(a) or math.isnan(b):
            return math.isnan(a) and math.isnan(b)
        return a == b and math.copysign(1.0, a) == math.copysign(1.0, b)
    return a == b


def _same_rows(mv: Sequence[Sequence[Any]], live: Sequence[Sequence[Any]]) -> bool:
    if len(mv) != len(live):
        return False
    a = sorted((tuple(r) for r in mv), key=repr)
    b = sorted((tuple(r) for r in live), key=repr)
    return all(len(x) == len(y) and all(_same_value(p, q) for p, q in zip(x, y)) for x, y in zip(a, b))


OPT_IN = ("FLOAT_REASSOCIATION_ALLOWED",)


def _install(conn: sqlite3.Connection, name: str, select_sql: str, schema: str, **kw: Any) -> None:
    # The manager refuses to commit caller-owned work: commit the fixture rows first.
    conn.commit()
    kw["accept_limitations"] = tuple(dict.fromkeys(tuple(kw.get("accept_limitations") or ()) + OPT_IN))
    install_materialized_view_sqlite(conn, f"CREATE VIEW {name} AS {select_sql};", schema_sql=schema, **kw)


M64 = 2**63 - 1
I64_MIN = -(2**63)


def _outcome(conn: Any, sql: str) -> Tuple[str, Any]:
    """("rows", rows) or ("error", "integer overflow"); any other error raises."""
    try:
        return ("rows", [tuple(r) for r in conn.execute(sql).fetchall()])
    except Exception as exc:  # driver-specific exception classes (sqlite3, APSW, SQLCipher)
        if "integer overflow" in str(exc):
            return ("error", "integer overflow")
        raise


def _same_outcome(mv: Tuple[str, Any], live: Tuple[str, Any]) -> bool:
    if mv[0] == "rows" and live[0] == "rows":
        return _same_rows(mv[1], live[1])
    return mv == live


class ExactAssertions(unittest.TestCase):
    def setUp(self) -> None:
        # Close every connection a test opens when it ends: one left to the garbage
        # collector raises a ResourceWarning in whichever later test of the process
        # asserts that it emitted no warnings.
        opened: List[sqlite3.Connection] = []
        connect = sqlite3.connect

        def tracking_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            conn = connect(*args, **kwargs)
            opened.append(conn)
            return conn

        patcher = unittest.mock.patch.object(sqlite3, "connect", tracking_connect)
        patcher.start()
        self.addCleanup(lambda: [conn.close() for conn in opened])
        self.addCleanup(patcher.stop)

    def assertViewExact(self, conn: sqlite3.Connection, name: str, select_sql: str, context: str = "") -> None:
        mv = conn.execute(f"SELECT * FROM {name}").fetchall()
        live = conn.execute(select_sql).fetchall()
        self.assertTrue(
            _same_rows(mv, live),
            f"{context}\n  MV   {sorted(mv, key=repr)}\n  LIVE {sorted(live, key=repr)}",
        )

    def assertSameOutcome(self, conn: Any, name: str, view: str, context: str = "") -> Tuple[str, Any]:
        mv = _outcome(conn, f"SELECT * FROM {name}")
        live = _outcome(conn, view)
        self.assertTrue(_same_outcome(mv, live), f"{context}\n  MV   {mv}\n  LIVE {live}")
        return live


class TestFuzzRegression(ExactAssertions):
    def test_ci_seed_1586782166_sc3_bigint_column_holding_real(self) -> None:
        # Minimized from the CI failure: qty is BIGINT, the UPDATE stores REAL
        # 0.6 in five rows of the group, the DELETE removes them again.
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, label TEXT, qty BIGINT NOT NULL DEFAULT 0, amount NUMERIC(18, 4));"
        view = "SELECT label, COUNT(*) AS row_count, SUM(qty) AS total_qty, AVG(amount) AS average_amount FROM t GROUP BY label"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema)
        conn.executemany(
            "INSERT INTO t VALUES (?, 'hot', ?, ?)",
            [(2, 91, None), (3, 32, 65.125), (5, 59, 5.125), (6, 96, 86.125), (7, 72, 36.125), (8, 7, 49.125)],
        )
        _install(conn, "v", view, schema)
        conn.execute(
            "UPDATE t SET qty = ((CASE WHEN (ROUND(4)) >= (1) THEN (ROUND(4)) - (1) ELSE (ROUND(4)) END) / 5) "
            "WHERE NOT COALESCE(qty, 0) BETWEEN 5 AND 22"
        )
        self.assertViewExact(conn, "v", view, "after UPDATE storing REAL 0.6")
        # Live SUM is REAL 10.0 here; an INTEGER-affinity backing column used to
        # turn it into INTEGER 10.
        self.assertIs(type(conn.execute("SELECT total_qty FROM v").fetchone()[0]), float)
        conn.execute("DELETE FROM t WHERE id < 8")
        self.assertViewExact(conn, "v", view, "after DELETE of the REAL rows")
        self.assertEqual(conn.execute("SELECT total_qty, typeof(total_qty) FROM v").fetchall(), [(7, "integer")])


class TestCancellationAndHistory(ExactAssertions):
    TYPES = ("REAL", "DOUBLE PRECISION", "FLOAT", "BIGINT", "INTEGER", "NUMERIC(18, 4)", "DECIMAL(10, 2)")

    def _run(self, typ: str, agg: str, ops: Sequence[Tuple[str, Tuple[Any, ...]]], grouped: bool = True) -> None:
        schema = f"CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, x {typ});"
        view = (
            f"SELECT g, COUNT(*) AS n, {agg} AS r FROM t GROUP BY g" if grouped else f"SELECT COUNT(*) AS n, {agg} AS r FROM t"
        )
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema)
        _install(conn, "v", view, schema)
        for i, (sql, args) in enumerate(ops):
            conn.execute(sql, args)
            self.assertViewExact(conn, "v", view, f"{typ} {agg} step {i}: {sql} {args}")

    def test_large_value_retracted(self) -> None:
        ops = [
            ("INSERT INTO t VALUES (1, 'a', 1e16)", ()),
            ("INSERT INTO t VALUES (2, 'a', 1.5)", ()),
            ("DELETE FROM t WHERE id = 1", ()),
        ]
        for typ in self.TYPES:
            for agg in ("SUM(x)", "TOTAL(x)", "AVG(x)"):
                with self.subTest(typ=typ, agg=agg):
                    self._run(typ, agg, ops)
                    self._run(typ, agg, ops, grouped=False)

    def test_decimal_fractions_inserted_and_deleted(self) -> None:
        ops = [("INSERT INTO t VALUES (?, 'a', ?)", (i, v)) for i, v in enumerate([0.1, 0.2, 0.3, 0.7, 7], 1)]
        ops += [("DELETE FROM t WHERE id = ?", (i,)) for i in (2, 4, 1, 3)]
        for typ in self.TYPES:
            for agg in ("SUM(x)", "TOTAL(x)", "AVG(x)"):
                with self.subTest(typ=typ, agg=agg):
                    self._run(typ, agg, ops)

    def test_updates_group_moves_nulls_and_empty_groups(self) -> None:
        ops = [
            ("INSERT INTO t VALUES (1, 'a', 0.1)", ()),
            ("INSERT INTO t VALUES (2, 'a', 3)", ()),
            ("INSERT INTO t VALUES (3, 'b', NULL)", ()),
            ("UPDATE t SET x = 0.25 WHERE id = 2", ()),
            ("UPDATE t SET g = 'b' WHERE id = 1", ()),  # group move carrying a REAL
            ("UPDATE t SET x = 4, g = 'a' WHERE id = 3", ()),
            ("UPDATE t SET x = NULL WHERE id = 2", ()),
            ("DELETE FROM t WHERE g = 'b'", ()),  # group emptied
            ("INSERT INTO t VALUES (5, 'b', 2)", ()),  # group re-created with an integer
            ("UPDATE t SET x = x + 0.5", ()),  # multi-row statement
            ("UPDATE t SET x = CAST(x AS INTEGER)", ()),  # back to integers only
            ("DELETE FROM t", ()),
        ]
        for typ in self.TYPES:
            for agg in ("SUM(x)", "TOTAL(x)", "AVG(x)"):
                with self.subTest(typ=typ, agg=agg):
                    self._run(typ, agg, ops)
                    self._run(typ, agg, ops, grouped=False)

    def test_update_never_counts_new_value_twice(self) -> None:
        # Regression for an intermediate design that decided fold-vs-recompute
        # per step: the OLD step recomputed (magnitude guard) and already saw
        # the NEW row, then the NEW step folded it again (TOTAL 52.0 vs 26.0).
        ops = [
            ("INSERT INTO t VALUES (1, 'a', 9007199254740992)", ()),
            ("UPDATE t SET x = 26 WHERE id = 1", ()),
            ("UPDATE t SET x = 0.5 WHERE id = 1", ()),
            ("UPDATE t SET x = 9007199254740993 WHERE id = 1", ()),
            ("UPDATE t SET x = -3 WHERE id = 1", ()),
        ]
        for typ in ("BIGINT", "INTEGER", "NUMERIC(18, 4)"):
            for agg in ("SUM(x)", "TOTAL(x)", "AVG(x)"):
                with self.subTest(typ=typ, agg=agg):
                    self._run(typ, agg, ops)

    def test_negative_zero_and_storage_class(self) -> None:
        ops = [
            ("INSERT INTO t VALUES (1, 'a', -0.0)", ()),
            ("INSERT INTO t VALUES (2, 'a', 4)", ()),
            ("INSERT INTO t VALUES (3, 'a', 6.0)", ()),
            ("DELETE FROM t WHERE id = 2", ()),
        ]
        for typ in self.TYPES:
            for agg in ("SUM(x)", "TOTAL(x)", "AVG(x)"):
                with self.subTest(typ=typ, agg=agg):
                    self._run(typ, agg, ops)

    def test_beyond_two_pow_53(self) -> None:
        big = 2**61  # partial and final sums stay inside int64, beyond 2**53
        ops = [
            ("INSERT INTO t VALUES (1, 'a', ?)", (big,)),
            ("INSERT INTO t VALUES (2, 'a', ?)", (big - 1,)),
            ("INSERT INTO t VALUES (3, 'a', 1)", ()),
            ("DELETE FROM t WHERE id = 1", ()),
            ("INSERT INTO t VALUES (4, 'a', 0.5)", ()),
            ("DELETE FROM t WHERE id = 4", ()),
        ]
        for typ in ("BIGINT", "INTEGER"):
            for agg in ("SUM(x)", "TOTAL(x)", "AVG(x)"):
                with self.subTest(typ=typ, agg=agg):
                    self._run(typ, agg, ops)


class TestOtherViewShapes(ExactAssertions):
    SCHEMA = (
        "CREATE TABLE p (id INTEGER PRIMARY KEY, g TEXT NOT NULL);\n"
        "CREATE TABLE t (id INTEGER PRIMARY KEY, pid INTEGER NOT NULL REFERENCES p(id), g TEXT, h INTEGER NOT NULL DEFAULT 0, x REAL, y BIGINT);"
    )
    VIEWS = {
        "join": "SELECT p.g AS g, SUM(t.x) AS s, TOTAL(t.x) AS tt, AVG(t.x) AS a FROM t JOIN p ON t.pid = p.id GROUP BY p.g",
        "union_all": "SELECT g, SUM(x) AS s, TOTAL(x) AS tt, AVG(x) AS a FROM (SELECT g, x FROM t UNION ALL SELECT g, 1.5 AS x FROM p) AS u GROUP BY g",
        "expr_group": "SELECT UPPER(g) AS gg, SUM(x) AS s, TOTAL(y) AS tt, AVG(x) AS a FROM t GROUP BY UPPER(g)",
        "filter": "SELECT g, SUM(x) FILTER (WHERE h > 0) AS s, AVG(y) AS a FROM t GROUP BY g",
        "having": "SELECT g, SUM(x) AS s FROM t GROUP BY g HAVING SUM(x) > 0",
        "where": "SELECT g, SUM(y) AS s, TOTAL(x) AS tt FROM t WHERE h <> 2 GROUP BY g",
        "multi_group": "SELECT g, h, SUM(x + y) AS s, AVG(y) AS a FROM t GROUP BY g, h",
        "distinct": "SELECT g, SUM(DISTINCT x) AS s, TOTAL(DISTINCT y) AS tt, AVG(DISTINCT x) AS a FROM t GROUP BY g",
    }

    def test_view_shapes(self) -> None:
        for name, view in self.VIEWS.items():
            with self.subTest(view=name):
                conn = sqlite3.connect(":memory:")
                conn.executescript(self.SCHEMA)
                conn.execute("INSERT INTO p VALUES (1, 'a'), (2, 'b')")
                _install(conn, "v", view, self.SCHEMA)
                steps = [
                    "INSERT INTO t VALUES (1, 1, 'a', 1, 1e16, 3), (2, 1, 'a', 1, 1.5, 0.5), (3, 2, 'b', 0, 0.1, 7), (4, 2, 'b', 2, 0.2, 2)",
                    "DELETE FROM t WHERE id IN (1, 3)",
                    "UPDATE t SET x = 0.3, h = 1 WHERE id = 4",
                    "UPDATE t SET g = 'b', pid = 2 WHERE id = 2",
                    "INSERT INTO t VALUES (5, 1, NULL, 2, 0.1, NULL)",
                    "UPDATE t SET y = y + 0.25",
                    "DELETE FROM t WHERE id = 2",
                ]
                for i, sql in enumerate(steps):
                    conn.execute(sql)
                    self.assertViewExact(conn, "v", view, f"{name} step {i}: {sql}")


def _random_value(rng: random.Random, int64_extremes: bool = False) -> Any:
    k = rng.random()
    if int64_extremes and k < 0.5:
        # Mostly-integer column with int64 extremes: groups whose native SUM
        # overflows (the original view then raises when read) are frequent.
        return rng.choice([2**62, -(2**62), 2**63 - 1, -(2**63), 2**62 + 1]) if k < 0.2 else rng.randint(-50, 50)
    if k < 0.12:
        return None
    if k < 0.40:
        return rng.randint(-50, 50)
    if k < 0.55:
        return rng.choice([0.1, 0.2, 0.3, 0.6, 1.5, -0.0, 2.5, 1e-300])
    if k < 0.62:
        return rng.choice([1e16, -1e16, 2.0**53, 9007199254740993, 1e308])
    if k < 0.85:
        return round(rng.uniform(-1000, 1000), rng.randint(0, 6))
    return rng.uniform(-1e6, 1e6)


RANDOM_VIEWS = (
    "SELECT g, COUNT(*) AS n, SUM(x) AS s, TOTAL(x) AS t, AVG(x) AS a FROM t GROUP BY g",
    "SELECT COUNT(*) AS n, SUM(x) AS s, SUM(y) AS sy, AVG(x) AS a FROM t",
    "SELECT g, SUM(x + y) AS s, AVG(y) AS a FROM t WHERE y IS NOT NULL GROUP BY g",
    "SELECT g, h, SUM(x) AS s, COUNT(x) AS c, AVG(x) AS a, SUM(y) AS sy FROM t GROUP BY g, h",
    "SELECT g, SUM(DISTINCT x) AS s, AVG(DISTINCT x) AS a, TOTAL(DISTINCT x) AS t FROM t GROUP BY g",
)


class TestRandomizedDifferential(ExactAssertions):
    """Seeded random DML against several column types; exact comparison after
    every statement, plus rebuild-vs-incremental equivalence at the end.

    Limits: one base table, five fixed view shapes (grouped, ungrouped,
    expression argument with WHERE, multi-column group, DISTINCT), values drawn
    from integers, short decimals, large magnitudes, -0.0 and subnormals. Seeds:
    MATVIEW_EXACT_FLOAT_SEEDS (default 40). No write may be rejected (the
    base table accepts every statement); a materialized view must raise
    "integer overflow" on read exactly when its original view does, and
    otherwise return the same rows (see TestIntegerOverflow). Only y takes
    int64 extremes; TestScanOrderIndexDifferential covers them in x."""

    SEEDS = range(int(os.environ.get("MATVIEW_EXACT_FLOAT_SEEDS", "40")))

    def _run_seed(self, seed: int) -> Optional[str]:
        rng = random.Random(seed)
        types = ("REAL", "BIGINT", "INTEGER", "NUMERIC(18,4)", "DOUBLE PRECISION")
        xt, yt = rng.choice(types), rng.choice(types)
        schema = f"CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, h INTEGER NOT NULL DEFAULT 0, x {xt}, y {yt});"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema)
        groups = ["a", "b", "c", None]
        nid = 1
        for _ in range(rng.randint(0, 8)):
            conn.execute("INSERT INTO t VALUES (?,?,?,?,?)", (nid, rng.choice(groups), rng.randint(0, 2), _random_value(rng), _random_value(rng, True)))
            nid += 1
        views = []
        for i, v in enumerate(RANDOM_VIEWS):
            _install(conn, f"v{i}", v, schema)
            views.append((f"v{i}", v))
        for step in range(50):
            k = rng.random()
            ids = [r[0] for r in conn.execute("SELECT id FROM t")]
            if k < 0.35 or not ids:
                stmt = ("INSERT INTO t VALUES (?,?,?,?,?)", (nid, rng.choice(groups), rng.randint(0, 2), _random_value(rng), _random_value(rng, True)))
                nid += 1
            elif k < 0.55:
                stmt = ("DELETE FROM t WHERE id = ?", (rng.choice(ids),))
            elif k < 0.80:
                stmt = ("UPDATE t SET g = ?, x = ? WHERE id = ?", (rng.choice(groups), _random_value(rng), rng.choice(ids)))
            elif k < 0.90:
                stmt = ("UPDATE t SET x = x * 0.5 + 0.1 WHERE h = ?", (rng.randint(0, 2),))
            else:
                stmt = ("DELETE FROM t WHERE h = ? AND id % 2 = 0", (rng.randint(0, 2),))
            conn.execute(*stmt)  # a write is never rejected
            for name, v in views:
                live = _outcome(conn, v)
                mv = _outcome(conn, f"SELECT * FROM {name}")
                if not _same_outcome(mv, live):
                    return f"seed={seed} ({xt},{yt}) step={step} {v}\n  MV   {mv}\n  LIVE {live}"
                self.outcome_kinds.add(live[0])
        # Metamorphic: a freshly populated view over the final state must equal
        # the incrementally maintained one (and both equal the live view).
        for name, v in views:
            _install(conn, f"{name}_rebuilt", v, schema)
            inc = _outcome(conn, f"SELECT * FROM {name}")
            reb = _outcome(conn, f"SELECT * FROM {name}_rebuilt")
            if not _same_outcome(inc, reb):
                return f"seed={seed} rebuild != incremental for {v}\n  INC {inc}\n  REB {reb}"
        return None

    def test_random_seeds(self) -> None:
        self.outcome_kinds: set[str] = set()
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                failure = self._run_seed(seed)
                self.assertIsNone(failure, failure)
        # The default seeds reach both evaluable and overflowing view states.
        if len(self.SEEDS) >= 40:
            self.assertEqual(self.outcome_kinds, {"rows", "error"})


class TestIntegerFastPathAndBackfill(ExactAssertions):
    def test_integer_only_workload_never_marks_groups_dirty(self) -> None:
        # Integer-only data keeps the O(1) exact fold: no native recompute.
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT NOT NULL, x BIGINT);"
        view = "SELECT g, SUM(x) AS s, TOTAL(x) AS t, AVG(x) AS a FROM t GROUP BY g"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema)
        _install(conn, "v", view, schema)
        recomputes: List[str] = []
        conn.set_trace_callback(lambda sql: recomputes.append(sql) if "__mv_fold_dirty = 0" in sql else None)
        for i in range(1, 40):
            conn.execute("INSERT INTO t VALUES (?, ?, ?)", (i, "ab"[i % 2], i * 1000003))
        conn.execute("UPDATE t SET x = x - 7 WHERE id % 3 = 0")
        conn.execute("DELETE FROM t WHERE id % 5 = 0")
        conn.set_trace_callback(None)
        self.assertViewExact(conn, "v", view)
        store = conn.execute("SELECT name FROM sqlite_master WHERE name LIKE '__matview_store_v%' AND type = 'table'").fetchone()[0]
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({store})")]
        self.assertIn("__mv_fold_dirty", cols)
        acnt_cols = [c for c in cols if c.startswith("__mv_acnt_")]
        self.assertTrue(acnt_cols)
        rows = conn.execute(f"SELECT __mv_fold_dirty, {', '.join(acnt_cols)} FROM {store}").fetchall()
        self.assertTrue(all(all(v == 0 for v in r) for r in rows), rows)

    def test_real_value_marks_dirty_and_is_cleared(self) -> None:
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT NOT NULL, x BIGINT);"
        view = "SELECT g, SUM(x) AS s FROM t GROUP BY g"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema)
        _install(conn, "v", view, schema)
        conn.execute("INSERT INTO t VALUES (1, 'a', 1), (2, 'a', 0.5)")
        store = conn.execute("SELECT name FROM sqlite_master WHERE name LIKE '__matview_store_v%' AND type = 'table'").fetchone()[0]
        acnt = [r[1] for r in conn.execute(f"PRAGMA table_info({store})") if r[1].startswith("__mv_acnt_")][0]
        self.assertEqual(conn.execute(f"SELECT __mv_fold_dirty, {acnt} FROM {store}").fetchall(), [(0, 1)])
        self.assertViewExact(conn, "v", view)

    def test_incremental_backfill_with_concurrent_writer(self) -> None:
        # Independent connection writes between committed backfill batches,
        # inside and outside the already-folded pk range, with REAL and large
        # values. The final state must equal the live view exactly.
        views = (
            "SELECT g, COUNT(*) AS n, SUM(x) AS s, TOTAL(x) AS t, AVG(x) AS a FROM t GROUP BY g",
            "SELECT COUNT(*) AS n, SUM(x) AS s, TOTAL(x) AS t, AVG(x) AS a FROM t",
        )
        with tempfile.TemporaryDirectory() as d:
            for seed in range(int(os.environ.get("MATVIEW_EXACT_FLOAT_BACKFILL_SEEDS", "30"))):
                rng = random.Random(seed)
                xt = rng.choice(["REAL", "BIGINT", "NUMERIC(18,4)"])
                view = rng.choice(views)
                schema = f"CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT NOT NULL, x {xt});"
                path = os.path.join(d, f"bf{seed}.db")
                c1 = sqlite3.connect(path, isolation_level=None)
                c1.executescript(schema)
                for i in range(1, 25):
                    c1.execute("INSERT INTO t VALUES (?,?,?)", (i, rng.choice("ab"), _random_value(rng)))
                c2 = MaterializedViewManager.configure_sqlite_connection(sqlite3.connect(path, isolation_level=None, timeout=10))
                next_id = [100]

                def writer(_batches: int, _done: int) -> None:
                    for _ in range(rng.randint(1, 3)):
                        ids = [r[0] for r in c2.execute("SELECT id FROM t")]
                        k = rng.random()
                        # A write is never rejected (SUM overflow raises on read).
                        if k < 0.35 or not ids:
                            c2.execute("INSERT INTO t VALUES (?,?,?)", (next_id[0], rng.choice("ab"), _random_value(rng)))
                            next_id[0] += 1
                        elif k < 0.6:
                            c2.execute("DELETE FROM t WHERE id = ?", (rng.choice(ids),))
                        else:
                            c2.execute("UPDATE t SET x = ?, g = ? WHERE id = ?", (_random_value(rng), rng.choice("ab"), rng.choice(ids)))

                _install(c1, "v", view, schema, incremental_backfill=True, batch_size=3, on_progress=writer)
                for _ in range(5):
                    writer(0, 0)
                with self.subTest(seed=seed, typ=xt, view=view):
                    live = _outcome(c1, view)
                    mv = _outcome(c1, "SELECT * FROM v")
                    self.assertTrue(_same_outcome(mv, live), f"MV {mv}\nLIVE {live}")
                c1.close()
                c2.close()


class TestIntegerOverflow(ExactAssertions):
    """Native SUM raises "integer overflow" when the ORIGINAL VIEW IS READ
    over a state whose integer running sum overflows int64; writes to the base
    table never fail. The materialized view must behave identically: no write
    is rejected, and reading it raises exactly when reading the original view
    raises (otherwise it returns the same values). Every check compares the
    materialized reader with the original view on the same database state."""

    def test_write_that_overflows_native_sum_succeeds_and_the_read_raises(self) -> None:
        # Formerly the write was rejected; the base table accepts it, so the
        # materialized view must too, and raise only when read. (SQLCipher runs
        # the same scenario in test_sqlite_distinct_filtered_aggregates.py.)
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x BIGINT);"
        view = "SELECT g, SUM(x) AS s, AVG(x) AS a, COUNT(*) AS n FROM t GROUP BY g"
        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.execute(schema)
        # Not provably INTEGER (non-STRICT BIGINT can hold REAL): refused by default.
        with self.assertRaises(DiagnosedRefusal):
            install_materialized_view_sqlite(conn, f"CREATE VIEW v AS {view};", schema_sql=schema)
        install_materialized_view_sqlite(conn, f"CREATE VIEW v AS {view};", schema_sql=schema, accept_limitations=OPT_IN)
        conn.execute("INSERT INTO t VALUES (1, 1, ?), (2, 2, 7)", (2**62,))
        self.assertEqual(self.assertSameOutcome(conn, "v", view)[0], "rows")
        conn.execute("INSERT INTO t VALUES (3, 1, ?)", (2**62,))  # must not raise
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM t").fetchone()[0], 3)
        self.assertEqual(self.assertSameOutcome(conn, "v", view), ("error", "integer overflow"))
        # Group 2 never overflowed: a read that does not touch group 1's SUM works.
        self.assertEqual(conn.execute("SELECT g, n FROM v WHERE g = 2").fetchall(), [(2, 1)])
        conn.execute("UPDATE t SET x = -5 WHERE id = 3")  # repair by UPDATE
        self.assertEqual(self.assertSameOutcome(conn, "v", view)[0], "rows")
        conn.execute("UPDATE t SET x = ? WHERE id = 3", (M64,))  # break by UPDATE
        self.assertEqual(self.assertSameOutcome(conn, "v", view)[0], "error")
        conn.execute("DELETE FROM t WHERE id = 1")  # repair by DELETE
        self.assertEqual(self.assertSameOutcome(conn, "v", view)[0], "rows")
        conn.execute("INSERT INTO t VALUES (4, 1, 0.5), (5, 1, 1)")  # REAL present: no error
        self.assertEqual(self.assertSameOutcome(conn, "v", view)[0], "rows")
        conn.close()

    def test_multirow_insert_whose_intermediate_state_overflows_succeeds(self) -> None:
        """SQLite row triggers observe each inserted row, not the statement's
        final set. INSERT ... SELECT ... ORDER BY feeds MAX_INT64, then 1, then
        REAL: after the second row the original view would raise, after the
        third it evaluates (the REAL switches SUM to floating point). The
        statement must succeed and the view must equal the original one."""
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, x BIGINT);"
        view = "SELECT SUM(x) AS s FROM t"
        insert_sql = (
            "WITH incoming(id, x) AS (VALUES (?, ?), (?, ?), (?, ?)) "
            "INSERT INTO t(id, x) SELECT id, x FROM incoming ORDER BY id DESC"
        )
        rows = (3, M64, 2, 1, 1, 0.5)
        conn = sqlite3.connect(":memory:")
        conn.execute(schema)
        _install(conn, "v", view, schema)
        conn.execute(insert_sql, rows)
        live = self.assertSameOutcome(conn, "v", view)
        self.assertEqual(live[0], "rows")
        self.assertIs(type(live[1][0][0]), float)
        # The same intermediate state as a final state raises on both sides.
        conn.execute("DELETE FROM t WHERE id = 1")
        self.assertEqual(self.assertSameOutcome(conn, "v", view), ("error", "integer overflow"))

    def test_savepoint_rollback_restores_the_evaluable_view(self) -> None:
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, x BIGINT);"
        view = "SELECT SUM(x) AS s, TOTAL(x) AS tt FROM t"
        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.execute(schema)
        install_materialized_view_sqlite(conn, f"CREATE VIEW v AS {view};", schema_sql=schema, accept_limitations=OPT_IN)
        conn.execute("INSERT INTO t VALUES (1, ?)", (M64 - 3,))
        before = self.assertSameOutcome(conn, "v", view)
        conn.execute("BEGIN")
        conn.execute("SAVEPOINT sp")
        conn.execute("INSERT INTO t VALUES (2, 10)")
        self.assertEqual(self.assertSameOutcome(conn, "v", view)[0], "error")
        conn.execute("ROLLBACK TO sp")
        self.assertEqual(self.assertSameOutcome(conn, "v", view), before)
        conn.execute("COMMIT")
        self.assertEqual(self.assertSameOutcome(conn, "v", view), before)

    def test_other_connections_write_and_snapshot_readers(self) -> None:
        # Independent connections on one WAL database: a reader whose snapshot
        # predates the overflowing commit keeps evaluating; after the commit
        # every new snapshot raises on both sides; a later repairing write from
        # a third connection makes both evaluate again.
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x BIGINT);"
        view = "SELECT g, SUM(x) AS s FROM t GROUP BY g"
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "ovf.db")
            setup = sqlite3.connect(path, isolation_level=None)
            setup.execute("PRAGMA journal_mode=WAL")
            setup.execute(schema)
            setup.execute("INSERT INTO t VALUES (1, 1, ?)", (M64,))
            install_materialized_view_sqlite(setup, f"CREATE VIEW v AS {view};", schema_sql=schema, accept_limitations=OPT_IN)
            reader = sqlite3.connect(path, isolation_level=None)
            writer = MaterializedViewManager.configure_sqlite_connection(
                sqlite3.connect(path, isolation_level=None, timeout=10))
            repairer = MaterializedViewManager.configure_sqlite_connection(
                sqlite3.connect(path, isolation_level=None, timeout=10))
            reader.execute("BEGIN")
            snap = self.assertSameOutcome(reader, "v", view)
            self.assertEqual(snap[0], "rows")
            writer.execute("INSERT INTO t VALUES (2, 1, 1)")  # commits; must not raise
            self.assertEqual(self.assertSameOutcome(reader, "v", view), snap)
            reader.execute("COMMIT")
            self.assertEqual(self.assertSameOutcome(reader, "v", view), ("error", "integer overflow"))
            repairer.execute("INSERT INTO t VALUES (3, 1, -1)")  # rowid order M, 1, -1 still overflows
            self.assertEqual(self.assertSameOutcome(reader, "v", view)[0], "error")
            repairer.execute("DELETE FROM t WHERE id = 2")
            self.assertEqual(self.assertSameOutcome(reader, "v", view)[0], "rows")
            for c in (reader, writer, repairer, setup):
                c.close()

    def test_scan_order_decides_like_the_original_view(self) -> None:
        # Integers only: native SUM raises iff a running prefix in scan order
        # overflows, so a final sum inside int64 can still raise (M, 1, -1) or
        # not (M, -1, 1). Once a group's value is deferred it is evaluated
        # natively at read time and follows the original view's order. (A
        # group whose integer fold never overflowed in trigger order is not
        # deferred: see "Resolve SQLite SUM Overflow Edge Cases" in TODO.md.)
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, x BIGINT);"
        view = "SELECT SUM(x) AS s FROM t"
        cases = (
            ([(1, M64), (2, 1), (3, -1)], "error"),
            ([(1, M64), (2, -1), (3, 1)], "rows"),
            ([(1, I64_MIN), (2, -1), (3, 1)], "error"),
            ([(1, I64_MIN), (2, 1), (3, -1)], "rows"),
            ([(1, I64_MIN)], "rows"),
            ([(1, I64_MIN), (2, 0.0)], "rows"),
        )
        for rows, expected in cases:
            with self.subTest(rows=rows):
                conn = sqlite3.connect(":memory:")
                conn.execute(schema)
                _install(conn, "v", view, schema)
                for r in rows:
                    conn.execute("INSERT INTO t VALUES (?, ?)", r)
                self.assertEqual(self.assertSameOutcome(conn, "v", view, repr(rows))[0], expected)
                # Re-touching the first row keeps the outcome (deferred or not).
                conn.execute("UPDATE t SET x = x WHERE id = 1")
                self.assertEqual(self.assertSameOutcome(conn, "v", view, repr(rows))[0], expected)

    def test_text_values_in_an_untyped_column(self) -> None:
        # A TEXT value's numeric type depends on its content: '9223372036854775807'
        # and '1' are INTEGERs to SUM (overflow), '0.5' is REAL (no error), 'abc'
        # is neither (floating-point mode, no error).
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x);"
        view = "SELECT g, SUM(x) AS s, COUNT(*) AS n FROM t GROUP BY g"
        conn = sqlite3.connect(":memory:")
        conn.execute(schema)
        _install(conn, "v", view, schema)
        steps = [
            ("INSERT INTO t VALUES (1, 1, '9223372036854775807')", "rows"),
            ("INSERT INTO t VALUES (2, 1, '1')", "error"),
            ("INSERT INTO t VALUES (3, 1, '0.5')", "rows"),
            ("DELETE FROM t WHERE id = 3", "error"),
            ("INSERT INTO t VALUES (4, 1, 'abc')", "rows"),
            ("UPDATE t SET x = X'35' WHERE id = 4", "rows"),
            ("DELETE FROM t WHERE id = 4", "error"),
            ("UPDATE t SET x = '-1' WHERE id = 2", "rows"),
        ]
        for sql, expected in steps:
            conn.execute(sql)
            self.assertEqual(self.assertSameOutcome(conn, "v", view, sql)[0], expected, sql)

    def test_distinct_sum_keeps_the_first_seen_of_equal_values(self) -> None:
        # SUM(DISTINCT) keeps whichever of 3 / 3.0 the scan sees first, which
        # decides between an INTEGER and a REAL result; 0.5 has no INTEGER twin.
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x);"
        view = "SELECT g, SUM(DISTINCT x) AS s, COUNT(*) AS n FROM t GROUP BY g"
        conn = sqlite3.connect(":memory:")
        conn.execute(schema)
        _install(conn, "v", view, schema)
        for sql in (
            "INSERT INTO t VALUES (1, 1, 3), (2, 1, 3.0), (3, 2, 3.0), (4, 2, 3)",
            "INSERT INTO t VALUES (5, 1, 4)",
            "INSERT INTO t VALUES (6, 2, 0.5)",
            "DELETE FROM t WHERE id IN (1, 6)",
            "UPDATE t SET x = 3 WHERE id = 3",
        ):
            conn.execute(sql)
            self.assertSameOutcome(conn, "v", view, sql)

    def test_registration_over_already_overflowing_data(self) -> None:
        # The original view is creatable over a state it cannot evaluate; so is
        # the materialized one (initial population must not raise).
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x BIGINT);"
        views = (
            "SELECT g, SUM(x) AS s FROM t GROUP BY g",
            "SELECT SUM(x) AS s, AVG(x) AS a FROM t",
            "SELECT g, SUM(x) * 2 AS s2 FROM t GROUP BY g HAVING SUM(x) > 0",
            # A DISTINCT aggregate makes the backfill run in group-key batches.
            "SELECT g, SUM(x) AS s, COUNT(DISTINCT x) AS d FROM t GROUP BY g",
        )
        for incremental in (False, True):
            for view in views:
                with self.subTest(view=view, incremental=incremental):
                    conn = sqlite3.connect(":memory:")
                    conn.execute(schema)
                    # group 1 overflows; group 2's magnitudes need the exact replay
                    # (-2**62 - 3, no overflow) and no later write touches it.
                    conn.executemany(
                        "INSERT INTO t VALUES (?, ?, ?)", [(1, 1, 2**62), (2, 1, 2**62 + 1), (3, 2, -(2**62)), (4, 2, -3)]
                    )
                    _install(conn, "v", view, schema, **({"incremental_backfill": True, "batch_size": 1} if incremental else {}))
                    self.assertEqual(self.assertSameOutcome(conn, "v", view, view)[0], "error")
                    conn.execute("DELETE FROM t WHERE id = 2")
                    self.assertEqual(self.assertSameOutcome(conn, "v", view, view)[0], "rows")

    def test_view_shapes_join_union_distinct_having_compound(self) -> None:
        # Every compile path that stores a SQLite SUM: single table (HAVING,
        # compound expression, AVG of the same argument), next to DISTINCT
        # aggregates, inner join and UNION ALL.
        schema = (
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x BIGINT);"
            "CREATE TABLE u (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x BIGINT);"
        )
        views = (
            "SELECT g, SUM(x) + 1 AS s1, AVG(x) AS a FROM t GROUP BY g HAVING SUM(x) <> 3",
            "SELECT g, TOTAL(DISTINCT x) AS td, AVG(DISTINCT x) AS ad, SUM(x) AS s FROM t GROUP BY g",
            "SELECT t.g, SUM(t.x) AS s, COUNT(*) AS n FROM t JOIN u ON u.id = t.id GROUP BY t.g",
            "SELECT g, SUM(x) AS s FROM (SELECT g, x FROM t UNION ALL SELECT g, x FROM u) GROUP BY g",
        )
        script = [
            "INSERT INTO u VALUES (1, 1, 1), (2, 1, 1), (3, 1, 1), (4, 2, 1)",
            "INSERT INTO t VALUES (1, 1, 9223372036854775807)",
            "INSERT INTO t VALUES (2, 1, 1)",
            "INSERT INTO t VALUES (3, 1, -1)",
            "UPDATE t SET x = 0.5 WHERE id = 3",
            "UPDATE t SET x = -2 WHERE id = 3",
            "DELETE FROM t WHERE id = 1",
            "INSERT INTO u VALUES (5, 2, 9223372036854775807), (6, 2, 9223372036854775807)",
            "DELETE FROM u WHERE id = 6",
            "UPDATE t SET g = 2 WHERE id = 2",
        ]
        for i, view in enumerate(views):
            with self.subTest(view=view):
                conn = sqlite3.connect(":memory:")
                conn.executescript(schema)
                _install(conn, f"v{i}", view, schema)
                for sql in script:
                    conn.execute(sql)
                    self.assertSameOutcome(conn, f"v{i}", view, f"{view}\n  after {sql}")
                conn.close()

    def test_join_with_reserved_keyword_columns(self) -> None:
        # The join recompute remaps table aliases in the SUM argument; the
        # generated replay around it (SELECT ... FROM ...) must not be remapped.
        schema = (
            'CREATE TABLE "order" ("key" INTEGER PRIMARY KEY, "user" INTEGER NOT NULL, "select" BIGINT NOT NULL);'
            'CREATE TABLE "group" ("where" INTEGER PRIMARY KEY, "from" TEXT NOT NULL);'
        )
        view = (
            'SELECT g."from" AS "group", SUM(o."select") AS "total", COUNT(*) AS "offset" '
            'FROM "order" AS o JOIN "group" AS g ON o."user" = g."where" GROUP BY g."from"'
        )
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema)
        conn.execute("""INSERT INTO "group" VALUES (1, 'a')""")
        _install(conn, "v", view, schema)
        for sql, expected in (
            (f'INSERT INTO "order" VALUES (1, 1, {M64})', "rows"),
            ('INSERT INTO "order" VALUES (2, 1, 1)', "error"),
            ('INSERT INTO "order" VALUES (3, 1, -1)', "error"),
            ('DELETE FROM "order" WHERE "key" = 2', "rows"),
        ):
            conn.execute(sql)
            self.assertEqual(self.assertSameOutcome(conn, "v", view, sql)[0], expected, sql)

    def test_raising_group_is_recomputed_not_folded(self) -> None:
        # While the native SUM raises, the SUM column holds TOTAL (shared with
        # AVG) and a raise flag. Rows M, 1, -M raise (M + 1 overflows) with a
        # TOTAL of 1.0, small enough for a REAL fold; folding would keep the
        # flag after the overflow disappears. Every step must recompute.
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, x BIGINT);"
        view = "SELECT SUM(x) AS s, AVG(x) AS a, COUNT(*) AS n FROM t"
        conn = sqlite3.connect(":memory:")
        conn.execute(schema)
        _install(conn, "v", view, schema)
        for sql, expected in (
            (f"INSERT INTO t VALUES (1, {M64}), (2, 1), (3, {-M64})", "error"),
            ("INSERT INTO t VALUES (4, 5)", "error"),
            ("DELETE FROM t WHERE id = 2", "rows"),
            ("UPDATE t SET x = 1 WHERE id = 4", "rows"),
            ("INSERT INTO t VALUES (5, 0.5)", "rows"),
        ):
            conn.execute(sql)
            self.assertEqual(self.assertSameOutcome(conn, "v", view, sql)[0], expected, sql)

    def test_scan_order_overflow_after_cancelling_inserts_updates_and_chunks(self) -> None:
        # Reverse-order inserts: (3, 1), (2, -1), (1, -2**63).
        # The fold sees 1 + (-1) + (-2**63) = -2**63 (fits in int64), but native
        # SUM scans in rowid order (1, -2**63), (2, -1), (3, 1) and overflows on
        # row 2. The scan-order-safe (sumpos, sumneg) bounds (< 2**63 - 1) force
        # dirty recompute instead of folding silently.
        min64 = -(2**63)
        for strict_kw in ("", " STRICT"):
            schema = f"CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x INTEGER){strict_kw};"
            view = "SELECT g, SUM(x) AS s, COUNT(*) AS n FROM t GROUP BY g"
            with self.subTest(strict=bool(strict_kw)):
                conn = sqlite3.connect(":memory:")
                conn.execute(schema)
                _install(conn, "v", view, schema)
                # 1. Single-row -2**63 must never raise ABS(-2**63) overflow.
                conn.execute("INSERT INTO t VALUES (10, 2, ?)", (min64,))
                self.assertEqual(self.assertSameOutcome(conn, "v", view, "single -2**63")[0], "rows")
                # 2. Reverse-order cancelling inserts into group 1 -> raises on read.
                conn.execute("INSERT INTO t VALUES (3, 1, 1)")
                conn.execute("INSERT INTO t VALUES (2, 1, -1)")
                conn.execute("INSERT INTO t VALUES (1, 1, ?)", (min64,))
                self.assertEqual(self.assertSameOutcome(conn, "v", view, "reverse insert overflow")[0], "error")
                # Non-overflowing group 2 is still readable with exact value.
                self.assertEqual(conn.execute("SELECT g, s, n FROM v WHERE g = 2").fetchall(), [(2, min64, 1)])
                # 3. Deleting the overflowing row recovers group 1.
                conn.execute("DELETE FROM t WHERE id = 1")
                self.assertEqual(self.assertSameOutcome(conn, "v", view, "after delete -2**63")[0], "rows")
                # 4. Same-group UPDATE triggering scan-order overflow and recovery.
                conn.execute("INSERT INTO t VALUES (1, 1, ?)", (min64,))
                conn.execute("UPDATE t SET x = 1 WHERE id = 2")  # (-2**63, 1, 1) -> no overflow
                self.assertEqual(self.assertSameOutcome(conn, "v", view, "same-group update safe")[0], "rows")
                conn.execute("UPDATE t SET x = -1 WHERE id = 2")  # (-2**63, -1, 1) -> overflow
                self.assertEqual(self.assertSameOutcome(conn, "v", view, "same-group update overflow")[0], "error")
                conn.execute("UPDATE t SET x = 0 WHERE id = 2")
                self.assertEqual(self.assertSameOutcome(conn, "v", view, "same-group update recover")[0], "rows")
                conn.close()

        # 5. Cross-chunk incremental backfill with cancelling large values.
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x INTEGER);"
        view = "SELECT g, SUM(x) AS s FROM t GROUP BY g"
        for batch_size in (1, 2):
            with self.subTest(chunk_batch_size=batch_size):
                conn = sqlite3.connect(":memory:")
                conn.execute(schema)
                conn.executemany(
                    "INSERT INTO t VALUES (?, 1, ?)",
                    [(1, 2**62), (2, 2**62), (3, -(2**62))],
                )
                _install(conn, "v", view, schema, incremental_backfill=True, batch_size=batch_size)
                self.assertEqual(self.assertSameOutcome(conn, "v", view, f"chunk batch={batch_size}")[0], "error")
                conn.execute("DELETE FROM t WHERE id = 2")
                self.assertEqual(self.assertSameOutcome(conn, "v", view, f"chunk recover batch={batch_size}")[0], "rows")
                conn.close()

    def test_distinct_sum_bounds_count_each_value_once(self) -> None:
        # The (sumpos, sumneg) bounds of SUM(DISTINCT x) cover the group's
        # DISTINCT values: a repeated value neither adds to them nor, when one
        # of its rows leaves, takes away from them. 2**62 and 2**62 - 1 reach
        # 2**63 - 1, so the scan 2**62, 2**62 - 1, 1, -2**62 overflows on the
        # third value although the sum fits; a bound that forgot the 2**62 kept
        # by the surviving row would fold the 1 and miss the overflow.
        for strict_kw in ("", " STRICT"):
            schema = f"CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x INTEGER){strict_kw};"
            for view in (
                "SELECT g, SUM(DISTINCT x) AS s FROM t GROUP BY g",
                "SELECT SUM(DISTINCT x) AS s FROM t",
            ):
                with self.subTest(strict=bool(strict_kw), view=view):
                    conn = sqlite3.connect(":memory:")
                    conn.execute(schema)
                    _install(conn, "v", view, schema)
                    for stmt, params in (
                        ("INSERT INTO t VALUES (1, 1, ?)", (2**62,)),
                        ("INSERT INTO t VALUES (2, 1, ?)", (2**62,)),  # a repeat: no new distinct value
                        ("DELETE FROM t WHERE id = 2", ()),  # the surviving row still holds 2**62
                        ("INSERT INTO t VALUES (4, 1, ?)", (2**62 - 1,)),
                        ("INSERT INTO t VALUES (6, 1, ?)", (-(2**62),)),
                    ):
                        conn.execute(stmt, params)
                        self.assertEqual(self.assertSameOutcome(conn, "v", view, stmt)[0], "rows")
                    conn.execute("INSERT INTO t VALUES (5, 1, 1)")  # scan order 2**62, 2**62 - 1, 1: overflow
                    self.assertEqual(self.assertSameOutcome(conn, "v", view, "overflowing scan order")[0], "error")
                    conn.execute("INSERT INTO t VALUES (7, 1, 1)")  # a repeat of 1, after the -2**62
                    conn.execute("DELETE FROM t WHERE id = 5")  # the 1 moves behind the -2**62: no overflow
                    self.assertEqual(self.assertSameOutcome(conn, "v", view, "repeat keeps the value")[0], "rows")
                    conn.execute("INSERT INTO t VALUES (3, 1, 1)")  # in front of 2**62 - 1 again: overflow
                    self.assertEqual(self.assertSameOutcome(conn, "v", view, "moved in front")[0], "error")
                    conn.close()

    def test_distinct_sum_overflow_raises_on_read_not_write(self) -> None:
        # SUM(DISTINCT) resolves without raising at write time, stores TOTAL +
        # raise flag on overflow, raises "integer overflow" on read, and
        # preserves SQLite's first-seen scan order and storage class (1 vs 1.0).
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x BLOB);"
        views = (
            "SELECT SUM(DISTINCT x) AS s FROM t",
            "SELECT g, SUM(DISTINCT x) AS s, AVG(DISTINCT x) AS a, COUNT(DISTINCT x) AS c FROM t GROUP BY g",
            "SELECT g, SUM(DISTINCT x) AS s FROM t WHERE id > 0 GROUP BY g",
        )
        for view in views:
            with self.subTest(view=view):
                conn = sqlite3.connect(":memory:")
                conn.execute(schema)
                _install(conn, "v", view, schema)
                conn.execute("INSERT INTO t VALUES (1, 1, ?)", (M64,))
                # Overflowing write succeeds (never rejects the write); read raises.
                try:
                    conn.execute("INSERT INTO t VALUES (2, 1, 1)")
                except sqlite3.OperationalError as exc:
                    self.fail(f"SUM(DISTINCT) overflowing write must not raise: {exc}")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM t").fetchone()[0], 2)
                self.assertEqual(self.assertSameOutcome(conn, "v", view, "distinct overflow")[0], "error")
                # Duplicate value does not change the overflow state.
                try:
                    conn.execute("INSERT INTO t VALUES (3, 1, 1)")
                except sqlite3.OperationalError as exc:
                    self.fail(f"SUM(DISTINCT) duplicate write must not raise: {exc}")
                self.assertEqual(self.assertSameOutcome(conn, "v", view, "distinct dup")[0], "error")
                # Removing both 1s recovers the group to exact M64.
                conn.execute("DELETE FROM t WHERE id IN (2, 3)")
                self.assertEqual(self.assertSameOutcome(conn, "v", view, "distinct recover")[0], "rows")
                conn.close()

        # First-seen storage class (1 vs 1.0) in SUM(DISTINCT) and pre-existing
        # overflowing data at registration time (both full and incremental backfill).
        view_g = "SELECT g, SUM(DISTINCT x) AS s FROM t GROUP BY g"
        for incremental in (False, True):
            with self.subTest(distinct_preexisting_incremental=incremental):
                conn = sqlite3.connect(":memory:")
                conn.execute(schema)
                conn.executemany(
                    "INSERT INTO t VALUES (?, ?, ?)",
                    [
                        # Group 1: first-seen 1 is INTEGER -> M64 + 1 overflows; trailing 1.0 is deduplicated.
                        (1, 1, M64),
                        (2, 1, 1),
                        (3, 1, 1.0),
                        # Group 2: first-seen 1.0 is REAL -> floating-point sum, no overflow; trailing 1 is deduplicated.
                        (4, 2, M64),
                        (5, 2, 1.0),
                        (6, 2, 1),
                    ],
                )
                try:
                    _install(conn, "v", view_g, schema, incremental_backfill=incremental, batch_size=1)
                except sqlite3.OperationalError as exc:
                    self.fail(f"SUM(DISTINCT) registration over overflowing data must not raise: {exc}")
                self.assertEqual(self.assertSameOutcome(conn, "v", view_g, "group 1 overflow")[0], "error")
                # Group 2 is readable and matches live view bit-for-bit.
                mv_g2 = conn.execute("SELECT g, s FROM v WHERE g = 2").fetchall()
                live_g2 = conn.execute(f"SELECT g, s FROM ({view_g}) WHERE g = 2").fetchall()
                self.assertTrue(_same_rows(mv_g2, live_g2), (mv_g2, live_g2))
                # Deleting row 2 makes 1.0 first-seen in group 1 -> recovers to float!
                conn.execute("DELETE FROM t WHERE id = 2")
                self.assertEqual(self.assertSameOutcome(conn, "v", view_g, "group 1 recover to 1.0")[0], "rows")
                conn.close()

    def test_indexed_and_automatic_index_plans_match_live_view(self) -> None:
        """Regression tests for indexed and automatic-index plans where values sum
        to >= 2**62 in magnitude (so the fast bound does not apply) without overflowing
        in the live view's scan order: join, SUM(DISTINCT) with a user index on x,
        UNION ALL, and single-table SUM with an index on g."""
        from matview import MaterializedViewManager

        # 1. Join (STRICT, no user index -> automatic covering index on u(g)):
        #    live view scans t in rowid order and returns -6917529027641081855.
        for incremental in (False, True):
            with self.subTest(case="join_auto_index", incremental=incremental):
                conn = sqlite3.connect(":memory:")
                MaterializedViewManager.configure_sqlite_connection(conn)
                conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INT NOT NULL, x INT) STRICT")
                conn.execute("CREATE TABLE u (k INTEGER PRIMARY KEY, g INT NOT NULL) STRICT")
                conn.execute("INSERT INTO u VALUES (1, 2)")
                conn.execute(
                    "INSERT INTO t VALUES (2, 2, 4611686018427387904), "
                    "(7, 2, -6917529027641081856), (8, 2, -4611686018427387903)"
                )
                conn.commit()
                mgr = MaterializedViewManager(conn)
                view = "SELECT u.g AS g, SUM(t.x) AS s FROM t JOIN u ON t.g = u.g GROUP BY u.g"
                eqp = " ".join(str(r[3]) for r in conn.execute(f"EXPLAIN QUERY PLAN {view}").fetchall())
                self.assertIn("AUTOMATIC", eqp.upper(), eqp)
                plan = mgr.register_view(f"CREATE VIEW v AS {view};", populate=not incremental)
                if incremental:
                    mgr.backfill_incrementally(plan, batch_size=2, snapshot_isolation=True)
                try:
                    got = conn.execute("SELECT * FROM v").fetchall()
                except sqlite3.OperationalError as exc:
                    self.fail(f"SUM(DISTINCT) under t_x raised {exc}")
                self.assertEqual(got, [(2, -6917529027641081855)])
                self.assertEqual(conn.execute("SELECT * FROM v").fetchall(), conn.execute(view).fetchall())
                conn.close()

        # 2a. R1: SUM(DISTINCT x) with covering INDEX(g, x) — live view scans
        #     the covering index in ascending x order (-5e18, 4e18, 6e18 -> 5e18)
        #     without overflowing; resolver must use the same index order.
        for incremental in (False, True):
            with self.subTest(case="sum_distinct_covering_index_gx", incremental=incremental):
                conn = sqlite3.connect(":memory:")
                MaterializedViewManager.configure_sqlite_connection(conn)
                conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INT NOT NULL, x INT) STRICT")
                conn.execute("CREATE INDEX t_gx ON t(g, x)")
                conn.executemany(
                    "INSERT INTO t VALUES (?, 1, ?)",
                    [(1, 6000000000000000000), (2, 4000000000000000000), (3, -5000000000000000000)],
                )
                conn.commit()
                mgr = MaterializedViewManager(conn)
                view = "SELECT g, SUM(DISTINCT x) AS s FROM t GROUP BY g"
                plan = mgr.register_view(f"CREATE VIEW v AS {view};", populate=not incremental)
                if incremental:
                    mgr.backfill_incrementally(plan, batch_size=2, snapshot_isolation=True)
                self.assertEqual(conn.execute("SELECT * FROM v").fetchall(), [(1, 5000000000000000000)])
                self.assertEqual(conn.execute("SELECT * FROM v").fetchall(), conn.execute(view).fetchall())
                conn.execute("INSERT INTO t VALUES (4, 1, 10)")
                conn.commit()
                self.assertEqual(conn.execute("SELECT * FROM v").fetchall(), conn.execute(view).fetchall())
                conn.execute("DELETE FROM t WHERE id = 4")
                conn.commit()
                self.assertEqual(conn.execute("SELECT * FROM v").fetchall(), [(1, 5000000000000000000)])
                conn.close()

        # 2b. R1 scalar: ungrouped SUM(DISTINCT x) with covering INDEX(x).
        with self.subTest(case="sum_distinct_scalar_covering_index_x"):
            conn = sqlite3.connect(":memory:")
            MaterializedViewManager.configure_sqlite_connection(conn)
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x INT) STRICT")
            conn.execute("CREATE INDEX t_x ON t(x)")
            conn.executemany(
                "INSERT INTO t VALUES (?, ?)",
                [(1, 6000000000000000000), (2, 4000000000000000000), (3, -5000000000000000000)],
            )
            conn.commit()
            mgr = MaterializedViewManager(conn)
            view = "SELECT SUM(DISTINCT x) AS s FROM t"
            mgr.register_view(f"CREATE VIEW v AS {view};")
            self.assertEqual(conn.execute("SELECT * FROM v").fetchall(), [(5000000000000000000,)])
            self.assertEqual(conn.execute("SELECT * FROM v").fetchall(), conn.execute(view).fetchall())
            conn.close()

        # 2c. R2: WITHOUT ROWID + INDEX(g, x DESC) + ANALYZE + WHERE y > 0.
        #     Start with (2**62), (-4e18 - 2), then insert (2**62 - 1), (-4e18),
        #     (-6e18): both sumpos and sumneg saturate at 2**63 - 1, forcing
        #     dirty recompute so the materialized view matches live SQLite.
        with self.subTest(case="without_rowid_desc_index_r2"):
            conn = sqlite3.connect(":memory:")
            MaterializedViewManager.configure_sqlite_connection(conn)
            conn.execute(
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, "
                "x INTEGER NOT NULL, y INTEGER NOT NULL) WITHOUT ROWID"
            )
            conn.execute("CREATE INDEX t_gx_desc ON t(g, x DESC)")
            conn.executemany(
                "INSERT INTO t VALUES (?, 1, ?, 1)",
                [(1, 2**62), (2, -4000000000000000002)],
            )
            conn.execute("ANALYZE")
            conn.commit()
            mgr = MaterializedViewManager(conn, accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"])
            view = "SELECT g, SUM(x) AS s FROM t WHERE y > 0 GROUP BY g"
            mgr.register_view(f"CREATE VIEW v AS {view};")
            self.assertEqual(self.assertSameOutcome(conn, "v", view, "r2 initial")[0], "rows")
            for rid, val in ((3, 2**62 - 1), (4, -4000000000000000000), (5, -6000000000000000000)):
                conn.execute("INSERT INTO t VALUES (?, 1, ?, 1)", (rid, val))
                conn.commit()
                self.assertSameOutcome(conn, "v", view, f"r2 insert {rid}")
            conn.execute("DELETE FROM t WHERE id = 5")
            conn.commit()
            self.assertEqual(self.assertSameOutcome(conn, "v", view, "r2 delete 5")[0], "rows")
            conn.close()

        # 3. UNION ALL (FLOAT_REASSOCIATION_ALLOWED, all integers):
        #    live view returns -4611686018427387906 without overflowing.
        with self.subTest(case="union_all_non_overflowing_integers"):
            conn = sqlite3.connect(":memory:")
            MaterializedViewManager.configure_sqlite_connection(conn)
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INT, x)")
            conn.execute("CREATE TABLE t2 (id INTEGER PRIMARY KEY, g INT, x)")  # the arms of a compound select agree on the affinity of x
            conn.execute("INSERT INTO t VALUES (2, 2, -1), (6, 2, 4611686018427387903)")
            conn.execute("INSERT INTO t2 VALUES (7, 2, -9223372036854775808)")
            conn.commit()
            mgr = MaterializedViewManager(conn, accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"])
            view = "SELECT g, SUM(x) AS s FROM (SELECT g, x FROM t UNION ALL SELECT g, x FROM t2) GROUP BY g"
            mgr.register_view(f"CREATE VIEW v AS {view};")
            self.assertEqual(conn.execute("SELECT * FROM v").fetchall(), [(2, -4611686018427387906)])
            self.assertEqual(conn.execute("SELECT * FROM v").fetchall(), conn.execute(view).fetchall())
            conn.close()

        # 4. Single-table SUM with CREATE INDEX t_g ON t(g) (indexed group-key scan).
        with self.subTest(case="single_table_indexed_group_key"):
            conn = sqlite3.connect(":memory:")
            MaterializedViewManager.configure_sqlite_connection(conn)
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INT NOT NULL, x INT) STRICT")
            conn.execute("CREATE INDEX t_g ON t(g)")
            conn.execute(
                "INSERT INTO t VALUES (2, 2, 4611686018427387904), "
                "(7, 2, -6917529027641081856), (8, 2, -4611686018427387903)"
            )
            conn.commit()
            mgr = MaterializedViewManager(conn)
            view = "SELECT g, SUM(x) AS s FROM t GROUP BY g"
            mgr.register_view(f"CREATE VIEW v AS {view};")
            self.assertEqual(conn.execute("SELECT * FROM v").fetchall(), [(2, -6917529027641081855)])
            conn.execute("INSERT INTO t VALUES (1, 1, 1), (3, 1, -1), (4, 1, -9223372036854775808)")
            conn.commit()
            self.assertEqual(conn.execute("SELECT * FROM v ORDER BY g").fetchall(), conn.execute(f"{view} ORDER BY g").fetchall())
            conn.close()

        # 5. Single-table alias collision (__mv_init).
        with self.subTest(case="single_mv_init_alias"):
            schema_ac = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, x BIGINT);"
            view_ac = "SELECT __mv_init.g, SUM(__mv_init.x) AS s FROM t AS __mv_init GROUP BY __mv_init.g"
            conn = sqlite3.connect(":memory:")
            conn.executescript(schema_ac)
            conn.executemany(
                "INSERT INTO t VALUES (?, ?, ?)",
                [(1, 1, M64), (2, 2, 2**62), (3, 1, 1), (4, 2, 10)],
            )
            _install(conn, "v", view_ac, schema_ac)
            mv_g2 = conn.execute("SELECT g, s FROM v WHERE g = 2").fetchall()
            live_g2 = conn.execute(f"SELECT g, s FROM ({view_ac}) WHERE g = 2").fetchall()
            self.assertTrue(_same_rows(mv_g2, live_g2), (mv_g2, live_g2))
            conn.close()

    def test_avg_alone_never_rejects_writes(self) -> None:
        # Native AVG does not raise on int64 overflow (it continues in floating
        # point); the hidden sum is recomputed with TOTAL, which does not raise.
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, x BIGINT);"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema)
        view = "SELECT COUNT(*) AS n, AVG(x) AS a, TOTAL(x) AS t FROM t"
        _install(conn, "v", view, schema)
        conn.execute("INSERT INTO t VALUES (1, ?), (2, ?), (3, 1)", (2**62, 2**62))
        conn.execute("DELETE FROM t WHERE id = 1")
        live = conn.execute(view).fetchall()
        self.assertTrue(_same_rows(conn.execute("SELECT * FROM v").fetchall(), live), live)


TWO53 = 2**53


class TestScanOrderIndexDifferential(ExactAssertions):
    """Randomized differential for the scan order of SQLite integer SUM.

    Native SUM raises "integer overflow" when a prefix of its scan order
    overflows int64, and the scan order depends on the plan: the table's rowid
    order, or the order of an index the planner picks for the view (ASC, DESC,
    covering). The materialized view must raise on read exactly when the
    original view does and otherwise return the same value and storage class,
    after every INSERT, UPDATE and DELETE, whatever indexes exist. The oracle
    is the original view on the same database state.

    Grammar: one table t(id, g, x, y), STRICT INTEGER (default settings) or
    untyped columns where x also holds REAL and NULL (opt-in); zero to two
    indexes drawn from 13 key shapes (ASC/DESC, covering, with and without the
    group key, with the unreferenced column y between the keys), or a single
    expression-key or partial index; six view shapes (grouped, grouped
    with COUNT, ungrouped, grouped and ungrouped SUM(DISTINCT), grouped with a
    WHERE on the unreferenced y); x from int64 extremes,
    +-2**62, +-2**61 and small integers; statements: single-row INSERT with a
    shuffled id, UPDATE of x, g, y or id, DELETE, and multi-row
    INSERT .. SELECT .. ORDER BY. Not covered: UNION ALL/join sources,
    expression arguments, ANALYZE (see test_analyzed_table_...) and CREATE
    INDEX after registration (the plan then changes under a stored value).
    Seeds: MATVIEW_SCAN_ORDER_SEEDS (default 40)."""

    SEEDS = range(int(os.environ.get("MATVIEW_SCAN_ORDER_SEEDS", "40")))
    INDEXES = (
        "(x)", "(x DESC)", "(g)", "(g, x)", "(g, x DESC)", "(g DESC, x)", "(x, g)", "(x DESC, g)", "(g DESC, x DESC)",
        "(g, y, x)", "(y, g, x)", "(y DESC, x)", "(g, y DESC, x DESC)",
    )
    # Expression keys (an UPDATE of the column they read moves the row in the
    # index) and partial indexes. Drawn one at a time: next to a second index
    # on g the planner can scan one for the view and search the other for the
    # group's recompute, a plan mismatch that is a known limit (TODO.md,
    # "Resolve SQLite SUM Overflow Edge Cases").
    SOLO_INDEXES = (
        "(g, y + 0, x)", "(g, -x)", "(g, abs(y - 1), x)", "(g, x COLLATE NOCASE)",
        "(g, x) WHERE y > 1", "(g, y, x) WHERE x IS NOT NULL",
    )
    VIEWS = (
        "SELECT g, SUM(x) AS s FROM t GROUP BY g",
        "SELECT g, SUM(x) AS s, COUNT(*) AS n FROM t GROUP BY g",
        "SELECT SUM(x) AS s FROM t",
        "SELECT g, SUM(DISTINCT x) AS sd FROM t GROUP BY g",
        "SELECT SUM(DISTINCT x) AS sd FROM t",
        "SELECT g, SUM(x) AS s FROM t WHERE y > 1 GROUP BY g",
    )
    INT_POOL = (2**63 - 1, -(2**63), 2**62, -(2**62), 2**62 - 1, 2**61, -(2**61), 1, -1, 0, 7, -7)
    STRICT_SCHEMA = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x INTEGER, y INTEGER) STRICT;"
    # Untyped x: any storage class is allowed; REAL and NULL join the mix.
    UNTYPED_SCHEMA = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x, y);"

    @classmethod
    def scenario(cls, seed: int) -> dict[str, Any]:
        """The seed's schema kind, indexes, initial rows and statements, as plain
        data (the generator never reads the database)."""
        rng = random.Random(seed)
        strict = rng.random() < 0.6

        def value() -> Any:
            if not strict and rng.random() < 0.15:
                return rng.choice((None, 0.5, -0.5, 1e300, 2.0**62))
            return rng.choice(cls.INT_POOL)

        used: set[int] = set()

        def new_id() -> Optional[int]:
            free = [n for n in range(1, 25) if n not in used]
            if not free:
                return None
            used.add(i := rng.choice(free))
            return i

        indexes = [rng.choice(cls.SOLO_INDEXES)] if rng.random() < 0.3 else rng.sample(cls.INDEXES, rng.randint(0, 2))
        initial = [(i, rng.randint(1, 2), value(), rng.randint(0, 3)) for i in map(lambda _: new_id(), range(rng.randint(0, 5))) if i]
        statements: List[Tuple[str, Tuple[Any, ...]]] = []
        for _ in range(30):
            k = rng.random()
            if k < 0.40 or not used:
                if (i := new_id()) is not None:
                    statements.append(("INSERT INTO t VALUES (?, ?, ?, ?)", (i, rng.randint(1, 2), value(), rng.randint(0, 3))))
            elif k < 0.60:
                statements.append(("UPDATE t SET x = ? WHERE id = ?", (value(), rng.choice(sorted(used)))))
            elif k < 0.66:
                statements.append(("UPDATE t SET g = ? WHERE id = ?", (rng.randint(1, 2), rng.choice(sorted(used)))))
            elif k < 0.72:
                # An unreferenced indexed column reorders a covering-index scan.
                statements.append(("UPDATE t SET y = ? WHERE id = ?", (rng.randint(0, 3), rng.choice(sorted(used)))))
            elif k < 0.76 and (moved := new_id()) is not None:
                # A rowid change reorders the table scan without touching x.
                old_id = rng.choice(sorted(used - {moved}) or [moved])
                used.discard(old_id)
                statements.append(("UPDATE t SET id = ? WHERE id = ?", (moved, old_id)))
            elif k < 0.90:
                used.discard(victim := rng.choice(sorted(used)))
                statements.append(("DELETE FROM t WHERE id = ?", (victim,)))
            else:
                fresh = [i for i in (new_id() for _ in range(rng.randint(1, 3))) if i is not None]
                if fresh:
                    # Rows reach the triggers in descending id order.
                    values = ", ".join("(?, ?, ?, ?)" for _ in fresh)
                    statements.append((
                        f"WITH incoming(id, g, x, y) AS (VALUES {values}) "
                        "INSERT INTO t SELECT id, g, x, y FROM incoming ORDER BY id DESC",
                        tuple(p for i in fresh for p in (i, rng.randint(1, 2), value(), rng.randint(0, 3))),
                    ))
        return {"strict": strict, "indexes": indexes, "initial": initial, "statements": statements}

    def play(self, sc: dict[str, Any]) -> Optional[str]:
        """Run a scenario; a description of the first divergence, or None."""
        schema = self.STRICT_SCHEMA if sc["strict"] else self.UNTYPED_SCHEMA
        conn = sqlite3.connect(":memory:")
        conn.execute(schema)
        for i, tail in enumerate(sc["indexes"]):
            conn.execute(f"CREATE INDEX t_i{i} ON t{tail}")
        conn.executemany("INSERT INTO t VALUES (?, ?, ?, ?)", sc["initial"])
        conn.commit()
        views = [(n, v) for n, v in enumerate(self.VIEWS) if len(sc["indexes"]) < 2 or "WHERE" not in v]
        for n, v in views:
            if sc["strict"]:  # default settings: no opt-in
                install_materialized_view_sqlite(conn, f"CREATE VIEW v{n} AS {v};", schema_sql=schema)
            else:
                _install(conn, f"v{n}", v, schema)
        try:
            for step, stmt in enumerate(sc["statements"]):
                conn.execute(*stmt)
                conn.commit()
                for n, v in views:
                    live, mv = _outcome(conn, v), _outcome(conn, f"SELECT * FROM v{n}")
                    if not _same_outcome(mv, live):
                        return f"step {step} {stmt}\n  {v}\n  MV   {mv}\n  LIVE {live}"
                    self.outcome_kinds.add(live[0])
            return None
        finally:
            conn.close()

    def test_random_seeds(self) -> None:
        self.outcome_kinds: set[str] = set()
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                sc = self.scenario(seed)
                failure = self.play(sc)
                self.assertIsNone(failure, f"seed={seed} {sc}\n{failure}")
        if len(self.SEEDS) >= 40:
            self.assertEqual(self.outcome_kinds, {"rows", "error"})

    def test_an_update_that_only_reorders_the_scan_is_seen(self) -> None:
        # (-2**63, 1, -1) in scan order sums to -2**63 and never overflows;
        # moving the -1 row ahead of the 1 row (a rowid change, or a change of
        # an indexed column the view does not read) makes the original view
        # raise although no referenced column changed.
        min64 = -(2**63)
        for strict_kw, index, view in itertools.product(
            ("", " STRICT"),
            ("", "CREATE INDEX t_gyx ON t(g, y, x)"),
            ("SELECT g, SUM(x) AS s FROM t GROUP BY g", "SELECT g, SUM(DISTINCT x) AS s FROM t GROUP BY g"),
        ):
            schema = f"CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x INTEGER, y INTEGER){strict_kw};"
            with self.subTest(strict=bool(strict_kw), index=index, view=view):
                conn = sqlite3.connect(":memory:")
                conn.execute(schema)
                if index:
                    conn.execute(index)
                conn.executemany("INSERT INTO t VALUES (?, 1, ?, ?)", [(1, min64, 1), (2, 1, 2), (3, -1, 3)])
                _install(conn, "v", view, schema)
                self.assertEqual(self.assertSameOutcome(conn, "v", view, "initial")[0], "rows")
                conn.execute("UPDATE t SET id = 4 WHERE id = 2")  # -2**63, -1, 1: overflows
                live = self.assertSameOutcome(conn, "v", view, "rowid update")
                # The covering index orders by (g, y, x): the rowid does not matter.
                self.assertEqual(live[0], "rows" if index else "error")
                conn.execute("UPDATE t SET id = 2 WHERE id = 4")
                self.assertEqual(self.assertSameOutcome(conn, "v", view, "rowid update back")[0], "rows")
                if index:
                    conn.execute("UPDATE t SET y = 0 WHERE id = 3")  # index order: -1 before 1
                    self.assertEqual(self.assertSameOutcome(conn, "v", view, "indexed column update")[0], "error")
                    conn.execute("UPDATE t SET y = 9 WHERE id = 3")
                    self.assertEqual(self.assertSameOutcome(conn, "v", view, "indexed column update back")[0], "rows")
                conn.close()

    def test_distinct_sum_follows_the_scan_of_the_original_aggregate(self) -> None:
        # SUM(DISTINCT x) adds the values in the scan order of the view's own
        # loop (here the table's rowid order), not in the order `SELECT DISTINCT
        # x` would read them: that one takes the index on x (ascending), in
        # which -2**63 meets -2**61 and overflows, while the view's order
        # (MAX, MIN, -2**61) does not.
        schemas = (
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x INTEGER) STRICT;",
            "CREATE TABLE t (id INTEGER NOT NULL PRIMARY KEY, g INTEGER NOT NULL, x INTEGER) STRICT, WITHOUT ROWID;",
        )
        view = "SELECT g, SUM(DISTINCT x) AS sd FROM t GROUP BY g"
        for schema, index in itertools.product(schemas, ("CREATE INDEX i ON t(x)", "CREATE INDEX i ON t(x DESC)")):
            with self.subTest(schema=schema[:60], index=index):
                conn = sqlite3.connect(":memory:")
                conn.execute(schema)
                conn.execute(index)
                conn.execute("INSERT INTO t VALUES (3, 3, ?)", (-(2**61),))
                conn.commit()
                install_materialized_view_sqlite(conn, f"CREATE VIEW v AS {view};", schema_sql=schema)
                self.assertEqual(self.assertSameOutcome(conn, "v", view, "initial")[0], "rows")
                conn.execute("INSERT INTO t VALUES (1, 3, ?)", (2**63 - 1,))
                self.assertSameOutcome(conn, "v", view, "insert MAX")
                conn.execute("INSERT INTO t VALUES (2, 3, ?)", (-(2**63),))
                self.assertEqual(self.assertSameOutcome(conn, "v", view, "insert MIN")[0], "rows")
                conn.execute("UPDATE t SET id = 9 WHERE id = 1")  # MIN, -2**61, MAX: overflows
                self.assertSameOutcome(conn, "v", view, "rowid reorder")
                conn.execute("DELETE FROM t WHERE id = 3")
                self.assertSameOutcome(conn, "v", view, "delete")
                conn.close()

    def test_ungrouped_distinct_sum_follows_the_index_on_its_argument(self) -> None:
        # An ungrouped query with the single aggregate SUM(DISTINCT x) feeds the
        # DISTINCT from an index on x (ascending: -5e18, 4e18, 6e18 does not
        # overflow; the rowid order 6e18, 4e18 does). Next to a second
        # aggregate SQLite scans plainly. The stored value follows both.
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x INTEGER) STRICT;"
        for view in (
            "SELECT SUM(DISTINCT x) AS sd FROM t",
            "SELECT SUM(DISTINCT x) AS sd, COUNT(*) AS n FROM t",
            "SELECT SUM(DISTINCT x) AS sd FROM t WHERE g > 0",
        ):
            with self.subTest(view=view):
                conn = sqlite3.connect(":memory:")
                conn.execute(schema)
                conn.execute("CREATE INDEX i ON t(x)")
                conn.executemany(
                    "INSERT INTO t VALUES (?, 1, ?)",
                    [(1, 6 * 10**18), (2, 4 * 10**18), (3, -5 * 10**18)],
                )
                conn.commit()
                install_materialized_view_sqlite(conn, f"CREATE VIEW v AS {view};", schema_sql=schema)
                self.assertSameOutcome(conn, "v", view, "population")
                for sql in (
                    "INSERT INTO t VALUES (4, 1, 7)",
                    "UPDATE t SET x = 3000000000000000000 WHERE id = 2",
                    "DELETE FROM t WHERE id = 3",
                    "INSERT INTO t VALUES (5, 1, -6000000000000000000)",
                ):
                    conn.execute(sql)
                    self.assertSameOutcome(conn, "v", view, sql)
                conn.close()

    def test_distinct_sum_of_values_above_two_to_the_52_is_exact_at_registration(self) -> None:
        # The single-pass population sums in binary64; it is only exact while
        # both distinct partial sums stay below 2**52.
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x INTEGER) STRICT;"
        view = "SELECT g, SUM(DISTINCT x) AS sd FROM t GROUP BY g"
        conn = sqlite3.connect(":memory:")
        conn.execute(schema)
        conn.executemany("INSERT INTO t VALUES (?, 1, ?)", [(1, 2**53 + 1), (2, 2), (3, 2)])
        conn.commit()
        install_materialized_view_sqlite(conn, f"CREATE VIEW v AS {view};", schema_sql=schema)
        self.assertEqual(self.assertSameOutcome(conn, "v", view, "population")[1], [(1, 2**53 + 3)])
        conn.close()

    def test_a_declared_unique_constraint_does_not_hide_the_live_indexes(self) -> None:
        # The CREATE TABLE text declares a UNIQUE constraint but not the CREATE
        # INDEX statements: the planner's covering index (y, g, x) must still be
        # known, or the UPDATE of g (read by neither the view nor the key) that
        # moves a row inside it is not maintained.
        min64 = -(2**63)
        schema = "CREATE TABLE t (id INTEGER NOT NULL UNIQUE, g INTEGER NOT NULL, x INTEGER, y INTEGER) STRICT;"
        view = "SELECT y, SUM(x) AS s FROM t GROUP BY y"
        conn = sqlite3.connect(":memory:")
        conn.execute(schema)
        conn.execute("CREATE INDEX i ON t(y, g, x)")
        conn.commit()
        install_materialized_view_sqlite(conn, f"CREATE VIEW v AS {view};", schema_sql=schema)
        for sql, params in (
            ("INSERT INTO t VALUES (2, 2, ?, 0)", (min64,)),
            ("INSERT INTO t VALUES (10, 3, 7, 1)", ()),
            ("INSERT INTO t VALUES (28, 3, -1, 1)", ()),
            ("UPDATE t SET y = 1 WHERE id = 2", ()),  # y = 1 in index order: (2, MIN), (3, -1), (3, 7): overflows
            ("UPDATE t SET g = 2 WHERE id = 10", ()),
            ("UPDATE t SET g = 3 WHERE id = 10", ()),
        ):
            conn.execute(sql, params)
            self.assertSameOutcome(conn, "v", view, sql)
        conn.close()

    def test_expression_and_partial_indexes_are_maintained(self) -> None:
        # An index key that is an expression (or collated column) names no column;
        # the columns it reads still move the row in the index, so an UPDATE of
        # them reaches the trigger, and every UPDATE succeeds. Both schema
        # sources are covered: the CREATE TABLE text and the live connection.
        min64 = -(2**63)
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x INTEGER, y INTEGER) STRICT;"
        view = "SELECT g, SUM(x) AS s FROM t GROUP BY g"
        for index in (
            "CREATE INDEX i ON t(g, y + 0, x)",
            "CREATE INDEX i ON t(g, -x)",
            "CREATE INDEX i ON t(g, abs(y - 1), x)",
            "CREATE INDEX i ON t(g, x COLLATE NOCASE)",
            "CREATE INDEX i ON t(g, y, x) WHERE x IS NOT NULL",
        ):
            for source in ("schema_sql", "live"):
                with self.subTest(index=index, source=source):
                    conn = sqlite3.connect(":memory:")
                    MaterializedViewManager.configure_sqlite_connection(conn)
                    conn.execute(schema)
                    conn.execute(index)
                    conn.executemany("INSERT INTO t VALUES (?, 1, ?, ?)", [(1, min64, 1), (2, 1, 2), (3, -1, 3)])
                    conn.commit()
                    if source == "live":
                        MaterializedViewManager(conn).register_view(f"CREATE VIEW v AS {view};")
                    else:
                        install_materialized_view_sqlite(conn, f"CREATE VIEW v AS {view};", schema_sql=schema)
                    self.assertSameOutcome(conn, "v", view, "initial")
                    for sql in (
                        "UPDATE t SET x = 6 WHERE id = 1",
                        "UPDATE t SET x = ? WHERE id = 1",
                        "UPDATE t SET y = 0 WHERE id = 3",
                        "UPDATE t SET g = 2 WHERE id = 2",
                        "UPDATE t SET y = 9 WHERE id = 3",
                        "UPDATE t SET id = 7 WHERE id = 1",
                    ):
                        conn.execute(sql, (min64,) if "?" in sql else ())
                        self.assertSameOutcome(conn, "v", view, sql)
                    conn.close()

    def test_expression_index_columns_move_the_scan(self) -> None:
        # (-2**63, 1, -1) never overflows in the covering index's order
        # (g, y + 0, x) = ids 1, 2, 3; y = 0 on id 3 puts -1 ahead of 1.
        min64 = -(2**63)
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x INTEGER, y INTEGER) STRICT;"
        view = "SELECT g, SUM(x) AS s FROM t GROUP BY g"
        for source in ("schema_sql", "live"):
            with self.subTest(source=source):
                conn = sqlite3.connect(":memory:")
                conn.execute(schema)
                conn.execute("CREATE INDEX i ON t(g, y + 0, x)")
                conn.executemany("INSERT INTO t VALUES (?, 1, ?, ?)", [(1, min64, 1), (2, 1, 2), (3, -1, 3)])
                conn.commit()
                if source == "live":
                    MaterializedViewManager(conn).register_view(f"CREATE VIEW v AS {view};")
                else:
                    install_materialized_view_sqlite(conn, f"CREATE VIEW v AS {view};", schema_sql=schema)
                self.assertEqual(self.assertSameOutcome(conn, "v", view, "initial")[0], "rows")
                conn.execute("UPDATE t SET y = 0 WHERE id = 3")
                self.assertEqual(self.assertSameOutcome(conn, "v", view, "y moved")[0], "error")
                conn.execute("UPDATE t SET y = 9 WHERE id = 3")
                self.assertEqual(self.assertSameOutcome(conn, "v", view, "y moved back")[0], "rows")
                conn.close()

    def test_an_update_that_changes_nothing_the_view_reads_rewrites_no_backing_row(self) -> None:
        # Skip no-op rewrites: an UPDATE of the primary key or of an indexed
        # column the view does not read changes one row (the base row) while the
        # stored group cannot depend on the scan order (both partial sums below
        # 2**63 - 1, no REAL value). Once it can, the trigger must still run.
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x INTEGER NOT NULL, y INTEGER) STRICT;"
        views = (
            "SELECT g, SUM(x) AS s, COUNT(*) AS n FROM t GROUP BY g",
            "SELECT g, SUM(x) AS s, AVG(x) AS a FROM t GROUP BY g",
            "SELECT g, SUM(x) AS s FROM t WHERE x > 0 GROUP BY g",
            "SELECT SUM(x) AS s FROM t",
        )
        for view in views:
            with self.subTest(view=view):
                conn = sqlite3.connect(":memory:")
                MaterializedViewManager.configure_sqlite_connection(conn)
                conn.execute(schema)
                conn.execute("CREATE INDEX t_y ON t(y)")
                conn.execute("CREATE INDEX t_gy ON t(g, y)")
                conn.executemany("INSERT INTO t VALUES (?, ?, ?, 1)", [(i, i % 3, i * 10) for i in range(1, 31)])
                conn.commit()
                install_materialized_view_sqlite(conn, f"CREATE VIEW v AS {view};", schema_sql=schema)

                def changes(sql: str) -> int:
                    before = conn.total_changes
                    conn.execute(sql)
                    return conn.total_changes - before

                for sql in ("UPDATE t SET y = 2 WHERE id = 5", "UPDATE t SET id = 105 WHERE id = 5"):
                    self.assertEqual(changes(sql), 1, sql)
                    self.assertViewExact(conn, "v", view, sql)
                # Changing a column the view reads still maintains the group.
                self.assertGreater(changes("UPDATE t SET x = x + 1 WHERE id = 6"), 1)
                self.assertViewExact(conn, "v", view, "x update")
                # A saturated partial sum may depend on the scan order: maintained.
                conn.execute("UPDATE t SET x = ? WHERE id = 6", (2**63 - 1,))
                conn.execute("UPDATE t SET x = ? WHERE id = 9", (-(2**63),))
                self.assertGreater(changes("UPDATE t SET y = 3 WHERE id = 6"), 1)
                self.assertSameOutcome(conn, "v", view, "saturated y update")
                conn.close()

    @unittest.expectedFailure
    def test_analyzed_table_recompute_plan_differs_from_the_view_plan(self) -> None:
        # Known limit (TODO.md, "Resolve SQLite SUM Overflow Edge Cases"): after
        # ANALYZE the planner scans the table for the recompute's
        # `WHERE g = ?` (the statistics say the key is not selective) but the
        # original view scans the covering index (g, x): in index order
        # -2**63, -2**62 overflows; in rowid order -2**63, 2**62, -2**62 does not.
        # (A wider table makes the planner pick the index for both.)
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x);"
        view = "SELECT g, SUM(x) AS s FROM t GROUP BY g"
        conn = sqlite3.connect(":memory:")
        conn.execute(schema)
        conn.execute("CREATE INDEX t_gx ON t(g, x)")
        conn.executemany("INSERT INTO t VALUES (?, 2, ?)", [(6, -7), (1, -(2**63)), (2, 2**62)])
        conn.execute("ANALYZE")
        _install(conn, "v", view, schema)
        conn.execute("UPDATE t SET x = ? WHERE id = 6", (-(2**62),))
        self.assertSameOutcome(conn, "v", view)

class TestBinary64IntegerLimit(ExactAssertions):
    """Integer folds into REAL accumulators (TOTAL, hidden AVG sums) are exact
    only while |partial sums| stay below 2**52. Native TOTAL/AVG over integers
    use an exact int64 sum: TOTAL({2**53, 1, 1}) == 9007199254740994.0, whereas
    a binary64 fold gives 2**53 + 1 -> 2**53 (ties to even) twice."""

    VIEWS = (
        "SELECT TOTAL(x) AS tt FROM t",
        "SELECT AVG(x) AS a FROM t",
        "SELECT g, COUNT(*) AS n, AVG(x) AS a, TOTAL(x) AS tt, SUM(x) AS s FROM t GROUP BY g",
    )
    # Native TOTAL = 2**53 + 4 exactly; a binary64 fold loses both 1s (2**53 + 2).
    ROWS = [(1, "a", TWO53), (2, "a", 1), (3, "a", 1), (4, "a", 2)]

    def test_trigger_folds(self) -> None:
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, x BIGINT);"
        for view in self.VIEWS:
            with self.subTest(view=view):
                conn = sqlite3.connect(":memory:")
                conn.executescript(schema)
                _install(conn, "v", view, schema)
                for row in self.ROWS:
                    conn.execute("INSERT INTO t VALUES (?, ?, ?)", row)
                    self.assertViewExact(conn, "v", view, f"after insert {row}")
                for rid in (2, 1, 3):
                    conn.execute("DELETE FROM t WHERE id = ?", (rid,))
                    self.assertViewExact(conn, "v", view, f"after delete {rid}")

    def test_backfill_chunk_merges_with_integer_only_chunks(self) -> None:
        # Regression: a merge recompute over the whole base table counted rows
        # of later chunks, which were then folded again (TOTAL 24.0 vs 12.0).
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, x BIGINT);"
        datasets = {
            "limit": self.ROWS,
            "double_count": [(1, "a", 3 * 10**15), (2, "a", -3 * 10**15), (3, "a", 5), (4, "a", 7)],
        }
        for label, rows in datasets.items():
            for view in self.VIEWS:
                for batch_size in (1, 2, 3):
                    with self.subTest(data=label, view=view, batch_size=batch_size):
                        conn = sqlite3.connect(":memory:")
                        conn.executescript(schema)
                        conn.executemany("INSERT INTO t VALUES (?, ?, ?)", rows)
                        _install(conn, "v", view, schema, incremental_backfill=True, batch_size=batch_size)
                        self.assertViewExact(conn, "v", view, "after backfill")
                        conn.execute("INSERT INTO t VALUES (100, 'a', 1)")
                        self.assertViewExact(conn, "v", view, "after a post-backfill write")

    def test_backfill_with_writes_between_chunks_beyond_limit(self) -> None:
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, x BIGINT);"
        view = "SELECT g, COUNT(*) AS n, AVG(x) AS a, TOTAL(x) AS tt, SUM(x) AS s FROM t GROUP BY g"
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "lim.db")
            c1 = sqlite3.connect(path, isolation_level=None)
            c1.executescript(schema)
            c1.executemany("INSERT INTO t VALUES (?, ?, ?)", [(i, "ab"[i % 2], TWO53 if i % 3 == 0 else 1) for i in range(1, 13)])
            c2 = MaterializedViewManager.configure_sqlite_connection(sqlite3.connect(path, isolation_level=None, timeout=10))
            nxt = [100]

            def writer(_b: int, _d: int) -> None:
                c2.execute("INSERT INTO t VALUES (?, 'a', ?)", (nxt[0], TWO53 if nxt[0] % 2 else 1))
                c2.execute("UPDATE t SET x = x + 1 WHERE id = 12")
                c2.execute("DELETE FROM t WHERE id = 3")
                nxt[0] += 1

            _install(c1, "v", view, schema, incremental_backfill=True, batch_size=2, on_progress=writer)
            self.assertViewExact(c1, "v", view, "after backfill with concurrent writer")
            c1.close()
            c2.close()


class TestDistinctNumericConversion(ExactAssertions):
    def test_text_and_blob_inputs(self) -> None:
        cases = [
            ("VARCHAR(10)", ["2.25", "5", "abc", "7"]),
            ("TEXT", ["1e3", "0x10", " 4 "]),
            ("BLOB", [b"\x01", b"12"]),
        ]
        views = (
            "SELECT g, SUM(DISTINCT x) AS s, TOTAL(DISTINCT x) AS tt, AVG(DISTINCT x) AS a FROM t GROUP BY g",
            "SELECT g, SUM(x) AS s, TOTAL(x) AS tt, AVG(x) AS a FROM t GROUP BY g",
        )
        for typ, values in cases:
            for view in views:
                with self.subTest(typ=typ, view=view):
                    schema = f"CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, x {typ});"
                    conn = sqlite3.connect(":memory:")
                    conn.executescript(schema)
                    _install(conn, "v", view, schema)
                    for i, value in enumerate(values, 1):
                        conn.execute("INSERT INTO t VALUES (?, ?, ?)", (i, "ab"[i % 2], value))
                        self.assertViewExact(conn, "v", view, f"after insert {value!r}")
                    conn.execute("DELETE FROM t WHERE id = 1")
                    self.assertViewExact(conn, "v", view, "after delete")

    def test_avg_distinct_never_rejects_writes(self) -> None:
        # Native AVG(DISTINCT) does not raise on int64 overflow; the hidden sum
        # is TOTAL(DISTINCT), so the write is accepted as without the view.
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, x BIGINT);"
        view = "SELECT g, COUNT(*) AS n, AVG(DISTINCT x) AS a, TOTAL(DISTINCT x) AS tt FROM t GROUP BY g"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema)
        _install(conn, "v", view, schema)
        conn.execute("INSERT INTO t VALUES (1, 'a', 9223372036854775807)")
        conn.execute("INSERT INTO t VALUES (2, 'a', 5)")
        self.assertViewExact(conn, "v", view)

    def test_initial_populate_of_avg_over_overflowing_sum(self) -> None:
        # Native AVG is defined although SUM over the same rows overflows; the
        # hidden sum is populated with TOTAL so installation succeeds.
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, y BIGINT);"
        view = "SELECT g, AVG(y) AS a FROM t GROUP BY g"
        for incremental in (False, True):
            with self.subTest(incremental_backfill=incremental):
                conn = sqlite3.connect(":memory:")
                conn.executescript(schema)
                conn.execute("INSERT INTO t VALUES (1, 'a', 9223372036854775807), (2, 'a', 5)")
                _install(conn, "v", view, schema, incremental_backfill=incremental, batch_size=1)
                self.assertViewExact(conn, "v", view)


class TestUntypedColumns(ExactAssertions):
    """SQLite columns without a declared type have BLOB affinity. Regression:
    the schema parser dropped them, so the native join recompute referenced a
    column it did not know and every write to the table failed with "no such
    column" (found by the randomized join differential); grouping by such a
    column stored numbers as TEXT."""

    def test_parsed_and_introspected_as_blob(self) -> None:
        from matview import introspect_sqlite_schemas
        from matview.sql_frontend import parse_table_schema

        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, x, y NOT NULL, z);"
        parsed = parse_table_schema(schema)["t"].columns
        self.assertEqual({c: parsed[c].data_type for c in ("x", "y", "z")}, {"x": "BLOB", "y": "BLOB", "z": "BLOB"})
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema)
        introspected = introspect_sqlite_schemas(conn)["t"].columns
        self.assertEqual({c: introspected[c].data_type for c in ("x", "y", "z")}, {"x": "BLOB", "y": "BLOB", "z": "BLOB"})

    def test_pragma_fallback_records_blob(self) -> None:
        """Tables whose DDL yields no parsed columns are introspected through
        PRAGMA table_info; a column without a declared type has BLOB affinity
        there too (recording it as TEXT converts grouped numbers to text)."""
        from unittest import mock

        import matview.connectivity as connectivity
        from matview import introspect_sqlite_schemas

        conn = sqlite3.connect(":memory:")
        conn.executescript("CREATE TABLE t (id INTEGER PRIMARY KEY, x, y NOT NULL, z REAL);")
        with mock.patch.object(connectivity, "parse_table_schema", lambda *a, **k: {}):
            cols = introspect_sqlite_schemas(conn)["t"].columns
        self.assertEqual({c: cols[c].data_type for c in ("x", "y", "z")}, {"x": "BLOB", "y": "BLOB", "z": "REAL"})

    def test_views_over_untyped_columns(self) -> None:
        schema = (
            "CREATE TABLE p (pid INTEGER PRIMARY KEY, g TEXT, w);\n"
            "CREATE TABLE o (id INTEGER PRIMARY KEY, pid INTEGER, x, h INTEGER NOT NULL DEFAULT 0);"
        )
        views = {
            "join_avg": "SELECT p.g AS g, COUNT(*) AS n, SUM(p.w) AS s, AVG(o.x * p.w) AS a FROM o JOIN p ON o.pid = p.pid GROUP BY p.g",
            "single": "SELECT pid, SUM(x) AS s, TOTAL(x) AS tt, AVG(x) AS a, MAX(x) AS m FROM o GROUP BY pid",
            "group_by_untyped": "SELECT x, COUNT(*) AS n FROM o GROUP BY x",
        }
        steps = [
            "INSERT INTO p VALUES (1, 'a', 2), (2, 'b', 0.5)",
            "INSERT INTO o VALUES (1, 1, 1, 0), (2, 1, 2.5, 0), (3, 2, '7', 0), (4, 2, 1e16, 0)",
            "INSERT INTO o VALUES (3, 1, 0.6, 0) ON CONFLICT(id) DO UPDATE SET x = excluded.x, pid = excluded.pid",
            "DELETE FROM o WHERE id = 4",
            "UPDATE p SET w = '3' WHERE pid = 2",
            "UPDATE o SET x = NULL WHERE id = 1",
        ]
        for name, view in views.items():
            with self.subTest(view=name):
                conn = sqlite3.connect(":memory:")
                conn.executescript(schema)
                _install(conn, "v", view, schema)
                for i, sql in enumerate(steps):
                    conn.execute(sql)
                    self.assertViewExact(conn, "v", view, f"{name} step {i}: {sql}")


class TestInfinityAndNaN(ExactAssertions):
    """inf + -inf is NaN, which SQLite returns as NULL: TOTAL is then NULL,
    not 0.0. The TOTAL backing column was NOT NULL, so the write was rejected
    ("NOT NULL constraint failed"), or, under INSERT OR REPLACE, silently
    stored the column default 0.0 (found by the randomized differential)."""

    SCHEMA = (
        "CREATE TABLE p (pid INTEGER PRIMARY KEY, g TEXT, w DOUBLE PRECISION);\n"
        "CREATE TABLE t (id INTEGER PRIMARY KEY, pid INTEGER, g TEXT, x REAL);"
    )
    VIEWS = {
        "single": "SELECT g, TOTAL(x) AS tt, SUM(x) AS s, AVG(x) AS a FROM t GROUP BY g",
        "scalar": "SELECT TOTAL(x) AS tt, SUM(x) AS s, AVG(x) AS a, COUNT(*) AS n FROM t",
        "join": "SELECT p.g AS g, TOTAL(t.x * p.w) AS tt, SUM(p.w) AS s, AVG(t.x) AS a FROM t JOIN p ON t.pid = p.pid GROUP BY p.g",
        "union_all": "SELECT g, TOTAL(x) AS tt, SUM(x) AS s FROM (SELECT g, x FROM t UNION ALL SELECT g, w AS x FROM p) AS u GROUP BY g",
        "distinct": "SELECT g, TOTAL(DISTINCT x) AS tt, AVG(DISTINCT x) AS a FROM t GROUP BY g",
    }

    def test_nan_sums(self) -> None:
        steps = [
            "INSERT INTO p VALUES (1, 'a', 1.0)",
            "INSERT INTO t VALUES (1, 1, 'a', 1e308 * 10), (2, 1, 'a', 2.5)",
            "INSERT INTO t VALUES (3, 1, 'a', -1e308 * 10)",
            "INSERT OR REPLACE INTO p VALUES (1, 'a', -1e308 * 10)",
            "UPDATE t SET x = 4 WHERE id = 3",
            "INSERT OR REPLACE INTO t VALUES (2, 1, 'a', -1e308 * 10)",
            "DELETE FROM t WHERE id = 1",
            "DELETE FROM t",
        ]
        for name, view in self.VIEWS.items():
            with self.subTest(view=name):
                conn = sqlite3.connect(":memory:")
                conn.executescript(self.SCHEMA)
                _install(conn, "v", view, self.SCHEMA)
                for i, sql in enumerate(steps):
                    conn.execute(sql)
                    self.assertViewExact(conn, "v", view, f"{name} step {i}: {sql}")


class TestStorageClassOnlyUpdates(ExactAssertions):
    """In a column without affinity, UPDATE can change INTEGER 3 into REAL 3.0
    (or back) without changing the value: 3 IS 3.0 is true in SQLite. The
    UPDATE trigger guard skipped such rows, so SUM kept REAL 3.0 where the
    original view returns INTEGER 3 (found by the randomized differential:
    UPSERT ... SET x = excluded.x * 2, then UPDATE ... SET x = CAST(x AS
    INTEGER))."""

    def test_integer_real_round_trip(self) -> None:
        views = (
            "SELECT g, COUNT(*) AS n, SUM(x) AS s, TOTAL(x) AS tt, AVG(x) AS a FROM t GROUP BY g",
            "SELECT SUM(x - h) AS s, SUM(DISTINCT x) AS sd, TOTAL(DISTINCT x) AS td FROM t",
        )
        steps = [
            "INSERT INTO t VALUES (1, 'k1', 'a', 1, 1.5)",
            "INSERT INTO t VALUES (2, 'k1', 'a', 1, 1.5) ON CONFLICT(k) DO UPDATE SET x = excluded.x * 2",
            "UPDATE t SET x = CAST(x AS INTEGER)",
            "UPDATE t SET x = 3.0",
            "INSERT INTO t VALUES (3, 'k3', 'a', 0, 4)",
            "UPDATE t SET x = x * 1.0 WHERE id = 3",
            "UPDATE t SET x = CAST(x AS INTEGER) WHERE id = 3",
        ]
        for typ in ("BLOB", ""):
            for view in views:
                with self.subTest(typ=typ, view=view):
                    schema = f"CREATE TABLE t (id INTEGER PRIMARY KEY, k TEXT UNIQUE, g TEXT, h INTEGER NOT NULL DEFAULT 0, x {typ});"
                    conn = sqlite3.connect(":memory:")
                    conn.executescript(schema)
                    _install(conn, "v", view, schema)
                    for i, sql in enumerate(steps):
                        conn.execute(sql)
                        self.assertViewExact(conn, "v", view, f"{typ!r} step {i}: {sql}")


class TestSqliteAffinityRules(unittest.TestCase):
    def test_affinity_rules_in_order(self) -> None:
        from matview.dialects.base import _sqlite_type_affinity

        expected = {
            "INTEGER": "INTEGER", "BIGINT": "INTEGER", "POINT REAL": "INTEGER",
            "FLOATING POINT": "INTEGER", "VARCHAR(10)": "TEXT", "CHARINT": "INTEGER",
            "CLOB": "TEXT", "BLOB": "BLOB", "": "BLOB", "REAL": "REAL", "FLOAT": "REAL",
            "DOUBLE PRECISION": "REAL", "NUMERIC(18,4)": "NUMERIC", "DECIMAL(10,2)": "NUMERIC",
            "BOOLEAN": "NUMERIC", "DATETIME": "NUMERIC",
        }
        for declared, affinity in expected.items():
            self.assertEqual(_sqlite_type_affinity(declared), affinity, declared)

    def test_sum_storage_follows_actual_affinity(self) -> None:
        # "POINT REAL" has INTEGER affinity in SQLite (contains "INT"); its SUM
        # can be INTEGER, so the backing column must not have REAL affinity.
        for declared, stored in (("POINT REAL", "BLOB"), ("REAL", "REAL"), ("DOUBLE", "REAL"), ("BIGINT", "BLOB")):
            with self.subTest(declared=declared):
                schema = f"CREATE TABLE t (id INTEGER PRIMARY KEY, x {declared});"
                conn = sqlite3.connect(":memory:")
                conn.executescript(schema)
                _install(conn, "v", "SELECT SUM(x) AS s FROM t", schema)
                ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name LIKE '__matview_store_v%' AND type='table'").fetchone()[0]
                self.assertIn(f"s {stored}", ddl)
                conn.execute("INSERT INTO t VALUES (1, 2), (2, 3)")
                live = conn.execute("SELECT SUM(x) FROM t").fetchall()
                self.assertTrue(_same_rows(conn.execute("SELECT * FROM v").fetchall(), live), live)


class TestUpgradeFromPreviousGenerator(ExactAssertions):
    """Installations created by the previous generator (fixture captured from
    origin/p2/tier2-window-partition-scoping 0542ca6 with SQLite 3.46.1) must be
    rebuilt -- never kept with drifting triggers or repopulated into the old
    backing table."""

    FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "sqlite_install_generator_v1.json")
    VIEWS = {
        "v_single": "SELECT g, SUM(x) AS s, AVG(x) AS a, TOTAL(x) AS tt FROM t GROUP BY g",
        "v_join": "SELECT p.g AS g, SUM(o.x) AS s FROM o JOIN p ON o.pid = p.pid GROUP BY p.g",
    }

    def _old_install(self, opted_in: bool = True) -> Tuple[sqlite3.Connection, dict]:
        """`opted_in`: the catalog records FLOAT_REASSOCIATION_ALLOWED for each view (the views SUM REAL
        columns of non-STRICT tables, refused without it), as an install made with the opt-in would."""
        import json

        from matview.manager import _definition_digest, _stored_select_sql

        with open(self.FIXTURE, encoding="utf-8") as fh:
            fx = json.load(fh)
        conn = sqlite3.connect(":memory:")
        conn.executescript(fx["schema"])
        for ddl in fx["ddl"]:
            conn.execute(ddl)
        # The fixture's catalog predates later catalog columns; the manager reads the current layout only.
        cols = {r[1] for r in conn.execute("PRAGMA table_info(__matview_catalog)")}
        for col in ("backfill_owner", "accepted_limitations_json", "partitions_json", "session_pins_json"):
            if col not in cols:
                conn.execute(f"ALTER TABLE __matview_catalog ADD COLUMN {col} TEXT DEFAULT NULL")
        conn.executemany(
            f"INSERT INTO __matview_catalog ({', '.join(fx['catalog_cols'])}) VALUES ({', '.join('?' for _ in fx['catalog_cols'])})",
            [tuple(r) for r in fx["catalog"]],
        )
        if opted_in:
            for name, view_sql in conn.execute("SELECT view_name, view_sql FROM __matview_catalog").fetchall():
                accepted = {"definition": _definition_digest(_stored_select_sql(view_sql)), "codes": list(OPT_IN)}
                conn.execute(
                    "UPDATE __matview_catalog SET accepted_limitations_json = ? WHERE view_name = ?",
                    (json.dumps(accepted), name),
                )
        conn.commit()
        return conn, fx

    def _drift(self, conn: sqlite3.Connection) -> None:
        conn.execute("INSERT INTO t VALUES (1, 'a', 10000000000000000), (2, 'a', 1.5)")
        conn.execute("DELETE FROM t WHERE id = 1")
        conn.execute("INSERT INTO p VALUES (1, 'x')")
        conn.execute("INSERT INTO o VALUES (1, 1, 1e16), (2, 1, 1.5)")
        conn.execute("DELETE FROM o WHERE id = 1")
        conn.commit()

    def test_old_install_drifts_then_repair_rebuilds(self) -> None:
        from matview.manager import MaterializedViewManager
        from matview import Dialect

        conn, _ = self._old_install()
        self._drift(conn)
        # The old triggers really drift (sanity check of the fixture).
        self.assertEqual(conn.execute("SELECT s FROM v_single").fetchone()[0], 2)
        mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=OPT_IN)
        self.assertEqual(mgr.repair_view(), {"v_single": "rebuilt", "v_join": "rebuilt"})
        for name, view in self.VIEWS.items():
            self.assertViewExact(conn, name, view, f"{name} after repair")
        conn.execute("INSERT INTO t VALUES (3, 'a', 0.1)")
        conn.execute("DELETE FROM t WHERE id = 3")
        conn.execute("INSERT INTO o VALUES (3, 1, 0.1)")
        conn.execute("DELETE FROM o WHERE id = 3")
        for name, view in self.VIEWS.items():
            self.assertViewExact(conn, name, view, f"{name} maintained after repair")

    def test_reregistering_an_old_install_rebuilds_it(self) -> None:
        from matview.manager import MaterializedViewManager
        from matview import Dialect

        conn, _ = self._old_install()
        mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=OPT_IN)
        for name, view in self.VIEWS.items():
            mgr.register_view(f"CREATE VIEW {name} AS {view};")
        cols = [r[1] for r in conn.execute("PRAGMA table_info(__matview_store_v_single)")]
        self.assertIn("__mv_fold_dirty", cols)
        self._drift(conn)
        for name, view in self.VIEWS.items():
            self.assertViewExact(conn, name, view, f"{name} after re-registration")

    def test_old_install_reported_drifted_and_sync_views_rebuilds_it(self) -> None:
        from matview.manager import MaterializedViewManager
        from matview import Dialect

        # Without a stored opt-in the definitions no longer compile (refused by default), whatever the
        # manager's own accept_limitations: reported invalid, not silently relaxed.
        conn, _ = self._old_install(opted_in=False)
        mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=OPT_IN)
        self.assertEqual(mgr.check_schema_drift(), {"v_single": "invalid", "v_join": "invalid"})
        conn.close()
        conn, _ = self._old_install()
        self._drift(conn)
        mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=OPT_IN)
        self.assertEqual(mgr.check_schema_drift(), {"v_single": "drifted", "v_join": "drifted"})
        result = mgr.sync_views([f"CREATE VIEW {name} AS {view};" for name, view in self.VIEWS.items()])
        self.assertEqual(result, {"v_single": "updated", "v_join": "updated"})
        self.assertEqual(mgr.check_schema_drift(), {"v_single": "ok", "v_join": "ok"})
        for name, view in self.VIEWS.items():
            self.assertViewExact(conn, name, view, f"{name} after sync_views")
        conn.execute("INSERT INTO t VALUES (3, 'a', 0.1)")
        conn.execute("DELETE FROM t WHERE id = 3")
        conn.execute("INSERT INTO o VALUES (3, 1, 0.1)")
        conn.execute("DELETE FROM o WHERE id = 3")
        for name, view in self.VIEWS.items():
            self.assertViewExact(conn, name, view, f"{name} maintained after sync_views")

    def _install_with_patched_plan(self, patch_plan: Any = None, generator_version: Optional[str] = None) -> Tuple[sqlite3.Connection, Any]:
        from unittest import mock

        import matview.manager as manager_mod
        from matview import Dialect
        from matview.manager import MaterializedViewManager

        conn = sqlite3.connect(":memory:")
        conn.executescript(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, x REAL);"
            "CREATE TABLE p (pid INTEGER PRIMARY KEY, g TEXT);"
            "CREATE TABLE o (id INTEGER PRIMARY KEY, pid INTEGER, x REAL);"
        )
        real_generate = manager_mod.generate_materialized_view

        def generate(*args: Any, **kwargs: Any) -> Any:
            plan = real_generate(*args, **kwargs)
            return patch_plan(plan) if patch_plan else plan

        mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=OPT_IN)
        with mock.patch.object(manager_mod, "generate_materialized_view", generate), mock.patch.object(
            manager_mod, "MATVIEW_GENERATOR_VERSION", generator_version or manager_mod.MATVIEW_GENERATOR_VERSION
        ):
            for name, view in self.VIEWS.items():
                mgr.register_view(f"CREATE VIEW {name} AS {view};")
            self.assertEqual(mgr.check_schema_drift(), {"v_single": "ok", "v_join": "ok"})
        return conn, mgr

    def _assert_drifted_then_synced(self, conn: sqlite3.Connection, mgr: Any) -> None:
        self.assertEqual(mgr.check_schema_drift(), {"v_single": "drifted", "v_join": "drifted"})
        result = mgr.sync_views([f"CREATE VIEW {name} AS {view};" for name, view in self.VIEWS.items()])
        self.assertEqual(result, {"v_single": "updated", "v_join": "updated"})
        self.assertEqual(mgr.check_schema_drift(), {"v_single": "ok", "v_join": "ok"})
        self._drift(conn)
        for name, view in self.VIEWS.items():
            self.assertViewExact(conn, name, view, f"{name} after sync_views")

    def test_generator_version_change_alone_rebuilds(self) -> None:
        """A trigger-only generator change is signalled by bumping
        MATVIEW_GENERATOR_VERSION: an installation made under another version,
        with identical view SQL and backing DDL, must be reported drifted and
        rebuilt."""
        conn, mgr = self._install_with_patched_plan(generator_version="previous-generator")
        self._assert_drifted_then_synced(conn, mgr)

    def test_backing_ddl_change_alone_rebuilds(self) -> None:
        """An installation whose backing-table DDL differs from what the current
        generator emits (same view SQL, same generator version) must be
        reported drifted and rebuilt."""
        import dataclasses

        def older_backing(plan: Any) -> Any:
            return dataclasses.replace(plan, backing_table_ddl=plan.backing_table_ddl.rstrip().rstrip(";") + " ;")

        conn, mgr = self._install_with_patched_plan(patch_plan=older_backing)
        self._assert_drifted_then_synced(conn, mgr)


class TestPerformanceSurface(unittest.TestCase):
    def test_group_key_index_recommended_and_cost_documented(self) -> None:
        from matview import generate_materialized_view, introspect_sqlite_schemas

        conn = sqlite3.connect(":memory:")
        conn.executescript("CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT NOT NULL, x REAL);")
        plan = generate_materialized_view(
            introspect_sqlite_schemas(conn), "CREATE VIEW v AS SELECT g, SUM(x) AS s FROM t GROUP BY g;", dialect="sqlite",
            accept_limitations=OPT_IN,
        )
        self.assertIn("CREATE INDEX __matview_base_idx_t__g ON t (g);", plan.recommended_base_indexes)
        notes = plan.diagnostics.details["performance_notes"]
        self.assertTrue(any(n.startswith("sqlite_sum_total_avg_native_recompute_on_real") for n in notes), notes)

    def test_distinct_sum_writes_cost_does_not_grow_with_the_table(self) -> None:
        # Per-write cost of SUM(DISTINCT x) (VM steps, rows written) must not
        # depend on the table size: the fold adds a value when it becomes
        # distinct in its group and subtracts it when its last row leaves, and
        # the scan-order replay (which reads the whole group) runs only when
        # the saturated bounds or the approximate-value counter say the fold
        # may differ from the native aggregate. An UPDATE that changes no
        # column the view reads (the rowid, here) rewrites no backing row.
        schema = "CREATE TABLE b (id INTEGER PRIMARY KEY, k INTEGER, x INTEGER) STRICT; CREATE INDEX b_k ON b(k);"
        writes = (
            "UPDATE b SET x = x + 1 WHERE id = 1",
            "UPDATE b SET id = id + 1000000 WHERE id = 21",
            "INSERT INTO b VALUES (2000000, 3, 77)",
            "DELETE FROM b WHERE id = 2000000",
            # Six more repeats of 2**61: summed over the rows they would pass int64 again.
            *(f"INSERT INTO b VALUES ({3_100_000 + j}, 3, {2**61})" for j in range(6)),
        )

        def measure(n: int, view: str) -> List[Tuple[int, int]]:
            conn = sqlite3.connect(":memory:")
            conn.executescript(schema)
            conn.executemany("INSERT INTO b VALUES (?, ?, ?)", [(i, i % 10, i) for i in range(1, n + 1)])
            # Repeats of one large value: their rows alone sum past int64, their one
            # distinct value does not. Registration bounds the group by its rows
            # (saturated here); the first write recomputes the bounds from the
            # distinct values, and later repeats add nothing.
            conn.executemany("INSERT INTO b VALUES (?, 3, ?)", [(3_000_000 + j, 2**61) for j in range(8)])
            conn.commit()
            install_materialized_view_sqlite(conn, f"CREATE VIEW v AS {view};", schema_sql=schema)
            conn.execute("INSERT INTO b VALUES (2500000, 3, 5)")
            conn.commit()
            out = []
            for stmt in writes:
                steps = [0]

                def tick() -> int:
                    steps[0] += 1
                    return 0

                changes = conn.total_changes
                conn.set_progress_handler(tick, 1)
                conn.execute(stmt)
                conn.set_progress_handler(None, 0)
                conn.commit()
                out.append((steps[0], conn.total_changes - changes))
            self.assertEqual(
                sorted(conn.execute("SELECT * FROM v").fetchall()), sorted(conn.execute(view).fetchall()), view
            )
            conn.close()
            return out

        for view in ("SELECT k, SUM(DISTINCT x) AS s FROM b GROUP BY k", "SELECT SUM(DISTINCT x) AS s FROM b"):
            small, large = measure(1_000, view), measure(10_000, view)
            for stmt, (steps_small, changes_small), (steps_large, changes_large) in zip(writes, small, large):
                with self.subTest(view=view, stmt=stmt):
                    # Measured: 180-1300 steps at either size (a replay costs 140k at 1000 rows).
                    self.assertLess(steps_large, 3_000)
                    self.assertLessEqual(steps_large, steps_small * 1.2 + 50)
                    self.assertEqual(changes_small, changes_large)
            # The rowid update changes the base row only (no backing row, no side-table row).
            self.assertEqual(large[1][1], 1, view)

    def test_integer_writes_issue_no_base_table_scan(self) -> None:
        # Measured bound (SQLite 3.46.1, 100k rows, 2000 inserts): integer-only
        # groups ~0.005 s total (O(1) fold); REAL groups of 10k rows ~4.9 s with
        # a group-key index; 100-row REAL groups ~0.08 s with an index and
        # ~7 s without one. Here: integer writes must not read the base table.
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x BIGINT);"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema)
        conn.executemany("INSERT INTO t (g, x) VALUES (?, ?)", [(i % 10, i) for i in range(5000)])
        _install(conn, "v", "SELECT g, SUM(x) AS s, AVG(x) AS a, TOTAL(x) AS tt FROM t GROUP BY g", schema)
        steps_before = conn.execute("SELECT 1").fetchall()  # warm statement cache
        del steps_before
        vm_steps = []
        conn.set_progress_handler(lambda: vm_steps.append(1) and 0, 1000)
        for i in range(200):
            conn.execute("INSERT INTO t (g, x) VALUES (?, ?)", (i % 10, i))
        conn.set_progress_handler(None, 0)
        # A single base-table scan of 5000 rows costs far more than 1000 VM
        # steps; 200 O(1) folds stay well below one scan per write.
        self.assertLess(len(vm_steps), 200, len(vm_steps))


class TestSqliteStorageClassAndGroupKeyExactness(ExactAssertions):
    """Regression coverage for SQLite storage-class preservation, raw affinity
    parsing, canonical numeric group keys (1 vs 1.0, 0 vs -0.0, +/-2^63),
    and surviving group-key representative refresh on DELETE/UPDATE."""

    def test_parse_table_schema_preserves_sqlite_affinity(self) -> None:
        from matview import Dialect, parse_table_schema
        from matview.dialects.base import _sqlite_type_affinity

        ddl = """
        CREATE TABLE raw_types (
            id INTEGER PRIMARY KEY,
            b BLOB,
            s STRING,
            pr POINT REAL NOT NULL,
            fp FLOATING POINT,
            ubi UNSIGNED BIG INT,
            any_col ANY,
            "primary" BLOB,
            dec DECIMAL(12, 4),
            vc VARCHAR(32)
        );
        """
        schemas = parse_table_schema(ddl, dialect=Dialect.SQLITE)
        cols = schemas["raw_types"].columns
        self.assertEqual(_sqlite_type_affinity(cols["b"].data_type), "BLOB")
        self.assertEqual(_sqlite_type_affinity(cols["s"].data_type), "NUMERIC")
        self.assertEqual(_sqlite_type_affinity(cols["pr"].data_type), "INTEGER")
        self.assertTrue(cols["pr"].not_null)
        self.assertEqual(_sqlite_type_affinity(cols["fp"].data_type), "INTEGER")
        self.assertEqual(_sqlite_type_affinity(cols["ubi"].data_type), "INTEGER")
        self.assertEqual(_sqlite_type_affinity(cols["any_col"].data_type), "BLOB")
        self.assertEqual(_sqlite_type_affinity(cols["primary"].data_type), "BLOB")
        self.assertEqual(_sqlite_type_affinity(cols["dec"].data_type), "NUMERIC")
        self.assertEqual(_sqlite_type_affinity(cols["vc"].data_type), "TEXT")

    def test_minmax_group_key_and_distinct_preserve_storage_classes(self) -> None:
        cases = (
            (
                "max_min_blob_real_4000",
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, x BLOB);",
                "SELECT g, MAX(x) AS mx, MIN(x) AS mn FROM t GROUP BY g",
                [(1, "a", 4000.0)],
                [
                    ("INSERT INTO t VALUES (2, 'a', 3000.0)", ()),
                    ("DELETE FROM t WHERE id = 2", ()),
                    ("UPDATE t SET x = 5000.0 WHERE id = 1", ()),
                    ("UPDATE t SET x = 5000 WHERE id = 1", ()),
                ],
            ),
            (
                "min_case_real_not_coerced_to_text",
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, y REAL, z TEXT);",
                "SELECT g, MIN(CASE WHEN y < 0 THEN y ELSE z END) AS mn FROM t GROUP BY g",
                [(1, "a", -995.788, "hi")],
                [
                    ("INSERT INTO t VALUES (2, 'a', 5.0, 'zz')", ()),
                    ("UPDATE t SET y = -1000.0 WHERE id = 1", ()),
                    ("DELETE FROM t WHERE id = 1", ()),
                ],
            ),
            (
                "max_min_decimal_sum_real",
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, x DECIMAL(10, 2), y DECIMAL(10, 2));",
                "SELECT g, MAX(x + y) AS mx, MIN(x + y) AS mn FROM t GROUP BY g",
                [(1, "a", 1.5, 2.5)],
                [
                    ("INSERT INTO t VALUES (2, 'a', 0.5, 0.5)", ()),
                    ("DELETE FROM t WHERE id = 2", ()),
                ],
            ),
            (
                "group_by_string_column_numeric_affinity",
                "CREATE TABLE t (id INTEGER PRIMARY KEY, s STRING, x INTEGER);",
                "SELECT s, COUNT(*) AS c, SUM(x) AS sx FROM t GROUP BY s",
                [(1, 1.5, 10)],
                [
                    ("INSERT INTO t VALUES (2, 1.5, 20)", ()),
                    ("INSERT INTO t VALUES (3, 'abc', 5)", ()),
                    ("UPDATE t SET s = 2.5 WHERE id = 2", ()),
                    ("DELETE FROM t WHERE id = 1", ()),
                ],
            ),
            (
                "count_and_sum_distinct_blob_text_neg_zero_vs_int_zero",
                "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, y BLOB);",
                "SELECT g, COUNT(DISTINCT y) AS dc, SUM(DISTINCT y) AS ds FROM t GROUP BY g",
                [(1, "a", "-0"), (2, "a", 0)],
                [
                    ("INSERT INTO t VALUES (3, 'a', 0.0)", ()),
                    ("DELETE FROM t WHERE id = 1", ()),
                    ("DELETE FROM t WHERE id = 2", ()),
                    ("INSERT INTO t VALUES (4, 'a', '-0')", ()),
                ],
            ),
        )
        for name, schema, view, seed_rows, steps in cases:
            with self.subTest(case=name):
                conn = sqlite3.connect(":memory:")
                conn.executescript(schema)
                if seed_rows:
                    placeholders = ", ".join("?" for _ in seed_rows[0])
                    conn.executemany(f"INSERT INTO t VALUES ({placeholders})", seed_rows)
                _install(conn, "v", view, schema)
                self.assertViewExact(conn, "v", view, f"{name} initial")
                for idx, (sql, params) in enumerate(steps):
                    conn.execute(sql, params)
                    self.assertViewExact(conn, "v", view, f"{name} step {idx}: {sql}")
                conn.close()

    def test_numeric_group_key_equivalence_and_boundaries(self) -> None:
        # 1 == 1.0, 0 == 0.0 == -0.0, 2^53 == 2^53.0, -2^63 == -2^63.0 form one
        # group each; 2^53+1, 2^63-1 vs 2^63.0, '1', b'1', '-0', and NULL stay
        # distinct groups.
        for col_decl in ("BLOB", "BLOB NOT NULL"):
            with self.subTest(col_decl=col_decl):
                schema = f"CREATE TABLE t (id INTEGER PRIMARY KEY, g {col_decl}, x INTEGER);"
                view = "SELECT g, COUNT(*) AS c, SUM(x) AS sx FROM t GROUP BY g"
                conn = sqlite3.connect(":memory:")
                conn.executescript(schema)
                _install(conn, "v", view, schema)

                # Equivalent pairs collapse into one group, and deleting one
                # refreshes the stored representative to the surviving class.
                steps: List[Tuple[str, Tuple[Any, ...]]] = [
                    ("INSERT INTO t VALUES (1, ?, 10)", (1,)),
                    ("INSERT INTO t VALUES (2, ?, 20)", (1.0,)),
                    ("DELETE FROM t WHERE id = 1", ()),
                    ("UPDATE t SET g = ? WHERE id = 2", (1,)),
                    ("UPDATE t SET g = ? WHERE id = 2", (1.0,)),
                    ("INSERT INTO t VALUES (3, ?, 3)", (0,)),
                    ("INSERT INTO t VALUES (4, ?, 4)", (-0.0,)),
                    ("DELETE FROM t WHERE id = 3", ()),
                    ("INSERT INTO t VALUES (5, ?, 5)", (2**53,)),
                    ("INSERT INTO t VALUES (6, ?, 6)", (float(2**53),)),
                    ("INSERT INTO t VALUES (7, ?, 7)", (2**53 + 1,)),
                    ("DELETE FROM t WHERE id = 5", ()),
                    ("INSERT INTO t VALUES (8, ?, 8)", (-(2**63),)),
                    ("INSERT INTO t VALUES (9, ?, 9)", (float(-(2**63)),)),
                    ("DELETE FROM t WHERE id = 8", ()),
                    ("INSERT INTO t VALUES (10, ?, 10)", (2**63 - 1,)),
                    ("INSERT INTO t VALUES (11, ?, 11)", (float(2**63),)),
                    ("INSERT INTO t VALUES (12, ?, 12)", ("1",)),
                    ("INSERT INTO t VALUES (13, ?, 13)", (b"1",)),
                    ("INSERT INTO t VALUES (14, ?, 14)", ("-0",)),
                ]
                if "NOT NULL" not in col_decl:
                    steps.append(("INSERT INTO t VALUES (15, ?, 15)", (None,)))
                for idx, (sql, params) in enumerate(steps):
                    conn.execute(sql, params)
                    self.assertViewExact(conn, "v", view, f"{col_decl} step {idx}: {sql} {params}")
                conn.close()

    def test_distinct_setops_join_union_all_and_computed_projections(self) -> None:
        # SELECT DISTINCT over BLOB 1 and 1.0
        schema_d = "CREATE TABLE t (id INTEGER PRIMARY KEY, g BLOB);"
        view_d = "SELECT DISTINCT g FROM t"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema_d)
        _install(conn, "v", view_d, schema_d)
        conn.execute("INSERT INTO t VALUES (1, 1)")
        self.assertViewExact(conn, "v", view_d, "distinct ins 1")
        conn.execute("INSERT INTO t VALUES (2, 1.0)")
        self.assertEqual(len(conn.execute("SELECT * FROM v").fetchall()), 1)
        conn.execute("DELETE FROM t WHERE id = 1")
        self.assertViewExact(conn, "v", view_d, "distinct after del 1 -> 1.0")
        conn.close()

        # UNION mixed INT and BLOB + 1 vs 1.0
        schema_u = (
            "CREATE TABLE t1 (id INTEGER PRIMARY KEY, g INTEGER);\n"
            "CREATE TABLE t2 (id INTEGER PRIMARY KEY, g BLOB);"
        )
        view_u = "SELECT +g FROM t1 UNION SELECT +g FROM t2"  # +: the arms agree on the (no) affinity
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema_u)
        _install(conn, "v", view_u, schema_u)
        conn.execute("INSERT INTO t1 VALUES (1, 10), (2, 1)")
        conn.execute("INSERT INTO t2 VALUES (1, 4000.0), (2, 1.0)")
        self.assertEqual(len(conn.execute("SELECT * FROM v").fetchall()), 3)
        conn.execute("DELETE FROM t1 WHERE id = 2")
        self.assertViewExact(conn, "v", view_u, "union after del t1(1) -> 1.0 and 4000.0")
        conn.close()

        # EXCEPT: branch 1 inserts 1.0 first, branch 0 inserts 1, then branch 1 deletes 1.0
        schema_e = (
            "CREATE TABLE t1 (id INTEGER PRIMARY KEY, g BLOB);\n"
            "CREATE TABLE t2 (id INTEGER PRIMARY KEY, g BLOB);"
        )
        view_e = "SELECT g FROM t1 EXCEPT SELECT g FROM t2"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema_e)
        _install(conn, "v", view_e, schema_e)
        conn.execute("INSERT INTO t2 VALUES (1, 1.0)")
        conn.execute("INSERT INTO t1 VALUES (1, 1)")
        self.assertViewExact(conn, "v", view_e, "except hidden while matched")
        conn.execute("DELETE FROM t2 WHERE id = 1")
        self.assertViewExact(conn, "v", view_e, "except revealed with branch 0 storage class")
        conn.close()

        # INNER JOIN grouped MIN/MAX over BLOB and 1.0 -> 1 deletion
        schema_j = (
            "CREATE TABLE p (id INTEGER PRIMARY KEY, g BLOB);\n"
            "CREATE TABLE c (id INTEGER PRIMARY KEY, pid INTEGER, x BLOB);"
        )
        view_j = "SELECT p.g AS g, MAX(c.x) AS mx, MIN(c.x) AS mn FROM c JOIN p ON c.pid = p.id GROUP BY p.g"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema_j)
        _install(conn, "v", view_j, schema_j)
        conn.execute("INSERT INTO p VALUES (1, 1.0), (2, 1)")
        conn.execute("INSERT INTO c VALUES (1, 1, 4000.0), (2, 2, 3000.0)")
        self.assertEqual(len(conn.execute("SELECT * FROM v").fetchall()), 1)
        conn.execute("DELETE FROM c WHERE id = 1")
        self.assertViewExact(conn, "v", view_j, "join after del 1.0 -> int 1")
        conn.close()

        # UNION ALL grouped MAX over BLOB and 1 -> 1.0 deletion
        schema_ua = (
            "CREATE TABLE t1 (id INTEGER PRIMARY KEY, g BLOB, x BLOB);\n"
            "CREATE TABLE t2 (id INTEGER PRIMARY KEY, g BLOB, x BLOB);"
        )
        view_ua = (
            "SELECT g, MAX(x) AS mx, COUNT(*) AS cnt "
            "FROM (SELECT g, x FROM t1 UNION ALL SELECT g, x FROM t2) AS u GROUP BY g"
        )
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema_ua)
        _install(conn, "v", view_ua, schema_ua)
        conn.execute("INSERT INTO t1 VALUES (1, 1, 4000.0)")
        conn.execute("INSERT INTO t2 VALUES (1, 1.0, 3000.0)")
        self.assertEqual(len(conn.execute("SELECT * FROM v").fetchall()), 1)
        conn.execute("DELETE FROM t1 WHERE id = 1")
        self.assertViewExact(conn, "v", view_ua, "union_all_agg after del 1 -> 1.0")
        conn.close()

        # Computed projection over DECIMAL and mixed CASE must not coerce storage class
        schema_p = (
            "CREATE TABLE t (id INTEGER PRIMARY KEY, flag INT NOT NULL, "
            "x DECIMAL(10, 2), y DECIMAL(10, 2), qty INT, rate REAL);"
        )
        view_p = (
            "SELECT id, x + y AS s, "
            "CASE WHEN flag = 1 THEN qty ELSE rate END AS chosen FROM t"
        )
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema_p)
        _install(conn, "v", view_p, schema_p)
        conn.execute("INSERT INTO t VALUES (1, 1, 1.5, 2.5, 5, 1.25)")
        conn.execute("INSERT INTO t VALUES (2, 0, 2.0, 3.0, 5, 1.25)")
        self.assertViewExact(conn, "v", view_p, "computed projection exact storage classes")
        conn.close()

    def test_failed_initial_population_rolls_back_cleanly(self) -> None:
        # SUM overflow no longer fails initial population (the reader raises on
        # read, see TestIntegerOverflow); an application function that raises
        # during population still must leave nothing behind.
        from matview import MaterializedViewManager

        def boom(v: Any) -> Any:
            if v == 2:
                raise ValueError("boom")
            return v

        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, x BIGINT);"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema)
        conn.create_function("boom", 1, boom, deterministic=True)
        conn.execute("INSERT INTO t VALUES (1, 1), (2, 2)")
        conn.commit()
        view = "CREATE VIEW v_ovf AS SELECT g, SUM(x) AS s FROM (SELECT boom(x) AS g, x FROM t) GROUP BY g;"
        # SUM over a non-STRICT column can see REAL values: refused by default
        # (before any population); the population failure is tested under the opt-in.
        from matview.diagnostics import DiagnosedRefusal

        with self.assertRaises(DiagnosedRefusal):
            MaterializedViewManager(conn).register_view(view)
        mgr = MaterializedViewManager(conn, accept_limitations=OPT_IN)
        with self.assertRaisesRegex(sqlite3.OperationalError, "user-defined function raised exception"):
            mgr.register_view(view)
        objs = conn.execute(
            "SELECT type, name FROM sqlite_master "
            "WHERE name LIKE '%v_ovf%' OR name LIKE '__matview_trg_%' OR name LIKE '__matview_store_%'"
        ).fetchall()
        self.assertEqual(objs, [], f"failed registration left objects behind: {objs}")
        self.assertEqual(mgr.get_catalog(), {})
        # Subsequent writes to base table must still succeed without stray triggers.
        conn.execute("INSERT INTO t VALUES (3, 1)")
        conn.close()

    def test_adversarial_sqlite_edge_cases(self) -> None:
        # 1. Multiline UNION ALL aggregate with inner WHERE deleting a filtered-out row
        schema_ml = (
            "CREATE TABLE t1 (id INTEGER PRIMARY KEY, g BLOB, x INT);\n"
            "CREATE TABLE t2 (id INTEGER PRIMARY KEY, g BLOB, x INT);"
        )
        view_ml = (
            "SELECT g, COUNT(*) AS cnt FROM (\n"
            "    SELECT g, x FROM t1\n"
            "    WHERE x > 0\n"
            "    UNION ALL\n"
            "    SELECT g, x FROM t2\n"
            "    WHERE x > 0\n"
            ") AS u GROUP BY g"
        )
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema_ml)
        _install(conn, "v", view_ml, schema_ml)
        conn.execute("INSERT INTO t1 VALUES (1, 1.0, 10), (2, 1.0, -5)")
        self.assertViewExact(conn, "v", view_ml, "multiline union_all insert")
        conn.execute("DELETE FROM t1 WHERE id = 2")
        self.assertViewExact(conn, "v", view_ml, "multiline union_all delete filtered-out row")
        conn.close()

        # 2. UNION ALL aggregate over multiple branches of the same table with NOT NULL group key
        schema_sb = "CREATE TABLE t1 (id INTEGER PRIMARY KEY, x BLOB NOT NULL, y BLOB NOT NULL);"
        view_sb = (
            "SELECT g, COUNT(*) AS cnt "
            "FROM (SELECT x AS g FROM t1 UNION ALL SELECT y AS g FROM t1) AS u GROUP BY g"
        )
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema_sb)
        _install(conn, "v", view_sb, schema_sb)
        conn.execute("INSERT INTO t1 VALUES (1, 1, 1.0)")
        self.assertEqual(len(conn.execute("SELECT * FROM v").fetchall()), 1)
        conn.execute("DELETE FROM t1 WHERE id = 1")
        self.assertViewExact(conn, "v", view_sb, "same-table multi-branch delete last row")
        conn.close()

        # 3. -0.0 <-> 0.0 UPDATE triggers must fire across projection, MIN/MAX, DISTINCT, GROUP BY, UNION
        for label, view_z in (
            ("projection", "SELECT id, x FROM t"),
            ("minmax", "SELECT MIN(x) AS mn, MAX(x) AS mx FROM t"),
            ("distinct", "SELECT DISTINCT x FROM t"),
            ("group_by", "SELECT x, COUNT(*) AS c FROM t GROUP BY x"),
        ):
            with self.subTest(signed_zero_view=label):
                schema_z = "CREATE TABLE t (id INTEGER PRIMARY KEY, x BLOB);"
                conn = sqlite3.connect(":memory:")
                conn.executescript(schema_z)
                _install(conn, "v", view_z, schema_z)
                conn.execute("INSERT INTO t VALUES (1, -0.0)")
                self.assertViewExact(conn, "v", view_z, f"{label} after insert -0.0")
                conn.execute("UPDATE t SET x = 0.0 WHERE id = 1")
                self.assertViewExact(conn, "v", view_z, f"{label} after update -0.0 -> +0.0")
                conn.execute("UPDATE t SET x = -0.0 WHERE id = 1")
                self.assertViewExact(conn, "v", view_z, f"{label} after update +0.0 -> -0.0")
                conn.close()

        # 4. INTERSECT insert order & EXCEPT cnt0: 1 -> 0 -> 1 & UNION aliased branches
        schema_set = (
            "CREATE TABLE t1 (id INTEGER PRIMARY KEY, g BLOB);\n"
            "CREATE TABLE t2 (id INTEGER PRIMARY KEY, g BLOB);"
        )
        view_int = "SELECT g FROM t1 INTERSECT SELECT g FROM t2"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema_set)
        _install(conn, "v", view_int, schema_set)
        conn.execute("INSERT INTO t2 VALUES (1, 1.0)")
        conn.execute("INSERT INTO t1 VALUES (1, 1)")
        self.assertViewExact(conn, "v", view_int, "intersect t2(1.0) before t1(1)")
        conn.execute("UPDATE t1 SET g = 1.0 WHERE id = 1")
        self.assertViewExact(conn, "v", view_int, "intersect t1 updated 1 -> 1.0")
        conn.close()

        view_exc = "SELECT g FROM t1 EXCEPT SELECT g FROM t2"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema_set)
        _install(conn, "v", view_exc, schema_set)
        conn.execute("INSERT INTO t1 VALUES (1, 1)")
        conn.execute("INSERT INTO t2 VALUES (1, 1.0)")
        conn.execute("DELETE FROM t1 WHERE id = 1")
        conn.execute("INSERT INTO t1 VALUES (2, 1.0)")
        conn.execute("DELETE FROM t2 WHERE id = 1")
        self.assertViewExact(conn, "v", view_exc, "except cnt0 1->0->1 reveals 1.0")
        conn.close()

        view_ualias = "SELECT a.g AS g FROM t1 AS a UNION SELECT b.g AS g FROM t2 AS b"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema_set)
        _install(conn, "v", view_ualias, schema_set)
        conn.execute("INSERT INTO t1 VALUES (1, 1)")
        conn.execute("INSERT INTO t2 VALUES (1, 1.0)")
        conn.execute("DELETE FROM t1 WHERE id = 1")
        self.assertViewExact(conn, "v", view_ualias, "union aliased branches delete 1 -> 1.0")
        conn.close()

        # 5. Compound expression starting/ending with quotes in UNION must still canonicalize
        view_qexpr = "SELECT '1' + '0.0' AS g FROM t1 UNION SELECT +g FROM t2"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema_set)
        _install(conn, "v", view_qexpr, schema_set)
        conn.execute("INSERT INTO t1 VALUES (1, 99)")
        conn.execute("INSERT INTO t2 VALUES (1, 1)")
        self.assertEqual(len(conn.execute("SELECT * FROM v").fetchall()), 1)
        conn.close()

        # 6. Tier 2 compound aggregates and Tier 3 set-op / CTE storage-class preservation
        schema_t2 = "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, x BLOB);"
        view_t2 = (
            "SELECT g, COUNT(*) + 1 AS cp1, COALESCE(MAX(x), 0) AS mx "
            "FROM t GROUP BY g ORDER BY g"
        )
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema_t2)
        _install(conn, "v", view_t2, schema_t2)
        conn.execute("INSERT INTO t VALUES (1, 'a', 4000.0)")
        self.assertViewExact(conn, "v", view_t2, "tier3 compound aggregate exact types")
        conn.close()

        schema_t3 = (
            "CREATE TABLE t1 (id INTEGER PRIMARY KEY, g INTEGER);\n"
            "CREATE TABLE t2 (id INTEGER PRIMARY KEY, g BLOB);"
        )
        view_t3 = "SELECT +g AS g FROM t1 UNION SELECT +g FROM t2 ORDER BY g"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema_t3)
        _install(conn, "v", view_t3, schema_t3)
        conn.execute("INSERT INTO t1 VALUES (1, 10)")
        conn.execute("INSERT INTO t2 VALUES (1, 4000.0)")
        self.assertViewExact(conn, "v", view_t3, "tier3 union order by preserves float 4000.0")
        conn.close()

        schema_cte = "CREATE TABLE t (id INTEGER PRIMARY KEY, x INTEGER);"
        view_cte = (
            "WITH c AS (SELECT id, x + 1.0 AS x FROM t) "
            "SELECT id, x FROM c ORDER BY id"
        )
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema_cte)
        _install(conn, "v", view_cte, schema_cte)
        conn.execute("INSERT INTO t VALUES (1, 1)")
        self.assertViewExact(conn, "v", view_cte, "tier3 cte shadowing base column preserves float")
        conn.close()

        # 7. WHERE membership toggle + incremental_backfill=True with 1 and 1.0
        schema_w = "CREATE TABLE t (id INTEGER PRIMARY KEY, g BLOB, flag INT NOT NULL, x INT);"
        view_w = "SELECT g, COUNT(*) AS c, SUM(x) AS sx FROM t WHERE flag > 0 GROUP BY g"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema_w)
        conn.executemany(
            "INSERT INTO t VALUES (?, ?, ?, ?)",
            [(1, 1, 1, 10), (2, 1.0, 1, 20), (3, 1.0, 0, 30)],
        )
        _install(conn, "v", view_w, schema_w, incremental_backfill=True, batch_size=1)
        self.assertEqual(len(conn.execute("SELECT * FROM v").fetchall()), 1)
        conn.execute("UPDATE t SET flag = 0 WHERE id = 1")
        self.assertViewExact(conn, "v", view_w, "where exit of int 1 refreshes to float 1.0")
        conn.execute("UPDATE t SET flag = 1 WHERE id = 3")
        self.assertViewExact(conn, "v", view_w, "where entry of id=3")
        conn.close()


class TestOpaqueFloatAccumulators(ExactAssertions):
    """TODO.md L1058 (was open): sqlean's stats_var*/stats_stddev* are opaque floating-point accumulators whose
    live result depends on the plan's row order (measured on sqlean 3.55 in
    test_matview_sync.SqleanStatisticsRefusalNativeTests). They get the default refusal and opt-ins of SUM over
    floats, wherever the connection offers them; the percentile aggregates (order-independent) do not.
    Here with application-defined functions on the stdlib driver, so it runs in every SQLite job."""

    class _Mean:
        def __init__(self) -> None:
            self.values: List[float] = []

        def step(self, value: Any) -> None:
            if value is not None:
                self.values.append(value)

        def finalize(self) -> Any:
            return sum(self.values) / len(self.values) if self.values else None

    ACCUMULATORS = ("stats_var", "stats_var_pop", "stats_var_samp", "stats_stddev", "stats_stddev_pop", "stats_stddev_samp")
    SCHEMA = "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT NOT NULL, v REAL);"

    def _conn(self, *, aggregate: bool, names: Sequence[str]) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.executescript(self.SCHEMA)
        for name in names:
            if aggregate:
                conn.create_aggregate(name, 1, self._Mean)
            else:
                conn.create_function(name, 1, lambda x: x, deterministic=True)
        conn.commit()
        return conn

    def test_accumulators_are_refused_by_default_whatever_the_opt_out(self) -> None:
        conn = self._conn(aggregate=True, names=self.ACCUMULATORS)
        for fn in self.ACCUMULATORS:
            for ignore in (False, True):
                with self.subTest(fn=fn, ignore_limitations=ignore):
                    with self.assertRaises(DiagnosedRefusal) as refused:
                        MaterializedViewManager(conn, dialect="sqlite").register_view(
                            f"CREATE VIEW sv AS SELECT g, {fn}(v) AS s FROM t GROUP BY g;", ignore_limitations=ignore)
                    diag = refused.exception.diagnostic
                    self.assertEqual(diag.code, "FLOAT_PLAN_DEPENDENT_REFUSED")
                    self.assertEqual(diag.expressions, (f"{fn}(v)",))
                    self.assertEqual(
                        [r["code"] for r in diag.remedies if r["kind"] == "accept_limitation"],
                        ["FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED", "FLOAT_REASSOCIATION_ALLOWED"],
                    )

    def test_opt_ins_register_and_equal_the_live_view_through_dml(self) -> None:
        for code in ("FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED", "FLOAT_REASSOCIATION_ALLOWED"):
            conn = self._conn(aggregate=True, names=self.ACCUMULATORS)
            mgr = MaterializedViewManager(conn, dialect="sqlite")
            for fn in self.ACCUMULATORS:
                mgr.register_view(f"CREATE VIEW sv_{fn} AS SELECT g, {fn}(v) AS s FROM t GROUP BY g;", accept_limitations=(code,))
            for sql, params in [
                ("INSERT INTO t VALUES (?, ?, ?)", (1, "a", 0.1)), ("INSERT INTO t VALUES (?, ?, ?)", (2, "a", 0.7)),
                ("INSERT INTO t VALUES (?, ?, ?)", (3, "b", 2.5)), ("UPDATE t SET v = 0.3 WHERE id = ?", (1,)),
                ("DELETE FROM t WHERE id = ?", (3,)),
            ]:
                conn.execute(sql, params)
                for fn in self.ACCUMULATORS:
                    self.assertViewExact(conn, f"sv_{fn}", f"SELECT g, {fn}(v) AS s FROM t GROUP BY g", f"{code} {fn} {sql}")

    def test_a_function_of_that_name_that_is_a_scalar_is_not_an_accumulator(self) -> None:
        # With the catalog read, the name must be defined as an aggregate: an application scalar is none.
        conn = self._conn(aggregate=False, names=("stats_var",))
        try:
            MaterializedViewManager(conn, dialect="sqlite").register_view(
                "CREATE VIEW sv AS SELECT id, stats_var(v) AS s FROM t;")
        except DiagnosedRefusal as refused:
            self.fail(f"an application scalar named stats_var was refused as a float accumulator: {refused.diagnostic.code}")

    def test_percentile_style_aggregates_are_not_float_accumulators(self) -> None:
        conn = self._conn(aggregate=True, names=("stats_median", "stats_p99"))
        mgr = MaterializedViewManager(conn, dialect="sqlite")
        for fn in ("stats_median", "stats_p99"):
            try:
                mgr.register_view(f"CREATE VIEW sv_{fn} AS SELECT g, {fn}(v) AS s FROM t GROUP BY g;")
            except DiagnosedRefusal as refused:
                self.fail(f"{fn} was refused as a float accumulator: {refused.diagnostic.code}")


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Aggregates without an algebraic rule, and grouping sets: exact routing.

Contract (AGENTS.md, "Strategy ladder"): an aggregate the algebraic compiler
does not decompose (JSON_AGG, JSONB_AGG, JSON_OBJECT_AGG, percentile_cont /
percentile_disc, mode(), hypothetical-set rank(), ANY_VALUE, regr_* / corr /
covar_*, XMLAGG, range_agg, JSON_ARRAYAGG / JSON_OBJECTAGG, user-defined
aggregates, ...) is maintained by re-running the view's ORIGINAL query:

* group-scoped recompute (GROUP_SCOPED_DELTA) when the view has a plain GROUP
  BY and the aggregate's result is a function of the group's multiset of rows,
  or the aggregate is fed its rows in a total order (an aggregate-level ORDER
  BY covering the primary key of every base table, not DISTINCT);
* full refresh (ATOMIC_QUERY_SYNC) for order-sensitive aggregates without such
  an ORDER BY (array_agg / json_agg / string_agg / GROUP_CONCAT / ANY_VALUE /
  float accumulators such as regr_slope), for opaque user-defined aggregates,
  for ungrouped views, and for GROUP BY ROLLUP / CUBE / GROUPING SETS (and
  MySQL WITH ROLLUP).

Each fallback is announced with the lead phrase ``exact result required:
falling back to strategy <X>``. A result type that cannot be determined on
PostgreSQL/MySQL is refused (with the CAST remedy) instead of being guessed.

Evidence: native differentials (set ``POSTGRES_DSN`` and/or ``MYSQL_DSN``;
SQLite always runs in-process). The oracle is the view's original SELECT on the
same database state, compared as an exact multiset: values by type and
``repr`` (floats bit for bit through ``float.hex``; JSON/JSONB as the server's
text, not decoded), and the per-column result type (PostgreSQL type OIDs,
MySQL/MariaDB protocol type codes). After initial population and after every
step of a seeded random DML sequence: single and multi-row INSERT, UPDATE of the
value, of the group (group move) and to NULL, DELETE of single rows and of whole
groups (empty groups), and rolled-back transactions. All views of one engine
share one fixture and one DML sequence (runtime budget: well under 3 s per
engine job).

Known exclusions (recorded in TODO.md): MySQL reports GROUP_CONCAT as
LONG_BLOB (251) while any TEXT backing column reports BLOB (252) -- the value
and its Python type are compared, the protocol code for GROUP_CONCAT columns is
not; values that compare equal under a nondeterministic collation are not
covered for percentile_disc/mode.
"""

from __future__ import annotations

import os
import random
import re
import sqlite3
import tempfile
import unittest
import uuid
import warnings
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from matview_sync import (
    Dialect,
    EngineLimitationWarning,
    MaintenanceStrategy,
    MaterializedViewManager,
    UnsupportedMaterializedViewError,
    generate_materialized_view,
    parse_table_schema,
)
from matview.diagnostics import EXACT_LEAD, MatviewDiagnosticWarning, Strategy

T2 = MaintenanceStrategy.GROUP_SCOPED_DELTA
T3 = MaintenanceStrategy.ATOMIC_QUERY_SYNC
# Shared strategy vocabulary (matview.diagnostics) for each maintenance strategy.
ANNOUNCED = {T2: Strategy.GROUP_SCOPED_RECOMPUTE, T3: Strategy.FULL_REFRESH}
SEED = int(os.environ.get("MATVIEW_UNRECOGNIZED_AGG_SEED", "20261120"))
DML_STEPS = 8
DML_STEPS = 10


class Case:
    def __init__(
        self,
        name: str,
        select_sql: str,
        expected: MaintenanceStrategy,
        *,
        min_version: Tuple[int, ...] = (),
        engines: Tuple[str, ...] = (),
        skip_type_code: Tuple[str, ...] = (),
        grouped_expr: Optional[str] = None,
        standalone: bool = False,
    ) -> None:
        self.standalone = standalone  # never merged into a wide view
        self.grouped_expr = grouped_expr  # set for "SELECT g, <expr> AS a ... GROUP BY g" cases
        self.name = name
        self.select_sql = select_sql
        self.expected = expected
        self.min_version = min_version
        self.engines = engines  # subset of ("mysql", "mariadb"); empty = all
        self.skip_type_code = skip_type_code


def _grouped(name: str, expr: str, expected: MaintenanceStrategy, **kw: Any) -> Case:
    return Case(name, f"SELECT g, {expr} AS a FROM {{t}} GROUP BY g", expected, grouped_expr=expr, **kw)


PG_CASES: List[Case] = [
    _grouped("json_agg_ordered", "JSON_AGG(v ORDER BY id)", T2),
    _grouped("json_agg_unordered", "JSON_AGG(v)", T3),
    _grouped("jsonb_agg_ordered", "JSONB_AGG(v ORDER BY v DESC, id)", T2),
    _grouped("jsonb_agg_coalesce", "COALESCE(JSONB_AGG(v ORDER BY id), '[]')", T2),
    _grouped("json_agg_case", "CASE WHEN COUNT(*) > 1 THEN JSON_AGG(v ORDER BY id) END", T2),
    _grouped("json_object_agg_ordered", "JSON_OBJECT_AGG(id, v ORDER BY id)", T2),
    _grouped("jsonb_object_agg_dup_keys", "JSONB_OBJECT_AGG(s, v)", T3),
    _grouped("percentile_cont", "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY v)", T2),
    _grouped("percentile_cont_float", "PERCENTILE_CONT(0.3) WITHIN GROUP (ORDER BY x)", T2),
    _grouped("percentile_disc_array", "PERCENTILE_DISC(ARRAY[0.25, 0.75]) WITHIN GROUP (ORDER BY v)", T2),
    _grouped("mode", "MODE() WITHIN GROUP (ORDER BY v)", T2),
    # Polymorphic aggregates drop the argument's type modifier natively.
    _grouped("percentile_disc_numeric", "PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY d)", T2),
    _grouped("array_agg_numeric_ordered", "ARRAY_AGG(d ORDER BY id)", T2),
    _grouped("hypothetical_rank", "RANK(3) WITHIN GROUP (ORDER BY v)", T2),
    _grouped("any_value", "ANY_VALUE(v)", T3, min_version=(16,)),
    _grouped("regr_slope", "REGR_SLOPE(x, v)", T3),
    _grouped("corr_ordered", "CORR(x, v ORDER BY id)", T2),
    _grouped("regr_count", "REGR_COUNT(x, v)", T2),
    _grouped("covar_pop", "COVAR_POP(v, id)", T3),
    _grouped("array_agg_ordered", "ARRAY_AGG(v ORDER BY v, id)", T2),
    _grouped("array_agg_unordered", "ARRAY_AGG(v)", T3),  # no inner ORDER BY: plan-dependent order
    _grouped("string_agg_ordered", "STRING_AGG(s, ',' ORDER BY id)", T2),
    _grouped("string_agg_unordered", "STRING_AGG(s, ',')", T3),
    _grouped("string_agg_partial_order", "STRING_AGG(CAST(v AS TEXT), ',' ORDER BY s)", T3),
    Case("window_string_agg_unordered", "SELECT id, g, STRING_AGG(s, ',') OVER (PARTITION BY g) AS a FROM {t}", T3),
    Case("window_string_agg_total", "SELECT id, g, STRING_AGG(s, ',') OVER (PARTITION BY g ORDER BY s, id) AS a FROM {t}", T2),
    _grouped("xmlagg_ordered", "XMLAGG(XMLELEMENT(NAME e, v) ORDER BY id)", T2),
    _grouped("range_agg", "RANGE_AGG(INT4RANGE(v, v + 2))", T2),
    _grouped("json_arrayagg", "JSON_ARRAYAGG(v ORDER BY id)", T2, min_version=(16,)),
    _grouped("udf_cast", "CAST({udf}(v) AS INTEGER)", T3),
    Case(
        "having_percentile",
        "SELECT g, COUNT(*) AS n FROM {t} GROUP BY g HAVING PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY v) > 3",
        T2,
    ),
    Case("ungrouped_percentile", "SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY v) AS a FROM {t}", T3),
    Case(
        "join_total_order",
        "SELECT t.g, JSONB_AGG(u.w ORDER BY t.id, u.id) AS a FROM {t} t JOIN {u} u ON u.tid = t.id GROUP BY t.g",
        T2,
    ),
    Case(
        "join_partial_order",
        "SELECT t.g, JSONB_AGG(u.w ORDER BY t.id) AS a FROM {t} t JOIN {u} u ON u.tid = t.id GROUP BY t.g",
        T3,
    ),
    Case(
        "rollup",
        "SELECT g, h, SUM(v) AS sv, COUNT(*) AS n, GROUPING(g, h) AS gr FROM {t} GROUP BY ROLLUP(g, h)",
        T3,
    ),
    Case("cube", "SELECT g, h, COUNT(v) AS n FROM {t} GROUP BY CUBE(g, h)", T3),
    Case("grouping_sets", "SELECT g, h, MAX(v) AS m FROM {t} GROUP BY GROUPING SETS ((g), (h), ())", T3),
]

MY_CASES: List[Case] = [
    _grouped("json_arrayagg", "JSON_ARRAYAGG(v)", T3),
    _grouped("json_objectagg", "JSON_OBJECTAGG(id, v)", T3),
    # MySQL's protocol type for ANY_VALUE(int) is plan-dependent (native 8.4:
    # BIGINT alone, INT next to JSON_ARRAYAGG or ungrouped), so it is
    # compared in its own view, where the live view's type is BIGINT.
    _grouped("any_value", "ANY_VALUE(v)", T3, engines=("mysql",), standalone=True),
    _grouped("group_concat_ordered", "GROUP_CONCAT(v ORDER BY id)", T2, skip_type_code=("a",)),
    # Without an inner ORDER BY the concatenation order is plan-dependent (a
    # group recompute returned 'c,c,a,c' where the live view returned
    # 'c,a,c,c' on MariaDB 11.8): exact full refresh.
    _grouped("group_concat_unordered", "GROUP_CONCAT(s)", T3, skip_type_code=("a",)),
    _grouped("group_concat_distinct", "GROUP_CONCAT(DISTINCT v ORDER BY v)", T3, skip_type_code=("a",)),  # DISTINCT: not a total order
    # An ORDER BY with ties leaves the tied rows in plan order (native
    # mismatches before the fix on MariaDB 11.8 and MySQL 8.4).
    _grouped("group_concat_partial_order", "GROUP_CONCAT(v ORDER BY s)", T3, skip_type_code=("a",)),
    _grouped("group_concat_total_order", "GROUP_CONCAT(v ORDER BY s, id)", T2, skip_type_code=("a",)),
    Case("with_rollup", "SELECT g, SUM(v) AS sv, COUNT(*) AS n FROM {t} GROUP BY g WITH ROLLUP", T3, engines=("mariadb",)),
    Case(
        "with_rollup_grouping",
        "SELECT g, SUM(v) AS sv, COUNT(*) AS n, GROUPING(g) AS gr FROM {t} GROUP BY g WITH ROLLUP",
        T3,
        engines=("mysql",),  # MariaDB has no GROUPING()
    ),
    # (Ungrouped full refresh: covered on PostgreSQL and SQLite; each MySQL
    # registration costs several DDL commits.)
]

SQLITE_ORDERED_AGG = sqlite3.sqlite_version_info >= (3, 44, 0)
SQLITE_CASES: List[Case] = [
    _grouped("json_group_array", "json_group_array(v)", T3),
    _grouped("json_group_object", "json_group_object(id, v)", T3),
    _grouped("group_concat_unordered", "group_concat(v, ',')", T3),
    _grouped("udf_aggregate", "py_sum(v)", T3),
    Case("ungrouped_json_group_array", "SELECT json_group_array(v) AS a FROM {t}", T3),
] + (
    [
        _grouped("group_concat_ordered", "group_concat(v, ',' ORDER BY id)", T2),
        _grouped("json_group_array_ordered", "json_group_array(v ORDER BY id)", T2),
    ]
    if SQLITE_ORDERED_AGG
    else []
)


# ----------------------------------------------------------------- oracle
def _canon(v: Any) -> Tuple[str, str]:
    if isinstance(v, float):
        return ("float", v.hex())
    if isinstance(v, (bytes, bytearray, memoryview)):
        return ("bytes", bytes(v).hex())
    return (type(v).__name__, repr(v))


def _snapshot(cur: Any, sql: str) -> Tuple[List[Any], List[Any]]:
    cur.execute(sql)
    types = [d[1] for d in cur.description]
    rows = sorted(tuple(_canon(v) for v in row) for row in cur.fetchall())
    return rows, types


class _Fixture:
    """One engine, one base schema, every case registered as its own view."""

    def __init__(self, engine: str, conn: Any, cases: Sequence[Case], *, version: Tuple[int, ...], prefix: str) -> None:
        self.engine = engine
        self.conn = conn
        self.version = version
        self.prefix = prefix
        self.t = f"{prefix}t"
        self.u = f"{prefix}u"
        self.udf = f"{prefix}isum"
        self.cases = [
            c for c in cases if (not c.min_version or version >= c.min_version) and (not c.engines or engine in c.engines)
        ]
        self.views: Dict[str, Tuple[Case, str, Any]] = {}
        self.rng = random.Random(SEED)
        self.next_id = 1000

    def sql(self, case: Case) -> str:
        return case.select_sql.format(t=self.t, u=self.u, udf=self.udf)

    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        cur = self.conn.cursor()
        if self.engine == "sqlite":
            cur.execute(sql.replace("%s", "?"), params)
        else:
            cur.execute(sql, params)

    def commit(self) -> None:
        self.conn.commit()

    def compare_all(self, test: unittest.TestCase, context: str) -> None:
        cur = self.conn.cursor()
        for name, (case, view_name, _plan) in self.views.items():
            mv_rows, mv_types = _snapshot(cur, f"SELECT * FROM {view_name}")
            live_rows, live_types = _snapshot(cur, self.sql(case))
            test.assertEqual(mv_rows, live_rows, f"[{self.engine}] {name} ({context}): materialized != live view")
            if self.engine != "sqlite":
                cols = [d[0] for d in cur.description]
                for col, a, b in zip(cols, mv_types, live_types):
                    if col in case.skip_type_code:
                        continue
                    test.assertEqual(a, b, f"[{self.engine}] {name}.{col} ({context}): result type differs")
        self.conn.commit()

    # ------------------------------------------------------------ DML
    def _random_row(self) -> Tuple[Any, ...]:
        rng = self.rng
        self.next_id += 1
        g = rng.choice([1, 2, 3, None])
        h = rng.choice([1, 2])
        v = rng.choice([None, -2, 0, 1, 3, 3, 5, 8])
        x = rng.choice([0.1, -0.0, 2.5, 1e16, 3.0])
        s = rng.choice(["a", "b", "c"])
        d = rng.choice([None, "1.50", "-2.25", "1.50", "10.00"])
        return (self.next_id, g, h, v, x, s, d)

    def _ids(self) -> List[int]:
        cur = self.conn.cursor()
        cur.execute(f"SELECT id FROM {self.t} ORDER BY id")
        ids = [r[0] for r in cur.fetchall()]
        self.conn.commit()
        return ids

    def insert(self, n: int = 1) -> None:
        rows = [self._random_row() for _ in range(n)]
        ph = ", ".join(["(%s, %s, %s, %s, %s, %s, %s)"] * n)
        self.execute(f"INSERT INTO {self.t} (id, g, h, v, x, s, d) VALUES {ph}", [x for r in rows for x in r])
        for r in rows:
            if self.rng.random() < 0.7:
                self.execute(f"INSERT INTO {self.u} (id, tid, w) VALUES (%s, %s, %s)", (r[0] * 10, r[0], self.rng.choice([1, 2, None])))

    def step(self) -> str:
        rng = self.rng
        ids = self._ids()
        op = rng.choice(["insert", "insert_multi", "delete", "update_v", "update_g", "update_null", "delete_group", "update_multi", "update_u", "rollback"])
        if not ids:
            op = "insert_multi"
        target = rng.choice(ids) if ids else 0
        if op == "insert":
            self.insert(1)
        elif op == "insert_multi":
            self.insert(3)
        elif op == "delete":
            self.execute(f"DELETE FROM {self.u} WHERE tid = %s", (target,))
            self.execute(f"DELETE FROM {self.t} WHERE id = %s", (target,))
        elif op == "update_v":
            self.execute(f"UPDATE {self.t} SET v = %s, x = %s WHERE id = %s", (rng.choice([-1, 2, 3, 9]), rng.choice([0.7, -2.0, 1e-300]), target))
        elif op == "update_g":
            self.execute(f"UPDATE {self.t} SET g = %s, h = %s WHERE id = %s", (rng.choice([1, 2, 3, None]), rng.choice([1, 2]), target))
        elif op == "update_null":
            self.execute(f"UPDATE {self.t} SET v = NULL WHERE id = %s", (target,))
        elif op == "delete_group":
            g = rng.choice([1, 2, 3])
            self.execute(f"DELETE FROM {self.u} WHERE tid IN (SELECT id FROM (SELECT id FROM {self.t} WHERE g = %s) AS q)", (g,))
            self.execute(f"DELETE FROM {self.t} WHERE g = %s", (g,))
        elif op == "update_multi":
            self.execute(f"UPDATE {self.t} SET v = v + 1 WHERE g = %s", (rng.choice([1, 2, 3]),))
        elif op == "update_u":
            self.execute(f"UPDATE {self.u} SET w = %s WHERE tid = %s", (rng.choice([0, 4, None]), target))
        else:  # rollback
            self.conn.commit()
            self.execute(f"DELETE FROM {self.t} WHERE id = %s", (target,))
            self.insert(2)
            self.conn.rollback()
            return op
        self.commit()
        return op


def _native_views(fx: "_Fixture") -> List[Case]:
    """The fixture's views: every single-aggregate grouped case with the same
    expected strategy becomes one column of one wide view (one registration,
    one trigger set and one comparison per strategy instead of per aggregate;
    the per-aggregate routing is asserted by OfflineRoutingTests and by the
    strategy of the wide view, which any column of another class would
    change). Other shapes stay separate views."""
    out: List[Case] = []
    for strategy in (T2, T3):
        cols = [c for c in fx.cases if c.grouped_expr is not None and not c.standalone and c.expected == strategy]
        if cols:
            exprs = ", ".join(f"{c.grouped_expr} AS a_{c.name}" for c in cols)
            skip = tuple(f"a_{c.name}" for c in cols if c.skip_type_code)
            out.append(Case(f"wide_{strategy.value}", f"SELECT g, {exprs} FROM {{t}} GROUP BY g", strategy, skip_type_code=skip))
    out += [c for c in fx.cases if c.grouped_expr is None or c.standalone]
    return out


def _drive(test: unittest.TestCase, fx: _Fixture, register: Callable[[str], Any]) -> None:
    for i in range(12):
        fx.insert(1)
    fx.commit()
    views = _native_views(fx)
    ddl = ";\n".join(f"CREATE VIEW {fx.prefix}{case.name} AS {fx.sql(case)}" for case in views)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        plan = register(ddl)
    announced = [w.message.diagnostic for w in caught if isinstance(w.message, MatviewDiagnosticWarning)]
    plans = list(plan.sub_plans) or [plan]
    test.assertEqual(len(plans), len(views))
    for case, sub in zip(views, plans):
        test.assertEqual(sub.strategy, case.expected, f"[{fx.engine}] {case.name}: strategy")
        fx.views[case.name] = (case, f"{fx.prefix}{case.name}", sub)
        if case.expected == T2 and " OVER " in case.select_sql:
            continue  # partition-scoped window maintenance: not a fallback of this routing
        lead = f"{EXACT_LEAD} {ANNOUNCED[case.expected].value}. Why: "
        reason = sub.diagnostics.fallback_reason if sub.diagnostics else ""
        test.assertTrue(
            (reason or "").startswith(lead),
            f"[{fx.engine}] {case.name}: fallback not announced with the lead phrase: {reason!r}",
        )
        # Announced at registration (a warning) and listed on the plan.
        mine = [d for d in sub.strategy_diagnostics if d.message.startswith(lead)]
        test.assertEqual(len(mine), 1, f"[{fx.engine}] {case.name}: {sub.strategy_diagnostics!r}")
        test.assertIn(mine[0], announced, f"[{fx.engine}] {case.name}: no registration warning")
        test.assertEqual(mine[0].strategy, ANNOUNCED[case.expected])
    fx.commit()
    fx.compare_all(test, "initial population")
    for i in range(DML_STEPS):
        op = fx.step()
        fx.compare_all(test, f"seed {SEED} step {i} {op}")



# ------------------------------------------------- join key total order
# A join equality proves that each row of a determined table matches at most
# one row of the other only when the comparison is no coarser than that
# table's key uniqueness. A text key compared under a coarser collation
# (SQLite: the left operand's NOCASE; MySQL/MariaDB: latin1_bin key against
# a utf8mb4 case-insensitive column) matches 'a' and 'A': the aggregate's
# ORDER BY is then not total and the view takes the exact full refresh.
# Also pins the LEFT JOIN rule natively: the preserved side's key is not
# bound when the aggregated arguments read the preserved side (unmatched
# rows tie on the NULL-extended side's key).
_JOIN_KEY_DDL = {
    "sqlite": [
        "CREATE TABLE kt (id TEXT NOT NULL PRIMARY KEY, x INTEGER)",
        "CREATE TABLE ku (id INTEGER PRIMARY KEY, code TEXT COLLATE NOCASE, kid INTEGER, g INTEGER)",
        "CREATE TABLE ki (id INTEGER PRIMARY KEY, uid INTEGER, x INTEGER)",
    ],
    "mysql": [
        "CREATE TABLE kt (id VARCHAR(8) CHARACTER SET latin1 COLLATE latin1_bin NOT NULL PRIMARY KEY, x INT)",
        "CREATE TABLE ku (id INT PRIMARY KEY, code VARCHAR(8) CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci, kid INT, g INT)",
        "CREATE TABLE ki (id INT PRIMARY KEY, uid INT, x INT)",
    ],
    "postgres": [
        "CREATE TABLE kt (id TEXT NOT NULL PRIMARY KEY, x INT)",
        "CREATE TABLE ku (id INT PRIMARY KEY, code TEXT, kid INT, g INT)",
        "CREATE TABLE ki (id INT PRIMARY KEY, uid INT, x INT)",
    ],
}


def _join_key_views(engine: str) -> List[Tuple[str, str, MaintenanceStrategy]]:
    if engine == "postgres":
        agg = "STRING_AGG(({a})::text, ',' ORDER BY {o})"
    elif engine == "sqlite":
        agg = "group_concat({a}, ',' ORDER BY {o})"
    else:
        agg = "GROUP_CONCAT({a} ORDER BY {o} SEPARATOR ',')"
    # The data keeps every live result deterministic (the oracle must be a
    # function of the base tables): the trailing kt.x breaks the collation
    # ties without being a key, and jk_left has one ku row per group (at most
    # one unmatched row). The strategies pin the proof itself.
    return [
        # PostgreSQL: deterministic default collation, byte equality: total
        ("jk_text", f"SELECT ku.g, {agg.format(a='kt.x', o='ku.id, kt.x')} AS a FROM ku JOIN kt ON ku.code = kt.id GROUP BY ku.g",
         T2 if engine == "postgres" else T3),
        ("jk_int", f"SELECT ku.g, {agg.format(a='ki.x', o='ku.id')} AS a FROM ku JOIN ki ON ku.kid = ki.id GROUP BY ku.g", T2),
        ("jk_left", f"SELECT ku.id, {agg.format(a='ku.code', o='ki.id')} AS a FROM ku LEFT JOIN ki ON ki.uid = ku.id GROUP BY ku.id", T3),
    ]


_JOIN_KEY_STEPS = [
    "INSERT INTO kt (id, x) VALUES ('a', 1), ('A', 2), ('b', 3), ('B', 4)",
    "INSERT INTO ki (id, uid, x) VALUES (1, 1, 5), (2, 1, 6), (3, NULL, 7)",
    "INSERT INTO ku (id, code, kid, g) VALUES (1, 'a', 1, 1), (2, 'B', 2, 1), (3, 'A', 3, 1), (4, 'z', 1, 1), (5, 'b', 2, 2)",
    "UPDATE kt SET x = 9 WHERE id = 'A'",
    "INSERT INTO ku (id, code, kid, g) VALUES (6, 'y', NULL, 1), (7, 'x', 3, 2)",
    "UPDATE ku SET g = 2 WHERE id = 3",
    "DELETE FROM kt WHERE id = 'a'",
    "UPDATE ki SET uid = 4 WHERE id = 3",
    "DELETE FROM ku WHERE id = 1",
]


def _join_key_check(test: unittest.TestCase, engine: str, conn: Any, register: Callable[[str], Any]) -> None:
    my = engine not in ("sqlite", "postgres")
    views = _join_key_views(engine)
    ddls = _JOIN_KEY_DDL["mysql" if my else engine]
    steps = _JOIN_KEY_STEPS
    if my:
        # MySQL/MariaDB DDL dominates the cost: only the collation case needs
        # the native server; the other two are pinned on SQLite/PostgreSQL.
        views, ddls = views[:1], ddls[:2]
        steps = [st for st in steps if " ki " not in st]
    cur = conn.cursor()
    for ddl in ddls:
        cur.execute(ddl)
    conn.commit()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", MatviewDiagnosticWarning)
        plan = register(";\n".join(f"CREATE VIEW {n} AS {sql}" for n, sql, _e in views))
    for (name, _sql, expected), sub in zip(views, list(plan.sub_plans) or [plan]):
        test.assertEqual(sub.strategy, expected, f"[{engine}] {name}")
    conn.commit()
    for i, step in enumerate(steps):
        cur = conn.cursor()
        cur.execute(step)
        conn.commit()
        cur = conn.cursor()
        for name, sql, _e in views:
            test.assertEqual(_snapshot(cur, f"SELECT * FROM {name}")[0], _snapshot(cur, sql)[0], f"[{engine}] {name} step {i}")
        conn.commit()

# ------------------------------------------------------------- engines
_BASE_DDL = "CREATE TABLE {t} (id INTEGER PRIMARY KEY, g INTEGER, h INTEGER NOT NULL, v INTEGER, x {dbl}, s VARCHAR(8) NOT NULL, d NUMERIC(10, 2))"
_U_DDL = "CREATE TABLE {u} (id INTEGER PRIMARY KEY, tid INTEGER NOT NULL, w INTEGER)"


class SqliteUnrecognizedAggregateTests(unittest.TestCase):
    def test_native_differential(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            conn = sqlite3.connect(os.path.join(d, "db.sqlite"))

            class PySum:
                def __init__(self) -> None:
                    self.total: Optional[int] = None

                def step(self, value: Any) -> None:
                    if value is not None:
                        self.total = (self.total or 0) + value

                def finalize(self) -> Optional[int]:
                    return self.total

            conn.create_aggregate("py_sum", 1, PySum)  # pyright: ignore[reportArgumentType]  # sqlite3 aggregate protocol
            try:
                fx = _Fixture("sqlite", conn, SQLITE_CASES, version=sqlite3.sqlite_version_info, prefix="")
                conn.execute(_BASE_DDL.format(t=fx.t, dbl="REAL"))
                conn.execute(_U_DDL.format(u=fx.u))
                conn.commit()
                mgr = MaterializedViewManager(conn)
                _drive(self, fx, mgr.register_view)
            finally:
                conn.close()

    @unittest.skipUnless(SQLITE_ORDERED_AGG, "ordered aggregates need SQLite 3.44+")
    def test_join_key_collation(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            _join_key_check(self, "sqlite", conn, MaterializedViewManager(conn).register_view)
        finally:
            conn.close()


def _native(env: str) -> Optional[str]:
    return os.environ.get(env) or None


@unittest.skipUnless(_native("POSTGRES_DSN"), "POSTGRES_DSN not set")
class PostgresUnrecognizedAggregateTests(unittest.TestCase):
    def setUp(self) -> None:
        import psycopg2
        import psycopg2.extras

        self.conn = psycopg2.connect(os.environ["POSTGRES_DSN"])
        # Compare JSON/JSONB as the server's text, not as decoded objects.
        psycopg2.extras.register_default_json(self.conn, loads=lambda s: s)
        psycopg2.extras.register_default_jsonb(self.conn, loads=lambda s: s)
        self.schema = f"l1agg_{uuid.uuid4().hex[:8]}"
        cur = self.conn.cursor()
        cur.execute(f'CREATE SCHEMA "{self.schema}"')
        cur.execute(f'SET search_path TO "{self.schema}"')
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.rollback()
        cur = self.conn.cursor()
        cur.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        self.conn.commit()
        self.conn.close()

    def _version(self) -> Tuple[int, ...]:
        return (self.conn.server_version // 10000,)

    def test_native_differential(self) -> None:
        fx = _Fixture("postgres", self.conn, PG_CASES, version=self._version(), prefix="")
        cur = self.conn.cursor()
        cur.execute(_BASE_DDL.format(t=fx.t, dbl="DOUBLE PRECISION"))
        cur.execute(_U_DDL.format(u=fx.u))
        cur.execute(f"CREATE AGGREGATE {fx.udf}(integer) (SFUNC = int4pl, STYPE = integer)")
        self.conn.commit()
        mgr = MaterializedViewManager(self.conn)
        _drive(self, fx, mgr.register_view)

    def test_join_key_collation(self) -> None:
        _join_key_check(self, "postgres", self.conn, MaterializedViewManager(self.conn).register_view)

    def test_polymorphic_udf_aggregate_gets_the_server_type(self) -> None:
        # The catalog result type is anyelement; the server reports the
        # call's actual type (integer), so no CAST is needed. (Offline, with
        # no server to ask, the CAST remedy still applies: OfflineRoutingTests.)
        cur = self.conn.cursor()
        cur.execute(_BASE_DDL.format(t="t", dbl="DOUBLE PRECISION"))
        cur.execute("CREATE FUNCTION first_sf(anyelement, anyelement) RETURNS anyelement LANGUAGE sql IMMUTABLE AS 'SELECT COALESCE($1, $2)'")
        cur.execute("CREATE AGGREGATE afirst(anyelement) (SFUNC = first_sf, STYPE = anyelement)")
        cur.execute("INSERT INTO t (id, g, h, v, x, s) VALUES (1, 1, 1, 5, 0.5, 'a')")
        self.conn.commit()
        mgr = MaterializedViewManager(self.conn)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            plan = mgr.register_view("CREATE VIEW afirst_v AS SELECT g, afirst(v) AS a FROM t GROUP BY g")
        self.assertEqual(plan.strategy, T3)
        cur = self.conn.cursor()
        mv = _snapshot(cur, "SELECT * FROM afirst_v")
        live = _snapshot(cur, "SELECT g, afirst(v) AS a FROM t GROUP BY g")
        self.conn.commit()
        self.assertEqual(mv, live)

    def test_full_refresh_follows_the_sessions_planner_settings(self) -> None:
        """The full refresh plans the original query afresh at every refresh.

        Unordered STRING_AGG / ARRAY_AGG is plan-dependent: HashAggregate feeds
        each group its rows in scan order, a sort-based GroupAggregate in the
        sort's order. When the PL/pgSQL trigger ran the INSERT ... SELECT as a
        static statement, the session's first refresh cached its plan, so after
        ``SET enable_hashagg = off`` the next write refreshed through the old
        HashAggregate while the live view used a GroupAggregate (deterministic
        MV != live). A read with no write in between may still differ (the
        live view's own result changed with the setting: the README states this)."""
        cur = self.conn.cursor()
        cur.execute("CREATE TABLE pf (id INT PRIMARY KEY, g INT NOT NULL, s TEXT NOT NULL)")
        cur.execute("INSERT INTO pf SELECT i, i % 3, 'x' || i FROM generate_series(1, 40) AS i")
        self.conn.commit()
        live = "SELECT g, STRING_AGG(s, ',') AS sa, ARRAY_AGG(id) AS ai FROM pf GROUP BY g"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            plan = MaterializedViewManager(self.conn).register_view(f"CREATE VIEW pf_v AS {live}")
        self.assertEqual(plan.strategy, T3)
        self.conn.commit()

        def plan_root() -> str:
            cur.execute("EXPLAIN " + live)
            return str(cur.fetchone()[0]).split()[0]

        cur.execute("UPDATE pf SET s = s WHERE id = 1")  # the trigger's first refresh (HashAggregate)
        self.assertEqual(plan_root(), "HashAggregate")
        self.assertEqual(_snapshot(cur, "SELECT * FROM pf_v"), _snapshot(cur, live))
        hashed = _snapshot(cur, live)
        cur.execute("SET enable_hashagg = off")
        self.assertEqual(plan_root(), "GroupAggregate")
        self.assertNotEqual(_snapshot(cur, live), hashed, "the two plans must order the elements differently")
        for step in ("UPDATE pf SET s = s WHERE id = 2", "INSERT INTO pf VALUES (41, 1, 'x41')", "DELETE FROM pf WHERE id = 4"):
            cur.execute(step)
            self.assertEqual(_snapshot(cur, "SELECT * FROM pf_v"), _snapshot(cur, live), step)
        self.conn.commit()
        cur.execute("RESET enable_hashagg")
        cur.execute("UPDATE pf SET s = s WHERE id = 5")
        self.assertEqual(_snapshot(cur, "SELECT * FROM pf_v"), _snapshot(cur, live), "after RESET")
        self.conn.commit()

    def test_pg_json_agg_and_array_agg_full_differential(self) -> None:
        """Native PostgreSQL differential tests for json_agg/jsonb_agg/json_object_agg
        and array_agg: unaliased output column names (including pg_catalog.-qualified
        FILTER calls) and Tier 2 derived-table binding, compound expressions
        (array_length, array_to_string, array_position, subscript, CASE, COALESCE,
        md5(string_agg(...))), window json_agg/jsonb_agg/array_agg and COALESCE over
        windows, CTEs, collation preservation on ARRAY_AGG(col COLLATE "C"),
        array_to_string(array_agg(col)), and (array_agg(col))[1], unordered
        ARRAY_AGG/JSON_AGG through unread-column UPDATEs, JOIN GROUP BY, HAVING,
        FILTER, ROLLBACK, DB-API schema-introspection fallback fidelity under custom
        raw-string JSON loaders, and incremental_backfill=True over non-btree
        JSON/XML/POINT/JSON[] columns."""
        from matview.connectivity import introspect_database_schemas

        cur = self.conn.cursor()
        cur.execute("CREATE TABLE ja_d (g INT PRIMARY KEY, tag TEXT NOT NULL)")
        cur.execute(
            'CREATE TABLE ja_t ('
            'id INT PRIMARY KEY, g INT REFERENCES ja_d(g), k TEXT, x INT, '
            'c VARCHAR(10) COLLATE "C", ch CHAR(10), amt NUMERIC(10, 2), '
            'junk INT NOT NULL DEFAULT 0'
            ")"
        )
        cur.execute(
            "CREATE TABLE ja_nb ("
            "id INT PRIMARY KEY, g INT, xv XML, pt POINT, ja JSON[]"
            ")"
        )
        cur.execute("INSERT INTO ja_d VALUES (1, 'one'), (2, 'two')")
        cur.execute(
            "INSERT INTO ja_t VALUES "
            "(1, 1, 'a', 10, 'ab', 'x', 1.25, 0), "
            "(2, 1, 'b', 20, 'cd', 'y', 2.50, 0), "
            "(3, 2, 'c', NULL, NULL, 'z', 3.75, 0)"
        )
        cur.execute(
            "INSERT INTO ja_nb VALUES "
            "(1, 1, '<a/>'::xml, '(1,2)'::point, ARRAY['1'::json, '2'::json]), "
            "(2, 2, '<b/>'::xml, '(3,4)'::point, ARRAY['\"k\"'::json])"
        )
        self.conn.commit()

        # Verify the PostgreSQL DB-API schema-introspection fallback (triggered when
        # psycopg2.extras.register_default_json(..., loads=lambda s: s) is installed
        # on the connection) preserves CHAR(10), NUMERIC(10, 2), COLLATE "C", and FKs.
        schemas = introspect_database_schemas(self.conn, Dialect.POSTGRES)
        self.assertIn("ja_t", schemas)
        self.assertIn("ja_d", schemas)
        self.assertTrue(schemas["ja_t"].has_foreign_keys)
        self.assertTrue(schemas["ja_d"].has_foreign_keys)
        self.assertRegex(schemas["ja_t"].columns["ch"].data_type.upper(), r"^(?:CHAR|CHARACTER)\(10\)$")
        self.assertEqual(schemas["ja_t"].columns["amt"].data_type.upper(), "NUMERIC(10, 2)")
        self.assertRegex(schemas["ja_t"].columns["c"].data_type, r'COLLATE\s+(?:pg_catalog\.)?"C"')
        self.conn.commit()

        mgr = MaterializedViewManager(self.conn)
        specs: List[Tuple[str, str, MaintenanceStrategy, Dict[str, Any]]] = [
            ("v_ja_noalias", "SELECT g, json_agg(x) FROM ja_t GROUP BY g", T3, {}),
            ("v_ja_ord_noalias", "SELECT g, json_agg(x ORDER BY id) FROM ja_t GROUP BY g", T2, {}),
            ("v_jb_ord", "SELECT g, jsonb_agg(x ORDER BY id) AS jb FROM ja_t GROUP BY g", T2, {}),
            ("v_joa_ord", "SELECT g, json_object_agg(k, x ORDER BY id) AS jo FROM ja_t GROUP BY g", T2, {}),
            ("v_pgcat_flt", "SELECT g, pg_catalog.json_agg(x ORDER BY id) FILTER (WHERE x IS NOT NULL) FROM ja_t GROUP BY g", T2, {}),
            ("v_aa_noalias", "SELECT g, array_agg(x ORDER BY id) FROM ja_t GROUP BY g", T2, {}),
            ("v_aa_unord", "SELECT g, array_agg(x) AS aa FROM ja_t GROUP BY g", T3, {}),
            ("v_aa_len", "SELECT g, array_length(array_agg(x ORDER BY id), 1) AS al FROM ja_t GROUP BY g", T2, {}),
            ("v_aa_str", "SELECT g, array_to_string(array_agg(x ORDER BY id), ',') AS s FROM ja_t GROUP BY g", T2, {}),
            ("v_aa_pos", "SELECT g, array_position(array_agg(x ORDER BY id), 20) AS p FROM ja_t GROUP BY g", T2, {}),
            ("v_aa_coal", "SELECT g, COALESCE(array_agg(x ORDER BY id), ARRAY[]::int[]) AS aa FROM ja_t GROUP BY g", T2, {}),
            ("v_ja_coal", "SELECT g, COALESCE(json_agg(x ORDER BY id), '[]'::json) AS ja FROM ja_t GROUP BY g", T2, {}),
            ("v_ja_coal_null", "SELECT g, COALESCE(NULL, json_agg(x ORDER BY id)) AS ja FROM ja_t GROUP BY g", T2, {}),
            ("v_aa_case", "SELECT g, CASE WHEN g > 0 THEN array_agg(x ORDER BY id) END AS aa FROM ja_t GROUP BY g", T2, {}),
            ("v_ja_case", "SELECT g, CASE WHEN g > 0 THEN json_agg(x ORDER BY id) END AS ja FROM ja_t GROUP BY g", T2, {}),
            ("v_ja_win", "SELECT id, g, json_agg(x) OVER (PARTITION BY g) AS jw FROM ja_t", T3, {}),
            ("v_ja_win_coal", "SELECT id, g, COALESCE(json_agg(x) OVER (PARTITION BY g), '[]') AS jw FROM ja_t", T3, {}),
            ("v_jb_win", "SELECT id, g, jsonb_agg(x) OVER (PARTITION BY g) AS jbw FROM ja_t", T3, {}),
            ("v_aa_win", "SELECT id, g, array_agg(x) OVER (PARTITION BY g) AS aw FROM ja_t", T3, {}),
            ("v_aa_coll", "SELECT g, array_agg(c ORDER BY id) AS aa FROM ja_t GROUP BY g", T2, {}),
            ("v_aa_str_coll", "SELECT g, array_to_string(array_agg(c ORDER BY id), ',') AS s FROM ja_t GROUP BY g", T2, {}),
            ("v_aa_sub_coll", "SELECT g, (array_agg(c ORDER BY id))[1] AS first_c FROM ja_t GROUP BY g", T2, {}),
            (
                "v_cte_ja_aa",
                "WITH q AS (SELECT g, array_agg(x ORDER BY id) AS aa, json_agg(x ORDER BY id) AS ja FROM ja_t GROUP BY g) "
                "SELECT g, aa, ja FROM q",
                T3,
                {},
            ),
            (
                "v_join_ja",
                "SELECT d.tag, json_agg(t.x ORDER BY t.id) AS ja, array_agg(t.x ORDER BY t.id) AS aa "
                "FROM ja_t t JOIN ja_d d ON d.g = t.g GROUP BY d.tag HAVING COUNT(*) > 0",
                T2,
                {},
            ),
            (
                "v_ja_flt",
                "SELECT g, json_agg(x ORDER BY id) FILTER (WHERE x IS NOT NULL) AS jf FROM ja_t GROUP BY g",
                T2,
                {},
            ),
            ("v_md5_sagg", "SELECT g, md5(string_agg(k, ',' ORDER BY id)) AS h FROM ja_t GROUP BY g", T2, {}),
            ("v_ja_bf_t3", "SELECT g, json_agg(x) AS ja FROM ja_t GROUP BY g", T3, {"incremental_backfill": True, "batch_size": 1}),
            ("v_ja_bf_t2", "SELECT g, json_agg(x ORDER BY id) AS ja FROM ja_t GROUP BY g", T2, {"incremental_backfill": True, "batch_size": 1}),
            (
                "v_nb_bf_t3",
                "SELECT id, xv, pt, ja FROM ja_nb ORDER BY id LIMIT 10",
                T3,
                {"incremental_backfill": True, "batch_size": 1},
            ),
        ]

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", MatviewDiagnosticWarning)
            for name, sql, expected_strat, kw in specs:
                plan = mgr.register_view(f"CREATE VIEW {name} AS {sql};", **kw)
                self.assertEqual(plan.strategy, expected_strat, name)

        # Verify exact column collation matches live PostgreSQL ("C") across
        # ARRAY_AGG, array_to_string(array_agg(...)), and (array_agg(...))[1].
        cur = self.conn.cursor()
        for vname, cname in (("v_aa_coll", "aa"), ("v_aa_str_coll", "s"), ("v_aa_sub_coll", "first_c")):
            cur.execute(
                "SELECT co.collname FROM pg_catalog.pg_attribute a "
                "LEFT JOIN pg_catalog.pg_collation co ON co.oid = a.attcollation "
                "WHERE a.attrelid = %s::regclass AND a.attname = %s",
                (vname, cname),
            )
            self.assertEqual(cur.fetchone()[0], "C", (vname, cname))
        self.conn.commit()

        def _assert_all(step: str) -> None:
            c = self.conn.cursor()
            for name, sql, _strat, _kw in specs:
                c.execute(f"SELECT * FROM {name}")
                mv_desc = [(str(d[0]).lower(), d[1]) for d in c.description]
                mv_rows = sorted(c.fetchall(), key=repr)
                c.execute(sql)
                lv_desc = [(str(d[0]).lower(), d[1]) for d in c.description]
                lv_rows = sorted(c.fetchall(), key=repr)
                self.assertEqual(mv_desc, lv_desc, f"{name} @ {step}: column name/OID mismatch")
                self.assertEqual(mv_rows, lv_rows, f"{name} @ {step}: row mismatch")
            self.conn.commit()

        _assert_all("initial")
        for label, dml in (
            ("insert new row", "INSERT INTO ja_t VALUES (4, 1, 'd', 30, 'ef', 'w', 4.00, 0)"),
            ("unread column update (moves ctid)", "UPDATE ja_t SET junk = junk + 1 WHERE id IN (1, 2)"),
            ("move row across groups", "UPDATE ja_t SET g = 2, x = 25 WHERE id = 2"),
            ("update join dimension", "UPDATE ja_d SET tag = 'ONE' WHERE g = 1"),
            ("delete row", "DELETE FROM ja_t WHERE id = 4"),
            ("delete entire group", "DELETE FROM ja_t WHERE g = 1"),
            ("insert non-btree row", "INSERT INTO ja_nb VALUES (3, 1, '<c/>'::xml, '(5,6)'::point, ARRAY['true'::json])"),
        ):
            cur = self.conn.cursor()
            cur.execute(dml)
            self.conn.commit()
            _assert_all(label)

        # Verify transaction rollback leaves every materialized view equal to live.
        cur = self.conn.cursor()
        cur.execute("INSERT INTO ja_t VALUES (99, 2, 'z', 999, 'zz', 'q', 9.99, 0)")
        self.conn.rollback()
        _assert_all("after rollback")


@unittest.skipUnless(_native("MYSQL_DSN"), "MYSQL_DSN not set")
class MysqlUnrecognizedAggregateTests(unittest.TestCase):
    def setUp(self) -> None:
        from urllib.parse import urlparse

        import pymysql

        p = urlparse(os.environ["MYSQL_DSN"])
        self.conn = pymysql.connect(
            host=p.hostname or "127.0.0.1", port=p.port or 3306, user=p.username or "root",
            password=p.password or "", database=p.path.lstrip("/") or None, autocommit=False,
        )
        cur = self.conn.cursor()
        cur.execute("SELECT VERSION()")
        ver = str(cur.fetchone()[0])
        self.engine = "mariadb" if "mariadb" in ver.lower() else "mysql"
        self.version = tuple(int(x) for x in re.findall(r"\d+", ver)[:2])
        # A private database: teardown is one DROP DATABASE instead of a
        # drop_view per view (MySQL DDL commits are the dominant cost).
        self.database = f"l1agg_{uuid.uuid4().hex[:8]}"
        cur.execute(f"CREATE DATABASE {self.database}")
        cur.execute(f"USE {self.database}")
        self.conn.commit()
        self.prefix = ""

    def tearDown(self) -> None:
        self.conn.rollback()
        cur = self.conn.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS {self.database}")
        self.conn.commit()
        self.conn.close()

    def test_native_differential(self) -> None:
        fx = _Fixture(self.engine, self.conn, MY_CASES, version=self.version, prefix=self.prefix)
        cur = self.conn.cursor()
        cur.execute(_BASE_DDL.format(t=fx.t, dbl="DOUBLE"))
        cur.execute(_U_DDL.format(u=fx.u))
        self.conn.commit()
        # ignore_limitations acknowledges MYSQL_NO_TRUNCATE_TRIGGER only; it
        # never enables a weaker result guarantee.
        mgr = MaterializedViewManager(self.conn, ignore_limitations=True)
        _drive(self, fx, mgr.register_view)

    def test_join_key_collation(self) -> None:
        _join_key_check(self, self.engine, self.conn, MaterializedViewManager(self.conn, ignore_limitations=True).register_view)


class ConcurrentWritersTests(unittest.TestCase):
    """Two independent sessions write the same group of a routed view.

    A inserts into group 1 and keeps its transaction open; B has taken its
    snapshot, inserts into group 1 too and waits for A's lock (positive
    lock-wait evidence); A commits, then B. The group-scoped recompute (an
    ordered GROUP_CONCAT / JSONB_AGG) and the full refresh (an unordered one)
    must both include both rows: a recompute from B's pre-wait snapshot would
    miss A's row. MariaDB 11.6+ with innodb_snapshot_isolation may reject B
    (1020, retry); then only A's row is expected.
    """

    def test_two_writers_same_group(self) -> None:
        import threading

        from matview_sync import Dialect
        from test_avg_concurrent_maintenance import _connect, _native_engines, _session_id, _wait_until_lock_waiting

        engines = _native_engines()
        if not engines:
            self.skipTest("no native engine DSN set")
        for engine, dsn in engines:
            if engine != Dialect.POSTGRES:
                # MySQL/MariaDB: the full refresh's per-row triggers serialize
                # writers on the backing table like every other trigger path;
                # a native two-writer run costs ~1.4 s per job (over budget).
                continue
            with self.subTest(engine=engine.value):
                is_pg = engine == Dialect.POSTGRES
                t = f"l1cc_{uuid.uuid4().hex[:6]}"
                ordered = "JSONB_AGG(v ORDER BY id)" if is_pg else "GROUP_CONCAT(v ORDER BY id)"
                unordered = "JSONB_AGG(v)" if is_pg else "JSON_ARRAYAGG(v)"
                views = {f"{t}_t3": (f"SELECT g, {unordered} AS a FROM {t} GROUP BY g", T3)}
                if is_pg:  # MySQL/MariaDB: the group recompute's locking is pre-existing (GROUP_CONCAT)
                    views[f"{t}_t2"] = (f"SELECT g, {ordered} AS a FROM {t} GROUP BY g", T2)
                setup, a, b, monitor = (_connect(engine, dsn) for _ in range(4))
                try:
                    cur = setup.cursor()
                    cur.execute(f"CREATE TABLE {t} (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER)")
                    cur.execute(f"CREATE INDEX {t}_g ON {t} (g)")
                    cur.executemany(f"INSERT INTO {t} VALUES (%s, %s, %s)", [(1, 1, 1), (2, 2, 2)])
                    setup.commit()
                    mgr = MaterializedViewManager(setup, ignore_limitations=not is_pg)
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        plan = mgr.register_view(";\n".join(f"CREATE VIEW {n} AS {q}" for n, (q, _) in views.items()))
                    self.assertEqual([p.strategy for p in (list(plan.sub_plans) or [plan])], [e for _, e in views.values()])
                    setup.commit()
                    a_sid, b_sid = _session_id(engine, a), _session_id(engine, b)
                    a.cursor().execute(f"INSERT INTO {t} VALUES (10, 1, 10)")
                    bc = b.cursor()
                    bc.execute(f"SELECT COUNT(*) FROM {t}")
                    bc.fetchall()
                    done = threading.Event()
                    errors: List[BaseException] = []

                    def run_b() -> None:
                        try:
                            bc.execute(f"INSERT INTO {t} VALUES (11, 1, 11)")
                            b.commit()
                        except BaseException as e:  # surfaced below
                            errors.append(e)
                        finally:
                            done.set()

                    th = threading.Thread(target=run_b)
                    th.start()
                    _wait_until_lock_waiting(engine, monitor, b_sid, done, blocker_sid=a_sid)
                    a.commit()
                    th.join(30)
                    self.assertFalse(th.is_alive())
                    if errors:
                        self.assertEqual([getattr(e, "args", (None,))[0] for e in errors], [1020], errors)
                        b.rollback()
                    cur = setup.cursor()
                    if is_pg:
                        import psycopg2.extras

                        psycopg2.extras.register_default_jsonb(setup, loads=lambda x: x)
                    for name, (q, _) in views.items():
                        mv = _snapshot(cur, f"SELECT * FROM {name}")[0]
                        live = _snapshot(cur, q)[0]
                        self.assertEqual(mv, live, name)
                    cur.execute(f"SELECT COUNT(*) FROM {t} WHERE g = 1")
                    self.assertEqual(cur.fetchone()[0], 2 if errors else 3)
                    setup.commit()
                finally:
                    for c in (a, b, monitor):
                        try:
                            c.rollback()
                            c.close()
                        except Exception:
                            pass
                    setup.rollback()
                    cleanup = MaterializedViewManager(setup, ignore_limitations=True)
                    for n in views:
                        if n in cleanup.get_catalog():
                            setup.commit()
                            cleanup.drop_view(n)
                    setup.commit()
                    setup.cursor().execute(f"DROP TABLE IF EXISTS {t}")
                    setup.commit()
                    setup.close()


# ------------------------------------------------------------- offline
class OfflineRoutingTests(unittest.TestCase):
    """Structural guards for the routing and its diagnostics (no database)."""

    SCHEMA = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, h INTEGER NOT NULL, v INTEGER, x DOUBLE PRECISION, s VARCHAR(8) NOT NULL, d NUMERIC(10, 2));"

    def _plan(self, dialect: str, select: str) -> Any:
        schema = self.SCHEMA if dialect == "postgres" else self.SCHEMA.replace("DOUBLE PRECISION", "DOUBLE")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", EngineLimitationWarning)
            return generate_materialized_view(
                parse_table_schema(schema, dialect=dialect), f"CREATE VIEW mv AS {select}", dialect=dialect, ignore_limitations=True
            )

    def test_reader_never_references_base_columns(self) -> None:
        # The original failure: an unrecognized aggregate was treated as a
        # decomposed compound expression, so the reader view selected the
        # aggregate over the backing table (PostgreSQL: UndefinedColumn).
        for case in PG_CASES:
            if "{u}" in case.select_sql or "{udf}" in case.select_sql:
                continue
            if not re.search(r"(?i)PERCENTILE|JSONB?_AGG|MODE\(|REGR_|CORR\(", case.select_sql):
                continue  # the shapes of the original failure (the rest: native tests)
            plan = self._plan("postgres", case.select_sql.format(t="t"))
            # Offline there is no catalog: a call of a function sqlglot does
            # not model (INT4RANGE) may be a shadowing user function, so the
            # view gets the exact full refresh (online, pg_proc says scalar).
            expected = T3 if "INT4RANGE" in case.select_sql else case.expected
            self.assertEqual(plan.strategy, expected, case.name)
            self.assertNotRegex(plan.reader_view_ddl, r"(?i)\b(?:PERCENTILE|JSONB?_AGG|MODE\(|REGR_|CORR\()", case.name)

    def test_total_order_requires_every_primary_key_column(self) -> None:
        schema = "CREATE TABLE t2 (a INTEGER NOT NULL, b INTEGER NOT NULL, g INTEGER, v INTEGER, PRIMARY KEY (a, b));"
        for order, expected in (("a, b", T2), ("b, a", T2), ("a", T3), ("v", T3), ("v, a, b", T2)):
            plan = generate_materialized_view(
                parse_table_schema(schema, dialect="postgres"),
                f"CREATE VIEW mv AS SELECT g, JSONB_AGG(v ORDER BY {order}) AS a FROM t2 GROUP BY g",
                dialect="postgres",
            )
            self.assertEqual(plan.strategy, expected, order)

    def test_recognized_order_sensitive_aggregates(self) -> None:
        # With an ORDER BY inside the call, recognized order-sensitive
        # aggregates keep the group recompute (single table and join);
        # without one their element order is plan-dependent: exact full
        # refresh by default, on every engine.
        schema = self.SCHEMA + "CREATE TABLE u (id INTEGER PRIMARY KEY, tid INTEGER, w VARCHAR(8));"
        join = "FROM t JOIN u ON u.tid = t.id GROUP BY t.g"
        # (total ORDER BY, not total, none): only a total order keeps the
        # group recompute -- an ORDER BY with ties leaves the tied rows in
        # plan order, as a missing one does (native: MariaDB, MySQL, PG).
        cases = [
            ("postgres", "STRING_AGG(s, ',' ORDER BY id)", "STRING_AGG(s, ',' ORDER BY s)", "STRING_AGG(s, ',')"),
            ("postgres", "ARRAY_AGG(v ORDER BY v, id)", "ARRAY_AGG(v ORDER BY v)", "ARRAY_AGG(v)"),
            ("mysql", "GROUP_CONCAT(v ORDER BY id)", "GROUP_CONCAT(DISTINCT v ORDER BY id)", "GROUP_CONCAT(v)"),
            ("sqlite", "group_concat(v, ',' ORDER BY id)", "group_concat(v, ',' ORDER BY v)", "group_concat(v, ',')"),
            ("sqlite", "json_group_array(v ORDER BY id)", "json_group_array(v ORDER BY s)", "json_group_array(v)"),
        ]
        for dialect, total, partial, unordered in cases:
            sch = parse_table_schema(schema if dialect == "postgres" else schema.replace("DOUBLE PRECISION", "DOUBLE"), dialect=dialect)
            for expr, expected in ((total, T2), (partial, T3), (unordered, T3)):
                jexpr = expr
                for a, b in (("(v", "(u.w"), ("(s", "(u.w"), ("DISTINCT v", "DISTINCT u.w"), ("ORDER BY v", "ORDER BY u.w"),
                             ("ORDER BY s", "ORDER BY u.w"), ("ORDER BY id", "ORDER BY u.id"), (", id)", ", u.id)")):
                    jexpr = jexpr.replace(a, b)
                shapes = [f"SELECT g, {expr} AS a FROM t GROUP BY g"]
                if dialect == "postgres":
                    shapes.append(f"SELECT t.g, {jexpr} AS a {join}")
                for shape in shapes:
                    plan = generate_materialized_view(sch, f"CREATE VIEW mv AS {shape}", dialect=dialect, ignore_limitations=True)
                    self.assertEqual(plan.strategy, expected, (dialect, shape))
                    if expected == T3:
                        self.assertEqual([d.code for d in plan.strategy_diagnostics], ["ORDER_SENSITIVE_AGGREGATE_FULL_REFRESH"], shape)

    def _sqlite_join_codes(self, plan: Any) -> List[str]:
        return [d.code for d in plan.strategy_diagnostics if d.code.startswith("SQLITE_JOIN_ORDER_SENSITIVE_SUM")]

    def test_sqlite_join_sum_total_avg_default_to_exact_full_refresh(self) -> None:
        schema = parse_table_schema(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x REAL);"
            "CREATE TABLE u (id INTEGER PRIMARY KEY, tid INTEGER NOT NULL, w INTEGER);",
            dialect=Dialect.SQLITE,
        )
        full, relaxed = "SQLITE_JOIN_ORDER_SENSITIVE_SUM_FULL_REFRESH", "SQLITE_JOIN_ORDER_SENSITIVE_SUM_RELAXED"
        opt_in = "ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE"
        selects = (
            ("SELECT l.g, SUM(l.x * r.w) AS a FROM t AS l LEFT JOIN u AS r ON r.tid = l.id GROUP BY l.g", T2),
            ("SELECT l.g, TOTAL(l.x * r.w) AS a FROM t AS l LEFT JOIN u AS r ON r.tid = l.id GROUP BY l.g", T2),
            ("SELECT l.g, AVG(l.x * r.w) AS a FROM t AS l LEFT JOIN u AS r ON r.tid = l.id GROUP BY l.g", T2),
            ("SELECT l.g, COALESCE(SUM(l.x * r.w), 0) AS a FROM t AS l LEFT JOIN u AS r ON r.tid = l.id GROUP BY l.g", T2),
            ("SELECT l.g, COUNT(*) AS n FROM t AS l LEFT JOIN u AS r ON r.tid = l.id GROUP BY l.g HAVING SUM(l.x * r.w) > 0", T2),
            # Tier 1 join (its native group recompute reads in the group's plan order too).
            ("SELECT l.g, COUNT(*) AS n, SUM(l.x) AS a FROM t AS l JOIN u AS r ON r.tid = l.id GROUP BY l.g", MaintenanceStrategy.ALGEBRAIC_DELTA),
            # A non-STRICT INTEGER column can store REAL values.
            ("SELECT l.g, SUM(r.w) AS a FROM t AS l JOIN u AS r ON r.tid = l.id GROUP BY l.g", MaintenanceStrategy.ALGEBRAIC_DELTA),
        )
        for select, relaxed_strategy in selects:
            with self.subTest(select=select):
                for ignore in (False, True):
                    plan = generate_materialized_view(
                        schema, f"CREATE VIEW mv AS {select}", dialect=Dialect.SQLITE, ignore_limitations=ignore,
                    )
                    self.assertEqual(plan.strategy, T3)
                    self.assertEqual(self._sqlite_join_codes(plan), [full])
                    self.assertNotIn(opt_in, {lim.code for lim in plan.limitations})
                if "HAVING" in select:
                    diag = next(d for d in plan.strategy_diagnostics if d.code == full)
                    self.assertIn("SUM(l.x * r.w)", diag.expressions)
                plan = generate_materialized_view(
                    schema, f"CREATE VIEW mv AS {select}", dialect=Dialect.SQLITE, accept_limitations=[opt_in],
                )
                self.assertEqual(plan.strategy, relaxed_strategy, select)
                self.assertEqual(self._sqlite_join_codes(plan), [relaxed])

        strict = parse_table_schema(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x REAL, k INT) STRICT;"
            "CREATE TABLE u (id INTEGER PRIMARY KEY, tid INTEGER NOT NULL, w INTEGER) STRICT;",
            dialect=Dialect.SQLITE,
        )
        # Provably INTEGER arguments (order matters only beyond int64) and
        # order-insensitive aggregates keep the incremental strategies.
        for select, expected in (
            ("SELECT l.g, COUNT(*) AS n, SUM(r.w) AS s, AVG(l.k) AS a, TOTAL(r.id) AS t "
             "FROM t AS l JOIN u AS r ON r.tid = l.id GROUP BY l.g", MaintenanceStrategy.ALGEBRAIC_DELTA),
            ("SELECT l.g, SUM(CASE WHEN l.x > 0 THEN 1 ELSE -1 END) AS s, SUM(COALESCE(r.w, 0)) AS z "
             "FROM t AS l JOIN u AS r ON r.tid = l.id GROUP BY l.g", MaintenanceStrategy.ALGEBRAIC_DELTA),
            ("SELECT l.g, SUM(r.w) AS s FROM t AS l LEFT JOIN u AS r ON r.tid = l.id GROUP BY l.g", T2),
            ("SELECT l.g, COUNT(*) AS n, MIN(l.x) AS lo, MAX(l.x) AS hi FROM t AS l JOIN u AS r ON r.tid = l.id GROUP BY l.g",
             MaintenanceStrategy.ALGEBRAIC_DELTA),
        ):
            with self.subTest(select=select):
                plan = generate_materialized_view(strict, f"CREATE VIEW mv AS {select}", dialect=Dialect.SQLITE)
                self.assertEqual(plan.strategy, expected)
                self.assertEqual(self._sqlite_join_codes(plan), [])
        for select in (
            # REAL column, integer arithmetic (can overflow into REAL), or a REAL literal.
            "SELECT l.g, SUM(l.x) AS s FROM t AS l JOIN u AS r ON r.tid = l.id GROUP BY l.g",
            "SELECT l.g, SUM(r.w * 2) AS s FROM t AS l JOIN u AS r ON r.tid = l.id GROUP BY l.g",
            "SELECT l.g, SUM(CASE WHEN l.x > 0 THEN 1 ELSE 0.5 END) AS s FROM t AS l JOIN u AS r ON r.tid = l.id GROUP BY l.g",
        ):
            with self.subTest(select=select):
                plan = generate_materialized_view(strict, f"CREATE VIEW mv AS {select}", dialect=Dialect.SQLITE)
                self.assertEqual(plan.strategy, T3)
                self.assertEqual(self._sqlite_join_codes(plan), [full])
        # Single-source SUM, a SUM in an independent scalar subquery, and an
        # aggregate used only to order the output are outside this routing.
        self._plan("sqlite", "SELECT g, SUM(x) AS a FROM t GROUP BY g")
        for select in (
            "SELECT l.g, (SELECT SUM(x) FROM t) AS a FROM t AS l JOIN u AS r ON r.tid = l.id GROUP BY l.g",
            "SELECT l.g, COUNT(*) AS n FROM t AS l JOIN u AS r ON r.tid = l.id GROUP BY l.g ORDER BY SUM(l.x * r.w)",
            "SELECT l.g, SUM(l.x) OVER (PARTITION BY l.g) AS w FROM t AS l JOIN u AS r ON r.tid = l.id",
        ):
            with self.subTest(select=select):
                plan = generate_materialized_view(
                    schema, f"CREATE VIEW mv AS {select}", dialect=Dialect.SQLITE, ignore_limitations=True,
                )
                self.assertEqual(self._sqlite_join_codes(plan), [])

    def test_sqlite_join_aggregate_local_order_requires_a_total_key(self) -> None:
        schema = parse_table_schema(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x REAL);"
            "CREATE TABLE u (id INTEGER PRIMARY KEY, tid INTEGER NOT NULL, w INTEGER);",
            dialect=Dialect.SQLITE,
        )
        full = "SQLITE_JOIN_ORDER_SENSITIVE_SUM_FULL_REFRESH"
        for aggregate in ("SUM", "TOTAL", "AVG"):
            for join in ("LEFT JOIN", "JOIN"):
                with self.subTest(aggregate=aggregate, join=join):
                    # Both rowid-alias keys make the aggregate-local order total;
                    # the group-scoped recompute re-runs the call with it (the
                    # Tier 1 join fold cannot, so an inner join leaves Tier 1).
                    ordered = (
                        "CREATE VIEW mv_ordered AS SELECT l.g, "
                        f"{aggregate}(l.x * r.w ORDER BY l.id, r.id) AS a "
                        f"FROM t AS l {join} u AS r ON r.tid = l.id GROUP BY l.g"
                    )
                    plan = generate_materialized_view(schema, ordered, dialect=Dialect.SQLITE)
                    self.assertEqual(plan.strategy, T2)
                    self.assertEqual(self._sqlite_join_codes(plan), [])
                    if join == "JOIN":
                        self.assertIn(
                            "SQLITE_ORDERED_AGGREGATE_GROUP_RECOMPUTE", [d.code for d in plan.strategy_diagnostics]
                        )
                    generated_sql = "\n".join(
                        [*plan.initial_populate_sqls, *plan.incremental_populate_sqls, *plan.trigger_ddls]
                    )
                    self.assertIn("ORDER BY l.id, r.id", generated_sql)
                    # Ordering only by the preserved-side key leaves the matching
                    # right-side rows tied: exact full refresh.
                    partial = ordered.replace("ORDER BY l.id, r.id", "ORDER BY l.id")
                    plan = generate_materialized_view(schema, partial, dialect=Dialect.SQLITE)
                    self.assertEqual(plan.strategy, T3)
                    self.assertEqual(self._sqlite_join_codes(plan), [full])

        ordered = (
            "CREATE VIEW mv_ordered AS SELECT l.g, SUM(l.x * r.w ORDER BY l.id, r.id) AS a "
            "FROM t AS l LEFT JOIN u AS r ON r.tid = l.id GROUP BY l.g"
        )
        for label, ddl in (
            # No declared key: the visible sort terms do not prove a total order.
            ("no_pk", "CREATE TABLE t (id INTEGER, g INTEGER NOT NULL, x REAL);"
                      "CREATE TABLE u (id INTEGER PRIMARY KEY, tid INTEGER NOT NULL, w INTEGER);"),
            # A TEXT key's collation (not modelled) may differ from the ORDER BY's.
            ("text_pk", "CREATE TABLE t (id TEXT PRIMARY KEY NOT NULL, g INTEGER NOT NULL, x REAL);"
                        "CREATE TABLE u (id INTEGER PRIMARY KEY, tid TEXT NOT NULL, w INTEGER);"),
            # Legacy rowid tables allow NULL in a non-INTEGER PRIMARY KEY.
            ("nullable_pk", "CREATE TABLE t (id TEXT PRIMARY KEY, g INTEGER NOT NULL, x REAL);"
                            "CREATE TABLE u (id INTEGER PRIMARY KEY, tid TEXT NOT NULL, w INTEGER);"),
        ):
            with self.subTest(schema=label):
                plan = generate_materialized_view(
                    parse_table_schema(ddl, dialect=Dialect.SQLITE), ordered, dialect=Dialect.SQLITE
                )
                self.assertEqual(plan.strategy, T3)
                self.assertEqual(self._sqlite_join_codes(plan), [full])

    def test_window_aggregates_need_a_total_window_order(self) -> None:
        # Order-sensitive window aggregates, tie-dependent window functions
        # (ROW_NUMBER, NTILE, LAG, LEAD, FIRST_VALUE, LAST_VALUE, NTH_VALUE),
        # and non-whole-partition ROWS frames require a total order over the
        # partition (PARTITION BY + ORDER BY covering every source PK); tie-
        # independent windows (RANK, DENSE_RANK, PERCENT_RANK, CUME_DIST,
        # RANGE-framed or whole-partition aggregates) stay Tier 2.
        for expr, expected in (
            ("STRING_AGG(s, ',') OVER (PARTITION BY g)", T3),
            ("STRING_AGG(s, ',') OVER (PARTITION BY g ORDER BY s)", T3),
            ("STRING_AGG(s, ',') OVER (PARTITION BY g ORDER BY s, id)", T2),
            ("SUM(v) OVER (PARTITION BY g)", T2),
            ("SUM(v) OVER (PARTITION BY g ORDER BY v)", T2),
            ("SUM(v) OVER (PARTITION BY g ORDER BY v ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING)", T2),
            ("SUM(v) OVER (PARTITION BY g ORDER BY v ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)", T3),
            ("SUM(v) OVER (PARTITION BY g ORDER BY v, id ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)", T2),
            ("COUNT(*) OVER (PARTITION BY g ORDER BY v ROWS 1 PRECEDING)", T3),
            ("ROW_NUMBER() OVER (PARTITION BY g ORDER BY v)", T3),
            ("ROW_NUMBER() OVER (PARTITION BY g)", T3),
            ("ROW_NUMBER() OVER (PARTITION BY g ORDER BY v, id)", T2),
            ("ROW_NUMBER() OVER (PARTITION BY id)", T2),
            ("NTILE(4) OVER (PARTITION BY g ORDER BY v)", T3),
            ("NTILE(4) OVER (PARTITION BY g ORDER BY v, id)", T2),
            ("LAG(v) OVER (PARTITION BY g ORDER BY v)", T3),
            ("LAG(v) OVER (PARTITION BY g ORDER BY v, id)", T2),
            ("LEAD(v) OVER (PARTITION BY g ORDER BY v)", T3),
            ("LEAD(v) OVER (PARTITION BY g ORDER BY v, id)", T2),
            ("FIRST_VALUE(v) OVER (PARTITION BY g ORDER BY v)", T3),
            ("FIRST_VALUE(v) IGNORE NULLS OVER (PARTITION BY g ORDER BY v)", T3),
            ("FIRST_VALUE(v) OVER (PARTITION BY g ORDER BY v, id)", T2),
            ("LAST_VALUE(v) OVER (PARTITION BY g ORDER BY v)", T3),
            ("NTH_VALUE(v, 2) OVER (PARTITION BY g ORDER BY v)", T3),
            ("NTH_VALUE(v, 2) OVER (PARTITION BY g ORDER BY v, id)", T2),
            ("pg_catalog.string_agg(s, ',') OVER (PARTITION BY g)", T3),
            ("pg_catalog.string_agg(s, ',') FILTER (WHERE v > 0) OVER (PARTITION BY g)", T3),
            ("pg_catalog.array_agg(v) FILTER (WHERE v > 0) OVER (PARTITION BY g)", T3),
            ("pg_catalog.json_agg(v) FILTER (WHERE v > 0) OVER (PARTITION BY g)", T3),
            ("pg_catalog.any_value(v) OVER (PARTITION BY g)", T3),
            ("pg_catalog.last_value(v) FILTER (WHERE v > 0) OVER (PARTITION BY g ORDER BY v)", T3),
            ("pg_catalog.first_value(v) IGNORE NULLS OVER (PARTITION BY g ORDER BY v)", T3),
            ("pg_catalog.lead(v) RESPECT NULLS OVER (PARTITION BY g ORDER BY v)", T3),
            ("pg_catalog.row_number() OVER (PARTITION BY g ORDER BY v)", T3),
            ("pg_catalog.row_number() OVER (PARTITION BY g ORDER BY v, id)", T2),
            ("pg_catalog.ntile(3) OVER (PARTITION BY g ORDER BY v)", T3),
            ("pg_catalog.ntile(3) OVER (PARTITION BY g ORDER BY v, id)", T2),
            ("RANK() OVER (PARTITION BY g ORDER BY v)", T2),
            ("DENSE_RANK() OVER (PARTITION BY g ORDER BY v)", T2),
            ("PERCENT_RANK() OVER (PARTITION BY g ORDER BY v)", T2),
            ("CUME_DIST() OVER (PARTITION BY g ORDER BY v)", T2),
        ):
            plan = self._plan("postgres", f"SELECT id, g, {expr} AS a FROM t")
            self.assertEqual(plan.strategy, expected, expr)
            if expected == T3:
                self.assertEqual(
                    [d.code for d in plan.strategy_diagnostics],
                    ["ORDER_SENSITIVE_AGGREGATE_FULL_REFRESH"],
                    expr,
                )
        # PostgreSQL NTILE(n) and pg_catalog.ntile(n) return INTEGER (OID 23),
        # while pg_catalog.row_number() returns BIGINT (OID 20).
        p_ntile = self._plan(
            "postgres",
            "SELECT id, g, NTILE(3) OVER (PARTITION BY g ORDER BY v, id) AS nt, "
            "pg_catalog.ntile(3) OVER (PARTITION BY g ORDER BY v, id) AS nt_pg, "
            "pg_catalog.row_number() OVER (PARTITION BY g ORDER BY v, id) AS rn_pg FROM t",
        )
        self.assertEqual(p_ntile.strategy, T2)
        p_ntile_ddl = p_ntile.backing_table_ddl
        self.assertRegex(p_ntile_ddl, r'"?nt"?\s+INTEGER\b')
        self.assertRegex(p_ntile_ddl, r'"?nt_pg"?\s+INTEGER\b')
        self.assertRegex(p_ntile_ddl, r'"?rn_pg"?\s+BIGINT\b')
        # GROUP BY pg_catalog.string_agg(s, ',') without ORDER BY also routes to Tier 3.
        p_pgcat_grp = self._plan("postgres", "SELECT g, pg_catalog.string_agg(s, ',') AS sa FROM t GROUP BY g")
        self.assertEqual(p_pgcat_grp.strategy, T3)
        self.assertEqual([d.code for d in p_pgcat_grp.strategy_diagnostics], ["ORDER_SENSITIVE_AGGREGATE_FULL_REFRESH"])
        # Opt-in AGGREGATE_ORDER_NOT_REPRODUCIBLE keeps tie-dependent windows on Tier 2
        # and surfaces ORDER_SENSITIVE_RELAXED_GROUP_RECOMPUTE in both strategy_diagnostics
        # and plan.diagnostics.fallback_reason.
        p_relaxed_win = generate_materialized_view(
            parse_table_schema(self.SCHEMA, dialect="postgres"),
            "CREATE VIEW mv AS SELECT id, g, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v) AS rn FROM t",
            dialect="postgres",
            accept_limitations=["AGGREGATE_ORDER_NOT_REPRODUCIBLE"],
        )
        self.assertEqual(p_relaxed_win.strategy, T2)
        self.assertEqual(
            [d.code for d in p_relaxed_win.strategy_diagnostics],
            ["ORDER_SENSITIVE_RELAXED_GROUP_RECOMPUTE"],
        )
        self.assertIsNotNone(p_relaxed_win.diagnostics)
        assert p_relaxed_win.diagnostics is not None and p_relaxed_win.diagnostics.fallback_reason is not None
        self.assertIn("AGGREGATE_ORDER_NOT_REPRODUCIBLE", p_relaxed_win.diagnostics.fallback_reason)
        # Composite PK (g, seq): PARTITION BY g ORDER BY seq covers the full PK -> Tier 2;
        # PARTITION BY g ORDER BY v does not -> Tier 3.
        comp_schema = parse_table_schema(
            "CREATE TABLE tc (g INTEGER NOT NULL, seq INTEGER NOT NULL, v INTEGER, PRIMARY KEY (g, seq));",
            dialect="postgres",
        )
        p_comp_ok = generate_materialized_view(
            comp_schema,
            "CREATE VIEW mv AS SELECT g, seq, ROW_NUMBER() OVER (PARTITION BY g ORDER BY seq) AS rn FROM tc",
            dialect="postgres",
        )
        self.assertEqual(p_comp_ok.strategy, T2)
        p_comp_tie = generate_materialized_view(
            comp_schema,
            "CREATE VIEW mv AS SELECT g, seq, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v) AS rn FROM tc",
            dialect="postgres",
        )
        self.assertEqual(p_comp_tie.strategy, T3)
        # Queries ineligible for Tier 2 window_partition keep FULL_REFRESH_FALLBACK
        # rather than being hijacked by ORDER_SENSITIVE_AGGREGATE_FULL_REFRESH.
        for inelig_sql in (
            "SELECT id, ROW_NUMBER() OVER (ORDER BY v) AS rn FROM t",
            "SELECT DISTINCT id, g, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v) AS rn FROM t",
            "SELECT id, g, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v) AS rn FROM t ORDER BY id",
            "SELECT id, g, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v) AS rn FROM t GROUP BY id, g",
        ):
            p_inelig = self._plan("postgres", inelig_sql)
            self.assertEqual(p_inelig.strategy, T3, inelig_sql)
            self.assertEqual([d.code for d in p_inelig.strategy_diagnostics], ["FULL_REFRESH_FALLBACK"], inelig_sql)
        # SQLite and MySQL apply the same tie-dependent window routing, and SQLite
        # nullable INT PRIMARY KEY (non-rowid-alias) routes conservatively to Tier 3.
        for dial in ("sqlite", "mysql"):
            self.assertEqual(self._plan(dial, "SELECT id, g, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v) AS rn FROM t").strategy, T3, dial)
            self.assertEqual(self._plan(dial, "SELECT id, g, ROW_NUMBER() OVER (PARTITION BY g ORDER BY v, id) AS rn FROM t").strategy, T2, dial)
            self.assertEqual(self._plan(dial, "SELECT id, g, RANK() OVER (PARTITION BY g ORDER BY v) AS rk FROM t").strategy, T2, dial)
        sqlite_nullable_pk = parse_table_schema(
            "CREATE TABLE tnull (id INT PRIMARY KEY, g INT, v INT);",
            dialect="sqlite",
        )
        p_sqlite_null = generate_materialized_view(
            sqlite_nullable_pk,
            "CREATE VIEW mv AS SELECT id, g, ROW_NUMBER() OVER (PARTITION BY g ORDER BY id) AS rn FROM tnull",
            dialect="sqlite",
        )
        self.assertEqual(p_sqlite_null.strategy, T3)
        self.assertEqual([d.code for d in p_sqlite_null.strategy_diagnostics], ["ORDER_SENSITIVE_AGGREGATE_FULL_REFRESH"])

    def test_relaxed_opt_in_keeps_the_group_recompute(self) -> None:
        # Named exclusion from the exact differential: with the per-code
        # opt-in AGGREGATE_ORDER_NOT_REPRODUCIBLE (separate from the float
        # code) the element order may differ from the live view's. Applies to
        # recognized and unrecognized aggregates and to window aggregates.
        cases = (
            ("postgres", "SELECT g, STRING_AGG(s, ',' ORDER BY s) AS a FROM t GROUP BY g", T2),
            ("postgres", "SELECT g, JSON_AGG(v) AS a FROM t GROUP BY g", T2),
            ("postgres", "SELECT id, g, STRING_AGG(s, ',') OVER (PARTITION BY g) AS a FROM t", T2),
            ("mysql", "SELECT g, GROUP_CONCAT(v) AS a FROM t GROUP BY g", T2),
            ("mysql", "SELECT g, JSON_ARRAYAGG(v) AS a FROM t GROUP BY g", T2),
            ("sqlite", "SELECT g, group_concat(v, ',') AS a FROM t GROUP BY g", T2),
        )
        for dialect, select, expected in cases:
            sch = parse_table_schema(self.SCHEMA if dialect == "postgres" else self.SCHEMA.replace("DOUBLE PRECISION", "DOUBLE"), dialect=dialect)
            float_only = generate_materialized_view(
                sch, f"CREATE VIEW mv AS {select}", dialect=dialect, ignore_limitations=True,
                accept_limitations=["ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE"],
            )
            self.assertEqual(float_only.strategy, T3, ("the float code must not relax element order", select))
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                plan = generate_materialized_view(
                    sch, f"CREATE VIEW mv AS {select}", dialect=dialect,
                    ignore_limitations=True, accept_limitations=["AGGREGATE_ORDER_NOT_REPRODUCIBLE"],
                )
            self.assertEqual(plan.strategy, expected, select)
            diags = [d for d in plan.strategy_diagnostics if d.code == "ORDER_SENSITIVE_RELAXED_GROUP_RECOMPUTE"]
            self.assertEqual(len(diags), 1, plan.strategy_diagnostics)
            self.assertTrue(diags[0].message.startswith("relaxed result allowed: using strategy group-scoped recompute"), diags[0].message)
            self.assertIn("AGGREGATE_ORDER_NOT_REPRODUCIBLE", diags[0].message)
            self.assertTrue(any(isinstance(w.message, MatviewDiagnosticWarning) for w in caught))

    def test_left_join_total_order(self) -> None:
        # d LEFT JOIN t ON t.d_id = d.id: ORDER BY t.id identifies matched
        # rows; unmatched d rows tie on NULL keys but contribute identical
        # all-NULL elements when the argument reads only t (exact, stays
        # group-scoped); an argument reading d would distinguish them.
        schema = parse_table_schema(
            "CREATE TABLE d2 (id BIGINT PRIMARY KEY, label VARCHAR(16) NOT NULL);"
            "CREATE TABLE t2 (id BIGINT PRIMARY KEY, d_id BIGINT NOT NULL, amt BIGINT NOT NULL);",
            dialect="postgres",
        )
        join = "FROM d2 LEFT JOIN t2 ON t2.d_id = d2.id GROUP BY d2.label"
        for expr, expected in (
            ("STRING_AGG(t2.id::text, ',' ORDER BY t2.id)", T2),
            ("STRING_AGG(d2.label || t2.id::text, ',' ORDER BY t2.id)", T3),
            ("STRING_AGG(t2.id::text, ',' ORDER BY d2.id)", T3),
            ("STRING_AGG(t2.id::text, ',' ORDER BY d2.id, t2.id)", T2),
        ):
            plan = generate_materialized_view(schema, f"CREATE VIEW v AS SELECT d2.label, {expr} AS ids {join}", dialect="postgres")
            self.assertEqual(plan.strategy, expected, expr)

    def test_positional_group_key_is_not_an_aggregate(self) -> None:
        # GROUP BY 1 groups by the call itself: not an opaque (aggregate) call.
        plan = self._plan("postgres", "SELECT ROW(g, v)::text AS r, COUNT(*) AS n FROM t GROUP BY 1")
        self.assertNotEqual(plan.strategy, T3)
        plan = self._plan("postgres", "SELECT g, CAST(app_udf(v) AS INT) AS r FROM t GROUP BY 1")
        self.assertEqual(plan.strategy, T3)

    def test_top_level_order_by_full_refresh_is_announced(self) -> None:
        plan = self._plan("postgres", "SELECT g, MODE() WITHIN GROUP (ORDER BY v) AS a FROM t GROUP BY g ORDER BY g")
        self.assertEqual(plan.strategy, T3)
        self.assertEqual([d.code for d in plan.strategy_diagnostics], ["UNRECOGNIZED_AGGREGATE_FULL_REFRESH"])
        reason = plan.diagnostics.fallback_reason if plan.diagnostics else ""
        self.assertTrue((reason or "").startswith(f"{EXACT_LEAD} {Strategy.FULL_REFRESH.value}. Why: "), reason)
        self.assertIn("ORDER BY/LIMIT", reason or "")

    def test_total_order_proof_edges(self) -> None:
        # Review findings (each reproduced offline before the fix).
        pg = parse_table_schema(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER, c VARCHAR(8));"
            "CREATE TABLE u (id INTEGER PRIMARY KEY, tid INTEGER, flag INTEGER, code VARCHAR(8));",
            dialect="postgres",
        )
        cases = [
            # self-join: t.id orders t's rows, not b's
            ("SELECT t.g, JSON_AGG(b.v ORDER BY t.id) AS a FROM t JOIN t AS b ON b.g = t.g GROUP BY t.g", T3),
            # an OR branch does not bind u's key
            ("SELECT t.g, JSON_AGG(u.flag ORDER BY t.id) AS a FROM t JOIN u ON u.id = t.id OR u.flag = 1 GROUP BY t.g", T3),
            ("SELECT t.g, JSON_AGG(u.flag ORDER BY t.id) AS a FROM t JOIN u ON u.id = t.id GROUP BY t.g", T2),
            # a key bound to a column of another type family is not bound
            ("SELECT t.g, JSON_AGG(u.flag ORDER BY t.id) AS a FROM t JOIN u ON u.id = t.c GROUP BY t.g", T3),
        ]
        for select, expected in cases:
            plan = generate_materialized_view(pg, f"CREATE VIEW mv AS {select}", dialect="postgres")
            self.assertEqual(plan.strategy, expected, select)
        # SQLite: a nullable TEXT primary key admits tied NULLs
        lite = parse_table_schema("CREATE TABLE s (id TEXT PRIMARY KEY, g INTEGER, v INTEGER);")
        plan = generate_materialized_view(lite, "CREATE VIEW mv AS SELECT g, group_concat(v, ',' ORDER BY id) AS a FROM s GROUP BY g", dialect="sqlite")
        self.assertEqual(plan.strategy, T3)
        lite = parse_table_schema("CREATE TABLE s (id TEXT NOT NULL PRIMARY KEY, g INTEGER, v INTEGER);")
        plan = generate_materialized_view(lite, "CREATE VIEW mv AS SELECT g, group_concat(v, ',' ORDER BY id) AS a FROM s GROUP BY g", dialect="sqlite")
        self.assertEqual(plan.strategy, T2)
        # FILTER keeps the aggregate's type; an array fraction via CAST is an array; COLLATE stays out of the array type
        for expr, typ in (
            ("ARRAY_AGG(v ORDER BY id) FILTER (WHERE v IS NOT NULL)", "INT[]"),
            ("PERCENTILE_DISC(CAST(ARRAY[0.5] AS DOUBLE PRECISION[])) WITHIN GROUP (ORDER BY v)", "INT[]"),
        ):
            plan = self._plan("postgres", f"SELECT g, {expr} AS a FROM t GROUP BY g")
            m = re.search(r"\ba\s+([A-Za-z0-9_ ()\[\],]+?)\s*(?:,\n|\n\))", plan.backing_table_ddl)
            assert m is not None, plan.backing_table_ddl
            self.assertEqual(m.group(1).strip().upper(), typ, expr)
        coll = parse_table_schema('CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, s VARCHAR(8) COLLATE "C");', dialect="postgres")
        plan = generate_materialized_view(coll, "CREATE VIEW mv AS SELECT g, ARRAY_AGG(s ORDER BY id) AS a FROM t GROUP BY g", dialect="postgres")
        self.assertNotIn('COLLATE "C"[]', plan.backing_table_ddl)

    def test_distinct_ordered_aggregate_is_not_total(self) -> None:
        plan = self._plan("mysql", "SELECT g, JSON_ARRAYAGG(DISTINCT v) AS a FROM t GROUP BY g")
        self.assertEqual(plan.strategy, T3)

    def test_fallback_messages_name_cost_and_remedy(self) -> None:
        plan = self._plan("postgres", "SELECT g, JSON_AGG(v) AS a FROM t GROUP BY g")
        msg = plan.diagnostics.fallback_reason
        self.assertTrue(msg.startswith(f"{EXACT_LEAD} {Strategy.FULL_REFRESH.value}. Why: "), msg)
        self.assertIn("Cost: ", msg)
        self.assertIn("once per statement on PostgreSQL", msg)
        self.assertIn("To change it: add an ORDER BY", msg)
        self.assertEqual([d.code for d in plan.strategy_diagnostics], ["ORDER_SENSITIVE_AGGREGATE_FULL_REFRESH"])
        plan = self._plan("postgres", "SELECT g, MODE() WITHIN GROUP (ORDER BY v) AS a FROM t GROUP BY g")
        msg = plan.diagnostics.fallback_reason
        self.assertTrue(msg.startswith(f"{EXACT_LEAD} {Strategy.GROUP_SCOPED_RECOMPUTE.value}. Why: "), msg)
        self.assertIn("MODE", msg)
        plan = self._plan("postgres", "SELECT g, h, COUNT(*) AS n FROM t GROUP BY ROLLUP(g, h)")
        self.assertIn("UNION ALL", plan.diagnostics.fallback_reason)
        self.assertTrue(plan.diagnostics.to_dict()["fallback_reason"].startswith(EXACT_LEAD))
        self.assertEqual([d.code for d in plan.strategy_diagnostics], ["GROUPING_SETS_FULL_REFRESH"])

    def test_types_on_postgres(self) -> None:
        expect = {
            "JSON_AGG(v ORDER BY id)": "JSON",
            "JSONB_AGG(v ORDER BY id)": "JSONB",
            "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY v)": "DOUBLE PRECISION",
            "PERCENTILE_DISC(ARRAY[0.5]) WITHIN GROUP (ORDER BY v)": "INT[]",
            "MODE() WITHIN GROUP (ORDER BY s)": "VARCHAR",
            "REGR_COUNT(x, v)": "BIGINT",
            "ARRAY_AGG(v ORDER BY id)": "INT[]",
            "RANGE_AGG(INT4RANGE(v, v + 1))": "INT4MULTIRANGE",
        }
        for expr, typ in expect.items():
            plan = self._plan("postgres", f"SELECT g, {expr} AS a FROM t GROUP BY g")
            m = re.search(r"\ba\s+([A-Za-z0-9_ ()\[\],]+?)\s*(?:,\n|\n\))", plan.backing_table_ddl)
            self.assertIsNotNone(m, plan.backing_table_ddl)
            assert m is not None
            self.assertEqual(m.group(1).strip().upper(), typ, expr)

    def test_float_accumulators_default_to_exact_full_refresh(self) -> None:
        # regr_*/corr/covar_* over DOUBLE PRECISION accumulate in float8 in
        # input order. Under default settings (no ignore/accept) they are
        # maintained by re-running the original query (exact like a later
        # read of the live view), not refused: no limitation code is raised.
        for expr in ("REGR_SLOPE(x, v)", "CORR(x, v)", "COVAR_SAMP(x, v)"):
            plan = generate_materialized_view(
                parse_table_schema(self.SCHEMA, dialect="postgres"),
                f"CREATE VIEW mv AS SELECT g, {expr} AS a FROM t GROUP BY g",
                dialect="postgres",
            )
            self.assertEqual(plan.strategy, T3, expr)
            self.assertEqual([lim.code for lim in plan.limitations], [], expr)

    def test_udf_aggregate_without_server_needs_a_cast(self) -> None:
        # Offline (no server to ask for the result type) a compound over a
        # user-classified aggregate cannot be typed: refused with the CAST hint.
        with self.assertRaisesRegex(UnsupportedMaterializedViewError, r"CAST\(\.\.\. AS <type>\)"):
            self._plan("postgres", "SELECT g, COUNT(*) + PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY v) AS a FROM t GROUP BY g")

    def test_compound_with_unrecognized_aggregate_on_mysql_is_refused_not_guessed(self) -> None:
        with self.assertRaisesRegex(UnsupportedMaterializedViewError, "CAST"):
            self._plan("mysql", "SELECT g, COUNT(*) + JSON_LENGTH(JSON_ARRAYAGG(v)) AS a FROM t GROUP BY g")

    def test_pg_json_and_array_agg_types_aliases_windows_and_backfill(self) -> None:
        # 1. Unaliased PostgreSQL json_agg / array_agg use PostgreSQL's default
        #    function column name, bind Tier 2 derived-table columns positionally,
        #    and deduplicate repeated unaliased calls cleanly.
        p_ja_u = self._plan("postgres", "SELECT g, json_agg(v) FROM t GROUP BY g")
        self.assertEqual(p_ja_u.user_columns, ["g", "json_agg"])
        self.assertRegex(p_ja_u.backing_table_ddl, r"\bjson_agg\s+JSON\b")
        self.assertIn("ROW(__mv_init.json_agg)::pg_catalog.text", p_ja_u.incremental_backfill_spec.offset_insert_template or "")

        p_ja_o = self._plan("postgres", "SELECT g, json_agg(v ORDER BY id) FROM t GROUP BY g")
        self.assertEqual(p_ja_o.strategy, T2)
        self.assertEqual(p_ja_o.user_columns, ["g", "json_agg"])
        self.assertIn("AS __mv_init (g, json_agg)", p_ja_o.initial_populate_sqls[0])
        self.assertIn("ROW(__mv_init.json_agg)::pg_catalog.text", p_ja_o.incremental_backfill_spec.offset_insert_template or "")

        p_aa_o = self._plan("postgres", "SELECT g, array_agg(v ORDER BY id) FROM t GROUP BY g")
        self.assertEqual(p_aa_o.strategy, T2)
        self.assertEqual(p_aa_o.user_columns, ["g", "array_agg"])
        self.assertRegex(p_aa_o.backing_table_ddl, r"\barray_agg\s+INT\[\](?:\s|,|$)")
        self.assertIn("AS __mv_init (g, array_agg)", p_aa_o.initial_populate_sqls[0])

        p_dup = self._plan("postgres", "SELECT g, json_agg(v ORDER BY id), json_agg(x ORDER BY id) FROM t GROUP BY g")
        self.assertEqual(p_dup.user_columns, ["g", "json_agg", "col_2"])
        # Duplicate unaliased aggregates that also set source_col (SUM) deduplicate too.
        p_dup_sum = self._plan("postgres", "SELECT g, SUM(v), SUM(h) FROM t GROUP BY g ORDER BY g")
        self.assertEqual(p_dup_sum.user_columns, ["g", "sum", "col_2"])

        # Colliding later explicit aliases & reserved col_k names never duplicate.
        p_col_later = self._plan("postgres", "SELECT g, json_agg(v ORDER BY id), g AS json_agg FROM t GROUP BY g")
        self.assertEqual(p_col_later.user_columns, ["g", "col_1", "json_agg"])
        p_col_k = self._plan(
            "postgres",
            "SELECT g, json_agg(v ORDER BY id), json_agg(x ORDER BY id), g AS col_2 FROM t GROUP BY g",
        )
        self.assertEqual(p_col_k.user_columns, ["g", "json_agg", "col_3", "col_2"])

        # Infix operators that inherit from sqlglot_exp.Func must NOT steal
        # PostgreSQL's default function column name; pg_catalog.-qualified FILTER
        # calls, comments, and parenthesized quoted function names resolve cleanly.
        p_op = self._plan("postgres", "SELECT id, lower(s) ~ 'a', lower(s) FROM t")
        self.assertEqual(p_op.user_columns, ["id", "col_1", "lower"])
        p_pgcat = self._plan(
            "postgres",
            "SELECT g, pg_catalog.json_agg(v ORDER BY id) FILTER (WHERE v > 0), /* c */ array_agg(v ORDER BY id) FROM t GROUP BY g",
        )
        self.assertEqual(p_pgcat.user_columns, ["g", "json_agg", "array_agg"])
        self.assertRegex(p_pgcat.backing_table_ddl, r"\bjson_agg\s+JSON\b")
        self.assertRegex(p_pgcat.backing_table_ddl, r"\barray_agg\s+INT\[\](?:\s|,|$)")
        p_pgcat_aa = self._plan("postgres", "SELECT g, pg_catalog.array_agg(v ORDER BY id) AS aa FROM t GROUP BY g")
        self.assertRegex(p_pgcat_aa.backing_table_ddl, r"\baa\s+INT\[\](?:\s|,|$)")
        p_dp = self._plan("postgres", "SELECT id, date_part('day', INTERVAL '3 days') FROM t")
        self.assertEqual(p_dp.user_columns, ["id", "date_part"])
        p_quoted_fn = self._plan("postgres", 'SELECT g, ("json_agg"(v ORDER BY id)) FROM t GROUP BY g')
        self.assertEqual(p_quoted_fn.user_columns, ["g", "json_agg"])
        # Distinct case-only quoted aliases preserve positional backfill types.
        p_case_alias = self._plan(
            "postgres",
            'SELECT g, json_agg(v ORDER BY id) AS "J-value", COUNT(*) AS "j-value" FROM t GROUP BY g',
        )
        self.assertIn(
            'ROW(__mv_init."J-value")::pg_catalog.text',
            p_case_alias.incremental_backfill_spec.offset_insert_template or "",
        )

        # 2. Compound expressions over ARRAY_AGG / JSON_AGG / STRING_AGG keep exact
        #    PostgreSQL types instead of falling through to DOUBLE PRECISION.
        for expr, expected_re in (
            ("array_length(array_agg(v ORDER BY id), 1)", r"\ba\s+INTEGER\b"),
            ("array_to_string(array_agg(v ORDER BY id), ',')", r"\ba\s+TEXT\b"),
            ("array_position(array_agg(v ORDER BY id), 1)", r"\ba\s+INTEGER\b"),
            ("COALESCE(json_agg(v ORDER BY id), '[]'::json)", r"\ba\s+JSON\b"),
            ("COALESCE(NULL, json_agg(v ORDER BY id))", r"\ba\s+JSON\b"),
            ("COALESCE('[]', json_agg(v ORDER BY id))", r"\ba\s+JSON\b"),
            ("CASE WHEN g > 0 THEN array_agg(v ORDER BY id) END", r"\ba\s+(?:INT|INTEGER)\[\](?:\s|,|$)"),
            ("CASE WHEN g > 0 THEN json_agg(v ORDER BY id) END", r"\ba\s+JSON\b"),
            ("md5(string_agg(s, ',' ORDER BY id))", r"\ba\s+TEXT\b"),
        ):
            plan = self._plan("postgres", f"SELECT g, {expr} AS a FROM t GROUP BY g")
            self.assertRegex(plan.backing_table_ddl, expected_re, f"{expr}: {plan.backing_table_ddl}")

        # COALESCE(json_agg(...), json_col) resolves to JSON; mismatched JSON vs JSONB refuses.
        json_col_schema = parse_table_schema(
            "CREATE TABLE tj (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER, j JSON);",
            dialect="postgres",
        )
        p_jcol = generate_materialized_view(
            json_col_schema,
            "CREATE VIEW mv AS SELECT g, COALESCE(json_agg(v ORDER BY id), j) AS a FROM tj GROUP BY g, j",
            dialect="postgres",
        )
        self.assertRegex(p_jcol.backing_table_ddl, r"\ba\s+JSON\b")
        with self.assertRaisesRegex(UnsupportedMaterializedViewError, "CAST"):
            self._plan("postgres", "SELECT g, COALESCE(json_agg(v ORDER BY id), '[]'::jsonb) AS a FROM t GROUP BY g")

        # 3. Window json_agg / jsonb_agg / array_agg (including pg_catalog.-qualified
        #    and COALESCE/CASE with untyped string literals) preserve JSON / JSONB / INT[].
        p_jw = self._plan("postgres", "SELECT id, g, json_agg(v) OVER (PARTITION BY g) AS jw FROM t")
        self.assertRegex(p_jw.backing_table_ddl, r"\bjw\s+JSON\b")
        p_pg_jw = self._plan("postgres", "SELECT id, g, pg_catalog.json_agg(v) OVER (PARTITION BY g) AS jw FROM t")
        self.assertRegex(p_pg_jw.backing_table_ddl, r"\bjw\s+JSON\b")
        p_jbw = self._plan("postgres", "SELECT id, g, jsonb_agg(v) OVER (PARTITION BY g) AS jbw FROM t")
        self.assertRegex(p_jbw.backing_table_ddl, r"\bjbw\s+JSONB\b")
        p_jwc = self._plan("postgres", "SELECT id, g, COALESCE(json_agg(v) OVER (PARTITION BY g), '[]'::json) AS jw FROM t")
        self.assertRegex(p_jwc.backing_table_ddl, r"\bjw\s+JSON\b")
        p_jwc_untyped = self._plan("postgres", "SELECT id, g, COALESCE(json_agg(v) OVER (PARTITION BY g), '[]') AS jw FROM t")
        self.assertRegex(p_jwc_untyped.backing_table_ddl, r"\bjw\s+JSON\b")
        p_jw_case = self._plan(
            "postgres",
            "SELECT id, g, CASE WHEN g > 0 THEN json_agg(v) OVER (PARTITION BY g) ELSE '[]' END AS jw FROM t",
        )
        self.assertRegex(p_jw_case.backing_table_ddl, r"\bjw\s+JSON\b")

        # 4. CTE projecting array_agg and json_agg propagates both types cleanly.
        p_cte = self._plan(
            "postgres",
            "WITH q AS (SELECT g, array_agg(v ORDER BY id) AS aa, json_agg(v ORDER BY id) AS ja FROM t GROUP BY g) "
            "SELECT g, aa, ja FROM q",
        )
        self.assertRegex(p_cte.backing_table_ddl, r"\baa\s+(?:INT|INTEGER)\[\](?:\s|,|$)")
        self.assertRegex(p_cte.backing_table_ddl, r"\bja\s+JSON\b")

        # 5. ARRAY_AGG over a collated column preserves COLLATE "C" after [], and
        #    array_to_string / subscript over ARRAY_AGG propagate COLLATE "C".
        coll_schema = parse_table_schema(
            'CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, s VARCHAR(8) COLLATE "C");',
            dialect="postgres",
        )
        p_coll = generate_materialized_view(
            coll_schema,
            "CREATE VIEW mv AS SELECT g, ARRAY_AGG(s ORDER BY id) AS a FROM t GROUP BY g",
            dialect="postgres",
        )
        self.assertNotIn('COLLATE "C"[]', p_coll.backing_table_ddl)
        self.assertRegex(p_coll.backing_table_ddl, r'\ba\s+VARCHAR\[\]\s+COLLATE\s+"C"')
        p_coll_str = generate_materialized_view(
            coll_schema,
            "CREATE VIEW mv AS SELECT g, array_to_string(array_agg(s ORDER BY id), ',') AS a FROM t GROUP BY g",
            dialect="postgres",
        )
        self.assertRegex(p_coll_str.backing_table_ddl, r'\ba\s+TEXT\s+COLLATE\s+"C"')
        p_coll_sub = generate_materialized_view(
            coll_schema,
            "CREATE VIEW mv AS SELECT g, (array_agg(s ORDER BY id))[1] AS a FROM t GROUP BY g",
            dialect="postgres",
        )
        self.assertRegex(p_coll_sub.backing_table_ddl, r'\ba\s+VARCHAR\s+COLLATE\s+"C"')
        p_coll_coal = generate_materialized_view(
            coll_schema,
            "CREATE VIEW mv AS SELECT g, COALESCE(CAST(json_agg(s ORDER BY id) AS VARCHAR(8)), s) AS a FROM t GROUP BY g, s",
            dialect="postgres",
        )
        self.assertRegex(p_coll_coal.backing_table_ddl, r'\ba\s+VARCHAR\(8\)\s+COLLATE\s+"C"')

        # 6. Non-btree types (XML, POINT, JSON[], JSONPATH) use ROW(...)::pg_catalog.text
        #    in offset_batch ORDER BY.
        nb_schema = parse_table_schema(
            "CREATE TABLE nb (id INTEGER PRIMARY KEY, xv XML, pt POINT, ja JSON[], jp JSONPATH);",
            dialect="postgres",
        )
        p_nb = generate_materialized_view(
            nb_schema,
            "CREATE VIEW mv AS SELECT id, xv, pt, ja, jp FROM nb ORDER BY id LIMIT 10",
            dialect="postgres",
        )
        offset_tpl = p_nb.incremental_backfill_spec.offset_insert_template or ""
        for col in ("xv", "pt", "ja", "jp"):
            self.assertIn(f"ROW(__mv_init.{col})::pg_catalog.text", offset_tpl)

        # 7. Offline unmodelled compound over ARRAY_AGG refuses with CAST hint
        #    rather than silently guessing DOUBLE PRECISION (checked via AST, not
        #    string literals containing 'array_agg(').
        with self.assertRaisesRegex(UnsupportedMaterializedViewError, "CAST"):
            self._plan("postgres", "SELECT g, array_dims(array_agg(v ORDER BY id)) AS a FROM t GROUP BY g")
        with self.assertRaisesRegex(UnsupportedMaterializedViewError, "CAST"):
            self._plan("postgres", "SELECT g, COALESCE(array_agg(v ORDER BY id), ARRAY['x']) AS a FROM t GROUP BY g")
        p_lit = self._plan(
            "postgres",
            "SELECT g, CASE WHEN s = 'array_agg(' THEN 1 ELSE 0 END AS a FROM t GROUP BY g, s",
        )
        self.assertRegex(p_lit.backing_table_ddl, r"\ba\s+(?:INTEGER|INT|BIGINT)\b")


if __name__ == "__main__":
    unittest.main(verbosity=2)

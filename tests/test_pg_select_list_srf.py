#!/usr/bin/env python3
"""PostgreSQL set-returning functions outside FROM: the view equals the live view.

Bug (SEM-F15, PostgreSQL 15 and 18): ``SELECT id, unnest(ar) FROM t`` or
``generate_series(1, v)`` returns zero or more rows per source row, but the
planner treated the call as one scalar per row. A projection view keyed by
``id`` then collided on its own rows (``ON CONFLICT DO UPDATE command cannot
affect row a second time``); a ``COUNT(*)`` over a derived table that
projects a call was folded as one row per source row (silent wrong counts)
because the derived table was unwrapped as a flat projection.

Contract (matview.native_functions.set_returning_functions): a view that
calls a set-returning function in a select list of any nesting level (derived
table, CTE, LATERAL, scalar subquery, set-operation branch, grouped select)
is maintained by the exact full refresh of its original query, with the
server's own column types, and announces SET_RETURNING_FULL_REFRESH. The
built-ins are known statically (sqlglot models select-list ``unnest`` and
``generate_series`` as ``Explode`` / ``ExplodingGenerateSeries``); any other
function is classified by ``pg_proc.proretset``. A table function in FROM is
not a select-list call (see test_from_shapes.py).

Oracle: the original SELECT on the same native state, as an exact multiset of
(Python type, repr) values plus the column type OIDs and names, after the
initial population and after every statement of a randomized DML script
(single and multi-row INSERT, UPDATE of the call's input and of other columns,
primary-key UPDATE, DELETE, UPSERT, bulk UPDATE, TRUNCATE, writes to a joined
table, a rolled-back transaction).

The queries come from a recursive grammar (``SrfGrammar``): 17 set-returning
call forms x 6 wrappers x 8 select-list shapes x 4 sources x 3 filters x 12
envelopes (flat, derived table, aggregate over a derived table, global
aggregate, CTE, LATERAL, correlated scalar subquery, UNION ALL, DISTINCT,
aggregate CTE, nested derived tables, grouped select with a call over an
aggregate). Seeds are fixed; every production is asserted reachable.
"""

from __future__ import annotations

import os
import random
import unittest
import uuid
import warnings
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Sequence, Tuple

import sqlglot

from matview_sync import (
    Dialect,
    MaintenanceStrategy,
    MaterializedViewManager,
    UnsupportedMaterializedViewError,
    generate_materialized_view,
    parse_table_schema,
)
from matview.native_functions import PG_SET_RETURNING_BUILTINS, set_returning_functions
from matview.planner_exact_routing import SET_RETURNING_REMEDY_SQL
from matview.sql_frontend import parse_view_definition

T3 = MaintenanceStrategy.ATOMIC_QUERY_SYNC
SRF_CODE = "SET_RETURNING_FULL_REFRESH"

TABLES = (
    "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER, s TEXT, ar INTEGER[], ja JSONB, jo JSONB)",
    "CREATE TABLE u (id INTEGER PRIMARY KEY, g INTEGER, w INTEGER)",
)
# A user-defined set-returning function (catalog path), a scalar function of
# the same shape (control), and one name with a scalar and a set-returning
# overload of different arity (which one a call reaches depends on its arity).
FUNCTIONS = (
    "CREATE FUNCTION srf_upto(n integer) RETURNS SETOF integer LANGUAGE sql IMMUTABLE "
    "AS 'SELECT generate_series(1, $1)'",
    "CREATE FUNCTION scalar_twice(n integer) RETURNS integer LANGUAGE sql IMMUTABLE AS 'SELECT $1 * 2'",
    "CREATE FUNCTION mixf(n integer) RETURNS integer LANGUAGE sql IMMUTABLE AS 'SELECT $1 + 1'",
    "CREATE FUNCTION mixf(n integer, m integer) RETURNS SETOF integer LANGUAGE sql IMMUTABLE "
    "AS 'SELECT generate_series($1, $2)'",
    "CREATE FUNCTION srf_table(n integer) RETURNS TABLE (a integer, b text) LANGUAGE sql IMMUTABLE "
    "AS 'SELECT i, (i * 3)::text FROM generate_series(1, $1) AS i'",
)


# ------------------------------------------------------------------ grammar
@dataclass(frozen=True)
class SrfCall:
    """One set-returning call over the table alias ``a`` (columns id, g, v, s,
    ar, ja, jo); ``kind`` is the type family of its output column."""

    production: str
    sql: str
    kind: str  # "int" or "text"


def _calls(a: str) -> List[SrfCall]:
    return [
        SrfCall("unnest", f"unnest({a}.ar)", "int"),
        SrfCall("unnest_expr", f"unnest({a}.ar || {a}.v)", "int"),
        SrfCall("unnest_pg_catalog", f"pg_catalog.unnest({a}.ar)", "int"),
        SrfCall("generate_series", f"generate_series(1, {a}.v)", "int"),
        SrfCall("generate_series_expr", f"generate_series({a}.g, {a}.g + {a}.v)", "int"),
        SrfCall("generate_series_step", f"generate_series(1, {a}.v, 2)", "int"),
        SrfCall("generate_subscripts", f"generate_subscripts({a}.ar, 1)", "int"),
        SrfCall("jsonb_array_elements", f"jsonb_array_elements({a}.ja)::text", "text"),
        SrfCall("jsonb_array_elements_text", f"jsonb_array_elements_text({a}.ja)", "text"),
        SrfCall("jsonb_object_keys", f"jsonb_object_keys({a}.jo)", "text"),
        SrfCall("jsonb_each_text", f"(jsonb_each_text({a}.jo)).value", "text"),
        SrfCall("regexp_split_to_table", f"regexp_split_to_table({a}.s, ',')", "text"),
        SrfCall("string_to_table", f"string_to_table({a}.s, ',')", "text"),
        SrfCall("regexp_matches", f"(regexp_matches({a}.s, '[a-c]+', 'g'))[1]", "text"),
        SrfCall("user_srf", f"srf_upto({a}.v)", "int"),
        SrfCall("user_srf_overload", f"mixf({a}.g, {a}.v)", "int"),
        SrfCall("user_srf_table", f"(srf_table({a}.v)).b", "text"),
    ]


def _wrap(call: SrfCall, rng: random.Random, used: set) -> Tuple[str, str]:
    """(expression, kind) of ``call`` under one of the wrappers."""
    choice = rng.choice(
        ["bare", "bare", "cast_text", "concat_text", "arith", "abs", "length"]
        if call.kind == "int"
        else ["bare", "bare", "cast_text", "concat_text", "upper", "length"]
    )
    used.add(f"wrap_{choice}")
    if choice == "bare":
        return call.sql, call.kind
    if choice == "cast_text":
        return f"CAST({call.sql} AS text)", "text"
    if choice == "concat_text":
        # not COALESCE/CASE/GREATEST/NULLIF: PostgreSQL rejects a set-returning call inside them
        return f"concat(CAST({call.sql} AS text), '-')", "text"
    if choice == "arith":
        return f"({call.sql}) * 2", "int"
    if choice == "abs":
        return f"abs({call.sql})", "int"
    if choice == "upper":
        return f"upper({call.sql})", "text"
    return f"length(CAST({call.sql} AS text))", "int"


class SrfGrammar:
    """Recursive generator of valid PostgreSQL views with set-returning calls
    outside FROM. Every choice records its production name in ``used``."""

    SHAPES = (
        "pk_and_call", "call_only", "two_calls", "cols_and_call", "call_and_scalar_fn",
        "call_and_control_fn", "two_calls_same_input", "call_twice",
    )
    SOURCES = ("table", "inner_join", "left_join", "derived_source")
    FILTERS = ("none", "where_v", "where_g_null", "where_mod")
    ENVELOPES = (
        "flat", "derived", "derived_group", "global_count", "cte", "lateral", "scalar_subquery",
        "union_all", "distinct", "cte_group", "nested_derived", "grouped_srf",
    )
    CALL_PRODUCTIONS = tuple(c.production for c in _calls("a"))
    WRAPPERS = ("bare", "cast_text", "concat_text", "arith", "abs", "length", "upper")

    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.used: set = set()

    @classmethod
    def all_productions(cls) -> FrozenSet[str]:
        return frozenset(
            [f"call_{p}" for p in cls.CALL_PRODUCTIONS]
            + [f"shape_{s}" for s in cls.SHAPES]
            + [f"source_{s}" for s in cls.SOURCES]
            + [f"filter_{f}" for f in cls.FILTERS]
            + [f"envelope_{e}" for e in cls.ENVELOPES]
            + [f"wrap_{w}" for w in cls.WRAPPERS]
        )

    def _call(self, a: str) -> Tuple[str, str]:
        call = self.rng.choice(_calls(a))
        self.used.add(f"call_{call.production}")
        return _wrap(call, self.rng, self.used)

    def _filter(self) -> str:
        f = self.rng.choice(self.FILTERS)
        self.used.add(f"filter_{f}")
        return {
            "none": "",
            "where_v": " WHERE a.v > 0",
            "where_g_null": " WHERE a.g IS NOT NULL",
            "where_mod": " WHERE a.id % 2 = 0",
        }[f]

    def _source(self) -> str:
        s = self.rng.choice(self.SOURCES)
        self.used.add(f"source_{s}")
        return {
            "table": "t AS a",
            "derived_source": "(SELECT id, g, v, s, ar, ja, jo FROM t) AS a",
            "inner_join": "t AS a JOIN u AS b ON a.g = b.g",
            "left_join": "t AS a LEFT JOIN u AS b ON a.g = b.g",
        }[s]

    def _leaf(self) -> Tuple[str, List[Tuple[str, str]]]:
        """A select over the source: (SQL, output columns as (name, kind))."""
        shape = self.rng.choice(self.SHAPES)
        self.used.add(f"shape_{shape}")
        items: List[str] = []
        cols: List[Tuple[str, str]] = []

        def add(expr: str, name: str, kind: str) -> None:
            items.append(f"{expr} AS {name}")
            cols.append((name, kind))

        source = self._source()
        joined = " JOIN " in source
        if shape == "pk_and_call":
            add("a.id", "k", "int")
        if shape in ("pk_and_call", "cols_and_call", "call_and_scalar_fn", "call_and_control_fn", "two_calls_same_input"):
            add("a.g", "g", "int")
        if shape == "cols_and_call":
            add("a.s", "s", "text")
            add("a.v", "v", "int")
        if shape == "call_and_scalar_fn":
            add("abs(a.v)", "av", "int")
        if shape == "call_and_control_fn":
            add("scalar_twice(a.v)", "tw", "int")
        if joined and self.rng.random() < 0.6:
            add("b.w", "w", "int")
        expr, kind = self._call("a")
        add(expr, "x", kind)
        if shape in ("two_calls", "two_calls_same_input"):
            expr2, kind2 = self._call("a")
            add(expr2, "y", kind2)
        if shape == "call_twice":
            add(expr, "x2", kind)
        return f"SELECT {', '.join(items)} FROM {source}{self._filter()}", cols

    def _aggregates(self, cols: Sequence[Tuple[str, str]], q: str) -> str:
        """Aggregates over the leaf columns: COUNT, MIN and MAX (no SUM: the float audit refuses a SUM over a derived column it cannot type, see TODO.md)."""
        out = ["COUNT(*) AS n"]
        for name, kind in cols:
            if name in ("x", "y", "x2"):
                out.append(f"COUNT({q}{name}) AS c_{name}")
                out.append(f"MIN({q}{name}) AS lo_{name}")
                out.append(f"MAX({q}{name}) AS hi_{name}")
        return ", ".join(out)

    def query(self) -> str:
        env = self.rng.choice(self.ENVELOPES)
        self.used.add(f"envelope_{env}")
        if env == "grouped_srf":
            call = self.rng.choice(
                [
                    ("generate_series(1, COUNT(*))", "int"),
                    ("unnest(array_agg(a.v ORDER BY a.id))", "int"),
                    ("unnest(array_agg(a.s ORDER BY a.id))", "text"),
                    ("generate_series(MIN(a.v), MAX(a.v))", "int"),
                ]
            )
            self.used.update({"call_unnest", "call_generate_series", "wrap_bare"})
            return f"SELECT a.g AS g, {call[0]} AS x FROM t AS a{self._filter()} GROUP BY a.g"
        if env == "lateral":
            expr, _ = self._call("a")
            self.used.add("shape_pk_and_call")
            return f"SELECT a.id AS k, l.x AS x FROM t AS a CROSS JOIN LATERAL (SELECT {expr} AS x) AS l"
        if env == "scalar_subquery":
            expr, _ = self._call("a")
            self.used.add("shape_pk_and_call")
            return f"SELECT a.id AS k, (SELECT MAX(z.x) FROM (SELECT {expr} AS x) AS z) AS m FROM t AS a"
        leaf, cols = self._leaf()
        has_g = any(n == "g" for n, _ in cols)
        if env == "flat":
            return leaf
        if env == "distinct":
            return leaf.replace("SELECT ", "SELECT DISTINCT ", 1)
        if env == "union_all":
            other, _ = SrfGrammar._leaf_like(self, cols)
            return f"{leaf} UNION ALL {other}"
        names = [n for n, _ in cols]

        # explicit columns: a star over a derived table that calls an SRF is refused (see TODO.md)
        def project(alias: str) -> str:
            return ", ".join(f"{alias}.{n} AS {n}" for n in names)

        if env == "derived":
            return f"SELECT {project('q')} FROM ({leaf}) AS q"
        if env == "nested_derived":
            return f"SELECT {project('r')} FROM (SELECT {project('q')} FROM ({leaf}) AS q) AS r"
        if env == "global_count":
            return f"SELECT {self._aggregates(cols, 'q.')} FROM ({leaf}) AS q"
        if env == "cte":
            return f"WITH c AS ({leaf}) SELECT {project('c')} FROM c"
        # group envelopes
        key = "q.g" if has_g else "q.x"
        if env == "derived_group":
            return f"SELECT {key} AS k0, {self._aggregates(cols, 'q.')} FROM ({leaf}) AS q GROUP BY {key}"
        return f"WITH c AS ({leaf}) SELECT {key.replace('q.', 'c.')} AS k0, {self._aggregates(cols, 'c.')} FROM c GROUP BY {key.replace('q.', 'c.')}"

    def _leaf_like(self, cols: Sequence[Tuple[str, str]]) -> Tuple[str, List[Tuple[str, str]]]:
        """A second UNION ALL branch with the same column types as ``cols``:
        a table scan or a call, so one branch may have no set-returning call."""
        items = []
        for name, kind in cols:
            if kind == "int":
                items.append(f"a.v AS {name}" if name != "k" else f"a.id AS {name}")
            else:
                items.append(f"a.s AS {name}")
        with_call = self.rng.random() < 0.5
        if with_call:
            # replace the first int column by an int-typed call
            call = self.rng.choice([c for c in _calls("a") if c.kind == "int"])
            self.used.add(f"call_{call.production}")
            first_int = next((i for i, (_, k) in enumerate(cols) if k == "int"), None)
            if first_int is not None:
                items[first_int] = f"{call.sql} AS {cols[first_int][0]}"
        return f"SELECT {', '.join(items)} FROM t AS a", list(cols)


# ---------------------------------------------------------------- DML script
ARRAYS = (None, "{}", "{1}", "{1,1}", "{2,3,NULL}", "{5,5,6}", "{7,8,9,10}", "{NULL}")
JARRAYS = (None, "[]", "[1]", "[1,1,2]", '["a","b"]', "[null]", "[[1],[2]]", '[{"k":1},2]')
JOBJECTS = (None, "{}", '{"a":1}', '{"a":1,"b":"x"}', '{"b":null}')
STRINGS = (None, "", "a", "a,b", "a,,b", ",", "abc,cab,x", "bca1ca")
INTS = (None, 0, 1, 2, 3, 5, -1, -2)


def _lit(v: Any) -> str:
    if v is None:
        return "NULL"
    return str(v) if isinstance(v, int) else "'" + str(v).replace("'", "''") + "'"


class DmlScript:
    """Seeded sequence of DML statements (strings; ``COMMIT``/``ROLLBACK``
    group a transaction). Row ids come from a small pool so statements hit
    existing rows."""

    def __init__(self, seed: int, length: int) -> None:
        self.rng = random.Random(seed)
        self.length = length

    def _row(self, i: int) -> str:
        r = self.rng
        return (
            f"({i}, {_lit(r.choice(INTS))}, {_lit(r.choice(INTS))}, {_lit(r.choice(STRINGS))}, "
            f"{_lit(r.choice(ARRAYS))}::integer[], {_lit(r.choice(JARRAYS))}::jsonb, {_lit(r.choice(JOBJECTS))}::jsonb)"
        )

    def statements(self) -> List[List[str]]:
        """Each element is one atomic step: a list of statements run in one transaction
        (the last of ``["BEGIN", ..., "ROLLBACK"]`` is rolled back)."""
        r = self.rng
        steps: List[List[str]] = [
            [f"INSERT INTO t VALUES {', '.join(self._row(i) for i in range(1, 7))}"],
            [f"INSERT INTO u VALUES (1, 1, 10), (2, 2, 20), (3, NULL, 30)"],
        ]
        kinds = (
            "insert", "insert_many", "update_input", "update_other", "update_pk", "delete", "upsert", "bulk_update",
            "truncate", "u_insert", "u_update", "u_delete", "rollback", "noop_update",
        )
        for _ in range(self.length):
            k = r.choice(kinds)
            i = r.randint(1, 9)
            if k == "insert":
                steps.append([f"INSERT INTO t VALUES {self._row(10 + r.randint(0, 5000))}"])
            elif k == "insert_many":
                base = 100 + r.randint(0, 500) * 10
                steps.append([f"INSERT INTO t VALUES {', '.join(self._row(base + j) for j in range(r.randint(2, 4)))}"])
            elif k == "update_input":
                col, pool = r.choice([("ar", ARRAYS), ("ja", JARRAYS), ("jo", JOBJECTS), ("s", STRINGS), ("v", INTS)])
                cast = {"ar": "::integer[]", "ja": "::jsonb", "jo": "::jsonb"}.get(col, "")
                steps.append([f"UPDATE t SET {col} = {_lit(r.choice(pool))}{cast} WHERE id % 3 = {r.randint(0, 2)}"])
            elif k == "update_other":
                steps.append([f"UPDATE t SET g = {_lit(r.choice(INTS))} WHERE id <= {i}"])
            elif k == "update_pk":
                steps.append([f"UPDATE t SET id = id + 1000 WHERE id = {i}"])
            elif k == "delete":
                steps.append([f"DELETE FROM t WHERE id % 4 = {r.randint(0, 3)} AND id < 5000"])
            elif k == "upsert":
                steps.append([
                    f"INSERT INTO t VALUES {self._row(i)} ON CONFLICT (id) DO UPDATE SET "
                    f"ar = EXCLUDED.ar, v = EXCLUDED.v, ja = EXCLUDED.ja, s = EXCLUDED.s"
                ])
            elif k == "bulk_update":
                steps.append(["UPDATE t SET v = coalesce(v, 0) + 1"])
            elif k == "truncate":
                steps.append(["TRUNCATE t"])
            elif k == "u_insert":
                steps.append([f"INSERT INTO u VALUES ({10 + r.randint(0, 9000)}, {_lit(r.choice(INTS))}, {_lit(r.choice(INTS))})"])
            elif k == "u_update":
                steps.append([f"UPDATE u SET g = {_lit(r.choice(INTS))} WHERE id = {r.randint(1, 3)}"])
            elif k == "u_delete":
                steps.append([f"DELETE FROM u WHERE id % 2 = {r.randint(0, 1)}"])
            elif k == "noop_update":
                steps.append(["UPDATE t SET v = v"])
            else:  # a transaction that changes the call's input and is rolled back
                steps.append([
                    "BEGIN",
                    f"INSERT INTO t VALUES {self._row(20000 + r.randint(0, 9999))}",
                    f"UPDATE t SET ar = {_lit(r.choice(ARRAYS))}::integer[] WHERE id <= {i}",
                    "ROLLBACK",
                ])
        return steps


# ------------------------------------------------------------------- oracle
def _canon(v: Any) -> Tuple[str, str]:
    if isinstance(v, float):
        return ("float", v.hex())
    if isinstance(v, (bytes, bytearray, memoryview)):
        return ("bytes", bytes(v).hex())
    return (type(v).__name__, repr(v))


def _snapshot(cur: Any, sql: str) -> Tuple[List[Any], List[Any]]:
    cur.execute(sql)
    shape = [(d[0], d[1]) for d in cur.description]
    return sorted(tuple(_canon(x) for x in row) for row in cur.fetchall()), shape


def _generated_queries(count: int, base_seed: int) -> List[Tuple[int, str, set]]:
    out = []
    for i in range(count):
        g = SrfGrammar(base_seed + i)
        out.append((base_seed + i, g.query(), g.used))
    return out


def _covering_queries(candidates: int, base_seed: int, extra: int) -> List[Tuple[int, str, set]]:
    """A small set of the generated queries that together reach every
    production (greedy set cover, deterministic), plus ``extra`` more of the
    stream: the native run registers each view once and drives every DML
    statement through all of them, so its cost grows with their number."""
    pool = _generated_queries(candidates, base_seed)
    todo = set(SrfGrammar.all_productions())
    chosen: List[Tuple[int, str, set]] = []
    while todo:
        best = max(pool, key=lambda q: (len(q[2] & todo), -q[0]))
        if not best[2] & todo:
            raise AssertionError(f"productions never generated: {sorted(todo)}")
        chosen.append(best)
        todo -= best[2]
        pool = [q for q in pool if q is not best]
    return chosen + pool[:extra]


# ---------------------------------------------------------------- offline
class GrammarTests(unittest.TestCase):
    """The grammar reaches every production, and the static detection sees
    the call in every query it produces (and in none of its control forms)."""

    SEEDS = 600

    def test_every_production_is_reachable(self) -> None:
        used: set = set()
        for _, _, u in _generated_queries(self.SEEDS, 7000):
            used |= u
        self.assertEqual(SrfGrammar.all_productions() - used, set())

    def test_static_detection_sees_every_generated_query(self) -> None:
        for seed, sql, _ in _generated_queries(self.SEEDS, 7000):
            sqlglot.parse_one(sql, read="postgres")  # the grammar emits parseable SQL
            spec = parse_view_definition(f"CREATE VIEW mv AS {sql}", known_tables={"t", "u"}, dialect=Dialect.POSTGRES)
            names = set_returning_functions(spec, Dialect.POSTGRES)
            # user-defined calls need the catalog; every other query has a static name
            catalog_only = any(f in sql for f in ("srf_upto", "mixf(", "srf_table("))
            if not catalog_only:
                self.assertTrue(names, f"seed {seed}: {sql}")

    def test_scalar_forms_and_from_functions_are_not_select_list_calls(self) -> None:
        for sql in (
            "SELECT id, v * 2 AS d FROM t",
            "SELECT id, abs(v) AS d, array_length(ar, 1) AS n FROM t",
            "SELECT id, COUNT(*) AS c FROM t GROUP BY id",
            "SELECT t.id, e.x FROM t, unnest(t.ar) AS e(x)",
            "SELECT t.id, e.value FROM t CROSS JOIN LATERAL jsonb_array_elements(t.ja) AS e",
            "SELECT t.id, s.x FROM t JOIN generate_series(1, 3) AS s(x) ON s.x <= t.v",
            "SELECT t.id, (SELECT COUNT(*) FROM unnest(t.ar) AS e(x)) AS n FROM t",
            "SELECT q.id FROM (SELECT id FROM t) AS q",
        ):
            spec = parse_view_definition(f"CREATE VIEW mv AS {sql}", known_tables={"t"}, dialect=Dialect.POSTGRES)
            self.assertEqual(set_returning_functions(spec, Dialect.POSTGRES), (), sql)

    def test_qualified_and_nested_forms(self) -> None:
        for sql, expected in (
            ("SELECT id, pg_catalog.unnest(ar) AS x FROM t", ("UNNEST",)),
            ("SELECT id, (jsonb_each(jo)).key AS k FROM t", ("JSONB_EACH",)),
            ("SELECT x FROM (SELECT unnest(ar) AS x FROM t) AS q", ("UNNEST",)),
            ("WITH c AS (SELECT generate_series(1, v) AS x FROM t) SELECT * FROM c", ("GENERATE_SERIES",)),
            ("SELECT id FROM t ORDER BY unnest(ar)", ("UNNEST",)),
            ("SELECT id, (SELECT MAX(x) FROM (SELECT unnest(ar) AS x) AS z) FROM t", ("UNNEST",)),
            ("SELECT id FROM t UNION ALL SELECT generate_series(1, 2)", ("GENERATE_SERIES",)),
            ("SELECT a.id FROM t AS a, LATERAL (SELECT unnest(a.ar) AS x) AS l", ("UNNEST",)),
            # PostgreSQL 19 added these immutable set-returning range functions.
            ("SELECT id, range_minus_multi(int4range(1, 9), int4range(3, 4)) AS r FROM t", ("RANGE_MINUS_MULTI",)),
            ("SELECT id, multirange_minus_multi(int4multirange(int4range(1, 9)), int4multirange(int4range(3, 4))) AS r FROM t",
             ("MULTIRANGE_MINUS_MULTI",)),
        ):
            spec = parse_view_definition(f"CREATE VIEW mv AS {sql}", known_tables={"t"}, dialect=Dialect.POSTGRES)
            self.assertEqual(set_returning_functions(spec, Dialect.POSTGRES), expected, sql)

    def test_other_dialects_have_no_select_list_calls(self) -> None:
        spec = parse_view_definition("CREATE VIEW mv AS SELECT id, unnest(ar) AS x FROM t", known_tables={"t"}, dialect=Dialect.POSTGRES)
        for dialect in (Dialect.SQLITE, Dialect.MYSQL):
            self.assertEqual(set_returning_functions(spec, dialect), ())


class OfflineGenerationTests(unittest.TestCase):
    """Offline generation has no server to type the call's columns: the full
    refresh is chosen, and a column without a provable type is refused with a
    CAST remedy that is tested to generate."""

    SCHEMA = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER, ar INTEGER[]);"

    def _generate(self, view_sql: str) -> Any:
        return generate_materialized_view(
            parse_table_schema(self.SCHEMA, dialect="postgres"), f"CREATE VIEW mv AS {view_sql}", dialect="postgres"
        )

    def test_a_star_over_a_derived_table_is_refused_with_the_remedy(self) -> None:
        for star in ("q.*", "*"):
            with self.assertRaisesRegex(UnsupportedMaterializedViewError, r"not expanded into columns\. List the columns explicitly"):
                self._generate(f"SELECT {star} FROM (SELECT g, unnest(ar) AS x FROM t) AS q")
        plan = self._generate(
            "SELECT CAST(q.g AS integer) AS g, CAST(q.x AS integer) AS x FROM (SELECT g, unnest(ar) AS x FROM t) AS q"
        )
        self.assertEqual(plan.strategy, T3)

    def test_uncast_columns_are_refused_with_the_remedy_and_the_remedy_generates(self) -> None:
        for bad, good in (
            (
                "SELECT id, unnest(ar) AS x FROM t",
                "SELECT CAST(id AS integer) AS id, CAST(unnest(ar) AS integer) AS x FROM t",
            ),
            (
                "SELECT g, COUNT(*) AS c FROM (SELECT g, unnest(ar) AS x FROM t) AS q GROUP BY g",
                "SELECT CAST(g AS integer) AS g, COUNT(*) AS c FROM (SELECT g, unnest(ar) AS x FROM t) AS q GROUP BY g",
            ),
        ):
            with self.assertRaisesRegex(UnsupportedMaterializedViewError, r"set-returning.*CAST\(\.\.\. AS <type>\)"):
                self._generate(bad)
            plan = self._generate(good)
            self.assertEqual(plan.strategy, T3)
            self.assertEqual([d.code for d in plan.strategy_diagnostics], [SRF_CODE])
            diag = plan.strategy_diagnostics[0].message
            self.assertIn("exact result required: falling back to strategy full refresh of the original query", diag)
            self.assertIn("UNNEST", diag)
            self.assertIn(SET_RETURNING_REMEDY_SQL, diag)


# ----------------------------------------------------------------- native
@unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN not set")
class PostgresSelectListSrfTests(unittest.TestCase):
    # Views beyond the covering set and DML statements; MATVIEW_SRF_EXTRA_VIEWS / MATVIEW_SRF_DML_STEPS
    # widen a campaign (the gate keeps the cost of registering and refreshing every view per write small).
    EXTRA_VIEWS = int(os.environ.get("MATVIEW_SRF_EXTRA_VIEWS", "6"))
    DML_STEPS = int(os.environ.get("MATVIEW_SRF_DML_STEPS", "22"))

    @classmethod
    def setUpClass(cls) -> None:
        import psycopg2

        cls.conn = psycopg2.connect(os.environ["POSTGRES_DSN"])
        cls.conn.autocommit = True
        cls.schema = f"srf_{uuid.uuid4().hex[:8]}"
        cur = cls.conn.cursor()
        cur.execute(f'CREATE SCHEMA "{cls.schema}"')
        cur.execute(f'SET search_path TO "{cls.schema}", public')
        for ddl in (*TABLES, *FUNCTIONS):
            cur.execute(ddl)
        cls.mgr = MaterializedViewManager(cls.conn)

    @classmethod
    def tearDownClass(cls) -> None:
        cur = cls.conn.cursor()
        cur.execute("RESET search_path")
        cur.execute(f'DROP SCHEMA IF EXISTS "{cls.schema}" CASCADE')
        cls.conn.close()

    def _register(self, name: str, select_sql: str) -> Any:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return self.mgr.register_view(f"CREATE VIEW {name} AS {select_sql}")

    def _assert_equal(self, cur: Any, name: str, select_sql: str, context: str) -> None:
        mv_rows, mv_shape = _snapshot(cur, f"SELECT * FROM {name}")
        live_rows, live_shape = _snapshot(cur, select_sql)
        self.assertEqual(mv_shape, live_shape, f"{context}: column names or types of {name}: {select_sql}")
        self.assertEqual(mv_rows, live_rows, f"{context}: rows of {name}: {select_sql}")

    def _drive(self, views: Dict[str, str], steps: Sequence[Sequence[str]], label: str) -> None:
        cur = self.conn.cursor()
        for name, sql in views.items():
            self._assert_equal(cur, name, sql, f"{label} after registration")
        for n, step in enumerate(steps):
            for stmt in step:
                cur.execute(stmt)
            for name, sql in views.items():
                self._assert_equal(cur, name, sql, f"{label} step {n} {step}")

    def test_f15_reproduction(self) -> None:
        """The reported statements: rows lost to a derived-table unwrap, and a
        key collision on a projection of an unnested array."""
        cur = self.conn.cursor()
        cur.execute("INSERT INTO t (id, g, v, ar) VALUES (1, 1, 2, '{1,2}'), (2, 1, 0, '{}')")
        views = {
            "f15_count": "SELECT g, COUNT(*) AS c FROM (SELECT g, unnest(ar) AS x FROM t) q GROUP BY g",
            "f15_pk": "SELECT id, unnest(ar) AS x FROM t",
            "f15_series": "SELECT id, generate_series(1, v) AS s FROM t",
        }
        for name, sql in views.items():
            plan = self._register(name, sql)
            self.assertEqual(plan.strategy, T3, name)
            self.assertEqual([d.code for d in plan.strategy_diagnostics], [SRF_CODE], name)
        self._drive(
            views,
            [
                ["UPDATE t SET ar = '{5,5,6}' WHERE id = 1"],
                ["DELETE FROM t WHERE id = 2"],
                ["INSERT INTO t (id, g, v, ar) VALUES (1000, 1, 3, '{1,2}') ON CONFLICT (id) DO UPDATE SET ar = EXCLUDED.ar"],
            ],
            "f15",
        )
        cur.execute("DELETE FROM t")

    def test_generated_views_equal_the_live_view_under_random_dml(self) -> None:
        views: Dict[str, str] = {}
        seen_strategies: List[Tuple[Any, List[str]]] = []
        for i, (seed, sql, _used) in enumerate(_covering_queries(600, 7000, self.EXTRA_VIEWS)):
            name = f"g{i}"
            try:
                plan = self._register(name, sql)
            except Exception as exc:  # report the seed: the query is the reproduction
                self.fail(f"seed {seed}: registering {sql!r} raised {type(exc).__name__}: {exc}")
            seen_strategies.append((plan.strategy, [d.code for d in plan.strategy_diagnostics]))
            views[name] = sql
            self.assertEqual(plan.strategy, T3, f"seed {seed}: {sql}")
            self.assertIn(SRF_CODE, [d.code for d in plan.strategy_diagnostics], f"seed {seed}: {sql}")
        steps = DmlScript(20261206, self.DML_STEPS).statements()
        self._drive(views, steps, "generated")
        cur = self.conn.cursor()
        cur.execute("DELETE FROM t; DELETE FROM u")
        # no stored plan drifted from what registration produced (the catalog step runs on both paths)
        drift = self.mgr.check_schema_drift()
        self.assertEqual({k: v for k, v in drift.items() if k in views and v != "ok"}, {})
        for name in views:
            self.mgr.drop_view(name)

    def test_catalog_classifies_user_functions(self) -> None:
        """Set-returning user functions are found through pg_proc.proretset;
        the scalar overload of a name and an ordinary scalar function are not."""
        cur = self.conn.cursor()
        cur.execute("INSERT INTO t (id, g, v, ar) VALUES (1, 1, 2, '{1}'), (2, 2, 3, '{}')")
        cases = {
            "c_setof": ("SELECT id, srf_upto(v) AS x FROM t", True),
            "c_qualified": (f'SELECT id, "{self.schema}".srf_upto(v) AS x FROM t', True),
            "c_table": ("SELECT id, (srf_table(v)).a AS x FROM t", True),
            "c_overload_set": ("SELECT id, mixf(g, v) AS x FROM t", True),
            "c_overload_scalar": ("SELECT id, mixf(v) AS x FROM t", False),
            "c_scalar": ("SELECT id, scalar_twice(v) AS x FROM t", False),
            "c_derived": ("SELECT g, COUNT(*) AS n FROM (SELECT g, srf_upto(v) AS x FROM t) AS q GROUP BY g", True),
            # the call is in the second arm only: the arm is its own view spec, classified on its own
            "c_second_arm": ("SELECT id, v AS x FROM t UNION ALL SELECT id, srf_upto(v) AS x FROM t", True),
        }
        views = {}
        for name, (sql, is_srf) in cases.items():
            plan = self._register(name, sql)
            codes = [d.code for d in plan.strategy_diagnostics]
            self.assertEqual(SRF_CODE in codes, is_srf, f"{name}: {codes}")
            if not is_srf:
                self.assertNotEqual(plan.strategy, T3, name)
            views[name] = sql
        self._drive(
            views,
            [
                ["UPDATE t SET v = 4 WHERE id = 1"],
                ["INSERT INTO t (id, g, v) VALUES (3, 1, 0), (4, 1, 2)"],
                ["DELETE FROM t WHERE id = 2"],
                ["BEGIN", "UPDATE t SET v = 9", "ROLLBACK"],
            ],
            "catalog",
        )
        cur.execute("DELETE FROM t")
        for name in views:
            self.mgr.drop_view(name)

    def test_remedy_registers_incrementally_and_matches(self) -> None:
        """The diagnostic's remedy: one row per element in a table of its own, aggregated over a join."""
        cur = self.conn.cursor()
        cur.execute("CREATE TABLE elements (id INTEGER PRIMARY KEY, t_id INTEGER NOT NULL, x INTEGER)")
        sql = SET_RETURNING_REMEDY_SQL
        plan = self._register("remedy", sql)
        self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
        self._drive(
            {"remedy": sql},
            [
                ["INSERT INTO t (id, g, v) VALUES (1, 1, 1), (2, 1, 1), (3, 2, 1)"],
                ["INSERT INTO elements VALUES (1, 1, 5), (2, 1, 5), (3, 2, 6)"],
                ["DELETE FROM elements WHERE id = 1"],
                ["DELETE FROM t WHERE id = 2"],
            ],
            "remedy",
        )
        cur.execute("DELETE FROM t")
        self.mgr.drop_view("remedy")
        cur.execute("DROP TABLE elements")

    def test_the_static_list_covers_the_catalog(self) -> None:
        """Every IMMUTABLE pg_catalog set-returning function of this server is
        listed (offline generation relies on the list), and every listed name is
        set-returning here (a name that exists but is not would over-refresh)."""
        cur = self.conn.cursor()
        cur.execute(
            "SELECT DISTINCT lower(proname) FROM pg_catalog.pg_proc "
            "WHERE proretset AND provolatile = 'i' AND pronamespace = 'pg_catalog'::regnamespace"
        )
        immutable_srfs = {r[0] for r in cur.fetchall()}
        self.assertEqual(immutable_srfs - PG_SET_RETURNING_BUILTINS, set())
        cur.execute(
            "SELECT DISTINCT lower(proname) FROM pg_catalog.pg_proc "
            "WHERE lower(proname) = ANY(%s) AND NOT proretset AND pronamespace = 'pg_catalog'::regnamespace",
            (sorted(PG_SET_RETURNING_BUILTINS),),
        )
        self.assertEqual([r[0] for r in cur.fetchall()], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)

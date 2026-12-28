#!/usr/bin/env python3
"""Function names the SQL text cannot classify: engine-catalog classification.

Bug (pre-existing): ``SELECT my_agg(x) FROM t`` with a user-defined aggregate
parsed as a per-row scalar call and was maintained as a projection (SQLite:
one row per base row instead of one row; PostgreSQL: ``my_agg(g)`` next to
``COUNT(*)`` in a grouped view failed or was folded as a group key). Unknown
scalar functions were stored as TEXT (PostgreSQL returned '8' for 8).

Contract (matview.native_functions): at registration every call that sqlglot
does not model and that is not a known built-in aggregate is classified
through the engine catalog. Aggregates route like other aggregates without an
algebraic rule (full refresh, or group-scoped recompute with a total
aggregate-level ORDER BY); scalar functions keep their maintenance and get
their native result type (SQLite: no affinity). A name the engine cannot
classify is refused with a message that names it -- never guessed.

Oracle: the original SELECT on the same native state, exact multiset of
(type, repr) values plus the column type codes (PostgreSQL OIDs, MySQL
protocol codes), after population and after insert / delete / group move /
rolled-back DML.
"""

from __future__ import annotations

import contextlib
import os
import random
import sqlite3
import struct
import tempfile
import time
import unittest
import uuid
import warnings
from typing import Any, Callable, Iterator, List, Optional, Sequence, Tuple

from matview.diagnostics import NOTE_LEAD, SQLITE_APPLICATION_FUNCTION, DiagnosticSeverity
from matview.engines import Dialect, parse_engine_version
from matview.nondeterminism import (
    SQLITE_KEYWORD_GUARD, copies_timestamps_only, first_nondeterministic_use, first_zone_dependent_timestamp_use,
)
from matview_sync import (
    EngineLimitationError,
    MaintenanceStrategy,
    MaterializedViewManager,
    UnsupportedMaterializedViewError,
    detect_engine_version,
    generate_materialized_view,
)
from matview.sql_frontend import parse_table_schema
from test_matview_sync import engine_independent

T1 = MaintenanceStrategy.ALGEBRAIC_DELTA
T2 = MaintenanceStrategy.GROUP_SCOPED_DELTA
T3 = MaintenanceStrategy.ATOMIC_QUERY_SYNC


def _canon(v: Any) -> Tuple[str, str]:
    return ("float", v.hex()) if isinstance(v, float) else (type(v).__name__, repr(v))


def _snap(cur: Any, sql: str) -> Tuple[List[Any], List[Any]]:
    cur.execute(sql)
    types = [d[1] for d in cur.description]
    return sorted(tuple(_canon(x) for x in r) for r in cur.fetchall()), types


def _decimal_meta(description: Any) -> List[Any]:
    """Result scale of every column and precision of every DECIMAL column (the
    protocol type code alone does not distinguish DECIMAL(5,0) from DECIMAL(35,0))."""
    return [(d[0], d[4] if d[1] in (0, 246) else None, d[5]) for d in description]


def _drive(
    test: unittest.TestCase,
    engine: str,
    conn: Any,
    register: Callable[[str], Any],
    views: Sequence[Tuple[str, str, MaintenanceStrategy]],
    ph: str = "%s",
) -> None:
    cur = conn.cursor()
    rows = [(1, 1, 1), (2, 1, 2), (3, 2, 5), (4, None, 3), (5, 2, None)]
    cur.executemany(f"INSERT INTO t (id, g, v) VALUES ({ph}, {ph}, {ph})", rows)
    conn.commit()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        plan = register(";\n".join(f"CREATE VIEW {n} AS {sql}" for n, sql, _ in views))
    for (name, _sql, expected), sub in zip(views, list(plan.sub_plans) or [plan]):
        test.assertEqual(sub.strategy, expected, f"[{engine}] {name}")
        if expected != T1 and " OVER " not in _sql.upper() and "(SELECT" not in _sql.upper():  # the routing fallback is announced
            test.assertTrue(
                any(d.message.startswith("exact result required: falling back to strategy") for d in sub.strategy_diagnostics),
                f"[{engine}] {name}: {sub.strategy_diagnostics!r}",
            )
    conn.commit()

    def compare(context: str) -> None:
        c = conn.cursor()
        for name, sql, _ in views:
            mv, mv_t = _snap(c, f"SELECT * FROM {name}")
            live, live_t = _snap(c, sql)
            test.assertEqual(mv, live, f"[{engine}] {name} after {context}")
            if engine != "sqlite":
                test.assertEqual(mv_t, live_t, f"[{engine}] {name} result types after {context}")
        conn.commit()

    compare("initial population")
    steps = [
        (f"INSERT INTO t (id, g, v) VALUES ({ph}, {ph}, {ph})", (6, 1, 10)),
        (f"DELETE FROM t WHERE id = {ph}", (3,)),
        (f"UPDATE t SET g = {ph} WHERE id = 1", (2,)),
        (f"UPDATE t SET v = NULL WHERE g IS NULL AND id = {ph}", (4,)),
    ]
    for sql, params in steps:
        cur = conn.cursor()
        cur.execute(sql, params)
        conn.commit()
        compare(sql)
    cur = conn.cursor()
    cur.execute(f"DELETE FROM t WHERE id = {ph}", (2,))
    conn.rollback()
    compare("rollback")


class SqliteTests(unittest.TestCase):
    def _conn(self, d: str) -> sqlite3.Connection:
        conn = sqlite3.connect(os.path.join(d, "db.sqlite"))

        class PySum:
            def __init__(self) -> None:
                self.total = 0

            def step(self, value: Any) -> None:
                self.total += value or 0

            def finalize(self) -> int:
                return self.total

        conn.create_aggregate("py_sum", 1, PySum)  # pyright: ignore[reportArgumentType]  # sqlite3 aggregate protocol

        class PyWinSum(PySum):
            def value(self) -> int:
                return self.total

            def inverse(self, value: Any) -> None:
                self.total -= value or 0

        # Registered as an aggregate window function: PRAGMA function_list type 'w'.
        conn.create_window_function("py_wsum", 1, PyWinSum)  # pyright: ignore[reportArgumentType]  # sqlite3 window protocol
        conn.create_function("py_twice", 1, lambda x: None if x is None else 2 * x, deterministic=True)
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER)")
        conn.commit()
        return conn

    def test_postgres_only_aggregate_name_can_be_a_sqlite_scalar(self) -> None:
        # RANGE_AGG is a PostgreSQL built-in aggregate, not a SQLite one.
        # A SQLite application may register that spelling as an ordinary
        # scalar; the SQL-text classifier must defer to the SQLite catalog.
        with tempfile.TemporaryDirectory() as d:
            conn = self._conn(d)
            conn.create_function("range_agg", 1, lambda value: value, deterministic=True)
            try:
                conn.executemany("INSERT INTO t VALUES (?, ?, ?)", [(1, 1, 7), (2, 1, 9)])
                conn.commit()
                mgr = MaterializedViewManager(conn)
                sql = "SELECT id, range_agg(v) AS a FROM t"
                plan = mgr.register_view(f"CREATE VIEW v_range_scalar AS {sql}")
                self.assertEqual(plan.strategy, T1)
                self.assertEqual(conn.execute("SELECT * FROM v_range_scalar ORDER BY id").fetchall(),
                                 conn.execute(sql + " ORDER BY id").fetchall())
                conn.execute("UPDATE t SET v = 11 WHERE id = 2")
                conn.commit()
                self.assertEqual(conn.execute("SELECT * FROM v_range_scalar ORDER BY id").fetchall(),
                                 conn.execute(sql + " ORDER BY id").fetchall())
            finally:
                conn.close()

    def test_catalog_classified_aggregates_and_scalars(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            conn = self._conn(d)
            try:
                mgr = MaterializedViewManager(conn)
                _drive(
                    self, "sqlite", conn, mgr.register_view,
                    [
                        ("v_ungrouped", "SELECT py_sum(v) AS a FROM t", T3),
                        ("v_key_arg", "SELECT g, COUNT(*) AS n, py_sum(g) AS a FROM t GROUP BY g", T3),
                        ("v_scalar", "SELECT id, py_twice(v) AS a FROM t", T1),
                        ("v_window_agg", "SELECT py_wsum(v) AS a FROM t", T3),
                        ("v_cte", "WITH x AS (SELECT * FROM t) SELECT py_sum(v) AS a FROM x", T3),
                    ],
                    ph="?",
                )
                # The scalar result keeps its storage class (INTEGER, not TEXT).
                self.assertEqual(conn.execute("SELECT typeof(a) FROM v_scalar WHERE a IS NOT NULL LIMIT 1").fetchone(), ("integer",))
            finally:
                conn.close()

    def test_application_overrides_of_built_ins(self) -> None:
        # create_aggregate/create_function reusing a built-in name override
        # it (PRAGMA function_list lists both): never maintained as the
        # built-in. hex() becomes an aggregate (unmodelled name: catalog says
        # aggregate); lower/abs/max are modelled by sqlglot, so the override
        # forces the exact full refresh.
        with tempfile.TemporaryDirectory() as d:
            conn = self._conn(d)

            class Total:
                def __init__(self) -> None:
                    self.total = 0

                def step(self, value: Any) -> None:
                    self.total += value or 0

                def finalize(self) -> int:
                    return self.total

            conn.create_aggregate("hex", 1, Total)  # pyright: ignore[reportArgumentType]  # sqlite3 aggregate protocol
            conn.create_aggregate("max", 1, Total)  # pyright: ignore[reportArgumentType]  # sqlite3 aggregate protocol
            conn.create_function("lower", 1, lambda x: None if x is None else -x, deterministic=True)
            conn.create_function("abs", 1, lambda x: 7, deterministic=True)
            try:
                mgr = MaterializedViewManager(conn)
                _drive(
                    self, "sqlite", conn, mgr.register_view,
                    [
                        ("o_hex", "SELECT hex(v) AS a FROM t", T3),
                        ("o_max", "SELECT g, max(v) AS m FROM t GROUP BY g", T3),
                        ("o_lower", "SELECT id, lower(v) AS a FROM t", T3),
                        ("o_abs", "SELECT id, abs(v) AS a FROM t", T3),
                        # an aggregate inside a scalar subquery stays the
                        # subquery's: the outer view is a per-row projection
                        ("o_subq", "SELECT id, (SELECT hex(i.v) FROM t AS i WHERE i.id = t.id) AS a FROM t", T3),
                    ],
                    ph="?",
                )
            finally:
                conn.close()

    def test_unclassifiable_name_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            conn = self._conn(d)
            try:
                mgr = MaterializedViewManager(conn)
                with self.assertRaisesRegex(UnsupportedMaterializedViewError, r"cannot tell whether NOPE is an aggregate"):
                    mgr.register_view("CREATE VIEW v_nope AS SELECT g, nope(v) AS a FROM t GROUP BY g")
                self.assertEqual(conn.execute("SELECT count(*) FROM sqlite_master WHERE name LIKE '%v_nope%'").fetchone(), (0,))
            finally:
                conn.close()


@engine_independent
class SqliteNondeterministicCallTests(unittest.TestCase):
    """SQLite calls that answer from the calling connection, the clock or the
    random generator cannot be maintained: every spelling is refused wherever it
    is written, and look-alikes keep matching the live view."""

    CALLS = (
        "changes()", "total_changes()", "last_insert_rowid()", '"changes"()', "CHANGES ()",
        "random()", "[random]()", "randomblob(2)",
        "date()", "time('NOW')", "datetime('now', '+1 day')", "julianday()", "unixepoch('now')",
        "strftime('%s')", "strftime('%s', 'now')", "timediff('now', v)", "timediff(v, 'NOW')",
        "unixepoch('subsec')", "julianday('SubSecond')", "strftime('%s', 'subsec')",
        "date(('now'))", "datetime(((+'now')) COLLATE nocase)", 'date("NOW")', "time(x'6e6f77')", "date(X'4E4F57')",
    )
    POSITIONS = (
        "SELECT id, {c} AS a FROM t",
        "SELECT id FROM t WHERE v IS NOT {c}",
        "SELECT id, (SELECT MAX({c}) FROM t) AS a FROM t",
        "WITH c AS (SELECT id, {c} AS a FROM t) SELECT * FROM c",
        "SELECT id FROM t UNION ALL SELECT {c} FROM t",
        "SELECT t.id FROM t, json_each(json_array({c})) AS j",
        "SELECT * FROM pv_state",
    )

    def _conn(self, call: str = "1") -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER, changes INTEGER) STRICT")
        conn.execute(f"CREATE VIEW pv_state AS SELECT id, {call} AS a FROM t")
        conn.execute('CREATE TABLE w (k INTEGER PRIMARY KEY, "now" INTEGER) STRICT')
        conn.execute("INSERT INTO t VALUES (1, 0, 5), (2, 86400, NULL)")
        conn.commit()
        return conn

    def test_calls_are_refused_in_every_position(self) -> None:
        for i, call in enumerate(self.CALLS):
            conn = self._conn(call)
            try:
                for j, position in enumerate(self.POSITIONS):
                    sql = position.format(c=call)
                    with self.subTest(sql=sql, call=call):
                        with self.assertRaisesRegex(EngineLimitationError, "NONDETERMINISTIC_EXPR"):
                            MaterializedViewManager(conn).register_view(f"CREATE VIEW mv_{i}_{j} AS {sql}")
                        conn.rollback()
                self.assertEqual(conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall(), [])
            finally:
                conn.close()

    def test_lookalikes_match_the_live_view(self) -> None:
        views = (
            "SELECT id, date(v, 'unixepoch') AS d, time(v) AS tm, strftime('%Y', v, 'unixepoch') AS y FROM t",
            "SELECT id, datetime(v, 'unixepoch') AS d, julianday(v) AS j, changes FROM t",
            "SELECT id, datetime(v, 'unixepoch', 'subsec') AS d, date(v || ' ') AS e, strftime('now', v) AS f FROM t",
            "SELECT id, 'changes() now' AS s FROM t",
            """SELECT id, date("v", 'unixepoch') AS d, date(x'323032362d30312d3031') AS e FROM t""",
            """SELECT k, date(w."now", 'unixepoch') AS d FROM w""",
            "WITH changes(a) AS (SELECT v FROM t) SELECT a FROM changes",
        )
        conn = self._conn()
        try:
            manager = MaterializedViewManager(conn)
            conn.execute("INSERT INTO w VALUES (1, 86400)")
            conn.commit()
            for i, sql in enumerate(views):
                manager.register_view(f"CREATE VIEW mv{i} AS {sql}")

            def compare() -> None:
                for i, sql in enumerate(views):
                    self.assertEqual(
                        sorted(map(repr, conn.execute(f"SELECT * FROM mv{i}"))), sorted(map(repr, conn.execute(sql))), sql
                    )

            compare()
            conn.execute("INSERT INTO t VALUES (3, 172800, 1)")
            conn.execute("DELETE FROM t WHERE id = 1")
            conn.execute("INSERT INTO w VALUES (2, 0)")
            conn.execute('UPDATE w SET "now" = 172800 WHERE k = 1')
            conn.commit()
            compare()
        finally:
            conn.close()

    def test_connection_state_remedy_registers_and_matches(self) -> None:
        conn = self._conn()
        try:
            with self.assertRaisesRegex(EngineLimitationError, "store the value in a column of the base table"):
                MaterializedViewManager(conn).register_view("CREATE VIEW mv AS SELECT id, changes() AS a FROM t")
            conn.rollback()
            sql = "SELECT id, changes AS a FROM t"
            MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {sql}")
            conn.execute("UPDATE t SET v = v + 1")
            conn.execute("INSERT INTO t VALUES (3, 1, changes())")
            conn.commit()
            self.assertEqual(sorted(map(repr, conn.execute("SELECT * FROM mv"))), sorted(map(repr, conn.execute(sql))))
        finally:
            conn.close()


@engine_independent
class SqliteApplicationFunctionDeterminismTests(unittest.TestCase):
    """A call the engine does not report as deterministic (PRAGMA function_list
    lacks SQLITE_DETERMINISTIC) answers differently at every read of the live
    view, so no stored value can equal it: refused wherever it is written.
    A function registered ``deterministic=True`` keeps its cheap maintenance
    and the materialized view equals the live view (the oracle)."""

    # {c} is the call under test; every position is a place a call can change the result.
    POSITIONS = (
        "SELECT id, {c} AS a FROM t",
        "SELECT id FROM t WHERE {c} IS NOT NULL",
        "SELECT id, (SELECT MAX({c}) FROM t) AS a FROM t",
        "WITH c AS (SELECT id, {c} AS a FROM t) SELECT * FROM c",
        "SELECT g, COUNT(*) AS n FROM t GROUP BY {c}",
        "SELECT g, COUNT(*) AS n FROM t GROUP BY g HAVING MAX({c}) IS NOT NULL",
        "SELECT x.id FROM t AS x JOIN (SELECT 1 AS one) AS y ON {c} IS NOT NULL",
        "SELECT id FROM t UNION ALL SELECT {c} FROM t",
        "SELECT id FROM t ORDER BY {c}",
    )
    # Positions the deterministic function must keep registering in (the rest may be refused for other reasons).
    MAINTAINED = POSITIONS[:4]

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER) STRICT")
        conn.executemany("INSERT INTO t VALUES (?, ?, ?)", [(1, 1, 10), (2, 1, 20), (3, 2, None)])
        conn.commit()
        return conn

    def _registers(self, manager: MaterializedViewManager, name: str, sql: str) -> Any:
        """Register ``sql``; a refusal fails the test by assertion."""
        try:
            return manager.register_view(f"CREATE VIEW {name} AS {sql}")
        except EngineLimitationError as refusal:
            self.fail(f"{sql} was refused: {refusal}")

    @staticmethod
    def _objects(conn: sqlite3.Connection) -> List[Any]:
        return conn.execute("SELECT type, name FROM sqlite_master WHERE name LIKE '%mv%'").fetchall()

    def test_a_function_not_registered_deterministic_is_refused_in_every_position(self) -> None:
        conn = self._conn()
        counter = iter(range(10**6))
        conn.create_function("nxt", 0, lambda: next(counter))
        conn.create_function("twice", 1, lambda x: None if x is None else 2 * x)
        try:
            for call in ("nxt()", "twice(v)", 'NXT ( )', '"nxt"()'):
                for j, position in enumerate(self.POSITIONS):
                    sql = position.format(c=call)
                    with self.subTest(sql=sql):
                        with self.assertRaisesRegex(EngineLimitationError, "NONDETERMINISTIC_EXPR"):
                            MaterializedViewManager(conn).register_view(f"CREATE VIEW mv_{j} AS {sql}")
                        conn.rollback()
                        self.assertEqual(self._objects(conn), [])
        finally:
            conn.close()

    def test_a_deterministic_function_is_maintained_and_equals_the_live_view(self) -> None:
        conn = self._conn()
        conn.create_function("twice", 1, lambda x: None if x is None else 2 * x, deterministic=True)
        try:
            manager = MaterializedViewManager(conn)
            sqls = [position.format(c="twice(v)") for position in self.MAINTAINED]
            plans = [self._registers(manager, f"mv_{i}", sql) for i, sql in enumerate(sqls)]
            self.assertEqual(plans[0].strategy, T1)

            def compare(context: str) -> None:
                for i, sql in enumerate(sqls):
                    self.assertEqual(
                        sorted(map(repr, conn.execute(f"SELECT * FROM mv_{i}"))), sorted(map(repr, conn.execute(sql))),
                        f"{sql} after {context}",
                    )

            compare("registration")
            for step in (
                "INSERT INTO t VALUES (4, 3, 7)", "UPDATE t SET v = v + 1 WHERE id = 1", "DELETE FROM t WHERE id = 2",
                "UPDATE t SET v = NULL WHERE id = 4",
            ):
                conn.execute(step)
                conn.commit()
                compare(step)
        finally:
            conn.close()

    def test_the_arity_the_engine_would_pick_decides(self) -> None:
        conn = self._conn()
        counter = iter(range(10**6))
        conn.create_function("f", 0, lambda: next(counter))  # f() varies ...
        conn.create_function("f", 1, lambda x: x, deterministic=True)  # ... f(x) does not
        conn.create_function("g", -1, lambda *a: next(counter))  # a variadic g varies ...
        conn.create_function("g", 2, lambda a, b: a, deterministic=True)  # ... but g(a, b) is the exact arity
        try:
            manager = MaterializedViewManager(conn)
            for i, sql in enumerate(("SELECT id, f(v) AS a FROM t", "SELECT id, g(v, v) AS a FROM t")):
                self._registers(manager, f"mv_{i}", sql)
            for sql in ("SELECT id, f() AS a FROM t", "SELECT id, g(v) AS a FROM t"):
                with self.assertRaisesRegex(EngineLimitationError, "NONDETERMINISTIC_EXPR"):
                    manager.register_view(f"CREATE VIEW mv_x AS {sql}")
                conn.rollback()
        finally:
            conn.close()

    def _notes(self, plan: Any) -> List[Any]:
        return [d for d in plan.strategy_diagnostics if d.code == SQLITE_APPLICATION_FUNCTION]

    def test_every_writer_connection_must_define_the_application_functions_a_view_calls(self) -> None:
        # The maintenance triggers call the function in the writer's statement: a connection without it fails
        # every write to the source table, one with another definition stores other values (announced, not hidden).
        conn = self._conn()
        conn.create_function("twice", 1, lambda x: None if x is None else 2 * x, deterministic=True)
        try:
            manager = MaterializedViewManager(conn)
            for i, position in enumerate(self.MAINTAINED):
                with self.subTest(position=position):
                    plan = self._registers(manager, f"mv_{i}", position.format(c="TWICE(v)"))
                    notes = self._notes(plan)
                    self.assertEqual(len(notes), 1, plan.strategy_diagnostics)
                    note = notes[0]
                    self.assertEqual(note.severity, DiagnosticSeverity.NOTE)
                    self.assertTrue(note.message.startswith(NOTE_LEAD), note.message)
                    self.assertIn("every connection that writes", note.message)
                    self.assertEqual(list(note.details["functions"]), ["twice"])
                    self.assertEqual(note.expressions, ("twice",))
                    self.assertEqual({k: list(v) for k, v in note.details["kinds"].items()}, {"twice": ["scalar"]})
                    recommended = plan.diagnostics.details["recommendations"]
                    self.assertIn(SQLITE_APPLICATION_FUNCTION, [r["code"] for r in recommended])
        finally:
            conn.close()

    def test_a_classified_spec_compiled_offline_with_indexes_keeps_its_application_functions(self) -> None:
        from matview.native_functions import with_sqlite_function_classes
        from matview.sql_frontend import parse_view_definition

        conn = self._conn()
        conn.create_function("twice", 1, lambda x: None if x is None else 2 * x, deterministic=True)
        try:
            spec = with_sqlite_function_classes(
                conn,
                parse_view_definition(
                    "CREATE VIEW mv AS SELECT id, twice(v) AS d FROM t", known_tables={"t"}, dialect=Dialect.SQLITE
                ),
            )
            schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER) STRICT;"
            plan = generate_materialized_view(schema, spec, dialect="sqlite", indexes=["d"])
            self.assertEqual(len(self._notes(plan)), 1, plan.strategy_diagnostics)
        finally:
            conn.close()

    def test_the_remedy_names_the_registration_call_of_each_kind_of_function(self) -> None:
        class Total:
            def __init__(self) -> None:
                self.total = 0

            def step(self, x: Any) -> None:
                self.total += x or 0

            def finalize(self) -> int:
                return self.total

        conn = self._conn()
        conn.create_function("twice", 1, lambda x: None if x is None else 2 * x, deterministic=True)
        conn.create_aggregate("myagg", 1, Total)
        try:
            manager = MaterializedViewManager(conn)
            scalar = self._notes(self._registers(manager, "mv_s", "SELECT id, twice(v) AS d FROM t"))[0].message
            aggregate = self._notes(self._registers(manager, "mv_a", "SELECT g, myagg(v) AS a FROM t GROUP BY g"))[0].message
            both = self._notes(
                self._registers(manager, "mv_b", "SELECT g, myagg(twice(v)) AS a FROM t GROUP BY g")
            )[0]
        finally:
            conn.close()
        self.assertIn("create_function(name, narg, func, deterministic=True) for the scalar function twice", scalar)
        self.assertNotIn("create_aggregate", scalar)
        self.assertIn("create_aggregate(name, narg, aggregate_class) for the aggregate function myagg", aggregate)
        self.assertNotIn("create_function", aggregate)
        self.assertEqual({k: list(v) for k, v in both.details["kinds"].items()}, {"myagg": ["aggregate"], "twice": ["scalar"]})
        for message in (scalar, aggregate, both.message):
            # The engine cannot tell an application function from a loaded extension's: both remedies are given.
            self.assertIn("load that extension on every writer connection", message)
        self.assertIn("for the scalar function twice", both.message)
        self.assertIn("for the aggregate function myagg", both.message)

    def test_a_view_over_built_in_functions_only_announces_nothing(self) -> None:
        conn = self._conn()
        conn.create_function("twice", 1, lambda x: None if x is None else 2 * x, deterministic=True)
        try:
            plan = self._registers(MaterializedViewManager(conn), "mv", "SELECT id, upper(g) AS a, abs(v) AS b FROM t")
            self.assertEqual(self._notes(plan), [])
        finally:
            conn.close()

    def test_a_writer_that_lacks_the_function_fails_every_write(self) -> None:
        # The premise of the announcement, on a file database with a second connection.
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "db.sqlite")
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER) STRICT")
            conn.create_function("twice", 1, lambda x: None if x is None else 2 * x, deterministic=True)
            writer = sqlite3.connect(path)
            try:
                plan = MaterializedViewManager(conn).register_view("CREATE VIEW mv AS SELECT id, twice(v) AS d FROM t")
                self.assertEqual(len(self._notes(plan)), 1)
                with self.assertRaisesRegex(sqlite3.OperationalError, "no such function: twice"):
                    writer.execute("INSERT INTO t VALUES (1, 5)")
            finally:
                writer.close()
                conn.close()

    def test_an_application_function_shadowing_a_built_in_is_judged_by_its_own_flag(self) -> None:
        # trim(x) is parsed by sqlglot with a syntax of its own: the call is still the one SQLite resolves by name.
        for name, narg, call in (
            ("lower", 1, "lower(v)"), ("abs", 1, "abs(v)"), ("coalesce", -1, "coalesce(v, 0)"), ("trim", 1, "trim(v)"),
        ):
            conn = self._conn()
            conn.create_function(name, narg, lambda *x: 7)
            try:
                with self.subTest(name=name):
                    with self.assertRaisesRegex(EngineLimitationError, "NONDETERMINISTIC_EXPR"):
                        MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS SELECT id, {call} AS a FROM t")
            finally:
                conn.close()

    def test_a_deterministic_application_function_replaces_a_non_deterministic_built_in(self) -> None:
        # sqlite_source_id() is not deterministic; an application sqlite_source_id() registered deterministic is
        # what SQLite runs (application functions are searched first), and what the live view is compared with.
        conn = self._conn()
        try:
            manager = MaterializedViewManager(conn)
            sql = "SELECT id, sqlite_source_id() AS a FROM t"
            with self.assertRaisesRegex(EngineLimitationError, "NONDETERMINISTIC_EXPR"):
                manager.register_view(f"CREATE VIEW mv_a AS {sql}")
            conn.rollback()
            conn.create_function("sqlite_source_id", 0, lambda: "pinned", deterministic=True)
            self._registers(manager, "mv_a", sql)
            conn.execute("INSERT INTO t VALUES (4, 3, 7)")
            conn.commit()
            self.assertEqual(sorted(conn.execute("SELECT * FROM mv_a")), sorted(conn.execute(sql)))
        finally:
            conn.close()

    # Operators SQLite evaluates by calling the application-overridable function of that name.
    OPERATORS = (
        ("like", 2, "g LIKE 'a%'"), ("like", 2, "g NOT LIKE 'a%'"),
        ("glob", 2, "g GLOB 'a*'"), ("regexp", 2, "g REGEXP 'a'"), ("regexp", 2, "g NOT REGEXP 'a'"),
        ("match", 2, "g MATCH 'a'"), ("->", 2, "g -> '$.a'"), ("->>", 2, "g ->> '$.a'"),
    )

    def test_operators_that_call_an_application_function_are_judged_by_its_flag(self) -> None:
        for name, narg, expr in self.OPERATORS:
            for deterministic in (False, True):
                conn = self._conn()
                conn.create_function(name, narg, lambda *a: 1, deterministic=deterministic)
                try:
                    sql = f"SELECT id, {expr} AS a FROM t"
                    with self.subTest(expr=expr, deterministic=deterministic):
                        manager = MaterializedViewManager(conn)
                        if deterministic:
                            self._registers(manager, "mv_op", sql)
                            self.assertEqual(sorted(conn.execute("SELECT * FROM mv_op")), sorted(conn.execute(sql)))
                        else:
                            with self.assertRaisesRegex(EngineLimitationError, "NONDETERMINISTIC_EXPR"):
                                manager.register_view(f"CREATE VIEW mv_op AS {sql}")
                finally:
                    conn.close()

    def test_the_escape_clause_makes_like_a_three_argument_call(self) -> None:
        # Judged on the spec alone: whether the engine's binder accepts a like/3 override depends on its version
        # (3.46 rejects the view, 3.53 binds it and the live view then calls the override).
        from matview.native_functions import sqlite_nondeterministic_calls
        from matview.sql_frontend import parse_view_definition

        conn = self._conn()
        conn.create_function("like", 3, lambda *a: 1)  # like/3 varies, the built-in like/2 does not
        try:
            for expr, flagged in (
                ("g LIKE 'a%' ESCAPE '!'", True), ("g NOT LIKE 'a%' ESCAPE '!'", True),
                ("NOT (g LIKE 'a%' ESCAPE '!')", True), ("g LIKE 'a%'", False), ("g NOT LIKE 'a%'", False),
            ):
                with self.subTest(expr=expr):
                    spec = parse_view_definition(
                        f"CREATE VIEW mv AS SELECT id, {expr} AS a FROM t", known_tables={"t"}, dialect=Dialect.SQLITE
                    )
                    self.assertEqual(bool(sqlite_nondeterministic_calls(conn, spec)), flagged)
        finally:
            conn.close()

    def test_a_script_of_views_is_refused_for_the_view_that_varies(self) -> None:
        conn = self._conn()
        counter = iter(range(10**6))
        conn.create_function("nxt", 0, lambda: next(counter))
        try:
            with self.assertRaisesRegex(EngineLimitationError, r"'mv_b'.*NONDETERMINISTIC_EXPR|NONDETERMINISTIC_EXPR.*nxt\(\)"):
                MaterializedViewManager(conn).register_view(
                    "CREATE VIEW mv_a AS SELECT id FROM t; CREATE VIEW mv_b AS SELECT id, nxt() AS a FROM t"
                )
        finally:
            conn.close()

    def test_a_call_is_resolved_by_the_name_and_count_as_written(self) -> None:
        # sqlglot renames char() to CHR and string_agg() to GROUP_CONCAT, models trim(x) apart from trim(x, y),
        # and CAST is syntax: none of that is what SQLite runs.
        for name, narg, call, refused in (
            ("char", -1, "char(v)", True), ("string_agg", 2, "string_agg(g, ',')", True), ("trim", 1, "trim(g)", True),
            ("chr", -1, "char(v)", False), ("cast", 1, "CAST(v AS TEXT)", False), ("trim", 3, "trim(g)", False),
            ("trim", 2, "trim(g)", False),
        ):
            conn = self._conn()
            conn.create_function(name, narg, lambda *a: 1)
            try:
                sql = f"SELECT id, {call} AS a FROM t" + (" GROUP BY id" if name == "string_agg" else "")
                with self.subTest(registered=f"{name}/{narg}", call=call):
                    manager = MaterializedViewManager(conn)
                    if refused:
                        with self.assertRaisesRegex(EngineLimitationError, "NONDETERMINISTIC_EXPR"):
                            manager.register_view(f"CREATE VIEW mv_n AS {sql}")
                    else:
                        self._registers(manager, "mv_n", sql)
            finally:
                conn.close()

    def test_generate_materialized_view_with_a_connection_refuses_too(self) -> None:
        from matview_sync import generate_materialized_view

        conn = self._conn()
        conn.create_function("nxt", 1, lambda x: x)
        try:
            with self.assertRaisesRegex(EngineLimitationError, "NONDETERMINISTIC_EXPR"):
                generate_materialized_view(conn, "CREATE VIEW mv AS SELECT id, nxt(v) AS a FROM t", dialect="sqlite")
        finally:
            conn.close()

    def test_built_ins_the_engine_reports_non_deterministic_are_refused(self) -> None:
        conn = self._conn()
        # (current_date and its siblings are keywords with their own, tested, analysis: they take no parentheses.)
        flagged = conn.execute(
            "SELECT DISTINCT name, narg FROM pragma_function_list "
            "WHERE builtin = 1 AND type = 's' AND flags & 2048 = 0 AND name NOT LIKE 'current\\_%' ESCAPE '\\'"
        ).fetchall()
        # Names no catalog in matview lists: the engine alone says they are not deterministic.
        self.assertTrue({"sqlite_version", "sqlite_source_id", "load_extension"} <= {n for n, _ in flagged}, flagged)
        try:
            for name, narg in flagged:
                call = f"{name}({', '.join(['1'] * max(narg, 0))})"
                with self.subTest(call=call):
                    with self.assertRaisesRegex(EngineLimitationError, "NONDETERMINISTIC_EXPR"):
                        MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS SELECT id, {call} AS a FROM t")
                    conn.rollback()
        finally:
            conn.close()

    def test_aggregates_and_windows_carry_no_flag_and_are_not_refused(self) -> None:
        conn = self._conn()
        try:
            manager = MaterializedViewManager(conn)
            sqls = (
                "SELECT g, count(*) AS n, sum(v) AS s, group_concat(v) AS c, max(v) AS m, min(v) AS i FROM t GROUP BY g",
                "SELECT id, row_number() OVER (ORDER BY id) AS r, sum(v) OVER (ORDER BY id) AS s FROM t",
                "SELECT id, max(v, 5) AS m, upper('x') AS u, date(v, 'unixepoch') AS d FROM t",
            )
            for i, sql in enumerate(sqls):
                self._registers(manager, f"mv_{i}", sql)
            conn.execute("INSERT INTO t VALUES (4, 3, 7)")
            conn.commit()
            for i, sql in enumerate(sqls):
                self.assertEqual(
                    sorted(map(repr, conn.execute(f"SELECT * FROM mv_{i}"))), sorted(map(repr, conn.execute(sql))), sql
                )
        finally:
            conn.close()

    def test_the_named_remedies_register_and_equal_the_live_view(self) -> None:
        conn = self._conn()
        counter = iter(range(10**6))
        conn.create_function("nxt", 0, lambda: next(counter))
        conn.create_function("twice", 1, lambda x: None if x is None else 2 * x)
        try:
            manager = MaterializedViewManager(conn)
            with self.assertRaises(EngineLimitationError) as raised:
                manager.register_view("CREATE VIEW mv_a AS SELECT id, nxt() AS a FROM t")
            conn.rollback()
            message = str(raised.exception)
            self.assertIn("store the value in a column of the base table", message)
            self.assertIn("deterministic=True", message)

            # Remedy 1: the writer stores the value, the view selects the column.
            conn.execute("CREATE TABLE s (id INTEGER PRIMARY KEY, stamp INTEGER)")
            conn.execute("INSERT INTO s VALUES (1, nxt())")
            conn.commit()
            sql = "SELECT id, stamp FROM s"
            self._registers(manager, "mv_s", sql)
            conn.execute("INSERT INTO s VALUES (2, nxt())")
            conn.commit()
            self.assertEqual(sorted(conn.execute("SELECT * FROM mv_s")), sorted(conn.execute(sql)))

            # Remedy 2: a pure function is registered deterministic.
            conn.create_function("twice", 1, lambda x: None if x is None else 2 * x, deterministic=True)
            sql = "SELECT id, twice(v) AS a FROM t"
            self._registers(manager, "mv_t", sql)
            conn.execute("UPDATE t SET v = 5 WHERE id = 3")
            conn.commit()
            self.assertEqual(sorted(conn.execute("SELECT * FROM mv_t")), sorted(conn.execute(sql)))
        finally:
            conn.close()


def _driver(name: str) -> Any:
    try:
        return __import__(name)
    except ImportError:
        return None


class SqliteDriverFunctionDeterminismTests(unittest.TestCase):
    """The same refusal and registration on the drivers whose function lists differ from sqlite3's: loaded
    sqlean extensions (``uuid4()``, ``time_now()`` carry no SQLITE_DETERMINISTIC) and APSW's own registration."""

    def _check(self, conn: Any, nondeterministic: Sequence[str], deterministic: Sequence[str]) -> None:
        def rows(sql: str) -> List[Any]:
            cur = conn.cursor()
            cur.execute(sql)
            return sorted(map(repr, cur.fetchall()))

        def commit() -> None:
            if hasattr(conn, "commit"):  # APSW autocommits
                conn.commit()

        conn.cursor().execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT) STRICT")
        conn.cursor().execute("INSERT INTO t VALUES (1, 'a'), (2, 'b')")
        commit()
        manager = MaterializedViewManager(conn)
        for i, call in enumerate(nondeterministic):
            with self.subTest(call=call):
                with self.assertRaisesRegex(EngineLimitationError, "NONDETERMINISTIC_EXPR"):
                    manager.register_view(f"CREATE VIEW mv_n{i} AS SELECT id, {call} AS a FROM t")
        for i, call in enumerate(deterministic):
            with self.subTest(call=call):
                sql = f"SELECT id, {call} AS a FROM t"
                self.assertEqual(manager.register_view(f"CREATE VIEW mv_d{i} AS {sql}").strategy, T1)
                conn.cursor().execute(f"INSERT INTO t VALUES ({10 + i}, 'c')")
                commit()
                self.assertEqual(rows(f"SELECT * FROM mv_d{i}"), rows(sql))

    @unittest.skipUnless(_driver("sqlean"), "sqlean not installed")
    def test_sqlean_extension_functions(self) -> None:
        sqlean = _driver("sqlean")
        sqlean.extensions.enable_all()
        conn = sqlean.connect(":memory:")
        try:
            self._check(
                conn, ["uuid4()", "hex(time_now())", "random()"], ["hex(crypto_md5(g))", "math_sqrt(id)"]
            )
        finally:
            conn.close()

    @unittest.skipUnless(_driver("apsw"), "apsw not installed")
    def test_apsw_scalar_functions(self) -> None:
        apsw = _driver("apsw")
        counter = iter(range(10**6))
        conn = apsw.Connection(":memory:")
        conn.create_scalar_function("nxt", lambda: next(counter), 0)
        conn.create_scalar_function("twice", lambda x: 2 * x, 1, deterministic=True)
        try:
            self._check(conn, ["nxt()", "sqlite_version()"], ["twice(id)", "upper(g)"])
        finally:
            conn.close()


class _ClockGrammar:
    """Constant SQLite expressions drawn from a grammar: the text a time value or
    modifier can be built from, through concatenation, casts, collations, the
    text and null-handling functions, conditionals and scalar subqueries."""

    TEXT = (
        "now", "NOW", "Now", "subsec", "SubSecond", "subsecond", "localtime", "LocalTime", "utc", "UTC",
        "2024-01-01", "2024-01-01 10:00:00", "+1 day", "start of month", "unixepoch", "", "no", "w", "n", "ow",
        "su", "bsec", "x", "no w",
    )
    NUMBERS = ("0", "1", "2459000.5", "1.5e9")
    UNARY = (
        "({e})", "+{e}", "-{e}", "{e} COLLATE nocase", "{e} COLLATE binary", "CAST({e} AS TEXT)", "CAST({e} AS INTEGER)",
        "CAST({e} AS NUMERIC)", "CAST({e} AS BLOB)", "CAST({e} AS REAL)", "lower({e})", "upper({e})", "trim({e})",
        "ltrim({e})", "rtrim({e})", "substr({e}, 1)", "substr({e}, 2, 3)", "replace({e}, 'x', 'o')", "hex({e})",
        "typeof({e})", "quote({e})", "({e} + 0)", "abs({e})", "(SELECT {e})", "printf('%s', {e})", "unhex(hex({e}))",
    )
    BINARY = (
        "{a} || {b}", "coalesce({a}, {b})", "ifnull({a}, {b})", "nullif({a}, {b})", "iif(1, {a}, {b})",
        "iif(0, {a}, {b})", "CASE WHEN {a} IS NULL THEN {b} ELSE {a} END", "CASE 1 WHEN 1 THEN {a} ELSE {b} END",
        "min({a}, {b})", "max({a}, {b})", "replace({a}, {b}, '')", "printf('%s%s', {a}, {b})",
    )

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng

    def expr(self, depth: int = 3) -> str:
        rng = self.rng
        pick = rng.random()
        if depth <= 0 or pick < 0.3:
            kind = rng.random()
            if kind < 0.6:
                return "'" + rng.choice(self.TEXT) + "'"
            if kind < 0.7:
                return rng.choice(self.NUMBERS)
            if kind < 0.75:
                return "NULL"
            if kind < 0.85:
                return "x'" + rng.choice(self.TEXT).encode().hex() + "'"
            if kind < 0.9:
                return "x'" + (rng.choice(("now", "localtime")).encode() + b"\0").hex() + "'"
            word = rng.choice(("now", "subsec", "utc"))
            return "char(" + ", ".join(str(ord(c)) for c in word) + ")"
        if pick < 0.65:
            return rng.choice(self.UNARY).format(e=self.expr(depth - 1))
        return rng.choice(self.BINARY).format(a=self.expr(depth - 1), b=self.expr(depth - 1))


# The functions a generated time value is given to, with the oracle's comparison (a past date never
# equals what the clock reads, so equality with the same call over 'now' means the clock was read).
_CLOCK_CALLS = (
    "date({a})", "time({a})", "datetime({a})", "julianday({a})", "unixepoch({a})", "strftime('%Y-%m-%d %H:%M:%f', {a})",
    "timediff({a}, '2000-01-01')", "timediff('2000-01-01', {a})", "datetime({a}, '+1 day')",
)
_CLOCK_ORACLE_CALL = "strftime('%Y-%m-%d %H:%M:%f', {a})"
# How the time value reaches the call: (FROM clause, operand, leading CTE).
_CLOCK_ROUTES = (
    ("t", "{e}", ""),
    ("t, (SELECT {e} AS c) AS d", "d.c", ""),
    ("t, (VALUES ({e})) AS d(c)", "d.c", ""),
    ("t, (VALUES ('2024-01-01'), ({e})) AS d(c)", "d.c", ""),
    ("t, w", "w.c", "WITH w(c) AS (SELECT {e}) "),
    ("t, w", "w.c", "WITH w AS (SELECT {e} AS c) "),
    ("t, (SELECT {e} AS c UNION ALL SELECT '2024-01-01') AS d", "d.c", ""),
    ("t, (SELECT d1.c AS c FROM (SELECT {e} AS c) AS d1) AS d", "d.c", ""),
    ("t", "(SELECT {e})", ""),
    ("t, (SELECT {e} AS c) AS d", "coalesce(d.c, 0)", ""),
)


def _sqlite_refusal(conn: sqlite3.Connection, name: str, sql: str, accept: Sequence[str] = ()) -> Optional[str]:
    """The limitation codes that refuse the view, or None when it registered."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            MaterializedViewManager(conn, accept_limitations=list(accept)).register_view(f"CREATE VIEW {name} AS {sql}")
    except EngineLimitationError as exc:
        conn.rollback()
        return ",".join(sorted({lim.code for lim in exc.limitations}))
    return None


def _sqlite_rows(conn: sqlite3.Connection, sql: str) -> List[Any]:
    return sorted(map(repr, conn.execute(sql).fetchall()))


@contextlib.contextmanager
def _time_zone(name: str) -> Iterator[None]:
    """The process time zone, which SQLite's 'localtime' and 'utc' modifiers read."""
    before = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if before is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = before
        time.tzset()


class SqliteClockGrammarTests(unittest.TestCase):
    """Every time value and modifier a grammar of constant expressions yields is
    refused exactly when the live engine reads the clock or the time zone for
    it, and registers (matching the live view) otherwise."""

    CASES = 160

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER) STRICT")
        conn.execute("INSERT INTO t VALUES (1, 0), (2, 86400)")
        conn.commit()
        return conn

    def test_time_values_are_refused_exactly_when_they_read_the_clock(self) -> None:
        rng = random.Random(20261206)
        grammar = _ClockGrammar(rng)
        conn = self._conn()
        try:
            reads = 0
            for i in range(self.CASES):
                expr = grammar.expr()
                tables, operand, with_ = _CLOCK_ROUTES[i % len(_CLOCK_ROUTES)]
                call = _CLOCK_CALLS[(i // len(_CLOCK_ROUTES) + i) % len(_CLOCK_CALLS)]
                head = with_.format(e=expr)

                def query(a: str) -> str:
                    return f"{head}SELECT t.id, {call.format(a=a)} AS r FROM {tables.format(e=expr)}"

                def oracle(a: str) -> str:
                    oracle_call = _CLOCK_ORACLE_CALL
                    return (
                        f"{head}SELECT ({oracle_call.format(a=a)} IS {oracle_call.format(a=chr(39) + 'now' + chr(39))}) "
                        f"FROM {tables.format(e=expr)}"
                    )

                try:
                    truth = any(row[0] for row in conn.execute(oracle(operand)))
                    conn.execute(query(operand)).fetchall()  # a view the engine rejects is not a case
                except sqlite3.Error:
                    continue
                reads += truth
                with self.subTest(sql=query(operand), reads_clock=truth):
                    refused = _sqlite_refusal(conn, f"mv_{i}", query(operand))
                    if truth:
                        self.assertEqual(refused, "NONDETERMINISTIC_EXPR")
                    else:
                        self.assertIsNone(refused)
                        self.assertEqual(_sqlite_rows(conn, f"SELECT * FROM mv_{i}"), _sqlite_rows(conn, query(operand)))
            self.assertGreater(reads, 15, "the grammar must reach clock reads")
            self.assertLess(reads, self.CASES - 40, "the grammar must reach values that never read the clock")
        finally:
            conn.close()

    def test_modifiers_are_refused_exactly_when_they_read_the_time_zone(self) -> None:
        rng = random.Random(20261207)
        grammar = _ClockGrammar(rng)
        conn = self._conn()
        try:
            zoned = 0
            for i in range(self.CASES):
                modifier = grammar.expr()
                sql = f"SELECT t.id, datetime('2024-01-01 10:00:00', {modifier}) AS r FROM t"
                try:
                    with _time_zone("Etc/GMT-5"):
                        east = _sqlite_rows(conn, sql)
                    with _time_zone("Etc/GMT+3"):
                        west = _sqlite_rows(conn, sql)
                except sqlite3.Error:
                    continue
                truth = east != west
                zoned += truth
                with self.subTest(sql=sql, reads_time_zone=truth):
                    refused = _sqlite_refusal(conn, f"mv_{i}", sql)
                    if truth:
                        self.assertEqual(refused, "NONDETERMINISTIC_EXPR")
                    else:
                        self.assertIsNone(refused)
                        self.assertEqual(_sqlite_rows(conn, f"SELECT * FROM mv_{i}"), _sqlite_rows(conn, sql))
            self.assertGreater(zoned, 8, "the grammar must reach time-zone modifiers")
        finally:
            conn.close()


class SqliteStoredClockKeywordTests(unittest.TestCase):
    """A time value or modifier read from stored data reads the clock when a row
    holds a keyword. Whether some storable value does is asked of the engine
    (insert the keyword, read the live view twice): the view is refused exactly
    then, with its own code, and accepting that code keeps the view."""

    SOURCES = (
        ("plain", "t.c"), ("padded", "t.c || ' '"), ("guarded", SQLITE_KEYWORD_GUARD.format(c="t.c")), ("numeric", "t.c + 0"), ("cast_int", "CAST(t.c AS INTEGER)"),
        ("cast_text", "CAST(t.c AS TEXT)"), ("lower", "lower(t.c)"), ("coalesce", "coalesce(t.c, 0)"),
        ("case", "CASE WHEN t.c IS NULL THEN 0 ELSE t.c END"), ("abs", "abs(t.c)"), ("substr", "substr(t.c, 1, 3)"),
        ("neg", "-t.c"), ("literal_suffix", "t.c || 'x'"), ("literal_prefix", "'x' || t.c"),
        ("derived", "d.k"), ("values", "v.k"), ("cte", "w.k"),
    )
    TABLES = {
        "text": "CREATE TABLE t (id INTEGER PRIMARY KEY, c TEXT)",
        "integer": "CREATE TABLE t (id INTEGER PRIMARY KEY, c INTEGER)",
        "untyped": "CREATE TABLE t (id INTEGER PRIMARY KEY, c)",
        "strict_integer": "CREATE TABLE t (id INTEGER PRIMARY KEY, c INTEGER) STRICT",
        "strict_real": "CREATE TABLE t (id INTEGER PRIMARY KEY, c REAL) STRICT",
        "strict_text": "CREATE TABLE t (id INTEGER PRIMARY KEY, c TEXT) STRICT",
        "strict_any": "CREATE TABLE t (id INTEGER PRIMARY KEY, c ANY) STRICT",
    }
    KEYWORDS = ("now", "NOW", "subsec", "SubSecond", "localtime", "UTC")
    SHAPES = (
        ("value", "SELECT t.id, strftime('%Y-%m-%d %H:%M:%f', {x}) AS r FROM {frm}"),
        ("modifier", "SELECT t.id, datetime('2024-01-01 10:00:00', {x}) AS r FROM {frm}"),
    )

    @staticmethod
    def _from(source: str) -> Tuple[str, str]:
        """The CTE prefix and FROM clause that make ``source`` readable."""
        if source.startswith("d."):
            return "", "t, (SELECT c AS k FROM t) AS d"
        if source.startswith("v."):
            return "WITH v(k) AS (SELECT c FROM t) ", "t, v"
        if source.startswith("w."):
            return "WITH w AS (SELECT c AS k FROM t) ", "t, w"
        return "", "t"

    def test_refused_exactly_when_the_data_can_name_the_clock(self) -> None:
        refused_count = accepted_count = 0
        for table, ddl in self.TABLES.items():
            for shape, template in self.SHAPES:
                for name, source in self.SOURCES:
                    with_, frm = self._from(source)
                    sql = with_ + template.format(x=source, frm=frm)
                    conn = sqlite3.connect(":memory:")
                    try:
                        conn.execute(ddl)
                        conn.execute("INSERT INTO t VALUES (1, 0), (2, 5), (3, NULL)")
                        with contextlib.suppress(sqlite3.IntegrityError):  # a STRICT numeric column refuses text
                            conn.execute("INSERT INTO t VALUES (5, '2024-01-01')")
                        conn.commit()
                        truth = self._data_reads_clock(conn, sql)
                        with self.subTest(table=table, shape=shape, source=name, reads_clock=truth):
                            code = _sqlite_refusal(conn, "mv", sql)
                            if truth:
                                refused_count += 1
                                self.assertEqual(code, "SQLITE_DATA_DEPENDENT_CLOCK")
                                self.assertIsNone(_sqlite_refusal(conn, "mv_ok", sql, ["SQLITE_DATA_DEPENDENT_CLOCK"]))
                            else:
                                accepted_count += 1
                                self.assertIsNone(code)
                                conn.execute("INSERT INTO t VALUES (4, 5)")
                                conn.execute("UPDATE t SET c = 7 WHERE id = 1")
                                conn.commit()
                                self.assertEqual(_sqlite_rows(conn, "SELECT * FROM mv"), _sqlite_rows(conn, sql))
                    finally:
                        conn.close()
        self.assertGreater(refused_count, 40)
        self.assertGreater(accepted_count, 40)

    @staticmethod
    def _stored_value(rng: random.Random) -> Any:
        """A value a column without affinity can store, as a time value or near one: dates and times in the
        spellings the parser reads, numbers (REALs that text renders with fewer digits than they have),
        and malformed text and blobs. Never a clock keyword."""
        y, mo, d = rng.randrange(-100, 10000), rng.randrange(0, 14), rng.randrange(0, 33)
        hh, mm, ss = rng.randrange(0, 25), rng.randrange(0, 61), rng.randrange(0, 61)
        frac = rng.choice(["", f".{rng.randrange(1000)}", f".{rng.randrange(10**9)}"])
        zone = rng.choice(["", "Z", "+05:30", "-0800", " +01:00", " Z", "+5:00"])
        sep = rng.choice([" ", "T", "  "])
        date = f"{y:04d}-{mo:02d}-{d:02d}"
        return rng.choice((
            lambda: date,
            lambda: f"{date}{sep}{hh:02d}:{mm:02d}{zone}",
            lambda: f"{date}{sep}{hh:02d}:{mm:02d}:{ss:02d}{frac}{zone}",
            lambda: f"{hh:02d}:{mm:02d}:{ss:02d}{frac}{zone}",
            lambda: rng.randrange(-10**10, 10**11),
            lambda: rng.uniform(-1e6, 1e10),
            lambda: struct.unpack("d", struct.pack("Q", rng.getrandbits(64)))[0],
            lambda: rng.randrange(0, 5373484) + rng.random(),
            lambda: str(rng.uniform(0, 3e6)),
            lambda: str(rng.randrange(-10**10, 10**11)) + rng.choice(["", ".0", ".5", "e2"]),
            lambda: rng.choice(["", " ", "x", f"{date} ", f" {date}", f"{date}\t", f"{date}\n", "1e3", "0x10", "+5", ".5", "inf", "nan"]),
            lambda: bytes(date, "ascii"),
            lambda: rng.choice([f"{date}\0", f"{date} {hh:02d}:{mm:02d}\0x", "\0"]),
            lambda: bytes(date, "ascii") + rng.choice([b"\0", b"\0x", b"\0\xff"]),
            lambda: bytes(rng.getrandbits(8) for _ in range(rng.randrange(0, 12))),
            lambda: rng.choice([0, 1, -1, 2**63 - 1, -2**63, 1e15, 1e16, 2.5e15, 5373484.5, 4666402.822349532]),
            lambda: None,
        ))()

    def test_the_advertised_guard_leaves_every_stored_value_unchanged(self) -> None:
        """The guard in the diagnostic must not change what any other stored value means to a date function
        (appending a space alone rounds a REAL to 15 digits: datetime(4666402.822349532) is 07:44:11, with
        the space 07:44:10)."""
        rng = random.Random(402)
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, c)")
            conn.executemany("INSERT INTO t VALUES (?, ?)", [(i, self._stored_value(rng)) for i in range(4000)])
            conn.commit()
            guarded = SQLITE_KEYWORD_GUARD.format(c="c")
            calls = (
                "date({})", "time({})", "datetime({})", "julianday({})", "unixepoch({})", "strftime('%Y-%m-%d %H:%M:%f %J %s', {})",
                "datetime({}, 'unixepoch')", "datetime({}, 'auto')", "datetime({}, 'julianday')", "datetime({}, 'subsec')",
                "datetime({}, '+1 day', 'start of month')", "timediff({}, '2000-01-01')",
            )
            for call in calls:
                differing = conn.execute(
                    f"SELECT count(*) FROM t WHERE NOT ({call.format('c')} IS {call.format(guarded)})"
                ).fetchone()[0]
                self.assertEqual(differing, 0, f"{call}: the guard changes the value of {differing} of 4000 stored values")
            # and a keyword never reaches the function (but for one followed by a NUL byte: TODO.md)
            for keyword in (*self.KEYWORDS, b"now", f"{self.KEYWORDS[2]} "):
                self.assertIsNone(conn.execute(f"SELECT datetime({SQLITE_KEYWORD_GUARD.format(c='?1')})", (keyword,)).fetchone()[0], keyword)
            # and it is what makes the view register: no stored keyword can reach the function
            self.assertIsNone(_sqlite_refusal(conn, "mv", f"SELECT id, datetime({guarded}) AS r FROM t"))
            self.assertEqual(_sqlite_refusal(conn, "mv2", "SELECT id, datetime(c) AS r FROM t"), "SQLITE_DATA_DEPENDENT_CLOCK")
        finally:
            conn.close()

    def _data_reads_clock(self, conn: sqlite3.Connection, sql: str) -> bool:
        """Whether some value the column can store makes the live view change between two reads, a few
        milliseconds and one time zone apart: store each keyword (a STRICT numeric column refuses it)."""
        for keyword in self.KEYWORDS:
            try:
                conn.execute("INSERT INTO t VALUES (99, ?)", (keyword,))
            except sqlite3.Error:
                conn.rollback()
                continue
            try:
                with _time_zone("Etc/GMT-5"):
                    first = _sqlite_rows(conn, sql)
                time.sleep(0.005)
                with _time_zone("Etc/GMT+3"):
                    second = _sqlite_rows(conn, sql)
                if first != second:
                    return True
            finally:
                conn.execute("DELETE FROM t WHERE id = 99")
                conn.commit()
        return False


class _NoFunctionListCursor(sqlite3.Cursor):
    def execute(self, sql: str, *args: Any) -> "sqlite3.Cursor":  # pyright: ignore[reportIncompatibleMethodOverride]  # test double
        if "function_list" in sql.lower():
            raise sqlite3.OperationalError("unknown pragma (simulated driver without PRAGMA function_list)")
        return super().execute(sql, *args)


class _NoFunctionListConnection(sqlite3.Connection):
    """A SQLite connection whose driver/build offers no PRAGMA function_list."""

    def cursor(self, factory: Any = None) -> sqlite3.Cursor:  # pyright: ignore[reportIncompatibleMethodOverride]  # test double
        return super().cursor(factory or _NoFunctionListCursor)


class SqliteWithoutFunctionListTests(unittest.TestCase):
    """Without PRAGMA function_list matview can tell neither whether a call is
    an aggregate nor whether it is deterministic (an application function
    registered without ``deterministic=True`` varies at every read, and
    one may shadow any built-in): a view with such a call is refused with the
    remedy; a view of operators, CAST and CASE is unaffected."""

    def _conn(self, d: str) -> sqlite3.Connection:
        conn = sqlite3.connect(os.path.join(d, "db.sqlite"), factory=_NoFunctionListConnection)
        conn.create_function("py_twice", 1, lambda x: None if x is None else 2 * x, deterministic=True)
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER) STRICT")
        conn.execute("INSERT INTO t VALUES (1, 1, 1), (2, 1, 2), (3, 2, NULL)")
        conn.commit()
        return conn

    def test_a_view_with_a_call_is_refused_with_the_remedy(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            conn = self._conn(d)
            try:
                mgr = MaterializedViewManager(conn)
                for sql in (
                    "SELECT id, py_twice(v) AS a FROM t",  # unmodelled
                    "SELECT id, abs(v) AS a FROM t",  # modelled by sqlglot: an application function may shadow it
                    "SELECT id FROM t WHERE py_twice(v) > 1",
                    "SELECT g, COUNT(*) AS n FROM t GROUP BY g",  # any built-in, an aggregate too, can be shadowed
                    "SELECT id FROM t WHERE CAST(v AS TEXT) LIKE '1%'",  # LIKE calls like()
                ):
                    with self.subTest(sql=sql):
                        with self.assertRaisesRegex(UnsupportedMaterializedViewError, "PRAGMA function_list") as raised:
                            mgr.register_view(f"CREATE VIEW v_call AS {sql}")
                        self.assertIn("without function calls", str(raised.exception))
                        self.assertEqual(conn.execute("SELECT count(*) FROM sqlite_master WHERE name LIKE '%v_call%'").fetchone(), (0,))
            finally:
                conn.close()

    def test_a_view_without_a_call_is_maintained_and_equals_the_live_view(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            conn = self._conn(d)
            try:
                sql = "SELECT id, v + 1 AS w, CAST(v AS TEXT) AS c, CASE WHEN v > 1 THEN 'big' END AS k FROM t WHERE v IS NOT NULL"
                plan = MaterializedViewManager(conn).register_view(f"CREATE VIEW v_plain AS {sql}")
                self.assertEqual(plan.strategy, T1)
                conn.execute("UPDATE t SET v = 5 WHERE id = 3")
                conn.commit()
                self.assertEqual(sorted(conn.execute("SELECT * FROM v_plain")), sorted(conn.execute(sql)))
            finally:
                conn.close()


@unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN not set")
class PostgresTests(unittest.TestCase):
    def setUp(self) -> None:
        import psycopg2

        self.conn = psycopg2.connect(os.environ["POSTGRES_DSN"])
        self.schema = f"l3udf_{uuid.uuid4().hex[:8]}"
        cur = self.conn.cursor()
        cur.execute(f'CREATE SCHEMA "{self.schema}"')
        cur.execute(f'SET search_path TO "{self.schema}"')
        cur.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER)")
        cur.execute("CREATE AGGREGATE isum(integer) (SFUNC = int4pl, STYPE = integer)")
        cur.execute("CREATE FUNCTION iadd(integer, integer) RETURNS integer LANGUAGE sql IMMUTABLE AS 'SELECT $1 + $2'")
        # Same name, other arity: a scalar overload of the aggregate isum(int).
        cur.execute("CREATE FUNCTION isum(integer, integer) RETURNS integer LANGUAGE sql IMMUTABLE AS 'SELECT $1 * $2'")
        # Default arguments: defarg(x) calls defarg(x, 3).
        cur.execute("CREATE FUNCTION defarg(a integer, b integer DEFAULT 3) RETURNS integer LANGUAGE sql IMMUTABLE AS 'SELECT $1 + $2'")
        # A schema outside the search_path: an aggregate that a visible
        # scalar of the same name would shadow if the qualifier were dropped.
        self.hid = f"{self.schema}_hid"
        cur.execute(f'CREATE SCHEMA "{self.hid}"')
        cur.execute(f'CREATE AGGREGATE "{self.hid}".hsum(integer) (SFUNC = int4pl, STYPE = integer)')
        cur.execute(f'CREATE AGGREGATE "{self.hid}".shadowed(integer) (SFUNC = int4pl, STYPE = integer)')
        cur.execute("CREATE FUNCTION shadowed(integer) RETURNS integer LANGUAGE sql IMMUTABLE AS 'SELECT $1'")
        # User functions reusing pg_catalog names: md5(int) is an aggregate
        # (pg_catalog.md5 takes text/bytea) and lower(int) a scalar. Which
        # overload a call reaches depends on argument types, so a name mixing
        # aggregates and functions, or a modelled built-in a user function can
        # shadow, gets the exact full refresh.
        # A plain SQL view in the schema: registration inlines plain views, and
        # the catalog classification must survive that path.
        cur.execute("CREATE VIEW pv_plain AS SELECT id, g, v FROM t")
        cur.execute("CREATE AGGREGATE md5(integer) (SFUNC = int4pl, STYPE = integer)")
        cur.execute("CREATE FUNCTION lower(integer) RETURNS integer LANGUAGE sql IMMUTABLE AS 'SELECT $1 * 10'")
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.rollback()
        cur = self.conn.cursor()
        cur.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        cur.execute(f'DROP SCHEMA IF EXISTS "{self.hid}" CASCADE')
        self.conn.commit()
        self.conn.close()

    def test_catalog_classified_aggregates_and_scalars(self) -> None:
        mgr = MaterializedViewManager(self.conn)
        _drive(
            self, "postgres", self.conn, mgr.register_view,
            [
                ("v_key_arg", "SELECT g, COUNT(*) AS n, isum(g) AS a FROM t GROUP BY g", T3),
                ("v_ordered", "SELECT g, isum(v ORDER BY id) AS a FROM t GROUP BY g", T2),
                ("v_ungrouped", "SELECT isum(v) AS a FROM t", T3),
                ("v_scalar", "SELECT id, iadd(v, id) AS a FROM t", T1),
                # Arity decides: isum(v, id) is the scalar overload.
                ("v_arity", "SELECT id, isum(v, id) AS a FROM t", T1),
                ("v_defarg", "SELECT id, defarg(v) AS a FROM t", T1),
                (f"v_qualified", f'SELECT "{self.hid}".hsum(v) AS a FROM t', T3),
                (f"v_shadowed", f'SELECT "{self.hid}".shadowed(v) AS a FROM t', T3),
                # Result types from the server (no TEXT guess): window, CTE,
                # FILTER and compound expressions over a UDF aggregate.
                ("v_window", "SELECT id, isum(v) OVER (PARTITION BY g) AS a FROM t", T2),
                ("v_cte", "WITH x AS (SELECT * FROM t) SELECT isum(v) AS a FROM x", T3),
                ("v_filter", "SELECT g, isum(v) FILTER (WHERE v > 1) AS a FROM t GROUP BY g", T3),
                ("v_compound", "SELECT g, COALESCE(isum(v), 0) + 1 AS a FROM t GROUP BY g", T3),
                ("v_over_plain", "SELECT g, isum(v) AS a FROM pv_plain GROUP BY g", T3),
                ("v_md5_ungrouped", "SELECT md5(v) AS a FROM t", T3),
                ("v_md5_key", "SELECT g, md5(g) AS a, COUNT(*) AS n FROM t GROUP BY g", T3),
                ("v_lower_user", "SELECT id, lower(v) AS a FROM t", T3),
                # a derived table re-parses the select items: still an aggregate
                ("v_derived", "SELECT isum(v ORDER BY id) AS a FROM (SELECT * FROM t) AS q", T3),
                # a schema-qualified catalog aggregate inside a compound item
                (f"v_qual_compound", f'SELECT g, COUNT(*) + "{self.hid}".hsum(v ORDER BY id) AS a FROM t GROUP BY g', T2),
            ],
        )
        # The stored-plan path (drift check / repair / sync) recompiles every
        # view with the schema's plain views: the catalog classification must
        # survive it, or the recompiled plan differs from the installed one.
        self.conn.commit()
        drift = mgr.check_schema_drift()
        self.assertEqual({k: v for k, v in drift.items() if v != "ok"}, {})


@unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN not set")
class PostgresUnreadableCatalogTests(unittest.TestCase):
    """A role that cannot read pg_catalog.pg_proc (REVOKE SELECT ... FROM PUBLIC).

    Without the catalog matview can tell neither aggregate from scalar nor
    IMMUTABLE from VOLATILE, and a full refresh of a view calling a VOLATILE
    function differs from the live view (the call is evaluated at refresh time
    instead of at read time). Such views must be refused explicitly, the
    caller's transaction must stay usable, and views without function calls
    stay supported and exact. The revocation lives in a throwaway database so
    no other test (or parallel CI task) sees it.
    """

    def setUp(self) -> None:
        import psycopg2
        from psycopg2.extensions import make_dsn, parse_dsn

        tag = uuid.uuid4().hex[:10]
        self.role, self.db, password = f"mv_noproc_{tag}", f"mv_noproc_{tag}", f"pw_{tag}"
        self.admin = psycopg2.connect(os.environ["POSTGRES_DSN"])
        self.admin.autocommit = True
        cur = self.admin.cursor()
        cur.execute(f"CREATE ROLE {self.role} LOGIN PASSWORD '{password}'")
        cur.execute(f"CREATE DATABASE {self.db} OWNER {self.role}")
        dsn = parse_dsn(os.environ["POSTGRES_DSN"])
        dsn.pop("dbname", None)
        su = psycopg2.connect(make_dsn(**dsn, dbname=self.db))
        su.autocommit = True
        su.cursor().execute("REVOKE SELECT ON pg_catalog.pg_proc FROM PUBLIC")
        su.close()
        dsn.pop("user", None)
        dsn.pop("password", None)
        self.conn = psycopg2.connect(make_dsn(**dsn, dbname=self.db, user=self.role, password=password))
        cur = self.conn.cursor()
        cur.execute("CREATE SEQUENCE s")
        cur.execute("CREATE FUNCTION myvol(x integer) RETURNS bigint LANGUAGE sql VOLATILE AS 'SELECT x + nextval(''s'')'")
        cur.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER, name TEXT)")
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        cur = self.admin.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS {self.db} WITH (FORCE)")
        cur.execute(f"DROP ROLE IF EXISTS {self.role}")
        self.admin.close()

    def test_function_calls_are_refused_and_the_connection_stays_usable(self) -> None:
        refused = {
            # Unmodelled call: aggregate/scalar classification needs pg_proc.
            "v_vol": "SELECT id, myvol(v) AS y FROM t",
            # Modelled built-in: the volatility/shadowing checks need pg_proc.
            "v_lower": "SELECT id, lower(name) AS n FROM t",
        }
        for autocommit in (False, True):
            self.conn.autocommit = autocommit
            manager = MaterializedViewManager(self.conn, dialect="postgres")
            for name, sql in refused.items():
                with self.subTest(autocommit=autocommit, view=name):
                    with self.assertRaisesRegex(UnsupportedMaterializedViewError, "pg_catalog.pg_proc"):
                        manager.register_view(f"CREATE VIEW {name} AS {sql}")
                    # Not left in an aborted transaction, and nothing installed.
                    cur = self.conn.cursor()
                    cur.execute(
                        "SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "
                        "ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relname LIKE %s",
                        (f"%{name}%",),
                    )
                    self.assertEqual(cur.fetchone()[0], 0, "a refused view must leave no objects behind")
                    if not autocommit:
                        self.conn.commit()
            self.conn.autocommit = False

        # Even a view without any function call: the engine binds it (its
        # stored types) reading pg_proc, so it is refused with that remedy.
        with self.assertRaisesRegex(UnsupportedMaterializedViewError, r"cannot bind \(privilege\).*pg_catalog"):
            MaterializedViewManager(self.conn, dialect="postgres").register_view(
                "CREATE VIEW v_plain AS SELECT id, g, v FROM t WHERE v > 1"
            )
        self.conn.rollback()


@unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN not set")
class MysqlTests(unittest.TestCase):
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
        self.mariadb = "mariadb" in str(cur.fetchone()[0]).lower()
        self.database = f"l3udf_{uuid.uuid4().hex[:8]}"
        cur.execute(f"CREATE DATABASE {self.database}")
        cur.execute(f"USE {self.database}")
        cur.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER)")
        cur.execute("CREATE FUNCTION iadd(a INT, b INT) RETURNS INT DETERMINISTIC RETURN a + b")
        # A stored function with a built-in's name: unqualified calls still
        # resolve to the built-in (MySQL/MariaDB precedence), so CRC32 needs
        # no lookup; the comparison with the live view checks it natively.
        cur.execute("CREATE FUNCTION crc32(x INT) RETURNS INT DETERMINISTIC RETURN 42")
        if self.mariadb:
            cur.execute(
                "CREATE AGGREGATE FUNCTION isum(x INT) RETURNS INT DETERMINISTIC BEGIN "
                "DECLARE s INT DEFAULT 0; DECLARE CONTINUE HANDLER FOR NOT FOUND RETURN s; "
                "LOOP FETCH GROUP NEXT ROW; SET s = s + IFNULL(x, 0); END LOOP; END"
            )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.rollback()
        cur = self.conn.cursor()
        # Restore the server-wide setting first: an account-cleanup failure
        # must not leave it changed.
        if getattr(self, "trust_before", None) is not None:
            cur.execute(f"SET GLOBAL log_bin_trust_function_creators = {int(self.trust_before)}")
        cur.execute(f"DROP USER IF EXISTS '{self.database}'@'%'")
        cur.execute(f"DROP DATABASE IF EXISTS {self.database}_o")
        cur.execute(f"DROP DATABASE IF EXISTS {self.database}")
        self.conn.commit()
        self.conn.close()

    def test_catalog_classified_functions(self) -> None:
        # A built-in sqlglot does not model: no lookup, server type. A stored
        # function with a built-in's name exists: an unqualified call still
        # resolves to the built-in (MySQL/MariaDB precedence), so the view is
        # not a caller of it; the comparison with the live view checks it.
        views = [("v_scalars", "SELECT id, CRC32(v) AS c FROM t", T1)]
        # ignore_limitations acknowledges MYSQL_NO_TRUNCATE_TRIGGER only.
        mgr = MaterializedViewManager(self.conn, ignore_limitations=True)
        _drive(self, "mariadb" if self.mariadb else "mysql", self.conn, mgr.register_view, views)
        # A call of a stored function (scalar, qualified, or a MariaDB stored
        # aggregate) is refused: the tables its body reads are not dependencies
        # the engine lists (test_mysql_stored_function_dependencies).
        refused = [f"SELECT id, iadd(v, id) AS a, {self.database}.iadd(v, 1) AS b FROM t"]
        if self.mariadb:
            refused += ["SELECT isum(v) AS a FROM t", "SELECT g, COUNT(*) AS n, isum(g) AS a FROM t GROUP BY g"]
        for i, sql in enumerate(refused):
            with self.subTest(sql=sql):
                with self.assertRaisesRegex(UnsupportedMaterializedViewError, "a stored function is called"):
                    mgr.register_view(f"CREATE VIEW v_refused{i} AS {sql}")
                self.conn.rollback()
        self._restricted_user()

    # --- session- and clock-dependent expressions --------------------------------

    # Arguments of the calls tried for each built-in: every set the server accepts takes part (DAYNAME(1) is accepted
    # and NULL under every setting, DAYNAME('2024-03-05') is not).
    _PROBE_ARGUMENTS = (
        "", "1", "'2024-01-01 10:00:00'", "1, 1", "'a'", "'2024-01-01 10:00:00', 1", "'a', 1", "1, 1, 1", "'a', 'b', 'c'",
        "'2024-03-05'", "'2024-03-05', '%W %a %M %b %p %j %w %U %u %V %v %x %X %c %e'", "'2023-01-01', 0",
    )
    # Built-ins the probes cannot show varying, though they are not stable.
    _UNOBSERVED = {
        "UTC_DATE": "the clock, which a probe sees change only at midnight UTC",
        "CURRENT_ROLE": "NULL for an account with no active role",
        "AES_DECRYPT": "NULL unless given a ciphertext, which is when block_encryption_mode shows",
        "IS_FREE_LOCK": "answers from the locks other sessions hold",
        "IS_USED_LOCK": "answers from the locks other sessions hold",
        "RELEASE_LOCK": "answers from the locks the session holds",
        "PS_THREAD_ID": "maps a connection id through the server's thread table",
    }

    def _observe_varying_builtins(self) -> Tuple[dict, dict, set]:
        """For every built-in of the engines' catalogs: the arguments the server accepts and whether its value
        differs between two sessions (user, database, time zone, locale, encryption mode, last statement) or
        between two reads a moment apart. The oracle is the live server."""
        from concurrent.futures import ThreadPoolExecutor
        from urllib.parse import urlparse

        import pymysql

        from matview.builtin_functions import MYSQL_BUILTIN_SCALAR_FUNCTIONS

        cur = self.conn.cursor()
        user = self.database
        cur.execute(f"CREATE USER '{user}'@'%' IDENTIFIED BY 'pw'")
        cur.execute(f"CREATE DATABASE {self.database}_o")
        cur.execute(f"GRANT ALL ON {self.database}_o.* TO '{user}'@'%'")
        cur.execute(f"GRANT ALL ON {self.database}.* TO '{user}'@'%'")
        cur.execute(f"CREATE TABLE {self.database}_o.probe_rows (id INT AUTO_INCREMENT PRIMARY KEY, v INT)")
        self.conn.commit()
        p = urlparse(os.environ["MYSQL_DSN"])
        skipped = {"SLEEP", "BENCHMARK", "GET_LOCK", "LOAD_FILE", "RELEASE_ALL_LOCKS", "MASTER_POS_WAIT", "MASTER_GTID_WAIT",
                   "WAIT_FOR_EXECUTED_GTID_SET", "SOURCE_POS_WAIT", "SETVAL", "NEXTVAL", "LASTVAL"}  # blocking or sequence calls
        names = sorted(MYSQL_BUILTIN_SCALAR_FUNCTIONS - skipped)

        def connect(account: str, password: str, database: str) -> Any:
            return pymysql.connect(host=p.hostname or "127.0.0.1", port=p.port or 3306, user=account, password=password,
                                   database=database, autocommit=True)

        lacking: set = set()

        def observe(chunk: Sequence[str]) -> Tuple[dict, dict]:
            """One session as the account the test runs as, one as another account on another database. Their
            time zones are over a day apart, so the local dates differ at every time of day."""
            mine = connect(p.username or "root", p.password or "", self.database)
            other = connect(user, "pw", f"{self.database}_o")
            try:
                mc, oc = mine.cursor(), other.cursor()
                mc.execute("SET time_zone = '-12:00'")
                for setting in (
                    "time_zone = '+12:30'", "lc_time_names = 'de_DE'", "block_encryption_mode = 'aes-256-ecb'",
                    "div_precision_increment = 10", "default_week_format = 3",
                ):
                    try:
                        oc.execute(f"SET {setting}")
                    except pymysql.err.MySQLError:  # a variable the server lacks varies nothing
                        lacking.add(setting.split()[0])
                calls: dict = {}
                first: dict = {}
                accepted: dict = {}
                for name in chunk:
                    for args in self._PROBE_ARGUMENTS:
                        try:
                            mc.execute(f"SELECT {name}({args})")
                            first[(name, args)] = repr(mc.fetchall())
                            accepted.setdefault(name, []).append(args)
                        except pymysql.err.MySQLError:
                            continue
                    if name in accepted:
                        calls[name] = accepted[name][0]
                time.sleep(1.1)
                varying = {}
                for name, arguments in accepted.items():
                    for args in arguments:
                        mc.execute(f"SELECT {name}({args})")
                        reads = [repr(mc.fetchall())]
                        for preamble in ("INSERT INTO probe_rows (v) VALUES (1), (2), (3)", "SELECT SQL_CALC_FOUND_ROWS * FROM probe_rows LIMIT 1"):
                            oc.execute(preamble)
                            oc.fetchall()
                            oc.execute(f"SELECT {name}({args})")
                            reads.append(repr(oc.fetchall()))
                        if any(r != first[(name, args)] for r in reads):
                            varying[name] = calls[name] = args  # the call that shows it
                            break
                return calls, varying
            finally:
                mine.close()
                other.close()

        workers = 6
        with ThreadPoolExecutor(max_workers=workers) as pool:
            parts = list(pool.map(observe, [names[i::workers] for i in range(workers)]))
        calls: dict = {}
        varying: dict = {}
        for c, v in parts:
            calls.update(c)
            varying.update(v)
        return calls, varying, lacking

    def test_builtin_functions_are_refused_exactly_when_their_value_varies(self) -> None:

        calls, varying, lacking = self._observe_varying_builtins()
        flagged = {
            name for name, args in calls.items() if first_nondeterministic_use(f"SELECT {name}({args}) FROM t", Dialect.MYSQL)
        }
        self.assertGreater(len(calls), 150, "the probes must reach the catalog")
        self.assertGreater(len(varying), 20)
        self.assertEqual(sorted(set(varying) - flagged), [], "built-ins whose value varies, accepted")
        # AES_* vary only where the server has the session setting that picks the cipher.
        no_setting = {"AES_ENCRYPT", "AES_DECRYPT", "KDF"} if "block_encryption_mode" in lacking else set()
        self.assertEqual(sorted(flagged - set(varying) - set(self._UNOBSERVED) - no_setting), [], "stable built-ins, refused")

    # Calls of the functions that read block_encryption_mode, with the arguments that may pin it (MariaDB 11.2+).
    _ENCRYPTION_CALLS = (
        "AES_ENCRYPT('abc', 'kkkkkkkkkkkkkkkk')", "AES_ENCRYPT(5, 'kkkkkkkkkkkkkkkk', 'iiiiiiiiiiiiiiii')",
        "AES_ENCRYPT('abc', 'kkkkkkkkkkkkkkkk', 'iiiiiiiiiiiiiiii', 'aes-128-cbc')",
        "AES_ENCRYPT('abc', 'kkkkkkkkkkkkkkkk', NULL, 'aes-128-ecb')",
        "AES_ENCRYPT(5, 'kkkkkkkkkkkkkkkk', 'iiiiiiiiiiiiiiii', 'aes-256-cbc')",
        "AES_ENCRYPT('abc', 'kkkkkkkkkkkkkkkk', 'iiiiiiiiiiiiiiii', 'hkdf', 'salt')",
        "AES_DECRYPT(AES_ENCRYPT('abc', 'k'), 'k')", "AES_DECRYPT(AES_ENCRYPT('abc', 'k', 'iiiiiiiiiiiiiiii', 'aes-128-cbc'), 'k', 'iiiiiiiiiiiiiiii', 'aes-128-cbc')",
        "KDF('pw', 'salt')", "KDF('pw', 'salt', 'info', 'hkdf')", "KDF('pw', 'salt', 'info', 'hkdf', 128)",
        "KDF('pw', 'salt', 'info', 'hkdf', 256)", "KDF('pw', 'salt', 1000, 'pbkdf2_hmac')", "KDF('pw', 'salt', 1000, 'pbkdf2_hmac', 128)",
    )

    def test_encryption_calls_are_refused_exactly_when_the_session_picks_the_cipher(self) -> None:
        """Per server version: a call is refused exactly when two sessions with another block_encryption_mode get
        another result (a call the server rejects, or that answers NULL in both, shows nothing and is skipped)."""
        from urllib.parse import urlparse

        import pymysql


        engine = detect_engine_version(self.conn, hint_dialect=Dialect.MYSQL)
        p = urlparse(os.environ["MYSQL_DSN"])
        sessions = [
            pymysql.connect(host=p.hostname or "127.0.0.1", port=p.port or 3306, user=p.username or "root", password=p.password or "",
                            database=self.database, autocommit=True)
            for _ in range(2)
        ]
        try:
            cur = [s.cursor() for s in sessions]
            try:
                cur[1].execute("SET SESSION block_encryption_mode = 'aes-256-cbc'")
            except pymysql.err.MySQLError:  # nothing varies: no call may be refused
                self.assertFalse(first_nondeterministic_use("SELECT HEX(AES_ENCRYPT('a', 'k')) FROM t", Dialect.MYSQL, engine=engine))
                return
            pinned, varying = [], []
            for call in self._ENCRYPTION_CALLS:
                sql = f"SELECT HEX({call}) AS r"
                results = []
                for c in cur:
                    try:
                        c.execute(sql)
                        results.append(c.fetchall())
                    except pymysql.err.MySQLError as exc:  # an error that only one mode raises is a difference too
                        results.append(("error", exc.args[0]))
                if results[0] == results[1] and (results[0][0] == "error" or results[0][0][0] is None):
                    continue  # rejected by the server whatever the mode, or NULL in both: nothing to observe
                varies = results[0] != results[1]
                (varying if varies else pinned).append(call)
                flagged = first_nondeterministic_use(f"{sql} FROM t", Dialect.MYSQL, engine=engine) is not None
                self.assertEqual(flagged, varies, f"{call}: the sessions {'differ' if varies else 'agree'}")
            self.assertGreaterEqual(len(varying), 3)
            version = tuple(int(part) for part in sessions[0].server_version.split("-")[0].split(".")[:2])
            if self.mariadb and version >= (11, 2):  # the server takes the mode and the width as arguments
                self.assertTrue(pinned, "no call pinned the cipher")
        finally:
            for s in sessions:
                s.close()

    # Calls by what they depend on, and the ways the planner meets them.
    _CALLS = {
        "clock": (
            "NOW()", "NOW(6)", "now()", "SYSDATE()", "CURRENT_TIMESTAMP", "CURRENT_TIMESTAMP()", "CURRENT_TIMESTAMP(3)", "CURDATE()",
            "CURRENT_DATE", "CURTIME()", "CURRENT_TIME", "UTC_TIMESTAMP()", "UTC_DATE", "UTC_DATE()", "UTC_TIME", "LOCALTIME",
            "LOCALTIME()", "LOCALTIMESTAMP", "LOCALTIMESTAMP(6)", "UNIX_TIMESTAMP()", "`now`()",
        ),
        "random": ("RAND()", "RAND(3)", "UUID()", "UUID_SHORT()", "RANDOM_BYTES(4)"),
        "connection": (
            "LAST_INSERT_ID()", "LAST_INSERT_ID(5)", "ROW_COUNT()", "FOUND_ROWS()", "CONNECTION_ID()", "DATABASE()", "SCHEMA()",
            "USER()", "CURRENT_USER", "CURRENT_USER()", "SESSION_USER()", "SYSTEM_USER()", "IS_USED_LOCK('a')", "IS_FREE_LOCK('a')",
            "GET_LOCK('a', 0)", "RELEASE_LOCK('a')", "SLEEP(0)", "BENCHMARK(1, 1)",
        ),
        "variable": (
            "@x", "@@sql_mode", "@@session.time_zone", "@@global.max_connections", "@@version", "(@x := 1)", "@`odd name`",
        ),
        "time_zone": ("FROM_UNIXTIME(t.v)", "FROM_UNIXTIME(t.v, '%Y')", "UNIX_TIMESTAMP('2024-01-01 10:00:00')", "UNIX_TIMESTAMP(t.v)"),
    }
    _WRAPPERS = (
        "{c}", "({c})", "COALESCE({c}, 0)", "CAST({c} AS CHAR)", "CONCAT('a', {c})", "IF(t.v > 0, {c}, 1)", "(SELECT {c})",
        "{c} IS NULL", "-({c})", "CASE WHEN t.v > 0 THEN {c} END", "JSON_ARRAY({c})", "GREATEST({c}, 0)",
    )
    _POSITIONS = (
        "SELECT t.id, {e} AS a FROM t",
        "SELECT t.id FROM t WHERE {e} IS NOT NULL",
        "SELECT t.g, COUNT(*) AS n FROM t GROUP BY t.g HAVING MAX({e}) IS NOT NULL",
        "SELECT t.g, MAX({e}) AS m FROM t GROUP BY t.g",
        "SELECT t.g, COUNT(*) AS n FROM t GROUP BY t.g ORDER BY {e}, t.g LIMIT 2",
        "SELECT t.id FROM t JOIN t AS u ON u.id = t.id AND {e} IS NOT NULL",
        "SELECT t.id, (SELECT MAX({e}) FROM t AS u WHERE u.id <= t.id) AS a FROM t",
        "WITH c AS (SELECT t.id, {e} AS a FROM t) SELECT * FROM c",
        "SELECT d.id FROM (SELECT t.id, {e} AS a FROM t) AS d",
        "SELECT t.id FROM t UNION ALL SELECT {e} FROM t",
        "SELECT t.id, ROW_NUMBER() OVER (ORDER BY {e}) AS r FROM t",
        "SELECT t.id, SUM(t.v) OVER (PARTITION BY {e}) AS r FROM t",
    )

    def test_session_and_clock_dependent_expressions_are_refused_everywhere(self) -> None:
        from matview import generate_materialized_view

        rng = random.Random(20261206)
        decks: dict = {}

        def deal(key: str, options: Sequence[str]) -> str:
            if not decks.get(key):
                decks[key] = rng.sample(list(options), len(options))
            return decks[key].pop()

        schema = "CREATE TABLE t (id INT PRIMARY KEY, g INT, v INT);"
        dialect = "mariadb:11.8" if self.mariadb else "mysql:8.4"
        reached: set = set()
        cases: List[Tuple[str, str]] = []  # (expression kind, view)
        for kind, calls in self._CALLS.items():
            for call in calls:  # every call, each in a dealt wrapper and position
                wrapper, position = deal("wrapper", self._WRAPPERS), deal("position", self._POSITIONS)
                reached |= {kind, wrapper, position}
                cases.append((call, position.format(e=wrapper.format(c=call))))
        # Every wrapper and position meets every kind of call.
        for position in self._POSITIONS:
            for wrapper in self._WRAPPERS:
                kind = deal("kind", list(self._CALLS))
                call = deal(f"call:{kind}", self._CALLS[kind])
                cases.append((call, position.format(e=wrapper.format(c=call))))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            for call, sql in cases:
                with self.subTest(sql=sql):
                    with self.assertRaises(EngineLimitationError) as refused:
                        generate_materialized_view(schema, f"CREATE VIEW nd AS {sql}", dialect=dialect)
                    self.assertIn("NONDETERMINISTIC_EXPR", {lim.code for lim in refused.exception.limitations})
            # The registration path refuses the same way, before it creates anything.
            mgr = MaterializedViewManager(self.conn)
            for i, position in enumerate(self._POSITIONS):
                sql = position.format(e=self._WRAPPERS[i].format(c=self._CALLS["clock"][i]))
                with self.subTest(registered=sql):
                    with self.assertRaises(EngineLimitationError) as refused:
                        mgr.register_view(f"CREATE VIEW nd_{i} AS {sql}")
                    self.conn.rollback()
                    self.assertIn("NONDETERMINISTIC_EXPR", {lim.code for lim in refused.exception.limitations})
        cur = self.conn.cursor()
        cur.execute("SHOW TRIGGERS")
        self.assertEqual(cur.fetchall(), ())
        self.assertGreaterEqual(len(reached), len(self._CALLS) + len(self._WRAPPERS) + len(self._POSITIONS))

    def _second_session(self) -> Any:
        """Another connection to the test's database, committing each statement."""
        from urllib.parse import urlparse

        import pymysql

        p = urlparse(os.environ["MYSQL_DSN"])
        return pymysql.connect(host=p.hostname or "127.0.0.1", port=p.port or 3306, user=p.username or "root",
                               password=p.password or "", database=self.database, autocommit=True)

    def test_remedies_register_and_match_across_sessions(self) -> None:
        """The advice the refusals give: store the writer's value in a column, or compute in UTC."""
        cur = self.conn.cursor()
        cur.execute("CREATE TABLE ev (id INT PRIMARY KEY, at DATETIME, tag VARCHAR(40), secs BIGINT)")
        self.conn.commit()
        sql = (
            "SELECT id, at, tag, CAST(DATE_ADD('1970-01-01 00:00:00', INTERVAL secs SECOND) AS DATETIME) AS utc FROM ev"
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            MaterializedViewManager(self.conn, ignore_limitations=True).register_view(f"CREATE VIEW ev_mv AS {sql}")
        writer = self._second_session()
        try:
            wc = writer.cursor()
            wc.execute("SET time_zone = '+10:00'")
            wc.execute("INSERT INTO ev VALUES (1, NOW(), CONNECTION_ID(), 86400), (2, UTC_TIMESTAMP(), USER(), 0)")
            cur.execute("SET time_zone = '-07:00'")
            wc.execute("SET time_zone = '+01:00'")
            wc.execute("UPDATE ev SET secs = secs + 3600 WHERE id = 1")
            for _ in range(2):
                cur.execute("SELECT * FROM ev_mv ORDER BY id")
                stored = cur.fetchall()
                cur.execute(f"{sql} ORDER BY id")
                self.assertEqual(stored, cur.fetchall())
                cur.execute("SET time_zone = '+00:00'")
        finally:
            writer.close()
            cur.execute("SET time_zone = DEFAULT")

    # Berlin's clocks read 02:30 at both instants: only the stored epoch tells them apart.
    _FALL_BACK = ("2024-10-27 00:30:00", "2024-10-27 01:30:00")
    _STORED_EPOCH_VIEWS = (
        "SELECT id, UNIX_TIMESTAMP(ts) AS e, UNIX_TIMESTAMP((ev.ts6)) AS e6 FROM ev",
        "SELECT id, CAST(DATE_ADD('1970-01-01 00:00:00', INTERVAL UNIX_TIMESTAMP(ts) SECOND) AS DATETIME) AS utc FROM ev",
        "SELECT id FROM ev WHERE UNIX_TIMESTAMP(ts) > 1729990800",
        "SELECT g, COUNT(*) AS n, MIN(UNIX_TIMESTAMP(ts)) AS lo, MAX(UNIX_TIMESTAMP(ts)) AS hi FROM ev GROUP BY g",
        "SELECT UNIX_TIMESTAMP(ts) AS e, COUNT(*) AS n FROM ev GROUP BY UNIX_TIMESTAMP(ts)",
        "SELECT DISTINCT UNIX_TIMESTAMP(ts) AS e FROM ev",
        "SELECT ev.id, UNIX_TIMESTAMP(ev.ts) AS e, k.label FROM ev JOIN k ON k.g = ev.g",
        "SELECT id, MAX(UNIX_TIMESTAMP(ts)) OVER (PARTITION BY g) AS m FROM ev",
        "SELECT k.g FROM k WHERE EXISTS (SELECT 1 FROM ev WHERE ev.g = k.g AND UNIX_TIMESTAMP(ev.ts) > 1729990800)",
        # The rewrite a refused UNIX_TIMESTAMP of a DATETIME that holds UTC names.
        "SELECT id, TIMESTAMPDIFF(SECOND, '1970-01-01 00:00:00', at) AS e FROM ev",
        # Exact sums: the engine types them DECIMAL (whole seconds, and the
        # fractions of a TIMESTAMP(6)), so they are not floating point.
        "SELECT g, SUM(UNIX_TIMESTAMP(ts)) AS s FROM ev GROUP BY g",
        "SELECT g, SUM(UNIX_TIMESTAMP(ts6)) AS s FROM ev GROUP BY g",
        "SELECT g, SUM(CAST(UNIX_TIMESTAMP(ts) AS SIGNED)) AS s FROM ev GROUP BY g",
        # The rewrite a refused FROM_UNIXTIME names.
        "SELECT id, CAST(DATE_ADD('1970-01-01 00:00:00', INTERVAL secs SECOND) AS DATETIME) AS utc FROM ev",
    )

    def test_unix_timestamp_of_a_timestamp_column_and_the_named_rewrites_match_across_zones(self) -> None:
        """UNIX_TIMESTAMP of a stored TIMESTAMP ignores every session's zone, a DST one included; of a
        DATETIME it does not, so it stays refused with a rewrite. Every accepted view and named rewrite is
        maintained by writers and compared by readers in zones that differ."""
        cur = self.conn.cursor()
        cur.execute("CREATE TABLE ev (id INT PRIMARY KEY, g INT, at DATETIME, ts TIMESTAMP NULL, "
                    "ts6 TIMESTAMP(6) NULL, secs BIGINT)")
        # A group-key index: an exact (DECIMAL) SUM is recomputed per group
        # with a locking read (MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX).
        cur.execute("CREATE INDEX ev_g ON ev (g)")
        cur.execute("CREATE TABLE k (g INT PRIMARY KEY, label INT)")
        cur.execute("INSERT INTO k VALUES (1, 10), (2, 20)")
        cur.execute("SET time_zone = '+00:00'")
        first, second = self._FALL_BACK
        cur.execute(f"INSERT INTO ev VALUES (1, 1, '{first}', '{first}', '{first}.25', 5), "
                    f"(2, 1, '{second}', '{second}', '{second}.75', 3600)")
        self.conn.commit()
        try:
            cur.execute("SET time_zone = 'Europe/Berlin'")  # registration and backfill under DST too
            readings = {}
            for zone in ("+00:00", "Europe/Berlin"):
                cur.execute(f"SET time_zone = '{zone}'")
                cur.execute("SELECT UNIX_TIMESTAMP(at), UNIX_TIMESTAMP(ts) FROM ev ORDER BY id")
                readings[zone] = list(zip(*cur.fetchall()))
            self.assertNotEqual(readings["+00:00"][0], readings["Europe/Berlin"][0], "DATETIME: converted per session")
            self.assertEqual(readings["+00:00"][1], readings["Europe/Berlin"][1], "TIMESTAMP: the stored epoch")
            self.conn.commit()
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                manager = MaterializedViewManager(self.conn)
                for call, rewrite in (
                    ("UNIX_TIMESTAMP(at)", "TIMESTAMPDIFF(SECOND, '1970-01-01 00:00:00', c)"),
                    ("UNIX_TIMESTAMP(MAX(ts))", "TIMESTAMP column read directly"),
                    ("UNIX_TIMESTAMP(COALESCE(ts, ts6))", "TIMESTAMP column read directly"),
                    ("FROM_UNIXTIME(secs)", "CAST(DATE_ADD('1970-01-01 00:00:00', INTERVAL c SECOND) AS DATETIME)"),
                ):
                    with self.assertRaises(EngineLimitationError) as refused:
                        manager.register_view(f"CREATE VIEW bad_mv AS SELECT id, {call} AS e FROM ev GROUP BY id")
                    self.assertIn(rewrite, str(refused.exception), call)
                    self.conn.rollback()
                manager = MaterializedViewManager(self.conn, ignore_limitations=True)
                for i, sql in enumerate(self._STORED_EPOCH_VIEWS):
                    plan = manager.register_view(f"CREATE VIEW ev_mv{i} AS {sql}")
                    self.assertNotIn("NONDETERMINISTIC_EXPR", [lim.code for lim in plan.limitations], sql)
            self.conn.commit()

            def compare(context: str) -> None:
                for zone in ("Europe/Berlin", "+00:00", "-07:00"):
                    cur.execute(f"SET time_zone = '{zone}'")
                    for i, sql in enumerate(self._STORED_EPOCH_VIEWS):
                        cur.execute(f"SELECT * FROM ev_mv{i}")
                        stored = sorted(map(repr, cur.fetchall()))
                        cur.execute(sql)
                        self.assertEqual(stored, sorted(map(repr, cur.fetchall())), f"{sql}\n{zone} after {context}")
                    self.conn.commit()

            compare("population")
            writer = self._second_session()
            try:
                wc = writer.cursor()
                for zone, statement in (
                    ("Europe/Berlin", "UPDATE ev SET secs = secs + 1 WHERE id = 2"),
                    ("Europe/Berlin", "UPDATE ev SET g = 2 WHERE id = 2"),
                    ("+00:00", f"INSERT INTO ev VALUES (3, 2, '{second}', '{second}', '{second}.5', 0)"),
                    ("Europe/Berlin", "UPDATE ev SET g = 1"),
                    ("Europe/Berlin", "INSERT INTO ev VALUES (4, 1, NOW(), NOW(), NOW(6), 7), (5, 2, NULL, NULL, NULL, NULL)"),
                    ("+10:00", "INSERT INTO ev VALUES (1, 2, NULL, NULL, NULL, 9) ON DUPLICATE KEY UPDATE g = 2"),
                    ("Europe/Berlin", "DELETE FROM ev WHERE id = 3"),
                ):
                    wc.execute(f"SET time_zone = '{zone}'")
                    wc.execute(statement)
                    compare(f"{statement} written in {zone}")
            finally:
                writer.close()
        finally:
            cur.execute("SET time_zone = DEFAULT")

    # Views that only copy a TIMESTAMP: the same in every zone, one with a DST fold included.
    _ZONE_COPY_VIEWS = (
        "SELECT id, ts FROM ev",
        "SELECT * FROM ev",
        "SELECT id, COALESCE(ts2, ts) AS c, IF(g > 1, ts, ts2) AS i FROM ev WHERE ts2 IS NOT NULL",
        "SELECT d.id, d.x FROM (SELECT id, ts AS x FROM ev) AS d",
        "SELECT id, ts FROM ev UNION ALL SELECT id, ts2 FROM ev",
    )
    # Uses of a TIMESTAMP that give one answer in every fixed time zone; each was compared with the live view on
    # MySQL 8.4 and MariaDB 11.8 before the rule was written.
    _ZONE_FREE_VIEWS = (
        "SELECT g, MAX(ts) AS m, MIN(ts) AS n, COUNT(ts) AS c FROM ev GROUP BY g",
        "SELECT ts, COUNT(*) AS n FROM ev GROUP BY ts",
        "SELECT DISTINCT ts FROM ev",
        "SELECT g, COUNT(DISTINCT ts) AS n FROM ev GROUP BY g",
        "SELECT id, COALESCE(ts2, ts) AS c, GREATEST(ts, ts2) AS h, IF(g > 1, ts, ts2) AS i FROM ev",
        "SELECT id, TIMESTAMPDIFF(DAY, ts, ts2) AS d, SECOND(ts) AS s, ISNULL(ts) AS u, LENGTH(ts) AS l FROM ev",
        "SELECT id FROM ev WHERE ts < ts2 OR ts + INTERVAL 1 HOUR > ts2 OR ts > DATE_SUB(ts2, INTERVAL 1 DAY)",
        # The reader view computes these from the stored aggregates, in the reader's own zone.
        "SELECT g, DATE(MAX(ts)) AS d, HOUR(MIN(ts)) + COUNT(*) AS h FROM ev GROUP BY g",
        "SELECT g, COUNT(*) AS n FROM ev GROUP BY g HAVING MAX(ts) > '2024-07-01 10:00:00'",
    )
    # The rewrites the refusal names.
    _ZONE_REMEDY_VIEWS = (
        "SELECT id FROM ev WHERE UNIX_TIMESTAMP(ts) > 1719828000",
        "SELECT id, DATE(TIMESTAMP('1970-01-01 00:00:00') + INTERVAL UNIX_TIMESTAMP(ts) SECOND) AS d FROM ev",
    )
    # Each of these registered and differed from the live view before the rule.
    _ZONE_DEPENDENT_VIEWS = (
        "SELECT id, DATE(ts) AS d FROM ev",
        "SELECT id, HOUR(ts) AS h FROM ev",
        "SELECT id, MINUTE(ts) AS h FROM ev",
        "SELECT id, CAST(ts AS CHAR) AS c FROM ev",
        "SELECT id, ts + 0 AS c FROM ev",
        "SELECT id, ts + INTERVAL 1 HOUR AS c FROM ev",
        "SELECT id, COALESCE(ts2, at) AS c FROM ev",
        "SELECT id, TIMESTAMPDIFF(MONTH, ts, ts2) AS d FROM ev",
        "SELECT id, DATEDIFF(ts, ts2) AS d FROM ev",
        "SELECT id FROM ev WHERE ts > '2024-07-01 10:00:00'",
        "SELECT id FROM ev WHERE ts = at",
        "SELECT id FROM ev WHERE ts + INTERVAL 1 MONTH > ts2",
        "SELECT DATE(ts) AS d, COUNT(*) AS n FROM ev GROUP BY DATE(ts)",
        "SELECT ts, DATE(ts) AS d, COUNT(*) AS n FROM ev GROUP BY ts",
        "SELECT g, MAX(DATE(ts)) AS m FROM ev GROUP BY g",
        "SELECT g, GROUP_CONCAT(ts ORDER BY id) AS c FROM ev GROUP BY g",
        "SELECT d.id, DATE(d.x) AS y FROM (SELECT id, ts AS x FROM ev) AS d",
        "SELECT id, ts FROM ev UNION ALL SELECT id, at FROM ev",
    )

    def test_timestamp_views_match_every_fixed_zone_or_are_refused_with_a_rewrite(self) -> None:
        # Written through fixed zones only: a view that compares rows follows a DST writer's wall time.
        self._check_timestamp_views(self._ZONE_FREE_VIEWS, "+02:00", ("+00:00", "+05:45", "-07:00"))

    def test_views_that_copy_timestamps_and_the_named_rewrites_match_through_a_dst_fold(self) -> None:
        views = self._ZONE_COPY_VIEWS + self._ZONE_REMEDY_VIEWS
        self._check_timestamp_views(views, "Europe/Berlin", ("+00:00", "+05:45", "-07:00", "Europe/Berlin"))

    def _check_timestamp_views(self, views: Sequence[str], dst: str, readers: Sequence[str]) -> None:
        """``views``, registered and filled in zone ``dst`` and written through several zones, equal the live view
        in every ``readers`` zone; the zone-dependent ones are refused."""
        cur = self.conn.cursor()
        cur.execute("CREATE TABLE ev (id INT PRIMARY KEY, g INT, ts TIMESTAMP NULL, ts2 TIMESTAMP NULL, at DATETIME)")
        cur.execute("CREATE INDEX ev_g ON ev (g)")
        cur.execute("CREATE INDEX ev_ts ON ev (ts)")
        cur.execute("SET time_zone = '+00:00'")
        first, second = self._FALL_BACK
        cur.execute(
            f"INSERT INTO ev VALUES (1, 1, '{first}', '{first}', '{first}'), (2, 1, '{second}', '{second}', '{first}'), "
            "(3, 2, '2024-01-30 23:00:00', '2024-02-29 23:30:00', NULL), "
            "(4, 2, '2024-01-29 23:00:00', '2024-02-29 20:00:00', '2024-01-29 23:00:00'), "
            "(5, 3, '2024-07-01 08:00:00', NULL, '2024-07-01 08:00:00')"
        )
        self.conn.commit()
        try:
            cur.execute(f"SET time_zone = '{dst}'")  # registration and backfill
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                strict = MaterializedViewManager(self.conn)
                for sql in self._ZONE_DEPENDENT_VIEWS:
                    with self.assertRaises(EngineLimitationError, msg=sql) as refused:
                        strict.register_view(f"CREATE VIEW bad_mv AS {sql}")
                    self.assertIn("NONDETERMINISTIC_EXPR", {lim.code for lim in refused.exception.limitations}, sql)
                    for text in ("converted to the zone of the session", "UNIX_TIMESTAMP(c)"):
                        self.assertIn(text, str(refused.exception), sql)
                    self.conn.rollback()
                manager = MaterializedViewManager(self.conn, ignore_limitations=True)
                for i, sql in enumerate(views):
                    plan = manager.register_view(f"CREATE VIEW ok_mv{i} AS {sql}")
                    self.assertNotIn("NONDETERMINISTIC_EXPR", [lim.code for lim in plan.limitations], sql)
            self.conn.commit()

            def session_zone() -> str:
                cur.execute("SELECT @@SESSION.time_zone")
                return str(cur.fetchone()[0])

            self.assertEqual(session_zone(), dst, "registration restores the caller's zone")

            def compare(context: str) -> None:
                for zone in readers:
                    cur.execute(f"SET time_zone = '{zone}'")
                    for i, sql in enumerate(views):
                        cur.execute(f"SELECT * FROM ok_mv{i}")
                        stored = sorted(map(repr, cur.fetchall()))
                        cur.execute(sql)
                        self.assertEqual(stored, sorted(map(repr, cur.fetchall())), f"{sql}\n{zone} after {context}")
                    self.conn.commit()

            compare("population")
            writer = self._second_session()
            try:
                wc = writer.cursor()
                for zone, statement in (
                    (dst, "UPDATE ev SET g = 2 WHERE id = 2"),
                    (dst, "UPDATE ev SET ts2 = ts WHERE id = 2"),
                    ("+05:45", f"INSERT INTO ev VALUES (6, 1, '2024-07-01 16:00:00', NULL, NULL)"),
                    ("-07:00", "UPDATE ev SET id = 7 WHERE id = 6"),
                    (dst, "UPDATE ev SET g = 3"),
                    ("+05:00", "DELETE FROM ev WHERE id = 1"),
                ):
                    wc.execute(f"SET time_zone = '{zone}'")
                    wc.execute(statement)
                    wc.execute("SELECT @@SESSION.time_zone")
                    self.assertEqual(wc.fetchone()[0], zone, f"the trigger restores the writer's zone: {statement}")
                    compare(f"{statement} written in {zone}")
                # A failing maintenance statement restores it too.
                wc.execute("SET time_zone = '+05:00'")
                wc.execute("DROP TABLE __matview_store_ok_mv0")
                with self.assertRaises(Exception):  # a change of a column the view reads: its body runs
                    wc.execute("UPDATE ev SET ts = ts + INTERVAL 1 SECOND")
                wc.execute("SELECT @@SESSION.time_zone")
                self.assertEqual(wc.fetchone()[0], "+05:00")
            finally:
                writer.close()
        finally:
            cur.execute("SET time_zone = DEFAULT")

    # In a DST session zone MySQL compares two instants of the repeated hour by their wall time.
    _WALL_TIME_VIEWS = (
        "SELECT id FROM f WHERE a = b",
        "SELECT id FROM f WHERE a < b",
        "SELECT g, COUNT(DISTINCT a) AS n FROM f GROUP BY g",
        "SELECT g, MIN(b) AS m FROM f GROUP BY g",
    )

    def test_a_dst_zone_compares_the_timestamps_of_a_view_by_wall_time(self) -> None:
        cur = self.conn.cursor()
        cur.execute("CREATE TABLE f (id INT PRIMARY KEY, a TIMESTAMP NULL, b TIMESTAMP NULL, g INT)")

        def write(*statements: str) -> None:
            # MariaDB rejects an offset in a literal, so only a UTC session can name the second 01:30.
            cur.execute("SET time_zone = '+00:00'" if self.mariadb else "SET time_zone = 'America/New_York'")
            offset = "" if self.mariadb else "+00:00"
            for statement in statements:
                cur.execute(statement.replace("{z}", offset))
            self.conn.commit()
            cur.execute("SET time_zone = 'America/New_York'")

        def register(prefix: str) -> None:
            cur.execute("SET time_zone = 'America/New_York'")
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                manager = MaterializedViewManager(self.conn, ignore_limitations=True)
                for i, sql in enumerate(self._WALL_TIME_VIEWS):
                    manager.register_view(f"CREATE VIEW {prefix}{i} AS {sql}")
            self.conn.commit()

        def compare(context: str, prefixes: Sequence[str]) -> None:
            for prefix in prefixes:
                for i, sql in enumerate(self._WALL_TIME_VIEWS):
                    cur.execute(f"SELECT * FROM {prefix}{i}")
                    stored = sorted(map(repr, cur.fetchall()))
                    cur.execute(sql)
                    self.assertEqual(stored, sorted(map(repr, cur.fetchall())), f"{sql}\n{prefix} after {context}")
            self.conn.commit()

        try:
            register("by_trigger")
            write(
                "INSERT INTO f VALUES (1, '2024-11-03 05:30:00{z}', '2024-11-03 06:30:00{z}', 1), "
                "(2, '2024-11-03 06:30:00{z}', '2024-11-03 06:30:00{z}', 1)"
            )
            register("by_population")
            prefixes = ("by_trigger", "by_population")
            compare("the insert", prefixes)
            if not self.mariadb:
                # 01:50 then 01:10 on the wall. MariaDB's MIN over these differs from the live view (TODO.md).
                write(
                    "INSERT INTO f VALUES (3, '2024-11-03 05:50:00{z}', '2024-11-03 05:50:00{z}', 2), "
                    "(4, '2024-11-03 06:10:00{z}', '2024-11-03 06:10:00{z}', 2)"
                )
                compare("instants whose wall times are reversed", prefixes)
            for statement in ("UPDATE f SET g = 3 WHERE id = 1", "DELETE FROM f WHERE id = 2"):
                cur.execute(statement)
                self.conn.commit()
                compare(statement, prefixes)
        finally:
            cur.execute("SET time_zone = DEFAULT")

    def test_bulk_changes_and_repair_copy_timestamps_across_a_dst_fold(self) -> None:
        cur = self.conn.cursor()
        cur.execute("CREATE TABLE ev (id INT PRIMARY KEY, ts TIMESTAMP NULL)")
        sql = "SELECT id, ts FROM ev"
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                manager = MaterializedViewManager(self.conn, ignore_limitations=True)
                manager.register_view(f"CREATE VIEW fold_mv AS {sql}")
                cur.execute("SET time_zone = '+00:00'")
                first, second = self._FALL_BACK
                with manager.bulk_changes(["fold_mv"]):
                    cur.execute(f"INSERT INTO ev VALUES (1, '{first}'), (2, '{second}')")
                    cur.execute("SET time_zone = 'Europe/Berlin'")

                def check(context: str) -> None:
                    cur.execute("SELECT @@SESSION.time_zone")
                    self.assertEqual(cur.fetchone()[0], "Europe/Berlin", context)
                    cur.execute("SET time_zone = '+00:00'")
                    cur.execute("SELECT * FROM fold_mv ORDER BY id")
                    stored = cur.fetchall()
                    cur.execute(f"{sql} ORDER BY id")
                    self.assertEqual(stored, cur.fetchall(), context)
                    self.conn.commit()
                    cur.execute("SET time_zone = 'Europe/Berlin'")

                check("bulk_changes")
                manager.repair_view("fold_mv")
                check("repair_view")
        finally:
            cur.execute("SET time_zone = DEFAULT")

    def _check_views_in_one_zone(
        self, zone: str, tables: Sequence[str], views: Sequence[str], before: Sequence[str], after: Sequence[str]
    ) -> None:
        """``views`` equal the live view, read in ``zone``, when every session is in ``zone``: filled by the
        triggers (registered before ``before`` ran), filled by the population (registered after it), and after each
        of the ``after`` statements, which a second session runs."""
        cur = self.conn.cursor()
        for ddl in tables:
            cur.execute(ddl)
        self.conn.commit()
        try:
            cur.execute(f"SET time_zone = '{zone}'")

            def register(prefix: str) -> None:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    manager = MaterializedViewManager(self.conn, ignore_limitations=True)
                    for i, sql in enumerate(views):
                        plan = manager.register_view(f"CREATE VIEW {prefix}{i} AS {sql}")
                        self.assertNotIn("NONDETERMINISTIC_EXPR", [lim.code for lim in plan.limitations], sql)
                self.conn.commit()

            def compare(context: str) -> None:
                for prefix in ("by_trigger", "by_population"):
                    for i, sql in enumerate(views):
                        cur.execute(f"SELECT * FROM {prefix}{i}")
                        stored = sorted(map(repr, cur.fetchall()))
                        cur.execute(sql)
                        self.assertEqual(stored, sorted(map(repr, cur.fetchall())), f"{sql}\n{prefix} after {context}")
                self.conn.commit()

            register("by_trigger")
            for statement in before:
                cur.execute(statement)
            self.conn.commit()
            register("by_population")
            compare("the first rows")
            writer = self._second_session()
            try:
                wc = writer.cursor()
                wc.execute(f"SET time_zone = '{zone}'")
                for statement in after:
                    wc.execute(statement)
                    compare(statement)
            finally:
                writer.close()
        finally:
            cur.execute("SET time_zone = DEFAULT")

    def test_a_view_reading_the_seconds_of_a_timestamp_is_exact_in_a_zone_with_second_offsets(self) -> None:
        """Africa/Monrovia was 44 minutes 30 seconds behind UTC until 1972: SECOND(ts) is not the same in UTC."""
        self._check_views_in_one_zone(
            "Africa/Monrovia", ["CREATE TABLE a (id INT PRIMARY KEY, ts TIMESTAMP NULL)"],
            [
                "SELECT id, ts, SECOND(ts) AS s FROM a",
                "SELECT id, ts, EXTRACT(SECOND FROM ts) AS s FROM a",
                "SELECT id, ts, EXTRACT(MICROSECOND FROM ts) AS u, UNIX_TIMESTAMP(ts) AS e FROM a",
            ],
            ["INSERT INTO a VALUES (1, '1971-01-01 00:00:00')"],
            [
                "INSERT INTO a VALUES (2, '1971-06-01 12:00:30'), (3, NULL)",
                "UPDATE a SET ts = '1972-03-01 00:00:00' WHERE id = 1",
                "UPDATE a SET ts = '1970-06-05 05:05:05' WHERE id = 3",
                "DELETE FROM a WHERE id = 2",
            ],
        )

    def test_a_zone_read_beside_a_timestamp_copy_keeps_the_writers_zone(self) -> None:
        """A view that copies a TIMESTAMP is maintained in UTC only when nothing else in it reads the session's
        zone: a literal with an offset (MariaDB rejects one), CONVERT_TZ from the session's zone."""
        views = [
            "SELECT id, ts, CONVERT_TZ(at, 'SYSTEM', '+00:00') AS utc FROM c",
            "SELECT id, ts, at + INTERVAL 1 HOUR AS later FROM c",
        ]
        if not self.mariadb:
            views.append("SELECT id, ts, CAST('2024-07-01 10:00:00+00:00' AS DATETIME) AS k FROM c")
        self._check_views_in_one_zone(
            "Europe/Berlin", ["CREATE TABLE c (id INT PRIMARY KEY, ts TIMESTAMP NULL, at DATETIME)"], views,
            ["INSERT INTO c VALUES (1, '2024-07-01 00:00:00', '2024-07-01 11:00:00')"],
            [
                "INSERT INTO c VALUES (2, '2024-01-15 08:00:00', '2024-01-15 09:00:00')",
                "UPDATE c SET at = '2024-10-27 02:30:00' WHERE id = 1",
                "DELETE FROM c WHERE id = 2",
            ],
        )

    def test_a_virtual_generated_column_over_a_timestamp_is_read_in_the_writers_zone(self) -> None:
        """A VIRTUAL generated column is evaluated where it is read: a trigger pinned to UTC would compute
        ``CAST(ts AS CHAR)`` and ``HOUR(ts)`` in UTC while the live view computes them in the session's zone. A
        STORED one is a value written with the row, and a view that copies it is still maintained in UTC."""
        views = [
            "SELECT id, ts, g FROM vg",
            "SELECT * FROM vg",
            "SELECT id, ts FROM vg WHERE h = 12",
            "SELECT vg.id, ts, vu.k FROM vg JOIN vu ON vu.k = vg.g",
            "SELECT id, ts, s FROM vg",  # the STORED control
        ]
        self._check_views_in_one_zone(
            "Europe/Berlin",
            [
                "CREATE TABLE vg (id INT PRIMARY KEY, ts TIMESTAMP NULL, g VARCHAR(40) AS (CAST(ts AS CHAR)) VIRTUAL, "
                "h INT AS (HOUR(ts)) VIRTUAL, s INT AS (HOUR(ts)) STORED)",
                "CREATE TABLE vu (id INT PRIMARY KEY, k VARCHAR(40))",
            ],
            views,
            ["INSERT INTO vg (id, ts) VALUES (1, '2024-07-01 12:00:00')",
             "INSERT INTO vu VALUES (1, '2024-07-01 12:00:00'), (2, '2024-01-15 08:00:00')"],
            [
                "INSERT INTO vg (id, ts) VALUES (2, '2024-01-15 08:00:00'), (3, NULL)",
                "UPDATE vg SET ts = '2024-10-27 02:30:00' WHERE id = 1",
                "UPDATE vg SET ts = '2024-07-01 12:00:00' WHERE id = 3",
                "DELETE FROM vg WHERE id = 2",
            ],
        )

    def test_a_derived_column_is_a_timestamp_by_its_source_not_by_its_name(self) -> None:
        """``created`` is a TIMESTAMP of tm and a DATE of the derived table x: x.created compares like a DATE."""
        self._check_views_in_one_zone(
            "Europe/Berlin",
            [
                "CREATE TABLE u (id INT PRIMARY KEY, dt DATETIME)",
                "CREATE TABLE tm (id INT PRIMARY KEY, ts TIMESTAMP NULL, created TIMESTAMP NULL)",
            ],
            [
                "SELECT x.id, tm.ts FROM (SELECT id, DATE(dt) AS created FROM u) x JOIN tm ON tm.id = x.id "
                "WHERE x.created > '2024-01-01'",
                "WITH x AS (SELECT id, dt + INTERVAL 1 DAY AS created FROM u) "
                "SELECT x.id, tm.ts FROM x JOIN tm ON tm.id = x.id WHERE x.created > '2024-01-01'",
            ],
            ["INSERT INTO u VALUES (1, '2024-02-01 00:00:00'), (2, '2023-02-01 00:00:00')",
             "INSERT INTO tm VALUES (1, '2024-07-01 00:00:00', NULL), (2, '2024-07-01 00:00:00', NULL)"],
            ["UPDATE u SET dt = '2023-12-31 23:00:00' WHERE id = 1", "UPDATE u SET dt = '2024-03-01 00:00:00' WHERE id = 2",
             "UPDATE tm SET ts = '2024-10-27 01:30:00' WHERE id = 2"],
        )

    def test_distances_and_order_of_timestamps_match_in_one_zone_across_a_dst_gap(self) -> None:
        """The views the refusal admits, with a pair of instants on both sides of the spring-forward hour."""
        self._check_views_in_one_zone(
            "Europe/Berlin", ["CREATE TABLE g (id INT PRIMARY KEY, ts TIMESTAMP NULL, ts2 TIMESTAMP NULL)"],
            [
                "SELECT id, TIMESTAMPDIFF(HOUR, ts, ts2) AS h, TIMESTAMPDIFF(MINUTE, ts, ts2) AS m FROM g",
                "SELECT id, TIMESTAMPDIFF(SECOND, ts, ts2) AS s FROM g",
                "SELECT id FROM g WHERE ts + INTERVAL 1 HOUR > ts2",
            ],
            ["INSERT INTO g VALUES (1, '2024-03-31 01:30:00', '2024-03-31 03:30:00'), "
             "(2, '2024-03-30 12:00:00', '2024-03-31 12:00:00')"],
            ["INSERT INTO g VALUES (3, '2024-03-31 01:59:00', '2024-03-31 03:01:00'), (4, '2024-03-30 02:30:00', NULL)",
             "UPDATE g SET ts2 = '2024-03-31 05:00:00' WHERE id = 4", "UPDATE g SET ts = '2024-03-31 03:00:00' WHERE id = 1"],
        )

    def _restricted_user(self) -> None:
        """A user with only GRANT ALL ON <db>.* cannot read the server-wide
        function catalogs (MySQL performance_schema.user_defined_functions,
        MariaDB mysql.func / mysql.proc): built-ins need no lookup, and a
        stored function the user's own view calls is refused by the binder
        (from the view text, not from those catalogs)."""
        from urllib.parse import urlparse

        import pymysql

        cur = self.conn.cursor()
        user = self.database
        # Without SUPER, creating triggers with binary logging on needs
        # log_bin_trust_function_creators (MySQL 8.4 default: binlog on).
        cur.execute("SELECT @@GLOBAL.log_bin_trust_function_creators")
        self.trust_before = cur.fetchone()[0]
        cur.execute("SET GLOBAL log_bin_trust_function_creators = 1")
        cur.execute(f"CREATE USER '{user}'@'%' IDENTIFIED BY 'pw'")
        cur.execute(f"GRANT ALL ON {self.database}.* TO '{user}'@'%'")
        self.conn.commit()
        p = urlparse(os.environ["MYSQL_DSN"])
        conn = pymysql.connect(host=p.hostname or "127.0.0.1", port=p.port or 3306, user=user, password="pw",
                               database=self.database, autocommit=False)
        try:
            mgr = MaterializedViewManager(conn, ignore_limitations=True)
            with self.assertRaisesRegex(UnsupportedMaterializedViewError, "a stored function is called"):
                mgr.register_view("CREATE VIEW r_stored AS SELECT id, CRC32(v) AS a, iadd(v, 1) AS b FROM t")
            conn.rollback()
            # The same shapes with the built-ins only: the server's result
            # types (a CTE-widened DECIMAL UNION column, a DATE + INTERVAL a
            # static inference typed as DOUBLE, COALESCE(INT, INT) as DECIMAL)
            # are the live view's.
            cases = {
                "r_mixed": "SELECT id, CRC32(v) AS a, ABS(v + 1) AS b FROM t",
                "r_numeric": (
                    "WITH u AS ("
                    "SELECT id, CAST(1 AS DECIMAL(5,0)) AS x FROM t "
                    "UNION ALL SELECT id, CAST(2 AS DECIMAL(12,0)) AS x FROM t"
                    ") SELECT id, ABS(MAX(x)) AS udf, MIN(x) AS mn, SUM(x) AS total "
                    "FROM u GROUP BY id"
                ),
                "r_typed": (
                    "SELECT id, ABS(v + 1) AS udf, CAST('2024-01-02' AS DATE) + INTERVAL id DAY AS dd, "
                    "COALESCE(v, id) AS cv, v / 3 AS v3, CAST(id AS DECIMAL(9,3)) * 2 AS dx FROM t"
                ),
            }
            for name, sql in cases.items():
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    mgr.register_view(f"CREATE VIEW {name} AS {sql}")
            c = conn.cursor()
            c.execute("INSERT INTO t VALUES (100, 1, 5), (101, 2, NULL)")
            conn.commit()
            for name, sql in cases.items():
                mv, mv_t = _snap(c, f"SELECT * FROM {name}")
                mv_meta = _decimal_meta(c.description)
                live, live_t = _snap(c, sql)
                live_meta = _decimal_meta(c.description)
                self.assertEqual((mv, mv_t, mv_meta), (live, live_t, live_meta), name)
            conn.commit()
        finally:
            conn.close()


class OfflineTests(unittest.TestCase):
    """Offline generation has no catalog: a call of a function that is
    neither modelled nor a known built-in gets the exact full refresh; its
    type needs a CAST where the engine has typed columns."""

    def test_uses_of_a_timestamp_that_depend_on_the_session_zone(self) -> None:
        schemas = parse_table_schema(
            "CREATE TABLE ev (id INT PRIMARY KEY, g INT, ts TIMESTAMP NULL, ts2 TIMESTAMP(6) NULL, at DATETIME); "
            "CREATE TABLE u (id INT PRIMARY KEY, ts DATETIME)",
            dialect=Dialect.MYSQL,
        )

        def use(sql: str, mariadb: bool = False, later: bool = False) -> Optional[str]:
            engine = parse_engine_version("mariadb:11.8" if mariadb else "mysql:8.4")
            found = first_zone_dependent_timestamp_use(sql, schemas, engine, later)
            return None if found is None else found.text

        taken = MysqlTests._ZONE_COPY_VIEWS + MysqlTests._ZONE_FREE_VIEWS[:-2] + MysqlTests._ZONE_REMEDY_VIEWS + (
            "SELECT id, ts FROM u WHERE ts > '2024-01-01'",
            "SELECT u.ts FROM u JOIN ev ON ev.id = u.id WHERE ev.ts IS NOT NULL",
            "SELECT id FROM ev WHERE ts IN (SELECT ts2 FROM ev) AND ts BETWEEN ts2 AND ts2 + INTERVAL 1 DAY",
            "SELECT id, ROW_NUMBER() OVER (PARTITION BY g ORDER BY ts) AS r, LAG(ts) OVER (ORDER BY id) AS p FROM ev",
            "WITH c AS (SELECT g, MAX(ts) AS m FROM ev GROUP BY g) SELECT g, m FROM c",
            "SELECT id, CASE WHEN ts IS NULL THEN ts2 ELSE ts END AS c, EXTRACT(SECOND FROM ts) AS s FROM ev",
            "SELECT TIMESTAMP '2024-01-01 00:00:00' AS c, id FROM ev",
            # A derived column is judged by what it holds, not by a TIMESTAMP column of another table that shares its name.
            "SELECT x.id, ev.ts FROM (SELECT id, DATE(at) AS ts2 FROM ev) AS x JOIN ev ON ev.id = x.id "
            "WHERE x.ts2 > '2024-01-01'",
            "WITH x AS (SELECT id, at + INTERVAL 1 DAY AS ts FROM ev) SELECT id FROM x WHERE x.ts > '2024-01-01'",
        )
        for sql in taken:
            for mariadb in (False, True):
                with self.subTest(taken=sql, mariadb=mariadb):
                    self.assertIsNone(use(sql, mariadb))
        dependent = MysqlTests._ZONE_DEPENDENT_VIEWS + (
            "SELECT * FROM (SELECT ts + INTERVAL 1 HOUR AS x FROM ev) AS d",
            "WITH c (x) AS (SELECT ts FROM ev) SELECT YEAR(x) AS y FROM c",
            "SELECT id FROM ev WHERE ts IN ('2024-01-01 00:00:00', ts2)",
            "SELECT id, CASE ts WHEN at THEN 1 ELSE 0 END AS c FROM ev",
            "SELECT id, IFNULL(ts, '2024-01-01 00:00:00') AS c FROM ev",
            "SELECT id, CONCAT(ts, '') AS c FROM ev",
            "SELECT g, SUM(ts) AS s FROM ev GROUP BY g",
            "SELECT id, DATE_ADD(ts, INTERVAL 1 DAY) AS c FROM ev",
            "SELECT id, TIMESTAMPDIFF(SECOND, '1970-01-01 00:00:00', ts) AS c FROM ev",
            "SELECT ev.id FROM ev JOIN u USING (ts)",
            "SELECT g, DATE(MAX(ts)) AS d FROM ev GROUP BY g",  # computed when stored, unless read later
            "SELECT d.id FROM (SELECT id, ts + INTERVAL 1 HOUR AS w FROM ev) AS d WHERE d.w > '2024-01-01'",
            "SELECT d.id FROM (SELECT id, ts AS w FROM ev) AS d WHERE d.w > '2024-01-01'",
        )
        for sql in dependent:
            with self.subTest(dependent=sql):
                self.assertIsNotNone(use(sql))
        # Read later: the reader view computes what surrounds an aggregate, not the aggregate's argument.
        for sql in MysqlTests._ZONE_FREE_VIEWS[-2:]:
            with self.subTest(read_later=sql):
                self.assertIsNone(use(sql, later=True))
        for sql in ("SELECT g, MAX(DATE(ts)) AS m FROM ev GROUP BY g", "SELECT DATE(ts) AS d FROM ev GROUP BY DATE(ts)",
                    "SELECT g, MAX(ts + INTERVAL 1 HOUR) AS m FROM ev GROUP BY g"):
            with self.subTest(stored=sql):
                self.assertIsNotNone(use(sql, later=True))
        # MariaDB types NULLIF of two TIMESTAMPs as TIMESTAMP; MySQL does not.
        nullif = "SELECT id, NULLIF(ts, ts2) AS c FROM ev"
        self.assertEqual((use(nullif) is None, use(nullif, mariadb=True) is None), (False, True))
        # A literal with an offset against a TIMESTAMP: a trigger does not read it as the live view does (TODO.md).
        offset = "SELECT id FROM ev WHERE ts > '2024-07-01 10:00:00+00:00'"
        for mariadb in (False, True):
            self.assertIsNotNone(use(offset, mariadb))

    def test_the_planner_reports_a_zone_dependent_timestamp(self) -> None:
        ddl = "CREATE TABLE ev (id INT PRIMARY KEY, g INT, ts TIMESTAMP NULL)"
        for sql, refused, utc in (
            ("SELECT id, DATE(ts) AS d FROM ev", True, False),
            ("SELECT g, DATE(MAX(ts)) AS d FROM ev GROUP BY g", False, False),
            ("SELECT id FROM ev WHERE ts < ts", False, False),
            ("SELECT id, ts FROM ev", False, True),
            ("SELECT id, g FROM ev", False, False),
        ):
            with self.subTest(sql=sql), warnings.catch_warnings():
                warnings.simplefilter("ignore")
                plan = generate_materialized_view(
                    ddl, f"CREATE VIEW mv AS {sql}", dialect=Dialect.MYSQL, engine_version="mysql:8.4",
                    ignore_limitations=True,
                )
                self.assertEqual("NONDETERMINISTIC_EXPR" in [lim.code for lim in plan.limitations], refused)
                pinned = any("SET SESSION time_zone = '+00:00';" in ddl for ddl in plan.trigger_ddls)
                self.assertEqual((plan.utc_maintenance, pinned), (utc, utc))

    def test_only_a_view_that_copies_timestamps_is_maintained_in_utc(self) -> None:
        schemas = parse_table_schema(
            "CREATE TABLE ev (id INT PRIMARY KEY, g INT, ts TIMESTAMP NULL, ts2 TIMESTAMP NULL, at DATETIME)",
            dialect=Dialect.MYSQL,
        )
        copies = MysqlTests._ZONE_COPY_VIEWS + MysqlTests._ZONE_REMEDY_VIEWS[:1] + (
            "SELECT id, ts FROM ev WHERE ts IS NOT NULL AND g > 1",
            "SELECT id, CASE WHEN g > 1 THEN ts ELSE ts2 END AS c, IFNULL(ts, ts2) AS n FROM ev",
            "SELECT id, (ts) AS p, EXTRACT(MICROSECOND FROM ts) AS u, MICROSECOND(ts) AS m FROM ev",
            "SELECT id, ts, CAST('2024-01-01 00:00:00' AS DATETIME) AS k, at FROM ev WHERE at > '2024-01-01'",
            "SELECT d.id FROM (SELECT id, g AS ts2 FROM ev) AS d WHERE d.ts2 > 1",  # ts2 is a TIMESTAMP of ev, not of d
            "WITH c (x) AS (SELECT ts FROM ev) SELECT x AS y FROM c",
            "SELECT id, (SELECT e.ts FROM ev AS e WHERE e.id = ev.id) AS c FROM ev",
        )
        compares = tuple(
            sql for sql in MysqlTests._ZONE_FREE_VIEWS if "ts" in sql
        ) + (
            "SELECT id FROM ev WHERE ts = ts2",
            "SELECT id FROM ev WHERE ts IN (SELECT ts2 FROM ev)",
            "SELECT id, ts FROM ev ORDER BY ts LIMIT 1",
            "SELECT id, ts FROM ev ORDER BY 2 LIMIT 1",
            "SELECT DISTINCT ts AS x FROM ev",
            "SELECT ts AS x FROM ev UNION SELECT ts2 FROM ev",
            "SELECT ev.id FROM ev JOIN ev AS e USING (ts)",
            "SELECT ev.id FROM ev NATURAL JOIN ev AS e",
            "SELECT id, NULLIF(ts, ts2) AS c FROM ev",
            "SELECT id, CASE ts WHEN ts2 THEN 1 ELSE 0 END AS c FROM ev",
            "SELECT id FROM (SELECT id, ts AS x, ts2 AS y FROM ev) AS d WHERE x < y",
            "SELECT id FROM (SELECT g AS id, ts AS x FROM ev UNION ALL SELECT id, ts2 FROM ev) AS d WHERE x > x",
            "WITH c (p, q) AS (SELECT id, ts FROM ev) SELECT p FROM c WHERE q = q",
            "SELECT id, (SELECT e.ts FROM ev AS e WHERE e.id = ev.id) < ts AS c FROM ev",
            # Seconds differ in a zone with a historic offset of a fraction of a minute (Africa/Monrovia until 1972).
            "SELECT id, ts, SECOND(ts) AS s FROM ev",
            "SELECT id, ts, EXTRACT(SECOND FROM ts) AS s FROM ev",
            # Something else that reads the session's zone: the writer's zone is the one a reader of it computes.
            "SELECT id, ts, CAST('2024-07-01 10:00:00+00:00' AS DATETIME) AS k FROM ev",
            "SELECT id, ts FROM ev WHERE at < '2024-07-01 10:00:00+00:00'",
            "SELECT id, ts, CONVERT_TZ(at, 'SYSTEM', '+00:00') AS u FROM ev",
            "SELECT id, ts, UNIX_TIMESTAMP('2024-01-01 00:00:00') AS u FROM ev",
            "SELECT id, ts, UNIX_TIMESTAMP(ts + 0) AS u FROM ev",
            "SELECT id, ts, ABS(g) AS a FROM ev",
        )
        for sql in copies:
            with self.subTest(copies=sql):
                self.assertTrue(copies_timestamps_only(sql, schemas))
        for sql in compares:
            with self.subTest(compares=sql):
                self.assertFalse(copies_timestamps_only(sql, schemas))

    def test_only_a_view_that_may_read_a_virtual_generated_column_leaves_the_utc_pin(self) -> None:
        """The pin is refused on the view's own text: by the name of a VIRTUAL column, through a ``*`` or a derived
        table; a STORED column, a VIRTUAL one the view does not read and a table the view does not name keep it."""
        schemas = parse_table_schema(
            "CREATE TABLE vg (id INT PRIMARY KEY, ts TIMESTAMP NULL, g VARCHAR(40) AS (CAST(ts AS CHAR)) VIRTUAL, "
            "h INT AS (HOUR(ts)) STORED, k INT AS (id + 1)); CREATE TABLE pl (id INT PRIMARY KEY, ts TIMESTAMP NULL)",
            dialect=Dialect.MYSQL,
        )
        pinned = (
            "SELECT id, ts, h FROM vg", "SELECT id, ts FROM vg", "SELECT vg.id, ts FROM vg WHERE h = 12",
            "SELECT id, ts FROM pl", "SELECT * FROM pl",
            "SELECT pl.id, pl.ts FROM pl JOIN vg ON vg.h = pl.id", "SELECT pl.id, pl.ts FROM pl, vg",
        )
        left = (
            "SELECT id, ts, g FROM vg", "SELECT * FROM vg", "SELECT vg.* FROM vg", "SELECT id, ts, K FROM vg",
            "SELECT id, ts FROM vg WHERE g IS NOT NULL", "SELECT d.x, d.ts FROM (SELECT g AS x, ts FROM vg) AS d",
            "WITH c AS (SELECT id, ts, g FROM vg) SELECT id, ts FROM c",
            "SELECT pl.id, pl.ts FROM pl JOIN vg ON vg.g = pl.id", "SELECT pl.id, pl.ts, (SELECT g FROM vg LIMIT 1) FROM pl",
            "SELECT * FROM pl JOIN vg ON vg.id = pl.id",
        )
        for sql in pinned:
            with self.subTest(pinned=sql):
                self.assertTrue(copies_timestamps_only(sql, schemas))
        for sql in left:
            with self.subTest(left=sql):
                self.assertFalse(copies_timestamps_only(sql, schemas))

    def test_unix_timestamp_is_taken_only_of_a_timestamp_column_read_from_its_table(self) -> None:
        schemas = parse_table_schema(
            "CREATE TABLE t (id INT PRIMARY KEY, g INT, ts TIMESTAMP, t6 TIMESTAMP(6) NULL, dt DATETIME, "
            "gen TIMESTAMP AS (dt) VIRTUAL); CREATE TABLE u (id INT PRIMARY KEY, ts DATETIME)",
            dialect=Dialect.MYSQL,
        )
        taken = (
            "SELECT UNIX_TIMESTAMP(ts) FROM t", "SELECT unix_timestamp((t.t6)) FROM t",
            "SELECT id FROM t WHERE UNIX_TIMESTAMP(ts) > 1", "SELECT g, UNIX_TIMESTAMP(ts) AS ts FROM t",
            "SELECT UNIX_TIMESTAMP(a.ts) FROM t AS a JOIN u ON u.id = a.id",
            "SELECT id FROM u WHERE EXISTS (SELECT 1 FROM t WHERE UNIX_TIMESTAMP(t.ts) > u.id)",
            "SELECT UNIX_TIMESTAMP(ts) AS e, COUNT(*) FROM t GROUP BY UNIX_TIMESTAMP(ts)",
        )
        refused = (
            "SELECT UNIX_TIMESTAMP(dt) FROM t", "SELECT UNIX_TIMESTAMP(gen) FROM t",
            "SELECT UNIX_TIMESTAMP(missing) FROM t", "SELECT UNIX_TIMESTAMP(ts) FROM nowhere",
            "SELECT UNIX_TIMESTAMP(MAX(ts)) FROM t", "SELECT UNIX_TIMESTAMP(COALESCE(ts, ts)) FROM t",
            "SELECT UNIX_TIMESTAMP('2024-01-01') FROM t", "SELECT UNIX_TIMESTAMP(ts, 1) FROM t",
            "SELECT UNIX_TIMESTAMP(u.ts) FROM t JOIN u ON u.id = t.id", "SELECT UNIX_TIMESTAMP(ts) FROM other.t",
            "SELECT UNIX_TIMESTAMP(other.t.ts) FROM t", "SELECT UNIX_TIMESTAMP(d.ts) FROM (SELECT ts FROM t) AS d",
            "WITH t AS (SELECT dt AS ts FROM t) SELECT UNIX_TIMESTAMP(ts) FROM t",
            "SELECT UNIX_TIMESTAMP(ts) FROM t UNION SELECT id FROM u",
            "SELECT UNIX_TIMESTAMP(ts), COUNT(*) FROM t GROUP BY ts",
            "SELECT MAX(dt) AS ts FROM t GROUP BY g HAVING UNIX_TIMESTAMP(ts) > 0",
            "SELECT UNIX_TIMESTAMP(ts), FROM_UNIXTIME(id) FROM t",
        )
        for sql in taken + refused:
            with self.subTest(sql=sql):
                found = first_nondeterministic_use(sql, Dialect.MYSQL, schemas)
                self.assertEqual(found is None, sql in taken, found)

    def test_builtin_aggregate_names_are_scoped_by_engine(self) -> None:
        from matview.aggregate_semantics import known_aggregate_names

        pg, my, maria, lite = (known_aggregate_names(d) for d in ("postgres", "mysql", "mariadb", "sqlite"))
        self.assertIn("RANGE_AGG", pg)
        self.assertIn("JSON_ARRAYAGG", pg & my & maria)
        self.assertIn("ST_COLLECT", my)
        self.assertIn("JSONB_GROUP_ARRAY", lite)
        # A name built in on one engine is an ordinary identifier elsewhere.
        self.assertFalse({"RANGE_AGG", "ARRAY_AGG", "ST_COLLECT", "JSON_ARRAYAGG"} & lite)
        self.assertFalse({"JSONB_GROUP_ARRAY", "RANGE_AGG"} & (my | maria))
        self.assertNotIn("JSONB_GROUP_ARRAY", pg)
        # No silent fallback to another engine's list.
        with self.assertRaises(ValueError):
            known_aggregate_names("tsql")

    def test_offline_unclassified_functions(self) -> None:
        from matview_sync import generate_materialized_view, parse_table_schema

        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER);"
        for dialect in ("sqlite", "postgres", "mysql"):
            plan = generate_materialized_view(
                parse_table_schema(schema, dialect=dialect),
                "CREATE VIEW mv AS SELECT id, CAST(my_fn(v) AS INTEGER) AS a FROM t",
                dialect=dialect, ignore_limitations=True,
            )
            self.assertEqual(plan.strategy, T3, dialect)
            self.assertEqual([d.code for d in plan.strategy_diagnostics], ["UNCLASSIFIED_FUNCTION_FULL_REFRESH"], dialect)
            # A known built-in stays catalog-free and incremental.
            builtin = {"sqlite": "abs(v)", "postgres": "abs(v)", "mysql": "CRC32(v)"}[dialect]
            plan = generate_materialized_view(
                parse_table_schema(schema, dialect=dialect),
                f"CREATE VIEW mv AS SELECT id, {builtin} AS a FROM t", dialect=dialect, ignore_limitations=True,
            )
            self.assertEqual(plan.strategy, T1, dialect)
        for dialect in ("postgres", "mysql"):
            with self.assertRaisesRegex(UnsupportedMaterializedViewError, r"CAST\(\.\.\. AS <type>\)"):
                generate_materialized_view(
                    parse_table_schema(schema, dialect=dialect),
                    "CREATE VIEW mv AS SELECT id, my_fn(v) AS a FROM t", dialect=dialect, ignore_limitations=True,
                )
        plan = generate_materialized_view(
            parse_table_schema(schema, dialect="sqlite"), "CREATE VIEW mv AS SELECT id, my_fn(v) AS a FROM t", dialect="sqlite"
        )
        self.assertEqual(plan.strategy, T3)  # SQLite: stored without affinity, no CAST needed


if __name__ == "__main__":
    unittest.main(verbosity=2)

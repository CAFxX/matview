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

import os
import re
import sqlite3
import tempfile
import unittest
import uuid
import warnings
from typing import Any, Callable, List, Optional, Sequence, Tuple

from matview_sync import (
    EngineLimitationError,
    EngineLimitationWarning,
    MaintenanceStrategy,
    MaterializedViewManager,
    UnsupportedMaterializedViewError,
)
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
        conn.create_function("py_twice", 1, lambda x: None if x is None else 2 * x)
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER)")
        conn.commit()
        return conn

    def test_postgres_only_aggregate_name_can_be_a_sqlite_scalar(self) -> None:
        # RANGE_AGG is a PostgreSQL built-in aggregate, not a SQLite one.
        # A SQLite application may register that spelling as an ordinary
        # scalar; the SQL-text classifier must defer to the SQLite catalog.
        with tempfile.TemporaryDirectory() as d:
            conn = self._conn(d)
            conn.create_function("range_agg", 1, lambda value: value)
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
            conn.create_function("lower", 1, lambda x: None if x is None else -x)
            conn.create_function("abs", 1, lambda x: 7)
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
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER, changes INTEGER)")
        conn.execute(f"CREATE VIEW pv_state AS SELECT id, {call} AS a FROM t")
        conn.execute('CREATE TABLE w (k INTEGER PRIMARY KEY, "now" INTEGER)')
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
            "SELECT id, datetime(v, 'unixepoch', 'subsec') AS d, date(v || 'now') AS e, strftime('now', v) AS f FROM t",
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
    """Without a catalog to ask, an unclassifiable function may be an
    aggregate or a scalar: the view is maintained by the exact full refresh
    of the original query and the fallback is announced
    (UNCLASSIFIED_FUNCTION_FULL_REFRESH) -- never a text guess, never a
    refusal."""

    def test_unclassifiable_function_gets_the_exact_full_refresh(self) -> None:
        from matview.diagnostics import MatviewDiagnosticWarning

        with tempfile.TemporaryDirectory() as d:
            conn = sqlite3.connect(os.path.join(d, "db.sqlite"), factory=_NoFunctionListConnection)
            try:
                conn.create_function("py_twice", 1, lambda x: None if x is None else 2 * x)
                conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER)")
                conn.execute("INSERT INTO t VALUES (1, 1, 1), (2, 1, 2), (3, 2, NULL)")
                conn.commit()
                mgr = MaterializedViewManager(conn)
                sql = "SELECT id, py_twice(v) AS a FROM t"
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    plan = mgr.register_view(f"CREATE VIEW v_scalar AS {sql}")
                mine = [d for d in plan.strategy_diagnostics if d.code == "UNCLASSIFIED_FUNCTION_FULL_REFRESH"]
                self.assertEqual(len(mine), 1, plan.strategy_diagnostics)
                self.assertTrue(mine[0].message.startswith(
                    "exact result required: falling back to strategy full refresh of the original query. Why: function(s) PY_TWICE"
                ), mine[0].message)
                self.assertIn("PRAGMA function_list", mine[0].message)
                warned = [w.message.diagnostic.code for w in caught if isinstance(w.message, MatviewDiagnosticWarning)]
                self.assertIn("UNCLASSIFIED_FUNCTION_FULL_REFRESH", warned)
                self.assertEqual(plan.strategy, T3)
                conn.execute("UPDATE t SET v = 5 WHERE id = 3")
                conn.commit()
                self.assertEqual(sorted(conn.execute("SELECT * FROM v_scalar").fetchall()), sorted(conn.execute(sql).fetchall()))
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

        # A view without any function call (aggregates included: a user
        # function can shadow those too) needs no pg_proc read and stays exact.
        _drive(
            self,
            "postgres",
            self.conn,
            lambda sql: MaterializedViewManager(self.conn, dialect="postgres").register_view(sql),
            [("v_plain", "SELECT id, g, v FROM t WHERE v > 1", T1)],
        )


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
                "CREATE AGGREGATE FUNCTION isum(x INT) RETURNS INT BEGIN "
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
        cur.execute(f"DROP DATABASE IF EXISTS {self.database}")
        self.conn.commit()
        self.conn.close()

    def test_catalog_classified_functions(self) -> None:
        views = [
            # One view (each MySQL registration costs several DDL commits): a
            # stored scalar, the same function qualified by its database, and
            # a built-in sqlglot does not model (no lookup; server type).
            ("v_scalars", f"SELECT id, iadd(v, id) AS a, {self.database}.iadd(v, 1) AS b, CRC32(v) AS c FROM t", T1),
        ]
        if self.mariadb:  # MariaDB stored aggregate functions (CREATE AGGREGATE FUNCTION)
            views += [
                ("v_ungrouped", "SELECT isum(v) AS a FROM t", T3),
                ("v_key_arg", "SELECT g, COUNT(*) AS n, isum(g) AS a FROM t GROUP BY g", T3),
            ]
        # ignore_limitations acknowledges MYSQL_NO_TRUNCATE_TRIGGER only.
        mgr = MaterializedViewManager(self.conn, ignore_limitations=True)
        _drive(self, "mariadb" if self.mariadb else "mysql", self.conn, mgr.register_view, views)
        self._restricted_user()

    def _restricted_user(self) -> None:
        """A user with only GRANT ALL ON <db>.* cannot read the server-wide
        function catalogs (MySQL performance_schema.user_defined_functions,
        MariaDB mysql.func / mysql.proc): built-ins need no lookup, stored
        functions in information_schema.ROUTINES (MySQL) are classified, and
        the rest gets the exact full refresh, announced."""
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
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                plan = mgr.register_view("CREATE VIEW r_mixed AS SELECT id, CRC32(v) AS a, iadd(v, 1) AS b FROM t")
            # CRC32: built-in, no lookup. iadd: MySQL lists the user's own
            # routines in information_schema.ROUTINES (scalar); MariaDB keeps
            # them in mysql.proc, which this user cannot read, so the view gets
            # the exact full refresh, announced, naming only IADD.
            self.assertEqual(plan.strategy, T3 if self.mariadb else T1)
            mine = [d for d in plan.strategy_diagnostics if d.code == "UNCLASSIFIED_FUNCTION_FULL_REFRESH"]
            self.assertEqual(len(mine), 1 if self.mariadb else 0, plan.strategy_diagnostics)
            if mine:
                self.assertTrue(mine[0].message.startswith("exact result required: falling back to strategy full refresh"))
                self.assertIn("mysql.proc", mine[0].message)
                self.assertEqual(mine[0].expressions, ("IADD",))
            c = conn.cursor()
            c.execute("INSERT INTO t VALUES (100, 1, 5), (101, 2, NULL)")
            conn.commit()
            cases = [("r_mixed", "SELECT id, CRC32(v) AS a, iadd(v, 1) AS b FROM t")]
            if self.mariadb:
                # The restricted MariaDB account cannot read mysql.proc, so
                # IADD forces the exact full-refresh path. The CTE widens a
                # DECIMAL UNION column; MIN/SUM are modelled functions, but
                # their result types must follow the server's resolved CTE
                # type rather than the planner's first-arm inference.
                numeric_sql = (
                    "WITH u AS ("
                    "SELECT id, CAST(1 AS DECIMAL(5,0)) AS x FROM t "
                    "UNION ALL SELECT id, CAST(2 AS DECIMAL(12,0)) AS x FROM t"
                    ") SELECT id, iadd(MAX(x), 1) AS udf, MIN(x) AS mn, SUM(x) AS total "
                    "FROM u GROUP BY id"
                )
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    numeric_plan = mgr.register_view(f"CREATE VIEW r_numeric AS {numeric_sql}")
                self.assertEqual(numeric_plan.strategy, T3)
                self.assertTrue(
                    any(d.code == "UNCLASSIFIED_FUNCTION_FULL_REFRESH" for d in numeric_plan.strategy_diagnostics),
                    numeric_plan.strategy_diagnostics,
                )
                cases.append(("r_numeric", numeric_sql))
                # Modelled scalar expressions next to the unclassified call: the
                # static inference typed a DATE + INTERVAL as DOUBLE (20240103.0)
                # and COALESCE(INT, INT) as DECIMAL before the server types applied.
                typed_sql = (
                    "SELECT id, iadd(v, 1) AS udf, CAST('2024-01-02' AS DATE) + INTERVAL id DAY AS dd, "
                    "COALESCE(v, id) AS cv, v / 3 AS v3, CAST(id AS DECIMAL(9,3)) * 2 AS dx FROM t"
                )
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    typed_plan = mgr.register_view(f"CREATE VIEW r_typed AS {typed_sql}")
                self.assertEqual(typed_plan.strategy, T3)
                cases.append(("r_typed", typed_sql))
            for name, sql in cases:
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

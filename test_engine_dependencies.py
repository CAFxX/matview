#!/usr/bin/env python3
"""The tables a view's maintenance triggers are installed on come from the
engine (roadmap step M3, ``matview.binding``), not from matview's own reading
of the definition.

Every scenario registers a view with default settings and compares it with
the live view (the same definition as a plain view, on the same connection)
after the initial population and after each write: rows, multiplicities,
values and Python types exactly. The tables that carry the view's
maintenance triggers are read from the engine's own trigger catalog and
compared with the tables the scenario names by hand. SQLite always;
PostgreSQL with POSTGRES_DSN; MySQL or MariaDB with MYSQL_DSN.

Regressions of TODO.md "Restructure: engine-native binder" (M1 findings):
a CTE named like a base table; USING/NATURAL join columns (SQLite, MySQL,
MariaDB, also through a plain view); PostgreSQL partitions and inheritance;
views over views; schema-qualified and case-sensitive names.
"""

from __future__ import annotations

import os
import sqlite3
import unittest
import warnings
from typing import Any, Callable, FrozenSet, List, Optional, Sequence, Tuple
from unittest import mock
from urllib.parse import urlparse

from matview import binding, manager as manager_module
from matview_sync import MaterializedViewManager, UnsupportedMaterializedViewError

DEPENDENCY_CODE = "DEPENDENCY_MISMATCH_FULL_REFRESH"


class Engine:
    def __init__(self, label: str, connect: Callable[[], Any], engine: str) -> None:
        self.label = label
        self._connect = connect
        self.engine = engine

    def connect(self) -> Any:
        return self._connect()

    @property
    def server(self) -> bool:
        return self.engine != "sqlite"

    @property
    def accept(self) -> Tuple[str, ...]:
        # MySQL/MariaDB have no TRUNCATE trigger: always a limitation.
        return (
            ("MYSQL_NO_TRUNCATE_TRIGGER",)
            if self.engine in ("mysql", "mariadb")
            else ()
        )


def _engines() -> List[Engine]:
    out = [
        Engine(
            "sqlite",
            lambda: sqlite3.connect(":memory:", isolation_level=None),
            "sqlite",
        )
    ]
    pg_dsn = os.environ.get("POSTGRES_DSN")
    if pg_dsn:
        import psycopg2

        out.append(Engine("postgres", lambda: psycopg2.connect(pg_dsn), "postgres"))
    my_dsn = os.environ.get("MYSQL_DSN")
    if my_dsn:
        import pymysql

        u = urlparse(my_dsn)

        def my() -> Any:
            return pymysql.connect(
                host=u.hostname,
                port=u.port or 3306,
                user=u.username,
                password=u.password or "",
                database=u.path.lstrip("/"),
            )

        probe = my()
        cur = probe.cursor()
        cur.execute("SELECT VERSION()")
        version = str(cur.fetchone()[0])
        probe.close()
        out.append(
            Engine(
                "mariadb" if "mariadb" in version.lower() else "mysql",
                my,
                "mariadb" if "mariadb" in version.lower() else "mysql",
            )
        )
    return out


ENGINES = _engines()


def _run(conn: Any, sql: str) -> None:
    cur = conn.cursor()
    try:
        cur.execute(sql)
    finally:
        cur.close()


def _rows(conn: Any, sql: str) -> List[str]:
    """The rows of ``sql`` as a sorted multiset of reprs: values and their
    Python types compared exactly, row order ignored."""
    cur = conn.cursor()
    try:
        cur.execute(sql)
        return sorted(repr(tuple(r)) for r in cur.fetchall())
    finally:
        cur.close()


def _trigger_tables(
    e: Engine, conn: Any, trigger_names: Sequence[str]
) -> FrozenSet[Tuple[str, str]]:
    """(schema, table) of every table carrying one of ``trigger_names``, read
    from the engine's trigger catalog by the test itself."""
    names = list(trigger_names)
    if not names:
        return frozenset()
    cur = conn.cursor()
    try:
        if e.engine == "sqlite":
            cur.execute(
                f"SELECT 'main', tbl_name FROM main.sqlite_schema WHERE type = 'trigger' "
                f"AND name IN ({', '.join('?' for _ in names)})",
                names,
            )
        elif e.engine == "postgres":
            cur.execute(
                "SELECT n.nspname, c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE t.tgname = ANY(%s)",
                (names,),
            )
        else:
            cur.execute(
                "SELECT EVENT_OBJECT_SCHEMA, EVENT_OBJECT_TABLE FROM information_schema.TRIGGERS "
                f"WHERE TRIGGER_NAME IN ({', '.join('%s' for _ in names)})",
                names,
            )
        return frozenset((str(s), str(t)) for s, t in cur.fetchall())
    finally:
        cur.close()


class Scenario:
    """One registered view and its live twin on one connection."""

    def __init__(
        self,
        test: unittest.TestCase,
        e: Engine,
        setup: Sequence[str],
        select: str,
        teardown: Sequence[str] = (),
    ) -> None:
        self.test, self.e, self.select = test, e, select
        self.conn = e.connect()
        self.teardown = list(teardown)
        self.manager: Optional[MaterializedViewManager] = None
        self.closed = False
        for stmt in [*reversed(self.teardown), *setup]:
            _run(self.conn, stmt)
        self.commit()

    def commit(self) -> None:
        if self.e.server:
            self.conn.commit()

    def register(self, **kwargs: Any) -> Any:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.manager = MaterializedViewManager(self.conn)
            plan = self.manager.register_view(
                f"CREATE VIEW m3_mv AS {self.select}",
                accept_limitations=self.e.accept,
                **kwargs,
            )
        _run(self.conn, f"CREATE VIEW m3_live AS {self.select}")
        self.commit()
        self.plan = plan
        return plan

    def codes(self) -> List[str]:
        return [d.code for d in self.plan.strategy_diagnostics]

    def assert_exact(self, label: str) -> None:
        mv, live = (
            _rows(self.conn, "SELECT * FROM m3_mv"),
            _rows(self.conn, "SELECT * FROM m3_live"),
        )
        self.commit()
        self.test.assertEqual(
            mv, live, f"{self.e.label}: materialized view != live view after {label}"
        )

    def write(self, *stmts: str) -> None:
        for stmt in stmts:
            _run(self.conn, stmt)
            self.commit()
            self.assert_exact(stmt)

    def trigger_tables(self) -> FrozenSet[Tuple[str, str]]:
        found = _trigger_tables(self.e, self.conn, self.plan.trigger_names)
        self.commit()
        own = {
            n.lower()
            for n in (
                self.plan.view_name,
                self.plan.db_view_name,
                self.plan.backing_table_name,
                *self.plan.auxiliary_table_names,
            )
            if n
        }
        return frozenset(t for t in found if t[1].lower() not in own)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            if self.e.server:
                self.conn.rollback()
                if self.manager is not None:
                    try:
                        self.manager.drop_view("m3_mv")
                    except Exception:  # the scenario failed before registering
                        self.conn.rollback()
                for stmt in ["DROP VIEW IF EXISTS m3_live", *self.teardown]:
                    _run(self.conn, stmt)
                    self.commit()
        finally:
            self.conn.close()


def _scenario(
    test: unittest.TestCase,
    e: Engine,
    setup: Sequence[str],
    select: str,
    teardown: Sequence[str],
) -> Scenario:
    """A new scenario of ``test``; the previous one is closed first, so a
    failed subtest's view is dropped before the next registers its own."""
    previous: Optional[Scenario] = getattr(test, "_m3_scenario", None)
    if previous is not None:
        previous.close()
    s = Scenario(test, e, setup, select, teardown)
    setattr(test, "_m3_scenario", s)
    test.addCleanup(s.close)
    return s


def _main(e: Engine) -> str:
    return {"sqlite": "main", "postgres": "public"}.get(e.engine, "")


def _schema(e: Engine, conn: Any) -> str:
    if e.engine in ("mysql", "mariadb"):
        cur = conn.cursor()
        cur.execute("SELECT DATABASE()")
        db = str(cur.fetchone()[0])
        cur.close()
        return db
    return _main(e)


_AB_DROP = ["DROP TABLE IF EXISTS m3_b", "DROP TABLE IF EXISTS m3_a"]
_AB = [
    "CREATE TABLE m3_a (id INT PRIMARY KEY, g INT)",
    "CREATE TABLE m3_b (id INT PRIMARY KEY, a_id INT, qty INT)",
    "INSERT INTO m3_a VALUES (1, 1), (2, 2)",
    "INSERT INTO m3_b VALUES (1, 1, 10), (2, 2, 20)",
]
_JOIN = [
    "CREATE TABLE m3_a (id INT PRIMARY KEY, g INT)",
    "CREATE TABLE m3_b (id2 INT PRIMARY KEY, g INT, qty INT)",
    "INSERT INTO m3_a VALUES (1, 1), (2, 2)",
    "INSERT INTO m3_b VALUES (1, 1, 10), (2, 2, 20)",
]
_PV_DROP = ["DROP VIEW IF EXISTS m3_pv2", "DROP VIEW IF EXISTS m3_pv", *_AB_DROP]


class EngineDependencyTests(unittest.TestCase):
    def scenario(
        self, e: Engine, setup: Sequence[str], select: str, teardown: Sequence[str]
    ) -> Scenario:
        return _scenario(self, e, setup, select, teardown)

    def assert_watched(self, s: Scenario, *tables: str) -> None:
        schema = _schema(s.e, s.conn)
        s.commit()
        self.assertEqual(
            s.trigger_tables(), frozenset((schema, t) for t in tables), s.e.label
        )

    def test_cte_named_like_its_base_table(self) -> None:
        """P0: the model dropped m3_a, shadowed by the CTE, from the trigger
        set; writes to it never reached the view. SQLite rejects the view
        (circular reference). Exact by full refresh on the engine's tables;
        the announced remedy (rename the CTE) keeps it exact without the
        dependency fallback."""
        for e in ENGINES:
            if e.engine == "sqlite":
                continue
            for cte, expect_code in (("m3_a", True), ("m3_a_cte", False)):
                with self.subTest(engine=e.label, cte=cte):
                    s = self.scenario(
                        e,
                        _AB,
                        f"WITH {cte} AS (SELECT * FROM m3_a) SELECT t.id, j.g FROM m3_b t "
                        f"JOIN {cte} j ON t.a_id = j.id",
                        _AB_DROP,
                    )
                    s.register()
                    self.assertEqual(
                        DEPENDENCY_CODE in s.codes(), expect_code, s.codes()
                    )
                    s.assert_exact("registration")
                    self.assert_watched(s, "m3_a", "m3_b")
                    s.write(
                        "UPDATE m3_a SET g = 42 WHERE id = 1",
                        "INSERT INTO m3_b VALUES (3, 2, 30)",
                        "DELETE FROM m3_a WHERE id = 2",
                    )

    def test_a_parenthesized_join_is_maintained(self) -> None:
        """P0 (TODO "parenthesized join FROM"): a group ``(t JOIN u ON ..)``
        was read as a subquery and its tables got no trigger. The engine's
        dependencies put the triggers on both; every write reaches the view,
        also from inside a correlated subquery and under GROUP BY."""
        shapes = {
            "from": "SELECT x.id, y.qty FROM (m3_a x JOIN m3_b y ON x.id = y.a_id)",
            "group": "SELECT x.g, COUNT(*) AS n, MAX(y.qty) AS q FROM (m3_a x JOIN m3_b y ON x.id = y.a_id) GROUP BY x.g",
            "correlated": "SELECT a.id, (SELECT COUNT(*) FROM (m3_a x JOIN m3_b y ON x.id = y.a_id) WHERE x.g = a.g) AS n FROM m3_a a",
        }
        writes = (
            "INSERT INTO m3_b VALUES (3, 1, 30)",
            "UPDATE m3_b SET qty = qty + 1",
            "UPDATE m3_a SET g = 2 WHERE id = 1",
            "DELETE FROM m3_b WHERE id = 1",
            "INSERT INTO m3_a VALUES (3, 2)",
        )
        for e in ENGINES:
            for name, select in shapes.items():
                with self.subTest(engine=e.label, shape=name):
                    s = self.scenario(e, _AB, select, _AB_DROP)
                    s.register()
                    s.assert_exact("registration")
                    self.assert_watched(s, "m3_a", "m3_b")
                    s.write(*writes)

    def test_a_with_member_only_sees_the_members_before_it(self) -> None:
        """P0 (TODO "WITH list scoping"): ``WITH a AS (SELECT .. FROM m3_b),
        m3_b AS (SELECT .. FROM a)`` reads the real m3_b in the first member
        and the CTE in the second; the real table lost its trigger."""
        for e in ENGINES:
            if e.engine == "sqlite":
                continue  # SQLite resolves the later member name inside the first as a cycle
            with self.subTest(engine=e.label):
                s = self.scenario(
                    e,
                    _AB,
                    "WITH a1 AS (SELECT id, a_id, qty FROM m3_b), m3_b AS (SELECT id, a_id, qty + 1 AS qty FROM a1) "
                    "SELECT t.id, j.qty FROM m3_a t JOIN m3_b j ON j.a_id = t.id",
                    _AB_DROP,
                )
                s.register()
                s.assert_exact("registration")
                self.assert_watched(s, "m3_a", "m3_b")
                s.write(
                    "INSERT INTO m3_b VALUES (3, 1, 30)",
                    "UPDATE m3_b SET qty = qty * 2",
                    "DELETE FROM m3_b WHERE id = 1",
                    "UPDATE m3_a SET g = 5",
                )

    def test_derived_table_named_like_a_base_table(self) -> None:
        for e in ENGINES:
            with self.subTest(engine=e.label):
                s = self.scenario(
                    e,
                    _AB,
                    "SELECT t.id, m3_a.g FROM m3_b t JOIN (SELECT id, g FROM m3_a) AS m3_a "
                    "ON t.a_id = m3_a.id",
                    _AB_DROP,
                )
                s.register()
                s.assert_exact("registration")
                self.assert_watched(s, "m3_a", "m3_b")
                s.write(
                    "UPDATE m3_a SET g = 42 WHERE id = 1",
                    "UPDATE m3_b SET a_id = 2 WHERE id = 1",
                )

    def test_using_and_natural_join_columns_are_watched(self) -> None:
        """P0 (SQLite, MySQL, MariaDB): an UPDATE of only the join column
        skipped maintenance, so the view kept a row the live view dropped."""
        for e in ENGINES:
            for join in ("JOIN m3_b USING (g)", "NATURAL JOIN m3_b"):
                for through_view in (False, True):
                    with self.subTest(
                        engine=e.label, join=join, through_view=through_view
                    ):
                        inner = f"SELECT m3_b.qty, m3_a.id FROM m3_a {join}"
                        setup = (
                            [*_JOIN, f"CREATE VIEW m3_pv AS {inner}"]
                            if through_view
                            else _JOIN
                        )
                        s = self.scenario(
                            e,
                            setup,
                            "SELECT qty, id FROM m3_pv" if through_view else inner,
                            _PV_DROP,
                        )
                        s.register()
                        s.assert_exact("registration")
                        self.assert_watched(s, "m3_a", "m3_b")
                        s.write(
                            "UPDATE m3_b SET g = 7 WHERE id2 = 1",
                            "UPDATE m3_a SET g = 20 WHERE id = 2",
                            "UPDATE m3_a SET g = 7 WHERE id = 2",
                        )

    def test_a_table_read_only_when_the_view_is_queried_needs_no_trigger(self) -> None:
        """A HAVING subquery kept in the reader view reads its table when the
        materialized view is queried: no trigger on it, no fallback, and the
        view stays exact through writes to it."""
        for e in ENGINES:
            with self.subTest(engine=e.label):
                s = self.scenario(
                    e,
                    [
                        *_AB,
                        "CREATE TABLE m3_c (id INT PRIMARY KEY, g INT)",
                        "INSERT INTO m3_c VALUES (1, 1)",
                    ],
                    "SELECT b.a_id, COUNT(*) AS n FROM m3_b b JOIN m3_a a ON a.id = b.a_id "
                    "GROUP BY b.a_id HAVING b.a_id IN (SELECT g FROM m3_c)",
                    ["DROP TABLE IF EXISTS m3_c", *_AB_DROP],
                )
                if e.label == "mariadb":  # every subquery predicate of a HAVING is refused (stale cached answers)
                    with self.assertRaisesRegex(UnsupportedMaterializedViewError, "derived table"):
                        s.register()
                    continue
                s.register()
                s.assert_exact("registration")
                self.assertNotIn(DEPENDENCY_CODE, s.codes())
                self.assertEqual(s.manager.check_schema_drift(), {"m3_mv": "ok"})
                s.write(
                    "INSERT INTO m3_c VALUES (2, 2)",
                    "UPDATE m3_c SET g = 3 WHERE id = 1",
                    "DELETE FROM m3_c WHERE id = 2",
                    "UPDATE m3_b SET qty = 30 WHERE id = 2",
                )

    def test_a_column_the_view_does_not_read_is_not_watched(self) -> None:
        """The engine reports the columns read: an UPDATE of only another
        column is skipped (SQLite UPDATE OF, MySQL/MariaDB unchanged-row
        guard), and the view stays exact."""
        for e in ENGINES:
            with self.subTest(engine=e.label):
                s = self.scenario(
                    e,
                    [
                        "CREATE TABLE m3_a (id INT PRIMARY KEY, g INT, m3_unread INT)",
                        "INSERT INTO m3_a VALUES (1, 1, 0), (2, 2, 0)",
                    ],
                    "SELECT g, COUNT(*) AS n FROM m3_a GROUP BY g",
                    _AB_DROP,
                )
                plan = s.register()
                s.assert_exact("registration")
                if (
                    e.engine != "postgres"
                ):  # PostgreSQL's statement triggers compare whole rows
                    self.assertNotIn("m3_unread", "\n".join(plan.trigger_ddls))
                s.write(
                    "UPDATE m3_a SET m3_unread = 5 WHERE id = 1",
                    "UPDATE m3_a SET g = 2, m3_unread = 6 WHERE id = 1",
                )

    def test_views_over_views_reach_the_base_tables(self) -> None:
        for e in ENGINES:
            with self.subTest(engine=e.label):
                s = self.scenario(
                    e,
                    [
                        *_AB,
                        "CREATE VIEW m3_pv AS SELECT a_id, qty FROM m3_b",
                        "CREATE VIEW m3_pv2 AS SELECT p.a_id, p.qty, a.g FROM m3_pv p "
                        "JOIN m3_a a ON a.id = p.a_id",
                    ],
                    "SELECT a_id, qty, g FROM m3_pv2",
                    _PV_DROP,
                )
                s.register()
                s.assert_exact("registration")
                self.assert_watched(s, "m3_a", "m3_b")
                s.write(
                    "UPDATE m3_a SET g = 9 WHERE id = 1",
                    "UPDATE m3_b SET qty = 3 WHERE id = 2",
                    "INSERT INTO m3_b VALUES (3, 1, 7)",
                )

    def test_text_reading_does_not_take_a_table_function_for_a_relation(self) -> None:
        """MySQL/MariaDB canonical text: JSON_TABLE(...) AS j is rows of its
        own, not a relation named ``j``; only its argument's columns are read."""
        from matview.binding import _text_deps

        text = (
            "select `p`.`t`.`id` AS `id`,`j`.`v` AS `v` from `p`.`t` join "
            "JSON_TABLE(`p`.`t`.`doc`, '$[*]' COLUMNS (`v` INT PATH '$')) `j`"
        )
        found = _text_deps.qualified_reads(text, "mysql", "p")
        assert found is not None
        self.assertEqual(found.relations, frozenset({("p", "t")}))
        self.assertEqual(
            found.reads, frozenset({("p", "t", "id"), ("p", "t", "doc")})
        )
        self.assertTrue(found.complete)

    def test_table_functions_are_not_relations(self) -> None:
        """A view over a table function (JSON_TABLE, json_each, unnest,
        generate_series) is maintained as before the engine reported its
        dependencies: triggers on the base table only, no dependency
        fallback, exact through every write."""
        cases = {
            "mysql": (
                "SELECT t.id, j.v FROM m3_t t JOIN JSON_TABLE(t.doc, '$[*]' COLUMNS (v INT PATH '$')) AS j",
                "SELECT t.id, SUM(j.v) AS s, COUNT(*) AS n FROM m3_t t "
                "JOIN JSON_TABLE(t.doc, '$[*]' COLUMNS (v INT PATH '$')) AS j GROUP BY t.id",
                "SELECT t.id, j.v FROM m3_t t LEFT JOIN JSON_TABLE(t.doc, '$[*]' COLUMNS (v INT PATH '$')) AS j ON TRUE",
            ),
            "sqlite": (
                "SELECT t.id, j.value AS v FROM m3_t t, json_each(t.doc) AS j",
                "SELECT t.id, j.value AS v FROM m3_t t LEFT JOIN json_each(t.doc) AS j",
            ),
            "postgres": (
                "SELECT t.id, g.n FROM m3_t t CROSS JOIN LATERAL generate_series(1, t.k) AS g(n)",
                "SELECT t.id, u.v FROM m3_t t, unnest(t.arr) AS u(v)",
                "SELECT t.id, SUM(u.v) AS s, COUNT(*) AS n FROM m3_t t, unnest(t.arr) AS u(v) GROUP BY t.id",
            ),
        }
        tables = {
            "mysql": "CREATE TABLE m3_t (id INT PRIMARY KEY, doc JSON)",
            "sqlite": "CREATE TABLE m3_t (id INT PRIMARY KEY, doc TEXT)",
            "postgres": "CREATE TABLE m3_t (id INT PRIMARY KEY, k INT, arr INT[], doc TEXT)",
        }
        rows = {
            "mysql": ("(1, '[1, 2]'), (2, '[3]'), (3, '[]')", "(4, '[5, 6, 7]')", "doc = '[9]'"),
            "sqlite": ("(1, '[1, 2]'), (2, '[3]'), (3, '[]')", "(4, '[5, 6, 7]')", "doc = '[9]'"),
            "postgres": (
                "(1, 2, ARRAY[1, 2], ''), (2, 1, ARRAY[3], ''), (3, 0, ARRAY[]::int[], '')",
                "(4, 3, ARRAY[5, 6, 7], '')",
                "k = 4, arr = ARRAY[9]",
            ),
        }
        for e in ENGINES:
            family = "mysql" if e.engine == "mariadb" else e.engine
            initial, added, changed = rows[family]
            for select in cases[family]:
                with self.subTest(engine=e.label, select=select):
                    s = self.scenario(
                        e,
                        [tables[family], f"INSERT INTO m3_t VALUES {initial}"],
                        select,
                        ["DROP TABLE IF EXISTS m3_t"],
                    )
                    s.register()
                    self.assertNotIn(DEPENDENCY_CODE, s.codes())
                    s.assert_exact("registration")
                    self.assert_watched(s, "m3_t")
                    s.write(
                        f"INSERT INTO m3_t VALUES {added}",
                        f"UPDATE m3_t SET {changed} WHERE id = 1",
                        "DELETE FROM m3_t WHERE id = 2",
                    )

    def test_a_system_versioned_table_is_a_base_table(self) -> None:
        """MariaDB lists a system-versioned table as ``SYSTEM VERSIONED``, not
        ``BASE TABLE``: its triggers are still the engine's dependencies, so
        no dependency fallback."""
        for e in ENGINES:
            if e.engine != "mariadb":
                continue
            with self.subTest(engine=e.label):
                s = self.scenario(
                    e,
                    [
                        "CREATE TABLE m3_sv (id INT PRIMARY KEY, g INT) WITH SYSTEM VERSIONING",
                        "INSERT INTO m3_sv VALUES (1, 1), (2, 2)",
                    ],
                    "SELECT g, COUNT(*) AS n FROM m3_sv GROUP BY g",
                    ["DROP TABLE IF EXISTS m3_sv"],
                )
                s.register()
                self.assertNotIn(DEPENDENCY_CODE, s.codes())
                s.assert_exact("registration")
                self.assert_watched(s, "m3_sv")
                s.write(
                    "INSERT INTO m3_sv VALUES (3, 1)",
                    "UPDATE m3_sv SET g = 2 WHERE id = 1",
                    "DELETE FROM m3_sv WHERE id = 2",
                )

    def test_text_reading_lists_the_quoted_calls(self) -> None:
        """MariaDB's canonical text quotes the name of a stored function and
        no built-in's, qualified or not, wherever the call stands."""
        from matview.binding import _text_deps

        text = ("select `p`.`f`(`t`.`g`) AS `a`,abs(`t`.`g`) AS `b`,`h`(1) + count(0) AS `c` from `p`.`t` "
                "where `t`.`g` in (1,2) and `p`.`k`(`t`.`g`) > 0")
        self.assertEqual(_text_deps.quoted_calls(text, "mysql"), {("p", "f"), (None, "h"), ("p", "k")})
        self.assertEqual(_text_deps.quoted_calls("select abs(`t`.`g`) AS `a` from `t`", "mysql"), set())

    def test_every_stored_function_makes_the_relations_incomplete(self) -> None:
        """Whatever the function's volatility (the catalog's DETERMINISTIC or
        none): a declaration says nothing about the tables its body reads."""
        from matview.binding import _mysql

        self.assertEqual(_mysql._function_gaps(()), ())
        for volatility in (None, "deterministic", "volatile"):
            with self.subTest(volatility=volatility):
                gaps = _mysql._function_gaps((binding.FunctionRef(schema="p", name="f", volatility=volatility,
                                                                  returns_set=False),))
                self.assertEqual(gaps, (_mysql._CAVEAT_FUNCTIONS,))
                self.assertIn(_mysql._CAVEAT_FUNCTIONS, _mysql.REMEDIES)

    def test_text_reading_flags_history_reads(self) -> None:
        """MariaDB canonical text of a read of a system-versioned table's history (it prints
        ``TIMESTAMP TIMESTAMP'...'``, which sqlglot cannot parse: tokens decide)."""
        from matview.binding import _text_deps

        head = "select `p`.`t`.`g` AS `g` from `p`.`t`"
        for clause, history in (
            ("", False),
            (" FOR SYSTEM_TIME ALL", True),
            (" FOR SYSTEM_TIME AS OF TIMESTAMP TIMESTAMP'2020-01-01 00:00:00'", True),
            (" FOR SYSTEM_TIME FROM TIMESTAMP TIMESTAMP'2020-01-01 00:00:00' TO TIMESTAMP TIMESTAMP'2021-01-01 00:00:00'", True),
            (" WHERE `p`.`t`.`g` = 'for system_time'", False),
        ):
            with self.subTest(clause=clause):
                self.assertEqual(_text_deps.reads_history(head + clause, "mysql"), history)

    def test_a_read_of_system_versioned_history_is_refused_with_a_remedy(self) -> None:
        """MariaDB ``FOR SYSTEM_TIME``: an UPDATE or DELETE of the table adds a row to its history, so
        a view over the history changes in a way no trigger on the table's current rows maintains
        (the live view was the oracle: the materialized view diverged after the first UPDATE).
        The remedy, reading the current rows, registers and stays exact."""
        for e in ENGINES:
            if e.engine != "mariadb":
                continue
            setup = [
                "CREATE TABLE m3_sv (id INT PRIMARY KEY, g INT, "
                "row_start TIMESTAMP(6) GENERATED ALWAYS AS ROW START, row_end TIMESTAMP(6) GENERATED ALWAYS AS ROW END, "
                "PERIOD FOR SYSTEM_TIME(row_start, row_end)) WITH SYSTEM VERSIONING",
                "INSERT INTO m3_sv (id, g) VALUES (1, 1), (2, 1)",
            ]
            teardown = ["DROP VIEW IF EXISTS m3_pv", "DROP TABLE IF EXISTS m3_sv"]
            history_reads = (
                "SELECT id, g FROM m3_sv FOR SYSTEM_TIME ALL",
                "SELECT g, COUNT(*) AS n FROM m3_sv FOR SYSTEM_TIME ALL GROUP BY g",
                "SELECT id, g FROM m3_sv FOR SYSTEM_TIME ALL WHERE row_end < '2038-01-01 00:00:00'",
                "SELECT id, g FROM m3_sv FOR SYSTEM_TIME AS OF TIMESTAMP '2000-01-01 00:00:00'",
            )
            for select in history_reads:
                with self.subTest(engine=e.label, select=select):
                    s = self.scenario(e, setup, select, teardown)
                    with self.assertRaises(UnsupportedMaterializedViewError) as raised:
                        s.register()
                    message = str(raised.exception)
                    self.assertIn("FOR SYSTEM_TIME", message)
                    self.assertIn("Remedy: read the current rows of tables and views only", message)
                    s.commit()
                    # Nothing of the refused registration is left behind.
                    self.assertEqual(_rows(s.conn, "SHOW TABLES LIKE 'm3_mv%'"), [])
            # Through a plain view over the history: the same refusal.
            s = self.scenario(e, [*setup, "CREATE VIEW m3_pv AS SELECT id, g FROM m3_sv FOR SYSTEM_TIME ALL"],
                              "SELECT g, COUNT(*) AS n FROM m3_pv GROUP BY g", teardown)
            with self.assertRaises(UnsupportedMaterializedViewError):
                s.register()
            # The remedy.
            with self.subTest(engine=e.label, select="current rows"):
                s = self.scenario(e, setup, "SELECT g, COUNT(*) AS n FROM m3_sv GROUP BY g", teardown)
                s.register()
                s.assert_exact("registration")
                s.write("UPDATE m3_sv SET g = 2 WHERE id = 1", "DELETE FROM m3_sv WHERE id = 2",
                        "INSERT INTO m3_sv (id, g) VALUES (3, 3)")

    def test_installed_triggers_must_equal_the_engine_dependencies(self) -> None:
        """The postcondition: a trigger set that differs from the engine's
        dependencies fails the registration, and nothing is registered."""
        e = ENGINES[0]
        s = self.scenario(
            e,
            _AB,
            "SELECT t.id, a.g FROM m3_b t JOIN m3_a a ON t.a_id = a.id",
            _AB_DROP,
        )
        real = binding.trigger_relations

        def missing_one(*args: Any, **kwargs: Any) -> Any:
            found = real(*args, **kwargs)
            assert not isinstance(found, binding.CannotBind), found
            return frozenset(t for t in found if t[1] != "m3_a")

        with mock.patch.object(binding, "trigger_relations", missing_one):
            with self.assertRaisesRegex(
                UnsupportedMaterializedViewError, "matview defect"
            ):
                s.register()
        assert s.manager is not None
        self.assertEqual(s.manager.get_catalog(), {})
        self.assertEqual(
            _rows(s.conn, "SELECT name FROM sqlite_schema WHERE type = 'trigger'"), []
        )


@unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN not set")
class PostgresDependencyTests(unittest.TestCase):
    """Partitions, inheritance, schemas and case on PostgreSQL."""

    PART_DROP = ["DROP TABLE IF EXISTS m3_p2x", "DROP TABLE IF EXISTS m3_p CASCADE"]

    def setUp(self) -> None:
        self.e = next(e for e in ENGINES if e.engine == "postgres")

    def scenario(
        self, setup: Sequence[str], select: str, teardown: Sequence[str]
    ) -> Scenario:
        return _scenario(self, self.e, setup, select, teardown)

    def test_partition_writes_reach_the_view(self) -> None:
        s = self.scenario(
            [
                "CREATE TABLE m3_p (id INT, g INT, PRIMARY KEY (id, g)) PARTITION BY LIST (g)",
                "CREATE TABLE m3_p1 PARTITION OF m3_p FOR VALUES IN (1)",
                "CREATE TABLE m3_p2 PARTITION OF m3_p FOR VALUES IN (2, 3) PARTITION BY LIST (g)",
                "CREATE TABLE m3_p23 PARTITION OF m3_p2 FOR VALUES IN (2, 3)",
                "INSERT INTO m3_p VALUES (1, 1), (2, 2), (3, 3)",
            ],
            "SELECT g, COUNT(*) AS n FROM m3_p GROUP BY g",
            self.PART_DROP,
        )
        s.register()
        s.assert_exact("registration")
        self.assertEqual(
            s.trigger_tables(),
            frozenset(("public", t) for t in ("m3_p", "m3_p1", "m3_p2", "m3_p23")),
        )
        s.write(
            "INSERT INTO m3_p1 VALUES (5, 1)",
            "INSERT INTO m3_p23 VALUES (6, 3)",
            "UPDATE m3_p23 SET id = 7 WHERE id = 6",
            "DELETE FROM m3_p1 WHERE id = 1",
            "TRUNCATE m3_p23",
            "TRUNCATE m3_p",
        )

    def test_an_attached_partition_is_drift_and_repair_restores_the_view(self) -> None:
        s = self.scenario(
            [
                "CREATE TABLE m3_p (id INT, g INT, PRIMARY KEY (id, g)) PARTITION BY LIST (g)",
                "CREATE TABLE m3_p1 PARTITION OF m3_p FOR VALUES IN (1)",
                "INSERT INTO m3_p VALUES (1, 1)",
                "CREATE TABLE m3_p2x (id INT, g INT, PRIMARY KEY (id, g))",
                "INSERT INTO m3_p2x VALUES (2, 2)",
            ],
            "SELECT id, g FROM m3_p",
            self.PART_DROP,
        )
        s.register()
        _run(s.conn, "ALTER TABLE m3_p ATTACH PARTITION m3_p2x FOR VALUES IN (2)")
        s.commit()
        assert s.manager is not None
        self.assertNotEqual(s.manager.check_schema_drift()["m3_mv"], "ok")
        s.commit()
        s.manager.repair_view("m3_mv")
        s.commit()
        self.assertEqual(s.manager.check_schema_drift()["m3_mv"], "ok")
        s.commit()
        s.assert_exact("repair")
        self.assertEqual(
            s.trigger_tables(),
            frozenset(("public", t) for t in ("m3_p", "m3_p1", "m3_p2x")),
        )
        s.write("INSERT INTO m3_p2x VALUES (3, 2)", "TRUNCATE m3_p2x")

    def test_inheritance_children_are_refused_with_the_partitioning_remedy(
        self,
    ) -> None:
        s = self.scenario(
            [
                "CREATE TABLE m3_p (id INT PRIMARY KEY, g INT)",
                "CREATE TABLE m3_c () INHERITS (m3_p)",
                "INSERT INTO m3_p VALUES (1, 1)",
                "INSERT INTO m3_c VALUES (2, 1)",
            ],
            "SELECT id, g FROM m3_p",
            ["DROP TABLE IF EXISTS m3_p CASCADE"],
        )
        with self.assertRaises(UnsupportedMaterializedViewError) as raised:
            s.register()
        self.assertIn("inheritance children", str(raised.exception))
        self.assertIn("Remedy: ", str(raised.exception))
        self.assertIn("declarative partitioning", str(raised.exception))
        s.conn.rollback()
        # The remedy: the same rows in a declaratively partitioned table.
        s2 = self.scenario(
            [
                "CREATE TABLE m3_p (id INT, g INT, PRIMARY KEY (id, g)) PARTITION BY LIST (g)",
                "CREATE TABLE m3_c PARTITION OF m3_p FOR VALUES IN (1)",
                "INSERT INTO m3_p VALUES (1, 1)",
                "INSERT INTO m3_c VALUES (2, 1)",
            ],
            "SELECT id, g FROM m3_p",
            ["DROP TABLE IF EXISTS m3_p CASCADE"],
        )
        s2.register()
        s2.assert_exact("registration")
        s2.write("INSERT INTO m3_c VALUES (3, 1)", "DELETE FROM m3_p WHERE id = 1")

    def test_a_name_longer_than_63_characters_read_only_in_a_subquery(self) -> None:
        """P0 (TODO "source table name longer than 63 characters"): the server
        truncates the identifier, matview matched the written name, so a write
        to the table (read only inside a subquery) was missed."""
        written = "m3_" + "x" * 70
        stored = written[:63]
        self.assertEqual(len(stored), 63)
        setup = [
            "CREATE TABLE m3_a (id INT PRIMARY KEY, g INT)",
            f"CREATE TABLE {written} (id INT PRIMARY KEY, g INT, qty INT)",
            "INSERT INTO m3_a VALUES (1, 1), (2, 2)",
            f"INSERT INTO {written} VALUES (1, 1, 10)",
        ]
        teardown = [f'DROP TABLE IF EXISTS "{stored}"', "DROP TABLE IF EXISTS m3_a"]
        shapes = {
            "scalar": f"SELECT a.id, (SELECT MAX(x.qty) FROM {written} x WHERE x.g = a.g) AS q FROM m3_a a",
            "in": f"SELECT a.id FROM m3_a a WHERE a.g IN (SELECT g FROM {written})",
            "exists": f"SELECT a.id FROM m3_a a WHERE EXISTS (SELECT 1 FROM {written} x WHERE x.g = a.g AND x.qty > 5)",
            "join": f"SELECT a.id, x.qty FROM m3_a a JOIN {written} x ON x.g = a.g",
        }
        for name, select in shapes.items():
            with self.subTest(shape=name):
                s = self.scenario(setup, select, teardown)
                s.register()
                s.assert_exact("registration")
                self.assertEqual(s.trigger_tables(), frozenset({("public", "m3_a"), ("public", stored)}))
                s.write(
                    f"INSERT INTO {written} VALUES (2, 2, 20)",
                    f"UPDATE {written} SET qty = qty + 1",
                    f"UPDATE {written} SET g = 2 WHERE id = 1",
                    f"DELETE FROM {written}",
                )

    def test_case_sensitive_and_schema_qualified_names(self) -> None:
        """A quoted mixed-case table crashed registration (the model folded
        it to lower case); a table shadowed through the search_path."""
        s = self.scenario(
            [
                'CREATE TABLE "M3_Q" (id INT PRIMARY KEY, v INT)',
                'INSERT INTO "M3_Q" VALUES (1, 1)',
            ],
            'SELECT id, v FROM "M3_Q"',
            ['DROP TABLE IF EXISTS "M3_Q"'],
        )
        s.register()
        s.assert_exact("registration")
        self.assertEqual(s.trigger_tables(), frozenset({("public", "M3_Q")}))
        s.write('UPDATE "M3_Q" SET v = 5', 'INSERT INTO "M3_Q" VALUES (2, 2)')
        s = self.scenario(
            [
                "CREATE SCHEMA m3s",
                "CREATE TABLE m3s.m3_a (id INT PRIMARY KEY, g INT)",
                "CREATE TABLE m3_a (id INT PRIMARY KEY, g INT)",
                "INSERT INTO m3s.m3_a VALUES (1, 1)",
                "INSERT INTO m3_a VALUES (1, 100)",
                "SET search_path = m3s, public",
            ],
            "SELECT id, g FROM m3_a",
            ["DROP SCHEMA IF EXISTS m3s CASCADE", "DROP TABLE IF EXISTS public.m3_a"],
        )
        s.register()
        s.assert_exact("registration")
        self.assertEqual(s.trigger_tables(), frozenset({("m3s", "m3_a")}))
        s.write("UPDATE m3s.m3_a SET g = 2", "UPDATE public.m3_a SET g = 200")


class PostgresDriftOfflineTests(unittest.TestCase):
    """The parts of the PostgreSQL drift handling that need no server."""

    def test_tables_rewritten_in_place_are_the_tables_of_alter_column_type_using(self) -> None:
        rewritten = manager_module._tables_rewritten_in_place
        cases = {
            "ALTER TABLE t ALTER COLUMN v TYPE int USING v * 10": {"t"},
            "alter table public.T alter v set data type bigint using v::bigint": {"t"},
            'ALTER TABLE ONLY "Mixed" ALTER COLUMN v TYPE text USING upper(v)': {"mixed"},
            "ALTER TABLE t ADD COLUMN z int, ALTER COLUMN v TYPE int USING v + 1": {"t"},
            "ALTER TABLE t ALTER COLUMN a TYPE int USING a, ALTER COLUMN b TYPE int": {"t"},
            # sqlglot reads these as an opaque command: read from the tokens.
            "ALTER TABLE t ALTER COLUMN c TYPE int USING c + 1, ALTER COLUMN c SET STATISTICS 100": {"t"},
            "ALTER TABLE IF EXISTS ONLY s.Tt ALTER COLUMN c TYPE int USING c + 1, ENABLE TRIGGER ALL": {"tt"},
            'ALTER TABLE "My T" ALTER c TYPE int USING c, OWNER TO bob': {"my t"},
            "ALTER TABLE t ALTER COLUMN c TYPE int, OWNER TO bob": set(),
            "ALTER TABLE t OWNER TO bob, ADD COLUMN d text DEFAULT 'using'": set(),
            "ALTER TABLE t ALTER COLUMN v TYPE int": set(),
            "ALTER TABLE t ALTER COLUMN v SET DEFAULT 5": set(),
            "ALTER TABLE t ADD COLUMN z int": set(),
            # DROP COLUMN (a dropped and re-added column of the same name and type changes no signature).
            "ALTER TABLE t DROP COLUMN v": {"t"},
            "ALTER TABLE t DROP v": {"t"},
            "alter table if exists only s.T drop column if exists v cascade": {"t"},
            "ALTER TABLE t ADD COLUMN z int, DROP COLUMN v": {"t"},
            "ALTER TABLE t OWNER TO bob, DROP COLUMN v, ALTER c SET STATISTICS 3": {"t"},
            'ALTER TABLE "comment" DROP COLUMN v': {"comment"},
            "ALTER TABLE comment DROP COLUMN v, ENABLE TRIGGER ALL": {"comment"},
            "ALTER TABLE t DROP CONSTRAINT tpk": set(),
            "ALTER TABLE t DROP CONSTRAINT IF EXISTS tpk CASCADE, OWNER TO bob": set(),
            "ALTER TABLE t ALTER COLUMN c DROP DEFAULT": set(),
            "ALTER TABLE t ALTER COLUMN c DROP NOT NULL, ALTER c DROP EXPRESSION": set(),
            "ALTER TABLE t ADD COLUMN d text DEFAULT 'DROP COLUMN v'": set(),
            "DROP TABLE t": set(),
            "CREATE TABLE u (a int)": set(),
            "DO $$ BEGIN NULL; END $$": set(),
            # A USING that belongs to something else than ALTER COLUMN .. TYPE: no rewrite.
            "ALTER TABLE t ADD CONSTRAINT tpk PRIMARY KEY USING INDEX ti": set(),
            "ALTER TABLE t ADD CONSTRAINT tu UNIQUE USING INDEX ui, ADD COLUMN d int": set(),
            "ALTER TABLE t ADD CONSTRAINT tx EXCLUDE USING gist (c WITH &&)": set(),
            "ALTER TABLE t ADD CONSTRAINT tx EXCLUDE USING gist (c WITH &&), OWNER TO bob": set(),
            "ALTER TABLE t ADD COLUMN d text DEFAULT 'TYPE int USING x'": set(),
            "ALTER TABLE t ALTER COLUMN c SET DEFAULT 'a' || 'USING', OWNER TO bob": set(),
            'ALTER TABLE "using" OWNER TO bob': set(),
            "ALTER TABLE t ALTER c SET DEFAULT (SELECT 1 FROM a JOIN b USING (k)), OWNER TO bob": set(),
            "CREATE INDEX i ON t USING btree (c)": set(),
            # ... next to one that does, in either order, whatever the type looks like.
            "ALTER TABLE t ADD CONSTRAINT tpk PRIMARY KEY USING INDEX ti, ALTER c SET DATA TYPE bigint USING c::bigint": {"t"},
            "ALTER TABLE t ALTER COLUMN c TYPE numeric(10, 2) USING c::numeric, ADD CONSTRAINT tpk PRIMARY KEY USING INDEX ti": {"t"},
            'ALTER TABLE s."My T" ALTER COLUMN c TYPE text COLLATE "C" USING c::text, OWNER TO bob': {"my t"},
            "ALTER TABLE t ALTER c TYPE int[] USING ARRAY[c, 1], OWNER TO bob": {"t"},
            "select 'unterminated": {"*"},  # cannot be read at all
        }
        for ddl, expected in cases.items():
            with self.subTest(ddl=ddl):
                self.assertEqual(rewritten([ddl]), expected)
        self.assertEqual(
            rewritten(["ALTER TABLE a ALTER COLUMN x TYPE int USING x", "SELECT 1", "ALTER TABLE b ALTER y TYPE int USING y"]),
            {"a", "b"},
        )
        # A table named like a keyword (sqlglot gives such names their own token types), alone or qualified,
        # in a single action or next to others.
        for name in ("comment", "name", "format", "filter", "type", "date", "text", "json", "range", "index", "file", "sequence",
                     "table", "column", "using", "only", "key", "set", "user", "data"):
            reserved = name in ("table", "column", "using", "only", "user")  # not valid unquoted
            for quoted in (f'"{name}"', f's."{name}"') if reserved else (name, f'"{name}"', f's."{name}"', f"s.{name}"):
                for script in (
                    f"ALTER TABLE {quoted} ALTER COLUMN v TYPE int USING v * 10",
                    f"ALTER TABLE {quoted} ALTER COLUMN v TYPE int USING v * 10, ALTER COLUMN k SET STATISTICS 5",
                    f"ALTER TABLE IF EXISTS ONLY {quoted} ALTER COLUMN k SET STATISTICS 5, ALTER v TYPE int USING v + 1",
                ):
                    with self.subTest(script=script):
                        self.assertEqual(rewritten([script]), {name})
                with self.subTest(script=f"{quoted}, no rewrite"):
                    self.assertEqual(rewritten([f"ALTER TABLE {quoted} ALTER COLUMN k SET STATISTICS 5, OWNER TO bob"]), set())


    def test_transaction_control_statements_are_found_by_their_first_keywords(self) -> None:
        control = manager_module._transaction_control_statement
        for stmt, expected in {
            "BEGIN": "BEGIN",
            "begin transaction isolation level serializable": "BEGIN",
            "START TRANSACTION": "START",
            "COMMIT": "COMMIT",
            "end": "END",
            "ABORT": "ABORT",
            "ROLLBACK TO SAVEPOINT sp": "ROLLBACK",
            "SAVEPOINT sp": "SAVEPOINT",
            "RELEASE sp": "RELEASE",
            "PREPARE TRANSACTION 'x'": "PREPARE TRANSACTION",
            "PREPARE p AS SELECT 1": None,  # a prepared statement
            "COPY t FROM STDIN": None,
            "CREATE TABLE begin_t (commit_id int)": None,
            "ALTER TABLE t ALTER COLUMN v TYPE int USING v": None,
            "SELECT 'COMMIT'": None,
            "DO $$ BEGIN NULL; END $$": None,
            "select 'unterminated": None,
        }.items():
            with self.subTest(stmt=stmt):
                self.assertEqual(control([stmt]), expected)
        self.assertEqual(control(["SELECT 1", "CREATE TABLE a (b int)", "COMMIT", "ROLLBACK"]), "COMMIT")


class _EvidenceCursor:
    """A cursor answering the evidence queries with canned rows and recording
    every statement: the module's contract with the server, not the server."""

    def __init__(self, functions: Sequence[Tuple[Any, ...]] = (), enums: Sequence[Tuple[Any, ...]] = (),
                 columns: Sequence[Tuple[Any, ...]] = (), fail_on: str = "") -> None:
        self.executed: List[Tuple[str, Any]] = []
        self._canned = {"current_setting": [("public, other",)], "set_config": [("",)], "pg_proc p": list(functions),
                        "pg_enum e": list(enums), "pg_attrdef": list(columns)}
        self._rows: List[Tuple[Any, ...]] = []
        self._fail_on = fail_on

    def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))
        if self._fail_on and self._fail_on in sql:
            raise RuntimeError("query failed")
        self._rows = next(rows for key, rows in self._canned.items() if key in sql)

    def fetchone(self) -> Tuple[Any, ...]:
        return self._rows[0]

    def fetchall(self) -> List[Tuple[Any, ...]]:
        return self._rows

    def path_settings(self) -> List[str]:
        return [params[0] for sql, params in self.executed if "set_config" in sql]

    def evidence_queries(self) -> List[Tuple[str, Any]]:
        return [(sql, params) for sql, params in self.executed if "current_setting" not in sql and "set_config" not in sql]


class PostgresEvidenceContractTests(unittest.TestCase):
    """What ``binding._pg_evidence.result_evidence`` asks of the server and
    makes of the answers (the answers themselves are checked on a server by
    ``PostgresDriftEvidenceTests``)."""

    FUNCTION_ROW = ("public", "f", "integer", "integer", "f", "i", "u", False, False, False, False, "sql", None, "DEF", *([None] * 19), [901, 902])

    def evidence(self, cursor: _EvidenceCursor, tables: Sequence[Tuple[str, str]] = (("public", "t"),),
                 functions: Sequence[Tuple[str, str]] = (("public", "f"),), transaction_local: bool = True) -> Tuple[str, ...]:
        from matview.binding import _pg_evidence

        return _pg_evidence.result_evidence(cursor, tables, functions, transaction_local=transaction_local)

    def test_the_lines_are_read_under_a_fixed_path_that_is_then_put_back(self) -> None:
        cursor = _EvidenceCursor(functions=[self.FUNCTION_ROW], columns=[("public", "t", "id", 1, None)])
        self.evidence(cursor)
        self.assertEqual(cursor.path_settings(), ["pg_catalog, pg_temp", "public, other"])
        first_query = next(i for i, (sql, _) in enumerate(cursor.executed) if "pg_proc p" in sql)
        last_query = max(i for i, (sql, _) in enumerate(cursor.executed) if "current_setting" not in sql and "set_config" not in sql)
        fixed = next(i for i, (sql, params) in enumerate(cursor.executed) if params == ("pg_catalog, pg_temp",))
        restored = next(i for i, (sql, params) in enumerate(cursor.executed) if params == ("public, other",))
        self.assertLess(fixed, first_query)
        self.assertGreater(restored, last_query)

    def test_the_path_is_set_locally_in_a_transaction_and_for_the_session_on_idle_autocommit(self) -> None:
        for transaction_local, scope in ((True, "true"), (False, "false")):
            with self.subTest(transaction_local=transaction_local):
                cursor = _EvidenceCursor(functions=[self.FUNCTION_ROW])
                self.evidence(cursor, transaction_local=transaction_local)
                statements = [sql for sql, _ in cursor.executed if "set_config" in sql]
                self.assertEqual(len(statements), 2)
                self.assertTrue(all(sql.endswith(f", {scope})") for sql in statements), statements)

    def test_a_failing_query_propagates_and_the_session_path_is_put_back_only_where_nothing_else_does(self) -> None:
        # In a transaction the rollback restores a local setting: nothing more is asked of the aborted transaction.
        cursor = _EvidenceCursor(fail_on="pg_enum e")
        with self.assertRaisesRegex(RuntimeError, "query failed"):
            self.evidence(cursor, functions=(), transaction_local=True)
        self.assertEqual(cursor.path_settings(), ["pg_catalog, pg_temp"])
        # On autocommit nothing rolls back: the session value is put back before the error propagates.
        cursor = _EvidenceCursor(fail_on="pg_enum e")
        with self.assertRaisesRegex(RuntimeError, "query failed"):
            self.evidence(cursor, functions=(), transaction_local=False)
        self.assertEqual(cursor.path_settings(), ["pg_catalog, pg_temp", "public, other"])
        # If that statement fails as well, the first error is the one raised.
        cursor = _EvidenceCursor(fail_on="pg_enum e")
        original_execute = cursor.execute

        def execute(sql: str, params: Any = None) -> None:
            if params == ("public, other",):
                raise ValueError("connection lost")
            original_execute(sql, params)

        cursor.execute = execute  # type: ignore[method-assign]
        with self.assertRaisesRegex(RuntimeError, "query failed"):
            self.evidence(cursor, functions=(), transaction_local=False)

    def test_the_types_a_function_depends_on_seed_the_enum_lookup(self) -> None:
        cursor = _EvidenceCursor(functions=[self.FUNCTION_ROW], enums=[("public", "mood", ["a", "b"])])
        lines = self.evidence(cursor, tables=())
        enum_query = [(sql, params) for sql, params in cursor.evidence_queries() if "pg_enum e" in sql]
        self.assertEqual(len(enum_query), 1)
        self.assertEqual(enum_query[0][1], ([], [], [901, 902]))
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("fn:("))
        self.assertNotIn("901", lines[0])  # the dependent types are not part of the line
        self.assertEqual(lines[1], "enum:public.mood:['a', 'b']")

    def test_nothing_is_asked_that_has_no_subject(self) -> None:
        cursor = _EvidenceCursor()
        self.assertEqual(self.evidence(cursor, tables=(), functions=()), ())
        self.assertEqual(cursor.evidence_queries(), [])
        cursor = _EvidenceCursor(functions=[self.FUNCTION_ROW[:-1] + ([],)])
        self.evidence(cursor, tables=())  # a function with no user type to follow: no enum lookup
        self.assertFalse([1 for sql, _ in cursor.evidence_queries() if "pg_enum e" in sql])

    def test_every_column_has_a_position_line_and_only_stored_generated_ones_an_expression(self) -> None:
        cursor = _EvidenceCursor(columns=[("public", "t", "id", 1, None), ("public", "t", "g", 3, "(v * 2)")])
        self.assertEqual(
            self.evidence(cursor, functions=()),
            ("column:public.t.id:1", "column:public.t.g:3", "generated:public.t.g:(v * 2)"),
        )


@unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN not set")
class PostgresDriftEvidenceTests(unittest.TestCase):
    """Changes that alter what the live view returns while no trigger fires
    (a table rewrite, a relabelled enum value, a redefined function) are drift:
    ``check_schema_drift`` reports them and ``repair_view`` restores the view.
    The oracle is the live view on the same server."""

    TABLES = [
        "DROP TABLE IF EXISTS m3_t CASCADE",
        "DROP TABLE IF EXISTS m3_u CASCADE",
        "DROP TABLE IF EXISTS public.m3_gt CASCADE",
        'DROP TABLE IF EXISTS comment, type, "Mixed Name", m3s.m3_q CASCADE',
    ]
    TEARDOWN = [
        *TABLES,
        "DROP FUNCTION IF EXISTS m3_f(int) CASCADE",
        "DROP OPERATOR IF EXISTS @+ (int, int)",
        "DROP AGGREGATE IF EXISTS m3_agg(int)",
        "DROP FUNCTION IF EXISTS m3_g2(int, int) CASCADE",
        "DROP FUNCTION IF EXISTS m3_fin(int) CASCADE",
        "DROP FUNCTION IF EXISTS m3_g(int) CASCADE",
        "DROP FUNCTION IF EXISTS m3_g(int, int) CASCADE",
        "DROP TYPE IF EXISTS m3_comp CASCADE",
        "DROP DOMAIN IF EXISTS m3_dom CASCADE",
        "DROP TYPE IF EXISTS m3_mood CASCADE",
        "DROP TYPE IF EXISTS m3_other CASCADE",
        "DROP SCHEMA IF EXISTS m3s CASCADE",
    ]

    def setUp(self) -> None:
        self.e = next(e for e in ENGINES if e.engine == "postgres")

    def scenario(self, setup: Sequence[str], select: str) -> Scenario:
        return _scenario(self, self.e, setup, select, self.TEARDOWN)

    def drift(self, s: Scenario) -> str:
        assert s.manager is not None
        status = s.manager.check_schema_drift()["m3_mv"]
        s.commit()
        return status

    def server_version(self, s: Scenario) -> int:
        cur = s.conn.cursor()
        cur.execute("SHOW server_version_num")
        version = int(cur.fetchone()[0])
        cur.close()
        s.commit()
        return version

    def store_oid(self, s: Scenario) -> int:
        """The oid of the view's backing table: a rebuild creates a new one."""
        cur = s.conn.cursor()
        cur.execute("SELECT pg_catalog.to_regclass(%s)::pg_catalog.oid::int", (s.plan.backing_table_name,))
        oid = int(cur.fetchone()[0])
        cur.close()
        s.commit()
        return oid

    def change(self, s: Scenario, ddl: str) -> None:
        """Run ``ddl`` outside the manager. The live twin depends on the
        columns the DDL may alter, so it is dropped around the DDL."""
        _run(s.conn, "DROP VIEW m3_live")
        _run(s.conn, ddl)
        _run(s.conn, f"CREATE VIEW m3_live AS {s.select}")
        s.commit()

    def assert_stale_and_repaired(self, s: Scenario, ddl: str, writes: Sequence[str] = ()) -> None:
        s.register()
        s.assert_exact("registration")
        self.assertEqual(self.drift(s), "ok")
        self.change(s, ddl)
        # The DDL changed the live view's rows and fired no trigger: the view is stale.
        stale = _rows(s.conn, "SELECT * FROM m3_mv") != _rows(s.conn, "SELECT * FROM m3_live")
        s.commit()
        self.assertTrue(stale, f"{ddl!r} did not change the live view: the scenario proves nothing")
        self.assertNotEqual(self.drift(s), "ok", ddl)
        assert s.manager is not None
        s.manager.repair_view("m3_mv")
        s.commit()
        self.assertEqual(self.drift(s), "ok", ddl)
        s.assert_exact("repair")
        s.write(*writes)

    def test_apply_schema_ddl_repopulates_views_of_a_table_rewritten_in_place(self) -> None:
        """ALTER COLUMN .. TYPE <same type> USING <expr> replaces the values,
        fires no trigger and leaves every column definition as it was: no
        signature can tell (the catalogs show only a new relfilenode, which
        TRUNCATE and VACUUM FULL also produce). The script says which tables
        are rewritten, so ``apply_schema_ddl`` repopulates the views reading
        them."""
        setup = [
            "CREATE TABLE m3_t (id INT PRIMARY KEY, k INT, v INT, w TEXT)",
            "CREATE TABLE m3_u (id INT PRIMARY KEY, x INT)",
            "INSERT INTO m3_t VALUES (1, 1, 10, 'a'), (2, 1, 20, 'b'), (3, 2, 5, 'c')",
        ]
        writes = ("INSERT INTO m3_t VALUES (4, 2, 7, 'd')", "UPDATE m3_t SET v = v + 1", "DELETE FROM m3_t WHERE id = 1")
        cases = {
            "aggregate": ("SELECT k, SUM(v) AS s, MAX(v) AS m FROM m3_t GROUP BY k", "ALTER TABLE m3_t ALTER COLUMN v TYPE int USING v * 10"),
            "projection": ("SELECT id, v FROM m3_t", "ALTER TABLE public.m3_t ALTER COLUMN v SET DATA TYPE int USING v + 1"),
            "text": ("SELECT k, MIN(w) AS lo FROM m3_t GROUP BY k", 'ALTER TABLE "m3_t" ALTER COLUMN w TYPE text USING upper(w)'),
            "group key": ("SELECT v, COUNT(*) AS n FROM m3_t GROUP BY v", "ALTER TABLE ONLY m3_t ALTER COLUMN v TYPE int USING v / 5"),
            "with another action": ("SELECT id, v FROM m3_t", "ALTER TABLE m3_t ALTER COLUMN v SET STATISTICS 10, ALTER COLUMN v TYPE int USING v * 3"),
            "join": ("SELECT t.id, t.v, u.x FROM m3_t t JOIN m3_u u ON u.id = t.id", "ALTER TABLE m3_t ALTER COLUMN v TYPE int USING v + 7"),
            # Rewrites no reading of the script's text can see: only the catalog says they happened.
            "DO block": ("SELECT id, v FROM m3_t", "DO $$ BEGIN ALTER TABLE m3_t ALTER COLUMN v TYPE int USING v * 10; END $$"),
            "DO block, column dropped and added": (
                "SELECT id, w FROM m3_t",
                "DO $$ BEGIN ALTER TABLE m3_t DROP COLUMN w; ALTER TABLE m3_t ADD COLUMN w text DEFAULT 'x'; END $$",
            ),
            "function called by the script": (
                "SELECT k, SUM(v) AS s FROM m3_t GROUP BY k",
                "CREATE FUNCTION m3_rewrite() RETURNS void LANGUAGE plpgsql AS $$ BEGIN EXECUTE 'ALTER TABLE m3_t ALTER COLUMN v TYPE int USING v + 100'; END $$; "
                "SELECT m3_rewrite(); DROP FUNCTION m3_rewrite()",
            ),
        }
        for name, (select, ddl) in cases.items():
            with self.subTest(case=name):
                s = self.scenario([*setup, "INSERT INTO m3_u VALUES (1, 1), (2, 2), (3, 3)"], select)
                s.register()
                s.assert_exact("registration")
                before = _rows(s.conn, "SELECT * FROM m3_live")
                assert s.manager is not None
                _run(s.conn, "DROP VIEW m3_live")  # it depends on the column the DDL alters
                s.commit()
                store = self.store_oid(s)
                s.manager.apply_schema_ddl(ddl)
                self.assertNotEqual(self.store_oid(s), store, "the view was not rebuilt")
                _run(s.conn, f"CREATE VIEW m3_live AS {s.select}")
                s.commit()
                self.assertNotEqual(before, _rows(s.conn, "SELECT * FROM m3_live"), f"{ddl!r} left the live view as it was")
                s.commit()
                s.assert_exact("apply_schema_ddl")
                self.assertEqual(self.drift(s), "ok")
                s.write(*writes)

    def test_apply_schema_ddl_finds_a_rewritten_table_whatever_it_is_called(self) -> None:
        """A table called like a keyword, quoted, mixed-case or in another schema:
        the name comes from the script's tokens and is matched to the views'
        tables, in a single action and next to others."""
        for table, read_as in (("comment", "comment"), ("type", "type"), ('"Mixed Name"', '"Mixed Name"'), ("m3s.m3_q", "m3_q")):
            for ddl in (
                f"ALTER TABLE {table} ALTER COLUMN v TYPE int USING v * 10",
                f"ALTER TABLE {table} ALTER COLUMN v TYPE int USING v * 10, ALTER COLUMN k SET STATISTICS 5",
            ):
                with self.subTest(table=table, ddl=ddl):
                    s = self.scenario(
                        [
                            "CREATE SCHEMA IF NOT EXISTS m3s",
                            f"CREATE TABLE {table} (id INT PRIMARY KEY, k INT, v INT)",
                            f"INSERT INTO {table} VALUES (1, 1, 1), (2, 1, 2)",
                            "SET search_path = m3s, public",  # the view reads m3_q by its bare name
                        ],
                        f"SELECT id, v FROM {read_as}",
                    )
                    s.register()
                    assert s.manager is not None
                    _run(s.conn, "DROP VIEW m3_live")
                    s.commit()
                    s.manager.apply_schema_ddl(ddl)
                    _run(s.conn, f"CREATE VIEW m3_live AS {s.select}")
                    s.commit()
                    s.assert_exact("apply_schema_ddl")
                    self.assertEqual(self.drift(s), "ok")
                    s.write(f"INSERT INTO {table} VALUES (3, 1, 3)", f"UPDATE {table} SET v = v + 1")

    def test_apply_schema_ddl_rebuilds_views_of_a_column_dropped_and_added_again(self) -> None:
        """A column dropped and re-added with the same name and type leaves the
        signature as it was (live columns by name, type and rank) and replaces
        every value: a script that drops a column of a table marks the views
        reading the table, whether or not they read that column (a view that
        does not read it is rebuilt without need: one rebuild, not a wrong
        result)."""
        setup = [
            "CREATE TABLE m3_t (id INT PRIMARY KEY, z INT, v INT)",
            "INSERT INTO m3_t VALUES (1, 1, 10), (2, 2, 20)",
        ]
        for name, select, ddl in (
            ("last column, same name and type", "SELECT id, v FROM m3_t", "ALTER TABLE m3_t DROP COLUMN v; ALTER TABLE m3_t ADD COLUMN v int DEFAULT 7"),
            ("in one statement", "SELECT id, v FROM m3_t", "ALTER TABLE m3_t DROP COLUMN v, ADD COLUMN v int DEFAULT 7"),
            ("aggregated", "SELECT z, SUM(v) AS s FROM m3_t GROUP BY z", "ALTER TABLE m3_t DROP v; ALTER TABLE m3_t ADD v int DEFAULT 7"),
            ("a column the view does not read", "SELECT id, v FROM m3_t", "ALTER TABLE m3_t DROP COLUMN z; ALTER TABLE m3_t ADD COLUMN z int DEFAULT 5"),
        ):
            with self.subTest(case=name):
                s = self.scenario(setup, select)
                s.register()
                assert s.manager is not None
                before = _rows(s.conn, "SELECT * FROM m3_live")
                _run(s.conn, "DROP VIEW m3_live")  # it depends on the column the DDL drops
                s.commit()
                store = self.store_oid(s)
                s.manager.apply_schema_ddl(ddl)
                self.assertNotEqual(self.store_oid(s), store, "the view was not rebuilt")
                _run(s.conn, f"CREATE VIEW m3_live AS {s.select}")
                s.commit()
                if "z" not in ddl:
                    self.assertNotEqual(before, _rows(s.conn, "SELECT * FROM m3_live"), f"{ddl!r} left the live view as it was")
                s.commit()
                s.assert_exact("apply_schema_ddl")
                self.assertEqual(self.drift(s), "ok")
                s.write("INSERT INTO m3_t VALUES (3, 3, 30)", "UPDATE m3_t SET v = v + 1", "DELETE FROM m3_t WHERE id = 1")

    def test_apply_schema_ddl_leaves_views_alone_unless_a_table_they_read_is_rewritten(self) -> None:
        setup = [
            "CREATE TABLE m3_t (id INT PRIMARY KEY, v INT)",
            "CREATE TABLE m3_u (id INT PRIMARY KEY, x INT)",
            "INSERT INTO m3_t VALUES (1, 10)",
        ]
        for ddl in (
            "ALTER TABLE m3_u ALTER COLUMN x TYPE int USING x * 2",  # another table
            "ALTER TABLE m3_t ALTER COLUMN v SET DEFAULT 5",  # no rewrite
            "ALTER TABLE m3_t ALTER COLUMN v TYPE int",  # same type, no USING: no rewrite
            "ALTER TABLE m3_u DROP COLUMN x",  # another table
            "ALTER TABLE m3_t DROP CONSTRAINT IF EXISTS m3_nothing",  # no column dropped
        ):
            with self.subTest(ddl=ddl):
                s = self.scenario(setup, "SELECT id, v FROM m3_t")
                s.register()
                assert s.manager is not None
                _run(s.conn, "DROP VIEW m3_live")  # it depends on the column the DDL alters
                s.commit()
                store = self.store_oid(s)
                s.manager.apply_schema_ddl(ddl)
                self.assertEqual(self.store_oid(s), store, "the view was rebuilt")
                _run(s.conn, f"CREATE VIEW m3_live AS {s.select}")
                s.commit()
                self.assertEqual(self.drift(s), "ok")
                s.assert_exact(ddl)

    def test_the_signature_does_not_depend_on_the_callers_search_path(self) -> None:
        """Two sessions with different search_paths see the same view: neither
        reports drift, whichever registered it. The catalog deparsers (function
        bodies and signatures, defaults, generated columns, indexes, check
        constraints) qualify a name only when the path cannot see it, so the
        evidence must be read under a fixed path. (The catalog table is looked
        up through the path too: every path here starts with public.)"""
        setup = [
            "CREATE SCHEMA m3s",
            "CREATE TYPE m3s.mood AS ENUM ('a', 'b')",
            "CREATE FUNCTION m3s.g(x int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT x + 1'",
            "CREATE FUNCTION m3s.f(x int, m m3s.mood DEFAULT 'a') RETURNS int IMMUTABLE LANGUAGE sql BEGIN ATOMIC SELECT m3s.g(x) * 2; END",
            "CREATE TABLE m3_t (id INT PRIMARY KEY, v INT DEFAULT m3s.g(1), gv INT GENERATED ALWAYS AS (m3s.g(v)) STORED, "
            "CHECK (m3s.g(v) > 0))",
            "CREATE INDEX m3_t_gi ON m3_t (m3s.g(v))",
            "INSERT INTO m3_t (id, v) VALUES (1, 10), (2, 20)",
        ]
        for registering, checking in (("public", "public, m3s"), ("public, m3s", "public")):
            with self.subTest(registered_under=registering, checked_under=checking):
                s = self.scenario(setup, "SELECT id, m3s.f(v) AS fv, gv FROM m3_t")
                if self.server_version(s) < 140000:
                    self.skipTest("BEGIN ATOMIC function bodies need PostgreSQL 14")
                _run(s.conn, f"SET search_path = {registering}")
                s.commit()
                s.register()
                other = self.e.connect()
                self.addCleanup(other.close)
                _run(other, f"SET search_path = {checking}")
                other.commit()
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    manager = MaterializedViewManager(other)
                    status = manager.check_schema_drift()["m3_mv"]
                other.commit()
                self.assertEqual(status, "ok")
                self.assertEqual(self.drift(s), "ok")
                s.assert_exact("registration")

    def test_a_script_that_rewrites_a_table_and_controls_its_transaction_is_refused(self) -> None:
        """The mark that makes the repair durable is written in the script's
        transaction. A script that ends, rolls back or splits that transaction
        itself would leave the rewrite without the mark (drift would say ok
        over a stale view), so it is refused before anything runs, with the
        remedy; scripts that rewrite nothing may keep their own BEGIN/COMMIT."""
        rewrite = "ALTER TABLE m3_t ALTER COLUMN v TYPE int USING v * 10"
        scripts = {
            "begin/commit": f"BEGIN; {rewrite}; COMMIT",
            "start transaction/end": f"START TRANSACTION; {rewrite}; END",
            "rollback first": f"ROLLBACK; {rewrite}",
            "savepoint": f"SAVEPOINT sp; {rewrite}; ROLLBACK TO sp; RELEASE sp",
            "prepare transaction": f"{rewrite}; PREPARE TRANSACTION 'm3'",
            "opaque statement": f"BEGIN; ALTER TABLE m3_t ALTER COLUMN v TYPE int USING v * 10, ENABLE TRIGGER ALL; COMMIT",
        }
        for name, script in scripts.items():
            with self.subTest(script=name):
                s = self.scenario(
                    ["CREATE TABLE m3_t (id INT PRIMARY KEY, v INT)", "INSERT INTO m3_t VALUES (1, 10), (2, 20)"],
                    "SELECT id, v FROM m3_t",
                )
                s.register()
                assert s.manager is not None
                _run(s.conn, "DROP VIEW m3_live")
                s.commit()
                with self.assertRaises(manager_module.UnsafeReplacementError) as raised:
                    s.manager.apply_schema_ddl(script)
                self.assertIn("transaction", str(raised.exception))
                self.assertIn("Nothing was executed", str(raised.exception))
                s.conn.rollback()
                self.assertEqual(_rows(s.conn, "SELECT * FROM m3_t"), ["(1, 10)", "(2, 20)"])
                s.commit()
        # No rewrite, no refusal: the script runs and the view stays as it was.
        s = self.scenario(
            ["CREATE TABLE m3_t (id INT PRIMARY KEY, v INT)", "INSERT INTO m3_t VALUES (1, 10)"], "SELECT id, v FROM m3_t"
        )
        s.register()
        assert s.manager is not None
        s.manager.apply_schema_ddl("BEGIN; CREATE INDEX m3_t_v ON m3_t (v); COMMIT")
        self.assertEqual(self.drift(s), "ok")
        s.assert_exact("a script with its own transaction")

    def test_reading_the_evidence_leaves_the_callers_search_path_as_it_was(self) -> None:
        """Whatever way the caller set its path (SET LOCAL, SET, on an
        autocommit connection, inside an explicit transaction of one), reading
        the evidence gives it back as found, also after the commit, and does not
        end or start the caller's transaction."""
        from psycopg2 import extensions

        tables = [("public", "m3_nowhere")]
        functions = [("m3s", "g")]
        # A function whose deparsed signature names its enum with or without the schema, by the caller's path.
        s = self.scenario(
            [
                "CREATE SCHEMA m3s",
                "CREATE TYPE m3s.mood AS ENUM ('a', 'b')",
                "CREATE FUNCTION m3s.g(m m3s.mood) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT 1'",
            ],
            "SELECT 1",
        )
        reference = binding.result_evidence(s.conn, "postgres", tables, functions)
        s.commit()
        self.assertTrue(any("m3s.mood" in line for line in reference), reference)

        def show(conn: Any) -> str:
            cur = conn.cursor()
            cur.execute("SHOW search_path")
            value = str(cur.fetchone()[0])
            cur.close()
            return value

        class FailingEnumLookup:
            """The cursor, with the enum lookup failing."""

            def __init__(self, cur: Any) -> None:
                self._cur = cur

            def execute(self, sql: str, params: Any = None) -> None:
                if "pg_enum e" in sql:
                    raise RuntimeError("lookup failed")
                self._cur.execute(sql, params)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._cur, name)

        cases = {
            # name: (autocommit, statements before, fail midway, search_path in the transaction, after it ends)
            "SET LOCAL": (False, ["SET LOCAL search_path = m3s, public"], False, "m3s, public", "default"),
            "SET": (False, ["SET search_path = m3s, public"], False, "m3s, public", "m3s, public"),
            "nothing set": (False, [], False, "default", "default"),
            "SET LOCAL, a failing lookup": (False, ["SET LOCAL search_path = m3s, public"], True, "m3s, public", "default"),
            "autocommit, SET": (True, ["SET search_path = m3s, public"], False, "m3s, public", "m3s, public"),
            "autocommit, a failing lookup": (True, ["SET search_path = m3s, public"], True, "m3s, public", "m3s, public"),
            "autocommit, BEGIN and SET LOCAL": (True, ["BEGIN", "SET LOCAL search_path = m3s, public"], False, "m3s, public", "default"),
        }
        for name, (autocommit, before, fail, inside, after) in cases.items():
            with self.subTest(case=name):
                conn = self.e.connect()
                self.addCleanup(conn.close)
                default = show(conn)
                conn.rollback()
                conn.autocommit = autocommit
                cur = conn.cursor()
                for stmt in before:
                    cur.execute(stmt)
                state = conn.info.transaction_status
                try:
                    if fail:
                        with self.assertRaisesRegex(RuntimeError, "lookup failed"):
                            from matview.binding import _pg_evidence

                            _pg_evidence.result_evidence(FailingEnumLookup(cur), tables, functions, transaction_local=not autocommit)
                        if not autocommit:
                            conn.rollback()
                            state = conn.info.transaction_status
                    else:
                        self.assertEqual(binding.result_evidence(conn, "postgres", tables, functions), reference)
                    if not (fail and not autocommit):
                        self.assertEqual(show(conn), default if inside == "default" else inside)
                        if autocommit or state != extensions.TRANSACTION_STATUS_IDLE:
                            self.assertEqual(conn.info.transaction_status, state)
                    if conn.info.transaction_status != extensions.TRANSACTION_STATUS_IDLE:
                        if autocommit:
                            cur.execute("COMMIT")
                        else:
                            conn.commit()
                    self.assertEqual(show(conn), default if after == "default" else after)
                finally:
                    cur.close()

    def test_a_script_that_rewrites_nothing_a_registered_view_reads_is_not_refused(self) -> None:
        """Only a rewrite of a table a registered view reads makes a script's own
        transaction control a problem; a USING of another kind (USING INDEX) is
        no rewrite at all."""
        setup = [
            "CREATE TABLE m3_t (id INT NOT NULL, v INT)",
            "CREATE UNIQUE INDEX m3_ti ON m3_t (id)",
            "CREATE TABLE m3_u (id INT PRIMARY KEY, x INT)",
            "INSERT INTO m3_t VALUES (1, 10), (2, 20)",
            "INSERT INTO m3_u VALUES (1, 1)",
        ]
        cases = {
            "USING INDEX, view reads the table": (True, "BEGIN; ALTER TABLE m3_t ADD CONSTRAINT m3_tpk PRIMARY KEY USING INDEX m3_ti; COMMIT"),
            "USING INDEX, no view": (False, "BEGIN; ALTER TABLE m3_t ADD CONSTRAINT m3_tpk PRIMARY KEY USING INDEX m3_ti; COMMIT"),
            "rewrite of a table no view reads": (True, "BEGIN; ALTER TABLE m3_u ALTER COLUMN x TYPE bigint USING x::bigint; COMMIT"),
            "rewrite, no registered view": (False, "BEGIN; ALTER TABLE m3_u ALTER x TYPE bigint USING x::bigint; COMMIT"),
            "opaque rewrite, no registered view": (False, "BEGIN; ALTER TABLE m3_u ALTER x TYPE bigint USING x::bigint, ENABLE TRIGGER ALL; COMMIT"),
        }
        for name, (registered, script) in cases.items():
            with self.subTest(case=name):
                s = self.scenario(setup, "SELECT id, v FROM m3_t")
                if registered:
                    s.register()
                else:
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        s.manager = MaterializedViewManager(s.conn)
                assert s.manager is not None
                s.manager.apply_schema_ddl(script)
                s.commit()
                if registered:
                    self.assertEqual(self.drift(s), "ok")
                    s.write("INSERT INTO m3_t VALUES (3, 30)", "UPDATE m3_t SET v = v + 1")
                cur = s.conn.cursor()
                cur.execute("SELECT 1 FROM pg_index WHERE indrelid = 'm3_t'::regclass AND indisprimary")
                has_pk = cur.fetchone() is not None
                cur.execute("SELECT format_type(atttypid, NULL) FROM pg_attribute WHERE attrelid = 'm3_u'::regclass AND attname = 'x'")
                x_type = cur.fetchone()[0]
                cur.close()
                s.commit()
                self.assertEqual(has_pk, "m3_ti" in script)
                self.assertEqual(x_type, "bigint" if "m3_u" in script else "integer")

    def test_a_restored_table_has_the_same_column_evidence(self) -> None:
        """A dump and restore renumbers the columns without the dropped ones
        (attnum 1, 3, 4 becomes 1, 2, 3): the same table must not look
        changed, so the evidence ranks the live columns instead of reading
        attnum. The restored table is a fresh one with the same live columns."""
        s = self.scenario(
            [
                "CREATE TABLE m3_t (id INT PRIMARY KEY, junk INT, k INT, v INT, w TEXT GENERATED ALWAYS AS (k::text) STORED)",
                "ALTER TABLE m3_t DROP COLUMN junk",
                "CREATE TABLE m3_u (id INT PRIMARY KEY, k INT, v INT, w TEXT GENERATED ALWAYS AS (k::text) STORED)",
            ],
            "SELECT id, v FROM m3_t",
        )

        def evidence(table: str) -> List[str]:
            lines = binding.result_evidence(s.conn, "postgres", [("public", table)], ())
            s.commit()
            return [line.replace(table, "m3_x") for line in lines]

        cur = s.conn.cursor()
        cur.execute("SELECT attname, attnum FROM pg_attribute WHERE attrelid = 'm3_t'::regclass AND attnum > 0 AND NOT attisdropped ORDER BY attnum")
        attnums = [n for _, n in cur.fetchall()]
        cur.close()
        s.commit()
        self.assertNotEqual(attnums, list(range(1, len(attnums) + 1)), "the table has no gap: the scenario proves nothing")
        self.assertEqual(evidence("m3_t"), evidence("m3_u"))

    def test_a_new_stored_generation_expression_is_drift(self) -> None:
        """ALTER COLUMN .. SET EXPRESSION (PostgreSQL 17+) recomputes a stored
        generated column in place. Another schema holds a table of the same
        name that the search_path hides."""
        setup = [
            "CREATE SCHEMA m3s",
            "CREATE TABLE m3s.m3_gt (id INT PRIMARY KEY, v INT, g INT GENERATED ALWAYS AS (v * 2) STORED)",
            "CREATE TABLE public.m3_gt (id INT PRIMARY KEY, v INT, g INT GENERATED ALWAYS AS (v + 1) STORED)",
            "INSERT INTO m3s.m3_gt (id, v) VALUES (1, 10), (2, 20)",
            "SET search_path = m3s, public",
        ]
        s = self.scenario(setup, "SELECT id, g FROM m3_gt")
        if self.server_version(s) < 170000:
            self.skipTest("ALTER COLUMN .. SET EXPRESSION needs PostgreSQL 17")
        self.assert_stale_and_repaired(
            s, "ALTER TABLE m3s.m3_gt ALTER COLUMN g SET EXPRESSION AS (v * 3)", ("INSERT INTO m3s.m3_gt (id, v) VALUES (3, 1)",)
        )

    def test_changes_that_leave_the_results_alone_are_not_drift(self) -> None:
        """No false drift from writes, statistics, indexes or DDL on tables and
        types the view does not read."""
        s = self.scenario(
            [
                "CREATE TYPE m3_mood AS ENUM ('sad', 'happy')",
                "CREATE TYPE m3_other AS ENUM ('a', 'b')",
                "CREATE TABLE m3_t (id INT PRIMARY KEY, k INT, v INT, m m3_mood)",
                "CREATE TABLE m3_u (id INT PRIMARY KEY, o m3_other)",
                "INSERT INTO m3_t VALUES (1, 1, 10, 'sad'), (2, 1, 20, 'happy')",
                "CREATE FUNCTION m3_f(int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 * 2'",
                "CREATE FUNCTION m3_g(int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 * 2'",
            ],
            "SELECT k, SUM(m3_f(v)) AS s, MAX(m) AS m FROM m3_t GROUP BY k",
        )
        s.register()
        for stmt in (
            "INSERT INTO m3_t VALUES (3, 2, 5, 'sad')",
            "UPDATE m3_t SET v = v + 1",
            "ANALYZE m3_t",
            "ALTER TABLE m3_t ALTER COLUMN v SET STATISTICS 50",
            "CREATE INDEX m3_t_k ON m3_t (k)",
            "REINDEX TABLE m3_t",
            "ALTER TYPE m3_other RENAME VALUE 'a' TO 'z'",
            "CREATE OR REPLACE FUNCTION m3_g(int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 * 3'",
            "CREATE OR REPLACE FUNCTION m3_f(int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 * 2'",
            "INSERT INTO m3_u VALUES (1, 'z')",
        ):
            with self.subTest(stmt=stmt):
                _run(s.conn, stmt)
                s.commit()
                self.assertEqual(self.drift(s), "ok", stmt)
        s.assert_exact("harmless changes")

    def test_a_relabelled_enum_value_is_drift(self) -> None:
        """ALTER TYPE .. RENAME VALUE changes the text of stored values: of a
        column of the enum, of an array of it, of a domain over it, of a
        composite holding it."""
        base = [
            "CREATE TYPE m3_mood AS ENUM ('sad', 'happy')",
            "CREATE DOMAIN m3_dom AS m3_mood",
            "CREATE TYPE m3_comp AS (m m3_mood, n int)",
        ]
        cases = {
            "column": ("m m3_mood", "'sad'", "m::text"),
            "array": ("m m3_mood[]", "ARRAY['sad']::m3_mood[]", "m::text"),
            "domain": ("m m3_dom", "'sad'", "m::text"),
            "composite": ("m m3_comp", "ROW('sad', 1)::m3_comp", "m::text"),
        }
        for name, (column, value, projection) in cases.items():
            with self.subTest(case=name):
                s = self.scenario(
                    [*base, f"CREATE TABLE m3_t (id INT PRIMARY KEY, {column})", f"INSERT INTO m3_t VALUES (1, {value})"],
                    f"SELECT id, {projection} AS mt FROM m3_t",
                )
                self.assert_stale_and_repaired(
                    s, "ALTER TYPE m3_mood RENAME VALUE 'sad' TO 'blue'", ("UPDATE m3_t SET id = 2", "DELETE FROM m3_t")
                )

    def test_a_redefined_function_is_drift(self) -> None:
        """A function declared IMMUTABLE is trusted by the engine to depend on
        its arguments only; redefining it changes every stored result."""
        setup = [
            "CREATE TABLE m3_t (id INT PRIMARY KEY, v INT)",
            "INSERT INTO m3_t VALUES (1, 10), (2, 20)",
            "CREATE FUNCTION m3_f(int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 * 2'",
        ]
        writes = ("INSERT INTO m3_t VALUES (3, 1)", "UPDATE m3_t SET v = v + 1", "DELETE FROM m3_t WHERE id = 1")
        cases = {
            "sql body": (
                "SELECT id, m3_f(v) AS fv FROM m3_t",
                "CREATE OR REPLACE FUNCTION m3_f(int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 * 3'",
            ),
            "plpgsql body": (
                "SELECT id, m3_f(v) AS fv FROM m3_t",
                "CREATE OR REPLACE FUNCTION m3_f(int) RETURNS int IMMUTABLE LANGUAGE plpgsql AS 'BEGIN RETURN $1 * 3; END'",
            ),
            "aggregated": (
                "SELECT id, SUM(m3_f(v)) AS s FROM m3_t GROUP BY id",
                "CREATE OR REPLACE FUNCTION m3_f(int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 + 100'",
            ),
        }
        for name, (select, ddl) in cases.items():
            with self.subTest(case=name):
                self.assert_stale_and_repaired(self.scenario(setup, select), ddl, writes)

    def test_a_function_called_by_a_bound_function_body_is_followed(self) -> None:
        """The server records the callee of a ``BEGIN ATOMIC`` body (PostgreSQL
        14+): redefining the callee, or the outer body itself (which has no
        source text), changes the outer function's results."""
        setup = [
            "CREATE TABLE m3_t (id INT PRIMARY KEY, v INT)",
            "INSERT INTO m3_t VALUES (1, 10), (2, 20)",
            "CREATE FUNCTION m3_g(int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 * 2'",
        ]
        outer = "CREATE FUNCTION m3_f(int) RETURNS int IMMUTABLE LANGUAGE sql BEGIN ATOMIC SELECT m3_g($1) + 1; END"
        for name, ddl in {
            "callee": "CREATE OR REPLACE FUNCTION m3_g(int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 * 5'",
            "outer body": "CREATE OR REPLACE FUNCTION m3_f(int) RETURNS int IMMUTABLE LANGUAGE sql BEGIN ATOMIC SELECT m3_g($1) + 100; END",
        }.items():
            with self.subTest(redefined=name):
                s = self.scenario(setup, "SELECT id, m3_f(v) AS fv FROM m3_t")
                if self.server_version(s) < 140000:
                    self.skipTest("BEGIN ATOMIC function bodies need PostgreSQL 14")
                _run(s.conn, outer)
                s.commit()
                self.assert_stale_and_repaired(s, ddl, ("INSERT INTO m3_t VALUES (3, 1)", "UPDATE m3_t SET v = v + 1"))

    def test_a_redefined_aggregate_support_function_is_drift(self) -> None:
        """A user-defined aggregate runs its transition function: the view
        depends on it although it never names it."""
        s = self.scenario(
            [
                "CREATE TABLE m3_t (id INT PRIMARY KEY, k INT, v INT)",
                "INSERT INTO m3_t VALUES (1, 1, 10), (2, 1, 5)",
                "CREATE FUNCTION m3_g(int, int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 + $2'",
                "CREATE AGGREGATE m3_agg(int) (SFUNC = m3_g, STYPE = int, INITCOND = '0')",
            ],
            "SELECT k, m3_agg(v) AS a FROM m3_t GROUP BY k",
        )
        self.assert_stale_and_repaired(
            s,
            "CREATE OR REPLACE FUNCTION m3_g(int, int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 + $2 * 2'",
            ("INSERT INTO m3_t VALUES (3, 1, 1)", "DELETE FROM m3_t WHERE id = 1"),
        )

    def test_a_redefined_aggregate_is_drift(self) -> None:
        """CREATE OR REPLACE AGGREGATE changes results with no function being
        redefined: the initial state, the final function, the transition
        function it names."""
        if self.server_version(self.scenario([], "SELECT 1")) < 120000:
            self.skipTest("CREATE OR REPLACE AGGREGATE needs PostgreSQL 12")
        setup = [
            "CREATE TABLE m3_t (id INT PRIMARY KEY, k INT, v INT)",
            "INSERT INTO m3_t VALUES (1, 1, 10), (2, 1, 5), (3, 2, 7)",
            "CREATE FUNCTION m3_g(int, int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 + $2'",
            "CREATE FUNCTION m3_g2(int, int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 + $2'",
            "CREATE FUNCTION m3_fin(int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 * 2'",
            "CREATE AGGREGATE m3_agg(int) (SFUNC = m3_g, STYPE = int, INITCOND = '0')",
        ]
        for name, ddl in {
            "initial state": "CREATE OR REPLACE AGGREGATE m3_agg(int) (SFUNC = m3_g, STYPE = int, INITCOND = '100')",
            "final function": "CREATE OR REPLACE AGGREGATE m3_agg(int) (SFUNC = m3_g, STYPE = int, INITCOND = '0', FINALFUNC = m3_fin)",
            "transition function": "CREATE OR REPLACE AGGREGATE m3_agg(int) (SFUNC = m3_g2, STYPE = int, INITCOND = '0', FINALFUNC = m3_fin)",
        }.items():
            with self.subTest(changed=name):
                s = self.scenario(setup, "SELECT k, m3_agg(v) AS a FROM m3_t GROUP BY k")
                if name == "transition function":
                    _run(s.conn, "CREATE OR REPLACE AGGREGATE m3_agg(int) (SFUNC = m3_g, STYPE = int, INITCOND = '0', FINALFUNC = m3_fin)")
                    s.commit()
                    _run(s.conn, "CREATE OR REPLACE FUNCTION m3_g2(int, int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 + $2 * 3'")
                    s.commit()
                self.assert_stale_and_repaired(s, ddl, ("INSERT INTO m3_t VALUES (4, 1, 1)", "DELETE FROM m3_t WHERE id = 1"))

    def test_an_enum_a_bound_function_body_names_is_followed(self) -> None:
        """The body (BEGIN ATOMIC) uses the enum only as the type of an
        expression: no column, argument or result has it, but the server
        records the dependency."""
        s = self.scenario(
            [
                "CREATE TYPE m3_mood AS ENUM ('sad', 'happy')",
                "CREATE TABLE m3_t (id INT PRIMARY KEY, v INT)",
                "INSERT INTO m3_t VALUES (1, 1), (2, 2)",
            ],
            "SELECT id, m3_f(v) AS label FROM m3_t",
        )
        if self.server_version(s) < 140000:
            self.skipTest("BEGIN ATOMIC function bodies need PostgreSQL 14")
        _run(s.conn, "CREATE FUNCTION m3_f(i int) RETURNS text IMMUTABLE LANGUAGE sql BEGIN ATOMIC SELECT (enum_range(NULL::m3_mood))[i]::text; END")
        s.commit()
        self.assert_stale_and_repaired(
            s, "ALTER TYPE m3_mood RENAME VALUE 'sad' TO 'blue'", ("INSERT INTO m3_t VALUES (3, 1)", "UPDATE m3_t SET v = 3 - v")
        )

    def test_swapping_the_names_of_two_columns_of_the_same_type_is_drift(self) -> None:
        """Name, type, nullability and key membership of every column are as
        they were, yet the view reads the other column's values."""
        s = self.scenario(
            ["CREATE TABLE m3_t (id INT PRIMARY KEY, k INT, v INT)", "INSERT INTO m3_t VALUES (1, 100, 10), (2, 200, 20)"],
            "SELECT id, v FROM m3_t",
        )
        self.assert_stale_and_repaired(
            s,
            "ALTER TABLE m3_t RENAME COLUMN v TO tmp; ALTER TABLE m3_t RENAME COLUMN k TO v; ALTER TABLE m3_t RENAME COLUMN tmp TO k",
            ("INSERT INTO m3_t VALUES (3, 1, 2)", "UPDATE m3_t SET v = v + 1", "DELETE FROM m3_t WHERE id = 1"),
        )

    def test_column_positions_are_not_drift_unless_a_column_moves(self) -> None:
        """Writes, TRUNCATE, VACUUM FULL, CLUSTER and the drop of a column the
        view does not read leave the positions of the others as they were;
        replacing a column is still seen."""
        s = self.scenario(
            [
                "CREATE TABLE m3_t (id INT PRIMARY KEY, z INT, v INT)",
                "INSERT INTO m3_t VALUES (1, 1, 10), (2, 2, 20)",
            ],
            "SELECT id, v FROM m3_t",
        )
        s.register()
        for stmt in ("INSERT INTO m3_t VALUES (3, 3, 30)", "UPDATE m3_t SET v = v + 1", "TRUNCATE m3_t", "INSERT INTO m3_t VALUES (4, 4, 40)", "CLUSTER m3_t USING m3_t_pkey"):
            with self.subTest(stmt=stmt):
                _run(s.conn, stmt)
                s.commit()
                self.assertEqual(self.drift(s), "ok", stmt)
        s.conn.autocommit = True
        try:
            for stmt in ("VACUUM FULL m3_t", "VACUUM FREEZE m3_t"):
                with self.subTest(stmt=stmt):
                    _run(s.conn, stmt)
                    self.assertEqual(self.drift(s), "ok", stmt)
        finally:
            s.conn.autocommit = False
        s.assert_exact("maintenance")
        # A column the view does not read is dropped and another one added: seen (the table changed), repaired.
        self.change(s, "ALTER TABLE m3_t DROP COLUMN z; ALTER TABLE m3_t ADD COLUMN w INT")
        self.assertNotEqual(self.drift(s), "ok")
        assert s.manager is not None
        s.manager.repair_view("m3_mv")
        s.commit()
        self.assertEqual(self.drift(s), "ok")
        s.assert_exact("repair")
        s.write("INSERT INTO m3_t VALUES (5, 50, 7)", "UPDATE m3_t SET v = v + 1")

    def test_an_enum_only_a_followed_function_uses_is_drift(self) -> None:
        """The enum is neither a column of the table nor written in the
        function's source text: it is the function's result type, which the
        server records as a dependency of the function (as it does for the
        types of its arguments, which a view can only feed from sources that
        are followed already)."""
        s = self.scenario(
            [
                "CREATE TYPE m3_mood AS ENUM ('sad', 'happy')",
                "CREATE TABLE m3_t (id INT PRIMARY KEY, v INT)",
                "INSERT INTO m3_t VALUES (1, 1), (2, -1)",
                "CREATE FUNCTION m3_f(int) RETURNS m3_mood IMMUTABLE LANGUAGE sql AS 'SELECT enum_first(NULL::m3_mood)'",
            ],
            "SELECT id, m3_f(v)::text AS m FROM m3_t",
        )
        self.assert_stale_and_repaired(
            s, "ALTER TYPE m3_mood RENAME VALUE 'sad' TO 'blue'", ("INSERT INTO m3_t VALUES (3, 5)", "UPDATE m3_t SET v = -v")
        )

    def test_a_function_behind_an_operator_of_a_bound_body_is_followed(self) -> None:
        setup = [
            "CREATE TABLE m3_t (id INT PRIMARY KEY, v INT)",
            "INSERT INTO m3_t VALUES (1, 10), (2, 20)",
            "CREATE FUNCTION m3_g(int, int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 + $2'",
            "CREATE OPERATOR @+ (LEFTARG = int, RIGHTARG = int, FUNCTION = m3_g)",
        ]
        s = self.scenario(setup, "SELECT id, m3_f(v) AS fv FROM m3_t")
        if self.server_version(s) < 140000:
            self.skipTest("BEGIN ATOMIC function bodies need PostgreSQL 14")
        _run(s.conn, "CREATE FUNCTION m3_f(int) RETURNS int IMMUTABLE LANGUAGE sql BEGIN ATOMIC SELECT $1 @+ 1; END")
        s.commit()
        self.assert_stale_and_repaired(
            s,
            "CREATE OR REPLACE FUNCTION m3_g(int, int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 + $2 * 7'",
            ("INSERT INTO m3_t VALUES (3, 1)",),
        )

    def test_a_rewrite_by_a_script_survives_a_failed_synchronization(self) -> None:
        """The mark is made in the DDL's own transaction: if the repair never
        runs (here: it raises), the view is reported as drifted and repair_view
        restores it."""
        s = self.scenario(
            ["CREATE TABLE m3_t (id INT PRIMARY KEY, v INT)", "INSERT INTO m3_t VALUES (1, 10), (2, 20)"],
            "SELECT id, v FROM m3_t",
        )
        s.register()
        assert s.manager is not None
        _run(s.conn, "DROP VIEW m3_live")
        s.commit()
        with mock.patch.object(s.manager, "_synchronize_views_after_ddl", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                s.manager.apply_schema_ddl("ALTER TABLE m3_t ALTER COLUMN v TYPE int USING v * 10")
        _run(s.conn, f"CREATE VIEW m3_live AS {s.select}")
        s.commit()
        self.assertNotEqual(_rows(s.conn, "SELECT * FROM m3_mv"), _rows(s.conn, "SELECT * FROM m3_live"))
        s.commit()
        self.assertEqual(self.drift(s), "drifted")
        s.manager.repair_view("m3_mv")
        s.commit()
        self.assertEqual(self.drift(s), "ok")
        s.assert_exact("repair")


if __name__ == "__main__":
    unittest.main(verbosity=2)

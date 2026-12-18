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

from matview import binding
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


if __name__ == "__main__":
    unittest.main(verbosity=2)

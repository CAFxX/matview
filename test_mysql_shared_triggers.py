#!/usr/bin/env python3
"""MySQL/MariaDB maintenance triggers shared per (table, timing, event).

Contract (matview/mysql_shared_triggers.py, AGENTS.md semantic-equivalence
invariant): however many views read one base table, at most six triggers
(BEFORE/AFTER x INSERT/UPDATE/DELETE) are installed on it, each running every
view's block; every view equals its original query on the live tables after
registration, DML, rollback, a drop of any other view and a rebuild; and the
parsed trigger memory a session holds grows with the number of views, not with
its square (the measured defect: 20 float views on one table held 1.27 GiB on
MySQL 8.4 for one UPDATE).

Pure tests need no server. Native tests need MYSQL_DSN (MySQL or MariaDB) and
use their own tables and object prefix; the oracle is the original SELECT run
as a plain view on the same server, compared as typed multisets (no tolerance;
the data keeps float sums exactly representable, so a difference is a bug).
"""

from __future__ import annotations

import os
import sys
import threading
import time
import unittest
import uuid
import warnings
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Tuple

from hypothesis import given, settings, strategies as st

from matview import mysql_shared_triggers as mst
from matview.manager import UnsafeReplacementError
from matview_sync import Dialect, MaterializedViewManager, generate_materialized_view, parse_table_schema
from test_matview_sync import FLOAT_OPT_IN

SCHEMA = (
    "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, x DOUBLE, n INT NOT NULL, KEY (g));"
    "CREATE TABLE u (id INT PRIMARY KEY, g INT NOT NULL, y INT NOT NULL, KEY (g));"
)

# One view per maintenance shape ({t}, {u}: the base tables).
VIEWS: Dict[str, str] = {
    "sum_int": "SELECT g, SUM(n) AS s, COUNT(*) AS c FROM {t} GROUP BY g",
    "minmax": "SELECT g, MIN(n) AS lo, MAX(n) AS hi FROM {t} GROUP BY g",
    "flt_sum": "SELECT g, SUM(x + 1) AS s, COUNT(*) AS c FROM {t} GROUP BY g",
    "flt_sum2": "SELECT g, SUM(x + 2) AS s, COUNT(*) AS c FROM {t} GROUP BY g",
    "flt_var": "SELECT g, VAR_POP(x) AS v FROM {t} GROUP BY g",
    "distinct": "SELECT g, COUNT(DISTINCT n) AS d FROM {t} GROUP BY g",
    "global": "SELECT SUM(n) AS s, COUNT(*) AS c FROM {t}",
    "proj": "SELECT id, n + 1 AS m FROM {t}",
    "join": "SELECT {t}.g, SUM({u}.y) AS s, COUNT(*) AS c FROM {t} JOIN {u} ON {t}.g = {u}.g GROUP BY {t}.g",
    "union_all": "SELECT g, n AS v FROM {t} UNION ALL SELECT g, y FROM {u}",
}

# Statements run on an independent autocommit writer after registration.
DML: Sequence[str] = (
    "INSERT INTO {t} VALUES (100, 1, 1.5, 7)",
    "INSERT INTO {t} VALUES (101, 9, 2.5, 3), (102, 9, 0.5, 4), (103, 1, NULL, 5)",
    "UPDATE {t} SET x = x + 1, n = n + 1 WHERE id = 3",
    "UPDATE {t} SET g = 9 WHERE id = 4",
    "UPDATE {t} SET n = n WHERE g = 1",
    "UPDATE {t} SET x = NULL WHERE id = 100",
    "DELETE FROM {t} WHERE id = 101",
    "INSERT INTO {t} VALUES (3, 2, 4.5, 6) ON DUPLICATE KEY UPDATE n = n + 10, x = VALUES(x)",
    "REPLACE INTO {t} VALUES (4, 3, 3.5, 2)",
    "INSERT IGNORE INTO {t} VALUES (4, 7, 7.5, 1)",
    "INSERT INTO {t} SELECT id + 1000, g, x, n FROM {t} WHERE g IN (1, 9)",
    "UPDATE {t} SET g = g + 1",
    "INSERT INTO {u} VALUES (100, 1, 5), (101, 9, 6)",
    "UPDATE {u} SET y = y + 1, g = 3 WHERE id = 2",
    "DELETE FROM {u} WHERE id = 100",
    "DELETE FROM {t} WHERE g = 9",
    "DELETE FROM {t}",
    "INSERT INTO {t} VALUES (1, 1, 0.5, 1), (2, 1, 1.5, 2)",
)


def _generated_triggers(select_sql: str, engine: str = "mysql:8.4") -> List[str]:
    plan = generate_materialized_view(parse_table_schema(SCHEMA), f"CREATE VIEW v AS {select_sql.format(t='t', u='u')};", engine_version=engine, ignore_limitations=True, accept_limitations=FLOAT_OPT_IN)
    return list(plan.trigger_ddls)


class ParseRowTriggerTests(unittest.TestCase):
    def test_generated_triggers_parse_and_roundtrip_on_both_engines(self) -> None:
        for engine in ("mysql:8.4", "mariadb:11.8"):
            for name, select in VIEWS.items():
                for ddl in _generated_triggers(select, engine):
                    with self.subTest(engine=engine, view=name):
                        rt = mst.parse_row_trigger(ddl)
                        self.assertIn(rt.timing, {"BEFORE", "AFTER"})
                        self.assertIn(rt.event, {"INSERT", "UPDATE", "DELETE"})
                        self.assertTrue(rt.body.startswith("BEGIN") and rt.body.endswith("END"))
                        self.assertIn(rt.body, ddl)
                        # A shared trigger of one block is a valid trigger of the same table and event that runs the block.
                        outer = mst.parse_row_trigger(mst.SharedTrigger("x", rt.timing, rt.event, rt.table, (rt.body,)).ddl())
                        self.assertEqual(outer[:3], rt[:3])
                        self.assertEqual(outer.body, f"BEGIN\n{rt.body};\nEND")

    def test_keywords_in_strings_comments_and_quoted_names_do_not_confuse_the_parse(self) -> None:
        ddl = (
            "CREATE TRIGGER `begin on for each row` AFTER UPDATE ON `d`.`for` -- BEGIN END;\n"
            "FOR EACH ROW\n"
            "BEGIN\n"
            "    SET @a = 'END; BEGIN -- x';  /* END; */\n"
            "    IF NEW.`end` IS NULL THEN SET @b = \"FOR EACH ROW BEGIN\"; END IF;\n"
            "END;"
        )
        rt = mst.parse_row_trigger(ddl)
        self.assertEqual((rt.timing, rt.event, rt.table), ("AFTER", "UPDATE", "`d`.`for`"))
        self.assertTrue(rt.body.startswith("BEGIN\n    SET @a = 'END; BEGIN -- x';"))
        self.assertTrue(rt.body.endswith("END IF;\nEND"))
        self.assertEqual(mst.table_parts(rt.table), ("d", "for"))

    def test_shapes_that_cannot_be_shared_are_refused(self) -> None:
        for bad in (
            "SELECT 1",
            "CREATE TABLE t (a INT)",
            "CREATE TRIGGER x AFTER INSERT ON t FOR EACH ROW SET @a = 1",  # no BEGIN ... END body
            "CREATE TRIGGER x AFTER INSERT ON t FOR EACH ROW BEGIN SET @a = 1;",  # no END
            "CREATE TRIGGER x AFTER TRUNCATE ON t FOR EACH ROW BEGIN SET @a = 1; END",
            "CREATE TRIGGER x AFTER INSERT ON t FOR EACH STATEMENT BEGIN SET @a = 1; END",
            "CREATE TRIGGER AFTER INSERT ON FOR EACH ROW BEGIN END",
        ):
            with self.subTest(ddl=bad), self.assertRaises(ValueError):
                mst.parse_row_trigger(bad)


class SharedNameTests(unittest.TestCase):
    @staticmethod
    def _rt(table: str = "`t`", timing: str = "AFTER", event: str = "INSERT") -> mst.RowTrigger:
        return mst.RowTrigger(timing, event, table, "BEGIN\nEND")

    def test_name_depends_on_prefix_table_timing_and_event_only(self) -> None:
        base = mst.shared_trigger_name("__matview_", self._rt())
        self.assertEqual(base, mst.shared_trigger_name("__matview_", mst.RowTrigger("AFTER", "INSERT", "t", "BEGIN\nSET @a=1;\nEND")))
        others = {
            mst.shared_trigger_name("app_", self._rt()),
            mst.shared_trigger_name("__matview_", self._rt("`u`")),
            mst.shared_trigger_name("__matview_", self._rt(timing="BEFORE")),
            mst.shared_trigger_name("__matview_", self._rt(event="UPDATE")),
            mst.shared_trigger_name("__matview_", self._rt(event="DELETE")),
        }
        self.assertEqual(len(others | {base}), 6)

    def test_names_stay_distinct_and_bounded_for_awkward_tables(self) -> None:
        tables = ["`T`", "`t`", "`Tt`", "`tt`", "`a b`", "`a_b`", "`" + "x" * 60 + "1`", "`" + "x" * 60 + "2`", "`é`", "`d`.`t`"]
        names = [mst.shared_trigger_name("__matview_", self._rt(t)) for t in tables]
        self.assertEqual(len(set(names)), len(tables), names)
        self.assertEqual(len({n.lower() for n in names}), len(tables), "names must differ beyond case")
        self.assertTrue(all(len(n) <= 64 for n in names), names)


_block = st.text(alphabet="abcdef; \n", min_size=0, max_size=12).map(lambda s: f"BEGIN\n{s}\nEND")


def _entry(object_prefix: str, blocks: Sequence[Tuple[str, str, str, str]]) -> Dict[str, Any]:
    ddls = [
        f"CREATE TRIGGER x_{i} {timing} {event} ON `{table}` FOR EACH ROW\n{body};"
        for i, (table, timing, event, body) in enumerate(blocks)
    ]
    return {"trigger_ddls": ddls}


class DesiredTriggersPropertyTests(unittest.TestCase):
    @settings(max_examples=60, deadline=None)
    @given(
        st.dictionaries(
            st.text(alphabet="abXYz_09", min_size=1, max_size=6),
            st.lists(
                st.tuples(st.sampled_from(["t", "u"]), st.sampled_from(["BEFORE", "AFTER"]), st.sampled_from(["INSERT", "UPDATE", "DELETE"]), _block),
                min_size=1,
                max_size=4,
                unique_by=lambda b: b[:3],
            ),
            min_size=1,
            max_size=5,
        ),
        st.randoms(use_true_random=False),
    )
    def test_every_block_runs_once_in_view_name_order_whatever_the_catalog_order(self, views: Dict[str, Any], rnd: Any) -> None:
        catalog = {name: _entry("p_", blocks) for name, blocks in views.items()}
        shuffled = dict(rnd.sample(sorted(catalog.items()), len(catalog)))
        want = mst.desired_triggers("p_", catalog)
        self.assertEqual(want, mst.desired_triggers("p_", shuffled))
        for name, trig in want.items():
            expected = tuple(
                blk[3] for view in sorted(views) for blk in views[view] if mst.shared_trigger_name("p_", mst.RowTrigger(blk[1], blk[2], f"`{blk[0]}`", "")) == name
            )
            self.assertEqual(trig.bodies, expected)
        for view in catalog:
            without = mst.desired_triggers("p_", catalog, exclude=view)
            total_with = sum(len(t.bodies) for t in want.values())
            total_without = sum(len(t.bodies) for t in without.values())
            self.assertEqual(total_with - total_without, len(views[view]))

    def test_missing_views_sees_a_lost_block_and_a_lost_trigger(self) -> None:
        a = _entry("p_", [("t", "AFTER", "INSERT", "BEGIN\nSET @a = 1;\nEND")])
        b = _entry("p_", [("t", "AFTER", "INSERT", "BEGIN\nSET @b = 2;\nEND")])
        catalog = {"a": a, "b": b}
        live = {t.name.lower(): t.ddl() for t in mst.desired_triggers("p_", catalog).values()}
        self.assertEqual(mst.missing_views("p_", catalog, live), set())
        name = next(iter(live))
        only_a = {name: live[name].replace("SET @b = 2;", "SET @c = 3;")}
        self.assertEqual(mst.missing_views("p_", catalog, only_a), {"b"})
        self.assertEqual(mst.missing_views("p_", catalog, {}), {"a", "b"})


@unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN is not set; native MySQL/MariaDB test only")
class NativeSharedTriggerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Imported here: the pure tests above run (and are mutation-tested) without the native helpers.
        import test_registration_concurrent_writers as helpers

        cls.helpers = helpers
        cls.dsn = os.environ["MYSQL_DSN"]
        cls.monitor = cls.helpers._mysql_connect(cls.dsn, autocommit=True)
        with cls.monitor.cursor() as cur:
            cur.execute("SELECT VERSION()")
            cls.version = str(cur.fetchone()[0])
        cls.mariadb = "mariadb" in cls.version.lower()
        print(f"[native] {cls.version}", file=sys.stderr)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.monitor.close()

    def setUp(self) -> None:
        sfx = uuid.uuid4().hex[:8]
        self.t, self.u = f"st_t_{sfx}", f"st_u_{sfx}"
        self.prefix = f"__mvs{sfx}_"
        self.conns: List[Any] = []
        self.sql = {name: sel.format(t=self.t, u=self.u) for name, sel in VIEWS.items()}
        with self.monitor.cursor() as cur:
            cur.execute(f"CREATE TABLE {self.t} (id INT PRIMARY KEY, g INT NOT NULL, x DOUBLE, n INT NOT NULL, KEY (g)) ENGINE=InnoDB")
            cur.execute(f"CREATE TABLE {self.u} (id INT PRIMARY KEY, g INT NOT NULL, y INT NOT NULL, KEY (g)) ENGINE=InnoDB")
            cur.execute(f"INSERT INTO {self.t} VALUES (1,1,0.5,1),(2,1,1.5,2),(3,2,2.5,3),(4,2,NULL,4),(5,3,3.5,5)")
            cur.execute(f"INSERT INTO {self.u} VALUES (1,1,10),(2,2,20),(3,3,30)")
        self.mgr = self._manager()

    def tearDown(self) -> None:
        for conn in self.conns:
            self.helpers._HOOKS.pop(id(conn), None)
        cleanup = self.helpers._mysql_connect(self.dsn, autocommit=True)
        try:
            mgr = MaterializedViewManager(cleanup, dialect=Dialect.MYSQL, object_prefix=self.prefix)
            for name in list(mgr.get_catalog()):
                mgr.drop_view(name)
            with cleanup.cursor() as cur:
                for name in VIEWS:
                    cur.execute(f"DROP VIEW IF EXISTS live_{name}_{self.prefix}")
                cur.execute(f"DROP TABLE IF EXISTS {self.t}, {self.u}, {self.prefix}catalog")
        finally:
            cleanup.close()
            for conn in self.conns:
                conn.close()

    # --- helpers -------------------------------------------------------
    def _conn(self, autocommit: bool = False) -> Any:
        conn = self.helpers._mysql_connect(self.dsn, autocommit=autocommit)
        self.conns.append(conn)
        return conn

    def _manager(self, prefix: Optional[str] = None) -> MaterializedViewManager:
        return MaterializedViewManager(self._conn(), dialect=Dialect.MYSQL, object_prefix=prefix or self.prefix)

    def _register(self, name: str, mgr: Optional[MaterializedViewManager] = None, select: Optional[str] = None) -> str:
        """Register view ``name`` (with a plain live twin) and return its materialized name."""
        mv = f"mv_{name}_{self.prefix}"
        live = f"live_{name}_{self.prefix}"
        with self.monitor.cursor() as cur:
            cur.execute(f"CREATE OR REPLACE VIEW {live} AS {select or self.sql[name]}")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            (mgr or self.mgr).register_view(
                f"CREATE VIEW {mv} AS {select or self.sql[name]};",
                ignore_limitations=True,
                accept_limitations=[*FLOAT_OPT_IN, "MYSQL_NO_TRUNCATE_TRIGGER"],
            )
        return name

    def _rows(self, sql: str) -> Counter:
        with self.monitor.cursor() as cur:
            cur.execute(sql)
            return self.helpers._typed_bag(cur.fetchall())

    def _assert_equal_live(self, names: Sequence[str], when: str = "") -> None:
        for name in names:
            mv, live = self._rows(f"SELECT * FROM mv_{name}_{self.prefix}"), self._rows(f"SELECT * FROM live_{name}_{self.prefix}")
            self.assertEqual(mv, live, f"{name} != live view {when}:\n MV   {sorted(mv.items(), key=repr)}\n live {sorted(live.items(), key=repr)}")

    def _table_triggers(self, table: str) -> List[Tuple[str, str, str, str]]:
        with self.monitor.cursor() as cur:
            cur.execute(
                "SELECT TRIGGER_NAME, ACTION_TIMING, EVENT_MANIPULATION, ACTION_STATEMENT FROM information_schema.TRIGGERS "
                "WHERE EVENT_OBJECT_SCHEMA = DATABASE() AND EVENT_OBJECT_TABLE = %s ORDER BY ACTION_TIMING, EVENT_MANIPULATION, ACTION_ORDER",
                (table,),
            )
            return [tuple(str(c) for c in r) for r in cur.fetchall()]

    def _writer(self) -> Any:
        return self._conn(autocommit=True)

    def _dml(self, steps: Sequence[str], names: Sequence[str]) -> None:
        """Run ``steps`` on an independent autocommit writer; after each, every view equals its live twin."""
        with self._writer().cursor() as cur:
            for stmt in steps:
                stmt = stmt.format(t=self.t, u=self.u)
                cur.execute(stmt)
                self._assert_equal_live(names, f"after {stmt}")

    # --- tests ---------------------------------------------------------
    def test_ten_views_on_one_table_share_six_triggers_and_match_the_live_views(self) -> None:
        names = list(VIEWS)
        for name in names:
            self._register(name)
        self._assert_equal_live(names, "after registration")
        for table in (self.t, self.u):
            trigs = self._table_triggers(table)
            self.assertLessEqual(len(trigs), 6, [r[0] for r in trigs])
            self.assertTrue(all(r[0].startswith(f"{self.prefix}trgs_") for r in trigs), [r[0] for r in trigs])
        self.assertEqual({r[0].rsplit("_", 1)[1] for r in self._table_triggers(self.t)}, {"bi", "bd", "bu", "ai", "ad", "au"})
        self.assertEqual({r[0].rsplit("_", 1)[1] for r in self._table_triggers(self.u)}, {"ai", "ad", "au"})
        self._dml(DML, names)

    def test_a_rolled_back_transaction_leaves_every_view_unchanged(self) -> None:
        names = ["sum_int", "flt_sum", "minmax", "join"]
        for name in names:
            self._register(name)
        before = {n: self._rows(f"SELECT * FROM mv_{n}_{self.prefix}") for n in names}
        w = self._conn()
        with w.cursor() as cur:
            cur.execute(f"INSERT INTO {self.t} VALUES (200, 1, 9.5, 9), (201, 4, 1.5, 1)")
            cur.execute(f"UPDATE {self.t} SET g = 4, x = x + 1 WHERE id < 4")
            cur.execute(f"DELETE FROM {self.t} WHERE id = 5")
            cur.execute(f"UPDATE {self.u} SET y = y + 5")
        w.rollback()
        self.assertEqual(before, {n: self._rows(f"SELECT * FROM mv_{n}_{self.prefix}") for n in names})
        self._assert_equal_live(names, "after rollback")

    def test_dropping_any_view_keeps_the_others_maintained_and_the_last_removes_the_triggers(self) -> None:
        names = ["flt_sum", "sum_int", "minmax", "join", "flt_var"]
        for name in names:
            self._register(name)
        remaining = list(names)
        for step, victim in enumerate(["sum_int", "flt_var", "flt_sum", "join"]):
            self.assertTrue(self.mgr.drop_view(f"mv_{victim}_{self.prefix}"))
            remaining.remove(victim)
            bodies = " ".join(r[3] for r in self._table_triggers(self.t))
            self.assertNotIn(f"{self.prefix}store_mv_{victim}_{self.prefix}", bodies, f"{victim} still runs in a shared trigger")
            for keep in remaining:
                self.assertIn(f"mv_{keep}_{self.prefix}", bodies)
            self._dml([DML[step], DML[step + 4]], remaining)
        self.assertTrue(self.mgr.drop_view(f"mv_{remaining[0]}_{self.prefix}"))
        self.assertEqual(self._table_triggers(self.t), [])
        self.assertEqual(self._table_triggers(self.u), [])

    def test_registrations_with_other_prefixes_keep_their_own_triggers(self) -> None:
        other = self._manager(prefix=f"{self.prefix}o_")
        self._register("sum_int")
        self._register("flt_sum", mgr=other)
        names = {r[0] for r in self._table_triggers(self.t)}
        self.assertTrue(any(n.startswith(f"{self.prefix}trgs_") for n in names))
        self.assertTrue(any(n.startswith(f"{self.prefix}o_trgs_") for n in names))
        self._dml(DML[:6], ["sum_int", "flt_sum"])
        self.assertTrue(other.drop_view(f"mv_flt_sum_{self.prefix}"))
        self._dml(DML[6:9], ["sum_int"])

    def test_the_maintenance_after_trigger_runs_before_user_triggers(self) -> None:
        with self.monitor.cursor() as cur:
            cur.execute(f"CREATE TABLE {self.u}_log (a INT)")
            cur.execute(f"CREATE TRIGGER {self.prefix}user_ai AFTER INSERT ON {self.t} FOR EACH ROW INSERT INTO {self.u}_log VALUES (NEW.id)")
        try:
            self._register("sum_int")
            self._register("flt_sum")
            with self.monitor.cursor() as cur:
                cur.execute(
                    "SELECT TRIGGER_NAME FROM information_schema.TRIGGERS WHERE EVENT_OBJECT_SCHEMA = DATABASE() "
                    "AND EVENT_OBJECT_TABLE = %s AND ACTION_TIMING = 'AFTER' AND EVENT_MANIPULATION = 'INSERT' ORDER BY ACTION_ORDER",
                    (self.t,),
                )
                order = [r[0] for r in cur.fetchall()]
            self.assertEqual(order[-1], f"{self.prefix}user_ai", order)
            self.assertEqual(len(order), 2, order)
            self._dml(DML[:3], ["sum_int", "flt_sum"])
        finally:
            with self.monitor.cursor() as cur:
                cur.execute(f"DROP TRIGGER IF EXISTS {self.prefix}user_ai")
                cur.execute(f"DROP TABLE IF EXISTS {self.u}_log")

    def test_drift_reports_a_lost_block_or_trigger_and_reregistering_restores_it(self) -> None:
        names = ["sum_int", "flt_sum", "minmax"]
        for name in names:
            self._register(name)
        mv = {n: f"mv_{n}_{self.prefix}" for n in names}
        self.assertEqual(set(self._drift().values()), {"ok"})
        catalog = self.mgr.get_catalog()
        self.mgr.conn.commit()
        full = mst.desired_triggers(self.prefix, catalog)
        without = mst.desired_triggers(self.prefix, {v: e for v, e in catalog.items() if v != mv["flt_sum"]})
        # A trigger that runs flt_sum's block among others.
        shared_with_flt = sorted(n for n in full if n in without and without[n].bodies != full[n].bodies)
        self.assertTrue(shared_with_flt, "flt_sum shares no trigger with the other views")
        victim = shared_with_flt[0]
        with self.monitor.cursor() as cur:
            # Out of band, that shared trigger is rebuilt without the view's block ...
            cur.execute(f"DROP TRIGGER {victim}")
            cur.execute(without[victim].ddl(or_replace=False))
        drift = self._drift()
        self.assertEqual({v: drift[v] for v in mv.values()}, {mv["sum_int"]: "ok", mv["flt_sum"]: "triggers_missing", mv["minmax"]: "ok"})
        # ... and then the trigger is dropped altogether: every view that ran in it is flagged.
        ran_in_victim = {v for v, e in catalog.items() if victim in {n for n, _ in mst.entry_triggers(self.prefix, e)}}
        self.assertGreater(len(ran_in_victim), 1)
        with self.monitor.cursor() as cur:
            cur.execute(f"DROP TRIGGER {victim}")
        drift = self._drift()
        self.assertEqual({v for v in mv.values() if drift[v] == "triggers_missing"}, ran_in_victim, drift)
        # MySQL/MariaDB cannot replace a view atomically (DDL commits), so repair_view refuses
        # and the documented remedy is drop_view() and register_view() of the flagged views.
        self.mgr.conn.commit()
        with self.assertRaises(UnsafeReplacementError):
            self.mgr.repair_view()
        self.mgr.conn.rollback()
        for view in sorted(ran_in_victim):
            self.assertTrue(self.mgr.drop_view(view))
        for name in names:
            if mv[name] in ran_in_victim:
                self._register(name)
        self.assertEqual({v: s for v, s in self._drift().items() if s != "ok"}, {})
        self._dml(DML[:5], names)

    def test_a_writer_is_held_by_the_swap_and_its_change_is_maintained(self) -> None:
        """Replacing a shared trigger leaves no window in which a write is unmaintained.

        MySQL: the table is locked while its triggers are dropped and created, so
        a writer started between the DROP and the CREATE waits for the lock.
        MariaDB: CREATE OR REPLACE is atomic; the writer ran before it."""
        self._register("sum_int")
        self._register("flt_sum")
        conn = self._conn()
        hook = self.helpers._Hook()
        self.helpers._HOOKS[id(conn)] = hook
        mgr = MaterializedViewManager(conn, dialect=Dialect.MYSQL, object_prefix=self.prefix)
        writer_conn = self._writer()
        with writer_conn.cursor() as cur:
            cur.execute("SELECT CONNECTION_ID()")
            writer_sid = int(cur.fetchone()[0])
        statements = (
            f"INSERT INTO {self.t} VALUES (300, 1, 2.5, 8), (301, 5, 0.5, 2)",
            f"UPDATE {self.t} SET n = n + 3, x = x + 1 WHERE id IN (1, 300)",
            f"DELETE FROM {self.t} WHERE id = 2",
        )
        errors: List[BaseException] = []

        def write() -> None:
            try:
                with writer_conn.cursor() as cur:
                    for stmt in statements:
                        cur.execute(stmt)
            except BaseException as exc:  # reported below
                errors.append(exc)

        thread = threading.Thread(target=write, daemon=True)
        held: List[bool] = []

        def start_writer() -> None:
            thread.start()
            deadline = time.monotonic() + 20
            while thread.is_alive() and not self._waits_for_metadata_lock(writer_sid):
                self.assertLess(time.monotonic(), deadline, "the writer neither finished nor waited")
                thread.join(0.02)
            held.append(thread.is_alive())

        def statement_starts(sql: str, words: str) -> bool:
            return " ".join(sql.upper().split()).startswith(words)

        if self.mariadb:
            predicate = lambda sql, _seen: statement_starts(sql, "CREATE OR REPLACE TRIGGER")
        else:
            predicate = lambda sql, seen: statement_starts(sql, "CREATE TRIGGER") and bool(seen) and statement_starts(seen[-1], "DROP TRIGGER")
        hook.before(predicate, start_writer, nth=1)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            mgr.register_view(f"CREATE VIEW mv_minmax_{self.prefix} AS {self.sql['minmax']};", ignore_limitations=True, accept_limitations=[*FLOAT_OPT_IN, "MYSQL_NO_TRUNCATE_TRIGGER"])
        thread.join(40)
        self.assertFalse(thread.is_alive(), "the writer never finished")
        self.assertEqual(errors, [])
        self.assertEqual(hook.fired(), [True], "the swap interleaving was not exercised")
        if not self.mariadb:
            self.assertEqual(held, [True], "the writer was not held by the table lock")
        with self.monitor.cursor() as cur:
            cur.execute(f"CREATE OR REPLACE VIEW live_minmax_{self.prefix} AS {self.sql['minmax']}")
        self._assert_equal_live(["sum_int", "flt_sum", "minmax"], "after the swap")

    def _drift(self) -> Dict[str, str]:
        """check_schema_drift() on a fresh snapshot of the manager's connection, ended after (it holds metadata locks)."""
        self.mgr.conn.commit()
        try:
            return self.mgr.check_schema_drift()
        finally:
            self.mgr.conn.commit()

    def _waits_for_metadata_lock(self, sid: int) -> bool:
        with self.monitor.cursor() as cur:
            cur.execute("SELECT STATE FROM information_schema.PROCESSLIST WHERE ID = %s", (sid,))
            row = cur.fetchone()
        return bool(row and "metadata lock" in str(row[0] or "").lower())

    def test_string_literals_with_escapes_do_not_read_as_drift_and_survive_a_rejected_swap(self) -> None:
        """information_schema.TRIGGERS unescapes literals ('it''s' -> 'it's'); the shared trigger must not be judged or rebuilt from it."""
        select = f"SELECT g, SUM(n) AS s, COUNT(*) AS c FROM {self.t} WHERE g <> 99 AND n <> -77 AND '{{lit}}' <> 'zz' GROUP BY g"
        for i, lit in enumerate(("it''s", "a\\\\b")):
            self._register(f"lit{i}", select=select.format(lit=lit))
        self._register("flt_sum")
        names = ["lit0", "lit1", "flt_sum"]
        self.assertEqual({v: s for v, s in self._drift().items() if s != "ok"}, {})
        with self.monitor.cursor() as cur:
            before = {r[0]: mst.original_body(cur, r[0]) for r in self._table_triggers(self.t)}
            ai = next(n for n in before if n.endswith("_ai"))
            # A replacement the server rejects (unknown column): the old trigger must come back byte for byte.
            bad = mst.SharedTrigger(ai, "AFTER", "INSERT", f"`{self.t}`", ("BEGIN\nSET @x = NEW.no_such_column;\nEND",))
            self.monitor.commit()
            wanted = {ai: bad}
            with self.assertRaises(Exception):
                mst.sync_table(cur, self.mgr._execute_param, table=f"`{self.t}`", wanted=wanted, own_names={n.lower() for n in before}, mariadb=self.mariadb)
            after = {r[0]: mst.original_body(cur, r[0]) for r in self._table_triggers(self.t)}
        self.assertEqual(after, before)
        self._dml(DML[:6], names)

    def test_a_drop_and_a_registration_of_other_views_do_not_leave_a_block_without_tables(self) -> None:
        self._register("sum_int")
        self._register("flt_sum")
        victim = f"mv_flt_sum_{self.prefix}"
        other = self._manager()
        errors: List[BaseException] = []
        started: List[threading.Thread] = []
        drop_mgr = self._manager()
        real_sync = drop_mgr._mysql_sync_shared_triggers
        calls: List[int] = []

        def register_other() -> None:
            try:
                self._register("minmax", mgr=other)
            except BaseException as exc:  # reported below
                errors.append(exc)

        def sync_then_race(*args: Any, **kwargs: Any) -> None:
            real_sync(*args, **kwargs)
            if calls:
                return
            calls.append(1)
            # Right after the drop's rebuild (the victim's catalog row still exists), another session registers a view on the table.
            thread = threading.Thread(target=register_other, daemon=True)
            thread.start()
            started.append(thread)
            thread.join(1.0)  # it must wait for the drop, whatever it does meanwhile

        drop_mgr._mysql_sync_shared_triggers = sync_then_race  # type: ignore[method-assign]
        self.assertTrue(drop_mgr.drop_view(victim))
        started[0].join(60)
        self.assertFalse(started[0].is_alive())
        self.assertEqual(errors, [])
        self.assertNotIn(f"store_{victim}", " ".join(r[3] for r in self._table_triggers(self.t)))
        self.assertEqual({v: s for v, s in self._drift().items() if s != "ok"}, {})
        self._dml(DML[:5], ["sum_int", "minmax"])

    def test_a_failed_registration_leaves_no_block_and_the_other_views_maintained(self) -> None:
        self._register("sum_int")
        conn = self._conn()
        hook = self.helpers._Hook()
        self.helpers._HOOKS[id(conn)] = hook
        mgr = MaterializedViewManager(conn, dialect=Dialect.MYSQL, object_prefix=self.prefix)
        name = f"mv_flt_sum_{self.prefix}"

        class Injected(Exception):
            pass

        def fail() -> None:
            raise Injected("population failed")

        hook.before(lambda sql, _seen: " ".join(sql.upper().split()).startswith("INSERT INTO") and f"store_{name}".lower() in sql.lower(), fail)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with self.assertRaises(Exception):
                mgr.register_view(f"CREATE VIEW {name} AS {self.sql['flt_sum']};", ignore_limitations=True, accept_limitations=[*FLOAT_OPT_IN, "MYSQL_NO_TRUNCATE_TRIGGER"])
        self.assertEqual(hook.fired(), [True], "the population statement was not reached")
        self.assertNotIn(name, self.mgr.get_catalog())
        self.mgr.conn.commit()
        bodies = " ".join(r[3] for r in self._table_triggers(self.t))
        self.assertNotIn(f"store_{name}", bodies)
        self.assertEqual({v: s for v, s in self._drift().items() if s != "ok"}, {})
        self._dml(DML[:6], ["sum_int"])

    def test_parsed_trigger_memory_is_linear_in_the_views_on_a_table(self) -> None:
        """16 opted-in float views on one table, one UPDATE from a fresh session.

        Before the triggers were shared that session held ~0.8 GiB (MySQL 8.4)
        / ~13 MiB at its peak (MariaDB 11.8); shared, a few MiB per view."""
        views = 16
        for i in range(views):
            self._register(f"f{i}", select=f"SELECT g, SUM(x + {i}) AS s, COUNT(*) AS c FROM {self.t} GROUP BY g")
        trigs = self._table_triggers(self.t)
        self.assertLessEqual(len(trigs), 6)
        # Sharing adds only a wrapper per block: the text is what the views' own blocks need.
        catalog = self.mgr.get_catalog()
        self.mgr.conn.commit()
        blocks = sum(len(rt.body) for entry in catalog.values() for _, rt in mst.entry_triggers(self.prefix, entry))
        self.assertLess(sum(len(r[3]) for r in trigs), blocks * 1.1 + 200 * len(trigs))
        with self._conn(autocommit=True).cursor() as cur:
            cur.execute(f"UPDATE {self.t} SET x = x + 1, n = n + 1 WHERE id = 3")
            used_mib = self._session_memory_mib(cur)
        if used_mib is None:
            self.skipTest("the server does not account session memory")
        limit = 8.0 if self.mariadb else 150.0
        self.assertLess(used_mib, limit, f"session memory after one UPDATE: {used_mib:.1f} MiB")
        self._assert_equal_live([f"f{i}" for i in range(views)], "after the UPDATE")

    def _session_memory_mib(self, cur: Any) -> Optional[float]:
        if self.mariadb:
            cur.execute("SHOW SESSION STATUS LIKE 'Max_memory_used'")
            return int(cur.fetchone()[1]) / 2**20
        cur.execute(
            "SELECT COALESCE(SUM(m.HIGH_NUMBER_OF_BYTES_USED), 0) FROM performance_schema.memory_summary_by_thread_by_event_name m "
            "JOIN performance_schema.threads t USING (THREAD_ID) WHERE t.PROCESSLIST_ID = CONNECTION_ID()"
        )
        used = int(cur.fetchone()[0])
        return used / 2**20 if used else None


if __name__ == "__main__":
    unittest.main()

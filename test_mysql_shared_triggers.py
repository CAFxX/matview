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
import random
import sys
import threading
import time
import unittest
import unittest.mock
import uuid
import warnings
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from hypothesis import example, given, settings, strategies as st

from matview import mysql_shared_triggers as mst
from matview.manager import UnsafeReplacementError
from matview_sync import (
    Dialect,
    MaterializedViewManager,
    generate_materialized_view,
    parse_table_schema,
)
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
    plan = generate_materialized_view(
        parse_table_schema(SCHEMA),
        f"CREATE VIEW v AS {select_sql.format(t='t', u='u')};",
        engine_version=engine,
        ignore_limitations=True,
        accept_limitations=FLOAT_OPT_IN,
    )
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
                        self.assertTrue(
                            rt.body.startswith("BEGIN") and rt.body.endswith("END")
                        )
                        self.assertIn(rt.body, ddl)
                        # A shared trigger of one block is a valid trigger of the same table and event that runs the block.
                        outer = mst.parse_row_trigger(
                            mst.SharedTrigger(
                                "x", rt.timing, rt.event, rt.table, (rt.body,)
                            ).ddl()
                        )
                        self.assertEqual(outer[:3], rt[:3])
                        self.assertEqual(outer.body, f"BEGIN\n{rt.body};\nEND")

    def test_keywords_in_strings_comments_and_quoted_names_do_not_confuse_the_parse(
        self,
    ) -> None:
        ddl = (
            "CREATE TRIGGER `begin on for each row` AFTER UPDATE ON `d`.`for` -- BEGIN END;\n"
            "FOR EACH ROW\n"
            "BEGIN\n"
            "    SET @a = 'END; BEGIN -- x';  /* END; */\n"
            '    IF NEW.`end` IS NULL THEN SET @b = "FOR EACH ROW BEGIN"; END IF;\n'
            "END;"
        )
        rt = mst.parse_row_trigger(ddl)
        self.assertEqual(
            (rt.timing, rt.event, rt.table), ("AFTER", "UPDATE", "`d`.`for`")
        )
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
    def _rt(
        table: str = "`t`", timing: str = "AFTER", event: str = "INSERT"
    ) -> mst.RowTrigger:
        return mst.RowTrigger(timing, event, table, "BEGIN\nEND")

    def test_name_depends_on_prefix_table_timing_and_event_only(self) -> None:
        base = mst.shared_trigger_name("__matview_catalog", self._rt())
        self.assertEqual(
            base,
            mst.shared_trigger_name(
                "__matview_catalog",
                mst.RowTrigger("AFTER", "INSERT", "t", "BEGIN\nSET @a=1;\nEND"),
            ),
        )
        others = {
            mst.shared_trigger_name("app_catalog", self._rt()),
            mst.shared_trigger_name("__matview_catalog", self._rt("`u`")),
            mst.shared_trigger_name("__matview_catalog", self._rt(timing="BEFORE")),
            mst.shared_trigger_name("__matview_catalog", self._rt(event="UPDATE")),
            mst.shared_trigger_name("__matview_catalog", self._rt(event="DELETE")),
        }
        self.assertEqual(len(others | {base}), 6)

    def test_names_stay_distinct_and_bounded_for_awkward_tables(self) -> None:
        tables = [
            "`T`",
            "`t`",
            "`Tt`",
            "`tt`",
            "`a b`",
            "`a_b`",
            "`" + "x" * 60 + "1`",
            "`" + "x" * 60 + "2`",
            "`é`",
            "`d`.`t`",
        ]
        names = [
            mst.shared_trigger_name("__matview_catalog", self._rt(t)) for t in tables
        ]
        self.assertEqual(len(set(names)), len(tables), names)
        self.assertEqual(
            len({n.lower() for n in names}),
            len(tables),
            "names must differ beyond case",
        )
        self.assertTrue(all(len(n) <= 64 for n in names), names)

    @settings(max_examples=200, deadline=None)
    @given(
        st.lists(
            st.text(alphabet="aAm_tx.\u00e9", max_size=12),
            min_size=2,
            max_size=4,
            unique=True,
        ),
        st.sampled_from(["`t`", "`T`", "`d`.`t`", "`" + "y" * 61 + "`"]),
    )
    @example(
        ["", "__matview_"], "`t`"
    )  # the empty prefix's catalog and the default one
    def test_each_catalog_owns_its_trigger_names(
        self, prefixes: List[str], table: str
    ) -> None:
        """Distinct catalogs (the empty prefix's ``matview_catalog`` included) never share a
        trigger name, beyond case, and a guard name is never a shared name."""
        catalogs = {f"{p}catalog" if p else "matview_catalog" for p in prefixes}
        names = [
            mst.shared_trigger_name(c, self._rt(table, timing, event))
            for c in catalogs
            for timing in ("BEFORE", "AFTER")
            for event in ("INSERT", "UPDATE", "DELETE")
        ]
        guards = [mst.guard_trigger_name(n) for n in names]
        self.assertEqual(
            len({n.lower() for n in names + guards}), 2 * 6 * len(catalogs), names
        )
        self.assertTrue(all(len(n) <= 64 for n in names + guards), names)
        with self.assertRaises(ValueError):
            mst.trigger_namespace("not_a_catalog_table")
        # A prefix ending like a namespace, with a table name that completes the other's.
        self.assertNotEqual(
            mst.shared_trigger_name("x_catalog", self._rt("`y_trgs_z`")).lower(),
            mst.shared_trigger_name("x_trgs_y_catalog", self._rt("`z`")).lower(),
        )

    @settings(max_examples=100, deadline=None)
    @given(
        st.text(alphabet="aAmM_x", min_size=1, max_size=8),
        st.text(alphabet="aAmM_x", min_size=1, max_size=8),
        st.sampled_from([0, 1, 2]),
    )
    @example("mx_", "MX_", 0)
    @example("mx_", "MX_", 1)
    @example("mx_", "Mx_", 2)
    def test_spellings_of_one_stored_catalog_share_one_namespace(
        self, a: str, b: str, lctn: int
    ) -> None:
        """With lower_case_table_names 1 or 2 the server compares table names without case: two
        spellings of a catalog name one catalog and must name one set of triggers; with 0 they
        are two catalogs and must not."""
        ka, kb = (mst.stored_catalog_name(f"{p}catalog", lctn) for p in (a, b))
        same_catalog = a == b or (lctn != 0 and a.lower() == b.lower())
        self.assertEqual(
            mst.trigger_namespace(ka) == mst.trigger_namespace(kb),
            same_catalog,
            (ka, kb),
        )


_block = st.text(alphabet="abcdef; \n", min_size=0, max_size=12).map(
    lambda s: f"BEGIN\n{s}\nEND"
)


def _entry(blocks: Sequence[Tuple[str, str, str, str]]) -> Dict[str, Any]:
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
                st.tuples(
                    st.sampled_from(["t", "u"]),
                    st.sampled_from(["BEFORE", "AFTER"]),
                    st.sampled_from(["INSERT", "UPDATE", "DELETE"]),
                    _block,
                ),
                min_size=1,
                max_size=4,
                unique_by=lambda b: b[:3],
            ),
            min_size=1,
            max_size=5,
        ),
        st.randoms(use_true_random=False),
    )
    def test_every_block_runs_once_in_view_name_order_whatever_the_catalog_order(
        self, views: Dict[str, Any], rnd: Any
    ) -> None:
        catalog = {name: _entry(blocks) for name, blocks in views.items()}
        shuffled = dict(rnd.sample(sorted(catalog.items()), len(catalog)))
        want = mst.desired_triggers("p_catalog", catalog)
        self.assertEqual(want, mst.desired_triggers("p_catalog", shuffled))
        for name, trig in want.items():
            expected = tuple(
                blk[3]
                for view in sorted(views)
                for blk in views[view]
                if mst.shared_trigger_name(
                    "p_catalog", mst.RowTrigger(blk[1], blk[2], f"`{blk[0]}`", "")
                )
                == name
            )
            self.assertEqual(trig.bodies, expected)
        for view in catalog:
            without = mst.desired_triggers(
                "p_catalog", {k: v for k, v in catalog.items() if k != view}
            )
            total_with = sum(len(t.bodies) for t in want.values())
            total_without = sum(len(t.bodies) for t in without.values())
            self.assertEqual(total_with - total_without, len(views[view]))

    def test_block_drift_sees_a_lost_block_a_lost_trigger_and_other_session_attributes(
        self,
    ) -> None:
        a = _entry([("t", "AFTER", "INSERT", "BEGIN\nSET @a = 1;\nEND")])
        b = _entry(
            [
                ("t", "AFTER", "INSERT", "BEGIN\nSET @b = 2;\nEND"),
                ("u", "AFTER", "DELETE", "BEGIN\nSET @b = 3;\nEND"),
            ]
        )
        catalog = {"a": a, "b": b}
        pinned = mst.SessionAttributes("M", "utf8mb4", "c", "d")
        live = {
            t.name.lower(): mst.InstalledTrigger(t.body, pinned, ("root", "%"))
            for t in mst.desired_triggers("p_catalog", catalog).values()
        }
        self.assertEqual(mst.block_drift("p_catalog", catalog, live, pinned), {})
        on_t = next(n for n, t in live.items() if "@a" in str(t.body))
        on_u = next(n for n in live if n != on_t)
        lost = {
            **live,
            on_t: live[on_t]._replace(
                body=str(live[on_t].body).replace("SET @b = 2;", "SET @c = 3;")
            ),
        }
        self.assertEqual(
            mst.block_drift("p_catalog", catalog, lost, pinned),
            {"b": "triggers_missing"},
        )
        self.assertEqual(
            mst.block_drift("p_catalog", catalog, {on_t: live[on_t]}, pinned),
            {"b": "triggers_missing"},
        )
        self.assertEqual(
            mst.block_drift("p_catalog", catalog, {}, pinned),
            {"a": "triggers_missing", "b": "triggers_missing"},
        )
        self.assertEqual(
            mst.block_drift(
                "p_catalog",
                catalog,
                {**live, on_t: live[on_t]._replace(body=None)},
                pinned,
            ),
            {"a": "triggers_missing", "b": "triggers_missing"},
        )
        # Every attribute counts; the definer is not a pinned attribute.
        for field in mst.SessionAttributes._fields:
            other = {
                **live,
                on_u: live[on_u]._replace(attributes=pinned._replace(**{field: "x"})),
            }
            self.assertEqual(
                mst.block_drift("p_catalog", catalog, other, pinned),
                {"b": "triggers_modified"},
                field,
            )
        self.assertEqual(
            mst.block_drift(
                "p_catalog",
                catalog,
                {**live, on_u: live[on_u]._replace(definer=("u", "h"))},
                pinned,
            ),
            {},
        )
        # A lost block outranks other attributes, wherever the triggers come in the entry.
        both = {
            **lost,
            on_u: live[on_u]._replace(attributes=pinned._replace(sql_mode="x")),
        }
        self.assertEqual(
            mst.block_drift("p_catalog", catalog, both, pinned),
            {"b": "triggers_missing"},
        )


class _ServerError(Exception):
    """A server error, ``args[0]`` the MySQL error number (as PyMySQL raises it)."""


class _Crash(Exception):
    """The client connection is lost: no further statement runs."""


class _FakeTriggerServer:
    """The trigger catalogue of one MySQL/MariaDB database, enough for `sync_shared_triggers`.

    Each statement is atomic and committed. ``check`` is called after every
    DDL statement (a write may run between any two), ``crash_at`` loses the
    connection before the n-th DDL statement. A trigger keeps the session
    attributes and account it was created under; ``skips`` information_schema
    reads skip the table (warning 1684, as MariaDB under concurrent DDL).
    """

    def __init__(
        self, tables: Sequence[str], check: Any, crash_at: Optional[int] = None
    ) -> None:
        self.tables = {t.lower() for t in tables}
        # lower name -> (name, table, timing, event, body, attributes, definer)
        self.triggers: Dict[str, Tuple[Any, ...]] = {}
        self.order: List[str] = []  # lower names, in creation (ACTION_ORDER) order
        self.check, self.crash_at, self.ddl_count = check, crash_at, 0
        self.rows: List[Tuple[Any, ...]] = []
        self.session = {
            "sql_mode": "S",
            "character_set_client": "utf8mb4",
            "collation_connection": "c_conn",
            "character_set_results": "utf8mb4",
        }
        self.account = "root@%"
        self.skips = 0
        self.warnings: List[Tuple[Any, ...]] = []

    def _attributes(self) -> Tuple[str, str, str, str]:
        s = self.session
        return (
            s["sql_mode"],
            s["character_set_client"],
            s["collation_connection"],
            "c_db",
        )

    # DB-API cursor -------------------------------------------------------------
    def execute(self, sql: str, args: Sequence[Any] = ()) -> None:
        words = sql.split()
        head = " ".join(words[:2]).upper()
        self.rows, warnings, self.warnings = [], self.warnings, []
        if head == "SHOW WARNINGS":
            self.rows = warnings
            return
        if head == "SET NAMES":
            self.session.update(
                character_set_client="utf8mb4",
                collation_connection="utf8mb4_default",
                character_set_results="utf8mb4",
            )
            return
        if head == "SET SESSION" and "@@collation_database" in sql:
            self.session["collation_connection"] = "c_db"
            return
        if head == "SET SESSION":
            assigned = [
                w.split("=")[0].strip(",")
                for w in " ".join(words[2:]).replace(" = ", "=").split()
                if "=" in w
            ]
            for var, value in zip(assigned, args):
                self.session[var] = value
            return
        if sql.startswith("SELECT @@SESSION.character_set_client"):
            self.rows = [(self.session["character_set_client"],)]
            return
        if sql.startswith("SELECT @@SESSION.sql_mode"):
            s = self.session
            last = "c_db" if "collation_database" in sql else s["character_set_results"]
            self.rows = [
                (
                    s["sql_mode"],
                    s["character_set_client"],
                    s["collation_connection"],
                    last,
                )
            ]
            return
        if head == "SELECT CURRENT_USER()":
            self.rows = [(self.account,)]
            return
        if head in ("SELECT TRIGGER_NAME,", "SELECT TRIGGER_NAME"):
            if self.skips:
                self.skips -= 1
                self.warnings = [
                    (
                        "Warning",
                        1684,
                        "Table 'db'.'t' was skipped since its definition is being modified by concurrent DDL statement",
                    )
                ]
                return
            if "EVENT_OBJECT_TABLE" in sql:
                table = str(args[-1]).lower()
                live = [
                    self.triggers[n] for n in self.order if self.triggers[n][1] == table
                ]
                live.sort(
                    key=lambda t: (t[2], t[3])
                )  # stable: ACTION_ORDER within (timing, event)
                self.rows = [(t[0], t[2], t[3]) for t in live]
            else:
                self.rows = [(self.triggers[n][0],) for n in self.order]
            return
        if head == "SHOW CREATE":
            name = words[3].strip("`;").lower()
            if name not in self.triggers:
                raise _ServerError(1360, "Trigger does not exist")
            t = self.triggers[name]
            user, host = t[6].rsplit("@", 1)
            ddl = f"CREATE DEFINER=`{user}`@`{host}` TRIGGER `{t[0]}` {t[2]} {t[3]} ON `{t[1]}` FOR EACH ROW {t[4]}"
            self.rows = [(t[0], t[5][0], ddl, *t[5][1:], None)]
            return
        self.ddl_count += 1
        if self.crash_at is not None and self.ddl_count == self.crash_at:
            raise _Crash(sql)
        if head == "DROP TRIGGER":
            name = words[-1].strip("`;").lower()
            if name in self.triggers:
                del self.triggers[name]
                self.order.remove(name)
        else:
            self._create(sql, words)
        self.check(self)

    def _create(self, sql: str, words: List[str]) -> None:
        replace = words[1].upper() == "OR"
        name = words[4 if replace else 2].strip("`")
        upper = [w.upper() for w in words]
        precedes = words[upper.index("PRECEDES") + 1] if "PRECEDES" in upper else None
        rt = mst.parse_row_trigger(
            sql.replace(f"PRECEDES {precedes}", "", 1) if precedes else sql
        )
        table = rt.table.strip("`").lower()
        if table not in self.tables:
            raise _ServerError(1146, f"Table '{table}' doesn't exist")
        if "no_such_column" in rt.body:
            raise _ServerError(1054, "Unknown column 'no_such_column' in 'NEW'")
        if name.lower() in self.triggers and not replace:
            raise _ServerError(1359, "Trigger already exists")
        if precedes is not None and precedes.strip("`").lower() not in self.triggers:
            raise _ServerError(
                3011,
                f"Referenced trigger '{precedes}' for the given action time and event type does not exist.",
            )
        if name.lower() in self.triggers:
            self.order.remove(name.lower())
        position = (
            len(self.order)
            if precedes is None
            else self.order.index(precedes.strip("`").lower())
        )
        self.triggers[name.lower()] = (
            name,
            table,
            rt.timing,
            rt.event,
            rt.body,
            self._attributes(),
            self.account,
        )
        self.order.insert(position, name.lower())

    def fetchall(self) -> List[Tuple[Any, ...]]:
        return self.rows

    def fetchone(self) -> Optional[Tuple[Any, ...]]:
        return self.rows[0] if self.rows else None

    # what a write of ``event`` on ``table`` runs ---------------------------------------
    def fired(self, table: str, event: str) -> List[Tuple[str, str]]:
        """``(name, body)`` of the triggers a write runs, in firing order, up to a failing guard."""
        out: List[Tuple[str, str]] = []
        for timing in ("BEFORE", "AFTER"):
            for n in self.order:
                t = self.triggers[n]
                if t[1] == table and t[2] == timing and t[3] == event:
                    out.append((t[0], t[4]))
                    if "SIGNAL SQLSTATE '45000'" in t[4]:
                        return out
        return out


def _installed_body(cur: Any, name: str) -> Optional[str]:
    found = mst.read_trigger(cur, name)
    assert found is not None, name
    return found.body


def _execute(cur: Any, stmt: Any, params: Sequence[Any]) -> None:
    text, args = stmt.render(Dialect.MYSQL, params)
    cur.execute(text, args)


class GuardedSwapTests(unittest.TestCase):
    """The swap of a shared trigger never lets a write run without a block it must run.

    Model (`_FakeTriggerServer`): DDL statements are atomic and a write may run
    between any two (on MySQL the metadata lock admits writes only there; the
    native tests check that). Invariant after every statement: a write either
    fails on a guard, or runs every block that both the old and the new
    catalog have (a view being added or removed may run or not: it is not yet,
    or no longer, populated from the triggers). A crash before any statement
    keeps the invariant, and a later rebuild (repair) reaches the new catalog
    with no guard left. MariaDB replaces atomically, MySQL guards.
    """

    TABLES = ("t", "u")

    @staticmethod
    def _catalog(
        views: Dict[str, Sequence[Tuple[str, str, str, str]]],
    ) -> Dict[str, Any]:
        return {name: _entry(blocks) for name, blocks in views.items()}

    def _install(
        self, server: _FakeTriggerServer, catalog: Dict[str, Any], mariadb: bool
    ) -> None:
        names = list(mst.desired_triggers("p_catalog", catalog))
        mst.sync_shared_triggers(
            server,
            _execute,
            catalog_table="p_catalog",
            catalog=catalog,
            names=names,
            mariadb=mariadb,
        )

    def _live(self, server: _FakeTriggerServer) -> Dict[str, str]:
        return {t[0]: t[4] for t in server.triggers.values()}

    def _wanted(self, catalog: Dict[str, Any]) -> Dict[str, str]:
        return {
            n: mst.parse_row_trigger(t.ddl()).body
            for n, t in mst.desired_triggers("p_catalog", catalog).items()
        }

    def _invariant(self, old: Dict[str, Any], new: Dict[str, Any]) -> Any:
        common = {
            (table, timing, event, body)
            for blocks in old.values()
            for (table, timing, event, body) in blocks
            if any((table, timing, event, body) in nb for nb in new.values())
        }

        def check(server: _FakeTriggerServer) -> None:
            for table in self.TABLES:
                for event in ("INSERT", "UPDATE", "DELETE"):
                    fired = server.fired(table, event)
                    if fired and "SIGNAL SQLSTATE '45000'" in fired[-1][1]:
                        continue  # the write fails
                    ran = "\n".join(body for _, body in fired)
                    for t, timing, e, body in common:
                        if t == table and e == event:
                            self.assertIn(
                                body,
                                ran,
                                f"a {event} on {table} runs unmaintained: {fired}",
                            )

        return check

    @settings(max_examples=150, deadline=None, report_multiple_bugs=False)
    @given(
        st.dictionaries(
            st.sampled_from(["a", "b", "c", "d"]),
            st.lists(
                st.tuples(
                    st.sampled_from(["t", "u"]),
                    st.sampled_from(["BEFORE", "AFTER"]),
                    st.sampled_from(["INSERT", "UPDATE", "DELETE"]),
                    _block,
                ),
                min_size=1,
                max_size=3,
                unique_by=lambda b: b[:3],
            ),
            max_size=4,
        ),
        st.sampled_from(["a", "b", "c", "d"]),
        st.booleans(),
        st.integers(min_value=1, max_value=30),
        st.booleans(),
        st.booleans(),
    )
    def test_no_write_runs_unmaintained_whatever_statement_the_client_dies_at(
        self,
        views: Dict[str, Any],
        changed: str,
        add: bool,
        crash_at: int,
        crash: bool,
        mariadb: bool,
    ) -> None:
        # The views get distinct bodies, as generated ones are (each names its own tables).
        views = {
            v: [
                (t, ti, e, b.replace("BEGIN", f"BEGIN -- {v}", 1))
                for (t, ti, e, b) in blocks
            ]
            for v, blocks in views.items()
        }
        before = dict(views)
        after = dict(views)
        if add:
            after[changed] = [
                ("t", "AFTER", "INSERT", f"BEGIN -- {changed}\nSET @new = 1;\nEND"),
                ("u", "BEFORE", "DELETE", f"BEGIN -- {changed}\nEND"),
            ]
        else:
            after.pop(changed, None)
        old, new = self._catalog(before), self._catalog(after)
        names = set(mst.desired_triggers("p_catalog", old)) | set(
            mst.desired_triggers("p_catalog", new)
        )
        server = _FakeTriggerServer(self.TABLES, check=lambda _s: None)
        self._install(server, old, mariadb)
        self.assertEqual(self._live(server), self._wanted(old))
        server.check, server.crash_at, server.ddl_count = (
            self._invariant(before, after),
            (crash_at if crash else None),
            0,
        )
        try:
            mst.sync_shared_triggers(
                server,
                _execute,
                catalog_table="p_catalog",
                catalog=new,
                names=names,
                mariadb=mariadb,
            )
        except _Crash:
            server.crash_at = None
            # The repair: a rebuild of every shared trigger left guarded, from the catalog.
            guarded = [
                n for n in names if mst.guard_trigger_name(n).lower() in server.triggers
            ]
            mst.sync_shared_triggers(
                server,
                _execute,
                catalog_table="p_catalog",
                catalog=new,
                names=guarded,
                mariadb=mariadb,
            )
            # A crash before the rebuild ended may leave triggers of the old catalog: the next
            # rebuild of them (a registration or drop on the table) converges.
            mst.sync_shared_triggers(
                server,
                _execute,
                catalog_table="p_catalog",
                catalog=new,
                names=names,
                mariadb=mariadb,
            )
        self.assertEqual(
            self._live(server), self._wanted(new), "a guard or a stale trigger was left"
        )

    def test_a_rejected_definition_restores_the_old_trigger_and_removes_the_guard(
        self,
    ) -> None:
        for mariadb in (False, True):
            views = {"a": [("t", "AFTER", "INSERT", "BEGIN -- a\nSET @a = 1;\nEND")]}
            old = self._catalog(views)
            bad = self._catalog(
                {
                    "a": [
                        (
                            "t",
                            "AFTER",
                            "INSERT",
                            "BEGIN -- a\nSET @a = NEW.no_such_column;\nEND",
                        )
                    ]
                }
            )
            server = _FakeTriggerServer(self.TABLES, check=lambda _s: None)
            self._install(server, old, mariadb)
            server.check = self._invariant(views, views)
            with self.assertRaises(_ServerError):
                mst.sync_shared_triggers(
                    server,
                    _execute,
                    catalog_table="p_catalog",
                    catalog=bad,
                    names=list(self._wanted(old)),
                    mariadb=mariadb,
                )
            self.assertEqual(self._live(server), self._wanted(old))

    def test_a_stale_guard_goes_with_the_last_view_of_its_trigger(self) -> None:
        """A swap killed after its guard exists, then every view of the trigger dropped: the
        rebuild removes the guard too (it would fail every write to the table)."""
        a = [("t", "AFTER", "INSERT", "BEGIN -- a\nEND")]
        old, new = (
            self._catalog({"a": a}),
            self._catalog({"a": a, "b": [("t", "AFTER", "INSERT", "BEGIN -- b\nEND")]}),
        )
        server = _FakeTriggerServer(self.TABLES, check=lambda _s: None)
        self._install(server, old, False)
        server.crash_at, server.ddl_count = 2, 0  # after the guard, before the drop
        with self.assertRaises(_Crash):
            mst.sync_shared_triggers(
                server,
                _execute,
                catalog_table="p_catalog",
                catalog=new,
                names=list(self._wanted(new)),
                mariadb=False,
            )
        self.assertEqual(len(server.triggers), 2, "the guard is not there")
        server.crash_at = None
        mst.sync_shared_triggers(
            server,
            _execute,
            catalog_table="p_catalog",
            catalog={},
            names=list(self._wanted(new)),
            mariadb=False,
        )
        self.assertEqual(self._live(server), {})

    def test_a_trigger_of_a_table_that_no_longer_exists_is_removed_not_installed(
        self,
    ) -> None:
        """A source table renamed out of band: its trigger moved with it and runs blocks of views that
        no longer read it; a rebuild removes it (the drift check reports the views)."""
        for mariadb in (False, True):
            catalog = self._catalog(
                {
                    "a": [("t", "AFTER", "INSERT", "BEGIN -- a\nEND")],
                    "b": [("t", "AFTER", "INSERT", "BEGIN -- b\nEND")],
                }
            )
            server = _FakeTriggerServer(self.TABLES, check=lambda _s: None)
            self._install(server, catalog, mariadb)
            (name,) = self._wanted(catalog)
            server.tables.discard("t")
            server.tables.add("t2")
            server.triggers = {
                k: (v[0], "t2", *v[2:]) for k, v in server.triggers.items()
            }
            remaining = {"b": catalog["b"]}
            mst.sync_shared_triggers(
                server,
                _execute,
                catalog_table="p_catalog",
                catalog=remaining,
                names=[name],
                mariadb=mariadb,
            )
            self.assertEqual(self._live(server), {})
        # The same after a swap killed with its guard in place, then the rename: the guard goes too.
        a = [("t", "AFTER", "INSERT", "BEGIN -- a\nEND")]
        catalog = self._catalog({"a": a})
        grown = self._catalog(
            {"a": a, "b": [("t", "AFTER", "INSERT", "BEGIN -- b\nEND")]}
        )
        server = _FakeTriggerServer(self.TABLES, check=lambda _s: None)
        self._install(server, catalog, False)
        server.crash_at, server.ddl_count = 3, 0  # after the guard and the drop
        with self.assertRaises(_Crash):
            mst.sync_shared_triggers(
                server,
                _execute,
                catalog_table="p_catalog",
                catalog=grown,
                names=list(self._wanted(grown)),
                mariadb=False,
            )
        server.crash_at = None
        server.tables = {"t2", "u"}
        server.triggers = {k: (v[0], "t2", *v[2:]) for k, v in server.triggers.items()}
        mst.sync_shared_triggers(
            server,
            _execute,
            catalog_table="p_catalog",
            catalog=grown,
            names=list(self._wanted(grown)),
            mariadb=False,
        )
        self.assertEqual(self._live(server), {})


class SessionAttributeTests(unittest.TestCase):
    """What a rebuild installs does not depend on the session that runs it (`_FakeTriggerServer`)."""

    BLOCKS = {
        "a": [
            ("t", "AFTER", "INSERT", "BEGIN -- a\nSET @a = 'a\\\\b';\nEND"),
            ("t", "BEFORE", "UPDATE", "BEGIN -- a\nEND"),
        ],
        "b": [("t", "AFTER", "INSERT", "BEGIN -- b\nEND")],
    }

    def _sync(
        self, server: _FakeTriggerServer, views: Sequence[str], mariadb: bool
    ) -> None:
        catalog = {v: _entry(self.BLOCKS[v]) for v in views}
        names = set(
            mst.desired_triggers(
                "p_catalog", {v: _entry(b) for v, b in self.BLOCKS.items()}
            )
        )
        mst.sync_shared_triggers(
            server,
            _execute,
            catalog_table="p_catalog",
            catalog=catalog,
            names=names,
            mariadb=mariadb,
        )

    def test_every_install_has_the_pinned_attributes_and_the_session_gets_its_own_back(
        self,
    ) -> None:
        for mariadb in (False, True):
            server = _FakeTriggerServer(("t",), check=lambda _s: None)
            self._sync(server, ["a"], mariadb)
            pinned = (mst.PINNED_SQL_MODE[mariadb], "utf8mb4", "c_db", "c_db")
            for session in (
                {"sql_mode": "NO_BACKSLASH_ESCAPES"},
                {"collation_connection": "utf8mb4_bin"},
                {"character_set_results": None},
                {
                    "sql_mode": "ANSI",
                    "collation_connection": "utf8mb4_bin",
                    "character_set_results": "latin1",
                },
            ):
                with self.subTest(mariadb=mariadb, session=session):
                    server.session.update(session)
                    own = dict(server.session)
                    self._sync(server, ["a", "b"], mariadb)
                    self.assertEqual({t[5] for t in server.triggers.values()}, {pinned})
                    self.assertEqual(server.session, own)
                    self._sync(server, ["a"], mariadb)
                    self.assertEqual({t[5] for t in server.triggers.values()}, {pinned})

    def test_the_session_gets_its_own_attributes_back_when_the_rebuild_fails(
        self,
    ) -> None:
        server = _FakeTriggerServer(("t",), check=lambda _s: None)
        self._sync(server, ["a"], False)
        server.session["sql_mode"] = "NO_BACKSLASH_ESCAPES"
        own = dict(server.session)
        bad = {
            "a": _entry(
                [("t", "AFTER", "INSERT", "BEGIN\nSET @a = NEW.no_such_column;\nEND")]
            )
        }
        with self.assertRaises(_ServerError):
            mst.sync_shared_triggers(
                server,
                _execute,
                catalog_table="p_catalog",
                catalog=bad,
                names=list(mst.desired_triggers("p_catalog", bad)),
                mariadb=False,
            )
        self.assertEqual(server.session, own)

    def test_a_trigger_read_back_with_other_attributes_fails_the_install(self) -> None:
        """The postcondition: a trigger the server stored otherwise than the session it was created
        in (here with another sql_mode) fails the rebuild loudly; on MySQL the guard stays, failing writes."""
        for mariadb in (False, True):
            server = _FakeTriggerServer(("t",), check=lambda _s: None)
            self._sync(server, ["a"], mariadb)
            real = server._attributes
            server._attributes = lambda real=real: (real()[0] + ",X", *real()[1:])  # type: ignore[method-assign]
            with self.assertRaisesRegex(RuntimeError, "was installed as"):
                self._sync(server, ["a", "b"], mariadb)
            guards = [t[0] for t in server.triggers.values() if t[0].endswith("_g")]
            self.assertEqual(len(guards), 0 if mariadb else 1, guards)

    def test_a_rebuild_by_another_account_changes_nothing(self) -> None:
        for mariadb in (False, True):
            server = _FakeTriggerServer(("t",), check=lambda _s: None)
            self._sync(server, ["a"], mariadb)
            before = dict(server.triggers)
            server.account, server.ddl_count = "app@10.0.0.%", 0
            names = list(
                mst.desired_triggers("p_catalog", {"a": _entry(self.BLOCKS["a"])})
            )
            with self.assertRaisesRegex(
                RuntimeError,
                r"created by root@%.*as app@10\.0\.0\.%.*Nothing was changed",
            ):
                mst.require_definer(server, names)
            with self.assertRaisesRegex(RuntimeError, "Nothing was changed"):
                self._sync(server, ["a", "b"], mariadb)
            self.assertEqual((server.triggers, server.ddl_count), (before, 0))
            # A drop of the last view of a trigger changes no definer: it is not refused.
            self._sync(server, [], mariadb)
            self.assertEqual(server.triggers, {})

    def test_the_guard_names_no_other_trigger_and_a_vanished_precedes_target_is_read_again(
        self,
    ) -> None:
        """Another catalog's guard (or any trigger) dropped between the read of the table's
        triggers and the CREATE must not fail the swap (3011)."""
        for mariadb in (False, True):
            server = _FakeTriggerServer(("t",), check=lambda _s: None)
            self._sync(server, ["a"], mariadb)
            for name, timing in (("other_g", "BEFORE"), ("other_ai", "AFTER")):
                server._create(
                    f"CREATE TRIGGER {name} {timing} INSERT ON `t` FOR EACH ROW\nBEGIN\nEND",
                    ["CREATE", "TRIGGER", name],
                )
            real = server.execute
            dropped: List[str] = []

            def drop_others_first(
                sql: str, args: Sequence[Any] = (), real: Any = real
            ) -> None:
                if (
                    sql.upper().startswith(
                        ("CREATE TRIGGER", "CREATE OR REPLACE TRIGGER")
                    )
                    and not dropped
                ):
                    for other in ("other_g", "other_ai"):
                        server.triggers.pop(other)
                        server.order.remove(other)
                        dropped.append(other)
                real(sql, args)

            server.execute = drop_others_first  # type: ignore[method-assign]
            try:
                self._sync(server, ["a", "b"], mariadb)
            except _ServerError as exc:
                self.fail(f"a trigger another session dropped failed the swap: {exc!r}")
            self.assertEqual(dropped, ["other_g", "other_ai"])
            want = {
                n: t.body
                for n, t in mst.desired_triggers(
                    "p_catalog", {v: _entry(self.BLOCKS[v]) for v in "ab"}
                ).items()
            }
            self.assertEqual({t[0]: t[4] for t in server.triggers.values()}, want)
        guard = mst._guard_ddl(
            "x_g", mst.SharedTrigger("x", "AFTER", "INSERT", "`t`", ("BEGIN\nEND",))
        )
        self.assertNotIn("PRECEDES", guard.upper())

    def test_a_skipped_information_schema_read_is_repeated_and_persistent_skipping_changes_nothing(
        self,
    ) -> None:
        for mariadb in (False, True):
            server = _FakeTriggerServer(("t",), check=lambda _s: None)
            self._sync(server, ["a"], mariadb)
            with unittest.mock.patch.object(mst.time, "sleep") as slept:
                server.skips = 3
                self._sync(server, ["a", "b"], mariadb)
                self.assertGreaterEqual(slept.call_count, 3)
                self.assertEqual(server.skips, 0)
                before, server.ddl_count = dict(server.triggers), 0
                server.skips = 10**6
                with self.assertRaisesRegex(
                    RuntimeError, "skipped a table under concurrent DDL"
                ):
                    self._sync(server, ["a"], mariadb)
            self.assertEqual((server.triggers, server.ddl_count), (before, 0))

    def test_accounts_and_definers_are_read_exactly(self) -> None:
        cases = {
            "root@%": ("root", "%"),
            "a@b@localhost": ("a@b", "localhost"),
            "`root`@`%`": ("root", "%"),
            "`we``ird`@`h`": ("we`ird", "h"),
            "'app'@'10.0.0.%'": ("app", "10.0.0.%"),
            "`u`@localhost": ("u", "localhost"),
        }
        for text, want in cases.items():
            self.assertEqual(mst._split_account(text), want, text)
        for bad in ("root", "`root`", "`root`@", "`root`x`h`"):
            with self.assertRaises(ValueError, msg=bad):
                mst._split_account(bad)
        self.assertEqual(
            mst._definer(
                "CREATE DEFINER=`a``b`@`%` TRIGGER `x` AFTER INSERT ON `t` FOR EACH ROW BEGIN END"
            ),
            ("a`b", "%"),
        )
        with self.assertRaises(ValueError):
            mst._definer(
                "CREATE TRIGGER `x` AFTER INSERT ON `t` FOR EACH ROW BEGIN END"
            )


@unittest.skipUnless(
    os.environ.get("MYSQL_DSN"), "MYSQL_DSN is not set; native MySQL/MariaDB test only"
)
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
        self.lives: Set[str] = set()
        self.sql = {name: sel.format(t=self.t, u=self.u) for name, sel in VIEWS.items()}
        with self.monitor.cursor() as cur:
            cur.execute(
                f"CREATE TABLE {self.t} (id INT PRIMARY KEY, g INT NOT NULL, x DOUBLE, n INT NOT NULL, KEY (g)) ENGINE=InnoDB"
            )
            cur.execute(
                f"CREATE TABLE {self.u} (id INT PRIMARY KEY, g INT NOT NULL, y INT NOT NULL, KEY (g)) ENGINE=InnoDB"
            )
            cur.execute(
                f"INSERT INTO {self.t} VALUES (1,1,0.5,1),(2,1,1.5,2),(3,2,2.5,3),(4,2,NULL,4),(5,3,3.5,5)"
            )
            cur.execute(f"INSERT INTO {self.u} VALUES (1,1,10),(2,2,20),(3,3,30)")
        self.mgr = self._manager()

    def tearDown(self) -> None:
        for conn in self.conns:
            self.helpers._HOOKS.pop(id(conn), None)
        cleanup = self.helpers._mysql_connect(self.dsn, autocommit=True)
        try:
            mgr = MaterializedViewManager(
                cleanup, dialect=Dialect.MYSQL, object_prefix=self.prefix
            )
            for name in list(mgr.get_catalog()):
                mgr.drop_view(name)
            with cleanup.cursor() as cur:
                for live in sorted(
                    self.lives | {f"live_{n}_{self.prefix}" for n in VIEWS}
                ):
                    cur.execute(f"DROP VIEW IF EXISTS {live}")
                cur.execute(
                    f"DROP TABLE IF EXISTS {self.t}, {self.u}, {self.prefix}catalog"
                )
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
        return MaterializedViewManager(
            self._conn(), dialect=Dialect.MYSQL, object_prefix=prefix or self.prefix
        )

    def _register(
        self,
        name: str,
        mgr: Optional[MaterializedViewManager] = None,
        select: Optional[str] = None,
    ) -> str:
        """Register view ``name`` (with a plain live twin) and return its materialized name."""
        mv = f"mv_{name}_{self.prefix}"
        live = f"live_{name}_{self.prefix}"
        self.lives.add(live)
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
            mv, live = (
                self._rows(f"SELECT * FROM mv_{name}_{self.prefix}"),
                self._rows(f"SELECT * FROM live_{name}_{self.prefix}"),
            )
            self.assertEqual(
                mv,
                live,
                f"{name} != live view {when}:\n MV   {sorted(mv.items(), key=repr)}\n live {sorted(live.items(), key=repr)}",
            )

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
    def test_ten_views_on_one_table_share_six_triggers_and_match_the_live_views(
        self,
    ) -> None:
        names = list(VIEWS)
        for name in names:
            self._register(name)
        self._assert_equal_live(names, "after registration")
        for table in (self.t, self.u):
            trigs = self._table_triggers(table)
            self.assertLessEqual(len(trigs), 6, [r[0] for r in trigs])
            self.assertTrue(
                all(
                    r[0].startswith(
                        mst.trigger_namespace(self.mgr.catalog_table) + "trgs_"
                    )
                    for r in trigs
                ),
                [r[0] for r in trigs],
            )
        self.assertEqual(
            {r[0].rsplit("_", 1)[1] for r in self._table_triggers(self.t)},
            {"bi", "bd", "bu", "ai", "ad", "au"},
        )
        self.assertEqual(
            {r[0].rsplit("_", 1)[1] for r in self._table_triggers(self.u)},
            {"ai", "ad", "au"},
        )
        self._dml(DML, names)

    def test_a_rolled_back_transaction_leaves_every_view_unchanged(self) -> None:
        names = ["sum_int", "flt_sum", "minmax", "join"]
        for name in names:
            self._register(name)
        before = {n: self._rows(f"SELECT * FROM mv_{n}_{self.prefix}") for n in names}
        w = self._conn()
        with w.cursor() as cur:
            cur.execute(
                f"INSERT INTO {self.t} VALUES (200, 1, 9.5, 9), (201, 4, 1.5, 1)"
            )
            cur.execute(f"UPDATE {self.t} SET g = 4, x = x + 1 WHERE id < 4")
            cur.execute(f"DELETE FROM {self.t} WHERE id = 5")
            cur.execute(f"UPDATE {self.u} SET y = y + 5")
        w.rollback()
        self.assertEqual(
            before,
            {n: self._rows(f"SELECT * FROM mv_{n}_{self.prefix}") for n in names},
        )
        self._assert_equal_live(names, "after rollback")

    def test_dropping_any_view_keeps_the_others_maintained_and_the_last_removes_the_triggers(
        self,
    ) -> None:
        names = ["flt_sum", "sum_int", "minmax", "join", "flt_var"]
        for name in names:
            self._register(name)
        remaining = list(names)
        for step, victim in enumerate(["sum_int", "flt_var", "flt_sum", "join"]):
            self.assertTrue(self.mgr.drop_view(f"mv_{victim}_{self.prefix}"))
            remaining.remove(victim)
            bodies = " ".join(r[3] for r in self._table_triggers(self.t))
            self.assertNotIn(
                f"{self.prefix}store_mv_{victim}_{self.prefix}",
                bodies,
                f"{victim} still runs in a shared trigger",
            )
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
        self.assertTrue(
            any(
                n.startswith(mst.trigger_namespace(self.mgr.catalog_table) + "trgs_")
                for n in names
            )
        )
        self.assertTrue(
            any(
                n.startswith(mst.trigger_namespace(other.catalog_table) + "trgs_")
                for n in names
            )
        )
        self._dml(DML[:6], ["sum_int", "flt_sum"])
        self.assertTrue(other.drop_view(f"mv_flt_sum_{self.prefix}"))
        self._dml(DML[6:9], ["sum_int"])

    def test_the_maintenance_after_trigger_runs_before_user_triggers(self) -> None:
        with self.monitor.cursor() as cur:
            cur.execute(f"CREATE TABLE {self.u}_log (a INT)")
            cur.execute(
                f"CREATE TRIGGER {self.prefix}user_ai AFTER INSERT ON {self.t} FOR EACH ROW INSERT INTO {self.u}_log VALUES (NEW.id)"
            )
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

    def test_drift_reports_a_lost_block_or_trigger_and_reregistering_restores_it(
        self,
    ) -> None:
        names = ["sum_int", "flt_sum", "minmax"]
        for name in names:
            self._register(name)
        mv = {n: f"mv_{n}_{self.prefix}" for n in names}
        self.assertEqual(set(self._drift().values()), {"ok"})
        catalog = self.mgr.get_catalog()
        self.mgr.conn.commit()
        full = mst.desired_triggers(self.mgr.catalog_table, catalog)
        without = mst.desired_triggers(
            self.mgr.catalog_table,
            {v: e for v, e in catalog.items() if v != mv["flt_sum"]},
        )
        # A trigger that runs flt_sum's block among others.
        shared_with_flt = sorted(
            n for n in full if n in without and without[n].bodies != full[n].bodies
        )
        self.assertTrue(
            shared_with_flt, "flt_sum shares no trigger with the other views"
        )
        victim = shared_with_flt[0]
        with (
            self.monitor.cursor() as cur,
            mst.pinned_session(cur, self.mgr._execute_param, self.mariadb),
        ):
            # Out of band (under the attributes matview pins), that shared trigger is rebuilt without the view's block ...
            cur.execute(f"DROP TRIGGER {victim}")
            cur.execute(without[victim].ddl(or_replace=False))
        drift = self._drift()
        self.assertEqual(
            {v: drift[v] for v in mv.values()},
            {
                mv["sum_int"]: "ok",
                mv["flt_sum"]: "triggers_missing",
                mv["minmax"]: "ok",
            },
        )
        # ... and then the trigger is dropped altogether: every view that ran in it is flagged.
        ran_in_victim = {
            v
            for v, e in catalog.items()
            if victim in {n for n, _ in mst.entry_triggers(self.mgr.catalog_table, e)}
        }
        self.assertGreater(len(ran_in_victim), 1)
        with self.monitor.cursor() as cur:
            cur.execute(f"DROP TRIGGER {victim}")
        drift = self._drift()
        self.assertEqual(
            {v for v in mv.values() if drift[v] == "triggers_missing"},
            ran_in_victim,
            drift,
        )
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

    def test_a_write_between_the_drop_and_the_create_fails_and_changes_nothing(
        self,
    ) -> None:
        """Replacing a shared trigger leaves no window in which a write is unmaintained.

        MySQL: a write that runs after the old trigger was dropped and before the
        new one exists hits the guard and fails (SQLSTATE 45000); retried after
        the swap, it is maintained. MariaDB: CREATE OR REPLACE is atomic; the
        write runs before it and is maintained."""
        self._register("sum_int")
        self._register("flt_sum")
        conn = self._conn()
        hook = self.helpers._Hook()
        self.helpers._HOOKS[id(conn)] = hook
        mgr = MaterializedViewManager(
            conn, dialect=Dialect.MYSQL, object_prefix=self.prefix
        )
        writer_conn = self._writer()
        # Autocommit statements, one per event: a guard covers the event of the trigger being swapped.
        pending = [
            f"INSERT INTO {self.t} VALUES (300, 1, 2.5, 8), (301, 5, 0.5, 2)",
            f"UPDATE {self.t} SET n = n + 3, x = x + 1 WHERE id IN (1, 300)",
            f"DELETE FROM {self.t} WHERE id = 2",
        ]
        errors: List[BaseException] = []

        def write() -> None:
            try:
                with writer_conn.cursor() as cur:
                    while pending:
                        cur.execute(pending[0])
                        pending.pop(0)
            except BaseException as exc:  # reported below
                errors.append(exc)

        def statement_starts(sql: str, words: str) -> bool:
            return " ".join(sql.upper().split()).startswith(words)

        if self.mariadb:
            predicate = lambda sql, _seen: statement_starts(
                sql, "CREATE OR REPLACE TRIGGER"
            )
        else:
            predicate = lambda sql, seen: (
                statement_starts(sql, "CREATE TRIGGER")
                and bool(seen)
                and statement_starts(seen[-1], "DROP TRIGGER")
            )
        hook.before(predicate, write, nth=1)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            mgr.register_view(
                f"CREATE VIEW mv_minmax_{self.prefix} AS {self.sql['minmax']};",
                ignore_limitations=True,
                accept_limitations=[*FLOAT_OPT_IN, "MYSQL_NO_TRUNCATE_TRIGGER"],
            )
        self.assertEqual(
            hook.fired(), [True], "the swap interleaving was not exercised"
        )
        with self.monitor.cursor() as cur:
            cur.execute(
                f"CREATE OR REPLACE VIEW live_minmax_{self.prefix} AS {self.sql['minmax']}"
            )
        if self.mariadb:
            self.assertEqual(errors, [])
        else:
            self.assertEqual([self._guard_error(e) for e in errors], [True], errors)
            self._assert_equal_live(
                ["sum_int", "flt_sum", "minmax"], "after the failed write"
            )
            write()
            self.assertEqual(len(errors), 1, errors[1:])
        self._assert_equal_live(["sum_int", "flt_sum", "minmax"], "after the swap")
        self.assertEqual(
            [r[0] for r in self._table_triggers(self.t) if r[0].endswith("_g")], []
        )

    @staticmethod
    def _guard_error(exc: BaseException) -> bool:
        """The error of a write stopped by a swap guard (SIGNAL: ER_SIGNAL_EXCEPTION, SQLSTATE 45000)."""
        return getattr(exc, "args", (None,))[0] == 1644 and "trigger swap" in str(exc)

    def _kill_before(self, predicate: Any) -> Tuple[MaterializedViewManager, Any]:
        """A manager on a fresh connection that is killed (by the server) right before the first statement ``predicate`` accepts."""
        conn = self._conn()
        with conn.cursor() as cur:
            cur.execute("SELECT CONNECTION_ID()")
            sid = int(cur.fetchone()[0])
        hook = self.helpers._Hook()
        self.helpers._HOOKS[id(conn)] = hook

        def kill() -> None:
            with self.monitor.cursor() as cur:
                cur.execute(f"KILL {sid}")

        hook.before(predicate, kill)
        return MaterializedViewManager(
            conn, dialect=Dialect.MYSQL, object_prefix=self.prefix
        ), hook

    def _register_killed(self, mgr: MaterializedViewManager, name: str) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with self.assertRaises(Exception):
                mgr.register_view(
                    f"CREATE VIEW mv_{name}_{self.prefix} AS {self.sql[name]};",
                    ignore_limitations=True,
                    accept_limitations=[*FLOAT_OPT_IN, "MYSQL_NO_TRUNCATE_TRIGGER"],
                )

    def test_a_registration_killed_before_its_tables_exist_does_not_break_the_next_rebuild(
        self,
    ) -> None:
        """Its pending catalog row is committed, its tables never created: another registration on the
        table must not install its block (every write would fail: table doesn't exist)."""
        self._register("sum_int")
        crashed = f"mv_flt_sum_{self.prefix}"
        mgr, hook = self._kill_before(
            lambda sql, seen: (
                " ".join(sql.upper().split()).startswith("CREATE TABLE")
                and any(
                    "INSERT INTO" in s.upper() and "CATALOG" in s.upper() for s in seen
                )
            )
        )
        self._register_killed(mgr, "flt_sum")
        self.assertEqual(hook.fired(), [True])
        self.assertEqual(
            self._drift().get(crashed), "triggers_missing"
        )  # none installed: repair_view() rebuilds it
        self._register("minmax")
        self.assertNotIn(
            f"store_{crashed}", " ".join(r[3] for r in self._table_triggers(self.t))
        )
        self._dml(DML[:6], ["sum_int", "minmax"])
        self.assertTrue(self.mgr.drop_view(crashed))
        self._dml(DML[6:9], ["sum_int", "minmax"])

    def test_a_swap_killed_between_the_drop_and_the_create_fails_writes_until_repair(
        self,
    ) -> None:
        """MySQL: the guard outlives the killed client, so writes fail loudly (never silently
        unmaintained); the drift check reports it and repair_view() completes the swap."""
        if self.mariadb:
            self.skipTest(
                "MariaDB replaces a trigger atomically: there is no window to interrupt"
            )
        self._register("sum_int")
        self._register("flt_sum")
        mgr, hook = self._kill_before(
            lambda sql, seen: (
                " ".join(sql.upper().split()).startswith("CREATE TRIGGER")
                and bool(seen)
                and " ".join(seen[-1].upper().split()).startswith("DROP TRIGGER")
            )
        )
        self._register_killed(mgr, "minmax")
        self.assertEqual(hook.fired(), [True])
        (guard,) = [r for r in self._table_triggers(self.t) if r[0].endswith("_g")]
        write = {
            "INSERT": f"INSERT INTO {self.t} VALUES (200, 1, 0.5, 1)",
            "UPDATE": f"UPDATE {self.t} SET n = n + 1 WHERE id = 1",
            "DELETE": f"DELETE FROM {self.t} WHERE id = 1",
        }[guard[2]]
        with self._writer().cursor() as cur:
            with self.assertRaises(Exception) as caught:
                cur.execute(write)
        self.assertTrue(self._guard_error(caught.exception), caught.exception)
        self._assert_equal_live(["sum_int", "flt_sum"], "after the failed write")
        drift = self._drift()
        for name in ("sum_int", "flt_sum"):
            self.assertEqual(
                drift[f"mv_{name}_{self.prefix}"], "triggers_swap_interrupted", drift
            )
        self.mgr.repair_view(f"mv_sum_int_{self.prefix}")
        self.assertEqual(
            [r[0] for r in self._table_triggers(self.t) if r[0].endswith("_g")], []
        )
        self.assertTrue(self.mgr.drop_view(f"mv_minmax_{self.prefix}"))
        self.assertEqual({v: s for v, s in self._drift().items() if s != "ok"}, {})
        self._dml(DML[:6], ["sum_int", "flt_sum"])

    def test_an_open_read_of_a_view_does_not_delay_a_registration_or_writes_on_its_table(
        self,
    ) -> None:
        """No table lock: a swap waits only for the transactions that use the base table itself."""
        self._register("sum_int")
        reader = self._conn()
        with reader.cursor() as cur:
            cur.execute("BEGIN")
            cur.execute(f"SELECT * FROM mv_sum_int_{self.prefix}")
            cur.fetchall()
        try:
            started = time.monotonic()
            self._register("minmax", mgr=self._manager())
            self._dml(DML[:3], ["sum_int", "minmax"])
            elapsed = time.monotonic() - started
        finally:
            reader.rollback()
        self.assertLess(
            elapsed, 10.0, "the registration or the writes waited for the reader"
        )

    def test_concurrent_writes_during_swaps_are_maintained_or_fail_on_the_guard(
        self,
    ) -> None:
        """Writers on independent connections run while other views come and go on their tables.

        Every write either commits with every registered view's block run, or
        fails (the guard of a MySQL swap; a deadlock): the stable views equal
        their live views at the end. This is the native check of the claim the
        guard relies on: a trigger DDL waits for the transactions writing the
        table, so a writer never runs between the old trigger and the new one
        without seeing the guard."""
        stable = ["sum_int", "minmax", "join"]
        for name in stable:
            self._register(name)
        stop = threading.Event()
        unexpected: List[str] = []
        outcomes: Counter = Counter()

        def writer(seed: int) -> None:
            rnd = random.Random(seed)
            conn = self._conn()
            with conn.cursor() as cur:
                # A trigger DDL waits for the open transactions on its table while
                # newer writers queue behind it; one of those may hold a row lock an
                # older one waits for (a cycle across metadata and row locks that only
                # a timeout breaks, as for any DDL): let the writer give up first.
                cur.execute("SET SESSION innodb_lock_wait_timeout = 1")
            while not stop.is_set():
                try:
                    with conn.cursor() as cur:
                        cur.execute("BEGIN")
                        for _ in range(rnd.randint(1, 3)):
                            k = rnd.randint(1, 40)
                            stmt = rnd.choice(
                                (
                                    f"INSERT INTO {self.t} VALUES ({k}, {rnd.randint(1, 4)}, 0.5, {rnd.randint(0, 9)}) ON DUPLICATE KEY UPDATE n = n + 1, g = VALUES(g)",
                                    f"UPDATE {self.t} SET g = {rnd.randint(1, 4)}, n = n + 1 WHERE id = {k}",
                                    f"DELETE FROM {self.t} WHERE id = {k}",
                                    f"INSERT INTO {self.u} VALUES ({k}, {rnd.randint(1, 4)}, {rnd.randint(0, 9)}) ON DUPLICATE KEY UPDATE y = y + 1",
                                    f"DELETE FROM {self.u} WHERE id = {k}",
                                )
                            )
                            cur.execute(stmt)
                        cur.execute("ROLLBACK" if rnd.random() < 0.2 else "COMMIT")
                    outcomes["committed"] += 1
                except Exception as exc:
                    conn.rollback()
                    code = getattr(exc, "args", (None,))[0]
                    if self._guard_error(exc):
                        outcomes["guard"] += 1
                    elif code in (1213, 1205):
                        outcomes["deadlock"] += 1
                    else:
                        unexpected.append(repr(exc)[:200])

        threads = [
            threading.Thread(target=writer, args=(i,), daemon=True) for i in range(3)
        ]
        for th in threads:
            th.start()
        churn = self._manager()
        try:
            for name in ("flt_sum", "union_all"):
                self._register(name, mgr=churn)
            for name in ("flt_sum", "union_all"):
                self.assertTrue(churn.drop_view(f"mv_{name}_{self.prefix}"))
        finally:
            stop.set()
            for th in threads:
                th.join(60)
        print(f"[concurrent writes during swaps] {dict(outcomes)}", file=sys.stderr)
        self.assertEqual(unexpected, [])
        self.assertGreater(outcomes["committed"], 0)
        if not self.mariadb:
            self.assertGreater(
                outcomes["guard"],
                0,
                "no write met a swap: the window was not exercised",
            )
        self._assert_equal_live(stable, "after the churn")
        self.assertEqual({v: s for v, s in self._drift().items() if s != "ok"}, {})

    def test_a_drop_after_an_out_of_band_rename_of_the_table_removes_the_triggers(
        self,
    ) -> None:
        """RENAME TABLE moves the triggers with the table; dropping the views must not fail
        (the table they read is gone) nor leave triggers of this catalog behind."""
        self._register("sum_int")
        self._register("minmax")
        renamed = f"{self.t}_renamed"
        with self.monitor.cursor() as cur:
            cur.execute(f"RENAME TABLE {self.t} TO {renamed}")
        try:
            self.assertTrue(self.mgr.drop_view(f"mv_sum_int_{self.prefix}"))
            self.assertTrue(self.mgr.drop_view(f"mv_minmax_{self.prefix}"))
            self.assertEqual(self._table_triggers(renamed), [])
        finally:
            with self.monitor.cursor() as cur:
                cur.execute(f"RENAME TABLE {renamed} TO {self.t}")

    def test_an_empty_prefix_catalog_and_the_default_one_keep_separate_triggers(
        self,
    ) -> None:
        """``object_prefix=""`` (catalog ``matview_catalog``) and the default prefix
        (``__matview_catalog``) on one table: each rebuild keeps the other's blocks."""
        empty = MaterializedViewManager(
            self._conn(), dialect=Dialect.MYSQL, object_prefix=""
        )
        default = MaterializedViewManager(self._conn(), dialect=Dialect.MYSQL)
        for mgr, name in ((empty, "sum_int"), (default, "flt_sum")):
            self.addCleanup(
                self._drop_from, mgr.object_prefix, f"mv_{name}_{self.prefix}"
            )
            self._register(name, mgr=mgr)
        names = sorted(r[0] for r in self._table_triggers(self.t))
        self.assertTrue(
            any(
                n.startswith(mst.trigger_namespace(empty.catalog_table) + "trgs_")
                for n in names
            ),
            names,
        )
        self.assertTrue(
            any(
                n.startswith(mst.trigger_namespace(default.catalog_table) + "trgs_")
                for n in names
            ),
            names,
        )
        self._dml(DML[:6], ["sum_int", "flt_sum"])
        self.assertTrue(default.drop_view(f"mv_flt_sum_{self.prefix}"))
        self._dml(DML[6:9], ["sum_int"])

    def _drop_from(self, prefix: str, view: str) -> None:
        conn = self.helpers._mysql_connect(self.dsn, autocommit=True)
        try:
            MaterializedViewManager(
                conn, dialect=Dialect.MYSQL, object_prefix=prefix
            ).drop_view(view)
        finally:
            conn.close()

    def _drift(self) -> Dict[str, str]:
        """check_schema_drift() on a fresh snapshot of the manager's connection, ended after (it holds metadata locks)."""
        self.mgr.conn.commit()
        try:
            return self.mgr.check_schema_drift()
        finally:
            self.mgr.conn.commit()

    def test_string_literals_with_escapes_do_not_read_as_drift_and_survive_a_rejected_swap(
        self,
    ) -> None:
        """information_schema.TRIGGERS unescapes literals ('it''s' -> 'it's'); the shared trigger must not be judged or rebuilt from it."""
        select = f"SELECT g, SUM(n) AS s, COUNT(*) AS c FROM {self.t} WHERE g <> 99 AND n <> -77 AND '{{lit}}' <> 'zz' GROUP BY g"
        for i, lit in enumerate(("it''s", "a\\\\b")):
            self._register(f"lit{i}", select=select.format(lit=lit))
        self._register("flt_sum")
        names = ["lit0", "lit1", "flt_sum"]
        self.assertEqual({v: s for v, s in self._drift().items() if s != "ok"}, {})
        with self.monitor.cursor() as cur:
            before = {
                r[0]: _installed_body(cur, r[0]) for r in self._table_triggers(self.t)
            }
            ai = next(n for n in before if n.endswith("_ai"))
            # A replacement the server rejects (unknown column): the old trigger must come back byte for
            # byte (from SHOW CREATE TRIGGER, not information_schema) and the MySQL guard must go.
            bad = {
                "bad": {
                    "trigger_ddls": [
                        f"CREATE TRIGGER x AFTER INSERT ON `{self.t}` FOR EACH ROW\nBEGIN\nSET @x = NEW.no_such_column;\nEND;"
                    ]
                }
            }
            self.assertEqual(
                list(mst.desired_triggers(self.mgr.catalog_table, bad)), [ai]
            )
            self.monitor.commit()
            with self.assertRaises(Exception):
                mst.sync_shared_triggers(
                    cur,
                    self.mgr._execute_param,
                    catalog_table=self.mgr.catalog_table,
                    catalog=bad,
                    names=[ai],
                    mariadb=self.mariadb,
                )
            after = {
                r[0]: _installed_body(cur, r[0]) for r in self._table_triggers(self.t)
            }
        self.assertEqual(after, before)
        self._dml(DML[:6], names)

    def test_a_drop_and_a_registration_of_other_views_do_not_leave_a_block_without_tables(
        self,
    ) -> None:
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
        self.assertNotIn(
            f"store_{victim}", " ".join(r[3] for r in self._table_triggers(self.t))
        )
        self.assertEqual({v: s for v, s in self._drift().items() if s != "ok"}, {})
        self._dml(DML[:5], ["sum_int", "minmax"])

    def test_a_failed_registration_leaves_no_block_and_the_other_views_maintained(
        self,
    ) -> None:
        self._register("sum_int")
        conn = self._conn()
        hook = self.helpers._Hook()
        self.helpers._HOOKS[id(conn)] = hook
        mgr = MaterializedViewManager(
            conn, dialect=Dialect.MYSQL, object_prefix=self.prefix
        )
        name = f"mv_flt_sum_{self.prefix}"

        class Injected(Exception):
            pass

        def fail() -> None:
            raise Injected("population failed")

        hook.before(
            lambda sql, _seen: (
                " ".join(sql.upper().split()).startswith("INSERT INTO")
                and f"store_{name}".lower() in sql.lower()
            ),
            fail,
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with self.assertRaises(Exception):
                mgr.register_view(
                    f"CREATE VIEW {name} AS {self.sql['flt_sum']};",
                    ignore_limitations=True,
                    accept_limitations=[*FLOAT_OPT_IN, "MYSQL_NO_TRUNCATE_TRIGGER"],
                )
        self.assertEqual(
            hook.fired(), [True], "the population statement was not reached"
        )
        self.assertNotIn(name, self.mgr.get_catalog())
        self.mgr.conn.commit()
        bodies = " ".join(r[3] for r in self._table_triggers(self.t))
        self.assertNotIn(f"store_{name}", bodies)
        self.assertEqual({v: s for v, s in self._drift().items() if s != "ok"}, {})
        self._dml(DML[:6], ["sum_int"])

    # --- session attributes, accounts, catalog spellings, concurrent DDL ---
    def _session(self, *statements: str, **connect: Any) -> Any:
        """A connection (closed at teardown) with ``statements`` run on it."""
        import pymysql
        from urllib.parse import urlparse

        if connect:
            parsed = urlparse(self.dsn)
            conn = pymysql.connect(
                host=parsed.hostname or "127.0.0.1",
                port=parsed.port or 3306,
                database=parsed.path.lstrip("/"),
                **{
                    "user": parsed.username or "root",
                    "password": parsed.password or "",
                    **connect,
                },
            )
            self.conns.append(conn)
        else:
            conn = self._conn()
        return self._session_on(conn, *statements)

    @staticmethod
    def _session_on(conn: Any, *statements: str) -> Any:
        with conn.cursor() as cur:
            for stmt in statements:
                cur.execute(stmt)
        conn.commit()
        return conn

    @staticmethod
    def _session_state(conn: Any) -> Tuple[Any, ...]:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT @@SESSION.sql_mode, @@character_set_client, @@collation_connection, @@character_set_results"
            )
            state = tuple(cur.fetchone())
        conn.commit()
        return state

    def _trigger_attributes(self, table: str) -> Dict[str, Tuple[str, ...]]:
        """{name: (sql_mode, character_set_client, collation_connection, database_collation, definer)}."""
        with self.monitor.cursor() as cur:
            cur.execute(
                "SELECT TRIGGER_NAME, SQL_MODE, CHARACTER_SET_CLIENT, COLLATION_CONNECTION, DATABASE_COLLATION, DEFINER "
                "FROM information_schema.TRIGGERS WHERE EVENT_OBJECT_SCHEMA = DATABASE() AND EVENT_OBJECT_TABLE = %s",
                (table,),
            )
            return {str(r[0]): tuple(str(c) for c in r[1:]) for r in cur.fetchall()}

    def test_a_rebuild_from_a_session_with_other_attributes_keeps_every_view_exact(
        self,
    ) -> None:
        """The server parses and runs a trigger under the sql_mode, character set and collation of the
        session that created it. A rebuild re-creates every view's block: one from a session with
        NO_BACKSLASH_ESCAPES or another collation must not change what view A's literals mean."""
        s = f"{self.t}_s"
        with self.monitor.cursor() as cur:
            cur.execute(
                f"CREATE TABLE {s} (id INT PRIMARY KEY, g INT NOT NULL, s VARCHAR(10) NOT NULL, n INT NOT NULL, KEY (g))"
            )
            cur.execute(
                f"INSERT INTO {s} VALUES (1, 1, %s, 1), (2, 1, %s, 2), (3, 2, %s, 4)",
                ("a\\b", "a\\\\b", "x"),
            )
        self.addCleanup(self._drop_table, s)
        a = f"SELECT g, SUM(CASE WHEN 'a' = 'A' THEN n ELSE 100 END) AS sn, COUNT(*) AS c FROM {s} WHERE s = 'a\\\\b' OR g = 2 GROUP BY g"
        self._register("a", select=a)
        installed = self._trigger_attributes(s)
        self.assertEqual(len(set(installed.values())), 1, installed)
        sessions = {
            "no_backslash_escapes": (
                "SET SESSION sql_mode = CONCAT(@@sql_mode, ',NO_BACKSLASH_ESCAPES')",
            ),
            "binary_collation": ("SET NAMES utf8mb4 COLLATE utf8mb4_bin",),
            "both": (
                "SET SESSION sql_mode = CONCAT(@@sql_mode, ',NO_BACKSLASH_ESCAPES')",
                "SET NAMES utf8mb4 COLLATE utf8mb4_bin",
            ),
        }
        writes = [
            f"INSERT INTO {s} VALUES ({{i}}, 1, 'a\\\\b', 8), ({{i}} + 1, 1, 'a\\\\\\\\b', 16), ({{i}} + 2, 2, 'y', 32)",
            f"UPDATE {s} SET n = n + 64 WHERE id IN (1, 2, 3)",
            f"DELETE FROM {s} WHERE id = {{i}}",
        ]
        for k, (label, statements) in enumerate(sessions.items()):
            with self.subTest(session=label):
                mgr = (
                    self._manager()
                )  # it sets its own collation_connection: the session changes it after
                conn = self._session_on(mgr.conn, *statements)
                own = self._session_state(conn)
                self._register(
                    f"b{k}",
                    mgr=mgr,
                    select=f"SELECT g, COUNT(*) AS c FROM {s} GROUP BY g",
                )
                self.assertEqual(
                    self._session_state(conn),
                    own,
                    "the registering session's attributes were not restored",
                )
                now = self._trigger_attributes(s)
                self.assertEqual(set(now.values()), set(installed.values()), now)
                self._dml([w.format(i=100 + 10 * k) for w in writes], ["a", f"b{k}"])
                self.assertTrue(mgr.drop_view(f"mv_b{k}_{self.prefix}"))
                self.assertEqual(self._session_state(conn), own)
                self.assertEqual(
                    set(self._trigger_attributes(s).values()), set(installed.values())
                )
                self._dml([f"UPDATE {s} SET n = n + 1"], ["a"])
        self.assertEqual({v: st for v, st in self._drift().items() if st != "ok"}, {})

    def test_a_client_whose_character_set_cannot_carry_the_trigger_text_is_refused(
        self,
    ) -> None:
        """The triggers are installed as utf8mb4: a latin1 client sends a non-ASCII literal in other
        bytes, so its registration is refused and changes nothing; an ASCII one is installed."""
        self._register("sum_int")
        before = self._table_triggers(self.t)
        conn = self._session(charset="latin1")
        mgr = MaterializedViewManager(
            conn, dialect=Dialect.MYSQL, object_prefix=self.prefix
        )
        name = f"mv_lat_{self.prefix}"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with self.assertRaisesRegex(Exception, "client character set is latin1"):
                mgr.register_view(
                    f"CREATE VIEW {name} AS SELECT g, COUNT(*) AS c FROM {self.t} WHERE CONCAT(g, 'é') <> 'x' GROUP BY g;",
                    ignore_limitations=True,
                )
        self.assertNotIn(name, self.mgr.get_catalog())
        self.mgr.conn.commit()
        self.assertEqual(self._table_triggers(self.t), before)
        self._register("minmax", mgr=mgr)
        self.assertEqual(
            set(self._trigger_attributes(self.t).values()),
            {next(iter(self._trigger_attributes(self.t).values()))},
        )
        self._dml(DML[:6], ["sum_int", "minmax"])

    def test_drift_reports_a_shared_trigger_recreated_under_other_attributes(
        self,
    ) -> None:
        self._register("sum_int")
        self._register("flt_sum")
        self.assertEqual({v: st for v, st in self._drift().items() if st != "ok"}, {})
        (victim,) = [n for n in self._trigger_attributes(self.t) if n.endswith("_ai")]
        other = self._session(
            "SET SESSION sql_mode = CONCAT(@@sql_mode, ',NO_BACKSLASH_ESCAPES')"
        )
        with other.cursor() as cur:
            cur.execute(f"SHOW CREATE TRIGGER {victim}")
            text = str(cur.fetchone()[2])
            cur.execute(f"DROP TRIGGER {victim}")
            cur.execute(
                text
            )  # the same text, re-created out of band from another session
        drift = self._drift()
        self.assertEqual(
            {drift[f"mv_{n}_{self.prefix}"] for n in ("sum_int", "flt_sum")},
            {"triggers_modified"},
            drift,
        )

    def test_a_rebuild_by_another_account_fails_closed_and_changes_nothing(
        self,
    ) -> None:
        """A trigger runs with its definer's privileges: a registration or drop by another account
        must not re-create the shared triggers under itself; it fails before changing anything."""
        from urllib.parse import urlparse

        user = f"mvs_{uuid.uuid4().hex[:8]}"
        db = urlparse(self.dsn).path.lstrip("/")
        with self.monitor.cursor() as cur:
            cur.execute(f"CREATE USER '{user}'@'%' IDENTIFIED BY 'pw'")
            self.addCleanup(self._drop_user, user)
            cur.execute(f"GRANT ALL PRIVILEGES ON `{db}`.* TO '{user}'@'%'")
        self._register("sum_int")
        before = (self._table_triggers(self.t), self._trigger_attributes(self.t))
        other = MaterializedViewManager(
            self._session(user=user, password="pw"),
            dialect=Dialect.MYSQL,
            object_prefix=self.prefix,
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with self.assertRaisesRegex(Exception, "Nothing was changed"):
                self._register("flt_sum", mgr=other)
            with self.assertRaisesRegex(Exception, "Nothing was changed"):
                other.drop_view(f"mv_sum_int_{self.prefix}")
        catalog = self.mgr.get_catalog()
        self.mgr.conn.commit()
        self.assertEqual(sorted(catalog), [f"mv_sum_int_{self.prefix}"])
        self.assertEqual(
            (self._table_triggers(self.t), self._trigger_attributes(self.t)), before
        )
        self.assertEqual({v: st for v, st in self._drift().items() if st != "ok"}, {})
        self._dml(DML[:6], ["sum_int"])

    def _drop_user(self, user: str) -> None:
        with self.monitor.cursor() as cur:
            cur.execute(f"DROP USER IF EXISTS '{user}'@'%'")

    def _drop_table(self, table: str) -> None:
        with self.monitor.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {table}")

    def test_one_catalog_reached_through_two_prefix_spellings_runs_each_block_once(
        self,
    ) -> None:
        """lower_case_table_names 1 or 2: ``MVX_catalog`` is ``mvx_catalog``. A registration through
        the other spelling must rebuild the same shared triggers, not add a second set."""
        with self.monitor.cursor() as cur:
            cur.execute("SELECT @@lower_case_table_names")
            if not int(cur.fetchone()[0]):
                self.skipTest(
                    "lower_case_table_names = 0: the two spellings are two catalogs"
                )
        upper = self._manager(prefix=self.prefix.upper())
        self._register("sum_int")
        self._register("flt_sum", mgr=upper)
        names = [r[0] for r in self._table_triggers(self.t)]
        self.assertEqual(len({n.rsplit("_", 1)[1] for n in names}), len(names), names)
        self._dml(DML[:8], ["sum_int", "flt_sum"])
        self.assertTrue(upper.drop_view(f"mv_sum_int_{self.prefix}"))
        self._dml(DML[8:11], ["flt_sum"])
        # Through the spelling that compiled it (the signature covers the generated object names).
        self.mgr.conn.commit()
        self.assertEqual(
            upper.check_schema_drift(), {f"mv_flt_sum_{self.prefix}": "ok"}
        )
        upper.conn.commit()

    def test_triggers_another_session_drops_mid_swap_do_not_fail_it(self) -> None:
        """Another catalog's guard (BEFORE) and a user trigger (AFTER, the PRECEDES target of the
        maintenance trigger) are dropped right before the first trigger DDL of a registration."""
        other = f"{self.prefix}o_catalog"
        events = ("INSERT", "UPDATE", "DELETE")
        created = [
            (
                mst.guard_trigger_name(
                    mst.shared_trigger_name(
                        other, mst.RowTrigger("BEFORE", ev, f"`{self.t}`", "")
                    )
                ),
                "BEFORE",
                ev,
            )
            for ev in events
        ] + [(f"{self.prefix}user_a{ev[0].lower()}", "AFTER", ev) for ev in events]
        doomed = [name for name, _, _ in created]
        with self.monitor.cursor() as cur:
            for name, timing, event in created:
                cur.execute(
                    f"CREATE TRIGGER {name} {timing} {event} ON {self.t} FOR EACH ROW BEGIN END"
                )
        self.addCleanup(self._drop_triggers, doomed)
        self._register("sum_int")
        conn = self._conn()
        hook = self.helpers._Hook()
        self.helpers._HOOKS[id(conn)] = hook

        def drop_them() -> None:
            self._drop_triggers(doomed)

        hook.before(
            lambda sql, _seen: " ".join(sql.upper().split()).startswith(
                ("CREATE TRIGGER", "CREATE OR REPLACE TRIGGER")
            ),
            drop_them,
        )
        self._register(
            "flt_sum",
            mgr=MaterializedViewManager(
                conn, dialect=Dialect.MYSQL, object_prefix=self.prefix
            ),
        )
        self.assertEqual(hook.fired(), [True])
        self.assertEqual(
            [
                r[0]
                for r in self._table_triggers(self.t)
                if r[0].endswith("_g") or "user_" in r[0]
            ],
            [],
        )
        self._dml(DML[:8], ["sum_int", "flt_sum"])

    def _drop_triggers(self, names: Sequence[str]) -> None:
        with self.monitor.cursor() as cur:
            for name in names:
                cur.execute(f"DROP TRIGGER IF EXISTS {name}")

    def _wait_for_metadata_lock(self, sid: int, done: threading.Event) -> None:
        """Until session ``sid`` waits for a metadata lock (it must not finish first)."""
        deadline = time.monotonic() + 20
        while True:
            with self.monitor.cursor() as cur:
                cur.execute(
                    "SELECT STATE FROM information_schema.PROCESSLIST WHERE ID = %s",
                    (sid,),
                )
                row = cur.fetchone()
            if row and str(row[0]) == "Waiting for table metadata lock":
                return
            self.assertFalse(
                done.is_set(),
                "the session finished without waiting: the interleaving was not exercised",
            )
            self.assertLess(
                time.monotonic(),
                deadline,
                "the session never waited for a metadata lock",
            )
            done.wait(0.01)

    def test_a_drop_during_ddl_on_the_table_removes_the_views_block(self) -> None:
        """MariaDB's information_schema skips a table whose metadata lock is held exclusively when the
        reader holds locks (a drop does), with only a warning: the drop's view of the table's triggers
        must not depend on that read. The exclusive lock: a RENAME that holds it on the table while it
        waits for a third table an open transaction reads."""
        self._register("sum_int")
        self._register("flt_sum")
        victim = f"mv_flt_sum_{self.prefix}"
        zz = f"zz_{self.t}"  # sorts after the table: RENAME locks names in order
        with self.monitor.cursor() as cur:
            cur.execute(f"CREATE TABLE {zz} (id INT PRIMARY KEY)")
        self.addCleanup(self._drop_table, f"{zz}_2")
        self.addCleanup(self._drop_table, zz)
        holder = self._conn()
        renamer = self._conn(autocommit=True)
        with renamer.cursor() as cur:
            cur.execute("SELECT CONNECTION_ID()")
            rid = int(cur.fetchone()[0])
        done = threading.Event()
        errors: List[BaseException] = []

        def rename() -> None:
            try:
                with renamer.cursor() as cur:
                    cur.execute(
                        f"RENAME TABLE {self.t} TO {self.t}_x, {self.t}_x TO {self.t}, {zz} TO {zz}_2"
                    )
            except BaseException as exc:  # reported below
                errors.append(exc)
            finally:
                done.set()

        thread = threading.Thread(target=rename, daemon=True)

        def hold_the_table() -> None:
            with holder.cursor() as cur:
                cur.execute(f"SELECT * FROM {zz}")
                cur.fetchall()
            thread.start()
            self._wait_for_metadata_lock(rid, done)

        def release() -> None:
            holder.commit()
            thread.join(30)

        def reads_triggers(sql: str) -> bool:
            return "information_schema.triggers" in sql.lower()

        conn = self._conn()
        hook = self.helpers._Hook()
        self.helpers._HOOKS[id(conn)] = hook
        hook.before(lambda sql, _seen: reads_triggers(sql), hold_the_table)
        hook.before(
            lambda _sql, seen: (
                bool(seen) and reads_triggers(seen[-1]) and thread.ident is not None
            ),
            release,
        )
        self.assertTrue(
            MaterializedViewManager(
                conn, dialect=Dialect.MYSQL, object_prefix=self.prefix
            ).drop_view(victim)
        )
        self.assertEqual(hook.fired(), [True, True])
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertNotIn(
            f"store_{victim}", " ".join(r[3] for r in self._table_triggers(self.t))
        )
        self.assertEqual({v: st for v, st in self._drift().items() if st != "ok"}, {})
        self._dml(DML[:6], ["sum_int"])

    def test_parsed_trigger_memory_is_linear_in_the_views_on_a_table(self) -> None:
        """16 opted-in float views on one table, one UPDATE from a fresh session.

        Before the triggers were shared that session held ~0.8 GiB (MySQL 8.4)
        / ~13 MiB at its peak (MariaDB 11.8); shared, a few MiB per view."""
        views = 16
        for i in range(views):
            self._register(
                f"f{i}",
                select=f"SELECT g, SUM(x + {i}) AS s, COUNT(*) AS c FROM {self.t} GROUP BY g",
            )
        trigs = self._table_triggers(self.t)
        self.assertLessEqual(len(trigs), 6)
        # Sharing adds only a wrapper per block: the text is what the views' own blocks need.
        catalog = self.mgr.get_catalog()
        self.mgr.conn.commit()
        blocks = sum(
            len(rt.body)
            for entry in catalog.values()
            for _, rt in mst.entry_triggers(self.mgr.catalog_table, entry)
        )
        self.assertLess(sum(len(r[3]) for r in trigs), blocks * 1.1 + 200 * len(trigs))
        with self._conn(autocommit=True).cursor() as cur:
            cur.execute(f"UPDATE {self.t} SET x = x + 1, n = n + 1 WHERE id = 3")
            used_mib = self._session_memory_mib(cur)
        if used_mib is None:
            self.skipTest("the server does not account session memory")
        limit = 8.0 if self.mariadb else 150.0
        self.assertLess(
            used_mib, limit, f"session memory after one UPDATE: {used_mib:.1f} MiB"
        )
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

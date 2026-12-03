#!/usr/bin/env python3
"""Group keys whose equal values print differently stay exactly the live view's.

``'a'``/``'A'`` under a case-insensitive collation, ``-0``/``0``, ``1``/``1.0``
in an untyped SQLite column, ``{"a":1.0}``/``{"a":1}`` in PostgreSQL jsonb: one
group, several representations. The materialized view must show the one the
original view shows.

Oracle: the original ``SELECT`` run by the engine itself on the same database
state as the materialized view. Rows are compared as bags of
``(type, repr)`` per value: no case folding, no tolerance.

Native engines: SQLite always; PostgreSQL with ``POSTGRES_DSN``; MySQL/MariaDB
with ``MYSQL_DSN`` (``mysql://user:pass@host:port/db``, product read from the
server).
"""

from __future__ import annotations

import os
import random
import sqlite3
import threading
import unittest
import warnings
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from matview import MaterializedViewManager
from matview_sync import Dialect, MaintenanceStrategy, UnsupportedMaterializedViewError, generate_materialized_view

MYSQL_ACCEPT = ["MYSQL_NO_TRUNCATE_TRIGGER"]


def exact(rows: Sequence[Sequence[Any]]) -> List[str]:
    """A bag of rows in which values differing in type or representation differ."""
    return sorted(repr([(type(v).__name__, repr(v)) for v in row]) for row in rows)


# Population paths: pk-range chunks and UNION ALL.
_BACKFILL_VIEWS = (
    "SELECT g, COUNT(*) AS c FROM {t} GROUP BY g",
    "SELECT g, MIN(x) AS mn, MAX(x) AS mx FROM {t} GROUP BY g",
    "SELECT DISTINCT g FROM {t}",
    "SELECT g, COUNT(*) AS c FROM (SELECT g FROM {t} UNION ALL SELECT g FROM {t} WHERE x > 0) AS q GROUP BY g",
)


class _Engine:
    """One native connection with matview's triggers installed."""

    def __init__(self, conn: Any, dialect: Dialect) -> None:
        self.conn = conn
        self.dialect = dialect
        self.mgr = MaterializedViewManager(conn, dialect=dialect)
        self.views: Dict[str, str] = {}
        self.plans: Dict[str, Any] = {}

    def run(self, sql: str, params: Sequence[Any] = ()) -> List[Tuple[Any, ...]]:
        cur = self.conn.cursor()
        try:
            if params:
                cur.execute(sql, tuple(params))
            else:
                cur.execute(sql)
            return list(cur.fetchall()) if cur.description else []
        finally:
            cur.close()

    def register(self, name: str, select_sql: str, accept: Sequence[str] = (), **options: Any) -> Any:
        codes = list(accept) + (MYSQL_ACCEPT if self.dialect == Dialect.MYSQL else [])
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            plan = self.mgr.register_view(f"CREATE VIEW {name} AS {select_sql}", accept_limitations=codes, **options)
        self.conn.commit()
        self.views[name] = select_sql
        self.plans[name] = plan
        return plan

    def differences(self) -> List[str]:
        out = []
        for name, select_sql in self.views.items():
            got = self.run(f"SELECT * FROM {name}")
            want = self.run(select_sql)
            if exact(got) != exact(want):
                out.append(f"{name} [{self.plans[name].strategy.name}]: {select_sql}\n  MV   {got}\n  LIVE {want}")
        # Ends the read transaction: it would hold metadata locks on MySQL.
        self.conn.rollback()
        return out


class _Case(unittest.TestCase):
    engine: _Engine

    def check(self, step: str) -> None:
        diff = self.engine.differences()
        if diff:
            self.fail(f"after {step}:\n" + "\n".join(diff))

    def steps(self, *statements: str) -> None:
        """Run each statement in its own transaction and compare after each."""
        self.check("registration")
        for sql in statements:
            self.engine.run(sql)
            self.engine.conn.commit()
            self.check(sql)

    def random_dml(
        self,
        seed: int,
        steps: int,
        tables: Dict[str, Callable[[random.Random], Dict[str, str]]],
        ids: int = 12,
        upsert: Optional[Callable[[str, Dict[str, str]], str]] = None,
    ) -> None:
        """Seeded DML over ``tables`` (name -> random {column: SQL literal}), each
        with an integer primary key ``id``: INSERT (any id, so new rows land
        before existing ones), UPDATE of some columns, primary-key moves, DELETE,
        multi-row statements and rolled-back transactions."""
        rng = random.Random(seed)
        eng = self.engine
        present: Dict[str, set] = {t: set() for t in tables}
        history: List[str] = []
        for _ in range(steps):
            table = rng.choice(list(tables))
            have = present[table]
            free = [i for i in range(1, ids + 1) if i not in have]
            kind = rng.choice(("insert", "insert", "insert", "update", "update", "delete", "move", "bulk", "rollback"))
            values = tables[table](rng)
            if (kind in ("insert", "rollback") or not have) and free:
                new = rng.choice(free)
                row = {"id": str(new), **values}
                sql = f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join(row.values())})"
                if kind != "rollback":
                    have.add(new)
            elif not have:
                continue
            elif kind == "delete":
                old = rng.choice(sorted(have))
                sql = f"DELETE FROM {table} WHERE id = {old}"
                have.discard(old)
            elif kind == "move" and free:
                old, new = rng.choice(sorted(have)), rng.choice(free)
                sql = f"UPDATE {table} SET id = {new} WHERE id = {old}"
                have.discard(old)
                have.add(new)
            else:
                cols = rng.sample(list(values), rng.randint(1, len(values)))
                sets = ", ".join(f"{c} = {values[c]}" for c in cols)
                where = f"id % 2 = {rng.randint(0, 1)}" if kind == "bulk" else f"id = {rng.choice(sorted(have))}"
                sql = f"UPDATE {table} SET {sets} WHERE {where}"
                if upsert is not None and kind == "update" and rng.random() < 0.3:
                    sql = upsert(table, {"id": str(rng.choice(sorted(have))), **values})
            if kind == "rollback":
                eng.run(sql)
                eng.conn.rollback()
                sql = f"ROLLBACK of {sql}"
            else:
                eng.run(sql)
                eng.conn.commit()
            history.append(sql)
            diff = eng.differences()
            if diff:
                self.fail(f"seed {seed}, step {len(history)}:\n  " + "\n  ".join(history) + "\n" + "\n".join(diff))


class TestRefusalRemedies(unittest.TestCase):
    def test_mariadb_statistics_refusal_names_the_key_remedy(self) -> None:
        """A join key that forces the full refresh, which MariaDB cannot use for
        statistics over exact arguments: the refusal names the change that keeps
        the view incremental, and that change works."""
        schema = (
            "CREATE TABLE f (id INT PRIMARY KEY, g INT NOT NULL, x INT);"
            "CREATE TABLE d (g INT PRIMARY KEY, label VARCHAR(8) COLLATE utf8mb4_general_ci NOT NULL);"
        )
        view = "CREATE VIEW v AS SELECT {k} AS label, VAR_SAMP(f.x) AS v FROM f JOIN d ON d.g = f.g GROUP BY {k}"
        options: Dict[str, Any] = dict(
            dialect=Dialect.MYSQL, engine_version="mariadb:11.8", ignore_limitations=True,
            accept_limitations=["FLOAT_REASSOCIATION_ALLOWED", "ORDER_SENSITIVE_AGGREGATE_NO_RACE_FREE_RECOMPUTE"],
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with self.assertRaisesRegex(UnsupportedMaterializedViewError,
                                        "GROUP BY d.label COLLATE utf8mb4_nopad_bin"):
                generate_materialized_view(schema, view.format(k="d.label"), **options)
            plan = generate_materialized_view(schema, view.format(k="d.label COLLATE utf8mb4_nopad_bin"), **options)
        self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------

_SQLITE_TEXT = ("'a'", "'A'", "'b'", "'B'", "'a '", "NULL")
# int / real variants of one value, both zeros, both representations of -2^63.
_SQLITE_NUMBERS = (
    "0", "0.0", "-0.0", "1", "1.0", "2", "2.5", "NULL",
    "(-9223372036854775807 - 1)", "-9223372036854775808.0",
)


# Joins grouped by a text key whose table the grouping keys fix (its primary key
# is grouped, or an integer equi-join binds it to a grouped column): every member
# of a group shows one base row, so they stay incremental.
_FIXED_ROW_VIEWS = (
    "SELECT u.id, u.name, COUNT(*) AS c, SUM(t.x) AS s FROM {t} AS t JOIN {u} AS u ON t.k = u.id GROUP BY u.id, u.name",
    "SELECT u.name, MIN(t.x) AS mn, COUNT(*) AS c FROM {t} AS t JOIN {u} AS u ON t.k = u.id GROUP BY u.id, u.name",
    "SELECT t.k, u.name, COUNT(*) AS c FROM {t} AS t JOIN {u} AS u ON t.k = u.id GROUP BY t.k, u.name",
    "SELECT u.id, u.name, COUNT(t.id) AS c FROM {u} AS u LEFT JOIN {t} AS t ON t.k = u.id GROUP BY u.id, u.name",
    "SELECT t.k, u.name, COUNT(*) AS c FROM {t} AS t LEFT JOIN {u} AS u ON t.k = u.id AND t.x > 0 GROUP BY t.k, u.name",
    "SELECT a.id, a.name, b.id AS bid, b.name AS bn, COUNT(*) AS c FROM {u} AS a JOIN {u} AS b ON a.w = b.w "
    "GROUP BY a.id, a.name, b.id, b.name",
)
# Several rows of the key's table can share a group: full refresh.
_SHARED_ROW_VIEWS = (
    "SELECT u.w, u.name, COUNT(*) AS c FROM {t} AS t JOIN {u} AS u ON t.k = u.id GROUP BY u.w, u.name",
    "SELECT t.k, u.name, COUNT(*) AS c FROM {t} AS t JOIN {u} AS u ON t.k = u.w GROUP BY t.k, u.name",
)
# MySQL/MariaDB: COALESCE keeps the collation (SQLite drops it to BINARY), and
# a NULL-extended member shows the constant's spelling.
_MYSQL_NULL_EXTENDED_VIEW = (
    "SELECT t.k, COALESCE(u.name, 'A') AS n, COUNT(*) AS c FROM {t} AS t LEFT JOIN {u} AS u "
    "ON t.k = u.id AND t.x > 0 GROUP BY t.k, COALESCE(u.name, 'A')"
)


def _fixed_row_tables(t: str, u: str, names: Sequence[str]) -> Dict[str, Callable[[random.Random], Dict[str, str]]]:
    return {
        t: lambda r: {"k": r.choice(("1", "2", "3", "NULL")), "x": str(r.randint(-3, 3))},
        u: lambda r: {"name": r.choice(names), "w": r.choice(("1", "2", "NULL"))},
    }


class TestSqliteGroupKeyRepresentative(_Case):
    def open(self, schema: str) -> _Engine:
        conn = sqlite3.connect(":memory:")
        MaterializedViewManager.configure_sqlite_connection(conn)
        conn.executescript(schema)
        self.addCleanup(conn.close)
        self.engine = _Engine(conn, Dialect.SQLITE)
        return self.engine

    def nocase(self, decl: str = "COLLATE NOCASE", extra: str = "") -> _Engine:
        return self.open(f"CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT {decl}, x INTEGER) STRICT;{extra}")

    def test_sem1_earlier_row_inserted_later(self) -> None:
        self.nocase().register("v", "SELECT g, COUNT(*) AS c, SUM(x) AS s FROM t GROUP BY g")
        self.steps("INSERT INTO t VALUES (7, 'a', 0)", "INSERT INTO t VALUES (4, 'A', 1)")

    def test_f52_update_changes_only_the_spelling(self) -> None:
        self.nocase().register("v", "SELECT g, COUNT(*) AS c FROM t GROUP BY g")
        self.steps(
            "INSERT INTO t VALUES (1, 'b', 0), (2, 'b', 0)",
            "UPDATE t SET g = 'B' WHERE id = 1",
            "UPDATE t SET g = 'b' WHERE id = 1",
        )

    def test_survivor_with_the_stored_spelling_is_not_the_representative(self) -> None:
        self.nocase().register("v", "SELECT g, COUNT(*) AS c FROM t GROUP BY g")
        self.steps(
            "INSERT INTO t VALUES (1, 'a', 0), (2, 'A', 0), (3, 'a', 0)",
            "DELETE FROM t WHERE id = 1",
            "UPDATE t SET id = 9 WHERE id = 2",
        )

    def test_rereads_call_no_function_the_connection_lacks(self) -> None:
        """matview maintains VAR_POP/STDDEV/BIT_OR/EVERY views without those
        functions: the re-read of the representative, here beside MAX(), must
        not call them."""
        eng = self.open("CREATE TABLE t (id INTEGER PRIMARY KEY, g, x INTEGER);")
        views = {
            "v": "SELECT g, MAX(x) AS mx, VAR_POP(x) AS vp, STDDEV_SAMP(x) AS sd, BIT_OR(x) AS bo, "
                 "EVERY(x > 0) AS ev, BOOL_OR(x > 5) AS an, COALESCE(BIT_AND(x), 0) AS ba FROM t GROUP BY g",
            "vu": "SELECT g, MIN(x) AS mn, VAR_SAMP(x) AS vs FROM (SELECT g, x FROM t UNION ALL SELECT g, x FROM t) "
                  "AS q GROUP BY g",
        }
        for name, select_sql in views.items():
            eng.register(name, select_sql, accept=["FLOAT_REASSOCIATION_ALLOWED"])
        eng.views.clear()  # the live statistics need the functions: compare the rest
        for sql in (
            "INSERT INTO t VALUES (2, 1.0, 5)",
            "INSERT INTO t VALUES (1, 1, 7)",
            "INSERT INTO t VALUES (3, 1.0, 9), (4, 2, 1)",
            "UPDATE t SET x = 11 WHERE id = 1",
            "DELETE FROM t WHERE id IN (1, 3)",
        ):
            eng.run(sql)
            eng.conn.commit()
            for name, agg, source in (("v", "MAX", "t"),
                                      ("vu", "MIN", "(SELECT g, x FROM t UNION ALL SELECT g, x FROM t) AS q")):
                got = eng.run(f"SELECT g, {'mx' if agg == 'MAX' else 'mn'} FROM {name}")
                want = eng.run(f"SELECT g, {agg}(x) FROM {source} GROUP BY g")
                self.assertEqual(exact(got), exact(want), f"{name} after {sql}")

    def test_covering_index_decides_the_order(self) -> None:
        self.nocase(extra="CREATE INDEX t_gx ON t (g, x);").register(
            "v", "SELECT g, COUNT(*) AS c, SUM(x) AS s FROM t GROUP BY g"
        )
        self.steps(
            "INSERT INTO t VALUES (1, 'a', 5)",
            "INSERT INTO t VALUES (2, 'A', 3)",
            "UPDATE t SET x = 9 WHERE id = 2",
            "DELETE FROM t WHERE id = 1",
        )

    def test_rowid_move_reorders_the_members(self) -> None:
        """An UPDATE of nothing but the rowid, which the views do not read,
        changes which member their query reads first."""
        eng = self.open("CREATE TABLE t (g TEXT COLLATE NOCASE, k INTEGER) STRICT;"
                        "CREATE TABLE u (k INTEGER) STRICT")
        eng.register("v", "SELECT g, COUNT(*) AS c FROM t GROUP BY g")
        eng.register("vj", "SELECT t.g, COUNT(*) AS c FROM t JOIN u ON t.k = u.k GROUP BY t.g")
        self.steps(
            "INSERT INTO u VALUES (1)",
            "INSERT INTO t (rowid, g, k) VALUES (1, 'a', 1), (2, 'A', 1)",
            "UPDATE t SET rowid = 3 WHERE rowid = 1",
            "UPDATE t SET rowid = 1 WHERE rowid = 3",
        )

    def test_hidden_rowid_move_beside_a_column_named_rowid(self) -> None:
        eng = self.open("CREATE TABLE t (rowid TEXT, g TEXT COLLATE NOCASE) STRICT")
        eng.register("v", "SELECT g, COUNT(*) AS c FROM t GROUP BY g")
        self.steps(
            "INSERT INTO t (_rowid_, rowid, g) VALUES (1, 'x', 'a'), (2, 'y', 'A')",
            "UPDATE t SET _rowid_ = 3 WHERE _rowid_ = 1",
            "UPDATE t SET oid = 1 WHERE oid = 3",
        )

    def test_rowid_move_beside_a_descending_integer_primary_key(self) -> None:
        # INTEGER PRIMARY KEY DESC is not the rowid: the rowid orders the scan.
        eng = self.open("CREATE TABLE t (id INTEGER PRIMARY KEY DESC, g TEXT COLLATE NOCASE) STRICT")
        eng.register("v", "SELECT g, COUNT(*) AS c FROM t GROUP BY g")
        self.steps(
            "INSERT INTO t (_rowid_, id, g) VALUES (1, 10, 'a'), (2, 20, 'A')",
            "UPDATE t SET _rowid_ = 3 WHERE _rowid_ = 1",
            "UPDATE t SET rowid = 1 WHERE rowid = 3",
        )

    def test_expression_index_key_decides_the_order(self) -> None:
        # The view reads neither z nor an indexed plain column but g: the index
        # (g, lower(z)) still orders the members of a group by z.
        self.nocase(extra="ALTER TABLE t ADD COLUMN z TEXT; CREATE INDEX t_gz ON t (g, lower(z));").register(
            "v", "SELECT g, COUNT(g) AS c FROM t GROUP BY g"
        )
        self.steps(
            "INSERT INTO t VALUES (1, 'a', 0, 'm'), (2, 'A', 0, 'n')",
            "UPDATE t SET z = 'z' WHERE id = 1",
            "UPDATE t SET z = 'a' WHERE id = 1",
        )

    def test_reread_does_not_raise_the_sum_overflow(self) -> None:
        """SUM() over int64 limits fails the read of the view, never the write:
        the re-read of the representative (beside MIN) must not evaluate it."""
        eng = self.nocase()
        eng.register("v", "SELECT g, SUM(x) AS s, MIN(id) AS mn FROM t GROUP BY g")
        self.steps("INSERT INTO t VALUES (7, 'a', 9223372036854775807)")
        eng.run("INSERT INTO t VALUES (4, 'A', 1)")
        eng.conn.commit()
        with self.assertRaisesRegex(sqlite3.OperationalError, "integer overflow"):
            eng.run(eng.views["v"])
        eng.run("DELETE FROM t WHERE id = 7")
        eng.conn.commit()
        self.check("overflowing row removed")

    def test_min_max_pick_the_representative_row(self) -> None:
        # SQLite takes bare columns, group keys included, from the extreme row.
        self.nocase().register("v", "SELECT g, MIN(x) AS mn, MAX(x) AS mx, COUNT(*) AS c FROM t GROUP BY g")
        self.steps(
            "INSERT INTO t VALUES (1, 'a', 5)",
            "INSERT INTO t VALUES (2, 'A', 9)",
            "INSERT INTO t VALUES (3, 'a', 1)",
            "UPDATE t SET x = 20 WHERE id = 3",
            "UPDATE t SET x = 0 WHERE id = 3",
            "DELETE FROM t WHERE id = 2",
        )

    def test_distinct(self) -> None:
        self.nocase().register("v", "SELECT DISTINCT g FROM t")
        self.steps("INSERT INTO t VALUES (7, 'a', 0)", "INSERT INTO t VALUES (4, 'A', 1)", "DELETE FROM t WHERE id = 4")

    def test_int_real_zero_and_min_int64_variants(self) -> None:
        self.open("CREATE TABLE t (id INTEGER PRIMARY KEY, g ANY, x INTEGER) STRICT;").register(
            "v", "SELECT g, COUNT(*) AS c FROM t GROUP BY g"
        )
        self.steps(
            "INSERT INTO t VALUES (7, 1.0, 0)",
            "INSERT INTO t VALUES (4, 1, 0)",
            "INSERT INTO t VALUES (9, 0.0, 0)",
            "INSERT INTO t VALUES (8, -0.0, 0)",
            "INSERT INTO t VALUES (6, (-9223372036854775807 - 1), 0)",
            "INSERT INTO t VALUES (5, -9223372036854775808.0, 0)",
            "DELETE FROM t WHERE id = 5",
            "DELETE FROM t WHERE id = 8",
            "UPDATE t SET g = -0.0 WHERE id = 9",
            "DELETE FROM t WHERE id = 4",
        )

    def test_integer_column_min_int64(self) -> None:
        self.open("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, x INTEGER);").register(
            "v", "SELECT g, COUNT(*) AS c FROM t GROUP BY g"
        )
        self.steps(
            "INSERT INTO t VALUES (7, -9223372036854775808.0, 0)",
            "INSERT INTO t VALUES (4, (-9223372036854775807 - 1), 0)",
            "DELETE FROM t WHERE id = 4",
            "INSERT INTO t VALUES (9, (-9223372036854775807 - 1), 0)",
            "DELETE FROM t WHERE id = 7",
        )

    def test_join_key(self) -> None:
        self.open(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, k INTEGER, x INTEGER) STRICT;"
            "CREATE TABLE u (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE) STRICT;"
        ).register("v", "SELECT u.name, COUNT(*) AS c, SUM(t.x) AS s FROM t JOIN u ON t.k = u.id GROUP BY u.name")
        self.steps(
            "INSERT INTO u VALUES (1, 'a'), (2, 'A')",
            "INSERT INTO t VALUES (7, 1, 0)",
            "INSERT INTO t VALUES (4, 2, 1)",
            "UPDATE u SET name = 'a' WHERE id = 2",
            "UPDATE u SET name = 'A' WHERE id = 1",
            "DELETE FROM t WHERE id = 4",
        )

    def fixed_row(self) -> _Engine:
        return self.open(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, k INTEGER, x INTEGER) STRICT;"
            "CREATE TABLE u (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE, w INTEGER) STRICT"
        )

    def test_join_keys_fixed_to_one_row_stay_incremental(self) -> None:
        for view in _FIXED_ROW_VIEWS:
            for seed in range(2):
                with self.subTest(view=view, seed=seed):
                    plan = self.fixed_row().register("v", view.format(t="t", u="u"))
                    self.assertNotEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)
                    self.steps(
                        "INSERT INTO u VALUES (1, 'a', 1), (2, 'A', 1)",
                        "INSERT INTO t VALUES (1, 1, 1), (2, 1, 2), (3, 2, -1)",
                        "UPDATE u SET name = 'A' WHERE id = 1",
                        "UPDATE u SET name = 'a'",
                    )
                    self.engine.run("DELETE FROM t")
                    self.engine.run("DELETE FROM u")
                    self.engine.conn.commit()
                    self.random_dml(seed, 70, _fixed_row_tables("t", "u", _SQLITE_TEXT), ids=4)

    def test_join_keys_shared_by_several_rows_take_the_full_refresh(self) -> None:
        for view in _SHARED_ROW_VIEWS:
            with self.subTest(view=view):
                plan = self.fixed_row().register("v", view.format(t="t", u="u"))
                self.assertEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)
                self.random_dml(1, 40, _fixed_row_tables("t", "u", _SQLITE_TEXT), ids=4)

    @unittest.expectedFailure  # open: TODO.md "PRIMARY KEY collation finer than the column's"
    def test_primary_key_collation_finer_than_the_column(self) -> None:
        eng = self.open(
            "CREATE TABLE t (name TEXT COLLATE NOCASE NOT NULL, w INTEGER, PRIMARY KEY (name COLLATE BINARY)) STRICT"
        )
        eng.register("v", "SELECT name, COUNT(*) AS c FROM t GROUP BY name")
        self.steps("INSERT INTO t VALUES ('a', 1)", "INSERT INTO t VALUES ('A', 1)")

    def test_fixed_row_join_incremental_backfill(self) -> None:
        eng = self.fixed_row()
        rng = random.Random(5)
        eng.run("INSERT INTO u VALUES (1, 'a', 1), (2, 'A', 2), (3, 'b', 1)")
        rows = ", ".join(f"({i}, {rng.randint(1, 3)}, {rng.randint(-9, 9)})" for i in range(1, 31))
        eng.run(f"INSERT INTO t VALUES {rows}")
        eng.conn.commit()
        eng.register("v", _FIXED_ROW_VIEWS[0].format(t="t", u="u"), incremental_backfill=True, batch_size=4)
        self.steps("UPDATE u SET name = 'A' WHERE id = 1", "DELETE FROM t WHERE id % 3 = 0")

    def test_join_remedies_stay_incremental(self) -> None:
        """The remedy the join diagnostic names: a binary grouping collation."""
        eng = self.open(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, k INTEGER, x INTEGER) STRICT;"
            "CREATE TABLE u (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE) STRICT"
        )
        for name, view in (
            ("v", "SELECT u.name, COUNT(*) AS c FROM t JOIN u ON t.k = u.id GROUP BY u.name COLLATE BINARY"),
            ("w", "SELECT u.name COLLATE BINARY AS n, COUNT(*) AS c FROM t JOIN u ON t.k = u.id "
                  "GROUP BY u.name COLLATE BINARY"),
        ):
            self.assertEqual(eng.register(name, view).strategy, MaintenanceStrategy.ALGEBRAIC_DELTA, name)
        self.steps(
            "INSERT INTO u VALUES (1, 'a'), (2, 'A')",
            "INSERT INTO t VALUES (7, 1, 0), (8, 2, 1)",
            "UPDATE u SET name = 'a' WHERE id = 2",
            "UPDATE u SET name = 'A' WHERE id = 1",
            "DELETE FROM t WHERE id = 7",
        )

    def test_random_text_keys(self) -> None:
        def row(rng: random.Random) -> Dict[str, str]:
            return {"g": rng.choice(_SQLITE_TEXT), "h": rng.choice(_SQLITE_TEXT), "x": str(rng.randint(-3, 3))}

        views = (
            "SELECT g, COUNT(*) AS c, SUM(x) AS s FROM t GROUP BY g",
            "SELECT g, h, COUNT(*) AS c FROM t GROUP BY g, h",
            "SELECT g, MIN(x) AS mn, MAX(x) AS mx FROM t GROUP BY g",
            "SELECT g COLLATE RTRIM AS k, COUNT(*) AS c FROM t WHERE x > -2 GROUP BY g COLLATE RTRIM",
            "SELECT DISTINCT g FROM t",
            "SELECT g, COUNT(*) AS c FROM (SELECT g FROM t UNION ALL SELECT g FROM u) AS q GROUP BY g",
            # A grouped key that is not displayed: nothing to re-read.
            "SELECT COUNT(*) AS c, SUM(x) AS s FROM t GROUP BY g",
            "SELECT x, COUNT(*) AS c FROM t GROUP BY x, g",
        )
        for index in ("", "CREATE INDEX t_g ON t (g);", "CREATE INDEX t_gx ON t (g, x);"):
            for seed in range(4):
                with self.subTest(index=index, seed=seed):
                    eng = self.open(
                        "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT COLLATE NOCASE, h TEXT COLLATE RTRIM,"
                        " x INTEGER) STRICT;"
                        "CREATE TABLE u (id INTEGER PRIMARY KEY, g TEXT COLLATE NOCASE, h TEXT, x INTEGER) STRICT;" + index
                    )
                    for i, view in enumerate(views):
                        eng.register(f"v{i}", view)
                    self.random_dml(seed, 60, {"t": row, "u": row})

    def test_incremental_backfill(self) -> None:
        """Chunks merge rows the engine reads before the one that supplied a
        stored representation (a covering index, MIN/MAX picking the row)."""
        rng = random.Random(3)
        for index in ("", "CREATE INDEX t_gx ON t (g, x);"):
            with self.subTest(index=index):
                eng = self.open("CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT COLLATE NOCASE, x INTEGER) STRICT;" + index)
                rows = ", ".join(f"({i}, {rng.choice(_SQLITE_TEXT)}, {rng.randint(-9, 9)})" for i in range(1, 41))
                eng.run(f"INSERT INTO t VALUES {rows}")
                eng.conn.commit()
                for i, view in enumerate(_BACKFILL_VIEWS):
                    eng.register(f"v{i}", view.format(t="t"), incremental_backfill=True, batch_size=3)
                self.steps("DELETE FROM t WHERE id % 3 = 0", "UPDATE t SET x = -x WHERE id % 2 = 0")

    def test_random_numeric_keys(self) -> None:
        def row(rng: random.Random) -> Dict[str, str]:
            return {"g": rng.choice(_SQLITE_NUMBERS), "n": rng.choice(_SQLITE_NUMBERS[-4:]), "x": str(rng.randint(-3, 3))}

        views = (
            "SELECT g, COUNT(*) AS c FROM t GROUP BY g",
            "SELECT g, n, COUNT(*) AS c, SUM(x) AS s FROM t GROUP BY g, n",
            "SELECT DISTINCT g FROM t",
            "SELECT n, COUNT(*) AS c FROM t WHERE x > -2 GROUP BY n",
        )
        for index in ("", "CREATE INDEX t_g ON t (g);"):
            for seed in range(4):
                with self.subTest(index=index, seed=seed):
                    eng = self.open("CREATE TABLE t (id INTEGER PRIMARY KEY, g, n INTEGER, x INTEGER);" + index)
                    for i, view in enumerate(views):
                        eng.register(f"v{i}", view, accept=["FLOAT_REASSOCIATION_ALLOWED"])
                    self.random_dml(seed, 60, {"t": row})


# ---------------------------------------------------------------------------
# PostgreSQL
# ---------------------------------------------------------------------------


@unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN not set (native PostgreSQL only)")
class TestPostgresGroupKeyRepresentative(_Case):
    TABLES = ("fxkr_t", "fxkr_u")

    def open(self, *ddl: str) -> _Engine:
        import psycopg2
        import psycopg2.extras

        conn = psycopg2.connect(os.environ["POSTGRES_DSN"])
        psycopg2.extras.register_default_json(conn, loads=lambda s: s)
        psycopg2.extras.register_default_jsonb(conn, loads=lambda s: s)
        self.engine = eng = _Engine(conn, Dialect.POSTGRES)
        self.addCleanup(conn.close)
        self._drop(eng)
        self.addCleanup(self._drop, eng)
        for sql in ddl:
            eng.run(sql)
        conn.commit()
        return eng

    def _drop(self, eng: Optional[_Engine] = None) -> None:
        eng = eng or self.engine
        eng.conn.rollback()
        for name in list(eng.views):
            eng.mgr.drop_view(name)
        eng.views.clear()
        for table in self.TABLES:
            eng.run(f"DROP TABLE IF EXISTS {table} CASCADE")
        eng.run("DROP DOMAIN IF EXISTS fxkr_dom CASCADE")
        eng.conn.commit()

    def keyed(self, key_type: str) -> _Engine:
        return self.open(
            f"CREATE TABLE fxkr_t (id int PRIMARY KEY, k {key_type}, x int)",
            "CREATE TABLE fxkr_u (id int PRIMARY KEY, w int)",
        )

    def _f2(self, key_type: str, first: str, second: str) -> None:
        eng = self.keyed(key_type)
        eng.register("fxkr_g", "SELECT k, COUNT(*) AS c FROM fxkr_t GROUP BY k")
        eng.register("fxkr_d", "SELECT DISTINCT k FROM fxkr_t")
        eng.register("fxkr_nn", "SELECT k, COUNT(*) AS c, SUM(x) AS s FROM fxkr_t WHERE k IS NOT NULL GROUP BY k")
        eng.register("fxkr_j", "SELECT t.k, COUNT(*) AS c FROM fxkr_t AS t JOIN fxkr_u AS u ON t.x = u.w GROUP BY t.k")
        self.steps(
            "INSERT INTO fxkr_u VALUES (1, 1)",
            f"INSERT INTO fxkr_t VALUES (1, {first}, 1)",
            f"INSERT INTO fxkr_t VALUES (2, {second}, 1)",
            "DELETE FROM fxkr_t WHERE id = 1",
            f"INSERT INTO fxkr_t VALUES (1, {first}, 1)",
            f"UPDATE fxkr_t SET k = {first} WHERE id = 2",
            f"UPDATE fxkr_t SET k = {second} WHERE id = 2",
            "DELETE FROM fxkr_t WHERE id = 2",
        )

    def test_f2_float8_signed_zero(self) -> None:
        self._f2("float8", "'-0'", "0")

    def test_f2_float4_signed_zero(self) -> None:
        self._f2("real", "'-0'", "0")

    def test_f2_jsonb_numeric_scale(self) -> None:
        self._f2("jsonb", """'{"a":1.0}'""", """'{"a":1}'""")

    def test_f2_schema_qualified_numeric_in_an_offline_plan(self) -> None:
        """An offline plan keeps the declared spelling (introspection reports
        plain ``numeric``): equal values of different scale are re-read."""
        schema = "CREATE TABLE fxkr_t (id int PRIMARY KEY, k pg_catalog.numeric, n pg_catalog.numeric[])"
        eng = self.open(schema)
        views = {"fxkr_off": "SELECT k, COUNT(*) AS c FROM fxkr_t GROUP BY k",
                 "fxkr_offa": "SELECT n, COUNT(*) AS c FROM fxkr_t GROUP BY n"}
        for name, query in views.items():
            plan = generate_materialized_view(schema + ";", f"CREATE VIEW {name} AS {query}",
                                              dialect="postgres", ignore_limitations=True)
            eng.run(plan.render_sql_script())
            eng.conn.commit()
            self.addCleanup(self._run_committed, eng, plan.drop_statements())
        for step in ("INSERT INTO fxkr_t VALUES (1, 1.0, '{1.0}')",
                     "INSERT INTO fxkr_t VALUES (2, 1.00, '{1.00}')",
                     "DELETE FROM fxkr_t WHERE id = 1"):
            eng.run(step)
            eng.conn.commit()
            cur = eng.conn.cursor()
            for name, query in views.items():
                cur.execute(f"SELECT CAST(q.* AS text) FROM ({query}) AS q")
                live = cur.fetchall()
                cur.execute(f"SELECT CAST(q.* AS text) FROM {name} AS q")
                self.assertEqual(cur.fetchall(), live, f"{name} after {step}")
            eng.conn.commit()

    @staticmethod
    def _run_committed(eng: _Engine, statements) -> None:
        eng.conn.rollback()
        for sql in statements:
            eng.run(sql)
        eng.conn.commit()

    def test_f2_float_array(self) -> None:
        self._f2("float8[]", "'{-0,1}'", "'{0,1}'")

    def test_f2_jsonb_array(self) -> None:
        self._f2("jsonb[]", """ARRAY['1.0'::jsonb]""", """ARRAY['1'::jsonb]""")

    def test_f2_domain_over_float(self) -> None:
        eng = self.open_with_domain()
        eng.register("fxkr_g", "SELECT k, COUNT(*) AS c FROM fxkr_t GROUP BY k")
        self.steps(
            "INSERT INTO fxkr_t VALUES (1, '-0', 1)",
            "INSERT INTO fxkr_t VALUES (2, 0, 1)",
            "DELETE FROM fxkr_t WHERE id = 1",
        )

    def open_with_domain(self) -> _Engine:
        eng = self.open()
        eng.run("CREATE DOMAIN fxkr_dom AS float8")
        eng.run("CREATE TABLE fxkr_t (id int PRIMARY KEY, k fxkr_dom, x int)")
        eng.conn.commit()
        return eng

    def test_f2_expression_keys(self) -> None:
        eng = self.open("CREATE TABLE fxkr_t (id int PRIMARY KEY, f float8, j jsonb)")
        eng.register("fxkr_neg", "SELECT -f AS k, COUNT(*) AS c FROM fxkr_t GROUP BY -f")
        # CAST: the uncast arrow expression is mistyped at registration (TODO.md).
        eng.register("fxkr_get", "SELECT CAST(j -> 'a' AS jsonb) AS k, COUNT(*) AS c FROM fxkr_t GROUP BY CAST(j -> 'a' AS jsonb)")
        self.steps(
            """INSERT INTO fxkr_t VALUES (1, '-0', '{"a":1.0}')""",
            """INSERT INTO fxkr_t VALUES (2, 0, '{"a":1}')""",
            "DELETE FROM fxkr_t WHERE id = 1",
        )


# ---------------------------------------------------------------------------
# MySQL / MariaDB
# ---------------------------------------------------------------------------

_MYSQL_TEXT = ("'a'", "'A'", "'b'", "'B'", "'a '", "'á'", "NULL")


@unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN not set (native MySQL/MariaDB only)")
class TestMysqlGroupKeyRepresentative(_Case):
    def test_rereads_use_the_engine_spelling_of_the_aggregates(self) -> None:
        """TOTAL, FILTER, BOOL_AND and EVERY are not MySQL: the re-read of the
        representative runs the same lowering as the population."""
        eng = self.open()
        # NO PAD: the group-scoped re-read, not the full refresh.
        ci = "utf8mb4_uca1400_nopad_ai_ci" if self.mariadb else "utf8mb4_0900_ai_ci"
        eng.run(f"CREATE TABLE gkr_ag (id INT PRIMARY KEY, g VARCHAR(8) COLLATE {ci}, x INT)")
        eng.conn.commit()
        plan = eng.register(
            "gkr_ag_v",
            "SELECT g, MAX(x) AS mx, TOTAL(x) AS tx, COUNT(*) FILTER (WHERE x > 0) AS cf, "
            "BOOL_AND(x > 0) AS ba, EVERY(x > 1) AS ev, BIT_OR(x) AS bo FROM gkr_ag GROUP BY g",
        )
        self.assertEqual(plan.strategy, MaintenanceStrategy.ALGEBRAIC_DELTA)
        eng.views["gkr_ag_v"] = "SELECT g, MAX(x) AS mx FROM gkr_ag GROUP BY g"
        for sql in (
            "INSERT INTO gkr_ag VALUES (7, 'a', 1)",
            "INSERT INTO gkr_ag VALUES (4, 'A', 2)",
            "UPDATE gkr_ag SET x = 5 WHERE id = 7",
            "DELETE FROM gkr_ag WHERE id = 4",
        ):
            eng.run(sql)
            eng.conn.commit()
            got = eng.run("SELECT g, mx FROM gkr_ag_v")
            self.assertEqual(exact(got), exact(eng.run(eng.views["gkr_ag_v"])), sql)
            eng.conn.rollback()

    TABLES = ("fxkr_t", "fxkr_u", "gkr_ag")

    def open(self, *ddl: str) -> _Engine:
        if getattr(self, "engine", None) is not None:  # a failed subtest left its views
            self._drop()
        conn = self._connect()
        self.engine = eng = _Engine(conn, Dialect.MYSQL)
        self.mariadb = "mariadb" in str(eng.run("SELECT VERSION()")[0][0]).lower()
        self._drop(eng)
        self.addCleanup(self._drop, eng)
        for sql in ddl:
            if sql.startswith("CREATE TABLE"):
                # Fixed statistics: a background recalculation changes the plan, and
                # with it the representative the live view shows, without a write
                # (TODO.md "execution-dependent representatives").
                sql += " STATS_AUTO_RECALC=0"
            eng.run(sql.replace("{ci}", "utf8mb4_uca1400_ai_ci" if self.mariadb else "utf8mb4_0900_ai_ci"))
        conn.commit()
        return eng

    def _connect(self) -> Any:
        import pymysql

        parsed = urlparse(os.environ["MYSQL_DSN"])
        conn = pymysql.connect(
            host=parsed.hostname or "127.0.0.1", port=parsed.port or 3306, user=parsed.username or "root",
            password=parsed.password or "", database=parsed.path.lstrip("/") or None, charset="utf8mb4",
            autocommit=False,
        )
        self.addCleanup(conn.close)
        return conn

    def _drop(self, eng: Optional[_Engine] = None) -> None:
        eng = eng or self.engine
        eng.conn.rollback()
        for name in list(eng.views):
            eng.mgr.drop_view(name)
        eng.views.clear()
        for table in self.TABLES:
            eng.run(f"DROP TABLE IF EXISTS {table}")
        eng.conn.commit()

    def ci(self, collation: str = "{ci}", extra: str = "") -> _Engine:
        return self.open(
            f"CREATE TABLE fxkr_t (id INT PRIMARY KEY, g VARCHAR(20) CHARACTER SET utf8mb4 COLLATE {collation},"
            f" x INT{extra}) ENGINE=InnoDB"
        )

    def test_f52_update_changes_only_the_spelling(self) -> None:
        for collation in ("{ci}", "utf8mb4_general_ci"):
            with self.subTest(collation=collation):
                self.ci(collation).register("fxkr_v", "SELECT g, COUNT(*) AS c FROM fxkr_t GROUP BY g")
                self.steps(
                    "INSERT INTO fxkr_t VALUES (1, 'b@y.com', 0), (2, 'b@y.com', 0)",
                    "UPDATE fxkr_t SET g = 'B@Y.COM' WHERE id = 1",
                    "UPDATE fxkr_t SET g = UPPER(g)",
                    "UPDATE fxkr_t SET g = 'b@y.com' WHERE id = 2",
                )
                self._drop()

    def test_earlier_row_inserted_later_and_survivors(self) -> None:
        eng = self.ci()
        eng.register("fxkr_v", "SELECT g, COUNT(*) AS c, SUM(x) AS s, MAX(x) AS mx FROM fxkr_t GROUP BY g")
        eng.register("fxkr_d", "SELECT DISTINCT g FROM fxkr_t")
        self.steps(
            "INSERT INTO fxkr_t VALUES (7, 'a', 0)",
            "INSERT INTO fxkr_t VALUES (4, 'A', 1)",
            "INSERT INTO fxkr_t VALUES (9, 'A', 2)",
            "DELETE FROM fxkr_t WHERE id = 4",
            "UPDATE fxkr_t SET id = 12 WHERE id = 7",
        )

    def test_covering_index_decides_the_order(self) -> None:
        self.ci(extra=", KEY fxkr_gx (g, x)").register(
            "fxkr_v", "SELECT g, COUNT(*) AS c, SUM(x) AS s FROM fxkr_t GROUP BY g"
        )
        self.steps(
            "INSERT INTO fxkr_t VALUES (1, 'a', 5)",
            "INSERT INTO fxkr_t VALUES (2, 'A', 3)",
            "UPDATE fxkr_t SET x = 9 WHERE id = 2",
            "DELETE FROM fxkr_t WHERE id = 1",
        )

    def test_float_signed_zero(self) -> None:
        eng = self.open("CREATE TABLE fxkr_t (id INT PRIMARY KEY, g DOUBLE, x INT) ENGINE=InnoDB")
        eng.register("fxkr_v", "SELECT g, COUNT(*) AS c FROM fxkr_t GROUP BY g")
        self.steps(
            "INSERT INTO fxkr_t VALUES (7, 0e0, 0)",
            "INSERT INTO fxkr_t VALUES (4, -0e0, 1)",
            "INSERT INTO fxkr_t VALUES (9, -0e0, 1)",
            "DELETE FROM fxkr_t WHERE id = 4",
            "UPDATE fxkr_t SET g = 0e0 WHERE id = 9",
        )

    def _f19(self, h_collation: str) -> None:
        eng = self.open(
            f"CREATE TABLE fxkr_t (id INT PRIMARY KEY, g INT, h VARCHAR(8) CHARACTER SET utf8mb4 COLLATE {h_collation})",
            "CREATE TABLE fxkr_u (id INT PRIMARY KEY, a INT, w INT, k VARCHAR(8) CHARACTER SET utf8mb4 "
            f"COLLATE {h_collation})",
        )
        eng.register(
            "fxkr_v",
            "SELECT LENGTH(t.h) AS k0, u.w AS k1, COUNT(*) AS c FROM fxkr_t AS t "
            "LEFT JOIN fxkr_u AS u ON t.g = u.a AND t.h = u.k GROUP BY LENGTH(t.h), u.w",
        )
        self.steps(
            "INSERT INTO fxkr_t VALUES (3, 1, 'a ')",
            "INSERT INTO fxkr_u VALUES (5, 1, 0, 'a ')",
            "INSERT INTO fxkr_t VALUES (2, 1, 'a')",
            "DELETE FROM fxkr_t WHERE id = 2",
            "INSERT INTO fxkr_t VALUES (4, 1, 'a  ')",
            "UPDATE fxkr_u SET k = 'a' WHERE id = 5",
            "DELETE FROM fxkr_u WHERE id = 5",
        )

    def test_f19_pad_space_join_keys(self) -> None:
        for collation in ("{ci}", "utf8mb4_bin", "utf8mb4_general_ci"):
            with self.subTest(collation=collation):
                self._f19(collation)
                self._drop()

    def test_join_key(self) -> None:
        eng = self.open(
            "CREATE TABLE fxkr_t (id INT PRIMARY KEY, k INT, x INT) ENGINE=InnoDB",
            "CREATE TABLE fxkr_u (id INT PRIMARY KEY, g VARCHAR(20) CHARACTER SET utf8mb4 COLLATE {ci}) ENGINE=InnoDB",
        )
        eng.register(
            "fxkr_v", "SELECT u.g, COUNT(*) AS c, SUM(t.x) AS s FROM fxkr_t AS t JOIN fxkr_u AS u ON t.k = u.id GROUP BY u.g"
        )
        self.steps(
            "INSERT INTO fxkr_u VALUES (1, 'a'), (2, 'A')",
            "INSERT INTO fxkr_t VALUES (7, 1, 0)",
            "INSERT INTO fxkr_t VALUES (4, 2, 1)",
            "UPDATE fxkr_u SET g = 'a' WHERE id = 2",
            "UPDATE fxkr_u SET g = 'A' WHERE id = 1",
            "DELETE FROM fxkr_t WHERE id = 4",
        )

    def fixed_row(self) -> _Engine:
        return self.open(
            "CREATE TABLE fxkr_t (id INT PRIMARY KEY, k INT, x INT) ENGINE=InnoDB",
            "CREATE TABLE fxkr_u (id INT PRIMARY KEY, name VARCHAR(8) CHARACTER SET utf8mb4 COLLATE {ci}, w INT)"
            " ENGINE=InnoDB",
        )

    def test_join_keys_fixed_to_one_row_stay_incremental(self) -> None:
        for view in _FIXED_ROW_VIEWS:
            with self.subTest(view=view):
                plan = self.fixed_row().register("fxkr_v", view.format(t="fxkr_t", u="fxkr_u"))
                self.assertNotEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)
                self.steps(
                    "INSERT INTO fxkr_u VALUES (1, 'a', 1), (2, 'A', 1)",
                    "INSERT INTO fxkr_t VALUES (1, 1, 1), (2, 1, 2), (3, 2, -1)",
                    "UPDATE fxkr_u SET name = 'A' WHERE id = 1",
                    "UPDATE fxkr_u SET name = 'a'",
                )
                self.engine.run("DELETE FROM fxkr_t")
                self.engine.run("DELETE FROM fxkr_u")
                self.engine.conn.commit()
                self.random_dml(1, 50, _fixed_row_tables("fxkr_t", "fxkr_u", _MYSQL_TEXT), ids=4)
                self._drop()

    def test_join_keys_shared_by_several_rows_take_the_full_refresh(self) -> None:
        for view in (*_SHARED_ROW_VIEWS, _MYSQL_NULL_EXTENDED_VIEW):
            with self.subTest(view=view):
                plan = self.fixed_row().register("fxkr_v", view.format(t="fxkr_t", u="fxkr_u"))
                self.assertEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC)
                self._drop()

    def test_fixed_row_join_concurrent_rename_and_insert(self) -> None:
        """Two connections, both orders: one respells the key's row while the
        other adds a member of its group, each before the other commits."""
        rename = "UPDATE fxkr_u SET name = 'A' WHERE id = 1"
        insert = "INSERT INTO fxkr_t VALUES (9, 1, 5)"
        for view in (_FIXED_ROW_VIEWS[0], _FIXED_ROW_VIEWS[3]):  # algebraic, group-scoped
            for first, second in ((rename, insert), (insert, rename)):
                with self.subTest(view=view, first=first):
                    eng = self.fixed_row()
                    eng.register("fxkr_v", view.format(t="fxkr_t", u="fxkr_u"))
                    eng.run("INSERT INTO fxkr_u VALUES (1, 'a', 1)")
                    eng.run("INSERT INTO fxkr_t VALUES (1, 1, 1)")
                    eng.conn.commit()
                    self._interleave(first, second)
                    self.check(f"{first} || {second}")
                    self._drop()

    def _interleave(self, first: str, second: str) -> None:
        """``second`` starts on its own connection while ``first`` is open on
        another, both with a snapshot taken before either wrote."""
        import pymysql

        a, b = self._connect(), self._connect()
        errors: List[BaseException] = []

        def run(conn: Any, sql: str) -> None:
            with conn.cursor() as cur:
                cur.execute(sql)

        def other() -> None:
            try:
                try:
                    run(b, second)
                except pymysql.err.OperationalError as exc:
                    # MariaDB snapshot isolation: the group's stored row changed
                    # after this transaction's snapshot; a client retries.
                    if not (self.mariadb and exc.args[0] == 1020):
                        raise
                    b.rollback()
                    run(b, second)
                b.commit()
            except BaseException as exc:  # reported by the caller
                errors.append(exc)

        for conn in (a, b):
            run(conn, "SELECT COUNT(*) FROM fxkr_t")
        run(a, first)
        thread = threading.Thread(target=other)
        thread.start()
        thread.join(0.5)  # until it finishes, or it waits for the first one's locks
        a.commit()
        thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    def test_join_remedies_stay_incremental(self) -> None:
        """The remedies the join diagnostic names: selecting and grouping by a
        binary collation, and ``+ 0e0`` for a signed zero."""
        eng = self.open(
            "CREATE TABLE fxkr_t (id INT PRIMARY KEY, k INT, x INT) ENGINE=InnoDB",
            "CREATE TABLE fxkr_u (id INT PRIMARY KEY, g VARCHAR(20) CHARACTER SET utf8mb4 COLLATE {ci},"
            " f DOUBLE) ENGINE=InnoDB",
        )
        binary = "utf8mb4_nopad_bin" if self.mariadb else "utf8mb4_0900_bin"
        for name, view in (
            ("fxkr_w", f"SELECT u.g COLLATE {binary} AS n, COUNT(*) AS c FROM fxkr_t AS t JOIN fxkr_u AS u "
                       f"ON t.k = u.id GROUP BY u.g COLLATE {binary}"),
            ("fxkr_z", "SELECT u.f + 0e0 AS f, COUNT(*) AS c FROM fxkr_t AS t JOIN fxkr_u AS u ON t.k = u.id "
                       "GROUP BY u.f + 0e0"),
        ):
            self.assertEqual(eng.register(name, view).strategy, MaintenanceStrategy.ALGEBRAIC_DELTA, name)
        self.steps(
            "INSERT INTO fxkr_u VALUES (1, 'a', -0e0), (2, 'A', 0e0)",
            "INSERT INTO fxkr_t VALUES (7, 1, 0), (8, 2, 1)",
            "UPDATE fxkr_u SET g = 'a', f = 0e0 WHERE id = 2",
            "UPDATE fxkr_u SET g = 'A', f = -0e0 WHERE id = 1",
            "DELETE FROM fxkr_t WHERE id = 7",
        )

    _LOOSE_SCAN_VIEWS = (
        "SELECT g, MAX(x) AS mx FROM fxkr_t GROUP BY g",
        "SELECT g, MIN(x) AS mn, MAX(x) AS mx FROM fxkr_t WHERE x > -2 GROUP BY g",
        "SELECT LOWER(g) AS k, MAX(x) AS mx FROM fxkr_t GROUP BY LOWER(g)",
        "SELECT g, y, MAX(x) AS mx FROM fxkr_t GROUP BY g, y",
    )
    _COVERING = ", KEY fxkr_gx (g, x)"

    def test_access_paths_that_read_another_member(self) -> None:
        """With a covering index MAX() views read a member (loose index scan)
        that a query restricted to the group would not."""
        self._access_paths(self._LOOSE_SCAN_VIEWS, "")
        self._drop()
        if not self.mariadb:  # MariaDB: see the next-but-one test
            self._access_paths(self._LOOSE_SCAN_VIEWS, self._COVERING)

    @unittest.expectedFailure  # open: TODO.md "execution-dependent representatives"
    def test_sorting_aggregates_show_a_sort_dependent_member(self) -> None:
        """A DISTINCT or ordered aggregate sorts the whole source: which of two
        equal spellings comes first then depends on rows of other groups."""
        self._access_paths((
            "SELECT g, COUNT(DISTINCT y) AS cd FROM fxkr_t GROUP BY g",
            "SELECT g, GROUP_CONCAT(x ORDER BY x) AS xs FROM fxkr_t GROUP BY g",
        ), "")

    @unittest.expectedFailure  # open: TODO.md "execution-dependent representatives"
    def test_new_statistics_change_the_live_member_without_a_write(self) -> None:
        """New statistics switch the live view to a loose index scan, which
        reads another member: no trigger fires."""
        eng = self.ci(extra=f", y INT{self._COVERING}")
        if self.mariadb:
            self.skipTest("MySQL only")
        self._load(eng)

        def plan() -> str:
            return str(eng.run("EXPLAIN FORMAT=TREE " + self._LOOSE_SCAN_VIEWS[0])).lower()

        eng.register("fxkr_v0", self._LOOSE_SCAN_VIEWS[0])
        before = plan()
        self.check("registration")
        eng.run("ANALYZE TABLE fxkr_t")
        eng.conn.commit()
        if "skip scan" in before or "skip scan" not in plan():
            self.skipTest("this server did not switch to a loose index scan")
        self.check("ANALYZE TABLE")

    def test_mariadb_loose_scan_inside_triggers_is_still_open(self) -> None:
        """Known defect (TODO.md "execution-dependent representatives"): inside a
        trigger MariaDB can read another member than the same query at top level.
        Fails when that stops reproducing, so the entry gets revisited."""
        self.ci()
        if not self.mariadb:
            self.skipTest("MariaDB only")
        self._drop()
        with self.assertRaises(AssertionError):
            self._access_paths(self._LOOSE_SCAN_VIEWS, self._COVERING)

    @staticmethod
    def _random_row(rng: random.Random) -> Dict[str, str]:
        return {"g": rng.choice(_MYSQL_TEXT), "x": str(rng.randint(-3, 3)), "y": str(rng.randint(0, 2))}

    def _load(self, eng: _Engine) -> None:
        rng = random.Random(11)
        rows = ", ".join(f"({i}, {', '.join(self._random_row(rng).values())})" for i in range(101, 161))
        eng.run(f"INSERT INTO fxkr_t VALUES {rows}")
        eng.conn.commit()

    def _access_paths(self, views: Sequence[str], index: str) -> None:
        eng = self.open(
            "CREATE TABLE fxkr_t (id INT PRIMARY KEY, g VARCHAR(20) CHARACTER SET utf8mb4 COLLATE {ci},"
            f" x INT, y INT{index}) ENGINE=InnoDB"
        )
        self._load(eng)
        eng.run("ANALYZE TABLE fxkr_t")  # statistics of the loaded table, then fixed
        eng.conn.commit()
        for i, view in enumerate(views):
            eng.register(f"fxkr_v{i}", view)
        self.check("registration")
        self.random_dml(11, 30, {"fxkr_t": self._random_row})
        for i in range(101, 161, 4):
            self.steps(f"DELETE FROM fxkr_t WHERE id = {i}")

    def test_incremental_backfill(self) -> None:
        for index in ("", ", KEY fxkr_gx (g, x)"):
            with self.subTest(index=index):
                eng = self.ci(extra=index)
                rng = random.Random(3)
                rows = ", ".join(f"({i}, {rng.choice(_MYSQL_TEXT)}, {rng.randint(-9, 9)})" for i in range(1, 31))
                eng.run(f"INSERT INTO fxkr_t VALUES {rows}")
                eng.run("ANALYZE TABLE fxkr_t")
                eng.conn.commit()
                for i, view in enumerate(_BACKFILL_VIEWS):
                    eng.register(f"fxkr_v{i}", view.format(t="fxkr_t"), incremental_backfill=True, batch_size=4)
                self.steps("DELETE FROM fxkr_t WHERE id % 3 = 0", "UPDATE fxkr_t SET x = -x WHERE id % 2 = 0")
                self._drop()

    def test_random_text_keys(self) -> None:
        def row(rng: random.Random) -> Dict[str, str]:
            return {"g": rng.choice(_MYSQL_TEXT), "x": str(rng.randint(-3, 3))}

        views = (
            "SELECT g, COUNT(*) AS c, SUM(x) AS s FROM fxkr_t GROUP BY g",
            "SELECT g, MIN(x) AS mn, MAX(x) AS mx FROM fxkr_t WHERE x > -2 GROUP BY g",
            "SELECT DISTINCT g FROM fxkr_t",
            "SELECT g, COUNT(*) AS c FROM (SELECT g FROM fxkr_t UNION ALL SELECT g FROM fxkr_u) AS q GROUP BY g",
            # A grouped key that is not displayed: nothing to re-read.
            "SELECT x, COUNT(*) AS c FROM fxkr_t GROUP BY x, g",
        )
        for index in ("", ", KEY fxkr_g (g)", ", KEY fxkr_gx (g, x)"):
            for seed in range(2):
                with self.subTest(index=index, seed=seed):
                    eng = self.open(
                        *(
                            f"CREATE TABLE {name} (id INT PRIMARY KEY, g VARCHAR(20) CHARACTER SET utf8mb4 COLLATE "
                            f"{{ci}}, x INT{index if name == 'fxkr_t' else ''}) ENGINE=InnoDB"
                            for name in self.TABLES
                        )
                    )
                    for i, view in enumerate(views):
                        eng.register(f"fxkr_v{i}", view)
                    self.random_dml(seed, 50, {name: row for name in self.TABLES})
                    self._drop()


if __name__ == "__main__":
    unittest.main()

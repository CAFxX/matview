"""MariaDB 11.8 and 12.3: the fresh refresh of views with subquery predicates.

MariaDB keeps a trigger statement parsed once, and with it state of its subquery
predicates from earlier executions, so a full refresh in a trigger answers some
predicates (every ALL, an IN or ANY that is no plain filter term) from an earlier
firing. On the series that re-prepare a statement when a table it uses changes
definition (MDEV-5816), matview reads the original query into a temporary table
created afresh at every firing (`matview.dialects.mysql.MARIADB_FRESH_REFRESH_SERIES`).

Differential oracle: the original SELECT on the same native state, compared
exactly (row multiplicity included) after every step. Covered here, natively:
every admitted position of the shape grammar (`_FRESH_POSITIONS`, sampled around
every quantifier, NOT count, left side and tie), the views the shape rule refuses
on every other series, the operator bindings the NULL guard could not rewrite;
single and multi-row writes, commits and rollbacks; concurrent writers on
independent connections under READ COMMITTED and REPEATABLE READ; a firing that
fails half way; several views on one table and a view over a view; binlog in
STATEMENT, MIXED and ROW format (only where the server logs: the CI servers run
with --skip-log-bin); and the registration refusal for an account that cannot
create temporary tables.
"""

from __future__ import annotations

import os
import random
import re
import threading
import unittest
import urllib.parse
import uuid
import warnings
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Set, Tuple
from unittest import mock

import matview.dialects.mysql as mysql_dialect
from matview_sync import Dialect, MaterializedViewManager, UnsupportedMaterializedViewError, parse_engine_version
from test_avg_concurrent_maintenance import _session_id, _wait_until_lock_waiting
from test_query_ast_materialization import (
    _FIXED_LEFT_SIDE_CASES,
    _FIXED_LEFT_SIDE_STEPS,
    _FRESH_POSITIONS,
    _QUANTIFIED_MARIADB,
    _QUANTIFIED_TABLES,
    _mysql_connect,
    _quantified_grammar,
    _shape_admits,
)

_SEED = (
    "INSERT INTO x VALUES (1, 1, 2), (2, 2, 2), (3, NULL, 1), (4, 2, 3), (5, 3, 2)",
    "INSERT INTO u VALUES (1, 3, 1), (2, 4, 2), (3, 2, 2)",
    "INSERT INTO v VALUES (1, 1, 1), (2, 5, 1)",
)
# Views the server binds differently from the parser, or nests deeper than the NULL guard rewrites (refused on
# 10.11): the fresh refresh runs their text as the live view does.
_BINDINGS = tuple(
    f"SELECT x.id, {item} AS f FROM x"
    for item in (
        "x.w BETWEEN 0 AND 3 IN (SELECT v.g FROM v)", "x.w LIKE '1' NOT IN (SELECT v.g FROM v)",
        "x.w = x.id < ALL (SELECT v.g FROM v)", "x.w <=> x.id >= ANY (SELECT v.g FROM v)",
        "x.w = x.id IN (SELECT v.g FROM v)",
        "x.w IN (SELECT x.w IN (SELECT x.w IN (SELECT v.g FROM v) FROM v) FROM v)",
    )
)


def _fresh_views() -> List[str]:
    """Every view of the shape grammar's admitted positions that takes the fresh path, sampled (seeded) to two
    per position, spread over the quantifiers, NOT counts and left sides; the views of `_QUANTIFIED_MARIADB` the
    fresh refresh admits (the shape rule's refusals, the server's wrong answers included); and `_BINDINGS`. (The views the shape
    rule measured diverging, `_FIXED_LEFT_SIDE_CASES`, are maintained by the fresh refresh in
    `test_native_mariadb_fixed_left_sides_diverge_only_where_refused`.)"""
    rng = random.Random(20261216)
    by_position: Dict[str, List[str]] = {}
    for position, view, left, quantifier, nots in _quantified_grammar():
        if position in _FRESH_POSITIONS and not _shape_admits(position, left, quantifier, nots):
            by_position.setdefault(position, []).append(view)
    sampled = [view for position in sorted(by_position) for view in rng.sample(by_position[position], 2)]
    quantified = []
    for case in _QUANTIFIED_MARIADB:
        try:
            mysql_dialect.refuse_stale_quantified_comparisons(case.view, mariadb=True, fresh_refresh=True)
        except UnsupportedMaterializedViewError:
            continue
        quantified.append(case.view)
    return [*sampled, *quantified, *_BINDINGS]


def _server_has_fresh_refresh() -> bool:
    if not os.environ.get("MYSQL_DSN"):
        return False
    conn = _mysql_connect()
    try:
        version = parse_engine_version(conn.get_server_info(), default_dialect="mysql")
    finally:
        conn.close()
    return version.subdialect.value == "mariadb" and mysql_dialect.mariadb_fresh_refresh_series(version.version)


def _connect_as(database: str, user: str) -> Any:
    """A connection of ``user`` (password ``pw``) to the server of MYSQL_DSN."""
    import pymysql

    parsed = urllib.parse.urlparse(os.environ["MYSQL_DSN"])
    return pymysql.connect(
        host=parsed.hostname or "127.0.0.1", port=parsed.port or 3306, user=user, password="pw", database=database,
        autocommit=False,
    )


def _rows(cur: Any, query: str) -> List[str]:
    cur.execute(query)
    return sorted(map(repr, cur.fetchall()))


@unittest.skipUnless(_server_has_fresh_refresh(), "MYSQL_DSN is not a MariaDB 11.8 or 12.3 server")
class MariaDBFreshRefreshTests(unittest.TestCase):
    @contextmanager
    def _database(self) -> Iterator[Tuple[str, Any]]:
        """A database with the quantified tables seeded, and a connection to it."""
        database = f"matview_fresh_{uuid.uuid4().hex[:8]}"
        admin = _mysql_connect()
        admin.cursor().execute(f"CREATE DATABASE {database}")
        conn = _mysql_connect(database)
        try:
            cur = conn.cursor()
            for statement in (*_QUANTIFIED_TABLES, *_SEED):
                cur.execute(statement)
            conn.commit()
            yield database, conn
        finally:
            conn.close()
            admin.cursor().execute(f"DROP DATABASE {database}")
            admin.close()

    @staticmethod
    def _register(conn: Any, views: Dict[str, str]) -> None:
        """Registers each ``name -> query`` and checks that it takes the fresh refresh."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            manager = MaterializedViewManager(conn, ignore_limitations=True)
            for name, query in views.items():
                plan = manager.register_view(f"CREATE VIEW {name} AS {query}")
                assert plan.trigger_temporary_tables, f"{query}: not the fresh refresh"
        conn.commit()

    def _assert_equal_live(self, cur: Any, views: Dict[str, str], after: Any) -> Set[Tuple[str, str]]:
        answers: Set[Tuple[str, str]] = set()
        for name, query in views.items():
            live = _rows(cur, query)
            self.assertEqual(_rows(cur, f"SELECT * FROM {name}"), live, f"{query}\nafter {after}")
            answers.add((name, str(live)))
        return answers

    def test_native_mariadb_fresh_refresh_equals_the_live_view(self) -> None:
        """Each view stays equal to the live view after every step of `_FIXED_LEFT_SIDE_STEPS` (v, x and u changed by
        single and multi-row statements, committed and rolled back). Batches of 6 views per database: every view
        adds triggers to the same tables (several fresh views on one table, each with its own temporary table)."""
        views = _fresh_views()
        answers: Set[Tuple[str, str]] = set()
        for first in range(0, len(views), 6):
            with self._database() as (_, conn):
                batch = {f"mv{i}": view for i, view in enumerate(views[first : first + 6])}
                self._register(conn, batch)
                cur = conn.cursor()
                answers |= self._assert_equal_live(cur, batch, "registration")
                for number, (statements, commit) in enumerate(_FIXED_LEFT_SIDE_STEPS):
                    for statement in statements:
                        cur.execute(statement)
                    conn.commit() if commit else conn.rollback()
                    answers |= self._assert_equal_live(cur, batch, (number, statements, commit))
                    conn.commit()
        # Not the empty answer matching itself: most views take several answers over the steps.
        changing = {name for name, _ in answers if sum(n == name for n, _ in answers) >= 2}
        self.assertGreaterEqual(len(changing), 6)

    def test_native_mariadb_fresh_refresh_concurrent_writers(self) -> None:
        """Two writers on independent connections, under READ COMMITTED and REPEATABLE READ: the second opens its
        snapshot before the first writes, then writes another table of the view while the first is open. Its
        refresh waits for the first (lock wait attributed to it) and reads the first's committed row: the view
        equals the live view after both commit. Without the locking reads the second refresh reads its snapshot."""
        query = "SELECT x.id FROM x WHERE x.w = 2 AND x.w > ALL (SELECT v.g FROM v)"
        outcomes: Set[str] = set()
        # REPEATABLE READ with innodb_snapshot_isolation (on by default since 11.6) fails the second write with error
        # 1020 instead (fail-closed, the client retries): switched off, the second write runs on its stale snapshot.
        for isolation, snapshot_isolation in (("READ COMMITTED", None), ("REPEATABLE READ", "ON"), ("REPEATABLE READ", "OFF")):
            for first_write, second_write in (
                ("INSERT INTO v VALUES (50, 5, 1)", "UPDATE x SET w = 2 WHERE id = 5"),
                ("UPDATE x SET w = 2 WHERE id = 5", "INSERT INTO v VALUES (50, 0, 1)"),
            ):
                with self.subTest(isolation=isolation, snapshot_isolation=snapshot_isolation, first=first_write), \
                        self._database() as (database, conn):
                    outcomes.add(self._concurrent(database, conn, query, isolation, snapshot_isolation, first_write, second_write))
        self.assertIn("committed", outcomes)

    def _concurrent(
        self, database: str, conn: Any, query: str, isolation: str, snapshot_isolation: Any, first_write: str, second_write: str
    ) -> str:
        """Runs the interleaving; the view equals the live view after it. Returns whether the second write committed
        or failed closed (1020)."""
        cur = conn.cursor()
        cur.execute("DELETE FROM v WHERE g > 1")  # x.w = 2 rows are in the view until a v row of 2 or more
        conn.commit()
        self._register(conn, {"mv": query})
        first, second, monitor = (_mysql_connect(database) for _ in range(3))
        try:
            sid1, sid2 = _session_id(Dialect.MYSQL, first), _session_id(Dialect.MYSQL, second)
            for c in (first, second):
                c.cursor().execute(f"SET SESSION TRANSACTION ISOLATION LEVEL {isolation}")
                if snapshot_isolation is not None:
                    c.cursor().execute(f"SET SESSION innodb_snapshot_isolation = {snapshot_isolation}")
                # A server writing a statement-format binlog reads the source of every INSERT .. SELECT with
                # locks whatever the SQL says: ROW (and a server without binlog) shows the refresh's own locking.
                c.cursor().execute("SET SESSION binlog_format = IF(@@log_bin, 'ROW', @@SESSION.binlog_format)")
            second.cursor().execute("START TRANSACTION WITH CONSISTENT SNAPSHOT")
            second.cursor().execute("SELECT COUNT(*) FROM v")
            first.cursor().execute("START TRANSACTION")
            first.cursor().execute(first_write)
            done = threading.Event()
            failure: List[BaseException] = []

            def write_second() -> None:
                try:
                    second.cursor().execute(second_write)
                    second.commit()
                except BaseException as exc:  # reported by the main thread
                    failure.append(exc)
                finally:
                    done.set()

            writer = threading.Thread(target=write_second)
            writer.start()
            try:
                _wait_until_lock_waiting(Dialect.MYSQL, monitor, sid2, done, blocker_sid=sid1)
            finally:
                first.commit()
                writer.join(60)
            outcome = "committed"
            if failure:
                if snapshot_isolation != "ON" or "1020" not in str(failure[0]):
                    raise failure[0]
                second.rollback()
                outcome = "failed closed"
            self._assert_equal_live(cur, {"mv": query}, f"{isolation}: {first_write} then {second_write}")
            conn.commit()
        finally:
            for c in (first, second, monitor):
                c.close()
        return outcome

    def test_native_mariadb_fresh_refresh_failed_firing(self) -> None:
        """A firing that fails half way (a scalar subquery of the view returns two rows) fails the write and leaves its
        temporary table in the session; the next firing drops it and refreshes, inside the same transaction too, and
        a rollback restores the view."""
        query = "SELECT x.id FROM x WHERE x.k = (SELECT u.k FROM u WHERE u.g = 7) OR x.w > ALL (SELECT v.g FROM v)"
        with self._database() as (_, conn):
            self._register(conn, {"mv": query})
            cur = conn.cursor()
            cur.execute("INSERT INTO u VALUES (11, 7, 2)")
            conn.commit()
            self._assert_equal_live(cur, {"mv": query}, "one row of 7")
            for n, end in enumerate(("COMMIT", "ROLLBACK")):
                cur.execute("START TRANSACTION")
                cur.execute("UPDATE v SET g = 0 WHERE id = 1")
                with self.assertRaisesRegex(Exception, "1242|more than 1 row"):
                    cur.execute("INSERT INTO u VALUES (12, 7, 2)")
                cur.execute("SELECT COUNT(*) FROM __matview_fresh_mv")  # left by the failed firing
                cur.execute(f"INSERT INTO v VALUES ({60 + n}, 0, 1)")  # a firing that succeeds
                cur.execute(end)
                self._assert_equal_live(cur, {"mv": query}, end)
                with self.assertRaisesRegex(Exception, "1146|doesn't exist"):
                    cur.execute("SELECT COUNT(*) FROM __matview_fresh_mv")
                conn.commit()

    def test_native_mariadb_fresh_refresh_view_over_view(self) -> None:
        """A fresh view over the reader view of another (its triggers on the other's store fire inside the other's
        refresh) and a second fresh view on the same tables: every write keeps all three equal to the live view."""
        inner = "SELECT x.id, x.w FROM x WHERE x.w = 2 AND x.w > ALL (SELECT v.g FROM v)"
        views = {
            "inner_mv": inner,
            "sibling_mv": "SELECT x.id FROM x WHERE NOT (x.k < ANY (SELECT v.g FROM v))",
            "outer_mv": "SELECT i.id FROM inner_mv AS i WHERE i.w <> ALL (SELECT u.g FROM u WHERE u.k = 1)",
        }
        live = {**views, "outer_mv": views["outer_mv"].replace("inner_mv", f"({inner})")}
        with self._database() as (_, conn):
            self._register(conn, views)
            cur = conn.cursor()
            for statements, commit in _FIXED_LEFT_SIDE_STEPS[::3]:
                for statement in statements:
                    cur.execute(statement)
                conn.commit() if commit else conn.rollback()
                self._assert_equal_live(cur, live, statements)
                conn.commit()

    def test_native_mariadb_fresh_refresh_binlog_formats(self) -> None:
        """Every binlog format the session can take: writes (single and multi-row, committed and rolled back) succeed
        and keep the view equal to the live view. Skipped where the server does not log (the CI servers)."""
        query = "SELECT x.id, x.w IN (SELECT v.g FROM v) AS f FROM x WHERE x.w = 2 AND x.w > ALL (SELECT v.g FROM v WHERE v.h = 1)"
        with self._database() as (_, conn):
            cur = conn.cursor()
            cur.execute("SELECT @@log_bin")
            if not cur.fetchone()[0]:
                self.skipTest("the server does not write a binary log (--skip-log-bin)")
            self._register(conn, {"mv": query})
            for binlog_format in ("STATEMENT", "MIXED", "ROW"):
                cur.execute(f"SET SESSION binlog_format = '{binlog_format}'")
                for statements, commit in _FIXED_LEFT_SIDE_STEPS[::5]:
                    for statement in statements:
                        cur.execute(statement)
                    conn.commit() if commit else conn.rollback()
                    self._assert_equal_live(cur, {"mv": query}, (binlog_format, statements))
                    conn.commit()

    def test_native_mariadb_fresh_refresh_keeps_the_users_temporary_table(self) -> None:
        """A TEMPORARY table the session made itself under the refresh's name (no firing of the session failed before)
        is not dropped: registration leaves it alone, and a write of that session fails, naming it, until it is
        gone."""
        query = "SELECT x.id FROM x WHERE x.w = 2 AND x.w > ALL (SELECT v.g FROM v)"
        with self._database() as (_, conn):
            cur = conn.cursor()
            cur.execute("CREATE TEMPORARY TABLE __matview_fresh_mv (mine INT)")
            cur.execute("INSERT INTO __matview_fresh_mv VALUES (7)")
            conn.commit()
            self._register(conn, {"mv": query})
            with self.assertRaisesRegex(Exception, "TEMPORARY table __matview_fresh_mv"):
                cur.execute("INSERT INTO v VALUES (70, 0, 1)")
            conn.rollback()
            self.assertEqual(_rows(cur, "SELECT mine FROM __matview_fresh_mv"), ["(7,)"])
            self._assert_equal_live(cur, {"mv": query}, "the failed write")
            cur.execute("DROP TEMPORARY TABLE __matview_fresh_mv")
            cur.execute("INSERT INTO v VALUES (70, 3, 1)")
            conn.commit()
            self._assert_equal_live(cur, {"mv": query}, "the write after the DROP")

    def test_native_mariadb_fresh_refresh_marker_is_per_database(self) -> None:
        """One session, two databases holding a view of the same name: a firing that fails half way in one leaves its
        temporary table there, and a later firing in the other (which sets and clears the marker of its own leftover)
        does not forget it, so the first database stays writable. The marker of one database claims no table of
        another: a TEMPORARY table the session made itself there under the refresh's name still fails the write."""
        query = "SELECT x.id, 6 DIV (x.id - 100) AS q FROM x WHERE x.w <> ALL (SELECT v.g FROM v)"
        with self._database() as (first, conn), self._database() as (second, other):
            self._register(conn, {"mv": query})
            self._register(other, {"mv": query})
            cur = conn.cursor()

            def fail_a_firing(database: str) -> None:
                cur.execute(f"USE {database}")
                with self.assertRaisesRegex(Exception, "1365|Division by 0"):
                    cur.execute("INSERT INTO x VALUES (100, 2, 1)")
                conn.rollback()
                cur.execute("SELECT COUNT(*) FROM __matview_fresh_mv")  # left by the failed firing

            def write(database: str, row: int) -> None:
                cur.execute(f"USE {database}")
                cur.execute(f"INSERT INTO v VALUES ({row}, 7, 1)")  # 7: x(100) stays in the view
                conn.commit()
                self._assert_equal_live(cur, {"mv": query}, (database, row))
                conn.commit()

            try:
                fail_a_firing(first)
                write(second, 80)  # no leftover here
                write(first, 81)
                fail_a_firing(first)
                fail_a_firing(second)  # a leftover in each
                write(second, 82)
                write(first, 83)
                fail_a_firing(first)
                cur.execute(f"USE {second}")
                cur.execute("CREATE TEMPORARY TABLE __matview_fresh_mv (mine INT)")
                with self.assertRaisesRegex(Exception, "TEMPORARY table __matview_fresh_mv"):
                    cur.execute("INSERT INTO v VALUES (84, 7, 1)")
                conn.rollback()
                cur.execute("SELECT COUNT(mine) FROM __matview_fresh_mv")
                cur.execute("DROP TEMPORARY TABLE __matview_fresh_mv")
                write(first, 85)
            finally:
                conn.rollback()  # else its metadata locks on the second database block that DROP DATABASE

    def test_native_mariadb_fresh_refresh_needs_create_temporary_tables(self) -> None:
        """The triggers create their temporary table with the privileges of the account that registered them, and no
        role is active in a trigger another account fires: an account that holds CREATE TEMPORARY TABLES only through
        its default role is refused at registration, before anything is installed (installed all the same, the
        writes of other accounts fail with 1044);
        granted the privilege directly, the same account registers the view and its writes maintain it."""
        query = "SELECT x.id FROM x WHERE x.w = 2 AND x.w > ALL (SELECT v.g FROM v)"
        user = f"mtt_{uuid.uuid4().hex[:8]}"
        role = f"{user}_tmp"
        with self._database() as (database, conn):
            admin = _mysql_connect()
            acur = admin.cursor()
            acur.execute(f"CREATE USER '{user}'@'%' IDENTIFIED BY 'pw'")
            acur.execute(f"CREATE ROLE {role}")
            try:
                acur.execute(f"GRANT ALL PRIVILEGES ON `{database}`.* TO '{user}'@'%'")
                acur.execute(f"REVOKE CREATE TEMPORARY TABLES ON `{database}`.* FROM '{user}'@'%'")
                acur.execute(f"GRANT CREATE TEMPORARY TABLES ON `{database}`.* TO {role}")
                acur.execute(f"GRANT {role} TO '{user}'@'%'")
                acur.execute(f"SET DEFAULT ROLE {role} FOR '{user}'@'%'")
                acur.execute("SELECT @@log_bin AND NOT @@log_bin_trust_function_creators")
                if acur.fetchone()[0]:  # creating a trigger while logging needs SUPER
                    acur.execute(f"GRANT SUPER ON *.* TO '{user}'@'%'")
                restricted = _connect_as(database, user)
                try:
                    rcur = restricted.cursor()
                    remedy = f"GRANT CREATE TEMPORARY TABLES ON `{database}`.* TO '{user}'@'%'"
                    with self.assertRaisesRegex(UnsupportedMaterializedViewError, re.escape(remedy)):
                        self._register(restricted, {"mv": query})
                    restricted.rollback()
                    self.assertEqual(_rows(rcur, "SELECT CURRENT_ROLE()"), [repr((role,))])  # the probe restores it
                    self.assertEqual(_rows(rcur, "SHOW TABLES LIKE '%matview%store%'"), [])
                    self.assertEqual(_rows(rcur, "SHOW TRIGGERS"), [])
                    # The premise: without the refusal the registration succeeds, and the writes of every other
                    # account fail (the trigger runs as its definer, with no role).
                    with mock.patch.object(MaterializedViewManager, "_refuse_without_temporary_tables"):
                        self._register(restricted, {"unchecked": query})
                    with self.assertRaisesRegex(Exception, "1044|Access denied"):
                        conn.cursor().execute("INSERT INTO v VALUES (80, 0, 1)")
                    conn.rollback()
                    # The account lacks the global SHOW VIEW/SHOW TRIGGERS drop_view() needs to prove nothing else
                    # depends on the view, so the administrator's connection removes the mis-registered view.
                    MaterializedViewManager(conn).drop_view("unchecked")
                    conn.commit()
                    restricted.commit()
                finally:
                    restricted.close()
                acur.execute(remedy)
                granted = _connect_as(database, user)
                try:
                    self._register(granted, {"mv": query})
                    gcur = granted.cursor()
                    for statements, commit in _FIXED_LEFT_SIDE_STEPS[:20]:
                        for statement in statements:
                            gcur.execute(statement)
                        granted.commit() if commit else granted.rollback()
                        self._assert_equal_live(gcur, {"mv": query}, statements)
                        granted.commit()
                finally:
                    granted.close()
            finally:
                acur.execute(f"DROP USER '{user}'@'%'")
                acur.execute(f"DROP ROLE {role}")
                admin.close()

    def test_native_mariadb_plain_refresh_goes_stale(self) -> None:
        """Sensitivity: the same views, with the fresh refresh switched off (the plain refresh of every other series),
        leave the live view; the shape rule's measured divergences are the evidence."""
        views = {f"mv{i}": case.view for i, case in enumerate(c for c in _FIXED_LEFT_SIDE_CASES if c.diverges)}
        views = dict(list(views.items())[:8])
        with self._database() as (_, conn):
            with warnings.catch_warnings(), mock.patch.object(mysql_dialect, "needs_mariadb_fresh_refresh", return_value=False), \
                    mock.patch.object(mysql_dialect, "refuse_stale_quantified_comparisons"):
                warnings.simplefilter("ignore")
                manager = MaterializedViewManager(conn, ignore_limitations=True)
                for name, query in views.items():
                    manager.register_view(f"CREATE VIEW {name} AS {query}")
            conn.commit()
            cur = conn.cursor()
            stale: Set[str] = set()
            for statements, commit in _FIXED_LEFT_SIDE_STEPS:
                for statement in statements:
                    cur.execute(statement)
                conn.commit() if commit else conn.rollback()
                stale |= {name for name, query in views.items() if _rows(cur, f"SELECT * FROM {name}") != _rows(cur, query)}
                conn.commit()
        self.assertEqual(stale, set(views))


if __name__ == "__main__":
    unittest.main()

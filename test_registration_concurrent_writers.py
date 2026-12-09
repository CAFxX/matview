#!/usr/bin/env python3
"""Registration, rebuild and bulk refresh against writers that commit at each lifecycle boundary.

Contract under test (AGENTS.md semantic-equivalence invariant): whatever an
independent writer commits while a view is being registered, rebuilt or
refreshed, the view equals its definition evaluated on the base tables once
every session has finished, and the registration either succeeds or fails
cleanly. The writers run on their own server sessions; the interleavings are
forced deterministically by a statement hook on the manager's connection
(before the Nth statement matching a pattern), and a step that the
implementation blocks is detected from the engine's lock-wait evidence (a
bounded condition wait), never from timing.

Native only: PostgreSQL (POSTGRES_DSN) and MySQL/MariaDB (MYSQL_DSN); each
class skips without its DSN. The manager session runs at each isolation level
the engine offers, the oracle is the view's SELECT on an independent session,
and rows are compared as typed multisets.
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time
import unittest
import uuid
from collections import Counter
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from matview_sync import Dialect, MaterializedViewManager
from test_avg_concurrent_maintenance import _is_lock_waiting

WAIT_S = 20.0
_HOOKS: Dict[int, "_Hook"] = {}


class _Hook:
    """Runs actions before chosen statements on one connection."""

    def __init__(self) -> None:
        self.rules: List[List[Any]] = []  # [predicate, nth, action, seen]
        self.statements: List[str] = []

    def before(self, predicate: Callable[[str, List[str]], bool], action: Callable[[], None], nth: int = 1) -> None:
        self.rules.append([predicate, nth, action, 0])

    def fire(self, sql: str) -> None:
        for rule in self.rules:
            if rule[0](sql, self.statements):
                rule[3] += 1
                if rule[3] == rule[1]:
                    rule[2]()
        self.statements.append(sql)

    def fired(self) -> List[bool]:
        return [rule[3] >= rule[1] for rule in self.rules]


def _hooked_execute(base: Any) -> Any:
    def execute(self: Any, query: Any, args: Any = None) -> Any:
        hook = _HOOKS.get(id(self.connection))
        if hook is not None and isinstance(query, str):
            hook.fire(query)
        return base.execute(self, query, args)

    return execute


def _mysql_connect(dsn: str, autocommit: bool = False) -> Any:
    import pymysql
    import pymysql.cursors

    parsed = urlparse(dsn)
    conn = pymysql.connect(
        host=parsed.hostname or "127.0.0.1",
        port=parsed.port or 3306,
        user=parsed.username or "root",
        password=parsed.password or "",
        database=parsed.path.lstrip("/") or None,
        autocommit=autocommit,
        init_command="SET SESSION innodb_lock_wait_timeout = 20, SESSION lock_wait_timeout = 20",
    )
    conn.cursorclass = type(
        "HookedCursor", (pymysql.cursors.Cursor,), {"execute": _hooked_execute(pymysql.cursors.Cursor)}
    )
    return conn


def _pg_connect(dsn: str) -> Any:
    import psycopg2
    import psycopg2.extensions

    conn = psycopg2.connect(dsn, options="-c lock_timeout=20s")
    conn.cursor_factory = type(
        "HookedCursor",
        (psycopg2.extensions.cursor,),
        {"execute": _hooked_execute(psycopg2.extensions.cursor)},
    )
    return conn


def _typed_bag(rows: Sequence[Sequence[Any]]) -> Counter:
    return Counter(tuple((type(v).__name__, v) for v in row) for row in rows)


class _Session:
    """An independent writer session whose statements run in their own thread."""

    def __init__(self, conn: Any, dialect: Dialect, monitor: Any) -> None:
        self.conn = conn
        self.dialect = dialect
        self.monitor = monitor
        with conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()" if dialect == Dialect.POSTGRES else "SELECT CONNECTION_ID()")
            self.sid = int(cur.fetchone()[0])
        conn.commit()
        self.thread: Optional[threading.Thread] = None
        self.error: Optional[BaseException] = None

    # A deadlock victim retries its statement, as applications must (GUIDE.md):
    # the MySQL/MariaDB pk-range chunk still waits for the catalog row while
    # holding its fold (TODO.md, lock ordering). Autocommit sessions only, so
    # a retry re-runs exactly the rolled-back statement.
    _DEADLOCK_RETRIES = 5

    def _run(self, statements: Sequence[str]) -> None:
        try:
            with self.conn.cursor() as cur:
                for stmt in statements:
                    for attempt in range(self._DEADLOCK_RETRIES + 1):
                        try:
                            cur.execute(stmt)
                            break
                        except Exception as exc:
                            code = getattr(exc, "pgcode", None) or (exc.args[0] if exc.args else None)
                            if code not in (1213, "40P01") or attempt == self._DEADLOCK_RETRIES:
                                raise
                            if self.dialect == Dialect.POSTGRES:
                                self.conn.rollback()
        except BaseException as exc:  # reported by join()
            self.error = exc

    def start(self, *statements: str) -> None:
        """Run the statements; return once they finished or the session waits for a lock."""
        self.join()
        self.thread = threading.Thread(target=self._run, args=(statements,), daemon=True)
        self.thread.start()
        deadline = time.monotonic() + WAIT_S
        while self.thread.is_alive():
            if _is_lock_waiting(self.dialect, self.monitor, self.sid):
                return
            if time.monotonic() > deadline:
                raise AssertionError(f"writer session {self.sid} neither finished nor waited for a lock")
            self.thread.join(0.02)

    def join(self) -> None:
        if self.thread is not None:
            self.thread.join(WAIT_S * 2)
            if self.thread.is_alive():
                raise AssertionError(f"writer session {self.sid} did not finish")
            self.thread = None
        if self.error is not None:
            err, self.error = self.error, None
            raise AssertionError(f"writer session {self.sid} failed: {err!r}") from err


class _Controller:
    """Runs a step sequence in a background thread while the manager proceeds."""

    def __init__(self, steps: Callable[[], None]) -> None:
        self.error: Optional[BaseException] = None
        self.thread = threading.Thread(target=self._run, args=(steps,), daemon=True)
        self.thread.start()

    def _run(self, steps: Callable[[], None]) -> None:
        try:
            steps()
        except BaseException as exc:
            self.error = exc

    def join(self) -> None:
        self.thread.join(WAIT_S * 3)
        if self.thread.is_alive():
            raise AssertionError("controller did not finish")
        if self.error is not None:
            raise self.error


def _wait_until_waiting(dialect: Dialect, monitor: Any, sid: int, finished: threading.Event, what: str) -> None:
    deadline = time.monotonic() + WAIT_S
    while not _is_lock_waiting(dialect, monitor, sid):
        if finished.is_set():
            raise AssertionError(f"{what} finished without waiting; the interleaving was not exercised")
        if time.monotonic() > deadline:
            raise AssertionError(f"{what} never waited for a lock")
        finished.wait(0.02)


def _not_create(sql: str) -> bool:
    return not re.match(r"\s*CREATE\b", sql, re.IGNORECASE)


def _nth_create_trigger(sql: str, _seen: List[str]) -> bool:
    return bool(re.match(r"\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:DEFINER\s*=\s*\S+\s+)?TRIGGER\b", sql, re.IGNORECASE))


# ---------------------------------------------------------------------------
# MySQL / MariaDB
# ---------------------------------------------------------------------------

_MYSQL_ISOLATIONS = ("READ-UNCOMMITTED", "READ-COMMITTED", "REPEATABLE-READ", "SERIALIZABLE")


class NativeMysqlRegistrationWriterTests(unittest.TestCase):
    """F4, F5, F6, F19: writers committing during MySQL/MariaDB registration and bulk refresh."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.dsn = os.environ.get("MYSQL_DSN") or ""
        if not cls.dsn:
            raise unittest.SkipTest("MYSQL_DSN is not set; native MySQL/MariaDB test only")
        cls.monitor = _mysql_connect(cls.dsn, autocommit=True)
        with cls.monitor.cursor() as cur:
            cur.execute("SELECT VERSION()")
            print(f"[native] {cur.fetchone()[0]}", file=sys.stderr)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.monitor.close()

    def setUp(self) -> None:
        sfx = uuid.uuid4().hex[:8]
        self.t = f"crw_t_{sfx}"
        self.ts = f"crw_s_{sfx}"
        self.v = f"crw_v_{sfx}"
        self.prefix = f"__mvc{sfx}_"
        self.conns: List[Any] = []
        setup = self._conn(autocommit=True)
        with setup.cursor() as cur:
            cur.execute(f"CREATE TABLE {self.t} (id INT PRIMARY KEY, g INT NOT NULL, x BIGINT NOT NULL) ENGINE=InnoDB")
            cur.execute(f"CREATE TABLE {self.ts} (id VARCHAR(10) PRIMARY KEY, g INT NOT NULL, x BIGINT NOT NULL) ENGINE=InnoDB")
            cur.execute(f"INSERT INTO {self.t} VALUES (1,0,10),(2,1,20),(3,1,30),(4,2,40)")
            cur.execute(f"INSERT INTO {self.ts} VALUES ('1',0,10),('2',1,20),('3',1,30),('4',2,40)")

    def tearDown(self) -> None:
        for conn in self.conns:
            _HOOKS.pop(id(conn), None)
            try:
                conn.rollback()
            except Exception:
                pass
        cleanup = _mysql_connect(self.dsn, autocommit=True)
        try:
            mgr = MaterializedViewManager(cleanup, dialect=Dialect.MYSQL, object_prefix=self.prefix)
            for name in list(mgr.get_catalog()):
                mgr.drop_view(name)
            with cleanup.cursor() as cur:
                cur.execute(f"DROP TABLE IF EXISTS {self.t}, {self.ts}, {self.prefix}catalog")
        finally:
            cleanup.close()
            for conn in self.conns:
                conn.close()

    def _conn(self, autocommit: bool = False) -> Any:
        conn = _mysql_connect(self.dsn, autocommit=autocommit)
        self.conns.append(conn)
        return conn

    def _session(self) -> _Session:
        return _Session(self._conn(autocommit=True), Dialect.MYSQL, self.monitor)

    def _manager(self, isolation: str) -> Tuple[MaterializedViewManager, _Hook, int]:
        conn = self._conn()
        with conn.cursor() as cur:
            # Portable to MariaDB < 11.1 (no transaction_isolation variable).
            cur.execute(f"SET SESSION TRANSACTION ISOLATION LEVEL {isolation.replace('-', ' ')}")
            cur.execute("SELECT CONNECTION_ID()")
            sid = int(cur.fetchone()[0])
        conn.commit()
        hook = _Hook()
        _HOOKS[id(conn)] = hook
        mgr = MaterializedViewManager(
            conn,
            dialect=Dialect.MYSQL,
            object_prefix=self.prefix,
            accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"],
        )
        return mgr, hook, sid

    def _drop_views(self) -> None:
        for conn in self.conns:
            _HOOKS.pop(id(conn), None)
        cleanup = self._conn(autocommit=True)
        mgr = MaterializedViewManager(cleanup, dialect=Dialect.MYSQL, object_prefix=self.prefix)
        for name in list(mgr.get_catalog()):
            mgr.drop_view(name)

    def _assert_view_equals_live(self, select_sql: str) -> None:
        with self.monitor.cursor() as cur:
            cur.execute(f"SELECT * FROM {self.v}")
            mv = _typed_bag(cur.fetchall())
            cur.execute(select_sql)
            live = _typed_bag(cur.fetchall())
        self.assertEqual(mv, live, f"view != live view:\n MV   {sorted(mv.items())}\n live {sorted(live.items())}")

    def _shapes(self) -> List[Tuple[str, str]]:
        t, ts = self.t, self.ts
        return [
            ("grouped", f"SELECT g, COUNT(*) AS n, SUM(x) AS s FROM {t} GROUP BY g"),
            ("self_join_recompute", f"SELECT a.g, COUNT(*) AS n FROM {t} a JOIN {t} b ON a.g = b.g GROUP BY a.g"),
            ("count_distinct", f"SELECT g, COUNT(DISTINCT x) AS d FROM {t} GROUP BY g"),
            ("varchar_pk_grouped", f"SELECT g, COUNT(*) AS n, SUM(x) AS s FROM {ts} GROUP BY g"),
        ]

    def test_writes_committed_between_and_after_trigger_creation(self) -> None:
        """F5/F19: before the 2nd and 3rd CREATE TRIGGER and before the population
        reads the base table, a writer commits an insert+delete of a new group, an
        insert into an existing group and an update. No phantom group, doubled
        row or lost change may remain, in single-shot and incremental mode."""
        for isolation in ("READ-COMMITTED", "REPEATABLE-READ"):
            for shape, select_sql in self._shapes():
                for incremental in (False, True):
                    with self.subTest(isolation=isolation, shape=shape, incremental=incremental):
                        self._writes_around_triggers(isolation, select_sql, incremental)

    def _writes_around_triggers(self, isolation: str, select_sql: str, incremental: bool) -> None:
        table = self.ts if f"FROM {self.ts}" in select_sql else self.t
        q = "'" if table == self.ts else ""
        with self._conn(autocommit=True).cursor() as cur:
            cur.execute(f"DELETE FROM {table}")
            cur.execute(f"INSERT INTO {table} VALUES ({q}1{q},0,10),({q}2{q},1,20)")
        mgr, hook, _ = self._manager(isolation)
        writer = self._session()

        def writes(base: int) -> Callable[[], None]:
            def run() -> None:
                writer.start(
                    f"INSERT INTO {table} VALUES ({q}{base}{q}, 77, 5)",
                    f"DELETE FROM {table} WHERE id = {q}{base}{q}",
                    f"INSERT INTO {table} VALUES ({q}{base + 1}{q}, 1, 7)",
                    f"UPDATE {table} SET x = x + 1 WHERE id = {q}1{q}",
                )

            return run

        hook.before(_nth_create_trigger, writes(200), nth=2)
        hook.before(_nth_create_trigger, writes(300), nth=3)

        def reads_base_after_triggers(sql: str, seen: List[str]) -> bool:
            return (
                _not_create(sql)
                and any(_nth_create_trigger(s, seen) for s in seen)
                and bool(re.search(rf"\bFROM\s+`?{table}`?(?![\w])", sql))
            )

        hook.before(reads_base_after_triggers, writes(400))
        try:
            mgr.register_view(f"CREATE VIEW {self.v} AS {select_sql}", incremental_backfill=incremental, batch_size=1)
            writer.join()
            self.assertEqual(hook.fired(), [True, True, True], hook.statements)
            self._assert_view_equals_live(select_sql)
        finally:
            self._drop_views()

    def test_population_blocked_by_writer_does_not_lose_concurrent_writes(self) -> None:
        """F4: the single-shot population waits for an uncommitted writer while
        another writer deletes a group and updates a row. On every isolation
        level of the manager's session, the view must reflect both changes."""
        select_sql = f"SELECT g, COUNT(*) AS n, SUM(x) AS s FROM {self.t} GROUP BY g"
        for isolation in _MYSQL_ISOLATIONS:
            with self.subTest(isolation=isolation):
                with self._conn(autocommit=True).cursor() as cur:
                    cur.execute(f"DELETE FROM {self.t}")
                    cur.execute(f"INSERT INTO {self.t} VALUES (1,0,10),(2,1,20),(3,1,30),(4,2,40)")
                mgr, hook, sid = self._manager(isolation)
                holder = self._session()
                other = self._session()
                finished = threading.Event()
                controllers: List[_Controller] = []

                def steps() -> None:
                    _wait_until_waiting(Dialect.MYSQL, self.monitor, sid, finished, "the population")
                    other.start(f"DELETE FROM {self.t} WHERE id = 4", f"UPDATE {self.t} SET x = 999 WHERE id = 2")
                    holder.conn.rollback()

                def block_population() -> None:
                    holder.start("BEGIN", f"INSERT INTO {self.t} VALUES (100, 0, 1)")
                    controllers.append(_Controller(steps))

                def reads_base_after_triggers(sql: str, seen: List[str]) -> bool:
                    return (
                        _not_create(sql)
                        and any(_nth_create_trigger(s, seen) for s in seen)
                        and bool(re.search(rf"\bFROM\s+`?{self.t}`?(?![\w])", sql))
                    )

                hook.before(reads_base_after_triggers, block_population)
                try:
                    try:
                        mgr.register_view(f"CREATE VIEW {self.v} AS {select_sql}")
                    finally:
                        finished.set()
                        for c in controllers:
                            c.join()
                        holder.join()
                        other.join()
                    self.assertEqual(hook.fired(), [True])
                    self._assert_view_equals_live(select_sql)
                finally:
                    self._drop_views()

    def test_interrupted_registration_is_recorded_and_recoverable(self) -> None:
        """F9: the registering client dies (its server session is killed)
        before the first structure DDL, before the first CREATE TRIGGER, or
        before the population. Another client must find the registration
        (check_schema_drift() does not report it as ok, nothing is silently
        unregistered) and both recovery paths must work: repair_view() and
        drop_view() followed by register_view(); the view then equals the
        live view, also after further writes."""
        select_sql = f"SELECT g, COUNT(*) AS n, SUM(x) AS s FROM {self.t} GROUP BY g"
        points: Dict[str, Callable[[str, List[str]], bool]] = {
            "before_structure": lambda sql, seen: bool(re.match(r"\s*CREATE\s+TABLE\b", sql, re.IGNORECASE)),
            "before_triggers": _nth_create_trigger,
            "before_population": lambda sql, seen: (
                _not_create(sql)
                and any(_nth_create_trigger(s, seen) for s in seen)
                and bool(re.search(rf"\bFROM\s+`?{self.t}`?(?![\w])", sql))
            ),
        }
        for point, predicate in points.items():
            for recovery in ("repair", "drop_and_register"):
                with self.subTest(point=point, recovery=recovery):
                    try:
                        mgr, hook, sid = self._manager("REPEATABLE-READ")

                        def crash() -> None:
                            with self.monitor.cursor() as cur:
                                cur.execute(f"KILL {sid}")

                        hook.before(predicate, crash)
                        with self.assertRaises(Exception):
                            mgr.register_view(f"CREATE VIEW {self.v} AS {select_sql}")
                        self.assertEqual(hook.fired(), [True])
                        fresh = MaterializedViewManager(
                            self._conn(), dialect=Dialect.MYSQL, object_prefix=self.prefix,
                            accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"],
                        )
                        drift = fresh.check_schema_drift()
                        self.assertIn(self.v, drift)
                        self.assertNotEqual(drift[self.v], "ok")
                        if recovery == "repair":
                            fresh.repair_view(self.v)
                        else:
                            self.assertTrue(fresh.drop_view(self.v))
                            fresh.register_view(f"CREATE VIEW {self.v} AS {select_sql}")
                        self.assertEqual(fresh.check_schema_drift().get(self.v), "ok")
                        self._assert_view_equals_live(select_sql)
                        with self.monitor.cursor() as cur:
                            cur.execute(f"INSERT INTO {self.t} VALUES (500, 9, 1)")
                            cur.execute(f"DELETE FROM {self.t} WHERE id = 500")
                            cur.execute(f"UPDATE {self.t} SET x = x + 1")
                        self._assert_view_equals_live(select_sql)
                    finally:
                        self._drop_views()

    def test_bulk_refresh_does_not_lose_concurrent_writes(self) -> None:
        """F6: while bulk_changes() repopulates the view, one writer creates a
        group, another holds an uncommitted insert into a group the refresh
        writes, and a third deletes the first writer's row; the view must equal
        the live view afterwards on every isolation level."""
        select_sql = f"SELECT g, COUNT(*) AS n, SUM(x) AS s FROM {self.t} GROUP BY g"
        with self._conn(autocommit=True).cursor() as cur:
            cur.execute(f"DELETE FROM {self.t}")
            cur.execute(f"INSERT INTO {self.t} VALUES (1,0,10),(2,1,20)")
        registrar = MaterializedViewManager(
            self._conn(), dialect=Dialect.MYSQL, object_prefix=self.prefix,
            accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"],
        )
        registrar.register_view(f"CREATE VIEW {self.v} AS {select_sql}")
        for n, isolation in enumerate(_MYSQL_ISOLATIONS):
            with self.subTest(isolation=isolation):
                base = 1000 * (n + 1)
                mgr, hook, sid = self._manager(isolation)
                creator, holder, deleter = self._session(), self._session(), self._session()
                finished = threading.Event()
                controllers: List[_Controller] = []

                def steps() -> None:
                    # The refresh either waits for the holder's store row or has
                    # blocked every writer; then the creator's row is deleted.
                    deadline = time.monotonic() + WAIT_S
                    while not finished.is_set() and not _is_lock_waiting(Dialect.MYSQL, self.monitor, sid):
                        if time.monotonic() > deadline:
                            raise AssertionError("bulk refresh neither waited nor finished")
                        finished.wait(0.02)
                    deleter.start(f"DELETE FROM {self.t} WHERE id = {base}")
                    holder.join()
                    holder.conn.rollback()

                def interleave() -> None:
                    creator.start(f"INSERT INTO {self.t} VALUES ({base}, {90 + n}, 100)")
                    holder.start("BEGIN", f"INSERT INTO {self.t} VALUES ({base + 1}, 5, 1)")
                    controllers.append(_Controller(steps))

                def refresh_insert(sql: str, _seen: List[str]) -> bool:
                    return bool(re.match(r"\s*INSERT\s+INTO\s+`?__mvc", sql)) and "SELECT" in sql.upper()

                hook.before(refresh_insert, interleave)
                try:
                    with mgr.bulk_changes():
                        with mgr.conn.cursor() as cur:
                            cur.execute(f"INSERT INTO {self.t} VALUES ({base + 2}, 5, 7)")
                finally:
                    finished.set()
                    for c in controllers:
                        c.join()
                    creator.join()
                    holder.join()
                    deleter.join()
                self.assertEqual(hook.fired(), [True])
                self._assert_view_equals_live(select_sql)
                _HOOKS.pop(id(mgr.conn), None)


# ---------------------------------------------------------------------------
# PostgreSQL
# ---------------------------------------------------------------------------


class NativePostgresRegistrationWriterTests(unittest.TestCase):
    """F7: writers committing before the first trigger DDL of a registration or rebuild."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.dsn = os.environ.get("POSTGRES_DSN") or ""
        if not cls.dsn:
            raise unittest.SkipTest("POSTGRES_DSN is not set; native PostgreSQL test only")
        cls.monitor = _pg_connect(cls.dsn)
        cls.monitor.autocommit = True
        with cls.monitor.cursor() as cur:
            cur.execute("SELECT version()")
            print(f"[native] {cur.fetchone()[0]}", file=sys.stderr)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.monitor.close()

    def setUp(self) -> None:
        self.schema = "mv_crw_" + uuid.uuid4().hex[:10]
        self.conns: List[Any] = []
        setup = self._conn(autocommit=True)
        with setup.cursor() as cur:
            cur.execute(f'CREATE SCHEMA "{self.schema}"')
            cur.execute(f'SET search_path TO "{self.schema}"')
            cur.execute("CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, x BIGINT NOT NULL)")

    def tearDown(self) -> None:
        for conn in self.conns:
            _HOOKS.pop(id(conn), None)
            try:
                conn.rollback()
            except Exception:
                pass
        with self.monitor.cursor() as cur:
            cur.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        for conn in self.conns:
            conn.close()

    def _conn(self, autocommit: bool = False) -> Any:
        conn = _pg_connect(self.dsn)
        conn.autocommit = autocommit
        with conn.cursor() as cur:
            cur.execute(f'SET search_path TO "{self.schema}"' if hasattr(self, "schema") else "SELECT 1")
        if not autocommit:
            conn.commit()
        self.conns.append(conn)
        return conn

    def _session(self) -> _Session:
        return _Session(self._conn(autocommit=True), Dialect.POSTGRES, self.monitor)

    def _assert_view_equals_live(self, select_sql: str) -> None:
        with self.monitor.cursor() as cur:
            cur.execute(f'SELECT * FROM "{self.schema}".v')
            mv = _typed_bag(cur.fetchall())
            cur.execute(f'SET search_path TO "{self.schema}"')
            cur.execute(select_sql)
            live = _typed_bag(cur.fetchall())
            cur.execute("RESET search_path")
        self.assertEqual(mv, live, f"view != live view:\n MV   {sorted(mv.items())}\n live {sorted(live.items())}")

    def test_writes_committed_before_trigger_ddl(self) -> None:
        """F7: register_view and register_view(force_rebuild=True) (the path of
        repair_view's and sync_views' rebuilds) on a READ COMMITTED, REPEATABLE
        READ and SERIALIZABLE connection, with a writer committing an insert and
        an update just before the first CREATE/DROP TRIGGER."""
        select_sql = "SELECT g, COUNT(*) AS n, SUM(x) AS s FROM t GROUP BY g"
        for isolation in ("READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE"):
            for rebuild, second_view in ((False, False), (True, False), (False, True)):
                with self.subTest(isolation=isolation, rebuild=rebuild, second_view_of_script=second_view):
                    with self.monitor.cursor() as cur:
                        cur.execute(f'DELETE FROM "{self.schema}".t')
                        cur.execute(f'INSERT INTO "{self.schema}".t VALUES (1,0,10),(2,1,20)')
                    conn = self._conn()
                    conn.set_session(isolation_level=isolation)
                    mgr = MaterializedViewManager(conn, dialect=Dialect.POSTGRES)
                    if rebuild:
                        mgr.register_view(f"CREATE VIEW v AS {select_sql}")
                    hook = _Hook()
                    _HOOKS[id(conn)] = hook
                    writer = self._session()
                    # The second view of a script runs in a transaction opened
                    # after the first view committed: hook its own trigger DDL.
                    trigger_ddl = r"\s*(?:CREATE(?:\s+OR\s+REPLACE)?|DROP)\s+TRIGGER\s+" + (
                        r"\S*_v__t_" if second_view else ""
                    )
                    hook.before(
                        lambda sql, _seen: bool(re.match(trigger_ddl, sql, re.IGNORECASE)),
                        lambda: writer.start(
                            "INSERT INTO t VALUES (3, 1, 300)", "UPDATE t SET x = 11 WHERE id = 1"
                        ),
                    )
                    script = f"CREATE VIEW v AS {select_sql}"
                    if second_view:
                        script = f"CREATE VIEW v_first AS SELECT id, x FROM t; {script}"
                    mgr.register_view(script, force_rebuild=rebuild)
                    writer.join()
                    self.assertEqual(hook.fired(), [True])
                    self._assert_view_equals_live(select_sql)
                    _HOOKS.pop(id(conn), None)
                    for name in list(mgr.get_catalog()):
                        mgr.drop_view(name)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""docs/examples/event-counting.md, executed natively.

The page counts page views per page per second, minute, hour and day with four
GROUP BY views. This module takes every `sql file=NAME` block of the page (the
single source of the tested SQL), registers the views with the command line on
SQLite, PostgreSQL, MySQL and MariaDB, and compares each materialized view with
the original view definition on the same data:

* two databases per engine hold the same base table; the first has the views
  registered by `matview_sync.py --apply`, the second has the page's original
  `CREATE VIEW` statements and no matview objects (the oracle: the original view
  run natively by the engine, never the generated SQL or the backing tables);
* every statement of the page's demo script, then 220 seeded random steps
  (inserts, multi-row and duplicate-timestamp inserts, bulk copies, deletes,
  updates of page and time across second/minute/hour/day boundaries, midnight,
  a leap day, the year boundary and 1969/1970, no-op updates, committed and
  rolled-back transactions) run on both databases, and after every step the two
  databases must hold identical base rows and every view must return identical
  rows (multiplicities, Python values and types) and identical result column
  types;
* the oracle shares the page's SQL with the registered views, so a wrong bucket expression on the page
  would pass the comparison above; therefore every check also computes, in Python, the bucket of each
  stored event (datetime arithmetic: truncation to the second, minute, hour or day) and requires the
  registered view to hold exactly the per-(page, bucket) counts of that computation, and views with an
  injected wrong bucket expression (minute truncated to the hour, day boundary shifted by one tick) are
  shown to fail it;
* writer and reader sessions use different session time zones;
* the NULL variants (nullable page and time), the ISO-text SQLite variant and
  the PostgreSQL `timestamptz` variant are run the same way, and the refusals
  the page documents (unguarded `strftime`, two-argument `date_trunc` on
  `timestamptz`, a view over a materialized view) are asserted;
* on PostgreSQL, MySQL and MariaDB the hot-bucket statements of the page are
  checked with independent sessions and the engine's own lock-wait evidence:
  writers of the same page and day wait for each other, writers of different
  pages do not, and a crossed order of buckets never leaves a view unequal to
  its definition (a deadlock victim is retried by the application).

SQLite always runs; PostgreSQL needs POSTGRES_DSN, MySQL or MariaDB (detected
from the server) needs MYSQL_DSN; each is skipped without its DSN.
"""

from __future__ import annotations

import calendar
import datetime as dt
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse, urlunparse

from sqlglot import Dialect as SqlglotDialect
from sqlglot import TokenType

from test_readme_examples import parse_blocks

ROOT = Path(__file__).resolve().parent
PAGE = ROOT / "docs" / "examples" / "event-counting.md"
MYSQL_FLAG = ["--accept-limitation", "MYSQL_NO_TRUNCATE_TRIGGER"]
GRANULARITIES = ("second", "minute", "hour", "day")
VIEWS = tuple(f"views_per_{g}" for g in GRANULARITIES)
RANDOM_STEPS = 220
VARIANT_STEPS = 60
SEEDS = (20261215,)
PAGES = ("/home", "/Home", "/pricing", "/docs", "/blog/ü", "/")
WAIT_S = 30
# What `diff` announces for every view on every engine (quoted by the page).
ALGEBRAIC = ("algebraic_delta", "Tier 1 algebraic delta maintenance: single-table O(1) incremental aggregates.")


# -- the page ------------------------------------------------------------------------------------------------------


def page_files() -> Dict[str, str]:
    """Every `sql file=NAME` block of the page, by name."""
    files = {}
    for block in parse_blocks(PAGE.read_text(encoding="utf-8")):
        name = block.attr_value("file")
        if name is not None:
            files[name] = block.body
    return files


FILES = page_files()


def split_statements(sql: str, dialect: str) -> List[str]:
    """The statements of a script, as the original text (token offsets, no SQL text matching)."""
    out: List[str] = []
    start: Optional[int] = None
    end = 0
    for tok in SqlglotDialect.get_or_raise(dialect).tokenize(sql):
        if tok.token_type == TokenType.SEMICOLON:
            if start is not None:
                out.append(sql[start:end])
                start = None
        else:
            if start is None:
                start = tok.start
            end = tok.end + 1
    if start is not None:
        out.append(sql[start:end])
    return out


class PageTest(unittest.TestCase):
    def test_page_has_every_block_the_tests_use(self) -> None:
        wanted = {
            f"{prefix}.{kind}.sql"
            for prefix, kinds in {
                "sqlite": ("schema", "views", "demo"),
                "sqlite-text": ("schema", "views", "refused"),
                "postgres": ("schema", "views", "demo"),
                "postgres-tz": ("schema", "views", "refused"),
                "mysql": ("schema", "views", "demo"),
            }.items()
            for kind in kinds
        }
        self.assertEqual((wanted | {"mariadb.schema.sql", "sqlite.stacked.sql"}) - set(FILES), set())
        for name, dialect in (("sqlite", "sqlite"), ("sqlite-text", "sqlite"), ("postgres", "postgres"), ("postgres-tz", "postgres"), ("mysql", "mysql")):
            statements = split_statements(FILES[f"{name}.views.sql"], dialect)
            self.assertEqual([s.split("\n")[0] for s in statements], [f"CREATE VIEW {v} AS" for v in VIEWS], name)

    def test_documented_commands_name_the_flags_the_tests_use(self) -> None:
        text = PAGE.read_text(encoding="utf-8")
        self.assertIn("--accept-limitation " + MYSQL_FLAG[1], text)
        self.assertIn("--check-drift", text)

    def test_splitter_keeps_statement_text_and_drops_comments_between_statements(self) -> None:
        sql = "-- c; one\nINSERT INTO t VALUES (1, ';'); -- tail\nBEGIN;\nUPDATE t SET a = 2;"
        self.assertEqual(split_statements(sql, "sqlite"), ["INSERT INTO t VALUES (1, ';')", "BEGIN", "UPDATE t SET a = 2"])


# -- engines -------------------------------------------------------------------------------------------------------


def truncate(value: dt.datetime, granularity: str) -> dt.datetime:
    """The start of the second, minute, hour or day containing `value` (calendar arithmetic, no SQL)."""
    keep = {"second": {}, "minute": {"second": 0}, "hour": {"minute": 0, "second": 0}, "day": {"hour": 0, "minute": 0, "second": 0}}
    return value.replace(microsecond=0, **keep[granularity])


class Engine:
    """One native engine: how to create the two databases, connect, and spell timestamps."""

    name = ""
    sqlglot_dialect = ""
    prefix = ""  # the page's file-name prefix
    param = "%s"
    begin = "BEGIN"
    cli_flags: List[str] = []

    @property
    def schema_file(self) -> str:
        return f"{self.prefix}.schema.sql"

    def create_pair(self) -> Tuple[str, str]:
        raise NotImplementedError

    def drop_pair(self, pair: Tuple[str, str]) -> None:
        raise NotImplementedError

    def connect(self, target: str, role: str):
        """role: 'writer' or 'reader'; they use different session time zones."""
        raise NotImplementedError

    def cli_target(self, target: str) -> str:
        return target

    def timestamp(self, value: dt.datetime) -> Any:
        return value

    def odd_times(self) -> List[Any]:
        return []

    def bucket(self, value: Any, granularity: str) -> Any:
        """The bucket the page promises for a stored time, computed in Python, in the type the view returns."""
        raise NotImplementedError

    def version(self) -> str:
        raise NotImplementedError

    def column_types(self, conn, view: str) -> List[Tuple[Any, ...]]:
        return []


class SqliteEngine(Engine):
    name = "sqlite"
    sqlglot_dialect = "sqlite"
    prefix = "sqlite"
    param = "?"

    def __init__(self, text: bool = False) -> None:
        self.text = text
        self.prefix = "sqlite-text" if text else "sqlite"
        self.tmp = Path(tempfile.mkdtemp(prefix="ex-events-"))

    def create_pair(self) -> Tuple[str, str]:
        n = uuid.uuid4().hex[:8]
        return str(self.tmp / f"{n}-mv.db"), str(self.tmp / f"{n}-live.db")

    def drop_pair(self, pair: Tuple[str, str]) -> None:
        for path in pair:
            for suffix in ("", "-wal", "-shm", "-journal"):
                Path(path + suffix).unlink(missing_ok=True)

    def connect(self, target: str, role: str):
        conn = sqlite3.connect(target, isolation_level=None, timeout=30)
        conn.execute("PRAGMA recursive_triggers = ON")
        return conn

    def timestamp(self, value: dt.datetime) -> Any:
        if self.text:
            return value.isoformat(sep=" ")
        return calendar.timegm(value.utctimetuple())

    def odd_times(self) -> List[Any]:
        if self.text:  # clock keywords and invalid dates are data the live view must read as NULL
            return ["now", "localtime", "subsec", "subsecond", "2024-02-30 00:00:00", "2024-03-01 25:00:00", " 2024-03-01", "2024-03-01T12:00:00Z", "12:34:56", ""]
        return [0, -1, -86400, 2**40, 2**62]

    # Stored text SQLite reads as a time (or not): the documented formats, not what the page's SQL returns.
    TEXT_TIMES: Dict[str, Optional[dt.datetime]] = {
        "now": None, "localtime": None, "subsec": None, "subsecond": None, "": None,  # keywords: NULL once guarded
        "2024-02-30 00:00:00": dt.datetime(2024, 3, 1),  # a day past the month's end rolls over
        "2024-03-01 25:00:00": None, " 2024-03-01": None,
        "2024-03-01T12:00:00Z": dt.datetime(2024, 3, 1, 12),
        "12:34:56": dt.datetime(2000, 1, 1, 12, 34, 56),  # a bare time is on 2000-01-01
    }
    TEXT_FORMATS = {"second": "%Y-%m-%d %H:%M:%S", "minute": "%Y-%m-%d %H:%M:00", "hour": "%Y-%m-%d %H:00:00", "day": "%Y-%m-%d"}
    SECONDS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}

    def bucket(self, value: Any, granularity: str) -> Any:
        if value is None:
            return None
        if not self.text:
            unit = self.SECONDS[granularity]
            # SQL integer division truncates toward zero (the page documents it for negative times).
            return value // unit * unit if value >= 0 else -(-value // unit) * unit
        when = self.TEXT_TIMES[value] if value in self.TEXT_TIMES else dt.datetime.fromisoformat(value)
        return None if when is None else when.strftime(self.TEXT_FORMATS[granularity])

    def version(self) -> str:
        return "sqlite " + sqlite3.sqlite_version


def _dsn_with_db(dsn: str, database: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path="/" + database))


class PostgresEngine(Engine):
    name = "postgres"
    sqlglot_dialect = "postgres"

    def __init__(self, dsn: str, tz: bool = False) -> None:
        self.dsn = dsn
        self.tz = tz
        self.prefix = "postgres-tz" if tz else "postgres"

    def _admin(self):
        import psycopg2

        conn = psycopg2.connect(self.dsn)
        conn.autocommit = True
        return conn

    def create_pair(self) -> Tuple[str, str]:
        n = "ex_events_" + uuid.uuid4().hex[:10]
        admin = self._admin()
        for db in (n + "_mv", n + "_live"):
            admin.cursor().execute(f'CREATE DATABASE "{db}"')
        admin.close()
        return _dsn_with_db(self.dsn, n + "_mv"), _dsn_with_db(self.dsn, n + "_live")

    def drop_pair(self, pair: Tuple[str, str]) -> None:
        admin = self._admin()
        for target in pair:
            admin.cursor().execute(f'DROP DATABASE IF EXISTS "{urlparse(target).path.lstrip("/")}" WITH (FORCE)')
        admin.close()

    def connect(self, target: str, role: str):
        import psycopg2

        conn = psycopg2.connect(target)
        conn.autocommit = True
        zone = "Asia/Kolkata" if role == "writer" else "America/Los_Angeles"
        conn.cursor().execute(f"SET TimeZone = '{zone}'")
        return conn

    def timestamp(self, value: dt.datetime) -> Any:
        return value.replace(tzinfo=dt.timezone.utc) if self.tz else value

    def bucket(self, value: Any, granularity: str) -> Any:
        if value is None:
            return None
        if self.tz:  # the instant, cut in UTC
            return truncate(value.astimezone(dt.timezone.utc), granularity).replace(tzinfo=dt.timezone.utc)
        return truncate(value, granularity)

    def version(self) -> str:
        conn = self._admin()
        cur = conn.cursor()
        cur.execute("SHOW server_version")
        row = cur.fetchone()
        assert row is not None
        out = "postgres " + row[0]
        conn.close()
        return out

    def column_types(self, conn, view: str) -> List[Tuple[Any, ...]]:
        cur = conn.cursor()
        cur.execute(
            "SELECT attname, format_type(atttypid, atttypmod) FROM pg_attribute "
            "WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped ORDER BY attnum",
            (view,),
        )
        return list(cur.fetchall())


class MysqlEngine(Engine):
    name = "mysql"
    sqlglot_dialect = "mysql"
    prefix = "mysql"
    begin = "START TRANSACTION"
    cli_flags = MYSQL_FLAG

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.parsed = urlparse(dsn)
        self.mariadb = self.version().startswith("mariadb")

    @property
    def schema_file(self) -> str:
        return "mariadb.schema.sql" if self.mariadb else "mysql.schema.sql"

    def _connect(self, database: Optional[str], autocommit: bool = True):
        import pymysql

        return pymysql.connect(
            host=self.parsed.hostname or "127.0.0.1",
            port=self.parsed.port or 3306,
            user=self.parsed.username or "root",
            password=self.parsed.password or "",
            database=database,
            autocommit=autocommit,
        )

    def create_pair(self) -> Tuple[str, str]:
        n = "ex_events_" + uuid.uuid4().hex[:10]
        admin = self._connect(None)
        for db in (n + "_mv", n + "_live"):
            admin.cursor().execute(f"CREATE DATABASE `{db}`")
        admin.close()
        return _dsn_with_db(self.dsn, n + "_mv"), _dsn_with_db(self.dsn, n + "_live")

    def drop_pair(self, pair: Tuple[str, str]) -> None:
        admin = self._connect(None)
        for target in pair:
            admin.cursor().execute(f"DROP DATABASE IF EXISTS `{urlparse(target).path.lstrip('/')}`")
        admin.close()

    def connect(self, target: str, role: str):
        conn = self._connect(urlparse(target).path.lstrip("/"))
        conn.cursor().execute("SET time_zone = %s", ("+05:30" if role == "writer" else "-08:00",))
        return conn

    def bucket(self, value: Any, granularity: str) -> Any:
        if value is None:
            return None
        cut = truncate(value, granularity)
        return cut.date() if granularity == "day" else cut

    def version(self) -> str:
        conn = self._connect(None)
        cur = conn.cursor()
        cur.execute("SELECT VERSION()")
        row = cur.fetchone()
        assert row is not None
        out = row[0]
        conn.close()
        return ("mariadb " if "MariaDB" in out else "mysql ") + out

    # No catalog comparison: information_schema spells the columns of a table and of a view differently
    # (MariaDB: `bigint(20)` vs `bigint(21)`, `datetime` vs `datetime /* mariadb-5.3 */`) with the same result types,
    # which the DB-API description (type code and scale) compared by `Pair` already pins.


def native_engines() -> List[Engine]:
    engines: List[Engine] = [SqliteEngine()]
    if os.environ.get("POSTGRES_DSN"):
        engines.append(PostgresEngine(os.environ["POSTGRES_DSN"]))
    if os.environ.get("MYSQL_DSN"):
        engines.append(MysqlEngine(os.environ["MYSQL_DSN"]))
    return engines


# -- one registered database next to its oracle ------------------------------------------------------------------


def run_cli(*args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in ("POSTGRES_DSN", "MYSQL_DSN")}
    return subprocess.run(
        [sys.executable, str(ROOT / "matview_sync.py"), *args], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300
    )


def exact(value: Any) -> Tuple[str, Any]:
    """Canonical exact form: the Python type and the value (floats bit for bit)."""
    if isinstance(value, float):
        return ("float", value.hex())
    return (type(value).__name__, value)


class Pair:
    """The registered database (`mv`) and its oracle (`live`: the page's original views, no matview objects)."""

    def __init__(self, engine: Engine, schema: str, views: str) -> None:
        self.engine = engine
        self.schema_sql = schema
        self.views_sql = views
        self.pair = engine.create_pair()
        self.mv_target, self.live_target = self.pair
        self.tmp = Path(tempfile.mkdtemp(prefix="ex-events-sql-"))
        (self.tmp / "schema.sql").write_text(schema, encoding="utf-8")
        (self.tmp / "views.sql").write_text(views, encoding="utf-8")
        self.register()
        self.mv_w = engine.connect(self.mv_target, "writer")
        self.live_w = engine.connect(self.live_target, "writer")
        self.mv_r = engine.connect(self.mv_target, "reader")
        self.live_r = engine.connect(self.live_target, "reader")
        for stmt in split_statements(schema, engine.sqlglot_dialect) + split_statements(views, engine.sqlglot_dialect):
            self.live_w.cursor().execute(stmt)
        self.step = 0
        # One read of all four views (rows tagged with their granularity) halves the round trips of a step.
        self.all_views = " UNION ALL ".join(f"SELECT '{g}', page, bucket, views FROM views_per_{g}" for g in GRANULARITIES)

    def register(self) -> None:
        target = self.engine.cli_target(self.mv_target)
        res = run_cli("--db", target, "--schema", str(self.tmp / "schema.sql"), "--view", str(self.tmp / "views.sql"), "--apply", *self.engine.cli_flags)
        assert res.returncode == 0, f"registration failed:\n{res.stdout}\n{res.stderr[-3000:]}"
        assert "exact result required" not in res.stderr, f"registration announced a fallback:\n{res.stderr[-3000:]}"
        assert "relaxed result allowed" not in res.stderr, res.stderr[-3000:]

    def close(self) -> None:
        for conn in (self.mv_w, self.live_w, self.mv_r, self.live_r):
            conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.engine.drop_pair(self.pair)

    # statements run identically on both databases
    def both(self, sql: str, params: Sequence[Any] = ()) -> None:
        counts = []
        for conn in (self.mv_w, self.live_w):
            cur = conn.cursor()
            cur.execute(sql, tuple(params))
            counts.append(cur.rowcount)
        assert counts[0] == counts[1], f"{sql!r} {params!r} affected {counts[0]} rows with the views and {counts[1]} without"

    def mirror(self, sql: str, params: Sequence[Any] = ()) -> None:
        """Apply to the oracle only a statement that an independent session already ran on the registered database."""
        self.live_w.cursor().execute(sql, tuple(params))

    def read(self, conn, sql: str) -> Tuple[List[Tuple[Any, ...]], List[Tuple[Any, ...]]]:
        cur = conn.cursor()
        cur.execute(sql)
        rows = cur.fetchall()
        description = [(c[0], c[1], c[5]) for c in cur.description]  # name, type code, scale
        return list(rows), description

    def snapshot(self, mv_conn, live_conn, same_ids: bool = True) -> None:
        """The two databases must hold the same base rows and every view the same result.

        `same_ids` is False when concurrent sessions committed in an order the oracle could not copy: the ids then
        differ, the events (page, time, user) do not."""
        base = "SELECT id, page, viewed_at, user_id FROM page_views ORDER BY id"
        mv_rows, _ = self.read(mv_conn, base)
        live_rows, _ = self.read(live_conn, base)
        if not same_ids:
            mv_rows, live_rows = Counter(r[1:] for r in mv_rows), Counter(r[1:] for r in live_rows)  # type: ignore[assignment]
        assert mv_rows == live_rows, f"step {self.step}: the base tables diverged (a test bug)"
        if self.step == 0:  # result types per view (the combined read below unifies the bucket types)
            for view in VIEWS:
                query = f"SELECT page, bucket, views FROM {view} LIMIT 0"
                assert self.read(mv_conn, query)[1] == self.read(live_conn, query)[1], f"{view} result column types differ"
                a, b = self.engine.column_types(mv_conn, view), self.engine.column_types(live_conn, view)
                assert a == b, f"{view} catalog column types differ: {a} vs {b}"
        got, _ = self.read(mv_conn, self.all_views)
        want, _ = self.read(live_conn, self.all_views)
        got_set = Counter(tuple(exact(v) for v in row) for row in got)
        want_set = Counter(tuple(exact(v) for v in row) for row in want)
        assert got_set == want_set, (
            f"step {self.step}: a view differs from the original definition\n"
            f"  materialized only: {sorted((got_set - want_set).items(), key=repr)[:6]}\n"
            f"  original only:     {sorted((want_set - got_set).items(), key=repr)[:6]}"
        )

        self.independent_bucket_check(mv_conn)

    def independent_bucket_check(self, mv_conn) -> None:
        """Each registered view holds exactly the per-(page, bucket) counts that Python computes from the stored
        events. The oracle shares the page's SQL, so only this notices a wrong bucket expression on the page."""
        events, _ = self.read(mv_conn, "SELECT page, viewed_at FROM page_views")
        for granularity, view in zip(GRANULARITIES, VIEWS):
            expected = Counter((page, self.engine.bucket(when, granularity)) for page, when in events)
            want = Counter({tuple(exact(v) for v in (page, bucket, n)): 1 for (page, bucket), n in expected.items()})
            rows, _ = self.read(mv_conn, f"SELECT page, bucket, views FROM {view}")
            got = Counter(tuple(exact(v) for v in row) for row in rows)
            assert got == want, (
                f"step {self.step}: independent bucket check: {view} differs from the buckets computed in Python from the events\n"
                f"  view only:     {sorted((got - want).items(), key=repr)[:6]}\n"
                f"  computed only: {sorted((want - got).items(), key=repr)[:6]}"
            )
    def check(self, same_ids: bool = True) -> None:
        self.snapshot(self.mv_r, self.live_r, same_ids)
        self.step += 1

    def check_in_transaction(self) -> None:
        """Inside an open transaction the writer sessions read their own changes."""
        self.snapshot(self.mv_w, self.live_w)
        self.step += 1

    def cli_json(self, *args: str) -> Any:
        res = run_cli(*args, "--json", *self.engine.cli_flags)
        assert res.returncode == 0, res.stderr[-2000:]
        return json.loads(res.stdout)

    def plans(self) -> Dict[str, Tuple[str, str]]:
        """Strategy and the planner's announced reason, per view (`diff --json`)."""
        out = self.cli_json("diff", "--db", self.engine.cli_target(self.mv_target), "--view", str(self.tmp / "views.sql"))
        return {name: (v["diagnostics"]["strategy"], v["diagnostics"]["selection_reason"]) for name, v in out["views"].items()}

    def drift(self) -> Dict[str, str]:
        res = run_cli("--db", self.engine.cli_target(self.mv_target), "--check-drift")
        assert res.returncode == 0, res.stderr[-2000:]
        return json.loads(res.stdout)


# -- random event streams ------------------------------------------------------------------------------------------

_ANCHORS = (
    dt.datetime(2024, 2, 29, 23, 59, 59, 999999),  # leap day, last microsecond
    dt.datetime(2024, 3, 1, 0, 0, 0),  # midnight
    dt.datetime(2024, 3, 1, 12, 0, 0),  # the demo's hour
    dt.datetime(2024, 3, 1, 12, 59, 59, 999999),
    dt.datetime(2023, 12, 31, 23, 59, 59),  # year boundary
    dt.datetime(2024, 1, 1, 0, 0, 0),
    dt.datetime(2000, 2, 29, 12, 0, 0),
    dt.datetime(1999, 12, 31, 23, 59, 59, 500000),
    dt.datetime(1970, 1, 1, 0, 0, 0),
    dt.datetime(1969, 12, 31, 23, 59, 59),  # a negative Unix time
)


class Stream:
    """Seeded random DML for one `Pair`; every statement goes to both databases."""

    def __init__(self, pair: Pair, seed: int, nullable: bool) -> None:
        self.pair = pair
        self.engine = pair.engine
        self.rnd = random.Random(seed)
        self.nullable = nullable
        self.p = self.engine.param

    def when(self) -> Any:
        rnd = self.rnd
        if self.nullable and rnd.random() < 0.1:
            return None
        odd = self.engine.odd_times()
        if odd and rnd.random() < 0.06:
            return rnd.choice(odd)
        if rnd.random() < 0.55:
            base = rnd.choice(_ANCHORS) + dt.timedelta(seconds=rnd.choice((-3600, -60, -1, 0, 0, 1, 60, 3600, 86400)))
        else:
            base = dt.datetime(2024, 3, 1) + dt.timedelta(seconds=rnd.randrange(3 * 86400))
        micro = 0 if isinstance(self.engine, SqliteEngine) or rnd.random() < 0.5 else rnd.choice((0, 1, 500000, 999999, rnd.randrange(1000000)))
        return self.engine.timestamp(base.replace(microsecond=micro))

    def page(self) -> Optional[str]:
        if self.nullable and self.rnd.random() < 0.1:
            return None
        return self.rnd.choice(PAGES)

    def ids(self) -> List[int]:
        return [r[0] for r in self.pair.read(self.pair.mv_w, "SELECT id FROM page_views ORDER BY id")[0]]

    def operation(self) -> List[Tuple[str, Tuple[Any, ...]]]:
        rnd, p = self.rnd, self.p
        ins = f"INSERT INTO page_views (page, viewed_at, user_id) VALUES ({p}, {p}, {p})"
        ids = self.ids()
        kind = rnd.choices(
            ("insert", "multi", "dup", "bulk", "delete_id", "delete_page", "move_time", "move_page", "move_both", "other", "noop", "retention"),
            weights=(24, 9, 6, 4, 10, 4, 12, 8, 4, 3, 4, 3),
        )[0]
        if kind in ("delete_id", "move_time", "move_page", "move_both", "other", "noop") and not ids:
            kind = "insert"
        if kind == "insert":
            return [(ins, (self.page(), self.when(), rnd.randrange(5)))]
        if kind == "multi":
            return [(ins, (self.page(), self.when(), rnd.randrange(5))) for _ in range(rnd.randrange(2, 7))]
        if kind == "dup":
            page, when = self.page(), self.when()
            return [(ins, (page, when, rnd.randrange(5))) for _ in range(rnd.randrange(2, 6))]
        if kind == "bulk":
            if len(ids) > 120:
                return [(f"DELETE FROM page_views WHERE id < {p}", (ids[len(ids) // 2],))]
            return [(f"INSERT INTO page_views (page, viewed_at, user_id) SELECT page, viewed_at, user_id FROM page_views WHERE page = {p}", (rnd.choice(PAGES),))]
        target = rnd.choice(ids) if ids else None
        if kind == "delete_id":
            return [(f"DELETE FROM page_views WHERE id = {p}", (target,))]
        if kind == "delete_page":
            return [(f"DELETE FROM page_views WHERE page = {p}", (rnd.choice(PAGES),))]
        if kind == "move_time":
            return [(f"UPDATE page_views SET viewed_at = {p} WHERE id = {p}", (self.when(), target))]
        if kind == "move_page":
            return [(f"UPDATE page_views SET page = {p} WHERE id = {p}", (self.page(), target))]
        if kind == "move_both":
            return [(f"UPDATE page_views SET page = {p}, viewed_at = {p} WHERE id = {p}", (self.page(), self.when(), target))]
        if kind == "other":
            return [(f"UPDATE page_views SET user_id = {p} WHERE id = {p}", (rnd.randrange(9), target))]
        if kind == "noop":
            return [(f"UPDATE page_views SET page = page, viewed_at = viewed_at WHERE id = {p}", (target,))]
        # retention: everything older than a random anchor
        return [(f"DELETE FROM page_views WHERE viewed_at < {p}", (self.engine.timestamp(rnd.choice(_ANCHORS)),))]

    def run(self, steps: int) -> None:
        pair, rnd = self.pair, self.rnd
        for _ in range(steps):
            ops = self.operation()
            mode = rnd.choices(("auto", "commit", "rollback"), weights=(78, 10, 12))[0] if len(ops) == 1 or rnd.random() < 0.5 else "auto"
            if mode == "auto":
                for sql, params in ops:
                    pair.both(sql, params)
                pair.check()
                continue
            if mode == "commit":
                extra = [op for _ in range(rnd.randrange(1, 3)) for op in self.operation()]
            else:
                extra = []
            for conn in (pair.mv_w, pair.live_w):
                conn.cursor().execute(self.engine.begin)
            for sql, params in ops + extra:
                pair.both(sql, params)
            pair.check_in_transaction()
            end = "ROLLBACK" if mode == "rollback" else "COMMIT"
            for conn in (pair.mv_w, pair.live_w):
                conn.cursor().execute(end)
            pair.check()


def assert_comparison_detects_faults(test: unittest.TestCase, pair: Pair) -> None:
    """Sensitivity of the oracle: a counter that is one too high, and a counter row that is missing, in each
    backing table in turn (inside a transaction that is rolled back) must be reported by the comparison, and
    `--repair` restores equality after a fault that is committed."""
    pair.check()
    for view in VIEWS:
        store = f"__matview_store_{view}"
        newest = f"SELECT m FROM (SELECT MAX(views) AS m FROM {store}) AS x"
        for fault, sql in (
            ("one counter too high", f"UPDATE {store} SET views = views + 1 WHERE views = ({newest})"),
            ("a counter row missing", f"DELETE FROM {store} WHERE views = ({newest})"),
        ):
            with test.subTest(view=view, fault=fault):
                cur = pair.mv_w.cursor()
                cur.execute(pair.engine.begin)
                cur.execute(sql)
                test.assertGreater(cur.rowcount, 0, "the fault changed nothing: the view is empty")
                with test.assertRaises(AssertionError):
                    pair.check_in_transaction()
                cur.execute("ROLLBACK")
                pair.check()
    pair.mv_w.cursor().execute(f"UPDATE __matview_store_views_per_day SET views = views + 1")
    with test.assertRaises(AssertionError):
        pair.check()
    repaired = run_cli("--db", pair.engine.cli_target(pair.mv_target), "--repair", *pair.engine.cli_flags)
    test.assertEqual(repaired.returncode, 0, repaired.stderr[-2000:])
    pair.check()


def demo_statements(engine: Engine) -> List[str]:
    return split_statements(FILES[f"{engine.prefix.split('-')[0]}.demo.sql"], engine.sqlglot_dialect)


def run_demo(pair: Pair) -> None:
    """Every statement of the page's demo script, compared after each one (inside the transaction too)."""
    in_transaction = False
    for stmt in demo_statements(pair.engine):
        word = stmt.split(None, 1)[0].upper()
        for conn in (pair.mv_w, pair.live_w):
            conn.cursor().execute(stmt)
        if word in ("BEGIN", "START"):
            in_transaction = True
            continue
        if word in ("ROLLBACK", "COMMIT"):
            in_transaction = False
            pair.check()
        elif in_transaction:
            pair.check_in_transaction()
        else:
            pair.check()


# -- the tests -----------------------------------------------------------------------------------------------------


def registered(engine: Engine) -> Pair:
    prefix = engine.prefix
    return Pair(engine, FILES[engine.schema_file], FILES[f"{prefix}.views.sql"])


class NativeExample(unittest.TestCase):
    """The page's schema, views and demo on every available engine."""

    engines: List[Engine] = []

    @classmethod
    def setUpClass(cls) -> None:
        cls.engines = native_engines()

    def test_engines_are_native(self) -> None:
        # Verify the actual server products rather than trusting the DSN labels.
        for engine in self.engines:
            version = engine.version()
            print(f"event counting runs natively on {version}", file=sys.stderr)
            self.assertTrue(version.split()[0] in ("sqlite", "postgres", "mysql", "mariadb"), version)

    def test_register_demo_and_random_dml_match_the_original_views(self) -> None:
        for engine in self.engines:
            for seed in SEEDS:
                with self.subTest(engine=engine.name, seed=seed):
                    pair = registered(engine)
                    try:
                        pair.check()
                        self.assertEqual(pair.plans(), {v: ALGEBRAIC for v in VIEWS})
                        self.assertEqual(pair.drift(), {v: "ok" for v in VIEWS})
                        run_demo(pair)
                        Stream(pair, seed, nullable=False).run(RANDOM_STEPS)
                        self.assertEqual(pair.drift(), {v: "ok" for v in VIEWS})
                        assert_comparison_detects_faults(self, pair)
                    finally:
                        pair.close()

    def test_nullable_page_and_time(self) -> None:
        # The page's schema with `page` and `viewed_at` nullable: NULL group keys and NULL interval starts.
        for engine in self.engines:
            with self.subTest(engine=engine.name):
                schema = FILES[engine.schema_file]
                nullable = "".join(
                    line.replace(" NOT NULL", "") if line.lstrip().startswith(("page ", "viewed_at ")) else line
                    for line in schema.splitlines(True)
                )
                self.assertEqual(nullable.count("NOT NULL"), 0)
                pair = Pair(engine, nullable, FILES[f"{engine.prefix}.views.sql"])
                try:
                    pair.check()
                    Stream(pair, SEEDS[0] + 1, nullable=True).run(VARIANT_STEPS)
                finally:
                    pair.close()


def _lock_helpers():
    # Imported lazily: the SQLite-only run needs neither the driver modules nor the heavy test module.
    from matview_sync import Dialect
    from test_avg_concurrent_maintenance import _session_id, _wait_until_lock_waiting

    return Dialect, _session_id, _wait_until_lock_waiting


class HotBuckets(unittest.TestCase):
    """Concurrent writers of the same page and interval share counter rows (one hot row per page and day),
    writers of different pages do not; the views equal their definitions whatever the outcome."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.engines = [e for e in native_engines() if e.name != "sqlite"]
        if not cls.engines:
            raise unittest.SkipTest("POSTGRES_DSN or MYSQL_DSN is not set")
        # One registered pair per engine for the three scenarios: each ends with the views equal to their
        # definitions, so the next starts from a consistent state (registering costs seconds on MySQL).
        cls.pairs: Dict[str, Pair] = {}
        for engine in cls.engines:
            try:
                cls.pairs[engine.name] = registered(engine)
            except BaseException:
                cls.tearDownClass()
                raise

    @classmethod
    def tearDownClass(cls) -> None:
        for pair in getattr(cls, "pairs", {}).values():
            pair.close()

    def insert(self, engine: Engine, page: str, second: int) -> Tuple[str, Tuple[Any, ...]]:
        p = engine.param
        when = dt.datetime(2024, 3, 1, 12, 0, second)
        return f"INSERT INTO page_views (page, viewed_at, user_id) VALUES ({p}, {p}, 1)", (page, engine.timestamp(when))

    def with_pair(self, body: Callable[[Engine, Pair], None]) -> None:
        for engine in self.engines:
            with self.subTest(engine=engine.name):
                body(engine, self.pairs[engine.name])

    def test_same_page_and_day_writers_wait_for_each_other(self) -> None:
        Dialect, session_id, wait_until_lock_waiting = _lock_helpers()

        def body(engine: Engine, pair: Pair) -> None:
            dialect = Dialect.POSTGRES if engine.name == "postgres" else Dialect.MYSQL
            first, second = engine.connect(pair.mv_target, "writer"), engine.connect(pair.mv_target, "writer")
            first_sql, second_sql = self.insert(engine, "/home", 0), self.insert(engine, "/home", 30)  # same minute, hour and day
            # Session ids first: the helper commits, which would release the locks of an open transaction.
            first_sid, second_sid = session_id(dialect, first), session_id(dialect, second)
            first.cursor().execute(engine.begin)
            first.cursor().execute(*first_sql)
            done, errors = threading.Event(), []

            def blocked_writer() -> None:
                try:
                    second.cursor().execute(*second_sql)
                except Exception as exc:  # reported below
                    errors.append(exc)
                finally:
                    done.set()

            thread = threading.Thread(target=blocked_writer)
            thread.start()
            try:
                wait_until_lock_waiting(dialect, pair.mv_r, second_sid, done, blocker_sid=first_sid)
                self.assertFalse(done.is_set(), "the second writer finished while the first still held the counters")
            finally:
                first.cursor().execute("COMMIT")
                thread.join(WAIT_S)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            pair.mirror(*first_sql)
            pair.mirror(*second_sql)
            pair.check(same_ids=False)
            first.close()
            second.close()

        self.with_pair(body)

    def test_writers_of_different_pages_do_not_wait(self) -> None:
        def body(engine: Engine, pair: Pair) -> None:
            first, second = engine.connect(pair.mv_target, "writer"), engine.connect(pair.mv_target, "writer")
            first_sql, second_sql = self.insert(engine, "/home", 0), self.insert(engine, "/pricing", 0)
            # A regression that made the second insert wait must fail the test, not hang it.
            second.cursor().execute("SET lock_timeout = '20s'" if engine.name == "postgres" else "SET innodb_lock_wait_timeout = 20")
            events = "SELECT COUNT(*) FROM page_views"
            before = pair.read(pair.mv_r, events)[0][0][0]
            first.cursor().execute(engine.begin)
            first.cursor().execute(*first_sql)
            # The second insert completes (autocommit) while the first transaction is still open: a wait would hang
            # until the engine's lock timeout and fail the statement.
            second.cursor().execute(*second_sql)
            self.assertEqual(pair.read(pair.mv_r, events)[0][0][0], before + 1)  # only the committed event is visible
            first.cursor().execute("COMMIT")
            pair.mirror(*first_sql)
            pair.mirror(*second_sql)
            pair.check(same_ids=False)
            first.close()
            second.close()

        self.with_pair(body)

    def test_crossed_order_of_buckets_is_a_deadlock_victim_or_nothing_and_never_a_divergence(self) -> None:
        Dialect, session_id, wait_until_lock_waiting = _lock_helpers()

        def body(engine: Engine, pair: Pair) -> None:
            dialect = Dialect.POSTGRES if engine.name == "postgres" else Dialect.MYSQL
            a, b = engine.connect(pair.mv_target, "writer"), engine.connect(pair.mv_target, "writer")
            a1, a2 = self.insert(engine, "/home", 0), self.insert(engine, "/pricing", 1)
            b1, b2 = self.insert(engine, "/pricing", 2), self.insert(engine, "/home", 3)
            sids = {"a": session_id(dialect, a), "b": session_id(dialect, b)}  # before the transactions: the helper commits
            for conn in (a, b):
                conn.cursor().execute(engine.begin)
            a.cursor().execute(*a1)
            b.cursor().execute(*b1)
            outcome: Dict[str, Optional[BaseException]] = {}

            def run(name: str, conn, sql) -> None:
                try:
                    conn.cursor().execute(*sql)
                    outcome[name] = None
                except Exception as exc:
                    outcome[name] = exc

            a_done = threading.Event()
            thread = threading.Thread(target=lambda: (run("a", a, a2), a_done.set()))
            thread.start()
            try:
                wait_until_lock_waiting(dialect, pair.mv_r, sids["a"], a_done, blocker_sid=sids["b"])
            except AssertionError:
                if "a" not in outcome:  # no lock wait and no outcome: the interleaving was not reached
                    raise
            run("b", b, b2)
            thread.join(WAIT_S)
            self.assertFalse(thread.is_alive())
            victims = [name for name, exc in outcome.items() if exc is not None]
            for name in victims:
                self.assertTrue(self.is_deadlock(engine, outcome[name]), f"{name} failed with {outcome[name]!r}, not a deadlock")
            self.assertLessEqual(len(victims), 1)
            statements = {"a": (a1, a2), "b": (b1, b2)}
            for name, conn in (("a", a), ("b", b)):
                conn.cursor().execute("ROLLBACK" if name in victims else "COMMIT")
                if name not in victims:
                    for sql in statements[name]:
                        pair.mirror(*sql)
            pair.check(same_ids=False)
            print(f"crossed buckets on {engine.version()}: {'one writer was the deadlock victim' if victims else 'no deadlock'}", file=sys.stderr)
            a.close()
            b.close()

        self.with_pair(body)

    @staticmethod
    def is_deadlock(engine: Engine, exc: Optional[BaseException]) -> bool:
        if engine.name == "postgres":
            return getattr(exc, "pgcode", None) == "40P01"
        return bool(exc is not None and exc.args and exc.args[0] == 1213)


def views_script(expressions: Dict[str, str]) -> str:
    return "\n".join(
        f"CREATE VIEW views_per_{g} AS\nSELECT page, {expressions[g]} AS bucket, COUNT(*) AS views\nFROM page_views GROUP BY page, bucket;\n"
        for g in GRANULARITIES
    )


_SQLITE_GUARD = "viewed_at || ' '"
# Per engine variant: the correct bucket expressions (as on the page) and wrong ones to inject: the minute view
# truncating to the hour, and the day boundary shifted by one tick (one second, one microsecond).
_BUCKETS: Dict[str, Dict[str, str]] = {
    "sqlite": {"second": "viewed_at", "minute": "viewed_at / 60 * 60", "hour": "viewed_at / 3600 * 3600", "day": "viewed_at / 86400 * 86400"},
    "sqlite-text": {
        "second": f"strftime('%Y-%m-%d %H:%M:%S', {_SQLITE_GUARD})", "minute": f"strftime('%Y-%m-%d %H:%M:00', {_SQLITE_GUARD})",
        "hour": f"strftime('%Y-%m-%d %H:00:00', {_SQLITE_GUARD})", "day": f"strftime('%Y-%m-%d', {_SQLITE_GUARD})",
    },
    "postgres": {g: f"date_trunc('{g}', viewed_at)" for g in GRANULARITIES},
    "postgres-tz": {g: f"date_trunc('{g}', viewed_at, 'UTC')" for g in GRANULARITIES},
    "mysql": {
        "second": "CAST(DATE_FORMAT(viewed_at, '%Y-%m-%d %H:%i:%s') AS DATETIME)", "minute": "CAST(DATE_FORMAT(viewed_at, '%Y-%m-%d %H:%i:00') AS DATETIME)",
        "hour": "CAST(DATE_FORMAT(viewed_at, '%Y-%m-%d %H:00:00') AS DATETIME)", "day": "DATE(viewed_at)",
    },
}
_MINUTE_AS_HOUR = {"sqlite": _BUCKETS["sqlite"]["hour"], "sqlite-text": _BUCKETS["sqlite-text"]["hour"], "postgres": "date_trunc('hour', viewed_at)",
                   "postgres-tz": "date_trunc('hour', viewed_at, 'UTC')", "mysql": _BUCKETS["mysql"]["hour"]}
_DAY_SHIFTED = {"sqlite": "(viewed_at + 1) / 86400 * 86400", "postgres": "date_trunc('day', viewed_at + interval '1 microsecond')",
                "mysql": "DATE(viewed_at + INTERVAL 1 MICROSECOND)"}


class WrongBucketExpressions(unittest.TestCase):
    """The independent bucket check fails on views whose bucket expression is wrong (the oracle, which runs the
    same wrong SQL, still agrees with them), and passes on the page's own expressions."""

    def variants(self) -> List[Tuple[str, Engine]]:
        out: List[Tuple[str, Engine]] = [("sqlite", SqliteEngine()), ("sqlite-text", SqliteEngine(text=True))]
        if os.environ.get("POSTGRES_DSN"):
            out += [("postgres", PostgresEngine(os.environ["POSTGRES_DSN"])), ("postgres-tz", PostgresEngine(os.environ["POSTGRES_DSN"], tz=True))]
        if os.environ.get("MYSQL_DSN"):
            out.append(("mysql", MysqlEngine(os.environ["MYSQL_DSN"])))
        return out

    def test_page_expressions_are_what_the_check_accepts_and_wrong_ones_fail(self) -> None:
        for name, engine in self.variants():
            schema = FILES[engine.schema_file]
            faults = {"minute truncated to the hour": {**_BUCKETS[name], "minute": _MINUTE_AS_HOUR[name]}}
            if name in _DAY_SHIFTED:
                faults["day boundary shifted by one tick"] = {**_BUCKETS[name], "day": _DAY_SHIFTED[name]}
            # The correct expressions are the page's: the test's copy must say what the page says.
            self.assertEqual(views_script(_BUCKETS[name]).replace("\n", " ").split(), FILES[f"{engine.prefix}.views.sql"].replace("\n", " ").split(), name)
            for fault, expressions in faults.items():
                with self.subTest(variant=name, fault=fault):
                    pair = Pair(engine, schema, views_script(expressions))
                    try:
                        pair.check()  # no events yet
                        p = engine.param
                        sql = f"INSERT INTO page_views (page, viewed_at, user_id) VALUES ({p}, {p}, 1)"
                        for when in (dt.datetime(2024, 3, 1, 12, 34, 56), dt.datetime(2024, 2, 29, 23, 59, 59, 999999 if name != "sqlite" and name != "sqlite-text" else 0)):
                            pair.both(sql, ("/a", engine.timestamp(when)))
                        with self.assertRaisesRegex(AssertionError, "independent bucket check"):
                            pair.check()
                    finally:
                        pair.close()


class SqliteVariants(unittest.TestCase):
    def test_iso_text_with_guarded_strftime(self) -> None:
        engine = SqliteEngine(text=True)
        pair = registered(engine)
        try:
            pair.check()
            self.assertEqual(pair.plans(), {v: ALGEBRAIC for v in VIEWS})
            Stream(pair, SEEDS[0] + 2, nullable=False).run(VARIANT_STEPS)
        finally:
            pair.close()

    def test_unguarded_strftime_is_refused_with_the_clock_code(self) -> None:
        engine = SqliteEngine(text=True)
        pair_dir = Path(tempfile.mkdtemp(prefix="ex-events-refuse-"))
        try:
            (pair_dir / "schema.sql").write_text(FILES["sqlite-text.schema.sql"], encoding="utf-8")
            (pair_dir / "views.sql").write_text(FILES["sqlite-text.refused.sql"], encoding="utf-8")
            res = run_cli("--db", str(pair_dir / "x.db"), "--schema", str(pair_dir / "schema.sql"), "--view", str(pair_dir / "views.sql"), "--apply")
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("SQLITE_DATA_DEPENDENT_CLOCK", res.stderr)
            self.assertIn("viewed_at || ' '", FILES["sqlite-text.views.sql"])
        finally:
            shutil.rmtree(pair_dir, ignore_errors=True)
            del engine

    def test_a_view_over_a_materialized_view_is_refused(self) -> None:
        engine = SqliteEngine()
        pair = registered(engine)
        try:
            stacked = "CREATE VIEW views_per_day_from_hours AS\nSELECT page, bucket / 86400 * 86400 AS bucket, SUM(views) AS views FROM views_per_hour GROUP BY page, bucket / 86400 * 86400;\n"
            self.assertEqual(stacked.strip(), FILES["sqlite.stacked.sql"].strip())
            (pair.tmp / "stacked.sql").write_text(stacked, encoding="utf-8")
            res = run_cli("--db", pair.mv_target, "--view", str(pair.tmp / "stacked.sql"), "--apply")
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("does not reference any known base tables", res.stderr)
            self.assertEqual(pair.drift(), {v: "ok" for v in VIEWS})
        finally:
            pair.close()


@unittest.skipUnless(os.environ.get("POSTGRES_DSN"), "POSTGRES_DSN is not set")
class PostgresTimestamptz(unittest.TestCase):
    def test_utc_date_trunc_on_timestamptz(self) -> None:
        engine = PostgresEngine(os.environ["POSTGRES_DSN"], tz=True)
        pair = registered(engine)
        try:
            pair.check()
            self.assertEqual(pair.plans(), {v: ALGEBRAIC for v in VIEWS})
            Stream(pair, SEEDS[0] + 3, nullable=False).run(VARIANT_STEPS)
        finally:
            pair.close()

    def test_two_argument_date_trunc_on_timestamptz_is_refused(self) -> None:
        engine = PostgresEngine(os.environ["POSTGRES_DSN"], tz=True)
        pair = engine.create_pair()
        tmp = Path(tempfile.mkdtemp(prefix="ex-events-refuse-"))
        try:
            (tmp / "schema.sql").write_text(FILES["postgres-tz.schema.sql"], encoding="utf-8")
            (tmp / "views.sql").write_text(FILES["postgres-tz.refused.sql"], encoding="utf-8")
            res = run_cli("--db", pair[0], "--schema", str(tmp / "schema.sql"), "--view", str(tmp / "views.sql"), "--apply")
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("session-dependent", res.stderr)
            self.assertIn("Pass an explicit timezone as the 3rd argument", res.stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            engine.drop_pair(pair)


if __name__ == "__main__":
    unittest.main()

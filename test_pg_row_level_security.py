"""PostgreSQL row-level security on a source table.

A materialized view is one stored result for every reader, and its maintenance
recomputes (MIN/MAX extremes, group-scoped recomputes, full refreshes) read the
base rows as the *writer*. With row-level security enabled on a table the view
reads (directly, through a plain view, or as a partitioned table) the live view
itself returns different rows to different roles, so no stored result can equal
it for every reader: registration is refused with a remedy. The oracle of every
test is the original view executed natively, read by the table owner and by a
writer role.

Native: needs POSTGRES_DSN with a superuser (it creates and drops roles; the
role names carry a random tag, so concurrent runs on one server do not clash).
"""

from __future__ import annotations

import io
import os
import uuid
import warnings
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Sequence, Tuple

import psycopg2
import pytest
from psycopg2.extensions import parse_dsn

from matview import Dialect, MaterializedViewManager
from matview.cli import main as cli_main
from matview.engines import UnsupportedMaterializedViewError

POSTGRES_DSN = os.environ.get("POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not POSTGRES_DSN, reason="set POSTGRES_DSN")

PASSWORD = "rls-test-password"

# Views over the table `t` (id, k, v, own): an algebraic extreme (MAX needs the
# group's rows when its holder goes), a window view (full refresh of the whole
# query) and a MIN/SUM group view.
MAX_VIEW = "SELECT k, MAX(v) AS m, COUNT(*) AS n FROM t GROUP BY k"
WINDOW_VIEW = "SELECT id, k, ROW_NUMBER() OVER (PARTITION BY k ORDER BY v) AS rn FROM t"
MIN_SUM_VIEW = "SELECT k, MIN(v) AS lo, SUM(v) AS s FROM t GROUP BY k"

_TABLE = "CREATE TABLE t (id int PRIMARY KEY, k int, v int, own text)"
_ROWS = "INSERT INTO t VALUES (1, 1, 10, '{w}'), (2, 1, 20, 'other'), (3, 1, 30, '{w}'), (4, 2, 5, 'other')"
_POLICY = "CREATE POLICY p ON t USING (own = current_user) WITH CHECK (own = current_user)"


@dataclass(frozen=True)
class Env:
    ns: str
    owner: str
    writer: str
    dsn: Dict[str, Any]

    def connect(self, role: str, *, autocommit: bool = False) -> Any:
        conn = psycopg2.connect(**{**self.dsn, "user": role, "password": PASSWORD})
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(f"SET search_path = {self.ns}")
        conn.autocommit = autocommit
        return conn

    def url(self, role: str) -> str:
        d = self.dsn
        return f"postgresql://{role}:{PASSWORD}@{d['host']}:{d['port']}/{d['dbname']}?options=-csearch_path%3D{self.ns}"


@pytest.fixture()
def env() -> Iterator[Env]:
    assert POSTGRES_DSN
    dsn = parse_dsn(POSTGRES_DSN)
    tag = uuid.uuid4().hex[:8]
    e = Env(ns=f"rls_{tag}", owner=f"rls_own_{tag}", writer=f"rls_w_{tag}", dsn=dsn)
    su = psycopg2.connect(**dsn)
    su.autocommit = True
    with su.cursor() as cur:
        for role in (e.owner, e.writer):
            cur.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{PASSWORD}'")
        cur.execute(f"CREATE SCHEMA {e.ns} AUTHORIZATION {e.owner}")
        cur.execute(f"GRANT USAGE ON SCHEMA {e.ns} TO {e.writer}")
    try:
        yield e
    finally:
        with su.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {e.ns} CASCADE")
            for role in (e.owner, e.writer):
                cur.execute(f"DROP OWNED BY {role}")
                cur.execute(f"DROP ROLE {role}")
        su.close()


def _run(conn: Any, statements: Sequence[str]) -> None:
    with conn.cursor() as cur:
        for sql in statements:
            cur.execute(sql)
    conn.commit()


def _rows(conn: Any, sql: str) -> List[Tuple[Tuple[str, Any], ...]]:
    """The rows of ``sql``, each value with its Python type: compared exactly."""
    with conn.cursor() as cur:
        cur.execute(sql)
        out = cur.fetchall()
    conn.commit()
    return sorted(tuple((type(v).__name__, v) for v in row) for row in out)


def _register(conn: Any, views: Dict[str, str]) -> MaterializedViewManager:
    manager = MaterializedViewManager(conn, dialect=Dialect.POSTGRES)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for name, select in views.items():
            manager.register_view(f"CREATE VIEW {name} AS {select};")
    conn.commit()
    return manager


def _setup(env: Env, owner_conn: Any, *extra: str, rls: Sequence[str] = ("ENABLE ROW LEVEL SECURITY",)) -> None:
    _run(owner_conn, [_TABLE, _ROWS.format(w=env.writer), *(f"ALTER TABLE t {r}" for r in rls), _POLICY, *extra])


def _grant_writer(env: Env, owner_conn: Any) -> None:
    _run(owner_conn, [f"GRANT ALL ON ALL TABLES IN SCHEMA {env.ns} TO {env.writer}"])


def _assert_equals_live(env: Env, views: Dict[str, str], when: str) -> None:
    """Every materialized view equals the original view read natively by the
    table owner and by the writer (both see every row once RLS is off)."""
    for role in (env.owner, env.writer):
        conn = env.connect(role)
        try:
            for name, select in views.items():
                assert _rows(conn, f"SELECT * FROM {name}") == _rows(conn, select), f"{name} as {role}: {when}"
        finally:
            conn.close()


def _relations(conn: Any, ns: str) -> List[str]:
    return [r[0][1] for r in _rows(conn, f"SELECT relname FROM pg_class WHERE relnamespace = '{ns}'::regnamespace "
                                         "AND relkind IN ('r','p','v','m')")]


def _maintenance_triggers(conn: Any, table: str) -> int:
    return int(_rows(conn, f"SELECT count(*) FROM pg_trigger WHERE tgrelid = '{table}'::regclass "
                           "AND NOT tgisinternal")[0][0][1])


# name -> (statements run after the table and its policy exist, view over it, the
# table that carries the row-level security, a statement by the writer).
_REFUSED: Dict[str, Tuple[Tuple[str, ...], str, str, str]] = {
    "enabled": ((), MAX_VIEW, "t", "DELETE FROM t WHERE id = 3"),
    "enabled_window_view": ((), WINDOW_VIEW, "t", "DELETE FROM t WHERE id = 3"),
    "enabled_min_sum_view": ((), MIN_SUM_VIEW, "t", "DELETE FROM t WHERE id = 1"),
    "forced": (("ALTER TABLE t FORCE ROW LEVEL SECURITY",), MAX_VIEW, "t", "DELETE FROM t WHERE id = 3"),
    "no_policy": (("DROP POLICY p ON t",), MAX_VIEW, "t", "UPDATE t SET v = 1 WHERE id = 3"),
    "through_plain_view": (
        ("CREATE VIEW pv AS SELECT * FROM t",), "SELECT k, MAX(v) AS m, COUNT(*) AS n FROM pv GROUP BY k", "t",
        "DELETE FROM t WHERE id = 3"),
    "partitioned_parent": (
        ("DROP TABLE t",
         "CREATE TABLE t (id int, k int, v int, own text, PRIMARY KEY (id, k)) PARTITION BY LIST (k)",
         "CREATE TABLE t1 PARTITION OF t FOR VALUES IN (1)", "CREATE TABLE t2 PARTITION OF t FOR VALUES IN (2)",
         "INSERT INTO t VALUES (1, 1, 10, 'a'), (2, 1, 20, 'b'), (3, 1, 30, 'a'), (4, 2, 5, 'b')",
         "ALTER TABLE t ENABLE ROW LEVEL SECURITY", _POLICY),
        MAX_VIEW, "t", "DELETE FROM t WHERE id = 3"),
    "joined_second_table": (
        ("CREATE TABLE u (k int PRIMARY KEY, label text)", "INSERT INTO u VALUES (1, 'a'), (2, 'b')",
         "ALTER TABLE t DISABLE ROW LEVEL SECURITY", "ALTER TABLE u ENABLE ROW LEVEL SECURITY",
         "CREATE POLICY pu ON u USING (true)"),
        "SELECT u.label, MAX(t.v) AS m FROM t JOIN u ON u.k = t.k GROUP BY u.label", "u",
        "DELETE FROM t WHERE id = 3"),
}


@pytest.mark.parametrize("case", sorted(_REFUSED))
def test_row_level_security_is_refused_and_the_remedy_registers_exactly(env: Env, case: str) -> None:
    extra, select, rls_table, writer_dml = _REFUSED[case]
    owner = env.connect(env.owner)
    try:
        _setup(env, owner, *extra)
        before = _relations(owner, env.ns)
        manager = MaterializedViewManager(owner, dialect=Dialect.POSTGRES)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with pytest.raises(UnsupportedMaterializedViewError) as refused:
                manager.register_view(f"CREATE VIEW mv AS {select};")
        owner.rollback()
        message = str(refused.value)
        qualified = f'"{env.ns}"."{rls_table}"'
        remedy = f"ALTER TABLE {qualified} DISABLE ROW LEVEL SECURITY"
        assert "row-level security" in message and qualified in message, message
        assert remedy in message, message
        # Nothing was installed, and no table carries a maintenance trigger.
        assert set(_relations(owner, env.ns)) <= set(before) | {manager.catalog_table}, "refusal left objects"
        assert _maintenance_triggers(owner, "t") == 0

        # The remedy the message names registers the view, and the writer's
        # statement keeps it equal to the live view for the owner and the writer.
        _run(owner, [remedy])
        _register(owner, {"mv": select})
        _grant_writer(env, owner)
        writer = env.connect(env.writer)
        try:
            _assert_equals_live(env, {"mv": select}, "after the initial population")
            _run(writer, [writer_dml])
            _assert_equals_live(env, {"mv": select}, f"after the writer ran {writer_dml}")
        finally:
            writer.close()
    finally:
        owner.close()


def test_the_cli_refuses_with_the_remedy_and_registers_after_it(env: Env) -> None:
    owner = env.connect(env.owner)
    try:
        _setup(env, owner)
        view = f"CREATE VIEW mv AS {MAX_VIEW};"
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            rc = cli_main(["--db", env.url(env.owner), "--view", view, "--apply"])
        assert rc == 2, err.getvalue()
        assert "row-level security" in err.getvalue() and "DISABLE ROW LEVEL SECURITY" in err.getvalue()
        _run(owner, ["ALTER TABLE t DISABLE ROW LEVEL SECURITY"])
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = cli_main(["--db", env.url(env.owner), "--view", view, "--apply"])
        assert rc == 0, out.getvalue()
        assert _rows(owner, "SELECT * FROM mv") == _rows(owner, MAX_VIEW)
    finally:
        owner.close()


def test_the_writer_sequence_matches_the_live_view_once_row_level_security_is_off(env: Env) -> None:
    """The repro of the defect, after the remedy: the writer deletes the group's
    maximum (the extreme recompute), raises, lowers and rolls back, and a second
    statement removes a whole group; three view shapes stay equal to the live
    view read by the owner and by the writer after every step."""
    views = {"mv_max": MAX_VIEW, "mv_win": WINDOW_VIEW, "mv_min_sum": MIN_SUM_VIEW}
    owner = env.connect(env.owner)
    writer = env.connect(env.writer)
    try:
        _setup(env, owner)
        _run(owner, ["ALTER TABLE t DISABLE ROW LEVEL SECURITY"])
        _register(owner, views)
        _grant_writer(env, owner)
        _assert_equals_live(env, views, "initially")
        steps = [
            "DELETE FROM t WHERE id = 3",
            "UPDATE t SET v = 50 WHERE id = 2",
            f"INSERT INTO t VALUES (5, 2, 70, '{env.writer}'), (6, 3, 1, 'other')",
            "UPDATE t SET v = v - 100 WHERE k = 1",
            "DELETE FROM t WHERE k = 2",
        ]
        for sql in steps:
            _run(writer, [sql])
            _assert_equals_live(env, views, f"after {sql}")
        with writer.cursor() as cur:  # a rolled-back change leaves the view unchanged
            cur.execute("DELETE FROM t WHERE id = 6")
        writer.rollback()
        _assert_equals_live(env, views, "after a rolled-back delete")
    finally:
        writer.close()
        owner.close()


def test_force_without_enable_filters_no_row_and_registers(env: Env) -> None:
    """FORCE alone applies no policy (row security is not enabled), so the
    rule is on ENABLE: nothing is refused that the live view reads fully."""
    owner = env.connect(env.owner)
    writer = env.connect(env.writer)
    try:
        _setup(env, owner, rls=("FORCE ROW LEVEL SECURITY",))
        _register(owner, {"mv": MAX_VIEW})
        _grant_writer(env, owner)
        _assert_equals_live(env, {"mv": MAX_VIEW}, "initially")
        _run(writer, ["DELETE FROM t WHERE id = 3"])
        _assert_equals_live(env, {"mv": MAX_VIEW}, "after the writer deleted the maximum")
    finally:
        writer.close()
        owner.close()


def test_a_partition_with_its_own_row_security_is_not_a_read_of_the_view(env: Env) -> None:
    """A view reads a partitioned table through its parent, whose policies apply
    (a partition's own policies apply only to direct access): enabling row
    security on a partition alone does not refuse the view, and it stays equal
    to the live view."""
    owner = env.connect(env.owner)
    writer = env.connect(env.writer)
    try:
        _run(owner, [
            "CREATE TABLE t (id int, k int, v int, own text, PRIMARY KEY (id, k)) PARTITION BY LIST (k)",
            "CREATE TABLE t1 PARTITION OF t FOR VALUES IN (1)",
            "CREATE TABLE t2 PARTITION OF t FOR VALUES IN (2)",
            f"INSERT INTO t VALUES (1, 1, 10, '{env.writer}'), (2, 1, 20, 'other'), (3, 1, 30, 'other'), (4, 2, 5, 'x')",
            "ALTER TABLE t1 ENABLE ROW LEVEL SECURITY",
            "CREATE POLICY p ON t1 USING (own = current_user)",
        ])
        _register(owner, {"mv": MAX_VIEW})
        _grant_writer(env, owner)
        _assert_equals_live(env, {"mv": MAX_VIEW}, "initially")
        _run(writer, ["DELETE FROM t WHERE id = 3"])
        _assert_equals_live(env, {"mv": MAX_VIEW}, "after the writer deleted the maximum through the parent")
    finally:
        writer.close()
        owner.close()


def test_row_security_enabled_after_registration_is_reported_and_repair_refuses(env: Env) -> None:
    owner = env.connect(env.owner)
    try:
        _setup(env, owner)
        _run(owner, ["ALTER TABLE t DISABLE ROW LEVEL SECURITY"])
        manager = _register(owner, {"mv": MAX_VIEW})
        assert manager.check_schema_drift() == {"mv": "ok"}
        owner.commit()

        _run(owner, ["ALTER TABLE t ENABLE ROW LEVEL SECURITY"])
        assert manager.check_schema_drift() == {"mv": "invalid"}
        owner.commit()
        with pytest.raises(UnsupportedMaterializedViewError, match="row-level security"):
            manager.repair_view("mv")
        owner.rollback()

        _run(owner, ["ALTER TABLE t DISABLE ROW LEVEL SECURITY"])
        assert manager.check_schema_drift() == {"mv": "ok"}
        owner.commit()
    finally:
        owner.close()

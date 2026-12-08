"""User SQL that looks like a bind marker must reach the engine unchanged.

Every statement matview binds parameters to also carries text of the user's
view. ``%``, ``%%``, ``%s`` and ``?`` in that text (literals, comments, quoted
identifiers, the modulo and PostgreSQL JSONB operators) are SQL, not markers,
on every backfill path. Oracle: the original ``SELECT``, run natively on the
same connection, compared exactly as a multiset (values and Python types).

Engines: SQLite always; PostgreSQL / MySQL / MariaDB when ``POSTGRES_DSN`` /
``MYSQL_DSN`` are set.
"""

from __future__ import annotations

import collections
import contextlib
import os
import sqlite3
import types
import uuid
import warnings
from typing import Any, Iterator, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlparse

import pytest
import sqlglot
from hypothesis import given, settings
from hypothesis import strategies as st

from matview.bound_sql import Param, Slot, bound_sql
from matview_sync import Dialect, MaterializedViewManager
from test_matview_sync import FLOAT_OPT_IN

ENGINES = ["sqlite", *(["pg"] if os.environ.get("POSTGRES_DSN") else []),
           *(["mysql"] if os.environ.get("MYSQL_DSN") else [])]

DIALECTS = {"sqlite": Dialect.SQLITE, "pg": Dialect.POSTGRES, "mysql": Dialect.MYSQL}
SQLGLOT_DIALECTS = {"sqlite": "sqlite", "pg": "postgres", "mysql": "mysql"}


def _connect(engine: str) -> Any:
    if engine == "sqlite":
        return sqlite3.connect(":memory:")
    if engine == "pg":
        import psycopg2

        return psycopg2.connect(os.environ["POSTGRES_DSN"])
    import pymysql

    url = urlparse(os.environ["MYSQL_DSN"])
    return pymysql.connect(
        host=url.hostname, port=url.port or 3306, user=url.username,
        password=unquote(url.password or ""), database=url.path.lstrip("/"),
    )


class _Db:
    def __init__(self, engine: str, conn: Any) -> None:
        self.engine = engine
        self.conn = conn
        suffix = uuid.uuid4().hex[:8]
        self.t, self.d, self.k, self.v = (f"bs_{n}_{suffix}" for n in "tdkv")

    def run(self, sql: str) -> List[Tuple[Any, ...]]:
        cur = self.conn.cursor()
        try:
            cur.execute(sql)
            rows = [tuple(r) for r in cur.fetchall()] if cur.description else []
        finally:
            cur.close()
        return rows

    def create(self) -> None:
        extra = ", doc JSONB NOT NULL" if self.engine == "pg" else ""
        dbl = {"sqlite": "REAL", "pg": "DOUBLE PRECISION", "mysql": "DOUBLE"}[self.engine]
        columns = f"grp VARCHAR(10) NOT NULL, note VARCHAR(20), amt INT NOT NULL, s INT NOT NULL, x {dbl} NOT NULL{extra}"
        # A server's default MySQL collation may be one matview maintains by full
        # refresh only, which would skip the paths under test.
        options = " COLLATE utf8mb4_bin" if self.engine == "mysql" else ""
        self.run(f"CREATE TABLE {self.t} (id INT PRIMARY KEY, {columns}){options}")
        self.run(f"CREATE TABLE {self.k} (id VARCHAR(10) PRIMARY KEY, {columns}){options}")
        self.run(f"CREATE TABLE {self.d} (grp VARCHAR(10) PRIMARY KEY, label VARCHAR(20) NOT NULL){options}")
        self.run(f"CREATE INDEX {self.t}_grp ON {self.t} (grp)")
        self.run(f"CREATE INDEX {self.k}_grp ON {self.k} (grp)")
        self.run(f"INSERT INTO {self.d} VALUES ('a', '%s'), ('b', '?'), ('c', '100%')")
        notes = ["G%", "G%%s", "G?", "x", None, "Gplain"]
        for i in range(1, 12):
            self.insert(i, "abc"[i % 3], notes[i % len(notes)], i * 7, 2 + i % 3)
        self.conn.commit()

    def insert(self, i: int, grp: str, note: Optional[str], amt: int, s: int) -> None:
        lit = "NULL" if note is None else f"'{note}'"
        doc = (", '{\"k\": 1}'" if i % 2 else ", '{\"j\": 1}'") if self.engine == "pg" else ""
        for table, key in ((self.t, str(i)), (self.k, f"'k{i}'")):
            self.run(f"INSERT INTO {table} VALUES ({key}, '{grp}', {lit}, {amt}, {s}, {i}.5{doc})")

    def mutate(self) -> None:
        self.insert(20, "a", "G%%", 5, 3)
        for table in (self.t, self.k):
            self.run(f"UPDATE {table} SET note = 'G?%s', amt = amt + 1 WHERE amt > 20 AND amt < 50")
            self.run(f"DELETE FROM {table} WHERE grp = 'b' AND amt > 40")
        self.run(f"UPDATE {self.d} SET label = '%%?' WHERE grp = 'a'")
        self.conn.commit()

    def assert_matches(self, query: str, stage: str) -> None:
        def bag(sql: str) -> collections.Counter:
            return collections.Counter(tuple((type(v).__name__, v) for v in row) for row in self.run(sql))

        expected = bag(query)
        actual = bag(f"SELECT * FROM {self.v}")
        self.conn.commit()
        assert actual == expected, f"{stage}: {sorted(actual.items(), key=repr)} != {sorted(expected.items(), key=repr)}"


@contextlib.contextmanager
def _database(engine: str) -> Iterator[_Db]:
    conn = _connect(engine)
    db = _Db(engine, conn)
    try:
        db.create()
        yield db
    finally:
        conn.rollback()
        with contextlib.suppress(Exception):
            MaterializedViewManager(conn).drop_view(db.v)
        for table in (db.t, db.k, db.d):
            db.run(f"DROP TABLE IF EXISTS {table}" + (" CASCADE" if engine == "pg" else ""))
        conn.commit()
        conn.close()


# Literal text a renderer must carry unchanged; NUL is not representable in SQL.
LITERAL = st.text(
    st.one_of(st.sampled_from("%s?'\"\\()*-/:{}$ \n"), st.characters(blacklist_categories=("Cs",), min_codepoint=1)),
    max_size=8,
)


def _literal(engine: str, text: str) -> str:
    if engine == "mysql":
        text = text.replace("\\", "\\\\")
    return "'" + text.replace("'", "''") + "'"


@st.composite
def _statements(draw: st.DrawFn) -> Tuple[List[str], List[int], List[str]]:
    """Literals, the parameter index selected after each (a slot order that uses
    every parameter, with repeats) and the parameter values."""
    values = draw(st.lists(LITERAL, min_size=1, max_size=4))
    indexes = list(range(len(values))) + draw(st.lists(st.integers(0, len(values) - 1), max_size=3))
    indexes = draw(st.permutations(indexes))
    literals = draw(st.lists(LITERAL, min_size=len(indexes), max_size=len(indexes)))
    return literals, list(indexes), values


@pytest.mark.parametrize("engine", ENGINES)
def test_engine_receives_literals_and_parameters_unchanged(engine: str) -> None:
    conn = _connect(engine)
    try:
        @settings(max_examples=150, deadline=None, database=None, derandomize=True)
        @given(_statements())
        def run(statement: Tuple[List[str], List[int], List[str]]) -> None:
            literals, indexes, values = statement
            parts: List[Any] = ["SELECT "]
            expected: List[str] = []
            for literal, index in zip(literals, indexes):
                parts += [_literal(engine, literal), ", ", Param(index), ", "]
                expected += [literal, values[index]]
            parts += [_literal(engine, "%"), " WHERE 'x' IN (", Slot.EVERY, ", 'x')"]
            cur = conn.cursor()
            bound_sql(*parts).execute(cur, DIALECTS[engine], values)
            assert list(cur.fetchone()) == [*expected, "%"]
            cur.close()

        run()
    finally:
        conn.close()


@given(_statements())
def test_pyformat_rendering_inverts_driver_formatting(statement: Tuple[List[str], List[int], List[str]]) -> None:
    """A pyformat driver formats the rendered text with ``%``; the result must be
    the fragments verbatim around the arguments, as in ``substitute``."""
    literals, indexes, values = statement
    parts: List[Any] = []
    for literal, index in zip(literals, indexes):
        parts += [literal, Param(index)]
    template = bound_sql(*parts)
    names = [f"<{i}>" for i in range(len(values))]
    for dialect in (Dialect.POSTGRES, Dialect.MYSQL):
        text, args = template.render(dialect, names)
        assert text % args == template.substitute(*names)


@pytest.mark.parametrize("module,sent_literals", [
    # Its cursor keeps ``%%`` as two characters (26.10 on MySQL 8.4), so
    # escaping would silently change the user's literals.
    ("mysql.connector.connection", "'a%%b', 'c%'"),
    ("pymysql.connections", "'a%%%%b', 'c%%'"),
    ("psycopg2.extensions", "'a%%%%b', 'c%%'"),
    # MariaDB Connector/Python skips literals and keeps ``%%`` there.
    ("mariadb.connections", "'a%%b', 'c%'"),
    # pg8000 keeps ``%%`` inside literals only, other drivers are unmeasured:
    # neither spelling is safe, so the statement is refused.
    ("pg8000.dbapi", None),
    ("somevendor.driver", None),
])
def test_percent_escaping_follows_the_driver_of_the_connection(module: str, sent_literals: Optional[str]) -> None:
    sent: List[Tuple[Any, ...]] = []
    connection = type("Connection", (), {})
    connection.__module__ = module
    cursor = types.SimpleNamespace(execute=lambda *call: sent.append(call))  # a proxy, of no driver
    manager = types.SimpleNamespace(conn=connection(), dialect=Dialect.MYSQL)
    statement = bound_sql("SELECT 'a%%b', 'c%', ", Slot.NEXT)
    if sent_literals is None:
        with pytest.raises(ValueError, match="not known to read"):
            MaterializedViewManager._execute_param(manager, cursor, statement, (1,))
        # Without a percent sign there is nothing to misread.
        MaterializedViewManager._execute_param(manager, cursor, bound_sql("SELECT ", Slot.NEXT), (1,))
        assert sent == [("SELECT %s", (1,))]
        return
    MaterializedViewManager._execute_param(manager, cursor, statement, (1,))
    assert sent == [(f"SELECT {sent_literals}, %s", (1,))]


def test_renderer_rejects_misuse() -> None:
    one = bound_sql("a = ", Slot.NEXT)
    with pytest.raises(TypeError):
        f"{one}"
    with pytest.raises(ValueError):
        one.render(Dialect.POSTGRES, (1, 2))
    with pytest.raises(ValueError):
        bound_sql("SELECT 1").render(Dialect.MYSQL, (1,))
    for dialect in DIALECTS.values():
        with pytest.raises(ValueError):
            bound_sql("IN (", Slot.EVERY, ")").render(dialect, ())
    with pytest.raises(ValueError):
        bound_sql(one, " AND b = ", Slot.NEXT)
    with pytest.raises(ValueError):
        bound_sql("IN (", Slot.EVERY, ")").substitute("x")


def _quote(engine: str, name: str) -> str:
    return f"`{name}`" if engine == "mysql" else f'"{name}"'


# name -> (backfill mode per engine, query builder). A mode of None skips the
# engine (shape not expressible there).
def _shapes(db: _Db) -> dict:
    e = db.engine
    hostile = (
        "MIN('a%%b') AS p2, MIN('%s') AS ps, MIN('?') AS q, MAX('100%') AS p1, "
        f"MAX('x') AS {_quote(e, 'c%%s?')}"
    )
    where = "WHERE /* %s ? %% */ note LIKE 'G%'"
    shapes = {
        "pk_range_grouped": f"SELECT grp, COUNT(*) AS c, SUM(amt%s) AS m, {hostile} FROM {db.t} {where} GROUP BY grp",
        "pk_range_global": f"SELECT COUNT(*) AS c, SUM(amt%s) AS m, {hostile} FROM {db.t} {where}",
        "pk_range_float": f"SELECT grp, SUM(x) AS sx, MIN('a%%b') AS p2, MIN('%s') AS ps FROM {db.t} {where} GROUP BY grp",
        "pk_range_projection": f"SELECT id, note, '%%s?' AS lit, amt%s AS m FROM {db.t} {where}",
        "pk_range_aliased": (
            f"SELECT q.grp, COUNT(*) AS c, SUM(q.amt%q.s) AS m, MIN('a%%b') AS p2 FROM {db.t} AS q "
            f"WHERE q.note LIKE 'G%' GROUP BY q.grp"
        ),
        "pk_range_aliased_projection": f"SELECT q.id, '%s?' AS lit FROM {db.t} AS q WHERE q.note LIKE 'G%'",
        "pk_range_distinct": f"SELECT DISTINCT grp, COALESCE(note, '%%s?') AS lit, amt%s AS m FROM {db.t} {where}",
        "group_key": f"SELECT grp, COUNT(*) AS c, {hostile} FROM {db.k} {where} GROUP BY grp",
        "group_key_distinct": f"SELECT grp, COUNT(DISTINCT note) AS n, MIN('a%%b') AS p2 FROM {db.k} {where} GROUP BY grp",
        "join": (
            f"SELECT t.grp, d.label, COUNT(*) AS c, MIN('a%%b') AS p2, MIN('%s') AS ps, MIN('?') AS q "
            f"FROM {db.t} t JOIN {db.d} d ON d.grp = t.grp WHERE t.note LIKE 'G%' GROUP BY t.grp, d.label"
        ),
        "count_distinct": f"SELECT grp, COUNT(DISTINCT note) AS n, MIN('a%%b') AS p2 FROM {db.t} {where} GROUP BY grp",
        "group_scoped": f"SELECT grp, amt, MIN('a%%b') OVER (PARTITION BY grp) AS p2, '%s?' AS ps FROM {db.t} {where}",
        "full_refresh": f"SELECT id, grp, '%%s?' AS ps, amt%s AS m FROM {db.t} {where} ORDER BY id LIMIT 3",
    }
    if e == "pg":
        shapes["jsonb_pk_range"] = f"SELECT grp, COUNT(*) AS c, MIN('a%%b') AS p2 FROM {db.t} WHERE doc ? 'k' GROUP BY grp"
        shapes["jsonb_join"] = (
            f"SELECT t.grp, COUNT(*) AS c FROM {db.t} t JOIN {db.d} d ON d.grp = t.grp WHERE t.doc ? 'k' GROUP BY t.grp"
        )
    return shapes


SHAPE_NAMES = [
    "pk_range_grouped", "pk_range_global", "pk_range_float", "pk_range_projection", "pk_range_distinct",
    "pk_range_aliased", "pk_range_aliased_projection",
    "group_key", "group_key_distinct", "join", "count_distinct", "group_scoped", "full_refresh",
]
CASES = [(e, s) for e in ENGINES for s in SHAPE_NAMES + (["jsonb_pk_range", "jsonb_join"] if e == "pg" else [])]
SCRIPT_CASES = [
    (e, s) for e, s in CASES if "pk_range" in s and (e, s) != ("sqlite", "pk_range_aliased_projection")
]


def _expected_mode(engine: str, shape: str) -> str:
    """The backfill path each shape is here to exercise."""
    if engine == "sqlite" and shape == "pk_range_aliased_projection":  # no rowid range behind an alias
        return "offset_batch"
    if "pk_range" in shape or (engine == "sqlite" and shape == "group_key"):  # SQLite ranges over rowid
        return "pk_range_fold"
    if shape in ("group_key", "group_key_distinct", "count_distinct"):
        return "group_key_batch"
    return "offset_batch"


def _manager(db: _Db) -> MaterializedViewManager:
    return MaterializedViewManager(db.conn, accept_limitations=FLOAT_OPT_IN)


@pytest.mark.parametrize("engine,shape", CASES)
def test_chunked_backfill_and_triggers_match_live_view(engine: str, shape: str) -> None:
    with _database(engine) as db, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        query = _shapes(db)[shape]
        plan = _manager(db).register_view(
            f"CREATE VIEW {db.v} AS {query}", incremental_backfill=True, batch_size=2, ignore_limitations=True,
        )
        assert plan.incremental_backfill_spec is not None
        assert plan.incremental_backfill_spec.mode == _expected_mode(engine, shape)
        page = plan.incremental_backfill_spec.offset_insert_template
        if page is not None:
            # Unordered pages repeat and skip rows when the plan changes between them.
            statement = sqlglot.parse_one(page.substitute("2", "0"), read=SQLGLOT_DIALECTS[engine])
            assert statement.expression.args.get("order") is not None
        db.assert_matches(query, "after backfill")
        db.mutate()
        db.assert_matches(query, "after DML")
        _manager(db).drop_view(db.v)  # its catalog statements bind parameters too


@pytest.mark.parametrize("engine,shape", SCRIPT_CASES)
def test_standalone_backfill_script_matches_live_view(engine: str, shape: str) -> None:
    """The generated script (DO block, stored procedure, recursive CTE)."""
    with _database(engine) as db, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        query = _shapes(db)[shape]
        plan = _manager(db).register_view(
            f"CREATE VIEW {db.v} AS {query}", incremental_backfill=True, populate=False, ignore_limitations=True,
        )
        assert plan.incremental_backfill_spec is not None
        assert plan.incremental_backfill_spec.mode == "pk_range_fold"
        for statement in plan.get_populate_statements(incremental_backfill=True):
            db.run(statement)
        db.conn.commit()
        db.assert_matches(query, "after script")

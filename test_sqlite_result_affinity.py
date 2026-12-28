#!/usr/bin/env python3
"""SQLite: every column of a materialized view has the affinity, the collation and the storage classes of the
same column of the original view, so ANY read of it selects the same rows as the same read of the live view.

The affinity of a column decides how a comparison converts its operand (``WHERE g = 5`` on a TEXT column
compares '5'; on a column without affinity it compares the integer 5 with the text '5' and is false), and the
collation decides which values are equal and how they order. Both are properties of the column of the view,
not of the values in it, so a stored column that was declared for the convenience of the maintenance
(``BLOB``, ``BIGINT``, ``REAL``) turns the same predicate into another result.

The oracle is the live SELECT, read through a TEMP view on the same connection as the materialized view
(never the generated SQL, never the backing table): the rows with their ``typeof``, and every predicate of a
battery (comparisons with text, integer and real constants and with bound parameters of every storage class,
IN, BETWEEN, ORDER BY, DISTINCT, GROUP BY, comparisons between two columns, joins against columns of every
affinity) on each column. Every value is compared exactly; a float by its bits.
"""

from __future__ import annotations

import itertools
import multiprocessing
import os
import sqlite3
import struct
import unittest
from unittest import mock
import warnings
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import sqlglot
from sqlglot import TokenType
from hypothesis import HealthCheck, given, settings, strategies as st

from matview import Dialect, MaterializedViewManager, generate_materialized_view
from matview.diagnostics import SQLITE_COMPOUND_AFFINITY_PLAN_DEPENDENT, DiagnosedRefusal
from matview.dialects.sqlite import SQLiteDialectMixin
from matview.engines import EngineLimitationError, UnsupportedMaterializedViewError
from matview.sqlite_affinity import Stored, comparable_class, disagreeing_columns, output_leaves, result_storage, sqlite_result_affinity

#: SQLite before 3.44 reports no declared type for a CAST or a BLOB column and gives a compound select's column the
#: affinity of its first arm; from 3.44 it reports what a comparison uses.
BEFORE_3_44 = sqlite3.sqlite_version_info < (3, 44, 0)


def _strict_update_trigger_bug() -> bool:
    """Whether this SQLite refuses an UPDATE of an integral value to a REAL column of a STRICT table that has a BEFORE
    UPDATE trigger ("cannot store REAL value in REAL column": an engine bug, present in 3.37.2, absent in 3.40.1),
    which every write of the maintenance triggers over STRICT sources then hits, whatever matview does."""
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        "CREATE TABLE s (id INTEGER PRIMARY KEY, r REAL) STRICT; CREATE TABLE w (k INTEGER);"
        "INSERT INTO s VALUES (1, 2.5); CREATE TRIGGER bu BEFORE UPDATE OF r ON s BEGIN INSERT INTO w VALUES (0); END;"
    )
    try:
        conn.execute("UPDATE s SET r = 5 WHERE id = 1")
    except sqlite3.IntegrityError:
        return True
    finally:
        conn.close()
    return False


skip_on_strict_trigger_bug = unittest.skipIf(_strict_update_trigger_bug(), "SQLite STRICT/BEFORE UPDATE trigger engine bug")

ACCEPT = ["FLOAT_REASSOCIATION_ALLOWED"]
REFUSALS = (UnsupportedMaterializedViewError, DiagnosedRefusal, EngineLimitationError)

# Constants of every storage class and spelling: they select different rows under different affinities. The
# case-insensitive column never holds two spellings of one letter: which spelling a group of them shows is the
# plan-dependent choice of the live view (TODO: SQLite spelled group keys), not what is compared here.
CONSTANTS: Tuple[Any, ...] = ("5", "05", 5, 5.0, "a", "A", "c", "abc", "1e3", 1000, 2.5, b"5", "")

SCHEMA_LOOSE = """
CREATE TABLE t (id INTEGER PRIMARY KEY, gi INTEGER, gt TEXT, gr REAL, gn NUMERIC, gb BLOB, ga,
                gc TEXT COLLATE NOCASE, gv VARCHAR(10), gy ANY, v INTEGER, x REAL);
CREATE TABLE u (id INTEGER PRIMARY KEY, k INTEGER, w TEXT, n NUMERIC);
"""
SCHEMA_STRICT = """
CREATE TABLE t (id INTEGER PRIMARY KEY, gi INTEGER, gt TEXT, gr REAL, gb BLOB, ga ANY,
                gc TEXT COLLATE NOCASE, v INTEGER, x REAL) STRICT;
CREATE TABLE u (id INTEGER PRIMARY KEY, k INTEGER, w TEXT) STRICT;
"""
LOOSE_VALUES: Dict[str, Tuple[Any, ...]] = {
    "gi": (5, "05", "5", 0, -3, 1000, 5.5, "abc", None),
    "gt": ("5", "05", "a", "A", "abc", "1e3", 5, 5.5, b"5", None),
    "gr": (5.0, 5, "05", "x", 2.5, -0.0, None),
    "gn": ("5", "05", 5, "1e3", 5.5, "abc", None),
    "gb": (b"5", "5", 5, 5.5, "a", None),
    "ga": (5, "5", "05", 5.5, "a", b"5", None),
    "gc": ("a", "b", "C", "5", "a ", None),
    "gv": ("a", "A", "5", None),
    "gy": (5, "5", "05", 5.5, "a", None, b"5"),  # ANY outside a STRICT table is NUMERIC
    "v": (1, 2, 3, 5, 0, "7", None),
    "x": (1.5, 2.5, 5.0, 0.5, -0.0, 3, None),
}
STRICT_VALUES: Dict[str, Tuple[Any, ...]] = {
    "gi": (5, 0, -3, 1000, None),
    "gt": ("5", "05", "a", "A", "abc", "1e3", None),
    "gr": (5.0, 2.5, -0.0, None),
    "gb": (b"5", b"a", None),
    "ga": (5, "5", "05", 5.5, "a", b"5", None),
    "gc": ("a", "b", "C", "5", "a ", None),
    "v": (1, 2, 3, 5, 0, None),
    "x": (1.5, 2.5, 5.0, 0.5, -0.0, None),
}


def _norm(value: Any) -> Tuple[str, Any]:
    if isinstance(value, float):
        return ("float", struct.pack("<d", value))
    return (type(value).__name__, value)


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _rows(cur: sqlite3.Cursor, sql: str, params: Sequence[Any] = ()) -> List[Tuple[Tuple[str, Any], ...]]:
    return sorted((tuple(_norm(v) for v in r) for r in cur.execute(sql, tuple(params)).fetchall()), key=repr)


def _sequence(cur: sqlite3.Cursor, sql: str, params: Sequence[Any] = ()) -> List[Tuple[Tuple[str, Any], ...]]:
    return [tuple(_norm(v) for v in r) for r in cur.execute(sql, tuple(params)).fetchall()]


def read_differences(cur: sqlite3.Cursor, mv: str, live: str, unpushed: Optional[str] = None) -> List[str]:
    """Every observable difference between the relation ``mv`` and the live view ``live`` (empty when none).

    Each read runs on both relations; a read that fails on exactly one of them is a difference too. ``unpushed`` is
    the live view behind a ``LIMIT -1``, which SQLite does not push a filter into: for a compound select whose arms
    differ in affinity the live view's own answer depends on that plan (a filter on the view is compared by each
    arm's affinity when pushed into the arms, by the view's when not), and a read of ``mv`` is correct when it equals
    the answer of either plan."""
    names = [r[1] for r in cur.execute(f"PRAGMA table_info({_q(live)})").fetchall()]
    if len(names) != len(cur.execute(f"PRAGMA table_info({_q(mv)})").fetchall()):
        return [f"column count: live {len(names)}"]
    shown = ", ".join(f"typeof({_q(c)}), {_q(c)}" for c in names)
    cur.execute("DROP TABLE IF EXISTS temp.__probe")
    cur.execute("CREATE TEMP TABLE __probe (a INTEGER, t TEXT, r REAL, n NUMERIC, b BLOB, x)")
    for constant in CONSTANTS:
        cur.execute("INSERT INTO temp.__probe VALUES (?, ?, ?, ?, ?, ?)", (constant,) * 6)
    found: List[str] = []

    def compare(label: str, template: str, params: Sequence[Any] = (), ordered: bool = False) -> None:
        read = _sequence if ordered else _rows
        answers = []
        for relation in (mv, live, *([unpushed] if unpushed else [])):
            try:
                answers.append(read(cur, template.format(R=_q(relation)), params))
            except sqlite3.Error as exc:
                answers.append([f"error: {exc}"])
        if answers[0] not in answers[1:]:
            found.append(f"{label} {tuple(params)!r}: materialized {answers[0][:3]} live {answers[1][:3]}")

    compare("rows", f"SELECT {shown} FROM {{R}}")
    for i, name in enumerate(names):
        col = _q(name)
        for op in ("=", "<", ">=", "<>", "IS"):
            for constant in CONSTANTS:
                compare(f"{name} {op}", f"SELECT {shown} FROM {{R}} WHERE {col} {op} ?", (constant,))
        compare(f"{name} IN", f"SELECT {shown} FROM {{R}} WHERE {col} IN (?, ?, ?)", ("5", 5, "a"))
        compare(f"{name} BETWEEN text", f"SELECT {shown} FROM {{R}} WHERE {col} BETWEEN ? AND ?", ("1", 9))
        compare(f"{name} BETWEEN int", f"SELECT {shown} FROM {{R}} WHERE {col} BETWEEN ? AND ?", (1, "9"))
        compare(
            f"{name} ORDER BY",
            f"SELECT typeof({col}), {col} FROM {{R}} ORDER BY {col}, typeof({col}), {col} COLLATE BINARY",
            ordered=True,
        )
        compare(f"{name} DISTINCT", f"SELECT DISTINCT typeof({col}), {col} FROM {{R}}")
        compare(f"{name} GROUP BY", f"SELECT typeof({col}), {col}, COUNT(*) FROM {{R}} GROUP BY {col}")
        for probe in ("a", "t", "r", "n", "b", "x"):
            compare(f"{name} JOIN {probe}", f"SELECT {shown} FROM {{R}} JOIN temp.__probe ON {{R}}.{col} = __probe.{probe}")
        for other in names[i + 1:]:
            compare(f"{name} = {other}", f"SELECT {shown} FROM {{R}} WHERE {col} = {_q(other)}")
    return found


def column_affinities(cur: sqlite3.Cursor, relation: str, strict: bool = False) -> List[str]:
    """The affinity SQLite derives for each column of ``relation`` (documented rules, datatype3 section 3.1; ``ANY``
    is the NUMERIC of any other type name outside a STRICT table, and keeps its values as they are in one)."""
    out = []
    for row in cur.execute(f"PRAGMA table_xinfo({_q(relation)})").fetchall():
        declared = str(row[2] or "").upper()
        if not declared:
            out.append("NONE")  # an expression: unlike a BLOB column it takes the affinity of a column it is compared with
        elif "INT" in declared:
            out.append("INTEGER")
        elif any(w in declared for w in ("CHAR", "CLOB", "TEXT")):
            out.append("TEXT")
        elif "BLOB" in declared or (declared == "ANY" and strict):
            out.append("BLOB")
        elif any(w in declared for w in ("REAL", "FLOA", "DOUB")):
            out.append("REAL")
        else:
            out.append("NUMERIC")
    return out


def register(manager: MaterializedViewManager, select: str) -> None:
    """Registers ``select`` as ``mv``; a refusal fails the test by assertion (a view that must register)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            manager.register_view(view_sql=f"CREATE VIEW mv AS {select}")
        except UnsupportedMaterializedViewError as exc:
            raise AssertionError(f"{select}: refused: {exc}") from exc


class Fixture:
    """One database: the schema and its rows, the materialized view ``mv`` and the live view ``lv`` of ``select``."""

    def __init__(self, select: str, *, strict_schema: bool = False, strict_backing: bool = False,
                 rows: Optional[Sequence[Tuple[int, Dict[str, Any]]]] = None,
                 schema: Optional[str] = None, refusal_ok: bool = False) -> None:
        self.strict_schema = strict_schema
        self.conn = sqlite3.connect(":memory:")
        self.conn.create_collation("REVERSE", lambda a, b: (a < b) - (a > b))
        self.conn.executescript(schema or (SCHEMA_STRICT if strict_schema else SCHEMA_LOOSE))
        pool = STRICT_VALUES if strict_schema else LOOSE_VALUES
        for key, row in rows if rows is not None else self.default_rows(pool):
            self.insert_t(key, row)
        for i, (k, w) in enumerate([(5, "5"), (1000, "a"), (None, "abc"), (0, None)] if schema is None else [], 1):
            self.conn.execute("INSERT INTO u (id, k, w) VALUES (?, ?, ?)", (i, k, w))
        self.conn.commit()
        self.select = select
        self.manager = MaterializedViewManager(
            self.conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT, sqlite_strict_backing=strict_backing
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                self.plan = self.manager.register_view(view_sql=f"CREATE VIEW mv AS {select}")
            except UnsupportedMaterializedViewError as exc:
                if refusal_ok:
                    raise
                raise AssertionError(f"{select}: refused: {exc}") from exc
            except sqlite3.Error as exc:  # e.g. a STRICT store that rejects a value the live column holds
                raise AssertionError(f"{select}: registration failed: {exc}") from exc
        self.conn.execute(f"CREATE TEMP VIEW lv AS {select}")
        self.conn.execute("CREATE TEMP VIEW lv_unpushed AS SELECT * FROM lv LIMIT -1")
        self.cur = self.conn.cursor()

    @staticmethod
    def default_rows(pool: Dict[str, Tuple[Any, ...]]) -> List[Tuple[int, Dict[str, Any]]]:
        rows = []
        for key in range(1, 9):
            rows.append((key, {c: values[(key * 3 + i) % len(values)] for i, (c, values) in enumerate(pool.items())}))
        return rows

    def insert_t(self, key: int, row: Dict[str, Any]) -> None:
        names = ["id", *row]
        self.conn.execute(
            f"INSERT INTO t ({', '.join(names)}) VALUES ({', '.join('?' for _ in names)})", (key, *row.values())
        )

    def differences(self) -> List[str]:
        found = read_differences(self.cur, "mv", "lv", "lv_unpushed")
        mv_aff = column_affinities(self.cur, "mv", self.strict_schema)
        live_aff = column_affinities(self.cur, "lv", self.strict_schema)
        # Before 3.44 SQLite reports no declared type for a CAST or for a column declared BLOB or without a type, so
        # the reported types are no oracle there; the reads above (against columns of every affinity) are.
        if mv_aff != live_aff and sqlite3.sqlite_version_info >= (3, 44, 0):
            found.append(f"affinity: materialized {mv_aff} live {live_aff}")
        return found

    def close(self) -> None:
        self.conn.close()


def check_transitions(test: unittest.TestCase, fixture: Fixture, label: str, dml: Sequence[Callable[[Fixture], None]]) -> None:
    """The view equals the live view after population and after each transition (a rollback included)."""
    for stage in ["population", *(f"step {i}" for i in range(len(dml)))]:
        if stage != "population":
            dml[int(stage.split()[1])](fixture)
        found = fixture.differences()
        if found:
            test.fail(f"{label}: after {stage}: {len(found)} differences, first {found[:2]}")


def transitions(strict_schema: bool) -> List[Callable[[Fixture], None]]:
    pool = STRICT_VALUES if strict_schema else LOOSE_VALUES

    def insert(f: Fixture) -> None:
        f.insert_t(20, {c: values[0] for c, values in pool.items()})
        f.conn.commit()

    def insert_other(f: Fixture) -> None:
        f.insert_t(21, {c: values[1] for c, values in pool.items()})
        f.conn.commit()

    def update_keys(f: Fixture) -> None:
        for column, values in pool.items():
            f.conn.execute(f"UPDATE t SET {column} = ? WHERE id = 3", (values[2],))
        f.conn.commit()

    def update_back(f: Fixture) -> None:
        for column, values in pool.items():
            f.conn.execute(f"UPDATE t SET {column} = ? WHERE id <= 4", (values[1],))
        f.conn.commit()

    def delete(f: Fixture) -> None:
        f.conn.execute("DELETE FROM t WHERE id IN (2, 20)")
        f.conn.commit()

    def rollback(f: Fixture) -> None:
        f.insert_t(30, {c: values[0] for c, values in pool.items()})
        f.conn.execute("UPDATE t SET gi = NULL")
        f.conn.rollback()

    def bulk(f: Fixture) -> None:
        f.conn.execute("DELETE FROM t")
        f.conn.commit()

    return [insert, insert_other, update_keys, update_back, delete, rollback, bulk, insert]


# Views over SCHEMA_LOOSE: the shapes of the reports (a grouping key, COUNT, TOTAL) and the other output kinds.
LOOSE_SHAPES = {
    "text key": "SELECT gt AS g, MAX(v) AS m FROM t GROUP BY gt",
    "integer key with every aggregate": (
        "SELECT gi AS k, COUNT(*) AS c, SUM(v) AS s, TOTAL(x) AS tt, MAX(v) AS mx, MIN(gt) AS mn FROM t GROUP BY gi"
    ),
    "nocase key": "SELECT gc AS k, COUNT(*) AS c FROM t GROUP BY gc",
    "every key affinity": "SELECT gi, gt, gr, gn, gb, ga, COUNT(*) AS c FROM t GROUP BY gi, gt, gr, gn, gb, ga",
    "expression key": "SELECT gi + 0 AS k, COUNT(*) AS c FROM t GROUP BY gi + 0",
    "cast key": "SELECT CAST(gt AS INTEGER) AS k, COUNT(*) AS c FROM t GROUP BY CAST(gt AS INTEGER)",
    "ungrouped aggregates": "SELECT COUNT(*) AS c, TOTAL(x) AS tt, SUM(v) AS s, MAX(gt) AS m FROM t",
    "plain projection": "SELECT id, gi, gt, gr, gn, gb, ga, gc, gv, v, x FROM t",
    "expressions": "SELECT id, gi + 1 AS e, CAST(gt AS TEXT) AS ct, gc COLLATE RTRIM AS cr, +gi AS pu FROM t",
    "distinct": "SELECT DISTINCT gi, gt, gc FROM t",
    "join": "SELECT t.gi, t.gt, u.w, u.n FROM t JOIN u ON u.k = t.gi",
    "join aggregate": "SELECT t.gt AS g, COUNT(*) AS c, SUM(t.v) AS s FROM t JOIN u ON u.k = t.gi GROUP BY t.gt",
    "union all": "SELECT gi AS a, gt AS b FROM t UNION ALL SELECT k, w FROM u",
    "any column outside a strict table": "SELECT id, gy FROM t",
    "any key": "SELECT gy, COUNT(*) AS c FROM t GROUP BY gy",
    "any filter": "SELECT id FROM t WHERE gy = '5' OR gy = 5.5",
    "float literals": "SELECT id, 5.0 AS c, -2.5e3 AS d, gi FROM t",
    "real next to a float literal": "SELECT gr AS r FROM t UNION ALL SELECT 0.0 UNION ALL SELECT -0.5",
    "typeless first arm and a NULL arm": "SELECT id, ga AS c FROM t UNION ALL SELECT id, NULL FROM u",
    "NULL first arm and a typeless one": "SELECT id, NULL AS c FROM u UNION ALL SELECT id, ga FROM t",
    "rowids": "SELECT rowid AS r FROM t UNION ALL SELECT rowid FROM u",
    "cte with a column list": "WITH c(a2, b2) AS (SELECT gi, gt FROM t) SELECT a2, b2 FROM c UNION ALL SELECT k, w FROM u",
    "collation inside an aggregate": "SELECT gt AS g, SUM(gi COLLATE NOCASE = 5) AS s FROM t GROUP BY gt",
    "window": "SELECT id, gi, gt, ROW_NUMBER() OVER (ORDER BY id) AS rn, SUM(v) OVER () AS sv FROM t",
}
STRICT_SHAPES = {
    "text key": "SELECT gt AS g, MAX(v) AS m FROM t GROUP BY gt",
    "any filter": "SELECT id FROM t WHERE ga = '5' OR ga = 5.5",
    "integer key with counters": "SELECT gi AS k, COUNT(*) AS c, SUM(v) AS s, TOTAL(x) AS tt FROM t GROUP BY gi",
    "every key type": "SELECT gi, gt, gr, gb, ga, gc, COUNT(*) AS c FROM t GROUP BY gi, gt, gr, gb, ga, gc",
    "plain projection": "SELECT id, gi, gt, gr, gb, ga, gc, v, x FROM t",
    "distinct": "SELECT DISTINCT gi, gt, gc FROM t",
    "join": "SELECT t.gi, t.gt, u.w FROM t JOIN u ON u.k = t.gi",
}


# ---- Generated views: schema-aware, over every declared type of the schema -------------------------------------

LOOSE_COLUMNS = ("gi", "gt", "gr", "gn", "gb", "ga", "gc", "gv")
STRICT_COLUMNS = ("gi", "gt", "gr", "gb", "ga", "gc")
CAST_TYPES = ("INTEGER", "TEXT", "REAL", "NUMERIC", "BLOB")
# Columns of a same affinity, so that the arms of a generated compound select agree (and one that does not is refused).
AFFINITY_GROUPS_LOOSE = (("gi", "v"), ("gt", "gc", "gv"), ("gr", "x"), ("gn",), ("gb", "ga"))


@st.composite
def _output_items(draw: Any, columns: Sequence[str], grouped: bool, extra: Sequence[str] = ()) -> List[str]:
    """Output expressions: a column, an expression, a CAST, an explicit collation (never as a grouping key: which
    spelling of two equal values a group shows is plan-dependent) or unary plus."""
    pool = list(columns) + list(extra)
    items: List[str] = []
    for _ in range(draw(st.integers(1, 3))):
        column = draw(st.sampled_from(pool))
        form = draw(st.sampled_from(
            ["col", "col", "col", "plus0", "cast", "coalesce", "uplus"] + ([] if grouped else ["collate"])
        ))
        if form == "col":
            items.append(column)
        elif form == "plus0":
            items.append(f"{column} + 0")
        elif form == "cast":
            items.append(f"CAST({column} AS {draw(st.sampled_from(CAST_TYPES))})")
        elif form == "coalesce":
            items.append(f"COALESCE({column}, {draw(st.sampled_from(pool))})")
        elif form == "uplus":
            items.append(f"+{column}")
        else:
            items.append(f"{column} COLLATE {draw(st.sampled_from(['NOCASE', 'RTRIM', 'BINARY']))}")
    return list(dict.fromkeys(items))


@st.composite
def generated_view(draw: Any, strict: bool) -> str:
    columns = STRICT_COLUMNS if strict else LOOSE_COLUMNS
    kind = draw(st.sampled_from(["plain", "grouped", "ungrouped", "distinct", "join", "union"]))
    if kind == "plain":
        keys = draw(_output_items(columns, grouped=False))
        return "SELECT id, " + ", ".join(f"{e} AS c{i}" for i, e in enumerate(keys)) + " FROM t"
    if kind == "distinct":
        keys = draw(_output_items(columns, grouped=True))
        return "SELECT DISTINCT " + ", ".join(f"{e} AS c{i}" for i, e in enumerate(keys)) + " FROM t"
    aggregates = draw(st.lists(st.sampled_from(["COUNT(*)", "COUNT(gt)", "SUM(v)", "TOTAL(x)", "MIN(gt)", "MAX(gi)", "MAX(v)"]), min_size=1, max_size=3, unique=True))
    if kind == "ungrouped":
        return "SELECT " + ", ".join(f"{e} AS a{i}" for i, e in enumerate(aggregates)) + " FROM t"
    if kind == "grouped":
        keys = draw(_output_items(columns, grouped=True))
        return (
            "SELECT " + ", ".join(f"{e} AS k{i}" for i, e in enumerate(keys))
            + ", " + ", ".join(f"{e} AS a{i}" for i, e in enumerate(aggregates))
            + " FROM t GROUP BY " + ", ".join(keys)
        )
    if kind == "join":
        items = draw(_output_items(["t." + c for c in columns], grouped=False, extra=["u.w", "u.k"]))
        return "SELECT " + ", ".join(f"{e} AS c{i}" for i, e in enumerate(items)) + " FROM t JOIN u ON u.k = t.gi"
    # union: one column per arm, from the same affinity group in both unless the draw says otherwise
    left = draw(st.sampled_from(columns if strict else [c for g in AFFINITY_GROUPS_LOOSE for c in g]))
    right = draw(st.sampled_from(("k", "w", "n") if not strict else ("k", "w")))
    return f"SELECT {left} AS a FROM t UNION ALL SELECT {right} FROM u"


class GeneratedViewTests(unittest.TestCase):
    """Property: any view the generator writes either is refused (with a typed refusal) or equals the live view
    on every read of the battery after population and after every transition."""

    def run_generated(self, select: str, strict_schema: bool) -> None:
        try:
            fixture = Fixture(select, strict_schema=strict_schema, refusal_ok=True)
        except REFUSALS:
            return
        try:
            check_transitions(self, fixture, select, transitions(strict_schema))
        finally:
            fixture.close()

    @settings(max_examples=60, deadline=None, derandomize=True, suppress_health_check=list(HealthCheck))
    @given(generated_view(strict=False))
    def test_views_over_loosely_typed_tables(self, select: str) -> None:
        self.run_generated(select, strict_schema=False)

    @skip_on_strict_trigger_bug
    @settings(max_examples=30, deadline=None, derandomize=True, suppress_health_check=list(HealthCheck))
    @given(generated_view(strict=True))
    def test_views_over_strict_tables(self, select: str) -> None:
        self.run_generated(select, strict_schema=True)


RANDOM_WRITE_VIEWS = (
    "SELECT gi, gt, gr, gn, gb, ga, gc, COUNT(*) AS c, SUM(v) AS s, MAX(gt) AS m, TOTAL(x) AS tt "
    "FROM t GROUP BY gi, gt, gr, gn, gb, ga, gc",
    "SELECT gt AS k, MIN(gi) AS lo FROM t GROUP BY gt",
    "SELECT DISTINCT gi, gt, gn FROM t",
    "SELECT id, gi, gt, gr, gn, gb, ga, gc, gv FROM t",
)


@st.composite
def write_sequences(draw: Any) -> Tuple[int, List[Tuple[Any, ...]]]:
    """Writes of values of every storage class to the columns the view keys on (the maintenance compares stored
    keys with the written ones): inserts, updates of one column of a row, deletes, rolled-back writes."""
    view = draw(st.integers(0, len(RANDOM_WRITE_VIEWS) - 1))
    columns = list(LOOSE_VALUES)
    ops: List[Tuple[Any, ...]] = []
    for _ in range(draw(st.integers(3, 6))):
        kind = draw(st.sampled_from(["insert", "update", "update", "delete", "rollback"]))
        key = draw(st.integers(1, 12))
        if kind == "insert":
            ops.append((kind, 0, {c: draw(st.sampled_from(LOOSE_VALUES[c])) for c in columns}))
        elif kind == "update":
            column = draw(st.sampled_from(columns))
            ops.append((kind, key, column, draw(st.sampled_from(LOOSE_VALUES[column]))))
        else:
            ops.append((kind, key))
    return view, ops


class RandomWriteTests(unittest.TestCase):
    @settings(max_examples=25, deadline=None, derandomize=True, suppress_health_check=list(HealthCheck))
    @given(write_sequences())
    def test_the_maintenance_keeps_the_view_equal_to_the_live_view(self, sequence: Tuple[int, List[Tuple[Any, ...]]]) -> None:
        view, ops = sequence
        fixture = Fixture(RANDOM_WRITE_VIEWS[view])
        try:
            for i, op in enumerate(ops):
                if op[0] == "insert":
                    fixture.insert_t(100 + i, op[2])
                    fixture.conn.commit()
                elif op[0] == "update":
                    fixture.conn.execute(f"UPDATE t SET {op[2]} = ? WHERE id = ?", (op[3], op[1]))
                    fixture.conn.commit()
                elif op[0] == "delete":
                    fixture.conn.execute("DELETE FROM t WHERE id = ?", (op[1],))
                    fixture.conn.commit()
                else:
                    fixture.conn.execute("UPDATE t SET gt = gi, gi = gt WHERE id <= ?", (op[1],))
                    fixture.conn.rollback()
                found = fixture.differences()
                if found:
                    self.fail(f"{RANDOM_WRITE_VIEWS[view]}: after {ops[:i + 1]}: {len(found)} differences, first {found[:2]}")
        finally:
            fixture.close()


class ResultColumnTests(unittest.TestCase):
    def check(self, select: str, *, strict_schema: bool = False, strict_backing: bool = False) -> None:
        fixture = Fixture(select, strict_schema=strict_schema, strict_backing=strict_backing)
        try:
            check_transitions(self, fixture, select, transitions(strict_schema))
        finally:
            fixture.close()

    def check_unless_refused_before_3_44(self, select: str) -> None:
        """``check``, except that before 3.44 a compound select whose arms differ may be refused: there the column has
        the affinity of the first arm, which no table column keeps for the values of the others (and which of those
        values SQLite converts differs from one version to the next, so the arms that agree are the only ones kept)."""
        if BEFORE_3_44:
            try:
                Fixture(select, refusal_ok=True).close()
            except UnsupportedMaterializedViewError:
                return
        self.check(select)

    def test_reports_group_key_keeps_the_affinity_of_its_column(self) -> None:
        # t(g TEXT) holds '5' and '05'; `WHERE g = 5` converts 5 to '5' on a TEXT column.
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, v INTEGER);"
            "INSERT INTO t VALUES (1, '5', 1), (2, '05', 2);"
        )
        conn.commit()
        select = "SELECT g, MAX(v) AS m FROM t GROUP BY g"
        register(MaterializedViewManager(conn, dialect=Dialect.SQLITE), select)
        conn.execute(f"CREATE TEMP VIEW lv AS {select}")
        for sql in ("SELECT * FROM {} WHERE g = 5", "SELECT * FROM {} WHERE g > 4", "SELECT * FROM {} WHERE g = '5'"):
            self.assertEqual(
                sorted(conn.execute(sql.format("mv")).fetchall()), sorted(conn.execute(sql.format("lv")).fetchall()), sql
            )
        self.assertEqual(conn.execute("SELECT * FROM mv WHERE g = 5").fetchall(), [("5", 1)])

    def test_counts_and_totals_have_no_affinity(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, x REAL);"
            "INSERT INTO t VALUES (1, 1.0), (2, 2.0), (3, 0.0);"
        )
        conn.commit()
        select = "SELECT COUNT(*) AS c, TOTAL(x) AS s FROM t"
        register(MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT), select)
        # COUNT(*) is 3 and TOTAL(x) is 3.0; neither has an affinity, so the text '3' equals neither.
        self.assertEqual(conn.execute("SELECT * FROM mv WHERE c = '3'").fetchall(), [])
        self.assertEqual(conn.execute("SELECT * FROM mv WHERE s = '3'").fetchall(), [])
        self.assertEqual(conn.execute("SELECT * FROM mv WHERE c = 3 AND s = 3").fetchall(), [(3, 3.0)])

    def test_indexes_serve_the_reads_of_columns_the_reader_reads_through_an_expression(self) -> None:
        # The reader reads COUNT(*) behind a unary plus and a CAST column through CAST(c AS NUMERIC), so a filter or an
        # ordering on the materialized view is one on that expression, which only an index on the expression serves.
        # The answers are the live view's; the plans are what keeps the reads from scanning the table.
        conn = sqlite3.connect(":memory:")
        conn.executescript("CREATE TABLE t (id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, g TEXT);")
        conn.executemany("INSERT INTO t (ts, g) VALUES (?, ?)", [(i * 7, f"g{i % 50}") for i in range(2000)])
        conn.commit()
        manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT)
        select = "SELECT ts / 60 AS m, CAST(g AS NUMERIC) AS k, COUNT(*) AS c FROM t GROUP BY ts / 60, CAST(g AS NUMERIC)"
        register(manager, select + "; CREATE INDEX ixc ON mv (c DESC)")
        conn.execute(f"CREATE TEMP VIEW lv AS {select}")
        reads = {
            "SELECT * FROM {} WHERE m = 77 ORDER BY k": "__grp",
            "SELECT * FROM {} WHERE m BETWEEN 40 AND 50 ORDER BY m, k": "__grp",
            "SELECT c FROM {} ORDER BY c DESC LIMIT 10": "ixc",
            "SELECT * FROM {} WHERE c = 7 ORDER BY m, k": "ixc",
        }
        for sql, index in reads.items():
            with self.subTest(sql=sql):
                self.assertEqual(conn.execute(sql.format("mv")).fetchall(), conn.execute(sql.format("lv")).fetchall())
                details = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql.format("mv"))]
                self.assertTrue(any(index in detail for detail in details), details)
                # a scan of the table without an index is the plan the reader's expression would force
                self.assertFalse(any(d.startswith("SCAN") and " USING " not in d for d in details), details)

    def test_the_index_of_a_column_the_reader_reads_as_stored_is_on_the_column(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.executescript("CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT);")
        manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT)
        register(manager, "SELECT g, COUNT(*) AS c FROM t GROUP BY g; CREATE INDEX ixg ON mv (g)")
        sqls = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL"))
        self.assertTrue(sqls and all("+" not in sql for sql in sqls.values()), sqls)  # g and the group key: bare columns
        conn.close()

    def test_a_view_over_a_plain_view_is_not_declared_strict(self) -> None:
        """The columns of a plain view are not analysed: a view over one keeps its backing tables non-STRICT even when
        every table underneath is STRICT (conservative: a STRICT store raises in the maintenance trigger)."""
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, a INTEGER, s TEXT) STRICT;"
            "CREATE VIEW pv AS SELECT id, a, s FROM t;"
        )
        manager = MaterializedViewManager(
            conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT, sqlite_strict_backing=True
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            direct = manager.register_view(view_sql="CREATE VIEW mv_direct AS SELECT id, a, s FROM t")
            through = manager.register_view(view_sql="CREATE VIEW mv_through AS SELECT id, a, s FROM pv")
        self.assertIn("STRICT", direct.backing_table_ddl)
        self.assertNotIn("STRICT", through.backing_table_ddl)
        conn.close()

    def test_shapes_over_loosely_typed_tables(self) -> None:
        for label, select in LOOSE_SHAPES.items():
            with self.subTest(shape=label):
                self.check(select)

    @skip_on_strict_trigger_bug
    def test_shapes_over_strict_tables(self) -> None:
        for label, select in STRICT_SHAPES.items():
            with self.subTest(shape=label):
                self.check(select, strict_schema=True)

    @skip_on_strict_trigger_bug
    def test_shapes_with_strict_backing_tables(self) -> None:
        for label, select in STRICT_SHAPES.items():
            with self.subTest(shape=label):
                self.check(select, strict_schema=True, strict_backing=True)

    def stored_sql(self, fixture: Fixture, name: str) -> str:
        return " ".join(fixture.conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (name,)).fetchone()[0].split())

    @skip_on_strict_trigger_bug
    def test_strict_backing_tables_stay_strict_over_strict_sources_only(self) -> None:
        select = "SELECT gt AS g, gi AS k, COUNT(*) AS c FROM t GROUP BY gt, gi"
        strict = Fixture(select, strict_schema=True, strict_backing=True)
        loose = Fixture(select, strict_backing=True)
        try:
            # Over STRICT tables a TEXT column holds nothing but text, so the stored column is STRICT TEXT.
            self.assertTrue(self.stored_sql(strict, "__matview_store_mv").endswith("STRICT"), self.stored_sql(strict, "__matview_store_mv"))
            # Over loosely typed tables a TEXT column may hold a BLOB, which a STRICT TEXT column would reject
            # inside the user's write: that table stays an ordinary one with the affinity of the live column.
            sql = self.stored_sql(loose, "__matview_store_mv")
            self.assertNotIn("STRICT", sql)
            self.assertIn(" g TEXT", sql)
            # A key of no affinity (declared BLOB) and a counter are fixed by the plan wherever they come from.
            blob = Fixture("SELECT gb, COUNT(*) AS c FROM t GROUP BY gb", strict_backing=True)
            try:
                self.assertTrue(self.stored_sql(blob, "__matview_store_mv").endswith("STRICT"))
            finally:
                blob.close()
        finally:
            strict.close()
            loose.close()

    def test_reader_strips_the_affinity_of_expressions_only(self) -> None:
        fixture = Fixture("SELECT gt AS k, gi + 0 AS e, COUNT(*) AS c, MAX(v) AS m FROM t GROUP BY gt, gi + 0")
        try:
            reader = self.stored_sql(fixture, "mv")
            # The key column is a column of the live view too: its index stays usable through the reader.
            self.assertEqual(reader, "CREATE VIEW mv AS SELECT k, +e AS e, +c AS c, +m AS m FROM __matview_store_mv")
        finally:
            fixture.close()

    def refusal(self, select: str, **kwargs: Any) -> str:
        """The message with which ``select`` is refused; the test fails by assertion if it registers."""
        try:
            Fixture(select, refusal_ok=True, **kwargs).close()
        except UnsupportedMaterializedViewError as exc:
            return str(exc)
        self.fail(f"{select} was registered")

    def leftovers(self, select: str, schema: str = SCHEMA_LOOSE) -> List[str]:
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema)
        conn.commit()
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                MaterializedViewManager(conn, dialect=Dialect.SQLITE).register_view(f"CREATE VIEW mv AS {select};")
        except UnsupportedMaterializedViewError:
            pass
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE name NOT IN ('t', 'u', 'pu') AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '__matview_catalog%'")]
        conn.close()
        return names

    def test_numeric_arms_a_stored_column_would_convert_are_refused_with_a_remedy(self) -> None:
        """SQLite keeps the INTEGER affinity of the first arm of ``gi UNION ALL gr`` and returns the REAL arm's 5.0 as
        it is, which an INTEGER table column would store as 5: no stored column can be this column."""
        setup = "CREATE VIEW pu AS SELECT gi AS x FROM t UNION ALL SELECT gr FROM t;"
        for select, schema in (
            ("SELECT gi AS a FROM t UNION ALL SELECT gr FROM t", SCHEMA_LOOSE),
            ("SELECT gi AS a FROM t UNION ALL SELECT gr FROM t UNION ALL SELECT gn FROM t", SCHEMA_LOOSE),
            ("SELECT gi AS a FROM t UNION ALL SELECT 5.0", SCHEMA_LOOSE),  # an INTEGER column stores 5.0 as 5
            ("SELECT gn AS a FROM t UNION ALL SELECT 5.0", SCHEMA_LOOSE),
            ("SELECT a FROM (SELECT gi AS a FROM t UNION ALL SELECT gr FROM t) AS d", SCHEMA_LOOSE),
            ("SELECT x FROM pu", SCHEMA_LOOSE + setup),
        ):
            with self.subTest(select=select):
                message = self.refusal(select, schema=schema)
                self.assertIn("values that its table column would change", message)
                self.assertIn("unary plus", message)
                self.assertEqual(self.leftovers(select, schema), [], "a refused registration must leave nothing behind")

    def test_a_negative_zero_literal_is_not_a_value_a_real_column_keeps(self) -> None:
        """A REAL column stores -0.0 as the integer 0 and reads +0.0 back (measured on 3.46 and 3.54): an arm that is
        the literal ``-0.0`` (written in any way) cannot be an arm of a stored REAL column, where an arm 0.0 or any other
        real can. The refusal has the remedy of the other arms a column would change."""
        for zero in ("-0.0", "-0e0", "-0.", "-.0", "-0.0e5", "- 0.0"):
            select = f"SELECT id, gr AS c FROM t UNION ALL SELECT id, {zero} FROM t"
            with self.subTest(select=select):
                message = self.refusal(select)
                self.assertIn("values that its table column would change", message)
                self.assertIn("unary plus", message)
        for select in (
            "SELECT id, +gr AS c FROM t UNION ALL SELECT id, -0.0 FROM t",  # the remedy
            "SELECT id, gr AS c FROM t UNION ALL SELECT id, 0.0 FROM t",
            "SELECT id, gr AS c FROM t UNION ALL SELECT id, -2.5 FROM t",
            "SELECT id, gi AS c FROM t UNION ALL SELECT id, -0 FROM t",  # the integer 0 has no sign
        ):
            with self.subTest(select=select):
                self.check(select)

    def test_the_remedy_of_a_refused_compound_registers_and_is_equal_to_the_live_view(self) -> None:
        for select in (
            "SELECT +gi AS a FROM t UNION ALL SELECT +gr FROM t",
        ):
            with self.subTest(select=select):
                self.check(select)

    def test_the_collation_of_a_column_passes_a_unary_plus_a_cast_and_parentheses_and_nothing_else(self) -> None:
        """SQLite hands the implicit collation of a column up through CAST, a unary plus and parentheses
        (``sqlite3ExprCollSeq``) and through no operator: ``-gc`` compares BINARY, ``+gc`` NOCASE; an explicit COLLATE
        propagates through every operator. A key or a column of the view is stored under the one the engine gives it."""
        for select in (
            "SELECT -gc AS o, COUNT(*) AS c FROM t GROUP BY -gc",
            "SELECT id, -gc AS o, MIN(gi) OVER (PARTITION BY gi) AS m FROM t",
            "SELECT ~gi AS o, gc || '' AS p, COUNT(*) AS c FROM t GROUP BY ~gi, gc || ''",
            "SELECT +gc AS o, COUNT(*) AS c FROM t GROUP BY +gc",
            "SELECT (gc) AS o, CAST(gc AS TEXT) AS p, COUNT(*) AS c FROM t GROUP BY (gc), CAST(gc AS TEXT)",
            "SELECT -(gc COLLATE RTRIM) AS o, COUNT(*) AS c FROM t GROUP BY -(gc COLLATE RTRIM)",
            "SELECT gc + 1 AS o, COUNT(*) AS c FROM t GROUP BY gc + 1",
            "SELECT -gc COLLATE BINARY AS o, COUNT(*) AS c FROM t GROUP BY -gc COLLATE BINARY",  # the remedy of the refusal
        ):
            with self.subTest(select=select):
                self.check(select)

    def test_a_store_that_would_not_have_the_collation_of_the_view_is_refused_with_a_remedy_and_without_blame(self) -> None:
        message = MaterializedViewManager._stored_sqlite_columns_refusal(
            "mv", ["o", "n"], [("NONE", "NOCASE"), ("TEXT", "BINARY")], [("NONE", "BINARY"), ("NONE", "BINARY")]
        )
        self.assertNotIn("defect", message)
        self.assertIn("COLLATE BINARY", message)  # o: the collation the view's column has
        self.assertIn("+<expression>", message)  # n: no affinity
        self.assertIn("Remedy", message)

    def test_compound_columns_of_mixed_affinity_are_stored_without_one(self) -> None:
        """The live view answers a filter on ``gi UNION ALL w`` by how SQLite plans it (compared by each arm's affinity
        when pushed into the arms, by the view's when not): the default guarantee is any plan-admissible result, and
        the stored column without affinity equals the unpushed read (``read_differences`` accepts either)."""
        for select in (
            "SELECT gi AS a FROM t UNION ALL SELECT w FROM u",  # INTEGER + TEXT
            "SELECT gn AS a FROM t UNION ALL SELECT gt FROM t",  # NUMERIC + TEXT
            "SELECT gt FROM t UNION ALL SELECT 'total'",  # TEXT + literal
            "SELECT gr AS a FROM t UNION ALL SELECT NULL",  # REAL + NULL
            "SELECT NULL AS a UNION ALL SELECT gr FROM t",
            "SELECT gr AS a FROM t UNION ALL SELECT gi FROM t",  # REAL + INTEGER
            "SELECT gi AS a FROM t UNION ALL SELECT gt FROM t UNION ALL SELECT gb FROM t",  # three arms
            "SELECT a FROM (SELECT gi AS a FROM t UNION ALL SELECT gt FROM t) AS d",  # nested
            "SELECT a FROM (SELECT gi AS a FROM t UNION ALL SELECT gt FROM t)",  # an unaliased derived table
            "SELECT gi AS a FROM t UNION SELECT gt FROM t",
            "SELECT gn AS a FROM t INTERSECT SELECT gt FROM t",
            "SELECT gn AS a FROM t EXCEPT SELECT gt FROM t",
            "SELECT gi AS a FROM t UNION ALL SELECT gt FROM t ORDER BY 1 LIMIT 5",
            "SELECT t.id, d.c FROM t, (SELECT gt AS c FROM t UNION ALL SELECT 0) AS d",
            "SELECT gi AS a FROM t UNION ALL SELECT 0",
        ):
            with self.subTest(select=select):
                self.check_unless_refused_before_3_44(select)

    def test_mixed_compound_columns_are_announced_and_agreeing_ones_are_not(self) -> None:
        """Storing such a column without an affinity is the plan-admissible result, not the only one the live view's
        plan can return: it is announced at registration, with the remedy, and a compound that agrees is not."""
        schema = SCHEMA_LOOSE
        mixed = {
            "SELECT gi AS a FROM t UNION ALL SELECT w FROM u": ["a"],
            "SELECT gi AS a, gt AS b FROM t UNION ALL SELECT w, w FROM u": ["a"],
            "SELECT gt AS a FROM t UNION ALL SELECT gi FROM t": ["a"],
            "SELECT gi AS a FROM t UNION ALL SELECT gt FROM t UNION ALL SELECT gb FROM t": ["a"],
        }
        agreeing = (
            "SELECT gi AS a, gt AS b FROM t UNION ALL SELECT k, w FROM u",
            "SELECT gi AS a FROM t UNION ALL SELECT NULL",
            "SELECT gb AS a FROM t UNION ALL SELECT gb FROM t",
            "SELECT gt AS a FROM t",
            "SELECT +gi AS a FROM t UNION ALL SELECT +gt FROM t",
        )
        for select, columns in {**({} if BEFORE_3_44 else mixed), **{a: [] for a in agreeing}}.items():  # refused before 3.44
            with self.subTest(select=select), warnings.catch_warnings():
                warnings.simplefilter("ignore")
                plan = generate_materialized_view(schema, f"CREATE VIEW mv AS {select}", dialect=Dialect.SQLITE)
                notes = [d for d in plan.strategy_diagnostics if d.code == SQLITE_COMPOUND_AFFINITY_PLAN_DEPENDENT]
                self.assertEqual([list(d.columns) for d in notes], [columns] if columns else [])
                if notes:
                    self.assertIn("plan-admissible", notes[0].message)
                    self.assertIn("CAST the arms", notes[0].message)

    # One compound column for each kind of arm that compares by no affinity next to one that does (or by another).
    PLAN_DEPENDENT_SHAPES = (
        "SELECT gi AS a FROM t UNION ALL SELECT 5 FROM u",  # an INTEGER literal next to an INTEGER column
        "SELECT gi AS a FROM t UNION ALL SELECT 0",
        "SELECT 5 AS a FROM u UNION ALL SELECT gi FROM t",
        "SELECT gr AS a FROM t UNION ALL SELECT 5.5 FROM u",  # a REAL literal
        "SELECT gn AS a FROM t UNION ALL SELECT 5 FROM u",
        "SELECT gt AS a FROM t UNION ALL SELECT '5' FROM u",  # a string literal next to a TEXT column
        "SELECT gt AS a FROM t UNION ALL SELECT w || '' FROM u",  # an expression
        "SELECT gi AS a FROM t UNION ALL SELECT -5 FROM u",
        "SELECT a FROM (SELECT gi AS a FROM t UNION ALL SELECT 5) AS d",  # through a derived table
    )
    # arms that compare alike: the same affinity, none at all, a NULL, a CAST to the affinity of the column
    AGREEING_SHAPES = (
        "SELECT gi AS a FROM t UNION ALL SELECT NULL FROM u",
        "SELECT NULL AS a UNION ALL SELECT gr FROM t",
        "SELECT gi AS a FROM t UNION ALL SELECT CAST(5 AS INTEGER) FROM u",
        "SELECT gt AS a FROM t UNION ALL SELECT CAST(k AS TEXT) FROM u",
        "SELECT gi AS a FROM t UNION ALL SELECT k FROM u",
        "SELECT gb AS a FROM t UNION ALL SELECT 5 FROM u",  # a BLOB column has no affinity, as the literal
        "SELECT gi + 0 AS a FROM t UNION ALL SELECT k + 1 FROM u",
        "SELECT gt AS a FROM t",
    )

    def notes(self, select: str) -> List[List[str]]:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            plan = generate_materialized_view(SCHEMA_LOOSE, f"CREATE VIEW mv AS {select}", dialect=Dialect.SQLITE)
        return [list(d.columns) for d in plan.strategy_diagnostics if d.code == SQLITE_COMPOUND_AFFINITY_PLAN_DEPENDENT]

    def engine_depends_on_the_plan(self, select: str) -> bool:
        """Whether the engine answers a filter on column ``a`` of ``select`` differently pushed into the arms and not
        (read through ``LIMIT -1``, which is a barrier), for some constant, over rows of every storage class."""
        conn = sqlite3.connect(":memory:")
        conn.executescript(SCHEMA_LOOSE)
        for key in range(9):
            row = {c: values[key % len(values)] for c, values in LOOSE_VALUES.items()}
            conn.execute(f"INSERT INTO t ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})", tuple(row.values()))
        conn.executemany("INSERT INTO u (k, w) VALUES (?, ?)", [(5, "5"), (6, "05"), (None, "a")])
        conn.execute(f"CREATE VIEW lv AS {select}")
        for constant in CONSTANTS + ("0", "6", "-5", "5.5", "total"):
            literal = "x'35'" if isinstance(constant, bytes) else repr(constant)
            pushed = sorted(map(repr, conn.execute(f"SELECT a FROM lv WHERE a = {literal}")))
            barrier = sorted(map(repr, conn.execute(f"SELECT a FROM (SELECT a FROM lv LIMIT -1) WHERE a = {literal}")))
            if pushed != barrier:
                return True
        return False

    def test_a_literal_or_an_expression_arm_next_to_a_column_is_announced(self) -> None:
        if BEFORE_3_44:
            self.skipTest("SQLite before 3.44 refuses a mixed compound")
        for select in self.PLAN_DEPENDENT_SHAPES:
            with self.subTest(select=select):
                self.assertEqual(self.notes(select), [["a"]])
                self.assertTrue(self.engine_depends_on_the_plan(select), "the note is not about something the engine does")

    def test_arms_that_compare_alike_are_not_announced_and_the_engine_agrees(self) -> None:
        if BEFORE_3_44:
            self.skipTest("SQLite before 3.44 refuses a mixed compound")
        for select in self.AGREEING_SHAPES:
            with self.subTest(select=select):
                self.assertEqual(self.notes(select), [])
                self.assertFalse(self.engine_depends_on_the_plan(select), "a plan-dependent column that is not announced")

    def test_the_reader_that_repeats_rows_strips_the_affinity_of_an_expression_too(self) -> None:
        """A UNION ALL over tables whose primary key can be NULL is stored once per distinct row with a count and read
        back through a recursive view (a second reader): its expression columns hold no affinity in the original."""
        schema = (
            "CREATE TABLE tb (id TEXT PRIMARY KEY, gi INTEGER, gt TEXT);"
            "CREATE TABLE ub (id TEXT PRIMARY KEY, k INTEGER, w TEXT);"
        )
        select = "SELECT gi + 0 AS e, gt FROM tb UNION ALL SELECT k + 0, w FROM ub"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema)
        manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                plan = manager.register_view(view_sql=f"CREATE VIEW mv AS {select}")
            except UnsupportedMaterializedViewError as exc:  # the proof of registration refuses a reader that differs
                self.fail(f"refused: {exc}")
        self.assertIn("__mv_row_count", plan.reader_view_ddl or "")
        conn.execute(f"CREATE TEMP VIEW lv AS {select}")
        conn.executemany("INSERT INTO tb VALUES (?, ?, ?)", [("a", 5, "x"), ("b", 5, "x"), ("c", 7, "y")])
        conn.executemany("INSERT INTO ub VALUES (?, ?, ?)", [("a", 5, "x"), ("b", None, "z")])
        for read in (
            "SELECT e, typeof(e), gt FROM {rel} ORDER BY 1, 3",
            "SELECT COUNT(*) FROM {rel} WHERE e = '5'",
            "SELECT COUNT(*) FROM {rel} WHERE e = 5",
            "SELECT COUNT(*) FROM {rel} WHERE e IN ('5')",
            "SELECT e FROM {rel} WHERE e BETWEEN '4' AND '6' ORDER BY 1",
        ):
            with self.subTest(read=read):
                self.assertEqual(
                    conn.execute(read.format(rel="mv")).fetchall(), conn.execute(read.format(rel="lv")).fetchall()
                )
        conn.close()

    def test_compound_arms_that_agree_are_maintained(self) -> None:
        for select in (
            "SELECT gi AS a, gt AS b FROM t UNION ALL SELECT k, w FROM u",
            "SELECT gi AS a, gt AS b FROM t UNION ALL SELECT NULL, NULL",  # NULL has no affinity and matches nothing
            "SELECT gi AS a FROM t UNION ALL SELECT CAST(0 AS INTEGER)",
            "SELECT 1 AS a, gt AS b FROM t UNION ALL SELECT 2, w FROM u",
            "SELECT id FROM t WHERE gi IN (SELECT gi FROM t UNION ALL SELECT gt FROM t)",  # a predicate, not an output
            "SELECT t.id, d.c || 'x' AS e FROM t, (SELECT gt AS c FROM t UNION ALL SELECT 0) AS d",
            "WITH c AS (SELECT gi AS x FROM t UNION SELECT gt FROM t) SELECT id FROM t WHERE gt IN (SELECT x FROM c)",
        ):
            with self.subTest(select=select):
                self.check(select)

    def test_a_derived_table_that_is_aggregated_is_not_refused_whatever_its_alias(self) -> None:
        for alias in ("AS d", ""):
            with self.subTest(alias=alias):
                self.check(f"SELECT g, SUM(x) AS s FROM (SELECT gt AS g, x FROM t UNION ALL SELECT w, k FROM u) {alias} GROUP BY g")

    def test_converting_affinities_are_stored_without_one_and_read_through_the_cast(self) -> None:
        """A REAL or NUMERIC table column converts what is written (CAST(5.0 AS NUMERIC) is the REAL 5.0, a NUMERIC
        column stores the integer 5; CAST('-0.0' AS REAL) is -0.0, a REAL column stores 0.0): a CAST is stored in a
        column without affinity and read through the same CAST, whatever it casts, and a column of a base table is
        stored with its affinity (it converted already)."""
        for select in (
            "SELECT id, CAST(gr AS NUMERIC) AS k FROM t",
            "SELECT id, CAST(gt AS REAL) AS r FROM t",
            "SELECT CAST(gr AS DECIMAL(10, 2)) AS k, COUNT(*) AS c FROM t GROUP BY CAST(gr AS DECIMAL(10, 2))",
            "SELECT CAST(gb AS NUMERIC) AS k FROM t",  # a BLOB column holds REALs and BLOBs
            "SELECT id, CAST(gt || '' AS REAL) AS r FROM t",
            "SELECT gt, CAST(SUM(v) AS NUMERIC) AS s FROM t GROUP BY gt",  # a REAL sum can be integral
            "SELECT gt, CAST(COUNT(*) AS NUMERIC) AS d FROM t GROUP BY gt",  # NUMERIC, not REAL: stays an integer
            "SELECT d.r FROM (SELECT DISTINCT CAST(gt AS REAL) AS r FROM t) AS d",
            "WITH c AS (SELECT DISTINCT CAST(gt AS REAL) AS r FROM t) SELECT r FROM c",
            "SELECT gr, gn, gv, id FROM t",
            "SELECT * FROM t",
            "SELECT t.gr AS a, u.w FROM t JOIN u ON u.k = t.gi",
            "SELECT gn, COUNT(*) AS c FROM t GROUP BY gn",
            "SELECT DISTINCT gr FROM t",
            "SELECT +CAST(gt AS REAL) AS r, CAST(gt AS INTEGER) AS i, CAST(gi AS TEXT) AS s FROM t",
            "SELECT CAST(gt AS NUMERIC) AS a, CAST(gi AS NUMERIC) AS b, CAST(gn AS DECIMAL(5, 2)) AS c FROM t",
            "SELECT CAST(gi AS REAL) AS a, CAST(gr AS DOUBLE) AS b, CAST(gr AS FLOAT) AS c FROM t",
            "SELECT gt, CAST(SUM(v) AS REAL) AS a, CAST(TOTAL(x) AS REAL) AS b, CAST(AVG(v) AS REAL) AS c FROM t GROUP BY gt",
            "SELECT CAST(gt AS NUMERIC) AS k, COUNT(*) AS c FROM t GROUP BY CAST(gt AS NUMERIC)",
            "SELECT CAST(gi AS REAL) AS a FROM t UNION ALL SELECT CAST(gt AS NUMERIC) FROM t",
        ):
            with self.subTest(select=select):
                if "UNION" in select:
                    self.check_unless_refused_before_3_44(select)
                    continue
                if BEFORE_3_44 and "GROUP BY CAST(" in select:
                    # SQLite 3.40 reads a grouped CAST ... AS NUMERIC key of the live view as the integer 5 behind a
                    # join (it materializes the grouped subquery in a NUMERIC column) and as the real 5.0 anywhere
                    # else; the materialized view always returns the second (engine quirk, 3.44 returns the real).
                    continue
                self.check(select)

    def test_a_column_that_is_cast_in_some_arms_and_not_in_others_is_refused(self) -> None:
        for select in (
            "SELECT CAST(gi AS REAL) AS a FROM t UNION ALL SELECT gr FROM t",
            "SELECT gr AS a FROM t UNION ALL SELECT CAST(gi AS REAL) FROM t",
        ):
            with self.subTest(select=select):
                self.assertIn("values that its table column would change", self.refusal(select))

    def test_the_column_of_a_using_join_and_the_rowid_of_a_joined_table(self) -> None:
        """A USING column is the one of the first table that has it (a COALESCE of both in a RIGHT or FULL JOIN, which
        has no type); the implicit rowid of a table is an INTEGER (and never a column of the other table)."""
        schema = (
            "CREATE TABLE t (id INTEGER PRIMARY KEY, k INTEGER, p TEXT);"
            "CREATE TABLE u (id INTEGER PRIMARY KEY, k TEXT, q, oid TEXT);"
            "CREATE TABLE w (id INTEGER PRIMARY KEY, k INTEGER);"
        )
        rows = [(1, {"k": 5, "p": "5"}), (2, {"k": 7, "p": "a"})]
        other = [(1, "5", 5), (2, "x", "5"), (3, "5", None)]
        selects = [
            "SELECT t.id, k FROM t JOIN u USING (k)",
            "SELECT t.id, k FROM t LEFT JOIN u USING (k)",
            "SELECT u.id, k FROM u JOIN t USING (k)",
            "SELECT u.id, k FROM u LEFT JOIN t USING (k)",
            "SELECT u.id, k FROM u NATURAL JOIN t",
            "SELECT t.id, u.q FROM t LEFT JOIN u USING (k)",
            "SELECT t.id AS a, t.rowid AS r FROM t JOIN u ON t.p = u.k",
            "SELECT t.rowid AS r, u.rowid AS s FROM t JOIN u ON t.k = u.rowid",
            "SELECT rowid AS r FROM t UNION ALL SELECT id FROM u",
            "SELECT oid AS r FROM u UNION ALL SELECT p FROM t",  # a column called oid is not the rowid
        ]
        if sqlite3.sqlite_version_info >= (3, 44, 0):  # before it a compound takes the affinity of its first arm
            selects.append("SELECT rowid AS r FROM t UNION ALL SELECT k FROM u")
        outer = []  # SQLite 3.39: the column is a COALESCE of both, typed as one of them: exact or refused
        if sqlite3.sqlite_version_info >= (3, 39, 0):
            outer += ["SELECT u.id, k FROM t RIGHT JOIN u USING (k)", "SELECT k FROM t FULL JOIN u USING (k)"]
            # of one type in both tables: exact; before 3.44 the type of a COALESCE is not reported at all (refused)
            (outer if BEFORE_3_44 else selects).extend(["SELECT w.id, k FROM t RIGHT JOIN w USING (k)", "SELECT k FROM t FULL JOIN w USING (k)"])
        for select in selects + outer:
            with self.subTest(select=select):
                try:
                    fixture = Fixture(select, schema=schema, rows=rows, refusal_ok=select in outer)
                except UnsupportedMaterializedViewError as exc:
                    self.assertIn("Remedy", str(exc))
                    continue
                try:
                    for key, value, extra in other:
                        fixture.conn.execute("INSERT INTO u (id, k, q) VALUES (?, ?, ?)", (key, value, extra))
                        fixture.conn.execute("INSERT INTO w (id, k) VALUES (?, ?)", (key, key + 4))
                        self.assertEqual(fixture.differences(), [], f"{select}: after insert {key}")
                    fixture.conn.execute("UPDATE t SET k = 8 WHERE id = 1")
                    fixture.conn.execute("DELETE FROM u WHERE id = 1")
                    self.assertEqual(fixture.differences(), [], f"{select}: after update and delete")
                finally:
                    fixture.close()

    def test_a_merged_using_column_of_mixed_affinities_is_exact_or_refused(self) -> None:
        """The column of a RIGHT or FULL JOIN ``USING`` is the COALESCE of the sources: each source's value as it holds
        it, converted by no affinity. The engine types it as the first source's column on 3.54 and as none on 3.46: where
        it reports REAL, a stored column of that affinity would hold the INTEGER 5 of the other table as 5.0 (live: 5).
        Whatever the engine reports, a registered view equals the live view or is refused with a remedy."""
        kinds = ("REAL", "INTEGER", "NUMERIC", "TEXT")
        schema = "".join(f"CREATE TABLE {name} (id INTEGER PRIMARY KEY, p {kind});" for name, kind in zip("abcd", kinds))
        values = (5, 5.0, 5.5, "5", "5.0", "x", None)
        refused, registered = [], []
        for first, second in itertools.permutations("abcd", 2):
            for join in ("FULL", "RIGHT"):
                select = f"SELECT p FROM {first} {join} JOIN {second} USING (p)"
                with self.subTest(select=select):
                    try:
                        fixture = Fixture(select, schema=schema, rows=[], refusal_ok=True)
                    except UnsupportedMaterializedViewError as exc:
                        self.assertIn("COALESCE", str(exc))
                        refused.append(select)
                        remedy = f"SELECT COALESCE({first}.p, {second}.p) AS p FROM {first} {join} JOIN {second} ON {first}.p = {second}.p"
                        fixture = Fixture(remedy, schema=schema, rows=[])  # the remedy of the refusal registers, and is exact
                        try:
                            for n, value in enumerate(values, 1):
                                fixture.conn.execute(f"INSERT INTO {second} (id, p) VALUES (?, ?)", (n, value))
                                self.assertEqual(fixture.differences(), [], f"{remedy}: after inserting {value!r}")
                        finally:
                            fixture.close()
                        continue
                    registered.append(select)
                    try:
                        for n, value in enumerate(values, 1):
                            fixture.conn.execute(f"INSERT INTO {second} (id, p) VALUES (?, ?)", (n, value))
                            self.assertEqual(fixture.differences(), [], f"{select}: after inserting {value!r}")
                            fixture.conn.execute(f"INSERT INTO {first} (id, p) VALUES (?, ?)", (n, value))
                            self.assertEqual(fixture.differences(), [], f"{select}: after inserting {value!r} in both")
                    finally:
                        fixture.close()
        self.assertEqual(len(refused) + len(registered), 24)

    def test_a_star_over_a_using_or_natural_join_is_the_columns_it_lists(self) -> None:
        """``SELECT *`` over a ``USING`` or ``NATURAL`` join lists the merged column once, at the first table that has it,
        and the later tables omit it (sixth review's NEW-2: the expansion listed it twice, so its columns did not line up
        with the engine's, and a FULL JOIN of two affinities escaped the refusal of the merged column while a plain inner
        join was refused). A view with ``*`` registers exactly when the view that lists those columns does, and equals the
        live view when it does."""
        pairs = (("INTEGER", "TEXT"), ("REAL", "INTEGER"), ("INTEGER", "INTEGER"), ("", "TEXT"))
        joins = ("JOIN", "LEFT JOIN") + (("RIGHT JOIN", "FULL JOIN") if sqlite3.sqlite_version_info >= (3, 39, 0) else ())
        values = (5, 5.0, "5", "x", None)
        compared = {"registered": 0, "refused": 0}

        def decide(select: str, schema: str) -> Optional[Fixture]:
            try:
                return Fixture(select, schema=schema, rows=[], refusal_ok=True)
            except UnsupportedMaterializedViewError:
                return None

        def check(star: str, listed: str, schema: str, tables: Sequence[str]) -> None:
            with self.subTest(select=star):
                fixture, explicit = decide(star, schema), decide(listed, schema)
                try:
                    self.assertEqual(fixture is None, explicit is None, f"{star} is not decided as {listed} is")
                    if fixture is None:
                        compared["refused"] += 1
                        return
                    compared["registered"] += 1
                    for n, value in enumerate(values, 1):
                        for table in tables:
                            fixture.conn.execute(f"INSERT INTO {table} ({table}id, p, {table}x) VALUES (?, ?, ?)", (n, value, n))
                            self.assertEqual(fixture.differences(), [], f"{star}: after inserting {value!r} in {table}")
                    fixture.conn.execute("UPDATE b SET p = 7 WHERE bid = 1")
                    fixture.conn.execute(f"DELETE FROM {tables[0]} WHERE {tables[0]}id = 2")
                    self.assertEqual(fixture.differences(), [], f"{star}: after update and delete")
                finally:
                    for opened in (fixture, explicit):
                        if opened is not None:
                            opened.close()

        for first, second in pairs:
            schema = (
                f"CREATE TABLE a (aid INTEGER PRIMARY KEY, p {first}, ax); CREATE TABLE b (bid INTEGER PRIMARY KEY, p {second}, bx);"
            )
            for join in joins:
                for how in ("USING (p)", ""):
                    source = f"a {'NATURAL ' if not how else ''}{join} b {how}".replace("  ", " ")
                    # (a qualified star next to another source is refused whatever the join: not part of this)
                    check(f"SELECT * FROM {source}", f"SELECT aid, p, ax, bid, bx FROM {source}", schema, ("a", "b"))
        schema = "".join(f"CREATE TABLE {t} ({t}id INTEGER PRIMARY KEY, p {kind}, {t}x);" for t, kind in zip("abc", ("INTEGER", "TEXT", "REAL")))
        for join in joins:
            for rest in (f"{join} b USING (p) {join} c USING (p)", f"{join} b USING (p) NATURAL {join} c", f"NATURAL {join} b NATURAL {join} c"):
                check(f"SELECT * FROM a {rest}", f"SELECT aid, p, ax, bid, bx, cid, cx FROM a {rest}", schema, ("a", "b", "c"))
        # a CTE or a derived table over the star (the outer ``*`` over it is refused for another reason, TODO.md)
        schema = "CREATE TABLE a (aid INTEGER PRIMARY KEY, p TEXT, ax); CREATE TABLE b (bid INTEGER PRIMARY KEY, p INTEGER, bx);"
        for join in joins:
            for wrapper in (
                "WITH q AS (SELECT {c} FROM a {j} b USING (p)) SELECT aid, p, ax, bid, bx FROM q",
                "SELECT aid, p, ax, bid, bx FROM (SELECT {c} FROM a {j} b USING (p)) AS q",
            ):
                check(wrapper.format(j=join, c="*"), wrapper.format(j=join, c="aid, p, ax, bid, bx"), schema, ("a", "b"))
        self.assertGreater(compared["registered"], 25, "the shapes must register, not only be refused")
        self.assertGreater(compared["refused"], 5, "the shapes must include the merged columns of two affinities")

    def test_a_natural_join_merges_a_column_with_every_source_before_it_not_only_the_one_before(self) -> None:
        """``a NATURAL JOIN b NATURAL JOIN c`` joins ``c`` on every name that ``a NATURAL JOIN b`` has, ``a``'s too: a column
        that only ``a`` and ``c`` share is merged and listed once by ``*`` (seventh review: expanding it against the source
        before ``c`` alone listed it twice, and the star was refused where its list registers)."""
        joins = ("NATURAL JOIN", "NATURAL LEFT JOIN") + (("NATURAL RIGHT JOIN", "NATURAL FULL JOIN") if sqlite3.sqlite_version_info >= (3, 39, 0) else ())
        decided = {"registered": 0, "refused": 0}
        for first, second in (("INTEGER", "INTEGER"), ("INTEGER", "TEXT"), ("TEXT", "INTEGER"), ("", "REAL")):
            schema = (
                f"CREATE TABLE a (aid INTEGER PRIMARY KEY, k INTEGER, p {first}); CREATE TABLE b (k INTEGER, q TEXT, bid INTEGER PRIMARY KEY);"
                f"CREATE TABLE c (p {second}, r TEXT, cid INTEGER PRIMARY KEY);"
            )
            for join in joins:
                star = f"SELECT * FROM a {join} b {join} c"
                listed = f"SELECT aid, k, p, q, bid, r, cid FROM a {join} b {join} c"
                with self.subTest(select=star):
                    fixtures: List[Optional[Fixture]] = []
                    for select in (star, listed):
                        try:
                            fixtures.append(Fixture(select, schema=schema, rows=[], refusal_ok=True))
                        except UnsupportedMaterializedViewError:
                            fixtures.append(None)
                    try:
                        self.assertEqual(fixtures[0] is None, fixtures[1] is None, f"{star} is not decided as {listed} is")
                        if fixtures[0] is None:
                            decided["refused"] += 1
                            continue
                        decided["registered"] += 1
                        conn = fixtures[0].conn
                        for statement in (
                            "INSERT INTO a VALUES (1, 1, 5)", "INSERT INTO b VALUES (1, 'q', 1)", "INSERT INTO c VALUES ('5', 'r', 1)",
                            "INSERT INTO c VALUES (7, 'r', 2)", "INSERT INTO a VALUES (2, 1, '7')", "INSERT INTO a VALUES (3, 2, NULL)",
                            "UPDATE a SET p = 5.0 WHERE aid = 2", "DELETE FROM b WHERE bid = 1", "INSERT INTO b VALUES (2, 'x', 2)",
                        ):
                            conn.execute(statement)
                            self.assertEqual(fixtures[0].differences(), [], f"{star}: after {statement}")
                    finally:
                        for opened in fixtures:
                            if opened is not None:
                                opened.close()
        self.assertGreater(decided["registered"], 8, "the star must register where its list does")

    def test_a_recursive_cte_has_the_leaves_of_its_arms_with_its_own_reference_as_the_ones_found_so_far(self) -> None:
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, parent INTEGER, g TEXT, i INTEGER);"
        rows = [(1, {"parent": None, "g": "5", "i": 5}), (2, {"parent": 1, "g": "a", "i": 7}), (3, {"parent": 2, "g": "05", "i": 5})]
        writes = [
            ("INSERT INTO t (id, parent, g, i) VALUES (4, 3, '5', 1)", ()),
            ("UPDATE t SET i = 9 WHERE id = 2", ()),
            ("DELETE FROM t WHERE id = 1", ()),
        ]
        walk = "WITH RECURSIVE r(id, top, {c}, depth) AS (SELECT id, id, {c}, 0 FROM t WHERE parent IS NULL UNION ALL SELECT t.id, r.top, {d}, r.depth + 1 FROM t JOIN r ON t.parent = r.id) "
        exact = [  # every arm gives a column the same leaves: the stored column keeps the values as they are
            walk.format(c="i", d="t.i") + "SELECT top, COUNT(*) AS n, MAX(depth) AS d FROM r GROUP BY top",
            walk.format(c="i", d="t.i") + "SELECT id, top, i FROM r",
            walk.format(c="g", d="r.g") + "SELECT id, g FROM r",
            walk.format(c="g", d="t.g") + "SELECT top, g FROM r",
            "WITH RECURSIVE r(id, path, depth) AS (SELECT id, g, 1 FROM t WHERE parent IS NULL UNION ALL SELECT t.id, r.path || '/' || t.g, r.depth + 1 FROM t JOIN r ON t.parent = r.id) SELECT id, path, depth FROM r",
            # the recursive arm adds a leaf of another kind (an integer literal) that an INTEGER column keeps as it is
            "WITH RECURSIVE r(id, k, depth) AS (SELECT id, id, 0 FROM t WHERE parent IS NULL UNION ALL SELECT t.id, 0, r.depth + 1 FROM t JOIN r ON t.parent = r.id) SELECT k, COUNT(*) AS n FROM r GROUP BY k",
        ]
        for select in exact:
            with self.subTest(select=select):
                try:
                    self.run_cast_case(schema, rows, select, writes)
                except AssertionError as exc:
                    # before 3.44 a computed column (``depth + 1``) of a CTE cannot be told from a column of no type
                    if not BEFORE_3_44 or "refused" not in str(exc):
                        raise
        # a recursive arm that brings TEXT into an INTEGER column: registered only if the stored column keeps the live
        # view's values (a refusal is sound, a stored INTEGER that turned '5' into 5 is not)
        text_into_integer = "WITH RECURSIVE r(id, top, depth) AS (SELECT id, id, 0 FROM t WHERE parent IS NULL UNION ALL SELECT t.id, t.g, r.depth + 1 FROM t JOIN r ON t.parent = r.id) SELECT top, COUNT(*) AS n FROM r GROUP BY top"
        try:
            self.run_cast_case(schema, rows, text_into_integer, writes)
        except AssertionError as exc:
            self.assertIn("refused", str(exc))
        # a column that takes values from another column of the recursion (a TEXT one into an INTEGER one) has both
        # kinds of leaves: it is stored without an affinity, as any compound of such arms is, and still equals the view
        mixed = "WITH RECURSIVE r(a, b) AS (SELECT i, g FROM t WHERE parent IS NULL UNION ALL SELECT r.b, t.g FROM t JOIN r ON t.parent = r.a) SELECT a, b FROM r"
        try:
            self.run_cast_case(schema, rows, mixed, writes)
        except AssertionError as exc:
            self.assertIn("refused", str(exc))  # older SQLite gives the column the affinity of its anchor arm

    def run_cast_case(self, schema: str, rows: Sequence[Tuple[int, Dict[str, Any]]], select: str,
                      writes: Sequence[Tuple[str, Sequence[Any]]] = ()) -> None:
        fixture = Fixture(select, schema=schema, rows=rows)
        try:
            self.assertEqual(fixture.differences(), [], f"{select}: after population")
            for sql, params in writes:
                fixture.conn.execute(sql, params)
                self.assertEqual(fixture.differences(), [], f"{select}: after {sql}")
        finally:
            fixture.close()

    def test_casts_of_values_a_column_of_the_cast_affinity_would_convert(self) -> None:
        """The three values the earlier declaration (the affinity of the CAST, with an accept list of operands) got
        wrong: a float-spelled integer under NUMERIC (the live value is the REAL 1e+16, not the integer), -0.0 under
        REAL from text that starts with a number, and the average of -5e-324 and 0.0."""
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, i INTEGER, r REAL);"
        text = [(1, {"g": "1e16", "i": "-0.0x", "r": "-0.0x"}), (2, {"g": "5.0", "i": 5, "r": 2.5}), (3, {"g": "5", "i": None, "r": 0.0})]
        for select in (
            "SELECT id, CAST(g AS NUMERIC) AS c FROM t",
            "SELECT CAST(g AS NUMERIC) AS c, COUNT(*) AS n FROM t GROUP BY CAST(g AS NUMERIC)",
            "SELECT id, CAST(i AS REAL) AS c FROM t",
            "SELECT id, CAST(r AS REAL) AS c FROM t",
            "SELECT id, CAST(r AS DECIMAL(10, 2)) AS c FROM t",
        ):
            with self.subTest(select=select):
                self.run_cast_case(schema, text, select, [
                    ("INSERT INTO t VALUES (4, '1e16', '-0.0x', '-0.0x')", ()),
                    ("UPDATE t SET g = '5.0', i = '-0.0', r = 5.0 WHERE id = 1", ()),
                    ("DELETE FROM t WHERE id = 2", ()),
                ])
        averages = [(1, {"g": "a", "r": -5e-324}), (2, {"g": "a", "r": 0.0}), (3, {"g": "b", "r": 1.5})]
        schema_r = "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, r REAL);"
        self.run_cast_case(
            schema_r, averages, "SELECT g, CAST(AVG(r) AS REAL) AS a FROM t GROUP BY g ORDER BY g LIMIT 5",
            [("INSERT INTO t VALUES (4, 'b', -5e-324)", ()), ("DELETE FROM t WHERE id = 3", ())],
        )

    def test_an_offline_plan_has_the_columns_a_registration_has(self) -> None:
        from matview import generate_materialized_view

        view = "CREATE VIEW mv AS SELECT gt, COUNT(*) AS c FROM t GROUP BY gt"
        conn = sqlite3.connect(":memory:")
        conn.executescript(SCHEMA_LOOSE)
        conn.commit()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            live = generate_materialized_view(conn, view)
            offline = generate_materialized_view(SCHEMA_LOOSE, view, dialect=Dialect.SQLITE)
            self.assertEqual(offline.backing_table_ddl, live.backing_table_ddl)
            self.assertEqual(offline.reader_view_ddl, live.reader_view_ddl)
            self.assertIn("+c AS", offline.reader_view_ddl)
            # and refuses what a registration refuses
            with self.assertRaises(UnsupportedMaterializedViewError):
                generate_materialized_view(SCHEMA_LOOSE, "CREATE VIEW mv AS SELECT gi AS a FROM t UNION ALL SELECT gr FROM t", dialect=Dialect.SQLITE)
            # a schema text SQLite cannot load: the plan has the model's types, announced
            with self.assertWarnsRegex(Warning, "SQLite could not read the schema text"):
                generate_materialized_view("CREATE TABLE t (id INTEGER PRIMARY KEY, gt TEXT, n INT GENERATED BY DEFAULT AS IDENTITY);", view, dialect=Dialect.SQLITE)
        conn.close()

    def test_a_custom_collation_is_declared_on_the_stored_column(self) -> None:
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, c TEXT COLLATE REVERSE, v INTEGER); CREATE TABLE u (id INTEGER PRIMARY KEY);"
        rows = [(i, {"c": c, "v": i}) for i, c in enumerate(["a", "b", "c", "B"], 1)]
        for select in ("SELECT id, c FROM t", "SELECT c, COUNT(*) AS n FROM t GROUP BY c"):
            with self.subTest(select=select):
                fixture = Fixture(select, schema=schema, rows=rows)
                try:
                    self.assertIn('COLLATE "REVERSE"', self.stored_sql(fixture, "__matview_store_mv"))
                    # a < b < c under BINARY; the reverse collation orders the stored column the other way.
                    self.assertEqual(
                        [r[0] for r in fixture.conn.execute("SELECT c FROM mv ORDER BY c")],
                        [r[0] for r in fixture.conn.execute("SELECT c FROM lv ORDER BY c")],
                    )
                    self.assertEqual(fixture.differences(), [])
                finally:
                    fixture.close()

    def test_stored_columns_check_fires_when_the_declaration_is_broken(self) -> None:
        """The proof that registration succeeded only if the installed reader has the view's affinities: it must
        refuse (and install nothing) when the declaration step does not do its work."""
        with mock.patch.object(SQLiteDialectMixin, "_sqlite_declare_result_columns", lambda self, col_defs: col_defs):
            with self.assertRaises(UnsupportedMaterializedViewError) as caught:
                Fixture("SELECT gt AS k, COUNT(*) AS c FROM t GROUP BY gt", refusal_ok=True).close()
        self.assertIn("another affinity or collation", str(caught.exception))

    def test_stored_columns_check_fires_when_a_collation_is_not_declared(self) -> None:
        """The same proof for the collation: a store column that is not declared with the view's collation decides
        ORDER BY, GROUP BY and = differently, so registration must refuse."""
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, c TEXT COLLATE NOCASE);"
        conn = sqlite3.connect(":memory:")
        conn.executescript(schema)
        manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT)
        without_collation = lambda self, col_defs: [d.partition(" COLLATE")[0] for d in col_defs]  # noqa: E731
        with mock.patch.object(SQLiteDialectMixin, "_sqlite_declare_result_columns", without_collation):
            with self.assertRaises(UnsupportedMaterializedViewError) as caught:
                manager.register_view(view_sql="CREATE VIEW mv AS SELECT id, c FROM t")
        self.assertIn("another affinity or collation", str(caught.exception))
        self.assertIn("NOCASE", str(caught.exception))
        conn.close()

    def test_oracle_detects_an_affinity_difference(self) -> None:
        # The oracle is not tautological: two relations with the same values and another affinity differ.
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            "CREATE TABLE a (g TEXT); CREATE TABLE b (g BLOB); INSERT INTO a VALUES ('5'); INSERT INTO b VALUES ('5');"
            "CREATE TABLE c (g TEXT COLLATE NOCASE); INSERT INTO c VALUES ('a');"
            "CREATE TABLE d (g TEXT); INSERT INTO d VALUES ('a');"
        )
        cur = conn.cursor()
        self.assertTrue(any("g =" in d for d in read_differences(cur, "a", "b")))
        self.assertEqual(read_differences(cur, "a", "a"), [])
        self.assertTrue(any("g =" in d for d in read_differences(cur, "c", "d")))  # same affinity, other collation
        self.assertEqual(column_affinities(cur, "a"), ["TEXT"])
        self.assertEqual(column_affinities(cur, "b"), ["BLOB"])


class _OldTypesConnection:
    """A connection that answers ``PRAGMA table_xinfo`` of the view as SQLite before 3.44 does: no declared type for
    anything that is not a column of a table (here: whatever ``types`` says) and the type of the last arm for a compound."""

    def __init__(self, conn: sqlite3.Connection, types: Dict[str, str]) -> None:
        self.conn = conn
        self.types = types

    def cursor(self) -> Any:
        outer = self

        class Cursor:
            def __init__(self) -> None:
                self.cur = outer.conn.cursor()
                self.query = ""

            def execute(self, query: str, params: Sequence[Any] = ()) -> Any:
                self.query = query
                self.cur.execute(query, params)
                return self

            def fetchall(self) -> List[Tuple[Any, ...]]:
                rows = self.cur.fetchall()
                if "table_xinfo" in self.query and "_columns" not in self.query:
                    rows = [(*r[:2], outer.types.get(r[1], r[2]), *r[3:]) for r in rows]
                return rows

            def close(self) -> None:
                self.cur.close()

        return Cursor()

    def execute(self, query: str, params: Sequence[Any] = ()) -> Any:
        return self.conn.execute(query, params)


class BinderTests(unittest.TestCase):
    def test_the_declared_types_are_the_affinities_whatever_table_xinfo_reports(self) -> None:
        from matview.binding._sqlite import _declared_types

        conn = sqlite3.connect(":memory:")
        conn.executescript(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, gi INTEGER, gr REAL, gt TEXT);"
            "CREATE TEMP VIEW v AS SELECT CAST(gi AS TEXT) AS c, CAST(gt AS REAL) AS r, gt + 1 AS e, gi AS a FROM t;"
            "CREATE TEMP VIEW w AS SELECT gi AS a FROM t UNION ALL SELECT gr FROM t;"
        )
        # what 3.40 reports: no type for the CASTs and the expression, and for a compound select the last arm's
        old = _OldTypesConnection(conn, {"c": "", "r": "", "e": "", "a": "REAL"})
        self.assertEqual(
            {name: sqlite_result_affinity(declared) for name, declared in _declared_types(old, "v")},
            {"c": "TEXT", "r": "REAL", "e": "NONE", "a": "INTEGER"},
        )
        self.assertEqual(
            {name: sqlite_result_affinity(declared) for name, declared in _declared_types(old, "w")}, {"a": "INTEGER"}
        )

    def test_a_blob_column_keeps_the_type_the_engine_reports(self) -> None:
        from matview.binding._sqlite import _declared_types

        conn = sqlite3.connect(":memory:")
        conn.executescript(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, gb BLOB, gt VARCHAR(20));"
            "CREATE TEMP VIEW v AS SELECT gb AS b, gt AS s, gt || 'x' AS e FROM t;"
        )
        # CREATE TABLE ... AS gives a BLOB column no type: the engine's own (BLOB) stands for it, and the engine's own
        # spelling of a column whose affinity is the derived one (VARCHAR(20) is TEXT)
        types = dict(_declared_types(conn, "v"))
        self.assertEqual(types["b"], "BLOB")
        self.assertEqual(types["s"], "VARCHAR(20)")
        self.assertEqual(sqlite_result_affinity(types["e"]), "NONE")
        conn.close()

    def test_a_cast_to_text_is_compared_as_text_through_the_materialized_view(self) -> None:
        # Before the declared types came from the affinity SQLite derives, 3.34 and 3.40 reported no type for the CAST,
        # the column registered as having no affinity and WHERE c = 5 found nothing where the view finds '5'.
        conn = sqlite3.connect(":memory:")
        conn.executescript("CREATE TABLE t (id INTEGER PRIMARY KEY, i INTEGER); INSERT INTO t VALUES (1, 5), (2, 50);")
        conn.commit()
        select = "SELECT id, CAST(i AS TEXT) AS c FROM t"
        register(MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT), select)
        conn.execute(f"CREATE TEMP VIEW lv AS {select}")
        for sql in ("SELECT id FROM {} WHERE c = 5", "SELECT id FROM {} WHERE c = '5'", "SELECT id FROM {} WHERE c > 10 ORDER BY id"):
            self.assertEqual(conn.execute(sql.format("mv")).fetchall(), conn.execute(sql.format("lv")).fetchall(), sql)
        self.assertEqual(conn.execute("SELECT id FROM mv WHERE c = 5").fetchall(), [(1,)])


class ResultStorageTests(unittest.TestCase):
    """``result_storage`` for the reports of SQLite before 3.44 (``reports_blob=False``) and from it, on a schema that
    is a dictionary: what is decided from the source of a column when the engine's report cannot tell."""

    COLUMNS = {"t": {"id": "INTEGER", "gi": "INTEGER", "gr": "REAL", "gt": "TEXT", "gx": "BLOB", "gn": "NUMERIC"}}

    def storage(self, select: str, klass: str, reports_blob: bool) -> Any:
        stored, problems = result_storage(select, [klass], lambda table: self.COLUMNS.get(table.lower()), reports_blob)
        return problems if problems else stored[0]

    def test_one_column_of_another_affinity_than_the_view_column_is_not_stored_as_the_view_column(self) -> None:
        # a USING column behind a RIGHT or FULL JOIN is typed as one table's column and holds the other's values too
        self.assertEqual(self.storage("SELECT gi FROM t", "INTEGER", True), Stored.DECLARED)
        self.assertEqual(self.storage("SELECT gt FROM t", "TEXT", True), Stored.DECLARED)
        for klass, select in (("TEXT", "SELECT gi FROM t"), ("INTEGER", "SELECT gt FROM t")):
            problems = self.storage(select, klass, True)
            self.assertIsInstance(problems, list, select)
            self.assertIn("would change", problems[0])

    def test_a_merged_using_column_of_other_affinities_is_not_stored_under_the_affinity_of_the_first(self) -> None:
        """Engine independent (SQLite 3.54 types the merged column of a FULL JOIN as the first table's column, 3.46 as none):
        no affinity converts what the COALESCE returns, and a REAL column would hold the INTEGER 5 of the other table as 5.0."""
        columns = {name: {"p": kind} for name, kind in {"a": "REAL", "b": "INTEGER", "c": "NUMERIC", "d": "REAL", "e": "TEXT", "f": "BLOB", "g": "BLOB"}.items()}

        def storage(select: str, klass: str) -> Any:
            stored, problems = result_storage(select, [klass], lambda table: columns.get(table.lower()), True)
            return problems if problems else stored[0]

        for join in ("FULL JOIN", "RIGHT JOIN"):
            for first, second, klass in (("a", "b", "REAL"), ("a", "c", "REAL"), ("b", "a", "INTEGER"), ("c", "a", "NUMERIC"), ("e", "b", "TEXT"), ("b", "e", "INTEGER"),
                                         ("a", "f", "REAL"), ("b", "f", "INTEGER"), ("c", "f", "NUMERIC"), ("e", "f", "TEXT")):
                problems = storage(f"SELECT p FROM {first} {join} {second} USING (p)", klass)
                self.assertIsInstance(problems, list, (first, second, join))
                self.assertIn("merges columns of different affinities", problems[0])
            for first, second, klass in (("a", "d", "REAL"), ("b", "c", "INTEGER"), ("c", "b", "NUMERIC"), ("e", "e", "TEXT")):
                self.assertEqual(storage(f"SELECT p FROM {first} {join} {second} USING (p)", klass), Stored.DECLARED, (first, second, join))
            # two columns of no affinity merge into one that converts nothing
            self.assertEqual(storage(f"SELECT p FROM f {join} g USING (p)", "BLOB"), Stored.RAW, join)
        # the compound of the same two columns keeps the pairs found for it (a REAL column keeps an INTEGER arm)
        self.assertEqual(storage("SELECT p FROM a UNION ALL SELECT p FROM b", "REAL"), Stored.DECLARED)

    def test_a_column_that_using_merges_is_not_an_arm_of_a_compound(self) -> None:
        """The arms of a compound whose filters are pushed into them compare by their own affinities; a column that USING
        merges (the leaves of both tables) is one expression of no affinity of either, not two arms: a compound of it
        with one more arm has columns that agree, which a compound of the two columns itself does not."""
        columns = {"a": {"p": "INTEGER"}, "b": {"p": "TEXT"}}

        def disagree(select: str) -> List[int]:
            return disagreeing_columns(select, ["INTEGER"], lambda table: columns.get(table.lower()))

        self.assertEqual(disagree("SELECT p FROM a UNION ALL SELECT p FROM b"), [0])
        for join in ("FULL JOIN", "RIGHT JOIN"):
            self.assertEqual(disagree(f"SELECT p FROM a {join} b USING (p) UNION ALL SELECT p FROM a"), [], join)

    def test_an_arm_that_cannot_be_traced_disagrees_with_every_other_arm(self) -> None:
        """A source the module cannot trace has an affinity only the engine knows: a compound with it is announced as one
        whose arms may compare by different affinities, whatever the other arms are (an arm of a known affinity, or of
        none)."""
        columns = {"a": {"p": "INTEGER"}, "n": {"p": "BLOB"}}

        def disagree(select: str) -> List[int]:
            return disagreeing_columns(select, ["INTEGER"], lambda table: columns.get(table.lower()))

        for other in ("SELECT p FROM a", "SELECT p FROM n", "SELECT 1"):
            self.assertEqual(disagree(f"{other} UNION ALL SELECT p FROM unknown_table"), [0], other)
        self.assertEqual(disagree("SELECT p FROM a UNION ALL SELECT p FROM a"), [])

    def test_a_using_column_behind_an_outer_join_has_the_leaves_of_both_tables(self) -> None:
        columns = {"t": {"k": "INTEGER"}, "u": {"k": "TEXT"}}
        def kinds(select: str) -> List[Tuple[str, str]]:
            traced = output_leaves(select, lambda table: columns.get(table.lower()))
            assert traced is not None
            return sorted({(leaf.kind, leaf.affinity) for leaf in traced[0]})

        # the column of the first table (the one the inner and the left join read) ...
        self.assertEqual(kinds("SELECT k FROM t JOIN u USING (k)"), [("BASE", "INTEGER")])
        self.assertEqual(kinds("SELECT k FROM u LEFT JOIN t USING (k)"), [("BASE", "TEXT")])
        # ... and a COALESCE of both behind a RIGHT or FULL join
        for join in ("RIGHT JOIN", "FULL JOIN"):
            self.assertEqual(kinds(f"SELECT k FROM t {join} u USING (k)"), [("BASE", "INTEGER"), ("BASE", "TEXT")])

    def test_the_leaves_of_a_recursive_cte_column_are_those_of_all_its_arms(self) -> None:
        """Engine independent (SQLite 3.46 gives such a column no affinity, 3.40 the one of its anchor arm): a column of
        a recursive CTE has the leaves of the anchor arm and of the recursive ones, where its own reference stands for
        the leaves found so far, so a leaf passes through any number of columns before it reaches the one it ends in."""
        def leaves(select: str) -> List[List[Tuple[str, str]]]:
            traced = output_leaves(select, lambda table: self.COLUMNS.get(table.lower()))
            assert traced is not None
            return [sorted({(leaf.kind, leaf.affinity) for leaf in column}) for column in traced]

        walk = "WITH RECURSIVE r(a, b, n) AS (SELECT id, gt, 0 FROM t UNION ALL SELECT r.b, r.a, n + 1 FROM r WHERE n < 3) "
        # a and b swap their values at each step: both end up with the leaves of both anchors, n with its two
        self.assertEqual(leaves(walk + "SELECT a, b, n FROM r"), [
            [("BASE", "INTEGER"), ("BASE", "TEXT")], [("BASE", "INTEGER"), ("BASE", "TEXT")], [("EXPR", ""), ("INT", "")],
        ])
        # a concatenation is text, as a string literal is: kept as it is by a TEXT column
        concat = "WITH RECURSIVE r(a, n) AS (SELECT gt, 0 FROM t UNION ALL SELECT a || '/' || gt, n + 1 FROM t JOIN r ON r.n < 2) "
        self.assertEqual(leaves(concat + "SELECT a FROM r"), [[("BASE", "TEXT"), ("STRING", "")]])
        # a recursive arm that brings a column of a table in adds that leaf to the column it lands in
        plain = "WITH RECURSIVE r(a, n) AS (SELECT id, 0 FROM t UNION ALL SELECT gt, n + 1 FROM t JOIN r ON r.a = t.id) "
        self.assertEqual(leaves(plain + "SELECT a FROM r"), [[("BASE", "INTEGER"), ("BASE", "TEXT")]])
        # a column that only passes through (``top``) keeps the leaf of the anchor and nothing else
        pass_through = "WITH RECURSIVE r(top, n) AS (SELECT id, 0 FROM t UNION ALL SELECT r.top, n + 1 FROM r WHERE n < 3) "
        self.assertEqual(leaves(pass_through + "SELECT top FROM r"), [[("BASE", "INTEGER")]])

    def test_a_column_without_a_declared_type_is_told_from_an_expression_by_its_source(self) -> None:
        # reported alike (no type) before 3.44: a column of a table is not converted when compared with a TEXT column
        self.assertEqual(self.storage("SELECT gx FROM t", "NONE", False), Stored.RAW)
        self.assertEqual(self.storage("SELECT gx FROM t UNION ALL SELECT gx FROM t", "NONE", False), Stored.RAW)
        self.assertEqual(self.storage("SELECT gx + 1 FROM t", "NONE", False), Stored.STRIPPED)
        self.assertEqual(self.storage("SELECT -gx FROM t", "NONE", False), Stored.STRIPPED)
        # before 3.44 the column of a compound has the affinity of its first arm (measured on 3.37.2 and 3.40.1:
        # `x UNION ALL NULL` is a BLOB column that is not converted against a TEXT column, `NULL UNION ALL x` is not)
        self.assertEqual(self.storage("SELECT gx FROM t UNION ALL SELECT gx + 1 FROM t", "NONE", False), Stored.RAW)
        self.assertEqual(self.storage("SELECT gx FROM t UNION ALL SELECT NULL", "NONE", False), Stored.RAW)
        self.assertEqual(self.storage("SELECT gx + 1 FROM t UNION ALL SELECT gx FROM t", "NONE", False), Stored.STRIPPED)
        self.assertEqual(self.storage("SELECT NULL UNION ALL SELECT gx FROM t", "NONE", False), Stored.STRIPPED)
        self.assertEqual(self.storage("SELECT 5.0 AS c FROM t", "NONE", False), Stored.STRIPPED)
        # a first arm that is itself a compound or a derived table with several arms is not traced
        problems = self.storage("SELECT c FROM (SELECT gx AS c FROM t UNION ALL SELECT NULL)", "NONE", False)
        self.assertIsInstance(problems, list)
        self.assertIn("first arm", problems[0])
        self.assertEqual(self.storage("SELECT gx + 1 FROM t", "NONE", True), Stored.STRIPPED)

    def test_before_3_44_a_blob_column_and_a_column_without_a_type_are_one_class_to_compare(self) -> None:
        for klass in ("INTEGER", "TEXT", "REAL", "NUMERIC", "NONE"):
            self.assertEqual(comparable_class(klass, False), klass)
            self.assertEqual(comparable_class(klass, True), klass)
        self.assertEqual(comparable_class("BLOB", False), "NONE")
        self.assertEqual(comparable_class("BLOB", True), "BLOB")

    def test_a_source_that_is_not_known_is_not_guessed_at_before_3_44(self) -> None:
        problems = self.storage("SELECT x FROM unknown_table", "NONE", False)
        self.assertIsInstance(problems, list)
        self.assertIn("cannot tell a column without a declared type from an expression", problems[0])
        self.assertEqual(self.storage("SELECT x FROM unknown_table", "NONE", True), Stored.STRIPPED)

    def test_only_arms_of_the_same_affinity_are_kept_before_3_44(self) -> None:
        for select in ("SELECT gr FROM t UNION ALL SELECT gi FROM t", "SELECT gi FROM t UNION ALL SELECT gr FROM t"):
            klass = "REAL" if select.startswith("SELECT gr") else "INTEGER"
            self.assertEqual(self.storage(select, klass, True) == Stored.DECLARED, klass == "REAL")
            self.assertIsInstance(self.storage(select, klass, False), list, select)
        self.assertEqual(self.storage("SELECT gr FROM t UNION ALL SELECT gr FROM t", "REAL", False), Stored.DECLARED)
        self.assertIsInstance(self.storage("SELECT CAST(gi AS REAL) FROM t UNION ALL SELECT CAST(gt AS NUMERIC) FROM t", "REAL", False), list)
        self.assertEqual(self.storage("SELECT CAST(gi AS REAL) FROM t UNION ALL SELECT CAST(gt AS NUMERIC) FROM t", "REAL", True), Stored.CAST)

    def test_a_real_arm_under_a_numeric_column_and_a_string_arm_under_an_integer_one_are_refused(self) -> None:
        """A NUMERIC column stores the REAL 5.0 as the integer 5 and an INTEGER column keeps the text 'a' as text, which
        the live column does not (a REAL arm under REAL, an INTEGER arm under NUMERIC and a string arm under TEXT are
        what such a column keeps). For every version the engine reports, before 3.44 and from it."""
        for reports_blob in (False, True):
            with self.subTest(reports_blob=reports_blob):
                self.assertIsInstance(self.storage("SELECT gn FROM t UNION ALL SELECT gr FROM t", "NUMERIC", reports_blob), list)
                self.assertIsInstance(self.storage("SELECT gi FROM t UNION ALL SELECT 'a'", "INTEGER", reports_blob), list)
                self.assertEqual(self.storage("SELECT gt FROM t UNION ALL SELECT 'a'", "TEXT", reports_blob), Stored.DECLARED)
        # (from 3.44 the pairs of arms that agree are known: before it only arms of the same affinity are kept)
        self.assertEqual(self.storage("SELECT gn FROM t UNION ALL SELECT gi FROM t", "NUMERIC", True), Stored.DECLARED)


# Columns named like a keyword. The stored column of a view is declared by reading the name of its definition line, so
# a name that sqlglot's SQLite tokenizer does not read as a plain name (``comment`` is a COMMENT token, ``format`` a
# FORMAT token, ``first`` a FIRST token) must be read the same: the materialized view is registered, with the
# affinity, the collation and the rows of the live view, exactly as for a column named ``name``.
KEYWORD_SHAPES = {
    "plain": "SELECT id, {w} FROM ta",
    "group": "SELECT {w}, COUNT(*) AS n FROM ta GROUP BY {w}",
    "union": "SELECT {w} FROM ta UNION ALL SELECT {w} FROM ta",
    "alias": "SELECT id, src AS {w} FROM ta",
    "qualified": "SELECT ta.{w}, COUNT(*) AS n FROM ta GROUP BY ta.{w}",
}
KEYWORD_AFFINITIES = ("INTEGER", "REAL", "TEXT", "TEXT COLLATE NOCASE", "BLOB", "")
KEYWORD_DML = (
    "INSERT INTO ta VALUES (3, 'a', 5, 3)",
    "INSERT INTO ta VALUES (4, 5.0, '5', 4)",
    "UPDATE ta SET {w} = 'b', src = '5' WHERE id = 2",
    "DELETE FROM ta WHERE id = 1",
    "INSERT INTO ta VALUES (5, NULL, NULL, 5)",
    "UPDATE ta SET v = v + 1",
)
# Words that matview does not support as a column name whatever their token type (TODO.md, "B12b round 8b"): sqlglot
# reads ``current_user`` as a function, so the store names the column ``col_1`` and the maintenance triggers cannot
# read it. Nothing to do with how a definition line is read; ``test_an_excluded_word_is_still_unsupported`` fails
# when one is fixed, to take it off this list.
UNSUPPORTED_KEYWORD_COLUMNS = frozenset({"current_user"})
# The refusal that the bug raised for a column the store declared under its tokenizer-dependent name.
STORED_ELSEWHERE_REFUSAL = "under another affinity or collation"
KeywordJob = Tuple[str, str, str, Tuple[str, ...]]  # word, spelling in a view, affinity of its column, shapes


def keyword_words() -> List[Tuple[str, str]]:
    """``(word, spelling)`` of every word that sqlglot's SQLite tokenizer reads as something other than a name and
    that this SQLite takes as a column name (a view over it names its output column the word and reads its value):
    written as it is when SQLite accepts it so in every shape of ``KEYWORD_SHAPES``, else quoted. Nothing is
    written: the tokenizer's keywords and the engine's acceptance are measured."""
    keywords = sqlglot.Dialect.get_or_raise("sqlite").tokenizer_class.KEYWORDS
    words = sorted({w.lower() for w, kind in keywords.items() if w.isidentifier() and kind not in (TokenType.IDENTIFIER, TokenType.VAR)})
    found = []
    for word in words:
        for spelling in (word, _q(word)):
            conn = sqlite3.connect(":memory:")
            try:
                conn.execute(f"CREATE TABLE ta (id INTEGER PRIMARY KEY, {spelling} TEXT, src TEXT, v INTEGER)")
                conn.execute("INSERT INTO ta VALUES (1, 'x', 'y', 1)")
                reads = []
                for shape, select in KEYWORD_SHAPES.items():
                    conn.execute(f"CREATE TEMP VIEW probe_{shape} AS {select.format(w=spelling)}")
                    cursor = conn.execute(f"SELECT * FROM probe_{shape}")
                    reads.append((cursor.description, cursor.fetchall()))
            except sqlite3.Error:
                continue
            finally:
                conn.close()
            # the column is read as the column: its value, and the view names its output column as the word
            if [d[0] for d in reads[0][0]] == ["id", word] and reads[0][1] == [(1, "x")] and reads[2][1] == [("x",), ("x",)]:
                found.append((word, spelling))
                break
    return found


def keyword_jobs(words: Sequence[Tuple[str, str]]) -> List[KeywordJob]:
    """Every word in every shape; the affinity of the column rotates with the word and the shape, so that each of
    the shape x affinity pairs is met by many words."""
    jobs = []
    for i, (word, spelling) in enumerate(words):
        by_affinity: Dict[str, List[str]] = {}
        for j, shape in enumerate(KEYWORD_SHAPES):
            by_affinity.setdefault(KEYWORD_AFFINITIES[(i + j) % len(KEYWORD_AFFINITIES)], []).append(shape)
        jobs.extend((word, spelling, affinity, tuple(shapes)) for affinity, shapes in by_affinity.items())
    return jobs


def keyword_problems(job: KeywordJob) -> Tuple[int, List[str], List[str]]:
    """``(views registered, problems, words whose own write failed)`` of the views of ``job``'s shapes over ``ta (id,
    <word> <affinity>, src <affinity>, v)``: a refusal for the stored affinity or collation, and every difference
    from the live view (the rows with their storage classes, their affinities and equality predicates on each
    column) after population and after each statement of ``KEYWORD_DML``. A view that fails to register for another
    reason is not counted; a write that fails on the base table (a trigger that cannot read the column) ends the job."""
    word, spelling, affinity, shapes = job
    conn = sqlite3.connect(":memory:")
    problems: List[str] = []
    unwritable: List[str] = []
    registered = 0
    try:
        conn.execute(f"CREATE TABLE ta (id INTEGER PRIMARY KEY, {spelling} {affinity}, src {affinity}, v INTEGER)")
        conn.executemany("INSERT INTO ta VALUES (?, ?, ?, ?)", [(1, "5", 5, 1), (2, 5, "b", 2)])
        conn.commit()
        manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=ACCEPT)
        views = []
        for shape in shapes:
            select = KEYWORD_SHAPES[shape].format(w=spelling)
            label = f"{select} [{affinity or 'no type'}]"
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    manager.register_view(view_sql=f"CREATE VIEW mv_{shape} AS {select}")
            except Exception as exc:  # noqa: BLE001 - every kind of failure is classified below
                if STORED_ELSEWHERE_REFUSAL in str(exc):
                    problems.append(f"{label}: refused: {exc}")
                continue
            conn.execute(f"CREATE TEMP VIEW lv_{shape} AS {select}")
            views.append((shape, label))
            registered += 1
        cur = conn.cursor()
        for stage in ("population", *KEYWORD_DML):
            if stage != "population":
                try:
                    conn.execute(stage.format(w=_q(word)))  # an assignment names its column quoted
                    conn.commit()
                except sqlite3.OperationalError:
                    conn.rollback()
                    unwritable.append(word)
                    break
            for shape, label in views:
                problems.extend(f"{label}: after {stage}: {found}" for found in _live_differences(cur, f"mv_{shape}", f"lv_{shape}"))
    finally:
        conn.close()
    return registered, problems, unwritable


def _live_differences(cur: sqlite3.Cursor, mv: str, live: str) -> List[str]:
    """What a read of ``mv`` shows that the same read of ``live`` does not (every column, ``= <constant>`` of each
    storage class, and the affinity SQLite derives for each)."""
    found = []
    names = [d[0] for d in cur.execute(f"SELECT * FROM {_q(live)}").description]
    if [d[0] for d in cur.execute(f"SELECT * FROM {_q(mv)}").description] != names:
        return [f"columns {names} expected"]
    reads: List[Tuple[str, Sequence[Any]]] = [("SELECT * FROM {R}", ())]
    reads += [(f"SELECT * FROM {{R}} WHERE {_q(name)} = ?", (constant,)) for name in names for constant in (5, "5", "a", 5.0)]
    for sql, params in reads:
        if _rows(cur, sql.format(R=_q(mv)), params) != _rows(cur, sql.format(R=_q(live)), params):
            found.append(f"{sql} {params}")
    if not BEFORE_3_44 and column_affinities(cur, mv) != column_affinities(cur, live):
        found.append(f"affinities {column_affinities(cur, mv)} instead of {column_affinities(cur, live)}")
    return found


@unittest.skipIf(BEFORE_3_44, "before 3.44 SQLite reports no declared type for a BLOB column: the store cannot tell")
class KeywordColumnNamesTest(unittest.TestCase):
    def test_the_words_are_measured_not_written(self) -> None:
        words = keyword_words()
        names = {w for w, _ in words}
        # the words the reports named, and a word that stays quoted in SQLite (a reserved one)
        self.assertTrue({"comment", "format", "first", "next"} <= names, sorted(names)[:20])
        self.assertGreater(len(words), 100)

    def test_an_excluded_word_is_still_unsupported(self) -> None:
        for word, spelling in keyword_words():
            if word in UNSUPPORTED_KEYWORD_COLUMNS:
                _, problems, unwritable = keyword_problems((word, spelling, "INTEGER", ("plain",)))
                self.assertTrue(problems or unwritable, f"{word} works now: take it off UNSUPPORTED_KEYWORD_COLUMNS")

    def test_a_column_named_like_a_keyword_registers_and_equals_the_live_view(self) -> None:
        """Every word x every shape, the affinity rotating (INTEGER, REAL, TEXT, TEXT COLLATE NOCASE, BLOB, untyped):
        no registration is refused for the stored affinity and every registered view equals the live view after the
        population and each of ``KEYWORD_DML``."""
        jobs = keyword_jobs([w for w in keyword_words() if w[0] not in UNSUPPORTED_KEYWORD_COLUMNS])
        if "fork" in multiprocessing.get_all_start_methods():
            with multiprocessing.get_context("fork").Pool(min(4, os.cpu_count() or 1)) as pool:
                results = pool.map(keyword_problems, jobs, chunksize=16)
        else:
            results = [keyword_problems(job) for job in jobs]
        problems = [p for _, found, _ in results for p in found]
        self.assertEqual(problems[:5], [], f"{len(problems)} problems")
        self.assertEqual(sorted({w for _, _, words in results for w in words}), [], "a write to a base table failed")
        # not vacuous: most of the views register (the others are parsed by sqlglot as something else, not refused here)
        registered = sum(count for count, _, _ in results)
        total = sum(len(shapes) for _, _, _, shapes in jobs)
        self.assertGreater(registered, total * 0.7, f"{registered} of {total} registered")


#: Type names of a CAST as they are written. SQLite gives the result the affinity of the letters of the name (datatype3.html
#: section 3.1: INT, then CHAR / CLOB / TEXT, then BLOB, then REAL / FLOA / DOUB, else NUMERIC), whatever sqlglot reads the
#: name as: STRING (read as TEXT) is NUMERIC, "CHAR INT" is INTEGER, DATETIME and BOOLEAN are NUMERIC.
CAST_TYPE_NAMES = (
    "STRING", '"CHAR INT"', "INT", "TEXT", "VARCHAR(5)", "DOUBLE", "FLOAT", "BLOB", "NUMERIC", "DECIMAL(5, 2)", "DATETIME",
    "BOOLEAN", "text", "string", '"STRING"', '"int"', "varchar(5)", "CHARACTER VARYING(5)",
    "DOUBLE PRECISION", "JSON", "DATE", "BIT", "REAL", "INTEGER",
    "ınt", "ﬁnt",  # non-ASCII letters that str.upper() reads as the I of INT (SQLite reads ASCII letters only: NUMERIC)
)
CAST_COMPOUND_OPERATORS = ("UNION ALL", "UNION", "INTERSECT", "EXCEPT")
#: The other arm: a column of each affinity (INTEGER, TEXT, REAL, NUMERIC, none)
CAST_OTHER_ARMS = ("gi", "gt", "gr", "gn", "gb")


def cast_compound_jobs() -> List[Tuple[str, str, str]]:
    """Every type name x operator x other arm, except ``UNION`` against the BLOB column: its rows that are equal by value
    and differ in storage class (the integer 5 and the real 5.0) leave a plan-dependent representative (TODO)."""
    return [
        (name, operator, other)
        for name in CAST_TYPE_NAMES for operator in CAST_COMPOUND_OPERATORS for other in CAST_OTHER_ARMS
        if not (operator == "UNION" and other == "gb")
    ]


def cast_compound_problem(job: Tuple[str, str, str]) -> Tuple[bool, Optional[str]]:
    """``(registered, problem)``: whether ``SELECT <other> UNION.. SELECT CAST(gi AS <name>)`` registered, and what differs
    from the live view after the population and each transition (None when it is equal or the view was refused)."""
    name, operator, other = job
    select = f"SELECT {other} AS c0 FROM t {operator} SELECT CAST(gi AS {name}) FROM t"
    try:
        fixture = Fixture(select, refusal_ok=True)
    except REFUSALS:
        return False, None

    class Collect(unittest.TestCase):
        def runTest(self) -> None:  # pragma: no cover - the case is run by ``check_transitions``, which only needs ``fail``
            pass

    test = Collect()
    try:
        check_transitions(test, fixture, select, transitions(False))
    except AssertionError as exc:
        return True, str(exc)[:300]
    finally:
        fixture.close()
    return True, None


class CastTypeNameTests(unittest.TestCase):
    #: The affinity SQLite gives ``CAST(x AS name)`` (datatype3.html section 3.1, from the letters of the name and not
    #: from the type sqlglot reads) as ``Leaf.affinity``: INTEGER and TEXT only, any other is the empty string.
    CAST_AFFINITY: Dict[str, str] = {
        "STRING": "", '"STRING"': "", "string": "", '"CHAR INT"': "INTEGER", "INT": "INTEGER", '"int"': "INTEGER", "INTEGER": "INTEGER",
        "TEXT": "TEXT", "text": "TEXT", "VARCHAR(5)": "TEXT", "varchar(5)": "TEXT",
        "CHARACTER VARYING(5)": "TEXT", "DOUBLE": "", "FLOAT": "", "REAL": "", "DOUBLE PRECISION": "", "BLOB": "", "NUMERIC": "",
        "DECIMAL(5, 2)": "", "DATETIME": "", "BOOLEAN": "", "JSON": "", "DATE": "", "BIT": "", "ınt": "", "ﬁnt": "",
    }

    def test_the_affinity_of_a_cast_is_read_from_the_type_name_as_written(self) -> None:
        """Engine independent: ``STRING``, which sqlglot reads as TEXT, is NUMERIC (no INT, CHAR, CLOB or TEXT in the name);
        ``"CHAR INT"`` is INTEGER (the INT rule comes first); ``ınt`` (a dotless i) is NUMERIC, as SQLite capitalizes ASCII
        letters only."""
        self.assertEqual(set(self.CAST_AFFINITY), set(CAST_TYPE_NAMES))
        for name, expected in self.CAST_AFFINITY.items():
            with self.subTest(name=name):
                traced = output_leaves(f"SELECT CAST(gi AS {name}) AS c FROM t", lambda table: {"gi": "INTEGER"})
                assert traced is not None
                self.assertEqual([(leaf.kind, leaf.affinity) for leaf in traced[0]], [("CAST", expected)])

    def test_a_cast_in_a_compound_has_the_affinity_of_the_type_name_as_written(self) -> None:
        """A compound select whose arms differ (a column and a CAST to any type name) is refused or equals the live view
        after the population and each transition, for every spelling of the type: on SQLite before 3.44 the column takes
        the affinity of its first arm and a CAST to STRING (NUMERIC, not the TEXT sqlglot reads) next to a TEXT column
        was stored as the text the other arm holds."""
        jobs = cast_compound_jobs()
        if "fork" in multiprocessing.get_all_start_methods():
            with multiprocessing.get_context("fork").Pool(min(4, os.cpu_count() or 1)) as pool:
                results = pool.map(cast_compound_problem, jobs, chunksize=8)
        else:
            results = [cast_compound_problem(job) for job in jobs]
        problems = [f"{job}: {problem}" for job, (_, problem) in zip(jobs, results) if problem]
        self.assertEqual(problems[:5], [], f"{len(problems)} of {len(jobs)} differ")
        # not vacuous: the views of the same arm affinity register on every version
        registered = sum(1 for ok, _ in results if ok)
        self.assertGreater(registered, len(jobs) * 0.15, f"{registered} of {len(jobs)} registered")


if __name__ == "__main__":
    unittest.main()

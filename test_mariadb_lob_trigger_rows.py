"""MariaDB: join and group-scoped maintenance with TEXT/BLOB/JSON columns.

The join and group-scoped triggers present the changed row (``OLD``/``NEW``) as
a one-row derived table. MariaDB 10.11.19 and 11.8.9 crash (the server process
dies, every connection drops) when an UPDATE trigger reads a bare
``OLD.<TEXT/BLOB column>`` through a derived table; 12.3.3 does not. The
generated code must keep that reference out of the derived table without
changing a value, so every shape below must (1) keep the server alive and (2)
stay equal to its live view after every DML statement.

Differential oracle: the original ``SELECT`` on the same native state (the
harness of ``test_native_bulk_statements``, exact comparison of values, bytes
and types). The views come from a small grammar (join kind x driving side x
aggregate/projection x which LOB columns the view reads or ignores) and run
against every LOB column type with the LOB column first, in the middle and last
of its table: the derived table projects every column of the table, read or not.
"""

from __future__ import annotations

import random
import warnings
from typing import Dict, List, Tuple

import pytest

import test_native_bulk_statements as bulk
from test_native_bulk_statements import Env, ViewDef, _params

make_env = bulk.make_env  # the shared environment fixture

LOB_TYPES: Dict[str, str] = {
    "TINYTEXT": "text",
    "TEXT": "text",
    "MEDIUMTEXT": "text",
    "LONGTEXT": "text",
    "TINYBLOB": "blob",
    "BLOB": "blob",
    "MEDIUMBLOB": "blob",
    "LONGBLOB": "blob",
    "JSON": "json",
}

_VALUES: Dict[str, Tuple[str, ...]] = {
    "text": ("'x'", "''", "NULL", "'é€ x '", "'" + "ab" * 40 + "'"),
    "blob": ("X'00ff'", "X''", "NULL", "X'" + "ab" * 40 + "'", "X'2020'"),
    "json": ("'\"a\"'", "'[1, 2]'", "'null'", "'{\"k\": 1}'", "NULL"),
}

# Every LOB type on both tables at scattered positions, so one environment (the
# registration of a view dominates the runtime) covers every type: the derived
# table projects every column of the table whether the view reads it or not.
LOB_NAMES = list(LOB_TYPES)
T1_COLUMNS = ["l1_TINYTEXT TINYTEXT", "id INT PRIMARY KEY", "l1_TEXT TEXT", "g INT", "l1_MEDIUMTEXT MEDIUMTEXT", "v INT",
              "l1_LONGTEXT LONGTEXT", "l1_TINYBLOB TINYBLOB", "l1_BLOB BLOB", "l1_MEDIUMBLOB MEDIUMBLOB",
              "l1_LONGBLOB LONGBLOB", "l1_JSON JSON"]
T2_COLUMNS = ["id INT PRIMARY KEY", "l2_JSON JSON", "a INT", "l2_LONGBLOB LONGBLOB", "w INT", "l2_MEDIUMBLOB MEDIUMBLOB",
              "l2_BLOB BLOB", "l2_TINYBLOB TINYBLOB", "l2_LONGTEXT LONGTEXT", "l2_MEDIUMTEXT MEDIUMTEXT", "l2_TEXT TEXT",
              "l2_TINYTEXT TINYTEXT"]
SCHEMA = [
    f"CREATE TABLE t1 ({', '.join(T1_COLUMNS)}) ENGINE=InnoDB",
    f"CREATE TABLE t2 ({', '.join(T2_COLUMNS)}) ENGINE=InnoDB",
]

# The views: both join kinds with either table driving (4), each with a
# LOB-reading aggregate; an algebraic aggregate of each outer-join driver (the join
# maintenance builder, the others are group-scoped recomputes); plus a LOB-counting
# aggregate and a plain projection.
VIEW_GRAMMAR = [
    (j, d, "agg_len") for j in ("JOIN", "LEFT JOIN") for d in ("t1", "t2")
] + [("LEFT JOIN", "t1", "agg"), ("LEFT JOIN", "t2", "agg"), ("LEFT JOIN", "t1", "agg_lob"), ("JOIN", "t2", "proj")]


def _view(name: str, join: str, driver: str, shape: str, lob_d: str, lob_o: str) -> ViewDef:
    other = "t2" if driver == "t1" else "t1"
    frm = f"{driver} {join} {other} ON t1.g = t2.a"
    key = f"{driver}.g" if driver == "t1" else f"{driver}.a"
    agg = {
        "agg_len": f"COUNT(*) AS c, SUM(LENGTH({other}.{lob_o})) AS s, MAX(LENGTH({driver}.{lob_d})) AS m",
        "agg_lob": f"COUNT({driver}.{lob_d}) AS c, COUNT({other}.{lob_o}) AS c2",
        "agg": f"COUNT(*) AS c, SUM({other}.id) AS s",
    }
    if shape == "proj":
        return ViewDef(name, f"SELECT {driver}.id AS id, {other}.id AS id2 FROM {frm}", families=("mysql",))
    return ViewDef(name, f"SELECT {key} AS k, {agg[shape]} FROM {frm} GROUP BY {key}", families=("mysql",))


def _views() -> List[ViewDef]:
    """Each view reads a different LOB type of each table; the unread ones are projected anyway."""
    out = []
    for i, (join, driver, shape) in enumerate(VIEW_GRAMMAR):
        other = "t2" if driver == "t1" else "t1"
        out.append(_view(f"v{i}", join, driver, shape,
                         f"l{driver[1]}_{LOB_NAMES[(2 * i) % 9]}", f"l{other[1]}_{LOB_NAMES[(2 * i + 5) % 9]}"))
    return out


def _lob_columns(table: str) -> List[str]:
    return [c.split()[0] for c in (T1_COLUMNS if table == "t1" else T2_COLUMNS) if c.split()[1] in LOB_TYPES]


def _lob_value(rng: random.Random, column: str) -> str:
    return rng.choice(_VALUES[LOB_TYPES[column.split("_", 1)[1]]])


def _dml(seed: int) -> List[str]:
    rng = random.Random(seed)

    def insert(table: str, ident: int, key: str, counted: str) -> str:
        lobs = _lob_columns(table)
        cols = ["id", key, counted] + lobs
        vals = [str(ident), "NULL" if ident % 4 == 0 else str(1 + ident % 3), str(10 * ident)] + [_lob_value(rng, c) for c in lobs]
        return f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(vals)})"

    def set_lobs(table: str, where: str) -> str:
        return f"UPDATE {table} SET " + ", ".join(f"{c} = {_lob_value(rng, c)}" for c in _lob_columns(table)) + f" WHERE {where}"

    return [
        insert("t1", 1, "g", "v"), insert("t1", 2, "g", "v"), insert("t1", 3, "g", "v"), insert("t1", 4, "g", "v"),
        insert("t2", 1, "a", "w"), insert("t2", 2, "a", "w"), insert("t2", 3, "a", "w"), insert("t2", 4, "a", "w"),
        "UPDATE t1 SET v = v + 1 WHERE id = 1",
        set_lobs("t1", "id = 2"),
        "UPDATE t1 SET g = 3 WHERE id = 3",
        "UPDATE t2 SET w = w + 1 WHERE id = 1",
        set_lobs("t2", "id = 2"),
        "UPDATE t2 SET a = 1 WHERE id = 3",
        "UPDATE t1 SET v = v",
        "UPDATE t2 SET w = w * 2",
        insert("t1", 5, "g", "v"),
        "DELETE FROM t2 WHERE id = 2",
        "UPDATE t1 SET id = id + 10 WHERE id = 5",
        "DELETE FROM t1 WHERE g = 1",
    ]


@pytest.mark.parametrize("target", _params(("mysql",)))
def test_lob_columns_in_join_and_group_scoped_triggers(make_env, target) -> None:
    env: Env = make_env(target, views=_views(), schema_sql=SCHEMA, seed=False)
    env.check("registration on empty tables")
    for i, sql in enumerate(_dml(seed=17)):
        env.execute(sql)
        env.commit()
        env.check(f"step {i}: {sql[:70]}")
    # a rolled back write leaves every view equal to the live view
    env.execute("UPDATE t1 SET v = v + 1")
    env.rollback()
    env.check("after rollback")


def test_grammar_covers_every_production() -> None:
    views = _views()
    text = "\n".join(vd.select for vd in views)
    for needle in ("t1 LEFT JOIN t2", "t2 LEFT JOIN t1", "t1 JOIN t2", "t2 JOIN t1", "GROUP BY", "COUNT(t1.l1_", "SELECT t2.id AS id"):
        assert needle in text, needle
    assert sum(f"l{n}_" in text for n in "12") == 2  # both tables' LOB columns are read
    assert {c.split()[1] for c in T1_COLUMNS} >= set(LOB_TYPES) and {c.split()[1] for c in T2_COLUMNS} >= set(LOB_TYPES)


@pytest.mark.parametrize("dialect, wrapped", [("mariadb", True), ("mysql", False), ("postgres", False), ("sqlite", False)])
def test_only_mariadb_wraps_lob_columns_of_the_trigger_row(dialect: str, wrapped: bool) -> None:
    """Offline: the derived table of the trigger row wraps exactly the LOB columns, on MariaDB only."""
    from matview_sync import generate_materialized_view

    schema = "CREATE TABLE t1 (id INT PRIMARY KEY, g INT); CREATE TABLE t2 (id INT PRIMARY KEY, a INT, body TEXT, raw BLOB);"
    view = "CREATE VIEW mv AS SELECT t1.g AS k, COUNT(*) AS c, COUNT(t2.a) AS s FROM t1 LEFT JOIN t2 ON t1.g = t2.a GROUP BY t1.g"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        plan = generate_materialized_view(
            schema, view, dialect=dialect,
            accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"] if dialect in ("mysql", "mariadb") else None,
        )
    ddl = "\n".join(plan.trigger_ddls)
    q = '"' if dialect in ("postgres", "sqlite") else ""  # MySQL family: plain identifiers
    for row in ("OLD", "NEW"):
        for col in ("body", "raw"):
            assert (f"COALESCE({row}.{q}{col}{q}, NULL) AS {q}{col}{q}" in ddl) is wrapped, (row, col)
        assert f"COALESCE({row}.{q}a{q}" not in ddl and f"COALESCE({row}.{q}id{q}" not in ddl
    if dialect in ("mysql", "mariadb"):  # the columns the view does not need stay bare references
        assert f"{'OLD'}.{q}a{q} AS {q}a{q}" in ddl

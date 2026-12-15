"""MariaDB: join and group-scoped maintenance with TEXT/BLOB/JSON and spatial columns.

The join and group-scoped triggers present the changed row (``OLD``/``NEW``) as
a one-row derived table. MariaDB 10.11.19 and 11.8.9 crash (the server process dies,
every connection drops), and 12.3.3 does so intermittently (or answers ERROR 1416),
when an UPDATE trigger reads a bare ``OLD.<column>`` of an out-of-line type (the
TEXT and BLOB families, JSON, the spatial types) through a derived table, whatever
the column's character set or collation. The generated code must keep that
reference out of the derived table without changing a value, so every shape
below must (1) keep the server alive and (2) stay equal to its live view after
every DML statement.

Differential oracle: the original ``SELECT`` on the same native state (the
harness of ``test_native_bulk_statements``, exact comparison of values, bytes
and types). The views come from a small grammar (join kind x driving side x
aggregate/projection x which out-of-line columns the view reads or ignores) and
run against every such type with the column first, in the middle and last of its
table: the derived table projects every column of the table, read or not.

The offline tests pin which declared types get the workaround to what a plain-SQL
probe observed on the server (``CRASHING_TYPES`` / ``INLINE_TYPES``), spelling and
suffix variants included, rather than to the implementation's own notion of the type.
"""

from __future__ import annotations

import dataclasses
import random
import warnings
from typing import Dict, List, Tuple

import pytest

import test_native_bulk_statements as bulk
from test_native_bulk_statements import Env, ViewDef, _params

make_env = bulk.make_env  # the shared environment fixture

_POINT = "ST_GeomFromText('POINT(1 2)')"
_LINE = "ST_GeomFromText('LINESTRING(0 0,1 1,2 3)')"
_POLYGON = "ST_GeomFromText('POLYGON((0 0,4 0,4 4,0 0))')"
_MULTIPOINT = "ST_GeomFromText('MULTIPOINT(0 0,1 1)')"
_MULTILINE = "ST_GeomFromText('MULTILINESTRING((0 0,1 1),(2 2,3 3))')"
_MULTIPOLYGON = "ST_GeomFromText('MULTIPOLYGON(((0 0,4 0,4 4,0 0)))')"
_COLLECTION = "ST_GeomFromText('GEOMETRYCOLLECTION(POINT(1 2),LINESTRING(0 0,1 1))')"

# Column name -> (declared type, values it takes). Every type the server crashes on, with the character set /
# collation variants of the text types, and the inline-stored types that must stay bare references.
OUT_OF_LINE_COLUMNS: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "TINYTEXT": ("TINYTEXT", ("'x'", "''", "NULL", "'é€ x '", "'" + "ab" * 40 + "'")),
    "TEXT": ("TEXT", ("'x'", "''", "NULL", "'é€ x '", "'" + "ab" * 40 + "'")),
    "MEDIUMTEXT": ("MEDIUMTEXT", ("'x'", "''", "NULL", "'é€ x '", "'" + "ab" * 40 + "'")),
    "LONGTEXT": ("LONGTEXT", ("'x'", "''", "NULL", "'é€ x '", "'" + "ab" * 40 + "'")),
    "TEXT_LATIN1": ("TEXT CHARACTER SET latin1", ("'x'", "''", "NULL", "'é x '", "'" + "ab" * 40 + "'")),
    "TEXT_NOPAD": ("TEXT COLLATE utf8mb4_nopad_bin", ("'x'", "''", "NULL", "'é€ x '", "'x '")),
    "LONGTEXT_BIN": ("LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin", ("'x'", "''", "NULL", "'é€ x '", "'x  '")),
    "TINYBLOB": ("TINYBLOB", ("X'00ff'", "X''", "NULL", "X'" + "ab" * 40 + "'", "X'2020'")),
    "BLOB": ("BLOB", ("X'00ff'", "X''", "NULL", "X'" + "ab" * 40 + "'", "X'2020'")),
    "MEDIUMBLOB": ("MEDIUMBLOB", ("X'00ff'", "X''", "NULL", "X'" + "ab" * 40 + "'", "X'2020'")),
    "LONGBLOB": ("LONGBLOB", ("X'00ff'", "X''", "NULL", "X'" + "ab" * 40 + "'", "X'2020'")),
    "JSON": ("JSON", ("'\"a\"'", "'[1, 2]'", "'null'", "'{\"k\": 1}'", "NULL")),
    "GEOMETRY": ("GEOMETRY", (_POINT, _LINE, _POLYGON, "NULL")),
    "POINT": ("POINT", (_POINT, "ST_GeomFromText('POINT(0 0)')", "NULL")),
    "LINESTRING": ("LINESTRING", (_LINE, "ST_GeomFromText('LINESTRING(5 5,6 7)')", "NULL")),
    "POLYGON": ("POLYGON", (_POLYGON, "ST_GeomFromText('POLYGON((0 0,1 0,1 1,0 0))')", "NULL")),
    "MULTIPOINT": ("MULTIPOINT", (_MULTIPOINT, "ST_GeomFromText('MULTIPOINT(5 5)')", "NULL")),
    "MULTILINESTRING": ("MULTILINESTRING", (_MULTILINE, "ST_GeomFromText('MULTILINESTRING((5 5,6 6))')", "NULL")),
    "MULTIPOLYGON": ("MULTIPOLYGON", (_MULTIPOLYGON, "ST_GeomFromText('MULTIPOLYGON(((0 0,1 0,1 1,0 0)))')", "NULL")),
    "GEOMETRYCOLLECTION": ("GEOMETRYCOLLECTION", (_COLLECTION, "ST_GeomFromText('GEOMETRYCOLLECTION(POINT(9 9))')", "NULL")),
}
INLINE_COLUMNS: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "ENUM": ("ENUM('x','y')", ("'x'", "'y'", "NULL")),
    "SET": ("SET('x','y')", ("'x'", "'x,y'", "''", "NULL")),
    "BIT8": ("BIT(8)", ("b'1'", "b'10101010'", "NULL")),
    "VARCHAR2000": ("VARCHAR(2000)", ("'x'", "''", "NULL", "'" + "é" * 30 + "'")),
}
_ALL_COLUMNS = {**OUT_OF_LINE_COLUMNS, **INLINE_COLUMNS}
OUT_OF_LINE_NAMES = list(OUT_OF_LINE_COLUMNS)


def _columns(table: str, plain: List[str], reverse: bool) -> List[str]:
    """``plain`` columns scattered between the others: the extra column first, in the middle and last."""
    extra = [f"{table}_{name} {_ALL_COLUMNS[name][0]}" for name in _ALL_COLUMNS]
    extra = extra[::-1] if reverse else extra
    cut = len(extra) // (len(plain) + 1)
    out: List[str] = []
    for i, column in enumerate(plain):
        out += extra[i * cut:(i + 1) * cut] + [column]
    return out + extra[len(plain) * cut:]


T1_COLUMNS = _columns("l1", ["id INT PRIMARY KEY", "g INT", "v INT"], reverse=False)
T2_COLUMNS = _columns("l2", ["id INT PRIMARY KEY", "a INT", "w INT"], reverse=True)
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
    """Each view reads a different out-of-line type of each table; the unread ones are projected anyway."""
    n = len(OUT_OF_LINE_NAMES)
    out = []
    for i, (join, driver, shape) in enumerate(VIEW_GRAMMAR):
        other = "t2" if driver == "t1" else "t1"
        out.append(_view(f"v{i}", join, driver, shape,
                         f"l{driver[1]}_{OUT_OF_LINE_NAMES[(2 * i) % n]}", f"l{other[1]}_{OUT_OF_LINE_NAMES[(2 * i + 5) % n]}"))
    return out


def _extra_columns(table: str) -> List[str]:
    return [f"l{table[1:]}_{name}" for name in _ALL_COLUMNS]


def _value(rng: random.Random, column: str) -> str:
    return rng.choice(_ALL_COLUMNS[column.split("_", 1)[1]][1])


def _dml(seed: int) -> List[str]:
    rng = random.Random(seed)

    def insert(table: str, ident: int, key: str, counted: str) -> str:
        extra = _extra_columns(table)
        cols = ["id", key, counted] + extra
        vals = [str(ident), "NULL" if ident % 4 == 0 else str(1 + ident % 3), str(10 * ident)] + [_value(rng, c) for c in extra]
        return f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(vals)})"

    def set_extra(table: str, where: str) -> str:
        return f"UPDATE {table} SET " + ", ".join(f"{c} = {_value(rng, c)}" for c in _extra_columns(table)) + f" WHERE {where}"

    return [
        insert("t1", 1, "g", "v"), insert("t1", 2, "g", "v"), insert("t1", 3, "g", "v"), insert("t1", 4, "g", "v"),
        insert("t2", 1, "a", "w"), insert("t2", 2, "a", "w"), insert("t2", 3, "a", "w"), insert("t2", 4, "a", "w"),
        "UPDATE t1 SET v = v + 1 WHERE id = 1",
        set_extra("t1", "id = 2"),
        "UPDATE t1 SET g = 3 WHERE id = 3",
        "UPDATE t2 SET w = w + 1 WHERE id = 1",
        set_extra("t2", "id = 2"),
        "UPDATE t2 SET a = 1 WHERE id = 3",
        "UPDATE t1 SET v = v",
        "UPDATE t2 SET w = w * 2",
        insert("t1", 5, "g", "v"),
        "DELETE FROM t2 WHERE id = 2",
        "UPDATE t1 SET id = id + 10 WHERE id = 5",
        "DELETE FROM t1 WHERE g = 1",
    ]


@pytest.mark.parametrize("target", _params(("mysql",)))
def test_out_of_line_columns_in_join_and_group_scoped_triggers(make_env, target) -> None:
    # the schema uses MariaDB-only types and collations (spatial, NOPAD), and the defect is MariaDB's
    if make_env(target, views=[], schema_sql=["CREATE TABLE probe (id INT PRIMARY KEY)"], seed=False).product != "mariadb":
        pytest.skip("MariaDB-only defect and column types")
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
    assert sum(f"l{n}_" in text for n in "12") == 2  # both tables' columns are read
    for columns in (T1_COLUMNS, T2_COLUMNS):  # every type is declared, with a column of another type on each side of it
        assert {c.split(" ", 1)[1] for c in columns if "_" in c.split(" ", 1)[0]} == {t for t, _ in _ALL_COLUMNS.values()}
        first = [i for i, c in enumerate(columns) if "_" in c.split(" ", 1)[0]]
        assert first[0] == 0 and first[-1] == len(columns) - 1 and len(first) < len(columns)
    read = {name for vd in views for name in OUT_OF_LINE_NAMES if f"_{name})" in vd.select}
    assert len(read) >= 8  # the views read a spread of the types, spatial ones included
    assert {"GEOMETRY", "POINT", "POLYGON"} & read


# ---------------------------------------------------------------------------
# Offline: which declared types get the workaround
# ---------------------------------------------------------------------------

# Plain-SQL probe (an AFTER UPDATE trigger projecting a bare ``OLD.<col>`` through a derived table, in EXISTS and
# INSERT..SELECT forms, two UPDATEs per case): the server process died on each of these on MariaDB 10.11.19 and 11.8.9, and
# on 12.3.3 intermittently (a crash or ERROR 1416 on a given run, a different subset each time); ``COALESCE(OLD.<col>, NULL)``
# in its place kept the server alive and the value, type, character set, collation and NULL unchanged on all three. A
# declared type is spelled as the server reports it or as a CREATE TABLE writes it.
CRASHING_TYPES: Dict[str, Tuple[str, ...]] = {
    "TINYTEXT": ("", " CHARACTER SET latin1", " COLLATE utf8mb4_nopad_bin", " CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"),
    "TEXT": ("", "(100)", " BINARY", " CHARACTER SET latin1", " COLLATE utf8mb4_nopad_bin", " CHARACTER SET ascii COLLATE ascii_bin"),
    "MEDIUMTEXT": ("", " CHARACTER SET latin1", " COLLATE utf8mb4_nopad_bin"),
    "LONGTEXT": ("", " CHARACTER SET latin1", " COLLATE utf8mb4_nopad_bin", " CHARACTER SET utf8mb3"),
    "LONG": ("",),
    "LONG VARCHAR": ("", " CHARACTER SET latin1"),
    "LONG VARBINARY": ("",),
    "TINYBLOB": ("",),
    "BLOB": ("", "(100)"),
    "MEDIUMBLOB": ("",),
    "LONGBLOB": ("",),
    "JSON": ("",),
    "GEOMETRY": ("",),
    "POINT": ("",),
    "LINESTRING": ("",),
    "POLYGON": ("",),
    "MULTIPOINT": ("",),
    "MULTILINESTRING": ("",),
    "MULTIPOLYGON": ("",),
    "GEOMETRYCOLLECTION": ("",),
    # what the live introspection reports for the spatial types (and INET4/INET6), which it cannot reflect
    "NULL": ("",),
}
# Observed alive with the bare reference on the same servers: stored inline, so left untouched (their values and
# types stay exactly what the column holds).
INLINE_TYPES: Tuple[str, ...] = (
    "INT", "BIGINT UNSIGNED", "DECIMAL(38,10)", "DOUBLE", "FLOAT", "DATE", "DATETIME(6)", "TIMESTAMP", "TIME(3)", "YEAR",
    "CHAR(255)", "VARCHAR(16000)", "VARCHAR(100) CHARACTER SET latin1", "VARBINARY(60000)", "BINARY(255)", "NATIONAL VARCHAR(40)",
    "ENUM('x','y')", "SET('x','y')", "BIT(8)", "BIT(64)", "BOOLEAN", "INET6", "INET4", "UUID", "VECTOR(2)",
)


def _declared_types() -> List[Tuple[str, bool]]:
    out = [(f"{base}{suffix}", True) for base, suffixes in CRASHING_TYPES.items() for suffix in suffixes]
    return out + [(t, False) for t in INLINE_TYPES]


def _trigger_row_script(dialect: str, column_types: List[str]) -> str:
    """All the triggers matview generates for a view whose maintenance presents the changed ``t2`` row as a derived
    table, with ``t2`` carrying one column ``c<i>`` of each declared type (the workaround is decided per column)."""
    from matview.engines import Dialect
    from matview.sql_frontend import parse_table_schema
    from matview_sync import generate_materialized_view

    base = parse_table_schema(
        "CREATE TABLE t1 (id INT PRIMARY KEY, g INT); CREATE TABLE t2 (id INT PRIMARY KEY, a INT, c TEXT);",
        dialect={"mariadb": Dialect.MYSQL, "mysql": Dialect.MYSQL, "postgres": Dialect.POSTGRES, "sqlite": Dialect.SQLITE}[dialect],
    )
    t2 = base["t2"]
    # the declared type is data here: its spelling is not parsed by a CREATE TABLE statement (spatial and LONG
    # spellings are not in the SQL front end's type grammar, the live introspection reports them as is)
    columns = {name: col for name, col in t2.columns.items() if name != "c"}
    columns.update({f"c{i}": dataclasses.replace(t2.columns["c"], name=f"c{i}", data_type=t) for i, t in enumerate(column_types)})
    columns["z"] = dataclasses.replace(t2.columns["a"], name="z")  # last: every ``c<i>`` is followed by a comma
    schemas = {**base, "t2": dataclasses.replace(t2, columns=columns)}
    view = "CREATE VIEW mv AS SELECT t1.g AS k, COUNT(*) AS c, COUNT(t2.a) AS s FROM t1 LEFT JOIN t2 ON t1.g = t2.a GROUP BY t1.g"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        plan = generate_materialized_view(
            schemas, view, dialect=dialect,
            accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"] if dialect in ("mysql", "mariadb") else None,
        )
    return "\n".join(plan.trigger_ddls)


def test_the_trigger_row_workaround_is_pinned_to_the_probed_types() -> None:
    """Offline, on MariaDB: exactly the probed-crashing declared types are projected through COALESCE(OLD/NEW.c, NULL),
    whatever their spelling suffix; every other type stays a bare reference."""
    declared = _declared_types()
    ddl = _trigger_row_script("mariadb", [t for t, _ in declared])
    for i, (type_text, crashes) in enumerate(declared):
        for row in ("OLD", "NEW"):
            assert (f"COALESCE({row}.c{i}, NULL) AS c{i}," in ddl) is crashes, (type_text, row)
            if not crashes:
                assert f"{row}.c{i} AS c{i}," in ddl, (type_text, row)  # the derived table still projects it
    assert sum(crashes for _, crashes in declared) >= 30 and sum(not crashes for _, crashes in declared) >= 20


@pytest.mark.parametrize("dialect", ["mysql", "postgres", "sqlite"])
def test_only_mariadb_wraps_the_trigger_row_columns(dialect: str) -> None:
    types = ["TEXT", "BLOB", "JSON", "TEXT CHARACTER SET latin1"]
    ddl = _trigger_row_script(dialect, types).replace('"', "")
    for i in range(len(types)):
        assert f"COALESCE(OLD.c{i}, NULL)" not in ddl, (dialect, types[i])
    if dialect != "postgres":  # its statement-level triggers read transition tables, not a derived table
        assert "OLD.c0 AS c0," in ddl  # the derived table is there, bare

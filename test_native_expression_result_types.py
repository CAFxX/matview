#!/usr/bin/env python3
"""Result types of materialized expressions equal the live view's (native sweep).

Every stored column must have the type the engine itself gives the original
query's column: a string where the live view returns a DATE, a VARCHAR(191)
where it returns TEXT, or DOUBLE where it returns DECIMAL is a different
result (other Python values, other ordering and comparison, truncated or
rejected writes). This sweep registers one view per expression and shape
(projection, GROUP BY key, MAX) over a table with typed columns, and compares
each with a live view of the same SELECT on the same engine (the oracle):
rows exactly (Python types, Decimal digits, float bits), the DB-API
description and the catalog column type, after population and after
INSERT/UPDATE/DELETE that write strings longer than 255 characters.

Regressions covered: review 2026-12-03 semantics F8 (FLOOR/SQRT/POW/DATE/
ROUND/boolean/JSON stored as text or double), F5 (MySQL/MariaDB TEXT and
string expressions stored as VARCHAR(191): long writes rejected), ux F47
(DATE(ts) group key stored as VARCHAR).

Native engines: POSTGRES_DSN and/or MYSQL_DSN (MySQL or MariaDB).
"""

from __future__ import annotations

import os
import unittest
import uuid
import warnings
from typing import Any, Dict, List, Sequence, Tuple

from matview_sync import (
    Dialect,
    EngineLimitationError,
    MaterializedViewManager,
    TransactionOwnershipError,
    UnsupportedMaterializedViewError,
    generate_materialized_view,
    generate_materialized_views,
)
from test_native_statistical_aggregates import _connect, _description, _exact, _metadata_mismatches, _native_engines

LONG = 300  # characters: longer than any length matview used to invent (191/255)

_PG_DDL = (
    "CREATE TABLE {t} (id int PRIMARY KEY, g int, v int, s2 smallint, bi bigint, n numeric, n2 numeric(10,2), "
    "h text, vc varchar(5), vu varchar, c3 char(3), d date, ts timestamp, bo boolean, j jsonb, js json, "
    "ar int[], iv interval)"
)
_PG_ROWS = [
    "(1, 1, 2, 3, 9000000000, 1.50, 1.25, repeat('a', {L}), 'ab', repeat('u', {L}), 'ab', '2024-02-29', "
    "'2024-03-01 10:11:12', true, '{{\"a\": 1}}', '{{\"a\": 1.0}}', '{{1,2}}', '1 day')",
    "(2, 1, NULL, -3, NULL, -2.500, -2.50, 'B', 'b ', 'x', 'a  ', '2023-12-31', '2023-12-31 23:59:59', false, "
    "'{{\"a\": \"s\"}}', '{{\"a\": \"s\"}}', '{{}}', '25 hours')",
    "(3, 2, 5, 16000, -1, 0.000, 0.00, 'ab ', NULL, NULL, NULL, NULL, NULL, NULL, '{{\"a\": [1, 2]}}', NULL, NULL, NULL)",
]
_PG_DML = [
    "UPDATE {t} SET v = v + 1, n = n * 2, n2 = n2 * 2, h = h || repeat('x', {L}), vu = vu || 'x' WHERE id = 1",
    "DELETE FROM {t} WHERE id = 2",
    "INSERT INTO {t} (id, g, v, n, n2, h, vu, d, ts, bo) VALUES (4, 2, 0, 3.10, 3.10, repeat('A', {L}), "
    "repeat('w', {L}), '2000-01-01', '2000-01-01 00:00:00', true)",
    "UPDATE {t} SET g = 1, h = 'z' WHERE id = 3",
]
_PG_EXPRS = [
    "EXTRACT(YEAR FROM d)", "d + 1", "d - DATE '2024-01-01'", "v / 2", "n / 3", "n2 * n2", "round(n, 1)",
    "trunc(n2)", "floor(n2)", "v + 0.5", "power(v, 2)", "sqrt(v)", "abs(s2)", "s2 + s2", "greatest(n2, v)",
    "coalesce(n2, v)", "CASE WHEN v > 1 THEN v ELSE n2 END", "length(c3)", "c3 || 'x'", "upper(vc)",
    "left(h, 2)", "lpad(h, 4, '*')", "md5(h)", "h || v", "lower(h)", "h", "vu", "upper(vu)", "j -> 'a'",
    "j ->> 'a'", "j #> '{a}'", "js -> 'a'", "ar[1]", "iv * 2", "justify_hours(iv)", "date_trunc('month', ts)",
    "ts::date", "bo", "NOT bo", "v > 1", "v IS DISTINCT FROM 1", "starts_with(h, 'a')", "j @> '{\"a\":1}'",
    "width_bucket(v, 0, 10, 5)", "nullif(v, 1)", "bi / 2", "n::numeric(5,1)", "h::varchar(2)", "vc || vc",
]

_MY_DDL = (
    "CREATE TABLE {t} (id INT PRIMARY KEY, g INT, v INT, u INT UNSIGNED, ti TINYINT, dc DECIMAL(10,2), "
    "h VARCHAR(300), hb VARCHAR(10) COLLATE utf8mb4_bin, hl VARCHAR(40) CHARACTER SET latin1, tx TEXT, "
    "c3 CHAR(3), d DATE, dt DATETIME, tm TIME, y YEAR, bo BOOLEAN, j JSON, e ENUM('x','y','z'), bn VARBINARY(4)) "
    "ENGINE=InnoDB"
)
_MY_ROWS = [
    "(1, 1, 2, 3, -4, 1.25, REPEAT('a', {L}), 'A', 'l', REPEAT('t', {L}), 'ab', '2024-02-29', "
    "'2024-03-01 10:11:12', '10:00:00', 2024, 1, '{{\"a\": 1}}', 'y', x'00ff')",
    "(2, 1, NULL, 7, 127, -2.50, 'B', 'b', 'L', 'x', 'a  ', '2023-12-31', '2023-12-31 23:59:59', '-01:00:00', "
    "1999, 0, '{{\"a\": \"s\"}}', 'x', x'61')",
    "(3, 2, 5, 4294967295, -128, 0.00, 'ab ', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, "
    "'{{\"a\": [1, 2]}}', NULL, NULL)",
]
_MY_DML = [
    "UPDATE {t} SET v = v + 1, dc = dc * 2, h = CONCAT(LEFT(h, 10), REPEAT('x', {L} - 10)), "
    "tx = CONCAT(tx, REPEAT('y', {L})) WHERE id = 1",
    "DELETE FROM {t} WHERE id = 2",
    "INSERT INTO {t} (id, g, v, dc, h, tx, d, dt) VALUES (4, 2, 0, 3.10, REPEAT('A', {L}), REPEAT('T', {L}), "
    "'2000-01-01', '2000-01-01 00:00:00')",
    "UPDATE {t} SET g = 1, h = 'z', tx = 'z' WHERE id = 3",
]
_MY_EXPRS = [
    "DATE(dt)", "HOUR(dt)", "YEAR(d)", "MONTH(d)", "DATE_FORMAT(d, '%Y-%m')", "LEFT(h, 2)", "ROUND(dc, 1)",
    "TRUNCATE(dc, 1)", "FLOOR(dc)", "CEIL(dc)", "SIGN(dc)", "POW(v, 2)", "SQRT(u)", "EXP(0)", "ROUND(v / 3, 2)",
    "IFNULL(v, dc)", "GREATEST(v, dc)", "CONCAT(h, v)", "LENGTH(h)", "SUBSTRING(h, 2)",
    "LPAD(h, 4, '*')", "UPPER(hb)", "LOWER(h)", "h", "tx", "LOWER(tx)",
    "CONCAT(tx, '|')", "COALESCE(tx, h)", "hl", "CONCAT(hl, 'x')", "v DIV 2", "u - 1", "ti + 100", "v / 2",
    "dc / 3", "dc * dc", "DATE_ADD(d, INTERVAL 1 DAY)", "DATEDIFF(d, '2024-01-01')", "LAST_DAY(d)",
    "TIMESTAMP(d)", "JSON_EXTRACT(j, '$.a')", "j->>'$.a'", "v > 1",
    "v IS NULL", "NOT bo", "NULLIF(v, 1)", "e", "CONCAT(e)", "bn", "y", "y + 1", "tm", "TIME_TO_SEC(tm)",
    "QUARTER(d)", "TO_DAYS(d)", "EXTRACT(YEAR_MONTH FROM d)", "BINARY h", "HEX(h)",
]

# Must register (never refused): the shapes the review found diverging.
_MUST_REGISTER = {
    Dialect.POSTGRES: {"power(v, 2)", "sqrt(v)", "lpad(h, 4, '*')", "j -> 'a'", "j ->> 'a'", "v > 1", "vu", "h"},
    Dialect.MYSQL: {"DATE(dt)", "FLOOR(dc)", "ROUND(dc, 1)", "tx", "LOWER(h)", "LOWER(tx)", "DATE_FORMAT(d, '%Y-%m')",
                    "LPAD(h, 4, '*')", "j->>'$.a'", "h", "hl"},
}

# Known exclusions (pre-existing, recorded in TODO.md, not result-type
# defects): MySQL REPLACE(...) is re-rendered invalidly by the SQL generator
# (raw syntax error at registration); MySQL returns a CASE/IF mixing INT and
# DECIMAL branches with the scale of the branch taken (Decimal('3') next to
# Decimal('2.50')), which no DECIMAL column reproduces.

_SHAPES = (
    ("proj", "SELECT id, {e} AS e FROM {t}"),
    # Unaliased: the engine names the column by the expression text (MySQL) or
    # ?column? (PostgreSQL); the stored type must still be the engine's.
    ("bare", "SELECT id, {e} FROM {t}"),
    ("key", "SELECT {e} AS e, COUNT(*) AS c FROM {t} GROUP BY {e}"),
    ("max", "SELECT g, MAX({e}) AS e FROM {t} GROUP BY g"),
)
# MAX is swept over a subset (per-type representatives) to bound the runtime.
_MAX_EXPRS = {
    "h", "tx", "LOWER(tx)", "hl", "DATE(dt)", "FLOOR(dc)", "ROUND(dc, 1)", "SQRT(u)", "j->>'$.a'", "e", "bn",
    "YEAR(d)", "TIMESTAMP(d)", "lower(h)", "vu", "power(v, 2)", "j -> 'a'", "ts::date", "n::numeric(5,1)",
    "round(n, 1)", "h::varchar(2)", "v > 1", "c3 || 'x'", "justify_hours(iv)",
}

# Views per base table: keeps the trigger count per table (and per DML) small.
_VIEWS_PER_TABLE = 24


def _catalog(engine: Dialect, cur: Any, view: str, mariadb: bool) -> List[Tuple[Any, ...]]:
    """Catalog type of each column: PostgreSQL format_type plus collation; MySQL
    COLUMN_TYPE (with length) plus character set and collation."""
    if engine == Dialect.POSTGRES:
        cur.execute(
            "SELECT format_type(atttypid, atttypmod), attcollation::regcollation::text FROM pg_attribute "
            "WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped ORDER BY attnum",
            (view,),
        )
        return [tuple(r) for r in cur.fetchall()]
    cur.execute(
        "SELECT DATA_TYPE, COLUMN_TYPE, CHARACTER_SET_NAME, COLLATION_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
        (view,),
    )
    out = []
    for data_type, column_type, cs, coll in cur.fetchall():
        dt = str(data_type).lower()
        ct = str(column_type).lower()
        if dt in ("tinyint", "smallint", "mediumint", "int", "bigint"):
            # Integer display widths are cosmetic; on MySQL `int` and `bigint`
            # are one family here because the server reports some results as
            # `int` in the catalog but sends them as BIGINT on the wire (no
            # stored column matches both); the wire type is compared exactly.
            unsigned = " unsigned" in ct
            fam = dt if mariadb or dt not in ("int", "bigint") else "int|bigint"
            ct = fam + (" unsigned" if unsigned else "")
        elif dt in ("float", "double") and mariadb:
            ct = dt  # MariaDB prints the result's display width as double(M,D)
        elif mariadb and ct.endswith(" /* mariadb-5.3 */"):
            # MariaDB marks a temporal column kept in the pre-10.0 storage
            # format (a CREATE ... AS SELECT of TIMESTAMP(d)); the SQL type,
            # values and wire type are the same.
            ct = ct[: -len(" /* mariadb-5.3 */")]
        elif dt == "decimal":
            # DECIMAL precision of expressions is a documented unmodelled gap
            # (test_matview_sync.MYSQL_UNMODELLED_METADATA); the scale is kept.
            ct = "decimal(*," + ct.rsplit(",", 1)[-1]
        out.append((ct, cs, coll))
    return out


def _catalog_quirk(engine: Dialect, mv_cat: Sequence[Any], live_cat: Sequence[Any]) -> bool:
    """MySQL lists a grouped YEAR() result as `year` in a view's catalog but
    sends it as INT UNSIGNED (wire LONG, checked natively: no YEAR column
    reproduces that); the wire type and values are compared exactly below."""
    if engine != Dialect.MYSQL or len(mv_cat) != len(live_cat):
        return False
    return all(
        m == lv or (lv[0] == "year" and m[0] == "int|bigint unsigned") for m, lv in zip(mv_cat, live_cat)
    )


# MySQL string wire codes: VARCHAR/VAR_STRING (15, 253) and the BLOB family
# (249-252). The server sends an expression result by its maximum length
# (TINY/MEDIUM/LONG_BLOB, or VAR_STRING for a long VARCHAR the catalog lists as
# TEXT) but a stored TEXT/BLOB column always as BLOB (252); no stored column
# reproduces those codes. Within this family the catalog types (compared
# exactly above), the decoded Python types and the rows are compared exactly.
_MY_STRING_WIRE = (15, 249, 250, 251, 252, 253)


def _wire_mismatches(engine: Dialect, mv: Sequence[Any], live: Sequence[Any], mv_cat: Any, live_cat: Any) -> List[str]:
    meta = _metadata_mismatches(engine, mv, live)
    if engine != Dialect.MYSQL or not meta or mv_cat != live_cat:
        return meta
    out = []
    for m in meta:
        codes = [int(x) for x in m.split("materialized=", 1)[1].rstrip(")").split(", live=")] if "materialized=" in m else []
        if "type_code differs" in m and len(codes) == 2 and all(c in _MY_STRING_WIRE for c in codes):
            continue
        if "scale differs" in m and len(codes) == 2 and codes[1] in (31, 39) and codes[0] in (0, codes[1]):
            # NOT_FIXED_DEC (31 MySQL, 39 MariaDB) is the "decimals" of a
            # string/JSON expression result: no scale (see
            # MYSQL_UNMODELLED_METADATA string scale).
            continue
        out.append(m)
    return out


class StoredResultTypesTest(unittest.TestCase):
    """Offline: the result-type record stored with a view, how a read
    operation inside a transaction it does not own applies it instead of
    probing, and the MySQL metadata decoding of both drivers."""

    def test_record_round_trip(self) -> None:
        from dataclasses import replace

        from matview.manager import _apply_result_types_record
        from matview.native_functions import result_types_record
        from matview.sql_frontend import parse_view_definitions

        (top,) = parse_view_definitions("CREATE VIEW u AS SELECT id, x FROM a UNION ALL SELECT id, x FROM b;", dialect=Dialect.MYSQL)
        arms = tuple(
            replace(
                parse_view_definitions(f"CREATE VIEW u AS SELECT id, x FROM {t};", dialect=Dialect.MYSQL)[0],
                native_result_types=(("id", "INT"), ("x", f"VARCHAR({n})")),
            )
            for t, n in (("a", 5), ("b", 3))
        )
        typed = replace(top, native_result_types=(("id", "INT"), ("x", "VARCHAR(5)")), additional_views=arms)
        record = result_types_record(typed)
        self.assertEqual(record["types"], [["id", "INT"], ["x", "VARCHAR(5)"]])
        self.assertEqual([r["types"][1] for r in record["arms"]], [["x", "VARCHAR(5)"], ["x", "VARCHAR(3)"]])
        bare = replace(top, additional_views=tuple(replace(a, native_result_types=()) for a in arms))
        restored = _apply_result_types_record(bare, record)
        assert restored is not None
        self.assertEqual(restored.native_result_types, typed.native_result_types)
        self.assertEqual([a.native_result_types for a in restored.additional_views], [a.native_result_types for a in arms])
        # Missing or malformed records are not applied; a malformed arm keeps the arm.
        self.assertIsNone(_apply_result_types_record(bare, None))
        self.assertIsNone(_apply_result_types_record(bare, {"types": "x"}))
        partial = _apply_result_types_record(bare, {"types": [["id", "INT"], ["bad"]], "arms": ["x"]})
        assert partial is not None
        self.assertEqual(partial.native_result_types, (("id", "INT"),))
        self.assertEqual(partial.additional_views, bare.additional_views)

    def test_mysql_metadata_from_either_driver(self) -> None:
        """PyMySQL keeps flags/charset on the field packet; mysql-connector
        appends them to the description (index 7 and 8) and reports no
        lengths, precision or scale: signedness is kept, and types whose
        metadata is incomplete are left to the temporary-table step."""
        from types import SimpleNamespace

        from matview.native_functions import _mysql_type_from_metadata

        conn_desc = [
            (("u", 8, None, None, None, None, 0, 161, 63), "BIGINT UNSIGNED"),
            (("i", 3, None, None, None, None, 0, 129, 63), "INT"),
            (("d", 246, None, None, None, None, 0, 129, 63), None),
            (("t", 12, None, None, None, None, 1, 128, 63), None),
            (("j", 245, None, None, None, None, 1, 144, 63), "JSON"),
            (("s", 253, None, None, None, None, 1, 0, 255), None),
        ]
        for desc, want in conn_desc:
            with self.subTest(driver="mysql-connector", col=desc[0]):
                self.assertEqual(_mysql_type_from_metadata(desc, None), want)
        pymysql_desc = [
            (("u", 3, None, 10, 10, 0, False), 32, "INT UNSIGNED"),
            (("i", 3, None, 11, 11, 0, False), 0, "INT"),
            (("d", 246, None, 11, 11, 2, True), 32, "DECIMAL(10, 2)"),  # unsigned: no sign position in the length
            (("n", 246, None, 12, 12, 2, True), 0, "DECIMAL(10, 2)"),
            (("t", 12, None, 26, 26, 6, True), 0, "DATETIME(6)"),
        ]
        for desc, flags, want in pymysql_desc:
            with self.subTest(driver="PyMySQL", col=desc[0]):
                field = SimpleNamespace(flags=flags, charsetnr=63, length=desc[3])
                self.assertEqual(_mysql_type_from_metadata(desc, field), want)
        # Neither driver exposes flags: signedness unknown, no type.
        self.assertIsNone(_mysql_type_from_metadata(("i", 3, None, 11, 11, 0, False), None))

    def test_connection_provably_idle(self) -> None:
        """Only a reported-idle connection is idle, and on MySQL/MariaDB only
        with autocommit on (an autocommit-off connection may hold a
        transaction its status flags do not report)."""
        from matview.connectivity import connection_provably_idle, mysql_autocommit

        class PyMySQLLike:  # server_status: IN_TRANS = 1, AUTOCOMMIT = 2
            def __init__(self, status: int) -> None:
                self.server_status = status

            def get_autocommit(self) -> bool:
                return bool(self.server_status & 2)

        class ConnectorLike:
            def __init__(self, in_transaction: bool, autocommit: bool) -> None:
                self.in_transaction, self.autocommit = in_transaction, autocommit

        class Unknown:
            pass

        for in_trans in (False, True):
            for autocommit in (False, True):
                status = int(in_trans) | (2 * int(autocommit))
                for conn in (PyMySQLLike(status), ConnectorLike(in_trans, autocommit)):
                    with self.subTest(driver=type(conn).__name__, in_trans=in_trans, autocommit=autocommit):
                        self.assertEqual(mysql_autocommit(conn), autocommit)
                        self.assertEqual(connection_provably_idle(conn, Dialect.MYSQL), autocommit and not in_trans)
                        self.assertEqual(connection_provably_idle(conn, Dialect.POSTGRES), not in_trans)
        self.assertIsNone(mysql_autocommit(Unknown()))
        self.assertFalse(connection_provably_idle(Unknown(), Dialect.MYSQL))
        self.assertFalse(connection_provably_idle(Unknown(), Dialect.POSTGRES))

    def test_output_function_calls(self) -> None:
        """The functions whose return types can reach an output column (the
        fingerprint reads their signatures): projections at any depth, never
        calls only in WHERE / JOIN ON / GROUP BY / HAVING / ORDER BY / a
        window's PARTITION BY (user functions); modelled calls under every
        alias of their class; unqualified MySQL built-ins are not stored
        functions. And the type-affecting MySQL variables a query uses."""
        from matview.native_functions import _mysql_type_variables_used, output_function_calls
        from matview.sql_frontend import parse_view_definitions

        cases = [
            (Dialect.POSTGRES, "SELECT id, f1(v) AS a FROM t", ["F1"]),
            (Dialect.POSTGRES, "SELECT id FROM t WHERE f1(v) > 0", []),
            (Dialect.POSTGRES, "SELECT t.id FROM t JOIN u ON f1(t.v) = u.v", []),
            (Dialect.POSTGRES, "SELECT g, COUNT(*) AS n FROM t GROUP BY g HAVING f1(COUNT(*)) > 1", ["COUNT"]),
            (Dialect.POSTGRES, "SELECT d.a FROM (SELECT f2(v) AS a FROM t WHERE f1(v) > 0) d", ["F2"]),
            (Dialect.POSTGRES, "SELECT id, (SELECT f3(v) FROM u LIMIT 1) AS s FROM t", ["F3"]),
            (Dialect.POSTGRES, "SELECT id, SUM(f4(v)) OVER (PARTITION BY f1(g)) AS w FROM t", ["F4", "SUM"]),
            # Modelled names: a user-defined function of the same name may be
            # the one the engine calls (every alias of the class is listed).
            (Dialect.POSTGRES, "SELECT id, nvl(v, 1) AS a, median(v) AS m FROM t GROUP BY id, v",
             ["COALESCE", "IFNULL", "MEDIAN", "NVL"]),
            (Dialect.MYSQL, "SELECT id, initcap(h) AS a, levenshtein(h, h) AS l FROM t", ["INITCAP", "LEVENSHTEIN"]),
            (Dialect.POSTGRES, "SELECT id, f5(v) AS a FROM t UNION ALL SELECT id, f6(v) FROM u", ["F5", "F6"]),
            (Dialect.MYSQL, "SELECT id, CRC32(v) AS c, f7(v) AS a FROM t", ["F7"]),
            (Dialect.MYSQL, "SELECT id, db.CRC32(v) AS c FROM t", ["CRC32"]),
            # Built-in aggregates and window functions are no stored-function
            # calls either: such a view reads no routine catalog (MariaDB's
            # mysql.proc would then make the caller's SAVEPOINT fail, 1178).
            (Dialect.MYSQL, "SELECT g, SUM(v) AS s, COUNT(*) AS n, GROUP_CONCAT(h) AS c, "
             "AVG(v) AS a, ROW_NUMBER() OVER (ORDER BY g) AS r FROM t GROUP BY g, h", []),
            # MEDIAN is MariaDB's only: a MySQL stored function may have that name.
            (Dialect.MYSQL, "SELECT g, MEDIAN(v) OVER (PARTITION BY g) AS m FROM t", ["MEDIAN"]),
            (Dialect.MYSQL, "SELECT id, db.SUM(v) AS s FROM t", ["SUM"]),
        ]
        for dialect, select, want in cases:
            with self.subTest(dialect=dialect.value, select=select):
                (spec,) = parse_view_definitions(f"CREATE VIEW v AS {select};", dialect=dialect)
                self.assertEqual(output_function_calls(spec, dialect), want)
        for select, want in [
            ("SELECT g, GROUP_CONCAT(h) AS c FROM t GROUP BY g", ["group_concat_max_len"]),
            ("SELECT g, AVG(v) AS a FROM t GROUP BY g", ["div_precision_increment"]),
            ("SELECT id, v / 3 AS q, GROUP_CONCAT(h) AS c FROM t GROUP BY id, v",
             ["group_concat_max_len", "div_precision_increment"]),
            ("SELECT id, v DIV 3 AS q FROM t", []),
        ]:
            with self.subTest(select=select):
                (spec,) = parse_view_definitions(f"CREATE VIEW v AS {select};", dialect=Dialect.MYSQL)
                self.assertEqual(_mysql_type_variables_used(spec), want)

    def test_fingerprint_sees_every_catalog_input(self) -> None:
        """Metamorphic: changing any catalog row a result type derives from
        (stored or loadable function, PostgreSQL domain, user operator or
        cast), or the definition inside a string literal, changes the
        fingerprint; changing an unrelated row or the definition's spacing
        does not. A catalog that cannot be read is a distinct digest."""
        from matview.native_functions import result_types_fingerprint
        from matview.sql_frontend import parse_view_definitions

        class Catalog:
            """Answers each catalog query from ``rows`` by the first key
            contained in its SQL; ``fail`` keys raise."""

            def __init__(self, rows: Dict[str, List[Tuple[Any, ...]]], fail: Sequence[str] = ()) -> None:
                self.rows, self.fail, self.autocommit = rows, fail, True

            def cursor(self) -> Any:
                outer = self

                class Cur:
                    result: List[Tuple[Any, ...]] = []

                    def execute(self, sql: str, params: Any = None) -> None:
                        key = next((k for k in outer.rows if k in sql), None)
                        if key in outer.fail:
                            raise RuntimeError(f"denied: {key}")
                        self.result = list(outer.rows.get(key, [])) if key else []

                    def fetchall(self) -> List[Tuple[Any, ...]]:
                        return self.result

                    def close(self) -> None:
                        pass

                return Cur()

        def fp(dialect: Dialect, select: str, rows: Dict[str, List[Tuple[Any, ...]]], fail: Sequence[str] = ()) -> str:
            (spec,) = parse_view_definitions(f"CREATE VIEW v AS {select};", dialect=dialect)
            return result_types_fingerprint(Catalog(rows, fail), dialect, spec, ["t.v:INT:"])

        my_rows = {"ROUTINES": [("db", "f", "varchar(5)", "utf8mb4", "utf8mb4_0900_ai_ci")],
                   "user_defined_functions": [("u", "function", "string")], "mysql.func": [("u", 0, 0)]}
        my = "SELECT id, f(v) AS a, u(v) AS b FROM t"
        base = fp(Dialect.MYSQL, my, my_rows)
        for label, change in (
            ("stored function return type", {"ROUTINES": [("db", "f", "varchar(9)", "utf8mb4", "utf8mb4_0900_ai_ci")]}),
            ("loadable function return type", {"user_defined_functions": [("u", "function", "real")]}),
        ):
            with self.subTest(mysql=label):
                self.assertNotEqual(fp(Dialect.MYSQL, my, {**my_rows, **change}), base)
        with self.subTest(mysql="loadable functions from mysql.func when performance_schema is unreadable"):
            fallback = fp(Dialect.MYSQL, my, my_rows, fail=("user_defined_functions",))
            self.assertNotEqual(fp(Dialect.MYSQL, my, {**my_rows, "mysql.func": [("u", 0, 1)]},
                                   fail=("user_defined_functions",)), fallback)
        with self.subTest(mysql="unreadable catalog"):
            self.assertNotEqual(fp(Dialect.MYSQL, my, my_rows, fail=("ROUTINES",)), base)
        with self.subTest(mysql="string literal"):
            lit = "SELECT id, CONCAT(v, '  x') AS c FROM t"
            self.assertNotEqual(fp(Dialect.MYSQL, lit, my_rows), fp(Dialect.MYSQL, lit.replace("'  x'", "' x'"), my_rows))
            self.assertEqual(fp(Dialect.MYSQL, lit, my_rows), fp(Dialect.MYSQL, lit.replace(", ", ",   "), my_rows))

        pg_rows = {"pg_proc": [("public", "f", "x integer", "bigint", "f")],
                   "pg_type": [("public", "d", "numeric(10,2)", 0)],
                   "pg_operator": [("public", "+", "money2", "money2", "money2")],
                   "pg_cast": [("money2", "numeric", "-", "e")]}
        pg = "SELECT id, f(v) AS a, v::d + 1 AS b FROM t"
        base = fp(Dialect.POSTGRES, pg, pg_rows)
        for label, change in (
            ("function", {"pg_proc": [("public", "f", "x integer", "numeric", "f")]}),
            ("domain base type", {"pg_type": [("public", "d", "numeric(12,4)", 0)]}),
            ("user operator", {"pg_operator": [("public", "+", "money2", "money2", "numeric")]}),
            ("user cast", {"pg_cast": [("money2", "numeric", "public.m2n(money2)", "i")]}),
        ):
            with self.subTest(postgres=label):
                self.assertNotEqual(fp(Dialect.POSTGRES, pg, {**pg_rows, **change}), base)
        with self.subTest(postgres="no operator or cast: those catalogs are not read"):
            plain = "SELECT id, v FROM t"
            self.assertEqual(fp(Dialect.POSTGRES, plain, pg_rows),
                             fp(Dialect.POSTGRES, plain, {**pg_rows, "pg_operator": [], "pg_type": []}))


class NativeExpressionResultTypesTest(unittest.TestCase):
    def test_expression_result_types_match_live_view(self) -> None:
        engines = _native_engines()
        if not engines:
            self.skipTest("set POSTGRES_DSN and/or MYSQL_DSN")
        for engine, dsn in engines:
            with self.subTest(engine=engine.value):
                self._run_engine(engine, dsn)

    def test_set_operation_arithmetic_column_types(self) -> None:
        """Aggregates over a UNION ALL derived table whose arms widen the type
        (SMALLINT vs c*5 over BIGINT, NUMERIC vs INT, UNSIGNED, YEAR; a third
        arm; an arm aliased as another arm's table): the stored columns take
        the engine's own types, so a write that only fits the wider type (or
        changes the scale) keeps MV == live view. Refusals are allowed only as
        explicit refusals; a raw error or any divergence fails."""
        engines = _native_engines()
        if not engines:
            self.skipTest("set POSTGRES_DSN and/or MYSQL_DSN")
        pairs = {
            Dialect.POSTGRES: [("smallint", "bigint", 10_000_000_000), ("numeric(10,2)", "int", 300_000_000),
                               ("int", "bigint", 10_000_000_000)],
            Dialect.MYSQL: [("SMALLINT", "BIGINT", 10_000_000_000), ("DECIMAL(10,2)", "INT", 300_000_000),
                            ("INT UNSIGNED", "BIGINT", 10_000_000_000), ("YEAR", "INT", 300_000_000)],
        }
        for engine, dsn in engines:
            with self.subTest(engine=engine.value):
                self._run_set_operation_types(engine, dsn, pairs[engine])

    def _run_set_operation_types(self, engine: Dialect, dsn: str, pairs: Sequence[Tuple[str, str, int]]) -> None:
        conn = _connect(engine, dsn)
        cur = conn.cursor()
        mariadb = False
        if engine == Dialect.MYSQL:
            cur.execute("SELECT VERSION()")
            row = cur.fetchone()
            mariadb = row is not None and "mariadb" in str(row[0]).lower()
        manager = MaterializedViewManager(conn, dialect=engine)
        accept = ["MYSQL_NO_TRUNCATE_TRIGGER"] if engine == Dialect.MYSQL else []
        failures: List[str] = []
        refused: List[str] = []
        created: List[Tuple[str, str]] = []
        try:
            for p_i, (ta, tb, big) in enumerate(pairs):
                tag = uuid.uuid4().hex[:6]
                a, b = f"sa{p_i}_{tag}", f"sb{p_i}_{tag}"
                cur.execute(f"CREATE TABLE {a} (id INT PRIMARY KEY, k INT, c {ta})")
                cur.execute(f"CREATE TABLE {b} (id INT PRIMARY KEY, k INT, c {tb})")
                a_val = 1999 if ta.upper() == "YEAR" else 7
                cur.execute(f"INSERT INTO {a} VALUES (1, 1, {a_val}), (2, 2, NULL)")
                cur.execute(f"INSERT INTO {b} VALUES (1, 1, 3)")
                conn.commit()
                created.append(("TABLE", a))
                created.append(("TABLE", b))
                arms = {
                    "two": f"SELECT k, c AS x FROM {a} UNION ALL SELECT k, c * 5 FROM {b}",
                    "three": f"SELECT k, c AS x FROM {a} UNION ALL SELECT k, c * 5 FROM {b} UNION ALL SELECT k, c FROM {a}",
                    "alias": f"SELECT k, c AS x FROM {a} UNION ALL SELECT a.k, a.c * 5 FROM {b} AS a",
                }
                views: List[Tuple[str, str, str]] = []
                shapes = [(arm, agg) for arm in arms for agg in ("MIN(x) AS lo, MAX(x) AS hi", "SUM(x) AS s", "AVG(x) AS av")]
                for i, (arm_name, agg) in enumerate(shapes):
                    body = arms[arm_name]
                    select = f"SELECT k, {agg} FROM ({body}) u GROUP BY k"
                    live, mv = f"lso{p_i}_{i}_{tag}", f"mso{p_i}_{i}_{tag}"
                    label = f"{ta}/{tb} {arm_name} {agg.split('(')[0]}"
                    cur.execute(f"CREATE VIEW {live} AS {select}")
                    conn.commit()
                    created.insert(0, ("VIEW", live))
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        try:
                            manager.register_view(f"CREATE VIEW {mv} AS {select};", accept_limitations=accept)
                            conn.commit()
                        except (UnsupportedMaterializedViewError, EngineLimitationError) as exc:
                            conn.rollback()
                            refused.append(f"{label}: {str(exc).splitlines()[0][:120]}")
                            continue
                        except Exception as exc:
                            conn.rollback()
                            failures.append(f"{label}: registration failed with {type(exc).__name__}: {exc}")
                            continue
                    views.append((label, mv, live))
                steps = [
                    ("initial", None),
                    ("insert wide", f"INSERT INTO {b} VALUES (2, 2, {big})"),
                    ("update", f"UPDATE {b} SET c = c - 1 WHERE id = 2"),
                    ("delete", f"DELETE FROM {a} WHERE id = 1"),
                ]
                for step, dml in steps:
                    if dml is not None:
                        try:
                            cur.execute(dml)
                            conn.commit()
                        except Exception as exc:
                            conn.rollback()
                            failures.append(f"{ta}/{tb} {step}: base write failed with {type(exc).__name__}: {exc}")
                            continue
                    for label, mv, live in views:
                        rows = []
                        for q in (f"SELECT * FROM {mv}", f"SELECT * FROM {live}"):
                            cur.execute(q)
                            rows.append(sorted((tuple(_exact(x) for x in r) for r in cur.fetchall()), key=repr))
                        if rows[0] != rows[1]:
                            failures.append(f"{label} {step}: rows {rows[0]} != live {rows[1]}")
                        mv_cat = _catalog(engine, cur, mv, mariadb)
                        live_cat = _catalog(engine, cur, live, mariadb)
                        conn.commit()
                        if mv_cat != live_cat and not _catalog_quirk(engine, mv_cat, live_cat):
                            failures.append(f"{label} {step}: catalog {mv_cat} != live {live_cat}")
                for label, mv, _ in views:
                    manager.drop_view(mv)
                    conn.commit()
        finally:
            conn.rollback()
            for kind, name in created:
                try:
                    cur.execute(f"DROP {kind} IF EXISTS {name}")
                    conn.commit()
                except Exception:
                    conn.rollback()
            conn.close()
        if refused:
            print(f"[{engine.value}] explicitly refused: " + "; ".join(refused))
        self.assertEqual(failures, [], "\n".join(failures))

    def test_query_the_server_cannot_run_whole_is_typed_per_column(self) -> None:
        """TOTAL is matview-portable but not a MySQL/PostgreSQL function: the
        other output columns still take the engine's own types (probed one
        column at a time), compared with a live view of those columns."""
        engines = _native_engines()
        if not engines:
            self.skipTest("set POSTGRES_DSN and/or MYSQL_DSN")
        for engine, dsn in engines:
            with self.subTest(engine=engine.value):
                conn = _connect(engine, dsn)
                cur = conn.cursor()
                mariadb = False
                if engine == Dialect.MYSQL:
                    cur.execute("SELECT VERSION()")
                    row = cur.fetchone()
                    mariadb = row is not None and "mariadb" in str(row[0]).lower()
                tag = uuid.uuid4().hex[:8]
                t, mv, live = f"tp_{tag}", f"mvp_{tag}", f"lvp_{tag}"
                text_t = "varchar(7)" if engine == Dialect.POSTGRES else "VARCHAR(7)"
                cur.execute(f"CREATE TABLE {t} (id INT PRIMARY KEY, g INT, h {text_t}, v INT)")
                cur.execute(f"INSERT INTO {t} VALUES (1, 1, 'abcdefg', 2), (2, 1, NULL, 3), (3, 2, 'xy', 4)")
                conn.commit()
                cols = f"g, LEFT(h, 3) AS l, COUNT(*) AS n FROM {t} GROUP BY g, LEFT(h, 3)"
                cur.execute(f"CREATE VIEW {live} AS SELECT {cols}")
                conn.commit()
                manager = MaterializedViewManager(conn, dialect=engine)
                accept = ["FLOAT_REASSOCIATION_ALLOWED"] + (["MYSQL_NO_TRUNCATE_TRIGGER"] if engine == Dialect.MYSQL else [])
                try:
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        manager.register_view(
                            f"CREATE VIEW {mv} AS SELECT g, LEFT(h, 3) AS l, COUNT(*) AS n, TOTAL(v) AS tv "
                            f"FROM {t} GROUP BY g, LEFT(h, 3);",
                            accept_limitations=accept,
                            ignore_limitations=True,
                        )
                    conn.commit()
                    self.assertEqual(_catalog(engine, cur, mv, mariadb)[:3], _catalog(engine, cur, live, mariadb))
                    conn.commit()
                finally:
                    conn.rollback()
                    try:
                        manager.drop_view(mv)
                    except Exception:
                        conn.rollback()
                    cur.execute(f"DROP VIEW IF EXISTS {live}")
                    cur.execute(f"DROP TABLE IF EXISTS {t}")
                    conn.commit()
                    conn.close()

    def _run_engine(self, engine: Dialect, dsn: str) -> None:
        conn = _connect(engine, dsn)
        cur = conn.cursor()
        mariadb = False
        server_version: Tuple[int, ...] = ()
        if engine == Dialect.MYSQL:
            cur.execute("SELECT VERSION()")
            version_row = cur.fetchone()
            mariadb = version_row is not None and "mariadb" in str(version_row[0]).lower()
            if version_row is not None:
                server_version = tuple(int(x) for x in str(version_row[0]).split("-", 1)[0].split(".")[:2])
        tag = uuid.uuid4().hex[:8]
        schema = f"rx_{tag}"
        ddl, rows, dml, exprs = (
            (_PG_DDL, _PG_ROWS, _PG_DML, _PG_EXPRS) if engine == Dialect.POSTGRES
            else (_MY_DDL, _MY_ROWS, _MY_DML, _MY_EXPRS)
        )
        accept = ["MYSQL_NO_TRUNCATE_TRIGGER"] if engine == Dialect.MYSQL else []
        failures: List[str] = []
        refused: Dict[str, str] = {}
        # (expr, shape, mv, live, select, catalog types of mv and live): the
        # catalog types are fixed by the DDL, so they are read once.
        pairs: List[Tuple[str, str, str, str, str, Tuple[Any, Any]]] = []
        tables: List[str] = []
        lives: List[str] = []
        if engine == Dialect.POSTGRES:
            cur.execute(f'CREATE SCHEMA "{schema}"')
            cur.execute(f'SET search_path TO "{schema}"')
            conn.commit()
        manager = MaterializedViewManager(conn, dialect=engine)
        try:
            candidates = [
                (e, shape, tmpl) for e in exprs for shape, tmpl in _SHAPES if shape not in ("max", "bare") or e in _MAX_EXPRS
            ]
            for i, (expr, shape, tmpl) in enumerate(candidates):
                if i % _VIEWS_PER_TABLE == 0:
                    t = f"t{len(tables)}_{tag}"
                    tables.append(t)
                    cur.execute(ddl.format(t=t))
                    for r in rows:
                        cur.execute(f"INSERT INTO {t} VALUES {r.format(L=LONG)}")
                    conn.commit()
                t = tables[-1]
                select = tmpl.format(e=expr, t=t)
                live, mv = f"lv{i}_{tag}", f"mv{i}_{tag}"
                try:
                    cur.execute(f"CREATE VIEW {live} AS {select}")
                    conn.commit()
                    lives.append(live)
                except Exception:
                    conn.rollback()  # not a valid view on this engine/version
                    continue
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    try:
                        manager.register_view(f"CREATE VIEW {mv} AS {select};", accept_limitations=accept)
                        conn.commit()
                    except (UnsupportedMaterializedViewError, EngineLimitationError) as exc:
                        conn.rollback()
                        refused[f"{shape} {expr}"] = str(exc).splitlines()[0][:160]
                        continue
                    except Exception as exc:  # a raw driver error is a defect, not a refusal
                        conn.rollback()
                        if (
                            engine == Dialect.MYSQL
                            and not mariadb
                            and server_version >= (9, 7)
                            and f"{shape} {expr}" == "max DATE(dt)"
                            and "1292" in str(exc)
                        ):
                            # MySQL 9.7 server defect (TODO.md "MySQL 9.7 INSERT ... SELECT
                            # MAX(DATE(x))"): the population INSERT ... SELECT raises
                            # "Incorrect date value '0000-00-00'" for a group whose MAX is
                            # NULL; the registration fails and installs nothing.
                            continue
                        failures.append(f"{shape} {expr}: registration failed with {type(exc).__name__}: {exc}")
                        continue
                mv_cat = _catalog(engine, cur, mv, mariadb)
                live_cat = _catalog(engine, cur, live, mariadb)
                conn.commit()
                if mv_cat != live_cat and not _catalog_quirk(engine, mv_cat, live_cat):
                    failures.append(f"{shape} {expr}: catalog {mv_cat} != live {live_cat}")
                pairs.append((expr, shape, mv, live, select, (mv_cat, live_cat)))

            for expr in sorted(_MUST_REGISTER[engine]):
                for shape, _ in _SHAPES:
                    if f"{shape} {expr}" in refused and shape != "max":
                        failures.append(f"{shape} {expr}: refused ({refused[f'{shape} {expr}']})")

            def check(step: str) -> None:
                for expr, shape, mv, live, _, cats in pairs:
                    cur.execute(f"SELECT * FROM {mv}")
                    a = sorted((tuple(_exact(x) for x in r) for r in cur.fetchall()), key=repr)
                    da = _description(cur)
                    cur.execute(f"SELECT * FROM {live}")
                    b = sorted((tuple(_exact(x) for x in r) for r in cur.fetchall()), key=repr)
                    db = _description(cur)
                    conn.commit()
                    if a != b:
                        failures.append(f"{step} {shape} {expr}: rows {a} != live {b}")
                        continue
                    meta = _wire_mismatches(engine, da, db, *cats)
                    if meta:
                        failures.append(f"{step} {shape} {expr}: {meta}")

            check("initial")
            for k, stmt in enumerate(dml):
                for t in tables:
                    try:
                        cur.execute(stmt.format(t=t, L=LONG))
                        conn.commit()
                    except Exception as exc:  # maintenance rejecting a valid write is a defect
                        conn.rollback()
                        failures.append(f"dml{k} on {t}: {type(exc).__name__}: {exc}")
                check(f"dml{k}")
        finally:
            conn.rollback()
            try:
                if engine == Dialect.POSTGRES:
                    cur.execute(f'DROP SCHEMA "{schema}" CASCADE')
                else:
                    for _, _, mv, _, _, _ in pairs:
                        manager.drop_view(mv)
                    for live in lives:
                        cur.execute(f"DROP VIEW IF EXISTS {live}")
                    for t in tables:
                        cur.execute(f"DROP TABLE IF EXISTS {t}")
                conn.commit()
            finally:
                conn.close()
        if os.environ.get("MATVIEW_SWEEP_VERBOSE"):
            print(f"{engine.value}: {len(pairs)} views compared, {len(refused)} refused: {sorted(refused)}")
        self.assertEqual(failures, [], f"{len(failures)} divergences from the live view:\n" + "\n".join(failures))



def _rows(cur: Any, sql: str) -> List[Tuple[Any, ...]]:
    cur.execute(sql)
    return sorted((tuple(_exact(x) for x in r) for r in cur.fetchall()), key=repr)


class ReviewFindingsTest(unittest.TestCase):
    """Native regressions of the 2026-12-04 review of the engine-typed columns:
    keys longer than the MySQL __mv_pk column, recompiles that must see a
    changed function return type or base column, mysql-connector signedness
    (offline in StoredResultTypesTest), MariaDB SAVEPOINT after the probe,
    session-dependent GROUP_CONCAT typing, BIT group keys, and the TIMESTAMP
    MIN/MAX statement over a UNION ALL derived table. MV == live view after
    every write; an explicit refusal is allowed, a raw error is not."""

    def _engines(self, *wanted: Dialect) -> List[Tuple[Dialect, str]]:
        engines = [(e, d) for e, d in _native_engines() if e in wanted]
        if not engines:
            self.skipTest("set " + " and/or ".join(f"{e.value.upper()}_DSN" for e in wanted))
        return engines

    def _fresh(self, engine: Dialect, dsn: str) -> Tuple[Any, Any, str]:
        conn = _connect(engine, dsn)
        cur = conn.cursor()
        return conn, cur, uuid.uuid4().hex[:8]

    def _drop(self, conn: Any, cur: Any, manager: Any, views: Sequence[str], objects: Sequence[str]) -> None:
        conn.rollback()
        for v in views:
            try:
                manager.drop_view(v)
                conn.commit()
            except Exception:
                conn.rollback()
        for o in objects:
            try:
                cur.execute(f"DROP {o}")
                conn.commit()
            except Exception:
                conn.rollback()
        conn.close()

    def _check(self, conn: Any, cur: Any, mv: str, select: str, step: str) -> None:
        conn.commit()
        got, want = _rows(cur, f"SELECT * FROM {mv}"), _rows(cur, select)
        conn.commit()
        self.assertEqual(got, want, f"{step}: MV != live view")

    def test_long_group_keys_are_never_truncated(self) -> None:
        """Group keys whose canonical text exceeds the __mv_pk column (many
        long character columns, JSON) neither fail writes (strict mode) nor
        merge distinct groups (registration in a non-strict session)."""
        for engine, dsn in self._engines(Dialect.MYSQL):
            cases = [
                ("9 x VARCHAR(100)", [f"c{i} VARCHAR(100) NOT NULL" for i in range(9)], "REPEAT('a', 100)", "REPEAT('a', 99)"),
                ("8 x VARCHAR(100)", [f"c{i} VARCHAR(100) NOT NULL" for i in range(8)], "REPEAT('a', 100)", "'b'"),
                ("9 x TEXT", [f"c{i} TEXT NOT NULL" for i in range(9)], "REPEAT('t', 700)", "REPEAT('t', 699)"),
                ("JSON", ["c0 JSON NOT NULL"], "JSON_ARRAY(REPEAT('j', 700), 1)", "JSON_ARRAY(REPEAT('j', 700), 2)"),
            ]
            for label, cols, same, last in cases:
                for sql_mode in ("", None):
                    with self.subTest(case=label, sql_mode=sql_mode):
                        self._run_long_key(engine, dsn, cols, same, last, sql_mode)

    def _run_long_key(
        self, engine: Dialect, dsn: str, cols: Sequence[str], same: str, last: str, sql_mode: Any
    ) -> None:
        conn, cur, tag = self._fresh(engine, dsn)
        writer = _connect(engine, dsn)
        wcur = writer.cursor()
        t, mv = f"lk_{tag}", f"mlk_{tag}"
        names = [c.split()[0] for c in cols]
        manager = MaterializedViewManager(conn, dialect=engine)
        select = f"SELECT {', '.join(names)}, COUNT(*) AS n FROM {t} GROUP BY {', '.join(names)}"
        try:
            cur.execute(f"CREATE TABLE {t} (id INT PRIMARY KEY, {', '.join(cols)})")
            conn.commit()
            if sql_mode is not None:
                cur.execute(f"SET SESSION sql_mode = '{sql_mode}'")
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                try:
                    manager.register_view(f"CREATE VIEW {mv} AS {select};", accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"])
                except (UnsupportedMaterializedViewError, EngineLimitationError):
                    conn.rollback()
                    return
            conn.commit()
            values = [same] * (len(names) - 1)
            for step, dml in [
                ("insert", f"INSERT INTO {t} VALUES (1, {', '.join(values + [same])}), (2, {', '.join(values + [last])})"),
                ("insert same", f"INSERT INTO {t} VALUES (3, {', '.join(values + [last])})"),
                ("update", f"UPDATE {t} SET {names[-1]} = {same} WHERE id = 3"),
                ("delete", f"DELETE FROM {t} WHERE id = 1"),
            ]:
                wcur.execute(dml)
                writer.commit()
                self._check(conn, cur, mv, select, step)
        finally:
            writer.close()
            self._drop(conn, cur, manager, [mv], [f"TABLE IF EXISTS {t}"])

    def test_recompile_sees_changed_result_types(self) -> None:
        """A function whose return type widens, or a base column altered,
        after registration: the drift check reports it and the diff of the
        unchanged definition plans the new type (not the registered one). On
        a MySQL/MariaDB autocommit-off connection the diff cannot read the new
        types and refuses with the remedy (an autocommit connection), which
        is then applied."""
        for engine, dsn in self._engines(Dialect.POSTGRES, Dialect.MYSQL):
            with self.subTest(engine=engine.value):
                conn, cur, tag = self._fresh(engine, dsn)
                t, f, mv = f"rc_{tag}", f"rcf_{tag}", f"mrc_{tag}"
                manager = MaterializedViewManager(conn, dialect=engine)
                diff_conn = _mysql_connect(dsn, True) if engine == Dialect.MYSQL else conn
                differ = MaterializedViewManager(diff_conn, dialect=engine)

                def changed_diff(widened: str) -> None:
                    if engine == Dialect.MYSQL:
                        with self.assertRaises(TransactionOwnershipError) as cm:
                            manager.diff_view(view)
                        self.assertIn("autocommit", str(cm.exception))
                        conn.rollback()
                    diff = differ.diff_view(view)
                    self.assertEqual(diff.status, "REPLACE")
                    self.assertTrue(
                        any(widened in d for d in diff.pending_ddls if "CREATE TABLE" in d), diff.pending_ddls
                    )
                    conn.commit()
                if engine == Dialect.POSTGRES:
                    ddl = [f"CREATE TABLE {t} (id int PRIMARY KEY, v int, h varchar(5))",
                           f"CREATE FUNCTION {f}(x int) RETURNS int IMMUTABLE LANGUAGE sql AS 'select x'"]
                    widen_fn = [f"DROP FUNCTION {f}(int) CASCADE",
                                f"CREATE FUNCTION {f}(x int) RETURNS bigint IMMUTABLE LANGUAGE sql AS 'select x::bigint'"]
                    alter = f"ALTER TABLE {t} ALTER h TYPE varchar(500)"
                    drop_fn = f"FUNCTION IF EXISTS {f}(int)"
                else:
                    ddl = [f"CREATE TABLE {t} (id INT PRIMARY KEY, v INT, h VARCHAR(5))",
                           f"CREATE FUNCTION {f}(x INT) RETURNS VARCHAR(5) DETERMINISTIC NO SQL RETURN LEFT(x, 5)"]
                    widen_fn = [f"DROP FUNCTION {f}",
                                f"CREATE FUNCTION {f}(x INT) RETURNS VARCHAR(100) DETERMINISTIC NO SQL RETURN x"]
                    alter = f"ALTER TABLE {t} MODIFY h VARCHAR(500)"
                    drop_fn = f"FUNCTION IF EXISTS {f}"
                view = f"CREATE VIEW {mv} AS SELECT id, {f}(v) AS y, h FROM {t};"
                try:
                    for d in ddl:
                        cur.execute(d)
                    conn.commit()
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        manager.register_view(view, accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"] if engine == Dialect.MYSQL else [])
                    conn.commit()
                    self.assertEqual(manager.check_schema_drift()[mv], "ok")
                    self.assertEqual(manager.diff_view(view).status, "NOOP")
                    conn.commit()
                    cur.execute(alter)
                    conn.commit()
                    self.assertEqual(manager.check_schema_drift()[mv], "drifted", "base column altered")
                    changed_diff("500")
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        if engine == Dialect.MYSQL:  # no atomic replacement there (implicit commits)
                            manager.drop_view(mv)
                            conn.commit()
                            manager.register_view(view, accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"])
                        else:
                            manager.sync_views([view])
                    conn.commit()
                    self.assertEqual(manager.check_schema_drift()[mv], "ok")
                    conn.commit()
                    for d in widen_fn:
                        cur.execute(d)
                    conn.commit()
                    self.assertEqual(manager.check_schema_drift()[mv], "drifted", "function return type widened")
                    changed_diff("100" if engine == Dialect.MYSQL else "bigint")
                finally:
                    if diff_conn is not conn:
                        diff_conn.close()
                    self._drop(conn, cur, manager, [mv], [f"TABLE IF EXISTS {t}", drop_fn])

    def test_read_operations_leave_no_metadata_lock(self) -> None:
        """A drift check or diff probes the view's query (reading its base
        tables). On a MySQL/MariaDB connection with autocommit off that opens
        a read-only transaction; the read operation must end it, or its
        metadata lock blocks DDL on the base table from other sessions. A
        caller's own write transaction is never ended."""
        for engine, dsn in self._engines(Dialect.MYSQL):
            conn, cur, tag = self._fresh(engine, dsn)
            t, mv = f"ml_{tag}", f"mml_{tag}"
            view = f"CREATE VIEW {mv} AS SELECT id, UPPER(h) AS u FROM {t};"
            manager = MaterializedViewManager(conn, dialect=engine)
            other = _connect(engine, dsn)
            ocur = other.cursor()
            reader = _connect(engine, dsn)
            try:
                cur.execute(f"CREATE TABLE {t} (id INT PRIMARY KEY, h VARCHAR(10))")
                conn.commit()
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    manager.register_view(view, accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"])
                conn.commit()
                fresh = MaterializedViewManager(reader, dialect=engine)
                self.assertEqual(fresh.check_schema_drift()[mv], "ok")
                self.assertEqual(fresh.diff_view(view).status, "NOOP")
                ocur.execute("SET SESSION lock_wait_timeout = 5")
                ocur.execute(f"ALTER TABLE {t} ADD COLUMN extra INT")  # 1205 if a lock is left
                other.commit()
                # A caller's write transaction is joined, not ended.
                rcur = reader.cursor()
                rcur.execute(f"INSERT INTO {t} (id, h) VALUES (1, 'a')")
                fresh.check_schema_drift()
                reader.rollback()
                rcur.execute(f"SELECT COUNT(*) FROM {t}")
                self.assertEqual(rcur.fetchone(), (0,), "the caller's insert was committed by the read operation")
            finally:
                reader.close()
                other.close()
                self._drop(conn, cur, manager, [mv], [f"TABLE IF EXISTS {t}"])

    def test_sync_unchanged_view_calling_string_function(self) -> None:
        """sync_views of an installed, unchanged view over a string-returning
        stored function (MariaDB: the probe must not leave the transaction
        unable to take a SAVEPOINT). Then, on the same autocommit-off
        connection, sync_views creating a new such view and, after the
        function's return type widens, drifted and recreated (the probe runs
        right before the operation's own DDL)."""
        for engine, dsn in self._engines(Dialect.MYSQL):
            conn, cur, tag = self._fresh(engine, dsn)
            t, f, mv, mv2 = f"sf_{tag}", f"sff_{tag}", f"msf_{tag}", f"msg_{tag}"
            manager = MaterializedViewManager(conn, dialect=engine)
            view = f"CREATE VIEW {mv} AS SELECT id, {f}(v) AS y FROM {t};"
            view2 = f"CREATE VIEW {mv2} AS SELECT v, COUNT(*) AS n, MAX({f}(v)) AS y FROM {t} GROUP BY v;"
            try:
                cur.execute(f"CREATE TABLE {t} (id INT PRIMARY KEY, v VARCHAR(100))")
                cur.execute(f"CREATE FUNCTION {f}(x VARCHAR(100)) RETURNS VARCHAR(5) DETERMINISTIC NO SQL RETURN LEFT(x, 5)")
                conn.commit()
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    manager.register_view(view, accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"])
                    conn.commit()
                    for _ in range(2):
                        manager.sync_views([view])
                        conn.commit()
                self.assertEqual(manager.diff_view(view).status, "NOOP")
                conn.commit()
                cur.execute(f"INSERT INTO {t} VALUES (1, 'abcdefgh')")
                self._check(conn, cur, mv, f"SELECT id, {f}(v) AS y FROM {t}", "insert")
                conn.commit()
                self.assertFalse(conn.get_autocommit())
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    self.assertEqual(
                        manager.sync_views([view, view2], accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"]),
                        {mv: "unchanged", mv2: "created"},
                    )
                conn.commit()
                cur.execute(f"DROP FUNCTION {f}")
                cur.execute(f"CREATE FUNCTION {f}(x VARCHAR(100)) RETURNS VARCHAR(50) DETERMINISTIC NO SQL RETURN x")
                conn.commit()
                drift = manager.check_schema_drift()
                self.assertEqual((drift[mv], drift[mv2]), ("drifted", "drifted"))
                conn.commit()
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    # No atomic replacement on MySQL/MariaDB (implicit commits).
                    for name in (mv, mv2):
                        manager.drop_view(name)
                        conn.commit()
                    self.assertEqual(
                        manager.sync_views([view, view2], accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"]),
                        {mv: "created", mv2: "created"},
                    )
                conn.commit()
                cur.execute(f"INSERT INTO {t} VALUES (2, 'abcdefghijklmnopqrstuvwxyz')")
                self._check(conn, cur, mv, f"SELECT id, {f}(v) AS y FROM {t}", "widened insert")
                self._check(conn, cur, mv2, f"SELECT v, COUNT(*) AS n, MAX({f}(v)) AS y FROM {t} GROUP BY v", "widened insert")
            finally:
                self._drop(conn, cur, manager, [mv, mv2], [f"TABLE IF EXISTS {t}", f"FUNCTION IF EXISTS {f}"])

    def test_session_dependent_result_type_uses_new_session_default(self) -> None:
        """GROUP_CONCAT's type depends on group_concat_max_len: a view
        registered in a session with a small value is typed as a new session
        (the writers) sees it, so their longer results are stored whole."""
        for engine, dsn in self._engines(Dialect.MYSQL):
            conn, cur, tag = self._fresh(engine, dsn)
            writer = _connect(engine, dsn)
            wcur = writer.cursor()
            t, mv, live = f"gc_{tag}", f"mgc_{tag}", f"lgc_{tag}"
            manager = MaterializedViewManager(conn, dialect=engine)
            select = f"SELECT g, GROUP_CONCAT(h ORDER BY id SEPARATOR ',') AS gc, COUNT(*) AS n FROM {t} GROUP BY g"
            mariadb = False
            try:
                cur.execute("SELECT VERSION()")
                row = cur.fetchone()
                mariadb = row is not None and "mariadb" in str(row[0]).lower()
                cur.execute(f"CREATE TABLE {t} (id INT PRIMARY KEY, g INT, h VARCHAR(100))")
                conn.commit()
                cur.execute("SET SESSION group_concat_max_len = 100")
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    manager.register_view(f"CREATE VIEW {mv} AS {select};", accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"])
                conn.commit()
                cur.execute("SELECT @@SESSION.group_concat_max_len")
                self.assertEqual(cur.fetchone(), (100,), "the probe restores the session value")
                wcur.execute(f"CREATE VIEW {live} AS {select}")
                for i in range(1, 5):
                    wcur.execute(f"INSERT INTO {t} VALUES ({i}, 1, REPEAT('x', 90))")
                writer.commit()
                got, want = _rows(wcur, f"SELECT * FROM {mv}"), _rows(wcur, f"SELECT * FROM {live}")
                self.assertEqual(got, want)
                self.assertEqual(_catalog(engine, wcur, mv, mariadb), _catalog(engine, wcur, live, mariadb))
                writer.commit()
            finally:
                writer.close()
                self._drop(conn, cur, manager, [mv], [f"VIEW IF EXISTS {live}", f"TABLE IF EXISTS {t}"])

    def test_bit_key_and_timestamp_extrema_over_union(self) -> None:
        """A BIT group key (the character cast of its bytes is not one text per
        value) and MIN/MAX of a TIMESTAMP over a UNION ALL derived table (the
        full-refresh statement once lost a letter of SELECT)."""
        for engine, dsn in self._engines(Dialect.MYSQL):
            conn, cur, tag = self._fresh(engine, dsn)
            t = f"bk_{tag}"
            views = {
                f"mbk_{tag}": f"SELECT b, COUNT(*) AS n FROM {t} GROUP BY b",
                f"mtu_{tag}": f"SELECT g, MAX(ts) AS m, MIN(h) AS lo FROM (SELECT g, ts, h FROM {t} "
                f"UNION ALL SELECT id, ts, h FROM {t}) u GROUP BY g",
            }
            manager = MaterializedViewManager(conn, dialect=engine)
            try:
                cur.execute(f"CREATE TABLE {t} (id INT PRIMARY KEY, g INT, b BIT(8), ts TIMESTAMP(3) NULL, h VARCHAR(20))")
                cur.execute(f"INSERT INTO {t} VALUES (1, 1, b'1010', NULL, 'a'), (2, 1, b'1', '2020-01-01', 'b'), "
                            f"(3, 2, NULL, '2021-01-01', NULL)")
                conn.commit()
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    for mv, select in views.items():
                        manager.register_view(f"CREATE VIEW {mv} AS {select};", accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"])
                        conn.commit()
                for step, dml in [
                    ("insert", f"INSERT INTO {t} VALUES (4, 2, b'11111111', '2022-02-02', 'z'), (5, 2, b'0', NULL, 'y')"),
                    ("update", f"UPDATE {t} SET g = 1, b = b'11111111' WHERE id = 3"),
                    ("delete one", f"DELETE FROM {t} WHERE id = 1"),
                    ("delete all", f"DELETE FROM {t}"),
                ]:
                    cur.execute(dml)
                    for mv, select in views.items():
                        self._check(conn, cur, mv, select, f"{mv} {step}")
            finally:
                self._drop(conn, cur, manager, list(views), [f"TABLE IF EXISTS {t}"])


def _mysql_connect(dsn: str, autocommit: bool) -> Any:
    import pymysql
    from urllib.parse import urlparse

    p = urlparse(dsn)
    return pymysql.connect(
        host=p.hostname or "127.0.0.1",
        port=p.port or 3306,
        user=p.username or "root",
        password=p.password or "",
        database=p.path.lstrip("/") or None,
        autocommit=autocommit,
    )


def _q(conn: Any, sql: str) -> Any:
    cur = conn.cursor()
    try:
        cur.execute(sql)
        return cur.fetchall() if cur.description else None
    finally:
        cur.close()


# Caller connection states (MySQL/MariaDB): autocommit, statements run before
# the operation, whether they leave a row lock / pending row / savepoint, the
# isolation level the caller's (next) transaction must have afterwards, and
# whether the caller holds a consistent-read snapshot (of {o}) that must
# survive. "hidden" states are not reported by the server status flags: only
# autocommit on with no reported transaction is provably idle.
_CALLER_STATES: Dict[str, Tuple[bool, Tuple[str, ...], bool, int, bool, Any, bool]] = {
    # name: (autocommit, pre, holds_lock, pending_rows, savepoint, isolation, snapshot)
    "ac0_hidden_trx": (
        False,
        ("SET SESSION group_concat_max_len = 100, div_precision_increment = 9",
         "SELECT n FROM {o} WHERE id = 1 FOR UPDATE", "SELECT {wr}()", "SAVEPOINT s1"),
        True, 1, True, None, False,
    ),
    "ac0_hidden_write": (False, ("SELECT n FROM {o} WHERE id = 1 FOR UPDATE", "SELECT {wr}()"), True, 1, False, None, False),
    "ac0_hidden_snapshot": (False, ("SELECT n FROM {o} WHERE id = 1",), False, 0, False, None, True),
    "ac0_savepoint_only": (False, ("SAVEPOINT s1",), False, 0, True, None, False),
    "ac0_pending_isolation": (False, ("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE",), False, 0, False, "SERIALIZABLE", False),
    "ac0_reported_trx": (
        False, ("SELECT n FROM {o} WHERE id = 1 FOR UPDATE", "INSERT INTO {l} VALUES (1)", "SAVEPOINT s1"),
        True, 1, True, None, False,
    ),
    "ac1_explicit_trx": (
        True, ("START TRANSACTION", "SELECT n FROM {o} WHERE id = 1 FOR UPDATE", "INSERT INTO {l} VALUES (1)",
               "SAVEPOINT s1"),
        True, 1, True, None, False,
    ),
    "ac1_read_only_snapshot": (
        True, ("START TRANSACTION READ ONLY, WITH CONSISTENT SNAPSHOT", "SAVEPOINT s1"), False, 0, True, None, True,
    ),
    "ac1_idle": (True, (), False, 0, False, None, False),
}


# Reads and no-ops: they reuse the stored result types and need neither a
# probe nor a transaction of their own, so they never refuse.
# Operations that read the catalog of the installed views (one calls a
# stored function, so MariaDB reads mysql.proc inside the transaction).
_READS_STORED_FUNCTION_CATALOG = frozenset({
    "check_schema_drift", "get_diagnostics", "diff_unchanged", "diff_changed", "sync_unchanged",
    "register_duplicate",
})
_NEVER_REFUSED_OPS = frozenset({
    "check_schema_drift", "get_diagnostics", "get_catalog", "fetch_schema", "planned_drop", "diff_unchanged",
})


class CliGenerateReadsEngineTypesTest(unittest.TestCase):
    """The CLI's `generate --db` connection may run the result-type probe
    (MySQL/MariaDB: autocommit on; nothing left open by version detection):
    a column only the engine can type (a user function's return type) is
    generated with that type instead of being refused."""

    def test_generate_db_types_user_function_column(self) -> None:
        import contextlib
        import io

        from matview.cli import main

        engines = _native_engines()
        if not engines:
            self.skipTest("set POSTGRES_DSN and/or MYSQL_DSN")
        for engine, dsn in engines:
            with self.subTest(engine=engine.value):
                tag = uuid.uuid4().hex[:8]
                t, fn = f"cg_{tag}", f"cgf_{tag}"
                conn = _connect(engine, dsn)
                if engine == Dialect.POSTGRES:
                    ddl = (f"CREATE TABLE {t} (id int PRIMARY KEY, v int)",
                           f"CREATE FUNCTION {fn}(x int) RETURNS bigint IMMUTABLE LANGUAGE sql AS 'select x::bigint'")
                    want, drops = "BIGINT", (f"DROP TABLE {t}", f"DROP FUNCTION {fn}")
                else:
                    ddl = (f"CREATE TABLE {t} (id INT PRIMARY KEY, v INT)",
                           f"CREATE FUNCTION {fn}(x INT) RETURNS VARCHAR(7) DETERMINISTIC NO SQL RETURN LEFT(x, 7)")
                    want, drops = "VARCHAR(7)", (f"DROP TABLE {t}", f"DROP FUNCTION {fn}")
                for s in ddl:
                    _q(conn, s)
                conn.commit()
                try:
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                        code = main([
                            "--db", dsn, "--view", f"CREATE VIEW v_{tag} AS SELECT id, {fn}(v) AS y FROM {t};",
                            *(["--accept-limitation", "MYSQL_NO_TRUNCATE_TRIGGER"] if engine == Dialect.MYSQL else []),
                        ])
                    self.assertEqual(code, 0)
                    self.assertIn(want, out.getvalue().upper())
                finally:
                    for s in drops:
                        _q(conn, s)
                    conn.commit()
                    conn.close()


class PostgresTypeInputsTest(unittest.TestCase):
    """PostgreSQL: a domain dropped and recreated with another base type
    (the backing column holds the base type) makes the view drift instead
    of keeping stored types the live view no longer returns; a probe the
    server cannot run (here a lock timeout) refuses instead of storing the
    static model's types."""

    def test_domain_change_drifts_and_failed_probe_refuses(self) -> None:
        engines = [(e, d) for e, d in _native_engines() if e == Dialect.POSTGRES]
        if not engines:
            self.skipTest("set POSTGRES_DSN")
        (_, dsn), = engines
        import psycopg2

        tag = uuid.uuid4().hex[:8]
        t, d, mv, ml = f"pd_{tag}", f"pdd_{tag}", f"pdv_{tag}", f"pdl_{tag}"
        admin = psycopg2.connect(dsn)
        admin.autocommit = True
        _q(admin, f"CREATE DOMAIN {d} AS numeric(10,2)")
        _q(admin, f"CREATE TABLE {t} (id int PRIMARY KEY, amt numeric)")
        _q(admin, f"INSERT INTO {t} VALUES (1, 1.23456)")
        m = MaterializedViewManager(admin, dialect=Dialect.POSTGRES)
        locker = psycopg2.connect(dsn)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                m.register_view(f"CREATE VIEW {mv} AS SELECT id, amt::{d} AS a FROM {t};")
            self.assertEqual(m.check_schema_drift()[mv], "ok")
            _q(admin, f"ALTER TABLE {t} ADD COLUMN z int")  # unrelated: drift comes from the domain only
            _q(admin, f"ALTER TABLE {t} DROP COLUMN z")
            _q(admin, f"DROP DOMAIN {d} CASCADE")
            _q(admin, f"CREATE DOMAIN {d} AS numeric(12,4)")
            self.assertEqual(m.check_schema_drift()[mv], "drifted")
            # A probe that cannot run is refused, never typed statically.
            locker.autocommit = False
            _q(locker, f"LOCK TABLE {t} IN ACCESS EXCLUSIVE MODE")
            _q(admin, "SET lock_timeout = '200ms'")
            with self.assertRaises(UnsupportedMaterializedViewError) as cm:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    m.register_view(f"CREATE VIEW {ml} AS SELECT id, amt * 2 AS a FROM {t};")
            self.assertIn("could not report the result types", str(cm.exception))
            locker.rollback()
            _q(admin, "RESET lock_timeout")
            self.assertNotIn(ml, m.get_catalog())
        finally:
            locker.close()
            for v in (mv, ml):
                try:
                    m.drop_view(v)
                except Exception:
                    pass
            _q(admin, f"DROP TABLE IF EXISTS {t} CASCADE")
            _q(admin, f"DROP DOMAIN IF EXISTS {d} CASCADE")
            admin.close()


class CallerTransactionPreservationTest(unittest.TestCase):
    """Property, exhaustive over (caller connection state) x (operation): a
    manager operation that is a read, a no-op or a refusal leaves the
    caller's transaction exactly as it was: pending rows uncommitted and
    still visible to the caller, row locks held, savepoints usable (and new
    ones possible: MariaDB refuses SAVEPOINT once a transaction touched a
    non-transactional table), a pending SET TRANSACTION isolation level, the
    session's type-affecting variables, and no metadata lock left on the
    views' base tables. matview never commits or rolls back a transaction it
    cannot prove it opened, and the result-type probe (temporary table,
    session variables) runs only on a provably idle autocommit connection or
    right before the operation's own DDL. Where result types must be read
    but cannot be, the operation refuses (TransactionOwnershipError) rather
    than use the static model or stale types; the remedy (an autocommit
    connection) is exercised by the ac1_idle state. Review 2026-12-04 (PR
    391, second review)."""

    def test_mysql_states_by_operations(self) -> None:
        engines = [(e, d) for e, d in _native_engines() if e == Dialect.MYSQL]
        if not engines:
            self.skipTest("set MYSQL_DSN")
        (_, dsn), = engines
        tag = uuid.uuid4().hex[:8]
        b, o, l, c, wr, fs = (f"{p}_{tag}" for p in ("ctb", "cto", "ctl", "ctc", "ctwr", "ctfs"))
        mv, mf, mc = f"mctv_{tag}", f"mctf_{tag}", f"mctc_{tag}"
        views = {
            mv: f"CREATE VIEW {mv} AS SELECT g, SUM(v) AS s, COUNT(*) AS c FROM {b} GROUP BY g;",
            mf: f"CREATE VIEW {mf} AS SELECT id, {fs}(g) AS y FROM {b};",
            mc: f"CREATE VIEW {mc} AS SELECT id, h FROM {c};",
        }
        admin = _mysql_connect(dsn, True)
        observer = _mysql_connect(dsn, True)
        setup = MaterializedViewManager(admin, dialect=Dialect.MYSQL)
        try:
            for ddl in (
                f"CREATE TABLE {b} (id INT PRIMARY KEY, g VARCHAR(10) NOT NULL, v INT NOT NULL)",
                f"INSERT INTO {b} VALUES (1, 'a', 1), (2, 'b', 2)",
                f"CREATE TABLE {o} (id INT PRIMARY KEY, n INT)",
                f"INSERT INTO {o} VALUES (1, 0)",
                f"CREATE TABLE {l} (n INT)",
                f"CREATE TABLE {c} (id INT PRIMARY KEY, h VARCHAR(5))",
                # DETERMINISTIC only so that binary logging accepts it.
                f"CREATE FUNCTION {wr}() RETURNS INT DETERMINISTIC MODIFIES SQL DATA "
                f"BEGIN INSERT INTO {l} VALUES (1); RETURN 1; END",
                f"CREATE FUNCTION {fs}(x VARCHAR(10)) RETURNS VARCHAR(5) DETERMINISTIC NO SQL RETURN LEFT(x, 5)",
            ):
                _q(admin, ddl)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                plans = {
                    name: setup.register_view(sql, accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"])
                    for name, sql in views.items()
                }
            _q(admin, f"ALTER TABLE {c} MODIFY h VARCHAR(50)")  # mc drifts: its result type changed
            new_view = f"CREATE VIEW mctn_{tag} AS SELECT g, COUNT(*) AS n FROM {b} GROUP BY g;"

            def gen(m: Any, conn: Any) -> Any:
                return generate_materialized_view(
                    conn, new_view, dialect=Dialect.MYSQL, accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"]
                ).backing_table_ddl

            def gen_many(m: Any, conn: Any) -> Any:
                (plan,) = generate_materialized_views(
                    conn, new_view, dialect=Dialect.MYSQL, accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"]
                )
                self.assertEqual(dict(plan.view_spec.native_result_types)["n"], "BIGINT")
                return plan.backing_table_ddl

            ops: Dict[str, Any] = {
                "check_schema_drift": lambda m, conn: self.assertEqual(
                    {k: v for k, v in m.check_schema_drift().items() if k in views},
                    {mv: "ok", mf: "ok", mc: "drifted"},
                ),
                "get_diagnostics": lambda m, conn: m.get_diagnostics(),
                "get_catalog": lambda m, conn: m.get_catalog(),
                "fetch_schema": lambda m, conn: m.fetch_schema(),
                "planned_drop": lambda m, conn: m.planned_drop(mv),
                "diff_unchanged": lambda m, conn: self.assertEqual(
                    [d.status for d in m.diff_views([views[mv], views[mf]]).values()], ["NOOP", "NOOP"]
                ),
                # Built-in calls only: no routine catalog read (MariaDB
                # mysql.proc), so even a new SAVEPOINT must keep working.
                "diff_builtin_only": lambda m, conn: self.assertEqual(m.diff_view(views[mv]).status, "NOOP"),
                "diff_changed": lambda m, conn:self.assertIn("50", " ".join(m.diff_view(views[mc]).pending_ddls)),
                "generate_new": gen,
                "generate_many": gen_many,
                "sync_unchanged": lambda m, conn: self.assertEqual(
                    m.sync_views([views[mv], views[mf]]), {mv: "unchanged", mf: "unchanged"}
                ),
                "sync_empty": lambda m, conn: m.sync_views([]),
                "register_duplicate": lambda m, conn: m.register_view(views[mf]),
                "register_unknown_column": lambda m, conn: m.register_view(
                    f"CREATE VIEW mctr_{tag} AS SELECT nosuch FROM {b};"
                ),
                "register_unsupported": lambda m, conn: m.register_view(
                    f"CREATE VIEW mctu_{tag} AS SELECT id, RAND() AS r FROM {b};"
                ),
                "drop_unknown": lambda m, conn: m.drop_view("nosuch"),
                "repair_unknown": lambda m, conn: m.repair_view("nosuch"),
                "backfill_complete_view": lambda m, conn: m.backfill_incrementally(plans[mv]),
            }
            for state, (autocommit, pre, holds_lock, pending, savepoint, isolation, snapshot) in _CALLER_STATES.items():
                for op_name, op in ops.items():
                    with self.subTest(state=state, op=op_name):
                        self._run_state_op(dsn, observer, state, op_name, op, autocommit, pre, holds_lock,
                                           pending, savepoint, isolation, snapshot, {"o": o, "l": l, "wr": wr}, (b, c))
        finally:
            for v in views:
                try:
                    setup.drop_view(v)
                except Exception:
                    pass
            for obj in (f"TABLE IF EXISTS {b}, {o}, {l}, {c}", f"FUNCTION IF EXISTS {wr}", f"FUNCTION IF EXISTS {fs}"):
                _q(admin, f"DROP {obj}")
            observer.close()
            admin.close()

    def test_postgres_read_only_session_role_without_temp_and_caller_transaction(self) -> None:
        """PostgreSQL: a read-only session (default_transaction_read_only) or
        a role without the TEMPORARY privilege cannot create the probe's
        temporary view. Unchanged views still check as "ok" and diff as NOOP
        (stored result types, verified by the catalog fingerprint); a view
        whose result types must be read again is refused with the remedy,
        never planned with static or stale types; applying the remedy plans
        the new type. A diff inside the caller's transaction is refused the
        same way and leaves that transaction (and its snapshot) intact."""
        engines = [(e, d) for e, d in _native_engines() if e == Dialect.POSTGRES]
        if not engines:
            self.skipTest("set POSTGRES_DSN")
        (_, dsn), = engines
        import psycopg2
        from psycopg2.extensions import make_dsn, parse_dsn

        tag = uuid.uuid4().hex[:8]
        db, role = f"mvct_{tag}", f"mvct_r_{tag}"
        root = psycopg2.connect(dsn)
        root.autocommit = True
        _q(root, f"CREATE DATABASE {db}")
        try:
            owner_dsn = make_dsn(dsn, dbname=db)
            admin = psycopg2.connect(owner_dsn)
            admin.autocommit = True
            for ddl in (
                f"REVOKE TEMPORARY ON DATABASE {db} FROM PUBLIC",
                f"CREATE ROLE {role} LOGIN PASSWORD 'pw'",
                "CREATE TABLE b (id int PRIMARY KEY, g varchar(10) NOT NULL, v int NOT NULL)",
                "INSERT INTO b VALUES (1, 'a', 1), (2, 'b', 2)",
                "CREATE TABLE c (id int PRIMARY KEY, h varchar(5))",
                "CREATE FUNCTION fs(x varchar) RETURNS varchar IMMUTABLE LANGUAGE sql AS 'select left(x, 5)'",
            ):
                _q(admin, ddl)
            views = {
                "mv": "CREATE VIEW mv AS SELECT g, SUM(v) AS s, COUNT(*) AS c FROM b GROUP BY g;",
                "mf": "CREATE VIEW mf AS SELECT id, fs(g) AS y FROM b;",
                "mc": "CREATE VIEW mc AS SELECT id, h FROM c;",
            }
            setup = MaterializedViewManager(admin, dialect=Dialect.POSTGRES)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                for sql in views.values():
                    setup.register_view(sql)
            _q(admin, "ALTER TABLE c ALTER h TYPE varchar(50)")
            _q(admin, f"GRANT USAGE, CREATE ON SCHEMA public TO {role}")
            _q(admin, f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {role}")
            parsed = parse_dsn(owner_dsn)
            role_dsn = make_dsn(owner_dsn, user=role, password="pw", host=parsed.get("host") or "127.0.0.1")
            expected = {"mv": "ok", "mf": "ok", "mc": "drifted"}
            for label, session_sql, remedy in (
                ("role without TEMPORARY", (), f"GRANT TEMPORARY ON DATABASE {db} TO {role}"),
                ("read-only session", ("SET default_transaction_read_only = on",), None),
            ):
                with self.subTest(case=label):
                    conn = psycopg2.connect(role_dsn if remedy else owner_dsn)
                    try:
                        # Built first: its catalog check (CREATE TABLE IF NOT
                        # EXISTS) is refused in a read-only transaction.
                        m = MaterializedViewManager(conn, dialect=Dialect.POSTGRES)
                        conn.rollback()
                        conn.autocommit = True
                        for s in session_sql:
                            _q(conn, s)
                        conn.autocommit = False
                        self.assertEqual(m.check_schema_drift(), expected)
                        self.assertEqual([d.status for d in m.diff_views([views["mv"], views["mf"]]).values()], ["NOOP", "NOOP"])
                        with self.assertRaises((UnsupportedMaterializedViewError, TransactionOwnershipError)) as cm:
                            m.diff_view(views["mc"])
                        self.assertIn(remedy or "default_transaction_read_only", str(cm.exception))
                        conn.rollback()
                        with self.assertRaises((UnsupportedMaterializedViewError, TransactionOwnershipError)) as cm:
                            generate_materialized_view(conn, views["mc"], dialect=Dialect.POSTGRES)
                        self.assertIn(remedy or "default_transaction_read_only", str(cm.exception))
                        conn.rollback()
                        if remedy:
                            _q(admin, remedy)
                        else:
                            conn.autocommit = True
                            _q(conn, "SET default_transaction_read_only = off")
                            conn.autocommit = False
                        diff = m.diff_view(views["mc"])
                        self.assertEqual(diff.status, "REPLACE")
                        self.assertIn("character varying(50)", " ".join(diff.pending_ddls))
                        plan = generate_materialized_view(conn, views["mc"], dialect=Dialect.POSTGRES)
                        self.assertIn("character varying(50)", plan.backing_table_ddl)
                    finally:
                        conn.close()
            # A diff inside the caller's transaction: refused, and that
            # transaction (pending row, snapshot) is untouched.
            caller = psycopg2.connect(owner_dsn)
            try:
                m = MaterializedViewManager(caller, dialect=Dialect.POSTGRES)
                caller.rollback()
                _q(caller, "INSERT INTO b VALUES (3, 'c', 3)")
                self.assertEqual([d.status for d in m.diff_views([views["mv"]]).values()], ["NOOP"])
                with self.assertRaises(TransactionOwnershipError) as cm:
                    m.diff_view(views["mc"])
                self.assertIn("commit", str(cm.exception).lower())
                self.assertEqual(_q(caller, "SELECT count(*) FROM b")[0][0], 3, "the caller's pending row")
                self.assertEqual(_q(admin, "SELECT count(*) FROM b")[0][0], 2, "committed by the diff")
                caller.rollback()
                diff = m.diff_view(views["mc"])  # remedy: outside a transaction
                self.assertIn("character varying(50)", " ".join(diff.pending_ddls))
                # A COMMIT statement leaves psycopg2 believing it is still in a
                # transaction the server ended: the catalog reads must not
                # open a SAVEPOINT there (outside a transaction block).
                caller.rollback()
                _q(caller, "SELECT 1")
                _q(caller, "COMMIT")
                self.assertEqual([d.status for d in m.diff_views([views["mv"], views["mf"]]).values()], ["NOOP", "NOOP"])
                self.assertEqual(m.check_schema_drift(), expected)
            finally:
                caller.close()
            for v in views:
                setup.drop_view(v)
            admin.close()
        finally:
            _q(root, f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
            _q(root, f"DROP ROLE IF EXISTS {role}")
            root.close()

    def _run_state_op(
        self, dsn: str, observer: Any, state: str, op_name: str, op: Any, autocommit: bool, pre: Sequence[str],
        holds_lock: bool, pending: int, savepoint: bool, isolation: Any, snapshot: bool, names: Dict[str, str],
        base_tables: Sequence[str],
    ) -> None:
        caller = _mysql_connect(dsn, autocommit)
        try:
            manager = MaterializedViewManager(caller, dialect=Dialect.MYSQL)
            caller.rollback()
            for sql in pre:
                _q(caller, sql.format(**names))
            outcome = "ok"
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    op(manager, caller)
            except TransactionOwnershipError as exc:
                # A refusal to probe (or to own the transaction) is allowed
                # only where probing is not provably permitted, and never for
                # a read or no-op that needs no new result types.
                self.assertNotEqual(state, "ac1_idle", f"{op_name} refused on an idle autocommit connection: {exc}")
                self.assertNotIn(op_name, _NEVER_REFUSED_OPS, f"{state} {op_name} refused: {exc}")
                outcome = "refused"
            except (UnsupportedMaterializedViewError, KeyError, ValueError, RuntimeError) as exc:
                if op_name not in {"register_unknown_column", "register_unsupported", "drop_unknown",
                                   "repair_unknown", "backfill_complete_view", "sync_empty"}:
                    raise AssertionError(f"{state} {op_name}: unexpected {type(exc).__name__}: {exc}") from exc
                outcome = "refused"
            ctx = f"{state} {op_name} ({outcome})"
            _q(observer, "SET SESSION innodb_lock_wait_timeout = 1, lock_wait_timeout = 1")
            # The caller's row lock is still held.
            try:
                _q(observer, f"SELECT n FROM {names['o']} WHERE id = 1 FOR UPDATE NOWAIT")
                lock_held = False
            except Exception:
                lock_held = True
            _q(observer, "ROLLBACK")
            self.assertEqual(lock_held, holds_lock, f"{ctx}: row lock")
            # Pending rows: still the caller's, not committed.
            self.assertEqual(_q(observer, f"SELECT COUNT(*) FROM {names['l']}")[0][0], 0, f"{ctx}: committed")
            # No metadata lock on the base tables (another session's DDL waits).
            try:
                _q(observer, "LOCK TABLES " + ", ".join(f"{t} WRITE" for t in base_tables))
                mdl_free = True
            except Exception:
                mdl_free = False
            finally:
                _q(observer, "UNLOCK TABLES")
            self.assertTrue(mdl_free, f"{ctx}: metadata lock left on the base tables")
            self.assertEqual(_q(caller, f"SELECT COUNT(*) FROM {names['l']}")[0][0], pending, f"{ctx}: pending rows")
            if snapshot:
                # A change committed now is invisible to the caller's snapshot
                # unless the operation ended the caller's transaction.
                _q(observer, f"UPDATE {names['o']} SET n = n + 1 WHERE id = 1")
                self.assertEqual(_q(caller, f"SELECT n FROM {names['o']} WHERE id = 1")[0][0], 0, f"{ctx}: snapshot")
            if savepoint:
                _q(caller, "ROLLBACK TO SAVEPOINT s1")
            try:
                _q(caller, "SAVEPOINT s2")
            except Exception as exc:
                # MariaDB refuses a new savepoint (1178) once the transaction
                # read a non-transactional table: here mysql.proc, which any
                # read of a view over a stored function needs (the catalog,
                # its fingerprint). Engine semantics, not a matview write;
                # master failed the operation itself with 1178 instead.
                mariadb = "mariadb" in str(_q(caller, "SELECT VERSION()")[0][0]).lower()
                if not (mariadb and getattr(exc, "args", (None,))[0] == 1178 and op_name in _READS_STORED_FUNCTION_CATALOG):
                    raise
            if pre and pre[0].startswith("SET SESSION"):
                self.assertEqual(
                    _q(caller, "SELECT @@SESSION.group_concat_max_len, @@SESSION.div_precision_increment")[0],
                    (100, 9),
                    f"{ctx}: session variables",
                )
            if isolation is not None:
                # Under SERIALIZABLE a plain read takes a shared row lock
                # (REPEATABLE READ, the default, does not).
                _q(caller, f"SELECT n FROM {names['o']} WHERE id = 1")
                try:
                    _q(observer, f"SELECT n FROM {names['o']} WHERE id = 1 FOR UPDATE NOWAIT")
                    serializable = False
                except Exception:
                    serializable = True
                _q(observer, "ROLLBACK")
                self.assertTrue(serializable, f"{ctx}: pending isolation level {isolation} lost")
        finally:
            try:
                caller.rollback()
            finally:
                caller.close()
                _q(observer, f"DELETE FROM {names['l']}")  # a wrongly committed row must not fail later cases
                _q(observer, f"UPDATE {names['o']} SET n = 0 WHERE id = 1")


if __name__ == "__main__":
    unittest.main()

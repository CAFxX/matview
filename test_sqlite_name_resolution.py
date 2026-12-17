#!/usr/bin/env python3
"""SQLite name resolution: a view must read the same names the live view reads.

SQLite resolves identifiers on its own rules, which matview must follow or refuse:

* keywords that SQLite accepts as identifiers (`offset`, `window`, `fetch`, and `true`/`false` once a column
  of that name exists) are plain column names when written unquoted;
* identifiers fold ASCII case only (`é` and `É` are two names; `Tt`, `tt` and `TT` are one);
* a double-quoted word that names no column is a string literal;
* a table-valued function (`pragma_*`) and a catalog table are reads that no write to a base table reports.

The oracle is the live SELECT on the same native SQLite connection, compared exactly (values and storage
classes), after registration and after every DML statement.
"""

from __future__ import annotations

import sqlite3
import unittest
import warnings
from typing import Any, List, Sequence, Tuple

from sqlglot.errors import SqlglotError

from matview import install_materialized_view_sqlite
from matview.engines import UnsupportedMaterializedViewError

KEYWORD_SCHEMA = (
    'CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, "false" INTEGER, "true" INTEGER, '
    '"offset" INTEGER, "window" INTEGER, "fetch" INTEGER) STRICT;'
)
KEYWORD_ROWS = ["INSERT INTO t VALUES (1, 1, 5, 6, 7, 8, 9)", "INSERT INTO t VALUES (2, 1, 15, 16, 17, 18, 19)"]
KEYWORD_DML = [
    "INSERT INTO t VALUES (3, 2, 25, 26, 27, 28, 29)",
    'UPDATE t SET "false" = 1, "true" = 100, "offset" = 3, "window" = 4, "fetch" = 5 WHERE id = 1',
    'UPDATE t SET g = 2 WHERE id = 2',
    "DELETE FROM t WHERE id = 3",
    "INSERT INTO t VALUES (4, 1, NULL, NULL, NULL, NULL, NULL)",
]
# Keywords SQLite takes as column names where a column of that name exists.
KEYWORD_VIEWS = [
    "SELECT id, false FROM t",
    "SELECT id, true FROM t",
    "SELECT id, offset FROM t",
    "SELECT id, window FROM t",
    "SELECT id, offset o FROM t",
    "SELECT id, window w FROM t",
    "SELECT offset FROM t",
    "SELECT g, MAX(true) AS m FROM t GROUP BY g",
    "SELECT g, MAX(false) AS m FROM t GROUP BY g",
    "SELECT g, MAX(offset) AS m FROM t GROUP BY g",
    "SELECT g, MAX(window) AS m FROM t GROUP BY g",
    "SELECT id FROM t WHERE offset > 6",
    "SELECT id FROM t WHERE window > 6",
    "SELECT offset, COUNT(*) AS n FROM t GROUP BY offset",
    "SELECT window, g, COUNT(*) AS n FROM t GROUP BY window, g",
    "SELECT id offset FROM t",
    "SELECT id, g window FROM t",
    "SELECT id FROM t WHERE true",
    "SELECT id FROM t WHERE false",
]

# SQLite has no FETCH clause: an unquoted `fetch` is always a column name (sqlglot reads a clause).
FETCH_VIEWS = [
    "SELECT id, fetch FROM t",
    "SELECT id, t.offset, t.window, t.fetch FROM t",
    "SELECT id, offset AS o, fetch AS f FROM t",
    "SELECT fetch FROM t",
    "SELECT g, MAX(fetch + 1) AS m FROM t GROUP BY g",
    "SELECT id FROM t WHERE fetch > 6",
    "SELECT fetch, COUNT(*) AS n FROM t GROUP BY fetch",
]


def _rows(conn: sqlite3.Connection, sql: str) -> List[Tuple[Any, ...]]:
    return sorted((tuple((type(x).__name__, x) for x in row) for row in conn.execute(sql).fetchall()), key=repr)


def _install(conn: sqlite3.Connection, schema: str, select: str) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        install_materialized_view_sqlite(conn, f"CREATE VIEW v AS {select};", schema_sql=schema)


def _connect(schema: str, rows: Sequence[str]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(schema)
    for stmt in rows:
        conn.execute(stmt)
    conn.commit()
    return conn


def assert_exact_through_dml(
    case: unittest.TestCase, schema: str, rows: Sequence[str], select: str, dml: Sequence[str]
) -> None:
    """The view registers, and equals the live SELECT after registration and after every statement."""
    conn = _connect(schema, rows)
    step = "registration"
    try:
        _install(conn, schema, select)
        case.assertEqual(_rows(conn, "SELECT * FROM v"), _rows(conn, select), f"{select}: after registration")
        for stmt in dml:
            step = stmt
            conn.execute(stmt)
            conn.commit()
            case.assertEqual(_rows(conn, "SELECT * FROM v"), _rows(conn, select), f"{select}: after {stmt}")
    except (UnsupportedMaterializedViewError, ValueError, sqlite3.Error, SqlglotError) as exc:
        case.fail(f"{select}: {step} failed: {type(exc).__name__}: {exc}")
    finally:
        conn.close()


class KeywordColumnTests(unittest.TestCase):
    def test_keywords_that_sqlite_reads_as_column_names_match_the_live_view(self) -> None:
        for select in KEYWORD_VIEWS:
            with self.subTest(select=select):
                assert_exact_through_dml(self, KEYWORD_SCHEMA, KEYWORD_ROWS, select, KEYWORD_DML)

    def test_unquoted_fetch_is_a_column_name(self) -> None:
        for select in FETCH_VIEWS:
            with self.subTest(select=select):
                assert_exact_through_dml(self, KEYWORD_SCHEMA, KEYWORD_ROWS, select, KEYWORD_DML)

    def test_a_keyword_column_in_the_schema_is_read_unquoted(self) -> None:
        schema = "CREATE TABLE k (id INTEGER PRIMARY KEY, fetch INTEGER, offset INTEGER, window INTEGER) STRICT;"
        for select in ("SELECT id, fetch, offset, window FROM k", "SELECT fetch, SUM(offset) AS s FROM k GROUP BY fetch"):
            with self.subTest(select=select):
                assert_exact_through_dml(
                    self, schema, ["INSERT INTO k VALUES (1, 1, 2, 3)"], select,
                    ["INSERT INTO k VALUES (2, 1, 5, 6)", "UPDATE k SET offset = 9 WHERE id = 1", "DELETE FROM k WHERE id = 2"],
                )


if __name__ == "__main__":
    unittest.main()

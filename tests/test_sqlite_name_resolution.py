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
    # An alias that is a keyword, with more columns after it, and a keyword in operators sqlglot reads only as
    # an operand-start (the keyword is judged by what follows it, so none of these loses a column or a filter).
    "SELECT id, g window, g + 1 x FROM t",
    "SELECT id, g offset, g + 1 x FROM t",
    "SELECT id, g + 1 offset, g + 2 x FROM t",
    "SELECT id, g + 1 window, g + 2 x FROM t",
    "SELECT id, offset x, window y FROM t",
    "SELECT id FROM t WHERE g & window > 0",
    "SELECT id FROM t WHERE window & 8 = 8",
    "SELECT id FROM t WHERE g | offset > 8",
    "SELECT id FROM t WHERE offset | 1 > 8",
    "SELECT id FROM t WHERE offset || 'x' = '7x'",
    "SELECT id FROM t WHERE offset IS NOT g",
    "SELECT id FROM t WHERE g IS offset",
    "SELECT id FROM t WHERE window - 1 > 7",
    "SELECT id FROM t WHERE g < offset AND window > 7 OR fetch IS NULL",
    "SELECT g, COUNT(*) AS n FROM t WHERE window > 1 GROUP BY g HAVING MAX(g) < MAX(offset)",
    "SELECT id, offset FROM t ORDER BY window, id LIMIT 3 OFFSET 0",
    # After a LIMIT the keyword is the OFFSET clause whatever the count is (it was read as a name and quoted).
    "SELECT id, g FROM t ORDER BY id LIMIT 2 OFFSET '1'",
    "SELECT id, g FROM t ORDER BY id LIMIT 2 OFFSET 0x1",
    "SELECT id, g FROM t ORDER BY id LIMIT 2 OFFSET ~-2",
    "SELECT id, g FROM t ORDER BY id LIMIT 2 OFFSET NOT 0",
    "SELECT id, g FROM t ORDER BY id LIMIT 2 OFFSET CASE WHEN 1 THEN 1 ELSE 0 END",
    "SELECT id, g FROM t ORDER BY id LIMIT '2' OFFSET -1",
    "SELECT id, g FROM t ORDER BY id LIMIT 0x2 OFFSET -1",
    "SELECT id, g FROM t ORDER BY id LIMIT CASE WHEN 1 THEN 2 ELSE 3 END OFFSET -1",
    "SELECT id, g FROM t ORDER BY id LIMIT 2 OFFSET abs(-1)",
    # A LIMIT that is closed before the keyword leaves it a column name.
    "SELECT id, (SELECT MAX(g) FROM t LIMIT 1) offset FROM t",
    "SELECT id FROM t WHERE id IN (SELECT id FROM t ORDER BY id LIMIT 2 OFFSET 1) AND offset > 1",
    "SELECT s.id, offset FROM (SELECT id FROM t ORDER BY id LIMIT 3) s JOIN t USING (id)",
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


CASE_SCHEMA = (
    "CREATE TABLE Tt (Id INTEGER PRIMARY KEY, G INTEGER, V INTEGER) STRICT;"
    "CREATE TABLE UU (id INTEGER PRIMARY KEY, tid INTEGER, W INTEGER) STRICT;"
)
CASE_ROWS = ["INSERT INTO Tt VALUES (1, 1, 10)", "INSERT INTO UU VALUES (1, 1, 5)"]
CASE_DML = [
    "INSERT INTO Tt VALUES (2, 1, 20)",
    "INSERT INTO uu VALUES (2, 2, 7)",
    "UPDATE TT SET v = 11, g = 2 WHERE id = 1",
    "UPDATE Uu SET w = 8 WHERE id = 1",
    "DELETE FROM tT WHERE id = 2",
    "DELETE FROM UU",
    "INSERT INTO tt VALUES (3, 3, 30)",
]
# SQLite folds ASCII case in table and column names: every spelling names the same object.
CASE_VIEWS = [
    "SELECT id, v FROM Tt",
    "SELECT id, v FROM tt",
    "SELECT id, v FROM tT",
    "SELECT ID, V FROM TT",
    "SELECT g, SUM(v) AS s, COUNT(*) AS n FROM tt GROUP BY g",
    "SELECT G, MAX(V) AS m FROM Tt GROUP BY G",
    "SELECT tt.id, uu.w FROM tt JOIN uu ON uu.tid = tt.id",
    "SELECT a.id, b.W FROM TT a JOIN Uu b ON b.TID = a.ID",
    "SELECT t.g, COUNT(*) AS n FROM main.tt t GROUP BY t.g",
]


class AsciiCaseTests(unittest.TestCase):
    def test_every_ascii_spelling_of_a_table_or_column_registers_and_matches_the_live_view(self) -> None:
        for select in CASE_VIEWS:
            with self.subTest(select=select):
                assert_exact_through_dml(self, CASE_SCHEMA, CASE_ROWS, select, CASE_DML)


# SQLite folds ASCII case only: `é` and `É` are two columns, `"äb"` and `"ÄB"` two tables.
UNICODE_SCHEMA = (
    'CREATE TABLE t (id INTEGER PRIMARY KEY, "é" INTEGER, "É" INTEGER, g INTEGER) STRICT;'
    'CREATE TABLE "äb" (id INTEGER PRIMARY KEY, v INTEGER) STRICT;'
    'CREATE TABLE "ÄB" (id INTEGER PRIMARY KEY, v INTEGER) STRICT;'
)
UNICODE_ROWS = ['INSERT INTO t VALUES (1, 1, 10, 1)', 'INSERT INTO "äb" VALUES (1, 1)', 'INSERT INTO "ÄB" VALUES (1, 100)']
UNICODE_DML = [
    'INSERT INTO t VALUES (2, 2, 20, 1)',
    'UPDATE t SET "é" = 5, "É" = 50 WHERE id = 1',
    'INSERT INTO "äb" VALUES (2, 2)',
    'INSERT INTO "ÄB" VALUES (2, 200)',
    'UPDATE "ÄB" SET v = 7 WHERE id = 1',
    'DELETE FROM "äb" WHERE id = 1',
    'DELETE FROM t WHERE id = 2',
]
UNICODE_VIEWS = [
    'SELECT SUM("é") AS s FROM t',
    'SELECT SUM("É") AS s FROM t',
    'SELECT g, SUM("é") AS s, MAX("É") AS m FROM t GROUP BY g',
    'SELECT id, "é", "É" FROM t',
    'SELECT * FROM t',
    'SELECT t.* FROM t',
    'SELECT id, v FROM "äb"',
    'SELECT id, v FROM "ÄB"',
    'SELECT COUNT(*) AS n, SUM(v) AS s FROM "äb"',
    'SELECT a.id, a.v, b.v AS w FROM "äb" a JOIN "ÄB" b ON a.id = b.id',
]


class NonAsciiCaseTests(unittest.TestCase):
    """matview matches names with `str.lower()`, which merges `é` and `É`. Such a view is refused with its
    remedy (the live view would read the other column), and registers once the remedy is applied."""

    def _refusal(self, select: str) -> str:
        conn = _connect(UNICODE_SCHEMA, UNICODE_ROWS)
        try:
            with self.assertRaises(UnsupportedMaterializedViewError, msg=select) as caught:
                _install(conn, UNICODE_SCHEMA, select)
            leftovers = [
                name for (name,) in conn.execute("SELECT name FROM sqlite_schema WHERE name LIKE '%matview%' OR name = 'v'")
                if "matview_catalog" not in name
            ]
            self.assertEqual(leftovers, [], f"{select}: the refusal left objects behind")
            return str(caught.exception)
        finally:
            conn.close()

    def test_a_view_naming_non_ascii_case_twins_is_refused_with_the_remedy(self) -> None:
        for select, kind in [(sel, "columns") for sel in UNICODE_VIEWS if "FROM t" in sel] + [
            (sel, "tables") for sel in UNICODE_VIEWS if "FROM t" not in sel
        ]:
            with self.subTest(select=select):
                message = self._refusal(select)
                self.assertIn(f"{kind} " if kind == "tables" else "whose columns", message)
                self.assertIn("differ", message)
                self.assertIn("Rename", message)

    def test_a_view_not_naming_the_twins_registers_and_matches_the_live_view(self) -> None:
        for select in ('SELECT id, g FROM t', 'SELECT g, COUNT(*) AS n FROM t GROUP BY g', 'SELECT COUNT(*) AS n FROM t'):
            with self.subTest(select=select):
                assert_exact_through_dml(self, UNICODE_SCHEMA, UNICODE_ROWS, select, UNICODE_DML)

    def test_the_remedy_makes_the_view_register_and_match_the_live_view(self) -> None:
        renamed = (
            UNICODE_SCHEMA.replace('"É" INTEGER', '"e_upper" INTEGER').replace('"ÄB" (', '"ab_upper" (')
        )
        rows = [r.replace('"ÄB"', '"ab_upper"') for r in UNICODE_ROWS]
        dml = [d.replace('"É"', '"e_upper"').replace('"ÄB"', '"ab_upper"') for d in UNICODE_DML]
        for select in (
            'SELECT g, SUM("é") AS s, MAX(e_upper) AS m FROM t GROUP BY g',
            'SELECT a.id, a.v, b.v AS w FROM "äb" a JOIN ab_upper b ON a.id = b.id',
        ):
            with self.subTest(select=select):
                assert_exact_through_dml(self, renamed, rows, select, dml)


STATE_SCHEMA = (
    "CREATE TABLE u (id INTEGER PRIMARY KEY, v INTEGER) STRICT;"
    "CREATE TABLE w (id INTEGER PRIMARY KEY, v INTEGER) STRICT;"
)
# (view, the source it reads that no write to a table reports)
STATE_READERS = [
    ("SELECT u.id, p.page_count FROM u, pragma_page_count() p", "pragma_page_count"),
    ("SELECT u.id, p.name FROM u, pragma_table_info('w') p", "pragma_table_info"),
    ("SELECT u.id FROM u WHERE u.v IN (SELECT cid FROM pragma_table_info('w'))", "pragma_table_info"),
    ("SELECT u.id, (SELECT COUNT(*) FROM sqlite_master) AS n FROM u", "sqlite_master"),
    ("SELECT u.id, (SELECT COUNT(*) FROM sqlite_schema) AS n FROM u", "sqlite_schema"),
]


class StateReadingSourceTests(unittest.TestCase):
    """The page count and the catalog change with writes to other tables or with DDL, and no trigger sees
    them: a view over them goes stale (the view read 31 pages where the live view read 7), so it is refused."""

    def test_pragma_table_functions_and_the_catalog_are_refused_with_a_remedy(self) -> None:
        for select, source in STATE_READERS:
            with self.subTest(select=select):
                conn = _connect(STATE_SCHEMA, ["INSERT INTO u VALUES (1, 1)"])
                try:
                    with self.assertRaises(UnsupportedMaterializedViewError) as caught:
                        _install(conn, STATE_SCHEMA, select)
                    self.assertIn(source, str(caught.exception))
                    self.assertIn("Remedy", str(caught.exception))
                    leftovers = [
                        name for (name,) in conn.execute("SELECT name FROM sqlite_schema WHERE name LIKE '%matview%' OR name = 'v'")
                        if "matview_catalog" not in name
                    ]
                    self.assertEqual(leftovers, [], "the refusal left objects behind")
                finally:
                    conn.close()

    def test_the_view_without_the_state_reader_registers_and_matches_the_live_view(self) -> None:
        assert_exact_through_dml(
            self, STATE_SCHEMA, ["INSERT INTO u VALUES (1, 1)"], "SELECT u.id, u.v FROM u",
            ["INSERT INTO w VALUES (1, 1)", "UPDATE u SET v = 2", "INSERT INTO u VALUES (2, 3)"],
        )

    def test_a_table_named_like_a_pragma_function_is_an_ordinary_source(self) -> None:
        schema = "CREATE TABLE pragma_notes (id INTEGER PRIMARY KEY, v INTEGER) STRICT;"
        assert_exact_through_dml(
            self, schema, ["INSERT INTO pragma_notes VALUES (1, 1)"], "SELECT id, v FROM pragma_notes",
            ["INSERT INTO pragma_notes VALUES (2, 2)", "UPDATE pragma_notes SET v = 3", "DELETE FROM pragma_notes WHERE id = 1"],
        )


QUOTED_SCHEMA = "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, x INTEGER) STRICT;"
QUOTED_ROWS = ["INSERT INTO t VALUES (1, 'a', 1)", "INSERT INTO t VALUES (2, 'b', 2)"]
QUOTED_DML = [
    "INSERT INTO t VALUES (3, 'a', 3)", "UPDATE t SET g = 'a' WHERE id = 2", "UPDATE t SET x = 9 WHERE id = 1",
    "DELETE FROM t WHERE id = 3", "INSERT INTO t VALUES (4, 'hello', 4)",
]
# SQLite reads a double-quoted word that names no column as a string literal ("DQS"); sqlglot reads a column,
# and the maintenance SQL then fails on every write.
DOUBLE_QUOTED_STRINGS = [
    # (view, the first double-quoted word it refuses, the view with every such word single-quoted)
    ('SELECT id FROM t WHERE g = "a"', "a", "SELECT id FROM t WHERE g = 'a'"),
    ('SELECT "hello" AS s FROM t', "hello", "SELECT 'hello' AS s FROM t"),
    ('SELECT id, "n/a" AS label FROM t', "n/a", "SELECT id, 'n/a' AS label FROM t"),
    ('SELECT g, COUNT(*) AS n FROM t WHERE g IN ("a", "b") GROUP BY g', "a",
     "SELECT g, COUNT(*) AS n FROM t WHERE g IN ('a', 'b') GROUP BY g"),
    ('SELECT g, COUNT(CASE WHEN g = "a" THEN 1 END) AS c FROM t GROUP BY g', "a",
     "SELECT g, COUNT(CASE WHEN g = 'a' THEN 1 END) AS c FROM t GROUP BY g"),
    ('WITH c AS (SELECT id, g FROM t) SELECT id FROM c WHERE g = "zzz"', "zzz",
     "WITH c AS (SELECT id, g FROM t) SELECT id FROM c WHERE g = 'zzz'"),
]
# Double-quoted names that do name something stay identifiers.
DOUBLE_QUOTED_NAMES = [
    'SELECT id, "g" FROM t',
    'SELECT "id", "x" AS "y" FROM t WHERE "g" = \'a\'',
    'SELECT t."g", COUNT(*) AS "n" FROM t GROUP BY t."g"',
    'SELECT "d"."g" FROM (SELECT g FROM t) AS "d"',
    'SELECT s, COUNT(*) AS n FROM (SELECT g AS s FROM t) GROUP BY "s"',
    'WITH c(k) AS (SELECT g FROM t) SELECT "k", COUNT(*) AS n FROM c GROUP BY "k"',
    'WITH c AS (SELECT id, g FROM t) SELECT "id", "g" FROM c',
    'SELECT id, g FROM t WHERE "rowid" > 0',
]


class DoubleQuotedStringTests(unittest.TestCase):
    def test_a_double_quoted_string_literal_is_refused_with_the_single_quoted_remedy(self) -> None:
        for select, word, _fixed in DOUBLE_QUOTED_STRINGS:
            with self.subTest(select=select):
                conn = _connect(QUOTED_SCHEMA, QUOTED_ROWS)
                try:
                    with self.assertRaises(UnsupportedMaterializedViewError) as caught:
                        _install(conn, QUOTED_SCHEMA, select)
                    message = str(caught.exception)
                    self.assertIn(f"\"{word}\"", message)
                    self.assertIn(f"'{word}'", message)  # the remedy
                finally:
                    conn.close()

    def test_a_double_quoted_word_differing_only_in_non_ascii_case_from_a_column_is_a_string(self) -> None:
        # SQLite folds ASCII case only: with a column `É` and no `é`, `"é"` is the string 'é' (the live view
        # reads 'é' where matview read the column).
        schema = 'CREATE TABLE d (id INTEGER PRIMARY KEY, "É" INTEGER, g INTEGER) STRICT;'
        rows = ["INSERT INTO d VALUES (1, 10, 1)", "INSERT INTO d VALUES (2, 20, 1)"]
        dml = ["INSERT INTO d VALUES (3, 30, 1)", 'UPDATE d SET "É" = 5 WHERE id = 1', "DELETE FROM d WHERE id = 2"]
        for select, word, fixed in [
            ("SELECT id FROM d WHERE \"é\" = 'é'", "é", "SELECT id FROM d WHERE 'é' = 'é'"),
            ('SELECT id, "é" AS c FROM d', "é", "SELECT id, 'é' AS c FROM d"),
            ('SELECT id, "É" AS c FROM d WHERE "é" IS NOT NULL', "é", 'SELECT id, "É" AS c FROM d WHERE \'é\' IS NOT NULL'),
        ]:
            with self.subTest(select=select):
                conn = _connect(schema, rows)
                try:
                    with self.assertRaises(UnsupportedMaterializedViewError) as caught:
                        _install(conn, schema, select)
                    self.assertIn(f"\"{word}\"", str(caught.exception))
                finally:
                    conn.close()
                assert_exact_through_dml(self, schema, rows, fixed, dml)
        # The same word spelled as the column (`"É"`, or ASCII-case-folded `"Id"`) stays an identifier.
        for select in ('SELECT id, "É" AS c FROM d', 'SELECT "Id", "É" FROM d'):
            with self.subTest(select=select):
                assert_exact_through_dml(self, schema, rows, select, dml)

    def test_the_single_quoted_remedy_registers_and_matches_the_live_view(self) -> None:
        for _select, _word, fixed in DOUBLE_QUOTED_STRINGS:
            with self.subTest(select=fixed):
                assert_exact_through_dml(self, QUOTED_SCHEMA, QUOTED_ROWS, fixed, QUOTED_DML)

    def test_double_quoted_names_stay_identifiers(self) -> None:
        for select in DOUBLE_QUOTED_NAMES:
            with self.subTest(select=select):
                assert_exact_through_dml(self, QUOTED_SCHEMA, QUOTED_ROWS, select, QUOTED_DML)

    def test_a_qualified_double_quoted_name_is_never_a_string(self) -> None:
        conn = _connect(QUOTED_SCHEMA, QUOTED_ROWS)
        try:
            with self.assertRaises((UnsupportedMaterializedViewError, ValueError, sqlite3.Error)) as caught:
                _install(conn, QUOTED_SCHEMA, 'SELECT t."zzz" FROM t')
            self.assertNotIn("string literal", str(caught.exception))
        finally:
            conn.close()

    def test_an_unquoted_keyword_naming_no_column_is_not_turned_into_a_string(self) -> None:
        # `fetch` is quoted by the keyword rule; with no such column SQLite fails the live view, so must matview.
        conn = _connect(QUOTED_SCHEMA, QUOTED_ROWS)
        try:
            with self.assertRaises((UnsupportedMaterializedViewError, ValueError, sqlite3.Error)):
                _install(conn, QUOTED_SCHEMA, "SELECT id, fetch FROM t")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

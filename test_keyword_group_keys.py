#!/usr/bin/env python3
"""A GROUP BY key named like a SQL keyword is a column, not a keyword.

Regression origin (post-merge audit of the regex-elimination change): on MySQL/MariaDB a view grouped by a column
named ``start``, ``merge``, ``truncate``, ``charset``, ``copy``, ``cache``, ``pivot`` ... was refused ("cannot
derive the comparison collation of key expression start"): the group key reaches the planner as the bare word, and
a bare word read as a statement is ``START TRANSACTION``, ``CACHE TABLE``, ``MERGE``...  On SQLite and PostgreSQL
the same words raised a raw parser error (``cache``).

The key set is every word of ``test_keyword_column_names.KEYWORDS`` (the sqlglot tokenizers and parsers of the three
dialects) plus, natively, every word the server lists. Oracle: the original view executed on the same database
(exact comparison after initial population and after DML); offline, registration must not be refused for a name.
"""

from __future__ import annotations

import sqlite3
import unittest
import warnings
from typing import List, Optional, Sequence, Tuple

from matview import MaterializedViewManager, generate_materialized_view
from matview.engines import Dialect
from matview.sql_frontend import _is_simple_column_expr, parse_sql_ast
from sqlglot import exp as sqlglot_exp
from test_keyword_column_names import KEYWORDS, KNOWN_BAD, MysqlServerMixin, _chunks, _quote, mysql_dsn


def _registers_group_by(engine: str, names: Sequence[str]) -> Optional[str]:
    """None when `SELECT <names>, COUNT(*) FROM t GROUP BY <names>` compiles, else the refusal text."""
    keys = ", ".join(_quote(n, engine) for n in names)
    columns = ", ".join(f"{_quote(n, engine)} INT" for n in names)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            generate_materialized_view(
                f"CREATE TABLE t (id INT PRIMARY KEY, {columns}, v INT);",
                f"CREATE VIEW mv AS SELECT {keys}, COUNT(*) AS n, COUNT(v) AS c FROM t GROUP BY {keys}",
                dialect=engine,
                ignore_limitations=True,
            )
    except Exception as exc:  # noqa: BLE001 - the refusal is the result
        return str(exc)[:100]
    return None


def _refused_group_names(engine: str, names: Sequence[str]) -> List[Tuple[str, str]]:
    """The names a GROUP BY refuses: one registration per batch, one per name only for a batch that fails."""
    refused: List[Tuple[str, str]] = []
    for batch in _chunks(names, 50):
        if _registers_group_by(engine, batch) is None:
            continue
        for name in batch:
            reason = _registers_group_by(engine, [name])
            if reason is not None:
                refused.append((name, reason))
    return refused


class OfflineGroupKeys(unittest.TestCase):
    def _assert_registers(self, engine: str) -> None:
        refused = _refused_group_names(engine, sorted({*KEYWORDS, *KNOWN_BAD}))
        self.assertEqual(refused[:8], [], f"{engine}: {len(refused)} keyword name(s) refused")

    def test_sqlite_group_by_on_a_keyword_named_column_is_not_refused(self) -> None:
        self._assert_registers("sqlite")

    def test_postgres_group_by_on_a_keyword_named_column_is_not_refused(self) -> None:
        self._assert_registers("postgres:17")

    def test_mysql_group_by_on_a_keyword_named_column_is_not_refused(self) -> None:
        self._assert_registers("mysql:8.4")

    def test_mariadb_group_by_on_a_command_or_statement_word_is_not_refused(self) -> None:
        self._assert_registers_words("mariadb:11.4", ("start", "merge", "truncate", "charset", "copy", "cache", "pivot", "execute", "begin"))

    def _assert_registers_words(self, engine: str, words: Sequence[str]) -> None:
        refused = [(w, r) for w in words if (r := _registers_group_by(engine, [w])) is not None]
        self.assertEqual(refused, [], engine)


class BareWordTests(unittest.TestCase):
    """A fragment that is one bare word is an expression, never a statement."""

    DIALECTS = (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL)

    def test_statement_and_command_words_are_columns(self) -> None:
        for dialect in self.DIALECTS:
            for word in ("start", "cache", "execute", "merge", "truncate", "copy", "begin", "fetch", "charset", "force"):
                with self.subTest(dialect=dialect.value, word=word):
                    node = parse_sql_ast(word, dialect)
                    self.assertIsInstance(node, sqlglot_exp.Column)
                    self.assertEqual(node.name, word)
                    self.assertTrue(_is_simple_column_expr(word, dialect))

    def test_keyword_values_and_niladic_functions_are_not_columns(self) -> None:
        for dialect in self.DIALECTS:
            for word, kinds in (
                ("null", (sqlglot_exp.Null,)),
                ("true", (sqlglot_exp.Boolean,)),
                ("false", (sqlglot_exp.Boolean,)),
                ("current_date", (sqlglot_exp.Func,)),
                ("current_timestamp", (sqlglot_exp.Func,)),
            ):
                with self.subTest(dialect=dialect.value, word=word):
                    node = parse_sql_ast(word, dialect)
                    self.assertIsInstance(node, kinds)
                    self.assertFalse(_is_simple_column_expr(word, dialect))

    def test_a_quoted_word_and_a_qualified_word_stay_columns(self) -> None:
        self.assertIsInstance(parse_sql_ast("`start`", Dialect.MYSQL), sqlglot_exp.Column)
        self.assertIsInstance(parse_sql_ast('"cache"', Dialect.POSTGRES), sqlglot_exp.Column)
        self.assertIsInstance(parse_sql_ast("t.start", Dialect.MYSQL), sqlglot_exp.Column)

    def test_more_than_one_word_is_still_parsed_as_written(self) -> None:
        node = parse_sql_ast("1 + start", Dialect.MYSQL)
        self.assertIsInstance(node, sqlglot_exp.Add)
        self.assertIsInstance(node.args["expression"], sqlglot_exp.Column)
        self.assertNotIsInstance(parse_sql_ast("START TRANSACTION", Dialect.MYSQL), sqlglot_exp.Column)


class NativeSqliteGroupKeys(unittest.TestCase):
    def test_group_keys_named_like_keywords_equal_the_live_view(self) -> None:
        for chunk_no, chunk in enumerate(_chunks(sorted({*KEYWORDS, *KNOWN_BAD}), 10)):
            conn = sqlite3.connect(":memory:")
            cols = ", ".join(f'"{n}" INTEGER' for n in chunk)
            conn.execute(f"CREATE TABLE t (id INTEGER PRIMARY KEY, {cols}, v INTEGER)")
            conn.commit()
            keys = ", ".join(f'"{n}"' for n in chunk)
            view = f"SELECT {keys}, COUNT(*) AS n, COUNT(v) AS cv FROM t GROUP BY {keys}"
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                MaterializedViewManager(conn, dialect=Dialect.SQLITE, ignore_limitations=True).register_view(
                    f"CREATE VIEW mv AS {view};"
                )
            self._assert_equal(conn, view, f"chunk {chunk_no} empty")
            width = len(chunk)
            rows = [(i, *[(i + j) % 3 if (i + j) % 7 else None for j in range(width)], i % 4 or None) for i in range(1, 25)]
            conn.executemany(f"INSERT INTO t VALUES ({', '.join('?' * (width + 2))})", rows)
            conn.commit()
            self._assert_equal(conn, view, f"chunk {chunk_no} insert")
            conn.execute(f'UPDATE t SET "{chunk[0]}" = 9 WHERE id % 3 = 0')
            conn.execute("DELETE FROM t WHERE id % 5 = 0")
            conn.commit()
            self._assert_equal(conn, view, f"chunk {chunk_no} update/delete")
            conn.close()

    def _assert_equal(self, conn: sqlite3.Connection, view: str, tag: str) -> None:
        got = sorted(conn.execute("SELECT * FROM mv").fetchall(), key=repr)
        want = sorted(conn.execute(view).fetchall(), key=repr)
        self.assertEqual(got, want, tag)


@unittest.skipUnless(mysql_dsn(), "MYSQL_DSN not set (native MySQL/MariaDB only)")
class NativeMysqlGroupKeys(MysqlServerMixin, unittest.TestCase):
    # A registration with this many keys is the most MySQL accepts in a primary key (16 parts, one of them the
    # canonical key). Registration of every word is checked offline; natively the known-bad words and every
    # fifth word of the server's own list (about 30 registrations instead of 125) must equal the live view.
    KEYS_PER_VIEW = 14

    def test_group_keys_named_like_keywords_equal_the_live_view(self) -> None:
        sample = sorted({*KNOWN_BAD, *self.names[::5]})
        for chunk_no, chunk in enumerate(_chunks(sample, self.KEYS_PER_VIEW)):
            conn = self._connect()
            cur = conn.cursor()
            cur.execute("DROP TABLE IF EXISTS kw_t")
            cols = ", ".join(f"`{n}` INT" for n in chunk)
            cur.execute(f"CREATE TABLE kw_t (id INT PRIMARY KEY, {cols}, v INT) ENGINE=InnoDB")
            conn.commit()
            keys = ", ".join(f"`{n}`" for n in chunk)
            live = f"SELECT {keys}, COUNT(*) AS n, SUM(v) AS s FROM kw_t GROUP BY {keys}"
            mgr = MaterializedViewManager(conn, dialect=Dialect.MYSQL, ignore_limitations=True)
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    mgr.register_view(f"CREATE VIEW kw_v AS {live};")
                self._equal(cur, "kw_v", live, f"chunk {chunk_no} empty")
                width = len(chunk)
                rows = [(i, *[(i + j) % 3 if (i + j) % 7 else None for j in range(width)], i % 4 or None) for i in range(1, 25)]
                cur.executemany(f"INSERT INTO kw_t VALUES ({', '.join(['%s'] * (width + 2))})", rows)
                conn.commit()
                self._equal(cur, "kw_v", live, f"chunk {chunk_no} insert")
                cur.execute(f"UPDATE kw_t SET `{chunk[0]}` = 9 WHERE id % 3 = 0")
                cur.execute("DELETE FROM kw_t WHERE id % 5 = 0")
                conn.commit()
                self._equal(cur, "kw_v", live, f"chunk {chunk_no} update/delete")
            finally:
                conn.rollback()
                self._drop(mgr, cur, "kw_v")
                conn.commit()
                conn.close()


if __name__ == "__main__":
    unittest.main()

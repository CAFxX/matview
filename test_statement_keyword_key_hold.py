"""Group keys read from a statement word (``start``, ``cache``, ``REPLACE(...)``, ``if + 1``).

fix/b13 reads a fragment that sqlglot takes for a statement as the expression it is. Such a key was refused or
kept on the full refresh before; a character key moved to an algebraic delta keeps a stale spelling under a
case-insensitive collation (the open P0 in TODO.md). These tests pin which keys are held on the full refresh
(announced), which keep the delta, and that the fragment reader reads every keyword as the expression it is.
The native tests compare every view with the live view over inserts, an update, a delete and a rollback.
"""

from __future__ import annotations

import os
import unittest
import uuid
import warnings
from typing import Any, Dict, List, Tuple

import sqlglot
from sqlglot import exp as sqlglot_exp

from matview import MaterializedViewManager
from matview.engines import Dialect, MaintenanceStrategy
from matview.key_collation import KeyKind, classify_mysql_key, classify_sqlite_key
from matview.logical_ir import ColumnDef
from matview_sync import generate_materialized_view

# One column of every type family a key can read; `resolve` serves them under any name.
_COLUMN_TYPES: Dict[str, str] = {
    "varchar": "VARCHAR(20)",
    "varchar_bin": "VARCHAR(20) COLLATE utf8mb4_bin",
    "enum": "ENUM('xc','cc','q')",
    "set": "SET('a','b','ab')",
    "json": "JSON",
    "int": "INT",
    "date": "DATE",
    "decimal": "DECIMAL(10,2)",
    "varbinary": "VARBINARY(20)",
    "longtext": "LONGTEXT",
    "time": "TIME",
    "bool": "BOOLEAN",
    "bit": "BIT(4)",
    "year": "YEAR",
}


def _resolver(type_text: str) -> Any:
    return lambda column: ColumnDef(name=column.name, data_type=type_text)


def _mysql_key(sql: str, type_text: str) -> Any:
    return classify_mysql_key(sql, _resolver(type_text), Dialect.MYSQL)


class MysqlHoldTests(unittest.TestCase):
    """MySQL and MariaDB: a newly admitted key that may be character-valued is UNKNOWN (full refresh)."""

    # key template -> column types for which the key may be character-valued (held)
    _HELD = {
        "{w}": ("varchar", "varchar_bin", "enum", "set", "json", "longtext"),
        "REPLACE({w}, 'a', 'b')": tuple(_COLUMN_TYPES),
        "REPLACE(REPLACE({w}, '1', 'A'), '2', 'a')": tuple(_COLUMN_TYPES),
        "REPLACE({w}, 'a', 'b') || 'z'": tuple(_COLUMN_TYPES),
        "REPLACE({w}, 'a', 'b') COLLATE utf8mb4_bin": tuple(_COLUMN_TYPES),
        "{w}.k": ("varchar", "varchar_bin", "enum", "set", "json", "longtext"),
    }
    # key template -> column types for which the key is a number, a truth value or temporal (delta)
    _FREE = {
        "{w}": ("int", "date", "decimal", "varbinary", "time", "bool", "bit", "year"),
        "{w} + 1": tuple(_COLUMN_TYPES),
        "{w} IS NULL": tuple(_COLUMN_TYPES),
        "REPLACE({w}, 'a', 'b') = 'b'": tuple(_COLUMN_TYPES),
        "CAST(REPLACE({w}, 'a', 'b') AS SIGNED)": tuple(_COLUMN_TYPES),
        "IF({w} > 1, 1, 0)": ("int",),
        "({w} + 1)": ("int",),
        "{w}.k + 1": ("int",),
        "LENGTH(REPLACE({w}, 'a', 'b'))": tuple(_COLUMN_TYPES),
        "-{w}": ("int",),
    }
    _WORDS = ("start", "begin", "cache", "commit", "replace", "truncate", "use", "execute")
    # Words the parser refuses as an operand but takes as a qualifier: the raw statement parse of ``{w}.k`` is an error.
    _QUALIFIER_WORDS = ("charset", "key", "rollback")


    def test_a_key_that_may_be_character_is_held_whatever_its_type_or_function(self) -> None:
        for word in self._WORDS + self._QUALIFIER_WORDS:
            for template, types in self._HELD.items():
                if word in self._QUALIFIER_WORDS and template != "{w}.k":
                    continue
                for type_name in types:
                    sql = template.format(w=word)
                    with self.subTest(sql=sql, type=type_name):
                        key = _mysql_key(sql, _COLUMN_TYPES[type_name])
                        self.assertEqual(key.kind, KeyKind.UNKNOWN, key)
                        self.assertIn("open P0 in TODO.md", key.reason)

    def test_a_parenthesised_qualified_column_is_held_by_its_column_type(self) -> None:
        """For these words the statement parser reads ``(w.k)`` as no expression either: the reader admits it
        with a ``Paren`` on top, which the answer looks through to the column."""
        for word in self._QUALIFIER_WORDS:
            for type_name in _COLUMN_TYPES:
                held = type_name in ("varchar", "varchar_bin", "enum", "set", "json", "longtext")
                with self.subTest(word=word, type=type_name):
                    key = _mysql_key(f"({word}.k)", _COLUMN_TYPES[type_name])
                    self.assertEqual(key.kind == KeyKind.UNKNOWN, held, key)

    def test_a_key_that_is_a_number_a_truth_value_or_temporal_keeps_the_delta(self) -> None:
        for word in self._WORDS:
            for template, types in self._FREE.items():
                for type_name in types:
                    sql = template.format(w=word)
                    with self.subTest(sql=sql, type=type_name):
                        key = _mysql_key(sql, _COLUMN_TYPES[type_name])
                        self.assertNotEqual(key.kind, KeyKind.UNKNOWN, key)

    def test_a_key_that_needs_no_statement_reading_is_not_held(self) -> None:
        for sql in ("s", "UPPER(s)", "CONCAT(s, 'z')", "s + 1", "t.s", "start_date", "UPPER(t.start)", "t.start", "UPPER(NEW.cache)"):
            with self.subTest(sql=sql):
                self.assertEqual(classify_mysql_key(sql, _resolver("VARCHAR(20)"), Dialect.MYSQL).kind != KeyKind.UNKNOWN, True)

    def test_an_unresolved_column_or_a_column_of_unknown_type_is_held(self) -> None:
        self.assertEqual(classify_mysql_key("start", lambda c: None, Dialect.MYSQL).kind, KeyKind.UNKNOWN)
        self.assertEqual(_mysql_key("REPLACE(start, 'a', 'b') = 'b'", "GEOMETRY").kind, KeyKind.PLAIN)
        self.assertEqual(_mysql_key("start", "GEOMETRY").kind, KeyKind.UNKNOWN)

    def test_a_qualified_column_and_a_boolean_connective_follow_the_column_type_and_the_operator(self) -> None:
        def resolve(column: Any) -> Any:
            return ColumnDef(name=column.name, data_type="VARCHAR(20)" if column.name == "s" else "INT")

        for sql, held in (
            ("cache.k", False),
            ("cache.s", True),
            ("cache.k AND k", False),
            ("cache.k OR k", True),  # ``||`` under PIPES_AS_CONCAT: a string concatenation
            ("cache.s OR k", True),
            ("cache.s IS NULL", False),
            ("cache.s = 'x'", False),
            ("start OR k", True),
        ):
            with self.subTest(sql=sql):
                self.assertEqual(classify_mysql_key(sql, resolve, Dialect.MYSQL).kind == KeyKind.UNKNOWN, held)

    def test_if_is_held_when_it_may_be_character(self) -> None:
        """``if`` is no statement start, yet sqlglot keeps it as a Command: read as the column it names, it is held
        like any other column (a character column) and kept on the delta when it is a number."""
        for sql, type_text, held in (
            ("if", "VARCHAR(20)", True),
            ("if", "INT", False),
            ("if.k", "VARCHAR(20)", True),
            ("if + 1", "VARCHAR(20)", False),
            ("if IS NULL", "VARCHAR(20)", False),
            ("if > 1 AND k", "VARCHAR(20)", False),
        ):
            with self.subTest(sql=sql, type=type_text):
                self.assertEqual(_mysql_key(sql, type_text).kind == KeyKind.UNKNOWN, held)

    def test_the_plan_announces_the_held_key_and_keeps_the_delta_of_a_number(self) -> None:
        schema = "CREATE TABLE t (id INT PRIMARY KEY, s VARCHAR(20), e ENUM('xc','cc','q'), start VARCHAR(20), n INT);"
        cases = (
            ("REPLACE(s,'a','b')", MaintenanceStrategy.ATOMIC_QUERY_SYNC),
            ("REPLACE(e,'x','C')", MaintenanceStrategy.ATOMIC_QUERY_SYNC),
            ("start", MaintenanceStrategy.ATOMIC_QUERY_SYNC),
            ("REPLACE(n,'1','A')", MaintenanceStrategy.ATOMIC_QUERY_SYNC),
            ("REPLACE(s,'a','b') = 'b'", MaintenanceStrategy.ALGEBRAIC_DELTA),
            ("REPLACE(s,'a','b') <=> 'b'", MaintenanceStrategy.ALGEBRAIC_DELTA),
        )
        for engine_version in ("mysql:8.4", "mariadb:11.8"):
            for key, strategy in cases:
                with self.subTest(engine=engine_version, key=key), warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    plan = generate_materialized_view(
                        schema,
                        f"CREATE VIEW v AS SELECT {key} AS x, COUNT(*) AS n FROM t GROUP BY {key};",
                        dialect=Dialect.MYSQL,
                        engine_version=engine_version,
                        accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"],
                    )
                    self.assertEqual(plan.strategy, strategy)
                    fallbacks = [d for d in plan.strategy_diagnostics if d.code == "COLLATION_KEY_FALLBACK"]
                    if strategy == MaintenanceStrategy.ATOMIC_QUERY_SYNC:
                        self.assertEqual(len(fallbacks), 1, plan.strategy_diagnostics)
                        self.assertTrue(
                            fallbacks[0].message.startswith("exact result required: falling back to strategy full refresh"),
                            fallbacks[0].message,
                        )
                    else:
                        self.assertEqual(fallbacks, [])


def _mysql_plan(select: str, engine_version: str) -> Any:
    schema = (
        "CREATE TABLE t (id INT PRIMARY KEY, g INT, s VARCHAR(20), e ENUM('xc','cc','q'), j JSON, n INT, "
        "start VARCHAR(20), lt LONGTEXT, mt MEDIUMTEXT);"
        "CREATE TABLE u (id INT PRIMARY KEY, s VARCHAR(20), n VARCHAR(20), v INT);"
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return generate_materialized_view(
            schema,
            f"CREATE VIEW v AS {select};",
            dialect=Dialect.MYSQL,
            engine_version=engine_version,
            accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"],
        )


class MysqlHoldPositionTests(unittest.TestCase):
    """Where a held key matters besides the group key: MIN/MAX arguments, SELECT DISTINCT, JSON keys."""

    _ENGINES = ("mysql:8.4", "mariadb:11.8")

    def _assert_plan(self, select: str, strategy: MaintenanceStrategy, mentions: str = "") -> None:
        for engine_version in self._ENGINES:
            with self.subTest(engine=engine_version, select=select):
                plan = _mysql_plan(select, engine_version)
                self.assertEqual(plan.strategy, strategy)
                fallbacks = [d for d in plan.strategy_diagnostics if d.code == "COLLATION_KEY_FALLBACK"]
                if strategy == MaintenanceStrategy.ATOMIC_QUERY_SYNC:
                    self.assertEqual(len(fallbacks), 1, plan.strategy_diagnostics)
                    self.assertTrue(
                        fallbacks[0].message.startswith("exact result required: falling back to strategy full refresh"),
                        fallbacks[0].message,
                    )
                    self.assertIn(mentions, fallbacks[0].message)
                else:
                    self.assertEqual(fallbacks, [])

    def test_a_min_or_max_argument_that_may_be_character_is_held(self) -> None:
        """A MIN/MAX over a character value keeps the first of the values that tie under a case-insensitive
        collation; the live view returns the one its plan meets first. The reader newly admits these arguments."""
        for func in ("MAX", "MIN"):
            for arg, source in (
                ("cache.s", "t AS cache"),
                ("start", "t"),
                ("REPLACE(s, 'a', 'b')", "t"),
                ("REPLACE(n, '1', 'A')", "t"),
                ("REPLACE(e, 'x', 'C')", "t"),
                ("cache.e", "t AS cache"),
                ("cache.j", "t AS cache"),
            ):
                self._assert_plan(
                    f"SELECT g, {func}({arg}) AS m FROM {source} GROUP BY g", MaintenanceStrategy.ATOMIC_QUERY_SYNC, f"{func}({arg})"
                )

    def test_a_min_or_max_argument_that_is_a_number_or_needs_no_statement_reading_keeps_the_delta(self) -> None:
        for arg, source in (
            ("cache.n", "t AS cache"),
            ("n", "t"),
            ("n + 1", "t"),
            ("s", "t"),
            ("t.s", "t"),
            ("JSON_EXTRACT(j, '$.a')", "t"),  # no known collation, but read as an expression all along: not held
        ):
            self._assert_plan(f"SELECT g, MAX({arg}) AS m FROM {source} GROUP BY g", MaintenanceStrategy.ALGEBRAIC_DELTA)

    def test_a_min_or_max_argument_over_a_join_is_held_by_the_column_its_alias_names(self) -> None:
        """Join maintenance keeps the first spelling too. The argument is read against the alias-aware columns:
        ``cache.n`` is the INT of ``t`` although the other table has a character column of that name."""
        join = "FROM t AS cache JOIN u ON u.id = cache.id GROUP BY cache.g"
        self._assert_plan(f"SELECT cache.g AS g, MAX(cache.s) AS m {join}", MaintenanceStrategy.ATOMIC_QUERY_SYNC, "MAX(cache.s)")
        self._assert_plan(f"SELECT cache.g AS g, MIN(cache.e) AS m {join}", MaintenanceStrategy.ATOMIC_QUERY_SYNC, "MIN(cache.e)")
        self._assert_plan(f"SELECT cache.g AS g, MAX(cache.n) AS m, SUM(u.v) AS q {join}", MaintenanceStrategy.ALGEBRAIC_DELTA)
        self._assert_plan(f"SELECT cache.g AS g, MAX(u.s) AS m, SUM(cache.n) AS q {join}", MaintenanceStrategy.ALGEBRAIC_DELTA)

    def test_select_distinct_of_a_character_value_read_from_a_statement_word_is_held(self) -> None:
        for column, source in (("cache.s", "t AS cache"), ("start", "t"), ("REPLACE(s, 'a', 'b')", "t")):
            self._assert_plan(f"SELECT DISTINCT {column} AS x FROM {source}", MaintenanceStrategy.ATOMIC_QUERY_SYNC, column)

    def test_a_json_key_is_announced_not_raised_as_an_index_error(self) -> None:
        """The backing table cannot index a JSON column (error 3152 at registration): the view takes the
        announced full refresh instead, whether or not the key is read from a statement word."""
        for key, source, mentions in (
            ("j", "t", "error 3152"),
            ("cache.j", "t AS cache", "cache.j"),
            ("lt", "t", "error 1170"),
            ("mt", "t", "error 1170"),
        ):
            self._assert_plan(
                f"SELECT {key} AS x, COUNT(*) AS n FROM {source} GROUP BY {key}", MaintenanceStrategy.ATOMIC_QUERY_SYNC, mentions
            )
        # the distinct values of an aggregate argument are indexed in a value table of their own
        self._assert_plan("SELECT g, COUNT(DISTINCT j) AS n FROM t GROUP BY g", MaintenanceStrategy.ATOMIC_QUERY_SYNC, "error 3152")
        self._assert_plan("SELECT g, COUNT(DISTINCT lt) AS n FROM t GROUP BY g", MaintenanceStrategy.ATOMIC_QUERY_SYNC, "error 1170")

    def test_no_index_is_created_over_a_json_column(self) -> None:
        for engine_version in self._ENGINES:
            plan = _mysql_plan("SELECT j AS j, COUNT(*) AS n FROM t GROUP BY j", engine_version)
            with self.subTest(engine=engine_version):
                self.assertEqual([ddl for ddl in plan.index_ddls if "(j)" in ddl], [])


class SqliteHoldTests(unittest.TestCase):
    """SQLite: only a non-BINARY collation is held, a predicate carries none, one bare word is a column."""

    @staticmethod
    def _key(sql: str, type_text: str = "TEXT COLLATE NOCASE") -> Any:
        return classify_sqlite_key(sql, _resolver(type_text))

    def test_a_collated_key_read_from_a_statement_word_is_held(self) -> None:
        for collation in ("NOCASE", "RTRIM"):
            for sql in (
                f"REPLACE(k, 'a', 'b') COLLATE {collation}",
                f"cache.k COLLATE {collation}",
                f"begin.k COLLATE {collation}",
                f"if + 'x' COLLATE {collation}",
                f"attach.k COLLATE {collation}",  # sqlglot's SQLite reader refuses it, its MySQL reader takes it
                f"detach.k COLLATE {collation}",
            ):
                with self.subTest(sql=sql):
                    self.assertEqual(self._key(sql).kind, KeyKind.UNKNOWN)
        for word in ("begin", "cache", "execute"):
            for collation in ("NOCASE", "RTRIM"):
                with self.subTest(word=word, collation=collation):
                    self.assertEqual(self._key(f"{word}.k", f"TEXT COLLATE {collation}").kind, KeyKind.UNKNOWN)

    def test_a_predicate_and_a_binary_key_are_not_held(self) -> None:
        for sql in (
            "replace(k, 'x', 'C') COLLATE NOCASE = 'cc'",
            "(replace(k, 'x', 'C') COLLATE NOCASE = 'cc')",
            "cache.k IS NULL",
            "(begin.k COLLATE NOCASE = 'cc')",
        ):
            with self.subTest(sql=sql):
                self.assertNotEqual(self._key(sql).kind, KeyKind.UNKNOWN)
        for sql, type_text in (("cache.k + 1", "INTEGER"), ("begin.k", "INTEGER"), ("replace(k, 'a', 'b')", "INTEGER")):
            with self.subTest(sql=sql, type=type_text):
                self.assertNotEqual(self._key(sql, type_text).kind, KeyKind.UNKNOWN)
        binary = self._key("REPLACE(k, 'a', 'b')")
        self.assertEqual((binary.kind, binary.collation), (KeyKind.TEXT, "BINARY"))
        for word in ("begin", "cache", "if"):
            for padded in (word, f"  {word} ", f"\t{word}\n"):
                with self.subTest(word=padded):
                    self.assertEqual(self._key(padded, "TEXT").collation, "BINARY")
                    self.assertNotEqual(self._key(padded, "TEXT").kind, KeyKind.UNKNOWN)

    def test_a_bare_word_column_is_held_by_its_collation(self) -> None:
        """A bare word is read from a statement like any other key: a column under NOCASE or RTRIM is held (its group
        keeps a stale spelling, as every column of that collation does until the open P0 is fixed)."""
        for word, collation in (("begin", "NOCASE"), ("execute", "RTRIM"), ("cache", "NOCASE"), ("if", "NOCASE"), ("commit", "RTRIM")):
            for padded in (word, f"  {word} ", f"\t{word}\n"):
                with self.subTest(word=padded, collation=collation):
                    self.assertEqual(self._key(padded, f"TEXT COLLATE {collation}").kind, KeyKind.UNKNOWN)

    def test_a_word_that_the_statement_parser_reads_as_a_column_is_not_newly_admitted(self) -> None:
        """A bare word is held only when the statement parser reads it as no expression (a command, a statement).
        One it reads as a column is classified like any other column (and shares its open P0): the reader admits
        nothing new there. Which words sqlglot reads as a column changes between its releases (``end`` is a column to
        30.33 and ``COMMIT`` to 30.41), so the expectation is taken from sqlglot's own reading of each word, never
        from a fixed list; the plain names fix the column side and ``begin`` the other on every release."""
        reads_as_column = {}
        for word in ("name", "total", "start", "end", "begin"):
            reads_as_column[word] = isinstance(sqlglot.parse_one(word, read="sqlite"), sqlglot_exp.Column)
        self.assertTrue(reads_as_column["name"] and reads_as_column["total"])
        self.assertFalse(reads_as_column["begin"])
        for word, is_column in reads_as_column.items():
            with self.subTest(word=word, statement_parser_reads_a_column=is_column):
                key = self._key(word, "TEXT COLLATE NOCASE")
                expected = (KeyKind.TEXT, "NOCASE") if is_column else (KeyKind.UNKNOWN, None)
                self.assertEqual((key.kind, key.collation), expected)


class SqliteNativeHoldTests(unittest.TestCase):
    """SQLite (in process, so always native): a collated key read from a statement word equals the live view after
    writes, the predicate over it stays on the delta and equals the live view too."""

    _CASES = (
        ("replace(k, 'x', 'C') COLLATE NOCASE", MaintenanceStrategy.ATOMIC_QUERY_SYNC),
        ("replace(k, 'x', 'C') COLLATE RTRIM", MaintenanceStrategy.ATOMIC_QUERY_SYNC),
        ("replace(k, 'x', 'C') COLLATE NOCASE = 'cc'", MaintenanceStrategy.ALGEBRAIC_DELTA),
        ("replace(k, 'x', 'C') COLLATE NOCASE IS NULL", MaintenanceStrategy.ALGEBRAIC_DELTA),
    )

    def test_keys_read_from_replace_equal_the_live_view_after_writes(self) -> None:
        import sqlite3

        for key, strategy in self._CASES:
            for column_collation in ("NOCASE", "RTRIM", "BINARY"):
                with self.subTest(key=key, column_collation=column_collation):
                    conn = sqlite3.connect(":memory:")
                    conn.execute(f"CREATE TABLE t (id INTEGER PRIMARY KEY, k TEXT COLLATE {column_collation})")
                    conn.executemany("INSERT INTO t VALUES (?, ?)", [(1, "q"), (2, "cc ")])
                    conn.commit()
                    select = f"SELECT {key} AS x, COUNT(*) AS n FROM t GROUP BY {key}"
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        plan = MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {select}")
                    conn.execute(f"CREATE VIEW live AS {select}")
                    conn.commit()
                    self.assertEqual(plan.strategy, strategy, plan.strategy_diagnostics)
                    announced = [d.code for d in plan.strategy_diagnostics if d.code == "COLLATION_KEY_FALLBACK"]
                    self.assertEqual(announced, ["COLLATION_KEY_FALLBACK"] if strategy == MaintenanceStrategy.ATOMIC_QUERY_SYNC else [])
                    steps = (
                        "INSERT INTO t VALUES (0, 'CC')",
                        "INSERT INTO t VALUES (9, 'cC')",
                        "UPDATE t SET k = 'Q' WHERE id = 1",
                        "DELETE FROM t WHERE id = 2",
                    )
                    for step in ("", *steps):
                        if step:
                            conn.execute(step)
                            conn.commit()
                        self.assertEqual(
                            sorted(conn.execute("SELECT * FROM mv").fetchall(), key=repr),
                            sorted(conn.execute("SELECT * FROM live").fetchall(), key=repr),
                            f"{key} after {step or 'population'}",
                        )
                    conn.close()

    def test_a_bare_statement_word_column_equals_the_live_view_after_colliding_writes(self) -> None:
        """A bare word column under NOCASE and RTRIM: held on the announced full refresh, equal to the live view
        after colliding writes (on the delta it kept the first spelling: the open P0, which every column has)."""
        import sqlite3

        for word in ("begin", "cache", "savepoint", "execute"):
            for column_collation in ("NOCASE", "RTRIM"):
                with self.subTest(word=word, column_collation=column_collation):
                    conn = sqlite3.connect(":memory:")
                    conn.execute(f"CREATE TABLE t (id INTEGER PRIMARY KEY, {word} TEXT COLLATE {column_collation})")
                    # the rows and the colliding writes of the collation: case for NOCASE, trailing blanks for RTRIM
                    first, second, inserts = ("q", "cc", ("CC", "cC")) if column_collation == "NOCASE" else ("q", "cc ", ("cc", "cc  "))
                    conn.executemany("INSERT INTO t VALUES (?, ?)", [(1, first), (2, second)])
                    conn.commit()
                    select = f"SELECT {word} AS x, COUNT(*) AS n FROM t GROUP BY {word}"
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        plan = MaterializedViewManager(conn).register_view(f"CREATE VIEW mv AS {select}")
                    conn.execute(f"CREATE VIEW live AS {select}")
                    conn.commit()
                    self.assertEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC, plan.strategy_diagnostics)
                    self.assertEqual([d.code for d in plan.strategy_diagnostics if d.code == "COLLATION_KEY_FALLBACK"], ["COLLATION_KEY_FALLBACK"])
                    for step in ("", f"INSERT INTO t VALUES (0, '{inserts[0]}')", f"INSERT INTO t VALUES (9, '{inserts[1]}')", "DELETE FROM t WHERE id = 2"):
                        if step:
                            conn.execute(step)
                            conn.commit()
                        self.assertEqual(
                            sorted(conn.execute("SELECT * FROM mv").fetchall(), key=repr),
                            sorted(conn.execute("SELECT * FROM live").fetchall(), key=repr),
                            f"{word} after {step or 'population'}",
                        )
                    conn.close()


# --- native ------------------------------------------------------------------------------------------------

# type -> (column type, rows, inserts, update value)
_NATIVE_DATA: Dict[str, Tuple[str, List[str], List[str], str]] = {
    "varchar": ("VARCHAR(20)", ["'q'", "'cc'"], ["'CC'", "'cC '"], "'Q'"),
    "varchar_bin": ("VARCHAR(20) COLLATE utf8mb4_bin", ["'q'", "'cc'"], ["'CC'", "'cC '"], "'Q'"),
    "enum": ("ENUM('xc','cc','q')", ["'q'", "'cc'"], ["'xc'", "'cc'"], "'xc'"),
    "set": ("SET('a','b','ab')", ["'a'", "'b'"], ["'ab'", "'a,b'"], "'ab'"),
    "int": ("INT", ["5", "2"], ["1", "21"], "1"),
    "date": ("DATE", ["'2020-01-01'", "'2020-11-01'"], ["'2020-02-01'", "'2020-11-01'"], "'2020-01-01'"),
}
_NATIVE_SHAPES = {
    "bare": ("{k}", None),
    "plus1": ("{k} + 1", ("int", "date")),
    "replace": ("REPLACE({k}, '1', 'A')", None),
    "eq": ("REPLACE({k}, '1', 'A') = 'A'", None),
}
_HELD_IN_NATIVE = {
    ("bare", "varchar"), ("bare", "varchar_bin"), ("bare", "enum"), ("bare", "set"),
    *(("replace", t) for t in _NATIVE_DATA),
}


@unittest.skipUnless(os.environ.get("MYSQL_DSN"), "MYSQL_DSN not set")
class NativeKeyHoldTests(unittest.TestCase):
    """MySQL 8.4 / MariaDB 11.8: a column named like a statement word, over every type family and key shape,
    stays equal to the live view; held keys run on the full refresh, the others on the algebraic delta.
    (``UPPER(start)`` is not read from a statement word: it was always read, and is outside this hold.)"""

    def _connect(self) -> Tuple[Any, str]:
        from urllib.parse import urlparse

        import pymysql

        parsed = urlparse(os.environ["MYSQL_DSN"])
        conn = pymysql.connect(
            host=parsed.hostname or "127.0.0.1", port=parsed.port or 3306, user=parsed.username or "root",
            password=parsed.password or "", database=parsed.path.lstrip("/") or None, autocommit=False,
        )
        cur = conn.cursor()
        cur.execute("SELECT VERSION()")
        return conn, str(cur.fetchone()[0])

    def test_views_over_statement_word_columns_match_the_live_view(self) -> None:
        conn, version = self._connect()
        try:
            for word in ("start", "cache"):
                for type_name, (type_sql, rows, inserts, update) in _NATIVE_DATA.items():
                    with self.subTest(engine=version, word=word, type=type_name):
                        self._one_table(conn, word, type_name, type_sql, rows, inserts, update)
        finally:
            conn.close()

    def test_a_reserved_statement_word_column_over_a_number_or_a_string_function_stays_exact(self) -> None:
        """``call`` and ``optimize`` are reserved: written quoted. ``REPLACE`` over a number column of such a name
        was refused with a raw 1064 syntax error when the reader let it onto the delta; it is a string key now
        on the full refresh. The quoted word is no statement start, so only the ``REPLACE`` shapes are held."""
        conn, version = self._connect()
        try:
            for word in ("call", "optimize"):
                for type_name in ("int", "date"):
                    type_sql, rows, inserts, update = _NATIVE_DATA[type_name]
                    with self.subTest(engine=version, word=word, type=type_name):
                        self._one_table(conn, word, type_name, type_sql, rows, inserts, update, quote=True)
        finally:
            conn.close()

    def test_min_max_distinct_and_json_positions_match_the_live_view(self) -> None:
        """A MIN/MAX argument or a DISTINCT column read from ``cache.s`` keeps the first of the values that tie
        under a case-insensitive collation; the live view returns the one its plan meets first (the repro:
        rows ``(1,'cc',1), (2,'cc',2)`` then ``(0,'CC',1)``). A JSON key cannot be indexed by the backing
        table (error 3152): it is announced and exact."""
        conn, version = self._connect()
        cur = conn.cursor()
        database = f"p499b_{uuid.uuid4().hex[:8]}"
        cur.execute(f"CREATE DATABASE {database}")
        cur.execute(f"USE {database}")
        try:
            cur.execute("CREATE TABLE ta (id INT PRIMARY KEY, v INT, s VARCHAR(20), j JSON)")
            cur.execute("""INSERT INTO ta VALUES (1, 1, 'cc', '"a"'), (2, 2, 'cc', '"a"')""")
            conn.commit()
            views = {
                "v_max": "SELECT cache.v AS v, MAX(cache.s) AS b FROM ta AS cache GROUP BY cache.v",
                "v_min": "SELECT cache.v AS v, MIN(cache.s) AS b FROM ta AS cache GROUP BY cache.v",
                "v_distinct": "SELECT DISTINCT cache.s AS s FROM ta AS cache",
                "v_json": "SELECT j AS j, COUNT(*) AS n FROM ta GROUP BY j",
                "v_json_cache": "SELECT cache.j AS j, COUNT(*) AS n FROM ta AS cache GROUP BY cache.j",
            }
            manager = MaterializedViewManager(conn)
            for name, select in views.items():
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    plan = manager.register_view(f"CREATE VIEW {name} AS {select}", accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"])
                self.assertEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC, (version, name))
                self.assertTrue(any(d.code == "COLLATION_KEY_FALLBACK" for d in plan.strategy_diagnostics), (version, name))
                cur.execute(f"CREATE VIEW live_{name} AS {select}")
            conn.commit()

            def check(step: str) -> None:
                for name in views:
                    cur.execute(f"SELECT * FROM {name}")
                    mv = sorted(cur.fetchall(), key=repr)
                    cur.execute(f"SELECT * FROM live_{name}")
                    self.assertEqual(mv, sorted(cur.fetchall(), key=repr), f"{version} {step} {name}")

            check("initial")
            for statement in (
                """INSERT INTO ta VALUES (0, 1, 'CC', '"A"')""",
                "INSERT INTO ta VALUES (3, 2, 'cC ', '\"a\"')",
                "UPDATE ta SET s = 'Q' WHERE id = 2",
                "DELETE FROM ta WHERE id = 1",
            ):
                cur.execute(statement)
                conn.commit()
                check(statement)
        finally:
            try:
                conn.rollback()
                cur.execute(f"DROP DATABASE IF EXISTS {database}")
                conn.commit()
            except Exception:  # noqa: BLE001 - cleanup must not hide the test result
                pass
            conn.close()

    def _one_table(
        self, conn: Any, word: str, type_name: str, type_sql: str, rows: List[str], inserts: List[str], update: str, *, quote: bool = False
    ) -> None:
        cur = conn.cursor()
        database = f"p499b_{uuid.uuid4().hex[:8]}"
        cur.execute(f"CREATE DATABASE {database}")
        cur.execute(f"USE {database}")
        try:
            cur.execute(f"CREATE TABLE t (id INT PRIMARY KEY, `{word}` {type_sql})")
            cur.execute(f"INSERT INTO t VALUES (1, {rows[0]}), (2, {rows[1]})")
            conn.commit()
            views: Dict[str, Tuple[str, str, bool]] = {}
            column = f"`{word}`" if quote else word
            for shape, (template, only) in _NATIVE_SHAPES.items():
                if only is not None and type_name not in only:
                    continue
                if quote and shape == "bare":
                    continue  # a quoted bare column is no statement reading
                key = template.format(k=column)
                views[f"v_{shape}"] = (f"SELECT {key} AS x, COUNT(*) AS n FROM t GROUP BY {key}", shape, (shape, type_name) in _HELD_IN_NATIVE)
            if not quote:
                qualified = f"SELECT {word}.`{word}` AS x, COUNT(*) AS n FROM t AS {word} GROUP BY {word}.`{word}`"
                views["v_qualified"] = (qualified, "qualified", type_name in ("varchar", "varchar_bin", "enum", "set"))
            manager = MaterializedViewManager(conn)
            for name, (select, shape, held) in views.items():
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    plan = manager.register_view(f"CREATE VIEW {name} AS {select}", accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"])
                if held:
                    self.assertEqual(plan.strategy, MaintenanceStrategy.ATOMIC_QUERY_SYNC, (name, type_name))
                    self.assertTrue(
                        any(d.code == "COLLATION_KEY_FALLBACK" for d in plan.strategy_diagnostics),
                        (name, type_name, plan.strategy_diagnostics),
                    )
                cur.execute(f"CREATE VIEW live_{name} AS {select}")
            conn.commit()

            def check(step: str) -> None:
                for name in views:
                    cur.execute(f"SELECT * FROM {name}")
                    mv = sorted(cur.fetchall(), key=repr)
                    cur.execute(f"SELECT * FROM live_{name}")
                    self.assertEqual(mv, sorted(cur.fetchall(), key=repr), f"{step} {name} {type_name}")

            check("initial")
            for i, value in enumerate(inserts):
                cur.execute(f"INSERT INTO t VALUES ({10 + i}, {value})")
                conn.commit()
                check(f"insert {value}")
            cur.execute(f"UPDATE t SET `{word}` = {update} WHERE id = 2")
            conn.commit()
            check("update")
            cur.execute("DELETE FROM t WHERE id = 1")
            conn.commit()
            check("delete")
            cur.execute(f"INSERT INTO t VALUES (99, {inserts[0]})")
            conn.rollback()
            check("rollback")
        finally:
            try:
                conn.rollback()
                cur.execute(f"DROP DATABASE IF EXISTS {database}")
                conn.commit()
            except Exception:  # noqa: BLE001 - cleanup must not hide the test result
                pass


if __name__ == "__main__":
    unittest.main()

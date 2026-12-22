"""MySQL/MariaDB refusal and code-generation rules, decided without a server.

Each rule is exercised natively (with the live view as oracle) by
``test_mysql_storage_and_session_dependence.py``; these tests pin the same rules where no database is needed,
so the curated mutants of ``mutation_testing.py`` (a SQLite-only runner) can show each rule is guarded.
"""
from __future__ import annotations

import dataclasses
import unittest
import warnings
from typing import Optional

from matview import MaterializedViewManager, generate_materialized_view, parse_table_schema, parse_view_definition
from matview.binding import BoundView, FunctionRef, RelationRef
from matview.engines import Dialect, EngineLimitationError, EngineSubdialect, UnsupportedMaterializedViewError
from matview.manager import _refuse_unsafe_mysql_dependencies
from matview.nondeterminism import first_nondeterministic_use, session_settings_a_view_may_read


def _bound(engine: str = "mysql", *, tables=(("db", "t", "InnoDB"),), functions=()) -> BoundView:
    return BoundView(
        engine=engine, server_version="8.4.0", canonical_sql="select 1", outputs=(),
        relations=tuple(RelationRef(s, n, "table", e) for s, n, e in tables) + (RelationRef("db", "v", "view"),),
        relations_complete=True, base_reads=(), column_reads_complete=True, functions=tuple(functions), settings=(),
    )


class StorageEngineAndFunctionRefusals(unittest.TestCase):
    def test_innodb_is_accepted_whatever_its_case(self) -> None:
        for engine in ("InnoDB", "INNODB", "innodb"):
            for product in ("mysql", "mariadb"):
                _refuse_unsafe_mysql_dependencies("mv", _bound(product, tables=(("db", "t", engine),)))

    def test_every_other_engine_and_an_unreported_one_is_refused(self) -> None:
        for engine in ("MyISAM", "MEMORY", "CSV", "ARCHIVE", "BLACKHOLE", "Aria", "ROCKSDB", "", None):
            with self.subTest(engine=engine), self.assertRaises(UnsupportedMaterializedViewError) as caught:
                _refuse_unsafe_mysql_dependencies("mv", _bound(tables=(("db", "ok", "InnoDB"), ("db", "t", engine))))
            message = str(caught.exception)
            self.assertIn("`db`.`t` ENGINE=InnoDB", message)
            self.assertIn("ROLLBACK", message)
            self.assertNotIn("`db`.`ok`", message, "only the offending table is named")

    def test_other_products_have_no_storage_engine(self) -> None:
        for product in ("sqlite", "postgres"):
            _refuse_unsafe_mysql_dependencies("mv", _bound(product, tables=(("main", "t", None),)))

    def test_a_not_deterministic_function_is_refused_and_a_deterministic_one_is_not(self) -> None:
        def call(volatility: Optional[str]) -> None:
            _refuse_unsafe_mysql_dependencies("mv", _bound(functions=(FunctionRef("db", "f", volatility, False),)))

        for ok in ("deterministic", None):
            call(ok)
        with self.assertRaises(UnsupportedMaterializedViewError) as caught:
            call("volatile")
        self.assertIn("db.f", str(caught.exception))
        self.assertIn("NOT DETERMINISTIC", str(caught.exception))
        self.assertIn("DETERMINISTIC", str(caught.exception).split("Remedy:")[1])


class SessionSettingClassification(unittest.TestCase):
    """What lc_time_names and default_week_format can reach (measured natively on MySQL 8.4 and MariaDB 11.8)."""

    @staticmethod
    def _refused(sql: str) -> bool:
        return first_nondeterministic_use(f"SELECT {sql} FROM t", Dialect.MYSQL) is not None

    def test_calls_the_settings_reach(self) -> None:
        for sql in (
            "DAYNAME(d)", "MONTHNAME(d)", "WEEK(d)", "EXTRACT(WEEK FROM d)", "DATE_FORMAT(d, '%W')", "DATE_FORMAT(d, '%a')",
            "DATE_FORMAT(d, '%b')", "DATE_FORMAT(d, '%M')", "DATE_FORMAT(d, '%Y %W')", "DATE_FORMAT(d, '%%%W')",
            "DATE_FORMAT(d, fmt)", "DATE_FORMAT(d, CONCAT('%', 'W'))", "DATE_FORMAT(d, '%' 'W')", "DATE_FORMAT(d, '%Y ' '%M')", "DATE_FORMAT(d, CONCAT('%Y', fmt))", "MAX(DAYNAME(d))",
            # A view's text, as MySQL prints it, carries the character set introducer (its specifiers are unconverted).
            "date_format(`t`.`d`, _utf8mb4'%W')", "date_format(`t`.`d`, _utf8mb4'%M')", "date_format(`t`.`d`, _utf8mb4'%a')",
        ):
            with self.subTest(sql=sql):
                self.assertTrue(self._refused(sql))

    def test_calls_they_cannot_reach_are_accepted(self) -> None:
        for sql in (
            "WEEK(d, 0)", "WEEK(d, mode)", "EXTRACT(YEAR FROM d)", "EXTRACT(MONTH FROM d)", "YEARWEEK(d)", "WEEKOFYEAR(d)",
            "DATE_FORMAT(d, '%Y-%m-%d %H:%i:%s')", "DATE_FORMAT(d, '%p %j %w %U %u %V %v %x %X %c %e %y %D %T %r %f')",
            "DATE_FORMAT(d, '%%W %%M')", "DATE_FORMAT(d, '%Y' '-%m')", "DATE_FORMAT(d, CONCAT('%Y', '-%i'))", "date_format(`t`.`d`, _utf8mb4'%Y-%m %i')", "TIME_FORMAT(t, '%p %h')", "STR_TO_DATE(s, '%W')", "FORMAT(x, 2)",
        ):
            with self.subTest(sql=sql):
                self.assertFalse(self._refused(sql))

    def test_the_message_names_the_settings_and_a_remedy(self) -> None:
        use = first_nondeterministic_use("SELECT DAYNAME(d) FROM t", Dialect.MYSQL)
        assert use is not None
        text = use.mitigation
        for needle in ("lc_time_names", "ELT(WEEKDAY(c) + 1"):
            self.assertIn(needle, text)
        week = first_nondeterministic_use("SELECT WEEK(d) FROM t", Dialect.MYSQL)
        assert week is not None
        self.assertIn("WEEK(c, 0)", week.mitigation)


class GeneratedCode(unittest.TestCase):
    _SCHEMA = "CREATE TABLE t (id INT PRIMARY KEY, bo BOOLEAN, v INT);"

    def _plan(self, select: str):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return generate_materialized_view(
                self._SCHEMA, f"CREATE VIEW mv AS {select}", dialect="mysql:8.4", accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"],
            )

    def test_a_low_precedence_group_key_is_parenthesized_before_is_null(self) -> None:
        for key in ("NOT bo", "bo OR v", "NOT v > 1"):
            with self.subTest(key=key):
                ddl = "\n".join(self._plan(f"SELECT {key} AS k, COUNT(*) AS c, SUM(v) AS s FROM t GROUP BY {key}").trigger_ddls)
                self.assertNotRegex(ddl, r"(?<![(])NOT NEW\.bo IS NULL|IF\(NEW\.bo OR NEW\.v IS NULL")
                self.assertIn(" IS NULL", ddl)
                self.assertRegex(ddl, r"IF\(\([^()]*(?:NEW\.\w+)[^()]*\) IS NULL")

    def test_the_update_skip_comparison_parenthesizes_low_precedence_expressions(self) -> None:
        ddl = "\n".join(self._plan(
            "SELECT NOT bo AS k, bo OR v AS j, COUNT(*) AS c, AVG(v) AS a FROM t GROUP BY NOT bo, bo OR v"
        ).trigger_ddls)
        self.assertIn("(NOT OLD.bo) <=> (NOT NEW.bo)", ddl)
        self.assertIn("(OLD.bo OR OLD.v) <=> (NEW.bo OR NEW.v)", ddl)
        self.assertNotRegex(ddl, r"[^(]OLD\.bo OR OLD\.v <=>|[^(]NOT OLD\.bo <=>")

    def test_maintenance_tables_are_innodb_whatever_the_default_engine(self) -> None:
        plan = self._plan("SELECT bo, COUNT(*) AS c, MIN(v) AS m FROM t GROUP BY bo")
        for ddl in (plan.backing_table_ddl, *plan.auxiliary_table_ddls):
            self.assertIn("ENGINE=InnoDB", ddl)


class GroupByTrue(unittest.TestCase):
    """``GROUP BY TRUE`` is select-list position 1 on MariaDB (measured on 11.8) and a constant on MySQL."""

    _SCHEMA = "CREATE TABLE t (id INT PRIMARY KEY, g INT, x INT);"

    def _store_columns(self, dialect: str, select: str) -> list:
        import sqlglot
        from sqlglot import exp

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                plan = generate_materialized_view(
                    self._SCHEMA, f"CREATE VIEW mv AS {select}", dialect=dialect, ignore_limitations=True
                )
            except ValueError as exc:  # the compiler's own check that a selected column is grouped
                self.fail(f"{select!r} did not compile: {exc}")
        return [c.name.lower() for c in sqlglot.parse_one(plan.backing_table_ddl, read="mysql").find_all(exp.ColumnDef)]

    def test_mariadb_groups_by_the_first_select_item(self) -> None:
        columns = self._store_columns("mariadb:11.8", "SELECT x, COUNT(*) AS n FROM t GROUP BY TRUE")
        self.assertIn("x", columns)
        self.assertFalse([c for c in columns if c.startswith("__mv_grp_")], columns)

    def test_mysql_groups_by_a_constant(self) -> None:
        columns = self._store_columns("mysql:8.4", "SELECT g, COUNT(*) AS n FROM t GROUP BY g, TRUE")
        self.assertTrue([c for c in columns if c.startswith("__mv_grp_")], columns)


class HavingOnSpellingVariantKey(unittest.TestCase):
    """MariaDB evaluates a HAVING without aggregates on each row of a SELECT but on the first row of a group when
    the query fills a table (measured on 11.8), so a predicate telling the spellings of a collation-merged key
    apart cannot be reproduced; MySQL keeps such views. Native counterpart: test_mysql_storage_and_session_dependence."""

    _SCHEMA = (
        "CREATE TABLE t (id INT PRIMARY KEY, g INT, x INT, cs VARCHAR(20) COLLATE utf8mb4_unicode_ci, "
        "cs2 VARCHAR(20) COLLATE utf8mb4_unicode_ci, nb VARCHAR(20) COLLATE utf8mb4_nopad_bin, b VARBINARY(10), "
        "u_id INT); CREATE TABLE u (id INT PRIMARY KEY, w INT);"
    )
    _TELLING_APART = (
        "SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING BINARY cs = 'a '",
        "SELECT cs, COUNT(*) AS n FROM t GROUP BY cs HAVING BINARY cs = 'a '",
        "SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING LENGTH(cs) > 1",
        "SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING cs LIKE 'a'",
        "SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING cs = 'a' COLLATE utf8mb4_bin",
        "SELECT COUNT(*) AS n FROM t GROUP BY cs, cs2 HAVING cs = cs2",
        "SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING cs = CONCAT('a', '')",
        "SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING cs IN (SELECT 'a')",
        "SELECT COUNT(*) AS n FROM t GROUP BY t.cs HAVING BINARY t.cs = 'a '",
        "SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING (BINARY cs = 'a ' OR g > 1) AND COUNT(*) > 0",
        "SELECT COUNT(*) AS n FROM t GROUP BY LOWER(cs) HAVING LENGTH(LOWER(cs)) > 1",
        # The key named through its select alias, a group-by alias or position, an alias of an expression, an
        # alias of another key; over a derived table or a join.
        "SELECT cs AS c, COUNT(*) AS n FROM t GROUP BY cs HAVING BINARY c = 'a '",
        "SELECT cs AS c, COUNT(*) AS n FROM t GROUP BY c HAVING BINARY c = 'a '",
        "SELECT cs AS c, COUNT(*) AS n FROM t GROUP BY 1 HAVING LENGTH(c) > 1",
        "SELECT cs AS C, COUNT(*) AS n FROM t GROUP BY cs HAVING BINARY c = 'a '",
        "SELECT LOWER(cs) AS lc, COUNT(*) AS n FROM t GROUP BY lc HAVING LENGTH(lc) > 1",
        "SELECT cs, cs2 AS q, COUNT(*) AS n FROM t GROUP BY cs, cs2 HAVING LENGTH(q) > 1",
        "SELECT cs AS q, cs2 AS cs, COUNT(*) AS n FROM t GROUP BY q, cs2 HAVING BINARY cs = 'a '",
        "SELECT d.cs, COUNT(*) AS n FROM (SELECT cs FROM t) d GROUP BY d.cs HAVING BINARY d.cs = 'a '",
        "SELECT t.cs, COUNT(*) AS n FROM t JOIN u ON u.id = t.u_id GROUP BY t.cs HAVING BINARY t.cs = 'a '",
        "SELECT t.cs AS c, COUNT(*) AS n FROM t JOIN u ON u.id = t.u_id GROUP BY t.cs HAVING BINARY c = 'a '",
    )
    _SAME_FOR_EVERY_SPELLING = (
        "SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING cs = 'a'",
        "SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING 'a' < cs AND cs IS NOT NULL AND cs <> 'b'",
        "SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING cs IN ('a', 'b') OR cs BETWEEN 'x' AND 'z'",
        "SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING COUNT(*) > 1 AND MAX(LENGTH(cs)) > 1",
        "SELECT COUNT(*) AS n FROM t GROUP BY cs",
        "SELECT COUNT(*) AS n FROM t GROUP BY LOWER(cs) HAVING LOWER(cs) = 'a '",
        "SELECT cs AS c, COUNT(*) AS n FROM t GROUP BY cs HAVING c = 'a' AND n > 1",
        # An alias is read before a base column of the same name: this ``cs`` is the integer g, ``q`` the NO PAD nb.
        "SELECT g AS cs, COUNT(*) AS n FROM t GROUP BY g HAVING BINARY cs = 'a '",
        "SELECT nb AS q, cs AS nb, COUNT(*) AS n FROM t GROUP BY q, cs HAVING BINARY q = 'a '",
        # Every row of a group is spelled alike: NO PAD binary collation, byte strings, numbers.
        "SELECT COUNT(*) AS n FROM t GROUP BY nb HAVING BINARY nb = 'a ' AND LENGTH(nb) > 1",
        "SELECT COUNT(*) AS n FROM t GROUP BY b HAVING b = 'a ' AND LENGTH(b) = 2",
        "SELECT COUNT(*) AS n FROM t GROUP BY g HAVING g + 0 > 1 AND CAST(g AS CHAR) = '2'",
    )

    def _compile(self, dialect: str, select: str) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            generate_materialized_view(self._SCHEMA, f"CREATE VIEW mv AS {select}", dialect=dialect, ignore_limitations=True)

    def _assert_registers(self, dialect: str, select: str) -> None:
        try:
            self._compile(dialect, select)
        except UnsupportedMaterializedViewError as refused:
            self.fail(f"{select!r} was refused on {dialect}: {refused}")

    def test_mariadb_refuses_a_predicate_that_tells_spellings_apart_and_names_the_remedy(self) -> None:
        for select in self._TELLING_APART:
            with self.subTest(select=select), self.assertRaises(UnsupportedMaterializedViewError) as refused:
                self._compile("mariadb:11.8", select)
            self.assertIn("utf8mb4_nopad_bin", str(refused.exception))
            self.assertIn("reading the view instead of in HAVING", str(refused.exception))

    def test_mariadb_keeps_a_predicate_every_spelling_answers_alike(self) -> None:
        for select in self._SAME_FOR_EVERY_SPELLING:
            with self.subTest(select=select):
                self._assert_registers("mariadb:11.8", select)

    def test_mysql_keeps_every_one_of_them(self) -> None:
        for select in self._TELLING_APART + self._SAME_FOR_EVERY_SPELLING:
            with self.subTest(select=select):
                self._assert_registers("mysql:8.4", select)


class ZeroWidthGroupKey(unittest.TestCase):
    """The server reports the literal NULL as VARBINARY(0); no index can hold a zero-width column (error 1167)."""

    _SCHEMA = "CREATE TABLE t (id INT PRIMARY KEY, g INT, x INT);"

    def _indexed_columns(self, key_type: str) -> list:
        from dataclasses import replace

        from matview import parse_table_schema, parse_view_definition

        schemas = parse_table_schema(self._SCHEMA, dialect=Dialect.MYSQL)
        spec = parse_view_definition(
            "CREATE VIEW mv AS SELECT g, NULL AS k, COUNT(*) AS n FROM t GROUP BY g, k",
            dialect=Dialect.MYSQL, known_tables={"t"},
        )
        spec = replace(spec, native_result_types=(("g", "int"), ("k", key_type), ("n", "bigint")))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            plan = generate_materialized_view(schemas, spec, dialect="mysql:8.4", ignore_limitations=True)
        return [ddl for ddl in plan.index_ddls if ddl.startswith("CREATE INDEX")]

    def test_a_zero_width_key_column_gets_no_index_and_a_wider_one_does(self) -> None:
        for zero in ("varbinary(0)", "VARBINARY(0)", "binary(0)", "char(0)", "varchar(0)"):
            with self.subTest(type=zero):
                indexes = self._indexed_columns(zero)
                self.assertTrue(indexes, "the other group column is still indexed")
                self.assertFalse([ddl for ddl in indexes if "k" in ddl.split("(", 1)[1]], indexes)
        for wide in ("varbinary(1)", "char(10)", "int"):
            with self.subTest(type=wide):
                self.assertTrue([ddl for ddl in self._indexed_columns(wide) if "k" in ddl.split("(", 1)[1]])


class SqlBigResultHint(unittest.TestCase):
    """``SELECT SQL_BIG_RESULT`` (the sort-based GROUP BY that avoids MySQL's broken TempTable path for MIN/MAX over
    a TIMESTAMP) is spliced into the view's own text: it must land right after the ``SELECT`` keyword."""

    _SCHEMA = "CREATE TABLE t (id INT PRIMARY KEY, g INT, x INT, ts TIMESTAMP NULL);"

    @staticmethod
    def _statements(select: str):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            plan = generate_materialized_view(
                SqlBigResultHint._SCHEMA, f"CREATE VIEW mv AS {select}", dialect="mysql:8.4", ignore_limitations=True
            )
        for field, value in vars(plan).items():
            for item in value if isinstance(value, (list, tuple)) else [value]:
                if isinstance(item, str):
                    yield field, item

    def _assert_hint_follows_select(self, select: str) -> int:
        from sqlglot import TokenType, tokenize

        hints = 0
        for field, sql in self._statements(select):
            tokens = tokenize(sql, read="mysql")
            for before, token in zip(tokens, tokens[1:]):
                if token.text.upper() == "SQL_BIG_RESULT":
                    hints += 1
                    self.assertEqual(before.token_type, TokenType.SELECT, (field, sql))
                    self.assertEqual(before.text.upper(), "SELECT", (field, sql))
        return hints

    def test_the_hint_is_spliced_after_the_whole_select_keyword(self) -> None:
        # The table has a TIMESTAMP column, so every MIN/MAX under GROUP BY of a query-synced view is hinted.
        for select in (
            "SELECT g, ANY_VALUE(x) AS a, MIN(id) AS m FROM t GROUP BY g, id",
            "SELECT g, MAX(x) AS m, MAX(ts) AS mt FROM t GROUP BY g",
            "select g, any_value(x) as a, min(id) as m from t group by g, id",
            "SELECT g, MIN(x) AS m, ROW_NUMBER() OVER (ORDER BY g) AS r FROM t GROUP BY g",
            "SELECT g, MIN(x) AS m FROM t GROUP BY g ORDER BY m LIMIT 3",
        ):
            with self.subTest(select=select):
                self.assertGreater(self._assert_hint_follows_select(select), 0)

    def _hint_tokens(self, select: str) -> list:
        """Per generated statement that holds the hint keyword: the (keyword before, keyword after) pairs."""
        from sqlglot import TokenType, tokenize

        out = []
        for _field, sql in self._statements(select):
            tokens = tokenize(sql, read="mysql")
            for i, token in enumerate(tokens):
                if len(tokens) > 1 and token.token_type != TokenType.IDENTIFIER and token.text.upper() == "SQL_BIG_RESULT":
                    out.append(
                        (
                            tokens[i - 1].text.upper(),
                            tokens[i + 1].text.upper() if i + 1 < len(tokens) else "",
                        )
                    )
        return out

    def test_a_hint_the_view_already_carries_is_not_doubled(self) -> None:
        pairs = self._hint_tokens("SELECT SQL_BIG_RESULT g, MIN(ts) AS m FROM t GROUP BY g")
        self.assertTrue(pairs)
        for before, after in pairs:
            self.assertEqual(before, "SELECT")
            self.assertNotEqual(after, "SQL_BIG_RESULT", "the keyword is written once")

    def test_a_column_spelled_like_the_hint_does_not_stand_in_for_it(self) -> None:
        schema = "CREATE TABLE t (id INT PRIMARY KEY, `sql_big_result` INT, ts TIMESTAMP NULL);"
        # a window function keeps the view's own text in the statements (the hint is spliced into that text)
        select = (
            "SELECT `sql_big_result`, MIN(ts) AS m, ROW_NUMBER() OVER (ORDER BY `sql_big_result`) AS r "
            "FROM t GROUP BY `sql_big_result`"
        )
        saved, SqlBigResultHint._SCHEMA = SqlBigResultHint._SCHEMA, schema
        try:
            pairs = self._hint_tokens(select)
        finally:
            SqlBigResultHint._SCHEMA = saved
        self.assertTrue(pairs, "the quoted column is a column: the view still needs the hint")
        for before, _after in pairs:
            self.assertEqual(before, "SELECT")


class MinMaxColumnTypeBySource(unittest.TestCase):
    """The type of a stored MIN/MAX on MySQL: the column's own type when the value is read straight from the table
    or from a recursive CTE / set-operation CTE or derived table, BIGINT (the widened type) from a single-SELECT
    CTE or derived table and from an expression. Measured natively (test_native_result_types.py); this pins that
    the planner picks the measured type from the view text."""

    _SCHEMA = (
        "CREATE TABLE t (id INT PRIMARY KEY, g INT, a TINYINT, z TINYINT);"
        "CREATE TABLE u (id INT PRIMARY KEY, g INT, a TINYINT);"
    )
    _REC = "WITH RECURSIVE c(g, a, z) AS (SELECT g, a, z FROM t UNION ALL SELECT g, a, z FROM c WHERE a < 0) "
    _SET = "WITH c AS (SELECT g, a, a AS z FROM t UNION ALL SELECT g, a, a FROM u) "

    CASES = (
        ("table", "SELECT g, MIN(a) AS m FROM t GROUP BY g", "TINYINT"),
        ("single-select cte", "WITH c AS (SELECT g, a FROM t) SELECT g, MIN(a) AS m FROM c GROUP BY g", "BIGINT"),
        ("single-select derived", "SELECT d.g, MIN(d.a) AS m FROM (SELECT g, a FROM t) d GROUP BY d.g", "BIGINT"),
        ("recursive cte", _REC + "SELECT g, MIN(a) AS m FROM c GROUP BY g", "TINYINT"),
        ("recursive cte, qualified", _REC + "SELECT c.g, MIN(c.a) AS m FROM c GROUP BY c.g", "TINYINT"),
        ("recursive cte, quoted", _REC + "SELECT c.g, MIN(`c`.`a`) AS m FROM c GROUP BY c.g", "TINYINT"),
        ("recursive cte, aliased", _REC + "SELECT x.g, MIN(x.a) AS m FROM c x GROUP BY x.g", "TINYINT"),
        ("recursive cte, joined, qualified", _REC + "SELECT c.g, MIN(c.a) AS m FROM c JOIN u ON c.g = u.g GROUP BY c.g", "TINYINT"),
        ("recursive keyword, not recursive", "WITH RECURSIVE c(g, a) AS (SELECT g, a FROM t) SELECT g, MIN(a) AS m FROM c GROUP BY g", "BIGINT"),
        ("recursive cte, expression", _REC + "SELECT g, MIN(a + 0) AS m FROM c GROUP BY g", "BIGINT"),
        ("set-operation cte", _SET + "SELECT g, MIN(a) AS m FROM c GROUP BY g", "TINYINT"),
        ("set-operation cte, qualified", _SET + "SELECT c.g, MIN(c.a) AS m FROM c GROUP BY c.g", "TINYINT"),
        ("set-operation cte, joined", _SET + "SELECT c.g, MIN(c.a) AS m FROM c JOIN t ON c.g = t.g GROUP BY c.g", "TINYINT"),
        ("set-operation derived", "SELECT d.g, MIN(d.a) AS m FROM (SELECT g, a FROM t UNION ALL SELECT g, a FROM u) d GROUP BY d.g", "TINYINT"),
        ("set-operation derived, unqualified", "SELECT g, MIN(a) AS m FROM (SELECT g, a FROM t UNION ALL SELECT g, a FROM u) d GROUP BY g", "TINYINT"),
        ("set-operation derived, parenthesised", "SELECT d.g, MIN(d.a) AS m FROM ((SELECT g, a FROM t UNION ALL SELECT g, a FROM u)) d GROUP BY d.g", "TINYINT"),
    )

    def test_the_stored_type_follows_the_source_of_the_value(self) -> None:
        import sqlglot

        for label, select, expected in self.CASES:
            with self.subTest(label), warnings.catch_warnings():
                warnings.simplefilter("ignore")
                plan = generate_materialized_view(
                    self._SCHEMA, f"CREATE VIEW mv AS {select}", dialect="mysql:8.4", ignore_limitations=True
                )
                ddl = sqlglot.parse_one(plan.backing_table_ddl, read="mysql")
                kinds = [cd.args["kind"].sql("mysql") for cd in ddl.find_all(sqlglot.exp.ColumnDef) if cd.name == "m"]
                self.assertEqual(kinds, [expected])


class GroupKeyColumnCollation(unittest.TestCase):
    """The stored column of a character group key compares like the key does in the original view: it is declared
    with the character set and collation of the column the key derives from, and with none of its own when the
    key is not character data or derives from no single column."""

    _SCHEMAS = {
        "mysql:8.4": (
            "CREATE TABLE t (id INT PRIMARY KEY, g INT, a VARCHAR(20) COLLATE utf8mb4_0900_ai_ci,"
            " b CHAR(5) CHARACTER SET latin1 COLLATE latin1_swedish_ci, c TINYTEXT COLLATE utf8mb4_0900_as_cs,"
            " d VARCHAR(10) COLLATE utf8mb4_bin, e VARBINARY(10), f VARCHAR(10), n INT);"
        ),
        "mariadb:11.4": (
            "CREATE TABLE t (id INT PRIMARY KEY, g INT, a VARCHAR(20) COLLATE utf8mb4_general_ci,"
            " b CHAR(5) CHARACTER SET latin1 COLLATE latin1_swedish_ci, c TINYTEXT COLLATE utf8mb4_unicode_ci,"
            " d VARCHAR(10) COLLATE utf8mb4_bin, e VARBINARY(10), f VARCHAR(10), n INT);"
        ),
    }

    def _key_column(self, dialect: str, key: str) -> str:
        import sqlglot

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            plan = generate_materialized_view(
                self._SCHEMAS[dialect],
                f"CREATE VIEW mv AS SELECT {key} AS k, COUNT(*) AS cnt FROM t GROUP BY {key}",
                dialect=dialect,
                ignore_limitations=True,
            )
        ddl = sqlglot.parse_one(plan.backing_table_ddl, read="mysql")
        (column,) = [cd for cd in ddl.find_all(sqlglot.exp.ColumnDef) if cd.name == "k"]
        return column.sql("mysql")

    def test_a_character_key_keeps_the_collation_of_its_column(self) -> None:
        for dialect, a_coll, c_coll in (
            ("mysql:8.4", "utf8mb4_0900_ai_ci", "utf8mb4_0900_as_cs"),
            ("mariadb:11.4", "utf8mb4_general_ci", "utf8mb4_unicode_ci"),
        ):
            expected = {
                "a": f"k VARCHAR(20) CHARACTER SET utf8mb4 COLLATE {a_coll}",
                "b": "k CHAR(5) CHARACTER SET latin1 COLLATE latin1_swedish_ci",
                "c": f"k TINYTEXT CHARACTER SET utf8mb4 COLLATE {c_coll}",
                "d": "k VARCHAR(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin",
                "UPPER(a)": f"k VARCHAR(191) CHARACTER SET utf8mb4 COLLATE {a_coll}",
                f"CASE WHEN g > 1 THEN a ELSE 'z' END": f"k VARCHAR(191) CHARACTER SET utf8mb4 COLLATE {a_coll}",
                "a COLLATE utf8mb4_bin": "k VARCHAR(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin",
            }
            for key, want in expected.items():
                with self.subTest(dialect=dialect, key=key):
                    self.assertEqual(self._key_column(dialect, key), want)

    def test_a_key_that_is_not_character_data_or_derives_from_no_column_has_no_collation_of_its_own(self) -> None:
        for dialect in self._SCHEMAS:
            expected = {
                "e": "k VARBINARY(10)",
                "f": "k VARCHAR(10)",
                "n": "k INT",
                "n + 1": "k BIGINT",
                "'x'": "k VARCHAR(191)",
            }
            for key, want in expected.items():
                with self.subTest(dialect=dialect, key=key):
                    self.assertEqual(self._key_column(dialect, key), want)


if __name__ == "__main__":
    unittest.main()


class SchemaSignature(unittest.TestCase):
    """What the drift signature of a MySQL/MariaDB view covers (decided without a server)."""

    _SCHEMA = "CREATE TABLE t (id INT PRIMARY KEY, g VARCHAR(10));"

    def _signature(self, schemas) -> str:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            plan = generate_materialized_view(
                self._SCHEMA, "CREATE VIEW mv AS SELECT MIN(g) AS m FROM t", dialect="mysql:8.4",
                accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"],
            )
        manager = MaterializedViewManager.__new__(MaterializedViewManager)
        manager.dialect = Dialect.MYSQL
        manager.subdialect = EngineSubdialect.MYSQL
        return manager._compute_signature(plan, schemas)

    def test_a_columns_declared_collation_is_part_of_it(self) -> None:
        # The catalog path of the drivers SQLAlchemy does not wrap reports the collation only in this field:
        # a column converted to another collation must not leave the signature (and the drift check) unchanged.
        table = parse_table_schema(self._SCHEMA, dialect=Dialect.MYSQL)["t"]

        def with_collation(collation: Optional[str]):
            columns = {n: (dataclasses.replace(c, collation=collation) if n == "g" else c) for n, c in table.columns.items()}
            return {"t": dataclasses.replace(table, columns=columns)}

        signatures = {c: self._signature(with_collation(c)) for c in (None, "UTF8MB4_0900_AI_CI", "UTF8MB4_0900_AS_CS", "UTF8MB4_BIN")}
        self.assertEqual(len(set(signatures.values())), len(signatures))
        self.assertEqual(self._signature(with_collation("UTF8MB4_BIN")), signatures["UTF8MB4_BIN"])

    def test_a_columns_visibility_is_part_of_it(self) -> None:
        # ``SELECT *`` returns the visible columns: making one visible (or invisible) changes the view.
        table = parse_table_schema(self._SCHEMA, dialect=Dialect.MYSQL)["t"]

        def with_invisible(invisible: bool):
            columns = {n: (dataclasses.replace(c, invisible=invisible) if n == "g" else c) for n, c in table.columns.items()}
            return {"t": dataclasses.replace(table, columns=columns)}

        self.assertNotEqual(self._signature(with_invisible(True)), self._signature(with_invisible(False)))


class PinnedSessionSettings(unittest.TestCase):
    """The row triggers of a registered view run with the registering session's div_precision_increment and
    group_concat_max_len and give the writer's back (native effect: test_mysql_storage_and_session_dependence)."""

    _SCHEMA = (
        "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL, ts TIMESTAMP NULL, "
        "f DOUBLE NOT NULL, fl FLOAT NOT NULL, n DECIMAL(10, 2) NOT NULL, KEY (g));"
    )
    _PINS = (("div_precision_increment", 2), ("group_concat_max_len", 300))

    def _plan(
        self, select: str, pins=_PINS, strict_dml: bool = True, dialect: str = "mysql:8.4", accept=(), schema=None
    ):
        spec = dataclasses.replace(
            parse_view_definition(f"CREATE VIEW mv AS {select}", dialect=Dialect.MYSQL),
            session_pins=pins,
            strict_dml=strict_dml,
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return generate_materialized_view(
                schema or self._SCHEMA, spec, dialect=dialect, accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER", *accept],
            )

    def _triggers(
        self, select: str, pins=_PINS, strict_dml: bool = True, dialect: str = "mysql:8.4", accept=()
    ) -> dict:
        return {
            " ".join(ddl.split()[2:3]): ddl for ddl in self._plan(select, pins, strict_dml, dialect, accept).trigger_ddls
        }

    def test_the_plan_carries_the_pins_the_statements_that_fill_the_view_run_under(self) -> None:
        # a bulk change or a population runs in the caller's session: it takes these, as the triggers do
        self.assertEqual(self._plan("SELECT g, SUM(v / 3) AS s FROM t GROUP BY g").session_pins, (("div_precision_increment", 2),))
        self.assertEqual(self._plan("SELECT g, SUM(v) AS s FROM t GROUP BY g").session_pins, ())
        self.assertEqual(
            self._plan("SELECT g, AVG(v) AS a, GROUP_CONCAT(v ORDER BY v) AS c FROM t GROUP BY g").session_pins, self._PINS
        )

    def test_each_after_trigger_sets_the_registered_values_and_restores_the_writers(self) -> None:
        triggers = self._triggers("SELECT g, SUM(v / 3) AS s, GROUP_CONCAT(v ORDER BY v) AS c FROM t GROUP BY g")
        self.assertEqual(len(triggers), 3)
        for name, ddl in triggers.items():
            with self.subTest(trigger=name):
                self.assertIn("DECLARE __mv_pin_1 INT DEFAULT @@SESSION.div_precision_increment;", ddl)
                self.assertIn("DECLARE __mv_pin_2 BIGINT UNSIGNED DEFAULT @@SESSION.group_concat_max_len;", ddl)
                for variable, index, value in (("div_precision_increment", 1, 2), ("group_concat_max_len", 2, 300)):
                    self.assertIn(
                        f"IF NOT (__mv_pin_{index} <=> {value}) THEN SET SESSION {variable} = {value}; END IF;", ddl
                    )
                    # restored after the statements and by the handler of a failing statement
                    self.assertEqual(ddl.count(f"SET SESSION {variable} = __mv_pin_{index};"), 3)
                self.assertIn("DECLARE EXIT HANDLER FOR 1260", ddl)
                self.assertIn("re-register with a larger one", ddl)
                self.assertLess(ddl.index("IF NOT (__mv_pin_1"), ddl.rindex("IF NOT (__mv_pin_1"), "set, then restored")

    def test_a_time_zone_pin_comes_with_the_session_pins(self) -> None:
        for name, ddl in self._triggers("SELECT id, ts, v / 3 AS q FROM t").items():
            with self.subTest(trigger=name):
                self.assertIn("DECLARE __mv_pin_1 VARCHAR(64) DEFAULT @@SESSION.time_zone;", ddl)
                self.assertIn("SET SESSION time_zone = '+00:00';", ddl)
                self.assertIn("DECLARE __mv_pin_2 INT DEFAULT @@SESSION.div_precision_increment;", ddl)

    def test_nothing_is_pinned_without_a_registering_session(self) -> None:
        for name, ddl in self._triggers("SELECT g, SUM(v / 3) AS s FROM t GROUP BY g", pins=()).items():
            with self.subTest(trigger=name):
                self.assertNotIn("__mv_pin", ddl)
                self.assertNotIn("1260", ddl)

    def test_only_the_settings_a_view_may_read_are_pinned(self) -> None:
        """A pin more than doubles a simple trigger, which the server keeps in memory for every table it opens: a
        view of copies, comparisons, sums, products, counts, extremes and the plain string and numeric functions
        has none; a quotient or AVG reads the division scale, GROUP_CONCAT (and JSON_ARRAYAGG) the concatenation
        length; any other node (a call) may read both. Only a view with a concatenation
        has the handler that turns a cut result into the matview message."""
        division, concat = "div_precision_increment", "group_concat_max_len"
        cases = (
            ("SELECT * FROM t", (), False),
            ("SELECT g, SUM(v * 2) AS s, COUNT(*) AS n, MIN(v) AS lo, MAX(v + 1) AS hi FROM t WHERE v > 1 AND g IN (1, 2) GROUP BY g", (), False),
            ("SELECT id, CASE WHEN v > 1 THEN -v ELSE COALESCE(g, 0) END AS c FROM t", (), False),
            ("SELECT id, ABS(v) AS a, UPPER(CAST(g AS CHAR)) AS u, LENGTH(CAST(v AS CHAR)) AS n FROM t WHERE CAST(g AS CHAR) LIKE '1%'", (), False),
            ("SELECT g, AVG(v) AS a FROM t GROUP BY g", (division,), False),
            ("SELECT g, SUM(v) / COUNT(*) AS a FROM t GROUP BY g", (division,), False),
            ("SELECT g, GROUP_CONCAT(v ORDER BY v) AS c FROM t GROUP BY g", (concat,), True),
            ("SELECT g, JSON_ARRAYAGG(v) AS c FROM t GROUP BY g", (concat,), True),
            ("SELECT g, SUM(v DIV 2) AS a FROM t GROUP BY g", (division, concat), False),
            ("SELECT id, ROW_NUMBER() OVER (ORDER BY id) AS r FROM t", (division, concat), False),
            ("SELECT id, (SELECT MAX(v) FROM t) AS m FROM t", (), False),
            ("SELECT id, BIT_COUNT(v) AS a FROM t", (division, concat), False),
        )
        for select, pinned, handled in cases:
            for name, ddl in self._triggers(select).items():
                with self.subTest(select=select, trigger=name):
                    for setting in (division, concat):
                        self.assertEqual(f"DEFAULT @@SESSION.{setting};" in ddl, setting in pinned, setting)
                    self.assertEqual("DECLARE EXIT HANDLER FOR 1260" in ddl, handled)

    _SETTINGS_SCHEMA = (
        "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL, f DOUBLE NOT NULL, fl FLOAT NOT NULL, "
        "n DECIMAL(10, 2) NOT NULL, s VARCHAR(20) NOT NULL);"
    )

    def _readable(self, select: str, *, mariadb: bool) -> frozenset:
        schemas = parse_table_schema(self._SETTINGS_SCHEMA, dialect=Dialect.MYSQL)
        return session_settings_a_view_may_read(select, {name.lower(): table for name, table in schemas.items()}, mariadb=mariadb)

    def test_the_statistical_aggregates_read_a_setting_only_on_mariadb_and_only_over_an_exact_argument(self) -> None:
        """MySQL 8.4 and 9.7 compute VAR_*, STDDEV_*, STD and VARIANCE in DOUBLE whatever the argument; MariaDB 10.11
        and 11.8 compute them over an INT or DECIMAL argument as a DECIMAL whose scale follows
        ``div_precision_increment`` (value and type), and over a DOUBLE or FLOAT column in DOUBLE. Neither engine
        lets ``group_concat_max_len`` matter. (Each claim was measured natively, see the native test of the
        pins.) A column is told by the declared type it resolves to, through derived tables and CTEs; any other
        argument is not provable and reads the setting on MariaDB."""
        division = frozenset({"div_precision_increment"})
        functions = ("VAR_POP", "VAR_SAMP", "VARIANCE", "STDDEV", "STDDEV_POP", "STDDEV_SAMP", "STD")
        cases = (
            # (select template, MariaDB reads the division scale)
            ("SELECT g, {fn}(v) AS x FROM t GROUP BY g", True),
            ("SELECT {fn}(n) AS x FROM t", True),
            ("SELECT id, {fn}(v) OVER (PARTITION BY g) AS x FROM t", True),
            ("SELECT g, {fn}(f) AS x FROM t GROUP BY g", False),
            ("SELECT g, {fn}(fl) AS x FROM t GROUP BY g", False),
            ("SELECT {fn}(f) AS x FROM t", False),
            ("SELECT id, {fn}(f) OVER (PARTITION BY g) AS x FROM t", False),
            ("SELECT g, {fn}(q.f) AS x FROM (SELECT g, f FROM t) q GROUP BY g", False),
            ("WITH c AS (SELECT g, f FROM t) SELECT g, {fn}(f) AS x FROM c GROUP BY g", False),
            ("SELECT g, {fn}(q.f) AS x FROM (SELECT g, f + 0 AS f FROM t) q GROUP BY g", True),
            ("SELECT g, {fn}(f * 2) AS x FROM t GROUP BY g", True),
            ("SELECT g, {fn}(CAST(v AS DOUBLE)) AS x FROM t GROUP BY g", True),
            ("SELECT g, {fn}(DISTINCT f) AS x FROM t GROUP BY g", True),
        )
        for template, mariadb_reads in cases:
            for function in functions:
                select = template.format(fn=function)
                with self.subTest(select=select):
                    self.assertEqual(self._readable(select, mariadb=False), frozenset())
                    self.assertEqual(self._readable(select, mariadb=True), division if mariadb_reads else frozenset())

    def test_a_statistical_aggregate_does_not_hide_what_else_the_view_reads(self) -> None:
        division, concat = "div_precision_increment", "group_concat_max_len"
        select = "SELECT g, VAR_POP(f) AS x, SUM(v / 3) AS q, GROUP_CONCAT(s ORDER BY id) AS c FROM t GROUP BY g"
        for mariadb in (False, True):
            self.assertEqual(self._readable(select, mariadb=mariadb), frozenset({division, concat}))
        self.assertEqual(
            self._readable("SELECT g, STDDEV(v) AS x, AVG(f) AS a FROM t GROUP BY g", mariadb=False), frozenset({division})
        )

    def test_a_window_a_subquery_a_set_operation_a_cte_and_a_limit_read_nothing_themselves(self) -> None:
        """They only shape the query; what they hold is still looked at (``walk`` visits it)."""
        division, concat = "div_precision_increment", "group_concat_max_len"
        cases = (
            ("SELECT id, SUM(v) OVER (PARTITION BY g ORDER BY id ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) AS r FROM t", ()),
            ("SELECT id, COUNT(*) OVER () AS r, MAX(v) OVER (PARTITION BY g) AS m FROM t", ()),
            ("SELECT id, (SELECT MAX(v) FROM t) AS m FROM t", ()),
            ("SELECT id FROM t WHERE v IN (SELECT v FROM t WHERE g > 1)", ()),
            ("SELECT g, SUM(v) AS s FROM (SELECT g, v FROM t) q GROUP BY g", ()),
            ("SELECT id, v FROM t UNION ALL SELECT id, v FROM t", ()),
            ("SELECT id FROM t UNION SELECT id FROM t", ()),
            ("SELECT id FROM t INTERSECT SELECT id FROM t", ()),
            ("SELECT id FROM t EXCEPT SELECT id FROM t", ()),
            ("WITH c AS (SELECT g, v FROM t) SELECT g, SUM(v) AS s FROM c GROUP BY g", ()),
            ("SELECT id, v FROM t LIMIT 5 OFFSET 2", ()),
            # what they hold is still read
            ("SELECT id, AVG(v) OVER (PARTITION BY g) AS r FROM t", (division,)),
            ("SELECT id, v / 3 AS q, SUM(v) OVER (PARTITION BY g) AS r FROM t", (division,)),
            ("SELECT id, (SELECT SUM(v / 3) FROM t) AS m FROM t", (division,)),
            ("SELECT id FROM t WHERE v > (SELECT AVG(v) FROM t)", (division,)),
            ("SELECT g, SUM(q) AS s FROM (SELECT g, v / 3 AS q FROM t) d GROUP BY g", (division,)),
            ("SELECT id, v / 3 FROM t UNION ALL SELECT id, v FROM t", (division,)),
            ("WITH c AS (SELECT g, GROUP_CONCAT(s) AS c FROM t GROUP BY g) SELECT g, c FROM c", (concat,)),
            ("SELECT id, v FROM t ORDER BY v / 3 LIMIT 5", (division,)),
            ("SELECT id, GROUP_CONCAT(s) OVER (PARTITION BY g) AS c FROM t", (concat,)),
            # a call nobody classified may read either
            ("SELECT id, ROW_NUMBER() OVER (ORDER BY id) AS r FROM t", (division, concat)),
            ("SELECT id, (SELECT BIT_COUNT(v) FROM t LIMIT 1) AS m FROM t", (division, concat)),
        )
        for select, reads in cases:
            for mariadb in (False, True):
                with self.subTest(select=select, mariadb=mariadb):
                    self.assertEqual(self._readable(select, mariadb=mariadb), frozenset(reads))

    def test_the_triggers_of_a_statistical_view_carry_the_pins_the_engine_reads(self) -> None:
        division = "DEFAULT @@SESSION.div_precision_increment;"
        concat = "DEFAULT @@SESSION.group_concat_max_len;"
        for select, mysql_pins, mariadb_pins in (
            ("SELECT g, STDDEV_POP(v) AS x, COUNT(*) AS n FROM t GROUP BY g", (), (division,)),
            ("SELECT g, VAR_SAMP(f) AS x FROM t GROUP BY g", (), ()),
            ("SELECT id, SUM(v) OVER (PARTITION BY g) AS r FROM t", (), ()),
            ("SELECT id, SUM(v) OVER (PARTITION BY g) AS r, v / 3 AS q FROM t", (division,), (division,)),
        ):
            for dialect, pins in (("mysql:8.4", mysql_pins), ("mariadb:11.8", mariadb_pins)):
                # a floating-point statistic is refused by default (plan-dependent last bits): the relaxed
                # reassociation opt-in is the route to the triggers this test reads
                triggers = self._triggers(select, dialect=dialect, accept=("FLOAT_REASSOCIATION_ALLOWED",))
                for name, ddl in triggers.items():
                    if "\nAFTER " not in ddl:  # the BEFORE triggers only lock the group row: nothing divides there
                        continue
                    with self.subTest(select=select, dialect=dialect, trigger=name):
                        self.assertEqual(division in ddl, division in pins)
                        self.assertNotIn(concat, ddl)

    def test_a_cut_concatenation_is_refused_with_the_message_only_under_a_strict_sql_mode(self) -> None:
        # In a strict INSERT or UPDATE the cut is error 1260; otherwise a warning, which a handler for the code
        # would also catch: the view stores the cut text, as a read of the view in that mode returns it.
        select = "SELECT g, GROUP_CONCAT(v ORDER BY v) AS c FROM t GROUP BY g"
        for name, ddl in self._triggers(select, strict_dml=True).items():
            with self.subTest(trigger=name, strict=True):
                self.assertIn("DECLARE EXIT HANDLER FOR 1260", ddl)
        for name, ddl in self._triggers(select, strict_dml=False).items():
            with self.subTest(trigger=name, strict=False):
                self.assertNotIn("1260", ddl)
                self.assertIn("DEFAULT @@SESSION.group_concat_max_len;", ddl)

    def test_a_view_over_a_virtual_generated_column_is_pinned(self) -> None:
        schema = "CREATE TABLE t (id INT PRIMARY KEY, v INT NOT NULL, q DECIMAL(10, 4) AS (v / 3) VIRTUAL);"
        for select in ("SELECT id, q FROM t", "SELECT * FROM t"):
            spec = dataclasses.replace(
                parse_view_definition(f"CREATE VIEW mv AS {select}", dialect=Dialect.MYSQL), session_pins=self._PINS
            )
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                plan = generate_materialized_view(
                    schema, spec, dialect="mysql:8.4", accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"]
                )
            for ddl in plan.trigger_ddls:
                with self.subTest(select=select):
                    self.assertIn("DEFAULT @@SESSION.div_precision_increment;", ddl)

    def test_a_rewritten_view_keeps_the_pins(self) -> None:
        # ``SELECT *`` is expanded, a derived table unwrapped: each rebuilds the view definition.
        for select in ("SELECT *, v / 3 AS q FROM t", "SELECT g, SUM(v / 3) AS s FROM (SELECT * FROM t) d GROUP BY g"):
            for name, ddl in self._triggers(select).items():
                if "\nAFTER " not in ddl:  # the BEFORE triggers only lock the group row: nothing divides there
                    continue
                with self.subTest(select=select, trigger=name):
                    self.assertIn("SET SESSION div_precision_increment = 2;", ddl)

    def test_the_aggregates_of_a_quotient_are_recomputed_by_the_engine_and_announced(self) -> None:
        """Only an aggregate that reads the digits of a quotient leaves the algebraic delta (a stored, rounded
        term cannot reproduce them on MySQL 8.4 and MariaDB 11.8): SUM, AVG, MIN, MAX and COUNT(DISTINCT) of
        an argument with a division. The announcement is the fixed lead phrase with the code, reason and cost."""
        recomputed = (
            ("SELECT g, SUM(v / 3) AS q FROM t GROUP BY g", "SUM(v / 3)"),
            ("SELECT g, AVG(v / 3) AS q FROM t GROUP BY g", "AVG(v / 3)"),
            ("SELECT g, MIN(v / 7) AS q FROM t GROUP BY g", "MIN(v / 7)"),
            ("SELECT g, MAX(v / 7) AS q FROM t GROUP BY g", "MAX(v / 7)"),
            ("SELECT g, COUNT(DISTINCT v / 7) AS q FROM t GROUP BY g", "COUNT(DISTINCT v / 7)"),
            (
                "SELECT g, SUM(CASE WHEN v > 2 THEN v / 3 END) AS q, COUNT(*) AS n FROM t GROUP BY g",
                "SUM(CASE WHEN v > 2 THEN v / 3 END)",
            ),
            ("SELECT SUM(v / 3) AS q FROM t", "SUM(v / 3)"),
        )
        algebraic = (
            "SELECT g, SUM(v * 3) AS q FROM t GROUP BY g",
            "SELECT g, SUM(v) / 3 AS q FROM t GROUP BY g",
            "SELECT g, COUNT(v / 3) AS q, COUNT(*) AS n FROM t GROUP BY g",
            "SELECT g, MAX(v) AS q FROM t GROUP BY g",
            "SELECT g, v / 3 AS q FROM t",
        )
        for select, aggregate in recomputed:
            with self.subTest(select=select):
                plan = self._plan(select)
                diag = [d for d in plan.strategy_diagnostics if d.code == "QUOTIENT_AGGREGATE_GROUP_RECOMPUTE"]
                self.assertEqual(len(diag), 1, plan.strategy_diagnostics)
                # The announcement is decided apart from the maintenance code, so it must be checked against what
                # the triggers do: every write re-reads the aggregate from the base table with the engine's own
                # call, under the group's lock, instead of folding a stored rounded term.
                triggers = " ".join(" ".join(plan.trigger_ddls).split())
                self.assertIn(aggregate, triggers)
                self.assertIn("LOCK IN SHARE MODE", triggers)
                self.assertTrue(
                    diag[0].message.startswith("exact result required: falling back to strategy group-scoped recompute."),
                    diag[0].message,
                )
                self.assertIn("Cost:", diag[0].message)
                self.assertIn("To change it:", diag[0].message)
        for select in algebraic:
            with self.subTest(select=select):
                codes = [d.code for d in self._plan(select).strategy_diagnostics]
                self.assertNotIn("QUOTIENT_AGGREGATE_GROUP_RECOMPUTE", codes)

    _FOLD_SCHEMA = (
        "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL, d INT NOT NULL, KEY (g));"
        "CREATE TABLE u (k INT PRIMARY KEY, w INT NOT NULL);"
        "CREATE TABLE bare (id INT PRIMARY KEY, g INT NOT NULL, v INT NOT NULL, n DECIMAL(10, 2) NOT NULL);"
    )

    def _routing(self, select: str, dialect: str = "mysql:8.4", **kwargs):
        plan = self._plan(select, dialect=dialect, schema=self._FOLD_SCHEMA, **kwargs)
        return plan.strategy.value, {d.code: d for d in plan.strategy_diagnostics}

    def test_the_aggregates_of_a_quotient_over_several_tables_take_the_announced_full_refresh(self) -> None:
        """A join delta adds rounded terms (two inserts of 1 / 3 give 0.9999 where the live view says 1.0000: MySQL
        8.4, MariaDB 11.8), and the per-group recompute of a join restricts the query to the changed groups, which
        changes how the engine evaluates the quotient (0.9999 as well): every join shape that aggregates a
        quotient is refreshed in full from the original query, announced with the fixed lead phrase."""
        shapes = (
            "SELECT u.k, SUM(t.v / t.d) AS s FROM t JOIN u ON u.k = t.g GROUP BY u.k",
            "SELECT u.k, AVG(t.v / t.d) AS s, COUNT(*) AS c FROM t JOIN u ON u.k = t.g GROUP BY u.k",
            "SELECT u.k, MIN(t.v / t.d) AS lo, MAX(t.v / t.d) AS hi FROM t, u WHERE u.k = t.g GROUP BY u.k",
            "SELECT u.k, COUNT(DISTINCT t.v / t.d) AS n FROM t JOIN u ON u.k = t.g GROUP BY u.k",
            "SELECT u.k, SUM(t.v / t.d) * 2 AS s FROM t JOIN u ON u.k = t.g GROUP BY u.k",
            "SELECT u.k, COUNT(*) AS c FROM t JOIN u ON u.k = t.g GROUP BY u.k HAVING SUM(t.v / t.d) > 1",
            "SELECT u.k, SUM(t.v / t.d) AS s FROM u LEFT JOIN t ON u.k = t.g GROUP BY u.k",
            "SELECT a.g, SUM(a.v / b.d) AS s FROM t a JOIN t b ON a.g = b.g GROUP BY a.g",
            "SELECT SUM(t.v / t.d) AS s, COUNT(*) AS c FROM t JOIN u ON u.k = t.g",
        )
        for dialect in ("mysql:8.4", "mariadb:11.8"):
            for select in shapes:
                with self.subTest(dialect=dialect, select=select):
                    strategy, diagnostics = self._routing(select, dialect)
                    self.assertEqual(strategy, "atomic_query_sync")
                    self.assertIn("QUOTIENT_AGGREGATE_FULL_REFRESH", diagnostics)
                    message = diagnostics["QUOTIENT_AGGREGATE_FULL_REFRESH"].message
                    self.assertTrue(message.startswith("exact result required: falling back to strategy full refresh"), message)
                    self.assertIn("Cost:", message)
                    self.assertIn("To change it: where SUM(v) / 3 is what is meant", message)

    def test_a_join_without_a_quotient_aggregate_keeps_its_algebraic_deltas(self) -> None:
        for select in (
            "SELECT u.k, SUM(t.v) / SUM(t.d) AS s FROM t JOIN u ON u.k = t.g GROUP BY u.k",
            "SELECT u.k, SUM(t.v * t.d) AS s, COUNT(t.v / t.d) AS c, t.v / 3 AS q FROM t JOIN u ON u.k = t.g GROUP BY u.k, t.v",
            "SELECT u.k, SUM(t.v) AS s FROM t JOIN u ON u.k = t.g GROUP BY u.k",
        ):
            with self.subTest(select=select):
                strategy, diagnostics = self._routing(select)
                self.assertEqual(strategy, "algebraic_delta")
                self.assertNotIn("QUOTIENT_AGGREGATE_GROUP_RECOMPUTE", diagnostics)

    def test_a_quotient_aggregate_without_an_index_on_the_group_columns_takes_the_announced_full_refresh(self) -> None:
        """The locking recompute of a group needs an index that leads with the GROUP BY columns, or InnoDB
        share-locks the table and writers of different groups deadlock: the view is not refused but refreshed
        in full, with the index as the remedy; accepting the per-code limitation does not keep the recompute of a
        quotient (the live view of an unindexed GROUP BY rounds each quotient, the recompute does not)."""
        code = "UNINDEXED_GROUP_RECOMPUTE_FULL_REFRESH"
        for dialect in ("mysql:8.4", "mariadb:11.8"):
            for select in (
                "SELECT g, SUM(v / 3) AS s FROM bare GROUP BY g",
                "SELECT g, AVG(v / 3) AS a, COUNT(*) AS c FROM bare GROUP BY g",
                "SELECT g + 1 AS k, SUM(v / 3) AS s FROM bare GROUP BY g + 1",
            ):
                with self.subTest(dialect=dialect, select=select):
                    try:
                        strategy, diagnostics = self._routing(select, dialect)
                    except EngineLimitationError as refusal:
                        self.fail(f"refused instead of refreshed in full: {str(refusal)[:160]}")
                    self.assertEqual(strategy, "atomic_query_sync")
                    self.assertIn(code, diagnostics)
                    message = diagnostics[code].message
                    self.assertTrue(message.startswith("exact result required: falling back to strategy full refresh"), message)
                    self.assertIn("Cost:", message)
                    self.assertIn("To change it:", message)
                    self.assertNotIn("QUOTIENT_AGGREGATE_GROUP_RECOMPUTE", diagnostics)
                    # the opt-in accepts deadlocks, not a result that differs: the live GROUP BY of an unindexed
                    # column aggregates through a temporary table (rounding each quotient), the recompute streams
                    accepted = self._plan(
                        select, dialect=dialect, schema=self._FOLD_SCHEMA, accept=("MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX",)
                    )
                    self.assertEqual(accepted.strategy.value, "atomic_query_sync")
                    self.assertNotIn("MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX", {l.code for l in accepted.limitations})
        _, diagnostics = self._routing("SELECT g, SUM(v / 3) AS s FROM bare GROUP BY g")
        self.assertIn(code, diagnostics)
        remedy = diagnostics[code].message.split("To change it:")[1]
        self.assertIn("CREATE INDEX ix_bare_g ON bare (g)", remedy)
        self.assertNotIn("MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX", remedy)
        _, diagnostics = self._routing("SELECT g + 1 AS k, SUM(v / 3) AS s FROM bare GROUP BY g + 1")
        self.assertIn("plain columns", diagnostics[code].message.split("To change it:")[1])

    def test_a_quotient_aggregate_under_an_index_hint_takes_the_announced_full_refresh(self) -> None:
        """``IGNORE INDEX`` or ``FORCE INDEX (PRIMARY)`` makes the live GROUP BY aggregate through a temporary table
        (rounding each quotient) whatever the data: no per-group query the triggers write reproduces that plan."""
        for select in (
            "SELECT g, SUM(v / 3) AS s FROM t IGNORE INDEX (ix_g) GROUP BY g",
            "SELECT g, SUM(v / 3) AS s FROM t FORCE INDEX (PRIMARY) GROUP BY g",
            "SELECT /*+ NO_ICP(t) */ g, AVG(v / 3) AS s FROM t GROUP BY g",
        ):
            with self.subTest(select=select):
                try:
                    strategy, diagnostics = self._routing(select)
                except EngineLimitationError as refusal:
                    self.fail(f"refused instead of refreshed in full: {str(refusal)[:160]}")
                self.assertEqual(strategy, "atomic_query_sync")
                self.assertIn("QUOTIENT_AGGREGATE_FULL_REFRESH", diagnostics)
        strategy, _ = self._routing("SELECT g, SUM(v / 3) AS s FROM t GROUP BY g")
        self.assertEqual(strategy, "algebraic_delta")

    def test_an_index_a_global_aggregate_or_an_exact_fold_needs_no_full_refresh(self) -> None:
        for select, strategy, code in (
            ("SELECT g, SUM(v / 3) AS s FROM t GROUP BY g", "algebraic_delta", "QUOTIENT_AGGREGATE_GROUP_RECOMPUTE"),
            ("SELECT SUM(v / 3) AS s FROM bare", "algebraic_delta", "QUOTIENT_AGGREGATE_GROUP_RECOMPUTE"),
            ("SELECT g, SUM(v) AS s, COUNT(*) AS c FROM bare GROUP BY g", "algebraic_delta", None),
            ("SELECT g, SUM(n) AS s FROM bare GROUP BY g", "algebraic_delta", None),
        ):
            with self.subTest(select=select):
                routed, diagnostics = self._routing(select)
                self.assertEqual(routed, strategy)
                self.assertNotIn("UNINDEXED_GROUP_RECOMPUTE_FULL_REFRESH", diagnostics)
                self.assertEqual(code in diagnostics, code is not None)


    def test_the_recompile_of_an_installed_view_binds_under_its_stored_settings(self) -> None:
        """A drift check, repair or sync from a session with another ``div_precision_increment`` types a quotient
        as the registration did: the session it binds under carries the stored values, and is the caller's again
        afterwards (also when the compile fails)."""
        from matview.binding import RegistrationSession

        session = RegistrationSession(
            engine="mysql", server_version="8.4.0", identity=("x",),
            settings=(("sql_mode", "A"), ("div_precision_increment", "1"), ("group_concat_max_len", "3")),
            default_schema="db", temp_relations=None,
        )
        manager = object.__new__(MaterializedViewManager)
        manager._bind_session = session
        manager.ignore_limitations = False
        manager.accept_limitations = ()
        seen = []

        def compile_view(schemas, view_sql, **kwargs):
            seen.append(manager._bind_session.settings)
            raise RuntimeError("stop")

        manager._compile_view = compile_view
        entry = {
            "view_name": "mv", "view_sql": "CREATE VIEW mv AS SELECT 1", "accepted_limitations": (),
            "session_pins": (("div_precision_increment", 4), ("group_concat_max_len", 1024)),
        }
        with self.assertRaises(RuntimeError):
            manager._stored_plan({}, entry, plain_views={}, current_schema="db")
        self.assertEqual(
            seen, [(("sql_mode", "A"), ("div_precision_increment", "4"), ("group_concat_max_len", "1024"))]
        )
        self.assertIs(manager._bind_session, session)


class CatalogDescribedTables(unittest.TestCase):
    def test_star_leaves_out_invisible_columns_and_names_still_reach_them(self) -> None:
        table = parse_table_schema("CREATE TABLE t (id INT PRIMARY KEY, k INT, secret INT);", dialect=Dialect.MYSQL)["t"]
        columns = {n: (dataclasses.replace(c, invisible=True) if n == "secret" else c) for n, c in table.columns.items()}
        schemas = {"t": dataclasses.replace(table, columns=columns)}
        for select, expected in (
            ("SELECT * FROM t", ["id", "k"]),
            ("SELECT DISTINCT * FROM t", ["id", "k"]),
            ("SELECT * FROM (SELECT * FROM t) d", ["id", "k"]),
            ("SELECT id, secret FROM t", ["id", "secret"]),
        ):
            with self.subTest(select=select), warnings.catch_warnings():
                warnings.simplefilter("ignore")
                plan = generate_materialized_view(
                    schemas, f"CREATE VIEW mv AS {select}", dialect="mysql:8.4", accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"],
                )
                self.assertEqual(list(plan.user_columns), expected)

    def test_a_cut_group_concat_is_told_from_other_errors(self) -> None:
        manager = MaterializedViewManager.__new__(MaterializedViewManager)
        manager.dialect = Dialect.MYSQL
        self.assertTrue(manager._is_group_concat_cut_error(Exception(1260, "Row 3 was cut by GROUP_CONCAT()")))
        self.assertFalse(manager._is_group_concat_cut_error(Exception(1406, "Data too long")))
        manager.dialect = Dialect.POSTGRES
        self.assertFalse(manager._is_group_concat_cut_error(Exception(1260, "")))

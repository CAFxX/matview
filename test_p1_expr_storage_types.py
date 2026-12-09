#!/usr/bin/env python3
"""
Tests for dialect-aware AST expression storage type inference across
SQLite, PostgreSQL, and MySQL (CASE, COALESCE, arithmetic, MIN/MAX expressions).
"""

import sqlite3
import unittest
from decimal import Decimal

from matview.diagnostics import DiagnosedRefusal
from matview_sync import (
    Dialect,
    MaterializedViewManager,
    generate_materialized_view,
    parse_table_schema,
    parse_view_definition,
)


class TestExprStorageTypeInference(unittest.TestCase):
    SCHEMA = """
    CREATE TABLE ledger (
        id INTEGER PRIMARY KEY,
        grp TEXT NOT NULL,
        flag INT NOT NULL,
        qty INT,
        price DECIMAL(12, 4) NOT NULL,
        rate REAL NOT NULL,
        tag VARCHAR(32)
    );
    """

    def setUp(self) -> None:
        self.schemas = parse_table_schema(self.SCHEMA)

    def test_case_with_decimal_and_zero_fallback_preserves_decimal_across_dialects(self) -> None:
        v_sql = (
            "CREATE VIEW mv_case_dec AS "
            "SELECT grp, "
            "CASE WHEN flag > 0 THEN price ELSE 0 END AS eff_price "
            "FROM ledger;"
        )
        p_pg = generate_materialized_view(self.schemas, v_sql, dialect=Dialect.POSTGRES)
        self.assertIn("eff_price NUMERIC", p_pg.backing_table_ddl)

        p_my = generate_materialized_view(
            self.schemas, v_sql, dialect=Dialect.MYSQL, ignore_limitations=True
        )
        self.assertRegex(p_my.backing_table_ddl, r"eff_price DECIMAL\(12,\s*4\)")

        p_sq = generate_materialized_view(self.schemas, v_sql, dialect=Dialect.SQLITE)
        # SQLite computed expressions have no affinity in live views; storing
        # without affinity (BLOB) prevents coercing REAL results to INTEGER/TEXT.
        self.assertIn("eff_price BLOB", p_sq.backing_table_ddl)
        self.assertNotIn("eff_price BIGINT", p_sq.backing_table_ddl)

    def test_case_column_branches_infer_common_type_not_text(self) -> None:
        v_sql = (
            "CREATE VIEW mv_case_cols AS "
            "SELECT id, "
            "CASE WHEN flag = 1 THEN qty ELSE id END AS chosen_int, "
            "CASE WHEN flag = 1 THEN tag ELSE 'default' END AS chosen_tag, "
            "CASE WHEN flag = 1 THEN qty ELSE rate END AS chosen_real "
            "FROM ledger;"
        )
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            plan = generate_materialized_view(
                self.schemas,
                v_sql,
                dialect=dialect,
                ignore_limitations=(dialect == Dialect.MYSQL),
            )
            ddl = plan.backing_table_ddl.upper()
            if dialect == Dialect.POSTGRES:
                self.assertIn("CHOSEN_INT INTEGER", ddl)
                # tag is VARCHAR(32): PostgreSQL resolves the untyped 'default'
                # literal to the typed branch, giving character varying (no
                # length), not text (checked natively).
                self.assertIn("CHOSEN_TAG VARCHAR,", ddl)
                self.assertIn("CHOSEN_REAL DOUBLE PRECISION", ddl)
            elif dialect == Dialect.SQLITE:
                self.assertIn("CHOSEN_INT BLOB", ddl)
                self.assertIn("CHOSEN_TAG BLOB", ddl)
                self.assertIn("CHOSEN_REAL BLOB", ddl)
            else:
                # CASE over two INT columns returns INT natively on MySQL and MariaDB.
                self.assertIn("CHOSEN_INT INT,", ddl)
                self.assertNotIn("CHOSEN_INT VARCHAR", ddl)
                self.assertNotIn("CHOSEN_INT TEXT", ddl)
                self.assertNotIn("CHOSEN_REAL BIGINT", ddl)

    def test_coalesce_mixed_numeric_promotes_to_wider_type(self) -> None:
        v_sql = (
            "CREATE VIEW mv_coal AS "
            "SELECT id, "
            "COALESCE(qty, price) AS q_or_p, "
            "COALESCE(qty, rate) AS q_or_r "
            "FROM ledger;"
        )
        p_pg = generate_materialized_view(self.schemas, v_sql, dialect=Dialect.POSTGRES)
        self.assertIn("q_or_p NUMERIC", p_pg.backing_table_ddl)
        self.assertIn("q_or_r DOUBLE PRECISION", p_pg.backing_table_ddl)

        p_my = generate_materialized_view(
            self.schemas, v_sql, dialect=Dialect.MYSQL, ignore_limitations=True
        )
        self.assertRegex(p_my.backing_table_ddl, r"q_or_p DECIMAL\(")
        self.assertIn("q_or_r DOUBLE", p_my.backing_table_ddl)

    def test_decimal_arithmetic_preserves_exact_decimal(self) -> None:
        v_sql = (
            "CREATE VIEW mv_mul AS "
            "SELECT id, price * qty AS line_total "
            "FROM ledger;"
        )
        p_pg = generate_materialized_view(self.schemas, v_sql, dialect=Dialect.POSTGRES)
        self.assertIn("line_total NUMERIC", p_pg.backing_table_ddl)

        p_my = generate_materialized_view(
            self.schemas, v_sql, dialect=Dialect.MYSQL, ignore_limitations=True
        )
        self.assertRegex(p_my.backing_table_ddl, r"line_total DECIMAL\(")

    def test_min_max_expression_arg_infers_inner_expr_type(self) -> None:
        v_sql = (
            "CREATE VIEW mv_min_expr AS "
            "SELECT grp, "
            "MIN(UPPER(tag)) AS min_upper_tag, "
            "MAX(COALESCE(tag, 'z')) AS max_tag "
            "FROM ledger GROUP BY grp;"
        )
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES, Dialect.MYSQL):
            plan = generate_materialized_view(
                self.schemas,
                v_sql,
                dialect=dialect,
                ignore_limitations=(dialect == Dialect.MYSQL),
            )
            ddl = plan.backing_table_ddl.upper()
            self.assertNotIn("DOUBLE", ddl)
            self.assertNotIn("REAL", ddl)

    def test_live_sqlite_roundtrip_without_truncation(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(
                """
                CREATE TABLE ledger (
                    id INTEGER PRIMARY KEY,
                    grp TEXT NOT NULL,
                    flag INT NOT NULL,
                    qty INT,
                    price REAL NOT NULL,
                    tag TEXT
                );
                INSERT INTO ledger VALUES (1, 'a', 1, 2, 12.75, 'alpha');
                INSERT INTO ledger VALUES (2, 'a', 0, NULL, 9.25, NULL);
                """
            )
            mgr = MaterializedViewManager(conn)
            mgr.register_view(
                """
                CREATE VIEW mv_exprs AS
                SELECT grp,
                    MAX(CASE WHEN flag > 0 THEN price ELSE 0 END) AS max_eff_price,
                    MIN(UPPER(COALESCE(tag, 'none'))) AS min_tag
                FROM ledger
                GROUP BY grp;
                """
            )
            rows = conn.execute(
                "SELECT grp, max_eff_price, min_tag FROM mv_exprs;"
            ).fetchall()
            self.assertEqual(rows, [("a", 12.75, "ALPHA")])

            conn.execute("INSERT INTO ledger VALUES (3, 'a', 1, 5, 19.50, 'aa');")
            rows2 = conn.execute(
                "SELECT grp, max_eff_price, min_tag FROM mv_exprs;"
            ).fetchall()
            self.assertEqual(rows2, [("a", 19.5, "AA")])
        finally:
            conn.close()


class TestPgPolymorphicAggregateArgumentTypes(unittest.TestCase):
    """PostgreSQL polymorphic aggregates return their argument's type without its
    type modifier; the type text is split with the sqlglot tokenizer."""

    def test_any_value_over_bounded_interval_array_keeps_the_array_type(self) -> None:
        # Regression: the regex typmod stripper read `interval[3]` as `INTERVAL`
        # (its array suffix only matched `[]`), so the backing column of an
        # interval-array ANY_VALUE was a scalar interval, and kept the modifier
        # of `numeric(10,2)[2]` that it drops from `numeric(10,2)[]`. Array
        # bounds are not part of a PostgreSQL type: `interval[3]` is `interval[]`.
        schemas = parse_table_schema(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT NOT NULL, iv INTERVAL[3], n NUMERIC(10,2)[2]);",
            dialect=Dialect.POSTGRES,
        )
        plan = generate_materialized_view(
            schemas,
            "CREATE VIEW v AS SELECT g, ANY_VALUE(iv) AS a, ANY_VALUE(n) AS b FROM t GROUP BY g",
            dialect=Dialect.POSTGRES,
            accept_limitations=["AGGREGATE_ORDER_NOT_REPRODUCIBLE"],
        )
        self.assertIn("a INTERVAL[],", plan.backing_table_ddl)
        self.assertIn("b DECIMAL[]\n", plan.backing_table_ddl)

    def test_mysql_any_value_over_signed_int_columns_is_bigint(self) -> None:
        # Native MySQL 8.4/9.x: ANY_VALUE(<signed TINYINT..INT column>) is BIGINT
        # (display width allowed); UNSIGNED and BIGINT columns keep their type.
        schemas = parse_table_schema(
            "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, a TINYINT(4), b INT(11), c INT UNSIGNED, d BIGINT);",
            dialect=Dialect.MYSQL,
        )
        plan = generate_materialized_view(
            schemas,
            "CREATE VIEW v AS SELECT g, ANY_VALUE(a) AS a, ANY_VALUE(b) AS b, ANY_VALUE(c) AS c, ANY_VALUE(d) AS d "
            "FROM t GROUP BY g",
            dialect=Dialect.MYSQL,
            ignore_limitations=True,
            accept_limitations=["AGGREGATE_ORDER_NOT_REPRODUCIBLE"],
        )
        ddl = plan.backing_table_ddl
        self.assertRegex(ddl, r"\ba BIGINT\b")
        self.assertRegex(ddl, r"\bb BIGINT\b")
        self.assertRegex(ddl, r"\bc INT UNSIGNED\b")
        self.assertRegex(ddl, r"\bd BIGINT\b")

    def test_mysql_catalog_unclassified_modelled_call_takes_the_server_type(self) -> None:
        # The catalog reports POWER as unclassified (a shadowing stored
        # function); sqlglot models it as exp.Pow, whose key ("pow") is not the
        # MySQL spelling, so the item is matched by its rendered call name.
        from dataclasses import replace

        schemas = parse_table_schema("CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT);", dialect=Dialect.MYSQL)
        spec = parse_view_definition(
            "CREATE VIEW v AS SELECT g, POWER(v, 2) AS p FROM t", dialect=Dialect.MYSQL, known_tables={"t"}
        )
        spec = replace(
            spec,
            functions_classified=True,
            unclassified_functions=(("POWER", "shadowed by a stored function"),),
            native_result_types=(("p", "decimal(20,4)"),),
        )
        plan = generate_materialized_view(schemas, spec, dialect=Dialect.MYSQL, ignore_limitations=True)
        # The bound type is stored verbatim (the catalog's own spelling).
        self.assertIn("p decimal(20,4)", plan.backing_table_ddl)

class TestTypeTextTokenClassification(unittest.TestCase):
    """Type text is classified by the dialect tokenizer (no regexes): words inside
    quoted identifiers and string literals are not type keywords, spacing and
    newlines between tokens do not matter, and literals are measured as the
    engine reads them. Each case failed with the former regex classification."""

    @staticmethod
    def _compiler(dialect: Dialect, version: str = ""):
        from matview_sync import IncrementalViewCompiler

        schemas = parse_table_schema("CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL);", dialect=dialect)
        spec = parse_view_definition("CREATE VIEW v AS SELECT id, g FROM t", dialect=dialect, known_tables={"t"})
        return IncrementalViewCompiler(schemas, spec, dialect=version or dialect, ignore_limitations=True)

    def test_mysql_sum_over_enum_is_classified_by_type_not_by_member_text(self) -> None:
        # SUM(enum) is a DOUBLE sum on MySQL whatever the members; a member
        # named 'int' used to make it an exact DECIMAL(65,0) sum.
        view = "CREATE VIEW v AS SELECT g, SUM(e) AS s FROM t GROUP BY g"
        msgs = []
        for enum in ("ENUM('int','x')", "ENUM('a','b')"):
            schemas = parse_table_schema(
                f"CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, e {enum});", dialect=Dialect.MYSQL
            )
            with self.assertRaises(DiagnosedRefusal) as ctx:
                generate_materialized_view(schemas, view, dialect=Dialect.MYSQL, ignore_limitations=True)
            self.assertEqual(ctx.exception.diagnostic.code, "FLOAT_PLAN_DEPENDENT_REFUSED")
            msgs.append(str(ctx.exception))
        self.assertEqual(msgs[0], msgs[1])

    def test_mysql_big_result_hint_ignores_group_by_inside_a_literal(self) -> None:
        schemas = parse_table_schema("CREATE TABLE t (id INT PRIMARY KEY, ts TIMESTAMP);", dialect=Dialect.MYSQL)
        for view in (
            "CREATE VIEW v AS SELECT MAX(ts) AS m, 'group by' AS lbl FROM t",
            "CREATE VIEW v AS SELECT MAX(ts) AS m FROM t",
        ):
            plan = generate_materialized_view(schemas, view, dialect=Dialect.MYSQL, ignore_limitations=True)
            self.assertNotIn("SQL_BIG_RESULT", repr(vars(plan)), view)

    def test_quoted_identifiers_are_not_type_keywords(self) -> None:
        pg = self._compiler(Dialect.POSTGRES)
        my = self._compiler(Dialect.MYSQL)
        self.assertIsNone(pg._numeric_precision_scale_from_type('"my int"'))
        self.assertIsNone(my._numeric_precision_scale_from_type("`int`"))
        self.assertEqual(pg._numeric_precision_scale_from_type("pg_catalog.int4"), (10, 0))
        # Whitespace inside a quoted name is part of the name.
        self.assertNotEqual(
            pg._pg_canonical_compare_type('"my  type"'), pg._pg_canonical_compare_type('"my type"')
        )

    def test_pg_quoted_builtin_type_names_keep_their_aggregate_result_types(self) -> None:
        # A quoted all-lowercase name is the built-in type ("int4" is int4, in
        # pg_catalog or on the search path); another schema's name is a user type.
        def sum_col(col_type: str) -> str:
            schemas = parse_table_schema(
                f"CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, c {col_type});", dialect=Dialect.POSTGRES
            )
            plan = generate_materialized_view(
                schemas, "CREATE VIEW v AS SELECT g, SUM(c) AS s, AVG(c) AS a FROM t GROUP BY g", dialect=Dialect.POSTGRES
            )
            return plan.backing_table_ddl

        self.assertRegex(sum_col('pg_catalog."int4"'), r"\bs BIGINT\b")
        self.assertRegex(sum_col('"int2"'), r"\bs BIGINT\b")
        self.assertRegex(sum_col('pg_catalog."int8"'), r"\bs NUMERIC\b")
        self.assertRegex(sum_col('pg_catalog."numeric"(10,2)'), r"\bs NUMERIC\b")
        for user_type in ('"my int"', 'public."int4"', 'public.int4'):
            with self.assertRaises(DiagnosedRefusal, msg=user_type) as ctx:
                sum_col(user_type)
            self.assertEqual(ctx.exception.diagnostic.code, "FLOAT_PLAN_DEPENDENT_REFUSED", user_type)

    def test_pg_collate_clause_shapes_are_split_consistently(self) -> None:
        pg = self._compiler(Dialect.POSTGRES)
        self.assertEqual(pg._pg_split_type_and_collation('text COLLATE"C"'), ("text", ' COLLATE"C"'))
        self.assertEqual(pg._pg_split_type_and_collation('varchar(5)COLLATE "C"'), ("varchar(5)", ' COLLATE "C"'))
        self.assertEqual(
            pg._pg_split_type_and_collation('text COLLATE pg_catalog . "C"'), ("text", ' COLLATE pg_catalog . "C"')
        )
        # The trailing clause and a standalone clause normalise to the same key.
        self.assertEqual(
            pg._pg_canonical_compare_type('text COLLATE pg_catalog . "C"'), pg._pg_canonical_compare_type('text COLLATE "C"')
        )
        self.assertEqual(pg._minmax_result_type('varchar(5)COLLATE "C"'), 'TEXT COLLATE "C"')

    def test_collate_without_whitespace_before_the_name(self) -> None:
        pg = self._compiler(Dialect.POSTGRES)
        self.assertTrue(pg._is_pg_pseudotype('record COLLATE"C"'))
        self.assertEqual(pg._pg_string_result_type_from_name('bpchar(5) COLLATE"C"'), "BPCHAR")

    def test_spacing_and_newlines_between_type_words(self) -> None:
        pg = self._compiler(Dialect.POSTGRES)
        my = self._compiler(Dialect.MYSQL, "mysql:8.4")
        self.assertEqual(pg._pg_string_result_type_from_name("character  varying(5)"), "VARCHAR")
        self.assertTrue(pg._pg_type_supports_collation("character\nvarying(5)[]"))
        self.assertTrue(pg._is_pg_pseudotype("record[ ]"))
        self.assertEqual(
            my._mysql_window_minmax_string_type("char(5)\nCOLLATE utf8mb4_bin"), "VARCHAR(5)\nCOLLATE utf8mb4_bin"
        )
        self.assertEqual(my._mysql_widened_minmax_type("INT( 3 ) UNSIGNED"), "BIGINT UNSIGNED")
        self.assertEqual(my._mysql_derived_minmax_type("tinyint( 3 )"), "BIGINT")
        self.assertEqual(my._mysql_widened_minmax_type("INT(11)UNSIGNED"), "BIGINT UNSIGNED")
        # A comment between tokens is whitespace.
        self.assertEqual(
            pg._pg_canonical_compare_type("numeric(10,2) /* c */"), pg._pg_canonical_compare_type("numeric(10,2)")
        )

    def test_mysql_enum_members_are_measured_after_escape_processing(self) -> None:
        my = self._compiler(Dialect.MYSQL, "mysql:8.4")
        self.assertEqual(my._mysql_window_minmax_string_type("ENUM('a\\'b','c')"), "VARCHAR(3)")
        self.assertEqual(my._mysql_window_minmax_string_type("ENUM('a''b','c')"), "VARCHAR(3)")
        self.assertEqual(my._mysql_window_minmax_string_type("SET('x','yy')"), "VARCHAR(4)")


if __name__ == "__main__":
    unittest.main(verbosity=2)

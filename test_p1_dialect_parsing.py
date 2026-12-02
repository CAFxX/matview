#!/usr/bin/env python3
"""Tests for P1 Bug #12: Dialect-aware SQLGlot tokenization, AST parsing, and plan compilation."""

from __future__ import annotations

import unittest

from matview.diagnostics import DiagnosedRefusal

from matview_sync import (
    Dialect,
    EngineSubdialect,
    EngineVersion,
    MaterializedViewPlan,
    SQLGlotTokenType,
    SQLTokenType,
    _sqlglot_dialect,
    _tokenize_sql,
    generate_materialized_view,
    parse_engine_version,
    parse_sql_ast,
    parse_table_schema,
    parse_view_definition,
    tokenize_sql,
)


class DialectAwareParsingTests(unittest.TestCase):
    def test_sqlglot_dialect_mapping(self) -> None:
        """Verify _sqlglot_dialect maps dialect enums, subdialects, and versions cleanly."""
        self.assertEqual(_sqlglot_dialect(Dialect.SQLITE), "sqlite")
        self.assertEqual(_sqlglot_dialect(Dialect.POSTGRES), "postgres")
        self.assertEqual(_sqlglot_dialect(Dialect.MYSQL), "mysql")

        self.assertEqual(_sqlglot_dialect(EngineSubdialect.SQLITE), "sqlite")
        self.assertEqual(_sqlglot_dialect(EngineSubdialect.POSTGRES), "postgres")
        self.assertEqual(_sqlglot_dialect(EngineSubdialect.MYSQL), "mysql")
        # MariaDB must map to 'mysql' in sqlglot to avoid ValueError: Unknown dialect 'mariadb'
        self.assertEqual(_sqlglot_dialect(EngineSubdialect.MARIADB), "mysql")

        ev_pg = parse_engine_version("postgres:17")
        ev_my = parse_engine_version("mysql:8.4")
        ev_maria = parse_engine_version("mariadb:11.4")
        ev_sq = parse_engine_version("sqlite:3.35.0")

        self.assertEqual(_sqlglot_dialect(ev_pg), "postgres")
        self.assertEqual(_sqlglot_dialect(ev_my), "mysql")
        self.assertEqual(_sqlglot_dialect(ev_maria), "mysql")
        self.assertEqual(_sqlglot_dialect(ev_sq), "sqlite")

        self.assertEqual(_sqlglot_dialect("mariadb"), "mysql")
        self.assertEqual(_sqlglot_dialect("postgresql"), "postgres")
        self.assertEqual(_sqlglot_dialect("sqlite"), "sqlite")
        self.assertEqual(_sqlglot_dialect(None), "sqlite")

    def test_postgres_schema_parsing(self) -> None:
        """Verify PostgreSQL specific data types (SERIAL, JSONB, BYTEA, TEXT[], CITEXT) parse correctly."""
        schema_sql = """
        CREATE TABLE pg_events (
            id SERIAL PRIMARY KEY,
            payload JSONB NOT NULL,
            raw_data BYTEA,
            tags TEXT[],
            metric_label CITEXT,
            price NUMERIC(10, 2) NOT NULL
        );
        """
        schemas = parse_table_schema(schema_sql, dialect=Dialect.POSTGRES)
        self.assertIn("pg_events", schemas)
        cols = schemas["pg_events"].columns
        self.assertTrue(cols["id"].primary_key)
        self.assertEqual(cols["payload"].data_type.upper(), "JSONB")
        self.assertEqual(cols["raw_data"].data_type.upper(), "BYTEA")
        self.assertIn("TEXT[]", cols["tags"].data_type.upper())
        self.assertEqual(cols["metric_label"].data_type.upper(), "CITEXT")
        self.assertTrue(
            "NUMERIC" in cols["price"].data_type.upper()
            or "DECIMAL" in cols["price"].data_type.upper()
        )

    def test_postgres_offline_nondeterministic_collation_ddl(self) -> None:
        """Offline nondeterministic collations and the named types carrying one
        are read with the sqlglot tokenizer (comments, quoting, case folding,
        PostgreSQL boolean spellings, COLLATION ... FROM, domains without AS,
        explicit COLLATE overriding a domain's, nested composites, ranges by
        collation or by subtype, explicit and default multirange names)."""
        from matview.sql_frontend import pg_collation_ref, pg_offline_nondet_collations, pg_type_ref

        colls, types = pg_offline_nondet_collations(
            """
            CREATE COLLATION mv_ci (provider = icu, locale = 'und-u-ks-level2', deterministic = false);
            CREATE COLLATION IF NOT EXISTS s2."MyColl" (provider = icu, locale = 'x', deterministic = 'Off');
            CREATE COLLATION public.pub_ci (provider = icu, locale = 'x', deterministic = no);
            CREATE COLLATION det_c (provider = icu, locale = 'x', deterministic = true);
            CREATE COLLATION plain_c (provider = icu, locale = 'x');
            CREATE COLLATION copy_ci FROM mv_ci;
            CREATE COLLATION copy_det FROM det_c;
            -- CREATE COLLATION commented_out (deterministic = false);
            /* CREATE COLLATION block_out (deterministic = false); */
            CREATE DOMAIN ci_dom AS TEXT COLLATE mv_ci;
            CREATE DOMAIN ci_dom2 ci_dom NOT NULL;
            CREATE DOMAIN det_dom AS ci_dom COLLATE "C";
            CREATE DOMAIN str_dom AS TEXT DEFAULT 'COLLATE mv_ci';
            CREATE TYPE ci_leaf AS (n INT, s TEXT COLLATE mv_ci);
            CREATE TYPE outer_t AS (id INT, leaf ci_leaf[]);
            CREATE TYPE ok_t AS (id INT, s TEXT, d det_dom);
            CREATE TYPE ci_range AS RANGE (subtype = text, collation = copy_ci, multirange_type_name = ci_mrng);
            CREATE TYPE dom_range AS RANGE (subtype = ci_dom2);
            CREATE TYPE "Thing" AS RANGE (subtype = text, collation = s2."MyColl");
            CREATE TYPE det_range AS RANGE (subtype = text, collation = det_c);
            """
        )
        def _with_public(names: set) -> set:
            # an unqualified object lives in the first search_path schema, normally public
            return names | {f"public.{n}" for n in names if "." not in n}

        self.assertEqual(
            colls, _with_public({"mv_ci", "s2.MyColl", "pub_ci", "copy_ci"}) | {"public.pub_ci"},
        )
        self.assertEqual(
            types,
            _with_public({"ci_dom", "ci_dom2", "ci_leaf", "outer_t", "ci_range", "ci_mrng", "dom_range",
                          "dom_multirange", "Thing", "Thing_multirange"}),
        )
        # psql meta-command lines (no semicolon) and DO-block bodies do not hide DDL.
        colls_m, types_m = pg_offline_nondet_collations(
            "\\restrict k\n"
            "CREATE COLLATION mv_ci (provider = icu, locale = 'x', deterministic = false);\n"
            "\\connect db\n"
            "DO $$ BEGIN CREATE DOMAIN cid AS text COLLATE mv_ci; EXCEPTION WHEN duplicate_object THEN NULL; END $$;\n"
            "DO $f$ BEGIN CREATE TYPE lf AS (s text COLLATE mv_ci); END $f$;\n"
        )
        self.assertEqual(colls_m, {"mv_ci", "public.mv_ci"})
        self.assertEqual(types_m, {"cid", "public.cid", "lf", "public.lf"})
        self.assertEqual(pg_offline_nondet_collations("CREATE TABLE t (c TEXT COLLATE mv_ci);"), (frozenset(), frozenset()))
        ref = pg_type_ref('pg_catalog.text[] COLLATE "S"."Ci"')
        assert ref is not None
        self.assertEqual((ref.words, ref.name, ref.collation), ("TEXT", ("pg_catalog", "text"), ("S", "Ci")))
        ref = pg_type_ref("TIMESTAMP(3) WITH TIME ZONE")
        assert ref is not None
        self.assertEqual((ref.words, ref.collation), ("TIMESTAMP WITH TIME ZONE", None))
        ref = pg_type_ref('my_schema."MixedComp"[]')
        assert ref is not None
        self.assertEqual(ref.name, ("my_schema", "MixedComp"))
        self.assertEqual(pg_collation_ref('COLLATE "s2"."MyColl"'), ("s2", "MyColl"))
        self.assertEqual(pg_collation_ref("Mv_CI"), (None, "mv_ci"))

    def test_postgres_view_ast_and_plan_generation(self) -> None:
        """Verify PostgreSQL ::type casts and -> / ->> JSON operators compile cleanly end-to-end."""
        schema_sql = """
        CREATE TABLE pg_orders (
            order_id SERIAL PRIMARY KEY,
            details JSONB NOT NULL,
            status TEXT NOT NULL
        );
        """
        view_sql = """
        CREATE VIEW mv_orders_summary AS
        SELECT
            (details->>'region')::TEXT AS region,
            COUNT(*) AS order_cnt,
            SUM(((details->>'amount')::NUMERIC(10, 2))) AS total_amount
        FROM pg_orders
        WHERE status = 'completed'
        GROUP BY (details->>'region')::TEXT;
        """
        schemas = parse_table_schema(schema_sql, dialect=Dialect.POSTGRES)
        view_spec = parse_view_definition(view_sql, known_tables=set(schemas.keys()), dialect=Dialect.POSTGRES)
        self.assertEqual(view_spec.base_table, "pg_orders")
        self.assertEqual(len(view_spec.select_items), 3)

        plan = generate_materialized_view(
            schemas,
            view_sql,
            dialect=Dialect.POSTGRES,
            engine_version="postgres:16",
        )
        self.assertIsInstance(plan, MaterializedViewPlan)
        self.assertEqual(plan.dialect, Dialect.POSTGRES)
        self.assertTrue(len(plan.trigger_ddls) > 0)
        self.assertTrue(any("FUNCTION" in ddl for ddl in plan.trigger_ddls))
        self.assertTrue(any("RETURNS TRIGGER" in ddl for ddl in plan.trigger_ddls))
        self.assertIn("mv_orders_summary", plan.reader_view_ddl)

    def test_mysql_schema_parsing(self) -> None:
        """Verify MySQL / MariaDB specific schema syntax (backticks, UNSIGNED, MEDIUMINT)."""
        schema_sql = """
        CREATE TABLE `my_metrics` (
            `id` INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `counter` MEDIUMINT UNSIGNED NOT NULL,
            `score` DOUBLE NOT NULL,
            `ratio` FLOAT UNSIGNED NOT NULL,
            `real_ratio` REAL NOT NULL,
            `real_precision` REAL(10, 2) NOT NULL,
            `note` VARCHAR(255)
        );
        """
        schemas = parse_table_schema(schema_sql, dialect=Dialect.MYSQL)
        self.assertIn("my_metrics", schemas)
        cols = schemas["my_metrics"].columns
        self.assertIn("id", cols)
        self.assertTrue(cols["id"].primary_key)
        self.assertIn("UNSIGNED", cols["id"].data_type.upper())
        self.assertIn("MEDIUMINT", cols["counter"].data_type.upper())
        self.assertEqual(cols["ratio"].data_type.upper(), "FLOAT UNSIGNED")
        self.assertEqual(cols["real_ratio"].data_type.upper(), "DOUBLE")
        self.assertEqual(
            cols["real_precision"].data_type.upper().replace(" ", ""), "DOUBLE(10,2)"
        )

    def test_mysql_real_uses_default_double_alias_without_fallback(self) -> None:
        schema_sql = """
        CREATE TABLE real_metrics (
            id INT PRIMARY KEY,
            value REAL NOT NULL,
            precise_value REAL(10, 2) NOT NULL
        );
        """
        schemas = parse_table_schema(schema_sql, dialect=Dialect.MYSQL)
        self.assertIn("real_metrics", schemas)
        cols = schemas["real_metrics"].columns
        self.assertEqual(cols["value"].data_type.upper(), "DOUBLE")
        self.assertEqual(
            cols["precise_value"].data_type.upper().replace(" ", ""), "DOUBLE(10,2)"
        )

    def test_mariadb_schema_parsing_via_engine_version(self) -> None:
        """Verify MariaDB engine version passes down cleanly without unknown dialect errors."""
        schema_sql = """
        CREATE TABLE `sales` (
            `id` BIGINT UNSIGNED NOT NULL PRIMARY KEY,
            `amount` DECIMAL(12, 4) NOT NULL
        );
        """
        ev = parse_engine_version("mariadb:11.4")
        schemas = parse_table_schema(schema_sql, dialect=ev.dialect)
        self.assertIn("sales", schemas)
        cols = schemas["sales"].columns
        self.assertIn("id", cols)
        self.assertTrue(cols["id"].primary_key)

    def test_mysql_view_ast_and_plan_generation(self) -> None:
        """Verify MySQL / MariaDB backtick queries and aggregate compilation."""
        schema_sql = """
        CREATE TABLE `inventory` (
            `item_id` INT UNSIGNED NOT NULL PRIMARY KEY,
            `warehouse_id` INT UNSIGNED NOT NULL,
            `quantity` INT NOT NULL
        );
        """
        view_sql = """
        CREATE VIEW `mv_wh_inventory` AS
        SELECT
            `warehouse_id`,
            COUNT(*) AS `item_types_count`,
            SUM(`quantity`) AS `total_quantity`
        FROM `inventory`
        GROUP BY `warehouse_id`;
        """
        schemas = parse_table_schema(schema_sql, dialect=Dialect.MYSQL)
        plan = generate_materialized_view(
            schemas,
            view_sql,
            dialect=Dialect.MYSQL,
            engine_version="mysql:8.4",
            ignore_limitations=True,
        )
        self.assertIsInstance(plan, MaterializedViewPlan)
        self.assertEqual(plan.dialect, Dialect.MYSQL)
        self.assertTrue(len(plan.trigger_ddls) > 0)
        self.assertTrue(any("AFTER INSERT ON inventory" in ddl or "AFTER INSERT ON `inventory`" in ddl for ddl in plan.trigger_ddls))
        self.assertTrue(any("ON DUPLICATE KEY UPDATE" in ddl for ddl in plan.trigger_ddls))
        self.assertIn("mv_wh_inventory", plan.reader_view_ddl)

    def test_sqlite_parsing_and_fallback(self) -> None:
        """Verify SQLite square bracket quoting and standard syntax remain fully supported."""
        schema_sql = """
        CREATE TABLE [t_accounts] (
            [acc_id] INTEGER PRIMARY KEY,
            [balance] REAL NOT NULL
        );
        """
        schemas = parse_table_schema(schema_sql, dialect=Dialect.SQLITE)
        self.assertIn("t_accounts", schemas)
        cols = schemas["t_accounts"].columns
        self.assertIn("acc_id", cols)
        self.assertTrue(cols["acc_id"].primary_key)

        view_sql = """
        CREATE VIEW mv_acc_summary AS
        SELECT COUNT(*) AS total_accounts, TOTAL(balance) AS sum_balance
        FROM [t_accounts];
        """
        # TOTAL(REAL) is plan-dependent on SQLite: refused by default, even
        # with ignore_limitations; the explicit opt-in keeps maintenance.
        for ignore in (False, True):
            with self.assertRaises(DiagnosedRefusal) as ctx:
                generate_materialized_view(
                    schemas, view_sql, dialect=Dialect.SQLITE, ignore_limitations=ignore,
                )
            self.assertEqual(ctx.exception.diagnostic.code, "FLOAT_PLAN_DEPENDENT_REFUSED")
        plan = generate_materialized_view(
            schemas,
            view_sql,
            dialect=Dialect.SQLITE,
            accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"],
        )
        self.assertIsInstance(plan, MaterializedViewPlan)
        self.assertEqual(plan.dialect, Dialect.SQLITE)
        self.assertTrue(len(plan.trigger_ddls) > 0)
        self.assertTrue(any("AFTER INSERT ON [t_accounts]" in ddl or "AFTER INSERT ON t_accounts" in ddl for ddl in plan.trigger_ddls))

    def test_tokenize_sql_dialect_awareness(self) -> None:
        """Verify tokenize_sql recognizes dialect-specific tokens."""
        # PostgreSQL dollar-quoted string and :: type cast
        pg_sql = "SELECT $$hello$$ AS val, id::INTEGER FROM tbl;"
        toks_pg = tokenize_sql(pg_sql, dialect=Dialect.POSTGRES)
        dollar_tokens = [t for t in toks_pg if t.kind == SQLTokenType.DOLLAR_STRING]
        self.assertTrue(any("$$hello$$" in t.text for t in dollar_tokens))
        self.assertTrue(any(t.kind == SQLTokenType.OP and t.text == "::" for t in toks_pg))

        # MySQL backtick quoting
        my_sql = "SELECT `col_a` FROM `tbl`;"
        toks_my = tokenize_sql(my_sql, dialect=Dialect.MYSQL)
        idents = [t for t in toks_my if t.kind == SQLTokenType.QUOTED_IDENT]
        self.assertEqual([t.unquoted for t in idents], ["col_a", "tbl"])

        # Default fallback to SQLite
        sq_sql = "SELECT [col_x] FROM [tbl_y];"
        toks_sq = tokenize_sql(sq_sql)
        idents_sq = [t for t in toks_sq if t.kind == SQLTokenType.QUOTED_IDENT]
        self.assertEqual([t.unquoted for t in idents_sq], ["col_x", "tbl_y"])

    def test_ast_parsing_preserves_dialect_semantics(self) -> None:
        """Verify parse_sql_ast uses the dialect parser rather than forcing SQLite."""
        # PostgreSQL JSON arrow operator
        pg_expr = "SELECT data->>'key' FROM t;"
        ast_pg = parse_sql_ast(pg_expr, dialect=Dialect.POSTGRES)
        self.assertEqual(ast_pg.sql("postgres"), "SELECT data ->> 'key' FROM t")

        # MySQL backtick quoting
        my_expr = "SELECT `k` FROM `t`;"
        ast_my = parse_sql_ast(my_expr, dialect=Dialect.MYSQL)
        self.assertEqual(ast_my.sql("mysql"), "SELECT `k` FROM `t`")

    def test_mysql_statistical_aggregate_names_round_trip_with_their_native_semantics(self) -> None:
        """The product relies on sqlglot to spell MySQL/MariaDB statistics. At
        sqlglot 30.23.0 (the former declared floor) VAR_POP was generated as the
        non-existent MySQL function VARIANCE_POP and MySQL VARIANCE (population
        variance) was parsed as the sample variance, so the minimum-dependency
        lane compiled a view the server could not run or that meant something
        else. Every MySQL spelling must keep its name and population/sample kind."""
        expected = {
            "VAR_POP": "VAR_POP", "VARIANCE": "VAR_POP", "STD": "STDDEV_POP", "STDDEV": "STDDEV_POP",
            "STDDEV_POP": "STDDEV_POP", "VAR_SAMP": "VAR_SAMP", "STDDEV_SAMP": "STDDEV_SAMP",
        }
        for spelling, native in expected.items():
            with self.subTest(spelling=spelling):
                ast = parse_sql_ast(f"SELECT {spelling}(a) FROM t", dialect=Dialect.MYSQL)
                self.assertEqual(ast.sql("mysql"), f"SELECT {native}(a) FROM t")
                self.assertEqual(ast.sql("postgres"), f"SELECT {native}(a) FROM t")


class NondeterministicExpressionDetectionTests(unittest.TestCase):
    """NONDETERMINISTIC_EXPR is found with the sqlglot tokenizer: calls and the
    CURRENT_* keywords count, words inside literals and quoted names do not."""

    SCHEMA = 'CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT NOT NULL, note TEXT, "current_date" TEXT);'

    def _codes(self, view_sql: str, dialect: Dialect) -> list:
        schemas = parse_table_schema(self.SCHEMA, dialect=dialect)
        plan = generate_materialized_view(schemas, view_sql, dialect=dialect, ignore_limitations=True)
        return [lim.code for lim in plan.limitations if lim.code == "NONDETERMINISTIC_EXPR"]

    def test_function_names_inside_string_literals_and_quoted_columns_are_not_calls(self) -> None:
        # Regression: the regex scan of the view text reported 'random(' inside
        # a string literal (and a quoted column named current_date) as a
        # non-deterministic expression, a BLOCKER that refused the view.
        for dialect in (Dialect.SQLITE, Dialect.POSTGRES):
            with self.subTest(dialect=dialect):
                self.assertEqual(self._codes(
                    "CREATE VIEW v AS SELECT g, COUNT(*) AS c FROM t WHERE note <> 'random() now()' GROUP BY g",
                    dialect), [])
                self.assertEqual(self._codes(
                    'CREATE VIEW v AS SELECT g, COUNT(*) AS c FROM t WHERE "current_date" IS NOT NULL GROUP BY g',
                    dialect), [])

    def test_calls_and_current_keywords_are_still_reported(self) -> None:
        for view_sql in (
            "CREATE VIEW v AS SELECT g, COUNT(*) AS c FROM t WHERE note < random () GROUP BY g",
            "CREATE VIEW v AS SELECT g, COUNT(*) AS c FROM t WHERE note < CURRENT_DATE GROUP BY g",
            "CREATE VIEW v AS SELECT g, COUNT(*) AS c FROM t WHERE note < pg_catalog.now() GROUP BY g",
        ):
            with self.subTest(view_sql=view_sql):
                self.assertEqual(self._codes(view_sql, Dialect.POSTGRES), ["NONDETERMINISTIC_EXPR"])

class PlannerRewriteEquivalenceTests(unittest.TestCase):
    """Metamorphic checks of planner rewrites that read select-list and GROUP BY
    terms with sqlglot tokens/ASTs: equivalent spellings compile to the same plan."""

    SCHEMA = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INT NOT NULL, v INT);"

    def _sig(self, view_sql: str, dialect: Dialect) -> tuple:
        plan = generate_materialized_view(
            parse_table_schema(self.SCHEMA, dialect=dialect),
            view_sql,
            dialect=dialect,
            ignore_limitations=True,
            # SUM(v) over a non-STRICT INT column may accumulate REAL values: the
            # default refusal is asserted below; the rewrite-equivalence checks
            # compile the pre-existing maintenance strategy.
            accept_limitations=("FLOAT_REASSOCIATION_ALLOWED",),
        )
        return (plan.strategy, plan.backing_table_ddl, tuple(plan.trigger_ddls), plan.reader_view_ddl)

    def test_sum_over_non_strict_column_is_refused_by_default(self) -> None:
        for ignore in (False, True):
            with self.assertRaises(DiagnosedRefusal) as refused:
                generate_materialized_view(
                    parse_table_schema(self.SCHEMA, dialect=Dialect.SQLITE),
                    "CREATE VIEW v AS SELECT g, SUM(v) AS s FROM t GROUP BY g",
                    dialect=Dialect.SQLITE,
                    ignore_limitations=ignore,
                )
            self.assertEqual(refused.exception.diagnostic.code, "FLOAT_PLAN_DEPENDENT_REFUSED")

    def test_group_by_position_compiles_like_the_expression(self) -> None:
        # SQLite: PostgreSQL plans embed the original view text.
        self.assertEqual(
            self._sig("CREATE VIEW v AS SELECT g + 1 AS k, SUM(v) AS s FROM t GROUP BY 1", Dialect.SQLITE),
            self._sig("CREATE VIEW v AS SELECT g + 1 AS k, SUM(v) AS s FROM t GROUP BY g + 1", Dialect.SQLITE),
        )

    def test_star_over_a_derived_table_unwraps_like_the_flat_query(self) -> None:
        flat = self._sig("CREATE VIEW v AS SELECT g, v FROM t WHERE v > 0", Dialect.SQLITE)
        for star in ("*", "sub.*", '"sub".*'):
            with self.subTest(star=star):
                self.assertEqual(
                    self._sig(f"CREATE VIEW v AS SELECT {star} FROM (SELECT g, v FROM t WHERE v > 0) AS sub", Dialect.SQLITE),
                    flat,
                )

class TokenizerThreadSafetyTests(unittest.TestCase):
    """The command-free and type-word tokenizers are built per call: a sqlglot
    tokenizer keeps its scan state on the instance, so a shared cached instance
    interleaves the scans of concurrent threads."""

    def test_concurrent_command_free_and_type_text_tokenizing(self) -> None:
        import sys
        import threading

        from matview.sql_type_text import parse_type_text

        parse = getattr(parse_type_text, "__wrapped__", parse_type_text)  # bypass the result cache
        exprs = [f"REPLACE(c{i}, 'x{i}', 'y') + " + " + ".join(f"a{i}_{k}" for k in range(30)) for i in range(6)]
        types = [f"NUMERIC({i + 10}, {i}) COLLATE \"c{i}\"" for i in range(6)]

        def expr_sig(i: int) -> list:
            return [(t.token_type, t.text, t.start, t.end) for t in _tokenize_sql(exprs[i], read="postgres", commands=False)]

        def type_sig(i: int) -> tuple:
            tt = parse(types[i], Dialect.POSTGRES)
            return (tt.head, tt.param_int(0), tt.param_int(1), tt.collation, tt.without_collation)

        expected = [(expr_sig(i), type_sig(i)) for i in range(6)]
        failures: list = []

        def work(i: int) -> None:
            try:
                for _ in range(15):
                    if (expr_sig(i), type_sig(i)) != expected[i]:
                        failures.append(i)
                        return
            except Exception as exc:  # a corrupted scan may also raise
                failures.append((i, type(exc).__name__))

        old_interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        try:
            threads = [threading.Thread(target=work, args=(i,)) for i in range(6)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
        finally:
            sys.setswitchinterval(old_interval)
        self.assertEqual(failures, [])

if __name__ == "__main__":
    unittest.main(verbosity=2)

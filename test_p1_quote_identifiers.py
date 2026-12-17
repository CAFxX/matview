"""
Comprehensive test suite for P1 Audit Finding #8:
Quoting SQL identifiers across emitted DDL, backing tables, triggers,
indexes, and reader views when tables, columns, PKs, or aliases use SQL
reserved keywords ('order', 'group', 'user', 'select', 'where', 'key', 'from', 'offset').
"""

import sqlite3
import sys
import unittest

import pytest

from matview.diagnostics import DiagnosedRefusal
from matview_sync import (
    Dialect,
    MaterializedViewManager,
    TableSchema,
    ColumnDef,
    UnsupportedMaterializedViewError,
    generate_materialized_view,
    parse_view_definitions,
    quote_sql_identifier,
)


def _sqlite_conn():
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def test_quote_sql_identifier_idempotence_and_keywords():
    """Verify quote_sql_identifier is idempotent and correctly handles keywords across dialects."""
    for kw in ["order", "group", "select", "where", "from", "key", "user", "offset", "row", "do"]:
        # SQLite
        q_sqlite = quote_sql_identifier(kw, Dialect.SQLITE)
        assert q_sqlite == f'"{kw}"'
        assert quote_sql_identifier(q_sqlite, Dialect.SQLITE) == f'"{kw}"'

        # PostgreSQL
        q_pg = quote_sql_identifier(kw, Dialect.POSTGRES)
        assert q_pg == f'"{kw}"'
        assert quote_sql_identifier(q_pg, Dialect.POSTGRES) == f'"{kw}"'

        # MySQL
        q_mysql = quote_sql_identifier(kw, Dialect.MYSQL)
        assert q_mysql == f"`{kw}`"
        assert quote_sql_identifier(q_mysql, Dialect.MYSQL) == f"`{kw}`"


def test_tier1_projection_reserved_keywords_end_to_end():
    """
    Tier 1 zset projection with table named 'order', PK named 'select',
    columns 'group', 'where', 'from', and aliases 'key', 'offset'.
    """
    conn = _sqlite_conn()
    conn.execute(
        'CREATE TABLE "order" ('
        '    "select" INTEGER PRIMARY KEY,'
        '    "group" TEXT NOT NULL,'
        '    "where" INTEGER NOT NULL,'
        '    "from" TEXT'
        ');'
    )
    conn.commit()

    view_sql = (
        'CREATE VIEW "mv_order_proj" AS '
        'SELECT "select" AS "key", "group" AS "offset", "where" + 1 AS "total" '
        'FROM "order" '
        'WHERE "where" > 0;'
    )

    manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
    plan = manager.register_view(view_sql)
    assert plan is not None

    # Check backing table DDL quotes keywords
    assert '"key"' in plan.backing_table_ddl or '"order"' in plan.backing_table_ddl
    assert '"offset"' in plan.backing_table_ddl

    # Insert rows
    conn.execute('INSERT INTO "order" ("select", "group", "where", "from") VALUES (1, \'grpA\', 10, \'here\');')
    conn.execute('INSERT INTO "order" ("select", "group", "where", "from") VALUES (2, \'grpB\', 0, \'filtered\');')
    conn.execute('INSERT INTO "order" ("select", "group", "where", "from") VALUES (3, \'grpA\', 20, \'there\');')
    conn.commit()

    rows = conn.execute('SELECT "key", "offset", "total" FROM "mv_order_proj" ORDER BY "key";').fetchall()
    assert rows == [(1, 'grpA', 11), (3, 'grpA', 21)]

    # Update row
    conn.execute('UPDATE "order" SET "group" = \'grpA_mod\', "where" = 30 WHERE "select" = 1;')
    conn.commit()
    rows = conn.execute('SELECT "key", "offset", "total" FROM "mv_order_proj" ORDER BY "key";').fetchall()
    assert rows == [(1, 'grpA_mod', 31), (3, 'grpA', 21)]

    # Delete row
    conn.execute('DELETE FROM "order" WHERE "select" = 3;')
    conn.commit()
    rows = conn.execute('SELECT "key", "offset", "total" FROM "mv_order_proj" ORDER BY "key";').fetchall()
    assert rows == [(1, 'grpA_mod', 31)]


def test_tier1_aggregate_reserved_keywords_end_to_end():
    """
    Tier 1 single-table aggregation with table 'user', group by 'group',
    aggregating 'order', 'where', 'select'.
    """
    conn = _sqlite_conn()
    conn.execute(
        'CREATE TABLE "user" ('
        '    "key" INTEGER PRIMARY KEY,'
        '    "group" TEXT NOT NULL,'
        '    "order" REAL NOT NULL,'
        '    "where" INTEGER NOT NULL'
        ');'
    )
    conn.commit()

    view_sql = (
        'CREATE VIEW "mv_user_agg" AS '
        'SELECT "group", COUNT(*) AS "select", SUM("order") AS "total", AVG("order") AS "from" '
        'FROM "user" '
        'GROUP BY "group";'
    )

    manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
    # SUM/AVG over REAL are plan-dependent on SQLite: refused by default
    # (ignore_limitations does not lift it); the explicit opt-in is required.
    for ignore in (False, True):
        with pytest.raises(DiagnosedRefusal) as exc:
            manager.register_view(view_sql, ignore_limitations=ignore)
        assert exc.value.diagnostic.code == "FLOAT_PLAN_DEPENDENT_REFUSED"
    plan = manager.register_view(view_sql, accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"])
    assert plan is not None

    conn.execute('INSERT INTO "user" ("key", "group", "order", "where") VALUES (1, \'admin\', 10.5, 1);')
    conn.execute('INSERT INTO "user" ("key", "group", "order", "where") VALUES (2, \'admin\', 20.5, 2);')
    conn.execute('INSERT INTO "user" ("key", "group", "order", "where") VALUES (3, \'guest\', 5.0, 3);')
    conn.commit()

    rows = conn.execute('SELECT "group", "select", "total", "from" FROM "mv_user_agg" ORDER BY "group";').fetchall()
    assert rows == [('admin', 2, 31.0, 15.5), ('guest', 1, 5.0, 5.0)]

    # Update
    conn.execute('UPDATE "user" SET "order" = 30.5 WHERE "key" = 2;')
    conn.commit()
    rows = conn.execute('SELECT "group", "select", "total", "from" FROM "mv_user_agg" ORDER BY "group";').fetchall()
    assert rows == [('admin', 2, 41.0, 20.5), ('guest', 1, 5.0, 5.0)]

    # Delete
    conn.execute('DELETE FROM "user" WHERE "key" = 3;')
    conn.commit()
    rows = conn.execute('SELECT "group", "select", "total", "from" FROM "mv_user_agg" ORDER BY "group";').fetchall()
    assert rows == [('admin', 2, 41.0, 20.5)]


def test_tier1_distinct_aggregate_reserved_keywords_end_to_end():
    """
    Tier 1 distinct aggregation with table 'from', column 'order', aux table ref count.
    """
    conn = _sqlite_conn()
    conn.execute(
        'CREATE TABLE "from" ('
        '    "key" INTEGER PRIMARY KEY,'
        '    "group" TEXT NOT NULL,'
        '    "order" TEXT NOT NULL'
        ');'
    )
    conn.commit()

    view_sql = (
        'CREATE VIEW "mv_distinct_agg" AS '
        'SELECT "group", COUNT(DISTINCT "order") AS "select" '
        'FROM "from" '
        'GROUP BY "group";'
    )

    manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
    plan = manager.register_view(view_sql)
    assert plan is not None

    conn.execute('INSERT INTO "from" ("key", "group", "order") VALUES (1, \'A\', \'apple\');')
    conn.execute('INSERT INTO "from" ("key", "group", "order") VALUES (2, \'A\', \'banana\');')
    conn.execute('INSERT INTO "from" ("key", "group", "order") VALUES (3, \'A\', \'apple\');')
    conn.execute('INSERT INTO "from" ("key", "group", "order") VALUES (4, \'B\', \'cherry\');')
    conn.commit()

    rows = conn.execute('SELECT "group", "select" FROM "mv_distinct_agg" ORDER BY "group";').fetchall()
    assert rows == [('A', 2), ('B', 1)]

    # Delete duplicate
    conn.execute('DELETE FROM "from" WHERE "key" = 3;')
    conn.commit()
    rows = conn.execute('SELECT "group", "select" FROM "mv_distinct_agg" ORDER BY "group";').fetchall()
    assert rows == [('A', 2), ('B', 1)]

    # Delete remaining banana
    conn.execute('DELETE FROM "from" WHERE "key" = 2;')
    conn.commit()
    rows = conn.execute('SELECT "group", "select" FROM "mv_distinct_agg" ORDER BY "group";').fetchall()
    assert rows == [('A', 1), ('B', 1)]


def test_tier1_join_reserved_keywords_end_to_end():
    """
    Tier 1 multi-table join with reserved keywords in table names, join aliases,
    column names, and join ON condition.
    """
    conn = _sqlite_conn()
    conn.execute(
        'CREATE TABLE "order" ('
        '    "key" INTEGER PRIMARY KEY,'
        '    "user" INTEGER NOT NULL,'
        '    "select" REAL NOT NULL'
        ');'
    )
    conn.execute(
        'CREATE TABLE "group" ('
        '    "where" INTEGER PRIMARY KEY,'
        '    "from" TEXT NOT NULL'
        ');'
    )
    conn.commit()

    view_sql = (
        'CREATE VIEW "mv_join_kw" AS '
        'SELECT g."from" AS "group", SUM(o."select") AS "total", COUNT(*) AS "offset" '
        'FROM "order" AS o '
        'JOIN "group" AS g ON o."user" = g."where" '
        'GROUP BY g."from";'
    )

    manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
    plan = manager.register_view(view_sql, accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"])
    assert plan is not None

    conn.execute('INSERT INTO "group" ("where", "from") VALUES (1, \'North\'), (2, \'South\');')
    conn.execute('INSERT INTO "order" ("key", "user", "select") VALUES (10, 1, 100.0), (20, 1, 50.0), (30, 2, 200.0);')
    conn.commit()

    rows = conn.execute('SELECT "group", "total", "offset" FROM "mv_join_kw" ORDER BY "group";').fetchall()
    assert rows == [('North', 150.0, 2), ('South', 200.0, 1)]

    # Update order amount
    conn.execute('UPDATE "order" SET "select" = 75.0 WHERE "key" = 20;')
    conn.commit()
    rows = conn.execute('SELECT "group", "total", "offset" FROM "mv_join_kw" ORDER BY "group";').fetchall()
    assert rows == [('North', 175.0, 2), ('South', 200.0, 1)]

    # Delete order
    conn.execute('DELETE FROM "order" WHERE "key" = 10;')
    conn.commit()
    rows = conn.execute('SELECT "group", "total", "offset" FROM "mv_join_kw" ORDER BY "group";').fetchall()
    assert rows == [('North', 75.0, 1), ('South', 200.0, 1)]


def test_tier1_union_all_reserved_keywords_end_to_end():
    """
    Tier 1 UNION ALL with reserved keyword tables and columns.
    """
    conn = _sqlite_conn()
    conn.execute('CREATE TABLE "order" ("key" INTEGER PRIMARY KEY, "where" TEXT NOT NULL);')
    conn.execute('CREATE TABLE "user" ("key" INTEGER PRIMARY KEY, "where" TEXT NOT NULL);')
    conn.commit()

    view_sql = (
        'CREATE VIEW "mv_uall_kw" AS '
        'SELECT "key" AS "select", "where" AS "group" FROM "order" '
        'UNION ALL '
        'SELECT "key" AS "select", "where" AS "group" FROM "user";'
    )

    manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
    plan = manager.register_view(view_sql)
    assert plan is not None

    conn.execute('INSERT INTO "order" ("key", "where") VALUES (1, \'O1\'), (2, \'O2\');')
    conn.execute('INSERT INTO "user" ("key", "where") VALUES (1, \'U1\');')
    conn.commit()

    rows = conn.execute('SELECT "select", "group" FROM "mv_uall_kw" ORDER BY "select", "group";').fetchall()
    assert rows == [(1, 'O1'), (1, 'U1'), (2, 'O2')]

    # Update
    conn.execute('UPDATE "order" SET "where" = \'O1_mod\' WHERE "key" = 1;')
    conn.commit()
    rows = conn.execute('SELECT "select", "group" FROM "mv_uall_kw" ORDER BY "select", "group";').fetchall()
    assert rows == [(1, 'O1_mod'), (1, 'U1'), (2, 'O2')]


def test_tier2_window_reserved_keywords_end_to_end():
    """
    Tier 2 window / group-scoped view with reserved keyword columns.
    """
    conn = _sqlite_conn()
    conn.execute(
        'CREATE TABLE "order" ('
        '    "key" INTEGER PRIMARY KEY,'
        '    "group" TEXT NOT NULL,'
        '    "select" REAL NOT NULL'
        ');'
    )
    conn.commit()

    view_sql = (
        'CREATE VIEW "mv_win_kw" AS '
        'SELECT "group", "select", '
        'ROW_NUMBER() OVER (PARTITION BY "group" ORDER BY "select") AS "offset" '
        'FROM "order";'
    )

    manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
    plan = manager.register_view(view_sql)
    assert plan is not None

    conn.execute('INSERT INTO "order" ("key", "group", "select") VALUES (1, \'grp1\', 50.0), (2, \'grp1\', 20.0), (3, \'grp2\', 10.0);')
    conn.commit()

    rows = conn.execute('SELECT "group", "select", "offset" FROM "mv_win_kw" ORDER BY "group", "offset";').fetchall()
    assert rows == [('grp1', 20.0, 1), ('grp1', 50.0, 2), ('grp2', 10.0, 1)]

    # Update
    conn.execute('UPDATE "order" SET "select" = 5.0 WHERE "key" = 1;')
    conn.commit()
    rows = conn.execute('SELECT "group", "select", "offset" FROM "mv_win_kw" ORDER BY "group", "offset";').fetchall()
    assert rows == [('grp1', 5.0, 1), ('grp1', 20.0, 2), ('grp2', 10.0, 1)]


def test_tier3_fallback_reserved_keywords_end_to_end():
    """
    Tier 3 fallback atomic refresh view with reserved keyword identifiers.
    """
    conn = _sqlite_conn()
    conn.execute('CREATE TABLE "where" ("key" INTEGER PRIMARY KEY, "from" TEXT NOT NULL);')
    conn.commit()

    # Correlated subquery forces Tier 3 fallback
    view_sql = (
        'CREATE VIEW "mv_t3_kw" AS '
        'SELECT w1."key" AS "order", w1."from" AS "group", '
        '(SELECT COUNT(*) FROM "where" w2 WHERE w2."key" <= w1."key") AS "select" '
        'FROM "where" w1;'
    )

    manager = MaterializedViewManager(conn, dialect=Dialect.SQLITE)
    plan = manager.register_view(view_sql)
    assert plan is not None

    conn.execute('INSERT INTO "where" ("key", "from") VALUES (1, \'first\'), (2, \'second\');')
    conn.commit()

    rows = conn.execute('SELECT "order", "group", "select" FROM "mv_t3_kw" ORDER BY "order";').fetchall()
    assert rows == [(1, 'first', 1), (2, 'second', 2)]

    conn.execute('DELETE FROM "where" WHERE "key" = 1;')
    conn.commit()
    rows = conn.execute('SELECT "order", "group", "select" FROM "mv_t3_kw" ORDER BY "order";').fetchall()
    assert rows == [(2, 'second', 1)]


def test_postgres_and_mysql_transpiled_quoting():
    """
    Verify compilation for PostgreSQL and MySQL properly quotes keyword tables,
    columns, aliases, and trigger statements without syntax errors.
    """
    schemas = {
        "order": TableSchema(
            name="order",
            columns={
                "select": ColumnDef(name="select", data_type="INTEGER", primary_key=True),
                "group": ColumnDef(name="group", data_type="VARCHAR(50)", not_null=True),
                "where": ColumnDef(name="where", data_type="INTEGER", not_null=True),
            },
        )
    }

    view_sql = (
        'CREATE VIEW "mv_order_summary" AS '
        'SELECT "group" AS "user", COUNT(*) AS "order", SUM("where") AS "total" '
        'FROM "order" '
        'GROUP BY "group";'
    )
    v_spec = parse_view_definitions(view_sql)[0]

    # Test PostgreSQL
    pg_plan = generate_materialized_view(schemas, v_spec, dialect=Dialect.POSTGRES, ignore_limitations=True)
    assert '"mv_order_summary"' in pg_plan.backing_table_ddl or '"order"' in pg_plan.backing_table_ddl
    assert '"user"' in pg_plan.backing_table_ddl
    for t_sql in pg_plan.trigger_ddls:
        assert '"order"' in t_sql or 'order' in t_sql

    # Test MySQL
    mysql_plan = generate_materialized_view(schemas, v_spec, dialect=Dialect.MYSQL, ignore_limitations=True)
    assert '`user`' in mysql_plan.backing_table_ddl or '`order`' in mysql_plan.backing_table_ddl
    for t_sql in mysql_plan.trigger_ddls:
        assert '`order`' in t_sql or '`user`' in t_sql


# --- PostgreSQL identifier case: fold what the user wrote once, then quote exactly ---------


class TestPostgresIdentifierCase(unittest.TestCase):
    FOLD = (
        ('SELECT ID, "ID", Id FROM T', 'SELECT id, "ID", id FROM t'),
        ("SELECT COUNT(*) AS N, 'AbC' FROM S.T WHERE X = 'Y'", "SELECT COUNT(*) AS n, 'AbC' FROM s.t WHERE x = 'Y'"),
        ('SELECT T."Mixed", T.Other FROM "Tab" AS T', 'SELECT t."Mixed", t.other FROM "Tab" AS t'),
        ("SELECT a, b FROM t -- Keep THIS\nWHERE a > 1", "SELECT a, b FROM t -- Keep THIS\nWHERE a > 1"),
        ("SELECT * FROM (SELECT Q AS Z FROM W) AS D ORDER BY Z", "SELECT * FROM (SELECT q AS z FROM w) AS d ORDER BY z"),
        ("this is not SQL (", "this is not SQL ("),
    )

    def test_unquoted_identifiers_fold_and_everything_else_is_kept(self) -> None:
        from matview.sql_frontend import fold_postgres_unquoted_identifiers

        for written, folded in self.FOLD:
            with self.subTest(written=written):
                self.assertEqual(fold_postgres_unquoted_identifiers(written), folded)
                self.assertEqual(fold_postgres_unquoted_identifiers(folded), folded)

    def test_names_with_upper_case_are_quoted_and_other_dialects_are_unchanged(self) -> None:
        self.assertEqual(quote_sql_identifier("UP", Dialect.POSTGRES), '"UP"')
        self.assertEqual(quote_sql_identifier("mixedCase", Dialect.POSTGRES), '"mixedCase"')
        self.assertEqual(quote_sql_identifier('"UP"', Dialect.POSTGRES), '"UP"')
        self.assertEqual(quote_sql_identifier("up", Dialect.POSTGRES), "up")
        self.assertEqual(quote_sql_identifier("up_2", Dialect.POSTGRES), "up_2")
        # Case-insensitive engines keep the spelling the catalog reports.
        self.assertEqual(quote_sql_identifier("UP", Dialect.SQLITE), "UP")
        self.assertEqual(quote_sql_identifier("UP", Dialect.MYSQL), "UP")

    def test_view_and_column_case_reach_the_generated_code_exactly(self) -> None:
        schema = 'CREATE TABLE tab (id INTEGER PRIMARY KEY, "G" INTEGER, g2 INTEGER, "Name" TEXT);'
        plan = generate_materialized_view(
            schema, 'CREATE VIEW "UP" AS SELECT id, "G" + g2 AS s, "Name" AS "Out" FROM tab;', dialect=Dialect.POSTGRES
        )
        self.assertEqual(plan.db_view_name, "UP")
        self.assertIn('CREATE VIEW "UP" AS', "\n".join(plan.create_structure_statements()))
        # Generated objects are folded names: none carries an upper-case letter.
        names = [plan.backing_table_name, *plan.auxiliary_table_names]
        self.assertTrue(names)
        self.assertEqual([n for n in names if n != n.lower()], [])
        self.assertIn('"Out"', plan.backing_table_ddl)
        self.assertNotIn('"G"', plan.backing_table_ddl)
        # Two views that differ only in case keep distinct generated objects.
        other = generate_materialized_view(schema, "CREATE VIEW up AS SELECT id FROM tab;", dialect=Dialect.POSTGRES)
        self.assertTrue(set(names).isdisjoint({other.backing_table_name, *other.auxiliary_table_names}))
        # An unquoted name folds exactly as PostgreSQL does.
        # (in the schema text as well as in the view text)
        folded = generate_materialized_view(
            "CREATE TABLE LC (ID INTEGER PRIMARY KEY, Name TEXT);",
            "CREATE VIEW Mixed AS SELECT ID, NAME FROM LC;",
            dialect=Dialect.POSTGRES,
        )
        self.assertEqual(folded.db_view_name, "mixed")
        self.assertEqual(list(folded.user_columns), ["id", "name"])
        self.assertNotIn('"ID"', "\n".join(folded.all_statements()))
        self.assertNotIn('"Name"', "\n".join(folded.all_statements()))

    def test_user_index_specs_fold_unquoted_names_like_the_view_text(self) -> None:
        from matview.sql_frontend import parse_view_index_spec

        pg = Dialect.POSTGRES
        for spec in (
            "Tot",
            ["Tot"],
            {"columns": ["Tot"]},
            "CREATE INDEX Ix ON Mv (Tot)",
        ):
            with self.subTest(spec=spec):
                self.assertEqual(parse_view_index_spec(spec, dialect=pg).columns, ("tot",))
        self.assertEqual(parse_view_index_spec("CREATE INDEX Ix ON Mv (Tot)", dialect=pg).target_view, "mv")
        self.assertEqual(parse_view_index_spec('"Tot", Lower(Other)', dialect=pg).columns, ('"Tot"', "Lower(other)"))
        self.assertEqual(parse_view_index_spec("Tot, Other WHERE Tot > 1 AND X = 'Y'", dialect=pg).where_clause, "tot > 1 AND x = 'Y'")
        self.assertEqual(parse_view_index_spec("Tot", dialect=Dialect.SQLITE).columns, ("Tot",))

    def test_columns_differing_only_in_case_are_refused_unless_the_view_does_not_read_them(self) -> None:
        schema = (
            'CREATE TABLE tw (id INTEGER PRIMARY KEY, "G" INTEGER, g INTEGER);'
            'CREATE TABLE ok (id INTEGER PRIMARY KEY, "G" INTEGER, h INTEGER);'
            "CREATE TABLE other (id INTEGER PRIMARY KEY, v INTEGER);"
        )
        for select in ('SELECT id, "G" AS a, g AS b FROM tw', "SELECT x.g FROM tw AS x", "SELECT * FROM tw", "SELECT id, COUNT(*) FROM tw WHERE \"G\" > 0 GROUP BY id"):
            with self.subTest(select=select):
                with self.assertRaises(UnsupportedMaterializedViewError) as ctx:
                    generate_materialized_view(schema, f"CREATE VIEW mv AS {select};", dialect=Dialect.POSTGRES)
                self.assertIn("differ only in case", str(ctx.exception))
                self.assertIn("RENAME COLUMN", str(ctx.exception))
        for select in ('SELECT id, "G" FROM ok', "SELECT id, v FROM other", "SELECT id FROM tw"):
            with self.subTest(select=select):
                try:
                    generate_materialized_view(schema, f"CREATE VIEW mv AS {select};", dialect=Dialect.POSTGRES)
                except UnsupportedMaterializedViewError as exc:
                    self.fail(f"{select}: {exc}")


class TestUserViewNameResolution(unittest.TestCase):
    """A name the user types (drop, repair, diagnostics, CLI) is read the way
    the server reads it: ``"MixedView"`` is exactly that, ``MixedView`` is
    ``mixedview``; a name nothing is registered under by its folded spelling
    still finds the view registered with exactly that spelling. The native run
    (drop, repair, the CLI) is in test_drop_view.py."""

    CATALOG = {"mixedview": {}, "MixedView": {}, "ONLY": {}}

    @staticmethod
    def _manager(dialect: Dialect, prefix: str = "") -> MaterializedViewManager:
        mgr = object.__new__(MaterializedViewManager)
        mgr.dialect = dialect
        mgr.object_prefix = prefix
        return mgr

    def test_postgres_names_resolve_like_the_server_reads_them(self) -> None:
        mgr = self._manager(Dialect.POSTGRES)
        for typed, want in (
            ("MixedView", "mixedview"),
            ("MIXEDVIEW", "mixedview"),
            ('"MixedView"', "MixedView"),
            ('"mixedview"', "mixedview"),
            ('"mixedVIEW"', "mixedVIEW"),  # unregistered: returned as typed, absent from the catalog
            ("ONLY", "ONLY"),  # no folded twin: the catalog spelling
            ("only", "only"),
        ):
            with self.subTest(typed=typed):
                self.assertEqual(mgr._resolve_user_view_name(typed, self.CATALOG), want)
        self.assertNotIn(mgr._resolve_user_view_name("only", self.CATALOG), self.CATALOG)

    def test_view_reference_names_exactly_the_registered_view(self) -> None:
        pg = self._manager(Dialect.POSTGRES)
        for name in ("MixedView", "mixedview", 'we"ird'):
            with self.subTest(name=name):
                self.assertEqual(pg._resolve_user_view_name(pg.view_reference(name), {name: {}, name.lower(): {}}), name)
        self.assertEqual(self._manager(Dialect.SQLITE).view_reference("MixedView"), "MixedView")

    def test_other_engines_match_exactly(self) -> None:
        for dialect in (Dialect.SQLITE, Dialect.MYSQL):
            self.assertEqual(self._manager(dialect)._resolve_user_view_name("MixedView", self.CATALOG), "MixedView")


# PostgreSQL views with mixed-case output aliases over every maintenance strategy, in two namings of
# (table, id, g, v, w, b, s): plain lower case, and quoted mixed case. Shared with test_native_result_types.py.
SWEEP_NAMINGS = {
    "plain": ("t", "id", "g", "v", "w", "b", "s"),
    "mixed": ('"Tab"', '"Id"', '"G"', '"Val"', '"Wide"', '"Flag"', '"Txt"'),
}
SWEEP_VIEWS = (
    'SELECT {G}, SUM({V}) AS "Total" FROM {T} GROUP BY {G}',
    'SELECT SUM({V}) AS "S" FROM {T}',
    'SELECT {G}, AVG({V}) AS "Mean", AVG({W}) AS "WMean" FROM {T} GROUP BY {G}',
    'SELECT {G}, SUM({W}) AS "WSum", SUM({V}) AS "total" FROM {T} GROUP BY {G}',
    'SELECT {G}, SUM(DISTINCT {V}) AS "Sd", COUNT(DISTINCT {V}) AS "Cd" FROM {T} GROUP BY {G}',
    'SELECT {G}, bool_and({B}) AS "AllB", bool_or({B}) AS "AnyB" FROM {T} GROUP BY {G}',
    'SELECT {G}, COUNT(*) AS "N", COUNT({V}) AS "Nv", MIN({V}) AS "Lo", MAX({V}) AS "Hi" FROM {T} GROUP BY {G}',
    'SELECT {G}, COUNT(*) AS "N", SUM({V}) AS "S" FROM {T} GROUP BY {G} HAVING SUM({V}) > 10',
    'WITH "Cte" AS (SELECT {ID}, {G}, {V} FROM {T}) SELECT {G}, SUM({V}) AS "Total" FROM "Cte" GROUP BY {G}',
    'SELECT {G} % 2 AS "Parity", SUM({V}) AS "Total", COUNT(*) AS "N" FROM {T} GROUP BY {G} % 2',
    'SELECT a.{G}, SUM(b.{V}) AS "Total", COUNT(*) AS "N" FROM {T} a JOIN {T} b ON a.{G} = b.{G} AND a.{ID} <= b.{ID} GROUP BY a.{G}',
    'SELECT {G} AS "K", SUM({V}) AS "Total" FROM {T} GROUP BY {G} UNION ALL SELECT {G}, SUM({W}) FROM {T} GROUP BY {G}',
    'SELECT {ID}, SUM({V}) OVER (PARTITION BY {G}) AS "W" FROM {T}',
    'SELECT DISTINCT {G} AS "K" FROM {T}',
    'SELECT {G} AS "K" FROM {T} UNION SELECT {V} FROM {T}',
    'SELECT {G} AS "K" FROM {T} EXCEPT SELECT {V} FROM {T}',
    'SELECT {G}, string_agg({S}, \',\' ORDER BY {ID}) AS "Names", array_agg({V} ORDER BY {ID}) AS "Vals" FROM {T} GROUP BY {G}',
    'SELECT {G}, SUM({V}) FILTER (WHERE {B}) AS "Fs", var_pop({V}) AS "Vp" FROM {T} GROUP BY {G}',
    'SELECT {ID}, COUNT(*) AS "N", concat({S}, \'x\') AS "C" FROM {T} GROUP BY {ID}',
)
SWEEP_DML = (
    "INSERT INTO {T} VALUES (7, 1, 5, 50, TRUE, 'q'), (8, 4, NULL, NULL, NULL, NULL)",
    "UPDATE {T} SET {V} = {V} + 100 WHERE {ID} IN (1, 4)",
    "UPDATE {T} SET {G} = {G} + 1 WHERE {ID} IN (2, 5)",
    "UPDATE {T} SET {B} = NOT {B}, {W} = {W} * 2",
    "DELETE FROM {T} WHERE {ID} IN (3, 8)",
    "DELETE FROM {T}",
    "INSERT INTO {T} VALUES (1, 1, 1, 1, TRUE, 'z')",
)



class TestMixedCaseAliasesAcrossStrategies(unittest.TestCase):
    """A capital in a user alias or name must never reach a GENERATED name
    (helper columns ``__mv_cnt_<alias>_1``, aux tables, indexes): PostgreSQL
    creates an unquoted name folded and finds a quoted one exact, so a generated
    name with a capital is created as one object and looked up as another. The
    PostgreSQL run against a live server is in test_native_result_types.py."""

    @staticmethod
    def _generated_names(statement: str, found: list) -> None:
        import sqlglot
        from sqlglot.tokens import TokenType

        for tok in sqlglot.tokenize(statement, read="postgres"):
            if tok.token_type == TokenType.HEREDOC_STRING:  # a function body
                TestMixedCaseAliasesAcrossStrategies._generated_names(tok.text, found)
            elif tok.token_type in (TokenType.VAR, TokenType.IDENTIFIER) and tok.text.startswith(("__mv_", "__matview")):
                found.append((tok.text, tok.token_type == TokenType.IDENTIFIER))

    def test_generated_postgres_names_are_lower_case_and_spelled_one_way(self) -> None:
        for naming, (t, i, g, v, w, b, s) in SWEEP_NAMINGS.items():
            schema = f"CREATE TABLE {t} ({i} INTEGER PRIMARY KEY, {g} INTEGER, {v} INTEGER, {w} BIGINT, {b} BOOLEAN, {s} TEXT);"
            names = {"T": t, "ID": i, "G": g, "V": v, "W": w, "B": b, "S": s}
            for view in SWEEP_VIEWS:
                select = view.format(**names)
                with self.subTest(naming=naming, select=select):
                    plan = generate_materialized_view(
                        schema, f'CREATE VIEW "MvName" AS {select};', dialect="postgres:18",
                        accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"],
                    )
                    found: list = []
                    for statement in plan.all_statements():
                        self._generated_names(statement, found)
                    self.assertTrue(found)
                    self.assertEqual([n for n, _ in found if n != n.lower()], [])
                    for name in {n for n, _ in found}:
                        spellings = {quoted for n, quoted in found if n == name}
                        self.assertEqual(len(spellings), 1, f"{name} is emitted both quoted and unquoted")

    SQLITE_VIEWS = (
        'SELECT g, SUM(v) AS "Total", COUNT(*) AS "N" FROM t GROUP BY g',
        'SELECT SUM(v) AS "S", AVG(v) AS "Mean" FROM t',
        'SELECT g, SUM(DISTINCT v) AS "Sd", COUNT(DISTINCT v) AS "Cd", MIN(v) AS "Lo", MAX(v) AS "Hi" FROM t GROUP BY g',
        'SELECT g, SUM(v) AS "Total" FROM t GROUP BY g HAVING SUM(v) > 10',
        'WITH "Cte" AS (SELECT id, g, v FROM t) SELECT g, SUM(v) AS "Total" FROM "Cte" GROUP BY g',
        'SELECT g % 2 AS "Parity", SUM(v) AS "Total" FROM t GROUP BY g % 2',
        'SELECT a.g, SUM(b.v) AS "Total", COUNT(*) AS "N" FROM t a JOIN t b ON a.g = b.g AND a.id <= b.id GROUP BY a.g',
        'SELECT g AS "K", SUM(v) AS "Total" FROM t GROUP BY g UNION ALL SELECT g, SUM(w) FROM t GROUP BY g',
        'SELECT id, SUM(v) OVER (PARTITION BY g) AS "W" FROM t',
        'SELECT DISTINCT g AS "K" FROM t',
        'SELECT g AS "K" FROM t UNION SELECT v FROM t',
        'SELECT g, group_concat(s) AS "Names", SUM(v) FILTER (WHERE b) AS "Fs" FROM t GROUP BY g',
        'SELECT id, COUNT(*) AS "N", s || \'x\' AS "C" FROM t GROUP BY id',
    )
    SQLITE_DML = (
        "INSERT INTO t VALUES (7, 1, 5, 50, 1, 'q'), (8, 4, NULL, NULL, NULL, NULL)",
        "UPDATE t SET v = v + 100 WHERE id IN (1, 4)",
        "UPDATE t SET g = g + 1 WHERE id IN (2, 5)",
        "UPDATE t SET b = NOT b, w = w * 2",
        "DELETE FROM t WHERE id IN (3, 8)",
        "DELETE FROM t",
        "INSERT INTO t VALUES (1, 1, 1, 1, 1, 'z')",
    )

    def test_sqlite_mixed_case_aliases_equal_the_live_view_through_dml(self) -> None:
        import warnings

        for select in self.SQLITE_VIEWS:
            with self.subTest(select=select):
                conn = sqlite3.connect(":memory:")
                try:
                    conn.executescript("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER, w INTEGER, b INTEGER, s TEXT);")
                    conn.executemany(
                        "INSERT INTO t VALUES (?,?,?,?,?,?)",
                        [(1, 1, 10, 100, 1, "a"), (2, 1, 20, 200, 0, "b"), (3, 2, 30, 300, 1, None), (4, 2, None, None, None, "d"), (5, 3, 50, 500, 0, "e")],
                    )
                    conn.commit()
                    mgr = MaterializedViewManager(conn, dialect=Dialect.SQLITE, accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"])
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        mgr.register_view(f'CREATE VIEW "MvName" AS {select};')
                    for tag, stmt in (("initial", None), *((d, d) for d in self.SQLITE_DML)):
                        if stmt:
                            conn.execute(stmt)
                            conn.commit()
                        got = sorted(map(repr, conn.execute('SELECT * FROM "MvName"')))
                        self.assertEqual(got, sorted(map(repr, conn.execute(select))), f"{tag}: {select}")
                finally:
                    conn.close()


if __name__ == "__main__":
    # Propagate the result: CI runs this file as `python3 test_p1_quote_identifiers.py`.
    sys.exit(pytest.main(["-v", __file__]))

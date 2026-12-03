#!/usr/bin/env python3
"""Tests for P2 index intelligence: base index introspection, leveraging, recommendations, and aux/backing auto-indexes."""

from __future__ import annotations

import os
import sqlite3
import unittest

import sqlalchemy as sa
import sqlglot
from sqlglot import exp

import matview_sync as ms
from matview.diagnostics import DiagnosedRefusal


def _primary_key_columns(ddl: object) -> list:
    """Column names of the table-level PRIMARY KEY of a backing CREATE TABLE (parsed)."""
    import sqlglot
    from sqlglot import exp

    tree = sqlglot.parse_one(str(ddl or ""), read="mysql")
    pk = next((c for c in tree.find_all(exp.PrimaryKey)), None)
    return [e.name for e in pk.expressions] if pk is not None else []


class TestBaseTableIndexIntrospectionAndLeveraging(unittest.TestCase):
    def test_parse_table_schema_captures_indexes_unique_and_composite_pk_order(self) -> None:
        ddl = """
        CREATE TABLE orders (
            tenant_id INTEGER NOT NULL,
            order_id INTEGER NOT NULL,
            customer_id INTEGER NOT NULL,
            region TEXT NOT NULL,
            code VARCHAR(16) UNIQUE,
            PRIMARY KEY (tenant_id, order_id),
            UNIQUE (region, customer_id)
        );
        CREATE INDEX idx_orders_cust_region ON orders (customer_id, region);
        CREATE INDEX idx_orders_partial ON orders (region) WHERE tenant_id > 0;
        """
        schemas = ms.parse_table_schema(ddl, dialect=ms.Dialect.POSTGRES)
        orders = schemas["orders"]

        self.assertEqual(orders.pk_columns, ("tenant_id", "order_id"))
        self.assertTrue(orders.has_index_covering(["tenant_id"]))
        self.assertTrue(orders.has_index_covering(["tenant_id", "order_id"]))
        # Trailing PK column is not a leftmost prefix
        self.assertFalse(orders.has_index_covering(["order_id"]))

        # Secondary index prefix checks
        self.assertTrue(orders.has_index_covering(["customer_id"]))
        self.assertTrue(orders.has_index_covering(["customer_id", "region"]))
        self.assertIn("idx_orders_cust_region", orders.covering_indexes_for(["customer_id"]))

        # Partial index should not satisfy unconditional full-table lookups unless partial_ok=True
        self.assertTrue(orders.has_index_covering(["region"]))  # via table UNIQUE (region, customer_id)
        self.assertEqual(orders.covering_indexes_for(["code"]), ("uq_orders_code",))

        ddl_only_partial = """
        CREATE TABLE events (id INTEGER PRIMARY KEY, region TEXT);
        CREATE INDEX idx_ev_partial ON events (region) WHERE id > 0;
        """
        ev_schema = ms.parse_table_schema(ddl_only_partial, dialect=ms.Dialect.POSTGRES)["events"]
        self.assertFalse(ev_schema.has_index_covering(["region"]))
        self.assertTrue(ev_schema.has_index_covering(["region"], partial_ok=True))

    def test_introspect_sqlite_and_sqlalchemy_capture_indexes(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(
                """
                CREATE TABLE depts (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
                CREATE TABLE emps (
                    id INTEGER PRIMARY KEY,
                    dept_id INTEGER NOT NULL,
                    email TEXT UNIQUE,
                    salary INTEGER NOT NULL
                );
                CREATE INDEX idx_emps_dept ON emps (dept_id);
                """
            )
            schemas = ms.introspect_database_schemas(conn, dialect=ms.Dialect.SQLITE)
            emps = schemas["emps"]
            self.assertTrue(emps.has_index_covering(["dept_id"]))
            self.assertIn("idx_emps_dept", emps.covering_indexes_for(["dept_id"]))
            self.assertTrue(emps.has_index_covering(["email"]))

            # Also verify PRAGMA fallback path on SQLite when DDL is bypassed or via SQLAlchemy Engine
            eng = sa.create_engine(
                "sqlite:///:memory:",
                creator=lambda: conn,
            )
            # Use a fresh file-less SA engine bound to its own connection to test SA inspector directly
        finally:
            conn.close()

        eng = sa.create_engine("sqlite:///:memory:")
        try:
            with eng.begin() as sa_conn:
                sa_conn.exec_driver_sql(
                    "CREATE TABLE items (tenant INTEGER NOT NULL, id INTEGER NOT NULL, grp TEXT, val INT, PRIMARY KEY (tenant, id));"
                )
                sa_conn.exec_driver_sql("CREATE INDEX idx_items_grp_val ON items (grp, val);")
                sa_schemas = ms.introspect_database_schemas(sa_conn, dialect=ms.Dialect.SQLITE)
                items = sa_schemas["items"]
                self.assertEqual(items.pk_columns, ("tenant", "id"))
                self.assertTrue(items.has_index_covering(["grp"]))
                self.assertTrue(items.has_index_covering(["grp", "val"]))
                self.assertFalse(items.has_index_covering(["val"]))
        finally:
            eng.dispose()

    def test_introspect_postgres_and_mysql_metadata_queries_capture_indexes(self) -> None:
        class _FakeCursor:
            def __init__(self, dialect_tag: str) -> None:
                self.dialect_tag = dialect_tag
                self._rows = []

            def execute(self, sql: str) -> None:
                low = sql.lower()
                if self.dialect_tag == "postgres":
                    if "constraint_type = 'primary key'" in low:
                        self._rows = [("orders", "id")]
                    elif "constraint_type = 'foreign key'" in low:
                        self._rows = []
                    elif "from pg_indexes" in low:
                        self._rows = [
                            ("orders", "orders_pkey", "CREATE UNIQUE INDEX orders_pkey ON orders USING btree (id)"),
                            ("orders", "idx_orders_dept", "CREATE INDEX idx_orders_dept ON orders USING btree (dept_id)"),
                        ]
                    elif "from information_schema.columns" in low:
                        self._rows = [
                            ("orders", "id", "integer", "NO", None),
                            ("orders", "dept_id", "integer", "NO", None),
                        ]
                else:
                    if "referential_constraints" in low:
                        self._rows = []
                    elif "information_schema.statistics" in low:
                        self._rows = [
                            ("orders", "PRIMARY", 0, "id"),
                            ("orders", "idx_orders_dept", 1, "dept_id"),
                        ]
                    elif "information_schema.columns" in low:
                        self._rows = [
                            ("orders", "id", "int", "NO", "PRI", "int"),
                            ("orders", "dept_id", "int", "NO", "MUL", "int"),
                        ]

            def fetchall(self):
                return list(self._rows)

            def close(self) -> None:
                pass

        class _FakeConn:
            def __init__(self, dialect_tag: str) -> None:
                self._dialect_tag = dialect_tag

            def cursor(self):
                return _FakeCursor(self._dialect_tag)

        pg_schemas = ms.introspect_database_schemas(_FakeConn("postgres"), dialect=ms.Dialect.POSTGRES)
        self.assertTrue(pg_schemas["orders"].has_index_covering(["dept_id"]))
        self.assertIn("idx_orders_dept", pg_schemas["orders"].covering_indexes_for(["dept_id"]))

        my_schemas = ms.introspect_database_schemas(_FakeConn("mysql"), dialect=ms.Dialect.MYSQL)
        self.assertEqual(my_schemas["orders"].pk_columns, ("id",))
        self.assertTrue(my_schemas["orders"].has_index_covering(["dept_id"]))
        self.assertIn("idx_orders_dept", my_schemas["orders"].covering_indexes_for(["dept_id"]))


class TestRecommendedBaseIndexesAndAutoIndexes(unittest.TestCase):
    def test_join_proposes_missing_base_index_and_leverages_existing_index(self) -> None:
        base_schema = """
        CREATE TABLE depts (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
        CREATE TABLE emps (id INTEGER PRIMARY KEY, dept_id INTEGER NOT NULL, salary INTEGER NOT NULL);
        """
        view_sql = """
        CREATE VIEW mv_dept_sal AS
        SELECT d.name AS dept_name, COUNT(*) AS emp_cnt, SUM(e.salary) AS total_sal
        FROM emps e
        INNER JOIN depts d ON e.dept_id = d.id
        GROUP BY d.name;
        """
        # SUM over a column of a non-STRICT table may accumulate REAL values:
        # refused by default, so the scenarios opt in to the maintained strategy.
        with self.assertRaises(DiagnosedRefusal) as refused:
            ms.generate_materialized_view(base_schema, view_sql, dialect=ms.Dialect.SQLITE, ignore_limitations=True)
        self.assertEqual(refused.exception.diagnostic.code, "FLOAT_PLAN_DEPENDENT_REFUSED")
        plan_unindexed = ms.generate_materialized_view(
            base_schema, view_sql, dialect=ms.Dialect.SQLITE,
            accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"],
        )
        # depts.id is already PK (leveraged); emps.dept_id is unindexed (join key,
        # recommended). SQLite SUM over a join is recomputed per group from the
        # base tables, so the group key depts.name is recommended as well.
        recs = {r["index_name"]: r for r in plan_unindexed.diagnostics.details["base_index_recommendations"]}
        self.assertEqual(
            {(r["table"], tuple(r["columns"]), r["reason"]) for r in recs.values()},
            {
                ("emps", ("dept_id",), "join_on_key (INNER JOIN)"),
                ("depts", ("name",), "sqlite_native_sum_avg_group_recompute"),
            },
        )
        self.assertEqual(len(plan_unindexed.recommended_base_indexes), 2)
        used_tables = {u["table"] for u in plan_unindexed.diagnostics.details["existing_base_indexes_used"]}
        self.assertIn("depts", used_tables)

        # Executing the recommended base-table DDL on live SQLite succeeds
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(base_schema)
            for rec_ddl in plan_unindexed.recommended_base_indexes:
                conn.execute(rec_ddl)
            conn.executescript(plan_unindexed.render_sql_script())
        finally:
            conn.close()

        # Recompiling with existing index eliminates recommendation and records leverage
        indexed_schema = base_schema + "\nCREATE INDEX idx_emps_dept ON emps (dept_id);\nCREATE INDEX idx_depts_name ON depts (name);"
        plan_indexed = ms.generate_materialized_view(
            indexed_schema, view_sql, dialect=ms.Dialect.SQLITE,
            accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"],
        )
        self.assertEqual(tuple(plan_indexed.recommended_base_indexes), ())
        used_idx_names = {
            name
            for entry in plan_indexed.diagnostics.details["existing_base_indexes_used"]
            for name in entry["indexes"]
        }
        self.assertIn("idx_emps_dept", used_idx_names)

    def test_minmax_and_tier2_propose_group_base_indexes_and_skip_mysql_text(self) -> None:
        schema_sql = """
        CREATE TABLE sales (id INTEGER PRIMARY KEY, region TEXT NOT NULL, amount INTEGER NOT NULL);
        """
        view_sql = """
        CREATE VIEW mv_region_minmax AS
        SELECT region, MIN(amount) AS min_amt, MAX(amount) AS max_amt
        FROM sales
        GROUP BY region;
        """
        plan_sq = ms.generate_materialized_view(schema_sql, view_sql, dialect=ms.Dialect.SQLITE)
        self.assertTrue(
            any("sales" in ddl and "region" in ddl for ddl in plan_sq.recommended_base_indexes),
            f"Expected base index recommendation on sales(region), got {plan_sq.recommended_base_indexes}",
        )

        # MySQL cannot create unprefixed indexes on TEXT columns
        plan_my = ms.generate_materialized_view(
            schema_sql, view_sql, dialect=ms.Dialect.MYSQL, ignore_limitations=True
        )
        self.assertEqual(tuple(plan_my.recommended_base_indexes), ())

    def test_mysql_tier2_single_table_store_uses_natural_group_primary_key(self) -> None:
        view_sql = """
        CREATE VIEW mv_order_ids AS
        SELECT tenant_id, region_id, GROUP_CONCAT(id ORDER BY id) AS order_ids
        FROM orders
        GROUP BY tenant_id, region_id;
        """

        def plan_for(region_type: str, engine_version: str = "mysql:8.4") -> ms.MaterializedViewPlan:
            schema = (
                "CREATE TABLE orders (id BIGINT PRIMARY KEY, tenant_id BIGINT NOT NULL, "
                f"region_id {region_type});"
            )
            return ms.generate_materialized_view(
                schema, view_sql, dialect=ms.Dialect.MYSQL, engine_version=engine_version, ignore_limitations=True
            )

        # Exact fixed-width NOT NULL keys: the natural key is the clustered PK and
        # the composite group index is redundant.
        for region_type in (
            "INTEGER NOT NULL", "SMALLINT UNSIGNED NOT NULL", "DECIMAL(10,3) NOT NULL", "DATE NOT NULL",
            "DATETIME(6) NOT NULL", "TIME(3) NOT NULL", "YEAR NOT NULL", "BIT(4) NOT NULL", "BOOLEAN NOT NULL",
        ):
            for engine_version in ("mysql:8.4", "mariadb:11.8"):
                with self.subTest(region_type=region_type, engine=engine_version):
                    plan = plan_for(region_type, engine_version)
                    self.assertEqual(plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
                    self.assertEqual(_primary_key_columns(plan.backing_table_ddl), ["tenant_id", "region_id"])
                    self.assertFalse(any("__grp" in ddl for ddl in plan.index_ddls), plan.index_ddls)

        # A nullable key is not a valid primary key, character keys depend on a
        # collation and a key length, FLOAT/DOUBLE equate -0.0 and 0.0, TIMESTAMP
        # converts through the session time zone, generated columns may change
        # definition: all keep the hidden row id and the composite group index.
        for region_type in (
            "INTEGER", "VARCHAR(32) NOT NULL", "CHAR(4) NOT NULL", "DOUBLE NOT NULL", "FLOAT NOT NULL",
            "TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP", "INTEGER AS (id + 1) STORED NOT NULL",
        ):
            with self.subTest(region_type=region_type):
                plan = plan_for(region_type)
                self.assertEqual(_primary_key_columns(plan.backing_table_ddl), [])
                self.assertTrue(any("__grp" in ddl for ddl in plan.index_ddls), plan.index_ddls)

        # Joins, expressions as keys and PostgreSQL/SQLite are out of scope.
        schema = (
            "CREATE TABLE orders (id BIGINT PRIMARY KEY, tenant_id BIGINT NOT NULL, region_id INTEGER NOT NULL);"
            "CREATE TABLE regions (region_id INTEGER PRIMARY KEY, name VARCHAR(10) NOT NULL);"
        )
        for other_sql, dialect in (
            ("CREATE VIEW mv_order_ids AS SELECT o.tenant_id, r.region_id, GROUP_CONCAT(o.id ORDER BY o.id) AS ids "
             "FROM orders o JOIN regions r ON r.region_id = o.region_id GROUP BY o.tenant_id, r.region_id;", ms.Dialect.MYSQL),
            ("CREATE VIEW mv_order_ids AS SELECT tenant_id + 1 AS t1, GROUP_CONCAT(id ORDER BY id) AS ids "
             "FROM orders GROUP BY tenant_id + 1;", ms.Dialect.MYSQL),
            ("CREATE VIEW mv_order_ids AS SELECT id, tenant_id, MIN(region_id) OVER (PARTITION BY tenant_id) AS m "
             "FROM orders;", ms.Dialect.MYSQL),
            ("CREATE VIEW mv_order_ids AS SELECT id, tenant_id, region_id, "
             "COALESCE(MIN(id) OVER (PARTITION BY tenant_id, region_id), 0) AS m FROM orders;", ms.Dialect.MYSQL),
            (view_sql, ms.Dialect.SQLITE),
        ):
            with self.subTest(view=other_sql, dialect=dialect):
                plan = ms.generate_materialized_view(schema, other_sql, dialect=dialect, ignore_limitations=True)
                self.assertNotEqual(_primary_key_columns(plan.backing_table_ddl), ["tenant_id", "region_id"])

    def test_auto_indexes_on_distinct_aux_table_and_backing_tables(self) -> None:
        schema_sql = """
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY,
            tenant_id INTEGER NOT NULL,
            region TEXT NOT NULL,
            customer_id INTEGER NOT NULL,
            amount INTEGER NOT NULL
        );
        """
        view_distinct = """
        CREATE VIEW mv_dist_cust AS
        SELECT tenant_id, region, COUNT(DISTINCT customer_id) AS dist_custs
        FROM orders
        GROUP BY tenant_id, region;
        """
        plan = ms.generate_materialized_view(schema_sql, view_distinct, dialect=ms.Dialect.SQLITE)
        # Should automatically index trailing group col on __matview_dist_* and __val
        self.assertTrue(any("__matview_dist_" in ddl and "region" in ddl for ddl in plan.index_ddls))
        self.assertTrue(any("__matview_dist_" in ddl and "__val" in ddl for ddl in plan.index_ddls))

        def index_keys(ddls: list[str], read: str) -> list[tuple[str, tuple[str, ...]]]:
            """(table, key columns) of every CREATE INDEX statement, read from the sqlglot AST."""
            keys: list[tuple[str, tuple[str, ...]]] = []
            for ddl in ddls:
                node = sqlglot.parse_one(ddl, read=read)
                if not (isinstance(node, exp.Create) and isinstance(node.this, exp.Index)):
                    continue
                params = node.this.args["params"]
                columns = tuple(ordered.this.name.lower() for ordered in params.args["columns"])
                keys.append((node.this.args["table"].name.lower(), columns))
            return keys

        def aux_primary_key(ddls: list[str], read: str) -> tuple[str, tuple[str, ...]]:
            """(table, PRIMARY KEY columns) of the DISTINCT auxiliary table, from the sqlglot AST."""
            for ddl in ddls:
                node = sqlglot.parse_one(ddl, read=read)
                table = node.find(exp.Table)
                pk = node.find(exp.PrimaryKey)
                if table is not None and table.name.startswith("__matview_dist_") and pk is not None:
                    return table.name.lower(), tuple(col.name.lower() for col in pk.expressions)
            raise AssertionError(f"no DISTINCT auxiliary primary key in {ddls}")

        # PostgreSQL maintenance probes by (group key, __val), already the
        # auxiliary composite-PK prefix; the standalone value index is redundant.
        plan_pg = ms.generate_materialized_view(schema_sql, view_distinct, dialect=ms.Dialect.POSTGRES)
        aux_table, pk_columns = aux_primary_key(plan_pg.auxiliary_table_ddls, "postgres")
        self.assertEqual(pk_columns, ("tenant_id", "region", "__val"))
        pg_indexes = index_keys(plan_pg.index_ddls, "postgres")
        self.assertIn((aux_table, ("region",)), pg_indexes, "the trailing group-column index must remain")
        self.assertNotIn(
            (aux_table, ("__val",)), pg_indexes,
            f"PostgreSQL must not create a redundant __val-only index: {plan_pg.index_ddls}",
        )

        # MySQL (and SQLite, asserted above) retain the global-value index behavior.
        plan_mysql = ms.generate_materialized_view(
            schema_sql, view_distinct, dialect=ms.Dialect.MYSQL, ignore_limitations=True
        )
        my_aux_table, _ = aux_primary_key(plan_mysql.auxiliary_table_ddls, "mysql")
        self.assertIn((my_aux_table, ("__val",)), index_keys(plan_mysql.index_ddls, "mysql"))

        # Execute end-to-end with MaterializedViewManager, bulk_changes shadow swap, drift, and repair
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(schema_sql)
            conn.execute("INSERT INTO orders VALUES (1, 10, 'us', 100, 50), (2, 10, 'us', 101, 25);")
            conn.commit()
            mgr = ms.MaterializedViewManager(conn, dialect=ms.Dialect.SQLITE)
            mgr.register_view(view_distinct)
            live_idxs = mgr._get_live_index_names()
            self.assertIsNotNone(live_idxs)
            for idx_name in plan.index_names:
                self.assertIn(idx_name.lower(), live_idxs)

            # Shadow-swap rebuild should recreate both backing and aux indexes
            with mgr.bulk_changes(["mv_dist_cust"], use_shadow_swap=True):
                conn.execute("INSERT INTO orders VALUES (3, 10, 'eu', 100, 75);")
            live_idxs_after = mgr._get_live_index_names()
            for idx_name in plan.index_names:
                self.assertIn(idx_name.lower(), live_idxs_after)

            # Tier 3 window view auto-indexes PARTITION BY projected column
            win_view = """
            CREATE VIEW mv_ranked AS
            SELECT id, region, ROW_NUMBER() OVER (PARTITION BY region ORDER BY id) AS rn
            FROM orders;
            """
            win_plan = ms.generate_materialized_view(schema_sql, win_view, dialect=ms.Dialect.SQLITE)
            self.assertTrue(
                any("__matview_store_mv_ranked" in ddl and "region" in ddl for ddl in win_plan.index_ddls),
                f"Expected backing auto-index on region, got {win_plan.index_ddls}",
            )
            self.assertTrue(
                any("orders" in ddl and "region" in ddl for ddl in win_plan.recommended_base_indexes),
            )
        finally:
            conn.close()

    def _run_live_engine_index_roundtrip(self, dsn: str, dialect: ms.Dialect) -> None:
        # Use the project's DSN normalization so the declared drivers
        # (psycopg2 / PyMySQL) are selected; a bare postgresql:// or mysql://
        # URL would make SQLAlchemy import undeclared drivers (psycopg, MySQLdb).
        sa_url, _, connect_args = ms.normalize_sqlalchemy_url(dsn)
        eng = sa.create_engine(sa_url, **connect_args)
        title_index = "CREATE INDEX __matview_base_idx_p2_idx_depts__title ON p2_idx_depts (title);"
        # (title column collation, grouped join view?, strategy, expected
        # recommendations). The join key is indexed (idx_p2_emps_dept), so only the
        # displayed-spelling refresh of a group key can ask for an index: it reads the
        # group's rows by key value, which is needed exactly when equal keys can be
        # spelled differently ('Eng'/'eng'/'Eng '). A join grouped by such a key takes
        # the full refresh, which asks for none.
        alg, full = ms.MaintenanceStrategy.ALGEBRAIC_DELTA, ms.MaintenanceStrategy.ATOMIC_QUERY_SYNC
        cases = [("", True, alg, [])]
        if dialect == ms.Dialect.MYSQL:
            with eng.begin() as conn:
                is_mariadb = "mariadb" in str(conn.exec_driver_sql("SELECT VERSION()").scalar()).lower()
            byte_exact = "utf8mb4_nopad_bin" if is_mariadb else "utf8mb4_0900_bin"
            cases = [
                (f" COLLATE {byte_exact}", True, alg, []),
                (" COLLATE utf8mb4_general_ci", True, full, []),
                (" COLLATE utf8mb4_general_ci", False, alg, [title_index]),
            ]
        try:
            for title_collation, joined, strategy, expected in cases:
                with self.subTest(collation=title_collation.strip() or "default", joined=joined):
                    with eng.begin() as conn:
                        conn.exec_driver_sql("DROP VIEW IF EXISTS mv_p2_idx_test")
                        conn.exec_driver_sql("DROP TABLE IF EXISTS __matview_store_mv_p2_idx_test")
                        conn.exec_driver_sql("DROP TABLE IF EXISTS p2_idx_emps")
                        conn.exec_driver_sql("DROP TABLE IF EXISTS p2_idx_depts")
                        conn.exec_driver_sql(
                            f"CREATE TABLE p2_idx_depts (id INTEGER PRIMARY KEY, title VARCHAR(64){title_collation} NOT NULL)"
                        )
                        conn.exec_driver_sql(
                            "CREATE TABLE p2_idx_emps (id INTEGER PRIMARY KEY, dept_id INTEGER NOT NULL, salary INTEGER NOT NULL)"
                        )
                        conn.exec_driver_sql("CREATE INDEX idx_p2_emps_dept ON p2_idx_emps (dept_id)")
                    schemas = ms.introspect_database_schemas(eng, dialect=dialect)
                    self.assertTrue(schemas["p2_idx_emps"].has_index_covering(["dept_id"]))
                    view_sql = """
                    CREATE VIEW mv_p2_idx_test AS
                    SELECT d.title AS dept_title, COUNT(*) AS cnt, SUM(e.salary) AS total_sal
                    FROM p2_idx_emps e
                    INNER JOIN p2_idx_depts d ON e.dept_id = d.id
                    GROUP BY d.title;
                    """
                    if not joined:
                        view_sql = (
                            "CREATE VIEW mv_p2_idx_test AS SELECT title, COUNT(*) AS cnt "
                            "FROM p2_idx_depts GROUP BY title;"
                        )
                    plan = ms.generate_materialized_view(
                        schemas, view_sql, dialect=dialect, ignore_limitations=(dialect == ms.Dialect.MYSQL)
                    )
                    self.assertEqual(plan.strategy, strategy)
                    self.assertEqual(tuple(plan.recommended_base_indexes), tuple(expected))
        finally:
            with eng.begin() as conn:
                conn.exec_driver_sql("DROP TABLE IF EXISTS p2_idx_emps")
                conn.exec_driver_sql("DROP TABLE IF EXISTS p2_idx_depts")
            eng.dispose()

    def test_native_mysql_tier2_group_store_primary_key(self) -> None:
        """The natural group primary key on a native MySQL/MariaDB store: the
        physical key, and MV == live view after inserts into new and existing
        groups, key-moving and multi-row key-swapping updates, deletes emptying a
        group, a bulk INSERT ... SELECT, a rollback and two sessions creating the
        same group concurrently."""
        dsn = os.environ.get("MYSQL_DSN")
        if not dsn:
            self.skipTest("MYSQL_DSN is not set; native MySQL/MariaDB test only")
        import threading
        import warnings

        import pymysql

        u = sa.engine.make_url(dsn)
        params = dict(host=u.host or "127.0.0.1", port=u.port or 3306, user=u.username, password=u.password or "",
                      database=u.database, autocommit=False)
        base, view = "p2_t2_pk_orders", "mv_p2_t2_pk"
        select = (
            f"SELECT tenant_id, day, GROUP_CONCAT(id ORDER BY id) AS order_ids, SUM(amt) AS total "
            f"FROM {base} GROUP BY tenant_id, day"
        )
        conn = pymysql.connect(**params)
        cur = conn.cursor()
        mgr = ms.MaterializedViewManager(conn, dialect=ms.Dialect.MYSQL)

        def same_as_live(step: str) -> None:
            conn.commit()
            cur.execute(f"SELECT * FROM {view}")
            mv_rows = sorted(map(repr, cur.fetchall()))
            cur.execute(select)
            self.assertEqual(mv_rows, sorted(map(repr, cur.fetchall())), step)

        try:
            cur.execute(f"DROP TABLE IF EXISTS {base}")
            cur.execute(
                f"CREATE TABLE {base} (id BIGINT PRIMARY KEY, tenant_id BIGINT NOT NULL, "
                "day DATE NOT NULL, amt DECIMAL(10,2))"
            )
            cur.execute(f"INSERT INTO {base} VALUES (1, 7, '2024-01-01', 1.50), (2, 7, '2024-01-01', NULL), "
                        "(3, 7, '2024-01-02', 2.25)")
            conn.commit()
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                plan = mgr.register_view(f"CREATE VIEW {view} AS {select};", ignore_limitations=True)
            self.assertEqual(plan.strategy, ms.MaintenanceStrategy.GROUP_SCOPED_DELTA)
            cur.execute(
                "SELECT COLUMN_NAME FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = %s AND INDEX_NAME = 'PRIMARY' ORDER BY SEQ_IN_INDEX",
                (plan.backing_table_name,),
            )
            self.assertEqual([r[0] for r in cur.fetchall()], ["tenant_id", "day"])
            same_as_live("initial population")
            cur.execute(f"INSERT INTO {base} VALUES (4, 8, '2024-01-01', 3.00), (5, 7, '2024-01-01', 0.25)")
            same_as_live("insert new and existing groups")
            cur.execute(f"UPDATE {base} SET tenant_id = 9 WHERE id = 3")
            same_as_live("move a row into a new group, emptying its old group")
            cur.execute(f"UPDATE {base} SET day = IF(id = 1, '2024-01-03', '2024-01-01') WHERE id IN (1, 4)")
            same_as_live("multi-row key update")
            cur.execute(f"INSERT INTO {base} SELECT id + 100, tenant_id, day, amt FROM {base}")
            same_as_live("bulk insert ... select")
            cur.execute(f"DELETE FROM {base} WHERE tenant_id = 8")
            same_as_live("delete a whole group")
            cur.execute(f"INSERT INTO {base} VALUES (50, 10, '2024-02-01', 1)")
            cur.execute(f"UPDATE {base} SET tenant_id = 10 WHERE id = 1")
            conn.rollback()
            same_as_live("rollback")

            # Two sessions add rows to one new group: the second writer's
            # recompute must include the first writer's row once it commits.
            w1, w2 = pymysql.connect(**params), pymysql.connect(**params)
            try:
                w1.cursor().execute(f"INSERT INTO {base} VALUES (60, 11, '2024-03-01', 1)")
                errors: list = []

                def writer2() -> None:
                    for _ in range(20):
                        try:
                            w2.cursor().execute(f"INSERT INTO {base} VALUES (61, 11, '2024-03-01', 2)")
                            w2.commit()
                            return
                        except pymysql.MySQLError as exc:
                            w2.rollback()
                            if exc.args[0] not in (1205, 1213):  # lock wait / deadlock: retryable
                                errors.append(exc)
                                return

                th = threading.Thread(target=writer2)
                th.start()
                th.join(0.3)
                w1.commit()
                th.join(30)
                self.assertFalse(th.is_alive())
                self.assertEqual(errors, [])
            finally:
                w1.close()
                w2.close()
            same_as_live("concurrent writers of one new group")
        finally:
            conn.rollback()
            try:
                mgr.drop_view(view)
            except Exception:
                conn.rollback()
            cur.execute(f"DROP TABLE IF EXISTS {base}")
            conn.commit()
            conn.close()

    def test_native_postgres_index_introspection(self) -> None:
        dsn = os.environ.get("POSTGRES_DSN")
        if not dsn:
            self.skipTest("POSTGRES_DSN is not set; native PostgreSQL test only")
        self._run_live_engine_index_roundtrip(dsn, ms.Dialect.POSTGRES)

    def test_native_mysql_index_introspection(self) -> None:
        dsn = os.environ.get("MYSQL_DSN")
        if not dsn:
            self.skipTest("MYSQL_DSN is not set; native MySQL/MariaDB test only")
        self._run_live_engine_index_roundtrip(dsn, ms.Dialect.MYSQL)


if __name__ == "__main__":
    unittest.main(verbosity=2)

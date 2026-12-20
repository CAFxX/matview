"""Native SQL capture and exact-oracle audit for representative corpus workloads.

Run in every native engine job. Captures the compiler's real plan SQL and
engine EXPLAIN output, then compares the materialized reader with a separate
live view after each committed mutation. No production code is changed.
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import exp
import matview_sync as mv
from test_engine_dependencies import ENGINES, _rows, _run

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = (ROOT / "audit" / "corpus" / "marketplace.sql").read_text(encoding="utf-8")

WORKLOADS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "projection_filter",
        "SELECT o.order_id,o.customer_id,o.ordered_day FROM orders o WHERE o.status='paid'",
        (
            "INSERT INTO orders VALUES (9001,1,'paid',20,NULL)",
            "UPDATE orders SET status='open' WHERE order_id=9001",
            "DELETE FROM orders WHERE order_id=9001",
        ),
    ),
    (
        "distinct_projection",
        "SELECT DISTINCT oi.product_id,oi.unit_price FROM order_items oi",
        (
            "INSERT INTO order_items VALUES (100,99,10,1,10.00,NULL,NULL)",
            "UPDATE order_items SET product_id=12 WHERE order_id=100 AND line_no=99",
            "DELETE FROM order_items WHERE order_id=100 AND line_no=99",
        ),
    ),
    (
        "inner_join_projection",
        "SELECT o.order_id,c.region,o.status FROM orders o JOIN customers c ON c.customer_id=o.customer_id",
        (
            "UPDATE customers SET region='audit' WHERE customer_id=1",
            "UPDATE customers SET region='north' WHERE customer_id=1",
        ),
    ),
    (
        "left_join_projection",
        "SELECT c.customer_id,o.order_id,o.status FROM customers c LEFT JOIN orders o ON o.customer_id=c.customer_id",
        (
            "INSERT INTO orders VALUES (9002,6,'paid',20,NULL)",
            "DELETE FROM orders WHERE order_id=9002",
        ),
    ),
    (
        "multiway_join_aggregate",
        "SELECT c.region,p.category,SUM(oi.quantity*p.product_id) AS weighted_units FROM customers c JOIN orders o ON o.customer_id=c.customer_id JOIN order_items oi ON oi.order_id=o.order_id JOIN products p ON p.product_id=oi.product_id WHERE o.status='paid' GROUP BY c.region,p.category",
        (
            "INSERT INTO order_items VALUES (100,99,12,2,20.00,NULL,'audit')",
            "UPDATE orders SET status='open' WHERE order_id=100",
            "UPDATE customers SET region='audit' WHERE customer_id=1",
            "DELETE FROM order_items WHERE order_id=100 AND line_no=99",
            "UPDATE orders SET status='paid' WHERE order_id=100",
        ),
    ),
    (
        "grouped_count_sum_extrema",
        "SELECT o.customer_id,COUNT(*) AS n,SUM(oi.quantity) AS units,MIN(oi.quantity) AS min_units,MAX(oi.quantity) AS max_units FROM orders o JOIN order_items oi ON oi.order_id=o.order_id GROUP BY o.customer_id",
        (
            "UPDATE orders SET customer_id=2 WHERE order_id=100",
            "UPDATE order_items SET quantity=7 WHERE order_id=100 AND line_no=1",
            "DELETE FROM order_items WHERE order_id=101 AND line_no=1",
            "UPDATE orders SET customer_id=1 WHERE order_id=100",
        ),
    ),
    (
        "self_join",
        "SELECT e.region,COUNT(*) AS reports FROM employees e JOIN employees m ON m.employee_id=e.manager_id GROUP BY e.region",
        (
            "UPDATE employees SET region='east' WHERE employee_id=5",
            "UPDATE employees SET region='west' WHERE employee_id=5",
        ),
    ),
)


def _dialect(engine: str) -> str:
    return {"postgres": "postgres", "mysql": "mysql", "mariadb": "mysql", "sqlite": "sqlite"}[engine]


def _rename_tables(sql: str, dialect: str, replacements: dict[str, str]) -> str:
    statements = sqlglot.parse(sql, read=dialect)
    for statement in statements:
        if statement is None:
            continue
        for table in statement.find_all(exp.Table):
            original = table.name.lower()
            if original in replacements:
                table.set("this", exp.to_identifier(replacements[original]))
    return ";\n".join(
        statement.sql(dialect=dialect)
        for statement in statements
        if statement is not None
    )


def _load_fixture(connection: Any, dialect: str, suffix: str) -> dict[str, str]:
    names = ("customers", "products", "orders", "order_items", "payments", "refunds", "employees", "product_tags")
    replacements = {name: f"{name}_{suffix}" for name in names}
    for statement in sqlglot.parse(SCHEMA, read=dialect):
        if statement is not None:
            _run(
                connection,
                _rename_tables(statement.sql(dialect=dialect), dialect, replacements),
            )
    connection.commit()
    return replacements


def _engine_version(connection: Any, engine: str) -> str:
    query = "SELECT sqlite_version()" if engine == "sqlite" else "SELECT VERSION()"
    cursor = connection.cursor()
    try:
        cursor.execute(query)
        row = cursor.fetchone()
        assert row is not None
        return str(row[0])
    finally:
        cursor.close()


def _explain_sql(engine: str, query: str) -> str:
    if engine == "sqlite":
        return "EXPLAIN QUERY PLAN " + query
    if engine == "postgres":
        return "EXPLAIN (FORMAT JSON) " + query
    return "EXPLAIN FORMAT=JSON " + query


def _result(connection: Any, query: str) -> tuple[list[str], tuple[tuple[str, str], ...]]:
    cursor = connection.cursor()
    try:
        cursor.execute(query)
        rows = sorted(repr(tuple(row)) for row in cursor.fetchall())
        description = tuple(
            (str(column[0]), repr(column[1]))
            for column in (cursor.description or ())
        )
        return rows, description
    finally:
        cursor.close()


def test_native_plan_capture_and_exact_mutation_oracle() -> None:
    assert ENGINES, "at least SQLite must be available"
    evidence: list[dict[str, Any]] = []
    for engine in ENGINES:
        dialect = _dialect(engine.engine)
        for case_id, select_template, mutation_templates in WORKLOADS:
            connection = engine.connect()
            try:
                suffix = uuid.uuid4().hex[:10]
                replacements = _load_fixture(connection, dialect, suffix)
                select_sql = _rename_tables(select_template, dialect, replacements)
                mutations = tuple(
                    _rename_tables(statement, dialect, replacements)
                    for statement in mutation_templates
                )
                mv_name = f"audit_mv_{suffix}"
                live_name = f"audit_live_{suffix}"
                manager = mv.MaterializedViewManager(connection)
                plan = manager.register_view(
                    f"CREATE VIEW {mv_name} AS {select_sql}",
                    accept_limitations=engine.accept,
                )
                _run(connection, f"CREATE VIEW {live_name} AS {select_sql}")
                connection.commit()

                def assert_exact(transition: str) -> None:
                    maintained, maintained_types = _result(
                        connection, f"SELECT * FROM {mv_name}"
                    )
                    live, live_types = _result(connection, f"SELECT * FROM {live_name}")
                    assert (maintained, maintained_types) == (live, live_types), (
                        engine.label,
                        case_id,
                        transition,
                        maintained,
                        live,
                        maintained_types,
                        live_types,
                    )

                assert_exact("initial_population")
                transitions = ["initial_population"]
                for index, statement in enumerate(mutations, start=1):
                    _run(connection, statement)
                    connection.commit()
                    assert_exact(f"mutation_{index}")
                    transitions.append(f"mutation_{index}")

                generated = {
                    "strategy": str(plan.strategy),
                    "dialect": str(plan.dialect),
                    "trigger_sources": list(plan.trigger_sources),
                    "backing_table_ddl": plan.backing_table_ddl,
                    "auxiliary_table_ddls": list(plan.auxiliary_table_ddls),
                    "index_ddls": list(plan.index_ddls),
                    "reader_view_ddl": plan.reader_view_ddl,
                    "initial_populate_sqls": list(plan.initial_populate_sqls),
                    "full_populate_sqls": list(plan.full_populate_sqls),
                    "incremental_populate_sqls": list(plan.incremental_populate_sqls),
                    "trigger_ddls": list(plan.trigger_ddls),
                    "readonly_trigger_ddls": list(plan.readonly_trigger_ddls),
                    "populate_statements": plan.get_populate_statements(),
                }
                live_explain = _rows(connection, _explain_sql(engine.engine, select_sql))
                reader_explain = _rows(
                    connection,
                    _explain_sql(engine.engine, f"SELECT * FROM {mv_name}"),
                )
                evidence.append(
                    {
                        "engine": engine.label,
                        "engine_version": _engine_version(connection, engine.engine),
                        "case": case_id,
                        "transitions_exactly_verified": transitions,
                        "generated_plan": generated,
                        "live_select_explain": live_explain,
                        "reader_view_explain": reader_explain,
                    }
                )
            finally:
                if engine.server:
                    connection.rollback()
                connection.close()

    print("MATVIEW_SQL_AUDIT_CAPTURE_BEGIN")
    print(json.dumps(evidence, indent=2, default=str, sort_keys=True))
    print("MATVIEW_SQL_AUDIT_CAPTURE_END")

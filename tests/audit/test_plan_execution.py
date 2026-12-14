"""Execute representative audit-corpus workloads through the real SQLite manager.

This is an audit-only harness: it records the actual compiler plan/SQL, asks
SQLite for plans of both the live SELECT and reader view, and compares exact
typed row multisets after every committed mutation. It does not modify the
production generator.
"""
from __future__ import annotations

from collections import Counter
import json
import sqlite3
from pathlib import Path
from typing import Any

import matview_sync as mv

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = (ROOT / "audit" / "corpus" / "marketplace.sql").read_text(encoding="utf-8")

WORKLOADS: tuple[tuple[str, str, tuple[tuple[str, tuple[Any, ...]], ...]], ...] = (
    (
        "projection_filter",
        "SELECT o.order_id,o.customer_id,o.ordered_day FROM orders o WHERE o.status='paid'",
        (
            ("INSERT INTO orders VALUES (9001,1,'paid',20,NULL)", ()),
            ("UPDATE orders SET status='open' WHERE order_id=9001", ()),
            ("DELETE FROM orders WHERE order_id=9001", ()),
        ),
    ),
    (
        "distinct_projection",
        "SELECT DISTINCT oi.product_id,oi.unit_price FROM order_items oi",
        (
            ("INSERT INTO order_items VALUES (100,99,10,1,10.00,NULL,NULL)", ()),
            ("UPDATE order_items SET product_id=12 WHERE order_id=100 AND line_no=99", ()),
            ("DELETE FROM order_items WHERE order_id=100 AND line_no=99", ()),
        ),
    ),
    (
        "inner_join_projection",
        "SELECT o.order_id,c.region,o.status FROM orders o JOIN customers c ON c.customer_id=o.customer_id",
        (
            ("UPDATE customers SET region='audit' WHERE customer_id=1", ()),
            ("UPDATE customers SET region='north' WHERE customer_id=1", ()),
        ),
    ),
    (
        "left_join_projection",
        "SELECT c.customer_id,o.order_id,o.status FROM customers c LEFT JOIN orders o ON o.customer_id=c.customer_id",
        (
            ("INSERT INTO orders VALUES (9002,6,'paid',20,NULL)", ()),
            ("DELETE FROM orders WHERE order_id=9002", ()),
        ),
    ),
    (
        "self_join",
        "SELECT e.region,COUNT(*) AS reports FROM employees e JOIN employees m ON m.employee_id=e.manager_id GROUP BY e.region",
        (
            ("UPDATE employees SET region='east' WHERE employee_id=5", ()),
            ("UPDATE employees SET region='west' WHERE employee_id=5", ()),
        ),
    ),
)


def _typed_multiset(rows: list[tuple[Any, ...]]) -> Counter[tuple[Any, ...]]:
    # Include runtime types so Python's int==float equivalence cannot hide a
    # native result-representation change. Counter preserves duplicate rows.
    return Counter(tuple((type(value).__qualname__, value) for value in row) for row in rows)


def _fetch(connection: sqlite3.Connection, sql: str) -> list[tuple[Any, ...]]:
    return connection.execute(sql).fetchall()


def test_native_sqlite_plan_capture_and_exact_mutation_oracle(capsys: Any) -> None:
    evidence: list[dict[str, Any]] = []
    for case_id, select_sql, mutations in WORKLOADS:
        connection = sqlite3.connect(":memory:")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.executescript(SCHEMA)
        manager = mv.MaterializedViewManager(connection)
        plan = manager.register_view(f"CREATE VIEW audit_mv AS {select_sql}")
        assert plan.view_name == "audit_mv"

        def assert_equal(transition: str) -> None:
            live = _fetch(connection, select_sql)
            maintained = _fetch(connection, "SELECT * FROM audit_mv")
            assert _typed_multiset(maintained) == _typed_multiset(live), (
                case_id,
                transition,
                live,
                maintained,
            )

        assert_equal("initial_population")
        transitions: list[str] = ["initial_population"]
        for index, (statement, parameters) in enumerate(mutations, start=1):
            connection.execute(statement, parameters)
            connection.commit()
            assert_equal(f"mutation_{index}")
            transitions.append(f"mutation_{index}")

        plan_sql = {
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
        live_plan = _fetch(
            connection,
            "EXPLAIN QUERY PLAN " + select_sql,
        )
        reader_plan = _fetch(
            connection,
            "EXPLAIN QUERY PLAN SELECT * FROM audit_mv",
        )
        evidence.append(
            {
                "case": case_id,
                "transitions_exactly_verified": transitions,
                "generated_plan": plan_sql,
                "live_select_explain_query_plan": live_plan,
                "reader_view_explain_query_plan": reader_plan,
            }
        )
        connection.close()

    # CI runs this test with pytest -s; this is the captured, verbatim plan
    # artifact in the job log, not a hand-written SQL approximation.
    print("MATVIEW_SQL_AUDIT_CAPTURE_BEGIN")
    print(json.dumps(evidence, indent=2, default=str, sort_keys=True))
    print("MATVIEW_SQL_AUDIT_CAPTURE_END")

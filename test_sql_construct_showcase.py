#!/usr/bin/env python3
"""docs/sql-construct-showcase.md is real, current generator output, and every
showcased view is exact on a live SQLite database.

1. The page must be byte-identical to ``scripts/sql_showcase.py``'s rendering,
   which copies ``generate_materialized_view`` output verbatim.  A generator
   change that alters a showcased trigger fails here until the page is
   regenerated (``python3 scripts/sql_showcase.py --write``).
2. Each example is installed on an in-memory SQLite database (seeded first, so
   the initial population is checked too) and, after every INSERT, UPDATE and
   DELETE of a sequence covering NULLs, group/partition moves, emptied groups
   and a rolled-back transaction, the materialized view must return exactly
   the rows of the original query run on the same database: same multiset,
   same Python types, bit-identical floats.
3. The installed triggers in ``sqlite_master`` must be exactly the plan's
   ``trigger_names`` and DDL, which checks the name/DDL pairing the renderer
   relies on, and the strategy on this SQLite build must be the one the page
   shows.
"""

from __future__ import annotations

import math
import sqlite3
import sys
import unittest
import warnings
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))

import sql_showcase  # noqa: E402
from matview import install_materialized_view_sqlite  # noqa: E402

# Per example: rows present before installation, then the statements applied
# one at a time (each committed) after installation.
WORKLOADS: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = {
    "active_customer_labels": (
        (
            "INSERT INTO customers VALUES (1, 'ann', 'eu', 1, NULL), (2, 'bob', NULL, 1, NULL),"
            " (3, 'cy', 'us', 0, NULL), (4, 'di', 'us', 1, '2026-01-01')",
        ),
        (
            "INSERT INTO customers VALUES (5, 'eve', NULL, 1, NULL)",
            "UPDATE customers SET active = 1 WHERE id = 3",
            "UPDATE customers SET deleted_at = '2026-02-02' WHERE id = 1",
            "UPDATE customers SET region = 'apac', name = 'Bob' WHERE id = 2",
            "UPDATE customers SET id = 10 WHERE id = 5",
            "DELETE FROM customers WHERE id IN (2, 4)",
        ),
    ),
    "sensor_range": (
        ("INSERT INTO readings VALUES (1, 'a', 5), (2, 'a', NULL), (3, 'b', -3)",),
        (
            "INSERT INTO readings VALUES (4, 'a', 9), (5, 'c', NULL)",
            "DELETE FROM readings WHERE id = 4",
            "UPDATE readings SET value = 1 WHERE id = 1",
            "UPDATE readings SET sensor = 'b' WHERE id = 1",
            "UPDATE readings SET value = 7 WHERE id = 5",
            "DELETE FROM readings WHERE sensor = 'b'",
        ),
    ),
    "customer_order_stats": (
        (
            "INSERT INTO orders VALUES (1, 10, 'paid', 'EUR', NULL), (2, 10, 'open', 'EUR', NULL),"
            " (3, 20, 'paid', 'USD', NULL)",
        ),
        (
            "INSERT INTO orders VALUES (4, 20, 'paid', 'EUR', NULL)",
            "INSERT INTO orders VALUES (5, 10, 'paid', 'USD', '2026-01-01')",
            "UPDATE orders SET cancelled_at = NULL WHERE id = 5",
            "UPDATE orders SET status = 'paid' WHERE id = 2",
            "UPDATE orders SET currency = 'USD' WHERE id = 1",
            "UPDATE orders SET customer_id = 20 WHERE id = 2",
            "DELETE FROM orders WHERE id IN (1, 5)",
        ),
    ),
    "account_totals": (
        ("INSERT INTO payments VALUES (1, 'x', 10), (2, 'x', NULL), (3, 'y', -4)",),
        (
            "INSERT INTO payments VALUES (4, 'x', 9223372036854775000)",
            "INSERT INTO payments VALUES (5, 'y', NULL)",
            "DELETE FROM payments WHERE id = 4",
            "UPDATE payments SET amount = 3 WHERE id = 2",
            "UPDATE payments SET account = 'y' WHERE id = 1",
            "DELETE FROM payments WHERE id = 3",
            "UPDATE payments SET amount = NULL WHERE account = 'y'",
        ),
    ),
    "category_sales": (
        (
            "INSERT INTO products VALUES (1, 'books'), (2, 'games'), (3, 'books')",
            "INSERT INTO sales VALUES (1, 1, 2), (2, 2, 5), (3, 3, 1)",
        ),
        (
            "INSERT INTO sales VALUES (4, 2, 7)",
            "UPDATE sales SET quantity = 4 WHERE id = 1",
            "UPDATE sales SET product_id = 2 WHERE id = 3",
            "UPDATE products SET category = 'toys' WHERE id = 2",
            "DELETE FROM sales WHERE id = 1",
            "DELETE FROM products WHERE id = 2",
            "INSERT INTO products VALUES (2, 'books')",
        ),
    ),
    "customer_totals": (
        (
            "INSERT INTO customers VALUES (1, 'ann'), (2, 'bob'), (3, 'cy')",
            "INSERT INTO orders VALUES (1, 1, 10), (2, 1, NULL), (3, 2, 5), (4, NULL, 1)",
        ),
        (
            "INSERT INTO orders VALUES (5, 3, 8)",
            "DELETE FROM orders WHERE id = 3",
            "UPDATE orders SET customer_id = 2 WHERE id = 1",
            "UPDATE orders SET customer_id = 4 WHERE id = 4",
            "INSERT INTO customers VALUES (4, 'di')",
            "DELETE FROM customers WHERE id = 1",
        ),
    ),
    "all_customer_emails": (
        (
            "INSERT INTO current_customers VALUES (1, 'a@x'), (2, NULL), (3, 'b@x')",
            "INSERT INTO archived_customers VALUES (1, 'a@x'), (2, 'c@x'), (3, NULL)",
        ),
        (
            "INSERT INTO current_customers VALUES (4, 'a@x')",
            "DELETE FROM current_customers WHERE id IN (1, 4)",
            "DELETE FROM archived_customers WHERE id = 1",
            "UPDATE current_customers SET email = 'c@x' WHERE id = 3",
            "DELETE FROM current_customers WHERE id = 2",
            "UPDATE archived_customers SET email = 'd@x' WHERE id = 3",
        ),
    ),
    "daily_event_counts": (
        (
            "INSERT INTO web_events VALUES (1, '2026-01-01'), (2, '2026-01-01')",
            "INSERT INTO mobile_events VALUES (1, '2026-01-01'), (2, '2026-01-02')",
        ),
        (
            "INSERT INTO web_events VALUES (3, '2026-01-02')",
            "DELETE FROM mobile_events WHERE id = 2",
            "UPDATE web_events SET event_day = '2026-01-03' WHERE id = 1",
            "DELETE FROM web_events WHERE id = 3",
            "UPDATE mobile_events SET event_day = '2026-01-03' WHERE id = 1",
        ),
    ),
    "department_headcount": (
        ("INSERT INTO employees VALUES (1, 1, 100, 1), (2, 1, NULL, 1), (3, 2, 50, 0), (4, 2, 0, 1)",),
        (
            "INSERT INTO employees VALUES (5, 1, 300, 1)",
            "UPDATE employees SET active = 1 WHERE id = 3",
            "UPDATE employees SET salary = 10 WHERE id = 4",
            "UPDATE employees SET department_id = 2 WHERE id = 5",
            "DELETE FROM employees WHERE id = 5",
            "UPDATE employees SET salary = -1 WHERE department_id = 2",
        ),
    ),
    "department_names": (
        (
            "INSERT INTO employees VALUES (1, 1, 'ann', '2020-01-01'), (2, 1, 'bob', '2019-05-01'),"
            " (3, 2, 'cy', '2021-01-01')",
        ),
        (
            "INSERT INTO employees VALUES (4, 1, 'di', '2019-05-01')",
            "UPDATE employees SET hire_date = '2018-01-01' WHERE id = 1",
            "UPDATE employees SET department_id = 2 WHERE id = 2",
            "DELETE FROM employees WHERE id = 3",
            "DELETE FROM employees WHERE department_id = 2",
        ),
    ),
    "team_scores": (
        ("INSERT INTO scores VALUES (1, 'red', 10), (2, 'red', 30), (3, 'blue', 20)",),
        (
            "INSERT INTO scores VALUES (4, 'red', 20)",
            "UPDATE scores SET score = 40 WHERE id = 1",
            "UPDATE scores SET team = 'blue' WHERE id = 2",
            "DELETE FROM scores WHERE id = 4",
            "INSERT INTO scores VALUES (5, 'green', 1)",
        ),
    ),
    "event_sequence": (
        ("INSERT INTO events VALUES (1, '2026-01-02'), (2, '2026-01-01')",),
        (
            "INSERT INTO events VALUES (3, '2026-01-01')",
            "UPDATE events SET happened_at = '2025-12-31' WHERE id = 1",
            "DELETE FROM events WHERE id = 2",
        ),
    ),
    "customer_order_rows": (
        (
            "INSERT INTO customers VALUES (1, 'ann'), (2, 'bob')",
            "INSERT INTO orders VALUES (1, 1, 10), (2, 1, NULL), (3, NULL, 5)",
        ),
        (
            "INSERT INTO orders VALUES (4, 2, 7)",
            "DELETE FROM orders WHERE id = 4",
            "UPDATE orders SET customer_id = 2 WHERE id = 1",
            "DELETE FROM customers WHERE id = 1",
        ),
    ),
}


def _same_value(a: Any, b: Any) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, float):
        if math.isnan(a) or math.isnan(b):
            return math.isnan(a) and math.isnan(b)
        return a == b and math.copysign(1.0, a) == math.copysign(1.0, b)
    return a == b


def _key(row: Sequence[Any]) -> Tuple[Any, ...]:
    return tuple((type(v).__name__, repr(v)) for v in row)


def _same_rows(mv: List[Tuple[Any, ...]], live: List[Tuple[Any, ...]]) -> bool:
    if len(mv) != len(live):
        return False
    return all(
        len(a) == len(b) and all(_same_value(x, y) for x, y in zip(a, b))
        for a, b in zip(sorted(mv, key=_key), sorted(live, key=_key))
    )


def _source_tables(schema_sql: str) -> List[str]:
    scratch = sqlite3.connect(":memory:")
    try:
        scratch.executescript(schema_sql)
        return [r[0] for r in scratch.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    finally:
        scratch.close()


class ShowcaseIsGenerated(unittest.TestCase):
    def test_page_is_current_generator_output(self) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            rendered = sql_showcase.render()
        current = sql_showcase.DOC_PATH.read_text(encoding="utf-8")
        self.assertTrue(
            current == rendered,
            "docs/sql-construct-showcase.md differs from current generator output; "
            "regenerate it with: python3 scripts/sql_showcase.py --write",
        )

    def test_every_example_has_a_workload(self) -> None:
        names = [e.name for e in sql_showcase.EXAMPLES]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(set(names), set(WORKLOADS))


class ShowcaseExamplesAreExact(unittest.TestCase):
    def _assert_exact(self, conn: sqlite3.Connection, name: str, select_sql: str, step: str) -> None:
        mv = conn.execute(f"SELECT * FROM {name}").fetchall()
        live = conn.execute(select_sql).fetchall()
        self.assertTrue(
            _same_rows(mv, live),
            f"{name} after {step}\n  MV   {sorted(mv, key=_key)}\n  LIVE {sorted(live, key=_key)}",
        )

    def test_examples_match_the_original_view(self) -> None:
        for example in sql_showcase.EXAMPLES:
            with self.subTest(view=example.name):
                seed, changes = WORKLOADS[example.name]
                conn = sqlite3.connect(":memory:")
                try:
                    conn.executescript(example.schema_sql)
                    for stmt in seed:
                        conn.execute(stmt)
                    conn.commit()
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        plan = install_materialized_view_sqlite(conn, example.view_sql)
                        documented = sql_showcase.plan_for(example)
                    self.assertEqual(plan.strategy, documented.strategy)
                    self._assert_installed_triggers(conn, plan)
                    self._assert_exact(conn, example.name, example.select_sql, "initial population")
                    for stmt in changes:
                        conn.execute(stmt)
                        conn.commit()
                        self._assert_exact(conn, example.name, example.select_sql, stmt)
                    # A rolled-back change must leave the view as it was.
                    before = conn.execute(f"SELECT * FROM {example.name}").fetchall()
                    for table in _source_tables(example.schema_sql):
                        conn.execute(f'DELETE FROM "{table}"')
                    self.assertEqual(conn.execute(f"SELECT * FROM {example.name}").fetchall(), [])
                    conn.rollback()
                    self.assertTrue(_same_rows(conn.execute(f"SELECT * FROM {example.name}").fetchall(), before))
                    self._assert_exact(conn, example.name, example.select_sql, "rollback")
                finally:
                    conn.close()

    def _assert_installed_triggers(self, conn: sqlite3.Connection, plan: Any) -> None:
        installed = {
            name: sql
            for name, sql in conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'")
        }
        self.assertEqual(set(installed), set(plan.trigger_names))
        for name, ddl in sql_showcase.maintenance_triggers(plan):
            # sqlite_master stores the statement without its terminating semicolon.
            self.assertEqual(installed[name], ddl.rstrip().removesuffix(";"), name)


if __name__ == "__main__":
    unittest.main()

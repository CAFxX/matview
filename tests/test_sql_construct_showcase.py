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
4. The SQL printed on the page is laid out for reading (``matview.layout_sql``),
   so it is checked three ways: its tokens and its parsed AST equal the
   generator's (a layout can only change whitespace); the example is installed
   with the page's own text (schema, view, reader view and every trigger), and
   that is what steps 2 and 3 exercise; and the page is readable (no long
   lines, indents in whole indent steps).
"""

from __future__ import annotations

import math
import re
import sqlite3
import sys
import unittest
import warnings
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, Dict, List, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import sql_showcase  # noqa: E402
from matview import INDENT_STEP, install_materialized_view_sqlite  # noqa: E402
from test_sql_layout import assert_same_meaning  # noqa: E402

# The hard limit on any line of the page; the SQL is laid out to
# ``sql_showcase.SQL_WIDTH`` and only an unbreakable token can exceed that.
PAGE_MAX_COLUMNS = 100
DOCUMENTED_SQL_WIDTH = 88  # promised by the page header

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


@dataclass
class PageExample:
    """The SQL blocks of one example, exactly as printed on the page."""

    title: str
    schema: str = ""
    view: str = ""
    reader: str = ""
    triggers: Dict[str, str] = field(default_factory=dict)


def _page_examples(page: str) -> List[PageExample]:
    """Split the page into its examples and their ```sql fences."""
    out: List[PageExample] = []
    label = ""
    lines = page.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.fullmatch(r"## \d+\. (.*)", line)
        if m:
            out.append(PageExample(m.group(1)))
        elif line.startswith("**") and line.endswith("**"):
            label = line
        elif line == "```sql":
            j = lines.index("```", i + 1)
            body = "\n".join(lines[i + 1 : j])
            cur = out[-1]
            if label == "**Source tables**":
                cur.schema = body
            elif label == "**View**":
                cur.view = body
            elif label == "**Generated reader view**":
                cur.reader = body
            else:
                name = re.fullmatch(r"\*\*Generated trigger `(.*)`\*\*", label)
                assert name, label
                cur.triggers[name.group(1)] = body
            i = j
        i += 1
    return out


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


class ShowcaseIsReadable(unittest.TestCase):
    page = sql_showcase.DOC_PATH.read_text(encoding="utf-8")

    def test_no_long_lines_and_whole_indent_steps(self) -> None:
        in_sql = False
        checked = 0
        for n, line in enumerate(self.page.split("\n"), start=1):
            self.assertLessEqual(len(line), PAGE_MAX_COLUMNS, f"line {n} is {len(line)} columns: {line[:60]}...")
            self.assertEqual(line, line.rstrip(), f"line {n} has trailing whitespace")
            self.assertNotIn("\t", line, f"line {n} has a tab")
            if line.startswith("```"):
                in_sql = line == "```sql"
                continue
            if in_sql and line.strip():
                indent = len(line) - len(line.lstrip(" "))
                self.assertEqual(indent % INDENT_STEP, 0, f"line {n}: indent {indent} is not a multiple of {INDENT_STEP}")
                checked += 1
        self.assertGreater(checked, 500)

    def test_sql_blocks_fit_the_documented_width(self) -> None:
        """The page header promises at most 88 columns; every SQL block keeps it."""
        self.assertIn("at most 88 columns", self.page)
        blocks = 0
        for example in _page_examples(self.page):
            for body in [example.schema, example.view, example.reader, *example.triggers.values()]:
                self.assertTrue(body.strip())
                self.assertTrue(all(len(line) <= DOCUMENTED_SQL_WIDTH for line in body.split("\n")), body[:80])
                blocks += 1
        self.assertGreater(blocks, 50)


class ShowcaseLayoutKeepsMeaning(unittest.TestCase):
    """The page's SQL is the generator's SQL with different whitespace: same
    tokens, same parsed AST (trigger bodies compared statement by statement)."""

    def test_page_blocks_mean_what_the_generator_emitted(self) -> None:
        page = _page_examples(sql_showcase.DOC_PATH.read_text(encoding="utf-8"))
        self.assertEqual([p.title for p in page], [e.title for e in sql_showcase.EXAMPLES])
        blocks = 0
        for shown, example in zip(page, sql_showcase.EXAMPLES):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                plan = sql_showcase.plan_for(example)
            generated = dict(sql_showcase.maintenance_triggers(plan))
            with self.subTest(example=example.name):
                assert_same_meaning(self, example.schema_sql, shown.schema, "sqlite")
                assert_same_meaning(self, example.view_sql, shown.view, "sqlite")
                assert_same_meaning(self, plan.reader_view_ddl, shown.reader, "sqlite")
                self.assertEqual(set(shown.triggers), set(example.shown_triggers))
                for name, text in shown.triggers.items():
                    assert_same_meaning(self, generated[name], text, "sqlite")
                blocks += 3 + len(shown.triggers)
        self.assertGreater(blocks, 50)


class ShowcaseExamplesAreExact(unittest.TestCase):
    def _assert_exact(self, conn: sqlite3.Connection, name: str, select_sql: str, step: str) -> None:
        mv = conn.execute(f"SELECT * FROM {name}").fetchall()
        live = conn.execute(select_sql).fetchall()
        self.assertTrue(
            _same_rows(mv, live),
            f"{name} after {step}\n  MV   {sorted(mv, key=_key)}\n  LIVE {sorted(live, key=_key)}",
        )

    def _reinstall_from_page(self, conn: sqlite3.Connection, example: Any, plan: Any, shown: PageExample) -> None:
        """Replace the reader view and every maintenance trigger by the SQL as
        printed on the page (or, for triggers the page does not print, as laid
        out by the same function), so the checks below run that exact text."""
        conn.execute(f'DROP VIEW "{example.name}"')
        conn.execute(shown.reader)
        expected = {example.name: shown.reader}
        for name, ddl in sql_showcase.maintenance_triggers(plan):
            text = shown.triggers.get(name) or sql_showcase.layout(ddl)
            conn.execute(f'DROP TRIGGER "{name}"')
            conn.execute(text)
            expected[name] = text
        conn.commit()
        for name, text in expected.items():
            row = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (name,)).fetchone()
            self.assertEqual(row[0], text.rstrip().removesuffix(";"), name)
        self.assertTrue(set(shown.triggers) <= set(expected))

    def test_examples_match_the_original_view(self) -> None:
        pages = {p.title: p for p in _page_examples(sql_showcase.DOC_PATH.read_text(encoding="utf-8"))}
        for example in sql_showcase.EXAMPLES:
            with self.subTest(view=example.name):
                seed, changes = WORKLOADS[example.name]
                shown = pages[example.title]
                conn = sqlite3.connect(":memory:")
                try:
                    conn.executescript(shown.schema)
                    for stmt in seed:
                        conn.execute(stmt)
                    conn.commit()
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        plan = install_materialized_view_sqlite(conn, shown.view)
                        documented = sql_showcase.plan_for(example)
                    self.assertEqual(plan.strategy, documented.strategy)
                    self._assert_installed_triggers(conn, plan)
                    self._reinstall_from_page(conn, example, plan, shown)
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

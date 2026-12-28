#!/usr/bin/env python3
"""The SQL showcase (docs/sql-construct-showcase.md and docs/sql-showcase/) holds
EVERY object the generator emits, and every SQLite example is exact on a live
database.

Freshness itself (the committed pages equal what ``scripts/sql_showcase.py``
renders) is enforced by CI running ``python3 scripts/sql_showcase.py --check`` (a task of
the ``sqlite`` job, a step of the ``docs-only`` job); the tests here pin what that check
detects and verify the pages against the generator's own output:

1. ``--check`` reports a changed, missing or unexpected page and prints how to
   regenerate; ``--write`` repairs it.  Injected faults (the renderer dropping
   one object of any kind, on any engine) are caught both by the freshness
   check and by the completeness assertion below.
2. Completeness: for every view and engine, the SQL blocks of the page are the
   statements of ``plan.all_statements()``, one block each, in order, with the
   same tokens, followed by one collapsed group holding every statement of the
   ``incremental_backfill=True`` compilation that the default one does not emit
   (so the page holds the statements of BOTH compilations, and the number of
   ``<details>`` blocks is that count plus one group per engine); the names the plan lists
   (backing/auxiliary tables, indexes, triggers, functions) all appear in
   summaries; and each summary of a trigger states its table, timing and event
   as the trigger's own SQL does (``describe`` is pinned by hand-written cases).
3. Each SQLite example is installed on an in-memory database (seeded first, so
   the initial population is checked too) and, after every INSERT, UPDATE and
   DELETE of a sequence covering NULLs, group/partition moves, emptied groups
   and a rolled-back transaction, the materialized view must return exactly the
   rows of the original query run on the same database: same multiset, same
   Python types, bit-identical floats.
4. What SQLite holds after registration (``sqlite_master``) is exactly what the
   SQLite section of the page lists, plus the source tables and the shared
   catalog table, and the page's text for each trigger, view and index is the
   text SQLite stored.  The page's SQL is installed as printed: steps 3 and 4
   run that text.
5. The SQLite sections are laid out for reading (at most 88 columns, whole
   indent steps), and the layout only changed whitespace (same parsed AST).
"""

from __future__ import annotations

import contextlib
import io
import math
import re
import sqlite3
import sys
import tempfile
import unittest
import warnings
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterator, List, Sequence, Tuple
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import sql_showcase  # noqa: E402
from matview import INDENT_STEP, Dialect, MaterializedViewManager, SQLTokenType, install_materialized_view_sqlite, tokenize_sql  # noqa: E402
from matview.sql_layout import sql_signature  # noqa: E402
from test_sql_layout import assert_same_meaning  # noqa: E402

# The hard limit on any prose line of a SQLite section; its SQL is laid out to
# ``sql_showcase.SQL_WIDTH`` and only an unbreakable token can exceed that.
PAGE_MAX_COLUMNS = 100
DOCUMENTED_SQL_WIDTH = 88  # promised by the index page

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


# Event counting: one workload for the four views over ``page_views``.  Times are
# Unix seconds; DAY is 2024-03-01 00:00:00 UTC.  The events sit on both sides of
# every second, minute, hour and day boundary (and of the Unix epoch, where
# SQLite's integer division truncates toward zero), and the changes move events
# across those boundaries, within one bucket, and between pages.
DAY = 1_709_251_200
EVENT_COUNTING_VIEWS = tuple(f"views_per_{unit}" for unit in sql_showcase.EVENT_INTERVALS)
EVENT_COUNTING_WORKLOAD: Tuple[Tuple[str, ...], Tuple[str, ...]] = (
    (
        "INSERT INTO page_views VALUES "
        + ", ".join(
            f"({i}, '{page}', {t}, {i % 3})"
            for i, (page, t) in enumerate(
                [
                    ("/home", DAY - 1),
                    ("/home", DAY),
                    ("/home", DAY),
                    ("/home", DAY + 1),
                    ("/home", DAY + 59),
                    ("/home", DAY + 60),
                    ("/docs", DAY + 3599),
                    ("/docs", DAY + 3600),
                    ("/docs", DAY + 86399),
                    ("/docs", DAY + 86400),
                    ("/home", -1),
                    ("/home", -61),
                    ("/home", 0),
                ],
                start=1,
            )
        ),
    ),
    (
        # A late event joins a bucket that already has a count.
        f"INSERT INTO page_views VALUES (20, '/home', {DAY + 30}, 1)",
        # One event of a shared bucket goes; the next delete empties a bucket.
        "DELETE FROM page_views WHERE id = 2",
        "DELETE FROM page_views WHERE id = 3",
        # The same time inside the same second/minute/hour/day bucket changes no view.
        f"UPDATE page_views SET viewed_at = {DAY + 1} WHERE id = 4",
        "UPDATE page_views SET user_id = 9 WHERE id = 4",
        # Moves across the second, minute, hour and day boundaries (forward and back).
        f"UPDATE page_views SET viewed_at = {DAY + 60} WHERE id = 5",
        f"UPDATE page_views SET viewed_at = {DAY + 3600} WHERE id = 7",
        f"UPDATE page_views SET viewed_at = {DAY + 86400 + 1} WHERE id = 9",
        f"UPDATE page_views SET viewed_at = {DAY - 1} WHERE id = 10",
        # A move to another page, and a bulk copy that lands every event in a later day.
        "UPDATE page_views SET page = '/pricing' WHERE id = 6",
        f"INSERT INTO page_views (page, viewed_at, user_id) SELECT page, viewed_at + {2 * 86400}, user_id FROM page_views ORDER BY id",
        # Retention: the first days go, and with them every bucket nothing is left in.
        f"DELETE FROM page_views WHERE viewed_at < {DAY + 86400}",
        "DELETE FROM page_views WHERE page = '/docs'",
    ),
)
WORKLOADS.update({name: EVENT_COUNTING_WORKLOAD for name in EVENT_COUNTING_VIEWS})


def event_counting_oracle(conn: sqlite3.Connection, name: str) -> List[Tuple[Any, ...]]:
    """What the event-counting view ``name`` must hold, computed in Python from the
    stored events alone: every event is assigned to the start of its interval by
    integer division that truncates toward zero (SQLite's ``/``), and the events
    of one (page, bucket) are counted.  It shares nothing with the generated SQL
    or with the view's own expression, so a wrong bucket expression cannot pass."""
    counts: Counter = Counter()
    for page, viewed_at in conn.execute("SELECT page, viewed_at FROM page_views"):
        counts[(page, interval_start(viewed_at, INTERVAL_SECONDS[name]))] += 1
    return [(page, bucket, views) for (page, bucket), views in counts.items()]


INTERVAL_SECONDS = {f"views_per_{unit}": n for unit, n in zip(sql_showcase.EVENT_INTERVALS, (1, 60, 3600, 86400))}


def interval_start(viewed_at: int, seconds: int) -> int:
    """The start of the interval holding ``viewed_at``, by integer division that
    truncates toward zero (SQLite's ``/``), computed exactly on Python ints."""
    whole = viewed_at // seconds if viewed_at >= 0 else -(-viewed_at // seconds)
    return whole * seconds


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


def _source_tables(schema_sql: str, kinds: Sequence[str] = ("table",)) -> List[str]:
    """The names of the objects of the given kinds that the schema creates."""
    scratch = sqlite3.connect(":memory:")
    try:
        scratch.executescript(schema_sql)
        marks = ", ".join("?" for _ in kinds)
        return [r[0] for r in scratch.execute(f"SELECT name FROM sqlite_master WHERE type IN ({marks}) AND sql IS NOT NULL ORDER BY name", tuple(kinds))]
    finally:
        scratch.close()



# --- reading the pages -------------------------------------------------------


@dataclass
class PageObject:
    """One ``<details>`` block exactly as printed on the page."""

    summary: str
    sql: str
    opened: bool

    @property
    def name(self) -> str:
        """The object name the summary puts in ``<code>`` (the first one)."""
        first = self.summary.split("<code>")[1].split("</code>")[0] if "<code>" in self.summary else ""
        return first.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


@dataclass
class EnginePage:
    label: str
    strategy: str = ""
    objects: List[PageObject] = field(default_factory=list)
    variant: List[PageObject] = field(default_factory=list)  # the incremental_backfill=True group
    variant_summary: str = ""
    session_setup: str = ""  # the SQL fenced under "Session setup" (SQLite sections)
    prose: List[str] = field(default_factory=list)  # every line outside a details block


@dataclass
class ExamplePage:
    title: str = ""
    schemas: Dict[str, str] = field(default_factory=dict)  # "(engines)" -> SQL
    view: str = ""  # the SQLite view
    views: Dict[str, str] = field(default_factory=dict)  # "(engines)" -> SQL; "" when every engine has the same
    engines: List[EnginePage] = field(default_factory=list)


def parse_example_page(text: str) -> ExamplePage:
    """Split a view page into its blocks.  The form of a details block is
    asserted, because GitHub only renders it when it is exactly this."""
    lines = text.split("\n")
    page = ExamplePage()
    pending = ""
    in_variant = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if line == "<details>" and lines[i + 1].startswith(f"<summary>{sql_showcase.VARIANT_SUMMARY_LEAD}"):
            assert page.engines and not in_variant, "a variant group outside an engine section, or nested"
            assert not page.engines[-1].variant_summary, "two variant groups in one engine section"
            page.engines[-1].variant_summary = lines[i + 1][len("<summary>") : -len("</summary>")]
            in_variant = True
            i += 2
            continue
        if in_variant and line == "</details>":  # the group's own closing line
            in_variant = False
            i += 1
            continue
        if line in ("<details>", "<details open>"):
            assert page.engines, "a details block outside an engine section"
            summary, blank, fence = lines[i + 1], lines[i + 2], lines[i + 3]
            assert summary.startswith("<summary>") and summary.endswith("</summary>"), summary
            assert blank == "" and fence == "```sql", f"details block of {summary} is malformed"
            end = lines.index("```", i + 4)
            assert lines[end + 1 : end + 3] == ["", "</details>"], f"details block of {summary} is not closed"
            shown = page.engines[-1].variant if in_variant else page.engines[-1].objects
            shown.append(PageObject(summary[len("<summary>") : -len("</summary>")], "\n".join(lines[i + 4 : end]), line != "<details>"))
            i = end + 3
            continue
        if line.startswith("## "):
            page.engines.append(EnginePage(line[3:]))
        elif line.startswith("# "):
            page.title = line.split(". ", 1)[1]
        elif line.startswith("**Source tables (") and line.endswith(")**"):
            pending = line[len("**Source tables ") : -2]
        elif line == "**View**" or (line.startswith("**View (") and line.endswith(")**")):
            pending = "view" + ("" if line == "**View**" else line[len("**View ") : -2])
        elif line.startswith("**Session setup:**"):
            pending = "session"
        elif line.startswith("<details") or line == "</details>":
            raise AssertionError(f"unexpected {line!r} at line {i + 1}")
        elif line == "```sql":
            end = lines.index("```", i + 1)
            body = "\n".join(lines[i + 1 : end])
            if pending.startswith("view"):
                label = pending[len("view") :]
                page.views[label] = body
                if "SQLite" in label or not label:
                    page.view = body
            elif pending == "session":
                page.engines[-1].session_setup = body
            else:
                page.schemas[pending] = body
            i = end + 1
            continue
        elif line.startswith("**Selected strategy:** `"):
            page.engines[-1].strategy = line.split("`")[1]
        if page.engines:
            page.engines[-1].prose.append(line)
        i += 1
    return page


@lru_cache(maxsize=None)
def _signature(sql: str, engine: Any) -> Tuple[str, ...]:
    return sql_signature(sql, engine.dialect)


def _signatures(statements: Sequence[str], engine: Any) -> List[Tuple[str, ...]]:
    return [_signature(sql, engine) for sql in statements]


def _assert_same_statements(case: unittest.TestCase, where: str, shown: Sequence[PageObject], expected: Sequence[str], engine: Any) -> None:
    got = _signatures([o.sql for o in shown], engine)
    want = _signatures(expected, engine)
    if got != want:
        missing = Counter(want) - Counter(got)
        extra = Counter(got) - Counter(want)
        first = next((s[:80] for s, sig in zip(expected, want) if sig in missing), "")
        case.fail(
            f"{where}: the page holds {len(got)} statements, the generator emits {len(want)}; "
            f"{sum(missing.values())} missing (first: {first!r}), {sum(extra.values())} not generated"
        )


def assert_page_complete(case: unittest.TestCase, example: Any, text: str) -> None:
    """The page holds, per engine, exactly the statements of both compilations of
    the view: the default one in full, and the statements of the
    ``incremental_backfill=True`` one that the default does not emit.  What is
    expected is read from the plans' own statement lists, not from the renderer."""
    page = parse_example_page(text)
    case.assertEqual([e.label for e in page.engines], [e.label for e in sql_showcase.ENGINES])
    expected_blocks = 0
    for engine, shown in zip(sql_showcase.ENGINES, page.engines):
        where = f"{example.name} on {engine.label}"
        plan = sql_showcase.compile_example(example, engine).plan
        if plan is None:
            case.assertEqual((shown.objects, shown.variant, shown.variant_summary), ([], [], ""), f"{where}: a refused view lists objects")
            continue
        case.assertEqual(shown.strategy, plan.strategy.value, where)
        default = plan.all_statements()
        _assert_same_statements(case, where, shown.objects, default, engine)
        variant_plan = sql_showcase.compile_example(example, engine, incremental_backfill=True).plan
        case.assertIsNotNone(variant_plan, f"{where}: the incremental_backfill compilation is refused")
        assert variant_plan is not None
        variant = variant_plan.all_statements()
        # The group holds what only the variant emits, in the variant's order; the
        # rest of the variant is the default's own statements.
        only_variant = list((Counter(_signatures(variant, engine)) - Counter(_signatures(default, engine))).elements())
        case.assertEqual(Counter(only_variant), Counter(_signatures([o.sql for o in shown.variant], engine)), f"{where}: variant group")
        case.assertIn(f"{len(variant) - len(shown.variant)} others are identical", " ".join(" ".join(shown.prose).split()), where)
        case.assertTrue(shown.variant_summary, f"{where}: no variant group")
        expected_blocks += len(default) + len(shown.variant) + 1  # the objects, the differing statements, the group itself
        names = {o.name for o in shown.objects}
        planned = {
            plan.backing_table_name,
            plan.view_name,
            *plan.auxiliary_table_names,
            *plan.index_names,
            *plan.trigger_names,
            *(fn.split("(")[0] for fn in plan.function_names),  # PostgreSQL lists "name(argument types)"
        }
        case.assertFalse(planned - names, f"{where}: no summary names {sorted(planned - names)}")
        variant_planned = {*variant_plan.trigger_names, *(fn.split("(")[0] for fn in variant_plan.function_names)}
        case.assertFalse(
            variant_planned - names - {o.name for o in shown.variant},
            f"{where}: a trigger or function of the incremental_backfill compilation is on no block",
        )
    # Every block on the page, counted from the text itself.
    case.assertEqual(text.count("<details"), expected_blocks, f"{example.name}: blocks on the page")


def _example_pages() -> Iterator[Tuple[Any, str]]:
    for index, example in enumerate(sql_showcase.EXAMPLES, start=1):
        yield example, (sql_showcase.DOCS_DIR / example.page_path(index)).read_text(encoding="utf-8")


SECTIONS = ("auxiliary table", "backing table", "index", "reader view", "write protection", "maintenance",
            "initial population", "incremental backfill")


def _drop_one(section: str, skip: int = 0) -> Any:
    """A faulty ``generated_objects``: the renderer forgets one object of ``section``."""
    real = sql_showcase.generated_objects

    def faulty(plan: Any) -> List[Any]:
        objects = real(plan)
        victims = [k for k, o in enumerate(objects) if o.section == section]
        if len(victims) > skip:
            del objects[victims[skip]]
        return objects

    return faulty


# --- the freshness check -----------------------------------------------------


class CheckDetectsStalePages(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pages = sql_showcase.render_all()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.docs = Path(self._tmp.name)
        sql_showcase.write_pages(self.pages, self.docs)

    def _check(self) -> Tuple[int, str]:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = sql_showcase.main(["--check"], docs_dir=self.docs)
        return code, err.getvalue()

    def test_written_pages_are_current(self) -> None:
        self.assertEqual(self._check(), (0, ""))
        self.assertEqual(sql_showcase.stale_pages(self.pages, self.docs), [])

    def test_changed_missing_and_unexpected_pages_fail_with_the_remedy(self) -> None:
        pages_dir = self.docs / sql_showcase.PAGES_SUBDIR
        first = sorted(pages_dir.iterdir())[0]
        first.write_text(first.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
        (self.docs / sql_showcase.INDEX_PAGE).unlink()
        (pages_dir / "99-stale-view.md").write_text("old\n", encoding="utf-8")
        code, message = self._check()
        self.assertEqual(code, 1)
        self.assertIn(f"docs/{sql_showcase.PAGES_SUBDIR}/{first.name} differs", message)
        self.assertIn(f"docs/{sql_showcase.INDEX_PAGE} is missing", message)
        self.assertIn("99-stale-view.md is not generated", message)
        self.assertIn("python3 scripts/sql_showcase.py --write", message)
        self.assertIn("merged since you branched", message)
        self.assertEqual(sql_showcase.main(["--write"], docs_dir=self.docs), 0)
        self.assertEqual(self._check(), (0, ""))
        self.assertFalse((pages_dir / "99-stale-view.md").exists())

    def test_a_renderer_that_forgets_an_object_fails_the_check(self) -> None:
        """Mutation test: a renderer that forgets one object of any kind, on any
        engine, makes both ``--check`` and ``--write`` fail (nothing is written)."""
        example = sql_showcase.EXAMPLES[4]  # a join: tables, indexes, functions and triggers on every engine
        for section in SECTIONS:
            with self.subTest(section=section), mock.patch.object(sql_showcase, "generated_objects", _drop_one(section)):
                for mode in ("--check", "--write"):
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err), mock.patch.object(sql_showcase, "EXAMPLES", (example,)):
                        code = sql_showcase.main([mode], docs_dir=self.docs)
                    self.assertEqual(code, 1, f"{mode} accepts a renderer without {section}")
                    self.assertIn("statements the generator emits", err.getvalue())

    def test_every_trigger_of_every_engine_is_required(self) -> None:
        """Dropping the k-th maintenance object, whichever k, is caught at render time."""
        example = sql_showcase.EXAMPLES[0]
        longest = max(
            sum(o.section == "maintenance" for o in sql_showcase.generated_objects(sql_showcase.compile_example(example, e).plan))
            for e in sql_showcase.ENGINES
        )
        self.assertGreater(longest, 10)
        for skip in range(longest):
            with self.subTest(skip=skip), mock.patch.object(sql_showcase, "generated_objects", _drop_one("maintenance", skip)):
                with self.assertRaises(sql_showcase.ShowcaseError):
                    sql_showcase.render_example_page(1, example)

    def test_a_page_missing_an_object_fails_the_completeness_assertion(self) -> None:
        """The assertion reads the committed text, independent of the renderer: a page
        whose block for any object is deleted (a hand edit, or a renderer fault
        regenerated into the files) is incomplete, for every engine and every kind."""
        example = sql_showcase.EXAMPLES[4]
        text = self.pages[example.page_path(5)]
        assert_page_complete(self, example, text)
        lines = text.split("\n")
        victims: Dict[Tuple[str, str], Tuple[int, int]] = {}  # (first line, one past the last) of the first block of each kind, per engine
        engine, group = "", False
        lead = f"<summary>{sql_showcase.VARIANT_SUMMARY_LEAD}"
        for k, line in enumerate(lines):
            if line.startswith("## "):
                engine, group = line, False
            elif line == "<details>" and lines[k + 1].startswith(lead):
                group = True
                section_end = next((j for j in range(k, len(lines)) if lines[j].startswith("## ")), len(lines))
                last = max(j for j in range(k, section_end) if lines[j] == "</details>")
                victims[(engine, "variant group")] = (k, last + 1)
            elif line.startswith("<details"):
                kind = lines[k + 1][len("<summary>") :].split(":")[0]
                end = lines.index("</details>", k)
                victims.setdefault((engine, f"variant {kind}" if group else kind), (k, end + 1))
        kinds = {kind for _, kind in victims}
        self.assertEqual({k for k in kinds if not k.startswith("variant ")} , set(SECTIONS) - {"incremental backfill"})
        self.assertTrue({"variant group", "variant incremental backfill"} <= kinds, kinds)
        self.assertGreaterEqual(len(victims), len(sql_showcase.ENGINES) * 5)
        for (engine, kind), (first, past) in victims.items():
            damaged = "\n".join(lines[:first] + lines[past + 1 :])  # the block and the blank line after it
            with self.assertRaises(AssertionError, msg=f"completeness passes {engine} without its first {kind}"):
                assert_page_complete(self, example, damaged)

    def test_the_variant_group_is_checked_at_render_time_too(self) -> None:
        """A statement the incremental_backfill compilation emits but the renderer
        does not show (a new kind of statement the objects do not cover) is caught
        when the page is rendered, as for the default compilation."""
        example = sql_showcase.EXAMPLES[0]
        real = sql_showcase.generated_objects

        def forgetful(plan: Any) -> List[Any]:
            objects = real(plan)
            if plan.incremental_backfill:
                del objects[-1]
            return objects

        with mock.patch.object(sql_showcase, "generated_objects", forgetful):
            with self.assertRaisesRegex(sql_showcase.ShowcaseError, "statements the generator emits"):
                sql_showcase.render_example_page(1, example)

        real_emitted = sql_showcase.emitted_statements
        with mock.patch.object(
            sql_showcase,
            "emitted_statements",
            lambda plan: [*real_emitted(plan), "CREATE TABLE brand_new_kind (x INTEGER);"] if plan.incremental_backfill else real_emitted(plan),
        ):
            with self.assertRaisesRegex(sql_showcase.ShowcaseError, "1 missing"):
                sql_showcase.render_example_page(1, example)

    def test_the_variant_group_lists_what_only_the_variant_emits(self) -> None:
        """Independent of the page text: every SQLite statement of the incremental_backfill
        compilation is either on the group or identical to an object of the default one,
        and the two compilations really differ (the group is not vacuous)."""
        differing = triggers = 0
        for example in sql_showcase.EXAMPLES:
            default = sql_showcase.compile_example(example, sql_showcase.SQLITE).plan
            variant = sql_showcase.compile_example(example, sql_showcase.SQLITE, incremental_backfill=True).plan
            assert default is not None and variant is not None
            self.assertTrue(variant.incremental_backfill and not default.incremental_backfill)
            shown = sql_showcase.variant_objects(sql_showcase.generated_objects(default), sql_showcase.generated_objects(variant))
            self.assertEqual(
                Counter(variant.all_statements()) - Counter(default.all_statements()), Counter(o.sql for o in shown), example.name
            )
            differing += len(shown)
            triggers += sum(o.section == "maintenance" for o in shown)
        self.assertGreater(differing, len(sql_showcase.EXAMPLES))  # at least the backfill of each view
        self.assertGreater(triggers, 0)  # the watermark-aware triggers are among them

    def test_committed_pages_are_complete(self) -> None:
        count = 0
        for example, text in _example_pages():
            with self.subTest(view=example.name):
                assert_page_complete(self, example, text)
                count += 1
        self.assertEqual(count, len(sql_showcase.EXAMPLES))


class DescribeReadsTheStatement(unittest.TestCase):
    """What a summary says about a statement is read from its tokens; pinned by hand."""

    CASES = [
        ("sqlite", "CREATE TRIGGER t1 AFTER INSERT ON customers FOR EACH ROW WHEN NEW.x = 1 BEGIN SELECT 1; END;",
         ("CREATE TRIGGER", "t1", "AFTER INSERT ON customers FOR EACH ROW")),
        ("sqlite", 'CREATE TRIGGER "t 2" AFTER UPDATE OF a, b ON "my tbl" BEGIN SELECT 1; END',
         ("CREATE TRIGGER", "t 2", "AFTER UPDATE OF a, b ON my tbl")),
        ("sqlite", "CREATE TRIGGER IF NOT EXISTS t3 INSTEAD OF DELETE ON v BEGIN SELECT 1; END",
         ("CREATE TRIGGER", "t3", "INSTEAD OF DELETE ON v")),
        ("postgres", "CREATE TRIGGER trg AFTER TRUNCATE ON s.t FOR EACH STATEMENT EXECUTE FUNCTION f();",
         ("CREATE TRIGGER", "trg", "AFTER TRUNCATE ON s.t FOR EACH STATEMENT")),
        ("postgres", "CREATE TRIGGER trg AFTER INSERT OR UPDATE ON t REFERENCING NEW TABLE AS n FOR EACH STATEMENT EXECUTE FUNCTION f();",
         ("CREATE TRIGGER", "trg", "AFTER INSERT OR UPDATE ON t FOR EACH STATEMENT")),
        ("postgres", "CREATE OR REPLACE FUNCTION public.f() RETURNS trigger AS $$ BEGIN RETURN NULL; END $$ LANGUAGE plpgsql;",
         ("CREATE FUNCTION", "public.f", "")),
        ("postgres", "ALTER TABLE events ENABLE ALWAYS TRIGGER trg;", ("ALTER TABLE", "events", "ENABLE ALWAYS TRIGGER trg")),
        ("postgres", "DO $x$ BEGIN NULL; END $x$;", ("DO", "", "")),
        ("mysql", "CREATE TRIGGER `t` AFTER DELETE ON `e` FOR EACH ROW BEGIN DELETE FROM x; END", ("CREATE TRIGGER", "t", "AFTER DELETE ON e FOR EACH ROW")),
        ("mysql", "DROP PROCEDURE IF EXISTS `p_1`;", ("DROP PROCEDURE", "p_1", "")),
        ("mysql", "CALL `p_1`(1, 2);", ("CALL", "p_1", "")),
        ("mysql", "CREATE PROCEDURE `p_1`() BEGIN SELECT 1; END", ("CREATE PROCEDURE", "p_1", "")),
        ("sqlite", "CREATE UNIQUE INDEX ix ON t (a)", ("CREATE INDEX", "ix", "")),
        ("sqlite", "WITH a AS (SELECT 1) INSERT INTO t SELECT * FROM a", ("WITH ... INSERT INTO", "t", "")),
        ("sqlite", "DELETE FROM t WHERE a = 1", ("DELETE FROM", "t", "")),
    ]

    def test_cases(self) -> None:
        import matview

        for dialect, sql, expected in self.CASES:
            with self.subTest(sql=sql[:60]):
                self.assertEqual(sql_showcase.describe(sql, matview.Dialect(dialect)), expected)

    def test_summaries_are_escaped_and_open_only_the_reader_view(self) -> None:
        obj = sql_showcase.GeneratedObject("maintenance", 'CREATE TRIGGER "a<b&c" AFTER INSERT ON t BEGIN SELECT 1; END')
        summary = sql_showcase.object_summary(obj, sql_showcase.SQLITE, "v")
        self.assertEqual(
            summary,
            "maintenance: CREATE TRIGGER <code>a&lt;b&amp;c</code> AFTER INSERT ON t (maintains <code>v</code>)",
        )
        reader = sql_showcase.GeneratedObject("reader view", "CREATE VIEW v AS SELECT 1")
        self.assertTrue(sql_showcase.render_object(reader, sql_showcase.SQLITE, "v").startswith("<details open>\n"))
        self.assertTrue(sql_showcase.render_object(obj, sql_showcase.SQLITE, "v").startswith("<details>\n"))


def _is_one_unbreakable_token(line: str) -> bool:
    """A line wider than the layout width is acceptable only when it holds a
    single literal or qualified name (plus punctuation), which cannot be broken."""
    tokens = [t for t in tokenize_sql(line, Dialect.SQLITE) if t.kind is not SQLTokenType.WHITESPACE]
    words = [t for k, t in enumerate(tokens) if t.kind is not SQLTokenType.PUNCT and not (k and tokens[k - 1].text == ".")]
    return len(words) == 1


class ShowcaseIsReadable(unittest.TestCase):
    def test_sqlite_sections_fit_the_documented_width(self) -> None:
        """The index promises at most 88 columns for the SQL of the SQLite sections
        (other engines keep their generated line structure where it cannot be
        re-flowed, e.g. dollar-quoted function bodies); indents are whole steps."""
        index = (sql_showcase.DOCS_DIR / sql_showcase.INDEX_PAGE).read_text(encoding="utf-8")
        self.assertIn("at most 88 columns", " ".join(index.split()))
        checked = 0
        for example, text in _example_pages():
            sqlite = parse_example_page(text).engines[0]
            self.assertEqual(sqlite.label, sql_showcase.SQLITE.label)
            for line in sqlite.prose:
                if not line.startswith("<summary>"):
                    self.assertLessEqual(len(line), PAGE_MAX_COLUMNS, f"{example.name}: {line[:60]}...")
                self.assertEqual(line, line.rstrip(), f"{example.name}: trailing whitespace")
            for obj in [*sqlite.objects, *sqlite.variant]:
                for line in obj.sql.split("\n"):
                    if len(line) > DOCUMENTED_SQL_WIDTH:
                        self.assertTrue(_is_one_unbreakable_token(line), f"{example.name}: {len(line)} columns: {line}")
                    self.assertNotIn("\t", line)
                    if line.strip():
                        indent = len(line) - len(line.lstrip(" "))
                        self.assertEqual(indent % INDENT_STEP, 0, f"{example.name}: indent of {line!r}")
                        checked += 1
        self.assertGreater(checked, 1000)

    def test_layout_only_changed_whitespace(self) -> None:
        """The SQLite blocks mean what the generator emitted: same parsed statements."""
        blocks = 0
        for example, text in _example_pages():
            page = parse_example_page(text)
            plan = sql_showcase.compile_example(example, sql_showcase.SQLITE).plan
            with self.subTest(example=example.name):
                for tables, sql in page.schemas.items():
                    engine = next(e for e in sql_showcase.ENGINES if e.label in tables)  # a block lists every engine it was given to
                    assert_same_meaning(self, example.schema_sql(engine), sql, "sqlite")
                for label, sql in page.views.items():
                    engine = next((e for e in sql_showcase.ENGINES if e.label in label), sql_showcase.SQLITE)
                    assert_same_meaning(self, example.view_sql_for(engine), sql, "sqlite")
                for obj, generated in zip(page.engines[0].objects, sql_showcase.emitted_statements(plan)):
                    assert_same_meaning(self, generated, obj.sql, "sqlite")
                    blocks += 1
                variant = sql_showcase.compile_example(example, sql_showcase.SQLITE, incremental_backfill=True).plan
                only_variant = [o.sql for o in sql_showcase.variant_objects(sql_showcase.generated_objects(plan), sql_showcase.generated_objects(variant))]
                self.assertEqual(len(page.engines[0].variant), len(only_variant))
                for obj, generated in zip(page.engines[0].variant, only_variant):
                    assert_same_meaning(self, generated, obj.sql, "sqlite")
                    blocks += 1
        self.assertGreater(blocks, 200)

    def test_index_lists_every_view_with_its_strategies(self) -> None:
        index = (sql_showcase.DOCS_DIR / sql_showcase.INDEX_PAGE).read_text(encoding="utf-8")
        for number, (example, text) in enumerate(_example_pages(), start=1):
            self.assertIn(f"[{number}. {example.title}]({example.page_path(number)})", index)
            for engine, shown in zip(sql_showcase.ENGINES, parse_example_page(text).engines):
                self.assertEqual(shown.label, engine.label)
                self.assertIn(f"`{shown.strategy}`", index)


# --- live SQLite -------------------------------------------------------------


class ShowcaseExamplesAreExact(unittest.TestCase):
    def _assert_exact(self, conn: sqlite3.Connection, name: str, select_sql: str, step: str) -> None:
        mv = conn.execute(f"SELECT * FROM {name}").fetchall()
        live = conn.execute(select_sql).fetchall()
        self.assertTrue(
            _same_rows(mv, live),
            f"{name} after {step}\n  MV   {sorted(mv, key=_key)}\n  LIVE {sorted(live, key=_key)}",
        )
        if name in EVENT_COUNTING_VIEWS:  # the live view is the oracle; this is a second, independent one
            expected = event_counting_oracle(conn, name)
            self.assertTrue(
                _same_rows(mv, expected),
                f"{name} after {step}\n  MV       {sorted(mv, key=_key)}\n  EXPECTED {sorted(expected, key=_key)}",
            )

    def _reinstall_from_page(self, conn: sqlite3.Connection, shown: List[PageObject]) -> None:
        """Replace every trigger and view SQLite holds by the SQL as printed on the
        page, found by its name, so that the checks after this run that text.
        (The page is rendered for SQLite 3.45; the library running the test may
        generate other text for some triggers, but the same objects.)"""
        by_name = {o.name: o for o in shown}
        stored = conn.execute("SELECT type, name, sql FROM sqlite_master WHERE type IN ('trigger', 'view')").fetchall()
        for kind, name, sql in sorted(stored, key=lambda row: row[0] != "view"):  # views first: dropping one drops its triggers
            block = by_name.get(name)
            self.assertIsNotNone(block, f"{kind} {name} that SQLite holds is not on the page")
            assert block is not None
            conn.execute(f'DROP {kind.upper()} IF EXISTS "{name}"')
            conn.execute(block.sql)
            row = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (name,)).fetchone()
            self.assertEqual(row[0], block.sql.rstrip().removesuffix(";"), name)
        conn.commit()

    def _assert_catalog_is_listed(self, conn: sqlite3.Connection, example: Any, shown: List[PageObject]) -> None:
        """What registration created is exactly what the page lists as created:
        tables, indexes, views and triggers, but for the source tables and the
        catalog table (listed once, on the index page)."""
        sources = set(_source_tables(example.schema_sql(sql_showcase.SQLITE), kinds=("table", "index")))
        installed = {
            name
            for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")
            if name not in sources and name != sql_showcase.CATALOG_TABLE
        }
        created = {o.name for o in shown if o.summary.split(":")[0] in {"auxiliary table", "backing table", "index", "reader view", "write protection", "maintenance"} and "CREATE" in o.summary}
        self.assertEqual(installed, created)
        self.assertIn(sql_showcase.CATALOG_TABLE, {n for (n,) in conn.execute("SELECT name FROM sqlite_master")})
        index = (sql_showcase.DOCS_DIR / sql_showcase.INDEX_PAGE).read_text(encoding="utf-8")
        self.assertIn(f"CREATE TABLE {sql_showcase.CATALOG_TABLE} (", index)

    def test_examples_match_the_original_view(self) -> None:
        pages = {e.name: parse_example_page(text) for e, text in _example_pages()}
        for example in sql_showcase.EXAMPLES:
            with self.subTest(view=example.name):
                seed, changes = WORKLOADS[example.name]
                page = pages[example.name]
                sqlite_schema = next(sql for label, sql in page.schemas.items() if "SQLite" in label)
                shown = page.engines[0].objects
                conn = sqlite3.connect(":memory:")
                try:
                    conn.executescript(sqlite_schema)
                    for stmt in seed:
                        conn.execute(stmt)
                    conn.commit()
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        plan = install_materialized_view_sqlite(conn, page.view)
                    documented = sql_showcase.compile_example(example, sql_showcase.SQLITE).plan
                    assert documented is not None
                    self.assertEqual(plan.strategy, documented.strategy)
                    self.assertEqual(plan.strategy.value, page.engines[0].strategy)
                    self._assert_catalog_is_listed(conn, example, shown)
                    self._reinstall_from_page(conn, shown)
                    self._assert_exact(conn, example.name, example.select_sql, "initial population")
                    for stmt in changes:
                        conn.execute(stmt)
                        conn.commit()
                        self._assert_exact(conn, example.name, example.select_sql, stmt)
                    # A rolled-back change must leave the view as it was.
                    before = conn.execute(f"SELECT * FROM {example.name}").fetchall()
                    for table in _source_tables(sqlite_schema):
                        conn.execute(f'DELETE FROM "{table}"')
                    self.assertEqual(conn.execute(f"SELECT * FROM {example.name}").fetchall(), [])
                    conn.rollback()
                    self.assertTrue(_same_rows(conn.execute(f"SELECT * FROM {example.name}").fetchall(), before))
                    self._assert_exact(conn, example.name, example.select_sql, "rollback")
                finally:
                    conn.close()

    def test_the_event_counting_workload_crosses_every_boundary(self) -> None:
        """Without events on both sides of a second, minute, hour and day boundary a
        bucket expression that cuts at the wrong place would pass."""
        times = [int(t) for t in re.findall(r"'/[a-z]+', (-?\d+),", EVENT_COUNTING_WORKLOAD[0][0])]
        self.assertEqual(len(times), 13)
        for name, seconds in INTERVAL_SECONDS.items():
            crossing = [t for t in times if t + 1 in times and interval_start(t, seconds) != interval_start(t + 1, seconds)]
            self.assertTrue(crossing, f"{name}: no two events one second apart in different buckets")
            shared = [t for t in times if t + 1 in times and interval_start(t, seconds) == interval_start(t + 1, seconds)]
            self.assertTrue(shared or seconds == 1, f"{name}: no two events one second apart in one bucket")
        self.assertIn(0, [interval_start(t, 60) for t in times if t < 0], "no pre-1970 event")

    def test_the_independent_bucket_check_sees_a_wrong_bucket_expression(self) -> None:
        """A view whose bucket expression is wrong still equals ITS OWN definition
        (the live comparison cannot see it); the Python computation must."""
        example = next(e for e in sql_showcase.EXAMPLES if e.name == "views_per_minute")
        seed, changes = EVENT_COUNTING_WORKLOAD
        wrong = {
            "the minute cut to the hour": "viewed_at / 3600 * 3600",
            "the minute boundary shifted by one second": "(viewed_at + 1) / 60 * 60",
            "the bucket rounded instead of truncated": "(viewed_at + 30) / 60 * 60",
        }
        for label, expression in wrong.items():
            with self.subTest(label):
                select_sql = example.select_sql.replace("viewed_at / 60 * 60", expression)
                self.assertNotEqual(select_sql, example.select_sql)
                conn = sqlite3.connect(":memory:")
                try:
                    conn.executescript(example.schema_sql(sql_showcase.SQLITE))
                    conn.execute(seed[0])
                    conn.commit()
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        install_materialized_view_sqlite(conn, f"CREATE VIEW {example.name} AS\n{select_sql};")
                    mv = conn.execute(f"SELECT * FROM {example.name}").fetchall()
                    self.assertTrue(_same_rows(mv, conn.execute(select_sql).fetchall()), "the view equals its own definition")
                    self.assertFalse(_same_rows(mv, event_counting_oracle(conn, example.name)))
                finally:
                    conn.close()

    def test_session_setup_is_the_statement_the_triggers_require(self) -> None:
        """Every SQLite section prints the session setup, taken from the manager's own
        constant (no other section does); the manager executes exactly that statement
        (and verifies it took effect); and on a live database a second connection
        is refused without it and maintained exactly after running the printed text."""
        pragma = MaterializedViewManager.SQLITE_WRITER_PRAGMA
        rendered = sql_showcase.render_all()  # the renderer's output, so a renderer fault is seen without a CI run
        for index, example in enumerate(sql_showcase.EXAMPLES, start=1):
            engines = parse_example_page(rendered[example.page_path(index)]).engines
            self.assertEqual([e.session_setup for e in engines], [pragma, "", "", ""], example.name)

        executed: List[str] = []

        class Recorder:
            def cursor(self) -> Any:
                return self

            def execute(self, sql: str) -> None:
                executed.append(sql)

            def fetchone(self) -> Tuple[int]:
                return (1,)

        recorder = Recorder()
        self.assertIs(MaterializedViewManager.configure_sqlite_connection(recorder), recorder)
        self.assertEqual(executed[0], pragma)
        self.assertEqual(executed[1:], ["PRAGMA recursive_triggers;"])

        example = sql_showcase.EXAMPLES[0]
        printed = parse_example_page(rendered[example.page_path(1)]).engines[0].session_setup
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "showcase.db")
            owner = sqlite3.connect(path)
            writer = sqlite3.connect(path)
            try:
                owner.executescript(example.schema_sql(sql_showcase.SQLITE))
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    install_materialized_view_sqlite(owner, example.view_sql)
                owner.commit()
                insert = "INSERT INTO customers VALUES (1, 'ann', NULL, 1, NULL)"
                with self.assertRaises(sqlite3.DatabaseError):
                    writer.execute(insert)  # the SQLite default: recursive_triggers OFF
                writer.rollback()
                writer.execute(printed)
                writer.execute(insert)
                writer.commit()
                self.assertEqual(owner.execute(f"SELECT * FROM {example.name}").fetchall(), owner.execute(example.select_sql).fetchall())
                self.assertEqual(owner.execute(f"SELECT * FROM {example.name}").fetchall(), [(1, "ANN", "unknown")])
            finally:
                writer.close()
                owner.close()

    def test_every_example_has_a_workload(self) -> None:
        names = [e.name for e in sql_showcase.EXAMPLES]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(set(names), set(WORKLOADS))


if __name__ == "__main__":
    unittest.main()

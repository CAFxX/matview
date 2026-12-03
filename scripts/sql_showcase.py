#!/usr/bin/env python3
"""Render ``docs/sql-construct-showcase.md`` from real generator output.

Every SQL block in the showcase that is labelled as generated is produced
here by ``matview.generate_materialized_view`` and copied; nothing in those
blocks is written or edited by hand, and ``matview.layout_sql`` only re-flows
their whitespace for reading.  ``test_sql_construct_showcase.py``
re-renders the page and requires it to be byte-identical to the checked-in
file, and installs every example on a live SQLite connection to check the
materialized view against the original view after a DML sequence.

Usage::

    python3 scripts/sql_showcase.py --write   # regenerate the page
    python3 scripts/sql_showcase.py --check   # exit 1 if the page is stale
"""

from __future__ import annotations

import argparse
import sys
import textwrap
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import List, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import matview as ms  # noqa: E402

DOC_PATH = ROOT / "docs" / "sql-construct-showcase.md"

# The page is rendered for a pinned engine version so that the output does not
# depend on the SQLite library of the machine that renders it.
ENGINE_VERSION = "sqlite:3.45"


@dataclass(frozen=True)
class Example:
    """One showcased view.

    ``select_sql`` is the view body; the view is ``CREATE VIEW <name> AS
    <select_sql>;``.  ``shown_triggers`` names the generated triggers whose
    complete DDL is printed (all generated trigger names are always listed).
    ``explanation`` describes what the shown SQL does; keep it to statements
    that can be checked against the generated SQL printed below it."""

    title: str
    intro: str
    schema_sql: str
    name: str
    select_sql: str
    shown_triggers: Tuple[str, ...]
    explanation: str

    @property
    def view_sql(self) -> str:
        return f"CREATE VIEW {self.name} AS\n{self.select_sql};"


EXAMPLES: Tuple[Example, ...] = (
    Example(
        title="Keyed projection, expressions and filtering",
        intro="A filtered projection over a table with a primary key.",
        schema_sql=(
            "CREATE TABLE customers (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    name TEXT NOT NULL,\n"
            "    region TEXT,\n"
            "    active INTEGER NOT NULL,\n"
            "    deleted_at TEXT\n"
            ") STRICT;"
        ),
        name="active_customer_labels",
        select_sql=(
            "SELECT id,\n"
            "       UPPER(name) AS display_name,\n"
            "       COALESCE(region, 'unknown') AS region\n"
            "FROM customers\n"
            "WHERE active = 1 AND deleted_at IS NULL"
        ),
        shown_triggers=(
            "__matview_trg_active_customer_labels__customers_ai",
            "__matview_trg_active_customer_labels__customers_ad",
            "__matview_trg_active_customer_labels__customers_au",
        ),
        explanation=(
            "The WHERE predicate becomes the trigger's `WHEN` condition, so a row that\n"
            "does not qualify costs no write. INSERT evaluates the projection on `NEW`\n"
            "and upserts it by primary key; DELETE removes the row by `OLD.id`. The\n"
            "UPDATE trigger fires only when a column the view reads may have changed (the\n"
            "`WHEN NOT (...)` guard compares value and storage type, and treats a REAL\n"
            "zero as changed because 0.0 and -0.0 compare equal); it removes the old\n"
            "output row unless that key still qualifies, then upserts the new one."
        ),
    ),
    Example(
        title="GROUP BY with COUNT, MIN and MAX",
        intro="Per-group counters and extrema.",
        schema_sql=(
            "CREATE TABLE readings (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    sensor TEXT NOT NULL,\n"
            "    value INTEGER\n"
            ") STRICT;"
        ),
        name="sensor_range",
        select_sql=(
            "SELECT sensor,\n"
            "       COUNT(*) AS readings,\n"
            "       COUNT(value) AS valued,\n"
            "       MIN(value) AS lowest,\n"
            "       MAX(value) AS highest\n"
            "FROM readings\n"
            "GROUP BY sensor"
        ),
        shown_triggers=(
            "__matview_trg_sensor_range__readings_ai",
            "__matview_trg_sensor_range__readings_ad",
        ),
        explanation=(
            "INSERT upserts the group: the counters are incremented and MIN/MAX are\n"
            "folded with the new value (a NULL value leaves them unchanged). DELETE\n"
            "decrements the counters and re-reads MIN or MAX from the group's base rows\n"
            "only when the deleted value could have been the current extremum; a group\n"
            "whose row count reaches zero is deleted."
        ),
    ),
    Example(
        title="FILTER, COUNT(DISTINCT) and HAVING",
        intro=(
            "A WHERE predicate, a filtered aggregate, a DISTINCT aggregate and a HAVING\n"
            "clause in one grouped view."
        ),
        schema_sql=(
            "CREATE TABLE orders (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    customer_id INTEGER NOT NULL,\n"
            "    status TEXT NOT NULL,\n"
            "    currency TEXT NOT NULL,\n"
            "    cancelled_at TEXT\n"
            ") STRICT;"
        ),
        name="customer_order_stats",
        select_sql=(
            "SELECT customer_id,\n"
            "       COUNT(*) AS order_count,\n"
            "       COUNT(*) FILTER (WHERE status = 'paid') AS paid_orders,\n"
            "       COUNT(DISTINCT currency) AS currencies\n"
            "FROM orders\n"
            "WHERE cancelled_at IS NULL\n"
            "GROUP BY customer_id\n"
            "HAVING COUNT(*) >= 2"
        ),
        shown_triggers=(
            "__matview_trg_customer_order_stats__orders_ai",
            "__matview_trg_customer_order_stats__orders_ad",
        ),
        explanation=(
            "The WHERE predicate is the trigger's `WHEN` condition. FILTER becomes a\n"
            "conditional increment. COUNT(DISTINCT currency) keeps a per-group reference\n"
            "count for each currency in an auxiliary table, and the visible count changes\n"
            "only when a currency's reference count moves between zero and one. The\n"
            "stored groups are not filtered by HAVING: the generated reader view applies\n"
            "it, so a group can cross the threshold in either direction without losing\n"
            "its state."
        ),
    ),
    Example(
        title="Exact SUM over an INTEGER column",
        intro="SUM must return exactly what SQLite's own SUM returns.",
        schema_sql=(
            "CREATE TABLE payments (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    account TEXT NOT NULL,\n"
            "    amount INTEGER\n"
            ") STRICT;"
        ),
        name="account_totals",
        select_sql=(
            "SELECT account,\n"
            "       COUNT(*) AS payments,\n"
            "       SUM(amount) AS total\n"
            "FROM payments\n"
            "GROUP BY account"
        ),
        shown_triggers=("__matview_trg_account_totals__payments_ai",),
        explanation=(
            "The stored sum is updated algebraically only while that is provably exact:\n"
            "the group has never received a non-integer addend (`__mv_acnt_total_1`), the\n"
            "new addend is an integer or NULL, and either the result stays an integer or,\n"
            "for a sum already stored as REAL, the magnitudes stay below 2^52. Otherwise\n"
            "the trigger marks the group dirty (`__mv_fold_dirty`) and its last statement\n"
            "recomputes that one group's SUM from the base table, so the stored value is\n"
            "what SQLite's own SUM returns."
        ),
    ),
    Example(
        title="INNER JOIN with GROUP BY",
        intro="An aggregate over a two-table join.",
        schema_sql=(
            "CREATE TABLE products (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    category TEXT NOT NULL\n"
            ") STRICT;\n"
            "CREATE TABLE sales (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    product_id INTEGER NOT NULL,\n"
            "    quantity INTEGER NOT NULL\n"
            ") STRICT;"
        ),
        name="category_sales",
        select_sql=(
            "SELECT p.category AS category,\n"
            "       COUNT(*) AS sale_count,\n"
            "       SUM(s.quantity) AS units\n"
            "FROM sales AS s\n"
            "JOIN products AS p ON s.product_id = p.id\n"
            "GROUP BY p.category"
        ),
        shown_triggers=(
            "__matview_trg_category_sales__sales_ai",
            "__matview_trg_category_sales__sales_ad",
        ),
        explanation=(
            "The changed `sales` row is joined to `products` to find its category.\n"
            "COUNT(*) and the non-NULL counter of `units` are adjusted by the change, while\n"
            "`units` itself is re-read for the affected category from the base join\n"
            "(`units = (SELECT SUM(...) ...)`), which keeps it equal to SQLite's own SUM.\n"
            "A category whose count reaches zero is deleted. Changes to `products` have\n"
            "their own triggers."
        ),
    ),
    Example(
        title="LEFT JOIN with GROUP BY",
        intro=(
            "Customers without orders must still appear, with a zero count and a NULL\n"
            "total."
        ),
        schema_sql=(
            "CREATE TABLE customers (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    name TEXT NOT NULL\n"
            ") STRICT;\n"
            "CREATE TABLE orders (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    customer_id INTEGER,\n"
            "    amount INTEGER\n"
            ") STRICT;"
        ),
        name="customer_totals",
        select_sql=(
            "SELECT c.id AS customer_id,\n"
            "       COUNT(o.id) AS order_count,\n"
            "       SUM(o.amount) AS total\n"
            "FROM customers AS c\n"
            "LEFT JOIN orders AS o ON o.customer_id = c.id\n"
            "GROUP BY c.id"
        ),
        shown_triggers=("__matview_trg_customer_totals__orders_ai",),
        explanation=(
            "Each trigger deletes the stored rows of the affected group and recomputes\n"
            "only that group by running the original query restricted to its key, so\n"
            "the NULL-extended row for a customer without orders appears and disappears\n"
            "exactly as in the live view."
        ),
    ),
    Example(
        title="UNION (distinct)",
        intro="A set union of two tables.",
        schema_sql=(
            "CREATE TABLE current_customers (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    email TEXT\n"
            ") STRICT;\n"
            "CREATE TABLE archived_customers (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    email TEXT\n"
            ") STRICT;"
        ),
        name="all_customer_emails",
        select_sql=(
            "SELECT email FROM current_customers\n"
            "UNION\n"
            "SELECT email FROM archived_customers"
        ),
        shown_triggers=(
            "__matview_trg_all_customer_emails__current_customers_ai",
            "__matview_trg_all_customer_emails__current_customers_ad",
        ),
        explanation=(
            "Every output tuple carries a multiplicity (`__mv_row_count`): the number of\n"
            "source rows, over both branches, that produce it. INSERT adds one and DELETE\n"
            "subtracts one, and the tuple is deleted when no source row is left, so an\n"
            "e-mail present in both tables stays in the view until its last source row is\n"
            "gone. The key `__mv_pk` is the quoted value with an integral REAL normalized\n"
            "to INTEGER, so values that UNION treats as equal (NULL and NULL, 1 and 1.0)\n"
            "share one tuple; when such a numeric tuple loses a source row, the last\n"
            "UPDATE re-reads its stored representative from the remaining rows."
        ),
    ),
    Example(
        title="GROUP BY over UNION ALL",
        intro="An aggregate over the bag union of two tables.",
        schema_sql=(
            "CREATE TABLE web_events (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    event_day TEXT NOT NULL\n"
            ") STRICT;\n"
            "CREATE TABLE mobile_events (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    event_day TEXT NOT NULL\n"
            ") STRICT;"
        ),
        name="daily_event_counts",
        select_sql=(
            "SELECT event_day, COUNT(*) AS event_count\n"
            "FROM (\n"
            "    SELECT event_day FROM web_events\n"
            "    UNION ALL\n"
            "    SELECT event_day FROM mobile_events\n"
            ") AS events\n"
            "GROUP BY event_day"
        ),
        shown_triggers=(
            "__matview_trg_daily_event_counts__web_events_ai",
            "__matview_trg_daily_event_counts__web_events_ad",
        ),
        explanation=(
            "Each branch table gets its own triggers. A changed row is projected through\n"
            "its branch and added to or subtracted from its group, and a group whose\n"
            "count reaches zero is deleted; equal rows in the two branches stay separate\n"
            "contributions because UNION ALL keeps them. The last UPDATE of each trigger\n"
            "applies only to numeric group keys, whose equal values can print differently\n"
            "(1 and 1.0): it re-reads the stored key from a member row, as GROUP BY would\n"
            "return it. A text key matches no row there."
        ),
    ),
    Example(
        title="Common table expression",
        intro="A CTE that filters the rows an aggregate reads.",
        schema_sql=(
            "CREATE TABLE employees (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    department_id INTEGER NOT NULL,\n"
            "    salary INTEGER,\n"
            "    active INTEGER NOT NULL\n"
            ") STRICT;"
        ),
        name="department_headcount",
        select_sql=(
            "WITH eligible AS (\n"
            "    SELECT department_id, salary\n"
            "    FROM employees\n"
            "    WHERE active = 1 AND salary > 0\n"
            ")\n"
            "SELECT department_id, COUNT(*) AS paid_staff, MAX(salary) AS top_salary\n"
            "FROM eligible\n"
            "GROUP BY department_id"
        ),
        shown_triggers=("__matview_trg_department_headcount__employees_ai",),
        explanation=(
            "The CTE is inlined: its predicate becomes the trigger's `WHEN` condition and\n"
            "the view is maintained like a single-table GROUP BY."
        ),
    ),
    Example(
        title="Ordered aggregate",
        intro=(
            "STRING_AGG with an ORDER BY; `hire_date, id` makes the order total, so the\n"
            "result does not depend on the query plan."
        ),
        schema_sql=(
            "CREATE TABLE employees (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    department_id INTEGER NOT NULL,\n"
            "    employee_name TEXT NOT NULL,\n"
            "    hire_date TEXT NOT NULL\n"
            ") STRICT;"
        ),
        name="department_names",
        select_sql=(
            "SELECT department_id,\n"
            "       STRING_AGG(employee_name, ', ' ORDER BY hire_date, id) AS names\n"
            "FROM employees\n"
            "GROUP BY department_id"
        ),
        shown_triggers=("__matview_trg_department_names__employees_ai",),
        explanation=(
            "A string aggregate has no inverse, so each trigger deletes the affected\n"
            "department's row and recomputes only that department from the base table\n"
            "with the original aggregate."
        ),
    ),
    Example(
        title="Partitioned window functions",
        intro="Window functions whose PARTITION BY bounds the rows a change can affect.",
        schema_sql=(
            "CREATE TABLE scores (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    team TEXT NOT NULL,\n"
            "    score INTEGER NOT NULL\n"
            ") STRICT;"
        ),
        name="team_scores",
        select_sql=(
            "SELECT id, team, score,\n"
            "       ROW_NUMBER() OVER (PARTITION BY team ORDER BY score DESC, id) AS position,\n"
            "       SUM(score) OVER (\n"
            "           PARTITION BY team ORDER BY id\n"
            "           ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW\n"
            "       ) AS running_total\n"
            "FROM scores"
        ),
        shown_triggers=("__matview_trg_team_scores__scores_au",),
        explanation=(
            "A change can renumber every row of its team but no row of another team, so\n"
            "each trigger recomputes only the affected partitions with the original\n"
            "window query; an UPDATE that moves a row to another team recomputes both\n"
            "the old and the new team."
        ),
    ),
    Example(
        title="Global window function: full refresh",
        intro="A window without PARTITION BY.",
        schema_sql=(
            "CREATE TABLE events (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    happened_at TEXT NOT NULL\n"
            ") STRICT;"
        ),
        name="event_sequence",
        select_sql=(
            "SELECT id, happened_at,\n"
            "       ROW_NUMBER() OVER (ORDER BY happened_at, id) AS position\n"
            "FROM events"
        ),
        shown_triggers=("__matview_trg_event_sequence__events_ai",),
        explanation=(
            "One inserted event can shift the position of every later event, so no\n"
            "smaller scope is exact. The planner announces the fallback at registration\n"
            "(above), and every trigger replaces the stored result with the result of\n"
            "the original, unmodified query."
        ),
    ),
    Example(
        title="LEFT JOIN without aggregation: full refresh",
        intro=(
            "Not every shape has an incremental strategy yet. This one is maintained\n"
            "exactly by full refresh, and registration says so."
        ),
        schema_sql=(
            "CREATE TABLE customers (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    name TEXT NOT NULL\n"
            ") STRICT;\n"
            "CREATE TABLE orders (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    customer_id INTEGER,\n"
            "    amount INTEGER\n"
            ") STRICT;"
        ),
        name="customer_order_rows",
        select_sql=(
            "SELECT c.id AS customer_id, c.name, o.id AS order_id, o.amount\n"
            "FROM customers AS c\n"
            "LEFT JOIN orders AS o ON o.customer_id = c.id"
        ),
        shown_triggers=("__matview_trg_customer_order_rows__orders_ai",),
        explanation=(
            "The diagnostic states the strategy, its cost and what to change. Every\n"
            "trigger replaces the stored result with the result of the original query."
        ),
    ),
)


@lru_cache(maxsize=None)
def plan_for(example: Example) -> "ms.MaterializedViewPlan":
    """The plan of an example (cached: plans are read-only and several checks
    of the page and the tests use the same one)."""
    return ms.generate_materialized_view(
        example.schema_sql, example.view_sql, dialect="sqlite", engine_version=ENGINE_VERSION
    )


def maintenance_triggers(plan: "ms.MaterializedViewPlan") -> List[Tuple[str, str]]:
    """``(name, DDL)`` of every maintenance trigger, in creation order.

    ``plan.trigger_names`` lists the read-only guard triggers first and then
    the maintenance triggers, one name per entry of ``plan.trigger_ddls``.
    The SQLite test checks this alignment against ``sqlite_master``."""
    guards = len(plan.readonly_trigger_ddls)
    if len(plan.trigger_names) != guards + len(plan.trigger_ddls):
        raise AssertionError(f"{plan.view_spec.view_name}: trigger names and DDLs are not aligned")
    return list(zip(plan.trigger_names[guards:], plan.trigger_ddls))


# Layout of every SQL block on the page.  ``ms.layout_sql`` only changes
# whitespace (it verifies this itself, and the tests re-verify it against the
# parser), so the blocks are still the generator's output, token for token.
SQL_WIDTH = 88


def layout(sql: str) -> str:
    """The SQL as it is printed on the page."""
    return ms.layout_sql(sql, "sqlite", width=SQL_WIDTH)


def wrap_diagnostic(diag: object) -> List[str]:
    """A diagnostic wrapped at word boundaries; its words are unchanged."""
    return textwrap.wrap(str(diag), width=SQL_WIDTH - 2, break_long_words=False, break_on_hyphens=False)


def _fence(lang: str, body: str) -> str:
    if lang == "sql":
        body = layout(body)
    if "```" in body:
        raise AssertionError("generated SQL contains a Markdown fence")
    return f"```{lang}\n{body.strip()}\n```"


def render_example(index: int, example: Example) -> str:
    plan = plan_for(example)
    triggers = maintenance_triggers(plan)
    names = [name for name, _ in triggers]
    missing = [t for t in example.shown_triggers if t not in names]
    if missing:
        raise AssertionError(f"{example.name}: shown triggers {missing} were not generated; got {names}")
    parts: List[str] = [f"## {index}. {example.title}", "", example.intro.strip(), ""]
    parts += ["**Source tables**", "", _fence("sql", example.schema_sql), ""]
    parts += ["**View**", "", _fence("sql", example.view_sql), ""]
    parts += [f"**Selected strategy:** `{plan.strategy.value}`", ""]
    if plan.strategy_diagnostics:
        parts += ["Registration diagnostics (verbatim, only wrapped at word boundaries):", ""]
        for diag in plan.strategy_diagnostics:
            parts += [f"> {line}" for line in wrap_diagnostic(diag)] + [""]
    parts += [example.explanation.strip(), ""]
    if plan.reader_view_ddl:
        parts += ["**Generated reader view**", "", _fence("sql", plan.reader_view_ddl), ""]
    parts += ["Generated maintenance triggers:", ""] + [f"- `{n}`" for n in names] + [""]
    for name, ddl in triggers:
        if name in example.shown_triggers:
            parts += [f"**Generated trigger `{name}`**", "", _fence("sql", ddl), ""]
    return "\n".join(parts)


HEADER = """\
# SQL construct compilation showcase

<!-- Generated by scripts/sql_showcase.py; do not edit by hand.
     Regenerate with: python3 scripts/sql_showcase.py --write -->

This page shows, view by view, how `matview` maintains common SQL shapes. For
every example it prints the source tables, the view, the maintenance strategy
the planner selected, the registration diagnostics, the reader view that
replaces the original view, and the complete DDL of selected maintenance
triggers.

Everything under **Selected strategy**, **Registration diagnostics**,
**Generated reader view** and **Generated trigger** is real output of
`matview.generate_materialized_view(..., dialect="sqlite",
engine_version="{engine_version}")`, copied by
[`scripts/sql_showcase.py`](../scripts/sql_showcase.py). The SQL is only
re-flowed for reading (`matview.layout_sql`: one clause per line, four-space
indents, at most 88 columns); no token is added, removed or changed, and the
tests check that against the SQL parser. `test_sql_construct_showcase.py`
regenerates the page and fails if it differs from this file, and installs
every example, using the SQL exactly as printed here, on a live SQLite
database to check that the materialized view returns exactly the original
view's rows after a sequence of INSERT, UPDATE and DELETE statements.

The examples use SQLite because its row-level triggers are the most compact to
read. PostgreSQL, MySQL and MariaDB have their own trigger forms (PostgreSQL
uses statement-level triggers with transition tables), and the strategy chosen
for a shape, or whether it is accepted at all, can differ by engine and
version. To see the exact plan for your schema, engine and
version, inspect `plan.strategy`, `plan.strategy_diagnostics` and
`plan.trigger_ddls`, or print the install script with
`python3 matview_sync.py --schema schema.sql --view views.sql --dialect postgres`.
"""


def render() -> str:
    body = [HEADER.replace("{engine_version}", ENGINE_VERSION)]
    for index, example in enumerate(EXAMPLES, start=1):
        body.append(render_example(index, example))
    return "\n".join(body).rstrip("\n") + "\n"


def main(argv: Sequence[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="regenerate the page")
    mode.add_argument("--check", action="store_true", help="exit 1 if the page is stale")
    opts = ap.parse_args(argv)
    rendered = render()
    if opts.write:
        DOC_PATH.write_text(rendered, encoding="utf-8")
        return 0
    current = DOC_PATH.read_text(encoding="utf-8") if DOC_PATH.exists() else ""
    if current != rendered:
        print(f"{DOC_PATH.relative_to(ROOT)} is stale: run python3 scripts/sql_showcase.py --write", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

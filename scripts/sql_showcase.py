#!/usr/bin/env python3
"""Render the SQL construct showcase from real generator output.

The showcase is ``docs/sql-construct-showcase.md`` (an index) and one page per
view in ``docs/sql-showcase/``.  Each view page shows the view, then, for every
engine in ``ENGINES``, the strategy the planner selected, its registration
diagnostics and EVERY object the generator emits for the view
(``matview.generate_materialized_view``): the tables, indexes, reader view,
write-protection and maintenance triggers (and the functions they call) and the
population statements; then, in one collapsed group, every statement of the
opt-in ``incremental_backfill=True`` compilation (watermark-aware triggers,
chunked backfill) that the default compilation does not emit.  The objects are
taken from the plan as emitted, with no selection, and each one is a collapsed
``<details>`` block whose summary is
derived from the generated SQL itself (its tokens), never written by hand.
``matview.layout_sql`` only re-flows the whitespace of the blocks.

CI runs ``--check`` (a task of the ``sqlite`` job, and a step of the ``docs-only`` job); the unit tests in
``test_sql_construct_showcase.py`` verify the page structure against the
generator's own statement list and install every SQLite example on a live
database to check the materialized view against the original view.

Usage::

    python3 scripts/sql_showcase.py --write   # regenerate the pages
    python3 scripts/sql_showcase.py --check   # exit 1 if a page is stale
"""

from __future__ import annotations

import argparse
import html
import sqlite3
import sys
import textwrap
import warnings
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import matview as ms  # noqa: E402

DOCS_DIR = ROOT / "docs"
INDEX_PAGE = "sql-construct-showcase.md"
PAGES_SUBDIR = "sql-showcase"
REGENERATE_COMMAND = "python3 scripts/sql_showcase.py --write"

# The name of the catalog table the manager creates once per database.
CATALOG_TABLE = f"{ms.DEFAULT_OBJECT_PREFIX}catalog"


@dataclass(frozen=True)
class Engine:
    """One target engine; the pages are rendered for these pinned versions so
    that the output does not depend on any installed database library."""

    slug: str  # the dialect name given to the generator
    label: str
    engine_version: str
    # Limitations the generator refuses unless they are accepted explicitly.
    accepted_limitations: Tuple[str, ...] = ()

    @property
    def dialect(self) -> "ms.Dialect":
        return ms.Dialect.MYSQL if self.slug == "mariadb" else ms.Dialect(self.slug)


SQLITE = Engine("sqlite", "SQLite 3.45", "sqlite:3.45")
_MYSQL_LIMITS = ("MYSQL_NO_TRUNCATE_TRIGGER",)
ENGINES: Tuple[Engine, ...] = (
    SQLITE,
    Engine("postgres", "PostgreSQL 18", "postgres:18"),
    Engine("mysql", "MySQL 8.4", "mysql:8.4", _MYSQL_LIMITS),
    Engine("mariadb", "MariaDB 11.8", "mariadb:11.8", _MYSQL_LIMITS),
)


@dataclass(frozen=True)
class EngineSource:
    """The source tables, their indexes and the view's SELECT as one engine
    gets them, for a view whose SQL cannot be written once for every engine
    (a time bucket depends on the engine's date functions and types)."""

    slug: str
    tables: Tuple[str, ...]
    select_sql: str
    indexes: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Example:
    """One showcased view.

    ``tables`` are the ``CREATE TABLE`` statements (no terminator) of the
    source tables, written in the portable subset every engine accepts; SQLite
    declares them ``STRICT``.  ``indexes`` are ``CREATE INDEX`` statements of
    the source tables.  The view is ``CREATE VIEW <name> AS <select_sql>;``.
    ``engine_sources`` replaces the tables, indexes and SELECT for the engines
    it names; the other engines (and SQLite always) use the fields above.
    ``notes`` are the short prose notes printed after the view.
    ``explanation`` describes what the SQLite output does; keep it to
    statements that can be checked against the generated SQL printed on the
    page."""

    title: str
    intro: str
    tables: Tuple[str, ...]
    name: str
    select_sql: str
    explanation: str
    indexes: Tuple[str, ...] = ()
    engine_sources: Tuple[EngineSource, ...] = ()
    notes: Tuple[str, ...] = ()

    def source(self, engine: Engine) -> EngineSource:
        for override in self.engine_sources:
            if override.slug == engine.slug:
                return override
        return EngineSource(engine.slug, self.tables, self.select_sql, self.indexes)

    def schema_sql(self, engine: Engine) -> str:
        source = self.source(engine)
        suffix = " STRICT" if engine.slug == SQLITE.slug else ""
        return "\n".join([*(f"{table}{suffix};" for table in source.tables), *(f"{index};" for index in source.indexes)])

    def select_sql_for(self, engine: Engine) -> str:
        return self.source(engine).select_sql

    def view_sql_for(self, engine: Engine) -> str:
        return f"CREATE VIEW {self.name} AS\n{self.select_sql_for(engine)};"

    @property
    def view_sql(self) -> str:
        return self.view_sql_for(SQLITE)

    def page_path(self, index: int) -> str:
        return f"{PAGES_SUBDIR}/{index:02d}-{self.name}.md"


# --- event counting: one view per interval over one page_views table ---------

# The start of each interval, per engine.  Every expression depends on nothing
# but the stored value (not on a session time zone or any other setting), so
# the stored counters equal what the live view returns when read from any
# session.  SQLite stores Unix seconds in an INTEGER; PostgreSQL uses
# ``timestamp`` (without time zone); MySQL and MariaDB use ``DATETIME(6)``,
# where DATE_FORMAT truncates the fraction and CAST turns the text back into a
# DATETIME (CAST(viewed_at AS DATETIME) would round instead).
EVENT_INTERVALS: Tuple[str, ...] = ("second", "minute", "hour", "day")
_SECONDS_PER_INTERVAL = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}
_MYSQL_BUCKET_FORMAT = {
    "second": "%Y-%m-%d %H:%i:%s",
    "minute": "%Y-%m-%d %H:%i:00",
    "hour": "%Y-%m-%d %H:00:00",
}


def event_bucket_sql(unit: str, slug: str) -> str:
    """The expression that gives the start of the ``unit`` interval containing
    ``viewed_at`` on the engine ``slug``."""
    if slug == "sqlite":
        seconds = _SECONDS_PER_INTERVAL[unit]
        return "viewed_at" if seconds == 1 else f"viewed_at / {seconds} * {seconds}"
    if slug == "postgres":
        return f"date_trunc('{unit}', viewed_at)"
    if unit == "day":
        return "DATE(viewed_at)"
    return f"CAST(DATE_FORMAT(viewed_at, '{_MYSQL_BUCKET_FORMAT[unit]}') AS DATETIME)"


def _event_select(unit: str, slug: str) -> str:
    return f"SELECT page, {event_bucket_sql(unit, slug)} AS bucket, COUNT(*) AS views\nFROM page_views\nGROUP BY page, bucket"


_PAGE_VIEWS_SQLITE = (
    "CREATE TABLE page_views (\n"
    "    id INTEGER PRIMARY KEY,\n"
    "    page TEXT NOT NULL,\n"
    "    viewed_at INTEGER NOT NULL,\n"
    "    user_id INTEGER\n"
    ")"
)
_PAGE_VIEWS_POSTGRES = (
    "CREATE TABLE page_views (\n"
    "    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,\n"
    "    page text NOT NULL,\n"
    "    viewed_at timestamp(6) NOT NULL,\n"
    "    user_id integer\n"
    ")"
)


def _page_views_mysql(collation: str) -> str:
    return (
        "CREATE TABLE page_views (\n"
        "    id BIGINT AUTO_INCREMENT PRIMARY KEY,\n"
        f"    page VARCHAR(255) CHARACTER SET utf8mb4 COLLATE {collation} NOT NULL,\n"
        "    viewed_at DATETIME(6) NOT NULL,\n"
        "    user_id INT\n"
        ")"
    )


def _event_explanation(unit: str) -> str:
    """What the SQLite triggers of the ``unit`` view do.  The per-second view's
    bucket is the stored column itself, so its store table and its re-read
    differ from those of the computed buckets."""
    insert = "An INSERT upserts the counter of its (page, bucket) group (`views = views + 1`);\n"
    if unit == "second":
        return insert + (
            "the store table is keyed by (page, bucket). A DELETE decrements the counter and\n"
            "deletes it when it is no longer positive. The last UPDATE, which re-reads the\n"
            "stored `bucket` from a remaining event, runs only when `OLD.viewed_at` is the\n"
            "smallest 64-bit integer, so in practice no base row is read. An UPDATE that changes\n"
            "the page or the time decrements the old group, upserts the new one and deletes the\n"
            "old one when it is empty; no row of any other group is touched."
        )
    return insert + (
        "`__mv_pk` is the quoted page and bucket. A DELETE decrements the counter, deletes\n"
        "it when it is no longer positive, and re-reads the stored `bucket` from one\n"
        "remaining event of the group (the last UPDATE, a `LIMIT 1` lookup in\n"
        "`page_views`). Of the `(page, viewed_at)` index that lookup can use only `page`,\n"
        "because the bucket expression is not the indexed column: it walks the page's\n"
        "events until one falls in the bucket. An UPDATE that changes the page or the time\n"
        "decrements the old group, upserts the new one, deletes the old one when it is empty\n"
        "and re-reads the old group the same way; no row of any other group is touched."
    )


EVENT_COUNTING_NOTES: Tuple[str, ...] = (
    "Four views over one `page_views` table count the views of each page per second, minute, hour and "
    "day; `bucket` is the start of the interval. Only that expression depends on the engine, and each "
    "one is chosen so that its result depends on nothing but the stored value, never on a session "
    "time zone or setting.",
    "SQLite: store the time as Unix seconds in an `INTEGER` (UTC), so a bucket is integer arithmetic "
    "(division truncates toward zero, so a time before 1970 lands in the bucket above it; the live "
    "view computes the same). Create the "
    "`(page, viewed_at)` index: in the minute, hour and day views a delete or a move re-reads one event of "
    "the group, and the index limits that read to the events of the page (the per-second view does not "
    "re-read in practice). Deleting about 20,000 of 60,000 events under the four views took 0.3 to 1.4 s "
    "with the index and 8 to 28 s without it (two one-off measurements on different data). ISO-8601 text works with `strftime(..., "
    "viewed_at || ' ')`; the appended space keeps a stored `'now'`, `'subsec'` or `'subsecond'` from "
    "reading the clock, and without it the view is refused (`SQLITE_DATA_DEPENDENT_CLOCK`).",
    "PostgreSQL: use `timestamp` (without time zone) and `date_trunc`. For a `timestamptz` column "
    "the two-argument `date_trunc` depends on the session `TimeZone` and is refused; pass the zone "
    "as the third argument, `date_trunc('hour', viewed_at, 'UTC')`. Maintenance runs once per "
    "statement and reads no base rows, so no index is needed.",
    "MySQL and MariaDB: use `DATETIME(6)`, never `TIMESTAMP` (converted with the session `time_zone` "
    "on every read and write; not refused yet, see `TODO.md`). `DATE_FORMAT` truncates the fraction "
    "and `CAST(... AS DATETIME)` turns its text back into a `DATETIME` in the second, minute and hour "
    "views; the day view uses `DATE()`, so its bucket is a `DATE`. Declare `page` with a binary "
    "collation (URL paths are case-sensitive): under a case-insensitive one `/Home` and `/home` are "
    "one group with no fixed spelling and every delete or move re-reads that group's base rows. "
    "On MySQL, a zero date (`0000-00-00`) that the plain table accepts under a lenient `sql_mode` "
    "(for example `''`) fails with `ERROR 1292` once these views are registered (tracked in `TODO.md`; "
    "MariaDB 11.8 accepts it).",
    "Costs (measured once on one machine; orders of magnitude, not guarantees): a counter row is "
    "locked until its transaction ends, so transactions that insert events of the same page in the "
    "same interval wait for each other (a per-day counter is one hot row per page and day; keep such "
    "transactions short). A view stores one row per (page, bucket) with at least one event, so the "
    "per-second view is about as large as `page_views` when events are spread thinly and the day "
    "view is tiny: keep a per-second view only if you read it.",
)


def _event_counting_examples() -> Tuple[Example, ...]:
    examples = []
    for unit in EVENT_INTERVALS:
        examples.append(
            Example(
                title=f"Event counting per {unit}",
                intro=(
                    f"Page views counted per page per {unit} (event counting). The same view is\n"
                    "defined per second, minute, hour and day over one `page_views` table."
                ),
                tables=(_PAGE_VIEWS_SQLITE,),
                indexes=("CREATE INDEX page_views_page_viewed_at ON page_views (page, viewed_at)",),
                name=f"views_per_{unit}",
                select_sql=_event_select(unit, "sqlite"),
                explanation=_event_explanation(unit),
                engine_sources=(
                    EngineSource("postgres", (_PAGE_VIEWS_POSTGRES,), _event_select(unit, "postgres")),
                    EngineSource("mysql", (_page_views_mysql("utf8mb4_0900_bin"),), _event_select(unit, "mysql")),
                    EngineSource("mariadb", (_page_views_mysql("utf8mb4_nopad_bin"),), _event_select(unit, "mariadb")),
                ),
                notes=EVENT_COUNTING_NOTES,
            )
        )
    return tuple(examples)


EXAMPLES: Tuple[Example, ...] = (
    Example(
        title="Keyed projection, expressions and filtering",
        intro="A filtered projection over a table with a primary key.",
        tables=(
            "CREATE TABLE customers (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    name TEXT NOT NULL,\n"
            "    region TEXT,\n"
            "    active INTEGER NOT NULL,\n"
            "    deleted_at TEXT\n"
            ")",
        ),
        name="active_customer_labels",
        select_sql=(
            "SELECT id,\n"
            "       UPPER(name) AS display_name,\n"
            "       COALESCE(region, 'unknown') AS region\n"
            "FROM customers\n"
            "WHERE active = 1 AND deleted_at IS NULL"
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
        tables=(
            "CREATE TABLE readings (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    sensor TEXT NOT NULL,\n"
            "    value INTEGER\n"
            ")",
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
        tables=(
            "CREATE TABLE orders (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    customer_id INTEGER NOT NULL,\n"
            "    status TEXT NOT NULL,\n"
            "    currency TEXT NOT NULL,\n"
            "    cancelled_at TEXT\n"
            ")",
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
        tables=(
            "CREATE TABLE payments (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    account TEXT NOT NULL,\n"
            "    amount INTEGER\n"
            ")",
        ),
        name="account_totals",
        select_sql=(
            "SELECT account,\n"
            "       COUNT(*) AS payments,\n"
            "       SUM(amount) AS total\n"
            "FROM payments\n"
            "GROUP BY account"
        ),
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
        tables=(
            "CREATE TABLE products (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    category TEXT NOT NULL\n"
            ")",
            "CREATE TABLE sales (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    product_id INTEGER NOT NULL,\n"
            "    quantity INTEGER NOT NULL\n"
            ")",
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
        tables=(
            "CREATE TABLE customers (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    name TEXT NOT NULL\n"
            ")",
            "CREATE TABLE orders (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    customer_id INTEGER,\n"
            "    amount INTEGER\n"
            ")",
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
        tables=(
            "CREATE TABLE current_customers (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    email TEXT\n"
            ")",
            "CREATE TABLE archived_customers (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    email TEXT\n"
            ")",
        ),
        name="all_customer_emails",
        select_sql=(
            "SELECT email FROM current_customers\n"
            "UNION\n"
            "SELECT email FROM archived_customers"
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
        tables=(
            "CREATE TABLE web_events (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    event_day TEXT NOT NULL\n"
            ")",
            "CREATE TABLE mobile_events (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    event_day TEXT NOT NULL\n"
            ")",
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
        explanation=(
            "Each branch table gets its own triggers. A changed row is projected through\n"
            "its branch and added to or subtracted from its group, and a group whose\n"
            "count reaches zero is deleted; equal rows in the two branches stay separate\n"
            "contributions because UNION ALL keeps them. The last UPDATE of the DELETE\n"
            "trigger applies only to numeric group keys: it re-reads the stored key from a\n"
            "remaining row, as GROUP BY would return it."
        ),
    ),
    Example(
        title="Common table expression",
        intro="A CTE that filters the rows an aggregate reads.",
        tables=(
            "CREATE TABLE employees (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    department_id INTEGER NOT NULL,\n"
            "    salary INTEGER,\n"
            "    active INTEGER NOT NULL\n"
            ")",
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
        tables=(
            "CREATE TABLE employees (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    department_id INTEGER NOT NULL,\n"
            "    employee_name TEXT NOT NULL,\n"
            "    hire_date TEXT NOT NULL\n"
            ")",
        ),
        name="department_names",
        select_sql=(
            "SELECT department_id,\n"
            "       STRING_AGG(employee_name, ', ' ORDER BY hire_date, id) AS names\n"
            "FROM employees\n"
            "GROUP BY department_id"
        ),
        explanation=(
            "A string aggregate has no inverse, so each trigger deletes the affected\n"
            "department's row and recomputes only that department from the base table\n"
            "with the original aggregate."
        ),
    ),
    Example(
        title="Partitioned window functions",
        intro="Window functions whose PARTITION BY bounds the rows a change can affect.",
        tables=(
            "CREATE TABLE scores (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    team TEXT NOT NULL,\n"
            "    score INTEGER NOT NULL\n"
            ")",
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
        tables=(
            "CREATE TABLE events (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    happened_at TEXT NOT NULL\n"
            ")",
        ),
        name="event_sequence",
        select_sql=(
            "SELECT id, happened_at,\n"
            "       ROW_NUMBER() OVER (ORDER BY happened_at, id) AS position\n"
            "FROM events"
        ),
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
        tables=(
            "CREATE TABLE customers (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    name TEXT NOT NULL\n"
            ")",
            "CREATE TABLE orders (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    customer_id INTEGER,\n"
            "    amount INTEGER\n"
            ")",
        ),
        name="customer_order_rows",
        select_sql=(
            "SELECT c.id AS customer_id, c.name, o.id AS order_id, o.amount\n"
            "FROM customers AS c\n"
            "LEFT JOIN orders AS o ON o.customer_id = c.id"
        ),
        explanation=(
            "The diagnostic states the strategy, its cost and what to change. Every\n"
            "trigger replaces the stored result with the result of the original query."
        ),
    ),
    *_event_counting_examples(),
)


@dataclass(frozen=True)
class Compiled:
    """What the generator did for one example on one engine: a plan, or the
    message of its refusal (a refused view emits no objects)."""

    plan: Optional["ms.MaterializedViewPlan"]
    refusal: str = ""


@lru_cache(maxsize=None)
def compile_example(example: Example, engine: Engine, incremental_backfill: bool = False) -> Compiled:
    """The generator's output for the example, compiled as the manager compiles
    it at registration (PostgreSQL maintenance reads the catalog table).  With
    ``incremental_backfill`` it is the opt-in compilation whose triggers are
    watermark-aware, given the catalog table the manager passes for its watermark."""
    with warnings.catch_warnings():
        # The diagnostics are rendered on the page; the warning copies are noise.
        warnings.simplefilter("ignore")
        try:
            plan = ms.generate_materialized_view(
                example.schema_sql(engine),
                example.view_sql_for(engine),
                dialect=engine.slug,
                engine_version=engine.engine_version,
                accept_limitations=engine.accepted_limitations,
                repair_fence_catalog_table=CATALOG_TABLE if engine.dialect == ms.Dialect.POSTGRES else None,
                incremental_backfill=incremental_backfill,
                watermark_catalog_table=CATALOG_TABLE if incremental_backfill else None,
            )
        except (ms.UnsupportedMaterializedViewError, ms.EngineLimitationError) as exc:
            return Compiled(None, str(exc))
    return Compiled(plan)


@dataclass(frozen=True)
class GeneratedObject:
    """One statement of the generator's output and the plan field it came from."""

    section: str
    sql: str


def generated_objects(plan: "ms.MaterializedViewPlan") -> List[GeneratedObject]:
    """Every statement the plan emits, in installation order: the population is
    the single-shot one, or, for a plan compiled with ``incremental_backfill``,
    the chunked backfill.  There is no selection: a statement the plan holds is
    a statement the page shows."""
    if plan.sub_plans:
        raise AssertionError(f"{plan.view_spec.view_name}: a multi-view plan is not showcased")
    out = [GeneratedObject("auxiliary table", sql) for sql in plan.auxiliary_table_ddls]
    out.append(GeneratedObject("backing table", plan.backing_table_ddl))
    out += [GeneratedObject("index", sql) for sql in plan.index_ddls]
    if plan.reader_view_ddl:
        out.append(GeneratedObject("reader view", plan.reader_view_ddl))
    out += [GeneratedObject("write protection", sql) for sql in plan.readonly_trigger_ddls]
    out += [GeneratedObject("maintenance", sql) for sql in plan.trigger_ddls]
    population = "incremental backfill" if plan.incremental_backfill else "initial population"
    out += [GeneratedObject(population, sql) for sql in plan.get_populate_statements(incremental_backfill=plan.incremental_backfill)]
    return out


def emitted_statements(plan: "ms.MaterializedViewPlan") -> List[str]:
    """The statements of the plan as the generator lists them itself
    (``all_statements``: the installation script).  ``generated_objects`` reads
    the plan's fields instead; the page is only written when the two agree, so
    neither can silently lose a statement."""
    return plan.all_statements()


def variant_objects(default: Sequence[GeneratedObject], variant: Sequence[GeneratedObject]) -> List[GeneratedObject]:
    """The objects of the ``incremental_backfill`` compilation that the default
    compilation does not emit (as a multiset of statements, so that a statement
    emitted twice by one and once by the other still shows once).  The rest of
    the variant is shown by the default objects."""
    shared = Counter(o.sql for o in default)
    differing: List[GeneratedObject] = []
    for obj in variant:
        if shared[obj.sql] > 0:
            shared[obj.sql] -= 1
        else:
            differing.append(obj)
    return differing


class ShowcaseError(Exception):
    """The showcase cannot be rendered faithfully."""


def checked_objects(plan: "ms.MaterializedViewPlan", view_name: str, engine: Engine) -> List[GeneratedObject]:
    """``generated_objects`` after checking that it holds every statement the
    generator emits (and nothing else), in the same order."""
    objects = generated_objects(plan)
    if [o.sql for o in objects] != emitted_statements(plan):
        wanted = Counter(emitted_statements(plan))
        got = Counter(o.sql for o in objects)
        raise ShowcaseError(
            f"{view_name} on {engine.label}: the page would hold {sum(got.values())} of the "
            f"{sum(wanted.values())} statements the generator emits "
            f"({sum((wanted - got).values())} missing, {sum((got - wanted).values())} not generated)"
        )
    return objects


# --- describing a statement from its tokens --------------------------------

_CREATE_KINDS = frozenset({"TABLE", "INDEX", "VIEW", "TRIGGER", "FUNCTION", "PROCEDURE"})
# Statements that name a table right after these keywords.
_NAME_AFTER: Mapping[str, Tuple[str, ...]] = {
    "INSERT": ("INTO",),
    "REPLACE": ("INTO",),
    "DELETE": ("FROM",),
    "UPDATE": (),
    "CALL": (),
    "ALTER": ("TABLE",),
}
_HEADER_END = frozenset({"WHEN", "BEGIN", "EXECUTE"})
_MAX_DETAIL_TOKENS = 8


def _join(tokens: Sequence["ms.SQLToken"]) -> str:
    out = ""
    for tok in tokens:
        glue = not out or tok.text in (",", ".", ")") or out[-1] in "(."
        out += tok.text if glue else " " + tok.text
    return out


def _qualified_name(tokens: Sequence["ms.SQLToken"], i: int) -> Tuple[str, int]:
    """The possibly schema-qualified name starting at ``i`` and the index after it."""
    if i >= len(tokens) or tokens[i].kind not in (ms.SQLTokenType.IDENT, ms.SQLTokenType.QUOTED_IDENT):
        return "", i
    parts = [tokens[i].unquoted]
    i += 1
    while i + 1 < len(tokens) and tokens[i].text == ".":
        parts.append(tokens[i + 1].unquoted)
        i += 2
    return ".".join(parts), i


_DML_VERBS = frozenset({"INSERT", "REPLACE", "UPDATE", "DELETE", "SELECT"})


def _statement_tokens(sql: str, dialect: "ms.Dialect") -> List["ms.SQLToken"]:
    toks = [t for t in ms.tokenize_sql(sql, dialect) if t.kind is not ms.SQLTokenType.WHITESPACE and t.text != ";"]
    if toks and toks[0].text.upper() == "CALL":
        # sqlglot lexes the rest of a CALL as one command string: read it again.
        rest = ms.tokenize_sql(sql[toks[0].end :], dialect)
        toks = toks[:1] + [t for t in rest if t.kind is not ms.SQLTokenType.WHITESPACE and t.text != ";"]
    return toks


def _main_statement_start(toks: Sequence["ms.SQLToken"]) -> int:
    """Where the statement a ``WITH`` clause belongs to starts: the first DML
    keyword outside every parenthesis (0 when the statement has no ``WITH``)."""
    if toks[0].text.upper() != "WITH":
        return 0
    depth = 0
    for k, tok in enumerate(toks):
        if tok.text == "(":
            depth += 1
        elif tok.text == ")":
            depth -= 1
        elif depth == 0 and tok.kind is ms.SQLTokenType.IDENT and tok.text.upper() in _DML_VERBS:
            return k
    return 0


@lru_cache(maxsize=None)
def describe(sql: str, dialect: "ms.Dialect") -> Tuple[str, str, str]:
    """``(verb, object name, detail)`` of one generated statement, read from its
    tokens: ``CREATE TRIGGER``, the trigger's name and its timing, event, table
    and level; ``CREATE FUNCTION`` and its name; ``INSERT INTO`` a table; and so
    on.  The name and the detail are empty when the statement has none."""
    all_toks = _statement_tokens(sql, dialect)
    if not all_toks:
        return "", "", ""
    start = _main_statement_start(all_toks)
    toks = all_toks[start:]
    prefix = "WITH ... " if start else ""
    words = [t.text.upper() if t.kind is ms.SQLTokenType.IDENT else "" for t in toks]
    if words[0] == "CREATE":
        i = next((k for k, w in enumerate(words) if w in _CREATE_KINDS), None)
        if i is None:
            return "CREATE", "", ""
        verb = f"CREATE {words[i]}"
        name, after = _qualified_name(toks, _skip_if_exists(words, i + 1))
        return verb, name, _trigger_detail(toks, words, after) if verb == "CREATE TRIGGER" else ""
    if words[0] == "DROP" and len(toks) > 1:
        name, _ = _qualified_name(toks, _skip_if_exists(words, 2))
        return f"DROP {words[1]}", name, ""
    keywords = 2 if len(words) > 1 and words[1] in _NAME_AFTER.get(words[0], ()) else 1
    verb = prefix + (" ".join(words[:keywords]) if words[0] else toks[0].text)
    if words[0] not in _NAME_AFTER:
        return verb, "", ""
    name, after = _qualified_name(toks, keywords)
    detail = ""
    if words[0] == "ALTER":  # e.g. ENABLE ALWAYS TRIGGER <name>
        detail = _join(toks[after : after + _MAX_DETAIL_TOKENS]) + (" ..." if len(toks) > after + _MAX_DETAIL_TOKENS else "")
    return verb, name, detail


def _skip_if_exists(words: Sequence[str], i: int) -> int:
    while i < len(words) and words[i] in ("IF", "NOT", "EXISTS"):
        i += 1
    return i


def _trigger_detail(toks: Sequence["ms.SQLToken"], words: Sequence[str], i: int) -> str:
    """``AFTER INSERT ON table FOR EACH ROW`` of a trigger whose name ends before ``i``."""
    head: List["ms.SQLToken"] = []
    while i < len(toks) and words[i] != "ON":
        head.append(toks[i])
        i += 1
    table, i = _qualified_name(toks, i + 1)
    level = ""
    while i < len(toks) and words[i] not in _HEADER_END:
        if words[i] == "FOR" and words[i + 1 : i + 2] == ["EACH"] and i + 2 < len(toks):
            level = f" FOR EACH {words[i + 2]}"
            break
        i += 1
    return f"{_join(head)} ON {table}{level}"


# --- rendering -------------------------------------------------------------

# Layout of every SQL block on the page.  ``ms.layout_sql`` only changes
# whitespace (it verifies this itself, and the tests re-verify it), so the
# blocks are still the generator's output, token for token.
SQL_WIDTH = 88


@lru_cache(maxsize=None)
def layout(sql: str, engine: Engine) -> str:
    """The SQL as it is printed on the page."""
    try:
        return ms.layout_sql(sql, engine.dialect, width=SQL_WIDTH)
    except ms.SqlLayoutError:
        return sql  # text the layout declines to re-flow is printed as generated


def _fence(sql: str, engine: Engine) -> str:
    body = layout(sql, engine).strip()
    if "```" in body:
        raise AssertionError("generated SQL contains a Markdown fence")
    return f"```sql\n{body}\n```"


def _code(text: str) -> str:
    return f"<code>{html.escape(text, quote=False)}</code>"


def object_summary(obj: GeneratedObject, engine: Engine, view_name: str) -> str:
    """The text of an object's ``<summary>``: what the statement creates, and
    for a trigger its timing, event, table and level, and which view it serves."""
    verb, name, detail = describe(obj.sql, engine.dialect)
    text = f"{html.escape(obj.section, quote=False)}: {html.escape(verb, quote=False)}"
    if name:
        text += f" {_code(name)}"
    if detail:
        text += f" {html.escape(detail, quote=False)}"
    purpose = {"maintenance": "maintains", "write protection": "rejects writes to"}.get(obj.section)
    if purpose:
        text += f" ({purpose} {_code(view_name)})"
    return text


def render_object(obj: GeneratedObject, engine: Engine, view_name: str) -> str:
    # The reader view is what users query, so it is the one block left open.
    opened = " open" if obj.section == "reader view" else ""
    summary = object_summary(obj, engine, view_name)
    return f"<details{opened}>\n<summary>{summary}</summary>\n\n{_fence(obj.sql, engine)}\n\n</details>\n"


def _wrap(text: str) -> List[str]:
    """``text`` wrapped at word boundaries; its words are unchanged."""
    return textwrap.wrap(text, width=SQL_WIDTH - 2, break_long_words=False, break_on_hyphens=False)


def _quote(text: str) -> List[str]:
    return [f"> {line}" for line in _wrap(text)] + [""]


def render_engine_section(example: Example, engine: Engine) -> List[str]:
    parts = [f"## {engine.label}", ""]
    compiled = compile_example(example, engine)
    plan = compiled.plan
    if plan is None:
        parts += ["**Refused:** the generator rejects this view on this engine and emits no objects.", ""]
        for line in compiled.refusal.splitlines():
            parts += _quote(line) if line.strip() else []
        return parts
    parts += [f"**Selected strategy:** `{plan.strategy.value}`", ""]
    if plan.strategy_diagnostics:
        parts += ["Registration diagnostics (verbatim, only wrapped at word boundaries):", ""]
        for diag in plan.strategy_diagnostics:
            parts += _quote(str(diag))
    if plan.limitations:
        parts += ["Accepted limitations (the generator refuses the view unless they are accepted):", ""]
        for limitation in plan.limitations:
            parts += _quote(f"[{limitation.code}] {limitation.description}")
    if engine.slug == SQLITE.slug:
        parts += [example.explanation.strip(), ""]
        parts += render_sqlite_session_setup()
    objects = checked_objects(plan, example.name, engine)
    verbs = Counter(describe(obj.sql, engine.dialect)[0] for obj in objects)
    inventory = ", ".join(f"{count} {verb}" for verb, count in verbs.items())
    parts += [f"**Generated objects:** {len(objects)}", "", *_wrap(f"{inventory}. Open a block to read its SQL."), ""]
    parts += [render_object(obj, engine, plan.view_name) for obj in objects]
    parts += render_variant_group(example, engine, plan, objects)
    return parts


def render_sqlite_session_setup() -> List[str]:
    """The one setting the generated SQLite triggers rely on, as the manager
    executes it (``MaterializedViewManager.SQLITE_WRITER_PRAGMA``)."""
    text = (
        "**Session setup:** every SQLite connection that writes a source table must run the statement below. "
        "The write-protection triggers refuse an `INSERT` or `UPDATE` from a connection that has not, and "
        "without it `REPLACE` would skip the `DELETE` maintenance triggers. "
        "`MaterializedViewManager.configure_sqlite_connection` runs and verifies it."
    )
    return [*_wrap(text), "", _fence(ms.MaterializedViewManager.SQLITE_WRITER_PRAGMA, SQLITE), ""]


VARIANT_SUMMARY_LEAD = "incremental_backfill=True variant"


def render_variant_group(example: Example, engine: Engine, plan: "ms.MaterializedViewPlan", default: Sequence[GeneratedObject]) -> List[str]:
    """The statements of the opt-in ``incremental_backfill=True`` compilation
    that the default compilation does not emit, in one collapsed group."""
    compiled = compile_example(example, engine, incremental_backfill=True)
    if compiled.plan is None:
        refusal = [quoted for line in compiled.refusal.splitlines() if line.strip() for quoted in _quote(line)]
        return _variant_details(f"{VARIANT_SUMMARY_LEAD}: refused", ["The generator rejects this compilation and emits no objects.", "", *refusal])
    variant = checked_objects(compiled.plan, example.name, engine)
    differing = variant_objects(default, variant)
    count = {0: "no statement differs", 1: "1 statement differs"}.get(len(differing), f"{len(differing)} statements differ")
    summary = f"{VARIANT_SUMMARY_LEAD}: {count} from the default compilation"
    body = _wrap(
        f"Compiled with `incremental_backfill=True` and the catalog table the manager passes for its watermark. "
        f"Selected strategy: `{compiled.plan.strategy.value}`. Every statement this compilation emits that the "
        f"default compilation above does not is listed here ({len(variant) - len(differing)} others are identical "
        f"and are not repeated)."
    )
    body += [""]
    for obj in differing:
        body += render_object(obj, engine, compiled.plan.view_name).split("\n")
    return _variant_details(summary, body)


def _variant_details(summary: str, body: Sequence[str]) -> List[str]:
    return ["<details>", f"<summary>{summary}</summary>", "", *body, "</details>", ""]


def source_table_blocks(example: Example) -> List[str]:
    """One ``Source tables`` block per distinct schema text, labelled with the
    engines it was given to."""
    by_text: Dict[str, List[str]] = {}
    for engine in ENGINES:
        by_text.setdefault(example.schema_sql(engine), []).append(engine.label)
    parts: List[str] = []
    for text, labels in by_text.items():
        parts += [f"**Source tables ({', '.join(labels)})**", "", _fence(text, SQLITE), ""]
    return parts


def view_blocks(example: Example) -> List[str]:
    """The view: one ``View`` block when every engine gets the same text, else
    one block per distinct text, labelled with the engines it was given to."""
    by_text: Dict[str, List[str]] = {}
    for engine in ENGINES:
        by_text.setdefault(example.view_sql_for(engine), []).append(engine.label)
    parts: List[str] = []
    for text, labels in by_text.items():
        heading = "**View**" if len(by_text) == 1 else f"**View ({', '.join(labels)})**"
        parts += [heading, "", _fence(text, SQLITE), ""]
    return parts


def render_notes(example: Example) -> List[str]:
    """The example's notes as one bullet each, wrapped at word boundaries."""
    if not example.notes:
        return []
    parts = ["**Notes**", ""]
    for note in example.notes:
        parts += textwrap.wrap(note, width=SQL_WIDTH - 2, initial_indent="- ", subsequent_indent="  ", break_long_words=False, break_on_hyphens=False)
    return [*parts, ""]


PAGE_BANNER = f"""\
<!-- Generated by scripts/sql_showcase.py; do not edit by hand.
     Regenerate with: {REGENERATE_COMMAND} -->
"""


def render_example_page(index: int, example: Example) -> str:
    parts = [PAGE_BANNER, f"[Index of the showcase](../{INDEX_PAGE})", ""]
    parts += [f"# {index}. {example.title}", "", example.intro.strip(), ""]
    parts += source_table_blocks(example)
    parts += view_blocks(example)
    parts += render_notes(example)
    for engine in ENGINES:
        parts += render_engine_section(example, engine)
    return "\n".join(parts).rstrip("\n") + "\n"


@lru_cache(maxsize=None)
def catalog_table_ddl() -> str:
    """The shared catalog table, as an engine reports it after a registration:
    it is the one object a registration creates that no plan holds, and it is
    created by the same statement on every engine (here read back from SQLite)."""
    conn = sqlite3.connect(":memory:")
    try:
        example = EXAMPLES[0]
        conn.executescript(example.schema_sql(SQLITE))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ms.install_materialized_view_sqlite(conn, example.view_sql)
        row = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (CATALOG_TABLE,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise AssertionError(f"registration did not create {CATALOG_TABLE}")
    return f"{row[0]};"


INDEX_HEADER = f"""\
# SQL construct compilation showcase

<!-- Generated by scripts/sql_showcase.py; do not edit by hand.
     Regenerate with: {REGENERATE_COMMAND} -->

This showcase shows, view by view and engine by engine, how `matview` maintains
common SQL shapes. Each view has its own page with the source tables, the view,
and for SQLite, PostgreSQL, MySQL and MariaDB: the maintenance strategy the
planner selected, the registration diagnostics and **every object the generator
emits** for the view. Objects are collapsed: each `<details>` summary names the
object (and for a trigger its timing, event, table and level), and the block
holds its complete SQL. A page can be long; the views, strategies and
diagnostics stay visible and the SQL stays folded until you open it.

Most views are written once for every engine. The event-counting examples (one view
per second, minute, hour and day over a `page_views` table) are not: the expression
that gives the start of an interval depends on the engine's date types and functions,
so their pages show one view per engine, with short notes on why and on what the
views cost.

Everything under **Selected strategy**, **Registration diagnostics** and
**Generated objects** is real output of
`matview.generate_materialized_view(..., dialect=..., engine_version=...)` for
the pinned engine versions in the table below, copied by
[`scripts/sql_showcase.py`](../scripts/sql_showcase.py), with the same options
the manager uses at registration. The SQL is only re-flowed for reading
(`matview.layout_sql`: one clause per line, four-space indents, at most 88
columns where the text can be broken; no token is added, removed or changed, and
the tests check that against the SQL parser). Summaries are read from the
generated SQL's tokens. CI regenerates every page and fails if one differs from
the committed file, and `test_sql_construct_showcase.py` checks that the pages
hold exactly the statements of the generator's output and installs every
example, using the SQL exactly as printed here, on a live SQLite database to
check that the materialized view returns exactly the original view's rows after
a sequence of INSERT, UPDATE and DELETE statements.

The explanations of what each SQLite trigger does are written by hand and checked
against the SQLite SQL printed below them; PostgreSQL uses statement-level
triggers with transition tables, and MySQL and MariaDB have their own trigger
forms. The strategy chosen for a shape, or whether it is accepted at all, can
differ by engine and version. To see the exact plan for your schema, engine and
version, inspect `plan.strategy`, `plan.strategy_diagnostics` and the statements
of `plan.all_statements()`, or print the install script with
`python3 matview_sync.py --schema schema.sql --view views.sql --dialect postgres`.

Each engine section ends with a group named `incremental_backfill=True variant`:
the opt-in incremental-backfill compilation (`--incremental-backfill`), which makes
the triggers watermark-aware and populates the view in chunks. The group lists
every statement that compilation emits and the default one does not; the others
are identical to the objects above it. SQLite sections also show the session
setup (`PRAGMA recursive_triggers = ON`) that every connection writing a source
table must run; the page prints the statement the manager itself executes.
"""


def render_index() -> str:
    parts = [INDEX_HEADER.rstrip("\n"), ""]
    engines = " | ".join(f"{e.label}" for e in ENGINES)
    parts += ["Selected strategy per engine:", ""]
    parts += [f"| View | {engines} |", "|---|" + "---|" * len(ENGINES)]
    for index, example in enumerate(EXAMPLES, start=1):
        cells = []
        for engine in ENGINES:
            compiled = compile_example(example, engine)
            cells.append(f"`{compiled.plan.strategy.value}`" if compiled.plan else "refused")
        link = f"[{index}. {example.title}]({example.page_path(index)})"
        parts += [f"| {link} | " + " | ".join(cells) + " |"]
    parts += [
        "",
        "## Registration bookkeeping",
        "",
        "A registration also creates one catalog table per database, shared by every view; it is the only object of a",
        "registration that no view's plan holds. The statement is the same on every engine; this is the table as SQLite",
        "reports it after registering the first view.",
        "",
        "<details>",
        f"<summary>bookkeeping: CREATE TABLE {_code(CATALOG_TABLE)}</summary>",
        "",
        _fence(catalog_table_ddl(), SQLITE),
        "",
        "</details>",
    ]
    return "\n".join(parts).rstrip("\n") + "\n"


def render_all() -> Dict[str, str]:
    """Every page, keyed by its path relative to ``docs/``."""
    pages = {INDEX_PAGE: render_index()}
    for index, example in enumerate(EXAMPLES, start=1):
        pages[example.page_path(index)] = render_example_page(index, example)
    return pages


def _unexpected_pages(pages: Mapping[str, str], docs_dir: Path) -> List[Path]:
    """Files in the pages directory that no view generates (a renamed or removed view)."""
    pages_dir = docs_dir / PAGES_SUBDIR
    if not pages_dir.is_dir():
        return []
    expected = {docs_dir / rel for rel in pages}
    return sorted(p for p in pages_dir.iterdir() if p not in expected)


def stale_pages(pages: Mapping[str, str], docs_dir: Path = DOCS_DIR) -> List[str]:
    """What differs between ``pages`` and the files under ``docs_dir``: one line
    per missing, changed or unexpected page."""
    problems: List[str] = []
    for rel, text in sorted(pages.items()):
        path = docs_dir / rel
        if not path.exists():
            problems.append(f"docs/{rel} is missing")
        elif path.read_text(encoding="utf-8") != text:
            problems.append(f"docs/{rel} differs from the generator's output")
    problems += [f"docs/{PAGES_SUBDIR}/{p.name} is not generated" for p in _unexpected_pages(pages, docs_dir)]
    return problems


def write_pages(pages: Mapping[str, str], docs_dir: Path = DOCS_DIR) -> None:
    for rel, text in pages.items():
        path = docs_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for path in _unexpected_pages(pages, docs_dir):
        path.unlink()


STALE_MESSAGE = """\
The SQL showcase is out of date with the generator:
{problems}

The pages are generated from the generator's output, so any change to the SQL the
generator emits (yours, or one merged since you branched) changes them. Regenerate
them and commit the result:

    {command}
"""


def main(argv: Sequence[str], docs_dir: Path = DOCS_DIR) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="regenerate the pages")
    mode.add_argument("--check", action="store_true", help="exit 1 if a page is stale")
    opts = ap.parse_args(argv)
    try:
        pages = render_all()
    except ShowcaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if opts.write:
        write_pages(pages, docs_dir)
        return 0
    problems = stale_pages(pages, docs_dir)
    if problems:
        print(STALE_MESSAGE.format(problems="\n".join(f"  - {p}" for p in problems), command=REGENERATE_COMMAND), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

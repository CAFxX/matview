#!/usr/bin/env python3
"""Data and verifier for the user guide's "Diagnostics catalog" table.

Every diagnostic or limitation code the compiler can emit (``emitted_codes()``
in ``render_guide_tables.py``) has one entry in ``CATALOG``.  An entry carries a
minimal example that is compiled through the real CLI (``matview.cli.main``,
in process); ``verify()`` runs every example and fails when

* the entry's code is not among the codes the CLI reported for its example,
* the observable the entry claims (exit 2 refusal, ``exact result required``
  fallback, ``relaxed result allowed`` mode, ``NOTE`` line, warning) is not what
  the CLI printed,
* an overridable/opt-in claim, or the documented fix, does not hold when run,
* the catalog does not cover exactly the set of codes the compiler can emit.

``render()`` returns the markdown table; run ``python3
scripts/guide_diagnostics_catalog.py`` to print it (exit 1 and the problems on
stderr when ``verify()`` finds any).

Examples are compiled offline (``--schema FILE --view SQL --dialect SPEC``)
unless an entry sets ``live=True``: that example runs against a fresh temporary
SQLite database (``--db FILE --apply``), the only way to reach codes that need
the engine's function catalog.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import sqlite3
import sys
import tempfile
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

ROOT = Path(__file__).resolve().parent.parent
for _p in (str(ROOT), str(ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import render_guide_tables  # noqa: E402  (path set up above)

# --------------------------------------------------------------------------- kinds

REFUSAL = "refusal"
REFUSAL_OPT_IN = "refusal, per-code opt-in"
EXACT_FALLBACK = "exact fallback"
OPT_IN = "per-code opt-in"
RELAXED = "relaxed"
NOTE = "note"
NOT_EMITTED = "defined, not emitted"

KIND_ORDER = (REFUSAL, REFUSAL_OPT_IN, EXACT_FALLBACK, OPT_IN, RELAXED, NOTE, NOT_EMITTED)

KIND_LEGEND = {
    REFUSAL: "Registration stops with exit code 2 and a `WARNING: Refusing ...` text listing the code; `--ignore-limitations` installs the view anyway.",
    REFUSAL_OPT_IN: "Like a refusal, but the result would only be best effort: `--ignore-limitations` does not cover it, only `--accept-limitation CODE` does.",
    EXACT_FALLBACK: "The view is installed with an exact but costlier strategy, announced on stderr as `exact result required: falling back to strategy ...`.",
    OPT_IN: "A code you may pass to `--accept-limitation` to trade exactness of element order for a cheaper strategy; it is not refused by itself.",
    RELAXED: "Announced on stderr as `relaxed result allowed: using strategy ...`: you opted in to a weaker guarantee.",
    NOTE: "Informational: the result guarantee is unchanged (a `NOTE [CODE]` line or a plain warning on stderr).",
    NOT_EMITTED: "The code is defined but no compiler path emits it.",
}

# What the CLI shows for an entry's example.
SHOWS_REFUSAL = "refusal"          # exit 2, "Refusing to create ...", "- [CODE]"
SHOWS_EXACT = "exact"              # warning "[CODE] view V: exact result required: falling back to strategy S."
SHOWS_RELAXED = "relaxed"          # warning "[CODE] view V: relaxed result allowed: using strategy S."
SHOWS_NOTE_LINE = "note line"      # stderr "NOTE [CODE] view V: recommendation: ..."
SHOWS_WARNING = "warning"          # warning "[CODE] view V: ..." (no lead phrase)
SHOWS_HINT = "hint"                # named by the accept hint of another message


@dataclass(frozen=True)
class Example:
    schema_sql: str
    view_sql: str
    spec: str
    extra_args: Tuple[str, ...] = ()
    live: bool = False  # run against a temporary SQLite database (--db FILE --apply)


@dataclass(frozen=True)
class Entry:
    code: str
    kind: str
    when: str
    fix: str
    example: Optional[Example] = None
    shows: str = ""
    strategy: str = ""                 # strategy named by the exact/relaxed lead phrase
    accept: Tuple[str, ...] = ()       # codes whose --accept-limitation makes the example install (rc 0)
    accept_shows: str = ""             # code the accepted run then reports (opt-in entries)
    fixed: Optional[Example] = None    # the documented fix: the code must no longer be reported
    fixed_overrides: bool = False      # the fix installs the view despite the code (it stays named as overridden)
    verified: bool = True
    unverified_reason: str = ""

    def __post_init__(self) -> None:
        if self.kind not in KIND_ORDER:
            raise ValueError(f"{self.code}: unknown kind {self.kind!r}")


# ------------------------------------------------------------------------ examples

T = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, x INTEGER, s TEXT, f DOUBLE PRECISION);"
T_EXACT = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, x INTEGER, s TEXT, f NUMERIC(12, 2));"
TO = T + " CREATE TABLE o (id INTEGER PRIMARY KEY, tid INTEGER, v INTEGER, f DOUBLE PRECISION);"
TO_EXACT = T + " CREATE TABLE o (id INTEGER PRIMARY KEY, tid INTEGER, v INTEGER, f NUMERIC(12, 2));"
WINDOW = "SELECT id, ROW_NUMBER() OVER (ORDER BY id) AS n FROM t"
SUM_G = "SELECT g, SUM(x) AS s FROM t GROUP BY g"
SUM_F = "SELECT g, SUM(f) AS s FROM t GROUP BY g"
FK_CASCADE = (
    "CREATE TABLE p (id INTEGER PRIMARY KEY); "
    "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, x INTEGER, "
    "FOREIGN KEY (g) REFERENCES p (id) ON DELETE CASCADE);"
)
FK_RESTRICT = FK_CASCADE.replace("ON DELETE CASCADE", "ON DELETE RESTRICT")
PC = "CREATE TABLE p (id INTEGER PRIMARY KEY, n TEXT); "
JOIN_FK = PC + "CREATE TABLE c (id INTEGER PRIMARY KEY, pid INTEGER REFERENCES p (id) ON DELETE CASCADE, v INTEGER);"
JOIN_NOFK = PC + "CREATE TABLE c (id INTEGER PRIMARY KEY, pid INTEGER REFERENCES p (id), v INTEGER);"
JOIN_VIEW = "SELECT p.n, SUM(c.v) AS s FROM p JOIN c ON c.pid = p.id GROUP BY p.n"
IGN = ("--ignore-limitations",)


def _acc(*codes: str) -> Tuple[str, ...]:
    out: List[str] = []
    for c in codes:
        out += ["--accept-limitation", c]
    return tuple(out)


CATALOG: List[Entry] = [
    # ---------------------------------------------------------------- refusals
    Entry(
        "NONDETERMINISTIC_EXPR", REFUSAL,
        when="The view calls a non-deterministic function (`RANDOM()`, `RAND()`, `UUID()`, `NOW()`, `CURRENT_TIMESTAMP`, `CURRENT_DATE`, `CURRENT_TIME`, `CLOCK_TIMESTAMP()`, `SYSDATE()`, `GEN_RANDOM_UUID()`): a stored value would differ from the live view's next evaluation.",
        fix="Store the timestamp or random value in an explicit column of the base table and select that column. `--ignore-limitations` installs the view anyway, with the value frozen at write time.",
        example=Example(T, "SELECT id, RANDOM() AS r FROM t", "sqlite:3.46"),
        shows=SHOWS_REFUSAL,
        fixed=Example(T, "SELECT id, x AS r FROM t", "sqlite:3.46"),
    ),
    Entry(
        "MYSQL_NO_TRUNCATE_TRIGGER", REFUSAL,
        when="Every view over tables on MySQL or MariaDB: `TRUNCATE TABLE` fires no triggers there (MySQL has no `AFTER TRUNCATE` trigger), so the view would keep rows the table no longer has.",
        fix="Never run `TRUNCATE TABLE` on a source table (use `DELETE FROM`), then install with `--ignore-limitations`.",
        example=Example(T, SUM_G, "mysql:8.4"),
        shows=SHOWS_REFUSAL,
        fixed=Example(T, SUM_G, "mysql:8.4", IGN), fixed_overrides=True,
    ),
    Entry(
        "MYSQL_FK_CASCADE_NO_TRIGGER", REFUSAL,
        when="A source table on MySQL or MariaDB declares a cascading foreign-key action (`ON DELETE` or `ON UPDATE` with `CASCADE` or `SET NULL`): InnoDB runs no triggers for cascaded changes.",
        fix="Declare the foreign key `NO ACTION` or `RESTRICT` and perform the cascading deletes and updates explicitly in application SQL. `--ignore-limitations` installs the view anyway, but cascaded changes then never reach it.",
        example=Example(FK_CASCADE, SUM_G, "mysql:8.4"),
        shows=SHOWS_REFUSAL,
        fixed=Example(FK_RESTRICT, SUM_G, "mysql:8.4", IGN),
    ),
    Entry(
        "SQLITE_VERSION_NO_WINDOW_FUNC", REFUSAL,
        when="The view uses a window function and the target is SQLite older than 3.25.0.",
        fix="Target SQLite 3.25 or later, or rewrite the query without `OVER (...)`.",
        example=Example(T, WINDOW, "sqlite:3.24"),
        shows=SHOWS_REFUSAL,
        fixed=Example(T, WINDOW, "sqlite:3.25"),
    ),
    Entry(
        "MYSQL_VERSION_NO_WINDOW_FUNC", REFUSAL,
        when="The view uses a window function and the target is MySQL older than 8.0 or MariaDB older than 10.2.",
        fix="Target MySQL 8.0 or later (MariaDB 10.2 or later), or rewrite the query without `OVER (...)`.",
        example=Example(T, WINDOW, "mysql:5.7"),
        shows=SHOWS_REFUSAL,
        fixed=Example(T, WINDOW, "mysql:8.0", IGN),
    ),
    Entry(
        "POSTGRES_VERSION_NO_STATEMENT_TRIGGERS", REFUSAL,
        when="The target is PostgreSQL older than 11: maintenance uses statement-level triggers with transition tables, which need `EXECUTE FUNCTION` triggers.",
        fix="Target PostgreSQL 11 or later.",
        example=Example(T, SUM_G, "postgres:10"),
        shows=SHOWS_REFUSAL,
        fixed=Example(T, SUM_G, "postgres:11"),
    ),
    # ------------------------------------------- refusals with a per-code opt-in
    Entry(
        "ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE", REFUSAL_OPT_IN,
        when="PostgreSQL, MySQL or MariaDB: `SUM`/`AVG`/`VAR_*`/`STDDEV_*` (also as window aggregates) over approximate or not provably exact arguments such as `DOUBLE PRECISION`. They accumulate in the order the live view's plan reads rows (index or range scan, sort-based grouping, parallel aggregation, join order), so no maintained value equals the live view for every way the engine may execute it.",
        fix="Aggregate an exact type (integer, `DECIMAL`/`NUMERIC`). Or accept it with `--accept-limitation ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE` for best-effort maintenance: race-free native recompute, equal to the live view only when the live view evaluates in that order. `--ignore-limitations` does not cover it.",
        example=Example(T, SUM_F, "postgres:17"),
        shows=SHOWS_REFUSAL,
        accept=("ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE",),
        fixed=Example(T_EXACT, SUM_F, "postgres:17"),
    ),
    Entry(
        "ORDER_SENSITIVE_AGGREGATE_NO_RACE_FREE_RECOMPUTE", REFUSAL_OPT_IN,
        when="An order-sensitive floating-point aggregate (see `ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE`) in a view that is not maintained by the single-table locked recompute: joins, window functions, and `UNION ALL` aggregates on MySQL/MariaDB. Rounding can accumulate across writes and concurrent writers are not verified to be serialized.",
        fix="Aggregate an exact type, or materialize the aggregate over a single table. Or accept this code together with `ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE`; values can then drift from the live view until `--repair`. `--ignore-limitations` does not cover it.",
        example=Example(TO, "SELECT t.g, SUM(o.f) AS s FROM t JOIN o ON o.tid = t.id GROUP BY t.g", "postgres:17"),
        shows=SHOWS_REFUSAL,
        accept=("ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE", "ORDER_SENSITIVE_AGGREGATE_NO_RACE_FREE_RECOMPUTE"),
        fixed=Example(TO_EXACT, "SELECT t.g, SUM(o.f) AS s FROM t JOIN o ON o.tid = t.id GROUP BY t.g", "postgres:17"),
    ),
    Entry(
        "MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX", REFUSAL_OPT_IN,
        when="MySQL or MariaDB: an order-sensitive aggregate is recomputed per group with a locking read, and no index of the source table has the `GROUP BY` columns as its leading columns. InnoDB would then lock the whole table and concurrent writers of different groups deadlock.",
        fix="Create an index on the source table whose leading columns are the `GROUP BY` columns, group by plain columns, or aggregate an exact type. Accepting the code keeps the deadlock risk. `--ignore-limitations` does not cover it.",
        example=Example(T, SUM_F, "mysql:8.4", IGN),
        shows=SHOWS_REFUSAL,
        accept=("ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE", "MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX"),
        fixed=Example(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, x INTEGER, s TEXT, f DOUBLE PRECISION, INDEX ix_g (g));",
            SUM_F, "mysql:8.4", IGN + _acc("ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE"),
        ),
    ),
    # ----------------------------------------------------------- exact fallbacks
    Entry(
        "FULL_REFRESH_FALLBACK", EXACT_FALLBACK,
        when="No incremental strategy applies to the query shape (a CTE that cannot be inlined, a derived table, an unsupported set operation, window functions without a common `PARTITION BY`, a top-level `ORDER BY`/`LIMIT`, a correlated scalar subquery, a global aggregate that cannot be folded). Every write to a table the view reads re-runs the original query.",
        fix="Rewrite the view as a single-level `GROUP BY` or projection over base tables, without CTEs, derived tables, correlated subqueries or a top-level `ORDER BY`/`LIMIT`, so that a cheaper strategy applies. Otherwise nothing is needed: the result is exact.",
        example=Example(T, "SELECT id, x FROM t ORDER BY x LIMIT 3", "sqlite:3.46"),
        shows=SHOWS_EXACT, strategy="full refresh of the original query",
        fixed=Example(T, "SELECT id, x FROM t", "sqlite:3.46"),
    ),
    Entry(
        "UNRECOGNIZED_AGGREGATE_GROUP_RECOMPUTE", EXACT_FALLBACK,
        when="A grouped view uses an aggregate without an algebraic delta rule (for example `PERCENTILE_CONT(...) WITHIN GROUP`). Each affected group is recomputed from the base rows with the view's own aggregate.",
        fix="Nothing is needed for an exact result. Index the source table on the `GROUP BY` columns to keep each recompute proportional to the group's rows (`diff --json` lists `recommended_base_indexes`).",
        example=Example(T, "SELECT g, PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY f) AS m FROM t GROUP BY g", "postgres:17"),
        shows=SHOWS_EXACT, strategy="group-scoped recompute",
    ),
    Entry(
        "DISTINCT_AGGREGATE_GROUP_RECOMPUTE", EXACT_FALLBACK,
        when="A `DISTINCT` aggregate has no algebraic delta rule in the view's shape: one with `FILTER`, one over a join, or one other than `COUNT`/`SUM`/`AVG`. Each affected group is recomputed with the view's own aggregate.",
        fix="Nothing is needed for an exact result. Index the source table on the `GROUP BY` columns to keep each recompute proportional to the group's rows (`diff --json` lists `recommended_base_indexes`).",
        example=Example(T, "SELECT g, COUNT(DISTINCT x) FILTER (WHERE s = 'a') AS c FROM t GROUP BY g", "postgres:17"),
        shows=SHOWS_EXACT, strategy="group-scoped recompute",
    ),
    Entry(
        "UNRECOGNIZED_AGGREGATE_FULL_REFRESH", EXACT_FALLBACK,
        when="An aggregate without an algebraic delta rule in a view that has no plain `GROUP BY` whose groups could be recomputed separately (a global aggregate), or whose top-level `ORDER BY`/`LIMIT` needs the whole result.",
        fix="Nothing is needed for an exact result. With a `GROUP BY`, dropping the top-level `ORDER BY`/`LIMIT` (order when reading the view) enables the cheaper group-scoped recompute.",
        example=Example(T, "SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY f) AS m FROM t", "postgres:17"),
        shows=SHOWS_EXACT, strategy="full refresh of the original query",
    ),
    Entry(
        "ORDER_SENSITIVE_AGGREGATE_FULL_REFRESH", EXACT_FALLBACK,
        when="A string, array or JSON aggregate (`GROUP_CONCAT`, `STRING_AGG`, `ARRAY_AGG`, `json_group_*`, ...) or an order-dependent window function whose result depends on the order rows are read, without an `ORDER BY` that is a total order of the input rows (covering the primary key of every source). Only re-running the original query reads the rows as the live view does.",
        fix="Add an `ORDER BY` inside the aggregate call (or the window) that covers the primary key of every source, for example `STRING_AGG(s, ',' ORDER BY id)`, to get the group-scoped recompute exactly. Or accept a non-reproducible element order with `--accept-limitation AGGREGATE_ORDER_NOT_REPRODUCIBLE` (relaxed).",
        example=Example(T, "SELECT g, STRING_AGG(s, ',') AS c FROM t GROUP BY g", "postgres:17"),
        shows=SHOWS_EXACT, strategy="full refresh of the original query",
        fixed=Example(T, "SELECT g, STRING_AGG(s, ',' ORDER BY id) AS c FROM t GROUP BY g", "postgres:17"),
    ),
    Entry(
        "OPAQUE_AGGREGATE_FULL_REFRESH", EXACT_FALLBACK,
        when="Only with a live connection that classified the function: a grouped view's select list calls a function that is not a known built-in over columns that are not `GROUP BY` keys, so its order sensitivity is unknown. Offline generation reports `UNCLASSIFIED_FUNCTION_FULL_REFRESH` for such a view instead.",
        fix="Nothing is needed for an exact result.",
        example=Example(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, x INTEGER, s TEXT);",
            "SELECT g, ZEROBLOB(x) AS z FROM t GROUP BY g", "sqlite:3.46", live=True,
        ),
        shows=SHOWS_EXACT, strategy="full refresh of the original query",
    ),
    Entry(
        "GROUPING_SETS_FULL_REFRESH", EXACT_FALLBACK,
        when="The view uses `GROUP BY ROLLUP`, `CUBE`, `GROUPING SETS` or `WITH ROLLUP`, which is not decomposed into incrementally maintained grouping levels.",
        fix="Rewrite the view as a `UNION ALL` of plain `GROUP BY` queries, one per grouping level, so that each level is maintained incrementally.",
        example=Example(T, "SELECT g, SUM(x) AS s FROM t GROUP BY ROLLUP (g)", "postgres:17"),
        shows=SHOWS_EXACT, strategy="full refresh of the original query",
        fixed=Example(T, "SELECT g, SUM(x) AS s FROM t GROUP BY g UNION ALL SELECT NULL, SUM(x) FROM t", "postgres:17"),
    ),
    Entry(
        "HAVING_SUBQUERY_AGGREGATE_FALLBACK", EXACT_FALLBACK,
        when="A grouped view's `HAVING` compares with an aggregate inside a scalar subquery, which the algebraic decomposition cannot maintain. A write to a table the subquery reads recomputes every group; other writes recompute the touched groups.",
        fix="Move the scalar-subquery condition out of `HAVING`, for example by filtering when reading the view.",
        example=Example(
            T + " CREATE TABLE o (id INTEGER PRIMARY KEY, v INTEGER);",
            "SELECT g, SUM(x) AS s FROM t GROUP BY g HAVING SUM(x) > (SELECT MAX(v) FROM o)", "postgres:17",
        ),
        shows=SHOWS_EXACT, strategy="group-scoped recompute",
        fixed=Example(T, SUM_G, "postgres:17"),
    ),
    Entry(
        "COLLATION_KEY_FALLBACK", EXACT_FALLBACK,
        when="SQLite, MySQL or MariaDB: a `GROUP BY`, `DISTINCT`, set-operation or `DISTINCT`-aggregate key has a collation the key text cannot reproduce exactly (for example an application-defined SQLite collation, or a `MEDIUMTEXT`/`LONGTEXT` key on MySQL/MariaDB). Every write to a table the view reads re-runs the original query.",
        fix="Group by a plain base-table column (or an expression with an explicit `COLLATE`) whose collation is supported (SQLite `BINARY`/`NOCASE`/`RTRIM`; MySQL/MariaDB any single-level collation), keep `DISTINCT`, set-operation, join and `DISTINCT`-aggregate keys on byte-exact collations, or fold the value explicitly.",
        example=Example(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT COLLATE UNICODE_CI, x INTEGER);",
            SUM_G, "sqlite:3.46",
        ),
        shows=SHOWS_EXACT, strategy="full refresh of the original query",
        fixed=Example("CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT COLLATE NOCASE, x INTEGER);", SUM_G, "sqlite:3.46"),
    ),
    Entry(
        "UNCLASSIFIED_FUNCTION_FULL_REFRESH", EXACT_FALLBACK,
        when="Offline generation, or a connection that cannot read the engine's function catalog, meets a function that is neither modelled nor a known built-in: it may be an aggregate or a scalar, and only re-running the original query is exact for both. (Offline on PostgreSQL and MySQL/MariaDB the select item also needs an explicit `CAST` so its result type is known.)",
        fix="Register the view against the live database (`--db`) so the CLI reads the function catalog. On MySQL/MariaDB grant the connection read access to `performance_schema.user_defined_functions` (MySQL) or `mysql.func` and `mysql.proc` (MariaDB); SQLite needs a driver/build with `PRAGMA function_list`.",
        example=Example(T, "SELECT id, ZEROBLOB(x) AS z FROM t", "sqlite:3.46"),
        shows=SHOWS_EXACT, strategy="full refresh of the original query",
        fixed=Example(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, x INTEGER, s TEXT);",
            "SELECT id, ZEROBLOB(x) AS z FROM t", "sqlite:3.46", live=True,
        ),
    ),
    Entry(
        "SQLITE_FK_CASCADE_JOIN_FULL_REFRESH", EXACT_FALLBACK,
        when="SQLite: a join view whose source tables are linked by a cascading foreign-key action. SQLite runs the cascade before the parent table's `AFTER` trigger, so incremental join deltas would double-count or miss changes; the view is rebuilt when a cascade parent row is deleted or updated (or, for shapes that cannot be rebuilt that way, on every write).",
        fix="Replace the cascading `ON UPDATE`/`ON DELETE` actions between the joined tables with `NO ACTION` or `RESTRICT` and update or delete the child rows explicitly, so that every write is maintained incrementally.",
        example=Example(JOIN_FK, JOIN_VIEW, "sqlite:3.46"),
        shows=SHOWS_EXACT, strategy="rebuild on cascading parent UPDATE/DELETE",
        fixed=Example(JOIN_NOFK, JOIN_VIEW, "sqlite:3.46"),
    ),
    # ------------------------------------------------------------------ relaxed
    Entry(
        "AGGREGATE_ORDER_NOT_REPRODUCIBLE", OPT_IN,
        when="The name of the opt-in, not a refusal: string, array and JSON aggregates without a total `ORDER BY` get an exact full refresh by default (`ORDER_SENSITIVE_AGGREGATE_FULL_REFRESH`); accepting this code keeps the cheaper group-scoped recompute, whose element order can differ from the live view's.",
        fix="Pass `--accept-limitation AGGREGATE_ORDER_NOT_REPRODUCIBLE` to accept the order (reported as `ORDER_SENSITIVE_RELAXED_GROUP_RECOMPUTE`), or add a total `ORDER BY` inside the aggregate to get the cheaper strategy exactly. The floating-point opt-in `ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE` is separate.",
        example=Example(T, "SELECT g, STRING_AGG(s, ',') AS c FROM t GROUP BY g", "postgres:17"),
        shows=SHOWS_HINT,
        accept_shows="ORDER_SENSITIVE_RELAXED_GROUP_RECOMPUTE",
    ),
    Entry(
        "ORDER_SENSITIVE_RELAXED_GROUP_RECOMPUTE", RELAXED,
        when="`AGGREGATE_ORDER_NOT_REPRODUCIBLE` was accepted and the view has a string/array/JSON aggregate (or an order-dependent window function) without a total order: the group-scoped recompute is kept, and its element order or tie-breaking can differ from the live view's.",
        fix="To return to exact, stop accepting `AGGREGATE_ORDER_NOT_REPRODUCIBLE` (the view then gets an exact full refresh), or add an `ORDER BY` inside the aggregate call (or the window) that is a total order of the input rows.",
        example=Example(
            T, "SELECT g, STRING_AGG(s, ',') AS c FROM t GROUP BY g", "postgres:17",
            _acc("AGGREGATE_ORDER_NOT_REPRODUCIBLE"),
        ),
        shows=SHOWS_RELAXED, strategy="group-scoped recompute",
        fixed=Example(T, "SELECT g, STRING_AGG(s, ',' ORDER BY id) AS c FROM t GROUP BY g", "postgres:17",
                      _acc("AGGREGATE_ORDER_NOT_REPRODUCIBLE")),
    ),
    # -------------------------------------------------------------------- notes
    Entry(
        "SQLITE_STRICT_RECOMMENDED", NOTE,
        when="SQLite: `SUM`/`TOTAL`/`AVG` over `INTEGER`-affinity columns, which can also hold `REAL` or `TEXT` values (so a group is recomputed whenever one is stored), or an incremental backfill over a `WITHOUT ROWID` table whose integer key is not trusted. A recommendation only: the result is exact either way.",
        fix="Make the source table `STRICT` (SQLite 3.37 or newer). SQLite cannot alter a table into `STRICT`: create it anew with `STRICT`, copy the rows, drop the old table, rename the new one, and register the view again.",
        example=Example(T, SUM_G, "sqlite:3.46"),
        shows=SHOWS_NOTE_LINE,
        fixed=Example(T.rstrip(";") + " STRICT;", SUM_G, "sqlite:3.46"),
    ),
    Entry(
        "MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT", NOTE,
        when="MySQL 8.4 or 9.7: a grouped integer key equals an indexed generated column. MySQL itself reports `INT` for that `GROUP BY` without the index and `BIGINT` when the optimizer serves the `GROUP BY` through it; the values are identical, only the result-set type code is plan-dependent, and the materialized view stores `INT`.",
        fix="Nothing to change: the values are identical.",
        example=Example(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, s SMALLINT NOT NULL, "
            "s_mod INTEGER GENERATED ALWAYS AS (s % 2) STORED, KEY idx_s_mod (s_mod));",
            "SELECT s % 2 AS k, COUNT(*) AS c FROM t GROUP BY s % 2", "mysql:8.4", IGN,
        ),
        shows=SHOWS_WARNING,
    ),
    # ------------------------------------------------------ defined, not emitted
    Entry(
        "FLOAT_EXACT_REFRESH", NOT_EMITTED,
        when="Reserved: the code is defined, but no compiler path emits it (floating-point order-sensitive aggregates are governed by `ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE`).",
        fix="Nothing: it never appears.",
    ),
    Entry(
        "FLOAT_RELAXED_MAINTENANCE", NOT_EMITTED,
        when="Reserved: the code is defined, but no compiler path emits it (floating-point order-sensitive aggregates are governed by `ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE`).",
        fix="Nothing: it never appears.",
    ),
]

# ----------------------------------------------------------------------- CLI runner


@dataclass(frozen=True)
class Run:
    rc: int
    stdout: str
    stderr: str
    warnings: Tuple[str, ...]

    @property
    def text(self) -> str:
        return "\n".join(self.warnings) + "\n" + self.stderr


def run_example(ex: Example, extra: Sequence[str] = ()) -> Run:
    """Compile ``ex`` through ``matview.cli.main`` in process and capture
    stdout, stderr and the Python warnings the CLI raises."""
    from matview import cli

    with tempfile.TemporaryDirectory(prefix="matview-guide-catalog-") as tmp:
        view = f"CREATE VIEW v AS {ex.view_sql}"
        if ex.live:
            db = os.path.join(tmp, "live.db")
            conn = sqlite3.connect(db)
            conn.executescript(ex.schema_sql)
            conn.commit()
            conn.close()
            argv = ["--db", db, "--view", view, "--apply"]
        else:
            schema = os.path.join(tmp, "schema.sql")
            Path(schema).write_text(ex.schema_sql, encoding="utf-8")
            argv = ["--schema", schema, "--view", view, "--dialect", ex.spec]
        argv += [*ex.extra_args, *extra]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            try:
                rc = cli.main(argv)
            except SystemExit as e:  # argparse
                rc = int(e.code or 0)
    return Run(int(rc or 0), out.getvalue(), err.getvalue(), tuple(str(w.message) for w in caught))


_CODE = re.compile(r"\[([A-Z][A-Z0-9_]+)\]")
_ACCEPT_HINT = re.compile(r"accept_limitations=\['([A-Z][A-Z0-9_]+)'\]")


def codes_in(run: Run) -> Set[str]:
    return set(_CODE.findall(run.text)) | set(_ACCEPT_HINT.findall(run.text))


def observed_codes(entry: Entry) -> Set[str]:
    """Every code the CLI reports when compiling the entry's example: refusal
    bullets (`- [CODE]`), diagnostic warnings (`[CODE] view V: ...`), `NOTE
    [CODE]` lines, and codes named by an `accept_limitations=['CODE']` hint."""
    if entry.example is None:
        return set()
    return codes_in(run_example(entry.example))


def _warning_for(run: Run, code: str) -> Optional[str]:
    for w in run.warnings:
        if w.startswith(f"[{code}] view "):
            return w
    return None


def _refused_codes(run: Run) -> Set[str]:
    return set(re.findall(r"^\s+- \[([A-Z][A-Z0-9_]+)\]", run.stderr, flags=re.M))


def _check_shows(entry: Entry, run: Run) -> List[str]:
    c, probs = entry.code, []
    if entry.shows == SHOWS_REFUSAL:
        if run.rc != 2:
            probs.append(f"{c}: example exited {run.rc}, expected the refusal exit code 2")
        if "Refusing to create materialized view" not in run.stderr:
            probs.append(f"{c}: no 'Refusing to create materialized view' text")
        if c not in _refused_codes(run):
            probs.append(f"{c}: not listed as a refusal bullet; refused: {sorted(_refused_codes(run))}")
        return probs
    if run.rc != 0:
        probs.append(f"{c}: example exited {run.rc} (stderr tail: {run.stderr.strip()[-200:]!r})")
    if entry.shows in (SHOWS_EXACT, SHOWS_RELAXED):
        w = _warning_for(run, c)
        lead = "exact result required: falling back to strategy " if entry.shows == SHOWS_EXACT else "relaxed result allowed: using strategy "
        if w is None:
            probs.append(f"{c}: no warning '[{c}] view ...' (got {sorted(codes_in(run))})")
        elif f"{lead}{entry.strategy}." not in w:
            probs.append(f"{c}: warning does not say '{lead}{entry.strategy}.': {w[:200]!r}")
    elif entry.shows == SHOWS_NOTE_LINE:
        if not re.search(rf"^NOTE \[{c}\] view ", run.stderr, flags=re.M):
            probs.append(f"{c}: no 'NOTE [{c}] view ...' line on stderr")
    elif entry.shows == SHOWS_WARNING:
        if _warning_for(run, c) is None:
            probs.append(f"{c}: no warning '[{c}] view ...'")
    elif entry.shows == SHOWS_HINT:
        if c not in _ACCEPT_HINT.findall(run.text):
            probs.append(f"{c}: not named by any accept_limitations hint")
    return probs


def _verify_entry(entry: Entry) -> List[str]:
    c = entry.code
    if entry.kind == NOT_EMITTED:
        probs = []
        defined = (ROOT / "matview" / "diagnostics.py").read_text(encoding="utf-8")
        if not re.search(rf'^{c} = "{c}"', defined, flags=re.M):
            probs.append(f"{c}: not defined in matview/diagnostics.py")
        for path in sorted((ROOT / "matview").rglob("*.py")):
            if path.name == "diagnostics.py" and path.parent.name == "matview":
                continue
            if c in path.read_text(encoding="utf-8"):
                probs.append(f"{c}: marked 'defined, not emitted' but {path.relative_to(ROOT)} mentions it")
        return probs
    if not entry.verified:
        return []
    if entry.example is None:
        return [f"{c}: verified entry without an example"]
    run = run_example(entry.example)
    probs = []
    if c not in codes_in(run):
        probs.append(f"{c}: not reported for its example; reported {sorted(codes_in(run))}")
    probs += _check_shows(entry, run)
    # Overridability claims.
    if entry.kind == REFUSAL:
        if "--ignore-limitations" not in entry.example.extra_args:
            r = run_example(entry.example, IGN)
            if r.rc != 0:
                probs.append(f"{c}: --ignore-limitations did not install the view (exit {r.rc})")
    elif entry.kind == REFUSAL_OPT_IN:
        if "--ignore-limitations" not in entry.example.extra_args:
            r = run_example(entry.example, IGN)
            if r.rc != 2 or c not in _refused_codes(r):
                probs.append(f"{c}: --ignore-limitations alone no longer refuses it (exit {r.rc})")
        if not entry.accept:
            probs.append(f"{c}: opt-in refusal without an accept list")
    if entry.accept:
        flags: List[str] = []
        for a in entry.accept:
            flags += ["--accept-limitation", a]
        r = run_example(entry.example, flags)
        if r.rc != 0:
            probs.append(f"{c}: accepting {list(entry.accept)} still exits {r.rc}: {r.stderr.strip()[-200:]!r}")
        elif not all(a in r.text for a in entry.accept):
            probs.append(f"{c}: accepted run does not echo {list(entry.accept)}")
    if entry.accept_shows:
        r = run_example(entry.example, ["--accept-limitation", c])
        if r.rc != 0 or _warning_for(r, entry.accept_shows) is None:
            probs.append(f"{c}: accepting it does not report {entry.accept_shows} (exit {r.rc}, got {sorted(codes_in(r))})")
    if entry.fixed is not None:
        r = run_example(entry.fixed)
        if r.rc != 0:
            probs.append(f"{c}: the documented fix still exits {r.rc}: {r.stderr.strip()[-200:]!r}")
        if c in codes_in(r) and not entry.fixed_overrides:
            probs.append(f"{c}: still reported after the documented fix")
    return probs


def verify() -> List[str]:
    """Problems found (empty when the catalog is complete and every example
    behaves as documented)."""
    probs: List[str] = []
    codes = [e.code for e in CATALOG]
    dup = sorted({c for c in codes if codes.count(c) > 1})
    if dup:
        probs.append(f"duplicate catalog entries: {dup}")
    emitted = set(render_guide_tables.emitted_codes())
    missing, extra = sorted(emitted - set(codes)), sorted(set(codes) - emitted)
    if missing:
        probs.append(f"codes the compiler can emit but the catalog does not document: {missing}")
    if extra:
        probs.append(f"catalog entries for codes the compiler cannot emit: {extra}")
    for e in CATALOG:
        if not e.verified and not e.unverified_reason:
            probs.append(f"{e.code}: unverified without a reason")
        probs += _verify_entry(e)
    return probs


# ----------------------------------------------------------------------- rendering


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def ordered() -> List[Entry]:
    return sorted(CATALOG, key=lambda e: KIND_ORDER.index(e.kind))  # stable: catalog order within a kind


def render() -> str:
    lines = ["| Code | Kind | When | What to do |", "| --- | --- | --- | --- |"]
    for e in ordered():
        when = e.when if e.verified else f"{e.when} (not verified offline: {e.unverified_reason})"
        lines.append(f"| `{e.code}` | {_cell(e.kind)} | {_cell(when)} | {_cell(e.fix)} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    problems = verify()
    sys.stdout.write(render())
    if problems:
        print("\nProblems:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

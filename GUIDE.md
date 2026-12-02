# matview user guide

The reference for `matview`, which keeps a materialized view in step with the
`SELECT` it was created from, in SQLite, PostgreSQL, MySQL and MariaDB, using
triggers. The product surface is the command line (`python3 matview_sync.py`);
the Python API behind it is internal and described only in
[docs/internal-api.md](docs/internal-api.md). Start with the
[README](README.md); contributor and CI material is in
[CONTRIBUTING.md](CONTRIBUTING.md).

How to read it: read [Concepts](#concepts) and [Getting started](#getting-started)
once, top to bottom. Everything after that is reference, in the order in which
you meet the questions: how to call the tool ([Command-line
reference](#command-line-reference)), what it accepts ([Supported
SQL](#supported-sql)), what it promises and what it refuses ([Guarantees and
limitations](#guarantees-and-limitations)), how each engine behaves ([Engine
notes](#engine-notes)), how to run it ([Operating](#operating)) and what to do when
it complains ([Troubleshooting](#troubleshooting)). Each fact is stated in one
place; the rest of the guide links to it.

<!-- BEGIN GENERATED: toc -->
- [Concepts](#concepts)
  - [What registering a view creates](#what-registering-a-view-creates)
  - [The guarantee](#the-guarantee)
  - [Maintenance strategies and tiers](#maintenance-strategies-and-tiers)
  - [Columns and tables matview adds, and why](#columns-and-tables-matview-adds-and-why)
- [Installation](#installation)
- [Getting started](#getting-started)
- [Command-line reference](#command-line-reference)
  - [Modes](#modes)
  - [Options](#options)
  - [Output and exit codes](#output-and-exit-codes)
- [Supported SQL](#supported-sql)
  - [Features and their strategies](#features-and-their-strategies)
  - [Aggregates and fallbacks](#aggregates-and-fallbacks)
  - [Group keys and collations](#group-keys-and-collations)
  - [Numeric aggregates and types](#numeric-aggregates-and-types)
- [Guarantees and limitations](#guarantees-and-limitations)
  - [Refusals](#refusals)
  - [Overriding a limitation](#overriding-a-limitation)
  - [Per-code opt-ins that weaken the guarantee](#per-code-opt-ins-that-weaken-the-guarantee)
  - [Floating-point aggregates on PostgreSQL and MySQL/MariaDB](#floating-point-aggregates-on-postgresql-and-mysqlmariadb)
  - [Operations that bypass maintenance](#operations-that-bypass-maintenance)
  - [Known limitations](#known-limitations)
- [DML and trigger interactions](#dml-and-trigger-interactions)
- [Engine notes](#engine-notes)
  - [Engine support and test levels](#engine-support-and-test-levels)
  - [CI matrix](#ci-matrix)
  - [SQLite](#sqlite)
  - [PostgreSQL](#postgresql)
  - [MySQL and MariaDB](#mysql-and-mariadb)
- [Operating](#operating)
  - [Initial population and backfill](#initial-population-and-backfill)
  - [Checking drift and repairing](#checking-drift-and-repairing)
  - [Replacing a view and changing schemas](#replacing-a-view-and-changing-schemas)
  - [Schema changes on source tables](#schema-changes-on-source-tables)
  - [Dropping a view](#dropping-a-view)
  - [Transactions and drivers](#transactions-and-drivers)
  - [Concurrency and isolation](#concurrency-and-isolation)
  - [Performance and cost](#performance-and-cost)
- [Troubleshooting](#troubleshooting)
  - [Diagnostics catalog](#diagnostics-catalog)
  - [Common problems and fixes](#common-problems-and-fixes)
<!-- END GENERATED: toc -->

## Concepts

### What registering a view creates

Registering a view `customer_sales` creates:

| Object | Name (default prefix `__matview_`) | Purpose |
| --- | --- | --- |
| Reader view | `customer_sales` | What applications query. Materialized views retain their declared logical SQL name. Writes to it are rejected (SQLite: `__matview_trg_customer_sales__ro_ins` / `_ro_upd` / `_ro_del` triggers; PostgreSQL: a `__matview_trg_customer_sales__readonly` trigger; MySQL/MariaDB: the view is not updatable). |
| Backing table | `__matview_store_customer_sales` | Stores the materialized rows. |
| Maintenance triggers | `__matview_trg_customer_sales__<table>_ai` / `_ad` / `_au` (PostgreSQL: statement-level, `__matview_trg_<hash>_customer_sales__<table>_bs` / `_ai` / `_au` / `_ad` / `_trunc`) | Apply the effect of each `INSERT` / `DELETE` / `UPDATE` on a source table (on PostgreSQL through generated trigger functions, see [PostgreSQL](#postgresql)). |
| Auxiliary tables and indexes | `__matview_...` | Reference counts and lookups needed by some query shapes. |
| Catalog | `__matview_catalog` | Registered definitions, generated object names and backfill state. |

All internal objects use the prefix (configurable with
`--object-prefix`); the reader view does not. The triggers run inside the
transaction that modifies the source table, so a committed write and its
effect on the materialized view are committed together, and a rollback undoes
both.

### The guarantee

For every registered view, reading the materialized view must return exactly
what the original `SELECT` returns over the current contents of the source
tables: same rows, same multiplicities, same values. There are no tolerances;
any difference is a bug. When `matview` can detect that it cannot keep this
guarantee for a view on a given engine, it refuses to install it (see
[Supported SQL](#supported-sql)) unless you opt in
explicitly.

The guarantee is the design target and what the tests check. It is not yet met
everywhere: the open divergences known today are listed under
[Known limitations](#known-limitations).

### Maintenance strategies and tiers

The compiler picks one of three maintenance strategies, called tiers, from the
query shape. A lower tier does less work per write; every tier returns exactly
what the original query returns. Which shapes get which tier is in
[Features and their strategies](#features-and-their-strategies).

<!-- BEGIN GENERATED: strategies -->
| Tier | Strategy as printed by `diff` | Announced as | Work per source-row change |
| --- | --- | --- | --- |
| 1 | `algebraic_delta` | `algebraic delta (add/subtract)`, `rebuild on cascading parent UPDATE/DELETE` | Applies the row's delta to the affected result rows. |
| 2 | `group_scoped_delta` | `group-scoped recompute`, `scoped refresh of the affected groups` | Recomputes the affected groups (or window partitions) from the source tables. |
| 3 | `atomic_query_sync` | `full refresh of the original query` | Recomputes the whole result. |
<!-- END GENERATED: strategies -->

In plain words: tier 1 updates the stored rows from the changed row alone; tier
2 re-runs the query for just the groups or partitions the write touched; tier 3
re-runs the whole query. `diff` reports the choice (`Strategy:`, `Selection
Reason:` and, for a fallback, `Fallback Reason:`; with `--json`
`diagnostics.strategy`, `tier`, `selection_reason` and `fallback_reason`);
`--strict` refuses any view that does not get tier 1.

Every fallback to tier 2 or 3 is shown by `diff` as its fallback reason (and in
`--json`). Fallbacks that carry a diagnostic code are also announced at
registration: a generation or `--apply` run prints them on stderr as a Python
`MatviewDiagnosticWarning`, and so does `diff`. The text reads `exact result required: falling back to strategy
<name>. Why: ... Cost: <per engine> To change it: ...` (or, for an accepted
relaxation, `relaxed result allowed: using strategy <name>`), preceded by a
`[CODE]` from the [diagnostics catalog](#diagnostics-catalog).

### Columns and tables matview adds, and why

Everything matview adds to its own tables is either needed for exactness or for
O(1) per-row maintenance, or it is listed in `TODO.md` as removable. Backing
tables keep the view's output columns plus (names start with `__mv_`):

| Column / table | When | Why it is needed |
| --- | --- | --- |
| `__mv_pk` (text) | Group keys that can be `NULL`, and `UNION`/`INTERSECT`/`EXCEPT` views | The group's canonical key: `NULL` group keys compare equal in `GROUP BY` but not in a unique index; it is the `ON CONFLICT` / `UPSERT` target. A table whose key columns are `NOT NULL` is keyed by them instead (no surrogate). |
| `__mv_global_id` | Aggregate without `GROUP BY` | One fixed row (a global aggregate returns a row even over no input). |
| `__mv_row_count` | Grouped views without a projected `COUNT(*)`; `DISTINCT`, `UNION` and `UNION ALL` projections (`INTERSECT`/`EXCEPT` keep per-branch counts `__mv_cnt_0`/`__mv_cnt_1` instead) | Multiplicity of the row or group: it is deleted when the count reaches zero (reused as the `COUNT(*)` column when there is one). |
| `__mv_cnt_<col>` | `SUM`/`AVG` of a nullable argument; `SUM` over joins, over `UNION ALL` and with `DISTINCT` | `SUM` must be `NULL` (not 0) when the group has no non-NULL value; `AVG = sum / count`. |
| `__mv_sum_*`, `__mv_sum2_*` (SQLite: `__mv_m2_*`) | `VAR_*`, `STDDEV_*`, and `AVG` where it is not recomputed natively | The accumulators from which the reader view derives the result without rescanning. |
| `__mv_acnt_<col>`, `__mv_fold_dirty` (SQLite) | `SUM`/`TOTAL`/`AVG` | Count of non-INTEGER values per group: while zero the integer fold is exact, otherwise the group is recomputed (any SQLite column can hold `REAL`). `__mv_acnt_*` is not created for a bare STRICT `INTEGER` argument; `__mv_fold_dirty` (the overflow/accumulator guard) still is, its removal is a `TODO.md` item. |
| `__mv_tcnt_*` | `BOOL_AND` / `BOOL_OR` | Count of true values. |
| `__mv_sumraise_*` (SQLite) | `SUM` (not `TOTAL` or `AVG`) | Flag (0 or 1): SQLite's own `SUM` over the group raises `integer overflow`, so reading the view raises it too (a group with the flag set is never folded; only a recompute clears it). |
| `__mv_grp_<n>` | Window-function views | The `PARTITION BY` key columns, used to recompute the affected partitions. |
| `__mv_branch_id`, `__mv_pk_<n>` | Non-aggregate `UNION ALL` projections | Which branch and which source key a row came from (the table's primary key). Aggregates over `UNION ALL` are recomputed and add no such columns. |
| `__matview_dist_*` tables with `__ref_cnt` | `COUNT/SUM/AVG(DISTINCT ...)`, `DISTINCT` aggregates | Multiplicity of each distinct value per group. |
| PostgreSQL `__matview_lock_*`, `__matview_stg_*` | Group-scoped, join and full-refresh views (`__matview_lock_*`); every view except full-refresh and `LEFT JOIN` views (`__matview_stg_*`) | Serialisation of writers of one group (or of the whole view); staging of the signed delta when one statement modifies several sources of a view. |
| `__matview_catalog` | Always (one row per view) | Definitions, object names, signature, backfill state. |

An implicit row identifier that nothing reads is the same smell as a surplus
column (SQLite's rowid, InnoDB's hidden 6-byte row id on a table without a
primary key). The audit behind this list found further removable items on
PostgreSQL and MySQL/MariaDB (write-only counters, a duplicate unique index,
tables without a natural primary key); each is a `TODO.md` item with its risk.

## Installation

There is no PyPI package or `pyproject.toml` yet. Use a checkout:

```sh no-run
git clone https://github.com/CAFxX/matview.git
cd matview
python3 -m pip install -r requirements.txt
```

[`requirements.txt`](requirements.txt) installs `sqlglot` (SQL parsing),
`SQLAlchemy` (opening database URLs and introspection), `jinja2`, `packaging`,
`PyMySQL` (for `mysql://` / `mariadb://` URLs), `psycopg2-binary` (for
`postgresql://` URLs) and `cryptography` (PyMySQL needs it for the servers'
default `caching_sha2_password` authentication); the last two only on Python
versions below 3.15; and the test dependencies `hypothesis` and `pytest`. SQLite uses the standard-library
`sqlite3` module. The Python versions exercised in CI are listed in the
[CI matrix](#ci-matrix).

For the complete local test target (`make test`), also install
`requirements-dev.txt`: it supplies PyYAML and the pinned pyright version used
by the static-typing regression. These tools are not needed to use the library.

The command-line interface is `python3 matview_sync.py` from the checkout; it
is the product surface. The Python API behind it is internal and unstable (see
[docs/internal-api.md](docs/internal-api.md)).

## Getting started

The workflow has five steps: define, preview, register, verify, operate.

**1. Define.** Put the table definitions in a schema file (`CREATE TABLE`, and `CREATE INDEX` if you want
them; it is parsed, and executed only with `--schema ... --apply`) and each view in a
view file (`CREATE VIEW name AS SELECT ...`). The tables here are `STRICT`,
which SQLite supports from 3.37 and matview recommends (see [SQLite STRICT
tables](#strict-tables)):

```sql file=schema.sql
CREATE TABLE orders (
    id          INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL,
    amount      INTEGER NOT NULL,
    status      TEXT NOT NULL
) STRICT;
```

```sql file=views.sql
CREATE VIEW customer_sales AS
SELECT customer_id, COUNT(*) AS order_count, SUM(amount) AS total_amount
FROM orders
WHERE status = 'paid'
GROUP BY customer_id;
```

**2. Preview.** `diff` without a database reports what registering would
create, and with which strategy, without touching anything. A refusal or an
error shows up here, before any database is involved:

```sh run
python3 matview_sync.py diff --schema schema.sql --view views.sql | grep -E '^\[|Strategy:'
```

```text output
[CREATE] customer_sales
  Strategy: algebraic_delta (Tier 1 (single))
```

**3. Register** into a live database. `--schema` together with `--apply` first
executes the schema DDL against the database (omit it when the tables exist).
`--apply` also prints the generated SQL script; here it is saved to a file.
**4. Verify** with `--check-drift`, which prints one status per registered view,
and `diff`, which now reports `NOOP` (nothing pending):

```sh run
python3 matview_sync.py --db app.db --schema schema.sql --view views.sql --apply > applied.sql
python3 matview_sync.py --db app.db --check-drift
python3 matview_sync.py diff --db app.db --view views.sql | grep -E '^\[|Strategy:|Status:'
```

```text output
{
  "customer_sales": "ok"
}
[NOOP] customer_sales
  Strategy: algebraic_delta (Tier 1 (single))
  Status: Up to date; no pending changes.
```

**Alternative to step 3: a script.** To review the SQL, or to run it from your
own migration tool, generate it without connecting to a database (the schema
file is only parsed):

```sh run
python3 matview_sync.py --schema schema.sql --view views.sql --dialect postgres > install.sql
grep -c "CREATE TRIGGER" install.sql
```

```text output
11
```

(On PostgreSQL: five statement-level maintenance triggers — the `BEFORE`
bracket trigger plus the four `AFTER` triggers — the read-only trigger of the
reader view, and the same five inside the `DO` block that installs them on
every partition.)

```sh no-run
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f install.sql
```

A generated script does not include matview's catalog row or its backfill
coordination; prefer `--apply` when the database is live (see [Initial
population and backfill](#initial-population-and-backfill)).

**5. Operate.** From here on, writes to the source tables maintain the view
inside the writer's own transaction; applications read the view by its name.
Re-run `--check-drift` after schema changes, and `--repair` when it reports
anything but `ok` ([Checking drift and repairing](#checking-drift-and-repairing)).
Changing a view's definition and running `--apply` again replaces it
([Replacing a view](#replacing-a-view-and-changing-schemas)). The remaining
sections are reference: the [command line](#command-line-reference) in full,
the [SQL that is supported](#supported-sql), and what is
[guaranteed and refused](#guarantees-and-limitations).

## Command-line reference

### Modes

`matview_sync.py` is one command; flags select the operation. An optional
leading `diff` word is the same as `--diff`. When several are given, the first
that applies runs: `diff`, then `--check-drift` / `--repair`, then `--apply`,
then plain generation.

| Invocation | Needs | What it does |
| --- | --- | --- |
| `--view V --schema S` (optionally `--dialect`, `--engine-version`) | no database | Generate the install script for the views in `V` against the tables in `S`, print it on stdout. Nothing is executed. The dialect defaults to `sqlite`; pass `--dialect` for another engine. |
| `--view V --db D` | a database | The same, with the table definitions read from `D` (and the engine and version detected). Nothing is changed in `D`. |
| `--apply --db D --view V [--schema S]` | a database | Execute `S` (if given), then register the views in `V` in `D`: create the storage, triggers and reader view, and populate them (`--no-populate`, `--incremental-backfill` change that). An already registered view with a different definition is replaced when that is safe (exit code 3 otherwise). The generated script is also printed on stdout. |
| `diff --db D [--view V] [--schema S]` | a database or `--schema` | Show, per view, what `--apply` would do: `CREATE`, `REPLACE`, `ALTER`, `NOOP` or (with `--prune-removed`, for registered views missing from `V`) `DROP`. Changes nothing. Without `--view` the registered views are compared with themselves. Without `--db` every view in `V` is reported as `CREATE`. |
| `--check-drift --db D` | a database | Compare each registered view with the current tables and triggers; print a JSON object `{view: status}`. |
| `--repair --db D` | a database | Rebuild or repopulate every registered view from its base tables; print `{view: "repaired" or "rebuilt"}` (`rebuilt` when the base-table schema changed or triggers were missing). With `--check-drift` the drift report is printed first and the exit code is 0. |

There is no command to drop a view: see [Dropping a view](#dropping-a-view).

### Options

The table is generated from `python3 matview_sync.py --help`, which is the
source of truth for the option names and their one-line meaning. Notes on the
options that need more than one line follow it.

<!-- BEGIN GENERATED: cli-options -->
| Option | Meaning (the `--help` text) |
| --- | --- |
| `--schema SCHEMA` | Path to SQL file containing base table CREATE TABLE statements. |
| `--db DB` | Database path or DSN URL (sqlite:///..., postgresql://..., mysql://...). |
| `--view VIEW` | Path to SQL file or inline CREATE VIEW statement(s). |
| `--dialect DIALECT` | Target SQL dialect or engine spec (sqlite, postgres, mysql, mariadb, or versioned e.g. postgres:17). |
| `--engine-version ENGINE_VERSION` | Target engine and version (e.g. 'postgres:17', 'mysql:8.4', 'mariadb:11.4', 'sqlite:3.45'). |
| `--object-prefix OBJECT_PREFIX` | Prefix for generated database objects (default: __matview_). |
| `--index INDEXES` | Additional user index specification on the materialized view (repeatable). |
| `--no-populate` | Omit initial backfill statements from generated SQL. |
| `--incremental-backfill` | Generate or execute chunked incremental initial backfill statements. |
| `--batch-size BATCH_SIZE` | Batch size for --incremental-backfill (default: 500). |
| `--ignore-limitations` | Proceed with warning even if engine transparency limitations exist (except codes that need --accept-limitation). |
| `--accept-limitation CODE` | Accept one limitation code explicitly (repeatable). Required for codes that weaken the result contract, e.g. ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE (best-effort floating-point aggregates on PostgreSQL/MySQL/MariaDB) and MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX; --ignore-limitations does not cover them. |
| `--no-sqlite-without-rowid` | SQLite: keep the rowid on every matview-owned table (default: WITHOUT ROWID for narrow tables with a NOT NULL primary key; the row-width estimate cannot see real value sizes, so tables whose TEXT/BLOB values are large may be faster with a rowid). |
| `--sqlite-strict-backing` | SQLite: declare matview-owned backing/auxiliary tables STRICT where every column type is provably fixed (opt-in guard rail: it costs a few percent of write time and changes no result). |
| `--strict` | Fail compilation if a view cannot use Tier 1 ALGEBRAIC_DELTA maintenance. |
| `--check-drift` | Check registered views in --db for underlying base table schema drift. |
| `--repair` | Atomically reconcile/repair registered views in --db from base tables. |
| `--apply` | Apply the generated materialized view directly to --db. |
| `--diff` | Inspect pending trigger/table DDL changes against __matview_catalog before execution. |
| `--json` | Emit structured JSON diagnostics and diff output. |
| `--exit-code` | Make diff exit with code 1 if differences exist, 0 if no differences. |
| `--prune-removed` | Report DROP for registered views absent from declared view definitions. |
<!-- END GENERATED: cli-options -->

- `--view` takes a file name or inline SQL (a value starting with `CREATE`). It
  may hold several `CREATE VIEW` statements, and `CREATE INDEX` statements on a
  view (or use `--index`).
- `--db` takes a SQLite file name, `sqlite:///path`, `postgresql://...`,
  `mysql://...` or `mariadb://...`.
- `--accept-limitation` is the only way to accept the four per-code opt-ins
  ([Per-code opt-ins](#per-code-opt-ins-that-weaken-the-guarantee));
  `--ignore-limitations` covers the ordinary limitations only
  ([Overriding a limitation](#overriding-a-limitation)).
- `--prune-removed` makes `diff` report `DROP` for registered views missing from
  `--view`; the CLI cannot apply a drop ([Dropping a view](#dropping-a-view)).
- `--incremental-backfill` and `--batch-size`: [Initial population and
  backfill](#initial-population-and-backfill).
- `--no-sqlite-without-rowid` and `--sqlite-strict-backing`: [Tables matview
  creates](#tables-matview-creates).

### Output and exit codes

- Generation and `--apply` print the script on stdout, and nothing else there.
  Diagnostics go to stderr: warning-level diagnostics (the strategy fallbacks and relaxed modes that
  carry a code) as a Python `MatviewDiagnosticWarning` whose message reads `[CODE] view V: exact
  result required: falling back to strategy <name>. Why: ... Cost: ... To change
  it: ...` (or `relaxed result allowed: using strategy <name>`); recommendations
  as `NOTE ...` lines, or with `--json` as one JSON document
  `{"recommendations": [...]}`. Exit code 0 in both cases. A refusal prints
  `WARNING: Refusing to create materialized view ...` with one
  `[CODE] description Mitigation: ...` line per limitation and the options that
  override them, and exits with 2.
- `diff` prints a text report (`=== Matview Diff ===`, one block per view with its
  strategy, selection and fallback reason, performance notes, pending changes,
  then a summary line) or, with `--json`, an object with `summary` (`counts` per
  action, `has_changes`, `total_views`) and `views`, keyed by view name; each view has
  `view_name`, `action`, `status`, `summary`, `has_changes`, `strategy`, `current_strategy`,
  `signature_hash`, `current_signature_hash`, `diagnostics` (`strategy`, `tier`,
  `selection_reason`, `fallback_reason`, `algebraic_mode`, `is_incremental`, `engine_limitations`,
  `backing_table`, `auxiliary_tables`, `reader_view`, `triggers`, `indexes` and
  `details` with the base-index recommendations and performance notes),
  `pending_changes` and `pending_ddls`.
- `--check-drift` and `--repair` always print JSON (`--json` changes nothing):
  an object mapping each view name to its status. The statuses are listed in
  [Checking drift and repairing](#checking-drift-and-repairing).

```sh run
python3 matview_sync.py diff --db app.db --view views.sql --json | python3 -c '
import json, sys
d = json.load(sys.stdin)
print(sorted(d))
print(sorted(d["summary"]))
print(sorted(d["views"]["customer_sales"]))
print(d["views"]["customer_sales"]["diagnostics"]["strategy"])
'
```

```text output
['summary', 'views']
['counts', 'has_changes', 'total_views']
['action', 'current_signature_hash', 'current_strategy', 'diagnostics', 'has_changes', 'pending_changes', 'pending_ddls', 'signature_hash', 'status', 'strategy', 'summary', 'view_name']
algebraic_delta
```

Exit codes:

<!-- BEGIN GENERATED: exit-codes -->
| Exit code | Meaning |
| --- | --- |
| 0 | Success (also `diff` without `--exit-code`). |
| 1 | `--check-drift` found a view that is not `ok` (and `--repair` was not given), or `diff --exit-code` found pending changes. |
| 2 | Usage error, compilation error (`ERROR: ...`), or a refusal (`WARNING: Refusing ...`, `--strict`). |
| 3 | A published view cannot be replaced safely; the message says why. |
| 4 | The connection's transaction cannot be owned. |
<!-- END GENERATED: exit-codes -->

## Supported SQL

Input is one or more `CREATE VIEW name AS SELECT ...` (or `WITH ...`)
statements in the target dialect, parsed with `sqlglot`. A view that does not
compile is rejected with an error; it is never installed in a degraded form.
What is refused, and why, is in [Refusals](#refusals); what is accepted only
best-effort is in [Per-code opt-ins](#per-code-opt-ins-that-weaken-the-guarantee).

### Features and their strategies

Each row is one representative view, compiled by the real command line for the
engine and version in the column header (the table is regenerated and checked by
the documentation tests, so it describes what the compiler does today). A cell
is the maintenance tier ([Maintenance strategies and
tiers](#maintenance-strategies-and-tiers)), `refused (CODE)` when registration
is refused with that [limitation code](#diagnostics-catalog), `not supported`
when the compiler rejects the shape, and `n/a` when the engine has no such SQL.
Every MySQL/MariaDB view additionally needs `--ignore-limitations` (code
`MYSQL_NO_TRUNCATE_TRIGGER`, see [Refusals](#refusals)); the table is compiled
with that option. A row is a summary, not a promise that every syntactic variant
of the feature gets the same tier: `diff` reports the tier of your own view.

<!-- BEGIN GENERATED: features -->
**Aggregates (single table, `GROUP BY`)**

| Feature | SQLite 3.46 | PostgreSQL 17 | MySQL 8.4 | MariaDB 11.8 |
| --- | --- | --- | --- | --- |
| `COUNT(*)`, `COUNT(col)` | tier 1 | tier 1 | tier 1 | tier 1 |
| `SUM`, `AVG` of integers | tier 1 | tier 1 | tier 1 | tier 1 |
| `MIN`, `MAX` | tier 1 | tier 1 | tier 1 | tier 1 |
| `SUM`/`AVG` of approximate values (`DOUBLE`) | tier 1 | refused (`ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE`) | refused (`ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE`, `MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX`) | refused (`ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE`, `MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX`) |
| `COUNT(DISTINCT x)`, `SUM(DISTINCT x)` | tier 1 | tier 1 | tier 1 | tier 1 |
| `VAR_POP`, `STDDEV_POP` (integer argument) | tier 1 | tier 1 | refused (`ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE`, `MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX`) | refused (`ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE`, `MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX`) |
| `BIT_AND`, `BIT_OR` | n/a | tier 1 | tier 1 | tier 1 |
| `BOOL_AND`, `BOOL_OR` | n/a | tier 1 | n/a | n/a |
| `FILTER (WHERE ...)` | tier 1 | tier 1 | n/a | n/a |
| `HAVING` | tier 1 | tier 1 | tier 1 | tier 1 |
| Aggregate without `GROUP BY` | tier 1 | tier 1 | tier 1 | tier 1 |
| Group by an expression | tier 1 | tier 1 | tier 1 | tier 1 |
| String aggregate, unordered | tier 3 | tier 3 | tier 3 | tier 3 |
| String aggregate, `ORDER BY` the primary key | tier 2 | tier 2 | tier 2 | tier 2 |
| `ARRAY_AGG` / JSON array aggregate, ordered by the primary key | tier 2 | tier 2 | n/a | tier 2 |
| `PERCENTILE_CONT` (ordered-set aggregate) | n/a | tier 2 | n/a | n/a |
| `ROLLUP` | n/a | tier 3 | tier 3 | tier 3 |
| `GROUPING SETS` | n/a | tier 3 | n/a | n/a |

**Joins**

| Feature | SQLite 3.46 | PostgreSQL 17 | MySQL 8.4 | MariaDB 11.8 |
| --- | --- | --- | --- | --- |
| `INNER JOIN` with an aggregate | tier 1 | tier 1 | tier 1 | tier 1 |
| `CROSS JOIN` with an aggregate | tier 1 | tier 1 | tier 1 | tier 1 |
| `LEFT JOIN` with an aggregate | tier 2 | tier 2 | tier 2 | tier 2 |
| `RIGHT JOIN` with an aggregate | tier 2 | tier 2 | tier 2 | tier 2 |
| `FULL JOIN` with an aggregate | tier 2 | tier 2 | n/a | n/a |
| Join projection (no aggregate) | tier 3 | tier 3 | tier 3 | tier 3 |
| Self-join with an aggregate | tier 2 | tier 2 | tier 2 | tier 2 |

**Projections and filters**

| Feature | SQLite 3.46 | PostgreSQL 17 | MySQL 8.4 | MariaDB 11.8 |
| --- | --- | --- | --- | --- |
| Projection of a table with a primary key | tier 1 | tier 1 | tier 1 | tier 1 |
| Projection of a table without a primary key | tier 3 | tier 3 | tier 3 | tier 3 |
| `SELECT DISTINCT` | tier 1 | tier 1 | tier 1 | tier 1 |
| `ORDER BY ... LIMIT` | tier 3 | tier 3 | tier 3 | tier 3 |

**Window functions**

| Feature | SQLite 3.46 | PostgreSQL 17 | MySQL 8.4 | MariaDB 11.8 |
| --- | --- | --- | --- | --- |
| `ROW_NUMBER()` with `PARTITION BY` | tier 2 | tier 2 | tier 2 | tier 2 |
| `SUM() OVER` with `PARTITION BY` | tier 2 | tier 2 | tier 2 | tier 2 |
| `RANK()` without `PARTITION BY` | tier 3 | tier 3 | tier 3 | tier 3 |

**Set operations**

| Feature | SQLite 3.46 | PostgreSQL 17 | MySQL 8.4 | MariaDB 11.8 |
| --- | --- | --- | --- | --- |
| `UNION` | tier 1 | tier 1 | tier 1 | tier 1 |
| `UNION ALL` projection | tier 1 | tier 1 | tier 1 | tier 1 |
| Aggregate over `UNION ALL` | tier 1 | tier 1 | tier 1 | tier 1 |
| `INTERSECT` | tier 1 | tier 1 | tier 1 | tier 1 |
| `EXCEPT` | tier 1 | tier 1 | tier 1 | tier 1 |

**CTEs and subqueries**

| Feature | SQLite 3.46 | PostgreSQL 17 | MySQL 8.4 | MariaDB 11.8 |
| --- | --- | --- | --- | --- |
| Simple CTE | tier 1 | tier 1 | tier 1 | tier 1 |
| Derived table | tier 1 | tier 1 | tier 1 | tier 1 |
| Subquery in `WHERE` (`IN`) | tier 3 | tier 3 | tier 3 | tier 3 |
| `EXISTS` subquery | tier 3 | tier 3 | tier 3 | tier 3 |
| Scalar subquery in the select list | tier 3 | tier 3 | tier 3 | tier 3 |
| `HAVING` with an aggregate subquery | tier 2 | tier 2 | tier 2 | tier 2 |
| CTE that aggregates, joined to another table | tier 3 | tier 3 | tier 3 | tier 3 |
| Derived table that aggregates | tier 3 | tier 3 | tier 3 | tier 3 |
| Recursive CTE | tier 3 | tier 3 | tier 3 | tier 3 |

**Expressions**

| Feature | SQLite 3.46 | PostgreSQL 17 | MySQL 8.4 | MariaDB 11.8 |
| --- | --- | --- | --- | --- |
| `CASE`, `COALESCE`, arithmetic in a group key | tier 1 | tier 1 | tier 1 | tier 1 |
| Nullable group key | tier 1 | tier 1 | tier 1 | tier 1 |
| Text group key | tier 1 | tier 1 | tier 1 | tier 1 |
| Nondeterministic function (`RANDOM()`, `RAND()`) | refused (`NONDETERMINISTIC_EXPR`) | refused (`NONDETERMINISTIC_EXPR`) | refused (`NONDETERMINISTIC_EXPR`) | refused (`NONDETERMINISTIC_EXPR`) |
<!-- END GENERATED: features -->

### Aggregates and fallbacks

How aggregates beyond the plain algebraic ones are maintained, what result types
the backing columns get, and how user-defined functions are classified.

- A group-scoped recompute is exact only when the aggregate's result is a
  function of the group's rows, because it reads them through a different plan
  than the live view; otherwise the whole original query is re-run. On
  PostgreSQL the full refresh plans the original query afresh at every refresh
  (PL/pgSQL `EXECUTE`, never a cached plan), so it follows the statistics and
  planner settings (`enable_hashagg`, `work_mem`, ...) current at the write; it
  still runs serially (an `INSERT` never gets a parallel plan) while a read of a
  large table may aggregate in parallel. A plan-dependent result (the element
  order of an unordered `STRING_AGG`/`ARRAY_AGG`, the last bits of a
  floating-point sum) can therefore still change in the live view without a
  write when the plan changes (`ANALYZE`, autovacuum's auto-analyze, another
  setting): the view follows at the next write to its tables. The full
  refresh serializes every writer of the view's tables on the refresh, and
  concurrent MySQL/MariaDB writers can deadlock (error 1213: retry); the
  diagnostic's cost says so.
- The backing column gets the aggregate's native result type (PostgreSQL
  polymorphic aggregates drop the argument's type modifier, as natively, and
  `ARRAY_AGG` is stored as an array); on PostgreSQL `COALESCE(<agg>, '<literal>')` and a
  `CASE` whose non-NULL results share one type are typed from the aggregate.
  When the native result type of an expression over an aggregate without an
  algebraic rule cannot be determined (a user-defined aggregate on PostgreSQL,
  another compound expression over one on PostgreSQL/MySQL), registration is
  refused with a hint to wrap it in `CAST(... AS <type>)`; matview does not
  store a guessed type.
- Function names that sqlglot does not model and that are not built-in
  aggregates (user-defined aggregates and functions) are classified at
  registration through the engine catalog: aggregates are routed as above (full
  refresh, or group-scoped recompute with a total aggregate-level `ORDER BY`),
  scalar functions keep their maintenance with their native result type
  (SQLite: no column affinity), a name the catalog does not know at all, or one
  classified both ways within one view, is refused; overload sets mixing
  aggregates and functions, and names whose catalog cannot be read, get the
  exact full refresh (never a guess). Lookups resolve like the engine:
  schema/database qualifiers are honoured, PostgreSQL matches argument counts
  with DEFAULT and VARIADIC parameters, and unqualified MySQL/MariaDB built-ins
  (`CRC32`, ...) need no lookup because they take precedence over stored and
  loadable functions. PostgreSQL and SQLite let user functions shadow built-ins
  (a `public.md5(int)` aggregate, an application `create_aggregate("max", ...)`):
  such names, and names whose overloads mix aggregates and functions, get the
  exact full refresh.
- Where the catalog cannot be read (a MySQL/MariaDB user without access to
  `performance_schema`/`mysql.func`/`mysql.proc`, a SQLite driver without
  `PRAGMA function_list`), and in offline generation, a call of a function that
  is neither modelled nor a known built-in may be an aggregate or a scalar: the
  view gets the always-exact full refresh of the original query, announced as
  `UNCLASSIFIED_FUNCTION_FULL_REFRESH` (offline, PostgreSQL/MySQL need a `CAST`
  to type such a column). The result type of any select item calling such a
  function (window functions, CTEs, `FILTER`, compound expressions included) is
  taken from the server: PostgreSQL types of a temporary view, MySQL/MariaDB
  result-set metadata.
- Order-sensitive aggregates the planner already recognizes (`GROUP_CONCAT`,
  `STRING_AGG`, `ARRAY_AGG`, `json_group_*`) keep the group-scoped recompute
  when the call has an `ORDER BY` that is a total order of the input rows (it
  covers the primary key of every source; a source joined on its whole key to a
  covered one counts as covered). Otherwise, as with every order-sensitive
  aggregate (including window aggregates whose window `ORDER BY` is not total),
  the element order is plan-dependent, so they get the exact full refresh
  (`ORDER_SENSITIVE_AGGREGATE_FULL_REFRESH`) unless
  `--accept-limitation AGGREGATE_ORDER_NOT_REPRODUCIBLE` accepts the scoped
  recompute's element order (`relaxed result allowed: using strategy
  group-scoped recompute`; separate from the floating-point code
  `ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE`).

Some tier-1 aggregates still read the source table for the affected group:
`MIN`/`MAX`/`BIT_AND`/`BIT_OR` when a value is removed, and on SQLite
`SUM`/`TOTAL`/`AVG` over non-integer values (see
[Floating-point aggregates on PostgreSQL and MySQL/MariaDB](#floating-point-aggregates-on-postgresql-and-mysqlmariadb)).
For `MIN(col)`/`MAX(col)` over a plain column of a single-table view grouped by
plain columns, the base-index recommendations (`diff --json`:
`diagnostics.details.base_index_recommendations`) name `(group columns..., col)`:
with it, removing a group's current extreme is one index probe instead of a scan
of the group (one-off measurement per extreme delete, net of the bare DELETE,
recorded in `test_minmax_group_arg_index.py`: SQLite 1967 -> 3 us with `(g)` vs
`(g, v)`, PostgreSQL 1072 -> 519, MySQL 8.4 17060 -> ~0, MariaDB 11.8 7765 ->
311). Without it `diff` (text and JSON) carries a `minmax_extreme_recompute`
performance note with the `CREATE INDEX` statement. Expression and join arguments keep the group-key index. No
`(group, arg)` index is recommended (the note says why) where creating or
keeping it could fail or change results: on PostgreSQL for argument types whose
values can exceed the 2704-byte btree row limit (`TEXT`, unbounded or long
`VARCHAR`, `BYTEA`, `JSONB`, unconstrained `NUMERIC`, arrays); on MySQL/MariaDB
for character arguments (they compare under a collation) and for keys longer
than InnoDB's 3072 bytes.

### Group keys and collations

A view stores one row per group of its key (`GROUP BY`, `DISTINCT`, set
operations, window partitions). Grouping uses the key type's equality, under
which values can be equal but print differently, and printing depends on
session settings. When a key is nullable (the backing table then identifies a
group by a text primary key) and for the per-group locks of group-scoped
views, each key value is mapped to a canonical text by a per-view function
(`__matview_key_<view>`):

- `NUMERIC`/`money`: trailing fractional zeros removed (1.0, 1.00 and 1 are
  one group); `REAL`/`DOUBLE PRECISION`: 0 and -0 are one group, every NaN is
  one group, other values by their exact binary value (independent of
  `extra_float_digits`);
- `DATE`, `TIMESTAMP`, `TIMESTAMPTZ` (as UTC), `INTERVAL` (its comparison
  span, so `'1 day'` and `'24 hours'` are one group), `BYTEA`: independent of
  `DateStyle`, `TimeZone`, `IntervalStyle` and `bytea_output`;
- `citext`: lowercase; `JSONB`: numbers normalized and object keys sorted;
  arrays, ranges and multiranges: element-wise; other base and enum types:
  their text.
- Multiranges and named composite types are canonicalized recursively (field
  by field); anonymous `record` keys and other pseudo-types are refused at
  registration (SQLSTATE 0A000).
- Nondeterministic collations (PostgreSQL 12+, for example case-insensitive
  ICU collations) make distinct strings equal, so no stored value identifies
  their group: a view that groups, deduplicates, partitions or takes
  `MIN`/`MAX` and mentions a column with such a collation, or names one after
  `COLLATE`, is refused at registration (SQLSTATE 0A000). The check is by
  name in the view text, so it can also refuse a view that only filters on
  such a column ([Support Nondeterministic Collations](TODO.md)).

- Group keys follow the grouped expression's collation: values the engine groups
  together (SQLite `COLLATE NOCASE`/`RTRIM`, MySQL/MariaDB case-/accent-insensitive
  and PAD SPACE collations, including the servers' defaults) share one group, and the
  displayed spelling is a spelling of a current member (SQL leaves which one open).
  Keeping it so costs a read of the group's base rows by key value when a deleted
  or updated row supplied the stored spelling, so such views add the group-key
  columns to the base-index recommendations (reason `group_key_spelling_refresh`).
  Only keys whose equal values are byte-identical (MySQL `binary`/`utf8mb4_0900_bin`,
  MariaDB `*_nopad_bin`, SQLite `BINARY`, every PostgreSQL deterministic collation)
  need no refresh and no index.
  The collation of an expression is derived from the engine's rules (SQLite: columns,
  explicit `COLLATE`, `CAST`/unary `+`/parentheses; MySQL/MariaDB: the server's own
  `WEIGHT_STRING` of any character-valued expression, pad-normalised per engine).
  Shapes whose key cannot be kept exact incrementally run as a full refresh of the
  original query (exact by construction) with the announced diagnostic
  `COLLATION_KEY_FALLBACK` (`exact result required: falling back to strategy full
  refresh of the original query`): de-duplicating set operations (`UNION`, `INTERSECT`,
  `EXCEPT`) over collation-sensitive text columns (their displayed spelling is not
  refreshed incrementally; `DISTINCT`, `COUNT(DISTINCT ...)` and `GROUP BY` keep the
  spelling a current member row has), SQLite user-registered collations, expressions
  whose character collation is not known, UNION ALL aggregates keyed by an
  expression, MariaDB's multi-level collations (`uca1400_*_ai_cs`, the PAD SPACE `uca1400_*_as_ci`/`_as_cs`, `*_thai_520_w2`, and the `cp*_czech_cs`/`latin*_czech_cs` Czech collations),
  MEDIUMTEXT/LONGTEXT group columns on MySQL/MariaDB, and **MySQL PAD SPACE UCA
  collations** (`utf8mb4_unicode_ci`, `utf8mb4_unicode_520_ci`, the language
  collations such as `utf8mb4_danish_ci`, and the `utf8mb3`/`ucs2`/`utf16`/`utf32`
  equivalents; a common server default). There MySQL itself groups plan-dependently:
  `'a'` and `'a'` plus an ideographic space or NBSP are one group when GROUP BY/DISTINCT
  walk an index on the column and two groups otherwise (and with `COUNT(DISTINCT)`), so
  the original view has no single result for such values and no group key can
  reproduce it. Declare the column (or `GROUP BY x COLLATE ...`) with a collation
  that has no such plan dependence to keep the view incremental: any
  `utf8mb4_0900_*` collation (MySQL's default), `utf8mb4_general_ci`,
  `utf8mb4_bin`, or `latin1_*` (see TODO.md, "Group keys follow the grouped
  expression's collation", for the incremental follow-ups).

### Numeric aggregates and types

- PostgreSQL and MySQL/MariaDB: integer and `DECIMAL`/`NUMERIC` `SUM`/`AVG`
  (and PostgreSQL `VAR`/`STDDEV` of them, computed in `NUMERIC`) are
  maintained exactly (PostgreSQL sums of variable-scale `NUMERIC` are
  recomputed, because numeric addition keeps the largest display scale).
- `SUM`/`AVG` of approximate values (`REAL`/`DOUBLE`/`FLOAT`) are refused on
  PostgreSQL and MySQL/MariaDB unless explicitly accepted: [Floating-point
  aggregates on PostgreSQL and
  MySQL/MariaDB](#floating-point-aggregates-on-postgresql-and-mysqlmariadb).
  SQLite maintains them exactly: [SUM, TOTAL, AVG and
  VAR/STDDEV](#sum-total-avg-and-varstddev).
- Types of backing columns, group keys and collations: [Group keys and
  collations](#group-keys-and-collations).

## Guarantees and limitations

### Refusals

`matview` installs a view only when it can keep the [guarantee](#the-guarantee)
for it. Otherwise nothing is installed and the command exits with code 2. Two
messages exist, both on stderr:

- `ERROR: ...`: the input cannot be compiled (invalid or unsupported SQL).
- `WARNING: Refusing to create materialized view ...`: the view or the engine has
  a known limitation that would break the guarantee. It has one line per
  limitation, `[CODE] description Mitigation: <the suggested fix>`, and a last
  line naming the option that overrides each kind (`--ignore-limitations` for
  ordinary limitations, `--accept-limitation CODE` for the per-code ones;
  [Overriding a limitation](#overriding-a-limitation)).

Causes, most common first:

- Invalid input: unknown tables or columns, a non-aggregated column missing
  from `GROUP BY`, a view name that collides with a table, an invalid index
  specification (`ERROR: ...`).
- `--strict` and a view that would not use `algebraic_delta` (`WARNING: View
  ... cannot be compiled with Tier 1 ALGEBRAIC_DELTA maintenance ...`).
- A function the target engine does not define with a known meaning (`ERROR:
  ...`, also with `--ignore-limitations`). `VARIANCE`, `STDDEV` and `STD` are
  bound to each engine's own definition: sample statistics on PostgreSQL
  (`VAR_SAMP`, `STDDEV_SAMP`), population statistics on MySQL/MariaDB
  (`VAR_POP`, `STDDEV_POP`). PostgreSQL has no `STD`, and SQLite has none of
  the three, so they are refused there; use
  `VAR_POP`/`VAR_SAMP`/`STDDEV_POP`/`STDDEV_SAMP`. On MariaDB it is also raised
  for `VAR_*`/`STDDEV_*` results the view cannot reproduce exactly: window
  statistics, and statistics over exact (integer/`DECIMAL`) or `FLOAT(M,D)`
  arguments anywhere except as a whole top-level projected aggregate of a
  single query (also not in `HAVING`; MariaDB fixes their decimals and rounds
  results to them). Some exact shapes are refused conservatively too (`SELECT
  DISTINCT`, `ORDER BY ... LIMIT`, a parenthesized `(VARIANCE(x))`). Cast the
  argument to `DOUBLE` to keep such shapes.
- A limitation of the view or of the engine. Each has a code:

| Code | Raised when | Why |
| --- | --- | --- |
| `NONDETERMINISTIC_EXPR` | The view uses `RANDOM()`, `NOW()`, `CURRENT_TIMESTAMP`, `UUID()` and similar. | The value would be frozen at write time. |
| `MYSQL_NO_TRUNCATE_TRIGGER` | Every view on MySQL/MariaDB. | `TRUNCATE TABLE` bypasses triggers there. |
| `MYSQL_FK_CASCADE_NO_TRIGGER` | A source table on MySQL/MariaDB has a foreign key with a `CASCADE`, `SET NULL` or `SET DEFAULT` action. | InnoDB cascades do not fire triggers. |
| `SQLITE_VERSION_NO_WINDOW_FUNC`, `MYSQL_VERSION_NO_WINDOW_FUNC` | Window functions on an engine version without them. | The query cannot run there. |
| `POSTGRES_VERSION_NO_STATEMENT_TRIGGERS` | A PostgreSQL target older than 11. | Maintenance uses statement-level triggers with transition tables. |
| The [per-code opt-ins](#per-code-opt-ins-that-weaken-the-guarantee) | Floating-point aggregates on PostgreSQL and MySQL/MariaDB (`ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE`); a recompute that cannot be made race-free or needs a missing group index (the other codes). | Their result depends on the plan's row order. Accepted one code at a time. A string/array/JSON aggregate without a total `ORDER BY` is not refused: it gets an exact full refresh, and `AGGREGATE_ORDER_NOT_REPRODUCIBLE` only relaxes that. |

More refusals that carry no limitation code: [group keys and
collations](#group-keys-and-collations) (`SQLSTATE 0A000` on PostgreSQL),
[partitions and inheritance](#postgresql), and [logical-replication
subscribers](#dml-and-trigger-interactions).

The `customer_sales` view of the quick start is accepted for SQLite, refused for
MySQL, and installable on MySQL only with the explicit override:

```sh run
python3 matview_sync.py --schema schema.sql --view views.sql --dialect mysql 2> refusal.txt || echo "exit code $?"
grep -o '^  - \[[A-Z_]*\]' refusal.txt
python3 matview_sync.py --schema schema.sql --view views.sql --dialect mysql --ignore-limitations 2> warning.txt | grep -c 'CREATE TRIGGER'
grep -o 'EngineLimitationWarning: Proceeding' warning.txt
```

```text output
exit code 2
  - [MYSQL_NO_TRUNCATE_TRIGGER]
3
EngineLimitationWarning: Proceeding
```

### Overriding a limitation

`--ignore-limitations` installs the view anyway and prints an
`EngineLimitationWarning` on stderr. The guarantee then holds only as long as
the application never performs the operation the limitation names (for
`MYSQL_NO_TRUNCATE_TRIGGER`: never `TRUNCATE` a source table; use `DELETE`). On
MySQL/MariaDB every view currently needs this opt-in.

The four [per-code opt-ins](#per-code-opt-ins-that-weaken-the-guarantee) weaken
the result contract itself, so `--ignore-limitations` does not override them: name each one with
`--accept-limitation CODE` (repeatable). The codes a view was installed with
are stored in its catalog row, bound to that definition (a different
definition under the same name needs its own explicit acceptance; a stored
record that does not match the stored definition accepts nothing); later
`--apply` and `--repair` runs reuse them (an explicit `--accept-limitation`
replaces them). `--repair` never overrides a per-code limitation that is not
stored with the view: if a schema change makes the definition need one (for
example a `DECIMAL` column becomes `DOUBLE`), the rebuild is refused and
`--check-drift` reports the view as `invalid`.

### Per-code opt-ins that weaken the guarantee

These four limitation codes weaken the result guarantee (best-effort instead of
exact), so only `--accept-limitation CODE` accepts them, one code at a time, and
`--ignore-limitations` never does. A relaxed view is announced with `relaxed
result allowed: using strategy <name>`.

| Code | Accepting it means |
| --- | --- |
| `ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE` | A floating-point aggregate on PostgreSQL, MySQL or MariaDB is maintained best-effort: a recompute in a fixed scan order, equal to the live view only when it evaluates in that order. See [Floating-point aggregates on PostgreSQL and MySQL/MariaDB](#floating-point-aggregates-on-postgresql-and-mysqlmariadb). |
| `AGGREGATE_ORDER_NOT_REPRODUCIBLE` | The element order of a string/array/JSON aggregate without a total `ORDER BY` follows the group recompute, not necessarily the live view's plan. |
| `ORDER_SENSITIVE_AGGREGATE_NO_RACE_FREE_RECOMPUTE` | An order-sensitive recompute that cannot be made race-free is installed anyway. |
| `MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX` | A per-group recompute on MySQL/MariaDB without an index on the `GROUP BY` columns (concurrent writers can deadlock). |

### Floating-point aggregates on PostgreSQL and MySQL/MariaDB

- PostgreSQL and MySQL/MariaDB: `SUM`/`AVG` over approximate values
  (`REAL`/`DOUBLE`/`FLOAT`, or any argument not provably integer/fixed-point)
  and `VAR_*`/`STDDEV_*` (PostgreSQL: over approximate arguments; MySQL/MariaDB:
  computed in `DOUBLE` for every argument type) are **refused by default in every shape**
  (`ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE`). Their result depends on the
  order in which the original view's plan reads the rows, and that order is not
  a function of the data. Measured natively with the rows 1.5, 1e16, -1e16:

  | Plan of the original view | Engines | Original view | Fixed (scan / primary-key) order |
  | --- | --- | --- | --- |
  | `SUM(x) ... WHERE y < 10` through an index on `y` (global and grouped) | PostgreSQL 18, MySQL 8.4, MariaDB 10.11 | 1.5 | 2.0 |
  | Parallel aggregate (default `max_parallel_workers_per_gather`, 600k rows) | PostgreSQL 18 | varies between runs | 2.0 |
  | Sort + GroupAggregate instead of HashAggregate | PostgreSQL 15/18 | 1 ulp off (`VAR_SAMP`) | |

  Window `SUM`/`AVG` (`OVER (...)`), joins, `UNION ALL` and `DISTINCT` mixes
  are refused the same way.

- Opt-in (`--accept-limitation ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE`,
  plus the other codes the refusal names): **best effort**, never exact in
  general. Per engine:

  | | PostgreSQL 15/18 | MySQL 8.4/9.7, MariaDB 10.11/11.8/12.3 |
  | --- | --- | --- |
  | Default | refused | refused |
  | Single table (grouped, global, `WHERE`, `HAVING`, `DISTINCT`) | each affected group recomputed after its row lock, in sequential-scan order (`AGG(x ORDER BY ctid)`), race-free | each affected group recomputed with a locking read (`LOCK IN SHARE MODE`) after `BEFORE` triggers lock the group row, race-free; grouped views also need `MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX` accepted, or a group-key index |
  | Equal to the original view when | it runs a serial sequential scan feeding HashAggregate (the tests pin `enable_indexscan/indexonlyscan/bitmapscan/sort = off`, `max_parallel_workers_per_gather = 0`) | both it and the recompute read the group in primary-key order: no index usable for a `WHERE` column (the recompute's own locking read may use it and then reads in that index's order), small tables |
  | Joins, windows | not race-free: `ORDER_SENSITIVE_AGGREGATE_NO_RACE_FREE_RECOMPUTE` must be accepted too; values can drift until `--repair` | same, also for `UNION ALL` |

  Other known differences under the opt-in: PostgreSQL `CLUSTER` and other
  table rewrites reorder rows without firing triggers (run `--repair`);
  on MySQL (not MariaDB) a group whose values are all `-0.0` sums to `-0.0` or
  `0.0` depending on the grouping plan.
- Opt-in costs. PostgreSQL: one recompute per affected group and write,
  O(rows in the group) with the group-key index; a view without `GROUP BY`
  re-reads and sorts the whole table by `ctid` on every write.
  MySQL/MariaDB: the same recompute, plus:
  - Deadlocks: writers lock the group row and then read the group with a
    locking read, so transactions that write several groups in different
    orders deadlock more often than with plain incremental sums. InnoDB rolls
    one transaction back with error 1213; applications must retry it. Measured
    with 4 concurrent writers and 600 single-write transactions, the group-key
    index present: about 1 deadlock per 600 (without the index: 135 on MySQL
    9.7, 28 on MariaDB 10.11). Independent mixed workloads on MySQL 8.4 and
    MariaDB measured between 96 and 364 per 600 (recorded in `TODO.md`), so
    rates are workload-specific.
    A chunked backfill of an opted-in grouped float view can abort with 1213; it
    fails closed (`backfill_incomplete`) and is not retried. These figures come
    from live-server measurements and are not reproduced by the documentation tests.
  - Memory: every trigger that reads the source table makes a statement open
    another instance of that table, and the server parses all of the table's
    triggers for each instance, so parsed trigger memory per session grows
    with the square of the number of opted-in views on one table. MySQL 8.4,
    `SUM(x + i) ... GROUP BY g` views on one table, one `UPDATE`, retained
    per session: 10 views 106.7 MiB (exact-typed views: 4.6), 20 views
    405.0 MiB (exact: 9.3); every pooled connection keeps its own copy. Keep
    such views per source table to a handful
    ([Share Float-Recompute Triggers Per Table on MySQL/MariaDB](TODO.md)).
- Test coverage of the opt-in: the differential tests compare the floating-point
  aggregate columns of opted-in views only for NULL-ness and type; exactness of
  the opt-in is asserted only under the pinned plans above.

The refusals and the opt-in, from the command line (the three schema files hold
the same `readings` table for PostgreSQL, MySQL, and MySQL with an index on the
group key):

```sql file=float_pg.sql
CREATE TABLE readings (id BIGINT PRIMARY KEY, sensor INT NOT NULL, value DOUBLE PRECISION);
```

```sql file=float_mysql.sql
CREATE TABLE readings (id BIGINT PRIMARY KEY, sensor INT NOT NULL, value DOUBLE);
```

```sql file=float_mysql_indexed.sql
CREATE TABLE readings (id BIGINT PRIMARY KEY, sensor INT NOT NULL, value DOUBLE);
CREATE INDEX ix_sensor ON readings (sensor);
```

```sh run
GROUPED="CREATE VIEW per_sensor AS SELECT sensor, SUM(value) AS total FROM readings GROUP BY sensor"
OVERALL="CREATE VIEW overall AS SELECT COUNT(*) AS n, SUM(value) AS total FROM readings"
# Print the limitation codes a refusal names, or "installed".
codes() { out=$(python3 matview_sync.py "$@" 2>&1 >/dev/null || true); c=$(printf '%s\n' "$out" | grep -o '^  - \[[A-Z_]*\]' | tr -d ' -' | paste -sd, - || true); echo "${c:-installed}"; }
echo "PostgreSQL, grouped:    $(codes --dialect postgres --schema float_pg.sql --view "$GROUPED")"
echo "PostgreSQL, ungrouped:  $(codes --dialect postgres --schema float_pg.sql --view "$OVERALL")"
echo "PostgreSQL, --ignore-limitations: $(codes --dialect postgres --schema float_pg.sql --view "$OVERALL" --ignore-limitations)"
echo "PostgreSQL, accepted:   $(codes --dialect postgres --schema float_pg.sql --view "$OVERALL" --accept-limitation ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE)"
echo "MySQL, no index:        $(codes --dialect mysql --schema float_mysql.sql --view "$GROUPED" --ignore-limitations)"
echo "MySQL, group index:     $(codes --dialect mysql --schema float_mysql_indexed.sql --view "$GROUPED" --ignore-limitations)"
```

```text output
PostgreSQL, grouped:    [ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE]
PostgreSQL, ungrouped:  [ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE]
PostgreSQL, --ignore-limitations: [ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE]
PostgreSQL, accepted:   installed
MySQL, no index:        [ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE],[MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX]
MySQL, group index:     [ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE]
```

### Operations that bypass maintenance

Some trigger-bypassing operations are not detected and not refused: `INSERT OR
REPLACE`/`REPLACE` on a SQLite connection whose `PRAGMA recursive_triggers` is
off (see [SQLite writer connections](#writer-connections)), and other
engine features that skip triggers (see
[Close Unsafe DML Paths That Bypass Trigger-Based Maintenance](TODO.md)). On
MySQL/MariaDB, a session that sets the maintenance-bypass variable
`@__matview_skip_triggers` is still maintained unless it also holds the
per-connection named lock `__matview_bypass:<connection id>`; this guards
against accidental bypass (a stale flag on a pooled connection, copied code),
it is not a security boundary or access control: any session that takes that
lock as well bypasses maintenance (see [Bulk
changes](docs/internal-api.md#bulk-changes)). The tested per-engine list is in
[DML and trigger interactions](#dml-and-trigger-interactions).

### Known limitations

Each item names its entry in [TODO.md](TODO.md), which has the details.
Correctness gaps (the materialized view can differ from the original view):

- [Race-Free Recomputation for the Remaining Recomputed Aggregates (stale snapshot after a row-lock wait)](TODO.md) (MySQL/MariaDB untested; PostgreSQL closed)
- [Model MySQL/MariaDB Result Nullability, DECIMAL Precision and String Length](TODO.md) (result metadata only; values match)
- MySQL 8.4/9.7, result metadata only (values match): the wire type (INT or BIGINT) of an integer expression `GROUP BY` key is plan dependent in the engine itself (BIGINT when an index on a generated column equal to the key expression serves the GROUP BY), so no single stored type matches every plan; the reader follows the plan without such an index and registration emits `MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT` when a matching indexed generated column is present
- [Close Unsafe DML Paths That Bypass Trigger-Based Maintenance](TODO.md)
- [Exact Maintenance When a User Trigger or FK Action Runs Before the Maintenance Trigger](TODO.md)
- [Resolve SQLite SUM Overflow Edge Cases](TODO.md)
- [Strategy ladder: replace refusals with fallbacks](TODO.md) (open sub-item: `MIN`/`MAX` of text values that compare equal under the column's collation but differ (`'a'` and `'a '` under a PAD SPACE collation, `'b'` and `'B'` under a case-insensitive one, SQLite `NOCASE`) may return a different one of those values than the live query, whose choice depends on its plan; adding an index can change it)
- [Canonical Group Keys on MySQL/MariaDB and SQLite](TODO.md) (a nullable `DECIMAL` key 1.0 next to 1.00 or a float 0 next to -0 can be split into two groups)

Operational gaps:

- [CLI is the product surface](TODO.md) (operations that exist only in the Python API: dropping a view, bulk loads with maintenance suspended, declarative reconciliation of a set of views)
- [Make `bulk_changes()` Fail-Closed, Exception-Safe and Transaction-Ownership-Safe](TODO.md)
- [Support Nondeterministic Collations](TODO.md) (PostgreSQL refuses them)
- [Make Registration, Replacement, Backfill, Publication and Recovery One Explicit Lifecycle Protocol](TODO.md) (no atomic replacement on MySQL/MariaDB, no readiness gate for new incremental registrations)
- [Make Schema Introspection and Drift Signatures Semantically Complete and Fail-Closed](TODO.md)
- [Make Standalone SQL Generation and Manager-Driven Installation Guarantees Consistent](TODO.md)
- [Add Packaging, Licensing, Static Analysis and Release Hygiene](TODO.md)

## DML and trigger interactions

Maintenance runs in triggers on the source tables, so the guarantee depends on
how rows change and on what else runs on those tables. The matrix below is the
tested answer per engine. Each row is a cell of
[`test_native_dml_interactions.py`](test_native_dml_interactions.py): a native
differential test that runs the scenario and compares every view with its
original query after each step (in the open transaction and after commit),
exactly. Cells marked "twin" in the test also run each statement on an
identical table without views and require the same affected-row count,
`RETURNING` rows, generated ids and final contents. The table is generated
from the test (the module prints it when run as a script in its matrix-printing mode) and
the test fails when this copy differs.

- exact: the views stay equal to their queries.
- limited: a documented limitation applies, and the test asserts it (for
  example, out-of-band DDL that `--check-drift` reports and `--repair`
  repairs).
- refused: the operation fails closed: registration is refused, or the write
  fails and is rolled back with the views unchanged.
- **WRONG**: the view silently diverges. The test is a strict expected
  failure and the note names the TODO.md item.
- n/a: the engine has no such feature. "(17+)" and similar: the feature
  exists only from that version and older servers skip the cell.

Engines: the PR-gate jobs run the cells against PostgreSQL 15 and 18, MySQL
8.4 and 9.7, MariaDB 10.11, 11.8 and 12.3 and SQLite through the
standard-library `sqlite3` driver. The SQLite compatibility drivers (APSW,
SQLCipher, libSQL) do not run this module. PostgreSQL two-phase commit needs
`max_prepared_transactions > 0`: the PostgreSQL 15 and 18 CI containers set it
(`-c max_prepared_transactions=10`) and the cell fails there if it is 0, while
a local server with the default 0 skips the cell.

<!-- BEGIN GENERATED: dml-matrix -->
| Cell | Interaction | SQLite | PostgreSQL | MySQL | MariaDB | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| **A. Row-changing statements** | | | | | | |
| `upsert_do_nothing` | INSERT ... ON CONFLICT DO NOTHING (PK and non-PK unique) / INSERT IGNORE | exact | exact | exact | exact | twin; conflict target on the PK, on the UNIQUE column, and untargeted |
| `upsert_do_update` | ON CONFLICT DO UPDATE with EXCLUDED / ON DUPLICATE KEY UPDATE (row alias, VALUES()) | exact | exact | exact | exact | twin; updates move rows between groups, to and from NULL |
| `upsert_where_false` | ON CONFLICT DO UPDATE ... WHERE false / ON DUPLICATE KEY UPDATE id = id (no-op) | exact | exact | exact | exact | twin; conflicting rows are untouched, others inserted |
| `upsert_where_partial` | ON CONFLICT DO UPDATE ... WHERE <predicate on the existing row> | exact | exact | exact | exact | twin; MySQL/MariaDB express the predicate with IF() in the assignments |
| `upsert_unique_non_pk` | Upsert conflicting on a non-PK UNIQUE column that rewrites the primary key | exact | exact | exact | exact | twin; the projection view carries the key |
| `upsert_duplicate_keys_in_statement` | One upsert statement whose rows repeat the same key | exact | exact | exact | exact | twin; PostgreSQL rejects DO UPDATE touching a row twice (SQLSTATE 21000) and the view is unchanged; DO NOTHING, SQLite and MySQL/MariaDB apply the rows in order |
| `merge_all_branches` | MERGE with WHEN MATCHED [AND] UPDATE / DELETE / DO NOTHING and WHEN NOT MATCHED [AND] INSERT / DO NOTHING | n/a | exact (15+) | n/a | n/a | twin |
| `merge_by_source_returning` | MERGE ... WHEN NOT MATCHED BY SOURCE ... RETURNING merge_action() | n/a | exact (17+) | n/a | n/a | twin (returned rows compared) |
| `sqlite_replace_configured` | INSERT OR REPLACE / REPLACE / UPDATE OR REPLACE deleting PK- and UNIQUE-conflicting rows | exact | n/a | n/a | n/a | writer connection configured with configure_sqlite_connection() (recursive_triggers ON); twin |
| `sqlite_replace_unconfigured_writer` | INSERT OR REPLACE / REPLACE through a writer connection with recursive_triggers OFF (SQLite default) | **WRONG** | n/a | n/a | n/a | the replaced rows' DELETE triggers do not fire, so the view keeps them (documented under SQLite writer connections; nothing detects it); TODO: Close Unsafe DML Paths That Bypass Trigger-Based Maintenance |
| `sqlite_table_on_conflict_replace` | Plain INSERT/UPDATE into a table whose UNIQUE constraint declares ON CONFLICT REPLACE | exact | n/a | n/a | n/a | configured writer connection |
| `sqlite_or_ignore` | INSERT OR IGNORE / UPDATE OR IGNORE (PK, UNIQUE and CHECK conflicts) | exact | n/a | n/a | n/a | twin |
| `sqlite_or_abort_fail` | INSERT/UPDATE OR ABORT (statement rolled back) and OR FAIL (earlier rows of the statement kept) | exact | n/a | n/a | n/a | twin; failures inside an open transaction |
| `sqlite_or_rollback` | INSERT OR ROLLBACK (the whole transaction is rolled back) | exact | n/a | n/a | n/a |  |
| `mysql_replace` | REPLACE deleting PK- and UNIQUE-conflicting rows (VALUES and SELECT forms) | n/a | n/a | exact | exact | twin |
| `mysql_update_ignore_key_shapes` | UPDATE / UPDATE IGNORE on tables without a key and with identical duplicate rows, with only a UNIQUE NOT NULL key, with only a nullable UNIQUE key (NULL twins) and with a composite primary key | n/a | n/a | exact | exact | the MariaDB ignored-update guard uses O(1) keyed count-zero checks for PK / UNIQUE NOT NULL / non-NULL nullable UNIQUE rows, and pairs BEFORE/AFTER UPDATE OLD-count checks for rows with NULL in every nullable UNIQUE key (or keyless FK / partitioned tables); an unpartitioned table without any key or FK cannot skip a row on a duplicate key, FK, or partition violation and gets no guard |
| `mariadb_update_ignore_null_unique_key` | UPDATE IGNORE skipping rows whose only key is nullable UNIQUE key(s) with NULL values (single, multi, composite), keyless foreign-key tables, or partitioned tables (no matching partition) | n/a | n/a | exact | exact | MariaDB's BEFORE/AFTER UPDATE OLD-count guard compares exact storage-level OLD row counts so skipped NULL-key twins (including mixed statements colliding with an identical just-updated row, two nullable UNIQUE keys, composite nullable UNIQUE keys, keyless FK tables, and keyless or nullable-UNIQUE partitioned tables) are suppressed while applied updates and user BEFORE UPDATE mutations remain exact; MySQL fires no trigger for skipped rows |
| `mysql_insert_ignore_data_errors` | INSERT IGNORE / UPDATE IGNORE converting CHECK, range and duplicate-key errors to warnings | n/a | n/a | exact | exact | twin |
| `mysql_update_ignore_duplicate_key` | UPDATE IGNORE / INSERT IGNORE ... ON DUPLICATE KEY UPDATE whose row updates hit a duplicate key (UNIQUE column or primary key) and are skipped, mixed with rows that succeed | n/a | n/a | exact | exact | twin; MariaDB fires the AFTER UPDATE trigger for a row whose update was skipped (reproduced without matview; the row keeps its OLD values); its maintenance trigger now applies a change only when the row is no longer in its OLD state. MySQL does not fire it |
| `defaults_identity_upsert_gaps` | Column defaults, DEFAULT VALUES, identity/AUTO_INCREMENT keys and the id gaps upserts leave | exact | exact | exact | exact | twin incl. affected rows and lastval()/LAST_INSERT_ID()/last_insert_rowid() after each statement |
| `update_delete_self_join` | UPDATE ... FROM / multi-table UPDATE and DELETE ... USING / multi-table DELETE joining the source to itself | exact | exact | exact | exact | twin |
| `one_statement_both_join_sources` | One statement modifying both sources of a join view (multi-table UPDATE/DELETE; PostgreSQL writable CTE) | n/a | exact | exact | exact | PostgreSQL: BEFORE/AFTER statement bracket detects multi-source overlap and reconciles once via inclusion-exclusion over staged deltas (Stage 3) |
| `pg_copy` | COPY FROM STDIN, and COPY ... (FREEZE) after TRUNCATE in the same transaction | n/a | exact | n/a | n/a | twin |
| `mysql_load_data_local` | LOAD DATA LOCAL INFILE (plain, REPLACE and IGNORE) | n/a | n/a | exact | exact | twin; needs local_infile on the server (the test enables it for its duration) |
| `insert_select_own_source` | INSERT ... SELECT reading the source table itself | exact | exact | exact | exact | twin |
| `dml_reading_the_view` | INSERT/UPDATE/DELETE of a source whose statement reads the materialized view itself | exact | exact | refused | refused | MySQL/MariaDB: the maintenance trigger cannot write the backing table the statement reads (error 1442), the statement fails and is rolled back |
| `returning` | INSERT / UPDATE / DELETE / upsert ... RETURNING | exact (3.35+) | exact | n/a | exact (10.5+) | twin (returned rows compared) |
| `truncate` | TRUNCATE (PostgreSQL: of both join sources in one statement; SQLite: DELETE without WHERE) | exact | exact | refused | refused | MySQL/MariaDB TRUNCATE fires no triggers: registration refuses with MYSQL_NO_TRUNCATE_TRIGGER unless acknowledged (ignore_limitations=True, then TRUNCATE must not be used) |
| **B. Other triggers, objects and settings** | | | | | | |
| `user_before_trigger_rewrites_row` | User BEFORE row trigger on the source that rewrites NEW (also during upserts) | n/a | exact | exact | exact | SQLite cannot assign NEW (see user_after_trigger_writes_same_table) |
| `user_before_trigger_skips_row` | User BEFORE row trigger that suppresses some rows (RETURN NULL / RAISE(IGNORE)) | exact | exact | n/a | n/a | MySQL/MariaDB triggers cannot skip a row |
| `sqlite_benign_user_trigger_after_registration` | A user AFTER trigger created after registration that only writes a table no view reads | exact | n/a | n/a | n/a | fires before the maintenance trigger, which it cannot disturb; check_schema_drift() stays ok |
| `user_after_trigger_writes_same_table` | User AFTER row trigger that updates the same row and inserts/deletes other rows of the source | exact | exact | n/a | n/a | PostgreSQL: exact via the re-entrant statement bracket (nested DML stages its signed delta and reconciles at the outermost closing trigger). SQLite: Stage 4's same-group in-place UPDATE trigger avoids transiently deleting the group when a newer user AFTER INSERT trigger updates a non-group column on an existing group (still wrong if the user trigger changes a group key or updates an aggregated column of a brand-new group before INSERT maintenance runs); check_schema_drift() therefore still reports triggers_out_of_order for such a newer self-writing trigger and repair_view() puts the maintenance triggers first. MySQL/MariaDB forbid a trigger writing its own table (error 1442) |
| `user_after_trigger_updates_aggregated_column` | User AFTER row trigger that updates an aggregated column of the row the statement just inserted | limited | exact | n/a | n/a | PostgreSQL: exact via the re-entrant statement bracket (nested DML sets the bracket re-entry flag, stages signed transition rows, and reconciles the net delta at the outermost closing trigger). SQLite: diverges while the user trigger fires first; check_schema_drift() reports triggers_out_of_order and repair_view() puts the maintenance triggers first |
| `sqlite_recursive_user_trigger` | A user trigger that re-fires itself (unguarded self-UPDATE) | limited | n/a | n/a | n/a | configure_sqlite_connection() turns recursive_triggers ON, so such a trigger recurses until SQLite's depth limit and the statement fails (it ran once with the SQLite default); the view stays exact either way; PostgreSQL user triggers recurse regardless (guard with pg_trigger_depth()) |
| `user_trigger_raises` | A user trigger raising an error mid-statement (RAISE EXCEPTION / SIGNAL / RAISE(ABORT/FAIL/ROLLBACK)) | exact | exact | exact | exact | rollback atomicity of the statement (SQLite FAIL keeps the earlier rows, ROLLBACK ends the transaction) |
| `sqlite_user_trigger_raise_fail` | A user AFTER trigger created after registration raising RAISE(FAIL) on the second row of a statement | limited | n/a | n/a | n/a | FAIL keeps the rows already written, including the failing row itself; while the newer user trigger fires first the failing row's maintenance never runs. check_schema_drift() reports triggers_out_of_order (also for RAISE(IGNORE)) and repair_view() puts the maintenance triggers first |
| `sqlite_user_trigger_writes_source_indirectly` | A newer user trigger whose writes reach the source only through other triggers: it inserts into a table whose trigger updates the source, or into a view whose INSTEAD OF trigger updates the source | limited | n/a | n/a | n/a | check_schema_drift() follows the trigger chain (bounded depth) and reports triggers_out_of_order; repair_view() puts the maintenance triggers first. Writes hidden in application functions are not seen. The check is conservative: a RAISE(FAIL/IGNORE) anywhere in the chain, even on an unrelated table, or a chain deeper than 16 is reported too |
| `sqlite_user_triggers_older_than_views` | The same self-writing and RAISE(FAIL) user triggers created before the views were registered | exact | n/a | n/a | n/a | SQLite then fires them after the maintenance triggers |
| `pg_statement_trigger_ordering` | User statement-level AFTER triggers ordered before and after the maintenance triggers (by name) that write the source again | n/a | exact | n/a | n/a |  |
| `user_trigger_writes_other_source_first` | User trigger on one join source that writes the other source, firing BEFORE the maintenance trigger | limited | exact | limited | limited | PostgreSQL: row/statement trigger modifying the other join source runs inside the Stage 3 statement bracket and reconciles via inclusion-exclusion; SQLite (newest trigger first) and MySQL/MariaDB (PRECEDES) count the new pair twice where maintained algebraically. SQLite: check_schema_drift() reports triggers_out_of_order and repair_view() puts the maintenance triggers first. MySQL/MariaDB: check_schema_drift() reports triggers_out_of_order for the join views before any write, and re-registering them puts their triggers first (repair_view() only repopulates); TODO: Exact Maintenance When a User Trigger or FK Action Runs Before the Maintenance Trigger |
| `mysql_preexisting_user_trigger_writes_other_source` | A user trigger on one join source that writes the other source, created before the view was registered | n/a | n/a | exact | exact | MySQL/MariaDB fire triggers in creation order, so before this fix the older user trigger fired first and the join aggregate counted the pair twice; registration now places the maintenance triggers first (PRECEDES). SQLite fires older triggers last (user_trigger_writes_other_source_last) |
| `user_trigger_writes_other_source_last` | User trigger on one join source that writes the other source, firing AFTER the maintenance trigger | exact | exact | exact | exact | PostgreSQL statement trigger sorting after the maintenance triggers; SQLite trigger created before registration; MySQL/MariaDB FOLLOWS |
| `dml_through_views` | DML through an updatable view and through an INSTEAD OF trigger on a view over the source | exact | exact | exact | exact | MySQL/MariaDB have no INSTEAD OF; their updatable single-table and join views are used |
| `view_as_source` | Registering a materialized view whose FROM names a plain (non-materialized) view | exact | exact | exact | exact | plain SQL views are recursively inlined into base-table queries (rejecting cycles), triggers install on underlying base tables, and check_schema_drift() detects out-of-band view changes (repair_view() rebuilds on SQLite/PostgreSQL; MySQL/MariaDB use drop_view() + register_view()) |
| `pg_rules` | Rewrite rules on the source: conditional DO INSTEAD (soft delete) and DO ALSO | n/a | exact | n/a | n/a |  |
| `generated_stored` | Views over a STORED generated column (aggregated, grouped by, filtered) while its inputs change | exact | exact | exact | exact | SQLite fixed here: the maintenance UPDATE trigger was limited to the referenced columns (UPDATE OF), which skipped updates of the generated column's inputs |
| `generated_virtual` | Views over a VIRTUAL generated column while its inputs change | exact | exact (18+) | exact | exact | PostgreSQL 18+ fixed here: statement triggers project non-virtual transition columns explicitly and compute VIRTUAL generated columns from their catalog generation expressions instead of reading them from the transition tables |
| `pg_domains` | Source columns of domain types over BIGINT, VARCHAR(n), TEXT, TEXT with CHECK, TEXT COLLATE "C" and CHAR(n): grouped by, aggregated, projected (incl. domain CHECK violations) | n/a | exact | n/a | n/a | registration used to fail (backing column declared as type DOMAIN; for a domain over TEXT or CHAR(n) the reflected collation "default" and the lost CHAR length) and a domain group key was refused by the canonical group-key function; a domain over an array type still fails (array backing types) |
| `fk_referential_actions` | FK ON DELETE SET NULL / SET DEFAULT / CASCADE and ON UPDATE CASCADE / SET NULL into a view's source | exact | exact | refused | refused | MySQL/MariaDB: InnoDB referential actions fire no triggers, so registration refuses (MYSQL_FK_CASCADE_NO_TRIGGER, also for SET NULL); InnoDB has no SET DEFAULT |
| `fk_action_into_both_join_sources` | An FK action (ON UPDATE CASCADE / ON DELETE SET NULL of the join key) modifying both sources of a join view | exact | exact | n/a | n/a | PostgreSQL: Stage 3 statement bracket stages both parent and cascaded child deltas and reconciles once via inclusion-exclusion; SQLite: a Tier 1 join whose sources are coupled by cascading FK actions keeps its algebraic triggers except the cascade parent's AFTER UPDATE and/or AFTER DELETE triggers of the events whose FK actions reach the other source, which rebuild the view from the post-cascade state (strategy rebuild on cascading parent UPDATE/DELETE, SQLITE_FK_CASCADE_JOIN_FULL_REFRESH; O(view) per such parent row, every INSERT and child write stays O(1)); MySQL/MariaDB refuse as in fk_referential_actions |
| `fk_cascade_added_after_registration` | A cascading FK added to a source table after the view was registered (out-of-band ALTER TABLE) | n/a | exact | limited | limited | MySQL/MariaDB: InnoDB cascaded deletes fire no triggers, so the view becomes stale, but check_schema_drift() reports invalid (re-evaluating MYSQL_FK_CASCADE_NO_TRIGGER), repair_view() and sync_views() refuse while the cascading FK exists, and dropping the cascading FK + repair_view() restores exactness; SQLite cannot add an FK to an existing table |
| `fk_enforcement_off` | Writes with FK enforcement switched off (SET foreign_key_checks = 0 / PRAGMA foreign_keys = OFF) | exact | n/a | exact | exact | no referential action runs, so only the statement's own rows change; PostgreSQL has no such switch (see pg_session_replication_role) |
| `mariadb_system_versioning` | System-versioned (temporal) source table: UPDATE/DELETE create history rows; DELETE HISTORY | n/a | n/a | n/a | exact | the view and its oracle read the current rows |
| `pg_disable_trigger` | ALTER TABLE ... DISABLE TRIGGER USER/ALL on a source (as pg_restore --disable-triggers does) | n/a | limited | n/a | n/a | writes are not maintained while disabled; check_schema_drift() reports triggers_disabled (added here; it reported ok) and repair_view() rebuilds the views with enabled triggers |
| `pg_session_replication_role` | Writes under session_replication_role = replica (restore tools, COPY with replica role; NOT logical-replication apply workers) | n/a | exact | n/a | n/a | ENABLE ALWAYS statement-level maintenance triggers fire under the replica role. A logical-replication subscription apply worker fires only row-level triggers, so subscription targets are refused at registration and reported invalid by check_schema_drift() (test_pg_logical_subscription.py), not maintained |
| `mysql_session_skip_flag` | An application session setting @__matview_skip_triggers (the bulk_changes() bypass flag) | n/a | n/a | exact | exact | the triggers skip maintenance only while the session also holds the per-connection named lock '__matview_bypass:<connection id>' that bulk_changes() takes for its block, so the flag alone (a stale pooled connection, copied code) is ignored; deliberately taking that lock remains a privileged escape hatch |
| `ddl_add_unused_column` | Out-of-band ALTER TABLE ADD COLUMN on a source (column unused by the view) | exact | exact | exact | exact | maintenance continues exactly; check_schema_drift() reports drifted (the signature covers every column) |
| `ddl_drop_used_column` | Out-of-band ALTER TABLE DROP COLUMN of a column the view uses | refused | refused | refused | refused | SQLite refuses the DDL (a trigger references the column); PostgreSQL/MySQL/MariaDB accept it, then every INSERT/UPDATE of the source fails in the maintenance trigger and check_schema_drift() reports invalid |
| `ddl_rename_used_column` | Out-of-band ALTER TABLE RENAME COLUMN of a column the view uses | limited | refused | refused | refused | SQLite rewrites the trigger bodies, so maintenance continues on the renamed column while the registered definition no longer compiles (check_schema_drift() reports invalid); PostgreSQL/MySQL/MariaDB maintenance fails on every write, so writes fail closed |
| `ddl_drop_recreate_source` | Out-of-band DROP TABLE and re-CREATE of a source, then writes | limited | limited | limited | limited | the new table has no maintenance triggers, so the view is stale; check_schema_drift() reports it and repair_view() (MySQL/MariaDB: drop_view() + register_view(), they refuse a non-atomic rebuild) restores exactness |
| **C. Transactions** | | | | | | |
| `savepoints_with_upserts` | Upserts and REPLACE inside nested savepoints, ROLLBACK TO and RELEASE | exact | exact | exact | exact | twin |
| `deferred_constraints` | Deferred UNIQUE/FK constraints failing at COMMIT or at SET CONSTRAINTS ... IMMEDIATE | exact | exact | n/a | n/a | SQLite: a failed COMMIT keeps the transaction open (rolled back by the test); MySQL/MariaDB have no deferred constraints |
| `autocommit_writers` | Writes from an autocommit connection (each statement its own transaction), including a failing statement | exact | exact | exact | exact |  |
| `two_phase_commit` | Two-phase commit: PREPARE TRANSACTION / COMMIT/ROLLBACK PREPARED; XA START ... XA COMMIT/ROLLBACK | n/a | exact | exact | exact | PostgreSQL needs max_prepared_transactions > 0 (enabled in PostgreSQL 15/18 CI, where the cell fails instead of skipping if it is 0; local servers with the default 0 skip this cell) |
| `statement_fails_midway` | An upsert failing on its third row (CHECK) inside a multi-statement transaction, then more statements | exact | exact | exact | exact | twin; PostgreSQL continues after ROLLBACK TO SAVEPOINT, the others after the statement-level rollback |

Counts per product (exact, limited, refused, WRONG, n/a): sqlite 35/7/1/1/21; postgres 40/2/2/0/21; mysql 31/3/5/0/26; mariadb 33/3/5/0/24.
<!-- END GENERATED: dml-matrix -->

Not covered by the matrix: MySQL/MariaDB replication appliers, running
`pg_restore` itself (cell `pg_disable_trigger` uses the
`ALTER TABLE ... DISABLE TRIGGER` it issues), server-side `LOAD DATA INFILE`,
binary `COPY`, concurrent sessions (see [Concurrency and isolation](#concurrency-and-isolation))
and PostgreSQL partitions and inheritance (`test_pg_statement_maintenance.py`).

PostgreSQL maintenance triggers are `ENABLE ALWAYS` and therefore run for writes
under `session_replication_role = replica`. Caveats:

- **Logical-replication subscribers are an unsupported configuration.** The
  subscription apply worker fires only row-level triggers, while matview's
  PostgreSQL triggers are statement-level (transition tables), so replicated
  INSERT/UPDATE/DELETE would silently not be maintained (the initial table sync
  and TRUNCATE are, which makes the staleness easy to miss; `ENABLE ALWAYS` does
  not help). Registration (and `--repair`) of a view over a table that is
  a subscription target, or whose partition or partitioned ancestor is one, is
  refused (exit code 2), and `--check-drift` reports such a view as `invalid`.
  There is no relaxed mode. Maintain the view on the publisher instead. Native test: `test_pg_logical_subscription.py`
  (needs a publisher with `wal_level = logical`; the wiring test runs everywhere).
- A data-only `pg_restore` with trigger disabling into an existing schema runs
  `ALTER TABLE ... DISABLE TRIGGER` and then `ENABLE TRIGGER`, which resets the
  maintenance triggers to plain `ENABLE` (origin mode): `--check-drift`
  reports `triggers_disabled`; run `--repair`.

## Engine notes

### Engine support and test levels

Support levels used here:

- Natively tested on every PR: the full deterministic suite, the fixed-seed
  differential fuzz campaign (seeds 20261106 and 1337, two scenarios each), the
  permanent fuzz regression corpus and the engine-specific test modules run
  against the real server or library in the PR gate, and each server job checks
  the actual product and version before testing.
- Random-seed fuzzing after merge: the extended workflow runs the larger
  scale-2 fuzz campaign with fresh random seeds against SQLite, PostgreSQL 18,
  MySQL 8.4 and MariaDB 12.3 on every push to master, nightly and on demand. It
  is not a merge gate; a failure opens or updates a GitHub issue that lists the
  failing seeds with replay commands.
- Natively tested nightly: the deferred sweep runs the main suite
  (`test_matview_sync.py`) against these targets every night (scale-3 fuzz
  campaigns weekly). It is not a merge gate and can be red; a failing scheduled
  run opens or updates one issue labelled `ci-deferred`. Check that issue and
  the latest run in the repository's Actions tab before relying on it.
- Transpiled: in `test_matview_sync.py`, the PostgreSQL and MySQL code paths are
  also exercised against SQLite through `TranspiledConnectionAdapter` (sqlglot
  transpilation). These are auxiliary checks, not evidence of native engine
  semantics. The adapter also stubs the MySQL session-bypass lock
  (`GET_LOCK`/`RELEASE_LOCK`) and the trigger-order (`ACTION_ORDER`) lookup,
  so offline runs prove nothing about them; the native cells of
  `test_native_dml_interactions.py` cover them.
- Best-effort: SQLite3 Multiple Ciphers and sqlean run the main suite nightly as
  SQLite builds; cipher and extension functionality is not tested. The sqlean
  lane must pass. sqlean's own `VAR_*`/`STDDEV_*` functions differ from the
  engine-neutral exact definition (their running accumulation rounds
  differently), so a view using them on a connection that really exposes them
  (detected by probing the functions on known values, including a
  rounding-sensitive input, whatever the driver) is refused at registration, and
  `--ignore-limitations` does not bypass it (so is a connection that cannot be
  probed, for a view that uses them). The CLI's own SQLite connection defines
  none of these functions, so this refusal applies to applications that
  register matview views from a connection with such an extension loaded (no
  CLI yet; Python API only, see [docs/internal-api.md](docs/internal-api.md)).
  "Accepted" means "conforms on the probe inputs" (1..5, one value, no value,
  and 0.1, 0.2, 0.3), not "bit-exact": SQLite VAR/STDDEV maintenance is not yet
  bit-exact on arbitrary data. See
  [sqlean Native Statistical Aggregates (MVs Diverge From sqlean's Own VAR/STDDEV)](TODO.md).
  Products not listed in the matrix (for example other PostgreSQL or MySQL
  forks) are untested.
- Not supported: TimescaleDB, PostGIS and pgvector are excluded from CI until
  tests exercise their extensions; NewSQL engines (CockroachDB, TiDB,
  YugabyteDB, Spanner) are not supported. Drivers: see
  [Transactions and drivers](#transactions-and-drivers).

### CI matrix

Generated from the workflow files and checked by `test_readme_examples.py`.
Server images are tags of a major/LTS line, so each run uses that line's
current patch release. All jobs run on GitHub-hosted `ubuntu-latest` x64; other
operating systems and architectures are not tested.

<!-- BEGIN GENERATED: ci-matrix -->
PR gate ([`ci.yml`](.github/workflows/ci.yml); required, every pull request; fixed fuzz seeds only):

| CI job | Python | Database |
| --- | --- | --- |
| SQLite 3 (Python 3.11) | 3.11 | SQLite bundled with CPython (`sqlite3`) |
| SQLite 3 (Python 3.15) | 3.15 | SQLite bundled with CPython (`sqlite3`) |
| APSW SQLite | 3.12 | SQLite via `apsw` |
| SQLCipher 4 | 3.12 | SQLite via `sqlcipher3-binary` |
| Turso libSQL | 3.12 | SQLite via `libsql-experimental` |
| PostgreSQL 15 | 3.12 | `postgres:15` |
| PostgreSQL 18 | 3.12 | `postgres:18` |
| MySQL 8.4 | 3.12 | `mysql:8.4` |
| MySQL 9.7 | 3.12 | `mysql:9.7` |
| MariaDB 10.11 LTS | 3.12 | `mariadb:10.11` |
| MariaDB 11.8 LTS | 3.12 | `mariadb:11.8` |
| MariaDB 12.3 LTS | 3.12 | `mariadb:12.3` |

Extended random-seed fuzz ([`ci-extended.yml`](.github/workflows/ci-extended.yml); every push to master, nightly and on demand; not a merge gate, failures open an issue):

| CI job | Python | Database |
| --- | --- | --- |
| Random-seed fuzz / SQLite 3 (Python 3.12) | 3.12 | SQLite bundled with CPython (`sqlite3`) |
| Random-seed fuzz / PostgreSQL 18 | 3.12 | `postgres:18` |
| Random-seed fuzz / MySQL 8.4 | 3.12 | `mysql:8.4` |
| Random-seed fuzz / MariaDB 12.3 LTS | 3.12 | `mariadb:12.3` |

Deferred compatibility sweep ([`ci-deferred.yml`](.github/workflows/ci-deferred.yml); nightly, scale-3 fuzz weekly; not a merge gate, scheduled failures open an issue):

| CI job | Python | Database |
| --- | --- | --- |
| CPython 3.13 / SQLite | 3.13 | SQLite bundled with CPython (`sqlite3`) |
| CPython 3.14 / SQLite | 3.14 | SQLite bundled with CPython (`sqlite3`) |
| SQLite3 Multiple Ciphers | 3.12 | SQLite via `sqlite3mc` |
| sqlean SQLite | 3.12 | SQLite via `sqlean` |
| PostgreSQL 16 | 3.12 | `postgres:16` |
| PostgreSQL 17 | 3.12 | `postgres:17` |
| Percona PostgreSQL 18 | 3.12 | `percona/percona-distribution-postgresql:18` |
| MySQL 26.10 Innovation | 3.12 | `mysql:26.10` |
| MariaDB 11.4 LTS | 3.12 | `mariadb:11.4` |
| MariaDB 13.0 Rolling | 3.12 | `mariadb:13.0` |
| Percona Server for MySQL 8.4 | 3.12 | `percona/percona-server:8.4` |
| Percona Server for MySQL 9.7 | 3.12 | `percona/percona-server:9.7` |
| Minimum declared dependencies / PostgreSQL 18 | 3.11 | `postgres:18` |
| Minimum declared dependencies / MySQL 9.7 | 3.11 | `mysql:9.7` |
| Scale-3 differential fuzz / SQLite 3 + transpiled PostgreSQL/MySQL / seed shard 0-10 | 3.12 | SQLite bundled with CPython (`sqlite3`) |
| Scale-3 differential fuzz / APSW SQLite / seed shard 0-10 | 3.12 | SQLite via `apsw` |
| Scale-3 differential fuzz / PostgreSQL 17 / seed shard 0-10 | 3.12 | `postgres:17` |
| Scale-3 differential fuzz / PostgreSQL 18 / seed shard 0-10 | 3.12 | `postgres:18` |
| Scale-3 differential fuzz / MySQL 8.4 / seed shard 0-10 | 3.12 | `mysql:8.4` |
| Scale-3 differential fuzz / MariaDB 11.4 / seed shard 0-10 | 3.12 | `mariadb:11.4` |
<!-- END GENERATED: ci-matrix -->

The SQLite library version in the CPython jobs is whatever the `setup-python`
build bundles; each job prints it. Which test modules run in which job is
defined only in the workflow files.

### SQLite

#### STRICT tables

`STRICT` source tables (SQLite 3.37+) are supported and **recommended** for
every table a materialized view reads. A STRICT column can only hold its
declared type (`INT`, `INTEGER`, `REAL`, `TEXT`, `BLOB`): a value that
cannot be converted losslessly is rejected at write time, and a stored value is
never `'10'` where `10` was meant (`ANY` is the exception: it keeps whatever
storage class it is given, so it gives no type guarantee, and matview treats an
`ANY` column like a plain one). On a plain table the declared type is only
an affinity, so any column can hold any storage class (an `INTEGER` column can
hold `REAL 0.6` or `'abc'`). matview always compares the materialized view with
the original view exactly, storage class included, so it has to assume the
worst for plain tables; STRICT removes that assumption.

```sql
CREATE TABLE orders (
    id     INTEGER PRIMARY KEY,
    region TEXT    NOT NULL,
    qty    INTEGER NOT NULL,
    price  REAL
) STRICT;                       -- WITHOUT ROWID tables: ") WITHOUT ROWID, STRICT"
```

What matview does with the knowledge (it reads STRICT-ness from the `CREATE
TABLE` text, or from `PRAGMA table_list` on a live database):

| Where | Plain table | STRICT table |
| --- | --- | --- |
| Incremental-backfill watermark (`pk_range_fold`, watermark triggers) | Only a rowid-alias `INTEGER PRIMARY KEY` (or the implicit rowid) is trusted as a 64-bit integer; a `WITHOUT ROWID` table with an `INT`/`BIGINT` key, which may hold `2.5` or `'abc'`, has no usable watermark and falls back to `group_key_batch` | A `NOT NULL` integer key is trusted too, so a `WITHOUT ROWID, STRICT` table keeps `pk_range_fold` |
| `SUM`/`TOTAL`/`AVG` of a bare integer column in a single-table `algebraic_delta` view | A hidden non-integer counter (`__mv_acnt_*`) per group: while it is zero the integer fold is exact, otherwise the group is recomputed from the base table | No counter: a `STRICT` `INTEGER` column can never hold a `REAL` or `TEXT` value (the integer-overflow guard `__mv_fold_dirty` stays) |

The remaining guards a STRICT type could make redundant (for example
`__mv_fold_dirty` and its partial index for a STRICT `INTEGER` argument) are
tracked in `TODO.md`.

Requirements and behaviour:

- `STRICT` needs SQLite 3.37 or newer in the library your driver uses (check
  `sqlite3.sqlite_version`; APSW, SQLCipher and sqlean builds ship their own
  SQLite). On an older library the `CREATE TABLE ... STRICT` statement itself
  fails, so there is nothing for matview to detect; tables stay plain.
- SQLite cannot `ALTER` a table into STRICT. Follow SQLite's complete table
  rebuild procedure (<https://www.sqlite.org/lang_altertable.html#otheralter>):
  `PRAGMA foreign_keys=OFF` first (dropping the old table would otherwise run
  `ON DELETE CASCADE` on child rows), create the STRICT table, `INSERT ... SELECT`,
  drop the old table, rename the new one, recreate its indexes, triggers and
  views, run `PRAGMA foreign_key_check`, and turn foreign keys back on. The
  rebuild drops matview's maintenance triggers with the old table: unregister
  the views before and register them again after.
- STRICT rejects wrong-typed values with an error that aborts the DML
  statement that wrote them (and rolls back its maintenance); that is SQLite's
  contract, not matview's, and the materialized view stays equal to the live view.
- Tested: `test_sqlite_strict_sources.py` runs 14 view classes (grouped
  aggregates, joins, windows, DISTINCT, set operations, expression views) over
  plain and STRICT variants of one schema through INSERT, UPDATE, DELETE,
  UPSERT, REPLACE, bulk statements, rollback and rejected statements, comparing
  every cell exactly (type and bit pattern); half of the SQLite fuzzer scenarios
  declare their source tables STRICT.

#### STRICT diagnostics

On SQLite, registration adds a **note** (code `SQLITE_STRICT_RECOMMENDED`,
severity `note`, message starting `recommendation:`) when a non-STRICT source
table costs the view something that STRICT would remove:

- `SUM`/`TOTAL`/`AVG` of a bare integer-affinity column in a single-table
  `algebraic_delta` view: the column can also hold `REAL` or `TEXT`, so every
  group keeps a hidden non-integer counter and is recomputed from the base table
  whenever such a value is stored. A STRICT `INTEGER` column can never hold one,
  so those recomputes cannot happen. No note for expressions (`SUM(q * p)`,
  `CASE`, `CAST`), `DISTINCT` aggregates, or views maintained by the group-scoped
  or full-refresh strategies: STRICT changes nothing there.
- A `WITHOUT ROWID` table with a single integer primary key that is only an
  affinity, when an incremental backfill is requested: it has no trusted
  watermark column, so the backfill uses the slower `group_key_batch` mode (a
  STRICT `NOT NULL` integer key is trusted). No note for text or composite keys
  (STRICT would not change the mode).

A note names the table and the columns, the cost, the `CREATE TABLE ... STRICT`
hint and the rebuild requirement (SQLite cannot `ALTER` a table into STRICT).
It is a recommendation, not a fallback: the result is exact either way, so it
is never a Python warning. `diff` shows it as `Recommendations` (text) and
`diagnostics.details.recommendations` (`--json`); generation prints it on stderr
(`NOTE [code] ...`, or a `recommendations` JSON object with `--json`), and so
does `--apply` for a `--view` file that holds a single view (not for a file with
several); exit codes and the script on stdout are unaffected.
No note is produced for a view that does not depend on the table's types.

`--check-drift` reports a source table that was rebuilt as STRICT or as
a plain table after registration as drift (STRICT-ness is part of the
registered signature, read from `PRAGMA table_list`, with the `CREATE TABLE`
text as the fallback on libraries older than 3.37); `--repair` re-registers
the view with the new facts.

#### Tables matview creates

- **WITHOUT ROWID (default).** A matview-owned table is `WITHOUT ROWID` when it has
  a `NOT NULL` primary key that is not already the rowid (a single `INTEGER PRIMARY
  KEY` is), no `AUTOINCREMENT`, and narrow rows (estimated at most 128 bytes: 8 per
  column of a fixed-width type such as `INT`, `INTEGER`, `BIGINT`, `REAL`,
  `DOUBLE`, `NUMERIC`, `DATE` or `TIMESTAMP`, `n` for `VARCHAR(n)`/`CHAR(n)` capped at 128, and
  32 for any other declared type, `TEXT`, `BLOB` and `ANY` included). A rowid
  table with such a key writes every row twice (table and key index); `WITHOUT
  ROWID` writes it once. No SQL matview generates reads the rowid of its own
  tables. Measured with `scripts/bench_bulk.py` in its SQLite mode (SQLite 3.46, 20000 rows,
  median of 3 runs, shared and busy machine, so differences under about 10% are
  noise): grouped aggregate, MIN/MAX and DISTINCT views took 9% to 26% less
  statement time in total, join and projection views were within noise; a
  stand-alone row-width sweep shows the saving up to about 64 payload bytes per
  row, break-even around 150 and a loss from about 300, hence the threshold. A
  table that keeps its rowid is named, with the reason, in the `diff`
  performance notes (`sqlite_table_shape: ... keeps its rowid: ...`).
  The width estimate cannot see real value sizes: a table with unbounded
  `TEXT`/`BLOB` columns holding values of hundreds of bytes or more can be
  slower `WITHOUT ROWID` (measured: +22% for a `GROUP BY` on a 1000-byte `TEXT`
  key and +40% for a projection with two 1000-byte `TEXT` columns; about +7%,
  within noise, at 2000 bytes). Such tables are named in the `diff`
  performance notes (`sqlite_table_shape`); opt out with
  `--no-sqlite-without-rowid` (every table then keeps its rowid).
- **STRICT backing tables (opt-in).** `--sqlite-strict-backing` declares a table
  STRICT only when every column's value type is fixed by the plan: no-affinity
  `BLOB` columns become `ANY` (same semantics), maintained counters and `COUNT`
  outputs `INTEGER`, `__mv_pk` `TEXT`. STRICT raises on a wrong-typed value and an
  error in a maintenance trigger aborts the user's statement, so a table with a
  column copied from a base table (whose plain column may hold any storage class)
  or with a `SUM`/`AVG`/`VAR` accumulator (a REAL or INTEGER source column may
  hold TEXT, which the aggregate folds in) stays non-STRICT, and the `diff`
  notes say so. Tested with ill-typed source data. The
  results are identical; STRICT only guards the backing tables against
  out-of-band writes. It is **off by default** because it is a guard rail only
  and, on top of `WITHOUT ROWID`, added 0% to 5% statement time in the same
  measurement (largest, 3% to 5%, for projection views; below the noise for most
  others).

#### Writer connections

Every SQLite connection that writes source tables (for example in a
connection-pool hook) must run `PRAGMA recursive_triggers = ON` on that
connection: the setting is per connection, and without it `INSERT OR REPLACE` /
`REPLACE` does not fire `DELETE` triggers for the rows it replaces, so the
materialized view silently keeps them. Nothing enforces or detects this: matview
sets it only on the connections it opens itself (the CLI's, and the Python
manager's). Prefer `INSERT ... ON CONFLICT (...) DO UPDATE` where update
semantics are intended. The Python API has a helper that sets and verifies the
pragma (no CLI; [docs/internal-api.md](docs/internal-api.md#sqlite-writer-connections)).

```sql
PRAGMA recursive_triggers = ON;   -- on every connection that writes source tables
```

#### SUM, TOTAL, AVG and VAR/STDDEV

- SQLite: `SUM`, `TOTAL` and `AVG` are maintained exactly. A group is folded
  incrementally only while it holds integers and the fold is provably identical
  to SQLite's own result; otherwise the affected group is recomputed from the
  source table with the view's own aggregate. A group holding any non-INTEGER
  value therefore costs O(rows in the group) per write with an index on the
  group key, and O(rows in the table) without one; join, `UNION ALL` and
  `DISTINCT` forms always recompute. Native `SUM` raises `integer overflow`
  when its integer running sum leaves the 64-bit range in scan order; like the
  original view, the materialized view raises it when it is read, never when
  the source tables are written (including multi-row statements whose
  intermediate states would overflow). Where the stored value is not certain
  (TEXT/BLOB values, or integers whose magnitudes add up to 2^62 or more) the
  maintenance replays `SUM` over the group in its scan order, one more pass
  over that group. Exclusions, rejected with `integer overflow` instead:
  `SUM(DISTINCT ...)` keeps the native aggregate (a write after which it
  overflows is rejected), and registering a join or `UNION ALL` view while its
  `SUM` overflows fails. An integer fold that never overflowed in trigger order
  is not re-checked in the view's scan order:
  [Resolve SQLite SUM Overflow Edge Cases](TODO.md). Joined-view recomputes have
  their own plan-order limitation:
  [Make SQLite Join SUM/TOTAL/AVG Recompute Visit Rows in the Original View's Order (or Reject)](TODO.md).

- SQLite: `VAR_POP`/`VAR_SAMP`/`STDDEV_POP`/`STDDEV_SAMP` (also with `DISTINCT`
  or `FILTER`) are **usually not correctly rounded**: over ordinary two-decimal
  data the stored double differs from the exact variance rounded once in the
  last bits (measured: 3000 rows in 499 groups, `VAR_POP`/`VAR_SAMP`/
  `STDDEV_SAMP(DISTINCT x)` differ in 363/368/286 groups, about 73%;
  non-`DISTINCT` in 285/292/206). SQLite has no native variance aggregate, so
  there is no engine "live view" for them: the result is matview's own
  definition (shifted binary64 sums; `STDDEV` takes the square root of the
  already rounded variance). This is the common case, not an edge case: it is
  verified bit-for-bit only where no intermediate rounding occurs (dyadic
  inputs with 0, 1, 2 or 4 distinct values), see
  [Make SQLite VAR/STDDEV Correctly Rounded (exact against a rational reference)](TODO.md).
  `BIT_*`/`BOOL_*` and the `NULL`/empty-group behaviour are exact.

#### Foreign-key actions

- SQLite runs foreign-key referential actions (`ON UPDATE`/`ON DELETE` `CASCADE`,
  `SET NULL`, `SET DEFAULT`) after the parent row changes but before the parent's
  `AFTER` trigger, so a join delta computed there would see the already-cascaded
  child rows. When such an FK path (direct, transitive, or self-referencing) links
  two sources of a Tier 1 join view, the view stays Tier 1 except for the `AFTER
  UPDATE` and/or `AFTER DELETE` triggers of the cascade-parent tables, which
  rebuild the view from the current state (exact by construction; O(view) per
  updated or deleted parent row). Only the events whose FK actions can reach the
  other source rebuild: an `UPDATE` fires only `ON UPDATE` actions and a `DELETE`
  only `ON DELETE` actions (a parent whose FKs are `ON DELETE` only rebuilds on
  `DELETE` alone); every `INSERT`, the other event and every write to the other
  tables stay O(1)-per-row deltas. This is announced as strategy `rebuild on
  cascading parent UPDATE/DELETE`; a coupled Tier 2 self-join refreshes fully on
  every write (`full refresh of the original query`). Both use the code
  `SQLITE_FK_CASCADE_JOIN_FULL_REFRESH`; `NO ACTION`/`RESTRICT` FKs keep plain
  incremental maintenance.

### PostgreSQL

PostgreSQL (11 or later) maintains every view with statement-level triggers and
transition tables, its only mechanism: one `AFTER INSERT`, `AFTER UPDATE` and
`AFTER DELETE` trigger per view and source table, plus `AFTER TRUNCATE` and a
`BEFORE` statement trigger that opens the statement bracket (see below)
(design: [docs/design-bulk-maintenance.md](docs/design-bulk-maintenance.md)).

- Each statement applies one consolidated signed delta (an `UPDATE` is its old
  rows retracted and its new rows inserted, so primary-key and group-key
  changes, swaps and cycles are one delta); a statement that changed no row
  returns at once. Statements that change no column the view reads still fire
  the triggers (transition tables cannot be combined with `UPDATE OF`).
- Shared backing rows are upserted in key order, so concurrent multi-row
  writers do not deadlock on them; empty groups are deleted only among the
  keys the statement retracted.
- Native recomputes (`MIN`/`MAX` and `BIT_AND`/`BIT_OR` after the extreme is
  retracted, `AVG` other than over integer columns, `VAR_*`/`STDDEV_*`,
  `BIT_XOR`, distinct aggregates, group-scoped and full recomputes) read the
  source tables after the statement's delta is applied (the group-scoped and
  full recomputes in a statement after the lock statement; see [Concurrency and
  isolation](#concurrency-and-isolation)).
- Partitioned sources: the triggers are installed on the partitioned table and
  on every partition at every level, because a statement on a partition fires
  only that partition's statement triggers. A partition attached or created
  after registration makes `--check-drift` report
  `"triggers_missing"`; `--repair` reinstalls the triggers. Writes through
  the parent are maintained meanwhile, direct writes to the new partition are
  not. A source that is itself a partition, or that has (or is) an `INHERITS`
  child, is refused at registration (SQLSTATE 0A000). `DETACH PARTITION`
  leaves the detached rows in the view and the maintenance triggers on the
  detached table (its writes still change the view): `--check-drift`
  reports `"triggers_orphaned"` and `--repair` rebuilds the view.
  `DROP` of a partition fires no trigger (DDL), so the view keeps the dropped
  rows until `--repair`, and `--check-drift` reports
  `"partitions_changed"` (`diff` reports `REPLACE`) by
  comparing the live partition tree against the OID-independent partition
  snapshot persisted in the catalog.
- `TRUNCATE` of a source (or of one partition) recomputes the view.
- The trigger functions run with the `search_path` of their creation
  (`SET search_path FROM CURRENT`), so a writer's own `search_path` cannot
  redirect the recomputes to other tables.
- One query that modifies two or more sources of a join view (a writable CTE,
  a multi-level FK cascade, `TRUNCATE ... CASCADE`, or a user trigger that
  writes another source) is maintained through a statement bracket: a `BEFORE`
  statement trigger per source opens it (the depth and the set of modified
  sources are kept in a transaction-local setting), the `AFTER` triggers stage
  each source's signed delta in `__matview_stg_<view>__<table>` instead of
  applying it, and the outermost closing trigger reconciles once by
  inclusion-exclusion. A statement that modifies one source runs the unchanged
  fast path with no staging writes; sequential statements in a PL/pgSQL
  function close the bracket after each statement.
- The lock table of a group-scoped view has a fixed size (the 1024 hash-bucket
  rows plus one whole-view row, so it is never pruned and never grows); each
  write updates the rows of its groups' buckets in ascending order.
- Large statements stay exact but slow down when their transition tables and
  recompute sorts exceed `work_mem` (measured: a 300k-row update of a `RANK()`
  view over 100k groups took 4.9 s at 4MB and 41 s at 64kB).
- PostgreSQL 16 and 17 are not in the PR gate (15 and 18 are); they run in the
  nightly deferred sweep (see [Engine support and test levels](#engine-support-and-test-levels)).
- Not tested: `pg_dump`/restore of a database with registered views (the
  drift check matches trigger functions by oid); replacing a maintenance
  function by hand (`CREATE OR REPLACE FUNCTION` keeps its oid).

### MySQL and MariaDB

MySQL and MariaDB behave differently from the other engines in these ways; the
details are in the sections linked.

- Every view needs `--ignore-limitations` (or `--accept-limitation
  MYSQL_NO_TRUNCATE_TRIGGER`) because `TRUNCATE` fires no triggers there, and a
  source with cascading foreign keys is refused by default (`--ignore-limitations`
  installs the view anyway, and results then go stale after a cascade)
  ([Refusals](#refusals)).
- Maintenance runs once per changed row, in the writer's transaction
  ([Performance and cost](#performance-and-cost)); concurrent writers can
  deadlock (error 1213) and must retry ([Concurrency and
  isolation](#concurrency-and-isolation)).
- DDL commits implicitly, so replacing a complete view is refused with exit
  code 3 ([Replacing a view](#replacing-a-view-and-changing-schemas)).
- Collations: case- and accent-insensitive and PAD SPACE collations group
  together, and MySQL PAD SPACE UCA collations fall back to a full refresh
  ([Group keys and collations](#group-keys-and-collations)).
- `VARIANCE`, `STDDEV` and `STD` mean the population statistics here, and
  MariaDB refuses some `VAR_*`/`STDDEV_*` shapes ([Refusals](#refusals)).
- Floating-point aggregates are refused unless accepted
  ([Floating-point aggregates on PostgreSQL and
  MySQL/MariaDB](#floating-point-aggregates-on-postgresql-and-mysqlmariadb)).
- A session that sets the maintenance-bypass variable is still maintained
  unless it also holds the per-connection lock ([Operations that bypass
  maintenance](#operations-that-bypass-maintenance)).
- Result metadata (nullability, `DECIMAL` precision, string length, the wire
  type of an integer expression key) is not yet derived exactly; values match
  ([Known limitations](#known-limitations)).

## Operating

### Initial population and backfill

By default `--apply` populates the view with one `INSERT ... SELECT`, in the
same transaction that installs it on SQLite and PostgreSQL (on MySQL/MariaDB the
DDL commits implicitly; the catalog row, which makes the triggers ignore writes,
is committed first and covers the window). `--no-populate` omits the population.

`--incremental-backfill` (with `--batch-size N`) installs the triggers and then
folds the existing rows in primary-key ranges, committing each batch. A
watermark in the catalog makes the triggers ignore rows that the backfill has
not reached yet, so writes can continue during the backfill. View shapes that
cannot use primary-key ranges (group-key or offset batches) run the backfill in
a snapshot (`REPEATABLE READ` on PostgreSQL and MySQL/MariaDB, a savepoint on
SQLite) instead. While a primary-key-range backfill runs, readers see a
partially populated view.

```sql file=readings.sql
CREATE TABLE readings (
    id     INTEGER PRIMARY KEY,
    sensor INTEGER NOT NULL,
    value  INTEGER NOT NULL
) STRICT;
```

```sql file=sensor_totals.sql
CREATE VIEW sensor_totals AS
SELECT sensor, COUNT(*) AS n, SUM(value) AS total
FROM readings
GROUP BY sensor;
```

Load some rows (the application's own work), install the view with a
chunked backfill, and read it back:

```sh run
python3 - <<'EOF'
import sqlite3
conn = sqlite3.connect("backfill.db")
conn.executescript(open("readings.sql").read())
conn.executemany("INSERT INTO readings VALUES (?, ?, ?)", [(i, i % 3, i) for i in range(1, 101)])
conn.commit()
EOF
python3 matview_sync.py --db backfill.db --view sensor_totals.sql --apply --incremental-backfill --batch-size 25 > /dev/null
python3 matview_sync.py --db backfill.db --check-drift
python3 - <<'EOF'
import sqlite3
conn = sqlite3.connect("backfill.db")
print(conn.execute("SELECT * FROM sensor_totals ORDER BY sensor").fetchall())
print(conn.execute("SELECT sensor, COUNT(*), SUM(value) FROM readings GROUP BY sensor ORDER BY sensor").fetchall())
EOF
```

```text output
{
  "sensor_totals": "ok"
}
[(0, 33, 1683), (1, 34, 1717), (2, 33, 1650)]
[(0, 33, 1683), (1, 34, 1717), (2, 33, 1650)]
```

A backfill fails closed. If it stops after committing progress, the original
error is reported (as a traceback, exit code 1), the watermark stays at the last committed batch (so the view
is incomplete but not double-counted), and nothing resumes it: `--check-drift`
reports the view as `backfill_incomplete`. Repair it with `--repair`. (The
Python API additionally refuses to resume it and shows the interrupted state
step by step: [Incremental backfill](docs/internal-api.md#incremental-backfill).)

`--apply --no-populate` registers the view without populating it: the view stays
empty and the triggers ignore writes, so `--check-drift` reports
`backfill_incomplete` until `--repair` populates it (running `--apply` again
fails with a traceback and exit code 1).

The standalone SQL that the CLI generates with `--incremental-backfill` (no
`--apply`) does not include the watermark protocol or the catalog at all: run
it with writes to the source tables stopped. Remaining known exclusions of the
backfill: [Fail-Closed Incremental Backfill (no silent missing or double-counted rows after a failed backfill)](TODO.md).

### Checking drift and repairing

`--check-drift --db D` compares each registered view with the live schema and
triggers and prints `{view: status}`. It exits 1 when any status is not `ok`
(unless `--repair` is also given, which exits 0 after printing the report).

| Status | Meaning | Fix |
| --- | --- | --- |
| `ok` | The view matches the live schema and its triggers are intact. | none |
| `drifted` | A table the view reads changed, or the registered definition changed. Any change to a referenced table counts, even to a column the view does not use: the signature covers every column. Maintenance of unused-column additions continues exactly. | `--repair`, or `--apply` of the view |
| `invalid` | The stored definition no longer compiles, or the source is unsupported (for example a dropped or renamed column, a cascading foreign key added on MySQL/MariaDB, a logical-replication subscription target on PostgreSQL). | Restore the schema, or register the view again with a definition that compiles |
| `backfill_incomplete` | An incremental backfill stopped before it finished; the view is incomplete but not double-counted. | `--repair` |
| `triggers_missing` | Maintenance triggers are gone (a table was dropped and re-created, or a partition was attached or created after registration on PostgreSQL). | `--repair` |
| `triggers_disabled` | PostgreSQL: `ALTER TABLE ... DISABLE TRIGGER` was run on a source. | `--repair` |
| `triggers_modified` | PostgreSQL: a maintenance or helper function body, its `search_path`, or a trigger definition was altered out of band. | `--repair` |
| `triggers_out_of_order` | SQLite: a user `AFTER` trigger created after registration that writes a source table or uses `RAISE(FAIL)`/`RAISE(IGNORE)` fires before the maintenance trigger, because SQLite fires the newest trigger first. MySQL/MariaDB: a user trigger placed before the maintenance trigger with `PRECEDES` writes another source of a multi-source view. | SQLite: `--repair` puts the maintenance triggers first. MySQL/MariaDB: `--repair` only repopulates, and `--apply` with a changed definition is refused (exit code 3; with an unchanged one it does nothing); dropping the view and registering it again (Python API only, see [Dropping a view](#dropping-a-view)) places them first |
| `triggers_orphaned` | PostgreSQL: maintenance triggers remain on a detached partition (`DETACH PARTITION` leaves the detached rows in the view). | `--repair` rebuilds the view |
| `partitions_changed` | PostgreSQL: a source table's partition tree changed out of band (a partition was dropped, detached and dropped, renamed or its bounds changed); `DROP` of a partition fires no trigger, so the view keeps the dropped rows until repaired. `diff` reports `REPLACE`. | `--repair` |

`--repair --db D` repopulates, or rebuilds after drift, each view in its own
transaction (there is no all-view atomicity; locking and isolation are in
[Concurrency and isolation](#concurrency-and-isolation)). It prints
`{view: "repaired"}` when it only repopulated and `{view: "rebuilt"}` when the
base-table schema changed or triggers were missing or out of order. On
MySQL/MariaDB a rebuild is a replacement and is refused with exit code 3. A rebuild is a replacement
([Replacing a view](#replacing-a-view-and-changing-schemas)). `diff` shows what a
registration would change.

### Replacing a view and changing schemas

- `--apply` with a changed definition, and a rebuilding `--repair`, replace a
  published view. On SQLite and PostgreSQL this is atomic: the old view stays
  readable and is restored if anything fails. Where that is impossible
  (MySQL/MariaDB, whose DDL commits implicitly, and replacements populated with
  `--incremental-backfill`), replacing a complete view is refused (exit code 3)
  before changing anything. The explicit alternative is to drop the view and
  register it again, so readers see the view disappear and refill (see
  [Dropping a view](#dropping-a-view)). A view whose backfill is incomplete can
  always be rebuilt.
- `--schema FILE --apply` runs the DDL in `FILE`, then registers the views in
  `--view`; it does not touch other registered views.
- A change to a table a view reads is reported by `--check-drift` as `drifted`
  and rebuilt by `--repair`, or by `--apply` of the view; on MySQL/MariaDB the
  rebuild is refused (exit code 3) because it cannot be atomic.

### Schema changes on source tables

What happens when a source table is altered outside matview, per engine, is the
tested matrix in [DML and trigger interactions](#dml-and-trigger-interactions)
(rows `ddl_add_unused_column`, `ddl_drop_used_column`, `ddl_rename_used_column`,
`ddl_drop_recreate_source`): adding a column the view does not use keeps the
view exact on every engine (`--check-drift` reports `drifted`); dropping a
column the view uses is refused by SQLite and makes writes fail closed on the
other engines; renaming one keeps SQLite maintaining the view (while
`--check-drift` reports `invalid`) and makes writes fail closed on the others; dropping and re-creating a source leaves the
view stale until `--check-drift` reports it and `--repair` fixes it. A
classification of every DDL statement as safe, needs-repair or invalid is not
yet documented (it is a `TODO.md` item).

### Dropping a view

The command line has no command to drop a view; only the Python API can
([docs/internal-api.md](docs/internal-api.md#replacement-schema-changes-and-repair)).
`diff --prune-removed` reports `DROP` for registered views that are absent from
`--view`, but the CLI cannot apply it ([CLI is the product surface](TODO.md)).

### Transactions and drivers

Lifecycle operations own their transaction or refuse. The CLI opens its own
connection from `--db` (SQLite through the standard-library `sqlite3`,
PostgreSQL through `psycopg2`, MySQL/MariaDB through `PyMySQL`) and runs each
lifecycle operation (`--apply`, `--repair`) in a transaction it owns; on
MySQL/MariaDB their DDL commits implicitly (see [Replacing a view and changing
schemas](#replacing-a-view-and-changing-schemas)). The `--schema` DDL is not
atomic: its statements run one by one, so those before a failing one stay
committed (the error is a traceback, exit code 1). The
maintenance itself runs inside the writer's own transaction (see
[Concurrency and isolation](#concurrency-and-isolation)). A caller's open transaction on the
connection of a lifecycle operation is refused before any SQL runs (exit code
4); that can only happen to an application that drives the Python API, which
also supports other drivers (APSW, SQLCipher, libSQL on SQLite) and documents
the per-driver behaviour: [Transactions and
drivers](docs/internal-api.md#transactions-and-drivers).

### Concurrency and isolation

Maintenance runs in the writer's transaction, so what concurrent writers can
observe depends on the engine. The statements below about locks, isolation levels
and deadlock rates on PostgreSQL, MySQL and MariaDB are attested by the code,
the native tests run in CI and recorded measurements; the documentation tests do
not exercise them.

- A view whose `HAVING` compares with an aggregate inside a scalar subquery
  (`HAVING COUNT(*) > (SELECT SUM(x) FROM t)`) is maintained by the
  group-scoped fallback, announced at registration with
  `exact result required: falling back to strategy group-scoped recompute`
  (code `HAVING_SUBQUERY_AGGREGATE_FALLBACK`). A
  write to a table the subquery reads recomputes every group. On
  MySQL/MariaDB, concurrent writers to that table deadlock (error 1213) and
  roll back: about 45% of writes with 4 concurrent writers in our
  measurement. The results stay exact; retry the rolled-back transactions.

- SQLite serializes writers database-wide; lifecycle operations reserve the
  writer lock before their DDL.
- PostgreSQL: see [PostgreSQL](#postgresql).
  - Writers of the same source table and the same group serialize on that
    group (its backing row, or for group-scoped views the lock row of the
    group's hash bucket: the view's lock table has a fixed 1024 bucket rows plus
    one whole-view row) and every recompute runs in a statement after that
    lock, so under `READ COMMITTED` it reflects every committed writer of the
    group. Writers of different groups do not wait for each other unless their
    groups hash to the same bucket, which only makes them wait. A whole-view
    recompute (`TRUNCATE`, or a write to a table a subquery reads) locks every
    row, in ascending order.
    A group is identified by a canonical text of its key that is equal
    exactly when the keys are equal under the key type's equality, in any
    session (see [Group keys and collations](#group-keys-and-collations)).
  - Full-recompute views (`atomic_query_sync`, for example a plain join)
    serialize all their writers on one per-view lock row. A writer can then
    also deadlock (SQLSTATE 40P01) with another transaction that holds a row
    lock it needs, where independent row writes would only have waited.
  - Under `REPEATABLE READ` and `SERIALIZABLE` a writer whose snapshot
    predates a committed change of a group (or of a full-recompute view) it
    maintains fails with a serialization error (SQLSTATE 40001).
  - Applications must retry on 40001 and 40P01.
  - Join views (algebraic joins, and group-scoped views over joins) also
    serialize all their writers on the view's lock row `0`, taken exclusively
    in a statement before a writer joins its delta with the other sources, so
    two transactions that write *different* sources of a join aggregate (for
    example one inserts into `t`, the other renames a row of `d` in `SELECT
    d.name, SUM(t.v) FROM t JOIN d ...`) do not miss each other's change under
    `READ COMMITTED`; under `REPEATABLE READ`/`SERIALIZABLE` the second writer
    fails with 40001, and the deadlock note above applies.
- PostgreSQL `--repair`: on the repopulate (`"repaired"`) path, acquires
  `SHARE` locks on the view's referenced source tables (in deterministic sorted
  order, after the catalog lock) before clearing and repopulating, so under
  `READ COMMITTED` writers serialize cleanly while concurrent readers
  (`ACCESS SHARE`) remain unblocked (verified natively). Rebuilding after
  schema drift or missing triggers (`"rebuilt"`) takes the DDL locks of a
  replacement (which block readers while running). Under
  `REPEATABLE READ` and `SERIALIZABLE`, matview's triggers fence the
  view's catalog row (`SELECT ... FOR SHARE`), so any transaction whose
  snapshot predates `--repair` (or initial registration/rebuild/backfill)
  fails closed with SQLSTATE `40001` (`serialization_failure`) instead of
  silently diverging, while concurrent `REPEATABLE READ`/`SERIALIZABLE` writers
  do not block each other and `READ COMMITTED` writers take no catalog lock
  from the repair fence (verified natively; standalone CLI SQL without a
  catalog table does not emit the catalog fence).
- MySQL/MariaDB (InnoDB, `READ COMMITTED`, `REPEATABLE READ`, and
  `SERIALIZABLE`):
  - Single-table algebraic triggers update backing rows under InnoDB row locks,
    and single-table recomputed aggregates (`MIN`/`MAX`/`BIT_AND`/`BIT_OR`,
    variance/stddev, and opted-in float aggregates) read current committed rows
    with `LOCK IN SHARE MODE` (so `READ COMMITTED` with `binlog_format=ROW`
    does not read a stale pre-lock statement snapshot).
  - `--repair` runs in a transaction-local `REPEATABLE READ` transaction
    (preserving the session's own isolation level) that acquires
    clustered-index next-key shared locks (`LOCK IN SHARE MODE`) on all
    referenced base tables in sorted order before clearing and repopulating the
    store — serializing with concurrent writers under all three isolation
    levels. The repair transaction itself does not rely on a particular
    `binlog_format`; `READ COMMITTED` application writers still need row-based
    logging whenever the binary log is enabled (a server rule, not a matview
    option). The native tests run with binary logging disabled, so no
    `binlog_format` is exercised.
  - Cost of the `READ COMMITTED` recompute locks: concurrent `READ COMMITTED`
    writers on a `MIN`/`MAX`/`BIT_AND`/`BIT_OR` view can deadlock (measured: 4
    writers, about 300 commits: 15 retryable `1213` deadlocks), in exchange for
    never reading a stale pre-lock statement snapshot (which would silently
    leave a stale minimum/maximum).
  - Applications must retry transient InnoDB lock/snapshot errors (`1213`,
    `1205`, and `1020` `ER_CHECKREAD` under MariaDB 11.6+
    `innodb_snapshot_isolation=ON`).
  - Known `READ COMMITTED` exclusions (silent: nothing rejects or announces them per view; tracked as P0 in TODO.md): (1) two concurrent `READ COMMITTED`
    transactions writing *different* base tables of a join view do not take
    partner-table shared locks and can miss each other's delta under
    `binlog_format=ROW`; (2) two concurrent `READ COMMITTED` writers racing on
    an initially empty keyless Tier 3 backing store (`DELETE` locks zero rows
    without gap locks) can duplicate rows until `--repair`.

### Performance and cost

- `algebraic_delta` avoids work proportional to table size for the shapes it
  covers; this is not a constant-time guarantee. Join fan-out, group sizes,
  indexes and the engine's plans still decide the cost of each write.
- Tier 2 and tier 3 views, and the recomputed aggregates above, read the source
  tables on every relevant write. Create the recommended base indexes
  (`diff` prints them as performance notes with their reasons; `--json`:
  `diagnostics.details.base_index_recommendations`,
  `recommended_base_indexes` and `performance_notes`); `matview` does not
  create indexes on your tables. It does create indexes on its own backing and
  auxiliary tables, plus any you request with `--index`.
- On PostgreSQL a statement of N rows runs each view's maintenance once
  (see [PostgreSQL](#postgresql)); on SQLite and
  MySQL/MariaDB maintenance runs once per row.
- For large one-off loads there is no CLI operation yet (Python API only, see
  [Bulk changes](docs/internal-api.md#bulk-changes)); for large initial
  populations see [Initial population and backfill](#initial-population-and-backfill).

## Troubleshooting



### Diagnostics catalog

Every code the compiler can emit, how it reaches you and what to do. The table is
generated from a catalog in which each entry is compiled through the command line
by the documentation tests, so a code that is added, removed or no longer
triggered fails them. Refusals exit with code 2; fallbacks, relaxed modes and
notes never change the exit code. The message format is described under
[Maintenance strategies and tiers](#maintenance-strategies-and-tiers) and
[Refusals](#refusals).

<!-- BEGIN GENERATED: diagnostics -->
| Code | Kind | When | What to do |
| --- | --- | --- | --- |
| `NONDETERMINISTIC_EXPR` | refusal | The view calls a non-deterministic function (`RANDOM()`, `RAND()`, `UUID()`, `NOW()`, `CURRENT_TIMESTAMP`, `CURRENT_DATE`, `CURRENT_TIME`, `CLOCK_TIMESTAMP()`, `SYSDATE()`, `GEN_RANDOM_UUID()`): a stored value would differ from the live view's next evaluation. | Store the timestamp or random value in an explicit column of the base table and select that column. `--ignore-limitations` installs the view anyway, with the value frozen at write time. |
| `MYSQL_NO_TRUNCATE_TRIGGER` | refusal | Every view over tables on MySQL or MariaDB: `TRUNCATE TABLE` fires no triggers there (MySQL has no `AFTER TRUNCATE` trigger), so the view would keep rows the table no longer has. | Never run `TRUNCATE TABLE` on a source table (use `DELETE FROM`), then install with `--ignore-limitations`. |
| `MYSQL_FK_CASCADE_NO_TRIGGER` | refusal | A source table on MySQL or MariaDB declares a cascading foreign-key action (`ON DELETE` or `ON UPDATE` with `CASCADE` or `SET NULL`): InnoDB runs no triggers for cascaded changes. | Declare the foreign key `NO ACTION` or `RESTRICT` and perform the cascading deletes and updates explicitly in application SQL. `--ignore-limitations` installs the view anyway, but cascaded changes then never reach it. |
| `SQLITE_VERSION_NO_WINDOW_FUNC` | refusal | The view uses a window function and the target is SQLite older than 3.25.0. | Target SQLite 3.25 or later, or rewrite the query without `OVER (...)`. |
| `MYSQL_VERSION_NO_WINDOW_FUNC` | refusal | The view uses a window function and the target is MySQL older than 8.0 or MariaDB older than 10.2. | Target MySQL 8.0 or later (MariaDB 10.2 or later), or rewrite the query without `OVER (...)`. |
| `POSTGRES_VERSION_NO_STATEMENT_TRIGGERS` | refusal | The target is PostgreSQL older than 11: maintenance uses statement-level triggers with transition tables, which need `EXECUTE FUNCTION` triggers. | Target PostgreSQL 11 or later. |
| `ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE` | refusal, per-code opt-in | PostgreSQL, MySQL or MariaDB: `SUM`/`AVG`/`VAR_*`/`STDDEV_*` (also as window aggregates) over approximate or not provably exact arguments such as `DOUBLE PRECISION`. They accumulate in the order the live view's plan reads rows (index or range scan, sort-based grouping, parallel aggregation, join order), so no maintained value equals the live view for every way the engine may execute it. | Aggregate an exact type (integer, `DECIMAL`/`NUMERIC`). Or accept it with `--accept-limitation ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE` for best-effort maintenance: race-free native recompute, equal to the live view only when the live view evaluates in that order. `--ignore-limitations` does not cover it. |
| `ORDER_SENSITIVE_AGGREGATE_NO_RACE_FREE_RECOMPUTE` | refusal, per-code opt-in | An order-sensitive floating-point aggregate (see `ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE`) in a view that is not maintained by the single-table locked recompute: joins, window functions, and `UNION ALL` aggregates on MySQL/MariaDB. Rounding can accumulate across writes and concurrent writers are not verified to be serialized. | Aggregate an exact type, or materialize the aggregate over a single table. Or accept this code together with `ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE`; values can then drift from the live view until `--repair`. `--ignore-limitations` does not cover it. |
| `MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX` | refusal, per-code opt-in | MySQL or MariaDB: an order-sensitive aggregate is recomputed per group with a locking read, and no index of the source table has the `GROUP BY` columns as its leading columns. InnoDB would then lock the whole table and concurrent writers of different groups deadlock. | Create an index on the source table whose leading columns are the `GROUP BY` columns, group by plain columns, or aggregate an exact type. Accepting the code keeps the deadlock risk. `--ignore-limitations` does not cover it. |
| `FULL_REFRESH_FALLBACK` | exact fallback | No incremental strategy applies to the query shape (a CTE that cannot be inlined, a derived table, an unsupported set operation, window functions without a common `PARTITION BY`, a top-level `ORDER BY`/`LIMIT`, a correlated scalar subquery, a global aggregate that cannot be folded). Every write to a table the view reads re-runs the original query. | Rewrite the view as a single-level `GROUP BY` or projection over base tables, without CTEs, derived tables, correlated subqueries or a top-level `ORDER BY`/`LIMIT`, so that a cheaper strategy applies. Otherwise nothing is needed: the result is exact. |
| `UNRECOGNIZED_AGGREGATE_GROUP_RECOMPUTE` | exact fallback | A grouped view uses an aggregate without an algebraic delta rule (for example `PERCENTILE_CONT(...) WITHIN GROUP`). Each affected group is recomputed from the base rows with the view's own aggregate. | Nothing is needed for an exact result. Index the source table on the `GROUP BY` columns to keep each recompute proportional to the group's rows (`diff --json` lists `recommended_base_indexes`). |
| `DISTINCT_AGGREGATE_GROUP_RECOMPUTE` | exact fallback | A `DISTINCT` aggregate has no algebraic delta rule in the view's shape: one with `FILTER`, one over a join, or one other than `COUNT`/`SUM`/`AVG`. Each affected group is recomputed with the view's own aggregate. | Nothing is needed for an exact result. Index the source table on the `GROUP BY` columns to keep each recompute proportional to the group's rows (`diff --json` lists `recommended_base_indexes`). |
| `UNRECOGNIZED_AGGREGATE_FULL_REFRESH` | exact fallback | An aggregate without an algebraic delta rule in a view that has no plain `GROUP BY` whose groups could be recomputed separately (a global aggregate), or whose top-level `ORDER BY`/`LIMIT` needs the whole result. | Nothing is needed for an exact result. With a `GROUP BY`, dropping the top-level `ORDER BY`/`LIMIT` (order when reading the view) enables the cheaper group-scoped recompute. |
| `ORDER_SENSITIVE_AGGREGATE_FULL_REFRESH` | exact fallback | A string, array or JSON aggregate (`GROUP_CONCAT`, `STRING_AGG`, `ARRAY_AGG`, `json_group_*`, ...) or an order-dependent window function whose result depends on the order rows are read, without an `ORDER BY` that is a total order of the input rows (covering the primary key of every source). Only re-running the original query reads the rows as the live view does. | Add an `ORDER BY` inside the aggregate call (or the window) that covers the primary key of every source, for example `STRING_AGG(s, ',' ORDER BY id)`, to get the group-scoped recompute exactly. Or accept a non-reproducible element order with `--accept-limitation AGGREGATE_ORDER_NOT_REPRODUCIBLE` (relaxed). |
| `OPAQUE_AGGREGATE_FULL_REFRESH` | exact fallback | Only with a live connection that classified the function: a grouped view's select list calls a function that is not a known built-in over columns that are not `GROUP BY` keys, so its order sensitivity is unknown. Offline generation reports `UNCLASSIFIED_FUNCTION_FULL_REFRESH` for such a view instead. | Nothing is needed for an exact result. |
| `GROUPING_SETS_FULL_REFRESH` | exact fallback | The view uses `GROUP BY ROLLUP`, `CUBE`, `GROUPING SETS` or `WITH ROLLUP`, which is not decomposed into incrementally maintained grouping levels. | Rewrite the view as a `UNION ALL` of plain `GROUP BY` queries, one per grouping level, so that each level is maintained incrementally. |
| `HAVING_SUBQUERY_AGGREGATE_FALLBACK` | exact fallback | A grouped view's `HAVING` compares with an aggregate inside a scalar subquery, which the algebraic decomposition cannot maintain. A write to a table the subquery reads recomputes every group; other writes recompute the touched groups. | Move the scalar-subquery condition out of `HAVING`, for example by filtering when reading the view. |
| `COLLATION_KEY_FALLBACK` | exact fallback | SQLite, MySQL or MariaDB: a `GROUP BY`, `DISTINCT`, set-operation or `DISTINCT`-aggregate key has a collation the key text cannot reproduce exactly (for example an application-defined SQLite collation, or a `MEDIUMTEXT`/`LONGTEXT` key on MySQL/MariaDB). Every write to a table the view reads re-runs the original query. | Group by a plain base-table column (or an expression with an explicit `COLLATE`) whose collation is supported (SQLite `BINARY`/`NOCASE`/`RTRIM`; MySQL/MariaDB any single-level collation), keep `DISTINCT`, set-operation, join and `DISTINCT`-aggregate keys on byte-exact collations, or fold the value explicitly. |
| `UNCLASSIFIED_FUNCTION_FULL_REFRESH` | exact fallback | Offline generation, or a connection that cannot read the engine's function catalog, meets a function that is neither modelled nor a known built-in: it may be an aggregate or a scalar, and only re-running the original query is exact for both. (Offline on PostgreSQL and MySQL/MariaDB the select item also needs an explicit `CAST` so its result type is known.) | Register the view against the live database (`--db`) so the CLI reads the function catalog. On MySQL/MariaDB grant the connection read access to `performance_schema.user_defined_functions` (MySQL) or `mysql.func` and `mysql.proc` (MariaDB); SQLite needs a driver/build with `PRAGMA function_list`. |
| `SQLITE_FK_CASCADE_JOIN_FULL_REFRESH` | exact fallback | SQLite: a join view whose source tables are linked by a cascading foreign-key action. SQLite runs the cascade before the parent table's `AFTER` trigger, so incremental join deltas would double-count or miss changes; the view is rebuilt when a cascade parent row is deleted or updated (or, for shapes that cannot be rebuilt that way, on every write). | Replace the cascading `ON UPDATE`/`ON DELETE` actions between the joined tables with `NO ACTION` or `RESTRICT` and update or delete the child rows explicitly, so that every write is maintained incrementally. |
| `AGGREGATE_ORDER_NOT_REPRODUCIBLE` | per-code opt-in | The name of the opt-in, not a refusal: string, array and JSON aggregates without a total `ORDER BY` get an exact full refresh by default (`ORDER_SENSITIVE_AGGREGATE_FULL_REFRESH`); accepting this code keeps the cheaper group-scoped recompute, whose element order can differ from the live view's. | Pass `--accept-limitation AGGREGATE_ORDER_NOT_REPRODUCIBLE` to accept the order (reported as `ORDER_SENSITIVE_RELAXED_GROUP_RECOMPUTE`), or add a total `ORDER BY` inside the aggregate to get the cheaper strategy exactly. The floating-point opt-in `ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE` is separate. |
| `ORDER_SENSITIVE_RELAXED_GROUP_RECOMPUTE` | relaxed | `AGGREGATE_ORDER_NOT_REPRODUCIBLE` was accepted and the view has a string/array/JSON aggregate (or an order-dependent window function) without a total order: the group-scoped recompute is kept, and its element order or tie-breaking can differ from the live view's. | To return to exact, stop accepting `AGGREGATE_ORDER_NOT_REPRODUCIBLE` (the view then gets an exact full refresh), or add an `ORDER BY` inside the aggregate call (or the window) that is a total order of the input rows. |
| `SQLITE_STRICT_RECOMMENDED` | note | SQLite: `SUM`/`TOTAL`/`AVG` over `INTEGER`-affinity columns, which can also hold `REAL` or `TEXT` values (so a group is recomputed whenever one is stored), or an incremental backfill over a `WITHOUT ROWID` table whose integer key is not trusted. A recommendation only: the result is exact either way. | Make the source table `STRICT` (SQLite 3.37 or newer). SQLite cannot alter a table into `STRICT`: create it anew with `STRICT`, copy the rows, drop the old table, rename the new one, and register the view again. |
| `MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT` | note | MySQL 8.4 or 9.7: a grouped integer key equals an indexed generated column. MySQL itself reports `INT` for that `GROUP BY` without the index and `BIGINT` when the optimizer serves the `GROUP BY` through it; the values are identical, only the result-set type code is plan-dependent, and the materialized view stores `INT`. | Nothing to change: the values are identical. |
| `FLOAT_EXACT_REFRESH` | defined, not emitted | Reserved: the code is defined, but no compiler path emits it (floating-point order-sensitive aggregates are governed by `ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE`). | Nothing: it never appears. |
| `FLOAT_RELAXED_MAINTENANCE` | defined, not emitted | Reserved: the code is defined, but no compiler path emits it (floating-point order-sensitive aggregates are governed by `ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE`). | Nothing: it never appears. |

<!-- END GENERATED: diagnostics -->

### Common problems and fixes

| Symptom | Cause | Fix |
| --- | --- | --- |
| `WARNING: Refusing to create materialized view ...` on MySQL/MariaDB, code `MYSQL_NO_TRUNCATE_TRIGGER` | `TRUNCATE` fires no triggers there. | `--ignore-limitations`, and never `TRUNCATE` a source table; use `DELETE` ([Overriding a limitation](#overriding-a-limitation)). |
| Refusal naming `ORDER_SENSITIVE_AGGREGATE_NOT_REPRODUCIBLE` | A floating-point `SUM`/`AVG`/`VAR_*`/`STDDEV_*` on PostgreSQL, MySQL or MariaDB. | For `SUM`/`AVG`, use an integer or `DECIMAL` column (exact); MySQL/MariaDB `VAR_*`/`STDDEV_*` are refused for every argument type, so only the best-effort opt-in applies ([Floating-point aggregates on PostgreSQL and MySQL/MariaDB](#floating-point-aggregates-on-postgresql-and-mysqlmariadb)). |
| `ERROR:` about an unknown function, or about `VARIANCE`/`STDDEV`/`STD` (all three on SQLite, `STD` on PostgreSQL) | The engine does not define it with a known meaning. | Use `VAR_POP`/`VAR_SAMP`/`STDDEV_POP`/`STDDEV_SAMP`; on MariaDB cast the argument to `DOUBLE` ([Refusals](#refusals)). |
| Registration refused with a hint to wrap an expression in `CAST(... AS <type>)` | The native result type of an expression over an aggregate without an algebraic rule cannot be determined. | Add the `CAST` ([Aggregates and fallbacks](#aggregates-and-fallbacks)). |
| Exit code 3 | The view cannot be replaced atomically (MySQL/MariaDB, or an incremental-backfill replacement). | Drop the view through the Python API and register it again; on SQLite and PostgreSQL an incremental-backfill replacement can also be re-run without `--incremental-backfill` ([Replacing a view](#replacing-a-view-and-changing-schemas)). |
| Exit code 4 | The connection already has an open transaction. | Do not open a transaction on the connection used for lifecycle operations ([Transactions and drivers](#transactions-and-drivers)). |
| `--check-drift` is not `ok` | A schema or trigger changed. | The status table in [Checking drift and repairing](#checking-drift-and-repairing). |
| `backfill_incomplete` | An incremental backfill stopped. | `--repair`. |
| PostgreSQL `40001` or `40P01`, MySQL/MariaDB `1213`, `1205` or `1020` | Concurrent writers conflicted. | Retry the transaction ([Concurrency and isolation](#concurrency-and-isolation)). |
| Writes to a source table became slow | A tier 2 or tier 3 view reads the source on every write, or a recommended index is missing. | `diff` prints the recommended base indexes and performance notes ([Performance and cost](#performance-and-cost)). |
| A view stays stale after `INSERT OR REPLACE` on SQLite | The connection runs without `PRAGMA recursive_triggers = ON`. | [SQLite writer connections](#writer-connections). |
| Registration refused on PostgreSQL with `SQLSTATE 0A000` | A nondeterministic collation, an anonymous `record` key, a source that is itself a partition, or an `INHERITS` parent or child. | [Group keys and collations](#group-keys-and-collations), [PostgreSQL](#postgresql). |
| Registration refused on a PostgreSQL logical-replication subscriber | The apply worker fires only row-level triggers. | Maintain the view on the publisher ([DML and trigger interactions](#dml-and-trigger-interactions)). |

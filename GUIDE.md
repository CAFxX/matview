# matview user guide

The reference companion to the [README](README.md): the exact guarantee, how a
view is compiled, the supported SQL and its refusals, per-engine behaviour,
operations, and the known limitations. Contributor and CI material is in
[CONTRIBUTING.md](CONTRIBUTING.md). This guide documents the command line
(`python3 matview_sync.py`), which is the product surface; the Python API is
internal and described only in [docs/internal-api.md](docs/internal-api.md).

- [The guarantee](#the-guarantee)
- [How it works](#how-it-works)
- [Installation](#installation)
- [Command-line reference](#command-line-reference)
- [Supported SQL and refusals](#supported-sql-and-refusals)
- [DML and trigger interaction support](#dml-and-trigger-interaction-support)
- [Engine support](#engine-support)
- [Operations guide](#operations-guide)
- [Known limitations](#known-limitations)

## The guarantee

For every registered view, reading the materialized view must return exactly
what the original `SELECT` returns over the current contents of the source
tables: same rows, same multiplicities, same values. There are no tolerances;
any difference is a bug. When `matview` can detect that it cannot keep this
guarantee for a view on a given engine, it refuses to install it (see
[Supported SQL and refusals](#supported-sql-and-refusals)) unless you opt in
explicitly.

The guarantee is the design target and what the tests check. It is not yet met
everywhere: the open divergences known today are listed under
[Known limitations](#known-limitations).

## How it works

Registering a view `customer_sales` creates:

| Object | Name (default prefix `__matview_`) | Purpose |
| --- | --- | --- |
| Reader view | `customer_sales` | What applications query. Materialized views retain their declared logical SQL name. Writes to it are rejected (SQLite: `__matview_trg_customer_sales__ro_ins` / `_ro_upd` / `_ro_del` triggers; PostgreSQL: a `__matview_trg_customer_sales__readonly` trigger; MySQL/MariaDB: the view is not updatable, errors 1471/1288; on MySQL it reads the store through a merged derived table so queries use the store's indexes, and `information_schema.VIEWS.IS_UPDATABLE` reads `YES` there although every write is refused; MariaDB keeps `ALGORITHM = TEMPTABLE`, whose `IS_UPDATABLE` is `NO`). |
| Backing table | `__matview_store_customer_sales` | Stores the materialized rows. |
| Maintenance triggers | `__matview_trg_customer_sales__<table>_ai` / `_ad` / `_au` (PostgreSQL: statement-level, `__matview_trg_<hash>_customer_sales__<table>_bs` / `_ai` / `_au` / `_ad` / `_trunc`) | Apply the effect of each `INSERT` / `DELETE` / `UPDATE` on a source table (on PostgreSQL through generated trigger functions, see [PostgreSQL maintenance](#postgresql-maintenance)). |
| Auxiliary tables and indexes | `__matview_...` | Reference counts and lookups needed by some query shapes. |
| Catalog | `__matview_catalog` | Registered definitions, generated object names and backfill state. |

All internal objects use the prefix (configurable with
`--object-prefix`); the reader view does not. The triggers run inside the
transaction that modifies the source table, so a committed write and its
effect on the materialized view are committed together, and a rollback undoes
both.

The compiler picks one of three maintenance strategies from the query shape.
`diff` reports the choice (`Strategy:`, `Selection Reason:` and, for a
fallback, `Fallback Reason:`; with `--json` `diagnostics.strategy`, `tier`,
`selection_reason` and `fallback_reason`); `--strict` refuses any view that
does not get the first one.

| Strategy (as printed by `diff`) | Work per source-row change | Used for |
| --- | --- | --- |
| `algebraic_delta` (tier 1) | Applies the row's delta to the affected result row(s). | Single-table `GROUP BY` aggregates (`COUNT`, `SUM`, `TOTAL`, `AVG`, `MIN`, `MAX`, `VAR_*`, `STDDEV_*`, `BIT_*`, `BOOL_*`, `COUNT/SUM/AVG(DISTINCT ...)`, `FILTER (WHERE ...)`, `HAVING`); aggregates over `INNER`/`CROSS JOIN`s; `UNION`, `INTERSECT`, `EXCEPT`; `SELECT DISTINCT`; projections of a table with a primary key; aggregates over `UNION ALL` and simple CTEs/derived tables. |
| `group_scoped_delta` (tier 2) | Recomputes the affected groups (or window partitions) from the source tables. | Grouped queries with aggregates that have no algebraic rule and whose result does not depend on the input order (`percentile_cont`/`percentile_disc`, `mode()`, hypothetical-set `rank()`, `regr_count`, `range_agg`, ...), or that are fed their rows in a total order (an aggregate-level `ORDER BY` covering the primary key of every source table: `ARRAY_AGG(x ORDER BY id)`, `JSON_AGG`, `JSONB_AGG`, `STRING_AGG`, `GROUP_CONCAT`, `json_group_array`, `corr`/`regr_*`, ...); `LEFT JOIN`; window functions with `PARTITION BY`. |
| `atomic_query_sync` (tier 3) | Recomputes the whole result. | Everything else that compiles: order-sensitive aggregates without an inner `ORDER BY` (`GROUP_CONCAT(x)`, `STRING_AGG(x, ',')`, `ARRAY_AGG(x)`, `JSON_ARRAYAGG`, `ANY_VALUE`, `regr_slope`, `corr`, `covar_*`, user-defined aggregates), `GROUP BY ROLLUP`/`CUBE`/`GROUPING SETS`/`WITH ROLLUP`, ungrouped views with such aggregates, window functions without `PARTITION BY`, `ORDER BY ... LIMIT`, subqueries in `WHERE`/`SELECT`, other CTEs, projections of a table without a primary key. |

Every fallback to tier 2 or 3 for these shapes is announced at registration. A
generation or `--apply` run prints it on stderr as a Python
`MatviewDiagnosticWarning`; `diff` shows it as the fallback reason (and in
`--json`). The text reads `exact result required: falling back to strategy
<full refresh of the original query | group-scoped recompute>. Why: ... Cost:
<per engine> To change it: ...`, with the codes
`UNRECOGNIZED_AGGREGATE_GROUP_RECOMPUTE`, `DISTINCT_AGGREGATE_GROUP_RECOMPUTE`,
`QUOTIENT_AGGREGATE_GROUP_RECOMPUTE` (MySQL/MariaDB: `SUM`, `AVG`, `MIN`, `MAX` or
`COUNT(DISTINCT)` of an argument with a division, recomputed per group by the engine itself),
`QUOTIENT_AGGREGATE_FULL_REFRESH` (the same aggregates in a view of several tables, which
no per-group query reproduces) and `UNINDEXED_GROUP_RECOMPUTE_FULL_REFRESH` (MySQL/MariaDB:
a per-group recompute whose `GROUP BY` columns have no index, such as `SUM(v / 3)` or `AVG(v / 3)`;
create the index named in the message to get the group-scoped recompute),
`UNRECOGNIZED_AGGREGATE_FULL_REFRESH`, `ORDER_SENSITIVE_AGGREGATE_FULL_REFRESH`,
`OPAQUE_AGGREGATE_FULL_REFRESH` and `GROUPING_SETS_FULL_REFRESH` (the other
fallback codes are `FULL_REFRESH_FALLBACK`, `HAVING_SUBQUERY_AGGREGATE_FALLBACK`,
`COLLATION_KEY_FALLBACK`, `UNCLASSIFIED_FUNCTION_FULL_REFRESH`,
`SET_RETURNING_FULL_REFRESH`, `VALUES_FUNCTION_FULL_REFRESH` (a MySQL
`VALUES(col)` or MariaDB `VALUE(col)` call, which fails inside an incremental
trigger), `SQLITE_FK_CASCADE_JOIN_FULL_REFRESH`,
`DEPENDENCY_MISMATCH_FULL_REFRESH` and `UNPINNED_ROWID_FULL_REFRESH`, described
below and in the sections that follow).

- `UNPINNED_ROWID_FULL_REFRESH` (SQLite): the view names the implicit `rowid`
  (`_rowid_`, `oid`) and a table it reads has no `INTEGER PRIMARY KEY`, so
  `VACUUM` may renumber its rows without firing a trigger. Every write re-runs
  the view; between a `VACUUM` and the next write the view shows the old numbers
  (`repair_view()` refreshes it). With an `INTEGER PRIMARY KEY` the view is
  maintained incrementally.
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
  `ARRAY_AGG` is stored as an array); `COALESCE(<agg>, '<literal>')` and a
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
- A SQLite driver or build without `PRAGMA function_list` cannot say whether a
  call is deterministic (or an aggregate): a view with any function call is
  refused, with the remedy (a build that offers the pragma, or no calls).
- Where the catalog cannot be read (a MySQL/MariaDB user without access to
  `performance_schema`/`mysql.func`/`mysql.proc`), and in offline generation, a call of a function that
  is neither modelled nor a known built-in may be an aggregate or a scalar: the
  view gets the always-exact full refresh of the original query, announced as
  `UNCLASSIFIED_FUNCTION_FULL_REFRESH` (offline, PostgreSQL/MySQL need a `CAST`
  to type such a column).
- Stored column types. Registration on PostgreSQL, MySQL and MariaDB stores
  every output column with the type and collation the server itself gives the
  view (it binds the definition on a second, matview-owned connection: a
  view in a rolled-back transaction on PostgreSQL, a short-lived view on
  MySQL/MariaDB, which needs `CREATE VIEW` and `DROP` on the database), and
  checks the created columns against them before anything is registered. A
  view the server cannot bind this way (pseudo-type columns, names that
  resolve only to the caller's temporary tables, missing privileges) is
  refused with the reason and a remedy. SQLite and offline
  generation from schema text type the columns from the declared base-table
  types.
- Watched tables and columns. Registration (SQLite included) asks the engine
  which base tables the view reads, through plain views, PostgreSQL partitions
  included, and which of their columns: the maintenance triggers go on exactly
  those tables, and an `UPDATE` that changes none of the columns read is
  skipped. A view whose own reading by matview finds other tables (a CTE or
  derived table named like a table) gets the always-exact full refresh,
  announced as `DEPENDENCY_MISMATCH_FULL_REFRESH`; give every CTE and derived
  table a name no table has to keep incremental maintenance. A view the
  engine cannot fully account for (a PostgreSQL inheritance child, a
  PostgreSQL function that is not `IMMUTABLE`, any call of a MySQL/MariaDB
  stored function (its `NO SQL` or `CONTAINS SQL` declaration does not stop its
  body from reading a table the view never names; inline the body or join the
  table in the view), relations it cannot resolve) is refused with
  a remedy, as is a SQLite view that reads the registering connection's
  temporary objects. `check_schema_drift` reports a view whose triggers no
  longer cover those tables (an attached partition, say) as `triggers_missing`
  or `triggers_orphaned`; `repair_view` reinstalls them. Offline generation
  watches every column of matview's own table list.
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
  group-scoped recompute`; separate from the floating-point codes
  `FLOAT_REASSOCIATION_ALLOWED` and `FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED`).

Some tier-1 aggregates still read the source table for the affected group:
`MIN`/`MAX`/`BIT_AND`/`BIT_OR` when a value is removed, and on SQLite
`SUM`/`TOTAL`/`AVG` over non-integer values (see
[Floating-point aggregates](#floating-point-aggregates)).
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

### Columns and tables matview adds, and why

Everything matview adds to its own tables is either needed for exactness or for
O(1) per-row maintenance, or it is listed in `TODO.md` as removable. Backing
tables keep the view's output columns plus (names start with `__mv_`):

| Column / table | When | Why it is needed |
| --- | --- | --- |
| `__mv_pk` (text) | Group keys that can be `NULL`, and `UNION`/`INTERSECT`/`EXCEPT` views | The group's canonical key: `NULL` group keys compare equal in `GROUP BY` but not in a unique index; it is the `ON CONFLICT` / `UPSERT` target. A table whose key columns are `NOT NULL` is keyed by them instead (no surrogate). |
| `__mv_global_id` | Aggregate without `GROUP BY` | One fixed row (a global aggregate returns a row even over no input). |
| `__mv_row_count` | Grouped views without a projected `COUNT(*)`; `DISTINCT`, `UNION`/`INTERSECT`/`EXCEPT` and `UNION ALL` projections | Multiplicity of the row or group: it is deleted when the count reaches zero (reused as the `COUNT(*)` column when there is one). |
| `__mv_cnt_<col>` | `SUM`/`AVG` of a nullable argument, `BOOL_AND`/`BOOL_OR` | `SUM` must be `NULL` (not 0) when the group has no non-NULL value; `AVG = sum / count`. |
| `__mv_sum_*`, `__mv_sum2_*` (SQLite: `__mv_m2_*`) | `VAR_*`, `STDDEV_*`, and `AVG` where it is not recomputed natively | The accumulators from which the reader view derives the result without rescanning. |
| `__mv_acnt_<col>`, `__mv_fold_dirty` (SQLite) | `SUM`/`TOTAL`/`AVG` | Count of non-INTEGER values per group: while zero the integer fold is exact, otherwise the group is recomputed (any SQLite column can hold `REAL`). `__mv_acnt_*` is not created for a bare STRICT `INTEGER` argument; `__mv_fold_dirty` (the overflow/accumulator guard) still is, its removal is a `TODO.md` item. |
| `__mv_tcnt_*` | `BOOL_AND` / `BOOL_OR` | Count of true values. |
| `__mv_sumraise_*` (SQLite) | `SUM`/`TOTAL`/`AVG` over integers | Flag (0 or 1): SQLite's own `SUM` over the group raises `integer overflow`, so reading the view raises it too (a group with the flag set is never folded; only a recompute clears it). |
| `__mv_sumpos_*`, `__mv_sumneg_*` (SQLite) | `SUM`, `SUM(DISTINCT ...)` | Saturated integer partial sums of positive values and negative magnitudes (of the distinct values for `SUM(DISTINCT ...)`) capped at `2^63 - 1`: single-table folds run only while both stay `< 2^63 - 1` (where every prefix sum of every scan order stays inside signed int64), otherwise the group is recomputed in scan order. |
| `__mv_branch_id`, `__mv_pk_<n>` | Non-aggregate `UNION ALL` projections | Which branch and which source key a row came from (the table's primary key). Aggregates over `UNION ALL` are recomputed and add no such columns. |
| `__matview_dist_*` / `__matview_aux_*` tables with `__ref_cnt` | `COUNT/SUM/AVG(DISTINCT ...)`, `DISTINCT` aggregates | Multiplicity of each distinct value per group. |
| PostgreSQL `__matview_lock_*`, `__matview_stg_*` | Group-scoped, join and full-refresh views (`__matview_lock_*`); every view (`__matview_stg_*`) | Serialisation of writers of one group (or of the whole view); staging of the signed delta when one statement modifies several sources of a view. |
| `__matview_catalog` | Always (one row per view) | Definitions, object names, signature, backfill state. |

A projection over a join that SQLite refreshes in full (the view is rewritten by
`DELETE` plus `INSERT ... SELECT` on every write) is stored in a table without a
key: its rows may repeat (`SELECT d.name FROM t JOIN d ON d.k = t.g`) and a
key could only add an index write per row, so its rowid is needed and
`WITHOUT ROWID` is not possible. A key (here `t.id`, since the join reaches `d` through its
primary key) pays off only with an incremental strategy keyed on it.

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

## Command-line reference

### Quick start

Given a schema file and a view file (the tables are `STRICT`, which SQLite
supports from 3.37 and matview recommends; see [SQLite STRICT
diagnostics](#sqlite-strict-diagnostics)):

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

Install into a live database. `--schema` together with `--apply` first executes
the schema DDL against the database (omit it when the tables exist). `--apply`
also prints the generated SQL script; here it is saved to a file:

```sh run
python3 matview_sync.py --db app.db --schema schema.sql --view views.sql --apply > applied.sql
python3 matview_sync.py --db app.db --check-drift
python3 matview_sync.py diff --db app.db --view views.sql
```

```text output
{
  "customer_sales": "ok"
}
=== Matview Diff: 1 view(s) inspected ===

[NOOP] customer_sales
  Strategy: algebraic_delta (Tier 1 (single))
  Selection Reason: Tier 1 algebraic delta maintenance: single-table O(1) incremental aggregates.
  Performance Notes (2):
    * sqlite_sum_total_avg_native_recompute_on_real: a group holding any non-INTEGER value (any value of a REAL-affinity column) is recomputed from the base table on every write (O(group rows) with a group-key index, O(table) without); integer-only groups keep the O(1) exact fold.
    * sqlite_table_shape: __matview_store_customer_sales is WITHOUT ROWID on an estimated row width (32 bytes per TEXT/BLOB column, real value sizes are not known); if those values are hundreds of bytes or more it is slower this way: opt out with sqlite_without_rowid=False / --no-sqlite-without-rowid.
  Status: Up to date; no pending changes.

------------------------------------------------------------------------------
Summary: 0 view(s) with pending changes (0 CREATE, 0 REPLACE, 0 ALTER, 0 DROP, 1 NOOP)
```

Or generate a standalone script for review or for your migration tool, without
connecting to a database (the schema file is only parsed):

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
coordination; prefer `--apply` when the database is live
(see [Initial population and backfill](#initial-population-and-backfill)).

### Modes

`matview_sync.py` is one command; flags select the operation. An optional
leading `diff` word is the same as `--diff`. When several are given, the first
that applies runs: `diff`, then `--check-drift` / `--repair`, then `--apply`,
then plain generation. `drop` is a separate command word (see [Dropping a
view](#dropping-a-view)).

| Invocation | Needs | What it does |
| --- | --- | --- |
| `--view V --schema S` (optionally `--dialect`, `--engine-version`) | no database | Generate the install script for the views in `V` against the tables in `S`, print it on stdout. Nothing is executed. The dialect defaults to `sqlite`; pass `--dialect` for another engine. |
| `--view V --db D` | a database | The same, with the table definitions read from `D` (and the engine and version detected). Nothing is changed in `D`. |
| `--apply --db D --view V [--schema S]` | a database | Execute `S` (if given), then register the views in `V` in `D`: create the storage, triggers and reader view, and populate them (`--no-populate`, `--incremental-backfill` change that). An already registered view with a different definition is replaced when that is safe (exit code 3 otherwise). The generated script is also printed on stdout. |
| `diff --db D [--view V] [--schema S]` | a database or `--schema` | Show, per view, what `--apply` would do: `CREATE`, `REPLACE`, `ALTER`, `NOOP` or (with `--prune-removed`, for registered views missing from `V`) `DROP`. Changes nothing. Without `--view` the registered views are compared with themselves. Without `--db` every view in `V` is reported as `CREATE`. |
| `--check-drift --db D` | a database | Compare each registered view with the current tables and triggers; print a JSON object `{view: status}`. |
| `--repair --db D` | a database | Rebuild or repopulate every registered view from its base tables; print `{view: "repaired" or "rebuilt"}` (`rebuilt` when the base-table schema changed or triggers were missing). With `--check-drift` the drift report is printed first and the exit code is 0. |
| `drop --db D --view NAME` with `--dry-run` or `--yes` | a database | Drop one registered view and the objects matview created for it. Lists them first; `--dry-run` changes nothing; without a terminal `--yes` is required. See [Dropping a view](#dropping-a-view). |

`--view` takes a file name or inline SQL (a value starting with `CREATE`). It may
hold several `CREATE VIEW` statements, and `CREATE INDEX` statements on a view
(or use `--index`). `--db` takes a SQLite file name, `sqlite:///path`,
`postgresql://...`, `mysql://...` or `mariadb://...`.

### Options

| Option | Meaning |
| --- | --- |
| `--db PATH_OR_URL` | Live database. The engine and version are detected. |
| `--schema FILE` | `CREATE TABLE` statements: parsed for generation and `diff`, executed first with `--apply`. |
| `--view FILE_OR_SQL` | The view definitions (see above). |
| `--dialect SPEC`, `--engine-version SPEC` | Target for generation without a database, for example `postgres:17`, `mysql:8.4`, `mariadb:11.4`, `sqlite:3.45`. |
| `--object-prefix P` | Prefix of the objects matview creates (default `__matview_`). |
| `--index SPEC` | Extra index on the materialized view (repeatable). |
| `--no-populate` | Install without the initial population. |
| `--format-sql` | Print the install script laid out for reading: one clause per line, indented, within 88 columns where tokens allow. Only whitespace changes (the layout checks that the token stream is identical and otherwise prints the script as generated); dollar-quoted procedural bodies are kept as generated. The default output is unchanged. |
| `--incremental-backfill`, `--batch-size N` | Populate in chunks of N source rows (default 500); see [Initial population and backfill](#initial-population-and-backfill). |
| `--strict` | Refuse a view that cannot be maintained by `algebraic_delta`. |
| `--ignore-limitations` | Proceed past engine limitations (with a warning), except the per-code opt-ins below. |
| `--accept-limitation CODE` | Accept one limitation by its code (repeatable); the only way to accept the four per-code opt-ins below. |
| `--no-sqlite-without-rowid` | SQLite: keep the rowid on tables matview creates (default: `WITHOUT ROWID` for narrow tables with a `NOT NULL` primary key; see [SQLite STRICT tables](#sqlite-strict-tables)). |
| `--sqlite-strict-backing` | SQLite: declare matview's own tables `STRICT` where every column type is fixed. |
| `--check-drift`, `--repair`, `--apply`, `--diff` | Select the operation (see Modes). |
| `--json` | Machine-readable output for `diff` and for the recommendations printed by generation and `--apply` (below). |
| `--exit-code` | `diff` exits with 1 when something would change. |
| `--prune-removed` | `diff` reports `DROP` for registered views absent from `--view`; `--apply` never drops them (use `drop`). |
| `--yes` | `drop`: confirm without the interactive prompt (required without a terminal). Cannot be combined with `--dry-run`. |
| `--dry-run` | `drop`: list the objects that would be dropped and change nothing. |

`python3 matview_sync.py --help` prints the same list.

### Output and exit codes

- Generation and `--apply` print the script on stdout, and nothing else there.
  Diagnostics go to stderr: warning-level diagnostics (every strategy fallback and relaxed mode) as a
  Python `MatviewDiagnosticWarning` whose message reads `[CODE] view V: exact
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
  `action`, `status`, `summary`, `has_changes`, `strategy`, `current_strategy`,
  `signature_hash`, `current_signature_hash`, `diagnostics` (`strategy`, `tier`,
  `selection_reason`, `fallback_reason`, `is_incremental`, `engine_limitations`,
  `backing_table`, `auxiliary_tables`, `reader_view`, `triggers`, `indexes` and
  `details` with the base-index recommendations and performance notes),
  `pending_changes` and `pending_ddls`.
- `--check-drift` and `--repair` always print JSON (`--json` changes nothing).
  The drift statuses are `ok`, `drifted` (a base table or the definition
  changed), `invalid` (the stored definition no longer compiles, or the source
  is unsupported), `backfill_incomplete`, `triggers_missing`,
  `triggers_disabled`, `triggers_modified`, `triggers_out_of_order`,
  `triggers_orphaned` and `partitions_changed`; the trigger and partition
  statuses are detected per engine, see [Replacement, schema changes and
  repair](#replacement-schema-changes-and-repair).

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
['diagnostics', 'summary', 'views']
['counts', 'has_changes', 'total_views']
['action', 'current_signature_hash', 'current_strategy', 'diagnostics', 'has_changes', 'pending_changes', 'pending_ddls', 'signature_hash', 'status', 'strategy', 'strategy_diagnostics', 'summary', 'view_name']
algebraic_delta
```

| Exit code | Meaning |
| --- | --- |
| 0 | Success (also: `diff` without `--exit-code`, `drop --dry-run`, and a `drop` whose confirmation was declined). |
| 1 | `--check-drift` found a view that is not `ok` (and `--repair` was not given), `diff --exit-code` found pending changes, or the `drop` target is not a registered view. |
| 2 | Usage error, compilation error (`ERROR: ...`), a refusal (`WARNING: Refusing ...`, `--strict`), or a refused or failed `drop`. |
| 3 | A published view cannot be replaced safely (`UnsafeReplacementError`); the message says why. |
| 4 | The connection's transaction cannot be owned (`TransactionOwnershipError`). |

### Dropping a view

`drop --db D --view NAME` removes one registered view and exactly the objects
matview recorded for it: the reader view, its maintenance triggers and
functions, its backing and auxiliary tables, and its catalog row. Base tables
and their data, and every other object, are left untouched. Each object is
looked up in the schema that holds matview's catalog (SQLite `main`, the current
MySQL/MariaDB database, the PostgreSQL schema the catalog table resolves to)
and every `DROP` is qualified with that schema, so same-named objects elsewhere
on the `search_path`, or SQLite `TEMP` objects, are never touched.

`drop` first lists the objects. `--dry-run` stops there and changes nothing;
otherwise it asks for confirmation, and without a terminal it refuses (exit
code 2) unless `--yes` is given. `--yes` together with `--dry-run` is a usage
error. `--db` must name an existing database (a missing SQLite file is never
created, and nothing is created in a database without a catalog) and `--object-prefix` must be the one the views were registered with.
After the drop the name stops resolving: no plain view is left in its place, so
if applications still read the name, recreate it from the original `CREATE VIEW`
(matview does not print it; it is stored in the catalog and readable only from
the Python API, [docs/internal-api.md](docs/internal-api.md#replacement-schema-changes-and-repair)).
This is also the first step of replacing a view that `--apply` refuses to
replace (exit code 3), followed by `--apply` of the new definition.

The example drops a view from a copy of the database; the second drop shows
the exit code for a name that is not registered:

```sh run
cp app.db drop-demo.db
python3 matview_sync.py drop --db drop-demo.db --view customer_sales --dry-run
python3 matview_sync.py drop --db drop-demo.db --view customer_sales --yes | tail -n 1
python3 matview_sync.py drop --db drop-demo.db --view customer_sales --yes 2>&1 || echo "exit code $?"
sqlite3 drop-demo.db "SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name"
```

```text output
Dropping materialized view 'customer_sales' drops these objects (the name 'customer_sales' stops resolving; no plain view is left in its place):
  view: customer_sales
  trigger: __matview_trg_customer_sales__ro_ins
  trigger: __matview_trg_customer_sales__ro_upd
  trigger: __matview_trg_customer_sales__ro_del
  trigger: __matview_trg_customer_sales__orders_bi
  trigger: __matview_trg_customer_sales__orders_bu
  trigger: __matview_trg_customer_sales__orders_ai
  trigger: __matview_trg_customer_sales__orders_ad
  trigger: __matview_trg_customer_sales__orders_au
  trigger: __matview_trg_customer_sales_bp
  table: __matview_store_customer_sales
  table: __matview_wp_customer_sales
  catalog entry: customer_sales
Dry run: nothing was changed.
Dropped materialized view 'customer_sales'.
ERROR: 'customer_sales' is not a registered materialized view; nothing was changed.
exit code 1
__matview_catalog
orders
```

`drop` changes nothing when the name is not registered (exit code 1; a plain
view of that name is never dropped, and names are matched exactly as
registered, logical or with `--object-prefix`, not schema-qualified). It
refuses, changing nothing (exit code 2), when:

- the catalog is missing or unreadable;
- a user trigger is attached to one of the view's objects or uses one of its
  functions;
- a recorded object is also recorded for another registered view, or has an
  unexpected kind;
- another object may read the view or use its objects (it would stop working).

Readers are found from PostgreSQL's dependency catalog (views, materialized
views, rules, SQL-standard function bodies, foreign keys, in every schema) and,
where the engine does not track them, by scanning definitions with sqlglot's
tokenizer: PL/pgSQL and SQL function bodies on PostgreSQL; views and triggers
(`main` and `temp`) on SQLite; views, triggers, routines and events in every
database on MySQL/MariaDB. A definition counts as a reader when any identifier
in it, including inside string literals (dynamic SQL), names one of the view's
tables, the view or (PostgreSQL) its functions, unless qualified with another
schema, or unqualified in an object of another MySQL/MariaDB database (it
resolves there). Only objects a matview catalog records are skipped, by exact
name and kind: a user object named with `__matview_`, `__mv_` or
`--object-prefix` is still checked, and a PostgreSQL function of another schema
is skipped only when that schema's own matview catalog (same `--object-prefix`,
readable by the current user) records it, so another tenant's registered view of
the same name does not block the drop. Any other PostgreSQL function that names
the view's objects refuses the drop whatever `search_path` it pins or sets at run
time.

The scan is lexical and conservative: an identically named column also refuses
the drop, and so does a definition that cannot be tokenized, that the current
user may not see (MySQL/MariaDB), or that is written in a procedural language
other than SQL or PL/pgSQL. SQL built at run time from fragments that never
spell the name cannot be detected; see [TODO.md](TODO.md) ("CLI is the product
surface").

SQLite and PostgreSQL drop everything in one transaction, so a failure changes
nothing (on PostgreSQL a dependency the server reports is also a refusal).
MySQL/MariaDB commit each `DROP`: concurrent drops are serialized by a named lock
(`GET_LOCK`), the view goes first and the catalog row last, so a failure
part-way leaves the view unreadable but still registered, `drop` says so (exit
code 2), and running it again finishes the drop. Reviewing the object list and
dropping only if it is unchanged since (what `drop` does between its prompt
and the drop itself) is available to other callers only from the Python API
([docs/internal-api.md](docs/internal-api.md#replacement-schema-changes-and-repair)).

### Limitation codes and opt-ins

A refusal names the limitation by code. `--ignore-limitations` proceeds past
the ordinary ones with a warning; these weaken the result guarantee
(best-effort instead of exact), so only `--accept-limitation CODE` accepts
them, one code at a time, and `--ignore-limitations` never does:

| Code | Accepting it means |
| --- | --- |
| `FLOAT_REASSOCIATION_ALLOWED` | A floating-point aggregate (refused by default on every engine, `FLOAT_PLAN_DEPENDENT_REFUSED`) is maintained best-effort: a recompute in a fixed scan order, equal to the live view only when it evaluates in that order. See [Floating-point aggregates](#floating-point-aggregates). |
| `FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED` | Such an aggregate is maintained by a full refresh of the original query: equal to a read of the live view at refresh time, until a plan change without a write. See [Floating-point aggregates](#floating-point-aggregates). |
| `AGGREGATE_ORDER_NOT_REPRODUCIBLE` | The element order of a string/array/JSON aggregate without a total `ORDER BY` follows the group recompute, not necessarily the live view's plan. |
| `ORDER_SENSITIVE_AGGREGATE_NO_RACE_FREE_RECOMPUTE` | An order-sensitive recompute that cannot be made race-free is installed anyway. |
| `MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX` | A per-group recompute on MySQL/MariaDB without an index on the `GROUP BY` columns (concurrent writers can deadlock) instead of the announced full refresh (`UNINDEXED_GROUP_RECOMPUTE_FULL_REFRESH`); it never keeps the recompute of a quotient aggregate, whose live plan rounds each quotient. A floating-point view without the index is still refused without it. |
| `SQLITE_DATA_DEPENDENT_CLOCK` | A SQLite date/time function whose time value or modifier comes from stored data that is not provably free of `'now'`, `'subsec'`, `'subsecond'`, `'localtime'` and `'utc'` (a STRICT `INTEGER`/`REAL` column, a number or a constant is). The view is exact until a row stores one of those words, which the live view reads as the clock or the process time zone. A refusal says how to keep a keyword out: `date(CASE WHEN typeof(c) IN ('integer', 'real') THEN c ELSE c || ' ' END)` yields NULL for a keyword (not one followed by a NUL byte, where SQLite stops reading: still a limitation) and what `date(c)` gives otherwise (appending to a number would round a REAL to 15 digits). |

Other refusal codes include `MYSQL_NO_TRUNCATE_TRIGGER` (MySQL/MariaDB
`TRUNCATE` does not fire triggers), `MYSQL_FK_CASCADE_NO_TRIGGER`,
`NONDETERMINISTIC_EXPR`, `MYSQL_VERSION_NO_WINDOW_FUNC`,
`SQLITE_VERSION_NO_WINDOW_FUNC` and `POSTGRES_VERSION_NO_STATEMENT_TRIGGERS`.
Strategy diagnostics carry their own codes (for example
`FULL_REFRESH_FALLBACK`, `UNRECOGNIZED_AGGREGATE_GROUP_RECOMPUTE`,
`COLLATION_KEY_FALLBACK`, `SQLITE_FK_CASCADE_JOIN_FULL_REFRESH`): see [Supported
SQL and refusals](#supported-sql-and-refusals).

## Supported SQL and refusals

For worked examples, with the selected strategy and every object generated for
common SQL shapes on SQLite, PostgreSQL, MySQL and MariaDB (triggers collapsed),
see the [SQL construct compilation showcase](docs/sql-construct-showcase.md).
The pages are generated from the compiler's output: after a change that alters
the SQL it emits, regenerate them with `python3 scripts/sql_showcase.py --write`
(CI fails with this command when they are stale).

Input is one or more `CREATE VIEW name AS SELECT ...` (or `WITH ...`)
statements in the target dialect, parsed with `sqlglot`. The strategy table in
[How it works](#how-it-works) summarizes which shapes are maintained how; it is
a summary, not a promise that every syntactic variant compiles. A view that
does not compile is rejected with an error; it is never installed in a
degraded form.

Errors raised before anything is installed (the CLI prints `ERROR: ...` or
`WARNING: Refusing ...` on stderr and exits with 2):

- Invalid input: unknown tables or columns, a non-aggregated column missing
  from `GROUP BY`, a view name that collides with a table, an invalid index
  specification (`ERROR: ...`).
- SQLite, `SQLITE_UNGROUPED_COLUMN_REFUSED`: a grouped `SELECT` that reads a
  column outside every aggregate and every `GROUP BY` key (`SELECT g, a + b ...
  GROUP BY g`, `sum(v) + a`, `HAVING a > 1`). SQLite accepts it and returns the
  column of an arbitrary row of the group, so the live result depends on the
  plan's row order (an index created with no write changes it). No code lifts
  it; the refusal offers a rewrite with `MAX(...)` around each such column only
  after a dry run registered the rewrite (compile, create, read, fire every
  trigger on an empty scratch database); otherwise it offers none. A column of
  a source whose primary key, or non-partial `UNIQUE` index over `NOT NULL`
  columns, is among the `GROUP BY` keys (or that an inner join on an INTEGER
  PRIMARY KEY ties to one, or a LEFT join to one through a determined source)
  is determined and stays supported, as is a grouped derived table or CTE read
  through its keys. Such a column read bare next to an aggregate in a join is
  refused too (its stored value is not kept up to date); inside an expression,
  or without an aggregate, it is maintained.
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
- On PostgreSQL, a view that reads (directly, through a plain view, or as a
  partitioned table) a table with row-level security enabled (`ALTER TABLE ..
  ENABLE ROW LEVEL SECURITY`). The maintenance statements re-read the base rows
  as the writing role (the extreme recompute of `MIN`/`MAX`, group recomputes,
  full refreshes), so a writer that the policies filter recomputes from a subset
  of the rows and the stored result stops equalling the live view (a plain view
  applies the policies as its owner). The refusal names `ALTER TABLE "schema"."t"
  DISABLE ROW LEVEL SECURITY`, which removes the security policy for every role
  (`NO FORCE` alone does not help: a writer that is not the owner is still
  filtered); the alternative is not to register views over such tables. A table with only `FORCE` set (row
  security not enabled) filters nothing and is accepted, and so is one whose
  partition alone has row security (a view reads a partitioned table through its
  parent). Row security enabled after registration is reported by `--check-drift`
  as `invalid` and `--repair` refuses. Native test: `test_pg_row_level_security.py`.
- On MariaDB, every `IN`/`ANY`/`ALL` subquery predicate whose left side is an
  aggregate or window result (in a `HAVING` or anywhere else). The server
  answers many of them wrongly even in the live view (`IN`, `= ANY`, `<> ALL`
  and their negations over a `COUNT`, `MIN` or `MAX`, or over a bare `SUM`,
  `AVG`, `STDDEV_*`, `VAR_*` or `BIT_*` against a subquery of the same type) and
  the diagnostic says so; the rest are refused for the cached answers described
  below. Compute the left side in a derived table and test it outside:
  `SELECT d.k FROM (SELECT k, SUM(c) AS s .. GROUP BY k) AS d WHERE d.s IN
  (SELECT ..)` (an `ALL` or `NOT IN` then needs the `NOT EXISTS` form below).
  A predicate the server binds differently from what it looks like is refused
  too (`BETWEEN` before it, `LIKE`/`REGEXP` before `IN`, `=` or `<>` before
  `< ANY` and the like; add parentheses).
- On MySQL, a filtering `<`/`<=`/`>`/`>=` `ALL` (or negated `ANY`) whose left
  side may read a constant table: a derived table or CTE, or a table that an
  equality ties to a value. The server keeps the answer across trigger
  executions (measured on 8.4 and 9.7). The refusal names the exact `NOT EXISTS`
  rewrite: `a > ALL (SELECT c FROM t WHERE p)` becomes `NOT EXISTS (SELECT 1 FROM
  t WHERE (p) AND (a > c) IS NOT TRUE)`, a negated `ANY` the same with `IS NOT
  FALSE`.
- On MariaDB 10.11 and every series but 11.8 and 12.3, every `IN`/`ANY`/`ALL`
  subquery predicate except one kind: an `IN`, `NOT`-free `= ANY`, `<> ANY` or
  ordering `ANY`/`SOME` that `AND`, `OR` and parentheses alone join to the
  `WHERE` or `JOIN .. ON` of its own `SELECT`, with no subquery on its left. So
  refused: every `ALL`; every `NOT IN` and every predicate under a `NOT`; one
  inside `IS ..`, a function, `IF`, `CASE`, `COALESCE`, `XOR` or a comparison;
  one in a select list, `GROUP BY`, `ORDER BY`, `HAVING`, a window or a `FILTER`
  clause; and one whose left side holds a subquery. `EXISTS` and comparisons
  with a scalar subquery are not concerned. The server replaces a left side by
  the constant an equality of the query gives it (also through derived tables,
  CTEs, `USING`, scalar subqueries) and keeps the answer across executions of a
  trigger statement; a full refresh of the original query inside the trigger
  goes stale the same way on these series. The text of a query cannot show
  reliably where it happens, so what is admitted is decided by the shape alone,
  never by what the left side is tied to. The refusal names a rewrite: a filter
  `a > ALL (SELECT c FROM t WHERE p)` becomes `NOT EXISTS (SELECT 1 FROM t WHERE
  (p) AND (a > c) IS NOT TRUE)`, a negated `ANY` the same with `IS NOT FALSE`
  (`a NOT IN` is a negated `= ANY`), and a value (select list, `IF`, `CASE`)
  `CASE WHEN EXISTS (.. IS FALSE) THEN 0 WHEN EXISTS (.. IS NULL) THEN NULL ELSE
  1 END`. For a subquery on the left of a filter, compute an uncorrelated one in
  a derived table. The rewrite answers like the predicate when both sides have
  the same type and collation; MariaDB also answers some negated predicates
  wrongly in the live view, so compare before you rely on it. You own the
  rewrite because only you know the NULL semantics you intend. Cost: many of
  these views were exact with the data they were measured with and are refused
  all the same, because a successful registration has to hold for every data.
  The `NOT EXISTS` form is maintained like any other view, but the server
  evaluates it without its `MIN`/`MAX` shortcut, so a write can read far more
  rows.
- On MariaDB 11.8 and 12.3, such a view is registered instead, with the
  announced fallback `MARIADB_FRESH_FULL_REFRESH`: every changed row re-runs the
  original query, unmodified, into a temporary table created afresh, then copies
  it into the view. A new table makes the server parse the trigger statement
  again (MDEV-5816, 11.2 and later), so the query is evaluated as a later read
  of the live view is. Admitted: a predicate in the `WHERE`, a `JOIN .. ON` or
  the select list of a `SELECT` with a `FROM` and without `HAVING` (at any
  depth of `NOT`, `IS`, `IF`, `CASE`, comparisons and calls, in derived tables,
  CTEs, set operations and subqueries alike), whatever its quantifier, left
  side or binding. Measured equal to the live view on 11.8.9 and 12.3.3 over
  four differential corpora (1,910 views, 1,730 admitted, 0 divergences; the
  refused rule admitted 368) and `test_mariadb_fresh_refresh.py`. Still
  refused (with the reason and the rewrite above): a predicate in a `HAVING` or
  in a `SELECT` with a `HAVING`, one over a subquery with a window function
  (the server answers the refresh's `INSERT .. SELECT` differently from the
  `SELECT` there), one in the select list of a `SELECT` without `FROM`, and one
  in `GROUP BY`, `ORDER BY`, a window or `FILTER` (not measured). The account
  that registers the view needs `CREATE TEMPORARY TABLES` on its database,
  granted to the account itself (its triggers run with that account's
  privileges and no role): registration refuses without it. A `TEMPORARY` table
  of your own under the refresh's name (`__matview_fresh_<view>`) is not
  dropped: the write fails and names it. The name is reserved, though: a refresh
  that fails half way leaves its own table under it, and once a session has had
  such a failure, a table it then makes under that name in that database can be
  dropped by the next write. Cost: a temporary table created, filled and dropped per changed row on top
  of the full refresh, which copies the result twice: measured on 12.3, a
  write's statement takes 5 to 13% longer (1.8 ms instead of 1.7 with 10 rows,
  2.6 instead of 2.4 with 1,000 and 7.8 instead of 7.1 with 10,000, a tenth of
  them in the view), and server memory does not grow over 2,000 writes. A
  series joins this list after its own native run.
- An engine limitation: the view or the engine has a known limitation that
  would break the guarantee (`WARNING: Refusing to create materialized view
  ...`). Each limitation has a code:

| Code | Raised when | Why |
| --- | --- | --- |
| `NONDETERMINISTIC_EXPR` | The view reads the clock, a random generator, the state of the calling connection, a session variable or a session setting: `NOW()`, `CURRENT_TIMESTAMP`, `UUID()`, `RAND()` and their spellings; on MySQL/MariaDB also `CURDATE()`, `UTC_TIMESTAMP()`, `UUID_SHORT()`, `LAST_INSERT_ID()`, `ROW_COUNT()`, `FOUND_ROWS()`, `CONNECTION_ID()`, `DATABASE()`, `USER()`, `GET_LOCK()`, `@variables`, `@@variables`, `FROM_UNIXTIME()` and `UNIX_TIMESTAMP()` (the session `time_zone`; `UNIX_TIMESTAMP(c)` is accepted when `c` is a `TIMESTAMP` column read directly from a base table, not grouped on, in a query without CTEs, derived tables or set operations: it is the stored instant. Re-register after changing the column's type), `AES_ENCRYPT()`/`AES_DECRYPT()`/`KDF()` (the session `block_encryption_mode`; on MariaDB 11.2+ not when the call names the cipher mode, or the key width of `KDF`); `DAYNAME()`, `MONTHNAME()` and `DATE_FORMAT()` with a format that has `%a`, `%b`, `%M` or `%W` or that is not a literal (the session `lc_time_names`; use `ELT(WEEKDAY(c) + 1, 'Monday', ...)`, `ELT(MONTH(c), 'January', ...)`), `WEEK(c)` with no mode and `EXTRACT(WEEK FROM c)` (the session `default_week_format`; use `WEEK(c, 0)`); on SQLite also `changes()`, `total_changes()`, `last_insert_rowid()`, `randomblob()` and date functions that read the clock or the process time zone (`date()`, `datetime('now')`, `unixepoch('subsec')`, `'localtime'`, `'utc'`), however the time value is spelled (`date('no' \|\| 'w')`, through a `VALUES` list, derived table or CTE), and every scalar function the engine does not report as deterministic (`PRAGMA function_list` lacks `SQLITE_DETERMINISTIC`: an application function registered without `deterministic=True`, a loaded extension's `uuid4()` or `time_now()`, `sqlite_version()`; register a pure function with `deterministic=True`, or store the value in a base-table column; without `PRAGMA function_list` any function call is refused; so are the `LIKE`, `GLOB`, `REGEXP`, `MATCH`, `->`, `->>` operators, which call functions of that name). | The value would be frozen at write time, or belongs to the calling connection. |
| `MYSQL_NO_TRUNCATE_TRIGGER` | Every view on MySQL/MariaDB. | `TRUNCATE TABLE` bypasses triggers there. |
| `MYSQL_FK_CASCADE_NO_TRIGGER` | A source table on MySQL/MariaDB has `ON DELETE`/`ON UPDATE` cascading foreign keys. | InnoDB cascades do not fire triggers. |
| `SQLITE_VERSION_NO_WINDOW_FUNC`, `MYSQL_VERSION_NO_WINDOW_FUNC` | Window functions on an engine version without them. | The query cannot run there. |
| `POSTGRES_VERSION_NO_STATEMENT_TRIGGERS` | A PostgreSQL target older than 11. | Maintenance uses statement-level triggers with transition tables. |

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

`--ignore-limitations` installs the view anyway and prints an
`EngineLimitationWarning` on stderr. The guarantee then holds only as long as
the application never performs the operation the limitation names (for
`MYSQL_NO_TRUNCATE_TRIGGER`: never `TRUNCATE` a source table; use `DELETE`). On
MySQL/MariaDB every view currently needs this opt-in.

Codes listed under [Limitation codes and
opt-ins](#limitation-codes-and-opt-ins) weaken the result contract itself, so
`--ignore-limitations` does not override them: name each one with
`--accept-limitation CODE` (repeatable). The codes a view was installed with
are stored in its catalog row, bound to that definition (a different
definition under the same name needs its own explicit acceptance; a stored
record that does not match the stored definition accepts nothing); later
`--apply` and `--repair` runs reuse them (an explicit `--accept-limitation`
replaces them). `--repair` never overrides a per-code limitation that is not
stored with the view: if a schema change makes the definition need one (for
example a `DECIMAL` column becomes `DOUBLE`), the rebuild is refused and
`--check-drift` reports the view as `invalid`.

Some trigger-bypassing operations are not detected and not refused: other
engine features that skip triggers (see
[Close Unsafe DML Paths That Bypass Trigger-Based Maintenance](TODO.md)). On
MySQL/MariaDB, a session that sets the maintenance-bypass variable
`@__matview_skip_triggers` is still maintained unless it also holds the
per-connection named lock `__matview_bypass:<connection id>`; this guards
against accidental bypass (a stale flag on a pooled connection, copied code),
it is not a security boundary or access control: any session that takes that
lock as well bypasses maintenance (see [Bulk
changes](docs/internal-api.md#bulk-changes)). The tested per-engine list is in
[DML and trigger interaction support](#dml-and-trigger-interaction-support).

## DML and trigger interaction support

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
| `sqlite_replace_unconfigured_writer` | INSERT OR REPLACE / REPLACE through a writer connection with recursive_triggers OFF (SQLite default) | refused | n/a | n/a | n/a | BEFORE INSERT/UPDATE guards reject INSERT/UPDATE on an unconfigured connection (a trigger cannot see the REPLACE conflict algorithm); DELETE stays allowed and exact; TODO: Close Unsafe DML Paths That Bypass Trigger-Based Maintenance |
| `sqlite_table_on_conflict_replace` | Plain INSERT/UPDATE into a table whose UNIQUE constraint declares ON CONFLICT REPLACE | exact | n/a | n/a | n/a | configured writer connection |
| `sqlite_unique_index_added_after_registration` | CREATE UNIQUE INDEX on a column the view does not read, issued out of band after registration, then UPDATE OR REPLACE of that column from an unconfigured writer | limited | n/a | n/a | n/a | the writer guard of an UPDATE is limited to the columns that can matter, so until the drift is repaired such a REPLACE deletes the conflicting row without maintenance and the view is stale; check_schema_drift() reports unique_index_added (diff names the cause and the remedy), and repair_view() restores exactness and re-guards the column; apply_schema_ddl() does both in one step |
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
| `sqlite_recursive_user_trigger` | A user trigger that re-fires itself (unguarded self-UPDATE) | limited | n/a | n/a | n/a | configure_sqlite_connection() turns recursive_triggers ON, so such a trigger recurses until SQLite's depth limit and the statement fails; an unconfigured connection (SQLite default OFF) is rejected by the writer guard; the view stays exact either way; PostgreSQL user triggers recurse regardless (guard with pg_trigger_depth()) |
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
| `ddl_drop_not_null_used_column` | Out-of-band DROP NOT NULL of an aggregated column (ALTER COLUMN ... DROP NOT NULL / MODIFY ... NULL), then NULL writes | n/a | limited | limited | limited | a NOT NULL argument lets SUM/AVG reuse the group row count as their non-NULL count, so NULL writes after the DDL make those columns stale (SUM 0 instead of NULL, AVG over the wrong count; on PostgreSQL a view without COUNT(*) also loses a group whose remaining rows are all NULL); check_schema_drift() reports the view drifted (the signature covers nullability) and repair_view() (MySQL/MariaDB: drop_view() + register_view()) restores exactness. SQLite cannot drop NOT NULL in place (that is ddl_drop_recreate_source) |
| **C. Transactions** | | | | | | |
| `savepoints_with_upserts` | Upserts and REPLACE inside nested savepoints, ROLLBACK TO and RELEASE | exact | exact | exact | exact | twin |
| `deferred_constraints` | Deferred UNIQUE/FK constraints failing at COMMIT or at SET CONSTRAINTS ... IMMEDIATE | exact | exact | n/a | n/a | SQLite: a failed COMMIT keeps the transaction open (rolled back by the test); MySQL/MariaDB have no deferred constraints |
| `autocommit_writers` | Writes from an autocommit connection (each statement its own transaction), including a failing statement | exact | exact | exact | exact |  |
| `two_phase_commit` | Two-phase commit: PREPARE TRANSACTION / COMMIT/ROLLBACK PREPARED; XA START ... XA COMMIT/ROLLBACK | n/a | exact | exact | exact | PostgreSQL needs max_prepared_transactions > 0 (enabled in PostgreSQL 15/18 CI, where the cell fails instead of skipping if it is 0; local servers with the default 0 skip this cell) |
| `statement_fails_midway` | An upsert failing on its third row (CHECK) inside a multi-statement transaction, then more statements | exact | exact | exact | exact | twin; PostgreSQL continues after ROLLBACK TO SAVEPOINT, the others after the statement-level rollback |

Counts per product (exact, limited, refused, WRONG, n/a): sqlite 35/8/2/0/22; postgres 40/3/2/0/22; mysql 31/4/5/0/27; mariadb 33/4/5/0/25.
<!-- END GENERATED: dml-matrix -->

Not covered by the matrix: MySQL/MariaDB replication appliers, running
`pg_restore` itself (cell `pg_disable_trigger` uses the
`ALTER TABLE ... DISABLE TRIGGER` it issues), server-side `LOAD DATA INFILE`,
binary `COPY`, concurrent sessions (see [Concurrency notes](#concurrency-notes))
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

## Engine support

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
  neither `--ignore-limitations` nor any `--accept-limitation` code bypasses it,
  so it is reported instead of the default floating-point refusal (so is a
  connection that cannot be probed, for a view that uses them). The CLI's own SQLite connection defines
  none of these functions, so this refusal applies to applications that
  register matview views from a connection with such an extension loaded (no
  CLI yet; Python API only, see [docs/internal-api.md](docs/internal-api.md)).
  "Accepted" means "conforms on the probe inputs" (1..5, one value, no value,
  0.1, 0.2, 0.3, and 0.1, 0.2, 0.4, which also flags the textbook two-pass
  floating-point evaluation) to matview's correctly rounded rational definition
  of SQLite `VAR_*`/`STDDEV_*` (see the SQLite bullet under Known limitations),
  not "bit-exact": no finite probe proves correct rounding. See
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
| SQLite 3 mutation sensitivity (Python 3.11) | 3.11 | SQLite bundled with CPython (`sqlite3`) |
| SQLite 3 mutation sensitivity (Python 3.15) | 3.15 | SQLite bundled with CPython (`sqlite3`) |
| SQLite drivers (APSW, SQLCipher 4, Turso libSQL) | 3.12 | SQLite via `apsw`, `sqlcipher3-binary`, `libsql-experimental` |
| PostgreSQL 15 (suites,modules) | 3.12 | `postgres:15` |
| PostgreSQL 18 (suites,modules) | 3.12 | `postgres:18` |
| PostgreSQL 19 (suites,modules) | 3.12 | `postgres:19` |
| MySQL 8.4 (suites) | 3.12 | `mysql:8.4` |
| MySQL 8.4 (modules) | 3.12 | `mysql:8.4` |
| MySQL 9.7 (suites+modules) | 3.12 | `mysql:9.7` |
| MariaDB 10.11 LTS (suites+modules) | 3.12 | `mariadb:10.11` |
| MariaDB 11.8 LTS (suites) | 3.12 | `mariadb:11.8` |
| MariaDB 11.8 LTS (modules) | 3.12 | `mariadb:11.8` |
| MariaDB 12.3 LTS (suites) | 3.12 | `mariadb:12.3` |
| MariaDB 12.3 LTS (modules) | 3.12 | `mariadb:12.3` |

Extended random-seed fuzz ([`ci-extended.yml`](.github/workflows/ci-extended.yml); every push to master (a burst runs its newest tip), every 6 hours and on demand; not a merge gate, failures open an issue):

| CI job | Python | Database |
| --- | --- | --- |
| Random-seed fuzz / SQLite 3 (Python 3.12) | 3.12 | SQLite bundled with CPython (`sqlite3`) |
| Random-seed fuzz / PostgreSQL 18 | 3.12 | `postgres:18` |
| Random-seed fuzz / MySQL 8.4 | 3.12 | `mysql:8.4` |
| Random-seed fuzz / MariaDB 12.3 LTS | 3.12 | `mariadb:12.3` |

Deferred compatibility sweep ([`ci-deferred.yml`](.github/workflows/ci-deferred.yml); nightly, scale-3 fuzz weekly; not a merge gate, scheduled failures open an issue):

| CI job | Python | Database |
| --- | --- | --- |
| CPython 3.13 / SQLite / suite part 0-3 | 3.13 | SQLite bundled with CPython (`sqlite3`) |
| CPython 3.14 / SQLite / suite part 0-3 | 3.14 | SQLite bundled with CPython (`sqlite3`) |
| SQLite3 Multiple Ciphers / suite part 0-3 | 3.12 | SQLite via `sqlite3mc` |
| sqlean SQLite / suite part 0-3 | 3.12 | SQLite via `sqlean` |
| PostgreSQL 16 / suite part 0-3 | 3.12 | `postgres:16` |
| PostgreSQL 17 / suite part 0-3 | 3.12 | `postgres:17` |
| Percona PostgreSQL 18 / suite part 0-3 | 3.12 | `percona/percona-distribution-postgresql:18` |
| MySQL 26.10 Innovation / suite part 0-3 | 3.12 | `mysql:26.10` |
| MariaDB 11.4 LTS / suite part 0-3 | 3.12 | `mariadb:11.4` |
| MariaDB 13.1 Rolling / suite part 0-3 | 3.12 | `mariadb:13.1` |
| Percona Server for MySQL 8.4 / suite part 0-3 | 3.12 | `percona/percona-server:8.4` |
| Percona Server for MySQL 9.7 / suite part 0-3 | 3.12 | `percona/percona-server:9.7` |
| Minimum declared dependencies / PostgreSQL 18 / suite part 0-3 | 3.11 | `postgres:18` |
| Minimum declared dependencies / MySQL 9.7 / suite part 0-3 | 3.11 | `mysql:9.7` |
| Native modules / MySQL 26.10 Innovation | 3.12 | `mysql:26.10` |
| Native modules / MariaDB 13.1 Rolling | 3.12 | `mariadb:13.1` |
| Scale-3 differential fuzz / SQLite 3 + transpiled PostgreSQL/MySQL / seed shard 0-10 | 3.12 | SQLite bundled with CPython (`sqlite3`) |
| Scale-3 differential fuzz / APSW SQLite / seed shard 0-10 | 3.12 | SQLite via `apsw` |
| Scale-3 differential fuzz / PostgreSQL 17 / seed shard 0-10 | 3.12 | `postgres:17` |
| Scale-3 differential fuzz / PostgreSQL 18 / seed shard 0-10 | 3.12 | `postgres:18` |
| Scale-3 differential fuzz / MySQL 8.4 / seed shard 0-10 | 3.12 | `mysql:8.4` |
| Scale-3 differential fuzz / MariaDB 11.4 / seed shard 0-10 | 3.12 | `mariadb:11.4` |
<!-- END GENERATED: ci-matrix -->

The SQLite library version in the CPython jobs is whatever the `setup-python`
build bundles; each job prints it. Which test modules run in which job is
defined only in the workflow files. The deferred sweep rows run
`test_matview_sync.py` (every suite); the native test modules of the gate also
run on the newest MySQL and MariaDB releases (the "Native modules" jobs).

Newer upstream releases are caught automatically: a nightly "release watch"
job compares the newest GA PostgreSQL, MySQL (Innovation included), MariaDB
(rolling included) and SQLite releases with the highest version the workflows
test, and fails when upstream is ahead, unless
`.github/release-watch-waivers.json` waives that exact version with a reason,
a date and an expiry (at most 90 days later). A new SQLite release is only a
warning for 30 days (the bundled drivers lag it); a network failure is only a
warning; a source the job cannot parse fails.

### MariaDB server defects the generated code works around

Both are engine bugs that matview's generated triggers would otherwise reach on
ordinary DML; the workaround is applied automatically on MariaDB and nowhere else,
and a native test per defect fails without it (a differential against the live
view).

- **Crash on an out-of-line column read from `OLD` through a derived table**
  (MariaDB 10.11.19 and 11.8.9; 12.3.3 intermittently, as a crash or as ERROR
  1416 on a given run). A join or group-scoped `UPDATE` trigger presents the changed row as
  `(SELECT OLD.c AS c ... FROM DUAL)`; a bare `OLD.<column>` of a TEXT or BLOB
  family type (any length, character set or collation), JSON or a spatial type in
  it kills the server process. The generated code projects such a column as
  `COALESCE(OLD.c, NULL)`, which keeps the value, type, character set, collation
  and NULL; every other column type (VARCHAR and VARBINARY of any length, ENUM,
  SET, BIT, numeric, temporal) stays a bare reference. The wrap is not gated on
  the server version. Tests: `test_mariadb_lob_trigger_rows.py`.
- **Wrong cached answer of a correlated subquery under a PAD SPACE collation**
  (10.11.19, 11.8.9 and 12.3.3; the server default `utf8mb4_unicode_ci` /
  `utf8mb4_general_ci` is PAD SPACE). `subquery_cache` keys the cache by the outer
  *columns* of the subquery compared with their collation, so `'a'` and `'a '`
  share an entry and a predicate that is a function of such a column (a group key
  such as `LENGTH(h)`) takes the answer of the first of them. A group-scoped
  recompute of a join selects the rows of the affected groups with exactly such a
  predicate, so it dropped or duplicated groups. matview never lets a subquery it
  generates be correlated on a raw base-table column: the predicate is filtered
  on the group-key values of the source query (`__mv_src`) or of the stored
  result, which are the values the subquery compares. No statement switches the
  cache off, so a view's own correlated subqueries run exactly as a live read of
  the view runs them. Tests: `test_mariadb_correlated_subquery_cache.py` (also
  bounds the per-write cost with handler reads, which switching the cache off
  multiplied by two orders of magnitude).

## Operations guide

### Transactions and drivers

Lifecycle operations own their transaction or refuse. The CLI opens its own
connection from `--db` (SQLite through the standard-library `sqlite3`,
PostgreSQL through `psycopg2`, MySQL/MariaDB through `PyMySQL`) and runs each
lifecycle operation (`--apply`, the `--schema` DDL, `--repair`) in transactions
it owns; on MySQL/MariaDB their DDL commits implicitly (see [Replacement,
schema changes and repair](#replacement-schema-changes-and-repair)). The
maintenance itself runs inside the writer's own transaction (see
[Concurrency notes](#concurrency-notes)). A caller's open transaction on the
connection of a lifecycle operation is refused before any SQL runs (exit code
4); that can only happen to an application that drives the Python API, which
also supports other drivers (APSW, SQLCipher, libSQL on SQLite) and documents
the per-driver behaviour: [Transactions and
drivers](docs/internal-api.md#transactions-and-drivers).

### MySQL/MariaDB: storage engines, session settings and stored functions

- **Every table a view reads must be InnoDB.** A MyISAM, MEMORY, CSV, ARCHIVE,
  BLACKHOLE or Aria table keeps its rows when the writer's transaction rolls
  back, while the maintained view (InnoDB) loses them. Registration refuses
  with the table, its engine and the fix (`ALTER TABLE ... ENGINE=InnoDB`),
  and the tables matview creates are always `ENGINE=InnoDB` whatever the
  session's `default_storage_engine`. A table the view does not read is not
  looked at.
- **`TIMESTAMP` columns** are converted to the zone of each session. A view
  that passes them on, compares two of them, orders or groups them, or
  measures a distance between them in a fixed unit is maintained. A view that
  turns one into a wall time or text (`DATE(c)`, a comparison with a literal,
  `c = datetime_column`, `c + INTERVAL 1 HOUR` in the result, `CAST`) is
  refused (`NONDETERMINISTIC_EXPR`); use `UNIX_TIMESTAMP(c)`. Around an
  aggregate of a grouped view (`DATE(MAX(c))`, `HAVING MAX(c) > '...'`) the
  view computes the expression when it is read, so it is maintained.
  In a zone with a DST fold two instants of the repeated hour share a wall
  time, and in one with a DST gap an hour of wall time does not exist. A view
  that only copies `TIMESTAMP`s (projection, `COALESCE`, `CASE`, `UNION ALL`,
  `IS NULL`, `UNIX_TIMESTAMP`, `MICROSECOND`) and nothing else that may read
  the session's zone (a literal with an offset, `CONVERT_TZ`, `SECOND`, any
  other function) is filled and maintained with the session in UTC, which
  keeps every instant, and the session's `time_zone` is restored. Any other
  view (it compares, groups or orders them, measures a distance with
  `TIMESTAMPDIFF`, adds an `INTERVAL`, or has such a call beside the copy) is
  maintained in the writer's zone, as MySQL evaluates it there, so it equals
  the live view for readers of that zone; readers in a zone with a different
  fold or gap can differ.
- **Settings frozen by the triggers** (the creating session's `sql_mode`,
  character set and collation, and the scale of `AVG`) cannot make a view
  differ from the original, whichever session writes. So are the registering
  session's `div_precision_increment` (the scale of a stored quotient,
  `v / 3`) and `group_concat_max_len`: each trigger sets them for its
  statements and gives the writer's values back, also when a statement fails.
  A `GROUP_CONCAT` that grows beyond the registered length cannot be stored
  cut (the engine stops a strict statement that would): registration is
  refused, and a later write fails with a message, until the view is
  registered again under a larger `SET SESSION group_concat_max_len`.
  `lc_time_names` and `default_week_format` are not frozen: a view whose
  result they can change (see `NONDETERMINISTIC_EXPR`) is refused with a
  locale-free rewrite.
- **Stored functions** must be `DETERMINISTIC`: a `NOT DETERMINISTIC` function
  (even `NO SQL`) is refused, naming it. `ALTER FUNCTION` cannot change
  determinism: drop and recreate the function.

### Name resolution in maintenance code

Triggers run in the writer's session, so that session must not decide which
tables they use.

- **PostgreSQL.** Every maintenance function records `SET search_path` as
  `pg_catalog`, the registering connection's effective schemas (`"$user"`
  already expanded) that no other role can create objects in, and `pg_temp`
  last, and trigger bodies read the tables the view reads schema-qualified,
  with the schema each resolved in at registration (only those tables, found
  in the view's parsed query). A writer's temporary tables, own schema or
  `search_path`, and a table created later in an earlier schema of the path,
  therefore cannot replace a source table or a matview object. A role that can
  create objects in a schema of the path could still plant a function or
  operator whose argument types match a call exactly (`lower(varchar)` beside
  the catalog's `lower(text)`, `=(integer, bigint)`), which the server calls
  instead of the catalog's; the live view keeps the objects it resolved at
  creation. So a schema that other roles can create objects in (a login role
  that is not a superuser and is a member of a role holding `CREATE` on it, of
  its owner, or of `PUBLIC`: members count whether or not they inherit the
  privilege, they can `SET ROLE`; the database owner of `public` on PostgreSQL
  15+ through `pg_database_owner`) is left out of the function path, and
  registration is refused when the schema is one the maintenance code needs:
  the schema it creates its tables and functions in (the first schema of the
  registering `search_path`), one that holds a function, operator, type or
  collation the view resolves by name (extensions included; on the path or
  not), one that a called function pins in its own `search_path`, or a column
  type of a table it reads; and any schema of the path when the view calls a
  function whose body resolves names through its caller's path (a SQL or PL
  function, or the support function of an aggregate, with no `SET search_path`
  of its own). The refusal lists alternatives, each with its cost, any one of
  which ends it: `REVOKE CREATE ON SCHEMA ... FROM ...` (the revoked role, or
  every role for `PUBLIC`, can no longer create there: other applications of
  the database may rely on it); `ALTER SCHEMA ... OWNER TO` the registering
  role (the owner can grant itself `CREATE` again, so it is replaced, not
  revoked; for `public` on PostgreSQL 15+ the database owner loses the
  schema); and, for a body that uses its caller's path, `ALTER FUNCTION ...
  SET search_path = ...` limited to schemas nobody else can create in (the
  function, for the view and for maintenance alike, then finds names only
  there). Superusers, the registering role (also as `SET ROLE` target) and the
  roles that are members of it are trusted: a member can do what the
  registering role can. Default installs: on PostgreSQL 15 and later `public`
  can be created in by the database owner only, so registering as the database
  owner, or as a role granted `CREATE` in a database a superuser owns, is not
  refused; a database owned by another non-superuser role refuses `public`, and
  so does every schema of an older cluster that still grants `CREATE` to
  `PUBLIC`. The check is made at registration (a later `GRANT CREATE` is not
  noticed). Lifecycle operations (registration and its initial population,
  incremental backfill, repair, refresh) run under the registering session's
  path without the schemas that others can create in (the schema they create
  objects in stays) and restore the connection's own path afterwards (if that
  fails, the operation raises, or warns when it already failed, naming the
  `SET search_path` to run); the names a view is read with, and the catalog
  lookups that classify its function calls, still use the connection's own
  path. `apply_schema_ddl()` runs your DDL under your own `search_path` (a
  `search_path` the DDL itself sets does not outlive it). A script printed by
  the CLI sets and restores it too (apply the whole script in one session); a
  plan compiled with no connection records the path of the session that
  applies it (`SET search_path FROM CURRENT`) and has no such protection.
  `--check-drift` reports a function whose setting contains `"$user"` or does
  not end in `pg_temp` as `"triggers_modified"`.
- **MySQL and MariaDB.** A session's `TEMPORARY` table replaces a base table of
  the same name in the triggers that session fires, even when
  database-qualified. Every maintenance trigger therefore first checks the
  tables the view reads (found in its parsed query) and matview's own tables
  that its body opens, and a write that would be maintained through a temporary table fails. Drop
  or rename the temporary table and repeat the write. Other tables, even when
  named like a column of the view, are not checked.
  - MySQL: `ERROR 1137 ... Can't reopen table: 'mv1 temporary table hides
    <table>'`.
  - MariaDB 11.2 and later: `matview: a TEMPORARY table hides <table>` (one
    `information_schema` lookup per checked table per row).
  - **Not protected: MariaDB before 11.2** (10.11 included), where a trigger
    cannot see the temporary table; the view then diverges without an error.
    The `MYSQL_NO_TRUNCATE_TRIGGER` limitation every registration reports says
    so there. Do not grant `CREATE TEMPORARY TABLES` to writers of the source
    tables.
  - Registration, `--repair` and bulk refreshes refuse a connection that has a
    temporary table named like a source or a matview table.
  - The check is chosen by the target engine: compile scripts with the engine
    version they will run on (the manager detects it).
- **SQLite** binds the objects a trigger names to the trigger's own database;
  `TEMP` tables do not replace them.

A view that names a source with a schema or database qualifier is accepted only
when the bare name is the same table (on MySQL/MariaDB: the connected
database); otherwise registration refuses it and says how to change the
connection. A view reading a table whose name differs only in case from
another table's (PostgreSQL `"Src"` and `src`) is refused: rename one of them.

On PostgreSQL a column written `schema.table.column` is refused when anything
else anywhere in the view is also named `table`: another table, an alias of a
table, subquery, join or function, a CTE, or a function in `FROM` without an
alias (also when its name cannot be told, as for `trim(..)` or a cast). Give
the table an alias in `FROM` and write the column with it: `FROM s.t AS t_src`,
then `t_src.column`.

With sqlglot older than 30.34 a PostgreSQL `U&"..."` identifier is refused (that
parser reads it as a bitwise AND): write it as an ordinary quoted identifier, or
upgrade sqlglot.

### Initial population and backfill

By default `--apply` populates the view with one `INSERT ... SELECT` in the same
transaction that installs it (`--no-populate` omits the population).

`--incremental-backfill` (with `--batch-size N`) installs the triggers and then
folds the existing rows in primary-key ranges, committing each batch. A
watermark in the catalog makes the triggers ignore rows that the backfill has
not reached yet, so writes can continue during the backfill. On PostgreSQL each
batch first locks the view's catalog row: it waits for open transactions that
wrote a row the backfill has not reached, and for open `REPEATABLE READ` /
`SERIALIZABLE` transactions that wrote any source row (it holds nothing while
it waits, so other writers proceed), then folds its range at `READ COMMITTED`
(whatever the session's isolation level). While a batch folds, writes to rows
the backfill has not reached wait for that batch to commit, and so does
registering, repairing or dropping any view; writes to processed rows and the
source tables as a whole are never locked by the backfill. A batch that would
wait for a store row held by an open writer rolls back and is re-run (a few
times a second, each attempt briefly holding up writes to unprocessed rows)
until that writer ends, with no limit: end idle or prepared transactions
before a backfill. Writers that wait for a batch while holding store rows can
deadlock with each other more often than without a backfill (one is the victim
and must retry). `REPEATABLE READ` / `SERIALIZABLE` writers to the view's sources
check the catalog row on every write (see Concurrency notes): one that arrives
while a batch folds waits for it and then fails with `40001`, so such writers
make little progress until the backfill ends (run it while they are idle, or
use `READ COMMITTED` writers). View shapes that
cannot use primary-key ranges (group-key or offset batches) run the backfill in
a snapshot (`REPEATABLE READ` on PostgreSQL and MySQL/MariaDB, a savepoint on
SQLite) instead; writers to the source tables wait for it (on MySQL/MariaDB
through shared row locks, see [Concurrency notes](#concurrency-notes)).
Lifecycle transactions on PostgreSQL run at `READ COMMITTED` whatever the
session's level, so a population always reads every write committed before its
trigger DDL locked the source tables. While a primary-key-range backfill runs, readers see a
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
from matview import MaterializedViewManager
conn = MaterializedViewManager.configure_sqlite_connection(sqlite3.connect("backfill.db"))  # every writer connection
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
error is reported, the watermark stays at the last committed batch (so the view
is incomplete but not double-counted), and nothing resumes it: `--check-drift`
reports the view as `backfill_incomplete`. Repair it with `--repair`. (The
Python API additionally refuses to resume it and shows the interrupted state
step by step: [Incremental backfill](docs/internal-api.md#incremental-backfill).)

`--apply --no-populate` installs the triggers without populating the view.
The standalone SQL that the CLI generates with `--incremental-backfill` (no
`--apply`) does not include the watermark protocol or the catalog at all: run
it with writes to the source tables stopped. Remaining known exclusions of the
backfill: [Fail-Closed Incremental Backfill (no silent missing or double-counted rows after a failed backfill)](TODO.md).

### Replacement, schema changes and repair

- `--apply` with a changed definition, and a rebuilding `--repair`, replace a
  published view. On SQLite and PostgreSQL this is atomic: the old view stays
  readable and is restored if anything fails. Where that is impossible
  (MySQL/MariaDB, whose DDL commits implicitly, and replacements populated with
  `--incremental-backfill`), replacing a complete view is refused (exit code 3)
  before changing anything. The explicit alternative is to `drop` the view
  ([Dropping a view](#dropping-a-view)) and register it again with `--apply`, so
  readers see the view disappear and refill. A view whose backfill is
  incomplete can always be rebuilt.
- `--schema FILE --apply` runs the DDL in `FILE`, then registers the views in
  `--view`; it does not touch other registered views. A change to a table a
  view reads is reported by
  `--check-drift` as `drifted` (any change to a referenced table counts, even
  to a column the view does not use: the signature covers every column) and
  rebuilt by `--repair`, or by `--apply` of the view; on MySQL/MariaDB the
  rebuild is refused (exit code 3) because it cannot be atomic. On PostgreSQL
  `drifted` also covers changes that alter results without firing a trigger: a
  relabelled enum value (`ALTER TYPE .. RENAME VALUE`) of a type a source column
  or a function the view calls depends on (`ADD VALUE` is reported too, though it
  changes no result), a redefined user function or aggregate the view calls
  (callees written as source text in a SQL/plpgsql body are not followed), a new
  expression of a stored generated column (`SET EXPRESSION`), and columns that
  swap names. These checks read the catalog under a fixed `search_path`, so
  sessions with different paths agree. A rewrite with
  `ALTER COLUMN .. TYPE <same type> USING ..`, and a column that is dropped and
  added again with the same name and type, leave no trace a drift check can use
  (`TRUNCATE`, `VACUUM FULL` and `CLUSTER` leave the same one). A script applied
  through `--schema FILE --apply` / `apply_schema_ddl` is therefore judged by what
  it did, not by how it is written: inside its transaction matview compares the
  catalog before and after (each source table's `relfilenode` and column slots),
  marks the views over a table that changed as `drifted` and rebuilds them (so
  a `TRUNCATE`, a rewrite, or a DO block that rewrites a table
  costs one rebuild; constraints, indexes, statistics and defaults cost none).
  Run outside matview, such a change goes unnoticed.
- `--check-drift` compares each registered view with the live schema: `ok`,
  `drifted`, `invalid`, `backfill_incomplete`, or `triggers_missing`,
  `triggers_disabled` (PostgreSQL `ALTER TABLE ... DISABLE TRIGGER`),
  `triggers_modified` (PostgreSQL maintenance/helper function body,
  `search_path`, or trigger definition altered out of band),
  `triggers_out_of_order` (SQLite: a user trigger created after registration
  that writes a source table or uses `RAISE(FAIL)`/`RAISE(IGNORE)` fires before
  the maintenance trigger, because SQLite fires the newest trigger first),
  `triggers_orphaned` when maintenance triggers are gone, disabled, modified,
  preceded or on a detached partition, or `partitions_changed` when a
  PostgreSQL source table's partition tree changed out of band (e.g. `DROP` of
  a partition, `DETACH` followed by `DROP`, or partition rename/bound change;
  `--repair` rebuilds them), or `unique_index_added` (SQLite: a unique index
  was added to a source table after registration; until `--repair`
  re-guards the view, a REPLACE of its columns from an unconfigured
  connection is not rejected).
  MySQL/MariaDB also report `triggers_out_of_order` for a multi-source view
  when a user trigger on one source, placed before the maintenance trigger
  with `PRECEDES`, writes another source. There `--repair` only repopulates and
  replacing the view with `--apply` is refused (exit code 3): `drop` it and
  register it again with `--apply`, which places the new maintenance triggers
  first. (PostgreSQL reconciles such writes in its multi-source statement
  maintenance.) `diff` shows what a registration would change.
- `--repair` repopulates (or rebuilds after drift) each view in its own
  transaction; there is no all-view atomicity (see
  [Concurrency notes](#concurrency-notes) for locking and isolation details).

### SQLite STRICT diagnostics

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
`diagnostics.details.recommendations` (`--json`); generation and `--apply`
print it on stderr (`NOTE [code] ...`, or a `recommendations` JSON object with
`--json`); exit codes and the script on stdout are unaffected.
No note is produced for a view that does not depend on the table's types.

`--check-drift` reports a source table that was rebuilt as STRICT or as
a plain table after registration as drift (STRICT-ness is part of the
registered signature, read from `PRAGMA table_list`, with the `CREATE TABLE`
text as the fallback on libraries older than 3.37); `--repair` re-registers
the view with the new facts.

### SQLite writer connections

Every SQLite connection that writes source tables (for example in a
connection-pool hook) must run `PRAGMA recursive_triggers = ON` on that
connection: the setting is per connection. Every maintained source table also
has database-side `BEFORE INSERT` and `BEFORE UPDATE` guards that reject an
`INSERT` or `UPDATE` from a connection with the pragma OFF before it changes
source data (the `UPDATE` guard fires only for an `UPDATE` that sets a column
the view reads, a column of a primary key or unique index, or the rowid; a
`CREATE UNIQUE INDEX` on a source table after registration makes the view
drift: `check_schema_drift()` reports `unique_index_added` and `diff` says why,
and until `repair_view()` re-guards the view, a REPLACE of the new unique
column from an unconfigured connection is not rejected (matrix cell
`sqlite_unique_index_added_after_registration`); `apply_schema_ddl()` issues
the index and repairs the view in one step): SQLite's REPLACE conflict algorithm (`INSERT OR REPLACE`,
`REPLACE`, `UPDATE OR REPLACE`, or a constraint declared `ON CONFLICT REPLACE`)
otherwise deletes conflicting rows without firing their `DELETE` triggers, so
the materialized view would silently keep them, and a trigger cannot tell which
conflict algorithm a statement uses. `DELETE` never replaces rows and stays
allowed (and exact) on any connection. matview sets the pragma only on the
connections it opens itself (the CLI's, and the Python manager's). The guards
are not a security boundary against arbitrary user triggers: SQLite does not
guarantee trigger ordering, and a later-created user `BEFORE` trigger that
executes `RAISE(IGNORE)` can prevent a matview guard from running. Avoid such
trigger patterns; see the trigger interaction limitations above. Prefer
`INSERT ... ON CONFLICT (...) DO UPDATE` where update semantics are intended.
The guards detect the setting with a recursion probe, not by reading the pragma,
so they work whatever `PRAGMA trusted_schema` is (the `sqlite3` shell default is
OFF, Python's `sqlite3` module's is ON): no extra pragma is needed. Each
registered view owns one always-empty probe table (listed among its auxiliary
tables and dropped with it) and one probe trigger; a guard costs about one
extra statement per written row and stores nothing. The Python API has a helper
that sets and verifies the recursive-triggers pragma (no CLI;
[docs/internal-api.md](docs/internal-api.md#sqlite-writer-connections)).

```sql
PRAGMA recursive_triggers = ON;   -- on every connection that writes source tables
```

A view that calls a function SQLite does not have built in (an application
function registered with `create_function(..., deterministic=True)`, or one from
a loaded extension) needs that function on every writer connection as well, with
the definition of the connection that registered the view: the maintenance
triggers call it inside the writer's own statement. A connection without it
fails every write to the source tables with `no such function`, and one with
another definition stores values the live view does not return. Registration
announces this with the note `SQLITE_APPLICATION_FUNCTION`, which names the
registration call for each scalar (`create_function`), aggregate
(`create_aggregate`) and window function and, for a loaded extension, says to
load it on every writer connection (a function not registered
`deterministic=True` is refused: `NONDETERMINISTIC_EXPR`).

Because recursive triggers are enabled, a user trigger that updates its own
source table fires again for its own UPDATE. Under SQLite's default it would
fire once; with the setting on, an unguarded self-update recurses until SQLite's
trigger depth limit and the statement fails with `too many levels of trigger
recursion`. This is a limitation of the required setting, not something matview
makes safe. Guard self-updates with a null-safe change predicate such as
`WHEN NEW.value IS NOT OLD.value` (not `!=`, which is NULL, not true, when
either side is NULL), so the recursive invocation is a no-op once the value is
normalized. Such a trigger also writes a source table, so it must fire after
the maintenance triggers: create it before registering the view, or run
`--check-drift` afterwards (it reports `triggers_out_of_order`) and `--repair`
(see `user_after_trigger_updates_aggregated_column` in the [DML
matrix](#dml-and-trigger-interaction-support)).

```sh run
sqlite3 :memory: "
PRAGMA recursive_triggers = ON;
CREATE TABLE source_rows (id INTEGER PRIMARY KEY, value TEXT);
INSERT INTO source_rows VALUES (1, 'initial');
CREATE TRIGGER normalize_value
AFTER UPDATE OF value ON source_rows
WHEN NEW.value IS NOT OLD.value
BEGIN
    UPDATE source_rows SET value = trim(NEW.value) WHERE id = NEW.id;
END;
UPDATE source_rows SET value = '  normalized  ' WHERE id = 1;
SELECT value FROM source_rows;
"
```

```text output
normalized
```

### SQLite STRICT tables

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

#### Tables matview creates on SQLite

- **WITHOUT ROWID (default).** A matview-owned table is `WITHOUT ROWID` when it has
  a `NOT NULL` primary key that is not already the rowid (a single `INTEGER PRIMARY
  KEY` is), no `AUTOINCREMENT`, and narrow rows (estimated at most 128 bytes: 8 per
  numeric column, 32 per `TEXT`/`BLOB`/`ANY` column, `n` for `VARCHAR(n)`). A rowid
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
- **Column affinity and collation.** A comparison converts its operands by the
  affinity of the *columns* in it and a collation decides which values are equal,
  so `WHERE g = 5` selects other rows on a `TEXT` column than on a column without
  affinity. Every column of the materialized view has the affinity and the
  collation SQLite reports for the same column of the original view (registration
  binds the view and checks the installed reader view against it; a difference
  fails the registration). A column that is a base column, a `CAST` to `INTEGER`
  or `TEXT`, or a compound of them is stored in a column declared with its
  affinity (`INT`, `TEXT`, `REAL`, `NUMERIC`, `BLOB`) and collation, which converts
  nothing because the live view returns what that affinity makes of it already. A
  `CAST` to `REAL` or `NUMERIC` is stored without an affinity and the reader view
  reads it as `CAST(column AS REAL|NUMERIC)` (a table column of that affinity would
  convert what is written: `-0.0` becomes `0.0`, an integral REAL an integer under
  `NUMERIC`; the cast changes a value that is the result of one no further). A
  column of no affinity (an aggregate, an expression) is stored as before and read
  as `+column`, which keeps the value and drops the affinity. An index on a column
  the reader reads through such an expression is created on the expression
  (`(+column)`, `(CAST(column AS NUMERIC))`), which SQLite uses for `=`, ranges,
  `ORDER BY` and `MIN`/`MAX` like an index on the column (measured on 10,000 rows:
  an equality read costs 19 steps through the reader, 17 on the bare column).
  The maintenance compares as the original does: a trigger's `NEW.g` has no
  affinity, so `NEW.g = 5` is rewritten to convert `5` as the `TEXT` column would
  (a comparison, an `IN` list or a `BETWEEN` whose conversions already are the
  original's, such as a join on two `INTEGER` columns or `u.k IN (NEW.lo, NEW.hi)`,
  is left alone, so the index on the column stays usable; one that needs a
  conversion the engine would not make, such as `INTEGER` against `TEXT`, reads the
  column behind a unary plus, which no index serves, and keeps the collation the
  original compared by; a join of a `TEXT` column to a column without a declared
  type is the exception, probed as `t.g = NEW.x AND typeof(NEW.x) NOT IN ('integer', 'real')`,
  which an index of `t.g` serves and which is the original's comparison), and a stored
  aggregate keeps none under `HAVING COUNT(*) > '1'`. The rewrite changes only the
  comparisons: every other part of the expression (a `CAST` to any type name, any
  function) is printed as the user wrote it, and a collation is never named with a
  `COLLATE` of the rewrite's own, which would be seen by the expression around
  the comparison. Row values (`(a, b) = (1, 2)`, `IN`, `BETWEEN`, `CASE`) are
  compared element by element, as SQLite does (a list of rows `IN ((1, 2), (x, 3))`
  is compared by the affinities of its last row, so a list with a column or a `CAST` among its
  values is refused); `x IS [NOT] TRUE`, `FALSE`, `(y IN ())`
  and `(y NOT IN ())` (also `IS [NOT] DISTINCT FROM`, through parentheses and
  `COLLATE`; the parser reads the last two as the constants 0 and 1, the keywords)
  test the truth of `x` and are not rewritten. A comparison is refused with a
  remedy when the maintenance cannot read the carried operand as the original does:
  an operand whose affinity only the engine knows (a subquery, a row value
  compared with a subquery), an explicit `COLLATE` inside an expression, or an
  operand of more than 400 syntax nodes that the conversion would repeat
  (comparisons nested more than three deep: move the inner expression into a
  generated column of the table), or operators written without parentheses
  that sqlglot, which reads the view, ranks otherwise than SQLite (`a = x BETWEEN 0
  AND 9` is `(a = x) BETWEEN 0 AND 9` for SQLite; write the grouping). The ranking
  is SQLite's own table, checked against the engine for every pair of operators
  (`test_sqlite_expression_fidelity`). A join condition the group probe cannot
  rewrite leaves the probe unscoped, so every group is recomputed.
  A compound `SELECT` whose arms compare by different affinities (columns of
  different affinities, or a column next to a literal or an expression, which has
  none: `SELECT i FROM t UNION ALL SELECT 5 FROM u`) has no affinity, or the first
  arm's, in SQLite 3.44 and later, and a filter on it is answered by the plan (a
  filter pushed into the arms compares by each arm's affinity: `c = '5'` finds
  nothing in the literal arm, and everything through a `LIMIT -1` barrier); the
  materialized view stores the column under the column's affinity, which is the
  second of those answers, and says so at registration
  (`SQLITE_COMPOUND_AFFINITY_PLAN_DEPENDENT`; `CAST` the arms to one type to make
  every plan agree). Arms that cannot be stored under any affinity (an
  `INTEGER` column next to a `REAL` one: no table column keeps every value) are
  refused with a remedy (`CAST` or `+` the arms), and so is any mixed compound
  before SQLite 3.44, which gives the column the affinity of the first arm. SQLite
  before 3.44 reports no type for a `CAST` or for a column declared `BLOB` or
  without a type: registration then reads the affinity from a table created from
  the view, and tells such a column from an expression by its source (a source it
  cannot trace is refused).
  The column of a `USING` or `NATURAL` join behind a `RIGHT` or `FULL` JOIN is the
  `COALESCE` of the joined columns, which no affinity converts: SQLite 3.54 types it
  as the first table's column, 3.46 as none. Over columns of different affinities
  (`REAL` and `INTEGER`) no table column keeps every value (a `REAL` one holds the
  other table's 5 as 5.0), so it is refused where the engine types it, with the
  remedy of writing `COALESCE(a.p, b.p)` and an `ON` join.
- **STRICT backing tables (opt-in).** `--sqlite-strict-backing` declares a table
  STRICT only when every column's value type is fixed by the plan: no-affinity
  `BLOB` columns become `ANY` (same semantics), maintained counters and `COUNT`
  outputs `INTEGER`, `__mv_pk` `TEXT`, and an output column with an `INTEGER`,
  `TEXT` or `REAL` affinity that way too when every table the view reads is STRICT
  (such a column holds nothing but that type). STRICT raises on a wrong-typed value and an
  error in a maintenance trigger aborts the user's statement, so a table with a
  column copied from a base table that is not STRICT (whose plain column may hold
  any storage class)
  or with a `SUM`/`AVG`/`VAR` accumulator (a REAL or INTEGER source column may
  hold TEXT, which the aggregate folds in) stays non-STRICT, and the `diff`
  notes say so. Tested with ill-typed source data. The
  results are identical; STRICT only guards the backing tables against
  out-of-band writes. It is **off by default** because it is a guard rail only
  and, on top of `WITHOUT ROWID`, added 0% to 5% statement time in the same
  measurement (largest, 3% to 5%, for projection views; below the noise for most
  others).

### Concurrency notes

Maintenance runs in the writer's transaction, so what concurrent writers can
observe depends on the engine:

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
- PostgreSQL: see [PostgreSQL maintenance](#postgresql-maintenance).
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
    session (see [Group keys](#group-keys)).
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
  - Registration, rebuild (`--repair` "rebuilt", schema re-sync) and
    `bulk_changes()` refreshes repopulate the same way: the catalog row is
    committed first as pending (so an interrupted registration is reported by
    `--check-drift` and finished by `--repair` or removed by the `drop` command), then the
    triggers are created, then the store is emptied and repopulated in one
    transaction-local `REPEATABLE READ` transaction holding those shared locks.
    Writers to the view's source tables wait while it repopulates; whatever
    the triggers applied before it is discarded, so a write committed at any
    point of the registration is counted exactly once, whatever the session's
    isolation level. Shapes that cannot fold primary-key ranges (and every
    single-shot registration) therefore populate in one locked transaction
    also with `--incremental-backfill`. A `bulk_changes()` block on a
    `READ COMMITTED` / `READ UNCOMMITTED` session runs at `REPEATABLE READ`
    (transaction-local; `SERIALIZABLE` is kept), because the refresh needs gap
    locks.
  - Applications must retry transient InnoDB lock/snapshot errors (`1213`,
    `1205`, and `1020` `ER_CHECKREAD` under MariaDB 11.6+
    `innodb_snapshot_isolation=ON`).
  - MySQL triggers of multi-source views (a SELECT scope that reads two or
    more table occurrences: joins, self-joins, `EXISTS` / `IN` / scalar
    subqueries over another table, CTE joins) reject DML under
    `READ COMMITTED` with SQLSTATE `45000`: concurrent writers of the two
    sides can otherwise both miss each other's uncommitted row. Use
    `REPEATABLE READ` (the default) or `SERIALIZABLE`. Set operations whose
    branches each read one table, and single-table views, are not guarded.
    The guard is not emitted for MariaDB (the reproduced interleavings block
    the second writer and remain exact on MariaDB 10.11 and 11.8).
  - One remaining silent `READ COMMITTED` exclusion: two concurrent writers
    racing on an initially empty keyless Tier 3 backing store (`DELETE` locks
    zero rows without gap locks) can duplicate rows until `--repair`.

### Performance notes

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
  (see [PostgreSQL maintenance](#postgresql-maintenance)); on SQLite and
  MySQL/MariaDB maintenance runs once per row.
- For large one-off loads there is no CLI operation yet (Python API only, see
  [Bulk changes](docs/internal-api.md#bulk-changes)); for large initial
  populations see [Initial population and backfill](#initial-population-and-backfill).

### PostgreSQL maintenance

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
  distinct aggregates, group-scoped and full recomputes) run in a statement
  after the lock statement (see [Concurrency notes](#concurrency-notes)).
  `BIT_XOR` is folded algebraically from the signed transition rows; XOR is
  its own inverse, so deletes do not require a group-scoped recompute.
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
- The trigger functions run with a pinned `search_path` ([Name resolution in
  maintenance code](#name-resolution-in-maintenance-code)), so a writer's
  session cannot redirect the recomputes to other tables.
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
  nightly deferred sweep (see [Engine support](#engine-support)).
- Not tested: `pg_dump`/restore of a database with registered views (the
  drift check matches trigger functions by oid); replacing a maintenance
  function by hand (`CREATE OR REPLACE FUNCTION` keeps its oid).

#### Group keys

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

### Floating-point aggregates

- Default on every engine: a `SUM`/`AVG`/`TOTAL`/`VAR_*`/`STDDEV_*` (plain,
  `DISTINCT` or window; PostgreSQL also `CORR`/`COVAR_*`/`REGR_*`) whose value
  is floating point is **refused** (`FLOAT_PLAN_DEPENDENT_REFUSED`, exit code 2).
  On SQLite this includes sqlean's `stats_var*` and `stats_stddev*` (measured:
  the same rows in another order change their last bits); its percentile
  functions (`stats_median`, `stats_p*`) do not depend on the row order and are
  not refused.
  The live view's own result depends on the order its plan reads the rows, and
  the plan can change with no write: `ANALYZE` or auto-analyze, planner
  settings, a parallel read (measured: PostgreSQL 15/18 HashAggregate vs sorted
  GroupAggregate after `ANALYZE`; SQLite 3.46 `ANALYZE` changed a group `SUM`
  from `5.3999999999999995` to `5.4`; MySQL 8.4 and MariaDB 11.8 summed one
  group as `3.1` or `3.4000000000000004` depending on the index used). The
  refusal lists computed remedies (also in `--json` as `refusal.remedies`):
  the two opt-ins below, a `CAST` rewrite of each offending call
  (`SUM(CAST(x AS DECIMAL))` on PostgreSQL, `DECIMAL(M,D)` on MySQL/MariaDB,
  `SUM(CAST(x AS INTEGER))` or the scaled `(SUM(CAST(ROUND((x) * 100) AS
  INTEGER)) / 100.0)` on SQLite), with the whole rewritten view; a `CAST`
  changes the column's type and rounds or truncates values, so it is your
  choice. On SQLite, where every column of a non-`STRICT` table can hold a
  REAL, only a bare non-generated `INTEGER` column of a `STRICT` table, an
  integer literal or `CAST(... AS INTEGER)` is accepted; declaring the column
  `STRICT INTEGER` is the schema-level remedy.
- `--accept-limitation FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED`: full refresh of
  the original query at every write (`relaxed result allowed: using strategy
  full refresh of the original query`): equal to a read of the live view at
  refresh time, until a plan change without a write.
- `--accept-limitation FLOAT_REASSOCIATION_ALLOWED`: the incremental
  maintenance described below (best effort).
- SQLite, under `FLOAT_REASSOCIATION_ALLOWED`: `SUM`, `TOTAL` and `AVG` are maintained exactly. A group is folded
  incrementally only while it holds integers and the fold is provably identical
  to SQLite's own result; otherwise the affected group is recomputed from the
  source table with the view's own aggregate. A group holding any non-INTEGER
  value therefore costs O(rows in the group) per write with an index on the
  group key, and O(rows in the table) without one; join, `UNION ALL` and
  `TOTAL`/`AVG(DISTINCT ...)` forms always recompute. Native `SUM` raises `integer overflow`
  when its integer running sum leaves the 64-bit range in scan order; like the
  original view, the materialized view raises it when it is read, never when
  the source tables are written (including multi-row statements whose
  intermediate states would overflow). Where the stored value is not certain
  (TEXT/BLOB values, or integers whose magnitudes add up to 2^62 or more) the
  maintenance replays `SUM` over the group in its scan order, one more pass
  over that group. Tier 1 `SUM(DISTINCT ...)` is folded too (a value is added when
  it becomes distinct in its group and subtracted when its last row leaves) and
  uses the same non-raising replay when the guards below fail (fast-pathed in
  initial population when distinct positive and negative partial sums stay below
  `2^52`); single-table integer folds are guarded by
  `__mv_sumpos_* < 2^63 - 1` and `__mv_sumneg_* < 2^63 - 1` so trigger-order
  cancellation cannot hide a scan-order overflow; an `UPDATE` of the rowid, the
  primary key or an indexed column (which reorders a table or covering-index scan
  without touching a column the view reads) also reaches the trigger, and
  rewrites the stored group only when its partial sums, approximate-value
  counters or floating-point accumulators can depend on that order. Remaining
  exclusions,
  rejected with `integer overflow` at write/registration time: registering a
  join or `UNION ALL` view while its `SUM` overflows fails, and Tier 2
  group-scoped recompute and Tier 3 full refresh still evaluate native `SUM`
  inside the trigger: [Resolve SQLite SUM Overflow Edge Cases](TODO.md). Joined-view recomputes have
  their own plan-order limitation:
  [Support SQLite floating-point `SUM`/`TOTAL`/`AVG` over joins (refused today, `FLOAT_PLAN_DEPENDENT_REFUSED`)](TODO.md).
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
  expression, MariaDB's multi-level `uca1400_*_ai_cs/_as_ci/_as_cs` collations,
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
- SQLite: `VAR_POP`/`VAR_SAMP`/`STDDEV_POP`/`STDDEV_SAMP` (including `DISTINCT`
  and `FILTER`) are **correctly rounded** against the exact rational variance of
  the exact SQLite row values (exact 64-bit `INTEGER` and exact binary64 `REAL`,
  using multi-limb base-2^26 accumulation, exact binary division, and exact
  54-bit integer square root for `STDDEV` with a single IEEE-754
  round-to-nearest-even conversion, so there is no intermediate rounding and no
  `STDDEV` double rounding, and no `SQRT()` math extension is required). SQLite
  has no built-in variance aggregate, so this exact rational definition is
  matview's own contract (and connections that define a non-standard `VAR_*`/
  `STDDEV_*` function, such as sqlean's `stats`, are refused at registration).
  Every change recomputes the affected group's statistic from its base rows (a
  cost proportional to the group size; see
  [SQLite VAR/STDDEV: O(1) Exact Incremental Maintenance (replace per-group recompute)](TODO.md)).
  `BIT_*`/`BOOL_*` and the `NULL`/empty-group/`+-Inf` behaviour are exact.
- PostgreSQL and MySQL/MariaDB: integer and `DECIMAL`/`NUMERIC` `SUM`/`AVG`
  (and PostgreSQL `VAR`/`STDDEV` of them, computed in `NUMERIC`) are
  maintained exactly (PostgreSQL sums of variable-scale `NUMERIC` are
  recomputed, because numeric addition keeps the largest display scale).
- PostgreSQL and MySQL/MariaDB: `SUM`/`AVG` over approximate values
  (`REAL`/`DOUBLE`/`FLOAT`, or any argument not provably integer/fixed-point)
  and MySQL/MariaDB `VAR_*`/`STDDEV_*` (computed in `DOUBLE` for every argument
  type) are **refused by default in every shape**
  (`FLOAT_PLAN_DEPENDENT_REFUSED`, above). Their result depends on the
  order in which the original view's plan reads the rows, and that order is not
  a function of the data. Measured natively with the rows 1.5, 1e16, -1e16:

  | Plan of the original view | Engines | Original view | Fixed (scan / primary-key) order |
  | --- | --- | --- | --- |
  | `SUM(x) ... WHERE y < 10` through an index on `y` (global and grouped) | PostgreSQL 18, MySQL 8.4, MariaDB 10.11 | 1.5 | 2.0 |
  | Parallel aggregate (default `max_parallel_workers_per_gather`, 600k rows) | PostgreSQL 18 | varies between runs | 2.0 |
  | Sort + GroupAggregate instead of HashAggregate | PostgreSQL 15/18 | 1 ulp off (`VAR_SAMP`) | |

  Window `SUM`/`AVG` (`OVER (...)`), joins, `UNION ALL` and `DISTINCT` mixes
  are refused the same way.

- Opt-in (`--accept-limitation FLOAT_REASSOCIATION_ALLOWED`,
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
    with 4 concurrent writers on 6 groups, 600 transactions, group-key index
    present (deadlocks per 600):

    | Writes per transaction | MySQL 9.7 | MariaDB 10.11 |
    | --- | --- | --- |
    | 1 | 0-10 (6 seeds, median 2) | 1 |
    | 3 | 27 | 71 |

    Rates are workload-specific (an independent mixed workload on MySQL 8.4
    measured 56/600 grouped and 216/600 global). Without a group-key index
    the single-write case deadlocked 122 (MySQL 9.7) and 34 (MariaDB 10.11)
    of 600.
  - Memory: every trigger that reads the source table makes a statement open
    another instance of that table, and the server parses all of the table's
    triggers for each instance, so parsed trigger memory per session grows
    with the square of the number of opted-in views on one table. MySQL 8.4,
    `SUM(x + i) ... GROUP BY g` views on one table, one `UPDATE`, retained
    per session: 10 views 106.7 MiB (exact-typed views: 4.6), 20 views
    405.0 MiB (exact: 9.3); every pooled connection keeps its own copy. Keep
    such views per source table to a handful
    ([Share Float-Recompute Triggers Per Table on MySQL/MariaDB](TODO.md)).
- The differential tests compare every column exactly (including `VAR_*`/
  `STDDEV_*` on SQLite, which are compared bit-for-bit against the exact
  rational reference with zero tolerance; on libSQL, which cannot register a
  live statistical UDF, `VAR_*`/`STDDEV_*` views have no live view and are
  excluded from the differential by name), except the
  floating-point aggregate columns of opted-in views, whose values are not
  compared at all (only NULL-ness and type); exactness of the opt-in is only
  asserted under the pinned plans above.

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
# Print the codes a refusal names, or "installed".
codes() { out=$(python3 matview_sync.py "$@" 2>&1 >/dev/null || true); c=$(printf '%s\n' "$out" | grep -oE '^  - \[[A-Z_]+\]|\[[A-Z_]+_REFUSED\]' | tr -d ' -' | paste -sd, - || true); echo "${c:-installed}"; }
echo "PostgreSQL, grouped:    $(codes --dialect postgres --schema float_pg.sql --view "$GROUPED")"
echo "PostgreSQL, ungrouped:  $(codes --dialect postgres --schema float_pg.sql --view "$OVERALL")"
echo "PostgreSQL, --ignore-limitations: $(codes --dialect postgres --schema float_pg.sql --view "$OVERALL" --ignore-limitations)"
echo "PostgreSQL, accepted:   $(codes --dialect postgres --schema float_pg.sql --view "$OVERALL" --accept-limitation FLOAT_REASSOCIATION_ALLOWED)"
echo "MySQL, default:         $(codes --dialect mysql --schema float_mysql.sql --view "$GROUPED" --ignore-limitations)"
echo "MySQL, no index:        $(codes --dialect mysql --schema float_mysql.sql --view "$GROUPED" --ignore-limitations --accept-limitation FLOAT_REASSOCIATION_ALLOWED)"
echo "MySQL, group index:     $(codes --dialect mysql --schema float_mysql_indexed.sql --view "$GROUPED" --ignore-limitations --accept-limitation FLOAT_REASSOCIATION_ALLOWED)"
```

```text output
PostgreSQL, grouped:    [FLOAT_PLAN_DEPENDENT_REFUSED]
PostgreSQL, ungrouped:  [FLOAT_PLAN_DEPENDENT_REFUSED]
PostgreSQL, --ignore-limitations: [FLOAT_PLAN_DEPENDENT_REFUSED]
PostgreSQL, accepted:   installed
MySQL, default:         [FLOAT_PLAN_DEPENDENT_REFUSED]
MySQL, no index:        [MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX]
MySQL, group index:     installed
```

## Known limitations

Each item names its entry in [TODO.md](TODO.md), which has the details.
Correctness gaps (the materialized view can differ from the original view):

- [Refuse Floating-Point Aggregates on PostgreSQL and MySQL/MariaDB by Default (best-effort per-code opt-in)](TODO.md)
- [Race-Free Recomputation for the Remaining Recomputed Aggregates (stale snapshot after a row-lock wait)](TODO.md) (MySQL/MariaDB untested; PostgreSQL closed)
- [Fail-Closed Incremental Backfill (no silent missing or double-counted rows after a failed backfill)](TODO.md) (remaining known exclusions)
- [Fix Pre-Existing SQLite Divergences Found by the Exact SUM/TOTAL/AVG Differential](TODO.md) (storage-class changes for `MIN`/`MAX`/group keys, `LEFT JOIN` group moves, primary-key updates during backfill)
- [Model MySQL/MariaDB Result Nullability, DECIMAL Precision and String Length](TODO.md) (result metadata only; values match)
- [Integer Expression Result Types Not Yet Derived Exactly](TODO.md) (MySQL 8.4/9.7, result metadata only; values match): the wire type (INT or BIGINT) of an integer expression `GROUP BY` key is plan dependent in the engine itself (BIGINT when an index on a generated column equal to the key expression serves the GROUP BY), so no single stored type matches every plan; the reader follows the plan without such an index and registration emits `MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT` when a matching indexed generated column is present
- [Close Unsafe DML Paths That Bypass Trigger-Based Maintenance](TODO.md)
- [Exact Maintenance When a User Trigger or FK Action Runs Before the Maintenance Trigger](TODO.md)
- [Resolve SQLite SUM Overflow Edge Cases](TODO.md)
- [Strategy ladder: replace refusals with fallbacks](TODO.md) (open sub-item: `MIN`/`MAX` of text values that compare equal under the column's collation but differ (`'a'` and `'a '` under a PAD SPACE collation, `'b'` and `'B'` under a case-insensitive one, SQLite `NOCASE`) may return a different one of those values than the live query, whose choice depends on its plan; adding an index can change it)
- [Canonical Group Keys on SQLite](TODO.md) (numeric storage-class edge cases and case-insensitive collations not yet re-verified natively)
- [Group Representative After Merging Equal Keys on MySQL](TODO.md) (MySQL: a FLOAT/DOUBLE group holding both +0 and -0 shows the value it was created with, while the live view shows the first row its plan scans)
- [MariaDB UNION ALL Result Types of Mixed Integer Branches](TODO.md) (result metadata only; values match)

Operational gaps:

- [CLI is the product surface](TODO.md) (operations that exist only in the Python API: bulk loads with maintenance suspended, declarative reconciliation of a set of views)
- [Make `bulk_changes()` Fail-Closed, Exception-Safe and Transaction-Ownership-Safe](TODO.md)
- [Support Nondeterministic Collations](TODO.md) (PostgreSQL refuses them)
- [Make Registration, Replacement, Backfill, Publication and Recovery One Explicit Lifecycle Protocol](TODO.md) (no atomic replacement on MySQL/MariaDB, no readiness gate for new incremental registrations)
- [Make Schema Introspection and Drift Signatures Semantically Complete and Fail-Closed](TODO.md)
- [Make Standalone SQL Generation and Manager-Driven Installation Guarantees Consistent](TODO.md)
- [Add Packaging, Licensing, Static Analysis and Release Hygiene](TODO.md)

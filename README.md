# matview

**Incrementally maintained materialized views from ordinary SQL views, for SQLite, PostgreSQL, MySQL and MariaDB.**

You write a normal `CREATE VIEW`. matview installs triggers and a stored result so that reading the view is a cheap table read instead of re-running the query, and every write to a source table updates the stored result inside the same transaction. Your application keeps querying the view by its original name. There is no background worker: the database triggers do the work.

Use it when a read-heavy aggregate or join view is too slow to evaluate on every read, you need the result to be current (not refreshed on a schedule), and you can afford extra work on writes. Do not use it for views that are cheap to evaluate, for tables that are written in bulk far more often than the view is read, or on engines other than those below.

> **Status:** matview is unreleased and under active development. It is designed so that a materialized view always returns exactly what the original query returns (see [The guarantee](GUIDE.md#the-guarantee)), but known gaps remain; read [What to know before relying on it](#what-to-know-before-relying-on-it).

## Supported databases

<!-- BEGIN GENERATED: engines -->
| Database | Tested on every pull request | Also tested nightly |
| --- | --- | --- |
| SQLite | Python `sqlite3`, `apsw`, `sqlcipher3-binary`, `libsql-experimental` | `sqlite3mc`, `sqlean` |
| PostgreSQL | 15, 18, 19 | 16, 17, Percona 18 |
| MySQL | 8.4, 9.7 | Percona 8.4, Percona 9.7, 26.10 |
| MariaDB | 10.11, 11.8, 12.3 | 11.4, 13.1 |

Python versions: 3.11, 3.12, 3.13, 3.14, 3.15. Server versions are the tags of the images CI runs, so each is the current patch release of that line; the SQLite version is whatever the Python build or driver bundles. Generated from the workflow files and checked by `test_readme_examples.py`: [CI matrix](GUIDE.md#ci-matrix).
<!-- END GENERATED: engines -->

Everything else (other forks, TimescaleDB, NewSQL engines) is untested or unsupported: see [Engine support](GUIDE.md#engine-support).

## Install

There is no package on PyPI yet. Use a checkout:

```sh no-run
git clone https://github.com/CAFxX/matview.git
cd matview
python3 -m pip install -r requirements.txt
python3 matview_sync.py --help
```

The examples below run `matview_sync.py` from the current directory; elsewhere, use its full path.

## Quick start

matview is a command-line tool, `python3 matview_sync.py`. Start from a schema and a view definition:

```sql file=schema.sql
CREATE TABLE orders (
    id INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    status TEXT NOT NULL
) STRICT;
```

```sql file=views.sql
CREATE VIEW customer_sales AS
SELECT customer_id, COUNT(*) AS order_count, SUM(amount) AS total_amount
FROM orders
WHERE status = 'paid'
GROUP BY customer_id;
```

Register the view in a database (`--schema` creates the tables first; leave it out when they exist). `--db` takes a SQLite file or a `postgresql://`, `mysql://` or `mariadb://` URL:

```sh run
python3 matview_sync.py --db app.db --schema schema.sql --view views.sql --apply > /dev/null
```

Write to the source table and read the view with any client (on SQLite, every writing connection sets `PRAGMA recursive_triggers = ON`, as below). It is always current:

```sh run
sqlite3 app.db "PRAGMA recursive_triggers = ON; INSERT INTO orders VALUES (1, 10, 100, 'paid'), (2, 10, 50, 'paid'), (3, 20, 70, 'open')"
sqlite3 app.db "SELECT * FROM customer_sales ORDER BY customer_id"
sqlite3 app.db "PRAGMA recursive_triggers = ON; UPDATE orders SET status = 'paid' WHERE id = 3; DELETE FROM orders WHERE id = 2"
sqlite3 app.db "SELECT * FROM customer_sales ORDER BY customer_id"
```

```text output
10|2|150
10|1|100
20|1|70
```

### Check a view before registering it

`diff` shows what registering would do, and why matview chose its maintenance strategy, without changing anything. This view cannot be maintained incrementally, so it is announced as a fallback:

```sql file=top.sql
CREATE VIEW top_orders AS
SELECT id, amount FROM orders ORDER BY amount DESC LIMIT 3;
```

```sh run
python3 matview_sync.py diff --db app.db --view top.sql | sed -n '1,3p;5,8p'
python3 matview_sync.py diff --db app.db --view views.sql --json | grep -o '"strategy": "[a-z_]*"' | sed -n 1p
```

```text output
=== Matview Diff: 1 view(s) inspected ===

[CREATE] top_orders
  Strategy: atomic_query_sync (Tier 3)
  Selection Reason: Tier 3 atomic query sync: full atomic refresh executed on base-table mutations.
  Fallback Reason:  LIMIT or ORDER BY clause requires full query evaluation.
  Performance Notes (1):
"strategy": "algebraic_delta"
```

Registering such a view works, and prints the diagnostic on stderr (`exact result required: falling back to strategy full refresh of the original query. Why: ... Cost: ... To change it: ...`). `--strict` refuses every view that is not maintained incrementally instead. Without `--db`, add `--schema` and `--dialect postgres` (or `mysql:8.4`, ...) to generate the install script for review or a migration tool.

```sh run
python3 matview_sync.py --db app.db --view top.sql --apply 2>&1 > /dev/null | grep -o 'exact result required: falling back to strategy [^.]*'
```

```text output
exact result required: falling back to strategy full refresh of the original query
```

### Keep registered views healthy

`--check-drift` reports, per registered view, whether it still matches the tables and triggers (`ok`, or `drifted`, `invalid`, `triggers_missing`, ...) and exits with 1 when any view is not `ok`; `--repair` rebuilds the views from the source tables:

```sh run
sqlite3 app.db "ALTER TABLE orders ADD COLUMN note TEXT"
python3 matview_sync.py --db app.db --check-drift 2> /dev/null || echo "exit code $?"
python3 matview_sync.py --db app.db --repair 2> /dev/null
python3 matview_sync.py --db app.db --check-drift 2> /dev/null
```

```text output
{
  "customer_sales": "drifted",
  "top_orders": "drifted"
}
exit code 1
{
  "customer_sales": "rebuilt",
  "top_orders": "rebuilt"
}
{
  "customer_sales": "ok",
  "top_orders": "ok"
}
```

Changing a view definition and running `--apply` again replaces it when that is safe. `drop --db app.db --view NAME` removes a registered view and the objects matview created for it (`--dry-run` lists them first). Every option, the `--json` output, the exit codes and the limitation codes are in the [command-line reference](GUIDE.md#command-line-reference).

## How it chooses a strategy

Each view is maintained by the cheapest strategy that keeps the result exact:

- `algebraic_delta`: apply each row change to the affected result rows (most grouped aggregates, inner-join aggregates, `DISTINCT`, `UNION`).
- `group_scoped_delta`: recompute only the affected group or window partition with the original query.
- `atomic_query_sync`: re-run the whole original query (for example `ORDER BY ... LIMIT`, subqueries, windows without `PARTITION BY`).

Falling back to a costlier strategy is never silent: it is announced when you register the view, in `diff` and in `--json`. Relaxed results (for example best-effort floating-point sums) are available only by naming a code with `--accept-limitation`. See [How it works](GUIDE.md#how-it-works) and [Supported SQL and refusals](GUIDE.md#supported-sql-and-refusals).

## What to know before relying on it

- **Known gaps.** The materialized result is checked against the original view by differential tests, but open divergences remain; they are listed in [Known limitations](GUIDE.md#known-limitations) with their [TODO.md](TODO.md) entries. A successful registration is not a proof that your workload is covered.
- **Triggers must fire.** Writes that bypass triggers are not maintained. On SQLite, every connection that writes source tables must run `PRAGMA recursive_triggers = ON` (an `INSERT` or `UPDATE` from a connection without it is refused); MySQL and MariaDB do not fire triggers for `TRUNCATE`, so views there are refused until you accept `MYSQL_NO_TRUNCATE_TRIGGER` and use `DELETE FROM` instead.
- **Floating-point aggregates** (`SUM`, `AVG`, ... over `FLOAT`/`DOUBLE`/`REAL`) depend on the engine's row order. They are refused on every engine unless you accept `FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED` or `FLOAT_REASSOCIATION_ALLOWED`; the refusal suggests an exact `CAST` instead. See [Floating-point aggregates](GUIDE.md#floating-point-aggregates).
- **Write cost.** Non-incremental strategies make writes proportional to a group or to the whole source data. Read the diagnostics and benchmark your write load.
- **Concurrency.** Depending on the engine, isolation level and query shape, writers may deadlock or fail to serialize and must be retried: [Concurrency notes](GUIDE.md#concurrency-notes).
- **Schema changes** made outside matview need `--check-drift` and `--repair`: [Replacement, schema changes and repair](GUIDE.md#replacement-schema-changes-and-repair).

## Where to go next

- [GUIDE.md](GUIDE.md): the user reference. The guarantee, command-line reference, supported SQL and refusals, per-engine behaviour, operations and known limitations.
- [CONTRIBUTING.md](CONTRIBUTING.md): running the tests, how correctness is established, CI layout and documentation rules.
- [Example: counting events per second, minute, hour and day](docs/examples/event-counting.md): page views per page per interval on every engine, tested.
- [docs/](docs/): design notes and research, and the internal Python API ([docs/internal-api.md](docs/internal-api.md); unstable).
- [TODO.md](TODO.md): open work and known gaps.

No license file is present in the repository yet, so no reuse terms are granted.

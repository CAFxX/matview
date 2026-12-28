# Python API (internal)

> **Internal, unstable, no compatibility promise.** The command line
> (`python3 matview_sync.py`, documented in the [user guide](../GUIDE.md#command-line-reference))
> is the product surface. The Python API below is how the CLI and the tests are
> built; it is documented for contributors and may change or be removed without
> notice (the project is unreleased). New user-facing features ship a CLI
> surface first. Operations that exist only here are tracked in
> [TODO.md](../TODO.md) under "CLI is the product surface".

## Quick start

```python run
import sqlite3
from matview import MaterializedViewManager

conn = MaterializedViewManager.configure_sqlite_connection(sqlite3.connect(":memory:"))  # every SQLite writer connection
conn.executescript("""
    CREATE TABLE orders (
        id          INTEGER PRIMARY KEY,
        customer_id INTEGER NOT NULL,
        amount      INTEGER NOT NULL,
        status      TEXT NOT NULL
    ) STRICT;
    INSERT INTO orders VALUES (1, 10, 100, 'paid'), (2, 10, 50, 'paid'), (3, 20, 70, 'open');
""")

manager = MaterializedViewManager(conn)
plan = manager.register_view("""
    CREATE VIEW customer_sales AS
    SELECT customer_id, COUNT(*) AS order_count, SUM(amount) AS total_amount
    FROM orders
    WHERE status = 'paid'
    GROUP BY customer_id
""")
print(plan.view_name, plan.strategy.value, plan.backing_table_name)

def show():
    print(conn.execute("SELECT * FROM customer_sales ORDER BY customer_id").fetchall())

show()
conn.execute("UPDATE orders SET status = 'paid' WHERE id = 3")
conn.execute("DELETE FROM orders WHERE id = 2")
conn.commit()
show()

# The materialized result equals the original query over the current rows.
live = conn.execute("""
    SELECT customer_id, COUNT(*), SUM(amount) FROM orders
    WHERE status = 'paid' GROUP BY customer_id ORDER BY customer_id
""").fetchall()
print(live == conn.execute("SELECT * FROM customer_sales ORDER BY customer_id").fetchall())
print(plan.recommended_base_indexes)
```

```text output
customer_sales algebraic_delta __matview_store_customer_sales
[(10, 2, 150)]
[(10, 1, 100), (20, 1, 70)]
True
('CREATE INDEX __matview_base_idx_orders__customer_id ON orders (customer_id);',)
```

`MaterializedViewManager` also accepts a database URL (`sqlite:///app.db`, a
SQLite file path, `postgresql://user:pass@host/db`, `mysql://...`,
`mariadb://...`) or an existing DB-API connection; see
[Transactions and drivers](../GUIDE.md#transactions-and-drivers) for which drivers work.
Other public methods: `sync_views()` (declarative reconciliation of a set of
definitions, optionally `prune_removed=True`), `drop_view()`, `planned_drop()`,
`diff_views()`,
`check_schema_drift()`, `repair_view()`, `apply_schema_ddl()`,
`backfill_incrementally()`, `bulk_changes()`, `get_catalog()` and the static
`configure_sqlite_connection()`. To generate SQL without a connection, use
`generate_materialized_view(schemas, view_sql, dialect=...)` with
`parse_table_schema(create_table_sql)` and `plan.render_sql_script()`.

## Bulk changes

`with manager.bulk_changes(view_names=None, use_shadow_swap=False,
drop_triggers=False):` runs DML on the manager's connection in one
manager-owned transaction.

On PostgreSQL it suspends nothing: the statement-level triggers maintain every
view once per statement during the block, which is faster than suspending and
repopulating (see [PostgreSQL maintenance](../GUIDE.md#postgresql-maintenance)). Only the
transaction contract below applies; `use_shadow_swap` and `drop_triggers` are
refused with `ValueError` before any SQL, and `view_names` is only checked for
unknown names.

On SQLite and MySQL/MariaDB it is an optional, Python-only optimisation for
large loads: it suspends per-row maintenance of the named views (all
registered views by default) while the block runs, then repopulates each of
them from the source tables. The block,
the refresh and any trigger DDL run in one manager-owned transaction: it is
committed when the block exits normally and rolled back on any exception
(including `KeyboardInterrupt`), which also restores the original maintenance
objects. Like the lifecycle methods, `bulk_changes()` raises
`TransactionOwnershipError` before executing any SQL when the connection
already has an open transaction or its driver does not report transaction
state; it opens its transaction explicitly (`BEGIN IMMEDIATE` on SQLite,
`START TRANSACTION` on MySQL/MariaDB also for autocommit connections; a
PostgreSQL autocommit connection is switched off and back).

On SQLite and MySQL/MariaDB maintenance is suspended only for that transaction
or session, never globally:

- MySQL/MariaDB: a session variable, DML only. `use_shadow_swap` and
  `drop_triggers` need DDL that commits implicitly and are refused with
  `ValueError` before any SQL. The variable suspends every registered view, so
  `view_names` must include all of them; it is cleared before the commit.
  The session flag (`@__matview_skip_triggers`) suspends maintenance only
  while the session also holds the per-connection named lock
  `__matview_bypass:<connection id>` that `bulk_changes()` takes for its block;
  a session that only sets the flag is maintained. This guards against
  accidental bypass (a stale flag on a pooled connection, copied code); it is
  not a security boundary or access control: any session that takes that lock
  as well bypasses maintenance.
- SQLite: the maintenance triggers are dropped and recreated inside the
  `BEGIN IMMEDIATE` transaction, which blocks other writers.

`use_shadow_swap=True` (SQLite) builds the new contents in shadow
tables and swaps them in. Unknown view names, and a `view_names` subset that
would leave other views unmaintained, are refused before the block runs.

```python run
import sqlite3
from matview import MaterializedViewManager, TransactionOwnershipError

conn = MaterializedViewManager.configure_sqlite_connection(sqlite3.connect(":memory:"))
conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL, amount INTEGER NOT NULL) STRICT")
manager = MaterializedViewManager(conn)
manager.register_view("CREATE VIEW totals AS SELECT customer_id, SUM(amount) AS total FROM orders GROUP BY customer_id")

conn.execute("INSERT INTO orders VALUES (1, 1, 10)")  # the caller's transaction is open
try:
    with manager.bulk_changes():
        pass
except TransactionOwnershipError:
    print("refused while the caller's transaction is open")
conn.commit()

try:
    with manager.bulk_changes():
        conn.execute("INSERT INTO orders VALUES (2, 1, 5)")
        raise RuntimeError("fails mid-block")
except RuntimeError:
    pass
print(conn.execute("SELECT * FROM totals").fetchall())
print(conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger'").fetchone()[0] > 0)
```

```text output
refused while the caller's transaction is open
[(1, 10)]
True
```

```python run
import sqlite3
from matview import MaterializedViewManager

conn = MaterializedViewManager.configure_sqlite_connection(sqlite3.connect(":memory:"))
conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL, amount INTEGER NOT NULL) STRICT")
manager = MaterializedViewManager(conn)
manager.register_view("""CREATE VIEW customer_totals AS
    SELECT customer_id, SUM(amount) AS total FROM orders GROUP BY customer_id""")

with manager.bulk_changes(["customer_totals"]):
    conn.executemany("INSERT INTO orders VALUES (?, ?, ?)", [(i, i % 2, i) for i in range(1, 1001)])
print(conn.execute("SELECT * FROM customer_totals ORDER BY customer_id").fetchall())
```

```text output
[(0, 250500), (1, 250000)]
```

Failures are raised, never suppressed:

- Any failure in setup, the block, the refresh or the restoration of
  maintenance rolls everything back and is raised. If the connection's state
  cannot be restored (the rollback fails, or the MySQL/MariaDB bypass variable
  cannot be cleared) the connection is closed, so nothing half-done is
  committed and no session keeps skipping maintenance, and
  `BulkChangesConnectionError` is raised; the manager then refuses every later
  operation.
- The block must leave transaction control to the manager. A block that
  commits or rolls back the connection itself is detected: its later work is
  rolled back, then `BulkChangesTransactionError` is raised. On SQLite and
  MySQL/MariaDB maintenance is first restored and the views are refreshed in a
  new transaction (on PostgreSQL nothing was suspended). If that recovery
  fails, `BulkChangesRecoveryError` (a subclass) is raised and its
  `view_names` lists the views left stale by the work the block committed;
  repair them with `repair_view()`. Only where their maintenance triggers are
  also missing (SQLite) do `check_schema_drift()` and `sync_views()` report
  them (as `"triggers_missing"`, rebuilt by `repair_view()`); with the session
  bypass (MySQL/MariaDB) stale contents are not detectable by the drift check, so `view_names` is the
  only record.

Inside the block, lifecycle methods (`register_view`, `sync_views`,
`drop_view`, `apply_schema_ddl`, `repair_view`, `backfill_incrementally`) are
refused with `TransactionOwnershipError`; read methods join the block's
transaction. The refresh takes over an incremental backfill's watermark like
`repair_view()`: a running backfill stops at its next batch, and an
interrupted one is recorded as complete.

On SQLite and MySQL/MariaDB the set of registered views is fixed while a block
is open, and other sessions wait as follows (PostgreSQL takes no such lock):

- MySQL/MariaDB: the catalog is read with a locking read (`LOCK IN SHARE
  MODE`), so other sessions' `register_view` and backfill watermark updates
  wait up to `innodb_lock_wait_timeout` (and then fail with a lock-wait
  timeout) or are chosen as InnoDB deadlock victims.
- SQLite: the writer reservation of `BEGIN IMMEDIATE` serializes everything.

The catalog is checked again at refresh time; if it nevertheless changed, the
block is rolled back.

On PostgreSQL with the default session bypass (`drop_triggers=False`),
concurrent writers that commit during the refresh can be missed because the
refresh does not lock source tables (see
[Concurrency notes](../GUIDE.md#concurrency-notes)). Other known limitations:

- On MariaDB with `innodb_snapshot_isolation` (on by default in 12.3), a
  block that only reads with a consistent snapshot can make the refresh fail
  with error 1020 when a concurrent writer has committed; the bulk is rolled
  back cleanly, not left divergent.
- Views registered by another manager (a different `object_prefix`/catalog)
  are also suspended by the session bypass but are not refreshed.
- Participation in a caller's transaction through savepoints is not offered.

See
[Make `bulk_changes()` Fail-Closed, Exception-Safe and Transaction-Ownership-Safe](../TODO.md)
for the remaining work.

## Limitations, strictness and plan diagnostics

The CLI flags map to keyword arguments of `MaterializedViewManager(...)`,
`register_view`, `sync_views`, `diff_views` and `generate_materialized_view(s)`:
`--ignore-limitations` is `ignore_limitations=True`, `--accept-limitation CODE`
is `accept_limitations=[CODE, ...]`, `--strict` is `strict=True`,
`--object-prefix` is `object_prefix=`, `--index` is `indexes=`,
`--no-sqlite-without-rowid` is `sqlite_without_rowid=False`,
`--sqlite-strict-backing` is `sqlite_strict_backing=True`. The refusals are
exceptions: `ValueError` for invalid input, `StrictCompilationError`,
`UnsupportedMaterializedViewError` (a `ValueError`, also with
`ignore_limitations=True`) and `EngineLimitationError` (its `limitations` carry
the codes). The codes a view was installed with are stored in its catalog row;
later `register_view()`, `sync_views()`, `repair_view()` and `bulk_changes()`
reuse them (an explicit `accept_limitations` replaces them), and
`repair_view()` never overrides a per-code limitation that is not stored with
the view: it raises `EngineLimitationError`, and `check_schema_drift()` reports
the view as `invalid`.

A plan reports what `diff` prints: `plan.strategy` (the `Strategy:` line, with
`plan.strategy.value`), `plan.diagnostics` (`selection_reason`,
`fallback_reason`, `details` with the base-index recommendations and
performance notes), `plan.strategy_diagnostics` (the announced
`MatviewDiagnosticWarning` payloads, including the `NOTE` recommendations that
are never warnings, which are also logged at INFO on the `matview` logger) and
`plan.recommended_base_indexes`.

```python run
import warnings
from matview import EngineLimitationError, generate_materialized_view, parse_table_schema

schemas = parse_table_schema(
    "CREATE TABLE events (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, n INTEGER NOT NULL) STRICT"
)
view = "CREATE VIEW kind_totals AS SELECT kind, SUM(n) AS total FROM events GROUP BY kind"

for dialect in ("sqlite", "mysql"):
    try:
        plan = generate_materialized_view(schemas, view, dialect=dialect)
        print(dialect, "ok:", plan.strategy.value)
    except EngineLimitationError as exc:
        print(dialect, "refused:", [lim.code for lim in exc.limitations])

with warnings.catch_warnings(record=True) as caught:
    warnings.simplefilter("always")
    plan = generate_materialized_view(schemas, view, dialect="mysql", ignore_limitations=True)
print("mysql with ignore_limitations:", plan.strategy.value, caught[0].category.__name__)
```

```text output
sqlite ok: algebraic_delta
mysql refused: ['MYSQL_NO_TRUNCATE_TRIGGER']
mysql with ignore_limitations: algebraic_delta EngineLimitationWarning
```

## Transactions and drivers

Registration on PostgreSQL, MySQL and MariaDB stores every output column with
the type and collation the server gives the original view. The server binds the
definition on a second connection that matview owns, opened with the
parameters of the caller's connection: psycopg2 and PyMySQL are read back
automatically. A raw psycopg3, mysqlclient or mysql-connector connection (or
any other driver) cannot be read back: pass
`MaterializedViewManager(conn, bind_connect=<callable returning a new
connection to the same database>)`, else registration is refused with that
remedy. The session settings that change what the original view computes
(PostgreSQL `search_path`, `TimeZone`, ...; MySQL/MariaDB `sql_mode`,
collations, `div_precision_increment`, the default database) are read from the
registering connection while it is idle and are frozen into the stored types at
registration: a later change of a setting does not retype the stored columns,
re-register the view to adopt it. PostgreSQL binds with a view in a
transaction that is rolled back (a TEMP view; a plain view where the role lacks
`TEMP` on the database, which needs `CREATE` on the first schema of the
`search_path`); MySQL/MariaDB with a short-lived view (`CREATE VIEW` and `DROP`
on the database). `generate_materialized_view` given such a
connection binds the same way, whatever the connection's autocommit mode.

Lifecycle operations own their transaction or refuse. Construction (catalog
initialization), `register_view`, `sync_views`, `drop_view`,
`apply_schema_ddl`, `repair_view` and `backfill_incrementally` execute DDL and
commit their own transactions. Before executing any SQL they raise
`TransactionOwnershipError` if the connection already has an open transaction
(commit or roll back your own work first; on MySQL/MariaDB their DDL would
otherwise commit it implicitly) or if the driver does not report its
transaction state. Read-only methods (`get_catalog`, `fetch_schema`,
`check_schema_drift`, `diff_views`) join an open caller transaction without
ending it. `bulk_changes()` follows the same contract (refusal before any SQL,
then one manager-owned transaction; see [Bulk changes](#bulk-changes) (Python only for now)).

MySQL/MariaDB with `autocommit=0` (PyMySQL's default): the server reports a
transaction only after a write, so a caller's implicit read-only transaction (a
consistent snapshot, or row locks from `SELECT ... FOR UPDATE`) looks idle.
Read-only methods never end it (they join it, and the metadata locks their
`information_schema` reads take are held until the caller commits or rolls
back; with `autocommit=1` they leave nothing open). Lifecycle methods and
`bulk_changes()` cannot tell such a transaction from an idle connection: they
take ownership and commit or roll it back, which releases its locks and
snapshot (no caller writes are affected: a written transaction is detected and
refused). Supported usage on MySQL/MariaDB is `autocommit=1`, or ending your
own transaction before calling a lifecycle method or `bulk_changes()`.
Detecting implicit read transactions (`information_schema.innodb_trx` is a
cached snapshot refreshed at most every 100 ms; `performance_schema` is off by
default on MariaDB) was evaluated and rejected as unreliable.

```python run
import sqlite3
from matview import MaterializedViewManager, TransactionOwnershipError

conn = MaterializedViewManager.configure_sqlite_connection(sqlite3.connect(":memory:"))
conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL)")
manager = MaterializedViewManager(conn)

conn.execute("INSERT INTO t VALUES (1, 1)")  # sqlite3 opens a transaction here
try:
    manager.register_view("CREATE VIEW g_counts AS SELECT g, COUNT(*) AS n FROM t GROUP BY g")
except TransactionOwnershipError:
    print("refused while the caller's transaction is open")
conn.commit()
manager.register_view("CREATE VIEW g_counts AS SELECT g, COUNT(*) AS n FROM t GROUP BY g")
print(conn.execute("SELECT * FROM g_counts").fetchall())
```

```text output
refused while the caller's transaction is open
[(1, 1)]
```

| Driver | Status |
| --- | --- |
| `sqlite3` (standard library) | Supported, tested. Must use the default legacy transaction control (`isolation_level=None` is fine); Python 3.12+ `autocommit=True/False` connections are refused. |
| APSW | Supported, tested in the APSW CI job (raw APSW connections are committed with `COMMIT`). |
| psycopg2 | Supported, tested natively. A connection in autocommit mode gets one explicit transaction per operation and autocommit back afterwards. |
| PyMySQL | Supported, tested natively. |
| mysql-connector-python | Accepted (it reports `in_transaction`); not exercised against a server in CI. |
| pg8000, mysqlclient (`MySQLdb`) | Refused with `TransactionOwnershipError`: they do not report transaction state. |
| psycopg 3 | Not supported: schema introspection fails (known issue). |

## Incremental backfill

By default `register_view()` populates the view with one `INSERT ... SELECT` in
the same transaction that installs it.

`incremental_backfill=True` (with `batch_size=`, and an optional
`on_progress(batches_done, keys_covered)` callback) installs the triggers and
then folds the existing rows in primary-key ranges, committing each batch. A
watermark in the catalog makes the triggers ignore rows that the backfill has
not reached yet, so writes can continue during the backfill. View shapes that
cannot use primary-key ranges (group-key or offset batches) run the backfill in
a snapshot (`REPEATABLE READ` on PostgreSQL and MySQL/MariaDB, a savepoint on
SQLite) instead. While a primary-key-range backfill runs, readers see a
partially populated view.

A backfill fails closed. If it stops after committing progress, the original
exception propagates, the watermark stays at the last committed batch (so the
view is incomplete but not double-counted), and nothing resumes it: a later
`backfill_incrementally()` for that view raises `BackfillInterruptedError`,
and `check_schema_drift()` / `sync_views()` report `backfill_incomplete`. Repair
with `repair_view()`, `register_view(..., force_rebuild=True)` or `drop_view()`
followed by `register_view()`:

```python run
import sqlite3
from matview import MaterializedViewManager, BackfillInterruptedError

conn = MaterializedViewManager.configure_sqlite_connection(sqlite3.connect(":memory:"))
conn.execute("CREATE TABLE readings (id INTEGER PRIMARY KEY, sensor INTEGER NOT NULL, value INTEGER NOT NULL) STRICT")
conn.executemany("INSERT INTO readings VALUES (?, ?, ?)", [(i, i % 3, i) for i in range(1, 101)])
conn.commit()
manager = MaterializedViewManager(conn)
VIEW = """CREATE VIEW sensor_totals AS
          SELECT sensor, COUNT(*) AS n, SUM(value) AS total FROM readings GROUP BY sensor"""

def stop_after_two_batches(batches_done, keys_covered):
    if batches_done == 2:
        raise KeyboardInterrupt  # simulate a crash after two committed batches

try:
    manager.register_view(VIEW, incremental_backfill=True, batch_size=25,
                          on_progress=stop_after_two_batches)
except KeyboardInterrupt:
    pass
print(manager.check_schema_drift())

plan = manager.diff_view(VIEW, incremental_backfill=True).plan
try:
    manager.backfill_incrementally(plan, batch_size=25)
except BackfillInterruptedError:
    print("resume refused")

print(manager.repair_view("sensor_totals"))
print(manager.check_schema_drift())
print(conn.execute("SELECT * FROM sensor_totals ORDER BY sensor").fetchall() ==
      conn.execute("SELECT sensor, COUNT(*), SUM(value) FROM readings GROUP BY sensor ORDER BY sensor").fetchall())
```

```text output
{'sensor_totals': 'backfill_incomplete'}
resume refused
{'sensor_totals': 'repaired'}
{'sensor_totals': 'ok'}
True
```

`register_view(populate=False)` installs the triggers without populating the
view. The standalone SQL that the CLI generates with `--incremental-backfill`
(no `--apply`) does not include the watermark protocol or the catalog at all:
run it with writes to the source tables stopped. Remaining known exclusions:
[Fail-Closed Incremental Backfill (no silent missing or double-counted rows after a failed backfill)](../TODO.md).

## Replacement, schema changes and repair

- `register_view(..., force_rebuild=True)`, `sync_views()` with a changed
  definition, and a rebuilding `repair_view()` replace a published view. On
  SQLite and PostgreSQL this is atomic: the old view stays readable and is
  restored if anything fails. Where that is impossible (MySQL/MariaDB, whose
  DDL commits implicitly, and replacements populated with
  `incremental_backfill=True`), replacing a complete view raises
  `UnsafeReplacementError` before changing anything; `sync_views()` checks all
  requested views first. Replace it explicitly with `drop_view()` then
  `register_view()`; readers then see the view disappear and refill. A view
  whose backfill is incomplete can always be rebuilt.
- `drop_view(name)` (the CLI `drop` command, see
  [Dropping a view](../GUIDE.md#dropping-a-view)) drops what the catalog records
  for one view and returns whether it was registered. `planned_drop(name)`
  returns the same list of `DropObject` items (`kind`, `name`, `sql`), or `None` when
  the view is not registered, and raises `UnsafeDropError` when the drop is
  refused; `drop_view(name, expected_objects=planned)` raises `UnsafeDropError`
  if the objects to drop changed since that list was reviewed (the CLI passes
  the list it printed). On MySQL/MariaDB, `drop_view()` fails closed unless the
  caller has global visibility privileges (`SHOW VIEW`, `TRIGGER`, `EVENT`, and
  `SHOW_ROUTINE` or `SELECT` on `*.*`, none of them revoked on a user database
  under `partial_revokes=ON`) so that dependents in other databases
  cannot be hidden by `information_schema`.
- `apply_schema_ddl(ddl)` runs DDL and re-registers affected views. On
  MySQL/MariaDB it refuses (`UnsafeReplacementError`, naming the views, before
  executing anything) DDL that touches a source table of a registered view;
  there, `drop_view()` each named view, apply the DDL, and register again. Any
  change to a referenced table currently counts, even to a column the view
  does not use. After the DDL has run (and is committed), a registered view
  that is still drifted, one the DDL did not touch included, is repaired when
  its definition is unchanged (every one is attempted); `DriftAfterDdlError`
  then says the DDL was applied (do not run it again) and names each view that
  stays drifted with its remedy: a failed repair (`repair_view()` after the
  cause is fixed), a view with an unfinished backfill (left as registered:
  `repair_view()`), and on MySQL/MariaDB a complete view (`drop_view()` then
  `register_view()`).
- `check_schema_drift()` (`--check-drift`) compares each registered view with
  the live schema: `ok`, `drifted`, `invalid`, `backfill_incomplete`, or
  `triggers_missing`, `triggers_disabled` (PostgreSQL `ALTER TABLE ... DISABLE
  TRIGGER`), `triggers_modified` (maintenance/helper function body,
  `search_path`, or trigger definition altered out of band on PostgreSQL,
  SQLite, or MySQL/MariaDB),
  `triggers_out_of_order` (SQLite: a user trigger created after registration
  that writes a source table or uses `RAISE(FAIL)`/`RAISE(IGNORE)` fires before
  the maintenance trigger, because SQLite fires the newest trigger first),
  `triggers_orphaned` when maintenance triggers are gone, disabled, modified,
  preceded or attached to a renamed/detached table or partition, or
  `partitions_changed` ("may be stale") when a PostgreSQL or MySQL/MariaDB
  source table's partition tree or partition identities changed out of band
  (e.g. `DROP` or `DETACH` followed by `DROP` of a partition, partition
  rename/bound change on PostgreSQL, or `DROP`/`TRUNCATE`/`EXCHANGE` of a
  partition and data-preserving rebuilds such as
  `ADD`/`REORGANIZE`/`REBUILD`/`OPTIMIZE PARTITION`, `OPTIMIZE TABLE`,
  `ALTER ... ENGINE=InnoDB`, or `REMOVE PARTITIONING` on MySQL/MariaDB (note:
  `REMOVE PARTITIONING` on a keyless MariaDB source changes the view signature
  and reports `drifted`, requiring `drop_view()` then `register_view()`); on
  MySQL/MariaDB, `TRUNCATE`/`EXCHANGE PARTITION` identity tracking requires
  global `PROCESS` privilege to read `information_schema.INNODB_TABLES`—if
  `PROCESS` is granted after registration, run an authorized `repair_view()`
  to capture the identity baseline; `repair_view()` rebuilds/repopulates them). SQLite reports `unique_index_added` when a
  unique index was added to a source table after registration: the view is
  drifted and its UPDATE writer guard does not cover the new unique columns
  until `repair_view()` (or `apply_schema_ddl()`, which creates the index and
  repairs in one step).
  MySQL/MariaDB also report `triggers_out_of_order` for a multi-source view
  when a user trigger on one source, placed before the maintenance trigger
  with `PRECEDES`, writes another source. There `repair_view()` only
  repopulates and `register_view(..., force_rebuild=True)` is refused
  (`UnsafeReplacementError`): run `drop_view()` and then `register_view()`,
  which places the new maintenance triggers first. (PostgreSQL reconciles
  such writes in its multi-source statement maintenance.)
  `diff_views()` / `matview diff` shows what a registration would change.
- `repair_view(name=None)` (`--repair`) repopulates (or rebuilds after drift)
  each view in its own transaction; there is no all-view atomicity (see
  [Concurrency notes](../GUIDE.md#concurrency-notes) for locking and isolation details).

## SQLite writer connections

Call `MaterializedViewManager.configure_sqlite_connection(conn)` on every
SQLite connection that writes source tables (for example in a connection-pool
hook). It enables and verifies the connection-local `PRAGMA recursive_triggers
= ON`, without which `INSERT OR REPLACE` / `REPLACE` does not fire `DELETE`
triggers for the rows it replaces, and the materialized view silently keeps
them. The manager configures only its own connection; nothing enforces this on
other connections. Prefer `INSERT ... ON CONFLICT (...) DO UPDATE` where update
semantics are intended.

```python run
import sqlite3
from matview import MaterializedViewManager

writer = MaterializedViewManager.configure_sqlite_connection(sqlite3.connect(":memory:"))
print(writer.execute("PRAGMA recursive_triggers").fetchone())
```

```text output
(1,)
```


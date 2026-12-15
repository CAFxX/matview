# Example: counting events per second, minute, hour and day

> Status: executed and checked. The SQL on this page is the SQL that `test_example_event_counting.py` registers on SQLite, PostgreSQL, MySQL and MariaDB and compares with the live query (see [How this page is tested](#how-this-page-is-tested)). The `sqlite3` blocks also run in `test_readme_examples.py`.

You record page views in one table and want to know how many views each page got per second, per minute, per hour and per day, always current and cheap to read. Create one ordinary `GROUP BY` view per interval and let matview maintain them:

| View | Columns |
| --- | --- |
| `views_per_second`, `views_per_minute`, `views_per_hour`, `views_per_day` | `page`, `bucket` (the start of the interval), `views` (the number of events) |

Each code block below is headed `file=NAME` in its info string, which GitHub does not display: save each block under that name (or copy it straight into your client) to follow along. The SQLite demo needs SQLite 3.38 or newer (`unixepoch()`; the `STRICT` tables need 3.37).

The four views differ only in how the interval start is computed, and that expression is what depends on the engine: each engine below uses a column type and an expression whose result does not depend on the session time zone or on any other session setting, so the stored counters equal what the live query returns when you read them from any session ([The guarantee](../../GUIDE.md#the-guarantee)). Everything else (registering, checking, DML) is identical. All four views are maintained incrementally (`algebraic_delta`, tier 1) on every engine below.

## Schema and views

### SQLite

Store the event time as Unix seconds in an `INTEGER` column (UTC). An interval start is then integer arithmetic, which no setting can change. The index is not optional: see [Deletes, updates and the index](#deletes-updates-and-the-index).

```sql file=sqlite.schema.sql
CREATE TABLE page_views (
    id        INTEGER PRIMARY KEY,
    page      TEXT NOT NULL,
    viewed_at INTEGER NOT NULL,
    user_id   INTEGER
) STRICT;
CREATE INDEX page_views_page_viewed_at ON page_views (page, viewed_at);
```

```sql file=sqlite.views.sql
CREATE VIEW views_per_second AS
SELECT page, viewed_at AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;

CREATE VIEW views_per_minute AS
SELECT page, viewed_at / 60 * 60 AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;

CREATE VIEW views_per_hour AS
SELECT page, viewed_at / 3600 * 3600 AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;

CREATE VIEW views_per_day AS
SELECT page, viewed_at / 86400 * 86400 AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;
```

Integer division truncates toward zero, so a time before 1970 (a negative value) lands in the bucket above it; the views still equal the live query, which computes the same expression.

If the time is ISO-8601 text, use `strftime` and keep the stored value from ever being read as a clock keyword. A stored `'now'`, `'subsec'` or `'subsecond'` reads the clock when the live view is read (a stored `'localtime'` reads nothing and gives `NULL`), so the unguarded form is refused with `SQLITE_DATA_DEPENDENT_CLOCK`; appending a space turns every such keyword into `NULL` and changes no valid timestamp:

```sql file=sqlite-text.refused.sql
CREATE VIEW views_per_minute AS
SELECT page, strftime('%Y-%m-%d %H:%M:00', viewed_at) AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;
```

```sql file=sqlite-text.schema.sql
CREATE TABLE page_views (
    id        INTEGER PRIMARY KEY,
    page      TEXT NOT NULL,
    viewed_at TEXT NOT NULL,
    user_id   INTEGER
) STRICT;
CREATE INDEX page_views_page_viewed_at ON page_views (page, viewed_at);
```

```sql file=sqlite-text.views.sql
CREATE VIEW views_per_second AS
SELECT page, strftime('%Y-%m-%d %H:%M:%S', viewed_at || ' ') AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;

CREATE VIEW views_per_minute AS
SELECT page, strftime('%Y-%m-%d %H:%M:00', viewed_at || ' ') AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;

CREATE VIEW views_per_hour AS
SELECT page, strftime('%Y-%m-%d %H:00:00', viewed_at || ' ') AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;

CREATE VIEW views_per_day AS
SELECT page, strftime('%Y-%m-%d', viewed_at || ' ') AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;
```

### PostgreSQL

Use `timestamp` (without time zone) and `date_trunc`, whose result then depends on nothing but the value. Nothing else is needed: the maintenance runs once per statement, not once per row, and needs no base-table index.

```sql file=postgres.schema.sql
CREATE TABLE page_views (
    id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    page      text NOT NULL,
    viewed_at timestamp(6) NOT NULL,
    user_id   integer
);
```

```sql file=postgres.views.sql
CREATE VIEW views_per_second AS
SELECT page, date_trunc('second', viewed_at) AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;

CREATE VIEW views_per_minute AS
SELECT page, date_trunc('minute', viewed_at) AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;

CREATE VIEW views_per_hour AS
SELECT page, date_trunc('hour', viewed_at) AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;

CREATE VIEW views_per_day AS
SELECT page, date_trunc('day', viewed_at) AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;
```

If the column is `timestamptz`, the two-argument `date_trunc` depends on the session `TimeZone` and is refused (`DATE_TRUNC('MINUTE', viewed_at)` is STABLE/session-dependent ...). Pass the zone as the third argument (PostgreSQL 12 and later) and every bucket is a fixed instant:

```sql file=postgres-tz.refused.sql
CREATE VIEW views_per_minute AS
SELECT page, date_trunc('minute', viewed_at) AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;
```

```sql file=postgres-tz.schema.sql
CREATE TABLE page_views (
    id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    page      text NOT NULL,
    viewed_at timestamptz NOT NULL,
    user_id   integer
);
```

```sql file=postgres-tz.views.sql
CREATE VIEW views_per_second AS
SELECT page, date_trunc('second', viewed_at, 'UTC') AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;

CREATE VIEW views_per_minute AS
SELECT page, date_trunc('minute', viewed_at, 'UTC') AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;

CREATE VIEW views_per_hour AS
SELECT page, date_trunc('hour', viewed_at, 'UTC') AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;

CREATE VIEW views_per_day AS
SELECT page, date_trunc('day', viewed_at, 'UTC') AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;
```

### MySQL and MariaDB

Use `DATETIME(6)` (or `DATETIME`), never `TIMESTAMP`: a `TIMESTAMP` is converted with the session `time_zone` on every read and write, which matview does not yet refuse (see [Types to avoid](#types-to-avoid)). `DATE_FORMAT` with numeric specifiers truncates the fraction and builds the interval start as text; `CAST(... AS DATETIME)` turns it back into a `DATETIME`, so the bucket has the same type in every view. `DATE()` is enough for the day. (`CAST(viewed_at AS DATETIME)` rounds instead of truncating, which would put `12:00:00.7` in the `12:00:01` bucket.)

Declare `page` with a binary collation: URL paths are case-sensitive, and only then is the displayed `page` of a group one fixed string. Under the server default (case-insensitive) collation `/Home` and `/home` are one group whose displayed spelling is whichever member the engine picks, and every delete or move has to read that group's base rows again ([Group keys](../../GUIDE.md#group-keys)). MySQL spells it `utf8mb4_0900_bin`, MariaDB `utf8mb4_nopad_bin`:

```sql file=mysql.schema.sql
CREATE TABLE page_views (
    id        BIGINT AUTO_INCREMENT PRIMARY KEY,
    page      VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NOT NULL,
    viewed_at DATETIME(6) NOT NULL,
    user_id   INT
);
```

```sql file=mariadb.schema.sql
CREATE TABLE page_views (
    id        BIGINT AUTO_INCREMENT PRIMARY KEY,
    page      VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_nopad_bin NOT NULL,
    viewed_at DATETIME(6) NOT NULL,
    user_id   INT
);
```

```sql file=mysql.views.sql
CREATE VIEW views_per_second AS
SELECT page, CAST(DATE_FORMAT(viewed_at, '%Y-%m-%d %H:%i:%s') AS DATETIME) AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;

CREATE VIEW views_per_minute AS
SELECT page, CAST(DATE_FORMAT(viewed_at, '%Y-%m-%d %H:%i:00') AS DATETIME) AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;

CREATE VIEW views_per_hour AS
SELECT page, CAST(DATE_FORMAT(viewed_at, '%Y-%m-%d %H:00:00') AS DATETIME) AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;

CREATE VIEW views_per_day AS
SELECT page, DATE(viewed_at) AS bucket, COUNT(*) AS views
FROM page_views GROUP BY page, bucket;
```

## Register, check and re-sync

`--apply` installs the triggers and backing tables and fills them from the existing rows; run it again with a changed view file to replace a view. `--schema` is only needed to create the tables. `diff` shows the strategy matview chose for every view without changing anything, and `--check-drift` reports whether each registered view still matches its tables. On MySQL and MariaDB add `--accept-limitation MYSQL_NO_TRUNCATE_TRIGGER` to every command that registers a view (those engines fire no triggers for `TRUNCATE`: use `DELETE FROM`).

```sh run
python3 matview_sync.py --db events.db --schema sqlite.schema.sql --view sqlite.views.sql --apply > /dev/null
python3 matview_sync.py diff --db events.db --view sqlite.views.sql --json | grep -o '"strategy": "[a-z_]*"' | sort -u
python3 matview_sync.py --db events.db --check-drift
```

```text output
"strategy": "algebraic_delta"
{
  "views_per_day": "ok",
  "views_per_hour": "ok",
  "views_per_minute": "ok",
  "views_per_second": "ok"
}
```

```sh no-run
# PostgreSQL
python3 matview_sync.py --db postgresql://USER:PASSWORD@HOST/DB --schema postgres.schema.sql --view postgres.views.sql --apply
# MySQL or MariaDB
python3 matview_sync.py --db mysql://USER:PASSWORD@HOST/DB --schema mysql.schema.sql --view mysql.views.sql --apply --accept-limitation MYSQL_NO_TRUNCATE_TRIGGER
```

## Keeping them equal: inserts, late events, deletes, updates, bulk loads, rollbacks

The demo script exercises every kind of change a page-view table sees and the four views follow all of them inside the writing transaction: an insert, a late-arriving event (one that belongs to a bucket that already has a count), a delete, an update that moves an event to another page, an update that moves it to another day, a bulk insert of many buckets in one statement, a rolled-back transaction, and a retention delete.

```sql file=sqlite.demo.sql
INSERT INTO page_views (page, viewed_at, user_id) VALUES
    ('/home',    unixepoch('2024-03-01 12:00:00'), 7),
    ('/home',    unixepoch('2024-03-01 12:00:05'), 8),
    ('/home',    unixepoch('2024-03-01 12:00:59'), 7),
    ('/pricing', unixepoch('2024-03-01 12:00:00'), 9),
    ('/home',    unixepoch('2024-03-01 13:00:00'), 7);
-- A late-arriving event lands in a bucket that already has a count.
INSERT INTO page_views (page, viewed_at, user_id) VALUES ('/home', unixepoch('2024-03-01 12:00:10'), 9);
-- Delete one event, move another to a different page and a third to the next day.
DELETE FROM page_views WHERE page = '/home' AND viewed_at = unixepoch('2024-03-01 12:00:05');
UPDATE page_views SET page = '/docs' WHERE page = '/pricing';
UPDATE page_views SET viewed_at = viewed_at + 86400 WHERE viewed_at = unixepoch('2024-03-01 12:00:59');
-- Bulk insert: one statement, many buckets.
INSERT INTO page_views (page, viewed_at, user_id) SELECT page, viewed_at + 172800, user_id FROM page_views;
-- A rolled-back transaction leaves no trace in the views.
BEGIN;
INSERT INTO page_views (page, viewed_at, user_id) VALUES ('/home', unixepoch('2024-03-01 12:00:00'), 1);
DELETE FROM page_views WHERE page = '/docs';
ROLLBACK;
-- Retention: deleting old events removes the buckets that no event is left in.
DELETE FROM page_views WHERE viewed_at < unixepoch('2024-03-02');
```

```sql file=postgres.demo.sql
INSERT INTO page_views (page, viewed_at, user_id) VALUES
    ('/home',    '2024-03-01 12:00:00',     7),
    ('/home',    '2024-03-01 12:00:05.250', 8),
    ('/home',    '2024-03-01 12:00:59',     7),
    ('/pricing', '2024-03-01 12:00:00',     9),
    ('/home',    '2024-03-01 13:00:00',     7);
-- A late-arriving event lands in a bucket that already has a count.
INSERT INTO page_views (page, viewed_at, user_id) VALUES ('/home', '2024-03-01 12:00:10', 9);
-- Delete one event, move another to a different page and a third to the next day.
DELETE FROM page_views WHERE page = '/home' AND viewed_at = '2024-03-01 12:00:05.250';
UPDATE page_views SET page = '/docs' WHERE page = '/pricing';
UPDATE page_views SET viewed_at = viewed_at + interval '1 day' WHERE viewed_at = '2024-03-01 12:00:59';
-- Bulk insert: one statement, many buckets.
INSERT INTO page_views (page, viewed_at, user_id) SELECT page, viewed_at + interval '2 days', user_id FROM page_views;
-- A rolled-back transaction leaves no trace in the views.
BEGIN;
INSERT INTO page_views (page, viewed_at, user_id) VALUES ('/home', '2024-03-01 12:00:00', 1);
DELETE FROM page_views WHERE page = '/docs';
ROLLBACK;
-- Retention: deleting old events removes the buckets that no event is left in.
DELETE FROM page_views WHERE viewed_at < '2024-03-02';
```

```sql file=mysql.demo.sql
INSERT INTO page_views (page, viewed_at, user_id) VALUES
    ('/home',    '2024-03-01 12:00:00',     7),
    ('/home',    '2024-03-01 12:00:05.250', 8),
    ('/home',    '2024-03-01 12:00:59',     7),
    ('/pricing', '2024-03-01 12:00:00',     9),
    ('/home',    '2024-03-01 13:00:00',     7);
-- A late-arriving event lands in a bucket that already has a count.
INSERT INTO page_views (page, viewed_at, user_id) VALUES ('/home', '2024-03-01 12:00:10', 9);
-- Delete one event, move another to a different page and a third to the next day.
DELETE FROM page_views WHERE page = '/home' AND viewed_at = '2024-03-01 12:00:05.250';
UPDATE page_views SET page = '/docs' WHERE page = '/pricing';
UPDATE page_views SET viewed_at = viewed_at + INTERVAL 1 DAY WHERE viewed_at = '2024-03-01 12:00:59';
-- Bulk insert: one statement, many buckets.
INSERT INTO page_views (page, viewed_at, user_id) SELECT page, viewed_at + INTERVAL 2 DAY, user_id FROM page_views;
-- A rolled-back transaction leaves no trace in the views.
START TRANSACTION;
INSERT INTO page_views (page, viewed_at, user_id) VALUES ('/home', '2024-03-01 12:00:00', 1);
DELETE FROM page_views WHERE page = '/docs';
ROLLBACK;
-- Retention: deleting old events removes the buckets that no event is left in.
DELETE FROM page_views WHERE viewed_at < '2024-03-02';
```

Run it with any client (on SQLite every writing connection must set `PRAGMA recursive_triggers = ON`; the views then reflect each statement as it commits):

```sh run
sqlite3 events.db "PRAGMA recursive_triggers = ON; $(cat sqlite.demo.sql)"
sqlite3 events.db "SELECT page, datetime(bucket, 'unixepoch') AS minute, views FROM views_per_minute ORDER BY page, bucket"
```

```text output
/docs|2024-03-03 12:00:00|1
/home|2024-03-02 12:00:00|1
/home|2024-03-03 12:00:00|2
/home|2024-03-03 13:00:00|1
/home|2024-03-04 12:00:00|1
```

The views equal the live query over the base table (symmetric difference of the two result sets, here for the minute view):

```sh run
sqlite3 events.db "SELECT (SELECT COUNT(*) FROM (SELECT page, viewed_at / 60 * 60 AS bucket, COUNT(*) AS views FROM page_views GROUP BY page, bucket EXCEPT SELECT page, bucket, views FROM views_per_minute)) + (SELECT COUNT(*) FROM (SELECT page, bucket, views FROM views_per_minute EXCEPT SELECT page, viewed_at / 60 * 60 AS bucket, COUNT(*) AS views FROM page_views GROUP BY page, bucket))"
```

```text output
0
```

```sh no-run
# PostgreSQL and MySQL/MariaDB: the same script, any client
psql "$DATABASE_URL" -f postgres.demo.sql
mysql -u USER -p DB < mysql.demo.sql
```

## How each view is maintained

`diff` and `--json` report the strategy the planner chose and why. For each of the four views on SQLite (and, asserted by the test, on PostgreSQL, MySQL and MariaDB) it is:

```sh run
python3 matview_sync.py diff --db events.db --view sqlite.views.sql | sed -n '3,5p'
```

```text output
[NOOP] views_per_second
  Strategy: algebraic_delta (Tier 1 (single))
  Selection Reason: Tier 1 algebraic delta maintenance: single-table O(1) incremental aggregates.
```

`algebraic_delta` (tier 1) means each change to `page_views` adjusts only the affected `(page, bucket)` counter rows, never the whole table; no view falls back to a full refresh. What that costs per change differs by engine:

| Engine | What runs per change | Cost class |
| --- | --- | --- |
| SQLite | A row trigger per inserted, deleted or updated event: one upsert (`views = views + 1`) per view; a delete decrements and removes a counter that reaches 0. A delete or a move also re-reads one event of the group from `page_views` to keep the stored key identical to the live one (the index above serves it). | per row, 1 write per view (2 for a move) |
| PostgreSQL | One statement trigger per `INSERT`/`UPDATE`/`DELETE`: the statement's events are summed per `(page, bucket)` from the transition table and applied as one sorted `INSERT ... ON CONFLICT DO UPDATE` per view; no base-table read. | per statement, 1 write per distinct bucket per view |
| MySQL, MariaDB | A row trigger per event, like SQLite: one upsert per view, a decrement and removal on delete. A delete or a move reads base rows only when a group key has several spellings, which the binary collation above rules out. | per row, 1 write per view (2 for a move) |

Two things follow for how you write: a per-day counter row is rewritten by every event of that page and day, and a bulk load pays one counter write per event on SQLite and MySQL/MariaDB but one per distinct bucket per statement on PostgreSQL.

## Measured costs and limits

These numbers were measured once on one machine (a Docker VM with a Python client; SQLite 3.46.1, PostgreSQL 18.7, MySQL 8.4.13, MariaDB 11.8.9) and show orders of magnitude, not guarantees; the behaviours (who waits, which rows vanish) are asserted by the test.

### Hot buckets: writers of the same page and interval wait for each other

A counter row is locked by the first change that touches it and stays locked until that transaction ends, so two transactions that count an event of the same page in the same minute, hour or day wait for each other, while transactions on different pages do not (checked with independent sessions and each engine's own lock-wait evidence). The per-day counter of a page is one hot row for the whole day, so the throughput of a hot page is bounded by how long a commit takes. Single-row autocommit inserts, 4 concurrent writers, median of 3 runs of 600 to 800 inserts per writer, commits per second:

| Engine | Same page and bucket | Different pages | No views (plain table) |
| --- | --- | --- | --- |
| PostgreSQL 18 (`synchronous_commit` on) | 166 | 326 | 588 |
| MySQL 8.4 (default: binary log on, `sync_binlog = 1`) | 86 | 169 | 178 |
| MariaDB 11.8 (default: binary log off) | 388 | 402 | 569 |

Keep transactions that count events short, and spread the writers over pages where you can. A transaction that counts events of two pages and another that does so in the opposite order deadlock: the engine aborts one of them (PostgreSQL SQLSTATE `40P01`, MySQL and MariaDB error 1213) and the application retries it. The test provokes exactly that crossing on PostgreSQL 18, MySQL 8.4 and MariaDB 11.8, where one writer was the deadlock victim each time; the views equal their definitions afterwards.

### Bulk loads

One statement that inserts many events pays per statement on PostgreSQL (the events are summed per `(page, bucket)` and each counter is written once) and per event on SQLite, MySQL and MariaDB. A 200,000-event `INSERT ... SELECT` over three days took 11.4 s with the four views and 0.6 s without them on PostgreSQL; a 39,830-event one took 8.2 s against 0.18 s on MySQL. For a large backfill, register the views afterwards (`--apply` fills them from the existing rows with one aggregate query per view).

### Storage grows with distinct (page, interval) pairs

A view stores one row per `(page, bucket)` that has at least one event, so the per-second view is about as large as the event table when events are spread thinly, and the coarse views are tiny. 200,000 events on 50 pages over three days (PostgreSQL 18):

| Table | Rows | Size |
| --- | --- | --- |
| `page_views` | 200,000 | 17.9 MB |
| `views_per_second` | 198,446 | 57.3 MB |
| `views_per_minute` | 130,172 | 35.7 MB |
| `views_per_hour` | 3,600 | 1.5 MB |
| `views_per_day` | 150 | 2.0 MB |

(60,000 events in the same shape on MySQL 8.4: 59,863 / 52,372 / 3,600 / 150 rows.) Keep a per-second view only when you read it: it costs a write and a row per event.

### Deletes, updates and the index

A bucket whose count reaches zero is removed, so deleting old events (retention) removes their buckets: after deleting the first of three days, the views above hold 131,900 / 86,544 / 2,400 / 100 rows. Deleting 67,044 events with the four views took 4.0 s on PostgreSQL, which reads no base rows to do it.

SQLite and MySQL/MariaDB maintain a delete or a move row by row. On SQLite, a delete or a move also reads one event of the affected group from `page_views` to keep the stored interval start identical to the one the live view returns, so the `(page, viewed_at)` index in the schema above is what keeps it cheap: deleting 20,061 of 60,000 events took 0.8 s with the index and 34.2 s without it. On MySQL and MariaDB the same read is needed only when the group key has several spellings, which is why the schema above declares `page` with a binary collation: deleting 20,170 of 60,000 events took 7.6 s on MySQL 8.4 that way. With the server's default case-insensitive collation (`/Home` and `/home` are one group; the displayed `page` is whichever member the engine picks) the read is needed, an index on `page` is the remedy (it is listed as `recommended_base_indexes` in `diff --json`), and the same delete took 296 s without it (about 1 ms per event with it).


## Types to avoid

- **SQLite, `TEXT` time with `strftime`:** refused with `SQLITE_DATA_DEPENDENT_CLOCK` unless a stored `'now'`, `'subsec'` or `'subsecond'` cannot reach the function; append a space as above, or store Unix seconds. `date('now')`, `datetime('now')` and the `'localtime'` and `'utc'` modifiers are refused as session-dependent (`NONDETERMINISTIC_EXPR`).
- **PostgreSQL, `timestamptz` with the two-argument `date_trunc`:** refused (`DATE_TRUNC('MINUTE', viewed_at)` is STABLE/session-dependent, with the remedy `DATE_TRUNC('day', ts, 'UTC')`).
- **MySQL, zero dates:** a table accepts a zero date (`0000-00-00`) or a zero month or day (`2024-00-10`) in a `DATETIME` under a session `sql_mode` without `NO_ZERO_DATE` and `NO_ZERO_IN_DATE`, but once the views are registered the same write fails with `ERROR 1292` on `bucket` (the triggers keep the strict mode they were created under); MariaDB 11.8 accepts it and the views equal the live query. Keep zero dates out of the column (the default `sql_mode` already rejects them); this is tracked in [TODO.md](../../TODO.md).
- **MySQL and MariaDB, `TIMESTAMP` columns:** not refused, and not exact: a `TIMESTAMP` is converted with the `time_zone` of the writing session, so a view built on one diverges from the live query read in a session with another `time_zone` ([MySQL/MariaDB TIMESTAMP conversions use the writer's `time_zone`](../../TODO.md)). Use `DATETIME`. `FROM_UNIXTIME`, `UNIX_TIMESTAMP` and `NOW()` are refused as session-dependent (`NONDETERMINISTIC_EXPR`, [limitation codes](../../GUIDE.md#limitation-codes-and-opt-ins)).
- **MySQL and MariaDB, `TIMESTAMPADD(MINUTE, TIMESTAMPDIFF(MINUTE, '1970-01-01', viewed_at), '1970-01-01')` as the bucket:** registers, but as a full refresh of the original query on every write, announced as `exact result required: falling back to strategy full refresh of the original query` (`COLLATION_KEY_FALLBACK`): use `DATE_FORMAT` as above ([Event-counting bucket expressions that fall back or cost more than they need](../../TODO.md)).

## Stacking a per-day view on the per-hour counts

A view over another materialized view is not supported: registering a per-day rollup of `views_per_hour` is refused (`ERROR: View 'views_per_day_from_hours' does not reference any known base tables.`), and nothing is installed. Define each granularity on `page_views`, as above; the four views are independent and each costs one counter write per event (PostgreSQL: per distinct bucket per statement).

```sql file=sqlite.stacked.sql
CREATE VIEW views_per_day_from_hours AS
SELECT page, bucket / 86400 * 86400 AS bucket, SUM(views) AS views FROM views_per_hour GROUP BY page, bucket / 86400 * 86400;
```

## How this page is tested

`test_example_event_counting.py` extracts every `sql file=...` block of this page (the sources of truth for the tested SQL: the page cannot drift from it), creates two databases per engine with the same base table, registers the page's views with the CLI in one and keeps the page's original view definitions in the other, applies each statement of the demo scripts and of 220 seeded random steps (inserts, multi-row and duplicate-timestamp inserts, bulk copies, deletes, updates of page and time across second/minute/hour/day boundaries, midnight, a leap day and the year boundary, no-op updates, committed and rolled-back transactions) to both, and after every step compares all four views with the original definitions: row multiplicities, values and result types exactly. The writer and reader sessions use different session time zones. It runs natively on SQLite and, with `POSTGRES_DSN` / `MYSQL_DSN`, on PostgreSQL, MySQL and MariaDB.

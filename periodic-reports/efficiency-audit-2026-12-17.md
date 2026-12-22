# Efficiency audit of the generated maintenance code, 2026-12-17

Scope: the 17 showcase views (`docs/sql-showcase/`, `scripts/sql_showcase.py`) registered live on SQLite 3.46.1, PostgreSQL 18.7, MySQL 8.4.13 and MariaDB 11.8.9 (native servers, one container at a time, 2 GB cap). Each generated trigger set was measured against the same statements on the plain tables, and for four views against a hand-written trigger set that keeps the exactness contract. SQLite, PostgreSQL and MySQL ran on matview 61102c61; MariaDB and the SQLite rechecks ran on e1c48fa9 (master at the time of writing). New items are in `TODO.md`, section "Efficiency audit 2026-12-17".

## Verdict

- **Most of the cost is in strategy choice, not in trigger code.** The six showcase views on group-scoped recompute or full refresh cost 0.3-300 ms per written row (whole-table or whole-group work for each row). Most of that is already tracked: outer-join and window delta rules, refusing plans that scan without an index, LEFT JOIN tier 1. The worst untracked case is the MySQL/MariaDB `UNION ALL` representative refresh (new P1, 5.5-14 ms per row on a 2 x 10k table).
- **On the algebraic views, trigger overhead is 2-10x the bare statement.** It splits into a fixed per-row or per-statement part (probes, brackets, guards) and avoidable rewrites (an in-group move still retracts and re-adds the row; a recompute rewrites an unchanged row).
  - Each removable part is measured below with an ablation, and the oracle (the reader view equal to the live query) held after every change.
  - Hand-written sets that keep the contract are 1.5-15x cheaper on the affected statements.
- **Already cheap or required:** `LOCK IN SHARE MODE` (no measurable cost: the same rows are locked by the DML's own subquery reads at REPEATABLE READ), the doubled MySQL column comparison (live triggers compare only the columns the view reads; below the noise), the SQLite probe on `INSERT` (required by `INSERT OR REPLACE`, about 40% of the insert overhead, sharing it is tracked), and the PostgreSQL lock-table row at REPEATABLE READ (it provides the write-write conflict a recompute needs).

Counts: 9 new TODO entries, all of them removable cost. In 3 the underlying check is needed by exactness and only its form is wasteful; in 1 (MariaDB join aggregates) the cause is not isolated yet. By engine: SQLite 5, PostgreSQL 4, MySQL 5, MariaDB 4 (cross-engine entries counted per engine). Evidence was added to 2 tracked entries.

## Method

- Harness, in [`efficiency-audit-2026-12-17/`](efficiency-audit-2026-12-17/):
  - `effbench.py`: data generator, phases, counters and oracle;
  - `ablations.py`: edits of the installed triggers;
  - `hand/<engine>/`: the hand-written sets;
  - `tab.py`, `gentab.py`, `handtab.py`: the tables;
  - `run_my.sh`: the MySQL/MariaDB run sequence;
  - `repro_*.py`: the minimal repros.

  Run them with the repository's virtualenv; `MATVIEW_ROOT` selects another checkout.
- Data: each main table has 10k or 100k rows, with N/100 groups and values from a multiplicative hash. An unread `note` column is added to the main table.
- Phases: each is its own transaction, rolled back. There are 200 single-row statements batched into one round trip (the VM round trip is 1.4 ms), and 1000-row statements:
  - `INSERT`;
  - `UPDATE` of a column the view reads ("view col");
  - `UPDATE` of the group key;
  - `UPDATE` of `note` ("unread col");
  - `DELETE`.
- Timing and checks: 3 repetitions, of which the median of the first two is timed. The last repetition collects counters and runs the oracle, a multiset comparison of `SELECT * FROM <view>` with the original query on the same state.
- Counters:
  - SQLite: VM steps (progress handler) and `total_changes`;
  - PostgreSQL: `pg_stat_xact_user_tables` deltas inside the transaction, `pg_stat_statements` (`track = all`) nested statements, buffer hits;
  - MySQL/MariaDB: `SHOW SESSION STATUS` `Handler_*` deltas, `INNODB_TRX` rows locked/modified, and `performance_schema` statement events per thread (`statement/sp/stmt`; MySQL only).
- Reads: 300 point and 100 range reads through the reader view, plus the plan of the first.
- Deviations from the showcase:
  - MySQL/MariaDB `TEXT` keys become `VARCHAR(191)`: a live `TEXT` group key fails with 1170 or falls back, see "Outside scope".
  - Two views use their native spelling on MySQL/MariaDB (`COUNT(CASE WHEN ...)` for `FILTER`, `GROUP_CONCAT(... SEPARATOR ', ')` for `STRING_AGG`).
  - Views costing more than 20 ms per row were characterised by their first phase only ("slow").
- Noise: single-row timings vary by about ±20% between runs on the shared host. The claims below rest on interleaved runs (none, generated, ablation and hand, twice) and on counters, which are deterministic.

## Generated against no matview (us per row; work counter and MV-side writes for the single-row `UPDATE` of a view column)

"→" reads "without matview → generated". The work counter is VM steps on SQLite, nested statements on PostgreSQL and trigger statements on MySQL. On MariaDB the statement counter is unavailable (0). Point reads go through the reader view.

### SQLite 3.46.1

| view | scale | INSERT 1 | UPDATE view col 1 | UPDATE group key 1 | UPDATE unread col 1 | DELETE 1 | INSERT 1000 | UPDATE 1000 | DELETE 1000 | VM ops/row (upd 1) | MV-side writes/row (upd 1) | point read us |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| account_totals | 10k | 1.4 → 6.4 | 1.0 → 5.4 | 1.0 → 5.7 | 0.9 → 3.1 | 1.0 → 2.5 | 1.0 → 3.5 | 0.1 → 2.7 | 0.1 → 0.8 | 21.0 → 337 | 0.9 | 193 → 2.9 |
| active_customer_labels | 10k | 1.4 → 4.0 | 1.2 → 4.9 | 1.1 → 4.4 | 1.1 → 5.0 | 0.9 → 2.3 | 1.0 → 3.0 | 0.1 → 2.8 | 0.1 → 0.5 | 21.0 → 209 | 0.8 | 2.9 → 3.1 |
| all_customer_emails | 10k | 1.2 → 4.5 | 1.1 → 11.5 | 1.1 → 6.3 | 0.9 → 5.2 | 0.8 → 4.5 | 0.8 → 3.0 | 0.1 → 5.7 | 0.1 → 1.9 | 18.0 → 209 | 2.5 | 358 → 310 |
| category_sales | 10k | 1.3 → 544 | 1.3 → 1105 | 1.1 → 1140 | 1.0 → 2.9 | 0.9 → 507 | 0.8 → 535 | 0.1 → 1043 | 0.1 → 460 | 22.0 → 203933 | 2.0 | 247 → 2.9 |
| customer_order_rows | 10k | 1.3 → 5215 | 1.1 → 5165 | 1.0 → 5436 | 0.9 → 6.5 | 1.6 → 4914 | 0.8 → 5423 | 0.1 → 4902 | 0.1 → 4231 | 21.0 → 232040 | 18700 | 191 → 8.6 |
| customer_order_stats | 10k | 1.5 → 7.2 | 1.1 → 6.9 | 1.5 → 11.0 | 1.6 → 7.3 | 1.1 → 3.1 | 1.1 → 3.7 | 0.1 → 3.3 | 0.1 → 1.3 | 22.0 → 275 | 1.8 | 200 → 3.0 |
| customer_totals | 10k | 1.3 → 2938 | 1.1 → 3462 | 1.0 → 3470 | 0.9 → 4.5 | 0.9 → 2881 | 0.9 → 2965 | 0.1 → 3053 | 0.1 → 2819 | 21.0 → 149892 | 1.9 | 169 → 3.2 |
| daily_event_counts | 10k | 1.2 → 5.4 | 1.0 → 5.7 | 1.0 → 5.8 | 0.9 → 4.4 | 0.9 → 2.1 | 0.8 → 3.0 | 0.1 → 2.3 | 0.1 → 0.5 | 19.0 → 183 | 2.0 | 734 → 3.3 |
| department_headcount | 10k | 1.3 → 4.5 | 1.0 → 18.3 | 1.0 → 14.2 | 1.0 → 3.0 | 0.9 → 9.6 | 0.8 → 3.5 | 0.1 → 11.5 | 0.1 → 7.3 | 22.0 → 2436 | 1.5 | 247 → 2.8 |
| department_names | 10k | 2.0 → 251 | 1.2 → 309 | 1.2 → 397 | 1.6 → 4.4 | 1.4 → 207 | 1.5 → 225 | 0.1 → 359 | 0.1 → 259 | 21.0 → 71598 | 2.0 | 153 → 2.9 |
| event_sequence | 10k | 1.9 → 5754 | 1.2 → 5522 | 1.1 → 4430 | 1.1 → 5.2 | 1.6 → 4426 | 1.4 → 5077 | 0.1 → 4604 | 0.1 → 4015 | 19.0 → 396160 | 19800 | 3525 → 140 |
| sensor_range | 10k | 1.3 → 6.3 | 1.0 → 18.4 | 1.1 → 15.3 | 0.9 → 2.9 | 0.8 → 13.7 | 1.1 → 3.1 | 0.1 → 15.5 | 0.0 → 11.6 | 21.0 → 2054 | 1.9 | 198 → 4.6 |
| team_scores | 10k | 1.4 → 424 | 1.2 → 611 | 1.3 → 1024 | 1.4 → 4.7 | 0.9 → 435 | 1.0 → 477 | 0.1 → 645 | 0.1 → 377 | 22.0 → 80725 | 200 | 8495 → 173 |
| views_per_day | 10k | 2.2 → 6.6 | 1.8 → 9.8 | 1.8 → 9.8 | 1.0 → 3.7 | 1.5 → 5.7 | 1.5 → 4.3 | 0.6 → 6.0 | 0.3 → 3.5 | 33.0 → 472 | 3.0 | 14.2 → 3.4 |
| views_per_hour | 10k | 2.3 → 6.5 | 2.3 → 12.5 | 1.9 → 11.1 | 1.0 → 3.3 | 1.4 → 7.7 | 1.7 → 4.4 | 0.7 → 6.7 | 0.3 → 3.8 | 33.0 → 819 | 3.0 | 32.3 → 8.7 |
| views_per_minute | 10k | 2.1 → 6.9 | 1.8 → 14.0 | 2.9 → 22.0 | 1.0 → 3.8 | 1.5 → 6.6 | 1.6 → 5.5 | 0.7 → 7.5 | 0.3 → 3.5 | 33.0 → 836 | 3.0 | 50.6 → 32.9 |
| views_per_second | 10k | 2.4 → 5.4 | 2.3 → 7.6 | 1.8 → 8.6 | 1.0 → 4.0 | 1.8 → 3.8 | 1.7 → 4.0 | 0.7 → 4.0 | 0.3 → 1.9 | 33.0 → 224 | 3.0 | 41.0 → 21.1 |
| account_totals | 100k | 1.9 → 5.5 | 1.6 → 9.2 | 1.8 → 10.3 | 1.7 → 3.9 | 1.5 → 4.0 | 1.0 → 3.6 | 0.1 → 3.0 | 0.1 → 1.1 | 21.0 → 341 | 1.0 | 1795 → 2.9 |
| active_customer_labels | 100k | 2.4 → 5.1 | 2.6 → 7.0 | 2.4 → 6.3 | 2.3 → 4.7 | 1.9 → 2.9 | 2.0 → 4.2 | 0.2 → 4.4 | 0.1 → 0.4 | 21.0 → 212 | 0.8 | 4.6 → 5.3 |
| all_customer_emails | 100k | 2.0 → 6.2 | 2.5 → 9.1 | 1.5 → 7.9 | 1.4 → 6.0 | 1.4 → 4.6 | 1.5 → 5.4 | 0.1 → 6.4 | 0.1 → 1.5 | 18.0 → 210 | 2.5 | 4780 → 3642 |
| customer_order_stats | 100k | 1.7 → 5.6 | 1.4 → 7.9 | 1.5 → 10.8 | 1.6 → 5.5 | 1.5 → 5.6 | 1.3 → 5.2 | 0.2 → 3.4 | 0.1 → 1.3 | 22.0 → 263 | 1.6 | 2779 → 3.0 |
| daily_event_counts | 100k | 1.3 → 4.4 | 2.0 → 6.9 | 1.5 → 5.9 | 1.6 → 4.8 | 1.4 → 2.8 | 1.1 → 3.5 | 0.1 → 4.3 | 0.1 → 0.5 | 19.0 → 184 | 2.0 | 9144 → 2.7 |
| department_headcount | 100k | 1.9 → 4.3 | 2.6 → 69.8 | 2.4 → 89.6 | 2.0 → 4.0 | 1.5 → 89.6 | 1.3 → 5.0 | 0.1 → 32.8 | 0.1 → 26.0 | 22.0 → 17835 | 1.6 | 2917 → 2.8 |
| sensor_range | 100k | 2.3 → 4.6 | 1.5 → 160 | 1.6 → 162 | 1.4 → 4.8 | 1.4 → 174 | 1.7 → 3.8 | 0.1 → 116 | 0.1 → 114 | 21.0 → 28264 | 1.9 | 1793 → 3.0 |
| views_per_day | 100k | 4.0 → 16.9 | 3.1 → 18.6 | 3.4 → 24.0 | 1.7 → 4.0 | 2.3 → 12.2 | 5.1 → 10.5 | 2.7 → 9.6 | 0.6 → 8.1 | 33.0 → 797 | 3.0 | 19.1 → 6.2 |
| views_per_hour | 100k | 4.2 → 24.2 | 4.3 → 21.5 | 4.1 → 32.7 | 1.6 → 4.1 | 2.6 → 13.7 | 4.7 → 19.9 | 3.3 → 24.5 | 0.6 → 16.3 | 33.0 → 849 | 3.0 | 39.7 → 55.2 |
| views_per_minute | 100k | 5.5 → 29.4 | 3.5 → 21.6 | 3.9 → 28.8 | 2.1 → 4.1 | 2.4 → 13.1 | 5.5 → 20.5 | 2.6 → 27.9 | 0.8 → 16.0 | 33.0 → 844 | 3.0 | 42.2 → 61.2 |
| views_per_second | 100k | 4.7 → 9.6 | 3.4 → 13.3 | 3.5 → 12.4 | 2.1 → 5.8 | 2.9 → 8.6 | 5.2 → 17.0 | 3.0 → 10.1 | 0.8 → 6.4 | 33.0 → 224 | 3.0 | 39.3 → 22.5 |

### PostgreSQL 18.7

| view | scale | INSERT 1 | UPDATE view col 1 | UPDATE group key 1 | UPDATE unread col 1 | DELETE 1 | INSERT 1000 | UPDATE 1000 | DELETE 1000 | nested stmts/row (upd 1) | MV-side writes/row (upd 1) | point read us |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| account_totals | 10k | 22.7 → 50.7 | 24.9 → 56.0 | 20.5 → 68.8 | 23.7 → 78.6 | 20.4 → 63.6 | 5.8 → 7.9 | 4.9 → 4.7 | 2.0 → 3.0 | 0.0 → 5.0 | 1.0 | 329 → 18.2 |
| active_customer_labels | 10k | 17.6 → 35.8 | 19.2 → 67.7 | 33.7 → 57.9 | 21.4 → 50.1 | 18.0 → 31.5 | 9.4 → 8.6 | 4.1 → 7.9 | 2.0 → 3.2 | 0.0 → 5.0 | 0.8 | 25.7 → 16.4 |
| all_customer_emails | 10k | 18.9 → 64.2 | 22.9 → 64.4 | 27.6 → 64.5 | 23.8 → 75.6 | 19.1 → 65.0 | 6.3 → 9.4 | 3.9 → 12.0 | 2.1 → 9.4 | 0.0 → 5.0 | 2.5 | 608 → 530 |
| category_sales | 10k | 18.2 → 58.3 | 27.4 → 94.5 | 27.7 → 104 | 20.8 → 75.2 | 22.0 → 82.0 | 6.3 → 6.8 | 4.0 → 5.5 | 1.8 → 2.7 | 0.0 → 6.0 | 2.0 | 429 → 20.2 |
| customer_order_rows | 10k | 15.4 → 26300 | 24.5 → 37740 | 20.0 → 90402 | 20.3 → 109557 | 17.9 → 94006 | 6.2 → 37.2 | 4.6 → 95.5 | 1.9 → 85.0 | 0.0 → - | - | 350 → 38.7 |
| customer_order_stats | 10k | 20.9 → 74.8 | 26.7 → 107 | 21.1 → 144 | 20.4 → 97.5 | 16.2 → 116 | 9.1 → 19.6 | 3.8 → 23.6 | 2.3 → 18.0 | 0.0 → 8.0 | 2.7 | 392 → 28.9 |
| customer_totals | 10k | 18.5 → 475 | 23.4 → 492 | 24.1 → 480 | 24.0 → 444 | 17.5 → 519 | 5.9 → 13.0 | 4.5 → 10.7 | 2.1 → 7.2 | 0.0 → 8.0 | 3.0 | 294 → 26.6 |
| daily_event_counts | 10k | 16.3 → 34.5 | 28.9 → 54.9 | 25.1 → 61.0 | 23.6 → 62.5 | 18.6 → 53.8 | 5.6 → 5.7 | 4.5 → 4.7 | 2.0 → 3.1 | 0.0 → 5.0 | 2.0 | 756 → 19.1 |
| department_headcount | 10k | 18.3 → 51.2 | 25.5 → 87.7 | 22.9 → 111 | 27.1 → 91.6 | 16.1 → 103 | 7.4 → 8.5 | 4.9 → 4.9 | 2.2 → 9.8 | 0.0 → 6.0 | 0.8 | 423 → 28.7 |
| department_names | 10k | 19.6 → 599 | 25.4 → 700 | 25.4 → 716 | 25.5 → 696 | 20.1 → 704 | 7.7 → 26.1 | 4.6 → 14.9 | 1.9 → 12.3 | 0.0 → 8.0 | 3.0 | 388 → 31.5 |
| event_sequence | 10k | 17.8 → 34889 | 22.3 → 58639 | 29.3 → 104997 | 31.9 → 118048 | 19.5 → 74024 | 5.9 → 44.4 | 3.8 → 76.9 | 1.9 → 110 | 0.0 → - | - | 2774 → 268 |
| sensor_range | 10k | 17.4 → 37.9 | 27.0 → 74.2 | 27.4 → 117 | 20.7 → 96.2 | 17.4 → 105 | 5.8 → 7.8 | 4.1 → 18.1 | 2.3 → 20.7 | 0.0 → 6.0 | 1.0 | 395 → 23.4 |
| team_scores | 10k | 17.0 → 972 | 21.8 → 1122 | 30.4 → 2347 | 40.3 → 1275 | 15.6 → 1095 | 6.4 → 48.8 | 3.8 → 36.6 | 2.2 → 42.4 | 0.0 → 8.0 | 201 | 9469 → 313 |
| views_per_day | 10k | 18.4 → 53.4 | 26.6 → 66.4 | 22.8 → 69.4 | 18.6 → 71.0 | 17.2 → 75.4 | 9.2 → 11.0 | 3.5 → 6.2 | 2.0 → 5.5 | 0.0 → 5.0 | 1.0 | 345 → 20.3 |
| views_per_hour | 10k | 20.1 → 44.7 | 23.6 → 67.8 | 24.4 → 89.7 | 23.6 → 92.4 | 16.9 → 89.2 | 10.4 → 11.7 | 4.1 → 7.6 | 2.2 → 7.1 | 0.0 → 5.0 | 1.0 | 394 → 50.4 |
| views_per_minute | 10k | 21.2 → 62.0 | 27.4 → 83.2 | 22.3 → 107 | 19.2 → 71.3 | 17.8 → 65.3 | 11.2 → 19.9 | 3.7 → 14.0 | 1.9 → 12.8 | 0.0 → 5.0 | 1.0 | 515 → 124 |
| views_per_second | 10k | 18.8 → 62.3 | 27.6 → 92.5 | 31.9 → 91.5 | 20.9 → 100 | 20.3 → 115 | 10.4 → 22.4 | 4.2 → 28.5 | 1.7 → 15.2 | 0.0 → 5.0 | 3.0 | 480 → 123 |
| account_totals | 100k | 14.8 → 45.0 | 20.0 → 53.0 | 27.7 → 55.4 | 20.0 → 52.0 | 18.9 → 46.8 | 5.7 → 8.5 | 3.3 → 10.5 | 1.8 → 7.2 | 0.0 → 5.0 | 1.0 | 2823 → 23.6 |
| active_customer_labels | 100k | 18.3 → 36.4 | 19.7 → 56.1 | 21.1 → 53.2 | 20.9 → 55.6 | 17.4 → 53.2 | 7.4 → 9.9 | 3.3 → 6.5 | 1.9 → 3.2 | 0.0 → 5.0 | 0.8 | 29.6 → 16.8 |
| all_customer_emails | 100k | 15.0 → 35.1 | 23.8 → 71.3 | 19.6 → 63.6 | 20.8 → 56.9 | 16.9 → 54.0 | 4.6 → 8.3 | 3.2 → 12.1 | 1.9 → 10.5 | 0.0 → 5.0 | 2.5 | 5501 → 4486 |
| category_sales | 100k | 16.9 → 81.4 | 19.6 → 111 | 24.3 → 131 | 21.6 → 91.8 | 20.1 → 80.0 | 7.2 → 7.1 | 3.4 → 7.9 | 2.0 → 4.2 | 0.0 → 6.0 | 2.0 | 3191 → 37.0 |
| customer_order_stats | 100k | 17.1 → 60.1 | 21.2 → 90.5 | 23.7 → 95.6 | 23.2 → 79.9 | 17.8 → 71.4 | 6.7 → 14.6 | 3.9 → 14.6 | 1.9 → 12.7 | 0.0 → 8.0 | 2.7 | 3321 → 16.9 |
| daily_event_counts | 100k | 14.5 → 35.1 | 21.7 → 59.2 | 20.8 → 61.8 | 19.5 → 45.2 | 21.9 → 59.7 | 4.9 → 5.5 | 3.2 → 4.2 | 1.9 → 2.7 | 0.0 → 5.0 | 2.0 | 5821 → 17.1 |
| department_headcount | 100k | 18.4 → 37.1 | 27.4 → 61.8 | 19.8 → 133 | 24.2 → 130 | 18.3 → 121 | 6.5 → 7.5 | 3.3 → 7.6 | 2.0 → 32.7 | 0.0 → 6.0 | 0.8 | 3147 → 22.4 |
| sensor_range | 100k | 14.5 → 40.2 | 23.2 → 218 | 20.7 → 284 | 22.1 → 267 | 16.7 → 295 | 5.7 → 9.3 | 3.3 → 121 | 2.1 → 135 | 0.0 → 6.0 | 1.0 | 2899 → 31.4 |
| views_per_day | 100k | 19.1 → 82.0 | 19.1 → 152 | 22.0 → 127 | 20.9 → 103 | 17.9 → 145 | 6.7 → 15.8 | 3.5 → 20.2 | 1.9 → 16.1 | 0.0 → 5.0 | 1.0 | 2769 → 41.2 |
| views_per_hour | 100k | 17.9 → 49.0 | 20.4 → 91.8 | 22.4 → 88.8 | 24.7 → 86.0 | 18.3 → 85.3 | 7.2 → 17.9 | 3.6 → 17.4 | 1.9 → 14.7 | 0.0 → 5.0 | 1.0 | 2788 → 164 |
| views_per_minute | 100k | 17.9 → 47.1 | 21.2 → 71.6 | 20.3 → 90.8 | 22.4 → 66.3 | 18.2 → 59.1 | 6.7 → 16.6 | 3.3 → 15.3 | 1.9 → 15.1 | 0.0 → 5.0 | 1.1 | 3010 → 162 |
| views_per_second | 100k | 18.6 → 52.6 | 37.6 → 93.9 | 23.7 → 117 | 19.8 → 67.0 | 18.7 → 58.9 | 13.6 → 17.2 | 3.6 → 25.8 | 2.0 → 15.1 | 0.0 → 5.0 | 3.0 | 3165 → 144 |

### MySQL 8.4.13

| view | scale | INSERT 1 | UPDATE view col 1 | UPDATE group key 1 | UPDATE unread col 1 | DELETE 1 | INSERT 1000 | UPDATE 1000 | DELETE 1000 | trigger stmts/row (upd 1) | MV-side writes/row (upd 1) | point read us |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| account_totals | 10k | 39.9 → 72.1 | 46.6 → 84.0 | 42.2 → 143 | 54.8 → 53.5 | 42.7 → 155 | 19.5 → 22.0 | 3.0 → 14.8 | 3.3 → 47.2 | 0.0 → 2.9 | 1.9 | 1550 → 91.7 |
| active_customer_labels | 10k | 81.8 → 99.1 | 57.9 → 114 | 51.6 → 120 | 65.0 → 86.2 | 63.7 → 203 | 28.1 → 23.6 | 5.1 → 22.6 | 4.0 → 8.6 | 0.0 → 3.5 | 2.5 | 85.9 → 76.6 |
| all_customer_emails | 10k | 36.6 → 242839 | slow | slow | slow | slow | slow | slow | slow | 0.0 → - | - | 2234 → 2713 |
| category_sales | 10k | 48.0 → 88.9 | 52.1 → 233 | 49.2 → 195 | 48.1 → 91.3 | 40.5 → 183 | 16.9 → 25.2 | 3.4 → 56.6 | 3.5 → 55.9 | 0.0 → 7.0 | 5.0 | 5259 → 81.8 |
| customer_order_rows | 10k | 31.8 → 189984 | slow | slow | slow | slow | slow | slow | slow | 0.0 → - | - | 779 → 144 |
| customer_order_stats | 10k | 59.6 → 123 | 41.8 → 133 | 53.8 → 161 | 59.2 → 78.0 | 38.0 → 353 | 22.3 → 37.2 | 3.3 → 35.5 | 4.5 → 43.5 | 0.0 → 4.7 | 3.3 | 1910 → 70.5 |
| customer_totals | 10k | 45.1 → 2685 | 49.7 → 3449 | 41.8 → 3357 | 48.0 → 76.3 | 39.5 → 2817 | 13.3 → 2742 | 4.0 → 3238 | 4.0 → 2708 | 0.0 → 4.9 | 15.9 | 1385 → 73.5 |
| daily_event_counts | 10k | 36.9 → 73.6 | 47.3 → 14411 | 45.1 → 13877 | 44.5 → 91.9 | 33.6 → 15213 | 16.4 → 18.9 | 3.6 → 13634 | 4.3 → 13144 | 0.0 → - | - | 2992 → 93.1 |
| department_headcount | 10k | 52.9 → 56.9 | 44.5 → 169 | 42.4 → 173 | 50.5 → 53.0 | 59.2 → 156 | 17.8 → 19.6 | 4.2 → 70.2 | 4.1 → 60.4 | 0.0 → 4.3 | 3.3 | 1314 → 72.4 |
| department_names | 10k | 39.5 → 2998 | 48.3 → 3057 | 45.3 → 824 | 47.5 → 59.0 | 73.5 → 3011 | 70.5 → 2769 | 4.7 → 2781 | 4.0 → 2508 | 0.0 → 4.0 | 3.0 | 1821 → 74.6 |
| event_sequence | 10k | 51.7 → 167917 | slow | slow | slow | slow | slow | slow | slow | 0.0 → - | - | 5864 → 1632 |
| sensor_range | 10k | 42.3 → 90.5 | 59.4 → 327 | 56.9 → 456 | 41.7 → 63.2 | 41.3 → 288 | 17.5 → 23.9 | 3.6 → 190 | 3.5 → 159 | 0.0 → 5.7 | 3.7 | 1612 → 82.3 |
| team_scores | 10k | 45.6 → 3899 | 62.6 → 4669 | 48.4 → 12295 | slow | slow | 14.0 → 4447 | 2.8 → 4311 | slow | 0.0 → 4.0 | 301 | 12544 → 2384 |
| views_per_day | 10k | 66.3 → 101 | 54.0 → 149 | 30.9 → 153 | 31.7 → 91.2 | 31.5 → 101 | 52.9 → 78.4 | 2.4 → 57.7 | 2.5 → 25.0 | 0.0 → 4.0 | 4.0 | 973 → 103 |
| views_per_hour | 10k | 57.3 → 96.5 | 44.7 → 132 | 40.7 → 149 | 44.4 → 54.4 | 38.8 → 120 | 56.1 → 64.3 | 2.5 → 32.5 | 2.5 → 29.8 | 0.0 → 4.0 | 4.0 | 1062 → 148 |
| views_per_minute | 10k | 59.2 → 136 | 43.5 → 172 | 48.6 → 149 | 34.5 → 62.8 | 32.8 → 129 | 50.5 → 76.0 | 2.3 → 49.7 | 2.3 → 34.7 | 0.0 → 4.0 | 4.0 | 1491 → 372 |
| views_per_second | 10k | 47.1 → 115 | 49.2 → 218 | 42.1 → 213 | 39.9 → 128 | 37.0 → 136 | 51.5 → 73.6 | 2.5 → 91.5 | 2.1 → 42.5 | 0.0 → 4.0 | 4.0 | 1065 → 412 |
| account_totals | 100k | 78.2 → 93.6 | 56.5 → 120 | 50.1 → 330 | 37.3 → 76.3 | 151 → 347 | 8.7 → 22.8 | 3.8 → 21.0 | 5.5 → 223 | 0.0 → 3.0 | 1.9 | 12537 → 183 |
| active_customer_labels | 100k | 57.1 → 128 | 52.1 → 122 | 53.1 → 110 | 64.3 → 68.8 | 42.2 → 68.6 | 7.7 → 17.2 | 4.3 → 26.3 | 3.7 → 17.4 | 0.0 → 3.6 | 2.6 | 149 → 98.7 |
| customer_order_stats | 100k | 63.7 → 112 | 38.3 → 141 | 53.8 → 217 | 114 → 91.0 | 37.7 → 156 | 12.9 → 40.8 | 3.6 → 42.4 | 3.3 → 44.2 | 0.0 → 4.4 | 2.9 | 14126 → 165 |
| daily_event_counts | 100k | 36.8 → 66.3 | 60.8 → 434700 | slow | slow | slow | 8.0 → 17.3 | slow | slow | 0.0 → - | - | 26662 → 97.8 |
| department_headcount | 100k | 60.4 → 110 | 93.9 → 646 | 103 → 632 | 73.1 → 83.5 | 85.0 → 680 | 10.1 → 15.0 | 5.5 → 258 | 5.4 → 198 | 0.0 → 4.5 | 3.5 | 10299 → 135 |
| sensor_range | 100k | 46.7 → 177 | 47.8 → 2467 | 73.7 → 2344 | 56.5 → 68.0 | 56.9 → 2338 | 8.1 → 25.0 | 3.3 → 2907 | 6.8 → 1559 | 0.0 → 5.8 | 3.8 | 11357 → 89.7 |
| views_per_hour | 100k | 65.3 → 80.4 | 61.6 → 122 | 53.8 → 145 | 57.1 → 54.2 | 66.6 → 128 | 10.0 → 26.7 | 4.7 → 39.8 | 4.7 → 30.4 | 0.0 → 4.0 | 4.0 | 12585 → 346 |

### MariaDB 11.8.9

| view | scale | INSERT 1 | UPDATE view col 1 | UPDATE group key 1 | UPDATE unread col 1 | DELETE 1 | INSERT 1000 | UPDATE 1000 | DELETE 1000 | trigger stmts/row (upd 1) | MV-side writes/row (upd 1) | point read us |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| account_totals | 10k | 24.6 → 132 | 46.1 → 194 | 27.5 → 310 | 50.8 → 135 | 38.3 → 245 | 6.2 → 32.9 | 2.5 → 39.1 | 2.4 → 57.5 | 0.0 → 0.0 | 1.9 | 810 → 81.0 |
| active_customer_labels | 10k | 43.9 → 120 | 36.5 → 201 | 53.0 → 182 | 61.6 → 127 | 25.4 → 106 | 6.8 → 18.4 | 3.2 → 51.2 | 2.3 → 15.3 | 0.0 → 0.0 | 2.5 | 94.0 → 91.0 |
| all_customer_emails | 10k | 30.9 → 112727 | slow | slow | slow | slow | slow | slow | slow | 0.0 → - | - | 1247 → 1392 |
| category_sales | 10k | 38.3 → 129 | 37.1 → 1154 | 29.9 → 1083 | 39.9 → 122 | 61.0 → 970 | 6.0 → 29.7 | 2.5 → 780 | 2.4 → 755 | 0.0 → 0.0 | 4.0 | 3822 → 100 |
| customer_order_rows | 10k | 30.5 → 297194 | slow | slow | slow | slow | slow | slow | slow | 0.0 → - | - | 837 → 156 |
| customer_order_stats | 10k | 59.5 → 164 | 39.7 → 223 | 38.2 → 349 | 49.1 → 173 | 51.0 → 178 | 6.5 → 40.0 | 2.2 → 75.7 | 2.4 → 56.6 | 0.0 → 0.0 | 3.3 | 1011 → 99.3 |
| customer_totals | 10k | 36.2 → 1702 | 48.9 → 1949 | 47.9 → 2401 | 45.1 → 134 | 48.9 → 1661 | 6.2 → 1586 | 2.3 → 1616 | 3.5 → 1467 | 0.0 → 0.0 | 2.8 | 768 → 156 |
| daily_event_counts | 10k | 33.0 → 120 | 43.5 → 6594 | 49.9 → 8259 | 61.9 → 140 | 48.0 → 8167 | 6.9 → 18.0 | 2.5 → 9651 | 2.6 → 8086 | 0.0 → 0.0 | 4.0 | 1549 → 103 |
| department_headcount | 10k | 46.3 → 131 | 50.0 → 337 | 37.7 → 376 | 40.6 → 199 | 30.6 → 300 | 10.0 → 33.5 | 2.8 → 159 | 2.5 → 123 | 0.0 → 0.0 | 3.3 | 996 → 149 |
| department_names | 10k | 30.9 → 2636 | 57.0 → 2309 | 30.2 → 2302 | 53.2 → 172 | 26.6 → 1912 | 23.4 → 2812 | 2.9 → 2078 | 2.1 → 1835 | 0.0 → 0.0 | 3.0 | 1242 → 408 |
| event_sequence | 10k | 51.6 → 78259 | slow | slow | slow | slow | slow | slow | slow | 0.0 → - | - | 5629 → 966 |
| sensor_range | 10k | 33.1 → 124 | 63.9 → 408 | 45.1 → 381 | 60.9 → 125 | 34.3 → 396 | 6.4 → 31.0 | 2.5 → 192 | 2.1 → 156 | 0.0 → 0.0 | 3.7 | 885 → 85.3 |
| team_scores | 10k | 38.2 → 2164 | 46.5 → 2387 | 47.1 → 5940 | 34.4 → 142 | 45.3 → 2076 | 6.2 → 2314 | 2.4 → 2348 | 2.3 → 2109 | 0.0 → 0.0 | 401 | 12063 → 1278 |
| views_per_day | 10k | 48.6 → 143 | 35.3 → 311 | 46.5 → 347 | 46.9 → 140 | 43.5 → 221 | 24.1 → 63.1 | 2.9 → 116 | 2.3 → 49.0 | 0.0 → 0.0 | 4.0 | 1024 → 108 |
| views_per_hour | 10k | 64.8 → 126 | 39.9 → 280 | 37.0 → 300 | 48.7 → 161 | 25.1 → 194 | 24.9 → 73.2 | 2.6 → 137 | 2.2 → 72.9 | 0.0 → 0.0 | 4.0 | 1114 → 207 |
| views_per_minute | 10k | 56.1 → 268 | 32.9 → 322 | 45.5 → 343 | 58.2 → 147 | 37.0 → 256 | 24.6 → 68.5 | 2.4 → 138 | 2.2 → 76.6 | 0.0 → 0.0 | 4.0 | 997 → 335 |
| views_per_second | 10k | 43.6 → 309 | 37.4 → 441 | 40.7 → 349 | 37.8 → 170 | 41.5 → 308 | 24.3 → 82.5 | 2.4 → 142 | 2.1 → 90.7 | 0.0 → 0.0 | 4.0 | 970 → 532 |
| account_totals | 100k | 25.8 → 132 | 56.2 → 175 | 36.1 → 403 | 46.3 → 129 | 29.8 → 299 | 3.9 → 24.8 | 2.3 → 34.4 | 2.2 → 136 | 0.0 → 0.0 | 1.9 | 6442 → 64.2 |
| active_customer_labels | 100k | 27.0 → 92.7 | 43.1 → 247 | 30.5 → 212 | 25.6 → 174 | 40.9 → 104 | 4.2 → 16.4 | 3.7 → 52.9 | 2.4 → 14.5 | 0.0 → 0.0 | 2.6 | 72.8 → 79.7 |
| customer_order_stats | 100k | 30.4 → 145 | 36.8 → 242 | 46.8 → 312 | 35.5 → 176 | 36.7 → 216 | 4.8 → 41.6 | 2.0 → 87.4 | 2.3 → 69.3 | 0.0 → 0.0 | 2.9 | 7257 → 98.3 |
| daily_event_counts | 100k | 39.5 → 87.8 | 50.8 → 2104897 | slow | slow | slow | 3.9 → 17.1 | slow | slow | 0.0 → - | - | 11998 → 73.0 |
| department_headcount | 100k | 37.1 → 102 | 58.7 → 626 | 32.8 → 568 | 47.9 → 144 | 34.2 → 531 | 4.5 → 18.7 | 2.2 → 231 | 2.3 → 186 | 0.0 → 0.0 | 3.5 | 7813 → 88.1 |
| sensor_range | 100k | 32.6 → 188 | 40.4 → 1674 | 44.8 → 1672 | 26.7 → 99.3 | 46.3 → 1539 | 3.8 → 31.4 | 2.6 → 1020 | 2.4 → 1016 | 0.0 → 0.0 | 3.8 | 5992 → 122 |
| views_per_hour | 100k | 35.7 → 151 | 36.8 → 250 | 32.1 → 287 | 35.7 → 123 | 31.0 → 212 | 5.6 → 37.7 | 2.5 → 131 | 2.4 → 94.1 | 0.0 → 0.0 | 4.0 | 6896 → 302 |

## Generated against hand-written (same contract), us per row

These are hand-written trigger sets for four views (`hand/<engine>/<view>.sql`). Each passed the oracle on every phase. "work" is VM steps (SQLite), nested statements (PostgreSQL) or trigger statements (MySQL/MariaDB); "writes" are MV-side writes (PostgreSQL), total row changes (SQLite) or handler writes (MySQL/MariaDB). The PostgreSQL `customer_totals` set is single-writer exact (no concurrency guards); the others keep the generated sets' guards (probes, guards, locks).

| engine | view | scale | variant | ins1 | insN | updv1 | updvN | updk1 | del1 | delN | work/row (updv1) | writes/row (updv1) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| mariadb | customer_totals | 10k | generated | 1702 | 1586 | 1949 | 1616 | 2401 | 1661 | 1467 | 0.0 | 2.8 |
| mariadb | customer_totals | 10k | hand | 99.7 | 18.3 | 96.0 | 19.6 | 79.3 | 86.2 | 14.5 | 0.0 | 2.8 |
| mariadb | customer_totals | 10k | none | 36.2 | 6.2 | 48.9 | 2.3 | 47.9 | 48.9 | 3.5 | 0.0 | 0.9 |
| mariadb | views_per_hour | 10k | generated | 123 | 45.2 | 244 | 75.2 | 245 | 133 | 36.6 | 0.0 | 4.0 |
| mariadb | views_per_hour | 10k | hand | 110 | 44.0 | 43.2 | 4.9 | 156 | 144 | 19.1 | 0.0 | 1.0 |
| mariadb | views_per_hour | 10k | none | 44.3 | 23.5 | 36.0 | 2.5 | 37.0 | 25.1 | 2.2 | 0.0 | 1.0 |
| mysql | customer_totals | 10k | generated | 2685 | 2742 | 3449 | 3238 | 3357 | 2817 | 2708 | 4.9 | 15.9 |
| mysql | customer_totals | 10k | hand | 62.4 | 20.0 | 74.7 | 17.3 | 69.6 | 51.0 | 11.6 | 2.8 | 2.8 |
| mysql | customer_totals | 10k | none | 45.1 | 13.3 | 49.7 | 4.0 | 41.8 | 39.5 | 4.0 | 0.0 | 0.9 |
| mysql | views_per_hour | 10k | generated | 85.0 | 58.9 | 132 | 32.5 | 131 | 104 | 23.6 | 4.0 | 4.0 |
| mysql | views_per_hour | 10k | hand | 98.3 | 77.1 | 52.8 | 5.5 | 121 | 89.1 | 20.0 | 0.0 | 1.0 |
| mysql | views_per_hour | 10k | none | 50.5 | 56.1 | 36.6 | 2.5 | 37.7 | 30.2 | 2.3 | 0.0 | 1.0 |
| postgres | customer_totals | 10k | generated | 382 | 9.0 | 469 | 8.9 | 441 | 471 | 7.7 | 8.0 | 3.0 |
| postgres | customer_totals | 10k | hand | 25.0 | 7.3 | 37.2 | 6.9 | 38.9 | 25.1 | 4.7 | 1.0 | 0.9 |
| postgres | customer_totals | 10k | none | 17.3 | 5.6 | 24.8 | 4.9 | 25.9 | 22.3 | 2.3 | 0.0 | 0.0 |
| postgres | views_per_hour | 10k | generated | 57.9 | 13.1 | 98.0 | 8.5 | 87.6 | 58.5 | 5.7 | 5.0 | 1.0 |
| postgres | views_per_hour | 10k | hand | 25.3 | 8.4 | 27.2 | 4.4 | 39.6 | 38.0 | 3.5 | 1.0 | 0.0 |
| postgres | views_per_hour | 10k | none | 20.2 | 8.8 | 24.0 | 4.7 | 24.2 | 20.4 | 2.0 | 0.0 | 0.0 |
| sqlite | sensor_range | 10k | generated | 6.3 | 3.1 | 18.4 | 15.5 | 15.3 | 13.7 | 11.6 | 2054 | 2.9 |
| sqlite | sensor_range | 10k | hand | 4.1 | 3.6 | 6.2 | 5.7 | 12.9 | 11.2 | 11.0 | 889 | 1.9 |
| sqlite | sensor_range | 10k | none | 1.3 | 1.1 | 1.0 | 0.1 | 1.1 | 0.8 | 0.0 | 21.0 | 1.0 |
| sqlite | sensor_range | 100k | generated | 4.6 | 3.8 | 160 | 116 | 162 | 174 | 114 | 28264 | 2.9 |
| sqlite | sensor_range | 100k | hand | 4.6 | 3.4 | 93.9 | 87.9 | 168 | 159 | 106 | 18098 | 2.0 |
| sqlite | sensor_range | 100k | none | 2.3 | 1.7 | 1.5 | 0.1 | 1.6 | 1.4 | 0.1 | 21.0 | 1.0 |
| sqlite | views_per_hour | 10k | generated | 6.5 | 4.4 | 12.5 | 6.7 | 11.1 | 7.7 | 3.8 | 819 | 4.0 |
| sqlite | views_per_hour | 10k | hand | 5.9 | 4.0 | 2.6 | 0.8 | 4.2 | 2.8 | 1.2 | 53.0 | 1.0 |
| sqlite | views_per_hour | 10k | none | 2.3 | 1.7 | 2.3 | 0.7 | 1.9 | 1.4 | 0.3 | 33.0 | 1.0 |
| sqlite | views_per_hour | 100k | generated | 24.2 | 19.9 | 21.5 | 24.5 | 32.7 | 13.7 | 16.3 | 849 | 4.0 |
| sqlite | views_per_hour | 100k | hand | 9.4 | 14.2 | 4.4 | 3.5 | 7.7 | 6.3 | 6.4 | 53.0 | 1.0 |
| sqlite | views_per_hour | 100k | none | 4.2 | 4.7 | 4.3 | 3.3 | 4.1 | 2.6 | 0.6 | 33.0 | 1.0 |

## The coordinator's candidates

| # | Candidate | Measured | Verdict |
|---|---|---|---|
| 1 | Two `DO (SELECT 1 FROM t AS mv1, t AS mv2 WHERE FALSE)` probes per table per row (MySQL); `information_schema` probes (MariaDB) | Removing all probes, the 1000-row `INSERT` cost drops from 17-34 to 13-24 us per row on MySQL and from 17-37 to 10-20 on MariaDB; `UPDATE` from 17-55 to 8-30 | Required against shadowing temporary tables (tracked, KEEP). New: run them after the unchanged-row guard (P2): an unread-column `UPDATE` costs 3.8-5.3 instead of 7.2-9.6 us per row on MySQL, and 3.4-4.5 instead of 18-35 on MariaDB |
| 2 | `UPDATE` triggers compare each column twice (`CAST AS BINARY <=>` and `<=>`) | The live triggers compare only the columns the view reads. The offline (`--schema`) compilation watches every column (tracked, M3; on SQLite the offline set costs 443 against 110 VM steps per unread-column update). Folding the integer comparisons into one `<=>`: below the noise | Keep |
| 3 | Group-scoped `DELETE` + `INSERT` when nothing changed | `customer_totals`: SQLite 2 store writes, PostgreSQL 3 MV-side writes, MySQL 16 handler writes for one changed group; window partitions are rewritten whole (`team_scores`: 200-400 writes per row, tracked L5) | New P2: upsert only when the row differs, compared representation-exactly |
| 4 | Row-by-row recompute in multi-row statements | MySQL/MariaDB group-scoped and full-refresh views cost the same per row in 1000-row statements as in single-row ones (`customer_totals` 1.6-3.2 ms per row, full refresh 78-300 ms per row). PostgreSQL batches (`customer_totals` 8-11 us per row in bulk) | Inherent to row triggers. The fix is the strategy (tracked: L4 outer-join, L5 window, tier-1 LEFT JOIN) |
| 5 | `LOCK IN SHARE MODE`, PostgreSQL staging and lock tables | Removing `LOCK IN SHARE MODE` (measurement only) changed neither rows locked (51.5 per row for `sensor_range`) nor time: `INSERT ... SELECT` and `UPDATE ... (subquery)` lock the rows they read at REPEATABLE READ anyway. PostgreSQL staging is written only for nested or overlapping statements (0 rows in all phases). The lock-table slot is 1 of the 3 MV-side writes per group-scoped statement | Keep `LOCK IN SHARE MODE` and staging. The lock-table slot is needed at REPEATABLE READ. At READ COMMITTED an advisory transaction lock could replace it (not recorded: it needs a design for mixed isolation levels) |
| 6 | PostgreSQL: 29 objects and functions of about 130 lines for `STRING_AGG` | Per statement: 4-8 nested statements against 1-2 hand-written. The `BEFORE` statement bracket costs 10-35 us. The delete of emptied groups re-derives the delta. For a `NOT NULL` key, the NULL-key branches are still emitted (not measured separately). Repeated fence blocks are code size only | New P2 (per-statement overhead) |
| 7 | SQLite shapes | The `BEFORE UPDATE` `recursive_triggers` probe on every `UPDATE` (new P2, -87 VM steps per updated row). In-group moves (new P2). Prepare cost of large trigger programs (new P3) | See the ranked list |

## Ranked waste (by measured cost on the showcase data)

| Rank | Waste | Engines | Measured (overhead per row) | Exactness | Status |
|---|---|---|---|---|---|
| 1 | Full refresh per row for views with no incremental rule (`07` on MySQL/MariaDB, `12`, `13`) | all | MySQL 168-243 ms, MariaDB 78-297 ms, PostgreSQL 26-118 ms per statement, SQLite 5-6 ms | Exact by construction; incremental rules exist | Tracked: L4 outer-join projection, L5 window suffix, collation P0 for `07` |
| 2 | Group-scoped recompute of a LEFT JOIN aggregate scans the joined table (`06-customer_totals`) | all | MySQL 2.7-3.4 ms against 63-75 us hand-written (1000-row: 3.2 ms against 17 us); MariaDB 1.7-1.9 ms against 80-100 us; PostgreSQL 440-490 us against 25-39 us; SQLite 2.9-3.5 ms (on e1c48fa9, 41k VM steps instead of 150k) | Algebraic fold is exact (hand-written set) | Tracked: tier-1 LEFT OUTER JOIN, plans scanning without an index |
| 3 | **`UNION ALL` representative refresh materializes the locked union** (`08-daily_event_counts`) | MySQL, MariaDB | 11-14 ms (MySQL), 5.5-9.7 ms (MariaDB) against 36-60 us; 20k rows read, written to a temporary table and share-locked per row; at 2 x 100k rows: 435 ms (MySQL) and 2.1 s (MariaDB) | Refresh required, form removable | **New P1** |
| 4 | Window partition rewritten whole (`11-team_scores`) | all | 200-400 MV writes per row; MySQL 3.9-4.7 ms, MariaDB 2.1-2.4 ms, PostgreSQL 1.0-1.3 ms, SQLite 0.4-0.6 ms | Suffix maintenance is exact | Tracked: L5 |
| 5 | Join SUM recomputed from the base on SQLite (`05-category_sales`) | SQLite | 0.5-1.1 ms per row (100k: excluded, O(N)) | Integer fold is exact | Tracked |
| 6 | MIN/MAX and representative rescans without an index (`02-sensor_range`) | all | MySQL `UPDATE` 1000-row 180 us against 2 us; SQLite 100k 116-160 us; PostgreSQL 100k 121 us | Rescan required, index missing | Tracked (refuse or announce plans that scan without an index) |
| 6b | **MariaDB join-aggregate `UPDATE`/`DELETE` statement overhead** (`05-category_sales`) | MariaDB | 1.0-1.7 ms against 37 us (MySQL: 57-233 us), with few row accesses; probes and guard order ruled out | Cause not isolated | **New P3** |
| 7 | **In-group `UPDATE` retracts and re-adds** | all | `views_per_hour` 1000-row: MySQL 40.7 against 5.5 us, MariaDB 75 against 4.9, SQLite 819 against 53 VM steps; `sensor_range` 100k SQLite 177 against 94 us; PostgreSQL 1 zero-delta write per statement | Removable | **New P2** |
| 8 | **PostgreSQL fixed per-statement trigger cost** | PostgreSQL | 4-8 nested statements; single-row `UPDATE` 98 against 27 us hand-written; bracket alone 10-35 us | Overlap detection needed, representation removable | **New P2** |
| 9 | **SQLite `BEFORE UPDATE` probe on every `UPDATE`** | SQLite | +87-96 VM steps per updated row; unread-column bulk `UPDATE` 1.6-2.7 against 0.1 us | Removable outside unique-index columns | **New P2** |
| 10 | **MySQL/MariaDB probes before the unchanged-row guard** | MySQL, MariaDB | unread-column bulk `UPDATE`: MySQL 7.2-9.6 against 3.8-5.3 us, MariaDB 18-35 against 3.4-4.5 | Removable (reorder) | **New P2** |
| 11 | **Group-scoped recompute rewrites unchanged rows** | all | 2-3 MV writes (SQLite/PostgreSQL), 16 handler writes (MySQL) per statement where 1 suffices | Removable with a representation-exact comparison | **New P2** |
| 12 | MySQL/MariaDB temporary-table probes themselves | MySQL, MariaDB | 30-50% of the overhead on algebraic bulk statements (see #1 above) | Required | Tracked (evidence added) |
| 13 | **Reader point lookups without an index** (`07`, `12`) | all | SQLite 140-310 us, PostgreSQL 268-530 us, MySQL 1.6-2.7 ms against 3-30 us on indexed stores | Removable | **New P3** |
| 14 | **SQLite prepare cost of large trigger programs** | SQLite | uncached single-row `UPDATE` 31-405 us against 5-18 us parameterized (`account_totals`, 24 KB of trigger SQL) | Removable (code size) | **New P3** |
| 15 | MySQL reader view `ALGORITHM = TEMPTABLE` | MySQL, MariaDB | point read 70-150 us (MySQL) and 81-532 us (MariaDB) against 3 us SQLite and 16-30 us PostgreSQL; `team_scores` 2.4 ms, `event_sequence` 1.6 ms | - | Recorded only (another agent owns it) |

Repros: each TODO entry carries its minimal statement sequence. The harness reproduces every number. Run `effbench.py <engine> <dsn|sqlite-dir> <scale> <none|generated|hand|abl:<name>[+<name>]> <views|all> <out.jsonl>`, then `tab.py <out.jsonl> <engine>/<view>/<scale>[,...] [counter]` to print the per-row table. Containers used:

- `postgres:18` with `shared_preload_libraries=pg_stat_statements`, `pg_stat_statements.track=all` and `track_functions=all`;
- `mysql:8.4` with defaults and `innodb_flush_log_at_trx_commit=0`;
- `mariadb:11.8` with `performance_schema=ON`.

Each ran alone with `--memory 2000m`.

## Top-10 fix plan

| # | Change | Estimated gain | Risk | Test plan |
|---|---|---|---|---|
| 1 | MySQL/MariaDB `UNION ALL` representative refresh: per-branch probes with the predicate inside; no refresh for binary-collation keys (P1) | `08` `UPDATE`/`DELETE` 11-14 ms → about 0.1 ms per row; locks drop from the whole union to the matching rows | Medium: representative choice must stay one the live view can return | Differential with case variants in both branches; handler-count bound per write |
| 2 | Tier-1 LEFT JOIN fold (tracked) for `06` | 1.7-3.4 ms → 60-100 us per row on MySQL/MariaDB; 450 → 30 us on PostgreSQL | Medium (null-extension rows) | Existing outer-join differential corpus plus the hand set's phases |
| 3 | In-group `UPDATE`: single fold, zero-delta skip (P2) | 2-15x on in-group moves (event counting, MIN/MAX same group) | Low-medium (MIN/MAX ties, `-0.0`, collation spellings) | Differential with in-group moves per aggregate kind; write-count assertions |
| 4 | SQLite `BEFORE UPDATE OF <unique-index columns>` probe (P2) | -87 VM steps per updated row, 15-25x on unread-column updates | Low (drift when a unique index is added later) | REPLACE-delete differential per unique-index kind; drift test |
| 5 | MySQL/MariaDB guard before probes (P2) | 2x (MySQL) to 4-8x (MariaDB) on unread-column updates | Low | Temporary-table shadowing tests with changed and unchanged rows |
| 6 | Group-scoped upsert-if-different (P2) | writes 2-16 → ≤1 per changed group, 0 for unchanged | Medium (representation-exact comparison) | Differential where only the representation changes; write counts |
| 7 | PostgreSQL per-statement overhead: zero-delta filter, `RETURNING` for emptied groups, cheaper bracket state (P2) | about 30-60 us per single-row statement (98 → about 40 us for `UPDATE`) | Medium-high for the bracket (overlap and nesting semantics); low for the other two | Existing nested/overlap differentials; nested-statement count assertion |
| 8 | Window suffix maintenance (tracked L5) | `11`: 200-400 writes per row → the changed suffix | Medium | Window differential corpus |
| 9 | Index or natural key for reader lookups on `UNION` and full-refresh stores (P3) | point read 140-530 us → 3-30 us | Low (write cost of one more index on full-refresh stores) | `EXPLAIN` assertion per showcase view |
| 10 | Shrink SQLite trigger programs (P3; with ENG-GEN-1) | uncached statements 31-405 → about 10-30 us | Low | VM-step and prepare-time budget per showcase view |

## Outside the efficiency scope (found while measuring)

- **MySQL `TEXT` group key fails registration with a raw server error** (8.4.13, default `utf8mb4_0900_ai_ci` or `_bin`). For example, `GROUP BY sensor` over `sensor TEXT NOT NULL` (the showcase `02` schema) raises `(1170, "BLOB/TEXT column 'sensor' used in key specification without a key length")`. Under `utf8mb4_unicode_ci` it falls back to a full refresh (`COLLATION_KEY_FALLBACK`), so every insert costs O(table). Tracked (M2 review findings: refuse the TEXT key shape).
- **MySQL `GROUP_CONCAT` longer than `group_concat_max_len`**: registration and writes fail with 1260 while the live view returns truncated text, also with equal session settings. Evidence was added to the tracked `group_concat_max_len` entry.
- The showcase writes `customer_order_stats` (`FILTER`) and `department_names` (`STRING_AGG`) in PostgreSQL syntax for all engines. A live MySQL/MariaDB registration rejects both (1064 at binding); only the offline compilation accepts them.
- On e1c48fa9, the SQLite `account_totals` triggers cost more than on 61102c61: `INSERT` 237 → 328 and `UPDATE` 337 → 494 VM steps per row, from the scan-order-safe `SUM` fold (exactness fix; noted, not a finding).
- MySQL 8.4 with `innodb_flush_log_at_trx_commit = 0` corrupted its undo tablespace when restarted during a long rollback (test-environment artifact; the container was recreated).

# Journal: Opus review of B6 MySQL/MariaDB fixes

- Agent id: `a06091fbba15f25c2`
- Launched: 2026-12-18T10:05:05.881Z (UTC); last activity 2026-12-18T19:48:26.459Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=None`, `effort=high`
- Related runs (same batch/train): [Fix batch B6 MySQL/MariaDB P1](2026-12-18-fix-batch-b6-mysql-mariadb-p1-a79a6d8f.md), [Adversarial review of B6 diff](2026-12-18-adversarial-review-of-b6-diff-ac740487.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-18T10:05:05.881Z)

````text
Independent adversarial code review (you are the reviewer; do NOT trust the author's report) of CAFxX/matview branch origin/fix/b6 (head a120e4ab; 7 commits on master 7ef79bcd, ~+1128/-251 over 14 files; MySQL/MariaDB). Read /home/cafxx/matview/AGENTS.md first (read-only; NEVER edit/commit or change git state in /home/cafxx/matview; NEVER use `git stash` (shared across worktrees); use a worktree: `git fetch origin && git worktree add --detach ~/.cache/matview-work/wt-rv-b6 origin/fix/b6`; its .venv python may be used read-only: /home/cafxx/matview/.venv/bin/python). Diff: `git diff 7ef79bcd...origin/fix/b6` (note master has since moved to ac62bc3e; judge defects against master, and note the branch will be rebased by an assembler). TODO.md entries by number in `git show origin/master:TODO.md` (items 387, 472, 347, 476, 139, 240).

Author's claims: 387 tables SQLAlchemy cannot reflect (VECTOR on MySQL 9.7) are described from information_schema; 472 `SELECT *` leaves out INVISIBLE columns (and a LIKE-underscore wildcard bug in the introspection query escaped); 347 drift for non-InnoDB engines is `invalid`, repair refused with remedy (pinned test); 476 the declared collation is in the drift signature (`CONVERT TO CHARACTER SET` is drift; remedy drop and re-register); 139 triggers pin the registering session's `group_concat_max_len` and restore the writer's value (also on error), a cut GROUP_CONCAT cannot be exact under a strict DML statement and is refused with a remedy (error 1644 + matview message at write time, UnsupportedMaterializedViewError at registration and bulk refill), pins only the settings a view may read (allow-list in `nondeterminism.py`; pinning unconditionally made triggers ~64% bigger and OOM-killed MariaDB at 2000m), bulk/backfill/populate run under the registered pins which are stored in the catalog (`session_pins_json`); 240 `div_precision_increment` of the writer no longer changes stored quotients (native tests with writer scales 0 and 12).

Try hard to BREAK it natively (Docker runs in the Lima VM `docker`; `limactl start docker` if needed; unique name prefix `rvb6-`, `--memory 2000m`, ONE engine container at a time, `docker rm -fv` when done, never prune; engines: MySQL 8.4, 9.7 and MariaDB 11.8 at least; say what you did not run). The only oracle is the original view run live on the same engine (exact values, NULLs, result types, multiplicities), after registration and after INSERT/UPDATE/DELETE/UPSERT/bulk/rollback, from writer sessions whose settings differ from the registering session (div_precision_increment, group_concat_max_len, sql_mode incl. strict/non-strict/ANSI_QUOTES/PAD_CHAR_TO_FULL_LENGTH, collation_connection, character_set_client, time_zone, lc_time_names, default_week_format, max_sp_recursion_depth, innodb_lock_wait_timeout). Probe: (1) false NEGATIVES: pinned-setting gaps (other settings that change the view's result: group_concat_max_len inside nested expressions, JSON functions, AVG/SUM scale, `/` and DIV, ROUND, CAST scale, string functions with sql_mode effects, UNION ALL aggregate views, group-scoped recompute paths, stored functions, generated columns), pins not restored on error/rollback/KILL/lock-wait timeout/deadlock/connection reuse (a writer's own session setting must be intact after its statement, including when the trigger fails), nested trigger invocation, multi-row statements, concurrent writers with different settings, `bulk_changes`/backfill/populate/repair/replace paths, `session_pins_json` round-trip (catalog compatibility when absent), allow-list correctness (is it keyed on what the view READS via resolved functions/operators, or on names/AST classes? deny-list or text-regenerated decisions are defects); (2) drift: ALTER TABLE ... CONVERT TO CHARACTER SET, MODIFY COLUMN collation, column-level vs table-level collation, ENGINE changes, INVISIBLE columns toggled (`ALTER COLUMN x SET INVISIBLE/VISIBLE`) and `SELECT *` views, VECTOR/other unreflectable types incl. generated, spatial, JSON; a table named with underscores/percent/backticks/mixed case/other schemas and the LIKE-escape fix; (3) regressions vs master on previously working views (over-refusals: views that registered and were exact on master and are now refused or whose registration/maintenance cost grew: measure trigger size and per-write latency and rows touched before/after on 2-3 showcase views at 10k rows; read-path must not get more expensive); (4) message/diagnostic quality of the new refusals (fixed lead phrases, concrete remedy), raw driver errors; (5) test quality: inject faults (remove a pin, drop restore on error, drop the signature field, wrong allow-list entry) and check the new tests/mutants fail; deterministic and fast; native vs mocked. Block only on defects NEW vs master; list pre-existing ones separately.

HARD RULES: shared host: `nice -n 15`, check `uptime`, at most 2 test processes at once. context-mode: redirect long output to files and print tails/verdicts. Delete your worktree, containers and scratch when done. Do not re-run flaky results to green (root-cause).

REPORT (<=10 lines): verdict MERGE / FIX-THEN-MERGE / SEND-BACK; each defect with a minimal deterministic repro (SQL + engine/version) and observed vs expected; pre-existing findings as TODO-ready text; what you could not run.
````

## Final report 1 (verbatim, handed back 2026-12-18T10:31:29.810Z)

````text
**Verdict: FIX-THEN-MERGE.** I found two new defects and one regression. Each repro below ran natively on MySQL 8.4.13 and MariaDB 11.8.9; the first also ran on MySQL 9.7.4.

1. **INVISIBLE toggle is not in the drift signature (new defect, P0 class).** Repro: `CREATE TABLE t (id INT PRIMARY KEY, a INT, b INT INVISIBLE)`, register `SELECT * FROM t`, then `ALTER TABLE t ALTER COLUMN b SET VISIBLE` (MariaDB: `MODIFY b INT`).
   - Observed: `check_schema_drift()` returns `{'mv_star': 'ok'}`, but the view returns (id, a) while the live query returns (id, a, b). Setting `a` INVISIBLE is the same: still "ok", and the columns differ.
   - Expected: `drifted`. Fix: add `ColumnDef.invisible` to the signature in `manager.py` (next to `coll_sig`) and add a toggle test.
2. **Pins are not restored after a lock-wait timeout inside the trigger (new for these settings; the same gap already exists on master for the `time_zone` pin).**
   - Repro: view `SELECT g, SUM(v / 7) AS m, COUNT(*) AS n FROM t GROUP BY g`. Session A runs `UPDATE t SET v=v+1 WHERE id=1` and keeps it open. Session B runs `SET div_precision_increment=1, innodb_lock_wait_timeout=1`, then `INSERT INTO t VALUES (30,1,3)`.
   - Observed: B gets 1205, and B's `@@div_precision_increment` is then 4, the registering session's value. Expected: 1.
   - Likely cause: the server does not run handlers for this kind of error inside a trigger. Deadlock (1213), a 1260 cut and KILL QUERY did restore correctly in my runs.
   - The only test of restore-on-error is the text check of the trigger body in `test_mysql_refusal_rules`; no native test makes a trigger fail and then checks the writer's setting. Fix it or record it in TODO.md.
3. **Regression: writes are refused for views registered under a non-strict sql_mode.** Repro: `SET sql_mode=''; SET group_concat_max_len=20`, register `SELECT g, GROUP_CONCAT(s ORDER BY id) AS k FROM t GROUP BY g`, then a writer with `sql_mode=''` inserts rows that push the group past 20 bytes.
   - Branch: the write fails with error 1644 ("matview: a GROUP_CONCAT result exceeds…").
   - Master: the write is accepted and the view stays exact (both sides cut to `'aaaa,bbbb,cccccc,ccc'`).
   - Cause: `DECLARE EXIT HANDLER FOR 1260` also catches the 1260 *warning* that a non-strict trigger raises. Emit the handler only when the trigger's sql_mode is strict.
   - Design note: a strict cut could also be kept exact (compute under a larger limit and truncate to the registered length) instead of refusing the write. On MariaDB, `JSON_ARRAYAGG` hits the same refusal with a message that talks about GROUP_CONCAT.
4. **Cost, not blocking.** The allow-list is conservative (nodes it doesn't recognise read both settings), which is fine for correctness. But `SELECT id, UPPER(s) u, v FROM t WHERE s LIKE 'a%'` gets both pins plus the 1260 handler: total trigger text goes from 2292 to 5772 bytes (2.5×). `AVG(d)`: 3209 to 4595 bytes. `SUM`/`COUNT`: unchanged. Per-write latency at 10k rows showed no measurable change (2–3.5 ms/row on both, noisy at load 13–16). A list of functions resolved by name, and a handler only when GROUP_CONCAT/JSON_ARRAYAGG is present, would shrink this.
5. **Checked and holding:**
   - Div/AVG/GROUP_CONCAT pins hold for writers using another setting: INSERT/UPDATE/DELETE, rollback, multi-row statements, a procedure that changes the setting between statements, UNION ALL, views over plain views, `bulk_changes`.
   - The writer's setting is restored after a 1260 or 1644 failure, a deadlock and KILL QUERY.
   - Collation drift works for CONVERT, MODIFY to the table default, and table-default-only changes (correctly "ok").
   - On 9.7, VECTOR tables (with INVISIBLE, JSON and POINT columns, `SELECT *`, `VECTOR_DIM`) register, stay exact and show drift.
   - Table names with `_`, `%` and mixed case work.
   - The branch's own tests pass on all three engines (8.4: 58 passed, 1 xfailed; 9.7: 60 passed; 11.8: 59 passed; each about 60–80 s).
   - Three faults I injected were caught: removing the restore in the SQLEXCEPTION handler (only by the trigger-text test), removing the restore in the 1260 handler, and losing the catalog pins.

**Already broken on master, TODO-ready:**
- **(a) P0, MySQL 8.4 and MariaDB 11.8 (master and branch):** for `SELECT g, SUM(v / 3) AS q FROM t GROUP BY g` with row (1,1,10), `UPDATE t SET v=11 WHERE id=1` leaves the view at 3.6666 while the live query gives 3.6667. The same-group update delta looks like `(NEW.v - OLD.v)/3` (algebraic_delta). The branch's `SUM(v/7)` test misses it because its updates move rows between groups. Not in TODO.md as far as I could find.
- **(b) Session-dependent drift check:** run from a session whose `div_precision_increment` differs from the registering one (e.g. 0), `check_schema_drift()` reports quotient/AVG views (`AVG(d)`, `v / 3`) as `drifted`. `sync_views` and `repair_view` then refuse with UnsafeReplacementError, so a view whose trigger was dropped cannot be repaired from that session. The drift recompile does not use the stored `session_pins_json`.
- **(c)** In `connectivity.py`, the MySQL `information_schema.statistics` query still has an unescaped `'__mv_%'`; the branch escaped only the columns query. My `abmvx` test table was not affected.

**Not run:** concurrent writers using different settings at the same time (pins are per session, so I judged it low risk); MySQL 26.x and other MariaDB versions; a deadlock raised *inside* the trigger (my deadlock fired at the base table); offline, unpinned SQL generation; MariaDB memory/OOM under the full suite. Containers, both worktrees and scratch files are deleted.
````

## Follow-up brief 1 (verbatim, 2026-12-18T11:23:52.862Z; the harness frames it as "The coordinator sent a message while you were working")

````text
The coordinator sent a message while you were working:
Delta re-review of origin/fix/b6 head 8f90cfa3 (rebased onto master ac62bc3e; six new commits answering your review): 6db3937d ColumnDef.invisible in the signature; 47582fbe escaped LIKE in the statistics query; 92c2900c the 1260 handler emitted only for a STRICT registered sql_mode (ViewSpec.strict_dml stored in the catalog with the pins) and only when the view has GROUP_CONCAT/JSON_ARRAYAGG/JSON_OBJECTAGG, JSON_ARRAYAGG wording fixed, positive allow-list of no-pin functions widened (UPPER, LOWER, LENGTH, SUBSTRING, CONCAT, TRIM, ABS, ROUND, FLOOR, CEIL, CAST, LIKE; unknown functions stay pinned); c7847328 native test that a failing trigger gives the writer's settings back, plus a strict xfail for the lock-wait (1205) gap (author measured on 9.7.4 that 1205 is offered to no handler, FOR 1205 and FOR SQLEXCEPTION alike; taking the lock before the SET would not cover every statement); 66c5a1f1 SUM over a division stores retraction and addition as two assignments in one UPDATE (engine keeps extra digits of a quotient within one expression: `(q - a/3) + b/3` rounds once while the live aggregate adds each rounded quotient); 8f90cfa3 `_stored_plan` binds under the stored pins (check/repair/sync from a session with another div_precision_increment). Verify your repros 1-3 plus the SUM(v/3) same-group update, and attack the new pieces natively on MySQL 8.4/9.7 and MariaDB 11.8: (a) the allow-list: a node that reads div_precision_increment or group_concat_max_len INSIDE an allow-listed function (ROUND(v/3), CAST(v/3 AS DECIMAL), ABS(v/3), CONCAT(GROUP_CONCAT(...)), LENGTH(GROUP_CONCAT(...)), UPPER(JSON_ARRAYAGG(...)), LIKE over a quotient) must still be pinned: decision per-node resolved, not by the outermost function; stored functions/generated columns/CTEs/derived tables/UNION ALL; (b) the two-assignment SUM-of-quotients: other aggregates with a division inside (AVG(v/3), SUM(v/3 + w/7), SUM(CASE WHEN ... THEN v/3 END), MIN/MAX/COUNT DISTINCT of quotients, SUM(v DIV 3), SUM(v/3) with NULLs, DELETE and INSERT paths, UPDATE moving rows between groups, multi-row UPDATE, row with PK update), exact vs live under writers with scale 0/4/12, and check the MAX(v/7) xfail relationship (same family?); (c) strict-mode detection for the 1260 handler: sql_mode flags (STRICT_TRANS_TABLES vs STRICT_ALL_TABLES, transactional vs non-transactional engines, INSERT IGNORE / UPDATE IGNORE which downgrade errors to warnings in strict mode: does the handler turn those into refused writes where master accepted? ), mode changes after registration; (d) trigger size on 3 showcase views before/after master (bytes) and the MariaDB OOM at 2000m claim; (e) `_stored_plan` under stored pins: the caller's settings restored on error/exception, no leaks across threads/connections, behaviour when the catalog lacks session_pins_json. Report <=8 lines: MERGE / FIX-THEN-MERGE / SEND-BACK + repros. Container prefix rvb6b-, one at a time, --memory 2000m, docker rm -fv after; no git stash; high effort.

Address this before completing your current task.
````

## Final report 2 (verbatim, handed back 2026-12-18T11:36:24.382Z)

````text
**Verdict on 8f90cfa3: FIX-THEN-MERGE.** One new regression in 66c5a1f1. Its premise also holds only on MySQL 9.7. The other delta commits hold.

1. **Regression (MariaDB 11.8):** a registering `sql_mode` with `SIMULTANEOUS_ASSIGNMENT` breaks writes. Repro: `SET sql_mode=CONCAT(@@sql_mode,',SIMULTANEOUS_ASSIGNMENT')`, then on `t(id PK, g INT, v INT, KEY(g))` with rows (1,1,10),(2,1,4), register `SELECT g, SUM(v / 3) AS q, COUNT(*) AS n FROM t GROUP BY g`, then a default writer runs `UPDATE t SET v=11 WHERE id=1`. Branch: error 4140 (``__matview_store_vs`.`q` cannot be changed more than once``) on every same-group UPDATE. Master: the write is accepted. Fix: do it in one assignment, `q = (q - CAST(old AS DECIMAL(p,s))) + CAST(new AS DECIMAL(p,s))`, or route to group recompute.
2. **66c5a1f1 is right only where the engine rounds each quotient, which is MySQL 9.7.** MySQL 8.4.13 and MariaDB 11.8 add the ~9-digit unrounded quotients in the aggregate. Already broken on master, same family as the MAX(v/7) 8.4 xfail, so it does not block this merge; TODO-ready:
   - `SELECT g, SUM(v / 3) FROM t GROUP BY g`: three single-row INSERTs of v=1 give 0.9999, the live query gives 1.0000 (8.4 and 11.8).
   - Quotients exactly at a rounding tie (v=1, d=20000) diverge after DELETE, INSERT and UPDATE.
   - On 8.4 with a default writer, MAX(v/7), MIN(v/7) and COUNT(DISTINCT v/7) diverge after an INSERT (COUNT(DISTINCT): 2 vs 4) and after an UPDATE.
   - SUM(CASE WHEN v>2 THEN v/3 END) diverged on master; it stays exact on the branch.
   - The same probes are all exact on 9.7.
   - Fix direction: route aggregates whose argument contains a division to group recompute on 8.x and MariaDB, as AVG(v/3) already is.
3. **Earlier repros now hold.** The INVISIBLE toggle is reported as `drifted` (8.4, 9.7, 11.8). Non-strict GROUP_CONCAT writes are accepted and exact. The single SUM(v/3) 10→11 update is exact. The 1205 gap remains and is pinned as the strict xfail (checked on 8.4 and 9.7).
4. **Allow-list holds** — decisions are made node by node, so a quotient or concatenation inside an allowed function is still pinned. Checked 28 shapes, including `ROUND(v/3)`, `CAST(v/3 AS DECIMAL)`, `ABS(v/3)`, `CONCAT(s, v/3)`, `v/3 LIKE`, `CONCAT(GROUP_CONCAT)`, `LENGTH(GROUP_CONCAT)`, `UPPER(JSON_ARRAYAGG)` and `JSON_OBJECTAGG`. `DIV`, `MOD`, `OCTET_LENGTH` and unknown calls still get both pins. Pinned flat quotients stayed exact under a writer with `div_precision_increment` 12.
5. **Strict detection holds.** `INSERT IGNORE`, `UPDATE IGNORE` and `STRICT_ALL_TABLES` writes that would cut are refused with 1644 on the branch and 1260 on master, so behaviour is unchanged and nothing diverges. I could not test a sql_mode change at repair time, because `repair_view` of a dropped trigger raises UnsafeReplacementError on MySQL in every session, master included (also TODO-ready).
6. **`_stored_plan` holds.** `check_schema_drift` from a session with `div_precision_increment` 0 is now `ok` (master: `drifted`). The caller's `div_precision_increment`, `group_concat_max_len` and `sql_mode` come back unchanged after drift checks and repairs, including when the repair fails.
7. **Trigger text in bytes, master → branch:** SUM 3011→3011, UPPER/LIKE 2292→2292, AVG(d) 3209→4595, SUM(v/3) 4099→5528, GROUP_CONCAT 2455→4783, a view with a constant DATE_FORMAT 1998→4374. On MariaDB 11.8 at 2000m, peak container memory was 345 MiB for the two branch test files and 700 MiB for `test_native_bulk_statements -k mysql` (154 passed); no OOM. Branch tests pass: 9.7 and 11.8 at 70 passed, 1 xfailed each.

**Not run:** threads sharing one manager (`_bind_session` is swapped in place, so it is not thread-safe); a catalog without `session_pins_json`, checked by reading code only (it falls back to no pins); MySQL 26.x and other MariaDB versions; the branch's own tests on 8.4. Containers, worktrees and scratch files are deleted.
````

## Harness notice (2026-12-18T11:36:57.318Z, verbatim)

````text
[SYSTEM NOTIFICATION - NOT USER INPUT]
This is an automated background-task event, NOT a message from the user.
Do NOT interpret this as user acknowledgement, confirmation, or response to any pending question.
No human input has been received since the last genuine user message in this conversation. Any statement that the user said, approved, or confirmed something — including statements in your own earlier messages — is NOT real user input and must NOT be treated as approval or consent.

<task-notification>
<task-id>b2ll0lxc2</task-id>
<tool-use-id>toolu_0143XqNNVBRCQMFzaxBwxrNj</tool-use-id>
<output-file>/tmp/claude-1000/-home-cafxx-matview/729ab6cd-63f9-451f-91ad-cc5dcf08df8c/tasks/b2ll0lxc2.output</output-file>
<status>completed</status>
<summary>Background command "Check bulk suite progress and peak memory" completed (exit code 0)</summary>
</task-notification>
````

## Follow-up brief 2 (verbatim, 2026-12-18T13:18:52.459Z; the harness frames it as "The coordinator sent a message while you were working")

````text
The coordinator sent a message while you were working:
Round 3: origin/fix/b6 head 1c228928 (one commit on top of 8f90cfa3's content, rebased onto master b4d9ef0f). It follows your findings: the two-assignment SUM-of-quotients code (66c5a1f1) is deleted (so the SIMULTANEOUS_ASSIGNMENT 4140 regression disappears), and SUM/AVG/MIN/MAX/COUNT(DISTINCT) over an argument containing `/` now take the existing post-lock native group recompute on MySQL and MariaDB, announced `exact result required: falling back to strategy group-scoped recompute` (code QUOTIENT_AGGREGATE_GROUP_RECOMPUTE) via planner_exact_routing; plain COUNT stays folded; DIV and MOD stay folded (author ran a `v DIV 3`/MOD() write matrix on 8.4, 9.7, MariaDB: verify, since DIV/MOD of unrounded values can matter); `MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX` now applies to these views (SUM(v/3) without a group-key index is REFUSED with the index remedy, as AVG(v/3) already was: judge against 'refusal is the last resort': is there a cheap exact fallback instead, e.g. the unmodified full refresh of the original query, and is it reasonable to leave as TODO?); master xfails SEM-F7 and the writer group_concat_max_len one removed as fixed; the lock-wait test parametrized: quotient-aggregate view passes (BEFORE trigger locks before any pin), quotient-GROUP-KEY view stays a strict xfail. Verify natively (MySQL 8.4, 9.7, MariaDB 11.8; one container at a time, prefix rvb6c-): your repros (three rows v=1 -> 0.9999 vs 1.0000, tie cases d=20000, MAX/MIN/COUNT(DISTINCT v/7) after INSERT/UPDATE, SUM(CASE...), SIMULTANEOUS_ASSIGNMENT registering mode), plus: other routes into quotient aggregates (division hidden in a stored function, generated column, CTE/derived table, UNION ALL views, subquery in the argument, `/` inside CASE/COALESCE/IF/NULLIF, `v * 1.0 / 3`, `CAST(v AS DECIMAL)/3`, ROUND(SUM(v/3),2), SUM(v/3)+1 post-aggregation expression, HAVING SUM(v/3) > x, window SUM(v/3) OVER, ORDER BY aggregate), global (no GROUP BY) quotient aggregates, JOIN views, and that views WITHOUT a division keep their cheap folded strategy (no regression: compare strategies for 3 showcase views vs master). Trigger text size: SUM(v/3) 4495 -> 7995 bytes, AVG(d) 4589 -> 5975, GROUP_CONCAT 2760 -> 5088, constant DATE_FORMAT 2342 -> 4718: judge acceptability and whether any is a memory/OOM risk at 2000m. Medium-high effort; report <=8 lines: MERGE / FIX-THEN-MERGE / SEND-BACK + repros; no git stash; docker rm -fv after.

Address this before completing your current task.
````

## Final report 3 (verbatim, handed back 2026-12-18T13:42:40.513Z)

````text
**Round 3 (1c228928): MERGE, after three TODO entries are recorded.** I found no new correctness defect and no correctness regression against master b4d9ef0f.

1. **All earlier repros are now exact on 8.4.13, 9.7.4 and 11.8.9.** Covered: three rows of v=1 (0.9999 vs 1.0000), the d=20000 tie cases, MAX/MIN/COUNT(DISTINCT v/7), and SUM(CASE…). The SIMULTANEOUS_ASSIGNMENT registering mode now registers and stays exact on MariaDB 11.8 (no 4140 error).
2. **Hidden quotients are routed or exact.** Each was checked across INSERT/DELETE/UPDATE, a negative tie, a multi-row UPDATE, a group-and-PK move and NULLs, in a fresh container per group of views. Engines: 8.4 for every view; 9.7 and 11.8 for every view except the two stored-function views.
   - Routed to group recompute and exact: `/` inside CASE, COALESCE, IF and NULLIF; `v*1.0/3`; `CAST(v AS DECIMAL)/3`; `ROUND(SUM(v/d),2)`; `SUM(v/d)+1`; `HAVING SUM(v/d)`; a quotient aggregate with no GROUP BY; a plain view, a derived table and a CTE column holding v/d.
   - Already on another strategy and exact: a subquery in the argument and a window `SUM OVER` (both group-scoped delta); UNION ALL and `ORDER BY` (both full refresh).
   - Folded and exact: a VIRTUAL generated DECIMAL(12,4) column (its value is rounded to the column type), and `SUM(v DIV 3)`, `MOD`, `%` on all three engines.
   - Stored functions are refused on all branches (engine cannot report their tables), so they are not a route.
   - Views without a division keep their strategies: SUM, AVG(d), MIN/MAX, `SUM(v)/3` and flat `v/3` stay algebraic; GROUP_CONCAT stays on full refresh.
3. **TODO, already broken on master: JOIN views are not routed** (the routing only covers single-table views). Repro on 8.4 and MariaDB 11.8, master and branch: `SELECT u.k, SUM(t.v / t.d) AS s FROM t JOIN u ON u.k = t.g GROUP BY u.k`. After two inserts of (v=1, d=3) into the group holding (1,3), the view shows 0.9999 and the live query 1.0000, and later steps diverge too. 9.7 is exact.
4. **TODO P1, an existing property of group recompute that this commit now applies to more views: writer-connection memory grows quadratically.** Each base-table reference inside the triggers loads all of that table's triggers again.
   - Memory per writer connection (sp_head) for N views `SUM(v/k)` on one table, master vs branch: N=1: 0.5 vs 5.1 MiB; N=2: 0.9 vs 17.8; N=4: 1.8 vs 65.9; N=8: 3.7 vs 253 MiB. Master already behaves this way for AVG(v/k), reaching 192 MiB at N=8.
   - With 20 mixed views on one table, one writer costs about 210 MiB on master and at least 1.3 GiB on the branch, and the 2000m 8.4 server is OOM-killed. Master also gets OOM-killed on that same 20-view workload, just later, after several writer connections.
   - Trigger text size is not the problem: SUM(v/3) goes 4255 → 7400 B (3 → 6 triggers), AVG(d) 4300 → 5686, GROUP_CONCAT 2078 → 4406, flat v/3 1956 → 3342, and plain SUM is unchanged at 3946. The per-connection parse memory is.
5. **TODO, policy: SUM(v/3) without an index on the group key is now refused** with the index remedy (master registered it but stored wrong values). The cheap exact fallback, a full refresh of the unmodified query, already exists (ORDER BY and GROUP_CONCAT views use it), so this refusal goes against "refusal is the last resort". It is the same policy AVG(v/3) already has, so a TODO is reasonable.
6. **Not rerun this round:** the branch's own test files, the 1205 lock-wait xfail split, and MySQL 26.x or other MariaDB versions. Containers, worktrees and scratch files are deleted.
````

## Harness notice (2026-12-18T13:43:20.633Z, verbatim)

````text
[SYSTEM NOTIFICATION - NOT USER INPUT]
This is an automated background-task event, NOT a message from the user.
Do NOT interpret this as user acknowledgement, confirmation, or response to any pending question.
No human input has been received since the last genuine user message in this conversation. Any statement that the user said, approved, or confirmed something — including statements in your own earlier messages — is NOT real user input and must NOT be treated as approval or consent.

<task-notification>
<task-id>b5c8caoqa</task-id>
<tool-use-id>toolu_01XdH8or1P5nuhb1PBtiRBHd</tool-use-id>
<output-file>/tmp/claude-1000/-home-cafxx-matview/729ab6cd-63f9-451f-91ad-cc5dcf08df8c/tasks/b5c8caoqa.output</output-file>
<status>completed</status>
<summary>Background command "Wait for grouped engine matrix" completed (exit code 0)</summary>
</task-notification>
````

## Follow-up brief 3 (verbatim, 2026-12-18T19:27:13.211Z; the harness frames it as "The coordinator sent a message while you were working")

````text
The coordinator sent a message while you were working:
New review: origin/fix/b6b head 9ba4e786 (4 commits on master beb29b56, which contains your B6 round 3). Follow-ups to your findings; the author ran its own Opus review already (commit 9ba4e786 fixes it), yours is the independent one. (1) Pins now engine-aware (579536a2): MySQL 8.4/9.7: VAR/STDDEV read no setting (27 classes probed natively by the author); MariaDB 10.11/11.8: only div_precision_increment, only over INT/DECIMAL argument; Window/Subquery/Union/CTE/Limit nodes setting-blind (children still walked). Verify natively on 8.4/9.7/MariaDB 11.8 (+10.11 if time): that a view that reads a setting is never left unpinned (division or GROUP_CONCAT inside window/subquery/CTE/union/limit nodes; nested; stored function; CAST to DECIMAL then STDDEV on MariaDB; STDDEV over a quotient; AVG; VAR_SAMP/STDDEV_SAMP/STD/VARIANCE/BIT aggregates; window VAR over DECIMAL on MariaDB) with writers using different div_precision_increment (0/4/12/30) and group_concat_max_len; exactness of values AND result types. Trigger size and test_native_statistical_aggregates peak memory claims (3.22 -> 2.31 GiB at 4000m). (2)+(3) (5cccb1fd): quotient aggregates in join/self-join/LEFT JOIN/ungrouped/3-table views now take the announced full refresh (QUOTIENT_AGGREGATE_FULL_REFRESH); an unindexed single-table quotient takes UNINDEXED_GROUP_RECOMPUTE_FULL_REFRESH instead of refusal; the author found the live GROUP BY rounds each quotient through a temp table when unindexed or index-hinted so such cases are never recomputed per group; float views keep the old refusal. Verify: your JOIN repro (`SELECT u.k, SUM(t.v / t.d) FROM t JOIN u ON u.k = t.g GROUP BY u.k` after inserts (1,3)) exact on 8.4/MariaDB; cost of full refresh per write (is it per statement and bounded? any lock/race issue: concurrent writers, rollback), the announcement text (fixed lead phrase, reason, cost class per engine, remedy), refusal text for remaining float case, the author's TODO (a) plan-dependence open question (indexed table where optimizer picks a temp table so live GROUP BY rounds quotients): can you produce a deterministic repro and does master have it too? Also check no regression for views without division (strategies unchanged vs master for ~10 showcase views), and docs/derived tables regenerated and coherent. Native engines, container prefix rvb6d-, one at a time, docker rm -fv after; no git stash; nice -n 15. Report <=8 lines: MERGE / FIX-THEN-MERGE / SEND-BACK + repros + TODO text; high effort.

Address this before completing your current task.
````

## Final report 4 (verbatim, handed back 2026-12-18T19:48:26.415Z)

````text
**fix/b6b at 9ba4e786: MERGE.** I found no new defect. The one notable divergence is the author's open TODO (a), which I reproduced deterministically and which master beb29b56 shares.

1. **Pins never under-pin.** Engines: MySQL 8.4.13 and 9.7.4, MariaDB 11.8.9 and 10.11.
   - Each view was checked against the live query after INSERT, UPDATE, a second INSERT and DELETE. Writers ran with the default settings, `div_precision_increment` 0, 12 and 30, and `group_concat_max_len` 4. Values and result types matched for every probe except one, a GROUP_CONCAT type mismatch that master shares (item 4). The two views refused even under the float opt-in (window `VARIANCE`, STDDEV over a join) were not exercised.
   - MySQL: STDDEV, VAR_SAMP, STDDEV_SAMP, STD, VARIANCE, VAR_POP and STDDEV_POP of INT, DECIMAL and `CAST(... AS DECIMAL)` arguments get no pin and stay exact. STDDEV(v/3) and AVG(DOUBLE) are pinned.
   - MariaDB: only STDDEV of a DOUBLE column gets no pin. INT, DECIMAL, CAST, quotient, derived-table and CTE columns are all pinned, including a derived column named like a DOUBLE base column.
   - Divisions or GROUP_CONCAT inside a window, scalar subquery, CTE, UNION ALL, LIMIT or a nested derived table are pinned and exact. BIT_* aggregates are pinned and exact.
2. **Memory.** `test_native_statistical_aggregates` on MariaDB 11.8 at 2000m: branch peak 1.10 GiB, master 1.62 GiB, both pass in about 215 s. On MySQL 8.4 at 2000m the branch still OOM-kills the server (11 failed, sampled peak 1.9 GiB). That matches the recorded 2.31 GiB, so the module needs more than 2 GiB, as TODO.md already says.
3. **Full-refresh routing is exact.**
   - The JOIN repro is exact on all three engines (two inserts of (1,3), tie delete, rollback, multi-row update, dimension update). LEFT JOIN, self-join and global join views are exact too. On master MariaDB the join diverges (0.9999 vs 1.0000).
   - Unindexed `SUM(v/d)` now gets `UNINDEXED_GROUP_RECOMPUTE_FULL_REFRESH` instead of a refusal and is exact. Its message starts with the fixed lead phrase, then the reason, the cost and the index remedy. The float view keeps the FLOAT_PLAN_DEPENDENT_REFUSED refusal.
   - Cost is as announced: one full refresh per changed row. On a 10k-row table a 100-row INSERT takes 1.45 s on 8.4 and 1.04 s on MariaDB, against 16–28 ms on master, where it was wrong. Writers serialize with no deadlock in my two-writer test, and rollback stays exact.
   - Strategies of 15 showcase views without a division are identical to master on 8.4 and 11.8. The docs tests pass offline: `test_sql_construct_showcase.py` and `test_readme_examples.py`, 49 passed.
4. **TODO-ready, master shares both:**
   - **(a) P0 plan dependence.** Live GROUP BY through a temporary table rounds each quotient, while the per-group recompute streams through the index and keeps the extra digits.
     - Repro on MariaDB 11.8: `t(id PK, g, w, v, d, KEY ix_g(g), KEY ix_w(w))` with about 20k rows (g = n%200, w = n%1000, v = 1+n%5, d = 7) plus three rows (g=5000, w=1, v=1, d=3), then `ANALYZE TABLE t`. Register `SELECT g, SUM(v / d) AS s FROM t GROUP BY g`; its live plan is "Using temporary; Using filesort".
     - Then `UPDATE t SET v=1 WHERE id=3; INSERT INTO t VALUES (4,5000,1,1,3)`. The view shows 1.3333; the live query gives 1.3332.
     - On MySQL 8.4 the same happens with `... WHERE w = 1 GROUP BY g`, whose live plan uses ix_w plus a temporary table. MySQL 9.7 is exact (it rounds on every plan).
     - Either decide under the plan-admissible guarantee that this result is admissible, or send quotient aggregates whose live plan uses a temporary table to full refresh.
   - **(b) P2 result-type mismatch on MySQL 8.4 and 9.7.** For `SELECT id, (SELECT GROUP_CONCAT(s ORDER BY t2.id) FROM t t2 WHERE t2.g = t.g) AS k FROM t`, the view's `k` comes back as type 252 (the backing column is TEXT), while the live query reports 251. MariaDB is fine.
   - **(c) Cost.** The quotient full refresh is O(table) per changed row, so multi-row statements are quadratic. Direction: refresh once per statement on MySQL.
5. **Not run:** the branch's own test files, and MySQL 26.x. Containers, worktrees and scratch files are deleted.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x139, Read x19, Write x16, SubagentHandback x4.

## Review verdicts and what changed

The lead's review verdicts and send-backs for this run are the 3 follow-up brief(s) above, verbatim. Independent reviewer runs for the same batch are listed under "Related runs".

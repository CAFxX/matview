# Journal: Opus review of B5 PG drift fixes

- Agent id: `a00d8cdfa603b160e`
- Launched: 2026-12-18T08:59:31.551Z (UTC); last activity 2026-12-18T14:40:34.157Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=None`, `effort=high`
- Related runs (same batch/train): [Fix batch B5 PostgreSQL P1](2026-12-18-fix-batch-b5-postgresql-p1-af131444.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-18T08:59:31.551Z)

````text
Independent adversarial code review (you are the reviewer; do NOT trust the author) of CAFxX/matview branch origin/fix/b5 (head 1e79a504; 9 files, ~+803/-16; PostgreSQL schema-drift detection). Read /home/cafxx/matview/AGENTS.md first (read-only; NEVER edit/commit or change git state in /home/cafxx/matview; use a worktree: `git fetch origin && git worktree add --detach ~/.cache/matview-work/wt-rv-b5 origin/fix/b5`; its .venv python may be used read-only: /home/cafxx/matview/.venv/bin/python). Diff: `git diff origin/master...origin/fix/b5`; new file matview/binding/_pg_evidence.py; GUIDE.md note.

What it claims (verify each against the TODO.md entries by number in `git show origin/master:TODO.md`, titles around 352/407/459): (a) when a rewrite goes through `apply_schema_ddl` (e.g. `ALTER COLUMN .. TYPE .. USING`), the script is read (sqlglot AST plus a token fallback for multi-action ALTERs sqlglot turns into an opaque command) and the affected views are marked with a sentinel `signature_hash` inside the DDL's own transaction, so a crash or failed repair still reports `drifted`, and `sync_views` rebuilds them; `ALTER COLUMN .. SET EXPRESSION` (PG17+) is caught through the signature; a same-type `ALTER COLUMN .. TYPE .. USING` run OUTSIDE matview is knowingly NOT detectable (documented); (b) enum relabel (`ALTER TYPE .. RENAME VALUE`) is now drift for enums in a column, array, domain, composite, and enums a followed function takes/returns; (c) redefined user functions are drift (callees from pg_depend, operators, aggregate support functions, via pg_get_functiondef); (d) TODO items 106/107/108 (parenthesized join FROM, WITH-list scoping, >63-char table in subquery) are claimed already fixed on master and pinned by tests; the `_UNMAINTAINED` exclusion in test_generated_code_environment.py was removed.

Try to BREAK it with native PostgreSQL (Docker runs in the Lima VM `docker`; `limactl start docker` if needed; unique name prefix `rvb5-`, `--memory 2000m`, ONE engine container at a time (use PG 18, and 15 or 19 for version-specific parts), `docker rm -fv` when done; never prune). The only oracle is the original view run live on the same engine (exact compare of values, NULLs, types, multiplicities). Probe: (1) false NEGATIVES: drift the signature misses that change results (enum relabel in nested/array/domain/composite positions, enum referenced by function in a view's WHERE, function redefined via CREATE OR REPLACE with same signature, called through another function / operator / cast / default / generated column / index expression / check constraint, SQL-language functions inlined, overloaded functions, schema-qualified and search_path-dependent resolution, extension-owned functions), `ALTER ... TYPE USING` via apply_schema_ddl in all shapes (multi-action ALTER, quoted/mixed-case names, schema-qualified, several views over the table, views over views, partitioned tables, transaction rollback/crash/failed repair mid-way: the sentinel must persist and the next sync must rebuild; concurrent writer during the rewrite); (2) false POSITIVES / regressions vs master: normal DML, TRUNCATE, VACUUM FULL, CLUSTER, pg_dump restore, `ALTER TYPE .. ADD VALUE`, unrelated function/enum changes must not trigger a rebuild (or if they do, only cheap/harmless ones); the signature's cost on registration/sync/read paths (extra catalog queries per call, per write? it must not add per-write cost; measure query counts); (3) refusals/rebuilds that now run when they should not, raw driver errors, SQL built by string concatenation with unquoted identifiers or literals (injection via type/function/schema names containing quotes), no regex over SQL (AGENTS.md rule), sqlglot AST only; (4) test quality: do the new tests fail if the code is broken (inject faults), are they deterministic/fast, native vs mocked; (5) PG versions 15/18/19 behaviour differences. Block only on defects NEW vs master; list pre-existing ones separately.

HARD RULES: shared host: `nice -n 15`, check `uptime`, at most 2 test processes at once. context-mode: redirect long output to files, print tails/verdicts. Delete your worktree, containers and scratch when done. Do not re-run flaky results to green (root-cause them).

REPORT (<=10 lines): verdict MERGE / FIX-THEN-MERGE / SEND-BACK; each defect with a minimal deterministic repro (SQL + engine/version) and observed vs expected; pre-existing findings as TODO-ready text; what you could not run.
````

## Final report 1 (verbatim, handed back 2026-12-18T09:17:58.238Z)

````text
**Verdict: FIX-THEN-MERGE.** The PR's claims hold on native PG 15.x, 18.7 and 19.0. Its new tests pass on all three (16 passed; on 15, 15 passed and the SET EXPRESSION test skipped). On master the new drift tests fail and the 106/107/108 tests pass, so 106-108 really were already fixed. The changed env tests pass on PG19 (2 passed). No regex was added, the SQL is parameterized, there is no extra cost per write, and `check_schema_drift` runs 3 more queries per view (122 to 125). Two defects are new against master, and one gap is inside the PR's own claim (c):

1. **NEW: the signature depends on the caller's search_path.** `pg_get_functiondef`, `pg_get_function_identity_arguments`/`pg_get_function_result` and `pg_get_expr` only qualify names the path cannot see.
   - Repro: `CREATE SCHEMA fs; CREATE TYPE fs.mood AS ENUM('a','b'); CREATE FUNCTION fs.g(x int) RETURNS int IMMUTABLE LANGUAGE sql AS $$SELECT x+1$$; CREATE FUNCTION fs.f(x int, m fs.mood DEFAULT 'a') RETURNS int IMMUTABLE LANGUAGE sql BEGIN ATOMIC SELECT fs.g(x)*2; END;` Register `SELECT id, fs.f(v) AS fv FROM t` with the default path, then call `check_schema_drift()` from a connection with `SET search_path=public,fs`.
   - Observed `drifted`, expected `ok` (master gives `ok`). A repair then stores the other caller's hash, so the two callers keep rebuilding the view in turn. A stored generated column `GENERATED ALWAYS AS (fs.h(v)) STORED` behaves the same way.
   - Fix: read the evidence under `set_config('search_path','pg_catalog',true)` and restore the path afterwards.
2. **NEW: a script with its own transaction control loses the mark.** `apply_schema_ddl("BEGIN; ALTER TABLE t ALTER COLUMN v TYPE int USING v*10; COMMIT")` commits the DDL, then `_lock_catalog_for_change` raises a raw `psycopg2 NoActiveSqlTransaction: LOCK TABLE can only be used in transaction blocks`.
   - No sentinel is written, the view stays stale, and drift reports `ok`. Master was silently stale but raised no error.
   - Fix: write the sentinel before the script's statements run, or refuse transaction-control statements up front.
3. **Gap in claim (c), not a regression:** `CREATE OR REPLACE AGGREGATE myagg(int) (SFUNC=sf, STYPE=int, INITCOND='100')` (was `'0'`) over a view `SELECT k, myagg(v) FROM t GROUP BY k` leaves it stale with drift `ok`. The function line for an aggregate has no `pg_aggregate` fields. Fix: hash `agginitval`, `aggminitval`, `aggtranstype`, `aggsortop`, `aggkind`, `aggfinalmodify` and `aggnumdirectargs` into it.

**Test quality (I broke the code on purpose to check the tests):** 8 of 10 faults were caught.
- Not caught: marking every view on any `USING` (`views-match-all`). The "leaves views alone" test mocks `repair_view`, which never sees the rebuild that sync does; it should check that no rebuild happened.
- Not caught: dropping argument-type seeding (only the return type is tested).
- The new entries in `mutation_testing.py` cover only the script parser, not `_pg_evidence`.

**Pre-existing, TODO-ready (same on master, PG 15/18/19):**
- **P0:** swapping the names of two same-type columns goes unseen. `ALTER TABLE t RENAME COLUMN v TO tmp; ALTER TABLE t RENAME COLUMN k TO v; ALTER TABLE t RENAME COLUMN tmp TO k` leaves `SELECT id, v FROM t` stale with drift `ok`, because the column set {name, type, not-null, pk} is unchanged. Fix: hash `attnum`.
- An enum used only inside a `BEGIN ATOMIC` body (`(enum_range(NULL::mood))[i]::text`) is not seen on `RENAME VALUE`. `pg_depend` records the type, so it could be followed.
- Already documented and still open:
  - callees named in source-text bodies (plpgsql, non-atomic SQL);
  - `DO`-block rewrites in `apply_schema_ddl`;
  - `RENAME VALUE` and `ADD VALUE` rebuild views that output the raw enum, though the result does not change (cost only).

**Not run:** the CLI path, pg_upgrade, extension-owned functions, a real process kill in the middle of a repair, the full suite and the MySQL/SQLite suites. A concurrent writer during the rewrite, a register racing the DDL and a register-vs-apply deadlock probe all came out clean, as did pg_dump restore, `TRUNCATE`, `VACUUM FULL` and `CLUSTER`.

The probe scripts are in `/tmp/claude-1000/s/179038620413/scratchpad/probe.py` and `/tmp/claude-1000/s/179038620413/scratchpad/probe2.py`. The worktrees and `rvb5-*` containers are removed.
````

## Follow-up brief 1 (verbatim, 2026-12-18T10:08:45.318Z; the harness frames it as "The coordinator sent a message while you were working")

````text
The coordinator sent a message while you were working:
Please re-review origin/fix/b5 head 89778ad8 (rebased onto master ac62bc3e; five new commits for your five points). Author's resolutions: (1) evidence read under `pg_catalog, pg_temp` via a session-level search_path set with the caller's path restored (also on error and on autocommit connections); (2) chose REFUSAL: a table-rewriting script containing BEGIN/COMMIT/ROLLBACK/SAVEPOINT/START/END/ABORT/RELEASE/PREPARE TRANSACTION raises UnsafeReplacementError before anything runs (statement kind from sqlglot tokens; scripts that rewrite nothing keep BEGIN/COMMIT); (3) function line carries the whole pg_aggregate row; (4) 'leaves views alone' compares the backing table oid before/after, new recording-cursor offline test, 7 curated mutants of `_pg_evidence`, enum lookup now seeded only from types a function depends on in pg_depend (args, result, defaults, body) replacing the arg/result lists; (5) attnum added to the evidence (swap repro), enum used only in a BEGIN ATOMIC body followed through pg_depend. Verify your repros 1-3 and the swap repro; attack the new pieces: setting search_path inside a connection (does it leak on error, in an open caller transaction, with pgbouncer-style autocommit, does it break `SET LOCAL`/user-visible state, concurrency with other threads sharing the connection); the refusal's coverage (statement kinds missed: `DO $$ ... COMMIT`, `CALL` procedures with transaction control, multi-statement strings with comments/semicolons in literals, `\\;` psql-isms, lower/mixed case keywords, `BEGIN ISOLATION LEVEL ...`, `COMMIT AND CHAIN`; and over-refusal: scripts that do NOT rewrite a table must stay allowed; what decides 'table-rewriting' — by resolved statement kind or text?); false drift from attnum (dropped columns, pg_dump/restore, `ALTER TABLE ... ADD COLUMN` at end, column-order-preserving changes: does a harmless ADD COLUMN or DROP of an unrelated column now cause an unnecessary full rebuild of every view over the table? measure which views get rebuilt; a rebuild per unrelated column change is acceptable only if cheap and documented, otherwise key attnum only on columns the view reads); pg_depend seeding completeness vs the old lists (regressions: enum in return type only / in argument only cases still caught?); the `catalog table looked up through caller's search_path` KeyError they report (pre-existing? confirm). Native PG 18 plus 15 or 19 for what differs. Same report format (<=8 lines: MERGE / FIX-THEN-MERGE / SEND-BACK + repros). Docker VM running; container prefix rvb5b-, one at a time, docker rm -fv after; no git stash.

Address this before completing your current task.
````

## Final report 2 (verbatim, handed back 2026-12-18T10:19:34.956Z)

````text
**Verdict on head 89778ad8: FIX-THEN-MERGE.** All five earlier points are fixed on native PG 18.7 and 15. But the new pieces bring three defects that master does not have.

The PR's drift tests pass on PG18 (28 passed, 107s; was 45s) and on PG15 (27 passed, 1 skipped, 86s). Five faults I injected into the new code were all caught by them. My old repros now hold: each case below was stale with drift `ok` on master and is now `drifted`, or for the `USING` script rebuilt and exact:
- different-search_path callers now agree (fixed point 1)
- `BEGIN … USING … COMMIT` is refused before anything runs
- `CREATE OR REPLACE AGGREGATE … INITCOND`
- the column-name swap
- an enum used only in a `BEGIN ATOMIC` body
- enum in return type only, default only, or array-arg plpgsql

Defects that are new against master:

1. **A caller's `SET LOCAL` search_path becomes permanent.** On a fresh connection: `BEGIN; SET LOCAL search_path = a, public;` then `check_schema_drift()`, then `COMMIT; SHOW search_path` returns `a, public`; master returns `"$user", public`. Cause: the evidence reader sets the path at session level and restores it with `set_config(..., false)`. Fix: inside an open transaction use `set_config(..., true)` for both the set and the restore; keep the session-level form only on autocommit.
2. **Over-refusal of ordinary migrations.** `apply_schema_ddl("BEGIN; ALTER TABLE t ADD CONSTRAINT tpk PRIMARY KEY USING INDEX ti; COMMIT")` raises `UnsafeReplacementError` saying it "rewrites t in place (ALTER COLUMN .. TYPE .. USING)". That happens even when no registered view reads `t`; master accepts the script.
   - It is decided from text, and on any `USING` token: the token fallback counts `USING INDEX`, and the refusal ignores whether any view reads the table.
   - By the same code, the common `BEGIN; ALTER TABLE x ALTER c TYPE bigint USING c::bigint; COMMIT` is refused, also with no view over `x`.
   - Fix: refuse only when the views to mark are non-empty, and count `USING` only after an `ALTER [COLUMN] c [SET DATA] TYPE …` clause.
3. **False drift after pg_dump/restore.** On a table that once had a dropped column (`CREATE TABLE t(id int PRIMARY KEY, junk int, k int, v int); ALTER TABLE t DROP COLUMN junk`, view `SELECT k, sum(v) AS s FROM t GROUP BY k`), the restored database reports `drifted`, so every view over such a table is rebuilt. Master reports `ok`. Fix: hash each column's rank among non-dropped columns instead of `attnum`.

**Unchanged from master:** adding or dropping an unrelated column already rebuilt the view there (the signature covers every column). `DO`/`CALL` with `COMMIT` fails inside the transaction and rolls back, so it is safe. An autocommit connection now ends exact; master left it stale.

**Pre-existing, TODO-ready:**
- `check_schema_drift()` called with `search_path = s2, public` (catalog in `public`) returns `{}` silently, not a KeyError, on master too.
- A script creating a multi-statement `BEGIN ATOMIC` function is split at the inner `;` and fails with `SyntaxError: syntax error at end of input`, on master too.
- Sharing one connection across threads gives "SAVEPOINT can only be used in transaction blocks", on master too.

**Not run:** PG19, pgbouncer itself (I used autocommit connections instead), the CLI, and the full suite. Containers, worktrees and scratch files are removed.
````

## Follow-up brief 2 (verbatim, 2026-12-18T10:50:36.141Z; the harness frames it as "The coordinator sent a message while you were working")

````text
The coordinator sent a message while you were working:
Round 3: origin/fix/b5 head 505baf3f (three new commits, one per defect you reported; rebased on master ac62bc3e). (1) 1f779b01: inside a transaction the evidence path is set/restored with set_config(..., true); only an idle autocommit connection uses the session-level form (restores on error). (2) 42dbc908: the transaction-control refusal needs a non-empty set of registered views to mark; a rewrite is recognised structurally as a comma-separated ALTER action with a top-level TYPE followed by a top-level USING (so ADD CONSTRAINT .. USING INDEX, EXCLUDE USING gist, USING in default/subquery, CREATE INDEX .. USING, quoted "using" are not rewrites). (3) 505baf3f: each column's rank among live columns (row_number()) replaces attnum (compares a table with a dropped column to a fresh table with the same live columns; pg_dump itself not run). Verify your three repros (use a real pg_dump/pg_restore for (3)), then attack the new code briefly: SET LOCAL/SET/RESET/SAVEPOINT-rollback interplay for (1) incl. psycopg2 autocommit and an aborted transaction; for (2) statement shapes (`ALTER COLUMN c SET DATA TYPE ... USING`, multiple actions, `ALTER TABLE ... ALTER c TYPE t USING (SELECT ...)`, `USING` after a comma inside parentheses, partitioned tables, `ALTER TABLE ONLY`, schema-qualified, mixed case, views over a different table must not trigger refusal; also confirm a script with BEGIN/COMMIT that rewrites a table read by a view is still refused with the remedy); for (3) the rename-swap repro still detected, DROP COLUMN + ADD COLUMN of same name/type, column reorder via rewrite. Medium effort is fine. Same report format (<=6 lines: MERGE / FIX-THEN-MERGE / SEND-BACK + repros). Container prefix rvb5c-, one at a time, docker rm -fv after; no git stash.

Address this before completing your current task.
````

## Final report 3 (verbatim, handed back 2026-12-18T10:54:54.055Z)

````text
**Round 3 verdict, head 505baf3f: FIX-THEN-MERGE.** I tested on PG18.7 only. The PR's tests pass there (32 passed, 85s).

- **(1) search_path, fixed.** The caller's path comes back as found after a caller's `SET LOCAL` (it reverts at commit) and after `SET` then `ROLLBACK`. It also does after `SAVEPOINT` plus `ROLLBACK TO`, after `RESET`, on an idle autocommit connection, and after an evidence query that fails. An autocommit connection with a SQL-level `BEGIN` is refused by the manager with `TransactionOwnershipError`.
- **(2) refusal, fixed but new hole.** `BEGIN/COMMIT` plus a rewrite of a table a view reads is refused with the remedy text. The same script on a table no view reads is accepted. Partitioned, quoted/schema-qualified, mixed-case and `SET DATA TYPE` multi-action scripts work, and `ADD CONSTRAINT … USING INDEX` / `EXCLUDE USING` no longer count as rewrites.
  - **New defect:** in the token fallback, a table whose name sqlglot reads as a keyword is missed: no mark and no rebuild. Affected names include `comment`, `name`, `format`, `filter`, `type`, `date`, `text`, `json`, `range`, `index`, `file` and `sequence`. Multi-action scripts on such tables were detected at the previous head.
  - Repro: `CREATE TABLE comment(id int PRIMARY KEY, k int, v int)`, row `(1,1,1)`, register `SELECT id, v FROM comment`, then `apply_schema_ddl("ALTER TABLE comment ALTER COLUMN v TYPE int USING v*10, ALTER COLUMN k SET STATISTICS 5")`. Observed: accepted, view stale, drift `ok`. Expected: view rebuilt and exact.
  - Fix: take any non-punctuation token as a part of the table name, not only VAR and IDENTIFIER.
- **(3) restore, fixed.** The column-swap repro is still `drifted`. A real `pg_dump | psql` and `pg_dump -Fc | pg_restore` after a dropped column both report `ok`.
  - Dropping and re-adding the last column with the same name and type goes unseen: `ALTER TABLE t DROP COLUMN v; ALTER TABLE t ADD COLUMN v int DEFAULT 7` with view `SELECT id, v FROM t` leaves it stale with drift `ok`, and through `apply_schema_ddl` too. Master is the same, so it is not new against master. Round 2's `attnum` caught it, and the rank does not.
  - After a restore that case cannot be told apart from a fresh table, so detecting it costs one rebuild after a restore. You need to choose: `attnum` (or a dropped-column count) with that one-off rebuild documented, and/or `apply_schema_ddl` marking views whose table a script drops a column from. Otherwise track it in TODO.
- **Not run:** PG15/19 for this round, and the full suite. The container, worktrees and scratch files are removed.
````

## Follow-up brief 3 (verbatim, 2026-12-18T12:20:55.872Z; the harness frames it as "The coordinator sent a message while you were working")

````text
The coordinator sent a message while you were working:
Round 5 on origin/fix/b5 head 4073b4ff (rebased onto master b4d9ef0f+): the author REPLACED the script-text/token recognisers (the thing you broke in rounds 1-4) by a catalog before/after diff. `apply_schema_ddl` fingerprints every relation a registered view reads (as reported at registration; bare names when none) before and after the script inside the script's own transaction: relfilenode, relname, relkind, every pg_attribute slot incl. dropped (attnum, attname, attisdropped); any difference marks the views reading that relation with the sentinel; `sync_views` rebuilds. Transaction control is decided by construction: `txid_current()` before/after the script; if different the script ended our transaction -> rollback to resync the driver, re-fingerprint, mark in a fresh transaction; nothing is refused any more (remaining window: crash between the script's own COMMIT and our mark commit). Pure decision function `_views_over_changed_relations`. Net -260 lines. Review it as a fresh design, adversarially, natively on PG 18 (and 15/19 for differences): (1) false NEGATIVES: anything that changes what a view returns without changing the fingerprint: same-type USING rewrite, rewrites by DO/function/procedure/event-trigger side effects, views over views / matviews / partitioned tables / partitions attached or detached (the partition is a new relation: is the parent's view marked?), inheritance, tables reached only through a function/SQL-language function body/ domain / type / enum / operator, schema-qualified and search_path-dependent resolution, relations a view reads that the engine reported at registration but later replaced (DROP+CREATE with same name -> new oid), renamed relations (relname in fingerprint), column type change without rewrite (binary-coercible) — does the existing signature catch it?, enum/function redefinition (the 352/407/459 signature evidence still works through sync_views?), ALTER ... SET (storage params), RLS policies, generated column expression change without rewrite, CHECK/default changes; (2) false positives/cost: scripts touching only unrelated tables mark nothing; fingerprint cost on schemas with many relations (query count and rows; scoped to the view's relations only); VACUUM FULL/CLUSTER/TRUNCATE inside a script cause only a cheap rebuild; (3) the transaction-control handling: scripts with BEGIN/COMMIT/ROLLBACK/SAVEPOINT/COMMIT AND CHAIN/DO blocks with COMMIT/procedures with COMMIT, errors in the middle (what is the final state, is the sentinel ever lost, can the writer's connection be left in an aborted/unknown transaction, is TransactionOwnershipError raised when the caller owns the transaction), concurrent writers/registers during apply_schema_ddl, lock ordering/deadlock with the catalog lock; (4) regression vs earlier rounds' fixes (search_path restoration of the evidence reader, aggregates, attnum/live-rank, keyword names) and test quality: inject faults (drop relfilenode, drop slots, skip after-snapshot, skip txid check) and check tests fail; flakiness (the teardown fix 4073b4ff). Report <=8 lines: MERGE / FIX-THEN-MERGE / SEND-BACK + repros + TODO text. Container prefix rvb5d-, one at a time, docker rm -fv after; no git stash; high effort.

Address this before completing your current task.
````

## Final report 4 (verbatim, handed back 2026-12-18T12:51:02.783Z)

````text
**Round 5 verdict on 4073b4ff: SEND-BACK.** The before/after catalog comparison is a sound design and fixes every repro from earlier rounds. But the last commit deletes 55 of master's curated mutants, and the transaction handling silently loses part of a script.

Native PG 18.7 and 15: the PR's tests pass (PG18 32 passed; PG15 31 passed and 1 skipped, twice in a row against the same database, so the teardown fix holds).

1. **Blocker: 4073b4ff ("tear down the table…") deletes 472 lines of `mutation_testing.py`.** These are 55 `Mutant(...)` entries already on master (e.g. `sqlite-integer-argument-case-branches-not-checked`) that have nothing to do with this PR. `git diff origin/master...origin/fix/b5 -- mutation_testing.py` shows +58/-444. Restore them.
2. **New against master: statements after the script's own COMMIT are silently rolled back.**
   - Repro: `apply_schema_ddl("ALTER TABLE t ALTER COLUMN v TYPE int USING v*10; COMMIT AND CHAIN; ALTER TABLE u ADD COLUMN z int")`. Same with `…; COMMIT; BEGIN; ALTER TABLE u ADD COLUMN z int`.
   - Observed: no error, `u.z` absent. Master: `u.z` present.
   - Cause: `self._rollback()` after the transaction id changed discards the transaction the script left open. Fix: commit it instead, then mark. Replacing the rollback with a commit leaves every test green, so this path has no test.
3. **Sentinel lost when the script fails after its own COMMIT.** `apply_schema_ddl("ALTER TABLE t ALTER COLUMN v TYPE int USING v*10; COMMIT; SELECT 1/0")` leaves the view stale with drift `ok` (master is the same). Fix: on error, if the transaction id changed, take the after-fingerprint and mark in a fresh transaction before re-raising.
4. **Cost: the plan of every view is rebuilt one extra time on every `apply_schema_ddl`.** With 30 views and an unrelated `CREATE INDEX`: 2938 queries, 11.5s, against master's 2092 queries, 6.0s (+846 queries, about +90% latency). The views' relation lists could be stored in the catalog, or reused by the sync step.

**Verified fixed natively (every case below was stale with drift `ok` on master):**
- the same-type `USING` rewrite, plain, inside `BEGIN/COMMIT`, after `COMMIT`, under `RELEASE SAVEPOINT`, and on an autocommit connection
- a rewrite done by a DO block or by a procedure
- a keyword-named table (`comment`)
- dropping and re-adding a column; the column-name swap
- a view over a plain view; a partitioned table
- enum relabel, function redefinition and aggregate `INITCOND`, all applied through `apply_schema_ddl`
- a schema-qualified table under a different search_path
- a concurrent writer during the rewrite (now exact)

**No change, as expected:** rollback paths (`BEGIN…ROLLBACK`, `ROLLBACK TO`, an error before any commit, DO with COMMIT) leave nothing marked and nothing stale. Scripts touching only unrelated tables, `SET (fillfactor)`, `SET TABLESPACE`, CHECK and DEFAULT changes cause no rebuild; `TRUNCATE` and `CLUSTER` in a script cause one, as GUIDE says. Attach and detach of a partition work. A caller-owned transaction gets `TransactionOwnershipError`. A register racing the apply was serialized (no stale view) and the register-vs-apply deadlock probe found none.

**Fault injection:** dropping `relfilenode`, dropping the column slots, using the before-snapshot as the after-snapshot, and skipping the transaction-id check each fail the tests. Leaving dropped slots out of the fingerprint survives, but it changes nothing (a re-added column gets a new slot number anyway).

**TODO (pre-existing):** an IMMUTABLE SQL function that reads another table hides that table's rewrite. Repro: `CREATE TABLE r(x int)`, row `5`, `CREATE FUNCTION fr(i int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1 + (SELECT max(x) FROM r)'`, register `SELECT id, fr(v) AS z FROM t`, then `apply_schema_ddl("ALTER TABLE r ALTER COLUMN x TYPE int USING x*100")`. The view stays stale with drift `ok` (PG15/18, master too; the same class as H16-03).

**Not run:** PG19, RLS (needs a non-superuser role), the full suite. The containers, worktrees and scratch files are removed.
````

## Follow-up brief 4 (verbatim, 2026-12-18T14:23:05.453Z; the harness frames it as "The coordinator sent a message while you were working")

````text
The coordinator sent a message while you were working:
Round 6 on origin/fix/b5 head 6ea85891 (based on master b4d9ef0f). Author's fixes for your 4 items: (1) mutation_testing.py now +85/-0 vs master, all 473 master mutant names present (verify yourself with a script), full curated run 485/485 (7 pg-nondet/nnd/var-rep had errored because `_compute_signature` read `self.conn` in a connection-less fixture: fixture sets conn=None; check that this is not masking a product regression: could `_compute_signature` with conn None in production silently skip evidence?); (2) script's open transaction is now COMMITTED (not rolled back), then compared+marked in a fresh one (tests: COMMIT AND CHAIN, COMMIT+BEGIN, COMMIT then a bare statement, open transaction with DDL at end, ROLLBACK after COMMIT); (3) on error after the script's own COMMIT: rollback, fingerprint, mark in a fresh transaction, re-raise the original error; script that committed nothing marks nothing; (4) cost: `_tables_by_view` reads each view's source tables from the catalog (keys of `partitions_json`) and compiles nothing; fingerprint is one batched query; partition/inheritance walk moved into SQL. Author's numbers PG18, 30 views, CREATE INDEX: master 2152 q / 6.5-8.3 s; round5 2968 / 10.7-13.9; now 2309 / 8.1-8.9 (remaining +157 queries are sync_views' per-view signature-evidence reads, ~5 per view). Review the delta adversarially (native PG 18, plus 15): re-run your earlier repros (COMMIT AND CHAIN / COMMIT;BEGIN losing u.z; COMMIT; SELECT 1/0 stale), views registered BEFORE this change (is `partitions_json` always present and complete? what if a view over a table later partitioned/attached/detached, or a view over a view/matview: do the keys include the underlying relations the fingerprint needs?), a view whose catalog row lacks partitions_json (hand-edited / older), inheritance children, concurrent register during apply, error paths leaving connection in aborted transaction, TransactionOwnershipError when caller owns the transaction, +157 queries acceptability, fault injection of the new tests. Report <=8 lines: MERGE / FIX-THEN-MERGE / SEND-BACK + repros. Container prefix rvb5e-, one at a time, docker rm -fv after, no git stash, high effort.

Address this before completing your current task.
````

## Final report 5 (verbatim, handed back 2026-12-18T14:40:34.105Z)

````text
**Round 6 verdict on 6ea85891: MERGE.** I found no defect that is new against master. The two gaps below exist on master too and can go to TODO.

- **(1) Mutants:** I parsed both files with `ast`. All 473 master `Mutant` names are present, the branch has 485 with no duplicates, and the diff removes no lines from `mutation_testing.py`. The fixture's `conn=None` hides nothing: evidence is read only when a plan names engine tables or functions, and with tables present a `None` connection would raise rather than skip. Production code never constructs a manager without a connection.
- **(2) and (3) Transaction handling (PG18.7 and PG15):**
  - `…; COMMIT AND CHAIN; ALTER TABLE u ADD COLUMN z int` and `…; COMMIT; BEGIN; ALTER u …` now keep `u.z`, and a trailing `ROLLBACK` is honored.
  - `…; COMMIT; SELECT 1/0` and `COMMIT; <rewrite>; SELECT 1/0` raise the original error, and drift then reports `drifted` (it was `ok` on master).
  - A script that fails before committing anything marks nothing, and the connection is usable after every error path.
  - `TransactionOwnershipError` is still raised when the caller owns the transaction, and the caller's uncommitted row is not committed.
- **(4) Watched relations:** the keys of `partitions_json` are all quoted, qualified base tables, including those reached through nested plain views, joins and EXISTS subqueries, with partitions walked in SQL. Every one of these cases rebuilds and ends exact:
  - views over nested views, a join, a subquery
  - partitioned tables, subpartitions, a partition attached after registration then truncated, attach with rows
  - quoted mixed-case schemas, a script that changes `search_path`, a table renamed away
- **Tests:** they pass on PG18 and PG15 (37 passed, 1 skipped). I injected four faults (rolling back instead of committing, no marking on error, no partition/inheritance walk, an empty watched set) and each one fails the tests.
- **Cost:** 30 views with an unrelated `CREATE INDEX` take 2249 queries against master's 2092 (+157, about 5 per view), 5.3s against 4.1s on a shared, noisy host. I find that acceptable.
- **TODO (on master too, not blocking):** a view registered by another session while the script runs, after the script's own COMMIT, is not marked.
  - Repro: `apply_schema_ddl("COMMIT; SELECT pg_sleep(2); ALTER TABLE t ALTER COLUMN v TYPE int USING v*10")`, while a second connection registers `mw AS SELECT k, sum(v) FROM t GROUP BY k` at 0.5s.
  - Observed: `mw` stale with drift `ok`, on PG18 and PG15.
  - Fix: read the views to mark from the catalog again at marking time, against the before-fingerprints.
- **TODO (on master too):** a view whose `partitions_json` is NULL is not watched, and its drift reports `ok`. Repro: `UPDATE __matview_catalog SET partitions_json = NULL`, then a same-type `USING` rewrite leaves the view stale. Suggested fix: report a missing snapshot as drift or `invalid`, or mark such views on any change to a watched relation.
- **Not run:** PG19 and the full suite. The containers, worktrees and scratch files are removed.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x98, Read x22, mcp__plugin_context-mode_context-mode__ctx_execute x11, Write x7, SubagentHandback x5.

## Review verdicts and what changed

The lead's review verdicts and send-backs for this run are the 4 follow-up brief(s) above, verbatim. Independent reviewer runs for the same batch are listed under "Related runs".

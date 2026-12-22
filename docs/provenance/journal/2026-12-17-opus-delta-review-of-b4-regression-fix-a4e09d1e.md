# Journal: Opus delta review of B4 regression fix

- Agent id: `a4e09d1e00572e3f5`
- Launched: 2026-12-17T12:22:20.838Z (UTC); last activity 2026-12-17T17:16:13.932Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=true`, `effort=medium`
- Related runs (same batch/train): [Fix batch B4 (SQLite drift, nondeterminism)](2026-12-17-fix-batch-b4-sqlite-drift-nondeterminism-abc932b3.md), [Opus review of fix/b4](2026-12-17-opus-review-of-fix-b4-a35868a8.md), [Fix B4 regression on MySQL/MariaDB apply_schema_ddl](2026-12-17-fix-b4-regression-on-mysql-mariadb-apply-schema-aa370d96.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T12:22:20.838Z)

````text
Independent delta review (do not trust the author) of commit fc894c9e on origin/fix/b4 (parent 2dbd96b6; master e1c48fa9) of CAFxX/matview. Read AGENTS.md first. Context: an earlier Opus review found a regression vs master in `apply_schema_ddl`: it repaired EVERY drifted view in the catalog and on MySQL/MariaDB raised `UnsafeReplacementError` after the DDL had committed. The fix: apply_schema_ddl repairs each drifted view independently and attempts all; a failed repair is rolled back alone; views that stay drifted are reported together in a new exported `DriftAfterDdlError` ('DDL applied and committed, do not run it again', per-view remedy); MySQL/MariaDB complete views are not repaired (remedy drop_view()+register_view()); views with an unfinished backfill are not repaired (remedy repair_view()); a refusal raised by the post-DDL `sync_views` is wrapped in the same error; docstring says what is refused before anything runs (UnsafeReplacementError, nothing executed) vs reported after (DriftAfterDdlError); docs/internal-api.md updated. Also: SQLITE_APPLICATION_FUNCTION note now names create_function/create_aggregate/create_window_function per kind (`ViewSpec.application_functions` now holds (name, kind) pairs; check every consumer/serialization/hash/equality/pickle/JSON of ViewSpec and catalog entries for that type change incl. CLI JSON output and diff_views). Hunt: (1) cases where the DDL is applied and the caller is NOT told (silent staleness) or told wrongly; per-view rollback correctness on PG (aborted transaction state: next view still repaired? SAVEPOINT use), MySQL/MariaDB (implicit commits around DDL: a failed repair must not leave a half-built view or orphan triggers), SQLite; (2) transaction/lock handling when another connection writes during the repair loop; a repair that succeeds partially (backing table rebuilt, triggers not); (3) behaviour with `populate=False` views and incomplete backfill; (4) the CLI `--apply` path and exit codes on DriftAfterDdlError; (5) error-type hierarchy: does DriftAfterDdlError subclass something callers catch broadly (e.g. UnsafeReplacementError, RuntimeError) in a way that now hides it, is it exported in matview/__init__ and the facade matview_sync; (6) test sensitivity: mutate 3 new rules and confirm tests fail; are the new native tests (test_registration_replacement.py on MySQL/MariaDB/PG) independent of the implementation. Run natively on MySQL 8.4, MariaDB 11.8 and PG 18 (test_registration_replacement, test_registration_lifecycle, test_cli_diff + any test you write) — one engine container at a time, `--memory 2000m`, fresh container per module, prefix rvb4f-, `docker rm -fv` right after, Lima VM `docker`, nice -n 15 (other agents share docker); worktree ~/.cache/matview-work/wt-rvb4f detached at origin/fix/b4; never edit /home/cafxx/matview; venv python read-only /home/cafxx/matview/.venv/bin/python; do not push/comment. Rules ~/.claude/CLAUDE.md (context economy, delete worktree/containers/scratch). Block only on defects vs master. Report <=8 lines: verdict MERGE / FIX-THEN-MERGE / SEND-BACK with minimal repros, what you could not run.
````

## Final report 1 (verbatim, handed back 2026-12-17T12:29:04.466Z)

````text
**Verdict: MERGE.** I found no defect versus master (e1c48fa9). Master never repaired after `apply_schema_ddl`. In my SQLite probe, a renamed-table swap leaves a view's triggers on `t_old`: master returns silently with the view going stale, and fc894c9e repairs it or raises `DriftAfterDdlError`. This branch is strictly better.

- **Native runs, all green.** On PG 18, MySQL 8.4 and MariaDB 11.8, `test_registration_replacement`, `test_registration_lifecycle` and `test_cli_diff` all passed (PG 18 + 33 + 21 passed, MySQL and MariaDB 16 + 18 + 33 each). The new PG test ran on its own and passed. The SQLite and other non-native modules: 106 passed.
- **Not yet covered, but master behaves the same (record in TODO).** If the DDL makes a view uncompilable, the post-DDL `sync_views` raises a raw `UnsupportedMaterializedViewError` after the DDL has committed. The caller is told wrongly: it looks like a refusal before anything ran. Repro on SQLite: register `CREATE VIEW mv AS SELECT g, SUM(v) AS s FROM t GROUP BY g`, then `apply_schema_ddl("ALTER TABLE t RENAME COLUMN v TO vv")`; the column is renamed and committed. The fix only wraps `UnsafeReplacementError`, so the commit message's "a refusal from sync_views is wrapped" holds only for that class. Suggested fix: wrap any exception from `sync_views` in `DriftAfterDdlError`.
- **Mutation testing: 4 of 5 killed.** Killed: dropping the backfill refusal, stopping after the first failed repair, dropping the MySQL refusal, and not wrapping `UnsafeReplacementError`. Removing the per-view `self._rollback()` in the repair loop survives on both SQLite and PG 18. Either `repair_view` already rolls itself back, or nothing tests that rule. Worth a test where the repair fails outside `repair_view`'s own handling, or delete the line if it is redundant.
- **CLI.** `--apply` calls `apply_schema_ddl(..., auto_sync_views=False)`, so the CLI never raises `DriftAfterDdlError` and its exit codes don't change.
- **Error type and exports.** `DriftAfterDdlError` subclasses `RuntimeError`, not `UnsafeReplacementError`, so code catching `UnsafeReplacementError` won't swallow it. It is exported in `matview/__init__` and reaches the `matview_sync` facade through `import *`.
- **`application_functions` pairs.** `ViewSpec.application_functions` is used only by `native_functions`, `planner` and the `manager` spec copy; it isn't serialized anywhere else, and the new `details["kinds"]` is JSON-safe.
- **Rollback state.** On SQLite, both with the default connection and with `isolation_level=None`, a failed repair leaves the view's objects and rows unchanged and no transaction open. Populate=False views with unrelated DDL stay `backfill_incomplete` and no error is raised.
- **Not run.** I didn't write a live concurrent-writer test for the repair loop; that judgement is from reading the code (each repair runs in its own transaction and re-takes the catalog lock). Worktrees, scratch files and every `rvb4f-` container are deleted.
````

## Follow-up brief 1 (verbatim, 2026-12-17T17:16:01.324Z; the harness frames it as "The coordinator sent a message while you were working")

````text
The coordinator sent a message while you were working:
The machine restarted and interrupted your review of origin/fix/b4 head fc894c9e; Docker (Lima VM `docker`) is running again with no containers. Resume and finish it (same brief and report format: <=8 lines, verdict MERGE / FIX-THEN-MERGE / SEND-BACK with minimal repros). Recreate containers as needed (one at a time, prefix rvb4f-, docker rm -fv after).

Address this before completing your current task.
````

## Final report 2 (verbatim, handed back 2026-12-17T17:16:13.869Z)

````text
**Verdict: MERGE.** The review of fc894c9e had already finished before the restart, so nothing needed re-running: the head is still fc894c9e and no rvb4f containers, worktrees or scratch files are left. I found no defect versus master (e1c48fa9). In a SQLite probe, a renamed-table swap leaves a view's triggers on `t_old`: master returns silently and the view goes stale, while this branch repairs it or raises `DriftAfterDdlError`.

- **Native runs, all green.** On PG 18, MySQL 8.4 and MariaDB 11.8, `test_registration_replacement`, `test_registration_lifecycle` and `test_cli_diff` passed (PG 18 + 21 + 33; MySQL and MariaDB 16 + 18 + 33 each). The new PG test ran and passed on its own. The non-native modules gave 106 passed.
- **TODO, same behaviour as master.** When the DDL leaves a view uncompilable, the post-DDL `sync_views` raises a raw `UnsupportedMaterializedViewError` after the DDL has committed, so the caller wrongly reads it as a refusal before anything ran. Repro on SQLite: register `CREATE VIEW mv AS SELECT g, SUM(v) AS s FROM t GROUP BY g`, then run `apply_schema_ddl("ALTER TABLE t RENAME COLUMN v TO vv")`; the rename is committed. Only `UnsafeReplacementError` gets wrapped, so the fix should wrap any exception from `sync_views` in `DriftAfterDdlError`.
- **Mutation testing: 4 of 5 caught.** The tests fail when the backfill refusal is removed, when the loop stops after the first failed repair, when the MySQL refusal is removed, and when the `UnsafeReplacementError` wrap is removed. Removing the per-view `self._rollback()` goes undetected on SQLite and PG 18: either `repair_view` already rolls itself back, or nothing tests it. Add a test or delete the line.
- **CLI.** `--apply` calls `auto_sync_views=False`, so `DriftAfterDdlError` never reaches the CLI and exit codes are unchanged.
- **Error type and exports.** `DriftAfterDdlError` subclasses `RuntimeError`, not `UnsafeReplacementError`, so nothing that catches the latter hides it. It is exported from `matview/__init__` and reaches `matview_sync` through `import *`.
- **`application_functions` pairs.** Only `native_functions`, `planner` and the manager's spec copy consume them, and nothing else serializes them. The new `details["kinds"]` is JSON-safe.
- **Rollback and `populate=False`.** On SQLite, with both the default connection and `isolation_level=None`, a failed repair leaves the view's objects and rows unchanged and no transaction open. A `populate=False` view with unrelated DDL raises no error and stays `backfill_incomplete`.
- **Not run.** There is no live concurrent-writer test of the repair loop. My view that it is safe comes from reading the code: each repair runs in its own transaction and re-takes the catalog lock.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x32, Read x17, SubagentHandback x2.

## Review verdicts and what changed

The lead's review verdicts and send-backs for this run are the 1 follow-up brief(s) above, verbatim. Independent reviewer runs for the same batch are listed under "Related runs".

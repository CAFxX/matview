# Journal: Fix batch B4 (SQLite drift, nondeterminism)

- Agent id: `abc932b3727d3a155`
- Launched: 2026-12-17T11:27:01.468Z (UTC); last activity 2026-12-17T11:44:28.398Z
- Model: sonnet; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=sonnet`, `run_in_background=true`
- Related runs (same batch/train): [Opus review of fix/b4](2026-12-17-opus-review-of-fix-b4-a35868a8.md), [Fix B4 regression on MySQL/MariaDB apply_schema_ddl](2026-12-17-fix-b4-regression-on-mysql-mariadb-apply-schema-aa370d96.md), [Opus delta review of B4 regression fix](2026-12-17-opus-delta-review-of-b4-regression-fix-a4e09d1e.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T11:27:01.468Z)

````text
You are a FIX agent for CAFxX/matview (read AGENTS.md first: MV must equal the live view exactly; no tolerances; no regex SQL parsing; never weaken tests; refusal is last resort; CLI is the product surface; unreleased: no backcompat). Your batch: B4 in ~/.cache/matview-work/fixqueue.md (read section 3's common preamble and the B4 entries in section 2; item line anchors refer to TODO.md at origin/master 61102c61, the full table is ~/.cache/matview-work/fixqueue-items.tsv; master is now e1c48fa9: line anchors may have shifted: locate items by their bold title). Close the batch's items: for EACH item reproduce first with a deterministic failing test (regression from the documented contract, oracle = the live view on SQLite), fix the cause (simplest sound design; generalize; delete what becomes obsolete), one commit per item with a conventional subject. Work in a NEW worktree ~/.cache/matview-work/wt-fix-b4 on local branch fix/b4 from origin/master (fetch first); push ONLY to origin `fix/b4` (side branch, normal push, ONE push at the end, no PR, no workflow dispatch, never master/other branches; do not touch /home/cafxx/matview; venv python usable read-only /home/cafxx/matview/.venv/bin/python). Do NOT edit TODO.md (list per item in your report: title, status fixed/partially/not-reproducible/needs-design, test names, mutant names). Add curated mutants (mutation_testing.py) for each new rule and confirm KILLED. If an item turns out larger than M or needs a design decision, stop on it, note why, move on. Gates before the push (CI is scarce; failures the local gate catches are unacceptable): ruff check (uvx 'ruff>=0.17.6,<0.18'), pyright 0 errors (`pyright --pythonpath /home/cafxx/matview/.venv/bin/python`), scripts/test_presubmit.py, test_p2_ci_matrix_verification.py, scripts/test_ci_lookup.py, test_readme_examples.py, test_sql_construct_showcase.py (regenerate docs/sql-showcase with scripts/sql_showcase.py if generated SQL changed), test_no_regex_sql_parsing.py, every offline module touching the changed code, the curated mutants of the touched files, and the CI sqlite job offline pool exactly as ci.yml runs it ('Run the full test suite and the offline test modules in parallel', scripts/ci_parallel.py --jobs 4) when you change production code; new test modules must be wired into Makefile REGRESSION_TESTS and ci.yml tasks as sibling modules are (see fix/b1 commit for the pattern: git show origin/fix/b1 --stat). Rules (global ~/.claude/CLAUDE.md): narrowest tests first, nice -n 15 / ionice, one heavy job at a time (other agents share the machine), never flaky (root-cause), context economy (ctx_execute-style summaries, never dump raw logs), delete worktree/scratch when done. Commit messages end with 'Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>' and 'Claude-Session: https://claude.ai/code/session_013hkWpA66GGXMMCT1ncuQv6'. Report <=12 lines on completion or blocked: branch SHA (remote verified), per-item status table, gate durations, net size, what was not run.
````

## Final report 1 (verbatim, handed back 2026-12-17T11:44:28.158Z)

````text
B4: 4 of 5 items fixed in 4 commits, 337 already fixed. Branch `fix/b4` is pushed. Remote head verified as 2dbd96b6cbb7 on top of origin/master e1c48fa9. No PR and no TODO.md edits. The local worktree and branch are deleted; the remote branch stays.

| TODO title (start) | status | tests | mutants (all KILLED) |
|---|---|---|---|
| H15-05 `repair_view()` after table swap | fixed, 3d7b963e | `test_sqlite_schema_lifecycle.RepairAfterTableSwapTests.test_repair_view_moves_the_triggers_to_the_table_now_named_as_the_source` (also with `legacy_alter_table=ON`) | `drift-ignores-triggers-on-a-renamed-table` |
| H15-06 `apply_schema_ddl()` returns, view diverges | fixed, bdeb0211 (swap and DROP/CREATE); its ADD COLUMN case is closed by the H15-07 commit | `RepairAfterTableSwapTests.test_sync_views_reports_the_swap_like_check_schema_drift`, `ApplySchemaDdlTests.test_a_table_swap_is_resynchronized`, `.test_a_dropped_and_recreated_table_is_resynchronized`, `.test_an_unfinished_backfill_is_not_completed_by_unrelated_ddl`, `.test_a_column_added_under_select_star_reaches_the_view` | `sync-views-ignores-triggers-on-a-renamed-table`, `apply-schema-ddl-leaves-drifted-views-unrepaired`, `apply-schema-ddl-repairs-an-unfinished-backfill` |
| H15-07 `SELECT *` keeps old columns after ADD COLUMN | fixed, 4a9ce2c5 | `SelectStarFollowsAddColumnTests.test_repair_view_expands_the_star_again` (4 star shapes), `.test_the_stored_definition_is_the_one_written` | `sqlite-select-star-stored-expanded` |
| H16-08 application-defined function absent on another connection | fixed (announce + GUIDE.md), 2dbd96b6 | in `test_native_function_classification.SqliteApplicationFunctionDeterminismTests`: `test_every_writer_connection_must_define_the_application_functions_a_view_calls`, `test_a_classified_spec_compiled_offline_with_indexes_keeps_its_application_functions`, `test_a_view_over_built_in_functions_only_announces_nothing`, `test_a_writer_that_lacks_the_function_fails_every_write` | `sqlite-application-function-note-not-emitted`, `sqlite-built-in-function-announced-as-application-function`, `sqlite-application-functions-lost-on-the-spec-copy`; existing `sqlite-nondeterministic-calls-not-recorded` re-pointed |
| H15-01 non-deterministic functions accepted as `algebraic_delta` | already fixed by master commit 18e59cd1, no new commit | existing `SqliteApplicationFunctionDeterminismTests` | existing mutants |

- **337 check:** On master, a Python UDF without `deterministic=True`, `random()`, `randomblob`, `sqlite_version()` and `date('now')` are all refused with `NONDETERMINISTIC_EXPR`. A UDF registered `deterministic=True` registers, as intended. sqlean is not installed here, so `uuid4()` could not be run as a real function.
- **Fix design:**
  - `check_schema_drift()`, `sync_views()` and `repair_view()` now share one trigger-drift definition (`_trigger_drift_of`). It adds the relation check, which catches triggers left on a renamed table.
  - `apply_schema_ddl()` now repairs views that `sync_views()` reports as drifted, except `backfill_incomplete`.
  - For SQLite only, the catalog keeps `SELECT *` as written. PostgreSQL and MySQL/MariaDB freeze the column list at view creation, so they are unchanged.
  - 486 adds the note `SQLITE_APPLICATION_FUNCTION`, in `plan.strategy_diagnostics` and the recommendations.
- **Removed or merged:** the unused `_views_missing_triggers`, the planner's `strategy_map` dict (copied in 3 places, now one constant), and `with_sqlite_nondeterministic_calls`, replaced by `with_sqlite_function_classes`. Two existing mutants were updated for the rename.
- **New module wiring:** `test_sqlite_schema_lifecycle.py` is wired into the Makefile `REGRESSION_TESTS` and the ci.yml offline pool.
- **Gates (all green):**
  - ruff.
  - pyright: 0 errors, 16 s.
  - `scripts/test_presubmit.py` 8 s, `test_p2_ci_matrix_verification.py` 6 s, `scripts/test_ci_lookup.py` 4 s, `test_readme_examples.py` 16 s, `test_sql_construct_showcase.py` 13 s, `test_no_regex_sql_parsing.py` 1 s.
  - Touched modules: `test_matview_sync`, `test_registration_*`, `test_p1_manager_safety`, `test_sqlite_strict_diagnostics`, `test_p0_pk_swap_and_collation`, `test_p1_sqlglot_builders`, `test_cli_diff`, `test_native_function_classification`.
  - The ci.yml SQLite offline pool (`ci_parallel.py --jobs 4`, 69 tasks, including `sql_showcase.py --check`): exit 0, wall 262 s.
  - The 58 curated mutants for `manager.py`, `planner.py` and `native_functions.py`: 58/58 killed, 66 s.
  - The generated SQL did not change, so `docs/sql-showcase` was not regenerated.
- **Net size:** 11 files, +409 / -59. Code +129 / -56, tests +209, docs +10 (GUIDE.md), other +61 / -3 (Makefile, ci.yml, mutation_testing.py).
- **Not run:**
  - No PostgreSQL or MySQL/MariaDB container tests.
  - The `sync_views()` change (relation check, which already ran in `check_schema_drift()` on every engine) and the `apply_schema_ddl()` repair loop apply to every engine, so native engines are untested for them.
  - The M4 census step, and Python 3.15.
  - Opus review (the brief did not require it for B4).
- **Merge:** `fix/b1` also appends to `mutation_testing.py`, Makefile and ci.yml, so expect trivial conflicts.
- **Scratchpad:** I deleted loose files in the shared scratchpad `/tmp/claude-1000/s/179038620413/scratchpad` with `rm -f`. They were mine, but another agent's loose files there may be gone too. Its subdirectories are untouched.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x62, mcp__plugin_context-mode_context-mode__ctx_execute x39, Read x23, Write x1, Edit x1, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

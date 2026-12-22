# Journal: Opus review of B8 test-infra branch

- Agent id: `aad455e90fcb3dfa6`
- Launched: 2026-12-18T13:30:19.198Z (UTC); last activity 2026-12-18T13:44:32.121Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=None`, `effort=medium`
- Related runs (same batch/train): [Fix batch B8 test-infra flaky/guards](2026-12-18-fix-batch-b8-test-infra-flaky-guards-a5ed81ff.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-18T13:30:19.198Z)

````text
Independent adversarial review (you are the reviewer; do NOT trust the author) of CAFxX/matview branch origin/fix/b8 (head 2bb0018a; 9 commits on master b4d9ef0f-ish; test infrastructure plus one product deletion in matview/dialects/base.py). Read /home/cafxx/matview/AGENTS.md first (read-only; NEVER edit/commit or change git state in /home/cafxx/matview; NEVER use `git stash`; use a worktree: `git fetch origin && git worktree add --detach ~/.cache/matview-work/wt-rv-b8 origin/fix/b8`; its .venv python may be used read-only: /home/cafxx/matview/.venv/bin/python). Diff: `git diff origin/master...origin/fix/b8` (check `git log --oneline origin/master..origin/fix/b8`). The commits: (1) 94b422e0 `extract_required_jobs` raises PlanError when a job is needed but required on no path, or in the workflow but not in `needs`, with 3 mutation cases in scripts/test_presubmit.py; (2) 0e74e04d `fuzz_failure_report.py --job-status` writes fuzz-failures.md only when the shard failed/errored/has no manifest; 4 workflow call sites pass it; node-gated test; (3) 0768bb65, 824034d9, 7c4e0056 flaky timing tests in PostgreSQL (test_pg_statement_maintenance.py, test_concurrent_backfill.py) rewritten to use row counters (pg_stat_xact), server lock_timeout/statement_timeout and pg_stat_activity state instead of clocks; (4) dc613bed `test_sqlite_integer_provability.py` was a test bug on SQLite 3.53+ (STRICT generated INTEGER column now enforces INTEGER); wording of 'triggers nested too deep' errors accepted in two modules; CI: the `python-deferred` 3.13 rows now run on a uv-managed CPython that bundles SQLite 3.54.1, 3.14 keeps the system library, a deferred contract test fails if that step is removed (the workflow step itself has never run); (5) 7493c55f deletes `NumericTolerance`, ULP/tolerance helpers, bipartite matching in `_rows_equal`, all `tol=`/`column_tolerances` parameters, 17 tests of pure Python float arithmetic or the budget, trims 9 more (net -877 test lines); (6) 9a8ed1c7 + 2bb0018a delete the `subquery_depth is None and` rowid guard in matview/dialects/base.py claiming it was dead (19 views gave byte-identical trigger SQL without it; a new test with 9 subquery-rowid views and a spy asserts no subquery ever reaches the rewriter; curated mutant `sqlite-implicit-rowid-not-bound-to-the-row-written` retargeted).

Review for: (a) product change (6): is the guard really dead on ALL engines/shapes (rowid rewriting in correlated subqueries, scalar subqueries in SELECT/WHERE/HAVING/ORDER BY, EXISTS/IN, CTEs, derived tables, set operations, window frames, LATERAL-like shapes on SQLite; implicit rowid vs INTEGER PRIMARY KEY vs WITHOUT ROWID; `_rowid_`/`oid`; self-referencing subqueries): try to construct a view where deleting the guard changes the generated SQL or the result vs the live view (SQLite, python sqlite3, live view is the oracle; check after registration and DML); (b) test deletions (5): confirm each deleted test only exercised Python arithmetic/the tolerance budget and that no real-engine assertion or an unrelated behaviour was lost (compare coverage: run the touched modules with and without the deleted tests under `coverage` or compare mutant kills on the oracle; `mutation_testing.py` for oracle-related mutants); the exactness rule in AGENTS.md says floats must be BIT-IDENTICAL: check `_values_equal` and whether any remaining comparison still tolerates anything (the author reports -0.0 == 0.0 treated as equal: confirm and say what must change); (c) CI changes (1)(2)(4): any weakening of gates/branch protections/required jobs (compare `needs` and `required_jobs` before/after), correctness of the new guard logic with adversarial workflow mutations, failure modes of `--job-status` (could a failing shard now produce NO report? could a skipped shard hide a failure?), the uv-managed CPython step (pinned, offline-safe, cacheable, does it break the 3.13 row's other assumptions such as APSW/driver wheels, or silently change which tests run?); actionlint/yamllint locally; (d) flaky-timing rewrites (3): deterministic? run each new test 20 times natively on PG 18 under artificial CPU load (container prefix rvb8-, one at a time, --memory 2000m, docker rm -fv after), inject the faults the author claims are caught, and look for new race windows; (e) test quality in general: tautological assertions, sleeps/polling. Block only on defects NEW vs master; list pre-existing separately. HARD RULES: shared host: `nice -n 15`, check `uptime`, at most 2 heavy processes; context-mode: redirect long output to files, print tails/verdicts; delete worktree/containers/scratch when done; do not re-run flaky results to green (root-cause them). REPORT (<=10 lines): verdict MERGE / FIX-THEN-MERGE / SEND-BACK, each defect with minimal deterministic repro, pre-existing findings as TODO-ready text, what you could not run.
````

## Final report 1 (verbatim, handed back 2026-12-18T13:44:32.084Z)

````text
Verdict: FIX-THEN-MERGE. There is one new defect, in the test oracle. The product change, the CI changes and the PG test rewrites hold up.

1. **DEFECT, new in 7493c55f (oracle).** `_rows_equal` now sorts both sides with `_row_sort_key` and pairs rows in that order. The old code used bipartite matching. The sort key orders by the float's actual value, but a `not_compared` column only compares the float class. So a correct MV in an opt-in (FLOAT_REASSOCIATION_ALLOWED) view fails whenever float drift reorders rows. Master returns True on the same inputs. The failure is fail-closed (it never passes a bad MV), but it reads as a spurious, flaky-looking failure.
   - Repro: `test_matview_sync._rows_equal([(1.0,'x'),(2.0,'y')], [(2.5,'x'),(1.5,'y')], not_compared={0})` returns False.
   - The docstring is wrong for a second reason: equality is not an equivalence relation, because True==1 and 1==1.0 but True!=1.0. Repro: `_rows_equal([(True,),(1.0,)], [(1.0,),(1,)])` returns False on the branch and True on master.
   - Fix: give `not_compared` float columns a class-only sort key, and make the bool bridge transitive. Otherwise restore the matching for the policy case. Add both repros as regression tests.

2. **Product change (rowid guard): looks dead.** I ran a spy on `_rewrite_expr_for_record` over 37 subquery-rowid shapes × 4 base tables (INTEGER PRIMARY KEY, TEXT key, no key, WITHOUT ROWID), on SQLite 3.46.1 and 3.54.1.
   - Shapes: JOIN ON, aggregate FILTER, window PARTITION/ORDER, UNION ALL branches, CTEs, derived tables, LIMIT, EXISTS in SELECT/HAVING, a correlated `rowid` against a WITHOUT ROWID table, self-joins, json_each, nested set ops.
   - Result: 93 registered, 44 refused. No subquery ever reached the rewriter, and no MV-vs-live mismatch after population or 12 DML statements.
   - Supporting reasoning: the same scanner already rewrote non-rowid column names inside subqueries with no guard, so any subquery reaching it would already break.

3. **Test deletions:** the engine-backed SQLite tests are kept and now assert exact equality (one `assertAlmostEqual` became `assertEqual`). The deleted tests exercised only Python float arithmetic or the budget. No mutant targets a deleted test, and no stale references remain in code.

4. **CI changes: no weakening.**
   - ci.yml, `needs` and `required_jobs` are unchanged, and the presubmit check is strictly stricter.
   - `--job-status`: a failed or cancelled shard, a missing manifest or an unknown status still writes the report. The issue job opens the issue whatever reports exist, so a skipped or failed shard is not hidden.
   - actionlint and yamllint are clean.
   - The new library branches pass on a local uv CPython 3.13.18 with SQLite 3.54.1: 96 passed, 457 subtests.
   - The touched modules on 3.46.1: 263 passed (3m47s).

5. **PG timing rewrites: deterministic.** All 3 tests passed 20/20 on PG 18.7 with the server capped at 1 CPU and saturated by a busy loop. Both faults I injected were caught:
   - Without the chunk's `SET LOCAL lock_timeout`, the test fails with 57014 after 30s.
   - With index scans forced off, the cost test fails (seq_tup_read 350300 against a bound of 21951).

Pre-existing findings and new nits, TODO-ready:
- (a) The oracle treats -0.0 and 0.0 as equal (`a == b` in `_numeric_values_equal`), and NaN payloads are not compared. It also accepts int 1 against float 1.0 and Decimal('1.00') against 1, so result types are not compared. AGENTS.md requires bit-identical floats and deliberate type comparison. Fix: compare floats with `struct.pack('<d')` and add a type-class check, after confirming per engine which cross-type bridges the contract permits.
- (b) This is a new nit. In `test_postgres_long_writer_on_a_processed_row_does_not_stall_the_backfill`, the closing `pg_stat_activity` assertion that the long transaction is 'idle in transaction' is always true. The real stall detection is the 10s lock_timeout.
- (c) The row-counter cost test misses an index-only full scan, because `idx_tup_fetch` does not count index-only scans. Add `pg_stat_xact_user_indexes.idx_tup_read`.
- (d) This is new. The uv step pins uv but not the CPython build, so the bundled SQLite version drifts silently (the job only prints it). The step has never run in CI.
- (e) TODO.md:1046 still lists removing the numeric error budget as pending; this branch does it.

Not run: mutation_testing.py over the full mutant set; a fault injection for the long-writer test; PG 16/17; MySQL; the actual deferred workflow.

Cleanup: the container, worktree and scratch files are deleted. During the run, something outside this review emptied the scratchpad; I redid the affected work in a cache directory.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x52, Read x13, mcp__plugin_context-mode_context-mode__ctx_execute x5, Write x1, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

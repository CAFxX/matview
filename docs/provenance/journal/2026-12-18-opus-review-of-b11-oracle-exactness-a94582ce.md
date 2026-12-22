# Journal: Opus review of B11 oracle exactness

- Agent id: `a94582ce33d7fa0f4`
- Launched: 2026-12-18T18:33:08.617Z (UTC); last activity 2026-12-18T18:54:53.423Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=None`, `effort=medium`
- Related runs (same batch/train): [Fix batch B11 oracle exactness](2026-12-18-fix-batch-b11-oracle-exactness-a8ff4023.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-18T18:33:08.617Z)

````text
Independent adversarial review of CAFxX/matview branch origin/fix/b11 (head 6a9ffa53, 2 commits on master beb29b56): it makes the differential-test ORACLE exact per AGENTS.md (read it first; read-only; NEVER edit/commit or change git state in /home/cafxx/matview; NEVER use `git stash`; worktree: `git fetch origin && git worktree add --detach ~/.cache/matview-work/wt-rv-b11 origin/fix/b11`; read-only python /home/cafxx/matview/.venv/bin/python). The author's claims: `_value_key` compares Python type class, float bit pattern (signed zero, NaN sign/payload), Decimal (sign, digits, exponent), text, bytes; `_rows_equal` is multiset/ordered compare of keys; deleted `_numeric_values_equal`, `_row_sort_key`, `_numeric_sort_key`, pairwise matching, `_result_representation_mismatches`, `_typed`; shared `assert_rows_exact`/`assert_rows_exact_in_order`; migrated 5 test modules off Python `==`; `PERMITTED_BRIDGES` has ONE entry ("emulated","numeric") for TranspiledCursorAdapter (PG/MySQL SQL emulated on SQLite: MV `25` vs live `25.0`); native engines have no bridge; test_pg_statement_maintenance EXCEPT ALL checks deliberately not strictified; 3 SQLite result-affinity product divergences recorded as `unittest.expectedFailure` in test_oracle_adversarial_boundaries.SqliteResultAffinityTests (grouping key BLOB in MV vs TEXT/INTEGER live; COUNT(*) stored INTEGER vs live no affinity; TOTAL(x) stored REAL vs live none) NOT wired into the corpus. Review: (a) is the new comparison really exact and sound: adversarial values (-0.0, NaN payloads/signs, inf, 2^53+1, Decimal('1.0') vs ('1.00') vs ('1E+0'), bool vs int, datetime tz/microsecond, bytes vs str, memoryview/bytearray, NULL vs None-likes, large ints, nested/array/JSON/dict values from PG, tuples vs lists, UUID, timedelta); is the multiset compare really multiplicity-sensitive; is `ordered` used only where SQL defines order; can any mismatch be normalized away or hidden by the bridge (find a case where the emulated bridge would let a real divergence pass: it must not widen beyond the transpiled adapter); (b) EVERY caller that used the deleted helpers or tolerance parameters: grep the whole repo (scripts/, CONTRIBUTING.md, docs, mutation_testing.py mutants that targeted deleted code: do they still target existing text; none of master's mutant names may be lost: script it) ; (c) test quality: tautologies, the 6 new mutants truly kill (run test_oracle_mutation_sensitivity.py and `python3 mutation_testing.py --jobs 2` restricted to oracle-related mutants), the expectedFailure tests: are the 3 divergences REAL (reproduce each natively on SQLite against the live view; judge whether the MV's group-key BLOB affinity etc. can change observable query results, i.e. should be P0/P1/P2) and is `unittest.expectedFailure` strict (unexpected pass fails)? (d) migrated modules: semantics preserved (assertion strength not lowered anywhere: compare old vs new per assertion); the offline pool still green for the touched modules (quick run, nice -n 15, max 2 processes; one PG 18 container prefix rvb11-, --memory 2000m, docker rm -fv for 1-2 migrated native modules). (e) the author reports two NativeMysqlBulkChangesTests (`test_refresh_waits_for_concurrent_maintained_writer`, `test_concurrent_registration_cannot_leave_a_view_stale`) failing on MySQL 8.4 on master too (probably performance_schema OFF in the 2000m container: check whether performance_schema=ON fixes it; if so say so). Block only on defects NEW vs master; pre-existing as TODO-ready text. REPORT <=10 lines: MERGE / FIX-THEN-MERGE / SEND-BACK, each defect with minimal deterministic repro; delete worktree/containers/scratch; context-mode: redirect long output to files, print tails/verdicts.
````

## Final report 1 (verbatim, handed back 2026-12-18T18:54:45.980Z)

````text
Verdict: FIX-THEN-MERGE. The comparison is exact and multiplicity-sensitive. The bridge is reached only from a cursor class named TranspiledCursorAdapter, so every native cursor and `_CompatCursorAdapter` gets no bridge. Under the bridge I found no case where a real divergence passes: it rounds nothing (2^53+1 is not float 2^53), keeps the sign of zero, and never equates a float NaN with a Decimal NaN. `ordered` is used only where both sides have a total ORDER BY, or on single-row results. No assertion got weaker; I compared old and new for each one. The 3 xfails are strict: an unexpected pass fails under both pytest and unittest.

Fix before merge (all small):
1. One mutant name from master is gone: `skip_value_representation` in test_oracle_mutation_sensitivity.py (its target, `_result_representation_mismatches`, was deleted). Keep the name, for example by renaming `type_class_check_disabled` to it. Check: diff the `("name",` entries of that file between master and HEAD. mutation_testing.py itself is unchanged, and none of its 519 mutants changed source or target.
2. TODO.md:494 ("The oracle's `_values_equal` is not bit-identical") is still open, but this branch fixes it. Close it. Also, the affinity xfail docstring cites "TODO: SQLite result column affinity", but the existing entry is TODO.md:40 "P1 SQLite column affinity".
3. Under the emulated bridge, columns marked `VALUE_NOT_COMPARED` are compared by exact value, because the bridge is checked before `float_class_only` in `_value_key`. Repro: `_rows_equal([(1.5,)],[(2.0,)], not_compared={0}, bridges={'numeric'})` returns False; natively it returns True. This only makes the check stricter, so nothing is hidden, but it contradicts the docstring. Either fix the order or document it.

Pre-existing, ready to paste into TODO:
- (P3) Nested values (PG arrays, tuples) are keyed by `repr`, so a NaN's sign and payload inside an array go unchecked. Repro: `_rows_equal([([float('nan')],)], [([-float('nan')],)])` returns True.
- (P2) Many modules still compare the materialized view with the live view using Python `==` / `assertEqual`. Examples: test_p2_window_partition_scoping.py:172, test_unrecognized_aggregates.py:263, test_minmax_group_arg_index.py:343, test_query_ast_materialization.py:1387, test_bulk_changes_safety.py:1025, test_concurrent_backfill.py:883. test_generated_code_environment.py `_bag` does the same (`-0.0 == 0.0`).
- (P1) The 3 SQLite affinity divergences are real; each changes filtered reads. Already tracked at TODO.md:40, so add these repros there:
  - `t(g TEXT)`, rows `'5'` and `'05'`, view `SELECT g, MAX(v) FROM t GROUP BY g`: `WHERE g = 5` returns [] on the materialized view and `('5',1)` live; `WHERE g > 4` also returns the `'05'` row on the materialized view only.
  - `SELECT COUNT(*) c`: `WHERE c = '3'` returns `(3,)` on the materialized view and [] live.
  - `SELECT TOTAL(x) s`: `WHERE s = '3'` returns `(3.0,)` on the materialized view and [] live.
- (e) The guess is wrong: a mysql:8.4 container capped at 2000m starts with `@@performance_schema = 1`. With it ON, all 16 NativeMysqlBulkChangesTests pass. With `--performance-schema=OFF`, exactly those 2 fail, because lock-wait attribution reads `performance_schema.data_lock_waits`. Add both tests to TODO.md:528 (tests that need performance_schema=ON).

Runs:
- Oracle sensitivity + adversarial boundaries: 35 passed, 3 xfailed, 573 subtests, 5.9s.
- `mutation_testing.py --jobs 2`, the 35 mutants whose target tests are in the touched modules: 35/35 killed, 31s.
- Offline pytest of the touched modules: 200 passed, 90 skipped (native-only without a DSN), 44s.
- Emulated corpus, test_matview_sync suites 1,9-11,13 and 2-8 (3,143 views, about 61k live assertions): all pass, 187s.
- PG 18 native: NativePostgresBulkChanges, NativePostgresRepairConcurrency and NativeBackfillLocking: 36 passed, 60s.

Cleanup: worktree, the rvb11-* containers (removed with `docker rm -fv`) and the scratch files are all deleted.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x51, Read x14, mcp__plugin_context-mode_context-mode__ctx_execute x11, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

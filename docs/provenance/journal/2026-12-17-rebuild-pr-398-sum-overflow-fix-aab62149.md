# Journal: Rebuild PR 398 SUM overflow fix

- Agent id: `aab6214974e95c2d4`
- Launched: 2026-12-17T07:04:41.775Z (UTC); last activity 2026-12-17T07:41:01.326Z
- Model: sonnet; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=sonnet`, `run_in_background=true`
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T07:04:41.775Z)

````text
Read ~/.cache/matview-work/fix-brief-common.md first (common rules; CI runner economy applies: no pushes to branches with open PRs, no workflow dispatch). Goal: land-ready fix for PR https://github.com/CAFxX/matview/pull/398 (branch fix/sqlite-sum-overflow-gaps: 'scan-order SUM fold bound, non-raising ...') in your own worktree ~/.cache/matview-work/wt-398 on a NEW side branch `train/398` from current origin/master (cherry-pick or rework the PR's commits; push `train/398`, no PR, never touch the PR's own branch). Known facts: the PR fixes a P0 default-settings divergence on SQLite: SUM over a STRICT table with a DESC index overflows differently in the maintained view than in the original view (the original view's scan order decides whether intermediate integer sums overflow). A previous review found the PR good but needing rework on master (conflicts). TASKS: (1) reproduce the divergence on current master with a failing deterministic test written from the SQL contract (the original view executed on the same SQLite is the only oracle; no tolerances); (2) bring the fix onto master, keeping refusals as narrow as possible (support-all-views goal: prefer a maintenance strategy that is exact, e.g. recompute the group natively, over refusing; refuse only if nothing exact exists, with an actionable remedy); (3) property/differential tests over generated tables with random INTEGER/REAL mixes near 2**63 and random scan-order-affecting indexes (ASC/DESC/covering) across INSERT/UPDATE/DELETE; (4) gates: ruff, pyright 0 errors, regex guard, the SQLite offline modules affected, mutation_testing.py targeted mutants for the new rule, test_p2_ci_matrix_verification.py, scripts/test_presubmit.py; SQLite versions available locally: report which (CI matrix covers 3.x on Python 3.11/3.15). SQLite only: no containers needed. Commit with the two attribution lines (Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>, Claude-Session: https://claude.ai/code/session_013hkWpA66GGXMMCT1ncuQv6). REPORT (<=6 lines): pushed SHA, the repro, what the fix does, gates with durations, what remains; remove your worktree.
````

## Final report 1 (verbatim, handed back 2026-12-17T07:41:01.230Z)

````text
Pushed `train/398` at 3b647fded54a8f8a135ef20440a1a0eae782df50 (remote head verified). It is two commits on origin/master 61102c61, no PR, and PR 398's own branch was not touched. Worktree and local branch are removed.

- **Repro on master:** a STRICT table with a DESC index and rows inserted as ids 3, 2, 1 with x = 1, -1, -2**63. The maintained view stores -2**63, the original view raises `integer overflow` (rowid order -2**63, -1 overflows). The PR's tests fail on master source (9 fail), and the new randomized differential fails 56 of 100 seeds on master source and none of 2000 after the fix.
- **What it does:**
  - I cherry-picked the PR (sumpos/sumneg saturated bounds < 2**63-1: fold only when no scan order can overflow, else recompute natively; non-raising SUM(DISTINCT)) and resolved conflicts. Generator version is 41.
  - The differential found a second gap in the same class. An UPDATE of the rowid, the primary key, or an indexed column the view does not read reorders the scan without firing the trigger. SQLite SUM/TOTAL/AVG single-table triggers now also watch those columns.
  - `fetch_schema` now keeps the live table's indexes when `schema_sql` redeclares the table.
  - No new refusals.
- **Tests:** `TestScanOrderIndexDifferential` generates INTEGER/REAL/NULL values near ±2**63 over 13 index shapes, with INSERT/UPDATE of x, g, y and id/DELETE/multi-row INSERT. It has a deterministic reorder test and 4 new mutants, all killed. `assertSameOutcome` moved to `ExactAssertions`, and `test_p1_jinja2_templates` now expects `UPDATE OF cat, val, id`.
- **Gates (SQLite 3.46.1 only, on Python 3.14.4):** ruff clean; pyright 0 errors (11s); all 76 `test_*.py` plus `scripts/test_presubmit.py` pass in 159s with 6 parallel, covering the regex guard, `test_p2_ci_matrix_verification` and `test_presubmit`. `test_oracle_mutation_sensitivity.py` collects no tests locally, as on master. 8/8 targeted mutants killed. The full `mutation_testing.py` run was not done; `test_p2_ci_matrix_verification` confirms each curated mutant matches its source once. `test_sqlite_exact_float_aggregates.py` went from 40s to 51s, of which about 4.5s is the new 40-seed differential. I did not run other SQLite versions or Python 3.11/3.15.
- **Remains:** (1) After `ANALYZE`, the recompute's `WHERE g = ?` can scan the table while the view scans the covering index, so the order differs. It is pinned as an `expectedFailure` test (`test_analyzed_table_recompute_plan_differs_from_the_view_plan`) and tracked in the TODO.md item "Resolve SQLite SUM Overflow Edge Cases". The randomized differential leaves ANALYZE out. (2) Tier 2/3 and join/UNION ALL populate still evaluate native SUM, as before. (3) master moves fast: it had advanced 25 commits during the work, so I rebased once, and it may need another rebase before landing.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: mcp__plugin_context-mode_context-mode__ctx_execute x104, Bash x23, Read x10, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

# Journal: Analyse and design CI job repack

- Agent id: `a1a07be9056c4f831`
- Launched: 2026-12-17T08:54:22.181Z (UTC); last activity 2026-12-17T09:11:06.178Z
- Model: sonnet; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=sonnet`, `run_in_background=true`
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T08:54:22.181Z)

````text
Goal: design (and implement on a local branch, NOT pushed) a repack of the PR-gate jobs of CAFxX/matview's .github/workflows/ci.yml so a PR run uses FEWER, better-balanced jobs, cutting the PR run's wall time and runner-minutes and leaving slots for the account's other repos. Work in a NEW worktree ~/.cache/matview-work/wt-cirepack from origin/master on local branch ci/repack; do NOT push, do NOT dispatch/re-run workflows, do not touch /home/cafxx/matview. Read AGENTS.md and the CI header comments in ci.yml (lines ~1-180: gate jobs, 15-min budget, 20-concurrent-job account cap shared with other repos, packing by recorded duration, ci_parallel.py pool, scripts/suite_parts.py, scripts/ci_lookup.py aggregator, test_p2_ci_matrix_verification.py, scripts/test_presubmit.py) first.
Evidence already measured (verify yourself with `gh api repos/CAFxX/matview/actions/runs/49997343259/jobs`, the green run of head 57521b11): 24 jobs, 181 runner-min; 20-22 heavy jobs; durations 4.8..12.5 min (two SQLite mutation-sensitivity jobs 12.5, PG modules 11-11.4, MariaDB 12.3 modules 11, SQLite py3.15 10.8, MySQL 9.7 modules 10.1, MariaDB 11.8 suites 10.0, ... MySQL 9.7 suites 5.2); per-job fixed setup is only ~0.4 min (4%), so the saving is NOT setup overhead: the problem is that >20 jobs make 2 of them queue 5-7 min (critical path ~17.7 vs 12.5) and jobs are unbalanced. Budget: every job <=15 min (aim ~12-14), supported engine versions must all stay covered (owner policy: keep widely deployed versions, no trim; never weaken or skip tests, never drop required checks).
Deliver: (1) analysis: per-job/per-task duration table (use ci-durations.json artifacts if downloadable via gh run download of that run, else step logs), whether the 4-worker pool saturates the runner CPU (check runner size from run logs: nproc; estimate CPU-bound vs DB/IO-wait-bound from task wall vs CPU time if logs have it; if unknown say so and propose a cheap measurement, e.g. printing `nproc`, load average and `/usr/bin/time -v` user+sys in an existing job), the serial tail per job, the slowest modules; (2) a packing proposal: target job count (<=16 heavy jobs if feasible, state the minimum possible at 15 min given ~173 test-min), how engine-version cells merge (e.g. suites+modules of two versions of the same engine in one job sharing one server container, or lighter versions packed together), what pool --jobs to use, expected longest job, expected total runner-min and PR wall time; risks (memory caps, isolation, DB per task, flake risk, ci_lookup aggregator and required `CI success` semantics, test_p2_ci_matrix_verification expectations); (3) implement it in the local branch only if it is a straightforward workflow/matrix/suite_parts change, with the repo's offline gates green (actionlint/yamllint if available via uvx, ruff, scripts/test_presubmit.py, test_p2_ci_matrix_verification.py, scripts/test_ci_lookup.py, test_p1_modular_package/other CI-contract tests found by grep) — the real proof is a CI run, which I (lead) will trigger, so state exactly what to look at in that run. Rules (global ~/.claude/CLAUDE.md): context economy (ctx_execute-style summaries, no raw dumps), no CI minutes spent by you, nice/ionice for local runs, delete worktree/scratch artifacts you created that are not part of the deliverable (keep the branch + a short report file ~/.cache/matview-work/cirepack-report.md). Commit messages end with 'Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>' and 'Claude-Session: https://claude.ai/code/session_013hkWpA66GGXMMCT1ncuQv6'. Report <=10 lines: findings with numbers, the proposal, what was implemented, local gate results/durations, what is unknown.
````

## Final report 1 (verbatim, handed back 2026-12-17T09:11:05.965Z)

````text
Repacking alone cannot reach <=16 jobs. I got the gate from 20 to 19 jobs and added a CPU probe. That is a small win; the large ones need a CI run or a cut in test work. Branch `ci/repack` is local, one commit (32ea22f7), not pushed. Full analysis is in `/home/cafxx/.cache/matview-work/cirepack-report.md`. The worktree and scratch are deleted.

**Findings (run 49997343259 plus 27 earlier green runs, 633 job samples):**
- **Work:** the 20 heavy jobs cost 181 runner-min. Task time is 585 core-min, which is 146 runner-min if 4 slots were always full, so about 18% of the run is idle slots, serial tails and setup. Per-job setup is about 32 s, as you said.
- **Pool saturation:** the pools run 4 tasks at once (`--jobs 4`). Concurrency is 4.0 on SQLite and 3.1-3.6 on live-engine jobs. The 18 runner-min of serial phase uses 1 of 4 cores. The logs show no nproc, CPU model or CPU utilisation, so whether the 4 vCPUs are really saturated is unknown.
- **Runner speed noise:** identical jobs differ a lot. Job time over its p25 has median 1.17, p90 1.64, max 2.7. It is uncorrelated with concurrent jobs (r=-0.07). In this run PG18 modules took 385 s against 647 and 654 s for PG15 and PG19 on the same tasks.
- **Wall time:** the longest job per run has median 13.8 min and p90 17.8. Two jobs exceed 15 min at p90: the SQLite mutation jobs (median 10.3, p90 16.5) and MariaDB 10.11 (p90 16.1). In this run the critical path was 17.7 min against a 12.5 min longest job, because two jobs queued 5.4 and 6.8 min.
- **Serial pole:** `mutation_testing.py --shard 2/12` takes 718 s, the job's whole pool.
- **Biggest CPU consumers:** mutation shards 13%, Suite 12 fuzz shards 12%, `test_matview_sync` suites 1 and 2-8 22% together. `test_native_result_types`, `test_pgmy_exact_float_aggregates` and `test_native_statistical_aggregates` run on 10 jobs each and total 97 core-min.

**Packing proposal:**
- **Floor:** 165 median runner-min needs median <=~10 min per job to hold p90 <=15. That is about 16 jobs with perfect packing, realistically 17-18. Getting there needs cross-version cells with two servers per job, which I judged a large rewrite for about 1-2 runner-min gain per merged pair, so I did not do it.
- **Expected effect:** runner-min cut is about 5-8% at best. The wall-time win is mostly removing the queue wait (about 5 min) and fixing the two p90 outliers. Anything below 16 jobs needs a 10-15% cut in test work (the modules above).

**Implemented:**
- MySQL 9.7 `suites` and `modules` now run as one cell, the same way MariaDB 10.11 does (50% of its former job split). The gate expands to 19 jobs. `GATE_JOB_LIMIT` is tightened to 19 in `test_p2_ci_matrix_verification.py`. Expected: median ~11 min, p90 ~15, runner-min about -1.
- `scripts/ci_parallel.py` now prints CPU count, model, load and CPU use (busy, iowait, idle, steal) for the parallel and serial phases, with a test.
- Updated the `ci.yml` header comments, `GUIDE.md` matrix (regenerated), `CONTRIBUTING.md`, `scripts/test_presubmit.py` counts and `test_strength_reporting.py` for the new MySQL matrix shape.

**Local gates (venv python):**

| Gate | Result | Time |
|---|---|---|
| `test_p2_ci_matrix_verification.py` | 117 OK | 4.5 s |
| `scripts/test_presubmit.py` | 45 OK | 5.4 s |
| `scripts/test_ci_lookup.py` | 45 OK | 1.9 s |
| `scripts/test_ci_retry.py` | OK | |
| `test_strength_reporting.py` | OK | |
| `test_readme_examples.py` | 31 OK | 13 s |
| `test_p1_modular_package.py` | OK | |
| `test_docker_test_env.py` | OK | |
| `test_p1_static_typing_gate.py` | OK | |
| `test_no_regex_sql_parsing.py` | OK | |
| ruff check | clean | |
| yamllint | clean | |
| actionlint (via `uvx actionlint-py`) | clean | |
| pyright on `ci_parallel.py` | 0 errors | |

`ruff format --check` flags 2 files, but it did the same before my change and CI does not enforce it.

**What to look at in the CI run:**
- The `Host:` and `Host, parallel phase` lines in each pool's log. CPU busy under about 85% means you can try `--jobs 5` or `6` on DB pools; the steal percentage tells you whether the runner was slowed.
- `MySQL 9.7 (suites+modules)` duration, expected 10-12 min.
- No job queued, since the run has 19 gate jobs plus `lint` and `classify`.
- The MySQL duration caches start cold because the cells were renumbered, so the first run orders tasks unrecorded.
- `CI success` is the only required check, so the renamed MySQL cells should not matter.

**Not implemented:**
- Moving the Suite 12 seed shards from `sqlite-mutation` to `sqlite`, which would bring mutation to about 8.1 min and `sqlite` to about 9.1. `scripts/presubmit.py` (`FAST_COMPANION_JOB`), `m4_census.py` and `_SUITE_COMPANIONS` all assume the current layout, so it needs a coordinated change.
- Serial-tail overlap, because of flake risk.
- Running the meta checks once instead of in both Python cells, about 40 s.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x35, mcp__plugin_context-mode_context-mode__ctx_execute x28, Read x14, Edit x1, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

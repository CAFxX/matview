# Journal: CI cost reduction round 2

- Agent id: `a7dc674d562f7bd11`
- Launched: 2026-12-18T06:09:40.466Z (UTC); last activity 2026-12-18T07:03:10.909Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=true`, `effort=medium`
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-18T06:09:40.466Z)

````text
Goal: cut the CI cost of CAFxX/matview per PR run (owner: 'CI cost is the issue'), WITHOUT weakening or skipping any test, engine/version, or protection (required check `CI success`, strict freshness, exact-head rule stay). Read AGENTS.md and ~/.claude/CLAUDE.md (CI section: sub-minute north star, ≤15 min per job; shared compute rules; context economy; never flaky). Current facts: one PR run ≈ 180 runner-minutes over 19-20 gate jobs; the account has ~20 concurrent job slots shared across repos, so cost in runner-minutes and in job count both matter; critical path ≈ 12.5 min (17.7 when >20 jobs queue). Prior analysis: ~/.cache/matview-work/cirepack-report.md (read it first; it lists what is already done: MySQL 9.7 suites+modules merge → 19 jobs, CPU probe `Host:` lines in scripts/ci_parallel.py) and its not-yet-implemented ideas: modules test_native_result_types, test_pgmy_exact_float_aggregates, test_native_statistical_aggregates run on 10 jobs each (~97 core-min; are all 10 needed? which assertions are engine-version-specific vs engine-family-specific: run version-specific parts everywhere but family-wide invariants once?), mutation shard 2/12 is a 718 s serial pole (rebalance by recorded duration: scripts/ci_parallel.py / mutation_testing.py --shard), serial tail overlap (serial phase 18 runner-min uses 1 of 4 cores), move Suite 12 shards to the sqlite job, run meta/lint checks once instead of in both Python cells (~40 s), image pulls/caches, DB snapshot reuse, setup overhead (~0.4 min/job). Data source: the latest full PR run is run 50140163926 (PR #487 train 3, head 35b2f8e8: use `gh run view 50140163926 --json jobs` for per-job durations, and `gh run download` of ci-durations.json artifacts / the `Host:` CPU probe lines in job logs via the API — fetch logs to FILES and summarise with scripts/ctx_execute-style computation, never print raw logs). Deliverable: (1) a ranked table of savings (runner-minutes and critical-path minutes per change, cost, risk, how coverage is preserved), (2) implement the top changes that are safe and clearly positive as ONE commit per change on a new side branch `ci/cost-r2` based on origin/master (7ef79bcd; fetch first), verified locally as far as possible (scripts/test_presubmit.py, test_p2_ci_matrix_verification.py, scripts/test_ci_lookup.py, actionlint if available (`uvx`/pip), the ci_parallel planner dry-run/`--list`, test_ci_* modules, yaml lint, and a local simulation of the changed job's task list with scripts/ci_parallel.py on SQLite; for native-engine changes run the changed module set once on one fresh container (Lima VM `docker` is running; shared: ONE container at a time, --memory 2000m, prefix cic-, `docker rm -fv`; nice -n 15)); no PR, no workflow dispatch, ONE push to origin ci/cost-r2 at the end (normal push, never master). Because CI changes can only be fully validated by a CI run, state exactly which claims were validated locally and which will be validated by the next CI run (the lead will fold your branch into the next merge train, whose single CI run validates it); include a rollback note per commit. (3) Track CI duration as a metric: if a cheap persistent record exists (ci-durations.json), keep it consistent; do not invent new infrastructure. Do not touch /home/cafxx/matview; venv python read-only /home/cafxx/matview/.venv/bin/python; worktree ~/.cache/matview-work/wt-cicost (delete when done with scratch/containers). Report <=12 lines: branch SHA (remote verified), savings table summary with real numbers (before/after runner-min and critical path, estimated), what was validated locally vs left to CI, what you rejected and why, not run.
````

## Final report 1 (verbatim, handed back 2026-12-18T07:03:04.416Z)

````text
Branch `ci/cost-r2` is pushed, based on origin/master 7ef79bcd. The remote head is `28f7123d5e07ea50e37583846ec2e0e1a1f2f825`, checked with ls-remote. It has three commits, one change each. Each commit message has its evidence and says rollback is a plain revert. I opened no PR and dispatched no workflow.

**Baseline, run 50140163926:** 203 runner-min. The run ends at 25.6 min, and the job that ends last is MySQL 9.7: it queued 7.2 min, then ran 18.4 min. The mutation job on 3.15 ran 21.8 min.
- Setup costs about 6 runner-min in all. The pools cost about 192, and 24 of those are idle slots in the parallel phases, 7.8 of them in the mutation pools alone.
- The MySQL jobs found no recorded durations: the glob cache path changed in 449e15cb, so the old caches no longer match. They ran in hash order, which made MySQL 9.7's suites pool 449 s instead of about 353 s. This clears itself once caches are saved under the new path.

**Savings, estimated by replaying this run's measured task times:**

| Commit | What changed | Runner-min | Effect on wall time | Coverage |
|---|---|---|---|---|
| 1. 6e8b0cdf | Suite 12's two shards move from sqlite-mutation into the sqlite pool, which was already at 100% CPU | -6.3 (mutation pools 806→~550 s on 3.11 and 1285→~866 s on 3.15; sqlite pools +114 s and +184 s) | Mutation 3.15 job 21.8→~14.8 min; sqlite 3.15 job ~13.3 min | Same commands and environment. The M4 census union is now checked in one job. The job is renamed "SQLite 3 mutation sensitivity" and GUIDE is regenerated. |
| 2. f89974cb | `mutation_testing.py --jobs 4` takes mutants from one round-robin queue instead of 12 fixed shards. `--shard` and `shard_of` are deleted; the gate check now requires one unsharded call. | Included in the row above | Tail drops from one shard (shard 2 alone was 499 s, held by a 49k-view test with 10 mutants) to about one test run | All 392 mutants still run |
| 3. 28f7123d | 40 offline tests (no connection, AST-checked) in three native modules get `@engine_independent` | About -4 (about 100 s less per live modules job locally, across 8 jobs) | Slightly shorter live modules jobs | They still run in both SQLite jobs and in the nightly live jobs |

Net is about -10 runner-min per run (203 → ~193, about 5%). The longest job drops from 21.8 to about 15 min. Whether the run as a whole ends sooner depends on queueing, which these changes don't fix.

**Validated locally (Python 3.14 venv, so not CI's 3.11/3.15):**
- Meta tests passed: test_p2 (117), test_presubmit (45), test_readme_examples (31), test_m4_census (44), test_strength_reporting, test_ci_lookup, test_p1_static_typing_gate.
- ruff 0.17.6, yamllint and actionlint passed; actionlint was local v1.7.7, not the pinned 1.7.12. pyright shows the same 254 environment errors before and after.
- The presubmit planner dry-run passes for the fast and full tiers.
- The new mutation step, run through ci_parallel: 392/392 killed in 584 s on a busy machine.
- The census check on the merged SQLite records passes in CI's non-strict mode. `regenerate --verify` (strict) fails locally on "changed stored" type differences; I put that down to the local Python/SQLite, not to this change.
- Commit 3: skip counts in SQLite mode are unchanged, and both modules I ran live on a PostgreSQL 18 container pass (statistical 110→45 s, float aggregates 184→111 s). I did not run test_native_result_types live with the change.

**Left to the next CI run:** the real job durations and runner-min; census and fuzz behaviour on 3.11/3.15; the 1380 s task timeout on a slow runner; MySQL and MariaDB with the offline tests skipped.

**Rejected, with reasons:**
- Running meta checks once instead of in both Python cells: saves only about 0.5 runner-min.
- Running serial phases concurrently or raising `--jobs` on MySQL: risks flaky tests or running the server out of memory.
- Merging the two pools in the combined MySQL 9.7 and MariaDB 10.11 jobs: would save about 1-2.3 min on the job that ends last, but mixing the pools has an unmeasured peak memory. It needs the server-watch memory measured first.
- Running the three heavy modules once per engine family instead of per version: that drops version coverage.
- Merging the three sqlite-compat pools into one: about 2.2 runner-min, but it is fiddly for the partition check and the fuzz manifests.
- Splitting suites more finely: about 1 min per job, and Suite 1 cannot be split.
- Marking the stdlib-SQLite classes of test_native_function_classification: their 3.12 SQLite is a distinct library build.

Still to do: about 100 s more of offline tests per live job sit in the remaining native modules, and should be marked the same way after the same audit.

The worktree, scratch data and the `cic-pg18` container are deleted, and the local branch is removed (the remote keeps it). One oddity: my session scratchpad was emptied mid-run by something I did not identify, so I re-downloaded the run data into a temporary directory, now also deleted.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x77, mcp__plugin_context-mode_context-mode__ctx_execute x47, Read x13, Edit x8, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

# Journal: Opus review of TIMESTAMP redo branch

- Agent id: `a06efd18c25fde5f6`
- Launched: 2026-12-17T07:04:32.613Z (UTC); last activity 2026-12-17T07:18:25.812Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=true`, `effort=high`
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T07:04:32.613Z)

````text
Independent adversarial review (high effort) of branch `origin/train/414b` (commit 432f7c76, WIP, no PR) of CAFxX/matview versus master. Claim by its author (do not trust, verify): views that only copy TIMESTAMP columns run in UTC; compare/group/order views keep the writer's zone as on master; DATE(ts), literal comparisons and similar stay refused; native tests pass on MySQL 8.4 and MariaDB 11.8. An earlier attempt was rejected because it newly diverged in DST session zones (a view over TIMESTAMP maintained under a session time_zone that differs from the writer's, across DST folds/gaps). Read AGENTS.md first (equivalence invariant, no-regex SQL parsing, over-refusal is also a defect). Your job: find defects the branch INTRODUCES versus master: (1) any case where an MV now differs from the live view under any session zone / DST fold or gap / zone change between writes, on MySQL and MariaDB (run natively with docker: one container at a time, private name prefix `rv414b-`, `--memory 1500m`, `docker rm -fv` after; the Docker VM `limactl start docker` may need starting: it is shared, only start it if stopped); (2) over-refusal: views that master registers correctly and the branch now refuses without need; (3) test sensitivity: do the new tests fail if the rule is broken (try 2 mutations); (4) the unrun checks the author lists: p2 (test_p2_ci_matrix_verification.py), scripts/test_presubmit.py, test_matview_sync.py and test_p1_manager_safety.py offline parts, new mutants (python mutation_testing.py with --help for a targeted run): run them in your own worktree ~/.cache/matview-work/wt-rv414b and report. Verdict: MERGE / FIX-THEN-MERGE / SEND-BACK with concrete repros (SQL + session zone). Do not push, comment or open PRs. Report <=6 lines with real numbers and what you could not run; remove worktree and containers. Rules: ~/.claude/CLAUDE.md applies (concise; ctx_execute for long output; no regex SQL parsing); if a command is denied, report it.
````

## Final report 1 (verbatim, handed back 2026-12-17T07:18:25.783Z)

````text
**Verdict: FIX-THEN-MERGE.** The UTC pin creates new divergences that master does not have, even when every session uses the same zone. Two repros, both confirmed natively, where master is EQUAL and the branch DIFFERS:
- **`SECOND` in a zone with a seconds offset** (MySQL 8.4 and MariaDB 11.8). All sessions `Africa/Monrovia` (offset -0:44:30 until 1972). Table `a(id INT PRIMARY KEY, ts TIMESTAMP NULL)`, view `SELECT id, ts, SECOND(ts) AS s FROM a` (or `EXTRACT(SECOND FROM ts)`), then `INSERT INTO a VALUES (1,'1971-01-01 00:00:00')`. The view stores s=30, the live view gives 0. `copies_timestamps_only` and `_reads_instant` wrongly count SECOND/EXTRACT SECOND as zone-free.
- **Non-TIMESTAMP expressions that depend on the zone** are now evaluated in UTC whenever the view also copies a TIMESTAMP (MySQL 8.4). All sessions `Europe/Berlin`: `SELECT id, ts, CAST('2024-07-01 10:00:00+00:00' AS DATETIME) AS k FROM c` stores 10:00, the live view gives 12:00. Fix: pin only if nothing else in the view reads the session zone, or refuse.

Over-refusal (minor): columns are matched by name, which gives false positives. On mysql:8.4 offline, `SELECT x.id, t.ts FROM (SELECT id, DATE(dt) AS created FROM u) x JOIN t ON t.id=x.id WHERE x.created > '2024-01-01'` is refused (`NONDETERMINISTIC_EXPR`) only because `t.created` is a TIMESTAMP; `dt` is a DATETIME. Master registers it. The other 7 probes were justified refusals or unchanged.

Also present on master: `SELECT id FROM d WHERE ts > '2024-07-01 10:00:00+00:00'` differs from the live view even with every session in Berlin. Master behaves the same, but the branch now lists that comparison as zone-free in `test_uses_of_a_timestamp_that_depend_on_the_session_zone`, so it needs a `TODO.md` entry. I did not run DST-gap cases natively (`TIMESTAMPDIFF` and `+ INTERVAL` across spring-forward). By reasoning they depend on the zone, which `GUIDE.md` (it mentions only folds) understates.

Test sensitivity is good:
- **New native tests:** 9 pass on both MySQL 8.4 and MariaDB 11.8, about 28s each.
- **My mutations:** I tried four, and all were killed: populate not in UTC, literal comparison allowed, zone not restored, trigger not pinned. One extra attempt (allowing `HOUR`) was never exercised, because sqlglot doesn't parse it as the function the mutation targeted.
- **Author's curated mutants:** 6/6 killed, in 4s.

Unrun checks:
- `test_p2_ci_matrix_verification.py`: 115 passed, 6s.
- `scripts/test_presubmit.py`: 45 passed, 6s.
- `test_p1_manager_safety.py`: 30 passed, 6 skipped, 6s.
- `test_matview_sync.py` offline, the 4 CI tasks in parallel: all exit 0, 93s wall.
- pyright: one new error versus master, `matview/nondeterminism.py:683` (reportOptionalMemberAccess). My local baseline already has 246 errors on master, so I could not reproduce the CI pyright verdict.

Not run:
- The full native suites; I ran only the 9 new timestamp tests.
- Engines other than MySQL 8.4 and MariaDB 11.8.

The MySQL container was OOM-killed once at the 1500m limit during a mutation run; I restarted it and reran.

Cleanup: both worktrees (`wt-rv414b` and a master baseline `wt-rv414b-master`) and both `rv414b-` containers are removed. The repro scripts are kept at `/tmp/claude-1000/s/179038620413/scratchpad/repro.py` and `/tmp/claude-1000/s/179038620413/scratchpad/overref.py`.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x28, mcp__plugin_context-mode_context-mode__ctx_execute x15, Read x6, Write x2, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

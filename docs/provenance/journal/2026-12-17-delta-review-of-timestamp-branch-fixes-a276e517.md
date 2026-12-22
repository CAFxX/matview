# Journal: Delta review of TIMESTAMP branch fixes

- Agent id: `a276e51763d5ed7bc`
- Launched: 2026-12-17T07:37:43.092Z (UTC); last activity 2026-12-17T08:03:51.386Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=true`, `effort=high`
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T07:37:43.092Z)

````text
Independent adversarial review (high effort), second round, of `origin/train/414b` (head 3fa0c6b1, no PR) of CAFxX/matview versus master c8df11a9. Round 1 (432f7c76) found: SECOND(ts) divergence in a zone with a seconds offset (Monrovia 1971), a UTC-pinned view diverging for CAST('...+00:00' AS DATETIME) beside a TIMESTAMP copy (Berlin), name-based column matching causing over-refusal, one pyright error. The author says all are fixed: pin is now an allow-list (copies, IS NULL, UNIX_TIMESTAMP(col), MICROSECOND), columns resolved via ScopeResolver, offset literal compared with a TIMESTAMP is now REFUSED (NONDETERMINISTIC_EXPR) because it diverged even in same-zone Berlin sessions (an unrequested extra rule: judge it for over-refusal: does it refuse views master maintained EXACTLY? e.g. offset literal vs DATETIME column, vs TIMESTAMP in a UTC-only deployment; the support-all-views goal makes over-refusal a defect, but refusing a view that diverges silently on master is acceptable), 3 TODO entries added. Read AGENTS.md first. Task: (1) re-verify natively that none of round 1's repros still diverges and find NEW divergences or over-refusals introduced by the branch versus master (MySQL 8.4 and MariaDB 11.8, ONE container at a time, private prefix `rv414d-`, `--memory 2000m`, `docker rm -fv` after; the shared Docker VM may need `limactl start docker` only if stopped), especially: views mixing TIMESTAMP copies with allowed/disallowed expressions, UNION ALL/CTE/derived-table scoping of the new ScopeResolver use, `*` projection, aliases shadowing, views over views, generated columns, session zone changed between writes, DST fold/gap in a single zone, the writer connection with a different zone than the populating one; (2) judge the added refusal rule as above with concrete SQL; (3) test sensitivity: 3 mutations of different rules must fail tests; (4) ruff, pyright 0 errors, p2 and presubmit self-test, the zone mutants (mutation_testing.py targeted run), in your own worktree ~/.cache/matview-work/wt-rv414d. Verdict MERGE / FIX-THEN-MERGE / SEND-BACK with concrete repros (SQL + session zones). Do not push or comment. Report <=6 lines with real numbers and what you could not run; remove worktree and containers. Rules: ~/.claude/CLAUDE.md applies; if a command is denied, report it.
````

## Final report 1 (verbatim, handed back 2026-12-17T08:03:51.354Z)

````text
**Verdict: FIX-THEN-MERGE.** The branch introduces one new P0: a silent divergence, even when every session is in the same zone, for UTC-pinned views that read a VIRTUAL generated column. Repro on MySQL 8.4 and MariaDB 11.8, every session `Europe/Berlin`: `CREATE TABLE t (id INT PRIMARY KEY, ts TIMESTAMP NULL, g VARCHAR(40) AS (CAST(ts AS CHAR)) VIRTUAL)`, row written as `(1,'2024-07-01 10:00:00' UTC)`, view `SELECT id, ts, g FROM t`. Right after population the stored g is `'2024-07-01 10:00:00'` and the live view's is `'…12:00:00'`. The same happens with `h INT AS (HOUR(ts)) VIRTUAL` under `SELECT *`, `WHERE h = 12` (stored [] vs live [1]), and a join to such a column. Master is exact for all of these; STORED generated columns are fine. Fix: in `copies_timestamps_only` / `_mysql_utc_maintenance`, refuse the pin when the view reads a generated column (`ColumnDef.generated`), and add the repro as a regression test.

**Round-1 repros (both engines):** all fixed. CAST-offset beside a copy, name-matching over-refusal and `SECOND(ts)` with Monrovia in one zone are all exact. Writer in UTC with a Monrovia reader still diverges, which is tracked P2 and the same on master. The fold-copy shapes now match where master diverged:
- plain copy
- UNION ALL
- CASE
- scalar subquery
- view over view
- `*`

`*`/derived column lists, CTEs and alias shadowing are refused, where master diverged. Views over views that hide a zone read are refused. A twin table without triggers showed the pinned trigger does not change the base table result of the writer's own multi-row DML (UPDATE/INSERT…SELECT/ODKU/CONVERT_TZ, Berlin and New York).

**Offset-literal rule (acceptable, not a defect):**
- MySQL `WHERE ts > '2024-07-01 10:00:00+00:00'`: master is exact all-UTC but diverges silently all-Berlin (stored {1,2}, live {2}).
- MariaDB: master is exact in one zone but diverges across zones.
- `ts > CAST('…+00:00' AS DATETIME)`: master is exact across fixed offsets but diverges at a Berlin fold.
- The remedy `UNIX_TIMESTAMP(ts) > 1719828000` registers, is pinned and is exact on both engines. The rule does not touch DATETIME.

Separately, the TODO line says the VARCHAR-offset case is "Equal in a UTC session", which is wrong. On MySQL all-UTC with `vc='2024-07-01 12:00:00+02:00'`, `at > vc` gives stored [] vs live [1], on master and the branch alike.

**Sensitivity and gates:**
- My 4 mutations were all caught by the native MySQL tests: pin skipped at population (2 failed), MONTH counted as a fixed unit (4), set-operation mixed-arm check off (3), USING/NATURAL check off (1).
- The 10 curated zone mutants were all killed (5s).
- `test_native_function_classification` passes on MySQL 8.4 (46 passed, 72s) and MariaDB 11.8 (46 passed, 70s).
- Session/refusal modules pass on MySQL (39 passed, 33s) and MariaDB (38 passed, 28s).
- ruff 0.17 is clean; pyright 1.1.414 (the venv's) reports 0 errors on the branch and on master.
- p2 modules: 131 passed, 7s. Presubmit self-test: 45 OK, 6s.

**Not run, and cleanup:** the MySQL container was OOM-killed once at 2000m, after the base suite plus two mutation runs and the probes; I re-ran on fresh containers. I did not run PostgreSQL, other engine versions or the full suite. Worktrees, the `rv414d-` containers and my scratch files are removed. Nothing was pushed or commented.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x59, mcp__plugin_context-mode_context-mode__ctx_execute x10, Read x9, Write x4, TaskStop x1, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

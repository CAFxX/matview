# Journal: Opus review of SUM overflow branch

- Agent id: `ab8ef46d085ce9e9a`
- Launched: 2026-12-17T07:43:12.448Z (UTC); last activity 2026-12-17T08:01:10.163Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=true`, `effort=high`
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T07:43:12.448Z)

````text
Independent adversarial review (high effort) of branch `origin/train/398` (head 3b647fde, 2 commits, no PR) of CAFxX/matview versus its base master. Claim by its author (verify, do not trust): fixes a P0 on SQLite: SUM/TOTAL/AVG over a STRICT table with an index changing scan order can overflow in the original view but not in the maintained view (repro: STRICT table, DESC index, rows ids 3,2,1 with x=1,-1,-2**63: view stores -2**63, original raises integer overflow). The branch folds only when no scan order can overflow (saturated sumpos/sumneg bounds < 2**63-1), else recomputes natively; non-raising SUM(DISTINCT); triggers now also watch rowid/PK/indexed columns the view does not read; fetch_schema keeps the live table's indexes when schema_sql redeclares the table; a new randomized differential (TestScanOrderIndexDifferential, 13 index shapes); known remainder: after ANALYZE the recompute plan can differ (pinned expectedFailure, in TODO). Read AGENTS.md first (equivalence invariant, no tolerances, over-refusal and over-recompute are defects, tier goal <=1 write per row, skip no-op rewrites). Tasks: (1) find wrong results the branch INTRODUCES or leaves for default settings: build your own adversarial differential (the original view executed on the same SQLite is the only oracle; compare values and types exactly, including errors raised by the live view) over INTEGER/REAL/TEXT-numeric/NULL mixes near +-2**63, SUM vs TOTAL vs AVG vs SUM(DISTINCT), grouped and ungrouped, joins and UNION ALL, WITHOUT ROWID and rowid tables, partial/expression/covering indexes, UPDATE of the rowid/PK/indexed columns, multi-row INSERT, REPLACE/UPSERT, rollback; (2) performance: does the new rule make common integer-SUM views recompute needlessly (write amplification vs master: measure rows written per statement with a counter, e.g. sqlite3 stats/trace); (3) trigger changes (UPDATE OF column lists) correctness and cost; (4) test sensitivity: mutate 3 distinct rules, confirm tests fail; check test_sqlite_exact_float_aggregates.py duration (was 40s, now 51s: is the extra cost justified?); (5) ruff, pyright 0 errors, offline modules touched, targeted mutants, test_p2_ci_matrix_verification.py and scripts/test_presubmit.py in your own worktree ~/.cache/matview-work/wt-rv398. SQLite only; report which SQLite versions you used (CI matrix: 3.x on Python 3.11/3.15). Verdict MERGE / FIX-THEN-MERGE / SEND-BACK with concrete repros. Do not push or comment. Report <=6 lines with real numbers and what you could not run; remove worktree. Rules: ~/.claude/CLAUDE.md applies; if a command is denied, report it.
````

## Final report 1 (verbatim, handed back 2026-12-17T08:01:10.127Z)

````text
**Verdict: FIX-THEN-MERGE.** The branch fixes most of what it claims, but it introduces a write outage that must be fixed first. I tested 3b647fde against master on SQLite 3.46.1 (Python 3.14), and re-ran the repros plus 300 fuzz seeds on SQLite 3.53.1 (Python 3.11). Both versions gave the same results: 15 failing seeds on 3.53.1 against 14 on 3.46.1.

1. **Net effect: much better.** I ran my own differential fuzz over 600 seeds. It covers STRICT/untyped/BIGINT tables, rowid, implicit-rowid and WITHOUT ROWID (including a PK on (y,id)), partial/covering/DESC indexes, SUM/TOTAL/AVG/SUM(DISTINCT), grouped and ungrouped views, joins, UNION ALL, multi-row INSERT, REPLACE/UPSERT, updates of rowid/PK/indexed columns, and savepoint rollback. The oracle is the live view, compared on exact values and types, including the overflow error. Master fails 332 seeds, 224 of them because a write raises `integer overflow`. The branch fails 32. The join failures are the same on both: 32/227 default-mode join scenarios diverge on master and on the branch.

2. **P0 the branch introduces: an expression index breaks every UPDATE.** `_sqlite_scan_order_key_columns` copies expression index columns into `UPDATE OF`/OLD references.
   - Repro: `t(id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x INTEGER, y INTEGER) STRICT; CREATE INDEX i ON t(g, y + 0)`, view `SELECT g, SUM(x) FROM t GROUP BY g`, then `UPDATE t SET x=6 WHERE id=1`.
   - This fails with `no such column: OLD.y + 0`. With an index on `t(g, -x)` it fails with `OLD.-x`. Master is fine.
   - Fix: only plain column names, or the columns the expression references.

3. **Wrong result: SUM(DISTINCT) when an index exists on the argument (default settings).** The resolver replays `SELECT DISTINCT` order, which the planner can take from `t(x)`. The native `SUM(DISTINCT)` follows the scan order, so the docstring's claim that the two match is false.
   - Repro: STRICT rowid table plus `CREATE INDEX i ON t(x)`, view `SELECT g, SUM(DISTINCT x) FROM t GROUP BY g`, rows (3,3,-2**61), then insert (1,3,2**63-1) and (2,3,-2**63).
   - The live view returns -2305843009213693953; the MV raises.
   - The same happens on WITHOUT ROWID. 9 of 400 DISTINCT-only seeds diverge, including "MV value, live raises" after an UPDATE of y under a `(g,y,x)` index. Master instead rejected the write in 293 of 400.

4. **Plan-mismatch divergences on master and the branch alike (not caused by it).** The TODO says the recompute plan only diverges after ANALYZE; it is broader, so the TODO and the `expectedFailure` pin understate the gap. All of these diverge without ANALYZE:
   - Ungrouped `SUM(x),AVG(x)` over a covering index `t(g, x DESC)` or `t(y DESC, x)`: seeds 1175 and 1177.
   - WITHOUT ROWID with index `t(g,y)` and view `GROUP BY y`: the recompute scans the index in g order and the raise flag sticks. Rows (1,2,MAX,0), (15,1,MAX,1), (16,1,7,1); move id 1 to y=1, then set x=-x on it.
   - Joins: 32/227 default-mode join scenarios diverge, and a rowid UPDATE that reorders a join's rows is missed.
   - An index created after registration.

5. **Performance cost.** On integer-SUM views with small values, rows written per INSERT/UPDATE x/DELETE are unchanged. But:
   - An UPDATE of the PK or of an indexed column the view does not read now rewrites the backing row every time. That is 2.00 changes per statement against 1.00 on master, and about 4–5µs becomes 7–8µs. These rewrites are no-ops whenever the partial-sum bounds are below 2**63-1 and the group holds no REAL, which breaks the skip-no-op-rewrites rule. They need a guard.
   - The generated trigger SQL doubles, 19.3KB to 38.6KB.
   - `test_sqlite_exact_float_aggregates.py` takes 33s on master and 46s on the branch locally (machine under load). The new differential costs 4.7s, which is justified. The existing `TestRandomizedDifferential` went from 22s to 27s purely from slower maintenance.

6. **Gates.**
   - Mutants: dropping the single-row partial-sum guard, the same-group replace guard, the scan-order key columns, or the live-index merge in `manager.py` are all killed. Removing the 2**52 bound on the SUM(DISTINCT) population fast path survives, and it is a real fault: {2**53+1, 2} stores 9007199254740996 where the live view gives 9007199254740995.
   - The `not_indexed` parameter is dead code.
   - ruff passes; pyright reports 0 errors (same on master). Both need the venv: ruff via `uvx`, pyright with `--pythonpath`.
   - Passing: `test_p2_ci_matrix_verification.py` (116, 5.3s), `scripts/test_presubmit.py` (45, 5.9s), `test_p1_jinja2_templates.py`, the showcase/readme/layout tests, `test_sqlite_strict_sources.py` and `test_float_refresh_fail_closed.py`.
   - I could not run SQLite versions below 3.43 (the pre-3.43 step function) or the full suite.

Both worktrees are removed and nothing was pushed or commented. The fuzzer and repro scripts are kept for reuse:
- /tmp/claude-1000/s/179038620413/scratchpad/fuzz398.py
- /tmp/claude-1000/s/179038620413/scratchpad/min398.py
- /tmp/claude-1000/s/179038620413/scratchpad/repro398.py
- /tmp/claude-1000/s/179038620413/scratchpad/perf398.py
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x46, mcp__plugin_context-mode_context-mode__ctx_execute x13, Read x10, Write x3, ToolSearch x1, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

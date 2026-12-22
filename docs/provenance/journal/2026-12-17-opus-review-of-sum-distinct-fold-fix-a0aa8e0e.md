# Journal: Opus review of SUM(DISTINCT) fold fix

- Agent id: `a0aa8e0e41ca671e4`
- Launched: 2026-12-17T10:36:46.199Z (UTC); last activity 2026-12-17T10:56:19.487Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=true`, `effort=high`
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T10:36:46.199Z)

````text
Independent adversarial review (do not trust the author) of commit ab1fc0d4 (the last commit of https://github.com/CAFxX/matview/pull/486, branch origin/train/merge-1217; its parent 274b2335) on SQLite. It replaces the per-write scan-order REPLAY of SUM(DISTINCT) by a guarded fold in matview/maintenance/single.py (plus manager.py/emitters touches, test_sqlite_exact_float_aggregates.py, mutation_testing.py, GUIDE.md, TODO.md). Claim: a value is added when it becomes distinct in its group and subtracted when its last row leaves; (sumpos,sumneg) saturated bounds cover the distinct values only; replay/recompute only when a bound reaches 2**63-1, a value is not INTEGER, or the stored group raises; registration bounds a group by its rows (upper bound of the distinct sums) and the first recompute makes bounds exact; scan-order guard covers SUM(DISTINCT) so PK/rowid UPDATE rewrites no backing row; TOTAL/AVG(DISTINCT) keep native recompute. Read AGENTS.md first (equivalence invariant: MV == live view incl. raised errors; exact values/types; no tolerances; <=1 write/row). Work in your own worktree ~/.cache/matview-work/wt-rv486b (detached at origin/train/merge-1217; never edit /home/cafxx/matview; its .venv python usable read-only: /home/cafxx/matview/.venv/bin/python; do not push or comment). Hunt for NEW wrong results versus the live view (the only oracle) with your own differential fuzz (>=3000 cases, SQLite 3.46.1 plus a second SQLite version if you can get one): SUM(DISTINCT x) grouped/ungrouped, with WHERE, with other aggregates in the same view (COUNT(DISTINCT), SUM(x), AVG), duplicates of the same value inserted/deleted/updated (value changes from v to w while other rows hold v; last row leaves; value moves between groups via UPDATE of g; NULLs; INTEGER vs REAL vs TEXT-numeric 'ANY'/untyped columns where DISTINCT compares by affinity (1 vs 1.0 vs '1'); values near +-2**63 and 2**52/2**53; multi-row INSERT/UPDATE/DELETE statements incl. INSERT..SELECT and REPLACE/UPSERT; savepoint rollback; indexes of all kinds on x/g/y; WITHOUT ROWID; the registration/backfill population path and repair/refresh); DISTINCT with collation (NOCASE text): which representative? ; the stored-group-raises path (live view raises 'integer overflow'). Also verify cost claims (VM steps constant between N=1k,10k,100k; changes per statement) and run the 4 new mutants + mutate 2 more rules (e.g. the 'becomes distinct'/'last row leaves' test) to confirm tests fail. Block only on defects the commit introduces vs its parent 274b2335 or vs master; list pre-existing ones separately. Rules: ~/.claude/CLAUDE.md (context economy, never flaky, nice, delete worktree/scratch). Report <=8 lines: verdict MERGE / FIX-THEN-MERGE / SEND-BACK with minimal repros, what you could not run.
````

## Final report 1 (verbatim, handed back 2026-12-17T10:56:19.423Z)

````text
**Verdict: MERGE.** I found no new wrong results in ab1fc0d4 compared with its parent 274b2335 or with master. Every divergence I hit reproduces the same way on the parent, and the ones I checked on master reproduce there too or are worse.

**Fuzz:** 11,900 cases and about 150k oracle checks, using my own differential fuzz against the live view. 9,900 cases ran on SQLite 3.46.1 (6,500 under the default exact guarantee) and 2,000 on SQLite 3.51.1 through pysqlite3. Variations covered:
- **Views:** SUM(DISTINCT) grouped and ungrouped, with WHERE, HAVING, FILTER, or `x+0`, and alongside COUNT(DISTINCT), SUM, AVG, TOTAL/AVG(DISTINCT), MIN/MAX and a second SUM(DISTINCT y).
- **Column types:** STRICT INTEGER and ANY, untyped, INTEGER, BIGINT, REAL, NUMERIC, TEXT, and TEXT COLLATE NOCASE. Values included 1 / 1.0 / '1', ±2^63 and ±2^62, 2^52 and 2^53, and NULLs.
- **Schemas:** 0–2 indexes, including expression and partial ones, and WITHOUT ROWID tables.
- **Writes:** INSERT, INSERT..SELECT, UPDATE of x, g, id and y, DELETE, REPLACE, upsert, savepoint rollback, repair_view, and incremental backfill.
- **Raising path:** an overflow-focused run had the live view raising "integer overflow" in 41% of checks, and the view matched every time.

**Cost claim holds.** Per-statement VM steps and row changes are identical at N=1k, 10k and 100k: insert 519 steps / 3 changes, update of x 1039 / 6, delete of the last row 516 / 5, rowid UPDATE 202 / 1 (the backing row is not rewritten). On the parent these grew linearly with the table, up to about 1.3e8 steps at 100k.

**Mutants:** the 4 new curated mutants are all killed. I added 4 more ("never subtract when the last row leaves", "add every repeat", "subtract on any leave", "raise the bounds on the last-row condition instead of becomes-distinct") and the tests kill all of them. My fuzz misses the last one, so its detection rests on the new tests. The touched test file passes: 68 tests plus 376 subtests in 61s.

**Pre-existing bugs (not blocking, not tracked in TODO.md):**
- **Second DISTINCT aggregate plus an index on x makes the view raise where the live view does not.** STRICT `t(id INTEGER PRIMARY KEY, g, x INTEGER, y INTEGER)`, `CREATE INDEX i0 ON t(x,g)`, view `SELECT g, SUM(DISTINCT x), SUM(DISTINCT y) FROM t GROUP BY g`. Insert rows (13,1,7,0), (25,1,100,NULL), (43,1,-7,1), (36,1,-2^63,0). The view raises "integer overflow" while the live view returns -9223372036854775708. It looks like the view assumes the live plan reads in index order, but with two DISTINCT aggregates the live plan scans by rowid. On master, the INSERT itself is rejected.
- **FILTER makes the trigger reject a valid write.** STRICT `t(id INTEGER PRIMARY KEY, x INTEGER, y INTEGER)`, index on (x,y), view `SELECT SUM(DISTINCT x) FILTER (WHERE y IS NOT NULL) FROM t`. Insert (1,2^62,0), (2,-2^62,0), (3,-(2^62-1),0); then `INSERT (4,-7,5)` fails with "integer overflow", raised by the trigger at write time. Same on parent and master.
- **Relaxed mode (FLOAT_REASSOCIATION_ALLOWED):** MIN/MAX on ANY or untyped columns return 1.0 where the live view returns 1, and -0.0 versus 0 also differ.

**Not run:** concurrent writers across separate connections, any SQLite older than 3.43, and CI. Worktrees and scratch files are deleted.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x64, Read x9, Write x1, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

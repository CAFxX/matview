# Journal: Opus review of tier2 branch

- Agent id: `a018efdc8cd50de95`
- Launched: 2026-12-17T07:23:43.326Z (UTC); last activity 2026-12-17T08:21:21.645Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=true`, `effort=high`
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T07:23:43.326Z)

````text
Independent adversarial review (high effort) of branch `origin/train/tier2` (head 09877f7a, 2 commits on master c8df11a9, no PR) of CAFxX/matview: commit 56cc0200 (#449: RIGHT JOIN group-scoped delta predicates; SQLite operand swap dropped) and 09877f7a (#450: join group recomputes filtered by an uncorrelated sargable IN key set with a separate NULL arm on SQLite/MySQL/MariaDB; locking-read assertions token-based). Read AGENTS.md first (equivalence invariant, no regex SQL parsing, over-refusal is a defect, tier goals: <=1 write per row). Do NOT trust the author's claims (native tests green on PG15/18, MySQL 8.4, MariaDB 10.11/11.8; 4 mutants killed). Find defects the branch INTRODUCES versus master: (1) wrong results: build an adversarial differential run of your own (the original view executed on the same engine is the only oracle; exact comparison) over joins with NULL join keys, duplicate keys, composite keys (must not take the single-column IN path wrongly), collation/type-coerced keys (VARCHAR vs INT, case-insensitive collations, 1 vs 1.0, '1' vs 1), keys updated in place, RIGHT/LEFT/FULL/INNER joins, DELETE/UPDATE/UPSERT/bulk statements, rollback, concurrent writers (2 connections); SQLite (python sqlite3, versions available) plus MySQL 8.4 and MariaDB 11.8 natively (ONE container at a time, private prefix `rv450-`, `--memory 2000m`, `docker rm -fv` after; the shared Docker VM may need `limactl start docker`, only if stopped); (2) performance regressions or plan changes that make some writes O(table) again where master was indexed; (3) test sensitivity (mutate 3 distinct rules, confirm tests fail) and tautologies; (4) locking behavior changes (lock order, deadlock potential) on MySQL/MariaDB. Run ruff and pyright (0 errors per CI config) and the offline modules touched in your own worktree ~/.cache/matview-work/wt-rv450. Verdict MERGE / FIX-THEN-MERGE / SEND-BACK with concrete repros (SQL). Do not push or comment. Known and out of scope: test_query_ast_materialization.py::test_native_mysql_generated_membership_predicates OOM-kills a 1500m MySQL container on master too. Report <=6 lines with real numbers and what you could not run; remove worktree and containers. Rules: ~/.claude/CLAUDE.md applies; if a command is denied, report it.
````

## Final report 1 (verbatim, handed back 2026-12-17T08:21:21.592Z)

````text
**Verdict: FIX-THEN-MERGE.** Both commits silently give wrong results on SQLite in cases where master is correct. Speed and locking are better, and on MySQL and MariaDB I found nothing the branch introduces.

1. **Wrong results from 09877f7a (#450), SQLite 3.46.1 and 3.51.1.** Master and 56cc0200 are correct on this case. The uncorrelated key-set join lets SQLite flatten the derived OLD row, and the collation match is lost.
   `CREATE TABLE a(id INTEGER PRIMARY KEY,k TEXT) STRICT; CREATE TABLE b(id INTEGER PRIMARY KEY,k TEXT COLLATE NOCASE) STRICT; CREATE TABLE c(id INTEGER PRIMARY KEY,k TEXT) STRICT; INSERT INTO a VALUES(1,'B'); INSERT INTO b VALUES(1,'B'); INSERT INTO c VALUES(1,'b');`
   View: `SELECT COALESCE(a.k,b.k) AS gk, COUNT(*) AS n FROM a LEFT JOIN b ON a.k=b.k INNER JOIN c ON b.k=c.k GROUP BY COALESCE(a.k,b.k)`.
   After `UPDATE c SET k='a'`: view `[('B',1)]`, live `[]`. Then `UPDATE c SET k='b'`: view has the group twice, live has it once.
   Plain SQL shows the engine behaviour directly: `SELECT count(*) FROM a JOIN b ON a.k=b.k JOIN (SELECT 'b' AS k) d ON b.k=d.k` returns 0, while the same query joining table `c` returns 1.

2. **Wrong results from 56cc0200 (#449), RIGHT JOIN views only.** In SQLite triggers, the derived row `(SELECT NEW.k AS k)` loses the column's type affinity, so the join match is missed.
   `CREATE TABLE a(id INTEGER PRIMARY KEY,k INTEGER,x INTEGER) STRICT; CREATE TABLE b(id INTEGER PRIMARY KEY,k ANY,g TEXT) STRICT; INSERT INTO b VALUES(1,'1','x');`
   View: `SELECT b.g, COUNT(a.x) AS n FROM a RIGHT JOIN b ON a.k=b.k GROUP BY b.g`.
   After `INSERT INTO a VALUES(1,1,5)`: view `('x',0)`, live `('x',1)`. Master gives `('x',1)` here only because it kept the RIGHT JOIN.
   The same cause already gives wrong results on master for the INNER (`a JOIN b`, view `[]`) and LEFT-mirror (`b LEFT JOIN a`) shapes. It is not tracked in `TODO.md`, so it should be recorded with these repros.

3. **Fuzzing (I compared which seeds fail on the branch versus master):**
   - **SQLite**, 400 seeds × 40 statements: 25 seeds fail on the branch, 22 on master. The 3 that fail only on the branch (88, 246, 268) shrink to the two repros above.
   - **MySQL 8.4**, 300 seeds: 19 mismatches and 16 errors on the branch, 21 and 17 on master. 2 seeds fail only on the branch, 5 only on master.
   - **MariaDB 11.8**, 300 seeds: 16 and 20 on the branch, 14 and 18 on master. All 4 branch-only seeds fail on master too when rerun.
   - Every MySQL/MariaDB difference is the already-tracked PAD SPACE group-key issue (`TODO.md` P0, line 513) or a strict-mode 1292 error. Neither is new, and the PAD SPACE one is not deterministic between runs.
   - Composite keys stay off the new single-key path, and MariaDB registers without errors: 258 of 258 group-scoped views on a shape grid take the new path, with no crashes.

4. **Performance, SQLite per-write VM ops at N = 1,000 → 10,000:**
   - The branch is constant where master grew with table size: LEFT JOIN 102,177→1,020,177 becomes 420→420; window 469; insert 343; delete 240.
   - The `ABS()` key drops from 120k/1.2M to 13k/130k, but still grows with table size.
   - RIGHT JOIN writes are 41k/410k: still scanning, as `TODO.md` now records.
   - Composite keys and `COALESCE` keys are unchanged. Nothing got slower.

5. **Locking:** 24 two-connection scenarios on each of MySQL 8.4 and MariaDB 11.8. There were 0 deadlocks and every result was exact. The second writer waits in 3 fewer scenarios on MySQL and 7 fewer on MariaDB.

6. **Test sensitivity:** my 3 mutants all failed the tests (NULL-group check forced false, UPDATE recomputing only the NEW row, `idx >= target_idx` for RIGHT JOIN); the unmutated suite passes (133 tests, 40 s).
   - Gates: ruff 0.17.6 clean, pyright 0 errors, the touched offline modules pass (54 passed, 32 skipped).
   - Native runs of the touched modules: 32 passed on MySQL 8.4 (2 min 5 s), 46 passed on MariaDB 11.8 (2 min 37 s).
   - **Not run:** PostgreSQL, MariaDB 10.11, and SQLite versions other than 3.46.1 (3.51.1 only for the raw SQL checks).
   - Cleanup: the worktrees, the `rv450-` containers (removed with `-v`) and my scratch files are deleted. Another session's process deleted my first batch of scratch files from the shared scratchpad, so I reran the MySQL fuzz from a private directory.

Fix direction: on SQLite, don't let the key-set query flatten the derived OLD/NEW row (or keep the correlated form there), and keep the base column's affinity in that row. Add both repros as regression tests.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x87, Read x8, Write x6, mcp__plugin_context-mode_context-mode__ctx_execute x2, mcp__plugin_context-mode_context-mode__ctx_search x1, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

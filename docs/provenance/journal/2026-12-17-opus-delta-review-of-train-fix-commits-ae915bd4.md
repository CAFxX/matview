# Journal: Opus delta review of train fix commits

- Agent id: `ae915bd43a7f19623`
- Launched: 2026-12-17T09:30:53.063Z (UTC); last activity 2026-12-17T10:01:58.993Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=true`, `effort=high`
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T09:30:53.063Z)

````text
Independent adversarial review (do not trust the authors' claims) of the FIX commits of https://github.com/CAFxX/matview/pull/486 (branch origin/train/merge-1217 @274b2335, base origin/master 61102c61). These fixes were written after earlier Opus reviews and have NOT been independently re-reviewed: (a) 88d1757f 'scan-order review findings (expression indexes, SUM(DISTINCT) scan, rewrite guard)' in matview/maintenance/single.py, manager.py (fetch_schema keeps live indexes), emitters; the earlier review's repros: expression index `CREATE INDEX i ON t(g, y + 0)` broke every UPDATE; SUM(DISTINCT x) with an index on x diverged (rows (3,3,-2**61) then insert (1,3,2**63-1),(2,3,-2**63): live -2305843009213693953, MV raised); no-op PK/indexed-column UPDATEs rewrote the backing row (2.00 changes/stmt vs 1.00). (b) 6de5ffcc 'trigger row joins with its column affinity; mixed-collation join keys keep the correlated predicate' (matview/dialects/base.py `_trigger_row_derived_table` = `(SELECT NEW... UNION ALL SELECT cols FROM tbl AS __mv_never WHERE __mv_never.rowid = NULL)`, tier2.py `_tier2_on_collations_uniform`), plus the test_matview_sync.py MySQL-to-SQLite emulation rewrite for `DELETE t FROM t INNER JOIN (<key set>) AS __mv_keys` (check it is not weakening any assertion and that the emulation matches real MySQL semantics). Earlier repros: collation `a(k TEXT), b(k TEXT COLLATE NOCASE), c(k TEXT)` view `SELECT COALESCE(a.k,b.k) gk, COUNT(*) n FROM a LEFT JOIN b ON a.k=b.k INNER JOIN c ON b.k=c.k GROUP BY COALESCE(a.k,b.k)` with UPDATE c SET k='a' then 'b'; affinity `a(k INTEGER,x INTEGER), b(k ANY,g TEXT)` view `SELECT b.g, COUNT(a.x) FROM a RIGHT JOIN b ON a.k=b.k GROUP BY b.g`, INSERT INTO a (1,1,5) with b.k='1'. (c) 7304ff28 + the generated-column part: matview/nondeterminism.py `copies_timestamps_only` refuses the UTC pin when the view reads a VIRTUAL generated column (repro MySQL 8.4/MariaDB 11.8, all sessions Europe/Berlin: `t(id INT PRIMARY KEY, ts TIMESTAMP NULL, g VARCHAR(40) AS (CAST(ts AS CHAR)) VIRTUAL)`, view `SELECT id, ts, g FROM t`; also `h INT AS (HOUR(ts)) VIRTUAL` with `WHERE h=12` and joins). Read AGENTS.md first (equivalence invariant, no tolerances, no regex SQL parsing, over-refusal is a defect, O(1)-write tier goals, skip no-op rewrites). Work in your own worktree ~/.cache/matview-work/wt-rv486 (detached at origin/train/merge-1217; never edit /home/cafxx/matview; its .venv python is usable read-only: /home/cafxx/matview/.venv/bin/python; do not push or comment on the PR). Method: verify each earlier repro is fixed AND hunt for NEW divergences the fixes introduce versus master, with your own differential (live view = only oracle, exact values/types incl. raised errors): SQLite 3.46.1 (and a second SQLite version if available, e.g. via an alpine/docker python) for (a) and (b) (index shapes: expression/partial/covering/DESC/multi-column, WITHOUT ROWID, UNIQUE-only schema_sql, collation/affinity mixes in join keys, ANY/STRICT columns, RIGHT/LEFT/INNER, window views), native MySQL 8.4 + MariaDB 11.8 for (c) (STORED vs VIRTUAL, indexes on generated columns, views reading generated columns indirectly through CTE/derived/join/UNION, zone pairs). Also check the per-write cost claims (LEFT JOIN 428, window 471, insert 344, delete 243 VM ops at N=1,000 and 10,000: constant) and the no-op rewrite guard (changes per statement), and mutate 3 rules to confirm tests fail. Docker: Lima VM `docker`; one engine container at a time, `--memory 2000m`, prefix rv486-, `docker rm -fv` right after; nice/ionice; CI for this PR is running in parallel on GitHub (do not trigger anything). Rules: ~/.claude/CLAUDE.md applies (context economy, never flaky, delete your worktree/containers/scratch). Block only on defects the PR introduces versus master; record pre-existing ones separately. Report <=8 lines: verdict MERGE / FIX-THEN-MERGE / SEND-BACK, concrete minimal repros for each introduced defect, what you could not run.
````

## Final report 1 (verbatim, handed back 2026-12-17T10:01:58.952Z)

````text
**Verdict: FIX-THEN-MERGE.** I found no correctness divergence that the PR introduces. I did find one cost regression it introduces: per-write work for SUM(DISTINCT) views, plus full rewrites on UPDATEs the view does not depend on. Fix it, or record it in TODO.md with the numbers below (it isn't tracked there now).

1. **Earlier repros all fixed** on PR head 274b2335: the expression index, SUM(DISTINCT) with an index on x, both collation and affinity joins, and the MySQL VIRTUAL generated column with all sessions in Europe/Berlin. The no-op guard holds for SUM/AVG/TOTAL: 1 change per PK, rowid or indexed-column UPDATE.

2. **Differential fuzz, live view as the only oracle, compared with master:**
   - SQLite 3.46.1: 3000 join cases (affinity/collation mixes, STRICT, WITHOUT ROWID, LEFT/RIGHT/INNER, window views) and 4800 scan-order cases (expression, partial, DESC, covering and UNIQUE indexes; schema_sql with and without the index DDL; values near 2**63; STRICT, and loose tables with the float opt-in). 0 regressions. The PR fixes 22 join cases and 35 + 36 scan-order cases that diverge on master.
   - SQLite 3.54.1 (alpine): 1500 + 1500 cases, 0 regressions.
   - MySQL 8.4 and MariaDB 11.8: 29 TIMESTAMP views (COALESCE/IF/CASE/UNION ALL mixes; STORED vs VIRTUAL columns; reached through `*`, derived table, CTE, join, IN-subquery and a view over a view). Every Berlin reader matches the live view on both engines, so 0 regressions there.

3. **Introduced defect, SUM(DISTINCT) cost.** Repro: `CREATE TABLE b(id INTEGER PRIMARY KEY, k INTEGER, x INTEGER) STRICT; CREATE INDEX b_k ON b(k);` with 100k rows `(i, i%10, i)`, view `SELECT k, SUM(DISTINCT x) s FROM b GROUP BY k`.
   - `UPDATE b SET x=x+1 WHERE id=1`: 76 ms on the PR vs 5.2 ms on master.
   - `UPDATE b SET id=id+100000 WHERE id=21`, which the view doesn't depend on: 76 ms and 6 row changes on the PR vs about 0 ms and 1 change on master.
   - Ungrouped `SELECT SUM(DISTINCT x) FROM b`: 766 ms vs 21 ms per write; 1.44M vs 18k VM steps at N=1000.
   - The commits behind it: efe8e658 and cf7152b2 brought in the replay (about 44x), and 88d1757f made it about 1.8x worse. `_sqlite_scan_order_guard` returns None for DISTINCT aggregates, so the no-op rewrite stays for them.
   - Fix: a bound guard over the distinct values, plus a fast native path when no value order can overflow.

4. **Cost claims confirmed constant at N=1k and 10k:** LEFT JOIN 423 VM steps, window 466, insert 338, delete 235, which match the commit message's figures within 12.

5. **Pre-existing on master, not blocking; record these:**
   - **RIGHT JOIN writes are still O(N):** an insert into the preserved side goes from 18k to 180k steps; an update of the left side goes from 39k to 390k (master 208k to 2.08M).
   - **Mixed-collation joins O(N):** a three-table join with mixed collations is O(N) through its correlated fallback.
   - **Tier-1 INNER join affinity:** divergences, already tracked.
   - **MySQL/MariaDB VIRTUAL columns skip the refusal:** a view reading a VIRTUAL column built from a TIMESTAMP (`CAST(ts AS CHAR)`, `HOUR(ts)`) registers without NONDETERMINISTIC_EXPR. It differs for a +00:00 reader, so the refusal GUIDE.md promises for CAST/HOUR is bypassed.
   - **MySQL 8.4 fold instant:** `(SELECT MAX(ts) FROM u WHERE u.id=ev.id)` returns the other instant of the repeated hour to a UTC reader.

6. **Tests:** the MySQL-to-SQLite emulation rewrite `DELETE t FROM t JOIN (keys) AS __mv_keys ON c` → `DELETE ... WHERE EXISTS(... WHERE c)` matches MySQL semantics and weakens no assertion. The assertions removed only expected the old behaviour (raise when the write happens); they are replaced by stricter equal-to-live checks. All 6 mutants were caught: expression-index columns, the guard's `>= sat` terms, the virtual-column check, the UNION ALL affinity arm, the collation-uniform check, and DISTINCT value order. The three affected test files take 66.8 s.

7. **Not run:** MySQL 9.7 and other MariaDB versions, PostgreSQL, multi-connection concurrency, and DST-gap writer zones other than Berlin. Cleanup: all worktrees, containers, the alpine scratch directory and the scratch files are deleted.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x66, mcp__plugin_context-mode_context-mode__ctx_execute x18, Read x7, Write x4, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

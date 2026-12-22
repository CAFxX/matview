# Journal: Opus review of B9 SQLite efficiency

- Agent id: `a728d06cc6ff7ab33`
- Launched: 2026-12-18T10:21:26.945Z (UTC); last activity 2026-12-18T11:26:15.483Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=None`, `effort=high`
- Related runs (same batch/train): [Fix batch B9 SQLite inefficiency](2026-12-18-fix-batch-b9-sqlite-inefficiency-a5eb7377.md), [Opus review of B9 SQLite perf diff](2026-12-18-opus-review-of-b9-sqlite-perf-diff-a75399d1.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-18T10:21:26.945Z)

````text
Independent adversarial code review (you are the reviewer; do NOT trust the author) of CAFxX/matview branch origin/fix/b9 (head 0f7e0953; SQLite maintenance efficiency; code ~+200 in matview/dialects/emitters.py, tier2.py, maintenance/single.py, manager.py; tests ~+760 incl. new test_sqlite_maintenance_cost.py; regenerated showcase docs). Read /home/cafxx/matview/AGENTS.md first (read-only; NEVER edit/commit or change git state in /home/cafxx/matview; NEVER use `git stash`; use a worktree: `git fetch origin && git worktree add --detach ~/.cache/matview-work/wt-rv-b9 origin/fix/b9`; its .venv python may be used read-only: /home/cafxx/matview/.venv/bin/python). Diff: `git diff origin/master...origin/fix/b9` (master has moved on; the branch will be rebased later; judge defects against master). TODO.md entries by number in `git show origin/master:TODO.md` (417, 521, 501, 1241; 394 was blocked by the author).

Claims: (417, commit 37bb4d94) the SQLite BEFORE UPDATE guard now fires only for read columns, keys, unique and primary-key columns (partial and expression indexes included) and rowid names: `UPDATE t SET w=w+1` on an unread column 108,014 -> 13,012 VM steps at 1k; a later CREATE UNIQUE INDEX on a source table changes the view signature (drift); `UPDATE t SET rowid=N` left views over an INTEGER PRIMARY KEY table stale on master and is fixed. (521, c7435bd4) a COUNT-only view skips a row that keeps its group (moving a row inside its bucket: 1,306 steps/4 changes -> 200 steps/1 change; real bucket change +5% steps); expression operands compare bytes (fixes master divergence for SUM views keyed on `name COLLATE NOCASE`). (1241, 8c06d65a) docs + differential test: join-projection store keyless by design. (501, 6669bb51) inner self-join group recompute scoped to the changed row's groups (38k -> ~0.5k steps at 1k rows with the recommended index on u(p)); BINARY-only allow-list, capped at 3 non-owning occurrences.

Try hard to BREAK it on SQLite (python sqlite3 in the repo venv; also the system SQLite version differences if any other build is available; report the SQLite version). The only oracle is the original view run live on the same SQLite (exact: values, NULLs, types, multiplicities, bit-identical floats; after registration and after INSERT/UPDATE/DELETE/UPSERT (ON CONFLICT DO UPDATE), INSERT OR REPLACE, REPLACE, bulk statements, rollback, triggers by other triggers, foreign-key cascades, `PRAGMA recursive_triggers`). Probe: (1) 417: columns read ONLY through WHERE/JOIN ON/GROUP BY/HAVING/ORDER BY/window PARTITION/subqueries/CTEs/correlated subqueries/generated columns (virtual and stored)/expression indexes/partial index predicates/COLLATE/CASE/COALESCE/views over views/`SELECT *`; UPDATE of PK, rowid, INTEGER PRIMARY KEY alias, WITHOUT ROWID tables, composite keys, UNIQUE constraints created later (the drift mechanism: what happens between the CREATE UNIQUE INDEX and the next sync: can an unguarded writer produce a wrong result silently? decide if acceptable per the invariant and the 'registration is proof' principle), `UPDATE ... FROM`, multi-row UPDATE with conflicting keys, UPDATE OF column lists in other SQLite versions (the author says 3.46.1 accepts `UPDATE OF rowid`; check what other versions/builds do and what happens on rejection: loud error vs silently skipped trigger); (2) 521: no-op skip proof: types (1 vs 1.0 vs '1'), NULL = NULL handling, collations (NOCASE/RTRIM/BINARY with different byte spellings), -0.0 vs 0.0, NaN-like, text vs blob, integer overflow into float, expressions of the key, SUM/AVG/MIN/MAX/COUNT(DISTINCT) views (must not skip when a value feeding another aggregate changes), moves between groups, NULL group keys; (3) 501: inner self-join variants (aliases, ON with extra predicates, non-unique join keys that multiply rows, NULL join keys, join key updates, 3-way, mixed collations, group key from either side, GROUP BY expressions); exactness vs live; unscoped shapes keep correct (author notes they still refresh the whole store under the group_scoped label; confirm correct, perf only); (4) cost tests: do they fail when the optimisation is removed (inject faults: remove WHEN, remove skip, widen scope), are the thresholds sane/deterministic (VM steps not wall-clock); mutants kill; (5) write cost regressions elsewhere (steps for ordinary single-row UPDATE/INSERT/DELETE on 2-3 showcase views before/after) and READ-path cost unchanged. Block only on defects NEW vs master; list pre-existing separately.

HARD RULES: shared host: `nice -n 15`, check `uptime`, at most 2 test processes at once. context-mode: redirect long output to files, print tails/verdicts. Delete your worktree and scratch when done. Do not re-run flaky results to green (root-cause).

REPORT (<=10 lines): verdict MERGE / FIX-THEN-MERGE / SEND-BACK; each defect with a minimal deterministic repro (SQL + SQLite version) and observed vs expected; pre-existing findings as TODO-ready text; what you could not run.
````

## Final report 1 (verbatim, handed back 2026-12-18T10:49:57.392Z)

````text
**Verdict: FIX-THEN-MERGE.** fix/b9 (0f7e0953) has two defects that master does not have. I tested on SQLite 3.46.1 (repo venv), 3.53.1 (uv cpython 3.11) and 3.54.1 (uv cpython 3.13), and each defect reproduces identically on all three. Everything else held: the new cost tests pass (19 tests, 3.6 s), all 12 of its curated mutants are killed, and the oracle is exact in my fuzzing (521 skip: about 90 seeds; self-joins: 150 seeds with 78 scoped views).

1. **Blocking, from 501 (6669bb51).** The scoped self-join recompute picks a different representative than the live view when a group holds equal values of different storage classes. The BINARY-only allow-list does not catch integer vs real. Master is exact here because it fully refreshes. Repro: `CREATE TABLE u(id INTEGER PRIMARY KEY, h TEXT, k); INSERT INTO u VALUES (1,'a','2.0'),(2,'b',2);` then register `SELECT b.k + 0 AS k, COUNT(*) AS n FROM u a JOIN u b ON b.h = a.h GROUP BY b.k + 0`, then run `UPDATE u SET h='b' WHERE id=1`. Live returns `(2, 4)` (integer), the materialized view returns `(2.0, 4)` (real). Fix: scope only keys that cannot have several distinguishable spellings (for example STRICT INTEGER/TEXT/BLOB columns and no expression that can mix integer and real), or reuse the existing spelling-sensitivity check. Then add this repro as a regression test.
2. **Should fix, from 417 (37bb4d94): a silent hole after a later `CREATE UNIQUE INDEX`.** Repro: `t(id INTEGER PRIMARY KEY, g INT, v INT, w INT) STRICT` with rows `(i, i%2, i, i)` for i = 1..5, and view `SELECT g, COUNT(*) n, SUM(v) s FROM t GROUP BY g`.
   - On the configured connection, run `CREATE UNIQUE INDEX uw ON t(w)`.
   - An unconfigured connection then runs `UPDATE OR REPLACE t SET w=2 WHERE id=1`. It is allowed (master refuses it) and deletes row 2 without any error.
   - Live returns `(0,1,4)`, the view keeps `(0,2,6)`. `check_schema_drift()` does say `drifted`, but nothing blocks reads or writes in the meantime.
   - My call: this is not acceptable as GUIDE prose only. The guard cannot detect a new index, so either record it like the existing `ddl_*` "limited" rows (with a test showing drift is reported and `repair_view` restores exactness), or choose another design.
3. **Checks that passed:**
   - **417 guard:** an unconfigured writer is refused for every case I tried: inline UNIQUE, `UNIQUE ... ON CONFLICT REPLACE`, composite, WITHOUT ROWID primary key, TEXT primary key, partial and expression indexes (including COLLATE NOCASE), virtual and stored generated columns, quoted column names, and `SET rowid/oid/_ROWID_/"rowid"`. The same holds when the write comes from a user trigger. `UPDATE OF rowid` behaves the same on all three versions, and only an UPDATE of an unread column now gets through.
   - **521 skip:** it never fires falsely across 1/1.0/'1', NULL, -0.0, blobs, INT64 overflow, NOCASE/RTRIM and expression keys, UPSERT, `INSERT OR REPLACE`, `UPDATE OR REPLACE` of the id, and rollbacks.
4. **Write and read cost** (VM steps, 1k rows, master → branch; nothing got slower except a group move):

   | Change | Master | Branch |
   |---|---|---|
   | UPDATE of an unread column (1 row) | 112 | 20 |
   | UPDATE of an unread column (bulk) | 108,011 | 13,009 |
   | Same-bucket move (COUNT-only view) | 560 | 205 |
   | Real bucket move (COUNT-only view) | 551 | 574 (+4%) |
   | Self-join write | ~38,000 (2,000 changes) | 269–695 (3–6 changes) |

   Other single-row INSERT/UPDATE/DELETE on a group-SUM view, a join aggregate and a join projection are unchanged, and read cost is unchanged.
5. **Test gaps (minor):** my mutant that drops `expression=` for non-aggregate select items is not killed by any test. My mutant that also skips when `recompute_new` is set survives too, but it looks equivalent.
6. **Pre-existing on master, worth adding to TODO 125 (P0):** a single-table NOCASE group shows a stale member spelling after a rowid move. Repro: `t(id INTEGER PRIMARY KEY, nm TEXT COLLATE NOCASE)` with rows `(1,'a'),(2,'A'),(3,'b')`, view `SELECT nm, COUNT(*) n FROM t GROUP BY nm`, then `UPDATE t SET id=0 WHERE id=2`. Live returns `('A',2)`, the view `('a',2)`.
   - The same happens with an untyped `k` holding 1 and 1.0: live 1.0, view 1.
   - Explicit `COLLATE NOCASE` or `COLLATE RTRIM` keys, RTRIM columns and `abs(k)` keys also diverge on master after ordinary writes, identically on the branch.
7. **Not run:** SQLite builds older than 3.46.1 (none on the host), the full test suite, and other engines (this change is SQLite-only). My worktrees and scratch files are deleted. The `/tmp/matview-mutant-*` and `/tmp/matview-bytecode-*` directories are not mine, so I left them.
````

## Follow-up brief 1 (verbatim, 2026-12-18T11:20:10.587Z; the harness frames it as "The coordinator sent a message while you were working")

````text
The coordinator sent a message while you were working:
Delta re-review of origin/fix/b9 head 6eec2b40 (three new commits on 0f7e0953; master still ac62bc3e). (1) 1fe5e189: the scoped self-join recompute applies only when the key is ONE bare column of INTEGER or TEXT affinity with BINARY collation resolved from the catalog; everything else keeps the whole-store refresh (your b.k+0 repro, plus untyped/REAL/-0.0/'1' vs 1 variants, in a test). (2) f5041cab: for the UNIQUE-INDEX hole the author chose option (b): new SQLite 'limited' cell `sqlite_unique_index_added_after_registration` in the safe-DDL matrix (GUIDE regenerated) asserting the stale view and the `drifted` report; `repair_view()` restores exactness and re-guards (unconfigured UPDATE OR REPLACE of the column then refused); `apply_schema_ddl("CREATE UNIQUE INDEX ...")` leaves the view exact/ok/guarded; they argue (a) is impossible since a trigger cannot see the conflict algorithm or a later index. Judge that decision critically against AGENTS.md ('a successful registration should be proof of coverage', unsupported behaviour must be rejected explicitly rather than silently returning a divergent result): is a documented limited cell acceptable here, or is there a sound cheap alternative (e.g. recording the set of unique indexes at registration and comparing at write time only for UPDATE OR REPLACE, checking sqlite_master change counter via a cheap `PRAGMA schema_version` in the guard, a trigger on schema change is impossible; or making the unread-column guard cheap another way)? Measure the cost of any alternative in VM steps. (3) 6eec2b40: test + mutant for `expression=` on projected non-aggregate items; the 'recompute_new' mutant judged equivalent and replaced by `assert not recompute_new`. Also re-run your earlier oracle fuzzing against the new self-join scope (aliases, mixed collations, join-key updates) briefly. Medium effort. Report <=6 lines: MERGE / FIX-THEN-MERGE / SEND-BACK with repros, and your recommendation on (2).

Address this before completing your current task.
````

## Final report 2 (verbatim, handed back 2026-12-18T11:26:15.442Z)

````text
**FIX-THEN-MERGE for 6eec2b40**: 1fe5e189 still lets a non-STRICT INTEGER key through, and that diverges where master is exact. In a non-STRICT INTEGER-affinity column, SQLite keeps the real value -9223372036854775808.0 as REAL, so the column can hold both REAL INT64_MIN and the equal integer INT64_MIN.
- **Repro** (SQLite 3.46.1, 3.53.1 and 3.54.1): `CREATE TABLE u(id INTEGER PRIMARY KEY, h TEXT, k INTEGER); INSERT INTO u VALUES (1,'b',-9223372036854775808),(2,'a',-9223372036854775808),(6,'b',-9223372036854775808.0);` then register `SELECT b.k AS k, COUNT(*) AS n FROM u a JOIN u b ON b.h=a.h GROUP BY b.k` and run `UPDATE u SET k=2 WHERE id=1`. Live returns `(-9.223372036854776e18, 3)` (REAL), the view returns `(-9223372036854775808, 3)` (integer). Master returns the live value.
- **Fix:** accept an INTEGER key only from a STRICT table; TEXT affinity is sound as written. In a 0–80 seed fuzz the branch diverged on 9 seeds, master on 1 (a pre-existing case).
- **Rest of the delta holds:** a 120-seed self-join fuzz (NOCASE/RTRIM columns, WITHOUT ROWID, extra ON predicates, key and join-key swaps, UPSERT/REPLACE) found no divergence, with 54 scoped views. The cost tests pass (3.2 s), the 45 SQLite DML-interaction cells pass (5.1 s), both new mutants are killed, and the `assert not recompute_new` change is fine.

**(2): I recommend accepting option (b), the documented limited cell.** There is no sound, cheap way to close the hole inside the trigger. I measured each candidate as a `BEFORE UPDATE` WHEN check (`UPDATE t SET w=w+1` over 1,000 rows, 3.46.1 and 3.54.1; master's probe costs 108 steps per row, the branch's narrowed guard 20 steps for that UPDATE):

| Alternative | Steps per row | Problem |
|---|---|---|
| Scan `sqlite_schema` for unique indexes on the table | 84 (10 schema objects), 1,244 (300 objects) | As costly as master's probe on a small schema, far worse on a large one |
| `pragma_schema_version` / `pragma_index_list` | 43 | Refused ("unsafe use of virtual table") under `trusted_schema=OFF`, the sqlite3 shell default |

A trigger cannot see the conflict algorithm or schema changes, so the author's argument holds. The hole needs two misuses at once, an unconfigured writer plus out-of-band DDL; `apply_schema_ddl` keeps the view exact, and `check_schema_drift` reports it. That is consistent with the existing `ddl_*` limited rows. Condition: the drift report must say the cause (a unique index added) and that `repair_view()` re-guards.

Worktrees and scratch files are deleted.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x80, Read x15, mcp__plugin_context-mode_context-mode__ctx_execute x3, SubagentHandback x2, TaskStop x1, mcp__plugin_context-mode_context-mode__ctx_search x1.

## Review verdicts and what changed

The lead's review verdicts and send-backs for this run are the 1 follow-up brief(s) above, verbatim. Independent reviewer runs for the same batch are listed under "Related runs".

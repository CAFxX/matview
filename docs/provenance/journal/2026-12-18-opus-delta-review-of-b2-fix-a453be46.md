# Journal: Opus delta review of B2 fix

- Agent id: `a453be462d372d067`
- Launched: 2026-12-18T07:28:44.241Z (UTC); last activity 2026-12-18T09:09:37.148Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=None`, `effort=high`
- Related runs (same batch/train): [Fix batch B2 (PostgreSQL P0)](2026-12-17-fix-batch-b2-postgresql-p0-aae6ac77.md), [Adversarial review of B2 diffs](2026-12-17-adversarial-review-of-b2-diffs-acbefed6.md), [Opus review of fix/b2](2026-12-17-opus-review-of-fix-b2-a10518a3.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-18T07:28:44.241Z)

````text
Independent adversarial code review (you are the reviewer; do NOT trust the author's report) of CAFxX/matview branch origin/fix/b2 (head 2e1ffb2d, rebased on origin/master 7ef79bcd; PostgreSQL P0 fixes plus a SQLite change). Read /home/cafxx/matview/AGENTS.md first (read-only; NEVER edit/commit/run git state-changing commands in /home/cafxx/matview; use a worktree: `git fetch origin && git worktree add --detach ~/.cache/matview-work/wt-rv-b2 origin/fix/b2`; its .venv python may be used read-only: /home/cafxx/matview/.venv/bin/python). Diff to review: `git diff origin/master...origin/fix/b2` (production ~+323/-82 in 7 files; tests/mutants ~+1068).

Context: an earlier review of this branch's previous head (00e8f6e8) sent it back with: (1) regression: a mixed-case aggregate alias (`SELECT g, SUM(v) AS Total ...`) failed natively because helper columns like `__mv_cnt_Total_1` were created unquoted (folded) but referenced quoted (9/16 probe shapes); (2) new P0: `SELECT DISTINCT v, COUNT(*) FROM t GROUP BY id` registered with wrong content; (3) false routing of `GROUP BY (g+w)` to group_scoped (perf); (4) `drop_view("MixedView")` returned False where master returned True (user-name folding); (5) dropping a mutant: the SQLite refusal for PK-grouped bare columns through a join was an over-refusal. The author now claims all five fixed: helper names lower-cased via `_sanitize_ident`/`engines.ascii_fold`; SELECT DISTINCT over GROUP BY falls back to announced full refresh unless the select list keeps every group expression (incl. old `SELECT DISTINCT COUNT(*) FROM t GROUP BY id`); parentheses/COLLATE unwrapped symmetrically; `_resolve_user_view_name` (quoted exact; unquoted folds; unquoted with no folded match falls back to exact catalog spelling) used by drop_view/planned_drop/repair_view/diagnostics/bulk_changes/CLI, CLI drops by quoted `view_reference()`; the SQLite `maintained_through_join` refusal removed (those shapes now claimed supported and tested through DML).

Your job: try hard to BREAK it. Natively on PostgreSQL (container needed; Docker runs in the Lima VM `docker`: `limactl start docker` if not running; unique name prefix `rvb2-`, `--memory 2000m`, ONE engine container at a time, `docker rm -fv` when done; image tags in docker-compose.yml/CI e.g. postgres 18; DSN pattern in test modules) and SQLite offline, with the original view run on the same engine as the only oracle (exact compare of values, NULLs, types, multiplicities; after registration and after INSERT/UPDATE/DELETE/UPSERT/rollback). Probe: mixed-case/quoted/keyword/unicode identifiers for tables, columns, aliases, views and indexes across ALL strategies (algebraic, group-scoped, full refresh, set ops, windows, DISTINCT, HAVING, CTE, global aggregates, joins, union-all aggregates, tier2) incl. sites the author says were not exercised live (`union_all_agg.py`, `tier2.py` helper names); name collisions after lower-casing (`"Total"` vs `total`, two aliases differing only by case, long names near 63 bytes and the truncation/hash path); DISTINCT variants (DISTINCT ON, DISTINCT with HAVING/ORDER BY/LIMIT, DISTINCT over expressions of group keys, DISTINCT with window functions, count(DISTINCT)), group-expression spelling variants (COLLATE, casts, parentheses, aliases, GROUP BY position) checking both routing correctness and exactness; the new view-name resolution (case twins "UP"/up, `drop_view`/repair/CLI on twins, names needing quotes, schema-qualified names, a name existing in the catalog under a spelling different from the folded one, error messages on missing names, behaviour vs master for previously working calls); the SQLite join change (every PK-grouped bare-column shape through joins incl. LEFT JOIN, outer joins with NULL-extended rows, self-joins, multiple joins, non-unique join keys that multiply rows, UPDATE of join keys and of the PK). Also review the tests for sensitivity (would they fail if the code were broken; mutants really kill) and check for behaviour regressions vs master on previously working views. Block only on defects NEW vs master; list pre-existing ones separately.

HARD RULES: shared host: `nice -n 15`, check `uptime`, at most 2 test processes at once. context-mode: redirect long output to files and print tails/verdicts. Delete your worktree, containers and scratch when done. Do not re-run flaky results to green.

REPORT (<=10 lines): verdict MERGE / FIX-THEN-MERGE / SEND-BACK; each defect with a minimal deterministic repro (SQL + engine/version) and observed vs expected; pre-existing findings as TODO-ready text; what you could not run.
````

## Final report 1 (verbatim, handed back 2026-12-18T07:45:29.503Z)

````text
**Verdict: FIX-THEN-MERGE.** All five claimed fixes hold on PostgreSQL 18.7 and SQLite, but the branch adds one new over-refusal that breaks views that work on master.

**New defect (blocks merge).** `_refuse_read_columns_differing_only_in_case` (planner.py) treats the star in `COUNT(*)` as reading every column, and it matches column names read from any table in the view, ignoring which table the name belongs to.
- Repro on PostgreSQL 18:
  `CREATE TABLE tab (id INT PRIMARY KEY, "G" INT, g INT, v INT, s TEXT); CREATE TABLE o (id INT PRIMARY KEY, g INT);`
- `SELECT s, SUM(v) AS sv, COUNT(*) AS n FROM tab GROUP BY s` is refused ("columns "G", "g" differ only in case"). Master registers it and stays exact after DML, including updates of "G" and g.
- `SELECT tab.id, o.g AS og FROM tab JOIN o ON o.id = tab.id` and `SELECT o.g AS og, SUM(tab.v) AS sv FROM tab JOIN o ON o.id = tab.id GROUP BY o.g` are refused for the same reason (`o.g` is another table's column). Master keeps both exact.
- `SUM(v)` alone and `COUNT(v)` register fine.
- Fix: count only `SELECT *` or `tab.*` as reading every column, and count a column only when it belongs to that table (or is unqualified). Add a test for each shape.

**What held.**
- 21 of 25 probes over every strategy with mixed-case, keyword and Unicode identifiers stayed exact on PostgreSQL. This covers the helper-column sites in `union_all_agg.py` and `tier2.py`, and a group key `"G"` that is not selected.
- Five view shapes that are invalid on PostgreSQL are now refused on SQLite where master gave a wrong result. `SELECT DISTINCT v, COUNT(*) ... GROUP BY id` is fixed. `GROUP BY (g+v)` is algebraic again.
- Name resolution matches PostgreSQL: case twins `"UP"`/`up` both register now (master failed), unquoted names fold, and the CLI drops by quoted name.
- SQLite bare columns through joins stayed exact through every DML step, including primary-key and join-key updates: 13 shapes with inner, LEFT, RIGHT, FULL, self and three-way joins. Shapes where the column is not fixed by the group key are still refused.
- All 22 new mutants are killed. The native PostgreSQL names class passed 11 tests. The four touched offline test files passed (115 tests).

**Same on master, for `TODO.md`:**
1. P0, SQLite: `SELECT DISTINCT s COLLATE NOCASE AS k, COUNT(*) AS n FROM t GROUP BY s` with rows 'a','A','b','B' gives 5 rows where the live view gives 4. `COLLATE RTRIM` over 'a' and 'a ' gives 3 rows instead of 2. Master is equally wrong, but the branch's `_distinct_keeps_group_key` unwraps COLLATE on the select item, so its DISTINCT fix misses this case. Don't unwrap COLLATE there.
2. SQLite column names: for `CREATE TABLE Tq (Id INTEGER PRIMARY KEY, TXT TEXT)`, `SELECT ID, Txt FROM Tq` stores columns ID/Txt where the live view returns Id/TXT. `SELECT (g), ...` stores `col_0` where the live view returns `g`.
3. PostgreSQL: two AVG aliases of about 61 characters that share a prefix fail registration with DuplicateColumn `__mv_sum_yyy…` (helper names collide when truncated to 63 bytes).
4. Over-refusals:
   - `GROUP BY (id)` is refused with "Non-aggregated column 'id'".
   - Output columns `"G"` and `g` are refused as non-distinct, although PostgreSQL allows them.
   - SQLite: joins on a TEXT primary key declared NOT NULL, or on a full composite key, are refused.
5. PostgreSQL: a nondeterministic collation on a DISTINCT select item fails with raw FeatureNotSupported "requires PostgreSQL 15+" while running on 18.
6. INTERSECT ALL / EXCEPT ALL make sqlglot log "CREATE VIEW __set_b_1 AS ALL SELECT … Falling back to Command"; the view still maintains correctly via full refresh.
7. `drop_view("schema.view")` returns False.

**Design note (not blocking):** with twins registered, `drop_view("UP")` drops `up`, and a second call then drops `"UP"` through the exact-spelling fallback. PostgreSQL itself would raise an error on that second call.

**Not run:** MySQL/MariaDB, PostgreSQL 15/19, the full suite and CI. Not probed: concurrent transactions, and unquoted mixed-case names in user index specs. Worktrees, the `rvb2-pg18` container and scratch files are deleted.
````

## Follow-up brief 1 (verbatim, 2026-12-18T09:05:36.531Z; the harness frames it as "The coordinator sent a message while you were working")

````text
The coordinator sent a message while you were working:
Please re-review origin/fix/b2 head 9d530d3d (rebased on origin/master ac62bc3e; two new commits on top of the head you reviewed, 2e1ffb2d): (1) `_refuse_read_columns_differing_only_in_case` now uses `_columns_read_per_table` (qualified column belongs to the table its qualifier names in the nearest SELECT; unqualified belongs to the tables of the nearest SELECT having that column name; only `SELECT *`/`alias.*` read every column; COUNT(*) reads none; derived-table/CTE qualifier owns no base table, columns inside count); (2) `_same_group_expr` unwraps only parentheses, never COLLATE (collated select item falls back to announced full refresh). Verify your repros (the three over-refusal shapes, the two COLLATE shapes) and then attack the new attribution logic for BOTH directions on native PG18: false refusals (should register, stays exact under DML on "G" and g) and especially false ACCEPTS (a view that reads a twin column through some shape the new logic misses: qualified by alias, schema-qualified, lateral/subquery/CTE/derived table chains, USING/NATURAL joins, scalar subqueries, window/aggregate FILTER/ORDER BY inside aggregates, ON/WHERE/HAVING/ORDER BY references, unqualified name that exists in two tables of an outer scope vs inner scope, set operations, `t.*` through a CTE, row-valued whole-row references `t` / `t.*` as a composite) which then diverges or fails at read/maintenance after DML. Check the mutants really kill and the tests are sensitive. Same report format (<=8 lines: MERGE / FIX-THEN-MERGE / SEND-BACK + repros + pre-existing items). Docker VM is running; container prefix rvb2b-, one at a time, docker rm -fv after.

Address this before completing your current task.
````

## Final report 2 (verbatim, handed back 2026-12-18T09:09:37.099Z)

````text
**Verdict on 9d530d3d: MERGE.** One hole remains in the new column attribution, but master gets the same view wrong (wrong rows silently), so it is not new; worth a one-line fix, ideally before merge.
- **Your repros, PG 18.7 and SQLite:** the 3 over-refusals now register and stay exact. The 2 SQLite COLLATE DISTINCT shapes and the parenthesised variant now fall back to full refresh and stay exact (master gave 5 rows vs 4, and 3 vs 2).
- **Attack, 44 shapes on PG 18 with a table holding both `"G"` and `g`:** reads through schema-qualified names, quoted/upper-case aliases, CTE/derived/lateral chains, scalar and IN subqueries, FILTER, aggregate ORDER BY, window, ON/WHERE/HAVING/ORDER BY, DISTINCT ON, GROUP BY 1, set operations and inner/outer scope shadowing are all refused (master diverged on 10 of them). Whole-row reads are refused by the existing guard. USING/NATURAL joins and `x.*` through a CTE are accepted and stay exact. COUNT(*) and other tables' `g` no longer cause refusals.
- **Hole: alias swap (accepted, then a base-table write fails).** `_columns_read_per_table` maps an aliased table's bare name as well as its alias. With `FROM tab AS o JOIN o AS tab`, the later entry wins and `o."G"` is credited to table `o`, so the read of the twin column is missed.
  - Repro: `CREATE TABLE tab (id INT PRIMARY KEY, "G" INT, g INT, v INT, s TEXT); CREATE TABLE o (id INT PRIMARY KEY, g INT, v INT);` with view `SELECT o."G" AS k, COUNT(*) AS n, SUM(tab.v) AS sv FROM tab AS o JOIN o AS tab ON tab.id = o.id GROUP BY o."G"`.
  - It registers as algebraic and stays exact through UPDATE/INSERT/DELETE. Then `INSERT INTO tab VALUES (1,0,0,0,'z') ON CONFLICT (id) DO UPDATE SET v = 77, "G" = 8` fails with `UndefinedColumn: column o.G does not exist`, so the user's write on `tab` is blocked. `SELECT tab.g AS k, MAX(o."G") ...` with the same FROM fails the same way.
  - Expected: refused. Without the twin columns the same swap stays exact, upsert included.
  - Fix: register only the alias when a table has one, and add a mutant/test for the swap.
- **Mutants and tests:** all 5 new mutants are killed. The native PG names class passed 12 tests; the touched offline files passed 104.
- **Same on master, for `TODO.md`:** on SQLite, `SELECT DISTINCT (s), COUNT(*) AS n FROM t GROUP BY s` stores the column as `col_0` where the live view names it `s`. My earlier pre-existing list stands.
- **Not run:** MySQL/MariaDB, PG 15/19, the full suite and CI. The container, worktrees and scratch files are deleted.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x58, mcp__plugin_context-mode_context-mode__ctx_execute x12, Write x11, Read x8, SubagentHandback x2, Edit x1.

## Review verdicts and what changed

The lead's review verdicts and send-backs for this run are the 1 follow-up brief(s) above, verbatim. Independent reviewer runs for the same batch are listed under "Related runs".

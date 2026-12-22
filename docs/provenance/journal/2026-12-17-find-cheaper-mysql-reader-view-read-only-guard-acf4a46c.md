# Journal: Find cheaper MySQL reader-view read-only guard

- Agent id: `acf4a46c61e7b06dd`
- Launched: 2026-12-17T10:06:22.215Z (UTC); last activity 2026-12-17T10:44:21.240Z
- Model: sonnet; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=sonnet`, `run_in_background=true`
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T10:06:22.215Z)

````text
Goal: find (measure, then implement on a side branch) a CHEAPER read-only guard for the MySQL/MariaDB reader view of CAFxX/matview than `CREATE ALGORITHM = TEMPTABLE VIEW ... WHERE ... EXISTS (SELECT 1)`. Context: matview/dialects/emitters.py `_build_readonly_view_and_triggers` (lines ~108-215; MySQL branches at ~153 and ~200 via build_create_view_sql(..., algorithm="TEMPTABLE")) creates a user-facing reader view over the backing store table (`__matview_store_*`, optionally with a multiplicity column `_rep` expanded by a recursive-CTE number sequence in the first branch). Hypothesis (unverified): the TEMPTABLE algorithm exists to make the view NON-UPDATABLE so users cannot INSERT/UPDATE/DELETE through it into the store (a MERGE view over one table is updatable), but TEMPTABLE materializes the whole store into a temp table before the outer WHERE applies, so a point read `SELECT .. FROM reader WHERE pk=5` costs O(table) instead of using the store's indexes. Read AGENTS.md first (equivalence invariant, never weaken tests, exact results, cost/efficiency goals, no regex SQL parsing, unreleased: no backcompat). Check git history/tests for the real reason (grep tests for ALGORITHM/TEMPTABLE/read-only/updatable: test_matview_sync.py ~3320, ~5878, test_p0_pk_swap_and_collation.py:756, test_p1_manager_safety.py:448, test_p1_sqlglot_builders.py:79, test_p0_bulk_changes_isolation.py:588) and any docs promising writes through the view are refused (GUIDE.md/README), and which exact error users must get.
Work in a NEW worktree ~/.cache/matview-work/wt-roview from origin/master on local branch ro-view; push (if you implement) ONLY to origin `train/ro-view` (side branch, no PR, no CI: do NOT dispatch workflows); do not touch /home/cafxx/matview; venv python read-only: /home/cafxx/matview/.venv/bin/python. Engines: Lima VM `docker` (run `limactl start docker` if stopped); ONE engine container at a time, `--memory 2000m`, name prefix roview-, `docker rm -fv` right after; another agent may use docker concurrently: unique names/ports; nice/ionice.
Experiments (MySQL 8.4 and 9.7 if practical, MariaDB 10.11, 11.8, 12.3: at least 8.4, 11.8 and one more per engine family): (1) measure the current cost: store with 200k rows, `EXPLAIN`/`EXPLAIN ANALYZE` and wall time of point read, range read, count(*) through the current TEMPTABLE reader view vs directly on the store, and Handler_* / rows examined; (2) candidates, each checked for: (a) writes through the view refused (INSERT/UPDATE/DELETE/REPLACE/INSERT..ON DUPLICATE, multi-table UPDATE/DELETE using the view, LOAD DATA, INSERT..SELECT into it) — with a clear error — for a view with and without the `_rep` multiplicity, with and without projected expressions, and with the view's definer/SQL SECURITY; (b) algorithm actually MERGE (EXPLAIN shows base-table access with the predicate pushed down, no <derived>/materialized), results exactly equal to the store's rows (types, NULLs, collations, multiplicity, ordering not required); (c) works on both MySQL and MariaDB versions: candidates to test: plain `CREATE VIEW` + `WITH CHECK OPTION`; a select-list element that makes the view non-updatable yet still mergeable (e.g. a derived/constant column?) — check the documented updatability rules for both engines (MySQL manual 'Updatable and Insertable Views'; MariaDB 'Inserting and Updating with Views', and MariaDB semantics differ: its non-updatable views); `SQL SECURITY`/privileges (REVOKE write on the view or GRANT only SELECT to PUBLIC: not enough alone because owner/root can still write); `ALGORITHM=MERGE` with a DISTINCT/GROUP BY/LIMIT/UNION trick is not mergeable (so no); `WHERE EXISTS (SELECT 1)` effect on updatability; a BEFORE-write guard trigger on the STORE table that rejects writes not issued by the maintenance triggers (cost per write, and is it already there? matview has maintenance triggers + guard triggers: check what the store already refuses); a view over a view; revoking via a separate schema. Pick the cheapest design that (i) refuses writes through the reader view as strongly as today (same or clearer error), (ii) lets point/range reads use the store's indexes (MERGE or equivalent) on every supported engine version, (iii) costs nothing extra on maintenance writes. If NO design satisfies all, say so with the measurements and stop (do not implement a weaker guard). If one does: implement it (emitters.py/build_create_view_sql), update affected tests (never weaken: the write-refusal assertions must remain and must pass on native engines), add a native regression test proving (a) writes through the view are refused for each DML form and (b) EXPLAIN shows merged access (an index lookup, not a derived table) for a point read, plus a cost test (rows examined constant between 10k and 100k rows), run the offline gates (ruff 'ruff>=0.17.6,<0.18', pyright 0 errors, scripts/test_presubmit.py, test_p2_ci_matrix_verification.py, test_readme_examples.py, test_sql_construct_showcase.py (regenerate docs/sql-showcase via scripts/sql_showcase.py if the generated DDL changed), the touched offline modules, curated mutants for the new guard) and native runs of the touched native modules on MySQL 8.4, MariaDB 10.11 and 11.8 (and 12.3), then push once to origin train/ro-view and verify the SHA. Commit message conventional, ends with 'Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>' and 'Claude-Session: https://claude.ai/code/session_013hkWpA66GGXMMCT1ncuQv6'. Rules: ~/.claude/CLAUDE.md applies (context economy: ctx_execute-style summaries, never flaky, delete worktree/containers/scratch). Report <=10 lines: the real reason for TEMPTABLE, before/after numbers, the chosen design (or why none), engine/versions verified, gates, branch SHA.
````

## Final report 1 (verbatim, handed back 2026-12-17T10:44:20.921Z)

````text
Implemented for MySQL only; MariaDB keeps TEMPTABLE because no merged design refuses every write there. Pushed to origin `train/ro-view` at SHA 9fa1fa60a2c80a9eeb7c8ccc050311307260d1bd (one commit; remote SHA verified; no PR, no CI dispatched).

- **Why TEMPTABLE:** it exists only to make the reader view non-updatable. Writes then fail with 1471 (INSERT/REPLACE) or 1288 (UPDATE/DELETE), the same error on MySQL and MariaDB. It was introduced in the early monolith (`yet more fixes`) after an earlier "UNION ALL subquery makes it non-updatable" attempt. GUIDE.md only says "the view is not updatable", so no doc promises a specific error.
- **Hypothesis only half right:** with 200k rows, point, range and `grp` reads were already index-based on MySQL 8.4 and MariaDB 11.8, because the optimizer pushes the predicate into the materialization. The cost is on anything else: a join on the view, `ORDER BY .. LIMIT`, `MAX`, `count(*)`.

| 200k-row store (8.4 / 11.8) | store | TEMPTABLE view | derived view |
|---|---|---|---|
| join on the view | 1.5 ms | 182 ms / 110 ms | 1.4 ms on 8.4 |
| `ORDER BY .. LIMIT` | 1.4 ms | 71 ms / 60 ms | 1.5 ms on 8.4 |
| `MAX` | 1.3 ms | 63 ms / 62 ms | 1.5 ms on 8.4 |
| `count(*)` | 11 ms | 67 ms / 61 ms | 10 ms on 8.4 |

On the bag view (`_rep`) the join drops from 247 to 13 ms and `count(*)` from 109 to 32 ms. A point read stays at 12 ms because the number sequence scans `MAX(_rep)` over the whole store on every read. Both findings are in TODO.md.

- **Design (MySQL):** `CREATE VIEW v AS SELECT .. FROM (SELECT * FROM store) AS store ..`, with no `ALGORITHM` clause and no `EXISTS (SELECT 1)`. The optimizer merges the derived table, so `EXPLAIN` shows the store with its PRIMARY key and no `<derived>`. A MySQL view over a derived table is neither updatable nor insertable, so every write form is refused with the same 1471/1288 codes as before. That covers INSERT, SET, REPLACE, upsert, INSERT..SELECT, UPDATE, DELETE, multi-table UPDATE/DELETE and `WHERE IN (subquery)`, for keyed, expression, bag (`_rep`), aggregate and join views. There is no cost on maintenance writes.
- **Why not MariaDB:**
  - The optimizer skips the updatability check when an UPDATE becomes a multi-table update (`UPDATE v .. WHERE id IN (SELECT ..)`, `UPDATE v JOIN o`). This happens on every merged non-updatable shape I tried (subquery in WHERE, constant join) on 10.11, 11.8 and 12.3, so writes go through. A view over a derived table is only refused cleanly on 10.11.
  - MariaDB 11.8 and 12.3 segfault (signal 11) on a multi-table UPDATE whose target is a view over a derived table.
  - Other ideas were also ruled out: WITH CHECK OPTION, join views (INSERT/UPDATE still allowed), expression columns (change result types), a guard trigger on the store (costs every write), and definer privileges (needs a dedicated account).
- **Code:** the engine choice is `DialectEmitMixin._mysql_reader_reads_derived_store` in `matview/dialects/emitters.py` (derived read unless `engine_version.is_mariadb`). `build_create_view_sql` in `matview/sql_frontend.py` gets a `derived_source` flag. It also covers the bag view.
- **Tests:**
  - New `test_mysql_reader_view_guard.py` (5 tests):
    - 16 write forms × 5 view shapes are refused with 1288/1471, and the view still equals its original SELECT afterwards.
    - The view is still readable as a source for writes to other tables.
    - The view's algorithm is merged on MySQL and still TEMPTABLE on MariaDB.
    - `EXPLAIN` shows no derived table and index access on every table read on MySQL.
    - Rows examined stay constant between 10k and 100k rows for point, join, `MAX` and `ORDER BY .. LIMIT`.
  - Updated the DDL assertions in `test_matview_sync.py` and `test_p0_pk_swap_and_collation.py`, including a MariaDB-keeps-TEMPTABLE case. Write-refusal assertions were not weakened.
  - Added 4 curated mutants in `mutation_testing.py`, all killed. The new module is wired into the Makefile, the 3 MySQL-family jobs in `ci.yml` and `test_p2_ci_matrix_verification.py`. `docs/sql-showcase` is regenerated.
  - With the old TEMPTABLE design, the algorithm, `EXPLAIN` and cost tests fail (3 of 5) while the refusal tests pass. With a plain merged view, the refusal test fails because writes reach the store.
- **Native runs, all green:**
  - New module on MySQL 8.4, 9.7, 26.10 (5 passed) and MariaDB 10.11, 11.8, 12.3 (3 passed, 2 MySQL-only tests skipped).
  - `test_p1_manager_safety`, `test_registration_lifecycle` and `test_registration_replacement` on 8.4 and 11.8 (65 passed each).
  - `test_matview_sync`, `test_p0_bulk_changes_isolation` and the new module on MySQL 9.7 (60 passed), MariaDB 10.11 (58) and 12.3 (58).
  - `test_matview_sync`, `test_p0_bulk_changes_isolation`, `test_p0_pk_swap_and_collation`, `test_native_bulk_statements`, `test_mysql_storage_and_session_dependence` and `test_native_dml_interactions` on 8.4 and 11.8: 11 failures in the combined run (which used no `matview_test` database), all in `test_p1_manager_safety`, `test_registration_lifecycle` and `test_registration_replacement`. Those three pass when rerun with a `matview_test` database, as above.
  - MySQL 8.0 is not verified (no image).
- **Offline gates:**
  - ruff (pinned) clean and pyright 0 errors, run with `--pythonpath` pointing at the venv.
  - `scripts/test_presubmit.py`, `test_p2_ci_matrix_verification.py`, `test_readme_examples.py` and `test_sql_construct_showcase.py` all green.
  - The offline modules `test_matview_sync` (43 passed), `test_p0_pk_swap_and_collation`, `test_p1_manager_safety`, `test_p1_sqlglot_builders` and `test_p0_bulk_changes_isolation` all pass.
- **Cleanup:** the worktree, local branch, all `roview-` containers and scratch files are deleted.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x73, mcp__plugin_context-mode_context-mode__ctx_execute x17, Read x8, Write x1, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

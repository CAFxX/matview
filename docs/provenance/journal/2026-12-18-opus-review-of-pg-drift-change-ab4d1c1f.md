# Journal: Opus review of PG drift change

- Agent id: `ab4d1c1faa5234529`
- Launched: 2026-12-18T08:15:28.757Z (UTC); last activity 2026-12-18T08:21:46.401Z
- Model: opus; spawn depth 2; launched by agent `af1314445918fb689` (journal: 2026-12-18-fix-batch-b5-postgresql-p1-af131444.md)
- Related runs (same batch/train): [Fix batch B5 PostgreSQL P1](2026-12-18-fix-batch-b5-postgresql-p1-af131444.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-18T08:15:28.757Z)

````text
Adversarial code review (read-only) of a change to the matview project (materialized views maintained by triggers; core contract in /home/cafxx/.cache/matview-work/wt-fix-b5/AGENTS.md: a materialized view must always equal the original view run on the same engine; no tolerances; never silent divergence; refusals are last resort and need a tested remedy; no regexes over SQL, sqlglot AST only).

Worktree: /home/cafxx/.cache/matview-work/wt-fix-b5 (branch fix/b5, HEAD 05d7dee2, base 7ef79bcd). Diff to review: `git -C /home/cafxx/.cache/matview-work/wt-fix-b5 diff 7ef79bcd HEAD` (also saved at /tmp/claude-1000/s/179038620413/scratchpad/b5.diff, 918 lines). Core files: matview/binding/_pg_evidence.py (new), matview/binding/__init__.py (result_evidence), matview/manager.py (_compute_signature additions, _tables_rewritten_in_place, _views_reading_tables, _synchronize_views_after_ddl, _with_bound_view engine_functions), matview/logical_ir.py + planner.py (ViewSpec.engine_functions), tests in test_engine_dependencies.py, mutation_testing.py (4 new mutants), GUIDE.md.

What the change claims: for PostgreSQL, `check_schema_drift()` (signature) must now change when (a) an enum label a source column reaches is renamed (ALTER TYPE .. RENAME VALUE), (b) a user function the view calls (or what pg_depend says it calls: BEGIN ATOMIC callees, aggregate support functions) is redefined, (c) a stored generated column's expression changes (SET EXPRESSION); and (d) `apply_schema_ddl` repopulates every registered view reading a table that the script rewrites in place with `ALTER COLUMN .. TYPE .. USING` (same-type rewrites are invisible to any signature: only relfilenode/xmin change, which TRUNCATE/VACUUM FULL/CLUSTER/freeze/restore also change; a relfilenode signature broke 6 existing tests that assert drift stays ok after TRUNCATE and the partitions_changed statuses). Out-of-band same-type rewrites remain undetected (documented).

Please find real defects, in priority order: (1) cases where a result-changing change still leaves drift "ok" or the view stale (think: schema-qualified/mixed-case/quoted names, overloads, functions reached through plain views, operators/casts that map to functions, enum types only reachable through other types, partitions, inheritance, search_path effects, functions in non-default schemas, SECURITY DEFINER); (2) false drift or errors introduced (spurious "drifted", queries failing on PG 13-19, transaction-state problems: queries run inside the caller's transaction without a savepoint, behaviour when the role lacks privileges, aborted transactions, SQLAlchemy/psycopg3/pg8000 connections); (3) the sqlglot AST detection in `_tables_rewritten_in_place` (missed forms of ALTER TABLE, schema-qualified names vs registered views, over/under-approximation by unqualified name) and the repopulation path in `_synchronize_views_after_ddl` (locking, failure reporting, views with incomplete backfill, ordering with sync_views); (4) test quality: tautologies, flakiness, false confidence, missing sensitivity; mutants that could not kill; (5) simplification opportunities (dead code, redundancy).

You MAY run offline tests with the repo venv: `cd /home/cafxx/.cache/matview-work/wt-fix-b5 && nice -n 15 /home/cafxx/matview/.venv/bin/python -m pytest -q -p no:cacheprovider test_engine_dependencies.py -k Offline` and any other offline module. You MUST NOT run the native PostgreSQL tests or touch any database/container (the POSTGRES_DSN container is in use by the author; running there corrupts shared catalog state), must not start containers, and must not edit any file or run git commands that modify the repository, worktree, stash or refs (never `git stash`). Do not write report files. Report (<= 40 lines): numbered findings, each with severity (P0 wrong result / P1 / P2), exact location, a concrete minimal repro or reasoning, and a suggested fix; say explicitly what you checked and found fine. No findings padding: if something is fine, say so briefly.
````

## Final report 1 (verbatim, handed back 2026-12-18T08:21:37.342Z)

````text
I found 4 P0, 4 P1 and 4 P2 issues in the b5 change (05d7dee2 vs 7ef79bcd), reviewed read-only. The only thing I ran was the offline tests: 2 passed, 10 subtests, 0.5 s.

**P0: wrong result, drift still says `ok`**
1. **Multi-action ALTER TABLE is missed** (`manager._tables_rewritten_in_place`). sqlglot 30.33 turns many valid statements into `exp.Command`, so they return `set()` and the view stays stale. Checked: `ALTER TABLE t ALTER COLUMN c TYPE int USING c+1, <X>` gives `[]` for X = `ALTER COLUMN c SET STATISTICS 100`, `SET STORAGE PLAIN`, `ENABLE TRIGGER ALL`, `VALIDATE CONSTRAINT x`, `OWNER TO bob`, `CLUSTER ON i`, `REPLICA IDENTITY FULL`, `INHERIT p`, `ALTER COLUMN c SET (n_distinct=1)`. DDL that does not parse at all (and `DO` blocks) is also skipped silently. Fix: fail closed. For an ALTER statement that comes back as Command or fails to parse, take the table name from the sqlglot tokenizer (no regex), or treat every view as rewritten.
2. **A view with an unfinished backfill is not repopulated** (`_synchronize_views_after_ddl`). The override only replaces status `"unchanged"`. `"backfill_incomplete"` is in `_SYNC_OUTCOMES`, so it is skipped. Rows below `backfill_cursor_pk` keep the old values, the backfill resumes from the cursor, and drift ends up `ok`. Fix: override `backfill_incomplete` too, so `_ddl_repair_refusal` reports it.
3. **A partition or inheritance child read directly is missed.** Repro: view `SELECT .. FROM t_p1`, then `ALTER TABLE t ALTER COLUMN v TYPE int USING v*10`. The ALTER recurses into the children, but `_base_table_names` matches only `t_p1`. Fix: expand the rewritten tables to their `pg_inherits` descendants before matching.
4. **Enums not reached through base-table columns** (`_ENUM_LABELS_SQL`). Repro: `CREATE FUNCTION f(int) RETURNS mood IMMUTABLE LANGUAGE sql BEGIN ATOMIC SELECT CASE WHEN $1>0 THEN 'happy'::mood ELSE 'sad'::mood END; END`, view `SELECT id, f(v)::text FROM t`, then `ALTER TYPE mood RENAME VALUE 'happy' TO 'joy'`. The function's catalog row does not change, so drift stays `ok`. The same applies to an enum constant or cast in the view body. Fix: also feed the enum query the types that the view's rules (the binder's `named_objects` types) and the followed functions record in pg_depend, plus the functions' argument and result types.

**P1**
5. **Stored generated `SET EXPRESSION` is missed for schema-qualified tables** (`_compute_signature`). The column signature uses `low_map[referenced_tables.lower()]`, which `fetch_schema` fills only from search_path-visible tables (`pg_table_is_visible`, keyed by bare name). A table outside search_path has no entry, and `m3s.t` vs `public.t` collide. Fix: put `pg_get_expr(adbin)` for `attgenerated='s'` columns into `_pg_evidence`, keyed by `engine_tables` including partitions. I believe partitions can carry their own expression, but I have not verified that.
6. **Nothing durable records the rewrite.** The DDL commits (line 1322) before `_views_reading_tables` and `repair_view` run. After a crash, a failed repair or an exception in `_views_reading_tables`, `check_schema_drift` reports `ok` permanently, even though `DriftAfterDdlError` named the view. Fix: in the DDL transaction, before commit, invalidate the affected views' `signature_hash` (or flag them). Better still, repopulate inside the same transaction, which PostgreSQL's transactional DDL allows.
7. **Callees reached through operators are not followed** (`_FUNCTIONS_SQL`). It follows only pg_proc→pg_proc. A `BEGIN ATOMIC` body that uses a user operator records `refclassid=pg_operator`, so redefining `oprcode` is missed. Fix: also follow `pg_operator.oprcode`.
8. **Docs and TODO are out of step with the code.**
   - The GUIDE.md text added in the diff says same-type rewrites are `drifted` and that TRUNCATE, VACUUM FULL and CLUSTER "are reported too". That describes the abandoned relfilenode design. The code reports none of these, and out-of-band same-type rewrites are not detected.
   - TODO.md is untouched. H15-03, H15-12, H16-03 and the stored-generated entry need closing or narrowing, and the remaining gaps need entries: callees of source-text SQL/plpgsql bodies (the common style, still silently `ok`), out-of-band rewrites, dynamic DDL, and text-search configuration or dictionary changes behind `to_tsvector('cfg', ..)`.
   - Possible fail-closed fix for source-text callees: when the binder lists any function in `unpinned_functions` or `pinned_paths`, hash every user function in that function's search_path schemas.

**P2**
9. **False drift:**
   - `ALTER TYPE .. ADD VALUE` on an enum the view reads changes the label list.
   - `prosqlbody` is a `pg_node_tree` containing OIDs and a version-specific node format, so every `BEGIN ATOMIC` caller drifts after dump/restore or pg_upgrade. `pg_get_functiondef` would avoid this.
   - Untested: no native test covers ADD VALUE, TRUNCATE, VACUUM FULL or CLUSTER staying `ok`.
10. **Exponential path enumeration.** Both recursive CTEs carry per-path `visited` arrays with `UNION ALL`, so a type or call graph with many shared branches is enumerated path by path. `UNION` on `oid` alone, as `_postgres._COLUMN_TYPES_SQL` does, is simpler and linear.
11. **Test sensitivity:**
   - The "with another action" case (ADD COLUMN plus USING) also changes the signature, so it goes through the signature (`updated`) path rather than the rewrite detection.
   - The 4 mutants are offline only. None covers the `_pg_evidence` SQL branches, the `st == "unchanged"` override or `_views_reading_tables`.
   - No test covers items 1–7.
12. **Duplicate compile.** `_views_reading_tables` recompiles and re-binds every view right after `sync_views` already did. Reuse those plans.

**Checked and fine**
- Detection of single-action forms: ONLY, IF EXISTS, SET DATA TYPE, COLLATE, quoted, schema-qualified, multiple ALTER COLUMN.
- Name case: the function and table names come straight from the catalog.
- Overloads: every overload is hashed, which over-approximates.
- Functions reached through nested views, operator functions, cast functions and aggregate support functions all reach `bound.functions` or the evidence.
- PG13 parsing through `to_jsonb` for `prosqlbody` and `rngmultitypid`.
- Reads only world-readable catalogs and runs read-only SELECTs in the caller's transaction, like the existing binder reads; no new transaction or privilege risk.
- No regex over SQL; the offline path does not touch the connection.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x21, Read x21, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

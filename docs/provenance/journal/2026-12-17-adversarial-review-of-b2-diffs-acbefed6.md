# Journal: Adversarial review of B2 diffs

- Agent id: `acbefed6688a01bb2`
- Launched: 2026-12-17T11:00:00.606Z (UTC); last activity 2026-12-17T11:07:04.304Z
- Model: opus; spawn depth 2; launched by agent `aae6ac77e4bafca88` (journal: 2026-12-17-fix-batch-b2-postgresql-p0-aae6ac77.md)
- Related runs (same batch/train): [Fix batch B2 (PostgreSQL P0)](2026-12-17-fix-batch-b2-postgresql-p0-aae6ac77.md), [Opus review of fix/b2](2026-12-17-opus-review-of-fix-b2-a10518a3.md), [Opus delta review of B2 fix](2026-12-18-opus-delta-review-of-b2-fix-a453be46.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T11:00:00.606Z)

````text
Independent adversarial code review (read-only: do NOT edit, commit, push or touch other worktrees; do not run docker or heavy tests; at most run tiny python snippets with /home/cafxx/matview/.venv/bin/python, `nice -n 15`, in the worktree). Repo CAFxX/matview, worktree ~/.cache/matview-work/wt-fix-b2 (branch fix/b2). Read AGENTS.md first (materialized view must equal the live view exactly; refusal is last resort; no regex SQL parsing; unreleased, no compat). Review `git diff origin/master..HEAD` (3 commits: cb62aeb5, deb27bad, 25a0ab29). Context: PostgreSQL native 18 container is NOT yours; reason from code.

1) cb62aeb5 (matview/planner.py): a GROUP BY the primary key with non-aggregate select items over non-key columns (e.g. `SELECT t.id, COUNT(*), concat(s, v) FROM t GROUP BY 1`) used to fail writes with 'ON CONFLICT DO UPDATE command cannot affect row a second time'; fix = `_non_aggregate_items_follow_group_columns` forces those views off the algebraic path (to GROUP_SCOPED_DELTA) in `_can_use_single_table_algebraic` and `_can_use_join_algebraic`, and the `key_determines_row` relaxation of the old 'must appear in GROUP BY' ValueError. Hunt for: other algebraic modes (union_all_agg, setop, zset projection/distinct) with the same flaw; qualifier/alias/ordinal/expression-group-by handling in the column comparison (false 'follows' answers are the dangerous direction: they leave the broken algebraic path); whether the group-scoped recompute is itself exact for these views (key change UPDATE, NULLs, composite pk); `key_determines_row` correctness (composite pk, pk columns nullable, joins: primary_schema only, unique-not-pk).

2) deb27bad (matview/sql_frontend.py `fold_postgres_unquoted_identifiers`, `_identifier_needs_quotes`, `_ast_needs_quotes`; matview/dialects/base.py `_bounded_ident`; matview/compiler.py `_refuse_columns_differing_only_in_case`; matview/manager.py message): PostgreSQL identifier case: unquoted identifiers are folded to lower case in the CREATE VIEW text and in schema DDL text by sqlglot Identifier spans; PG names containing ASCII upper-case are then always quoted on emission. Hunt for: places that still emit a PG name unquoted via f-strings/regex (aux/trigger/function/index names, CTE names, table aliases, column lists, ON CONFLICT targets, user index specs, drop/diff/repair/CLI paths) so a quoted mixed-case name breaks; places where an upper-case name from the user text could arrive NOT folded (plain views inlined by inline_plain_views, view index specs, `parse_view_index_spec`, schemas introspected from the catalog vs from DDL text, `known_tables`, the ViewSpec for drift/diff comparisons); the span fold's correctness (sqlglot Identifier meta start/end validity for every construct, non-ASCII, dollar-quoted bodies, E'' strings, comments, multi-statement scripts, quoted identifiers containing doubled quotes); the `_bounded_ident` change (hash suffix for upper-case stems: object names must remain stable and deterministic between registration, drop, repair, diff; lengths <= 63); and whether refusing views over tables with case-differing columns is sound and complete (which relations are checked, views via plain views/CTEs, schema-qualified tables).

For every finding give: severity, the exact file:line, a minimal PG repro (SQL) when you can derive one, and the suggested fix. Report in <=40 lines. Findings only; no praise.
````

## Final report 1 (verbatim, handed back 2026-12-17T11:07:04.269Z)

````text
Review of fix/b2 (cb62aeb5, deb27bad). I compiled every case offline with the branch code; I had no PG server, so the runtime errors below are inferred from the generated SQL. I compared against the code at HEAD~3. Nothing in the worktree changed. Scratch scripts are in /tmp/claude-1000/s/179038620413/scratchpad/.

**cb62aeb5 (planner)**
1. HIGH, matview/planner.py:2801-2815. `_non_aggregate_items_follow_group_columns` can wrongly answer "follows". It counts every column read inside a GROUP BY expression as a group column, but a non-injective group expression does not determine the column's value. The view stays algebraic and the same write failure occurs. Compiled repro, routed algebraic_delta: `__mv_pk = (id, lower(s))`, with `__mv_x0 = s` in the GROUP BY of the delta.
   ```sql
   CREATE TABLE t(id int PRIMARY KEY, s text, n int); INSERT INTO t VALUES (1,'a',1);
   CREATE VIEW mv AS SELECT id, COUNT(*) AS c, s AS d FROM t GROUP BY id, lower(s);
   UPDATE t SET s='A' WHERE id=1;  -- two delta rows for key (1,'a'): "ON CONFLICT DO UPDATE command cannot affect row a second time"
   ```
   The same happens with `GROUP BY id, (n > 0)` selecting `n`, with `GROUP BY id, s IS NULL`, `GROUP BY id, coalesce(v,'x')` and `GROUP BY id, s COLLATE <nondeterministic>`, and in the join path (`... JOIN d ... GROUP BY t.id, lower(t.s)` selecting `t.s`). Fix: collect group columns only from GROUP BY expressions that are bare columns. Also accept an item whose AST, or each column-bearing subtree of it, equals a whole GROUP BY expression.
2. MEDIUM, planner.py:2807. Aggregate items are skipped, so post-aggregate expressions over columns outside the key stay algebraic. `SELECT id, COUNT(*) + length(s) AS c FROM t GROUP BY id` compiles to a reader view `SELECT id, (__mv_elem_1 + LENGTH(s)) AS c FROM __matview_store_mv`, but the store has no column `s`. Registration then fails with "column s does not exist". `MAX(n) || s` is also routed algebraic and likely fails the same way. Fix: for aggregate items, also check the column references outside the aggregate calls.
3. No other mode has the flaw. setop and union_all_agg branches reject GROUP BY or aggregates. projection and distinct reject GROUP BY. The outer query of union_all_agg reads a derived table, where neither PG nor MySQL applies functional dependency. `key_determines_row` (planner.py:3461) is sound in practice: PG/MySQL PK columns are NOT NULL, SQLite is handled earlier by `_refuse_sqlite_ungrouped_columns`, and it only covers single-table views. A MySQL group on a UNIQUE NOT NULL column is still refused (low).

**deb27bad (PG identifier case)**
4. MEDIUM, a regression: user index specs are not folded. `parse_view_index_spec` (sql_frontend.py:3596-3660, all forms: string `CREATE INDEX`, list, dict) keeps an unquoted `Tot`, and emission now quotes it.
   - Repro: `CREATE VIEW Mv AS SELECT Id, SUM(N) AS Tot FROM Foo GROUP BY Id` with `indexes=["Tot"]` gives `CREATE INDEX ... ON __matview_store_mv ("Tot")`. The store column is `tot`, so registration fails. HEAD~3 emitted `(Tot)`, which worked.
   - The index name in `CREATE INDEX Ix ON Mv (Tot)` likewise becomes `"__matview_Ix"`, where PG semantics would give `ix`.
   - Validation does not catch it because `_validate_user_indexes` (planner.py:3567) compares case-insensitively.
   - Fix: for PG, fold the spec text with `fold_postgres_unquoted_identifiers` and lower-case unquoted list/dict column names.
5. MEDIUM, sql_frontend.py:3924. `inline_plain_views._needs_ident_quote` was not switched to `_identifier_needs_quotes`. Repro:
   ```sql
   CREATE TABLE "Foo"("Id" int PRIMARY KEY, "Val" int);
   CREATE VIEW "Pv"("K","V") AS SELECT "Id","Val" FROM "Foo" GROUP BY "Id","Val" ORDER BY "Val";
   CREATE VIEW mv AS SELECT "K","V" FROM "Pv";
   ```
   This emits `(SELECT "Id" AS K, "Val" AS V ...)`, and the outer `"K"` then fails. The same helper is used for the SELECT * expansion, the `__mv_vc` wrap aliases and the plain-view alias (lines 3987/3989/4017/4019/4039/4183). Fix: call `_identifier_needs_quotes(name, dialect)`.
6. LOW, matview/maintenance/tier2.py:115. `_tier2_ident_expr` has its own quoting predicate, which is a regex and ignores PG upper case. The fallback aliases (`self._tier2_ident_expr(j.alias)` with no original Identifier) would emit a quoted `"Ab"` alias unquoted. Fix: use `_identifier_needs_quotes`, which also removes a regex.
7. LOW, matview/manager.py:1180. `_resolve_catalog_name` matches names exactly. `CREATE VIEW Mv` is now registered as `mv`, so `drop_view("Mv")`, the repair/diff/CLI paths and `matview drop Mv` report "not registered". Under PG semantics those calls mean `mv`. Fix: fold unquoted PG names at these API/CLI entry points.
8. LOW, compiler.py `_refuse_columns_differing_only_in_case`. It matches tables by unqualified name, so a view over `s.foo` is refused when only `public.foo` has the twin columns (over-refusal). Otherwise it is complete: I checked direct, schema-qualified, plain-view, CTE and subquery reads.
9. LOW, sql_frontend.py:3556-3557, outside the diff. Index targets `__matview_store_<name.lower()>` are still accepted. For a quoted view "UP" that string names view `up`'s store, not this view's store (`__matview_store_up_<hash>`).

**Checked with no finding**
- Fold spans: correct for multibyte characters before identifiers, E'' and dollar-quoted strings, comments, quoted identifiers with doubled quotes, and about 40 further constructs (window names, LATERAL, ROWS FROM, VALUES aliases, column lists, casts to schema-qualified types, CREATE VIEW column lists, WITH RECURSIVE). After folding, no unquoted upper-case identifier was left.
- When sqlglot cannot parse a statement the fold does nothing. That only affects statements that are refused elsewhere anyway. A table DDL using `STORAGE` already failed at HEAD~3.
- Quoted mixed-case tables, columns and views across 18 view shapes (algebraic, group-scoped, join, setop, distinct, UNION ALL agg, window, subquery, top-N): no unquoted or wrongly lower-cased reference in all_statements.
- `_bounded_ident`: deterministic (the hash is of the raw stem), names at most 62 characters, and the prefix is normalized.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: mcp__plugin_context-mode_context-mode__ctx_execute x44, Bash x4, Read x2, ToolSearch x1, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

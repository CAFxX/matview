# Journal: Opus review of B3 production diff

- Agent id: `ab280076f30815f0f`
- Launched: 2026-12-17T11:35:45.861Z (UTC); last activity 2026-12-17T11:44:53.227Z
- Model: opus; spawn depth 2; launched by agent `a8d585a5239b93e22` (journal: 2026-12-17-fix-batch-b3-mysql-mariadb-p0-a8d585a5.md)
- Related runs (same batch/train): [Fix batch B3 (MySQL/MariaDB P0)](2026-12-17-fix-batch-b3-mysql-mariadb-p0-a8d585a5.md), [Opus review of fix/b3](2026-12-17-opus-review-of-fix-b3-a03eb2ac.md), [Opus delta review of B3 fix](2026-12-17-opus-delta-review-of-b3-fix-a3b7482d.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T11:35:45.861Z)

````text
Independent adversarial code review (read-only; do NOT run test suites, docker or anything heavy; do not edit files) of a production diff in the matview repo (maintains materialized views via triggers on SQLite/PostgreSQL/MySQL/MariaDB; invariant: MV result == the original view run on the same native DB state, exactly, no tolerances; no regex SQL parsing, sqlglot AST only). Worktree: /home/cafxx/.cache/matview-work/wt-fix-b3 (branch fix/b3 on top of origin/train/merge-1217); production diff is saved at /tmp/claude-1000/s/179038620413/scratchpad/b3/prod.diff (git diff origin/train/merge-1217 -- matview). Read AGENTS.md first for the rules. Do not anchor on my intent; find bugs, missed cases, regressions, wrong-result risks. The four production changes:
1. matview/dialects/base.py `_mysql_inject_big_result_if_needed`: SQL_BIG_RESULT hint was spliced at `tok.end` (sqlglot token end is inclusive) so it cut the SELECT keyword; now `end + 1`. (TODO item: 'SELEC SQL_BIG_RESULTT' error 1064.) The removed regex checked whether the query already carried the hint; I claim that is unreachable because a user-written `SELECT SQL_BIG_RESULT g ...` is read as a column alias. Verify that claim and that no other splice site has the same off-by-one.
2. matview/sql_frontend.py `_MySQLDialect.Parser` overrides FUNCTION_PARSERS['VALUES'] to parse `self._parse_column()` instead of sqlglot's single `_parse_id_var()`, so `VALUES(t.g)` parses (MySQL `VALUES(col)` function; kept by full refresh via VALUES_FUNCTION_FULL_REFRESH). Check: AST shape change for unqualified `VALUES(g)` (Identifier -> Column) and any consumer that could now misbehave (nondeterminism checks, column-read collection, dependency detection, view_drop dialect subclasses), `INSERT ... ON DUPLICATE KEY UPDATE x = VALUES(x)` still parsing, MariaDB VALUE().
3. matview/dialects/base.py `_quote_column_operand` (replaces two regex helpers `_clean_pk_arg`/`_clean_grp` in `_canonical_group_pk_expr` / `_group_by_exprs_for_query`): quote a bare optionally qualified column, but not keyword values (NULL, TRUE, FALSE) or niladic functions (CURRENT_DATE...). Compare semantics with the old regexes (what used to be quoted/unquoted, `quote_table` difference between the two callers, words sqlglot does not parse as Column such as `set`/`end`/`key`), dialect differences (PG/SQLite/MySQL), performance (parse per call). Also matview/planner.py: `_group_by_position` (MariaDB reads `GROUP BY TRUE` as select position 1, measured on 11.8; MySQL reads a constant) replacing `_is_positional_ref`; and `_mysql_zero_width_column` + its use at the top of `_build_all_index_ddls` (the server reports literal NULL as VARBINARY(0), which cannot be indexed: error 1167) — check that dropping such columns from auto_group_cols cannot break index coverage logic or lookups, and whether zero-width columns can appear in a PRIMARY KEY / aux table / other indexes elsewhere.
4. matview/planner.py `_having_over_stored_group_keys` (called where the HAVING clause is decomposed in `_decompose_compound_aggregates_and_having`): the reader view filters the store with the HAVING text; references to group keys are now replaced by the store column (`_group_col_alias`), matching by normalized AST (table qualifier stripped for single-source views, identifiers lower-cased), regenerating the SQL only if something changed. Check: wrong matches (a select alias or aggregate-store column that collides with a source column name; case sensitivity of quoted identifiers; PostgreSQL/SQLite/MySQL quoting via `_q`), joins (qualifiers kept), subqueries inside HAVING (`find_ancestor(Subquery)` guard), non-column group expressions, union-all-aggregate and join strategies that also read `_rewritten_having_clause` (maintenance/join.py:~726, maintenance/union_all_agg.py:~368) where `_group_col_alias` may resolve differently at this compile stage (`_uall_grp_alias_map` is set later), group keys referenced by position or alias in GROUP BY, COLLATE clauses, and anything where the rewrite could silently change a result that was correct before.
Report (<= 25 lines): confirmed bugs (with a minimal SQL repro and the engine) ordered by severity, then lower-confidence concerns, then what you verified is fine. Cite file:line.
````

## Final report 1 (verbatim, handed back 2026-12-17T11:44:53.167Z)

````text
One confirmed silent wrong result (change 4, reproduced natively on SQLite), one more that is certain from the code (PostgreSQL, not run), and your SQL_BIG_RESULT claim is wrong. Nothing was edited; the scratch scripts are in /tmp/claude-1000/s/179038620413/scratchpad/b3/ (r5–r8, delete when done).

**Confirmed bugs, most severe first**
1. **Silent wrong result, regression (change 4).** `_extract_agg_calls_from_expr` (planner.py:2500-2513) first replaces each aggregate in HAVING with `_q(<select alias>)`. `_having_over_stored_group_keys` (planner.py:2641/2117) then treats that alias as a group-key reference whenever it matches a group key's source column name.
   - Repro, SQLite STRICT, ALGEBRAIC_DELTA: `SELECT g AS k, COUNT(*) AS g FROM t GROUP BY g HAVING COUNT(*) > 1`, then insert (1,_),(1,_),(5,_),(7,_).
   - The reader becomes `... WHERE k > 1`. Live view `[(1,2)]`, MV `[(5,1),(7,1)]`. Same with `SUM(v) AS g`.
   - With the new function stubbed to identity the result is correct. It applies on every engine; MySQL's docs use this very pattern (`COUNT(col1) AS col2 ... GROUP BY col2`).
   - Fix: map group keys on the original HAVING before aggregate extraction (skipping aggregate subtrees), or have the extraction emit placeholders that cannot collide.
2. **Wrong result on PostgreSQL, regression (change 4).** `key_of` (planner.py:2130) lower-cases every name and drops the quoting, so `"G"` and `g` get the same key.
   - Repro: `CREATE TABLE t("G" int, g int)`, then `SELECT "G", g, COUNT(*) AS n FROM t GROUP BY "G", g HAVING "G" > 0`.
   - `stored['g']` ends up pointing at `g`'s column, so the filter becomes `g > 0`. Insert (1,-1): live returns 1 row, MV returns 0.
   - Fix: lower-case only unquoted identifiers, and only where the engine folds case.
3. **Guard misses EXISTS and ALL (change 4).** The `find_ancestor(Subquery)` guard at planner.py:2151 does not cover `EXISTS (SELECT ..)` or `x > ALL (SELECT ..)`: sqlglot puts no Subquery node above them (I checked this). An inner-scope `g` inside them would be rewritten to an outer store column, which changes which column it names.
   - I could not make it fire: the EXISTS view I tried went to GROUP_SCOPED_DELTA, whose reader does not apply the HAVING.
   - Fix anyway: use `find_ancestor(sqlglot_exp.Query)`.
4. **Your claim is wrong (change 1).** sqlglot reads `SELECT SQL_BIG_RESULT g ...` as `operation_modifiers=[Var(SQL_BIG_RESULT)]`, not as a column alias.
   - The tier2/tier3 call sites inject into the user's own `raw_select_sql`, so the removed guard was reachable. A user-written hint now becomes `SELECT SQL_BIG_RESULT SQL_BIG_RESULT`.
   - Both servers probably just OR the option flags, but that is not checked on a native server. Guard with `ast.args.get("operation_modifiers")` instead of the regex.
   - The `end + 1` fix itself is right, and no other splice site has the off-by-one: every other `.end` slice in matview/ already uses `+1`.

**Lower-confidence concerns**
- **Regenerated HAVING (change 4).** When anything changes, the whole HAVING goes back through sqlglot (`rewritten.sql(sg_d)`) instead of being spliced. Measured rewrites:
  - MySQL: `REGEXP` becomes `REGEXP_LIKE()`, which MariaDB probably lacks (that would make registration fail); `||` becomes `OR`, which is wrong under PIPES_AS_CONCAT.
  - SQLite: `substr` becomes `SUBSTRING`, which needs SQLite 3.34 or later.
  - PostgreSQL: `^` becomes `POWER`.
  - Prefer token-span replacement, as the `qual_group_map` pass already does.
- **Change 2 (VALUES).** `_parse_column()` also accepts `->`, `::`, `[]`, `@x` and literals inside `VALUES(...)`. MySQL rejects all of these, so this is harmless. It newly fails to parse words sqlglot cannot read as a column, e.g. `VALUES(rollback)`, `VALUES(charset)` and `VALUES(returning)` (this matters only for MySQL non-reserved ones), but a bare select of those columns already fails in matview. view_drop.py only tokenizes and never parses.
- **MariaDB `GROUP BY TRUE` (change 3).** Only `_resolve_effective_group_by_exprs` knows TRUE means position 1. `planner_exact_routing.py:516` (`g.isdigit()`) and the second, same-named `_group_by_position` in base.py:174 do not; the latter is MySQL-only typing, so it is benign. Separately, `GROUP BY (1)` / `(TRUE)` is probably positional natively but is read as a constant here; that predates this change and is untested.
- **`_mysql_zero_width_column` (change 3).** It also drops base `CHAR(0)`/`BINARY(0)` keys, which hold two values ('' and NULL), so the comment "holds no value" is wrong for them; correctness is unaffected because the index is non-unique. The check matches by output alias, so hidden `__mv_grp_*` keys and renamed backing columns are never filtered. `extra_auto_index_cols` only adds Column refs, so a NULL-literal key never gets an index there. Tier1 uses `__mv_pk` when keys are nullable, so the literal NULL never enters a PRIMARY KEY or aux key.
- **`_quote_column_operand` (change 3).** It still quotes MySQL `UTC_DATE`/`UTC_TIME`/`UTC_TIMESTAMP` and PostgreSQL `user`/`current_role`/`system_user`: sqlglot parses them as columns, but the engine reads them as niladic functions. Same as before the change, and they are likely refused upstream as nondeterministic.

**Verified fine**
- `_quote_column_operand` gives the same results as the old regexes for every input except NULL, TRUE, FALSE and the parsed niladic functions. That includes the `quote_table` difference between the two callers, quoted or non-ASCII names, `db.t.c`, `set`/`end`, and SQLite `rowid`. It parses once per call at compile time only, so cost is negligible.
- `INSERT ... ON DUPLICATE KEY UPDATE a = VALUES(a)` and `VALUES(t.a)` still parse and round-trip. MariaDB `VALUE(t.g)` was already a Column. `_mysql_values_calls` (planner_exact_routing.py:564) still finds the calls.
- The HAVING rewrite is correct for an unselected group key (`WHERE __mv_grp_g > 1`, which was a read error before), for MySQL's documented preference for the GROUP BY column over an alias, and for SQLite's input-before-alias resolution.
- Union-all at plan time: `_uall_grp_alias_map` is unset there, and the fallback names the same `__mv_grp_*` column the store uses.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x52, Read x33, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

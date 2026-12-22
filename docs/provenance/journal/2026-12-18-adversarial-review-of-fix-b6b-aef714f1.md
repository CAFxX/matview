# Journal: Adversarial review of fix/b6b

- Agent id: `aef714f1e6cf8c38f`
- Launched: 2026-12-18T18:11:49.733Z (UTC); last activity 2026-12-18T18:20:13.360Z
- Model: opus; spawn depth 2; launched by agent `a22143527959e2ad7` (journal: 2026-12-18-fix-batch-b6b-mysql-pins-and-quotient-routing-a2214352.md)
- Related runs (same batch/train): [Fix batch B6b MySQL pins and quotient routing](2026-12-18-fix-batch-b6b-mysql-pins-and-quotient-routing-a2214352.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-18T18:11:49.733Z)

````text
Adversarial code review (read-only; do NOT edit files, do NOT touch git state, do NOT start docker containers or any database; read-only python is /home/cafxx/matview/.venv/bin/python; run offline tests only with `nice -n 15`, at most one pytest process).

Repo: matview (materialized-view maintenance via triggers; AGENTS.md at /home/cafxx/matview/AGENTS.md states the invariant: the materialized view must equal the original view on the same engine, exactly, no tolerances; refusal is the last resort; announced fallbacks use the lead phrase `exact result required: falling back to strategy <X>`). Worktree under review: /home/cafxx/.cache/matview-work/wt-fix-b6b (branch fix/b6b, commits beb29b56..HEAD; use `git -C <worktree> diff beb29b56..HEAD -- matview`). Do not anchor on my conclusions; find bugs.

What changed in production code:
1. matview/nondeterminism.py `session_settings_a_view_may_read(sql, schemas, *, mariadb)`: allow-list deciding which MySQL/MariaDB session settings (div_precision_increment, group_concat_max_len) a view's trigger must pin. New: VAR_*/STDDEV_* read nothing on MySQL 8.4/9.7, and on MariaDB only div_precision_increment unless the argument is a bare column resolved to a declared DOUBLE/FLOAT; Window/Subquery/Union/With/CTE/Limit/Offset etc. are setting-blind nodes (their children still decide). Failure mode to hunt: a view whose result CAN follow a setting but is left unpinned (the writer's setting then leaks into stored values), e.g. via nodes the walk skips, column-resolution mistakes (aliases, derived tables, CTE columns, qualified/unqualified names, case, same column name in two tables with different types, views over views), type families (DECIMAL/FLOAT/DOUBLE/REAL/NUMERIC/BIT/YEAR/unsigned), generated columns, or Div hidden inside any skipped node.
2. matview/planner_exact_routing.py (+ matview/planner.py `_mysql_unindexed_group_recompute`, matview/maintenance/single.py `_quotient_aggregate_items`): aggregates over a quotient (SUM/AVG/MIN/MAX/COUNT(DISTINCT) of an argument containing `/`) in a view that is not a single-table algebraic one now route to the announced full refresh (`QUOTIENT_AGGREGATE_FULL_REFRESH`), and an unindexed single-table quotient group recompute on MySQL/MariaDB routes to `UNINDEXED_GROUP_RECOMPUTE_FULL_REFRESH` instead of being refused (floating-point views keep the refusal; opt-in MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX keeps the recompute). Failure mode to hunt: shapes that aggregate a quotient but are still maintained by an algebraic delta or a restricted per-group recompute (join, self-join, LEFT JOIN, subquery in FROM, CTE, UNION ALL branches, aggregate over a window, quotient hidden in a CASE/COALESCE/CAST/function inside the aggregate, quotient via AVG's own division, `DIV`, `%`, `MOD`, stddev of a quotient, GROUP BY expressions, HAVING that aggregates a quotient, DISTINCT aggregates), plus shapes wrongly sent to full refresh that are fine, wrong announcement text/cost/remedy, the per-code opt-in being mis-handled (and `ignore_limitations` accidentally covering it), and strategies that disagree between `_natural_strategy_and_mode`, `_select_strategy_and_mode_unchecked` and `_exact_routing_fallback_for`.
Method: construct concrete SQL view definitions and plan them offline (helper pattern: `from matview import generate_materialized_view; from matview.sql_frontend import parse_view_definition; from matview.engines import Dialect; import dataclasses; spec = dataclasses.replace(parse_view_definition("CREATE VIEW mv AS <select>", dialect=Dialect.MYSQL), session_pins=(("div_precision_increment",4),("group_concat_max_len",1024))); plan = generate_materialized_view(SCHEMA_SQL, spec, dialect="mysql:8.4" or "mariadb:11.8", accept_limitations=["MYSQL_NO_TRUNCATE_TRIGGER"])`; inspect `plan.strategy`, `plan.strategy_diagnostics`, `plan.session_pins`, `plan.trigger_ddls`). Known facts you may rely on (verified natively): MySQL 8.4/9.7 VAR/STDDEV read no setting; MariaDB 10.11/11.8 VAR/STDDEV over INT/DECIMAL follow div_precision_increment, over DOUBLE do not; the live view of a join that aggregates a quotient is plan dependent (streamed aggregate keeps quotient digits, aggregate over a temporary table rounds each quotient), which is why such views are fully refreshed.
Report: at most 15 lines. For each finding: severity (P0 wrong result / P1 / P2), a minimal SQL repro (schema + view) and the observed plan vs expected, and the file/function. State plainly which classes you probed and found fine. No praise, no recap.
````

## Final report 1 (verbatim, handed back 2026-12-18T18:20:13.330Z)

````text
I found one P0. It is predicted from the engine mechanism and could not be run natively under the review rules. The pin allow-list held up under every probe. I deleted only my own scratch files; the other files in the shared scratchpad were already there.

1. **P0 (predicted; needs a native check on MySQL 8.4 and MariaDB 11.8; 9.7 rounds every quotient anyway).** The single-table quotient group recompute is just as plan-dependent as the join, and this change still keeps it.
   - The trigger recompute is `SELECT SUM(v/3) AS s FROM t WHERE (t.g)=(NEW.g) LOCK IN SHARE MODE`. It has no GROUP BY, so it always streams and keeps the quotient digits.
   - The live `GROUP BY g` streams only when the optimizer walks the g index. Otherwise it aggregates through a temporary table and rounds, which is the docstring's own claim.
   - Deterministic repros (schema `CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, v INT, KEY ix_g (g))`):
     - (a) View `SELECT g, SUM(v/3) AS s FROM t IGNORE INDEX (ix_g) GROUP BY g`, or the same with `FORCE INDEX (PRIMARY)`. Plan: ALGEBRAIC_DELTA with QUOTIENT_AGGREGATE_GROUP_RECOMPUTE, and the recompute drops the hint.
     - (b) Unindexed `nu(id, g, v)` with `accept_limitations=['MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX']`. The recompute is kept, although that opt-in is documented as accepting deadlocks only, not a weaker result.
     - (c) Plain indexed tables large enough that the optimizer picks a table scan plus a temporary table.
   - Data: insert (10,3,1), (11,3,1), (12,3,1). Expected live 0.9999; expected MV 1.0000 after the recompute.
   - The native single-table test only passes because its tiny table walks the index. There is no `_assert_the_oracle_streams` equivalent for single-table views.
   - Where: `planner_exact_routing.py` `_quotient_aggregate_full_refresh_fallback` (the `_can_use_single_table_algebraic()` exemption) and `_mysql_unindexed_group_recompute_fallback` (the opt-in path), plus `maintenance/single.py` `_pgmy_native_recompute_item`.
   - Fix: send every quotient aggregate to the full refresh, or prove the oracle's plan streams.

2. **P2 (wording and remedies).**
   - The UNINDEXED message says the full refresh is "both exact and safe", but its own cost text says writers can still deadlock with 1213.
   - The GROUP BY-expression remedy leaves out the opt-in.
   - These cases get the full refresh and an "add an index" remedy although a usable index exists:
     - a functional index `INDEX ((g+1))` for `GROUP BY g+1`;
     - a prefix index `INDEX (g(5))`;
     - `GROUP BY g, h` when an index on g exists.
   - The `CREATE INDEX ix_<t>_<cols> ON <t>` remedy does not quote identifiers.
   - The QUOTIENT_AGGREGATE_FULL_REFRESH remedy "SUM(v)/3 rather than SUM(v/3)" gives a different result and does not apply to column divisors such as `SUM(t.v/s.k)`.

3. **P2 (refusal not last resort).** `SELECT g, SUM(v/3), SUM(d DOUBLE) FROM nu GROUP BY g` with FLOAT_REASSOCIATION_ALLOWED is refused with MYSQL_GROUP_RECOMPUTE_REQUIRES_GROUP_INDEX, although a full refresh is available. With `ignore_limitations=True` it is still refused, so the global override does not cover it, which is correct.

4. **P2 (over-pinning, cost only).** `DIV`, `%`/MOD, `EXISTS` and `IN (subquery)` are not in the setting-blind set, so they pin both settings. Example: `SUM(v DIV 3)` also pins `group_concat_max_len`.

**Probed and found fine:**
- **Pins on MariaDB, no under-pin found.** Column resolution through:
  - derived tables (CAST, ROUND, COALESCE, IF/CASE, aggregates, `*`, nested, LIMIT);
  - CTEs, including a CTE named like a table, and an alias shadowing a table name;
  - correlated outer and inner references;
  - case and backquotes, joins with USING/NATURAL/comma, unions inside derived tables, nested plain views (inlined);
  - STORED versus VIRTUAL generated columns;
  - argument types FLOAT(p), FLOAT(M,D), REAL, DOUBLE PRECISION, DOUBLE ZEROFILL, BIT, YEAR, UNSIGNED, JSON and strings;
  - a `/` inside a window, subquery, CTE or union is still pinned.
- **Routing to QUOTIENT_AGGREGATE_FULL_REFRESH**, all correct:
  - join, self-join, LEFT, CROSS and comma joins, semijoins via IN and EXISTS, a global aggregate over a join;
  - a quotient only in HAVING, wrapped in COALESCE or `+1`, inside CASE;
  - SUM DISTINCT, AVG, MIN, MAX, COUNT DISTINCT;
  - ORDER BY/LIMIT, and an aggregate next to a window.
  - CTE, derived-table and UNION ALL join shapes take FULL_REFRESH_FALLBACK, and ROLLUP takes GROUPING_SETS_FULL_REFRESH.
- **Left algebraic, correctly:** `DIV`, `%`, `SUM(x)/3` and `AVG(x)` over a join.
- **Opt-in and consistency:** `ignore_limitations` does not stand in for the opt-in. The strategy chosen, the diagnostic and `_diagnose_tier3_fallback` agree in every case.
- **Not verified:** `SUM(t.v/3) OVER (PARTITION BY t.g)` over a join stays a partition recompute. That is only correct if windows always round each quotient.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: mcp__plugin_context-mode_context-mode__ctx_execute x22, Read x13, Bash x7, Write x4, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

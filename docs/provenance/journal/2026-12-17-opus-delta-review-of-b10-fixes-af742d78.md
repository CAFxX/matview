# Journal: Opus delta review of B10 fixes

- Agent id: `af742d781e81476e9`
- Launched: 2026-12-17T17:38:29.841Z (UTC); last activity 2026-12-17T18:56:45.768Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=true`, `effort=high`
- Related runs (same batch/train): [Fix batch B10 (SQLite over-refusals)](2026-12-17-fix-batch-b10-sqlite-over-refusals-aecd23ec.md), [Opus review of fix/b10](2026-12-17-opus-review-of-fix-b10-ae2de56f.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T17:38:29.841Z)

````text
Independent delta review (do not trust the author) of commit b3f292af on origin/fix/b10 (parent 548c6d50; master e1c48fa9) of CAFxX/matview. Read AGENTS.md first (MV must equal the live view exactly; silent divergence is P0; no tolerances; no regex SQL parsing; never weaken tests). Background: branch fix/b10 turns SQLite over-refusals into support (views whose SUM/AVG argument is PROVABLY integer register). A previous Opus review sent it back: (1) P0: `_sqlite_column_source` collected CTE names tree-wide so a nested-scope CTE named `t` hid base table `t`: REAL column passed as integer (repro: `CREATE TABLE t(id INTEGER PRIMARY KEY,g TEXT,x REAL)`; rows (1,'a',1e308),(3,'a',1e308); view `SELECT g, SUM(t.x) AS s FROM t WHERE EXISTS (WITH t AS (SELECT 1 AS x) SELECT 1 FROM t) GROUP BY g`; insert (2,'a',-1e308); CREATE INDEX ix ON t(g, x DESC) => live inf); (2) over-refusal: `SELECT *` over USING/NATURAL joins with shared names was refused though master registered it correctly; (3) ABS(INT64_MIN) overflow. The delta b3f292af claims: CTE names resolve by lexical scope (visible in the declaring statement, its nested scopes and the sibling CTEs of its WITH, since SQLite lets earlier CTEs see later ones); USING/NATURAL stars register again for INNER/LEFT/RIGHT/FULL, multi-column USING, 3-table chain, shared names USING does not collapse still refuse; ABS and SUM no longer integer-safe (operand-propagating set now Nullif/Min/Max plus Least/Greatest/Coalesce/If); two stale tests fixed (test_p1_engine_codegen.py, test_float_refresh_fail_closed.py); a pre-existing pyright self-reference error at matview/dialects/base.py:2777 fixed with a typed local; 7 new mutants. Hunt specifically: (a) ANY remaining way a non-integer (REAL / NUMERIC-affinity / TEXT / generated REAL / expression with float result / integer overflow to REAL for + - * etc. which SQLite converts to REAL on overflow in arithmetic! check that `a + b`, `a * b`, unary minus, CAST, `/`, `%`, `<<`, `|` etc. are treated soundly) can be classified provably-integer: lexical scoping edge cases (CTE shadowing a table in FROM of the same scope, a CTE referenced before declaration, recursive CTEs, CTE column lists, subquery aliases shadowing table names, alias same as base table, views-over-views, temp tables / attached schemas shadowing, quoted/case-different names (ASCII fold rules), CTE with same name as the outer CTE (inner shadows outer, outer visible again after the inner scope)); (b) USING/NATURAL: wrong column set/order/types for `*` and for `t.*`; NATURAL join with no common columns (cross join); chained USING across 3+ tables where the column is coalesced; RIGHT/FULL when SQLite < 3.39; after DML equal to the live view; (c) refusal vs master corpus: build a corpus of ~60 SQLite views that REGISTERED and matched the live view on master e1c48fa9 (use your own worktree of master to find them) and check none is newly refused or newly divergent on b3f292af; (d) test sensitivity: mutate the 3 key rules and confirm tests fail; test independence (oracle = live view); (e) the two 'expectedFailure' tests record pre-existing divergences: confirm they fail for the stated reason and that expectedFailure cannot mask a new break (is there a guard that flips when fixed?). Run test_sqlite_integer_provability.py, test_sqlite_from_shapes.py, and the SQLite offline modules touching the changed code, on SQLite 3.46.1 and (if available via pysqlite3-binary or CI harness) newer. Work in your own worktree ~/.cache/matview-work/wt-rvb10b (detached at origin/fix/b10; never edit /home/cafxx/matview; venv python read-only /home/cafxx/matview/.venv/bin/python; do not push/comment); SQLite only; nice -n 15. Rules ~/.claude/CLAUDE.md (context economy; delete worktree/scratch). Block only on defects vs master. Report <=8 lines: verdict MERGE / FIX-THEN-MERGE / SEND-BACK with minimal repros (SQLite version), what you could not run.
````

## Final report 1 (verbatim, handed back 2026-12-17T17:51:54.203Z)

````text
**Verdict: SEND-BACK.** b3f292af fixes the three findings from the last review: nested-scope CTEs, USING/NATURAL stars, and ABS/SUM. But the branch still has 3 new silent P0 divergences compared with master e1c48fa9. Master refuses each of these with FLOAT_PLAN_DEPENDENT_REFUSED; the branch registers them, and the MV differs from the live view after `CREATE INDEX` (SQLite 3.46.1). All three use the same setup: `CREATE TABLE t(id INTEGER PRIMARY KEY,g TEXT,x REAL)`, rows (1,'a',1e308),(3,'a',1e308), then insert (2,'a',-1e308), then `CREATE INDEX ix ON t(g,x DESC)`. The MV then holds 1e308 and the live view returns inf.
1. **CTE names are matched with Python `lower()`, which folds Unicode; SQLite folds ASCII only.** Table `"ä"`, plus `t2(g TEXT PRIMARY KEY)` holding 'a'. View: `WITH "Ä" AS (SELECT 1 AS x) SELECT "ä".g, SUM("ä".x) AS s FROM "ä" JOIN t2 ON t2.g="ä".g GROUP BY "ä".g`. `_sqlite_visible_cte` resolves `"ä"` to the CTE, but SQLite reads the table. Fix: compare names with ASCII-only case folding.
2. **Built-ins that an application function overrides are still trusted.**
   - LIKE and GLOB are in `_SQLITE_INTEGER_VALUED`, which is checked before `unclassified_functions`. Repro: `conn.create_function("like",2,lambda a,b:a,deterministic=True)` and `SELECT g, SUM(g LIKE x) AS s FROM t GROUP BY g`. GLOB behaves the same.
   - An application aggregate named `count` is also trusted. Repro: `create_aggregate("count",1,<max-of-x>)` and `SELECT SUM(c) AS s FROM (SELECT g, COUNT(x) AS c FROM t GROUP BY g)`.
   - Overrides of scalars (length, instr, unicode, coalesce, ifnull, nullif, iif, min, max, abs) are refused correctly.
3. **`TRUE`/`FALSE` are treated as `Boolean` even when a column has that name.** SQLite reads the column instead. Repro: add a REAL column `"true"` to `t`, then `SELECT g, SUM(true) AS s FROM t GROUP BY g`. `FALSE` and `CASE … THEN true` diverge the same way.

**What checks out:**
- **No regressions vs master:** 65-view corpus, 43 of which registered on master; none is newly refused or newly divergent on the branch, and 12 more now register and match.
- **Scoping:** 15 scoping probes are all correct: nested scopes, later CTEs, aliases, subquery shadowing, CTE shadowing a view, temp tables.
- **USING/NATURAL:** 25 shapes (INNER/LEFT/RIGHT/FULL, 3-table chains, `t.*`, NATURAL with no common column) stay in step with master and match the live view after 11 DML steps.
- **Arithmetic, unary minus, `%` and `MAX(1,x)`** are all classified as not provably integer.
- **AVG/TOTAL of integers that overflow** gave the same result in every row order (3000 random trials).

**Mutation testing:** 8 of 11 mutants were killed. Three survived:
- making recursive WITHs usable: only loses conservatism;
- making duplicate CTE names usable: SQLite rejects duplicate WITH names, so this can't be reached;
- making CTEs with a column list usable: my swapped-name probe was refused by another path, so this guard has no killing test.

**The two expectedFailure tests:** both fail on master the same way, and diverge even at initial population with no SUM (`WITH c AS (SELECT g,2 AS x FROM t) SELECT c.id,c.x FROM t AS c`). They flip to a failure when fixed, since both pytest and unittest count an unexpected success as a failure. But they catch any exception, and neither divergence is in TODO.md. Recording both there is required before merge (AGENTS.md: every finding fixed or recorded in TODO.md before merge).

**Gates on 3.46.1, all green:**

| Module | Time | Result |
|---|---|---|
| test_sqlite_integer_provability | 5s | 13 OK, 2 xfail |
| test_sqlite_from_shapes | 1s | 8 OK |
| test_float_refresh_fail_closed | 6s | 21 OK, 1 skip |
| test_p1_engine_codegen | 13s | 72 OK |
| test_sqlite_exact_float_aggregates | 50s | 69 OK |
| test_sqlite_ungrouped_columns | 26s | 12 OK |

**Not run:**
- No other SQLite version: pysqlite3 is not installed, and no build older than 3.39 was available for RIGHT/FULL joins.
- Pre-existing, not blocking: GROUP_CONCAT diverges after an index change on master too.

Both worktrees and all scratch files are deleted; nothing was edited in /home/cafxx/matview.
````

## Follow-up brief 1 (verbatim, 2026-12-17T18:14:19.010Z; the harness frames it as "The coordinator sent a message while you were working")

````text
The coordinator sent a message while you were working:
Please re-review origin/fix/b10 head 315fdfc6 (parent b3f292af, the one you sent back). Author claims: (1) every CTE/table/alias/column comparison in the classifier now uses ASCII-only `ascii_fold` (renamed from pg_ascii_fold in engines.py/name_binding.py/manager.py/mutation_testing.py, same docstring as fix/b1 f9eb51ff so merges are clean); (2) registered spec records `sqlite_shadowing_functions` (application functions sharing a built-in's name, scalar/aggregate/window any arity, read from PRAGMA function_list); new `_sqlite_builtin_runs` is the single place trusting a built-in by name (LIKE, GLOB, COUNT, LENGTH, INSTR, UNICODE, COALESCE/IFNULL, IIF, NULLIF, MIN/MAX, ranking window fns); if the catalog was not read nothing is trusted so offline generation refuses SUM(LENGTH(..)), SUM(.. LIKE ..), SUM(COALESCE(..)); ESCAPE/REGEXP/MATCH stay unprovable; (3) bare TRUE/FALSE trusted only when no schema-table/alias/CTE/derived-table column is named so, derived-table column lists count as positional renames. Re-run YOUR 3 repros and extend: functions registered AFTER view registration (an application function created later that shadows a trusted built-in, on the writer connection or another connection: the spec was computed at registration: is it re-checked or silently stale? same for functions registered on a connection with deterministic=False vs True, and for the writer connection differing from the registering one), function_list containing the built-ins with different arities, `PRAGMA function_list` on SQLite versions/builds lacking it or on libSQL, case spelling (`LIKE` vs `like`), the new spec field in catalog/serialization/diff_views/check_schema_drift (does it cause false drift or fail on reading an old/odd catalog), and rerun the 65-view master corpus for regressions and the survivors/mutants you listed. Also look at ABS/SUM removal. Same rules as before (own worktree, delete when done, no push). Report <=8 lines: verdict MERGE / FIX-THEN-MERGE / SEND-BACK + repros.

Address this before completing your current task.
````

## Final report 2 (verbatim, handed back 2026-12-17T18:27:10.947Z)

````text
**Verdict on 315fdfc6: SEND-BACK.** All 3 of my earlier repros are now refused (Unicode CTE fold, LIKE/GLOB/COUNT overrides, columns named TRUE/FALSE), but the new name-based trust has a hole that silently diverges where master refuses.

**New P0 (SQLite 3.46.1).** `_sqlite_builtin_runs` takes a call's names from the class sqlglot parses it into, not from the name SQLite actually calls. So an application function whose name is not a SQLite built-in is trusted as one:
- sqlglot reads `CHAR_LENGTH`, `CHARACTER_LENGTH` and `LEN` as `Length`, `LOCATE`, `STRPOS` and `CHARINDEX` as `StrPosition`, `NVL` as `Coalesce`, and `GREATEST` as `Greatest`.
- Repro, same setup as before: `t(id INTEGER PRIMARY KEY,g TEXT,x REAL)`, rows (1,'a',1e308),(3,'a',1e308), insert (2,'a',-1e308), then `CREATE INDEX ix ON t(g,x DESC)`.
  - `create_function("char_length",1,lambda a:a,deterministic=True)` and `SELECT g, SUM(CHAR_LENGTH(x)) AS s FROM t GROUP BY g`: the MV holds 1e308, the live view returns inf.
  - `create_function("nvl",2,lambda a,b:1e308 if a%2 else -1e308)` and `SUM(NVL(id,1))`: the same divergence. `GREATEST(id,1)` behaves the same.
- len, locate, strpos, charindex and character_length also register; char_length, len and character_length diverge.
- Fix: trust a call only when the name as written (the `_SQLiteNamedCalls` parse or the token) is a SQLite built-in spelling.

**What checks out:**
- **No regressions vs master:** 67-view corpus (now with USING/NATURAL, LIKE/GLOB and window shapes). All 47 views that register on master still register and match the live view; 15 more now register and match.
- **Name handling:** every trusted built-in appears as built-in in `PRAGMA function_list`, and an application override of any of them is caught at any arity, deterministic or not, in either case spelling. Case-folded aliases, CTE column lists and inner expression names called TRUE are trusted only where correct.
- **PRAGMA missing or denied:** an authorizer DENY gives None, so nothing is trusted. IGNORE (empty rows) gives `()`, so everything would be trusted, but the existing nondeterminism check still refuses the view. Hardening suggestion: return None on an empty catalog too.
- **Spec field:** not stored in the catalog, so no drift risk. `check_schema_drift` uses the stored plan, and `diff_views` reclassifies through `_classify_native_functions` on the live connection.
- **ABS/SUM removal:** costs no master view.
- **Gates, all green:**

| Module | Time | Result |
|---|---|---|
| test_sqlite_integer_provability | 5s | 24 OK, 2 xfail |
| test_sqlite_from_shapes | 1s | 8 OK |
| test_float_refresh_fail_closed | 6s | 21 OK |
| test_p1_engine_codegen | 14s | 72 OK |
| test_sqlite_exact_float_aggregates | 62s | 69 OK |
| test_sqlite_ungrouped_columns | 35s | 12 OK |
| test_sqlite_writer_connections | 1s | 13 OK |

  pyright shows the same count on branch and master (252 each; this venv lacks sqlalchemy, so the baseline is not 0).
- **Mutants:** 14 of 16 killed. The two survivors cannot cause a wrong result: making recursive WITHs usable only loses conservatism, and derived-table column lists are a syntax error in SQLite.

**Not blocking (both also on master, neither tracked in TODO.md as far as I could find):**
- **Functions created after registration are never re-checked.** A `like()` created later on the same connection, deterministic or not, diverges at once. Master diverges the same way with a `lower()` created later.
- **The two expectedFailure divergences** (`t AS c` shadowing CTE `c`, and `t.*` beside a literal of the same name) are still not recorded in TODO.md.

**Not run:** libSQL, SQLite builds other than 3.46.1, and a writer connection different from the registering one with an override present.

Both worktrees and all scratch files are deleted; nothing was pushed.
````

## Follow-up brief 2 (verbatim, 2026-12-17T18:41:22.381Z; the harness frames it as "The coordinator sent a message while you were working")

````text
The coordinator sent a message while you were working:
Please re-review origin/fix/b10 head 73b5f870 (parent 315fdfc6, which you sent back for names read from the sqlglot class). Author claims: a call is trusted only by the name AS WRITTEN (read back from the source text at the start/end positions sqlglot records), AND that name is a built-in in the connection's PRAGMA function_list not replaced by any application function (scalar/aggregate/window), AND is in a positive table of names with the sqlglot classes each may be read into (LENGTH, INSTR, UNICODE, COUNT, ranking fns, COALESCE/IFNULL, IIF, NULLIF, MIN, MAX), AND sqlglot read it into an allowed class. Not trusted: calls with no recoverable written name (IF(..), POSITION(..)), any call when the catalog is None or empty; LIKE/GLOB as operators use the fixed operator name; spec field is now `sqlite_builtin_functions`; ABS/SUM rejected by construction; new adversarial generator `TestApplicationFunctionsUnderEveryName` (26 names from sqlglot's Parser.FUNCTIONS etc., scalar + aggregate, 1 and 2 args, plain and in a derived table) plus a syntax test (IS DISTINCT FROM, ||, ->, ->>, CASE, IIF, BETWEEN, IN, CAST, COLLATE, LIKE/GLOB, REGEXP, MATCH, ESCAPE). Try to break it: position recovery (start/end wrong or None after comment stripping/keyword quoting/`_strip_sql_comments` rewriting/whitespace/newlines/unicode before the call/quoted function names "length"(x)/[length](x)/`length`(x)/schema-qualified `main.length(x)`/ aliases/ nested calls/ same call text appearing twice with different positions/ text modified between parse and classification (is the text positions from the SAME string the AST was parsed from?)), functions with the same name but a TEMP/attached-database/virtual-table-module/loaded-extension origin, application functions with name collisions with built-ins of other arities, `PRAGMA function_list` columns across SQLite versions (builtin flag, type, narg, flags: 3.46.1 and newest you can get), window functions with FILTER/OVER, aggregates with DISTINCT/ORDER BY, and rerun your 67-view master corpus for regressions + your earlier repros (char_length/nvl/greatest, like/glob/count overrides, true/false columns, "ä"/"Ä"), plus the gates you ran before. Same rules (own worktree, delete when done, no push). Report <=8 lines: verdict MERGE / FIX-THEN-MERGE / SEND-BACK + repros. If you also see unsoundness in the *design* (not just spellings), say so plainly: I will then drop the integer-provability lift and land the rest of B10 without it.

Address this before completing your current task.
````

## Final report 3 (verbatim, handed back 2026-12-17T18:56:45.697Z)

````text
**Verdict on 73b5f870: FIX-THEN-MERGE.** One newly registered divergence remains, and it is a small design gap, not a reason to drop the lift. The name check reads `raw_select_sql`, and after a plain view is inlined that text is matview's own sqlglot rendering, not what the user wrote.

**Repro (SQLite 3.46.1):**
- Setup: `t(id INTEGER PRIMARY KEY,g TEXT,x REAL)` with rows (1,'a',1e308),(3,'a',1e308), then `create_function("char_length",1,lambda a:a,deterministic=True)` and `CREATE VIEW v0 AS SELECT g, char_length(x) AS n FROM t`.
- View: `SELECT g, SUM(n) AS s FROM v0 GROUP BY g`. The branch registers it; master refuses it.
- The MV holds 16 (built-in LENGTH) where the live view returns inf, already at initial population.
- Root cause is on master too: inlining renames `char_length` to `LENGTH` and `nvl` to `COALESCE`, so even `SELECT id, n FROM v0` diverges on master.
- Fix: trust no call when plain views were inlined (the text was regenerated), or keep the original call names when inlining. Either way, record the inlining-rename P0 in TODO.md.

**Design:** sound apart from the gap above. Trusting the written name, checked against `PRAGMA function_list` built-ins minus application functions and against the allowed sqlglot classes, closes every spelling hole I tried. The remaining assumption is shared with master: functions created after registration, or present only on another writer connection, are never re-checked. That is not tracked in TODO.md.

**What I tried, all refused or matching the live view:**
- **Position recovery:** comments, newlines/tabs, Unicode and emoji before the call, lower case, `"length"`/`[length]`/`` `length` ``, nested calls, FILTER/OVER, `COUNT(DISTINCT)`, `count(x ORDER BY y)`, the `LIKE(y,x)` call form. Quoted names are just not trusted.
- **The aliased app function written directly in the view** (`CHAR_LENGTH` with an application function): refused in 16 placements, including comments, `main.`, CTE, derived table, window, HAVING, UNION, scalar subquery, TOTAL and AVG.
- **Earlier repros:** char_length/nvl/greatest/len/locate/strpos/charindex (21 alias spellings at 1 and 2 args), like/glob/count overrides, true/false columns (directly and through views), and "ä"/"Ä".
- **Generated columns:** a keyword-led generation expression is re-parsed with a "SELECT " prefix, which misaligns positions. That leads only to refusals, since the top level can only be the keyword function or an integer operator.
- **TOTAL/AVG of integers that overflow:** no order dependence in 4000 randomized permutation trials at the int64 edges.

**Regressions vs master:** none on the 67-view corpus. All 47 views that register on master still register and match, and 15 more register and match.

**Mutants:** 9 of 13 killed. The 4 survivors are equivalent, unreachable or harmless:
- trusting an empty catalog: the nondeterminism check refuses such views first;
- skipping the class check: I found no trusted name that sqlglot reads into another class;
- ignoring the operator's written name: no reachable case;
- trusting quoted names: SQLite runs the built-in for those, so the result is still right.

Putting ABS back into the operand set is equivalent too: ABS is not in the trusted-call table, so it is rejected by construction.

**Gates (SQLite 3.46.1), all green:**

| Module | Time | Result |
|---|---|---|
| test_sqlite_integer_provability | 23s | 28 OK, 2 xfail |
| test_sqlite_from_shapes | 2s | 8 OK |
| test_float_refresh_fail_closed | 15s | 21 OK |
| test_p1_engine_codegen | 41s | 72 OK |
| test_sqlite_exact_float_aggregates | 112s | 69 OK |
| test_sqlite_ungrouped_columns | 63s | 12 OK |
| test_sqlite_writer_connections | 2s | 13 OK |

Load average was 12–14, so these times are about twice the earlier ones; the new generator adds a few seconds on its own. pyright shows the same count on branch and master (252 each; this venv lacks sqlalchemy, so the baseline is not 0).

**Not run:** newer SQLite or libSQL (pysqlite3 is not installed), virtual-table overloading via `xFindFunction`, and extension-loaded functions (these list as non-built-in, so they are not trusted).

Worktrees and scratch files are deleted; nothing was pushed.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x60, mcp__plugin_context-mode_context-mode__ctx_execute x25, Read x4, SubagentHandback x3, Write x2, ToolSearch x1.

## Review verdicts and what changed

The lead's review verdicts and send-backs for this run are the 2 follow-up brief(s) above, verbatim. Independent reviewer runs for the same batch are listed under "Related runs".

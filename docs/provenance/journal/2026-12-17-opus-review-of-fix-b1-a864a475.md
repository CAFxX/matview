# Journal: Opus review of fix/b1

- Agent id: `a864a4755b82ae951`
- Launched: 2026-12-17T11:27:01.450Z (UTC); last activity 2026-12-17T11:34:21.905Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=true`, `effort=high`
- Related runs (same batch/train): [Fix batch B1 (SQLite P0/P1)](2026-12-17-fix-batch-b1-sqlite-p0-p1-a3eb13b4.md), [Apply B1 review follow-ups](2026-12-17-apply-b1-review-follow-ups-af0836b6.md), [Assemble train 3 (b1+b4+ro-view+TODO)](2026-12-17-assemble-train-3-b1-b4-ro-view-todo-a8958642.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T11:27:01.450Z)

````text
Independent adversarial review (do not trust the author) of branch origin/fix/b1 (5 commits on master e1c48fa9; SQLite only) of CAFxX/matview. Read AGENTS.md first (equivalence invariant, no regex SQL parsing, refusal is last resort/over-refusal is a defect, registration is proof of coverage, exactness, never weaken tests). Changes claimed: (1) SQLite keywords that are valid column names (`false`,`true`,`offset`,`window`,`fetch`) are double-quoted in `_strip_sql_comments`; (2) the trigger catalog reports tables under their catalog spelling matched with NOCASE (ASCII-only fold) for ASCII table-name case; (3) compile-time refusal when a view names two columns or reads two tables differing only in non-ASCII case; (4) the binder refuses reads of `pragma_*`/`sqlite_*` relations that are not real tables (UNSUPPORTED_READ with remedy; authorizer based); (5) `_refuse_sqlite_double_quoted_strings` refuses double-quoted string literals (DQS) with the `'a'` remedy, run after the nondeterminism check. Hunt for: wrong results/divergences vs the live view the changes introduce or fail to fix (the live view on the same SQLite is the only oracle): keyword-named columns in every clause position (select list, WHERE, GROUP BY, ORDER BY, aggregate args, window specs, join ON/USING, subqueries, CTEs, aliases, qualified `t.offset`, string literals/identifiers that merely CONTAIN the keyword text, comments, quoted strings 'offset', function names, `LIMIT x OFFSET y`, `FETCH` forms, window `OVER (...)`) — the quoting in _strip_sql_comments must not touch string literals/real clauses (this is a text-level pass: check carefully for sqlglot-AST-vs-text violations and for tokens inside literals/comments/quoted identifiers); NOCASE table-name matching (names differing only by ASCII case in triggers/drift/drop/repair paths; sqlite_master spelling vs user spelling; attached databases/temp schema); the non-ASCII case-twin refusal (false positives: over-refusal for names differing in non-ASCII chars that SQLite does NOT fold; false negatives: SQLite's own folding rules: ASCII only; check `Å` vs `å`, `İ`), pragma/sqlite_* refusal (false positives on legitimate tables named like pragma functions or `sqlite_sequence`, `sqlite_stat1`, eponymous virtual tables, table-valued functions like json_each/generate_series which MUST stay supported if they are today; libSQL/APSW/SQLCipher/Turso drivers without authorizer: behaviour there), DQS (SQLite's DQS misfeature: double-quoted identifier that is not a column falls back to a string: `SELECT "hello"`; check mode where DQS disabled by compile option/`sqlite3_db_config`, double-quoted identifiers that ARE columns must keep working, in DEFAULT/CHECK/index expressions/GROUP BY). Also run the new test module test_sqlite_name_resolution.py, the curated mutants it names, and mutate 2 more rules to confirm tests fail; check remedies are actionable and tested to register exactly. Work in your own worktree ~/.cache/matview-work/wt-rvb1 (detached at origin/fix/b1; never edit /home/cafxx/matview; its .venv python is usable read-only: /home/cafxx/matview/.venv/bin/python; do not push/comment). SQLite 3.46.1 plus another version if you can. Rules: ~/.claude/CLAUDE.md (context economy, nice, never flaky, delete worktree/scratch). Block only on defects vs master. Report <=8 lines: verdict MERGE / FIX-THEN-MERGE / SEND-BACK with minimal repros, what you could not run.
````

## Final report 1 (verbatim, handed back 2026-12-17T11:34:21.864Z)

````text
Verdict: **MERGE**. I found no regressions against master on SQLite 3.46.1 or 3.54.1. Two cheap follow-ups are listed below; fold them in or put them in TODO.md.

- **What I checked:** the new module passes on both versions (15 tests, 1.1 s). All 18 curated mutants are killed. I wrote and ran 133 differential probes on fix/b1 and on master, with the live SELECT as the oracle and DML after registration.
  - **Keyword quoting:** 59 of the keyword-name probes are OK on the branch; on master they diverged or errored (~17 silently diverged, e.g. `SELECT id, offset & 3 FROM t`). Quoting never touched string literals, comments, quoted identifiers, `LIMIT x OFFSET y` or `WINDOW w AS (...)`.
  - **Other claims:** an ASCII-case table spelling (`Tt` read as `tt`) now works through register, DML, drift check, repair and drop (master refused it). `pragma_*` and `sqlite_master` reads are refused; json_each/json_tree and a real table `pragma_x` keep working.
- **Follow-up 1, divergence, also on master:** the DQS check in `matview/dialects/sqlite.py` matches names with Python `.lower()`, which folds non-ASCII letters. Repro on table `d(id INTEGER PRIMARY KEY, "É" INTEGER, ...)`:
  - `SELECT id FROM d WHERE "é" = 'é'` is not refused. SQLite reads `"é"` as the string `'é'`; matview maintains it as column `É`. After `INSERT INTO d VALUES (3,...,30,...)` the MV is missing row 3.
  - `SELECT id, "é" AS c FROM d` is the same: the MV gives 30 where the live view gives `'é'`.
  - Fix: fold ASCII only when building `named` and comparing words.
- **Follow-up 2, test gap:** I applied 3 extra mutants. Dropping `DOT` or `WHERE` from `_OPERAND_EXPECTED_AFTER` is killed. Changing the star check in `compiler.py` to `isinstance(star.parent, (sqlglot_exp.Select,))` survives, and it really diverges: `SELECT d.* FROM d` over columns `"é"`/`"É"` gives `[(1,2,2),(2,4,4)]` instead of `[(1,9,2),(2,3,4)]`. Add a `SELECT d.* FROM d` case to the twin-refusal test.
- **Not blocking, same as master:**
  - An unquoted keyword after `~ & | << >>` or `IS [NOT] DISTINCT FROM` still fails with a raw sqlglot ParseError instead of a refusal with a remedy. In `IS DISTINCT FROM`, master diverged and the branch now errors.
  - A double-quoted name that is a column of another scope's table (e.g. `SELECT "x" FROM d WHERE EXISTS (SELECT 1 FROM w)`) gives a raw ValueError, not the DQS remedy.
  - Kelvin-sign twin tables (`"K"` with `k`): the view over `k` is now refused (master maintained it correctly). That refusal is justified, because which twin matview picks depends on creation order and master diverged on `"K"`.
- **What I could not run:** libSQL, APSW, SQLCipher or Turso (not installed; without an authorizer the code takes the same path as master), attached databases, and a DQS-disabled SQLite build. The pragma remedy is not shown to make a view register, since no strategy can maintain such a read. No full suite or CI.
- **Cleanup:** both worktrees and the scratch files are deleted.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x38, mcp__plugin_context-mode_context-mode__ctx_execute x4, Read x3, Write x1, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

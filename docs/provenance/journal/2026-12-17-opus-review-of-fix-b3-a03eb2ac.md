# Journal: Opus review of fix/b3

- Agent id: `a03eb2ac6aac492c9`
- Launched: 2026-12-17T17:55:19.014Z (UTC); last activity 2026-12-17T18:29:45.101Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=true`, `effort=high`
- Related runs (same batch/train): [Fix batch B3 (MySQL/MariaDB P0)](2026-12-17-fix-batch-b3-mysql-mariadb-p0-a8d585a5.md), [Opus review of B3 production diff](2026-12-17-opus-review-of-b3-production-diff-ab280076.md), [Opus delta review of B3 fix](2026-12-17-opus-delta-review-of-b3-fix-a3b7482d.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T17:55:19.014Z)

````text
Independent adversarial review (do not trust the author) of origin/fix/b3 (head 365b35c2, 5 commits on master e1c48fa9) of CAFxX/matview. Read AGENTS.md first (MV must equal the live view exactly incl. result types and multiplicity; silent divergence is P0; no regex SQL parsing; never weaken tests; MySQL 8.4/9.7/26.10 and MariaDB 10.11/11.8/12.3/13.1 supported). Claims: (1) c977ae3a: MySQL `SQL_BIG_RESULT` hint spliced after the whole SELECT keyword (was `SELEC SQL_BIG_RESULTT`, error 1064); (2) 677eb0d6: `VALUES(t.col)` with a qualified/quoted column kept by full refresh like `VALUES(g)` (raw ParseError before); (3) 15a168ac: grouping by a NULL column / keyword-value keys (`SELECT NULL AS k, COUNT(*) FROM t GROUP BY k`; MySQL 8.4 error 1167, MariaDB error 1054 before) registers and is maintained: zero-width group-key index handling, keyword-literal key quoting, MariaDB `GROUP BY TRUE` = position 1 handled; (4) 6c8be35d: HAVING on a grouped but unselected key reads the store column that holds it (rewritten through sqlglot: author says it can rewrite function spellings e.g. REGEXP -> REGEXP_LIKE, only in previously-broken cases: VERIFY); (5) 365b35c2: native pins for backslash-escaped literals and `_utf8mb4'..'` introducer columns. Hunt: wrong results after INSERT/UPDATE/DELETE/rollback vs the live view (oracle = original view run on the same engine) for: NULL/constant/keyword group keys (TRUE/FALSE/NULL/CURRENT_TIMESTAMP literals as keys, constant expressions, multiple keys mixing NULL and real columns, key of type BLOB/TEXT/JSON/DECIMAL/DATETIME/BIT/ENUM, collation/PAD SPACE/trailing-space keys, group key NULL vs real NULL grouping, GROUP BY position/alias/expression with ONLY_FULL_GROUP_BY on and off, WITH ROLLUP), result types and metadata (author notes a constant integer in a grouped view is stored INT but BIGINT live on MySQL 8.4 and NULL-literal column type 6 live vs varbinary stored: judge whether these are NEW regressions vs master (views that previously refused now register with a type difference = silent divergence if the oracle compares types: the repo compares result types deliberately) and if so whether they must be fixed or the shape refused), HAVING variants (HAVING referencing key not selected, alias, aggregate not selected, HAVING with subquery, with window, ORDER BY/LIMIT interplay, case-insensitive names, functions that sqlglot respells for MySQL vs MariaDB: any respelling that changes semantics = P0), `VALUES()` in ON DUPLICATE KEY contexts vs select lists, user-written `SELECT SQL_BIG_RESULT ...` views (author says refused with a confusing message: confirm same on master, not a regression), trigger-code correctness for the hint splice with `/*+ hints */`, comments, `SELECT ALL`, `DISTINCT`, `STRAIGHT_JOIN`, `HIGH_PRIORITY`, leading whitespace/newlines. Compare behaviour vs master on a corpus of ~40 MySQL/MariaDB views that registered on master: none may be newly refused or newly divergent. Test sensitivity: mutate 4 key rules and confirm test failures; test independence. Run natively on MySQL 8.4 and MariaDB 11.8 (CI server flags from .github/workflows/ci.yml; ONE container at a time, `--memory 2000m`, fresh per module, prefix rvb3-, `docker rm -fv` after; Lima VM `docker` is running; other agents share it: unique names, nice -n 15; test_query_ast_materialization is OOM-killed at 2000m on master too: skip it): test_mysql_storage_and_session_dependence, test_generated_code_environment, test_group_key_collation, test_mysql_refusal_rules (offline), test_native_dml_interactions, plus your own scenario tests. Worktree ~/.cache/matview-work/wt-rvb3 (detached at origin/fix/b3; never edit /home/cafxx/matview; venv python read-only /home/cafxx/matview/.venv/bin/python; do not push/comment). Rules ~/.claude/CLAUDE.md (context economy; delete worktree/containers/scratch). Block only on defects vs master. Report <=8 lines: verdict MERGE / FIX-THEN-MERGE / SEND-BACK with minimal repros (engine versions), what you could not run.
````

## Final report 1 (verbatim, handed back 2026-12-17T18:29:45.058Z)

````text
**Verdict: FIX-THEN-MERGE.** None of the views that registered on master is newly refused or newly wrong. Corpus: 330+ views run natively on MySQL 8.4.13 and MariaDB 11.8.9, both branch and master; 65 and 66 views registered on master and stay OK on the branch. Claims (1) to (5) hold: the hint is spliced correctly after `/*+ */`, comments, leading whitespace, `ALL`, `DISTINCT`, `DISTINCTROW` and `WITH`; `VALUES(t.x)` works; NULL and TRUE keys work, with MariaDB's `GROUP BY TRUE` read as position 1; HAVING on a key the view does not select works; the native pins pass. A user-written `SQL_BIG_RESULT`/`SQL_SMALL_RESULT` view is refused with the same confusing message on master. Every sqlglot respelling of HAVING I found (hex literals, `REGEXP`→`REGEXP_LIKE`, `"str"`→`` `str` ``) also happens on master for the same views.

1. **Blocking, MariaDB 11.8 only (refused on master, silently wrong on the branch):** a HAVING on a case- or space-insensitive key the view does not select. Repro: `cs VARCHAR(20) COLLATE utf8mb4_unicode_ci`, rows `'a'`, `'A'`, `'a '`; view `SELECT COUNT(*) AS n FROM t GROUP BY cs HAVING BINARY cs = 'a '`. Live gives 1 row (MariaDB applies that HAVING to each row before grouping); the view is empty right after registration. MySQL 8.4 is exact. Refuse this shape on MariaDB or route it to full refresh; it belongs with the tracked P0 at TODO.md:129.
2. **Newly registered on both engines, tracked P0 (TODO.md:156):** a double-quoted string in a rewritten HAVING is read as a column. `SELECT g AS k, MAX(s) AS x, COUNT(*) AS n FROM t GROUP BY g HAVING g > 0 AND MAX(s) <> "x"` returns no rows instead of all groups; the same view without the key alias is already wrong on master. Record that the branch exposes more views to it.
3. **Already wrong on master, not in TODO.md, both engines** (record, not this PR's fault):
   - `COUNT(DISTINCT x, s)` keeps a group whose rows all have a NULL in x or s: `SELECT g, COUNT(DISTINCT x, s) AS cd FROM t GROUP BY g` is wrong right after registration.
   - MariaDB only: `0x41` in HAVING is respelled `x'41'`, and MariaDB evaluates `x'41' + 0` as 0, so `SELECT g, COUNT(*) AS n FROM t GROUP BY g HAVING g > 0 AND 0x41 + 0 = 65` registers with no rows.
4. **Type-only differences (values match):** a `NULL` literal column has type 6 live but VARBINARY/VARCHAR stored, and on MySQL 8.4 a constant integer or `TRUE` is BIGINT live but INT stored. Master already has these for views it registers (`SELECT id, NULL AS k FROM t`, `SELECT g, 1 AS one, COUNT(*) …`), so this is not a regression; the branch adds key views of the same kind. The new test `_assert_equal_but_for_null_pseudo_type` skips the type check for those columns. This class is not in TODO.md and needs an entry, or a reader that emits the literal itself.
5. **Test sensitivity:** of 4 mutants of my own, the hint splice one was caught (4 failures in `test_mysql_refusal_rules`). Three survived every offline and native test:
   - Drop the aggregate guard in `_having_over_stored_group_keys`: `g AS k … HAVING g > 0 AND SUM(g) > 2` is then wrongly refused.
   - Stop lower-casing in `key_of`: `GROUP BY g HAVING G > 1` is then wrongly refused.
   - Treat join views as single-table: I found no valid MySQL query that exercises it.

   The first two only cause refusals, never wrong results; pin those two views. The new tests do use the live view as their oracle.

**Gates on the branch:**

| Module | MySQL 8.4 | MariaDB 11.8 |
|---|---|---|
| test_mysql_storage_and_session_dependence | 58 passed, 20s | 57 passed, 20s |
| test_generated_code_environment | 176 passed, 32s | 176 passed, 23s |
| test_group_key_collation | 40 passed + 1 xfail, 50s | 37 passed, 33s |
| test_native_dml_interactions | 42 passed, 31s | 44 passed, 23s |

Offline, `test_mysql_refusal_rules` is OK, and `test_p1_engine_codegen` plus `test_no_regex_sql_parsing` give 79 passed.

**Not run:** MySQL 9.7/26.10, MariaDB 10.11/12.3/13.1, PostgreSQL, SQLite natively (the HAVING rewrite runs on every engine; I only checked offline that sqlglot respells HAVING the same way for PostgreSQL and SQLite), ONLY_FULL_GROUP_BY off, and `test_query_ast_materialization`.

Containers, the three worktrees and the scratch files are all deleted.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x47, mcp__plugin_context-mode_context-mode__ctx_execute x15, Read x6, Write x2, ToolSearch x1, mcp__plugin_context-mode_context-mode__ctx_batch x1, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

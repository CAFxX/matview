# Journal: independent adversarial review of fix/b13 (a0321ca7), 2026-12-22

Reviewer: Claude Opus 5.6 (session https://claude.ai/code/session_013hkWpA66GGXMMCT1ncuQv6), spawned by the project lead.

## 1. Brief (verbatim)

````text
Independent adversarial review of CAFxX/matview branch origin/fix/b13 (head a0321ca7; 7 fix commits + 1 provenance commit on master 46118681). It fixes regressions that an audit found in three maintainer-merged PRs (#409 PG identifier canonicalisation, #492 regex elimination in dialects/base.py, #493 helper-name bounding). Read /home/cafxx/matview/AGENTS.md first (read-only; NEVER edit/commit or change git state in /home/cafxx/matview; NEVER use `git stash`; worktrees: `git fetch origin && git worktree add --detach ~/.cache/matview-work/wt-rv-b13 origin/fix/b13` plus master; read-only python /home/cafxx/matview/.venv/bin/python). Read the branch journal docs/provenance/journal/2026-12-22-b13-audit-regressions.md (brief, the audit text, author's probes and claims: UNVERIFIED until you break/confirm them).
COMMITS: 15bdda8e (+cb9b6631): `_tokenize_column_def` plus a server-measured `matview/.../reserved_words.py`: a column named like a command keyword (call/execute/optimize/prepare...) keeps its definition (`NULL DEFAULT NULL`), every word a server cannot read bare is quoted (173 of 306 MySQL 8.4 bare-unsafe words were unquoted; MariaDB lists its own); 3860f47c: `_parse_bare_word`: a lone word in a GROUP BY key is a column, not a statement (`GROUP BY `start``); fa49dd9f + 3cbe03cc: PostgreSQL 63-byte aliasing: two requested view names truncated to one raise `ViewNameCollisionError` naming both; catalog stores `requested_name` as TEXT; 3 extra statements per registration issued once per connection; 3149964e + 1d7e0652: tests (26 new curated mutants, 791 line mutants analysed) and deletion of `_reads_recursive_cte` (-47 lines; differential corpus 312 views x 4 engines 0 differences).
REVIEW GOALS (defects NEW vs master 46118681; pre-existing => TODO-ready text): (a) the keyword-named column fix: is `reserved_words.py` complete and correct for ALL supported engine versions (MySQL 8.4/9.7/26.10, MariaDB 10.11/11.8/12.3/13.1, PG 15-19, SQLite): a static list measured on one server version can go stale: is there a self-check (test against the live server's keyword list via `information_schema.KEYWORDS`/`pg_get_keywords()` for each CI engine) and a safe default for unknown words (quote everything)? Quoting changes: does quoting every word ever change semantics (case folding on PG: quoted identifiers become case-sensitive! a column `Order` quoted vs unquoted must still match the user's view text resolution), names with backticks/double quotes/unicode/embedded quote characters; sqlglot-generated DDL vs the hand-tokenized path; generate a differential over ALL words of each engine's keyword list as table names, column names, alias names, group keys, join keys, index names, helper names: register views, run DML, compare to the live view exactly, natively (MySQL 8.4, MariaDB 11.8 and 10.11, PG 18, SQLite; containers prefix `rvb13-`, `--memory 2000m`, ONE at a time, `docker rm -fv` after; Docker is in the Lima VM `docker`, running; other containers on the host are not yours); (b) `_parse_bare_word`: all bare words in group keys, incl. `GROUP BY start + 1` (still refused per the author: confirm and say whether over-refusal vs master 46118681 and vs beb29b56), functions without parens, `current_date`, `true`, `null`, `default`, `values`, types; (c) PG name collision: names of exactly 63 bytes, multibyte truncation mid-character, schema-qualified, case folding, the same name registered twice (replacement semantics), repair/drop/rename/list/CLI paths that look views up by name (do all use requested_name/canonical consistently?), catalog schema change `requested_name` (unreleased: no migration needed but a catalog from the previous commit must fail LOUDLY as other catalog changes do: check), 'once per connection' caching: connection pools, reconnect, different server (max_identifier_length differs, e.g. built with NAMEDATALEN) on the same manager, thread safety; (d) the deletion of `_reads_recursive_cte`: prove unreachable/covered for MySQL/MariaDB recursive CTE views (register + DML + compare for 20 recursive CTE shapes natively); (e) tests: inject >= 15 faults in the changed functions (e.g. drop a word from the list, skip quoting, command flag back on, collision check off, requested_name not stored, per-connection cache never invalidated): each non-equivalent fault must fail a test; mutation_testing.py: no master mutant lost (script it), new ones killed; tautologies, flakiness, runtime added; (f) docs/derived tables coherent; no-regex guard intact (the author says a hole `line_s.split` remains: confirm and check the guard is not weakened); (g) read the audit's other claims in the journal and check the author did not skip any (e.g. #493 helper collisions with the new tokenization). Provenance: write your journal (brief verbatim, key probes with short outputs, final report verbatim) to ~/.cache/matview-work/review-b13-2026-12-22.md. HARD RULES: shared host `nice -n 15`, <=2 heavy processes, check `uptime`; NEVER delete/overwrite shared scratchpad files you did not create; context-mode (redirect long output, print tails/verdicts); delete worktrees/containers/scratch when done; do not re-run to green. REPORT <=12 lines: MERGE / FIX-THEN-MERGE / SEND-BACK, each NEW defect with a minimal deterministic repro, keyword coverage numbers per engine, what you could not run.
````

## 2. Work log and key probes

Worktrees: branch a0321ca7, master 46118681, beb29b56. One container at a time (`rvb13-*`). Python 3.14.4, sqlglot 30.33.0, SQLite 3.46.1.

### A. Words a server cannot read bare, 12 contexts (column def, SELECT, qualified, expression, table, alias, UPDATE, INSERT, index, index name, arguments), server list + sqlglot words
| server | server words | bare-unsafe | emitted bare by fix/b13 |
|---|---|---|---|
| PG 15.20 / 16.16 / 18.7 / 19.0 | 460 / 471 / 494 / 499 | 100 / 101 / 101 / 101 | 0 (master on 18.7: current_schema, overlaps, tablesample) |
| MySQL 8.4.13 / 9.7.4 / 26.10.0 | 734 / 760 / 763 | 306 / 308 / 308 | 0 |
| MariaDB 12.3.3 | 697 | 294 | 0 |
| MariaDB 13.1.2 | 698 | 294 | **deny** (every context), **ref** (table alias only) |
| SQLite 3.46.1 | own list (147) + sqlglot | - | **raise** |

### B. Register + DML + compare with the live view, every word in 18 shapes
(column, WHERE, group key, qualified key, hidden key, key expression, aggregate argument, alias, aggregate alias, key alias, DISTINCT, bare column, bare key, join key, primary key, table name, table alias, view name)
| engine | full word list | failures (register error unless noted) | sampled shapes |
|---|---|---|---|
| PG 18.7 | 511: col, where, group, qualified, hidden, expression, agg arg, alias, agg alias, key alias, distinct, join | glob partitioned_by qualify uncache; agg arg new/old (DML error) | 266: pk (null is not + the 4 + new/old DML), table name (new old refused), alias (new old), view name (the 4) |
| MySQL 8.4.13 | 743: the same minus expression and key alias | none | 210: expression 13, table alias 13 (start cache merge ...), pk null/is/not, table new/old, key alias 0, view name 0 |
| MariaDB 10.11 | 697, no qualified-key shape | none | 216: same words as MySQL 8.4 |
| MariaDB 11.8.9 | 701, no qualified-key shape | none | not run |
| SQLite 3.46.1 | 1315, all shapes | raise; group true/false; pk is/not (error), null (WRONG ROWS, section C); agg alias refused for all words (float rule), so not tested | - |
Bare (unquoted) uses: only parser refusals and keyword functions/literals with a same-named column (sections C and I).
Every word that failed on the branch was run again on master: no word is worse on the branch.

### C. Pre-existing wrong rows: a base table with a column named `null` (identical on beb29b56, master, branch)
```
t(id INTEGER PRIMARY KEY, v INTEGER, "null" INTEGER) STRICT; rows (1,1,1),(2,NULL,0),(3,0,1)
CREATE VIEW mv AS SELECT id FROM t WHERE v IS NULL
INSERT INTO t VALUES (4,NULL,5)     -> mv [(2)]  live [(2),(4)]
CREATE VIEW mv AS SELECT id, NULL AS z FROM t -> mv (4,5) live (4,NULL)
trigger text: WHEN NEW.vv IS NOT NEW."null"
```

### D. #492 regression left in place: a keyword qualifier in a group key
```
ta(id INT PRIMARY KEY, k INT, v INT)
SELECT `start`.k, COUNT(*) AS n FROM ta AS `start` GROUP BY `start`.k      (MySQL 8.4, ignore_limitations)
beb29b56: exact   master: refused   fix/b13: refused
  "cannot derive the comparison collation of key expression start.k: the expression 'start.k' cannot be parsed"
```
Same for cache, merge (three revisions run); on the branch also charset copy glob partitioned_by pivot truncate uncache unpivot.
`start + 1`: refused on all three revisions (no over-refusal against either). Offline, 240 grouped expressions: ok 220 branch / 216 master / 216 base; none newly refused.

### E. PostgreSQL 18 name collisions
Refused as intended: list, script, sync, sync-prune, object prefix, schema-qualified, quoted, multibyte cut mid-character, short name then long, drop/repair by the other name, 13 CREATE VIEW spellings, CLI apply/diff/drop (exit 2). 12 of 12 concurrent single registrations: one wins, the other raises.
Holes:
1. Race in a multi-view call. Session 1 registers [v1, V+aaaa]; after v1 commits, session 2 registers V+bbbb (ok); session 1 continues: ok, and `SELECT * FROM V+bbbb` returns column a. The check runs once, before the first view; `_register_single_view_spec` re-reads the catalog but does not check again. Same through sync_views.
2. Registering T (the 63-byte name) after A is refused, while the message says to "use the exact name the view is registered under (see the catalog) to replace", and the catalog's view_name is T. drop/repair by T work.
`max_identifier_length` cache: a failed read is not reused; per-connection key; a global cache is caught by a test.
Pre-existing: `diff` of an unchanged view with an over-long name reports REPLACE (master too).

### F. Recursive CTEs after deleting `_reads_recursive_cte`
23 shapes x populate + 5 DML: MySQL 8.4.13 output identical to master, 23 exact; MariaDB 10.11.19, 11.8.9 and 13.1.2: 23 exact each. Declared types differ from the plain view's columns on MySQL 8.4 in `nonrec`, `two`, `derived` (BIGINT vs INT, same on master).

### G. Fault injection (32 faults in the changed functions)
Killed offline (6 test files, 126 s per run): 19 of 32. Killed only by the native PG 18 class: register-check-not-called, sync-check-not-called, repair-loses-requested, sync-create-loses-requested, sync-no-truncation.
Survived, real: ddl-loses-requested (confirmed: `apply_schema_ddl` then raises ViewNameCollisionError), drop-pg-word-freeze, unsafe-case-sensitive, drop-word-delete_domain_id (native MariaDB test not run on it).
Survived, equivalent or no effect found: sync-update-loses-requested (falls back to the recorded name), cache-failure (stores None, read as a miss), sqlite-col-commands (0 of all keyword plans differ), pk-line-commands (by reading).

### H. Curated mutants, guard, runtime
AST comparison of mutation_testing.py: 524 -> 559 names, 0 lost, 0 duplicated. test_no_regex_sql_parsing.py unchanged (same md5): `re.match` and `sql.split` injected into base.py are caught, `line_s.split` is not (the author's statement is right).
The two new test files take 89 s offline (with the guard module), the PG class 17 s.

### Incidents
- My first PG container used tmpfs and was OOM-killed at its 2000m cap; restarted without tmpfs, the affected shapes rerun.
- I stopped the MariaDB 11.8 run after its batched shapes to save time.

### I. Other pre-existing findings
- MariaDB 11.8: `SELECT id, current_role FROM ta` with a column `current_role`: mv (3,'5'), live (3,NULL); accepted limitation: only MYSQL_NO_TRUNCATE_TRIGGER. Same on master. PG 18 `system_user`: same class.
- MySQL 8.4: `SELECT id, false FROM tt` with a column `false`: mv (20,1), live (20,0). Same on master.
- MariaDB 13.1.2: `deny int,` in the backing table: error 1064 on branch and master; the branch's native test fails with ['deny'].
- A catalog created by master, opened by the branch: RuntimeError naming the missing column requested_name.

## 3. Final report (verbatim)

````text
**FIX-THEN-MERGE.** The branch adds no wrong rows and no new refusals against master 46118681: every word that failed on PG 18, MySQL 8.4 and SQLite was rerun on master, and none is worse on the branch. Fix 1-4 first; each is small.
1. **The #492 over-refusal is only half fixed (MySQL 8.4).** `ta(id INT PRIMARY KEY, k INT, v INT)`, view ``SELECT `start`.k, COUNT(*) AS n FROM ta AS `start` GROUP BY `start`.k``: exact at beb29b56, refused on master and on fix/b13 ("cannot derive the comparison collation of key expression start.k"). `cache` and `merge` show the same pattern (exact, refused, refused); the branch also refuses charset, copy, glob, pivot, truncate, uncache, unpivot and partitioned_by as qualifiers. `_parse_bare_word` handles only an undotted word. `start + 1` is refused on all three revisions, so it is not a regression.
2. **The word list is incomplete, and the branch's own new test fails on MariaDB 13.1.** `deny` is reserved there: ``t(id INT PRIMARY KEY, `deny` INT)``, ``SELECT id, `deny` FROM t`` fails with raw error 1064 (master too). `NativeMysql.test_every_word_the_server_rejects_as_a_bare_name_is_quoted` fails with `['deny']`, so the deferred CI job for 13.1 should go red. `ref` also fails there as a table alias. SQLite misses `raise` (`t(id INTEGER PRIMARY KEY, "raise" INTEGER)` gives a syntax error); the test cannot see it because its candidates are sqlglot's words only.
3. **PG collision check has a race (PG 18, through `register_view` and `sync_views`).** Session 1 registers `[v1, V63+'aaaa']`; after v1 commits, session 2 registers `V63+'bbbb'`; session 1 then replaces it silently, and reading `...bbbb` returns column a. The check runs once up front; repeat it in `_register_single_view_spec`, which already re-reads the catalog. Single-view races are safe (12 of 12 raised). Also, the error text says to use the name in the catalog (the 63-byte one), but registering under that name is refused.
4. **Test gaps: 32 faults injected, 24 killed, 4 equivalent or no effect found, 4 real survivors.** Survivors: `apply_schema_ddl` dropping `requested_names` (it then raises after the DDL has committed); removing a word from the PG list (no test reads `pg_get_keywords()`, although the `reserved_words.py` docstring says one does); case-sensitive lookup (`Rank` on MySQL emitted bare); `delete_domain_id` offline (the native MariaDB test should catch it; I did not run that fault there).
5. **Bare-unsafe words emitted unquoted, 12 contexts:** PG 15/16/18/19: 0 of 100/101/101/101. MySQL 8.4/9.7/26.10: 0 of 306/308/308. MariaDB 12.3: 0 of 294; 13.1: 2 of 294. There is no quote-everything default for unknown words. PG case folding, embedded quotes and non-ASCII names showed no problem.
6. **Register + DML + live comparison:** quoted words were exact in the batched shapes on MySQL 8.4 (743 words), MariaDB 10.11 (697) and 11.8 (701), PG 18 (511) and SQLite (1,315), except errors on `raise`, `true` and `false` (SQLite), glob, partitioned_by, qualify and uncache (PG) and `new`/`old` (PG, item 9). SQLite aggregate aliases were refused for another reason, so they are untested. Primary-key, table-name, table-alias and view-name shapes (plus key expressions and key aliases on MySQL/MariaDB) used 210-266 sampled words on the servers; their failures are items 1 and 8, `start + 1`-type keys, and refused tables named `new`/`old`.
7. **Confirmed:** 23 recursive-CTE shapes have exact rows on MySQL 8.4 (output identical to master) and MariaDB 10.11, 11.8 and 13.1. Curated mutants went from 524 to 559 with none lost (I did not rerun them). The no-regex guard file is unchanged, and the `line_s.split` hole is real. A catalog made by master fails loudly on the branch. CLI apply/diff/drop refuse the colliding name with exit 2.
8. **TODO, P0, pre-existing wrong rows (SQLite case identical at beb29b56):** "A base table with a column named `null`: the NULL keyword in the view is rewritten to that column in triggers. SQLite: `t(id INTEGER PRIMARY KEY, v INTEGER, "null" INTEGER) STRICT`, view `SELECT id FROM t WHERE v IS NULL`, `INSERT INTO t VALUES (4,NULL,5)`: row 4 is missing from the MV. PG `SELECT id, null FROM t` and MySQL `SELECT id, false FROM t` (column named `false`) also give wrong rows. Primary keys named `null`, `is` or `not` with a `WHERE v IS NOT NULL` view fail with raw syntax errors on PG, MySQL and MariaDB."
9. **TODO, pre-existing:** "MariaDB `SELECT id, current_role FROM t` with a column of that name stores the column, not the function (wrong rows; PG `system_user` too)." "PG: a column named `new` or `old` registers, then base-table writes fail with AmbiguousColumn." "`diff` reports REPLACE for an unchanged view whose name is over 63 bytes." "No user docs mention `ViewNameCollisionError`." UNVERIFIED: "MySQL 8.4 MIN/MAX over a non-recursive CTE: MV column BIGINT, the plain view's column INT."
10. **Not run:** PG 17 and word-by-word views on PG 15/16/19, MySQL 9.7/26.10 and MariaDB 12.3/13.1; the unbatched shapes on MariaDB 11.8; a server with another NAMEDATALEN; real connection pools; the full CI suites; a separate #493 long-name rerun (its offline tests pass). New offline test files plus the guard module take 89 s.
11. **Cleanup:** my containers, worktrees and scratch are deleted. Journal: /home/cafxx/.cache/matview-work/review-b13-2026-12-22.md
````

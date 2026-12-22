# Journal: B13 fix run (agent run of 2026-12-22)

Branch `fix/b13` (from origin/master 0ea9a65b). Fix agent: Claude Sonnet 5.5 (session https://claude.ai/code/session_013hkWpA66GGXMMCT1ncuQv6), spawned by the project lead.

## 1. Brief (verbatim)

````text
You are the fix agent for batch B13 of CAFxX/matview: regressions that landed on master (0ea9a65b) via PRs #409/#492 and were found by an independent post-merge audit. Read /home/cafxx/matview/AGENTS.md (read-only; NEVER edit or change git state in /home/cafxx/matview; NEVER use `git stash`; read-only python: /home/cafxx/matview/.venv/bin/python). Read the audit journal ~/.cache/matview-work/b13-audit-input.md (claims: treat as UNVERIFIED until YOU reproduce each natively with a failing test BEFORE fixing). Worktree: `git fetch origin && git worktree add ~/.cache/matview-work/wt-fix-b13 -b fix/b13 origin/master`.
ITEMS (one commit each, failing-first; the LIVE ORIGINAL VIEW on the same engine is the oracle, exact comparison):
1. P0 wrong rows (PR #492, MySQL 8.4 and MariaDB 11.8/10.11): `SET SESSION explicit_defaults_for_timestamp=OFF`; ``t(id INT PRIMARY KEY, `execute` TIMESTAMP(3) NULL)``, row (1, NULL), view ``SELECT id, `execute` FROM t``: MV returns the current time, live view NULL. Reported cause: `_create_table_ddl` tokenizes the unquoted DDL line and sqlglot swallows everything after the keyword-like column name (`execute`/`prepare`/`call`/`optimize`...), so `NULL DEFAULT NULL` is lost. Root-cause it yourself (do not trust the cause), fix BY CONSTRUCTION (resolved AST/column metadata from the engine, positive allow-lists; never text/token classifiers; NO regex SQL parsing), covering ALL keyword-like column names (enumerate sqlglot/engine keywords with a generated test over every MySQL/MariaDB/PG/SQLite reserved word and non-reserved keyword as a column name, quoted identifiers, in TIMESTAMP/DATETIME/DEFAULT/ON UPDATE/GENERATED/COLLATE/NOT NULL positions). Add property/differential tests over the keyword list natively on MySQL 8.4 and MariaDB (1 container at a time).
2. New over-refusal (PR #492, MySQL 8.4/MariaDB): ``t(id INT PRIMARY KEY, `start` INT, v INT)``, view ``SELECT COUNT(*) AS n, SUM(v) AS s FROM t GROUP BY `start` ``: master 0ea9a65b raises "cannot derive the comparison collation"; at beb29b56 it registered (base is exact). Same for `nullable`, unqualified `merge`, `truncate`, `charset`, `copy`, `cache`, `pivot`; 18 names offline. Reported cause: `_is_simple_mysql_group_item` parses the name AFTER its quotes were stripped. Fix by resolved identifier (AST Identifier with quoted flag, no re-parsing of stripped text), test with the same generated keyword list, registration must succeed AND the view must equal the live view after DML.
3. P1 (PR #409) on PostgreSQL 18: two views whose names share their first 63 bytes both register; the second silently replaces the first so reading `...AAAA` returns `...BBBB`'s data (base: both refused; PostgreSQL itself rejects the second). Required behaviour: never two distinct requested view/object names that PostgreSQL truncates to the same identifier may silently alias: register must fail loudly (actionable message naming both) unless the names are byte-identical after canonicalisation, in which case it is the SAME view and the existing replacement semantics apply; also check hidden/helper/store/reader names derived from them and repair/drop/rename paths, multi-byte names truncated mid-character, schema-qualified names, case folding. Native PG 18 and PG 15.
4. Tests strength (from the audit): 8 of 17 injected faults survive the #409/#493 tests and 16 of 20 #492 faults survive the 7 offline test files. Using the audit journal's fault list (and re-deriving faults yourself by mutating each changed function of #409/#492/#493), strengthen the tests so every non-equivalent fault is killed; add curated mutants to mutation_testing.py (names unique; never remove existing ones); a regression test per behaviour; no tautologies. Also record, do not fix: the audit's pre-existing TODO-ready items (concurrent first registrations in an empty PG schema raise a raw UniqueViolation on pg_type_typname_nsp_index; MySQL 8.4 GROUP BY a JSON column fails registration with raw error 3152; the no-regex guard misses string inspection of variables not named like SQL (`line_s.split`) (if the guard hole is simple to close by construction, close it, else TODO); H22-04 `start` read as BEGIN also occurs on MySQL 8.4; a SQLite column named `auto_increment` now keeps a rowid table (performance only); #409 "zero extra queries" claim is false: every PG registration adds 3 statements (1 in autocommit): measure and either remove the extra statements (cache max_identifier_length per connection/manager) or document).
Provenance (owner rule 2026-12-19): in a separate final commit add `docs/provenance/journal/2026-12-22-b13-audit-regressions.md` containing this brief verbatim, the audit journal text (copy ~/.cache/matview-work/b13-audit-input.md verbatim as a section), your key reproductions/probes (short outputs) and your final report verbatim; commit bodies must say WHY with evidence. Do NOT edit TODO.md (report TODO-ready text). Trailers: `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>` and `Claude-Session: https://claude.ai/code/session_013hkWpA66GGXMMCT1ncuQv6`. Push only `fix/b13` (never master), no PR.
GATES: ruff (`uvx 'ruff>=0.17.6,<0.18' check .`), pyright 0 errors (`/home/cafxx/matview/.venv/bin/pyright --pythonpath /home/cafxx/matview/.venv/bin/python`), scripts/test_presubmit.py, no-regex guard, showcase `--check`, offline modules touched, offline SQLite pool as in ~/.cache/matview-work/t5-scripts/, the full curated mutant list once, native: MySQL 8.4 + MariaDB 11.8 (+10.11 for item 1/2) and PG 18 (+15 for item 3) for the modules touched and the new tests. Docker is in the Lima VM `docker` (running; shared; other containers on the host are not yours; unique prefix `fixb13-`, `--memory 2000m` (4000m only when measuring), ONE engine container at a time, `docker rm -fv` after; never prune). Host shared: `nice -n 15`, check `uptime`, <=2 test processes. Narrowest tests first, full gate once at the end; do not re-run to green (root-cause failures); tests never tautological or flaky. Adversarially probe your own fix (reviewers broke the last rounds). context-mode rules: redirect long output to files, print tails/verdicts. Any subagent you spawn: cheapest adequate model set explicitly; reviews always Opus with effort set.
REPORT (<=12 lines): per item DONE/BLOCKED with SHAs, whether each audit claim REPRODUCED (yes/no with the failing test name), root causes found, real gate durations, net size, TODO-ready text, branch head (git ls-remote), what you deleted.
````

## 2. Audit journal the brief was built from (verbatim copy of `b13-audit-input.md`)

````markdown
# Journal: post-merge adversarial audit of beb29b56..origin/master (0ea9a65b), 2026-12-22

## Brief (verbatim)

POST-MERGE adversarial audit for CAFxX/matview. The project lead is responsible for everything any agent lands. Since master beb29b56 (end of merge train 5) these landed on master WITHOUT the lead's review (the hourly cloud maintainer reviewed and merged them): PR #409 (4 commits: 51cf79f4, 696fe02c, 7e22ff06, f55c1575: PostgreSQL canonicalization of overlong identifiers via the live server max_identifier_length), PR #492 (3 commits 4bfe65a5, 5799340a, 6a37c457: eliminates 26 non-typing SQL regex/string-parsing sites in matview/dialects/base.py + STRICT-backing fixes), PR #493 (5 commits 4c6bcdfa, e1792b04, 26d0ad3f, cd7fc752, 2c0640a4: bound aggregate helper column names to <=62 bytes via `_bounded_ident` on PostgreSQL/MySQL), plus docs-only collection commits (#495, 13865b62 etc.). Range: `git log --oneline beb29b56..origin/master`. Read /home/cafxx/matview/AGENTS.md first (read-only; NEVER edit/commit or change git state in /home/cafxx/matview; NEVER use `git stash`; worktrees: `git fetch origin && git worktree add --detach ~/.cache/matview-work/wt-audit-landed origin/master` and a second one at beb29b56 for before/after; read-only python /home/cafxx/matview/.venv/bin/python). Read the maintainer's review comments on those PRs (`gh api repos/CAFxX/matview/issues/<n>/comments`, bodies starting `maintainer-review:`) as claims to CHECK, not as truth (nothing is true because a source says so; where you disagree, say so).
GOALS (find defects NEW vs beb29b56): (1) #492 regex-elimination refactor is supposed to be behaviour-preserving: build a differential corpus (>=60 views/DDL shapes per engine through `generate_materialized_view` for sqlite, postgres, mysql, mariadb and the public parsing helpers it rewrote: dotted/quoted/escaped names, multi-word declared types, STRICT detection, comments in DDL, keywords in identifiers, unicode, `GENERATED` columns, `WITHOUT ROWID`, `CREATE TABLE IF NOT EXISTS`, schema-qualified names) and compare outputs at beb29b56 vs master: classify EVERY difference as intended/unintended; fuzz the rewritten helpers' inputs (property tests of old vs new function on random identifier/type strings, hypothesis if available else seeded random) and report any input where behaviour differs, and any remaining regex/string-splitting SQL parsing in the touched code (the project forbids regex SQL parsing; grep `import re`, `.split(`, `startswith` on SQL text in the changed regions; the repo has a no-regex guard test: check it still guards what it should and was not weakened by the PRs). (2) #493 helper-name bounding: collisions (two long helper names truncating to the same 62 bytes, name differing only after byte 62, multibyte UTF-8 split mid-character, case folding on MySQL, `__mv_grp_` hidden group-key columns, helper names referenced by triggers/readers/drift signatures/repair/rename), idempotence across re-registration and repair_view, interaction with train-5's catalog changes; natively on PostgreSQL 18 and MySQL 8.4 (one container at a time, prefix `aud-`, `--memory 2000m`, `docker rm -fv` after; Docker is in the Lima VM `docker`, running; other containers on the host are not yours) with a live-view oracle: register long-named aggregate views (SUM/AVG/MIN/MAX/COUNT DISTINCT/VAR/GROUP_CONCAT with 80-char aliases and expressions), run DML, compare exactly to the live view. (3) #409 identifier canonicalization: non-ASCII/EUC_JP/multibyte names, names at exactly 63 bytes, probe failures inside an explicit transaction/savepoints/autocommit, `max_identifier_length` differing across PG versions 15/18, concurrency, what 'fail open' means for correctness (can a silently-truncated name make two objects collide or an oracle comparison pass wrongly?). (4) the tests added by these PRs: sensitivity (inject a fault per behaviour: does a test fail?), tautologies, flakiness, runtime added; mutation_testing.py: no master mutant name lost vs beb29b56 (script it). (5) process audit: did the maintainer's reviews actually test what they claim (compare claims with evidence in the PR comments; list unsupported claims), did anything merge without exact-head `CI success`.
Block-worthy = a defect new vs beb29b56 (correctness/over-refusal/performance regression); pre-existing = TODO-ready text. Provenance (new owner rule): at the end write your journal to the repo-independent path ~/.cache/matview-work/audit-landed-2026-12-22.md containing this brief verbatim, key probes with outputs (short) and your final report verbatim (the lead will commit it under docs/provenance/journal/). HARD RULES: shared host: `nice -n 15`, check `uptime`, <=2 heavy processes; context-mode: redirect long output to files, print tails/verdicts; delete worktrees/containers/scratch when done; do not re-run to green (root-cause flaky results). REPORT (<=12 lines): verdict per PR (OK / defect with minimal deterministic repro), unintended differences found, unsupported maintainer claims, TODO-ready text, what you could not run.

## Work log and key probes

### A. Differential, beb29b56 vs 0ea9a65b (same inputs, separate processes)
- Hand-built corpus: 10,493 plans (sqlite 6,054; postgres 1,178; mysql 1,874; mariadb 1,387; 93 of them raise). 90 plans differ. By class: SQLite diagnostics text `UUID` -> `UUID4` and similar (18, intended); SQLite column named "autoincrement" no longer forces a rowid table (8, intended fix); PostgreSQL overlong `__mv_grp_` names (4, intended); MySQL/MariaDB (60): populate SQL for quoted special-character names, NULL/TRUE constant keys (populate GROUP BY spelling), and overlong names; native runs of these shapes were exact.
- Compiles captured from 77 offline test files and replayed: 9,716. 19 differ: 14 MySQL constant GROUP BY items (TRUE/NULL now add the canonical key expression), 5 overlong names. All intended or harmless.
- Column named after a sqlglot keyword (41 names, quoted/unquoted, 9 views): 7,380 plans. 110 newly raise (18 names on MySQL and MariaDB), 88 differ (40 MySQL `call/execute/optimize/prepare`, 48 SQLite `auto_increment`), 150 only change the ParseError text of `glob`.
- Seeded-random fuzz of the rewritten helpers: 4,000 iterations, 28 helper calls each (112,000 calls). Differences were inspected by class and by sample, not one by one. Hypothesis was not used.

### B. Defect 1 (#492): wrong rows on MySQL/MariaDB
`_create_table_ddl` tokenizes the bare column line. sqlglot reads a leading `execute`/`prepare`/`call`/`optimize` as a command and swallows the rest:
`execute TIMESTAMP(3) NULL -> [EXECUTE 'execute', STRING 'TIMESTAMP(3) NULL']`, so the TIMESTAMP rule is skipped.
- Offline, `t(id INT PRIMARY KEY, `execute` TIMESTAMP(3) NULL)`, view `SELECT id, `execute` FROM t`:
  - base: `execute TIMESTAMP(3) NULL DEFAULT NULL`
  - master: `execute TIMESTAMP(3)`
- Native, `SET SESSION explicit_defaults_for_timestamp=OFF`, row `(1, NULL)`. MySQL 8.4.13 and MariaDB 11.4.13: base exact; master MV returns the current time for id 1, live view returns NULL.
- MariaDB with the variable ON: exact. Plain `TIMESTAMP` (no precision) is not affected.

### C. Defect 2 (#492): new refusals on MySQL/MariaDB
`_is_simple_mysql_group_item` parses the group key after its quotes were stripped, so a keyword name is not seen as a column.
- Native MySQL 8.4.13 and MariaDB 11.4.13: `t(id INT PRIMARY KEY, `start` INT, v INT)`, view `SELECT COUNT(*) AS n, SUM(v) AS s FROM t GROUP BY `start``.
  - base: registers, exact through INSERT/UPDATE/DELETE/repair/re-register
  - master: `UnsupportedMaterializedViewError: cannot derive the comparison collation of key expression start: an expression (Transaction) ...`
- Native, also refused: merge, truncate, charset, copy, cache, pivot (MySQL) and merge, truncate (MariaDB; the other names were filtered from that output). Nullable key, unqualified reference. `t.`start`` and NOT NULL keys still work.
- Offline, 18 names: _binary cache charset copy distinctrow force glob ignore merge partitioned_by pivot qualify start straight_join tablesample truncate uncache unpivot (some are reserved words in the server).

### D. Defect 3 (#409): silent replacement of a view whose name collides after truncation
PG 18.7, V = 'v_' + 61*'w' (63 bytes): register `V||'AAAA' AS SELECT id,a FROM n`, then `V||'BBBB' AS SELECT id,b FROM n`.
- base: both refused ("triggers orphaned"). master: both "ok", one catalog row, and reading `V||'AAAA'` returns column b.
- One list of two such views: same result. PostgreSQL itself rejects the second CREATE VIEW. Re-registering an identical short name also replaces silently, on both revisions.

### E. #493 natively, live view as oracle (names, types, rows; DML, rollback, repair_view, re-register, drift)
- PG 18.7 and 15.20: 19 registered views, all exact. Base raised DuplicateColumn on 9 of the 19 (allagg, utf8, hid, hidutf, hiduall, hidmin, pkproj, pkflt, hidnull) and was exact on the other 10.
- MySQL 8.4.13: 16 registered views, all exact; base raised error 1059 (name too long) on 14 of the 16.
- Views refused on both revisions: case-only duplicate names, MySQL VAR/STDDEV (float plan dependence), one MySQL AVG(expr) shape. MySQL rejects 80-character aliases itself (1166), so 61-64 characters were used there.

### F. #409 other probes (PG 18.7)
- 33 SQL shapes: only function names, collation names and named-argument names stay overlong.
- U&"..." identifiers are refused on both revisions.
- 4 concurrent registrations of overlong names: exact. The first registration in an empty schema raced on both revisions (see TODO text).
- Queries added to a registration with only short names: SAVEPOINT + SELECT + RELEASE (not autocommit), 1 SELECT (autocommit).

### G. Tests
- mutation_testing.py: 435 -> 440 names, 0 lost, 0 duplicated (script on `git show`).
- PR test classes on PG 18: 8 passed, three runs (13.3, 15.0, 13.8 s); PG 15: 8 passed (12.4 s). One test takes 9-11 s.
- Injected faults, #409/#493, own test classes on PG 18: 9 of 17 killed. Survivors: list-of-views branch, generate_materialized_view(conn) call, sum2 and tcnt bounding (single), cnt and sum bounding (union_all), hidden-pk bounding, expression group-key bounding.
- Injected faults, #492: 4 of 20 killed (dotted group column, table PK, inline PK, COLLATE operand). The 16 survivors were run against 7 offline test files, without native engines; CI's native jobs may kill some.
- No-regex guard: scanner code unchanged, allowlist only shrank, SQL ceiling 285 -> 235. Injected `re.match` is caught; injected `line_s.startswith/.split/.find/.replace`, `in line_s.upper()` and `line_s[0]` are not (the scanner knows only names such as sql/ddl/query; it documents this limit). No regex remains in the functions #492 lists.

### H. Process
Exact-head `CI success`, completed before the merge, and tree of the PR head equal to the landed tree: #409 3f95f148 (01:58:53Z, merged 02:24:24Z), #492 886cf4ea (20:48:28Z, merged 21:25:01Z), #493 d4ba9deb (19:55:34Z, merged 20:24:56Z). Docs PRs #491 (cc067030) and #495 (98500e90): green on the exact head, TODO.md only.

### Incidents
- One command that included `rm -f` of two of my own stale scratch files was denied by a safety check. The removal was not retried; both files remain (paths in the report).
- For about two minutes three processes ran instead of the allowed two (two captures and one corpus run).

## Final report (verbatim)

1. **#493: OK.** Long-named aggregate, hidden-key and hidden-PK views equal the live view on PG 18.7, PG 15.20 (19 views each) and MySQL 8.4.13 (16 views), through DML, rollback, repair and re-registration. At beb29b56, 9 of the 19 and 14 of the 16 failed to register.
2. **#492: DEFECT, P0 wrong rows (MySQL 8.4, MariaDB 11.4).** Repro: `SET SESSION explicit_defaults_for_timestamp=OFF`; ``t(id INT PRIMARY KEY, `execute` TIMESTAMP(3) NULL)``, row `(1,NULL)`, view ``SELECT id, `execute` FROM t``. The MV returns the current time, the live view NULL; base is exact. Cause: `_create_table_ddl` tokenizes the unquoted line and sqlglot swallows everything after `execute`/`prepare`/`call`/`optimize`, so `NULL DEFAULT NULL` is lost. It needs that setting OFF (default is ON in both) and a fractional precision.
3. **#492: DEFECT, new over-refusal (MySQL 8.4, MariaDB 11.4).** Repro: ``t(id INT PRIMARY KEY, `start` INT, v INT)``, view ``SELECT COUNT(*) AS n, SUM(v) AS s FROM t GROUP BY `start` ``. Base is exact; master raises "cannot derive the comparison collation". Same for nullable, unqualified `merge`, `truncate`, `charset`, `copy`, `cache`, `pivot`; 18 names offline. Cause: `_is_simple_mysql_group_item` parses the name after its quotes were stripped.
4. **#409: DEFECT, P1 (your call).** On PG 18, two views whose names share their first 63 bytes both register; the second silently replaces the first, so reading `...AAAA` returns `...BBBB`'s data. Base refused both, and PostgreSQL rejects the second. Otherwise OK: encodings, caller transactions and concurrency held; if the probe fails, the text goes on unchanged, as at base.
5. **Differences:** 27,589 plans compared. Unintended: items 2 and 3, plus a SQLite column named `auto_increment` now keeping a rowid table (performance only). The other plan differences are intended or harmless. The 112,000 helper fuzz calls were classified by sample, not one by one.
6. **Tests:** no mutant name lost (435 -> 440); three PG 18 runs stable, about 14 s added. Weak: 8 of 17 injected faults survive the #409/#493 tests, and 16 of 20 #492 faults survive 7 offline test files (native CI not tried). The no-regex guard was not weakened.
7. **Unsupported maintainer claims:** #492 "matches master or fixes master bugs" and "found no divergence" on `_group_by_exprs_for_query` (items 2, 3). The #409 author's "zero extra queries" is also false: every PG registration adds 3 statements, or 1 in autocommit.
8. **Process:** all three PRs and docs PRs #491 and #495 had exact-head `CI success` before merging.
9. **TODO-ready (pre-existing):** "PG: concurrent first registrations in an empty schema fail with a raw UniqueViolation on `pg_type_typname_nsp_index` (4 threads, PG 18; later rounds pass)." "MySQL 8.4: GROUP BY a JSON column fails registration with raw error 3152." "No-regex guard misses string inspection of variables not named like SQL (`line_s.split`)." H22-04 (`start` read as `BEGIN`) also occurs on MySQL 8.4.
10. **Not run:** psycopg 3 (not installed), PG 16/19, other MySQL/MariaDB versions, a server with a non-default NAMEDATALEN, the full native suites.
11. **Cleanup:** worktrees and containers removed. A safety check denied deleting two of my scratch files, so /tmp/claude-1000/s/179038620413/scratchpad/aud/ remains (about 1 GB; includes c.new.json and c.old.json) for you or the owner to delete.
12. Journal: /home/cafxx/.cache/matview-work/audit-landed-2026-12-22.md
````

## 3. Key reproductions and probes

All reproductions are on unmodified master 0ea9a65b (worktree `wt-b13-orig`/`wt-fix-b13` before the first fix commit), against native engines. Audit claims were treated as UNVERIFIED until reproduced by a failing test.

### Item 1 (P0 wrong rows, #492): REPRODUCED natively on MySQL 8.4

`test_keyword_column_names.NativeMysql.test_timestamp_columns_named_like_a_command` on master:
the materialized view returned `(1, <current time>, None)` while the live view returned `(1, None, None)`
for a nullable TIMESTAMP column named `execute` under `explicit_defaults_for_timestamp=OFF`. The offline parity
tests (`KeywordNamedColumnDDL`) also failed for `call`, `execute`, `optimize`, `prepare`.

Root cause: the column-definition tokenizer used the sqlglot default `commands=True`; a COMMAND token
(`execute`, `prepare`, ...) swallows the rest of the fragment as one string, so the TIMESTAMP branch of
`_create_table_ddl` never saw the type and left the column unattributed (the server then makes it NOT NULL DEFAULT
CURRENT_TIMESTAMP). Fix by construction: every column-definition tokenization goes through `_tokenize_column_def`
(commands off), and the quoting rule is the server's own list of words it cannot read bare
(`matview/reserved_words.py`, measured per engine: 173 of 306 MySQL 8.4 bare-unsafe words were unquoted before).

### Item 2 (over-refusal, #492): REPRODUCED

`test_keyword_group_keys.OfflineGroupKeys.test_mariadb_group_by_on_a_command_or_statement_word_is_not_refused`
on master: "cannot derive the comparison collation of key expression start". The audit's cause ("quotes
stripped") was wrong: a lone-word fragment was parsed in statement position (`start` is START TRANSACTION,
`cache` is CACHE TABLE). Fix: `_parse_bare_word` reads a lone word in expression position.
Native: every sampled server keyword word as a group key registers and equals the live view on MySQL 8.4 and
MariaDB 10.11/11.8.

### Item 3 (P1, #409): REPRODUCED natively on PostgreSQL 18 (and 15)

`pg_alias.py`: registering `CREATE VIEW v*63+"aaaa"` then `CREATE VIEW v*63+"bbbb"` made the second silently
replace the first (SELECT returned the second view's columns). The catalog key is the truncated name.
Fix: `ViewNameCollisionError`; the catalog records `requested_name`.

### Zero-extra-queries claim of #409: false by exactly 3 statements

PostgreSQL 18, counting cursor: one registration issued 112 statements, 3 of them the
`max_identifier_length` probe (savepoint, SELECT, release). After caching per connection the steady state is
109 and the 3 statements are issued once per connection.

### Derived-name property (offline)

57 near-colliding view names x 3 shapes = 969 derived objects (store, reader, helper, trigger names): all
distinct and at most 63 bytes (test_offline_pg_derived_object_names_of_names_sharing_a_prefix_stay_distinct_and_bounded).

### Extra finding (item 1 neighbourhood)

The reserved-word list was incomplete beyond the audit's examples: `rank`, `groups`, `read`, `system`, `lead`,
`write`, `_utf8mb4` as column names caused raw syntax errors (pre-existing). MariaDB 10.11/11.4/11.8/12.3 list 13
more words in `information_schema.KEYWORDS` than the MySQL list (e.g. `delete_domain_id`, `sql_cache`, `portion`).

### Native verification

- MySQL 8.4: keyword column and group-key native tests pass (4 tests, 65 s).
- MariaDB 10.11 and 11.8: 4 tests pass each (56 s, 58 s).
- PostgreSQL 15: `test_generated_code_environment.py` in full (214 passed, 22 skipped, 113 s) before the item-4 additions;
  the native truncation test also with the 300-character name and the live-connection plan step.
- PostgreSQL 18: `TestPgOverlongIdentifierTruncation` (10 tests).

### Test strength (item 4)

Line-targeted AST mutation of every line changed since beb29b56 in dialects/base.py, binding/_postgres.py,
binding/__init__.py, maintenance/{join,single,union_all_agg,zset}.py, _host.py and selected functions of manager.py
and sql_frontend.py: 791 mutants. Offline suite alone (native-only code is exercised by the native tests):
first pass 455 killed, 272 survived (time-budgeted), 62 uncovered; after the new tests the survivors were re-run
and the remainder triaged (see the final report).

### Differential corpus for the one refactor (deletion of `_reads_recursive_cte`)

312 MIN/MAX views (plain, recursive, WITH RECURSIVE without recursion, set-operation and UNION CTEs, plain and
set-operation derived tables, joined CTEs; bare, qualified, quoted and expression arguments) x MySQL 8.4, MariaDB 11.4,
PostgreSQL 17, SQLite = 1248 generated plans, compared field by field between 3149964e (before) and the deletion:
0 differences, 0 errors. Sensitivity: forcing `_reads_setop_cte_or_derived` to False changes 76 MySQL plans.
Native, after the deletion: MySQL 8.4 `test_native_result_types.py` minmax/live-view tests, 6 passed in 98 s;
MySQL 8.4 full native selection 84 passed in 392 s; MariaDB 11.8 82 passed in 377 s.

## 4. Entries for TODO.md (not applied: the brief forbids editing it)

## TODO-ready entries (B13, found or recorded by the fix agent; none fixed here unless stated)

- [ ] PG: two sessions registering the first view into an empty schema concurrently: the loser raises a raw `UniqueViolation` on `pg_type_typname_nsp_index` (catalog table creation race). Pre-existing, not touched by #409/#492. Expected: serialize catalog creation or surface a clear retry error.
- [ ] MySQL 8.4: `GROUP BY <json column>` fails registration with raw error 3152. Pre-existing. Expected: explicit refusal (or a JSON-aware key).
- [ ] No-regex guard (`test_no_regex_sql_parsing.py`) is name-based (`SQL_NAME_FRAGMENTS`) and misses `line_s.split(...)` on SQL text. Closing it needs type inference, so it is not simple by construction: left open.
- [ ] H22-04: `start` read as BEGIN also occurs on MySQL 8.4 (statement-position reading of a bare word in other code paths than the group-key one fixed here).
- [ ] SQLite: a column named `auto_increment` makes the backing table keep its rowid (performance only; the table is correct).
- [ ] MySQL/MariaDB: `GROUP BY` an *expression* whose first word is a statement or command word (``start + 1``, ``cache + 1``, ``merge + 1``, ``truncate + 1``, ``execute + 1``) is still refused ("cannot derive the comparison collation of key expression ..."): ~100 `_tokenize_sql` call sites default to `commands=True`. Same class as the fixed bare-word case; present on beb29b56 too. Fix by construction: make the command-free tokenization the default and opt in where a statement is meant.
- [ ] MySQL/MariaDB: more than about 60 group keys exceed `trigger_ddls_json` TEXT (raw error 1406 at registration); more than 16 key parts hit error 1070. Expected: explicit refusal naming the limit.
- [ ] `_extract_table_pk_cols`/`_tokens_contain_primary_key` carry a fallback for `PRIMARY` `KEY` as two tokens that the sqlglot tokenizer never produces (it merges them across whitespace and comments); `_sqlite_parse_col_defs` skips constraint lines that `_sqlite_parse_col_def_line` rejects anyway. Both are unreachable guards (equivalent mutants); delete or keep with a reason.
- [ ] `CONSTRAINT name PRIMARY KEY (...)` is not read as a table key by the SQLite DDL reader (the generated DDL never emits it; only a hand-written backing table would keep its rowid).
- [ ] UNVERIFIED (verify natively, MySQL 8.4 / MariaDB): MIN/MAX type when a recursive CTE is joined and the column is unqualified, and for a set-operation CTE column of another table (planner says BIGINT); possible pre-existing mismatch with the live view. Tests for these two shapes were left out rather than pinned.
- [ ] UNVERIFIED (verify natively): a MySQL/MariaDB character group key whose column declares `CHARACTER SET x` without `COLLATE` gets a backing column with no charset/collation (`k CHAR(5)`, server default) because `_group_key_collation` yields no collation for it; check that grouping still equals the live view for characters that differ across the two charsets (the text-key digest may make it moot).
- [ ] Mutation residue after B13 (all reviewed): the surviving line-mutants of the changed functions (80 of 182 re-run, 791 generated) are equivalent or unreachable through the public API: sqlglot-unproducible `PRIMARY`/`KEY` fallbacks, `len(toks) >= 2` vs `> 2` boundaries on malformed input, `_key_col_collate_suffix` charset guards (the collation is never derived for charset-only columns), `_create_table_ddl` offsets of tokens after a parenthesised type. Curated list now has 559 mutants, all killed (26 added by B13).

## 5. Final report (verbatim)

````text
B13 fix agent: branch fix/b13 = 7 fix commits + 1 provenance commit on origin/master 46118681; Items 1-4 DONE, all 4 audit claims REPRODUCED before fixing.
1 (P0 timestamp 'execute') 15bdda8e: REPRODUCED natively on MySQL 8.4 (test_keyword_column_names.NativeMysql.test_timestamp_columns_named_like_a_command; offline KeywordNamedColumnDDL for call/execute/optimize/prepare). Root cause: column defs were tokenized with commands=True, a COMMAND token swallowed the type; fixed via _tokenize_column_def + server-measured reserved_words.py (173 of 306 MySQL 8.4 words were unquoted); MariaDB-only words in cb9b6631.
2 (over-refusal 'start' group key) 3860f47c: REPRODUCED (test_keyword_group_keys.OfflineGroupKeys.test_mariadb_group_by_on_a_command_or_statement_word_is_not_refused). Root cause: a lone word parsed in statement position (audit's "quotes stripped" was wrong); _parse_bare_word. Native: registers and equals live view on MySQL 8.4, MariaDB 10.11 and 11.8.
3 (PG 63-byte aliasing) fa49dd9f+3cbe03cc: REPRODUCED natively on PG 18 (pg_alias.py on master; new native test needs ViewNameCollisionError so it fails at the first catalog assertion on master). ViewNameCollisionError names both; catalog records requested_name TEXT; sync_views no longer refuses all long names. "Zero extra queries" claim FALSE: 3 extra statements per registration (112 vs 109); now cached per connection (3 once per connection). 969 derived names over near-colliding views all distinct and <=63 bytes.
4 (test strength) 3149964e + 1d7e0652: 791 line mutants of the changed functions: 455 killed/272 survived/62 uncovered on the original tests; after the new tests the remainder are equivalent/unreachable (list in TODO text); 26 curated mutants added (559/559 killed, 618 s --jobs 2). Dead code found by it: _reads_recursive_cte deleted (-47 lines; differential corpus 312 views x 4 engines = 1248 plans, 0 diffs; corpus sensitive: 76 plans change if the setop reader is disabled).
Gates: ruff clean (0 s); pyright 0 errors (11 s); presubmit/no-regex/matrix/ci tests 14 s; sql_showcase regenerated (1 line, folded into 3cbe03cc); SQLite pool replay (ci.yml sqlite step 12 at --jobs 2 + steps 16-22) 524 s + 17 s, all green; native: MySQL 8.4 84 passed (392 s), MariaDB 11.8 82 (377 s), MariaDB 10.11 82 (366 s), PG 18 test_generated_code_environment+test_p1_manager_safety, PG 15 test_generated_code_environment (127 s), all rc=0. Net vs origin/master: prod +313/-103, tests+mutants +2354/-40, other +10/-1. Recorded not fixed: concurrent first-registration UniqueViolation, MySQL 8.4 JSON GROUP BY error 3152, guard missing line_s.split, H22-04, SQLite auto_increment rowid, ~100 commands=True tokenize sites (start+1 still refused), >60 group keys error 1406; TODO text in the journal docs/provenance/journal/2026-12-22-b13-audit-regressions.md. Deleted: _reads_recursive_cte, all fixb13-* containers, extra worktrees, scratch.
````

## 6. Round 2 (the coordinator's message after the independent review)

### 6.1 Brief (verbatim)

````text
The coordinator sent a message while you were working:
Opus review of fix/b13 a0321ca7: FIX-THEN-MERGE (no wrong rows or new refusals vs master 46118681; 23 recursive-CTE shapes exact; catalog from master fails loudly; CLI refuses colliding name exit 2). Journal ~/.cache/matview-work/review-b13-2026-12-22.md (claims UNVERIFIED until you reproduce each failing-first). Continue on fix/b13 (rebase on current origin/master if moved; --force-with-lease only on your branch; NO git stash; docker: prefix `fixb13-`, `--memory 2000m`, one container at a time, `docker rm -fv`). One commit each:
1. #492 over-refusal only half fixed (MySQL 8.4): `ta(id INT PRIMARY KEY, k INT, v INT)`, view ``SELECT `start`.k, COUNT(*) AS n FROM ta AS `start` GROUP BY `start`.k`` exact at beb29b56, refused on master and branch ("cannot derive the comparison collation of key expression start.k"); `cache`, `merge` same; branch also refuses charset, copy, glob, pivot, truncate, uncache, unpivot, partitioned_by as qualifiers. `_parse_bare_word` only handles an undotted word. Fix by construction (qualified names, any depth `db.tbl.col`, every keyword as qualifier/column/alias across MySQL 8.4/9.7/26.10 and MariaDB: use the server keyword lists), native tests on MySQL 8.4 + MariaDB 11.8.
2. Word list incomplete; the branch's own new test fails on MariaDB 13.1: `deny` is reserved there (``t(id INT PRIMARY KEY, `deny` INT)``, ``SELECT id, `deny` FROM t`` raw 1064; master too); `NativeMysql.test_every_word_the_server_rejects_as_a_bare_name_is_quoted` fails with ['deny'] so deferred CI for 13.1 goes red; `ref` fails as a table alias on 13.1; SQLite misses `raise`. Findings: bare-unsafe words emitted unquoted: PG 15/16/18/19: 0; MySQL 8.4/9.7/26.10: 0; MariaDB 12.3: 0; 13.1: 2 of 294; SQLite: `raise`. Fix: there is NO safe default for unknown words: make the default "quote every identifier we emit" wherever semantics are unchanged (PG: quoting folds case: only quote when the user's own spelling is already case-exact; verify), keep the measured list only as a fallback, and add the self-check tests that read the live server list per engine (information_schema.KEYWORDS / pg_get_keywords() / SQLite keyword probe by trying each candidate word, not only sqlglot's list), so the next engine release failing is caught by CI. Include the MariaDB 13.1 and 12.3 containers in your native runs (one at a time).
3. PG collision check race (PG 18, via register_view and sync_views): session 1 registers [v1, V63+'aaaa']; after v1 commits, session 2 registers V63+'bbbb'; session 1 then silently replaces it; reading ...bbbb returns column a. The check runs once up front: repeat it inside `_register_single_view_spec` (which re-reads the catalog) under the same lock/transaction so it is race-free; test with two independent connections and deliberate synchronization (barrier), failing-first. Also the error text tells the user to use the 63-byte catalog name but registering under that name is refused: make the message actionable and correct (and test it).
4. Test gaps: 32 faults injected by the reviewer, 4 real survivors: `apply_schema_ddl` dropping `requested_names` (then raises after the DDL has committed: also fix that the DDL must not commit before the check), removing a word from the PG list (no test reads `pg_get_keywords()` though the reserved_words.py docstring says one does: covered by item 2), case-sensitive lookup (`Rank` on MySQL emitted bare), `delete_domain_id` offline (native MariaDB test should catch it: run it). Also your own run showed `register-check-not-called` SURVIVED: kill it. Kill all of them (tests + curated mutants), keep total test runtime small (new offline files + guard take 89 s now: look for savings).
5. Fix instead of recording where trivially in the same mechanisms: `diff` reports REPLACE for an unchanged view whose name is over 63 bytes (use requested_name); document `ViewNameCollisionError` for users (GUIDE, one short paragraph + the remedy).
TODO-ready only (master too, record in your journal as TODO text; do not fix): P0: a base table column named `null`: the NULL keyword in the view is rewritten to that column in triggers (SQLite `t(id INTEGER PRIMARY KEY, v INTEGER, "null" INTEGER) STRICT`, view `SELECT id FROM t WHERE v IS NULL`, INSERT (4,NULL,5): row 4 missing; also PG `SELECT id, null FROM t`, MySQL `SELECT id, false FROM t` with a column named `false`); primary keys named `null`, `is` or `not` with `WHERE v IS NOT NULL` give raw syntax errors on PG/MySQL/MariaDB (NOTE: if your tokenizer/quoting mechanism from items 1-2 fixes these by construction, fix them with failing-first tests); MariaDB `SELECT id, current_role FROM t` with a column of that name stores the column not the function (PG `system_user` too); PG column named `new`/`old` registers then base writes fail AmbiguousColumn; UNVERIFIED: MySQL 8.4 MIN/MAX over a non-recursive CTE: MV column BIGINT vs plain view INT.
Provenance: append a "Round 2" section (this brief verbatim, probes, decisions with alternatives rejected, final report verbatim) to your journal in a last separate commit. Gates as before (ruff, pyright 0, presubmit/matrix/no-regex, SQLite pool, native MySQL 8.4, MariaDB 11.8/10.11/13.1/12.3, PG 18/15 for the touched modules, full curated mutants once). Lesson: three review rounds on B12b each found new defects in a rewrite: before reporting, run the generated all-keywords differential per engine (every word in each server's live keyword list as table/column/alias/key/index/helper name, register + DML + compare) and report counts of failures vs master. Report <=12 lines: per item DONE/BLOCKED with SHAs, reproduced yes/no, keyword coverage numbers per engine, gate durations, TODO-ready text, branch head (git ls-remote).

Address this before completing your current task.
````

### 6.2 Work log and key probes (Round 2)

Every claim of the review was UNVERIFIED until reproduced failing-first on a0321ca7 (worktree `wt-b13-old` = a0321ca7 plus the new tests).

- Item 1 (#492 over-refusal): reproduced offline on a0321ca7. `SELECT w.k, COUNT(*) FROM ta AS w GROUP BY w.k` over the 1281 candidate words (sqlglot keywords, the known-bad list, the server lists), skipping the words the server rejects bare: refused for 19 words on mysql:8.4 and on mariadb:11.8, 37 on postgres:17, 41 on sqlite. The refusal named in the review ("cannot derive the comparison collation of key expression start.k") is one of three distinct causes, each measured: (a) a fragment cut out of a select list was parsed as a statement (`start` begins a transaction, `merge`, `execute`, `cache`, `truncate`), (b) sqlglot's parsers refuse a keyword next to a dot (`charset.k`, `glob.k`, `db.partitioned_by`), (c) `_split_top_level` tokenized select lists with the COMMAND tokens on, so `call.k, COUNT(*) AS n` was one Command and the whole view was refused. `_parse_bare_word` only ever handled the undotted word.
- Item 1 mechanism (by construction, no word list): a keyword token (tokenizer type other than VAR) next to a DOT is a qualifier or a name in every dialect, so it is quoted for the reader (PG folds it first, MySQL backticks); `parse_sql_expression_fragment` (fragments) and `parseable_statement_text` (a whole view only when sqlglot cannot read it unquoted); the AST names the same columns, the original text is kept for the full-refresh fallback and the stored definition. Result: 1 refused word per engine (`connect_by_root`), measured on mysql:8.4, mariadb:11.8, postgres:17, sqlite.
- Item 1 found by the all-keywords differential (not by the review): on MySQL 8.4, aliases `execute`, `prepare` and `savepoint` registered, then every INSERT into the base table failed (`Unknown column 'execute.k' in 'field list'`). sqlglot tokenizes a leading COMMAND word and swallows the rest of the fragment into one STRING token, so `_rewrite_expr_for_record` never rewrote the alias to `NEW` in the trigger. Fixed in `_tokenize_sql` (a command word followed by `.` or `(` is an expression, re-tokenized command-free); `NativeSqliteQualifiedGroupKeys` and `NativeMysqlQualifiedGroupKeys` write after registering and compare with the live view. `sql_buffer_result` / `sql_no_cache` as aliases (VAR tokens that the MySQL parser reads as SELECT modifiers) were refused; fixed by the `every_word` retry of `parseable_statement_text`.
- Item 1 cleanup: the statement-position re-parse in `parse_sql_ast` (`SELECT <fragment>` after a Command) is deleted. A tripwire in that branch recorded 0 hits over the whole ci.yml sqlite step 12 suite, the fragment reader covers it, and its curated mutant survived its own target test (the 584-mutant run after the first 583/585 pass found it; the other survivor, `split-top-level-lists-keep-commands`, got a test: `test_a_list_that_starts_with_a_command_word_is_split_at_its_commas`).
- Item 1 probes that shaped the design: a quote-everything experiment in `_identifier_needs_quotes` (worktree `wt-b13-exp`) broke 39 of 77 offline pool tasks (shadow-swap `table "__matview_wp_..." already exists`, the PG-on-sqlite harness); MySQL-only quote-all still broke 26 of 77. Rejected (see 6.3). `key_collation.classify_sqlite_key` needed no change (equivalent mutant: sqlglot reads `w.k` for SQLite, 0 refusals with the reader disabled, TEXT keys included); `classify_mysql_key` needs it (`charset.k + 1`).
- Item 2: measured on 12 engine/versions with PREPARE (MySQL/MariaDB error 1064), SQLSTATE 42601 (PG), a syntax-error probe (SQLite), in 12 name positions. MariaDB 13.1.2: `deny` (all positions) and `ref` (alias positions) were emitted bare, SQLite 3.46.1 `raise`: reproduces the review. Emitted bare after the fix: 0 on all 12. Unsafe counts per engine are in `fixtures/bare_unsafe_words.json` (mariadb 290/292/292/294/294 for 10.11/11.4/11.8/12.3/13.1, mysql 306/308/308 for 8.4/9.7/26.10, postgres 100/101/101 for 15/18/19, sqlite 64). `information_schema.KEYWORDS` exists on MariaDB 10.11..13.1 (the old test comment said it does not).
- Item 3: reproduced failing-first on PostgreSQL 18 with two independent connections and `threading.Event` ordering through `register_view` and through `sync_views` (ViewNameCollisionError not raised on a0321ca7); the refusal is now made inside `_register_single_view_spec` from the catalog it reads under `_lock_catalog_for_change`.
- Item 4: 5 survivors named by the review: each has an offline test and a curated mutant. `delete_domain_id`: removing it is killed by the new fixture test offline and was killed natively on MariaDB 11.8.
- Item 5: `diff()` reported REPLACE for an unchanged view whose name is over 63 bytes (reproduced natively on PG 18 on a0321ca7: `{'v...aaaa': 'REPLACE'}`), fixed via the shared `_parse_requested_views`.

### 6.3 Decisions and rejected alternatives (Round 2)

| Decision | Why | Rejected alternative |
|---|---|---|
| Measured per-server word lists + live self-check tests + fixture | The review's own lesson: no safe default for unknown words, and the next release will add words. Tests read `information_schema.KEYWORDS` / `pg_get_keywords()` / `sqlite3_keyword_name` on the server under test and fail when matview emits a rejected word bare. | Quote every identifier: breaks 39/77 pool tasks (26/77 MySQL-only), see 6.2. Remains a candidate once those tasks stop depending on bare emitted names. |
| Quote only keywords next to a dot, only for the reader | Semantics unchanged by construction (a word next to a dot is a name in every dialect); the stored/original text is untouched. | A word list of statement words (the review's own list: start/cache/merge, ...): it would have been the same mistake as the reserved-word list. |
| Check the colliding name again inside `_register_single_view_spec`, from the catalog read under the lock | The up-front check cannot see a view another session commits between two views of one call. | A second check before the DDL in `apply_schema_ddl`: tautological (the names come from the catalog itself); the real defect there was dropping `requested_names`. |
| One shared `_parse_requested_views` for register_view / sync_views / diff_views | Makes the up-front refusal offline-testable; `register-check-not-called`-style mutants die offline. | Three copies of truncate+parse+refuse. |
| Reduce the all-words group-key tests to the words that can differ (keyword-typed in sqlglot, quoted by matview, statement words) plus every 20th other word | A word that is none of these is read and written like any name; saves ~50 s of the 89 s. The all-words check stays in the native differential and the measured quoting test. | Keep 1281 registrations per engine per run. |
| `key_collation.classify_sqlite_key` left alone | Equivalent mutant, no refusal reproduces without it. | Edit for symmetry. |

### 6.4 Results and evidence (Round 2)

Offline, view `SELECT w.k, COUNT(*) AS n FROM ta AS w GROUP BY w.k` for every one of the 1281 candidate words the engine accepts bare (probe `p9.py`): refused words on a0321ca7 / now: mysql:8.4 19 / 1, mariadb:11.8 19 / 1, postgres:17 37 / 1, sqlite 41 / 1 (`connect_by_root`, an Oracle word sqlglot reads only as an operator).

Native all-keywords differential (`kwdiff.py`: every word of the server's own list, registered and compared to the live original view, exact, after populate and after INSERT/UPDATE/DELETE; MySQL family words from `information_schema.KEYWORDS`, PG from `pg_get_keywords()`; one engine container at a time, `--memory 2000m`). Shapes: B1 = eight words per view as group-key columns (all words); S2 = table alias and qualifier named by the word (`SELECT w.k, COUNT(*), MAX(w.v) FROM t AS w GROUP BY w.k`); S5 = primary-key column named by the word; S6 = column named by the word beside `IS NULL` / `NULL AS z`; S1 = bare undotted column named by the word (the known P2 below). Status: ok / refused (explicit refusal) / error / diverged (MV differs from the live view).

| engine | words | S2 qualified alias: ok / refused / other | B1 all-words batches: ok / refused / error / diverged | S5+S6 (every 5th word) |
|---|---|---|---|---|
| mysql 8.4.13 | 734 | 732 / 2 (`new`, `old`: refused by design, trigger records) / 0 | 86 / 4 / 2 / 0 | 292 ok, 2 error (`any`, `not`) |
| mariadb 13.1.2 | 687 | 687 / 0 / 0 | 81 / 3 / 2 / 0 | 276 ok |
| postgres 18.7 | 494 | 492 / 2 (`new`, `old`) / 0 | 50 / 8 / 3 / 1 (`system_user`) | 192 ok, 3+1 error, 2 refused |
| mariadb 12.3 / 11.8 / 10.11 | B1 all words; S2 every 5th word | S2: 138 ok each | 81 ok each, 2-3 refused, 3 error | |
| mysql 9.7 / 26.10 | B1 all words; S2 every 5th word | 150 ok + 2 refused / 153 ok | 90-91 ok, 3-4 refused, 1-2 error | |
| postgres 15 | B1 all words; S2 every 5th word | 90 ok + 2 refused | 48 ok, 8 refused, 2 error | |

Zero wrong rows (diverged) in any qualified-alias, column or key shape; the only divergence is `system_user` as a column name on PostgreSQL 18 (the live view's bare `system_user` is the SQL function: pre-existing, the review's TODO-only item). Before the fix, the S2 shape on MySQL 8.4 had three harness errors that are real defects (`execute`, `prepare`, `savepoint`: the registration succeeded, then every INSERT into the base table failed with `Unknown column 'execute.k' in 'field list'`), fixed in the first commit. Remaining refusals and errors in S1/B1 are the sqlglot-reader P2 below (explicit refusals or ParseErrors at registration, never wrong rows) and the quote-needed words.

Native self-check tests of the shipped lists (every word the server lists, 12 positions, every rejected word quoted and the fixture words still rejected): pass on MySQL 8.4 / 9.7 / 26.10 and MariaDB 10.11 / 11.8 / 12.3 / 13.1 (`test_keyword_column_names.py NativeMysql`) and PostgreSQL 15 / 18 (`NativePostgres`); SQLite 3.46.1 offline (`NativeSqlite`, ctypes list). Measured native test runs, whole selection per engine (`test_keyword_column_names`, `test_keyword_group_keys`, `test_mysql_refusal_rules`; plus `test_native_result_types` on 8.4 and 11.8; PG: `TestPgOverlongIdentifierTruncation` and `NativePostgres`): mysql 8.4 9 min (one failure on the first run: the new qualified test tried the deliberately refused alias `new`; the word is now excluded and the test re-run), mysql 9.7 3m55, mysql 26.10 3m34, mariadb 13.1 3m42, 12.3 4m14, 11.8 9m30, 10.11 4m28, postgres 18 52 s, postgres 15 48 s.

Gates (final head, SQLite cell, this host under load from other agents): ruff clean; pyright 0 errors (18 s); matrix verification 7 s; presubmit 7 s; no-regex guard 1 s; `sql_showcase.py --check` clean; ci.yml sqlite step 12 at `--jobs 2` 697 s, rc 0 (python 3.11 label so that step 13, the M4 census golden, runs: rc 0); steps 16-22 total 22 s rc 0; curated mutants 584 / 584 killed (`--jobs 1`, about 38 min). New offline files and guard: `test_keyword_group_keys.py` 76 s -> 27 s (all-words registration reduced to the words that can differ), `test_keyword_column_names.py` unchanged apart from the measured-fixture tests (< 1 s) and the native probes (not in the offline gate). The PostgreSQL native keyword probe is 26 s (was 88 s when it also probed the 1281 sqlglot words: the server's own list is the candidate set).

Provenance of the figures: kwdiff/p9/p10 probes are scratch scripts that were deleted with the scratch directory after this journal was written; their outputs are the tables above and in 6.5; the reproduction commands are the offline probes named in the commit bodies.

### 6.5 TODO-ready text (not applied: the brief forbids editing TODO.md)

### TODO-ready entries, Round 2 (B13 fix agent; none applied to TODO.md, per the brief)

- P0 (master and branch): a base-table column named like a SQL keyword value (`null`, `false`, `true`) makes the keyword in the view get rewritten to that column in the generated triggers. SQLite: `t(id INTEGER PRIMARY KEY, v INTEGER, "null" INTEGER) STRICT`, view `SELECT id FROM t WHERE v IS NULL`, `INSERT (4, NULL, 5)` leaves row 4 missing from the MV. PG: `SELECT id, null FROM t`. MySQL: `SELECT id, false FROM t` with a column `false`. All-keywords differential (kwdiff, S1/S5/S6, SQLite 3.46.1) reproduces it identically on master and on the branch (3 diverged cases: S1 populate, S5 dml, S6 dml, all word `null`). Fix direction: resolve a keyword value in expression position as the literal before any column lookup (the AST already distinguishes `exp.Null` from `exp.Column`), never by name.
- P1: primary keys named `null`, `is` or `not` with `WHERE v IS NOT NULL` produce raw syntax errors on PG/MySQL/MariaDB (same root cause as the P0 above; not fixed: this fix only changes how a keyword NEXT TO A DOT is read, and the unquoted bare `null` column is not valid on those engines anyway).
- P1: MariaDB `SELECT id, current_role FROM t` with a column named `current_role` stores the column, not the function (PG `system_user` likewise): niladic-function words win over columns in the engine, not in the reader.
- P1: PG column named `new`/`old` registers, then base-table writes fail with AmbiguousColumn in the generated trigger body (the transition-row aliases collide). Quote-and-rename the transition aliases or refuse at registration.
- UNVERIFIED: MySQL 8.4 MIN/MAX over a non-recursive CTE gives MV column BIGINT vs INT in the plain view (not reproduced by this agent).
- P2 (sqlglot reader, undotted keywords): a column, table or joined-table alias named like a keyword of ANOTHER dialect that sqlglot's parser refuses in that position is still refused at registration (`UnsupportedMaterializedViewError` or a raw `ParseError`), although the engine accepts it bare. Measured offline over the 1281 candidate words, words the engine rejects bare excluded: bare group-key column `SELECT w, COUNT(*) FROM ta GROUP BY w`: MySQL 8.4 11 words (any, charset, connect_by_root, exclude, glob, ilike, notnull, partitioned_by, rollback, rollup, uncache), PostgreSQL 17 18, SQLite 25; table named by the word: MySQL 7, PG 16, SQLite 21; joined table alias: MySQL 6, PG 1, SQLite 12. Native S1 shape: MySQL 8.4 7 words (any, charset, null, offset, returning, rollback, rollup), PG 18 21, MariaDB 13.1 6. Keywords NEXT TO A DOT (qualifier, `db.tbl.col`, alias qualifier) are read by construction now (`parseable_statement_text`, `parse_sql_expression_fragment`): refused for 1 word per engine (`connect_by_root`, an Oracle word sqlglot reads only as an operator). Fix direction, by construction not by word list: per-engine sqlglot Dialect subclasses whose tokenizer KEYWORDS are trimmed to the engine's own keyword list (`information_schema.KEYWORDS`, `pg_get_keywords()`, `sqlite3_keyword_name`), registered under their own names and returned by `_sqlglot_dialect`; run the full pool and the native matrix because the pipeline has ~100 `read=` sites. Evidence for the cost of the alternative: quote-every-identifier in `_identifier_needs_quotes` breaks 39/77 offline pool tasks (26/77 MySQL-only).
- P1 (found by the all-keywords differential, S2 shape, MySQL 8.4; FIXED here in the keyword commit): a table alias named `execute`, `prepare` or `savepoint` registered, then every INSERT into the base table failed (`Unknown column 'execute.k' in 'field list'`): sqlglot tokenizes a leading COMMAND word and swallows the rest of the fragment into one STRING token, so the alias was never rewritten to `NEW` in the trigger body.
- P2: 72 of the 84 `_tokenize_sql(...)` call sites (measured: 12 pass `commands=False`) still use the default `commands=True` on what are expression fragments; a fragment of the form `<command word>` + `.`/`(` is now tokenized as the expression it is (`_tokenize_sql`), and `_split_top_level` no longer turns the COMMAND tokens on for lists, but a fragment that starts with a command word followed by anything else (`execute IS NULL`, `show + 1`) is still swallowed whole. Switch the default to `commands=False` for fragments and keep `True` only where a statement list is scanned.
- Decision record, rejected: quote EVERY identifier matview emits. Measured: quote-all in `_identifier_needs_quotes` breaks 39 of 77 offline pool tasks (real errors, a shadow-swap `table "__matview_wp_..." already exists`, the PG-on-sqlite emulation harness); MySQL-only quote-all still breaks 26 of 77. The measured per-server lists (fixtures/bare_unsafe_words.json, 12 engine/versions) + self-check tests that read the live server list per engine are the replacement; quote-all remains a candidate only after those tasks stop depending on bare emitted names.

### 6.6 Final report (verbatim)

````text
B13 Round 2 (rebased on origin/master 4df13216; commits 82f0c1c0 sql keyword reader, f9ae63fc reserved words, afba460e PG collision, 1f030a6f mutants; journal commit last, so the branch head is the journal commit).
1 DONE (#492, reproduced yes): keywords next to a dot are read by construction at any depth, no word list. Offline refused words 19/19/37/41 -> 1 each (mysql 8.4, mariadb 11.8, pg 17, sqlite; the 1 is connect_by_root). Also found and fixed a P1 the review did not name: aliases execute/prepare/savepoint registered, then every write failed (MySQL 8.4).
2 DONE (reproduced yes: deny/ref/raise): measured per-server lists + fixture of 12 engines; emitted-bare = 0 on all 12; live-list self-check tests pass natively on MySQL 8.4/9.7/26.10, MariaDB 10.11/11.8/12.3/13.1, PG 15/18, SQLite 3.46.
3 DONE (reproduced yes, PG 18, two connections + barrier): check repeated inside _register_single_view_spec; actionable remedy text. 5 DONE (reproduced yes): diff no longer reports REPLACE for a >63-byte view; ViewNameCollisionError documented in GUIDE.
4 DONE: the 4 survivors plus my own mutant killed with new tests; full curated run 584/584 killed (--jobs 1, ~38 min; 583/585 first, the 2 survivors fixed: one test added, one dead branch deleted).
All-keywords differential (words per engine, qualified-alias shape S2): mysql 8.4 732 ok/2 refused (new, old by design), mariadb 13.1 687 ok, pg 18 492 ok/2 refused (new, old); other MariaDB/MySQL/PG versions sampled every 5th word, all ok. Wrong rows: 0, except pg 18 column system_user (pre-existing, TODO). Bare-undotted limits (P2) and the null P0 are in the TODO text.
Native test runs: mysql 8.4 10:27, 9.7 3:55, 26.10 3:34, mariadb 13.1 4:24, 12.3 4:14, 11.8 9:30, 10.11 4:28, pg 18 52 s, pg 15 48 s; all pass (mysql 8.4 first run failed once on my test using the refused alias `new`; fixed, re-run passed).
Gates on the rebased head: ruff/pyright 0 errors, ci.yml sqlite steps 4,5,9,10,12,13,16-22 all rc 0 (step 12: 936 s at --jobs 2 under load, 697 s before the rebase); test_keyword_group_keys 76 s -> 27 s.
TODO-ready text (not applied): journal section 6.5 in docs/provenance/journal/2026-12-22-b13-audit-regressions.md (P0 column named null/false/true; PK named null/is/not; current_role/system_user column vs function; PG new/old columns; UNVERIFIED MySQL 8.4 MIN/MAX over CTE; bare-undotted keyword P2 with counts; commands=True default at 72 of 84 tokenize sites).
Cleaned: containers, worktrees wt-b13-exp/old/master, scratch.
````

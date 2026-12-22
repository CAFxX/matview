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

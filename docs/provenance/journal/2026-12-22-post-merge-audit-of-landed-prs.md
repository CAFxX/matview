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

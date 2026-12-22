# Journal: Adversarial review of SQLite affinity fix

- Agent id: `aafff1b5c42fd7816`
- Launched: 2026-12-18T19:48:44.748Z (UTC); last activity 2026-12-18T20:00:42.536Z
- Model: opus; spawn depth 2; launched by agent `aed8772714cf05b7d` (journal: 2026-12-18-fix-batch-b12-sqlite-result-affinity-aed87727.md)
- Related runs (same batch/train): [Fix batch B12 SQLite result affinity](2026-12-18-fix-batch-b12-sqlite-result-affinity-aed87727.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-18T19:48:44.748Z)

````text
You are an independent, adversarial code reviewer. Do NOT edit any file in the repo; do not use git stash; do not touch /home/cafxx/matview (read-only reference). Worktree under review: /home/cafxx/.cache/matview-work/wt-fix-b12 (uncommitted changes against HEAD = origin/master beb29b56; use `git -C <wt> diff` and `git status`; new untracked files: matview/sqlite_affinity.py, test_sqlite_result_affinity.py). Python: /home/cafxx/matview/.venv/bin/python (sqlite 3.46.1). Host is shared: prefix runs with `nice -n 15`, at most ONE test process at a time, short runs only; write scratch scripts under /tmp/claude-1000/s/179038620413/scratchpad/rv12/ and delete them when done. Redirect long output to files and print only small excerpts (tool outputs over ~4KB get swallowed).

Project rules: read /home/cafxx/matview/AGENTS.md (semantic-equivalence invariant: MV must equal the live view exactly, incl. affinity/typeof; unsupported => explicit refusal with a remedy; no regexes on SQL; sqlglot AST only; positive allow-lists; STRICT supported; WITHOUT ROWID where no rowid needed).

THE CHANGE (SQLite only): the reader-visible column of a materialized view must have the same affinity, collation and stored typeof as the same column of the original view, so that ANY predicate (=, <, IN, BETWEEN, ORDER BY, GROUP BY, DISTINCT, joins, comparisons to text/number literals and bound parameters) selects the same rows. Repros: t(g TEXT) rows '5','05', view `SELECT g, MAX(v) FROM t GROUP BY g`: `WHERE g = 5` returned [] on the MV; `SELECT COUNT(*) c` then `WHERE c = '3'` matched on MV not live; same for TOTAL(x).
Mechanism: (1) manager._with_bound_view binds the original view with the existing SQLite binder and stores per-output (name, declared type, collation) in ViewSpec.sqlite_result_columns; (2) dialects/sqlite.py::_sqlite_declare_result_columns (called from base._create_table_ddl for the backing store) redeclares each stored output column as INT/TEXT/REAL/NUMERIC/BLOB + COLLATE, treats a declared ANY as NUMERIC (store is not STRICT), and records STRICT-able columns only when every source table is STRICT; (3) the reader view strips affinity with unary plus (`+col AS col`) for outputs whose live affinity class is NONE (aggregates, expressions) - NONE != BLOB; (4) manager._check_stored_sqlite_columns re-binds the installed reader and compares affinity class + collation (and refuses compound selects whose arms disagree on a column's affinity via sqlite_affinity.compound_problems, because SQLite pushes outer WHERE terms into each compound arm, so the live view itself answers by plan; no stored copy can match - hence refusal with a CAST remedy); (5) STRICT backing (opt-in) stays STRICT only for columns provably typed.

Tests: test_sqlite_result_affinity.py (live view as oracle). Run `nice -n 15 .../python test_sqlite_result_affinity.py` (~10s) to see them pass.

YOUR JOB: find real defects. Construct specific adversarial examples and minimise them into deterministic repros (a runnable script + expected vs observed). Focus on: (a) any shape/DML where MV != live view in rows, typeof, affinity, collation, or in filtered reads under this change (including keys: TEXT '5' vs INTEGER 5 group keys, NUMERIC-affinity text-like numbers '05' and '1e3', REAL/INTEGER crossing, NOCASE/RTRIM, custom collations, expression keys, CAST keys, joins, DISTINCT, union all, windows, views over plain views / CTEs / table functions, rowid-alias INT vs INTEGER on PRIMARY KEY, WITHOUT ROWID stores); (b) maintenance triggers whose comparisons/UPSERT/ON CONFLICT/DELETE-by-key lookups against stored columns now behave differently because the stored column has a new declared affinity (e.g. a key column declared INT/NUMERIC/TEXT now converts values the trigger compares or inserts: duplicate groups, lost groups, wrong delete); (c) cases wrongly REFUSED (over-refusal of compound selects: nested/derived/CTE unions, NULL arms, ORDER BY/LIMIT, set operations in subqueries; check sqlite_affinity._reaches_output / _exposed_names logic for false negatives (missed refusal => divergence) and false positives); (d) the reader `+col` strip: values/collation preserved? index use lost on key columns? views over the reader; INSTEAD OF triggers; (e) STRICT behaviour: STRICT backing with loose sources must never abort a user's legal write; (f) other paths that rebuild/rename the store: drop/recreate, `_stored_plan`, drift/recompile, alter-table compatibility, `generate_materialized_view` offline plans (no bound info -> old types, is that a silent divergence that should refuse/announce?); (g) code quality: dead code, leftover imports, regex use on SQL (forbidden), a text-based classifier where a resolved reference should be used, comments that lie.
Also run the SQLite 3.46 behaviour against probes with `PRAGMA table_xinfo` and `EXPLAIN` where useful. A newer SQLite is available via `uv python` if you need it for a specific probe, but 3.46.1 is the main target.

REPORT (final message only, <= 40 lines): for each finding: severity (P0/P1/P2), 1-line description, the minimal repro (inline SQL or path of the script you kept under /tmp/claude-1000/s/179038620413/scratchpad/rv12/), observed vs expected. Then a list of areas you probed that were clean. Do not pad; do not praise.
````

## Final report 1 (verbatim, handed back 2026-12-18T20:00:42.510Z)

````text
I found 4 P0, 3 P1 and 3 P2 defects. All of the P0s are row-value divergences that this change introduces: on HEAD beb29b56 (exported to scratch) the same shapes differed only in filters, and their rows matched. The new tests pass (15 tests, 11.0s).

Every repro is in /tmp/claude-1000/s/179038620413/scratchpad/rv12/repro.py, which uses the harness h.py next to it. Run it with `nice -n 15 /home/cafxx/matview/.venv/bin/python repro.py [case]`. The oracle is read_differences from the test file plus typeof checks, with the live view as a TEMP view.

**P0**
1. **`CAST(<REAL> AS NUMERIC)` loses REAL type.** View: `SELECT id, CAST(gr AS NUMERIC) AS k FROM t` with gr REAL holding 5.0.
   - Live: `real 5.0`, because CAST of a REAL to NUMERIC changes nothing.
   - MV: `integer 5`, because the store is now declared NUMERIC and that converts integral reals. 82 differences.
   - The same happens for any NUMERIC-affinity CAST (DECIMAL, NUM) and for a GROUP BY on it. Case `cast-numeric`.
2. **`CAST(<text> AS REAL)` loses the sign of -0.0.** View: `SELECT id, CAST(gt AS REAL) AS r FROM t` with gt '-0.0'.
   - Live: -0.0 (bits `...80`). MV: +0.0, because a REAL table column stores -0.0 as 0.
   - The docstring claim that "declaring the affinity stores it unchanged" is false for NUMERIC and REAL. Case `cast-real-negzero`.
3. **A compound inside a referenced plain view is never checked.** `compound_problems` parses `original_select_sql`, which contains only the view name.
   - Setup: `CREATE VIEW pu AS SELECT gi AS x FROM t UNION ALL SELECT gr FROM t`; MV `SELECT x FROM pu`.
   - The store is declared INT, so live `real 5.0` becomes `integer 5`. Filters also diverge, because SQLite pushes the filter into each arm of pu.
   - The same shape written inline is refused. The GROUP BY variant diverges after an INSERT. Case `plain-view-compound`.
4. **Refusal false negative for an aliased derived compound whose first arm is `SELECT *`.** View: `SELECT d.g AS z FROM (SELECT * FROM one UNION ALL SELECT gi FROM t) AS d`, with one(g TEXT).
   - `_disagreements` names the column `'*'`, so `_exposed_names` misses `d.g` and the view is not refused.
   - `z < '5'` differs between MV and live, 6 filter differences. The unaliased form and `d.*` are refused correctly. Case `star-arm-alias`.

**P1**
5. **Offline `generate_materialized_view(schema_text, ...)` diverges silently.** It produces `SELECT gt, c FROM store`, without the `+c` strip or the affinity redeclaration, and raises no warning. That reintroduces the original `WHERE c = '3'` bug with no announcement. A live connection gets `+c`. Case `offline`.
6. **`+col` in the reader stops every index on a NONE-affinity key from being used.** View: `SELECT gi + 1 AS k, COUNT(*) AS c ... GROUP BY 1` with `indexes=[["k"]]`.
   - `WHERE k = 5` on the MV now does `SCAN __matview_store_mv`; HEAD does `SEARCH ... USING INDEX (k=?)`.
   - This affects user-requested indexes and the internal `__grp` index. Case `index`.
7. **Over-refusal of a compound in a CTE that is used only in a predicate.** `WITH c AS (SELECT gi AS x FROM t UNION SELECT gt FROM t) SELECT id FROM t WHERE gt IN (SELECT x FROM c)` is refused. `_reaches_output` stops at the CTE's own parents and never sees that c is only read inside IN. (A scalar subquery over a mixed compound in the SELECT list is also refused; I did not verify whether that one is needed.)

**P2**
8. `_host.py` adds stubs for `_SQLITE_COL_DEF_RE` (the regex over SQL) and `_sqlite_col_def_name`, and `import re`. Nothing new uses them; `base.py` defines both itself. The `_sqlite_sources_are_strict` stub is only used inside its own mixin.
9. The module docstring and the refusal text say a compound column gets "the affinity of one/the first arm". SQLite 3.46 reports BLOB for INTEGER+TEXT arms (`PRAGMA table_xinfo`) and INTEGER for INTEGER+REAL. The refusal itself is still right: `x < '5'` on an INTEGER/TEXT compound returns `[0,'05']` under push-down and `[5,0,7,'05']` behind a `LIMIT -1` barrier.
10. With STRICT backing over STRICT sources, a result column declared VARCHAR, DOUBLE or BIGINT stays unmapped, because the check `base in ("INT","INTEGER","TEXT","REAL")` runs on the regex-parsed type. The table then silently loses STRICT. This is over-conservative, not wrong.

**Probed and clean**
- Keyword column names (`text`, `key`, `date`, `check`, `default`); custom and RTRIM collations; COLLATE BINARY over a NOCASE base; compound arms that differ only in collation.
- FULL and RIGHT JOIN USING; json_each; windows; DISTINCT; bag views without a PK; CTEs; plain views (non-compound) and `SELECT *` over them; scalar subqueries; HAVING; COUNT DISTINCT, TOTAL, AVG, GROUP_CONCAT.
- NONE outputs over mixed compounds (`+x`, MAX, COALESCE, IIF).
- STRICT backing with loose tables in a CTE, derived table, scalar subquery, IN-subquery or UNION: never STRICT, and no user write aborted.
- repair_view, sync_views, apply_schema_ddl and drift re-registration keep the strip; no false drift.
- Randomized DML (2 seeds × 13 views: NUMERIC, BLOB, REAL, INT, multi-key, RTRIM and join keys) found no maintenance divergence. The only hits were the representative-choice artifact in the oracle's `GROUP BY s` read, which is the same plan-dependent group-spelling issue the test file already notes as a TODO.

Cleanup: I deleted every other scratch file (including the HEAD export) and kept only `repro.py` and `h.py`. The worktree is unmodified.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x57, Write x11, Read x7, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

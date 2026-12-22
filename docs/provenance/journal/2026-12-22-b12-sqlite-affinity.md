# Journal: B12, SQLite result column affinity (2026-12-22)

Owner rule 2026-12-19 (provenance): this file records the brief, why decisions were made, how the rule was verified and
the final report, verbatim where marked.

## Brief (verbatim, as received 2026-12-18)

```text
You are the fix agent for batch B12 of CAFxx/matview: SQLite materialized-view result COLUMN AFFINITY (P1: it changes filtered reads; master is beb29b56). Read /home/cafxx/matview/AGENTS.md (read-only; NEVER edit or change git state in /home/cafxx/matview; NEVER use `git stash`; read-only python: /home/cafxx/matview/.venv/bin/python), ~/.cache/matview-work/fixqueue.md sections "3. Briefs" (Common preamble, Gates) and "7. Caveats", TODO.md entry "P1 SQLite column affinity" (~line 40), and the strict expectedFailure tests `SqliteResultAffinityTests` in origin/fix/b11's test_oracle_adversarial_boundaries.py (not yet merged: `git show origin/fix/b11:test_oracle_adversarial_boundaries.py`; reuse its approach, but build your own tests on master; if fix/b11 lands first you will rebase onto it and flip the xfails).
REPRODUCTIONS (all are MV vs live view differences visible through filtered reads on the reader view/backing table): (1) `t(g TEXT)`, rows '5' and '05', view `SELECT g, MAX(v) FROM t GROUP BY g`: `WHERE g = 5` returns [] on the MV and ('5',1) live; `WHERE g > 4` also returns the '05' row on the MV only (the MV group key column has BLOB/no affinity where live has TEXT/INTEGER). (2) `SELECT COUNT(*) c`: `WHERE c = '3'` returns (3,) on the MV (stored INTEGER affinity) and [] live (expression has no affinity). (3) `SELECT TOTAL(x) s`: `WHERE s = '3'` returns (3.0,) on the MV, [] live. Generalise: for every output column of every supported SQLite view shape, the affinity (and collation, and the typeof of stored values) of the reader-visible column must equal the affinity/collation of the same column of the original view, so ANY predicate (=, <, IN, BETWEEN, ORDER BY, GROUP BY, DISTINCT, comparisons to text/number literals and bound parameters, joins against other tables) selects the same rows with the same comparison semantics as the live view. Understand how SQLite derives a view column's affinity (column of a table: declared type; expression: none/BLOB-NUMERIC rules; CAST; compound selects; subqueries/CTEs) and how the generated backing table declares its columns (STRICT or not; declared type names; WITHOUT ROWID); derive the declaration from the ORIGINAL view's resolved column affinity (use `PRAGMA table_xinfo` on the live view's columns plus sqlglot analysis of expressions; positive allow-lists, no text matching, NO regexes on SQL), including declared-type strings that give the right affinity (e.g. a no-affinity (BLOB) column with declared type `BLOB` or empty) — check what STRICT tables permit (STRICT forbids declaring no-affinity columns except ANY): if the STRICT backing table cannot represent a no-affinity column, find the best exact mechanism (e.g. reader view applying `+col`/CAST-free affinity stripping? NOT an expression that changes values) or keep non-STRICT where required, and make the choice explicit with diagnostics (announce: `exact result required: ...` style as the registry mandates) rather than silent; if some shape cannot be represented exactly, refuse explicitly (last resort). Also check type rendering of results in python sqlite3 (typeof per value) matches live for each shape, after INSERT/UPDATE/DELETE/upsert/bulk/rollback transitions; and the maintenance triggers' comparisons against the stored columns (key matching `=`/IS NOT) must keep working with the new declared affinity (affinity changes how stored values compare to bound values in triggers: adversarial probes with TEXT '5' vs INTEGER 5 keys, NUMERIC affinity text-like numbers '05', '1e3', REAL/INTEGER crossing, NOCASE collation), and not regress efficiency (no extra write per row, STRICT/WITHOUT ROWID standing orders: matview tables without a need for rowid must be WITHOUT ROWID; SQLite STRICT is supported+recommended).
Work: worktree `git fetch origin && git worktree add ~/.cache/matview-work/wt-fix-b12 -b fix/b12 origin/master`; one commit per logical change, failing-first tests with the LIVE ORIGINAL VIEW as oracle (property/randomised where possible: schema-aware generated views over columns with each declared type; exact comparison of (value, typeof) and of filtered reads), curated mutants for each behaviour (mutation_testing.py), regenerate derived docs/showcase (`python3 scripts/sql_showcase.py --write`), GUIDE/capability matrix derived (never by hand). Do NOT edit TODO.md except closing the affinity entry if fully fixed (report text otherwise). Trailers on commits: `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>` and `Claude-Session: https://claude.ai/code/session_013hkWpA66GGXMMCT1ncuQv6`. Push only `fix/b12`; open no PR.
GATES: ruff (`uvx 'ruff>=0.17.6,<0.18' check .`), pyright 0 errors (`/home/cafxx/matview/.venv/bin/pyright --pythonpath /home/cafxx/matview/.venv/bin/python`), scripts/test_presubmit.py, test_readme_examples.py, test_sql_construct_showcase.py, `scripts/sql_showcase.py --check`, no-regex guard, the offline SQLite pool as in ~/.cache/matview-work/t5-scripts/ (nice -n 15, check `uptime`, <=2 test processes), the full curated mutant list once at the end, SQLite versions 3.46.1 and the newest available (3.53/3.54 via uv python), plus test_query_ast_materialization.py. No containers needed (SQLite only). Adversarially probe your own fix (reviewers broke the last rounds); never weaken a test; do not re-run to green; trust decisions on resolved references/positive allow-lists, never text/class-name classifiers. Host shared: `nice -n 15`. context-mode rules: redirect long output to files, print tails/verdicts. Any subagent you spawn: cheapest adequate model set explicitly; code reviews always Opus with effort set.
REPORT (<=12 lines): DONE/BLOCKED with SHAs, the affinity-derivation rule you implemented and the shapes refused (if any) with reasons, real gate durations, trigger/backing-table size or perf delta, net size, TODO-ready text, branch head (git ls-remote), what you deleted.
```

Resume message of 2026-12-22 (coordinator): rebase onto master 0ea9a65b (regex-elimination refactor 4bfe65a5 and the STRICT backing
fixes 5799340a/6a37c457 touched `matview/dialects/base.py`), verify every master `Mutant(` name survives, re-run the gates,
push `fix/b12` with `--force-with-lease` on this branch only; save this journal in a separate commit; commit bodies say why;
include how the rule was verified by direct probes on 3.46.1 and the newest SQLite.

## Work log

Agent: B12 fix agent (Sonnet 5.5, fresh subagent of the coordinator). Worktree `~/.cache/matview-work/wt-fix-b12`, branch
`fix/b12`, first based on master beb29b56, rebased on master 0ea9a65b on 2026-12-22 (one conflict, in
`mutation_testing.py`: both sides appended mutants; resolved by keeping both; a script then proved that all 524 master
mutants are unchanged and 13 were added).

### The rule implemented (affinity derivation)

For every output column of the original view, SQLite itself says what the column is: `PRAGMA table_xinfo` of the view
(through the existing binder, `matview/binding/_sqlite.py`) gives the declared type (empty for an expression) and the
collation. `sqlite_result_affinity(declared)` maps it to one of six classes: NONE (no declared type: an expression,
an aggregate), BLOB (declared BLOB/ANY/no type of a column), TEXT, INTEGER, REAL, NUMERIC (SQLite's own affinity rules,
`_sqlite_type_affinity`). Then:

1. the backing store declares each stored output column with the canonical type of that class (`INT`, `TEXT`, `REAL`,
   `NUMERIC`, `BLOB`; `INT` and not `INTEGER` so that a single-column primary key does not become the rowid alias) and
   `COLLATE <the view's collation>` when it is not BINARY;
2. a class NONE cannot be declared on any table column, so the store keeps its old declaration and the reader view
   reads the column as `+column AS column` (unary plus returns the value unchanged, has no affinity, keeps the collation);
3. a table column converts what is written to it, so a class is only stored when the view returns each value as that
   affinity already made it; the shapes where that does not hold are refused (below);
4. registration proves the result: the installed reader view is bound again and its (class, collation) per column must
   equal the original view's (`_check_stored_sqlite_columns`), else nothing is registered.

### Key decisions, evidence, alternatives rejected

| Decision | Evidence | Alternatives rejected |
|---|---|---|
| NONE and BLOB are different classes | probe P1: a TEXT column compared with an expression applies the TEXT conversion (1 row), compared with a BLOB column it does not (0 rows). The `fix/b11` helper conflates them. | one "no affinity" class: leaves `g = m` cross-column differences (seen in the first harness run) |
| strip affinity with unary plus in the reader | probe P3: value and NOCASE collation kept, declared type empty | `CAST(col AS ...)` or `col || ''` (change values); a BLOB store column (keeps BLOB affinity, not NONE) |
| `ANY` in a non-STRICT store is NUMERIC | probe P2: `ANY` non-STRICT stores `'05'` as integer 5, NUMERIC too, STRICT ANY keeps `'05'`. A STRICT-base `ANY` column copied into a non-STRICT store was a value bug on master. | treating ANY as "no affinity" everywhere |
| refuse compound selects whose arms disagree on a column's affinity | probe P7: `a < '5'` on `SELECT int_col UNION ALL SELECT text_col` gives `[0,'05']` pushed down and `[5,0,'05']` behind a `LIMIT -1` barrier: the live view itself is plan dependent, no stored copy equals it. Declared type of the compound column is BLOB on 3.46.1 and 3.53.1. | declaring the first arm's affinity (converts 5.0 to 5); storing as BLOB |
| refuse REAL/NUMERIC columns that are not a base column, except a CAST of a base column that holds nothing the cast changes, and `CAST(SUM/AVG/TOTAL/COUNT)` to REAL | probes P4 (CAST(real AS NUMERIC) is real, a NUMERIC column makes it integer 5), P5 (CAST('-0.0' AS REAL) is bits 8000000000000000, a REAL column stores 0000000000000000), P6 (SUM/TOTAL/AVG of -0.0 are +0.0, so never -0.0). Found by the independent Opus review, reproduced before fixing (`test_converting_affinities_are_stored_only_for_columns_of_base_tables`). | accepting -0.0 / integral-REAL differences (AGENTS.md: no tolerance); a sign-flag companion column (possible later, see TODO text) |
| STRICT backing: STRICT TEXT/INT/REAL result columns only when every source table is STRICT | STRICT TEXT would reject a BLOB that a loose TEXT column holds, aborting the user's write; STRICT ANY drops the affinity (the exact bug). Consequence: `--sqlite-strict-backing` over non-STRICT sources yields STRICT stores only for tables with no affinity-bearing column (announced by the existing `#strict` table-shape note, reworded). | STRICT ANY with affinity restored in the reader (impossible: only a table column carries affinity) |
| compound check and CAST check run after the structure is created, in `_check_stored_types` | the nondeterministic-function refusal (`NONDETERMINISTIC_EXPR`) must stay first (`test_native_function_classification`); raising there rolls back (test `leftovers`) | checking in `_with_bound_view` (changed which refusal a user sees) |
| compound/CAST analysis on `raw_select_sql` (plain views already inlined) | the first version parsed `original_select_sql`, which holds only the view name: a compound inside a plain view escaped (review finding 3) | recursing into view definitions |
| offline `generate_materialized_view(schema_text)` loads the schema into a private in-memory SQLite statement by statement, binds, and applies the same refusals; a schema SQLite cannot load far enough gives a warning (`EngineLimitationWarning`) and the Python-model types | review finding 5 (silent reintroduction of the bug offline); `test_mariadb_correlated_subquery_cache` feeds schema texts of other engines to the sqlite path | refusing every offline plan whose schema SQLite rejects (broke that test) |
| keep `+column` index loss as a documented trade-off | review finding 6: `WHERE k = 5` on an indexed NONE key (an expression key) scans through the reader. Only columns of no affinity are affected, and the live view cannot use an index on an expression either. | none found that keeps the NONE class and the index |

### Review

One independent adversarial review (Opus, effort high, fresh) of the uncommitted diff: 4 P0, 3 P1, 3 P2 findings, all
reproduced by the reviewer with scripts; P0s and two P1s fixed with tests and mutants, P2 cleaned up, the `+column` index loss
recorded. Probed clean by the reviewer: keyword column names, custom and RTRIM collations, FULL/RIGHT JOIN USING,
json_each, windows, DISTINCT, bag views, CTEs, plain views, scalar subqueries, HAVING, COUNT DISTINCT, TOTAL, AVG,
GROUP_CONCAT, STRICT backing with loose tables never aborting a write, repair/sync/drift, randomized DML (2 seeds x 13 views).
A second independent review of the final tree was not run before the push; the coordinator's reviewer should break it.

### How the rule was verified (not from documentation)

Direct probes of the live engine, `probe.py` below, run on SQLite 3.46.1 (the venv Python) and 3.53.1 (uv Python 3.15,
`~/.cache/matview-work/v315`); the two outputs are identical apart from the version line. The tests that exercise each property
all run the live original view as the oracle (`read_differences` in `test_sqlite_result_affinity.py`: plain rows with
`typeof`, and for every column `=`, `<`, `>=`, `<>`, `IS` against 13 constants of every storage class, `IN`, `BETWEEN`,
`ORDER BY`, `DISTINCT`, `GROUP BY`, joins against a probe table with a column of every affinity, cross-column equality;
floats compared by bits). The oracle's own sensitivity is tested (`test_oracle_detects_an_affinity_difference`). Both the tests
and the probes were run on 3.46.1 and 3.53.1 (see gates).

| Property | Shown by |
|---|---|
| reader column affinity (class) equals the view's, for 14 loose shapes, 6 STRICT-source shapes and STRICT backing | `test_shapes_over_loosely_typed_tables`, `test_shapes_over_strict_tables`, `test_shapes_with_strict_backing_tables`, `GeneratedViewTests` (schema-aware generated views over every declared type); installed-reader proof `test_stored_columns_check_fires_when_the_declaration_is_broken` |
| collation (NOCASE, RTRIM, custom, explicit COLLATE) | `test_a_custom_collation_is_declared_on_the_stored_column`, nocase and COLLATE shapes, generated views |
| typeof of stored values and filtered reads identical | `read_differences` after population and after insert/update/delete/rollback/bulk delete (`transitions`) in all of the above |
| the three reproductions of the brief | `test_reports_group_key_keeps_the_affinity_of_its_column`, `test_counts_and_totals_have_no_affinity` |
| maintenance triggers keep working with TEXT '5' vs INTEGER 5 keys, NUMERIC '05'/'1e3', REAL/INTEGER crossing, NOCASE | `RandomWriteTests` (writes of every storage class to every key column of 4 views, rollbacks) and the loose value pools |
| NONE strip only for NONE class, key columns keep index use | `test_reader_strips_the_affinity_of_expressions_only` |
| STRICT only over STRICT sources; BLOB-class keys and counters STRICT everywhere | `test_strict_backing_tables_stay_strict_over_strict_sources_only`, `test_sqlite_strict_sources` (adapted expectation) |
| compound refusal, remedy, nothing left behind; agreeing arms and NULL arms accepted; predicate-only CTE not refused | `test_compound_arms_*`, `test_compounds_inside_plain_views_and_with_stars_are_refused`, `test_a_compound_in_a_cte_that_is_only_read_by_a_predicate_is_not_refused` |
| REAL/NUMERIC non-column refusal and the accepted exceptions | `test_converting_affinities_are_stored_only_for_columns_of_base_tables` |
| offline plan equals the registered plan, offline refusals, unverifiable schema warns | `test_an_offline_plan_has_the_columns_a_registration_has` |
| tests are sensitive | 13 curated mutants in `mutation_testing.py` (all killed by assertion): declare step, collation, ANY-as-NUMERIC, reader strip, strict-over-loose, compound refusal, NULL-arm exemption, disagreement report, CTE predicate, star arm, base-column rule, CAST refusal, stored-check; then the full list (see gates) |

Existing tests changed because their views had compound arms of different affinity or asserted the old store type (the
view now states the affinity, the old shape is covered by the refusal tests): `test_sqlite_implicit_rowid.py` (`+id`,
`+y`), `test_p0_pk_swap_and_collation.py` (`+(SELECT ..)`, `+a`), `test_sqlite_exact_float_aggregates.py` (t2.x untyped,
`+g` arms), `test_matview_sync.py` (`CAST(... AS TEXT)` arm), `test_p1_sqlalchemy_integration.py` (`c NUMERIC` instead of
`c BLOB`), `test_sqlite_strict_sources.py` (STRICT stores only over STRICT sources), `test_binding.py` (the
`KnownModelDefects` test of this very defect removed: it asserted the bug, `test_sqlite_result_affinity.py` replaces it).

### Late finding: an equivalent mutant

The full curated mutant list (536/537 killed) left `sqlite-sargable-in-coalesce-dropped` alive: it is killed on master
by `test_sqlite_tier2_join_writes_stay_o1_index_driven`, but on this branch the same mutated code gives the same
VM step counts, also with untyped keys. Reason: the COALESCE existed to strip the source column's affinity because the store
key was BLOB; the store key now has the affinity of the key expression. The code and the mutant were deleted
(evidence: the O(1) test, tier 2 suites and the pool pass without it). Alternative rejected: keeping the code and
retiring only the mutant (dead code, false comment).

### Findings outside this task

- sqlglot spells `CAST(x AS NUMERIC)` as `CAST(x AS REAL)` (and `DECIMAL(10,2)` as `REAL(10, 2)`) in generated SQL. On master
  `SELECT g, CAST(COUNT(*) AS NUMERIC) AS d FROM t GROUP BY g` has reader `CAST(__mv_elem_1 AS REAL)`: MV `typeof(d)` is real, live integer
  (reproduced on master before any change of this branch). With this branch the installed-reader proof turns it into a refusal.
- The group-key spelling representative for NOCASE keys is plan dependent (already in TODO "SQLite spelled group keys"); the
  test pools avoid two spellings of one letter.


## Direct probes of the engine

`probe.py` (the reproduction of the facts the rule rests on), run on SQLite 3.46.1 and 3.53.1.

```python
import sqlite3
c = sqlite3.connect(":memory:")
x = lambda sql, *a: c.execute(sql, a).fetchall()
print("sqlite", sqlite3.sqlite_version)
c.executescript("""
CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT, r REAL, gi INTEGER, b BLOB);
INSERT INTO t VALUES (1,'5',5.0,5,'5'),(2,'05',-1.0,0,'05');
CREATE TABLE s (id INTEGER PRIMARY KEY, a ANY) ;
CREATE TABLE sn (id INTEGER PRIMARY KEY, a NUMERIC);
CREATE TABLE sstrict (id INTEGER PRIMARY KEY, a ANY) STRICT;
INSERT INTO s VALUES (1,'05'); INSERT INTO sn VALUES (1,'05'); INSERT INTO sstrict VALUES (1,'05');
""")
def decl(rel):
    return [(r[1], r[2]) for r in x(f"PRAGMA table_xinfo({rel})")]
# P1 an expression has no declared type (NONE), a column has one; they compare differently with a TEXT column
c.execute("CREATE TEMP VIEW v1 AS SELECT g AS col, COUNT(*) AS n, g||'' AS e, +g AS plus FROM t GROUP BY g")
print("P1 decl", decl("v1"))
c.executescript("CREATE TABLE tb (x BLOB); INSERT INTO tb VALUES (5)")
print("P1 TEXT col g = BLOB col (no conversion):", x("SELECT count(*) FROM t, tb WHERE t.g = tb.x"))
print("P1 TEXT col g = expression +5 (TEXT conversion):", x("SELECT count(*) FROM t WHERE t.g = +5"))
# P2 ANY outside STRICT is NUMERIC
print("P2 ANY nonstrict stores", x("SELECT typeof(a), a FROM s"), "NUMERIC stores", x("SELECT typeof(a), a FROM sn"), "STRICT ANY stores", x("SELECT typeof(a), a FROM sstrict"))
# P3 unary plus drops affinity, keeps value and collation
c.executescript("CREATE TABLE tc (id INTEGER PRIMARY KEY, n TEXT COLLATE NOCASE); INSERT INTO tc VALUES (1,'a')")
c.execute("CREATE TEMP VIEW v3 AS SELECT n AS n1, +n AS n2 FROM tc")
print("P3 decl", decl("v3"), "plus keeps NOCASE:", x("SELECT n2 = 'A' FROM v3"), "plain:", x("SELECT n1 = 'A' FROM v3"))
# P4 CAST(real AS NUMERIC) is real; a NUMERIC column converts
c.execute("CREATE TABLE nn (a NUMERIC)"); c.execute("INSERT INTO nn SELECT CAST(r AS NUMERIC) FROM t WHERE id = 1")
print("P4 cast", x("SELECT typeof(CAST(r AS NUMERIC)) FROM t WHERE id = 1"), "after NUMERIC column", x("SELECT typeof(a) FROM nn"))
# P5 REAL column stores -0.0 as +0.0; CAST('-0.0' AS REAL) is -0.0
c.execute("CREATE TABLE rz (a REAL)"); c.execute("INSERT INTO rz SELECT CAST('-0.0' AS REAL)")
c.execute("CREATE TABLE zz (a)"); c.execute("INSERT INTO zz VALUES (-0.0)")
import struct
bits = lambda v: struct.pack(">d", v).hex()  # 8000000000000000 is -0.0
print("P5 CAST('-0.0' AS REAL) bits", bits(x("SELECT CAST('-0.0' AS REAL)")[0][0]), "after REAL column", bits(x("SELECT a FROM rz")[0][0]))
# P6 SUM/TOTAL/AVG of -0.0 are +0.0 (the value itself is -0.0)
print("P6 stored -0.0 in untyped column", bits(x("SELECT a FROM zz")[0][0]), "SUM/TOTAL/AVG", [bits(v) for v in x("SELECT SUM(a), TOTAL(a), AVG(a) FROM zz")[0]])
# P7 compound arms with different affinity: declared type and pushdown dependence
c.executescript("CREATE TABLE ci (a INTEGER); CREATE TABLE ct (a TEXT); INSERT INTO ci VALUES (5),(0); INSERT INTO ct VALUES ('05'),('7');")
c.execute("CREATE TEMP VIEW v7 AS SELECT a FROM ci UNION ALL SELECT a FROM ct")
print("P7 decl", decl("v7"))
print("P7 a < '5' pushed down:", x("SELECT a FROM v7 WHERE a < '5'"), " behind LIMIT barrier:", x("SELECT a FROM (SELECT a FROM v7 LIMIT -1) WHERE a < '5'"))
# P8 bound parameter vs column affinity (TEXT column, integer parameter)
print("P8 TEXT col = 5:", x("SELECT g FROM t WHERE g = ?", 5), " BLOB-affinity col = 5:", x("SELECT b FROM t WHERE b = ?", 5))
```

SQLite 3.46.1 output:

```text
sqlite 3.46.1
P1 decl [('col', 'TEXT'), ('n', ''), ('e', ''), ('plus', '')]
P1 TEXT col g = BLOB col (no conversion): [(0,)]
P1 TEXT col g = expression +5 (TEXT conversion): [(1,)]
P2 ANY nonstrict stores [('integer', 5)] NUMERIC stores [('integer', 5)] STRICT ANY stores [('text', '05')]
P3 decl [('n1', 'TEXT'), ('n2', '')] plus keeps NOCASE: [(1,)] plain: [(1,)]
P4 cast [('real',)] after NUMERIC column [('integer',)]
P5 CAST('-0.0' AS REAL) bits 8000000000000000 after REAL column 0000000000000000
P6 stored -0.0 in untyped column 8000000000000000 SUM/TOTAL/AVG ['0000000000000000', '0000000000000000', '0000000000000000']
P7 decl [('a', 'BLOB')]
P7 a < '5' pushed down: [(0,), ('05',)]  behind LIMIT barrier: [(5,), (0,), ('05',)]
P8 TEXT col = 5: [('5',)]  BLOB-affinity col = 5: []
```

SQLite 3.53.1 output (uv Python 3.15, `~/.cache/matview-work/v315`): identical except the first line (`sqlite 3.53.1`), checked with diff.

## Gates (real numbers)

See the final report below. Tests were also run on 3.53.1 (list in the report). Mutation run: `mutation_testing.py --jobs 2`, about
35 minutes on the shared host, 536 killed of 537, the survivor handled as written above.

## Final report (verbatim)

DONE (head = the journal commit on `fix/b12`, see `git ls-remote origin fix/b12`; code commits cf95bcb7 fix, 04aa0f6f showcase docs, 7544369f tests, 40da5aa6 TODO close, f1618b7e COALESCE removal; rebased on master 0ea9a65b; no PR, nothing else pushed).
Rule: the engine reports each output column's declared type and collation (PRAGMA table_xinfo through the existing binder); class = NONE (expression) / BLOB / TEXT / INTEGER / REAL / NUMERIC; the store column is declared with that affinity (INT/TEXT/REAL/NUMERIC/BLOB) + COLLATE; NONE columns are read through the reader as `+col` (value and collation kept, affinity dropped); non-STRICT `ANY` counts as NUMERIC; registration re-binds the installed reader and fails unless class+collation equal the view's (also offline: `generate` loads the schema into a private SQLite, warns if it cannot).
Refused with a remedy: (1) compound SELECT whose arms disagree on a column's affinity that reaches the output (SQLite pushes filters into each arm: the live view itself is plan dependent: `a < '5'` returns [0,'05'] pushed down and [5,0,'05'] behind LIMIT; same on 3.46.1 and 3.53.1), incl. inside plain views and `SELECT *` arms; (2) REAL/NUMERIC columns that are not a base column, except CAST of an INTEGER/REAL(->REAL) or INTEGER/TEXT/NUMERIC(->NUMERIC) base column and CAST(SUM/AVG/TOTAL/COUNT) to REAL (a table column converts what CAST returns unchanged: CAST(5.0 AS NUMERIC) real -> integer 5, CAST('-0.0' AS REAL) -0.0 -> 0.0).
Gates (3.46.1 unless noted): ruff ok; pyright 0 errors (15s); presubmit 7s; readme examples 15s; construct showcase 10s; `sql_showcase --check` 7s; no-regex guard 1s; query_ast 70s; new test file 12s (19 tests); offline SQLite pool 76 tasks, 571s green (rerun after the last refactor: 628s, only the showcase pages were stale, regenerated, both showcase gates then green); full curated list 536/537 killed, the survivor `sqlite-sargable-in-coalesce-dropped` became equivalent (store affinity now equals the key's) so the COALESCE code and that mutant are deleted (commit f1618b7e, O(1) step test and tier-2 suites green); 13 new mutants all killed; SQLite 3.53.1 (uv python 3.15): new tests, strict_sources, binding, implicit_rowid, p0_pk_swap, exact_float_aggregates, sqlalchemy, native_function_classification all green.
Delta: backing DDL only changes column type words (no extra column, trigger or write; trigger text smaller by one COALESCE); `+col` in readers of NONE columns loses index use on those columns (an indexed expression key now scans: live view cannot use an index there either); `--sqlite-strict-backing` over non-STRICT sources now yields STRICT stores only when no column has an affinity (test shapes 9/14 -> 0/14; over STRICT sources 9 -> 13/14), announced by the existing `#strict` note. Net: matview +569/-17, tests +706/-17, docs/showcase +209/-249, GUIDE/TODO +26/-3, mutants/CI/Makefile +93/-16; deleted: KnownModelDefects affinity test, COALESCE probe wrapper and its mutant, the `+`-less compound/CAST test views.
TODO-ready: (a) P1 sqlglot spells CAST(x AS NUMERIC) as CAST(x AS REAL) in generated SQL: on master `SELECT g, CAST(COUNT(*) AS NUMERIC) AS d FROM t GROUP BY g` gives reader `CAST(__mv_elem_1 AS REAL)`, MV typeof real vs live integer (now a registration refusal via the installed-reader proof; fix the type spelling). (b) P2 support CAST(text AS REAL) and compounds with differing arm affinity (a sign-flag companion column, or per-arm stores) instead of refusing. (c) P2 `+col` reader strip loses index use for expression keys; (d) offline plans from a schema SQLite cannot load only warn (Python-model types). (e) NOCASE spelled-group-key plan dependence unchanged. Closed TODO entry "P1 SQLite column affinity" (line 40). fix/b11's `SqliteResultAffinityTests` helpers conflate NONE and BLOB: flip their xfails after rebasing onto this and fix the helper.
Independent review: one Opus (high) round before the final changes found 4 P0/3 P1/3 P2, all fixed or recorded; the final tree was not re-reviewed. Journal with brief, decisions, probes and per-property evidence: docs/provenance/journal/2026-12-22-b12-sqlite-affinity.md.

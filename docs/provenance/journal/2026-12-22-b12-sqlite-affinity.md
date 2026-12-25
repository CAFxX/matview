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

DONE (head = the journal commit on `fix/b12`, see `git ls-remote origin fix/b12`; code commits cb0203cf fix, ff741518 showcase docs, 87ac4e83 tests, 62cd054b TODO close, c54663ec COALESCE removal; rebased on master 0ea9a65b; no PR, nothing else pushed).
Rule: the engine reports each output column's declared type and collation (PRAGMA table_xinfo through the existing binder); class = NONE (expression) / BLOB / TEXT / INTEGER / REAL / NUMERIC; the store column is declared with that affinity (INT/TEXT/REAL/NUMERIC/BLOB) + COLLATE; NONE columns are read through the reader as `+col` (value and collation kept, affinity dropped); non-STRICT `ANY` counts as NUMERIC; registration re-binds the installed reader and fails unless class+collation equal the view's (also offline: `generate` loads the schema into a private SQLite, warns if it cannot).
Refused with a remedy: (1) compound SELECT whose arms disagree on a column's affinity that reaches the output (SQLite pushes filters into each arm: the live view itself is plan dependent: `a < '5'` returns [0,'05'] pushed down and [5,0,'05'] behind LIMIT; same on 3.46.1 and 3.53.1), incl. inside plain views and `SELECT *` arms; (2) REAL/NUMERIC columns that are not a base column, except CAST of an INTEGER/REAL(->REAL) or INTEGER/TEXT/NUMERIC(->NUMERIC) base column and CAST(SUM/AVG/TOTAL/COUNT) to REAL (a table column converts what CAST returns unchanged: CAST(5.0 AS NUMERIC) real -> integer 5, CAST('-0.0' AS REAL) -0.0 -> 0.0).
Gates (3.46.1 unless noted): ruff ok; pyright 0 errors (15s); presubmit 7s; readme examples 15s; construct showcase 10s; `sql_showcase --check` 7s; no-regex guard 1s; query_ast 70s; new test file 12s (19 tests); offline SQLite pool 76 tasks, 571s green (rerun after the last refactor: 628s, only the showcase pages were stale, regenerated, both showcase gates then green); full curated list 536/537 killed, the survivor `sqlite-sargable-in-coalesce-dropped` became equivalent (store affinity now equals the key's) so the COALESCE code and that mutant are deleted (commit c54663ec, O(1) step test and tier-2 suites green); 13 new mutants all killed; SQLite 3.53.1 (uv python 3.15): new tests, strict_sources, binding, implicit_rowid, p0_pk_swap, exact_float_aggregates, sqlalchemy, native_function_classification all green.
Delta: backing DDL only changes column type words (no extra column, trigger or write; trigger text smaller by one COALESCE); `+col` in readers of NONE columns loses index use on those columns (an indexed expression key now scans: live view cannot use an index there either); `--sqlite-strict-backing` over non-STRICT sources now yields STRICT stores only when no column has an affinity (test shapes 9/14 -> 0/14; over STRICT sources 9 -> 13/14), announced by the existing `#strict` note. Net: matview +569/-17, tests +706/-17, docs/showcase +209/-249, GUIDE/TODO +26/-3, mutants/CI/Makefile +93/-16; deleted: KnownModelDefects affinity test, COALESCE probe wrapper and its mutant, the `+`-less compound/CAST test views.
TODO-ready: (a) P1 sqlglot spells CAST(x AS NUMERIC) as CAST(x AS REAL) in generated SQL: on master `SELECT g, CAST(COUNT(*) AS NUMERIC) AS d FROM t GROUP BY g` gives reader `CAST(__mv_elem_1 AS REAL)`, MV typeof real vs live integer (now a registration refusal via the installed-reader proof; fix the type spelling). (b) P2 support CAST(text AS REAL) and compounds with differing arm affinity (a sign-flag companion column, or per-arm stores) instead of refusing. (c) P2 `+col` reader strip loses index use for expression keys; (d) offline plans from a schema SQLite cannot load only warn (Python-model types). (e) NOCASE spelled-group-key plan dependence unchanged. Closed TODO entry "P1 SQLite column affinity" (line 40). fix/b11's `SqliteResultAffinityTests` helpers conflate NONE and BLOB: flip their xfails after rebasing onto this and fix the helper.
Independent review: one Opus (high) round before the final changes found 4 P0/3 P1/3 P2, all fixed or recorded; the final tree was not re-reviewed. Journal with brief, decisions, probes and per-property evidence: docs/provenance/journal/2026-12-22-b12-sqlite-affinity.md.

---

## Round 2 (agent fix/b12b, 2026-12-22): fixes of the independent review of b241b228

Branch `fix/b12b` on top of `fix/b12` (b241b228); master was 0ea9a65b (46118681 at the end: a docs-only change of AGENTS.md).
Review: `~/.cache/matview-work/review-b12-2026-12-22.md` (Opus, FIX-THEN-MERGE). Its claims were treated as UNVERIFIED and each was
reproduced with a failing test on `origin/fix/b12` before the fix (copy of the tree at `~/.cache/matview-work/b12b-wt-orig` with the new
tests; master at `b12b-wt-master`).

### Brief (verbatim)

```
You continue batch B12 of CAFxX/matview (SQLite result column affinity) as a FRESH agent. An independent Opus review of origin/fix/b12 (head b241b228, on master 0ea9a65b) returned FIX-THEN-MERGE. Read /home/cafxx/matview/AGENTS.md (read-only; NEVER edit or change git state in /home/cafxx/matview; NEVER use `git stash`; read-only python /home/cafxx/matview/.venv/bin/python), the review journal ~/.cache/matview-work/review-b12-2026-12-22.md (its claims and prototypes are UNVERIFIED until you reproduce each with a failing test), and the author's journal on the branch docs/provenance/journal/2026-12-22-b12-sqlite-affinity.md. Worktree: `git fetch origin && git worktree add ~/.cache/matview-work/wt-fix-b12b -b fix/b12b origin/fix/b12` (continue on top of fix/b12; rebase onto current origin/master at the end if master moved). SQLite only; the oracle is always the LIVE ORIGINAL VIEW on the same SQLite, exact comparison of value, typeof and filtered reads; test on SQLite 3.46.1 (repo default) AND 3.54.x (uv python), and 3.34/3.40 where the review says behaviour differs.
FINDINGS TO FIX (one commit each, failing-first; positive allow-lists/resolved metadata only, NO regex/text classifiers):
1. P0 NEW wrong values: the CAST accept-list (`_CAST_STORES_AS_IS`, `_is_counting_aggregate`) is unsound: (a) `t(id INTEGER PRIMARY KEY, g TEXT)` with '1e16', view `SELECT id, CAST(g AS NUMERIC) AS c FROM t`: MV integer 10000000000000000, live real 1e+16 (float-spelled integers from ~2^51; also as GROUP BY key); (b) INTEGER column holding '-0.0x', `CAST(i AS REAL)`: MV 0.0, live -0.0 (REAL column too); (c) r = -5e-324 and 0.0 in one group, `SELECT g, CAST(AVG(r) AS REAL) AS a FROM t GROUP BY g ORDER BY g LIMIT 5`: MV 0.0, live -0.0 (so "AVG is never -0.0" is false). Reviewer's proposed fix: store the CAST output WITHOUT affinity (BLOB) and read it through `CAST(c AS REAL|NUMERIC)` in the reader; prototype claimed 0 differences for 4 column kinds x 3 types on both SQLite versions. Verify the prototype yourself, and note generated SQL must not spell NUMERIC as REAL (sqlglot renders CAST(x AS NUMERIC) as REAL: P1 on master too: `SELECT g, CAST(COUNT(*) AS NUMERIC) AS d` MV typeof real vs live integer). With this design the CAST refusals (CAST(text AS REAL), CAST(r AS DECIMAL(10,2)), REAL/NUMERIC through derived tables) should become SUPPORTED: maximal support, refusal last resort; derive the rule from the resolved declared type of the output column.
2. P1 NEW: the `+col` reader disables indexes on every NONE-affinity column, including user-declared ones: `CREATE INDEX ixc ON mv(c DESC)` on a COUNT: `ORDER BY c DESC LIMIT 10` was an index scan, now a full scan + sort; `GROUP BY ts/60`, `WHERE m=77`: 17 -> 6017 VM steps; the views_per_minute showcase reader has the same `+bucket`. The reviewer found an index on the expression `(+m)` is used for =, BETWEEN, ORDER BY and MAX on 3.46.1 and 3.54.1, and trigger lookups on that key must then also spell `+m`. Find the best exact design (measure VM steps/EXPLAIN QUERY PLAN before/after on 10k rows for reads with predicates/ORDER BY/GROUP BY; user indexes created by the user on the reader/backing table; trigger maintenance lookups) and implement it; READ cost must not regress vs master (the project requires read-path evidence).
3. P1 over-refusal bug: an unaliased derived table is treated as output: `SELECT g, SUM(x) AS s FROM (SELECT g, x FROM t UNION ALL SELECT g, x FROM t2) GROUP BY g` (x REAL/INTEGER) is refused; with `AS d` it registers (`_reaches_output` requires `cur.alias`). Fix by resolved scope, not alias presence.
4. Registration "proof" blind on old SQLite: 3.34.1 and 3.40.1 report '' as declared type for a CAST (3.44.0 does not), so `CAST(i AS TEXT)` registers and `WHERE c=5` gives MV [] vs live ['5']; `CREATE TEMP TABLE q AS SELECT * FROM v LIMIT 0` does report the CAST affinities there. Use the mechanism that is correct on every supported SQLite version (the project supports widely deployed versions: find the oldest SQLite in the CI matrix and test it; build older ones via uv/python-build-standalone or `pysqlite3`/compiled source where possible) or refuse where it cannot be proven; the TODO entry must not be closed for versions where the proof is blind. Also P3: always quote collation names in `_quote_collation` (`COLLATE "order"` currently syntax-errors).
5. Tests: reviewer's 10 injected faults, 5 survive: rebind check ignoring collation, bag reader not stripped, collation never quoted, INT->INTEGER, STRICT ignoring plain views (last two maybe equivalent): add tests/mutants for the first three; re-derive further faults yourself over every changed function; every non-equivalent fault must be killed.
6. DECISION made by the lead (project policy: default guarantee = any plan-admissible result, AGENTS.md product principles / guarantee levels): MIXED-AFFINITY COMPOUND SELECTS (UNION/UNION ALL/INTERSECT/EXCEPT arms with differing affinity, `SELECT g FROM t UNION ALL SELECT 'total'`, NULL arm beside a REAL arm) must be SUPPORTED, not refused: store them without affinity (BLOB) so the MV equals the live view read WITHOUT filter pushdown (reviewer: 0 differences vs 9 with pushdown); document it as a plan-admissible result (the live view's own result depends on SQLite's pushdown plan), announce it with the fixed lead phrase style used elsewhere, and test both reads. Verify the claim on a battery (INTEGER+TEXT, REAL+INTEGER, NUMERIC+TEXT, NULL arms, 3 arms, nested compounds, views of compounds, LIMIT/ORDER BY on the compound).
7. Docs/derived: GUIDE "such as CAST(x AS REAL)" contradicts the accepted CASTs and "only such columns lose index use" omits user indexes: fix to match the final behaviour; regenerate showcase (`python3 scripts/sql_showcase.py --write`); fix/b11 (not yet on master) has `SqliteResultAffinityTests` xfails that become unexpected successes on this branch: write the notes in the journal (the lead will flip them after merge) and make `_sqlite_column_affinity('')` NONE, not BLOB if that helper lives on this branch.
8. P0 ON MASTER TOO (separate commit, same theme; reproduce first): `t(id INTEGER PRIMARY KEY, g TEXT)`, view `SELECT id FROM t WHERE g = 5`, INSERT (1,'5'): MV [] but live [1]; likewise `g = 5 AS c` gives 0 vs 1; and `HAVING COUNT(*) > '1'`: MV keeps the group, live returns none. Likely cause: `NEW.g` in the trigger has no affinity. Root-cause and fix by construction (e.g. compare through the resolved column affinity in the generated trigger WHERE/CASE/HAVING; test every comparison operator and expression position, INSERT/UPDATE/DELETE/upsert/bulk) with failing-first tests against the live view.
Provenance (owner rule): append to the existing journal file docs/provenance/journal/2026-12-22-b12-sqlite-affinity.md a "Round 2" section (this brief verbatim, your probes with short outputs, decisions with alternatives rejected, final report verbatim) in a separate last commit; commit bodies must say WHY with evidence. Do NOT edit TODO.md (report TODO-ready text). Trailers `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>` and `Claude-Session: https://claude.ai/code/session_013hkWpA66GGXMMCT1ncuQv6`. Push only `fix/b12b`; no PR.
GATES: ruff (`uvx 'ruff>=0.17.6,<0.18' check .`), pyright 0 errors (`/home/cafxx/matview/.venv/bin/pyright --pythonpath /home/cafxx/matview/.venv/bin/python`), scripts/test_presubmit.py, test_readme_examples.py, test_sql_construct_showcase.py, `scripts/sql_showcase.py --check`, no-regex guard, the SQLite pool as in ~/.cache/matview-work/t5-scripts/, FULL curated mutant list once at the end (nice -n 15, `--jobs 2`), query_ast fuzz, SQLite 3.54 subset. No containers (SQLite only). Host shared: `nice -n 15`, check `uptime`, <=2 test processes; NEVER delete or overwrite files in the shared scratchpad that you did not create (use ~/.cache/matview-work/b12b-*). Do not re-run to green; adversarially probe your own fix (reviewers broke every previous round). Any subagent you spawn: cheapest adequate model set explicitly; reviews always Opus with effort set. context-mode rules: redirect long output to files, print tails/verdicts.
REPORT (<=12 lines): per finding DONE/BLOCKED with SHAs and whether the review's claim REPRODUCED, the design chosen for CAST/`+col`/compounds with measured read cost before/after, over-refusal delta on the repo corpora, gate durations, net size, TODO-ready text, branch head (git ls-remote), what you deleted.
```

### Work log, per finding

1. CAST accept list (P0), commit f8ad34c9. REPRODUCED on fix/b12: `CAST('1e16' AS NUMERIC)` stored as integer 10000000000000000 against
   the view's real 1e+16; `CAST('-0.0x' AS REAL)` stored -0.0 as a REAL column converted it to 0.0; the COUNT/AVG cases of the review as
   written. Root cause: the accept list reasoned about what a cast returns, not about what a table column of the cast's affinity does
   to it. Design: the storage of every output column is derived from the *resolved source* of the column (`sqlite_affinity._Tracer`
   over the sqlglot AST: base column with its declared affinity, CAST, literal, NULL, aggregate/expression, derived table, CTE, compound)
   and is one of `Stored.DECLARED` (declared in the view's affinity: only where a table column of that affinity keeps every value the
   column can hold), `CAST` (REAL/NUMERIC casts: stored in a column with no affinity (BLOB), read through `CAST(c AS REAL|NUMERIC)`, which
   gives the reader the affinity and returns what the cast returned), `RAW` (BLOB, read as stored), `STRIPPED` (read behind unary plus).
   Positive allow-lists only; nothing that cannot be proved is stored under an affinity. sqlglot also spelt `CAST(x AS NUMERIC)` as
   `CAST(x AS REAL)` (reproduced on master: `SELECT g, CAST(COUNT(*) AS NUMERIC)` gives a reader `CAST(.. AS REAL)`): fixed by a dialect
   override (DECIMAL/NUMERIC stay NUMERIC). Open: DATE/DATETIME/TIMESTAMP/TIME/JSON/BOOLEAN/STRING/BINARY casts are still transpiled by
   sqlglot (DATE(x) etc.).
2. `+col` reader disables indexes (P1), commit a44ea7f9. REPRODUCED. 10,000 rows, SQLite 3.46.1, VM steps of one read:
   `WHERE m = 77` master 17, fix/b12 3515, now 19; `BETWEEN` 89 / 4693 / 111; `ORDER BY m LIMIT 5` 43 / 8238 / 53; `MAX` 14 / 5845 / 18; user
   index `ixc`, `ORDER BY c DESC LIMIT 10` 112 / 14113 / 122; `WHERE c = 5` plan SEARCH. Write cost (6 aggregate views, insert/update/delete)
   identical to master. Design: the index key of a column the reader reads through an expression is that expression
   (`__grp`, `__gN`, `__auto` and user indexes, `planner._index_key`, sharing `_sqlite_read_as` with the projection); the review's
   `(+m)` remedy confirmed on 3.46.1 and 3.54.1. A partial index whose predicate is on such a column is never chosen by SQLite 3.46 whatever
   the spelling of the predicate (measured; open item).
3. Over-refusal of an unaliased derived table (P1), in f8ad34c9. REPRODUCED. The tracer resolves scopes instead of looking for an alias.
   Delta of refusals against fix/b12 on the probe corpus of 16 views (CAST REAL/NUMERIC, mixed compounds, derived tables, CTE):
   fix/b12 12 refused, now 1 (`SELECT gi + 0 AS a FROM t UNION ALL SELECT gi FROM t`: an INTEGER column whose first arm is an
   expression, with a remedy). Repo corpora (50-view battery of test_matview_sync, 80 shapes of test_sqlite_result_affinity, the showcase):
   87 views, 0 refused on master, fix/b12 and now.
4. Registration proof blind on old SQLite (P2/P3), commits f8ad34c9 (collation names always quoted), f3e3726a, ffc75961. REPRODUCED on
   SQLite 3.40.1: `CAST(i AS TEXT)` + `WHERE c = 5` found nothing where the view finds '5' (`table_xinfo` of a view reports no type for a
   CAST before 3.44). The binder now takes the affinity from `CREATE TABLE x AS SELECT * FROM view LIMIT 0` (correct on 3.31.1 .. 3.54.1:
   TEXT/INT/REAL/NUM, none for BLOB and no type) and keeps the engine's own type name where its affinity is the same. For BLOB against no
   affinity (not distinguishable by any engine before 3.44) the source decides (`result_storage(reports_blob=False)`); a source that is not
   known is refused. The registration check folds BLOB with NONE before 3.44 (`comparable_class`). The proof is exact for
   INTEGER/TEXT/REAL/NUMERIC on every version >= 3.31 tested and blind only to BLOB-against-none before 3.44, where it relies on the traced
   source: the TODO entry must not be closed on those versions. SQLite < 3.26 has no `table_xinfo` (pre-existing floor).
5. Tests and mutants, commits 88a5f03e, 8261de5c, 85f6337a and the mutant commits. Review's 10 faults: 5 survived (rebind check ignoring
   collation, bag reader not stripped, collation never quoted, INT written INTEGER, STRICT gate ignoring plain views). Now killed: the first
   three and the STRICT gate (the latter was NOT equivalent: without it a view over a plain view over STRICT tables becomes STRICT);
   INT -> INTEGER judged equivalent (same affinity, STRICT accepts both). Faults were re-derived over every function changed on the branch
   (sqlite_affinity, sqlite_trigger_affinity, dialects/sqlite, binder, manager check, planner index key, emitters); the first run of the 43
   new mutants killed 33, the survivors were each analysed: 3 were weak target tests (retargeted), 2 needed a state the generic battery
   never reaches (pointed tests added), 1 was dead code (removed), 1 only differs on an old engine (the fold became a pure function with a unit
   test). The full curated list (569 mutants, `--jobs 2`, `nice -n 15`, 656 s) killed 567; the 2 survivors were mutants of the number-literal rule added in the same session without a test that reaches them (a unit test with a comparison of a carried column with a number, signed or not, added; both then killed: 569/569).
6. Mixed-affinity compounds (lead's decision), commit 88a5f03e. The premise "a BLOB store is exact for every mixed compound" holds for the
   BLOB/no-affinity class and is REFUTED for compounds whose engine class is numeric (an INTEGER column next to a REAL one): a table
   column of that affinity converts values (verified on 3.46.1), so those stay refused with a remedy (`+gi UNION ALL +gr` registers and is
   exact). Before 3.44 every mixed compound is refused (the engine gives the column the first arm's affinity). Implemented: stored without
   an affinity; announced at registration by the NOTE diagnostic `SQLITE_COMPOUND_AFFINITY_PLAN_DEPENDENT` (NOTE_LEAD, reason, the guarantee
   "plan-admissible", remedy: CAST the arms); documented in GUIDE.md. No fallback/relaxed lead phrase is used because no strategy changes:
   the guarantee is the default one (any plan-admissible result).
7. Docs/derived, commit bdd812cf: GUIDE.md rewritten for what is now true (the sentence "such as CAST(x AS REAL)" removed, user indexes
   named), showcase regenerated, `--check` passes. Notes for the lead: fix/b11 `SqliteResultAffinityTests` xfails become unexpected
   successes (flip them after this merges); `_sqlite_column_affinity('')` does not exist on this branch (repo helper `_sqlite_type_affinity`:
   '' is BLOB; `sqlite_result_affinity('')` is NONE).
8. P0 ON MASTER TOO: comparisons on the trigger row and on stored columns, commits 37433383, 85f6337a, 8261de5c. REPRODUCED on master with
   `t(g TEXT)` holding '5': `SELECT id FROM t WHERE g = 5` view [1], MV []; `g = 5 AS c`; `HAVING COUNT(*) > '1'`. Battery of 151 comparisons
   (6 column affinities x 8 operators x 5 operands, IN, BETWEEN, CASE, column-column, HAVING; INSERT/UPDATE/DELETE): 33 diverge on master,
   0 now; 23 further shapes (joins, aggregates with FILTER/CASE, UPSERT, bulk): 18 and 7 on master, 0 now. Test module
   `test_sqlite_trigger_affinity.py` (19 tests, 8 s): fails on master with 124 failures and 2 errors; passes on 3.37.2, 3.40.1, 3.44.0,
   3.46.1, 3.54.1. Design: see Decisions.

### Decisions (who: this agent; evidence: probes below; alternatives rejected)

* Finding 8, by construction: rewrite every comparison (EQ, NEQ, GT, GTE, LT, LTE, IS, IS NOT, IN list, BETWEEN as >= AND <=, CASE x WHEN)
  that has a carried operand, over the sqlglot AST: the operand that has the wrong affinity is read behind unary plus and the conversion of
  datatype3 4.2 is written explicitly (NUMERIC: `CASE WHEN typeof(x)='text' AND CAST(x AS NUMERIC)=x THEN CAST(x AS NUMERIC) ELSE x END`,
  the CAST having NUMERIC affinity, so the equality is the engine's own well-formedness test; TEXT: `CAST(x AS TEXT)` of an integer/real).
  A comparison is left alone when the engine converts as the original does (`_converts_alike`, from `sqlite3CompareAffinity`), which
  keeps the join indexes (first version rewrote `u.id = NEW.id` into `+(u.id) = NEW.id`: 10x cost at 10x rows, found by the pool).
  Refused with a remedy: a row value, an operand whose affinity only the engine knows when the carried one must be converted.
  Rejected: (a) giving the trigger row its affinity through the compound derived table `_trigger_row_derived_table` (NEW arm UNION ALL a
  never-matching table arm): the compound column class rule changed in 3.44 (BLOB demotion), v1 (new-first) fails on 3.40/3.44, v2
  (table-first) is exact on 3.40.1 only and fails the TEXT columns on 3.44+: version dependent; (b) a scratch row table: write per row and
  lock footprint; (c) looking the physical row up again by key: changes the isolation and costs a lookup per write; (d) text regexes.
* A subquery nested in a filter is compared by the engine; its carried columns are read as the original reads them (without affinity where
  the original has none, untouched where equal, refused otherwise).
* Mixed compounds (decision 6) as above; numeric-first compounds stay refused (alternative: store without affinity: wrong, see 6).

### Probes (SQLite 3.46.1 unless noted; scratch in `~/.cache/matview-work/b12b-probe/`)

* trigger row has no affinity: `NEW.g = 5` false for TEXT g='5' on 3.40.1, 3.44.0, 3.46.1, 3.54.1.
* `PRAGMA table_xinfo` of a view: '' for a CAST on < 3.44, the last arm's type for a compound on 3.40, '' for a BLOB/typeless column < 3.44
  (BLOB from 3.44). `CREATE TEMP TABLE x AS SELECT * FROM v LIMIT 0` then `table_xinfo(x)`: the true affinity (TEXT/INT/REAL/NUM, '' for BLOB and
  none) on 3.31.1, 3.34.1, 3.37.2, 3.40.1, 3.44.0, 3.46.1, 3.54.1.
* 3.37.2 has a pure-SQLite bug (reproduced without matview): STRICT table + BEFORE UPDATE trigger + UPDATE to an integral REAL raises "cannot
  store REAL value in REAL column"; absent in 3.40.1. The STRICT tests skip on a runtime probe.
* On 3.40.1 a grouped `CAST(g AS NUMERIC)` key read behind a JOIN with an INTEGER column returns integer 5 in the live view (materialized) and
  real 5.0 elsewhere (3.44+ always real): an engine quirk, skipped below 3.44 in the tests.
* The derived table that presents a trigger row of a joined table to a LEFT JOIN does not give its columns the declared affinity on 3.37.2,
  3.40.1, 3.44.0 (3.45 not tested; 3.46.1 and 3.54.1 do): `LEFT JOIN u ON u.n = t.gt GROUP BY t.gt`, an insert into u does not refresh the
  group '05'. On master too. Open.
* Engine quirk in the live view alone: `SELECT g, COUNT(*) n ... HAVING COUNT(*) IN (SELECT w FROM z)` (TEXT w) returns n as TEXT '5' when
  the predicate matches (3.46.1). The MV returns the integer. Open.
* A partial index whose predicate is on a column read as `+col` is never chosen on 3.46.1 (`WHERE s > 0`, `WHERE +s > 0`, `WHERE (+s) > 0`);
  an expression index `((+s))` without predicate is.

### Gates (real numbers)

On a fresh snapshot of the final tree (SQLite 3.46.1 unless noted): ruff clean; pyright 0 errors; scripts/test_presubmit.py 6 s;
test_readme_examples 15 s; test_sql_construct_showcase 11 s; `sql_showcase.py --check` OK; no-regex guard 1 s; the SQLite pool (CI `sqlite` job
step 12, 76 tasks, 252 sub-steps ok, 0 failed) 576 s wall at `--jobs 2` (1153 s of task time); test_query_ast_fuzzer OK (1280 executed);
SQLite 3.54.1 (python 3.13): test_sqlite_result_affinity 17 s, test_sqlite_trigger_affinity 8 s, test_p1_user_view_indexes, test_sqlite_implicit_rowid,
test_sqlite_table_shapes, test_sqlite_exact_float_aggregates 56 s all OK; test_binding has 1 error on 3.54.1 (`pymysql` not installed in that
venv, identical on master); 3.37.2/3.40.1/3.44.0: result_affinity and trigger_affinity OK (skips for the engine facts above); full mutants
656 s. No test was re-run to get green: each failure of the earlier pool runs was fixed at its cause (see work log).

### Open items (TODO-ready text is in the final report)

See the final report below.

### Final report (verbatim)

```
B12b (SQLite result affinity), branch fix/b12b = HEAD(see git log) on origin/master 46118681 (19 commits over master, 11 over fix/b12); journal Round 2 is the last commit. Gates green on a fresh snapshot: ruff, pyright 0, presubmit 6s, readme 15s, construct showcase 11s, showcase --check, no-regex guard, pool 76 tasks 0 failed (576s wall, --jobs 2), query_ast fuzz, 3.54.1 subset, 3.37.2/3.40.1/3.44.0 on the affected modules, full curated mutants 569/569 killed (656s, --jobs 2; two newest mutants needed a test, then killed). Net vs fix/b12 about +2.1k/-0.5k lines (matview/ +0.9k/-0.3k, tests+mutants +1.1k/-0.1k, docs +44/-22); the review's claims all REPRODUCED.
1 DONE f8ad34c9: CAST/real-affinity result columns derived from the resolved source (positive allow-lists), REAL/NUMERIC casts stored in a BLOB column and read through CAST(c AS REAL|NUMERIC); '1e16' and -0.0 cases now equal the view. 2 DONE a44ea7f9: index key = the reader's expression; 10k-row VM steps: `m=77` master 17 / fix/b12 3515 / now 19, BETWEEN 89/4693/111, ORDER BY LIMIT 5 43/8238/53, MAX 14/5845/18, user index 112/14113/122; write cost unchanged. 3 DONE (f8ad34c9): scope-resolved tracer; on 16 probe views fix/b12 refused 12, now 1 (`gi + 0 ... UNION ALL gi`, has a remedy); repo corpora (50-view battery, 80 affinity shapes, showcase = 87 views) 0 refused on master, fix/b12 and now.
4 DONE f8ad34c9/f3e3726a/ffc75961: collation names always quoted; binder takes affinity from CTAS (right on 3.31-3.54); the proof is exact except BLOB-vs-none before 3.44 where the traced source decides: DO NOT close that TODO there. 5 DONE 88a5f03e/8261de5c/63281c8b: reviewer's 5 survivors: 3 killed, STRICT-over-plain-view killed (it was not equivalent), INT->INTEGER equivalent.
6 DONE 88a5f03e: mixed BLOB/none compounds stored without affinity and announced (NOTE SQLITE_COMPOUND_AFFINITY_PLAN_DEPENDENT, "plan-admissible"); premise REFUTED for numeric-first compounds (INTEGER next to REAL: no column keeps every value), stay refused with remedy `+a UNION ALL +b`; before 3.44 all mixed compounds refused. 7 DONE bdd812cf: GUIDE + showcase; lead after merge: flip fix/b11 SqliteResultAffinityTests xfails (unexpected successes); `_sqlite_column_affinity` is not on this branch.
8 DONE 37433383/85f6337a/8261de5c (P0 also on master, REPRODUCED: g = 5 on TEXT '5' MV [] vs [1]): comparisons rewritten by construction over the sqlglot AST (all operators, IN, BETWEEN, CASE, HAVING, joins, reader filters; INSERT/UPDATE/DELETE/upsert/bulk), left alone when the engine converts as the original does (keeps indexes); battery master 33/151 + 18/23 + 7/20 diverge, now 0 (row values with a trigger row refused with remedy); test_sqlite_trigger_affinity.py fails 124+2 on master, passes on 3.37.2-3.54.1.
TODO-ready: (a) sqlglot transpiles user CAST types (DATE/DATETIME/TIMESTAMP/TIME/JSON, BOOLEAN->INTEGER, STRING->TEXT, BINARY->BLOB) in generated SQLite SQL; only DECIMAL/NUMERIC fixed. (b) numeric-first mixed compounds refused. (c) SQLite <3.44: mixed compounds refused, BLOB-vs-none relies on the traced source (proof blind), grouped CAST(..AS NUMERIC) key behind a join differs on 3.40.1; <3.26 has no table_xinfo. (d) trigger-row derived table lacks declared affinities on 3.37.2-3.44.0 (LEFT JOIN insert into u does not refresh group '05'; also on master). (e) row-value comparisons over a trigger row and operands only the engine can resolve are refused; hidden group-key/aggregate HAVING compares always read behind unary plus. (f) partial user indexes on a `+col` column are never used by SQLite. (g) live-view quirk: `COUNT(*) IN (SELECT textcol)` returns the count as TEXT; MV returns the integer. (h) 3.37.2 STRICT + BEFORE UPDATE trigger engine bug (tests skip).
Deleted: worktrees b12b-wt-master, b12b-wt-orig, wt-fix-b12b (after push), snapshots, scratch under ~/.cache/matview-work/b12b-*, stray stash of my own. Kept nothing else; /home/cafxx/matview untouched.
```

## Round 3 (agent fix/b12b, 2026-12-22): fixes of the third independent review of 1dcc0efa

### Brief (verbatim)

Third Opus review of fix/b12b 1dcc0efa: FIX-THEN-MERGE (design holds: over 6,000 generated views master was wrong on ~3,200, branch 14 mismatches, 9 also on master, 5 from item 2 below; 2,500 more on 3.54.1 none new). Journal: ~/.cache/matview-work/review-b12b-2026-12-22.md (claims UNVERIFIED until you reproduce each with a failing test first). Continue on fix/b12b (rebase on current origin/master 46118681 or newer first if it moved; --force-with-lease only on your own branch; NO git stash; never touch the shared scratchpad files you did not create). One commit each:
1. P0 NEW: the rewrite drops the column's collation (`_numeric`/`_text` wrap it in CASE): `t(id INTEGER PRIMARY KEY, nc TEXT COLLATE NOCASE, i INTEGER)`, view `SELECT id FROM t WHERE nc = i`, INSERT (1,'abc','ABC'): live [1], MV []. Same for IS, BETWEEN, CASE, SUM(nc = i); `JOIN u ON t.nc = u.i GROUP BY t.k` keeps a stale group after DELETE FROM u. Fix: preserve the original comparison's collation (resolved column/COLLATE operand rules: explicit COLLATE operand, left operand collation first, then right) by construction; battery over NOCASE/RTRIM/BINARY columns and explicit COLLATE operands in every operator position.
2. P0 NEW (rare): `likely()`, `unlikely()`, `likelihood()` do not keep the affinity (measured on 3.34.1-3.54.1) but `_TRANSPARENT_FUNCTIONS` says they do: `SELECT id FROM t WHERE likely(g) = 5`, g TEXT '5': live [], MV [1]. Empty that set (and re-derive the set of truly transparent functions by probing every SQLite scalar function on 3.46.1 and 3.54.1: positive allow-list only what you proved; add a test that probes the engine for each member so a future SQLite change fails loudly).
3. P1 NEW write cost: `_in` never calls `_converts_alike`, emitting `+(u.k) IN (...)` and losing the index: `SELECT t.g, COUNT(*) FROM t JOIN u ON u.k IN (t.lo, t.hi) GROUP BY t.g`, all INTEGER, 10k rows: VM steps INSERT/UPDATE/DELETE on t master 241/411/166, branch 140210/280349/140135. Reviewer prototype (return early when the left operand has its original affinity) restores them with no new mismatch in 1,300 views: implement properly, measure, and correct the claim "write cost unchanged" and the GUIDE sentence on indexes. Also BETWEEN is always split needlessly: apply `_converts_alike` there too; re-measure per-write VM steps at 1k/10k rows on >=30 representative views and report the table master/b12b-before/after (budget: <=5% except where correctness requires conversion; trigger text growth was +18% total, max 2.8x: reduce where unnecessary).
4. P1 NEW on SQLite before 3.44: `SELECT id, 5.0 AS c FROM t` is refused (any literal with a point or exponent): fix (literals have no affinity; resolved by construction). P2 on 3.34.1/3.40.1 (also on fix/b12; master correct): typeless x, `SELECT id, x AS c FROM t UNION ALL SELECT id, NULL FROM u`, `c IN (SELECT w FROM p)` with x=5 and w TEXT '5': live [], MV [row]. Fix or refuse explicitly on those versions with a remedy (the project supports widely deployed versions; CI pins no SQLite version: find which versions CI actually runs: check .github/workflows and uv/python builds, and record in the journal which versions are covered by CI vs by your manual runs).
5. NEW refusals of views master accepts: `(i, k) = (5, 1)` and `ON (t.g, t.k) = (u.g, u.k)` (row-value comparisons); `rowid UNION ALL rowid`; `r UNION ALL 0.0`; `i UNION ALL i + 1`; a CTE with a column list beside another arm; an `ANY` column of a non-STRICT table (NUMERIC there, matview says BLOB); `SUM(i COLLATE NOCASE = 5)` refused as "a matview defect". Refusal is the last resort: support each where an exact mechanism exists (row values: rewrite element-wise by construction; literal/rowid arms: resolved affinity), else keep the refusal with a precise remedy and an entry in your TODO-ready list. Report the refusal counts before/after on the repo corpora and the 6,000 generated views.
6. Tests: the reviewer's own faults against 3 test files left 6 alive: 3 proven real gaps (BETWEEN upper bound `<`, COLLATE operand not peeled, float literal taken as integer), 1 is item 2, 2 undecided (USING, rowid in a join): kill them all (add tests + curated mutants) and decide the undecided ones with evidence; run the FULL curated mutant list once at the end (--jobs 2).
7. Provenance: all 10 commit SHAs in the branch journal's Round 2 section are missing from the branch (rebased): correct them; append a "Round 3" section (this brief verbatim, probes, decisions with alternatives rejected, final report verbatim) in a separate last commit.
Do NOT fix (master-too, record as TODO-ready text only, repros from the review): P0 text with an embedded NUL merges groups (`GROUP BY g`, rows '' and char(0): live 2 groups, MV 1); P0 `SELECT t.i, u.w, COUNT(*) FROM t LEFT JOIN u ON t.g = 5 GROUP BY t.i, u.w`: DELETE FROM t leaves the group; P1 non-STRICT `a ANY`, `WHERE a = '5'`: MV [], live [1]; P2 HAVING on an aggregate with FILTER fails with raw "no such column: k0". Gates as before (ruff, pyright 0 errors, presubmit, readme, showcase --check, no-regex, SQLite pool, query_ast, 3.54 subset, full mutants once). Report <=12 lines: per item DONE/BLOCKED with SHAs, reproduced yes/no, perf table, refusal counts, TODO-ready text, branch head (git ls-remote).

### Work log, per item (claims of the review were UNVERIFIED until each was reproduced by a failing test)

1. P0 collation, commit 128ebe92. REPRODUCED on 1dcc0efa: `nc = i`, `nc IS i`, BETWEEN, CASE, SUM(nc = i), and `JOIN u ON t.nc = u.i GROUP BY t.k` (stale group after DELETE FROM u):
   16 failures of the new battery (9 pair comparisons, 5 positions, 2 joins) on the previous head, 0 now on 3.46.1 and 3.54.1. By construction: `carried(column)`
   returns `CarriedColumn(original, actual, collation)`; the rewrite names the collation (`COLLATE "<name>"`) on the converted operand when the comparison's
   collation (explicit COLLATE operand, else the left operand's, else the right's, else BINARY, seen through parentheses, unary plus and CAST) is not BINARY;
   a collation nested in another expression or in an IN list is not resolvable and is refused with a remedy. Battery: 360 comparisons over NOCASE/RTRIM/BINARY
   columns and explicit COLLATE operands in every position, joins, HAVING. 13 mutants.
2. P0 likely()/unlikely()/likelihood(), commit b1c6fbd9. REPRODUCED (`likely(g) = 5`, g TEXT '5': live [], MV [1]). `_TRANSPARENT_FUNCTIONS` is gone: probing every scalar
   function of `pragma_function_list` on 3.46.1 and 3.54.1 found none that keeps the affinity or the collation of its argument (also ifnull, coalesce, nullif, iif),
   so the allow-list is empty and a test asserts it for the whole engine list (a future SQLite that adds one fails loudly). Failing first: 6 failures on the old tree.
3. P1 write cost, commit 5e0c20bd. REPRODUCED: the IN-join `t JOIN u ON u.k IN (t.lo, t.hi)` costs 140,234 / 280,397 / 140,189 VM steps per t-side INSERT/UPDATE/DELETE at
   10k rows on 1dcc0efa against master 315 / 515 / 268; now 315 / 515 / 268 (equal to master). `_in` and `_between` keep the operand when the engine converts as the original
   does (`_value_converts_alike`), a BETWEEN is rebuilt only if a bound is rewritten, literals fold (5 -> '5', '5' -> 5, plain integers below 2**53 only). CORRECTION of the
   earlier claim "write cost unchanged": it was false for IN/BETWEEN comparisons; the GUIDE sentence on indexes now says which comparisons keep their index.
   Measured on 36 views, 150 writes per size (1k and 10k rows): total VM steps at 10k rows master 48,617,347 / b12b-before 49,958,516 (+2.8%) / after 48,917,676 (+0.6%);
   writes within 5% of master 130/150 -> 143/150; the 7 remaining are correctness-required conversions (g = 5, SUM(CASE ... '5'), nc = i, join u.n = t.g NUMERIC vs TEXT:
   1.6x-2.0x of a 150k-step write). Trigger bytes of the 36 views: master 326,073 / before 362,433 (+11.1%, max 1.48x) / after 330,281 (+1.3%, max 1.21x).
4. P1 `5.0 AS c` before 3.44, commit 9f846f7f. REPRODUCED on 3.37.2/3.40.1 (refused; 3.44+ accepted): a number with a point or exponent is a REAL leaf.
   P2 `x UNION ALL NULL` with `c IN (SELECT w FROM p)`: REPRODUCED on 3.37.2 and 3.40.1 (live [], MV [row]; 3.44+ correct). Cause: before 3.44 the column of a compound has
   the affinity of its FIRST arm (probe below) and the engine reports no type for BLOB columns and expressions alike. Fix by resolved source: the first arm decides (a BLOB base column
   is stored as is, anything else stripped); an untraced first arm is refused with the reason. (3.34.1 cannot be loaded by the repo python: it lacks sqlite3_deserialize.)
   SQLite versions: CI runs only what the runners bundle (ci.yml: CPython 3.12 with its bundled SQLite; ci-deferred.yml: CPython 3.13 on uv's managed 3.13.18 with SQLite >= 3.53
   (checked by MIN_BUNDLED_SQLITE) and CPython 3.14, plus the sqlite3mc and sqlean builds); no workflow pins an older SQLite. Covered by CI: >= 3.53 (3.53.1/3.54.1 here).
   [CORRECTED in round 4, after the fourth review: the per-PR SQLite job runs CPython with its bundled SQLite and logs 3.46.1 (run 51059309094); only the deferred CPython 3.13 row requires >= 3.53 (MIN_BUNDLED_SQLITE). So the per-PR gate covers 3.46.1, the deferred rows >= 3.53, and nothing in CI covers 3.37-3.44.]
   Covered only by my manual runs (repo venv python + LD_LIBRARY_PATH): 3.37.2, 3.40.1, 3.44.0 (result_affinity, trigger_affinity), 3.46.1 (the whole gate set), 3.54.1 (uv python 3.13).
5. Refusals, commits 9f846f7f, 51458f4f, a59600d5. Supported by construction: row values (`(a, b) = / <> / < / <= / > / >= / IS / IS NOT (c, d)` and `IN ((..), ..)` element by element,
   lexicographic for ordering, NULL result identical; against a subquery or of unequal size: refused with remedy), `r UNION ALL 0.0` (REAL leaf kept by a REAL column;
   `i UNION ALL 5.0` stays refused: an INTEGER/NUMERIC column converts it), `rowid UNION ALL rowid` (implicit rowid of a base table without such a column is an INTEGER leaf; a
   column called oid is the column), CTE column lists, `ANY` outside a STRICT table (NUMERIC: `_sqlite_column_affinity(declared, strict)`; this also fixes the "do not fix" item
   `a ANY`, `WHERE a = '5'`: MV [], live [1], which was the same root cause), `SUM(i COLLATE NOCASE = 5)` (the reader named no collation on an expression column;
   `_sqlite_collate_projection`). Still refused with a remedy: `i UNION ALL i + 1` (an expression arm under an INTEGER column is not provably stable). Regression found by the pool in my own change
   and fixed in 51458f4f: recursive CTEs (see decisions). Refusal counts: repo corpora (626 trigger-comparison selects, 387 collation selects, 24 loose and 7 strict shapes, 1,044 views): master 0,
   b12b-before 19 (13 + 6), after 0; the 12 views of the review's refusal list: master 0, before 8, after 1 (`i UNION ALL i + 1`). The reviewer's 6,000 generated views are not available to me: not measured.
6. Tests/mutants, commit 4da38bf0 (and the fixes above): BETWEEN upper and lower bound, COLLATE operand peel, float literal (INTEGER/NUMERIC), likely (item 2), USING, rowid:
   the three real gaps were masked by OR-ing two predicates in one select (the second hid the first): one predicate per select now. Decided with evidence: USING and rowid, see decisions.
   Full curated mutant list run once at the end.
7. This section; the 16 stale commit ids of the journal (10 of Round 2, 6 of Round 1/the reviewed head) were corrected in a separate commit by mapping each old id through its commit subject.

### Decisions (who: this agent; alternatives rejected)

* Row values: rewritten element-wise instead of refused. Rejected: keep refusing (the exact mechanism exists: SQLite compares each pair with its own affinity and collation).
* Recursive CTE: least fixed point of the leaves of its arms (own reference = leaves found so far, bounded at 6 rounds, else unknown). Rejected: exempt recursive CTEs (the earlier "unknown whole CTE"
  was accepted only by the single-leaf shortcut and diverged on 3.40.1: anchor INTEGER, recursive arm `t.g` TEXT); refuse every recursive CTE (master accepts them; suite 8 has 30).
* `||` is a STRING leaf (text whatever the operands). Rejected: EXPR (refuses `path || '/' || label` under a TEXT column).
* USING: first source for INNER/LEFT/NATURAL, every source behind RIGHT/FULL (found on 3.54.1 by the gates; my first decision, first source always, was measured on 3.46.1 only and was wrong
  there). Rejected: every source always (refuses `u JOIN t USING (k)` for nothing), first source always (diverges on 3.54.1).
* A single BASE leaf of another affinity than the column's is no longer "the column": rejected keeping the shortcut (it is what made the USING divergence possible).
* `rowid` in a join: qualified only (unqualified is ambiguous in SQLite); the implicit rowid is the fallback when the table has no column of that name.
* Old SQLite first arm (item 4): resolved source, not a text check on the SQL (no-regex rule).

### Probes (scratch in `~/.cache/matview-work/b12c-probe/`, deleted at the end)

* coll1.py: collation precedence of 360 operand pairs against the live view (3.46.1, 3.54.1). funcs.py: every `pragma_function_list` scalar function with the affinity and the collation of its argument.
* p3.py (3.37.2, 3.40.1, 3.44.0, 3.46.1): pairs of arms of a compound (`x`, `NULL`, `x + 0`, `i` INTEGER, `g` TEXT, x typeless) counting `c IN (SELECT w FROM p)` with x = 5, w TEXT '5'. On 3.37.2
  and 3.40.1 the column takes the affinity of its FIRST arm (`i | x` = 2 matches, `x | i` = 0, `NULL | x` = 1); on 3.44.0 `i | x` is already 0 and on 3.46.1 `NULL | x` and `x + 0 | x` are 0 too:
  the observation behind the fix of item 4.
* refs.py: the 12 refusal cases on master/before/after and on 3.37.2/3.40.1/3.44.0. corpus.py: refusal counts over the corpora. perf.py/perftable.py/bytes.py/trig.py: VM steps and trigger bytes.
* rc.py/rc2.py: the recursive and USING views on 3.40.1/3.46.1/3.54.1 against the live view.

### Lesson (retrospective)

Three of my own regressions were found by gates and not by the focused tests: a CTE column list (pool, suite 8), USING behind a FULL JOIN (3.54.1 subset), and the all-sources USING decision. Pattern: a
change in the tracer is validated on the focused tests only. Action taken: every tracer/storage commit is now followed by `test_matview_sync.py --suites 2-8` (1 min) and the 3.54.1 run of the two affinity
modules (35 s) before the commit, and engine-dependent decisions are measured on 3.46.1 and 3.54.1 before they are written down. Proposed for the project memory.

### Gates (real numbers)

On a fresh snapshot of the tree after a59600d5 (the later commit changes tests only; the two files it touches were re-run on every engine): ruff clean; pyright 0 errors;
scripts/test_presubmit.py 6 s; test_readme_examples 14 s; test_sql_construct_showcase 10 s; `sql_showcase.py --check` exit 0; no-regex guard 1 s; test_query_ast_fuzzer OK (1280 executed);
the SQLite pool (CI sqlite job step 12 command, 77 tasks) all ok, 571 s wall at `--jobs 2` (1141 s of task time; it failed twice on the way: suite 2-8 on my CTE column list, fixed in 51458f4f; the pytest tasks
failed with exit 127 only because my launcher lacked the venv on PATH, a harness mistake, not a test result); SQLite 3.54.1 (uv python 3.13): result_affinity 21 s, trigger_affinity 15 s, p1_user_view_indexes,
implicit_rowid, table_shapes OK; 3.37.2/3.40.1/3.44.0: result_affinity and trigger_affinity OK; full curated mutants 614/615 in about 12 minutes, then the survivor killed and re-run alone (1 mutant, 1 minute).
No test was re-run to get green: each failure was reproduced and fixed at its cause.

### Final report (verbatim)

```
Round 3 of fix/b12b: all 7 items DONE, one commit each (reproduced on the old tree by a failing test first: yes for 1-5; item 6 by the mutant harness).
1 DONE 128ebe92 collation kept by construction (explicit COLLATE operand, left, right, BINARY); 360-pair battery + positions + joins: 16 failures before, 0 after (3.46.1, 3.54.1). 2 DONE b1c6fbd9 no scalar function keeps affinity/collation (probed every pragma_function_list function on 3.46.1 and 3.54.1; allow-list empty, engine test).
3 DONE 5e0c20bd IN/BETWEEN/literals keep the original conversion: IN-join t-writes (10k rows) 140,234/280,397/140,189 -> 315/515/268 (master 315/515/268). 36 views x 150 writes: total VM steps at 10k master 48.62M / before 49.96M (+2.8%) / after 48.92M (+0.6%); writes within 5% of master 130 -> 143 of 150, the other 7 need the conversion (1.6-2.0x); trigger bytes before +11.1% (max 1.48x) -> after +1.3% (max 1.21x); the "write cost unchanged" claim was false for IN/BETWEEN and is corrected (journal, GUIDE).
4 DONE 9f846f7f `5.0 AS c` before 3.44 (REAL leaf; reproduced on 3.37.2/3.40.1) and P2 `x UNION ALL NULL` (before 3.44 the column has the first arm's affinity: resolved by the first arm's source, else refused with the reason; reproduced on 3.37.2/3.40.1). CI runs only bundled SQLite (per-PR 3.46.1; the deferred rows >= 3.53, + sqlite3mc, sqlean) [corrected in round 4: this said >= 3.53 for all of CI]; 3.37.2/3.40.1/3.44.0 (both affinity modules), 3.46.1 (all gates), 3.54.1 (subset) are my manual runs.
5 DONE 9f846f7f, regressions of mine found by the gates fixed: 51458f4f (recursive CTE: leaf fixpoint; `||` is text) and a59600d5 (USING behind RIGHT/FULL JOIN diverged on 3.54.1). Now supported: row values (element-wise), `r UNION ALL 0.0`, `rowid UNION ALL rowid`, CTE column list, non-STRICT ANY (NUMERIC; also fixes the "do not fix" `a ANY WHERE a = '5'`), SUM(i COLLATE NOCASE = 5). Still refused with a remedy: `i UNION ALL i + 1`. Refusals on 1,044 corpus views: master 0, before 19, after 0; the review's 12 cases: master 0, before 8, after 1; the 6,000 generated views are not available to me (not measured).
6 DONE 4da38bf0, d2b350c1: BETWEEN bounds, COLLATE peel, float literal, likely killed (OR-ed predicates masked them: one predicate per select); USING = first source, every source behind RIGHT/FULL; rowid: a column named oid is the column. Full curated mutants (--jobs 2, 12 min): 614/615, the survivor (numeric-conversion guard, unreachable after literal folding) killed by a new test, re-run alone.
7 DONE d7b0eae2 maps 16 stale ids (10 of Round 2 and 6 more) through their commit subjects; Round 3 journal in the last commit. Gates: ruff, pyright 0, presubmit 6 s, readme, showcase --check, construct showcase, no-regex, query_ast fuzzer (1280), SQLite pool 77/77 ok in 571 s, 3.54.1 and 3.37.2/3.40.1/3.44.0 subsets: all green.
TODO-ready (master too, not fixed): (a) text with an embedded NUL merges groups (`GROUP BY g`, '' and char(0): live 2, MV 1); (b) `SELECT t.i, u.w, COUNT(*) FROM t LEFT JOIN u ON t.g = 5 GROUP BY t.i, u.w`: DELETE FROM t leaves the group; (c) HAVING on an aggregate with FILTER fails with raw "no such column: k0"; (d) `i UNION ALL i + 1` refused; explicit COLLATE nested in an expression or an IN list refused; (e) before 3.44 a computed CTE column and a RIGHT/FULL USING column are refused (type not reported); (f) SQLite < 3.53 is not in the deferred CI and < 3.46 not in the per-PR one [corrected in round 4: this said < 3.53 for all of CI].
Lesson: three regressions of mine came from gates, not focused tests: run test_matview_sync --suites 2-8 and the 3.54.1 affinity modules before committing any tracer change.
```

## Round 4 (agent fix/b12b, 2026-12-22): fixes of the fourth independent review of 687eb9c0

### Brief (verbatim)

Fourth Opus review of fix/b12b 687eb9c0: SEND-BACK for 3 NEW wrong-result defects (the design still holds: generated views with wrong rows master 373, branch 22 of 12,000; claim 3 cost holds: IN/BETWEEN joins equal master, writes +3.6%, trigger bytes +2.3%, max 1.22x). Journal ~/.cache/matview-work/review-b12c-2026-12-22.md; scripts in ~/.cache/matview-work/review-b12c-scripts/ (generator + repros: reuse them as your regression battery). Reproduce each with a failing test first; continue on fix/b12b (rebase on current origin/master if moved; --force-with-lease only on your branch; NO git stash; touch no shared scratchpad files you did not create); one commit each:
1. P0 NEW (from 128ebe92): the COLLATE added to a rewritten comparison leaks into the enclosing expression. `t(id INTEGER PRIMARY KEY, nc TEXT COLLATE NOCASE, i INTEGER, g TEXT)`, rows (1,'a','a','abc'),(2,'a','a','ABC'): `SELECT CASE WHEN nc = i THEN g ELSE 'x' END AS c, COUNT(*) AS n FROM t GROUP BY 1`: live 2 groups, MV ('abc',2); `SELECT id FROM t WHERE iif(nc = i, g, 'x') = 'ABC'`: live [2], MV [1,2]; DISTINCT and NULLIF too; `iif(nc = i, 1, 0) = k` is now refused naming a COLLATE the user never wrote. Fix by construction: a rewritten comparison must produce a boolean-valued term whose collation cannot propagate to or from its surroundings (resolve how SQLite assigns collation to expressions: only operands that are column refs/COLLATE; wrap so the comparison result is not a collating operand, e.g. parenthesised CASE/IIF producing an integer), prove with a battery over CASE/iif/NULLIF/DISTINCT/GROUP BY/ORDER BY/IN/comparison-of-comparison positions on 3.46.1 and 3.54.1.
2. P0 NEW: once one comparison is rewritten the whole expression is re-printed by sqlglot, changing other parts. `t(id INTEGER PRIMARY KEY, g TEXT, x)`, INSERT (1,'abc','2024-01-02'): `SELECT id FROM t WHERE CAST(x AS DATE) = 2024 OR g = 5`: live [1], MV []. Affected: CAST to DATE, DATETIME, TIMESTAMP, TIME, BOOLEAN, BINARY, VARBINARY, STRING, BYTEA, JSON (JSON makes the user's INSERT fail), and log10, log2, mod. Root cause class (also recorded as pending TODO (a) 'sqlglot transpiles user CAST types in generated SQLite SQL'): the generated SQLite text must be FAITHFUL to the user's SQLite expression. Fix by construction: rewrite only the comparison nodes' text and print everything else via the SQLite dialect faithfully (use the original SQL text spans/the SQLite dialect round trip as the source of truth, never a transpiling printer) and test with a generated battery over every sqlglot-transpiled function/type (all types in CAST, log/mod/any function whose sqlglot SQLite spelling differs) combined with a rewritten comparison and without one; the reviewer's prototype ('replace only the rewritten text') passes all 9 mismatches.
3. P0 NEW (from 9f846f7f): `t(id INTEGER PRIMARY KEY, r REAL)`, `SELECT id, r AS c FROM t UNION ALL SELECT id, -0.0 FROM t`, INSERT (1,5.0): live -0.0, MV 0.0 (a signed literal arm). P2 NEW: a comparison nested as an operand of another multiplies trigger text ~5x per level (6 levels: 1.03 MB vs master 2.8 kB): bound it by construction (no duplication of operand text; use a CASE/WITH-free single-evaluation form or refuse beyond a bounded depth with a remedy).
4. Tests: 6 of the reviewer's 53 faults survive; real gaps: BETWEEN rewritten after another comparison (`i BETWEEN '1' AND '9' AND g = 5`), REAL arm under NUMERIC (`n UNION ALL r`), collation of a HAVING key (`GROUP BY nc, i HAVING nc = i`), and, before 3.44 only, a string arm under INTEGER; of the other two one is equivalent by reading, one undecided: kill the real gaps (test + curated mutant), decide the undecided with evidence. 1 master mutant is gone with its removed line (`sqlite-sargable-in-coalesce-dropped`): confirm it is truly equivalent now (state why in the commit body).
5. Docs/journal corrections: CI part of the SQLite-versions claim is wrong: the per-PR SQLite job logs 3.46.1 (run 51059309094); only the deferred Python 3.13 row requires >= 3.53: correct the journal and GUIDE; GUIDE still says row values `(a, b) = (1, 2)` are refused (they are supported now): fix.
6. Same-family findings from the review (master too; B12's P0 is only partly fixed): (a) ON conditions in the Tier 2 join key probe are not converted: `t(id INTEGER PRIMARY KEY, c INTEGER, b)`, `u(id INTEGER PRIMARY KEY, a REAL, b TEXT, d INTEGER)`, t (1,5,5), `SELECT t.b AS k, COUNT(DISTINCT u.d) AS n FROM t JOIN u ON t.c = u.d AND u.b = 5 GROUP BY t.b`, INSERT INTO u (1,5,'5',5): live (5,1), MV []; (b) row values in BETWEEN and CASE are neither rewritten nor refused: `(g, i) BETWEEN (5, 1) AND (5, 9)`, g TEXT '5', i 5: live [1], MV []; (c) generated column without a type, `g GENERATED ALWAYS AS (d) VIRTUAL`: `SELECT id, g || '' AS c` stays stale after UPDATE of d; `quote(g)` makes the UPDATE fail. Fix (a) and (b) by construction if they follow from the same mechanism (same battery, failing-first); (c) record as TODO-ready text unless trivial.
7. Provenance: append a "Round 4" section (this brief verbatim, probes, decisions with alternatives rejected, final report verbatim) in a separate last commit.
LESSON to apply this time (three rounds each found NEW defects in the rewrite): before reporting, run the reviewer's generator from review-b12c-scripts/ over >= 12,000 views x 18 steps on 3.46.1 and 3.54.1 (plus 1,500 on 3.40.1/3.37.2) and report new-vs-master mismatches = 0; run `test_matview_sync --suites 2-8`, the query_ast fuzzer and the full curated mutant list once. Gates as before (ruff, pyright 0 errors, presubmit, readme, showcase --check, no-regex, SQLite pool). Report <=12 lines: per item DONE/BLOCKED with SHAs, reproduced yes/no, generated-differential numbers (new vs master), perf deltas, TODO-ready text, branch head (git ls-remote).

### Work log, per item (claims of the review were UNVERIFIED until each was reproduced by a failing test)

Commits are in the order they were made, on 687eb9c0 (origin/master was 46118681 throughout: no rebase).

1. P0 collation leak, REPRODUCED (LEAK battery, 13 comparisons x 8 positions, failed before): fb2bb291. Resolved how SQLite assigns collation
   (`sqlite3ExprCollSeq`): an explicit COLLATE flags the node (EP_Collate) and the flag propagates to every ancestor (binary operators, function
   arguments, CASE lists, NOT); CAST and a unary plus pass the collation of their operand; only a scalar subquery stops it. So no wrapper of
   the comparison can hide a COLLATE that sits inside it. The rewrite therefore never names a collation of its own: the comparison is
   distributed over the conversion (`CASE WHEN c THEN +(a) = y ELSE x = y END`, the unary plus keeps the column's implicit collation and
   drops its affinity), and where both operands carry an explicit COLLATE the right one, which SQLite ignores, is dropped because a CASE would
   find it first.
2. P0 re-printing, REPRODUCED (22 groups of the reviewer's regeneration corpus differ with the old printer, 11+ views failed): 6b0efa0a. New
   module `matview/sqlite_expression.py`: a SQLite dialect for sqlglot whose parser keeps every call anonymous (`FUNCTIONS = {}`) and the CAST
   type as the user's tokens, and whose printer is the SQLite generator, so parse then print is the identity on what the rewrite does not
   touch. The reviewer's corpus: 16,463 expressions evaluated on 3.46.1, 0 differences (old printer 22 groups).
3. P0 -0.0, REPRODUCED: 3d636b23. A REAL column stores -0.0 as the integer 0 and reads +0.0, so the literal arm `-0.0` has no stable
   storage: its leaf is now an expression leaf (refused with the remedy of the other unstable arms); the integer `-0` stays an integer.
   P2 size, REPRODUCED (depth 1..6: 48 / 267 / 1,362 / 6,837 / 34,212 / 171,087 output nodes, 608 kB and 5 s at depth 6): 8a1a4ad9. A
   rewritten comparison repeats an operand 5 times, so nesting multiplies by 5. Bound: an operand of more than 400 nodes that the conversion would
   repeat is refused with a remedy (move it into a generated column or a subquery column). Depth 3 passes (operand 267 nodes), depth 4 is
   refused; 300 ANDs, 300 CASE branches and a 300-value IN list are not affected (they repeat nothing).
4. Tests: c88b6919. The four real gaps have a test and a curated mutant (killed): BETWEEN after another rewritten comparison, REAL arm under
   NUMERIC, collation of a HAVING key, string arm under INTEGER (both before and from 3.44: the unit test passes reports_blob). `coll-on-wrong-
   operand` is equivalent by reading and its line is gone since fb2bb291. `int-under-real` (undecided): an INTEGER arm under REAL is equivalent
   on 3.46.1 and 3.54.1 (`SELECT r FROM t UNION ALL SELECT 5` reads 5.0 from the live view, typeof real, and a REAL column stores 5.0), kept
   refused because the pairs were established only from 3.44; no test is added for a conservatism that is not required. The master mutant
   `sqlite-sargable-in-coalesce-dropped` is equivalent now: the COALESCE((key), NULL) existed because the store's key columns had no
   affinity; they have the view's, which is the probe key's; checked by putting the COALESCE back (the O(1) test and 40 trigger tests pass).
5. Docs: d0f31a41 (and da8c8505 wires the new test module into `make test` and the per-PR job: the readme guard `MakefileCoverage` failed
   without it). The CI part of the Round 3 versions claim was wrong (corrected in place above, marked): the per-PR SQLite job logs 3.46.1,
   only the deferred CPython 3.13 row requires >= 3.53 (MIN_BUNDLED_SQLITE), nothing in CI covers 3.37-3.44. GUIDE: row values are
   rewritten element by element, in comparisons, IN, BETWEEN and CASE; what the rewrite changes and what it refuses.
6a. ON conditions of the Tier 2 probe, REPRODUCED (reviewer's repro: live (5, 1), MV []; 3 of the 12 views failed before): f0d0313c. The
   trigger row is a derived table; measured on 3.46.1 and 3.54.1 inside a trigger, `j.b = 5` is false for a TEXT column b of
   `(SELECT NEW.b AS b UNION ALL SELECT b FROM u WHERE rowid = NULL) j` in either arm order. The ON conditions of the probe graph are now
   rewritten with the same mechanism (`_sqlite_exact_qualified_comparisons`, one core for the Tier 1 alias path and the Tier 2 probe). A
   condition that cannot be rewritten leaves the probe unscoped (all groups recomputed: exact). Four curated mutants, all killed (each builder
   reached by a different view shape, checked with a spy: the group probe by composite keys, the others by single keys).
6b. Row values in BETWEEN and CASE, REPRODUCED (6 selects failed): 5a95cee3. `_involves_row` now includes a tuple that holds a carried column, so
   the existing element-wise rewrite applies; a subquery bound is refused.
6c. Generated column without a declared type: TODO-ready (not trivial): see the final report.
7. This journal section, in the last commit.
8. FOUND BY THE LESSON BATTERY (not in the review), all REPRODUCED by a failing test first:
   - d82bc203: `(c, d) IS NOT (c, TRUE)` with `d INTEGER COLLATE NOCASE`: the element pair `d IS NOT TRUE` is the boolean test in SQLite
     (parenthesized or not: `5 IS NOT (TRUE)` is 0, `5 IS NOT 1` is 1), not the comparison with 1 that a row value makes. gen2 seed 45758
     (3.46.1; master was right). Elements TRUE/FALSE are now the numbers 1/0.
   - f19b60fc: the full mutant run found a mutant whose target test was deleted in fb2bb291 (the harness said "baseline did not pass"): a new
     test, and all mutants naming a test_sqlite_* target now resolve.
   - 335603b5: group keys evaluated on the trigger row were not converted: `CASE WHEN t.gt = 5 THEN u.k ELSE t.id END` (TEXT gt) on 3.54.1 seed
     21497 after the arm below was removed, and on master. Three places: the direct comparison of the key with OLD/NEW, the group probe, the
     update probe; one helper `_tier2_probe_sql` (which also does the ON conditions). The self-join probe needs none (its key is one bare
     BINARY column by an allow-list).
   - 3d37d233 -> 9237ae68 -> reapplied: the UNION ALL arm of the trigger row's derived table was removed (a mutant of it survived after 6a),
     the generator found the removal wrong on 3.54.1 seed 21497 (the arm gave INTEGER/NUMERIC columns their affinity, which hid the
     unconverted key above), the removal was reverted, the key fixed, and the arm removed again only after the full battery of both heads was
     identical (33,000 views, 0 differences). The first removal rested on 3,000 + 3 x 1,500 views that did not contain seed 21497: the lesson is
     that a sample of that size does not prove equivalence.

### Decisions (who: this agent; alternatives rejected)

* Collation of a rewritten comparison: never name one; distribute the comparison over the conversion. Rejected: an explicit COLLATE on the
  operand inside a wrapper (CASE, IIF, parentheses: the EP_Collate flag propagates through binary operators, function arguments, CASE
  branch lists and NOT, measured by the leak battery, so the wrapper does not stop it; only a scalar subquery does, which costs a subquery per
  row and per comparison); keep naming the collation and refuse the enclosing expressions that would see it (refuses valid views).
* Faithful text: a local SQLite dialect (parser keeps calls anonymous and CAST types as written, SQLite printer). Rejected: splicing the rewritten
  text into the original SQL by source spans (sqlglot nodes of this version carry no spans, and a span splice needs a second parser); fixing
  sqlglot's transpilation case by case (log, mod, every type: an open list, the review's own TODO (a)); keep printing with the transpiling
  generator and test a list of functions (a list is not a proof).
* Size: bound the operand that is repeated (400 nodes) and refuse above with a remedy. Rejected: a CASE/WITH single-evaluation form (a WITH
  or a subquery per comparison costs a row source per row in a trigger, and SQLite has no scalar let); a global cap on the text (refuses wide
  but harmless expressions, 300-value IN); a depth cap (the size of the operand, not the depth, is what grows).
* `-0.0` literal arm: not a stable value, so refused (an expression leaf). Rejected: storing the column without affinity (a REAL arm next to an
  INTEGER one would then lose its storage class on other values).
* Group probe ON conditions and keys: rewrite with the mechanism that exists; unresolvable means unscoped. Rejected: refuse the view
  (the live view's own evaluation is the exact fallback, and it costs only the recompute of the groups, not a refusal).
* The UNION ALL arm: removed twice, see 8. Final decision by comparing the full generated battery of both heads, not a sample.

### Probes (scratch in `~/.cache/matview-work/b12d-*`, deleted at the end)

* Nested comparison depth d (view chars / output chars / output nodes) on the Round 3 head: 1: 36/164/48, 2: 66/943/267, 3: 96/4,838/1,362, 4:
  126/24,313/6,837, 5: 156/121,688/34,212, 6: 186/608,563/171,087 (5.0 s). After the bound: depth 1-3 as above, 4 and more refused.
* Trigger row derived table (3.46.1 and 3.54.1): `(SELECT NEW.b AS b UNION ALL SELECT b FROM u WHERE rowid = NULL) j`, `j.b = 5` false for TEXT b
  in either arm order; plain derived/compound columns outside a trigger keep the TEXT affinity. For an INTEGER or NUMERIC column the arm did give
  the affinity (seed 21497).
* `5 IS NOT TRUE` 0, `5 IS NOT (TRUE)` 0, `5 IS NOT 1` 1, `(5,2) IS NOT (5, TRUE)` 1 (3.46.1, 3.54.1).
* Old SQLite: amalgamations 3.40.1 and 3.37.2 from sqlite.org, gcc -O1, LD_LIBRARY_PATH (3.54.1: uv Python 3.13).

### Lesson (retrospective)

Three rounds had each found NEW defects in the rewrite; this round the generator found two more after every focused test was green (the TRUE
element of a row value, the group keys of the Tier 2 probes), and one removal of mine (the UNION ALL arm) was wrong although a 3,000 + 3 x
1,500 view sample showed no difference. Rules kept: (1) a claim of equivalence needs the full battery of both heads compared view by view, not
a sample; (2) run the generator on the FINAL head after every change to the rewrite or to the trigger text, not once; (3) a mutant harness
that edits the tree in place must never run in the tree being edited (a concurrent run corrupted nothing here because it was noticed and
killed, but the full mutant run is now taken in a snapshot); (4) check that every mutant's target test still exists (a rename silently
turned a mutant into "baseline failed"); (5) a conversion by construction is applied at EVERY place the view's expressions are evaluated on
the trigger row (WHERE, ON, projections, group keys, probes), not at the ones that were found first.

### Gates (real numbers; head e6e3a163 for the code, the journal commit adds only this file)

* Generated differential (reviewer's generator, 18 steps per view, one process): master vs the final code, rows+error views / new rows or error
  vs master. 3.46.1, 12,000 views (seeds 1000-12999): master 479 (373 rows, 106 error) -> 121 (19 rows, 102 error), new 0; second generator,
  6,000 (40000-45999): 251 -> 65, new 0; 3.54.1, 12,000 (20000-31999): 485 (385 rows) -> 122 (22 rows), new 0; 3.40.1, 1,500: 56 -> 13, new 0;
  3.37.2, 1,500: 89 -> 53, new 0. "Any mismatch on a view clean on master": 3 filterplan on 3.46.1 (seeds 1710, 4537, 6869) and 1 on 3.40.1
  (1710): a compound with an INTEGER literal arm filtered by a text: the live view itself returns different rows with the filter pushed into the
  arms and behind a barrier, the MV equals the barrier plan (master equalled the pushed plan); the plan dependence is announced at registration
  (SQLITE_COMPOUND_AFFINITY_PLAN_DEPENDENT) and the policy is the open one of a3274fdb. Newly refused views: 450 / 240 / 464 / 181 / 160, 90%
  of them "a table column cannot hold what the view returns" (the compound arms of Round 2, with the remedy). The remaining rows (19, 9, 22, 3, 4) are wrong on
  master too; the five examined (3.46.1 seeds 3282, 9456, 12214, 12967, 3489) are embedded NUL in text, MIN of equal 5 and 5.0 (which one the engine
  returns depends on the scan order) and the spelling of a NOCASE group key; the others were not examined one by one (FULL JOIN USING and
  aggregates among them).
* The head with and without the UNION ALL arm: identical status and mismatch kinds on all 33,000 views above.
* Curated mutants, full list once, in a snapshot: 629/629 killed (the first full run on this tree found two not killed: the stale target and the
  arm mutant, both handled above).
* test_matview_sync --suites 2-8: 1,261 views, 15,492 assertions, 63 s. test_query_ast_fuzzer: OK. SQLite pool (the 78 tasks of the per-PR
  job, --jobs 1): 78 ok, 1,212 s. ruff, pyright 0 errors, presubmit, readme (with the Makefile guard), construct showcase, `sql_showcase --check`
  (regenerated: the lines of the arm leave docs/sql-showcase/06-customer_totals.md), no-regex guard: green.
* The three affinity modules and test_p2_window_partition_scoping on 3.54.1 (uv Python 3.13): OK; on 3.40.1 and 3.37.2 the affinity modules are OK
  (3.37.2: 4 skips for engine facts) and test_p2_window_partition_scoping fails the same tests as on the Round 3 head (pre-existing: the
  trigger-row derived table on those versions, TODO-ready below).
* Performance, final head vs master, 52 views x 1,000 and 10,000 rows (insert/update/delete of each table, VM steps): trigger text 1,133,332 ->
  1,156,548 bytes (+2.0%), write steps 34,630,184 -> 35,885,486 (+3.6%), 0 newly refused. One shape is O(rows) per write on the joined table:
  `t JOIN u ON t.g = u.k` (TEXT against INTEGER): u-write 220/470/230 steps (master, 10,000 rows) -> 280,190/420,430/140,220; same on the Round 3
  head. The conversion the original makes (the TEXT column compared as a number) cannot use an index on the TEXT column; master's O(1) was a wrong
  answer for '05' = 5. TODO-ready below.

### Final report (verbatim)

```
Round 4 of fix/b12b: items 1-6a/6b, 4, 5, 7 DONE, one commit each (all reproduced by a failing test first: yes; 6c TODO-ready). Head: see `git ls-remote origin fix/b12b` (journal commit last, on 687eb9c0; origin/master unchanged at 46118681, no rebase).
1 DONE fb2bb291 collation leak fixed by construction: the rewrite never names a COLLATE (comparison distributed over the conversion; SQLite propagates EP_Collate through operators/args/CASE/NOT, only a scalar subquery stops it); 13 comparisons x 8 positions battery failed before, 0 after on 3.46.1/3.54.1. 2 DONE 6b0efa0a faithful SQLite dialect (calls anonymous, CAST types as written): 16,463 expressions of the reviewer's corpus 0 differences (old printer 22 groups). 3 DONE 3d636b23 (-0.0 arm refused with remedy) + 8a1a4ad9 (operand >400 nodes refused with remedy; depth 1-6 growth 48->171,087 nodes, now depth>=4 refused, wide expressions unaffected).
4 DONE c88b6919 (4 real gaps: test + mutant, killed; int-under-real equivalent on 3.46.1/3.54.1, coll-on-wrong-operand gone; sargable-in-coalesce equivalent: re-added COALESCE passes) + f19b60fc (stale mutant target found by the full run). 5 DONE d0f31a41 (journal+GUIDE) + da8c8505 (new test module wired into make test/per-PR job). 6a DONE f0d0313c (ON conditions) + 335603b5 (group keys of the probes/direct OLD/NEW compare: same mechanism, found by the generator); 6b DONE 5a95cee3.
Found by the lesson battery, also fixed failing-first: d82bc203 `(c, d) IS NOT (c, TRUE)` (TRUE in a row element is the number 1, not the boolean test; gen2 seed 45758); 3d37d233/9237ae68/e6e3a163 the UNION ALL arm of the trigger-row derived table removed, reverted when seed 21497 failed, removed again once group keys were converted and the full battery of both heads matched (33,000 views, 0 differences).
Generated differential, final code, new rows/error vs master = 0 everywhere: 3.46.1 12,000 views master 479 -> 121 (rows 373 -> 19), gen2 6,000: 251 -> 65, 3.54.1 12,000: 485 -> 122 (rows 385 -> 22), 3.40.1 1,500: 56 -> 13, 3.37.2 1,500: 89 -> 53; 3 plan-dependent filterplan flips on 3.46.1 (seeds 1710, 4537, 6869; 1710 also on 3.40.1; compound with INTEGER literal arm, MV = barrier plan, master = pushed plan; policy open). Newly refused 450/12,000 (90% compound-arm affinity, with remedy).
Gates: mutants 629/629, sync suites 2-8 15,492 assertions, query_ast fuzzer, SQLite pool 78/78 (1,212 s at --jobs 1), ruff, pyright 0, presubmit, readme, showcase --check (regenerated 06-customer_totals), no-regex, affinity modules on 3.54.1/3.40.1/3.37.2.
Perf vs master (52 views x 1k/10k rows): trigger bytes +2.0%, write steps +3.6%, 0 newly refused; one shape O(rows) on the joined table: `t JOIN u ON t.g = u.k` TEXT=INTEGER u-writes 220/470/230 -> 280,190/420,430/140,220 steps at 10k (same on Round 3 head; master was wrong for '05' = 5).
TODO-ready: (6c) `t(id INTEGER PRIMARY KEY, d TEXT, g GENERATED ALWAYS AS (d) VIRTUAL)`, `SELECT id, g || '' AS c FROM t` (and quote(g)) stays stale after UPDATE of d (typed `g TEXT GENERATED ...` and `g AS (d)` are fine: the untyped GENERATED form is not recognized as generated by the introspection); the TEXT=INTEGER join cost above (needs an index on the converted expression); text with embedded NUL merges groups; MIN/MAX of equal 5 and 5.0 differs by scan order; NOCASE group key spelling after update; `LEFT JOIN u ON t.g = 5` DELETE leaves group; HAVING on FILTER aggregate "no such column: k0"; `i UNION ALL i + 1` and explicit COLLATE nested in expression/IN list refused; before 3.44 computed CTE column and RIGHT/FULL USING refused; trigger-row derived table and test_p2 random join key mix on 3.37.2-3.44.0; multi-word CAST type names (`UNSIGNED BIG INT`, `DOUBLE PRECISION`) rejected by the view parser; Postgres `_pg_group_scope_keys` ON/keys not examined; SQLite < 3.53 not in deferred CI and < 3.46 not in per-PR CI.
```

## Round 5 (agent fix/b12b, 2026-12-22): fixes of the fifth independent review of 8e0f2dba

### Brief (verbatim)

Fourth Opus review of fix/b12b 8e0f2dba: FIX-THEN-MERGE, three NEW wrong-result defects where master is right (fixes look local). Journal ~/.cache/matview-work/review-b12d-2026-12-22.md, scripts ~/.cache/matview-work/review-b12d-scripts/ (reuse as battery; claims UNVERIFIED until reproduced failing-first). Same rules as before (continue on fix/b12b, rebase if master moved, --force-with-lease only your branch, NO git stash, no shared-scratchpad deletions). One commit each. Repros use `t(id INTEGER PRIMARY KEY, flag INTEGER, x INTEGER, s TEXT)`, `INSERT INTO t VALUES (1,5,5,'5')`:
1. P0 operator precedence (3.46.1, 3.54.1): `SELECT id FROM t WHERE flag = x BETWEEN 0 AND 9` live [1], MV []; same for `flag = x IN (0, 1)`, `flag = x LIKE 1`; `flag <> x NOT IN (0, 1)` live [], MV [1]. SQLite reads `(flag = x) BETWEEN ...` but sqlglot parses `flag = (x BETWEEN ...)` and the rewrite converts sqlglot's operand. Affected unparenthesized: `= <> < >= (<= >)` before IN/LIKE/GLOB/BETWEEN, and LIKE/GLOB/BETWEEN before `<`/`>=`. By-construction fix: sqlglot's tree is NOT trustworthy for SQLite precedence: add a positive precedence-agreement guard (derive the SQLite binary-operator precedence table from the SQLite grammar docs/probes on 3.46.1+3.54.1, re-associate or refuse any chain whose sqlglot tree disagrees; every mix of two operators from the full operator set, unparenthesized, both orders) with an engine-probing test of the table, and extend the battery with unparenthesized mixes of ALL operator pairs.
2. P0 truth tests (both versions): `WHERE s IS NOT DISTINCT FROM TRUE` live [1], MV []; `flag IS DISTINCT FROM FALSE` with flag 'a' live [], MV [1]; `s IS TRUE COLLATE NOCASE` rewritten wrongly. Cover IS [NOT] TRUE/FALSE, IS [NOT] DISTINCT FROM, with/without COLLATE and parentheses, every operand affinity.
3. P0 3.54.1 only: `a(k INTEGER PRIMARY KEY, p REAL)`, `c(k INTEGER PRIMARY KEY, p INTEGER)`, `SELECT p FROM a FULL JOIN c USING (p)`, INSERT INTO c VALUES (1,5): live 5, MV 5.0 (NUMERIC too): `_STABLE_BASE["REAL"]` does not hold for USING columns on 3.54 (version-dependent); resolve by construction (store without affinity/read-time cast, or refuse USING over mixed-affinity columns with a remedy); per-PR CI is 3.46.1 only so add a test that probes the engine behaviour and fails loudly on a version where the assumption breaks.
4. Policy decision (mine): plan-dependent mixed compounds are ACCEPTED but must be ANNOUNCED: `SELECT i AS c FROM t UNION ALL SELECT 5 FROM u`: `c = '5'` returns nothing directly but 5 through a MATERIALIZED CTE/`LIMIT -1`; MV equals the barrier read; no diagnostic is emitted for a literal arm: extend `disagreeing_columns` (the SQLITE_COMPOUND_AFFINITY_PLAN_DEPENDENT note) to cover literal arms and test the note for each trigger shape (INTEGER literal, REAL literal, string literal, NULL, expression arms).
5. Refusals new vs master: 377/11,123 on 3.46.1 (265 clean on master; 87% compound/USING affinity), 434/11,192 on 3.54.1, 214/1,500 on 3.40.1; fix: `SELECT -q AS o, COUNT(*) AS c FROM t GROUP BY -q` with `q TEXT COLLATE NOCASE` is refused as "a matview defect" with no remedy (support it or give a precise remedy; never call a user view a matview defect); `i IN ()` and `(a, b) IN (VALUES ...)` are refused (support; `IN ((..),(..))` works); the remedy "a subquery column" for operands over 400 nodes does not work (fix the message: say generated column). Look again for exact mechanisms for the mixed compounds (the reviewer found none): if truly none, keep refusing with the remedy, record.
6. Tests: 45 faults, 31 killed; 3 real survivors: a quoted CAST type name (`CAST(1.5 AS "select")`), a comparison inside a CAST (`CAST(1 = 1 AS TEXT)`), the size bound in the TEXT conversion (exactly at 400 nodes); the rest showed no difference: decide each with evidence. FOUR master mutants are gone (three with the removed UNION ALL arm, plus `sqlite-sargable-in-coalesce-dropped`): for each state in the commit body why the property is covered/equivalent now, or restore a replacement mutant of the same property. The three affinity modules take 62 s: look for savings (share setup, parametrize in-process) without losing assertions.
7. Docs: TODO.md line 40 (P1 inner joins) is stale (repro passes on the branch; describes the removed arm): update it (this is the one TODO edit allowed to you; keep it minimal).
8. TODO-ready text only (master too; add to your journal): P0 an unused CTE filters the view: `WITH w AS (SELECT id FROM t WHERE id < 0) SELECT id FROM t` gives an empty MV; P1 `SELECT i, COUNT(*) = '1' AS d FROM t GROUP BY i` live 0, MV 1; P2 `INSERT OR IGNORE` of a wrong-typed value into a STRICT table raises IntegrityError once a view is registered; P2 exact O(log n) probe for TEXT=INTEGER join exists (`(CAST(t.g AS NUMERIC) = NEW.k OR t.g = NEW.k) AND <exact condition>` + index on `CAST(g AS NUMERIC)`: 285 vs 120,142 steps): record, not required now. (Check items 8's P0 CTE and P1 COUNT repros: if your mechanism fixes them by construction, fix them with failing-first tests.)
9. Provenance: "Round 5" section (this brief verbatim, probes, decisions with alternatives rejected, final report verbatim), last commit.
LESSON: four review rounds, each found new defects in this rewrite; the reviewer's generator is independent of yours. Before reporting: run the reviewer's generator (review-b12d-scripts/) over >= 11,000 views x 18 steps on 3.46.1 and 3.54.1 (+1,500 on 3.40.1) and show new-vs-master = 0, INCLUDING its parenthesize-everything and unparenthesized-operator-mix modes; run `test_matview_sync --suites 2-8`, the query_ast fuzzer, the full curated mutant list once, the SQLite pool. Report <=12 lines: per item DONE/BLOCKED with SHAs, reproduced yes/no, generated-differential numbers, refusal counts before/after, perf deltas, TODO-ready text, branch head (git ls-remote).

### Work log, per item (claims of the review were UNVERIFIED until each was reproduced by a failing test)

1. Operator precedence (7121d0aa). Reproduced on 8e0f2dba: 6 of 7 views of the brief registered and were wrong (`flag = x BETWEEN 0 AND 9`, `flag = x IN (0, 1)`, `flag = x LIKE 1`, `flag <> x NOT IN (0, 1)` ...). Cause confirmed: sqlglot ranks IN/LIKE/BETWEEN above `=` and `<` (and wraps `x NOT IN` as `NOT x IN`), SQLite groups all of `= <> IS LIKE GLOB BETWEEN IN ...` at one level to the left. Fix by construction: `SQLITE_PRECEDENCE` (levels of parse.y: OR 1, AND 2, NOT 3, the equality/pattern/range family 4, `< <= > >=` 5, `& | << >>` 7, `+ -` 8, `* / %` 9, `|| -> ->>` 10, COLLATE 11, `~` unary 12) and `require_sqlite_grouping`: every operator of sqlglot's tree must have, as an operand it does not enclose, only operators SQLite groups into it; a view that fails is refused with the remedy "parenthesize, or a generated column" (verified to register and to match). The table is not trusted: `PrecedenceTableTests` evaluates every pair of operators (34 binary operators, BETWEEN/NOT BETWEEN and the closed postfix forms, both orders, value grids) on the engine and checks both groupings against the table (0.6 s); `OperatorMixTests` evaluates 3,354 unparenthesized mixes before and after the rewrite on the engine (3,078 same, 189 refused, 87 invalid, 0 different; with the guard off 96 differ). Generated: 16,884 mixes before the guard: 894 differences and 531 parse crashes; after: 0 grouping differences, 1,611 refused.
2. Truth tests (66080644). Reproduced (both versions): `s IS NOT DISTINCT FROM TRUE` live [1], MV []; `flag IS DISTINCT FROM FALSE`; `s IS TRUE COLLATE NOCASE`. SQLite reads `x IS [NOT] TRUE|FALSE` (and `IS [NOT] DISTINCT FROM`), the keyword on the right through any parentheses and COLLATE, as a test of the truth of x: nothing is converted or compared by affinity or collation; `+TRUE`, `-FALSE`, `CAST(TRUE AS INTEGER)`, `NOT TRUE` are numbers (an ordinary comparison). `_is_truth_test` leaves it alone. TruthTestTests: engine facts + 3,080 expressions, none refused; TruthTestViewTests: 57 views, 20 fail on 8e0f2dba.
3. FULL JOIN USING (41933da4). Reproduced on 3.54.1 (`a.p REAL FULL JOIN c USING (p)`: live 5, MV 5.0; NUMERIC too). The merged column is COALESCE of its sources and no affinity converts the values; 3.54.1 reports the first source's declared type (3.46.1 reports none), so `_STABLE_BASE` (measured for compound arms) does not hold. A merged leaf is stable only for INTEGER/NUMERIC alike (`_MERGED_STABLE`), everything else is refused with the remedy (write COALESCE(a.p, b.p), or an ON join; verified exact). Test: 24 ordered pairs of REAL/INTEGER/NUMERIC/TEXT x FULL/RIGHT, on 3.54.1 20 are refused (16 before), the 4 new are REAL with INTEGER/NUMERIC; the remedy registers and is exact; 19 subtests fail on 8e0f2dba on 3.54.1; an engine-independent test pins the storage decision, so 3.46.1 CI fails if the rule is removed.
4. Plan-dependent compounds are announced (a5867d17). `_arm_affinity` gives each arm's affinity (a literal, an expression, an untyped column: NONE; NULL and merged leaves take no part); a column whose arms differ is announced whatever class the engine reports. Test: 10 shapes announced (INTEGER literal, REAL literal, string literal, expression arms, ...) and the engine must be plan-dependent on each (pushed-in filter vs LIMIT -1 barrier), 8 agreeing shapes not announced and the engine must agree; 9 of 10 announcements fail on 8e0f2dba.
5. Refusals (65b5a7af). `-q` with `q TEXT COLLATE NOCASE`: the collation of a column passes up through CAST, unary plus and parentheses and through no operator (sqlite3ExprCollSeq); key_collation passed it through unary minus, the store was declared NOCASE and the registration proof refused it as "a matview defect". Fixed in key_collation; the proof's refusal no longer blames the view and names a remedy per column. `i IN ()`: nothing is compared. `IN (VALUES ...)`: first rewritten as a list (the first version), then found different from a list for a REAL operand (see "Defects of the generated differential"), now refused there only. The 400-node remedy says "a generated column of the table" (a subquery column never helped) and a test registers that remedy and checks it exact. Mixed compounds: no exact mechanism exists (a stored column either converts a value, any declared affinity but BLOB/ANY, or has no affinity where the original's has the first arm's); they stay refused with the remedy.
6. Tests (3b776604). Faults 45 of the reviewer, run on this head: 35 killed, 9 survive, 1 no longer applies (af-disagree-off: the line moved; its mutant is `sqlite-compound-columns-of-one-affinity-are-announced`). The three real survivors are killed (CastTests, RewriteSizeTests at exactly 400/401 nodes for each place the rewrite copies an operand, including the TEXT conversion and the row comparison). Decisions for the others (evidence): bound-not-in-case and bound-not-in-between are equivalent: with the check removed 126 and 126 expressions of every operand kind give identical outcomes (the comparison the rewrite delegates to bounds the same operand); dist-binary-too, dist-converted-not-bare, without-collate-not-through-cast, dist-other-not-bounded: identical results on 90,000 random expressions with the line changed (not a proof; kept as unkilled, listed here); ex-function-parsers-known is equivalent (FUNCTIONS is emptied anyway), ex-cast-type-upper too (every type the grid writes has the type as its first token). The master mutants: `sqlite-sargable-in-coalesce-dropped` guarded the COALESCE wrapper that stripped the source affinity so that the backing index is used; the wrapper is gone (the trigger row is rewritten by `_tier2_probe_sql`) and its properties are held by `sqlite-tier2-probe-keeps-the-affinity-of-the-trigger-row` (affinity) and `sqlite-tier2-probe-recomputes-every-group` (index use: test_sqlite_tier2_join_writes_stay_o1_index_driven); the three UNION ALL arm mutants (arm dropped, arm scans the table, WITHOUT ROWID uses the rowid) are replaced by the same two since the arm no longer exists. 25 new mutants for the code of this round; every mutant of the catalog (133 that touch this branch's changes) killed. The three modules: 75 s serial on a loaded machine (31.8 + 32.8 + 10.5), they are three tasks of the SQLite pool and run in parallel; the slowest tests are hypothesis tests whose cost is the registration of each example (0.16 s per example, 60 examples): no assertion could be dropped for a saving, nothing changed.
7. TODO.md (3b776604): the inner-join affinity entry is deleted (its repro passes: master [] vs live ('x', 1); branch ('x', 1)); `InnerJoinAffinityTests` pins it, and the randomized differential `test_sqlite_random_join_key_collation_and_affinity_mixes_match_live_view` now generates inner-only joins too (passes).
8. TODO-ready text below. Checked on the head and on master: P0 CTE and P1 COUNT repros fail on both; this branch's mechanism does not touch them (not fixed by construction, left as TODO text as asked).

### Defects of the generated differential (not in the review; found by running the reviewer's fast.py/fast2.py on the head 65b5a7af, all fixed in 3b776604, each with a test that failed before)

- `CASE NOT x WHEN v` was printed `NOT x = v` (= `NOT (x = v)`): the rewrite moved an operand under a new operator and sqlglot prints without SQLite's grouping; also when text was printed mid-rewrite and parsed again. `print_expression` encloses by the same precedence table (`enclose_by_sqlite_precedence`).
- sqlglot adds parentheses of its own where it ranks operators otherwise (`a = x NOT BETWEEN l AND h IS 1`): the guard took them for the text's; they are marked `synthesized` and looked through.
- sqlglot reads an operator word after an operand it cannot place as a column (`x BETWEEN a IS -1 AND c` -> `AND IS - 1 AND c`): refused.
- A COLLATE inside a row value or a BETWEEN bound reaches the expression around the rewritten comparisons (`NEW.g <= printf('%s', (NEW.i, NEW.nc COLLATE NOCASE) <> ...)`): refused there.
- The integer literal folded to text/number lost its COLLATE (`rt = 5 COLLATE NOCASE` -> `rt = '5'`).
- A REAL operand against VALUES / a row list: the engine converts '9007199254740993' to the float there, to the integer elsewhere: refused (`(NEW.r, 5) IN ((0, 5), ('9007199254740993', 5))` was also wrong on 8e0f2dba).
- fast.py "stored" mode: one difference in 30,000 (`NEW.inc = NEW.n`) is a harness artifact (columns with collations declared as stored columns of an expression, which have none): not a defect of the product.

### TODO-ready text (not added to TODO.md: the brief allows one edit)

- P0 An unused CTE filters the view (master and branch): `CREATE TABLE t(id INTEGER PRIMARY KEY, i INTEGER)`; view `WITH w AS (SELECT id FROM t WHERE id < 0) SELECT id FROM t`; INSERT (1, 1): live [1], MV []. SQLite 3.46.1. Expected: the view is maintained as the live one, or refused.
- P1 `SELECT i, COUNT(*) = '1' AS d FROM t GROUP BY i`: live 0, MV 1 (master and branch): the comparison of an aggregate with a text literal is evaluated by the maintenance with another affinity (COUNT is stored in an INTEGER column).
- P2 `INSERT OR IGNORE` of a wrong-typed value into a STRICT table raises IntegrityError once a view is registered (the ignore of the base statement is lost through the triggers).
- P2 An exact O(log n) probe for the TEXT = INTEGER join exists: `(CAST(t.g AS NUMERIC) = NEW.k OR t.g = NEW.k) AND <exact condition>` with an index on `CAST(g AS NUMERIC)`: 285 vs 120,142 steps (reviewer's measurement; not reproduced here).
- P2 New refusals of this branch with an exact alternative not yet built: row value IN VALUES/list with a REAL operand; an explicit COLLATE inside a row value or a BETWEEN bound next to a carried column; `CAST(x AS )` with an empty type; unquoted operator words read as names by sqlglot. Each is refused with a remedy (parenthesize / generated column / write the collation outside).

### Decisions, with the alternatives rejected

- Precedence: refuse (guard on the edges of sqlglot's tree against the table of the engine) instead of re-associating. Re-associating means rebuilding the tree by SQLite's grammar for every expression the rewrite touches: a second parser whose own errors are silent wrong results. The guard fails closed, costs 1,611 of 16,884 generated unparenthesized mixes, and the remedy (parentheses) is one the user can apply. The table is probed on the engine in a test, so a version that groups otherwise fails loudly. Rejected: patching sqlglot's parser (not ours; versions differ 30.x); testing only the pairs that failed (the reviewer's lesson: all pairs, both orders, three-operator chains too).
- Parentheses sqlglot synthesizes are not the user's: they are marked at parse time and looked through, otherwise a view the engine groups as the user wrote it is refused (or worse, accepted on a grouping nobody wrote). Rejected: comparing printed text with the source text (a text classifier; forbidden).
- Printing: `print_expression` encloses by the table on a copy. Rejected: enclosing only at the end of the rewrite (text printed mid-rewrite and parsed again was unfaithful; the generated differential found `CASE NOT x WHEN v`).
- Truth tests are not comparisons: nothing to convert, nothing to refuse. Rejected: refusing them (a supported shape with an exact, trivial reading).
- Merged USING column: refuse REAL/TEXT/BLOB/NONE combinations with a remedy. Rejected: a CAST reader (CAST converts 5 to 5.0 as the REAL affinity does); stripping the affinity of the store (the live value of the first source then differs on 3.46.1 where the engine reports none); keeping `_STABLE_BASE` (version dependent: 3.54.1 types the column as the first table's). The test of the engine behaviour is in the module; per-PR CI runs 3.46.1 only, so the engine-independent test pins the storage decision.
- Plan-dependent compounds stay accepted and are announced (owner's policy); mixed compounds stay refused with the remedy: no stored column exists that holds, unchanged, what the original returns (any affinity but BLOB/ANY converts a value; none loses the first arm's affinity).
- Collation leaks (row value, BETWEEN bound, explicit COLLATE in a conversion): refuse. Rejected: moving the COLLATE out (changes which side the collation applies to in the engine's own rule: the first operand with a collation wins).
- `IN (VALUES ...)` with a REAL operand: refuse; list form for the others. Rejected: always list (differs for REAL: the engine converts text to the float in subquery form only).
- Survivors: equivalence needs evidence: 126 candidate expressions each for the two bound-not-in-* mutants with identical outcomes; four mutants with no difference in 90,000 random expressions are listed, not called equivalent.

### Lesson (retrospective)

Four rounds of review found defects in this rewrite that its own tests did not; the reviewer's independent generator finds them, and so did the generated differential (`fast.py`/`fast2.py`: expressions rewritten for the engine and evaluated on the engine) which found 12+ in the code the fourth review had passed, none of them in the review. The families repeat: where the rewrite moves an operand under another operator, where it relies on sqlglot's tree as SQLite's, and where a COLLATE/affinity crosses a boundary. Proposal (recorded, not done here): run a seeded slice of the expression-differential in the per-PR gate (it is the one check independent of the tests' author), and keep the all-pairs operator table test as the template for any guard that rests on a table.

### Probes and artifacts

Scratch (all deleted at the end): ~/.cache/matview-work/b12e-* (worktrees of the branch, master and 8e0f2dba, a Python 3.13 venv with SQLite 3.54.1, SQLite 3.40.1 built from source, copies of the reviewer's scripts, snapshot copies for the pool and the mutants). The reviewer's scripts were copied, never modified.

### Gates (real numbers; all on the rebased tree, head before this journal c4eb5a4d, onto master 4df13216)

- Generated differential of the reviewer's generator (fz.py: 6,042 views x 18 steps; fz2.py: 5,081 views x 18 steps with the parenthesize-everything and unparenthesized-chain modes; 11,123 views per version), branch vs master, run before the rebase on the code of this round (the rebase brought no SQLite change):
  - SQLite 3.46.1: branch ok 9,730, refused 1,148, wrong 245; master wrong on every one of those 245 (new wrong results vs master: 0; new crashes 0). Refused where master was ok: 307 (reviewer on 8e0f2dba: 377).
  - SQLite 3.54.1 (Python 3.13.18, sqlglot 30.33.0): branch wrong 223, all also wrong on master (new wrong: 0); refused where master was ok: 340 (434 on 8e0f2dba).
  - SQLite 3.40.1 (built from source): 1,500 views (1,000 + 500): wrong 12, all also wrong on master (new wrong: 0); refused where master was ok: 145 (214 on 8e0f2dba).
  - The new refusals of 3.46.1 (fz): 108 "a table column cannot hold what the view returns" (mixed compound/USING affinities: no exact mechanism, remedy given), 14 merged USING columns, 25 comparisons the rewrite needs an affinity for, 13 precedence (parenthesize). Also pairs.py (the reviewer's 8,512 operator pairs): 6,856 same, 928 refused, 728 invalid, 0 different.
- SQLite pool (the 78 tasks of the sqlite job of ci.yml, `--jobs 2`, in a copy of the tree): all 78 ok; wall 825 s for 1,649 s of task time on a loaded host (the three affinity modules 28 s, 27 s, 19 s). Includes test_matview_sync suites 1, 2-8, 9-13/unit, 12 (two shards), the query_ast fuzzer and materialization tests, test_no_regex_sql_parsing, test_readme_examples, sql_showcase.
- The pool on the rebased tree found one failure: master's three `expectedFailure` affinity tests (fix/b11) pass here (unexpected success): the markers are removed (c4eb5a4d).
- Mutants: 669/669 curated mutants killed (full list, once, in a copy; 133 touch this branch). Two of the new mutants were first reported "not killed" because the mutated code printed a syntax error (an error is not an assertion in the harness): the test reports the engine's rejection as a difference (a8fe975b).
- The three affinity modules on 3.54.1: 48, 50, 22 tests ok; on 3.40.1: ok (2 skipped); on 3.46.1: ok.
- ruff clean; pyright 0 errors; `scripts/sql_showcase.py --check` exit 0.
- Cost, reviewer's perf2.py (128 view shapes x 1,000 and 10,000 rows, progress-handler steps): versus 8e0f2dba 0 differing measurements (identical trigger bytes and steps: this round changes refusals and printing only); versus master: write steps +0.1% in total, trigger text +4.6%; shapes whose writes are more expensive than master's are the TEXT = INTEGER/untyped-column joins (e.g. `t.g = u.k`: 241 -> 14,228 steps at 1,000 rows), where master's probe converts the trigger row with the wrong affinity (the P0 wrong results of earlier rounds); the exact O(log n) probe is recorded above (P2).

### Final report (verbatim)


1. Precedence (7121d0aa) DONE, reproduced yes (6 of 7 views wrong on 8e0f2dba): positive guard `require_sqlite_grouping` against the engine-probed table `SQLITE_PRECEDENCE`; all operator pairs both orders + 4,000 chains of three; refused with a remedy, never re-associated.
2. Truth tests (66080644) DONE, reproduced yes (both versions): `IS [NOT] TRUE/FALSE`, `IS [NOT] DISTINCT FROM` left alone; 3,080 expressions + 57 views (20 failed before).
3. FULL JOIN USING (41933da4) DONE, reproduced yes on 3.54.1: merged REAL/TEXT/BLOB/NONE columns refused with a remedy (COALESCE / ON join); engine-independent test pins it for the 3.46.1 CI, 3.54.1 probe test.
4. Plan-dependent compounds announced (a5867d17) DONE: literal, expression, string, NULL arms; 9 of 10 announcements failed before.
5. Refusals (65b5a7af) DONE: `-q` NOCASE supported (collation passes no operator), `IN ()` and `IN (VALUES ...)` supported (REAL operand refused), no more "matview defect", remedy says generated column; mixed compounds: no exact mechanism, refused with remedy (recorded). Refused where master was ok: 3.46.1 307 (was 377), 3.54.1 340 (434), 3.40.1 145 (214).
6. Tests (3b776604, a8fe975b) DONE: 3 survivors killed, 133 mutants cover this branch, 669/669 curated killed; the four lost master mutants replaced by two (tier2 probe); affinity modules 28+27+19 s in the pool, no assertion-preserving saving found; 12 further wrong results found by the generated expression differential and fixed (3b776604).
7. TODO.md inner-join entry removed (3b776604); the rebase also needed c4eb5a4d: master's three expectedFailure affinity tests now pass.
8. TODO-ready text in the journal; the CTE and COUNT repros fail on branch and master (not fixed by this mechanism).
Generated differential (11,123 views x 18 steps per version, parenthesized and unparenthesized modes): new wrong results vs master 0 on 3.46.1 (245 wrong, all also wrong on master), 3.54.1 (223) and 3.40.1 (1,500 views, 12). Pool 78/78 ok (825 s), matview_sync 2-8 ok, query_ast ok. Perf: 0 difference vs 8e0f2dba; vs master writes +0.1%, trigger text +4.6%.
Branch head: see git ls-remote (journal commit last).

## Round 6 (agent fix/b12b, 2026-12-24): fixes of the fifth Opus review of fb1353c7 (FIX-THEN-MERGE, three new wrong-result classes)

### Brief (verbatim)

> Resumed after the owner's pause. Fifth Opus review of fix/b12b fb1353c7 (PARTIAL): FIX-THEN-MERGE, 3 NEW wrong-result classes right on master (3.46.1, 3.54.1, 3.40.1). Journal ~/.cache/matview-work/review-b12e-2026-12-22.md, scripts+results ~/.cache/matview-work/review-b12e-scripts/ (reuse as battery; claims UNVERIFIED until reproduced failing-first). Master is 56f1f89c (docs-only since 4df13216: rebase if needed, --force-with-lease only your branch, NO git stash, shared-scratchpad hygiene, nice -n 15). Tables `t(id INTEGER PRIMARY KEY, ...)`. One commit each. N1 `a TEXT, b INTEGER`: `SELECT id FROM t WHERE a IS (b IN ())`, INSERT (2,'abc',1): live [2], MV []: SQLite treats `x IS (...)` as a truth test; `_is_truth_test` misses it (cover every parenthesized/IN/NOT IN/EXISTS/CASE/... right operand of IS [NOT] and IS [NOT] DISTINCT FROM). N2 `a TEXT, x, b INTEGER`: `WHERE (a, b) IN ((7, 0), (x, 0))`, INSERT (1,'7',5,0): live [], MV [1]: the last row's affinity decided in the cases tried; `_row_in` lacks the refusal `_listed` has: derive by construction from the engine's rule for row-value IN lists (probe) and test every row-list shape. N3 `a INTEGER`: `SELECT a, COUNT(*) AS c FROM t GROUP BY a HAVING COUNT(*) = CAST('1' AS STRING)`, INSERT (1,1): live [(1,1)], MV [] (JSON too; DATE etc. also wrong on master: fix if the same mechanism, else record). Also: the precedence guard over-refuses `f = NOT d` (parentheses fix it): make the guard exact for that case (NOT as a prefix operator has lower precedence than comparison only in some positions: probe) or keep the refusal with a precise remedy; remedy text is wrong for `b IN (VALUES (a))` and for REAL against VALUES (CAST is refused too): fix the texts and verify each remedy registers exactly. Two real surviving faults: dropping the COLLATE refusal on a BETWEEN low bound, and `_numeric` losing a string literal's COLLATE: tests + curated mutants; the review did not check 12 faults (merged REAL/BLOB/RIGHT, announcements, others), the repo-corpus refusals vs master (62 recorded, not compared), curated mutants, SQLite pool, runtime, virtual tables, bound parameters, user-index reads: run and report them. pyright showed 273 errors in the reviewer's worktree vs 264 on master (he had no matching venv): run pyright with `/home/cafxx/matview/.venv/bin/pyright --pythonpath /home/cafxx/matview/.venv/bin/python` and confirm 0 errors. Cost decisions (mine): keep the key-mix correctness cost; DO implement the cheap exact probe for TEXT=untyped keys: `t.g = NEW.x AND typeof(NEW.x) NOT IN ('integer','real')` (30,013 -> 28 steps, no new index, exact on 49 keys) with the numeric=text join (needs a user index: 119,811 -> 306 with it) left as TODO + a diagnostic that tells the user which index to create; measure writes before/after on >= 40 views. Embedded-NUL group key (seed 113547) is master-wrong: TODO-ready only. Provenance: "Round 6" section in docs/provenance/journal/2026-12-22-b12-sqlite-affinity.md (brief verbatim, probes, decisions with alternatives rejected, final report verbatim) as last commit. LESSON as before: before reporting, run the reviewer's generators (review-b12e-scripts/ and review-b12d-scripts/) over >= 11,000 views x 18 steps on 3.46.1 and 3.54.1 (+1,500 on 3.40.1) and show new-vs-master = 0, plus `test_matview_sync --suites 2-8`, the query_ast fuzzer, the SQLite pool, the full curated mutant list once. Report <=12 lines: per item DONE/BLOCKED with SHAs, reproduced yes/no, generated-differential numbers, refusal counts before/after, perf deltas, TODO-ready text, branch head (git ls-remote).

Rebased first onto master 56f1f89c (55 commits replayed) and, after the gates had started, again onto master 1fc64587 (sql_frontend.py, pg_statement.py, +53 mutants; 66 commits replayed, conflicts only at the end of mutation_testing.py; all SHAs below are those after the second rebase). First rebase ( one conflict, TODO.md: master had added a sub-bullet "Read-path cost of the same BLOB key (hunt 2026-12-24 ...)" under the entry of the SQLite column-affinity P1 that this branch deletes; the whole entry was deleted, and the sub-bullet was checked, see item 9).

### Work log, per item (each claim of the review was UNVERIFIED until reproduced; every fix has a failing-first test and curated mutants that are killed)

1. N1, `f1444c77`. Reproduced (live [2], MV []). Engine rule probed on 3.46.1 for every right operand of IS [NOT] and IS [NOT] DISTINCT FROM: the parser turns `y IN ()` and `y NOT IN ()` into the constants 0 and 1 and reads them as the keywords, so `x IS (y IN ())`, `x IS ((y NOT IN ()))`, `x IS (y IN ()) COLLATE c` are truth tests, like TRUE and FALSE; `NOT (y IN ())`, `NOT y IN ()`, `NOT y NOT IN ()`, `NOT 0`, EXISTS, CASE, `1=1`, numbers and `y IN (SELECT ..)` are ordinary operands. sqlglot's tree for `(b NOT IN ())` (postfix NOT) and `(NOT b IN ())` (prefix NOT) is identical, so the parser marks the postfix Not (`POSTFIX_NOT`) and the printer writes the marked node as written. Tests: TruthTestOperandTests (engine facts and oracle), TruthTestViewTests. 4 curated mutants.
2. Guard over-refusal of `f = NOT d`, `576c235b`. Probed: a prefix NOT as the right operand of a Binary operator is read the same way by SQLite and sqlglot (NOT takes everything to its right that binds tighter), so it is not a misgrouping; limited to Binary operators (a BETWEEN bound is not: sqlglot reads `x BETWEEN a NOT NULL AND b` with a bogus tree; the first version of the exemption let `BETWEEN NEW.x NOT NULL AND NEW.g` through, 3 differences, found by the oracle test, restricted), to the unmarked prefix Not, looking through sqlglot-synthesized parentheses (`g IS NOT NOT x`). 4 curated mutants.
3. N2, `606d000c`. Reproduced. Engine rule (probe): a list of row values is a compound select of VALUES and every row is compared by the affinities of the LAST row's elements. `_row_in` now refuses what `_listed` refuses (a row with an element that has an affinity of its own). Tests: InListTests row-list shapes, RowListViewTests. Cost: 84 of 11,500 generated views are refused that the previous head registered (all `needs the affinity`), see Gates.
4. N3, `0dbfec73`. Reproduced (live [(1,1)], MV []). Root cause is not in the HAVING filter (it is printed as written: `= +(CAST('1' AS STRING))`) but in the reader view: `build_create_view_sql` re-read where_sql and the select expressions with sqlglot's SQLite, which reads the type of a CAST as its own and prints it (STRING became TEXT; DATE, DATETIME, TIMESTAMP, TIME and JSON became calls of functions; BYTEA and BINARY became BLOB). The same mechanism as the DATE case of the review (master is wrong for all of them): one defect, fixed for all 23 type names that the test registers (UNSIGNED BIG INT is not read by sqlglot at all: refused, not wrong). Tests: ReaderFilterCastTests. A side effect: seed 276 of the generated battery was refused by the previous head with a spurious "stored TEXT, view NUMERIC" (the same re-reading) and is now registered, where it shows the embedded-NUL defect that master has too.
5. Remedy texts, `b24f96c6`. `AffinityUnresolved` carries a remedy where there is a specific one: the comparisons written out (`gi = gx OR gi = gt`, `(gt, gi) = (7, 0) OR (gt, gi) = (gx, 0)`, `gr = 5 OR gr = '5'`), each of which registers and equals its own live view (RemedyTests, 5 refusals; failed before for all). The general remedy ("a literal, a column of the same table or CAST") stays where it is right. Caveat stated in the message: a written-out row list compares each row by its own affinities, which the engine's IN does not (item 3), so the remedy is another view, not the same.
6. Surviving faults, `f9778672`. Both were real test gaps (the product code was right): BetweenCollationTests and ExplicitCollationTests lacked the outer comparison that makes a leaked or lost COLLATE visible (`(g BETWEEN 'a' COLLATE NOCASE AND 9) || 'A' IN ('1a','0a')`, `(i = '5' COLLATE NOCASE) || 'A' = '1a'`); 2 curated mutants of the review's faults, killed.
7. TEXT=untyped key probe, `47f9161f`. The join `t.g = u.x` (t.g TEXT, u.x untyped) was probed as `+(t.g) = NEW.x` (no index). Now `t.g = NEW.x AND typeof(NEW.x) NOT IN ('integer','real')` where only whether the expression is true is used (a conjunct or disjunct of a join or WHERE condition: `exact_comparisons(condition=True)`, asked for by the join delta's WHERE conditions and the Tier 2 ON conditions): in a value or under NOT the guard turns NULL into false (the NOT (t.g = u.x) view with a NULL t.g kills it). Measured with the reviewer's pf.py (3,000 rows, 61 views of 48 shapes x affinity pairs): 12 writes of 4 views change (text=none, none=text, none=nocase, nocase=none), each from 12,000-57,000 steps to 125-285; every other write of every view is identical; sum over all writes 8,369,661 -> 8,015,760 (master 2,894,019: the key-mix correctness cost stays, by decision); trigger text +1,232 bytes of 886,892. TextKeyProbeCostTests (10,000 rows, 11 keys x insert/update/delete <= 600 steps, was 40,000-120,000; 10 condition shapes exact). The index diagnostic for the numeric=text join was NOT added: measured with an index on CAST(g AS NUMERIC) the insert stays 140,218 steps (same as without), so the advice would be false until a probe form uses it (TODO-ready below).
8. `- ~ ~ b = a`, `df64678b`. A raw ParseError of the rewrite (it prints `~ ~b` as `~~b`, which sqlglot's tokenizer reads as the PostgreSQL LIKE operator): the inner ~ of a chain is printed in parentheses. UnaryChainTests (144 valid expressions). Master registers it (the reviewer found it wrong there; my probe on `WHERE - ~ ~ b = a` gave the same result as the live view on master and on this branch: the wrong result is not reproduced by me).
9. Read-path cost of the BLOB key (TODO.md sub-bullet of master, hunt 2026-12-24), `0c14695c`: resolved by this branch (the store's key column has the view column's affinity). Measured on the showcase view at 20,000 rows: master SCAN of the store, 114,831 VM steps; this branch SEARCH USING PRIMARY KEY, 267 steps; ReaderJoinReadCostTests fails on master and passes here.
10. Twelve faults of the review that it did not check (faults6.py, the three affinity modules, failfast): killed 8 (merged-real-int-ok, merged-right-join-off, announce-literal-off, announce-string-off, neg-collation, reader-filter-off, any-nonstrict-blob, tier2-key-unrewritten); survived 4: merged-blob-int-ok (`d266cb29`: BLOB column added to the merge test, mutant killed), announce-merged-too and announce-unknown-off (`46baae1d`: tests and 2 mutants, killed; they change an announcement, not a result), rowid-not-carried (not pinned: 4 views over rowid/oid/_rowid_ with WHERE = / IN / BETWEEN against string literals on 3.46.1 give the same result with the fault, because the engine gives NEW.rowid the INTEGER affinity itself: probably equivalent, no test added).
11. Repo-corpus refusals vs master (hkc.py over the 118 recorded modules): of the 62 recorded refusals, 22 are ParseError of the same unknown functions on master and head (CHARINDEX, IF ...); of the other 40, 36 register on master and are refused on head, 2 are refused on both and 2 register on both (the N3 mechanism). Whether master is wrong for each was NOT established: a random differential (hkm.py, 4 seeds x 40 statements over a pool of 15 mixed storage-class values) found master wrong for 1 of the 38 that register there only (`WHERE gx BETWEEN 0 AND 9 >= gt`); the shapes are the ones the affinity tests refuse on purpose with deterministic counterexamples (compound select affinity, RIGHT JOIN USING, comparison precedence), so over-refusal is not shown, but it is not excluded either.
12. Virtual tables, bound parameters, user-index reads (ext.py, random DML over a pool of 15 values, 8 views x 3 seeds each): FTS5 source: refused on master and head with the engine's OperationalError "cannot create triggers on virtual tables" (not an UnsupportedMaterializedViewError; the same on master). Bound parameters in the DML (every value bound with `?`): head 24/24 equal to the live view, master 11 of 24 wrong. Base tables with 9 user indexes (NOCASE, partial, expression, covering, unique): head 24/24 equal, master 9 of 24 wrong. Bound parameters in the view definition were not probed (a `?` in CREATE VIEW is not valid SQL for a view).
13. Sensitivity after the probe, `f63f8924`. The full curated mutant run found `sqlite-trigger-operand-keeps-its-affinity-when-converted` alive (killed at the end of round 5): the join of its test is now written by the TEXT key probe (item 7) and never reaches the unary plus the mutant removes; the test gains the same join under NOT (where the probe is not written), killed again. A new fast path had made an older test insensitive; only the full run showed it.
14. pyright (`/home/cafxx/matview/.venv/bin/pyright --pythonpath /home/cafxx/matview/.venv/bin/python`): 0 errors, 0 warnings (the reviewer's 273 vs 264 came from a worktree without the matching venv).

### Not done (non-blocking items of the brief, recorded)

- `x NOT GLOB|REGEXP|MATCH y <op> z`: the guard refuses pairs that sqlglot's tree gets right (reviewer: 1,090 of 4,862 pair probes); not changed.
- EXCEPT right-arm leaves counted needlessly (`SELECT id FROM t EXCEPT SELECT i+0 FROM t` is refused); not changed.
- the latent subquery branch in `_Rewriter.rewrite` (carried column in parentheses skipped); not changed.

### TODO-ready text (not added to TODO.md: this brief allows no TODO.md edit)

- P1 (wrong result, master and head): a GROUP BY or DISTINCT key with an embedded NUL merges the text after the NUL. Repro (3.46.1, master 56f1f89c and this branch): `CREATE TABLE t(id INTEGER PRIMARY KEY, a TEXT); CREATE VIEW mv AS SELECT a, COUNT(*) AS n FROM t GROUP BY a;` then INSERT ids 1,2,3 with a = '5', '5'||char(0)||'0', '5'||char(0)||'1': live 3 groups of 1, MV 1 group ('5', 3). Same with STRICT. Generated battery seeds 188, 224, 276, 4316, 8565 (rs5 gx). Fix: key text must be carried by length and bytes (or quote()/hex), or the key refused.
- P2 (wrong type, master and head): a generated REAL column or a generated column of no type returns an integer where the live view returns 1.0 (seeds 1591, 2885, 3326, 6176, 9716, 10579, 11466; step 0 or after an UPDATE).
- P2: `INSERT OR IGNORE` of several rows on a non-STRICT table in the generated battery (seeds 2584, 4370, 4911, 4955, 8358, 9652) leaves MV and live different (all also on master): to be minimized.
- P2 (cost, numeric key into a TEXT column): `CREATE VIEW mv AS SELECT t.g, COUNT(*) AS n FROM t JOIN u ON t.g = u.k GROUP BY t.g` (t.g TEXT, u.k INTEGER): an insert into u with 10,000 rows in t costs 140,218 VM steps, with an index on t(g) or on t(CAST(g AS NUMERIC)) or both the same (measured): the probe is a CASE over t.g. A probe of the form `CAST(t.g AS NUMERIC) = NEW.k AND <t.g is a well formed number>` would use an expression index (the reviewer measured 119,811 -> 306 steps with it). Add it, and then a NOTE diagnostic that names the index to create (`CREATE INDEX ... ON t(CAST(g AS NUMERIC))`); no diagnostic before, as the advice would be wrong.
- Not minimized, pre-existing (the same on master, generated battery seeds 4212, 10903, 5414, 2648, 6978, 5856): group keys under NOCASE/RTRIM spellings after UPDATE, ANY columns in keys, UNION with generated columns.

### Decisions, with the alternatives rejected (who: this agent; the brief's cost decisions are the lead's)

- N1: parse and print `x NOT IN ()` as written (marked node) rather than normalizing it to `NOT x IN ()`: the two differ exactly where the right operand of IS is read as a keyword. Rejected: refusing any `IS (... IN ())` (a refusal where the exact reading is cheap).
- Guard `f = NOT d`: made exact (exempt a prefix NOT as the right operand of a Binary operator) rather than keeping the refusal with a remedy, because the engine's reading and sqlglot's agree there (probed). Rejected: exempting BETWEEN bounds too (a bogus tree: three differences found by the oracle).
- N2: refuse (as `_listed` does) rather than derive the last-row affinities and rewrite: the written-out remedy is another view, and a rewrite that applies the last row's affinities to every row needs a CASE per element for an IN of rows with columns; the engine rule is pinned by tests, so a later rewrite can replace the refusal. Cost: 84 of 11,500 generated views.
- N3: fix in `build_create_view_sql` for SQLite only (the fragments are read with the types and functions as written) rather than in the HAVING filter (which was right) or by making sqlglot print `STRING` as written for every dialect.
- Remedies: a specific remedy carried by the exception, rather than one improved sentence: the general remedy is right for the other refusals, and a test registers every remedy it names.
- TEXT=untyped probe: only where only truth matters (`condition=True`, AND/OR/Paren ancestors), rather than a CASE (no index) or the guard everywhere (wrong under NOT for a NULL key). The first version limited it to conjuncts; a mutant that treated a disjunct as a conjunct was NOT killed, which is correct (truth-only is equal under OR), so OR is allowed and that mutant was dropped.
- Numeric=text join diagnostic: not added (measured: the advised index does not help the current probe); a wrong recommendation is worse than none.
- Embedded NUL, generated REAL columns, INSERT OR IGNORE, NOCASE spellings: TODO-ready only, as instructed (all identical on master).
- Mutants that stay unkilled: `rowid-not-carried` (equivalent: probes find no observable difference); the OR-as-conjunct mutant (dropped as equivalent); `_row_in` non-Tuple row (removed: the engine rejects the SQL, so it cannot be killed; the defensive check stays with a comment).
- Rebased twice (onto 56f1f89c and onto 1fc64587): all conflicts were appends at the end of the mutant catalogue; the second rebase's resolution was checked by diffing the rebased tree against the previous head (the difference equals master's own diff, 14 files, 3,568 insertions).

### Probes and artifacts

Scratch in `~/.cache/matview-work/b13f-work/` (probe scripts rep.py, truth.py, tg.py, ext.py, hkm.py, the reviewer's scripts copied as rs4/rs5, a 3.40.1 library built from the amalgamation, a CPython 3.13 venv with SQLite 3.54.1, worktrees `b13f-master` and `b13f-prev`, snapshots for the mutation runs), deleted at the end of the round together with `/tmp/b13f-*`.

### Lesson (retrospective)

- The reviewer's generators found 5 rounds of new defect classes because each round fixed the reported instance and its mechanism, not the class: N1 is the same mechanism as the TRUE/FALSE truth test (right operands of IS), N2 the same as the VALUES refusal (row lists), N3 the same as every place that re-reads a fragment through sqlglot's SQLite dialect. Rule for the next round: before closing an item, grep for every second site of the mechanism (here: every `parse_sql_ast` of a fragment that is printed back for SQLite) and test them together.
- A survivor of fault injection is a test gap only if a wrong result is observable; three of the four survivors this round were announcements or defense in depth, and were pinned with unit tests and mutants but are said so.
- Measure advice before giving it: the index the reviewer proposed for the numeric key does not help the current probe (140,218 steps with and without it).
- A rebase of a long branch onto a master that moves its mutation catalogue conflicts on every commit that appends mutants; resolve by script and verify with the diff of trees, not with the conflicts.

### Gates (real numbers; code head f63f8924 on master 1fc64587; the journal commit adds only this file)

- pyright `--pythonpath /home/cafxx/matview/.venv/bin/python`: 0 errors, 0 warnings. ruff check: clean.
- The four affinity modules on 3.46.1: 157 tests OK in 119 s (pool durations: fidelity 58.5 s, trigger affinity 55.4 s, result affinity 37.4 s, maintenance cost 7.3 s). The affinity modules on 3.54.1 and 3.40.1 were run in the previous rounds' way (venv313 and the amalgamation build) only through the generated batteries below, not as unit modules in this round.
- SQLite pool (78 tasks of the ci.yml sqlite job, snapshot copy, MATVIEW_FUZZ_TARGET set, offline): old base `--jobs 2` 989.6 s wall, 78/78 ok (host load 8; round 5: 825 s); new head `--jobs 1` 2,219 s wall, 78/78 ok (host load 22 at the start). It includes `test_matview_sync.py --suites 2-8` (1,261 views, 15,492 assertions; 87-103 s) and `test_query_ast_fuzzer.py` (3 s).
- Curated mutants, the whole catalogue once on the final tree: 745 valid; 300/300 killed (run 1), 444/445 (run 2: one alive, item 13), 1/1 after the test fix: 745/745 killed. New this round: 23 mutants (669 at the end of round 5, 692 before the second rebase, 745 with the 53 that master added).
- Reviewer's generator gx/rx (review-b12e-scripts), 18 DML draws per view, exact type and value comparison against the live view after every step and 6 filtered reads, head against master on every view that is not ok:
  - 3.46.1, seeds 0..11,499: ok 9,222, refused 1,834, wrong 24 (DIFF) + 53 (DMLERR): all 77 are wrong on master too; new wrong results vs master 0; refused where master passes the differential 1,008 (8.8%), where master is wrong 430 (129 DIFF + 252 FDIFF + 49 DMLERR). Against the previous head fb1353c7 on the same seeds: 86 newly refused (84 of them the row lists of item 3), 20 freed.
  - 3.54.1, seeds 20,000..30,999: ok 8,703, refused 1,881, wrong 24 + 47 (all on master too); new wrong vs master 0; refused where master passes 1,010.
  - 3.40.1, seeds 40,000..41,499: ok 1,158, refused 303, wrong 1 + 6 (on master too); new wrong vs master 0; refused where master passes 157.
- Reviewer's generators fz/fz2 (review-b12d-scripts), 3.46.1: 6,042 + 5,081 = 11,123 views: ok 9,732, refused 1,146, wrong 245 (all wrong on master too); new wrong vs master 0; refused where master is ok 146 + 160 = 306 (round 5: 307).
- Perf (pf.py, 3,000 rows, 61 views): see item 7: 12 writes of 4 views from 12,000-57,000 steps to 125-285, all other writes identical to the head before the probe; sum 8,369,661 -> 8,015,760; against master 2,894,019 (the key-mix cost, kept by decision); trigger text +1,232 bytes (+0.14%).
- Repo-corpus, virtual tables, bound parameters, user indexes, 12 faults: items 10-12.

### Final report (verbatim)

1. B12 round 6 on fix/b12b: every item DONE except the numeric=text index diagnostic (BLOCKED by evidence, below). Code head f63f8924 on master 1fc64587 (67 commits; the journal commit on top).
2. N1 f1444c77 (reproduced yes; every right operand of IS [NOT] / IS [NOT] DISTINCT FROM probed), N2 606d000c (yes; the last row's affinities decide, refused like `_listed`), N3 0dbfec73 (yes; same mechanism for DATE/DATETIME/TIMESTAMP/JSON/BYTEA/BINARY, wrong on master too: the reader view re-read the filter through sqlglot's type names; 23 type names tested), `f = NOT d` made exact 576c235b, remedy texts b24f96c6 (5 refusals, each remedy registered and compared with its live view).
3. Surviving faults: BETWEEN low-bound COLLATE and `_numeric` literal COLLATE tests + mutants f9778672 (product code was right). Of the 12 unchecked faults 8 are killed, 4 survived: merged-blob d266cb29 and announce-merged/unknown 46baae1d pinned (announcements, no observable wrong result found), rowid-not-carried equivalent in 4 probes; sensitivity f63f8924 (the full mutant run found one older mutant alive after the probe).
4. Probe 47f9161f `t.g = NEW.x AND typeof(NEW.x) NOT IN ('integer','real')`, only where truth alone is used: 61 views, 12 writes of 4 views 12,000-57,000 -> 125-285 steps, all other writes identical, sum 8.37M -> 8.02M (master 2.89M: key-mix cost kept), trigger text +0.14%. Index diagnostic NOT added: 140,218 steps with or without an index on CAST(g AS NUMERIC) (measured), so the advice would be false.
5. Also `- ~ ~ b = a` ParseError fixed df64678b (printed `~~`); master's TODO sub-bullet (BLOB key read path) is resolved by this branch, 114,831 -> 267 steps, pinned 0c14695c.
6. Generated differential, new wrong vs master = 0 everywhere: 3.46.1 11,500 views x 18 steps: ok 9,222, refused 1,834 (1,008 where master passes, 430 where master is wrong), wrong 77 all on master; 3.54.1 11,000: refused 1,881 (1,010); 3.40.1 1,500: refused 303 (157); fz/fz2 11,123: wrong 245 all on master, refused where master ok 306 (round 5: 307); against the previous head 86 more refused (84 row lists), 20 freed.
7. Gates: pyright 0 errors; SQLite pool 78/78 (jobs 1: 2,219 s at host load 22; jobs 2 on the earlier base 990 s, round 5 825 s), suites 2-8 and query_ast fuzzer pass; mutants 745/745 (23 new); the four affinity modules 119 s.
8. Unchecked items: repo corpus, 62 recorded refusals: 22 ParseError on both, 36 register on master and are refused here, 2 refused on both, 2 register on both; master wrongness of the 36 NOT established (random differential: 1 of 38). FTS5 refused on both (OperationalError). Bound parameters: head 24/24 equal, master 11/24 wrong; 9 user indexes: head 24/24, master 9/24 wrong.
9. TODO-ready (journal): P1 embedded NUL in GROUP BY/DISTINCT keys (repro: '5', '5'||char(0)||'0', '5'||char(0)||'1' -> live 3 groups, MV 1, master too); P2 generated REAL column 1.0 vs 1; P2 INSERT OR IGNORE batch; P2 numeric=text probe form with an expression index, then the diagnostic.
10. Not done (non-blocking): NOT GLOB/REGEXP/MATCH guard over-refusal, EXCEPT right-arm leaves, latent subquery branch of `_Rewriter.rewrite`.

(the branch head line is added to the handback after the push: git ls-remote origin fix/b12b)

## Round 7 (agent fix/b12b, 2026-12-25): fixes of the sixth Opus review of 0bc2865f (FIX-THEN-MERGE: two blockers, test gaps, incomplete round-6 claims, cost, remedies)

### Brief (verbatim)

> Round 7 for fix/b12b (head 0bc2865f; master is e14cca4b = docs-only since your rebase; rebase if needed, --force-with-lease only your branch, NO git stash, nice -n 15, shared-scratchpad hygiene). The sixth Opus review (journal ~/.cache/matview-work/review-b12g-2026-12-25.md, repros ~/.cache/matview-work/review-b12g-scripts/repro.py and repro2.py; claims UNVERIFIED until you reproduce failing-first) says FIX-THEN-MERGE:
> NEW-1 (blocker; 3.46.1/3.54.1; master right): the rewrite prints a dotted JSON key as a path: `j ->> 'a.b'` becomes `j ->> '$.a.b'`. `t(id INTEGER PRIMARY KEY, j TEXT, n INTEGER)`, `SELECT id FROM t WHERE j ->> 'a.b' = n`, INSERT (1,'{"a.b": 5}',5): live [1], MV []. Also in GROUP BY keys, FILTER, with `->`, keys 'a[0]', 'a:b'. Fix by construction: keep the key literal exactly as written (print path-vs-key from the AST, no re-derivation); test every key shape x operator x position.
> NEW-2 (blocker; 3.54.1 only; master right): `*` bypasses the merged USING/NATURAL refusal because `_Tracer._star_columns` does not merge the joined column. `t(id INTEGER PRIMARY KEY, k TEXT)`, `u(uid INTEGER PRIMARY KEY, k INTEGER)`, `SELECT * FROM t FULL JOIN u USING (k)`, INSERT u (1,5): live 5, MV '5'. Also NATURAL FULL JOIN and a CTE/derived table over the star. The same misalignment probably causes the refusal of plain `SELECT * FROM t JOIN u USING (k)` (24 of 36 affinity pairs refused where master's results matched): fix both: star expansion must follow SQLite's rule for the merged column (probe on 3.40.1/3.46.1/3.54.1); then these views register exactly again.
> Test defects/gaps: (a) on SQLite 3.40.1 `test_sqlite_expression_fidelity` fails 1/27: `test_a_list_of_row_values_is_compared_by_the_affinities_of_its_last_row` line 539 'invalid' != 'refused' (the SQL does not parse there): fix the test for the version. (b) 4 survivors are real test gaps: `tier2-unresolved-left-as-is` and `key-any-strict-ignored` (wrong rows), `n3-projection-by-sqlglot` (over-refusal), `probe-tier2-not-condition` (LEFT JOIN u insert 253 -> 24,255 steps): tests + curated mutants. (c) Round-6 claims that are incomplete (wrong on master too, but inside what you claimed): PRE-2 N1 is incomplete: `HAVING b IS (b NOT IN ())`; PRE-5 N3 is incomplete: a LEFT JOIN group key `CAST(t.a AS DATE)` leaves a stale row and window PARTITION BY `CAST(a AS STRING)` miscounts; fix both by construction. Record as TODO-ready text (journal only) PRE-1 `COUNT(*) = '1'`, PRE-3 `key_column` tests strictness by equal column definitions, not by table (fix if cheap; it is a wrong-result class), PRE-4 HAVING with 'a.b', PRE-6 LEFT JOIN keys `log10(t.b)` and `IS (.. NOT IN ())` leave a stale row.
> Cost (reviewer, 75 shapes, 10k rows): total write steps 12.65M -> 30.17M (2.4x) vs master; reads +13%; 25 shapes regress >5%, master is wrong on 23 of them (justified); NOT justified: `case join` and `join coalesce` (about 2x on u writes) with master showing no error: find an exact cheaper form or show the exact master error the extra work removes. (Also: 114,831 -> 267 was measured on a same-class view: 40,050 SCAN -> 47 SEARCH; fine.)
> Remedies: of the printed IN remedies 38/657 fail as "ambiguous column" because the remedy drops the table qualifier: fix the remedy to keep qualifiers and verify each remedy class registers exactly. Over-refusal: of 36 repo-corpus refusals master is right on 6 (5 operator-precedence cases that parentheses fix, 1 nested iif): see if the precedence cases can be handled exactly instead of refused (maximal support), else keep refusals with exact remedies; record the iif one. Idea to RECORD only (TODO text, not now): the product applying the OR rewrite of row-value IN lists itself.
> Gates as before on the final head: ruff, pyright 0 (venv --pythonpath), SQLite pool (CI steps), full curated mutants (all killed, no master name lost: script ~/.cache/matview-work/t6-scripts/mutants.py), generated differential vs master on >= 11,000 views x 18 steps on 3.46.1 and 3.54.1 + 1,500 on 3.40.1 INCLUDING the reviewer's generator in review-b12g-scripts/ (new-vs-master wrong = 0), four affinity modules on 3.46.1, 3.54.1 and 3.40.1. Journal: "Round 7" section in docs/provenance/journal/2026-12-22-b12-sqlite-affinity.md (brief verbatim, probes, decisions with rejected alternatives, final report verbatim) as last commit. Report <=12 lines: per item DONE/BLOCKED with SHAs, reproduced yes/no, differential numbers, perf deltas, TODO-ready text, branch head (git ls-remote).

Master had not moved (e14cca4b is an ancestor of the head): no rebase was needed. The previous remote head was 0bc2865f; the SHAs below are those of the local branch after the Round-6 journal commit 6e0594c1 (the Round-6 commits were already rebased onto e14cca4b before this round; the remote head 0bc2865f is the Round-6 journal commit before that rebase, and is replaced with `--force-with-lease=fix/b12b:0bc2865f...`).

### Work log, per item (each claim of the review was UNVERIFIED until reproduced; every fix has a failing-first test and curated mutants that are killed)

1. NEW-1, JSON key printed as a path, `d639faff`. Reproduced (3.46.1 and 3.54.1 wrong: live [1], MV []; 3.40.1 right: before 3.45 the right operand of an arrow is a path, from 3.45 a text that does not start with `$` is a member name). Cause: sqlglot converts the right operand of `->`/`->>` to a JSON path when it parses (`'a.b'` -> `'$.a.b'`), so every path that prints a parsed expression changed the key. Fix by construction: the SQLite parser keeps the operand as written (`COLUMN_OPERATORS` of ARROW/DARROW build `JSONExtract`/`JSONExtractScalar` with the operand as parsed, no path conversion). Tests: `PrintedExpressionTests.test_the_right_operand_of_a_json_arrow_is_printed_as_written` (20 failures before the fix) and `JsonKeyViewTests.test_a_json_key_is_kept_as_written` (6 positions x 2 arrows x 11 keys x 13 documents: where clause, group key, FILTER, projection, window partition, LEFT JOIN condition; 33 failures before). 2 mutants. Moved to the dialect in item 6.
2. NEW-2, `*` over USING/NATURAL, `b02751c1`. Reproduced on 3.54.1 (`t FULL JOIN u USING (k)`: live 5, MV '5'; NATURAL FULL JOIN; CTE and derived table over the star). Probed SQLite's rule (selectExpander) on 3.40.1/3.46.1/3.54.1: a bare `*` lists the merged column once, at the first source that has it, later sources omit the USING names (NATURAL: every name an earlier source has); behind RIGHT/FULL JOIN the column is COALESCE of the sources; a qualified `t.*` lists all columns of t. `_Tracer._star_columns` now follows it (`_omitted`, `_merge_leaves` shared with the bare-column path), so a star is decided as the explicit list of its columns (registered exactly or refused, alike). Test `ResultColumnTests.test_a_star_over_a_using_or_natural_join_is_the_columns_it_lists` (4 affinity pairs x JOIN/LEFT/RIGHT/FULL x USING/NATURAL, 3-table chains, CTE and derived table; star and explicit list are decided alike and registered ones equal the live view after writes): 12 failures on 3.54.1 before; runs 6-14 s. 4 mutants. Mixed-affinity merged column behind FULL/RIGHT JOIN stays refused on 3.40.1/3.54.1 (as the explicit column is).
3. (a) 3.40.1 test, `c86a8dd5`: the test expects what the engine parses (`engine_takes_it` probed on the engine) instead of `refused` on a version that does not parse the SQL.
4. (b) Survivors and PRE-3, `0dd88ff1`: `key_column` decided strictness by `c_def in schema.columns.values()`; `ColumnDef` is a frozen dataclass compared by fields, so a column of a non-STRICT table equal to one of a STRICT table was read as strict (PRE-3, wrong rows on master too; fixed by construction: `_lookup_column` returns the table with the column and `strict = table.strict`). Tests: `PointedTests` (every STRICT/non-STRICT pairing; unresolved ON condition not probed as written), `TextKeyProbeCostTests.test_the_probe_of_the_table_that_a_left_join_keeps_uses_the_index_too` (<= 2,000 steps at 10,000 rows; 253 vs 24,255 before). 4 mutants (key-any-strict-ignored, tier2-unresolved-left-as-is, probe-tier2-not-condition and the equal-definition one). `n3-projection-by-sqlglot` is covered in item 6.
5. PRE-4 (`HAVING` with a dotted key) is item 1 (same cause); PRE-3 item 4.
6. PRE-2/PRE-5/PRE-6 by construction, `843031ef`. Reproduced on master and head: LEFT JOIN key `CAST(t.a AS DATE)` leaves a stale row, window `PARTITION BY CAST(a AS STRING)` counts 1,1 for 2,2, `HAVING b IS (b NOT IN ())` and a LEFT JOIN key `t.a IS (t.b NOT IN ())` lose rows. The cause is one: sqlglot's SQLite reads a CAST type as its own type and prints that (`STRING` -> `TEXT`, `DATE`/`DATETIME`/`TIME`/`JSON` -> function calls), prints `x NOT IN ()` as `NOT x IN ()`, and (item 1) the JSON key as a path; every path that parses a text and prints it back did so (an audit of 242 `.sql()` sites was not attempted: the dialect is the choke point). New `matview/sqlite_dialect.py` is the dialect the frontend registers for read/write `sqlite` (replacing `_SQLiteDialect` of `sql_frontend`, whose DECIMAL mapping moved there): its parser records the written type of every CAST in the node's meta (the tree stays the one sqlglot builds), keeps the arrow operands, marks the NOT of `x NOT IN`; its generator prints them as written. `sqlite_expression`'s parser inherits it (-40 lines there). Tests: `WrittenSqlViewTests` (27 type names x 5 shapes, 6 NOT IN () shapes, 4 JSON keys x 3 shapes, against the live view): 36 failures before; `ReaderProjectionTests` guards the reviewer's survivor `n3-projection-by-sqlglot` (`CAST(MAX(a) AS DATE)` and 9 other type names register and equal the live view); with the global dialect that mutant is equivalent (the projection printed through sqlglot now prints as written) and is not added. 5 mutants, 4 re-anchored (the NOT IN () and JSON ones now live in the dialect). `log10(t.b)` as a LEFT JOIN key (PRE-6, reviewer): not reproduced with my data (right on master and head); recorded as the reviewer's claim, UNVERIFIED.
7. Cost, `3323f761`. Re-measured at 10,000 rows, insert into u: `join coalesce` 63,605 (master) -> 113,605 (head), `case join` 88,205 -> 185,205 steps. Cause: the comparison of an operand of no affinity (COALESCE, IFNULL, IIF, CASE) with a column of an affinity is rewritten to spell out the conversion (`CASE WHEN typeof(x) = 'text' AND CAST(x AS NUMERIC) = x ...`), per row of the scan, although `COALESCE(t.i, 0)` of an INTEGER column holds a number or a text that is no number, which the conversion does not change (`_held` knew columns and literals only). `_held` now knows the operands that pass a result on unchanged (COALESCE, IFNULL, IIF, CASE: sqlglot parses the functions as Anonymous, so by name): the class all results hold, ANY for NULL, unknown (conversion spelled out, as before) where they differ. Exact master error that the extra work removes: none for operands of one class; it exists only where the results differ in class, which keeps the conversion (`PassedOnOperandTests`: 18 operands x 6 key columns x 14 values against the live view; passes before and after). After: 63,605 / 88,205 (= master). `PassedOnOperandCostTests` (5 shapes, 10,000 rows; 5 failures before: 106,079 / 175,679 / 175,679 / 106,079 / 160,079 steps against bounds 70,000-100,000; the commit body says 4 shapes: it was written before the CASE-without-ELSE shape was counted), 4 mutants (a fifth, unresolved result read as numeric, is unreachable: an operand with a subquery is maintained by recomputing, every column of the join is resolved; the branch is defensive and has no mutant).
8. Remedies, `3d68a330`. Reproduced: `... WHERE (5, y.a) IN ((x.id, y.id))` (x.a REAL) printed the refused comparison as `(5, y.a) IN ((NEW.id, y.id))` and the remedy as `(5, y.a) = (id, y.id)`: the remedy's printer dropped the qualifier of the trigger row, right for one table, ambiguous in a join. Now one method (`_Rewriter._shown`) prints refusal and remedy: the columns of the trigger row get the alias of the written table in a join (none for one table), so no refusal shows NEW/OLD. `JoinRemedyTests` (4 joined views, remedy names x.id / p.id / y.a, never NEW./OLD., and the remedy view is exact against the live view after 10 writes): 4 failures before; 2 mutants (+8 catalogue mutants re-anchored for the new printing call). Each remedy class registers exactly: single-table classes by the existing `RemedyTests` (5 refusals), joined ones by `JoinRemedyTests`.
9. Over-refusal. The precedence refusals (`UnfaithfulReading`, 5 of the 6 corpus cases where master is right) are kept, not handled: handling them exactly means re-grouping the tree sqlglot builds by SQLite's precedence (flatten the operators and operands of an unparenthesised chain and re-parse with SQLite's table: binary, prefix, postfix, BETWEEN, `x NOT IN`, COLLATE, ESCAPE), a rewrite of the parser's grouping with its own failure modes, for which `OperatorMixTests` (about 2,900 mixes + 4,000 chains) would be the oracle; recorded below as TODO-ready text, with the parenthesised remedy which the reviewer verified for 5 of 5. The 6th, a nested `iif` six deep, is `ExpressionTooLarge` (the operand a conversion repeats would grow five-fold per level; master registered it): kept, recorded.
10. New finding of this round's differential (not in the review): on 3.54.1 one of the reviewer's seeds (gg.py `inc` 25152) was wrong (new vs master 1 of 11,000). On 3.40.1/3.46.1 `x IS (y NOT IN ())` is a test of truth whatever y is; on 3.54.1 only where y holds no function call (probed: `5.0 IS (MIN(k) NOT IN ())` is 1 on 3.46.1 and 0 on 3.54.1; abs, coalesce, typeof, length, iif, likely, LIKE are calls; `k`, `k+1`, CAST, CASE, BETWEEN, a subquery are not). The reader view of a HAVING reads a stored column where the original has the aggregate, so the head's faithful print read a test of truth where the original compared. `3e581276`: an operand that is not made of a positive list of call-free nodes (`_CALL_FREE`) or whose column stands for an expression is refused on every version, remedy `x IS TRUE` (`EmptyListTests`: 7 failures on 3.54.1 and 6 on 3.46.1 before; 5 mutants). A key with a call in a LEFT JOIN view takes the fallback and is exact (it was wrong on 3.54.1 before).

### TODO-ready text (not added to TODO.md: this brief allows no TODO.md edit)

- P1 (wrong result, all versions, master and head; PRE-1): a comparison as a select-list item or an aggregate argument is evaluated with the affinity of the trigger row: `CREATE TABLE t(id INTEGER PRIMARY KEY, a TEXT); CREATE VIEW mv AS SELECT COUNT(*) = '1' AS n FROM t`, INSERT (1,'5'): live 0, MV 1; also IN, BETWEEN, IS, CASE in the select list or in group keys (HAVING is right).
- P2 (reviewer's claim, UNVERIFIED, not reproduced with my data): `log10(t.b)` as a LEFT JOIN group key leaves a stale row (PRE-6).
- P2 (over-refusal, loud): operator precedence (5 of 36 corpus refusals: master right): handle exactly by re-grouping the sqlglot tree by SQLite's precedence (flatten an unparenthesised chain into operands and operators, re-parse with `SQLITE_PRECEDENCE`: binary, prefix, postfix, BETWEEN, `NOT IN`, COLLATE, ESCAPE); `OperatorMixTests` (mixes and chains against the engine) is the oracle; until then the remedy is the parenthesised chain.
- P3 (over-refusal, loud): a nested `iif` six deep is refused as too large (`ExpressionTooLarge`), master registers it; an exact cheaper form (by the class analysis of `_held_by_results`) would register it.
- P3 (over-refusal, loud): `CAST(b AS DATE)` is diagnosed as the clock function DATE(b).
- P3 (refusal, loud): `SELECT *` over a CTE or derived table whose select is a USING/NATURAL star (master: runtime error "5 values for 3 columns"); a qualified `a.*` next to another source is refused on master too.
- P3 (over-refusal, loud): `x IS (coalesce(i, 1) NOT IN ())` in a window partition or a HAVING is refused on every version (3.54.1 reads it as a value, 3.46.1 as a test of truth); a per-version decision is possible, the remedy `x IS TRUE` works.
- Idea, RECORD ONLY (not now): the product applying the OR rewrite of row-value IN lists itself instead of refusing with the remedy (about 390 of 1,424 newly refused generated views are row-value IN lists).
- Round 6 items that stay open: embedded NUL group key, generated REAL / no-type column returning an integer, `INSERT OR IGNORE` of several rows, numeric key into TEXT column cost (140,218 steps), NOCASE/RTRIM spellings after UPDATE.

### Decisions, with the alternatives rejected (who: this agent)

- One dialect for read and write `sqlite` (item 6) instead of fixing each print site (about 240 `.sql()` sites in the package; reader view in round 6, then LEFT JOIN tier2, window partition, ON conditions in this round, each a new reproduction of the same defect): every site now prints a CAST type, a JSON key and `x NOT IN ()` as written, by construction. Rejected: a list of the sites (the defect came back in each new site), a regex over the printed text (forbidden: AST only).
- PRE-3 by table, not by refusing ambiguity: `_lookup_column` returns the table the column was found in. Rejected: refusing a group key whose definition is equal in several tables (a refusal of valid views, and the table is known).
- `*` follows SQLite's own expansion rule (probed on three versions) instead of refusing every star over USING/NATURAL: the star is decided as the explicit list, so the views that registered on master register again.
- Cost: the class of an operand (`_held_by_results`) instead of dropping the conversion for COALESCE/CASE: the conversion stays where the results differ in class (exactness test over mixed classes). Rejected: caching, an index on the expression (no master error to justify it, and no index serves the scan).
- Remedies printed with the alias of the written table; single-table views stay unqualified. Rejected: always qualifying (changes the text the user wrote for the common case).
- Precedence (item 9): keep the refusal with its remedy and record the design, because a wrong re-grouping would be a silent wrong result and the mix tests that would guard it are the same size as the feature; maximal support is not given up, it is queued with the oracle named.
- Empty IN list (item 10): refuse on every version where an operand may hold a call, instead of choosing per version at registration (a database moves between SQLite versions, a view registered on 3.46 must keep its meaning on 3.54).

### Probes and artifacts

- Engines: 3.46.1 (the venv's), 3.40.1 and 3.54.1 built from the amalgamations with the system's compile options (math functions, FTS, RTREE, column metadata) under `~/.cache/matview-work/b14-work/lib/<version>`, used with LD_LIBRARY_PATH.
- Reviewer's scripts (read-only; copies edited): `review-b12g-scripts/` repro.py, repro2.py (NEW-1/NEW-2/PRE-1..PRE-6), gg.py/rg.py (generator), pf2.py (cost), rem.py (remedies); `review-b12e-scripts/` gx.py/rx.py (second generator).
- Round-7 generated differential, driver `b14-work/gen/run.sh` (head on a snapshot of the final tree, master `e14cca4b` on the seeds that are not ok), comparison `cmp2.py`.

### Lesson (retrospective)

- The defect classes of the last three reviews are one mechanism seen from different print sites (sqlglot normalises, a path prints the normalised text). Fixing the sites one by one left each round with a new site; the dialect fixes the mechanism. Evidence: round 5 N3 (reader view), round 6 PRE-5 (LEFT JOIN, window), round 7 NEW-1 (JSON key in every position) all end in `sqlite_dialect`.
- An engine fact that depends on the version (item 10) was found by the generator on the one version where it differs; probe every fact on all supported versions at the time it is stated (the `NOT IN ()` truth test was measured on 3.46.1 in round 6 and generalised).
- A mutant that raises instead of failing an assertion is not killed (the harness counts assertions only): a test of "registers and equals" must turn a refusal into an assertion failure (`self.fail`), or the mutant of the refusing code survives.

### Gates (head before this journal commit: 62167fab; code last changed in 3e581276, after it only mutation_testing.py)

- ruff clean; pyright 0 errors (pool step 8, 21 s; venv with --pythonpath); `test_no_regex_sql_parsing` OK; `scripts/sql_showcase.py --check` rc=0.
- SQLite pool (the ci.yml steps, `pool.py sqlite local 4-10,12,16-22`, on a snapshot of 3e581276, --jobs 1): steps 4-10, 12, 16-22 all rc=0; step 12 (full suite + offline modules, 78 tasks) 1,332 s wall at --jobs 1 on a host at load 12; step 13 (census) skipped: it needs Python 3.11.
- Four affinity modules (`test_sqlite_expression_fidelity`, `test_sqlite_trigger_affinity`, `test_sqlite_result_affinity`, `test_sqlite_maintenance_cost`): 172 tests OK on 3.46.1 (152 s), 3.54.1 (144 s), 3.40.1 (135 s, skipped=2).
- Full curated mutants (snapshot 3e581276, 770 mutants, `--jobs 1`, about 100 min): 766 killed, 4 not killed, each analysed and none a test gap: (1) `sqlite-affinity-a-using-column-comes-from-every-source` re-anchored to `_merge_leaves` after the star fix (the old line only sees 0 or 1 candidates now): killed alone; (2) `sqlite-text-of-an-inlined-plain-view-trusted`, (3) `sqlite-cast-type-of-regenerated-text-trusted`, (4) `sqlite-reader-view-reads-the-filter-with-the-types-of-sqlglot` became equivalent because the dialect prints a CAST type as written (target test passes with the fault; with the dialect's own CAST printing disabled `WrittenSqlViewTests` fails): retired (62167fab, b900ccca). Final catalogue 767; `t6-scripts/mutants.py`: master 593, tree 767, 180 new, 6 master names missing (the 4 of earlier rounds, recorded as replaced, plus (2) and (3); (4) is an extra name of an earlier round of this branch).
- Generated differential vs master (18 DML steps per view, exact value and typeof comparison of the MV with the live view, filtered reads; head = snapshot of 3e581276, master = e14cca4b): reviewer's generator (gg/rg, mode inc) on 3.46.1 seeds 0-5500 (ok 4256, refused 1096, wrong 24 all wrong on master too, NEW wrong 0), second generator (rx/gx) 3.46.1 (ok 4401, refused 879, wrong 35 all on master, NEW 0): 11,000 views. 3.54.1 seeds 20000-25500: g (ok 4278, refused 1082, wrong 22 on both, NEW 0; before 3e581276 NEW was 1, seed 25152), e (ok 4328, refused 951, wrong 40 on both, NEW 0): 11,000 views. 3.40.1 seeds 40000-40800: g (ok 617, refused 164, NEW 0, wrong 4 on both), e (ok 615, refused 164, NEW 0, wrong 4 on both): 1,600 views. Refused where master was ok: 297/507 (3.46.1 g/e), 299/521 (3.54.1), 44/91 (3.40.1), all loud refusals (row-value IN lists, operator precedence, the empty-list truth test; the remedies of the IN class are exact, item 8).
- Cost, reviewer's pf2.py (76 shapes) at 3,000 rows, steps: writes 3,752,194 (master) -> 8,610,490 (2.29x; the reviewer measured 2.4x at 10,000 rows, before this round 2.4x), reads 5,426,020 -> 6,125,425 (+13%); 23 shapes more than 5% worse on writes, all of them shapes where master is wrong (the conversion that is needed: text=real x197, text=int x141, none=real x92, real=text x11.8, nocase=int x5.9, leftjoin text=int x2.64, between x1.08); `case join` 213,289 and `join coalesce` 140,359 equal master (these two were about 2x before 3323f761).

### Final report (verbatim)

Round 7 on fix/b12b: every item DONE except where stated; the review's claims were reproduced failing-first (PRE-1 and the `log10(t.b)` key were not fixed / not reproduced, see below). Master was unchanged (e14cca4b): no rebase.
1. NEW-1 JSON dotted key DONE d639faff (reproduced 3.46.1/3.54.1; every key shape x arrow x position test, 33 failures before). 2. NEW-2 star over USING/NATURAL DONE b02751c1 (reproduced 3.54.1; star decided as its explicit column list, plain `t JOIN u USING (k)` registers again; 12 failures before).
3. Test (a) 3.40.1 DONE c86a8dd5. (b) survivors + PRE-3 (strict by table, not by equal ColumnDef) DONE 0dd88ff1 (253 -> 24,255 steps pinned); `n3-projection` equivalent after the dialect (guard test added). (c) PRE-2/PRE-5/PRE-6 `IS (.. NOT IN ())`, CAST type, JSON key (also PRE-4) DONE by construction in one registered dialect, 843031ef (36 failures before; reproduced yes; `log10(t.b)` LEFT JOIN key NOT reproduced: UNVERIFIED).
4. Cost DONE 3323f761: `join coalesce` 113,605 -> 63,605 and `case join` 185,205 -> 88,205 steps at 10k rows (= master) by a value-class analysis of COALESCE/IFNULL/IIF/CASE (exactness test 18 operands x 6 columns x 14 values); reviewer's 76 shapes at 3k rows: writes 2.29x master, reads +13%, the 23 shapes >5% worse are those where master is wrong.
5. Remedies DONE 3d68a330 (refusal and remedy print the written table alias; 4 failures before). Over-refusal: precedence kept as refusals with parenthesised remedy (exact re-grouping designed, TODO text), nested iif 6 levels recorded.
6. New finding 3e581276 (generator, 3.54.1 seed 25152): `x IS (y NOT IN ())` reads as a value on 3.54.1 where y has a call: refused on every version with the remedy `x IS TRUE`.
7. Gates: ruff, pyright 0, pool steps all rc=0 (step 12 1,332 s), four affinity modules 172 tests OK on 3.46.1/3.54.1/3.40.1; curated mutants 766/770 killed on the 3e581276 snapshot, the 4 others re-anchored (killed) or retired as made equivalent by the dialect (b900ccca, 62167fab), catalogue 767; generated differential vs master 11,000 + 11,000 views x 18 steps (3.46.1/3.54.1) + 1,600 (3.40.1): new-vs-master wrong 0, wrong on both 24-40 per 5,500 (all on master too).
8. TODO-ready text (journal only): PRE-1 `COUNT(*) = '1'` (wrong all versions, master too), precedence auto-regroup, nested iif, `CAST(.. AS DATE)` clock diagnosis, `*` over a CTE of a USING star, the OR rewrite of row-value IN lists by the product (idea), Round-6 leftovers.

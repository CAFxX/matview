# SQL quality audit — 2026-12-28

## Scope and provenance

- Repository: CAFxX/matview.
- Exact master baseline: e14cca4b46a6974e8aae9145a7fa3611ecb4c4e9 (master; fetched 2026-12-28).
- Procedure: .agents/skills/matview-sql-quality-auditor/SKILL.md fetched verbatim from the closed, unmerged PR #494 head branch audit/sql-quality-weekly-2026-12-21. The file is not present on master (master fetch returned 404). PR #494 was closed on 2026-12-21 after maintainer review explicitly declined restoring the audit scaffolding and its all-engine CI integration. This report does not assume the skill or its prior audit/ workspace is merged.
- Read on master: AGENTS.md, TODO.md, CI workflow, compiler/planner/maintenance/dialect modules, AST fuzzer, stateful Hypothesis tests, adversarial-oracle tests, mutation-sensitivity tests, and the 2026-12-17 efficiency / 2026-12-17 structural / 2026-12-19 test-quality reports.
- Open issues: repository metadata says Issues are disabled (has_issues=false); GitHub issue search returned no issue records. The reported 12 open items are pull requests, not a separately enabled issue queue.
- No writes to master; no PR merged; no production generator code changed.

## Baseline and changed paths

The master comparison from the previous audit baseline 13865b62f3e1c4e667b6d15a2e90f665a3b37723 to e14cca4b46a6974e8aae9145a7fa3611ecb4c4e9 shows substantial intervening work in these relevant areas:

- Binding / compilation / model: matview/binding/_postgres.py, matview/binding/__init__.py, matview/compiler.py, matview/sql_frontend.py, matview/logical_ir.py, matview/nondeterminism.py, matview/_host.py, matview/manager.py.
- Planner / routing: matview/planner.py, matview/planner_exact_routing.py.
- Maintenance generation: matview/maintenance/single.py, join.py, union_all_agg.py, zset.py.
- Dialect generation: matview/dialects/base.py, emitters.py, pg_statement.py.
- Test/oracle infrastructure: test_matview_sync.py, test_binding.py, test_bulk_changes_safety.py, test_concurrent_backfill.py, test_generated_code_environment.py, test_mysql_refusal_rules.py, test_mysql_storage_and_session_dependence.py, test_no_regex_sql_parsing.py, test_oracle_adversarial_boundaries.py, test_oracle_mutation_sensitivity.py, test_p0_compiler_alias_aux_pk_safety.py, test_p0_pk_swap_and_collation.py, test_p1_engine_codegen.py, test_sqlite_name_resolution.py, test_sqlite_table_shapes.py.

This is a path-level change inventory, not a claim that every changed function was independently re-reviewed line by line. The detailed production review concentrated on planner routing, the single/join maintenance emitters, dialect trigger emission, and currently open proposals below.

## Repository test and native-engine evidence

### Required CI on audited master

[Required CI run #51717246040](https://github.com/CAFxX/matview/actions/runs/51717246040) ran on exact master SHA e14cca4b46a6974e8aae9145a7fa3611ecb4c4e9. Every required job and the aggregate CI success job completed successfully on 2026-12-25.

The required workflow's declared matrix includes:

- SQLite standard library on CPython 3.11 and 3.15; SQLite 3.46.1 was explicitly printed in the Python 3.11 job.
- Alternative SQLite drivers: APSW, SQLCipher 4, Turso/libSQL.
- PostgreSQL 15, 18 and 19 (separate suite/module rows).
- MySQL 8.4 and 9.7.
- MariaDB 10.11, 11.8 and 12.3.

Native version confirmations directly observed in current-master job logs include PostgreSQL 15.20, 18.7 and 19.0, SQLite 3.46.1, MySQL 8.4.13, and MariaDB 12.3.4. Other rows are reported at the workflow's declared engine/version level where this log inspection did not extract the patch release. The run includes full-suite/module and SQLite mutation-sensitivity jobs; a passing CI row is not automatically evidence that every audit-manifest query was individually compiled or differentially checked.

The SQLite mutation-sensitivity jobs reported 593/593 curated mutants killed on both Python 3.11 and Python 3.15. The Python 3.11 job also ran the existing oracle mutation-sensitivity suite, which reported 17 mutants killed (85 failing test executions). These are observed CI outputs, not locally executed tests.

### Extended seeded campaign on current master

[Extended random-seed run #52156941441](https://github.com/CAFxX/matview/actions/runs/52156941441) completed successfully on the same master SHA on 2026-12-27. All four engine jobs succeeded:

| Native target | Confirmed server/runtime | Campaign parameters |
| --- | --- | --- |
| PostgreSQL 18 | PostgreSQL 18.7; Python 3.12.16 | scale 2; 3 scenarios/seed; 70 views/schema; 60 mutations/scenario; 4 fixed + 4 random seeds |
| SQLite | SQLite 3.46.1; Python 3.12.16 | same |
| MySQL | MySQL 8.4.13; Python 3.12.16 | same |
| MariaDB | MariaDB 12.3.4; Python 3.12.16 | same |

The job logs explicitly state that no Suite-12 batch failed or was interrupted. Suite-13/permanent-corpus outputs in these jobs also reported successful completion (approximately 7.1k view cases and 421k assertions per target); those totals are not unique manifest workload counts and are not used to mark any named manifest case covered. The campaigns exercise the fuzzer's generated schemas and mutations, but do not substitute for per-workload generated-SQL capture.

### Bounded existing test families

The current-master required CI logs include the repository's existing AST/stateful/oracle/mutation testing tasks; the full CI and extended fuzz jobs above passed. I did not independently launch pytest in a local checkout in this run. The GitHub Actions job logs are the execution evidence. The runner's service availability is evidenced by native server verification lines in the four extended-fuzz jobs, not by local credentials or a local database.

## Source-level DBA review and triage

### Existing finding H25-01 — redundant final-row retraction writes

Master TODO.md records H25-01: a retraction that empties a group/output row updates the backing row and then deletes it; DISTINCT auxiliary state can suffer the analogous double write. This is already a measured finding and must not be duplicated.

Open [PR #510](https://github.com/CAFxX/matview/pull/510) implements only a SQLite, non-DISTINCT grouped single-table aggregate slice. Its proposed DELETE-before-retraction-UPDATE predicate is gated on SQLite, the DELETE path, grouped keys, and absence of DISTINCT auxiliary tables. Its two native SQLite tests assert one backing-store write for a singleton deletion and preserve the surviving-group update path. This is a partial optimization, not a master behavior or a completed H25-01 fix. The PR itself states that PostgreSQL, MySQL/MariaDB, DISTINCT auxiliary state and other output-row forms remain open.

Independent review note: before accepting the partial implementation, validate the helper's call graph and prove the gate cannot be reached by a join/set-operation shape whose row-count semantics differ from the intended single-table group. Add an explicit negative regression for excluded shapes if the helper is shared. This is a review request, not a confirmed defect; no new TODO entry was added.

### Existing finding H23-02 — order-sensitive full refresh UPDATE guard

Open [PR #506](https://github.com/CAFxX/matview/pull/506) addresses the principal scan-order divergence by refreshing order-sensitive tier-3 views unconditionally on UPDATE. Its own TODO diff retains residuals: scalar-subquery first-row selection, SQLite integer/REAL and collation tie representation, negative-zero ties, alias/PK ordering confusion, implicit-rowid registration, non-unique index drift, and MySQL functional-index introspection. The PR also identifies a cost-only issue: exact integer/DECIMAL SUM/AVG paths may be over-refreshed by an unconditional order-sensitivity guard. These are existing PR/TODO items, not newly discovered findings; none was marked resolved on master.

### SQLite affinity exactness proposal

Open [PR #509](https://github.com/CAFxX/matview/pull/509) is a broad SQLite affinity/comparison rewrite, not on master. Its description reports cases involving comparison affinity, USING columns, IS/IN, row-value lists, CAST result types, JSON arrow keys, and expression precedence. This overlaps previously tracked SQLite affinity findings and must be validated as one coherent train; it is not counted as current-master coverage.

### PostgreSQL pre-16 CREATEROLE proposal

Open [PR #511](https://github.com/CAFxX/matview/pull/511) adds pre-16 rolcreaterole logins to the potential schema-creator set used when pinning maintenance search_path. It is a security-sensitive PostgreSQL-only change and has a native PostgreSQL regression proposal. It remains unmerged. The master audit records no new issue from it.

### Tier-2 semi-join scoping and SQL parser refactors

Open [PR #452](https://github.com/CAFxX/matview/pull/452) is not master behavior. It proposes AST-derived group-key scoping for eligible EXISTS/IN/NOT EXISTS/NOT IN source writes and explicit full-refresh diagnostics for ineligible Tier-2 source tables. Its nullable NOT IN and three-valued-logic restrictions are directionally conservative; the native per-engine claims in the PR description are author evidence, not re-executed in this audit.

Open PRs #469–#471 and #492 concern SQL regex/string parsing removal across maintenance, manager, dialects and connectivity. The master path comparison shows related parser/IR refactoring has landed in several modules, but no new parser correctness defect was reproduced in this audit. Keep the ratchet allowlist shrinking; never loosen it to pass a refactor.

### Known full-refresh cost classes

The master planner continues to explicitly diagnose full refresh for unsupported combinations such as correlated/scalar subqueries, non-inlined CTEs, certain set-operation shapes, and order-sensitive windows/aggregates. For SQLite/MySQL/MariaDB row-trigger paths this can rerun the original query per changed row; PostgreSQL statement triggers rerun once per DML statement. These are known cost classes, not newly discovered bugs. The 2026-12-17 efficiency report already contains measured DBA alternatives and ablations; this weekly run did not repeat or extrapolate those measurements.

## Workload coverage ledger (this run)

Evidence levels are kept separate. The previous audit manifest is on the closed PR #494 branch, not master; its entries remain planned unless an exact executed artifact exists. The current CI fuzz campaigns are broad native evidence but do not map each named manifest workload to a particular generated plan.

| Area | Parsed | Compiled/generated | Native executed | Exact differential after each mutation | Plan/SQL captured this run | Measured alternative |
| --- | --- | --- | --- | --- | --- | --- |
| Existing fixed-seed / permanent differential suites | CI tests executed; individual AST production counts not extracted | exercised by tests | SQLite, PostgreSQL, MySQL, MariaDB current-master CI rows | CI suites enforce live-query oracle where those tests apply; not a manifest-per-case claim | no new per-case SQL artifact | no |
| Extended generated fuzz campaign | schema-aware generated ASTs in existing fuzzer | campaign reports successful cases | SQLite 3.46.1, PostgreSQL 18.7, MySQL 8.4.13, MariaDB 12.3.4 | Suite 12 campaign completed with no failed/interrupted batch | no | no |
| H25-01 singleton final-row retraction | PR source inspected | PR code path only; not master | PR #510 says native SQLite tests; not independently re-run here | PR tests assert live-view equality; no current-master audit run | PR diff inspected, not generated trigger SQL | no new benchmark |
| H23-02 order-sensitive refresh | TODO/PR source inspected | PR #506 only; not master | PR evidence not re-run here | not independently verified here | no | no |
| SQLite affinity rewrite | PR source/docs inspected | PR #509 only; not master | PR evidence not re-run here | not independently verified here | no | no |
| PG pre-16 CREATEROLE | PR source inspected | PR #511 only; not master | PG 15 exists in current CI matrix, but this new test is not on master | not exercised on current master | no | no |
| Multiway join + grouped aggregate / fanout + nullable composite keys / FILTER+HAVING / correlated NOT IN + NULL / CTE+window interactions | gaps identified from skill workload catalogue and existing fuzzer limits | no new AST productions added | not individually run as named workloads | not individually verified as named workloads | no | no |

## Findings and disposition

- New confirmed correctness defects: none. No minimized regression proposal is justified by this run's evidence.
- New confirmed efficiency defects: none. H25-01 is already recorded in TODO and has a narrow open PR.
- Open coverage gap: actual current-master generated DDL, trigger/function bodies, per-mutation maintenance SQL, and EXPLAIN/ANALYZE plans were not extracted for the changed planner/binding/dialect paths. The prior captured SQL belongs to an older master/PR head and is historical only.
- Open workload gap: schema-aware AST interactions need to be added to the existing fuzzer/test infrastructure, not as a competing template-based harness. The prior PR #494 audit harness was rejected because it added CI work to every engine module job and failed every engine module job; this audit does not restore that design.
- Open benchmark gap: no equivalent DBA alternatives were benchmarked in this weekly run. The monthly campaign is not due on 2026-12-28; do not infer speedups from CI duration, assertion totals, or SQL plan shape.
- Open operational gap: no fresh publication/crash-recovery, concurrent multi-writer, backup/restore, schema-evolution or resource-exhaustion campaign was executed specifically for this audit.

## Next actions

1. Capture real plans and complete emitted SQL on current master for a bounded set of changed paths (SQLite affinity-sensitive projection/join; PostgreSQL transition-table aggregate; MySQL/MariaDB multi-source maintenance), using existing test infrastructure and an opt-in/one-off execution path rather than adding work to every PR gate.
2. Map selected generated ASTs to exact engine/version and per-mutation oracle evidence; expand higher-order interactions only when the existing generator can measure grammar/combination coverage.
3. Revisit H25-01 after PR #510 and extend the optimization only with dialect-specific semantics and exact tests; keep DISTINCT aux-state and server engines open.
4. Re-run the scale-3 failure replay recorded in existing TODO/report material only against the current master SHA before changing its disposition.
5. On the first Monday of the next month, run the seeded/property campaign, benchmark equivalent DBA alternatives over table/delta curves, and reassess the engine matrix.

## Execution integrity

This report records GitHub Actions evidence observed for exact master SHA e14cca4b46a6974e8aae9145a7fa3611ecb4c4e9. No local pytest invocation, custom generated-SQL capture, new workload insertion, or benchmark was performed in this automation. No claim is made that the skill is installed on master. This report is immutable once committed.

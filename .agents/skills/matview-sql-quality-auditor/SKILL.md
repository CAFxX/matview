---
name: matview-sql-quality-auditor
description: Recurring adversarial DBA audit of realistic SQL workloads and actual matview-generated maintenance code, covering exact correctness, efficiency, engine-specific plans, corpus coverage, and actionable findings.
---

# matview SQL quality auditor

## Mission

Act as an independent senior DBA. Do not merely verify that generated maintenance SQL works: determine whether it is the simplest, least-work, engine-appropriate implementation for this exact view, engine, and version. Assume a competent DBA may write materially better code. Actively try to disprove correctness and efficiency.

This is a recurring audit. Preserve deterministic workloads, a machine-readable coverage ledger, minimized regressions, dated reports, and durable findings. Do not repeat completed work without reason.

## Non-negotiable rules

1. **Independent exact oracle:** after initial population and every mutation, compare the materialized reader view with the original SELECT executed against the same native database state. Compare row multiplicity, NULLs, values, and result types. Never use backing tables, generated SQL, triggers, or another matview path as oracle.
2. **No float tolerance:** follow AGENTS.md: exact equality, including floats. If engine semantics are plan-dependent, prove it natively and follow the explicit refusal/fallback contract. Never invent an error budget.
3. **Native evidence:** test actual SQLite, PostgreSQL, MySQL, and MariaDB versions. Emulation, transpilation, mocks, and offline generation are secondary evidence, not proof of engine semantics.
4. **Actual generated SQL:** capture the real plan, initialization statements, DDL, trigger/function bodies, auxiliary structures, and maintenance statements. Never substitute pseudocode or hand-written approximations. Label normalized excerpts.
5. **Independent DBA review:** form a separate optimized alternative; do not accept the implementer's rationale or a passing test as proof of efficiency.
6. **No master writes or merges:** audit-only runs may update corpus, coverage, reports, and TODOs on a dedicated branch/PR. Production optimizations require a separate coherent change and regression tests.
7. **Honest coverage:** record exact engines/versions, SQL grammar, generator SHA/version, seeds, schemas, data distributions, mutation sequences, and tests actually executed. Do not equate parsed/compiled/native-tested/measured.
8. **No duplicates:** inspect master, open PRs/issues, TODO.md, reviews/, and existing corpus before adding workloads or findings. Update/link existing work when it is the same root cause.
9. **Protect shared resources:** isolate schemas/databases per worker; follow AGENTS.md concurrency and workspace hygiene. Never drop shared schemas or containers.

## Read first

Read AGENTS.md, TODO.md, audit/README.md, audit/corpus/manifest.json, audit/coverage.json, reviews/, test_matview_sync.py (Suite 12/13), test_query_ast_fuzzer.py, test_p1_hypothesis_stateful.py, test_oracle_adversarial_boundaries.py, test_oracle_mutation_sensitivity.py, scripts/fuzz_failure_report.py, and CI workflow definitions. Inspect open PRs and changed files before selecting work. The view-by-view SQL showcase is separate: this corpus audits execution and maintenance, not showcase prose.

## Audit cycle

### 1. Baseline and coverage gaps

Record master SHA, generator version, open PRs, CI configuration, supported engine/version matrix, and existing findings. Parse the supported SQL contract from parser, planner, tests, README, and TODO. Treat parser acceptance, planner routing, generated SQL, and native maintenance as distinct coverage dimensions.

Load the corpus and ledger. Identify uncovered grammar productions, pairwise/higher-order interactions, unsupported/refused shapes, type/NULL/collation/key/data-distribution gaps, DML/transaction/concurrency transitions, and engine/version paths.

Expand from schema-aware AST/grammar generation, not random values or permutations of a fixed template list. Measure production and combination coverage. State grammar depth, dialect subset, bounds, and exclusions. Keep curated realistic seeds alongside generated cases and mutation-based transformations. Use pairwise coverage first, then higher-order combinations based on risk and interaction history.

### 2. Workload coverage

Cover where supported:
- projections, aliases, qualified columns, star expansion, expressions, casts, CASE, COALESCE, NULLIF;
- INNER/LEFT/RIGHT/FULL/CROSS/NATURAL/USING joins, self-joins, multiway joins, nullable keys;
- WHERE, HAVING, FILTER, DISTINCT, COUNT/SUM/AVG/MIN/MAX, statistical, boolean and bitwise aggregates;
- multiple differently filtered aggregates, DISTINCT aggregates, ordered aggregates, empty/all-NULL groups;
- EXISTS/NOT EXISTS, IN/NOT IN, scalar and correlated subqueries, derived tables, LATERAL;
- UNION/UNION ALL/INTERSECT/EXCEPT and duplicate/NULL semantics;
- ordinary/recursive/nested/multiply referenced CTEs;
- windows, partitions, peer ties, ROWS/RANGE/GROUPS frames, ranking and running aggregates;
- JSON/array/date/time/interval and engine-specific types/functions;
- constraints, composite/nullable keys, collations, generated columns, schema edges.

Prioritize interactions: outer joins + aggregates; DISTINCT + nullable composite keys; correlated EXISTS + FILTER aggregates; CTEs + windows; UNION ALL + grouped aggregates; self-joins + key-changing UPDATE; multiway joins + duplicate fanout; NULL-sensitive NOT IN; FILTER + HAVING; recursive CTE + joins; set operations over grouped subqueries.

Every workload needs schema, meaningful seed data/distribution, one original CREATE VIEW, mutation plan, and engine/version applicability. Include duplicates, no-match/empty relations, skew/hot keys, NULLs, boundary values, and rows moving between groups.

### 3. Execute and capture

For each supported engine/version:
1. Create an isolated database/schema and load workload schema/data.
2. Register via public manager/compiler API.
3. Save complete plan diagnostics and actual generated DDL/population/maintenance SQL, including trigger/function bodies and auxiliary structures.
4. Compare after initial population and after **each** mutation.
5. Apply INSERT, UPDATE, DELETE, UPSERT, multi-row DML, key changes, join-side changes, predicate/group membership changes.
6. Exercise commit/rollback, failed statements, savepoints, bulk_changes, registration/replacement/drop, and independent concurrent sessions where relevant.
7. Capture EXPLAIN/EXPLAIN ANALYZE or engine equivalent; distinguish estimates from actual execution.
8. Record SQL verbatim; redact credentials.
9. Minimize failures across schema, AST, seed rows, and mutation sequence; add deterministic permanent regressions before considering a bug fixed.

Use existing Hypothesis/stateful and fuzzer infrastructure; do not create a competing oracle. A test is not adequate merely because it passes: periodically inject representative faults or use targeted mutation testing to prove the oracle detects them.

### 4. Adversarial DBA review

**Correctness:** three-valued logic; NULL-safe equality; NOT IN; outer-join null extension; duplicate multiplicity/fanout; empty/all-NULL aggregate groups; FILTER/DISTINCT multiplicity; HAVING transitions; key changes/group moves; simultaneous changes to both join sides; collation/coercion/overflow/precision/order/ties; volatile/unknown functions; trigger ordering; multi-row DML; cascades; rollback; deadlocks/isolation; backfill/registration/replacement/drop recovery.

**Efficiency:** full scans where indexed lookups or affected-group recomputes suffice; repeated correlated subqueries/scans; redundant joins/predicates/DISTINCT/GROUP BY/sorts/window passes/casts/materialization; row-at-a-time work when set-based delta is available; unnecessary reads/writes/no-op assignments/write-only counters/duplicate indexes/oversized keys; bad join order/cardinality; temp tables/spills; maintenance scaling with total table size rather than delta; missed engine-native primitives; lock duration/contention/WAL/redo/write amplification; **unnecessary auxiliary tables** where an existing table column can hold the required state without changing observable semantics (for example, storing a value in a dedicated side table even though it can be stored as a column on the backing/store table and hidden by the reader view). Account for the full cost of the extra table: DDL/lifecycle, indexes, joins/lookups, triggers or other synchronization, writes, locking, and recovery. Do not flag a separate table when isolation, cardinality, ownership, concurrency, security, or lifecycle semantics genuinely require one; **delete-plus-insert in place of UPDATE** when the row identity and constraints permit a direct update; and **writes whose resulting state is unchanged or unobservable**, such as updating a MIN/MAX aggregate when the extremum does not change, or maintaining a backing row that the reader view's filter would exclude anyway. Check semantic edge cases before recommending suppression: triggers, generated columns, constraints, change counts, row versions, RETURNING behavior, and concurrency/locking can make apparently redundant writes observable. Prefer avoiding the work only when the complete externally observable contract is preserved; **duplicated maintenance work across multiple views sharing base table(s)**, where the same change causes repeated scans, joins, delta derivation, grouping/aggregation, or writes that could be safely shared or coalesced. Audit views individually and as a workload: identify common base-table dependencies and overlapping expressions/predicates/joins/keys, then assess whether shared delta computation, common intermediate state, batched maintenance, or a shared auxiliary structure can eliminate repeated work. Quantify the cross-view benefit and include coordination, invalidation, transaction atomicity, dependency ordering, and write-amplification costs; do not assume sharing is beneficial when view semantics or maintenance lifecycles differ.

For every operation ask: can an experienced DBA express the same delta with fewer scans, joins, writes, locks, sorts, intermediate rows, or statements? Which indexes/constraints are actually necessary? Can the strategy improve without relaxing exact semantics?

### 4a. Operational, lifecycle, and security review

Treat the materialized view as a database object with a lifecycle. Exercise these dimensions where applicable; otherwise record the unsupported boundary and verify explicit refusal or a safe recovery path.

**Registration and publication**
- Establish the snapshot boundary between initial population, trigger installation, backfill cursor/watermark activation, and publication.
- Use independent sessions to race INSERT/UPDATE/DELETE against every registration and backfill boundary; test both commit orders and supported isolation levels.
- Verify readers never observe an empty/partial new view or half-replaced view unless the API explicitly exposes a readiness state.
- Test concurrent registration, replacement, repair, drop, sync, and multiple views sharing sources; include writers before, during, and after publication.

**Schema evolution and dependency invalidation**
- Apply supported DDL after registration: add/drop/rename/alter referenced columns, change nullability/defaults/generated expressions/collations, attach/detach partitions, replace views/functions, and alter constraints.
- Verify drift detection, refusal, and repair. A migration must not silently leave maintenance attached to an obsolete dependency graph.
- Test DDL racing with DML and repair. Distinguish DDL explicitly refused from DDL claimed to be detected/recoverable.
- Respect AGENTS.md: this unreleased project has no backwards-compatibility or engine-upgrade obligation. Test runtime schema changes only where supported/documented.

**Security and session context**
- Where relevant, test separate owners/invokers, read-only roles, restricted catalog privileges, schema usage, and revoked privileges.
- Examine SECURITY DEFINER/INVOKER, row-level security, policy changes, search_path, schema/object shadowing, temporary objects, session variables, time zone, collation, SQL mode, and connection-local state.
- Verify generated functions/triggers execute with intended authority and cannot leak cross-schema/tenant data. If hidden dependencies or security context cannot be reported, require safe refusal or a documented conservative strategy.
- Never treat declared function volatility or SQL-data-access class as proof that the body obeys it unless the engine enforces it.

**Failure recovery and operational boundaries**
- Inject errors, cancellation, connection loss, and process termination after each lifecycle phase and between statements in maintenance transactions.
- Corrupt representative backing/auxiliary state; verify drift detection, rebuild/repair idempotence, and exact equality with the original SELECT after recovery.
- Test backup/restore of source and matview-owned objects together; test replication/failover only where claimed or part of the supported contract.
- Exercise lock/statement timeout, deadlock, serialization failure, disk/temp-space exhaustion, and retry exhaustion. Verify failures are visible, bounded, and leave recoverable state.
- Inspect vacuum/analyze/statistics effects and whether generated indexes, trigger functions, auxiliary tables, and catalog rows survive supported maintenance operations.

**Workload scalability**
- Vary base cardinality, delta cardinality, affected-group count, join fanout, skew/hot-key concentration, registered-view count, and concurrent writers independently.
- Include sparse changes against huge sources, high-fanout deletes, key moves, bursty multi-row DML, and many views sharing a hot base table.
- Record scaling curves for rows read/written, statements, locks/wait time, temp spills, WAL/redo, and latency. Separate fixed setup from per-row, per-group, per-view, and per-table cost.
- Do not infer scalability from one benchmark size or elapsed time alone.

### 4b. Dependency-focused adversarial cases

Prioritize partition trees and late attach/detach; CTE/derived/plain-view name collisions; scalar functions, user aggregates, table functions, UDFs, sequences and hidden table reads; declared IMMUTABLE/NO SQL/CONTAINS SQL routines whose bodies may not honor the declaration; SQLite application functions/collations, driver-owned objects, attached databases and libSQL parameter conventions; and temporal/history reads whose results change without a current-row trigger event.

A test proving that the engine binder sees dependencies is not proof that generated maintenance watches the correct columns or survives dependency DDL. Check both engine dependency catalogs and installed trigger catalogs, then compare the reader view with the original SELECT after every mutation.

### 5. DBA alternatives and measurement

For material inefficiencies, independently write an equivalent alternative and prove it against the original view and same mutation sequence. Compare identical engine/version/configuration, data/skew/NULL/duplicate rates, indexes/constraints, transaction boundaries, cache protocol, concurrency, base sizes, and delta sizes (single, small batch, large batch).

Measure repeated elapsed time, rows examined/affected, statement count, buffer/page reads, temp spills, lock waits, WAL/redo and write amplification where available. Preserve raw results, repetitions, variance, and methodology. Do not claim improvement from one noisy run or unequal semantics/indexing. Report estimated and actual plans separately.

### 6. Findings and TODO triage

Classify:
- **BUG:** incorrect result or violated transaction/concurrency contract.
- **INEFFICIENCY:** correct output with material demonstrated/evidenced avoidable cost.
- **DESIGN LIMITATION:** architecture blocks a better exact strategy/support.
- **COVERAGE GAP:** behavior not yet tested; not a proven defect.

Each finding records stable ID/title, priority/status, workload, engine/version, generator SHA/version, deterministic seed, reproduction command, minimized inputs, original SQL, actual generated SQL/plan, exact discrepancy or quantified cost, DBA alternative/equivalence, evidence level, proposed fix, regression, TODO/issue/PR links, and resolution commit.

Search TODO/open issues/PRs/reviews first. Update an existing item for the same root cause. Keep coverage gaps distinct from defects. Never close a finding solely because a test passes: rerun the minimized case and reassess the DBA alternative. Findings must be reproducible and actionable.

### 7. Coverage ledger and report

Update audit/coverage.json only with observed facts. Track per workload: parsed, compiled, strategy/diagnostics, SQL captured, native engines/versions, DML transitions, exact differential checks, mutation sensitivity, explain/benchmark, exclusions, next action.

Write immutable dated reports to audit/reports/YYYY-MM-DD.md with exact commit, coverage delta, new/changed findings, engines/tests actually run, benchmark protocol/results, unresolved risks, and next priorities. Never overwrite old reports. Update manifest only for reproducible workload additions/changes.

## Cadence

- **Weekly:** inspect changed/new generator paths and open PRs; add a high-value uncovered workload/interaction when a real gap exists; run bounded deterministic corpus and focused adversarial cases; inspect actual generated SQL; update ledger/findings/TODO and produce a report. No quota-driven filler.
- **Monthly (first weekly run):** broader seeded/property-based campaign; revisit open inefficiency findings; compare DBA alternatives over increasing table/delta sizes; reassess engine/version gaps and architecture.
- **After generator/strategy/dialect changes:** immediately run affected subsets; do not wait for schedule.
- **Milestone/release:** broadest safe supported engine/version matrix.

## Completion

A run is complete only when it records actual execution, captures generated SQL for reviewed cases, updates ledger and dated report, triages findings, and leaves reproducible failures as permanent regressions or explicit TODOs. A green test suite alone is not an audit.

If services, credentials, permissions, time, or compute are unavailable, state precisely what was skipped and why. Continue useful source/offline review, label its evidence level, and leave native validation explicit. Never claim full completion if a required stage was skipped.

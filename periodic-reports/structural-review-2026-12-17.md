# Structural review 2026-12-17 (master `c8df11a`)

Scheduled whole-repo review. No previous report exists on any `periodic/*` branch (first run); the
baseline is the structural review of 2026-12-07 that set the "Restructure: engine-native binder" plan
(TODO.md, M0-M7). All numbers below were measured on `c8df11a` (commands: `wc -l`, an AST import-graph
script with Tarjan SCC, `git log --numstat/--name-only`, `test_no_regex_sql_parsing.py --dump`).

## Overall verdict: restructure, continuing the binder plan; no rewrite

The domain decomposition (bind -> plan -> pick strategy -> emit per dialect -> install/maintain) is right,
and the engine-native binder (`matview/binding`, 2.7k lines, self-contained) is the strongest part of the
code. What does not match the domain is the shape around it: one 35k-line mixin class does planning,
strategy selection, maintenance emission and dialect rendering; the strategy "registry" is two enums
and an if/elif ladder; `manager.py` is the churn and bug hotspot. A rewrite would throw away ~320 fix
commits of engine-semantics knowledge and is not justified.

## Key measurements

| Metric | Value |
|---|---|
| Source / tests (lines, `matview/` vs `test_*.py`) | 61.5k / 105.2k (Nov 20: 23.2k / 41.0k; Dec 8: 59.5k / 95.9k) |
| Commits since 2026-11-05 / with "fix" in subject | 745 / 320 (43%) |
| Largest modules | `dialects/base` 7.7k, `manager` 6.7k, `planner` 5.6k, `sql_frontend` 4.6k, `maintenance/single` 4.2k, `pg_statement` 3.5k |
| Top churn (commits touching file) | `manager` 136, `planner` 86, `dialects/base` 83, `_host` 73, `sql_frontend` 52, `single` 52 |
| Top fix churn | `manager` 113, `dialects/base` 67, `planner` 62, `_host` 57, `sql_frontend` 44 |
| Import graph (46 modules) | module-level graph is acyclic; with function-level and `TYPE_CHECKING` imports, one 19-module cycle (compiler, planner, all `maintenance/*`, all `dialects/*`, `manager`, `_host`) closed by `_host`'s type-only imports and the runtime upward import `dialects/sqlite.py:154` -> `manager`; plus a lazy `sql_frontend`/`name_binding`/`logical_ir` cycle |
| `IncrementalViewCompiler` | 4 top mixins + 6 maintenance mixins + 4 dialect mixins; `_host.py` declares 231 method stubs (`MixinHost`) so pyright can see the shared `self` |
| `Dialect.X` branches outside `dialects/` | `manager` 137, `maintenance/single` 105, `sql_frontend` 89, `planner` 72, `connectivity` 53, `join` 34, `zset` 31 |
| Refusal sites (`UnsupportedMaterializedViewError`/`_refuse`) | 218 across 20+ modules |
| Regex/string SQL sites (guard dump) | 287 (ceiling 285 SQL + 20 non-SQL; 403 on Dec 1); `dialects/base` 99, `manager` 62 |
| Root test files / phase-named (`test_pN_*`) | 76 / 21; `test_matview_sync.py` 10.9k, `test_concurrent_backfill.py` 8.6k (was ~1.1k on Nov 17) |
| Open / done TODO items | 431 open checkboxes in a 1,251-line `TODO.md`; `TODO-DONE.md` 385 lines |

Growth: Dec 1-8 src +17.1k/-3.9k, Dec 8-17 src +7.1k/-2.6k, tests +14.3k/-3.4k. The binding model freeze
is holding (net since Dec 8: `sql_frontend` -3, `scope_resolver` -1, `name_binding` +13, `planner` +20) but
nothing of the old model has been deleted yet (M4/M7 not started); `manager.py` grew +310 net.

## Verdicts per subsystem

### 1. Strategy selection and the "registry" (`planner`, `diagnostics`, `engines`, `compiler`) - restructure
Evidence: `engines.MaintenanceStrategy` (3 plan codes) and `diagnostics.Strategy` (7 display names) are
separate vocabularies; `planner.py:3121` `_select_strategy_and_mode_unchecked` is a first-match ladder;
`planner.py:5203-5218` dispatches on `strategy` and a string `_alg_mode` with a bare `else` that routes
any unknown member to `_compile_tier3_atomic_sync` (fails open; no `assert_never` anywhere in `matview/`).
README "How it chooses a strategy" is hand-written prose, not derived; no capability-matrix generator
exists. AGENTS.md requires all four (planner, diagnostics, matrix, README) to derive from a registry;
TODO.md tracks it (ENG-ARCH-1, M0, M5, "One strategy has three names") but it remains unstarted.
Cost: M (2-3 PRs). Risk: medium (touches every compile). Preservation: `m4_census.py` already pins
per-engine strategy counts, stored types, trigger tables and diagnostic codes for every corpus compile;
extend it to pin the chosen (strategy, mode) per view, then (a) M0 exhaustive `match`/`assert_never`,
(b) a `StrategySpec` table (shapes predicate, guarantee, cost class per engine, race-safety) that the
existing ladder reads without changing order, (c) derive diagnostics names, CLI/JSON and a README
table from it (checked by `test_readme_examples.py`). Census diff must be empty at each step.

### 2. Compiler god-class (`compiler`, `planner`, `planner_exact_routing`, `maintenance/*`, `dialects/*`, `_host`) - restructure (staged)
Evidence: ~35k lines share one `self`; `_host.py` (231 stubs, 73 commits, 57 fix commits) exists only to
type that shared state and is a top churn file; maintenance modules carry 34-105 dialect branches each
although `dialects/` exists for that; `_host` type-imports the whole compiler, closing the 19-module
type-level cycle. Target: plan as an immutable value (`ViewSpec` + `BoundView` + chosen strategy) passed to
per-strategy emitters that receive a `DialectRenderer` object, instead of mixins reading each other's
attributes. Cost: L (weeks, 8-12 PRs). Risk: high if done in one go, low strangler-style. Preservation:
golden snapshots of `MaterializedViewPlan` DDL/trigger text for the full corpus per engine (generated
SQL equality is a valid refactoring oracle for a pure move, alongside the live-view differential), then
extract one strategy at a time (tier3 first: 356 lines, simplest), delete its stubs from `_host.py`;
`_host.py` shrinking is the progress metric. Do it after M4 so it moves the post-binder code once.

### 3. `manager.py` (registration, backfill, bulk changes, drift, repair, drop, diff) - targeted refactor
Evidence: highest churn (136) and fix churn (113), 6.7k lines, 161 defs, 137 dialect branches, 62
regex/string SQL sites, 16 refusals; long methods `diff_views` 411 lines, `_pg_trigger_drift` 310,
`bulk_changes` 268, `_register_single_view_spec` 255. Split along
existing seams into `registration`, `backfill`, `bulk_changes`, `drift_repair` modules (like `view_drop.py`
already is), each with a narrow interface over a catalog/connection object; move the 62 string sites to
sqlglot while moving. Cost: M. Risk: medium-high (concurrency/locking; AGENTS.md needs Opus review).
Preservation: pure-move PRs with no behaviour change, concurrency suites (`test_concurrent_backfill`,
`test_registration_concurrent_writers`, `test_p0_bulk_changes_isolation`) on all server engines per step.

### 4. Python binding/typing model (`sql_frontend`, `name_binding`, `scope_resolver`, `sql_type_text`) - rewrite in progress (keep the plan: delete via M4/M7)
Evidence: 6.4k lines frozen; cycle with `logical_ir`; `sql_frontend` has 89 dialect branches; the binder
is in shadow/partial use (M2 server engines done, SQLite not bound). Already the owner's decision; no new
proposal beyond sequencing: SQLite binding (M2 remainder) is the blocker for deleting anything.

### 5. `dialects/` (`base` 7.7k, `pg_statement` 3.5k, `postgres` 2.2k, `sqlite` 1.5k, `emitters` 1.3k, `mysql` 1.0k) - targeted refactor
Evidence: `dialects/base` is the regex hotspot (99 of 287 sites), 67 fix commits, and holds result
typing (frozen). `sqlite.py:154` imports `manager` at run time to dry-run a scratch registration that vets
its own remedies (upward layering violation). Move remedy vetting to the registration layer first
(cheap), then move result typing out with M7. Cost: S for the import, M for the rest. Risk: low.

### 6. `binding/` - keep
Self-contained package (only internal cycle among its own submodules), new, tested by `test_binding.py`;
churn is feature growth, not fixes.

### 7. Tests - restructure (layout), keep (substance)
Evidence: flat root, 21 phase-named files, two monoliths (10.9k, 8.6k; the latter grew 8x in a month);
tests do not mirror `matview/` (no per-module or per-strategy suites, contrary to AGENTS.md "every
strategy ships with its own differential tests"). TODO.md "Restructure and Clean Up the Repository
Layout" already specifies the target. Cost: M, mechanical. Risk: low if `git mv` only and CI selection
by discovery. Preservation: collected test IDs before == after (pytest `--collect-only` diff).

### 8. `TODO.md` - targeted refactor
431 open checkboxes in 1,251 lines mixes plans, findings and design notes; the roadmap items
(M0, registry) sit hundreds of lines apart from their duplicates (lines 34, 222, 273, 522, 541).
Deduplicate and move design text to `docs/`. Cost: S. Risk: none.

## Ranked proposals (owner decides; nothing implemented here)

1. **Strategy registry, M0 first** (subsystem 1). Highest value per cost: closes a fail-open path, is a
   standing AGENTS.md requirement, unblocks M5 and the README/capability matrix generation.
   Steps: census pins (strategy, mode) -> `assert_never` -> `StrategySpec` table read by the existing ladder
   -> derived names/diagnostics/README table. Each step: empty census diff, native PG/MySQL/MariaDB/SQLite.
2. **Enforce layering** (subsystem 5). Move SQLite remedy vetting out of `dialects/sqlite.py` so no
   dialect imports `manager`; add an AST import-layering test (like the regex guard) that forbids new
   upward runtime edges (dialects/maintenance -> manager/cli). One small PR, no behaviour change.
3. **Split `manager.py` along its seams** (subsystem 3), pure moves, one module per PR, before more bulk/
   repair work lands there; concurrency suites on every server engine per step.
4. **Finish SQLite binding (M2 remainder), then M4/M7 deletions** (subsystem 4). Until something is
   deleted, every fix pays for two type models; report removed lines per milestone.
5. **De-mixin the compiler, strategy by strategy, after M4** (subsystem 2), with plan-text golden snapshots
   plus the live-view differential; tests reorganised per strategy in the same moves (subsystem 7).

## Behaviour-preservation rules for all of the above
Characterization first (census + plan-text snapshots + collected-test-ID diff), then strangler steps with
the full suite green and a revertable PR each; no step mixes a move with a behaviour change; the
live-view differential runs on old and new paths (`m4_differential`) before old code is deleted; each
production step gets an independent Opus review.

## Compared with the previous report
No previous `periodic/` report. Against the 2026-12-07 baseline: binder M1/M2 (server) and M3 landed
(+2.7k lines in `binding/`), the regex guard ceiling fell 403 -> 285, the freeze holds; M0, M4-M7 and the
registry have not started, `manager.py` (+310 net) and `test_concurrent_backfill.py` keep growing.

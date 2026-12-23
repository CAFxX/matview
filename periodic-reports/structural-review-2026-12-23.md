# Structural review 2026-12-23 (master `681b224`)

Scheduled whole-repo review. Previous report: `periodic/structural-review-2026-12-17` (master `c8df11a`).
Master history was rewritten on 2026-12-18 (new root `de19a8f`, 213 files in one commit; `c8df11a` is not
an ancestor), so churn below covers only the 83 commits since then; size deltas compare trees
(`git diff --numstat c8df11a..HEAD`). Commands: `wc -l`, an AST import-graph script (top-level, lazy and
`TYPE_CHECKING` imports, Tarjan SCC), `git log --name-only`, `test_no_regex_sql_parsing.py --dump`, `grep -c`.

## Overall verdict: restructure, continuing the binder plan; no rewrite

Unchanged from 2026-12-17. The domain decomposition (bind -> plan -> pick strategy -> emit per dialect ->
install/maintain) is right and `matview/binding` remains the strongest part. None of the five proposals of
the last report has started; the code they target keeps growing. New this week: session-setting
handling (MySQL trigger pins, time-zone analysis) became a cross-cutting concern with no owning module,
and the frozen model gained new private scope/type analysis.

## Key measurements (previous value in brackets)

| Metric | Value |
|---|---|
| Source / tests (lines) | 67.3k [61.5k] / 114.0k [103.0k]; +5.8k src in 6 days, 5.0k of it in the squashed root |
| Commits since 12-18 / "fix" in subject | 83 / 42 (51% [43%]) |
| Largest modules | `dialects/base` 7.9k, `manager` 7.2k [6.7k], `planner` 6.4k [5.6k], `sql_frontend` 4.9k [4.6k], `maintenance/single` 4.7k [4.2k] |
| Net growth per file | `planner` +832, `binding/_pg_guc_output` +721 (new), `nondeterminism` +565, `single` +543, `manager` +499, `tier2` +362, `view_drop` +323, `sql_frontend` +309, `dialects/base` +267 |
| Churn since 12-18 (all / fix) | `manager` 18/15, `planner` 10/7, `dialects/base` 8/5, `logical_ir` 7/6, `binding/_pg_evidence` 7/7, `_host` 7/5 |
| Import graph (48 modules) | module-level acyclic; runtime cycle `compiler`/`dialects`/`dialects.sqlite`/`manager` (upward `dialects/sqlite.py` -> `manager`, still present); with type-only imports the same 19-module cycle through `_host`; lazy `sql_frontend`/`name_binding`/`logical_ir` cycle unchanged |
| `_host.MixinHost` stubs | 252 [231] |
| `Dialect.X` outside `dialects/` | `manager` 149 [137], `single` 108 [105], `sql_frontend` 104 [89], `planner` 80 [72], `connectivity` 56 [53] |
| Regex/string SQL sites (guard dump) | 255 [287]; ceiling 235 SQL + 20 non-SQL [285]; `dialects/base` 68 [99], `manager` 62 [62] |
| `assert_never` in `matview/` | 0 [0] |
| Root test files / phase-named | 84 [76] / 21 [21]; `test_matview_sync.py` 10.5k, `test_concurrent_backfill.py` 8.6k |
| `TODO.md` | 477 open checkboxes [431], 1,386 lines [1,251] |

## Verdicts per subsystem

### 1. Strategy registry (`engines`, `diagnostics`, `planner`) - restructure (unchanged, unstarted)
Evidence: still two vocabularies (`engines.MaintenanceStrategy`, `diagnostics.Strategy`) joined by a
hand-kept map `planner.py:5242 _DIAGNOSTIC_STRATEGY`; selection is `if strategy == ...` chains
(`planner.py:2178, 2306, 3873, 5268, 5563, 5674, 5712`) with an `else` that falls through to full refresh;
no `assert_never`; README "How it chooses a strategy" (`README.md:145`) is hand-written; no
capability-matrix generator. AGENTS.md requires all four consumers to derive from one registry; TODO
items M0 (`TODO.md:30`), ENG-ARCH-1 (`:211`) and "One strategy has three names" (`:258`) are open.
Cost M (2-3 PRs), risk medium. Preservation: extend `m4_census.py` to pin (strategy, mode) per corpus
view; then `match` + `assert_never`; then a `StrategySpec` table read by the unchanged ladder; then
derive diagnostics, CLI/JSON and a README table (checked by `test_readme_examples.py`). Empty census
diff and native PG/MySQL/MariaDB/SQLite runs per step.

### 2. Compiler god-class (`compiler`, `planner*`, `maintenance/*`, `dialects/*`, `_host`) - restructure (staged, after M4)
Evidence: `_host` stubs +21 in a week (252); `planner` +832 net and `single` +543 net land in the shared
`self`; maintenance modules keep 32-108 dialect branches each; the 19-module type-level cycle is
unchanged. Target as before: an immutable plan value passed to per-strategy emitters that take a
`DialectRenderer`. Cost L (8-12 PRs), risk low if strangler-style. Preservation: golden plan-text
snapshots per engine for the corpus plus the live-view differential; extract tier3 first; `_host` stub
count is the progress metric (it should fall, it rose).

### 3. `manager.py` - targeted refactor (more urgent)
Evidence: top churn and fix churn again (18/15 of 83 commits), 7.2k lines, 177 defs, 149 dialect branches,
62 regex/string SQL sites (no reduction while `dialects/base` fell 99 -> 68); long methods unchanged or
longer: `diff_views` 415, `_pg_trigger_drift` 308, `bulk_changes` 267, `_register_single_view_spec` 256,
`_backfill_incrementally_with_cursor` 227. Split along seams into `registration`, `backfill`,
`bulk_changes`, `drift_repair` (as `view_drop.py` already is). Cost M, risk medium-high (locking;
Opus review required). Preservation: pure-move PRs; `test_concurrent_backfill`,
`test_registration_concurrent_writers`, `test_p0_bulk_changes_isolation` on every server engine per step.

### 4. Session-setting dependence (new) - targeted refactor
Evidence: knowledge of which session settings a view or trigger depends on is spread over 10 modules
(`nondeterminism` 14 mentions of `group_concat_max_len`/`div_precision_increment`/`time_zone`/`sql_mode`,
`manager` 28 pin-related lines, `view_drop` 16, `planner` 13, `logical_ir`, `dialects/{base,mysql}`,
`engines`, `connectivity`, `binding`). New this week: `nondeterminism.session_settings_a_view_may_read`,
`planner._mysql_trigger_session_pins`, `_mysql_group_concat_cut_message`, `_mysql_utc_maintenance`;
`binding.RegistrationSession` is documented in AGENTS.md as the list of binding settings but is not the
source the trigger pins read. 5 of the 10 commits touching `planner`/`sql_frontend` since 12-18 are session-setting
fixes or pin narrowing. Cost S-M, risk medium (concurrency-free, but every MySQL trigger body). Proposal: one
`session_dependence` module owning (setting -> what reads it -> pin/refuse), consumed by planner,
manager and drift. Preservation: census of the pinned settings per corpus view and per `sql_mode`
variant, pure move first.

### 5. Python binding/typing model (frozen; delete via M4/M7) - rewrite in progress
Evidence: the freeze is being eroded, not just held. `sql_frontend` +309 net, `name_binding` +26,
`native_functions` +44, `planner` +832 (frozen result typing). New private scope and type analysis since
12-17: `planner.py:252 _columns_read_per_table` (own innermost-SELECT name resolution),
`nondeterminism.py:428 _timestamp_resolver` with its own set-operation `common_type`,
`_TimestampZoneAnalysis` (~240 lines), `_may_hold_timestamp`. AGENTS.md: "No private scope walkers, name
resolvers or type inference in `planner`". M2 SQLite, M4 and M7 have not started, so nothing has been
deleted and each new fix pays for two models. Proposal: route these analyses through
`matview.binding` (column reads and types are engine facts) or a tokenizer over-approximation; add a
guard test that counts `ScopeResolver(` construction sites and `find_ancestor(exp.Select)` scope walks
outside the frozen modules, ratcheted like the regex guard.

### 6. `dialects/` - targeted refactor (unchanged)
Regex sites in `base` fell 99 -> 68 (good). The upward runtime import `dialects/sqlite.py` -> `manager`
(SQLite remedy vetting by scratch registration) is still there. Cost S, risk low.

### 7. `binding/` - keep
Grew to 3.9k with `_pg_guc_output` (721) and `_pg_evidence`; 7 of 7 `_pg_evidence` commits are fixes, the
first fix cluster in this package. Watch it; the internal 5-module runtime cycle is package-private.

### 8. Tests - restructure (layout), keep (substance)
84 flat root files (+8 this week, all at root), 21 phase-named, no per-strategy or per-module suites;
tests grew +11k in 6 days. TODO "Restructure and Clean Up the Repository Layout" (`TODO.md:1254`) open.
Cost M mechanical, risk low; preservation: identical `pytest --collect-only` IDs before and after.

### 9. `TODO.md` - targeted refactor
477 open checkboxes (+46) in 1,386 lines; roadmap items still duplicated (M0 at `:30` and ENG-ARCH-1 at
`:211`). Cost S, risk none.

## Ranked proposals (owner decides; nothing implemented here)

1. **Strategy registry, M0 first** (subsystem 1). Unchanged rank: closes a fail-open path, is a standing
   AGENTS.md requirement, unblocks M5 and the generated README/capability matrix. Census pin ->
   `assert_never` -> `StrategySpec` table -> derived names/diagnostics/README.
2. **Enforce the freeze and layering mechanically** (subsystems 5, 6). One small PR: an AST guard that
   ratchets private scope resolution sites outside the frozen modules and forbids upward runtime imports
   (dialects/maintenance -> manager/cli); then move SQLite remedy vetting out of `dialects/sqlite.py`.
   Evidence that review alone does not hold the freeze: +1.2k net lines in frozen modules in 6 days.
3. **Split `manager.py` along its seams** (subsystem 3), pure moves, one module per PR; it is the fix
   hotspot in both review windows.
4. **Give session-setting dependence one owner** (subsystem 4), derived from or registered beside
   `binding.RegistrationSession`; pure move first, then delete duplicated setting lists.
5. **Finish SQLite binding (M2 remainder), then M4/M7 deletions, then de-mixin the compiler**
   (subsystems 5, 2), with tests reorganised per strategy in the same moves (subsystem 8).

## Behaviour-preservation rules for all of the above
Characterization first (`m4_census` extended to strategy/mode and session pins, golden plan-text
snapshots, collected-test-ID diff), then strangler steps with the full suite green and a revertable PR
each; no step mixes a move with a behaviour change; `m4_differential` runs old and new paths against the
live view before old code is deleted; every production step gets an independent Opus review.

## Compared with the previous report (2026-12-17)
- Better: regex/string SQL sites 287 -> 255 and ceiling 285 -> 235; `dialects/base` regex sites 99 -> 68.
- Unchanged: overall verdict, import cycles, the upward `dialects/sqlite` -> `manager` import, no registry,
  no `assert_never`, M0/M2-SQLite/M4-M7 unstarted, test layout.
- Worse: fix share 43% -> 51%; `_host` stubs 231 -> 252; `manager` +499, `planner` +832 net; dialect
  branches outside `dialects/` up in every measured module; new private scope/type analysis in frozen
  areas; open TODO items 431 -> 477.
- New: subsystem 4 (session-setting dependence) and proposal 2's freeze guard. Master history was
  rewritten on 12-18, so long-range churn can no longer be measured from `git log`.

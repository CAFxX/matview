# M4: compile from the bound form (design)

Status: proposal for restructure milestone M4 (TODO.md, "Restructure: engine-native binder"). Base: master
`87a8c78a` (M1 binder, M2 stored engine types, M3 trigger set from engine dependencies). No production code
changes here. Section 6 lists the decisions that belong to the owner.

## 0. Summary

- **Recommendation: restructure (strangler), not rewrite.** Keep the planner, the strategies and the code
  generators. Replace what feeds them: the view text as written plus the Python binding and typing model is
  replaced by the engine's bound form. The front end that goes away is about 8.5k LOC and accounts for 50% of the
  sampled defects (FE+TY+FN, structural review of 2026-12-07). The code generators hold about 35k LOC of
  engine knowledge and account for 5% (ALG).
- **First slice: S0**, a characterization census and an old-versus-new differential harness, with no production
  change. The measurement below shows why it has to come first: feeding the canonical text to today's front end
  unchanged loses support for 12% of the views.
- **Ordering constraint, measured:** engine typing of every stored column (S3) must land before the compiler reads
  the canonical text (S4). Without it, schema-qualified canonical text defeats the typing model.
- **Owner decisions needed:** offline generation for server engines (shadow engine: user DSN or managed container),
  persisting the bound form in the catalog (drift checks and replicas), and the oracle for MySQL ROLLUP keys
  (section 6).

## 1. What the old front end does, and what must be preserved

### 1.1 The old front end (measured at 87a8c78a)

| Module / part | LOC | Fix commits / all since 2026-11-05 | Role the bound form replaces |
|---|---:|---:|---|
| `sql_frontend.py` | 4,627 | 43 / 49 | Lexing (dollar quotes, heredoc, `U&`, `/*! */`), parsing the text into `ViewSpec` strings, plain-view inlining (333), CREATE TABLE parsing (`parse_table_schema` 461 + `_extract_declared_types_and_sanitized_ddl` 145) |
| `name_binding.py` | 726 | 11 / 12 | Qualification passes and capture refusals: 414 LOC (`qualify_pg_view_sources`, `_qualify_relations`, `_refuse_shadowed_qualified_columns`, `strip_mysql_qualified_columns`, `_refuse_shadowed_mysql_qualified_columns`). The rest (dollar quoting, pinned `search_path`, MySQL temp-table guards) is codegen environment and stays |
| `scope_resolver.py` | 494 | 0 / 1 | Scope resolution for typing and the float audit |
| `sql_type_text.py` | 555 | 0 / 2 | Parsing type text (collations, arrays, modifiers) |
| typing in `dialects/base.py` | about 4,050 in 40 functions | 66 / 79 (whole file) | `_infer_ast_expr_storage_type` (1,105), `_common_storage_type` (467), `_infer_cte_or_subquery_col_type` (464), `_exact_numeric_precision_scale` (419), ... |
| typing in `planner_exact_routing.py` | 293 | 27 / 35 (whole file) | Storage types of routed and auxiliary aggregates |
| `native_functions.py`, `key_collation.py` | 756 + 411 | 16 / 18, 7 / 7 | Catalog classification of functions; collation-key soundness |
| Capture refusals elsewhere | 46 | | `_refuse_pg_join_using_alias` (sql_frontend, 40), `_having_subquery_could_capture_group_column` (planner, 21), `_refuse_sources_differing_only_in_case` (compiler, 25) |
| `/*! */` and `U&` handling | 85 | | `_has_mysql_executable_comment` + `_refuse_mysql_executable_comments` (62), `_refuse_unreadable_unicode_identifiers` (23), 7 call sites |
| Regex SQL parsing | 268 SQL-PARSING ratchet entries | | `test_no_regex_sql_parsing.py` ALLOWLIST: 99 in `dialects/base.py` (mostly typing), 62 in `manager.py`, 17 in `postgres.py`, 11 in `connectivity.py` (SQLite DDL introspection) |

`sql_frontend` is imported by 24 of the 46 production modules. Its parsed fields (`raw_expr`, `where_clause`,
`having_clause`, `on_condition`) are strings, and the strategies splice them into 382 SQL f-strings. M4 changes
where those strings come from, not that they are strings. Turning the IR into an algebraic tree is the rewrite option
of section 5.

**What stays a front-end task after M4.** Splitting the bound AST into `ViewSpec` fields (FROM/joins, select
items, aggregates, GROUP BY, HAVING, set operations, windows). The HAVING and compound-aggregate decomposition.
Inlining nested views into base-table reads, because the algebraic strategies need base tables; it is fed with the
canonical text of each nested view. The function-volatility tables for MySQL/SQLite built-ins, which no catalog
lists (`nondeterminism.py`). The codegen environment in `name_binding` (pinned path, dollar quoting, temp-table
guards).

### 1.2 Behaviour inventory (characterization), measured

I measured this with a pytest plugin that wraps `PlannerMixin.compile` and `UnsupportedMaterializedViewError`. It ran
on 9 modules: `test_matview_sync`, `test_query_ast_fuzzer`, `test_query_ast_materialization`,
`test_sql_construct_showcase`, `test_p1_engine_codegen`, `test_p1_dialect_parsing`, `test_native_result_types`,
`test_binding` and `test_engine_dependencies`. No server was running, so the 65 native-server tests were skipped and
the PostgreSQL/MySQL/MariaDB numbers are **offline** (model-typed) compiles. SQLite is native: 420 of its 539
compiles were bound by the engine.

| Engine | algebraic_delta | group_scoped_delta | atomic_query_sync (full refresh) | refused | total |
|---|---:|---:|---:|---:|---:|
| SQLite 3.46.1 | 268 | 76 | 195 | 0 | 539 |
| PostgreSQL (offline) | 321 | 33 | 108 | 73 | 535 |
| MySQL (offline) | 432 | 72 | 76 | 106 | 686 |
| MariaDB (offline) | 113 | 49 | 82 | 74 | 318 |

Classification of the 253 refusals:
- **Typing-model or type-derived refusals:**
  - MySQL 76, e.g. "uses MAX(ti) ... whose result type the server derives", and window MIN/MAX over BIT.
  - PostgreSQL 59: set-operation arm conversion, `to_jsonb` type unknown, and 12 pseudo-type `record` columns, which are inherent.
  - MariaDB 16.
- **Engine-defect policy refusals:** MariaDB 49 + 8 and MySQL 30 (wrong answers of quantified/`IN` subqueries). These stay.

Across all compiles, 878 refusal objects were raised from 21 sites, most of them caught for fallback. The typing
sites are `_enforce_mysql_minmax_typing` (86), `_common_storage_type` (9), `_mysql_widened_minmax_type` (6),
`_union_all_common_ctx` (4) and `_exact_routing_storage_type` (3).

**What must be preserved (the M4 acceptance contract):**
1. No view supported today loses its strategy, per engine:
   - a new refusal, or a downgrade (algebraic -> group-scoped -> full refresh), is a regression unless it is traced
     to a proven old bug, which is then pinned as a regression test against the live view.
   - Strategy upgrades and refusals that become supported are allowed, and each one needs oracle evidence.
2. The stored column types equal the bound ones (the M2 postcondition), extended to every stored column (S3).
3. The trigger set equals the engine's dependencies (M3).
4. The oracle (the live view on the same native state) passes after population and after the DML transitions
   that the existing suites drive.
5. The diagnostics announce every fallback with the fixed lead phrases (AGENTS.md).

The census above is the local baseline. S0 records the native counts in CI, because the local run cannot.

### 1.3 Load-bearing measurement: canonical text through today's front end

`scratch canon_exp.py` (not kept) took 300 views generated by `SchemaAwareSelectFuzzer` (seeds 0-299) over a 3-table FK
schema. It bound each view natively (`binding.bind_view`), then compiled offline twice: once from the text as
written and once from `BoundView.canonical_sql`. The results were identical on PostgreSQL 18.7 and MySQL 8.4.13:

| text as written -> canonical text | count |
|---|---:|
| same strategy | 265 (263 full refresh, 1 algebraic, 1 group-scoped) |
| full refresh -> refused | 31 |
| algebraic -> refused | 2 |
| group-scoped -> refused | 1 |
| algebraic -> full refresh | 1 (a CTE: both engines print the CTE's projection explicitly) |

- **All 34 new refusals are `FLOAT_PLAN_DEPENDENT_REFUSED` on `sum(t.t1_id)`.** The canonical text
  schema-qualifies relations (`public.vs1_t2`, `` `d`.`vs1_t2` ``). The typing model cannot find those in its
  schema dictionary, so it types an INTEGER sum as unknown, and unknown is treated as float.
- **Lesson:** the model cannot simply be pointed at the canonical text. Types must come from the engine before
  the text switch (S3 before S4), and the CTE downgrade must be investigated in S4.
- **The fuzzer is a weak corpus for this question.** 88% of its views take full refresh. The S0 census must use
  the corpora above, which are 66% incremental.
- **Smaller findings:**
  - `pg_get_viewdef` ends with `;`, and sqlglot then falls back to `Command` for the derived `CREATE VIEW`. The
    `;` must be stripped by tokens.
  - MySQL prints `count(0)` for `COUNT(*)` and names unaliased columns by source text (`SUM(`t`.`t1_id`)`), which
    fixes the `col_N` defect (TODO P1) once names come from the bound form.

## 2. The intermediate representation the compiler consumes

### 2.1 BoundView v2 (extends `matview.binding.BoundView`; fields today: `canonical_sql`, `outputs`, `relations`, `base_reads`, `functions`, `settings`, `caveats`)

```python
@dataclass(frozen=True)
class CanonicalForm:
    dialect: str                       # sqlglot dialect of the engine
    sql: str                           # canonical text, trailing ';' removed by tokens
    ast: sqlglot.exp.Query             # parsed once, frozen (copy-on-use)
    resolution: Literal["engine", "engine_verified"]  # who qualified it (2.2)
    nested: Mapping[Tuple[str, str], "CanonicalForm"]  # view relations read, for inlining

@dataclass(frozen=True)
class NotCompilable:                   # bottom rung: full refresh of the ORIGINAL text
    reason: str                        # parse failure, unverifiable qualification, ...

@dataclass(frozen=True)
class BoundView:  # existing fields unchanged, plus:
    canonical: CanonicalForm | NotCompilable
    base_shapes: Mapping[Tuple[str, str], TableShape]  # from the catalog: columns (native type,
        # collation, NOT NULL, generated), PK, unique keys, FKs (with actions), SQLite STRICT/WITHOUT ROWID
    bind_source: Literal["server", "shadow"]           # 3.2
```

**AST invariants**, asserted at construction and failing fast:
- Every `Table` is schema-qualified.
- Every `Column` outside a USING/NATURAL merged column carries a qualifier that names a FROM item visible in its scope.
- No `*` remains.
- Output names and their order equal `outputs`.

**Expression typing.** `binding.type_expressions(bound, scope, exprs, connect) -> Tuple[OutputColumn, ...]` gives
the engine's type and collation for any expression the planner stores: the AVG/VAR auxiliary SUM, COUNT and SUM2
columns, the group-key columns, `__grp`, `__mv_pk` and the join-source keys. It works through one helper view over
the same FROM scope, created and read in the same owned bind transaction, and it is batched, so each compile adds one
round trip. This removes the need for any Python result typing (structural review 3.1, "helper view").

**Consumption.** `spec_from_bound(bound) -> ViewSpec` is the only new front-end entry point:
- It splits `canonical.ast` into the existing `ViewSpec` fields, rendered from the AST in the engine dialect.
- It sets `native_result_types` for every stored column from `type_expressions`.
- It sets `engine_tables`/`engine_read_columns` as M3 does today.
- `TableSchema` is built from `base_shapes`, not from DDL text.

The planner, routing and strategies keep their interfaces. The capture checks have nothing left to check, because
there is no unqualified name left to capture.

### 2.2 How each engine obtains it

- **PostgreSQL:**
  - Text: `pg_get_viewdef(oid)` under `search_path=''`, as today. It qualifies relations, expands `*` and
    `TABLE`, decodes `U&`, and resolves the capture case (structural review section 4).
  - USING/NATURAL joins are printed as joins, not rewritten as ON. Any merged column left unqualified is resolved
    by sqlglot's qualifier in `spec_from_bound`, and S1 checks the result against `base_reads` (exact column sets).
  - Nested views come from `pg_get_viewdef` of each `relations` entry of kind `view`.
  - Types come from `pg_attribute`.
- **MySQL / MariaDB:** `information_schema.VIEWS.VIEW_DEFINITION`, as today.
  - Every column is qualified (`` `db`.`t`.`c` `` or `` `alias`.`c` ``), and USING/NATURAL are rewritten as ON.
  - Executable comments are already applied as the server does: MySQL executes `/*!80000 ... */`, MariaDB drops
    it. These are engine semantics, inherited.
  - Charset introducers and collations of the registering session are frozen into the text. Session settings
    frozen at registration is a decided policy.
  - Types come from `COLUMNS` plus the M2 read-back.
- **SQLite:** there is no qualified canonical text, because SQLite stores the text as written. The proposed source
  of resolution is **sqlglot qualification checked by the engine**:
  1. Qualify the text as written with `sqlglot.optimizer.qualify`, using the schema of the private bind database
     (`PRAGMA table_xinfo`, temporary shadows included).
  2. Accept the result only if the `EXPLAIN` bytecode of the qualified text equals that of the original text in
     that same database.
  3. Otherwise mark it `NotCompilable` (full refresh of the original).

  A probe on SQLite 3.46.1 / sqlglot 30.33 gave identical programs for 8 of 8 shapes. The shapes were GROUP BY,
  join, USING, NATURAL, a derived table with `IN`, a correlated scalar subquery, a CTE named like its base table, and
  `upper()`/`TOTAL` with a `GROUP BY 1`. Aliases do not change the program. The check caught 4 of 4 deliberate
  mis-resolutions: NATURAL reduced to one key, the wrong table's `g`, an added `COLLATE binary`, and a different
  function. The bytecode is the engine's own resolution, so this check is engine-verified and not a second model.
  Its limits are recorded in S1:
  - Programs from different library versions differ, so the check is valid only within one database and version.
  - Application functions are stubbed in the private database (M3 caveat).
  - libSQL has no authorizer, and its `EXPLAIN` must be probed.

  Types: declared types and affinity from `table_xinfo`, with the STRICT type map. This closes the M2 SQLite
  remainder and the P1 affinity defect.

## 3. Strangler sequence

Each slice is one PR, independently shippable, with the full suite green, an Opus review (effort high for S2-S5)
and a rollback point (revert the PR, or a per-engine switch where noted). Deletions happen only after the
differential (S0) shows no lost support for the path being deleted. Sizes are production LOC unless marked "test".

| Slice | Content | Deletes | Size | Risk |
|---|---|---|---|---|
| **S0** (first) | Characterization census: a test-side hook records (engine, strategy, stored types, trigger tables, diagnostic codes) per corpus view. Golden JSON per engine, native in the CI server jobs. `m4_differential(old, new)` compares two compile paths on the same native state and runs the oracle on both. Corpora: the 9 modules of 1.2 plus the rv grids. | nothing | +400 test | low |
| **S1** | BoundView v2 in shadow mode: `CanonicalForm` (token-stripped `;`, parse status), `nested`, `base_shapes`, `type_expressions`, SQLite qualify + EXPLAIN verification. `test_binding` compares it with the model and with `base_reads`. | nothing | +700 / +500 test | low-medium |
| **S2** | Offline through a shadow engine (decision 6.1): `generate`/`generate_materialized_view(schema_text)` bind on SQLite in-process or on a server shadow. The plan records `bind_source` and version, and apply re-binds and refuses on mismatch. | Offline-only emulations (`TOTAL` on servers, MySQL `FULL JOIN` emulation). Offline model typing becomes dead (deleted in S6). | +400 / -300 | medium (CLI surface, Docker dependency) |
| **S3** | Every stored column engine-typed through `type_expressions` (auxiliary, key, `__grp`, PK), all engines, SQLite included. The M2 postcondition is extended to every stored column. The model's types still run, and in tests they are asserted equal to the engine's. A disagreement there is logged, and the engine type wins. | `_enforce_mysql_minmax_typing` and the other typing refusals of 1.2, where the oracle confirms the view | +500 / -400 | medium-high (AVG/VAR readers, MariaDB DOUBLE(M,D) reader, TODO P0 group keys) |
| **S4** | PostgreSQL compiles from `spec_from_bound` (per-engine switch, default on), gated by the S0 differential: per-strategy counts must not drop. Investigate the CTE downgrade of 1.3. | `qualify_pg_view_sources`/`_qualify_relations`/`_refuse_shadowed_qualified_columns`, `_refuse_pg_join_using_alias` and the `U&` refusal on the PG path | +600 / -350 | high |
| **S5** | MySQL/MariaDB compile from `spec_from_bound`; `count(0)` and source-text output names handled; executable comments supported. | `strip_mysql_qualified_columns`, `_refuse_shadowed_mysql_qualified_columns`, the `/*! */` refusal | +300 / -250 | high |
| **S6** | SQLite compiles from `spec_from_bound` (engine-verified qualification). Then the deletions of M4: the typing model (base.py `_infer_*`/`_common_storage_type`/`_exact_numeric_precision_scale`, routing types, `sql_type_text`, the typing half of `scope_resolver`), the remaining capture refusals (`_having_subquery_could_capture_group_column`, case-only sources), and regex schema parsing (`parse_table_schema`, SQLite DDL introspection, `_create_table_ddl` regexes): `base_shapes` from the catalog replaces them. The ratchet allowlist shrinks in the same PR. Split into two or three PRs, typing first. | about -6,000 | -6,000 / -1,500 test | medium (deletion only, behind a green differential) |

**Per-slice behaviour preservation** (owner's rule):
1. Inventory: the S0 golden counts for the slice's engine.
2. Characterization: the golden census plus the existing oracle suites, unchanged.
3. Differential: old path versus new path on the same native database and the same corpus, compared for strategy,
   stored types, triggers and oracle equality. Every disagreement is triaged against the live view. A model bug
   becomes a pinned regression test; a new-path bug blocks the slice.
4. Independent review: an Opus review that has not seen the implementer's conclusions.

Old and new coexist only inside one slice, behind the switch. The switch and the old path are deleted in the next
slice, which keeps the two-sources-of-truth window (the rv391 failure mode) to one PR at a time.

**Totals:**
- Size: about +2.9k / -7.3k production LOC; tests +0.9k / -1.5k (model unit tests deleted with the model).
- Effort: about 3-4.5 agent-weeks at the current review standard (structural review: 1-2 weeks for M4 alone, plus
  S2/S3, which it priced under M2/M7).
- Risk: concentrated in S3-S5. S0 lowers it by making every regression a counted, reproducible diff.

M7 then deletes what is left of `sql_frontend`, which is lexing and splitting now unused on every path.

## 4. Gates added by M4 (cost-aware)

- The S0 census goldens run in the existing per-engine jobs. They reuse compiles the suites already perform, so they
  add no new database work: a hook plus one JSON comparison.
- The SQLite EXPLAIN check runs on every registration. It costs 2 `EXPLAIN` statements in a private database
  (microseconds to milliseconds).
- A spelling-metamorphic generator (structural review 7.2) is added in S4: N spellings of each generated view must
  give the same canonical form, strategy and MV. It is the direct test of "capture is impossible", so it lands with
  the deletion of the capture refusals.

## 5. Rewrite of the compiler versus strangler

A rewrite would mean a new algebraic IR over the bound AST, plus all strategies regenerated from it (tier-1
single/join/z-set/UNION ALL, tier-2, tier-3, PG statement-level).
- **Cost:** about 30k LOC of strategy and dialect code to re-derive (`maintenance/` 10.9k, `dialects/` 17.6k minus
  typing, `planner*` 6.9k). That is roughly 10-16 agent-weeks before parity, and parity must again be proven with
  the same S0 differential.
- **Risk:** the ALG/ENG defect classes (9% of defects) are encoded in about 600 commits of engine workarounds:
  MariaDB subquery cache, MySQL trigger pushdown, InnoDB key limits, PG transition tables. A rewrite would
  rediscover them one review round at a time, which is the failure mode the structural review measured.
- **Benefit:** it removes string splicing (382 f-strings). That class is not where the defects are (FE/TY are),
  and M4 already makes the strings come from a qualified, engine-normalized text.

**Verdict:** a rewrite is more expensive (about 3x) and less safe, and its behaviour preservation is the same
differential with a much larger surface. **Recommend restructure**, the strangler of section 3. Keep the
strategies, with a targeted refactor of their inputs only. Revisit an algebraic IR after M5, once key-scoped
recompute has replaced the tier-2 emitters and the remaining codegen surface is measured.

## Decided by the maintainer 2026-12-14. 6. Owner decisions (with recommendations)

1. **DECIDED: shadow engine (a); refusal with the remedy (b) when no shadow is given; (c) rejected.** **Offline generation for PostgreSQL/MySQL/MariaDB** (`matview generate --schema`, `generate_materialized_view(schema_text)`,
   replicas/hot standbys that cannot bind). Options:
   - (a) A **shadow engine**. `--bind-db <dsn>` is a scratch server of the target version that the user provides;
     `--shadow docker` has matview start `<engine>:<version>` with a memory limit, apply the schema DDL, bind, and
     `docker rm -fv` it. The plan records the source and version, and apply re-binds on the target and refuses on a
     mismatch.
   - (b) Refuse offline generation for server engines. Require `--db` (a primary) or a dev server.
   - (c) Keep the Python model for offline use only.

   **Recommend (a), with (b) as the behaviour when no shadow is given** (refusal with that remedy). Reject (c): it
   keeps two sources of truth and blocks M7. SQLite offline needs nothing, because the in-process library is the
   engine (version recorded). Docker becomes an optional dependency of the CLI only.
2. **DECIDED: yes.** **Persist the bound form in matview's catalog** (canonical text, outputs, dependencies, settings, version) at
   registration. Drift, repair and `diff` would compare against it and re-bind only on a primary when needed. This
   resolves the M2 review findings (one bind per view per drift check; a transient bind failure reported as
   `invalid`) and lets a replica answer `diff`. **Recommend yes.** The project is unreleased, so the catalog schema
   just changes.
3. **DECIDED: the oracle is a read of the live view.** **The oracle when a read of the live view differs from the bare query** (MySQL ROLLUP keys: BIGINT in the view,
   INT in the query; open in M2 review). **Recommend: a read of the live view.** The user's object is a view, and the
   bound form is the view's. AGENTS.md should be amended to say so.
4. **DECIDED: confirmed; the canonical text keeps the engine's own semantics, with session settings frozen at registration.** **Confirm that the canonical text inherits engine semantics that differ from the text as written in another
   engine.** For example, MariaDB drops a `/*!80000 */` body and MySQL executes it, and the MySQL charset
   introducers of the registering session are frozen into the definition. **Recommend confirm.** This is the same
   policy as the decided "session settings frozen at registration", applied to the text.

Within my authority, decided here and not asked:
- A canonical text that does not parse or does not verify takes the announced full refresh of the original text.
  This follows the maximal-support principle, since full refresh needs no parsing.
- S0 goes first.
- The per-engine switch is deleted in the slice after it lands.

## 7. Known exclusions and open measurement

- **Not measured:**
  - Native server counts of the census (S0 records them in CI).
  - PG 13/15/16, MySQL 9.7 and MariaDB 10.11/11.8/12.3 canonical forms.
  - sqlglot parse rate of `pg_get_viewdef` output beyond the 300 fuzzer views (all 300 parsed, with the `;`
    warning).
  - The SQLite EXPLAIN check beyond 12 probes, and its behaviour on libSQL/sqlean.
  - The cost of `type_expressions` at scale.
- **Not covered by M4:** built-in nondeterminism tables for MySQL/SQLite (no catalog), EQ-class plan dependence,
  and the MySQL temporary-table shadows of writer sessions (codegen guards stay).

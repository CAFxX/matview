# Journal: Survey sibling oracle comparison helpers

- Agent id: `a6d5b05962ae9f06a`
- Launched: 2026-12-18T17:13:52.683Z (UTC); last activity 2026-12-18T17:17:50.498Z
- Model: sonnet; spawn depth 2; launched by agent `a8ff402382cb03e13` (journal: 2026-12-18-fix-batch-b11-oracle-exactness-a8ff4023.md)
- Related runs (same batch/train): [Fix batch B11 oracle exactness](2026-12-18-fix-batch-b11-oracle-exactness-a8ff4023.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-18T17:13:52.683Z)

````text
READ-ONLY survey (do not edit anything, do not run tests, do not touch git state). Repo worktree: /home/cafxx/.cache/matview-work/wt-fix-b11 (python tests test_*.py at its root). Context: the project's differential tests compare a materialized view (MV) against the live view on the same DB. The shared exact comparator is now `_rows_equal(rows_a, rows_b, *, not_compared=frozenset(), bridge_numeric=False)` and `_values_equal` in test_matview_sync.py (compares Python type class, float bit patterns, Decimal digits+exponent, text, bytes exactly; no int/float/Decimal/bool bridging). Many OTHER test modules have their own ad-hoc comparison of MV rows vs live-view rows that may be lax: Python `==` on rows/lists (treats 1 == 1.0, True == 1, Decimal('1.0') == 1, -0.0 == 0.0), `sorted(...)` + assertEqual, `set(...)`, `Counter`, repr/str based canonicalisation, round()/float tolerance, casting to str/float, etc.
TASK: for each test module below, find every place where MV results are compared to the live view's results (or to an expected value computed by the DB) and classify each distinct helper/idiom: STRICT (already exact on type class + float bits + Decimal scale; e.g. canonicalises with type(v).__name__ and repr), LAX (Python == semantics or any normalisation/rounding/str() cast), or N/A. Modules: test_avg_concurrent_maintenance.py test_bound_sql.py test_concurrent_backfill.py test_drop_view.py test_generated_code_environment.py test_group_key_collation.py test_mariadb_fresh_refresh.py test_mariadb_lob_trigger_rows.py test_minmax_group_arg_index.py test_mysql_storage_and_session_dependence.py test_mysql_stored_function_dependencies.py test_native_bulk_statements.py test_native_dml_interactions.py test_native_function_classification.py test_native_result_types.py test_native_statistical_aggregates.py test_p0_backfill_watermark_safety.py test_p0_compiler_alias_aux_pk_safety.py test_p0_pk_swap_and_collation.py test_p1_engine_codegen.py test_p1_hypothesis_stateful.py test_p1_pg_transition_vectorization.py test_pg_row_level_security.py test_pg_search_path_hijack.py test_pg_statement_maintenance.py test_pgmy_exact_float_aggregates.py test_registration_*.py test_sqlite_*.py test_float_refresh_fail_closed.py test_bulk_changes_safety.py test_p0_bulk_changes_isolation.py test_query_ast_materialization.py test_unrecognized_aggregates.py test_strength_reporting.py, plus any other test_*.py you find that compares MV vs live results.
REPORT (<= 40 lines, no code dumps): one line per helper/idiom: `file:line | name | STRICT/LAX | how it compares | approx number of call sites`. Group modules that merely call test_matview_sync's `_verify_external_db_mv`/`_rows_equal` into one line. End with the 5 laxest, highest-call-count helpers (these will be migrated to the strict comparator). Use grep/Read with offsets; keep your own context small.
````

## Final report 1 (verbatim, handed back 2026-12-18T17:17:50.242Z)

````text
Survey done (read-only; per-helper bodies read, call-site counts via grep, so counts are approximate). Legend: STRICT = type class + float bits + Decimal scale. SEMI = type class strict but values compared with Python `==` (so -0.0==0.0, NaN, Decimal('1.0')==Decimal('1.00') are lax). LAX = Python `==` on raw rows, or cast/str/EXCEPT-ALL based.

SHARED COMPARATOR USERS (STRICT, one line): test_matview_sync.py (98 refs), test_oracle_adversarial_boundaries.py (~114), test_p1_hypothesis_stateful.py (5), test_query_ast_materialization.py (2), test_oracle_mutation_sensitivity.py (2, monkeypatches it).

STRICT
- test_native_bulk_statements.py:163/189 | `_exact`/`_relation` (+`Env.check`) | STRICT: float.hex, Decimal.as_tuple, bool/int split, bytes, ranges, Counter + column type codes | ~170 sites via env.check: pg_statement_maintenance 86, mysql_storage_and_session_dependence 66, native_dml_interactions 62 (check/_check_mv/_exact_rows), mariadb_correlated_subquery_cache 7, mariadb_lob_trigger_rows 3, mysql_reader_view_guard 3
- test_native_statistical_aggregates.py:385 | `_exact` + `_assert_equivalent` | STRICT (float hex, Decimal str, type name) + metadata | 3; imported by test_native_result_types (`check` ~42, `_assert_equal` 8)
- test_pgmy_exact_float_aggregates.py:92/233 | `_exact`+`assertViewExact` | STRICT | 28
- test_float_refresh_fail_closed.py:593 | `_exact` | STRICT | 4
- test_native_function_classification.py:59/63 | `_canon`/`_snap`/`compare` | STRICT (hex, type, repr) + col types (non-sqlite) | ~23 compare closures; another ~14 use `sorted(map(repr,...))` = STRICT
- test_unrecognized_aggregates.py:212, test_pg_select_list_srf.py:401, test_minmax_group_arg_index.py:300 | `_canon` | STRICT (hex/bytes/type+repr) | 3 / 3 / ~1 closure
- test_mariadb_fresh_refresh.py:113 | `_rows` = sorted(map(repr)) | STRICT | 12
- test_engine_dependencies.py:113 | `_rows` sorted reprs | STRICT | 34 (assert_exact)
- test_p2_index_intelligence.py:502, test_registration_lifecycle.py:837, test_sqlite_schema_lifecycle.py:27, test_group_key_collation.py:1355 `_same_as_live` | sorted(map(repr)) | STRICT | 2 / 1 / 1 / 5
- test_sqlite_exact_float_aggregates.py:42/52/108, test_sqlite_distinct_filtered_aggregates.py:92/102, test_sql_construct_showcase.py:317/331 | `_same_value`/`_same_rows` (copy-pasted x3; NaN + copysign + type) | STRICT (no Decimal, SQLite only) | 54+7 / 3 / 6. Merge candidates.
- test_sqlite_integer_provability/strict_integer_aggregates/strict_sources.py | `_cell` (float hex) + Counter | STRICT | 4 / 8 / 4
- test_group_key_collation.py:45,1610 | `_same` (type-is + ==), `_exact_cell` | `_same` SEMI (sqlite, keys folded on purpose); `_exact_cell` STRICT | 20 `_check`, 2
- test_avg_concurrent_maintenance.py:1157 | `_exact` (Decimal.as_tuple, int, (type,v)) | STRICT on Decimal/int, floats by `==` (no bits) | ~11
- test_concurrent_backfill.py:3971 | `_assert_view_matches_live` (type + as_tuple) | SEMI (floats by ==) | 23
- test_pg_statement_maintenance.py:5026 | `_assert_exact_repr` | STRICT | 5

SEMI
- (type(v).__name__, v) bags/sorts: test_bound_sql:105 (4), test_drop_view:156 (9), test_generated_code_environment:55/66 `_bag`/`_assert_live` (25), test_pg_row_level_security:102/129 (10), test_pg_search_path_hijack:161/183 (8), test_registration_concurrent_writers:105 (5), test_sqlite_from_shapes (2), test_sqlite_implicit_rowid (5), test_sqlite_name_resolution (3), test_sqlite_ungrouped_columns (9), test_sqlite_maintenance_cost:39 (3), test_p1_engine_codegen `_rows`/`_assert_exact` (~4 of 13) and `_norm`/`_check` (2). The PG ones (rls, search_path, generated_code_env, drop_view) miss Decimal scale and -0.0.

LAX
- test_concurrent_backfill.py: raw `assertEqual(rows_list, rows_list)` helpers `_assert_matches_native` (17), `_assert_equal_live` (15), `_assert_equivalent` (1), `_assert_all_exact` (3, inline got==exp); `_assert_final` (2) additionally casts `int(x)` | ~40
- test_pg_statement_maintenance.py local helpers | `_assert_all_exact` (27: SQL `EXCEPT ALL` + OIDs, or str-keyed sort + `==`), `_assert_exact` (10, raw ==), `_check_sql_exact` (10, EXCEPT ALL), `_check_key_groups` (10, normalised keys), `_assert_all` (11, raw ==), `_assert_edge_exact` (4), `_check_adv` (5), `_check` (7), `_assert_views_match_and_oids` (3). EXCEPT ALL uses the engine's `=` (numeric 1.0=1.00, -0.0=0.0) | ~85
- test_p0_pk_swap_and_collation.py:325..829 | `assert_matches_live` raw/sorted(key=repr) + assertEqual | 22
- test_p0_compiler_alias_aux_pk_safety.py:20 | `_assert_matches_live` sorted(key=repr) then == | 14
- test_p1_engine_codegen.py | `_assert_exact` (13), `_assert_all_exact` (10; str(x)-keyed sort then ==) | ~23
- test_mysql_stored_function_dependencies.py:30/91 | `_snapshot` Counter(tuple(r)) + col types | 4
- test_bulk_changes_safety.py:198/843 | `_assert_exact` fetchall == fetchall | 33
- test_native_dml_interactions.py (other) ~38 raw == lines, mostly metadata; test_p0_backfill_watermark_safety (~5 raw actual==expected); test_p2_window_partition_scoping:168,274 sorted(fetchall) == (2); test_p1_pg_transition_vectorization:426/490 (2, raw ==); test_p1_sqlalchemy_integration (~4); test_binding (~5); test_p1_user_view_indexes (2); test_registration_lifecycle:150 (~5); test_mysql_storage_and_session_dependence `check` (HEX(vec) ==, few); test_sqlite_writer_connections (~3); test_p0_pk... see above; test_sqlite_maintenance_cost:243-257 (3).

N/A (no MV-vs-live comparison): test_p0_bulk_changes_isolation (before/after snapshots; 1-2 scalar ==), test_generated_code... n/a, test_m4_census, test_registration_replacement, test_strength_reporting, test_sqlite_strict_diagnostics, test_sqlite_table_shapes, test_sqlite_runtime_boundaries, test_p1_manager_safety, test_p2_ci_matrix_verification, test_readme_examples, test_cli_diff, test_comparison_class, test_p1_expr_storage_types, test_query_ast_fuzzer (delegates), test_schema_graph_minimizer, test_pg_logical_subscription, test_docker_test_env.

FIVE LAXEST, HIGHEST-COUNT (migrate first)
1. test_pg_statement_maintenance.py local helpers (`_assert_all_exact` 27 + `_assert_exact` 10 + `_check_sql_exact` 10 + `_check_key_groups` 10 + `_assert_all` 11 ...) ~85 sites; EXCEPT ALL or raw ==. Note its 86 `env.check` calls are already STRICT.
2. test_concurrent_backfill.py `_assert_matches_native` (17) + `_assert_equal_live` (15) + inline `assertEqual(got, exp)` (~8) ~40 raw-== sites (`_assert_view_matches_live` 23 is SEMI, upgrade it too).
3. test_bulk_changes_safety.py `_assert_exact` (33), raw fetchall ==.
4. test_p1_engine_codegen.py `_assert_exact`/`_assert_all_exact` (~23; str-keyed sort then ==) and test_p0_pk_swap_and_collation.py `assert_matches_live` (22).
5. test_p0_compiler_alias_aux_pk_safety.py `_assert_matches_live` (14). Runners-up: SEMI PG helpers in test_generated_code_environment `_bag` (25), test_pg_row_level_security/test_pg_search_path_hijack `_rows` (18), test_drop_view `assert_exact` (9) which miss Decimal scale and -0.0.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x40, Read x20, mcp__plugin_context-mode_context-mode__ctx_execute x2, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

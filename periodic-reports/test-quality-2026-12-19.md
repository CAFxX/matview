# Test quality and speed audit, 2026-12-19 (master 13865b6, branch periodic/quality-2026-12-19)

## 1. Fault injection (`python mutation_testing.py --jobs 4`, offline SQLite/sandbox)
- Existing curated suite: 519 mutants, 519 killed, 0 survivors (about 6 min wall, 4 jobs).
- Added 5 mutants in `matview/diagnostics.py` (it had none), all killed after setup:
  - `diagnostics-silence-list-ignored` -> `test_pgmy_exact_float_aggregates.OfflineFloatDefaultRefusal.test_silence_diagnostics_is_per_code`
  - `diagnostics-note-emitted-as-warning` -> `test_sqlite_strict_diagnostics...test_note_for_plain_source_none_for_strict_and_never_a_warning`
  - `diagnostics-relaxed-message-uses-the-exact-lead` -> `...OfflineFloatDefaultRefusal.test_cli_text_and_json`
  - `diagnostics-to-dict-reverses-the-remedy-order` -> `test_float_refresh_fail_closed.OfflinePlanDecisions.test_default_refuses_with_computed_remedies_on_every_engine`
  - `diagnostics-refusal-message-omits-the-remedies` -> same test as above.
- Total now 524 curated mutants. No surviving mutant, so no missing-test TODO from this part.
- Harness lessons: (a) the first draft of 4 mutants "survived" only because the target
  modules import `test_avg_concurrent_maintenance`, which the isolated copy lacked; it is
  now in `COPIED_FILES`. (b) A target that errors (IndexError) instead of failing an
  assertion is not counted as killed, so `to-dict-drops-the-remedies` became a reorder mutant.
  (c) The candidate target `test_distinct_group_recompute_diagnostics_...` did NOT kill the
  relaxed-lead mutant: it never reaches `relaxed_message`.

## 2. Offline gate speed (`pytest --durations=30 -n 4`, 4 vCPU, nice)
- 1 failed, 1856 passed, 771 skipped (no native servers), 4 xfailed, 108403 subtests; 185.7 s.
- Failure (environmental, tracked in TODO.md): `test_readme_examples.py::DocBlocks::test_shell_examples`, GUIDE.md:1503,
  because the sandbox has no `sqlite3` CLI and the test's stand-in splits on `;` (breaks `CREATE TRIGGER ... BEGIN ...; END`).
- 15 slowest (call unless noted) with a suggestion each:
  1. 44.4 s `test_sqlite_exact_float_aggregates::TestRandomizedDifferential::test_random_seeds`: one test loops all seeds; make seeds separate `subTest`s/params so xdist spreads them.
  2. 42.4 s `test_query_ast_materialization::MembershipPredicateTests::test_mariadb_refusal_is_decided_by_the_shape_of_the_comparison`: offline planning per case; build the schema/parse once per class (`setUpClass`) and split the corpus into 4 shards.
  3. 41.2 s `...::test_mariadb_fresh_refresh_admits_by_position`: same fixture as 2; share it and shard.
  4. 27.9 s `test_native_statistical_aggregates::StatisticWrapperRefusalTests::test_mariadb_refuses_every_wrapped_copy_of_a_fixed_decimal_call`: batch the wrapped copies per planner call (parse once, wrap many), shard.
  5. 15.7 s `test_sqlite_ungrouped_columns::UngroupedColumnNativeTests::test_every_offered_remedy_of_a_refused_corpus_registers_and_equals_the_live_view`: one SQLite connection per case; reuse one in-memory DB and drop views between cases.
  6. 14.7 s `test_readme_examples::DocBlocks::test_shell_examples`: each block spawns bash plus Python; run blocks in a pool (they use separate work dirs).
  7. 13.7 s `test_sqlite_exact_float_aggregates::TestScanOrderIndexDifferential::test_random_seeds`: as 1.
  8. 11.2 s (setup) `test_sql_construct_showcase::CheckDetectsStalePages::test_a_page_missing_an_object_fails_the_completeness_assertion`: build the showcase pages once (module fixture) instead of per test.
  9. 10.3 s `test_native_function_classification::SqliteStoredClockKeywordTests::test_refused_exactly_when_the_data_can_name_the_clock`: shard the keyword list; one connection.
  10. 8.3 s (setup) `test_sqlite_distinct_filtered_aggregates::...::test_adversarial_names_aliases_and_derived_stars`: class fixture re-created per test; make it `setUpClass`.
  11. 8.0 s `test_native_result_types::MySQLPlannedResultTypeTests::test_grouped_integer_arithmetic_follows_the_length_rule`: batch the arithmetic cases into one planner pass.
  12. 7.3 s `test_native_function_classification::SqliteClockGrammarTests::test_modifiers_are_refused_exactly_when_they_read_the_time_zone`: shard like 9.
  13. 7.2 s `test_sqlite_strict_sources::...::test_strict_and_plain_sources_match_live_views_exactly`: share one DB across the strict/plain cases.
  14. 7.2 s `test_matview_sync::TestGeneratorAndManagerCodePaths::test_09_differential_fuzzer_multi_seed_and_reproducibility`: run the seeds as separate subTests so xdist spreads them.
  15. 6.7 s `test_pgmy_exact_float_aggregates::OfflineFloatDefaultRefusal::test_default_refuses_and_the_full_refresh_is_an_announced_opt_in`: parse the shared schema once per class.
- Items 1-4 are 156 s of 4-worker CPU out of about 740 s total, so they are the critical path under xdist.
  (xdist distributes whole tests; single long tests cannot be split without being made parametrized.)

## 3. CI duration (unauthenticated API, reachable)
- Latest master runs: 50437944746 (`CI — Multi-Engine`, push, success, 2026-12-19 03:30Z); fuzz run 50437944831 still in progress.
- 23 jobs. Longest: SQLite 3 mutation sensitivity (Python 3.15) 19.2 min.
- Over 15 min: mutation sensitivity 3.15 19.2; mutation sensitivity 3.11 16.8; SQLite 3 (Python 3.11) 16.0; SQLite drivers (APSW, SQLCipher 4, Turso libSQL) 15.1.
- Next: MariaDB 12.3 modules 12.4; PostgreSQL 19 modules 11.0. All within the 25 min timeout, 4 over the 15 min target.
- Locally the full mutant list takes about 6 min on 4 jobs, so the CI 3.15 job (19 min) is slower per job than local; check its `--jobs` width and runner size.

## 4. Flakiness suspects (sleeps, polling, wall-clock)
1. `test_concurrent_backfill.py:3567-3571`: `Timer(2.5, commit)` then a fixed `time.sleep(3)` before asserting `backfill_active == 0`; passes only if the backfill ends within 0.5 s of the commit. Wait on the catalog condition instead.
2. `test_concurrent_backfill.py:3585-3587`: `Timer(1.0, commit)` then a fixed `time.sleep(1.2)` before the live-view check; 0.2 s margin, race on a loaded runner.
3. `test_concurrent_backfill.py:3569`: `_backfill_sleep` forced to at least 0.3 s, ties the outcome to wall time.
4. `test_p0_bulk_changes_isolation.py:294,307,310`: `sleep(0.02)` to "give the reader thread time"; no synchronization, so the in-flight observation depends on scheduling.
5. `test_avg_concurrent_maintenance.py:1077`: `sleep(0.05)` to simulate a probe past the deadline; relies on real-time deadline arithmetic.
6. `test_avg_concurrent_maintenance.py:857`: `sleep(_IS_TRX_CACHE_IDLE_S)` waits out a cache idle period.
7. `test_native_function_classification.py:1532`: `time.sleep(1.1)` on MySQL to let a clock function change second; assertion of "varying" results depends on the wall clock tick.
8. `test_pg_statement_maintenance.py:3214-3218`: poll with `sleep(0.05)` until a stats counter reaches the expected value, then a `0.98` HOT-update ratio assertion on stats-collector data.
9. `test_registration_replacement.py:505` and `test_registration_lifecycle.py:589`: `sleep(0.01)` inside concurrent loops as scheduling nudges.
10. `test_concurrent_backfill.py:1211,6731,7071`: randomized-jitter backoff `sleep` in writer threads (retry loops with attempt-dependent sleeps; nondeterministic interleaving).
(Roughly 400 lines in `test_*.py` use sleep, timeout, monotonic or Event; the list is the subset where an assertion depends on elapsed time.)

## Not run
- No native PostgreSQL/MySQL/MariaDB (no containers here): 771 tests skipped (native-engine tests), so the 519-mutant run could only be killed by tests that run offline; all were.
- Python 3.11/3.15 jobs, APSW/SQLCipher/libSQL drivers.

## Re-verification on master 0ea9a65b (2026-12-22)
The sections above are the audit as the scheduled run wrote it. What was re-checked before it was merged:
- Section 1: the five mutants applied to current master and ran: 5/5 killed by their target tests (assertion failures). The `COPIED_FILES` lesson (a) holds: both float-diagnostics target modules import `test_avg_concurrent_maintenance`.
- Section 2: the `GUIDE.md:1503` failure reproduces with no `sqlite3` CLI on `PATH` and passes with it. The durations were not re-measured.
- Section 3: the four jobs over 15 minutes are exact for run 50437944746, but are not stable: the run of `0ea9a65b` (50973150772) had the mutation jobs at 13.6 and 11.8 minutes and `MySQL 9.7 (suites+modules)` at 17.6.
- Section 4: items 1, 2 and 3 are at `test_concurrent_backfill.py:3567-3571, 3585-3587` as stated; item 4 is at `test_p0_bulk_changes_isolation.py:307,310` (line 294 is a 1 ms reader loop, not a nudge). Items 5-10 were not re-read.
- TODO.md: the findings extend the entries "Flaky timing in gating tests" and "Gate cost and shape", and add one entry (the example runner's stand-in) under "Documentation audit doubts".

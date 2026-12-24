# Makefile for materialized view tests and Docker integration test environment

.PHONY: all test test-regressions docker-up docker-down docker-test presubmit presubmit-full presubmit-check lint install-hooks test-presubmit help

PYTHON ?= python3
export PYTHONPATH := .:tests$(if $(PYTHONPATH),:$(PYTHONPATH))
COMPOSE ?= docker compose

# Database services matching docker-compose.yml
DB_SERVICES = postgres15 postgres18 postgres19 mysql84 mysql97 mariadb1011 mariadb118 mariadb123

# Default target runs the complete local SQLite-oriented suite.
all: test

# Standalone regression programs that are not part of the core suites below:
# every root test module must be listed here or in `test` (enforced by
# tests/test_readme_examples.py::MakefileCoverage).
# These use SQLite by default; native-engine portions skip unless their DSNs are set.
REGRESSION_TESTS = \
	tests/test_no_regex_sql_parsing.py \
	tests/test_generated_code_environment.py \
	tests/test_bound_sql.py \
	tests/test_sqlite_runtime_boundaries.py \
	tests/test_native_result_types.py \
	tests/test_binding.py \
	tests/test_m4_census.py \
	tests/test_engine_dependencies.py \
	tests/test_native_statistical_aggregates.py \
	tests/test_avg_concurrent_maintenance.py \
	tests/test_native_bulk_statements.py \
	tests/test_native_dml_interactions.py \
	tests/test_oracle_mutation_sensitivity.py \
	tests/test_sqlite_writer_connections.py \
	tests/test_sqlite_maintenance_cost.py \
	tests/test_registration_replacement.py \
	tests/test_registration_lifecycle.py \
	tests/test_registration_concurrent_writers.py \
	tests/test_bulk_changes_safety.py \
	tests/test_oracle_adversarial_boundaries.py \
	tests/test_sqlite_exact_float_aggregates.py \
	tests/test_minmax_group_arg_index.py \
	tests/test_p0_bulk_changes_isolation.py \
	tests/test_p0_pk_swap_and_collation.py \
	tests/test_p0_backfill_watermark_safety.py \
	tests/test_p0_compiler_alias_aux_pk_safety.py \
	tests/test_p1_dialect_parsing.py \
	tests/test_cli_diff.py \
	tests/test_drop_view.py \
	tests/test_p1_packaging_version.py \
	tests/test_p1_manager_safety.py \
	tests/test_p1_engine_codegen.py \
	tests/test_p1_hypothesis_stateful.py \
	tests/test_p1_quote_identifiers.py \
	tests/test_p1_pg_transition_vectorization.py \
	tests/test_p1_expr_storage_types.py \
	tests/test_p1_sqlglot_builders.py \
	tests/test_p1_jinja2_templates.py \
	tests/test_p1_sqlalchemy_integration.py \
	tests/test_p1_modular_package.py \
	tests/test_p1_user_view_indexes.py \
	tests/test_p1_static_typing_gate.py \
	tests/test_p2_ci_matrix_verification.py \
	tests/test_p2_index_intelligence.py \
	tests/test_p2_window_partition_scoping.py \
	tests/test_pgmy_exact_float_aggregates.py \
	tests/test_pg_statement_maintenance.py \
	tests/test_pg_logical_subscription.py \
	tests/test_pg_row_level_security.py \
	tests/test_pg_search_path_hijack.py \
	tests/test_readme_examples.py \
	tests/test_sql_construct_showcase.py \
	tests/test_sql_layout.py \
	tests/test_schema_graph_minimizer.py \
	tests/test_unrecognized_aggregates.py \
	tests/test_sqlite_strict_integer_aggregates.py \
	tests/test_sqlite_integer_provability.py \
	tests/test_sqlite_from_shapes.py \
	tests/test_sqlite_strict_sources.py \
	tests/test_sqlite_strict_diagnostics.py \
	tests/test_sqlite_ungrouped_columns.py \
	tests/test_native_function_classification.py \
	tests/test_mysql_stored_function_dependencies.py \
	tests/test_pg_select_list_srf.py \
	tests/test_comparison_class.py \
	tests/test_group_key_collation.py \
	tests/test_mariadb_correlated_subquery_cache.py \
	tests/test_mariadb_fresh_refresh.py \
	tests/test_mariadb_lob_trigger_rows.py \
	tests/test_mysql_reader_view_guard.py \
	tests/test_mysql_storage_and_session_dependence.py \
	tests/test_mysql_refusal_rules.py \
	tests/test_sqlite_table_shapes.py \
	tests/test_sqlite_name_resolution.py \
	tests/test_sqlite_implicit_rowid.py \
	tests/test_sqlite_schema_lifecycle.py \
	tests/test_sqlite_distinct_filtered_aggregates.py \
	tests/test_float_refresh_fail_closed.py

test:
	$(PYTHON) tests/test_matview_sync.py
	$(PYTHON) tests/test_concurrent_backfill.py
	$(PYTHON) tests/test_query_ast_fuzzer.py
	$(PYTHON) tests/test_query_ast_materialization.py
	$(PYTHON) tests/test_docker_test_env.py
	$(MAKE) test-regressions

test-regressions:
	@set -e; for test in $(REGRESSION_TESTS); do \
		case "$$test" in \
			tests/test_native_bulk_statements.py|tests/test_native_dml_interactions.py|tests/test_m4_census.py|tests/test_generated_code_environment.py|tests/test_p1_hypothesis_stateful.py|tests/test_pg_statement_maintenance.py|tests/test_pg_logical_subscription.py|tests/test_pg_row_level_security.py|tests/test_pg_search_path_hijack.py|tests/test_mariadb_lob_trigger_rows.py|tests/test_mysql_storage_and_session_dependence.py|tests/test_mysql_reader_view_guard.py|tests/test_mariadb_correlated_subquery_cache.py|tests/test_mariadb_fresh_refresh.py|tests/test_bound_sql.py) \
				$(PYTHON) -m pytest -v "$$test" ;; \
			*) $(PYTHON) "$$test" ;; \
		esac; \
	done
	$(PYTHON) tests/test_strength_reporting.py

# Spin up all integration test database containers and wait for health readiness
docker-up:
	$(COMPOSE) up -d --wait $(DB_SERVICES)

# Stop and clean up all integration test database containers, networks, and volumes
docker-down:
	$(COMPOSE) down -v --remove-orphans

# Spin up containers, wait for readiness, execute verify_engine_matrix.py and all test suites
# (tests/test_matview_sync.py, tests/test_concurrent_backfill.py, tests/test_query_ast_fuzzer.py, tests/test_query_ast_materialization.py)
# across PostgreSQL, MySQL, and MariaDB, then guarantee teardown cleanup
docker-test:
	@status=0; \
	trap '$(COMPOSE) down -v --remove-orphans' EXIT INT TERM; \
	$(COMPOSE) up -d --wait $(DB_SERVICES) && \
	$(COMPOSE) run --rm test-runner $(PYTHON) run_docker_tests.py || status=$$?; \
	exit $$status

# Local pre-push gate derived from .github/workflows/ci.yml (see scripts/presubmit.py --help).
# Fast tier: changed-path classification plus affected SQLite-job steps on the working tree.
presubmit:
	$(PYTHON) scripts/presubmit.py --tier fast

# Full tier: every PR-gate job and matrix row of HEAD; writes an attestation stamp only when all are green.
presubmit-full:
	$(PYTHON) scripts/presubmit.py --tier full

presubmit-check:
	$(PYTHON) scripts/presubmit.py --check-stamp

# Bug-class lint (.ruff.toml); needs `pip install -r requirements-dev.txt`.
lint:
	ruff check .

install-hooks:
	git config core.hooksPath .githooks

test-presubmit:
	$(PYTHON) scripts/test_presubmit.py

help:
	@echo "Available make targets:"
	@echo "  test         Run core SQLite suites plus all standalone regression programs and strength reporting"
	@echo "  test-regressions  Run standalone regression programs and strength reporting"
	@echo "  docker-up    Start all database containers (postgres15/18, mysql84/97, mariadb1011/118/123) and wait for health readiness"
	@echo "  docker-down  Stop and remove all containers, volumes, and networks"
	@echo "  presubmit    Fast local pre-push checks (not a CI-equivalence claim)"
	@echo "  presubmit-full  Run every PR-gate CI job locally; stamps HEAD tree when fully green"
	@echo "  lint         Bug-class ruff checks (.ruff.toml); not a CI gate yet"
	@echo "  install-hooks   Use .githooks/pre-push (requires a valid stamp before pushing)"
	@echo "  docker-test  Start containers, wait for readiness, run verify_engine_matrix.py and test suites across all engines, and tear down cleanly"

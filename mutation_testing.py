#!/usr/bin/env python3
"""Run curated, test-specific source mutants to verify regression sensitivity.

Manual invocation:
    python mutation_testing.py              # every curated mutant
    python mutation_testing.py NAME [...]   # selected mutants by name
    python mutation_testing.py --list       # list mutants and their targets
    python mutation_testing.py --jobs 4     # same, four mutants at a time

CI runs this diagnostic in the PR-gate ``sqlite-mutation`` jobs (Python 3.11
and 3.15) as one ``--jobs 4`` task of the job's pool (scripts/ci_parallel.py).
Mutants are independent (each runs in its own temporary copy of the tree), so
``--jobs N`` runs N of them at once, taken from one queue (``run_order``): a
worker that finishes takes the next mutant, so one slow target test cannot
hold back the others the way a fixed split into shards did.

Production code lives in the modular ``matview`` package; ``matview_sync.py``
is only a re-exporting facade. Each mutant therefore names the package module
that contains its mutation site. Before any test runs, every mutant's source
file must exist and its original text must occur exactly once in that file;
otherwise the run fails loudly instead of silently testing nothing.

Each mutant is applied to an isolated temporary copy of the ``matview``
package, the facade, and the test module. The run verifies that the copy (not
an installed or repository package) is what gets imported. The target
regression must pass unchanged and fail by assertion for the mutant. Syntax,
import, and setup failures are not counted as killed mutants.
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent
PACKAGE_DIR = "matview"
COPIED_FILES: Tuple[str, ...] = (
    "matview_sync.py",
    "test_matview_sync.py",
    "test_native_statistical_aggregates.py",
    "test_comparison_class.py",
    "test_avg_concurrent_maintenance.py",
    "test_query_ast_fuzzer.py",
    "scripts/ci_lookup.py",
    "mixed_case_sweep.py",
)
TARGET_TEST = (
    "test_matview_sync.TestGeneratorAndManagerCodePaths."
    "test_25_join_aggregate_decrement_and_group_key_invariants"
)


@dataclass(frozen=True)
class Mutant:
    name: str
    source_path: str
    original: str
    replacement: str
    target_test: str = TARGET_TEST


MUTANTS = (
    # scripts/ci_lookup.py: the master-push tree lookup must fail closed (see CONTRIBUTING.md "CI organization").
    Mutant(
        name="ci-lookup-searches-the-tested-commit-name-instead-of-matching-it-exactly",
        source_path="scripts/ci_lookup.py",
        original="_TESTED_STEP_RE.fullmatch(",
        replacement="_TESTED_STEP_RE.search(",
        target_test=(
            "scripts.test_ci_lookup.TestEvidenceChecks."
            "test_every_single_fault_fails_closed_with_its_own_reason"
        ),
    ),
    Mutant(
        name="ci-lookup-ignores-the-tree-the-run-tested",
        source_path="scripts/ci_lookup.py",
        original='    _need(_sha(tested_tree, "tested tree") == tip_tree,',
        replacement="    _need(True,",
        target_test=(
            "scripts.test_ci_lookup.TestRetargetedPullRequest."
            "test_a_run_that_tested_another_base_is_not_evidence_for_the_pushed_tree"
        ),
    ),
    Mutant(
        name="ci-lookup-ignores-the-base-the-run-tested",
        source_path="scripts/ci_lookup.py",
        original="    _need(base == TRUNK,",
        replacement="    _need(True,",
        target_test=(
            "scripts.test_ci_lookup.TestRetargetedPullRequest."
            "test_a_run_that_tested_another_base_is_not_evidence_for_the_pushed_tree"
        ),
    ),
    Mutant(
        name="ci-lookup-ignores-the-pull-request-the-run-tested",
        source_path="scripts/ci_lookup.py",
        original="    _need(int(number) == pr_number,",
        replacement="    _need(True,",
        target_test=(
            "scripts.test_ci_lookup.TestEvidenceChecks."
            "test_every_single_fault_fails_closed_with_its_own_reason"
        ),
    ),
    Mutant(
        name="ci-lookup-accepts-a-tested-commit-without-the-head-as-parent",
        source_path="scripts/ci_lookup.py",
        original="    _need(head in parents,",
        replacement="    _need(True,",
        target_test=(
            "scripts.test_ci_lookup.TestEvidenceChecks."
            "test_every_single_fault_fails_closed_with_its_own_reason"
        ),
    ),
    Mutant(
        name="ci-lookup-accepts-a-rerun-as-evidence",
        source_path="scripts/ci_lookup.py",
        original="    _need(attempt == 1,",
        replacement="    _need(attempt >= 1,",
        target_test=(
            "scripts.test_ci_lookup.TestEvidenceChecks."
            "test_every_single_fault_fails_closed_with_its_own_reason"
        ),
    ),
    Mutant(
        name="ci-lookup-ignores-the-branch-of-the-run",
        source_path="scripts/ci_lookup.py",
        original='    _need(run.get("head_branch") == pr["head"]["ref"],',
        replacement="    _need(True,",
        target_test=(
            "scripts.test_ci_lookup.TestEvidenceChecks."
            "test_every_single_fault_fails_closed_with_its_own_reason"
        ),
    ),
    Mutant(
        name="ci-lookup-accepts-the-documentation-only-run",
        source_path="scripts/ci_lookup.py",
        original='    _need(outcome.get(DOCS_ONLY_JOB_NAME) == Counter({"skipped": 1}),',
        replacement='    _need(True or outcome.get(DOCS_ONLY_JOB_NAME) == Counter({"skipped": 1}),',
        target_test=(
            "scripts.test_ci_lookup.TestEvidenceChecks."
            "test_the_documentation_only_run_of_a_real_pr_is_rejected"
        ),
    ),
    Mutant(
        name="ci-lookup-counts-skipped-gate-jobs-as-successful",
        source_path="scripts/ci_lookup.py",
        original='        done = outcome.get(name, Counter())["success"]',
        replacement='        done = outcome.get(name, Counter())["success"] + outcome.get(name, Counter())["skipped"]',
        target_test=(
            "scripts.test_ci_lookup.TestEvidenceChecks."
            "test_every_single_fault_fails_closed_with_its_own_reason"
        ),
    ),
    Mutant(
        name="ci-lookup-ignores-the-check-run-app-id",
        source_path="scripts/ci_lookup.py",
        original='and app.get("id") == GITHUB_ACTIONS_APP_ID and app.get("slug") == GITHUB_ACTIONS_APP_SLUG):',
        replacement='and app.get("slug") == GITHUB_ACTIONS_APP_SLUG):',
        target_test=(
            "scripts.test_ci_lookup.TestEvidenceChecks."
            "test_every_single_fault_fails_closed_with_its_own_reason"
        ),
    ),
    Mutant(
        name="ci-lookup-skips-the-tree-comparison",
        source_path="scripts/ci_lookup.py",
        original='    _need(_sha(head_tree, "head tree") == tip_tree,',
        replacement='    _need(_sha(head_tree, "head tree") == head_tree,',
        target_test=(
            "scripts.test_ci_lookup.TestEvidenceChecks."
            "test_every_single_fault_fails_closed_with_its_own_reason"
        ),
    ),
    Mutant(
        name="ci-lookup-fails-open-on-an-unexpected-error",
        source_path="scripts/ci_lookup.py",
        original="out.write(f\"tree_verified={'true' if evidence else 'false'}\\n\")",
        replacement="out.write(f\"tree_verified={'true' if evidence or verdict.reason.startswith('unexpected') else 'false'}\\n\")",
        target_test=(
            "scripts.test_ci_lookup.TestMain."
            "test_an_unexpected_error_fails_closed_and_still_exits_zero"
        ),
    ),
    Mutant(
        name="ci-lookup-accepts-a-check-run-outside-the-window",
        source_path="scripts/ci_lookup.py",
        original="    _need(-CLOCK_SKEW <= age <= WINDOW,",
        replacement="    _need(-CLOCK_SKEW <= age,",
        target_test="scripts.test_ci_lookup.TestWindow.test_age_boundaries",
    ),
    Mutant(
        name="ci-lookup-accepts-a-fork-head",
        source_path="scripts/ci_lookup.py",
        original='    _need(_repo_name(head_repo, f"{where} head repo") == repo, f"{where}: head is from a fork")',
        replacement='    _need(True, f"{where}: head is from a fork")',
        target_test=(
            "scripts.test_ci_lookup.TestEvidenceChecks."
            "test_every_single_fault_fails_closed_with_its_own_reason"
        ),
    ),
    Mutant(
        name="ci-lookup-accepts-several-merged-pull-requests",
        source_path="scripts/ci_lookup.py",
        original="    _need(len(numbers) == 1,",
        replacement="    _need(len(numbers) >= 1,",
        target_test=(
            "scripts.test_ci_lookup.TestEvidenceChecks."
            "test_every_single_fault_fails_closed_with_its_own_reason"
        ),
    ),
    Mutant(
        name="ci-lookup-ignores-the-event-of-the-run",
        source_path="scripts/ci_lookup.py",
        original='run.get("event") == "pull_request" and ',
        replacement="",
        target_test=(
            "scripts.test_ci_lookup.TestEvidenceChecks."
            "test_every_single_fault_fails_closed_with_its_own_reason"
        ),
    ),
    Mutant(
        name="ci-lookup-ignores-which-commits-landed",
        source_path="scripts/ci_lookup.py",
        original="    _need([c.message.rstrip() for c in landed] == messages,",
        replacement="    _need(True,",
        target_test=(
            "scripts.test_ci_lookup.TestEvidenceChecks."
            "test_every_single_fault_fails_closed_with_its_own_reason"
        ),
    ),
    Mutant(
        name="ci-lookup-trusts-an-incomplete-listing",
        source_path="scripts/ci_lookup.py",
        original="        _need(total is None or total == len(items),",
        replacement="        _need(True,",
        target_test=(
            "scripts.test_ci_lookup.TestPagination."
            "test_a_listing_that_disagrees_with_its_total_fails_closed"
        ),
    ),
    Mutant(
        name="ci-lookup-ignores-freshness-of-the-pull-request-head",
        source_path="scripts/ci_lookup.py",
        original='    _need(cmp.get("status") in ("ahead", "identical") and cmp.get("behind_by") == 0,',
        replacement="    _need(True,",
        target_test=(
            "scripts.test_ci_lookup.TestEvidenceChecks."
            "test_every_single_fault_fails_closed_with_its_own_reason"
        ),
    ),
    Mutant(
        name="mysql-const-table-ignores-a-not-equal-under-a-not",
        source_path="matview/dialects/mysql.py",
        original='    return isinstance(node, sqlglot_exp.NEQ) and node.find_ancestor(sqlglot_exp.Not) is not None\n',
        replacement='    return False\n',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_quantified_comparisons_the_server_keeps_stale_are_refused'
        ),
    ),
    Mutant(
        name="mariadb-engine-is-not-told-to-the-refusal",
        source_path="matview/dialects/mysql.py",
        original='            self.subdialect == EngineSubdialect.MARIADB,\n            fresh_refresh=',
        replacement='            False,\n            fresh_refresh=',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_quantified_comparisons_the_server_keeps_stale_are_refused'
        ),
    ),
    Mutant(
        name="mariadb-fresh-refresh-admits-having",
        source_path="matview/dialects/mysql.py",
        original='            if parent.args.get("having"):\n                return None\n',
        replacement='',
        target_test="test_query_ast_materialization.MembershipPredicateTests.test_mariadb_fresh_refresh_admits_by_position",
    ),
    Mutant(
        name="mariadb-fresh-refresh-admits-window-subqueries",
        source_path="matview/dialects/mysql.py",
        original='    if position is not None and not any(isinstance(inner, sqlglot_exp.Window) for inner in subquery.walk()):\n',
        replacement='    if position is not None:\n',
        target_test="test_query_ast_materialization.MembershipPredicateTests.test_mariadb_fresh_refresh_admits_by_position",
    ),
    Mutant(
        name="mariadb-fresh-refresh-admits-unmeasured-positions",
        source_path="matview/dialects/mysql.py",
        original='        if isinstance(parent, (sqlglot_exp.Having, sqlglot_exp.Group, sqlglot_exp.Order, sqlglot_exp.Window, sqlglot_exp.Filter)):\n',
        replacement='        if isinstance(parent, sqlglot_exp.Having):\n',
        target_test="test_query_ast_materialization.MembershipPredicateTests.test_mariadb_fresh_refresh_admits_by_position",
    ),
    Mutant(
        name="mariadb-fresh-refresh-on-every-series",
        source_path="matview/dialects/mysql.py",
        original='    return tuple(version[:2]) in MARIADB_FRESH_REFRESH_SERIES\n',
        replacement='    return version[0] >= 11\n',
        target_test="test_query_ast_materialization.MembershipPredicateTests.test_mariadb_fresh_refresh_by_series",
    ),
    Mutant(
        name="mariadb-fresh-refresh-keeps-the-null-guard",
        source_path="matview/maintenance/tier3.py",
        original='guard_in_subqueries=not fresh',
        replacement='guard_in_subqueries=True',
        target_test="test_query_ast_materialization.MembershipPredicateTests.test_mariadb_fresh_refresh_by_series",
    ),
    Mutant(
        name="mariadb-fresh-refresh-skips-the-privilege-probe-field",
        source_path="matview/maintenance/tier3.py",
        original='            temporary_tables.append(q_fresh)\n',
        replacement='',
        target_test="test_query_ast_materialization.MembershipPredicateTests.test_mariadb_fresh_refresh_by_series",
    ),
    Mutant(
        name="mariadb-fresh-refresh-drops-the-users-temporary-table",
        source_path="matview/name_binding.py",
        original='f"matview: TEMPORARY table {table} exists; drop or rename it", f"NOT COALESCE(FIND_IN_SET({database}, {owned}), 0) AND "',
        replacement='f"matview: TEMPORARY table {table} exists; drop or rename it", "FALSE AND "',
        target_test="test_query_ast_materialization.MembershipPredicateTests.test_mariadb_fresh_refresh_by_series",
    ),
    Mutant(
        name="mariadb-fresh-refresh-marker-forgets-other-databases",
        source_path="matview/name_binding.py",
        original="""f"SET {owned} = IF(FIND_IN_SET({database}, {owned}), {owned}, CONCAT_WS(',', {owned}, {database}));",""",
        replacement='f"SET {owned} = {database};",',
        target_test="test_query_ast_materialization.MembershipPredicateTests.test_mariadb_fresh_refresh_by_series",
    ),
    Mutant(
        name="mariadb-subquery-left-side-is-admitted",
        source_path="matview/dialects/mysql.py",
        original='    if filtering and not subquery_left:\n',
        replacement='    if filtering:\n',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_mariadb_refusal_is_decided_by_the_shape_of_the_comparison'
        ),
    ),
    Mutant(
        name="mariadb-all-comparison-is-admitted",
        source_path="matview/dialects/mysql.py",
        original='    filtering = not universal and _is_filter_term(node)\n',
        replacement='    filtering = _is_filter_term(node)\n',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_mariadb_refusal_is_decided_by_the_shape_of_the_comparison'
        ),
    ),
    Mutant(
        name="mariadb-value-predicate-is-admitted",
        source_path="matview/dialects/mysql.py",
        original='    filtering = not universal and _is_filter_term(node)\n',
        replacement='    filtering = not universal\n',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_mariadb_refusal_is_decided_by_the_shape_of_the_comparison'
        ),
    ),
    Mutant(
        name="mariadb-predicate-under-if-is-admitted",
        source_path="matview/dialects/mysql.py",
        original='while isinstance(parent, (sqlglot_exp.And, sqlglot_exp.Or, sqlglot_exp.Paren)):\n        child, parent = parent, parent.parent\n    if isinstance(parent, sqlglot_exp.Where):\n',
        replacement='while isinstance(parent, (sqlglot_exp.And, sqlglot_exp.Or, sqlglot_exp.Paren, sqlglot_exp.If, sqlglot_exp.EQ)):\n        child, parent = parent, parent.parent\n    if isinstance(parent, sqlglot_exp.Where):\n',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_mariadb_refusal_is_decided_by_the_shape_of_the_comparison'
        ),
    ),
    Mutant(
        name="mariadb-predicate-under-a-not-is-admitted",
        source_path="matview/dialects/mysql.py",
        original='while isinstance(parent, (sqlglot_exp.And, sqlglot_exp.Or, sqlglot_exp.Paren)):\n        child, parent = parent, parent.parent\n    if isinstance(parent, sqlglot_exp.Where):\n',
        replacement='while isinstance(parent, (sqlglot_exp.And, sqlglot_exp.Or, sqlglot_exp.Paren, sqlglot_exp.Not)):\n        child, parent = parent, parent.parent\n    if isinstance(parent, sqlglot_exp.Where):\n',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_mariadb_refusal_is_decided_by_the_shape_of_the_comparison'
        ),
    ),
    Mutant(
        name="mariadb-not-predicate-in-derived-or-cte-column-is-admitted",
        source_path="matview/dialects/mysql.py",
        original='    if isinstance(parent, sqlglot_exp.Where):\n        return isinstance(parent.parent, sqlglot_exp.Select)\n',
        replacement='    column = node.find_ancestor(sqlglot_exp.Alias)\n    if isinstance(parent, sqlglot_exp.Not) and column is not None and isinstance(column.parent.parent, (sqlglot_exp.Subquery, sqlglot_exp.CTE)):\n        return True\n    if isinstance(parent, sqlglot_exp.Where):\n        return isinstance(parent.parent, sqlglot_exp.Select)\n',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_mariadb_refusal_is_decided_by_the_shape_of_the_comparison'
        ),
    ),
    Mutant(
        name="mariadb-predicate-in-select-list-is-admitted",
        source_path="matview/dialects/mysql.py",
        original='    if isinstance(parent, sqlglot_exp.Where):\n        return isinstance(parent.parent, sqlglot_exp.Select)\n',
        replacement='    if isinstance(parent, (sqlglot_exp.Select, sqlglot_exp.Alias)):\n        return True\n    if isinstance(parent, sqlglot_exp.Where):\n        return isinstance(parent.parent, sqlglot_exp.Select)\n',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_mariadb_refusal_is_decided_by_the_shape_of_the_comparison'
        ),
    ),
    Mutant(
        name="mariadb-having-term-is-admitted",
        source_path="matview/dialects/mysql.py",
        original='    if isinstance(parent, sqlglot_exp.Where):\n        return isinstance(parent.parent, sqlglot_exp.Select)\n',
        replacement='    if isinstance(parent, (sqlglot_exp.Where, sqlglot_exp.Having)):\n        return isinstance(parent.parent, sqlglot_exp.Select)\n',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_mariadb_refusal_is_decided_by_the_shape_of_the_comparison'
        ),
    ),
    Mutant(
        name="mariadb-filter-clause-is-admitted",
        source_path="matview/dialects/mysql.py",
        original='    if isinstance(parent, sqlglot_exp.Where):\n        return isinstance(parent.parent, sqlglot_exp.Select)\n',
        replacement='    if isinstance(parent, sqlglot_exp.Where):\n        return True\n',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_mariadb_refusal_is_decided_by_the_shape_of_the_comparison'
        ),
    ),
    Mutant(
        name="mariadb-refuses-ordering-comparisons-only",
        source_path="matview/dialects/mysql.py",
        original='    universal = _quantifier_all(node, _COMPARISON_NODES)\n',
        replacement='    universal = _quantifier_all(node, _ORDERING_NODES)\n',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_mariadb_refusal_is_decided_by_the_shape_of_the_comparison'
        ),
    ),
    Mutant(
        name="mariadb-stacked-nots-remedy-is-not-offered",
        source_path="matview/dialects/mysql.py",
        original='    if _stacked_nots(node):\n',
        replacement='    if False:\n',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_mariadb_refusal_names_the_exists_form_that_keeps_the_rows'
        ),
    ),
    Mutant(
        name="mariadb-remedy-reads-an-aggregate-inside-the-subquery",
        source_path="matview/dialects/mysql.py",
        original='remedy = step + _mariadb_remedy(node, operator, bool(universal))',
        replacement='remedy = _mariadb_remedy(node, operator, bool(universal))',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_mariadb_refuses_predicates_it_reads_or_bounds_differently'
        ),
    ),
    Mutant(
        name="mariadb-derived-in-filter-remedy-is-not-offered",
        source_path="matview/dialects/mysql.py",
        original='if step and not universal and context is not None and context[1] and context[0] % 2 == 0:',
        replacement='if False:',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_mariadb_refusal_names_the_exists_form_that_keeps_the_rows'
        ),
    ),
    Mutant(
        name="mariadb-all-in-a-function-call-is-not-read",
        source_path="matview/dialects/mysql.py",
        original='if isinstance(right, sqlglot_exp.Anonymous) and str(right.this).upper() in _QUANTIFIERS:',
        replacement='if False and str(right.this).upper() in _QUANTIFIERS:',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_quantified_comparisons_the_server_keeps_stale_are_refused'
        ),
    ),
    Mutant(
        name="mariadb-exists-form-keeps-unknown-rows",
        source_path="matview/dialects/mysql.py",
        original='(True, 1): ("NOT EXISTS", "IS FALSE")',
        replacement='(True, 1): ("NOT EXISTS", "IS NOT TRUE")',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_mariadb_refusal_names_the_exists_form_that_keeps_the_rows'
        ),
    ),
    Mutant(
        name="mariadb-exists-form-of-a-negated-any-drops-unknown-rows",
        source_path="matview/dialects/mysql.py",
        original='(False, 1): ("EXISTS", "IS NOT FALSE")',
        replacement='(False, 1): ("EXISTS", "IS TRUE")',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_mariadb_refusal_names_the_exists_form_that_keeps_the_rows'
        ),
    ),
    Mutant(
        name="mariadb-value-form-reports-unknown-as-false",
        source_path="matview/dialects/mysql.py",
        original='decided, other = ("IS FALSE", "0") if universal else ("IS TRUE", "1")',
        replacement='decided, other = ("IS NOT TRUE", "0") if universal else ("IS TRUE", "1")',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_mariadb_refusal_names_the_exists_form_that_keeps_the_rows'
        ),
    ),
    Mutant(
        name="mariadb-value-form-drops-the-unknown-branch",
        source_path="matview/dialects/mysql.py",
        original='THEN NULL ELSE {undecided} END',
        replacement='THEN {undecided} ELSE {undecided} END',
        target_test=(
            'test_query_ast_materialization.MembershipPredicateTests.test_mariadb_refusal_names_the_exists_form_that_keeps_the_rows'
        ),
    ),
    Mutant(
        name="comparison-class-takes-a-digit-string-rounding-scale-as-an-integer",
        source_path="matview/dialects/comparison_class.py",
        original="and not scale.is_string and scale.name.isdigit() and int(scale.name) < 2**63",
        replacement="and scale.name.isdigit()",
        target_test="test_comparison_class.MariaDBRefusalDecisionTests.test_refusals",
    ),
    Mutant(
        name="filtered-projection-uses-new-predicate-for-old-row-retraction",
        source_path="matview/maintenance/zset.py",
        original="            upd_old_stmts=upd_old_list,\n            upd_new_stmts=[plus_stmt],\n            upd_cleanup_old_stmts=upd_clean_list,\n            trunc_stmts=trunc_stmts,\n            where_new=where_new,\n            where_old=where_old,",
        replacement="            upd_old_stmts=upd_old_list,\n            upd_new_stmts=[plus_stmt],\n            upd_cleanup_old_stmts=upd_clean_list,\n            trunc_stmts=trunc_stmts,\n            where_new=where_new,\n            where_old=where_new,",
        target_test=(
            "test_matview_sync.TestGeneratorAndManagerCodePaths."
            "test_filtered_projection_retracts_old_membership_on_update_and_delete"
        ),
    ),
    # SQLite maintains SUM/TOTAL/AVG over joins by recomputing the affected
    # group natively (exact storage-class semantics), so the retraction site
    # exercised by the SQLite target test is the native recompute assignment.
    # The PostgreSQL/MySQL delta fold (_delta_sum_minus) is not reachable from
    # this SQLite-only runner; see TODO.md (mutation testing) for that gap.
    Mutant(
        name="sqlite-join-sum-retraction-keeps-stale-value",
        source_path="matview/maintenance/join.py",
        original='minus_assignments.append(f"{c} = {_build_join_recompute_subquery(item)}")',
        replacement='minus_assignments.append(f"{c} = {mv_table}.{c}")',
    ),
    Mutant(
        name="sqlite-join-sum-retraction-coalesces-all-null-group-to-zero",
        source_path="matview/maintenance/join.py",
        original='minus_assignments.append(f"{c} = {_build_join_recompute_subquery(item)}")',
        replacement='minus_assignments.append(f"{c} = COALESCE({_build_join_recompute_subquery(item)}, 0)")',
    ),
    Mutant(
        name="distinct-auxiliary-retraction-increments-reference-count",
        source_path="matview/maintenance/single.py",
        original="f\"    SET {self._q('__ref_cnt')} = {aux_tbl}.{self._q('__ref_cnt')} - 1\\n\"",
        replacement="f\"    SET {self._q('__ref_cnt')} = {aux_tbl}.{self._q('__ref_cnt')} + 1\\n\"",
        target_test=(
            "test_matview_sync.TestGeneratorAndManagerCodePaths."
            "test_24_metamorphic_mv_invariants_and_rebuild_consistency"
        ),
    ),
    Mutant(
        name="join-count-retraction-adds-instead-of-subtracting",
        source_path="matview/maintenance/join.py",
        original='minus_assignments.append(f"{c} = {mv_table}.{c} - __mv_delta.{c}")',
        replacement='minus_assignments.append(f"{c} = {mv_table}.{c} + __mv_delta.{c}")',
    ),
    Mutant(
        name="join-update-omits-old-row-retraction",
        source_path="matview/maintenance/join.py",
        original="upd_old_stmts=[minus_stmt],",
        replacement="upd_old_stmts=[],",
    ),
    Mutant(
        name="backfill-watermark-skips-update-at-inclusive-cursor",
        source_path="matview/maintenance/single.py",
        original="NEW.{q_pk} > backfill_cursor_pk",
        replacement="NEW.{q_pk} >= backfill_cursor_pk",
        target_test=(
            "test_matview_sync.TestGeneratorAndManagerCodePaths."
            "test_backfill_watermark_includes_cursor_row_update"
        ),
    ),
    Mutant(
        name="join-retraction-reads-new-row-instead-of-old-row",
        source_path="matview/maintenance/join.py",
        original="upd_old_stmts=[minus_stmt],",
        replacement='upd_old_stmts=[minus_stmt.replace("OLD.", "NEW.")],',
    ),
    Mutant(
        name="pk-swap-native-projection-drops-not-exists-guard",
        source_path="matview/maintenance/zset.py",
        original='f"    AND NOT EXISTS (SELECT 1 FROM {q_base_t} WHERE {base_pk_eq_old}{and_base_where});"',
        replacement='";"',
        target_test=(
            "test_p0_pk_swap_and_collation.TestFinding6PkSwapAndShift."
            "test_pk_swap_execution_data_loss_prevention"
        ),
    ),
    Mutant(
        name="pk-swap-native-projection-drops-where-from-not-exists-guard",
        source_path="matview/maintenance/zset.py",
        original='f"    AND NOT EXISTS (SELECT 1 FROM {q_base_t} WHERE {base_pk_eq_old}{and_base_where});"',
        replacement='f"    AND NOT EXISTS (SELECT 1 FROM {q_base_t} WHERE {base_pk_eq_old});"',
        target_test=(
            "test_p0_pk_swap_and_collation.TestFinding6PkSwapAndShift."
            "test_filtered_native_pk_projection_where_exit_and_swap_live_equivalence"
        ),
    ),
    Mutant(
        name="pk-swap-refcount-projection-drops-row-count-guard",
        source_path="matview/maintenance/zset.py",
        original='f"    WHERE ({mv_table}.__mv_pk = ({pk_old})) AND {mv_table}.__mv_row_count <= 0;"',
        replacement='f"    WHERE ({mv_table}.__mv_pk = ({pk_old}));"',
        target_test=(
            "test_p0_pk_swap_and_collation.TestFinding6PkSwapAndShift."
            "test_refcount_projection_pk_swap_live_equivalence"
        ),
    ),
    Mutant(
        name="pk-swap-refcount-projection-update-omits-old-decrement",
        source_path="matview/maintenance/zset.py",
        original=(
            "            del_stmts_list = [minus_stmt, clean_stmt]\n"
            "            upd_old_list = [minus_stmt]\n"
            "            upd_clean_list = [clean_stmt]"
        ),
        replacement=(
            "            del_stmts_list = [minus_stmt, clean_stmt]\n"
            "            upd_old_list = []\n"
            "            upd_clean_list = [clean_stmt]"
        ),
        target_test=(
            "test_p0_pk_swap_and_collation.TestFinding6PkSwapAndShift."
            "test_refcount_projection_pk_swap_live_equivalence"
        ),
    ),
    Mutant(
        name="zset-watermark-new-skips-update-at-inclusive-cursor",
        source_path="matview/maintenance/zset.py",
        original='                f"AND (backfill_cursor_pk IS NULL OR (NEW.{q_pk} > backfill_cursor_pk AND NEW.{q_pk} <= backfill_max_pk)))"',
        replacement='                f"AND (backfill_cursor_pk IS NULL OR (NEW.{q_pk} >= backfill_cursor_pk AND NEW.{q_pk} <= backfill_max_pk)))"',
        target_test=(
            "test_p0_backfill_watermark_safety.BackfillWatermarkSafetyTests."
            "test_projection_watermark_updates_exact_inclusive_cursor_row"
        ),
    ),
    Mutant(
        name="zset-watermark-old-skips-retraction-at-inclusive-cursor",
        source_path="matview/maintenance/zset.py",
        original='                f"AND (backfill_cursor_pk IS NULL OR (OLD.{q_pk} > backfill_cursor_pk AND OLD.{q_pk} <= backfill_max_pk)))"',
        replacement='                f"AND (backfill_cursor_pk IS NULL OR (OLD.{q_pk} >= backfill_cursor_pk AND OLD.{q_pk} <= backfill_max_pk)))"',
        target_test=(
            "test_p0_backfill_watermark_safety.BackfillWatermarkSafetyTests."
            "test_projection_watermark_deletes_exact_inclusive_cursor_row"
        ),
    ),
    Mutant(
        name="single-watermark-drops-unclaimed-null-cursor-gate",
        source_path="matview/maintenance/single.py",
        original='                f"AND (backfill_cursor_pk IS NULL OR (NEW.{q_pk} > backfill_cursor_pk AND NEW.{q_pk} <= backfill_max_pk)))"',
        replacement='                f"AND NEW.{q_pk} > backfill_cursor_pk AND NEW.{q_pk} <= backfill_max_pk)"',
        target_test=(
            "test_p0_backfill_watermark_safety.BackfillWatermarkSafetyTests."
            "test_populate_false_gates_writes_until_backfill_claims_and_reports_incomplete"
        ),
    ),
    Mutant(
        name="single-backfill-trigger-omits-unreferenced-pk-update-key",
        source_path="matview/maintenance/single.py",
        original="            update_key_columns=[wm_pk_col] if wm_pk_col else None,",
        replacement="            update_key_columns=None,",
        target_test=(
            "test_p0_backfill_watermark_safety.BackfillWatermarkSafetyTests."
            "test_backfill_unreferenced_pk_update_across_watermark_boundaries"
        ),
    ),
    Mutant(
        name="sqlite-scan-order-update-keys-dropped",
        source_path="matview/maintenance/single.py",
        original="            sqlite_scan_order_columns=self._sqlite_scan_order_key_columns(),",
        replacement="            sqlite_scan_order_columns=[],",
        target_test=(
            "test_sqlite_exact_float_aggregates.TestScanOrderIndexDifferential."
            "test_an_update_that_only_reorders_the_scan_is_seen"
        ),
    ),
    Mutant(
        name="sqlite-scan-order-update-keys-omit-the-primary-key",
        source_path="matview/maintenance/single.py",
        original="        cols = [c.name for c in ts.columns.values() if c.primary_key]",
        replacement="        cols = []",
        target_test=(
            "test_sqlite_exact_float_aggregates.TestScanOrderIndexDifferential."
            "test_an_update_that_only_reorders_the_scan_is_seen"
        ),
    ),
    Mutant(
        name="sqlite-scan-order-update-keys-omit-indexed-columns",
        source_path="matview/maintenance/single.py",
        original="        cols += [col for ix in ts.indexes for entry in ix.columns for col in self._sqlite_index_entry_columns(entry, ts)]",
        replacement="        cols += []",
        target_test=(
            "test_sqlite_exact_float_aggregates.TestScanOrderIndexDifferential."
            "test_an_update_that_only_reorders_the_scan_is_seen"
        ),
    ),
    Mutant(
        name="sqlite-schema-sql-drops-the-live-indexes",
        source_path="matview/manager.py",
        original="                    declared = replace(declared, indexes=(*live.indexes, *extra))",
        replacement="                    pass",
        target_test=(
            "test_sqlite_exact_float_aggregates.TestScanOrderIndexDifferential."
            "test_an_update_that_only_reorders_the_scan_is_seen"
        ),
    ),
    Mutant(
        name="sqlite-writer-guard-ignores-unique-key-columns",
        source_path="matview/dialects/emitters.py",
        original='            f" OF {\', \'.join(self._q(c) for c in dict.fromkeys([*restricted_cols, *unique_key_cols, *rowid_names]))}"',
        replacement='            f" OF {\', \'.join(self._q(c) for c in dict.fromkeys([*restricted_cols, *rowid_names]))}"',
        target_test=(
            "test_sqlite_maintenance_cost.ReplaceGuardTests.test_unconfigured_writer_is_refused_for_an_unread_conflicting_column"
        ),
    ),
    Mutant(
        name="sqlite-writer-guard-ignores-the-rowid-names",
        source_path="matview/dialects/emitters.py",
        original='            f" OF {\', \'.join(self._q(c) for c in dict.fromkeys([*restricted_cols, *unique_key_cols, *rowid_names]))}"',
        replacement='            f" OF {\', \'.join(self._q(c) for c in dict.fromkeys([*restricted_cols, *unique_key_cols]))}"',
        target_test=(
            "test_sqlite_maintenance_cost.ReplaceGuardTests.test_unconfigured_writer_is_refused_for_an_unread_conflicting_column"
        ),
    ),
    Mutant(
        name="sqlite-writer-guard-fires-on-every-update",
        source_path="matview/dialects/emitters.py",
        original='            if upd_of_clause and unique_key_cols is not None',
        replacement='            if False',
        target_test=(
            "test_sqlite_maintenance_cost.GuardTriggerCostTests.test_update_of_an_unread_column_costs_the_trigger_floor"
        ),
    ),
    Mutant(
        name="sqlite-update-trigger-omits-the-rowid-names-for-an-alias-key",
        source_path="matview/dialects/emitters.py",
        original='            upd_of_cols += rowid_names',
        replacement='            pass',
        target_test=(
            "test_sqlite_maintenance_cost.UpdateOfCoversEveryReadColumnTests.test_set_rowid_moves_a_row_of_an_integer_primary_key_table"
        ),
    ),
    Mutant(
        name="sqlite-signature-ignores-unique-indexes",
        source_path="matview/manager.py",
        original='                        h.update(f"{ts.name}:sqlite_uqs:{\';\'.join(uq_sigs)}".encode("utf-8"))',
        replacement='                        pass',
        target_test=(
            "test_sqlite_maintenance_cost.ReplaceGuardTests.test_a_new_unique_index_changes_the_view_signature"
        ),
    ),
    Mutant(
        name="sqlite-same-group-count-only-update-rewrites-the-group",
        source_path="matview/maintenance/single.py",
        original='            return same_cond, []',
        replacement='            return None, None',
        target_test=(
            "test_sqlite_maintenance_cost.SameGroupUpdateTests.test_moving_an_event_within_its_bucket_writes_only_the_source_row"
        ),
    ),
    Mutant(
        name="sqlite-identical-expression-ignores-explicit-collation",
        source_path="matview/dialects/emitters.py",
        original='        same_bytes = f" AND CAST({old} AS BLOB) IS CAST({new} AS BLOB)" if expression else ""',
        replacement='        same_bytes = ""',
        target_test=(
            "test_sqlite_maintenance_cost.SameGroupUpdateTests.test_an_explicit_collation_in_a_group_key_does_not_hide_a_spelling_change"
        ),
    ),
    Mutant(
        name="sqlite-drift-does-not-name-the-added-unique-index",
        source_path="matview/manager.py",
        original='                    report[v_name] = "unique_index_added" if self._sqlite_unique_index_added(plan, schemas) else "drifted"',
        replacement='                    report[v_name] = "drifted"',
        target_test=(
            "test_sqlite_maintenance_cost.ReplaceGuardTests.test_the_drift_names_a_unique_index_added_after_registration"
        ),
    ),
    Mutant(
        name="sqlite-self-join-scope-skips-non-owning-occurrences",
        source_path="matview/maintenance/tier2.py",
        original='                self_join_non_owners.append(target_idx)',
        replacement='                pass',
        target_test=(
            "test_sqlite_maintenance_cost.SelfJoinGroupScopeTests.test_every_view_matches_after_every_statement_and_rollback"
        ),
    ),
    Mutant(
        name="sqlite-self-join-scope-old-row-in-one-occurrence-only",
        source_path="matview/maintenance/tier2.py",
        original='                for mask in range(1, 1 << len(non_owners))',
        replacement='                for mask in (1,)',
        target_test=(
            "test_sqlite_maintenance_cost.SelfJoinGroupScopeTests.test_random_self_joins_match_the_live_view_under_random_writes"
        ),
    ),
    Mutant(
        name="sqlite-self-join-scope-accepts-a-collation-folded-key",
        source_path="matview/maintenance/tier2.py",
        original='        if not single_spelling or (key_col.collation or "BINARY").upper() != "BINARY":',
        replacement="        if not single_spelling:",
        target_test=(
            "test_sqlite_maintenance_cost.SelfJoinGroupScopeTests."
            "test_a_collation_folded_group_key_keeps_the_unscoped_refresh"
        ),
    ),
    Mutant(
        name="sqlite-self-join-scope-accepts-a-non-strict-integer-key",
        source_path="matview/maintenance/tier2.py",
        original='        single_spelling = affinity == "TEXT" or (affinity == "INTEGER" and key_table is not None and key_table.strict)',
        replacement='        single_spelling = affinity in ("TEXT", "INTEGER")',
        target_test=(
            "test_sqlite_maintenance_cost.SelfJoinGroupScopeTests."
            "test_a_non_strict_integer_key_keeps_the_unscoped_refresh"
        ),
    ),
    Mutant(
        name="sqlite-self-join-scope-accepts-a-mixed-storage-key",
        source_path="matview/maintenance/tier2.py",
        original='        single_spelling = affinity == "TEXT" or (affinity == "INTEGER" and key_table is not None and key_table.strict)',
        replacement="        single_spelling = True",
        target_test=(
            "test_sqlite_maintenance_cost.SelfJoinGroupScopeTests."
            "test_a_key_with_several_storage_classes_keeps_the_unscoped_refresh"
        ),
    ),
    Mutant(
        name="zset-backfill-trigger-omits-watermark-rowid-key",
        source_path="matview/maintenance/zset.py",
        original=(
            "        if (\n"
            "            self.watermark_catalog_table\n"
            "            and wm_pk_col\n"
            "            and wm_pk_col.lower() not in {c.lower() for c in upd_key_cols}\n"
            "        ):\n"
            "            upd_key_cols.append(wm_pk_col)"
        ),
        replacement="        pass",
        target_test=(
            "test_p0_backfill_watermark_safety.BackfillWatermarkSafetyTests."
            "test_backfill_unreferenced_rowid_update_on_text_pk_table"
        ),
    ),
    Mutant(
        name="emitters-sqlite-implicit-rowid-omits-unchanged-guard",
        source_path="matview/dialects/emitters.py",
        original=(
            "            conds.extend(f\"OLD.{rowid_alias} = NEW.{rowid_alias}\" for rowid_alias in rowid_aliases)"
        ),
        replacement="            pass",
        target_test=(
            "test_p0_backfill_watermark_safety.BackfillWatermarkSafetyTests."
            "test_backfill_unreferenced_rowid_update_on_text_pk_table"
        ),
    ),
    Mutant(
        name="pg-stage3-join-omits-inclusion-exclusion-correction",
        source_path="matview/maintenance/join.py",
        original="                for subset_size in range(1, n_joins + 1):",
        replacement="                for subset_size in range(1, 2):",
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_stage3_multi_source_inclusion_exclusion_codegen"
        ),
    ),
    Mutant(
        name="stage4-join-empty-group-delete-falls-back-to-full-table-scan",
        source_path="matview/maintenance/join.py",
        original=(
            "                    del_zero_stmt = (\n"
            "                        f\"DELETE FROM {mv_table}\\n\"\n"
            "                        f\"    WHERE {pk_in_lhs} IN (\\n\"\n"
            "                        f\"        SELECT {', '.join(pk_sel_old)}\\n\"\n"
            "                        f\"        FROM {from_old_eff}{where_old_eff}\\n\"\n"
            "                        f\"    ) AND {mv_table}.{self._q(row_count_col)} <= 0;\"\n"
            "                    )"
        ),
        replacement=(
            "                    del_zero_stmt = (\n"
            "                        f\"DELETE FROM {mv_table} WHERE {mv_table}.{self._q(row_count_col)} <= 0;\"\n"
            "                    )"
        ),
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_stage4_lean_row_triggers_codegen_sqlite_and_mysql"
        ),
    ),
    Mutant(
        name="stage4-one-row-sqlite-sum-drops-scalar-subquery-scope",
        source_path="matview/maintenance/join.py",
        original="f\"THEN ({eff_s}) ELSE (SELECT SUM(__v) FROM (SELECT ({eff_s}) AS __v)) END)\"",
        replacement="f\"THEN ({eff_s}) ELSE (SELECT SUM({eff_s})) END)\"",
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_stage4_lean_row_triggers_codegen_sqlite_and_mysql"
        ),
    ),
    Mutant(
        name="pg-repair-fence-omits-repeatable-read-check",
        source_path="matview/dialects/pg_statement.py",
        original="\"    IF pg_catalog.current_setting('transaction_isolation') IN ('repeatable read', 'serializable') THEN\\n\"",
        replacement="\"    IF pg_catalog.current_setting('transaction_isolation') IN ('serializable') THEN\\n\"",
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_repair_snapshot_fence_codegen"
        ),
    ),
    Mutant(
        name="pg-repair-fence-weakens-for-share-to-for-key-share",
        source_path="matview/dialects/pg_statement.py",
        original="f\"        PERFORM 1 FROM {self.repair_fence_catalog_table} WHERE view_name = '{view_lit}' FOR SHARE;\\n\"",
        replacement="f\"        PERFORM 1 FROM {self.repair_fence_catalog_table} WHERE view_name = '{view_lit}' FOR KEY SHARE;\\n\"",
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_repair_snapshot_fence_codegen"
        ),
    ),
    Mutant(
        name="plain-view-inliner-skips-cycle-check",
        source_path="matview/sql_frontend.py",
        original="                if stack_key in active_stack or (not tbl_db and t_low in active_stack):\n                    chain = \" -> \".join([*active_stack, canon_name])\n                    raise ValueError(f\"Cyclic plain SQL view reference detected: {chain}\")",
        replacement="                if False:\n                    chain = \" -> \".join([*active_stack, canon_name])\n                    raise ValueError(f\"Cyclic plain SQL view reference detected: {chain}\")",
        target_test=(
            "test_p1_manager_safety.TestPlainViewAsSource."
            "test_cte_shadowing_cycle_depth_and_registered_mv_refusal"
        ),
    ),
    Mutant(
        name="pg-minmax-drops-collation-on-varchar",
        source_path="matview/dialects/base.py",
        original="        type_part, coll_tail = split_trailing_collate(arg_type, Dialect.POSTGRES)",
        replacement="        type_part, coll_tail = arg_type.strip(), \"\"",
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_minmax_varchar_collation_name_and_numeric_group_rep_codegen"
        ),
    ),
    Mutant(
        name="pg-numeric-group-key-skips-rep-refresh",
        source_path="matview/dialects/pg_statement.py",
        original="        if (has_old or force_recompute_extremes) and spec.recompute_group_keys is not None and grp_exprs:",
        replacement="        if False and (has_old or force_recompute_extremes) and spec.recompute_group_keys is not None and grp_exprs:",
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_minmax_varchar_collation_name_and_numeric_group_rep_codegen"
        ),
    ),
    Mutant(
        name="pg-agg-group-update-skips-same-scale-ctid-move",
        source_path="matview/dialects/pg_statement.py",
        original=(
            "                        rep_conds.append(\n"
            "                            f\"({mv}.{col} IS DISTINCT FROM NULL AND (\"\n"
            "                            f\"ROW({mv}.{col})::pg_catalog.text = ANY(__mv_r.{dcol}) OR \"\n"
            "                            f\"(__mv_r.{icol} IS NOT NULL AND \"\n"
            "                            f\"NOT (ARRAY[ROW({mv}.{col})::pg_catalog.text] @> __mv_r.{icol}))))\"\n"
            "                        )"
        ),
        replacement=(
            "                        rep_conds.append(\n"
            "                            f\"({mv}.{col} IS DISTINCT FROM NULL AND \"\n"
            "                            f\"ROW({mv}.{col})::pg_catalog.text = ANY(__mv_r.{dcol}) AND \"\n"
            "                            f\"NOT (ROW({mv}.{col})::pg_catalog.text = ANY(COALESCE(__mv_r.{icol}, ARRAY[]::pg_catalog.text[]))))\"\n"
            "                        )"
        ),
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_minmax_varchar_collation_name_and_numeric_group_rep_codegen"
        ),
    ),
    Mutant(
        name="pg-agg-group-insert-skips-diff-scale-rep-refresh",
        source_path="matview/dialects/pg_statement.py",
        original="        elif not has_old and not force_recompute_extremes and spec.recompute_group_keys is not None and grp_exprs:",
        replacement="        elif False and not has_old and not force_recompute_extremes and spec.recompute_group_keys is not None and grp_exprs:",
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_minmax_varchar_collation_name_and_numeric_group_rep_codegen"
        ),
    ),
    Mutant(
        name="pg-counted-rows-update-skips-same-scale-ctid-move",
        source_path="matview/dialects/pg_statement.py",
        original=(
            "                        rec_conds.append(\n"
            "                            f\"({mv_table}.{qc} IS DISTINCT FROM NULL AND (\"\n"
            "                            f\"ROW({mv_table}.{qc})::pg_catalog.text = ANY(__mv_r.{dcol}) OR \"\n"
            "                            f\"(__mv_r.{icol} IS NOT NULL AND \"\n"
            "                            f\"NOT (ARRAY[ROW({mv_table}.{qc})::pg_catalog.text] @> __mv_r.{icol}))))\"\n"
            "                        )"
        ),
        replacement=(
            "                        rec_conds.append(\n"
            "                            f\"({mv_table}.{qc} IS DISTINCT FROM NULL AND \"\n"
            "                            f\"ROW({mv_table}.{qc})::pg_catalog.text = ANY(__mv_r.{dcol}) AND \"\n"
            "                            f\"NOT (ROW({mv_table}.{qc})::pg_catalog.text = ANY(COALESCE(__mv_r.{icol}, ARRAY[]::pg_catalog.text[]))))\"\n"
            "                        )"
        ),
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_minmax_varchar_collation_name_and_numeric_group_rep_codegen"
        ),
    ),
    Mutant(
        name="pg-counted-rows-insert-skips-diff-scale-rep-refresh",
        source_path="matview/dialects/pg_statement.py",
        original=(
            "                        ins_conds.append(\n"
            "                            f\"({mv_table}.{qc} IS DISTINCT FROM NULL AND __mv_r.{icol} IS NOT NULL AND \"\n"
            "                            f\"NOT (ARRAY[ROW({mv_table}.{qc})::pg_catalog.text] @> __mv_r.{icol}))\"\n"
            "                        )"
        ),
        replacement=(
            "                        ins_conds.append(\"FALSE\")"
        ),
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_minmax_varchar_collation_name_and_numeric_group_rep_codegen"
        ),
    ),
    Mutant(
        name="pg-drop-partition-drift-ignored",
        source_path="matview/manager.py",
        original="                                if not tbl_exists or live_parts != recorded_parts:\n                                    status = _merge(status, \"partitions_changed\")",
        replacement="                                if False:\n                                    status = _merge(status, \"partitions_changed\")",
        target_test=(
            "test_p1_manager_safety.TestPgPartitionDropAndTruncateTriggerDrift."
            "test_pg_partition_drop_and_truncate_trigger_drift_detection"
        ),
    ),
    Mutant(
        name="pg-live-trigger-names-uses-information-schema",
        source_path="matview/manager.py",
        original="                \"SELECT t.tgname FROM pg_catalog.pg_trigger t \"",
        replacement="                \"SELECT trigger_name FROM information_schema.triggers WHERE trigger_schema = current_schema(); -- \"",
        target_test=(
            "test_p1_manager_safety.TestPgPartitionDropAndTruncateTriggerDrift."
            "test_pg_partition_drop_and_truncate_trigger_drift_detection"
        ),
    ),
    Mutant(
        name="pg-expr-probe-skips-dedup-setop-output-cols",
        source_path="matview/dialects/pg_statement.py",
        original="        if has_dedup_setop:\n            resolved_cols: Optional[List[str]] = None",
        replacement="        if False and has_dedup_setop:\n            resolved_cols: Optional[List[str]] = None",
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_registration_expr_type_probing_complex_shapes_codegen"
        ),
    ),
    Mutant(
        name="pg-expr-probe-drops-with-prefix",
        source_path="matview/dialects/pg_statement.py",
        original="            prefix = raw_sql[toks[lo].start : toks[i].start].strip() + \"\\n\"",
        replacement="            prefix = \"\"",
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_registration_expr_type_probing_complex_shapes_codegen"
        ),
    ),
    Mutant(
        name="dotted-base-table-q-splits-known-ident",
        source_path="matview/dialects/base.py",
        original="        if \".\" in s and self._is_known_single_ident(s):",
        replacement="        if False and \".\" in s and self._is_known_single_ident(s):",
        target_test=(
            "test_p1_sqlglot_builders.TestSqlglotExpBuilders."
            "test_dotted_base_tables_and_special_char_user_indexes"
        ),
    ),
    Mutant(
        name="backfill-dotted-table-splits-qualified",
        source_path="matview/manager.py",
        original="            base_t = quote_sql_identifier(plan.view_spec.base_table, self.dialect, allow_qualified=False)",
        replacement="            base_t = quote_sql_identifier(plan.view_spec.base_table, self.dialect)",
        target_test=(
            "test_p1_sqlglot_builders.TestSqlglotExpBuilders."
            "test_dotted_base_tables_and_special_char_user_indexes"
        ),
    ),
    Mutant(
        name="user-index-backing-col-map-drops-special-alias",
        source_path="matview/maintenance/single.py",
        original="                r'\\s+AS\\s+(?:\"(?:\"\"|[^\"])+\"|`(?:``|[^`])+`|\\[[^\\]]+\\]|[A-Za-z0-9_]+)\\s*$',",
        replacement="                r'\\s+AS\\s+[A-Za-z0-9_\"`\\[\\]]+\\s*$',",
        target_test=(
            "test_p1_sqlglot_builders.TestSqlglotExpBuilders."
            "test_dotted_base_tables_and_special_char_user_indexes"
        ),
    ),
    Mutant(
        name="user-index-bare-compound-root-replace",
        source_path="matview/planner.py",
        original="            if isinstance(copied, sqlglot_exp.Column) and copied.name and not copied.table:",
        replacement="            if False and isinstance(copied, sqlglot_exp.Column) and copied.name and not copied.table:",
        target_test=(
            "test_p1_sqlglot_builders.TestSqlglotExpBuilders."
            "test_dotted_base_tables_and_special_char_user_indexes"
        ),
    ),
    Mutant(
        name="zset-union-populate-unquoted-cols",
        source_path="matview/maintenance/zset.py",
        original="                pk_u = self._canonical_group_pk_expr(q_user_columns, key_types=setop_key_types)\n                grp_u = \", \".join(\n                    self._group_by_exprs_for_query(q_user_columns, include_canonical_pk=True, key_types=setop_key_types)\n                )\n                initial_populate_sqls.append(\n                    f\"INSERT INTO {mv_table} (__mv_pk, {', '.join(q_user_columns)}, __mv_row_count)\\n\"",
        replacement="                pk_u = self._canonical_group_pk_expr(user_columns, key_types=setop_key_types)\n                grp_u = \", \".join(\n                    self._group_by_exprs_for_query(user_columns, include_canonical_pk=True, key_types=setop_key_types)\n                )\n                initial_populate_sqls.append(\n                    f\"INSERT INTO {mv_table} (__mv_pk, {', '.join(q_user_columns)}, __mv_row_count)\\n\"",
        target_test=(
            "test_p1_sqlglot_builders.TestSqlglotExpBuilders."
            "test_dotted_base_tables_and_special_char_user_indexes"
        ),
    ),
    Mutant(
        name="mysql-repair-skips-repeatable-read-base-locks",
        source_path="matview/manager.py",
        original="                    self._run_lock_probes(cur, mysql_lock_stmts)\n                    self._clear_view_contents(cur, plan)",
        replacement="                    self._clear_view_contents(cur, plan)",
        target_test=(
            "test_concurrent_backfill.TestMySqlRepairViewLockingOffline."
            "test_mysql_repair_view_contents_sets_repeatable_read_locks_base_tables_and_retries_on_deadlock"
        ),
    ),
    Mutant(
        name="mysql-lock-planner-locks-another-databases-table-unqualified",
        source_path="matview/manager.py",
        original='                db_key = "" if current_db is None or schema == current_db else schema',
        replacement='                db_key = ""',
        target_test=(
            "test_concurrent_backfill.TestMySqlRepairViewLockingOffline."
            "test_mysql_lock_planner_dedups_by_exact_db_and_name_and_skips_internal_objects"
        ),
    ),
    Mutant(
        name="mysql-lock-planner-dedup-drops-db-qualifier",
        source_path="matview/manager.py",
        original="                targets_by_key.setdefault((db_key, name), (name, q_ref))",
        replacement='                targets_by_key.setdefault(("", name), (name, q_ref))',
        target_test=(
            "test_concurrent_backfill.TestMySqlRepairViewLockingOffline."
            "test_mysql_lock_planner_dedups_by_exact_db_and_name_and_skips_internal_objects"
        ),
    ),
    Mutant(
        name="mysql-lock-planner-dedup-casefolds-table-name",
        source_path="matview/manager.py",
        original="                targets_by_key.setdefault((db_key, name), (name, q_ref))",
        replacement="                targets_by_key.setdefault((db_key, name.lower()), (name, q_ref))",
        target_test=(
            "test_concurrent_backfill.TestMySqlRepairViewLockingOffline."
            "test_mysql_lock_planner_dedups_by_exact_db_and_name_and_skips_internal_objects"
        ),
    ),
    Mutant(
        name="mysql-lock-planner-locks-internal-objects",
        source_path="matview/manager.py",
        original="            if leaf.lower().startswith(internal_prefixes):\n                continue",
        replacement="            if False and leaf.lower().startswith(internal_prefixes):\n                continue",
        target_test=(
            "test_concurrent_backfill.TestMySqlRepairViewLockingOffline."
            "test_mysql_lock_planner_dedups_by_exact_db_and_name_and_skips_internal_objects"
        ),
    ),
    Mutant(
        name="mysql-lock-planner-self-qualified-table-not-merged",
        source_path="matview/manager.py",
        original='            if current_db is not None and db_key == current_db:',
        replacement='            if False and current_db is not None and db_key == current_db:',
        target_test=(
            "test_concurrent_backfill.TestMySqlRepairViewLockingOffline."
            "test_mysql_lock_planner_dedups_by_exact_db_and_name_and_skips_internal_objects"
        ),
    ),
    Mutant(
        name="mysql-lock-planner-ignores-foreign-db-schema-lookup",
        source_path="matview/manager.py",
        original='            ts = foreign_schema(db_key, leaf_name) if foreign_schema is not None else None',
        replacement='            ts = None',
        target_test=(
            "test_concurrent_backfill.TestMySqlRepairViewLockingOffline."
            "test_mysql_lock_planner_dedups_by_exact_db_and_name_and_skips_internal_objects"
        ),
    ),
    Mutant(
        name="mysql-recompute-subquery-skips-lock-in-share-mode",
        source_path="matview/maintenance/single.py",
        original="            lock_part = \" LOCK IN SHARE MODE\" if self.dialect == Dialect.MYSQL else \"\"",
        replacement="            lock_part = \"\"",
        target_test=(
            "test_concurrent_backfill.TestMySqlRepairViewLockingOffline."
            "test_mysql_minmax_and_bitwise_recompute_subqueries_emit_lock_in_share_mode"
        ),
    ),
    Mutant(
        name="sqlite-var-distinct-drops-deduplication",
        source_path="matview/dialects/sqlite.py",
        original="                if is_distinct and fn_up in (",
        replacement="                if False and is_distinct and fn_up in (",
        target_test=(
            "test_sqlite_distinct_filtered_aggregates.TestDistinctAndFilteredStatBitBool."
            "test_exact_differential_deterministic_scenarios"
        ),
    ),
    Mutant(
        name="pg-union-array-skips-mixed-dimensions",
        source_path="matview/dialects/base.py",
        original="            if all(m is not None for m in arr_matches):\n                elems = [m.group(1).strip() for m in arr_matches if m is not None]",
        replacement="            if all(m is not None for m in arr_matches) and len({m.group(2) for m in arr_matches if m is not None}) == 1:\n                elems = [m.group(1).strip() for m in arr_matches if m is not None]",
        target_test=(
            "test_native_result_types.SetopCommonTypesPgCatalogAndNameTests."
            "test_postgres_cross_branch_union_array_scalar_and_collation_widening_offline"
        ),
    ),
    Mutant(
        name="pg-union-drops-nondefault-collation-with-default-branch",
        source_path="matview/dialects/base.py",
        original="                nonempty_imp = [c for c in implicit_colls if c]\n                if nonempty_imp:",
        replacement="                nonempty_imp = [c for c in implicit_colls if c]\n                if nonempty_imp and all(implicit_colls):",
        target_test=(
            "test_native_result_types.SetopCommonTypesPgCatalogAndNameTests."
            "test_postgres_cross_branch_union_array_scalar_and_collation_widening_offline"
        ),
    ),
    Mutant(
        name="pg-tier3-setop-quantifier-left-on-arm",
        source_path="matview/maintenance/tier3.py",
        original="                if bi > 0:\n                    # The token splitter leaves",
        replacement="                if False and bi > 0:\n                    # The token splitter leaves",
        target_test=(
            "test_native_result_types.SetopCommonTypesPgCatalogAndNameTests."
            "test_postgres_set_operation_quantifiers_nested_collation_and_arm_chain_offline"
        ),
    ),
    Mutant(
        name="pg-union-nested-explicit-collation-ignored",
        source_path="matview/dialects/base.py",
        original="        coll, explicit = self._infer_pg_expr_collation_and_strength(expr)\n        return coll if explicit else None",
        replacement="        coll, explicit = self._infer_pg_expr_collation_and_strength(expr)\n        return None",
        target_test=(
            "test_native_result_types.SetopCommonTypesPgCatalogAndNameTests."
            "test_postgres_set_operation_quantifiers_nested_collation_and_arm_chain_offline"
        ),
    ),
    Mutant(
        name="pg-union-arm-chain-through-real-not-refused",
        source_path="matview/dialects/base.py",
        original="                if rank == 5 and wide and not is_root:",
        replacement="                if False and rank == 5 and wide and not is_root:",
        target_test=(
            "test_native_result_types.SetopCommonTypesPgCatalogAndNameTests."
            "test_postgres_set_operation_pairwise_tree_type_resolution_offline"
        ),
    ),
    Mutant(
        name="pg-union-arm-chain-ignores-set-operation-tree",
        source_path="matview/dialects/base.py",
        original="        tree = arm_tree\n        if tree is None:",
        replacement="        tree = None\n        if tree is None:",
        target_test=(
            "test_native_result_types.SetopCommonTypesPgCatalogAndNameTests."
            "test_postgres_set_operation_pairwise_tree_type_resolution_offline"
        ),
    ),
    Mutant(
        name="pg-union-nested-arms-typed-by-first-select",
        source_path="matview/maintenance/tier3.py",
        original="            if len(leaf_nodes) != len(b_sqls):",
        replacement="            if False and len(leaf_nodes) != len(b_sqls):",
        target_test=(
            "test_native_result_types.SetopCommonTypesPgCatalogAndNameTests."
            "test_postgres_set_operation_pairwise_tree_type_resolution_offline"
        ),
    ),
    Mutant(
        name="pg-union-trigger-qualifies-collation-name",
        source_path="matview/maintenance/zset.py",
        original="not is_after_dot and not is_before_dot and not is_fn_call and not is_collation_name:",
        replacement="not is_after_dot and not is_before_dot and not is_fn_call:",
        target_test=(
            "test_native_result_types.SetopCommonTypesPgCatalogAndNameTests."
            "test_postgres_array_scalar_inference_collation_and_unmodelled_arms_offline"
        ),
    ),
    Mutant(
        name="pg-union-arm-typed-from-base-table-through-cte-output-name",
        source_path="matview/dialects/base.py",
        original="                    and not (bs.has_cte or bs.has_subquery_in_from)\n",
        replacement="",
        target_test=(
            "test_native_result_types.SetopCommonTypesPgCatalogAndNameTests."
            "test_postgres_set_operation_pairwise_tree_type_resolution_offline"
        ),
    ),
    Mutant(
        name="pg-star-over-setop-relation-accepted",
        source_path="matview/planner.py",
        original="            if isinstance(star_ast, sqlglot_exp.Select) and any(\n                n is not None",
        replacement="            if False and isinstance(star_ast, sqlglot_exp.Select) and any(\n                n is not None",
        target_test=(
            "test_native_result_types.SetopCommonTypesPgCatalogAndNameTests."
            "test_postgres_array_scalar_inference_collation_and_unmodelled_arms_offline"
        ),
    ),
    Mutant(
        name="pg-citext-mixed-with-char-varchar-widens-to-text",
        source_path="matview/dialects/base.py",
        original='                if any(b != "CITEXT" and b != "TEXT" for b in bases):',
        replacement='                if False and any(b != "CITEXT" and b != "TEXT" for b in bases):',
        target_test=(
            "test_native_result_types.SetopCommonTypesPgCatalogAndNameTests."
            "test_postgres_array_scalar_inference_collation_and_unmodelled_arms_offline"
        ),
    ),
    Mutant(
        name="pg-union-zset-skips-branch-cast",
        source_path="matview/maintenance/zset.py",
        original="                if col_i < len(col_types) and self._pg_branch_expr_needs_cast(it, b_ctx, col_types[col_i]):",
        replacement="                if False and col_i < len(col_types) and self._pg_branch_expr_needs_cast(it, b_ctx, col_types[col_i]):",
        target_test=(
            "test_native_result_types.SetopCommonTypesPgCatalogAndNameTests."
            "test_postgres_cross_branch_union_array_scalar_and_collation_widening_offline"
        ),
    ),
    Mutant(
        name="window-cte-truncates-to-int",
        source_path="matview/dialects/base.py",
        original=(
            "            if isinstance(inner, sqlglot_exp.Window):\n"
            "                win_sql = inner.sql(_sqlglot_dialect(self.dialect))"
        ),
        replacement=(
            "            if isinstance(inner, sqlglot_exp.Window):\n"
            "                return self._int_type()\n"
            "                win_sql = inner.sql(_sqlglot_dialect(self.dialect))"
        ),
        target_test=(
            "test_native_result_types.ExactWindowExpressionTypesTests."
            "test_exact_window_expression_types_and_fail_closed_offline"
        ),
    ),
    Mutant(
        name="window-filter-skips-float-refusal",
        source_path="matview/planner.py",
        # The scope-resolver audit (_float_audit_nodes) is the classification
        # that decides the float refusal; the legacy window list only adds.
        original="                if isinstance(fn, sqlglot_exp.Filter):\n                    fn = fn.this",
        replacement="                if False and isinstance(fn, sqlglot_exp.Filter):\n                    fn = fn.this",
        target_test=(
            "test_native_result_types.ExactWindowExpressionTypesTests."
            "test_exact_window_expression_types_and_fail_closed_offline"
        ),
    ),
    Mutant(
        name="pg-bracket-omits-reentrant-flag",
        source_path="matview/dialects/templates.py",
        original="    __mv_overlap BOOLEAN := ((__mv_m & (__mv_m - 1)) <> 0) OR (__mv_re >= 2) OR (__mv_re <> 0 AND __mv_nd > 0);",
        replacement="    __mv_overlap BOOLEAN := (__mv_m & (__mv_m - 1)) <> 0;",
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_reentrant_nested_trigger_bracket_codegen"
        ),
    ),
    Mutant(
        name="pg-single-table-omits-reentrant-bracket",
        source_path="matview/maintenance/single.py",
        original="            pg_bracket = PgStatementBracket(\n                lock_table=mv_table,\n                source_bit=1,",
        replacement="            pg_bracket = None\n            if False:\n                pg_bracket = PgStatementBracket(\n                lock_table=mv_table,\n                source_bit=1,",
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_reentrant_nested_trigger_bracket_codegen"
        ),
    ),
    Mutant(
        name="sqlite-var-pop-misclassified-as-unrecognized",
        source_path="matview/planner_exact_routing.py",
        original='        "VAR_POP", "VARIANCE", "VARIANCE_POP", "VAR_SAMP", "VARIANCE_SAMP",',
        replacement='        "VAR_POP", "VARIANCE", "VAR_SAMP",',
        target_test=(
            "test_sqlite_distinct_filtered_aggregates.TestDistinctAndFilteredStatBitBool."
            "test_distinct_group_recompute_diagnostics_consistent_across_aggregates_and_dialects"
        ),
    ),
    Mutant(
        name="distinct-group-recompute-fallback-omitted",
        source_path="matview/planner_exact_routing.py",
        original="            return (\n                self._unrecognized_aggregate_group_fallback()\n                or self._distinct_aggregate_group_fallback()\n            )",
        replacement="            return self._unrecognized_aggregate_group_fallback()",
        target_test=(
            "test_sqlite_distinct_filtered_aggregates.TestDistinctAndFilteredStatBitBool."
            "test_distinct_group_recompute_diagnostics_consistent_across_aggregates_and_dialects"
        ),
    ),
    Mutant(
        name="mysql-sa-format-drops-temporal-fsp",
        source_path="matview/connectivity.py",
        original='    elif dialect == Dialect.MYSQL and raw_str in ("TIME", "DATETIME", "TIMESTAMP"):\n        # SQLAlchemy prints MySQL TIME(fsp=n)/DATETIME(fsp=n)/TIMESTAMP(fsp=n)\n        # without their fractional-seconds precision, silently truncating or\n        # rounding sub-second values in backing columns and MIN/MAX deltas.\n        fsp = getattr(col_type, "fsp", None)\n        if fsp is not None and int(fsp) > 0:\n            raw_str = f"{raw_str}({int(fsp)})"',
        replacement='    elif False and dialect == Dialect.MYSQL and raw_str in ("TIME", "DATETIME", "TIMESTAMP"):\n        fsp = getattr(col_type, "fsp", None)\n        if fsp is not None and int(fsp) > 0:\n            raw_str = f"{raw_str}({int(fsp)})"',
        target_test=(
            "test_native_result_types.MySQLPlannedResultTypeTests."
            "test_temporal_precision_introspection_and_expression_types"
        ),
    ),
    Mutant(
        name="mysql-dbapi-introspect-drops-temporal-fsp",
        source_path="matview/connectivity.py",
        original='            "INT", "INTEGER", "SMALLINT", "MEDIUMINT", "BIGINT", "FLOAT", "DOUBLE", "REAL",\n            "TIME", "DATETIME", "TIMESTAMP", "BIT", "BINARY", "VARBINARY",',
        replacement='            "INT", "INTEGER", "SMALLINT", "MEDIUMINT", "BIGINT", "FLOAT", "DOUBLE", "REAL",',
        target_test=(
            "test_native_result_types.MySQLPlannedResultTypeTests."
            "test_temporal_precision_introspection_and_expression_types"
        ),
    ),
    Mutant(
        name="mysql-ast-expr-drops-temporal-fsp",
        source_path="matview/dialects/base.py",
        original='            if self.dialect == Dialect.MYSQL:\n                my_tt = parse_type_text(bare, Dialect.MYSQL)',
        replacement='            if False and self.dialect == Dialect.MYSQL:\n                my_tt = parse_type_text(bare, Dialect.MYSQL)',
        target_test=(
            "test_native_result_types.MySQLPlannedResultTypeTests."
            "test_temporal_precision_introspection_and_expression_types"
        ),
    ),
    Mutant(
        name="mysql-backing-timestamp-omits-explicit-null",
        source_path="matview/dialects/base.py",
        original='                        elif not any(\n                            t.token_type == SQLGlotTokenType.NULL\n                            or (t.token_type != SQLGlotTokenType.IDENTIFIER and t.text.upper() == "NULL")\n                            for t in tail_toks\n                        ):\n                            line = f"{head} NULL DEFAULT NULL{tail}"',
        replacement='                        elif False and not any(\n                            t.token_type == SQLGlotTokenType.NULL\n                            or (t.token_type != SQLGlotTokenType.IDENTIFIER and t.text.upper() == "NULL")\n                            for t in tail_toks\n                        ):\n                            line = f"{head} NULL DEFAULT NULL{tail}"',
        target_test=(
            "test_native_result_types.MySQLPlannedResultTypeTests."
            "test_temporal_precision_introspection_and_expression_types"
        ),
    ),
    Mutant(
        name="pg-row-pseudotype-output-not-refused",
        source_path="matview/planner.py",
        original="        if self.dialect == Dialect.POSTGRES:\n            self._enforce_pg_no_pseudotype_outputs()",
        replacement="        if False and self.dialect == Dialect.POSTGRES:\n            self._enforce_pg_no_pseudotype_outputs()",
        target_test=(
            "test_native_result_types.PostgresPseudotypeOutputRefusalTests."
            "test_postgres_row_and_pseudotype_outputs_refused_offline"
        ),
    ),
    Mutant(
        name="pg-tuple-row-constructor-not-record",
        source_path="matview/dialects/base.py",
        original='                if kind == "Tuple":\n                    return "RECORD"',
        replacement='                if False and kind == "Tuple":\n                    return "RECORD"',
        target_test=(
            "test_native_result_types.PostgresPseudotypeOutputRefusalTests."
            "test_postgres_row_and_pseudotype_outputs_refused_offline"
        ),
    ),
    Mutant(
        name="sql-frontend-unwrap-parens-strips-tuple",
        source_path="matview/sql_frontend.py",
        original="        if closes_at_end and not has_top_level_comma:",
        replacement="        if closes_at_end:",
        target_test=(
            "test_native_result_types.PostgresPseudotypeOutputRefusalTests."
            "test_postgres_row_and_pseudotype_outputs_refused_offline"
        ),
    ),
    Mutant(
        name="pg-setop-pseudotype-output-not-refused",
        source_path="matview/dialects/postgres.py",
        original="            if isinstance(q_node, sqlglot_exp.SetOperation):",
        replacement="            if False and isinstance(q_node, sqlglot_exp.SetOperation):",
        target_test=(
            "test_native_result_types.PostgresPseudotypeOutputRefusalTests."
            "test_postgres_row_and_pseudotype_outputs_refused_offline"
        ),
    ),
    Mutant(
        name="pg-whole-row-and-syscol-guard-omitted",
        source_path="matview/planner.py",
        original="        if self.dialect == Dialect.POSTGRES:\n            self._enforce_pg_no_whole_row_or_system_columns()",
        replacement="        if False and self.dialect == Dialect.POSTGRES:\n            self._enforce_pg_no_whole_row_or_system_columns()",
        target_test=(
            "test_native_result_types.PostgresWholeRowAndSystemColumnRefusalTests."
            "test_postgres_whole_row_and_system_columns_refused_offline"
        ),
    ),
    Mutant(
        name="pg-whole-row-star-arg-not-refused",
        source_path="matview/dialects/postgres.py",
        original="                        if any(tbl_key in rels for rels, _ in scope_stack):\n                            raise UnsupportedMaterializedViewError(\n                                f\"PostgreSQL materialized view references whole-row value \"",
        replacement="                        if False and any(tbl_key in rels for rels, _ in scope_stack):\n                            raise UnsupportedMaterializedViewError(\n                                f\"PostgreSQL materialized view references whole-row value \"",
        target_test=(
            "test_native_result_types.PostgresWholeRowAndSystemColumnRefusalTests."
            "test_postgres_whole_row_and_system_columns_refused_offline"
        ),
    ),
    Mutant(
        name="pg-qualified-system-col-not-refused",
        source_path="matview/dialects/postgres.py",
        original="                    if _is_sys_col_ident(col_ident):\n                        tbl_key = _ident_key(tbl_id)",
        replacement="                    if False and _is_sys_col_ident(col_ident):\n                        tbl_key = _ident_key(tbl_id)",
        target_test=(
            "test_native_result_types.PostgresWholeRowAndSystemColumnRefusalTests."
            "test_postgres_whole_row_and_system_columns_refused_offline"
        ),
    ),
    Mutant(
        name="pg-lateral-source-skips-whole-row-walk",
        source_path="matview/dialects/postgres.py",
        original="                # Bare table-valued expression (e.g. `UNNEST(...)`, `LATERAL jsonb_each(...)`).\n                _walk_expr(src, query_node, cur_stack, local_ctes, set())",
        replacement="                # Bare table-valued expression (e.g. `UNNEST(...)`, `LATERAL jsonb_each(...)`).\n                pass",
        target_test=(
            "test_native_result_types.PostgresWholeRowAndSystemColumnRefusalTests."
            "test_postgres_whole_row_and_system_columns_refused_offline"
        ),
    ),
    Mutant(
        name="pg-inner-scope-syscol-masked-by-outer-cte",
        source_path="matview/dialects/postgres.py",
        original="                        for rels, bases in reversed(scope_stack):\n                            if any(_has_user_col(cs, col_ident) for cs in rels.values()):",
        replacement="                        for rels, bases in scope_stack:\n                            if any(_has_user_col(cs, col_ident) for cs in rels.values()):",
        target_test=(
            "test_native_result_types.PostgresWholeRowAndSystemColumnRefusalTests."
            "test_postgres_whole_row_and_system_columns_refused_offline"
        ),
    ),
    Mutant(
        name="pg-stable-expr-guard-omitted",
        source_path="matview/planner.py",
        original="            self._enforce_pg_no_stable_or_session_dependent_exprs()",
        replacement="            pass",
        target_test=(
            "test_native_result_types.PostgresStableAndSessionDependentExprRefusalTests."
            "test_postgres_stable_and_session_dependent_exprs_refused_offline"
        ),
    ),
    Mutant(
        name="pg-timestamptz-to-date-cast-not-refused",
        source_path="matview/dialects/postgres.py",
        original='            if src_type == "TIMESTAMPTZ" and dst_type in ("DATE", "TIMESTAMP", "TIME", "TIMETZ"):',
        replacement='            if src_type == "TIMESTAMPTZ" and dst_type in ("TIMESTAMP", "TIME", "TIMETZ"):',
        target_test=(
            "test_native_result_types.PostgresStableAndSessionDependentExprRefusalTests."
            "test_postgres_stable_and_session_dependent_exprs_refused_offline"
        ),
    ),
    Mutant(
        name="pg-timestamptz-to-text-cast-not-refused",
        source_path="matview/dialects/postgres.py",
        original='            if dst_type == "STRING" and _pg_type_has_session_output(src_type, for_json=False):',
        replacement='            if False and dst_type == "STRING" and _pg_type_has_session_output(src_type, for_json=False):',
        target_test=(
            "test_native_result_types.PostgresStableAndSessionDependentExprRefusalTests."
            "test_postgres_stable_and_session_dependent_exprs_refused_offline"
        ),
    ),
    Mutant(
        name="pg-date-trunc-2arg-timestamptz-not-refused",
        source_path="matview/dialects/postgres.py",
        original='                if x_t == "TIMESTAMPTZ" and zone_arg is None:',
        replacement='                if False and x_t == "TIMESTAMPTZ" and zone_arg is None:',
        target_test=(
            "test_native_result_types.PostgresStableAndSessionDependentExprRefusalTests."
            "test_postgres_stable_and_session_dependent_exprs_refused_offline"
        ),
    ),
    Mutant(
        name="pg-mixed-tz-coercion-not-refused",
        source_path="matview/dialects/postgres.py",
        original='            if "TIMESTAMPTZ" in present and (present & {"TIMESTAMP", "DATE"}):',
        replacement='            if False and "TIMESTAMPTZ" in present and (present & {"TIMESTAMP", "DATE"}):',
        target_test=(
            "test_native_result_types.PostgresStableAndSessionDependentExprRefusalTests."
            "test_postgres_stable_and_session_dependent_exprs_refused_offline"
        ),
    ),
    Mutant(
        name="pg-array-cast-unwrap-omitted",
        source_path="matview/dialects/postgres.py",
        original='            while src_type.startswith("ARRAY:") and dst_type.startswith("ARRAY:"):',
        replacement='            while False and src_type.startswith("ARRAY:") and dst_type.startswith("ARRAY:"):',
        target_test=(
            "test_native_result_types.PostgresStableAndSessionDependentExprRefusalTests."
            "test_postgres_stable_and_session_dependent_exprs_refused_offline"
        ),
    ),
    Mutant(
        name="pg-date-trunc-on-date-not-refused",
        source_path="matview/dialects/postgres.py",
        original='                if x_t == "DATE":\n                    _refuse(\n                        node,\n                        "DATE_TRUNC on DATE implicitly casts DATE to TIMESTAMPTZ using session TimeZone",',
        replacement='                if False and x_t == "DATE":\n                    _refuse(\n                        node,\n                        "DATE_TRUNC on DATE implicitly casts DATE to TIMESTAMPTZ using session TimeZone",',
        target_test=(
            "test_native_result_types.PostgresStableAndSessionDependentExprRefusalTests."
            "test_postgres_stable_and_session_dependent_exprs_refused_offline"
        ),
    ),
    Mutant(
        name="pg-unaliased-fn-colname-disabled",
        source_path="matview/sql_frontend.py",
        original="                _pg_default_function_col_name(inner_node, expr)\n                if dialect == Dialect.POSTGRES and isinstance(inner_node, sqlglot_exp.Expr)\n                else None",
        replacement="                None",
        target_test=(
            "test_unrecognized_aggregates.OfflineRoutingTests."
            "test_pg_json_and_array_agg_types_aliases_windows_and_backfill"
        ),
    ),
    Mutant(
        name="pg-window-json-agg-falls-back-to-text",
        source_path="matview/dialects/base.py",
        original="            if self.dialect == Dialect.POSTGRES and isinstance(inner_node, sqlglot_exp.Expr):\n                return self._aggregate_call_storage_type(inner_node)",
        replacement="            if False and self.dialect == Dialect.POSTGRES and isinstance(inner_node, sqlglot_exp.Expr):\n                return self._aggregate_call_storage_type(inner_node)",
        target_test=(
            "test_unrecognized_aggregates.OfflineRoutingTests."
            "test_pg_json_and_array_agg_types_aliases_windows_and_backfill"
        ),
    ),
    Mutant(
        name="pg-array-length-and-to-string-type-omitted",
        source_path="matview/dialects/base.py",
        original='                if kind in ("ArraySize", "ArrayPosition"):\n                    return "INTEGER"\n                if kind == "ArrayToString":\n                    return "TEXT"',
        replacement='                if kind in ("ArraySize", "ArrayPosition", "ArrayToString"):\n                    return "DOUBLE PRECISION"',
        target_test=(
            "test_unrecognized_aggregates.OfflineRoutingTests."
            "test_pg_json_and_array_agg_types_aliases_windows_and_backfill"
        ),
    ),
    Mutant(
        name="pg-array-agg-unmodelled-compound-guesses-float",
        source_path="matview/dialects/base.py",
        original="                if has_array_agg_call:",
        replacement="                if False and has_array_agg_call:",
        target_test=(
            "test_unrecognized_aggregates.OfflineRoutingTests."
            "test_pg_json_and_array_agg_types_aliases_windows_and_backfill"
        ),
    ),
    Mutant(
        name="pg-array-agg-collation-dropped",
        source_path="matview/planner_exact_routing.py",
        original="            if first is not None and self._pg_type_supports_collation(arr_t):",
        replacement="            if False and first is not None and self._pg_type_supports_collation(arr_t):",
        target_test=(
            "test_unrecognized_aggregates.OfflineRoutingTests."
            "test_pg_json_and_array_agg_types_aliases_windows_and_backfill"
        ),
    ),
    Mutant(
        name="pg-json-offset-backfill-order-by-uncast",
        source_path="matview/dialects/base.py",
        original='        if base in (\n            "JSON",\n            "XML",\n            "POINT",',
        replacement='        if False and base in (\n            "JSON",\n            "XML",\n            "POINT",',
        target_test=(
            "test_unrecognized_aggregates.OfflineRoutingTests."
            "test_pg_json_and_array_agg_types_aliases_windows_and_backfill"
        ),
    ),
    Mutant(
        name="mariadb-nullable-unique-skips-before-count",
        source_path="matview/dialects/emitters.py",
        original="            if not mysql_prelock and not bu_count_stmt:\n                return [trig_ins, trig_del, trig_upd], t_names, []",
        replacement="            if not mysql_prelock:\n                return [trig_ins, trig_del, trig_upd], t_names, []",
        target_test=(
            "test_p1_engine_codegen.TestMariaDBUpdateIgnoreGuard."
            "test_mariadb_update_ignore_guard_codegen_shapes"
        ),
    ),
    Mutant(
        name="mariadb-nullable-unique-applies-null-unconditionally",
        source_path="matview/dialects/emitters.py",
        original="                            else_expr = f\"(({new_all_have_null}) OR {after_count_lt})\"",
        replacement="                            else_expr = \"TRUE\"",
        target_test=(
            "test_p1_engine_codegen.TestMariaDBUpdateIgnoreGuard."
            "test_mariadb_update_ignore_guard_codegen_shapes"
        ),
    ),
    Mutant(
        name="mariadb-second-nullable-unique-ignored",
        source_path="matview/dialects/emitters.py",
        original="                        for uq in nullable_uniques:",
        replacement="                        for uq in nullable_uniques[:1]:",
        target_test=(
            "test_p1_engine_codegen.TestMariaDBUpdateIgnoreGuard."
            "test_mariadb_update_ignore_guard_codegen_shapes"
        ),
    ),
    Mutant(
        name="window-tie-dependent-funcs-not-routed",
        source_path="matview/planner_exact_routing.py",
        original="                if not (is_tie_dep_win_fn or has_rows_frame or is_order_sensitive_win_agg):",
        replacement="                if not (has_rows_frame or is_order_sensitive_win_agg):",
        target_test=(
            "test_unrecognized_aggregates.OfflineRoutingTests."
            "test_window_aggregates_need_a_total_window_order"
        ),
    ),
    Mutant(
        name="window-rows-frame-ties-not-routed",
        source_path="matview/planner_exact_routing.py",
        original="                    has_rows_frame = not is_whole_part",
        replacement="                    has_rows_frame = False",
        target_test=(
            "test_unrecognized_aggregates.OfflineRoutingTests."
            "test_window_aggregates_need_a_total_window_order"
        ),
    ),
    Mutant(
        name="window-partition-pk-omitted-from-total-order",
        source_path="matview/planner_exact_routing.py",
        original="                total_keys = [*part_keys, *order_keys]",
        replacement="                total_keys = list(order_keys)",
        target_test=(
            "test_unrecognized_aggregates.OfflineRoutingTests."
            "test_window_aggregates_need_a_total_window_order"
        ),
    ),
    Mutant(
        name="window-pg-catalog-unwrap-omitted",
        source_path="matview/planner_exact_routing.py",
        original="                    unwrapped_pg = _unwrap_pg_catalog_agg_node(func, self.dialect)",
        replacement="                    unwrapped_pg = None",
        target_test=(
            "test_unrecognized_aggregates.OfflineRoutingTests."
            "test_window_aggregates_need_a_total_window_order"
        ),
    ),
    Mutant(
        name="window-ineligible-partition-hijacks-fallback",
        source_path="matview/planner_exact_routing.py",
        original="        if not self.view.has_window_func or self._extract_window_partition_keys() is None:",
        replacement="        if not self.view.has_window_func:",
        target_test=(
            "test_unrecognized_aggregates.OfflineRoutingTests."
            "test_window_aggregates_need_a_total_window_order"
        ),
    ),
    Mutant(
        name="mariadb-keyless-fk-guard-omitted",
        source_path="matview/dialects/emitters.py",
        original="                elif nullable_uniques or has_nonkey_skip:",
        replacement="                elif nullable_uniques:",
        target_test=(
            "test_p1_engine_codegen.TestMariaDBUpdateIgnoreGuard."
            "test_mariadb_update_ignore_guard_codegen_shapes"
        ),
    ),
    Mutant(
        name="mysql-pk-range-batch-omits-repeatable-read",
        source_path="matview/manager.py",
        original='                self._rollback()\n                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ;")\n                cur.execute("START TRANSACTION;")',
        replacement='                cur.execute("START TRANSACTION;")',
        target_test=(
            "test_concurrent_backfill.TestMySqlChunkedBackfillConcurrency."
            "test_mysql_pk_range_batch_sets_repeatable_read_and_fails_closed_on_for_update_error"
        ),
    ),
    Mutant(
        name="mysql-pk-range-batch-swallows-for-update-error",
        source_path="matview/manager.py",
        original='                self._execute_param(\n                    cur,\n                    bound_sql(\n                        f"SELECT {pk_col} FROM {base_t} WHERE {pk_col} > ", Slot.NEXT, f" AND {pk_col} <= ", Slot.NEXT, " FOR UPDATE"\n                    ),\n                    (cursor_pk, upper_pk),\n                )\n                cur.fetchall()',
        replacement='                try:\n                    self._execute_param(\n                        cur,\n                        bound_sql(\n                            f"SELECT {pk_col} FROM {base_t} WHERE {pk_col} > ", Slot.NEXT, f" AND {pk_col} <= ", Slot.NEXT, " FOR UPDATE"\n                        ),\n                        (cursor_pk, upper_pk),\n                    )\n                    cur.fetchall()\n                except Exception as exc:\n                    if self._is_transient_lock_error(exc):\n                        raise',
        target_test=(
            "test_concurrent_backfill.TestMySqlChunkedBackfillConcurrency."
            "test_mysql_pk_range_batch_sets_repeatable_read_and_fails_closed_on_for_update_error"
        ),
    ),
    Mutant(
        name="mysql-pk-range-batch-omits-1020-retry",
        source_path="matview/manager.py",
        original="                                or self._is_snapshot_row_changed_error(exc)",
        replacement="                                or False",
        target_test=(
            "test_concurrent_backfill.TestMySqlChunkedBackfillConcurrency."
            "test_mysql_pk_range_batch_retries_1020_on_chunk_but_fails_closed_on_catalog_takeover"
        ),
    ),
    Mutant(
        name="mysql-single-shot-claim-drops-tx-on-retry",
        source_path="matview/manager.py",
        original="                if on_retry_begin is not None:\n                    on_retry_begin()",
        replacement="                if False and on_retry_begin is not None:\n                    on_retry_begin()",
        target_test=(
            "test_concurrent_backfill.TestMySqlChunkedBackfillConcurrency."
            "test_mysql_pk_range_batch_sets_repeatable_read_and_fails_closed_on_for_update_error"
        ),
    ),
    Mutant(
        name="sqlite-fk-cascade-join-routing-omitted",
        source_path="matview/planner.py",
        original=(
            "        if self._sqlite_fk_cascade_join_reason(strategy, mode) and not self._sqlite_fk_cascade_rebuild_supported(\n"
            "            strategy, mode\n"
            "        ):\n"
        ),
        replacement="        if False:\n",
        target_test=(
            "test_p1_engine_codegen.TestSqliteFkCascadeJoinExactness."
            "test_sqlite_fk_cascade_targets_and_routing_contracts"
        ),
    ),
    Mutant(
        # The cascade parent's AFTER DELETE trigger applies the algebraic join
        # delta (computed against the already-cascaded children) instead of
        # rebuilding.
        name="sqlite-fk-cascade-parent-delete-rebuild-omitted",
        source_path="matview/dialects/emitters.py",
        original="                    when_clause=where_old,\n                    body=rebuild_body,",
        replacement="                    when_clause=where_old,\n                    body=\"\\n    \".join(del_stmts),",
        target_test=(
            "test_p1_engine_codegen.TestSqliteFkCascadeJoinExactness."
            "test_sqlite_fk_cascade_hybrid_randomized_differential"
        ),
    ),
    Mutant(
        # Same for the cascade parent's AFTER UPDATE trigger.
        name="sqlite-fk-cascade-parent-update-rebuild-omitted",
        source_path="matview/dialects/emitters.py",
        original="                    when_clause=changed_guard,\n                    body=rebuild_body,",
        replacement=(
            "                    when_clause=changed_guard,\n"
            "                    body=\"\\n    \".join([*upd_old_stmts, *upd_new_stmts, *cleanup_stmts]),"
        ),
        target_test=(
            "test_p1_engine_codegen.TestSqliteFkCascadeJoinExactness."
            "test_sqlite_fk_cascade_hybrid_randomized_differential"
        ),
    ),
    Mutant(
        name="sqlite-fk-cascade-transitive-hops-omitted",
        source_path="matview/planner.py",
        original="                            queue.append((nxt_low, nxt_ev, nxt_path))",
        replacement="                            pass",
        target_test=(
            "test_p1_engine_codegen.TestSqliteFkCascadeJoinExactness."
            "test_sqlite_fk_cascade_targets_and_routing_contracts"
        ),
    ),
    Mutant(
        # Every cascading action fires on both parent events: an ON DELETE-only
        # parent also rebuilds on UPDATE (exact but needlessly O(view)).
        name="sqlite-fk-cascade-event-filter-ignored",
        source_path="matview/planner.py",
        original="                elif fired[0] == event:\n",
        replacement="                elif True:\n",
        target_test=(
            "test_p1_engine_codegen.TestSqliteFkCascadeJoinExactness."
            "test_sqlite_fk_cascade_targets_and_routing_contracts"
        ),
    ),
    Mutant(
        # Only UPDATE events propagate: an ON DELETE-only parent does not
        # rebuild on DELETE and keeps the algebraic delete delta.
        name="sqlite-fk-cascade-delete-only-parent-not-rebuilt",
        source_path="matview/planner.py",
        original="                elif fired[0] == event:\n",
        replacement="                elif fired[0] == event == \"UPDATE\":\n",
        target_test=(
            "test_p1_engine_codegen.TestSqliteFkCascadeJoinExactness."
            "test_sqlite_fk_cascade_event_aware_rebuild_randomized_differential"
        ),
    ),
    Mutant(
        # ON DELETE SET NULL treated as deleting the child rows: a parent
        # DELETE no longer follows the child's ON UPDATE CASCADE onward.
        name="sqlite-fk-cascade-set-null-child-event-wrong",
        source_path="matview/planner.py",
        original='    "ON DELETE SET NULL": ("DELETE", "UPDATE"),\n',
        replacement='    "ON DELETE SET NULL": ("DELETE", "DELETE"),\n',
        target_test=(
            "test_p1_engine_codegen.TestSqliteFkCascadeJoinExactness."
            "test_sqlite_fk_cascade_event_aware_rebuild_randomized_differential"
        ),
    ),
    Mutant(
        # The drift signature ignores cascading FK edges on tables off the view.
        name="sqlite-fk-cascade-drift-closure-omitted",
        source_path="matview/manager.py",
        original="            for ts in self._fk_cascade_closure(low_map, ref_low):\n",
        replacement="            for ts in ():\n",
        target_test=(
            "test_p1_engine_codegen.TestSqliteFkCascadeJoinExactness."
            "test_sqlite_fk_cascade_intermediate_table_edge_change_is_drift"
        ),
    ),
    Mutant(
        # Quoted identifiers / literals spelling DEFERRABLE or ON CONFLICT
        # words are stripped like the clauses themselves.
        name="sqlite-ddl-constraint-clause-strip-ignores-quoting",
        source_path="matview/sql_frontend.py",
        original="    return src.upper() if src == tok.text and src.replace(\"_\", \"\").isalnum() else \"\"\n",
        replacement="    return tok.text.upper()\n",
        target_test=(
            "test_p1_engine_codegen.TestSqliteFkCascadeJoinExactness."
            "test_sqlite_constraint_clause_stripping_is_token_based"
        ),
    ),
    Mutant(
        name="sqlite-fk-cascade-targets-not-extracted",
        source_path="matview/sql_frontend.py",
        original="                    if ref_target_low:\n                        fk_edges_map.setdefault(ref_target_low, set()).add(opt_s)",
        replacement="                    pass",
        target_test=(
            "test_p1_engine_codegen.TestSqliteFkCascadeJoinExactness."
            "test_sqlite_fk_cascade_targets_and_routing_contracts"
        ),
    ),
    Mutant(
        name="sqlite-pragma-fk-edges-not-extracted",
        source_path="matview/connectivity.py",
        original="            fk_edges = tuple(sorted((t, tuple(sorted(acts))) for t, acts in fk_edges_map.items()))\n            return fk_list, fk_edges, bool(fk_rows)",
        replacement="            return fk_list, (), bool(fk_rows)",
        target_test=(
            "test_p1_engine_codegen.TestSqliteFkCascadeJoinExactness."
            "test_sqlite_pragma_and_sqlalchemy_fk_edge_introspection"
        ),
    ),
    Mutant(
        name="mariadb-partitioned-guard-omitted",
        source_path="matview/dialects/emitters.py",
        original='            or getattr(t_schema, "is_partitioned", False)',
        replacement="            or False",
        target_test=(
            "test_p1_engine_codegen.TestMariaDBUpdateIgnoreGuard."
            "test_mariadb_update_ignore_guard_codegen_shapes"
        ),
    ),
    Mutant(
        name="mariadb-nullable-unique-nonkey-skip-shortcircuit-not-disabled",
        source_path="matview/dialects/emitters.py",
        original="                        if not has_nonkey_skip:",
        replacement="                        if True:",
        target_test=(
            "test_p1_engine_codegen.TestMariaDBUpdateIgnoreGuard."
            "test_mariadb_update_ignore_guard_codegen_shapes"
        ),
    ),
    Mutant(
        name="mariadb-timestamp-binary-cast-bug-reintroduced",
        source_path="matview/dialects/emitters.py",
        original='                if dt_head in ("TIMESTAMP", "DATETIME", "TIME", "DATE", "YEAR"):',
        replacement='                if dt_head in ("DATETIME", "TIME", "DATE", "YEAR"):',
        target_test=(
            "test_p1_engine_codegen.TestMariaDBUpdateIgnoreGuard."
            "test_mariadb_update_ignore_guard_codegen_shapes"
        ),
    ),
    Mutant(
        name="mysql-group-key-drops-mixed-signed-unsigned-rule",
        source_path="matview/dialects/base.py",
        original="                u = ua or ub\n                return (\"INT\", d, d if u else d + 1, u, 5)\n            if kind == \"IntDiv\":",
        replacement="                u = ua and ub\n                return (\"INT\", d, d if u else d + 1, u, 5)\n            if kind == \"IntDiv\":",
        target_test=(
            "test_native_result_types.MySQLPlannedResultTypeTests."
            "test_grouped_integer_arithmetic_follows_the_length_rule"
        ),
    ),
    Mutant(
        name="mysql-group-key-drops-null-arith-double",
        source_path="matview/dialects/base.py",
        original='                if a[0] in ("NULL", "DOUBLE") or b[0] in ("NULL", "DOUBLE"):\n                    return ("DOUBLE", 0, 0, False, 0)',
        replacement='                if a[0] == "DOUBLE" or b[0] == "DOUBLE":\n                    return ("DOUBLE", 0, 0, False, 0)',
        target_test=(
            "test_native_result_types.MySQLPlannedResultTypeTests."
            "test_grouped_integer_arithmetic_follows_the_length_rule"
        ),
    ),
    Mutant(
        name="mysql-generated-index-key-diagnostic-omitted",
        source_path="matview/planner.py",
        original="        strategy_diagnostics.extend(self._mysql_generated_index_key_diagnostics(raw_plan.strategy))",
        replacement="        pass",
        target_test=(
            "test_native_result_types.MySQLPlannedResultTypeTests."
            "test_mysql_generated_index_key_diagnostic_offline"
        ),
    ),
    Mutant(
        name="mysql-positive-literal-omits-sign-width",
        source_path="matview/dialects/base.py",
        original='                    return ("INT", d, d if is_u else d + 1, is_u, 5)',
        replacement='                    return ("INT", d, d, is_u, 5)',
        target_test=(
            "test_native_result_types.MySQLPlannedResultTypeTests."
            "test_grouped_integer_arithmetic_follows_the_length_rule"
        ),
    ),
    Mutant(
        name="mysql-inline-fulltext-index-not-filtered",
        source_path="matview/sql_frontend.py",
        original='            if ix_kind in ("FULLTEXT", "SPATIAL"):\n                continue',
        replacement='            if False and ix_kind in ("FULLTEXT", "SPATIAL"):\n                continue',
        target_test=(
            "test_native_result_types.MySQLPlannedResultTypeTests."
            "test_mysql_generated_index_key_diagnostic_offline"
        ),
    ),
    Mutant(
        name="mysql-join-delta-match-uses-eq-instead-of-nullsafe-eq",
        source_path="matview/maintenance/join.py",
        original='                "<=>"\n                if (self.dialect == Dialect.MYSQL and self.subdialect != EngineSubdialect.MARIADB)',
        replacement='                "="\n                if (self.dialect == Dialect.MYSQL and self.subdialect != EngineSubdialect.MARIADB)',
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_mysql_join_delta_match_uses_nullsafe_eq_only_on_mysql_proper"
        ),
    ),
    Mutant(
        name="mariadb-join-delta-match-uses-nullsafe-eq-causing-table-scan",
        source_path="matview/maintenance/join.py",
        original='                if (self.dialect == Dialect.MYSQL and self.subdialect != EngineSubdialect.MARIADB)',
        replacement='                if (self.dialect == Dialect.MYSQL)',
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_mysql_join_delta_match_uses_nullsafe_eq_only_on_mysql_proper"
        ),
    ),
    Mutant(
        name="mysql-join-direct-pk-match-uses-eq-instead-of-nullsafe-eq",
        source_path="matview/maintenance/join.py",
        original='                direct_pk_match_old = " AND ".join(\n                    f"{mv_table}.{self._q(c)} {delta_eq} ({one_row_map_old[self._q(c)]})"\n                    for c in pk_cols\n                )',
        replacement='                direct_pk_match_old = " AND ".join(\n                    f"{mv_table}.{self._q(c)} = ({one_row_map_old[self._q(c)]})"\n                    for c in pk_cols\n                )',
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_mysql_join_delta_match_uses_nullsafe_eq_only_on_mysql_proper"
        ),
    ),
    Mutant(
        name="sqlite-exact-stat-drops-round-to-even-tie-break",
        source_path="matview/dialects/sqlite.py",
        original='            f"AND (({sticky_cond}) OR (({q_final} >> 1) & 1) = 1) THEN 1 ELSE 0 END)) AS REAL)"',
        replacement='            f"AND ({sticky_cond}) THEN 1 ELSE 0 END)) AS REAL)"',
        target_test=(
            "test_oracle_adversarial_boundaries.SqliteStatisticsExactReferenceTests."
            "test_exact_rounding_decimals_extremes_ties_double_rounding_and_infinities"
        ),
    ),
    Mutant(
        name="sqlite-exact-stat-drops-subnormal-prescale",
        source_path="matview/dialects/sqlite.py",
        original='            f"CASE WHEN ABS(1.0 * {c}v) < 1e-280 THEN ABS(1.0 * {c}v) * {p64} ELSE ABS(1.0 * {c}v) END, "',
        replacement='            f"ABS(1.0 * {c}v), "',
        target_test=(
            "test_oracle_adversarial_boundaries.SqliteStatisticsExactReferenceTests."
            "test_exact_rounding_decimals_extremes_ties_double_rounding_and_infinities"
        ),
    ),
    Mutant(
        name="sqlite-exact-stat-ladder-start-too-short",
        source_path="matview/dialects/sqlite.py",
        original='                f"WHEN {av} >= 1.0 / {p64} AND {av} < {p64} THEN {r64} "',
        replacement='                f"WHEN {av} >= 1.0 / {p64} AND {av} < {p64} THEN {r16} "',
        target_test=(
            "test_oracle_adversarial_boundaries.SqliteStatisticsExactReferenceTests."
            "test_exact_rounding_decimals_extremes_ties_double_rounding_and_infinities"
        ),
    ),
    Mutant(
        name="sqlite-stat-probe-ignores-two-pass-input",
        source_path="matview/engines.py",
        original="                two_pass[0],",
        replacement="                expected_two_pass,",
        target_test=(
            "test_p1_engine_codegen.TestNonstandardSqliteStatisticsRefusal."
            "test_probe_flags_the_textbook_two_pass_evaluation"
        ),
    ),
    Mutant(
        name="sqlite-exact-stat-drops-stddev-isqrt-remainder-sticky",
        source_path="matview/dialects/sqlite.py",
        original='            sticky_cond = f"{c}r > 0 OR {c}di = 1"',
        replacement='            sticky_cond = f"{c}di = 1"',
        target_test=(
            "test_oracle_adversarial_boundaries.SqliteStatisticsExactReferenceTests."
            "test_exact_rounding_decimals_extremes_ties_double_rounding_and_infinities"
        ),
    ),
    Mutant(
        name="sqlite-exact-stat-single-row-insert-ignores-infinity",
        source_path="matview/maintenance/single.py",
        original='                        f"OR (typeof({val_e}) <> \'integer\' AND ((1.0 * ({val_e})) - (1.0 * ({val_e}))) IS NULL) "',
        replacement='                        f""',
        target_test=(
            "test_oracle_adversarial_boundaries.SqliteStatisticsExactReferenceTests."
            "test_exact_rounding_decimals_extremes_ties_double_rounding_and_infinities"
        ),
    ),
    Mutant(
        name="sqlite-exact-stat-subnormal-var-floor-too-low",
        source_path="matview/dialects/sqlite.py",
        original="            floor_stop = -1075",
        replacement="            floor_stop = -1076",
        target_test=(
            "test_oracle_adversarial_boundaries.SqliteStatisticsExactReferenceTests."
            "test_exact_rounding_decimals_extremes_ties_double_rounding_and_infinities"
        ),
    ),
    Mutant(
        name="sqlite-exact-stat-drops-constant-expr-fast-path",
        source_path="matview/dialects/sqlite.py",
        original=(
            '        const_group_when = (\n'
            '            f"WHEN MIN(({val_expr}) COLLATE BINARY) = MAX(({val_expr}) COLLATE BINARY) "\n'
            '            f"AND MIN(CASE WHEN ({val_expr}) IS NOT NULL THEN typeof({val_expr}) END) = "\n'
            '            f"MAX(CASE WHEN ({val_expr}) IS NOT NULL THEN typeof({val_expr}) END) "\n'
            '            f"THEN 0.0 "\n'
            '        )'
        ),
        replacement='        const_group_when = ""',
        target_test=(
            "test_oracle_adversarial_boundaries.SqliteStatisticsExactReferenceTests."
            "test_exact_rounding_decimals_extremes_ties_double_rounding_and_infinities"
        ),
    ),
    Mutant(
        name="sqlite-exact-stat-chunk-merge-reads-unprocessed-rows",
        source_path="matview/maintenance/single.py",
        original='                        rows_filter=sqlite_chunk_filter,',
        replacement='                        rows_filter=None,',
        target_test=(
            "test_oracle_adversarial_boundaries.SqliteStatisticsExactReferenceTests."
            "test_chunked_backfill_concurrent_delete_does_not_corrupt_sqlite_statistics"
        ),
    ),
    Mutant(
        name="join-group-col-alias-ignores-qualifier",
        source_path="matview/dialects/base.py",
        original="        if len(self.view.joins) <= 1 and self._is_simple_col_ref(g_expr):",
        replacement="        if self._is_simple_col_ref(g_expr):",
        target_test=(
            "test_p1_engine_codegen.TestSqliteJoinGroupKeys."
            "test_join_group_keys_with_same_column_name_on_two_tables"
        ),
    ),
    Mutant(
        name="sqlite-join-spelling-refresh-left-collate-precedence",
        source_path="matview/maintenance/join.py",
        original='f"(({e}) COLLATE BINARY) IS (({mv_table}.{qc}) COLLATE BINARY)"',
        replacement='f"({e}) IS {mv_table}.{qc} COLLATE BINARY"',
        target_test=(
            "test_p1_engine_codegen.TestSqliteJoinGroupKeys."
            "test_join_nocase_group_key_spelling_follows_parent_update"
        ),
    ),
    Mutant(
        name="sqlite-single-spelling-refresh-left-collate-precedence",
        source_path="matview/maintenance/single.py",
        original='                f"(({e}) COLLATE BINARY) IS (({mv_table}.{qc}) COLLATE BINARY)" for qc, e in zip(q_cols, sel_es)',
        replacement='                f"({e}) IS {mv_table}.{qc} COLLATE BINARY" for qc, e in zip(q_cols, sel_es)',
        target_test=(
            "test_p1_engine_codegen.TestSqliteJoinGroupKeys."
            "test_join_nocase_group_key_spelling_follows_parent_update"
        ),
    ),
    Mutant(
        name="sqlite-join-groupby-only-collate-skips-spelling-refresh",
        source_path="matview/maintenance/join.py",
        original="                self._spelled_group_aliases(grp_exprs)\n",
        replacement="                set()\n",
        target_test=(
            "test_p1_engine_codegen.TestSqliteJoinGroupKeys."
            "test_join_nocase_group_key_spelling_follows_parent_update"
        ),
    ),
    Mutant(
        name="sqlite-single-groupby-only-collate-skips-spelling-refresh",
        source_path="matview/maintenance/single.py",
        original="spelled_grp_aliases = self._spelled_group_aliases(self._effective_group_by_exprs)",
        replacement="spelled_grp_aliases = set()",
        target_test=(
            "test_p1_engine_codegen.TestSqliteJoinGroupKeys."
            "test_join_nocase_group_key_spelling_follows_parent_update"
        ),
    ),
    Mutant(
        name="mysql-join-recompute-drops-locking-read",
        source_path="matview/maintenance/join.py",
        original="            return f\"({_build_join_subquery(lambda r: r(self._sql_backfill_agg_expr(item)), locking_read=(self.dialect == Dialect.MYSQL))})\"",
        replacement="            return f\"({_build_join_subquery(lambda r: r(self._sql_backfill_agg_expr(item)), locking_read=False)})\"",
        target_test=(
            "test_avg_concurrent_maintenance.MySQLRecomputeLockingReadTests."
            "test_mysql_join_union_tier2_tier3_triggers_use_locking_reads"
        ),
    ),
    Mutant(
        name="mysql-union-all-recompute-drops-locking-read",
        source_path="matview/maintenance/single.py",
        original="        if getattr(self, \"_alg_mode\", None) == \"union_all_agg\":\n            inner_u = getattr(self, \"_union_all_inner_sql\", \"\")\n            if self.dialect == Dialect.MYSQL:\n                inner_u = self._mysql_apply_locking_read(inner_u)",
        replacement="        if getattr(self, \"_alg_mode\", None) == \"union_all_agg\":\n            inner_u = getattr(self, \"_union_all_inner_sql\", \"\")",
        target_test=(
            "test_avg_concurrent_maintenance.MySQLRecomputeLockingReadTests."
            "test_mysql_join_union_tier2_tier3_triggers_use_locking_reads"
        ),
    ),
    Mutant(
        name="mysql-apply-locking-read-noop",
        source_path="matview/dialects/base.py",
        original="        if self.dialect != Dialect.MYSQL or not sql or not sql.strip():\n            return sql",
        replacement="        return sql",
        target_test=(
            "test_avg_concurrent_maintenance.MySQLRecomputeLockingReadTests."
            "test_mysql_apply_locking_read_rewriter_edge_cases"
        ),
    ),
    Mutant(
        name="mysql-tier2-exists-predicate-drops-locking-read",
        source_path="matview/maintenance/tier2.py",
        original="        if pred_mv_new:\n            pred_mv_new = self._mysql_apply_locking_read(pred_mv_new)",
        replacement="        if False and pred_mv_new:\n            pred_mv_new = self._mysql_apply_locking_read(pred_mv_new)",
        target_test=(
            "test_avg_concurrent_maintenance.MySQLRecomputeLockingReadTests."
            "test_mysql_join_union_tier2_tier3_triggers_use_locking_reads"
        ),
    ),
    Mutant(
        name="mysql-definition-digest-ignores-dialect",
        source_path="matview/manager.py",
        original='    norm = re.sub(\n        r"\\s+", " ", _strip_sql_comments(select_sql or "", dialect=dialect)\n    ).strip().rstrip(";").strip()',
        replacement='    norm = re.sub(\n        r"\\s+", " ", _strip_sql_comments(select_sql or "")\n    ).strip().rstrip(";").strip()',
        target_test=(
            "test_generated_code_environment.TestMysqlExecutableCommentsOffline."
            "test_mysql_backslash_escaped_string_digest_and_ddl_extraction"
        ),
    ),
    Mutant(
        name="mysql-extract-created-object-ignores-dialect",
        source_path="matview/sql_frontend.py",
        original="    toks = _tokenize_sql(stmt, read=_sqlglot_dialect(dialect))",
        replacement='    toks = _tokenize_sql(stmt, read="sqlite")',
        target_test=(
            "test_generated_code_environment.TestMysqlExecutableCommentsOffline."
            "test_mysql_backslash_escaped_string_digest_and_ddl_extraction"
        ),
    ),
    Mutant(
        name="mysql-tier3-refresh-drops-locking-read",
        source_path="matview/maintenance/tier3.py",
        original="        refresh_query = self._mysql_apply_locking_read(raw_query)",
        replacement="        refresh_query = raw_query",
        target_test=(
            "test_avg_concurrent_maintenance.MySQLRecomputeLockingReadTests."
            "test_mysql_join_union_tier2_tier3_triggers_use_locking_reads"
        ),
    ),
    Mutant(
        name="mysql-table-arm-lock-before-order-limit-tail",
        source_path="matview/dialects/base.py",
        original='                edits.append((tail_end, tail_end, 1, " LOCK IN SHARE MODE"))',
        replacement=(
            '                edits.append((toks[tbl_end_idx].end + 1, toks[tbl_end_idx].end + 1, 1, " LOCK IN SHARE MODE"))'
        ),
        target_test=(
            "test_avg_concurrent_maintenance.MySQLRecomputeLockingReadTests."
            "test_mysql_apply_locking_read_rewriter_edge_cases"
        ),
    ),
    Mutant(
        name="mysql-locking-read-skips-nested-scopes",
        source_path="matview/dialects/base.py",
        original='            else:\n                edits.append((end_pos, end_pos, 1, " LOCK IN SHARE MODE"))',
        replacement='            elif d == 0:\n                edits.append((end_pos, end_pos, 1, " LOCK IN SHARE MODE"))',
        target_test=(
            "test_avg_concurrent_maintenance.MySQLRecomputeLockingReadTests."
            "test_mysql_apply_locking_read_generated_shapes_have_one_lock_per_table_scope"
        ),
    ),
    Mutant(
        name="binary-string-key-carries-no-bytes",
        source_path="matview/key_collation.py",
        original="        return col if col is not None and mysql_column_is_binary_string(col) else None",
        replacement="        return None",
        target_test=(
            "test_group_key_collation.TestPlanOffline.test_binary_string_keys_fall_back_to_a_full_refresh"
        ),
    ),
    Mutant(
        name="pg-nondet-collation-drops-unique-nnd",
        source_path="matview/dialects/base.py",
        original="        return self._pg_group_keys_have_nondet_collation(grp_exprs)",
        replacement="        return False",
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_nondeterministic_collation_codegen_and_pg14_fallback"
        ),
    ),
    Mutant(
        name="pg-nondet-collation-pg14-no-fallback",
        source_path="matview/dialects/base.py",
        original="            if not self.engine_version.at_least((15, 0)):",
        replacement="            if False and not self.engine_version.at_least((15, 0)):",
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_nondeterministic_collation_codegen_and_pg14_fallback"
        ),
    ),
    Mutant(
        name="pg-nnd-key-match-not-index-usable",
        source_path="matview/dialects/base.py",
        original='        return f"(({lhs} = {rhs} OR ({lhs} IS NULL AND {rhs} IS NULL)) AND {lhs} IS NOT DISTINCT FROM {rhs})"',
        replacement='        return f"{lhs} IS NOT DISTINCT FROM {rhs}"',
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_nondeterministic_collation_codegen_and_pg14_fallback"
        ),
    ),
    Mutant(
        name="pg-var-rep-key-extras-grouped-per-spelling",
        source_path="matview/dialects/pg_statement.py",
        original="        if var_rep_keys and extra_of_alias:",
        replacement="        if False:",
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_nondeterministic_collation_codegen_and_pg14_fallback"
        ),
    ),
    Mutant(
        name="pg-var-rep-key-leaving-spelling-read-through-window",
        source_path="matview/dialects/pg_statement.py",
        original='                raw_of[f"__mv_p.__mv_k{i}"] = f"__mv_p.__mv_rk{i}"',
        replacement="                pass",
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_nondeterministic_collation_codegen_and_pg14_fallback"
        ),
    ),
    Mutant(
        name="pg-var-rep-key-extras-not-refreshed",
        source_path="matview/dialects/pg_statement.py",
        original="            key_rep = bool(rep_targets)",
        replacement="            key_rep = False",
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_nondeterministic_collation_codegen_and_pg14_fallback"
        ),
    ),
    Mutant(
        name="pg-nondet-collation-guard-omits-pg-collation-for",
        source_path="matview/dialects/pg_statement.py",
        original="            nondet_check_block = \"\"\n            if any(chk_coll for *_, chk_coll in probe_queries):",
        replacement="            nondet_check_block = \"\"\n            if False and any(chk_coll for *_, chk_coll in probe_queries):",
        target_test=(
            "test_p1_engine_codegen.TestNativeEngineCodegenExecution."
            "test_postgres_nondeterministic_collation_codegen_and_pg14_fallback"
        ),
    ),
    Mutant(
        name="mysql-db-qualified-columns-not-stripped",
        source_path="matview/compiler.py",
        original="        elif resolved_dialect == Dialect.MYSQL:\n            view_spec = strip_mysql_qualified_columns(view_spec)",
        replacement="        elif False and resolved_dialect == Dialect.MYSQL:\n            view_spec = strip_mysql_qualified_columns(view_spec)",
        target_test=(
            "test_generated_code_environment.TestMysqlDbQualifiedColumnsOffline."
            "test_codegen_and_refusals"
        ),
    ),
    Mutant(
        name="mysql-db-qualified-columns-drops-shadow-refusal",
        source_path="matview/name_binding.py",
        original="        _refuse_shadowed_mysql_qualified_columns(root)\n        raw = _strip_mysql_column_dbs(view.raw_select_sql)",
        replacement="        raw = _strip_mysql_column_dbs(view.raw_select_sql)",
        target_test=(
            "test_generated_code_environment.TestMysqlDbQualifiedColumnsOffline."
            "test_codegen_and_refusals"
        ),
    ),
    Mutant(
        name="pg-drop-function-splits-dotted-schema",
        source_path="matview/view_drop.py",
        original=(
            '                f"{_ident(schema).sql(dialect=\'postgres\')}."\n'
            '                f"{_ident(str(row[1])).sql(dialect=\'postgres\')}({row[2]})"'
        ),
        replacement=(
            '                f"{quote_sql_identifier(schema, Dialect.POSTGRES, force=True)}."\n'
            '                f"{quote_sql_identifier(str(row[1]), Dialect.POSTGRES, force=True)}({row[2]})"'
        ),
        target_test=(
            "test_drop_view.PostgresDottedSchemaDropOfflineTest."
            "test_plan_postgres_and_schema_catalog_preserve_dotted_identifiers"
        ),
    ),
    Mutant(
        name="pg-drop-function-unquoted-regprocedure",
        source_path="matview/view_drop.py",
        original='                "WHERE n.nspname = ", Slot.NEXT, " AND p.oid = pg_catalog.to_regprocedure("\n                "pg_catalog.quote_ident(", Slot.NEXT, ") || \'.\' || pg_catalog.quote_ident(", Slot.NEXT, ") || ", Slot.NEXT, ")"',
        replacement='                "WHERE n.nspname = ", Slot.NEXT, " AND p.oid = pg_catalog.to_regprocedure("\n                "", Slot.NEXT, " || \'.\' || ", Slot.NEXT, " || ", Slot.NEXT, ")"',
        target_test=(
            "test_drop_view.PostgresDottedSchemaDropOfflineTest."
            "test_plan_postgres_and_schema_catalog_preserve_dotted_identifiers"
        ),
    ),
    Mutant(
        name="pg-schema-catalog-splits-dotted-schema",
        source_path="matview/view_drop.py",
        original=(
            '        f"{_ident(schema).sql(dialect=\'postgres\')}."\n'
            '        f"{_ident(catalog_table).sql(dialect=\'postgres\')}"'
        ),
        replacement=(
            '        f"{quote_sql_identifier(schema, Dialect.POSTGRES, force=True)}."\n'
            '        f"{quote_sql_identifier(catalog_table, Dialect.POSTGRES, force=True)}"'
        ),
        target_test=(
            "test_drop_view.PostgresDottedSchemaDropOfflineTest."
            "test_plan_postgres_and_schema_catalog_preserve_dotted_identifiers"
        ),
    ),
    Mutant(
        name="pg-join-using-alias-not-refused",
        source_path="matview/sql_frontend.py",
        original="def _refuse_pg_join_using_alias(sql: str, dialect: Dialect) -> None:\n    \"\"\"Refuse PostgreSQL 14+ ``JOIN ... USING (...) AS <alias>`` clauses that",
        replacement="def _refuse_pg_join_using_alias(sql: str, dialect: Dialect) -> None:\n    return\n    \"\"\"Refuse PostgreSQL 14+ ``JOIN ... USING (...) AS <alias>`` clauses that",
        target_test=(
            "test_generated_code_environment.TestPgJoinUsingAliasRefusalOffline."
            "test_refuses_join_using_alias_and_allows_non_alias_shapes"
        ),
    ),
    Mutant(
        name="mysql-executable-comments-not-refused",
        source_path="matview/sql_frontend.py",
        original="        if dialect == Dialect.MYSQL:\n            _refuse_mysql_executable_comments(item)",
        replacement="        if False and dialect == Dialect.MYSQL:\n            _refuse_mysql_executable_comments(item)",
        target_test=(
            "test_generated_code_environment.TestMysqlExecutableCommentsOffline."
            "test_refuses_executable_comments_and_allows_non_executable"
        ),
    ),
    Mutant(
        name="mysql-executable-comments-ignores-mariadb-M-bang",
        source_path="matview/sql_frontend.py",
        original='                    or (sql[i + 2] == "M" and i + 3 < g_end and sql[i + 3] == "!")\n',
        replacement='                    or (False and sql[i + 2] == "M" and i + 3 < g_end and sql[i + 3] == "!")\n',
        target_test=(
            "test_generated_code_environment.TestMysqlExecutableCommentsOffline."
            "test_refuses_executable_comments_and_allows_non_executable"
        ),
    ),
    Mutant(
        name="pg-distinct-on-skips-on-clause-disabled",
        source_path="matview/sql_frontend.py",
        original="            if (\n                is_dist_tok\n                and p_start_i + 1 < len(fb_toks)\n                and fb_toks[p_start_i].token_type == SQLGlotTokenType.ON\n                and fb_toks[p_start_i + 1].token_type == SQLGlotTokenType.L_PAREN\n            ):",
        replacement="            if False and (\n                is_dist_tok\n                and p_start_i + 1 < len(fb_toks)\n                and fb_toks[p_start_i].token_type == SQLGlotTokenType.ON\n                and fb_toks[p_start_i + 1].token_type == SQLGlotTokenType.L_PAREN\n            ):",
        target_test=(
            "test_generated_code_environment.TestPgDistinctOnOffline."
            "test_distinct_on_parses_projections_and_routes_to_full_refresh"
        ),
    ),
    Mutant(
        name="pg-distinct-on-not-routed-to-full-refresh",
        source_path="matview/planner.py",
        original="        if self.view.has_distinct_on:\n            return MaintenanceStrategy.ATOMIC_QUERY_SYNC, \"single\"",
        replacement="        if False and self.view.has_distinct_on:\n            return MaintenanceStrategy.ATOMIC_QUERY_SYNC, \"single\"",
        target_test=(
            "test_generated_code_environment.TestPgDistinctOnOffline."
            "test_distinct_on_parses_projections_and_routes_to_full_refresh"
        ),
    ),
    Mutant(
        name="sqlite-scalar-minmax-parsed-as-aggregate",
        source_path="matview/sql_frontend.py",
        original="    if dialect == Dialect.SQLITE and fn_raw in (\"MIN\", \"MAX\") and len(arg_parts) >= 2:\n        return None",
        replacement="    if False and dialect == Dialect.SQLITE and fn_raw in (\"MIN\", \"MAX\") and len(arg_parts) >= 2:\n        return None",
        target_test=(
            "test_generated_code_environment.TestSqliteScalarMinMax."
            "test_multi_arg_scalar_min_max_live_sqlite_matches_view"
        ),
    ),
    Mutant(
        name="sqlite-compound-extract-treats-scalar-minmax-as-agg",
        source_path="matview/planner.py",
        original="                    if self.dialect == Dialect.SQLITE and fn_up in (\"MIN\", \"MAX\") and has_top_level_comma:",
        replacement="                    if False and self.dialect == Dialect.SQLITE and fn_up in (\"MIN\", \"MAX\") and has_top_level_comma:",
        target_test=(
            "test_generated_code_environment.TestSqliteScalarMinMax."
            "test_multi_arg_scalar_min_max_live_sqlite_matches_view"
        ),
    ),
    Mutant(
        name="pg-plain-view-outer-capture-check-skipped",
        source_path="matview/sql_frontend.py",
        original="        _refuse_shadowed_qualified_columns(root_ast, select_sql, pg_source_schemas)",
        replacement="        pass",
        target_test=(
            "test_generated_code_environment.TestPgPlainViewAliasCapture."
            "test_offline_refuses_outer_and_inner_plain_view_capture_allows_aliased_remedy"
        ),
    ),
    Mutant(
        name="pg-plain-view-inner-capture-check-skipped",
        source_path="matview/sql_frontend.py",
        original="            _refuse_shadowed_qualified_columns(body, cleaned, pg_source_schemas)",
        replacement="            pass",
        target_test=(
            "test_generated_code_environment.TestPgPlainViewAliasCapture."
            "test_offline_refuses_outer_and_inner_plain_view_capture_allows_aliased_remedy"
        ),
    ),
    Mutant(
        name="mysql-values-fn-kept-incremental",
        source_path="matview/planner_exact_routing.py",
        original="        values_calls = self._mysql_values_calls()\n        if values_calls:",
        replacement="        values_calls = self._mysql_values_calls()\n        if False and values_calls:",
        target_test=(
            "test_generated_code_environment.TestMysqlValuesFunctionFullRefresh."
            "test_offline_announces_full_refresh_only_for_the_function_call"
        ),
    ),
    Mutant(
        name="mariadb-value-fn-not-detected",
        source_path="matview/planner_exact_routing.py",
        original="        names = {\"VALUES\", \"VALUE\"} if self.subdialect == EngineSubdialect.MARIADB else {\"VALUES\"}",
        replacement="        names = {\"VALUES\"}",
        target_test=(
            "test_generated_code_environment.TestMysqlValuesFunctionFullRefresh."
            "test_offline_announces_full_refresh_only_for_the_function_call"
        ),
    ),
    Mutant(
        name="mysql-drop-ignores-partial-revokes",
        source_path="matview/view_drop.py",
        original="    return privs - revoked",
        replacement="    return privs",
        target_test=(
            "test_drop_view.MySQLDropDependencyOfflineTests."
            "test_dependents_mysql_refuses_missing_global_privileges_offline"
        ),
    ),
    Mutant(
        name="engine-read-column-of-a-join-not-watched",
        source_path="matview/dialects/base.py",
        original="        found = [c for c in ts.columns if read is not None and c.lower() in read]",
        replacement="        found = [c for c in ts.columns if read is not None and c.lower() in read][1:]",
        target_test=(
            "test_engine_dependencies.EngineDependencyTests."
            "test_using_and_natural_join_columns_are_watched"
        ),
    ),
    Mutant(
        name="reader-view-reads-not-recognised",
        source_path="matview/manager.py",
        original="    if not plan.reader_view_ddl:\n        return set()",
        replacement="    if True:\n        return set()",
        target_test=(
            "test_engine_dependencies.EngineDependencyTests."
            "test_a_table_read_only_when_the_view_is_queried_needs_no_trigger"
        ),
    ),
    Mutant(
        name="trigger-relations-postcondition-skipped",
        source_path="matview/manager.py",
        original="            if missing := expected - installed:",
        replacement="            if missing := set():",
        target_test=(
            "test_engine_dependencies.EngineDependencyTests."
            "test_installed_triggers_must_equal_the_engine_dependencies"
        ),
    ),
    Mutant(
        name="text-deps-table-function-taken-for-a-relation",
        source_path="matview/binding/_text_deps.py",
        original="    return isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier)",
        replacement="    return isinstance(source, exp.Table)",
        target_test=(
            "test_engine_dependencies.EngineDependencyTests."
            "test_text_reading_does_not_take_a_table_function_for_a_relation"
        ),
    ),
    Mutant(
        name="sqlite-private-database-opened-with-another-library",
        source_path="matview/binding/_common.py",
        original="    if package is not None:\n        return _sqlite_private_connector(package)",
        replacement="    if package is not None:\n        return None",
        target_test="test_binding.SQLiteDriverLibraryTests.test_private_database_is_opened_with_the_callers_driver",
    ),
    Mutant(
        name="sqlite-private-database-accepted-whatever-it-holds",
        source_path="matview/binding/_sqlite.py",
        original="        if _main_objects(conn) != session.fresh_objects:",
        replacement="        if False:",
        target_test=(
            "test_binding.SQLiteDriverLibraryTests."
            "test_a_private_database_with_other_objects_than_a_fresh_one_is_refused"
        ),
    ),
    Mutant(
        name="sqlite-drivers-own-objects-replayed-into-the-private-database",
        source_path="matview/binding/_sqlite.py",
        original="            tuple(stmt for stmt in session.schema_ddl if stmt not in driver_owned)",
        replacement="            tuple(stmt for stmt in session.schema_ddl)",
        target_test=(
            "test_binding.SQLiteDriverLibraryTests."
            "test_objects_every_fresh_connection_of_the_driver_has_are_not_foreign"
        ),
    ),
    Mutant(
        name="trigger-catalog-read-passes-a-list-of-parameters",
        source_path="matview/binding/__init__.py",
        original="                        tuple(names + names))  # a tuple: libSQL rejects any other sequence",
        replacement="                        names + names)",
        target_test="test_binding.TupleOnlyParametersTests.test_catalog_reads_pass_tuples",
    ),
    Mutant(
        name="mysql-stored-function-declared-no-sql-trusted-to-read-no-table",
        source_path="matview/binding/_mysql.py",
        original="    return (_CAVEAT_FUNCTIONS,) if functions else ()",
        replacement="    return (_CAVEAT_FUNCTIONS,) if any(f.volatility != \"deterministic\" for f in functions) else ()",
        target_test=(
            "test_engine_dependencies.EngineDependencyTests."
            "test_every_stored_function_makes_the_relations_incomplete"
        ),
    ),
    Mutant(
        name="mariadb-qualified-stored-function-call-not-listed",
        source_path="matview/binding/_text_deps.py",
        original="            calls.add((tokens[i - 2].text if qualified else None, name.text))",
        replacement="            if not qualified:\n                calls.add((None, name.text))",
        target_test="test_engine_dependencies.EngineDependencyTests.test_text_reading_lists_the_quoted_calls",
    ),
    Mutant(
        name="mariadb-history-read-not-flagged",
        source_path="matview/binding/_text_deps.py",
        original="    return any(tok.token_type == TokenType.FOR and nxt.text.upper() == \"SYSTEM_TIME\" for tok, nxt in zip(tokens, tokens[1:]))",
        replacement="    return False",
        target_test="test_engine_dependencies.EngineDependencyTests.test_text_reading_flags_history_reads",
    ),
    Mutant(
        name="postgres-row-security-table-not-collected",
        source_path="matview/binding/_postgres.py",
        original="            if rls:\n                row_security.add(relation)",
        replacement="            if False:\n                row_security.add(relation)",
        target_test=(
            "test_binding.PostgresRowSecurityBindTests."
            "test_a_table_with_row_security_is_refused_with_the_statement_that_removes_it"
        ),
    ),
    Mutant(
        name="postgres-row-security-refusal-dropped",
        source_path="matview/binding/_postgres.py",
        original="    if deps.row_security:\n        return CannotBind(",
        replacement="    if False:\n        return CannotBind(",
        target_test=(
            "test_binding.PostgresRowSecurityBindTests."
            "test_a_table_with_row_security_is_refused_with_the_statement_that_removes_it"
        ),
    ),
    Mutant(
        name="postgres-row-security-table-always-collected",
        source_path="matview/binding/_postgres.py",
        original="            if rls:\n                row_security.add(relation)",
        replacement="            if True:\n                row_security.add(relation)",
        target_test="test_binding.PostgresRowSecurityBindTests.test_a_table_without_row_security_binds",
    ),
    Mutant(
        name="postgres-creatable-schema-check-dropped",
        source_path="matview/binding/_postgres.py",
        original='    refused = [s for s in needed if s in creators]',
        replacement='    refused: List[str] = []',
        target_test=(
            "test_binding.PostgresCodeSearchPathTests."
            "test_the_schema_the_objects_are_created_in_cannot_be_creatable_and_the_statements_name_the_cause"
        ),
    ),
    Mutant(
        name="postgres-public-create-grant-not-counted",
        source_path="matview/binding/_postgres.py",
        original='        if public or who:\n',
        replacement='        if who:\n',
        target_test=(
            "test_binding.PostgresCodeSearchPathTests."
            "test_the_schema_the_objects_are_created_in_cannot_be_creatable_and_the_statements_name_the_cause"
        ),
    ),
    Mutant(
        name="postgres-creatable-schema-kept-in-function-path",
        source_path="matview/binding/_postgres.py",
        original='    return tuple(s for s in effective if s not in creators)',
        replacement='    return tuple(effective)',
        target_test=(
            "test_binding.PostgresCodeSearchPathTests."
            "test_a_creatable_schema_nothing_needs_is_left_out"
        ),
    ),
    Mutant(
        name="postgres-named-objects-do-not-need-their-schema",
        source_path="matview/binding/_postgres.py",
        original='        if schema != "pg_catalog":\n            needed.setdefault(schema, []).append(',
        replacement='        if False:\n            needed.setdefault(schema, []).append(',
        target_test=(
            "test_binding.PostgresCodeSearchPathTests."
            "test_a_creatable_schema_that_holds_something_the_view_resolved_by_name_refuses_it"
        ),
    ),
    Mutant(
        name="postgres-named-object-off-the-path-needs-no-check",
        source_path="matview/binding/_postgres.py",
        original='        if schema != "pg_catalog":\n            needed.setdefault(schema, []).append(',
        replacement='        if schema in searched:\n            needed.setdefault(schema, []).append(',
        target_test=(
            "test_binding.PostgresCodeSearchPathTests."
            "test_a_schema_outside_the_path_that_holds_something_the_view_names_is_checked_too"
        ),
    ),
    Mutant(
        name="postgres-unpinned-function-body-needs-no-schema",
        source_path="matview/binding/_postgres.py",
        original='    for signature in deps.unpinned_functions:\n        for schema in searched:',
        replacement='    for signature in ():\n        for schema in searched:',
        target_test=(
            "test_binding.PostgresCodeSearchPathTests."
            "test_a_function_whose_body_uses_the_callers_path_is_refused_when_a_schema_would_be_left_out"
        ),
    ),
    Mutant(
        name="postgres-function-pinned-path-needs-no-trusted-schema",
        source_path="matview/binding/_postgres.py",
        original='    for what, setting in deps.pinned_paths:\n',
        replacement='    for what, setting in ():\n',
        target_test=(
            "test_binding.PostgresCodeSearchPathTests."
            "test_a_function_that_pins_a_path_with_a_creatable_schema_is_refused_whatever_the_sessions_path"
        ),
    ),
    Mutant(
        name="postgres-function-remedy-keeps-the-creatable-schema",
        source_path="matview/binding/_postgres.py",
        original='                [s for s in searched if s not in creators],\n',
        replacement='                list(searched),\n',
        target_test=(
            "test_binding.PostgresCodeSearchPathTests."
            "test_a_function_whose_body_uses_the_callers_path_is_refused_when_a_schema_would_be_left_out"
        ),
    ),
    Mutant(
        name="postgres-schema-owner-revoked-instead-of-replaced",
        source_path="matview/binding/_postgres.py",
        original='            elif c.owner:\n',
        replacement='            elif False:\n',
        target_test=(
            "test_binding.PostgresCodeSearchPathTests."
            "test_the_schema_the_objects_are_created_in_cannot_be_creatable_and_the_statements_name_the_cause"
        ),
    ),
    Mutant(
        name="postgres-function-path-without-pg-catalog-first",
        source_path="matview/name_binding.py",
        original='    return ", ".join([*([] if "pg_catalog" in schemas else ["pg_catalog"]), *quoted, "pg_temp"])',
        replacement='    return ", ".join([*quoted, "pg_temp"])',
        target_test=(
            "test_binding.PostgresCodeSearchPathTests."
            "test_generated_functions_record_the_path_and_an_offline_plan_the_applying_sessions"
        ),
    ),
    Mutant(
        name="postgres-functions-keep-the-applying-sessions-path",
        source_path="matview/dialects/pg_statement.py",
        original='        if not self.view.code_search_path:\n            return "SET search_path FROM CURRENT"',
        replacement='        if True:\n            return "SET search_path FROM CURRENT"',
        target_test=(
            "test_binding.PostgresCodeSearchPathTests."
            "test_generated_functions_record_the_path_and_an_offline_plan_the_applying_sessions"
        ),
    ),
    Mutant(
        name='sqlite-ungrouped-primary-key-group-determines-no-column',
        source_path='matview/aggregate_semantics.py',
        original='        if col.table in determined:\n            return True\n',
        replacement='        if False:\n            return True\n',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_supported_shapes_register_and_equal_the_live_view_through_dml',
    ),
    Mutant(
        name='sqlite-ungrouped-aggregate-arguments-count-as-bare',
        source_path='matview/aggregate_semantics.py',
        original='            if is_aggregate_call(node, extra_names, dialect) and not windowed(node) and binds_here(node):\n                return True\n',
        replacement='            if False:\n                return True\n',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_supported_shapes_register_and_equal_the_live_view_through_dml',
    ),
    Mutant(
        name='sqlite-ungrouped-group-key-expressions-count-as-bare',
        source_path='matview/aggregate_semantics.py',
        original='            if any(node == k for k in key_exprs):\n',
        replacement='            if any(node == k for k in key_exprs if not isinstance(k, exp.Column)):\n',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_supported_shapes_register_and_equal_the_live_view_through_dml',
    ),
    Mutant(
        name='sqlite-ungrouped-having-not-checked',
        source_path='matview/aggregate_semantics.py',
        original='    checked = ["expressions", "having"]',
        replacement='    checked = ["expressions"]',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_refusal_names_the_columns_the_reason_and_remedies_that_equal_the_live_view',
    ),
    Mutant(
        name='sqlite-ungrouped-refusal-offers-no-rewrite',
        source_path='matview/dialects/sqlite.py',
        original='            if view_sql is not None and self._sqlite_remedy_registers(view_sql):',
        replacement='            if view_sql is None:',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_refusal_names_the_columns_the_reason_and_remedies_that_equal_the_live_view',
    ),
    Mutant(
        name='sqlite-ungrouped-windowed-aggregate-counts-as-grouped-aggregate',
        source_path='matview/aggregate_semantics.py',
        original='is_aggregate_call(node, extra_names, dialect) and not windowed(node) and binds_here(node)',
        replacement='is_aggregate_call(node, extra_names, dialect) and binds_here(node)',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_refusal_names_the_columns_the_reason_and_remedies_that_equal_the_live_view',
    ),
    Mutant(
        name='sqlite-ungrouped-subquery-aggregate-always-covers-outer-column',
        source_path='matview/aggregate_semantics.py',
        original='        return inner is None or inner is scope or not any(c.table in inner.sources for c in call.find_all(exp.Column))',
        replacement='        return True',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_refusal_names_the_columns_the_reason_and_remedies_that_equal_the_live_view',
    ),
    Mutant(
        name='sqlite-ungrouped-collated-key-identifies-its-column',
        source_path='matview/aggregate_semantics.py',
        original='if isinstance(k, exp.Column) and not coarser}',
        replacement='if isinstance(k, exp.Column)}',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_refusal_names_the_columns_the_reason_and_remedies_that_equal_the_live_view',
    ),
    Mutant(
        name='sqlite-ungrouped-binary-collation-key-is-coarser',
        source_path='matview/aggregate_semantics.py',
        original='key.expression.name.upper() != "BINARY"',
        replacement='True',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_supported_shapes_register_and_equal_the_live_view_through_dml',
    ),
    Mutant(
        name='sqlite-ungrouped-join-on-primary-key-does-not-follow-the-key',
        source_path='matview/aggregate_semantics.py',
        original='mine not in key_columns and info is not None and info.rowid_alias == mine[1]',
        replacement='False and mine not in key_columns',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_supported_shapes_register_and_equal_the_live_view_through_dml',
    ),
    Mutant(
        name='sqlite-ungrouped-key-column-matched-by-name-only',
        source_path='matview/aggregate_semantics.py',
        original='all((alias, c) in key_columns for c in ident)',
        replacement='all(any(c == k[1] for k in key_columns) for c in ident)',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_refusal_names_the_columns_the_reason_and_remedies_that_equal_the_live_view',
    ),
    Mutant(
        name='sqlite-ungrouped-key-expression-matched-without-its-qualifier',
        source_path='matview/aggregate_semantics.py',
        original='            if any(node == k for k in key_exprs):\n',
        replacement="            if any(node.sql().split('.')[-1] == k.sql().split('.')[-1] for k in key_exprs):\n",
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_refusal_names_the_columns_the_reason_and_remedies_that_equal_the_live_view',
    ),
    Mutant(
        name='sqlite-ungrouped-correlated-column-binds-to-the-innermost-select',
        source_path='matview/aggregate_semantics.py',
        original='(col.table in sc.sources if col.table else',
        replacement='(True if col.table else',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_refusal_names_the_columns_the_reason_and_remedies_that_equal_the_live_view',
    ),
    Mutant(
        name='sqlite-ungrouped-grouped-derived-table-has-no-identity',
        source_path='matview/aggregate_semantics.py',
        original='    return BaseTableInfo(frozenset(n for n, _ in outputs), (tuple(n for n in names if n),))',
        replacement='    return None',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_supported_shapes_register_and_equal_the_live_view_through_dml',
    ),
    Mutant(
        name='sqlite-ungrouped-unique-not-null-index-is-no-identity',
        source_path='matview/dialects/sqlite.py',
        original='                for index in schema.indexes if index.unique and not index.where_clause',
        replacement='                for index in schema.indexes if False',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_supported_shapes_register_and_equal_the_live_view_through_dml',
    ),
    Mutant(
        name='sqlite-ungrouped-partial-unique-index-is-an-identity',
        source_path='matview/dialects/sqlite.py',
        original='                for index in schema.indexes if index.unique and not index.where_clause',
        replacement='                for index in schema.indexes if index.unique',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_refusal_names_the_columns_the_reason_and_remedies_that_equal_the_live_view',
    ),
    Mutant(
        name='sqlite-ungrouped-nullable-unique-index-is-an-identity',
        source_path='matview/dialects/sqlite.py',
        original='                    c in columns and (columns[c].not_null or columns[c].is_rowid_alias or (schema.without_rowid and c in pk))',
        replacement='                    c in columns',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_refusal_names_the_columns_the_reason_and_remedies_that_equal_the_live_view',
    ),
    Mutant(
        name='sqlite-ungrouped-remedy-is-offered-unverified',
        source_path='matview/dialects/sqlite.py',
        original='        except Exception:  # any failure means the rewrite is not a verified remedy\n            return False',
        replacement='        except Exception:  # any failure means the rewrite is not a verified remedy\n            return True',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_refusal_names_the_columns_the_reason_and_remedies_that_equal_the_live_view',
    ),
    Mutant(
        name='sqlite-ungrouped-without-rowid-unique-columns-are-not-null',
        source_path='matview/dialects/sqlite.py',
        original='(schema.without_rowid and c in pk)',
        replacement='schema.without_rowid',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_refusal_names_the_columns_the_reason_and_remedies_that_equal_the_live_view',
    ),
    Mutant(
        name='sqlite-ungrouped-left-join-does-not-propagate-the-identity',
        source_path='matview/aggregate_semantics.py',
        original='(joined is not None and other[0] in determined)',
        replacement='False',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_supported_shapes_register_and_equal_the_live_view_through_dml',
    ),
    Mutant(
        name='sqlite-ungrouped-inner-join-propagates-the-identity-of-a-determined-source',
        source_path='matview/aggregate_semantics.py',
        original='(joined is not None and other[0] in determined)',
        replacement='other[0] in determined',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_refusal_names_the_columns_the_reason_and_remedies_that_equal_the_live_view',
    ),
    Mutant(
        name='sqlite-ungrouped-using-key-is-not-a-key-of-both-tables',
        source_path='matview/aggregate_semantics.py',
        original='            if all(not j.side for j in select.args.get("joins") or ()):\n',
        replacement='            if False:\n',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_supported_shapes_register_and_equal_the_live_view_through_dml',
    ),
    Mutant(
        name='sqlite-ungrouped-main-schema-is-another-schema',
        source_path='matview/aggregate_semantics.py',
        original='node.args["db"].name.lower() == "main"',
        replacement='node.args["db"].name.lower() == "mainx"',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnNativeTests.test_supported_shapes_register_and_equal_the_live_view_through_dml',
    ),
    Mutant(
        name='sqlite-ungrouped-remedy-ignores-the-engines-nondeterministic-calls',
        source_path='matview/dialects/sqlite.py',
        original='        if self.raw_view.nondeterministic_calls:\n',
        replacement='        if False:\n',
        target_test='test_sqlite_ungrouped_columns.UngroupedColumnWithNondeterministicCallTests.test_no_remedy_is_offered_for_a_view_calling_a_nondeterministic_function',
    ),
    Mutant(
        name="sqlean-variance-accumulator-not-a-float-policy-function",
        source_path="matview/planner.py",
        original='"STATS_VAR", "STATS_VAR_POP", "STATS_VAR_SAMP", "STATS_STDDEV", "STATS_STDDEV_POP", "STATS_STDDEV_SAMP",',
        replacement='"STATS_VAR", "STATS_VAR_POP", "STATS_VAR_SAMP", "STATS_STDDEV", "STATS_STDDEV_POP",',
        target_test="test_sqlite_exact_float_aggregates.TestOpaqueFloatAccumulators.test_accumulators_are_refused_by_default_whatever_the_opt_out",
    ),
    Mutant(
        name="sqlean-accumulator-name-taken-for-a-scalar-of-that-name",
        source_path="matview/planner.py",
        original="        return not self.view.functions_classified or upper_name in {n.upper() for n in self._native_aggregate_names()}",
        replacement="        return True",
        target_test="test_sqlite_exact_float_aggregates.TestOpaqueFloatAccumulators.test_a_function_of_that_name_that_is_a_scalar_is_not_an_accumulator",
    ),
    Mutant(
        name="mysql-refusal-accepts-a-myisam-base-table-only-by-name",
        source_path="matview/manager.py",
        original='(r.storage_engine or "").lower() != "innodb"',
        replacement='(r.storage_engine or "").lower() == "memory"',
        target_test="test_mysql_refusal_rules.StorageEngineAndFunctionRefusals.test_every_other_engine_and_an_unreported_one_is_refused",
    ),
    Mutant(
        name="mysql-refusal-skips-not-deterministic-functions",
        source_path="matview/manager.py",
        original='f.volatility == "volatile"',
        replacement='f.volatility == "volatile-never"',
        target_test="test_mysql_refusal_rules.StorageEngineAndFunctionRefusals.test_a_not_deterministic_function_is_refused_and_a_deterministic_one_is_not",
    ),
    Mutant(
        name="mysql-date-format-name-specifiers-miss-abbreviations",
        source_path="matview/nondeterminism.py",
        original='_NAME_SPECIFIERS = frozenset("abAB")',
        replacement='_NAME_SPECIFIERS = frozenset("AB")',
        target_test="test_mysql_refusal_rules.SessionSettingClassification.test_calls_the_settings_reach",
    ),
    Mutant(
        name="mysql-dayname-is-taken-as-session-independent",
        source_path="matview/nondeterminism.py",
        original='    "DAYNAME", "TIMETOSTR", "TIME_TO_STR", "WEEK", "EXTRACT",\n})',
        replacement='    "TIMETOSTR", "TIME_TO_STR", "WEEK", "EXTRACT",\n})',
        target_test="test_mysql_refusal_rules.SessionSettingClassification.test_calls_the_settings_reach",
    ),
    Mutant(
        name="mysql-group-key-is-null-test-loses-parentheses",
        source_path="matview/dialects/base.py",
        original='return f"({expr})" if isinstance(node, (sqlglot_exp.Binary, sqlglot_exp.Unary, sqlglot_exp.Predicate)) else expr',
        replacement='return expr',
        target_test="test_mysql_refusal_rules.GeneratedCode.test_a_low_precedence_group_key_is_parenthesized_before_is_null",
    ),
    Mutant(
        name="mysql-big-result-hint-is-spliced-inside-the-select-keyword",
        source_path="matview/dialects/base.py",
        original="after_select = tok_sel.end + 1  # a token's ``end`` is its last character",
        replacement="after_select = tok_sel.end",
        target_test="test_mysql_refusal_rules.SqlBigResultHint.test_the_hint_is_spliced_after_the_whole_select_keyword",
    ),
    Mutant(
        name="mysql-values-function-reads-only-a-bare-identifier",
        source_path="matview/sql_frontend.py",
        original='sqlglot_exp.Anonymous(this="VALUES", expressions=[self._parse_column()])',
        replacement='sqlglot_exp.Anonymous(this="VALUES", expressions=[self._parse_id_var()])',
        target_test="test_generated_code_environment.TestMysqlValuesFunctionFullRefresh.test_the_call_reads_one_column_qualified_or_not",
    ),
    Mutant(
        name="mysql-group-key-index-covers-a-zero-width-column",
        source_path="matview/planner.py",
        original="auto_group_cols = [c for c in auto_group_cols if not self._mysql_zero_width_column(c)]",
        replacement="auto_group_cols = list(auto_group_cols)",
        target_test="test_mysql_refusal_rules.ZeroWidthGroupKey.test_a_zero_width_key_column_gets_no_index_and_a_wider_one_does",
    ),
    Mutant(
        name="mysql-zero-width-key-test-misses-binary-types",
        source_path="matview/planner.py",
        original='_MYSQL_ZERO_WIDTH_TYPE_WORDS = frozenset({("CHAR",), ("VARCHAR",), ("BINARY",), ("VARBINARY",)})',
        replacement='_MYSQL_ZERO_WIDTH_TYPE_WORDS = frozenset({("CHAR",), ("VARCHAR",)})',
        target_test="test_mysql_refusal_rules.ZeroWidthGroupKey.test_a_zero_width_key_column_gets_no_index_and_a_wider_one_does",
    ),
    Mutant(
        name="group-key-quotes-a-keyword-value-as-a-column",
        source_path="matview/dialects/base.py",
        original="not isinstance(node, (sqlglot_exp.Null, sqlglot_exp.Boolean, sqlglot_exp.Func)):",
        replacement="not isinstance(node, sqlglot_exp.Func):",
        target_test="test_p1_engine_codegen.TestKeywordValueGroupKeys.test_no_generated_statement_quotes_a_keyword_value_as_an_identifier",
    ),
    Mutant(
        name="mariadb-group-by-true-is-taken-as-a-constant",
        source_path="matview/planner.py",
        original="if toks[0].token_type == SQLGlotTokenType.TRUE and subdialect == EngineSubdialect.MARIADB:",
        replacement="if toks[0].token_type == SQLGlotTokenType.TRUE and subdialect == EngineSubdialect.MARIADB and False:",
        target_test="test_mysql_refusal_rules.GroupByTrue.test_mariadb_groups_by_the_first_select_item",
    ),
    Mutant(
        name="mariadb-having-refusal-reads-select-aliases-as-base-columns",
        source_path="matview/planner.py",
        original="        return root.transform(resolve)\n",
        replacement="        return root\n",
        target_test="test_mysql_refusal_rules.HavingOnSpellingVariantKey.test_mariadb_refuses_a_predicate_that_tells_spellings_apart_and_names_the_remedy",
    ),
    Mutant(
        name="having-key-reference-is-looked-up-inside-aggregates",
        source_path="matview/planner.py",
        original="if node.find_ancestor(sqlglot_exp.AggFunc, sqlglot_exp.Window, sqlglot_exp.Query) is not None:\n                return None",
        replacement="if node.find_ancestor(sqlglot_exp.Window, sqlglot_exp.Query) is not None:\n                return None",
        target_test="test_p1_engine_codegen.TestHavingOverStoredGroupKeys.test_the_reader_filter_names_only_columns_of_the_store",
    ),
    Mutant(
        name="having-key-reference-is-matched-case-sensitively",
        source_path="matview/planner.py",
        original="col.set(\"this\", sqlglot_exp.Identifier(this=col.name.lower(), quoted=False))",
        replacement="col.set(\"this\", sqlglot_exp.Identifier(this=col.name, quoted=False))",
        target_test="test_p1_engine_codegen.TestHavingOverStoredGroupKeys.test_the_reader_filter_names_only_columns_of_the_store",
    ),
    Mutant(
        name="mariadb-having-on-spelling-variant-key-is-not-refused",
        source_path="matview/planner.py",
        original="if self.subdialect != EngineSubdialect.MARIADB or not self.view.having_clause:",
        replacement="if True:",
        target_test="test_mysql_refusal_rules.HavingOnSpellingVariantKey.test_mariadb_refuses_a_predicate_that_tells_spellings_apart_and_names_the_remedy",
    ),
    Mutant(
        name="mariadb-having-refusal-covers-keys-spelled-alike",
        source_path="matview/planner.py",
        original="            if spelling_variant:\n                raise UnsupportedMaterializedViewError(\n                    f\"View '{self.logical_view_name}' reads the group key",
        replacement="            if True:\n                raise UnsupportedMaterializedViewError(\n                    f\"View '{self.logical_view_name}' reads the group key",
        target_test="test_mysql_refusal_rules.HavingOnSpellingVariantKey.test_mariadb_keeps_a_predicate_every_spelling_answers_alike",
    ),
    Mutant(
        name="mariadb-having-refusal-covers-collation-invariant-comparisons",
        source_path="matview/planner.py",
        original="            if _is_collation_invariant_key_use(node):\n                continue\n",
        replacement="",
        target_test="test_mysql_refusal_rules.HavingOnSpellingVariantKey.test_mariadb_keeps_a_predicate_every_spelling_answers_alike",
    ),
    Mutant(
        name="having-key-compared-with-any-operand-is-collation-invariant",
        source_path="matview/planner.py",
        original="        return isinstance(other, sqlglot_exp.Null) or (isinstance(other, sqlglot_exp.Literal) and other.is_string)",
        replacement="        return True",
        target_test="test_mysql_refusal_rules.HavingOnSpellingVariantKey.test_mariadb_refuses_a_predicate_that_tells_spellings_apart_and_names_the_remedy",
    ),
    Mutant(
        name="having-reads-a-group-key-from-its-source-column-name",
        source_path="matview/planner.py",
        original="else _extract_agg_calls_from_expr(self._having_over_stored_group_keys(v.having_clause))",
        replacement="else _extract_agg_calls_from_expr(v.having_clause)",
        target_test="test_p1_engine_codegen.TestHavingOverStoredGroupKeys.test_the_reader_filter_names_only_columns_of_the_store",
    ),
    Mutant(
        name="having-reads-group-keys-after-the-aggregates-became-store-columns",
        source_path="matview/planner.py",
        original="else _extract_agg_calls_from_expr(self._having_over_stored_group_keys(v.having_clause))",
        replacement="else (lambda r: (self._having_over_stored_group_keys(r[0]), r[1]))(_extract_agg_calls_from_expr(v.having_clause))",
        target_test="test_p1_engine_codegen.TestHavingOverStoredGroupKeys.test_an_aggregate_named_like_a_key_column_is_not_a_key_reference",
    ),
    Mutant(
        name="having-key-match-keeps-the-table-qualifier",
        source_path="matview/planner.py",
        original="                    if single_source:\n                        col.set(\"table\", None)\n",
        replacement="",
        target_test="test_p1_engine_codegen.TestHavingOverStoredGroupKeys.test_the_reader_filter_names_only_columns_of_the_store",
    ),
    Mutant(
        name='mysql-signature-ignores-a-columns-visibility',
        source_path='matview/manager.py',
        original='                    coll_sig += ":invisible" if c_def.invisible else ""\n',
        replacement='',
        target_test='test_mysql_refusal_rules.SchemaSignature.test_a_columns_visibility_is_part_of_it',
    ),
    Mutant(
        name='mysql-star-expands-invisible-columns',
        source_path='matview/logical_ir.py',
        original='return tuple(c for c in self.columns.values() if not c.invisible)',
        replacement='return tuple(self.columns.values())',
        target_test='test_mysql_refusal_rules.CatalogDescribedTables.test_star_leaves_out_invisible_columns_and_names_still_reach_them',
    ),
    Mutant(
        name='mysql-signature-ignores-a-columns-declared-collation',
        source_path='matview/manager.py',
        original='coll_sig = f":coll:{c_def.collation}" if c_def.collation else ""',
        replacement='coll_sig = ""',
        target_test='test_mysql_refusal_rules.SchemaSignature.test_a_columns_declared_collation_is_part_of_it',
    ),
    Mutant(
        name='mysql-triggers-do-not-pin-the-registering-sessions-settings',
        source_path='matview/planner.py',
        original='        return [\n            SessionPin(name, str(value), MYSQL_PINNED_SESSION_SETTINGS[name])\n            for name, value in self.view.session_pins\n            if name in readable\n        ]',
        replacement='        return []',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_each_after_trigger_sets_the_registered_values_and_restores_the_writers',
    ),
    Mutant(
        name='mysql-pinned-settings-are-not-given-back-after-the-statements',
        source_path='matview/dialects/templates.py',
        original='        IF NOT (__mv_pin_{{ loop.index }} <=> {{ pin.value }}) THEN SET SESSION {{ pin.name }} = __mv_pin_{{ loop.index }}; END IF;',
        replacement='',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_each_after_trigger_sets_the_registered_values_and_restores_the_writers',
    ),
    Mutant(
        name='mysql-pinned-settings-are-not-set-before-the-statements',
        source_path='matview/dialects/templates.py',
        original='        IF NOT (__mv_pin_{{ loop.index }} <=> {{ pin.value }}) THEN SET SESSION {{ pin.name }} = {{ pin.value }}; END IF;',
        replacement='',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_each_after_trigger_sets_the_registered_values_and_restores_the_writers',
    ),
    Mutant(
        name='mysql-recompile-binds-under-the-callers-settings',
        source_path='matview/manager.py',
        original='        if pins and isinstance(session, binding.RegistrationSession):\n',
        replacement='        if False and pins and isinstance(session, binding.RegistrationSession):\n',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_the_recompile_of_an_installed_view_binds_under_its_stored_settings',
    ),
    Mutant(
        name='mysql-aggregate-of-a-quotient-is-folded',
        source_path='matview/maintenance/single.py',
        original='        if self._aggregates_a_quotient(item):\n            return True\n',
        replacement='',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_the_aggregates_of_a_quotient_are_recomputed_by_the_engine_and_announced',
    ),
    Mutant(
        name='mysql-aggregate-of-a-quotient-is-not-announced',
        source_path='matview/planner_exact_routing.py',
        original='        if strategy == MaintenanceStrategy.ALGEBRAIC_DELTA and self._alg_mode == "single":\n            return self._quotient_aggregate_group_fallback()\n',
        replacement='',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_the_aggregates_of_a_quotient_are_recomputed_by_the_engine_and_announced',
    ),
    Mutant(
        name='mysql-minimum-of-a-quotient-is-folded',
        source_path='matview/maintenance/single.py',
        original='_QUOTIENT_READING_AGGREGATES = (AggFunc.SUM, AggFunc.AVG, AggFunc.MIN, AggFunc.MAX)',
        replacement='_QUOTIENT_READING_AGGREGATES = (AggFunc.SUM, AggFunc.AVG, AggFunc.MAX)',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_the_aggregates_of_a_quotient_are_recomputed_by_the_engine_and_announced',
    ),
    Mutant(
        name='mysql-cut-group-concat-reaches-the-writer-as-a-raw-error',
        source_path='matview/planner.py',
        original='        if not self.view.strict_dml or not any(\n            pin.name == "group_concat_max_len" for pin in self._mysql_trigger_session_pins()\n        ):\n            return None\n',
        replacement='        return None\n',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_each_after_trigger_sets_the_registered_values_and_restores_the_writers',
    ),
    Mutant(
        name='mysql-cut-concatenation-is-refused-under-a-non-strict-sql-mode',
        source_path='matview/planner.py',
        original='        if not self.view.strict_dml or not any(',
        replacement='        if not any(',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_a_cut_concatenation_is_refused_with_the_message_only_under_a_strict_sql_mode',
    ),
    Mutant(
        name='mysql-cut-handler-is-emitted-for-a-view-without-a-concatenation',
        source_path='matview/planner.py',
        original='        if not view_concatenates_rows(self.view.raw_select_sql):\n            return None\n',
        replacement='',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_only_the_settings_a_view_may_read_are_pinned',
    ),
    Mutant(
        name='mysql-star-expansion-drops-the-session-pins',
        source_path='matview/planner.py',
        original='            session_pins=v.session_pins,\n            strict_dml=v.strict_dml,\n        )\n\n    def _try_unwrap_simple_cte_or_derived_view',
        replacement='        )\n\n    def _try_unwrap_simple_cte_or_derived_view',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_a_rewritten_view_keeps_the_pins',
    ),
    Mutant(
        name='mysql-derived-table-unwrap-drops-the-session-pins',
        source_path='matview/planner.py',
        original='            session_pins=v.session_pins,\n            strict_dml=v.strict_dml,\n        )\n\n    def _decompose_compound_aggregates_and_having',
        replacement='        )\n\n    def _decompose_compound_aggregates_and_having',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_a_rewritten_view_keeps_the_pins',
    ),
    Mutant(
        name='mysql-view-with-an-unknown-node-is-not-pinned',
        source_path='matview/nondeterminism.py',
        original='        if named is None:\n            unknown = True\n',
        replacement='        if named is None:\n            pass\n',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_only_the_settings_a_view_may_read_are_pinned',
    ),
    Mutant(
        name='mysql-view-over-a-virtual-generated-column-is-not-pinned',
        source_path='matview/nondeterminism.py',
        original='    unknown = _may_read_virtual_generated_column(root, schemas)\n',
        replacement='    unknown = False\n',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_a_view_over_a_virtual_generated_column_is_pinned',
    ),
    Mutant(
        name='mysql-avg-is-taken-for-a-reader-of-the-concat-length',
        source_path='matview/nondeterminism.py',
        original='    sqlglot_exp.Avg: "div_precision_increment",',
        replacement='    sqlglot_exp.Avg: "group_concat_max_len",',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_only_the_settings_a_view_may_read_are_pinned',
    ),
    Mutant(
        name='mysql-statistical-aggregate-is-taken-for-a-reader-of-the-scale',
        source_path='matview/nondeterminism.py',
        original='    if not mariadb:\n        return False\n    argument = node.this\n',
        replacement='    argument = node.this\n',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_the_statistical_aggregates_read_a_setting_only_on_mariadb_and_only_over_an_exact_argument',
    ),
    Mutant(
        name='mariadb-statistic-of-a-double-is-pinned',
        source_path='matview/nondeterminism.py',
        original='    found = resolver.resolve(argument)\n    return not (\n',
        replacement='    found = resolver.resolve(argument)\n    return True or not (\n',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_the_statistical_aggregates_read_a_setting_only_on_mariadb_and_only_over_an_exact_argument',
    ),
    Mutant(
        name='mariadb-statistic-of-an-exact-argument-is-not-pinned',
        source_path='matview/nondeterminism.py',
        original='    if not isinstance(argument, sqlglot_exp.Column):\n        return True\n    found',
        replacement='    if not isinstance(argument, sqlglot_exp.Column):\n        return False\n    found',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_the_statistical_aggregates_read_a_setting_only_on_mariadb_and_only_over_an_exact_argument',
    ),
    Mutant(
        name='mysql-statistical-aggregate-hides-what-the-view-also-reads',
        source_path='matview/nondeterminism.py',
        original='                reads.add("div_precision_increment")\n            continue\n',
        replacement='                reads.add("div_precision_increment")\n            break\n',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_a_statistical_aggregate_does_not_hide_what_else_the_view_reads',
    ),
    Mutant(
        name='mysql-window-is-taken-for-a-reader-of-a-setting',
        source_path='matview/nondeterminism.py',
        original='        sqlglot_exp.Window, sqlglot_exp.WindowSpec, sqlglot_exp.Subquery, sqlglot_exp.Union,\n',
        replacement='        sqlglot_exp.WindowSpec, sqlglot_exp.Subquery, sqlglot_exp.Union,\n',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_a_window_a_subquery_a_set_operation_a_cte_and_a_limit_read_nothing_themselves',
    ),
    Mutant(
        name='mysql-cte-is-taken-for-a-reader-of-a-setting',
        source_path='matview/nondeterminism.py',
        original='sqlglot_exp.Intersect, sqlglot_exp.With, sqlglot_exp.CTE, sqlglot_exp.Limit,',
        replacement='sqlglot_exp.Intersect, sqlglot_exp.With, sqlglot_exp.Limit,',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_a_window_a_subquery_a_set_operation_a_cte_and_a_limit_read_nothing_themselves',
    ),
    Mutant(
        name='mysql-quotient-aggregate-of-several-tables-is-not-refreshed-in-full',
        source_path='matview/planner_exact_routing.py',
        original='        quotient = self._quotient_aggregate_full_refresh_fallback()\n        if quotient is not None:\n            return quotient\n',
        replacement='',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_the_aggregates_of_a_quotient_over_several_tables_take_the_announced_full_refresh',
    ),
    Mutant(
        name='mysql-quotient-join-aggregate-full-refresh-is-not-for-a-single-table',
        source_path='matview/planner_exact_routing.py',
        original='        if self.dialect != Dialect.MYSQL or (self._can_use_single_table_algebraic() and not self._has_index_hint()):\n            return None\n',
        replacement='        if self.dialect != Dialect.MYSQL:\n            return None\n',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_a_quotient_aggregate_under_an_index_hint_takes_the_announced_full_refresh',
    ),
    Mutant(
        name='mysql-unindexed-quotient-aggregate-is-not-refreshed-in-full',
        source_path='matview/planner_exact_routing.py',
        original='        unindexed = self._mysql_unindexed_group_recompute_fallback()\n        if unindexed is not None:\n            return unindexed\n',
        replacement='',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_a_quotient_aggregate_without_an_index_on_the_group_columns_takes_the_announced_full_refresh',
    ),
    Mutant(
        name='mysql-accepted-unindexed-opt-in-keeps-a-quotient-recompute',
        source_path='matview/planner_exact_routing.py',
        original='        if UNINDEXED_GROUP_RECOMPUTE_OPT_IN in set(self.accepted_limitations) and not quotient:\n',
        replacement='        if UNINDEXED_GROUP_RECOMPUTE_OPT_IN in set(self.accepted_limitations):\n',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_a_quotient_aggregate_without_an_index_on_the_group_columns_takes_the_announced_full_refresh',
    ),
    Mutant(
        name='mysql-quotient-aggregate-under-an-index-hint-is-not-refreshed-in-full',
        source_path='matview/planner_exact_routing.py',
        original=' or (self._can_use_single_table_algebraic() and not self._has_index_hint()):\n',
        replacement=' or self._can_use_single_table_algebraic():\n',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_a_quotient_aggregate_under_an_index_hint_takes_the_announced_full_refresh',
    ),
    Mutant(
        name='mysql-view-that-cannot-read-a-setting-is-pinned',
        source_path='matview/planner.py',
        original='            if name in readable\n',
        replacement='            if True\n',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_only_the_settings_a_view_may_read_are_pinned',
    ),
    Mutant(
        name='mysql-fill-does-not-run-under-the-registered-settings',
        source_path='matview/planner.py',
        original='            session_pins=tuple((pin.name, int(pin.value)) for pin in self._mysql_trigger_session_pins()),\n',
        replacement='',
        target_test='test_mysql_refusal_rules.PinnedSessionSettings.test_the_plan_carries_the_pins_the_statements_that_fill_the_view_run_under',
    ),
    Mutant(
        name='mysql-cut-group-concat-is-not-told-from-other-errors',
        source_path='matview/manager.py',
        original='        return code == 1260',
        replacement='        return code == 1261',
        target_test='test_mysql_refusal_rules.CatalogDescribedTables.test_a_cut_group_concat_is_told_from_other_errors',
    ),
    Mutant(
        name="mysql-maintenance-tables-take-the-default-storage-engine",
        source_path="matview/dialects/base.py",
        original='table_options.append("ENGINE=InnoDB")',
        replacement='pass',
        target_test="test_mysql_refusal_rules.GeneratedCode.test_maintenance_tables_are_innodb_whatever_the_default_engine",
    ),
    Mutant(
        name="mysql-update-skip-comparison-loses-operand-parentheses",
        source_path="matview/dialects/emitters.py",
        original='AND {self._operand(old)} <=> {self._operand(new)})"',
        replacement='AND {old} <=> {new})"',
        target_test="test_mysql_refusal_rules.GeneratedCode.test_the_update_skip_comparison_parenthesizes_low_precedence_expressions",
    ),
    Mutant(
        name="mysql-date-format-introducer-format-taken-as-converted",
        source_path="matview/nondeterminism.py",
        original='names, fmt = names | frozenset("MW"), fmt.args.get("expression")',
        replacement='fmt = fmt.args.get("expression")',
        target_test="test_mysql_refusal_rules.SessionSettingClassification.test_calls_the_settings_reach",
    ),
    Mutant(
        name="sqlite-determinism-flag-ignored",
        source_path="matview/native_functions.py",
        original='        if any(not int(r[_SQLITE_FUNCTION_LIST_FLAGS_COLUMN]) & SQLITE_DETERMINISTIC for r in scalars):',
        replacement='        if False and any(not int(r[_SQLITE_FUNCTION_LIST_FLAGS_COLUMN]) & SQLITE_DETERMINISTIC for r in scalars):',
        target_test=(
            "test_native_function_classification.SqliteApplicationFunctionDeterminismTests.test_a_function_not_registered_deterministic_is_refused_in_every_position"
        ),
    ),
    Mutant(
        name="sqlite-determinism-judges-aggregates-by-the-flag",
        source_path="matview/native_functions.py",
        original='if str(r[2]) == "s"]\n        if any(not int(',
        replacement='if True]\n        if any(not int(',
        target_test=(
            "test_native_function_classification.SqliteApplicationFunctionDeterminismTests.test_aggregates_and_windows_carry_no_flag_and_are_not_refused"
        ),
    ),
    Mutant(
        name="sqlite-determinism-ignores-the-exact-arity",
        source_path="matview/native_functions.py",
        original='    return exact or cands\n',
        replacement='    return cands\n',
        target_test=(
            "test_native_function_classification.SqliteApplicationFunctionDeterminismTests.test_the_arity_the_engine_would_pick_decides"
        ),
    ),
    Mutant(
        name="sqlite-determinism-prefers-built-ins-over-application-functions",
        source_path="matview/native_functions.py",
        original="    if user:\n        cands = user\n    exact = [r for r in cands if int(r[4]) == arity]",
        replacement="    exact = [r for r in cands if int(r[4]) == arity]",
        target_test=(
            "test_native_function_classification.SqliteApplicationFunctionDeterminismTests."
            "test_a_deterministic_application_function_replaces_a_non_deterministic_built_in"
        ),
    ),
    Mutant(
        name="sqlite-determinism-operator-calls-ignored",
        source_path="matview/native_functions.py",
        original='    sqlglot_exp.Glob: "GLOB",\n',
        replacement='',
        target_test=(
            "test_native_function_classification.SqliteApplicationFunctionDeterminismTests.test_operators_that_call_an_application_function_are_judged_by_its_flag"
        ),
    ),
    Mutant(
        name="sqlite-determinism-escape-like-counted-as-two-arguments",
        source_path="matview/native_functions.py",
        original="            arity = 3 if isinstance(node.parent, sqlglot_exp.Escape) else 2\n",
        replacement="            arity = 2\n",
        target_test=(
            "test_native_function_classification.SqliteApplicationFunctionDeterminismTests."
            "test_the_escape_clause_makes_like_a_three_argument_call"
        ),
    ),
    Mutant(
        name="sqlite-determinism-calls-by-sqlglot-name",
        source_path="matview/native_functions.py",
        original='FUNCTION_PARSERS.items() if k == "CAST"}',
        replacement='FUNCTION_PARSERS.items()}',
        target_test=(
            "test_native_function_classification.SqliteApplicationFunctionDeterminismTests.test_a_call_is_resolved_by_the_name_and_count_as_written"
        ),
    ),
    Mutant(
        name="sqlite-determinism-generate-materialized-view-unchecked",
        source_path="matview/manager.py",
        original='        view_spec = with_sqlite_builtin_functions(\n            schema_sql_or_dict, with_sqlite_function_classes(schema_sql_or_dict, view_spec)\n        )\n',
        replacement='        view_spec = with_sqlite_builtin_functions(schema_sql_or_dict, view_spec)\n',
        target_test=(
            "test_native_function_classification.SqliteApplicationFunctionDeterminismTests.test_generate_materialized_view_with_a_connection_refuses_too"
        ),
    ),
    Mutant(
        name="sqlite-determinism-trusts-calls-without-a-function-list",
        source_path="matview/native_functions.py",
        original='    if problem:\n        raise UnsupportedMaterializedViewError(',
        replacement='    if problem:\n        return ()\n        raise UnsupportedMaterializedViewError(',
        target_test=(
            "test_native_function_classification.SqliteWithoutFunctionListTests.test_a_view_with_a_call_is_refused_with_the_remedy"
        ),
    ),
    Mutant(
        name="sqlite-nondeterministic-calls-not-recorded",
        source_path="matview/native_functions.py",
        original='    if not (nondeterministic or application):\n        return spec\n',
        replacement='    return spec\n',
        target_test=(
            "test_native_function_classification.SqliteApplicationFunctionDeterminismTests."
            "test_a_function_not_registered_deterministic_is_refused_in_every_position"
        ),
    ),
    Mutant(
        name="sqlite-nondeterministic-calls-not-refused-by-the-planner",
        source_path="matview/planner.py",
        original='        if use is None and self.raw_view.nondeterministic_calls:',
        replacement='        if False and use is None and self.raw_view.nondeterministic_calls:',
        target_test=(
            "test_native_function_classification.SqliteApplicationFunctionDeterminismTests.test_a_function_not_registered_deterministic_is_refused_in_every_position"
        ),
    ),
    Mutant(
        name="sqlite-determinism-remedy-omits-the-deterministic-registration",
        source_path="matview/nondeterminism.py",
        original='                f"deterministic (sqlite3: create_function(name, narg, func, deterministic=True); APSW: "\n                f"create_scalar_function(..., deterministic=True))."',
        replacement='                f"deterministic."',
        target_test=(
            "test_native_function_classification.SqliteApplicationFunctionDeterminismTests.test_the_named_remedies_register_and_equal_the_live_view"
        ),
    ),
    Mutant(
        name="pg-numeric-underscores-misses-octal",
        source_path="matview/sql_frontend.py",
        original="            if (\n                tok.text == \"0\"\n                and len(nxt.text) > 1",
        replacement="            if False and (\n                tok.text == \"0\"\n                and len(nxt.text) > 1",
        target_test=(
            "test_generated_code_environment.TestPgNumericUnderscoreLiterals."
            "test_offline_refuses_pg_numeric_underscores_allows_aliases_and_strings"
        ),
    ),
    Mutant(
        name="pg-numeric-underscores-check-skipped",
        source_path="matview/sql_frontend.py",
        original="    that sqlglot cannot parse (or silently misparses as ``1 AS _000``).\"\"\"\n    if dialect != Dialect.POSTGRES:\n        return",
        replacement="    that sqlglot cannot parse (or silently misparses as ``1 AS _000``).\"\"\"\n    return",
        target_test=(
            "test_generated_code_environment.TestPgNumericUnderscoreLiterals."
            "test_offline_refuses_pg_numeric_underscores_allows_aliases_and_strings"
        ),
    ),
    Mutant(
        name="pg-object-prefix-uppercase-not-folded",
        source_path="matview/engines.py",
        original="    return ascii_fold(object_prefix)\n",
        replacement="    return object_prefix\n",
        target_test=(
            "test_generated_code_environment.TestPgCustomObjectPrefix."
            "test_offline_pg_object_prefix_folds_uppercase_while_sqlite_preserves_case"
        ),
    ),
    Mutant(
        name="pg-object-prefix-rule-applied-to-every-engine",
        source_path="matview/engines.py",
        original="    if dialect != Dialect.POSTGRES or not object_prefix:\n        return object_prefix\n",
        replacement="    if not object_prefix:\n        return object_prefix\n",
        target_test=(
            "test_generated_code_environment.TestPgCustomObjectPrefix."
            "test_offline_pg_object_prefix_folds_uppercase_while_sqlite_preserves_case"
        ),
    ),
    Mutant(
        name="parse-sql-ast-skips-select-reparse",
        source_path="matview/sql_frontend.py",
        original='                wrapped_stmts = sqlglot.parse(f"SELECT {sql}", read=sg_d)\n',
        replacement="                wrapped_stmts = []\n",
        target_test=(
            "test_generated_code_environment.TestUnparsedCommandRefusal."
            "test_sqlite_replace_projection_where_aggregate_and_command_refusal"
        ),
    ),
    Mutant(
        name="parse-sql-ast-bare-word-read-as-command",
        source_path="matview/sql_frontend.py",
        original="            if sql.strip().isidentifier():\n",
        replacement="            if False:\n",
        target_test="test_sqlite_name_resolution.KeywordColumnTests.test_unquoted_fetch_is_a_column_name",
    ),
    Mutant(
        name="pg-numeric-underscores-drops-leading-dot",
        source_path="matview/sql_frontend.py",
        original="            lit_start = tokens[i - 1].start\n",
        replacement="            lit_start = tok.start\n",
        target_test=(
            "test_generated_code_environment.TestPgNumericUnderscoreLiterals."
            "test_offline_refuses_pg_numeric_underscores_allows_aliases_and_strings"
        ),
    ),
    Mutant(
        name="parse-sql-ast-allows-unparsed-command",
        source_path="matview/sql_frontend.py",
        original="        if cmd is not None:\n            raise UnsupportedMaterializedViewError(",
        replacement="        if False and cmd is not None:\n            raise UnsupportedMaterializedViewError(",
        target_test=(
            "test_generated_code_environment.TestUnparsedCommandRefusal."
            "test_sqlite_replace_projection_where_aggregate_and_command_refusal"
        ),
    ),
    Mutant(
        name="pg-guc-probe-drops-select-list",
        source_path="matview/binding/_pg_guc_output.py",
        original="        [e.copy() for e in (enclosing_select.expressions if grouped else ())]\n",
        replacement="        []\n",
        target_test=(
            "test_native_result_types.PostgresStableAndSessionDependentExprRefusalTests."
            "test_pg_guc_probe_keeps_group_by_referents_offline"
        ),
    ),
    Mutant(
        name="pg-guc-output-unprobeable-allowed",
        source_path="matview/binding/_pg_guc_output.py",
        original="            if a_oid is None:\n                return (",
        replacement="            if a_oid is None:\n                continue\n                return (",
        target_test=(
            "test_native_result_types.PostgresStableAndSessionDependentExprRefusalTests."
            "test_pg_guc_output_server_classifier_and_fail_closed_offline"
        ),
    ),
    Mutant(
        name="pg-guc-output-unsafe-type-allowed",
        source_path="matview/binding/_pg_guc_output.py",
        original="            if not is_safe:\n                fmt_kind = \"JSON\" if for_json else \"text/XML\"",
        replacement="            if False and not is_safe:\n                fmt_kind = \"JSON\" if for_json else \"text/XML\"",
        target_test=(
            "test_native_result_types.PostgresStableAndSessionDependentExprRefusalTests."
            "test_pg_guc_output_server_classifier_and_fail_closed_offline"
        ),
    ),
    Mutant(
        name="pg-guc-output-parse-error-fail-open",
        source_path="matview/binding/_pg_guc_output.py",
        original="    except sqlglot.errors.SqlglotError as exc:\n        return (",
        replacement="    except sqlglot.errors.SqlglotError as exc:\n        return None\n        return (",
        target_test=(
            "test_native_result_types.PostgresStableAndSessionDependentExprRefusalTests."
            "test_pg_guc_output_server_classifier_and_fail_closed_offline"
        ),
    ),
    Mutant(
        name="pg-guc-output-swallows-timeout",
        source_path="matview/binding/_pg_guc_output.py",
        original="            if reason != BindFailure.REJECTED:\n                # Propagate timeouts",
        replacement="            if False and reason != BindFailure.REJECTED:\n                # Propagate timeouts",
        target_test=(
            "test_native_result_types.PostgresStableAndSessionDependentExprRefusalTests."
            "test_pg_guc_output_server_classifier_and_fail_closed_offline"
        ),
    ),
    Mutant(
        name="create-view-column-list-raw-value-error",
        source_path="matview/sql_frontend.py",
        original="        isinstance(view_tbl, sqlglot_exp.Schema)\n        and isinstance(view_tbl.this, sqlglot_exp.Table)",
        replacement="        False and isinstance(view_tbl, sqlglot_exp.Schema)\n        and isinstance(view_tbl.this, sqlglot_exp.Table)",
        target_test=(
            "test_generated_code_environment.TestCreateViewColumnListRefusal."
            "test_refuses_create_view_column_list_with_remedy_and_matches_native_view"
        ),
    ),
    Mutant(
        name="mysql-drop-ignores-sql-mode",
        source_path="matview/view_drop.py",
        original="    ansi = \"ANSI_QUOTES\" in modes or \"ANSI\" in modes",
        replacement="    ansi = False",
        target_test=(
            "test_drop_view.MySQLDropDependencyOfflineTests."
            "test_mysql_mentions_backticks_escapes_sql_modes_and_exec_comments"
        ),
    ),
    Mutant(
        name="mysql-drop-ignores-exec-comments",
        source_path="matview/view_drop.py",
        original="        if rules.dialect == Dialect.MYSQL and _depth < 3 and tok.comments:",
        replacement="        if False and rules.dialect == Dialect.MYSQL and _depth < 3 and tok.comments:",
        target_test=(
            "test_drop_view.MySQLDropDependencyOfflineTests."
            "test_mysql_mentions_backticks_escapes_sql_modes_and_exec_comments"
        ),
    ),
    Mutant(
        name="mysql-drop-skips-global-priv-check",
        source_path="matview/view_drop.py",
        original="        if not (has_all or \"TRIGGER\" in global_privs):",
        replacement="        if False and not (has_all or \"TRIGGER\" in global_privs):",
        target_test=(
            "test_drop_view.MySQLDropDependencyOfflineTests."
            "test_dependents_mysql_refuses_missing_global_privileges_offline"
        ),
    ),
    Mutant(
        name="sqlite-implicit-rowid-not-bound-to-the-row-written",
        source_path="matview/dialects/base.py",
        original=" or self._is_implicit_sqlite_rowid(w_low):",
        replacement=":",
        target_test="test_sqlite_implicit_rowid.SqliteImplicitRowidTests.test_views_naming_the_rowid_match_the_live_view",
    ),
    Mutant(
        name="sqlite-rowid-only-update-not-maintained",
        source_path="matview/dialects/emitters.py",
        original="for key_col in [*(update_key_columns or ()), *named_rowids]:",
        replacement="for key_col in update_key_columns or ():",
        target_test="test_sqlite_maintenance_cost.RowidReadByASubqueryTests.test_set_rowid_of_a_table_without_an_alias_column",
    ),
    Mutant(
        name="sqlite-unpinned-rowid-maintained-incrementally",
        source_path="matview/planner_exact_routing.py",
        original="        unpinned = self._unpinned_rowid_tables()\n",
        replacement="        unpinned = ()\n",
        target_test="test_sqlite_implicit_rowid.SqliteImplicitRowidTests.test_vacuum_renumbering_is_healed_by_the_next_write",
    ),
    Mutant(
        name="sqlite-sumpn-guard-disabled",
        source_path="matview/maintenance/single.py",
        original='            sumpn_guard = f" AND {pn_cond}"',
        replacement='            sumpn_guard = ""',
        target_test=(
            "test_sqlite_exact_float_aggregates.TestIntegerOverflow."
            "test_scan_order_overflow_after_cancelling_inserts_updates_and_chunks"
        ),
    ),
    Mutant(
        name="sqlite-sumpn-same-group-guard-disabled",
        source_path="matview/maintenance/single.py",
        original='                    sumpn_guard = f" AND {p_safe} AND {n_safe}"',
        replacement='                    sumpn_guard = ""',
        target_test=(
            "test_sqlite_exact_float_aggregates.TestIntegerOverflow."
            "test_scan_order_overflow_after_cancelling_inserts_updates_and_chunks"
        ),
    ),
    Mutant(
        name="sqlite-distinct-sum-nonraising-disabled",
        source_path="matview/maintenance/single.py",
        original="            if item.is_distinct:\n                return self._sqlite_nonraising_distinct_sum_sql(eff)",
        replacement='            if item.is_distinct:\n                return f"SUM(DISTINCT {eff})"',
        target_test=(
            "test_sqlite_exact_float_aggregates.TestIntegerOverflow."
            "test_distinct_sum_overflow_raises_on_read_not_write"
        ),
    ),
    Mutant(
        name="sqlite-schema-sql-declared-unique-hides-the-live-indexes",
        source_path="matview/manager.py",
        original="                if live is not None and live.indexes:",
        replacement="                if live is not None and not declared.indexes and live.indexes:",
        target_test=(
            "test_sqlite_exact_float_aggregates.TestScanOrderIndexDifferential."
            "test_a_declared_unique_constraint_does_not_hide_the_live_indexes"
        ),
    ),
    Mutant(
        name="sqlite-scan-order-index-expression-columns-ignored",
        source_path="matview/dialects/emitters.py",
        original="        return [by_lower[c.name.lower()] for c in node.find_all(sqlglot_exp.Column) if c.name.lower() in by_lower]",
        replacement="        return []",
        target_test=(
            "test_sqlite_exact_float_aggregates.TestScanOrderIndexDifferential."
            "test_expression_index_columns_move_the_scan"
        ),
    ),
    Mutant(
        name="sqlite-scan-order-update-guard-never-maintains",
        source_path="matview/maintenance/single.py",
        original="""        return f"EXISTS (SELECT 1 FROM {mv_table} WHERE {grp_pred} AND ({' OR '.join(terms)}))\"""",
        replacement="""        return "0\"""",
        target_test=(
            "test_sqlite_exact_float_aggregates.TestScanOrderIndexDifferential."
            "test_an_update_that_only_reorders_the_scan_is_seen"
        ),
    ),
    Mutant(
        name="sqlite-scan-order-update-guard-always-maintains",
        source_path="matview/maintenance/single.py",
        original="""        return f"EXISTS (SELECT 1 FROM {mv_table} WHERE {grp_pred} AND ({' OR '.join(terms)}))\"""",
        replacement="        return None",
        target_test=(
            "test_sqlite_exact_float_aggregates.TestScanOrderIndexDifferential."
            "test_an_update_that_changes_nothing_the_view_reads_rewrites_no_backing_row"
        ),
    ),
    Mutant(
        name="sqlite-distinct-sum-replay-always-reads-select-distinct",
        source_path="matview/maintenance/single.py",
        original="        if self._sqlite_distinct_aggregate_wants_value_order():",
        replacement="        if True:",
        target_test=(
            "test_sqlite_exact_float_aggregates.TestScanOrderIndexDifferential."
            "test_distinct_sum_follows_the_scan_of_the_original_aggregate"
        ),
    ),
    Mutant(
        name="sqlite-distinct-sum-replay-never-reads-select-distinct",
        source_path="matview/maintenance/single.py",
        original="        if self._sqlite_distinct_aggregate_wants_value_order():",
        replacement="        if False:",
        target_test=(
            "test_sqlite_exact_float_aggregates.TestScanOrderIndexDifferential."
            "test_ungrouped_distinct_sum_follows_the_index_on_its_argument"
        ),
    ),
    Mutant(
        name="sqlite-distinct-sum-population-bound-removed",
        source_path="matview/maintenance/single.py",
        original=(
            '            f"AND {pos_sum} < {self._SQLITE_EXACT_FLOAT_LIMIT} "\n'
            '            f"AND {neg_sum} < {self._SQLITE_EXACT_FLOAT_LIMIT} "\n'
        ),
        replacement='            "AND 1 "\n',
        target_test=(
            "test_sqlite_exact_float_aggregates.TestScanOrderIndexDifferential."
            "test_distinct_sum_of_values_above_two_to_the_52_is_exact_at_registration"
        ),
    ),
    Mutant(
        name="sqlite-distinct-sum-bound-keeps-a-removed-repeat-out",
        source_path="matview/maintenance/single.py",
        original="                if it.is_distinct:\n                    # The bounds of a DISTINCT SUM cover the group's distinct values only.\n                    dec = ",
        replacement="                if False:\n                    # The bounds of a DISTINCT SUM cover the group's distinct values only.\n                    dec = ",
        target_test=(
            "test_sqlite_exact_float_aggregates.TestIntegerOverflow."
            "test_distinct_sum_bounds_count_each_value_once"
        ),
    ),
    Mutant(
        name="sqlite-distinct-sum-bound-counts-every-repeat",
        source_path="matview/maintenance/single.py",
        original="                if it.is_distinct:\n                    # The bounds of a DISTINCT SUM cover the group's distinct values only.\n                    inc = ",
        replacement="                if False:\n                    # The bounds of a DISTINCT SUM cover the group's distinct values only.\n                    inc = ",
        target_test=(
            "test_sqlite_exact_float_aggregates.TestPerformanceSurface."
            "test_distinct_sum_writes_cost_does_not_grow_with_the_table"
        ),
    ),
    Mutant(
        name="sqlite-distinct-sum-recompute-bounds-over-rows",
        source_path="matview/maintenance/single.py",
        original="            distinct = ekey_to_item[ekey].is_distinct\n",
        replacement="            distinct = False\n",
        target_test=(
            "test_sqlite_exact_float_aggregates.TestPerformanceSurface."
            "test_distinct_sum_writes_cost_does_not_grow_with_the_table"
        ),
    ),
    Mutant(
        name="sqlite-scan-order-guard-skips-distinct-sum",
        source_path="matview/maintenance/single.py",
        original="            and not self._sqlite_folds_aggregate(it)\n            for it in self._working_select_items\n",
        replacement="            and (it.is_distinct or not self._sqlite_folds_aggregate(it))\n            for it in self._working_select_items\n",
        target_test=(
            "test_sqlite_exact_float_aggregates.TestPerformanceSurface."
            "test_distinct_sum_writes_cost_does_not_grow_with_the_table"
        ),
    ),
    Mutant(
        name="tier2-right-join-delta-not-inner",
        source_path="matview/maintenance/tier2.py",
        original='                elif idx > target_idx and j.on_condition and "RIGHT" in jt_up:',
        replacement="                elif False:",
        target_test=(
            "test_p2_window_partition_scoping.TestTier2OuterJoinGroupScoping."
            "test_sqlite_right_join_writes_stay_o1_and_exact"
        ),
    ),
    Mutant(
        name="tier2-sargable-in-disabled",
        source_path="matview/maintenance/tier2.py",
        original="        if self.dialect not in (Dialect.SQLITE, Dialect.MYSQL):\n            return None",
        replacement="        return None",
        target_test=(
            "test_p2_window_partition_scoping.TestTier2OuterJoinGroupScoping."
            "test_sqlite_tier2_join_writes_stay_o1_index_driven"
        ),
    ),
    Mutant(
        name="tier2-sargable-null-key-arm-dropped",
        source_path="matview/maintenance/tier2.py",
        original=(
            '                    stmts = [\n'
            '                        del_non_null,\n'
            '                        f"DELETE FROM {mv_table} WHERE {mv_null};",\n'
            '                    ]'
        ),
        replacement='                    stmts = [del_non_null]',
        target_test=(
            "test_p2_window_partition_scoping.TestTier2OuterJoinGroupScoping."
            "test_sqlite_right_and_full_outer_join_scoping"
        ),
    ),
    Mutant(
        name="tier2-sargable-unmatched-outer-key-arm-dropped",
        source_path="matview/maintenance/tier2.py",
        original="            if unmatched_g is not None and unmatched_g != remapped_g:",
        replacement="            if False and unmatched_g is not None and unmatched_g != remapped_g:",
        target_test=(
            "test_p2_window_partition_scoping.TestTier2OuterJoinGroupScoping."
            "test_sqlite_right_and_full_outer_join_scoping"
        ),
    ),
    Mutant(
        name="tier2-sargable-mixed-collations-allowed",
        source_path="matview/maintenance/tier2.py",
        original="        return len(collations) <= 1\n",
        replacement="        return True\n",
        target_test=(
            "test_p2_window_partition_scoping.TestTier2OuterJoinGroupScoping."
            "test_sqlite_join_key_collation_mix_matches_live_view"
        ),
    ),
    Mutant(
        name="mysql-zone-dependent-timestamp-not-refused",
        source_path="matview/compiler.py",
        original="mode_limitations = tuple(stage5._timestamp_zone_limitations(pre_strategy, limitations))",
        replacement="mode_limitations = ()",
        target_test=(
            "test_native_function_classification.OfflineTests.test_the_planner_reports_a_zone_dependent_timestamp"
        ),
    ),
    Mutant(
        name="mysql-reader-view-expressions-taken-as-stored",
        source_path="matview/nondeterminism.py",
        original="    if aggregates_read_later and isinstance(root, sqlglot_exp.Select):",
        replacement="    if False:",
        target_test=(
            "test_native_function_classification.OfflineTests."
            "test_uses_of_a_timestamp_that_depend_on_the_session_zone"
        ),
    ),
    Mutant(
        name="mysql-comparing-view-maintained-in-utc",
        source_path="matview/planner.py",
        original="            and copies_timestamps_only(self.view.raw_select_sql, self._schemas_lower)\n",
        replacement="",
        target_test=(
            "test_native_function_classification.OfflineTests.test_the_planner_reports_a_zone_dependent_timestamp"
        ),
    ),
    Mutant(
        name="mysql-compared-timestamp-taken-as-copied",
        source_path="matview/nondeterminism.py",
        original="        else:\n            return False\n\n\n# --- SQLite date and time functions",
        replacement="        else:\n            return True\n\n\n# --- SQLite date and time functions",
        target_test=(
            "test_native_function_classification.OfflineTests.test_only_a_view_that_copies_timestamps_is_maintained_in_utc"
        ),
    ),
    Mutant(
        name="mysql-pinned-view-reads-virtual-generated-column",
        source_path="matview/nondeterminism.py",
        original="    if _reads_the_zone(root) or _may_read_virtual_generated_column(root, schemas):\n",
        replacement="    if _reads_the_zone(root):\n",
        target_test=(
            "test_native_function_classification.OfflineTests.test_only_a_view_that_may_read_a_virtual_generated_column_leaves_the_utc_pin"
        ),
    ),
    Mutant(
        name="mysql-pinned-view-star-skips-virtual-generated-column",
        source_path="matview/nondeterminism.py",
        original="    if root.find(sqlglot_exp.Star) is not None:\n        return True\n    return any(column.name.lower() in virtual",
        replacement="    return any(column.name.lower() in virtual",
        target_test=(
            "test_native_function_classification.OfflineTests.test_only_a_view_that_may_read_a_virtual_generated_column_leaves_the_utc_pin"
        ),
    ),
    Mutant(
        name="mysql-stored-generated-column-taken-as-virtual",
        source_path="matview/sql_frontend.py",
        original='if eff_dialect == Dialect.MYSQL and not c.kind.args.get("persisted"):',
        replacement="if eff_dialect == Dialect.MYSQL:",
        target_test=(
            "test_native_function_classification.OfflineTests.test_only_a_view_that_may_read_a_virtual_generated_column_leaves_the_utc_pin"
        ),
    ),
    Mutant(
        name="mysql-pinned-view-column-matched-by-name",
        source_path="matview/nondeterminism.py",
        original="    if found.ok and found.column is not None:\n        return is_timestamp(found.column)\n    if found.expr is not None:\n        leaves",
        replacement="    if found.ok and found.column is not None:\n        return True\n    if found.expr is not None:\n        leaves",
        target_test=(
            "test_native_function_classification.OfflineTests.test_only_a_view_that_copies_timestamps_is_maintained_in_utc"
        ),
    ),
    Mutant(
        name="mysql-derived-expression-column-matched-by-name",
        source_path="matview/nondeterminism.py",
        original="        if found.expr is not None:  # a derived table's or CTE's column that is an expression: what it holds\n            return self._visit(found.expr)\n",
        replacement="",
        target_test=(
            "test_native_function_classification.OfflineTests."
            "test_uses_of_a_timestamp_that_depend_on_the_session_zone"
        ),
    ),
    Mutant(
        name="mysql-zone-reading-call-beside-a-copy-not-seen",
        source_path="matview/nondeterminism.py",
        original="    return any(not _is_zone_blind_call(call) for call in root.find_all(sqlglot_exp.Func))\n",
        replacement="    return False\n",
        target_test=(
            "test_native_function_classification.OfflineTests.test_only_a_view_that_copies_timestamps_is_maintained_in_utc"
        ),
    ),
    Mutant(
        name="mysql-offset-literal-beside-a-copy-not-seen",
        source_path="matview/nondeterminism.py",
        original="    if any(literal.is_string and _names_a_utc_offset(literal.this) for literal in root.find_all(sqlglot_exp.Literal)):\n",
        replacement="    if False:\n",
        target_test=(
            "test_native_function_classification.OfflineTests.test_only_a_view_that_copies_timestamps_is_maintained_in_utc"
        ),
    ),
    Mutant(
        name="mysql-offset-literal-compared-with-timestamp-admitted",
        source_path="matview/nondeterminism.py",
        original="            if kind is None and not stable:\n",
        replacement="            if kind is None and not stable and not _names_a_utc_offset(str(getattr(operand, 'this', ''))):\n",
        target_test=(
            "test_native_function_classification.OfflineTests."
            "test_uses_of_a_timestamp_that_depend_on_the_session_zone"
        ),
    ),
    Mutant(
        name="mysql-timestamp-trigger-not-pinned",
        source_path="matview/dialects/emitters.py",
        original='[SessionPin("time_zone", "\'+00:00\'", "VARCHAR(64)")] if self._mysql_utc_maintenance() else []',
        replacement="[]",
        target_test=(
            "test_native_function_classification.OfflineTests.test_the_planner_reports_a_zone_dependent_timestamp"
        ),
    ),
    Mutant(
        name="sqlite-unquoted-fetch-is-a-clause",
        source_path="matview/sql_frontend.py",
        original="    if tokens[index].token_type == SQLGlotTokenType.FETCH and dialect == Dialect.SQLITE:\n        return True\n",
        replacement="    if tokens[index].token_type == SQLGlotTokenType.FETCH and dialect == Dialect.SQLITE:\n        return False\n",
        target_test="test_sqlite_name_resolution.KeywordColumnTests.test_unquoted_fetch_is_a_column_name",
    ),
    Mutant(
        name="sqlite-offset-after-operand-position-is-a-clause",
        source_path="matview/sql_frontend.py",
        original="    return not _starts_trailing_clause(tokens, index, open_limits)\n",
        replacement="    return False\n",
        target_test="test_sqlite_name_resolution.KeywordColumnTests.test_keywords_that_sqlite_reads_as_column_names_match_the_live_view",
    ),
    Mutant(
        name="sqlite-group-by-offset-is-a-clause",
        source_path="matview/sql_frontend.py",
        original="    return after[0] in _CLAUSE_COUNT_STARTS or open_limits[index]\n",
        replacement="    return True\n",
        target_test="test_sqlite_name_resolution.KeywordColumnTests.test_keywords_that_sqlite_reads_as_column_names_match_the_live_view",
    ),
    Mutant(
        name="sqlite-keyword-names-left-unquoted",
        source_path="matview/sql_frontend.py",
        original="        if quote and _keyword_is_a_name(toks, index, dialect, open_limits):\n",
        replacement="        if False and _keyword_is_a_name(toks, index, dialect, open_limits):\n",
        target_test="test_sqlite_name_resolution.KeywordColumnTests.test_a_keyword_column_in_the_schema_is_read_unquoted",
    ),
    Mutant(
        name="sqlite-trigger-table-matched-by-exact-spelling",
        source_path="matview/binding/__init__.py",
        original="AND r.name = tr.tbl_name COLLATE NOCASE)",
        replacement="AND r.name = tr.tbl_name)",
        target_test="test_sqlite_name_resolution.AsciiCaseTests.test_every_ascii_spelling_of_a_table_or_column_registers_and_matches_the_live_view",
    ),
    Mutant(
        name="sqlite-non-ascii-case-twin-tables-not-refused",
        source_path="matview/compiler.py",
        original="            if lowered in named and len(twins) > 1:",
        replacement="            if False and lowered in named and len(twins) > 1:",
        target_test="test_sqlite_name_resolution.NonAsciiCaseTests.test_a_view_naming_non_ascii_case_twins_is_refused_with_the_remedy",
    ),
    Mutant(
        name="sqlite-non-ascii-case-twin-columns-not-refused",
        source_path="matview/compiler.py",
        original="                if len(twins) > 1 and (has_star or lowered in named):",
        replacement="                if False and len(twins) > 1 and (has_star or lowered in named):",
        target_test="test_sqlite_name_resolution.NonAsciiCaseTests.test_a_view_naming_non_ascii_case_twins_is_refused_with_the_remedy",
    ),
    Mutant(
        name="sqlite-non-ascii-case-twin-columns-read-by-star-not-refused",
        source_path="matview/compiler.py",
        original="                if len(twins) > 1 and (has_star or lowered in named):",
        replacement="                if len(twins) > 1 and lowered in named:",
        target_test="test_sqlite_name_resolution.NonAsciiCaseTests.test_a_view_naming_non_ascii_case_twins_is_refused_with_the_remedy",
    ),
    Mutant(
        name="sqlite-count-star-refused-as-a-star-read",
        source_path="matview/compiler.py",
        original="isinstance(star.parent, (sqlglot_exp.Select, sqlglot_exp.Column))",
        replacement="True",
        target_test="test_sqlite_name_resolution.NonAsciiCaseTests.test_a_view_not_naming_the_twins_registers_and_matches_the_live_view",
    ),
    Mutant(
        name="sqlite-non-ascii-case-twin-columns-read-by-qualified-star-not-refused",
        source_path="matview/compiler.py",
        original="isinstance(star.parent, (sqlglot_exp.Select, sqlglot_exp.Column))",
        replacement="isinstance(star.parent, (sqlglot_exp.Select,))",
        target_test="test_sqlite_name_resolution.NonAsciiCaseTests.test_a_view_naming_non_ascii_case_twins_is_refused_with_the_remedy",
    ),
    Mutant(
        name="sqlite-pragma-table-function-read-not-refused",
        source_path="matview/binding/_sqlite.py",
        original='    return table.lower().startswith(("pragma_", "sqlite_"))',
        replacement='    return table.lower().startswith(("sqlite_",))',
        target_test="test_sqlite_name_resolution.StateReadingSourceTests.test_pragma_table_functions_and_the_catalog_are_refused_with_a_remedy",
    ),
    Mutant(
        name="sqlite-catalog-table-read-not-refused",
        source_path="matview/binding/_sqlite.py",
        original='    return table.lower().startswith(("pragma_", "sqlite_"))',
        replacement='    return table.lower().startswith(("pragma_",))',
        target_test="test_sqlite_name_resolution.StateReadingSourceTests.test_pragma_table_functions_and_the_catalog_are_refused_with_a_remedy",
    ),
    Mutant(
        name="sqlite-real-table-named-like-a-pragma-function-refused",
        source_path="matview/binding/_sqlite.py",
        original="if t is not None and str(t).lower() not in kinds and _reads_database_state(str(t))",
        replacement="if t is not None and _reads_database_state(str(t))",
        target_test="test_sqlite_name_resolution.StateReadingSourceTests.test_a_table_named_like_a_pragma_function_is_an_ordinary_source",
    ),
    Mutant(
        name="sqlite-double-quoted-string-not-refused",
        source_path="matview/dialects/sqlite.py",
        original='word.args.get("quoted") and ascii_fold(word.name) not in named:',
        replacement='word.args.get("quoted") and False:',
        target_test="test_sqlite_name_resolution.DoubleQuotedStringTests.test_a_double_quoted_string_literal_is_refused_with_the_single_quoted_remedy",
    ),
    Mutant(
        name="sqlite-double-quoted-word-matches-a-column-by-unicode-case",
        source_path="matview/dialects/sqlite.py",
        original="            named.update(ascii_fold(column) for column in read.columns)\n",
        replacement="            named.update(column.lower() for column in read.columns)\n",
        target_test="test_sqlite_name_resolution.DoubleQuotedStringTests.test_a_double_quoted_word_differing_only_in_non_ascii_case_from_a_column_is_a_string",
    ),
    Mutant(
        name="sqlite-double-quoted-word-folded-by-unicode-case",
        source_path="matview/dialects/sqlite.py",
        original='word.args.get("quoted") and ascii_fold(word.name) not in named:',
        replacement='word.args.get("quoted") and word.name.lower() not in named:',
        target_test="test_sqlite_name_resolution.DoubleQuotedStringTests.test_a_double_quoted_word_differing_only_in_non_ascii_case_from_a_column_is_a_string",
    ),
    Mutant(
        name="sqlite-double-quoted-alias-refused",
        source_path="matview/dialects/sqlite.py",
        original='        named.update(ascii_fold(alias.alias) for alias in root.find_all(sqlglot_exp.Alias))\n',
        replacement='',
        target_test="test_sqlite_name_resolution.DoubleQuotedStringTests.test_double_quoted_names_stay_identifiers",
    ),
    Mutant(
        name="sqlite-double-quoted-cte-column-list-refused",
        source_path="matview/dialects/sqlite.py",
        original='        named.update(\n            ascii_fold(column.name) for table_alias in root.find_all(sqlglot_exp.TableAlias) for column in table_alias.columns\n        )\n',
        replacement='',
        target_test="test_sqlite_name_resolution.DoubleQuotedStringTests.test_double_quoted_names_stay_identifiers",
    ),
    Mutant(
        name="sqlite-double-quoted-implicit-rowid-refused",
        source_path="matview/dialects/sqlite.py",
        original='        named = {"rowid", "oid", "_rowid_"}\n',
        replacement='        named = set()\n',
        target_test="test_sqlite_name_resolution.DoubleQuotedStringTests.test_double_quoted_names_stay_identifiers",
    ),
    Mutant(
        name="sqlite-double-quoted-string-over-a-cte-not-refused",
        source_path="matview/dialects/sqlite.py",
        original='            if ascii_fold(table.name) in cte_names:\n                continue\n',
        replacement='',
        target_test="test_sqlite_name_resolution.DoubleQuotedStringTests.test_a_double_quoted_string_literal_is_refused_with_the_single_quoted_remedy",
    ),
    Mutant(
        name="drift-ignores-triggers-on-a-renamed-table",
        source_path="matview/manager.py",
        original="return trigger_drift.get(view_name) or self._trigger_relation_mismatch(plan)",
        replacement="return trigger_drift.get(view_name)",
        target_test="test_sqlite_schema_lifecycle.RepairAfterTableSwapTests.test_repair_view_moves_the_triggers_to_the_table_now_named_as_the_source",
    ),
    Mutant(
        name="sync-views-ignores-triggers-on-a-renamed-table",
        source_path="matview/manager.py",
        original="elif (drift := self._trigger_drift_of(v_name, plan, trigger_drift)) is not None:\n                # Same definition",
        replacement="elif (drift := trigger_drift.get(v_name)) is not None:\n                # Same definition",
        target_test="test_sqlite_schema_lifecycle.RepairAfterTableSwapTests.test_sync_views_reports_the_swap_like_check_schema_drift",
    ),
    Mutant(
        name="apply-schema-ddl-leaves-drifted-views-unrepaired",
        source_path="matview/manager.py",
        original="if view_status in self._SYNC_OUTCOMES:",
        replacement="if True:",
        target_test="test_sqlite_schema_lifecycle.ApplySchemaDdlTests.test_a_table_swap_is_resynchronized",
    ),
    Mutant(
        name="apply-schema-ddl-repairs-an-unfinished-backfill",
        source_path="matview/manager.py",
        original='"unchanged", "dropped", "backfill_incomplete"})',
        replacement='"unchanged", "dropped"})',
        target_test="test_sqlite_schema_lifecycle.ApplySchemaDdlTests.test_an_unfinished_backfill_is_not_completed_by_unrelated_ddl",
    ),
    Mutant(
        name="sqlite-select-star-stored-expanded",
        source_path="matview/planner.py",
        original="(v.original_select_sql or v.raw_select_sql) if self.dialect == Dialect.SQLITE else v.original_select_sql",
        replacement="v.original_select_sql",
        target_test="test_sqlite_schema_lifecycle.SelectStarFollowsAddColumnTests.test_repair_view_expands_the_star_again",
    ),
    Mutant(
        name="sqlite-application-function-note-not-emitted",
        source_path="matview/planner.py",
        original="if self.dialect != Dialect.SQLITE or not functions:",
        replacement="if True:",
        target_test="test_native_function_classification.SqliteApplicationFunctionDeterminismTests.test_every_writer_connection_must_define_the_application_functions_a_view_calls",
    ),
    Mutant(
        name="sqlite-built-in-function-announced-as-application-function",
        source_path="matview/native_functions.py",
        original="        if int(r[1]) == 0\n    }))",
        replacement="        if True\n    }))",
        target_test="test_native_function_classification.SqliteApplicationFunctionDeterminismTests.test_a_view_over_built_in_functions_only_announces_nothing",
    ),
    Mutant(
        name="sqlite-application-functions-lost-on-the-spec-copy",
        source_path="matview/manager.py",
        original="            application_functions=view_sql_or_spec.application_functions,\n",
        replacement="",
        target_test="test_native_function_classification.SqliteApplicationFunctionDeterminismTests.test_a_classified_spec_compiled_offline_with_indexes_keeps_its_application_functions",
    ),
    Mutant(
        name="apply-schema-ddl-stops-at-the-first-failed-repair",
        source_path="matview/manager.py",
        original='                    f"call repair_view({view_name!r})"\n                )\n',
        replacement='                    f"call repair_view({view_name!r})"\n                )\n                break\n',
        target_test="test_sqlite_schema_lifecycle.FailingRepairTests.test_every_view_is_attempted_and_the_error_names_the_ones_still_drifted",
    ),
    Mutant(
        name="apply-schema-ddl-repairs-a-drifted-unfinished-backfill",
        source_path="matview/manager.py",
        original="        if self._is_backfill_incomplete(entry):\n            return (\n                f\"its backfill is unfinished",
        replacement="        if False:\n            return (\n                f\"its backfill is unfinished",
        target_test="test_sqlite_schema_lifecycle.ApplySchemaDdlTests.test_an_unfinished_backfill_the_ddl_also_drifted_is_left_unpopulated_and_reported",
    ),
    Mutant(
        name="sqlite-application-aggregate-remedy-names-create-function",
        source_path="matview/planner.py",
        original='"aggregate": "create_aggregate(name, narg, aggregate_class)",',
        replacement='"aggregate": "create_function(name, narg, func, deterministic=True)",',
        target_test="test_native_function_classification.SqliteApplicationFunctionDeterminismTests.test_the_remedy_names_the_registration_call_of_each_kind_of_function",
    ),
    Mutant(
        name="sqlite-application-aggregate-classified-as-scalar",
        source_path="matview/native_functions.py",
        original='{"s": "scalar", "a": "aggregate", "w": "window"}',
        replacement='{"s": "scalar", "a": "scalar", "w": "window"}',
        target_test="test_native_function_classification.SqliteApplicationFunctionDeterminismTests.test_the_remedy_names_the_registration_call_of_each_kind_of_function",
    ),
    # MySQL reader view: a merged derived-table read (index access, writes refused); MariaDB keeps TEMPTABLE.
    Mutant(
        name="emitters-mysql-reader-view-materializes-the-store",
        source_path="matview/dialects/emitters.py",
        original="        return not self.engine_version.is_mariadb\n",
        replacement="        return False\n",
        target_test="test_matview_sync.TestGeneratorAndManagerCodePaths.test_04_engine_limitations_warnings_and_errors",
    ),
    Mutant(
        name="emitters-mariadb-reader-view-reads-a-derived-table",
        source_path="matview/dialects/emitters.py",
        original="        return not self.engine_version.is_mariadb\n",
        replacement="        return True\n",
        target_test="test_matview_sync.TestGeneratorAndManagerCodePaths.test_04_engine_limitations_warnings_and_errors",
    ),
    Mutant(
        name="emitters-mysql-bag-reader-view-reads-the-plain-store",
        source_path="matview/dialects/emitters.py",
        original=(
            'create_head, source, guard = "CREATE VIEW", f"(SELECT * FROM {q_mv_table}) AS {q_mv_table}", ""'
        ),
        replacement='create_head, source, guard = "CREATE VIEW", q_mv_table, ""',
        target_test="test_p0_pk_swap_and_collation.TestFinding6PkSwapAndShift.test_bag_projection_reader_view_codegen_postgres_and_mysql",
    ),
    Mutant(
        name="sql-frontend-derived-source-reads-the-plain-table",
        source_path="matview/sql_frontend.py",
        original="    if derived_source:\n",
        replacement="    if derived_source and False:\n",
        target_test="test_matview_sync.TestGeneratorAndManagerCodePaths.test_04_engine_limitations_warnings_and_errors",
    ),
    Mutant(
        name='sqlite-integer-argument-case-branches-not-checked',
        source_path='matview/planner.py',
        original='            return all(\n                r is None or isinstance(r, sqlglot_exp.Null) or self._sqlite_provably_integer(r, root, seen)\n                for r in results\n            )\n',
        replacement='            return True\n',
        target_test='test_sqlite_integer_provability.TestUnprovableArgumentsStayRefused.test_unprovable_arguments_are_still_refused_as_float',
    ),
    Mutant(
        name='sqlite-integer-argument-rowid-alias-not-recognized',
        source_path='matview/planner.py',
        original='            if declared.is_rowid_alias:\n                return True\n',
        replacement='            if declared.is_rowid_alias and False:\n                return True\n',
        target_test='test_sqlite_integer_provability.TestProvablyIntegerArgumentsRegister.test_provably_integer_arguments_register_and_equal_the_live_view',
    ),
    Mutant(
        name='sqlite-integer-argument-any-primary-key-read-as-rowid-alias',
        source_path='matview/planner.py',
        original='            if declared.is_rowid_alias:\n                return True\n',
        replacement='            if declared.is_rowid_alias or declared.primary_key:\n                return True\n',
        target_test='test_sqlite_integer_provability.TestUnprovableArgumentsStayRefused.test_unprovable_arguments_are_still_refused_as_float',
    ),
    Mutant(
        name='sqlite-integer-argument-unlocated-derived-column-accepted',
        source_path='matview/planner.py',
        original='        return outputs is not None and all(\n',
        replacement='        return outputs is None or all(\n',
        target_test='test_sqlite_integer_provability.TestUnprovableArgumentsStayRefused.test_unprovable_arguments_are_still_refused_as_float',
    ),
    Mutant(
        name='sqlite-integer-argument-arithmetic-accepted',
        source_path='matview/planner.py',
        original='        if isinstance(arg, self._SQLITE_INTEGER_OPERATORS):\n',
        replacement='        if isinstance(arg, (sqlglot_exp.Binary, *self._SQLITE_INTEGER_OPERATORS)):\n',
        target_test='test_sqlite_integer_provability.TestUnprovableArgumentsStayRefused.test_unprovable_arguments_are_still_refused_as_float',
    ),
    Mutant(
        name='sqlite-integer-argument-main-qualifier-read-as-another-schema',
        source_path='matview/planner.py',
        original='                elif db is None or ascii_fold(db.name) == "main":\n',
        replacement='                elif db is None:\n',
        target_test='test_sqlite_integer_provability.TestProvablyIntegerArgumentsRegister.test_strict_table_with_schema_qualifier_keeps_its_integer_typing',
    ),
    Mutant(
        name='sqlite-integer-argument-generated-expression-not-checked',
        source_path='matview/planner.py',
        original='                return id(declared) not in seen and self._sqlite_generated_is_integer(source, declared, seen)\n',
        replacement='                return True\n',
        target_test='test_sqlite_integer_provability.TestGeneratedColumns.test_generated_column_with_an_unprovable_expression_or_another_affinity_is_refused',
    ),
    Mutant(
        name='sqlite-integer-argument-generated-affinity-not-checked',
        source_path='matview/planner.py',
        original='            if norm_type(declared.data_type) not in ("INT", "INTEGER"):\n                return False  # another affinity converts an integer (REAL, TEXT) or none is applied\n',
        replacement='',
        target_test='test_sqlite_integer_provability.TestGeneratedColumns.test_generated_column_with_an_unprovable_expression_or_another_affinity_is_refused',
    ),
    Mutant(
        name='sqlite-integer-argument-non-strict-column-accepted',
        source_path='matview/planner.py',
        original='            return source.strict\n',
        replacement='            return True\n',
        target_test='test_sqlite_integer_provability.TestUnprovableArgumentsStayRefused.test_unprovable_arguments_are_still_refused_as_float',
    ),
    Mutant(
        name='sqlite-float-refusal-message-claims-floats-are-accumulated',
        source_path='matview/planner.py',
        original='            "accumulate(s) floating-point values" if self.dialect != Dialect.SQLITE else\n',
        replacement='            "accumulate(s) floating-point values" if True else\n',
        target_test='test_sqlite_integer_provability.TestRefusalWording.test_refusal_message_names_the_missing_proof_and_leads_with_strict',
    ),
    Mutant(
        name='sqlite-float-remedy-schema-change-printed-when-it-covers-only-some-calls',
        source_path='matview/planner.py',
        original='            if ts is None or not self._sqlite_sum_call(fn):\n                return out\n',
        replacement='            if ts is None or not self._sqlite_sum_call(fn):\n                continue\n',
        target_test='test_sqlite_integer_provability.TestPrintedRemediesRegister.test_every_printed_remedy_registers_and_equals_the_live_view',
    ),
    Mutant(
        name='sqlite-float-remedies-not-ordered-by-fidelity',
        source_path='matview/planner.py',
        original='            return [r for r in own if r["kind"] == "schema_change"] + [\n                r for r in own if r["kind"] != "schema_change"\n            ] + remedies\n',
        replacement='            return remedies + own\n',
        target_test='test_sqlite_integer_provability.TestPrintedRemediesRegister.test_every_printed_remedy_registers_and_equals_the_live_view',
    ),
    Mutant(
        name='sqlite-writer-refusal-names-the-internal-api',
        source_path='matview/dialects/emitters.py',
        original='_SQLITE_WRITER_REFUSAL = "matview: write refused: PRAGMA recursive_triggers = ON is required (REPLACE conflicts)"\n',
        replacement='_SQLITE_WRITER_REFUSAL = "matview: write refused: run configure_sqlite_connection() (REPLACE conflicts)"\n',
        target_test='test_sqlite_writer_connections.WriterInitializerTests.test_uninitialized_writer_is_refused_on_every_conflict_path',
    ),
    Mutant(
        name='sqlite-cte-name-shadows-a-schema-qualified-table',
        source_path='matview/sql_frontend.py',
        original='scope_ctes=frozenset() if node.args.get("db") else scope_ctes)',
        replacement='scope_ctes=scope_ctes)',
        target_test='test_sqlite_from_shapes.SqliteFromShapeTests.test_schema_qualified_table_inside_a_cte_of_the_same_name_is_the_table',
    ),
    Mutant(
        name='sqlite-parenthesized-plain-view-keeps-its-parentheses',
        source_path='matview/sql_frontend.py',
        original='if isinstance(wrapper, sqlglot_exp.Subquery) and wrapper.this is node and not wrapper.args.get("alias"):',
        replacement='if False:',
        target_test='test_sqlite_from_shapes.SqliteFromShapeTests.test_parenthesized_plain_view_is_inlined_like_a_bare_one',
    ),
    Mutant(
        name='sqlite-qualified-star-over-a-join-not-refused',
        source_path='matview/dialects/sqlite.py',
        original='        if any(isinstance(s, sqlglot_exp.Column) for s in stars):\n',
        replacement='        if False:\n',
        target_test='test_sqlite_from_shapes.SqliteFromShapeTests.test_star_that_cannot_be_stored_is_refused_and_the_listed_columns_register',
    ),
    Mutant(
        name='sqlite-star-over-a-non-table-source-not-refused',
        source_path='matview/dialects/sqlite.py',
        original='        elif any(ts is None for ts in schemas):\n',
        replacement='        elif False:\n',
        target_test='test_sqlite_from_shapes.SqliteFromShapeTests.test_star_that_cannot_be_stored_is_refused_and_the_listed_columns_register',
    ),
    Mutant(
        name='sqlite-star-over-tables-sharing-a-column-name-not-refused',
        source_path='matview/dialects/sqlite.py',
        original='            shared = sorted(n for n, k in counts.items() if k > 1)\n',
        replacement='            shared = []\n',
        target_test='test_sqlite_from_shapes.SqliteFromShapeTests.test_star_that_cannot_be_stored_is_refused_and_the_listed_columns_register',
    ),
    Mutant(
        name='sqlite-cte-name-visible-outside-the-scope-that-declares-it',
        source_path='matview/planner.py',
        original='                    return (None,) if unusable else (found[0].this,)\n            node = node.parent\n        return None\n',
        replacement='                    return (None,) if unusable else (found[0].this,)\n            node = node.parent\n        for c in table.root().find_all(sqlglot_exp.CTE):\n            if (c.alias or "").lower() == name:\n                return (c.this,)\n        return None\n',
        target_test='test_sqlite_integer_provability.TestLexicalCteScope.test_cte_declared_in_a_nested_scope_does_not_hide_the_table_outside_it',
    ),
    Mutant(
        name='sqlite-qualified-star-in-a-derived-body-not-recognised',
        source_path='matview/planner.py',
        original='            or (isinstance(p.unalias(), sqlglot_exp.Column) and isinstance(p.unalias().this, sqlglot_exp.Star))\n',
        replacement='            or False\n',
        target_test='test_sqlite_integer_provability.TestLexicalCteScope.test_star_projecting_set_operation_body_does_not_hide_a_real_column',
    ),
    Mutant(
        name='sqlite-star-using-column-counted-as-shared',
        source_path='matview/dialects/sqlite.py',
        original='                        collapsed = {ascii_fold(u.name) for u in join.args["using"]}\n',
        replacement='                        collapsed = set()\n',
        target_test='test_sqlite_from_shapes.SqliteFromShapeTests.test_star_over_a_join_collapses_the_using_and_natural_columns_and_registers',
    ),
    Mutant(
        name='sqlite-star-natural-column-counted-as-shared',
        source_path='matview/dialects/sqlite.py',
        original='                        collapsed = set(counts)\n',
        replacement='                        collapsed = set()\n',
        target_test='test_sqlite_from_shapes.SqliteFromShapeTests.test_star_over_a_join_collapses_the_using_and_natural_columns_and_registers',
    ),
    Mutant(
        name='sqlite-star-collapses-every-shared-name',
        source_path='matview/dialects/sqlite.py',
        original='                    elif str(join.args.get("method") or "").upper() == "NATURAL":\n',
        replacement='                    else:\n',
        target_test='test_sqlite_from_shapes.SqliteFromShapeTests.test_star_over_a_join_still_refuses_the_shared_names_that_using_does_not_collapse',
    ),
    Mutant(
        name='sqlite-builtin-trusted-without-a-function-catalog',
        source_path='matview/planner.py',
        original='        if not builtins or self._sqlite_user_source(node) is None:\n            return False\n',
        replacement='        if not builtins or self._sqlite_user_source(node) is None:\n            builtins = tuple(self._SQLITE_BUILTIN_CALLS)\n',
        target_test='test_sqlite_integer_provability.TestNameAndFunctionResolution.test_offline_generation_assumes_no_built_in_to_be_the_one_that_runs',
    ),
    Mutant(
        name='sqlite-like-operator-trusted-despite-a-replacement',
        source_path='matview/planner.py',
        original='        if type(arg) in self._SQLITE_OPERATOR_FUNCTIONS:\n            return self._sqlite_builtin_runs(arg)\n',
        replacement='        if type(arg) in self._SQLITE_OPERATOR_FUNCTIONS:\n            return True\n',
        target_test='test_sqlite_integer_provability.TestNameAndFunctionResolution.test_application_function_replacing_a_built_in_is_not_trusted',
    ),
    Mutant(
        name='sqlite-built-in-call-trusted-despite-a-replacement',
        source_path='matview/planner.py',
        original='        if not isinstance(arg, sqlglot_exp.Func) or not self._sqlite_builtin_runs(arg):\n',
        replacement='        if not isinstance(arg, sqlglot_exp.Func):\n',
        target_test='test_sqlite_integer_provability.TestNameAndFunctionResolution.test_application_function_replacing_a_built_in_is_not_trusted',
    ),
    Mutant(
        name='sqlite-built-in-call-blocked-by-an-unrelated-replacement',
        source_path='matview/native_functions.py',
        original='    return tuple(sorted(builtin - application))\n',
        replacement='    return tuple(sorted(builtin)) if not application else ()\n',
        target_test='test_sqlite_integer_provability.TestNameAndFunctionResolution.test_application_functions_that_replace_other_built_ins_do_not_block_the_view',
    ),
    Mutant(
        name='sqlite-true-false-always-literals',
        source_path='matview/planner.py',
        original='            return self._sqlite_boolean_is_literal(root)\n',
        replacement='            return True\n',
        target_test='test_sqlite_integer_provability.TestNameAndFunctionResolution.test_true_and_false_are_literals_only_where_no_column_has_that_name',
    ),
    Mutant(
        name='sqlite-true-false-never-literals',
        source_path='matview/planner.py',
        original='        return not keywords & set(named)\n',
        replacement='        return False\n',
        target_test='test_sqlite_integer_provability.TestNameAndFunctionResolution.test_true_and_false_stay_literals_when_a_column_is_named_otherwise',
    ),
    Mutant(
        name='sqlite-alias-named-true-ignored',
        source_path='matview/planner.py',
        original='        return not keywords & set(named)\n',
        replacement='        return True\n',
        target_test='test_sqlite_integer_provability.TestNameAndFunctionResolution.test_true_and_false_are_columns_where_an_alias_or_a_column_list_names_them',
    ),
    Mutant(
        name='sqlite-cte-name-folded-beyond-ascii',
        source_path='matview/planner.py',
        original='ascii_fold(c.alias or "") == name]',
        replacement='(c.alias or "").lower() == name]',
        target_test='test_sqlite_integer_provability.TestNameAndFunctionResolution.test_a_cte_named_like_a_table_up_to_non_ascii_case_is_not_the_table',
    ),
    Mutant(
        name='sqlite-cte-column-list-ignored',
        source_path='matview/planner.py',
        original='                    unusable = len(found) > 1 or found[0].args["alias"].columns or with_node.args.get("recursive")\n',
        replacement='                    unusable = len(found) > 1 or with_node.args.get("recursive")\n',
        target_test='test_sqlite_integer_provability.TestNameAndFunctionResolution.test_a_column_list_renames_the_columns_of_a_cte_by_position',
    ),
    Mutant(
        name='sqlite-call-name-taken-from-the-sqlglot-class',
        source_path='matview/planner.py',
        original='        if written is None or written not in builtins:\n            return False\n        return type(node) in self._SQLITE_BUILTIN_CALLS.get(written, ())\n',
        replacement='        written = node.sql_name().upper()\n        if written not in builtins:\n            return False\n        return True\n',
        target_test='test_sqlite_integer_provability.TestApplicationFunctionsUnderEveryName.test_an_application_function_under_any_such_name_never_diverges_from_the_live_view',
    ),
    Mutant(
        name='sqlite-written-name-not-checked-against-the-catalog',
        source_path='matview/planner.py',
        original='        if written is None or written not in builtins:\n            return False\n        return type(node) in self._SQLITE_BUILTIN_CALLS.get(written, ())\n',
        replacement='        if written is None:\n            return False\n        return type(node) in self._SQLITE_BUILTIN_CALLS.get(written, ())\n',
        target_test='test_sqlite_integer_provability.TestNameAndFunctionResolution.test_application_function_replacing_a_built_in_is_not_trusted',
    ),
    Mutant(
        name='sqlite-rewritten-text-trusted-whatever-its-calls',
        source_path='matview/planner.py',
        original='        return self._sqlite_trusted_call_tokens(self.view.raw_select_sql) == self._sqlite_trusted_call_tokens(user_sql)\n',
        replacement='        return True\n',
        target_test='test_sqlite_integer_provability.TestApplicationFunctionsUnderEveryName.test_text_that_matview_rewrote_names_the_users_calls_only_while_every_trusted_name_keeps_its_count',
    ),
    Mutant(
        name='sqlite-generated-column-text-trusted-by-name',
        source_path='matview/planner.py',
        original="        # (the stored expression is rendered by sqlglot, not the user's text: no call is trusted by name in it)\n",
        replacement='        expr.meta["source_sql"] = column.generation_expr\n',
        target_test='test_sqlite_integer_provability.TestApplicationFunctionsUnderEveryName.test_a_call_inside_a_generated_column_is_not_trusted_by_name',
    ),
    Mutant(
        name='sqlite-view-without-a-base-table-not-refused',
        source_path='matview/planner.py',
        original='        if not v.referenced_tables:\n            raise UnsupportedMaterializedViewError(\n',
        replacement='        if False:\n            raise UnsupportedMaterializedViewError(\n',
        target_test='test_sqlite_from_shapes.SqliteFromShapeTests.test_view_that_reads_no_base_table_is_refused_with_a_remedy_that_registers',
    ),
    # PostgreSQL identifier case (fold what the user wrote once, quote the catalog spelling).
    Mutant(
        name="pg-fold-also-rewrites-quoted-identifiers",
        source_path="matview/sql_frontend.py",
        original='if ident.args.get("quoted") or start is None or end is None or not _has_ascii_upper(name):\n            continue\n        if sql[start : end + 1] == name:\n',
        replacement='if start is None or end is None or not _has_ascii_upper(name):\n            continue\n        if True:\n',
        target_test="test_p1_quote_identifiers.TestPostgresIdentifierCase.test_unquoted_identifiers_fold_and_everything_else_is_kept",
    ),
    Mutant(
        name="pg-upper-case-name-emitted-unquoted",
        source_path="matview/sql_frontend.py",
        original='        or (dialect == Dialect.POSTGRES and _has_ascii_upper(raw))\n',
        replacement='        or False\n',
        target_test="test_p1_quote_identifiers.TestPostgresIdentifierCase.test_names_with_upper_case_are_quoted_and_other_dialects_are_unchanged",
    ),
    Mutant(
        name="pg-generated-object-names-keep-upper-case",
        source_path="matview/dialects/base.py",
        original='            or (self.dialect == Dialect.POSTGRES and any("A" <= ch <= "Z" for ch in stem))\n',
        replacement='            or False\n',
        target_test="test_p1_quote_identifiers.TestPostgresIdentifierCase.test_view_and_column_case_reach_the_generated_code_exactly",
    ),
    Mutant(
        name="pg-schema-text-not-folded",
        source_path="matview/sql_frontend.py",
        original='        if eff_dialect == Dialect.POSTGRES:\n            raw_stmt_s = fold_postgres_unquoted_identifiers(raw_stmt_s)\n',
        replacement='        if False:\n            raw_stmt_s = fold_postgres_unquoted_identifiers(raw_stmt_s)\n',
        target_test="test_p1_quote_identifiers.TestPostgresIdentifierCase.test_view_and_column_case_reach_the_generated_code_exactly",
    ),
    Mutant(
        name="pg-view-text-not-folded",
        source_path="matview/sql_frontend.py",
        original='        clean = fold_postgres_unquoted_identifiers(clean)\n',
        replacement='        clean = clean\n',
        target_test="test_p1_quote_identifiers.TestPostgresIdentifierCase.test_view_and_column_case_reach_the_generated_code_exactly",
    ),
    Mutant(
        name="pg-columns-differing-only-in-case-not-refused",
        source_path="matview/planner.py",
        original='            self._refuse_read_columns_differing_only_in_case()\n',
        replacement='            pass\n',
        target_test="test_p1_quote_identifiers.TestPostgresIdentifierCase.test_a_view_reading_a_twin_column_is_refused_with_a_remedy",
    ),
    # GROUP BY the primary key with items over non-key columns (algebraic delta carries only functions of the key).
    Mutant(
        name="single-table-algebraic-ignores-items-over-non-key-columns",
        source_path="matview/planner.py",
        original='        if not self._non_aggregate_items_follow_group_columns():\n            return False\n\n        allowed_aggs = {',
        replacement='        allowed_aggs = {',
        target_test="test_p1_engine_codegen.TestGroupByKeyDeterminingNonKeyColumns.test_routing_follows_the_key_columns",
    ),
    Mutant(
        name="join-algebraic-ignores-items-over-non-key-columns",
        source_path="matview/planner.py",
        original='        if not self._non_aggregate_items_follow_group_columns():\n            return False\n\n        # Only INNER JOIN',
        replacement='        # Only INNER JOIN',
        target_test="test_p1_engine_codegen.TestGroupByKeyDeterminingNonKeyColumns.test_routing_follows_the_key_columns",
    ),
    Mutant(
        name="group-column-comparison-accepts-any-column",
        source_path="matview/planner.py",
        original='                if not any(\n                    n == col.name.lower() and (not col.table or not q or q == col.table.lower()) for q, n in group_cols\n                ):\n',
        replacement='                if not any(\n                    True and (not col.table or not q or q == col.table.lower()) for q, n in group_cols\n                ):\n',
        target_test="test_p1_engine_codegen.TestGroupByKeyDeterminingNonKeyColumns.test_routing_follows_the_key_columns",
    ),
    Mutant(
        name="group-column-comparison-ignores-the-qualifier",
        source_path="matview/planner.py",
        original='                if not any(\n                    n == col.name.lower() and (not col.table or not q or q == col.table.lower()) for q, n in group_cols\n                ):\n',
        replacement='                if not any(\n                    n == col.name.lower() for q, n in group_cols\n                ):\n',
        target_test="test_p1_engine_codegen.TestGroupByKeyDeterminingNonKeyColumns.test_routing_follows_the_key_columns",
    ),
    Mutant(
        name="primary-key-group-still-refuses-ungrouped-column",
        source_path="matview/planner.py",
        original='                            and not key_determines_row\n',
        replacement='',
        target_test="test_p1_engine_codegen.TestGroupByKeyDeterminingNonKeyColumns.test_routing_follows_the_key_columns",
    ),
    Mutant(
        name="group-columns-taken-from-non-injective-group-expressions",
        source_path="matview/planner.py",
        original='            if isinstance(node, sqlglot_exp.Column):\n                group_cols.update(_column_refs(node))\n',
        replacement='            group_cols.update(_column_refs(node))\n',
        target_test="test_p1_engine_codegen.TestGroupByKeyDeterminingNonKeyColumns.test_routing_follows_the_key_columns",
    ),
    Mutant(
        name="items-checked-before-aggregates-are-split-out",
        source_path="matview/planner.py",
        original='for it in (*self.view.select_items, *self._working_select_items):',
        replacement='for it in self._working_select_items:',
        target_test="test_p1_engine_codegen.TestGroupByKeyDeterminingNonKeyColumns.test_routing_follows_the_key_columns",
    ),
    Mutant(
        name="pg-user-index-columns-not-folded",
        source_path="matview/sql_frontend.py",
        original='    if dialect != Dialect.POSTGRES or not fragment:\n        return fragment\n',
        replacement='    return fragment\n',
        target_test="test_p1_quote_identifiers.TestPostgresIdentifierCase.test_user_index_specs_fold_unquoted_names_like_the_view_text",
    ),
    Mutant(
        name="pg-case-collision-refuses-views-that-read-neither-spelling",
        source_path="matview/planner.py",
        original='if len(spellings) > 1 and (rel.lower() in stars or fold in reads.get(rel.lower(), ())):',
        replacement='if len(spellings) > 1:',
        target_test="test_p1_quote_identifiers.TestPostgresIdentifierCase.test_a_view_reading_no_twin_column_is_not_refused",
    ),
    Mutant(
        name="generated-helper-names-keep-the-alias-case",
        source_path="matview/sql_frontend.py",
        original='    return ascii_fold(cleaned.strip("_")) or "col"\n',
        replacement='    return cleaned.strip("_") or "col"\n',
        target_test="test_p1_quote_identifiers.TestMixedCaseAliasesAcrossStrategies.test_generated_postgres_names_are_lower_case_and_spelled_one_way",
    ),
    Mutant(
        name="distinct-over-a-grouped-query-recomputed-per-group",
        source_path="matview/planner.py",
        original='            # Per-group recompute does not de-duplicate rows of different groups.\n            and (not v.has_top_level_distinct or self._distinct_keeps_group_key())\n',
        replacement='',
        target_test="test_p1_engine_codegen.TestDistinctOverGroupedQueries.test_routing",
    ),
    Mutant(
        name="distinct-group-key-check-accepts-any-select-list",
        source_path="matview/planner.py",
        original='            if not any(_same_group_expr(group, item) for item in items):\n                return False\n',
        replacement='',
        target_test="test_p1_engine_codegen.TestDistinctOverGroupedQueries.test_routing",
    ),
    Mutant(
        name="group-expression-parentheses-not-unwrapped",
        source_path="matview/planner.py",
        original='    while isinstance(node, (sqlglot_exp.Collate, sqlglot_exp.Paren)):\n        node = node.this\n    return node\n',
        replacement='    while isinstance(node, sqlglot_exp.Collate):\n        node = node.this\n    return node\n',
        target_test="test_p1_engine_codegen.TestGroupExpressionSpelling.test_parenthesised_and_collated_group_expressions_stay_algebraic",
    ),
    Mutant(
        name="pg-user-view-name-not-folded",
        source_path="matview/manager.py",
        original='        folded = self._resolve_catalog_name(ascii_fold(name), catalog)\n        return folded if folded in catalog else self._resolve_catalog_name(name, catalog)\n',
        replacement='        return self._resolve_catalog_name(name, catalog)\n',
        target_test="test_p1_quote_identifiers.TestUserViewNameResolution.test_postgres_names_resolve_like_the_server_reads_them",
    ),
    Mutant(
        name="pg-quoted-user-view-name-not-exact",
        source_path="matview/manager.py",
        original='        if len(name) >= 2 and name[0] == name[-1] == \'"\':\n            return self._resolve_catalog_name(name[1:-1].replace(\'""\', \'"\'), catalog)\n',
        replacement='',
        target_test="test_p1_quote_identifiers.TestUserViewNameResolution.test_postgres_names_resolve_like_the_server_reads_them",
    ),
    Mutant(
        name="pg-view-reference-not-quoted",
        source_path="matview/manager.py",
        original='        return \'"\' + catalog_name.replace(\'"\', \'""\') + \'"\'\n',
        replacement='        return catalog_name\n',
        target_test="test_p1_quote_identifiers.TestUserViewNameResolution.test_view_reference_names_exactly_the_registered_view",
    ),
    Mutant(
        name="twin-refusal-counts-count-star-as-a-read",
        source_path="matview/planner.py",
        original='        elif isinstance(parent, sqlglot_exp.Select):  # SELECT *\n            stars |= set(aliases.get(id(parent), {}).values())\n',
        replacement='        else:\n            stars |= {t for named in scopes(star) for t in named.values()}\n',
        target_test="test_p1_quote_identifiers.TestPostgresIdentifierCase.test_a_view_reading_no_twin_column_is_not_refused",
    ),
    Mutant(
        name="twin-refusal-attributes-a-qualified-column-to-every-table",
        source_path="matview/planner.py",
        original='                if qualifier in named:\n                    return {named[qualifier]}\n',
        replacement='                if qualifier in named:\n                    return set(named.values())\n',
        target_test="test_p1_quote_identifiers.TestPostgresIdentifierCase.test_a_view_reading_no_twin_column_is_not_refused",
    ),
    Mutant(
        name="twin-refusal-ignores-unqualified-columns",
        source_path="matview/planner.py",
        original='                if found:\n                    return found\n',
        replacement='                if found:\n                    pass\n',
        target_test="test_p1_quote_identifiers.TestPostgresIdentifierCase.test_a_view_reading_a_twin_column_is_refused_with_a_remedy",
    ),
    Mutant(
        name="twin-refusal-ignores-an-alias-star",
        source_path="matview/planner.py",
        original='            stars |= owners_of(parent.table.lower(), None, star)\n',
        replacement='            pass\n',
        target_test="test_p1_quote_identifiers.TestPostgresIdentifierCase.test_a_view_reading_a_twin_column_is_refused_with_a_remedy",
    ),
    Mutant(
        name="distinct-collated-select-item-taken-for-the-group-key",
        source_path="matview/planner.py",
        original='    while isinstance(a, sqlglot_exp.Paren):\n        a = a.this\n    while isinstance(b, sqlglot_exp.Paren):\n        b = b.this\n',
        replacement='    while isinstance(a, (sqlglot_exp.Paren, sqlglot_exp.Collate)):\n        a = a.this\n    while isinstance(b, (sqlglot_exp.Paren, sqlglot_exp.Collate)):\n        b = b.this\n',
        target_test="test_p1_engine_codegen.TestDistinctOverGroupedQueries.test_a_collated_select_item_is_not_the_group_key",
    ),
    Mutant(
        name="group-expression-match-reads-the-qualifier-as-part-of-the-expression",
        source_path="matview/planner.py",
        original="    return bare_a == bare_b\n",
        replacement="    return False\n",
        target_test="test_p1_engine_codegen.TestGroupExpressionSpelling.test_parenthesised_and_collated_group_expressions_stay_algebraic",
    ),
    # PostgreSQL drift that no trigger sees (matview/binding/_pg_evidence.py, manager._views_over_changed_relations).
    Mutant(
        name="pg-evidence-fixed-search-path-not-set",
        source_path="matview/binding/_pg_evidence.py",
        original="    cur.execute(set_path, (_FIXED_SEARCH_PATH,))\n",
        replacement="",
        target_test="test_engine_dependencies.PostgresEvidenceContractTests.test_the_lines_are_read_under_a_fixed_path_that_is_then_put_back",
    ),
    Mutant(
        name="pg-evidence-search-path-not-restored",
        source_path="matview/binding/_pg_evidence.py",
        original="    cur.execute(set_path, (caller_path,))\n    return lines",
        replacement="    return lines",
        target_test="test_engine_dependencies.PostgresEvidenceContractTests.test_the_lines_are_read_under_a_fixed_path_that_is_then_put_back",
    ),
    Mutant(
        name="pg-evidence-dependent-types-not-seeded",
        source_path="matview/binding/_pg_evidence.py",
        original="            seed.update(int(t) for t in dependent_types)\n",
        replacement="            pass\n",
        target_test="test_engine_dependencies.PostgresEvidenceContractTests.test_the_types_a_function_depends_on_seed_the_enum_lookup",
    ),
    Mutant(
        name="pg-evidence-enum-lookup-without-subject",
        source_path="matview/binding/_pg_evidence.py",
        original="    if tables or seed:",
        replacement="    if True:",
        target_test="test_engine_dependencies.PostgresEvidenceContractTests.test_nothing_is_asked_that_has_no_subject",
    ),
    Mutant(
        name="pg-evidence-expression-line-for-every-column",
        source_path="matview/binding/_pg_evidence.py",
        original="            if expression is not None:",
        replacement="            if True:",
        target_test="test_engine_dependencies.PostgresEvidenceContractTests.test_every_column_has_a_position_line_and_only_stored_generated_ones_an_expression",
    ),
    Mutant(
        name="pg-evidence-position-line-dropped",
        source_path="matview/binding/_pg_evidence.py",
        original="            lines.append(f\"column:{schema}.{rel}.{column}:{position}\")\n",
        replacement="            pass\n",
        target_test="test_engine_dependencies.PostgresEvidenceContractTests.test_every_column_has_a_position_line_and_only_stored_generated_ones_an_expression",
    ),
    Mutant(
        name="pg-script-evidence-unchanged-counts-as-changed",
        source_path="matview/manager.py",
        original="    changed = {relation for relation, digest in before.items() if after.get(relation) != digest}",
        replacement="    changed = {relation for relation, digest in before.items() if after.get(relation) == digest}",
        target_test="test_engine_dependencies.PostgresScriptEvidenceOfflineTests.test_a_view_is_marked_when_a_relation_it_reads_changed",
    ),
    Mutant(
        name="pg-script-evidence-vanished-relation-ignored",
        source_path="matview/manager.py",
        original="    changed = {relation for relation, digest in before.items() if after.get(relation) != digest}",
        replacement="    changed = {relation for relation, digest in before.items() if relation in after and after[relation] != digest}",
        target_test="test_engine_dependencies.PostgresScriptEvidenceOfflineTests.test_a_relation_that_vanished_or_appeared_is_a_change",
    ),
    Mutant(
        name="pg-script-evidence-every-view-marked",
        source_path="matview/manager.py",
        original="    return sorted(view for view, relations in relations_by_view.items() if changed.intersection(relations))",
        replacement="    return sorted(view for view, relations in relations_by_view.items() if changed)",
        target_test="test_engine_dependencies.PostgresScriptEvidenceOfflineTests.test_a_view_is_marked_when_a_relation_it_reads_changed",
    ),
    Mutant(
        name="pg-evidence-path-scope-always-local",
        source_path="matview/binding/_pg_evidence.py",
        original="{'true' if transaction_local else 'false'}",
        replacement="true",
        target_test="test_engine_dependencies.PostgresEvidenceContractTests.test_the_path_is_set_locally_in_a_transaction_and_for_the_session_on_idle_autocommit",
    ),
    Mutant(
        name="pg-evidence-session-path-not-restored-on-error",
        source_path="matview/binding/_pg_evidence.py",
        original="        if not transaction_local:\n            try:",
        replacement="        if False:\n            try:",
        target_test="test_engine_dependencies.PostgresEvidenceContractTests.test_a_failing_query_propagates_and_the_session_path_is_put_back_only_where_nothing_else_does",
    ),
    Mutant(
        name="pg-evidence-local-path-restored-on-error",
        source_path="matview/binding/_pg_evidence.py",
        original="        if not transaction_local:\n            try:",
        replacement="        if True:\n            try:",
        target_test="test_engine_dependencies.PostgresEvidenceContractTests.test_a_failing_query_propagates_and_the_session_path_is_put_back_only_where_nothing_else_does",
    ),
    Mutant(
        name="pg-long-avg-cnt-helper-unbounded",
        source_path="matview/maintenance/single.py",
        original='                        cnt_col = self._bound_helper_col("__mv_cnt_", safe_id, f"_{aux_idx}")',
        replacement='                        cnt_col = f"__mv_cnt_{safe_id}_{aux_idx}"',
        target_test=(
            "test_generated_code_environment.TestLongAggregateHelperColumnNames."
            "test_offline_long_avg_aliases_produce_distinct_bounded_helper_columns"
        ),
    ),
    Mutant(
        name="pg-long-avg-sum-helper-unbounded",
        source_path="matview/maintenance/single.py",
        original='                    sum_col = self._bound_helper_col("__mv_sum_", safe_id, f"_{aux_idx}")',
        replacement='                    sum_col = f"__mv_sum_{safe_id}_{aux_idx}"',
        target_test=(
            "test_generated_code_environment.TestLongAggregateHelperColumnNames."
            "test_offline_long_avg_aliases_produce_distinct_bounded_helper_columns"
        ),
    ),
    Mutant(
        name="pg-long-hidden-group-key-unbounded",
        source_path="matview/dialects/base.py",
        original='            return self._bound_helper_col("__mv_grp_", unq)',
        replacement='            return f"__mv_grp_{unq}"',
        target_test=(
            "test_generated_code_environment.TestLongAggregateHelperColumnNames."
            "test_offline_long_hidden_group_keys_produce_distinct_bounded_columns"
        ),
    ),
    Mutant(
        name="pg-binder-canonicalize-skips-overlong-idents",
        source_path="matview/binding/_postgres.py",
        original="    if not candidates:\n        return sql",
        replacement="    if True:\n        return sql",
        target_test="test_generated_code_environment.TestPgOverlongIdentifierTruncation.test_offline_pg_canonicalize_honors_server_max_length_and_truncation",
    ),
    Mutant(
        name="pg-binder-canonicalize-drops-quoted-flag",
        source_path="matview/binding/_postgres.py",
        original='        repl = sqlglot_exp.Identifier(this=trunc, quoted=quoted).sql(dialect="postgres")',
        replacement='        repl = sqlglot_exp.Identifier(this=trunc, quoted=False).sql(dialect="postgres")',
        target_test="test_generated_code_environment.TestPgOverlongIdentifierTruncation.test_offline_pg_canonicalize_honors_server_max_length_and_truncation",
    ),
    # matview/diagnostics.py: the diagnostic contract (lead phrases, per-code silencing, NOTE never warns, remedy export).
    Mutant(
        name="diagnostics-silence-list-ignored",
        source_path="matview/diagnostics.py",
        original="        if d.code in silenced:",
        replacement="        if d.code in ():",
        target_test=(
            "test_pgmy_exact_float_aggregates.OfflineFloatDefaultRefusal."
            "test_silence_diagnostics_is_per_code"
        ),
    ),
    Mutant(
        name="diagnostics-note-emitted-as-warning",
        source_path="matview/diagnostics.py",
        original="        if d.severity == DiagnosticSeverity.NOTE:",
        replacement="        if d.severity == DiagnosticSeverity.NOTE and False:",
        target_test=(
            "test_sqlite_strict_diagnostics.SqliteStrictDiagnosticsTests."
            "test_note_for_plain_source_none_for_strict_and_never_a_warning"
        ),
    ),
    Mutant(
        name="diagnostics-relaxed-message-uses-the-exact-lead",
        source_path="matview/diagnostics.py",
        original='    return f"{RELAXED_LEAD} {strategy.value}.',
        replacement='    return f"{EXACT_LEAD} {strategy.value}.',
        target_test=(
            "test_pgmy_exact_float_aggregates.OfflineFloatDefaultRefusal."
            "test_cli_text_and_json"
        ),
    ),
    Mutant(
        name="diagnostics-to-dict-reverses-the-remedy-order",
        source_path="matview/diagnostics.py",
        original='            "remedies": [_deep_thaw(r) for r in self.remedies],',
        replacement='            "remedies": [_deep_thaw(r) for r in reversed(self.remedies)],',
        target_test=(
            "test_float_refresh_fail_closed.OfflinePlanDecisions."
            "test_default_refuses_with_computed_remedies_on_every_engine"
        ),
    ),
    Mutant(
        name="diagnostics-refusal-message-omits-the-remedies",
        source_path="matview/diagnostics.py",
        original='        super().__init__(f"{diagnostic}\\nRemedies:\\n{format_remedies(diagnostic.remedies)}")',
        replacement='        super().__init__(f"{diagnostic}")',
        target_test=(
            "test_float_refresh_fail_closed.OfflinePlanDecisions."
            "test_default_refuses_with_computed_remedies_on_every_engine"
        ),
    ),
    Mutant(
        name="pg-transition-table-collision-avoidance-disabled",
        source_path="matview/dialects/pg_statement.py",
        original="        if PG_NEW_TABLE not in taken and PG_OLD_TABLE not in taken:\n            return PG_NEW_TABLE, PG_OLD_TABLE",
        replacement="        if True or (PG_NEW_TABLE not in taken and PG_OLD_TABLE not in taken):\n            return PG_NEW_TABLE, PG_OLD_TABLE",
        target_test="test_binding.TransitionTableCollisionTests.test_pg_transition_table_names_avoid_user_relation_collisions",
    ),
    Mutant(
        name="pg-transition-table-collision-ignores-chained-suffix",
        source_path="matview/dialects/pg_statement.py",
        original="            if cand_new not in taken and cand_old not in taken:\n                return cand_new, cand_old",
        replacement="            if True or (cand_new not in taken and cand_old not in taken):\n                return cand_new, cand_old",
        target_test="test_binding.TransitionTableCollisionTests.test_pg_transition_table_names_avoid_user_relation_collisions",
    ),
    Mutant(
        name="pg-transition-table-collision-ignores-query-ast-tables",
        source_path="matview/dialects/pg_statement.py",
        original="            for tbl in parse_sql_ast(sql, Dialect.POSTGRES).find_all(sqlglot_exp.Table):\n                if tbl.name:\n                    taken.add(tbl.name.lower())",
        replacement="            for tbl in parse_sql_ast(sql, Dialect.POSTGRES).find_all(sqlglot_exp.Table):\n                if False and tbl.name:\n                    taken.add(tbl.name.lower())",
        target_test="test_binding.TransitionTableCollisionTests.test_pg_transition_table_names_avoid_user_relation_collisions",
    ),
    Mutant(
        name="pg-transition-table-chain-checks-only-new-name",
        source_path="matview/dialects/pg_statement.py",
        original='if cand_new not in taken and cand_old not in taken:',
        replacement='if cand_new not in taken:',
        target_test="test_binding.TransitionTableCollisionTests.test_pg_chain_advances_when_only_the_old_name_is_taken",
    ),
    Mutant(
        name="pg-transition-table-staged-insert-uses-default-new-name",
        source_path="matview/dialects/pg_statement.py",
        original='_branch_select(1, "__mv_n", new_tbl)',
        replacement='_branch_select(1, "__mv_n", PG_NEW_TABLE)',
        target_test="test_binding.TransitionTableCollisionTests.test_pg_every_trigger_ddl_uses_the_chosen_transition_table_names",
    ),
    Mutant(
        name="pg-transition-table-staged-delete-uses-default-old-name",
        source_path="matview/dialects/pg_statement.py",
        original='_branch_select(-1, "__mv_o", old_tbl)',
        replacement='_branch_select(-1, "__mv_o", PG_OLD_TABLE)',
        target_test="test_binding.TransitionTableCollisionTests.test_pg_every_trigger_ddl_uses_the_chosen_transition_table_names",
    ),
    Mutant(
        name="pg-transition-table-staged-update-uses-default-old-name",
        source_path="matview/dialects/pg_statement.py",
        original="_branch_select(-1, '__mv_o', old_tbl)",
        replacement="_branch_select(-1, '__mv_o', PG_OLD_TABLE)",
        target_test="test_binding.TransitionTableCollisionTests.test_pg_every_trigger_ddl_uses_the_chosen_transition_table_names",
    ),
    Mutant(
        name="pg-transition-table-staged-update-uses-default-new-name",
        source_path="matview/dialects/pg_statement.py",
        original="_branch_select(1, '__mv_n', new_tbl)",
        replacement="_branch_select(1, '__mv_n', PG_NEW_TABLE)",
        target_test="test_binding.TransitionTableCollisionTests.test_pg_every_trigger_ddl_uses_the_chosen_transition_table_names",
    ),
    Mutant(
        name="pg-transition-table-virtual-delta-uses-default-new-name",
        source_path="matview/dialects/pg_statement.py",
        original='_signed(1, "__mv_n", new_tbl)',
        replacement='_signed(1, "__mv_n", PG_NEW_TABLE)',
        target_test="test_binding.TransitionTableCollisionTests.test_pg_every_trigger_ddl_uses_the_chosen_transition_table_names",
    ),
    Mutant(
        name="pg-transition-table-virtual-delta-uses-default-old-name",
        source_path="matview/dialects/pg_statement.py",
        original='_signed(-1, "__mv_o", old_tbl)',
        replacement='_signed(-1, "__mv_o", PG_OLD_TABLE)',
        target_test="test_binding.TransitionTableCollisionTests.test_pg_every_trigger_ddl_uses_the_chosen_transition_table_names",
    ),
    Mutant(
        name="keyword-column-window-without-as-check",
        source_path="matview/sql_frontend.py",
        original='after[1] == SQLGlotTokenType.ALIAS and after[2] == SQLGlotTokenType.L_PAREN',
        replacement='after[2] == SQLGlotTokenType.L_PAREN',
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-window-without-paren-check",
        source_path="matview/sql_frontend.py",
        original='len(after) == 3 and after[1] == SQLGlotTokenType.ALIAS and after[2] == SQLGlotTokenType.L_PAREN',
        replacement='len(after) == 3 and after[1] == SQLGlotTokenType.ALIAS',
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-window-always-a-clause",
        source_path="matview/sql_frontend.py",
        original='return len(after) == 3 and after[1] == SQLGlotTokenType.ALIAS and after[2] == SQLGlotTokenType.L_PAREN',
        replacement='return True',
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-keyword-at-end-is-a-clause",
        source_path="matview/sql_frontend.py",
        original=(
            '    if not after:\n'
            '        return False\n'
        ),
        replacement=(
            '    if not after:\n'
            '        return True\n'
        ),
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-fetch-first-only",
        source_path="matview/sql_frontend.py",
        original='after[0] in (SQLGlotTokenType.FIRST, SQLGlotTokenType.NEXT)',
        replacement='after[0] in (SQLGlotTokenType.FIRST,)',
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-fetch-next-only",
        source_path="matview/sql_frontend.py",
        original='after[0] in (SQLGlotTokenType.FIRST, SQLGlotTokenType.NEXT)',
        replacement='after[0] in (SQLGlotTokenType.NEXT,)',
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-fetch-any-word",
        source_path="matview/sql_frontend.py",
        original=(
            'after[0] in (SQLGlotTokenType.FIRST, SQLGlotTokenType.NEXT)\n'
            '            and len(after) > 1\n'
        ),
        replacement='len(after) > 1\n',
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-fetch-without-count-check",
        source_path="matview/sql_frontend.py",
        original=(
            '            and len(after) > 1\n'
            '            and after[1] in (*_CLAUSE_COUNT_STARTS, SQLGlotTokenType.ROW, SQLGlotTokenType.ROWS)\n'
        ),
        replacement='            and len(after) > 1\n',
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-fetch-without-row",
        source_path="matview/sql_frontend.py",
        original='after[1] in (*_CLAUSE_COUNT_STARTS, SQLGlotTokenType.ROW, SQLGlotTokenType.ROWS)',
        replacement='after[1] in (*_CLAUSE_COUNT_STARTS, SQLGlotTokenType.ROWS)',
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-fetch-without-rows",
        source_path="matview/sql_frontend.py",
        original='after[1] in (*_CLAUSE_COUNT_STARTS, SQLGlotTokenType.ROW, SQLGlotTokenType.ROWS)',
        replacement='after[1] in (*_CLAUSE_COUNT_STARTS, SQLGlotTokenType.ROW)',
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-other-keyword-is-offset",
        source_path="matview/sql_frontend.py",
        original=(
            '    if token_type != SQLGlotTokenType.OFFSET:\n'
            '        return False\n'
        ),
        replacement="",
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-offset-without-number",
        source_path="matview/sql_frontend.py",
        original=(
            '    SQLGlotTokenType.NUMBER, SQLGlotTokenType.L_PAREN, SQLGlotTokenType.PARAMETER, SQLGlotTokenType.PLACEHOLDER,\n'
            '})'
        ),
        replacement=(
            '    SQLGlotTokenType.L_PAREN, SQLGlotTokenType.PARAMETER, SQLGlotTokenType.PLACEHOLDER,\n'
            '})'
        ),
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-offset-without-paren",
        source_path="matview/sql_frontend.py",
        original=(
            '    SQLGlotTokenType.NUMBER, SQLGlotTokenType.L_PAREN, SQLGlotTokenType.PARAMETER, SQLGlotTokenType.PLACEHOLDER,\n'
            '})'
        ),
        replacement=(
            '    SQLGlotTokenType.NUMBER, SQLGlotTokenType.PARAMETER, SQLGlotTokenType.PLACEHOLDER,\n'
            '})'
        ),
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-offset-without-parameter",
        source_path="matview/sql_frontend.py",
        original=(
            '    SQLGlotTokenType.NUMBER, SQLGlotTokenType.L_PAREN, SQLGlotTokenType.PARAMETER, SQLGlotTokenType.PLACEHOLDER,\n'
            '})'
        ),
        replacement=(
            '    SQLGlotTokenType.NUMBER, SQLGlotTokenType.L_PAREN, SQLGlotTokenType.PLACEHOLDER,\n'
            '})'
        ),
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-offset-without-placeholder",
        source_path="matview/sql_frontend.py",
        original=(
            '    SQLGlotTokenType.NUMBER, SQLGlotTokenType.L_PAREN, SQLGlotTokenType.PARAMETER, SQLGlotTokenType.PLACEHOLDER,\n'
            '})'
        ),
        replacement=(
            '    SQLGlotTokenType.NUMBER, SQLGlotTokenType.L_PAREN, SQLGlotTokenType.PARAMETER,\n'
            '})'
        ),
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-keyword-guard-removed",
        source_path="matview/sql_frontend.py",
        original=(
            '    if tokens[index].token_type not in _CLAUSE_OR_NAME_KEYWORDS:\n'
            '        return False\n'
        ),
        replacement="",
        target_test="test_sqlite_name_resolution.KeywordColumnTests.test_a_keyword_column_in_the_schema_is_read_unquoted",
    ),
    Mutant(
        name="keyword-column-fetch-is-a-name-on-every-engine",
        source_path="matview/sql_frontend.py",
        original='tokens[index].token_type == SQLGlotTokenType.FETCH and dialect == Dialect.SQLITE',
        replacement='tokens[index].token_type == SQLGlotTokenType.FETCH',
        target_test="test_binding.WindowKeywordClauseTests.test_names_are_quoted_for_the_engine_and_clauses_are_left_alone",
    ),
    Mutant(
        name="keyword-column-fetch-is-a-clause-on-sqlite",
        source_path="matview/sql_frontend.py",
        original='tokens[index].token_type == SQLGlotTokenType.FETCH and dialect == Dialect.SQLITE',
        replacement='tokens[index].token_type == SQLGlotTokenType.FETCH and dialect != Dialect.SQLITE',
        target_test="test_binding.WindowKeywordClauseTests.test_names_are_quoted_for_the_engine_and_clauses_are_left_alone",
    ),
    Mutant(
        name="keyword-column-postgres-name-only-after-as",
        source_path="matview/sql_frontend.py",
        original='        return index > 0 and tokens[index - 1].token_type in (SQLGlotTokenType.ALIAS, SQLGlotTokenType.DOT)\n',
        replacement='        return index > 0 and tokens[index - 1].token_type in (SQLGlotTokenType.ALIAS,)\n',
        target_test="test_binding.WindowKeywordClauseTests.test_names_are_quoted_for_the_engine_and_clauses_are_left_alone",
    ),
    Mutant(
        name="keyword-column-postgres-name-only-after-a-dot",
        source_path="matview/sql_frontend.py",
        original='        return index > 0 and tokens[index - 1].token_type in (SQLGlotTokenType.ALIAS, SQLGlotTokenType.DOT)\n',
        replacement='        return index > 0 and tokens[index - 1].token_type in (SQLGlotTokenType.DOT,)\n',
        target_test="test_binding.WindowKeywordClauseTests.test_names_are_quoted_for_the_engine_and_clauses_are_left_alone",
    ),
    Mutant(
        name="keyword-column-postgres-keyword-is-always-a-name",
        source_path="matview/sql_frontend.py",
        original='        return index > 0 and tokens[index - 1].token_type in (SQLGlotTokenType.ALIAS, SQLGlotTokenType.DOT)\n',
        replacement='        return True\n',
        target_test="test_binding.WindowKeywordClauseTests.test_names_are_quoted_for_the_engine_and_clauses_are_left_alone",
    ),
    Mutant(
        name="keyword-column-postgres-keyword-after-nothing",
        source_path="matview/sql_frontend.py",
        original='        return index > 0 and tokens[index - 1].token_type in (SQLGlotTokenType.ALIAS, SQLGlotTokenType.DOT)\n',
        replacement='        return tokens[index - 1].token_type in (SQLGlotTokenType.ALIAS, SQLGlotTokenType.DOT)\n',
        target_test="test_binding.WindowKeywordClauseTests.test_names_are_quoted_for_the_engine_and_clauses_are_left_alone",
    ),
    Mutant(
        name="keyword-column-postgres-keyword-never-a-name",
        source_path="matview/sql_frontend.py",
        original='        return index > 0 and tokens[index - 1].token_type in (SQLGlotTokenType.ALIAS, SQLGlotTokenType.DOT)\n',
        replacement='        return False\n',
        target_test="test_binding.WindowKeywordClauseTests.test_names_are_quoted_for_the_engine_and_clauses_are_left_alone",
    ),
    Mutant(
        name="keyword-column-mysql-keyword-names-left-unquoted",
        source_path="matview/sql_frontend.py",
        original='_KEYWORD_NAME_QUOTES = {Dialect.SQLITE: \'"\', Dialect.MYSQL: "`", Dialect.POSTGRES: \'"\'}',
        replacement='_KEYWORD_NAME_QUOTES = {Dialect.SQLITE: \'"\', Dialect.POSTGRES: \'"\'}',
        target_test="test_binding.WindowKeywordClauseTests.test_keyword_named_column_stays_in_its_clause",
    ),
    Mutant(
        name="keyword-column-sqlite-keyword-names-left-unquoted",
        source_path="matview/sql_frontend.py",
        original='_KEYWORD_NAME_QUOTES = {Dialect.SQLITE: \'"\', Dialect.MYSQL: "`", Dialect.POSTGRES: \'"\'}',
        replacement='_KEYWORD_NAME_QUOTES = {Dialect.MYSQL: "`", Dialect.POSTGRES: \'"\'}',
        target_test="test_sqlite_name_resolution.KeywordColumnTests.test_a_keyword_column_in_the_schema_is_read_unquoted",
    ),
    Mutant(
        name="keyword-column-postgres-keyword-names-left-unquoted",
        source_path="matview/sql_frontend.py",
        original='_KEYWORD_NAME_QUOTES = {Dialect.SQLITE: \'"\', Dialect.MYSQL: "`", Dialect.POSTGRES: \'"\'}',
        replacement='_KEYWORD_NAME_QUOTES = {Dialect.SQLITE: \'"\', Dialect.MYSQL: "`"}',
        target_test="test_binding.WindowKeywordClauseTests.test_names_are_quoted_for_the_engine_and_clauses_are_left_alone",
    ),
    Mutant(
        name="keyword-column-mysql-keyword-names-quoted-as-sqlite",
        source_path="matview/sql_frontend.py",
        original='_KEYWORD_NAME_QUOTES = {Dialect.SQLITE: \'"\', Dialect.MYSQL: "`", Dialect.POSTGRES: \'"\'}',
        replacement='_KEYWORD_NAME_QUOTES = {Dialect.SQLITE: \'"\', Dialect.MYSQL: \'"\', Dialect.POSTGRES: \'"\'}',
        target_test="test_binding.WindowKeywordClauseTests.test_names_are_quoted_for_the_engine_and_clauses_are_left_alone",
    ),
    Mutant(
        name="keyword-column-postgres-name-keeps-its-case",
        source_path="matview/sql_frontend.py",
        original='text.lower() if dialect == Dialect.POSTGRES else text',
        replacement='text',
        target_test="test_binding.WindowKeywordClauseTests.test_names_are_quoted_for_the_engine_and_clauses_are_left_alone",
    ),
    Mutant(
        name="keyword-column-every-name-is-lowered",
        source_path="matview/sql_frontend.py",
        original='text.lower() if dialect == Dialect.POSTGRES else text',
        replacement='text.lower()',
        target_test="test_binding.WindowKeywordClauseTests.test_keyword_named_column_stays_in_its_clause",
    ),
    Mutant(
        name="keyword-column-offset-ignores-the-limit",
        source_path="matview/sql_frontend.py",
        original='after[0] in _CLAUSE_COUNT_STARTS or open_limits[index]',
        replacement='after[0] in _CLAUSE_COUNT_STARTS',
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-offset-is-always-a-clause",
        source_path="matview/sql_frontend.py",
        original='    return after[0] in _CLAUSE_COUNT_STARTS or open_limits[index]\n',
        replacement='    return True\n',
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-offset-after-a-limit-is-never-a-clause",
        source_path="matview/sql_frontend.py",
        original='after[0] in _CLAUSE_COUNT_STARTS or open_limits[index]',
        replacement='after[0] in _CLAUSE_COUNT_STARTS or False',
        target_test="test_binding.WindowKeywordClauseTests.test_a_keyword_starts_its_clause_only_with_the_clause_shape",
    ),
    Mutant(
        name="keyword-column-postgres-name-after-a-closing-parenthesis",
        source_path="matview/sql_frontend.py",
        original='        return index > 0 and tokens[index - 1].token_type in (SQLGlotTokenType.ALIAS, SQLGlotTokenType.DOT)\n',
        replacement='        return index > 0 and tokens[index - 1].token_type in (SQLGlotTokenType.ALIAS, SQLGlotTokenType.DOT, SQLGlotTokenType.R_PAREN)\n',
        target_test="test_binding.WindowKeywordClauseTests.test_names_are_quoted_for_the_engine_and_clauses_are_left_alone",
    ),
    Mutant(
        name="keyword-column-limit-flags-never-open",
        source_path="matview/sql_frontend.py",
        original=(
            '            open_limit = True\n'
            '    return flags'
        ),
        replacement=(
            '            open_limit = False\n'
            '    return flags'
        ),
        target_test="test_binding.WindowKeywordClauseTests.test_open_limit_flags_follow_the_backward_definition",
    ),
    Mutant(
        name="keyword-column-limit-flags-open-inside-a-parenthesis-from-outside",
        source_path="matview/sql_frontend.py",
        original=(
            '            enclosing.append(open_limit)\n'
            '            open_limit = False\n'
        ),
        replacement='            enclosing.append(open_limit)\n',
        target_test="test_binding.WindowKeywordClauseTests.test_open_limit_flags_follow_the_backward_definition",
    ),
    Mutant(
        name="keyword-column-limit-flags-lose-the-outer-limit-after-a-parenthesis",
        source_path="matview/sql_frontend.py",
        original='            open_limit = enclosing.pop() if enclosing else False\n',
        replacement='            open_limit = False\n',
        target_test="test_binding.WindowKeywordClauseTests.test_open_limit_flags_follow_the_backward_definition",
    ),
    Mutant(
        name="keyword-column-limit-flags-keep-the-inner-limit-after-a-parenthesis",
        source_path="matview/sql_frontend.py",
        original='            open_limit = enclosing.pop() if enclosing else False\n',
        replacement='            open_limit = (enclosing.pop() or open_limit) if enclosing else False\n',
        target_test="test_binding.WindowKeywordClauseTests.test_open_limit_flags_follow_the_backward_definition",
    ),
    Mutant(
        name="keyword-column-limit-flags-keep-the-state-at-an-unopened-parenthesis",
        source_path="matview/sql_frontend.py",
        original='            open_limit = enclosing.pop() if enclosing else False\n',
        replacement='            open_limit = enclosing.pop() if enclosing else open_limit\n',
        target_test="test_binding.WindowKeywordClauseTests.test_open_limit_flags_follow_the_backward_definition",
    ),
    Mutant(
        name="keyword-column-limit-flags-ignore-the-statement-end",
        source_path="matview/sql_frontend.py",
        original=(
            '        elif token_type == SQLGlotTokenType.SEMICOLON:\n'
            '            open_limit = False\n'
        ),
        replacement=(
            '        elif token_type == SQLGlotTokenType.SEMICOLON:\n'
            '            pass\n'
        ),
        target_test="test_binding.WindowKeywordClauseTests.test_open_limit_flags_follow_the_backward_definition",
    ),
    Mutant(
        name="keyword-column-limit-flags-take-a-qualified-limit",
        source_path="matview/sql_frontend.py",
        original=' and (at == 0 or tokens[at - 1].token_type != SQLGlotTokenType.DOT):',
        replacement=':',
        target_test="test_binding.WindowKeywordClauseTests.test_open_limit_flags_follow_the_backward_definition",
    ),
    Mutant(
        name="keyword-column-limit-flags-read-before-the-text",
        source_path="matview/sql_frontend.py",
        original='(at == 0 or tokens[at - 1].token_type != SQLGlotTokenType.DOT)',
        replacement='(tokens[at - 1].token_type != SQLGlotTokenType.DOT)',
        target_test="test_binding.WindowKeywordClauseTests.test_open_limit_flags_follow_the_backward_definition",
    ),
    Mutant(
        name="keyword-column-limit-flags-after-the-token",
        source_path="matview/sql_frontend.py",
        original=(
            '    for at, token in enumerate(tokens):\n'
            '        flags.append(open_limit)\n'
        ),
        replacement=(
            '    for at, token in enumerate(tokens):\n'
            '        flags.append(open_limit or token.token_type == SQLGlotTokenType.LIMIT)\n'
        ),
        target_test="test_binding.WindowKeywordClauseTests.test_open_limit_flags_follow_the_backward_definition",
    ),
    Mutant(
        name="keyword-column-limit-flags-skip-the-first-token",
        source_path="matview/sql_frontend.py",
        original=(
            '    for at, token in enumerate(tokens):\n'
            '        flags.append(open_limit)\n'
            '        token_type = token.token_type\n'
        ),
        replacement=(
            '    for at, token in enumerate(tokens):\n'
            '        flags.append(open_limit)\n'
            '        token_type = token.token_type\n'
            '        if at == 0:\n'
            '            continue\n'
        ),
        target_test="test_binding.WindowKeywordClauseTests.test_open_limit_flags_follow_the_backward_definition",
    ),
    Mutant(
        name='sqlite-result-a-negative-real-zero-literal-is-a-real-leaf',
        source_path='matview/sqlite_affinity.py',
        original=' and not number.is_string and not _is_real_zero(number):',
        replacement=' and not number.is_string:',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_a_negative_zero_literal_is_not_a_value_a_real_column_keeps',
    ),
    Mutant(
        name='sqlite-result-the-integer-zero-is-a-real-zero',
        source_path='matview/sqlite_affinity.py',
        original='    return not number.name.isdigit() and float(number.name) == 0.0',
        replacement='    return float(number.name) == 0.0',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_a_negative_zero_literal_is_not_a_value_a_real_column_keeps',
    ),
    Mutant(
        name='sqlite-result-columns-keep-the-store-declaration',
        source_path='matview/dialects/sqlite.py',
        original='elif how == Stored.DECLARED and current != affinity:',
        replacement='elif False:',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_reports_group_key_keeps_the_affinity_of_its_column',
    ),
    Mutant(
        name='sqlite-result-columns-drop-the-collation',
        source_path='matview/dialects/sqlite.py',
        original='if collation != "BINARY" and not any(',
        replacement='if False and not any(',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_a_custom_collation_is_declared_on_the_stored_column',
    ),
    Mutant(
        name='sqlite-result-column-name-read-from-the-first-token',
        source_path='matview/dialects/sqlite.py',
        original='if tokens and not _starts_table_constraint(tokens[0]) else None',
        replacement='if tokens and tokens[0].token_type in (SQLGlotTokenType.IDENTIFIER, SQLGlotTokenType.VAR) else None',
        target_test='test_sqlite_result_affinity.KeywordColumnNamesTest.test_a_column_named_like_a_keyword_registers_and_equals_the_live_view',
    ),
    Mutant(
        name='sqlite-reader-keeps-the-affinity-of-expressions',
        source_path='matview/dialects/sqlite.py',
        original='        if how == Stored.STRIPPED:\n',
        replacement='        if False:\n',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_counts_and_totals_have_no_affinity',
    ),
    Mutant(
        name='sqlite-strict-store-over-loose-sources',
        source_path='matview/dialects/sqlite.py',
        original='if how == Stored.DECLARED and strict_sources and current in _STRICT_RESULT_TYPES:',
        replacement='if how == Stored.DECLARED and current in _STRICT_RESULT_TYPES:',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_strict_backing_tables_stay_strict_over_strict_sources_only',
    ),
    Mutant(
        name='sqlite-stored-columns-not-checked',
        source_path='matview/manager.py',
        original='        if stored != wanted:\n',
        replacement='        if False:\n',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_stored_columns_check_fires_when_the_declaration_is_broken',
    ),
    Mutant(
        name='sqlite-cast-columns-are-read-as-stored',
        source_path='matview/dialects/sqlite.py',
        original='        if how == Stored.CAST:\n            return f"CAST(',
        replacement='        if False:\n            return f"CAST(',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_casts_of_values_a_column_of_the_cast_affinity_would_convert',
    ),
    Mutant(
        name='sqlite-collation-name-is-not-quoted',
        source_path='matview/dialects/sqlite.py',
        original='    return _quote_identifier(name)\n\n\nclass SQLiteDialectMixin',
        replacement='    return name\n\n\nclass SQLiteDialectMixin',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_a_custom_collation_is_declared_on_the_stored_column',
    ),
    Mutant(
        name='sqlite-real-and-numeric-casts-are-refused',
        source_path='matview/sqlite_affinity.py',
        original='    if klass in ("REAL", "NUMERIC") and kinds <= {"CAST", "NULL"} and (reports_blob or len(leaves) == 1):\n',
        replacement='    if False:\n',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_converting_affinities_are_stored_without_one_and_read_through_the_cast',
    ),
    Mutant(
        name='sqlite-a-real-arm-under-an-integer-column-is-stable',
        source_path='matview/sqlite_affinity.py',
        original='_STABLE_BASE: Dict[str, FrozenSet[str]] = {\n    "INTEGER": frozenset({"INTEGER", "NUMERIC"}),\n',
        replacement='_STABLE_BASE: Dict[str, FrozenSet[str]] = {\n    "INTEGER": frozenset({"INTEGER", "NUMERIC", "REAL"}),\n',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_numeric_arms_a_stored_column_would_convert_are_refused_with_a_remedy',
    ),
    Mutant(
        name='sqlite-compound-integer-column-is-always-declared',
        source_path='matview/sqlite_affinity.py',
        original='    if klass in ("INTEGER", "TEXT") and len(leaves) == 1 and not (leaves[0].kind == "BASE" and leaves[0].affinity != klass):\n',
        replacement='    if klass in ("INTEGER", "TEXT"):\n',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_numeric_arms_a_stored_column_would_convert_are_refused_with_a_remedy',
    ),
    Mutant(
        name='sqlite-cast-affinity-is-that-of-the-type-sqlglot-reads',
        source_path='matview/sqlite_affinity.py',
        original='            spelled = written if written is not None else target.sql(dialect="sqlite") if target is not None else ""\n',
        replacement='            spelled = target.sql(dialect="sqlite") if target is not None else ""\n',
        target_test='test_sqlite_result_affinity.CastTypeNameTests.test_the_affinity_of_a_cast_is_read_from_the_type_name_as_written',
    ),
    Mutant(
        name='sqlite-type-name-affinity-folds-non-ascii-letters',
        source_path='matview/sql_frontend.py',
        original='    t = (declared_type or "").translate(ASCII_UPPER)\n',
        replacement='    t = (declared_type or "").upper()\n',
        target_test='test_sqlite_result_affinity.CastTypeNameTests.test_the_affinity_of_a_cast_is_read_from_the_type_name_as_written',
    ),
    Mutant(
        name='sqlite-trigger-numeric-conversion-accepts-any-text',
        source_path='matview/sqlite_trigger_affinity.py',
        original="typeof({x}) = 'text' AND CAST({x} AS NUMERIC) = {x} THEN",
        replacement="typeof({x}) = 'text' THEN",
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_a_text_expression_of_the_row_against_a_number_of_the_same_row',
    ),
    Mutant(
        name='sqlite-trigger-text-conversion-skips-reals',
        source_path='matview/sqlite_trigger_affinity.py',
        original="typeof({x}) IN ('integer', 'real') THEN",
        replacement="typeof({x}) IN ('integer') THEN",
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_every_operator_on_every_column_against_every_operand',
    ),
    Mutant(
        name='sqlite-trigger-text-column-against-no-affinity-is-not-converted',
        source_path='matview/sqlite_trigger_affinity.py',
        original='            if left_aff == "TEXT" and right_aff == "NONE":',
        replacement='            if False:',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_every_operator_on_every_column_against_every_operand',
    ),
    Mutant(
        name='sqlite-trigger-operand-keeps-its-affinity-when-converted',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if self._affinities(node)[1] == "NONE":\n            return node.copy()\n        return sqlglot_exp.Pos',
        replacement='        if True:\n            return node.copy()\n        return sqlglot_exp.Pos',
        target_test='test_sqlite_trigger_affinity.PointedTests.test_a_column_that_keeps_its_affinity_is_read_without_it_when_the_original_applies_none',
    ),
    Mutant(
        name='sqlite-trigger-in-list-values-have-their-own-affinity',
        source_path='matview/sqlite_trigger_affinity.py',
        original='self._converted(left, value, left_aff, "NONE")',
        replacement='self._converted(left, value, left_aff, self.affinity(value))',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_in_between_and_case',
    ),
    Mutant(
        name='sqlite-trigger-between-is-not-split',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        upper = self._apply(upper)\n',
        replacement='        pass\n',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_in_between_and_case',
    ),
    Mutant(
        name='sqlite-trigger-row-comparisons-are-not-rewritten-in-the-base-rewrite',
        source_path='matview/dialects/base.py',
        original='            return self._sqlite_exact_row_comparisons(rewritten, record_prefix)\n',
        replacement='            return rewritten\n',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_every_operator_on_every_column_against_every_operand',
    ),
    Mutant(
        name='sqlite-trigger-row-comparisons-are-not-rewritten-in-a-branch',
        source_path='matview/maintenance/zset.py',
        original='            return self._sqlite_exact_row_comparisons(rewritten, record_prefix, ts)\n',
        replacement='            return rewritten\n',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_other_shapes_of_view',
    ),
    Mutant(
        name='sqlite-trigger-row-comparisons-are-not-rewritten-in-a-join',
        source_path='matview/maintenance/join.py',
        original='            return self._sqlite_exact_alias_comparisons(substituted, target_alias, rec_prefix, condition)\n',
        replacement='            return substituted\n',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_joins',
    ),
    Mutant(
        name='sqlite-reader-filter-compares-the-store-as-the-original',
        source_path='matview/dialects/emitters.py',
        original='                extra_where_filter = self._sqlite_exact_reader_filter(extra_where_filter)\n',
        replacement='                pass\n',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_having_compares_aggregates_without_an_affinity_and_keys_with_the_one_of_their_column',
    ),
    Mutant(
        name='sqlite-reader-filter-stored-aggregates-keep-their-affinity',
        source_path='matview/dialects/sqlite.py',
        original='return CarriedColumn("NONE", "STORED", None)  # an expression',
        replacement='return CarriedColumn("NONE", "NONE", None)  # an expression',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_having_compares_aggregates_without_an_affinity_and_keys_with_the_one_of_their_column',
    ),
    Mutant(
        name='sqlite-bag-reader-keeps-the-affinity-of-expressions',
        source_path='matview/dialects/emitters.py',
        original='            if self.dialect == Dialect.SQLITE:\n                qual_proj = self._sqlite_reader_projection(\n                    user_columns, qual_proj, lambda name: f"{q_mv_table}.{self._q(name)}"\n                )\n',
        replacement='            if self.dialect == Dialect.SQLITE:\n                pass\n',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_the_reader_that_repeats_rows_strips_the_affinity_of_an_expression_too',
    ),
    Mutant(
        name='sqlite-stored-column-check-ignores-the-collation',
        source_path='matview/manager.py',
        original='        if stored != wanted:\n            raise UnsupportedMaterializedViewError(\n                self._stored_sqlite_columns_refusal(',
        replacement='        if [s[0] for s in stored] != [w[0] for w in wanted]:\n            raise UnsupportedMaterializedViewError(\n                self._stored_sqlite_columns_refusal(',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_stored_columns_check_fires_when_a_collation_is_not_declared',
    ),
    Mutant(
        name='sqlite-mixed-compound-is-not-announced',
        source_path='matview/planner.py',
        original='        columns = self._sqlite_disagreeing_columns()\n        if not columns:',
        replacement='        columns = []\n        if not columns:',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_mixed_compound_columns_are_announced_and_agreeing_ones_are_not',
    ),
    Mutant(
        name='sqlite-compound-columns-of-one-affinity-are-announced',
        source_path='matview/sqlite_affinity.py',
        original='        if len({a for a in map(_arm_affinity, traced[j]) if a is not None}) > 1\n',
        replacement='        if len({a for a in map(_arm_affinity, traced[j]) if a is not None}) > 0\n',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_mixed_compound_columns_are_announced_and_agreeing_ones_are_not',
    ),
    Mutant(
        name='sqlite-binder-trusts-table-xinfo-for-the-affinity',
        source_path='matview/binding/_sqlite.py',
        original='        (name, reported if _sqlite_type_affinity(reported) == _sqlite_type_affinity(derived) else derived)\n',
        replacement='        (name, reported)\n',
        target_test='test_sqlite_result_affinity.BinderTests.test_the_declared_types_are_the_affinities_whatever_table_xinfo_reports',
    ),
    Mutant(
        name='sqlite-binder-replaces-the-type-the-engine-reports',
        source_path='matview/binding/_sqlite.py',
        original='        (name, reported if _sqlite_type_affinity(reported) == _sqlite_type_affinity(derived) else derived)\n',
        replacement='        (name, derived)\n',
        target_test='test_sqlite_result_affinity.BinderTests.test_a_blob_column_keeps_the_type_the_engine_reports',
    ),
    Mutant(
        name='sqlite-typeless-column-is-an-expression-before-3-44',
        source_path='matview/sqlite_affinity.py',
        original='            return (Stored.RAW if first[0].kind == "BASE" and first[0].affinity == "BLOB" else Stored.STRIPPED), ""\n',
        replacement='            return Stored.STRIPPED, ""\n',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_a_column_without_a_declared_type_is_told_from_an_expression_by_its_source',
    ),
    Mutant(
        name='sqlite-unknown-source-is-guessed-before-3-44',
        source_path='matview/sqlite_affinity.py',
        original='        if first and first[0].kind != "OTHER" and not any(leaf.kind == "OTHER" for leaf in leaves):\n',
        replacement='        if True:\n',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_a_source_that_is_not_known_is_not_guessed_at_before_3_44',
    ),
    Mutant(
        name='sqlite-stable-arms-of-3-44-apply-before-3-44',
        source_path='matview/sqlite_affinity.py',
        original='    stable = _STABLE_BASE.get(klass, frozenset()) if reports_blob else frozenset({klass})\n',
        replacement='    stable = _STABLE_BASE.get(klass, frozenset())\n',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_only_arms_of_the_same_affinity_are_kept_before_3_44',
    ),
    Mutant(
        name='sqlite-cast-compound-is-stored-raw-before-3-44',
        source_path='matview/sqlite_affinity.py',
        original='(reports_blob or len(leaves) == 1)',
        replacement='True',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_only_arms_of_the_same_affinity_are_kept_before_3_44',
    ),
    Mutant(
        name='sqlite-old-engine-reports-blob-as-none-is-not-folded',
        source_path='matview/sqlite_affinity.py',
        original='    return klass if reports_blob or klass != "BLOB" else "NONE"\n',
        replacement='    return klass\n',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_before_3_44_a_blob_column_and_a_column_without_a_type_are_one_class_to_compare',
    ),
    Mutant(
        name='sqlite-index-key-is-the-bare-stored-column',
        source_path='matview/planner.py',
        original='        return quoted if read_as is None else f"({read_as})"\n',
        replacement='        return quoted\n',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_indexes_serve_the_reads_of_columns_the_reader_reads_through_an_expression',
    ),
    Mutant(
        name='sqlite-index-key-is-the-expression-of-every-column',
        source_path='matview/planner.py',
        original='        read_as = self._sqlite_read_as(column, quoted) if self.dialect == Dialect.SQLITE else None\n',
        replacement='        read_as = f"+{quoted}" if self.dialect == Dialect.SQLITE else None\n',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_the_index_of_a_column_the_reader_reads_as_stored_is_on_the_column',
    ),
    Mutant(
        name='sqlite-trigger-every-comparison-is-rewritten',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if self._converts_alike(left, right, pairs):\n            return',
        replacement='        if False:\n            return',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_a_comparison_the_engine_converts_as_the_original_is_not_rewritten',
    ),
    Mutant(
        name='sqlite-trigger-converting-to-the-held-affinity-is-a-change',
        source_path='matview/sqlite_trigger_affinity.py',
        original='None if kind == held or kind == "NONE" or held == "ANY" else kind',
        replacement='None if kind == "NONE" or held == "ANY" else kind',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_a_comparison_the_engine_converts_as_the_original_is_not_rewritten',
    ),
    Mutant(
        name='sqlite-trigger-an-unknown-actual-affinity-is-alike',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if not {pairs[0][1], pairs[1][1]} <= _KNOWN:\n            return False',
        replacement='        if False:\n            return False',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_having_compares_aggregates_without_an_affinity_and_keys_with_the_one_of_their_column',
    ),
    Mutant(
        name='sqlite-trigger-subquery-columns-keep-the-affinity-of-the-store',
        source_path='matview/sqlite_trigger_affinity.py',
        original='                    self._replace(column, column)\n',
        replacement='                    pass\n',
        target_test='test_sqlite_trigger_affinity.PointedTests.test_a_stored_aggregate_is_compared_with_a_subquery_as_the_original_does',
    ),
    Mutant(
        name='sqlite-trigger-unresolvable-operand-keeps-the-affinity-of-the-carried',
        source_path='matview/sqlite_trigger_affinity.py',
        original='                if self._is_carried(operand):\n                    self._replace(operand, operand)\n            return node\n        if self._converts_alike',
        replacement='                pass\n            return node\n        if self._converts_alike',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_an_operand_the_engine_alone_can_resolve_is_left_to_it_and_the_carried_one_read_as_the_original',
    ),
    Mutant(
        name='sqlite-trigger-in-subquery-keeps-the-affinity-of-the-carried',
        source_path='matview/sqlite_trigger_affinity.py',
        original='            if self._is_carried(node.this):\n                self._replace(node.this, node.this)\n            elif',
        replacement='            if self._is_carried(node.this):\n                pass\n            elif',
        target_test='test_sqlite_trigger_affinity.PointedTests.test_a_stored_aggregate_is_compared_with_a_subquery_as_the_original_does',
    ),
    Mutant(
        name='sqlite-reader-filter-takes-the-columns-of-a-subquery-for-the-store',
        source_path='matview/dialects/sqlite.py',
        original="            if column.table:  # the store's columns are named bare in the filter: this is a column of a subquery's table\n                return None\n",
        replacement='            if False:\n                return None\n',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_the_reader_filter_leaves_the_columns_of_a_subquery_alone',
    ),
    Mutant(
        name='sqlite-trigger-applied-affinity-of-two-columns-is-numeric-when-both-have-one',
        source_path='matview/sqlite_trigger_affinity.py',
        original='            return "NUMERIC" if left in _NUMERIC or right in _NUMERIC else "NONE"',
        replacement='            return "NUMERIC" if left in _NUMERIC and right in _NUMERIC else "NONE"',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_a_comparison_the_engine_converts_as_the_original_is_not_rewritten',
    ),
    Mutant(
        name='sqlite-trigger-a-number-literal-may-change-under-a-numeric-conversion',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if self._is_number_or_null(node):\n            return "NUMERIC"\n',
        replacement='        if False:\n            return "NUMERIC"\n',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_a_comparison_the_engine_converts_as_the_original_is_not_rewritten',
    ),
    Mutant(
        name='sqlite-trigger-a-signed-number-is-not-a-number',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if isinstance(node, (sqlglot_exp.Neg, sqlglot_exp.Pos)):\n            return cls._is_number_or_null(node.this)\n',
        replacement='',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_a_comparison_the_engine_converts_as_the_original_is_not_rewritten',
    ),
    Mutant(
        name='sqlite-strict-store-over-a-plain-view',
        source_path='matview/dialects/sqlite.py',
        original='        if self.view.referenced_plain_views or not self.view.referenced_tables:\n',
        replacement='        if not self.view.referenced_tables:\n',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_a_view_over_a_plain_view_is_not_declared_strict',
    ),
    Mutant(
        name='sqlite-trigger-collation-not-seen-through-a-unary-plus-and-a-cast',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        while isinstance(node, (sqlglot_exp.Paren, sqlglot_exp.Pos)) or (\n            isinstance(node, sqlglot_exp.Cast) and not isinstance(node, sqlglot_exp.TryCast)\n        ):\n            node = node.this\n',
        replacement='        while isinstance(node, sqlglot_exp.Paren):\n            node = node.this\n',
        target_test='test_sqlite_trigger_affinity.CollationTests.test_the_collation_of_a_column_is_seen_through_a_unary_plus_and_a_cast',
    ),
    Mutant(
        name='sqlite-trigger-collation-an-explicit-collate-inside-an-expression-is-guessed',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if any(c.find_ancestor(sqlglot_exp.Select) is scope for c in node.find_all(sqlglot_exp.Collate)):\n            raise AffinityUnresolved(self._shown(node))\n',
        replacement='',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_what_the_rewrite_cannot_resolve_is_refused',
    ),
    Mutant(
        name='sqlite-trigger-a-repeated-operand-has-no-bound',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if sum(1 for _ in operand.walk()) > _MAX_REPEATED_OPERAND:\n',
        replacement='        if False:\n',
        target_test='test_sqlite_trigger_affinity.RewriteSizeTests.test_the_text_a_rewrite_makes_is_bounded_and_what_would_exceed_it_is_refused',
    ),
    Mutant(
        name='sqlite-trigger-every-operand-is-refused-as-too-large',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if sum(1 for _ in operand.walk()) > _MAX_REPEATED_OPERAND:\n',
        replacement='        if sum(1 for _ in operand.walk()) > 1:\n',
        target_test='test_sqlite_trigger_affinity.RewriteSizeTests.test_many_comparisons_side_by_side_are_not_nested_ones',
    ),
    Mutant(
        name='sqlite-trigger-the-conversion-of-an-operand-repeats-it-unbounded',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        _repeated(node)\n        x = self._sql(self._bare(node))\n        return parse_expression(\n',
        replacement='        x = self._sql(self._bare(node))\n        return parse_expression(\n',
        target_test='test_sqlite_trigger_affinity.RewriteSizeTests.test_the_text_a_rewrite_makes_is_bounded_and_what_would_exceed_it_is_refused',
    ),
    Mutant(
        name='sqlite-trigger-a-row-value-in-between-or-case-is-not-a-row',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        return any(self._is_carried(n) or self._is_row_value_of_carried(n) for n in nodes if n is not None)\n',
        replacement='        return any(self._is_carried(n) for n in nodes if n is not None)\n',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_row_values_in_between_and_case_are_compared_element_by_element',
    ),
    Mutant(
        name='sqlite-tier2-probe-on-conditions-are-not-rewritten-for-the-row-of-a-group-probe',
        source_path='matview/maintenance/tier2.py',
        original='            row_indexes = () if record_prefix in ("__mv_new_rows", "__mv_old_rows") else (target_idx,)\n',
        replacement='            row_indexes = ()\n',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_a_condition_of_the_join_the_group_probe_reads_the_trigger_row_through',
    ),
    Mutant(
        name='sqlite-tier2-probe-on-conditions-are-not-rewritten-for-the-rows-of-a-self-join-probe',
        source_path='matview/maintenance/tier2.py',
        original='                also_inline=inline,\n                row_indexes=tuple(subset),\n',
        replacement='                also_inline=inline,\n',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_a_condition_of_the_join_the_group_probe_reads_the_trigger_row_through',
    ),
    Mutant(
        name='sqlite-tier2-probe-on-conditions-are-not-rewritten-for-the-row-of-an-update-probe',
        source_path='matview/maintenance/tier2.py',
        original='                schemas_by_idx,\n                row_indexes=(target_idx,),\n            )',
        replacement='                schemas_by_idx,\n            )',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_a_condition_of_the_join_the_group_probe_reads_the_trigger_row_through',
    ),
    Mutant(
        name='sqlite-tier2-probe-with-an-unresolvable-on-condition-is-refused-not-unscoped',
        source_path='matview/maintenance/tier2.py',
        original='        except UnsupportedMaterializedViewError:\n            return None\n\n    def _tier2_build_inner_from_sql(',
        replacement='        except ZeroDivisionError:\n            return None\n\n    def _tier2_build_inner_from_sql(',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_a_condition_of_the_join_the_group_probe_reads_the_trigger_row_through',
    ),
    Mutant(
        name='sqlite-tier2-probe-group-key-is-not-rewritten-for-the-row-of-a-group-probe',
        source_path='matview/maintenance/tier2.py',
        original='                if remapped_g is not None:\n                    remapped_g = self._tier2_probe_sql(remapped_g, alias_by_idx, row_indexes)\n',
        replacement='',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_a_comparison_in_a_group_key_the_group_probe_evaluates_on_the_trigger_row',
    ),
    Mutant(
        name='sqlite-tier2-probe-group-key-is-not-rewritten-for-the-row-of-an-update-probe',
        source_path='matview/maintenance/tier2.py',
        original='        if remapped_g is not None:\n            remapped_g = self._tier2_probe_sql(remapped_g, alias_by_idx, (target_idx,))\n',
        replacement='',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_a_comparison_in_a_group_key_the_group_probe_evaluates_on_the_trigger_row',
    ),
    Mutant(
        name='sqlite-tier2-direct-group-key-of-the-trigger-row-is-not-rewritten',
        source_path='matview/maintenance/tier2.py',
        original='                if rewritten is not None and self.dialect == Dialect.SQLITE and record_prefix.upper() in ("OLD", "NEW"):\n',
        replacement='                if False:\n',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_a_comparison_in_a_group_key_the_group_probe_evaluates_on_the_trigger_row',
    ),
    Mutant(
        name='sqlite-trigger-between-only-counts-its-own-rewrite-when-nothing-was-rewritten-before',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        rewritten, self.changed = self.changed, before or self.changed\n',
        replacement='        rewritten, self.changed = self.changed and not before, before or self.changed\n',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_a_between_is_rewritten_next_to_a_comparison_that_is_too',
    ),
    Mutant(
        name='sqlite-trigger-having-key-not-in-the-output-has-no-collation',
        source_path='matview/dialects/sqlite.py',
        original='"STORED", (c_def.effective_collation or "BINARY").upper()',
        replacement='"STORED", "BINARY"',
        target_test='test_sqlite_trigger_affinity.CollationTests.test_a_stored_group_key_of_another_collation_in_having',
    ),
    Mutant(
        name='sqlite-result-a-real-arm-is-stable-under-a-numeric-column',
        source_path='matview/sqlite_affinity.py',
        original='    "INTEGER": frozenset({"INTEGER", "NUMERIC"}),\n    "NUMERIC": frozenset({"INTEGER", "NUMERIC"}),\n    "REAL"',
        replacement='    "INTEGER": frozenset({"INTEGER", "NUMERIC"}),\n    "NUMERIC": frozenset({"INTEGER", "NUMERIC", "REAL"}),\n    "REAL"',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_a_real_arm_under_a_numeric_column_and_a_string_arm_under_an_integer_one_are_refused',
    ),
    Mutant(
        name='sqlite-result-a-string-arm-is-stable-under-any-column',
        source_path='matview/sqlite_affinity.py',
        original='(leaf.kind == "STRING" and klass == "TEXT")',
        replacement='(leaf.kind == "STRING")',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_a_real_arm_under_a_numeric_column_and_a_string_arm_under_an_integer_one_are_refused',
    ),
    Mutant(
        name='sqlite-trigger-a-boolean-element-of-a-row-value-is-kept-as-a-boolean',
        source_path='matview/sqlite_trigger_affinity.py',
        original='    if isinstance(inner, sqlglot_exp.Boolean):\n',
        replacement='    if False:\n',
        target_test='test_sqlite_trigger_affinity.CollationTests.test_a_boolean_element_of_a_row_value_is_the_number_it_stands_for',
    ),
    Mutant(
        name='sqlite-trigger-a-parenthesized-boolean-element-is-kept-as-a-boolean',
        source_path='matview/sqlite_trigger_affinity.py',
        original='    while isinstance(inner, sqlglot_exp.Paren):\n        inner = inner.this\n',
        replacement='',
        target_test='test_sqlite_trigger_affinity.CollationTests.test_a_boolean_element_of_a_row_value_is_the_number_it_stands_for',
    ),
    Mutant(
        name='sqlite-trigger-collation-the-conversion-is-not-distributed-over-the-comparison',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if collated and isinstance((pair.left, pair.right)[pair.converted], sqlglot_exp.Case):  # else a literal: it has no collation\n',
        replacement='        if False:\n',
        target_test='test_sqlite_trigger_affinity.CollationTests.test_a_comparison_of_every_pair_of_operands',
    ),
    Mutant(
        name='sqlite-trigger-collation-the-distributed-comparison-swaps-its-operands',
        source_path='matview/sqlite_trigger_affinity.py',
        original='            operands[pair.converted] = value.copy()\n',
        replacement='            operands[1 - pair.converted] = value.copy()\n',
        target_test='test_sqlite_trigger_affinity.CollationTests.test_a_comparison_of_every_pair_of_operands',
    ),
    Mutant(
        name='sqlite-trigger-collation-a-right-explicit-collate-is-kept-next-to-a-left-one',
        source_path='matview/sqlite_trigger_affinity.py',
        original='            right = self._without_collate(right)\n',
        replacement='            pass\n',
        target_test='test_sqlite_trigger_affinity.CollationLeakTests.test_the_original_view_does_see_a_collation_that_the_user_wrote',
    ),
    Mutant(
        name='sqlite-trigger-collation-an-explicit-collate-in-an-in-list-is-ignored',
        source_path='matview/sqlite_trigger_affinity.py',
        original='            if not self._collation(left)[1] and any(\n                c.find_ancestor(sqlglot_exp.In) is node for v in values for c in v.find_all(sqlglot_exp.Collate)\n            ):\n                raise AffinityUnresolved(self._shown(node))\n',
        replacement='',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_what_the_rewrite_cannot_resolve_is_refused',
    ),
    Mutant(
        name='sqlite-trigger-between-is-always-split',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if rewritten:\n            node.replace(',
        replacement='        if True:\n            node.replace(',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_an_in_list_and_a_between_the_engine_converts_as_the_original_are_not_rewritten',
    ),
    Mutant(
        name='sqlite-trigger-an-in-list-is-always-rewritten',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if left_pair[0] == left_pair[1] or all(self._value_converts_alike(left, left_pair, value) for value in values):\n            return',
        replacement='        if False:\n            return',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_an_in_list_and_a_between_the_engine_converts_as_the_original_are_not_rewritten',
    ),
    Mutant(
        name='sqlite-join-alias-carries-no-collation',
        source_path='matview/dialects/sqlite.py',
        original='            name.lower(): (_sqlite_column_affinity(col.data_type, schema.strict), (col.effective_collation or "BINARY").upper())\n            for name, col in schema.columns.items()',
        replacement='            name.lower(): (_sqlite_column_affinity(col.data_type, schema.strict), "BINARY")\n            for name, col in schema.columns.items()',
        target_test='test_sqlite_trigger_affinity.CollationTests.test_joins_and_aggregates_over_two_tables',
    ),
    Mutant(
        name='sqlite-trigger-row-carries-no-collation',
        source_path='matview/dialects/base.py',
        original='            name.lower(): (_sqlite_column_affinity(col.data_type, schema is not None and schema.strict), (col.effective_collation or "BINARY").upper())\n            for name, col in (schema.columns.items() if schema else ())',
        replacement='            name.lower(): (_sqlite_column_affinity(col.data_type, schema is not None and schema.strict), "BINARY")\n            for name, col in (schema.columns.items() if schema else ())',
        target_test='test_sqlite_trigger_affinity.CollationTests.test_a_comparison_of_every_pair_of_operands',
    ),
    Mutant(
        name='sqlite-trigger-an-in-value-is-assumed-to-hold-anything',
        source_path='matview/sqlite_trigger_affinity.py',
        original='(left_pair, ("NONE", "NONE")), (left_pair[0], held))',
        replacement='(left_pair, ("NONE", "NONE")), (left_pair[0], "NONE"))',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_an_in_list_and_a_between_the_engine_converts_as_the_original_are_not_rewritten',
    ),
    Mutant(
        name='sqlite-trigger-an-integer-text-is-not-folded-to-the-number',
        source_path='matview/sqlite_trigger_affinity.py',
        original='            if self._plain_integer(peeled.name):\n',
        replacement='            if False:\n',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_a_literal_that_the_conversion_would_not_change_is_not_wrapped',
    ),
    Mutant(
        name='sqlite-trigger-a-word-is-converted-by-the-engine',
        source_path='matview/sqlite_trigger_affinity.py',
        original='            if peeled.name.isascii() and peeled.name.isalpha():\n                return node.copy()',
        replacement='            if False:\n                return node.copy()',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_a_literal_that_the_conversion_would_not_change_is_not_wrapped',
    ),
    Mutant(
        name='sqlite-trigger-an-integer-is-not-folded-to-its-text',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if isinstance(digits, sqlglot_exp.Literal) and not digits.is_string and self._plain_integer(digits.name):',
        replacement='        if False:',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_the_row_of_a_text_column_is_compared_as_text',
    ),
    Mutant(
        name='sqlite-trigger-a-large-integer-is-folded',
        source_path='matview/sqlite_trigger_affinity.py',
        original=' and str(int(text)) == text and abs(int(text)) < 2**53',
        replacement=' and str(int(text)) == text',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_a_literal_that_the_conversion_would_not_change_is_not_wrapped',
    ),
    Mutant(
        name='sqlite-trigger-a-leading-zero-integer-is-folded',
        source_path='matview/sqlite_trigger_affinity.py',
        original=' and str(int(text)) == text and abs(int(text)) < 2**53',
        replacement=' and abs(int(text)) < 2**53',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_a_literal_that_the_conversion_would_not_change_is_not_wrapped',
    ),
    Mutant(
        name='sqlite-trigger-minus-zero-is-folded-to-its-text',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        negative = isinstance(peeled, sqlglot_exp.Neg) and peeled.this.name != "0"',
        replacement='        negative = isinstance(peeled, sqlglot_exp.Neg)',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_the_row_of_a_text_column_is_compared_as_text',
    ),
    Mutant(
        name='sqlite-affinity-a-float-literal-is-not-a-literal',
        source_path='matview/sqlite_affinity.py',
        original='            return [Leaf("INT" if node.name.isdigit() else "REAL")]',
        replacement='            return [Leaf("INT")] if node.name.isdigit() else [_OTHER]',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_shapes_over_loosely_typed_tables',
    ),
    Mutant(
        name='sqlite-affinity-a-negative-float-literal-is-an-expression',
        source_path='matview/sqlite_affinity.py',
        original='                return [Leaf("INT" if number.name.isdigit() else "REAL")]',
        replacement='                return [Leaf("INT")] if number.name.isdigit() else [Leaf("EXPR")]',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_shapes_over_loosely_typed_tables',
    ),
    Mutant(
        name='sqlite-affinity-a-real-column-converts-a-float-literal',
        source_path='matview/sqlite_affinity.py',
        original='        if leaf.kind == "REAL" and klass == "REAL":\n            continue',
        replacement='        if False:\n            continue',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_shapes_over_loosely_typed_tables',
    ),
    Mutant(
        name='sqlite-affinity-a-float-literal-fits-an-integer-column',
        source_path='matview/sqlite_affinity.py',
        original='        if leaf.kind == "REAL" and klass == "REAL":\n            continue',
        replacement='        if leaf.kind == "REAL":\n            continue',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_numeric_arms_a_stored_column_would_convert_are_refused_with_a_remedy',
    ),
    Mutant(
        name='sqlite-affinity-the-implicit-rowid-is-unknown',
        source_path='matview/sqlite_affinity.py',
        original='            if not found and wanted in _ROWID_NAMES and self._is_base_table(source):',
        replacement='            if False:',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_shapes_over_loosely_typed_tables',
    ),
    Mutant(
        name='sqlite-affinity-a-cte-column-list-is-ignored',
        source_path='matview/sqlite_affinity.py',
        original='                return [(name, leaves) for name, (_, leaves) in zip(named, derived)] if len(named) == len(derived) else None',
        replacement='                return derived',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_shapes_over_loosely_typed_tables',
    ),
    Mutant(
        name='sqlite-affinity-before-3-44-any-arm-decides-a-typeless-column',
        source_path='matview/sqlite_affinity.py',
        original='        first = [leaf for leaf in leaves if leaf.first]',
        replacement='        first = list(leaves)',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_a_column_without_a_declared_type_is_told_from_an_expression_by_its_source',
    ),
    Mutant(
        name='sqlite-affinity-before-3-44-an-untraced-arm-is-guessed',
        source_path='matview/sqlite_affinity.py',
        original='        if first and first[0].kind != "OTHER" and not any(leaf.kind == "OTHER" for leaf in leaves):',
        replacement='        if first:',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_a_source_that_is_not_known_is_not_guessed_at_before_3_44',
    ),
    Mutant(
        name='sqlite-affinity-nested-first-arm-is-assumed-single',
        source_path='matview/sqlite_affinity.py',
        original='[dataclasses.replace(leaf, first=True) for leaf in leaves] if len(leaves) == 1 else leaves for leaves in row]',
        replacement='[dataclasses.replace(leaf, first=True) for leaf in leaves] for leaves in row]',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_a_column_without_a_declared_type_is_told_from_an_expression_by_its_source',
    ),
    Mutant(
        name='sqlite-any-is-numeric-in-a-strict-table',
        source_path='matview/sql_frontend.py',
        original='    if not strict and (declared_type or "").strip().upper() == "ANY":',
        replacement='    if (declared_type or "").strip().upper() == "ANY":',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_shapes_over_strict_tables',
    ),
    Mutant(
        name='sqlite-any-is-blob-outside-a-strict-table',
        source_path='matview/sql_frontend.py',
        original='    if not strict and (declared_type or "").strip().upper() == "ANY":',
        replacement='    if False:',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_shapes_over_loosely_typed_tables',
    ),
    Mutant(
        name='sqlite-reader-expression-column-has-no-collation',
        source_path='matview/dialects/sqlite.py',
        original='        if expected is None or expected[1] == "BINARY":\n            return item\n',
        replacement='        if True:\n            return item\n',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_shapes_over_loosely_typed_tables',
    ),
    Mutant(
        name='sqlite-row-value-equality-is-any-element',
        source_path='matview/sqlite_trigger_affinity.py',
        original='            joined = _joined(sqlglot_exp.And, parts)\n        elif kind in (sqlglot_exp.NEQ',
        replacement='            joined = _joined(sqlglot_exp.Or, parts)\n        elif kind in (sqlglot_exp.NEQ',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_a_row_value_is_compared_by_element',
    ),
    Mutant(
        name='sqlite-row-value-inequality-is-all-elements',
        source_path='matview/sqlite_trigger_affinity.py',
        original='            joined = _joined(sqlglot_exp.Or, parts)\n        elif kind in (sqlglot_exp.LT',
        replacement='            joined = _joined(sqlglot_exp.And, parts)\n        elif kind in (sqlglot_exp.LT',
        target_test='test_sqlite_trigger_affinity.RewriteTests.test_a_row_value_is_compared_by_element',
    ),
    Mutant(
        name='sqlite-row-value-order-last-element-is-strict',
        source_path='matview/sqlite_trigger_affinity.py',
        original='                decided = (kind if last else strict)(this=a.copy(), expression=b.copy())',
        replacement='                decided = strict(this=a.copy(), expression=b.copy())',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_row_values_are_compared_element_by_element',
    ),
    Mutant(
        name='sqlite-row-value-order-ignores-the-earlier-elements',
        source_path='matview/sqlite_trigger_affinity.py',
        original='                    equal = sqlglot_exp.EQ(this=a.copy(), expression=b.copy())\n                    parts.append(equal)',
        replacement='                    equal = sqlglot_exp.NEQ(this=a.copy(), expression=b.copy())\n                    parts.append(equal)',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_row_values_are_compared_element_by_element',
    ),
    Mutant(
        name='sqlite-row-value-in-list-is-not-expanded',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if isinstance(self._peel(left), sqlglot_exp.Tuple):\n            self._row_in(node, values)\n            return\n',
        replacement='',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_row_values_are_compared_element_by_element',
    ),
    Mutant(
        name='sqlite-affinity-a-using-column-comes-from-every-source',
        source_path='matview/sqlite_affinity.py',
        original='        return list(candidates[0])\n\n    def _arm',
        replacement='        return [leaf for leaves in candidates for leaf in leaves]\n\n    def _arm',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_the_column_of_a_using_join_and_the_rowid_of_a_joined_table',
    ),
    Mutant(
        name='sqlite-affinity-a-column-called-oid-is-the-rowid',
        source_path='matview/sqlite_affinity.py',
        original='            if not found and wanted in _ROWID_NAMES and self._is_base_table(source):',
        replacement='            if wanted in _ROWID_NAMES and self._is_base_table(source):',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_the_column_of_a_using_join_and_the_rowid_of_a_joined_table',
    ),
    Mutant(
        name='sqlite-trigger-between-upper-bound-is-exclusive',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        upper = sqlglot_exp.LTE(this=operand.copy(), expression=high.copy())',
        replacement='        upper = sqlglot_exp.LT(this=operand.copy(), expression=high.copy())',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_in_between_and_case',
    ),
    Mutant(
        name='sqlite-trigger-between-lower-bound-is-exclusive',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        lower = sqlglot_exp.GTE(this=operand.copy(), expression=low.copy())',
        replacement='        lower = sqlglot_exp.GT(this=operand.copy(), expression=low.copy())',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_in_between_and_case',
    ),
    Mutant(
        name='sqlite-trigger-a-collate-operand-is-not-peeled',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        while isinstance(node, (sqlglot_exp.Paren, sqlglot_exp.Collate)):',
        replacement='        while isinstance(node, sqlglot_exp.Paren):',
        target_test='test_sqlite_trigger_affinity.ComparisonTests.test_in_between_and_case',
    ),
    Mutant(
        name='sqlite-affinity-a-recursive-reference-adds-no-leaves',
        source_path='matview/sqlite_affinity.py',
        original='                found = self._merged([current, *(self._arm(arm, depth + 1) for arm in recursive)])',
        replacement='                found = current',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_the_leaves_of_a_recursive_cte_column_are_those_of_all_its_arms',
    ),
    Mutant(
        name='sqlite-affinity-a-recursive-cte-is-traced-as-a-plain-one',
        source_path='matview/sqlite_affinity.py',
        original='self._recursive_cte(name, cte, depth) if _refers_to(cte, name) else self._derived(cte, depth)',
        replacement='self._recursive_cte(name, cte, depth) if False else self._derived(cte, depth)',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_the_leaves_of_a_recursive_cte_column_are_those_of_all_its_arms',
    ),
    Mutant(
        name='sqlite-affinity-a-recursive-cte-stops-after-one-round',
        source_path='matview/sqlite_affinity.py',
        original='_FIXPOINT_ROUNDS = 6 ',
        replacement='_FIXPOINT_ROUNDS = 1 ',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_the_leaves_of_a_recursive_cte_column_are_those_of_all_its_arms',
    ),
    Mutant(
        name='sqlite-affinity-a-concatenation-is-an-unknown-expression',
        source_path='matview/sqlite_affinity.py',
        original='            return [Leaf("STRING")]  # ``a || b``',
        replacement='            return [Leaf("EXPR")]  # ``a || b``',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_the_leaves_of_a_recursive_cte_column_are_those_of_all_its_arms',
    ),
    Mutant(
        name='sqlite-affinity-one-leaf-of-another-affinity-is-the-column-itself',
        source_path='matview/sqlite_affinity.py',
        original='    if klass in ("INTEGER", "TEXT") and len(leaves) == 1 and not (leaves[0].kind == "BASE" and leaves[0].affinity != klass):',
        replacement='    if klass in ("INTEGER", "TEXT") and len(leaves) == 1:',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_one_column_of_another_affinity_than_the_view_column_is_not_stored_as_the_view_column',
    ),
    Mutant(
        name='sqlite-affinity-a-using-column-behind-an-outer-join-is-the-first-source-only',
        source_path='matview/sqlite_affinity.py',
        original='        if len(candidates) > 1 and any(join.args.get("side") in ("RIGHT", "FULL") for join in arm.args.get("joins") or []):',
        replacement='        if False:',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_a_using_column_behind_an_outer_join_has_the_leaves_of_both_tables',
    ),
    Mutant(
        name='sqlite-trigger-operator-grouping-not-guarded',
        source_path='matview/sqlite_trigger_affinity.py',
        original='    require_sqlite_grouping(item)\n',
        replacement='    pass\n',
        target_test='test_sqlite_trigger_affinity.OperatorGroupingTests.test_the_operators_sqlglot_ranks_otherwise_are_refused_with_the_remedy',
    ),
    Mutant(
        name='sqlite-precedence-comparison-ranked-with-equality',
        source_path='matview/sqlite_expression.py',
        original='    **dict.fromkeys(("<", "<=", ">", ">="), 5),\n',
        replacement='    **dict.fromkeys(("<", "<=", ">", ">="), 4),\n',
        target_test='test_sqlite_expression_fidelity.PrecedenceTableTests.test_two_operators_without_parentheses_group_as_the_table_says',
    ),
    Mutant(
        name='sqlite-precedence-bit-operators-ranked-with-addition',
        source_path='matview/sqlite_expression.py',
        original='    **dict.fromkeys(("&", "|", "<<", ">>"), 7),\n',
        replacement='    **dict.fromkeys(("&", "|", "<<", ">>"), 8),\n',
        target_test='test_sqlite_expression_fidelity.PrecedenceTableTests.test_two_operators_without_parentheses_group_as_the_table_says',
    ),
    Mutant(
        name='sqlite-trigger-truth-test-converted-like-a-comparison',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if self._is_truth_test(node):\n            self._require_call_free_list_operand(node)\n            return node\n',
        replacement='',
        target_test='test_sqlite_trigger_affinity.TruthTestViewTests.test_every_column_against_every_spelling_of_a_test_of_truth',
    ),
    Mutant(
        name='sqlite-merged-using-column-stored-under-the-affinity-of-the-first',
        source_path='matview/sqlite_affinity.py',
        original='        leaf.merged and leaf.kind in ("BASE", "CAST") and',
        replacement='        False and leaf.kind in ("BASE", "CAST") and',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_a_merged_using_column_of_other_affinities_is_not_stored_under_the_affinity_of_the_first',
    ),
    Mutant(
        name='sqlite-compound-literal-arm-not-announced',
        source_path='matview/sqlite_affinity.py',
        original='    if leaf.kind == "NULL" or leaf.merged:\n        return None\n',
        replacement='    if leaf.kind in ("NULL", "INT", "REAL", "STRING", "EXPR") or leaf.merged:\n        return None\n',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_a_literal_or_an_expression_arm_next_to_a_column_is_announced',
    ),
    Mutant(
        name='sqlite-trigger-empty-in-list-converts-its-operand',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if not values and node.args.get("query") is None:\n            return  # ',
        replacement='        if False:\n            return  # ',
        target_test='test_sqlite_expression_fidelity.InListTests.test_a_list_that_is_empty_or_a_values_is_evaluated_as_the_original_is',
    ),
    Mutant(
        name='sqlite-key-collation-passes-a-unary-minus',
        source_path='matview/key_collation.py',
        original='    if isinstance(node, (E.Paren, E.Cast, E.Pos, E.TryCast)):\n        inner = node.this\n',
        replacement='    if isinstance(node, (E.Paren, E.Cast, E.Pos, E.Neg, E.TryCast)):\n        inner = node.this\n',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_the_collation_of_a_column_passes_a_unary_plus_a_cast_and_parentheses_and_nothing_else',
    ),
    Mutant(
        name='sqlite-cast-type-name-loses-its-quotes',
        source_path='matview/sqlite_expression.py',
        original='\'"\' + token.text.replace(\'"\', \'""\') + \'"\' if token.token_type == TokenType.IDENTIFIER else token.text',
        replacement='token.text',
        target_test='test_sqlite_expression_fidelity.CastTests.test_a_cast_of_any_type_and_value_is_read_and_written_back_as_the_engine_reads_it',
    ),
    Mutant(
        name='sqlite-cast-value-is-not-a-full-expression',
        source_path='matview/sqlite_expression.py',
        original='value = self._parse_assignment()',
        replacement='value = self._parse_bitwise()',
        target_test='test_sqlite_expression_fidelity.CastTests.test_a_cast_of_any_type_and_value_is_read_and_written_back_as_the_engine_reads_it',
    ),
    Mutant(
        name='sqlite-repeated-operand-bound-is-exclusive',
        source_path='matview/sqlite_trigger_affinity.py',
        original='> _MAX_REPEATED_OPERAND:',
        replacement='>= _MAX_REPEATED_OPERAND:',
        target_test='test_sqlite_trigger_affinity.RewriteSizeTests.test_an_operand_the_rewrite_repeats_may_have_the_bound_nodes_and_not_one_more_in_every_place_it_is_repeated',
    ),
    Mutant(
        name='sqlite-text-conversion-repeats-its-operand-unbounded',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        _repeated(node)\n        x = self._sql(self._bare(node))\n        return parse_expression(f"CASE WHEN typeof({x}) IN',
        replacement='        x = self._sql(self._bare(node))\n        return parse_expression(f"CASE WHEN typeof({x}) IN',
        target_test='test_sqlite_trigger_affinity.RewriteSizeTests.test_an_operand_the_rewrite_repeats_may_have_the_bound_nodes_and_not_one_more_in_every_place_it_is_repeated',
    ),
    Mutant(
        name='sqlite-tier2-probe-keeps-the-affinity-of-the-trigger-row',
        source_path='matview/maintenance/tier2.py',
        original='            return self._sqlite_exact_probe_comparisons(sql, alias_by_idx, set(row_indexes), condition)\n',
        replacement='            return sql\n',
        target_test='test_p2_window_partition_scoping.TestTier2OuterJoinGroupScoping.test_sqlite_join_key_affinity_mix_matches_live_view',
    ),
    Mutant(
        name='sqlite-tier2-probe-recomputes-every-group',
        source_path='matview/maintenance/tier2.py',
        original='            return self._sqlite_exact_probe_comparisons(sql, alias_by_idx, set(row_indexes), condition)\n',
        replacement='            return None\n',
        target_test='test_p2_window_partition_scoping.TestTier2OuterJoinGroupScoping.test_sqlite_tier2_join_writes_stay_o1_index_driven',
    ),
    Mutant(
        name='sqlite-printed-operand-moved-under-an-operator-is-not-enclosed',
        source_path='matview/sqlite_expression.py',
        original='    enclose_by_sqlite_precedence(enclosed)\n    # sqlglot prints ``~ ~b``',
        replacement='    # sqlglot prints ``~ ~b``',
        target_test='test_sqlite_expression_fidelity.RewrittenGroupingTests.test_a_loose_operand_copied_into_a_new_operator_keeps_its_grouping',
    ),
    Mutant(
        name='sqlite-synthesized-parenthesis-hides-the-grouping',
        source_path='matview/sqlite_expression.py',
        original='    while _synthesized(inner):\n        inner = inner.this\n',
        replacement='    inner = node\n',
        target_test='test_sqlite_expression_fidelity.OperatorMixTests.test_chains_of_three_operators_are_evaluated_as_the_original_is_or_refused',
    ),
    Mutant(
        name='sqlite-operator-word-read-as-a-name-is-trusted',
        source_path='matview/sqlite_expression.py',
        original='        if not name.args.get("quoted") and name.name.upper() in _OPERATOR_WORDS:',
        replacement='        if False:',
        target_test='test_sqlite_expression_fidelity.OperatorMixTests.test_the_bounds_of_a_between_may_hold_the_operators_of_the_engine',
    ),
    Mutant(
        name='sqlite-real-operand-in-a-values-is-rewritten-as-a-list',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if any(self._affinities(element)[0] == "REAL" for element in elements):\n            raise AffinityUnresolved(self._shown(node), self._written_out(node.this, values))\n',
        replacement='        return\n',
        target_test='test_sqlite_expression_fidelity.InListTests.test_a_real_operand_compared_with_a_values_or_a_row_list_is_exact_or_refused',
    ),
    Mutant(
        name='sqlite-collate-inside-a-row-reaches-the-expression-around',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if any(True for _ in node.find_all(sqlglot_exp.Collate)):\n            raise AffinityUnresolved(self._shown(node))\n',
        replacement='        return\n',
        target_test='test_sqlite_expression_fidelity.RowCollationTests.test_a_collate_in_a_row_does_not_reach_the_expression_around_it',
    ),
    Mutant(
        name='sqlite-collate-of-a-between-bound-reaches-the-expression-around',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        self._require_collation_free(low)\n        self._require_collation_free(high)\n',
        replacement='',
        target_test='test_sqlite_expression_fidelity.BetweenCollationTests.test_a_collate_of_a_bound_does_not_reach_the_expression_around_the_between',
    ),
    Mutant(
        name='sqlite-converted-literal-loses-its-collate',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if holder is None:\n            return replacement\n        holder.set("this", replacement)\n        return wrapped\n',
        replacement='        return replacement\n',
        target_test='test_sqlite_expression_fidelity.ExplicitCollationTests.test_a_literal_the_rewrite_converts_keeps_its_collate',
    ),
    Mutant(
        name='sqlite-row-comparison-bound-dropped',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        _repeated(*left.expressions, *right.expressions)  # each is repeated in the comparisons of the pairs\n',
        replacement='',
        target_test='test_sqlite_trigger_affinity.RewriteSizeTests.test_an_operand_the_rewrite_repeats_may_have_the_bound_nodes_and_not_one_more_in_every_place_it_is_repeated',
    ),
    Mutant(
        name='sqlite-stored-column-refusal-blames-the-view',
        source_path='matview/manager.py',
        original='limitation of the store matview builds for this shape, not an error in the view.',
        replacement='matview defect: please report it.',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_a_store_that_would_not_have_the_collation_of_the_view_is_refused_with_a_remedy_and_without_blame',
    ),
    Mutant(
        name='sqlite-values-in-list-has-a-column-with-an-affinity-of-its-own',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if any(self._affinities(element)[0] != "NONE" for row in rows for element in row.expressions):\n            raise AffinityUnresolved(self._shown(node), self._written_out(node.this, listed))\n',
        replacement='',
        target_test='test_sqlite_expression_fidelity.InListTests.test_a_list_that_is_empty_or_a_values_is_evaluated_as_the_original_is',
    ),
    Mutant(
        name='sqlite-truth-test-ignores-in-empty',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        return isinstance(right, sqlglot_exp.Boolean) or (isinstance(right, sqlglot_exp.In) and self._is_empty_list(right))\n',
        replacement='        return isinstance(right, sqlglot_exp.Boolean)\n',
        target_test='test_sqlite_expression_fidelity.TruthTestOperandTests.test_a_test_of_truth_is_left_alone_and_a_comparison_with_the_same_value_is_converted',
    ),
    Mutant(
        name='sqlite-truth-test-ignores-not-in-empty',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if isinstance(right, sqlglot_exp.Not) and right.meta.get(POSTFIX_NOT):\n            return right.this, True\n',
        replacement='',
        target_test='test_sqlite_expression_fidelity.TruthTestOperandTests.test_a_test_of_truth_is_left_alone_and_a_comparison_with_the_same_value_is_converted',
    ),
    Mutant(
        name='sqlite-truth-test-reads-not-of-in-empty-as-the-operator-not-in',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if isinstance(right, sqlglot_exp.Not) and right.meta.get(POSTFIX_NOT):\n',
        replacement='        if isinstance(right, sqlglot_exp.Not):\n',
        target_test='test_sqlite_expression_fidelity.TruthTestOperandTests.test_a_test_of_truth_is_left_alone_and_a_comparison_with_the_same_value_is_converted',
    ),
    Mutant(
        name='sqlite-not-in-empty-is-printed-as-not-of-in',
        source_path='matview/sqlite_dialect.py',
        original='            expression.meta.get(POSTFIX_NOT)\n',
        replacement='            False\n',
        target_test='test_sqlite_expression_fidelity.TruthTestOperandTests.test_a_test_of_truth_is_left_alone_and_a_comparison_with_the_same_value_is_converted',
    ),
    Mutant(
        name='sqlite-guard-refuses-a-not-before-the-right-operand',
        source_path='matview/sqlite_expression.py',
        original='            if is_right and isinstance(operator, sqlglot_exp.Binary) and _is_prefix_not(operand):\n',
        replacement='            if False:\n',
        target_test='test_sqlite_expression_fidelity.OperatorMixTests.test_a_not_in_front_of_the_right_operand_is_read_as_the_engine_reads_it',
    ),
    Mutant(
        name='sqlite-guard-trusts-a-not-in-a-between-bound',
        source_path='matview/sqlite_expression.py',
        original='            if is_right and isinstance(operator, sqlglot_exp.Binary) and _is_prefix_not(operand):\n',
        replacement='            if is_right and _is_prefix_not(operand):\n',
        target_test='test_sqlite_expression_fidelity.OperatorMixTests.test_the_bounds_of_a_between_may_hold_the_operators_of_the_engine',
    ),
    Mutant(
        name='sqlite-guard-does-not-look-through-the-parenthesis-of-sqlglot-for-a-not',
        source_path='matview/sqlite_expression.py',
        original='    while _synthesized(node):\n        node = node.this\n    return isinstance(node, sqlglot_exp.Not) and not node.meta.get(POSTFIX_NOT)',
        replacement='    return isinstance(node, sqlglot_exp.Not) and not node.meta.get(POSTFIX_NOT)',
        target_test='test_sqlite_expression_fidelity.OperatorMixTests.test_a_not_in_front_of_the_right_operand_is_read_as_the_engine_reads_it',
    ),
    Mutant(
        name='sqlite-guard-trusts-the-not-of-a-postfix-not-in',
        source_path='matview/sqlite_expression.py',
        original='    return isinstance(node, sqlglot_exp.Not) and not node.meta.get(POSTFIX_NOT)',
        replacement='    return isinstance(node, sqlglot_exp.Not)',
        target_test='test_sqlite_expression_fidelity.OperatorMixTests.test_every_mix_of_two_operators_is_evaluated_as_the_original_is_or_refused',
    ),
    Mutant(
        name='sqlite-row-in-list-compares-each-row-by-its-own-affinities',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if any(not isinstance(row, sqlglot_exp.Tuple) for row in rows) or any(\n            self._affinities(element)[0] != "NONE" for row in rows for element in row.expressions\n        ):\n',
        replacement='        if any(not isinstance(row, sqlglot_exp.Tuple) for row in rows):\n',
        target_test='test_sqlite_expression_fidelity.InListTests.test_a_list_of_row_values_is_compared_by_the_affinities_of_its_last_row',
    ),
    Mutant(
        name='sqlite-remedy-of-a-list-with-values-of-their-own-affinity-is-the-general-one',
        source_path='matview/sqlite_trigger_affinity.py',
        original='            raise AffinityUnresolved(self._shown(node), self._written_out(node.this, listed))\n',
        replacement='            raise AffinityUnresolved(self._shown(node))\n',
        target_test='test_sqlite_trigger_affinity.RemedyTests.test_every_refusal_names_a_remedy_and_the_remedy_is_exact',
    ),
    Mutant(
        name='sqlite-remedy-of-a-real-operand-against-values-is-the-general-one',
        source_path='matview/sqlite_trigger_affinity.py',
        original='            raise AffinityUnresolved(self._shown(node), self._written_out(node.this, values))\n\n    def _in(',
        replacement='            raise AffinityUnresolved(self._shown(node))\n\n    def _in(',
        target_test='test_sqlite_trigger_affinity.RemedyTests.test_every_refusal_names_a_remedy_and_the_remedy_is_exact',
    ),
    Mutant(
        name='sqlite-remedy-of-a-row-list-with-a-column-is-the-general-one',
        source_path='matview/sqlite_trigger_affinity.py',
        original='            raise AffinityUnresolved(self._shown(node), self._written_out(node.this, values))\n        _repeated(node.this)',
        replacement='            raise AffinityUnresolved(self._shown(node))\n        _repeated(node.this)',
        target_test='test_sqlite_trigger_affinity.RemedyTests.test_every_refusal_names_a_remedy_and_the_remedy_is_exact',
    ),
    Mutant(
        name='sqlite-remedy-names-the-trigger-row',
        source_path='matview/sqlite_trigger_affinity.py',
        original='            if column.table.upper() in ("NEW", "OLD"):\n                column.set("table", None if self.row_name',
        replacement='            if False:\n                column.set("table", None if self.row_name',
        target_test='test_sqlite_trigger_affinity.RemedyTests.test_every_refusal_names_a_remedy_and_the_remedy_is_exact',
    ),
    Mutant(
        name='sqlite-between-low-bound-with-a-collate-is-not-refused',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        self._require_collation_free(low)\n',
        replacement='',
        target_test='test_sqlite_expression_fidelity.BetweenCollationTests.test_a_collate_of_a_bound_does_not_reach_the_expression_around_the_between',
    ),
    Mutant(
        name='sqlite-converted-number-literal-loses-its-collate',
        source_path='matview/sqlite_trigger_affinity.py',
        original='return self._in_place_of_core(node, sqlglot_exp.Literal.number(peeled.name))',
        replacement='return sqlglot_exp.Literal.number(peeled.name)',
        target_test='test_sqlite_expression_fidelity.ExplicitCollationTests.test_a_literal_the_rewrite_converts_keeps_its_collate',
    ),
    Mutant(
        name='sqlite-text-key-probe-guard-is-dropped',
        source_path='matview/sqlite_trigger_affinity.py',
        original='typeof({self._sql(row)}) NOT IN (\'integer\', \'real\')")',
        replacement='typeof({self._sql(row)}) IS NOT NULL")',
        target_test='test_sqlite_maintenance_cost.TextKeyProbeCostTests.test_the_probe_of_an_untyped_key_into_a_text_column_uses_the_index_and_is_exact',
    ),
    Mutant(
        name='sqlite-text-key-probe-ignores-the-position-of-the-comparison',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if not (self.condition and isinstance(node, sqlglot_exp.EQ) and self._is_decisive(node)):',
        replacement='        if not (self.condition and isinstance(node, sqlglot_exp.EQ)):',
        target_test='test_sqlite_maintenance_cost.TextKeyProbeCostTests.test_a_comparison_that_does_not_decide_a_condition_keeps_its_three_valued_result',
    ),
    Mutant(
        name='sqlite-text-key-probe-is-not-asked-for-a-join-condition',
        source_path='matview/maintenance/join.py',
        original='"NEW", condition=True)',
        replacement='"NEW")',
        target_test='test_sqlite_maintenance_cost.TextKeyProbeCostTests.test_the_probe_of_an_untyped_key_into_a_text_column_uses_the_index_and_is_exact',
    ),
    Mutant(
        name='sqlite-printed-chain-of-bitwise-not-is-not-separated',
        source_path='matview/sqlite_expression.py',
        original='        inner.set("this", sqlglot_exp.Paren(this=inner.this))\n',
        replacement='        pass\n',
        target_test='test_sqlite_expression_fidelity.UnaryChainTests.test_every_chain_of_prefix_operators_is_evaluated_as_the_original_is_or_refused',
    ),
    Mutant(
        name='sqlite-merged-using-column-accepts-a-leaf-of-no-affinity',
        source_path='matview/sqlite_affinity.py',
        original='and leaf.affinity not in _MERGED_STABLE.get(klass, {klass})',
        replacement='and leaf.affinity not in _MERGED_STABLE.get(klass, {klass}) | {"BLOB"}',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_a_merged_using_column_of_other_affinities_is_not_stored_under_the_affinity_of_the_first',
    ),
    Mutant(
        name='sqlite-merged-using-leaves-count-as-arms-of-a-compound',
        source_path='matview/sqlite_affinity.py',
        original='    if leaf.kind == "NULL" or leaf.merged:\n        return None\n',
        replacement='    if leaf.kind == "NULL":\n        return None\n',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_a_column_that_using_merges_is_not_an_arm_of_a_compound',
    ),
    Mutant(
        name='sqlite-untraceable-arm-of-a-compound-is-ignored',
        source_path='matview/sqlite_affinity.py',
        original='    if leaf.kind == "OTHER":\n        return "?"\n',
        replacement='    if leaf.kind == "OTHER":\n        return None\n',
        target_test='test_sqlite_result_affinity.ResultStorageTests.test_an_arm_that_cannot_be_traced_disagrees_with_every_other_arm',
    ),
    Mutant(
        name='sqlite-json-arrow-key-is-read-as-a-path',
        source_path='matview/sqlite_dialect.py',
        original='        TokenType.ARROW: lambda self, this, operand: self.expression(sqlglot_exp.JSONExtract(this=this, expression=operand)),\n',
        replacement='        TokenType.ARROW: lambda self, this, operand: self.expression(sqlglot_exp.JSONExtract(this=this, expression=self.dialect.to_json_path(operand))),\n',
        target_test='test_sqlite_trigger_affinity.JsonKeyViewTests.test_a_json_key_is_kept_as_written',
    ),
    Mutant(
        name='sqlite-json-double-arrow-key-is-read-as-a-path',
        source_path='matview/sqlite_dialect.py',
        original='            sqlglot_exp.JSONExtractScalar(this=this, expression=operand)\n',
        replacement='            sqlglot_exp.JSONExtractScalar(this=this, expression=self.dialect.to_json_path(operand))\n',
        target_test='test_sqlite_expression_fidelity.PrintedExpressionTests.test_the_right_operand_of_a_json_arrow_is_printed_as_written',
    ),
    Mutant(
        name='sqlite-star-lists-the-merged-column-of-every-source',
        source_path='matview/sqlite_affinity.py',
        original='        return frozenset(names & {name for name, _ in provided_by[index]})\n',
        replacement='        return frozenset()\n',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_a_star_over_a_using_or_natural_join_is_the_columns_it_lists',
    ),
    Mutant(
        name='sqlite-star-natural-join-merges-nothing',
        source_path='matview/sqlite_affinity.py',
        original='            names |= {name for earlier in provided_by[:index] for name, _ in earlier}\n',
        replacement='            names |= set()\n',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_a_star_over_a_using_or_natural_join_is_the_columns_it_lists',
    ),
    Mutant(
        name='sqlite-star-merged-column-ignores-the-later-sources',
        source_path='matview/sqlite_affinity.py',
        original='                    other for later in range(index + 1, len(sources)) if name in omitted[later]\n',
        replacement='                    other for later in range(index + 1, len(sources)) if False\n',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_a_star_over_a_using_or_natural_join_is_the_columns_it_lists',
    ),
    Mutant(
        name='sqlite-star-omits-the-column-of-the-first-source',
        source_path='matview/sqlite_affinity.py',
        original='        if index == 0:\n            return frozenset()\n        join = joins[index - 1]\n',
        replacement='        join = joins[index - 1]\n',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_a_star_over_a_using_or_natural_join_is_the_columns_it_lists',
    ),
    Mutant(
        name='sqlite-group-key-strictness-ignored',
        source_path='matview/dialects/sqlite.py',
        original='            strict = table.strict\n',
        replacement='            strict = False\n',
        target_test='test_sqlite_trigger_affinity.PointedTests.test_a_group_key_is_strict_when_its_own_table_is_not_when_another_has_the_same_definition',
    ),
    Mutant(
        name='sqlite-group-key-strict-by-equal-definition',
        source_path='matview/dialects/sqlite.py',
        original='            strict = table.strict\n',
        replacement='            strict = any(c_def in schema.columns.values() and schema.strict for schema in self._schemas_lower.values())\n',
        target_test='test_sqlite_trigger_affinity.PointedTests.test_a_group_key_is_strict_when_its_own_table_is_not_when_another_has_the_same_definition',
    ),
    Mutant(
        name='sqlite-tier2-probe-condition-not-decided-by-truth',
        source_path='matview/maintenance/tier2.py',
        original='remapped_on = self._tier2_probe_sql(remapped_on, alias_by_idx, row_indexes, condition=True)',
        replacement='remapped_on = self._tier2_probe_sql(remapped_on, alias_by_idx, row_indexes)',
        target_test='test_sqlite_maintenance_cost.TextKeyProbeCostTests.test_the_probe_of_the_table_that_a_left_join_keeps_uses_the_index_too',
    ),
    Mutant(
        name='sqlite-tier2-unresolved-on-condition-probed-as-written',
        source_path='matview/maintenance/tier2.py',
        original='        except UnsupportedMaterializedViewError:\n            return None\n\n',
        replacement='        except UnsupportedMaterializedViewError:\n            return sql\n\n',
        target_test='test_sqlite_trigger_affinity.PointedTests.test_an_on_condition_the_probe_cannot_resolve_is_not_probed_as_written',
    ),
    Mutant(
        name='sqlite-dialect-written-type-of-a-cast-is-not-recorded',
        source_path='matview/sqlite_dialect.py',
        original='            cast.meta[WRITTEN_TYPE] = written_type_text(self._tokens[as_tokens[-1] + 1 : self._index])\n',
        replacement='            pass\n',
        target_test='test_sqlite_trigger_affinity.WrittenSqlViewTests.test_a_cast_of_any_type_is_printed_as_written_in_every_path',
    ),
    Mutant(
        name='sqlite-dialect-cast-is-printed-as-sqlglot-prints-it',
        source_path='matview/sqlite_dialect.py',
        original='        if written is None or type(expression) is not sqlglot_exp.Cast:\n',
        replacement='        if True:\n',
        target_test='test_sqlite_trigger_affinity.WrittenSqlViewTests.test_a_cast_of_any_type_is_printed_as_written_in_every_path',
    ),
    Mutant(
        name='sqlite-dialect-the-type-is-read-from-the-first-as',
        source_path='matview/sqlite_dialect.py',
        original='as_tokens[-1] + 1 : self._index]',
        replacement='as_tokens[0] + 1 : self._index]',
        target_test='test_sqlite_trigger_affinity.WrittenSqlViewTests.test_a_cast_of_any_type_is_printed_as_written_in_every_path',
    ),
    Mutant(
        name='sqlite-dialect-postfix-not-is-not-marked',
        source_path='matview/sqlite_dialect.py',
        original='            negated.meta[POSTFIX_NOT] = True\n',
        replacement='            pass\n',
        target_test='test_sqlite_trigger_affinity.WrittenSqlViewTests.test_an_empty_not_in_as_the_right_operand_of_is_is_printed_as_written_in_every_path',
    ),
    Mutant(
        name='sqlite-dialect-quoted-type-name-loses-its-quotes',
        source_path='matview/sqlite_dialect.py',
        original='\'"\' + token.text.replace(\'"\', \'""\') + \'"\' if token.token_type == TokenType.IDENTIFIER else token.text',
        replacement='token.text',
        target_test='test_sqlite_trigger_affinity.WrittenSqlViewTests.test_a_cast_of_any_type_is_printed_as_written_in_every_path',
    ),
    Mutant(
        name='sqlite-passed-on-operand-of-mixed-results-holds-one-of-them',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        return classes.pop() if len(classes) == 1 else "NONE"\n',
        replacement='        return sorted(classes)[0]\n',
        target_test='test_sqlite_trigger_affinity.PassedOnOperandTests.test_every_operand_that_passes_a_value_on_is_compared_as_the_original_does',
    ),
    Mutant(
        name='sqlite-passed-on-operand-iif-holds-its-condition',
        source_path='matview/sqlite_trigger_affinity.py',
        original='            return [*arguments[1:], *([null] if len(arguments) == 2 else [])]\n',
        replacement='            return [*arguments, *([null] if len(arguments) == 2 else [])]\n',
        target_test='test_sqlite_maintenance_cost.PassedOnOperandCostTests.test_an_operand_of_columns_and_literals_of_one_class_is_evaluated_as_it_is',
    ),
    Mutant(
        name='sqlite-passed-on-operand-ifnull-is-not-known',
        source_path='matview/sqlite_trigger_affinity.py',
        original='("COALESCE", "IFNULL")',
        replacement='("COALESCE",)',
        target_test='test_sqlite_maintenance_cost.PassedOnOperandCostTests.test_an_operand_of_columns_and_literals_of_one_class_is_evaluated_as_it_is',
    ),
    Mutant(
        name='sqlite-passed-on-operand-case-without-else-holds-text',
        source_path='matview/sqlite_trigger_affinity.py',
        original='[node.args.get("default") or null]',
        replacement='[node.args.get("default") or sqlglot_exp.Literal.string("")]',
        target_test='test_sqlite_maintenance_cost.PassedOnOperandCostTests.test_an_operand_of_columns_and_literals_of_one_class_is_evaluated_as_it_is',
    ),
    Mutant(
        name='sqlite-remedy-of-a-join-view-is-not-qualified-by-the-written-alias',
        source_path='matview/dialects/sqlite.py',
        original='condition, row_name=target_alias\n',
        replacement='condition\n',
        target_test='test_sqlite_trigger_affinity.JoinRemedyTests.test_a_remedy_names_the_written_table_and_is_exact',
    ),
    Mutant(
        name='sqlite-empty-list-operand-with-a-call-is-a-test-of-truth',
        source_path='matview/sqlite_trigger_affinity.py',
        original='holds_call = any(not isinstance(inner, _CALL_FREE) for inner in operand.walk())',
        replacement='holds_call = False',
        target_test='test_sqlite_trigger_affinity.EmptyListTests.test_a_list_whose_operand_may_hold_a_call_is_refused_with_the_test_of_truth_as_remedy',
    ),
    Mutant(
        name='sqlite-empty-list-operand-that-stands-for-an-expression-is-a-test-of-truth',
        source_path='matview/sqlite_trigger_affinity.py',
        original='found.collation is None for column in',
        replacement='found.collation is False for column in',
        target_test='test_sqlite_trigger_affinity.EmptyListTests.test_a_list_whose_operand_may_hold_a_call_is_refused_with_the_test_of_truth_as_remedy',
    ),
    Mutant(
        name='sqlite-empty-list-remedy-tests-truth-of-a-list-that-is-false',
        source_path='matview/sqlite_trigger_affinity.py',
        original='        if not negated:  # ``y IN ()`` is false: the test is of falsehood\n',
        replacement='        if False:  # ``y IN ()`` is false: the test is of falsehood\n',
        target_test='test_sqlite_trigger_affinity.EmptyListTests.test_a_list_whose_operand_may_hold_a_call_is_refused_with_the_test_of_truth_as_remedy',
    ),
    Mutant(
        name='sqlite-empty-list-remedy-forgets-is-not',
        source_path='matview/sqlite_trigger_affinity.py',
        original='"NOT TRUE" if isinstance(node, sqlglot_exp.NullSafeNEQ) else "TRUE"',
        replacement='"TRUE"',
        target_test='test_sqlite_trigger_affinity.EmptyListTests.test_a_list_whose_operand_may_hold_a_call_is_refused_with_the_test_of_truth_as_remedy',
    ),
    Mutant(
        name='sqlite-empty-list-call-free-operand-is-refused-too',
        source_path='matview/sqlite_trigger_affinity.py',
        original='sqlglot_exp.Cast, sqlglot_exp.Case, sqlglot_exp.If, sqlglot_exp.Collate,',
        replacement='sqlglot_exp.Case, sqlglot_exp.If, sqlglot_exp.Collate,',
        target_test='test_sqlite_trigger_affinity.EmptyListTests.test_a_list_whose_operand_is_no_call_is_kept_and_exact',
    ),
    Mutant(
        name='sqlite-dialect-json-arrows-in-the-column-operator-table',
        source_path='matview/sqlite_dialect.py',
        original='    CONCAT_OPERATORS = {\n        **SQLiteParser.CONCAT_OPERATORS,',
        replacement='    COLUMN_OPERATORS = {\n        **SQLiteParser.COLUMN_OPERATORS,',
        target_test='test_sqlite_trigger_affinity.JsonOperandViewTests.test_an_operand_next_to_an_arrow_is_parsed_and_printed_as_the_engine_reads_it',
    ),
    Mutant(
        name='sqlite-text-of-an-inlined-plain-view-trusted',
        source_path='matview/planner.py',
        original='        if self.raw_view.referenced_plain_views:\n            return False\n',
        replacement='        if False:\n            return False\n',
        target_test='test_sqlite_integer_provability.TestApplicationFunctionsUnderEveryName.test_a_call_in_the_text_of_an_inlined_plain_view_is_not_trusted_by_the_name_that_sqlglot_renders',
    ),
    Mutant(
        name='sqlite-cast-type-of-regenerated-text-trusted',
        source_path='matview/planner.py',
        original='        if root is None or self._sqlite_user_source(root) is None:\n',
        replacement='        if root is None:\n',
        target_test='test_sqlite_integer_provability.TestApplicationFunctionsUnderEveryName.test_a_call_in_the_text_of_an_inlined_plain_view_is_not_trusted_by_the_name_that_sqlglot_renders',
    ),
    Mutant(
        name='sqlite-natural-join-merges-only-with-the-source-before',
        source_path='matview/sqlite_affinity.py',
        original='for earlier in provided_by[:index] for name, _ in earlier}',
        replacement='for earlier in provided_by[index - 1 : index] for name, _ in earlier}',
        target_test='test_sqlite_result_affinity.ResultColumnTests.test_a_natural_join_merges_a_column_with_every_source_before_it_not_only_the_one_before',
    ),
    Mutant(
        name='sqlite-dialect-not-in-query-is-printed-as-the-empty-list',
        source_path='matview/sqlite_dialect.py',
        original='            and not inner.args.get("expressions")\n            and all(inner.args.get(key) is None for key in ("query", "unnest", "field"))\n',
        replacement='            and not inner.args.get("expressions")\n',
        target_test='test_sqlite_trigger_affinity.OperatorTableTests.test_not_in_is_printed_as_written_whatever_follows_it',
    ),
    Mutant(
        name='sqlite-having-key-matched-by-the-spelling-of-a-cast-type',
        source_path='matview/planner.py',
        original='            fold_written_types(node)\n',
        replacement='',
        target_test='test_sqlite_trigger_affinity.WrittenSqlViewTests.test_a_type_respelled_in_a_having_is_the_group_key_it_names',
    ),
    Mutant(
        name='sqlite-dialect-written-types-not-folded',
        source_path='matview/sqlite_dialect.py',
        original='            cast.meta[WRITTEN_TYPE] = written.translate(ASCII_UPPER)\n',
        replacement='            cast.meta[WRITTEN_TYPE] = written\n',
        target_test='test_sqlite_trigger_affinity.WrittenSqlViewTests.test_a_type_respelled_in_a_having_is_the_group_key_it_names',
    ),
    Mutant(
        name='sqlite-dialect-arrows-tier-not-checked-at-import',
        source_path='matview/sqlite_dialect.py',
        original='    if not all(arrow in concat and arrow not in column for arrow in arrows):\n',
        replacement='    if False:\n',
        target_test='test_sqlite_trigger_affinity.OperatorTableTests.test_a_parser_that_reads_the_arrows_in_another_table_is_refused_at_import',
    ),
)


def _target_test_module(target_test: str) -> str:
    """Dotted module path of ``target_test`` (``pkg.module.TestClass.test_method``)."""
    parts = [p.strip() for p in target_test.split(".")]
    if len(parts) < 3 or any(not p or not p.isidentifier() for p in parts):
        raise RuntimeError(
            f"invalid target_test {target_test!r}: expected 'module.TestClass.test_method'"
        )
    return ".".join(parts[:-2])


def _module_file(module: str) -> str:
    return module.replace(".", "/") + ".py"


def _resolve_source(root: Path, mutant: Mutant) -> Path:
    relative = Path(mutant.source_path)
    if not relative.parts or relative.is_absolute() or ".." in relative.parts:
        raise RuntimeError(f"{mutant.name}: source path must be a non-empty repository-relative path")
    if relative.parts[0] != PACKAGE_DIR and relative.as_posix() not in COPIED_FILES:
        raise RuntimeError(
            f"{mutant.name}: {mutant.source_path} is not part of the copied mutation tree"
        )
    source = root / relative
    if not source.is_file():
        raise RuntimeError(f"{mutant.name}: mutation source {mutant.source_path} does not exist")
    return source


def _require_single_site(root: Path, mutant: Mutant) -> str:
    source = _resolve_source(root, mutant)
    contents = source.read_text(encoding="utf-8")
    occurrences = contents.count(mutant.original)
    if occurrences != 1:
        raise RuntimeError(
            f"{mutant.name}: expected exactly one mutation site in "
            f"{mutant.source_path}, found {occurrences}"
        )
    if mutant.original == mutant.replacement:
        raise RuntimeError(f"{mutant.name}: replacement is identical to the original")
    return contents


def validate_catalog(mutants: Sequence[Mutant]) -> None:
    names = [m.name for m in mutants]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise RuntimeError(f"duplicate mutant names: {', '.join(duplicates)}")
    for mutant in mutants:
        _require_single_site(ROOT, mutant)
        target_mod = _target_test_module(mutant.target_test)
        if not (ROOT / _module_file(target_mod)).is_file():
            raise RuntimeError(
                f"{mutant.name}: target test module {_module_file(target_mod)} does not exist"
            )


_BYTECODE_LOCK = threading.Lock()
_BYTECODE: dict[Path, Path] = {}
_BYTECODE_DIR: Optional[tempfile.TemporaryDirectory[str]] = None


def _pristine_bytecode(source: Path) -> Path:
    """Bytecode of an unmodified repository file, compiled once per process."""
    global _BYTECODE_DIR
    with _BYTECODE_LOCK:
        compiled = _BYTECODE.get(source)
        if compiled is None:
            if _BYTECODE_DIR is None:
                _BYTECODE_DIR = tempfile.TemporaryDirectory(prefix="matview-bytecode-")
            compiled = Path(_BYTECODE_DIR.name) / f"{len(_BYTECODE)}.pyc"
            py_compile.compile(
                str(source), cfile=str(compiled), doraise=True,
                invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
            )
            _BYTECODE[source] = compiled
        return compiled


def _install_bytecode(root: Path, worktree: Path, relative: Path) -> None:
    """Give a pristine copy (made with copy2, so with the source's mtime) its
    bytecode: the test processes run with ``-B`` and would otherwise compile the
    whole tree again, twice per mutant."""
    cached = Path(importlib.util.cache_from_source(str(worktree / relative)))
    cached.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(_pristine_bytecode(root / relative), cached)


def _write_mutant(source: Path, contents: str) -> None:
    """Replace a copied source with its mutant. Its pristine bytecode is removed:
    a timestamp check alone must never decide whether the mutant is what runs."""
    Path(importlib.util.cache_from_source(str(source))).unlink(missing_ok=True)
    source.write_text(contents, encoding="utf-8")


def _copy_tree(worktree: Path, target_module: str) -> None:
    shutil.copytree(
        ROOT / PACKAGE_DIR,
        worktree / PACKAGE_DIR,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    files_to_copy: List[str] = list(COPIED_FILES)
    target_file = _module_file(target_module)
    if target_file not in files_to_copy:
        files_to_copy.append(target_file)
    for filename in files_to_copy:
        (worktree / filename).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / filename, worktree / filename)
    sources = [p.relative_to(worktree) for p in sorted((worktree / PACKAGE_DIR).rglob("*.py"))]
    for relative in [*sources, *map(Path, files_to_copy)]:
        _install_bytecode(ROOT, worktree, relative)


def _run(root: Path, args: List[str]) -> subprocess.CompletedProcess[str]:
    # A mutant's compiles are not the corpus: the M4 census recorder (m4_census.py)
    # stays off in the mutated copy, which must not import this checkout, so neither
    # its switch nor the sitecustomize directory that starts it may reach the child.
    census_site = str(ROOT / "scripts" / "census_site")
    env = {k: v for k, v in os.environ.items() if k != "MATVIEW_CENSUS_DIR"}
    kept = [d for d in env.get("PYTHONPATH", "").split(os.pathsep) if d and d != census_site]
    if kept:
        env["PYTHONPATH"] = os.pathsep.join(kept)
    else:
        env.pop("PYTHONPATH", None)
    return subprocess.run(
        [sys.executable, "-B", *args],
        cwd=root,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )


def _require_isolated_import(worktree: Path, label: str, target_module: str) -> None:
    expected = worktree.resolve()
    repo_root = ROOT.resolve()
    probe = _run(
        worktree,
        [
            "-c",
            "import importlib, pathlib, sys; "
            f"mods = [importlib.import_module(m) for m in ('matview', 'matview_sync', {target_module!r})]; "
            f"wt = pathlib.Path({str(expected)!r}).resolve(); "
            f"repo = pathlib.Path({str(repo_root)!r}).resolve(); "
            "leaked = ["
            "  (name, str(pathlib.Path(getattr(mod, '__file__', '')).resolve())) "
            "  for name, mod in list(sys.modules.items()) "
            "  if getattr(mod, '__file__', None) "
            "  and repo in pathlib.Path(mod.__file__).resolve().parents "
            "  and wt not in pathlib.Path(mod.__file__).resolve().parents"
            "]; "
            "assert not leaked, f'leaked repo imports: {leaked}'; "
            "print('\\n'.join(str(pathlib.Path(m.__file__).resolve()) for m in mods))",
        ],
    )
    if probe.returncode != 0:
        raise RuntimeError(
            f"{label}: isolated import probe failed.\n{probe.stdout}"
        )
    lines = probe.stdout.strip().splitlines()
    paths = [Path(line).resolve() for line in lines[-3:]] if len(lines) >= 3 else []
    if len(paths) != 3 or any(expected not in p.parents for p in paths):
        raise RuntimeError(
            f"{label}: mutation copy is not the imported implementation "
            f"(expected modules under {expected}).\n{probe.stdout}"
        )


def _run_test(root: Path, target: str) -> subprocess.CompletedProcess[str]:
    return _run(root, ["-m", "unittest", target, "-v"])


def _require_baseline_pass(result: subprocess.CompletedProcess[str], label: str) -> None:
    if result.returncode != 0 or "Ran 1 test" not in result.stdout or "\nOK" not in result.stdout:
        raise RuntimeError(
            f"{label}: baseline regression did not pass cleanly; invalid mutation run.\n"
            f"{result.stdout}"
        )


def _is_assertion_kill(result: subprocess.CompletedProcess[str]) -> bool:
    output = result.stdout
    return (
        result.returncode != 0
        and "Ran 1 test" in output
        and "FAILED (failures=" in output
        and "Traceback (most recent call last)" in output
        and "AssertionError" in output
    )


class _Baselines:
    """Run each distinct target test's pristine baseline once, not once per mutant.

    A baseline is the target test run, unmutated, in an isolated copy of the
    tree. Mutants sharing a target test share byte-identical pristine copies,
    so one passing baseline per target proves "the regression passes
    unchanged" for all of them (the check that guards against a test that
    cannot pass at all, which would make every kill vacuous). The first mutant
    of a target runs the baseline; the others wait for its result.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._futures: dict[str, Future[None]] = {}

    def require(self, mutant: Mutant) -> None:
        with self._lock:
            fut = self._futures.get(mutant.target_test)
            owner = fut is None
            if fut is None:
                fut = self._futures[mutant.target_test] = Future()
        if owner:
            try:
                self._run(mutant)
                fut.set_result(None)
            except BaseException as exc:  # reported once per waiting mutant
                fut.set_exception(exc)
        fut.result()

    @staticmethod
    def _run(mutant: Mutant) -> None:
        target_module = _target_test_module(mutant.target_test)
        with tempfile.TemporaryDirectory(prefix="matview-mutant-") as temp:
            worktree = Path(temp)
            _copy_tree(worktree, target_module)
            _require_isolated_import(worktree, mutant.name, target_module)
            _require_single_site(worktree, mutant)
            baseline = _run_test(worktree, mutant.target_test)
            _require_baseline_pass(baseline, f"{mutant.target_test} baseline")


def run_mutation(mutant: Mutant, baselines: Optional[_Baselines] = None) -> None:
    target_module = _target_test_module(mutant.target_test)
    with tempfile.TemporaryDirectory(prefix="matview-mutant-") as temp:
        worktree = Path(temp)
        _copy_tree(worktree, target_module)
        _require_isolated_import(worktree, mutant.name, target_module)

        contents = _require_single_site(worktree, mutant)
        source = _resolve_source(worktree, mutant)

        if baselines is None:
            baseline = _run_test(worktree, mutant.target_test)
            _require_baseline_pass(baseline, f"{mutant.name} baseline")
        else:
            baselines.require(mutant)

        _write_mutant(source, contents.replace(mutant.original, mutant.replacement, 1))
        mutated = _run_test(worktree, mutant.target_test)
        if not _is_assertion_kill(mutated):
            raise RuntimeError(
                f"{mutant.name}: mutant survived or failed for a non-assertion reason.\n"
                f"{mutated.stdout}"
            )
        print(f"KILLED {mutant.name} [{mutant.source_path}] by {mutant.target_test}", flush=True)


def _select(names: Iterable[str]) -> List[Mutant]:
    wanted = list(names)
    if not wanted:
        return list(MUTANTS)
    by_name = {m.name: m for m in MUTANTS}
    unknown = [n for n in wanted if n not in by_name]
    if unknown:
        raise RuntimeError(f"unknown mutant(s): {', '.join(unknown)}")
    return [by_name[n] for n in wanted]


def run_order(mutants: Sequence[Mutant]) -> List[Mutant]:
    """The order the workers take ``mutants`` in: round-robin over the target tests,
    the targets with the most mutants first (ties by name).

    The first round holds one mutant of every target, which runs that target's
    baseline (``_Baselines``), so the workers seldom wait for a baseline another
    worker is still running; a target's later mutants are spread over the run
    rather than queued back to back at its end. Costs are not known in advance:
    the round-robin bounds the tail to about one target-test run. The result is
    a permutation of ``mutants`` that keeps each target's mutants in catalogue
    order.
    """
    groups: dict[str, List[Mutant]] = {}
    for mutant in mutants:
        groups.setdefault(mutant.target_test, []).append(mutant)
    ordered = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    rounds = max((len(members) for members in groups.values()), default=0)
    return [members[r] for r in range(rounds) for _, members in ordered if r < len(members)]


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("names", nargs="*", metavar="NAME", help="run only these mutants (default: all)")
    ap.add_argument("--list", action="store_true", help="list mutants and their target tests")
    ap.add_argument("--jobs", type=int, default=1, help="mutants run at the same time (default 1)")
    args = ap.parse_args(list(sys.argv[1:] if argv is None else argv))
    if args.jobs < 1:
        ap.error("--jobs must be >= 1")
    if args.list:
        for mutant in MUTANTS:
            print(f"{mutant.name}\t{mutant.source_path}\t{mutant.target_test}")
        return 0
    try:
        validate_catalog(MUTANTS)
        selected = run_order(_select(args.names))
    except RuntimeError as exc:
        print(f"MUTATION TESTING FAILED: {exc}", file=sys.stderr)
        return 1

    failures: List[str] = []
    baselines = _Baselines()

    def one(mutant: Mutant) -> Optional[str]:
        try:
            run_mutation(mutant, baselines)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"NOT KILLED {mutant.name}: {exc}", file=sys.stderr, flush=True)
            return mutant.name
        return None

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        failures = [name for name in pool.map(one, selected) if name is not None]
    killed = len(selected) - len(failures)
    if failures:
        print(
            f"MUTATION TESTING FAILED: {killed}/{len(selected)} curated mutants killed; "
            f"not killed: {', '.join(failures)}",
            file=sys.stderr,
        )
        return 1
    print(f"Mutation testing passed: {killed}/{len(selected)} curated mutants killed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

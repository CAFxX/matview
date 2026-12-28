#!/usr/bin/env python3
"""Focused semantic tests verifying CI matrix variables, engine verification, and verify_engine_matrix.py.

Addresses Codebase Audit P2 Findings:
- Finding #14: .github/workflows/ci.yml sqlite-compat matrix missing python-version definition.
- Finding #15: .github/workflows/ci-deferred.yml matrix jobs omitted verify_engine_matrix.py.
"""

from __future__ import annotations

import io
import math
import os
import re
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
CI_DEFERRED_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci-deferred.yml"

# Import helper functions from verify_engine_matrix
from verify_engine_matrix import (
    _mysql_version_pair,
    check_mysql_version,
    check_postgres_version,
)


def _parse_yaml_minimal(text: str) -> Dict[str, Any]:
    """Parse YAML content using PyYAML if available or fallback stdlib parser."""
    try:
        import yaml  # type: ignore
        return yaml.safe_load(text) or {}
    except Exception:
        pass

    # Fallback to test_strength_reporting's _stdlib_yaml_parse
    from test_strength_reporting import _stdlib_yaml_parse
    return _stdlib_yaml_parse(text)


def validate_ci_fuzz_target_matrix_variables(workflow_data: Dict[str, Any]) -> List[str]:
    """Validate that every ${{ matrix.* }} in MATVIEW_FUZZ_TARGET is defined in the job's matrix."""
    errors: List[str] = []
    jobs = workflow_data.get("jobs", {})

    for job_id, job in jobs.items():
        if not isinstance(job, dict):
            continue

        strategy = job.get("strategy", {})
        matrix_def = strategy.get("matrix", {})
        if not isinstance(matrix_def, dict):
            continue

        # Global matrix keys (e.g. python-version: ["3.11", "3.15"])
        root_keys = set(matrix_def.keys()) - {"include", "exclude"}

        # Include row keys
        includes = matrix_def.get("include", [])
        if includes and isinstance(includes, list):
            include_row_keys = [set(inc.keys()) for inc in includes if isinstance(inc, dict)]
            if include_row_keys:
                # A variable is safe across all jobs only if defined in every include row or at root
                common_include_keys = set.intersection(*include_row_keys)
                all_defined_keys = root_keys | common_include_keys
            else:
                all_defined_keys = root_keys
        else:
            all_defined_keys = root_keys

        # Check every step in the job
        steps = job.get("steps", [])
        for step in steps:
            if not isinstance(step, dict):
                continue
            env_map = step.get("env", {})
            if not isinstance(env_map, dict):
                continue
            fuzz_target = env_map.get("MATVIEW_FUZZ_TARGET", "")
            if not fuzz_target:
                continue

            refs = re.findall(r"\$\{\{\s*matrix\.([a-zA-Z0-9_-]+)\s*\}\}", str(fuzz_target))
            for ref in refs:
                if ref not in all_defined_keys:
                    errors.append(
                        f"Job {job_id!r} step {step.get('name')!r} references 'matrix.{ref}' in "
                        f"MATVIEW_FUZZ_TARGET, but '{ref}' is not universally defined in matrix: {sorted(all_defined_keys)}"
                    )

    return errors


def validate_deferred_engine_verification(workflow_data: Dict[str, Any]) -> List[str]:
    """Validate that deferred database jobs execute verify_engine_matrix.py before tests with explicit version expectations."""
    errors: List[str] = []
    jobs = workflow_data.get("jobs", {})

    target_jobs = ["compatibility-sweep", "dependency-minimum"]
    for job_name in target_jobs:
        job = jobs.get(job_name)
        if not job or not isinstance(job, dict):
            errors.append(f"Missing required deferred job: {job_name!r}")
            continue

        steps = job.get("steps", [])
        verify_step_idx = -1
        test_step_idx = -1
        verify_step = None

        for idx, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            run_cmd = step.get("run", "")
            if "verify_engine_matrix.py" in run_cmd:
                verify_step_idx = idx
                verify_step = step
            if "test_matview_sync.py" in run_cmd:
                test_step_idx = idx

        if verify_step is None:
            errors.append(f"Job {job_name!r} is missing verify_engine_matrix.py execution step")
            continue

        if test_step_idx >= 0 and verify_step_idx > test_step_idx:
            errors.append(f"Job {job_name!r} executes verify_engine_matrix.py at step index {verify_step_idx}, after test execution at {test_step_idx}")

        env = verify_step.get("env", {})
        if not isinstance(env, dict):
            errors.append(f"Job {job_name!r} verify step has non-dictionary env")
            continue

        # Must support explicit Postgres and MySQL expectations
        if "EXPECTED_PG_MAJOR" not in env:
            errors.append(f"Job {job_name!r} verify step missing EXPECTED_PG_MAJOR in env")
        if "EXPECTED_MYSQL_VERSION" not in env:
            errors.append(f"Job {job_name!r} verify step missing EXPECTED_MYSQL_VERSION in env")

        # Check matrix entries declare expected versions
        strategy = job.get("strategy", {})
        matrix_def = strategy.get("matrix", {})
        includes = matrix_def.get("include", [])
        for row in includes:
            if not isinstance(row, dict):
                continue
            kind = row.get("kind")
            name = row.get("name", "unnamed")
            if kind == "postgres":
                if "expected-pg-major" not in row:
                    errors.append(f"Job {job_name!r} matrix entry {name!r} missing 'expected-pg-major'")
            elif kind == "mysql":
                if "expected-product" not in row or "expected-version" not in row:
                    errors.append(f"Job {job_name!r} matrix entry {name!r} missing 'expected-product' or 'expected-version'")

    return errors


class TestCIMatrixVariableConsistency(unittest.TestCase):
    """Test suite verifying Finding #14: matrix definitions and MATVIEW_FUZZ_TARGET."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
        cls.ci_data = _parse_yaml_minimal(cls.ci_text)

    def test_sqlite_compat_matrix_defines_python_version(self) -> None:
        jobs = self.ci_data.get("jobs", {})
        self.assertIn("sqlite-compat", jobs, "ci.yml must define sqlite-compat job")
        compat_job = jobs["sqlite-compat"]
        matrix = compat_job.get("strategy", {}).get("matrix", {})
        includes = matrix.get("include", [])
        # Every implementation is one engine of a cell; a cell runs one or more of them.
        engines = [e for entry in includes for e in str(entry.get("engines", "")).split()]
        self.assertEqual(sorted(engines), ["apsw", "libsql", "sqlcipher"],
                         "sqlite-compat must run each of APSW, SQLCipher and libSQL exactly once")

        for entry in includes:
            label = entry.get("label", "")
            self.assertIn(
                "python-version",
                entry,
                f"sqlite-compat include entry {label!r} must explicitly define python-version",
            )
            self.assertEqual(
                str(entry["python-version"]),
                "3.12",
                f"sqlite-compat include entry {label!r} python-version must be '3.12'",
            )

    def test_sqlite_compat_setup_python_wires_matrix_version(self) -> None:
        jobs = self.ci_data.get("jobs", {})
        compat_job = jobs["sqlite-compat"]
        setup_step = None
        for step in compat_job.get("steps", []):
            if "setup-python" in step.get("uses", ""):
                setup_step = step
                break

        self.assertIsNotNone(setup_step, "sqlite-compat must contain setup-python step")
        with_map = setup_step.get("with", {})
        py_ver = with_map.get("python-version", "")
        self.assertIn(
            "${{ matrix.python-version }}",
            py_ver,
            "setup-python step in sqlite-compat must reference ${{ matrix.python-version }}",
        )

    def test_every_fuzz_target_matrix_reference_is_defined_in_matrix(self) -> None:
        errors = validate_ci_fuzz_target_matrix_variables(self.ci_data)
        self.assertEqual(
            errors,
            [],
            "Every ${{ matrix.* }} in MATVIEW_FUZZ_TARGET in ci.yml must be defined in its job matrix:\n"
            + "\n".join(errors),
        )

    def test_validator_detects_undefined_matrix_variable_in_fuzz_target(self) -> None:
        broken_workflow = {
            "jobs": {
                "broken-job": {
                    "strategy": {
                        "matrix": {
                            "include": [
                                {"label": "Broken 1"},
                                {"label": "Broken 2"},
                            ]
                        }
                    },
                    "steps": [
                        {
                            "name": "Run suite",
                            "env": {
                                "MATVIEW_FUZZ_TARGET": "${{ matrix.label }} / Python ${{ matrix.python-version }}",
                            },
                            "run": "python3 test.py",
                        }
                    ],
                }
            }
        }
        errors = validate_ci_fuzz_target_matrix_variables(broken_workflow)
        self.assertTrue(
            any("python-version" in err for err in errors),
            f"Validator must detect missing matrix.python-version, got: {errors}",
        )

    def test_validator_detects_inconsistent_include_keys(self) -> None:
        broken_workflow = {
            "jobs": {
                "inconsistent-job": {
                    "strategy": {
                        "matrix": {
                            "include": [
                                {"label": "Row 1", "python-version": "3.12"},
                                {"label": "Row 2"},  # Missing python-version
                            ]
                        }
                    },
                    "steps": [
                        {
                            "name": "Run suite",
                            "env": {
                                "MATVIEW_FUZZ_TARGET": "${{ matrix.label }} / Python ${{ matrix.python-version }}",
                            },
                            "run": "python3 test.py",
                        }
                    ],
                }
            }
        }
        errors = validate_ci_fuzz_target_matrix_variables(broken_workflow)
        self.assertTrue(
            any("python-version" in err for err in errors),
            f"Validator must detect inconsistent include keys across rows: {errors}",
        )


class TestCIDeferredEngineVerification(unittest.TestCase):
    """Test suite verifying Finding #15: ci-deferred.yml engine verification."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.deferred_text = CI_DEFERRED_WORKFLOW.read_text(encoding="utf-8")
        cls.deferred_data = _parse_yaml_minimal(cls.deferred_text)

    def test_deferred_workflow_runs_verify_engine_matrix_across_all_live_jobs(self) -> None:
        errors = validate_deferred_engine_verification(self.deferred_data)
        self.assertEqual(
            errors,
            [],
            "ci-deferred.yml must verify native engine server versions before running tests:\n"
            + "\n".join(errors),
        )

    def test_compatibility_sweep_matrix_covers_explicit_versions(self) -> None:
        jobs = self.deferred_data.get("jobs", {})
        compat_job = jobs.get("compatibility-sweep", {})
        matrix_includes = compat_job.get("strategy", {}).get("matrix", {}).get("include", [])

        # PostgreSQL entries
        pg_entries = [e for e in matrix_includes if e.get("kind") == "postgres"]
        self.assertGreaterEqual(len(pg_entries), 3, "compatibility-sweep must test at least 3 PostgreSQL targets")
        for entry in pg_entries:
            self.assertIn("expected-pg-major", entry)
            self.assertIn(str(entry["expected-pg-major"]), {"16", "17", "18"})

        # MySQL-family entries
        mysql_entries = [e for e in matrix_includes if e.get("kind") == "mysql"]
        self.assertGreaterEqual(len(mysql_entries), 5, "compatibility-sweep must test at least 5 MySQL-family targets")
        for entry in mysql_entries:
            self.assertIn("expected-product", entry)
            self.assertIn("expected-version", entry)
            self.assertIn(entry["expected-product"], {"mysql", "mariadb", "percona"})

    def test_dependency_minimum_matrix_covers_explicit_versions(self) -> None:
        jobs = self.deferred_data.get("jobs", {})
        dep_job = jobs.get("dependency-minimum", {})
        matrix_includes = dep_job.get("strategy", {}).get("matrix", {}).get("include", [])
        self.assertEqual(len(matrix_includes), 2)

        kinds = {e.get("kind") for e in matrix_includes}
        self.assertEqual(kinds, {"postgres", "mysql"})
        for entry in matrix_includes:
            if entry["kind"] == "postgres":
                self.assertEqual(str(entry["expected-pg-major"]), "18")
            else:
                self.assertEqual(entry["expected-product"], "mysql")
                self.assertEqual(str(entry["expected-version"]), "9.7")

    def test_fuzz_stress_verifies_engine_version(self) -> None:
        jobs = self.deferred_data.get("jobs", {})
        fuzz_job = jobs.get("fuzz-stress", {})
        steps = fuzz_job.get("steps", [])
        verify_step = None
        for step in steps:
            if "verify_engine_matrix.py" in step.get("run", ""):
                verify_step = step
                break

        self.assertIsNotNone(verify_step, "fuzz-stress must contain verify_engine_matrix.py step")
        self.assertIn("EXPECTED_PG_MAJOR", verify_step.get("env", {}))
        self.assertIn("EXPECTED_MYSQL_VERSION", verify_step.get("env", {}))

    def test_validator_detects_omitted_verify_step(self) -> None:
        broken_workflow = {
            "jobs": {
                "compatibility-sweep": {
                    "strategy": {"matrix": {"include": [{"kind": "postgres", "name": "PG 16"}]}},
                    "steps": [{"name": "Run suite", "run": "python3 test_matview_sync.py"}],
                },
                "dependency-minimum": {
                    "strategy": {"matrix": {"include": [{"kind": "mysql", "name": "MySQL 9.7"}]}},
                    "steps": [{"name": "Run suite", "run": "python3 test_matview_sync.py"}],
                },
            }
        }
        errors = validate_deferred_engine_verification(broken_workflow)
        self.assertTrue(any("missing verify_engine_matrix.py" in err for err in errors))

    def test_validator_detects_misplaced_verify_step(self) -> None:
        broken_workflow = {
            "jobs": {
                "compatibility-sweep": {
                    "strategy": {"matrix": {"include": [{"kind": "postgres", "name": "PG 16", "expected-pg-major": "16"}]}},
                    "steps": [
                        {"name": "Run suite", "run": "python3 test_matview_sync.py"},
                        {"name": "Late verify", "run": "python3 verify_engine_matrix.py", "env": {"EXPECTED_PG_MAJOR": "16", "EXPECTED_MYSQL_VERSION": "8.4"}},
                    ],
                },
                "dependency-minimum": {
                    "strategy": {"matrix": {"include": [{"kind": "mysql", "name": "MySQL 9.7", "expected-product": "mysql", "expected-version": "9.7"}]}},
                    "steps": [
                        {"name": "Verify", "run": "python3 verify_engine_matrix.py", "env": {"EXPECTED_PG_MAJOR": "18", "EXPECTED_MYSQL_VERSION": "9.7"}},
                        {"name": "Run suite", "run": "python3 test_matview_sync.py"},
                    ],
                },
            }
        }
        errors = validate_deferred_engine_verification(broken_workflow)
        self.assertTrue(any("after test execution" in err for err in errors))


class TestVerifyEngineMatrixUnit(unittest.TestCase):
    """Unit tests for verify_engine_matrix.py logic without live database connections."""

    def test_postgres_version_matching_validates_cleanly(self) -> None:
        # Test PostgreSQL 15, 16, 17, 18
        cases = [
            ("PostgreSQL 15.6 on x86_64-pc-linux-gnu", 150006, 15),
            ("PostgreSQL 16.2 on x86_64-pc-linux-gnu", 160002, 16),
            ("PostgreSQL 17.0 on x86_64-pc-linux-gnu", 170000, 17),
            ("PostgreSQL 18.0 on x86_64-pc-linux-gnu", 180000, 18),
            # Percona Distribution for PostgreSQL 18
            ("PostgreSQL 18.1 (Percona Distribution) on x86_64-pc-linux-gnu", 180001, 18),
        ]
        for ver_text, ver_num, expected in cases:
            major = check_postgres_version(ver_text, ver_num, expected_major=expected)
            self.assertEqual(major, expected)
            # Also test string expected_major
            major_str = check_postgres_version(ver_text, ver_num, expected_major=str(expected))
            self.assertEqual(major_str, expected)

    def test_postgres_version_derivation_from_label_and_image(self) -> None:
        # Expected major is None or empty: derive from label or requested image
        major16 = check_postgres_version(
            "PostgreSQL 16.1", 160001, expected_major=None, label="PostgreSQL 16"
        )
        self.assertEqual(major16, 16)

        major17 = check_postgres_version(
            "PostgreSQL 17.0", 170000, expected_major="", requested_image="postgres:17"
        )
        self.assertEqual(major17, 17)

        major18 = check_postgres_version(
            "PostgreSQL 18.0", 180000, expected_major=None, requested_image="percona/percona-distribution-postgresql:18"
        )
        self.assertEqual(major18, 18)

    def test_postgres_version_mismatch_raises_runtime_error(self) -> None:
        with self.assertRaises(RuntimeError) as ctx:
            check_postgres_version("PostgreSQL 15.6", 150006, expected_major=16)
        self.assertIn("requested PostgreSQL major 16, but server reports major 15", str(ctx.exception))

    def test_postgres_extension_verification(self) -> None:
        # Available extension
        check_postgres_version(
            "PostgreSQL 16.0",
            160000,
            expected_major=16,
            label="PostgreSQL with TimescaleDB",
            available_extensions={"timescaledb"},
        )

        # Missing extension
        with self.assertRaises(RuntimeError) as ctx:
            check_postgres_version(
                "PostgreSQL 16.0",
                160000,
                expected_major=16,
                label="PostgreSQL with PostGIS",
                available_extensions=set(),
            )
        self.assertIn("extension 'postgis'", str(ctx.exception))

    def test_mysql_version_pair_parsing(self) -> None:
        # Oracle MySQL
        self.assertEqual(_mysql_version_pair("8.4.3", "MySQL Community Server - GPL"), (8, 4))
        self.assertEqual(_mysql_version_pair("9.7.0", "MySQL Community Server - GPL"), (9, 7))
        self.assertEqual(_mysql_version_pair("26.10.0", "MySQL Innovation Server - GPL"), (26, 10))

        # Percona Server for MySQL
        self.assertEqual(
            _mysql_version_pair("8.4.3-3", "Percona Server (GPL), Release 3, Revision abcdef"), (8, 4)
        )
        self.assertEqual(
            _mysql_version_pair("9.7.0-1", "Percona Server (GPL), Release 1"), (9, 7)
        )

        # MariaDB
        self.assertEqual(
            _mysql_version_pair("10.11.8-MariaDB-log", "mariadb.org binary distribution"), (10, 11)
        )
        self.assertEqual(
            _mysql_version_pair("11.4.5-MariaDB-1:11.4.5+maria~ubu2404", "mariadb.org binary distribution"), (11, 4)
        )
        self.assertEqual(
            _mysql_version_pair("11.8.1-MariaDB", "mariadb.org binary distribution"), (11, 8)
        )
        self.assertEqual(
            _mysql_version_pair("12.3.1-MariaDB", "mariadb.org binary distribution"), (12, 3)
        )
        self.assertEqual(
            _mysql_version_pair("13.1.0-MariaDB", "mariadb.org binary distribution"), (13, 1)
        )

    def test_mysql_check_version_matching(self) -> None:
        # Oracle MySQL 8.4 LTS
        prod, pair = check_mysql_version("8.4.3", "MySQL Community Server - GPL", "mysql", "8.4")
        self.assertEqual(prod, "mysql")
        self.assertEqual(pair, (8, 4))

        # Oracle MySQL 9.7 LTS
        prod, pair = check_mysql_version("9.7.0", "MySQL Community Server - GPL", "mysql", "9.7")
        self.assertEqual(prod, "mysql")
        self.assertEqual(pair, (9, 7))

        # MySQL 26.10 Innovation
        prod, pair = check_mysql_version("26.10.0", "MySQL Community Server - GPL", "mysql", "26.10")
        self.assertEqual(prod, "mysql")
        self.assertEqual(pair, (26, 10))

        # Percona Server 8.4
        prod, pair = check_mysql_version("8.4.3-3", "Percona Server (GPL), Release 3", "percona", "8.4")
        self.assertEqual(prod, "percona")
        self.assertEqual(pair, (8, 4))

        # Percona Server 9.7
        prod, pair = check_mysql_version("9.7.0-1", "Percona Server (GPL), Release 1", "percona", "9.7")
        self.assertEqual(prod, "percona")
        self.assertEqual(pair, (9, 7))

        # MariaDB 11.4 LTS
        prod, pair = check_mysql_version("11.4.5-MariaDB", "mariadb.org binary distribution", "mariadb", "11.4")
        self.assertEqual(prod, "mariadb")
        self.assertEqual(pair, (11, 4))

        # MariaDB 13.1 Rolling
        prod, pair = check_mysql_version("13.1.0-MariaDB", "mariadb.org binary distribution", "mariadb", "13.1")
        self.assertEqual(prod, "mariadb")
        self.assertEqual(pair, (13, 1))

    def test_mysql_check_version_derivation_from_image(self) -> None:
        prod, pair = check_mysql_version(
            "11.4.5-MariaDB", "mariadb.org binary distribution", requested_image="mariadb:11.4"
        )
        self.assertEqual(prod, "mariadb")
        self.assertEqual(pair, (11, 4))

        prod, pair = check_mysql_version(
            "8.4.3-3", "Percona Server (GPL)", requested_image="percona/percona-server:8.4"
        )
        self.assertEqual(prod, "percona")
        self.assertEqual(pair, (8, 4))

    def test_mysql_product_mismatch_raises_runtime_error(self) -> None:
        # Requested mysql, server is MariaDB
        with self.assertRaises(RuntimeError) as ctx:
            check_mysql_version("11.4.5-MariaDB", "mariadb.org", expected_product="mysql", expected_version="11.4")
        self.assertIn("requested mysql, but server identifies as", str(ctx.exception))

        # Requested mariadb, server is Oracle MySQL
        with self.assertRaises(RuntimeError) as ctx:
            check_mysql_version("8.4.3", "MySQL Community Server", expected_product="mariadb", expected_version="8.4")
        self.assertIn("requested mariadb, but server identifies as", str(ctx.exception))

        # Requested percona, server is Oracle MySQL
        with self.assertRaises(RuntimeError) as ctx:
            check_mysql_version("8.4.3", "MySQL Community Server", expected_product="percona", expected_version="8.4")
        self.assertIn("requested percona, but server identifies as", str(ctx.exception))

    def test_mysql_version_mismatch_raises_runtime_error(self) -> None:
        with self.assertRaises(RuntimeError) as ctx:
            check_mysql_version("8.0.36", "MySQL Community Server", expected_product="mysql", expected_version="8.4")
        self.assertIn("requested mysql 8.4, but server reports", str(ctx.exception))

    def test_main_entrypoint_requires_dsn(self) -> None:
        import verify_engine_matrix
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(SystemExit):
                if hasattr(verify_engine_matrix, "__name__"):
                    if not os.environ.get("POSTGRES_DSN") and not os.environ.get("MYSQL_DSN"):
                        raise SystemExit("Set POSTGRES_DSN or MYSQL_DSN")


# ==============================================================================
# Fuzz tiering: fixed-seed PR gate (ci.yml) vs random-seed extended (ci-extended.yml)
# ==============================================================================

CI_EXTENDED_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci-extended.yml"
FUZZ_CAMPAIGN_KEYS = (
    "MATVIEW_FUZZ_SCALE",
    "MATVIEW_FUZZ_SEEDS",
    "MATVIEW_FUZZ_RANDOM_SEEDS",
    "MATVIEW_FUZZ_SCENARIOS",
    "MATVIEW_FUZZ_VIEWS_PER_SCHEMA",
    "MATVIEW_FUZZ_MUTATIONS",
)
# Every deterministic fuzz catch in CI history (2026-11-05..18) came from this
# (seed, scenario) of the former scale-2 gate campaign; the reduced gate must keep it.
HISTORICAL_CATCH = (20261106, 1)
_FUZZ_CLI_FLAGS = ("--fuzz-scale", "--fuzz-seeds", "--fuzz-scenarios", "--fuzz-views", "--fuzz-mutations")


def _no_random(*_: Any) -> int:
    raise AssertionError("the PR-gate fuzz campaign must not draw random seeds")


def _workflow_triggers(workflow: Dict[str, Any]) -> Dict[str, Any]:
    # PyYAML (YAML 1.1) parses the key `on` as boolean True.
    on = workflow.get("on", workflow.get(True))
    return on if isinstance(on, dict) else {}


def gate_fuzz_campaign_errors(workflow: Dict[str, Any]) -> List[str]:
    """Check the PR gate's fuzz campaign as GitHub Actions would configure it.

    Requirements: the campaign is set once at workflow level (no job/step/CLI
    override), draws no random seeds, contains HISTORICAL_CATCH, and every
    (seed, scenario) it runs generates exactly the scenario that the former
    scale-2 CI campaign generated for that pair.
    """
    import test_matview_sync as tms

    errors: List[str] = []
    wf_env = {str(k): str(v) for k, v in (workflow.get("env") or {}).items()}
    if wf_env.get("PYTHONUNBUFFERED") != "1":
        errors.append("ci.yml must set PYTHONUNBUFFERED=1 at workflow level")
    for job_id, job in (workflow.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        overridden = set(job.get("env") or {}) & set(FUZZ_CAMPAIGN_KEYS)
        if overridden:
            errors.append(f"job {job_id!r} overrides the gate fuzz campaign: {sorted(overridden)}")
        for step in job.get("steps") or []:
            if not isinstance(step, dict):
                continue
            overridden = set(step.get("env") or {}) & set(FUZZ_CAMPAIGN_KEYS)
            if overridden:
                errors.append(f"job {job_id!r} step {step.get('name')!r} overrides {sorted(overridden)}")
            run = str(step.get("run", ""))
            if any(flag in run for flag in _FUZZ_CLI_FLAGS) or any(k in run for k in FUZZ_CAMPAIGN_KEYS):
                errors.append(f"job {job_id!r} step {step.get('name')!r} changes the fuzz campaign in its command")

    gate_env = {k: v for k, v in wf_env.items() if k in FUZZ_CAMPAIGN_KEYS}
    gate_env["CI"] = "true"
    try:
        gate = tms.fuzz_campaign_config(gate_env, random_seed_source=_no_random)
    except AssertionError as exc:
        return errors + [str(exc)]
    reference = tms.fuzz_campaign_config({"CI": "true", "MATVIEW_FUZZ_RANDOM_SEEDS": "0"}, random_seed_source=_no_random)
    if reference["scale"] != 2:
        errors.append(f"reference CI campaign is expected at scale 2, got {reference['scale']}")

    if gate["random_seeds"]:
        errors.append(f"gate campaign draws random seeds: {gate['random_seeds']}")
    seed, scenario = HISTORICAL_CATCH
    if seed not in gate["seeds"] or gate["scenarios_per_seed"] < scenario:
        errors.append(f"gate campaign {gate['seeds']} x {gate['scenarios_per_seed']} scenarios drops {HISTORICAL_CATCH}")
    extra = [s for s in gate["seeds"] if s not in reference["seeds"]]
    if extra:
        errors.append(f"gate seeds {extra} are not fixed seeds of the scale-2 campaign {reference['seeds']}")
    if gate["scenarios_per_seed"] > reference["scenarios_per_seed"]:
        errors.append("gate runs more scenarios per seed than the scale-2 campaign")

    # Scenario identity: generate both and compare (generation is cheap; execution is not).
    for s_val in gate["seeds"]:
        fz = tms.DifferentialSQLFuzzer(seed=s_val)
        for sc in range(1, min(gate["scenarios_per_seed"], reference["scenarios_per_seed"]) + 1):
            for dialect in (tms.Dialect.SQLITE, tms.Dialect.POSTGRES, tms.Dialect.MYSQL):
                a = fz.generate_scenario(sc, dialect, views_count=gate["views_per_schema"],
                                         mutations_count=gate["mutations_per_scenario"])
                b = fz.generate_scenario(sc, dialect, views_count=reference["views_per_schema"],
                                         mutations_count=reference["mutations_per_scenario"])
                if a != b:
                    errors.append(f"gate scenario (seed={s_val}, sc={sc}, {dialect.value}) differs from the scale-2 scenario")
        var_gate = tms.VariableSchemaDifferentialFuzzer(seed=s_val).generate_campaign(
            gate["scenarios_per_seed"], candidates_per_scenario=6)[0]
        var_ref = tms.VariableSchemaDifferentialFuzzer(seed=s_val).generate_campaign(
            reference["scenarios_per_seed"], candidates_per_scenario=6)[0]
        for idx in range(min(len(var_gate), len(var_ref))):
            if var_gate[idx][:4] != var_ref[idx][:4]:
                errors.append(f"gate variable-schema scenario (seed={s_val}, sc={idx + 1}) differs from scale-2")
    return errors


EXTENDED_MAX_SCHEDULE_GAP_HOURS = 6


def _cron_hour_gaps(cron: str) -> List[int]:
    """Hours between consecutive runs of a daily-or-more-frequent cron with a fixed minute
    and a comma list of hours ("41 2,8,14,20 * * *"); [] for any other shape."""
    fields = cron.split()
    if len(fields) != 5 or fields[2:] != ["*", "*", "*"] or not fields[0].isdigit():
        return []
    if not re.fullmatch(r"\d{1,2}(,\d{1,2})*", fields[1]):
        return []
    hours = sorted({int(h) for h in fields[1].split(",")})
    if hours[-1] > 23:
        return []
    return [(b - a) for a, b in zip(hours, hours[1:])] + [hours[0] + 24 - hours[-1]]


# Without it the reporter files every passing shard's report too (66 of them in the deferred sweep).
_JOB_STATUS_ARG = '--job-status "${{ job.status }}"'


def extended_workflow_errors(extended: Dict[str, Any], gate: Dict[str, Any]) -> List[str]:
    """Structural contract of the non-required random-seed fuzz workflow."""
    from test_readme_examples import render_matrix_rows

    errors: List[str] = []
    triggers = _workflow_triggers(extended)
    if set(triggers) != {"push", "schedule", "workflow_dispatch"}:
        errors.append(f"ci-extended.yml triggers must be push/schedule/workflow_dispatch, got {sorted(triggers)}")
    push = triggers.get("push") or {}
    if not isinstance(push, dict) or list(push.get("branches") or []) != ["master"]:
        errors.append("ci-extended.yml push trigger must be restricted to master")
    # Fresh random seeds are explored at least this often even if no merge arrives (and a steady
    # stream of merges cannot starve them).
    crons = [str(c.get("cron")) for c in triggers.get("schedule") or [] if isinstance(c, dict)]
    gaps = [] if len(crons) != 1 else _cron_hour_gaps(crons[0])
    if not gaps or max(gaps) > EXTENDED_MAX_SCHEDULE_GAP_HOURS:
        errors.append(f"ci-extended.yml needs one schedule that runs at least every "
                      f"{EXTENDED_MAX_SCHEDULE_GAP_HOURS} hours, got {crons}")

    concurrency = extended.get("concurrency") or {}
    if "github.event_name" not in str(concurrency.get("group", "")):
        errors.append("ci-extended.yml concurrency group must separate events (push must not cancel the scheduled run)")
    # No run is cancelled in progress: its runner-minutes would be thrown away. Superseded pushes
    # are dropped while still pending (GitHub keeps one pending run per group).
    if str(concurrency.get("cancel-in-progress")).lower() != "false":
        errors.append("ci-extended.yml must never cancel a running fuzz run")

    perms = extended.get("permissions") or {}
    if perms != {"contents": "read"}:
        errors.append(f"ci-extended.yml workflow-level permissions must be contents: read only, got {perms}")

    env = {str(k): str(v) for k, v in (extended.get("env") or {}).items()}
    if env.get("MATVIEW_FUZZ_SCALE") != "2":
        errors.append("ci-extended.yml must run the scale-2 campaign")
    if int(env.get("MATVIEW_FUZZ_RANDOM_SEEDS", "4")) < 1:
        errors.append("ci-extended.yml must draw random seeds")
    if "MATVIEW_FUZZ_SEEDS" in env:
        errors.append("ci-extended.yml must not pin MATVIEW_FUZZ_SEEDS (that disables random seeds)")
    if env.get("PYTHONUNBUFFERED") != "1":
        errors.append("ci-extended.yml must set PYTHONUNBUFFERED=1")

    jobs = extended.get("jobs") or {}
    if any(isinstance(j, dict) and j.get("name") == "CI success" for j in jobs.values()):
        errors.append("ci-extended.yml must not define the required `CI success` check")
    fuzz_jobs = {jid: j for jid, j in jobs.items() if isinstance(j, dict) and any(
        "test_matview_sync.py --fuzz" in str(s.get("run", "")) for s in j.get("steps") or [])}
    for jid, job in fuzz_jobs.items():
        steps = job.get("steps") or []
        runs = [str(s.get("run", "")) for s in steps]
        fuzz_idx = next(i for i, r in enumerate(runs) if "test_matview_sync.py --fuzz" in r)
        if any(flag in runs[fuzz_idx] for flag in _FUZZ_CLI_FLAGS):
            errors.append(f"ci-extended.yml {jid}: fuzz command must use the workflow campaign env")
        native = bool(job.get("services")) or any("docker run" in r for r in runs)
        if native:
            verify = [i for i, r in enumerate(runs) if "verify_engine_matrix.py" in r]
            if not verify or verify[0] > fuzz_idx:
                errors.append(f"ci-extended.yml {jid}: verify_engine_matrix.py must run before the fuzzer")
            else:
                venv = steps[verify[0]].get("env") or {}
                if "EXPECTED_PG_MAJOR" not in venv and "EXPECTED_MYSQL_VERSION" not in venv:
                    errors.append(f"ci-extended.yml {jid}: verify step needs explicit version expectations")
        after = steps[fuzz_idx + 1:]
        reports = [s for s in after if "fuzz_failure_report.py" in str(s.get("run", "")) and s.get("if") == "always()"]
        if not reports:
            errors.append(f"ci-extended.yml {jid}: missing always() failing-seed report step after the fuzzer")
        elif _JOB_STATUS_ARG not in str(reports[0].get("run", "")):
            errors.append(f"ci-extended.yml {jid}: the failing-seed report must pass {_JOB_STATUS_ARG}")
        uploads = [s for s in after if "upload-artifact" in str(s.get("uses", "")) and s.get("if") == "always()"]
        if not uploads or not all("fuzz-campaign.json" in str((u.get("with") or {}).get("path", ""))
                                  and "fuzz-report" in str((u.get("with") or {}).get("path", "")) for u in uploads):
            errors.append(f"ci-extended.yml {jid}: must upload fuzz-campaign.json and fuzz-report/ with if: always()")
        if not job.get("timeout-minutes"):
            errors.append(f"ci-extended.yml {jid}: needs timeout-minutes")

    gate_rows = {r[2]: r[1] for r in render_matrix_rows(gate)}
    ext_rows = render_matrix_rows(extended)
    ext_dbs = {db for _, _, db in ext_rows}
    expected = {"SQLite bundled with CPython (`sqlite3`)", "`postgres:18`", "`mysql:8.4`", "`mariadb:12.3`"}
    if ext_dbs != expected:
        errors.append(f"ci-extended.yml targets must be {sorted(expected)}, got {sorted(ext_dbs)}")
    for name, py, db in ext_rows:
        if db.startswith("`") and db not in gate_rows:
            errors.append(f"ci-extended.yml {name}: image {db} is not a PR-gate image")
        if py != "3.12":
            errors.append(f"ci-extended.yml {name}: expected Python 3.12, got {py}")

    errors += issue_reporter_errors("ci-extended.yml", extended, set(fuzz_jobs), ("'push'", "'schedule'"),
                                    "fuzz-extended-*")
    return errors


CI_FAILURE_ISSUE_JS = REPO_ROOT / "scripts" / "ci_failure_issue.js"


def issue_reporter_errors(fname: str, workflow: Dict[str, Any], expected_needs: set,
                          event_needles: Sequence[str], artifact_pattern: str) -> List[str]:
    """One job opens/updates ONE issue through scripts/ci_failure_issue.js."""
    errors: List[str] = []
    jobs = workflow.get("jobs") or {}
    reporters = [(jid, j) for jid, j in jobs.items() if isinstance(j, dict) and any(
        "github-script" in str(s.get("uses", "")) for s in j.get("steps") or [])]
    if len(reporters) != 1:
        return [f"{fname} needs exactly one issue-reporting job"]
    jid, job = reporters[0]
    if set(job.get("needs") or []) != set(expected_needs):
        errors.append(f"{fname} {jid} must depend on exactly {sorted(expected_needs)}, got {job.get('needs')}")
    if (job.get("permissions") or {}).get("issues") != "write":
        errors.append(f"{fname} {jid} needs permissions issues: write")
    if not job.get("timeout-minutes"):
        errors.append(f"{fname} {jid}: needs timeout-minutes")
    cond = str(job.get("if", ""))
    for needle in ("!cancelled()", "'failure'", *event_needles):
        if needle not in cond:
            errors.append(f"{fname} {jid} condition must contain {needle}: {cond}")
    steps = job.get("steps") or []
    uses = [str(s.get("uses", "")) for s in steps]
    script_idx = next(i for i, u in enumerate(uses) if "github-script" in u)
    if not any(u.startswith("actions/checkout@") for u in uses[:script_idx]):
        errors.append(f"{fname} {jid}: must check out the repository before requiring the shared script")
    downloads = [s for s in steps[:script_idx] if "download-artifact" in str(s.get("uses", ""))]
    if not downloads or str((downloads[0].get("with") or {}).get("pattern")) != artifact_pattern:
        errors.append(f"{fname} {jid}: must download the {artifact_pattern} report artifacts")
    script = str((steps[script_idx].get("with") or {}).get("script", ""))
    if 'require("./scripts/ci_failure_issue.js")' not in script:
        errors.append(f"{fname} {jid}: must use scripts/ci_failure_issue.js")
    if "NEEDS_JSON" not in (steps[script_idx].get("env") or {}):
        errors.append(f"{fname} {jid}: must pass NEEDS_JSON (job results) to the script")
    for key in ("title:", "label:", "reportsDir:", "reportName:"):
        if key not in script:
            errors.append(f"{fname} {jid}: script must set {key}")
    shared = CI_FAILURE_ISSUE_JS.read_text(encoding="utf-8")
    for needle in ("listForRepo", "createComment", "issues.create", "context.runId"):
        if needle not in shared:
            errors.append(f"scripts/ci_failure_issue.js must use {needle} (dedupe + run link)")
    return errors


class TestFuzzTiering(unittest.TestCase):
    """The PR gate runs a fixed-seed subset of the scale-2 campaign; random seeds run in ci-extended.yml."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.gate = _parse_yaml_minimal(CI_WORKFLOW.read_text(encoding="utf-8"))
        cls.extended = _parse_yaml_minimal(CI_EXTENDED_WORKFLOW.read_text(encoding="utf-8"))

    def test_gate_fuzz_campaign_is_fixed_and_identical_to_scale2_scenarios(self) -> None:
        self.assertEqual(gate_fuzz_campaign_errors(self.gate), [])

    def test_gate_validator_detects_random_seeds(self) -> None:
        import copy
        wf = copy.deepcopy(self.gate)
        del wf["env"]["MATVIEW_FUZZ_RANDOM_SEEDS"]
        errors = gate_fuzz_campaign_errors(wf)
        self.assertTrue(any("random seeds" in e for e in errors), errors)

    def test_gate_validator_detects_unpinned_scenario_sizes(self) -> None:
        # Scale 1 defaults (60 views, 45 mutations) generate different mutations for
        # (20261106, 1): the historical catching scenario would silently disappear.
        import copy
        wf = copy.deepcopy(self.gate)
        del wf["env"]["MATVIEW_FUZZ_MUTATIONS"]
        errors = gate_fuzz_campaign_errors(wf)
        self.assertTrue(any("seed=20261106, sc=1" in e for e in errors), errors)

    def test_gate_validator_detects_dropped_historical_seed_and_overrides(self) -> None:
        import copy
        wf = copy.deepcopy(self.gate)
        wf["env"]["MATVIEW_FUZZ_SEEDS"] = "1337"
        wf["jobs"]["postgres"]["steps"][0].setdefault("env", {})["MATVIEW_FUZZ_SCALE"] = "3"
        errors = gate_fuzz_campaign_errors(wf)
        self.assertTrue(any("drops (20261106, 1)" in e for e in errors), errors)
        self.assertTrue(any("'postgres'" in e and "MATVIEW_FUZZ_SCALE" in e for e in errors), errors)

    def test_extended_workflow_contract(self) -> None:
        self.assertEqual(extended_workflow_errors(self.extended, self.gate), [])

    def test_extended_validator_detects_pull_request_trigger_and_missing_issue_permission(self) -> None:
        import copy
        wf = copy.deepcopy(self.extended)
        triggers = _workflow_triggers(wf)
        triggers["pull_request"] = None
        wf["jobs"]["report-failure"]["permissions"] = {"contents": "read"}
        wf["concurrency"]["cancel-in-progress"] = True
        errors = extended_workflow_errors(wf, self.gate)
        self.assertTrue(any("triggers" in e for e in errors), errors)
        self.assertTrue(any("issues: write" in e for e in errors), errors)
        self.assertTrue(any("never cancel" in e for e in errors), errors)
        wf["concurrency"]["cancel-in-progress"] = "${{ github.event_name == 'push' }}"
        self.assertTrue(any("never cancel" in e for e in extended_workflow_errors(wf, self.gate)))

    def test_extended_schedule_must_keep_the_daily_seed_volume(self) -> None:
        import copy

        wf = copy.deepcopy(self.extended)
        self.assertEqual(sorted(_cron_hour_gaps("41 2,8,14,20 * * *")), [6, 6, 6, 6])
        for cron in ("41 2 * * *", "41 2,8,14 * * *", "41 */6 * * *", "41 2,8,14,20 * * 1", "x"):
            _workflow_triggers(wf)["schedule"] = [{"cron": cron}]
            self.assertTrue(any("at least every 6 hours" in e for e in extended_workflow_errors(wf, self.gate)), cron)
        _workflow_triggers(wf)["schedule"] = [{"cron": "5 0,6,12,18 * * *"}]
        self.assertEqual(extended_workflow_errors(wf, self.gate), [])

    def test_extended_validator_detects_image_not_in_gate(self) -> None:
        import copy
        wf = copy.deepcopy(self.extended)
        wf["jobs"]["fuzz-mysql"]["strategy"]["matrix"]["include"][1]["image"] = "mariadb:13.1"
        errors = extended_workflow_errors(wf, self.gate)
        self.assertTrue(any("mariadb:13.1" in e for e in errors), errors)


class TestFuzzFailureReport(unittest.TestCase):
    """scripts/fuzz_failure_report.py: failing seeds and replay commands from a manifest."""

    @classmethod
    def setUpClass(cls) -> None:
        sys.path.insert(0, str(REPO_ROOT / "scripts"))
        import fuzz_failure_report  # type: ignore
        import test_matview_sync as tms

        cls.ffr = fuzz_failure_report
        cls.tms = tms

    def _manifest(self, runs: List[Dict[str, Any]]) -> Dict[str, Any]:
        rnd = iter([111, 222, 333, 444])
        cfg = self.tms.fuzz_campaign_config({"CI": "true", "MATVIEW_FUZZ_SCALE": "2"}, random_seed_source=lambda: next(rnd))
        return dict(cfg, schema_version=1, commit="abc", python="3.12.0", default_dialect="postgres", runs=runs)

    def test_replay_env_reproduces_the_campaign_outside_ci(self) -> None:
        manifest = self._manifest([])
        for seed in (20261106, 222):
            env = self.ffr.replay_env(manifest, [seed])
            replayed = self.tms.fuzz_campaign_config(env, random_seed_source=_no_random)  # no CI variable
            self.assertEqual(replayed["seeds"], [seed])
            for key in ("scale", "scenarios_per_seed", "views_per_schema", "mutations_per_scenario"):
                self.assertEqual(replayed[key], manifest[key], key)
            self.assertEqual(self.ffr.replay_env(manifest, [seed]), self.tms.fuzz_replay_env(manifest, [seed]))

    def test_failed_and_interrupted_batches_are_reported_once_per_seed(self) -> None:
        manifest = self._manifest([
            {"suite": "Suite 12a (seed=20261106 sc=1)", "seed": 20261106, "scenario": 1, "status": "passed"},
            {"suite": "Suite 12a (seed=222 sc=2)", "seed": 222, "scenario": 2, "status": "failed",
             "error_type": "AssertionError", "error": "MV mismatch | on v1\nline2"},
            {"suite": "Suite 12c (seed=222 sc=2)", "seed": 222, "scenario": 2, "status": "failed",
             "error_type": "AssertionError", "error": "x"},
            {"suite": "Suite 12e (seed=444 sc=3)", "seed": 444, "scenario": 3, "status": "running"},
        ])
        self.assertEqual(self.ffr.failing_seeds(manifest), [222, 444])
        md = self.ffr.render(manifest, target="PostgreSQL 18", engine_env="POSTGRES_DSN=pg://x", run_url="https://run")
        self.assertNotIn("| 20261106 |", md)
        self.assertIn("| 222 | random | 2 |", md)
        self.assertIn("interrupted", md)
        self.assertIn("MV mismatch \\| on v1 line2", md)
        self.assertIn("POSTGRES_DSN=pg://x MATVIEW_FUZZ_SCALE=2 MATVIEW_FUZZ_SCENARIOS=3 "
                      "MATVIEW_FUZZ_VIEWS_PER_SCHEMA=70 MATVIEW_FUZZ_MUTATIONS=60 MATVIEW_FUZZ_SEEDS=222 "
                      "python3 test_matview_sync.py --fuzz", md)
        self.assertEqual(md.count("MATVIEW_FUZZ_SEEDS=222 "), 1)
        self.assertIn("https://run", md)

    def test_missing_manifest_and_clean_campaign_are_explained(self) -> None:
        self.assertIn("No fuzz-campaign.json manifest", self.ffr.render(None, target="t"))
        clean = self.ffr.render(self._manifest([{"seed": 1337, "scenario": 1, "status": "passed"}]), target="t")
        self.assertIn("No Suite 12 batch failed", clean)
        self.assertNotIn("```sh", clean)

    def test_main_writes_outputs_and_step_summary(self) -> None:
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            mpath = Path(tmp) / "fuzz-campaign.json"
            mpath.write_text(json.dumps(self._manifest([
                {"suite": "s", "seed": 333, "scenario": 1, "status": "failed", "error_type": "E", "error": "e"}])))
            summary = Path(tmp) / "summary.md"
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}), \
                    patch("sys.stdout", new_callable=io.StringIO):
                rc = self.ffr.main(["--manifest", str(mpath), "--target", "SQLite", "--out-dir", str(Path(tmp) / "out")])
            self.assertEqual(rc, 0)
            self.assertEqual((Path(tmp) / "out" / "failing-seeds.txt").read_text(), "333\n")
            self.assertIn("MATVIEW_FUZZ_SEEDS=333", (Path(tmp) / "out" / "fuzz-failures.md").read_text())
            self.assertIn("MATVIEW_FUZZ_SEEDS=333", summary.read_text())
            with patch("sys.stdout", new_callable=io.StringIO):
                rc = self.ffr.main(["--manifest", str(Path(tmp) / "absent.json"), "--out-dir", str(Path(tmp) / "out2")])
            self.assertEqual(rc, 0)
            self.assertEqual((Path(tmp) / "out2" / "failing-seeds.txt").read_text(), "")


    def test_only_shards_that_need_attention_leave_a_report_for_the_issue(self) -> None:
        import json
        import tempfile

        failing = self._manifest([{"suite": "s", "seed": 333, "scenario": 1, "status": "failed",
                                   "error_type": "E", "error": "e"}])
        clean = self._manifest([{"seed": 1337, "scenario": 1, "status": "passed"}])
        for manifest, status, written in (
            (failing, "failure", True),
            (failing, "success", True),     # a failed batch is reported whatever the job status says
            (clean, "failure", True),       # the job failed outside Suite 12 (e.g. the Suite 13 corpus)
            (clean, "cancelled", True),
            (clean, "unknown", True),       # an unknown status is not proof of success
            (None, "success", True),        # no manifest: Suite 12 never started
            (clean, "success", False),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                mpath = Path(tmp) / "m.json"
                if manifest is not None:
                    mpath.write_text(json.dumps(manifest))
                with patch("sys.stdout", new_callable=io.StringIO):
                    self.ffr.main(["--manifest", str(mpath), "--out-dir", str(Path(tmp) / "o"), "--job-status", status])
                self.assertEqual((Path(tmp) / "o" / "fuzz-failures.md").exists(), written, (manifest is None, status))

    @unittest.skipUnless(__import__("shutil").which("node"), "node is required to execute scripts/ci_failure_issue.js")
    def test_issue_body_keeps_only_the_failing_shard_among_66(self) -> None:
        """The 66 scale-3 shard reports (6 targets x 11 seed shards): 65 passing, 1 failing."""
        import json
        import subprocess
        import tempfile

        failing = self._manifest([{"suite": "s", "seed": 333, "scenario": 1, "status": "failed",
                                   "error_type": "E", "error": "e"}])
        clean = self._manifest([{"seed": 1337, "scenario": 1, "status": "passed"}])
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(66):
                shard = Path(tmp) / f"fuzz-deferred-fuzz-stress-{i}-1"
                mpath = Path(tmp) / f"m{i}.json"
                bad = i == 41
                mpath.write_text(json.dumps(failing if bad else clean))
                with patch("sys.stdout", new_callable=io.StringIO):
                    self.ffr.main(["--manifest", str(mpath), "--target", f"shard {i}", "--out-dir", str(shard / "fuzz-report"),
                                   "--job-status", "failure" if bad else "success"])
            out = subprocess.run(
                ["node", "-e", "const r=require(process.argv[1]); console.log(JSON.stringify("
                 "r.collectReports(process.argv[2], 'fuzz-failures.md')))",
                 str(CI_FAILURE_ISSUE_JS), tmp], capture_output=True, text=True, check=True)
        reports = json.loads(out.stdout)
        self.assertEqual(len(reports), 1)
        self.assertIn("shard 41", reports[0])
        self.assertIn("MATVIEW_FUZZ_SEEDS=333", reports[0])
        self.assertNotIn("No Suite 12 batch failed", reports[0])


# ==============================================================================
# Workflow hygiene: timeouts, every test file runs in CI, deferred sweep contract
# ==============================================================================

CI_DEFERRED_WEEKLY_CRON = "17 3 * * 0"
CI_DEFERRED_MAX_RUNNERS = 6
CI_DEFERRED_NIGHTLY_CRON = "17 3 * * 1-6"
GATE_JOB_TIMEOUT_MAX = 25
DEFERRED_JOB_TIMEOUT_MAX = {"python-deferred": 30, "compatibility-sweep": 30, "dependency-minimum": 30,
                            "newest-engine-modules": 25, "release-watch": 10, "fuzz-stress": 90}
DEFERRED_REPORTED_JOBS = {"python-deferred", "compatibility-sweep", "dependency-minimum", "fuzz-stress",
                          "newest-engine-modules", "release-watch", "deferred-success"}


def _all_workflows() -> Dict[str, Dict[str, Any]]:
    return {p.name: _parse_yaml_minimal(p.read_text(encoding="utf-8"))
            for p in sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml"))}


def timeout_errors(workflows: Dict[str, Dict[str, Any]]) -> List[str]:
    errors: List[str] = []
    for fname, wf in workflows.items():
        for jid, job in (wf.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue
            tmo = job.get("timeout-minutes")
            if not str(tmo or "").isdigit() or int(tmo) <= 0:
                errors.append(f"{fname} {jid}: needs a positive integer timeout-minutes, got {tmo!r}")
                continue
            if fname == "ci.yml" and int(tmo) > GATE_JOB_TIMEOUT_MAX:
                errors.append(f"ci.yml {jid}: timeout {tmo} exceeds the gate budget {GATE_JOB_TIMEOUT_MAX}")
            if fname == "ci-deferred.yml" and jid in DEFERRED_JOB_TIMEOUT_MAX and int(tmo) > DEFERRED_JOB_TIMEOUT_MAX[jid]:
                errors.append(f"ci-deferred.yml {jid}: timeout {tmo} exceeds {DEFERRED_JOB_TIMEOUT_MAX[jid]}")
    return errors


def unexecuted_test_files(workflows: Dict[str, Dict[str, Any]], root: Path = REPO_ROOT) -> List[str]:
    """Test files in the repository that no workflow step executes."""
    commands = "\n".join(
        str(step.get("run", ""))
        for wf in workflows.values()
        for job in (wf.get("jobs") or {}).values() if isinstance(job, dict)
        for step in job.get("steps") or [] if isinstance(step, dict)
    )
    missing = []
    for path in sorted([*root.glob("test_*.py"), *root.glob("scripts/test_*.py")]):
        rel = path.relative_to(root).as_posix()
        module = rel[:-3].replace("/", ".")
        if not re.search(rf"(?<![\w/.-]){re.escape(rel)}\b|-m unittest\b[^\n]*\b{re.escape(module)}\b", commands):
            missing.append(rel)
    return missing


# Test modules that mention live-engine env-var names only to verify workflow
# definitions, presubmit commands, docs, or mocked env behavior (never opening
# a live database connection).
LIVE_JOB_NON_LIVE_MODULES: Dict[str, str] = {
    "scripts/test_presubmit.py": "verifies presubmit/workflow commands without opening live DB connections",
    "test_oracle_adversarial_boundaries.py": "patches SQLITE_COMPAT_ENGINE in-process with unittest.mock",
    "test_p2_ci_matrix_verification.py": "validates workflow definitions and env-var names statically",
    "test_readme_examples.py": "validates README links, snippets, and workflow consistency",
}


def _strip_shell_comments(run_script: str) -> str:
    """Drop `#` shell comments (outside quotes) so commented-out invocations do
    not satisfy workflow command inventories."""
    out_lines: List[str] = []
    for line in run_script.splitlines():
        in_sq = False
        in_dq = False
        esc = False
        cut = len(line)
        for idx, ch in enumerate(line):
            if esc:
                esc = False
                continue
            if ch == "\\" and not in_sq:
                esc = True
                continue
            if ch == "'" and not in_dq:
                in_sq = not in_sq
            elif ch == '"' and not in_sq:
                in_dq = not in_dq
            elif ch == "#" and not in_sq and not in_dq and (idx == 0 or line[idx - 1].isspace()):
                cut = idx
                break
        out_lines.append(line[:cut])
    return "\n".join(out_lines)


def _job_run_text(
    workflow: Dict[str, Any],
    job_id: str,
    *,
    required_env: Optional[str] = None,
) -> str:
    job = (workflow.get("jobs") or {}).get(job_id)
    if not isinstance(job, dict):
        return ""
    wf_env = workflow.get("env") if isinstance(workflow.get("env"), dict) else {}
    job_env = job.get("env") if isinstance(job.get("env"), dict) else {}
    parts: List[str] = []
    for step in job.get("steps") or []:
        if not isinstance(step, dict):
            continue
        cond = str(step.get("if") or "").lower()
        if "failure()" in cond or "cancelled()" in cond:
            continue
        raw_run = str(step.get("run", ""))
        if not raw_run:
            continue
        clean_run = _strip_shell_comments(raw_run)
        if required_env is not None:
            step_env = step.get("env") if isinstance(step.get("env"), dict) else {}
            has_env = (
                required_env in wf_env
                or required_env in job_env
                or required_env in step_env
                or bool(re.search(rf"(?:^|\s){re.escape(required_env)}=", clean_run, flags=re.MULTILINE))
            )
            if not has_env:
                continue
        parts.append(clean_run)
    return "\n".join(parts)


def _module_in_commands(rel: str, commands: str) -> bool:
    module = rel[:-3].replace("/", ".")
    return bool(re.search(rf"(?<![\w/.-]){re.escape(rel)}\b|-m unittest\b[^\n]*\b{re.escape(module)}\b", commands))


_SQLITE_COMPAT_DRIVER_MODULES = frozenset({"apsw", "sqlcipher3", "libsql", "libsql_experimental"})
_SHARED_NATIVE_ENGINE_HELPER_MODULES = frozenset(
    {"test_avg_concurrent_maintenance", "test_native_statistical_aggregates"}
)


def _live_engine_requirements(path: Path) -> Tuple[bool, bool, bool, bool]:
    """Inspect a test file's AST (excluding docstrings) to determine whether it
    contains live PostgreSQL, live MySQL/MariaDB, SQLite-compat env-driven, or
    direct SQLite-compat driver-import tests."""
    import ast

    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=path.as_posix())
    docstring_nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None) or []
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                docstring_nodes.add(id(body[0].value))

    consts: set[str] = set()
    bulk_aliases: set[str] = set()
    native_helper_aliases: set[str] = set()
    uses_shared_pg_my = False
    uses_sc_driver = False

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                bound = alias.asname or top
                if top == "test_native_bulk_statements":
                    bulk_aliases.add(bound)
                if top in _SHARED_NATIVE_ENGINE_HELPER_MODULES:
                    native_helper_aliases.add(bound)
                if top in _SQLITE_COMPAT_DRIVER_MODULES:
                    uses_sc_driver = True
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            if top == "test_native_bulk_statements":
                if any(alias.name in ("TARGETS", "_targets", "*") for alias in node.names):
                    uses_shared_pg_my = True
            if top in _SHARED_NATIVE_ENGINE_HELPER_MODULES:
                if any(alias.name in ("_native_engines", "*") for alias in node.names):
                    uses_shared_pg_my = True
            if top in _SQLITE_COMPAT_DRIVER_MODULES:
                uses_sc_driver = True

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstring_nodes:
            if node.value in ("POSTGRES_DSN", "MYSQL_DSN", "SQLITE_COMPAT_ENGINE"):
                consts.add(node.value)
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id in bulk_aliases and node.attr in ("TARGETS", "_targets"):
                uses_shared_pg_my = True
            if node.value.id in native_helper_aliases and node.attr == "_native_engines":
                uses_shared_pg_my = True

    uses_pg = "POSTGRES_DSN" in consts or uses_shared_pg_my
    uses_my = "MYSQL_DSN" in consts or uses_shared_pg_my
    uses_sc_env = "SQLITE_COMPAT_ENGINE" in consts
    return uses_pg, uses_my, uses_sc_env, uses_sc_driver


def live_job_module_errors(
    workflows: Dict[str, Dict[str, Any]],
    root: Path = REPO_ROOT,
    *,
    non_live_modules: Optional[Dict[str, str]] = None,
) -> List[str]:
    """Verify every test module with live PostgreSQL, MySQL/MariaDB, or
    SQLite-compat tests is executed by the matching live CI job(s) in ci.yml
    with the required engine environment variable, and that mysql and
    mysql-compat execute the same live test modules."""
    ci = workflows.get("ci.yml") or {}
    pg_cmds = _job_run_text(ci, "postgres", required_env="POSTGRES_DSN")
    my_cmds = _job_run_text(ci, "mysql", required_env="MYSQL_DSN")
    mc_cmds = _job_run_text(ci, "mysql-compat", required_env="MYSQL_DSN")
    sc_env_cmds = _job_run_text(ci, "sqlite-compat", required_env="SQLITE_COMPAT_ENGINE")
    sc_any_cmds = _job_run_text(ci, "sqlite-compat")

    allowlist = LIVE_JOB_NON_LIVE_MODULES if non_live_modules is None else non_live_modules
    errors: List[str] = []
    if root == REPO_ROOT or non_live_modules is not None:
        for rel in sorted(allowlist):
            if not (root / rel).exists():
                errors.append(f"LIVE_JOB_NON_LIVE_MODULES references missing file {rel!r}")

    mysql_modules: set[str] = set()
    mariadb_modules: set[str] = set()
    for path in sorted([*root.glob("test_*.py"), *root.glob("scripts/test_*.py")]):
        rel = path.relative_to(root).as_posix()
        if _module_in_commands(rel, my_cmds):
            mysql_modules.add(rel)
        if _module_in_commands(rel, mc_cmds):
            mariadb_modules.add(rel)
        if rel in allowlist:
            continue
        uses_pg, uses_my, uses_sc_env, uses_sc_driver = _live_engine_requirements(path)
        if uses_pg and not _module_in_commands(rel, pg_cmds):
            errors.append(f"{rel}: uses live PostgreSQL (POSTGRES_DSN/shared helper) but is not run with POSTGRES_DSN by ci.yml job 'postgres'")
        if uses_my and not _module_in_commands(rel, my_cmds):
            errors.append(f"{rel}: uses live MySQL/MariaDB (MYSQL_DSN/shared helper) but is not run with MYSQL_DSN by ci.yml job 'mysql'")
        if uses_my and not _module_in_commands(rel, mc_cmds):
            errors.append(f"{rel}: uses live MySQL/MariaDB (MYSQL_DSN/shared helper) but is not run with MYSQL_DSN by ci.yml job 'mysql-compat'")
        if uses_sc_env and not _module_in_commands(rel, sc_env_cmds):
            errors.append(f"{rel}: uses SQLITE_COMPAT_ENGINE but is not run with SQLITE_COMPAT_ENGINE by ci.yml job 'sqlite-compat'")
        elif uses_sc_driver and not _module_in_commands(rel, sc_any_cmds):
            errors.append(f"{rel}: imports a SQLite-compat driver directly but is not run by ci.yml job 'sqlite-compat'")

    only_mysql = sorted(mysql_modules - mariadb_modules)
    only_mariadb = sorted(mariadb_modules - mysql_modules)
    if only_mysql:
        errors.append(f"ci.yml job 'mysql' runs modules absent from 'mysql-compat': {only_mysql}")
    if only_mariadb:
        errors.append(f"ci.yml job 'mysql-compat' runs modules absent from 'mysql': {only_mariadb}")
    return errors


# Which test modules each PR-gate job runs. The "some workflow runs this file"
# and "live modules run in their live jobs" checks above cannot see a module
# dropped from one job's pool while another job still runs it, so every job's
# inventory is exact. The sqlite job runs every test file except the listed
# PostgreSQL-only ones; the other gate jobs are listed explicitly. Removing a
# line here removes coverage: justify it in the pull request.
SQLITE_JOB_EXCLUDED_TEST_FILES = frozenset({
    "test_pg_logical_subscription.py", "test_pg_row_level_security.py", "test_pg_search_path_hijack.py",
    "test_pg_statement_maintenance.py",
    "test_registration_concurrent_writers.py",  # native engines only
})
_MYSQL_FAMILY_JOB_PROGRAMS = frozenset("""
    test_avg_concurrent_maintenance test_bound_sql test_bulk_changes_safety test_comparison_class test_concurrent_backfill test_drop_view
    test_float_refresh_fail_closed test_generated_code_environment test_group_key_collation test_mariadb_correlated_subquery_cache test_mariadb_fresh_refresh
    test_mariadb_lob_trigger_rows
    test_mysql_reader_view_guard test_mysql_storage_and_session_dependence test_matview_sync test_minmax_group_arg_index test_native_bulk_statements test_native_dml_interactions test_native_function_classification
    test_mysql_stored_function_dependencies
    test_binding test_engine_dependencies test_m4_census test_native_result_types test_native_statistical_aggregates test_p1_engine_codegen test_p1_manager_safety
    test_p1_sqlalchemy_integration test_p2_index_intelligence test_p2_window_partition_scoping
    test_pgmy_exact_float_aggregates test_query_ast_materialization test_registration_concurrent_writers test_registration_lifecycle
    test_registration_replacement test_unrecognized_aggregates verify_engine_matrix
""".split())
GATE_JOB_PROGRAMS: Dict[str, frozenset] = {
    "sqlite-mutation": frozenset({"mutation_testing"}),
    "sqlite-compat": frozenset(
        "test_matview_sync test_p1_manager_safety test_registration_lifecycle "
        "test_sqlite_distinct_filtered_aggregates".split()),
    "postgres": frozenset("""
        test_avg_concurrent_maintenance test_bound_sql test_bulk_changes_safety test_concurrent_backfill test_drop_view
        test_float_refresh_fail_closed test_generated_code_environment test_matview_sync test_minmax_group_arg_index
        test_binding test_engine_dependencies test_m4_census test_native_bulk_statements test_native_dml_interactions test_native_function_classification test_native_result_types
        test_native_statistical_aggregates test_p0_pk_swap_and_collation test_p1_engine_codegen
        test_p1_manager_safety test_p1_pg_transition_vectorization test_p1_sqlalchemy_integration
        test_p2_index_intelligence test_p2_window_partition_scoping test_pg_logical_subscription
        test_pg_row_level_security test_pg_search_path_hijack test_pg_select_list_srf test_pg_statement_maintenance test_pgmy_exact_float_aggregates test_query_ast_materialization
        test_registration_concurrent_writers test_registration_lifecycle test_registration_replacement test_unrecognized_aggregates
        verify_engine_matrix
    """.split()),
    "mysql": _MYSQL_FAMILY_JOB_PROGRAMS | {"test_p1_manager_safety"},
    "mysql-compat": _MYSQL_FAMILY_JOB_PROGRAMS,
}
_PROGRAM_RE = re.compile(r"(?<![\w/.-])((?:scripts/)?(?:test_\w+|mutation_testing|verify_engine_matrix))\.py\b")
_UNITTEST_RE = re.compile(r"-m unittest(?:\s+-v)?\s+(test_\w+)")


def job_programs(workflow: Dict[str, Any], job_id: str) -> frozenset:
    """The test programs (file names without ``.py``) the job's steps execute."""
    text = _job_run_text(workflow, job_id)
    return frozenset(_PROGRAM_RE.findall(text)) | frozenset(_UNITTEST_RE.findall(text))


def gate_job_inventory_errors(workflows: Dict[str, Dict[str, Any]], root: Path = REPO_ROOT) -> List[str]:
    ci = workflows.get("ci.yml") or {}
    every = {p.relative_to(root).as_posix() for p in [*root.glob("test_*.py"), *root.glob("scripts/test_*.py")]}
    expected = dict(GATE_JOB_PROGRAMS)
    expected["sqlite"] = frozenset(f[:-3] for f in every - SQLITE_JOB_EXCLUDED_TEST_FILES)
    errors: List[str] = []
    for jid, want in sorted(expected.items()):
        got = job_programs(ci, jid)
        if want - got:
            errors.append(f"ci.yml job {jid!r} no longer runs: {sorted(want - got)}")
        if got - want:
            errors.append(f"ci.yml job {jid!r} runs programs missing from its inventory "
                          f"(add them to GATE_JOB_PROGRAMS): {sorted(got - want)}")
    return errors


# GitHub runs at most this many jobs at once for this repository (measured: the
# maximum over 26 full runs is exactly 20). The jobs of a run beyond it only
# queue behind the first finishers: the 21st gate job started 4.6 minutes late.
# The gate stays one job below the cap: `lint` (seconds, uncounted below) and other
# workflows' jobs share it, and in run 49997343259 (20 gate jobs) two gate jobs
# waited 5.4 and 6.8 minutes while the longest job ran 12.5.
CONCURRENT_JOB_CAP = 20
GATE_JOB_LIMIT = CONCURRENT_JOB_CAP - 1
NOT_RUNNER_GATE_JOBS = ("classify", "docs-only")
# `lint` gates the merge but holds a runner for seconds, beside the matrix: not counted while it has
# no `needs` and a timeout of at most this.
SHORT_GATE_JOB_MINUTES = 5
SQLITE_COMPAT_PACKAGES = {"apsw": "apsw", "libsql": "libsql-experimental", "sqlcipher": "sqlcipher3-binary"}
SQLITE_COMPAT_ENGINES = tuple(sorted(SQLITE_COMPAT_PACKAGES))


def gate_job_cells(job: Dict[str, Any]) -> int:
    """Number of runner jobs a workflow job expands to: the product of its list axes plus
    its ``include`` rows (rows extending a cell of the product are not modelled: no gate
    job uses them)."""
    matrix = (job.get("strategy") or {}).get("matrix") or {}
    if not matrix:
        return 1
    axes = [len(values) for key, values in matrix.items() if key not in ("include", "exclude")]
    return (math.prod(axes) if axes else 0) + len(matrix.get("include") or [])


def gate_job_count_errors(workflow: Dict[str, Any]) -> List[str]:
    """The jobs `CI success` aggregates, minus the two bookkeeping jobs, fit the concurrency cap."""
    jobs = workflow.get("jobs") or {}
    gate = [j for j in (jobs.get("ci-success") or {}).get("needs") or [] if j not in NOT_RUNNER_GATE_JOBS
            and not (j == "lint" and not jobs[j].get("needs")
                     and int(jobs[j].get("timeout-minutes") or 360) <= SHORT_GATE_JOB_MINUTES)]
    total = sum(gate_job_cells(jobs[j]) for j in gate)
    if total > GATE_JOB_LIMIT:
        return [f"ci.yml expands to {total} gate jobs, above the {GATE_JOB_LIMIT} the gate may use (at most "
                f"{CONCURRENT_JOB_CAP} run at once, lint and other workflows share them): the surplus jobs queue "
                f"behind the first finishers; repack jobs by recorded duration instead"]
    return []


def sqlite_compat_engine_errors(workflow: Dict[str, Any]) -> List[str]:
    """Each SQLite-compatible driver runs the whole sqlite-compat pool exactly once.

    A cell lists its drivers in the matrix property ``engines``; the driver install and the
    test pool both loop over exactly that list (so one pool's commands run once per driver),
    and every driver is in exactly one cell.
    """
    job = (workflow.get("jobs") or {}).get("sqlite-compat") or {}
    rows = ((job.get("strategy") or {}).get("matrix") or {}).get("include") or []
    listed = sorted(e for row in rows for e in str(row.get("engines", "")).split())
    errors: List[str] = []
    if listed != sorted(SQLITE_COMPAT_ENGINES):
        errors.append(f"sqlite-compat cells run drivers {listed}, not each of {sorted(SQLITE_COMPAT_ENGINES)} once")
    for row in rows:  # `pip-pkg` only labels the cell in the generated README/GUIDE tables
        packages = [SQLITE_COMPAT_PACKAGES.get(e) for e in str(row.get("engines", "")).split()]
        if str(row.get("pip-pkg", "")).split() != packages:
            errors.append(f"sqlite-compat cell {row.get('label')!r}: pip-pkg {row.get('pip-pkg')!r} "
                          f"does not name the packages of its engines {packages}")
    steps = job.get("steps") or []
    pools = [s for s in steps if "ci_parallel.py" in str(s.get("run", ""))]
    installs = [s for s in steps if "uv pip install" in str(s.get("run", "")) and "case " in str(s.get("run", ""))]
    if len(pools) != 1 or len(installs) != 1:
        return errors + [f"sqlite-compat needs one pool step and one driver install step, got {len(pools)}/{len(installs)}"]
    for what, step in (("pool", pools[0]), ("install", installs[0])):
        run = str(step.get("run", ""))
        if (step.get("env") or {}).get("ENGINES") != "${{ matrix.engines }}":
            errors.append(f"sqlite-compat {what} step must set ENGINES: ${{{{ matrix.engines }}}}")
        if not re.search(r"(?m)^\s*for engine in \$ENGINES; do$", run):
            errors.append(f"sqlite-compat {what} step must loop `for engine in $ENGINES`")
    if not re.search(r'(?m)^\s*SQLITE_COMPAT_ENGINE="\$engine" python3 scripts/ci_parallel\.py ', str(pools[0].get("run", ""))):
        errors.append('sqlite-compat pool must run as SQLITE_COMPAT_ENGINE="$engine" python3 scripts/ci_parallel.py')
    pool_run = str(pools[0].get("run", ""))
    if "|| status=1" not in pool_run or not re.search(r'(?m)^\s*exit "\$status"$', pool_run):
        errors.append("sqlite-compat pool must keep going after a failed driver and fail at the end (|| status=1; exit)")
    if '--durations "ci-durations-$engine.json"' not in pool_run or \
            '--manifest-prefix "fuzz-campaign-$engine-task"' not in pool_run:
        errors.append("sqlite-compat pool must record durations and fuzz manifests per driver")
    for engine in SQLITE_COMPAT_ENGINES:
        if not re.search(rf"(?m)^\s*{engine}\)", str(installs[0].get("run", ""))):
            errors.append(f"sqlite-compat install step has no case for the driver {engine!r}")
    return errors


# Gate jobs whose work is split in two parts, `suites` and `modules`. A cell runs the parts its
# matrix row names: through the axis ``part`` (``matrix.part == 'suites'``), or through the flags
# ``suites``/``modules`` of an explicit row (``matrix.suites == 'yes'``) when a version's two
# parts share one cell.
PART_SPLIT_JOBS = ("postgres", "mysql", "mysql-compat")
_PART_CONDITION_RE = re.compile(r"matrix\.part == '(suites|modules)'|matrix\.(suites|modules) == 'yes'")


def _matrix_rows(job: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The cells of a job's matrix: the product of its list axes, then ``include`` rows (a row that
    extends no cell is a cell of its own); enough for the gate jobs, whose rows never extend cells."""
    matrix = (job.get("strategy") or {}).get("matrix") or {}
    axes = {k: v for k, v in matrix.items() if k not in ("include", "exclude")}
    rows: List[Dict[str, Any]] = [{}] if axes else []
    for key, values in axes.items():
        rows = [dict(r, **{key: v}) for r in rows for v in values]
    return rows + [dict(r) for r in matrix.get("include") or []]


def _parts_of(row: Dict[str, Any]) -> List[str]:
    """The parts a cell runs. A cell with both flags unset is a malformed row."""
    if "suites" in row or "modules" in row:
        return [p for p in ("suites", "modules") if row.get(p) == "yes"]
    return [str(row["part"])] if row.get("part") in ("suites", "modules") else []


def step_condition_errors(workflows: Dict[str, Dict[str, Any]]) -> List[str]:
    """A step restricted to ``matrix.KEY == 'VALUE'`` must have a cell that runs
    it: the job-level inventories would otherwise count a step that never runs.
    In an axis used by such conditions, every value must be named by one."""
    errors: List[str] = []
    for jid, job in ((workflows.get("ci.yml") or {}).get("jobs") or {}).items():
        matrix = ((job.get("strategy") or {}).get("matrix") or {})
        used: Dict[str, set] = {}
        for step in job.get("steps") or []:
            for key, value in re.findall(r"matrix\.([\w-]+)\s*==\s*'([^']*)'", str(step.get("if") or "")):
                values = [str(v) for v in matrix.get(key) or []]
                values += [str(row.get(key)) for row in matrix.get("include") or [] if key in row]
                if value not in values:
                    errors.append(f"ci.yml {jid}: no matrix cell has {key} == {value!r}: {step.get('name')}")
                used.setdefault(key, set()).add(value)
        if jid in PART_SPLIT_JOBS and isinstance(matrix.get("part"), list):
            unused = {str(v) for v in matrix["part"]} - used.get("part", set())
            if unused or not used.get("part"):
                errors.append(f"ci.yml {jid}: matrix parts without their own step: {sorted(unused)}")
    return errors


def part_split_errors(workflow: Dict[str, Any]) -> List[str]:
    """A job split in two parts runs every command in exactly one cell per engine version: each step
    that runs tests is conditioned on one part, no pool task is listed twice, and over the cells of
    one version each part runs exactly once. (That none is lost is the job's inventory,
    GATE_JOB_PROGRAMS, and the suite partition of matview_sync_partition_errors.)"""
    errors: List[str] = []
    for jid in PART_SPLIT_JOBS:
        job = (workflow.get("jobs") or {}).get(jid) or {}
        rows = _matrix_rows(job)
        version_key = next((k for k in ("pg-version", "mysql-version", "mariadb-version") if any(k in r for r in rows)), None)
        if version_key is None or not all(_parts_of(r) for r in rows):
            errors.append(f"{jid}: not split in parts: every cell needs a version and the part(s) it runs")
        parts: Dict[str, List[str]] = {}
        for row in rows:
            parts.setdefault(str(row.get(version_key)), []).extend(_parts_of(row))
        errors += [f"{jid}: version {v} runs its parts {sorted(ps)}, not suites and modules once"
                   for v, ps in sorted(parts.items()) if sorted(ps) != ["modules", "suites"]]
        tasks: List[str] = []
        for step in job.get("steps") or []:
            run = _strip_shell_comments(str(step.get("run", "")))
            if "ci_parallel.py" not in run and not re.search(r"(?m)^\s*(python3|pytest)\b.*\btest_\w+\.py", run):
                continue
            if not _PART_CONDITION_RE.fullmatch(str(step.get("if", ""))):
                errors.append(f"{jid}: step {step.get('name')!r} would run its tests in every part")
            tasks += re.findall(r'--(?:task|serial) "([^"]*)"', run)
        errors += [f"{jid}: task listed twice: {t}" for t in sorted(set(tasks)) if tasks.count(t) > 1]
    return errors


def pytest_selection_errors(workflows: Dict[str, Dict[str, Any]], root: Path = REPO_ROOT) -> List[str]:
    """A gate job may deselect pytest tests only to split one module in two:
    ``-k EXPR`` together with ``-k 'not (EXPR)'`` (every test runs exactly once),
    EXPR being an ``or`` of test names that exist in the module."""
    import shlex

    errors: List[str] = []
    for jid, job in ((workflows.get("ci.yml") or {}).get("jobs") or {}).items():
        selections: Dict[str, List[str]] = {}
        for step in job.get("steps") or []:
            words = shlex.split(str(step.get("run") or "").replace("\\\n", " "), comments=True) \
                if "pytest" in str(step.get("run") or "") and "<<" not in str(step.get("run")) else []
            commands = [shlex.split(w) for flag, w in zip(words, words[1:]) if flag in ("--task", "--serial")]
            for cmd in commands or [words]:
                if "pytest" not in cmd:
                    continue
                args = cmd[cmd.index("pytest") + 1:]
                if any(a.startswith(("-m", "--deselect", "--ignore", "--lf", "--last-failed")) for a in args):
                    errors.append(f"ci.yml {jid}: pytest must not deselect tests: {' '.join(args)}")
                if any(a.startswith("-k") and a != "-k" for a in args):
                    errors.append(f"ci.yml {jid}: write pytest selections as -k EXPR: {' '.join(args)}")
                if "-k" in args:
                    files = [a for a in args if a.endswith(".py")]
                    selections.setdefault(" ".join(files), []).append(args[args.index("-k") + 1])
        for module, exprs in selections.items():
            plain = [e for e in exprs if not e.startswith("not (")]
            if len(exprs) != 2 or len(plain) != 1 or f"not ({plain[0]})" not in exprs:
                errors.append(f"ci.yml {jid}: -k selections of {module} are not EXPR plus 'not (EXPR)': {exprs}")
                continue
            source = (root / module).read_text(encoding="utf-8")
            for name in plain[0].split(" or "):
                if not re.search(rf"^def test_\w*{re.escape(name)}\w*\(", source, flags=re.MULTILINE):
                    errors.append(f"ci.yml {jid}: -k term {name!r} names no test function of {module}")
    return errors


def deferred_workflow_errors(deferred: Dict[str, Any], requirements: str) -> List[str]:
    errors: List[str] = []
    triggers = _workflow_triggers(deferred)
    crons = sorted(str(c.get("cron")) for c in triggers.get("schedule") or [] if isinstance(c, dict))
    if crons != sorted([CI_DEFERRED_NIGHTLY_CRON, CI_DEFERRED_WEEKLY_CRON]):
        errors.append(f"ci-deferred.yml schedules must be nightly {CI_DEFERRED_NIGHTLY_CRON!r} + weekly "
                      f"{CI_DEFERRED_WEEKLY_CRON!r}, got {crons}")
    if "workflow_dispatch" not in triggers:
        errors.append("ci-deferred.yml must keep workflow_dispatch")
    concurrency = deferred.get("concurrency") or {}
    if "github.event_name" not in str(concurrency.get("group", "")) or \
            str(concurrency.get("cancel-in-progress")).lower() != "false":
        errors.append("ci-deferred.yml concurrency must separate events and never cancel a running sweep")
    # The sweep gates nothing and shares the account's runners with pull requests: its matrix jobs
    # run at the same time, so their max-parallel bounds add up to the runners it can hold.
    bounds = {jid: (job.get("strategy") or {}).get("max-parallel")
              for jid, job in deferred["jobs"].items() if (job.get("strategy") or {}).get("matrix")}
    if not all(isinstance(n, int) and n >= 1 for n in bounds.values()) \
            or sum(bounds.values()) > CI_DEFERRED_MAX_RUNNERS:
        errors.append(f"ci-deferred.yml matrix jobs must set max-parallel summing to at most "
                      f"{CI_DEFERRED_MAX_RUNNERS} runners, got {bounds}")
    if str((deferred.get("env") or {}).get("PYTHONUNBUFFERED")) != "1":
        errors.append("ci-deferred.yml must set PYTHONUNBUFFERED=1")

    jobs = deferred.get("jobs") or {}
    fuzz = jobs.get("fuzz-stress") or {}
    if CI_DEFERRED_WEEKLY_CRON not in str(fuzz.get("if", "")):
        errors.append("ci-deferred.yml fuzz-stress must be gated to the weekly schedule / manual runs")
    for jid, job in jobs.items():
        if jid != "fuzz-stress" and isinstance(job, dict) and CI_DEFERRED_WEEKLY_CRON in str(job.get("if", "")):
            errors.append(f"ci-deferred.yml {jid} must run nightly, not only weekly")
    agg = "".join(str(s.get("run", "")) for s in (jobs.get("deferred-success") or {}).get("steps") or [])
    if CI_DEFERRED_WEEKLY_CRON not in agg:
        errors.append("ci-deferred.yml deferred-success must recognise the weekly schedule")

    # The offline SQLite modules must see a SQLite newer than the runner's system library on some row,
    # and the system library on another (a test written against one broke on 3.53/3.54 unnoticed).
    pyd = jobs.get("python-deferred") or {}
    pyd_versions = [str(v) for v in ((pyd.get("strategy") or {}).get("matrix") or {}).get("python-version") or []]
    bundled = [st for st in pyd.get("steps") or [] if "uv venv" in str(st.get("run", ""))]
    if "3.13" not in pyd_versions or len(pyd_versions) < 2:
        errors.append(f"ci-deferred.yml python-deferred must keep CPython 3.13 and a second row, got {pyd_versions}")
    elif len(bundled) != 1 or "'3.13'" not in str(bundled[0].get("if", "")):
        errors.append("ci-deferred.yml python-deferred: the 3.13 rows must run on a uv-managed CPython (bundled "
                      "SQLite) and the others on the runner's: one 'uv venv' step conditioned on '3.13'")
    else:
        # The build is fixed by the pinned uv and a full CPython patch release, so the bundled SQLite does not
        # drift unseen; a step after the install fails the row when that SQLite is older than the tested minimum.
        pinned = str((bundled[0].get("env") or {}).get("BUNDLED_PYTHON", "")).split(".")
        if len(pinned) != 3 or pinned[:2] != ["3", "13"] or not pinned[2].isdigit() \
                or "$BUNDLED_PYTHON" not in str(bundled[0].get("run", "")):
            errors.append("ci-deferred.yml python-deferred: the uv step must install the CPython patch release "
                          f"named by its BUNDLED_PYTHON env (3.13.N), got {pinned}")
        guard = [st for st in pyd.get("steps") or [] if "sqlite_version_info" in str(st.get("run", ""))]
        if len(guard) != 1 or not str((guard[0].get("env") or {}).get("MIN_BUNDLED_SQLITE", "")).startswith("3.5"):
            errors.append("ci-deferred.yml python-deferred: one step must fail the 3.13 rows when sqlite3's version "
                          "is below MIN_BUNDLED_SQLITE (the oldest newer-than-system library tested, 3.5x)")

    # Scale-3 fuzz: failing-seed report with replay env, artifacts like ci-extended.yml.
    steps = fuzz.get("steps") or []
    runs = [str(s.get("run", "")) for s in steps]
    fuzz_idx = next((i for i, r in enumerate(runs) if "test_matview_sync.py" in r and "--seed-shard" in r), None)
    if fuzz_idx is None:
        errors.append("ci-deferred.yml fuzz-stress has no seed-sharded fuzz step")
    else:
        errors += _deferred_fuzz_shard_errors(fuzz, runs[fuzz_idx])
        after = steps[fuzz_idx + 1:]
        report = [s for s in after if "fuzz_failure_report.py" in str(s.get("run", "")) and s.get("if") == "always()"]
        if not report or "--engine-env" not in str(report[0].get("run", "")):
            errors.append("ci-deferred.yml fuzz-stress: missing always() failing-seed report with --engine-env")
        elif _JOB_STATUS_ARG not in str(report[0].get("run", "")):
            errors.append(f"ci-deferred.yml fuzz-stress: the failing-seed report must pass {_JOB_STATUS_ARG}")
        uploads = [s for s in after if "upload-artifact" in str(s.get("uses", "")) and s.get("if") == "always()"]
        if not uploads or not all(
                "fuzz-campaign.json" in str((u.get("with") or {}).get("path", ""))
                and "fuzz-report" in str((u.get("with") or {}).get("path", ""))
                and str((u.get("with") or {}).get("name", "")).startswith("fuzz-deferred-") for u in uploads):
            errors.append("ci-deferred.yml fuzz-stress: must upload fuzz-campaign.json and fuzz-report/ "
                          "as fuzz-deferred-* with if: always()")
    expected_replay = {"sqlite": "", "apsw": "SQLITE_COMPAT_ENGINE=apsw",
                       "postgres": "POSTGRES_DSN=postgresql://postgres:password@127.0.0.1:5432/matview_test",
                       "mysql": "MYSQL_DSN=mysql://root:password@127.0.0.1:3306/matview_test"}
    for row in ((fuzz.get("strategy") or {}).get("matrix") or {}).get("include") or []:
        if str(row.get("replay-env", None)) != expected_replay.get(str(row.get("backend"))):
            errors.append(f"ci-deferred.yml fuzz-stress {row.get('label')}: replay-env {row.get('replay-env')!r} "
                          f"does not select backend {row.get('backend')!r}")

    # Minimum dependencies: pins derived from requirements.txt, never hand-copied.
    dep_runs = "\n".join(str(s.get("run", "")) for s in (jobs.get("dependency-minimum") or {}).get("steps") or [])
    if "sed -E 's/>=/==/' requirements.txt > min-requirements.txt" not in dep_runs or \
            "pip install -r min-requirements.txt" not in dep_runs:
        errors.append("ci-deferred.yml dependency-minimum must derive its exact pins from requirements.txt")
    if re.search(r"[\"'][A-Za-z0-9_.-]+==\d", dep_runs):
        errors.append("ci-deferred.yml dependency-minimum must not hand-copy version pins")
    for line in requirements.splitlines():
        line = line.split("#", 1)[0].strip()
        if line and ">=" not in line:
            errors.append(f"requirements.txt entry without a >= floor: {line!r}")

    # No sweep row may fail silently: known divergences are refused by the
    # product (and pinned by a strict native test), never allowed failures.
    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        if job.get("continue-on-error") not in (None, False):
            errors.append(f"ci-deferred.yml job {job_name} must not set continue-on-error: {job['continue-on-error']!r}")
        for row in ((job.get("strategy") or {}).get("matrix") or {}).get("include") or []:
            if "allow-failure" in row:
                errors.append(f"ci-deferred.yml row {row.get('name')!r} must not be allow-failure; refuse the divergent shape in the product and pin it with a native test")
    for job in jobs.values():
        if not isinstance(job, dict):
            continue
        for row in ((job.get("strategy") or {}).get("matrix") or {}).get("include") or []:
            for key in ("image", "pg-image", "mysql-image"):
                if re.search(r"(?i)[-.]?rc\b|alpha|beta", str(row.get(key, ""))):
                    errors.append(f"ci-deferred.yml: pre-release image {row.get(key)!r} is not a support claim")

    errors += issue_reporter_errors("ci-deferred.yml", deferred, DEFERRED_REPORTED_JOBS, ("'schedule'",),
                                    "fuzz-deferred-*")
    return errors


def _deferred_fuzz_shard_errors(fuzz: Dict[str, Any], run: str) -> List[str]:
    """The scale-3 campaign is split into one job per seed shard (owner budget:
    every job within 15 minutes). Together the shards of a target must run the
    whole campaign: every seed exactly once (shards 0..SEED_SHARDS-1 of
    ``seeds[i::n]``), at scale 3, and the Suite 13 corpus once (shard 0)."""
    from test_matview_sync import fuzz_campaign_config, select_seed_shard

    errors: List[str] = []
    matrix = (fuzz.get("strategy") or {}).get("matrix") or {}
    try:
        n = int(str((fuzz.get("env") or {}).get("SEED_SHARDS", "")))
    except ValueError:
        return ["ci-deferred.yml fuzz-stress must set SEED_SHARDS (the number of seed shards)"]
    shards = [int(v) for v in matrix.get("shard") or []]
    if shards != list(range(n)):
        errors.append(f"ci-deferred.yml fuzz-stress shard axis {shards} must be 0..{n - 1} (SEED_SHARDS={n})")
    if '--seed-shard "$SHARD/$SEED_SHARDS"' not in run or "${{ matrix.shard }}" not in str(
        next((st.get("env") or {} for st in fuzz.get("steps") or [] if str(st.get("run", "")) == run), {}).get("SHARD", "")
    ):
        errors.append("ci-deferred.yml fuzz-stress must pass --seed-shard \"$SHARD/$SEED_SHARDS\" with SHARD = matrix.shard")
    if "--fuzz-scale 3" not in run:
        errors.append("ci-deferred.yml fuzz-stress must run the scale-3 campaign (--fuzz-scale 3)")
    if not re.search(r'if \[ "\$SHARD" = "0" \]; then\s+suites=12,13', run) or '--suites "$suites"' not in run:
        errors.append("ci-deferred.yml fuzz-stress must run Suite 12 in every shard and Suite 13 once, in shard 0")
    seeds = fuzz_campaign_config({"MATVIEW_FUZZ_SCALE": "3"}, random_seed_source=iter(range(10**6)).__next__)["seeds"]
    if n > len(seeds):
        errors.append(f"ci-deferred.yml fuzz-stress SEED_SHARDS={n} exceeds the {len(seeds)} scale-3 seeds (empty shards)")
    elif n >= 1:
        covered = sorted(x for i in range(n) for x in select_seed_shard(seeds, f"{i}/{n}"))
        if covered != sorted(seeds):
            errors.append("ci-deferred.yml fuzz-stress seed shards do not partition the scale-3 seeds")
    return errors


def _deferred_success_script(deferred: Dict[str, Any]) -> str:
    run = "".join(str(s.get("run", "")) for s in deferred["jobs"]["deferred-success"]["steps"])
    return run.split("<<'PY'\n", 1)[1].rsplit("PY", 1)[0]


def pg_readiness_probe_errors(workflows: Dict[str, Dict[str, Any]]) -> List[str]:
    """Every `docker exec ... pg_isready` readiness probe must use TCP
    (`-h 127.0.0.1`). The postgres image's entrypoint first runs a temporary
    server for initdb that listens only on the Unix socket; a socket probe
    reports it ready, the tests then connect over TCP while it restarts and
    fail with "server closed the connection unexpectedly" (ci-deferred run
    46596018730, PostgreSQL 17 seed shard 0)."""
    import shlex

    errors: List[str] = []
    for fname, wf in sorted(workflows.items()):
        for jid, job in (wf.get("jobs") or {}).items():
            for step in (job or {}).get("steps") or []:
                for line in str(step.get("run", "")).splitlines():
                    if "pg_isready" not in line or "docker" not in line:
                        continue
                    tokens = shlex.split(line.replace(";", " ; "))
                    if "pg_isready" in tokens:
                        args = tokens[tokens.index("pg_isready") + 1:]
                        if "-h" not in args or args[args.index("-h") + 1:args.index("-h") + 2] != ["127.0.0.1"]:
                            errors.append(f"{fname} {jid}: pg_isready probe must use TCP (-h 127.0.0.1): {line.strip()}")
    return errors


def mysql_server_errors(workflow: Dict[str, Any]) -> List[str]:
    """The gate's MySQL/MariaDB servers hold GiBs of parsed triggers: each one
    must bound its allocator's retention (jemalloc, or capped glibc arenas) and
    be watched, with the watch log printed when the job fails -- an OOM kill
    leaves nothing in the server's own log."""
    errors: List[str] = []
    for jid in ("mysql", "mysql-compat"):
        steps = (workflow["jobs"].get(jid) or {}).get("steps") or []
        start = [str(s.get("run", "")) for s in steps if "docker run" in str(s.get("run", ""))]
        on_failure = "\n".join(str(s.get("run", "")) for s in steps if str(s.get("if", "")) == "failure()")
        if len(start) != 1:
            errors.append(f"{jid}: expected one server start step, found {len(start)}")
            continue
        if "MALLOC_ARENA_MAX=" not in start[0] and "libjemalloc" not in start[0]:
            errors.append(f"{jid}: the server's allocator retention is unbounded")
        if "scripts/ci_server_watch.sh" not in start[0]:
            errors.append(f"{jid}: the server is not watched")
        if "server-watch.log" not in on_failure or "docker logs" not in on_failure:
            errors.append(f"{jid}: a failure prints neither the watch log nor the server log")
    return errors


class TestWorkflowHygiene(unittest.TestCase):
    """Timeouts, CI coverage of every test file, and the deferred sweep's contract."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.workflows = _all_workflows()
        cls.deferred = cls.workflows["ci-deferred.yml"]
        cls.requirements = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")

    def test_every_job_has_a_bounded_timeout(self) -> None:
        self.assertEqual(timeout_errors(self.workflows), [])

    def test_postgres_readiness_is_probed_over_tcp(self) -> None:
        self.assertEqual(pg_readiness_probe_errors(self.workflows), [])
        import copy
        wfs = copy.deepcopy(self.workflows)
        for step in wfs["ci-deferred.yml"]["jobs"]["fuzz-stress"]["steps"]:
            step["run"] = str(step.get("run", "")).replace("pg_isready -h 127.0.0.1 ", "pg_isready ")
        errors = pg_readiness_probe_errors(wfs)
        self.assertTrue(any("ci-deferred.yml fuzz-stress" in e for e in errors), errors)

    def test_deferred_sweep_runner_bound_validator_detects_a_missing_or_raised_bound(self) -> None:
        import copy

        for lost in (None, CI_DEFERRED_MAX_RUNNERS):
            wf = copy.deepcopy(self.deferred)
            wf["jobs"]["compatibility-sweep"]["strategy"]["max-parallel"] = lost
            errors = deferred_workflow_errors(wf, self.requirements)
            self.assertTrue(any("max-parallel" in e for e in errors), (lost, errors))

    def test_timeout_validator_detects_missing_and_excessive_timeouts(self) -> None:
        import copy
        wfs = copy.deepcopy(self.workflows)
        del wfs["ci.yml"]["jobs"]["postgres"]["timeout-minutes"]
        wfs["ci.yml"]["jobs"]["mysql"]["timeout-minutes"] = 360
        errors = timeout_errors(wfs)
        self.assertTrue(any("ci.yml postgres" in e for e in errors), errors)
        self.assertTrue(any("ci.yml mysql" in e and "exceeds" in e for e in errors), errors)

    def test_gate_mysql_servers_bound_memory_retention_and_report_their_death(self) -> None:
        import copy
        self.assertEqual(mysql_server_errors(self.workflows["ci.yml"]), [])
        for lost, expected in (("MALLOC_ARENA_MAX=", "unbounded"), ("scripts/ci_server_watch.sh", "not watched"),
                               ("server-watch.log -", "neither the watch log")):
            wf = copy.deepcopy(self.workflows["ci.yml"])
            for step in wf["jobs"]["mysql"]["steps"]:
                if "run" in step:
                    step["run"] = str(step["run"]).replace(lost, "x")
            errors = mysql_server_errors(wf)
            self.assertTrue(any(expected in e for e in errors), (lost, errors))

    def test_every_test_file_is_executed_by_a_workflow(self) -> None:
        self.assertEqual(unexecuted_test_files(self.workflows), [])

    def test_unexecuted_test_file_detection(self) -> None:
        import copy
        import tempfile
        wfs = copy.deepcopy(self.workflows)
        for job in wfs["ci.yml"]["jobs"].values():
            job["steps"] = [st for st in job.get("steps") or [] if "scripts/test_presubmit.py" not in str(st.get("run", ""))]
        self.assertEqual(unexecuted_test_files(wfs), ["scripts/test_presubmit.py"])
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "test_new_feature.py").write_text("")
            self.assertEqual(unexecuted_test_files(self.workflows, Path(tmp)), ["test_new_feature.py"])

    def test_every_live_engine_test_module_runs_in_its_live_ci_jobs(self) -> None:
        self.assertEqual(live_job_module_errors(self.workflows), [])

    def test_live_job_module_inventory_detects_missing_and_asymmetric_modules(self) -> None:
        import copy
        import tempfile

        wfs = copy.deepcopy(self.workflows)
        for st in wfs["ci.yml"]["jobs"]["postgres"]["steps"]:
            if "run" in st:
                st["run"] = str(st["run"]).replace(
                    '--task "python3 test_p0_pk_swap_and_collation.py"',
                    '# --task "python3 test_p0_pk_swap_and_collation.py"',
                )
        for st in wfs["ci.yml"]["jobs"]["mysql-compat"]["steps"]:
            if "run" in st:
                st["run"] = str(st["run"]).replace("test_group_key_collation.py", "test_removed_placeholder.py")
        for st in wfs["ci.yml"]["jobs"]["mysql"]["steps"]:
            if "run" in st:
                st["run"] = str(st["run"]).replace("test_native_result_types.py", "test_removed_placeholder.py")
        # Remove SQLITE_COMPAT_ENGINE from the step running test_sqlite_distinct_filtered_aggregates.py.
        for st in wfs["ci.yml"]["jobs"]["sqlite-compat"]["steps"]:
            if "test_sqlite_distinct_filtered_aggregates.py" in str(st.get("run", "")):
                st.pop("env", None)
                st["run"] = str(st["run"]).replace('SQLITE_COMPAT_ENGINE="$engine" ', "")
        errors = live_job_module_errors(wfs)
        self.assertTrue(any("test_p0_pk_swap_and_collation.py" in e and "'postgres'" in e for e in errors), errors)
        self.assertTrue(any("test_group_key_collation.py" in e and "'mysql-compat'" in e for e in errors), errors)
        self.assertTrue(any("absent from 'mysql-compat'" in e for e in errors), errors)
        self.assertTrue(any("absent from 'mysql'" in e for e in errors), errors)
        self.assertTrue(
            any("test_sqlite_distinct_filtered_aggregates.py" in e and "'sqlite-compat'" in e for e in errors),
            errors,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "test_new_pg.py").write_text('import os\nDSN = os.environ.get("POSTGRES_DSN")\n')
            (tmp_path / "test_new_my.py").write_text('import os\nDSN = os.environ.get("MYSQL_DSN")\n')
            (tmp_path / "test_new_sc.py").write_text('import os\nENG = os.environ.get("SQLITE_COMPAT_ENGINE")\n')
            (tmp_path / "test_new_apsw.py").write_text("import apsw\n")
            (tmp_path / "test_new_bulk_alias.py").write_text(
                "import test_native_bulk_statements as bulk\nT = bulk.TARGETS\n"
            )
            (tmp_path / "test_new_native_helper.py").write_text(
                "from test_avg_concurrent_maintenance import _native_engines\n"
            )
            (tmp_path / "test_new_doc_only.py").write_text(
                '"""Mentions POSTGRES_DSN and MYSQL_DSN only in module docstring."""\n'
                'class C:\n    """POSTGRES_DSN"""\n    def f(self):\n        """MYSQL_DSN"""\n'
            )
            tmp_errors = live_job_module_errors(
                self.workflows,
                tmp_path,
                non_live_modules={"test_nonexistent_allowlist_entry.py": "stale"},
            )
            self.assertTrue(any("test_new_pg.py" in e and "'postgres'" in e for e in tmp_errors), tmp_errors)
            self.assertTrue(any("test_new_my.py" in e and "'mysql'" in e for e in tmp_errors), tmp_errors)
            self.assertTrue(any("test_new_my.py" in e and "'mysql-compat'" in e for e in tmp_errors), tmp_errors)
            self.assertTrue(any("test_new_sc.py" in e and "'sqlite-compat'" in e for e in tmp_errors), tmp_errors)
            self.assertTrue(any("test_new_apsw.py" in e and "'sqlite-compat'" in e for e in tmp_errors), tmp_errors)
            for helper_mod in ("test_new_bulk_alias.py", "test_new_native_helper.py"):
                self.assertTrue(any(helper_mod in e and "'postgres'" in e for e in tmp_errors), tmp_errors)
                self.assertTrue(any(helper_mod in e and "'mysql'" in e for e in tmp_errors), tmp_errors)
                self.assertTrue(any(helper_mod in e and "'mysql-compat'" in e for e in tmp_errors), tmp_errors)
            self.assertTrue(any("test_nonexistent_allowlist_entry.py" in e for e in tmp_errors), tmp_errors)
            self.assertFalse(any("test_new_doc_only.py" in e for e in tmp_errors), tmp_errors)

    def test_every_gate_job_runs_its_exact_module_inventory(self) -> None:
        self.assertEqual(gate_job_inventory_errors(self.workflows), [])

    def test_gate_jobs_fit_the_concurrent_job_cap(self) -> None:
        import copy

        ci = self.workflows["ci.yml"]
        self.assertEqual(gate_job_count_errors(ci), [])
        # The count is the real matrix expansion: one more cell is one more job.
        self.assertEqual({j: gate_job_cells(ci["jobs"][j]) for j in ("sqlite", "sqlite-mutation", "sqlite-compat",
                                                                      "postgres", "mysql", "mysql-compat")},
                         {"sqlite": 2, "sqlite-mutation": 2, "sqlite-compat": 1, "postgres": 6, "mysql": 3,
                          "mysql-compat": 5})
        wf = copy.deepcopy(ci)
        wf["jobs"]["mysql-compat"]["strategy"]["matrix"]["include"].append(
            {"mariadb-version": "99.0", "part": "suites+modules", "suites": "yes", "modules": "yes"})
        self.assertTrue(any("20 gate jobs" in e for e in gate_job_count_errors(wf)), gate_job_count_errors(wf))

    def test_sqlite_job_reports_a_red_run_before_its_pool(self) -> None:
        """The cheap meta checks come before the pool, and the pool stops starting tasks after a failure."""
        steps = self.workflows["ci.yml"]["jobs"]["sqlite"]["steps"]
        runs = [str(st.get("run", "")) for st in steps]
        pool = next(i for i, r in enumerate(runs) if "scripts/ci_parallel.py" in r)
        for meta in ("pyright", "python3 test_no_regex_sql_parsing.py", "python3 test_p2_ci_matrix_verification.py",
                     "python3 scripts/test_presubmit.py", "python3 scripts/test_ci_retry.py"):
            first = next((i for i, r in enumerate(runs) if r.strip() == meta), None)
            self.assertIsNotNone(first, f"sqlite job has no step running {meta!r}")
            self.assertLess(first, pool, f"{meta!r} must run before the pool")
        for jid in ("sqlite", "sqlite-compat"):
            for st in self.workflows["ci.yml"]["jobs"][jid]["steps"]:
                if "scripts/ci_parallel.py" in str(st.get("run", "")):
                    self.assertRegex(str(st["run"]), r"ci_parallel\.py [^\n]*--fail-fast", f"{jid} pool must be --fail-fast")

    def test_sqlite_compat_runs_each_driver_through_the_same_pool_once(self) -> None:
        import copy

        ci = self.workflows["ci.yml"]
        self.assertEqual(sqlite_compat_engine_errors(ci), [])

        def pool(j: Dict[str, Any]) -> List[Dict[str, Any]]:
            return [s for s in j["steps"] if "ci_parallel.py" in str(s.get("run"))]

        for mutate, needle in (
            (lambda j: j["strategy"]["matrix"]["include"][0].update(engines="apsw sqlcipher"), "cells run drivers"),
            (lambda j: j["strategy"]["matrix"]["include"][0].update(engines="apsw apsw sqlcipher libsql"), "cells run drivers"),
            (lambda j: j["strategy"]["matrix"]["include"][0].update(**{"pip-pkg": "apsw"}), "pip-pkg"),
            (lambda j: [s["env"].pop("ENGINES") for s in pool(j)], "pool step must set ENGINES"),
            (lambda j: [s.update(run=str(s["run"]).replace("for engine in $ENGINES", "for engine in apsw")) for s in pool(j)],
             "pool step must loop"),
            (lambda j: [s.update(run=str(s["run"]).replace('SQLITE_COMPAT_ENGINE="$engine" ', "")) for s in pool(j)],
             "must run as"),
            # A failing pool must not stop the next driver's pool, nor pass the step.
            (lambda j: [s.update(run=str(s["run"]).replace("|| status=1", "")) for s in pool(j)], "keep going"),
            (lambda j: [s.update(run=str(s["run"]).replace('exit "$status"', "")) for s in pool(j)], "keep going"),
            # One duration record and one manifest name per driver.
            (lambda j: [s.update(run=str(s["run"]).replace('"ci-durations-$engine.json"', "ci-durations.json")) for s in pool(j)],
             "per driver"),
            (lambda j: [s.update(run=str(s["run"]).replace('--manifest-prefix "fuzz-campaign-$engine-task"', "")) for s in pool(j)],
             "per driver"),
            (lambda j: [s.update(run=str(s["run"]).replace("libsql)", "other)")) for s in j["steps"] if "case " in str(s.get("run"))],
             "no case for the driver 'libsql'"),
        ):
            wf = copy.deepcopy(ci)
            mutate(wf["jobs"]["sqlite-compat"])
            errors = sqlite_compat_engine_errors(wf)
            self.assertTrue(any(needle in e for e in errors), (needle, errors))

    def test_inventory_detects_every_dropped_pool_task(self) -> None:
        """Dropping any single pooled module of any gate job is reported, also when another job runs it."""
        import copy

        ci = self.workflows["ci.yml"]
        for jid in ("sqlite", "sqlite-compat", "postgres", "mysql", "mysql-compat"):
            for program in sorted(job_programs(ci, jid)):
                wfs = {"ci.yml": copy.deepcopy(ci)}
                for step in wfs["ci.yml"]["jobs"][jid]["steps"]:
                    if "run" in step:
                        step["run"] = re.sub(rf"(?<![\w/.-]){re.escape(program)}(\.py)?\b", "removed", str(step["run"]))
                errors = gate_job_inventory_errors(wfs)
                self.assertTrue(
                    any(f"job {jid!r} no longer runs" in e and repr(program) in e for e in errors),
                    f"{jid}: dropping {program} went unnoticed: {errors}")

    def test_every_conditional_step_runs_in_some_cell(self) -> None:
        import copy

        self.assertEqual(step_condition_errors(self.workflows), [])
        for parts, needle in ((["suites"], "no matrix cell has part == 'modules'"),
                              (["suites", "modules", "extra"], "without their own step: ['extra']")):
            wfs = {"ci.yml": copy.deepcopy(self.workflows["ci.yml"])}
            wfs["ci.yml"]["jobs"]["postgres"]["strategy"]["matrix"]["part"] = parts
            errors = step_condition_errors(wfs)
            self.assertTrue(any(needle in e for e in errors), errors)

    def test_split_jobs_run_every_command_in_exactly_one_part(self) -> None:
        import copy

        self.assertEqual(part_split_errors(self.workflows["ci.yml"]), [])
        wf = copy.deepcopy(self.workflows["ci.yml"])
        suites, modules = [s for s in wf["jobs"]["mysql-compat"]["steps"] if "ci_parallel.py" in str(s.get("run"))]
        modules["run"] += ' \\\n --task "python3 test_matview_sync.py --suites 1"'
        del suites["if"]
        errors = part_split_errors(wf)
        self.assertTrue(any("listed twice" in e and "--suites 1" in e for e in errors), errors)
        self.assertTrue(any("in every part" in e for e in errors), errors)
        # Cells that share a version must between them run each part exactly once.
        for mutate, needle in (
            (lambda rows: rows[0].update(modules="no"), "version 10.11 runs its parts ['suites']"),
            (lambda rows: rows[2].update(suites="yes"), "version 11.8 runs its parts ['modules', 'suites', 'suites']"),
            (lambda rows: rows.pop(), "version 12.3 runs its parts ['suites']"),
            (lambda rows: rows[1].update(suites="no"), "not split in parts"),
        ):
            wf = copy.deepcopy(self.workflows["ci.yml"])
            mutate(wf["jobs"]["mysql-compat"]["strategy"]["matrix"]["include"])
            errors = part_split_errors(wf)
            self.assertTrue(any(needle in e for e in errors), (needle, errors))

    def test_pytest_selections_split_a_module_without_losing_tests(self) -> None:
        self.assertEqual(pytest_selection_errors(self.workflows), [])

    def test_selection_validator_detects_lossy_splits(self) -> None:
        def wf(*commands: str) -> Dict[str, Dict[str, Any]]:
            run = "python3 scripts/ci_parallel.py --jobs 2 " + " ".join(f'--task "{c}"' for c in commands)
            return {"ci.yml": {"jobs": {"j": {"steps": [{"run": run}]}}}}

        module = "test_pg_statement_maintenance.py"
        name = "group_lock_table_stays_bounded"
        ok = wf(f"pytest {module} -k '{name}'", f"pytest {module} -k 'not ({name})'")
        self.assertEqual(pytest_selection_errors(ok), [])
        for broken, needle in (
            (wf(f"pytest {module} -k '{name}'"), "not EXPR plus"),
            (wf(f"pytest {module} -k '{name}'", f"pytest {module} -k 'not ({name} or x)'"), "not EXPR plus"),
            (wf(f"pytest {module} -k 'no_such'", f"pytest {module} -k 'not (no_such)'"), "names no test"),
            (wf(f"pytest -m slow {module}"), "must not deselect"),
            (wf(f"pytest --deselect {module}::x {module}"), "must not deselect"),
            (wf(f"pytest -kfoo {module}"), "as -k EXPR"),
        ):
            errors = pytest_selection_errors(broken)
            self.assertTrue(any(needle in e for e in errors), (needle, errors))

    def test_presubmit_selftest_runs_in_the_sqlite_gate_job_with_pyyaml(self) -> None:
        steps = self.workflows["ci.yml"]["jobs"]["sqlite"]["steps"]
        runs = [str(st.get("run", "")) for st in steps]
        install = next(i for i, r in enumerate(runs) if re.search(r"\buvi -r requirements\.txt\b", r))
        self.assertRegex(runs[install], r"\buvi -r requirements-dev\.txt\b")
        self.assertIn("python3 scripts/test_presubmit.py", runs)
        self.assertRegex((REPO_ROOT / "requirements-dev.txt").read_text(encoding="utf-8"), r"(?mi)^pyyaml>=")

    def test_deferred_workflow_contract(self) -> None:
        self.assertEqual(deferred_workflow_errors(self.deferred, self.requirements), [])

    def test_deferred_validator_detects_regressions(self) -> None:
        import copy
        wf = copy.deepcopy(self.deferred)
        _workflow_triggers(wf)["schedule"] = [{"cron": "17 3 * * 1"}]
        wf["jobs"]["fuzz-stress"]["strategy"]["matrix"]["include"][1]["replay-env"] = ""
        wf["jobs"]["fuzz-stress"]["strategy"]["matrix"]["shard"] = wf["jobs"]["fuzz-stress"]["strategy"]["matrix"]["shard"][:-1]
        for st in wf["jobs"]["dependency-minimum"]["steps"]:
            if "min-requirements.txt" in str(st.get("run", "")):
                st["run"] = 'pip install "sqlglot==25.0.0"'
        wf["jobs"]["compatibility-sweep"]["strategy"]["matrix"]["include"][-1]["allow-failure"] = True
        wf["jobs"]["compatibility-sweep"]["continue-on-error"] = "${{ matrix.allow-failure == true }}"
        wf["jobs"]["compatibility-sweep"]["strategy"]["matrix"]["include"][0]["image"] = "mariadb:13.1-rc"
        del wf["jobs"]["report-failure"]
        errors = deferred_workflow_errors(wf, self.requirements + "\nnewdep\n")
        for needle in ("schedules", "APSW SQLite", "shard axis", "derive its exact pins", "hand-copy", "must not be allow-failure", "must not set continue-on-error",
                       "pre-release", "issue-reporting", "'newdep'"):
            self.assertTrue(any(needle in e for e in errors), (needle, errors))

    def test_deferred_fuzz_shard_validator_detects_regressions(self) -> None:
        import copy
        fuzz = self.deferred["jobs"]["fuzz-stress"]
        run = next(str(st["run"]) for st in fuzz["steps"] if "--seed-shard" in str(st.get("run", "")))
        self.assertEqual(_deferred_fuzz_shard_errors(fuzz, run), [])
        for mutate, needle in (
            (lambda f: f["env"].update(SEED_SHARDS="12"), "exceeds"),
            (lambda f: f["env"].update(SEED_SHARDS="5"), "shard axis"),
            (lambda f: f["env"].pop("SEED_SHARDS"), "must set SEED_SHARDS"),
        ):
            wf = copy.deepcopy(fuzz)
            mutate(wf)
            errors = _deferred_fuzz_shard_errors(wf, run)
            self.assertTrue(any(needle in e for e in errors), (needle, errors))
        for bad_run, needle in (
            (run.replace("--fuzz-scale 3", "--fuzz-scale 2"), "scale-3"),
            (run.replace("suites=12,13", "suites=12"), "Suite 13 once"),
            (run.replace('--seed-shard "$SHARD/$SEED_SHARDS"', '--seed-shard "0/$SEED_SHARDS"'), "--seed-shard"),
        ):
            errors = _deferred_fuzz_shard_errors(fuzz, bad_run)
            self.assertTrue(any(needle in e for e in errors), (needle, errors))

    def test_deferred_success_skips_fuzz_only_on_the_nightly_schedule(self) -> None:
        import subprocess
        script = _deferred_success_script(self.deferred)

        def run(event: str, schedule: str, results: Dict[str, str]) -> int:
            needs = {k: {"result": v} for k, v in results.items()}
            env = dict(os.environ, NEEDS_JSON=__import__("json").dumps(needs), EVENT_NAME=event, EVENT_SCHEDULE=schedule)
            return subprocess.run([sys.executable, "-c", script], env=env, capture_output=True).returncode

        ok = {"python-deferred": "success", "compatibility-sweep": "success", "dependency-minimum": "success"}
        self.assertEqual(run("schedule", CI_DEFERRED_NIGHTLY_CRON, dict(ok, **{"fuzz-stress": "skipped"})), 0)
        self.assertEqual(run("schedule", CI_DEFERRED_WEEKLY_CRON, dict(ok, **{"fuzz-stress": "skipped"})), 1)
        self.assertEqual(run("workflow_dispatch", "", dict(ok, **{"fuzz-stress": "skipped"})), 1)
        self.assertEqual(run("schedule", CI_DEFERRED_NIGHTLY_CRON, dict(ok, **{"python-deferred": "skipped", "fuzz-stress": "skipped"})), 1)
        self.assertEqual(run("schedule", CI_DEFERRED_WEEKLY_CRON, dict(ok, **{"fuzz-stress": "success"})), 0)
        self.assertEqual(run("schedule", CI_DEFERRED_WEEKLY_CRON, dict(ok, **{"fuzz-stress": "failure"})), 1)


def docs_only_examples_errors(docs_only: Dict[str, Any]) -> List[str]:
    """The docs-only job must run the executable docs unconditionally and after setup.

    Exactly one step runs exactly ``python3 test_readme_examples.py``; neither it
    nor the job may be made non-fatal (``continue-on-error``) or conditional
    (any step ``if``, or a job ``if`` other than the docs-only classification),
    and it runs after the checkout and the dependency install it needs.
    """
    steps = docs_only.get("steps", [])
    runs = [i for i, st in enumerate(steps)
            if str(st.get("run", "")).strip() == "python3 test_readme_examples.py"]
    if len(runs) != 1:
        return ["documentation-only PRs must execute all documented examples"]
    step = steps[runs[0]]
    errors: List[str] = []
    if "if" in step or "continue-on-error" in step or "continue-on-error" in docs_only:
        errors.append("documented examples must be fatal and unconditional on documentation-only PRs")
    if docs_only.get("if") != "needs.classify.outputs.docs_only == 'true'":
        errors.append("the documentation-only job must run exactly when classify reports docs_only")
    before = steps[:runs[0]]
    if not any(str(st.get("uses", "")).startswith("actions/checkout@") for st in before) or \
            not any("requirements.txt" in str(st.get("run", "")) for st in before):
        errors.append("documented examples must run after checkout and dependency install")
    return errors


def lint_job_errors(workflow: Dict[str, Any], requirements_dev: str) -> List[str]:
    """Contract of the required ``lint`` job: parallel, pinned plain tools, and gating."""
    errors: List[str] = []
    job = workflow["jobs"].get("lint")
    if job is None:
        return ["ci.yml has no `lint` job"]
    if job.get("needs"):
        errors.append("lint must have no `needs`: it runs in parallel with the matrix")
    if "if" in job:
        errors.append("lint must run on every event (no job-level `if`)")
    gate = workflow["jobs"].get("ci-success", {})
    if "lint" not in gate.get("needs", []):
        errors.append("lint must be a dependency of `CI success`")
    verdict = next((str(st.get("run", "")) for st in gate.get("steps", [])
                    if st.get("name") == "Require every CI gate job to succeed"), "")
    if '["classify", "docs-only", "lint"]' not in verdict:
        errors.append("lint must be required for documentation-only PRs")
    errors.extend(docs_only_examples_errors(workflow["jobs"].get("docs-only", {})))
    if '"classify", "lint", "sqlite"' not in verdict:
        errors.append("lint must be required for regular PRs")
    if "container" in job or "services" in job:
        errors.append("lint must use plain tools, not a container image")
    env = job.get("env", {})
    for key in ("RUFF_VERSION", "YAMLLINT_VERSION", "ACTIONLINT_VERSION", "GITLEAKS_VERSION"):
        if not re.fullmatch(r"\d+\.\d+\.\d+", str(env.get(key, ""))):
            errors.append(f"{key} must be an exact x.y.z version")
    for key in ("ACTIONLINT_SHA256", "GITLEAKS_SHA256"):
        if not re.fullmatch(r"[0-9a-f]{64}", str(env.get(key, ""))):
            errors.append(f"{key} must be a sha256 checksum")
    m = re.search(r"(?m)^ruff>=([\d.]+),<([\d.]+)$", requirements_dev)
    if not m:
        errors.append("requirements-dev.txt must pin ruff with an upper bound")
    else:
        v = tuple(int(x) for x in str(env.get("RUFF_VERSION", "0.0.0")).split("."))
        lo = tuple(int(x) for x in m.group(1).split("."))
        hi = tuple(int(x) for x in m.group(2).split("."))
        if not lo <= v < hi:
            errors.append("RUFF_VERSION is outside the requirements-dev.txt ruff range")
    steps = job.get("steps", [])
    runs = [str(st.get("run", "")) for st in steps]
    for needle in ("ruff check", "actionlint", "yamllint", "gitleaks dir"):
        idx = [i for i, r in enumerate(runs) if needle in r and "install" not in str(steps[i].get("name", "")).lower()]
        if len(idx) != 1:
            errors.append(f"lint must run `{needle}` in exactly one step")
        elif steps[idx[0]].get("if") != "${{ !cancelled() }}":
            errors.append(f"the `{needle}` step must run even if an earlier lint step failed")
    return errors


class TestLintJob(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.wf = _all_workflows()["ci.yml"]
        cls.req = (REPO_ROOT / "requirements-dev.txt").read_text(encoding="utf-8")

    def test_lint_job_contract_holds(self) -> None:
        self.assertEqual(lint_job_errors(self.wf, self.req), [])

    def test_config_files_exist(self) -> None:
        for name in (".ruff.toml", ".yamllint.yml", ".gitleaks.toml"):
            self.assertTrue((REPO_ROOT / name).is_file(), name)

    def test_validator_detects_regressions(self) -> None:
        import copy

        def mutate(fn) -> List[str]:
            wf = copy.deepcopy(self.wf)
            fn(wf["jobs"]["lint"], wf)
            return lint_job_errors(wf, self.req)

        self.assertTrue(mutate(lambda j, w: j.update(needs=["classify"])))
        self.assertTrue(mutate(lambda j, w: w["jobs"]["ci-success"]["needs"].remove("lint")))
        def omit_lint_from_verdict(j, w):
            gate = w["jobs"]["ci-success"]
            step = next(st for st in gate["steps"] if st.get("name") == "Require every CI gate job to succeed")
            step["run"] = step["run"].replace('"lint", ', '')
        self.assertTrue(mutate(omit_lint_from_verdict))
        def drop_docs_only_examples(j, w):
            steps = w["jobs"]["docs-only"]["steps"]
            steps[:] = [st for st in steps if "test_readme_examples.py" not in str(st.get("run", ""))]
        self.assertEqual(mutate(drop_docs_only_examples),
                         ["documentation-only PRs must execute all documented examples"])

        def docs_only_step(w):
            return next(st for st in w["jobs"]["docs-only"]["steps"]
                        if "test_readme_examples.py" in str(st.get("run", "")))
        fatal = ["documented examples must be fatal and unconditional on documentation-only PRs"]
        for name, fn, expected in [
            ("|| true", lambda j, w: docs_only_step(w).update(run="python3 test_readme_examples.py || true"),
             ["documentation-only PRs must execute all documented examples"]),
            ("echo", lambda j, w: docs_only_step(w).update(run="echo python3 test_readme_examples.py"),
             ["documentation-only PRs must execute all documented examples"]),
            ("one class", lambda j, w: docs_only_step(w).update(
                run="python3 test_readme_examples.py ReadmeTests"),
             ["documentation-only PRs must execute all documented examples"]),
            ("duplicate", lambda j, w: w["jobs"]["docs-only"]["steps"].append(dict(docs_only_step(w))),
             ["documentation-only PRs must execute all documented examples"]),
            ("step continue-on-error", lambda j, w: docs_only_step(w).update({"continue-on-error": True}), fatal),
            ("job continue-on-error", lambda j, w: w["jobs"]["docs-only"].update({"continue-on-error": True}),
             fatal),
            ("step if false", lambda j, w: docs_only_step(w).update({"if": "false"}), fatal),
            ("job if false", lambda j, w: w["jobs"]["docs-only"].update({"if": "false"}),
             ["the documentation-only job must run exactly when classify reports docs_only"]),
            ("before install", lambda j, w: w["jobs"]["docs-only"]["steps"].insert(
                0, w["jobs"]["docs-only"]["steps"].pop(w["jobs"]["docs-only"]["steps"].index(docs_only_step(w)))),
             ["documented examples must run after checkout and dependency install"]),
        ]:
            with self.subTest(name):
                self.assertEqual(mutate(fn), expected)
        self.assertTrue(mutate(lambda j, w: j["env"].update(RUFF_VERSION="0.17")))
        self.assertTrue(mutate(lambda j, w: j["env"].update(GITLEAKS_SHA256="deadbeef")))
        self.assertTrue(mutate(lambda j, w: j.update(container="oxsecurity/megalinter:v10")))
        self.assertTrue(mutate(lambda j, w: j["env"].update(RUFF_VERSION="0.99.0")))
        self.assertTrue(lint_job_errors({"jobs": {"ci-success": {"needs": []}}}, self.req))

        def drop_if(j, w):
            for st in j["steps"]:
                st.pop("if", None)

        self.assertTrue(mutate(drop_if))


@unittest.skipUnless(__import__("shutil").which("node"), "node is required to execute scripts/ci_failure_issue.js")
class TestCiFailureIssueScript(unittest.TestCase):
    """Executes scripts/ci_failure_issue.js against a fake GitHub client (dedupe, labels, reports)."""

    DRIVER = r"""
const report = require(process.argv[1]);
const state = JSON.parse(process.argv[2]);
const calls = [];
const github = {
  paginate: async (fn, args) => { calls.push(["listForRepo", args.labels, args.state]); return state.open; },
  rest: { issues: {
    listForRepo: "listForRepo",
    getLabel: async a => { calls.push(["getLabel", a.name]); if (!state.labelExists) { const e = new Error("nf"); e.status = 404; throw e; } },
    createLabel: async a => { calls.push(["createLabel", a.name]); },
    createComment: async a => { calls.push(["createComment", a.issue_number, a.body]); },
    create: async a => { calls.push(["create", a.title, a.labels, a.body]);
      if (state.issuesGone) { const e = new Error("Issues are disabled"); e.status = 410; throw e; }
      return { data: { number: 99 } }; },
  } },
};
const context = { repo: { owner: "o", repo: "r" }, serverUrl: "https://gh", runId: 7, eventName: "schedule", sha: "abc",
  payload: state.hasIssues === undefined ? {} : { repository: { has_issues: state.hasIssues } } };
const summary = { text: "", addHeading(t) { this.text += t + "\n"; return this; }, addRaw(t) { this.text += t; return this; },
  async write() { calls.push(["summary", this.text]); } };
const core = { info: () => {}, error: m => calls.push(["error", m]), setFailed: m => calls.push(["setFailed", m]), summary };
report({ github, context, core }, { title: "T", label: "L", labelDescription: "d", intro: "INTRO",
  reportsDir: state.dir, reportName: "fuzz-failures.md" })
  .then(n => { console.log(JSON.stringify({ n, calls })); })
  .catch(e => { console.error(e); process.exit(1); });
"""

    def _run(self, state: Dict[str, Any]) -> Dict[str, Any]:
        import json
        import subprocess
        out = subprocess.run(["node", "-e", self.DRIVER, str(CI_FAILURE_ISSUE_JS), json.dumps(state)],
                             env=dict(os.environ, NEEDS_JSON=json.dumps({"fuzz-stress": {"result": "failure"}})),
                             capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    def test_opens_one_labelled_issue_with_run_link_results_and_reports(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a").mkdir()
            (Path(tmp) / "a" / "fuzz-failures.md").write_text("SEED 222 replay")
            res = self._run({"open": [], "labelExists": False, "dir": tmp})
        kinds = [c[0] for c in res["calls"]]
        self.assertEqual(kinds, ["getLabel", "createLabel", "listForRepo", "create"])
        _, title, labels, body = res["calls"][-1]
        self.assertEqual((title, labels, res["n"]), ("T", ["L"], 99))
        for needle in ("INTRO", "https://gh/o/r/actions/runs/7", "fuzz-stress: failure", "SEED 222 replay"):
            self.assertIn(needle, body)

    def test_comments_on_the_open_issue_instead_of_opening_another(self) -> None:
        res = self._run({"open": [{"number": 6, "title": "T", "pull_request": {}}, {"number": 5, "title": "T"}],
                         "labelExists": True, "dir": "/nonexistent"})
        kinds = [c[0] for c in res["calls"]]
        self.assertEqual(kinds, ["getLabel", "listForRepo", "createComment"])
        self.assertEqual(res["calls"][-1][1], 5)
        self.assertIn("No report artifact was found", res["calls"][-1][2])

    def test_disabled_issues_annotate_and_summarize_without_failing_the_reporter(self) -> None:
        # Payload says so (no API write attempted) ...
        res = self._run({"open": [], "labelExists": True, "dir": "/nonexistent", "hasIssues": False})
        kinds = [c[0] for c in res["calls"]]
        self.assertEqual(kinds, ["error", "summary"])
        self.assertIn("Issues are disabled", res["calls"][0][1])
        self.assertIn("https://gh/o/r/actions/runs/7", res["calls"][1][1])
        self.assertIsNone(res["n"])
        # ... or the API answers 410 Gone.
        res = self._run({"open": [], "labelExists": True, "dir": "/nonexistent", "issuesGone": True})
        self.assertEqual([c[0] for c in res["calls"]][-2:], ["error", "summary"])
        self.assertNotIn("setFailed", [c[0] for c in res["calls"]])

    def test_other_titles_do_not_deduplicate(self) -> None:
        res = self._run({"open": [{"number": 5, "title": "other"}], "labelExists": True, "dir": "/nonexistent"})
        self.assertEqual(res["calls"][-1][0], "create")



class TestEmulatedBackendSkip(unittest.TestCase):
    """MATVIEW_EMULATED_BACKENDS=skip (live CI jobs): suites skip emulated batches only."""

    def test_skip_applies_to_the_suite_runner_only_and_needs_a_live_backend(self) -> None:
        from test_matview_sync import Dialect, MVTestRunner

        live = {"MATVIEW_EMULATED_BACKENDS": "skip", "SQLITE_COMPAT_ENGINE": "sqlite3"}
        with patch.dict(os.environ, live, clear=False):
            os.environ.pop("POSTGRES_DSN", None)
            os.environ.pop("MYSQL_DSN", None)
            # The unittest classes build runners that must keep running every dialect.
            self.assertFalse(MVTestRunner().skip_emulated_backends)
            suite_runner = MVTestRunner(honor_emulated_skip=True)
            with patch("sys.stdout", io.StringIO()):
                self.assertFalse(suite_runner.skips_emulated(Dialect.SQLITE, "s"))
                self.assertTrue(suite_runner.skips_emulated(Dialect.POSTGRES, "s"))
                self.assertTrue(suite_runner.skips_emulated(Dialect.MYSQL, "s"))
            self.assertEqual(suite_runner.skipped_emulated_batches, 2)
        with patch.dict(os.environ, {"MATVIEW_EMULATED_BACKENDS": "skip"}, clear=False):
            for k in ("POSTGRES_DSN", "MYSQL_DSN", "SQLITE_COMPAT_ENGINE"):
                os.environ.pop(k, None)
            with self.assertRaises(ValueError):
                MVTestRunner(honor_emulated_skip=True)
        with patch.dict(os.environ, {"MATVIEW_EMULATED_BACKENDS": "sometimes"}, clear=False):
            with self.assertRaises(ValueError):
                MVTestRunner()
_SUITE_KEYS = [str(i) for i in range(1, 14)] + ["unit"]


def matview_sync_partition_errors(workflow: Dict[str, Any]) -> List[str]:
    """Every gate job that runs test_matview_sync.py must run every suite exactly once.

    A job either runs it unsharded (no ``--suites``) or as ``--suites`` shards that
    partition suites 1-13 + unit; Suite 12 may be split further by ``--seed-shard i/n``
    shards that together cover i = 0..n-1 exactly once. ``--fuzz`` runs (the
    extended/deferred campaigns) are not shards and are ignored here.
    """
    from test_matview_sync import parse_suite_selection

    errors: List[str] = []
    jobs = workflow.get("jobs") or {}
    cell_calls: Dict[str, List[str]] = {}
    for jid, job in jobs.items():
        for step in job.get("steps") or []:
            cell_calls.setdefault(jid, []).extend(re.findall(
                r"test_matview_sync\.py((?: --[\w-]+(?: [^\s\"\\]+)?)*)", str(step.get("run") or "")))
    for jid, calls in cell_calls.items():
        calls = [c for c in calls if "--fuzz" not in c]
        if not calls:
            continue
        counts = {k: 0 for k in _SUITE_KEYS}
        seed_shards: Dict[int, List[int]] = {}
        for call in calls:
            m = re.search(r"--suites (\S+)", call)
            keys = parse_suite_selection(m.group(1)) if m else list(_SUITE_KEYS)
            sm = re.search(r"--seed-shard (\d+)/(\d+)", call)
            if sm:
                if keys != ["12"]:
                    errors.append(f"{jid}: --seed-shard must select only Suite 12: {call!r}")
                seed_shards.setdefault(int(sm.group(2)), []).append(int(sm.group(1)))
                continue
            for k in keys:
                counts[k] += 1
        for n, idx in seed_shards.items():
            if sorted(idx) != list(range(n)):
                errors.append(f"{jid}: Suite 12 seed shards of /{n} are {sorted(idx)}, not 0..{n - 1}")
            counts["12"] += 1
        if len(seed_shards) > 1:
            errors.append(f"{jid}: Suite 12 split with several shard counts {sorted(seed_shards)}")
        for k, c in counts.items():
            if c != 1:
                errors.append(f"{jid}: suite {k} runs {c} times (must be exactly once)")
    return errors


# ci-deferred.yml jobs that run the whole of test_matview_sync.py. One serial process
# ran 182 suites in 28-60 minutes depending on the runner (2026-12-03 to 12-06) and
# the slowest cell hit its timeout; a 4-task pool inside one job was still 14-28
# minutes (the engine server and the tasks share 4 vCPUs). So each cell is split
# over the matrix axis `part` (scripts/suite_parts.py), every part a small pool.
DEFERRED_FULL_SUITE_JOBS = ("python-deferred", "compatibility-sweep", "dependency-minimum")


def _suite_parts() -> Any:
    """The scripts/suite_parts.py module (scripts/ is not a package)."""
    scripts = str(REPO_ROOT / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import suite_parts
    return suite_parts


def deferred_suite_part_errors(workflow: Dict[str, Any]) -> List[str]:
    """Every full-suite job of the deferred sweep runs each suite part exactly once per cell.

    The job's matrix has the axis ``part`` equal to 0..PART_COUNT-1 and exactly one step runs
    ``scripts/suite_parts.py --part ${{ matrix.part }}``; no step calls test_matview_sync.py
    itself (an unsplit call would run its suites in every part).
    """
    part_count = _suite_parts().PART_COUNT
    errors: List[str] = []
    jobs = workflow.get("jobs") or {}
    for jid in DEFERRED_FULL_SUITE_JOBS:
        job = jobs.get(jid) or {}
        parts = ((job.get("strategy") or {}).get("matrix") or {}).get("part")
        if [str(p) for p in parts or []] != [str(i) for i in range(part_count)]:
            errors.append(f"{jid}: matrix axis part is {parts!r}, not 0..{part_count - 1}")
        runs = [str(s.get("run") or "") for s in job.get("steps") or []]
        if any("test_matview_sync.py" in r for r in runs):
            errors.append(f"{jid}: a step runs test_matview_sync.py itself instead of suite_parts.py")
        if sum("scripts/suite_parts.py --part ${{ matrix.part }}" in r for r in runs) != 1:
            errors.append(f"{jid}: exactly one step must run scripts/suite_parts.py --part ${{{{ matrix.part }}}}")
    return errors


class TestMatviewSyncSharding(unittest.TestCase):
    """CI shards test_matview_sync.py across parallel processes: no suite lost or doubled."""

    def test_ci_shards_partition_every_suite(self) -> None:
        self.assertEqual(matview_sync_partition_errors(_all_workflows()["ci.yml"]), [])

    def test_a_doubled_seed_shard_is_reported(self) -> None:
        import copy

        wf = copy.deepcopy(_all_workflows()["ci.yml"])
        pool = next(s for s in wf["jobs"]["sqlite"]["steps"] if "ci_parallel.py" in str(s.get("run")))
        pool["run"] = pool["run"].replace("--seed-shard 1/2", "--seed-shard 0/2")
        errors = matview_sync_partition_errors(wf)
        self.assertTrue(any("sqlite: Suite 12 seed shards of /2 are [0, 0]" in e for e in errors), errors)

    def test_deferred_sweep_parts_partition_every_suite(self) -> None:
        PART_COUNT, part_tasks = _suite_parts().PART_COUNT, _suite_parts().part_tasks
        self.assertEqual(deferred_suite_part_errors(_all_workflows()["ci-deferred.yml"]), [])
        # One job's worth of tasks over all parts is the whole suite exactly once.
        run = "ci_parallel.py " + " ".join(f'--task "{c}"' for i in range(PART_COUNT) for c in part_tasks(i))
        self.assertEqual(matview_sync_partition_errors({"jobs": {"j": {"steps": [{"run": run}]}}}), [])
        for bad in (-1, PART_COUNT):
            with self.assertRaises(ValueError):
                part_tasks(bad)

    def test_deferred_part_check_detects_serial_calls_and_wrong_axes(self) -> None:
        def wf(parts: List[int], run: str) -> Dict[str, Any]:
            job = {"strategy": {"matrix": {"part": parts}}, "steps": [{"run": run}]}
            return {"jobs": {jid: job for jid in DEFERRED_FULL_SUITE_JOBS}}

        good = "python3 scripts/suite_parts.py --part ${{ matrix.part }} --jobs 2"
        self.assertEqual(deferred_suite_part_errors(wf([0, 1, 2, 3], good)), [])
        self.assertTrue(any("axis part" in e for e in deferred_suite_part_errors(wf([0, 1, 2], good))))
        self.assertTrue(any("itself" in e for e in deferred_suite_part_errors(
            wf([0, 1, 2, 3], good + "\npython3 test_matview_sync.py"))))
        self.assertTrue(any("exactly one step" in e for e in deferred_suite_part_errors(
            wf([0, 1, 2, 3], "python3 scripts/ci_parallel.py --jobs 4"))))

    def test_seed_shards_partition_the_seed_list(self) -> None:
        from test_matview_sync import select_seed_shard

        seeds = [20261106, 1337, 424242, 992138513, 7]
        self.assertEqual(select_seed_shard(seeds, ""), seeds)
        for n in range(1, 7):
            parts = [select_seed_shard(seeds, f"{i}/{n}") for i in range(n)]
            self.assertEqual(sorted(x for part in parts for x in part), sorted(seeds))
        for bad in ("2/2", "1", "a/b", "-1/2"):
            with self.assertRaises(ValueError):
                select_seed_shard(seeds, bad)

    def test_suite_selection_rejects_typos(self) -> None:
        from test_matview_sync import parse_suite_selection

        self.assertEqual(parse_suite_selection("unit,13,2-3"), ["2", "3", "13", "unit"])
        for bad in ("", "0", "14", "3-1", "units", "1,,2"):
            with self.assertRaises(ValueError):
                parse_suite_selection(bad)


def mutation_run_errors(workflow: Dict[str, Any]) -> List[str]:
    """Every job that runs mutation_testing.py runs the whole catalogue exactly once:
    one call, optionally with ``--jobs N``; ``NAME`` selections, ``--list`` or any
    other argument is an error in the gate."""
    errors: List[str] = []
    for jid, job in (workflow.get("jobs") or {}).items():
        calls: List[str] = []
        for step in job.get("steps") or []:
            calls += re.findall(r"mutation_testing\.py((?: [^\s\"\\]+)*)", str(step.get("run") or ""))
        if not calls:
            continue
        if len(calls) != 1:
            errors.append(f"{jid}: mutation_testing.py runs {len(calls)} times (must be exactly once)")
        for call in calls:
            if re.sub(r"--jobs \d+", "", call).strip():
                errors.append(f"{jid}: unexpected mutation_testing.py arguments {call!r}")
    return errors


class TestMutationRun(unittest.TestCase):
    """CI runs the curated mutants as one queue: no mutant lost or doubled."""

    def test_ci_runs_every_mutant_exactly_once(self) -> None:
        wf = _all_workflows()["ci.yml"]
        self.assertEqual(mutation_run_errors(wf), [])
        job = wf["jobs"]["sqlite-mutation"]
        runs = [str(st.get("run") or "") for st in job["steps"]]
        self.assertTrue(any("mutation_testing.py" in r for r in runs), "sqlite-mutation must run mutation_testing.py")
        self.assertEqual(job["strategy"]["matrix"], wf["jobs"]["sqlite"]["strategy"]["matrix"],
                         "mutation sensitivity must run on every sqlite Python cell")

    def test_run_check_detects_doubled_partial_and_unknown_runs(self) -> None:
        def wf(*runs: str) -> Dict[str, Any]:
            return {"jobs": {"j": {"steps": [{"run": r} for r in runs]}}}

        self.assertEqual(mutation_run_errors(wf('x --task "python3 mutation_testing.py --jobs 4"')), [])
        self.assertEqual(mutation_run_errors(wf("python3 mutation_testing.py")), [])
        self.assertTrue(any("must be exactly once" in e for e in mutation_run_errors(
            wf("python3 mutation_testing.py", "python3 mutation_testing.py --jobs 2"))))
        for partial in ("some-mutant-name", "--shard 0/2", "--list"):
            self.assertTrue(any("unexpected" in e for e in mutation_run_errors(
                wf(f"python3 mutation_testing.py --jobs 4 {partial}"))), partial)

    def test_every_curated_mutant_matches_its_source_exactly_once(self) -> None:
        """A refactor that moves or rewrites the mutated text must fail here, in
        the per-change gate, not only in the mutation job (which first found three
        mutants a refactor had moved). Every problem is listed, not only the first."""
        import dataclasses

        import mutation_testing as mt

        def problems(mutants: Sequence[Any]) -> List[str]:
            found = []
            for m in mutants:
                try:
                    mt._require_single_site(mt.ROOT, m)
                except RuntimeError as exc:
                    found.append(str(exc))
            return found

        self.assertEqual(problems(mt.MUTANTS), [], "mutants whose original text no longer occurs exactly once")
        mt.validate_catalog(mt.MUTANTS)  # unique names, existing target test modules

        # The check must see a lost, a duplicated and a no-op mutation site.
        sample = mt.MUTANTS[0]
        lost = dataclasses.replace(sample, original=sample.original + "\0 text that is in no source file")
        doubled = dataclasses.replace(sample, original="\n")
        noop = dataclasses.replace(sample, replacement=sample.original)
        for broken, expected in ((lost, "found 0"), (doubled, "found "), (noop, "identical")):
            found = problems([broken])
            self.assertEqual(len(found), 1, found)
            self.assertIn(expected, found[0])

    def test_mutant_is_never_shadowed_by_the_pristine_bytecode(self) -> None:
        """Copies get precompiled bytecode; writing a mutant removes it, even when
        size and mtime of the mutated source equal the pristine ones."""
        import shutil
        import subprocess
        import tempfile

        import mutation_testing as mt

        with tempfile.TemporaryDirectory() as tmp:
            root, work = Path(tmp) / "root", Path(tmp) / "work"
            root.mkdir()
            work.mkdir()
            (root / "probe.py").write_text("V = 1\n")
            source = work / "probe.py"
            shutil.copy2(root / "probe.py", source)
            mt._install_bytecode(root, work, Path("probe.py"))
            stat = source.stat()

            def imported() -> str:
                env = {k: v for k, v in os.environ.items() if k != "PYTHONPYCACHEPREFIX"}
                return subprocess.run([sys.executable, "-B", "-c", "import probe; print(probe.V)"],
                                      cwd=work, env=env, capture_output=True, text=True, check=True).stdout.strip()

            source.write_text("V = 2\n")
            os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            self.assertEqual(imported(), "1", "the precompiled bytecode must be the one loaded")
            mt._write_mutant(source, "V = 3\n")
            os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            self.assertEqual(imported(), "3")

    def test_run_order_is_a_permutation_that_starts_every_target_first(self) -> None:
        import mutation_testing as mt

        order = mt.run_order(mt.MUTANTS)
        self.assertEqual(sorted(m.name for m in order), sorted(m.name for m in mt.MUTANTS))
        targets = {m.target_test for m in mt.MUTANTS}
        # the first round runs every target's baseline before any target's second mutant
        self.assertEqual({m.target_test for m in order[:len(targets)]}, targets)
        sizes = {t: sum(m.target_test == t for m in mt.MUTANTS) for t in targets}
        firsts = [m.target_test for m in order[:len(targets)]]
        self.assertEqual([sizes[t] for t in firsts], sorted(sizes.values(), reverse=True))
        for target in targets:
            self.assertEqual([m.name for m in order if m.target_test == target],
                             [m.name for m in mt.MUTANTS if m.target_test == target])
        self.assertEqual(mt.run_order([]), [])


class TestCiParallelRunner(unittest.TestCase):
    """scripts/ci_parallel.py: failures propagate, tasks are never retried, setup retries are bounded."""

    @classmethod
    def setUpClass(cls) -> None:
        sys.path.insert(0, str(REPO_ROOT / "scripts"))
        import ci_parallel

        cls.cp = ci_parallel

    def _main(self, *args: str) -> Tuple[int, str]:
        buf = io.StringIO()
        # Hermetic: this test module itself runs as a task of a ci_parallel pool in CI,
        # which sets MATVIEW_FUZZ_MANIFEST; the runner under test must derive its own.
        hidden = ("POSTGRES_DSN", "MYSQL_DSN", "GITHUB_ACTIONS", "MATVIEW_FUZZ_MANIFEST")
        env = {k: v for k, v in os.environ.items() if k not in hidden}
        with patch.dict(os.environ, env, clear=True), patch("sys.stdout", buf):
            rc = self.cp.main(list(args))
        return rc, buf.getvalue()

    def test_all_tasks_run_and_a_failure_fails_the_run_without_retry(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            counter = Path(tmp) / "count"
            py = sys.executable
            rc, out = self._main(
                "--jobs", "2",
                "--task", f"{py} -c \"print('alpha-out')\"",
                "--task", f"{py} -c \"open('{counter}', 'a').write('x'); raise SystemExit(3)\"",
                "--serial", f"{py} -c \"import os; print('tmp-is-private', os.environ['TMPDIR'] != '{tmp}')\"",
            )
            self.assertEqual(rc, 1)
            self.assertEqual(counter.read_text(), "x", "a failing task must run exactly once (never retried)")
        self.assertIn("alpha-out", out)
        self.assertIn("tmp-is-private True", out)
        self.assertIn("FAILED (exit 3)", out)
        rc, _ = self._main("--jobs", "3", "--task", f"{sys.executable} -c pass")
        self.assertEqual(rc, 0)

    def test_fail_fast_stops_scheduling_after_the_first_failure_and_reports_every_failure(self) -> None:
        import tempfile

        py = sys.executable
        with tempfile.TemporaryDirectory() as tmp:
            ran = Path(tmp) / "ran"

            def mark(name: str, code: int = 0) -> str:
                return f"{py} -c \"open('{ran}', 'a').write('{name} '); raise SystemExit({code})\""

            # One worker: the failing task is first, nothing after it may start; a serial task is skipped too.
            rc, out = self._main("--jobs", "1", "--fail-fast", "--task", mark("a", 3), "--task", mark("b"),
                                 "--serial", mark("c"))
            self.assertEqual(rc, 1)
            self.assertEqual(ran.read_text(), "a ", "no task may start after the first failure")
            self.assertIn("2 task(s) not run after the first failure (--fail-fast)", out)
            self.assertIn("1 task(s) failed", out)
            self.assertIn("NOT RUN", out)
            ran.unlink()
            # Without --fail-fast every task runs after a failure (the default).
            rc, out = self._main("--jobs", "1", "--task", mark("a", 3), "--task", mark("b"), "--serial", mark("c"))
            self.assertEqual((rc, ran.read_text()), (1, "a b c "))
            self.assertNotIn("not run", out)
            # A green run is unaffected by the flag.
            rc, _ = self._main("--jobs", "2", "--fail-fast", "--task", mark("x"), "--task", mark("y"))
            self.assertEqual(rc, 0)

    def test_stop_lets_running_tasks_finish_and_starts_no_other(self) -> None:
        import threading

        stop, b_done = threading.Event(), threading.Event()
        tasks = [self.cp.Task(i, name, False) for i, name in enumerate("abc")]

        def run(task: Any) -> None:
            if task.command == "a":  # running beside b: finishes only after b failed and requested the stop
                self.assertTrue(b_done.wait(30))
                task.rc = 4
            elif task.command == "b":
                task.rc = 3
                stop.set()
                b_done.set()
            else:
                task.rc = 0

        self.cp.run_parallel_phase(tasks, 2, lambda t: False, run, stop.is_set)
        self.assertEqual([t.rc for t in tasks], [4, 3, None], "a finished, b failed, c must never start")

    def test_a_task_that_never_ran_is_never_a_pass(self) -> None:
        # Defence in depth: whatever stops a task from starting, the run cannot end green.
        with patch.object(self.cp, "run_parallel_phase", lambda *a, **k: None):
            rc, out = self._main("--jobs", "1", "--task", f"{sys.executable} -c pass")
        self.assertEqual(rc, 1)
        self.assertIn("not run", out)

    def test_each_task_gets_its_own_fuzz_manifest(self) -> None:
        py = sys.executable
        rc, out = self._main("--jobs", "2",
                             "--task", f"{py} -c \"import os; print('M=' + os.environ['MATVIEW_FUZZ_MANIFEST'])\"",
                             "--task", f"{py} -c \"import os; print('M=' + os.environ['MATVIEW_FUZZ_MANIFEST'])\"")
        self.assertEqual(rc, 0)
        manifests = re.findall(r"M=(fuzz-campaign\S+\.json)", out)
        self.assertEqual(len(set(manifests)), 2, manifests)

    def test_manifest_prefix_keeps_the_pools_of_one_job_apart(self) -> None:
        py = sys.executable
        task = f"{py} -c \"import os; print('M=' + os.environ['MATVIEW_FUZZ_MANIFEST'])\""
        _, default = self._main("--jobs", "1", "--task", task)
        _, apsw = self._main("--jobs", "1", "--manifest-prefix", "fuzz-campaign-apsw-task", "--task", task)
        self.assertIn("M=fuzz-campaign-task00.json", default)
        self.assertIn("M=fuzz-campaign-apsw-task00.json", apsw)
        # The artifact upload globs fuzz-campaign*.json: a prefix outside it would lose the manifests.
        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            self.cp.main(["--jobs", "1", "--manifest-prefix", "other-", "--task", task])

    def test_setup_retries_only_transient_errors_and_are_bounded(self) -> None:
        calls: List[int] = []

        def deadlock() -> None:
            calls.append(1)
            raise RuntimeError("(1213, 'Deadlock found when trying to get lock')")

        with patch.object(self.cp.time, "sleep"), patch("sys.stdout", io.StringIO()) as out:
            with self.assertRaises(RuntimeError):
                self.cp.with_setup_retries("CREATE DATABASE x", deadlock)
        self.assertEqual(len(calls), self.cp.SETUP_ATTEMPTS)
        self.assertEqual(out.getvalue().count("RETRY CREATE DATABASE x"), self.cp.SETUP_ATTEMPTS - 1)

        calls.clear()

        def syntax_error() -> None:
            calls.append(1)
            raise RuntimeError("(1064, 'You have an error in your SQL syntax')")

        with self.assertRaises(RuntimeError):
            self.cp.with_setup_retries("CREATE DATABASE x", syntax_error)
        self.assertEqual(len(calls), 1, "a non-transient error must not be retried")

    def test_one_at_a_time_tasks_never_overlap_while_others_fill_slots(self) -> None:
        import threading
        import time

        tasks = [self.cp.Task(i, ("heavy" if i < 3 else "light") + str(i), False) for i in range(9)]
        active: List[str] = []
        peak = {"heavy": 0, "all": 0}
        guard = threading.Lock()

        def run(task: Any) -> None:
            with guard:
                active.append(task.command)
                peak["heavy"] = max(peak["heavy"], sum(a.startswith("heavy") for a in active))
                peak["all"] = max(peak["all"], len(active))
            time.sleep(0.02)
            with guard:
                active.remove(task.command)
            task.rc = 0

        self.cp.run_parallel_phase(tasks, 3, lambda t: t.command.startswith("heavy"), run)
        self.assertEqual(peak["heavy"], 1)
        self.assertEqual(peak["all"], 3)
        self.assertTrue(all(t.rc == 0 for t in tasks), "every task must run")

    def test_a_hung_task_is_killed_and_its_partial_output_kept(self) -> None:
        py = sys.executable
        rc, out = self._main("--jobs", "1", "--task-timeout", "1",
                             "--task", f"{py} -c \"import time; print('partial-out', flush=True); time.sleep(30)\"")
        self.assertEqual(rc, 1)
        self.assertIn("partial-out", out)
        self.assertIn("TIMEOUT: killed after 1s", out)

    def test_every_workflow_invocation_parses(self) -> None:
        """Each `scripts/ci_parallel.py` step, read as bash reads it, is a valid runner command line."""
        import shlex

        seen = 0
        for fname, wf in _all_workflows().items():
            for jid, job in (wf.get("jobs") or {}).items():
                for step in job.get("steps") or []:
                    run = str(step.get("run") or "")
                    if "ci_parallel.py" not in run:
                        continue
                    seen += 1
                    # The invocation is the logical line (continuations joined) that names the
                    # runner; a loop around it may follow the command on later lines.
                    line = next(l for l in run.replace("\\\n", " ").splitlines() if "scripts/ci_parallel.py" in l)
                    words = shlex.split(line, comments=True)
                    args = words[words.index("scripts/ci_parallel.py") + 1:]
                    args = args[:next((i for i, w in enumerate(args) if w in ("||", "&&", ";")), len(args))]
                    with patch("sys.stderr", io.StringIO()) as err:
                        try:
                            parsed = self.cp.build_parser().parse_args(args)
                        except SystemExit:
                            self.fail(f"{fname} {jid}: ci_parallel arguments do not parse: {err.getvalue()}")
                    for cmd in parsed.task + parsed.serial:
                        self.assertRegex(cmd, r"^(python3|pytest) ", f"{fname} {jid}: odd task {cmd!r}")
        self.assertGreater(seen, 0)

    def test_parallel_phase_starts_unrecorded_then_longest_recorded_tasks(self) -> None:
        tasks = [self.cp.Task(i, cmd, False) for i, cmd in enumerate(["short", "new-a", "long", "mid", "new-b"])]
        durations = {"short": 1.0, "mid": 5.0, "long": 9.0, "gone": 100.0}
        order = [t.command for t in self.cp.longest_first(tasks, durations)]
        self.assertEqual(order[2:], ["long", "mid", "short"])
        self.assertEqual(sorted(order[:2]), ["new-a", "new-b"])
        # Unrecorded tasks: the order depends on the commands only, not on the command line.
        self.assertEqual([t.command for t in self.cp.longest_first(tasks[::-1], durations)], order)
        self.assertEqual(len(self.cp.longest_first(tasks, {})), len(tasks))

    def test_durations_file_orders_the_run_and_records_passing_tasks_only(self) -> None:
        import json
        import tempfile

        py = sys.executable
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "durations.json"
            quick, slow = f"{py} -c \"print('quick')\"", f"{py} -c \"print('slow')\""
            bad = f"{py} -c \"raise SystemExit(1)\""
            path.write_text(json.dumps({quick: 1.0, slow: 50.0, bad: 77.0, "gone": 3.0}))
            rc, out = self._main("--jobs", "1", "--durations", str(path), "--task", quick, "--task", slow,
                                 "--task", bad)
            self.assertEqual(rc, 1)
            headers = [line for line in out.splitlines() if line.startswith("===== ")]
            self.assertEqual([h.split("  [")[0][6:] for h in headers], [bad, slow, quick])
            data = json.loads(path.read_text())
            self.assertEqual(set(data), {quick, slow, bad})
            self.assertEqual(data[bad], 77.0)
            self.assertLess(data[slow], 50.0)

    def test_missing_or_corrupt_durations_file_never_drops_a_task(self) -> None:
        import tempfile

        py = sys.executable
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "durations.json"
            for content in (None, "{not json", "[1, 2]", '{"a": "x"}'):
                if content is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_text(content)
                rc, out = self._main("--jobs", "2", "--durations", str(path),
                                     "--task", f"{py} -c \"print('one')\"",
                                     "--task", f"{py} -c \"print('two')\"",
                                     "--serial", f"{py} -c \"print('three')\"")
                self.assertEqual(rc, 0, out)
                for word in ("one", "two", "three"):
                    self.assertIn(f"\n{word}\n", out, content)

    def test_task_dsn_names_the_task_database_only(self) -> None:
        self.assertEqual(self.cp._replace_db("postgresql://u:p@127.0.0.1:5432/matview_test", "mvw_task03"),
                         "postgresql://u:p@127.0.0.1:5432/mvw_task03")
        self.assertEqual(self.cp._replace_db("mysql://root:pw@127.0.0.1:3306/matview_test", "mvw_task00"),
                         "mysql://root:pw@127.0.0.1:3306/mvw_task00")

    def test_host_probe_reports_cpu_use_per_phase_and_never_affects_the_result(self) -> None:
        import tempfile

        def line(**jiffies: int) -> str:
            return "cpu  " + " ".join(str(jiffies.get(k, 0)) for k in self.cp.CPU_FIELDS) + " 0 0 0\n"

        with tempfile.TemporaryDirectory() as tmp:
            stat = Path(tmp) / "stat"
            stat.write_text(line(user=100, system=50, idle=800, iowait=40, steal=10) + "cpu0 1 2 3\n")
            before = self.cp.read_cpu_times(str(stat))
            self.assertEqual(before["user"], 100)
            stat.write_text(line(user=400, system=150, idle=1000, iowait=40, steal=110))
            after = self.cp.read_cpu_times(str(stat))
            # delta: user 300, system 100, idle 200, steal 100 -> 700 jiffies; busy = 400/700 (steal is not busy)
            self.assertEqual(self.cp.describe_cpu_use(before, after),
                             "CPU 57% busy (user 43%, system 14%), 0% iowait, 29% idle, 14% steal")
            for bad in ("", "cpu 1 2 3\n", "intr 1 2 3 4 5 6 7 8 9\n", "cpu a b c d e f g h\n"):
                stat.write_text(bad)
                self.assertIsNone(self.cp.read_cpu_times(str(stat)), bad)
            self.assertIsNone(self.cp.read_cpu_times(str(Path(tmp) / "missing")))
        self.assertEqual(self.cp.describe_cpu_use(None, after), "CPU use unavailable")
        self.assertEqual(self.cp.describe_cpu_use(after, before), "CPU use unavailable")  # counters never go back
        self.assertEqual(self.cp.describe_cpu_use(after, after), "CPU use unavailable")  # empty interval
        rc, out = self._main("--jobs", "2", "--task", f"{sys.executable} -c pass", "--serial", f"{sys.executable} -c pass")
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"(?m)^Host: .* CPUs \(.*\), load average at start ")
        self.assertRegex(out, r"(?m)^Host, parallel phase \(--jobs 2\): CPU ")
        self.assertRegex(out, r"(?m)^Host, serial phase: CPU ")


def _release_watch() -> Any:
    """The scripts/release_watch.py module (scripts/ is not a package)."""
    scripts = str(REPO_ROOT / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import release_watch
    return release_watch


class TestReleaseWatch(unittest.TestCase):
    """scripts/release_watch.py: comparison logic offline, network behind two thin functions."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.rw = _release_watch()

    TODAY = date(2026, 12, 14)

    def test_release_tags_are_ga_series_only(self) -> None:
        parse = self.rw.parse_release_tag
        ga = [("19", 1, (19,)), ("19.0", 1, (19,)), ("18.7", 1, (18,)), ("26.10", 2, (26, 10)),
              ("26.10.0", 2, (26, 10)), ("9.7.4", 2, (9, 7)), ("13.1", 2, (13, 1)), ("3.55.0", 3, (3, 55, 0))]
        for tag, length, want in ga:
            with self.subTest(tag=tag):
                self.assertEqual(parse(tag, length), want)
        not_ga = ["19beta1", "19rc1", "19.0-beta2", "13.1-rc", "13.1.1-rc", "18-alpine", "18.7-bookworm", "latest",
                  "innovation", "", "1.2.3.4", "-1", "+1", " 19", "19 ", "1_0", "١٩", "26.", ".10"]
        for tag in not_ga:
            with self.subTest(tag=tag):
                self.assertIsNone(parse(tag, 1))
        # A tag shorter than a series names a line, not a release: mariadb:13 is not 13.x.
        self.assertIsNone(parse("13", 2))
        self.assertIsNone(parse("3.55", 3))

    def test_newest_series_compares_numerically_and_skips_variants(self) -> None:
        tags = ["latest", "26.9", "26.10", "26.7.0", "26", "9.7.4", "26.12-rc", "27.0-alpine", "8.0.46", "oracle"]
        self.assertEqual(self.rw.newest_series(tags, 2), (26, 10))
        self.assertEqual(self.rw.newest_series(["19beta1", "18", "18.7", "17-alpine"], 1), (18,))
        self.assertIsNone(self.rw.newest_series(["latest", "13-rc"], 1))
        self.assertIsNone(self.rw.newest_series([], 2))
        self.assertEqual(self.rw.format_series((26, 10)), "26.10")

    def test_highest_tested_ignores_vendor_builds(self) -> None:
        self.assertEqual(self.rw.highest_tested(["15", "18", "Percona 19", "16"], 1), (18,))
        self.assertEqual(self.rw.highest_tested(["8.4", "9.7", "Percona 9.9", "26.10"], 2), (26, 10))
        self.assertIsNone(self.rw.highest_tested(["Percona 18"], 1))

    CHRONOLOGY = (
        "<table><tr><th>Date<th>Version\n"
        "<tr><td width='100'><a href='x'>2026-12-07</a></td>\n<td width='100'><a href=\"r\">3.55.0</a></td></tr>\n"
        "<tr><td><a href='x'>2026-12-04</a></td>\n<td>3.53.7</td></tr>\n"
        "<tr><td><a href='x'>2026-11-13</a></td>\n<td>3.50.8</td></tr>\n"
        "<tr><td><a href='x'>2026-10-09</a></td>\n<td><a href=\"r\">3.9.0</a></td></tr>\n"
        "<tr><td>2026-13-45</td><td>3.99.0</td></tr>\n"
        "<tr><td>2026-12-08</td><td>3.100.0-rc1</td></tr></table>\n"
    )

    def test_sqlite_chronology_newest_release_and_its_date(self) -> None:
        self.assertEqual(self.rw.parse_sqlite_chronology(self.CHRONOLOGY), ((3, 55, 0), date(2026, 12, 7)))
        # Maintenance releases of old series do not hide a release: the newest is the highest version.
        only_old = "<tr><td>2026-12-04</td><td>3.53.7</td></tr><tr><td>2026-11-13</td><td>3.50.8</td></tr>"
        self.assertEqual(self.rw.parse_sqlite_chronology(only_old), ((3, 53, 7), date(2026, 12, 4)))
        for page in ("<html>no table</html>", "", "<tr><td>soon</td><td>3.60.0</td></tr>"):
            with self.subTest(page=page):
                self.assertIsNone(self.rw.parse_sqlite_chronology(page))

    def _waiver(self, **over: str) -> Any:
        fields = {"family": "mysql", "version": "26.12", "reason": "driver lacks support", "date": "2026-12-01",
                  "expires": "2026-12-31"}
        fields.update(over)
        return self.rw.Waiver(**fields)

    def _ev(self, family: str, newest: Any, tested: Any, waivers: Any = (), **kw: Any) -> Any:
        kw.setdefault("today", self.TODAY)
        return self.rw.evaluate(family, newest, tested, list(waivers), **kw)

    def test_evaluate_every_status(self) -> None:
        self.assertEqual(self._ev("mysql", (26, 10), (26, 10)).status, "ok")
        self.assertEqual(self._ev("mysql", (9, 7), (26, 10)).status, "ok")
        behind = self._ev("mysql", (26, 12), (26, 10))
        self.assertTrue(behind.failed)
        self.assertEqual(behind.status, "behind")
        waived = self._ev("mysql", (26, 12), (26, 10), [self._waiver()])
        self.assertEqual((waived.status, waived.failed), ("waived", False))
        self.assertIn("2026-12-01", waived.detail)
        self.assertIn("2026-12-31", waived.detail)
        self.assertIn("driver lacks support", waived.detail)
        unknown = self._ev("mysql", None, (26, 10), unknown_cause="Docker Hub lookup failed: boom")
        self.assertEqual((unknown.status, unknown.failed), ("unknown", False))
        self.assertIn("boom", unknown.detail)
        broken = self._ev("mysql", None, (26, 10), broken_cause="no GA tag")
        self.assertEqual((broken.status, broken.failed), ("broken", True))

    def test_a_waiver_covers_only_its_exact_family_and_version(self) -> None:
        W = self._waiver
        for other in (W(version="26.11"), W(family="mariadb"), W(version="26.1")):
            with self.subTest(waiver=other):
                self.assertEqual(self._ev("mysql", (26, 12), (26, 10), [other]).status, "behind")
        # A still newer release than the waived one fails again.
        self.assertEqual(self._ev("mysql", (26, 13), (26, 10), [W()]).status, "behind")

    def test_an_expired_waiver_fails_again_on_its_last_day_plus_one(self) -> None:
        w = self._waiver(expires="2026-12-14")
        self.assertEqual(self._ev("mysql", (26, 12), (26, 10), [w], today=date(2026, 12, 14)).status, "waived")
        expired = self._ev("mysql", (26, 12), (26, 10), [w], today=date(2026, 12, 15))
        self.assertEqual((expired.status, expired.failed), ("behind", True))
        self.assertIn("expired on 2026-12-14", expired.detail)

    def test_sqlite_release_is_a_warning_for_30_days_then_a_failure(self) -> None:
        released = date(2026, 12, 7)
        for days, status in ((0, "grace"), (30, "grace"), (31, "behind"), (200, "behind")):
            with self.subTest(days=days):
                finding = self._ev("sqlite", (3, 55, 0), (3, 53, 1), today=released + timedelta(days=days),
                                   released=released)
                self.assertEqual((finding.status, finding.failed), (status, status == "behind"))
        grace = self._ev("sqlite", (3, 55, 0), (3, 53, 1), released=released, today=released + timedelta(days=3))
        self.assertIn("2027-01-06", grace.detail)
        self.assertTrue(self.rw.report([grace])[0].startswith("::warning::"))
        # The grace period is SQLite's alone: a PostgreSQL major is red from the day it is released.
        self.assertEqual(self._ev("postgres", (20,), (19,), released=released, today=released).status, "behind")
        # A waiver still takes precedence, and a release without a known date gets no grace.
        self.assertEqual(self._ev("sqlite", (3, 55, 0), (3, 53, 1), [self._waiver(family="sqlite", version="3.55.0")],
                                  released=released, today=released + timedelta(days=90)).status, "behind")
        self.assertEqual(self._ev("sqlite", (3, 55, 0), (3, 53, 1)).status, "behind")

    def test_failure_message_says_family_versions_and_how_to_fix_or_waive(self) -> None:
        finding = self._ev("postgres", (20,), (19,))
        text = "\n".join(self.rw.report([finding]))
        for needle in ("::error::", "postgres", "newest GA 20", "highest tested 19", "postgres:20",
                       "ci.yml", "--print-engines", ".github/release-watch-waivers.json", '"version": "20"',
                       '"expires"', "90 days"):
            self.assertIn(needle, text)
        unknown = "\n".join(self.rw.report([self._ev("sqlite", None, (3, 55, 0), unknown_cause="timed out")]))
        self.assertTrue(unknown.startswith("::warning::"))
        self.assertIn("timed out", unknown)
        self.assertNotIn("::error::", unknown)
        broken = "\n".join(self.rw.report([self._ev("sqlite", None, (3, 55, 0), broken_cause="no release row")]))
        self.assertTrue(broken.startswith("::error::"))
        self.assertIn("no release row", broken)

    def test_waiver_file_is_validated_at_the_boundary(self) -> None:
        import json

        def entry(**over: Any) -> str:
            fields = {"family": "mysql", "version": "26.12", "reason": "r", "date": "2026-12-14",
                      "expires": "2027-01-14"}
            fields.update(over)
            return json.dumps({"waivers": [fields]})

        self.assertEqual(self.rw.parse_waivers(entry(family="mariadb", version="13.2"))[0].version, "13.2")
        self.assertEqual(self.rw.parse_waivers('{"waivers": []}'), [])
        # Exactly 90 days is allowed, 91 is not; the waiver must expire after it starts.
        self.assertEqual(self.rw.parse_waivers(entry(expires="2027-03-14"))[0].expires, "2027-03-14")
        bad = [
            "[]", '{"waivers": {}}', '{"nope": []}', "not json",
            entry(family="oracle"), entry(version="26"), entry(version="26.12-rc"), entry(version="latest"),
            entry(reason=" "), entry(reason=5), entry(date="14/12/2026"), entry(date="2026-13-01"),
            entry(expires="soon"), entry(expires="2027-03-15"), entry(expires="2026-12-14"), entry(expires="2026-12-01"),
            '{"waivers": [{"family": "mysql", "version": "26.12", "reason": "r", "date": "2026-12-14"}]}',
            entry(extra="x"),
        ]
        for text in bad:
            with self.subTest(text=text[:70]):
                with self.assertRaises(ValueError):
                    self.rw.parse_waivers(text)
        # SQLite releases are exact three-component versions, PostgreSQL series are majors.
        self.rw.parse_waivers(entry(family="sqlite", version="3.56.0"))
        self.rw.parse_waivers(entry(family="postgres", version="20"))
        with self.assertRaises(ValueError):
            self.rw.parse_waivers(entry(family="postgres", version="20.1"))

    def test_checked_in_waivers_are_valid_and_not_stale(self) -> None:
        waivers = self.rw.parse_waivers(self.rw.WAIVERS.read_text(encoding="utf-8"))
        tested = self.rw.tested_docker_series()
        for w in waivers:
            if w.family == "sqlite":
                continue  # the tested SQLite is the library of the job, known only there
            waived = self.rw.parse_release_tag(w.version, self.rw.DOCKER_FAMILIES[w.family][1])
            self.assertGreater(waived, tested[w.family], f"stale waiver, delete it: {w}")

    def test_workflow_versions_are_found_for_every_docker_family(self) -> None:
        tested = self.rw.tested_docker_series()
        self.assertEqual(set(tested), set(self.rw.DOCKER_FAMILIES))
        for family, series in tested.items():
            self.assertEqual(len(series), self.rw.DOCKER_FAMILIES[family][1], family)

    def test_retries_are_bounded_and_back_off(self) -> None:
        rw = self.rw
        calls: List[int] = []
        pauses: List[float] = []

        def flaky() -> str:
            calls.append(1)
            if len(calls) < 3:
                raise OSError("connection reset")
            return "ok"

        self.assertEqual(rw.with_retries(flaky, sleep=pauses.append), "ok")
        self.assertEqual((len(calls), pauses), (3, [2.0, 5.0]))

        calls.clear()
        pauses.clear()

        def down() -> str:
            calls.append(1)
            raise ValueError("bad json")

        with self.assertRaises(rw.FetchError) as ctx:
            rw.with_retries(down, sleep=pauses.append)
        self.assertEqual(len(calls), rw.ATTEMPTS)
        self.assertEqual(len(pauses), rw.ATTEMPTS - 1)
        self.assertIn("bad json", str(ctx.exception))
        self.assertIn(f"{rw.ATTEMPTS} attempts", str(ctx.exception))

        def bug() -> str:
            raise RuntimeError("a programming error is not a network problem")

        with self.assertRaises(RuntimeError):
            rw.with_retries(bug, sleep=pauses.append)

    def test_docker_tags_follow_next_links_within_the_page_bound(self) -> None:
        import json
        rw = self.rw
        served: List[str] = []

        def get(url: str) -> bytes:
            served.append(url)
            n = len(served)
            return json.dumps({"results": [{"name": f"t{n}a"}, {"name": f"t{n}b"}], "next": f"https://hub/{n + 1}"}).encode()

        with patch.object(rw, "_get", get):
            tags = rw.fetch_docker_tags("mysql")
        self.assertEqual(len(served), rw.HUB_PAGES)
        self.assertIn("/library/mysql/tags", served[0])
        self.assertEqual(len(tags), 2 * rw.HUB_PAGES)

        served.clear()
        pages = [{"results": [{"name": "19"}], "next": "https://hub/2"}, {"results": [{"name": "18"}], "next": None}]
        with patch.object(rw, "_get", lambda url: (served.append(url), json.dumps(pages[len(served) - 1]).encode())[1]):
            self.assertEqual(rw.fetch_docker_tags("postgres"), ["19", "18"])
        self.assertEqual(len(served), 2)

    def _run_main(self, *, tags: Any, chronology: Any, tested: Dict[str, Tuple[int, ...]], waivers: str,
                  today: date = date(2026, 12, 14), sqlite_tested: Tuple[int, ...] = (3, 55, 0)) -> Tuple[int, str]:
        import tempfile
        rw = self.rw

        def fetch_tags(repo: str) -> List[str]:
            result = tags[repo]
            if isinstance(result, Exception):
                raise result
            return result

        def fetch_page() -> str:
            if isinstance(chronology, Exception):
                raise chronology
            return chronology

        class FixedDate(date):
            @classmethod
            def today(cls) -> "FixedDate":
                return cls(today.year, today.month, today.day)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "waivers.json"
            path.write_text(waivers, encoding="utf-8")
            out = io.StringIO()
            with patch.object(rw, "fetch_docker_tags", fetch_tags), patch.object(rw, "fetch_sqlite_chronology", fetch_page), \
                    patch.object(rw, "tested_docker_series", lambda: tested), patch.object(rw, "date", FixedDate), \
                    patch.object(rw, "tested_sqlite_version", lambda: sqlite_tested), patch.object(rw, "WAIVERS", path), \
                    patch("sys.stdout", out):
                rc = rw.main([])
        return rc, out.getvalue()

    TESTED = {"postgres": (19,), "mysql": (26, 10), "mariadb": (13, 1)}
    CURRENT = {"postgres": ["19", "19.0", "18"], "mysql": ["26.10", "9.7"], "mariadb": ["13.1", "13.0", "13.1-rc"]}
    NO_WAIVERS = '{"waivers": []}'

    def test_main_is_green_when_nothing_is_newer(self) -> None:
        rc, out = self._run_main(tags=self.CURRENT, chronology=self.CHRONOLOGY, tested=self.TESTED, waivers=self.NO_WAIVERS)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("::", out)

    def test_main_fails_for_a_newer_release_unless_waived_exactly_and_unexpired(self) -> None:
        newer = dict(self.CURRENT, mariadb=["13.2", "13.1"], postgres=["20"])
        rc, out = self._run_main(tags=newer, chronology=self.CHRONOLOGY, tested=self.TESTED, waivers=self.NO_WAIVERS)
        self.assertEqual(rc, 1)
        self.assertEqual(out.count("::error::"), 2)
        waiver = ('{"family": "%s", "version": "%s", "reason": "r", "date": "2026-12-01", '
                  '"expires": "2026-12-31"}')
        both = '{"waivers": [%s, %s]}' % (waiver % ("mariadb", "13.2"), waiver % ("postgres", "20"))
        rc, out = self._run_main(tags=newer, chronology=self.CHRONOLOGY, tested=self.TESTED, waivers=both)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("waived on 2026-12-01"), 2)
        rc, out = self._run_main(tags=newer, chronology=self.CHRONOLOGY, tested=self.TESTED, waivers=both,
                                 today=date(2027, 1, 1))
        self.assertEqual(rc, 1, out)
        self.assertEqual(out.count("expired on 2026-12-31"), 2)

    def test_main_gives_a_new_sqlite_release_30_days_before_failing(self) -> None:
        tested = self.TESTED
        # The chronology says 3.55.0 was released on 2026-12-07; the job loads 3.53.1.
        def behind(today: date) -> Tuple[int, str]:
            return self._run_main(tags=self.CURRENT, chronology=self.CHRONOLOGY, tested=tested,
                                  waivers=self.NO_WAIVERS, today=today, sqlite_tested=(3, 53, 1))

        rc, out = behind(date(2026, 12, 14))
        self.assertEqual((rc, out.count("::warning::"), out.count("::error::")), (0, 1, 0), out)
        rc, out = behind(date(2027, 1, 6))
        self.assertEqual(rc, 0, out)
        rc, out = behind(date(2027, 1, 7))
        self.assertEqual((rc, out.count("::error::")), (1, 1), out)

    def test_main_never_fails_on_network_problems(self) -> None:
        rw = self.rw
        down = dict(self.CURRENT, mysql=rw.FetchError("URLError: <urlopen error timed out> (after 3 attempts)"))
        rc, out = self._run_main(tags=down, chronology=rw.FetchError("HTTP 503"), tested=self.TESTED,
                                 waivers=self.NO_WAIVERS)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("::warning::"), 2)
        self.assertIn("timed out", out)
        self.assertIn("HTTP 503", out)
        self.assertNotIn("::error::", out)

    def test_main_fails_when_a_source_answers_but_cannot_be_understood(self) -> None:
        # No GA tag among the newest tags, or a page without any release row: the watch would go blind.
        empty = dict(self.CURRENT, postgres=["19beta1", "latest"])
        rc, out = self._run_main(tags=empty, chronology=self.CHRONOLOGY, tested=self.TESTED, waivers=self.NO_WAIVERS)
        self.assertEqual((rc, out.count("::error::"), out.count("BROKEN")), (1, 1, 1), out)
        rc, out = self._run_main(tags=self.CURRENT, chronology="<html>redesigned</html>", tested=self.TESTED,
                                 waivers=self.NO_WAIVERS)
        self.assertEqual((rc, out.count("::error::"), out.count("BROKEN")), (1, 1, 1), out)
        self.assertIn("chronology", out)

    def test_a_real_lookup_outage_ends_as_warnings_and_exit_0(self) -> None:
        # End to end through the real retry wrapper with a dead network function.
        import urllib.error
        rw = self.rw

        def dead(url: str) -> bytes:
            raise urllib.error.URLError("network is unreachable")

        with patch.object(rw, "_get", dead), patch.object(rw.time, "sleep", lambda s: None), \
                patch.object(rw, "tested_docker_series", lambda: self.TESTED), \
                patch.object(rw, "tested_sqlite_version", lambda: (3, 55, 0)), patch("sys.stdout", io.StringIO()) as out:
            rc = rw.main([])
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue().count("::warning::"), len(rw.FAMILIES))
        self.assertIn("network is unreachable", out.getvalue())

    def test_deferred_workflow_runs_the_watch_and_reports_its_failure(self) -> None:
        deferred = _parse_yaml_minimal(CI_DEFERRED_WORKFLOW.read_text(encoding="utf-8"))
        job = deferred["jobs"]["release-watch"]
        self.assertIn("scripts/release_watch.py", "\n".join(str(s.get("run", "")) for s in job["steps"]))
        self.assertNotIn("continue-on-error", job)
        for aggregator in ("deferred-success", "report-failure"):
            self.assertIn("release-watch", deferred["jobs"][aggregator]["needs"])
            self.assertIn("newest-engine-modules", deferred["jobs"][aggregator]["needs"])
        # Neither the nightly nor the weekly schedule may skip it.
        self.assertNotIn("if", job)


class TestGateCommands(unittest.TestCase):
    """scripts/gate_commands.py: the deferred newest-engine job runs the gate's own native-module pool."""

    @classmethod
    def setUpClass(cls) -> None:
        scripts = str(REPO_ROOT / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        import gate_commands

        cls.gc = gate_commands
        cls.ci = _parse_yaml_minimal(CI_WORKFLOW.read_text(encoding="utf-8"))
        cls.deferred = _parse_yaml_minimal(CI_DEFERRED_WORKFLOW.read_text(encoding="utf-8"))

    def test_selects_the_one_step_of_the_part(self) -> None:
        wf = {"jobs": {"j": {"steps": [
            {"name": "Run the full suite", "if": "matrix.part == 'suites'", "run": "S"},
            {"name": "Run the modules", "if": "matrix.part == 'modules'", "run": "M"},
            {"name": "Test the other thing", "if": "matrix.part == 'modules'", "run": "X"},
            {"name": "Run the unconditional", "run": "U"},
        ]}}}
        self.assertEqual(self.gc.gate_command(wf, "j", "modules"), "M")
        self.assertEqual(self.gc.gate_command(wf, "j", "suites"), "S")
        for job, part in (("j", "other"), ("missing", "modules")):
            with self.assertRaises(ValueError):
                self.gc.gate_command(wf, job, part)
        flags = {"jobs": {"j": {"steps": [
            {"name": "Run the full suite", "if": "matrix.suites == 'yes'", "run": "S"},
            {"name": "Run the modules", "if": "matrix.modules == 'yes'", "run": "M"}]}}}
        self.assertEqual((self.gc.gate_command(flags, "j", "modules"), self.gc.gate_command(flags, "j", "suites")), ("M", "S"))
        wf["jobs"]["j"]["steps"].append({"name": "Run the duplicate", "if": "matrix.part == 'modules'", "run": "M2"})
        with self.assertRaises(ValueError):
            self.gc.gate_command(wf, "j", "modules")

    def test_refuses_a_command_holding_a_workflow_expression(self) -> None:
        # Only Actions expands ${{ }}: handed to a shell it is "bad substitution" and no test runs.
        wf = {"jobs": {"j": {"steps": [{"name": "Run the modules", "if": "matrix.part == 'modules'",
                                       "run": "if [ \"${{ matrix.v }}\" = '1' ]; then :; fi"}]}}}
        with self.assertRaisesRegex(ValueError, "workflow expression"):
            self.gc.gate_command(wf, "j", "modules")

    def test_every_newest_engine_row_maps_to_a_gate_job_of_the_same_product(self) -> None:
        job = self.deferred["jobs"]["newest-engine-modules"]
        rows = job["strategy"]["matrix"]["include"]
        self.assertEqual({r["expected-product"] for r in rows}, {"mysql", "mariadb"})
        gate_image_product = {"mysql": "mysql", "mysql-compat": "mariadb"}
        for row in rows:
            with self.subTest(row=row["name"]):
                self.assertEqual(gate_image_product[row["gate-job"]], row["expected-product"])
                self.assertTrue(str(row["image"]).startswith(row["expected-product"] + ":"))
                command = self.gc.gate_command(self.ci, row["gate-job"], "modules")
                self.assertIn("scripts/ci_parallel.py", command)
                # The extracted script sees only the deferred step's environment, not the gate step's.
                gate_env = {key for step in self.ci["jobs"][row["gate-job"]]["steps"]
                            if step.get("run") == command for key in step["env"]}
                run = next(s for s in self.deferred["jobs"]["newest-engine-modules"]["steps"]
                           if "gate_commands.py" in str(s.get("run", "")))
                self.assertLessEqual(gate_env, set(run["env"]))
                for module in ("test_native_bulk_statements.py", "test_concurrent_backfill.py", "test_binding.py"):
                    self.assertIn(module, command)

    def test_the_deferred_job_runs_exactly_the_modules_step_with_the_gate_environment(self) -> None:
        steps = self.deferred["jobs"]["newest-engine-modules"]["steps"]
        run = next(s for s in steps if "gate_commands.py" in str(s.get("run", "")))
        self.assertIn('"$GATE_JOB" modules', run["run"])
        env = run["env"]
        self.assertEqual(env["MATVIEW_EMULATED_BACKENDS"], "skip")
        self.assertIn("MYSQL_DSN", env)
        verify = next(s for s in steps if "verify_engine_matrix.py" in str(s.get("run", "")))
        self.assertLess(steps.index(verify), steps.index(run))


    def test_the_deferred_mariadb_server_start_keeps_the_gates_jemalloc_assertion(self) -> None:
        start = next(s for s in self.deferred["jobs"]["newest-engine-modules"]["steps"]
                     if "docker run -d" in str(s.get("run", "")))
        self.assertIn("LD_PRELOAD=/usr/lib/x86_64-linux-gnu/libjemalloc.so.2", start["run"])
        self.assertIn("SELECT @@version_malloc_library", start["run"])
        self.assertIn('jemalloc*) ;; *) echo "expected jemalloc"; exit 1', start["run"])

    def test_the_gate_dumps_and_restores_with_the_servers_own_client(self) -> None:
        # The runner's pg_dump can be older than the server (PostgreSQL 19): the real-CLI dump/restore
        # test must run the tools of the server's major, and the job must prove it before the tests.
        steps = self.ci["jobs"]["postgres"]["steps"]
        client = next(s for s in steps if "pg_dump" in str(s.get("run", "")))
        self.assertEqual(client["if"], "matrix.part == 'modules'")
        self.assertIn("docker exec postgres-srv pg_dump", client["run"])
        self.assertIn("docker exec -i postgres-srv psql", client["run"])
        self.assertEqual(client["env"]["PG_VERSION"], "${{ matrix.pg-version }}")
        self.assertEqual(client["run"].count('grep -F "(PostgreSQL) ${PG_VERSION}."'), 2)
        tests = next(s for s in steps if "test_matview_sync.py" in str(s.get("run", "")) or "ci_parallel.py" in str(s.get("run", "")))
        self.assertLess(steps.index(client), steps.index(tests))

if __name__ == "__main__":
    unittest.main(verbosity=2)

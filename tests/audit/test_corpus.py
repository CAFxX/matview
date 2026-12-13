"""Sanity-check the curated SQL audit corpus against its shared SQLite fixture.

These tests validate fixture/manifest integrity and native SQLite query syntax.
They do not claim matview registration, incremental maintenance, or differential
coverage; those remain explicit audit-runner work.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = ROOT / "audit" / "corpus" / "manifest.json"
SCHEMA_PATH = ROOT / "audit" / "corpus" / "marketplace.sql"


def _load_manifest() -> dict[str, Any]:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def _sqlite_fixture() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    return connection


def test_manifest_has_unique_named_workloads_and_required_metadata() -> None:
    manifest = _load_manifest()
    cases = manifest["cases"]

    assert cases
    ids = [case["id"] for case in cases]
    assert len(ids) == len(set(ids))
    for case in cases:
        assert case["view_sql"].lstrip().upper().startswith("SELECT") or case[
            "view_sql"
        ].lstrip().upper().startswith("WITH")
        assert case["engines"]
        assert case["features"]
        assert case["mutation_profile"]
        assert "exact_live_view_oracle_after_each_mutation" in case[
            "required_checks"
        ]
        # A seed is a plan until the audit actually executes and records it.
        assert case["status"] == "planned"


def test_all_sqlite_declared_workloads_execute_against_shared_fixture() -> None:
    manifest = _load_manifest()
    connection = _sqlite_fixture()
    try:
        sqlite_cases = [
            case for case in manifest["cases"] if "sqlite" in case["engines"]
        ]
        assert sqlite_cases, "manifest must contain SQLite-native workloads"

        failures: list[str] = []
        for case in sqlite_cases:
            try:
                connection.execute(case["view_sql"]).fetchall()
            except sqlite3.Error as error:
                failures.append(f"{case['id']}: {error}")

        assert not failures, "SQLite corpus failures:\\n" + "\\n".join(failures)
    finally:
        connection.close()


def test_not_in_seed_really_exercises_null_in_the_subquery() -> None:
    manifest = _load_manifest()
    case = next(
        case
        for case in manifest["cases"]
        if case["id"] == "not_in_null_semantics"
    )
    connection = _sqlite_fixture()
    try:
        assert connection.execute(
            "SELECT 1 FROM orders WHERE coupon_code IS NULL"
        ).fetchone() is not None
        assert connection.execute(
            "SELECT 1 FROM customers WHERE segment IS NOT NULL"
        ).fetchone() is not None

        # Every non-NULL segment is compared with a subquery containing NULL;
        # NOT IN is UNKNOWN, not TRUE, so no row may pass the WHERE clause.
        assert connection.execute(case["view_sql"]).fetchall() == []
    finally:
        connection.close()

"""M4 slice S0 (m4_census.py): the census recorder, its golden comparison and the
old-versus-new differential.

The independent checks, in the order of the file:

* the golden comparison: lost support fails, improvements and new views do not,
  and a run is compared only on what it exercised (properties over random
  strategy assignments);
* the recorder on native SQLite: the recorded strategy, stored types and trigger
  tables are checked against the database catalog (PRAGMA table_info,
  sqlite_master), not against the plan the recorder summarizes;
* sensitivity: a fault that forces a shape to full refresh is detected by the
  golden comparison, and a materialized view that differs from the live view is
  detected by the differential;
* the checked-in goldens and the CI wiring that uses them;
* the differential on every native target of the run (SQLite, and PostgreSQL /
  MySQL / MariaDB when their DSNs are set).
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import warnings
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence

import pytest
from hypothesis import given, settings, strategies as st

import m4_census as census
from matview import Dialect, MaterializedViewManager
from matview.engines import MaintenanceStrategy
from test_native_bulk_statements import Env, ViewDef, _params, make_env  # noqa: F401  (make_env is a fixture)

ROOT = Path(__file__).resolve().parent.parent
GOLDEN_DIR = ROOT / "fixtures" / "m4_census"
STRATEGIES = census.strategy_order()
RANK = {name: i for i, name in enumerate(STRATEGIES)}


# ---------------------------------------------------------------------------
# The golden comparison
# ---------------------------------------------------------------------------


def _entry(target: str, origin: str, strategy: str, sql: str = "SELECT 1", **detail: Any) -> Dict[str, Any]:
    outcome: Dict[str, Any] = {
        "strategy": strategy, "stored": None, "trigger_tables": [], "diagnostics": [], "limitations": [],
    }
    outcome.update(detail)
    return {"origins": [origin], "outcome": outcome, "sql": sql, "target": target}


def test_lost_strategy_fails_and_names_the_view() -> None:
    golden = {"a": _entry("sqlite", "m", "algebraic_delta", "SELECT a"), "b": _entry("sqlite", "m", "atomic_query_sync")}
    run = {"a": _entry("sqlite", "m", "atomic_query_sync", "SELECT a"), "b": _entry("sqlite", "m", "atomic_query_sync")}
    cmp = census.compare(golden, run)
    assert cmp.failed and [k for k, _, _ in cmp.regressions] == ["a"]
    assert "REGRESSION: algebraic_delta -> atomic_query_sync" in census.format_report(cmp)
    assert any("algebraic 1 -> 0" in d for d in cmp.count_drops)


def test_refusal_of_a_supported_view_fails() -> None:
    golden = {"a": _entry("sqlite", "m", "atomic_query_sync")}
    run = {"a": _entry("sqlite", "m", "refused", refusal="UnsupportedMaterializedViewError")}
    cmp = census.compare(golden, run)
    assert cmp.failed and any("supported" in d for d in cmp.count_drops)


def test_improvement_new_view_and_vanished_equal_view_are_reported_not_failed() -> None:
    golden = {
        "a": _entry("sqlite", "m", "refused"),
        "b": _entry("sqlite", "m", "group_scoped_delta"),
        "gone": _entry("sqlite", "m", "algebraic_delta"),
    }
    run = {
        "a": _entry("sqlite", "m", "atomic_query_sync"),
        "b": _entry("sqlite", "m", "algebraic_delta"),
        "new": _entry("sqlite", "m", "algebraic_delta"),  # replaces the vanished view's support
    }
    cmp = census.compare(golden, run)
    assert not cmp.failed
    assert [k for k, _, _ in cmp.improvements] == ["a", "b"]
    assert cmp.lost == ["gone"] and cmp.new == ["new"]
    assert cmp.strict_failed()


def test_a_vanished_view_replaced_by_a_worse_one_loses_support() -> None:
    golden = {"gone": _entry("sqlite", "m", "algebraic_delta")}
    run = {"new": _entry("sqlite", "m", "atomic_query_sync")}
    assert census.compare(golden, run).failed


def test_changed_details_are_reported_and_fail_only_when_strict() -> None:
    golden = {"a": _entry("sqlite", "m", "algebraic_delta", diagnostics=["X"])}
    run = {"a": _entry("sqlite", "m", "algebraic_delta", diagnostics=["Y"])}
    cmp = census.compare(golden, run)
    assert cmp.changed == [("a", ("diagnostics",))] and not cmp.failed and cmp.strict_failed()


def test_a_run_is_compared_only_on_the_targets_and_origins_it_exercised() -> None:
    golden = {
        "pg18": _entry("postgres-18", "m", "algebraic_delta"),
        "other_module": _entry("postgres-15", "n", "algebraic_delta"),
        "shard": _entry("postgres-15", "test_matview_sync --suites 1", "algebraic_delta"),
    }
    run = {"x": _entry("postgres-15", "m", "atomic_query_sync")}  # nothing in the golden is about this
    cmp = census.compare(golden, run)
    assert cmp.lost == [] and not cmp.failed and cmp.new == ["x"]


def test_a_run_is_compared_on_each_target_and_origin_pair_it_exercised_not_their_product() -> None:
    golden = {
        "ran": _entry("postgres-18", "m", "algebraic_delta"),
        "other_pair": _entry("postgres-18", "n", "algebraic_delta"),  # n ran, but only against postgres-15
        "other_target": _entry("postgres-15", "m", "algebraic_delta"),
    }
    run = {
        "ran": _entry("postgres-18", "m", "algebraic_delta"),
        "x": _entry("postgres-15", "n", "algebraic_delta"),
    }
    cmp = census.compare(golden, run)
    assert cmp.lost == [] and not cmp.failed


def test_a_run_for_an_engine_version_the_golden_does_not_cover_fails_instead_of_passing_unchecked() -> None:
    golden = {"a": _entry("postgres-18", "m", "algebraic_delta")}
    run = {"a": _entry("postgres-15", "m", "atomic_query_sync")}
    cmp = census.compare(golden, run)
    assert cmp.failed and cmp.uncovered == ["postgres-15"] and "NOT CHECKED" in census.format_report(cmp)
    assert not census.compare(golden, {"a": _entry("postgres-15-offline", "m", "atomic_query_sync")}).failed


def test_a_variant_that_got_worse_is_a_regression_even_when_the_worst_outcome_was_already_bad() -> None:
    golden = {"a": {**_entry("sqlite", "m", "atomic_query_sync"), "variants": [_entry("sqlite", "m", "algebraic_delta")["outcome"]]}}
    run = {"a": _entry("sqlite", "m", "atomic_query_sync")}  # the algebraic compile is gone
    cmp = census.compare(golden, run)
    assert cmp.failed and [(w["strategy"], g["strategy"]) for _, w, g in cmp.regressions] == [("algebraic_delta", "atomic_query_sync")]


def test_a_refusal_that_becomes_a_crash_is_a_regression_and_a_changed_refusal_is_reported() -> None:
    golden = {"a": _entry("sqlite", "m", "refused", refusal="EngineLimitationError")}
    assert census.compare(golden, {"a": _entry("sqlite", "m", "crashed", refusal="AttributeError")}).failed
    cmp = census.compare(golden, {"a": _entry("sqlite", "m", "refused", refusal="UnsupportedMaterializedViewError")})
    assert not cmp.failed and cmp.changed == [("a", ("refusal",))]


_ranks = st.lists(st.sampled_from(STRATEGIES), min_size=1, max_size=12)


@settings(max_examples=200, deadline=None)
@given(before=_ranks, data=st.data())
def test_with_the_same_views_the_comparison_fails_exactly_when_one_got_worse(before: List[str], data: Any) -> None:
    after = [data.draw(st.sampled_from(STRATEGIES)) for _ in before]
    golden = {str(i): _entry("sqlite", "m", s) for i, s in enumerate(before)}
    run = {str(i): _entry("sqlite", "m", s) for i, s in enumerate(after)}
    cmp = census.compare(golden, run)
    worse = any(RANK[a] > RANK[b] for b, a in zip(before, after))
    better = any(RANK[a] < RANK[b] for b, a in zip(before, after))
    assert cmp.failed == worse
    assert bool(cmp.improvements) == better
    # Without per-view regressions, no cumulative count can drop (counts only fall when a view got worse).
    if not worse:
        assert not cmp.count_drops


@settings(max_examples=100, deadline=None)
@given(
    entries=st.dictionaries(
        st.text("0123456789abcdef", min_size=16, max_size=16),
        st.tuples(st.sampled_from(STRATEGIES), st.sampled_from(["sqlite", "postgres-18-offline"])),
        max_size=10,
    )
)
def test_golden_file_round_trips_byte_for_byte_and_is_one_view_per_line(entries: Mapping[str, Any]) -> None:
    built = {k: _entry(t, "m", s, sql=f"SELECT {k}") for k, (s, t) in entries.items()}
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "g.json"
        census.dump_golden(str(path), "sqlite", built, {"sqlite": "3.46.1"})
        meta, loaded = census.load_golden(str(path))
        assert loaded == built and meta["engine_versions"] == {"sqlite": "3.46.1"}
        text = path.read_text()
        lines = text.splitlines()
        # braces, meta, the entries opener and closer, and one line per view, in key order
        assert len(lines) == len(built) + 5
        assert [ln.split(":", 1)[0].strip('",') for ln in lines[3:-2]] == sorted(built)
        census.dump_golden(str(path), "sqlite", loaded, meta["engine_versions"])
        assert path.read_text() == text


# ---------------------------------------------------------------------------
# The recorder, on native SQLite
# ---------------------------------------------------------------------------

VIEWS = {
    "v_count": "SELECT g, COUNT(*) AS c FROM t GROUP BY g",
    "v_partition": "SELECT id, COUNT(v) OVER (PARTITION BY g) AS r FROM t",
    "v_window": "SELECT id, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t",
    "v_join": "SELECT d.name, COUNT(*) AS c FROM t JOIN d ON t.g = d.g GROUP BY d.name",
    "v_random": "SELECT g, COUNT(*) AS c FROM t WHERE v > random() GROUP BY g",
}
# The tiers the documentation assigns to these shapes (README "maintenance
# strategies"): COUNT is algebraic, a window function that is partitioned
# recomputes its partition, one that is not is a full refresh, and RANDOM()
# cannot be maintained at all.
EXPECTED_STRATEGY = {
    "v_count": "algebraic_delta",
    "v_partition": "group_scoped_delta",
    "v_window": "atomic_query_sync",
    "v_join": "algebraic_delta",
    "v_random": "refused",
}


def _sqlite_manager() -> MaterializedViewManager:
    con = sqlite3.connect(":memory:")
    MaterializedViewManager.configure_sqlite_connection(con)
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, v INTEGER)")
    con.execute("CREATE TABLE d (g INTEGER PRIMARY KEY, name TEXT)")
    return MaterializedViewManager(con, dialect=Dialect.SQLITE)


def _register_all(manager: MaterializedViewManager) -> Dict[str, Any]:
    plans: Dict[str, Any] = {}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for name, select in VIEWS.items():
            try:
                plans[name] = manager.register_view(f"CREATE VIEW {name} AS {select};")
            except Exception:  # the refused view: its refusal is what the census records
                plans[name] = None
    return plans


@contextlib.contextmanager
def _recording(directory: Path, corpus: frozenset = frozenset({"test_m4_census"})) -> Iterator[census.Recorder]:
    """Record the compiles of this test program into ``directory`` (a recorder of its own: when the
    program itself runs under the census, the process-wide recorder records only the real corpus)."""
    import matview.compiler

    recorder = census.Recorder(str(directory), corpus)
    restore = census._patch_compiler(matview.compiler, recorder)
    try:
        yield recorder
    finally:
        restore()


def _by_sql(entries: Mapping[str, Mapping[str, Any]]) -> Dict[str, Mapping[str, Any]]:
    return {e["sql"]: e for e in entries.values()}


def test_records_strategy_stored_types_and_trigger_tables_as_the_database_has_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _sqlite_manager()
    with _recording(tmp_path):
        plans = _register_all(manager)
    entries, versions = census.load_records(str(tmp_path))
    by_sql = _by_sql(entries)
    assert set(by_sql) == set(VIEWS.values()) and set(versions) == {"sqlite"}
    cur = manager.conn.cursor()
    for name, select in VIEWS.items():
        entry = by_sql[select]
        assert entry["target"] == "sqlite" and entry["origins"] == ["test_m4_census"]
        outcome = entry["outcome"]
        assert outcome["strategy"] == EXPECTED_STRATEGY[name], name
        plan = plans[name]
        if plan is None:
            assert outcome["stored"] is None
            continue
        assert outcome["strategy"] == plan.strategy.value
        # Stored types: what the database declared for the backing table.
        declared = cur.execute(f'PRAGMA table_info("{plan.backing_table_name}")').fetchall()
        assert outcome["stored"]["backing"] == ", ".join(f"{row[1]} {row[2]}" for row in declared), name
        # Trigger tables: the tables the database put the maintenance triggers on.
        marks = ",".join("?" * len(plan.trigger_names))
        on = cur.execute(
            f"SELECT DISTINCT tbl_name FROM sqlite_master WHERE type = 'trigger' AND name IN ({marks}) "
            "AND tbl_name IN (SELECT name FROM sqlite_master WHERE type = 'table')",
            list(plan.trigger_names),
        ).fetchall()
        # (the view's own bookkeeping tables and reader view carry triggers too: the census is about the sources)
        assert outcome["trigger_tables"] == sorted(r[0] for r in on if not r[0].startswith("__matview_")), name
    assert by_sql[VIEWS["v_join"]]["outcome"]["trigger_tables"] == ["d", "t"]
    assert by_sql[VIEWS["v_random"]]["outcome"]["refusal"] == "EngineLimitationError"


def test_a_compile_is_recorded_once_per_origin_and_view_names_do_not_matter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _recording(tmp_path):
        for name in ("first", "second"):
            manager = _sqlite_manager()
            manager.register_view(f"CREATE VIEW {name} AS {VIEWS['v_count']};")
    lines = [ln for f in tmp_path.glob("*.jsonl") for ln in f.read_text().splitlines()]
    assert len(lines) == 1


def test_compiles_outside_the_corpus_are_not_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _recording(tmp_path, corpus=frozenset({"test_binding"})):
        _sqlite_manager().register_view(f"CREATE VIEW v AS {VIEWS['v_count']};")
    assert not list(tmp_path.glob("*.jsonl")) or all(not f.read_text() for f in tmp_path.glob("*.jsonl"))


_PROBE = """
import sqlite3, sys
sys.path.insert(0, {root!r})
from matview import MaterializedViewManager, Dialect
con = sqlite3.connect(":memory:")
MaterializedViewManager.configure_sqlite_connection(con)
con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER)")
MaterializedViewManager(con, dialect=Dialect.SQLITE).register_view("CREATE VIEW v AS SELECT g, COUNT(*) AS c FROM t GROUP BY g;")
print("m4_census" in sys.modules)
"""


def _run_probe(tmp_path: Path, census_dir: Optional[Path]) -> subprocess.CompletedProcess[str]:
    script = tmp_path / "test_binding.py"  # a corpus module name: the recorder takes it for that module
    script.write_text(_PROBE.format(root=str(ROOT)))
    env = {k: v for k, v in os.environ.items() if k != census.ENV_DIR}
    env["PYTHONPATH"] = str(ROOT / "scripts" / "census_site")
    if census_dir is not None:
        env[census.ENV_DIR] = str(census_dir)
    return subprocess.run([sys.executable, str(script)], capture_output=True, text=True, env=env, cwd=tmp_path, check=True)


def test_the_hook_is_inert_without_the_variable_and_records_with_it(tmp_path: Path) -> None:
    off = _run_probe(tmp_path, None)
    assert off.stdout.strip() == "False"  # not even imported: zero cost when off
    records = tmp_path / "records"
    on = _run_probe(tmp_path, records)
    assert on.stdout.strip() == "True"
    entries, _ = census.load_records(str(records))
    assert [(e["origins"], e["outcome"]["strategy"]) for e in entries.values()] == [(["test_binding"], "algebraic_delta")]


# ---------------------------------------------------------------------------
# Sensitivity: injected faults are detected
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _force_full_refresh(shape: str) -> Iterator[None]:
    """A fault: the strategy choice sends every view whose SQL contains `shape` to a full refresh."""
    from matview.compiler import IncrementalViewCompiler

    original = IncrementalViewCompiler._select_strategy_and_mode

    def faulty(self: Any) -> Any:
        if shape in self.raw_view.raw_select_sql:
            return MaintenanceStrategy.ATOMIC_QUERY_SYNC, "single"
        return original(self)

    IncrementalViewCompiler._select_strategy_and_mode = faulty  # pyright: ignore[reportAttributeAccessIssue]  # fault injection
    try:
        yield
    finally:
        IncrementalViewCompiler._select_strategy_and_mode = original  # pyright: ignore[reportAttributeAccessIssue]


def _census_of_corpus(monkeypatch: pytest.MonkeyPatch, directory: Path, fault: Optional[str] = None) -> Dict[str, Any]:
    with _recording(directory):
        if fault is None:
            _register_all(_sqlite_manager())
        else:
            with _force_full_refresh(fault):
                _register_all(_sqlite_manager())
    entries, _ = census.load_records(str(directory))
    return entries


def test_a_forced_full_refresh_fails_the_golden_comparison(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    golden = _census_of_corpus(monkeypatch, tmp_path / "golden")
    assert not census.compare(golden, _census_of_corpus(monkeypatch, tmp_path / "again")).strict_failed()  # deterministic
    cmp = census.compare(golden, _census_of_corpus(monkeypatch, tmp_path / "faulty", fault="COUNT(*) AS c FROM t GROUP BY g"))
    assert cmp.failed
    assert sorted(cmp.entries[k]["sql"] for k, _, _ in cmp.regressions) == [VIEWS["v_count"]]
    assert "SUPPORT LOST: sqlite: algebraic" in census.format_report(cmp)


def test_the_check_command_exits_nonzero_on_lost_support_and_zero_otherwise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    golden = _census_of_corpus(monkeypatch, tmp_path / "golden")
    path = tmp_path / "sqlite.json"
    census.dump_golden(str(path), "sqlite", golden, {"sqlite": "x"})
    _census_of_corpus(monkeypatch, tmp_path / "good")
    _census_of_corpus(monkeypatch, tmp_path / "bad", fault="OVER (PARTITION BY g)")
    assert census.main(["check", "--records", str(tmp_path / "good"), "--golden", str(path)]) == 0
    assert census.main(["check", "--records", str(tmp_path / "bad"), "--golden", str(path)]) == 1
    # a CI cell whose recording hook did not run must not pass silently
    with pytest.raises(SystemExit, match="did not run"):
        census.main(["check", "--records", str(tmp_path / "missing"), "--golden", str(path)])


# ---------------------------------------------------------------------------
# The checked-in goldens and the CI wiring
# ---------------------------------------------------------------------------

GOLDENS = sorted(GOLDEN_DIR.glob("*.json"))


def _load_workflow(text: str) -> Dict[str, Any]:
    # PyYAML is installed only by the SQLite jobs (requirements-dev.txt); the server jobs run this module too
    try:
        import yaml
    except ModuleNotFoundError:
        from test_strength_reporting import _stdlib_yaml_parse

        return _stdlib_yaml_parse(text)
    return yaml.safe_load(text)


CI = _load_workflow((ROOT / ".github" / "workflows" / "ci.yml").read_text())
# The product of each census-enabled CI job, and the golden it compares with.
CENSUS_JOBS = {job: engine for engine, jobs in census.ENGINE_JOBS.items() for job in jobs}


def test_every_engine_has_a_golden() -> None:
    assert [g.stem for g in GOLDENS] == sorted(set(CENSUS_JOBS.values()))


@pytest.mark.parametrize("golden", GOLDENS, ids=lambda g: g.stem)
def test_golden_is_canonical_complete_and_consistent_with_the_ci_task_layout(golden: Path) -> None:
    meta, entries = census.load_golden(str(golden))
    assert meta["product"] == golden.stem and meta["engine_versions"]
    # canonical: regenerating from the golden's own content reproduces its bytes
    text = golden.read_text()
    again = golden.parent / f".{golden.stem}.canonical"
    try:
        census.dump_golden(str(again), meta["product"], entries, meta["engine_versions"])
        assert again.read_text() == text
    finally:
        again.unlink(missing_ok=True)
    ci_text = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    for key, entry in entries.items():
        outcome = entry["outcome"]
        assert outcome["strategy"] in RANK, key
        assert outcome["stored"] is None or outcome["stored"]["backing"] != "unparsed", (key, entry["sql"])
        for origin in entry["origins"]:
            module, _, args = origin.partition(" ")
            assert module in census.CORPUS_MODULES, (key, origin)
            # a shard of test_matview_sync is a task of some CI pool: else the golden is never compared on it
            assert not args or f'python3 tests/{module}.py {args}"' in ci_text, (key, origin)
    # a native target is recorded for the product the golden is named for
    assert any(not e["target"].endswith("-offline") and e["target"].startswith(golden.stem) for e in entries.values())


def test_every_corpus_module_contributes_entries_to_some_golden() -> None:
    seen = {o.split(" ")[0] for g in GOLDENS for e in census.load_golden(str(g))[1].values() for o in e["origins"]}
    assert seen == census.CORPUS_MODULES


def test_the_stdlib_workflow_parser_used_without_pyyaml_reads_the_census_jobs_like_pyyaml() -> None:
    # runs where PyYAML is installed (the SQLite jobs): the server jobs load the workflow with the stdlib parser
    yaml = pytest.importorskip("yaml")
    from test_strength_reporting import _stdlib_yaml_parse

    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    full, fallback = yaml.safe_load(text), _stdlib_yaml_parse(text)
    for job in CENSUS_JOBS:
        assert fallback["jobs"][job] == full["jobs"][job], job


@pytest.mark.parametrize("engine", sorted(census.ENGINE_JOBS))
def test_regenerate_finds_a_recording_step_in_every_ci_job_of_the_engine(engine: str) -> None:
    assert {job for job, _ in census.recording_steps(CI, engine)} == set(census.ENGINE_JOBS[engine])


def _steps(job: str) -> List[Mapping[str, Any]]:
    return CI["jobs"][job]["steps"]


def _records(step: Mapping[str, Any]) -> bool:
    return "MATVIEW_CENSUS_DIR=" in str(step.get("run", ""))


@pytest.mark.parametrize("job", sorted(CENSUS_JOBS))
def test_ci_job_records_its_pool_and_checks_the_census_against_its_golden(job: str) -> None:
    # The recording is switched on from the step's script, in the one matrix cell that has a golden:
    # scripts/presubmit.py plans a workflow at plan time and has no value for runner.temp / github.workspace.
    recording = [s for s in _steps(job) if _records(s)]
    checks = [s for s in _steps(job) if "m4_census.py check" in str(s.get("run", ""))]
    assert recording and len(checks) >= 1, job
    for step in recording:
        assert "ci_parallel.py" in step["run"] and "scripts/census_site" in step["run"], step["name"]
        assert 'MATVIEW_CENSUS_DIR="$RUNNER_TEMP/m4-census"' in step["run"], step["name"]
        assert "MATVIEW_CENSUS_DIR" not in (step.get("env") or {}), step["name"]
    for check in checks:
        run = check["run"]
        assert f"--golden fixtures/m4_census/{CENSUS_JOBS[job]}.json" in run, check["name"]
        assert (ROOT / "fixtures" / "m4_census" / f"{CENSUS_JOBS[job]}.json").exists()
        assert '"$RUNNER_TEMP/m4-census"' in run
        # a golden is of one engine version: only that matrix cell records and checks it (an unchecked cell must not look checked)
        meta = census.load_golden(str(ROOT / "fixtures" / "m4_census" / f"{CENSUS_JOBS[job]}.json"))[0]
        native = {t.split("-", 1)[1] for t in meta["engine_versions"] if t != "sqlite" and not t.endswith("-offline")}
        if native:
            assert len(native) == 1 and f"== '{next(iter(native))}'" in check["if"], (check["name"], native)
            assert all(f"= '{next(iter(native))}' ]; then export" in r["run"] for r in recording)


def test_a_mutant_run_never_records_into_the_census(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # as the CI mutation shards run: the recording switch and sitecustomize directory are in the environment
    import mutation_testing

    site = str(ROOT / "scripts" / "census_site")
    other = str(tmp_path / "kept")
    monkeypatch.setenv(census.ENV_DIR, str(tmp_path / "must-not-be-used"))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([site, other]))
    out = mutation_testing._run(
        tmp_path,
        ["-c", "import os, sys; print(os.environ.get('MATVIEW_CENSUS_DIR'), os.environ.get('PYTHONPATH'), any('census_site' in str(getattr(m, '__file__', '')) for m in sys.modules.values()))"],
    )
    expected_pp = os.pathsep.join([str(tmp_path), str(tmp_path / "tests"), other])
    assert out.stdout.strip() == f"None {expected_pp} False", out.stdout
    monkeypatch.setenv("PYTHONPATH", site)
    out = mutation_testing._run(tmp_path, ["-c", "import os; print(os.environ.get('PYTHONPATH'))"])
    assert out.stdout.strip() == os.pathsep.join([str(tmp_path), str(tmp_path / "tests")])


# ---------------------------------------------------------------------------
# The differential, on every native target of the run
# ---------------------------------------------------------------------------

DIFF_VIEWS = {
    "v_cnt": "SELECT g, COUNT(*) AS c FROM t GROUP BY g",
    "v_mm": "SELECT g, MIN(v) AS lo, MAX(v) AS hi FROM t GROUP BY g",
    "v_pj": "SELECT t.id, d.name FROM t JOIN d ON t.g = d.g",
}
DIFF_STATEMENTS = (
    "INSERT INTO t (id, g, v, w, m) VALUES (1001, 3, 50, 1, NULL)",
    "INSERT INTO t (id, g, v, w, m) VALUES (1002, NULL, -5, 2, NULL)",
    "UPDATE t SET g = 7, v = v + 1 WHERE id % 4 = 0",
    "DELETE FROM t WHERE id % 5 = 0",
    "UPDATE d SET name = 'renamed' WHERE g = 1",
)


def _path(env: Env, name: str, tamper: Optional[str] = None) -> census.CompilePath:
    def register(view: str, select: str) -> Any:
        plan = env.register(ViewDef(view, select))
        if tamper == "empty-backing":  # a path whose stored result is wrong from the start
            quote = "`" if env.family == "mysql" else '"'
            env.execute(f"DELETE FROM {quote}{plan.backing_table_name}{quote}")
            env.commit()
        return plan

    return census.CompilePath(name, register)


@pytest.fixture
def diff_env(make_env, request: pytest.FixtureRequest) -> Env:  # noqa: F811  (the fixture, imported)
    return make_env(request.param, views=[])


@pytest.mark.parametrize("diff_env", _params(), indirect=True)
def test_differential_of_identical_paths_is_clean_and_runs_the_oracle_on_both(diff_env: Env) -> None:
    report = census.m4_differential(
        _path(diff_env, "old"), _path(diff_env, "new"),
        conn=diff_env.conn, views=DIFF_VIEWS, statements=DIFF_STATEMENTS,
    )
    assert report.ok and not report.regressions and not report.improvements and not report.changed
    assert report.oracle_checks == 2 * len(DIFF_VIEWS) * (1 + len(DIFF_STATEMENTS))


@pytest.mark.parametrize("diff_env", _params(), indirect=True)
def test_differential_compares_refusals_and_lets_crashes_through(diff_env: Env) -> None:
    from matview.engines import UnsupportedMaterializedViewError

    def path(name: str, refuses: bool, crashes: bool = False) -> census.CompilePath:
        inner = _path(diff_env, name).register

        def register(view: str, select: str) -> Any:
            if view.startswith("v_vol"):
                if crashes:
                    raise AttributeError("an internal error, not a refusal")
                if refuses:
                    raise UnsupportedMaterializedViewError("refused by this path")
            return inner(view, select)

        return census.CompilePath(name, register)

    views = {"v_vol": DIFF_VIEWS["v_cnt"], "v_cnt": DIFF_VIEWS["v_cnt"]}

    def run(old_refuses: bool, new_refuses: bool) -> census.DifferentialReport:
        return census.m4_differential(path("old", old_refuses), path("new", new_refuses), conn=diff_env.conn, views=views)

    both = run(True, True)
    assert both.views["v_vol"][0]["strategy"] == both.views["v_vol"][1]["strategy"] == "refused"
    assert both.ok and not both.changed and both.oracle_checks == 2  # only v_cnt has a materialized view to check
    assert run(False, True).regressions == ["v_vol"]  # support lost by the new path
    assert run(True, False).improvements == ["v_vol"] and run(True, False).ok
    with pytest.raises(AttributeError):  # a crash is neither a refusal nor a downgrade: it is not swallowed
        census.m4_differential(path("old", False), path("new", False, crashes=True), conn=diff_env.conn, views=views)


@pytest.mark.parametrize("diff_env", _params(), indirect=True)
def test_differential_reports_a_strategy_downgrade_that_the_oracle_cannot_see(diff_env: Env) -> None:
    downgrading = _path(diff_env, "new")
    register = downgrading.register

    def register_with_fault(view: str, select: str) -> Any:
        with _force_full_refresh("COUNT(*)"):
            return register(view, select)

    report = census.m4_differential(
        _path(diff_env, "old"), census.CompilePath("new", register_with_fault),
        conn=diff_env.conn, views=DIFF_VIEWS, statements=DIFF_STATEMENTS,
    )
    assert "v_cnt" in report.regressions and not report.ok
    # a full refresh is correct: the oracle passes on both paths, only the strategy census sees the loss
    assert report.oracle_failures == []


@pytest.mark.parametrize("diff_env", _params(), indirect=True)
def test_differential_reports_a_materialized_view_that_differs_from_the_live_view(diff_env: Env) -> None:
    report = census.m4_differential(
        _path(diff_env, "old"), _path(diff_env, "new", tamper="empty-backing"),
        conn=diff_env.conn, views=DIFF_VIEWS,
    )
    assert not report.ok and not report.regressions
    assert sorted(report.oracle_failures) == sorted(f"new: {v}_new after initial population" for v in DIFF_VIEWS)


# --------------------------------------------------------------------------
# Random names of generated schemas and tables must not make a run differ
# --------------------------------------------------------------------------


@given(
    prefix=st.from_regex(r"[a-z][a-z0-9]{0,5}", fullmatch=True),
    one=st.text("0123456789abcdef", min_size=6, max_size=16),
    other=st.text("0123456789abcdef", min_size=6, max_size=16),
)
def test_random_suffixes_of_generated_names_are_scrubbed(prefix: str, one: str, other: str) -> None:
    text = 'SELECT a FROM "{p}_{s}" JOIN {p}_{s}.own'
    assert census.scrub_random_names(text.format(p=prefix, s=one)) == census.scrub_random_names(text.format(p=prefix, s=other))


def test_scrubbing_leaves_names_without_a_random_suffix_alone() -> None:
    for text in ("SELECT deadbeef FROM t_12 WHERE x_abcde = 1", "orders_2024", "T_ABCDEF", "a b_c", "t_abcde", "t_" + "a" * 17):
        assert census.scrub_random_names(text) == text
    assert census.scrub_random_names("m1d_2ebab08a.own sa0_7beec9 bulk_rows_80b8191cc2") == "m1d_H.own sa0_H bulk_rows_H"


# --------------------------------------------------------------------------
# Recording never disturbs the test it observes; what it cannot describe is visible
# --------------------------------------------------------------------------


def test_a_failure_of_the_recording_never_replaces_the_callers_exception_or_result_and_fails_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _sqlite_manager()
    with _recording(tmp_path) as recorder:
        monkeypatch.setattr(recorder, "record", lambda *a, **k: 1 / 0)  # this test's recorder only: the process may be recorded too
        from matview import EngineLimitationError

        with pytest.raises(EngineLimitationError):  # the refusal of the view, not the ZeroDivisionError
            manager.register_view(f"CREATE VIEW v1 AS {VIEWS['v_random']};")
        assert manager.register_view(f"CREATE VIEW v2 AS {VIEWS['v_count']};").strategy.value == "algebraic_delta"
    errors = census.recorder_errors(str(tmp_path))
    assert len(errors) == 1 and errors[0].count("ZeroDivisionError") == 2
    for command in (["check", "--golden", str(tmp_path / "g.json")], ["regen", "--golden", str(tmp_path / "sqlite.json")]):
        (tmp_path / "x.jsonl").write_text("")
        with pytest.raises(SystemExit):  # the empty or failed recording is refused before the golden is read or written
            census.main([command[0], "--records", str(tmp_path), *command[1:]])


def test_an_exception_that_is_not_a_refusal_is_a_crash_that_ranks_below_a_refusal() -> None:
    from matview.engines import EngineLimitationError, StrictCompilationError, UnsupportedMaterializedViewError

    for refusal in (EngineLimitationError.__new__(EngineLimitationError), StrictCompilationError("x"), UnsupportedMaterializedViewError("x")):
        assert census.outcome_of_refusal(refusal)["strategy"] == "refused"
    crash = census.outcome_of_refusal(AttributeError("x"))
    assert crash["strategy"] == "crashed" and crash["refusal"] == "AttributeError"
    assert census.rank(crash) > census.rank({"strategy": "refused"})


def test_statements_that_create_no_table_are_ignored_and_only_untokenizable_text_is_unparsed() -> None:
    from types import SimpleNamespace

    def stored(*auxiliary: str) -> Dict[str, Any]:
        plan = SimpleNamespace(
            dialect=Dialect.SQLITE, backing_table_ddl="CREATE TABLE b (a INTEGER, c TEXT COLLATE NOCASE)",
            auxiliary_table_ddls=list(auxiliary),
        )
        return census._stored(plan)

    assert stored("CREATE TABLE x (k INTEGER PRIMARY KEY, n BIGINT NOT NULL)", "INSERT INTO x VALUES (1, 2)") == {
        "backing": "a INTEGER, c TEXT COLLATE NOCASE", "auxiliary": ["k INTEGER, n BIGINT"],
    }
    assert stored("INSERT INTO x VALUES (1, 2)")["auxiliary"] == []
    assert stored("CREATE TABLE y (a 'unterminated")["auxiliary"] == ["unparsed"]


def test_the_instrumented_compiler_keeps_its_signatures_and_nested_recorders_each_see_the_compile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import inspect

    from matview.compiler import IncrementalViewCompiler

    before = (inspect.signature(IncrementalViewCompiler.__init__), inspect.signature(IncrementalViewCompiler.compile))
    with _recording(tmp_path / "outer"), _recording(tmp_path / "inner"):
        assert (inspect.signature(IncrementalViewCompiler.__init__), inspect.signature(IncrementalViewCompiler.compile)) == before
        _sqlite_manager().register_view(f"CREATE VIEW v AS {VIEWS['v_count']};")
    for name in ("outer", "inner"):
        assert len(census.load_records(str(tmp_path / name))[0]) == 1, name
        assert census.recorder_errors(str(tmp_path / name)) == []

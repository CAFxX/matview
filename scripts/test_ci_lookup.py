#!/usr/bin/env python3
"""Offline, deterministic tests of scripts/ci_lookup.py and of how ci.yml uses it.

The lookup lets a push to master skip the heavy gate jobs, so the property that
matters is negative: NOTHING but the complete, consistent evidence may produce
``verified``. The positive case is a fake GitHub (routes served from dicts) and
a fake git, built to be consistent in every field the lookup reads; each test
then breaks exactly one thing (or, for the properties, arbitrary things) and
requires a rejection with a specific reason. The workflow tests execute the
real aggregator script of ci.yml against synthetic ``needs`` data.
"""
from __future__ import annotations

import copy
import datetime as dt
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import textwrap
import unittest
import urllib.error
from collections import Counter
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from unittest import mock

from hypothesis import HealthCheck, given, settings, strategies as st

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import ci_lookup as cl  # noqa: E402

REPO = "o/r"
TIP, BEFORE, HEAD, OTHER, MERGE = "a" * 40, "b" * 40, "c" * 40, "9" * 40, "1" * 40
TREE, GH_DIR, WF_DIR = "d" * 40, "e" * 40, "f" * 40
PR, CHECK_RUN, RUN = 7, 101, 202
NOW = dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.timezone.utc)
EXPECTED = Counter({"Classify changed paths": 1, "SQLite 3 (Python 3.11)": 1,
                    "PostgreSQL 15 (suites)": 1, "PostgreSQL 15 (modules)": 1})
MSG = "fix: something\n\nbody"


def _iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeApi:
    """Serves ``routes``; paginated ones (``paged``: path -> key or None) are sliced like GitHub."""

    def __init__(self, routes: Dict[str, Any], paged: Dict[str, Optional[str]]) -> None:
        self.routes, self.paged, self.calls = routes, paged, []
        self.fail: Optional[Callable[[str, int], None]] = None

    def get(self, path: str, params: Optional[Dict[str, str]] = None) -> Any:
        self.calls.append((path, dict(params or {})))
        if self.fail:
            self.fail(path, len(self.calls))
        if path not in self.routes:
            raise cl.Rejected(f"GET {path}: HTTP 404")
        body = copy.deepcopy(self.routes[path])
        if path not in self.paged:
            return body
        key, per, page = self.paged[path], int(params["per_page"]), int(params["page"])
        items = body if key is None else body[key]
        chunk = items[(page - 1) * per: page * per]
        return chunk if key is None else {"total_count": len(items), key: chunk}


class FakeGit:
    def __init__(self, head: str, trees: Dict[str, str], wf_dir: str, commits: List[cl.Commit]) -> None:
        self._head, self._trees, self._wf_dir, self._commits = head, trees, wf_dir, commits

    def head(self) -> str:
        return self._head

    def tree(self, rev: str) -> str:
        return self._trees[rev]

    def path_sha(self, rev: str, path: str) -> str:
        assert path == cl.WORKFLOW_DIR
        return self._wf_dir

    def commits_between(self, base: str, tip: str) -> List[cl.Commit]:
        assert (base, tip) == (BEFORE, TIP)
        return list(self._commits)


class World:
    """Every document the lookup reads, consistent with one another (the hit case)."""

    def __init__(self) -> None:
        pr_summary = {"number": PR, "merged_at": "2026-12-15T11:00:00Z", "merge_commit_sha": TIP}
        self.pulls_list: List[Dict[str, Any]] = [pr_summary]
        self.pr: Dict[str, Any] = {
            "number": PR, "merged": True, "state": "closed", "merge_commit_sha": TIP, "commits": 1,
            "base": {"ref": "master", "repo": {"full_name": REPO}},
            "head": {"sha": HEAD, "ref": "feature", "repo": {"full_name": REPO}},
        }
        self.pr_commits: List[Dict[str, Any]] = [{"sha": HEAD, "commit": {"message": MSG}}]
        self.landed: List[cl.Commit] = [cl.Commit(TIP, 1, MSG + "\n")]
        self.compare: Dict[str, Any] = {"status": "ahead", "behind_by": 0, "merge_base_commit": {"sha": BEFORE}}
        self.head_commit: Dict[str, Any] = {"tree": {"sha": TREE}}
        self.root_tree: Dict[str, Any] = {"tree": [{"path": "scripts", "type": "tree", "sha": OTHER},
                                                   {"path": ".github", "type": "tree", "sha": GH_DIR}]}
        self.gh_tree: Dict[str, Any] = {"tree": [{"path": "workflows", "type": "tree", "sha": WF_DIR}]}
        self.check_runs: List[Dict[str, Any]] = [{
            "id": CHECK_RUN, "name": "CI success", "head_sha": HEAD, "status": "completed", "conclusion": "success",
            "completed_at": _iso(NOW - dt.timedelta(hours=1)),
            "app": {"id": cl.GITHUB_ACTIONS_APP_ID, "slug": "github-actions"},
        }]
        self.job: Dict[str, Any] = {
            "id": CHECK_RUN, "name": "CI success", "head_sha": HEAD, "status": "completed", "conclusion": "success",
            "run_id": RUN, "run_attempt": 1,
        }
        self.run: Dict[str, Any] = {
            "id": RUN, "event": "pull_request", "path": ".github/workflows/ci.yml", "head_sha": HEAD,
            "status": "completed", "conclusion": "success", "run_attempt": 1, "head_branch": "feature",
            "repository": {"full_name": REPO}, "head_repository": {"full_name": REPO},
        }
        self.run_jobs: List[Dict[str, Any]] = (
            [{"name": "Documentation-only fast path", "conclusion": "skipped"},
             {"name": "Lint (ruff)", "conclusion": "failure"}]  # lint is not part of the gate
            + [{"name": n, "conclusion": "success"} for n in EXPECTED])
        _gate_job(self, "Classify changed paths")["steps"] = [
            {"name": "Set up job", "conclusion": "success"},
            {"name": f"Tested commit {MERGE} of PR {PR} on base master", "conclusion": "success"}]
        # The merge commit the PR run tested: head merged into master at that time.
        self.merge_commit: Dict[str, Any] = {"tree": {"sha": TREE}, "parents": [{"sha": BEFORE}, {"sha": HEAD}]}
        self.head, self.trees, self.wf_dir = TIP, {TIP: TREE}, WF_DIR
        self.ctx = cl.Context("push", "refs/heads/master", TIP, BEFORE, REPO, NOW)
        self.expected = EXPECTED

    def api(self) -> FakeApi:
        r = f"/repos/{REPO}"
        routes = {
            f"{r}/commits/{TIP}/pulls": self.pulls_list,
            f"{r}/pulls/{PR}": self.pr,
            f"{r}/pulls/{PR}/commits": self.pr_commits,
            f"{r}/compare/{BEFORE}...{HEAD}": self.compare,
            f"{r}/git/commits/{HEAD}": self.head_commit,
            f"{r}/git/commits/{MERGE}": self.merge_commit,
            f"{r}/git/trees/{TREE}": self.root_tree,
            f"{r}/git/trees/{GH_DIR}": self.gh_tree,
            f"{r}/commits/{HEAD}/check-runs": {"check_runs": self.check_runs},
            f"{r}/actions/jobs/{CHECK_RUN}": self.job,
            f"{r}/actions/runs/{RUN}": self.run,
            f"{r}/actions/runs/{RUN}/attempts/1/jobs": {"jobs": self.run_jobs},
        }
        paged = {f"{r}/commits/{TIP}/pulls": None, f"{r}/pulls/{PR}/commits": None,
                 f"{r}/commits/{HEAD}/check-runs": "check_runs", f"{r}/actions/runs/{RUN}/attempts/1/jobs": "jobs"}
        return FakeApi(routes, paged)

    def git(self) -> FakeGit:
        return FakeGit(self.head, self.trees, self.wf_dir, self.landed)

    def lookup(self, api: Optional[FakeApi] = None) -> cl.Verdict:
        return cl.lookup(self.ctx, api or self.api(), self.git(), lambda: self.expected)


class LookupTestCase(unittest.TestCase):
    def assertVerified(self, world: World) -> cl.Verdict:
        verdict = world.lookup()
        self.assertTrue(verdict.verified, verdict.reason)
        return verdict

    def assertRejected(self, world: World, fragment: str, api: Optional[FakeApi] = None) -> None:
        verdict = world.lookup(api)
        self.assertFalse(verdict.verified, "accepted a case that must fail closed")
        self.assertIn(fragment, verdict.reason)


def _check(w: World) -> Dict[str, Any]:
    return w.check_runs[0]


def _gate_job(w: World, name: str) -> Dict[str, Any]:
    return next(j for j in w.run_jobs if j["name"] == name)


def _tested_step(w: World) -> Dict[str, Any]:
    return _gate_job(w, "Classify changed paths")["steps"][1]


# Each fault: (case name, how to break the consistent world, a fragment of the reason).
def _set(obj: Callable[[World], Dict[str, Any]], key: str, value: Any) -> Callable[[World], None]:
    return lambda w: obj(w).__setitem__(key, value)


FAULTS: List[Any] = [
    # the event and the checkout
    ("pull_request event", lambda w: setattr(w, "ctx", cl.Context("pull_request", w.ctx.ref, TIP, BEFORE, REPO, NOW)), "not a push"),
    ("merge_group event", lambda w: setattr(w, "ctx", cl.Context("merge_group", w.ctx.ref, TIP, BEFORE, REPO, NOW)), "not a push"),
    ("workflow_dispatch event", lambda w: setattr(w, "ctx", cl.Context("workflow_dispatch", w.ctx.ref, TIP, BEFORE, REPO, NOW)), "not a push"),
    ("another branch", lambda w: setattr(w, "ctx", cl.Context("push", "refs/heads/main", TIP, BEFORE, REPO, NOW)), "refs/heads/master"),
    ("new branch push (zero before)", lambda w: setattr(w, "ctx", cl.Context("push", w.ctx.ref, TIP, "0" * 40, REPO, NOW)), "previous master tip"),
    ("before equals sha", lambda w: setattr(w, "ctx", cl.Context("push", w.ctx.ref, TIP, TIP, REPO, NOW)), "equals the pushed"),
    ("malformed repository", lambda w: setattr(w, "ctx", cl.Context("push", w.ctx.ref, TIP, BEFORE, "o/r/../x", NOW)), "malformed repository"),
    ("checkout is not the pushed commit", lambda w: setattr(w, "head", OTHER), "checkout"),
    # the PR
    ("no pull request", lambda w: w.pulls_list.clear(), "0 merged pull requests"),
    ("pull request merged elsewhere", _set(lambda w: w.pulls_list[0], "merge_commit_sha", OTHER), "0 merged pull requests"),
    ("open pull request", _set(lambda w: w.pulls_list[0], "merged_at", None), "0 merged pull requests"),
    ("two merged pull requests", lambda w: w.pulls_list.append({**w.pulls_list[0], "number": PR + 1}), "2 merged pull requests"),
    ("pull request not merged", _set(lambda w: w.pr, "merged", False), "not merged"),
    ("pull request not closed", _set(lambda w: w.pr, "state", "open"), "not merged"),
    ("pull request merge commit differs", _set(lambda w: w.pr, "merge_commit_sha", OTHER), "merge commit"),
    ("base is not master", lambda w: w.pr["base"].__setitem__("ref", "release"), "base is"),
    ("base repository differs", lambda w: w.pr["base"]["repo"].__setitem__("full_name", "x/y"), "base repository"),
    ("head from a fork", lambda w: w.pr["head"]["repo"].__setitem__("full_name", "fork/r"), "fork"),
    ("head repository deleted", lambda w: w.pr["head"].__setitem__("repo", None), "head repository"),
    ("head sha malformed", lambda w: w.pr["head"].__setitem__("sha", "HEAD"), "40-hex"),
    ("pr commit count is a bool", _set(lambda w: w.pr, "commits", True), "not a int"),
    # the commits that landed
    ("push lands an extra commit", lambda w: w.landed.insert(0, cl.Commit(OTHER, 1, "extra")), "lands 2 commits"),
    ("push lands fewer commits", lambda w: w.landed.clear(), "lands 0 commits"),
    ("landed message differs", lambda w: setattr(w, "landed", [cl.Commit(TIP, 1, "other message\n")]), "not the commits of"),
    ("merge commit in the range", lambda w: setattr(w, "landed", [cl.Commit(TIP, 2, MSG)]), "merge or root"),
    ("root commit in the range", lambda w: setattr(w, "landed", [cl.Commit(TIP, 0, MSG)]), "merge or root"),
    ("last pr commit is not the head", lambda w: w.pr_commits[0].__setitem__("sha", OTHER), "not the head"),
    ("pr commit list shorter than pr.commits", _set(lambda w: w.pr, "commits", 2), "commit list has"),
    # freshness and tree equality
    ("head behind the previous tip", _set(lambda w: w.compare, "behind_by", 1), "not up to date"),
    ("head diverged from the previous tip", _set(lambda w: w.compare, "status", "diverged"), "not up to date"),
    ("merge base is not the previous tip", lambda w: w.compare["merge_base_commit"].__setitem__("sha", OTHER), "merge base"),
    ("head tree differs from the pushed tree", lambda w: w.head_commit["tree"].__setitem__("sha", OTHER), "tree differs"),
    ("pushed tree differs from the head tree", lambda w: w.trees.__setitem__(TIP, OTHER), "tree differs"),
    ("workflow directory differs", lambda w: w.gh_tree["tree"][0].__setitem__("sha", OTHER), "workflow files"),
    ("head has no workflow directory", lambda w: w.gh_tree["tree"].clear(), "no .github/workflows"),
    ("workflow path is a blob", lambda w: w.gh_tree["tree"][0].__setitem__("type", "blob"), "no .github/workflows"),
    # the check run
    ("no check run", lambda w: w.check_runs.clear(), "0 `CI success`"),
    ("check run of another name", _set(_check, "name", "CI Success"), "0 `CI success`"),
    ("check run of another app id", lambda w: _check(w)["app"].__setitem__("id", 1), "0 `CI success`"),
    ("check run of another app slug", lambda w: _check(w)["app"].__setitem__("slug", "evil"), "0 `CI success`"),
    ("check run without an app", _set(_check, "app", None), "0 `CI success`"),
    ("two Actions check runs", lambda w: w.check_runs.append(copy.deepcopy(_check(w))), "2 `CI success`"),
    ("check run for another commit", _set(_check, "head_sha", OTHER), "another commit"),
    ("check run failed", _set(_check, "conclusion", "failure"), "did not succeed"),
    ("check run cancelled", _set(_check, "conclusion", "cancelled"), "did not succeed"),
    ("check run skipped", _set(_check, "conclusion", "skipped"), "did not succeed"),
    ("check run neutral", _set(_check, "conclusion", "neutral"), "did not succeed"),
    ("check run still running", _set(_check, "status", "in_progress"), "did not succeed"),
    ("check run too old", _set(_check, "completed_at", _iso(NOW - cl.WINDOW - dt.timedelta(seconds=1))), "policy window"),
    ("check run from the future", _set(_check, "completed_at", _iso(NOW + dt.timedelta(hours=1))), "policy window"),
    ("check run time malformed", _set(_check, "completed_at", "yesterday"), "malformed timestamp"),
    ("check run time without a zone", _set(_check, "completed_at", "2026-12-15T10:00:00"), "without a zone"),
    ("check run id is a string", _set(_check, "id", "101"), "not a int"),
    # the job and run behind it
    ("job of another name", _set(lambda w: w.job, "name", "Lint"), "aggregator job"),
    ("job of another commit", _set(lambda w: w.job, "head_sha", OTHER), "aggregator job"),
    ("job failed", _set(lambda w: w.job, "conclusion", "failure"), "aggregator job"),
    ("job id differs", _set(lambda w: w.job, "id", CHECK_RUN + 1), "aggregator job"),
    ("run is a push run", _set(lambda w: w.run, "event", "push"), "pull_request run"),
    ("run is a merge_group run", _set(lambda w: w.run, "event", "merge_group"), "pull_request run"),
    ("run is another workflow", _set(lambda w: w.run, "path", ".github/workflows/ci-deferred.yml"), "pull_request run"),
    ("run of another commit", _set(lambda w: w.run, "head_sha", OTHER), "latest attempt"),
    ("run failed", _set(lambda w: w.run, "conclusion", "failure"), "latest attempt"),
    ("job is a re-run", _set(lambda w: w.job, "run_attempt", 2), "re-run is not evidence"),
    ("run of another branch", _set(lambda w: w.run, "head_branch", "other"), "another branch"),
    # what the run really tested (the retarget attack: green on merge(H, other base))
    ("tested commit tree differs", lambda w: w.merge_commit["tree"].__setitem__("sha", OTHER), "tree the PR run tested"),
    ("tested commit has no head parent", lambda w: w.merge_commit.__setitem__("parents", [{"sha": BEFORE}, {"sha": OTHER}]), "as a parent"),
    ("tested against another base", lambda w: _tested_step(w).__setitem__("name", f"Tested commit {MERGE} of PR {PR} on base release"), "against base"),
    ("tested another pull request", lambda w: _tested_step(w).__setitem__("name", f"Tested commit {MERGE} of PR {PR + 1} on base master"), f"#{PR + 1}"),
    ("tested-commit step failed", _set(_tested_step, "conclusion", "failure"), "did not succeed"),
    ("tested-commit step skipped", _set(_tested_step, "conclusion", "skipped"), "did not succeed"),
    ("tested-commit step missing", lambda w: _gate_job(w, "Classify changed paths")["steps"].pop(), "0 tested-commit"),
    ("two tested-commit steps", lambda w: _gate_job(w, "Classify changed paths")["steps"].append(dict(_tested_step(w))), "2 tested-commit"),
    ("tested commit not hex", lambda w: _tested_step(w).__setitem__("name", f"Tested commit {'g' * 40} of PR {PR} on base master"), "0 tested-commit"),
    # the step name must be EXACTLY the evaluated template: nothing around it, nothing else counts
    *[(f"tested-commit name with {label}", (lambda w, make=make: _tested_step(w).__setitem__("name", make(f"Tested commit {MERGE} of PR {PR} on base master"))), "0 tested-commit")
      for label, make in (
          ("a prefix", lambda n: "Run " + n), ("a suffix", lambda n: n + " (retry)"), ("a trailing newline", lambda n: n + "\n"),
          ("a trailing space", lambda n: n + " "), ("a leading space", lambda n: " " + n),
          ("a doubled space", lambda n: n.replace("of PR", "of  PR")), ("a tab", lambda n: n.replace("commit ", "commit\t")),
          ("a second copy embedded", lambda n: n + " " + n.replace(MERGE, OTHER)), ("a longer base", lambda n: n + " branch"),
          ("uppercase hex", lambda n: n.replace(MERGE, "A" * 40)), ("a short sha", lambda n: n.replace(MERGE, "1" * 39)),
          ("a lower-case keyword", lambda n: n.replace("Tested", "tested")))],
    ("tested commit name unevaluated", lambda w: _tested_step(w).__setitem__("name", "Tested commit ${{ github.sha }} of PR 7 on base master"), "0 tested-commit"),
    ("run cancelled", _set(lambda w: w.run, "conclusion", "cancelled"), "latest attempt"),
    ("run re-attempted after the check", _set(lambda w: w.run, "run_attempt", 2), "latest attempt"),
    ("run of another repository", lambda w: w.run["repository"].__setitem__("full_name", "x/y"), "not of this repository"),
    ("run of a fork head", lambda w: w.run["head_repository"].__setitem__("full_name", "fork/r"), "not of this repository"),
    # the full path: documentation-only runs and unsuccessful gate jobs
    ("documentation-only path ran", _set(lambda w: _gate_job(w, "Documentation-only fast path"), "conclusion", "success"), "documentation-only"),
    ("documentation-only job absent", lambda w: w.run_jobs.remove(_gate_job(w, "Documentation-only fast path")), "documentation-only"),
    ("a gate job was skipped", _set(lambda w: _gate_job(w, "PostgreSQL 15 (suites)"), "conclusion", "skipped"), "PostgreSQL 15 (suites)"),
    ("a gate job failed", _set(lambda w: _gate_job(w, "SQLite 3 (Python 3.11)"), "conclusion", "failure"), "SQLite 3 (Python 3.11)"),
    ("a gate job was cancelled", _set(lambda w: _gate_job(w, "PostgreSQL 15 (modules)"), "conclusion", "cancelled"), "PostgreSQL 15 (modules)"),
    ("a gate job is missing", lambda w: w.run_jobs.remove(_gate_job(w, "PostgreSQL 15 (modules)")), "PostgreSQL 15 (modules)"),
    ("classify is missing", lambda w: w.run_jobs.remove(_gate_job(w, "Classify changed paths")), "0 classify jobs"),
    ("one cell of a repeated name is skipped", lambda w: (setattr(w, "expected", Counter({**EXPECTED, "SQLite 3 (Python 3.11)": 2})),
                                                      w.run_jobs.append({"name": "SQLite 3 (Python 3.11)", "conclusion": "skipped"})), "1 of 2"),
    ("two documentation-only jobs", lambda w: w.run_jobs.append({"name": "Documentation-only fast path", "conclusion": "skipped"}), "documentation-only"),
    ("nothing is expected", lambda w: setattr(w, "expected", Counter()), "no gate jobs"),
]


class TestEvidenceChecks(LookupTestCase):
    def test_the_consistent_world_is_verified_with_its_evidence(self) -> None:
        verdict = self.assertVerified(World())
        ev = verdict.evidence
        assert ev is not None
        self.assertEqual((ev.pr_number, ev.head_sha, ev.tree_sha, ev.check_run_id, ev.run_id),
                         (PR, HEAD, TREE, CHECK_RUN, RUN))
        self.assertEqual(ev.url, f"https://github.com/{REPO}/actions/runs/{RUN}/job/{CHECK_RUN}")
        for needle in (f"#{PR}", HEAD, str(CHECK_RUN), ev.url, TREE[:12]):
            self.assertIn(needle, ev.line())
        self.assertNotIn("\n", ev.line())

    def test_every_single_fault_fails_closed_with_its_own_reason(self) -> None:
        for name, fault, fragment in FAULTS:
            with self.subTest(fault=name):
                world = World()
                fault(world)
                self.assertRejected(world, fragment)

    def test_a_decoy_step_that_merely_contains_the_name_neither_counts_nor_breaks_the_exact_one(self) -> None:
        world = World()
        _gate_job(world, "Classify changed paths")["steps"].append(
            {"name": "Echo " + _tested_step(world)["name"], "conclusion": "success"})
        self.assertVerified(world)

    def test_a_gate_job_that_is_not_expected_is_not_required_and_a_failed_lint_does_not_matter(self) -> None:
        world = World()
        world.run_jobs.append({"name": "Some other job", "conclusion": "failure"})
        self.assertVerified(world)

    def test_the_documentation_only_run_of_a_real_pr_is_rejected(self) -> None:
        """Shape seen on GitHub for a docs-only PR: all six matrix jobs skipped, docs-only job green."""
        world = World()
        world.run_jobs[:] = [{"name": "Documentation-only fast path", "conclusion": "success"},
                             {"name": "Classify changed paths", "conclusion": "success"},
                             {"name": "SQLite 3 (Python ${{ matrix.python-version }})", "conclusion": "skipped"},
                             {"name": "matrix.label", "conclusion": "skipped"}]
        self.assertRejected(world, "documentation-only")

    def test_the_lookup_only_reads_through_the_api_it_was_given(self) -> None:
        world = World()
        api = world.api()
        world.lookup(api)
        self.assertTrue(all(p.startswith(f"/repos/{REPO}/") for p, _ in api.calls))
        self.assertLessEqual(len(api.calls), cl.MAX_REQUESTS)


class TestRetargetedPullRequest(LookupTestCase):
    """The review attack: CI is green on merge(H, X) for another base X; the PR is retargeted to
    master (no new run: `edited` is not a trigger); H contains master, so it merges with H's tree."""

    def test_a_run_that_tested_another_base_is_not_evidence_for_the_pushed_tree(self) -> None:
        world = World()
        world.merge_commit["tree"]["sha"] = OTHER  # merge(H, X) has X's content
        _tested_step(world)["name"] = f"Tested commit {MERGE} of PR {PR} on base release"
        self.assertRejected(world, "against base")
        # Even if the step name claimed master, the tested tree itself differs from what landed.
        _tested_step(world)["name"] = f"Tested commit {MERGE} of PR {PR} on base master"
        self.assertRejected(world, "tree the PR run tested")

    def test_everything_else_about_the_head_matches_so_only_the_tested_tree_decides(self) -> None:
        world = World()
        world.merge_commit["tree"]["sha"] = OTHER
        api = world.api()
        verdict = world.lookup(api)
        self.assertFalse(verdict.verified)
        self.assertTrue(any(p.endswith(f"/git/commits/{MERGE}") for p, _ in api.calls))
        self.assertEqual(world.head_commit["tree"]["sha"], world.trees[TIP])


class TestFailingTransport(LookupTestCase):
    def test_an_error_at_every_request_fails_closed(self) -> None:
        probe = World().api()
        World().lookup(probe)
        for index in range(1, len(probe.calls) + 1):
            for exc in (cl.Rejected("HTTP 403 rate limit"), cl.Rejected("HTTP 429"), TimeoutError("timed out"),
                        OSError("reset"), ValueError("bad json"), KeyError("k"), RuntimeError("boom")):
                with self.subTest(request=index, error=type(exc).__name__):
                    api = World().api()

                    def fail(_path: str, n: int, exc: Exception = exc, index: int = index) -> None:
                        if n == index:
                            raise exc

                    api.fail = fail
                    verdict = World().lookup(api)
                    self.assertFalse(verdict.verified)

    def test_the_expected_jobs_lookup_failing_fails_closed(self) -> None:
        world = World()

        def boom() -> Counter[str]:
            raise ImportError("no yaml")

        verdict = cl.lookup(world.ctx, world.api(), world.git(), boom)
        self.assertFalse(verdict.verified)
        self.assertIn("ImportError", verdict.reason)

    def test_git_failing_fails_closed(self) -> None:
        world = World()
        git = world.git()
        with mock.patch.object(git, "commits_between", side_effect=cl.Rejected("not an ancestor")):
            self.assertFalse(cl.lookup(world.ctx, world.api(), git, lambda: EXPECTED).verified)
        with mock.patch.object(git, "tree", side_effect=RuntimeError("no object")):
            self.assertFalse(cl.lookup(world.ctx, world.api(), git, lambda: EXPECTED).verified)

    def test_request_budget_is_bounded(self) -> None:
        with mock.patch.object(cl, "MAX_REQUESTS", 3):
            self.assertRejected(World(), "budget")


class TestMalformedJson(LookupTestCase):
    GARBAGE: List[Any] = [None, "text", 7, True, [], {}, [None], {"x": 1}, [[]], {"tree": "x"}, {"jobs": {}}, {"check_runs": 1}]

    def test_any_garbage_in_place_of_any_response_fails_closed(self) -> None:
        probe = World().api()
        World().lookup(probe)
        paths = list(dict.fromkeys(p for p, _ in probe.calls))
        for path in paths:
            for garbage in self.GARBAGE:
                with self.subTest(path=path.rsplit("/", 2)[-2:], garbage=repr(garbage)):
                    api = World().api()
                    api.routes[path] = garbage
                    self.assertFalse(World().lookup(api).verified)

    def test_fields_of_the_wrong_type_fail_closed(self) -> None:
        for name, fault in (
            ("check_runs not a list", lambda w: setattr(w, "check_runs", {})),
            ("pr.base null", lambda w: w.pr.__setitem__("base", None)),
            ("tree entries null", lambda w: w.root_tree.__setitem__("tree", None)),
            ("job conclusion missing", lambda w: w.run_jobs[0].pop("conclusion")),
            ("job name number", lambda w: w.run_jobs[0].__setitem__("name", 5)),
            ("pr commit message null", lambda w: w.pr_commits[0]["commit"].__setitem__("message", None)),
        ):
            with self.subTest(name):
                world = World()
                fault(world)
                self.assertFalse(world.lookup().verified)

    def test_a_keyed_listing_without_total_count_fails_closed(self) -> None:
        api = World().api()
        original = api.get

        def without_total(path: str, params: Optional[Dict[str, str]] = None) -> Any:
            body = original(path, params)
            if isinstance(body, dict):
                body.pop("total_count", None)
            return body

        api.get = without_total  # type: ignore[method-assign]
        self.assertRejected(World(), "total_count", api)


class TestPagination(LookupTestCase):
    def test_a_verified_case_spanning_many_pages(self) -> None:
        world = World()
        world.run_jobs.extend({"name": f"Extra {i}", "conclusion": "success"} for i in range(7))
        world.check_runs.extend({**_check(world), "id": 500 + i, "app": {"id": 1, "slug": "other"}} for i in range(5))
        with mock.patch.object(cl, "PER_PAGE", 2), mock.patch.object(cl, "MAX_PAGES", 10):
            api = world.api()
            self.assertVerified(world)
            world.lookup(api)
            self.assertGreater(max(int(p["page"]) for path, p in api.calls if "page" in p), 2)

    def test_the_wanted_item_only_on_a_late_page_is_found(self) -> None:
        world = World()
        world.check_runs[:0] = [{**_check(world), "id": 600 + i, "name": "other"} for i in range(4)]
        with mock.patch.object(cl, "PER_PAGE", 2):
            self.assertVerified(world)

    def test_more_pages_than_the_cap_fails_closed(self) -> None:
        world = World()
        world.run_jobs.extend({"name": f"Extra {i}", "conclusion": "success"} for i in range(20))
        with mock.patch.object(cl, "PER_PAGE", 2), mock.patch.object(cl, "MAX_PAGES", 3):
            self.assertRejected(world, "more than")

    def test_a_listing_that_disagrees_with_its_total_fails_closed(self) -> None:
        world = World()
        api = world.api()
        path = f"/repos/{REPO}/actions/runs/{RUN}/attempts/1/jobs"
        original = api.get

        def lying(p: str, params: Optional[Dict[str, str]] = None) -> Any:
            body = original(p, params)
            if p == path:
                body["total_count"] = body["total_count"] + 1
            return body

        api.get = lying  # type: ignore[method-assign]
        self.assertRejected(world, "total_count", api)


class TestWindow(LookupTestCase):
    def test_age_boundaries(self) -> None:
        for age, ok in ((dt.timedelta(0), True), (cl.WINDOW, True), (cl.WINDOW + dt.timedelta(seconds=1), False),
                        (-cl.CLOCK_SKEW, True), (-cl.CLOCK_SKEW - dt.timedelta(seconds=1), False)):
            with self.subTest(age=age):
                world = World()
                _check(world)["completed_at"] = _iso(NOW - age)
                self.assertEqual(world.lookup().verified, ok)

    @settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
    @given(st.integers(min_value=-30 * 86400, max_value=30 * 86400))
    def test_verified_exactly_inside_the_window(self, seconds: int) -> None:
        world = World()
        _check(world)["completed_at"] = _iso(NOW - dt.timedelta(seconds=seconds))
        inside = -cl.CLOCK_SKEW.total_seconds() <= seconds <= cl.WINDOW.total_seconds()
        self.assertEqual(world.lookup().verified, inside)


def _fault_group(name: str) -> str:
    """Faults that edit the same document can cancel each other out (a duplicated step, then the
    original renamed, leaves exactly one valid step; two check runs, then one renamed, likewise),
    so the composition property draws at most one fault per group."""
    if "tested" in name and name not in ("tested commit tree differs", "tested commit has no head parent"):
        return "tested-commit step"
    if name.startswith("check run") or name == "two Actions check runs":
        return "check run"
    if "documentation-only" in name:
        return "documentation-only job"
    return name


_FAULT_GROUPS = [_fault_group(name) for name, _, _ in FAULTS]


class TestProperties(LookupTestCase):
    JSON = st.recursive(
        st.none() | st.booleans() | st.integers() | st.text(max_size=8),
        lambda kids: st.lists(kids, max_size=3) | st.dictionaries(st.text(max_size=6), kids, max_size=3),
        max_leaves=6)

    @settings(max_examples=150, deadline=None)
    @given(st.data())
    def test_any_nonempty_set_of_faults_is_never_verified(self, data: st.DataObject) -> None:
        names = data.draw(st.sets(st.sampled_from(range(len(FAULTS))), min_size=1, max_size=4)
                          .filter(lambda picked: len({_FAULT_GROUPS[i] for i in picked}) == len(picked)))
        world = World()
        for index in sorted(names):
            try:
                FAULTS[index][1](world)
            except (IndexError, KeyError, StopIteration, ValueError, AttributeError, TypeError):
                pass  # an earlier fault already removed what this one edits; the world is still broken
        self.assertFalse(world.lookup().verified)

    @settings(max_examples=120, deadline=None)
    @given(st.data())
    def test_arbitrary_json_for_one_response_is_never_verified_and_never_raises(self, data: st.DataObject) -> None:
        probe = World().api()
        World().lookup(probe)
        path = data.draw(st.sampled_from(sorted({p for p, _ in probe.calls})))
        api = World().api()
        api.routes[path] = data.draw(self.JSON)
        self.assertFalse(World().lookup(api).verified)

    @settings(max_examples=100, deadline=None)
    @given(st.data())
    def test_a_different_sha_anywhere_in_the_chain_is_never_verified(self, data: st.DataObject) -> None:
        sha = st.text(alphabet="0123456789abcdef", min_size=40, max_size=40).filter(lambda s: s not in (HEAD, TIP, TREE, BEFORE))
        world = World()
        target = data.draw(st.sampled_from(["head_tree", "tip_tree", "check_head", "job_head", "run_head", "pr_head", "merge"]))
        value = data.draw(sha)
        if target == "head_tree":
            world.head_commit["tree"]["sha"] = value
        elif target == "tip_tree":
            world.trees[TIP] = value
        elif target == "check_head":
            _check(world)["head_sha"] = value
        elif target == "job_head":
            world.job["head_sha"] = value
        elif target == "run_head":
            world.run["head_sha"] = value
        elif target == "pr_head":
            world.pr["head"]["sha"] = value
        else:
            world.pr["merge_commit_sha"] = value
        self.assertFalse(world.lookup().verified)


class TestMain(unittest.TestCase):
    def _run(self, world: World, expected: Any = None, env_extra: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        with tempfile.TemporaryDirectory() as tmp:
            out, summary = Path(tmp, "out"), Path(tmp, "summary")
            env = {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/master", "GITHUB_SHA": TIP,
                   "PUSH_BEFORE": BEFORE, "GITHUB_REPOSITORY": REPO, "GITHUB_OUTPUT": str(out),
                   "GITHUB_STEP_SUMMARY": str(summary), **(env_extra or {})}
            stdout = io.StringIO()
            with redirect_stdout(stdout), mock.patch.object(
                    cl, "expected_gate_jobs", expected or (lambda _p: world.expected)):
                code = cl.main(env, api=world.api(), git=world.git(), now=NOW, root=REPO_ROOT)
            outputs = dict(line.split("=", 1) for line in (out.read_text().splitlines() if out.exists() else []))
            return {"code": code, "outputs": outputs, "stdout": stdout.getvalue(),
                    "summary": summary.read_text() if summary.exists() else ""}

    def test_a_hit_publishes_the_verdict_and_its_evidence(self) -> None:
        got = self._run(World())
        self.assertEqual(got["code"], 0)
        self.assertEqual(got["outputs"]["tree_verified"], "true")
        for text in (got["outputs"]["tree_evidence"], got["summary"], got["stdout"]):
            for needle in (f"#{PR}", HEAD, str(CHECK_RUN)):
                self.assertIn(needle, text)

    def test_a_miss_publishes_only_false_and_exits_zero(self) -> None:
        world = World()
        _check(world)["conclusion"] = "failure"
        got = self._run(world)
        self.assertEqual((got["code"], got["outputs"]), (0, {"tree_verified": "false"}))
        self.assertIn("full matrix runs", got["stdout"])

    def test_an_unexpected_error_fails_closed_and_still_exits_zero(self) -> None:
        def boom(_p: Any) -> Counter[str]:
            raise RuntimeError("boom")

        got = self._run(World(), expected=boom)
        self.assertEqual((got["code"], got["outputs"]), (0, {"tree_verified": "false"}))
        self.assertIn("RuntimeError", got["stdout"])

    def test_missing_environment_fails_closed(self) -> None:
        for drop in ("GITHUB_SHA", "PUSH_BEFORE", "GITHUB_REPOSITORY", "GITHUB_EVENT_NAME", "GITHUB_REF"):
            with self.subTest(drop=drop):
                got = self._run(World(), env_extra={drop: ""})
                self.assertEqual(got["outputs"], {"tree_verified": "false"})

    def test_without_a_token_the_real_api_is_not_even_tried(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch("urllib.request.urlopen") as urlopen:
            out = Path(tmp, "out")
            env = {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/master", "GITHUB_SHA": TIP,
                   "PUSH_BEFORE": BEFORE, "GITHUB_REPOSITORY": REPO, "GITHUB_OUTPUT": str(out)}
            with redirect_stdout(io.StringIO()):
                cl.main(env, git=World().git(), now=NOW, root=REPO_ROOT)
            urlopen.assert_not_called()
            self.assertEqual(out.read_text(), "tree_verified=false\n")


class TestHttpApi(unittest.TestCase):
    def _get(self, **urlopen_kw: Any) -> Any:
        with mock.patch("urllib.request.urlopen", **urlopen_kw) as urlopen:
            try:
                return cl.HttpApi("tok", "https://api.example").get("/p", {"a": "b c"}), urlopen
            except cl.Rejected as exc:
                return exc, urlopen

    def test_request_shape_and_decoding(self) -> None:
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = b'{"x": [1]}'
        body, urlopen = self._get(return_value=resp)
        self.assertEqual(body, {"x": [1]})
        req = urlopen.call_args.args[0]
        self.assertEqual(req.full_url, "https://api.example/p?a=b+c")
        self.assertEqual(req.get_header("Authorization"), "Bearer tok")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], cl.API_TIMEOUT_S)

    def test_every_transport_failure_is_a_rejection(self) -> None:
        errors = [urllib.error.HTTPError("u", 403, "rate limit exceeded", {}, io.BytesIO()),  # type: ignore[arg-type]
                  urllib.error.HTTPError("u", 429, "slow down", {}, io.BytesIO()),  # type: ignore[arg-type]
                  urllib.error.HTTPError("u", 502, "bad gateway", {}, io.BytesIO()),  # type: ignore[arg-type]
                  urllib.error.URLError("dns"), socket.timeout("t"), TimeoutError("t"), ConnectionResetError("r")]
        for exc in errors:
            with self.subTest(error=repr(exc)):
                got, _ = self._get(side_effect=exc)
                self.assertIsInstance(got, cl.Rejected)

    def test_malformed_bodies_are_rejections(self) -> None:
        for raw in (b"", b"{", b"not json", b"\xff\xfe", b'{"a": '):
            with self.subTest(raw=raw):
                resp = mock.MagicMock()
                resp.__enter__.return_value.read.return_value = raw
                got, _ = self._get(return_value=resp)
                self.assertIsInstance(got, cl.Rejected)

    def test_no_token_no_request(self) -> None:
        with mock.patch("urllib.request.urlopen") as urlopen:
            with self.assertRaises(cl.Rejected):
                cl.HttpApi("").get("/p")
            urlopen.assert_not_called()


class TestSubprocessGit(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}

        def git(*args: str) -> str:
            return subprocess.run(["git", *args], cwd=cls.root, env=env, capture_output=True, text=True, check=True).stdout.strip()

        git("init", "-q", "-b", "master")
        (cls.root / ".github" / "workflows").mkdir(parents=True)
        (cls.root / ".github" / "workflows" / "ci.yml").write_text("a: 1\n")
        git("add", "-A")
        git("commit", "-qm", "base")
        cls.base = git("rev-parse", "HEAD")
        for i in (1, 2):
            (cls.root / f"f{i}").write_text(str(i))
            git("add", "-A")
            git("commit", "-qm", f"change {i}\n\nbody {i}")
        cls.tip = git("rev-parse", "HEAD")
        git("checkout", "-q", "-b", "side", cls.base)
        (cls.root / "s").write_text("s")
        git("add", "-A")
        git("commit", "-qm", "side")
        git("merge", "-q", "--no-ff", "-m", "merge master", "master")
        cls.merge = git("rev-parse", "HEAD")
        cls.git = cl.SubprocessGit(cls.root)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_head_tree_and_path(self) -> None:
        self.assertEqual(self.git.head(), self.merge)
        self.assertRegex(self.git.tree(self.tip), r"^[0-9a-f]{40}$")
        self.assertNotEqual(self.git.tree(self.tip), self.git.tree(self.base))
        self.assertRegex(self.git.path_sha(self.tip, ".github/workflows"), r"^[0-9a-f]{40}$")
        self.assertEqual(self.git.path_sha(self.tip, ".github/workflows"), self.git.path_sha(self.base, ".github/workflows"))
        with self.assertRaises(cl.Rejected):
            self.git.path_sha(self.tip, "missing/dir")

    def test_commits_between_lists_oldest_first_with_exact_messages(self) -> None:
        commits = self.git.commits_between(self.base, self.tip)
        self.assertEqual([c.message.rstrip() for c in commits], ["change 1\n\nbody 1", "change 2\n\nbody 2"])
        self.assertEqual([c.parent_count for c in commits], [1, 1])
        self.assertEqual(commits[-1].sha, self.tip)
        self.assertEqual(self.git.commits_between(self.tip, self.tip), [])

    def test_merge_commits_are_visible_and_non_ancestors_rejected(self) -> None:
        self.assertEqual(self.git.commits_between(self.tip, self.merge)[-1].parent_count, 2)
        with self.assertRaises(cl.Rejected):
            self.git.commits_between(self.merge, self.tip)  # merge is not an ancestor of tip
        with self.assertRaises(cl.Rejected):
            self.git.commits_between("0" * 39 + "1", self.tip)  # unknown commit
        with self.assertRaises(cl.Rejected):
            self.git.commits_between("--all", self.tip)  # never an option


class TestWorkflowWiring(unittest.TestCase):
    """ci.yml uses the lookup only as designed, and its aggregator cannot be satisfied by skipped jobs alone."""

    @classmethod
    def setUpClass(cls) -> None:
        import yaml  # noqa: PLC0415 - PyYAML is a dev requirement of the jobs that run this file
        cls.wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text())
        run = cls.wf["jobs"]["ci-success"]["steps"][0]["run"]
        cls.aggregator = textwrap.dedent(re.search(r"<<'PY'\n(.*?)\n\s*PY\s*$", run, re.S).group(1))  # type: ignore[union-attr]
        cls.needs: List[str] = list(cls.wf["jobs"]["ci-success"]["needs"])
        cls.gates = [j for j in cls.needs if j not in ("classify", "docs-only", "lint")]

    def aggregate(self, results: Dict[str, str], outputs: Dict[str, str], event: str = "push") -> subprocess.CompletedProcess[str]:
        needs = {j: {"result": results.get(j, "success"), "outputs": {}} for j in self.needs}
        needs["classify"]["outputs"] = outputs
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "NEEDS_JSON": json.dumps(needs), "GITHUB_EVENT_NAME": event,
                   "GITHUB_STEP_SUMMARY": str(Path(tmp, "s"))}
            return subprocess.run([sys.executable, "-c", self.aggregator], env=env, capture_output=True, text=True)

    def skipped(self) -> Dict[str, str]:
        return {**{j: "skipped" for j in self.gates}, "docs-only": "skipped"}

    def test_gate_jobs_skip_exactly_on_docs_only_or_a_verified_tree(self) -> None:
        for job in self.gates:
            self.assertEqual(
                self.wf["jobs"][job]["if"],
                "needs.classify.outputs.docs_only != 'true' && needs.classify.outputs.tree_verified != 'true'", job)
        self.assertEqual(self.wf["jobs"]["docs-only"]["if"], "needs.classify.outputs.docs_only == 'true'")
        for job in self.gates + ["docs-only"]:
            self.assertEqual(self.wf["jobs"][job]["needs"], "classify", job)
        self.assertNotIn("if", self.wf["jobs"]["lint"])  # lint runs on every path
        self.assertNotIn("needs", self.wf["jobs"]["lint"])

    def test_only_the_lookup_step_sets_the_verified_outputs_and_only_on_a_master_push(self) -> None:
        classify = self.wf["jobs"]["classify"]
        self.assertEqual(set(classify["outputs"]), {"docs_only", "tree_verified", "tree_evidence"})
        self.assertEqual(classify["outputs"]["tree_verified"], "${{ steps.lookup.outputs.tree_verified }}")
        self.assertEqual(classify["outputs"]["tree_evidence"], "${{ steps.lookup.outputs.tree_evidence }}")
        steps = classify["steps"]
        lookup = [s for s in steps if s.get("id") == "lookup"]
        self.assertEqual(len(lookup), 1)
        self.assertIn("scripts/ci_lookup.py", lookup[0]["run"])
        push_master = "github.event_name == 'push' && github.ref == 'refs/heads/master'"
        for step in steps[2:]:
            self.assertEqual(step["if"], push_master, step["name"])
            self.assertTrue(step["continue-on-error"], step["name"])
        self.assertIn("pyyaml==", lookup[0]["run"])  # exact pin: the lookup runs with a token
        self.assertEqual(lookup[0]["env"]["PUSH_BEFORE"], "${{ github.event.before }}")
        self.assertEqual(steps[0]["id"], "paths")
        for other, job in self.wf["jobs"].items():
            if other != "classify":
                self.assertNotIn("steps.lookup", json.dumps(job), other)

    def test_the_pull_request_run_names_the_commit_it_tests(self) -> None:
        """The lookup trusts this step name: its shape, condition and the job it lives in are pinned."""
        classify = self.wf["jobs"]["classify"]
        self.assertEqual(classify["name"], cl.CLASSIFY_JOB_NAME)
        step = classify["steps"][1]
        self.assertEqual(step["if"], "github.event_name == 'pull_request'")
        evaluated = (step["name"].replace("${{ github.sha }}", MERGE)
                     .replace("${{ github.event.pull_request.number }}", str(PR))
                     .replace("${{ github.event.pull_request.base.ref }}", "master"))
        self.assertIsNotNone(cl._TESTED_STEP_RE.fullmatch(evaluated), evaluated)
        self.assertNotIn("${{", evaluated)

    def test_a_verified_tree_with_evidence_on_a_push_passes_and_prints_the_evidence(self) -> None:
        done = self.aggregate(self.skipped(), {"docs_only": "false", "tree_verified": "true", "tree_evidence": "EVIDENCE-LINE"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("EVIDENCE-LINE", done.stdout)

    def test_skipped_gate_jobs_are_not_enough_on_their_own(self) -> None:
        verified = {"docs_only": "false", "tree_verified": "true", "tree_evidence": "e"}
        cases = {
            "no lookup output at all": ({"docs_only": "false"}, "push"),
            "verified false": ({"docs_only": "false", "tree_verified": "false", "tree_evidence": "e"}, "push"),
            "verified without evidence": ({"docs_only": "false", "tree_verified": "true"}, "push"),
            "verified with empty evidence": ({"docs_only": "false", "tree_verified": "true", "tree_evidence": ""}, "push"),
            "evidence without verified": ({"docs_only": "false", "tree_evidence": "e"}, "push"),
            "verified spelled loosely": ({"docs_only": "false", "tree_verified": "True", "tree_evidence": "e"}, "push"),
            "verified on a pull_request": (verified, "pull_request"),
            "verified on a merge_group": (verified, "merge_group"),
            "verified on workflow_dispatch": (verified, "workflow_dispatch"),
            "verified and docs_only": ({**verified, "docs_only": "true"}, "push"),
        }
        for name, (outputs, event) in cases.items():
            with self.subTest(name):
                self.assertNotEqual(self.aggregate(self.skipped(), outputs, event).returncode, 0)

    def test_a_verified_tree_still_requires_classify(self) -> None:
        verified = {"docs_only": "false", "tree_verified": "true", "tree_evidence": "e"}
        for result in ("failure", "cancelled", "skipped"):
            self.assertNotEqual(self.aggregate({**self.skipped(), "classify": result}, verified).returncode, 0, result)

    def test_the_ordinary_paths_are_unchanged(self) -> None:
        full = {"docs_only": "false"}
        self.assertEqual(self.aggregate({}, full).returncode, 0)
        for job in ["classify", "lint", *self.gates]:
            self.assertNotEqual(self.aggregate({job: "failure"}, full).returncode, 0, job)
            self.assertNotEqual(self.aggregate({job: "skipped"}, full).returncode, 0, job)
        docs = {"docs_only": "true"}
        self.assertEqual(self.aggregate(self.skipped() | {"docs-only": "success"}, docs).returncode, 0)
        self.assertNotEqual(self.aggregate(self.skipped(), docs).returncode, 0)
        verified = {"docs_only": "false", "tree_verified": "true", "tree_evidence": "e"}
        for result in ("failure", "cancelled", "skipped"):  # lint is required on the short paths too
            self.assertNotEqual(self.aggregate(self.skipped() | {"docs-only": "success", "lint": result}, docs).returncode, 0, result)
            self.assertNotEqual(self.aggregate(self.skipped() | {"lint": result}, verified).returncode, 0, result)

    @settings(max_examples=80, deadline=None)
    @given(
        results=st.fixed_dictionaries({j: st.sampled_from(["success", "failure", "skipped", "cancelled"])
                                       for j in ["classify", "docs-only", "lint", "sqlite", "sqlite-mutation", "sqlite-compat",
                                                 "postgres", "mysql", "mysql-compat"]}),
        outputs=st.fixed_dictionaries({}, optional={
            "docs_only": st.sampled_from(["true", "false", "", "True"]),
            "tree_verified": st.sampled_from(["true", "false", "", "1", "True"]),
            "tree_evidence": st.sampled_from(["", "e"])}),
        event=st.sampled_from(["push", "pull_request", "merge_group", "workflow_dispatch"]),
    )
    def test_property_the_aggregator_accepts_only_what_the_gate_policy_allows(
            self, results: Dict[str, str], outputs: Dict[str, str], event: str) -> None:
        self.assertEqual(sorted(results), sorted(self.needs))
        done = self.aggregate(results, outputs, event)
        docs = outputs.get("docs_only") == "true"
        verified = outputs.get("tree_verified") == "true"
        proven = verified and bool(outputs.get("tree_evidence")) and event == "push" and not docs
        if verified and not proven:
            wanted = False
        elif docs:
            wanted = results["classify"] == results["docs-only"] == results["lint"] == "success"
        elif verified:
            wanted = results["classify"] == results["lint"] == "success"
        else:
            wanted = all(results[j] == "success" for j in ["classify", "lint", *self.gates])
        self.assertEqual(done.returncode == 0, wanted, (results, outputs, event, done.stdout))
        if done.returncode == 0 and any(results[j] != "success" for j in self.gates):
            self.assertTrue(docs or proven, "gate jobs not green and no skip policy applies")

    def test_expected_job_names_follow_the_workflow_itself(self) -> None:
        names = cl.expected_gate_jobs(REPO_ROOT / ".github" / "workflows" / "ci.yml")
        self.assertEqual(names["Classify changed paths"], 1)
        self.assertNotIn("CI success", names)
        self.assertNotIn("Documentation-only fast path", names)
        for template_free in ("SQLite 3 (Python 3.11)", "SQLite 3 (Python 3.15)"):
            self.assertEqual(names[template_free], 1)
        self.assertFalse([n for n in names if "${{" in n or n.startswith("matrix.")], "unevaluated job name")
        self.assertGreaterEqual(sum(names.values()), 1 + len(self.gates))
        # every gate job contributes at least one cell
        for job in self.gates:
            prefix = str(self.wf["jobs"][job]["name"]).split("${{")[0].strip()
            self.assertTrue(prefix == "" or any(n.startswith(prefix) for n in names), job)


if __name__ == "__main__":
    unittest.main()

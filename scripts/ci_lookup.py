#!/usr/bin/env python3
"""Decide whether a push to master may reuse an already verified CI result.

A rebase-only merge of an up-to-date pull request puts the PR's commits on
master with new SHAs but the SAME TREE. The full matrix on that push repeats,
byte for byte, what the PR's own run already proved. This script proves that
from GitHub's API and git alone and, only if every proof below holds, tells the
`classify` job to skip the heavy gate jobs (outputs ``tree_verified=true`` and
``tree_evidence``). In every other case, and on ANY error, it reports
``tree_verified=false`` and the full matrix runs exactly as before: the lookup
fails closed.

Proofs (all must hold; each failure is one specific reason):

 1. The event is a push to refs/heads/master of this repository, the checkout
    is the pushed commit, and the previous master tip is a known ancestor.
 2. Exactly one merged PR is associated with the tip, its merge commit is the
    tip, its base is master of this repository and its head is a branch of
    this repository (no fork).
 3. The commits between the previous tip and the new tip are exactly the PR's
    commits (same count, same messages, same order, no merge commits), and the
    PR head H is up to date with the previous tip (strict freshness).
 4. The git TREE of H equals the tree of the tip, and the workflow directory of
    H equals the tip's (implied by 4; asserted explicitly).
 5. H carries exactly one check run named `CI success` created by the GitHub
    Actions app (app id, not just the name), completed with conclusion
    success, no older than the policy window.
 6. That check run is the job of a run of THIS workflow file for the
    `pull_request` event on H (the PR's head branch), first attempt only
    (a pass on a re-run is never evidence), completed with success, whose jobs
    list shows the documentation-only job skipped and EVERY gate job of the
    workflow (the names are derived from the workflow itself) successful: the
    full path, not the documentation-only fast path.
 7. The commit the run REALLY tested is the merge commit GitHub builds for a
    pull_request run (`github.sha`: the head merged into the PR's base at that
    time), which a classify step names. It must be a commit of the PR number
    and base master, with H as a parent, and its tree must equal the tip's. A
    run proves nothing about a tree it did not test: a PR retargeted from
    another base to master keeps a green run of merge(H, other base).

Trust assumptions (CONTRIBUTING.md "CI organization"): branch protection requires up-to-date
branches and linear history, master only moves forward, and the GitHub API and
Actions app are honest. Nothing here weakens the checks a pull request runs.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Sequence

TRUNK_REF = "refs/heads/master"
TRUNK = "master"
REQUIRED_CHECK_NAME = "CI success"
WORKFLOW_PATH = ".github/workflows/ci.yml"
WORKFLOW_DIR = ".github/workflows"
DOCS_ONLY_JOB_NAME = "Documentation-only fast path"
CLASSIFY_JOB_NAME = "Classify changed paths"
# The step ci.yml's classify job names after the commit a pull_request run
# tests (github.sha); step names are readable from the jobs API.
_TESTED_STEP_RE = re.compile(r"Tested commit ([0-9a-f]{40}) of PR ([0-9]+) on base (\S+)")
# GitHub Actions' own app (https://api.github.com/apps/github-actions). Matching
# the id, not only the name or slug, is what stops another app from posting a
# green check named `CI success`.
GITHUB_ACTIONS_APP_ID = 15368
GITHUB_ACTIONS_APP_SLUG = "github-actions"
WINDOW = dt.timedelta(days=14)
CLOCK_SKEW = dt.timedelta(minutes=5)
API_TIMEOUT_S = 20
GIT_TIMEOUT_S = 60
PER_PAGE = 100
MAX_PAGES = 5
MAX_REQUESTS = 60

_SHA_RE = re.compile(r"[0-9a-f]{40}")
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_ZERO_SHA = "0" * 40


class Rejected(Exception):
    """A proof does not hold (or could not be checked): run the full matrix."""


# --------------------------------------------------------------------------
# Boundaries: GitHub's API and git, as narrow protocols (faked in the tests)
# --------------------------------------------------------------------------

class Api(Protocol):
    def get(self, path: str, params: Optional[Mapping[str, str]] = None) -> Any:
        """GET a JSON document; raise Rejected on any transport or decoding error."""
        ...


@dataclasses.dataclass(frozen=True)
class Commit:
    sha: str
    parent_count: int
    message: str


class Git(Protocol):
    def head(self) -> str: ...
    def tree(self, rev: str) -> str: ...
    def path_sha(self, rev: str, path: str) -> str: ...
    def commits_between(self, base: str, tip: str) -> List[Commit]:
        """Commits of base..tip, oldest first; raise Rejected unless base is an ancestor of tip."""
        ...


@dataclasses.dataclass(frozen=True)
class Context:
    event_name: str
    ref: str
    sha: str
    before: str
    repository: str
    now: dt.datetime


@dataclasses.dataclass(frozen=True)
class Evidence:
    pr_number: int
    head_sha: str
    tree_sha: str
    check_run_id: int
    run_id: int
    completed_at: str
    url: str

    def line(self) -> str:
        return (f"tree {self.tree_sha[:12]} equals the tree of PR #{self.pr_number} head {self.head_sha}; "
                f"`{REQUIRED_CHECK_NAME}` check run {self.check_run_id} (run {self.run_id}) succeeded on the full "
                f"matrix at {self.completed_at}: {self.url}")


@dataclasses.dataclass(frozen=True)
class Verdict:
    evidence: Optional[Evidence]
    reason: str

    @property
    def verified(self) -> bool:
        return self.evidence is not None


# --------------------------------------------------------------------------
# Parsing at the boundary: untrusted JSON into checked values
# --------------------------------------------------------------------------

def _need(cond: bool, reason: str) -> None:
    if not cond:
        raise Rejected(reason)


def _obj(value: Any, what: str) -> Dict[str, Any]:
    _need(isinstance(value, dict), f"{what}: expected a JSON object")
    return value


def _list(value: Any, what: str) -> List[Any]:
    _need(isinstance(value, list), f"{what}: expected a JSON array")
    return value


def _field(obj: Mapping[str, Any], key: str, kind: type, what: str) -> Any:
    value = obj.get(key)
    # bool is an int subclass: never accept it where a number is meant.
    ok = isinstance(value, kind) and not (kind is int and isinstance(value, bool))
    _need(ok, f"{what}: field {key!r} is missing or not a {kind.__name__}")
    return value


def _sha(value: Any, what: str) -> str:
    _need(isinstance(value, str) and _SHA_RE.fullmatch(value) is not None and value != _ZERO_SHA,
          f"{what}: not a 40-hex commit id")
    return value


def _time(value: Any, what: str) -> dt.datetime:
    _need(isinstance(value, str), f"{what}: missing timestamp")
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise Rejected(f"{what}: malformed timestamp") from None
    _need(parsed.tzinfo is not None, f"{what}: timestamp without a zone")
    return parsed


def _repo_name(obj: Any, what: str) -> str:
    return _field(_obj(obj, what), "full_name", str, what)


class _Budget:
    """Bound on the API calls of one lookup."""

    def __init__(self, api: Api) -> None:
        self._api = api
        self._left = MAX_REQUESTS

    def get(self, path: str, params: Optional[Mapping[str, str]] = None) -> Any:
        _need(self._left > 0, "request budget exhausted")
        self._left -= 1
        return self._api.get(path, params)

    def pages(self, path: str, key: Optional[str], params: Optional[Mapping[str, str]] = None) -> List[Any]:
        """Every item of a paginated listing (a bare array, or the array under
        ``key`` next to ``total_count``); Rejected if it does not fit MAX_PAGES
        or the listing is not complete."""
        items: List[Any] = []
        total: Optional[int] = None
        for page in range(1, MAX_PAGES + 1):
            body = self.get(path, {**(params or {}), "per_page": str(PER_PAGE), "page": str(page)})
            if key is None:
                chunk = _list(body, path)
            else:
                body = _obj(body, path)
                chunk = _list(body.get(key), f"{path}: {key}")
                total = _field(body, "total_count", int, path)
            items.extend(chunk)
            if len(chunk) < PER_PAGE:
                break
        else:
            raise Rejected(f"{path}: more than {MAX_PAGES * PER_PAGE} items")
        _need(total is None or total == len(items), f"{path}: total_count {total} != {len(items)} items listed")
        return items


# --------------------------------------------------------------------------
# The proofs
# --------------------------------------------------------------------------

def _check_context(ctx: Context) -> None:
    _need(ctx.event_name == "push", f"event is {ctx.event_name!r}, not a push")
    _need(ctx.ref == TRUNK_REF, f"ref is {ctx.ref!r}, not {TRUNK_REF}")
    _need(_REPO_RE.fullmatch(ctx.repository) is not None, "malformed repository name")
    _sha(ctx.sha, "pushed commit")
    _sha(ctx.before, "previous master tip")
    _need(ctx.before != ctx.sha, "previous tip equals the pushed commit")


def _merged_pr(api: _Budget, ctx: Context) -> Dict[str, Any]:
    repo = ctx.repository
    listed = api.pages(f"/repos/{repo}/commits/{ctx.sha}/pulls", None)
    numbers = []
    for entry in listed:
        entry = _obj(entry, "associated pull request")
        if entry.get("merged_at") is not None and entry.get("merge_commit_sha") == ctx.sha:
            numbers.append(_field(entry, "number", int, "associated pull request"))
    _need(len(numbers) == 1, f"{len(numbers)} merged pull requests have the pushed commit as their merge commit")
    pr = _obj(api.get(f"/repos/{repo}/pulls/{numbers[0]}"), "pull request")
    where = f"pull request #{numbers[0]}"
    _need(_field(pr, "number", int, where) == numbers[0], f"{where}: number mismatch")
    _need(pr.get("merged") is True and pr.get("state") == "closed", f"{where} is not merged")
    _need(pr.get("merge_commit_sha") == ctx.sha, f"{where}: its merge commit is not the pushed commit")
    base = _obj(pr.get("base"), f"{where} base")
    _need(base.get("ref") == TRUNK, f"{where}: base is {base.get('ref')!r}, not {TRUNK}")
    _need(_repo_name(base.get("repo"), f"{where} base repo") == repo, f"{where}: base repository differs")
    head = _obj(pr.get("head"), f"{where} head")
    head_repo = head.get("repo")
    _need(head_repo is not None, f"{where}: head repository is gone (fork?)")
    _need(_repo_name(head_repo, f"{where} head repo") == repo, f"{where}: head is from a fork")
    _sha(head.get("sha"), f"{where} head")
    _field(head, "ref", str, f"{where} head")
    _need(_field(pr, "commits", int, where) >= 1, f"{where}: no commits")
    return pr


def _same_commits(api: _Budget, ctx: Context, git: Git, pr: Dict[str, Any]) -> None:
    where = f"pull request #{pr['number']}"
    landed = git.commits_between(ctx.before, ctx.sha)
    _need(all(c.parent_count == 1 for c in landed), "the pushed range contains a merge or root commit")
    listed = api.pages(f"/repos/{ctx.repository}/pulls/{pr['number']}/commits", None)
    _need(len(listed) == pr["commits"], f"{where}: commit list has {len(listed)} of {pr['commits']} commits")
    _need(len(landed) == len(listed),
          f"the push lands {len(landed)} commits, {where} has {len(listed)}")
    entries = [_obj(e, f"{where} commit") for e in listed]
    _need(_sha(entries[-1].get("sha"), where) == pr["head"]["sha"], f"{where}: the last listed commit is not the head")
    messages = [_field(_obj(e.get("commit"), where), "message", str, where).rstrip() for e in entries]
    _need([c.message.rstrip() for c in landed] == messages, f"the pushed commits are not the commits of {where}")


def _fresh_and_identical(api: _Budget, ctx: Context, git: Git, pr: Dict[str, Any], tip_tree: str) -> None:
    repo, head = ctx.repository, pr["head"]["sha"]
    cmp = _obj(api.get(f"/repos/{repo}/compare/{ctx.before}...{head}", {"per_page": "1"}), "compare")
    _need(cmp.get("status") in ("ahead", "identical") and cmp.get("behind_by") == 0,
          "the PR head does not contain the previous master tip (not up to date)")
    _need(_sha(_obj(cmp.get("merge_base_commit"), "compare").get("sha"), "compare merge base") == ctx.before,
          "the merge base of the PR head and the previous master tip is not the previous tip")
    head_tree = _field(_obj(_obj(api.get(f"/repos/{repo}/git/commits/{head}"), "head commit").get("tree"),
                            "head commit tree"), "sha", str, "head commit tree")
    _need(_sha(head_tree, "head tree") == tip_tree, "the PR head tree differs from the pushed tree")
    # Implied by the tree equality above; asserted on its own so that the
    # claim "same workflow files" does not rest on one comparison.
    walk = head_tree
    for part in WORKFLOW_DIR.split("/"):
        entries = _list(_obj(api.get(f"/repos/{repo}/git/trees/{walk}"), "tree").get("tree"), "tree entries")
        found = [e for e in entries if isinstance(e, dict) and e.get("path") == part and e.get("type") == "tree"]
        _need(len(found) == 1, f"the PR head has no {WORKFLOW_DIR} directory")
        walk = _sha(found[0].get("sha"), "workflow directory")
    _need(walk == git.path_sha(ctx.sha, WORKFLOW_DIR), "the workflow files of the PR head differ from the pushed tip")


def _success_check_run(api: _Budget, ctx: Context, head: str) -> Dict[str, Any]:
    runs = api.pages(f"/repos/{ctx.repository}/commits/{head}/check-runs", "check_runs",
                     {"check_name": REQUIRED_CHECK_NAME, "filter": "latest"})
    ours = []
    for run in runs:
        run = _obj(run, "check run")
        app = run.get("app")
        if (run.get("name") == REQUIRED_CHECK_NAME and isinstance(app, dict)
                and app.get("id") == GITHUB_ACTIONS_APP_ID and app.get("slug") == GITHUB_ACTIONS_APP_SLUG):
            ours.append(run)
    _need(len(ours) == 1, f"{len(ours)} `{REQUIRED_CHECK_NAME}` check runs by the GitHub Actions app on the PR head")
    run = ours[0]
    _field(run, "id", int, "check run")
    _need(run.get("head_sha") == head, "check run is for another commit")
    _need(run.get("status") == "completed" and run.get("conclusion") == "success",
          f"`{REQUIRED_CHECK_NAME}` did not succeed (status {run.get('status')!r}, conclusion {run.get('conclusion')!r})")
    done = _time(run.get("completed_at"), "check run completed_at")
    age = ctx.now - done
    _need(-CLOCK_SKEW <= age <= WINDOW, f"check run completed {age} ago, outside the {WINDOW} policy window")
    return run


def _tested_commit(entries: List[Dict[str, Any]], pr_number: int) -> str:
    """The commit the run tested, from the (single) successful `Tested commit` step of classify."""
    classify = [e for e in entries if e.get("name") == CLASSIFY_JOB_NAME]
    _need(len(classify) == 1, f"{len(classify)} classify jobs in the PR run")
    steps = _list(classify[0].get("steps"), "classify steps")
    found = []
    for step in steps:
        step = _obj(step, "classify step")
        match = _TESTED_STEP_RE.fullmatch(str(step.get("name")))
        if match:
            _need(step.get("conclusion") == "success", "the tested-commit step did not succeed")
            found.append(match)
    _need(len(found) == 1, f"{len(found)} tested-commit steps in the PR run")
    sha, number, base = found[0].groups()
    _need(int(number) == pr_number, f"the run tested PR #{number}, not #{pr_number}")
    _need(base == TRUNK, f"the run tested the PR against base {base!r}, not {TRUNK}")
    return _sha(sha, "tested commit")


def _full_path_run(api: _Budget, ctx: Context, pr: Dict[str, Any], tip_tree: str, check_run: Dict[str, Any],
                   expected_jobs: Callable[[], Counter[str]]) -> int:
    repo, head = ctx.repository, pr["head"]["sha"]
    job = _obj(api.get(f"/repos/{repo}/actions/jobs/{check_run['id']}"), "job")
    _need(job.get("id") == check_run["id"] and job.get("name") == REQUIRED_CHECK_NAME
          and job.get("head_sha") == head and job.get("status") == "completed" and job.get("conclusion") == "success",
          "the check run is not the successful aggregator job of the PR head")
    run_id = _field(job, "run_id", int, "job")
    attempt = _field(job, "run_attempt", int, "job")
    # A pass on a re-run is never evidence (flaky tests are bugs, not noise).
    _need(attempt == 1, f"the run is attempt {attempt}: a re-run is not evidence")
    run = _obj(api.get(f"/repos/{repo}/actions/runs/{run_id}"), "workflow run")
    _need(run.get("id") == run_id and run.get("event") == "pull_request" and run.get("path") == WORKFLOW_PATH,
          "the run is not a pull_request run of the CI workflow")
    _need(run.get("head_sha") == head and run.get("status") == "completed" and run.get("conclusion") == "success"
          and run.get("run_attempt") == attempt, "the run is not the completed, successful, latest attempt on the PR head")
    _need(run.get("head_branch") == pr["head"]["ref"], "the run is of another branch than the PR head")
    _need(_repo_name(run.get("repository"), "run repository") == repo
          and _repo_name(run.get("head_repository"), "run head repository") == repo, "the run is not of this repository")
    jobs = api.pages(f"/repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs")
    outcome: Dict[str, Counter[str]] = {}
    for entry in jobs:
        entry = _obj(entry, "run job")
        name = _field(entry, "name", str, "run job")
        outcome.setdefault(name, Counter())[str(entry.get("conclusion"))] += 1
    _need(outcome.get(DOCS_ONLY_JOB_NAME) == Counter({"skipped": 1}),
          "the run took the documentation-only fast path (or its job list is unexpected)")
    tested = _tested_commit([e for e in jobs if isinstance(e, dict)], pr["number"])
    merge = _obj(api.get(f"/repos/{repo}/git/commits/{tested}"), "tested commit")
    parents = [_obj(p, "tested commit parent").get("sha") for p in _list(merge.get("parents"), "tested commit parents")]
    _need(head in parents, "the tested commit does not have the PR head as a parent")
    tested_tree = _field(_obj(merge.get("tree"), "tested commit tree"), "sha", str, "tested commit tree")
    _need(_sha(tested_tree, "tested tree") == tip_tree, "the tree the PR run tested differs from the pushed tree")
    expected = expected_jobs()
    _need(bool(expected), "no gate jobs are expected")
    for name, count in sorted(expected.items()):
        done = outcome.get(name, Counter())["success"]
        _need(done >= count, f"gate job {name!r}: {done} of {count} succeeded in the PR run")
    return run_id


def verify(ctx: Context, api: Api, git: Git, expected_jobs: Callable[[], Counter[str]]) -> Evidence:
    """Return the evidence that the pushed tree was verified, or raise Rejected."""
    _check_context(ctx)
    _need(git.head() == ctx.sha, "the checkout is not the pushed commit")
    tip_tree = _sha(git.tree(ctx.sha), "pushed tree")
    budget = _Budget(api)
    pr = _merged_pr(budget, ctx)
    _same_commits(budget, ctx, git, pr)
    _fresh_and_identical(budget, ctx, git, pr, tip_tree)
    head = pr["head"]["sha"]
    check_run = _success_check_run(budget, ctx, head)
    run_id = _full_path_run(budget, ctx, pr, tip_tree, check_run, expected_jobs)
    return Evidence(
        pr_number=pr["number"], head_sha=head, tree_sha=tip_tree, check_run_id=check_run["id"], run_id=run_id,
        completed_at=check_run["completed_at"],
        url=f"https://github.com/{ctx.repository}/actions/runs/{run_id}/job/{check_run['id']}",
    )


def lookup(ctx: Context, api: Api, git: Git, expected_jobs: Callable[[], Counter[str]]) -> Verdict:
    """verify(), failing closed: any exception at all is a rejection."""
    try:
        return Verdict(verify(ctx, api, git, expected_jobs), "tree verified")
    except Rejected as exc:
        return Verdict(None, str(exc))
    except Exception as exc:
        return Verdict(None, f"unexpected {type(exc).__name__}: {exc}")


# --------------------------------------------------------------------------
# Real boundaries
# --------------------------------------------------------------------------

class HttpApi:
    def __init__(self, token: str, base_url: str = "https://api.github.com", timeout: float = API_TIMEOUT_S) -> None:
        self._token, self._base, self._timeout = token, base_url.rstrip("/"), timeout

    def get(self, path: str, params: Optional[Mapping[str, str]] = None) -> Any:
        _need(bool(self._token), "no API token")
        query = "?" + urllib.parse.urlencode(params) if params else ""
        req = urllib.request.Request(self._base + path + query, headers={
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ci-lookup",
        })
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            exc.close()
            raise Rejected(f"GET {path}: HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise Rejected(f"GET {path}: {type(exc).__name__}") from None


class SubprocessGit:
    def __init__(self, cwd: Path) -> None:
        self._cwd = cwd

    def _run(self, *args: str, ok: Sequence[int] = (0,)) -> subprocess.CompletedProcess[str]:
        done = subprocess.run(["git", *args], cwd=self._cwd, capture_output=True, text=True,
                              timeout=GIT_TIMEOUT_S, check=False)
        _need(done.returncode in ok, f"git {args[0]} failed ({done.returncode})")
        return done

    def head(self) -> str:
        return self._run("rev-parse", "HEAD").stdout.strip()

    def tree(self, rev: str) -> str:
        return self._run("rev-parse", f"{_sha(rev, 'revision')}^{{tree}}").stdout.strip()

    def path_sha(self, rev: str, path: str) -> str:
        return self._run("rev-parse", f"{_sha(rev, 'revision')}:{path}").stdout.strip()

    def commits_between(self, base: str, tip: str) -> List[Commit]:
        _sha(base, "base")
        _sha(tip, "tip")
        # Exit status 1 means "not an ancestor"; an unknown commit exits 128.
        _need(self._run("merge-base", "--is-ancestor", base, tip, ok=(0, 1)).returncode == 0,
              "the previous master tip is not an ancestor of the pushed commit")
        log = self._run("log", "-z", "--reverse", "--format=%H%n%P%n%B", f"{base}..{tip}").stdout
        commits = []
        for record in filter(None, log.split("\0")):
            sha, parents, message = (record.split("\n", 2) + ["", ""])[:3]
            commits.append(Commit(sha, len(parents.split()), message))
        return commits


def expected_gate_jobs(workflow_path: Path) -> Counter[str]:
    """Display names of the jobs the full path of the workflow must have run:
    `classify` and every cell of every required gate job (derived by the same
    code that mirrors the workflow for scripts/presubmit.py)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import presubmit

    workflow = presubmit.parse_workflow_text(workflow_path.read_text(encoding="utf-8"))
    _, full = presubmit.extract_required_jobs(workflow)
    names: Counter[str] = Counter({str(workflow["jobs"]["classify"]["name"]): 1})
    for job in presubmit.build_jobs(workflow, [j for j in full if j != "classify"]):
        names[job.name] += 1
    return names


def _one_line(text: str, limit: int = 300) -> str:
    return " ".join(text.split())[:limit]


def main(env: Optional[Mapping[str, str]] = None, api: Optional[Api] = None, git: Optional[Git] = None,
         now: Optional[dt.datetime] = None, root: Optional[Path] = None) -> int:
    """Always exits 0: a failed lookup is a normal outcome (`tree_verified=false`)."""
    env = os.environ if env is None else env
    root = root or Path(__file__).resolve().parent.parent
    try:
        ctx = Context(
            event_name=env.get("GITHUB_EVENT_NAME", ""), ref=env.get("GITHUB_REF", ""), sha=env.get("GITHUB_SHA", ""),
            before=env.get("PUSH_BEFORE", ""), repository=env.get("GITHUB_REPOSITORY", ""),
            now=now or dt.datetime.now(dt.timezone.utc),
        )
        api = api or HttpApi(env.get("GH_TOKEN", ""), env.get("GITHUB_API_URL", "https://api.github.com"))
        verdict = lookup(ctx, api, git or SubprocessGit(root),
                         lambda: expected_gate_jobs(root / WORKFLOW_PATH))
    except Exception as exc:
        verdict = Verdict(None, f"unexpected {type(exc).__name__}: {exc}")
    evidence = verdict.evidence
    summary = (f"Tree lookup: {evidence.line()}\nThe heavy gate jobs are skipped on this push." if evidence
               else f"Tree lookup: no reusable verification ({_one_line(verdict.reason)}). The full matrix runs.")
    print(summary)
    if env.get("GITHUB_OUTPUT"):
        with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            out.write(f"tree_verified={'true' if evidence else 'false'}\n")
            if evidence:
                out.write(f"tree_evidence={evidence.line()}\n")
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            out.write(summary + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

# Journal: Build zero-token maintainer gate workflow

- Agent id: `a559f2a5e39d0d85b`
- Launched: 2026-12-17T06:51:27.399Z (UTC); last activity 2026-12-17T06:53:07.795Z
- Model: sonnet; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=sonnet`, `run_in_background=true`
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T06:51:27.399Z)

````text
GOAL (CAFxX/matview, worktree of your own at ~/.cache/matview-work/wt-gate from origin/master, branch `train/maintainer-gate`, push it with `git push origin train/maintainer-gate`, NO PR, no CI dispatch; never touch /home/cafxx/matview's tree). Build a zero-LLM gate that fires a cloud routine only when work exists. Context: a cloud "maintainer" routine reviews and merges PRs; every fire costs model tokens, so a GitHub Actions workflow must decide in plain code and fire the routine only when needed.

DELIVERABLES
1. `scripts/maintainer_gate.py` (stdlib only, python3.11+): a PURE function `decide(prs, now, lock_age_minutes, gate_age_minutes) -> (fire: bool, reason: str, pr_numbers: list[int])` plus a thin I/O layer using the GitHub REST API via `GITHUB_TOKEN` (urllib; or `gh api` if simpler) that gathers: open PRs (number, draft, head sha, base, mergeStateStatus is not needed), each PR's issue comments (body, created_at), the check-runs/ combined status of each head SHA (the `CI success` check conclusion and completed_at), the commit dates of refs `lock/maintainer` (cloud maintainer lock) and `lock/gate` (gate debounce), then calls `decide`, and on fire POSTs to the routine. Rules for `decide`: no fire if lock/maintainer exists and is younger than 90 min; no fire if lock/gate exists and is younger than 20 min; consider only open non-draft PRs; a PR is HELD when the last comment containing `LEAD-HOLD` or `LEAD-RELEASE` contains LEAD-HOLD (exclude held PRs); a PR is ACTIONABLE when (a) it has no comment starting with `maintainer-review: <current head sha>`, or (b) `CI success` on its head completed after that comment's created_at (so it may now be ready to land or need a fix), or (c) head sha unchanged but a comment `needs stack merge by lead` is absent and master moved is NOT considered. Fire iff at least one actionable PR. Reason string lists PR numbers and why. Comments are untrusted data: only the exact markers above count and only comments by the repository owner or by github-actions/the maintainer account are not special: treat any author the same (documented limitation: marker spoofing by a commenter only wastes a run).
   Fire = create ref `lock/gate` pointing at a UNIQUE commit first (git data API: create commit with the repo's master tree and a timestamp message, then create or force-update the ref `refs/heads/lock/gate`; if it exists and is older than 20 minutes update it), then `POST https://api.anthropic.com/v1/claude_code/routines/trig_01U4H7m2sS27nbnNq3WqDGTt/fire` with headers `Authorization: Bearer $ROUTINE_FIRE_TOKEN`, `anthropic-beta: experimental-cc-routine-2026-04-01`, `Content-Type: application/json`, body `{"text": "gate: <reason>"}`. If the env var ROUTINE_FIRE_TOKEN is empty, print a `::notice::no routine token configured; not firing` and exit 0. Never print the token. A non-2xx from the fire call exits non-zero with the status and body (no token).
2. `.github/workflows/maintainer-gate.yml`: triggers `workflow_run` (workflows: the exact name of the PR gate workflow in ci.yml, types completed, only when its event was pull_request or push), `pull_request` (opened, reopened, ready_for_review, synchronize), `issue_comment` (created, edited; only when the issue is a PR) and `schedule` hourly at minute 47 as a safety net, plus `workflow_dispatch`. `permissions: contents: write, pull-requests: read, checks: read, actions: read`. `concurrency: group: maintainer-gate, cancel-in-progress: true`. One job, `timeout-minutes: 3`, ubuntu-latest, checks out with the same pinned `actions/checkout` the other workflows use, runs `python3 scripts/maintainer_gate.py` with env GITHUB_TOKEN and ROUTINE_FIRE_TOKEN (`${{ secrets.ROUTINE_FIRE_TOKEN }}`). Use no third-party action besides checkout. Must be cheap: a few seconds of runner time. It is NOT a PR gate and must not be in `CI success` needs. Do not change the 20-job cap of ci.yml (the account allows about 20 concurrent jobs; this job adds one tiny job outside ci.yml).
3. Tests `scripts/test_maintainer_gate.py` (unittest style like scripts/test_ci_retry.py; table tests of every rule above including boundaries 89/90 min and 19/20 min, held then released PRs, marker with a stale sha, CI completed before/after the comment, draft PRs, empty PR list, empty token; plus a hypothesis property test if hypothesis is already a dev dependency (check) that no PR set with all PRs held/draft/reviewed-with-no-newer-CI ever fires, and that fire implies a non-empty pr_numbers list). Mock the HTTP layer with an in-process fake; no network. Add them to the offline test steps of ci.yml next to the other scripts tests (`python3 scripts/test_ci_retry.py` style) WITHOUT adding a job; update whatever test pins the workflow set or the presubmit expectations (scripts/test_presubmit.py, the p2 CI matrix verification) only if they fail, and keep their strictness.
4. Docs: one short paragraph in CONTRIBUTING.md (or the file that documents CI) describing the gate, the secret `ROUTINE_FIRE_TOKEN`, the markers LEAD-HOLD/LEAD-RELEASE and `maintainer-review: <sha>`, and that without the secret nothing fires.

HARD RULES: ~/.claude/CLAUDE.md applies (concise; delete before add; tests never tautological: the tests must fail if a rule in `decide` is changed, show this by mutating each rule once and recording that a test fails; no sleeps; fast). AGENTS.md applies: never parse SQL with regexes (irrelevant here), no weakening of CI gates, no force-push, no push to master or other branches. Commit message ends with the lines `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>` and `Claude-Session: https://claude.ai/code/session_013hkWpA66GGXMMCT1ncuQv6`. Shared compute: nothing heavy; do not start containers; run only the new tests, ruff, pyright (if configured for scripts), actionlint if installed (else `python -c 'import yaml'` parse), the presubmit self-test (scripts/test_presubmit.py) and the p2 workflow verification test. Remove your worktree after pushing. Use context-mode `ctx_execute` for long outputs.

REPORT (<=6 lines, only when finished or blocked): pushed SHA, files and net size, mutation check result (which rule mutations were caught), gate durations, anything not run.
````

## Harness notice (2026-12-17T06:53:07.795Z, verbatim)

````text
[Request interrupted by user]
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x4, mcp__plugin_context-mode_context-mode__ctx_execute x2, Write x2.

## Final report

None: no hand-back is recorded in the transcript for this run (the run was interrupted or still in progress when the transcript was saved).

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

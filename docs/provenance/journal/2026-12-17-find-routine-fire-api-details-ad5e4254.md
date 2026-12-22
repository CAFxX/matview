# Journal: Find routine fire API details

- Agent id: `ad5e4254b7bf9b30d`
- Launched: 2026-12-17T06:50:22.099Z (UTC); last activity 2026-12-17T06:50:42.804Z
- Model: sonnet; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=claude-code-guide`, `model=sonnet`, `run_in_background=None`
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T06:50:22.099Z)

````text
Answer from the official Claude Code docs (code.claude.com / docs.claude.com), in <=12 lines, with doc URLs: for Claude Code cloud scheduled tasks / "routines" (claude.ai/code/routines): (1) can a routine be fired from outside via an HTTP API trigger (endpoint URL, auth header, request body, response), and how/where is its per-routine token created (UI only or API)? (2) what GitHub event triggers can fire a routine (exact event names; is there any for workflow_run / check_suite / CI completion)? (3) is there a documented way to make a scheduled routine skip a run without starting a model session, or a concurrency/overlap setting (does a new fire start while a previous run of the same routine is still active)? (4) any rate or run caps per day. Only report what the docs state; say 'not documented' otherwise.
````

## Final report 1 (verbatim, handed back 2026-12-17T06:50:42.580Z)

````text
Source for everything below: https://code.claude.com/docs/en/routines.md (research preview). API reference: https://platform.claude.com/docs/en/api/claude-code/routines-fire. I did not read the API reference page itself.

1. **API trigger: yes.**
   - Request: `POST https://api.anthropic.com/v1/claude_code/routines/trig_<id>/fire`. Headers: `Authorization: Bearer sk-ant-oat01-...`, `anthropic-beta: experimental-cc-routine-2026-04-01`, and `Content-Type: application/json`.
   - Body: optional `{"text": "..."}`. It is freeform and not parsed. It reaches the routine wrapped in a `<routine-fire-payload>` block marked as untrusted. The saved prompt must reference the payload explicitly for the routine to act on it.
   - Response: `{"type":"routine_fire","claude_code_session_id":"session_...","claude_code_session_url":"https://claude.ai/code/session_..."}`.
   - Token: one per routine, scoped to that routine only. It is shown once. It is created on the web only: Edit scheduled task > Trigger row "+" > API > Generate token. The doc says "You can't add an API trigger or manage its token from the CLI." Regenerate and Delete token are in the same panel. Whether there is a REST API for token creation is not documented. The doc says `/fire` is for claude.ai users only and not part of the Claude Platform API.

2. **GitHub triggers.** The doc names three event categories: Pull request (example action `pull_request.opened`; "opened, closed, assigned, labeled, synchronized, or otherwise updated"), Release (created, published, edited, deleted), and Issue (opened, edited, closed, reopened, labeled, assigned, etc.). It does not give exact event names beyond that example. There is nothing for workflow_run, check_suite, check_run or CI completion. PR filters are author, title, body, base branch, head branch, labels, is-draft and is-merged, with operators including matches regex. Each event starts an independent session. The Claude GitHub App must be installed on the repo. The CLI can attach a GitHub trigger to an existing task (v2.1.225 or later).

3. **Skip or overlap.**
   - A way to skip a scheduled run without starting a model session is not documented. There is only an on/off switch to pause the whole task.
   - A per-routine concurrency or overlap setting is not documented, and so is the question of whether a new fire starts while a previous run of the same routine is still active.
   - The only related text is the history warning "You were at the limit for tasks Claude can work on at the same time", where the run does not start and the next scheduled run proceeds. That is an account or organization-wide concurrent-task limit, not per routine.
   - The doc says a missing or expired GitHub connection makes scheduled runs skip for up to 72 hours, after which the task turns off.
   - Schedule limits: cron expressions that run more than once per hour are rejected, so hourly is the minimum. Runs exactly on the hour can start several minutes late.

4. **Caps.** All are hourly, with no overage:
   - Scheduled runs: 100/hour per account. Over the limit, the run waits.
   - Run now, API fires and one-off re-runs: 30/hour per routine, one count shared by all three. Over the limit, the action fails.
   - Run now and one-off re-runs: 100/hour per account.
   - API fires: 100/hour per account, counted separately from Run now.
   - GitHub events: per-task and per-account hourly caps, with the numbers not documented. Events over the cap are dropped.
   - No per-day cap is documented. Runs also draw down subscription usage, and without usage credits they are rejected once the usage window is exhausted.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x3, WebFetch x1, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

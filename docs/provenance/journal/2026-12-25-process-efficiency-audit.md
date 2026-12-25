# Journal: scheduled process-efficiency audit, 2026-12-25

## Brief

Scheduled task "matview process-efficiency auditor" (cloud routine), fired 2026-12-25 09:27 UTC.
The stored prompt has two parts: the owner's global standing rules (the owner's `~/.claude/CLAUDE.md`,
recorded as identical in decision 0010; not repeated here) and the TASK section. TASK summary of the
binding parts (the full stored prompt is in the scheduled task, not in the repository): read AGENTS.md,
README.md, CONTRIBUTING.md, TODO.md, TODO-DONE.md, every periodic report (also on `periodic/*`
branches) and docs/provenance; measure flow, backlog, quality of changes, CI and compute, agent process,
periodic tasks and a completeness model with commands; evaluate the previous report's tweaks; rank at
most 5 tweaks and apply text/config ones as one commit each on `periodic/process-efficiency-2026-12-25`
(patches for .github/scripts/matview/tests, prompt changes as proposed text); one report of at most 220
lines; no PR, no merge, no force-push, push only that branch.

PROVENANCE MISSING: the verbatim TASK text is not stored in the repository; the scheduled task holds it.

## Work log
- Unshallowed the clone (`git fetch --unshallow`); fetched `periodic/*`.
- `gh api` (REST): 495 PRs, 250 issue comments since 12-11, 471 workflow runs since 12-11, jobs of runs
  51742168206 and 51732196837.
- TODO.md counted at 12 revisions with a throwaway parser (top-level and all-level `- [ ]`, priority
  from `###` heading or item prefix); TODO/TODO-DONE line inflow and outflow from `git log -p`.
- No production code, test or workflow changed; no patch files needed.
- Scratch files deleted.

## Final report (verbatim)

See `periodic-reports/process-efficiency-2026-12-25.md` (the report is the run's final output); the
final chat message is:

> Binding constraint: production landing and fix dispatch wait on the lead's live session (4 of 7 days
> without a production landing; 7 PRs on LEAD-HOLD, 6 for 8 days; #506 MERGE-ready and waiting).
> Most-moved KPI: production PRs merged per week 20 -> 5; backlog +26 top-level items (407 -> 433).
> Top tweaks: lead queue first with a 24 h READY-FOR-LEAD target; LEAD-HOLD expiry at 72 h with no CI on
> held PRs (31 of 93 PR runs went to held branches); maintainer posts only on change (15 of 53 reviews
> repeated a reviewed SHA).

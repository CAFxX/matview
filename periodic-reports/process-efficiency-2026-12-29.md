# Process-efficiency audit 2026-12-29 (master `5e4df71`)

Second run. Previous report: `periodic-reports/process-efficiency-2026-12-25.md`, which was never
collected to `master` (it lived only on `periodic/process-efficiency-2026-12-25`; this branch carries
it and its tweak commits, re-based). Window: last 7 d = 2026-12-22 05:10 to 2026-12-29 05:10 UTC,
"prev 7 d" = the 7 days before. Data: `gh api` (REST, authenticated) for PRs, issue comments,
workflow runs and jobs; `git` on an unshallowed clone (`git fetch --unshallow`). Throwaway scripts
are deleted; each command is named. Command keys:
- C1: TODO parser over `git show <rev>:TODO.md`: top-level `^- \[ \]`, all levels `^\s*- \[ \]`, a
  priority is P0/P1/P2 when the item or its nearest `#` heading names it (so the P0 count includes
  the legacy `## P0 — …` sections; not comparable with the 12-25 report's "explicit P0" figure).
- C2: `git log --since --until -p --unified=0 origin/master -- TODO.md` (`^+- \[ \]` / `^-- \[ \]`)
  and `-- TODO-DONE.md` (`^+[^+]`).
- C3: `gh api 'repos/cafxx/matview/pulls?state=all&per_page=100&page=1..3'` (300 PRs).
- C4: `gh api 'repos/cafxx/matview/issues/comments?since=2026-12-15T00:00:00Z'` (213 comments); tags
  by substring (`maintainer-review`, `READY-FOR-LEAD`, `LEAD-HOLD`, …); reviewed SHA = first hex token.
- C5: `gh api 'repos/cafxx/matview/actions/runs?created=>=2026-12-15'` (383 runs); wall =
  `updated_at - run_started_at`; C6: `gh api repos/cafxx/matview/actions/runs/<id>/jobs`.
- C7: `git log --format=%cd --since/--until origin/master -- matview` per UTC day.

## KPIs

| Metric | Now (last 7 d) | Previous report (12-25) | 7 d ago | Trend | Command |
|---|---|---|---|---|---|
| Hours since last production landing | 106 (train t7a, #505, 12-24 18:52) | ~14 | – | ↑ worse | C7 |
| Days with zero production commits | 5 of 7 (12-23, 25, 26, 27, 28) | 4 of 7 | – | ↑ worse | C7 |
| Production PRs/trains merged | 2 (#502 t6, #505 t7a) | 5 | – | ↓ | C3 + C7 |
| All PRs opened / merged / closed unmerged | 22 / 10 / 3 | 20 / 14 / 5 | 41 / 36 / 28 | ↓ | C3 |
| Open PRs (production-changing) | 15 (14); oldest #432, 375 h | 9 (9); 284 h | – | ↑ | C3 |
| Open PRs on LEAD-HOLD, all older than 72 h | 9 (#432 #452 #468-#471 since 12-17, #496 12-22, #508 #509 12-25) | 7 | – | ↑ | C4 |
| READY-FOR-LEAD waiting | #506 94 h, #515 7 h | #506 ~2 h | – | ↑ | C4 |
| Top-level open TODO items | 432 | 433 (e14cca4) | 419 (12-22) | → flat (inflow paused) | C1 |
| All-level / P0 / P1 / P2 / unlabelled | 479 / 149 / 92 / 110 / 81 | 480 / 149 / 92 / 110 / 82 | 466 / 148 / 92 / 103 / 76 | → | C1 |
| 30 days ago (11-27) top-level / P0 | 106 / 60 | – | – | ×4 in 30 d | C1 |
| `- [ ]` lines added / removed, TODO-DONE lines added | 31 / 18 / 11 | 43 / 17 / 10 | 232 / 128 / 368 (incl. split) | inflow ≈ 4.4/d, outflow ≈ 1.6-2.6/d | C2 |
| Uncollected hunt findings | 2 (H29-01 P0 PG NaN, H29-02 MariaDB DECIMAL) on `periodic/bughunt-2026-12-29` | 0 | – | – | `git diff origin/master...origin/periodic/bughunt-2026-12-29` |
| maintainer-review comments | 18 since 12-25 (0 on 12-26, 12-27) | 53 since 12-11 | – | ↓ | C4 |
| Repeat reviews of an already reviewed SHA | 3 of 10 since 12-25 09:30 (#514, #515, #516) | 15 of 53 | – | → | C4 |
| PR CI runs: total / failed / cancelled | 67 / 14 / 7 | 107 (PR+push) | 171 / 27 / 34 | ↓ | C5 |
| PR CI runs on held branches | 15 (#496 6, #508/#509 5, others 4) | 31 of 93 | – | ↓ but > 0 | C5 |
| PR CI wall median / p90 (min) | 20.2 / 51.1 | 20.2 / 50.0 | 24.4 / 56.6 | → | C5 |
| Runner-min per green PR run | 190, 208, 202 (52425444742, 52405687601, 52389925077) | 215, 205 | – | → | C6 |
| Jobs > 15 min per green PR run (budget 15) | 1, 2, 2 of 22 (max 19.2, MariaDB 10.11) | 7, 2 | – | ↓ still ✗ | C6 |
| Max job queue wait | 12.1 min (52389925077), else ≤ 0.4 | 0.4 | – | ↑ once | C6 |
| Docs-only PR full CI | #516: 190 runner-min | n/m | – | – | C6 |
| Deferred sweep wall median (scheduled) | 227.8 min (7 runs, 1 Sunday 531) | 227.8 | 221.9 | → | C5 |
| Deferred sweep on an unchanged master SHA | 3 of 7 (12-26, 12-27, 12-28 on `e14cca4`; ≈ 2,160 runner-min) | n/m | – | – | C5 + C6 |
| Extended fuzz (scheduled) runs / repeat-SHA | 20 / 12 (random seeds: repeats still explore) | 35 total | 47 | → | C5 |
| `fix` share of master commits | 8 of 47 | 69 of 159 | – | ↓ | `git log --since=2026-12-22T05:10 --format=%s origin/master \| grep -ci '^fix'` |

The KPI that moved most: hours since the last production landing, 14 → 106; nothing production-changing
has reached `master` since train t7a, while open production PRs went 9 → 14.

## Binding constraint: production landing waits on the lead's interactive session (unchanged, sharper)

- Throughput: since 12-24 19:52 zero production commits; the only merges (#512-#514, 12-28) are
  docs/chore. No journal in `docs/provenance/journal/` is dated after 12-24 (`ls` shows 76 files, the
  last two are train-6 and train-7a assemblies): no lead session ran in 4.4 days.
- Waiting work: 14 open production PRs. #506 has a MERGE / `READY-FOR-LEAD` verdict on 12-25 06:47 and
  has waited 94 h; 9 PRs sit on LEAD-HOLD, 6 of them 12 days (#432 #452 #468-#471), every one past the
  72 h expiry proposed on 12-25. New fixes keep arriving (#510 #511 #517) and queue behind them.
- Upstream is fine and starving: hunts and reviews still produce (H29-01 is a P0 divergence), the
  maintainer reviews within an hour, CI queue ≤ 0.4 min except one 12.1 min wait. CI is a cost issue,
  not the constraint.
- The control loop itself stalled on the same role: none of the five 12-25 tweaks (four AGENTS.md /
  CONTRIBUTING.md text changes, one TODO entry) reached `master` or got a decision, because only the
  lead acts on periodic branches. So the 12-25 tweaks are unmeasurable, not failed.
The gate is not what to remove (post-merge audit of #409/#492/#493: P0 regression, 24 of 37 faults
missed when a non-lead merged). The lever is lead capacity: a scheduled lead-train run with the full
evidence bar, or a fixed landing cadence, decided by the owner (below).

## Quality of changes (last 21 days)
- Post-merge defects: #409/#492/#493 (12-21, maintainer-merged): 3 defects found after merge, 0 before
  (`docs/provenance/journal/2026-12-22-post-merge-audit-of-landed-prs.md`). Trains t6 (#502) and t7a
  (#505): no regression entry in TODO.md (`grep -n "t7a\|#505\|train 7a" TODO.md` empty), but no
  post-merge audit ran on them: UNVERIFIED, not "clean".
- Found-to-landed, sample: H22-02 and H22-03 (hunt 12-22) landed in t7a 12-24 (≈ 2.5 d). The 12-03
  repo-wide review P0s are still open (26 days; 50 open on 12-25, recount not done: UNVERIFIED).
- Recurring classes in the newest findings: numeric edge values (H29-01 NaN/Infinity in PG NUMERIC SUM,
  H29-02 MariaDB DECIMAL > 65 digits) join the float/exactness class; keyword/identifier names (#517
  keyword schema names in search_path) continue the #409/#492/B13 class. Process gap unchanged: no
  generator dimension for special numeric values or keyword-named schema/column names, so each is found
  by a hunt or an audit instead of by the fuzzers.
- Mutation survivors and flaky tests: nothing new measured this run; libSQL fuzz-shard segfault entry
  still open (TODO). The test-quality mutants of 12-19 remain stranded on `periodic/quality-2026-12-19`.

## Agent process
- Rounds: no production series ran this window, so no new rounds data; #506 still carries the 9-round
  history of the 12-25 report.
- Waste: 15 PR CI runs on held branches (#496 got a push and CI on 12-28 23:10 although held since 12-22);
  3 of 10 maintainer reviews repeated an already reviewed SHA; docs-only #516 ran the full 190
  runner-min gate; deferred sweeps re-ran 3 times on the unchanged `e14cca4` (see CI proposal).
- Duplication: `periodic/tidy-2026-12-19` = `periodic/tidy-2026-12-22` (same 4-file change), both still
  unlanded; collected `periodic/bughunt-2026-12-23..25` branches are not deleted.
- Single-role waits: lead (14 PRs, 5 periodic branches, 5 process tweaks). Idle: maintainer 0 reviews on
  12-26/27 (nothing changed: correct).

## Periodic tasks
| Task | Runs seen (branches) | New findings | Collected to master | Lag | Value |
|---|---|---|---|---|---|
| bug hunt | 12-23, 24, 25, 29 (none 12-26..28) | 2, 1, 1, 2 | 12-23..25 yes (H-ids in TODO.md); 12-29 not yet | 12-29: 2 h+ | high; yield 1-2/run |
| collector | PRs #503 #504 #507; none after 12-25 | – | – | – | works when a hunt branch exists |
| structural review | 12-17, 12-23 | proposals | 12-17 yes, 12-23 no | 6 d | low: unowned |
| test quality | 12-19 | 5 mutants | no (60 behind) | 10 d | stranded |
| tidy | 12-19, 12-22, 12-23 | 2 distinct changes | no (code: lead only) | 6-10 d | ~0: stranded |
| process efficiency | 12-25 | 5 tweaks | no | 4 d | 0 so far: unadopted |
| SQL quality audit | 12-28 (#512) | report + ledger | yes, same day | 0 | collected |
Whether hunts ran with zero findings on 12-26..28 or did not run is UNVERIFIED (a hunt with no entry
opens no branch by rule; there is no run log in the repository).

## Tweak log

### Previous tweaks (2026-12-25), evaluation date 2027-01-01 / 2027-01-08 (not yet due)
| # | Tweak | Status on master | Evaluation |
|---|---|---|---|
| 1 | Lead queue first, 24 h target | not applied | inconclusive: never adopted; READY-to-land for #506 is 94 h and counting |
| 2 | LEAD-HOLD expires after 72 h; no CI on holds | not applied | inconclusive: 9 holds > 72 h, 15 held-branch runs |
| 3 | Maintainer posts only on change | not applied (prompt text unknown) | partial: repeat-SHA reviews 15/53 → 3/10 |
| 4 | Design note before code for strategy changes | not applied | no production series ran |
| 5 | Stranded periodic output tracked in TODO | not applied | 5 → 7 stranded branches |
All five commits are re-based onto this branch unchanged (`e25fd53`, `5013fea`, `2782155`, `214d732`,
`488f65c`); they keep their 12-25 metrics and dates. If the lead has not decided them by 2027-01-05,
the next audit records them as dropped unreviewed (new tweak A).

### New tweaks (ranked by expected speed-up over cost and risk)
A. **The lead decides each process tweak within 7 days** (AGENTS.md, Landing authority; commit
   `b90b63c`). Evidence: 0 of 5 tweaks of 12-25 adopted or rejected after 4 days. Hypothesis: an explicit
   decision step closes the control loop at the cost of one decision record per lead session. Metric:
   tweak commits older than 7 days without a decision (now 5; target 0). Evaluate 2027-01-05. Revert if
   the decision records take more than 10 min of a lead session or are skipped twice.
B. **Re-offer the 12-25 tweaks 1 and 2 as one batch** (already commits above). New evidence: READY
   wait 94 h (tweak 1), 9 holds > 72 h and 15 held-branch runs ≈ 3,000 runner-min at ~200 per run
   (tweak 2). Metric and revert criterion as on 12-25; evaluate 2027-01-05.
C. **Stranded-branch TODO entry, extended** (commit `e5b71ce`): adds the 12-25 audit branch (superseded
   here) and the collected hunt branches to delete. Metric: `periodic/*` branches older than 3 days not
   reflected on master (now 7: tidy ×3, quality, structural 12-23, process 12-25, efficiency 12-17).
   Evaluate 2027-01-05. Revert never (pure tracking); close when 0.
D. **Collector also lands periodic reports** (prompt text below). Evidence: reports of 12-23 structural
   review and 12-25 process audit never reached master although `periodic-reports/` is non-production
   and maintainer-mergeable (AGENTS.md). Metric: periodic reports on `periodic/*` not on master after
   24 h (now 2). Evaluate 2027-01-05. Revert if collector PRs fail CI twice.
E. **Deferred sweep: skip the full sweep on an unchanged master SHA, Mon-Sat** (proposal for the lead,
   no patch: the sweep also watches floating engine tags and latest pip releases, so a safe change keeps
   `release-watch` and `dependency-minimum` daily and skips `python-deferred`, `compatibility-sweep`
   and `newest-engine-modules` only when the SHA equals the last green scheduled run). Evidence: 3 of 7
   sweeps on `e14cca4`, ≈ 2,160 runner-min (C6: 614 + 943 + 602). Metric: runner-min per week of the
   deferred workflow with no loss of drift detection (a floating-image change still runs on the next
   Sunday full sweep at the latest). Evaluate 14 days after landing. Revert if a drift regression is
   first seen more than 1 day later than it would have been.

Proposed prompt text (scheduled tasks cannot be edited from here):
- Collector: "Also open (in the same PR) every `periodic-reports/*.md` and `docs/provenance/journal/*`
  file that is on a `periodic/*` branch and not on master. Delete each `periodic/bughunt-*` branch whose
  entries are on master. Never copy AGENTS.md, CONTRIBUTING.md or code changes: list them in TODO.md
  under 'Stranded periodic output' for the lead."
- Maintainer (unchanged from 12-25, still needed): "Before posting, read your last `maintainer-review` on
  the PR. If the head SHA, the master SHA under it and the exact-head CI conclusion are unchanged, post
  nothing and push nothing. Never push to a PR with an unreleased LEAD-HOLD."
- Hunter: "Add special numeric values (NaN, ±Infinity, -0.0, DECIMAL precision > engine max) and
  keyword-named schemas/tables/columns as a dimension of every crafted repro family."

## Burn-down and projected completion

| Area | Open now | Critical path |
|---|---|---|
| P0 divergences / test gaps | 149 items under P0 (C1), +H29-01 uncollected | lead landing cadence |
| Production PR queue | 14 open, 9 held (6 for 12 days), 1 READY 94 h | lead decides holds, lands #506 |
| Binder restructure | M1 in progress, M2-M7 open | M4 compile from bound form |
| Strategy ladder / efficiency | over-refusal + efficiency items (≈ 30 % of new items) | M5 key-scoped recompute |
| No-regex initiative | #469-#471 held 12 days | lead: release or close as superseded by #492 |
| Periodic output | 7 stranded branches, 5 undecided tweaks | tweak A, collector prompt |
| CI budget | 1-2 jobs > 15 min per PR run | owner (below) |
Projection: inflow ≈ 4.4 top-level items/day, outflow ≈ 1.6-2.6/day over the window (C2); the backlog
grew ×4 in 30 days (106 → 432). With no production landing in 4.4 days the outflow of real fixes is 0
now. No finite completion date at current rates. Assumptions for a date: lead lands one train per day
with ≥ 8 closures each and hunt inflow stays ≤ 2/day; then net ≈ -6/day and 432 items close in ≈ 72
days (mid-March 2027). Both assumptions are UNVERIFIED.

## For the owner
- **Lead capacity is the binding constraint (decide).** Options: (a) a scheduled daily lead-train run
  with landing rights for `READY-FOR-LEAD` PRs and the full Landing-authority evidence bar, audited by a
  post-merge audit for two weeks; (b) a fixed interactive landing slot (e.g. daily) with the queue-first
  rule; (c) status quo (≈ 2 production landings/week, backlog diverging). Recommendation: (a); if not,
  (b) plus adopting tweaks 1, 2 and A in your next session.
- **Holds older than 12 days** (#432 #452 #468-#471): release into a train or close as superseded with
  the residual in TODO.md. Recommendation: close #469-#471 (the code moved under them with #492) and
  re-scope as new layers; decide #432/#452/#468 on their current diffs.
- **CI job budget** (1-2 jobs 18-19 min per run, MariaDB 10.11 / MySQL 9.7 suites+modules): split those
  jobs by part before paying for runners. Recommendation: split; no paid hardware yet.
- **Merge queue**: still ineligible (user-owned repository). Recommendation: no transfer now.

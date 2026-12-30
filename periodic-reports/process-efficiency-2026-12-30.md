# Process-efficiency audit 2026-12-30 (master `5e4df71`)

Third run. Previous report: `periodic-reports/process-efficiency-2026-12-29.md` (on
`periodic/process-efficiency-2026-12-29`, not on master). This branch is built on that branch, so it
carries the 2026-12-25 and 2026-12-29 reports and all ten earlier tweak commits unchanged, plus three
new ones. Windows: "24 h" = since the previous report (2026-12-29 05:14 UTC); "7 d" = 2026-12-23 05:08
to 2026-12-30 05:08 UTC; "prev 7 d" = the 7 days before. Throwaway scripts were deleted. Command keys:
- C1: TODO parser over `git show <rev>:TODO.md`, `<rev>` = `git rev-list -1 --before=<date> origin/master`;
  top-level = `^- \[ \]`, all levels = `^\s*- \[ \]`. Priority here = "P0/P1/P2" in the item line, else in
  its nearest heading: this rule counts more P0 than the 12-29 rule (182 vs 149 on the same file), so
  priorities are compared only with 7 d ago under the same rule.
- C2: `git log --since --until -p --unified=0 origin/master -- TODO.md` (`^+- \[ \]`, `^-- \[ \]`) and
  `-- TODO-DONE.md` (`^+[^+]`).
- C3: `gh api 'repos/cafxx/matview/pulls?state=all&per_page=100&page=1..3'` (300 PRs).
- C4: `gh api 'repos/cafxx/matview/issues/comments?since=2026-12-10T00:00:00Z&per_page=100&page=1..3'`;
  tags by substring (`READY-FOR-LEAD`, `LEAD-HOLD`, `maintainer-review`, `Verdict: MERGE`).
- C5: `gh api 'repos/cafxx/matview/actions/runs?created=>=2026-12-16&per_page=100&page=1..3'` (294 runs);
  wall = `updated_at - run_started_at`. C6: `gh api repos/cafxx/matview/actions/runs/<id>/jobs`.
- C7: `git log --since=2026-12-09 --format=%cd --date=short origin/master -- matview | uniq -c`.
- C8: `git diff --stat origin/master...origin/periodic/<branch>` after
  `git fetch origin 'refs/heads/periodic/*:refs/remotes/origin/periodic/*'`.

## KPIs

| Metric | Now | Previous report (12-29) | 7 d ago | Trend | Command |
|---|---|---|---|---|---|
| Hours since last production landing | 130 (#505, 12-24 18:52) | 106 | – | ↑ worse | C3 + C7 |
| Master CI on latest push | **red** since 12-28 21:58 (run 52388770405, MySQL 9.7 timeout, all tasks ok) | not noticed | green | ↓ new | C5 + C6 |
| Hours a merge-ready docs PR waits on red master | #516: 27 h (MERGE + green head 12-29 02:24) | – | – | new | C4 |
| PRs merged 24 h / 7 d / 14 d | 0 / 6 (1 production: #505) / 35 | – / 10 / – | – | ↓ | C3 |
| PRs opened / closed unmerged, 7 d | 15 / 3 | 22 / 3 | – | ↓ | C3 |
| Open PRs (production-changing) | 16 (15); oldest #432, 399 h | 15 (14); 375 h | – | ↑ | C3 |
| LEAD-HOLD, all > 72 h | 9 (#432 #452 #468-#471 since 12-17, #496, #508, #509) | 9 | – | → | C4 |
| READY-FOR-LEAD waiting | #506 118 h, #515 31 h, #517 23 h | #506 94 h, #515 7 h | – | ↑ | C4 |
| Red PRs untouched > 48 h (not held) | 2 (#510, #511: 68 h) | not measured | – | new | C3 + C4 + C5 |
| Top-level / all-level open TODO items (master) | 432 / 479 | 432 / 479 | 430 / 477 | → flat | C1 |
| P0 / P1 / P2 / unlabelled (C1 rule) | 182 / 99 / 113 / 85 | n/c (other rule) | 183 / 98 / 111 / 85 | → | C1 |
| 30 days ago (11-30) top-level / P0 | 106 / 75 | – | – | ×4.1 in 30 d | C1 |
| TODO `- [ ]` added / removed, TODO-DONE lines added, 7 d | 10 / 8 / 7 | 31 / 18 / 11 | 226 / 131 / 372 | ↓ both | C2 |
| Uncollected hunt findings | 4 (H29-01 P0, H29-02 P1, H30-01 P0, H30-02 P0) | 2 | 0 | ↑ | C8 |
| Collection PRs since 12-25 | 0 (last: #507) | 0 | – | stalled | C3 |
| PR CI runs 7 d: total / failed / cancelled | 47 / 13 / 7 | 67 / 14 / 7 | 122 / 17 / 24 | ↓ | C5 |
| PR CI runs on held branches, 24 h | 0 | 15 in 7 d | – | ↓ good | C5 |
| Runs from one burst push (#517, 12-29 04:47-04:48) | 6 runs, 5 cancelled in 60 s | – | – | new | C5 |
| PR CI wall median, 7 d (min) | 20.0 | 20.2 | 20.5 | → | C5 |
| Runner-min per green PR run | 213 (52457738094) | 190-208 | – | → | C6 |
| Jobs > 15 min per green PR run (budget 15) | 2 of 23 (15.9, 15.5: SQLite 3.15 suites, mutation) | 1-2 | – | → ✗ | C6 |
| Max PR job queue wait | 0.4 min | 12.1 once | – | ↓ | C6 |
| Deferred sweep: runs 7 d / distinct SHAs / runner-min last | 7 / 4 / 621 (52508506296) | 7 / 4 | – | → | C5 + C6 |
| Extended fuzz scheduled runs 7 d / distinct SHAs | 19 / 5 | 20 / – | – | → | C5 |
| Production commits per day (`matview/`), last 14 d | 8 on 12-24, 0 since | – | – | ↓ | C7 |

KPI that moved most: master CI went from green to **red and untracked** (31 h before this audit saw it),
which closed the only landing path that does not need the lead (agent-merged docs/TODO/test PRs).

## Binding constraint: landing capacity (the lead), now with a second gate shut

1. **Lead landing (unchanged, sharper).** 130 h without a production landing; 15 open production PRs;
   three READY-FOR-LEAD (118 h, 31 h, 23 h); nine holds all past 72 h, six of them 13 days old. No journal in
   `docs/provenance/journal/` is dated after 12-24 (`ls docs/provenance/journal | tail`): no lead session
   in 5.4 days. 0 of 10 process tweaks (12-25, 12-29) reached master or got a decision (C8 on the
   process-efficiency branches; master unchanged since 12-28 22:24).
2. **Red master shuts the agent landing path.** Since 12-28 21:58 the latest master push is red: job
   `MySQL 9.7 (suites+modules)` was cancelled at its 25-minute timeout with every task `ok`; its
   parallel phase took 769 s wall for 2,463 s of task time, slowest `test_native_statistical_aggregates.py`
   483 s, against 13.9 min for the whole job in run 52457738094 (`gh api .../jobs/162047872791/logs`). The
   workflow comment still estimates "about 5 and 7 minutes". The maintainer correctly refused to merge
   #516 on a red master (C4, 12-29 02:24) but nobody recorded the cause; `grep -n "MySQL 9.7" TODO.md`
   finds no entry. Every agent-mergeable item now also waits for the lead: #516, and the collection of 4
   hunt findings (3 P0) that by rule a non-lead may merge. Whether the collector skipped 12-29/30 because
   of the red master is UNVERIFIED (no run log in the repository).
3. **Upstream keeps producing.** Hunts ran 12-29 and 12-30 (2 findings each, 3 P0 divergences); tidy
   12-30; new fix PRs #517, #518. Inflow without outflow only lengthens the queue.

Not the constraint: CI queue (≤ 0.4 min), maintainer latency (#517 reviewed 49 min after opening),
hunter yield.

## Quality of changes
- Post-merge defects (21 d): #409/#492/#493 (3 defects after merge, 0 before; journal
  `2026-12-22-post-merge-audit-of-landed-prs.md`). Trains t6/t7a: no regression entry (`grep -n "t7a\|#505"
  TODO.md` empty); no post-merge audit ran: UNVERIFIED, not clean.
- Defects caught before merge this window: #510 (showcase pages not regenerated: CI red), #510 TODO heading
  corrupted by a literal `\n` (adversarial follow-up, C4 12-27 08:42), #516 tautological test removed by the
  maintainer (C4 12-29 01:30). Two of three come from sessions that cannot run gates locally
  ("Not run locally in this connector-only session", PR #515 body).
- Recurring classes in new findings: key identity under non-binary equality (H30-02 NOCASE/citext keys) and
  deferrable keys (H30-01) join numeric edge values (H29-01 NaN, H29-02 DECIMAL > 65 digits). Process gap:
  the DML/DDL generators have no dimension for constraint attributes (DEFERRABLE, collation of key columns)
  or special numeric values, so hunts find them; proposed hunter/fuzzer text below.
- Flaky: the MySQL 9.7 timeout is a duration-tail failure (owner rule: a failure that passes on re-run is a
  bug); now tracked by tweak F. libSQL fuzz-shard segfault still open in TODO.md. Mutation survivors: not
  measured this run.

## Agent process
- Rounds: no production series ran; nothing new to measure.
- Waste: #517 pushed 6 commits in 60 s, starting 6 PR runs (5 cancelled by concurrency, cost < 1
  runner-min each, C5): Contents-API writes, against AGENTS.md "Avoid a series of GitHub Contents API
  writes". Low cost, recorded only. Held-branch CI runs: 0 in 24 h (was 15 in 7 d).
- Duplication: tidy 12-19 = tidy 12-22 (still); no duplicate fixes found among #510/#511/#517/#518 (code
  files disjoint; #510 and #518 both append to TODO.md, `gh api repos/cafxx/matview/pulls/<n>/files`). UNVERIFIED for older held PRs.
- Single-role waits: lead (15 production PRs, 11 stranded periodic branches, 10 undecided tweak commits, red master).

## Periodic tasks

| Task | Runs seen | New findings | On master | Lag | Value |
|---|---|---|---|---|---|
| bug hunt | 12-23, 24, 25, 29, 30 | 2, 1, 1, 2, 2 | up to 12-25 | 12-29: 26 h, 12-30: 2 h | high (3 P0 this window) |
| collector | #503 #504 #507; none since 12-25 | – | – | stalled | blocked (red master?) |
| tidy | 12-19, 22, 23, 30 | 3 distinct one-file-ish changes | none | 7-11 d | ~0 until the lead lands them |
| process efficiency | 12-25, 12-29, 12-30 | 5 + 5 + 3 tweaks | none | 1-5 d | 0 adopted so far |
| structural review / test quality | 12-23 / 12-19 | proposals / 5 mutants | no / no | 7 / 11 d | stranded |
| SQL quality audit | 12-28 | report | yes | 0 | collected |

## Tweak log

### Previous tweaks: none due (evaluation dates 2027-01-01, 2027-01-05, 2027-01-08)
| # | Tweak (commit) | On master | Interim reading |
|---|---|---|---|
| 1 | Lead queue first, 24 h (`e25fd53`) | no | READY wait 94 → 118 h |
| 2 | Holds expire at 72 h, no CI on holds (`5013fea`) | no | holds > 72 h 9 → 9; held CI runs 0 in 24 h (behaviour already changed) |
| 3 | Maintainer reviews only on change (`2782155`) | no | 0 unjustified repeats in 24 h (#517's second review followed a CI change) |
| 4 | Design note before code (`214d732`) | no | no strategy series ran |
| 5 | Stranded output in TODO (`488f65c`) | no | stranded branches 7 → 11 (12-29 method: tidy ×4, quality, structural 12-23, efficiency 12-17, process 12-25/29, bughunt 12-29/30) |
| A | Lead decides each tweak in 7 d (`b90b63c`) | no | 10 undecided; 12-25 tweaks become "dropped unreviewed" on 2027-01-01 |
| B | Re-offer 1 + 2 | no | as 1, 2 |
| C | Stranded list extended (`e5b71ce`) | no | updated again by tweak G |
| D | Collector also lands reports (prompt) | unknown | 0 collection PRs: not applied or blocked |
| E | Skip deferred sweep on unchanged SHA (proposal) | no | 0 repeat-SHA sweeps in 24 h (master moved 12-28) |

### New tweaks (ranked by expected speed-up over cost and risk)
F. **A red master stops the line** (AGENTS.md Landing authority + TODO P1 entry; commit `458bfc5`).
   Evidence: master red 31 h untracked; #516 blocked 27 h; collection stalled. Hypothesis: naming who
   records a red master and making its fix the first lead-queue item cuts red-master hours without
   touching the green-master gate. Metric: hours per week with the latest master push red, and hours from
   red to a TODO entry (now 31+; target < 24 h to fix, same run to record). Evaluate 2027-01-06. Revert if
   the rule produces a TODO entry for a red caused by a GitHub outage more than once (then scope it to
   job failures and timeouts).
G. **Stranded list updated** (TODO.md; commit `9038ae6`): adds `periodic/bughunt-2026-12-29`/`-30`
   (4 findings, 3 P0), `periodic/tidy-2026-12-30`, and marks `periodic/process-efficiency-2026-12-29`
   superseded by this branch. Metric: `periodic/*` branches older than 3 days with content not on master
   (now 11). Evaluate 2027-01-06. Revert never (tracking only); close at 0.
H. **Unvalidated PRs are drafts; red idle PRs close after 48 h** (AGENTS.md quality bar; commit `c2210e6`).
   Evidence: #510, #511 red and untouched 68 h; #510 fails on artefacts its connector-only author could not
   regenerate. Hypothesis: closing frees reviewer/lead attention and keeps the open TODO item as the single
   tracker. Metric: open non-held PRs with red exact head and no new head for > 48 h (now 2; target 0).
   Evaluate 2027-01-06. Revert if a closed PR is reopened with the same diff within 7 days twice.
I. **CI job repack for MySQL 9.7** (proposal for the lead; no patch: the gate is at its 20-job cap,
   `test_gate_jobs_fit_the_concurrent_job_cap`, so a split is a repack decision, not a one-line change).
   Evidence above. Metric: max job wall per green PR run (now 15.9) and timeouts per week (now 1). Evaluate
   14 days after landing. Revert if the critical path of the gate grows.

Proposed prompt text (scheduled tasks cannot be edited from here):
- Maintainer: "If `CI success` on the latest master push is red, first check `TODO.md` for an entry naming
  that run; if none, add one (run id, job, step, whether every test passed) in a docs-only PR or in your
  review comment for the lead. Never re-run a job to get green."
- Collector: as on 12-29, plus "If master CI is red, still open the collection PR so it is ready the moment
  master is green; say in its body that it waits for master."
- Hunter and fuzzer owners: "Add constraint attributes of key columns (DEFERRABLE, non-binary collation,
  citext) and special numeric values (NaN, ±Infinity, -0.0, precision beyond the engine maximum) as
  dimensions of the crafted families and, where the grammar allows, of the generators."

## Burn-down and projected completion

| Area | Open now | Critical path |
|---|---|---|
| Red master | 1 (MySQL 9.7 timeout) | lead: repack or shard (tweak I) |
| P0 divergences / test gaps | 182 under P0 (C1 rule), +3 uncollected | landing cadence |
| Production PR queue | 15 open, 9 held, 3 READY | lead session |
| Binder restructure | M1 in progress, M2-M7 open | M4 compile from bound form |
| Strategy ladder / efficiency | over-refusal and efficiency items | M5 key-scoped recompute |
| No-regex initiative | #469-#471 held 13 days | lead: release or close |
| Periodic output | 11 stranded branches, 10 undecided tweak commits | tweak A + one lead decision record |
| CI budget | 2 jobs > 15 min per PR run; 1 timeout on master | tweak I |

Projection: 7 d inflow on master 10 items (+4 uncollected = 14, 2.0/day), outflow 8 removed (1.1/day),
and real fixes landed in 7 d: 1 train. Net growth ≈ +0.9/day; the backlog is flat only because collection
stalled. No finite completion date at current rates. With the 12-29 assumptions (one train per day closing
≥ 8 items, inflow ≤ 2/day): net ≈ -6/day, 436 items in ≈ 73 days (mid-March 2027). Both UNVERIFIED.

## For the owner
- **Lead capacity (decide; third report in a row).** 130 h without a production landing while 3 PRs are
  READY and 3 P0 findings wait. Options: (a) a scheduled daily lead-train run with landing rights for
  READY-FOR-LEAD PRs under the full Landing-authority evidence bar, plus a post-merge audit for two weeks;
  (b) a fixed daily interactive landing slot that starts with the lead queue and a red-master check;
  (c) status quo. Recommendation: (a).
- **Process tweaks have no decider.** 10 tweak commits on this branch (7 from 12-25/12-29, 3 new), none decided. Recommendation:
  in your next session, cherry-pick or drop each (one line each) or delegate that decision to the lead
  run in (a).
- **Holds 13 days old** (#432 #452 #468-#471): recommendation as on 12-29: close #469-#471 as superseded
  by #492 with residuals in TODO.md; decide the rest on their current diffs.
- **CI**: no paid runners; repack within the 20-job cap first (tweak I). Merge queue: still ineligible
  (user-owned repository); no transfer now.

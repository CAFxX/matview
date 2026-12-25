# Process-efficiency audit 2026-12-25 (master `e14cca4`)

First run of this audit: there is no earlier `process-efficiency-*` report on master or on any
`periodic/*` branch (`git log --all --oneline | grep -i process-eff` is empty), so the "previous"
column is n/a and no earlier tweak is due for evaluation. Window: last 7 days = 2026-12-18 09:30 to
2026-12-25 09:30 UTC, "prev7" = the 7 days before. Raw data: `gh api` (REST, authenticated) for PRs,
issue comments, workflow runs and jobs; `git` on an unshallowed clone (the checkout was shallow, 50
commits; `git fetch --unshallow`). Scripts were throwaway and are deleted; each command is named below.

## KPIs

| Metric | Now (last 7 d) | Prev 7 d | Trend | Command |
|---|---|---|---|---|
| Open top-level TODO items | 433 | 407 (12-18, `beb29b5`) | ↑ +26 | parser over `git show <rev>:TODO.md`, `^- \[ \]` (C1) |
| Open TODO items, all levels | 480 | 454 | ↑ +26 | same, `^\s*- \[ \]` |
| Explicit P0 (### P0 or inline `P0`) | 64 | 57 | ↑ +7 | C1, priority from `###` heading or item prefix |
| Items under the legacy `## P0 — Test Correctness` heading | 113 | n/m | – | `awk 'NR>=714&&NR<1230' TODO.md \| grep -c '^\s*- \[ \]'` |
| P0 from repo-wide review 2026-12-03 still open (22 days) | 50 | n/m | – | C1 per `##` section |
| TODO-DONE lines added (closures) | 10 | 323 (12-16 split, one-off) | ↓ | `git log -p --unified=0 -- TODO-DONE.md` since 12-18 (C2) |
| `- [ ]` lines added / removed in TODO.md | 43 / 17 | 261 / 154 | net inflow | C2 |
| PRs opened / merged / closed unmerged | 20 / 14 / 5 | 60 / 37 / 28 | ↓ | `gh api repos/cafxx/matview/pulls?state=all` (C3) |
| of merged: production-changing | 5 (#492, #493, #409, t6, t7a) | ≈20 (UNVERIFIED, by title) | ↓ | C3, titles and `git log -- matview` |
| Median / p90 open-to-merged (h) | 0.3 / 196.8 | 5.2 / 28.9 | p90 ↑ | C3 |
| Open PRs (all production) | 9; oldest #432, 283.8 h | n/m | – | `gh api repos/cafxx/matview/pulls/<n>` |
| Open PRs on LEAD-HOLD without release | 7 (6 since 12-17, #496 since 12-22) | n/m | – | `gh api issues/<n>/comments` |
| Days with zero production landings | 4 of 7 (12-19, 12-20, 12-23, 12-25) | 1 of 7 | ↑ | `git log origin/master --format=%cd -- matview` |
| maintainer-review comments / pushed nothing / repeat on same SHA | 53 / 33 / 15 (since 12-11) | n/m | – | `gh api repos/cafxx/matview/issues/comments?since=` (C4) |
| Review rounds on landed or ready production PRs | #506: 9, #498: 8, #499: 8, #409: 6, #500: 5 | – | – | C4 per PR |
| Main CI runs (PR+push) / failed / cancelled | 107 / 14 / 10 | 261 / 41 / 61 | ↓ | `gh api actions/runs?created=>=2026-12-11` (C5) |
| PR CI runs spent on held PRs after their LEAD-HOLD | 31 of 93 (33 %) | – | – | C5, branches of #432 #452 #468-#471 after 12-17 06:38 |
| Main CI wall, median / p90 (min) | 20.2 / 50.0 | 21.5 / 56.6 | → | C5 (`updated_at - run_started_at`) |
| Runner minutes per green PR run | 215 and 205 (runs 51742168206, 51732196837) | 181 (decision 0001) | ↑ | `gh api actions/runs/<id>/jobs` |
| Jobs > 15 min in a green PR run | 7 and 2 of 23 (longest 19.9, 20.9) | – | ✗ budget | same |
| Queue wait per job (max) | 0.4 min | – | ok | same |
| Extended fuzz runs (master) | 35 (14 push, 21 schedule), median 56.4 min | 47 | → | C5 |
| Deferred sweep median wall | 227.8 min (8 runs) | 64.3 | ↑ | C5 |

## Binding constraint: landing and fix dispatch wait on one role (the lead's live session)

Since the landing-authority rule (2026-12-22) and the fix factory (decision 0014), every production
change goes through the lead: dispatch of fix batches, the train, the merge. Evidence:
- Throughput: 5 production PRs/trains merged in 7 days against ~20 in the week before; production
  landings on 3 of 7 days only, all on days with a lead session (t6 12-22, t7a 12-24; #409/#492/#493
  on 12-21 were maintainer-merged, which caused the rule).
- Waiting work: 9 open production PRs, 7 of them on LEAD-HOLD (6 since 12-17, 8 days, no
  LEAD-RELEASE, all BEHIND); #506 has a MERGE verdict on a green exact head since 06:47 and waits.
- The fix factory stopped: closures fell to 10 in 7 days while inflow stayed ~5 items/day
  (43 new `- [ ]` lines), so the backlog grows +3.7 top-level items/day.
- Downstream roles idle-loop: 33 of 53 maintainer reviews pushed nothing; 15 re-reviewed a SHA
  already reviewed (e.g. #506 at 00:45 and 00:46, and a status-only post at 07:24).
- CI is not the constraint: max job queue 0.4 min; wall ≈ 20 min; runner cost ≈ 210 min/run is a
  cost issue (decision 0001) but no PR waits on runners.
The quality gate is not the problem to remove: the lead rule exists because maintainer-merged PRs
carried a P0 wrong-rows regression and tests missing 24 of 37 faults (journal 2026-12-22-post-merge-audit).
So the lever is more lead throughput per session and less waiting between sessions, not fewer gates.

## Quality of changes (last 21 days)
- Post-merge defects in changes landed without the lead: #492 (wrong rows on MySQL/MariaDB for
  keyword-named TIMESTAMP columns, 18 newly refused keyword names), #409 (silent view replacement
  after identifier truncation); injected-fault kill rate 9/17 (#409/#493) and 4/20 (#492)
  (`docs/provenance/journal/2026-12-22-post-merge-audit-of-landed-prs.md`). Before merge the
  in-PR reviews found none: defects found after merge 3, before merge 0 for those three PRs.
- Trains t6/t7a: no post-merge regression recorded yet (no audit run; UNVERIFIED).
- Classes of the 37 new top-level items since 12-18 (keyword heuristic over titles, overlapping,
  UNVERIFIED classification): efficiency 10, test weakness 9, keyword/identifier names 9,
  float/exactness 8, ROLLUP/window/order 7, refusal 5, concurrency 4, session settings 3.
  Process gaps: identifier/keyword names recur (#409, #492, B13, #508 "keyword reader audit"):
  there is no keyword-named-column generator in the fuzzers, so each fix is found by an audit;
  test weakness recurs because fault injection runs after merge (audit) instead of in the PR.
- Flaky: libSQL segfault in the fuzz shard (2 crashes in 20 runs on 12-22, TODO entry open).
- Rework: "fix" share of commits 69 of 159 since 12-18 (`git log --since=2026-12-18 --format=%s | grep -ci '^fix'`).

## Agent process
- Rounds: #506 9 maintainer reviews in 10 h; rounds 2-7 were "needs a different design" / "cost
  regressions need a design change" (C4): design problems found by code review, i.e. late.
  Journals of 12-22 show the same for B12 (first, third and fourth look) and P500 (first look + delta).
- Duplicated work: `periodic/tidy-2026-12-19` and `periodic/tidy-2026-12-22` make the same change
  (drop write-only `LogicalIR.extra_having_select_items`), neither landed
  (`git log origin/master..origin/periodic/tidy-*`). The no-regex refactors #469-#471 sit held since
  12-17 while #492 (same initiative) landed and moved the code under them.
- CI waste on holds: 31 PR runs on held branches after LEAD-HOLD (22 green, 6 red, 3 cancelled)
  ≈ 6,500 runner-minutes at 210 per run (estimate); a held change needs CI once, in its train.

## Periodic tasks
| Task | Runs seen | New findings recorded | Collected to master | Lag | Value |
|---|---|---|---|---|---|
| bug hunt | 12-14..12-25 (10 sections) | still-open items per hunt section: 2,4,6,2,3,9,2,1,1 | yes, daily collector PR | < 1 day | high, falling yield |
| structural review | 12-17, 12-23 | 5 proposals (12-17), none started (12-23) | 12-17 yes, 12-23 no | 2 days+ | low: proposals unowned |
| test quality | 12-19 | 5 mutants | report yes, mutants no (branch 56 behind) | 6 days | stranded |
| tidy | 12-19, 12-22, 12-23 | 2 distinct changes (1 duplicated) | no (code: lead only) | 6 days | ~0: stranded |
| efficiency audit | 12-17 | 8 TODO items | yes | – | medium |
The daily collector takes only `TODO.md` diffs; reports and code-changing periodic branches are left.

## Tweak log

Previous tweaks: none (first report).

New tweaks, ranked by expected speed-up over cost and risk. Each applied text change is its own
commit on this branch (lead may cherry-pick or drop each); prompt changes are proposed text.

1. **Lead queue first, with a 24 h target** (AGENTS.md, Landing authority). Evidence: #506 MERGE-ready
   and waiting; 4 of 7 days without production landings. Hypothesis: landing ready PRs before new work
   raises production landings/day without touching any gate. Change: at the start of each lead session,
   land or send back every PR whose latest review is `READY-FOR-LEAD` on a green exact head, before
   starting other work; target READY-FOR-LEAD to land under 24 h. Metric: READY-FOR-LEAD-to-merge
   latency (median) and days with zero production landings. Evaluate 2027-01-01. Revert if median
   latency does not drop below 24 h or post-merge regressions per train rise.
2. **LEAD-HOLD expires after 72 h; held PRs get no CI** (AGENTS.md). Evidence: 7 PRs held, 6 for 8
   days; 31/93 PR CI runs on held branches. Change: a hold older than 72 h is decided at the lead's next
   session (release into the next train, or close as superseded with its residual recorded in TODO.md);
   nobody pushes to a held PR's head; preparation happens on a side branch without CI (decision 0001).
   Metric: held PRs older than 72 h (target 0) and PR CI runs on held branches per week (target 0).
   Evaluate 2027-01-01. Revert if releases cause train conflicts that cost more runs than saved.
3. **Maintainer posts only on change** (AGENTS.md + prompt text below). Evidence: 15/53 reviews repeat
   an already-reviewed SHA, 33/53 push nothing. Change: a maintainer run posts a review only when the
   head SHA changed since its last review or new evidence exists (master moved under the PR, CI result
   changed); otherwise it posts nothing. Metric: repeat-SHA reviews/week (target 0), maintainer
   comments/week. Evaluate 2027-01-01. Revert if a PR state change goes unreported for > 2 h.
4. **Design pre-review for production fixes that change a maintenance strategy** (CONTRIBUTING.md,
   review checklist). Evidence: #506 rounds 2-7 were design send-backs; 8-9 rounds on #498/#499.
   Change: before code, the implementer writes a short design note (shape set, strategy, cost class per
   engine, oracle tests planned) and gets the Opus adversarial review on it; code review then checks the
   code against the accepted note. Metric: maintainer-review rounds per landed production PR (now
   median 8 over #498/#499/#506). Evaluate 2027-01-08. Revert if rounds do not fall below 4.
5. **Stranded periodic output becomes tracked work** (TODO.md entry applied; collector prompt text
   below). Evidence: tidy duplicate (12-19 = 12-22), structural review 12-23 and test-quality mutants
   uncollected for 2-6 days. Change: the daily collector also copies new `periodic-reports/*.md` and
   lists each code-changing periodic branch as a TODO item for the lead's next train; tidy runs check
   unlanded `periodic/tidy-*` first. Metric: periodic branches older than 3 days not reflected on master
   (now 5). Evaluate 2027-01-01. Revert if the collector PRs start failing CI.

Proposed prompt text (cannot edit scheduled tasks):
- Maintainer: "Before posting, read your last `maintainer-review` on the PR. If the head SHA, the
  master SHA under it and the exact-head CI conclusion are unchanged, post nothing and push nothing.
  Never push to a PR with an unreleased LEAD-HOLD."
- Collector: "Also collect every `periodic-reports/*.md` that is on a `periodic/*` branch and not on
  master, and add one TODO.md line per code-changing `periodic/*` branch not on master
  (`<branch>: <commit subject>; lead to land in a train or drop`)."
- Tidy: "First list `git log origin/master..origin/periodic/tidy-*`; do not redo a change that is
  already on an unlanded tidy branch; write code changes as a patch under periodic-reports/."
- Hunter: add a keyword-named / overlong-identifier column dimension to every crafted repro family
  (recurring class, see Quality).

## Burn-down and projected completion

| Area | Open now | Critical path |
|---|---|---|
| P0 divergences and test gaps | 64 explicit + 113 under legacy P0 heading | repo-wide review 12-03 (50 P0, 22 days) |
| Binder restructure | M0, M1 (in progress), M2 (SQLite), M3 residual, M4-M7 | M4 compile from bound form unblocks M7 deletion |
| Strategy ladder / maximal support | over-refusal and efficiency items (≈ 10 new/week) | M5 key-scoped recompute |
| No-regex initiative | #469-#471 held 8 days | lead decision on holds (tweak 2) |
| CLI-is-the-product gaps, docs audit | 5 doc doubts + CLI items | after P0s |
| CI within budget | 2-7 jobs > 15 min per run | owner decision below |
Projection: inflow ≈ 5.1 top-level items/day (net +3.7 plus 1.4 closures), outflow 1.4/day. The
backlog has not shrunk on any day since 12-11 except 12-21 (-1); at the current rates there is no
finite completion date. Completion needs outflow > 5.1/day sustained; assumption: hunt yield keeps
falling (9 → 1 item/run) and the hold queue (7 PRs) lands within a week.

## For the owner
- **Lead throughput is the binding constraint.** Options: (a) a scheduled daily "lead train" run with
  the full landing-authority evidence bar (differential corpus, >= 10 injected faults, native engines)
  and landing rights for PRs with `READY-FOR-LEAD`; (b) keep landing interactive and accept ~3
  landing days/week. Recommendation: (a), audited by the existing post-merge audit for two weeks.
- **CI job budget**: 2-7 of 23 jobs exceed 15 min (mutation sensitivity 19.9-20.9 min). Re-sharding
  was rejected (decision 0001: runner-minute cap); faster/paid runners or a larger concurrency cap
  are your decision. Recommendation: split the mutation-sensitivity job by mutant shard before paying.
- **Merge queue**: still ineligible (user-owned repo); transfer to an organisation is your decision.
  Recommendation: not now; trains already give one CI run per batch.

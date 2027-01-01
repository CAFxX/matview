# Process-efficiency audit 2027-01-01 (master `5e4df71`)

Fifth run. Previous report: `periodic-reports/process-efficiency-2026-12-31.md` (on
`periodic/process-efficiency-2026-12-31`, not on master). This branch is built on that branch (tweak J):
it carries the 12-25 to 12-31 reports and their 12 tweak commits unchanged, plus 2 TODO commits and this
report. Windows: "24 h" = 2026-12-31 05:10 to 2027-01-01 05:10 UTC; "7 d" = from 2026-12-25 05:10 UTC.
Command keys (scratch scripts deleted):
- C1: after `git fetch --unshallow origin master`, `git rev-list -1 --before=<ISO> origin/master`, then
  `git show <rev>:TODO.md | grep -c '^- \[ \]'` (top level) and `grep -cE '^\s*- \[ \]'` (all levels).
- C2: `git log --since=2026-12-25T05:10:00Z -p --unified=0 origin/master -- TODO.md` (`^\+- \[ \]`,
  `^-- \[ \]`) and `-- TODO-DONE.md` (`^\+[^+]`).
- C3: `gh api 'repos/cafxx/matview/pulls?state=open&per_page=100'`; `...?state=closed&per_page=100&page=1..2`
  filtered on `merged_at >= 2026-12-18T05:10Z` (opened-to-merged = `merged_at - created_at`).
- C4: `gh api 'repos/cafxx/matview/issues/comments?since=2026-12-31T05:00:00Z&per_page=100'`.
- C5: `gh api 'repos/cafxx/matview/actions/runs?created=>=2026-12-25T05:10:00Z&per_page=100&page=1..2'`;
  `...runs?branch=master&event=push`; `...runs/52388770405` and its `/jobs`; wall = `updated_at - run_started_at`.
- C6: `gh api 'repos/cafxx/matview/actions/runs?event=schedule&head_sha=5e4df71...'`, then per run
  `/jobs?per_page=100`, runner-min = sum of job walls.
- C7: `git rev-list --count origin/master..origin/periodic/<b>`, `git log -1 --format=%cI`, and
  `git diff origin/master...origin/periodic/bughunt-<d> | grep -E '^\+(###|- \[ \])'`.
- C8: `git cherry-pick -x origin/periodic/bughunt-{2026-12-29,-30,-31,2027-01-01}` onto the 12-31 audit
  branch (conflicts counted), then `grep -c '^- \[ \]' TODO.md`.

## KPIs

| Metric | Now | Previous (12-31) | 7 d ago | Trend | Command |
|---|---|---|---|---|---|
| Hours since last production landing | **178** (#505, 12-24 18:52) | 154 | 0 | ↑ worse | C3 |
| Hours master CI red (run 52388770405, `MySQL 9.7` cancelled at timeout) | **79** | 55 | green | ↑ worse | C5 |
| Master pushes since 12-28 21:24 | 0 | 0 | – | → idle 80 h | C5 |
| Agent-mergeable PRs blocked only by red master | 2 (#516, #518) | 2 | – | → | C3 + C4 |
| PRs merged 24 h / 7 d / 14 d | 0 / 3 / 19 | 0 / 5 / 21 | – | ↓ | C3 |
| Opened-to-merged, 19 PRs in 14 d: median / max (h) | 0.4 / 362 | – | – | new | C3 |
| PRs opened 24 h / open now (production) | 0 / 18 (16); drafts #510 #511 | 2 / 18 (16) | – | → | C3 |
| Oldest open PR | #432, 448 h | 424 h | – | ↑ | C3 |
| LEAD-HOLD, all > 72 h | 9 | 9 | – | → | C4 (no LEAD-RELEASE) |
| Lead-ready PRs (MERGE verdict, lead lands) | 5: #506 (READY 166 h), #515, #517, #519, #520 | 4 (#520 not counted) | – | ↑ | C3 + C4 |
| Maintainer comments 24 h / repeat-SHA without new evidence | 0 / 0 | 4 / 0 | – | ↓ (no state change) | C4 |
| Top-level / all-level open TODO items (master) | 432 / 479 | 432 / 479 | 433 / 480 | → flat | C1 |
| Top-level 30 days ago (12-02, `9bffcfb`) | 115 | 106 (11-30) | – | ×3.8 in 30 d | C1 |
| TODO `- [ ]` added / removed, TODO-DONE lines, 7 d (master) | 1 / 2 / 1 | 9 / 8 / 7 | – | ↓ (nothing lands) | C2 |
| Uncollected hunt findings | **10** (4 P0, 3 P1, 2 P2, 1 P3) on 4 branches | 6 | 0 | ↑ | C7 |
| ... of them mutually conflicting on `TODO.md` | 3 of 4 cherry-picks | – | – | new | C8 |
| Collection PRs since 12-25 | 0 | 0 | – | stalled 7 d | C3 |
| Periodic branches with unlanded content > 3 d old | 11 | 9 | – | ↑ | C7 |
| Undecided process-tweak commits | 12 (this run adds 0 wording, 2 tracking) | 12 (+2 that day) | 5 | → | `git log origin/master..HEAD` |
| PR CI runs 7 d: total / failed / cancelled | 36 / 10 / 7 | 50 / 14 / 7 | – | ↓ (less work) | C5 |
| PR CI wall median, green runs 7 d (min) | 19.8 | 20.1 | 20.5 | → (north star 1) | C5 |
| Deferred sweeps repeated on unchanged green SHA `5e4df71` | 2 runs, **1,214 runner-min** (12-30 598, 12-31 616) | 1 run, 598 | – | ↑ | C6 |
| Extended fuzz scheduled runs 24 h (fresh seeds) | 2, green | – | – | → | C5 |

KPI that moved most: uncollected hunt findings 6 → 10 (4 P0 divergences now exist only on periodic
branches), with idle deferred-sweep waste doubling to 1,214 runner-min.

## Binding constraint: lead landing capacity (deadlock, day 7)

Unchanged for the fifth report and fully closed:
1. **Production path**: 178 h without a landing; 5 lead-ready PRs, 9 holds > 72 h. No journal in
   `docs/provenance/journal/` after 2026-12-24 (`ls docs/provenance/journal | tail`): no lead session for
   7.4 days (holiday period; the reason is UNVERIFIED).
2. **Agent path**: shut by the red master since 12-28 21:58 (79 h). The fix (#520, green, MERGE) touches
   `.github/`, so only the lead lands it; the maintainer correctly refuses to merge #516/#518 and may not
   re-run the job to get green. Every landing, docs and TODO collections included, waits for one lead
   session.
3. **Upstream still produces** (hunter daily: +4 today, 1 P0), so the queue only grows; the tidy task did
   not run today (no `periodic/tidy-2027-01-01`; why: UNVERIFIED).

Not the constraint: CI capacity (4 runs in 24 h), maintainer latency (silent because nothing changed,
which is tweak 3 working), hunter yield (4 new, 0 duplicates against the other uncollected branches:
titles compared with C7).

## Quality of changes
- Post-merge defects: nothing merged since 12-28; trains t6/t7a still lack a post-merge audit
  (UNVERIFIED, not clean). Regressions per train: not measurable this week.
- New findings by class (hunts 12-29 to 01-01, 10 items): numeric edge values 2 (H29-01 NaN, H29-02 >65
  digits); key identity 2 (H30-01 DEFERRABLE, H30-02 NOCASE/citext); full refresh where an algebraic
  delta is exact 2 (H31-01 CTE, H27-02 DISTINCT/GROUP BY over a join); aggregate argument arity 1 (H27-01
  multi-argument `COUNT(DISTINCT a, b)` on MariaDB: wrong rows); raw errors / wrong remedy 3 (H31-02,
  H27-03, H27-04). Process gap: the generator dimensions proposed on 12-30/12-31 (constraint attributes,
  special numeric values, CTE/derived joins) are still not in the fuzzer or hunter prompts; add "every
  aggregate at each arity the engine accepts" (H27-01) to the fuzzer grammar proposal.
- Hunt ID collision (new process defect): IDs are `H<day of month>-NN` (H15 ... H31 in December), so the
  2027-01-15 hunt will reuse `H15-01`, which is open on master; the 01-01 run used `H27` (neither the day
  nor unique). Duplicate IDs today: 0 (`grep -oE '\bH[0-9]{2}-[0-9]{2}\b' TODO.md TODO-DONE.md`, H22-03 is in
  both files as a partial closure, H18-02 as a cross-reference). Proposal O below.
- Flaky: MySQL 9.7 timeout still the only red; libSQL segfault still open. Mutation survivors: not measured.

## Agent process
- Rounds: none in 24 h (no head changed). Idle: master unchanged 80 h, all PR heads unchanged ≥ 22 h.
- Duplicated work: tidy 12-30/12-31 pair stands (J not adopted: the hunter and tidy still branch from
  master, `git rev-list --count` = 1 for every hunt branch). The four hunt branches conflict with each
  other on `TODO.md` (C8), so each later collection must re-resolve them: removed by tweak N.
- Gates repeated without need: 2 deferred sweeps on the unchanged, already-swept SHA (1,214 runner-min
  ≈ 3.2 green PR runs at the 7 d mean). Proposal K re-offered with the new number.

## Periodic tasks

| Task | Runs seen | New findings | On master | Lag | Value per run |
|---|---|---|---|---|---|
| bug hunt | 12-23..25, 12-29..01-01 | 2, 1, 1, 2, 2, 2, 4 | up to 12-25 | 1-4 d, growing | high; 0 reach master since 12-25 |
| collector | #503 #504 #507 | – | – | 7 d | 0 (blocked by red master) |
| tidy | 12-19, 22, 23, 30, 31; none 01-01 | 4 distinct changes in 5 runs | none | 1-13 d | ≈ 0 until landed; 2 duplicate pairs |
| process efficiency | 12-25, 29, 30, 31, 01-01 | 5, 5, 3, 2, 2 (tracking) | none | 1-7 d | 0 adopted |
| structural review / test quality | 12-23 / 12-19 | proposals / 5 mutants | no / no | 9 / 13 d | stranded |
| maintainer | hourly (inferred) | 0 comments 24 h | – | – | correct silence (no state change) |

## Tweak log

### Previous tweaks due on 2027-01-01 (from 12-25)
| # | Tweak (commit) | Applied? | Measurement | Verdict |
|---|---|---|---|---|
| 1 | Lead queue first, 24 h target (`e25fd53`) | no (not on master, no lead session) | READY-to-land: #506 166 h and open; zero-landing days 7/7 | **Inconclusive: never applied.** The no-tweak arm got worse. Re-offered once more; if undecided on 01-08, marked dropped by default and no longer re-offered |
| 2 | Holds expire at 72 h (`5013fea`) | no | holds > 72 h: 9 (12-25: 7); PR CI on held branches 7 d: UNVERIFIED (not mapped) | **Inconclusive: never applied.** Same 01-08 rule |
| 3 | Maintainer posts only on change (`2782155`) | behaviour yes, text no | repeat-SHA reviews without new evidence: 0 in 24 h, 0 in the 12-31 window; 0 comments while nothing changed; no state change unreported > 2 h | **Kept** (behaviour adopted; land the text) |
| 5 | Stranded periodic output tracked (`488f65c`) | on audit branches only | branches > 3 d not on master: 5 → 11 | **Kept as tracking**; the rise is the landing stall, not the tweak. Superseded in part by N |
Not due: 4 (01-08), A, B-C, D, G (01-05), F, H (01-06), I (14 d after landing), J, L, M (01-07 / 01-10).
Interim: A (lead decides in 7 d): the five 12-25 commits reached 7 days today, undecided.

### New tweaks (ranked by expected speed-up over cost and risk; WIP limit M applied to this run: 12
undecided wording commits > 10, so no new AGENTS.md or CONTRIBUTING.md text)
N. **Pre-resolved collection of the stranded hunt findings** (TODO.md; commit `8a6ff70`, applied).
   Evidence: 10 findings on 4 branches, 3 of 4 cherry-picks conflict (C8). Hypothesis: the lead (or the
   collector once master is green) lands all 10 with one cherry-pick instead of four conflicted ones.
   Metric: uncollected hunt findings (10 → 0 when landed) and collection lag (7 d). Evaluate 2027-01-08.
   Revert if a collector later files any of the 10 again (a duplicate), or if the lead prefers the
   collector path (drop the commit; the branches are untouched).
O. **Collision-free hunt IDs** (prompt proposal; no repository change). Evidence above (day-of-month IDs
   repeat on 2027-01-15; 01-01 used `H27`). Change: hunter files `H<YYMMDD>-NN` (e.g. `H270101-01`);
   existing IDs stay. Metric: IDs occurring in two different hunt sections of `TODO.md`/`TODO-DONE.md`
   (now 0). Evaluate 2027-01-15 (first possible collision). Revert never (naming only).
K. **Nightly deferred sweep skips an unchanged, already-green SHA** (re-offered; `.github`, lead only; no
   patch because `deferred-success`/`report-failure` treat a skip as failure and need a design choice).
   New evidence: 1,214 runner-min in 2 idle days. Keep `release-watch`, `newest-engine-modules` and the
   Sunday full sweep unconditional. Metric and revert as on 12-31.
L. **Tracking refresh** (commit `2b9703a`): red-master state at 79 h and the stranded list pointing at N.
   Evaluate 2027-01-07. Revert never.
M. **WIP limit for tweak wording** (12-31 proposal, applied to this run by choice). Metric: undecided
   wording commits (12; target ≤ 5). Evaluate 2027-01-07. Revert if a measured, urgent process defect
   goes unrecorded because of it (none today: O went into the prompt text instead).

Proposed prompt text (scheduled tasks cannot be edited from here):
- Hunter: "File each finding as `H<YYMMDD>-NN` using the run's UTC date. Before hunting, fetch
  `refs/heads/periodic/*` and dedupe against every unlanded `periodic/bughunt-*` branch." Plus the 12-30/12-31
  families and "every aggregate at each arity the engine accepts (`COUNT(DISTINCT a, b)`)".
- Collector: "If master CI is red, still prepare the collection branch (one pre-resolved commit over all
  uncollected hunt branches) and push it; merge only when master is green."
- All periodic tasks and maintainer: unchanged from 12-31.

## Burn-down and projected completion

| Area | Open now | Critical path |
|---|---|---|
| Red master | 1 (MySQL 9.7 timeout, 79 h) | lead lands #520 |
| P0 divergences / test gaps | 182 under P0 (12-30 rule, TODO unchanged) + 4 uncollected | landing cadence |
| Production PR queue | 16 open, 9 held, 5 lead-ready | one lead session |
| Binder restructure | M1 in progress, M2-M7 open | M4 compile from bound form |
| Strategy ladder / efficiency | open items + H31-01, H27-02 (full refresh where delta is exact) | M5 key-scoped recompute |
| No-regex initiative | #469-#471 held 16 days | lead: release or close |
| Periodic output | 11 stranded branches, 12 undecided tweak commits | one decision sitting |
| CI budget | median PR run 19.8 min; MySQL 9.7 over 25 min | lead: #520, repack (I), K |

Projection: 7 d inflow = 1 on master + 10 uncollected = 11 (1.6/day); outflow 2 (0.3/day): net +1.3/day,
no finite completion date. With one train/day closing ≥ 8 items and inflow ≤ 2/day (12-29 assumptions):
444 items at ≈ -6/day ≈ 74 days (mid-March 2027). Both UNVERIFIED.

## For the owner
- **Lead capacity, fifth report in a row (deadlock, day 7).** Recommendation: one lead session: land
  #520 (green) to turn master green, let the maintainer merge #516/#518, cherry-pick `8a6ff70` (10 hunt
  findings, 4 P0) or let the collector land them, then the lead-ready PRs in one train.
- **Narrow landing exception for red-master fixes (Landing-authority change, yours to decide).** A PR
  that only changes CI job layout in `.github/` (no test removed, no gate or timeout loosened), has a
  green exact head, a MERGE review with the fault evidence the bar requires, and fixes the red master,
  may be landed by the maintainer after 24 h of red. Recommendation: adopt; today it would have ended a
  79 h stop. Alternative: the daily lead-train run of 12-30 option (a).
- **One decision sitting for 12 tweak commits** on this branch. Recommendation unchanged from 12-31
  (take F, J, L, 1, 2, 5/G, H, 3; decide 4 with the next strategy series); tweaks 1 and 2 are dropped by
  default if undecided on 01-08.
- **Holds 16-19 days old** (#432 #452 #468-#471): close #469-#471 as superseded by #492 with residuals in
  `TODO.md`; decide the rest on their current diffs.
- **CI**: no paid runners; decide K (≈ 600 runner-min per idle day). Merge queue still ineligible
  (user-owned repository); no transfer now.

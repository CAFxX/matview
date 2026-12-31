# Process-efficiency audit 2026-12-31 (master `5e4df71`)

Fourth run. Previous report: `periodic-reports/process-efficiency-2026-12-30.md` (on
`periodic/process-efficiency-2026-12-30`, not on master). This branch is built on that branch: it carries
the 12-25, 12-29 and 12-30 reports and all 13 earlier tweak commits unchanged, plus two new commits.
Windows: "24 h" = 2026-12-30 05:10 to 2026-12-31 05:10 UTC; "7 d" = from 2026-12-24 05:10 UTC.
Command keys (scratch scripts deleted):
- C1: `git rev-list -1 --before=<ISO time> origin/master` after `git fetch --unshallow origin master`
  (the fresh clone is shallow: without unshallowing, `--before` returns nothing and `git show :TODO.md`
  silently reads the index), then `git show <rev>:TODO.md | grep -c '^- \[ \]'` (top level) and
  `grep -cE '^\s*- \[ \]'` (all levels). Priorities: the 12-30 rule; master's TODO.md is unchanged since.
- C2: `git log --since=2026-12-24T05:00:00Z -p --unified=0 origin/master -- TODO.md` (`^\+- \[ \]`,
  `^-- \[ \]`) and `-- TODO-DONE.md` (`^\+[^+]`).
- C3: `gh api 'repos/cafxx/matview/pulls?state=all&per_page=100&page=1..3'` (300 PRs).
- C4: `gh api 'repos/cafxx/matview/issues/comments?since=2026-12-29T05:00:00Z&per_page=100'` and
  `gh api repos/cafxx/matview/issues/<n>/comments`.
- C5: `gh api 'repos/cafxx/matview/actions/runs?created=>=2026-12-24&per_page=100&page=1..2'`;
  `gh api 'repos/cafxx/matview/actions/runs?branch=master&per_page=15'`; wall = `updated_at - run_started_at`.
- C6: `gh api 'repos/cafxx/matview/actions/runs/<id>/jobs?per_page=100'`, runner-min = sum of job walls.
- C7: `git log origin/master..origin/periodic/<b>` and `git diff --stat origin/master...origin/periodic/<b>`.

## KPIs

| Metric | Now | Previous (12-30) | 7 d ago | Trend | Command |
|---|---|---|---|---|---|
| Hours since last production landing | **154** (#505, 12-24 18:52) | 130 | 0 (#505 landed in window) | ↑ worse | C3 |
| Hours master CI red (latest push `5e4df71`, run 52388770405) | **55** | 31 | green | ↑ worse | C5 |
| Red master recorded in master `TODO.md` | no (only on audit branch) | no | – | → | `grep -n "52388770405" TODO.md` on master |
| Agent-mergeable PRs blocked only by red master | 2: #516 (51 h since MERGE on green), #518 (green MERGE 13 h ago) | 1 (#516) | – | ↑ | C4 |
| PRs merged 24 h / 7 d / 14 d | 0 / 5 / 21 | 0 / 6 / 35 | – | ↓ | C3 |
| PRs opened 24 h / 7 d | 2 (#519, #520) / 16 | – / 15 | – | → | C3 |
| Open PRs (production-changing) | 18 (16); 2 drafts (#510, #511) | 16 (15) | – | ↑ | C3 |
| Oldest open PR | #432, 424 h | #432, 399 h | – | ↑ | C3 |
| LEAD-HOLD, all > 72 h | 9 | 9 | – | → | C4 (no LEAD-RELEASE since 12-30) |
| Lead-ready PRs waiting (maintainer MERGE, lead lands) | 4: #506 (READY 142 h), #515, #517, #519 | 3 | – | ↑ | C3 + C4 |
| Top-level / all-level open TODO items (master) | 432 / 479 | 432 / 479 | 431 / – | → flat | C1 |
| 30 days ago (11-30 05:00, `72ef6af`) top-level | 106 | 106 | – | ×4.1 in 30 d | C1 |
| TODO `- [ ]` added / removed, TODO-DONE lines, 7 d (master) | 9 / 8 / 7 | 10 / 8 / 7 | – | → | C2 |
| Uncollected hunt findings (on `periodic/bughunt-*`) | **6** (3 P0, 2 P1, 1 P2) | 4 | 0 | ↑ | C7 |
| Collection PRs since 12-25 | 0 | 0 | – | stalled 6 d | C3 |
| Periodic branches with unlanded content > 3 d old | 9 (12-30 method; plus 4 younger) | 11 (all ages) | – | → | C7 |
| Duplicated periodic work (same change on two branches) | 2 pairs (tidy 12-19/22, tidy 12-30/31) | 1 pair | – | ↑ new | C7 |
| Undecided process-tweak commits | 13 (+2 today) | 10 | 5 | ↑ | `git log origin/master..HEAD` |
| PR CI runs 7 d: total / failed / cancelled | 50 / 14 / 7 | 47 / 13 / 7 | – | → | C5 |
| PR CI wall median, green runs 7 d (min) | 20.1 | 20.0 | 20.5 | → (north star 1) | C5 |
| Deferred sweep on an already-swept unchanged SHA | 1 run, 598 runner-min (52734896025) | not counted | – | new | C5 + C6 |
| Extended fuzz scheduled runs on `5e4df71` | 7 (fresh random seeds; kept) | – | – | → | C5 |
| Production commits on master since 12-24 | 0 | 0 | – | → | `git log --since=2026-12-24T19:00:00Z origin/master -- matview` |

KPI that moved most: red-master hours 31 → 55 with the count of green, MERGE-verdict PRs that only the
red master blocks going 1 → 2. The fix candidate (#520) exists but is production, so only the lead can
land it.

## Binding constraint: lead landing capacity, now a deadlock

Unchanged since 12-25 and now closed on both sides:
1. **Production path**: 154 h without a landing; 16 open production PRs, 4 lead-ready, 9 holds all
   > 72 h (6 of them 14 days old). No journal in `docs/provenance/journal/` after 12-24
   (`ls docs/provenance/journal | tail`): no lead session for 6.4 days.
2. **Agent path**: shut by the red master since 12-28 21:58. The maintainer correctly refuses to merge
   #516 and #518 (C4, 12-30 16:25: "The latest master push CI ... is red ... the lead needs to re-run that
   master job, or land the next master push"). Re-running to get green is forbidden by the owner's rules,
   and the fix (#520, or a repack) is a `.github` change: lead only. So every landing in the repository,
   docs and TODO collections included, waits for one lead session.
3. **Upstream keeps producing**: hunts 12-29/30/31 (6 findings, 3 P0), tidy 12-30/31, maintainer pushes
   to #519; 2 new PRs. All of it joins the queue.

Not the constraint: CI queue, maintainer latency (#519 reviewed 53 min after opening; #520 opened
20 min before this audit), hunter yield (6 new, 0 duplicates against each other: C7 titles compared).

## Quality of changes
- Post-merge defects: nothing merged since 12-28, so no new data. Trains t6/t7a still have no post-merge
  audit (UNVERIFIED, not clean).
- Pre-merge catches in the window: #519 red on its first head (new test module missing from the job
  inventory; fixed by the maintainer with 3 injected faults, all caught, C4 12-31 02:30). #518 fixes a
  docs-test failure that is on master in sandboxes without a `sqlite3` CLI (same comment).
- Recurring classes in new findings: numeric edge values (H29-01 NaN, H29-02 > 65 digits), key-identity
  attributes (H30-01 DEFERRABLE, H30-02 NOCASE/citext), and now CTE/derived-table maintenance cost
  (H31-01 inefficiency on three engines) and implicit `rowid` (H31-02 raw `ValueError`). Process gap: the
  generator dimensions proposed on 12-30 (constraint attributes, special numeric values) are still not
  in the hunter or fuzzer prompts; add "CTE chained or joined, derived table joined" and "implicit rowid
  projection" to the crafted families (text below).
- Flaky: the MySQL 9.7 timeout (duration tail, not a test failure) is the only red; libSQL segfault still
  open; #519 adds `PYTHONFAULTHANDLER=1` for its next occurrence. Mutation survivors: not measured.

## Agent process
- Rounds: #519 1 maintainer round with a push (squash, force-with-lease over its own earlier head);
  #518 2 reviews (second justified: CI went green); #517 2 reviews on one SHA (12-29, recorded then).
- Duplicated work: tidy 12-30 and tidy 12-31 both drop `SQLSelectAST.has_distinct` (12-31 adds one more
  removal). Cause: each periodic run starts from master and cannot see unlanded branches. Tweak J.
- Waiting on one role: the lead holds every landing (see constraint). Idle: master unchanged 56 h.
- Gates repeated without need: the deferred sweep re-ran the full 62-job matrix on the unchanged SHA
  `5e4df71` on 12-30 (598 runner-min, ≈ 2.8 green PR runs). Proposal K.

## Periodic tasks

| Task | Runs seen | New findings | On master | Lag | Value per run |
|---|---|---|---|---|---|
| bug hunt | 12-23, 24, 25, 29, 30, 31 | 2, 1, 1, 2, 2, 2 | up to 12-25 | 2-6 d and growing | high, but 0 since 12-25 reach master |
| collector | #503 #504 #507; none since 12-25 | – | – | 6 d | 0 (blocked: red master since 12-28; 12-26/27 UNVERIFIED) |
| tidy | 12-19, 22, 23, 30, 31 | 4 distinct changes in 5 runs | none | 0-12 d | ≈ 0 until landed; 2 duplicates |
| process efficiency | 12-25, 29, 30, 31 | 5, 5, 3, 2 tweaks | none | 1-6 d | 0 adopted |
| structural review / test quality | 12-23 / 12-19 | proposals / 5 mutants | no / no | 8 / 12 d | stranded |
| SQL quality audit | 12-28 | report | yes (#512) | 0 | collected |

## Tweak log

### Previous tweaks: none due (evaluation dates 2027-01-01, -05, -06, -08). Interim readings
| # | Tweak (commit) | On master | Interim reading (C3/C4/C5) |
|---|---|---|---|
| 1 | Lead queue first, 24 h (`e25fd53`) | no | lead-ready 3 → 4; #506 waits 142 h since READY. Due 2027-01-01: will read "not applied" |
| 2 | Holds expire at 72 h (`5013fea`) | no | holds > 72 h: 9 → 9 |
| 3 | Maintainer reviews only on change (`2782155`) | no | 0 unjustified repeats in 24 h (behaviour adopted without the text) |
| 4 | Design note before code (`214d732`) | no | no strategy series ran |
| 5 | Stranded output in TODO (`488f65c`) | no | updated again today |
| A | Lead decides each tweak in 7 d (`b90b63c`) | no | 13 undecided; the five 12-25 tweaks reach their 7 days on 2027-01-01 |
| B-C | Re-offer 1+2; stranded list (`e5b71ce`) | no | as above |
| D | Collector lands reports (prompt) | unknown | 0 collection PRs; blocked by red master regardless |
| E | Skip deferred sweep on unchanged SHA | no | first measured repeat: 598 runner-min on 12-30; re-offered as K |
| F | Red master stops the line (`458bfc5`) | no | red 55 h; the rule's "first item of the lead queue" cannot act without a lead session |
| G | Stranded list (`9038ae6`) | no | refreshed by today's commit |
| H | Drafts; close red idle PRs after 48 h (`c2210e6`) | no | #510 and #511 are now drafts (who converted them: UNVERIFIED); red idle non-held, non-draft PRs: 0 |
| I | MySQL 9.7 repack (proposal) | no | #520 is a narrower candidate; exact head green, but `MySQL 9.7 (suites+modules)` took 11.4 min on #520 and 11.4 min on #519 (`gh api repos/cafxx/matview/commits/<sha>/check-runs`): no measured gain from one sample each, so the timeout is UNVERIFIED as fixed |

### New tweaks (ranked by expected speed-up over cost and risk)
J. **Periodic runs start from their own unlanded output** (AGENTS.md after the bug-hunt section; commit
   `80c3ea0`). Evidence: 2 duplicated tidy changes in 5 tidy runs; 6 uncollected hunt findings a new hunt
   cannot see. Hypothesis: listing `periodic/*` first removes duplicate tidy work and duplicate findings at
   zero cost. Metric: periodic changes duplicated across branches (now 2 pairs), duplicate findings across
   uncollected hunt branches (now 0). Evaluate 2027-01-10. Revert if a run skips work that no branch actually
   covers (an observed false skip).
K. **Nightly deferred sweep skips an unchanged, already-green SHA** (proposal for the lead; `.github`
   change, no patch: `deferred-success` and `report-failure` treat a skip as failure, so the change needs a
   design choice and workflow tests the lead owns). Keep `release-watch` and `newest-engine-modules`
   (upstream-drift detectors) and the Sunday full sweep unconditional. Evidence: 598 runner-min on 12-30
   for a SHA swept green on 12-29. Hypothesis: on idle days it saves ≈ 600 runner-min per day without
   losing coverage of new code; image drift on rolling tags is still caught weekly and by the newest-engine
   job nightly. Metric: deferred runner-min per week on unchanged SHAs (now ≈ 600 per idle day). Evaluate 14
   days after landing. Revert if a rolling-tag regression is found later than the next Sunday run.
L. **Red-master and stranded entries refreshed** (TODO.md; commit `eb56d5f`): names #520 as fix candidate,
   #516/#518 as blocked, and adds `periodic/bughunt-2026-12-31`, `periodic/tidy-2026-12-31`. Metric: hours
   master red (55) and stranded branches (9 > 3 d). Evaluate 2027-01-07. Revert never (tracking only).
M. **WIP limit for process tweaks** (proposal for the auditor prompt, below). Evidence: 13 undecided commits
   stacked on four branches; 0 adopted in 6 days. Hypothesis: more wording does not raise throughput while
   nobody decides; one decision sitting does. Metric: undecided tweak commits (13; target ≤ 5). Evaluate
   2027-01-07. Revert if a measured, urgent defect in the process goes unrecorded because of the limit.

Proposed prompt text (scheduled tasks cannot be edited from here):
- All periodic tasks: "Before starting, fetch `refs/heads/periodic/*` and treat every branch not on master
  as done work: dedupe against it, build on it, never redo it."
- Hunter: as on 12-30 (constraint attributes of key columns; NaN, ±Infinity, -0.0, precision beyond the
  engine maximum), plus "CTEs chained, joined or combined with subqueries; derived tables joined; the
  implicit `rowid` and other pseudo-columns".
- Process-efficiency auditor: "If more than 10 tweak commits are undecided, apply no new AGENTS.md or
  CONTRIBUTING.md wording; record measurements, evaluate due tweaks and list one decision table for the
  owner (tweak, commit, recommendation)."
- Maintainer: "If master CI is red and the fix is an open PR, name that PR in your review of every
  blocked PR and in `TODO.md`; never re-run a job to get green."

## Burn-down and projected completion

| Area | Open now | Critical path |
|---|---|---|
| Red master | 1 (MySQL 9.7 timeout) | lead lands #520 (or a repack) |
| P0 divergences / test gaps | 182 under P0 (12-30 rule) + 3 uncollected | landing cadence |
| Production PR queue | 16 open, 9 held, 4 lead-ready | one lead session |
| Binder restructure | M1 in progress, M2-M7 open | M4 compile from bound form |
| Strategy ladder / efficiency | over-refusal and efficiency items + H31-01 | M5 key-scoped recompute |
| No-regex initiative | #469-#471 held 15 days | lead: release or close |
| Periodic output | 9 stranded branches > 3 d, 13 undecided tweak commits | one decision sitting |
| CI budget | median PR run 20.1 min; 2 jobs > 15 min | lead: #520, repack (I) |

Projection: 7 d master inflow 9 items + 6 uncollected = 15 (2.1/day), outflow 8 (1.1/day): net
≈ +1.0/day, so no finite completion date at current rates. With the 12-29 assumptions (one train per day
closing ≥ 8 items, inflow ≤ 2/day): 438 items at ≈ -6/day ≈ 73 days (mid-March 2027). Both UNVERIFIED.

## For the owner
- **Lead capacity (fourth report in a row; now a deadlock).** No production landing for 154 h, master
  red for 55 h, and every landing, docs included, waits for the lead. Recommendation, in order:
  (1) one lead session now: land #520 or #519 (both green; either makes a new master push that re-runs
  the gate; #520 shows no 9.7 speed-up in one sample, so keep tweak I open), then the maintainer merges
  #516/#518, then the remaining lead-ready PRs in one train;
  (2) decide option (a) from 12-30: a scheduled daily lead-train run with landing rights for
  READY-FOR-LEAD PRs under the full Landing-authority evidence bar, plus two weeks of post-merge audits.
- **One decision sitting for 13 process tweaks** on `periodic/process-efficiency-2026-12-31` (one commit
  each). Recommendation: take F, J, L, 1, 2, 5/G (unblocking and tracking), take H and 3 (already the
  observed behaviour), drop A if (a) above is adopted, decide 4 with the next strategy series.
- **Holds 14 days old** (#432 #452 #468-#471): close #469-#471 as superseded by #492 with residuals in
  `TODO.md`; decide the rest on their current diffs.
- **CI**: no paid runners; land #520 and decide K (≈ 600 runner-min per idle day). Merge queue still
  ineligible (user-owned repository); no transfer now.

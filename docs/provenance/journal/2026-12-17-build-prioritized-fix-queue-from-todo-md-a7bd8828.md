# Journal: Build prioritized fix queue from TODO.md

- Agent id: `a7bd882859abb8efb`
- Launched: 2026-12-17T10:37:06.808Z (UTC); last activity 2026-12-17T10:43:57.991Z
- Model: sonnet; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=sonnet`, `run_in_background=true`
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T10:37:06.808Z)

````text
Goal: turn the 402 open top-level TODO.md items of CAFxX/matview (git show origin/master:TODO.md; also nested sub-items that are independently fixable) into a FIX QUEUE that parallel fix agents can consume to close TODOs faster than they are created (current backlog: 402 open, +~30/day recently; we need >=30 closed/day via combined merge trains of ~8-10 reviewed fixes per CI run). Read AGENTS.md first (equivalence invariant, strategy ladder, refusal is last resort, README/TODO conventions) and the existing triage ~/.cache/matview-work/todo-triage-2026-12-15.md (classification categories incl. INEFFICIENCY, P0/P1 labels). Use a scratch worktree at origin/master under ~/.cache/matview-work/wt-fixq (read-only work; do not push anything; never touch /home/cafxx/matview). Deliver ~/.cache/matview-work/fixqueue.md: (1) per item one line: id (TODO.md line anchor/short slug), severity class (P0 wrong result / P1 / refusal over-refuse / inefficiency / test-infra / docs / cleanup), engine(s), area files touched (matview/... modules), has a deterministic repro in the item (Y/N), needs native engine (SQLite only / PG / MySQL / MariaDB), size (S: <1h agent work, M, L), risk (does it touch maintenance/planner/locking: needs Opus delta review), dependencies/conflicts with other items (same function/file region). (2) Group into BATCHES of 5-6 items each that are (a) disjoint in files/functions so branches merge without conflicts, (b) of the same engine/test infrastructure so one agent can run one native engine for the whole batch, (c) ordered: all P0 with repro first, then P1, then cheap high-count classes (docs/stale entries, dead code, duplicated tests, test-infra), then over-refusals the strategy ladder can replace with fallbacks. Make 10 batches (about 55 items), say which items you rejected as not actionable (need owner decision, no repro, too large: those become 'L: needs design' with one line why) and which TODO entries are stale/already fixed on master (verify by quickly grepping the code/tests; list them as 'close as done' candidates). (3) First 3 batches get a ready-to-use brief paragraph each (goal, items with line anchors, repro pointers, exact gates). Keep the file under 400 lines; context economy: process the TODO with scripts (ctx_execute-style), do not read all 1250 lines raw. Report <=6 lines: counts per class, the 10 batches (title + item count + engine), number of stale/closable entries, path of the file.
````

## Final report 1 (verbatim, handed back 2026-12-17T10:43:57.835Z)

````text
The fix queue is written: 164 lines, with a 402-row companion table. I ran no tests or engines, so "repro Y" means the item itself contains SQL or a test pointer.

- **Counts (402 open):** The class split is heuristic outside the batches.
  - By class: P0 wrong result 73, P1 wrong result or lifecycle 22, P1/other 75, refusal or over-refusal 44, inefficiency 38, test-infra 93, docs 24, cleanup 5, stale or duplicate 28.
  - By disposition: 57 batched, 242 backlog, 26 waiting for M4+, 49 need design or an owner decision. Some 115 items carry a repro.
- **Batches, in consumption order:**
  - B1 SQLite P0/P1 wrong-result and refusal (6; SQLite)
  - B2 PostgreSQL P0 (6; PG 18)
  - B3 MySQL/MariaDB registration raw errors and P0 (6; MySQL 8.4 and MariaDB 11.8)
  - B4 SQLite drift and nondeterminism admission (5; SQLite)
  - B5 PostgreSQL drift signature and FROM-shape discovery (6; PG 18 and 19)
  - B6 MySQL/MariaDB drift, reflection and session pins (6; MySQL 8.4/9.7 and MariaDB 11.8)
  - B7 docs, dead code and the TODO closure sweep (5 items plus the sweep; no engine)
  - B8 test-infra, flaky timing and CI guards (7; SQLite and CI files, with 3 PG 18 tests)
  - B9 SQLite inefficiency (5; SQLite)
  - B10 SQLite over-refusals and raw errors (5; SQLite)
  - B1, B3 and B7 are below the 55-item target at 57 total, and B8 holds 7 items.
- **Stale or closable:** 28 entries, each with its evidence from grep or files: 88-90, 91-92 (duplicates of item 14), 118, 163, 227, 268, 280, 313, 324, 531, 653, 656, 722, 724, 789, 817, 1101, 1103, 1105, 1107, 1125, 1197, 1199, 1201, 1256. Landing them in one commit puts train 1 at about 35 closed.
- **Rejected:**
  - 49 items need design or an owner decision, each with a one-line reason in section 5.
  - 26 wait for M4 to land, and 9 have no repro in the item.
  - Section 6 lists a wave-2 pool of 206 items grouped by engine.
- **Briefs and rules:** B1, B2 and B3 have ready briefs, and a common preamble to prepend covers worktree, gates, native containers and the report format. Fix branches must not edit `TODO.md`, because every fix touches it. The integrator closes the items in one commit.

Files are in `/home/cafxx/.cache/matview-work`:
- fixqueue.md
- fixqueue-items.tsv
- TODO.fixq.md
- wt-fixq/ (scratch worktree at 61102c61; remove it when no longer needed)

Nothing was pushed, and `/home/cafxx/matview` was not touched.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: mcp__plugin_context-mode_context-mode__ctx_execute x35, Bash x4, Write x1, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

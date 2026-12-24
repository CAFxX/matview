# Provenance index

Conventions: [README.md](README.md). Binding rules: `AGENTS.md`, section "Provenance". Times are UTC. Everything here was built on 2026-12-22 from the saved lead-session transcript and the saved agent transcripts of 2026-12-17 and 2026-12-18; texts in journals are verbatim copies.

## Decisions

- [0001-one-ci-run-per-merge-train](decisions/0001-one-ci-run-per-merge-train.md): 0001: Reviewed fixes land as merge trains, with one CI run per train  (Status: accepted)
- [0002-keep-exact-head-ci-rule-master-green](decisions/0002-keep-exact-head-ci-rule-master-green.md): 0002: Keep the exact-head CI rule; master must stay green  (Status: accepted)
- [0003-b5-pg-drift-catalog-before-after-diff](decisions/0003-b5-pg-drift-catalog-before-after-diff.md): 0003: PostgreSQL drift after `apply_schema_ddl` is found by a catalog before/after diff, not by recognising the script's text  (Status: accepted)
- [0004-b6-quotient-aggregates-group-recompute-then-full-refresh](decisions/0004-b6-quotient-aggregates-group-recompute-then-full-refresh.md): 0004: MySQL/MariaDB aggregates over a quotient are recomputed by the engine (group recompute, full refresh for joins and unindexed tables), not folded  (Status: accepted for the group-recompute routing)
- [0005-b6b-narrow-mysql-session-pins](decisions/0005-b6b-narrow-mysql-session-pins.md): 0005: MySQL/MariaDB triggers pin only the session settings a view's expressions can read  (Status: accepted on branch `fix/b6b`)
- [0006-b11-oracle-exactness](decisions/0006-b11-oracle-exactness.md): 0006: The differential oracle compares exactly (type class, float bit pattern, Decimal digits); the only permitted bridge is the emulated SQLite adapter  (Status: accepted on branch `fix/b11`)
- [0007-remove-numeric-error-budget-from-oracle](decisions/0007-remove-numeric-error-budget-from-oracle.md): 0007: The numeric error budget in the test oracle is deleted; drift is fixed in the maintenance strategy, not budgeted  (Status: accepted)
- [0008-b9-strict-integer-keys-and-unique-index-limit](decisions/0008-b9-strict-integer-keys-and-unique-index-limit.md): 0008: SQLite scoped self-join recompute accepts an INTEGER key only from a STRICT table; a unique index added after registration is a documented limited cell, reported as drift  (Status: accepted)
- [0009-b8-delete-the-rowid-guard](decisions/0009-b8-delete-the-rowid-guard.md): 0009: The subquery guard on the SQLite rowid rewrite is deleted as unreachable code  (Status: accepted)
- [0010-periodic-tasks-run-as-cloud-scheduled-tasks](decisions/0010-periodic-tasks-run-as-cloud-scheduled-tasks.md): 0010: Periodic project work (bug hunt, structural review, cleanup, test-quality sweep, maintainer) runs as cloud scheduled tasks  (Status: accepted)
- [0011-maintainer-touch-ups-and-todo-collection-duty](decisions/0011-maintainer-touch-ups-and-todo-collection-duty.md): 0011: The hourly cloud maintainer fixes touch-ups itself and collects `periodic/*` TODO branches daily  (Status: accepted)
- [0012-soundness-by-construction-over-text-classifiers](decisions/0012-soundness-by-construction-over-text-classifiers.md): 0012: Soundness by construction: no classifier that reads statement text, tokens or class names; use resolved references, positive allow-lists and catalog diffs  (Status: accepted)
- [0013-mysql-reader-view-derived-table-instead-of-temptable](decisions/0013-mysql-reader-view-derived-table-instead-of-temptable.md): 0013: The MySQL reader view reads the store through a merged derived table instead of `ALGORITHM = TEMPTABLE`; MariaDB keeps TEMPTABLE  (Status: accepted)
- [0014-fix-factory-batches-reviews-and-trains](decisions/0014-fix-factory-batches-reviews-and-trains.md): 0014: Open TODO items are closed through a "fix factory": ranked batches, side branches, Opus delta reviews that are never slowed, assembled trains  (Status: accepted)

## Journals (one per agent run; 2026-12-17 onwards)

Each journal holds the brief and every follow-up verbatim, the final report(s) verbatim, and the agent's own compaction summaries (the only work log that exists). "Reviewer" runs are independent Opus reviews of the branch named in the description; depth-2 runs were launched by a fix agent (parent named in the journal header).


### 2026-12-17

- [Find routine fire API details](journal/2026-12-17-find-routine-fire-api-details-ad5e4254.md): `ad5e4254`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Build zero-token maintainer gate workflow](journal/2026-12-17-build-zero-token-maintainer-gate-workflow-a559f2a5.md): `a559f2a5`, sonnet, depth 1, 0 report(s), 0 follow-up(s)
- [Finish tier2 PR 450 and verify 449](journal/2026-12-17-finish-tier2-pr-450-and-verify-449-a667d2c7.md): `a667d2c7`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Opus review of TIMESTAMP redo branch](journal/2026-12-17-opus-review-of-timestamp-redo-branch-a06efd18.md): `a06efd18`, opus, depth 1, 1 report(s), 0 follow-up(s)
- [Rebuild PR 398 SUM overflow fix](journal/2026-12-17-rebuild-pr-398-sum-overflow-fix-aab62149.md): `aab62149`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Fix review findings on TIMESTAMP branch](journal/2026-12-17-fix-review-findings-on-timestamp-branch-a08c5763.md): `a08c5763`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Opus review of tier2 branch](journal/2026-12-17-opus-review-of-tier2-branch-a018efdc.md): `a018efdc`, opus, depth 1, 1 report(s), 0 follow-up(s)
- [Delta review of TIMESTAMP branch fixes](journal/2026-12-17-delta-review-of-timestamp-branch-fixes-a276e517.md): `a276e517`, opus, depth 1, 1 report(s), 0 follow-up(s)
- [Opus review of SUM overflow branch](journal/2026-12-17-opus-review-of-sum-overflow-branch-ab8ef46d.md): `ab8ef46d`, opus, depth 1, 1 report(s), 0 follow-up(s)
- [Fix review findings on train/398](journal/2026-12-17-fix-review-findings-on-train-398-ab9cfdfe.md): `ab9cfdfe`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Fix generated-column P0 on train/414b](journal/2026-12-17-fix-generated-column-p0-on-train-414b-a0d7fc8e.md): `a0d7fc8e`, sonnet, depth 1, 3 report(s), 0 follow-up(s)
- [Fix SQLite regressions on train/tier2](journal/2026-12-17-fix-sqlite-regressions-on-train-tier2-ab58429c.md): `ab58429c`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Analyse and design CI job repack](journal/2026-12-17-analyse-and-design-ci-job-repack-a1a07be9.md): `a1a07be9`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Assemble merge train 1217 locally](journal/2026-12-17-assemble-merge-train-1217-locally-aed48632.md): `aed48632`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Opus delta review of train fix commits](journal/2026-12-17-opus-delta-review-of-train-fix-commits-ae915bd4.md): `ae915bd4`, opus, depth 1, 1 report(s), 0 follow-up(s)
- [Fix SUM(DISTINCT) cost regression on PR 486](journal/2026-12-17-fix-sum-distinct-cost-regression-on-pr-486-add6090b.md): `add6090b`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Find cheaper MySQL reader-view read-only guard](journal/2026-12-17-find-cheaper-mysql-reader-view-read-only-guard-acf4a46c.md): `acf4a46c`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Efficiency audit of generated SQL vs hand-written optimum](journal/2026-12-17-efficiency-audit-of-generated-sql-vs-hand-writte-a2f25b13.md): `a2f25b13`, opus, depth 1, 1 report(s), 0 follow-up(s)
- [Opus review of SUM(DISTINCT) fold fix](journal/2026-12-17-opus-review-of-sum-distinct-fold-fix-a0aa8e0e.md): `a0aa8e0e`, opus, depth 1, 1 report(s), 0 follow-up(s)
- [Build prioritized fix queue from TODO.md](journal/2026-12-17-build-prioritized-fix-queue-from-todo-md-a7bd8828.md): `a7bd8828`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Fix batch B1 (SQLite P0/P1)](journal/2026-12-17-fix-batch-b1-sqlite-p0-p1-a3eb13b4.md): `a3eb13b4`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Fix batch B2 (PostgreSQL P0)](journal/2026-12-17-fix-batch-b2-postgresql-p0-aae6ac77.md): `aae6ac77`, sonnet, depth 1, 3 report(s), 4 follow-up(s)
- [Fix batch B3 (MySQL/MariaDB P0)](journal/2026-12-17-fix-batch-b3-mysql-mariadb-p0-a8d585a5.md): `a8d585a5`, sonnet, depth 1, 3 report(s), 3 follow-up(s)
- [Opus review of MySQL reader view change](journal/2026-12-17-opus-review-of-mysql-reader-view-change-a02a88a9.md): `a02a88a9`, opus, depth 1, 1 report(s), 0 follow-up(s)
- [Adversarial review of B2 diffs](journal/2026-12-17-adversarial-review-of-b2-diffs-acbefed6.md): `acbefed6`, opus, depth 2, 1 report(s), 0 follow-up(s)
- [Opus review of fix/b1](journal/2026-12-17-opus-review-of-fix-b1-a864a475.md): `a864a475`, opus, depth 1, 1 report(s), 0 follow-up(s)
- [Fix batch B4 (SQLite drift, nondeterminism)](journal/2026-12-17-fix-batch-b4-sqlite-drift-nondeterminism-abc932b3.md): `abc932b3`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Apply B1 review follow-ups](journal/2026-12-17-apply-b1-review-follow-ups-af0836b6.md): `af0836b6`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Opus review of B3 production diff](journal/2026-12-17-opus-review-of-b3-production-diff-ab280076.md): `ab280076`, opus, depth 2, 1 report(s), 0 follow-up(s)
- [Opus review of fix/b4](journal/2026-12-17-opus-review-of-fix-b4-a35868a8.md): `a35868a8`, opus, depth 1, 1 report(s), 0 follow-up(s)
- [Fix batch B10 (SQLite over-refusals)](journal/2026-12-17-fix-batch-b10-sqlite-over-refusals-aecd23ec.md): `aecd23ec`, sonnet, depth 1, 5 report(s), 4 follow-up(s)
- [Fix B4 regression on MySQL/MariaDB apply_schema_ddl](journal/2026-12-17-fix-b4-regression-on-mysql-mariadb-apply-schema-aa370d96.md): `aa370d96`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Opus delta review of B4 regression fix](journal/2026-12-17-opus-delta-review-of-b4-regression-fix-a4e09d1e.md): `a4e09d1e`, opus, depth 1, 2 report(s), 1 follow-up(s)
- [Opus review of fix/b10](journal/2026-12-17-opus-review-of-fix-b10-ae2de56f.md): `ae2de56f`, opus, depth 1, 1 report(s), 1 follow-up(s)
- [Opus delta review of B10 fixes](journal/2026-12-17-opus-delta-review-of-b10-fixes-af742d78.md): `af742d78`, opus, depth 1, 3 report(s), 2 follow-up(s)
- [Opus review of fix/b2](journal/2026-12-17-opus-review-of-fix-b2-a10518a3.md): `a10518a3`, opus, depth 1, 1 report(s), 0 follow-up(s)
- [Opus review of fix/b3](journal/2026-12-17-opus-review-of-fix-b3-a03eb2ac.md): `a03eb2ac`, opus, depth 1, 1 report(s), 0 follow-up(s)
- [Assemble train 3 (b1+b4+ro-view+TODO)](journal/2026-12-17-assemble-train-3-b1-b4-ro-view-todo-a8958642.md): `a8958642`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Opus delta review of B3 fix](journal/2026-12-17-opus-delta-review-of-b3-fix-a3b7482d.md): `a3b7482d`, opus, depth 1, 2 report(s), 2 follow-up(s)

### 2026-12-18

- [CI cost reduction round 2](journal/2026-12-18-ci-cost-reduction-round-2-a7dc674d.md): `a7dc674d`, opus, depth 1, 1 report(s), 0 follow-up(s)
- [Update cloud hunter and maintainer prompts](journal/2026-12-18-update-cloud-hunter-and-maintainer-prompts-ae3db8df.md): `ae3db8df`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Fix batch B6 MySQL/MariaDB P1](journal/2026-12-18-fix-batch-b6-mysql-mariadb-p1-a79a6d8f.md): `a79a6d8f`, sonnet, depth 1, 3 report(s), 2 follow-up(s)
- [Fix batch B5 PostgreSQL P1](journal/2026-12-18-fix-batch-b5-postgresql-p1-af131444.md): `af131444`, sonnet, depth 1, 6 report(s), 5 follow-up(s)
- [Opus delta review of B2 fix](journal/2026-12-18-opus-delta-review-of-b2-fix-a453be46.md): `a453be46`, opus, depth 1, 2 report(s), 1 follow-up(s)
- [Opus review of PG drift change](journal/2026-12-18-opus-review-of-pg-drift-change-ab4d1c1f.md): `ab4d1c1f`, opus, depth 2, 1 report(s), 0 follow-up(s)
- [Opus review of B5 PG drift fixes](journal/2026-12-18-opus-review-of-b5-pg-drift-fixes-a00d8cdf.md): `a00d8cdf`, opus, depth 1, 5 report(s), 4 follow-up(s)
- [Fix batch B9 SQLite inefficiency](journal/2026-12-18-fix-batch-b9-sqlite-inefficiency-a5eb7377.md): `a5eb7377`, sonnet, depth 1, 3 report(s), 2 follow-up(s)
- [Assemble merge train 4](journal/2026-12-18-assemble-merge-train-4-ae547e25.md): `ae547e25`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Adversarial review of B6 diff](journal/2026-12-18-adversarial-review-of-b6-diff-ac740487.md): `ac740487`, opus, depth 2, 1 report(s), 0 follow-up(s)
- [Opus review of B9 SQLite perf diff](journal/2026-12-18-opus-review-of-b9-sqlite-perf-diff-a75399d1.md): `a75399d1`, opus, depth 2, 1 report(s), 0 follow-up(s)
- [Opus review of B6 MySQL/MariaDB fixes](journal/2026-12-18-opus-review-of-b6-mysql-mariadb-fixes-a06091fb.md): `a06091fb`, opus, depth 1, 4 report(s), 3 follow-up(s)
- [Opus review of B9 SQLite efficiency](journal/2026-12-18-opus-review-of-b9-sqlite-efficiency-a728d06c.md): `a728d06c`, opus, depth 1, 2 report(s), 1 follow-up(s)
- [Fix batch B8 test-infra flaky/guards](journal/2026-12-18-fix-batch-b8-test-infra-flaky-guards-a5ed81ff.md): `a5ed81ff`, sonnet, depth 1, 2 report(s), 1 follow-up(s)
- [Opus review of B8 test-infra branch](journal/2026-12-18-opus-review-of-b8-test-infra-branch-aad455e9.md): `aad455e9`, opus, depth 1, 1 report(s), 0 follow-up(s)
- [Assemble merge train 5](journal/2026-12-18-assemble-merge-train-5-aab8ce04.md): `aab8ce04`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Opus review of train 5 integration](journal/2026-12-18-opus-review-of-train-5-integration-a5c870d4.md): `a5c870d4`, opus, depth 1, 1 report(s), 0 follow-up(s)
- [Fix batch B6b MySQL pins and quotient routing](journal/2026-12-18-fix-batch-b6b-mysql-pins-and-quotient-routing-a2214352.md): `a2214352`, sonnet, depth 1, 1 report(s), 0 follow-up(s)
- [Fix batch B11 oracle exactness](journal/2026-12-18-fix-batch-b11-oracle-exactness-a8ff4023.md): `a8ff4023`, sonnet, depth 1, 2 report(s), 1 follow-up(s)
- [Survey sibling oracle comparison helpers](journal/2026-12-18-survey-sibling-oracle-comparison-helpers-a6d5b059.md): `a6d5b059`, sonnet, depth 2, 1 report(s), 0 follow-up(s)
- [Adversarial review of fix/b6b](journal/2026-12-18-adversarial-review-of-fix-b6b-aef714f1.md): `aef714f1`, opus, depth 2, 1 report(s), 0 follow-up(s)
- [Opus review of B11 oracle exactness](journal/2026-12-18-opus-review-of-b11-oracle-exactness-a94582ce.md): `a94582ce`, opus, depth 1, 1 report(s), 0 follow-up(s)
- [Fix batch B12 SQLite result affinity](journal/2026-12-18-fix-batch-b12-sqlite-result-affinity-aed87727.md): `aed87727`, sonnet, depth 1, 0 report(s), 1 follow-up(s)
- [Adversarial review of SQLite affinity fix](journal/2026-12-18-adversarial-review-of-sqlite-affinity-fix-aafff1b5.md): `aafff1b5`, opus, depth 2, 1 report(s), 0 follow-up(s)

### 2026-12-22

Agent ids are not recorded in the saved files below (the runs wrote their own journals); entries say so instead of inventing one. The reviews of `fix/b12`, `fix/b12b` and `fix/b13` are the record of reviews of work that is not in merge train 6; they are kept because their findings drive the open TODO items.

- [Assemble merge train 6](journal/2026-12-22-train-6-assembly.md): sonnet, depth 1, 1 report(s), 0 follow-up(s), agent id not recorded
- [Periodic tidy and quality branches](journal/2026-12-22-periodic-tidy-quality.md): sonnet, depth 1, journal written by the agent itself (agent id not recorded)
- [Post-merge adversarial audit of the PRs landed by the maintainer (beb29b56..0ea9a65b)](journal/2026-12-22-post-merge-audit-of-landed-prs.md): model not recorded, depth 1, 1 report(s), 0 follow-up(s), agent id not recorded
- [Adversarial review of fix/b12 (SQLite result affinity), first look](journal/2026-12-22-review-of-fix-b12-sqlite-affinity.md): opus, depth 1, 1 report(s), 0 follow-up(s), agent id not recorded
- [Adversarial review of fix/b12b @1dcc0efa, third look](journal/2026-12-22-review-of-fix-b12b-third-look.md): opus, depth 1, 1 report(s), 0 follow-up(s), agent id not recorded
- [Adversarial review of fix/b12b @687eb9c0, fourth look (b12c)](journal/2026-12-22-review-of-fix-b12b-fourth-look.md): opus, depth 1, 1 report(s), 0 follow-up(s), agent id not recorded
- [Adversarial review of fix/b13 @a0321ca7 (regressions found by the audit)](journal/2026-12-22-review-of-fix-b13.md): opus, depth 1, 1 report(s), 0 follow-up(s), agent id not recorded
- [Carry PR 500 (WINDOW/OFFSET/FETCH as column names) to mergeable state on fix/p500](journal/2026-12-22-pr500-window-offset.md): sonnet, depth 1, journal written by the agent itself (agent id not recorded)
- [Adversarial review of PR 498 @f09fbd4f (PostgreSQL transition-table name collisions)](journal/2026-12-22-review-of-pr-498-transition-tables.md): opus, depth 1, 1 report(s), 0 follow-up(s), agent id not recorded
- [Adversarial review of PRs 499 and 500](journal/2026-12-22-review-of-prs-499-and-500.md): opus, depth 1, 1 report(s), 0 follow-up(s), agent id not recorded
- [Adversarial review of fix/p500 @3a48b1f3 (rework of PR 500), first look](journal/2026-12-22-review-of-fix-p500-first-look.md): opus, depth 1, 1 report(s), 0 follow-up(s), agent id not recorded
- [Delta adversarial review of fix/p500 @c81801da, second look](journal/2026-12-22-review-of-fix-p500-delta.md): opus, depth 1, 1 report(s), 0 follow-up(s), agent id not recorded

### 2026-12-24

- [Assemble merge train 7a (PR 498 + fix/p500 + review journals)](journal/2026-12-24-train-7a-assembly.md): sonnet, depth 1, 1 report(s), 0 follow-up(s), agent id not recorded

## PROVENANCE MISSING

Entries use the form `PROVENANCE MISSING: <what>, re-derived on <date> by <who>`.

- PROVENANCE MISSING: agent runs launched before 2026-12-17 (about 430 launches between 2026-11-17 and 2026-12-16, for example the 2026-12-16 PR 460/467/478/481/482/483 review and fix agents, the version-trim agent and the TIMESTAMP zone fix), no journals, re-derived on: not yet. Their transcripts exist outside the repo and could be journaled the same way.
- PROVENANCE MISSING: the owner's reasons for decisions before 2026-12-17 that later records depend on (the no-tolerance rule of 2026-11-17, the 2026-11-10 introduction of numeric error budgets, the "master must always be green" directive, the guarantee-levels design of 2026-12-04, "registration is proof" of 2026-12-15, the supported-versions policy of 2026-12-16). Only commit messages, AGENTS.md text and the lead's private memory notes survive, re-derived on: not yet.
- PROVENANCE MISSING: the 2026-11-17 probe that established that GitHub auto-merge is unsupported for stacked PRs and that the merge queue is unavailable for a user-owned repository (AGENTS.md states the result, the probe output is not saved), re-derived on: not yet.
- PROVENANCE MISSING: the full text of the five cloud scheduled-task prompts as created on 2026-12-17 and as revised on 2026-12-18 (kept only in the cloud task configuration and in the lead's scratch files `hunter-prompt.txt` and `maint-prompt.txt` outside the repo), re-derived on: not yet.
- PROVENANCE MISSING: the runs of the cloud tasks themselves (hunter, tidy, structural review, maintainer sessions, for example the one that opened PR 488): their transcripts are not part of the lead session, re-derived on: not yet.
- PROVENANCE MISSING: the lead session's own reasoning and work log. What survives are its messages to the owner, its briefs to agents (in the journals) and its context-compaction summaries; the decision records written from them are labelled by source. Re-derived on: not yet.
- PROVENANCE MISSING: a final report for B12 (SQLite result affinity, agent `aed8772714cf05b7d`): the run had not handed back when the session ended (it was resumed by a follow-up on 2026-12-22 06:37 UTC; no hand-back is in the saved transcript), and `fix/b12` was not on `origin` when this index was written. Re-derived on: not yet.
- PROVENANCE MISSING: a report for the zero-token maintainer gate agent (`a559f2a5e39d0d85b`): stopped at the owner's instruction, nothing pushed.
- PROVENANCE MISSING: work logs of agents that never compacted their context: only their briefs, follow-ups and reports exist (their tool calls are in transcripts outside the repo).
- PROVENANCE MISSING: the per-batch item lists (`fixqueue.md`, `fixqueue-items.tsv`) and the TODO-ready notes (`train4-todo-notes.md`, `train5-todo-notes.md`, `train6-todo-notes.md`, `fixb11-todo.txt`) used by the lead and the assemblers, which live in `~/.cache/matview-work` outside the repo; the resulting TODO entries are in `TODO.md` and `TODO-DONE.md` history. Update 2026-12-22: the content of `train6-todo-notes.md` and `fixb11-todo.txt` was applied to `TODO.md`/`TODO-DONE.md` by the `docs(todo)` commit of merge train 6; the files themselves are still not in the repository.
- PROVENANCE MISSING: this provenance-building run itself (agent `acc4f8c31c9e4bd51`) is not journaled; its purpose and scope are stated in the commit body of the `docs/provenance` branch.

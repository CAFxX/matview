# Journal: assemble merge train 7a (`train/t7a`), 2026-12-24

Agent: Sonnet 5.5 subagent of the coordinating session `013hkWpA66GGXMMCT1ncuQv6` (agent id not recorded). Worktree `~/.cache/matview-work/wt-t7a`.

## Brief (verbatim)

````text
You assemble MERGE TRAIN 7a for CAFxX/matview: one combined branch `train/t7a` of two already-reviewed side branches, validated by ONE local full gate, then pushed (no PR: the lead opens it). Read /home/cafxx/matview/AGENTS.md first. HARD RULES: /home/cafxx/matview is the USER's checkout: never edit, commit, checkout, pull or `git stash` there (stash is shared across worktrees: NEVER use it); work only in a worktree `git fetch origin && git worktree add ~/.cache/matview-work/wt-t7a -b train/t7a origin/master`; read-only python /home/cafxx/matview/.venv/bin/python (do not modify that venv); shared host: `nice -n 15`, <=2 heavy processes, check `uptime`; other agents work in the shared scratchpad: do not touch files you did not create; context-mode: redirect long output to files, print tails/verdicts. Containers: prefix `t7a-`, `--memory 2000m`, ONE at a time, `docker rm -fv` when done. Your previous colleague's scripts for train 6 are reusable: ~/.cache/matview-work/t6-scripts/ (mutants.py name-diff, gate commands in ~/.cache/matview-work/t6-scripts/ and t5-scripts/ for the SQLite pool as CI runs it).
CONTENT (in this order; keep original commits and messages; `git cherry-pick -x`; each branch's commits relative to master): (1) origin/fix/pr498-test (it is stacked on origin/fix/refuse-reserved-prefix-relations = PR https://github.com/CAFxX/matview/pull/498: take all commits of both that are not on master: PostgreSQL transition-table names that cannot collide with user relations + 2 tests + 7 curated mutants); (2) origin/fix/p500 (rework of PR 500: WINDOW/OFFSET/FETCH as column names; take every commit not on master, including its journal commits; its base is master 4df13216 and may contain PR 500's own 2 commits); (3) ONE docs(provenance) commit copying these journals into docs/provenance/journal/ (date-slug names, update docs/provenance/INDEX.md): ~/.cache/matview-work/review-pr498-2026-12-22.md, review-pr499-500-2026-12-22.md, review-p500-2026-12-22.md, review-p500b-2026-12-22.md (privacy grep as train 6: no personal names/emails/tokens; note `sk-` false positives like 'task-notification' are fine: strip `<task-notification>` blocks if present). Do NOT include fix/b13, fix/p499*, fix/b12b (still in review). Conflicts: expected small (TODO.md, TODO-DONE.md, mutation_testing.py, test files): resolve by understanding both sides, never by taking one side.
MUTANT PRESERVATION: run `python3 ~/.cache/matview-work/t6-scripts/mutants.py` (lists master vs tree mutant names, fails if master's are missing) after every conflict resolution and at the end (master names: origin/master; expected: tree = master + 7 (498 test) + 42-46 (p500) new ones, 0 missing; p500 re-anchored 4 master SQLite keyword mutants under their own names: that is allowed if the name stays).
GATES (once, at the end, on the final tree): ruff (`uvx 'ruff>=0.17.6,<0.18' check .`), pyright 0 errors (`/home/cafxx/matview/.venv/bin/pyright --pythonpath /home/cafxx/matview/.venv/bin/python`), presubmit/matrix/no-regex tests, README examples, `scripts/sql_showcase.py --check`, the SQLite pool exactly as CI runs it (`--jobs 2`), the full curated mutant list (`--jobs 2`; all killed), native modules touched: MySQL 8.4 (test_binding and the p500 native class), MariaDB 11.8 (same), PG 18 (test_generated_code_environment + test_binding PG classes + the 498 native tests), one container at a time. Root-cause any failure (never re-run to green; a fix goes in a small commit with a why-body). Push `git push --set-upstream origin train/t7a`, verify `git ls-remote` equals local HEAD. Last commit: journal docs/provenance/journal/2026-12-24-train-7a-assembly.md (this brief verbatim, work log with every conflict and its resolution, gate outputs summarized, verbatim final report). Trailers on every commit you create: `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>` and `Claude-Session: https://claude.ai/code/session_013hkWpA66GGXMMCT1ncuQv6`. REPORT (<=10 lines): head SHA, commit count, conflicts resolved, gate results with durations, mutant counts before/after (none lost), anything unresolved, what you deleted.
````

## Work log

Worktree `~/.cache/matview-work/wt-t7a`, branch `train/t7a` from origin/master 56f1f89c (master did not move during the run). Scripts: `~/.cache/matview-work/t7a-scripts/{run.py,eng.py}` (copies of the t6 runners pointing at wt-t7a), logs in `~/.cache/matview-work/t7a-logs/`.

Commits (oldest first, `git log --oneline origin/master..HEAD` before this journal; every cherry-pick used -x):

c31835f5 docs(provenance): journals of the reviews of PR 498, PRs 499/500 and fix/p500
3f849704 docs(provenance): journal round 3 of the PR 500 rework (delta review fixes)
9ade9075 perf(frontend): decide the OFFSET-after-LIMIT rule in one pass over the tokens
efd14a0a docs: refresh the H22-02 counts and a test docstring that no longer matched the code
58fcb7b2 docs(todo): H22-09 reproduces on PostgreSQL 18 once the WHERE reads the alias
0985429b test(frontend): a WINDOW clause after `)` is not a PostgreSQL name position
69de770a docs(provenance): journal round 2 of the PR 500 rework (review fixes)
959a8137 docs(todo): record the keyword-named table alias and the SQLite label-case divergences
7798e2bd test(frontend): pin the survivors of the review's fault injection; re-derive the curated mutants
889efa25 fix(frontend): PostgreSQL window/offset/fetch are names after AS and after a dot
5409fc93 fix(frontend): OFFSET is the clause when a LIMIT of its own SELECT precedes it
7644010c docs(provenance): journal of the PR 500 rework (WINDOW/OFFSET/FETCH as column names)
245c2cc0 docs(todo): H22-02 is fixed on every engine it affected; re-derive the entry
59ff593e test(mutation): 42 curated mutants for the keyword-or-name decision
b7b5993b fix(frontend): quote a WINDOW/OFFSET/FETCH name by what follows it, not by what precedes it
00cd57db test(frontend): cover the remaining operand-position WINDOW/OFFSET/FETCH shapes (H22-02)
1859cdda fix(frontend): do not treat operand-position WINDOW/OFFSET/FETCH as trailing clause (H22-02)
dc1d49a4 test(postgres): pin every transition-table name use to the chosen names (PR 498 review survivors)
4e420405 fix(postgres): fail closed when collecting transition-table collisions; test the renamed delta path
085333f3 fix(postgres): avoid transition-table name collisions with user relations (H22-03)

### Conflicts and resolutions

1. `085333f3` (498 base commit): `mutation_testing.py` only. Master had appended the four `diagnostics-*` mutants where the commit appends the three `pg-transition-table-collision-*` mutants (both at the end of the tuple). Kept both: master's last mutant closed with its own `),`, the commit's three after it. mutants.py: 540 master, 543 tree, 0 missing.
2. `1859cdda` (p500 `a9403b81`): `TODO-DONE.md` (H22-03 fixed entry from 498 vs H22-02 fixed entry from p500: both kept, one line each), `TODO.md` (498 had rewritten H22-03 to its remaining non-P0 parts and left H22-02 open; p500 fixed H22-02 and kept the old H22-03 text: kept p500's H22-02 remainder and 498's rewritten H22-03), `mutation_testing.py` (498's seven mutants vs p500's two clause-scanner mutants at the same tuple end: kept both at this point), `test_binding.py` (`TransitionTableCollisionTests` from 498 vs `WindowKeywordClauseTests` from p500, both new classes at the same place: kept both, two blank lines apart).
3. `00cd57db` (`51ee4f10`): `TODO-DONE.md` (p500's rewritten H22-02 line replaces the older H22-02 line from the previous commit, H22-03 line from 498 kept) and `TODO.md` (p500's two residual H22-02 entries replace the older one; 498's rewritten H22-03 kept, p500's stale H22-03 dropped, because 498 already fixed the P0 part).
4. `59ff593e` (`9f1dd204`, the 42 curated mutants): its commit message says it drops the two mutants the PR added (they anchored on the scanner change that p500 reverts). Git's textual conflict mixed that removal with 498's block, so the two clause-scanner mutants were removed from the tree on purpose, then the commit's patch was applied with `git apply --3way` and its one remaining conflict (both sides append at the end of the tuple) resolved by keeping 498's seven mutants followed by the 38 new ones. mutants.py: tree 588, 0 missing.
5. `245c2cc0` (`b28e09e8`): `TODO-DONE.md` (same as 3: H22-03 from 498 kept, p500's new H22-02 text) and `TODO.md` (the open H22-02 entries removed because the commit fixes H22-02 on every engine; 498's remaining H22-03 kept).
6. `889efa25` (`4bd830f6`) and `efd14a0a` (`610f0a6e`): `TODO-DONE.md` only, same resolution as 5 (H22-03 line from 498, then p500's H22-02 line).
7. All other commits applied cleanly (the journal commits, the `perf(frontend)`, the test commits, the `docs(todo)` H22-09 commit).

mutants.py after each resolution: 543 (after 1), 550 (after 498's three commits), 552 (after 2), 588 (after 4), 593 at the end (53 new = 10 from 498 + 43 from p500, equal by name to the union of the two branches' new mutants); master 540; missing 0 every time. No `<<<<<<<` markers anywhere (`git grep`).

Provenance docs commit (`c31835f5`): the four review journals copied byte-for-byte as `2026-12-22-review-of-pr-498-transition-tables.md`, `-review-of-prs-499-and-500.md`, `-review-of-fix-p500-first-look.md`, `-review-of-fix-p500-delta.md`, four INDEX.md entries added. Privacy grep (emails, `sk-`/`ghp_`/AKIA tokens, password/token assignments, `Authorization`): no emails or tokens; only local `/home/cafxx` paths (present in 63 existing journals) and the throwaway test containers' default password `password` (also in CI config). No `<task-notification>` blocks present, nothing stripped.

### Gates (final tree c31835f5 plus this journal; host load 6 to 12, other agents active)

- ruff 0.17 `check .`: all checks passed. pyright (user venv python): 0 errors, 16 s.
- SQLite job steps 4,5,6,7,9,10 (matrix, presubmit, CI retry, master lookup, runtime boundaries, no-regex guard): rc=0, 6,6,0,3,0,1 s. `sql_showcase.py --check`: rc=0.
- SQLite pool step 12 (75 tasks incl. README examples and showcase check, `--jobs 4` rewritten to `--jobs 2`): rc=0, 599 s; steps 13 (census), 16-22: rc=0, 1 to 7 s each.
- Curated mutants (sqlite-mutation step, `--jobs 2`): "Mutation testing passed: 593/593 curated mutants killed", 784 s.
- PG 18.7 (container `t7a-pg18`, 2000m, removed): tasks test_binding, test_generated_code_environment, test_p1_pg_transition_vectorization, `--jobs 2`: rc=0, 161 s; test_binding 68 tests OK (7 skipped, the MySQL-only ones), TransitionTableCollisionTests native tests ran.
- MySQL 8.4 (`t7a-mysql84`, removed): test_binding rc=0, 34 s, 68 tests OK. MariaDB 11.8 (`t7a-maria118`, jemalloc as CI, removed): test_binding rc=0, 30 s, 68 tests OK; `test_native_keyword_named_columns_match_the_live_view` ran (not skipped) on both.
- Not exercised: PG 15/19, MySQL 9.7, MariaDB 10.11/12.3, Python 3.15 and the sqlite-compat drivers, the test_matview_sync engine suites on the servers, CI itself.

## Final report (verbatim)

````text
Train 7a pushed: origin/train/t7a, 21 commits on master 56f1f89c (3 from fix/pr498-test incl. PR 498's two, 16 from fix/p500, 1 docs(provenance) of four review journals, this journal). Head = this journal commit (ls-remote checked equal to local HEAD after the push; the tip before it is c31835f5).
Conflicts (all resolved by merging both sides, no side taken): 7 conflicted cherry-picks (mutation_testing.py x3, TODO.md x3, TODO-DONE.md x6, test_binding.py x1 over them); see the work log. No unresolved conflicts, no markers left (git grep).
Mutants: master 540, tree 593 (+10 from the 498 branches, +43 from p500; both sets verified equal to origin/fix/pr498-test and origin/fix/p500 by name), 0 missing at every check; the two clause-scanner mutants that PR 500's own first commit adds are dropped on purpose by the p500 rework (as on origin/fix/p500; names not in master). Full curated run: 593/593 killed, 784 s (--jobs 2).
Gates on the final tree (host load 6-12): ruff pass; pyright 0 errors (16 s); presubmit, CI matrix, retry, lookup, SQLite runtime boundaries, no-regex guard all rc=0 (0-6 s each); sql_showcase --check rc=0; SQLite pool (75 tasks incl. README examples, --jobs 2) rc=0, 599 s, then census check and steps 16-22 rc=0; PG 18.7 test_binding + test_generated_code_environment + test_p1_pg_transition_vectorization rc=0, 161 s (TransitionTableCollisionTests native tests ran; only the MYSQL_DSN class test skipped); MySQL 8.4 test_binding rc=0, 34 s; MariaDB 11.8 test_binding rc=0, 30 s (WindowKeywordClauseTests native class ran). Not exercised: PG 15/19, MySQL 9.7, MariaDB 10.11/12.3, Python 3.15 cell, the test_matview_sync engine suites, CI itself.
Unresolved/notes: fix/p500's own journal 2026-12-22-pr500-window-offset.md had no INDEX.md entry on the branch; added in the journal commit. `ruff format --check` flags 4 touched files, but format is not a CI gate here and master's files were not formatted either (not changed). Nothing deleted except the two superseded clause-scanner mutants (by the p500 rework) and the TODO.md entries p500 fixed (H22-02 open entries, moved to TODO-DONE.md); containers t7a-pg18, t7a-mysql84, t7a-maria118 removed with docker rm -fv, scratch t7a-rt-* dirs and ci-durations-modules.json deleted.
````

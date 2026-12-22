# Journal: Opus review of train 5 integration

- Agent id: `a5c870d4d715a40ff`
- Launched: 2026-12-18T15:36:26.485Z (UTC); last activity 2026-12-18T16:48:04.760Z
- Model: opus; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=opus`, `run_in_background=None`, `effort=high`
- Related runs (same batch/train): [Assemble merge train 5](2026-12-18-assemble-merge-train-5-aab8ce04.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-18T15:36:26.485Z)

````text
Independent adversarial review of merge train PR https://github.com/CAFxX/matview/pull/490 (branch origin/train/t5, head c6fff699, 60 commits on master b4d9ef0f). The four source branches (B9 SQLite efficiency, B8 test infra, B6 MySQL/MariaDB, B5 PostgreSQL drift) were each already reviewed and found MERGE individually; YOUR scope is the INTEGRATION: things that only break or only show in the combination, and the assembler's own commits. Read /home/cafxx/matview/AGENTS.md first (read-only; NEVER edit/commit or change git state in /home/cafxx/matview; NEVER use `git stash`; worktree: `git fetch origin && git worktree add --detach ~/.cache/matview-work/wt-rv-t5 origin/train/t5`; read-only python: /home/cafxx/matview/.venv/bin/python).
Review: (1) the 4 conflict-resolved commits (assembler says: emitters.py [B6] kept both import sets; maintenance/single.py [B6, 2 commits] kept B9's move of `_sqlite_index_entry_columns` and B6's `_arg_divides` where its commit adds it, dropped where its commit removes it; logical_ir.py [B5] `_deep_freeze` field list keeps both `engine_functions` and `session_pins`): compare each against its source commit with `git range-diff origin/master..origin/fix/bN origin/master..origin/train/t5` / `git show`; find any lost or duplicated logic; (2) extra commit f89fdd03 (a fixture hand-building an old-install catalog lacked B6's `session_pins_json` column): is the right fix a fixture change or does production code need to tolerate catalogs without that column (project is unreleased: no migration work, but check no production read path breaks on a catalog from the previous commit for tests that exercise it); (3) the TODO commit (last): closures claimed vs evidence (each closed entry must be covered by a test in the tree and actually fixed: spot-check at least 8 across the four batches, including H15-15, H15-09, H16-05, H16-06, SEM-F7, H15-03, H15-12, and the 'whole section removed' timing entries), the 'Merge train 5 residuals' entries are accurate and not duplicates, nothing important dropped from TODO.md (diff the removed lines), format consistent; (4) interactions: B5 `apply_schema_ddl` fingerprint/marking with B6's `session_pins_json`/`_stored_plan` stored pins (sync_views of PG views unaffected? MySQL path unaffected by B5 changes in shared code `manager.py`, `binding`), B9's SQLite changes vs B8's deleted rowid guard in matview/dialects/base.py (any view whose generated SQL changes between master and train beyond B9's intended ones: generate trigger SQL for a corpus of >=40 views over sqlite/pg/mysql from the showcase/test fixtures on master vs train and classify each diff as intended or not), docs (GUIDE.md, docs/sql-construct-showcase.md, docs/internal-api.md) coherent, mutation_testing.py: no master mutant lost (script it), all new ones sensible; (5) the assembler's report of a risk: `test_native_statistical_aggregates.py` on MySQL 8.4 is OOM-killed at `--memory 2000m` on the train (needs 3.31 GiB; passes on master at 1.54 GiB peak; passes at 6000m); hypothesis: VAR/STDDEV are not in `_SETTING_BLIND_NODES` (matview/nondeterminism.py) so every such view carries both session pins -> bigger triggers -> memory. Investigate natively (container prefix rvt5-, `--memory 2000m` unless measuring, ONE container at a time, `docker rm -fv` after; shared host: `nice -n 15`, check uptime): which commit causes it (bisect among B6 commits with the single module, measure peak RSS via `docker stats`/cgroup memory.peak), whether the pins are needed for VAR/STDDEV on 8.4/9.7/MariaDB (div_precision_increment affects DECIMAL division results; STDDEV/VARIANCE of double input are double: for DECIMAL input?), and whether a narrower allow-list is exact. Do NOT change code; report the cause and a proposed minimal fix with evidence. Also report whether uncapped CI runners (7 GiB, 4 tasks in parallel) could realistically OOM. Block only on defects NEW vs master; list pre-existing separately as TODO-ready text. Final report <=12 lines: MERGE / FIX-THEN-MERGE / SEND-BACK, each defect with minimal repro, and the OOM analysis; delete your worktree/containers/scratch; context-mode rules: redirect long output to files, print tails/verdicts.
````

## Final report 1 (verbatim, handed back 2026-12-18T16:48:04.709Z)

````text
**Verdict: MERGE.** I found no correctness defect new versus master. There is one memory regression (pins on VAR/STDDEV views, see (5)) and two small TODO fixes.

1. **Conflict resolutions are correct.** I merged fix/b9, fix/b8, fix/b6 and fix/b5 with `git merge-tree` and compared the result to `HEAD~1`. The only differences are the two conflict hunks, each resolved as the union of both sides (emitters.py imports; logical_ir.py `_deep_freeze` keeps both `engine_functions` and `session_pins`), plus f89fdd03. single.py merged cleanly at tree level. Every `ViewSpec` construction site passes both `engine_functions` and `session_pins`.

2. **f89fdd03 is the right fix, and nothing in production needs to change.** On fix/b6 alone, `TestUpgradeFromPreviousGenerator::test_old_install_drifts_then_repair_rebuilds` fails with "catalog … does not have the expected columns … session_pins_json". That is B6's own break, not an integration effect. Failing loudly is the intended contract: `test_p1_manager_safety::test_catalog_from_another_version_fails_loudly` covers `session_pins_json`.

3. **TODO closures hold up.** I spot-checked H15-15, H15-09, H16-05, H16-06, SEM-F7, H15-03, H15-12, H15-02, the three timing entries, the group_concat writer entry and the rowid guard: each has a test in the tree that runs in CI.
   - H16-06: writes still fail with 1267 until re-register; that remainder is tracked at TODO.md:192.
   - H15-03: fixed only through `apply_schema_ddl`; the remainder is a P1 residual.
   - H15-02: already fixed on master by c103a993; this was a stale entry.
   - Two minor nits:
     - TODO.md:566 ("recursive_triggers probe fires on every UPDATE") is partly fixed by aaecaa29 but not updated, and overlaps residual 504.
     - The Low residuals for emitters.py:959 and nondeterminism.py:167 are one-line stale comments that could simply be fixed now.
   - I found no other duplicates or important drops.

4. **Interactions are clean.**
   - **Generated SQL.** I compiled 255 cases on master and the train: 17 showcase views × 4 engines × 2 backfill modes, plus 38–41 custom views each on SQLite, PostgreSQL and MySQL. 185 are identical. Every SQLite difference is one of B9's intended classes: `UPDATE OF` lists with the rowid pseudo-columns, the COUNT-only same-group `WHEN`, or the scoped self-join `DELETE`. The single MySQL difference is `SUM(v/3)` moving to group recompute (B6, intended). PostgreSQL has zero differences. B8's deleted rowid guard changes no SQL.
   - **Checks.** `sql_showcase --check` passes and pyright reports 0 errors.
   - **Mutants.** All 473 master mutants are still present and each `original` text occurs exactly once. 46 are new, and all of them look sensible. 17 changed or SQLite mutants: 17/17 killed.
   - **CI.** PostgreSQL and MySQL native jobs are green on c6fff699. MariaDB 10.11 and SQLite were still pending.
   - **`apply_schema_ddl` on MySQL/SQLite.** The watched set is empty there, so B5's fingerprinting does nothing on those engines.

5. **OOM: the cause is the pins, not a single later commit.** Peak memory (cgroup `memory.peak`, about 0.4 GiB of it the tmpfs datadir) is bimodal, so single runs mislead:
   - master: 1.58 / 2.47 / 2.48 GiB
   - every commit from 6a32e211 on, and the train: 3.41 GiB in 7 runs (2.06 GiB in 3 early runs)
   - Offline, the pins add 32% trigger text (364 KB → 481 KB): all 45 of this module's views carry both pins, because VAR/STDDEV, Window, Subquery, Union, With, CTE and Limit are missing from `_SETTING_BLIND_NODES`.
   - **At `--memory 2000m`, master also OOMs on this host** (it needs more than 2 GiB with the CI layout), so the "passes on master" claim did not reproduce.
   - **Are the pins needed?** Natively:
     - MySQL 8.4.13 and 9.7.4: VAR/STDDEV/STD over INT, DECIMAL and DOUBLE (grouped, window, global) give identical values, DB-API description and view column type for `div_precision_increment` 0/4/12/30 and `group_concat_max_len` 4. No pin is needed.
     - MariaDB 11.8.9 and 10.11.19: with INT or DECIMAL input the values and types follow `div_precision_increment` (`double(21,0)` vs `double(26,4)`); DOUBLE input does not. `group_concat_max_len` never matters.
   - **Proposed minimal fix:** make `session_settings_a_view_may_read` engine-aware:
     - Variance, VariancePop, Stddev, StddevPop and StddevSamp read nothing on MySQL, and only `div_precision_increment` on MariaDB.
     - Add Window, Subquery, Union, With, CTE and Limit to the blind set; `walk()` still visits their children, so anything inside them is still checked.
   - **Evidence:** I patched only a scratch copy, applying the blind set on every engine. The 8.4 module then passes exactly (oracle includes metadata), all 45 views drop their pins, and peak falls to 2.48 GiB twice. On MariaDB the patch must keep the `div_precision_increment` pin, and that variant needs a native MariaDB run before it ships.
   - **Suggested TODO text:** add to the residual "trigger text grew with the pins": "MySQL 8.4/9.7 VAR/STDDEV and structural nodes need no pin (native probe); MariaDB VAR/STDDEV over INT/DECIMAL needs div_precision_increment only; module peak 3.41 vs 2.47 GiB."
   - **Uncapped CI:** an OOM is unlikely. The exact-head MySQL 8.4 job (4 parallel tasks) passed. The 7 GiB runner figure conflicts with ci.yml's own record of a 9 GiB pool peak, so runners are likely 16 GiB. I did not check this directly. Even if the whole pool grew 38%, it would peak around 12.4 GiB.

I deleted all worktrees, the experiment patch, the scratch files and every rvt5 container, and did not touch /home/cafxx/matview.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x99, mcp__plugin_context-mode_context-mode__ctx_execute x25, Read x11, Write x4, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

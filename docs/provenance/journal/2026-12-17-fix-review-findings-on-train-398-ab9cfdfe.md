# Journal: Fix review findings on train/398

- Agent id: `ab9cfdfe8abc64a72`
- Launched: 2026-12-17T08:01:25.992Z (UTC); last activity 2026-12-17T09:02:06.865Z
- Model: sonnet; spawn depth 1; launched by the lead session
- Agent tool call: `subagent_type=general-purpose`, `model=sonnet`, `run_in_background=true`
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-17T08:01:25.992Z)

````text
Goal: fix the Opus review findings on branch origin/train/398 (head 3b647fde, CAFxX/matview, SQLite SUM/TOTAL/AVG scan-order overflow fix; no PR). Work in a NEW worktree under ~/.cache/matview-work/wt-398b (branch train/398 tracking origin; push normal, never force, never touch master or other branches; do not touch /home/cafxx/matview, its .venv is usable read-only: /home/cafxx/matview/.venv/bin/python). Read AGENTS.md first (equivalence invariant, no tolerances, no regex SQL parsing, over-refusal is a defect, skip no-op rewrites, never weaken tests). Findings to fix, each with a failing regression test FIRST (reproduce on the current head), repros/fuzzer in /tmp/claude-1000/s/179038620413/scratchpad/{fuzz398,min398,repro398,perf398}.py:
1. P0 introduced: `_sqlite_scan_order_key_columns` copies expression-index columns into UPDATE OF/OLD references. Repro: STRICT `t(id INTEGER PRIMARY KEY, g INTEGER NOT NULL, x INTEGER, y INTEGER)`, `CREATE INDEX i ON t(g, y + 0)`, view `SELECT g, SUM(x) FROM t GROUP BY g`, `UPDATE t SET x=6 WHERE id=1` -> `no such column: OLD.y + 0` (also index on `-x`). Fix: use only plain column names, or the plain columns an expression references (via sqlglot AST, no regex); add expression/partial-index shapes to the randomized differential.
2. Wrong result: SUM(DISTINCT x) with an index on x (default settings): resolver replays SELECT DISTINCT order which the planner can take from t(x), while native SUM(DISTINCT) follows scan order, so the docstring claim is false. Repro: STRICT rowid table + `CREATE INDEX i ON t(x)`, view `SELECT g, SUM(DISTINCT x) FROM t GROUP BY g`, rows (3,3,-2**61), then insert (1,3,2**63-1),(2,3,-2**63): live returns -2305843009213693953, MV raises. Same on WITHOUT ROWID; ~9/400 DISTINCT-only seeds diverge incl. 'MV value, live raises' after UPDATE of y under a (g,y,x) index. Find the correct, simple approach (e.g. recompute natively whenever overflow is possible for DISTINCT, which must give the same plan as the view, or maintain so live-raises cases raise identically) and prove it with the differential.
3. Perf: an UPDATE of the PK or of an indexed column the view does not read now rewrites the backing row every time (2.00 changes/stmt vs 1.00 on master); no-op rewrites when partial-sum bounds < 2**63-1 and the group has no REAL. Add a guard so the row is not rewritten when nothing changed; prove with a changes-per-statement counter test. Also check the trigger SQL size doubling (19.3KB -> 38.6KB) and reduce if it is cheap to.
4. Surviving mutant: removing the 2**52 bound on the SUM(DISTINCT) population fast path ({2**53+1, 2} stores 9007199254740996, live gives 9007199254740995): add the test and register the mutant in mutation_testing.py (killed).
5. Dead code: the `not_indexed` parameter; remove.
6. TODO.md: the remainder is broader than 'after ANALYZE'. Rewrite the item 'Resolve SQLite SUM Overflow Edge Cases' to record, with repros, the plan-mismatch divergences that exist on master AND the branch without ANALYZE: ungrouped SUM(x),AVG(x) over covering index t(g, x DESC) / t(y DESC, x) (seeds 1175/1177 of fuzz398.py); WITHOUT ROWID index t(g,y) with view GROUP BY y (rows (1,2,MAX,0),(15,1,MAX,1),(16,1,7,1); move id 1 to y=1, then x=-x on it); 32/227 default-mode join scenarios (rowid UPDATE reordering a join's rows missed); index created after registration. Do not claim them fixed.
Gates (SQLite only; report SQLite versions): ruff clean (uvx ruff via the repo's pinned range), pyright 0 errors, the touched test modules, test_p2_ci_matrix_verification.py, scripts/test_presubmit.py, the new mutants killed, the randomized differential at >=2000 seeds green on the fixed code, then ONE push to origin train/398 and verify the remote head SHA. Rules (global ~/.claude/CLAUDE.md): narrowest tests first, nice/ionice for heavy runs, one heavy job at a time, never flaky, delete your worktree and scratch when done, commit messages end with 'Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>' and 'Claude-Session: https://claude.ai/code/session_013hkWpA66GGXMMCT1ncuQv6'. Use ctx_execute-style output economy (tail logs, no raw dumps). Report <=8 lines on completion or if blocked: head SHA, real numbers, test durations delta, net size change, what remains.
````

## Work log: the agent's own context-compaction summary 1 (verbatim, 2026-12-17T08:36:19.518Z)

<details><summary>show</summary>

````text
This session is being continued from a previous conversation that ran out of context. The summary below covers the earlier portion of the conversation.

Summary:
## 1. Primary Request and Intent

I am a subagent (spawned by the lead session) with this task. The final report goes to the lead through the **SubagentHandback** tool as the very last step, in 8 lines or fewer. Plain text at the end is not delivered.

**Goal:** fix the Opus review findings on branch `origin/train/398` (head 3b647fde, repo CAFxX/matview, SQLite SUM/TOTAL/AVG scan-order overflow fix, no PR).

**Workspace rules**
- Work in a NEW worktree at `~/.cache/matview-work/wt-398b`. It already exists, on branch `train/398` tracking origin.
- Push normally, never force.
- Never touch master or other branches.
- Never touch `/home/cafxx/matview`. Its `.venv` is usable read-only: `/home/cafxx/matview/.venv/bin/python`.
- Scratchpad: `/tmp/claude-1000/s/179038620413/scratchpad` (fuzz398.py, min398.py, repro398.py, perf398.py, and my debug scripts are there).
- Read AGENTS.md rules. They are in the context: equivalence invariant, no tolerances, no regex SQL parsing (sqlglot AST only), over-refusal is a defect, skip no-op rewrites, never weaken tests, pyright standard 0 errors, unreleased project.

**Findings to fix.** Each needs a failing regression test FIRST, reproduced on the current head.
1. **P0.** `_sqlite_scan_order_key_columns` copied expression-index columns into UPDATE OF/OLD references. Repro: `no such column: OLD.y + 0` (also `OLD.-x`). Fix: use plain columns, or the plain columns an expression references, via sqlglot AST. Add expression/partial-index shapes to the randomized differential.
2. **Wrong result.** SUM(DISTINCT x) with an index on x. The resolver replayed `SELECT DISTINCT` order, but the native aggregate follows the scan order. Find a correct, simple approach and prove it with the differential.
3. **Perf.** An UPDATE of the PK or of an indexed column the view does not read rewrote the backing row every time (2.00 changes/stmt vs 1.00 on master). Add a guard and prove it with a changes-per-statement test. Also check the trigger SQL size doubling (19.3KB to 38.6KB) and reduce it if that is cheap.
4. **Surviving mutant.** Removing the 2**52 bound on the SUM(DISTINCT) population fast path. Add the test ({2**53+1, 2} must give 9007199254740995) and register the mutant in mutation_testing.py (killed).
5. **Dead code.** Remove the `not_indexed` parameter.
6. **TODO.md.** Rewrite the item "Resolve SQLite SUM Overflow Edge Cases". It must record, with repros, the plan-mismatch divergences that exist on master AND the branch without ANALYZE:
   - ungrouped SUM(x),AVG(x) over a covering index
   - WITHOUT ROWID index t(g,y) with view GROUP BY y
   - join scenarios (rowid UPDATE reordering a join's rows missed)
   - index created after registration
   
   Do not claim them fixed. GUIDE.md lines ~1815-1830 and ~2020 link to this TODO item by name.

**Gates (SQLite only; report SQLite versions)**
- ruff clean (`uvx ruff`, via the repo's pinned range `ruff>=0.17.6,<0.18` in requirements-dev.txt)
- pyright 0 errors
- touched test modules
- `test_p2_ci_matrix_verification.py`
- `scripts/test_presubmit.py`
- new mutants killed (`python mutation_testing.py NAME...`)
- randomized differential at >=2000 seeds green on the fixed code
- then ONE push to origin train/398, and verify the remote head SHA

**Global rules**
- Narrowest tests first.
- `nice`/`ionice` for heavy runs, one heavy job at a time.
- Never flaky.
- Delete the worktree and scratch when done: the worktree, and the scratch trees `master398`, `head398`, `head398_old` in the scratchpad.
- Commit messages end with:
  - `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`
  - `Claude-Session: https://claude.ai/code/session_013hkWpA66GGXMMCT1ncuQv6`
- Output economy. Bash output over roughly 4KB gets intercepted by a context-mode hook, so redirect to a file and Read it, or print small slices.
- Final report (<=8 lines, via SubagentHandback): head SHA, real numbers, test-duration delta, net size change, what remains.

## 2. Key Technical Concepts
- SQLite native SUM raises "integer overflow" when a prefix of the scan order overflows int64, so the result depends on the plan's scan order.
- matview keeps per-group `sumpos`/`sumneg` saturated partial sums (SAT = 2**63-1). While both are < SAT, no scan order can overflow and the O(1) fold is exact. Otherwise the group is marked dirty and recomputed natively via a resolver that never raises. The resolver uses window functions and 32-bit-halves sums, and stores a RAISE flag/marker.
- `_build_native_group_recompute` builds `(SELECT agg FROM t WHERE group...)`.
- SQLite's planner: for a no-GROUP-BY aggregate with exactly ONE aggregate function (nFunc==1) and a DISTINCT arg, it asks for DISTINCT-ordered index scans (WHERE_WANT_DISTINCT). With GROUP BY or more than one aggregate function the loop is the plain scan.
- Tables are STRICT/WITHOUT ROWID, with index-columns metadata (`TableIndexDef.columns`, `where_clause`).
- Schema introspection has two sources: `schema_sql` (sql_frontend `parse_table_index_def`) and a live connection (`connectivity.introspect_sqlite_schemas`). PRAGMA `index_info` returns a NULL name for expression keys.
- Trigger emission is in `matview/dialects/emitters.py` (`_emit_dialect_triggers_for_table`). It has `AFTER UPDATE OF cols` plus a WHEN `changed_guard`. The SQLite same-group `_aus` trigger covers same-group UPDATEs, and `_au` covers moves.
- Mutation testing: `mutation_testing.py` `Mutant(name, source_path, original, replacement, target_test)`. The original text must occur exactly once. Run with `python mutation_testing.py NAME ...`, `--list`, `--jobs`.
- Differential oracle = original view on the same DB state. No tolerances.
- Tools: pytest (`-p no:cacheprovider`), unittest-style test classes with subTests.

## 3. Files and Code Sections

### Tools and baselines
- Local SQLite: **3.46.1**. Python via `/home/cafxx/matview/.venv/bin/python`.
- Baseline `test_sqlite_exact_float_aggregates.py` on head: 59 passed, 1 xfailed, 325 subtests, 43.4s.

### Scratch trees (to delete at the end)
In the scratchpad `$D=/tmp/claude-1000/s/179038620413/scratchpad`:
- `master398/`: git archive of origin/master, plus the new test file copied in.
- `head398/`: archive of origin/train/398, plus the new test file.
- `head398_old/`: pristine archive of origin/train/398.

Scratch scripts in `$D`:
- `seedrun.py`: runs `TestScanOrderIndexDifferential.play` for given seeds.
- `dbg398.py`, `dbg2_398.py`, `dbg3_398.py`, `dbg139.py`, `dbgB.py`, `dirty398.py`, `size398.py`.
- `todo398.py` (random search, found nothing), `todorun398.py`, `todo_cases.py` (the TODO repros).
- `newmut.txt`.

### Edits in the worktree `~/.cache/matview-work/wt-398b` (UNCOMMITTED, nothing pushed yet)

**`matview/connectivity.py`** (live SQLite introspection, ~line 1484). When PRAGMA `index_info` has a NULL-name row (expression key), read `sqlite_master.sql` for the index and parse it with `parse_table_index_def(sql, Dialect.SQLITE)`. Use its `columns` and `where_clause`. If it is unparsable, fall back to `ix_cols + tuple(cols)` (all table columns).

**`matview/maintenance/single.py`**
- Imports `TableSchema` from `..logical_ir`.
- New staticmethod `_sqlite_index_entry_columns(entry, ts)`. A plain column maps to itself. An expression is parsed with `parse_sql_ast(entry, dialect=Dialect.SQLITE)` and the referenced `sqlglot_exp.Column` names that exist in the table are returned. On `SqlglotError` it returns all columns.
- `_sqlite_scan_order_key_columns` now uses `cols += [col for ix in ts.indexes for entry in ix.columns for col in self._sqlite_index_entry_columns(entry, ts)]`.
- New `_sqlite_scan_order_guard(mv_table, col_sum_map)`.
  - Returns None when there are no key columns, or any DISTINCT SUM/TOTAL/AVG item exists (DISTINCT items have no sumpn columns, so every such UPDATE is maintained).
  - Otherwise returns `EXISTS (SELECT 1 FROM {mv_table} WHERE {grp_pred NEW} AND (sumpos>=SAT OR sumneg>=SAT OR raise-flag<>0 OR acnt<>0 OR real accumulators |c|>=2**52))`.
  - Accumulators = TOTAL item aliases plus `col_sum_map` values.
  - The last statement of the method is `return f"EXISTS (SELECT 1 FROM {mv_table} WHERE {grp_pred} AND ({' OR '.join(terms)}))"`. The mutants target that exact line.
- `_build_tier1_triggers`: removed the `update_key_columns` list. It now passes `update_key_columns=[wm_pk_col] if wm_pk_col else None`, `sqlite_scan_order_columns=self._sqlite_scan_order_key_columns()`, `sqlite_scan_order_guard=self._sqlite_scan_order_guard(mv_table, col_sum_map)`.
- New `_sqlite_distinct_aggregate_wants_value_order()`. It returns True only if there is no GROUP BY and exactly one distinct aggregate call among `self.view.select_items`. Its docstring notes that HAVING-only aggregates are not counted.
- Rewrote `_sqlite_distinct_sum_resolved_sql`.
  - It reads the group rows in arrival order with `ROW_NUMBER() OVER () AS __mv_rn`. In value-order mode (ungrouped, single aggregate) it reads from `SELECT DISTINCT (eff) AS __mv_raw` first; otherwise from the plain `(eff) AS __mv_raw`.
  - It then computes `ROW_NUMBER() OVER (PARTITION BY __mv_raw ORDER BY __mv_rn) AS __mv_k` and blanks repeats with `CASE WHEN __mv_k = 1 THEN __mv_raw END`.
  - The result goes to `self._sqlite_sum_resolver_sql(f"(SELECT {resolver_input(first_only)}, __mv_rn FROM {firsts})", order_by="__mv_rn")`.
- `_sqlite_sum_resolver_sql(group_rows, *, order_by=None)`: windows become `OVER (ORDER BY {order_by} ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)` when `order_by` is given. `matview/_host.py` stub updated.
- Removed the dead `not_indexed` parameter and its `NOT INDEXED` branch from `_build_native_group_recompute`.
- Refactored the sumpos/sumneg expression builders:
  - `_sqlite_sum_part_terms(eff, positive=)` returns `(large, hi, lo)`.
  - `_sqlite_sum_part_value_sql(large, hi, lo)`.
  - `_sqlite_sum_part_agg_sql` is now composed from the two above.
- In `_sqlite_recompute_dirty_stmt`, the sumpos/sumneg recompute became ONE row-value assignment:
  `(q_pos, q_neg) = (SELECT <value_p>, <value_n> FROM <native_group_recompute of 6 aliased terms __mv_p_large/hi/lo, __mv_n_large/hi/lo>)`.
- Measured trigger size for `SELECT g, SUM(x) AS s, COUNT(*) AS n FROM t GROUP BY g`: master 19,353 bytes; head 38,876; now 36,714. Dirty-recompute statements and the sumpn fold guards dominate. No cheaper reduction was found.

**`matview/dialects/emitters.py`** (`_emit_dialect_triggers_for_table`)
- New params `sqlite_scan_order_columns` and `sqlite_scan_order_guard`, documented in the docstring.
- Refactored the key-column handling into a local `_add_key_column(key_col, cols, rowid_aliases)`.
- Refactored `_unchanged_conds(cols, rowid_aliases)`.
- `changed_guard = NOT(refs unchanged) OR ((NOT(order cols unchanged)) AND guard)`, where `guard` is `sqlite_scan_order_guard`.
- The `UPDATE OF` list is `[*ref_cols, *order_cols]`. It is omitted if implicit rowid aliases are involved.
- Intent: when only scan-order key columns change and the stored group is order-insensitive, the trigger does not fire, so there is no backing-row rewrite.

**`matview/_host.py`**: stub signatures updated for `_sqlite_sum_resolver_sql` (`order_by`) and `_emit_dialect_triggers_for_table` (two new params).

**`test_sqlite_exact_float_aggregates.py`**
- `TestScanOrderIndexDifferential` grammar:
  - `INDEXES` are now tails like `"(x)"`, `"(g, x DESC)"`. They are 13 old shapes, and `CREATE INDEX t_i{i} ON t{tail}`.
  - New `SOLO_INDEXES`, drawn one at a time with probability 0.3: `(g, y + 0, x)`, `(g, -x)`, `(g, abs(y - 1), x)`, `(g, x COLLATE NOCASE)`, `(g, x) WHERE y > 1`, `(g, y, x) WHERE x IS NOT NULL`.
  - `scenario()` uses `[rng.choice(cls.SOLO_INDEXES)] if rng.random() < 0.3 else rng.sample(cls.INDEXES, rng.randint(0, 2))`.
  - `VIEWS` gained `SELECT g, SUM(DISTINCT x) AS sd FROM t GROUP BY g` and `SELECT g, SUM(x) AS s FROM t WHERE y > 1 GROUP BY g`.
  - `play()` uses `views = [(n, v) for ... if len(sc["indexes"]) < 2 or "WHERE" not in v]`. The WHERE view runs only with at most one index.
  - Docstring updated.
- New tests added in the class:
  - `test_distinct_sum_follows_the_scan_of_the_original_aggregate`
  - `test_distinct_sum_of_values_above_two_to_the_52_is_exact_at_registration`
  - `test_expression_and_partial_indexes_are_maintained`
  - `test_expression_index_columns_move_the_scan`
  - `test_an_update_that_changes_nothing_the_view_reads_rewrites_no_backing_row`
- `test_an_update_that_only_reorders_the_scan_is_seen` now also loops over a SUM(DISTINCT x) view via `itertools.product`.

**`mutation_testing.py`**
- Updated the existing mutant `sqlite-scan-order-update-keys-omit-indexed-columns` to the new original line.
- Added 6 mutants after `sqlite-distinct-sum-nonraising-disabled`:
  - `sqlite-scan-order-index-expression-columns-ignored` (target `test_expression_index_columns_move_the_scan`)
  - `sqlite-scan-order-update-guard-never-maintains` (target `test_an_update_that_only_reorders_the_scan_is_seen`)
  - `sqlite-scan-order-update-guard-always-maintains` (target `test_an_update_that_changes_nothing_the_view_reads_rewrites_no_backing_row`)
  - `sqlite-distinct-sum-replay-always-reads-select-distinct` (target `test_distinct_sum_follows_the_scan_of_the_original_aggregate`)
  - `sqlite-distinct-sum-replay-never-reads-select-distinct` (target `TestIntegerOverflow.test_indexed_and_automatic_index_plans_match_live_view`)
  - `sqlite-distinct-sum-population-bound-removed` (original = the two `f"AND {pos_sum} < {self._SQLITE_EXACT_FLOAT_LIMIT} "` / neg lines; replacement `"AND 1 "`; target `test_distinct_sum_of_values_above_two_to_the_52_is_exact_at_registration`)
- File syntax was verified; the mutants have NOT yet been RUN.

### Not yet edited
`TODO.md` line ~812, the "Resolve SQLite SUM Overflow Edge Cases" item, which currently has two sub-bullets. The first still says SUM(DISTINCT) is a "remaining write-time error". The second describes the ANALYZE-only limit. Both need updating. GUIDE.md lines ~1815-1830 also mention exclusions (check whether wording needs a touch).

## 4. Errors and fixes
- The first Read of the large scratch files was truncated by the hook. I re-read with offset/limit or redirected to files.
- The test `test_expression_and_partial_indexes_are_maintained` wrongly asserted initial "rows". Some indexes (e.g. `x COLLATE NOCASE` covering order) legitimately overflow initially. Fixed to just `assertSameOutcome`.
- The perf test's WHERE view used `y >= 0`, which reads y. Fixed to `WHERE x > 0`.
- The scan-order guard failed on DISTINCT views, because DISTINCT SUM has no sumpn columns. Fixed: the guard returns None (always maintain) when any DISTINCT SUM/TOTAL/AVG exists.
- `self.extra_having_select_items` does not exist on the compiler. I switched to `self.view.select_items` only.
- The first DISTINCT replay always used a plain read. It broke the ungrouped single-aggregate case (`test_indexed_and_automatic_index_plans_match_live_view` 2b), because SQLite uses a value-order index for nFunc==1 with no GROUP BY. Fixed with `_sqlite_distinct_aggregate_wants_value_order`.
- The randomized differential at 400/2000 seeds showed failures that pre-exist on head398 and are plan mismatches with 2 indexes on g (WHERE view with `(g)` plus a covering g-index; `(g)` + `(g, -x)`). I restricted the grammar (SOLO_INDEXES one at a time; WHERE view only with <=1 index), to be documented in TODO.
- Seed 83 (3 indexes, SUM and SUM(DISTINCT)) also fails on master. It is the multi-index plan-mismatch class.
- Mutation-block quoting trouble in a heredoc. Fixed by writing `newmut.txt` and splicing it with python.

## 5. Problem Solving
- **Finding 1:** done, tests green (both schema_sql and live paths).
- **Finding 2:** done. DISTINCT-only fuzz went from ~9/400 failing to 1/400 (seed 83, a plan-mismatch class that master has too).
- **Finding 3:**
  - Done: guard, size/row-value work, tests green.
  - Size dropped to 36.7KB (vs head 38.9KB, master 19.3KB).
- **Finding 4:** test added, mutant registered, not yet run.
- **Finding 5:** done.
- **Finding 6:** repros verified; TODO text not yet written.
- Full file `test_sqlite_exact_float_aggregates.py` after all edits: **64 passed, 1 xfailed, 349 subtests, 44.7s** (head baseline 43.4s). This run was before the final grammar restriction and the row-value/size refactor; a re-run was done after the row-value refactor, passing as above.
- Old grammar at 2000 seeds on pristine head398: 1 passed, 2000 subtests passed, 246s.
- New grammar at 2000 seeds on my code BEFORE the WHERE-view restriction: 5 failures (seeds 616, 719, 1007, 1382, 1504), all WHERE-view with `(g)` + covering g-index. They also fail identically on head398, so they are pre-existing plan mismatches. The restriction was added after, and the **2000-seed run has NOT been re-run on the final code** (takes ~7 min with nice, one heavy job at a time).

**TODO repros verified with `todorun398.py` + `todo_cases.py`** (all MISMATCH on the current tree, "A/C/D/E" also on master; `$D/todo_cases.py` holds exact statements):
- **A.** Ungrouped `SELECT SUM(x) AS s, AVG(x) AS a FROM t`, STRICT table with implicit rowid and `id INTEGER NOT NULL UNIQUE`, index `t(g, abs(y - 1), x)`.
  - Rows (24,2,-2**62,2), (5,3,-7,1), (19,1,-4503599627370496,0), (25,1,7,1).
  - Statements: `UPDATE x=-2**62 WHERE id=25`; `UPDATE t SET x=-x WHERE g=2 AND x>-9223372036854775807`; `UPDATE x=-2**62 WHERE id=5`; `UPDATE g=3 WHERE id=24`.
  - MV rows vs live "integer overflow". Master also mismatches.
- **B.** `SELECT y, SUM(x) FROM t GROUP BY y`, index `t(y, g, x)`, implicit-rowid STRICT table.
  - Inserts (id,g,x,y): (2,2,MIN,0), (10,3,7,1), (28,3,-1,1); `UPDATE y=(y+1)%4 WHERE g=2`; then `UPDATE g=2 WHERE id=10`.
  - MV stays "integer overflow" while live returns [(1,-9223372036854775802)]. It fails on current AND original head, but **master passes**, so it looks like a branch-specific regression/bug that I was investigating (see section 8).
- **C.** Join `SELECT d.k, SUM(t.x), COUNT(*) FROM t JOIN d ON d.g=t.g GROUP BY d.k`, d rows (1,10),(2,10),(3,20), index `t(g DESC, x)`, rows (26,2,2**53+1,1), (13,1,MIN,3), then INSERT (20,2,-7,2).
  - MV error vs live rows [(10,-9214364837600034822,3)]. Also on master.
- **D.** WITHOUT ROWID `t(id NOT NULL PRIMARY KEY, g, x, y)`, index `t(g, y)`, view GROUP BY y, rows (1,2,MAX,0), (15,1,MAX,1), (16,1,7,1). `UPDATE y=1 WHERE id=1`, then `UPDATE x=-x WHERE id=1`.
  - MV error vs live [(1,7)]. Also on master.
- **E.** Index created after registration, rows MAX, MIN, -2**61 (STRICT rowid table), `CREATE INDEX late ON t(g,x)`, then `UPDATE x=x WHERE id=1`.
  - MV [(1,-2305843009213693953)] vs live overflow. Also on master.
- The join-scenario rate was ~20 default-mode failures of 250 seeds for view 8 in fuzz398.
- Extra plan-mismatch class to record: two g-prefixed indexes (e.g. `(g)` + `(g, -x)`, or WHERE view + `(g)` + covering index; seed 83 with 3 indexes) make the live GROUP BY plan and the recompute `WHERE g=?` choose different indexes. This is also on master.
- Note: the reviewer's seeds 1175/1177 are not reproducible as described. Seed 1175 in the current fuzz398 is multi-index (`t(g, x) WHERE y > 1`, `t(g, x, y)`, ungrouped SUM+AVG), failing on master and branch; seed 1177 is OK. Use the minimized A repro instead.

## 6. All user messages
The only genuine user message is the initial task (summarised verbatim-faithfully in section 1). It includes the findings list, the gates, the worktree/branch rules, "Report <=8 lines on completion or if blocked: head SHA, real numbers, test durations delta, net size change, what remains.", and the commit-message trailer requirement. System notifications about background tasks were automated, not user input.

## 7. Pending Tasks
1. Resolve the finding-B investigation (below). It may be a branch-introduced divergence; fix it with a failing test first if feasible, otherwise record it in TODO.
2. Write the TODO.md rewrite (item 6) with repros A-E plus the multi-index class. Do not claim them fixed. Update the existing sub-bullets: SUM(DISTINCT) is no longer a write-time error; the ANALYZE limit is broader. Check the GUIDE.md wording at lines ~1815-1830 and ~2020.
3. Run the new mutants (`python mutation_testing.py <7 names>`) and confirm each is killed. This includes the updated `omit-indexed-columns` mutant, and the 2**52-bound one with `{2**53+1, 2}`.
4. Gates:
   - `uvx ruff` (pinned range)
   - pyright (0 errors) on the changed files
   - the full `test_sqlite_exact_float_aggregates.py`
   - `test_p2_ci_matrix_verification.py`
   - `scripts/test_presubmit.py`
   - the randomized differential at `MATVIEW_SCAN_ORDER_SEEDS=2000`, on final code: `MATVIEW_SCAN_ORDER_SEEDS=2000 nice -n 10 $PY -m pytest test_sqlite_exact_float_aggregates.py -q -p no:cacheprovider -k "TestScanOrderIndexDifferential and random"`. It takes ~7 min and may exceed the 120s foreground limit, so run it in the background and poll.
   - Other test modules possibly affected by the emitter/introspection changes (e.g. `test_p1_jinja2_templates.py`, tests of the manager/connectivity, `test_sqlite_implicit_rowid`, backfill-watermark tests). Run the narrowest relevant ones.
5. Commit (message ending with the two required trailers), ONE push `git push origin train/398` (normal, no force). Verify the remote head SHA via `git ls-remote`/`git rev-parse origin/train/398`.
6. Cleanup: `git worktree remove` for wt-398b (only after the push is verified and the tree is clean), and delete the scratch trees `master398`, `head398`, `head398_old` and temp outputs.
7. Final SubagentHandback report (<=8 lines): head SHA, SQLite version 3.46.1, test numbers and durations (44.7s vs 43.4s baseline for the module; 2000-seed run ~6.7min vs 246s old grammar), net size change (git diff --stat), trigger size 19.3KB master / 38.9KB head / 36.7KB now, what remains (the plan-mismatch items in TODO).

## 8. Current Work
I was investigating repro **B** (GROUP BY y with covering index `t(y, g, x)`). It fails on the pristine branch head and on my current tree, while master passes.

Trace from `$D/dbgB.py`:
- After the `UPDATE y=(y+1)%4 WHERE g=2` step, the store row for group y=1 holds the raise flag = 1, dirty = 1, and s as a float. Both mv and live raise "integer overflow", which is correct at that point.
- After `UPDATE t SET g = 2 WHERE id = 10` (g is an index column only, not read by the view), live returns [(1,-9223372036854775802)] but the MV store row is unchanged (flag still 1). So the recompute did not run or did not clear the flag.

I had just printed the `_au` and `_aus` trigger text. Observations:
- The WHEN clause is `NOT(ref unchanged) OR (NOT(id/rowid unchanged) AND EXISTS(...group guard...))` AND the same-group condition.
- Important: in this scenario `g` does not appear in the order-column unchanged check. Only `id` and `OLD.rowid` appear in the key-only part.
- In this STRICT table, `g` is not an index column of the guard's ordering list. It looks like `g` is missing from the scan-order key columns; only the id/rowid appear, so an UPDATE of g alone doesn't fire the trigger. Probably the cause: the live introspection/schema_sql index `(y, g, x)` columns include `g`, but they were dropped as already "seen".
- This needs confirming. Possible cause: in `_add_key_column`, `seen_ref_cols` is computed from `ref_cols` and `g` may be considered already referenced, because it is a referenced column of the table in `_referenced_columns_for_table` (e.g. via the group-by key or the planner's reference set). Then g would be in `ref_cols` (UPDATE OF list) but excluded from the `changed_guard` ref-unchanged conditions? Check what `ref_cols` contains for this view (the printed WHEN shows only x and y in the ref part, so g is absent from both parts).
- Alternatively `_sqlite_scan_order_key_columns` returned columns without g for the "schema_sql" path.
- Next debugging: print `self._sqlite_scan_order_key_columns()` and the TableSchema indexes for this scenario (strict_implicit_rowid, `CREATE INDEX ix0 ON t(y, g, x)`). The expression-index fix may have affected `ts.indexes` columns lookups; for example `_sqlite_index_entry_columns` maps `entry.lower()` via `by_lower`, so plain `g` should map; also check whether the schema_sql path replaced indexes with live ones).
- It could also be an old bug present in the original head (it fails there too), unrelated to my edit.
- If it is a genuine bug, add a failing regression test first. The suggested minimized scenario is B, which could become a test in `TestScanOrderIndexDifferential`.

## 9. Optional Next Step
Continue exactly where I stopped: diagnose why `UPDATE t SET g = 2 WHERE id = 10` does not reach the maintenance trigger in repro B. The task context was: "B GROUP BY y, index (y,g,x) ... MV=('error', 'integer overflow') LIVE=('rows', [(1, -9223372036854775802)])" with "master OK".
- Print `_sqlite_scan_order_key_columns()` and the introspected index columns for that table.
- Check `ref_cols`/`seen_ref_cols` in the emitter.
- Either fix it (failing test first) or record it in TODO.
- Then proceed with the pending list in section 7: TODO.md, mutants, gates (including the 2000-seed run on final code), commit, one push, verify the remote SHA, cleanup, SubagentHandback.

If you need specific details from before compaction (like exact code snippets, error messages, or content you generated), read the full transcript at: /home/cafxx/.claude/projects/-home-cafxx-matview/729ab6cd-63f9-451f-91ad-cc5dcf08df8c/subagents/agent-ab9cfdfe8abc64a72.jsonl
Continue the conversation from where it left off without asking the user any further questions. Resume directly — do not acknowledge the summary, do not recap what was happening, do not preface with "I'll continue" or similar. Pick up the last task as if the break never happened.

The messages after this summary are the most recent messages from before compaction, kept verbatim. The summary was written without seeing them, so something it says has not happened yet may already have happened in them.
````

</details>

## Final report 1 (verbatim, handed back 2026-12-17T09:02:06.529Z)

````text
train/398 pushed at head 824f7c9f (remote head verified; normal push, no force). SQLite 3.46.1 only. Not run: pg/mysql, or other SQLite versions.
Findings:
- 1 (P0 expression-index columns) and 2 (SUM(DISTINCT) scan) are fixed.
- 3 (perf guard) is fixed: an UPDATE of the PK or an indexed column the view does not read rewrites no backing row, covered by a changes-per-statement test. Trigger size is 19.3KB on master, 38.9KB on the old head and 36.7KB now; I found no cheap way lower.
- 4 (2**52 mutant) is killed, with a {2**53+1, 2} test. 5 (`not_indexed`) is removed.
- Extra bug found and fixed: a `schema_sql` table that declares only UNIQUE hid the live CREATE INDEX statements, so a covering-index reorder was missed. It was branch-only. It has a regression test and a mutant.
- Finding 6 is done: the TODO.md item "Resolve SQLite SUM Overflow Edge Cases" now records the plan-mismatch repros as unfixed. They are two g-indexes (also fails on master), WITHOUT ROWID, joins including rowid reorder, an index created after registration, and ANALYZE. The reviewer's ungrouped SUM+AVG repro (seeds 1175/1177) passes on the fixed code, so I dropped it from the TODO. GUIDE.md got one clause.
Gates:
- Randomized differential at 2000 seeds is green (329s). Its grammar gained expression/partial indexes, SUM(DISTINCT), and a WHERE view; the multi-index cases are left out and recorded in TODO.
- 330/330 curated mutants killed. I registered 8 new ones and re-pointed 3 whose original text moved.
- ruff clean. pyright shows 1 error, `matview/dialects/base.py:2750`, which is also on master and the old head; I did not touch it.
- `test_p2_ci_matrix_verification`, `scripts/test_presubmit.py` and the other test modules I ran all pass. `test_sqlite_exact_float_aggregates.py` takes 44s (old head 43.4s). I regenerated `docs/sql-showcase/04-account_totals.md`.
Net: 10 files, +1579/-2141, almost all from that showcase page; the code, tests and docs add about 600 lines. Worktree and scratch trees are deleted.
````

## Work log (remaining)

Beyond the compaction summaries above, the work log is not recorded in the repo. Tools used overall: Bash x151, Read x24, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

# Journal: Opus review of B9 SQLite perf diff

- Agent id: `a75399d122b882ec9`
- Launched: 2026-12-18T09:37:32.251Z (UTC); last activity 2026-12-18T09:46:55.479Z
- Model: opus; spawn depth 2; launched by agent `a5eb737763b47bffc` (journal: 2026-12-18-fix-batch-b9-sqlite-inefficiency-a5eb7377.md)
- Related runs (same batch/train): [Fix batch B9 SQLite inefficiency](2026-12-18-fix-batch-b9-sqlite-inefficiency-a5eb7377.md), [Opus review of B9 SQLite efficiency](2026-12-18-opus-review-of-b9-sqlite-efficiency-a728d06c.md)
- Source: lead-session transcript and this agent's own transcript (both kept outside the repo on the owner's machine); texts below are copied verbatim from them.

## Brief (verbatim, as received 2026-12-18T09:37:32.251Z)

````text
Independent adversarial code review (read-only: do NOT edit files, do NOT run git commands that change state, no `git stash`). Repo worktree: /home/cafxx/.cache/matview-work/wt-fix-b9, branch fix/b9, commits ac62bc3e..HEAD (`git log ac62bc3e..HEAD`, `git diff ac62bc3e..HEAD -- matview/ GUIDE.md`; ignore docs/sql-showcase regenerated pages). Read /home/cafxx/matview/AGENTS.md first (invariant: a materialized view must equal the original view run on the same SQLite state, exactly: values, NULLs, types, multiplicities; no tolerances). Python: /home/cafxx/matview/.venv/bin/python (never modify /home/cafxx/matview). Host is shared: run anything under `nice -n 15`, one process at a time, narrow tests only, redirect long output to a file and print tails.

Changes to review (SQLite maintenance cost, all must stay exact):
1. matview/dialects/emitters.py (+ templates.py, manager.py signature, _host.py): the BEFORE UPDATE writer-probe guard (rejects writes from a connection with recursive_triggers OFF, because UPDATE OR REPLACE / ON CONFLICT REPLACE deletes conflicting rows without firing DELETE triggers) now fires `BEFORE UPDATE OF <read cols, keys, scan-order cols, primary-key + unique-index columns incl. expression keys and partial-index predicates, rowid/_rowid_/oid>` instead of every UPDATE; the maintenance AFTER UPDATE OF list gets rowid/_rowid_/oid when it lists a rowid-alias (INTEGER PRIMARY KEY) column (SET rowid=... matches an OF list by the written name). `_sqlite_unique_key_columns` decides the set; a new unique index changes the view signature (manager._compute_signature). Hunt for any UPDATE that can make REPLACE delete a row but would no longer fire the guard (generated columns, WITHOUT ROWID, composite/collated/partial/expression unique indexes, UNIQUE inside STRICT, FK actions, UPSERT DO UPDATE, case-differing column names, quoted names, columns named like rowid), and any case where the OF list lacks a column the view reads.
2. matview/maintenance/single.py `_build_same_group_update_plan` + emitters `_emit_dialect_triggers_for_table`: for views whose aggregates need no fold (COUNT(*) etc.) a row that keeps its group is skipped entirely via `WHEN changed_guard AND NOT (same-group identical-values predicate)`; `_identical_row_values_sql(..., expression=True)` now also compares CAST(x AS BLOB). Is skipping provably a no-op (NULLs, REAL vs INTEGER, -0.0, collations incl. explicit COLLATE, text vs blob affinity, ungrouped bare columns, WHERE views, backfill watermark triggers)?
3. matview/maintenance/tier2.py `_group_scope_predicate_for_table` / `_self_join_group_scope_predicate` / `_tier2_build_inner_from_sql(also_inline=...)`: group-scoped recompute for an inner SQLite self-join (single group column) as `key IN (SELECT ...)` key sets; NEW row: one occurrence replaced at a time; OLD row: every non-empty subset of the non-owning occurrences replaced. Check the completeness argument (groups containing the changed row in any occurrence, pre-state for OLD, post-state for NEW), NULL keys, UPDATE of join columns, FK cascade coupling, non-uniform collation guard, and that other engines and shapes are unchanged.
Tests: test_sqlite_maintenance_cost.py (new), mutants in mutation_testing.py. Try to construct a concrete failing case (a SQL repro against the live view) for anything you suspect; run it with the venv python from the worktree (import via `sys.path.insert(0, '/home/cafxx/.cache/matview-work/wt-fix-b9')`, `from matview_sync import MaterializedViewManager`, `MaterializedViewManager(conn).register_view('CREATE VIEW mv AS ...')`) and compare `SELECT * FROM mv` with the view's SELECT run directly. Report (<= 25 lines): confirmed bugs with minimal repros first, then residual risks, then nits. Say plainly if you found nothing.
````

## Final report 1 (verbatim, handed back 2026-12-18T09:46:55.441Z)

````text
I found one confirmed regression, in change 3: a self-join grouped by a case-insensitive (NOCASE) column now diverges from the live view. Changes 1 and 2 held up against everything I tried. I edited nothing in the repo; the scratch files I made are deleted.

**Confirmed bug (change 3)**
```sql
CREATE TABLE t(id INTEGER PRIMARY KEY, g TEXT COLLATE NOCASE, x INT, y INT, v INT);
-- register: SELECT b.g AS g, count(*) AS n, max(a.v) AS m FROM t a JOIN t b ON a.x = b.y GROUP BY b.g
INSERT INTO t VALUES (3,'a',0,1,0);
INSERT INTO t VALUES (6,'A',1,1,0);
-- mv = ('a',2,0)   live = ('A',2,0)
```
- On the base commit ac62bc3e this case is exact, because self-joins fell back to the full refresh of the original query. The 3-way self-join variant behaves the same way.
- The divergence itself is the known class in TODO.md line 125 ("P0: group keys under case-insensitive collations keep a stale representative"). The same view over two different tables already fails on base. What's new is that self-joins now fall into it, which turns an exact view into a divergent one.
- Fix: limit the self-join scoping to group keys under the BINARY collation until that P0 is fixed, and add a NOCASE group key to the self-join tests (none of the new tests use one).
- Group keys under RTRIM and mixed 1 / 1.0 keys matched the live view in my runs.

**Completeness of the self-join key sets with binary keys:** no mismatch. I ran 330 seeds × 12 statements over 11 self-join shapes, checking after every statement. All but the GROUP_CONCAT one used the new key sets. Coverage included group keys from a non-owning occurrence, from a third table (with writes to it), and from an expression; NULL keys; multi-row UPDATEs; UPDATE OR REPLACE/IGNORE; INSERT OR REPLACE; DELETE; and updates of join columns and ids. The argument (each OLD subset of occurrences replaced against the pre-state; one NEW occurrence at a time against the post-state) holds. A trigger that reads the NEW row where the OLD one belongs only adds extra groups, which is harmless.

**Residual risks**
1. **The OLD key sets grow exponentially.** There is one subset per combination of occurrences and no cap. A self-join with 7 occurrences produces 926 UNION arms (231 KB) in the AFTER UPDATE trigger; 5 occurrences produce 178 arms (45 KB). Each arm is a full k-way join, so the per-row cost can exceed the full refresh. Either cap the number of occurrences, or read the pre-state once per occurrence as `(SELECT … FROM t WHERE rowid <> OLD.rowid UNION ALL <OLD row>)`, which needs only one arm per occurrence.
2. **The UPDATE guard is no longer safe against a new unique index.** Running `CREATE UNIQUE INDEX u ON t(k)` after registration, then `UPDATE OR REPLACE t SET k=…` from a connection without the setting, silently diverges (I reproduced mv=(10,2), live=(10,1)). On base this was safe because the guard fired on every UPDATE. GUIDE.md now documents that `diff` reports drift, but nothing protects the data until the view is replaced.
3. **A pre-existing gap in the fallback schema reader** (connectivity.py ~1476–1517): it reads columns with `PRAGMA table_info`, which omits generated columns, and keeps a partial index's WHERE only when a key is an expression. I could not make it miss a guard column: a `CREATE TABLE … AS SELECT` table with a partial unique index was still guarded correctly. It is fragile, though, if that path ever handles generated columns.

**Change 1 (guard OF list):** every case I tried was rejected correctly. That covered partial unique indexes (predicate column not read), generated columns in a key or predicate (falls back to an OF-less guard), UNIQUE column constraints and `ON CONFLICT REPLACE`, the expression key `lower(k)`, a composite primary key on a WITHOUT ROWID table, and `SET oid=` on a plain rowid table. `SET _rowid_`/`oid` on an INTEGER PRIMARY KEY table is now maintained.

**Change 2 (same-group skip):** no divergence. I checked NOCASE column keys, an explicit `COLLATE NOCASE` key, 1 / 1.0 / -0.0 / 0 transitions, text versus blob, `upper()` keys, and type changes like `x+0`. The skip can't apply to an order-dependent view: scan-order columns are only collected for SUM/TOTAL/AVG, which always leave fold statements. SQLite views with a WHERE are excluded, and the backfill watermark is compared. Ungrouped bare columns are refused at registration.

**Pre-existing, not caused by this change:** on a single NOCASE table, `UPDATE t SET id=10 WHERE id=1` with rows (1,'a'), (2,'A') leaves mv='a' while live='A'. The UPDATE trigger only lists `name`, so moving the row's id never reaches it. It fails on base too and belongs to the same tracked P0 class.

**Nits**
- emitters.py:948 says SQLite forbids `UPDATE OF rowid` on an implicit rowid. SQLite 3.46.1 accepts it and fires on `SET oid=`/`SET ROWID=`, and the new code relies on exactly that, so the comment and the separate handling for an implicit rowid are stale.
- `sum(id)` over an `INTEGER PRIMARY KEY` column is refused as a floating-point sum (FLOAT_PLAN_DEPENDENT_REFUSED), but that column can only hold integers, so the refusal is unnecessary.
- `test_sqlite_maintenance_cost.py`: 17 passed (52 subtests) in 5.7s.
````

## Work log

Not recorded beyond the briefs and reports: the agent never compacted its context, so no summary of its work exists. Its full transcript (tool calls included) lives outside the repo; tools used: Bash x37, Read x10, SubagentHandback x1.

## Review verdicts and what changed

No follow-up briefs were sent to this run. Verdicts on its output (if any) are in the journals of the reviewer runs listed under "Related runs", or in the decision records that cite this journal.

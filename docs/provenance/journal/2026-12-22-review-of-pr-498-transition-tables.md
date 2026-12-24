# Review of PR 498, 2026-12-22 (Opus 5.6 subagent)

## Brief (verbatim)
Independent adversarial review of the open production PR https://github.com/CAFxX/matview/pull/498 (fix(postgres): avoid transition-table name collisions with user relations; branch fix/refuse-reserved-prefix-relation) by another agent. Read /home/cafxx/matview/AGENTS.md first (read-only; NEVER edit/commit/checkout or `git stash` in /home/cafxx/matview; `git fetch origin && git worktree add --detach ~/.cache/matview-work/wt-rv498 origin/fix/refuse-reserved-prefix-relation`; read-only python /home/cafxx/matview/.venv/bin/python). The PR text is an UNVERIFIED claim. Determine: (a) the bug reproduces on master 46118681 natively on PostgreSQL (PG 15 and 18; containers prefix `rv498-`, `--memory 2000m`, one at a time, `docker rm -fv`) with a deterministic failing repro: what exactly collides (transition-table names vs user relations with reserved prefix), what is the wrong behaviour (wrong rows? error? data loss?); (b) is the fix by construction (collision impossible, e.g. names derived from a catalog-checked/unique scheme, or refusal when the user's relation uses the reserved prefix) and does a REFUSAL over-refuse views master supports (maximal support: refusal is the last resort; check whether a renaming scheme that cannot collide is cheap and exact); every relation kind (table, view, matview, foreign table, partitioned, temp, sequences, indexes sharing the namespace), schemas, case folding, overlong names and 63-byte truncation (note our fix/b13 branch adds ViewNameCollisionError and requested_name in the PG catalog: check semantic overlap/conflict by applying both), CLI paths, repair/drop; (c) the registration-time vs later-DDL race (a user creates a colliding relation after registration: is it detected?); (d) inject >= 10 faults in the changed code, each must fail a test; mutation_testing.py: no master mutant lost; runtime added; (e) docs/TODO coherence. Verdict: MERGE (into a train, after rebase) / FIX-THEN-MERGE / SEND-BACK, exact required fixes. Do NOT comment on the PR. Provenance: journal (brief verbatim, probes, verbatim report) to ~/.cache/matview-work/review-pr498-2026-12-22.md. HARD RULES: shared host `nice -n 15`, <=2 heavy processes (check `uptime`); never delete/overwrite shared scratchpad files you did not create; context-mode (redirect long output, print tails/verdicts); delete worktrees/containers/scratch when done. REPORT <=10 lines.

## Report (verbatim)
PR https://github.com/CAFxX/matview/pull/498 at f09fbd4f, base 46118681. The brief's ref `...-relation` does not exist on origin; I reviewed the PR's real head branch, `fix/refuse-reserved-prefix-relations`. VERDICT: FIX-THEN-MERGE. Production code is correct; the only required fix is one test.
(a) Reproduced natively on PG 15 and 18. An unqualified `__mv_new_rows`/`__mv_old_rows` in the trigger function resolves to the transition table. After `INSERT INTO __mv_new_rows VALUES (2,1,5)` the MV has [(1,5)] and live has [(1,100),(1,5)]: silently wrong rows, with drift still 'ok'. `INSERT INTO t` fails with "column n.w does not exist". Master diverges in 18 of the 44 probe shapes on both versions; the PR in 0.
(b) The fix renames, it does not refuse: `_1`, `_2`... chosen against the names in the parsed view SQL. The refused set is identical to master's. Exact for table, unlogged, partitioned parent/child, user view (nested too), CTE, quoted, case-folded, `ONLY`, and an MV itself named `__mv_new_rows`. Still refused, as on master: single-table views on such a table (in TODO), PG matview, foreign, temp and inheritance-parent sources. Offline CLI renames correctly; `--db` CLI not run. b13 merges with no conflicts: on an extended set of 53 shapes, 44 exact and the same 9 refused; also a 70-char MV name registers, repairs and drops cleanly.
(c) Later DDL: an unrelated colliding table is harmless; renaming a base table to the name fails closed (drift 'invalid'); `CREATE OR REPLACE` of a source view to read it gives stale rows until repair, reported 'drifted' (not specific to this name), and repair picks the new names. Concurrent DDL during registration not tested.
(d) 22 faults: 10 killed, 12 survived the PR's tests. REQUIRED: add one offline test that (1) patches `_pg_transition_table_names` to return the `_1` names and asserts no canonical name is left in `trigger_ddls` for a join SUM, a SUM over a VIRTUAL generated column, a single-table SUM and a row view; (2) asserts `__mv_new_rows` + `__mv_old_rows_1` gives `_2`. My prototype kills 7 survivors (F8, F12-F15, F19, F20); F8, F19 and F20 also break native PG18 results when injected, so they are real gaps. The other 5 (F1-F4: redundant name sources; F21: swallowed parse error) changed no probe result; optional: justify or drop those sources.
Mutants: 0 of master's 524 lost, 562 with b13, all anchors unique; the PR's 3 are killed. I did not run the full mutation suite. New tests take 4-5 s with PG; the helper adds 1.5-3 ms per plan. Project pyright: 0 errors with b13 merged.
Native PG18 run of 3 test files with b13 merged: 169 passed, 1 failed. That was a deadlock between the test's database-wide `ANALYZE` and my own concurrent probe (server log); it passes 3/3 alone. MySQL/MariaDB not run: only pg_statement.py changes.
(e) TODO/TODO-DONE are coherent, and I also found no colliding shape that reaches staging. PR body is stale: `_pg_stage_bodies` is really `_pg_stage_sqls_for_table`, and `sqlglot.parse_one` is `parse_sql_ast`.
Journal: /home/cafxx/.cache/matview-work/review-pr498-2026-12-22.md (brief, probes, test prototype `prop.py`). Worktrees, container and scratch removed; nothing pushed or commented.

## Work log notes
- faults.py probe-mode runs of stage.py were discarded: the harness skipped auxiliary DDL.
- first p18-fix2 run was discarded: server not ready.
- load average reached about 12 on the shared host during the runs; a few of my runs overlapped.

### p15-master.txt
```
'CREATE VIEW v AS SELECT t.id,n.w FROM t JOIN U&"\005f_mv_new_rows" n ON n.k=t.k' contains unsupported syntax. Falling back to parsing as a 'Command'.
table __mv_new_rows      BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
table __mv_old_rows      BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE UPDATE __mv_old_rows SET w=150 WHERE id=: mv=(['(1, 100)', '(2, 100)'], [23, 23]) live=(['(1, 150)', '(1, 5)', '(2, 150)', '(2, 5)'], [23, 23])
      ERR UPDATE t SET k=1: column n.w does not exist
      DIVERGE DELETE FROM __mv_old_rows WHERE id=2: mv=(['(1, 5)', '(2, 5)'], [23, 23]) live=(['(1, 150)', '(2, 150)'], [23, 23])
quoted                   BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
qualified public-like    OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
uppercase quoted         OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
unquoted folded          BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
user view named          BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO b VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE b SET w=150 WHERE id=1: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
user view over it        BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column __mv_new_rows.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
user view 2 deep         BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column __mv_new_rows.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
single table             REFUSED UnsupportedMaterializedViewError: View 'v' does not reference any known base tables: its FROM clause has no table, or only table-valued functions of constants or materialized views, so there is nothing to
single via user view     REFUSED UnsupportedMaterializedViewError: View 'v' does not reference any known base tables: its FROM clause has no table, or only table-valued functions of constants or materialized views, so there is nothing to
exists                   BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      ERR UPDATE t SET k=1: column n.w does not exist
scalar sub               REFUSED DiagnosedRefusal: [FLOAT_PLAN_DEPENDENT_REFUSED] view v: View 'v' refused: (SELECT SUM(w) FROM __mv_new_rows) accumulate(s) floating-point values, and the live view's result depends on the
agg join                 BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5, 1)'], [23, 20, 20]) live=(['(1, 105, 2)'], [23, 20, 20])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150, 1)'], [23, 20, 20]) live=(['(1, 155, 2)'], [23, 20, 20])
left join                BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
union all                BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1,)', '(5,)'], [23]) live=(['(1,)', '(100,)', '(5,)'], [23])
      ERR INSERT INTO t VALUES (2,1): column "w" does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1,)', '(150,)'], [23]) live=(['(1,)', '(150,)', '(5,)'], [23])
comma                    BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column __mv_new_rows.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
cte recursion            REFUSED UnsupportedMaterializedViewError: SELECT * (or rel.*) over a CTE or derived table that is itself a set operation is not supported (the output columns would be taken from the base tables, not from the set 
cte old agg              OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
alias                    OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
alias join               OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
subq alias               OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
both+_1                  BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5, 100, 100)'], [23, 23, 23, 23]) live=(['(1, 100, 100, 100)', '(1, 5, 100, 100)'], [23, 23, 23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150, 100, 100)'], [23, 23, 23, 23]) live=(['(1, 150, 100, 100)', '(1, 5, 100, 100)'], [23, 23, 23, 23])
unreferenced _1          BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
partitioned              BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
partition child          OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
inherit child            REFUSED UnsupportedMaterializedViewError: View 'v': the engine cannot report every table the view reads (a table with inheritance children is read: the children are not listed), so matview cannot tell which write
pg matview               REFUSED WrongObjectType: relation "__mv_new_rows" cannot have triggers DETAIL: This operation is not supported for materialized views.
foreign table            REFUSED WrongObjectType: "__mv_new_rows" is a foreign table DETAIL: Foreign tables cannot have TRUNCATE triggers.
temp table               REFUSED UnsupportedMaterializedViewError: View 'v': the engine must bind it to report its result types and the tables it reads, and the view cannot bind (rejected): relation "__mv_new_rows" does not exist LINE 1:
unlogged                 BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
MV named new             OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
MV named new row         OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
MV named new join        OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
MV named old distinct    OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_old_rows': 'ok'}
MV named new minmax      OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
MV named new window      OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
unicode ident            REFUSED UnsupportedMaterializedViewError: The installed sqlglot cannot read the Unicode-escaped identifier U&"\005f_mv_new_rows": it parses a bitwise AND. Write it as an ordinary quoted identifier (the characters
control __mv_x           OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
tables fn TABLE cmd      BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column x.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
ONLY                     BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
distinct cte inl         OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
generated virt           OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
generated virtual        SETUP 'syntax error at or near "VIRTUAL"\nLINE 1: ...Y KEY,k int,w int,g int GENERATED ALWAYS AS ('
```

### p18-master.txt
```
'CREATE VIEW v AS SELECT t.id,n.w FROM t JOIN U&"\005f_mv_new_rows" n ON n.k=t.k' contains unsupported syntax. Falling back to parsing as a 'Command'.
table __mv_new_rows      BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
table __mv_old_rows      BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE UPDATE __mv_old_rows SET w=150 WHERE id=: mv=(['(1, 100)', '(2, 100)'], [23, 23]) live=(['(1, 150)', '(1, 5)', '(2, 150)', '(2, 5)'], [23, 23])
      ERR UPDATE t SET k=1: column n.w does not exist
      DIVERGE DELETE FROM __mv_old_rows WHERE id=2: mv=(['(1, 5)', '(2, 5)'], [23, 23]) live=(['(1, 150)', '(2, 150)'], [23, 23])
quoted                   BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
qualified public-like    OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
uppercase quoted         OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
unquoted folded          BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
user view named          BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO b VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE b SET w=150 WHERE id=1: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
user view over it        BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column "w" does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
user view 2 deep         BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column "w" does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
single table             REFUSED UnsupportedMaterializedViewError: View 'v' does not reference any known base tables: its FROM clause has no table, or only table-valued functions of constants or materialized views, so there is nothing to
single via user view     REFUSED UnsupportedMaterializedViewError: View 'v' does not reference any known base tables: its FROM clause has no table, or only table-valued functions of constants or materialized views, so there is nothing to
exists                   BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      ERR UPDATE t SET k=1: column n.w does not exist
scalar sub               REFUSED DiagnosedRefusal: [FLOAT_PLAN_DEPENDENT_REFUSED] view v: View 'v' refused: (SELECT SUM(w) FROM __mv_new_rows) accumulate(s) floating-point values, and the live view's result depends on the
agg join                 BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5, 1)'], [23, 20, 20]) live=(['(1, 105, 2)'], [23, 20, 20])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150, 1)'], [23, 20, 20]) live=(['(1, 155, 2)'], [23, 20, 20])
left join                BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
union all                BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1,)', '(5,)'], [23]) live=(['(1,)', '(100,)', '(5,)'], [23])
      ERR INSERT INTO t VALUES (2,1): column "w" does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1,)', '(150,)'], [23]) live=(['(1,)', '(150,)', '(5,)'], [23])
comma                    BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column __mv_new_rows.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
cte recursion            REFUSED UnsupportedMaterializedViewError: SELECT * (or rel.*) over a CTE or derived table that is itself a set operation is not supported (the output columns would be taken from the base tables, not from the set 
cte old agg              OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
alias                    OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
alias join               OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
subq alias               OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
both+_1                  BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5, 100, 100)'], [23, 23, 23, 23]) live=(['(1, 100, 100, 100)', '(1, 5, 100, 100)'], [23, 23, 23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150, 100, 100)'], [23, 23, 23, 23]) live=(['(1, 150, 100, 100)', '(1, 5, 100, 100)'], [23, 23, 23, 23])
unreferenced _1          BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
partitioned              BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
partition child          OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
inherit child            REFUSED UnsupportedMaterializedViewError: View 'v': the engine cannot report every table the view reads (a table with inheritance children is read: the children are not listed), so matview cannot tell which write
pg matview               REFUSED WrongObjectType: relation "__mv_new_rows" cannot have triggers DETAIL: This operation is not supported for materialized views.
foreign table            REFUSED WrongObjectType: "__mv_new_rows" is a foreign table DETAIL: Triggers on foreign tables cannot have transition tables.
temp table               REFUSED UnsupportedMaterializedViewError: View 'v': the engine must bind it to report its result types and the tables it reads, and the view cannot bind (rejected): relation "__mv_new_rows" does not exist LINE 1:
unlogged                 BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
MV named new             OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
MV named new row         OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
MV named new join        OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
MV named old distinct    OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_old_rows': 'ok'}
MV named new minmax      OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
MV named new window      OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
unicode ident            REFUSED UnsupportedMaterializedViewError: The installed sqlglot cannot read the Unicode-escaped identifier U&"\005f_mv_new_rows": it parses a bitwise AND. Write it as an ordinary quoted identifier (the characters
control __mv_x           OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
tables fn TABLE cmd      BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column x.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
ONLY                     BAD trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
      DIVERGE INSERT INTO __mv_new_rows VALUES (2,1,5): mv=(['(1, 5)'], [23, 23]) live=(['(1, 100)', '(1, 5)'], [23, 23])
      ERR INSERT INTO t VALUES (2,1): column n.w does not exist
      DIVERGE UPDATE __mv_new_rows SET w=150 WHERE id=: mv=(['(1, 150)'], [23, 23]) live=(['(1, 150)', '(1, 5)'], [23, 23])
distinct cte inl         OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
generated virt           OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
generated virtual        OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
```

### p18-fix.txt
```
'CREATE VIEW v AS SELECT t.id,n.w FROM t JOIN U&"\005f_mv_new_rows" n ON n.k=t.k' contains unsupported syntax. Falling back to parsing as a 'Command'.
table __mv_new_rows      OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
table __mv_old_rows      OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
quoted                   OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
qualified public-like    OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
uppercase quoted         OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
unquoted folded          OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
user view named          OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
user view over it        OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
user view 2 deep         OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
single table             REFUSED UnsupportedMaterializedViewError: View 'v' does not reference any known base tables: its FROM clause has no table, or only table-valued functions of constants or materialized views, so there is nothing to
single via user view     REFUSED UnsupportedMaterializedViewError: View 'v' does not reference any known base tables: its FROM clause has no table, or only table-valued functions of constants or materialized views, so there is nothing to
exists                   OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
scalar sub               REFUSED DiagnosedRefusal: [FLOAT_PLAN_DEPENDENT_REFUSED] view v: View 'v' refused: (SELECT SUM(w) FROM __mv_new_rows) accumulate(s) floating-point values, and the live view's result depends on the
agg join                 OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
left join                OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
union all                OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
comma                    OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
cte recursion            REFUSED UnsupportedMaterializedViewError: SELECT * (or rel.*) over a CTE or derived table that is itself a set operation is not supported (the output columns would be taken from the base tables, not from the set 
cte old agg              OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
alias                    OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
alias join               OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
subq alias               OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
both+_1                  OK  trans=__mv_new_rows_3,__mv_old_rows_3 drift={'v': 'ok'}
unreferenced _1          OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
partitioned              OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
partition child          OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
inherit child            REFUSED UnsupportedMaterializedViewError: View 'v': the engine cannot report every table the view reads (a table with inheritance children is read: the children are not listed), so matview cannot tell which write
pg matview               REFUSED WrongObjectType: relation "__mv_new_rows" cannot have triggers DETAIL: This operation is not supported for materialized views.
foreign table            REFUSED WrongObjectType: "__mv_new_rows" is a foreign table DETAIL: Triggers on foreign tables cannot have transition tables.
temp table               REFUSED UnsupportedMaterializedViewError: View 'v': the engine must bind it to report its result types and the tables it reads, and the view cannot bind (rejected): relation "__mv_new_rows" does not exist LINE 1:
unlogged                 OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
MV named new             OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
MV named new row         OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
MV named new join        OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
MV named old distinct    OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_old_rows': 'ok'}
MV named new minmax      OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
MV named new window      OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
unicode ident            REFUSED UnsupportedMaterializedViewError: The installed sqlglot cannot read the Unicode-escaped identifier U&"\005f_mv_new_rows": it parses a bitwise AND. Write it as an ordinary quoted identifier (the characters
control __mv_x           OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
tables fn TABLE cmd      OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
ONLY                     OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
distinct cte inl         OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
generated virt           OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
generated virtual        OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
```

### p18-b13.txt
```
'CREATE VIEW v AS SELECT t.id,n.w FROM t JOIN U&"\005f_mv_new_rows" n ON n.k=t.k' contains unsupported syntax. Falling back to parsing as a 'Command'.
table __mv_new_rows      OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
table __mv_old_rows      OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
quoted                   OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
qualified public-like    OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
uppercase quoted         OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
unquoted folded          OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
user view named          OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
user view over it        OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
user view 2 deep         OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
single table             REFUSED UnsupportedMaterializedViewError: View 'v' does not reference any known base tables: its FROM clause has no table, or only table-valued functions of constants or materialized views, so there is nothing to
single via user view     REFUSED UnsupportedMaterializedViewError: View 'v' does not reference any known base tables: its FROM clause has no table, or only table-valued functions of constants or materialized views, so there is nothing to
exists                   OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
scalar sub               REFUSED DiagnosedRefusal: [FLOAT_PLAN_DEPENDENT_REFUSED] view v: View 'v' refused: (SELECT SUM(w) FROM __mv_new_rows) accumulate(s) floating-point values, and the live view's result depends on the
agg join                 OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
left join                OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
union all                OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
comma                    OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
cte recursion            REFUSED UnsupportedMaterializedViewError: SELECT * (or rel.*) over a CTE or derived table that is itself a set operation is not supported (the output columns would be taken from the base tables, not from the set 
cte old agg              OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
alias                    OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
alias join               OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
subq alias               OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
both+_1                  OK  trans=__mv_new_rows_3,__mv_old_rows_3 drift={'v': 'ok'}
unreferenced _1          OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
partitioned              OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
partition child          OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
inherit child            REFUSED UnsupportedMaterializedViewError: View 'v': the engine cannot report every table the view reads (a table with inheritance children is read: the children are not listed), so matview cannot tell which write
pg matview               REFUSED WrongObjectType: relation "__mv_new_rows" cannot have triggers DETAIL: This operation is not supported for materialized views.
foreign table            REFUSED WrongObjectType: "__mv_new_rows" is a foreign table DETAIL: Triggers on foreign tables cannot have transition tables.
temp table               REFUSED UnsupportedMaterializedViewError: View 'v': the engine must bind it to report its result types and the tables it reads, and the view cannot bind (rejected): relation "__mv_new_rows" does not exist LINE 1:
unlogged                 OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
MV named new             OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
MV named new row         OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
MV named new join        OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
MV named old distinct    OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_old_rows': 'ok'}
MV named new minmax      OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
MV named new window      OK  trans=__mv_new_rows,__mv_old_rows drift={'__mv_new_rows': 'ok'}
unicode ident            REFUSED UnsupportedMaterializedViewError: The installed sqlglot cannot read the Unicode-escaped identifier U&"\005f_mv_new_rows": it parses a bitwise AND. Write it as an ordinary quoted identifier (the characters
control __mv_x           OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
tables fn TABLE cmd      OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
ONLY                     OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
distinct cte inl         OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
generated virt           OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
generated virtual        OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
stg inl join agg         OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
stg inl join             OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
stg inl left join agg    OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
stg inl row              OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
stg inl minmax           OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
stg inl window           OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
stg inl distinct         OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
stg derived              OK  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
chain old_1              OK  trans=__mv_new_rows_2,__mv_old_rows_2 drift={'v': 'ok'}
```

### late-master.txt
```
## unrelated colliding table created later
  trans=__mv_new_rows,__mv_old_rows
  drift={'v': 'ok'}
  after INSERT INTO b VALUES(2,1,5: eq
  after INSERT INTO t VALUES(2,1): eq
  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
  after repair: eq
  repaired INSERT INTO b VALUES(52,: eq
  repaired INSERT INTO t VALUES(52,: eq
  left triggers=0
## base renamed to colliding
  trans=__mv_new_rows,__mv_old_rows
  drift={'v': 'invalid'}
  INSERT INTO __mv_new_rows VALU: UndefinedTable relation "lfdc6839e.b" does not exist LINE 2: SELECT t.id,n.w FROM "lfdc6839e".t JOIN "lfdc6839e".b n ... ^ QUERY: INSERT INTO __m
  after INSERT INTO __mv_new_rows : eq
  INSERT INTO t VALUES(2,1): UndefinedTable relation "lfdc6839e.b" does not exist LINE 2: SELECT t.id,n.w FROM "lfdc6839e".t JOIN "lfdc6839e".b n ... ^ QUERY: INSERT INTO __m
  after INSERT INTO t VALUES(2,1): eq
  repair: UnsupportedMaterializedViewError View 'v': the engine must bind it to report its result types and the tables it reads, and the view cannot bind (rejected): relatio
  trans=__mv_new_rows,__mv_old_rows drift={'v': 'invalid'}
  after repair: eq
  INSERT INTO __mv_new_rows VALU: UndefinedTable relation "lfdc6839e.b" does not exist LINE 2: SELECT t.id,n.w FROM "lfdc6839e".t JOIN "lfdc6839e".b n ... ^ QUERY: INSERT INTO __m
  repaired INSERT INTO __mv_new_row: eq
  INSERT INTO t VALUES(52,1): UndefinedTable relation "lfdc6839e.b" does not exist LINE 2: SELECT t.id,n.w FROM "lfdc6839e".t JOIN "lfdc6839e".b n ... ^ QUERY: INSERT INTO __m
  repaired INSERT INTO t VALUES(52,: eq
  left triggers=0
## user view replaced to read colliding
  trans=__mv_new_rows,__mv_old_rows
  drift={'v': 'drifted'}
  after INSERT INTO __mv_new_rows : DIVERGE mv=['(1, 100)'] live=['(1, 5)', '(1, 7)']
  after INSERT INTO t VALUES(2,1): DIVERGE mv=['(1, 100)', '(2, 100)'] live=['(1, 5)', '(1, 7)', '(2, 5)', '(2, 7)']
  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
  after repair: eq
  repaired INSERT INTO __mv_new_row: DIVERGE mv=['(1, 5)', '(2, 5)'] live=['(1, 5)', '(1, 5)', '(1, 7)', '(2, 5)', '(2, 5)', '(2, 7)']
  INSERT INTO t VALUES(52,1): UndefinedColumn column "w" does not exist LINE 2: ... t.id, n.w FROM "lc9449ffa".t JOIN (SELECT id, k, w FROM __m... ^ DETAIL: There is a column n
  repaired INSERT INTO t VALUES(52,: DIVERGE mv=['(1, 5)', '(2, 5)'] live=['(1, 5)', '(1, 5)', '(1, 7)', '(2, 5)', '(2, 5)', '(2, 7)']
  left triggers=0
## nested over MV named colliding
  trans=__mv_new_rows,__mv_old_rows
  drift={'__mv_new_rows': 'ok', 'v': 'ok'}
  after INSERT INTO b VALUES(2,1,5: DIVERGE mv=[] live=['(1, 105)']
  INSERT INTO t VALUES(2,1): UndefinedColumn column n.s does not exist LINE 2: SELECT t.id,n.s FROM "l5183c5cc".t JOIN __mv_new_rows n ... ^ QUERY: INSERT INTO __matview_store
  after INSERT INTO t VALUES(2,1): DIVERGE mv=[] live=['(1, 105)']
  left triggers=6
```

### late-fix.txt
```
## unrelated colliding table created later
  trans=__mv_new_rows,__mv_old_rows
  drift={'v': 'ok'}
  after INSERT INTO b VALUES(2,1,5: eq
  after INSERT INTO t VALUES(2,1): eq
  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
  after repair: eq
  repaired INSERT INTO b VALUES(52,: eq
  repaired INSERT INTO t VALUES(52,: eq
  left triggers=0
## base renamed to colliding
  trans=__mv_new_rows,__mv_old_rows
  drift={'v': 'invalid'}
  INSERT INTO __mv_new_rows VALU: UndefinedTable relation "l416cfc9e.b" does not exist LINE 2: SELECT t.id,n.w FROM "l416cfc9e".t JOIN "l416cfc9e".b n ... ^ QUERY: INSERT INTO __m
  after INSERT INTO __mv_new_rows : eq
  INSERT INTO t VALUES(2,1): UndefinedTable relation "l416cfc9e.b" does not exist LINE 2: SELECT t.id,n.w FROM "l416cfc9e".t JOIN "l416cfc9e".b n ... ^ QUERY: INSERT INTO __m
  after INSERT INTO t VALUES(2,1): eq
  repair: UnsupportedMaterializedViewError View 'v': the engine must bind it to report its result types and the tables it reads, and the view cannot bind (rejected): relatio
  trans=__mv_new_rows,__mv_old_rows drift={'v': 'invalid'}
  after repair: eq
  INSERT INTO __mv_new_rows VALU: UndefinedTable relation "l416cfc9e.b" does not exist LINE 2: SELECT t.id,n.w FROM "l416cfc9e".t JOIN "l416cfc9e".b n ... ^ QUERY: INSERT INTO __m
  repaired INSERT INTO __mv_new_row: eq
  INSERT INTO t VALUES(52,1): UndefinedTable relation "l416cfc9e.b" does not exist LINE 2: SELECT t.id,n.w FROM "l416cfc9e".t JOIN "l416cfc9e".b n ... ^ QUERY: INSERT INTO __m
  repaired INSERT INTO t VALUES(52,: eq
  left triggers=0
## user view replaced to read colliding
  trans=__mv_new_rows,__mv_old_rows
  drift={'v': 'drifted'}
  after INSERT INTO __mv_new_rows : DIVERGE mv=['(1, 100)'] live=['(1, 5)', '(1, 7)']
  after INSERT INTO t VALUES(2,1): DIVERGE mv=['(1, 100)', '(2, 100)'] live=['(1, 5)', '(1, 7)', '(2, 5)', '(2, 7)']
  trans=__mv_new_rows_1,__mv_old_rows_1 drift={'v': 'ok'}
  after repair: eq
  repaired INSERT INTO __mv_new_row: eq
  repaired INSERT INTO t VALUES(52,: eq
  left triggers=0
## nested over MV named colliding
  trans=__mv_new_rows,__mv_new_rows_1,__mv_old_rows,__mv_old_rows_1
  drift={'__mv_new_rows': 'ok', 'v': 'ok'}
  after INSERT INTO b VALUES(2,1,5: eq
  after INSERT INTO t VALUES(2,1): eq
  left triggers=6
```

### sib-fix.txt
```
sib __mv_w               OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibwin __mv_w            OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibalias __mv_w          OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibcte __mv_w            OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sib __mv_win             OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibwin __mv_win          OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibalias __mv_win        OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibcte __mv_win          OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sib __mv_u               OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibwin __mv_u            OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibalias __mv_u          OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibcte __mv_u            OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sib __mv_fn              OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibwin __mv_fn           OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibalias __mv_fn         OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibcte __mv_fn           OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sib __mv_bounds          OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibwin __mv_bounds       OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibalias __mv_bounds     OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibcte __mv_bounds       OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sib __mv_batched_src     OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibwin __mv_batched_src  OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibalias __mv_batched_src OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibcte __mv_batched_src  OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sib __mv_n               OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibwin __mv_n            OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibalias __mv_n          OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibcte __mv_n            OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sib __mv_o               OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibwin __mv_o            OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibalias __mv_o          OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibcte __mv_o            OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sib __mv_s               OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibwin __mv_s            OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibalias __mv_s          OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
sibcte __mv_s            OK  trans=__mv_new_rows,__mv_old_rows drift={'v': 'ok'}
```

### faults-tests.txt
```
F1 no referenced_tables SURVIVED rc=0
F2 no engine_tables SURVIVED rc=0
F3 no schemas SURVIVED rc=0
F4 no original sql SURVIVED rc=0
F5 no raw sql KILLED test_pg_transition_table_names_avoid_user_relation_collisions
F6 old collision ignored KILLED test_native_join_with_mv_prefix_tables_matches_live_view
F7 new collision ignored KILLED test_native_join_with_mv_prefix_tables_matches_live_view
F8 chain checks only new SURVIVED rc=0
F9 chain checks only old KILLED test_pg_transition_table_names_avoid_user_relation_collisions
F10 signed new default KILLED test_native_pg_renamed_transition_tables_on_the_delta_path
F11 signed old default KILLED test_native_pg_renamed_transition_tables_on_the_delta_path
F12 stage INSERT default SURVIVED rc=0
F13 stage DELETE default SURVIVED rc=0
F14 stage UPDATE old default SURVIVED rc=0
F15 stage UPDATE new default SURVIVED rc=0
F16 referencing INSERT default KILLED test_native_join_with_mv_prefix_tables_matches_live_view
F17 referencing DELETE default KILLED test_native_join_with_mv_prefix_tables_matches_live_view
F18 guard default KILLED test_native_join_with_mv_prefix_tables_matches_live_view
F19 virtual new default SURVIVED rc=0
F20 virtual old default SURVIVED rc=0
F21 swallow parse SURVIVED rc=0
F22 referencing UPDATE swapped KILLED test_native_pg_renamed_transition_tables_on_the_delta_path
```

### probe.py
```
import sys, re, warnings, uuid, traceback
tree, port = sys.argv[1], sys.argv[2]; only=""
sys.path.insert(0, tree); warnings.simplefilter("ignore")
import psycopg2, matview
from matview_sync import MaterializedViewManager
assert matview.__file__.startswith(tree), matview.__file__
def con():
    return psycopg2.connect(f"postgresql://postgres:p@127.0.0.1:{port}/postgres")
N="__mv_new_rows"; O="__mv_old_rows"
T="CREATE TABLE t(id int PRIMARY KEY,k int); INSERT INTO t VALUES (1,1);"
def tb(n,extra=""): return f"CREATE TABLE {n}(id int PRIMARY KEY,k int,w int){extra}; INSERT INTO {n} VALUES (1,1,100);"
def dml(n,k=1): return [f"INSERT INTO {n} VALUES (2,1,5)","INSERT INTO t VALUES (2,1)",f"UPDATE {n} SET w=150 WHERE id=1","UPDATE t SET k=1",f"DELETE FROM {n} WHERE id=2","DELETE FROM t WHERE id=2",f"TRUNCATE {n}"]
J="SELECT t.id,n.w FROM t JOIN {} n ON n.k=t.k"
C={}
for n in (N,O): C["table "+n]=(T+tb(n),"v",J.format(n),dml(n))
C["quoted"]=(T+tb(N),"v",J.format('"__mv_new_rows"'),dml(N))
C["qualified public-like"]=(T+tb(N),"v",J.format('{S}.'+N),dml(N))
C["uppercase quoted"]=(T+tb('"__MV_NEW_ROWS"'),"v",J.format('"__MV_NEW_ROWS"'),dml('"__MV_NEW_ROWS"'))
C["unquoted folded"]=(T+tb(N),"v",J.format('__MV_New_Rows'),dml(N))
C["user view named"]=(T+tb("b")+f"CREATE VIEW {N} AS SELECT * FROM b;","v",J.format(N),dml("b"))
C["user view over it"]=(T+tb(N)+f"CREATE VIEW uv AS SELECT * FROM {N};","v",J.format("uv"),dml(N))
C["user view 2 deep"]=(T+tb(N)+f"CREATE VIEW uv AS SELECT * FROM {N}; CREATE VIEW uw AS SELECT * FROM uv;","v",J.format("uw"),dml(N))
C["single table"]=(T+tb(N),"v",f"SELECT id,w FROM {N}",dml(N))
C["single via user view"]=(T+tb(N)+f"CREATE VIEW uv AS SELECT * FROM {N};","v","SELECT k,SUM(w) s FROM uv GROUP BY k",dml(N))
C["exists"]=(T+tb(N),"v",f"SELECT id FROM t WHERE EXISTS(SELECT 1 FROM {N} n WHERE n.k=t.k AND n.w>100)",dml(N))
C["scalar sub"]=(T+tb(N),"v",f"SELECT id,(SELECT SUM(w) FROM {N}) s FROM t",dml(N))
C["agg join"]=(T+tb(N),"v",f"SELECT t.k,SUM(n.w) s,COUNT(*) c FROM t JOIN {N} n ON n.k=t.k GROUP BY t.k",dml(N))
C["left join"]=(T+tb(N),"v",f"SELECT t.id,n.w FROM t LEFT JOIN {N} n ON n.k=t.k",dml(N))
C["union all"]=(T+tb(N),"v",f"SELECT id FROM t UNION ALL SELECT w FROM {N}",dml(N))
C["comma"]=(T+tb(N),"v",f"SELECT t.id,{N}.w FROM t, {N} WHERE {N}.k=t.k",dml(N))
C["cte recursion"]=(T+tb("b"),"v",f"WITH RECURSIVE {N} AS (SELECT id,k FROM t UNION SELECT n.id+100,n.k FROM {N} n WHERE n.id<50) SELECT * FROM {N}",dml("b"))
C["cte old agg"]=(T+tb("b"),"v",f"WITH {O} AS (SELECT k,SUM(w) s FROM b GROUP BY k) SELECT t.id,o.s FROM t JOIN {O} o ON o.k=t.k",dml("b"))
C["alias"]=(T+tb("b"),"v",f"SELECT {N}.k,SUM({N}.w) s FROM b AS {N} GROUP BY {N}.k",dml("b"))
C["alias join"]=(T+tb("b"),"v",f"SELECT t.id,{O}.w FROM t JOIN b AS {O} ON {O}.k=t.k",dml("b"))
C["subq alias"]=(T+tb("b"),"v",f"SELECT {N}.k,{N}.s FROM (SELECT k,SUM(w) s FROM b GROUP BY k) {N}",dml("b"))
C["both+_1"]=(T+tb(N)+tb(N+"_1")+tb(O+"_2"),"v",f"SELECT t.id,n.w,m.w AS x,o.w y FROM t JOIN {N} n ON n.k=t.k JOIN {N}_1 m ON m.k=t.k JOIN {O}_2 o ON o.k=t.k",dml(N)+["UPDATE "+N+"_1 SET w=3","UPDATE "+O+"_2 SET w=4"])
C["unreferenced _1"]=(T+tb(N)+tb(N+"_1"),"v",J.format(N),dml(N))
C["partitioned"]=(T+f"CREATE TABLE {N}(id int,k int,w int) PARTITION BY RANGE(id);CREATE TABLE pa PARTITION OF {N} FOR VALUES FROM (0) TO (2);CREATE TABLE pb PARTITION OF {N} DEFAULT;INSERT INTO {N} VALUES (1,1,100);","v",J.format(N),dml(N)+["INSERT INTO pb VALUES (7,1,7)"])
C["partition child"]=(T+f"CREATE TABLE p(id int,k int,w int) PARTITION BY RANGE(id);CREATE TABLE {N} PARTITION OF p FOR VALUES FROM (0) TO (5);INSERT INTO p VALUES (1,1,100);","v",J.format("p"),dml("p")+[f"INSERT INTO {N} VALUES (3,1,7)"])
C["inherit child"]=(T+tb("p")+f"CREATE TABLE {N}() INHERITS (p);","v",J.format("p"),dml("p")+[f"INSERT INTO {N} VALUES (3,1,7)"])
C["pg matview"]=(T+tb("b")+f"CREATE MATERIALIZED VIEW {N} AS SELECT * FROM b;","v",J.format(N),dml("b"))
C["foreign table"]=(T+tb("b")+f"CREATE EXTENSION IF NOT EXISTS postgres_fdw SCHEMA public;DROP SERVER IF EXISTS s CASCADE;CREATE SERVER s FOREIGN DATA WRAPPER postgres_fdw OPTIONS (dbname 'postgres');CREATE USER MAPPING FOR postgres SERVER s OPTIONS(user 'postgres',password 'p');CREATE FOREIGN TABLE {N}(id int,k int,w int) SERVER s OPTIONS(schema_name '{{S}}',table_name 'b');","v",J.format(N),["IN
C["temp table"]=(T+f"CREATE TEMP TABLE {N}(id int PRIMARY KEY,k int,w int);INSERT INTO {N} VALUES (1,1,100);","v",J.format(N),dml(N))
C["unlogged"]=(T+tb(N).replace("CREATE TABLE","CREATE UNLOGGED TABLE"),"v",J.format(N),dml(N))
C["MV named new"]=(T+tb("b"),N,"SELECT k,SUM(w) s FROM b GROUP BY k",dml("b"))
C["MV named new row"]=(T+tb("b"),N,"SELECT id,w FROM b",dml("b"))
C["MV named new join"]=(T+tb("b"),N,J.format("b"),dml("b"))
C["MV named old distinct"]=(T+tb("b"),O,"SELECT k,COUNT(DISTINCT w) s FROM b GROUP BY k",dml("b"))
C["MV named new minmax"]=(T+tb("b"),N,"SELECT k,MIN(w) s FROM b GROUP BY k",dml("b"))
C["MV named new window"]=(T+tb("b"),N,"SELECT id,ROW_NUMBER() OVER(PARTITION BY k ORDER BY id) r FROM b",dml("b"))
C["unicode ident"]=(T+tb(N),"v",J.format('U&"\\005f_mv_new_rows"'),dml(N))
C["control __mv_x"]=(T+tb("__mv_x"),"v",J.format("__mv_x"),dml("__mv_x"))
C["tables fn TABLE cmd"]=(T+tb(N),"v",f"SELECT t.id,x.w FROM t JOIN (TABLE {N}) x ON x.k=t.k",dml(N))
C["ONLY"]=(T+tb(N),"v",f"SELECT t.id,n.w FROM t JOIN ONLY {N} n ON n.k=t.k",dml(N))
C["distinct cte inl"]=(T+tb("b"),"v",f"WITH {N} AS (SELECT * FROM b) SELECT k,COUNT(DISTINCT w) c,MIN(w) m FROM {N} GROUP BY k",dml("b"))
C["generated virt"]=(T+"CREATE TABLE b(id int PRIMARY KEY,k int,w int,g int GENERATED ALWAYS AS (w*2) STORED);INSERT INTO b VALUES(1,1,100);","v",f"WITH {N} AS (SELECT * FROM b) SELECT k,SUM(g) s FROM {N} GROUP BY k",dml("b"))
C["generated virtual"]=(T+"CREATE TABLE b(id int PRIMARY KEY,k int,w int,g int GENERATED ALWAYS AS (w*2) VIRTUAL);INSERT INTO b VALUES(1,1,100);","v",f"WITH {N} AS (SELECT * FROM b) SELECT k,SUM(g) s FROM {N} GROUP BY k",dml("b"))

U="CREATE TABLE u(id int PRIMARY KEY,k int NOT NULL,x int);INSERT INTO u VALUES(1,1,9);"
TB="CREATE TABLE b(id int PRIMARY KEY,k int NOT NULL,w int);INSERT INTO b VALUES(1,1,100);"
Q=["INSERT INTO b VALUES (2,1,5),(3,2,6)","INSERT INTO u VALUES (2,2,1)","UPDATE b SET w=w+1","UPDATE b SET k=2 WHERE id=1","UPDATE u SET x=3","DELETE FROM b WHERE id=2","DELETE FROM u WHERE id=1"]
C["stg inl join agg"]=(U+TB,"v",f"WITH {N} AS (SELECT * FROM b) SELECT u.k,SUM(n.w) s,COUNT(*) c FROM u JOIN {N} n ON n.k=u.k GROUP BY u.k",Q)
C["stg inl join"]=(U+TB,"v",f"WITH {N} AS (SELECT * FROM b) SELECT u.id,n.id AS nid,n.w FROM u JOIN {N} n ON n.k=u.k",Q)
C["stg inl left join agg"]=(U+TB,"v",f"WITH {O} AS (SELECT * FROM b) SELECT u.k,COUNT(n.w) c FROM u LEFT JOIN {O} n ON n.k=u.k GROUP BY u.k",Q)
C["stg inl row"]=(U+TB,"v",f"WITH {N} AS (SELECT * FROM b) SELECT id,k,w FROM {N} WHERE w>3",Q)
C["stg inl minmax"]=(U+TB,"v",f"WITH {O} AS (SELECT * FROM b) SELECT k,MIN(w) a,MAX(w) z FROM {O} GROUP BY k",Q)
C["stg inl window"]=(U+TB,"v",f"WITH {O} AS (SELECT * FROM b) SELECT id,k,ROW_NUMBER() OVER(PARTITION BY k ORDER BY id) r FROM {O}",Q)
C["stg inl distinct"]=(U+TB,"v",f"WITH {O} AS (SELECT * FROM b) SELECT DISTINCT k FROM {O}",Q)
C["stg derived"]=(U+TB,"v",f"SELECT k,SUM(w) s FROM (WITH {N} AS (SELECT * FROM b) SELECT * FROM {N}) q GROUP BY k",Q)
C["chain old_1"]=(T+tb(N)+tb(O+"_1"),"v",f"SELECT t.id,n.w,m.w AS x FROM t JOIN {N} n ON n.k=t.k JOIN {O}_1 m ON m.k=t.k",dml(N)+[f"UPDATE {O}_1 SET w=4",f"DELETE FROM {O}_1"])
def snap(c,rel):
    c.execute(f'SELECT * FROM {rel}'); return sorted(map(repr,c.fetchall())),[d[1] for d in c.description]
for name,(ddl,vn,sel,ops) in C.items():
    if only and only not in name: continue
    S="x"+uuid.uuid4().hex[:8]; c=con(); c.autocommit=True; cur=c.cursor(); out=[]
    try:
        cur.execute(f"CREATE SCHEMA {S}; SET search_path TO {S}")
        try: cur.execute(ddl.replace("{S}",S))
        except Exception as e: print(f"{name:24} SETUP {str(e)[:90]!r}"); continue
        sel=sel.replace("{S}",S)
        cur.execute(f"CREATE VIEW live AS {sel}"); c.autocommit=False
        m=MaterializedViewManager(c)
        try: pl=m.register_view(f"CREATE VIEW {vn} AS {sel}")
        except Exception as e: c.rollback(); print(f"{name:24} REFUSED {type(e).__name__}: {' '.join(str(e).split())[:170]}"); continue
        c.commit()
        cur.execute("select string_agg(distinct coalesce(tgnewtable,tgoldtable),',') from pg_trigger where not tgisinternal and tgrelid in (select oid from pg_class where relnamespace=%s::regnamespace)",(S,)); tn=cur.fetchone()[0]
        cur.execute("select count(*) from pg_proc where pronamespace=%s::regnamespace and prosrc ~* 'TRUNCATE|DELETE FROM [^ ]+;'",(S,)); fr=cur.fetchone()[0]
        a,b=snap(cur,vn),snap(cur,"live"); 
        if a!=b: out.append(f"INIT {a}!={b}")
        for o in ops:
            try: cur.execute(o); c.commit()
            except Exception as e: c.rollback(); out.append(f"ERR {o[:40]}: {str(e).splitlines()[0][:80]}"); continue
            a,b=snap(cur,vn),snap(cur,"live"); c.commit()
            if a!=b: out.append(f"DIVERGE {o[:40]}: mv={a} live={b}"[:220]); 
        d=None
        try: d=m.check_schema_drift(); c.commit()
        except Exception as e: c.rollback(); d=f"{type(e).__name__} {str(e)[:80]}"
        print(f"{name:24} {'OK ' if not out else 'BAD'} trans={tn} drift={d}", *out[:3], sep="\n      " if out else " ")
    except Exception as e:
        print(f"{name:24} HARNESS {type(e).__name__} {str(e)[:200]}")
    finally:
        c.rollback(); c.autocommit=True
        try: cur.execute(f"DROP SCHEMA IF EXISTS {S} CASCADE")
        except Exception: pass
        c.close()
```

### late.py
```
import sys,uuid,warnings,re
tree,port=sys.argv[1:3]; sys.path.insert(0,tree); warnings.simplefilter("ignore")
import psycopg2
from matview_sync import MaterializedViewManager as M
N="__mv_new_rows"
def run(name,ddl,sel,late,dml,vn="v",pre=None,fix=("repair","rereg")):
    c=psycopg2.connect(f"postgresql://postgres:p@127.0.0.1:{port}/postgres");c.autocommit=True;q=c.cursor();S="l"+uuid.uuid4().hex[:8]
    q.execute(f"CREATE SCHEMA {S};SET search_path TO {S};"+ddl); c.autocommit=False; log=[]
    def do(l,f):
        try: r=f(); c.commit(); return r
        except Exception as e: c.rollback(); log.append(f"{l}: {type(e).__name__} {' '.join(str(e).split())[:130]}"); return None
    def cmp(l):
        def f():
            q.execute(f"SELECT * FROM {vn}");a=sorted(map(repr,q.fetchall()));q.execute("SELECT * FROM live");b=sorted(map(repr,q.fetchall()))
            log.append(f"{l}: {'eq' if a==b else f'DIVERGE mv={a} live={b}'[:150]}")
        do(l,f)
    def tn():
        q.execute("select string_agg(distinct coalesce(tgnewtable,tgoldtable),',') from pg_trigger where not tgisinternal and tgrelid in (select oid from pg_class where relnamespace=%s::regnamespace)",(S,)); return q.fetchone()[0]
    m=M(c)
    if pre: do("pre",lambda:m.register_view(pre))
    do("live",lambda:q.execute(f"CREATE VIEW live AS {sel}"))
    do("reg",lambda:m.register_view(f"CREATE VIEW {vn} AS {sel}")); log.append(f"trans={do('tn',tn)}")
    if late: do("late",lambda:q.execute(late))
    log.append(f"drift={do('drift',m.check_schema_drift)}")
    for d in dml: do(d[:30],lambda:q.execute(d)); cmp("after "+d[:26])
    if late:
        do("repair",lambda:m.repair_view(vn)); log.append(f"trans={do('tn',tn)} drift={do('drift',m.check_schema_drift)}"); cmp("after repair")
        for d in dml: d=re.sub(r"\((\d+),",lambda x:f"({int(x[1])+50},",d); do(d[:30],lambda:q.execute(d)); cmp("repaired "+d[:24])
    do("drop",lambda:m.drop_view(vn))
    q.execute("select count(*) from pg_trigger where not tgisinternal and tgrelid in (select oid from pg_class where relnamespace=%s::regnamespace)",(S,)); log.append(f"left triggers={q.fetchone()[0]}")
    c.rollback();c.autocommit=True;q.execute(f"DROP SCHEMA {S} CASCADE");c.close()
    print(f"## {name}\n  "+"\n  ".join(log))
T="CREATE TABLE t(id int PRIMARY KEY,k int);INSERT INTO t VALUES(1,1);CREATE TABLE b(id int PRIMARY KEY,k int,w int);INSERT INTO b VALUES(1,1,100);"
CN=f"CREATE TABLE {N}(id int PRIMARY KEY,k int,w int);INSERT INTO {N} VALUES(1,1,7);"
J="SELECT t.id,n.w FROM t JOIN b n ON n.k=t.k"
D=["INSERT INTO b VALUES(2,1,5)","INSERT INTO t VALUES(2,1)"]; DN=[x.replace(" b "," "+N+" ") for x in D]
run("unrelated colliding table created later",T,J,CN,D)
run("base renamed to colliding",T,J,f"ALTER TABLE b RENAME TO {N}",DN)
run("user view replaced to read colliding",T+CN+"CREATE VIEW uv AS SELECT * FROM b;",J.replace("b n","uv n"),f"CREATE OR REPLACE VIEW uv AS SELECT * FROM {N}",DN)
run("nested over MV named colliding",T,f"SELECT t.id,n.s FROM t JOIN {N} n ON n.k=t.k",None,D,pre=f"CREATE VIEW {N} AS SELECT k,SUM(w) s FROM b GROUP BY k")
```

### multi.py
```
import sys, re, warnings, uuid, traceback
tree, port = sys.argv[1], sys.argv[2]; only=""
sys.path.insert(0, tree); warnings.simplefilter("ignore")
import psycopg2, matview
from matview_sync import MaterializedViewManager
assert matview.__file__.startswith(tree), matview.__file__
def con():
    return psycopg2.connect(f"postgresql://postgres:p@127.0.0.1:{port}/postgres")
N="__mv_new_rows"; O="__mv_old_rows"
T="CREATE TABLE t(id int PRIMARY KEY,k int); INSERT INTO t VALUES (1,1);"
def tb(n,extra=""): return f"CREATE TABLE {n}(id int PRIMARY KEY,k int,w int){extra}; INSERT INTO {n} VALUES (1,1,100);"
def dml(n,k=1): return [f"INSERT INTO {n} VALUES (2,1,5)","INSERT INTO t VALUES (2,1)",f"UPDATE {n} SET w=150 WHERE id=1","UPDATE t SET k=1",f"DELETE FROM {n} WHERE id=2","DELETE FROM t WHERE id=2",f"TRUNCATE {n}"]
J="SELECT t.id,n.w FROM t JOIN {} n ON n.k=t.k"
C={}
U="CREATE TABLE u(id int PRIMARY KEY,k int NOT NULL,w int);INSERT INTO u VALUES(1,1,9);CREATE TABLE t(id int PRIMARY KEY,k int NOT NULL,v int);INSERT INTO t VALUES(1,1,1);"
Q=["INSERT INTO t VALUES (2,1,5),(3,2,6)","INSERT INTO u VALUES (2,2,1)","UPDATE t SET v=v+1","UPDATE t SET k=2 WHERE id=1","UPDATE u SET w=3","DELETE FROM t WHERE id=2","DELETE FROM u WHERE id=1"]
JJ="SELECT t.id,u.id AS uid,u.w FROM t JOIN u ON u.k=t.k"; A="SELECT t.k,SUM(u.w) s,COUNT(*) c FROM t JOIN u ON u.k=t.k GROUP BY t.k"
for n,q in (("join",JJ),("agg",A)):
    C["control "+n]=(U,"v",q,Q)
    C["unused "+n]=(U,"v",f"WITH {N} AS (SELECT * FROM t) {q}",Q)
    C["both "+n]=(U,"v",f"WITH {N} AS (SELECT * FROM u), {O} AS (SELECT * FROM t) "+q.replace("FROM t JOIN u ON",f"FROM {O} t JOIN {N} u ON"),Q)
    C["one "+n]=(U,"v",f"WITH {N} AS (SELECT * FROM u) "+q.replace("JOIN u ON",f"JOIN {N} u ON"),Q)
    C["derived "+n]=(U,"v",q.replace("JOIN u ON",f"JOIN (WITH {N} AS (SELECT * FROM u) SELECT * FROM {N}) u ON"),Q)
    C["whole "+n]=(U,"v",f"WITH {N} AS ({q}) SELECT * FROM {N}",Q)
    C["uview "+n]=(U+f"CREATE VIEW {N} AS SELECT * FROM u;","v",q.replace("JOIN u ON",f"JOIN {N} u ON"),Q)
C["self"]=(U,"v",f"WITH {N} AS (SELECT * FROM t) SELECT a.id,b.id AS bid,b.v FROM {N} a JOIN {N} b ON a.k=b.k",Q)
def snap(c,rel):
    c.execute(f'SELECT * FROM {rel}'); return sorted(map(repr,c.fetchall())),[d[1] for d in c.description]
for name,(ddl,vn,sel,ops) in C.items():
    if only and only not in name: continue
    S="x"+uuid.uuid4().hex[:8]; c=con(); c.autocommit=True; cur=c.cursor(); out=[]
    try:
        cur.execute(f"CREATE SCHEMA {S}; SET search_path TO {S}")
        try: cur.execute(ddl.replace("{S}",S))
        except Exception as e: print(f"{name:24} SETUP {str(e)[:90]!r}"); continue
        sel=sel.replace("{S}",S)
        cur.execute(f"CREATE VIEW live AS {sel}"); c.autocommit=False
        m=MaterializedViewManager(c)
        try: pl=m.register_view(f"CREATE VIEW {vn} AS {sel}")
        except Exception as e: c.rollback(); print(f"{name:24} REFUSED {type(e).__name__}: {' '.join(str(e).split())[:170]}"); continue
        c.commit()
        cur.execute("select string_agg(distinct coalesce(tgnewtable,tgoldtable),',') from pg_trigger where not tgisinternal and tgrelid in (select oid from pg_class where relnamespace=%s::regnamespace)",(S,)); tn=cur.fetchone()[0]
        cur.execute("select count(*) from pg_proc where pronamespace=%s::regnamespace and prosrc ~* 'TRUNCATE|DELETE FROM [^ ]+;'",(S,)); fr=cur.fetchone()[0]; cur.execute("select count(*) from pg_proc where pronamespace=%s::regnamespace and prosrc ~ 'INSERT INTO [^ ]*stg'",(S,)); tn=f"{tn} stgfns={cur.fetchone()[0]}"
        a,b=snap(cur,vn),snap(cur,"live"); 
        if a!=b: out.append(f"INIT {a}!={b}")
        for o in ops:
            try: cur.execute(o); c.commit()
            except Exception as e: c.rollback(); out.append(f"ERR {o[:40]}: {str(e).splitlines()[0][:80]}"); continue
            a,b=snap(cur,vn),snap(cur,"live"); c.commit()
            if a!=b: out.append(f"DIVERGE {o[:40]}: mv={a} live={b}"[:220]); 
        d=None
        try: d=m.check_schema_drift(); c.commit()
        except Exception as e: c.rollback(); d=f"{type(e).__name__} {str(e)[:80]}"
        print(f"{name:24} {'OK ' if not out else 'BAD'} trans={tn} drift={d}", *out[:3], sep="\n      " if out else " ")
    except Exception as e:
        print(f"{name:24} HARNESS {type(e).__name__} {str(e)[:200]}")
    finally:
        c.rollback(); c.autocommit=True
        try: cur.execute(f"DROP SCHEMA IF EXISTS {S} CASCADE")
        except Exception: pass
        c.close()
```

### sib2.py
```
import sys, re, warnings, uuid, traceback
tree, port = sys.argv[1], sys.argv[2]; only=""
sys.path.insert(0, tree); warnings.simplefilter("ignore")
import psycopg2, matview
from matview_sync import MaterializedViewManager
assert matview.__file__.startswith(tree), matview.__file__
def con():
    return psycopg2.connect(f"postgresql://postgres:p@127.0.0.1:{port}/postgres")
N="__mv_new_rows"; O="__mv_old_rows"
T="CREATE TABLE t(id int PRIMARY KEY,k int); INSERT INTO t VALUES (1,1);"
def tb(n,extra=""): return f"CREATE TABLE {n}(id int PRIMARY KEY,k int,w int){extra}; INSERT INTO {n} VALUES (1,1,100);"
def dml(n,k=1): return [f"INSERT INTO {n} VALUES (2,1,5)","INSERT INTO t VALUES (2,1)",f"UPDATE {n} SET w=150 WHERE id=1","UPDATE t SET k=1",f"DELETE FROM {n} WHERE id=2","DELETE FROM t WHERE id=2",f"TRUNCATE {n}"]
J="SELECT t.id,n.w FROM t JOIN {} n ON n.k=t.k"
C={}
for n in ("__mv_w","__mv_win","__mv_u","__mv_fn","__mv_bounds","__mv_batched_src","__mv_n","__mv_o","__mv_s"):
    C["sib "+n]=(T+tb(n),"v",J.format(n),dml(n))
    C["sibwin "+n]=(T+tb(n)+tb("b"),"v",f"SELECT id,k,ROW_NUMBER() OVER(PARTITION BY k ORDER BY id) r FROM b WHERE EXISTS(SELECT 1 FROM {n} x WHERE x.k=b.k)",dml(n)[:1]+["INSERT INTO b VALUES (2,1,5)","UPDATE b SET k=2 WHERE id=1"])
    C["sibalias "+n]=(T+tb("b"),"v",f"SELECT {n}.k,SUM({n}.w) s FROM b AS {n} GROUP BY {n}.k",dml("b"))
    C["sibcte "+n]=(T+tb("b"),"v",f"WITH {n} AS (SELECT * FROM b) SELECT id,k,ROW_NUMBER() OVER(PARTITION BY k ORDER BY id) r FROM {n}",dml("b"))
def snap(c,rel):
    c.execute(f'SELECT * FROM {rel}'); return sorted(map(repr,c.fetchall())),[d[1] for d in c.description]
for name,(ddl,vn,sel,ops) in C.items():
    if only and only not in name: continue
    S="x"+uuid.uuid4().hex[:8]; c=con(); c.autocommit=True; cur=c.cursor(); out=[]
    try:
        cur.execute(f"CREATE SCHEMA {S}; SET search_path TO {S}")
        try: cur.execute(ddl.replace("{S}",S))
        except Exception as e: print(f"{name:24} SETUP {str(e)[:90]!r}"); continue
        sel=sel.replace("{S}",S)
        cur.execute(f"CREATE VIEW live AS {sel}"); c.autocommit=False
        m=MaterializedViewManager(c)
        try: pl=m.register_view(f"CREATE VIEW {vn} AS {sel}")
        except Exception as e: c.rollback(); print(f"{name:24} REFUSED {type(e).__name__}: {' '.join(str(e).split())[:170]}"); continue
        c.commit()
        cur.execute("select string_agg(distinct coalesce(tgnewtable,tgoldtable),',') from pg_trigger where not tgisinternal and tgrelid in (select oid from pg_class where relnamespace=%s::regnamespace)",(S,)); tn=cur.fetchone()[0]
        cur.execute("select count(*) from pg_proc where pronamespace=%s::regnamespace and prosrc ~* 'TRUNCATE|DELETE FROM [^ ]+;'",(S,)); fr=cur.fetchone()[0]
        a,b=snap(cur,vn),snap(cur,"live"); 
        if a!=b: out.append(f"INIT {a}!={b}")
        for o in ops:
            try: cur.execute(o); c.commit()
            except Exception as e: c.rollback(); out.append(f"ERR {o[:40]}: {str(e).splitlines()[0][:80]}"); continue
            a,b=snap(cur,vn),snap(cur,"live"); c.commit()
            if a!=b: out.append(f"DIVERGE {o[:40]}: mv={a} live={b}"[:220]); 
        d=None
        try: d=m.check_schema_drift(); c.commit()
        except Exception as e: c.rollback(); d=f"{type(e).__name__} {str(e)[:80]}"
        print(f"{name:24} {'OK ' if not out else 'BAD'} trans={tn} drift={d}", *out[:3], sep="\n      " if out else " ")
    except Exception as e:
        print(f"{name:24} HARNESS {type(e).__name__} {str(e)[:200]}")
    finally:
        c.rollback(); c.autocommit=True
        try: cur.execute(f"DROP SCHEMA IF EXISTS {S} CASCADE")
        except Exception: pass
        c.close()
```

### b13.py
```
import sys; src=open(sys.argv[0].replace("b13.py","late.py")).read(); exec(src.split('run("unrelated')[0])
L="v"*70
run("overlong MV + colliding join",T+CN,J.replace("b n",N+" n"),"SELECT 1",DN,vn=L)
c=psycopg2.connect(f"postgresql://postgres:p@127.0.0.1:{port}/postgres");q=c.cursor();q.execute("CREATE SCHEMA o1;SET search_path TO o1;"+T+CN);c.commit()
m=M(c); sel=J.replace("b n",N+" n"); m.register_view(f"CREATE VIEW {L} AS {sel}"); c.commit()
try: m.register_view(f"CREATE VIEW {L}x AS {sel}"); print("second registered")
except Exception as e: print(type(e).__name__, str(e)[:120])
c.rollback(); c.autocommit=True; q.execute("DROP SCHEMA o1 CASCADE")
```

### prop.py
```
import sys,re,warnings; sys.path.insert(0,sys.argv[1]); warnings.simplefilter("ignore")
from unittest import mock
from test_binding import generate_materialized_view, Dialect
from matview.dialects.pg_statement import PgStatementMaintenanceMixin as K
D="CREATE TABLE t(id INT PRIMARY KEY,k INT NOT NULL,v INT, g INT GENERATED ALWAYS AS (v*2) VIRTUAL);CREATE TABLE u(id INT PRIMARY KEY,k INT NOT NULL,w INT);"
bad=[]
with mock.patch.object(K,"_pg_transition_table_names",lambda s:("__mv_new_rows_1","__mv_old_rows_1")):
    for q in ("SELECT t.k,SUM(u.w) s,COUNT(*) c FROM t JOIN u ON u.k=t.k GROUP BY t.k","SELECT k,SUM(g) s FROM t GROUP BY k","SELECT k,SUM(v) s FROM t GROUP BY k","SELECT id,k FROM t"):
        s="\n".join(generate_materialized_view(D,f"CREATE VIEW v AS {q};",dialect=Dialect.POSTGRES).trigger_ddls)
        if re.search(r"__mv_(new|old)_rows(?!_1)",s): bad.append(q[:30])
p=generate_materialized_view("CREATE TABLE t(id INT PRIMARY KEY,k INT);CREATE TABLE __mv_new_rows(id INT PRIMARY KEY,k INT,w INT);CREATE TABLE __mv_old_rows_1(id INT PRIMARY KEY,k INT,w INT);","CREATE VIEW v AS SELECT t.id,n.w,m.w AS x FROM t JOIN __mv_new_rows n ON n.k=t.k JOIN __mv_old_rows_1 m ON m.k=t.k;",dialect=Dialect.POSTGRES)
if "TABLE AS __mv_new_rows_2" not in "\n".join(p.trigger_ddls): bad.append("chain-old")
print("x BAD "+str(bad) if bad else "PASS")
```

### faults.py
```
import subprocess,sys,os
W,mode=sys.argv[1],sys.argv[2]; f=W+"/matview/dialects/pg_statement.py"; o=open(f).read(); P="/home/cafxx/matview/.venv/bin/python"; S=os.path.dirname(sys.argv[0])
F=[("F1 no referenced_tables","{t.lower() for t in self.view.referenced_tables}","set()"),
("F2 no engine_tables","            taken.add(name.lower())\n        for name in self.schemas:","            pass\n        for name in self.schemas:"),
("F3 no schemas","        for name in self.schemas:\n            taken.add(name.lower())","        pass"),
("F4 no original sql","(self.view.original_select_sql, self.view.raw_select_sql):\n            if not sql","(self.view.raw_select_sql,):\n            if not sql"),
("F5 no raw sql","(self.view.original_select_sql, self.view.raw_select_sql):\n            if not sql","(self.view.original_select_sql,):\n            if not sql"),
("F6 old collision ignored","if PG_NEW_TABLE not in taken and PG_OLD_TABLE not in taken:","if PG_NEW_TABLE not in taken:"),
("F7 new collision ignored","if PG_NEW_TABLE not in taken and PG_OLD_TABLE not in taken:","if PG_OLD_TABLE not in taken:"),
("F8 chain checks only new","if cand_new not in taken and cand_old not in taken:","if cand_new not in taken:"),
("F9 chain checks only old","if cand_new not in taken and cand_old not in taken:","if cand_old not in taken:"),
("F10 signed new default","return signed_rows_sql(event, new_table=new_tbl, old_table=old_tbl)","return signed_rows_sql(event, old_table=old_tbl)"),
("F11 signed old default","return signed_rows_sql(event, new_table=new_tbl, old_table=old_tbl)","return signed_rows_sql(event, new_table=new_tbl)"),
("F12 stage INSERT default",'_branch_select(1, "__mv_n", new_tbl)','_branch_select(1, "__mv_n", PG_NEW_TABLE)'),
("F13 stage DELETE default",'_branch_select(-1, "__mv_o", old_tbl)','_branch_select(-1, "__mv_o", PG_OLD_TABLE)'),
("F14 stage UPDATE old default","_branch_select(-1, '__mv_o', old_tbl)","_branch_select(-1, '__mv_o', PG_OLD_TABLE)"),
("F15 stage UPDATE new default","_branch_select(1, '__mv_n', new_tbl)","_branch_select(1, '__mv_n', PG_NEW_TABLE)"),
("F16 referencing INSERT default",'"INSERT": f"NEW TABLE AS {new_tbl}"','"INSERT": f"NEW TABLE AS {PG_NEW_TABLE}"'),
("F17 referencing DELETE default",'"DELETE": f"OLD TABLE AS {old_tbl}"','"DELETE": f"OLD TABLE AS {PG_OLD_TABLE}"'),
("F18 guard default",'{"INSERT": new_tbl, "UPDATE": new_tbl, "DELETE": old_tbl}','{"INSERT": PG_NEW_TABLE, "UPDATE": PG_NEW_TABLE, "DELETE": PG_OLD_TABLE}'),
("F19 virtual new default",'_signed(1, "__mv_n", new_tbl)','_signed(1, "__mv_n", PG_NEW_TABLE)'),
("F20 virtual old default",'_signed(-1, "__mv_o", old_tbl)','_signed(-1, "__mv_o", PG_OLD_TABLE)'),
("F21 swallow parse","            for tbl in parse_sql_ast(sql, Dialect.POSTGRES).find_all(sqlglot_exp.Table):\n                if tbl.name:\n                    taken.add(tbl.name.lower())","            try:\n                for tbl in parse_sql_ast(sql, Dialect.POSTGRES).find_all(sqlglot_exp.Table):\n                    taken.add(tbl.name.lower())\n            except Exception:\n                
("F22 referencing UPDATE swapped",'f"OLD TABLE AS {old_tbl} NEW TABLE AS {new_tbl}"','f"OLD TABLE AS {new_tbl} NEW TABLE AS {old_tbl}"')]
try:
  for n,a,b in F:
    if mode=='probe' and n.split()[0] not in sys.argv[4].split(','): continue
    assert o.count(a)==1,(n,o.count(a)); open(f,"w").write(o.replace(a,b))
    if mode=="tests":
        r=subprocess.run([P,"-m","pytest","-q","-x","-p","no:cacheprovider","test_binding.py","-k","TransitionTableCollision"],cwd=W,capture_output=True,text=True); l=[x for x in r.stdout.splitlines() if x.startswith(("FAILED","SUBFAILED"))]
        print(n,"KILLED "+l[0].split("::")[-1][:70] if r.returncode==1 else f"SURVIVED rc={r.returncode}",flush=True)
    else:
        r=subprocess.run([P,S+"/"+(sys.argv[5] if len(sys.argv)>5 else "probe.py"),W,sys.argv[3]],cwd="/tmp",capture_output=True,text=True); l=[x for x in r.stdout.splitlines() if " BAD " in x or "ERR" in x or "DIV" in x or "HARNESS" in x or ("REFUSED" in x and "relation" in x and "temp" not in x and "pg mat" not in x)]
        print(n,"probe-bad:",len(l),[x[:24].strip() for x in l][:4],flush=True)
finally: open(f,"w").write(o)
```

# Delta review of origin/fix/p500 (c81801da, on master 4df13216), 2026-12-22

Reviewer: Opus 5.6 subagent of the lead session (https://claude.ai/code/session_013hkWpA66GGXMMCT1ncuQv6). Earlier review: `review-p500-2026-12-22.md` (its corpus.py and run.py were reused; run.py now creates STRICT tables on SQLite so that SUM is not refused).

## Brief (verbatim)

````text
Delta adversarial review of origin/fix/p500 (head c81801da; master 4df13216), commits after 3a48b1f3 (6 commits) which answer your own earlier review (~/.cache/matview-work/review-p500-2026-12-22.md: same findings; author's journal docs/provenance/journal/2026-12-22-pr500-window-offset.md Round 2; claims UNVERIFIED). Read /home/cafxx/matview/AGENTS.md first (read-only; NEVER edit/commit/checkout or `git stash` in /home/cafxx/matview; worktrees `git fetch origin && git worktree add --detach ~/.cache/matview-work/wt-rv-p500b origin/fix/p500` + one at origin/master; read-only python /home/cafxx/matview/.venv/bin/python). CLAIMS: (1) OFFSET is a clause when a LIMIT of its own SELECT is open at the same paren depth (replaces `_LIMIT_COUNT_ENDS` and the VAR+`(` rule): the 20 SQLite views exact again; MySQL 8.4/MariaDB 11.8 37 views exact; (2) on PG the keyword is quoted (lower-cased) after AS or a dot: 38 views, 30 failed before, 0 now; comment/TODO-DONE corrected; (3) 6 survivors pinned; 39-fault set all killed; 579 curated mutants, 0 of master's 540 lost; (4) TODO H22-09/H22-10 recorded (PG 'rename' claim UNVERIFIED); differential master vs branch 640 plans 0 differences. YOUR JOB: (a) rerun YOUR original 2,176-view corpus (scripts may be in ~/.cache/matview-work/review-p500-scripts or rebuild) on the new head for MySQL 8.4, MariaDB 11.8, PG 18, SQLite: no view may be wrong that master got right, count refusals vs master (the OFFSET over-refusal must be gone); extend with adversarial LIMIT/OFFSET shapes: `LIMIT a OFFSET b` with b as expression/param/subquery/CASE/string/hex/negative, LIMIT in subqueries/CTEs/UNION arms with OFFSET as column name next to them, `LIMIT x, y` (MySQL), OFFSET after FETCH FIRST (PG), OFFSET inside window frames/function calls, `OFFSET` column right after a closed paren / a string / a comment / newline; PG `AS window` / `t.window` / `AS offset` / `AS fetch` / quoted forms/case variants; (b) >= 300 ordinary plans master vs branch (incl. real WINDOW/OFFSET/FETCH users) 0 differences, classify any; (c) inject >= 15 faults in the new code (depth tracking off-by-one, LIMIT-open tracking not reset at SELECT boundaries/UNION/CTE, PG quoting skip, lower-casing, ...): each non-equivalent fault must fail a test; mutation_testing.py: no master mutant lost (script it); (d) no regex, TODO accuracy, runtime; (e) `git stash list` in /home/cafxx/matview exactly the one `WIP on fix/pg-search-path-pinning` entry. Verdict MERGE / FIX-THEN-MERGE / SEND-BACK with each NEW defect as a minimal deterministic repro. Journal to ~/.cache/matview-work/review-p500b-2026-12-22.md (brief verbatim, probes, report verbatim). HARD RULES: `nice -n 15`, <=2 heavy processes (B13, B12b, p499 review agents also run; containers one at a time, prefix `rvp500b-`, `--memory 2000m`, `docker rm -fv`), never delete/overwrite shared scratchpad files you did not create, context-mode (redirect long output, print tails/verdicts), delete worktrees/containers/scratch when done. REPORT <=8 lines.
````

## Key probes

Corpus result counts, original 2,176 then the 572 added views, new and master ("INVALID" = the engine rejects the live view):

- SQLite 3.46.1 (STRICT): see block `c.txt`; an earlier non-STRICT run also had 0 EXACT -> other.
- Remaining SQLite WRONG, same on master: label case (`Window`, `t.Window`: H22-10) and the unaliased window-function label. DMLERR: aliases rename/replace/show (H22-09).
- MySQL RAW -> DMLERR 4: division by 0 in my data. MariaDB `OFFSET 1 ROWS` without LIMIT: MariaDB's stored view drops the OFFSET (earlier review).
- Still raw on both trees: `WITH offset(a) AS (..)`, `q.limit`, `SELECT SQL_NO_CACHE offset`, PG `XMLELEMENT(NAME window, g)` (the last also with an ordinary name).
- My first ordinary-plan run had swapped arguments (all errors); the reported numbers are from the corrected run.
- PG 18 rename: `SELECT rename.id FROM t AS rename` is exact; with `WHERE rename.g > 1` the INSERT fails (UndefinedTable); two columns: refused. Same on both trees.
- Equivalent faults (by reading): comma or SELECT stops the LIMIT search (neither can stand between LIMIT and its OFFSET at depth 0 in valid SQL), search starting at the OFFSET token itself.

````text
SQLite
orig new {'EXACT': 1543, 'WRONG': 6, 'INVALID': 462, 'REFUSED': 42, 'RAW': 120, 'DMLERR': 3} | old {'EXACT': 1474, 'WRONG': 42, 'INVALID': 462, 'REFUSED': 56, 'RAW': 139, 'DMLERR': 3}
ext  new {'EXACT': 404, 'INVALID': 129, 'REFUSED': 26, 'RAW': 7, 'WRONG': 6} | old {'EXACT': 377, 'INVALID': 129, 'REFUSED': 27, 'RAW': 13, 'WRONG': 26}
transitions old->new {('WRONG', 'EXACT'): 56, ('REFUSED', 'EXACT'): 15, ('RAW', 'EXACT'): 25}
== old EXACT -> not 0
== new REFUSED, old not 0
MySQL 8.4.13
2748 2748
{'new': {'INVALID': 1230, 'EXACT': 837, 'RAW': 87, 'DMLERR': 4, 'WRONG': 3, 'REFUSED': 15}, 'old': {'INVALID': 1230, 'RAW': 165, 'EXACT': 671, 'REFUSED': 72, 'WRONG': 38}}
{'new': {'EXACT': 94, 'INVALID': 470, 'REFUSED': 3, 'WRONG': 2, 'RAW': 3}, 'old': {'REFUSED': 42, 'INVALID': 470, 'EXACT': 13, 'RAW': 38, 'WRONG': 9}}
trans {'RAW>EXACT': 109, 'REFUSED>EXACT': 94, 'WRONG>EXACT': 44, 'RAW>DMLERR': 4, 'REFUSED>WRONG': 2}
CHG 265 'SELECT id FROM t WHERE g % offset - 1 = 0' RAW > DMLERR INSERT INTO t VALUES (5,2,50,'5',3),(6,3,60,'2x',0): OperationalError: (1365, 'Division by 0')
CHG 266 'SELECT id FROM t WHERE g MOD offset - 1 = 0' RAW > DMLERR INSERT INTO t VALUES (5,2,50,'5',3),(6,3,60,'2x',0): OperationalError: (1365, 'Division by 0')
CHG 267 'SELECT id FROM t WHERE g MOD offset = 0' RAW > DMLERR INSERT INTO t VALUES (5,2,50,'5',3),(6,3,60,'2x',0): OperationalError: (1365, 'Division by 0')
CHG 271 'SELECT id FROM t WHERE g DIV offset - 1 < 0' RAW > DMLERR INSERT INTO t VALUES (5,2,50,'5',3),(6,3,60,'2x',0): OperationalError: (1365, 'Division by 0')
CHG 2550 'SELECT id, "g" offset, v FROM t' REFUSED > WRONG INSERT INTO t VALUES (5,2,50,'5',3),(6,3,60,'2x',0): v=(['id', 'offset', 'v'], [3, 253, 3], ["(('int', 1), ('str', 'g'), ('int', 10))", "(('int', 2), 
CHG 2622 'SELECT id, "limit", offset FROM (SELECT id, g AS "limit", offset FROM t) q WHERE "limit" > 0 AND offset - 1 > 0' REFUSED > WRONG initial: v=(['id', 'limit', 'offset'], [3, 253, 3], ["(('int', 2), ('str', '1'), ('int', 2))", "(('int', 4), ('str', '2'), ('int', 5))"]) live=(['id',
BAD 265 'SELECT id FROM t WHERE g % offset - 1 = 0' RAW > DMLERR INSERT INTO t VALUES (5,2,50,'5',3),(6,3,60,'2x',0): OperationalError: (1365, 'Division by 0')
BAD 266 'SELECT id FROM t WHERE g MOD offset - 1 = 0' RAW > DMLERR INSERT INTO t VALUES (5,2,50,'5',3),(6,3,60,'2x',0): OperationalError: (1365, 'Division by 0')
BAD 267 'SELECT id FROM t WHERE g MOD offset = 0' RAW > DMLERR INSERT INTO t VALUES (5,2,50,'5',3),(6,3,60,'2x',0): OperationalError: (1365, 'Division by 0')
BAD 271 'SELECT id FROM t WHERE g DIV offset - 1 < 0' RAW > DMLERR INSERT INTO t VALUES (5,2,50,'5',3),(6,3,60,'2x',0): OperationalError: (1365, 'Division by 0')
BAD 364 'SELECT id, SUM(v) OVER offset FROM t WINDOW offset AS (PARTITION BY g)' WRONG > WRONG 
BAD 439 "SELECT id, DATE_ADD('2020-01-01', INTERVAL offset DAY) AS e FROM t" WRONG > WRONG 
BAD 440 "SELECT id, DATE_ADD('2020-01-01', INTERVAL offset - 1 DAY) AS e FROM t" WRONG > WRONG 
BAD 2550 'SELECT id, "g" offset, v FROM t' REFUSED > WRONG INSERT INTO t VALUES (5,2,50,'5',3),(6,3,60,'2x',0): v=(['id', 'offset', 'v'], [3, 253, 3], ["(('int', 1), ('str', 'g'), ('int', 10))", "(('int', 2), ('str', 'g'), ('int', 20))", "(('int', 3), ('str',
BAD 2622 'SELECT id, "limit", offset FROM (SELECT id, g AS "limit", offset FROM t) q WHERE "limit" > 0 AND offset - 1 > 0' REFUSED > WRONG initial: v=(['id', 'limit', 'offset'], [3, 253, 3], ["(('int', 2), ('str', '1'), ('int', 2))", "(('int', 4), ('str', '2'), ('int', 5))"]) live=(['id', 'limit', 'offset'], [3, 253, 3], [])
MariaDB 11.8.9
2748 2748
{'new': {'EXACT': 875, 'RAW': 106, 'INVALID': 1174, 'WRONG': 5, 'REFUSED': 16}, 'old': {'REFUSED': 70, 'RAW': 171, 'WRONG': 43, 'EXACT': 718, 'INVALID': 1174}}
{'new': {'INVALID': 468, 'EXACT': 93, 'REFUSED': 4, 'WRONG': 2, 'RAW': 5}, 'old': {'INVALID': 468, 'REFUSED': 42, 'RAW': 40, 'WRONG': 9, 'EXACT': 13}}
trans {'REFUSED>EXACT': 90, 'RAW>EXACT': 100, 'WRONG>EXACT': 47, 'REFUSED>WRONG': 2}
CHG 2430 'SELECT id, "g" window, v FROM t' REFUSED > WRONG INSERT INTO t VALUES (5,2,50,'5',3),(6,3,60,'2x',0): v=(['id', 'window', 'v'], [3, 253, 3], ["(('int', 1), ('str', 'g'), ('int', 10))", "(('int', 2), 
CHG 2502 'SELECT id, "limit", window FROM (SELECT id, g AS "limit", window FROM t) q WHERE "limit" > 0 AND window - 1 > 0' REFUSED > WRONG initial: v=(['id', 'limit', 'window'], [3, 253, 3], ["(('int', 2), ('str', '1'), ('int', 2))", "(('int', 4), ('str', '2'), ('int', 5))"]) live=(['id',
BAD 141 'SELECT id, SUM(v) OVER window FROM t WINDOW window AS (PARTITION BY g)' WRONG > WRONG 
BAD 216 "SELECT id, DATE_ADD('2020-01-01', INTERVAL window DAY) AS e FROM t" WRONG > WRONG 
BAD 217 "SELECT id, DATE_ADD('2020-01-01', INTERVAL window - 1 DAY) AS e FROM t" WRONG > WRONG 
BAD 751 'SELECT id, g FROM t ORDER BY id OFFSET 1 ROWS' WRONG > WRONG 
BAD 752 'SELECT id, g FROM t WHERE g > 0 ORDER BY id OFFSET 1 ROWS' WRONG > WRONG 
BAD 2430 'SELECT id, "g" window, v FROM t' REFUSED > WRONG INSERT INTO t VALUES (5,2,50,'5',3),(6,3,60,'2x',0): v=(['id', 'window', 'v'], [3, 253, 3], ["(('int', 1), ('str', 'g'), ('int', 10))", "(('int', 2), ('str', 'g'), ('int', 20))", "(('int', 3), ('str',
BAD 2502 'SELECT id, "limit", window FROM (SELECT id, g AS "limit", window FROM t) q WHERE "limit" > 0 AND window - 1 > 0' REFUSED > WRONG initial: v=(['id', 'limit', 'window'], [3, 253, 3], ["(('int', 2), ('str', '1'), ('int', 2))", "(('int', 4), ('str', '2'), ('int', 5))"]) live=(['id', 'limit', 'window'], [3, 253, 3], [])
PostgreSQL 18
2748 2748
{'new': {'INVALID': 1038, 'EXACT': 1009, 'REFUSED': 27, 'RAW': 100, 'DMLERR': 2}, 'old': {'INVALID': 1038, 'RAW': 112, 'REFUSED': 30, 'EXACT': 982, 'WRONG': 12, 'DMLERR': 2}}
{'new': {'INVALID': 389, 'EXACT': 177, 'REFUSED': 3, 'RAW': 3}, 'old': {'INVALID': 389, 'REFUSED': 34, 'EXACT': 9, 'RAW': 89, 'WRONG': 51}}
trans {'RAW>EXACT': 98, 'REFUSED>EXACT': 34, 'WRONG>EXACT': 63}
BAD 1651 'SELECT rename.id FROM t rename WHERE rename.g > 1' DMLERR > DMLERR 
BAD 2015 'SELECT show.id FROM t show WHERE show.g > 1' DMLERR > DMLERR
Faults
base 0 2.8s ['Ran 10 tests in 2.226s', '', 'OK (skipped=2)']
depth-start-1 killed FAIL
range-from-index-2 killed FAIL
range-stops-at-1 killed FAIL
rparen-no-inc killed FAIL
rparen-inc-2 killed FAIL
lparen-no-stop killed FAIL
lparen-stop-at-1 killed FAIL
lparen-no-dec killed FAIL
semicolon-ignored killed FAIL
limit-any-depth killed FAIL
limit-depth-ge1 killed FAIL
limit-dot-ignored killed FAIL
limit-dot-inverted killed FAIL
limit-at0-false killed FAIL
limit-dot-next killed FAIL
comma-stops SURVIVED 
select-stops(equiv?) SURVIVED 
case-end-stops killed ERR
string-stops killed ERR
final-true killed FAIL
follows-limit-dropped killed FAIL
count-starts-dropped killed FAIL
and killed FAIL
index-1 killed FAIL
index+1 SURVIVED 
limit-only-adjacent killed FAIL
pg-alias-dropped killed FAIL
pg-dot-dropped killed FAIL
pg-comma-added SURVIVED 
pg-any-name killed FAIL
pg-index-ge0 killed FAIL
pg-branch-off killed FAIL
pg-false killed FAIL
pg-quote-missing killed FAIL
pg-backtick killed FAIL
pg-no-lower killed FAIL
pg-upper killed FAIL
lower-all killed FAIL
lower-inverted killed FAIL
mysql-only-lower killed FAIL
fetch-pg-dropped killed FAIL
sqlite-fetch-off killed FAIL
n 42 SURVIVORS ['comma-stops', 'select-stops(equiv?)', 'index+1', 'pg-comma-added']
````

## Scripts

ext.py

````python
import json,itertools
from corpus import corpus
KW=("window","offset","fetch")
seen={}
def add(k,s): seen[(k,s)]=1
# (1) LIMIT a OFFSET b operands
A=["2","'2'","0x2","-1","1+1","(2)","(SELECT 2)","(SELECT COUNT({k}) FROM u)","CASE WHEN 1 THEN 2 END","abs(2)","CAST('2' AS INTEGER)","ALL","NULL","- 1","2.0","2e0","2.","true","'2'::int","+2","(SELECT MAX({k}) FROM u WHERE {k} > 0)","cast(2 as signed)","2 * 1","min(2, 3)","2 & 3","coalesce(NULL, 2)","length('ab')"]
B=["1","'1'","0x1","-1","1-1","(1)","(SELECT 1)","(SELECT MIN({k}) FROM u)","CASE WHEN 1 THEN 1 END","CASE 1 WHEN 1 THEN 1 ELSE 0 END","abs(1)","CAST('1' AS INTEGER)","NULL","+ 1","1.0","1e0","true","NOT 0","~-2","'1'::int","x'31'","(SELECT {k} FROM u ORDER BY id LIMIT 1 OFFSET 0)","(SELECT {k} FROM u ORDER BY id LIMIT 1)","length('a')","coalesce(NULL, 1)","EXISTS (SELECT 1 FROM u WHERE {k} > 1)","random() * 0 + 1","1 COLLATE BINARY","1 ROWS","1 ROW","'a' = 'a'","1 IN (1)","iif(1, 1, 0)"]
for k in ("offset","window"):
    for a,b in [(a,"1") for a in A]+[("2",b) for b in B]+list(zip(A,B[3:]))+list(zip(A[5:],B)):
        add(k,f"SELECT id, {k} FROM t ORDER BY id LIMIT {a.format(k=k)} OFFSET {b.format(k=k)}")
for k in KW:
    for s in """SELECT id, {k} FROM t ORDER BY id LIMIT 1, 2
SELECT id, {k} FROM t WHERE {k} > 1 ORDER BY id LIMIT 0, 2
SELECT id, {k} FROM t ORDER BY id LIMIT (1), (2)
SELECT id FROM t WHERE g > 0 AND id IN (SELECT id FROM (SELECT id, {k} FROM t ORDER BY id LIMIT 3) q WHERE {k} > 1) AND {k} - 1 > 0
SELECT id, {k} FROM (SELECT id, {k} FROM t ORDER BY id LIMIT 3) q WHERE {k} - 1 > 0
SELECT id, {k} FROM (SELECT id, {k} FROM t ORDER BY id LIMIT 3 OFFSET 1) q WHERE {k} - 1 > 0 ORDER BY id LIMIT 1 OFFSET 0
SELECT id, {k} FROM (SELECT id, {k} FROM t ORDER BY id LIMIT 1, 3) q WHERE {k} > 1
SELECT q.x, {k} FROM (SELECT id x FROM t ORDER BY id LIMIT 3) q JOIN u {k} ON {k}.tid = q.x
SELECT q.x, q.{k} FROM (SELECT id x, {k} FROM t ORDER BY id LIMIT 3) q
SELECT id, (SELECT tid FROM u ORDER BY id LIMIT 1) {k}, v FROM t
SELECT id, (SELECT tid FROM u ORDER BY id LIMIT 1 OFFSET 1) {k}, v FROM t
SELECT id, (SELECT {k} FROM u ORDER BY id LIMIT 1) AS a, {k} FROM t
SELECT id, (SELECT {k} FROM u ORDER BY id LIMIT 1) + {k} AS a FROM t
SELECT id, (SELECT {k} FROM u ORDER BY id LIMIT 1) - {k} - 1 AS a FROM t ORDER BY id LIMIT 3
SELECT id FROM t WHERE (SELECT COUNT(*) FROM u LIMIT 1) > {k}
SELECT id FROM t WHERE (SELECT COUNT(*) FROM u LIMIT 1) > {k} AND {k} > 1
SELECT id FROM t WHERE EXISTS (SELECT 1 FROM u WHERE u.tid = t.id LIMIT 1) AND {k} > 1
WITH q AS (SELECT id, {k} FROM t ORDER BY id LIMIT 3) SELECT id, {k} FROM q WHERE {k} > 1
WITH q AS (SELECT id, {k} FROM t ORDER BY id LIMIT 3 OFFSET 1) SELECT id, {k} FROM q WHERE {k} - 1 > 0
WITH q AS (SELECT id, {k} FROM t ORDER BY id LIMIT 3), {k} AS (SELECT id, tid FROM u ORDER BY id LIMIT 2) SELECT q.id, {k}.tid FROM q JOIN {k} ON {k}.id = q.id
WITH q AS (SELECT id, {k} FROM t ORDER BY id LIMIT 3), {k} AS (SELECT id, tid FROM u) SELECT q.id, q.{k}, {k}.tid FROM q JOIN {k} ON {k}.id = q.id ORDER BY q.id LIMIT 2 OFFSET 1
WITH {k} AS (SELECT id, g FROM t ORDER BY id LIMIT 3 OFFSET 1) SELECT id FROM {k} WHERE g > 1
SELECT id, {k} FROM t UNION ALL SELECT id, {k} FROM u ORDER BY id LIMIT 3 OFFSET 1
(SELECT id, {k} FROM t ORDER BY id LIMIT 2) UNION ALL (SELECT id, {k} FROM u WHERE {k} > 1 ORDER BY id LIMIT 2)
(SELECT id, {k} FROM t ORDER BY id LIMIT 2 OFFSET 1) UNION ALL SELECT id, {k} FROM u WHERE {k} - 1 > 0
(SELECT id, g {k} FROM t ORDER BY id LIMIT 2) UNION SELECT id, tid {k} FROM u WHERE {k} > 1
SELECT id, {k} FROM (SELECT id, {k} FROM t ORDER BY id LIMIT 2) a UNION ALL SELECT id, {k} FROM (SELECT id, {k} FROM u ORDER BY id LIMIT 2) b WHERE {k} > 1
SELECT * FROM (SELECT id, {k} FROM t ORDER BY id LIMIT 2) UNION ALL SELECT * FROM (SELECT id, {k} FROM u WHERE {k} > 1 ORDER BY id LIMIT 2)
SELECT id FROM t WHERE {k} IN (SELECT tid FROM u) OR {k} = 1
SELECT id, COUNT(*) OVER (ORDER BY {k}, id ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) {k} FROM t
SELECT id, SUM({k}) OVER (PARTITION BY {k} ORDER BY id) AS a, {k} FROM t
SELECT id, LAG({k}, 1) OVER (ORDER BY id) AS a FROM t
SELECT id, LAG({k}) OVER (PARTITION BY g ORDER BY id) {k}, v FROM t
SELECT id, NTH_VALUE({k}, 2) OVER w AS a FROM t WINDOW w AS (ORDER BY id) ORDER BY id LIMIT 3 OFFSET 1
SELECT id, SUM(v) OVER w AS a FROM t WHERE {k} > 1 WINDOW w AS (PARTITION BY {k} ORDER BY id) ORDER BY id LIMIT 2
SELECT id, SUM(v) OVER w AS a FROM (SELECT id, v, {k} FROM t ORDER BY id LIMIT 4) q WINDOW w AS (PARTITION BY {k})
SELECT id, (g){k}, v FROM t
SELECT id, (g)/*c*/{k}, v FROM t
SELECT id, 'x'{k}, v FROM t
SELECT id, 'x' /*c*/ {k} /*d*/, v FROM t
SELECT id, g --c
{k}, v FROM t
SELECT id, g
{k}
, v FROM t
SELECT id, g	{k}	, v FROM t
SELECT id, "g" {k}, v FROM t
SELECT id, `g` {k}, v FROM t
SELECT id, g AS{k2}, v FROM t
SELECT id, g AS /*c*/ {k}, v FROM t
SELECT id, g as {K}, v FROM t
SELECT id, g AS {U}, v FROM t
SELECT id, g AS "{K}", v FROM t
SELECT id, g AS "{k}", v FROM t
SELECT id, t.{K} FROM t
SELECT id, t.{U} FROM t WHERE t.{U} - 1 > 0
SELECT id, t . {k} FROM t
SELECT id, t./*c*/{k} FROM t
SELECT id, "t".{k} FROM t
SELECT id, t."{k}" FROM t WHERE t."{k}" > 1
SELECT id, (t).{k} FROM t
SELECT id, t.{k} AS {k} FROM t
SELECT id, t.{k} AS {k} FROM t WHERE t.{k} IN (1, 2) ORDER BY t.{k}, id
SELECT id, t.{k} AS {k} FROM t ORDER BY id LIMIT 2 OFFSET 1
SELECT id, t.{k} AS {k} FROM t ORDER BY t.{k} LIMIT 2
SELECT id, t.{k} AS {k} FROM t ORDER BY id OFFSET 1
SELECT id, t.{k} AS {k} FROM t ORDER BY id OFFSET 1 ROWS FETCH FIRST 2 ROWS ONLY
SELECT id, t.{k} AS {k} FROM t ORDER BY id FETCH FIRST 2 ROWS ONLY OFFSET 1
SELECT id, t.{k} AS {k} FROM t ORDER BY id FETCH FIRST ROW ONLY OFFSET 1 ROW
SELECT id, t.{k} AS {k} FROM t ORDER BY id OFFSET 1 LIMIT 2
SELECT id, t.{k} AS {k} FROM t ORDER BY id OFFSET (SELECT MIN(u.{k}) FROM u) LIMIT 2
SELECT id, t.{k} AS {k} FROM t ORDER BY id OFFSET 1 + 1
SELECT id, t.{k} AS {k} FROM t ORDER BY id OFFSET abs(1)
SELECT id, t.{k} AS {k} FROM t ORDER BY id OFFSET '1' ROWS
SELECT id, t.{k} AS {k} FROM t ORDER BY id OFFSET - 0
SELECT t.{k} AS {k}, COUNT(*) AS n FROM t GROUP BY t.{k}
SELECT t.{k} AS {k}, COUNT(*) AS n FROM t GROUP BY 1
SELECT t.{k} AS {k}, SUM(v) AS n FROM t GROUP BY t.{k} HAVING SUM(t.{k}) > 1
SELECT g AS {k}, COUNT(*) AS n FROM t GROUP BY g
SELECT g AS {k}, SUM(v) AS n, MAX(t.{k}) AS m FROM t GROUP BY g
SELECT COUNT(*) AS {k}, g FROM t GROUP BY g
SELECT COUNT(*) AS {K}, g FROM t GROUP BY g
SELECT id, SUM(t.{k}) OVER (PARTITION BY g ORDER BY id) AS {k} FROM t
SELECT id, SUM(t.{k}) OVER w AS {k} FROM t WINDOW w AS (PARTITION BY t.{k} ORDER BY id)
SELECT id, SUM(v) OVER w AS {k} FROM t WINDOW w AS (PARTITION BY t.{k}) ORDER BY id LIMIT 2 OFFSET 1
SELECT t.id, u.{k} AS {k} FROM t JOIN u ON u.{k} = t.{k}
SELECT t.id, u.{k} AS {k} FROM t LEFT JOIN u ON u.tid = t.id AND u.{k} > 1
SELECT q.{k} FROM (SELECT g AS {k} FROM t) q
SELECT q.{k} FROM (SELECT g AS {k} FROM t) AS q WHERE q.{k} > 1
SELECT q."{k}" FROM (SELECT g AS {k} FROM t) AS q WHERE q."{k}" > 1
WITH q AS (SELECT id, g AS {k} FROM t) SELECT q.id, q.{k} FROM q WHERE q.{k} > 1
WITH q AS (SELECT id, g AS {K} FROM t) SELECT q.id, q.{U} AS x FROM q WHERE q.{k} > 1
WITH q AS (SELECT g AS {k}, COUNT(*) AS n FROM t GROUP BY g) SELECT q.{k} AS {k}, q.n FROM q
SELECT g AS {k} FROM t UNION SELECT tid AS {k} FROM u
SELECT id, t.{k} AS {k} FROM t UNION ALL SELECT id, u.{k} AS {k} FROM u
SELECT id, CASE WHEN t.{k} > 1 THEN t.{k} END AS {k} FROM t
SELECT id, t.{k}::text AS {k} FROM t
SELECT id, CAST(t.{k} AS bigint) AS {k} FROM t
SELECT id, EXTRACT(year FROM DATE '2020-01-01') AS {k} FROM t
SELECT id, t.{k} IS NULL AS {k} FROM t
SELECT id, COALESCE(t.{k}, 0) AS {k} FROM t
SELECT id, g AS a, v AS {k}, t.{k} AS b FROM t
SELECT id, g AS {k}, '{k}' AS x FROM t WHERE s <> 'AS {k}'
SELECT id, g AS {k} FROM t WHERE t.{k} BETWEEN 1 AND 3 AND t.{k} <> ALL (SELECT u.{k} FROM u WHERE u.{k} > 3)
SELECT id, ROW(t.{k}, g)::text AS {k} FROM t
SELECT id, XMLELEMENT(NAME {k}, g)::text AS a FROM t
SELECT id, SUBSTRING(s FROM 1 FOR 1) AS {k} FROM t
SELECT DISTINCT t.{k} AS {k} FROM t
SELECT DISTINCT ON (g) g, t.{k} AS {k} FROM t ORDER BY g, id
SELECT id, public.t.{k} FROM public.t
SELECT DISTINCT {k} FROM t ORDER BY {k} LIMIT 2 OFFSET 1
SELECT {k} FROM t GROUP BY {k} ORDER BY {k} LIMIT 2 OFFSET 1
SELECT g, GROUP_CONCAT({k} ORDER BY id LIMIT 2) AS a FROM t GROUP BY g
SELECT g, GROUP_CONCAT({k} ORDER BY id LIMIT 1 OFFSET 1) AS a FROM t GROUP BY g
SELECT g, GROUP_CONCAT({k} ORDER BY id SEPARATOR '-' LIMIT 1, 1) AS a, MAX({k}) {k} FROM t GROUP BY g
SELECT id, `limit` FROM (SELECT id, g AS `limit`, {k} FROM t) q WHERE `limit` > 0 AND {k} - 1 > 0
SELECT id, q.limit, {k} FROM (SELECT id, g AS `limit`, {k} FROM t) q WHERE q.limit > 0 AND {k} - 1 > 0
SELECT id, q.limit {k} FROM (SELECT id, g AS `limit` FROM t) q
SELECT id, q.limit - q.{k} - 1 AS x FROM (SELECT id, g AS "limit", {k} FROM t) q
SELECT id, "limit", {k} FROM (SELECT id, g AS "limit", {k} FROM t) q WHERE "limit" > 0 AND {k} - 1 > 0
SELECT id, 'limit' AS x, {k} - 1 AS y FROM t WHERE s <> ' limit ' AND {k} - 1 > 0
SELECT id /* limit 1 */, {k} - 1 AS y FROM t WHERE {k} - 1 > 0
SELECT id, {k} - 1 AS y FROM t -- limit 1
WHERE {k} - 1 > 0
SELECT id FROM t WHERE {k} - 1 > 0 ORDER BY {k} - 1, id LIMIT 2 OFFSET -1
SELECT id FROM t WHERE {k} - 1 > 0 ORDER BY {k} - 1, id LIMIT 2 OFFSET 0""".split("\nSELECT")[0:]:
        pass
    src=open(__file__).read()
lines=[]
body=open(__file__).read().split('for s in """')[1].split('""".split')[0].split("\n")
for l in body:
    if l.startswith(("SELECT","WITH","(SELECT")): lines.append(l)
    else: lines[-1]+="\n"+l
def fmt(l,k): return l.replace("{k2}"," "+k).replace("{K}",k.title()).replace("{U}",k.upper()).replace("{k}",k)
for k in KW:
    for l in lines: add(k,fmt(l,k))
base=set(map(tuple,corpus()))
ext=[list(x) for x in seen if x not in base]
json.dump(ext,open("ext.json","w")); json.dump([list(x) for x in base] and corpus()+ext,open("all.json","w"))
# PG: same shapes with keyword positions made legal: AS alias and qualified
print(len(ext),len(corpus())+len(ext))
````

ord.py

````python
import sys,json,warnings,logging,hashlib
warnings.simplefilter("ignore"); logging.disable(50)
from matview.engines import Dialect as D
import matview.manager as mm
fn=[getattr(mm,n) for n in("generate_materialized_view","compile_view","make_plan") if hasattr(mm,n)][0]
sch={"t":{"id":"INTEGER PRIMARY KEY","g":"INTEGER","v":"INTEGER","s":"VARCHAR(20)","d":"DECIMAL(10,2)"},"u":{"id":"INTEGER PRIMARY KEY","tid":"INTEGER","w":"INTEGER"}}
DDL={"t":"CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER NOT NULL, v INTEGER, s VARCHAR(20), d DECIMAL(10,2));","u":"CREATE TABLE u (id INTEGER PRIMARY KEY, tid INTEGER, w INTEGER);"}
src=["t","t WHERE v > 1","t WHERE g IN (1, 2) AND s <> 'offset 5'","(SELECT id, g, v, s, d FROM t WHERE v < 100) q","(SELECT id, g, v, s, d FROM t ORDER BY id LIMIT 5 OFFSET 2) q"]
sel=["SELECT id, g, v FROM {f}","SELECT g, COUNT(*) AS n, MAX(v) AS m FROM {f} GROUP BY g","SELECT DISTINCT g, s FROM {f}","SELECT g, SUM(v) AS n FROM {f} GROUP BY g HAVING SUM(v) > 2","SELECT s, MIN(d) AS a, COUNT(DISTINCT v) AS b FROM {f} GROUP BY s",
"SELECT id, ROW_NUMBER() OVER (PARTITION BY g ORDER BY id) AS r FROM {f}","SELECT id, RANK() OVER w AS r, SUM(v) OVER w AS x FROM {f} WINDOW w AS (PARTITION BY g ORDER BY id)",
"SELECT id, LAG(v) OVER (w ORDER BY id) AS r FROM {f} WINDOW w AS (PARTITION BY g)","SELECT id, SUM(v) OVER w AS r FROM {f} WINDOW w AS (PARTITION BY g ORDER BY id ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) ORDER BY id LIMIT 4 OFFSET 1",
"SELECT id, v FROM {f} ORDER BY id LIMIT 3","SELECT id, v FROM {f} ORDER BY v DESC, id LIMIT 3 OFFSET 2","SELECT id, v FROM {f} ORDER BY id LIMIT 2, 3","SELECT id, v FROM {f} ORDER BY id LIMIT 3 OFFSET (1)","SELECT id, v FROM {f} ORDER BY id LIMIT 1 + 2 OFFSET 2 - 1",
"SELECT id, v FROM {f} ORDER BY id OFFSET 2","SELECT id, v FROM {f} ORDER BY id OFFSET 2 ROWS","SELECT id, v FROM {f} ORDER BY id OFFSET 1 ROW FETCH NEXT 2 ROWS ONLY","SELECT id, v FROM {f} ORDER BY id FETCH FIRST 2 ROWS ONLY","SELECT id, v FROM {f} ORDER BY id FETCH FIRST ROW ONLY","SELECT id, v FROM {f} ORDER BY v FETCH FIRST 2 ROWS WITH TIES","SELECT id, v FROM {f} ORDER BY id OFFSET 1 LIMIT 2",
"SELECT g, COUNT(*) AS n FROM {f} GROUP BY g ORDER BY g LIMIT 2 OFFSET 1","SELECT id, CASE WHEN v > 1 THEN 'window' ELSE 'fetch' END AS c FROM {f}","SELECT id /* offset 1 */, v -- window w as (\n FROM {f}","SELECT g, AVG(d) AS a FROM {f} GROUP BY g",
"WITH q1 AS (SELECT id, g FROM {f}) SELECT g, COUNT(*) AS n FROM q1 GROUP BY g","WITH q1 AS (SELECT id, g FROM {f} ORDER BY id LIMIT 3 OFFSET 1) SELECT id, g FROM q1 WHERE g > 1","SELECT id FROM {f} UNION ALL SELECT id FROM u","SELECT id FROM {f} UNION SELECT tid FROM u ORDER BY 1 LIMIT 3 OFFSET 1","SELECT id FROM {f} EXCEPT SELECT tid FROM u"]
more=["SELECT t.id, u.w FROM t JOIN u ON u.tid = t.id","SELECT t.id, u.w FROM t LEFT JOIN u ON u.tid = t.id WHERE t.g > 1","SELECT t.g, SUM(u.w) AS x FROM t JOIN u ON u.tid = t.id GROUP BY t.g","SELECT t.id, SUM(u.w) OVER w AS x FROM t JOIN u ON u.tid = t.id WINDOW w AS (PARTITION BY t.g)","SELECT id FROM t WHERE EXISTS (SELECT 1 FROM u WHERE u.tid = t.id LIMIT 1 OFFSET 0)","SELECT id FROM t WHERE id IN (SELECT tid FROM u)","SELECT id, (SELECT w FROM u ORDER BY id LIMIT 1 OFFSET 1) AS x FROM t","SELECT t.id, q.n FROM t JOIN (SELECT tid, COUNT(*) AS n FROM u GROUP BY tid) q ON q.tid = t.id ORDER BY t.id LIMIT 5 OFFSET 1"]
V=[s.format(f=f) for f in src for s in sel]+more
out={}
for d in (D.SQLITE,D.POSTGRES,D.MYSQL):
    for v in V:
        try: p=fn("\n".join(DDL.values()),"CREATE VIEW mv AS "+v,dialect=d,ignore_limitations=True); r="OK "+hashlib.sha256(repr(p).encode()).hexdigest()+str(len(repr(p)))
        except Exception as e: r=f"ERR {type(e).__name__} {e}"
        out[d.name+"|"+v]=r
json.dump(out,open(sys.argv[1],"w")); print(len(out),sum(r.startswith("OK") for r in out.values()))
from collections import Counter
print([ (k[:110],n) for k,n in Counter(r[:110] for r in out.values() if r[0]=="E").most_common(6)])
````

faults.py

````python
import subprocess,sys,time
F="fault/matview/sql_frontend.py"; S=open(F).read()
LS="return at == 0 or tokens[at - 1].token_type != SQLGlotTokenType.DOT"
faults=[
("depth-start-1","    depth = 0\n    for at in range(index - 1, -1, -1):","    depth = 1\n    for at in range(index - 1, -1, -1):"),
("range-from-index-2","    for at in range(index - 1, -1, -1):","    for at in range(index - 2, -1, -1):"),
("range-stops-at-1","    for at in range(index - 1, -1, -1):","    for at in range(index - 1, 0, -1):"),
("rparen-no-inc","            depth += 1\n        elif token_type == SQLGlotTokenType.L_PAREN:\n            if depth == 0:","            depth += 0\n        elif token_type == SQLGlotTokenType.L_PAREN:\n            if depth == 0:"),
("rparen-inc-2","            depth += 1\n        elif token_type == SQLGlotTokenType.L_PAREN:\n            if depth == 0:","            depth += 2\n        elif token_type == SQLGlotTokenType.L_PAREN:\n            if depth == 0:"),
("lparen-no-stop","            if depth == 0:\n                return False\n            depth -= 1\n        elif depth == 0 and token_type == SQLGlotTokenType.SEMI","            if depth == 0:\n                continue\n            depth -= 1\n        elif depth == 0 and token_type == SQLGlotTokenType.SEMI"),
("lparen-stop-at-1","            if depth == 0:\n                return False\n            depth -= 1\n        elif depth == 0 and token_type == SQLGlotTokenType.SEMI","            if depth <= 1:\n                return False\n            depth -= 1\n        elif depth == 0 and token_type == SQLGlotTokenType.SEMI"),
("lparen-no-dec","                return False\n            depth -= 1\n        elif depth == 0 and token_type == SQLGlotTokenType.SEMI","                return False\n        elif depth == 0 and token_type == SQLGlotTokenType.SEMI"),
("semicolon-ignored","        elif depth == 0 and token_type == SQLGlotTokenType.SEMICOLON:\n            return False\n        elif depth == 0 and token_type == SQLGlotTokenType.LIMIT","        elif depth == 0 and token_type == SQLGlotTokenType.LIMIT"),
("limit-any-depth","elif depth == 0 and token_type == SQLGlotTokenType.LIMIT:","elif token_type == SQLGlotTokenType.LIMIT:"),
("limit-depth-ge1","elif depth == 0 and token_type == SQLGlotTokenType.LIMIT:","elif depth <= 1 and token_type == SQLGlotTokenType.LIMIT:"),
("limit-dot-ignored",LS,"return True"),
("limit-dot-inverted",LS,"return at == 0 or tokens[at - 1].token_type == SQLGlotTokenType.DOT"),
("limit-at0-false",LS,"return at > 0 and tokens[at - 1].token_type != SQLGlotTokenType.DOT"),
("limit-dot-next",LS,"return at == 0 or tokens[at + 1].token_type != SQLGlotTokenType.DOT"),
("comma-stops","        elif depth == 0 and token_type == SQLGlotTokenType.SEMICOLON:\n","        elif depth == 0 and token_type in (SQLGlotTokenType.SEMICOLON, SQLGlotTokenType.COMMA):\n"),
("select-stops(equiv?)","        elif depth == 0 and token_type == SQLGlotTokenType.SEMICOLON:\n","        elif depth == 0 and token_type in (SQLGlotTokenType.SEMICOLON, SQLGlotTokenType.SELECT):\n"),
("case-end-stops","        elif depth == 0 and token_type == SQLGlotTokenType.SEMICOLON:\n","        elif depth == 0 and token_type in (SQLGlotTokenType.SEMICOLON, SQLGlotTokenType.END):\n"),
("string-stops","        elif depth == 0 and token_type == SQLGlotTokenType.SEMICOLON:\n","        elif depth == 0 and token_type in (SQLGlotTokenType.SEMICOLON, SQLGlotTokenType.STRING):\n"),
("final-true","            return at == 0 or tokens[at - 1].token_type != SQLGlotTokenType.DOT\n    return False","            return at == 0 or tokens[at - 1].token_type != SQLGlotTokenType.DOT\n    return True"),
("follows-limit-dropped","return after[0] in _CLAUSE_COUNT_STARTS or _follows_limit(tokens, index)","return after[0] in _CLAUSE_COUNT_STARTS"),
("count-starts-dropped","return after[0] in _CLAUSE_COUNT_STARTS or _follows_limit(tokens, index)","return _follows_limit(tokens, index)"),
("and","return after[0] in _CLAUSE_COUNT_STARTS or _follows_limit(tokens, index)","return after[0] in _CLAUSE_COUNT_STARTS and _follows_limit(tokens, index)"),
("index-1","or _follows_limit(tokens, index)","or _follows_limit(tokens, index - 1)"),
("index+1","or _follows_limit(tokens, index)","or _follows_limit(tokens, index + 1)"),
("limit-only-adjacent","or _follows_limit(tokens, index)","or (index > 1 and tokens[index - 2].token_type == SQLGlotTokenType.LIMIT)"),
("pg-alias-dropped","in (SQLGlotTokenType.ALIAS, SQLGlotTokenType.DOT)","in (SQLGlotTokenType.DOT,)"),
("pg-dot-dropped","in (SQLGlotTokenType.ALIAS, SQLGlotTokenType.DOT)","in (SQLGlotTokenType.ALIAS,)"),
("pg-comma-added","in (SQLGlotTokenType.ALIAS, SQLGlotTokenType.DOT)","in (SQLGlotTokenType.ALIAS, SQLGlotTokenType.DOT, SQLGlotTokenType.R_PAREN)"),
("pg-any-name","in (SQLGlotTokenType.ALIAS, SQLGlotTokenType.DOT)","not in (SQLGlotTokenType.R_PAREN,)"),
("pg-index-ge0","return index > 0 and tokens[index - 1].token_type in","return tokens[index - 1].token_type in"),
("pg-branch-off","if dialect == Dialect.POSTGRES:\n        return index","if False:\n        return index"),
("pg-false","    if dialect == Dialect.POSTGRES:\n        return index > 0 and tokens[index - 1].token_type in (SQLGlotTokenType.ALIAS, SQLGlotTokenType.DOT)","    if dialect == Dialect.POSTGRES:\n        return False"),
("pg-quote-missing",', Dialect.POSTGRES: \'"\'}',"}"),
("pg-backtick",'Dialect.POSTGRES: \'"\'}','Dialect.POSTGRES: "`"}'),
("pg-no-lower","name = text.lower() if dialect == Dialect.POSTGRES else text","name = text"),
("pg-upper","name = text.lower() if dialect == Dialect.POSTGRES else text","name = text.upper() if dialect == Dialect.POSTGRES else text"),
("lower-all","name = text.lower() if dialect == Dialect.POSTGRES else text","name = text.lower()"),
("lower-inverted","name = text.lower() if dialect == Dialect.POSTGRES else text","name = text.lower() if dialect != Dialect.POSTGRES else text"),
("mysql-only-lower","name = text.lower() if dialect == Dialect.POSTGRES else text","name = text.lower() if dialect != Dialect.SQLITE else text"),
("fetch-pg-dropped","if tokens[index].token_type not in _CLAUSE_OR_NAME_KEYWORDS:","if tokens[index].token_type not in _CLAUSE_OR_NAME_KEYWORDS or (dialect == Dialect.POSTGRES and tokens[index].token_type == SQLGlotTokenType.FETCH):"),
("sqlite-fetch-off","if tokens[index].token_type == SQLGlotTokenType.FETCH and dialect == Dialect.SQLITE:","if False:"),
]
PY="/home/cafxx/matview/.venv/bin/python"
def run():
    t=time.time(); p=subprocess.run(["nice","-n","15",PY,"-m","unittest","-f","test_binding.WindowKeywordClauseTests","test_sqlite_name_resolution.KeywordColumnTests"],cwd="fault",capture_output=True,text=True); return p.returncode,time.time()-t,p.stderr
rc,t,e=run(); print("base",rc,f"{t:.1f}s",e.strip().split("\n")[-3:])
surv=[]
for n,a,b in faults:
    if S.count(a)!=1: print("ANCHOR",n,S.count(a)); continue
    open(F,"w").write(S.replace(a,b)); rc,t,e=run()
    kind="ERR" if "ERROR:" in e else "FAIL"
    if rc==0: surv.append(n)
    print(n,"killed" if rc else "SURVIVED",kind if rc else "")
open(F,"w").write(S); print("n",len(faults),"SURVIVORS",surv)
````

ddl.py

````python
import warnings,logging; warnings.simplefilter("ignore"); logging.disable(50)
from matview.manager import generate_materialized_view as g
T="CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, {k} INTEGER{x});"
C=[]
for k in("offset","window","fetch"):
  for d in("sqlite","mysql","postgres"):
    q={"sqlite":'"%s"',"mysql":"`%s`","postgres":'"%s"'}[d]%k
    for n,s,v in [("key",f"CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, {q} INTEGER, KEY {k} ({k}));","CREATE VIEW mv AS SELECT id, g FROM t"),
     ("check",f"CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, {k} INTEGER CHECK ({k} - 1 > 0), UNIQUE ({k}));",f"CREATE VIEW mv AS SELECT id, t.{k} FROM t"),
     ("tname",f"CREATE TABLE {k} (id INTEGER PRIMARY KEY, g INTEGER);",f"CREATE VIEW mv AS SELECT id, g FROM {k}"),
     ("qtname",f"CREATE TABLE public.{k} (id INTEGER PRIMARY KEY, g INTEGER);",f"CREATE VIEW mv AS SELECT id, g FROM public.{k}"),
     ("qtnamecols",f"CREATE TABLE public.{k} (id INTEGER PRIMARY KEY, g INTEGER);",f"CREATE VIEW mv AS SELECT {k}.id FROM public.{k}"),
     ("vname",T.format(k=q,x=""),f"CREATE VIEW {k} AS SELECT id, g FROM t"),
     ("vnamecols",T.format(k=q,x=""),f"CREATE VIEW {k} (a, b) AS SELECT id, g FROM t"),
     ("vcols",T.format(k=q,x=""),f"CREATE VIEW mv (a, {k}) AS SELECT id, g FROM t"),
     ("qvname",T.format(k=q,x=""),f"CREATE VIEW public.{k} AS SELECT id, g FROM t"),
     ("two",T.format(k=q,x=""),f"CREATE VIEW a1 AS SELECT id FROM t ORDER BY id LIMIT 2; CREATE VIEW a2 AS SELECT id, t.{k} - 1 AS x FROM t"),
     ("gen",f"CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, {q} INTEGER GENERATED ALWAYS AS (g + 1) STORED);",f"CREATE VIEW mv AS SELECT id, t.{k} FROM t")]:
        try: p=g(s,v,dialect=d,ignore_limitations=True); r="ok"
        except Exception as e: r=type(e).__name__+" "+str(e)[:70].replace("\n"," ")
        print(f"{k}/{d}/{n}: {r}")
````

## Report (verbatim)

````text
VERDICT: FIX-THEN-MERGE, tests and docs only. I found no production defect in the delta (5 commits, not 6); both of my earlier findings are fixed.
(a) 2,176 original + 572 new adversarial views, 7 DML steps, both trees. No view goes exact -> wrong or exact -> refused on any engine. Wrong on master -> exact: SQLite 56, MySQL 8.4 44, MariaDB 11.8 47, PG 18 63. The SQLite OFFSET over-refusal is gone. On MySQL and MariaDB, 2 views each go refused -> wrong: `SELECT id, "g" offset, v FROM t` and one with `"limit"` (`window` on MariaDB). That is the double-quoted-string P0 already in TODO.md line 139; on MySQL an ordinary alias `zz` is wrong the same way on master.
(b) 474 ordinary plans (432 compile): 0 differences. Keyword names in DDL and view names: 99 cases, only improvements.
(c) 42 own faults: 38 killed, 3 equivalent (by reading), 1 real survivor. FIX 1: add `)` to the PG name positions (`ALIAS, DOT`) and the keyword tests stay green (so do 393 wider offline tests), yet PG `SELECT id, ROW_NUMBER() OVER w AS r FROM t WHERE g IN (1, 2) WINDOW w AS (ORDER BY id)` is then refused. Add that view as a PG clause case. Mutants: 579 vs 540, 0 lost, 4 re-anchored; 43/43 keyword mutants killed (33 s).
(d) FIX 2, TODO H22-09 is wrong for PG 18: it does reproduce, on master too, once the WHERE uses the alias. `SELECT rename.id FROM t AS rename WHERE rename.g > 1` (also `show`) registers, then INSERT into t fails "missing FROM-clause entry for table". Replace "not reproduced"/UNVERIFIED. FIX 3, stale text: TODO-DONE says 37 native views and 466 name shapes, the code has 42 and 501; one test docstring still says every PG text stays as written.
Optional: `_follows_limit` rescans per OFFSET token, so it is quadratic: 1,000 uses of `offset` 0.16 s, 16,000 uses 41 s (master 0.16 s). No regex added; ruff, pyright (sql_frontend.py) clean; offline test_binding + name-resolution + no-regex 5.4 s vs 4.0 s on master.
(e) Stash list: exactly the one expected entry. Not run: author's native test classes, full suite, CI, other engine versions. Journal: ~/.cache/matview-work/review-p500b-2026-12-22.md. Containers, worktrees and scratch deleted.
````

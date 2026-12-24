# Independent adversarial review of origin/fix/p500 (3a48b1f3, on master 4df13216), 2026-12-22

Reviewer: Opus 5.6 subagent of the lead session (https://claude.ai/code/session_013hkWpA66GGXMMCT1ncuQv6). Input: author journal `docs/provenance/journal/2026-12-22-pr500-window-offset.md`, earlier review `~/.cache/matview-work/review-pr499-500-2026-12-22.md`.

## Brief (verbatim)

````text
Independent adversarial review of origin/fix/p500 (head 3a48b1f3; on master 4df13216): a rework of open PR #500 (WINDOW/OFFSET/FETCH keyword-named columns misread as trailing clauses; wrong rows e.g. `SELECT id FROM t WHERE window > 1` returns every row on MariaDB 11.8, `offset` on MySQL 8.4, SQLite loses column `v` in `SELECT id, g window, v FROM t`). Read /home/cafxx/matview/AGENTS.md first (read-only; NEVER edit/commit/checkout or `git stash` in /home/cafxx/matview; `git fetch origin && git worktree add --detach ~/.cache/matview-work/wt-rv-p500 origin/fix/p500` and one at origin/master; read-only python /home/cafxx/matview/.venv/bin/python). Read the author's journal docs/provenance/journal/2026-12-22-pr500-window-offset.md on the branch (its claims are UNVERIFIED) and the earlier review ~/.cache/matview-work/review-pr499-500-2026-12-22.md (its prototype and findings). CLAIMS: `_starts_trailing_clause` decides by what FOLLOWS the keyword (`WINDOW name AS (`; `OFFSET` + number/`(`/parameter/function call or sign after a LIMIT count; `FETCH FIRST|NEXT` + count/ROW/ROWS); `_strip_sql_comments` quotes keyword names on MySQL/MariaDB (backticks) as on SQLite; token based, no regexes; 42 faults injected, 42 killed; 38 new curated mutants, 0 master mutants lost; differential 640 plans x 4 dialects 0 differences; native tests 31 views per engine on MariaDB 11.8.9 (`window`) and MySQL 8.4.13 (`offset`), 16 SQLite shapes. YOUR JOB: (a) independently build a fresh adversarial corpus of keyword-named columns/aliases/tables/CTE names crossed with every clause position (SELECT list, WHERE, GROUP BY, HAVING, ORDER BY, LIMIT/OFFSET operands, WINDOW clauses and OVER (named windows, frames), FETCH FIRST (PG/Oracle-style), JOIN ... ON/USING, subqueries, CTEs, set operations, comments (`/* */`, `--`, `#` on MySQL), string literals containing keywords, quoted identifiers, case variants, unicode, whitespace/newline/tab separation (`OFFSET\n5`), `LIMIT 5 OFFSET 2`, `LIMIT 2, 5`) for all words of the clause family and the engine keyword lists; register + DML + compare to the live view natively (MySQL 8.4, MariaDB 11.8, PG 18, SQLite; containers prefix `rvp500-`, `--memory 2000m`, ONE at a time, `docker rm -fv`); (b) real views that use window functions (`ROW_NUMBER() OVER w ... WINDOW w AS (...)`) and OFFSET/FETCH legitimately must still behave exactly as on master (differential on >= 300 ordinary plans incl. those; classify any difference); (c) over-refusal vs master; (d) inject >= 20 own faults in the changed code: each non-equivalent fault must fail a test; mutation_testing.py: no master mutant lost (script it); runtime added; (e) docs/TODO/TODO-DONE accuracy (H22-02 closure text; H22-07 still open); no-regex guard intact; (f) `git stash list` in /home/cafxx/matview must show exactly the one `WIP on fix/pg-search-path-pinning` entry. Verdict MERGE / FIX-THEN-MERGE / SEND-BACK with each NEW defect as a minimal deterministic repro. Provenance: journal (brief verbatim, key probes, verbatim report) to ~/.cache/matview-work/review-p500-2026-12-22.md. HARD RULES: shared host `nice -n 15`, <=2 heavy processes (check `uptime`: B13/B12b/p499 agents also run); never delete/overwrite shared scratchpad files you did not create; context-mode (redirect long output, print tails/verdicts); delete worktrees/containers/scratch when done. REPORT <=10 lines.
````

## Key probes

- Corpus: 223 shapes x {window, offset, fetch} + 168 clause views + 13 shapes x other keywords; tables t(id,g,v,s,<kw>), u(id,tid,<kw>); oracle = `CREATE VIEW live_v AS <same select>`, compared on names, driver type codes and row multiset. Totals (new | old):
  - SQLite 3.46.1: EXACT 1324 | 1293, REFUSED 264 | 252, RAW 120 | 135, WRONG 3 | 31, DMLERR 3 | 3, INVALID 462.
  - MySQL 8.4 (two runs, first stopped by my timeout at 1500 views): transitions RAW->EXACT 74, REFUSED->EXACT 57, WRONG->EXACT 35, RAW->DMLERR 4 (division by 0 in my data; an ordinary column `zz` does the same on both trees).
  - MariaDB 11.8.9: EXACT 879 | 722, REFUSED 16 | 70, RAW 107 | 172, WRONG 7 | 45, INVALID 1174.
  - PostgreSQL 18.7: no transitions.
- Residual WRONG on MySQL/MariaDB, same on master: unaliased window function label, DATE_ADD type code 253 vs 254 (both also with column `zz`); MariaDB `OFFSET 1 ROWS` without LIMIT: MariaDB's stored view drops the OFFSET, matview equals the direct SELECT. SQLite: label case of `Window` (also `G`).
- Also raw on both trees: `WITH offset(a) AS (..)` (SQLite, MySQL); `SELECT SQL_NO_CACHE <col>` (also ordinary columns).
- SQLite DDL with unquoted keyword column/table names: identical results on both trees (170 exact lines each).
- First run of the ordinary-plan differential had swapped arguments (all errors) and MySQL then lacked accept_limitations; the reported numbers are from the corrected run.
- Surviving faults: win-alias-first (`ALIAS in after`, judged equivalent by reading), win-prev-guard (`)` before WINDOW = clause), SELECT / COMMA / GROUP_BY+ORDER_BY added to `_LIMIT_COUNT_ENDS`, `text.lower()` in the quoted name.

## Prototype (against 3a48b1f3 matview/sql_frontend.py)

````diff
--- fi/matview/sql_frontend.py	2026-12-22 20:06:17.980381982 +0100
+++ proto/matview/sql_frontend.py	2026-12-22 20:41:45.792493756 +0100
@@ -1159,11 +1159,25 @@
         )
     if token_type != SQLGlotTokenType.OFFSET:
         return False
-    if after[0] in _CLAUSE_COUNT_STARTS:
-        return True
-    if after[0] in (SQLGlotTokenType.DASH, SQLGlotTokenType.PLUS):
-        return index > 0 and tokens[index - 1].token_type in _LIMIT_COUNT_ENDS
-    return after[0] == SQLGlotTokenType.VAR and len(after) > 1 and after[1] == SQLGlotTokenType.L_PAREN
+    return after[0] in _CLAUSE_COUNT_STARTS or _follows_limit(tokens, index)
+
+
+def _follows_limit(tokens: Sequence[Any], index: int) -> bool:
+    """Whether a LIMIT clause is open before ``tokens[index]`` at the same parenthesis depth."""
+    depth = 0
+    for at in range(index - 1, -1, -1):
+        token_type = tokens[at].token_type
+        if token_type == SQLGlotTokenType.R_PAREN:
+            depth += 1
+        elif token_type == SQLGlotTokenType.L_PAREN:
+            if depth == 0:
+                return False
+            depth -= 1
+        elif depth == 0 and token_type in (SQLGlotTokenType.SELECT, SQLGlotTokenType.SEMICOLON):
+            return False
+        elif depth == 0 and token_type == SQLGlotTokenType.LIMIT:
+            return at == 0 or tokens[at - 1].token_type != SQLGlotTokenType.DOT
+    return False
 
 
 def _keyword_is_a_name(tokens: Sequence[Any], index: int, dialect: Dialect) -> bool:
@@ -1211,6 +1225,13 @@
         text = sql[tok.start : tok.end + 1]
         quote = _KEYWORD_NAME_QUOTES.get(dialect)
         out.append(f"{quote}{text}{quote}" if quote and _keyword_is_a_name(toks, index, dialect) else text)
+        if (
+            dialect == Dialect.POSTGRES
+            and tok.token_type in _CLAUSE_OR_NAME_KEYWORDS
+            and index > 0
+            and toks[index - 1].token_type in (SQLGlotTokenType.ALIAS, SQLGlotTokenType.DOT)
+        ):
+            out[-1] = f'"{text.lower()}"'
         cursor = tok.end + 1
     return "".join(out).strip()
 
````

## Surviving-fault and corpus sources

````python
SHAPES = """
SELECT id, {k} FROM t
SELECT {k} FROM t
SELECT id, {K} FROM t
SELECT id, t.{k} FROM t
SELECT {k} x, id FROM t
SELECT {k} AS x, id FROM t
SELECT id, g {k}, v FROM t
SELECT id, g AS {k}, v FROM t
SELECT id, g+1 {k}, v FROM t
SELECT id, (g) {k}, v FROM t
SELECT id, 5 {k}, v FROM t
SELECT id, s {k}, v FROM t
SELECT id, 'a' {k}, v FROM t
SELECT id, {k} {k}, v FROM t
SELECT id, {k} - 1 AS x FROM t
SELECT id, {k}-1 AS x FROM t
SELECT id, {k} + 1 AS x FROM t
SELECT id, {k} * 2 AS x FROM t
SELECT id, -{k} AS x FROM t
SELECT id, +{k} AS x FROM t
SELECT id, g - {k} - 1 AS x FROM t
SELECT id, (g) - {k} - 1 AS x FROM t
SELECT {k} - 1 AS x, id FROM t
SELECT DISTINCT {k} FROM t
SELECT DISTINCT {k} - 1 AS x FROM t
SELECT ALL {k} - 1 AS x, id FROM t
SELECT SQL_NO_CACHE {k} - 1 AS x, id FROM t
SELECT SQL_NO_CACHE {k} + 1 AS x, id FROM t
SELECT SQL_SMALL_RESULT {k} - 1 AS x, id FROM t
SELECT HIGH_PRIORITY {k} - 1 AS x, id FROM t
SELECT SQL_NO_CACHE {k}, id FROM t
SELECT id FROM t WHERE {k} > 1
SELECT id FROM t WHERE {K} > 1
SELECT id FROM t WHERE {k}>1
SELECT id FROM t WHERE({k})>1
SELECT id FROM t WHERE {k}
SELECT id FROM t WHERE NOT {k}
SELECT id FROM t WHERE {k} - 1 > 0
SELECT id FROM t WHERE {k} + 1 > 2
SELECT id FROM t WHERE 1 < {k}
SELECT id FROM t WHERE 1 < {k} - 1
SELECT id FROM t WHERE g < {k} - 1
SELECT id FROM t WHERE g % {k} - 1 = 0
SELECT id FROM t WHERE g MOD {k} - 1 = 0
SELECT id FROM t WHERE g MOD {k} = 0
SELECT id FROM t WHERE {k} MOD (2) = 1
SELECT id FROM t WHERE {k} MOD 2 = 1
SELECT id FROM t WHERE {k} DIV (2) = 1
SELECT id FROM t WHERE g DIV {k} - 1 < 0
SELECT id FROM t WHERE {k} IS NULL
SELECT id FROM t WHERE {k} IS NOT NULL
SELECT id FROM t WHERE {k} ISNULL
SELECT id FROM t WHERE {k} NOTNULL
SELECT id FROM t WHERE {k} IN (1, 2)
SELECT id FROM t WHERE {k} NOT IN (1, 2)
SELECT id FROM t WHERE {k} IN (SELECT {k} FROM u)
SELECT id FROM t WHERE {k} BETWEEN 1 AND 2
SELECT id FROM t WHERE 2 BETWEEN {k} - 1 AND {k} + 1
SELECT id FROM t WHERE {k} LIKE '1%'
SELECT id FROM t WHERE s LIKE {k}
SELECT id FROM t WHERE {k} LIKE ('1%')
SELECT id FROM t WHERE {k} GLOB ('1*')
SELECT id FROM t WHERE {k} GLOB '1*'
SELECT id FROM t WHERE s GLOB {k}
SELECT id FROM t WHERE s GLOB {k} - 1
SELECT id FROM t WHERE {k} REGEXP ('1')
SELECT id FROM t WHERE {k} RLIKE '1'
SELECT id FROM t WHERE s REGEXP {k}
SELECT id FROM t WHERE s SOUNDS LIKE {k}
SELECT id FROM t WHERE {k} SOUNDS LIKE ('1')
SELECT id FROM t WHERE {k} <=> g
SELECT id FROM t WHERE g XOR {k} - 1
SELECT id FROM t WHERE {k} IS DISTINCT FROM g
SELECT id FROM t WHERE {k} || 'x' = '2x'
SELECT id FROM t WHERE {k} COLLATE NOCASE > 1
SELECT id FROM t WHERE s = 'window' AND {k} > 1
SELECT id FROM t WHERE s <> 'x offset 5' AND {k} > 1
SELECT id FROM t WHERE s <> '{k} w AS (' AND {k} > 1
SELECT id FROM t WHERE g = 1 AND {k} > 1
SELECT id FROM t WHERE g = 1 OR {k} > 1
SELECT id FROM t WHERE /* c */ {k} /* offset 5 */ > 1
SELECT id FROM t WHERE {k} -- offset 5
 > 1
SELECT id FROM t WHERE {k}/*x*/-1 > 0
SELECT id FROM t WHERE # offset 1
 {k} > 1
SELECT id FROM t WHERE {k}	>	1
SELECT id FROM t WHERE
{k}
>
1
SELECT id FROM t WHERE v > ALL (SELECT {k} FROM u)
SELECT id FROM t WHERE EXISTS (SELECT 1 FROM u WHERE u.{k} = t.{k})
SELECT id FROM t WHERE EXISTS (SELECT 1 FROM u WHERE {k} > 1 AND u.tid = t.id)
SELECT id, (SELECT MAX({k}) FROM u) AS m FROM t
SELECT id, CASE WHEN {k} > 1 THEN {k} ELSE {k} - 1 END AS c FROM t
SELECT id, CASE {k} WHEN {k} THEN 1 END AS c FROM t
SELECT id, CASE WHEN g = 1 THEN {k} END AS c FROM t
SELECT id, CASE WHEN g = 1 THEN 1 END {k}, v FROM t
SELECT id, COALESCE({k}, 0) AS c FROM t
SELECT id, COALESCE({k}, 0) {k}, v FROM t
SELECT id, CAST({k} AS CHAR) AS c FROM t
SELECT id, CAST({k} AS CHAR) {k}, g FROM t
SELECT {k}, COUNT(*) AS n FROM t GROUP BY {k}
SELECT {k}, COUNT(*) AS n FROM t WHERE {k} > 1 GROUP BY {k}
SELECT {k}, g, COUNT(*) AS n FROM t GROUP BY {k}, g
SELECT {k}, g, COUNT(*) AS n FROM t GROUP BY g, {k}
SELECT {k} - 1 AS x, COUNT(*) AS n FROM t GROUP BY {k} - 1
SELECT g, {k} - 1 AS x, COUNT(*) AS n FROM t GROUP BY g, {k} - 1
SELECT g, COUNT(*) {k} FROM t GROUP BY g
SELECT g, COUNT(*) {k}, SUM(v) AS s FROM t GROUP BY g
SELECT g, SUM({k}) AS m FROM t GROUP BY g
SELECT g, SUM({k}) {k} FROM t GROUP BY g
SELECT g, MAX({k}) AS m, MIN({k}) AS n FROM t GROUP BY g
SELECT g, COUNT(DISTINCT {k}) AS m FROM t GROUP BY g
SELECT g, COUNT(DISTINCT {k} - 1) AS m FROM t GROUP BY g
SELECT g, SUM(v) AS s FROM t GROUP BY g HAVING SUM({k}) > 1
SELECT g, SUM(v) AS {k} FROM t GROUP BY g HAVING {k} > 1
SELECT g, SUM(v) AS s FROM t GROUP BY g HAVING MAX({k}) - 1 > 0
SELECT {k}, SUM(v) AS s FROM t GROUP BY {k} HAVING {k} > 1
SELECT {k}, SUM(v) AS s FROM t GROUP BY {k} HAVING {k} - 1 > 0
SELECT id, {k} FROM t ORDER BY {k}
SELECT id, {k} FROM t ORDER BY {k} DESC, id
SELECT id, {k} FROM t ORDER BY {k}, id LIMIT 2
SELECT id, {k} FROM t ORDER BY {k}, id LIMIT 2 OFFSET 1
SELECT id, {k} FROM t ORDER BY id LIMIT 1, 2
SELECT id, {k} FROM t ORDER BY id LIMIT 2 OFFSET
1
SELECT id, {k} FROM t ORDER BY id LIMIT 2 offset	1
SELECT id, {k} FROM t ORDER BY id LIMIT 2 /* {k} */ OFFSET /* {k} */ 1
SELECT id, {k} FROM t WHERE {k} > 1 ORDER BY id LIMIT 2 OFFSET 1
SELECT id FROM t ORDER BY {k} - 1, id LIMIT 2 OFFSET 1
SELECT id, {k} FROM t ORDER BY id OFFSET 1
SELECT id, g AS {k} FROM t ORDER BY id OFFSET 1 ROWS FETCH NEXT 2 ROWS ONLY
SELECT id, g AS {k} FROM t ORDER BY id FETCH FIRST 2 ROWS ONLY
SELECT id, g AS {k} FROM t ORDER BY id FETCH FIRST ROW ONLY
SELECT id, {k} FROM t ORDER BY id OFFSET 1 ROW FETCH FIRST 1 ROW ONLY
SELECT id, {k} FROM t WHERE {k} > 1 ORDER BY id FETCH FIRST 1 ROW ONLY
SELECT id, g FROM t ORDER BY g FETCH FIRST 1 ROW WITH TIES
SELECT id, SUM({k}) OVER (PARTITION BY g) AS s FROM t
SELECT id, SUM(v) OVER (PARTITION BY {k}) AS s FROM t
SELECT id, SUM(v) OVER (PARTITION BY g ORDER BY {k}, id) AS s FROM t
SELECT id, SUM(v) OVER (PARTITION BY {k} - 1 ORDER BY id) AS s FROM t
SELECT id, SUM(v) OVER w AS s FROM t WINDOW w AS (PARTITION BY {k})
SELECT id, SUM({k}) OVER w AS s FROM t WHERE {k} > 1 WINDOW w AS (PARTITION BY g ORDER BY id)
SELECT id, {k}, ROW_NUMBER() OVER w AS s FROM t WINDOW w AS (ORDER BY id ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)
SELECT id, SUM(v) OVER {k} AS s FROM t WINDOW {k} AS (PARTITION BY g)
SELECT id, SUM(v) OVER {k} FROM t WINDOW {k} AS (PARTITION BY g)
SELECT id, SUM(v) OVER {k} AS s, MAX(v) OVER x AS m FROM t WINDOW x AS (PARTITION BY id), {k} AS (PARTITION BY g)
SELECT id, SUM(v) OVER {k} AS s, MAX(v) OVER x AS m FROM t WINDOW {k} AS (PARTITION BY g), x AS (PARTITION BY id)
SELECT id, SUM(v) OVER ({k} ORDER BY id) AS s FROM t WINDOW {k} AS (PARTITION BY g)
SELECT id, SUM(v) OVER w AS {k} FROM t WINDOW w AS (PARTITION BY g)
SELECT id, SUM(v) OVER w {k} FROM t WINDOW w AS (PARTITION BY g)
SELECT id, SUM(v) OVER w {k}, g FROM t WINDOW w AS (PARTITION BY g)
SELECT id, SUM(v) OVER w AS s FROM t {k} WINDOW w AS (PARTITION BY g)
SELECT id, SUM(v) OVER w AS s FROM t AS {k} WINDOW w AS (PARTITION BY {k}.g) ORDER BY id LIMIT 2 OFFSET 1
SELECT {k}.id, {k}.g FROM t {k}
SELECT {k}.id, {k}.g FROM t AS {k} WHERE {k}.v > 10
SELECT {k}.id, {k}.{k} FROM t {k} WHERE {k}.{k} > 1
SELECT {k}.id FROM t {k} WHERE {k}.{k} - 1 > 0
SELECT * FROM t {k}
SELECT {k}.* FROM t {k}
SELECT id, g FROM t {k} WHERE g > 1
SELECT {k}.id, u.id AS uid FROM t {k} JOIN u ON u.tid = {k}.id
SELECT t.id, {k}.id AS uid FROM t JOIN u {k} ON {k}.tid = t.id
SELECT t.id, {k}.id AS uid FROM t JOIN u {k} ON {k}.tid = t.id WHERE {k}.{k} > 1
SELECT t.id, {k}.id AS uid FROM t LEFT JOIN u {k} ON {k}.tid = t.id
SELECT t.id, u.id AS uid FROM t JOIN u USING ({k})
SELECT {k}, COUNT(*) AS n FROM t JOIN u USING ({k}) GROUP BY {k}
SELECT {k}.id FROM t {k} JOIN u USING ({k})
SELECT t.id FROM t JOIN u {k} USING (id)
SELECT t.id, u.{k} FROM t JOIN u ON t.{k} = u.{k}
SELECT t.id, u.{k} FROM t JOIN u ON u.tid = t.id AND u.{k} > 1
SELECT t.id, u.{k} FROM t, u WHERE u.tid = t.id AND t.{k} - 1 > 0
SELECT t.id, u.id {k}, u.tid FROM t JOIN u ON u.tid = t.id
SELECT id, x FROM (SELECT id, {k} AS x FROM t) q
SELECT id, {k} FROM (SELECT id, {k} FROM t) q WHERE {k} > 1
SELECT id, {k} FROM (SELECT id, {k} FROM t WHERE {k} > 1) {k}
SELECT {k}.x FROM (SELECT id AS x FROM t) {k}
SELECT x, {k} FROM (SELECT id AS x, g {k}, v FROM t) q
SELECT id, {k} FROM (SELECT id, {k} FROM t ORDER BY id LIMIT 3 OFFSET 1) q WHERE {k} > 1
WITH q AS (SELECT id, {k} FROM t) SELECT id, {k} FROM q WHERE {k} > 1
WITH {k} AS (SELECT id, g FROM t) SELECT id, g FROM {k}
WITH {k} AS (SELECT id, g FROM t WHERE g > 1) SELECT id FROM {k} WHERE g > 0
WITH q({k}) AS (SELECT g FROM t) SELECT {k} FROM q
WITH q(a, {k}) AS (SELECT id, g FROM t) SELECT a, {k} FROM q
WITH q(a, {k}) AS (SELECT id, g FROM t) SELECT a, {k} FROM q WHERE {k} > 1
WITH q({k}, a) AS (SELECT id, g FROM t) SELECT a, {k} FROM q WHERE {k} > 1
WITH {k}(a) AS (SELECT g FROM t) SELECT a FROM {k}
WITH {k} (a, b) AS (SELECT id, g FROM t) SELECT a, b FROM {k} WHERE b > 1
WITH q AS (SELECT id, g FROM t), {k} AS (SELECT id, v FROM t) SELECT q.id, {k}.v FROM q JOIN {k} ON q.id = {k}.id
WITH q AS (SELECT g {k}, COUNT(*) AS n FROM t GROUP BY g) SELECT {k}, n FROM q
WITH q({k}, n) AS (SELECT g, COUNT(*) FROM t GROUP BY g) SELECT {k}, n FROM q
WITH q(n, {k}) AS (SELECT COUNT(*), g FROM t GROUP BY g) SELECT {k}, n FROM q
SELECT {k} FROM t UNION SELECT {k} FROM u
SELECT {k} FROM t UNION ALL SELECT {k} FROM u
SELECT id, {k} FROM t WHERE {k} > 1 UNION ALL SELECT id, {k} FROM u WHERE {k} > 1
SELECT id, g {k}, v FROM t UNION ALL SELECT id, tid, {k} FROM u
SELECT {k} FROM t EXCEPT SELECT {k} FROM u
SELECT {k} FROM t INTERSECT SELECT {k} FROM u
SELECT id, {k} FROM t UNION ALL SELECT id, {k} FROM u ORDER BY id, {k} LIMIT 3 OFFSET 1
SELECT id, "{k}" FROM t WHERE "{k}" > 1
SELECT id, `{k}` FROM t WHERE `{k}` > 1
SELECT id, [{k}] FROM t WHERE [{k}] > 1
SELECT id, g "{k}", v FROM t WHERE {k} > 1
SELECT id, g `{k}`, v FROM t WHERE {k} > 1
SELECT id, '{k}' AS x FROM t WHERE {k} > 1
SELECT id, 'é{k}' AS x, {k} FROM t WHERE {k} > 1
SELECT id, g é, {k} FROM t WHERE {k} > 1
SELECT id, v é, g {k}, s FROM t
SELECT id, ABS({k}) AS a FROM t WHERE ABS({k}) > 1
SELECT id, ABS({k}) {k}, g FROM t
SELECT g, GROUP_CONCAT({k} ORDER BY {k} SEPARATOR ',') AS c FROM t GROUP BY g
SELECT g, SUM(v) FILTER (WHERE {k} > 1) AS c FROM t GROUP BY g
SELECT g, {k}, COUNT(*) AS n FROM t GROUP BY g, {k} WITH ROLLUP
SELECT id FROM t FORCE INDEX (PRIMARY) WHERE {k} > 1
SELECT {k}.id FROM t {k} FORCE INDEX (PRIMARY) WHERE {k}.g > 1
SELECT {k}.id FROM t {k} USE INDEX (PRIMARY) WHERE {k}.g > 1
SELECT id, {k} = 2 AS e FROM t
SELECT id, ({k}) AS e FROM t WHERE (({k}) > 1)
SELECT id, {k}, {k} + {k} AS e FROM t WHERE {k} > 1 AND {k} < 5
SELECT id, INTERVAL({k}, 1, 2) AS e FROM t
SELECT id, DATE_ADD('2020-01-01', INTERVAL {k} DAY) AS e FROM t
SELECT id, DATE_ADD('2020-01-01', INTERVAL {k} - 1 DAY) AS e FROM t
SELECT id, BINARY {k} AS e FROM t
SELECT id, ~{k} AS e FROM t
SELECT id, !{k} AS e FROM t
SELECT id, {k} << 1 AS e FROM t
SELECT id, {k} ->> '$' AS e FROM t
""".strip("\n")
# multi-line shapes: continuation lines are those not starting with SELECT/WITH
def shapes():
    out=[]
    for line in SHAPES.split("\n"):
        if line.startswith(("SELECT","WITH")): out.append(line)
        else: out[-1]+="\n"+line
    return out
# clause operands: legitimate clauses with unusual counts
CLAUSES = ["LIMIT 2 OFFSET 1","LIMIT 2 OFFSET (1)","LIMIT 2 OFFSET (1+0)","LIMIT 2 OFFSET -1","LIMIT 2 OFFSET - 1","LIMIT 2 OFFSET +1","LIMIT 2 OFFSET '1'",
 "LIMIT 2 OFFSET 0x1","LIMIT 2 OFFSET 1e0","LIMIT 2 OFFSET 1.0","LIMIT 2 OFFSET ~-2","LIMIT 2 OFFSET CAST(1 AS INTEGER)","LIMIT 2 OFFSET CASE WHEN 1 THEN 1 END","LIMIT 2 OFFSET NOT 0",
 "LIMIT 2 OFFSET true","LIMIT 2 OFFSET NULL","LIMIT '2' OFFSET -1","LIMIT 0x2 OFFSET -1","LIMIT 0x2 OFFSET 1","LIMIT 2 OFFSET abs(1)","LIMIT 2 OFFSET abs (1)","LIMIT 2 OFFSET length('a')","LIMIT 2 OFFSET coalesce(1, 2)",
 "LIMIT 2 OFFSET max(1, 0)","LIMIT 2 OFFSET iif(1, 1, 0)","LIMIT 2 OFFSET ifnull(1, 0)","LIMIT 2 OFFSET (SELECT 1)","LIMIT 1+1 OFFSET 1","LIMIT 1 + 1 OFFSET -1","LIMIT abs(2) OFFSET -1","LIMIT CAST(2 AS INTEGER) OFFSET -1",
 "LIMIT CASE WHEN 1 THEN 2 END OFFSET -1","LIMIT true OFFSET -1","LIMIT 1, 2","LIMIT 2 OFFSET\n1","LIMIT 2\nOFFSET\t1","LIMIT 2 OFFSET--c\n1","LIMIT 2 OFFSET/*c*/1","LIMIT ALL OFFSET 1","LIMIT NULL OFFSET 1","OFFSET 1","OFFSET 1 ROWS","OFFSET 1::int","OFFSET '1'","OFFSET '1'::int","OFFSET bigint '1'",
 "OFFSET 1 ROWS FETCH NEXT 2 ROWS ONLY","FETCH FIRST 2 ROWS ONLY","FETCH NEXT ROW ONLY","FETCH FIRST ROWS ONLY","FETCH FIRST (1+1) ROWS ONLY","FETCH FIRST '2' ROWS ONLY","FETCH FIRST +2 ROWS ONLY","OFFSET 1 LIMIT 2","OFFSET 1 FETCH FIRST 2 ROWS ONLY","LIMIT 2 OFFSET @@auto_increment_increment","LIMIT ROWS EXAMINED 1000","LIMIT 2 OFFSET 1 ROWS EXAMINED 10000"]
CLAUSE_VIEWS=[f"SELECT id, g FROM t {w}ORDER BY id {c}" for c in CLAUSES for w in ("","WHERE g > 0 ")]
WINS=["WINDOW w AS (PARTITION BY g)","WINDOW w AS(PARTITION BY g)","window w as (partition by g order by id)","WINDOW\nw\tAS\n(PARTITION BY g)","WINDOW/*c*/w/*c*/AS/*c*/(PARTITION BY g)","WINDOW w AS ()",
 "WINDOW w AS (ORDER BY id ROWS BETWEEN 1 PRECEDING AND 1 FOLLOWING)","WINDOW w AS (ORDER BY id RANGE UNBOUNDED PRECEDING)","WINDOW x AS (PARTITION BY g), w AS (x ORDER BY id)","WINDOW \"w\" AS (PARTITION BY g)","WINDOW `w` AS (PARTITION BY g)","WINDOW é AS (ORDER BY id), w AS (PARTITION BY g)","WINDOW w AS (PARTITION BY g) ORDER BY id LIMIT 2 OFFSET 1"]
for w in WINS:
    for wh in (""," WHERE g > 0"):
        CLAUSE_VIEWS.append(f"SELECT id, SUM(v) OVER w AS s, ROW_NUMBER() OVER (w) AS r FROM t{wh} {w}" if "BETWEEN" not in w and "RANGE" not in w else f"SELECT id, SUM(v) OVER w AS s FROM t{wh} {w}")
        CLAUSE_VIEWS.append(f"SELECT g, SUM(v) AS q, RANK() OVER w AS s FROM t{wh} GROUP BY g {w.replace('ORDER BY id','ORDER BY g').replace(' ORDER BY g LIMIT',' ORDER BY g LIMIT')}")
OTHER_KW=["limit","qualify","first","next","row","rows","only","over","partition","range","groups","preceding","following","unbounded","current","exclude","ties","others","filter","within","lateral","start","format","sample","tablesample","pivot","unpivot","settings","final","prewhere","cluster","distribute","sort","connect","percent","top","sql","natural","straight_join","match","glob","any","some","type","value","values","date","time","timestamp","year","interval","mod","div","xor","temporary","view","do","end","begin","key","action","escape","rename","replace","recursive","with","ignore","use","force","for","lock","returning","update","period","system","versioning","overlaps","ordinality","respect","nulls","last","separator","signed","comment","status","asof","anti","semi","describe","kill","show","cache","uncache","copy","load","merge","command","database","schema","index","column","constraint","all"]
SMALL="""SELECT id, {k} FROM t
SELECT id FROM t WHERE {k} > 1
SELECT id FROM t WHERE {k} - 1 > 0
SELECT id FROM t WHERE g = 1 AND {k} > 1
SELECT id, g {k}, v FROM t
SELECT id, g AS {k}, v FROM t
SELECT {k}, COUNT(*) AS n FROM t GROUP BY {k}
SELECT id, SUM(v) OVER {k} AS s FROM t WINDOW {k} AS (PARTITION BY g)
SELECT {k}.id FROM t {k} WHERE {k}.g > 1
SELECT id, {k} FROM t ORDER BY id LIMIT 2 OFFSET 1
SELECT id, window {k}, v FROM t
SELECT id, offset {k}, v FROM t
WITH {k} AS (SELECT id, g FROM t) SELECT id FROM {k} WHERE g > 1""".split("\n")
def corpus():
    seen={}
    for k in ("window","offset","fetch"):
        for sh in shapes():
            seen[(k,sh.replace("{K}",k.title()).replace("{k}",k))]=1
    for s in CLAUSE_VIEWS: seen[("window",s)]=1
    for k in OTHER_KW:
        for sh in SMALL: seen[(k,sh.replace("{k}",k))]=1
    return list(seen)
if __name__=="__main__": print(len(corpus()),len(shapes()),len(CLAUSE_VIEWS))
````

````python
"""run.py ENGINE DSN OUT.json [start:stop]  -- register each corpus view, DML, compare with the native live view."""
import sys, json, warnings, time, logging, re
warnings.simplefilter("ignore"); logging.disable(logging.CRITICAL)
sys.path.insert(0, __file__.rsplit("/",1)[0])
from corpus import corpus
from matview_sync import MaterializedViewManager
from matview.engines import UnsupportedMaterializedViewError
eng, dsn, out = sys.argv[1:4]
items = corpus() if len(sys.argv) < 5 else json.load(open(sys.argv[4]))
ROWS="(1,1,10,'1',1),(2,1,20,'2',2),(3,2,30,NULL,NULL),(4,2,40,'x',5)"
URO="(1,1,1),(2,1,2),(3,2,3),(4,4,NULL)"
DML=["INSERT INTO t VALUES (5,2,50,'5',3),(6,3,60,'2x',0)","UPDATE t SET {q}=4, v=11, s='4' WHERE id=1","UPDATE t SET g=3, {q}=NULL WHERE id=2","INSERT INTO u VALUES (5,5,3),(6,1,2)","UPDATE u SET {q}=5, tid=2 WHERE id=1","DELETE FROM t WHERE id=4","DELETE FROM u WHERE id=2"]
def ddl(q):
    I = "INTEGER" if eng=="sqlite" else "INT"; TX="TEXT" if eng!="mysql" else "VARCHAR(20)"
    return [f"CREATE TABLE t (id {I} PRIMARY KEY, g {I}, v {I}, s {TX}, {q} {I})", f"CREATE TABLE u (id {I} PRIMARY KEY, tid {I}, {q} {I})",
            f"INSERT INTO t VALUES {ROWS}", f"INSERT INTO u VALUES {URO}"]
if eng=="sqlite":
    import sqlite3
    def fresh(): return sqlite3.connect(":memory:")
    accept=[]
elif eng=="mysql":
    import pymysql
    h,p=dsn.split(":"); root=pymysql.connect(host=h,port=int(p),user="root",password="password",autocommit=True)
    dbn="rv_"+out.rsplit("/",1)[-1].split(".")[0].replace("-","_")
    def fresh():
        c=root.cursor(); c.execute(f"DROP DATABASE IF EXISTS {dbn}"); c.execute(f"CREATE DATABASE {dbn}")
        return pymysql.connect(host=h,port=int(p),user="root",password="password",database=dbn,autocommit=False)
    accept=["MYSQL_NO_TRUNCATE_TRIGGER"]
else:
    import psycopg2
    h,p=dsn.split(":"); root=psycopg2.connect(host=h,port=p,user="postgres",password="password",dbname="postgres"); root.autocommit=True
    dbn="rv_"+out.rsplit("/",1)[-1].split(".")[0].replace("-","_")
    def fresh():
        c=root.cursor(); c.execute(f"DROP DATABASE IF EXISTS {dbn} WITH (FORCE)"); c.execute(f"CREATE DATABASE {dbn}")
        return psycopg2.connect(host=h,port=p,user="postgres",password="password",dbname=dbn)
    accept=[]
def ex(c,s):
    cur=c.cursor(); cur.execute(s); return cur
def rd(c,name):
    cur=ex(c,f"SELECT * FROM {name}")
    rows=cur.fetchall(); names=[d[0] for d in cur.description]
    types=[d[1] for d in cur.description] if eng!="sqlite" else None
    return names,types,sorted(repr(tuple((type(x).__name__,x) for x in r)) for r in rows)
QC = {"mysql":"`{}`","sqlite":'"{}"',"postgres":'"{}"'}[eng]
res=[]; t0=time.time()
for n,(k,sel) in enumerate(items):
    q=QC.format(k); c=None; r=None
    try:
        c=fresh()
        try:
            for s in ddl(q): ex(c,s)
            ex(c,f"CREATE VIEW live_v AS {sel}"); rd(c,"live_v"); c.commit()
        except Exception as e:
            r=("INVALID",str(e)[:150]); raise StopIteration
        try:
            m=MaterializedViewManager(c); plan=m.register_view(f"CREATE VIEW v AS {sel}",accept_limitations=accept); c.commit()
        except UnsupportedMaterializedViewError as e: r=("REFUSED",str(e)[:260]); raise StopIteration
        except Exception as e: r=("RAW",f"{type(e).__name__}: {str(e)[:200]}"); raise StopIteration
        def cmp(step):
            global r
            a,b=rd(c,"v"),rd(c,"live_v")
            if a!=b: r=("WRONG",f"{step}: v={a} live={b}"[:700]); raise StopIteration
        cmp("initial")
        for s in DML:
            try: ex(c,s.format(q=q)); c.commit()
            except Exception as e: r=("DMLERR",f"{s}: {type(e).__name__}: {str(e)[:200]}"); raise StopIteration
            cmp(s)
        r=("EXACT",str(getattr(plan,"strategy",""))[:60])
    except StopIteration: pass
    except Exception as e: r=("HARNESS",f"{type(e).__name__}: {str(e)[:200]}")
    finally:
        try: c.close()
        except Exception: pass
    res.append([k,sel,*r])
    if n%100==99: json.dump(res,open(out,"w"))
json.dump(res,open(out,"w"))
from collections import Counter
print(eng,out,Counter(x[2] for x in res),f"{time.time()-t0:.0f}s")
````

## Report (verbatim)

````text
VERDICT: FIX-THEN-MERGE. fix/p500 @3a48b1f3 fixes the P0 on MySQL 8.4, MariaDB 11.8.9 and SQLite. It adds one SQLite over-refusal, has test gaps, and closes H22-02 although PostgreSQL still has the bug.
(a) Own corpus: 2176 views (2183 on MariaDB/PG, incl. an ordinary-name control), each registered, then 7 DML steps, compared with the live view on both trees; shapes the engine rejects are skipped. Wrong on master -> exact: MySQL 35, MariaDB 38, SQLite 28. No view goes exact -> wrong on any engine; PG 18.7: no change. What still mismatches on MySQL/MariaDB/SQLite is the same on master and not caused by the keyword.
(c) NEW, FIX 1 (regression, 20 SQLite views exact on master, now refused "could not parse"): `SELECT id, g FROM t ORDER BY id LIMIT 2 OFFSET '1'`; also OFFSET `0x1`, `~-2`, `true`, `NOT 0`, `CASE..END`, and `LIMIT '2'|0x2|true|CASE..END OFFSET -1`. The keyword gets quoted. Tested fix: OFFSET is the clause if a LIMIT is open at the same paren depth (replaces `_LIMIT_COUNT_ENDS` and the VAR+`(` rule): SQLite corpus 0 regressions.
NEW, FIX 2 (also on master, PG 18): `AS window|offset|fetch` and `t.window` are legal there, so the code comment and TODO-DONE ("PostgreSQL reserves all three") are wrong. t(id,g,v,window): `SELECT id, g AS window FROM t ORDER BY id LIMIT 2` names the column `g`; `SELECT id, g AS window FROM t` raises a raw SyntaxError; `.. WHERE g > 0 AND t.window - 1 > 0` a raw ParseError. Tested fix: on PG quote the lower-cased keyword after AS or `.`: 204 exact, 0 wrong. Fix it here, or reopen H22-02 for PG.
(d) FIX 3: 46 own faults, 40 killed, 6 survive: 1 equivalent (by reading), 4 confirmed on SQLite (wrong rows/columns, raw error or refusal), 1 alters label case (MySQL keeps it; not run there). Add tests: `COUNT(*) window, ..`, `COALESCE(window,0) window, v`, `SELECT offset - 1 AS x`, `id, offset - 1 AS x`, `GROUP BY offset - 1`, label `Window` compared case-sensitively. Mutants: 0 of 540 master names lost, 38 added, 4 re-anchored; 41/41 keyword mutants killed (46 s, 1 job). Offline+SQLite classes 2.7 s; native class 15.5 s on MariaDB.
(b) 597 ordinary plans (199 views x sqlite/postgres/mysql, with WINDOW/OFFSET/FETCH): 0 differences; 528 compile, 69 fail identically. (e) H22-07 still open; 441/41/31 shape counts correct; no-regex guard and ruff pass. (f) One stash entry, the expected one. Not run: pyright, full suite, CI, other engine versions; the prototype was not run on MySQL/MariaDB and fails 2 author tests that pin the old rules.
Separate, on master (one grep of TODO.md found no entry): SQLite `SELECT r.id FROM t AS r` with alias `rename`, `replace` or `show` registers, then INSERT into t fails "no such column"; PG 18 fails the same way for `rename`.
Journal with both prototypes as a diff: ~/.cache/matview-work/review-p500-2026-12-22.md. Container, worktrees and scratch deleted.
````

"""Markdown: none / generated / hand per phase (us per row) plus work counters, for views with a hand-written set."""
import json, sys
from collections import defaultdict
rows = defaultdict(dict)
for f in sys.argv[1].split(","):
    for l in open(f):
        r = json.loads(l)
        if r["phase"] == "read" or r["variant"] not in ("none", "generated", "hand"):
            continue
        k = (r["engine"], r["view"], r["scale"], r["variant"])
        cur = rows[k].get(r["phase"])
        if cur is None or (r["us_per_row"] or 9e9) < (cur["us_per_row"] or 9e9):
            if cur is not None and not r.get("counters"):
                r = dict(r, counters=cur.get("counters"))
            rows[k][r["phase"]] = r
WORK = {"sqlite": "vm_ops", "postgres": "nested_stmts", "mysql": "trigger_stmts", "mariadb": "trigger_stmts"}
WR = {"sqlite": "rows_written", "postgres": "rows_written_mv", "mysql": "Handler_write+Handler_update+Handler_delete", "mariadb": "Handler_write+Handler_update+Handler_delete"}
def f(x):
    return "-" if x is None else (f"{x:.0f}" if abs(x) >= 100 else f"{x:.1f}")
def per(r, key):
    c = (r or {}).get("counters")
    return None if not c else sum(c.get(k, 0) for k in key.split("+")) / r["rows"]
PH = ["ins1", "insN", "updv1", "updvN", "updk1", "del1", "delN"]
print("| engine | view | scale | variant | " + " | ".join(PH) + " | work/row (updv1) | writes/row (updv1) |")
print("|" + "---|" * (len(PH) + 6))
for (e, v, s, var), ph in sorted(rows.items()):
    if not any(k[:3] == (e, v, s) and k[3] == "hand" for k in rows):
        continue
    print(f"| {e} | {v} | {s//1000}k | {var} | " + " | ".join(f((ph.get(p) or {}).get("us_per_row")) for p in PH)
          + f" | {f(per(ph.get('updv1'), WORK[e]))} | {f(per(ph.get('updv1'), WR[e]))} |")

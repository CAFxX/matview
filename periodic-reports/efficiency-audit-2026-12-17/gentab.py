"""Markdown per-engine table: generated vs no-trigger baseline (and hand where measured).
usage: gentab.py ENGINE file1,file2,...  -> markdown on stdout"""
import json, sys
from collections import defaultdict
eng, files = sys.argv[1], sys.argv[2].split(",")
d = defaultdict(lambda: defaultdict(dict))  # (view, scale) -> variant -> phase -> rec
for f in files:
    for l in open(f):
        r = json.loads(l)
        if r["engine"] != eng:
            continue
        v = r["variant"]
        cur = d[(r["view"], r["scale"])][v].get(r["phase"])
        if r["phase"] == "read":
            d[(r["view"], r["scale"])][v]["read"] = r
        elif cur is None or (r.get("us_per_row") or 9e9) < (cur.get("us_per_row") or 9e9):
            if cur is not None and not r.get("counters"):
                r = dict(r, counters=cur.get("counters"))  # keep counters, take min time
            d[(r["view"], r["scale"])][v][r["phase"]] = r
WORK = {"sqlite": ("vm_ops", "VM ops"), "postgres": ("nested_stmts", "nested stmts"), "mysql": ("trigger_stmts", "trigger stmts"), "mariadb": ("trigger_stmts", "trigger stmts")}
WR = {"sqlite": "rows_written", "postgres": "rows_written_mv", "mysql": "Handler_write+Handler_update+Handler_delete", "mariadb": "Handler_write+Handler_update+Handler_delete"}
def per(rec, key):
    if not rec or not rec.get("counters"):
        return None
    return sum(rec["counters"].get(k, 0) for k in key.split("+")) / rec["rows"]
def f(x):
    return "-" if x is None else (f"{x:.0f}" if abs(x) >= 100 else f"{x:.1f}")
PH = [("ins1", "INSERT 1"), ("updv1", "UPDATE view col 1"), ("updk1", "UPDATE group key 1"), ("updo1", "UPDATE unread col 1"), ("del1", "DELETE 1"),
      ("insN", "INSERT 1000"), ("updvN", "UPDATE 1000"), ("delN", "DELETE 1000")]
print(f"| view | scale | " + " | ".join(p[1] for p in PH) + f" | {WORK[eng][1]}/row (upd 1) | MV-side writes/row (upd 1) | point read us |")
print("|" + "---|" * (len(PH) + 5))
for (view, scale), vs in sorted(d.items(), key=lambda x: (x[0][1], x[0][0])):
    g, n = vs.get("generated"), vs.get("none")
    if not g or not n:
        continue
    cells = []
    for p, _ in PH:
        a, b = (n.get(p) or {}).get("us_per_row"), (g.get(p) or {}).get("us_per_row")
        cells.append(f"{f(a)} → {f(b)}" if b is not None else "slow")
    wk = per(g.get("updv1"), WORK[eng][0]); wk0 = per(n.get("updv1"), WORK[eng][0])
    wr = per(g.get("updv1"), WR[eng]); wr0 = per(n.get("updv1"), WR[eng])
    if eng == "sqlite":
        wr = None if wr is None else wr - (wr0 or 0)
    rd_g, rd_n = (g.get("read") or {}).get("read") or {}, (n.get("read") or {}).get("read") or {}
    print(f"| {view} | {scale//1000}k | " + " | ".join(cells) + f" | {f(wk0)} → {f(wk)} | {f(wr)} | {f(rd_n.get('point_us'))} → {f(rd_g.get('point_us'))} |")

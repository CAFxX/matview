import json, sys
from collections import defaultdict
files, flt = sys.argv[1].split(","), sys.argv[2].split(",")
metric = sys.argv[3] if len(sys.argv) > 3 else "us"
recs = [json.loads(l) for f in files for l in open(f)]
PH = ["ins1", "insN", "updv1", "updvN", "updk1", "updkN", "updo1", "updoN", "del1", "delN"]
d = defaultdict(dict)
for r in recs:
    k = f"{r['engine']}/{r['view']}/{r['scale']}"
    if k not in flt or r["phase"] == "read":
        continue
    c = r.get("counters") or {}
    if metric == "us":
        v = r["us_per_row"]
    else:
        v = sum(c.get(m, 0) for m in metric.split("+")) / r["rows"] if c else None
    key = (k, r["variant"].split(":")[-1][:9])
    old = d[key].get(r["phase"])
    if old is None or old[0] is None or (v is not None and v < old[0]):  # min over repeated runs
        d[key][r["phase"]] = (v, c.get("oracle", "ok") if c else (old[1] if old else "ok"), r.get("err"))
print(metric, " ".join(p.rjust(6) for p in PH))
for (k, v), ph in d.items():
    cells = []
    for p in PH:
        x = ph.get(p)
        if not x or x[0] is None:
            cells.append("-".rjust(6)); continue
        cells.append((f"{x[0]:.0f}" if x[0] >= 100 else f"{x[0]:.1f}").rjust(6) + ("!" if x[1] != "ok" or x[2] else ""))
    print(f"{k.split('/')[1][:10]}/{k.split('/')[2][:-3]}k {v:9}", " ".join(cells))

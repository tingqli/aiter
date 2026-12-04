"""Per-kernel durations of rocprofv3 kernel traces of exact_bench runs (one config per
run): python3 /tmp/profsum.py DIR NCASES PER_CASE [WARMUP]
DIR has one <pid>_kernel_trace.csv per rank. A call = quant, prep, plan, mega, finish.
Prints per rank and case the median us of each kernel and of the call span."""

import csv
import glob
import statistics
import sys

d, ncases, per = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
warm = int(sys.argv[4]) if len(sys.argv) > 4 else 2


def kind(name):
    if name.startswith("a8w4_megamoe_quant"):
        return "quant"
    if name.startswith("ep_prep"):
        return "prep"
    if name.startswith("ep_plan"):
        return "plan"
    if name.startswith("a8w4_megamoe_finish"):
        return "finish"
    if "megamoe" in name or "mega" in name:
        return "mega"
    return None


KINDS = ("quant", "prep", "plan", "mega", "finish")
out = {}
for path in sorted(glob.glob(f"{d}/**/*kernel_trace.csv", recursive=True)):
    rows = list(csv.DictReader(open(path)))
    agent = rows[0]["Agent_Id"] if rows else "?"
    calls, cur = [], {}
    names = set()
    for r in sorted(rows, key=lambda r: int(r["Start_Timestamp"])):
        k = kind(r["Kernel_Name"])
        if k is None:
            continue
        if k == "mega":
            names.add(r["Kernel_Name"][:70])
        t0, t1 = int(r["Start_Timestamp"]), int(r["End_Timestamp"])
        if k == "quant" and cur:
            calls.append(cur)
            cur = {}
        cur[k] = (t0, t1)
        if k == "finish":
            calls.append(cur)
            cur = {}
    calls = [c for c in calls if "mega" in c and "finish" in c]
    calls = calls[warm:]
    if len(calls) != ncases * per:
        print(f"{path}: {len(calls)} calls, expected {ncases * per}")
    res = []
    for i in range(ncases):
        part = calls[i * per : (i + 1) * per]
        row = {}
        for k in KINDS:
            vals = [(c[k][1] - c[k][0]) / 1e3 for c in part if k in c]
            row[k] = statistics.median(vals) if vals else float("nan")
        first = [min(v[0] for v in c.values()) for c in part]
        last = [c["finish"][1] for c in part]
        row["span"] = statistics.median((b - a) / 1e3 for a, b in zip(first, last))
        res.append(row)
    out[agent] = (res, names)

for agent, (res, names) in sorted(out.items()):
    print(f"## {agent}: {sorted(names)}")
    print("| case | " + " | ".join(KINDS) + " | span |")
    print("|---|" + "---:|" * (len(KINDS) + 1))
    for i, row in enumerate(res):
        print(f"| {i} | " + " | ".join(f"{row[k]:.0f}" for k in KINDS) +
              f" | {row['span']:.0f} |")

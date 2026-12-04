"""Mean counters per case of /tmp/pmc.sh runs: python3 /tmp/pmcsum.py DIR NCASES PER
[WARM]. Counters are summed over the ranks' mega-kernel dispatch of the case's calls
and divided by the calls (so per call, over all ranks)."""

import collections
import csv
import glob
import sys

d, ncases, per = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
warm = int(sys.argv[4]) if len(sys.argv) > 4 else 2
cases = [collections.defaultdict(float) for _ in range(ncases)]
ranks = 0
for p in sorted(glob.glob(f"{d}/*_counter_collection.csv")):
    rows = list(csv.DictReader(open(p)))
    by = collections.defaultdict(dict)
    dur = {}
    for r in rows:
        k = int(r["Dispatch_Id"])
        by[k][r["Counter_Name"]] = float(r["Counter_Value"])
        dur[k] = (int(r["End_Timestamp"]) - int(r["Start_Timestamp"])) / 1e3
    ids = sorted(by)[warm:]
    if len(ids) != ncases * per:
        print(f"{p}: {len(ids)} dispatches, expected {ncases * per}")
        continue
    ranks += 1
    for i in range(ncases):
        for k in ids[i * per : (i + 1) * per]:
            for c, v in by[k].items():
                cases[i][c] += v / per
            cases[i]["us(max rank)"] = max(cases[i]["us(max rank)"], dur[k])
names = sorted({c for row in cases for c in row})
print("| case | " + " | ".join(names) + " |")
print("|---|" + "---:|" * len(names))
for i, row in enumerate(cases):
    print(f"| {i} | " + " | ".join(f"{row[c]:.4g}" for c in names) + " |")
print(f"ranks: {ranks}")

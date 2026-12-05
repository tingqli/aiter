"""Median a8w4_megamoe_small kernel time per case and rank: smallsum.py DIR NCASES PER"""
import csv, glob, statistics, sys
d, n, per = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
res = []
for p in sorted(glob.glob(f"{d}/*_kernel_trace.csv")):
    rows = [r for r in csv.DictReader(open(p)) if r["Kernel_Name"].startswith("a8w4_megamoe_small")]
    rows.sort(key=lambda r: int(r["Start_Timestamp"]))
    us = [(int(r["End_Timestamp"]) - int(r["Start_Timestamp"])) / 1e3 for r in rows][-n * per:]
    res.append([statistics.median(us[i * per:(i + 1) * per]) for i in range(n)])
for i in range(n):
    v = [r[i] for r in res]
    print(f"case {i}: small kernel {min(v):.0f}-{max(v):.0f} us over {len(v)} ranks")

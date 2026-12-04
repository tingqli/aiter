"""Compare bench runs: per case main / large of the first run, hybrid of each run, and
hybrid / min(main, large) of each run (its own main / large). usage: optcmp.py RUN..."""

import sys

sys.path.insert(0, "/sgl-workspace/aiter/doc-mm/eval")
from summarize import medians  # noqa: E402

D = sys.argv[1] if sys.argv[1].startswith("/") else "/sgl-workspace/aiter/doc-mm/eval/out/banff-sc-cs41-29/opt/bench"
names = [n for n in sys.argv[1:] if not n.startswith("/")]
runs = [medians(f"{D}/{n}.csv") for n in names]
cases = open(f"{D}/{names[0]}.cases").read().split()
head = ["case", "share%", "main", "large"] + [f"hyb {i}" for i in range(len(names))]
head += [f"hyb/min {i}" for i in range(len(names))]
print(" ".join(f"{i}={n}" for i, n in enumerate(names)))
print("| " + " | ".join(head) + " |")
print("|---|" + "---:|" * (len(head) - 1))
for i, case in enumerate(cases):
    rows = [max(int(x), 1) for x in case.split(":")[1].split(",")]
    share = 100 * max(rows) / sum(rows) if len(rows) > 1 else 0
    v0 = runs[0][1][i][1]
    cells = [case.split(":")[1], f"{share:.0f}", f"{v0['main']:.0f}"]
    cells.append(f"{v0['large']:.0f}" if "large" in v0 else "-")
    ratios = []
    for configs, data in runs:
        v = data[i][1]
        cells.append(f"{v['hybrid']:.0f}")
        best = min(v[c] for c in ("main", "large") if c in v)
        ratios.append(f"{v['hybrid'] / best:.3f}")
    print("| " + " | ".join(cells + ratios) + " |")

import math
import sys

sys.path.insert(0, "/sgl-workspace/aiter/doc-mm/eval")
from summarize import medians  # noqa: E402

D = "/sgl-workspace/aiter/doc-mm/eval/out/banff-sc-cs41-29/exact"
TAIL_MIN = 160


def tasks(R):
    """(main tasks, large tasks, hybrid L, hybrid M) per expert."""
    t = R % 256
    nl = R // 256 + (1 if t > TAIL_MIN else 0)
    nm = 0 if (t == 0 or t > TAIL_MIN) else math.ceil(t / 128)
    return math.ceil(R / 128), math.ceil(R / 256), nl, nm


for name in sys.argv[1:]:
    rows = [int(x) for x in open(f"{D}/{name}.rows").read().split()]
    configs, data = medians(f"{D}/{name}.csv")
    print(f"### {name}")
    head = " | ".join(configs)
    print(f"| R/expert | M tasks | L tasks | hybrid L+M | {head} | large/main | hybrid/min |")
    print("|---:|---:|---:|---|" + "---:|" * len(configs) + "---:|---:|")
    for R, (case, v) in zip(rows, data):
        m, l, hl, hm = tasks(R)
        cells = " | ".join(f"{v[c]:.0f}" for c in configs)
        lm = v["large"] / v["main"] if "large" in v and "main" in v else float("nan")
        best = min(v[c] for c in configs if c in ("main", "large"))
        hy = v["hybrid"] / best if "hybrid" in v else float("nan")
        print(f"| {R} | {m} | {l} | {hl}+{hm} | {cells} | {lm:.3f} | {hy:.3f} |")
    print()

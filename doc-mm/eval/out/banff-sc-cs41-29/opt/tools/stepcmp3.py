"""hybrid / min(main, large) per case: eval (old), opt stage1, opt final."""
import sys
sys.path.insert(0, "/sgl-workspace/aiter/doc-mm/eval")
from summarize import medians  # noqa: E402
B = "/sgl-workspace/aiter/doc-mm/eval/out/banff-sc-cs41-29"
dirs = [f"{B}/bench", f"{B}/opt/bench_stage1", f"{B}/opt/bench"]
for name in sys.argv[1:]:
    cases = open(f"{B}/opt/bench/{name}.cases").read().split()
    runs = [medians(f"{d}/{name}.csv")[1] for d in dirs]
    print(f"### {name}\n| case | main | large | hybrid | h/min old | stage1 | final | final h/main |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|")
    tot = [0, 0, 0]; best = [0, 0, 0]
    for i, c in enumerate(cases):
        r = []
        for k, run in enumerate(runs):
            v = run[i][1]; b = min(v["main"], v["large"]); r.append(v["hybrid"] / b)
            tot[k] += v["hybrid"]; best[k] += b
        v = runs[2][i][1]
        print(f"| {c.split(':')[1][:26]} | {v['main']:.0f} | {v['large']:.0f} | {v['hybrid']:.0f} | " + " | ".join(f"{x:.3f}" for x in r) + f" | {v['hybrid']/v['main']:.3f} |")
    print("| **sum / sum of min** | | | | " + " | ".join(f"{t/b:.3f}" for t, b in zip(tot, best)) + " | |\n")

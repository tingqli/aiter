"""Markdown report of an evaluation output directory (tests.sh / bench.sh):

    python3 summarize.py OUT > OUT/report.md

Tests: checks passed / failed, tracebacks and skipped configs per log, and the op test's
own timing tables (main / large_M / hybrid us per case). Bench: per run the median us per
case of each config (a case's calls: its rows in the CSV, the cases in .cases order),
hybrid / main and hybrid / the faster of main and large_M, and the sum over the cases.
tail_min runs: hybrid / main per case and on average, by tail_min.
"""

import csv
import glob
import os
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path


def read(path):
    return Path(path).read_text(errors="replace")


def tables(path):
    """(title, header, rows) of the markdown tables with main / hybrid us columns."""
    lines = read(path).splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("|") and "main us" in line and "hybrid us" in line:
            head = [c.strip() for c in line.strip("|").split("|")]
            rows, j = [], i + 2
            while j < len(lines) and lines[j].startswith("|"):
                rows.append([c.strip() for c in lines[j].strip("|").split("|")])
                j += 1
            title = re.sub(r"^.*\] ", "", lines[i - 1]) if i else ""
            yield title, head, rows
            i = j
        else:
            i += 1


def report_tests(out):
    logs = sorted(glob.glob(os.path.join(out, "tests", "*.log")))
    if not logs:
        return
    print("## Tests\n")
    print("| log | passed | failed | tracebacks | skipped |")
    print("|---|---:|---:|---:|---|")
    for log in logs:
        text = read(log)
        skipped = re.findall(r"skipped: (.*)", text)
        print(
            f"| {os.path.basename(log)} | {text.count('passed')} | "
            f"{len(re.findall(r'failed', text))} | {text.count('Traceback')} | "
            f"{'; '.join(sorted(set(skipped)))} |"
        )
    print()
    for log in logs:
        seen = set()
        for title, head, rows in tables(log):
            key = (tuple(head), tuple(map(tuple, rows)))
            if key in seen:
                continue
            seen.add(key)
            col = {h: k for k, h in enumerate(head)}
            keys = [h for h in head if h in ("tokens", "mtpr", "routing", "graph")]
            print(f"### {os.path.basename(log)}: {title[:90]}\n")
            print(
                "| case | main us | large us | hybrid us | hybrid/main | hybrid/min |"
            )
            print("|---|---:|---:|---:|---:|---:|")
            for r in rows:
                m, h = float(r[col["main us"]]), float(r[col["hybrid us"]])
                lg = float(r[col["large us"]]) if "large us" in col else None
                best = min(m, lg) if lg else m
                case = " ".join(r[col[k]] for k in keys)
                large = f"{lg:.0f}" if lg else "-"
                print(
                    f"| {case} | {m:.0f} | {large} | {h:.0f} | {h / m:.3f} | "
                    f"{h / best:.3f} |"
                )
            print()


def medians(csv_path):
    """(configs, [(case, {config: median us})]) of one bench run."""
    cases_path = csv_path[: -len(".csv")] + ".cases"
    cases = [c.strip() for c in read(cases_path).splitlines() if c.strip()]
    with open(csv_path, newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows or len(rows) % len(cases):
        raise ValueError(f"{csv_path}: {len(rows)} calls for {len(cases)} cases")
    configs = [k for k in rows[0] if k not in ("step", "part", "rows/rank <=")]
    per = len(rows) // len(cases)
    out = []
    for c, case in enumerate(cases):
        part = rows[c * per : (c + 1) * per]
        out.append(
            (
                case.replace("extend:", ""),
                {k: statistics.median(float(r[k]) for r in part) for k in configs},
            )
        )
    return configs, out


def report_bench(out):
    runs = sorted(glob.glob(os.path.join(out, "bench", "*.csv")))
    if not runs:
        return
    print("## Bench (median us per call, slowest rank)\n")
    tail = defaultdict(dict)  # run name without tm -> {tm: [(case, hybrid / main)]}
    for path in runs:
        name = os.path.basename(path)[: -len(".csv")]
        try:
            configs, data = medians(path)
        except (OSError, ValueError) as e:
            print(f"- {name}: {e}\n")
            continue
        m = re.match(r"tail_tm(\d+)_(.*)", name)
        if m:
            tail[m.group(2)][int(m.group(1))] = [
                (case, v["hybrid"] / v["main"]) for case, v in data
            ]
            continue
        print(f"### {name}\n")
        cols = " | ".join(configs)
        large = "large" in configs
        extra = (
            " | hybrid/main | hybrid/large | hybrid/min" if large else " | hybrid/main"
        )
        print(f"| case | {cols}{extra} |")
        print("|---|" + "---:|" * (len(configs) + (3 if large else 1)))
        sums = defaultdict(float)
        for case, v in data:
            for k in configs:
                sums[k] += v[k]
            cells = " | ".join(f"{v[k]:.0f}" for k in configs)
            ratios = f" | {v['hybrid'] / v['main']:.3f}"
            if large:
                best = min(v["main"], v["large"])
                ratios += (
                    f" | {v['hybrid'] / v['large']:.3f} | {v['hybrid'] / best:.3f}"
                )
            print(f"| {case} | {cells}{ratios} |")
        cells = " | ".join(f"{sums[k]:.0f}" for k in configs)
        ratios = f" | {sums['hybrid'] / sums['main']:.3f}"
        if large:
            ratios += f" | {sums['hybrid'] / sums['large']:.3f} | -"
        print(f"| **sum** | {cells}{ratios} |\n")
    for run, by_tm in sorted(tail.items()):
        tms = sorted(by_tm)
        print(f"### tail_min, {run}: hybrid / main\n")
        print("| case | " + " | ".join(f"tm {t}" for t in tms) + " |")
        print("|---|" + "---:|" * len(tms))
        cases = [c for c, _ in by_tm[tms[0]]]
        for i, case in enumerate(cases):
            print(
                f"| {case} | " + " | ".join(f"{by_tm[t][i][1]:.3f}" for t in tms) + " |"
            )
        means = [statistics.mean(r for _, r in by_tm[t]) for t in tms]
        print("| **mean** | " + " | ".join(f"{x:.3f}" for x in means) + " |\n")


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else "."
    print(f"# MegaMoEGfx942 hybrid evaluation: {os.path.abspath(out)}\n")
    runs_log = os.path.join(out, "runs.log")
    if os.path.exists(runs_log):
        lines = read(runs_log).splitlines(keepends=True)
        bad = [line for line in lines if "rc=0 " not in line and "->" in line]
        if bad:
            print("Runs that did not succeed (runs.log):\n")
            print("```\n" + "".join(bad) + "```\n")
    report_tests(out)
    report_bench(out)


if __name__ == "__main__":
    main()

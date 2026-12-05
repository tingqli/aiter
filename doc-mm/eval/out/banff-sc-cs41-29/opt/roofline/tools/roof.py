"""Roofline of the DSV4.1-Flash uniform cases (MI300X EP4/EP8) vs the measured paths.

Per rank, uniform routing (each token picks 6 distinct of 384 experts at random):
  received rows R = 6 * sum(T) / W, FLOPs = R * 6*H*I*2/2 ... = R * 70.78 MFLOP
  HBM = touched experts * 18.8 MB + 6*T_r*5H + R*(2H+2I) + T_r*5H
  xGMI per directed link a->b = 6*T_a/W*H (dispatch fp8) + 6*T_b/W*2H (combine bf16)
"""

import re
import sys

sys.path.insert(0, "/sgl-workspace/aiter/doc-mm/eval")
from summarize import medians  # noqa: E402

DATA = sys.argv[1] if len(sys.argv) > 1 else "/tmp/roof/out"
B = "/sgl-workspace/aiter/doc-mm/eval/out/banff-sc-cs41-29/opt/bench"
H, I, E, K = 5120, 2304, 384, 6
WEXP = 2 * I * H // 2 + 2 * I * H // 32 + H * I // 2 + H * I // 32  # fp4 + e8m0
FLOP_ROW = 2 * 3 * H * I  # gate+up (2I x H) and down (H x I), 2 FLOP per MAC
CEIL = {  # achievable (measured on this box) and spec
    "ach": dict(flops=1.05e15, hbm=4.4e12, link={4: 46e9, 8: 41e9}),
    "spec": dict(flops=2.6149e15, hbm=5.3e12, link={4: 64e9, 8: 64e9}),
}


def model(tokens):
    w = len(tokens)
    el = E // w
    r = K * sum(tokens) / w
    touched = el * (1 - (1 - K / E) ** sum(tokens))
    flops = r * FLOP_ROW
    hbm = max(
        touched * WEXP + K * t * 5 * H + r * (2 * H + 2 * I) + t * 5 * H
        for t in tokens
    )
    link = max(
        K * a / w * H + K * b / w * 2 * H
        for i, a in enumerate(tokens)
        for j, b in enumerate(tokens)
        if i != j
    )
    return dict(r=r, touched=touched, flops=flops, hbm=hbm, link=link)


def times(m, w, c):
    c = CEIL[c]
    t = dict(
        cmp=m["flops"] / c["flops"],
        hbm=m["hbm"] / c["hbm"],
        xgmi=m["link"] / c["link"][w],
    )
    return {k: v * 1e6 for k, v in t.items()}


NAMES = {"cmp": "计算", "hbm": "HBM", "xgmi": "xGMI"}


def table(name):
    world = 4 if "ep4" in name else 8
    cases = open(f"{B}/{name}.cases").read().split()
    _, data = medians(f"{B}/{name}.csv")
    print(f"### {name}\n")
    print(
        "| 每卡行数 | 每卡行 R | 触及专家 | GFLOP | HBM GB | xGMI MB/链路 "
        "| 计算 µs | HBM µs | xGMI µs | roofline µs | spec roofline µs "
        "| 最快路径 | 最快 µs | 效率 | hybrid µs | 效率 |"
    )
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---|---:|---:|---:|---:|")
    for c, (_, v) in zip(cases, data):
        tokens = [max(int(x), 1) for x in c.split(":")[1].split(",")]
        tokens = tokens * world if len(tokens) == 1 else tokens
        lab = c.split(":")[1]
        if len(set(tokens)) > 1:
            hi = max(tokens)
            n_hi = tokens.count(hi)
            lo = min(tokens)
            lab = f"{hi}×{n_hi}+{lo}" if n_hi > 1 else f"{hi}+{lo}×{world - 1}"
        m = model(tokens)
        a, s = times(m, world, "ach"), times(m, world, "spec")
        bound = max(a, key=a.get)
        paths = {"main": v["main"], "large_M": v["large"], "hybrid": v["hybrid"]}
        if max(tokens) <= 512:
            paths["small_M"] = v["auto"]
        best = min(paths, key=paths.get)
        roof = a[bound]
        print(
            f"| {lab} | {m['r']:.0f} | {m['touched']:.1f} | {m['flops'] / 1e9:.0f} "
            f"| {m['hbm'] / 1e9:.2f} | {m['link'] / 1e6:.1f} "
            f"| {a['cmp']:.0f} | {a['hbm']:.0f} | {a['xgmi']:.0f} "
            f"| **{roof:.0f}** ({NAMES[bound]}) | {max(s.values()):.0f} "
            f"| {best} | {paths[best]:.0f} | {roof / paths[best]:.0%} "
            f"| {v['hybrid']:.0f} | {roof / v['hybrid']:.0%} |"
        )
    print()


def agents(path):
    out, cur = {}, None
    for line in open(path):
        if line.startswith("## Agent"):
            cur = line.split()[2].rstrip(":")
            out[cur] = []
        elif cur and re.match(r"\| \d", line):
            out[cur].append([float(x) for x in line.strip("| \n").split("|")[1:]])
    return out


def pmc(path):
    rows = []
    lines = [x for x in open(path) if x.startswith("|")]
    names = [x.strip() for x in lines[0].strip("|\n").split("|")]
    for x in lines[2:]:
        rows.append(dict(zip(names, [float(y) for y in x.strip("|\n").split("|")])))
    ranks = int(open(path).read().split("ranks:")[1])
    return rows, ranks


def breakdown(ep, world, rows):
    d = DATA
    tr = agents(f"{d}/{ep}_hybrid_trace.sum")
    pa, ranks = pmc(f"{d}/{ep}_hybrid_pmcA.sum")
    pb, _ = pmc(f"{d}/{ep}_hybrid_pmcB.sum")
    fix = {"ep4": (3, "ep4c2048"), "ep8": (2, "ep8c1024")}[ep]
    pa[fix[0]] = pmc(f"{d}/{fix[1]}_hybrid_pmcA.sum")[0][0]
    pb[fix[0]] = pmc(f"{d}/{fix[1]}_hybrid_pmcB.sum")[0][0]
    print(f"### {ep} hybrid (uniform) 分解\n")
    print(
        "| 每卡行数 | span µs | quant+prep+plan µs | mega µs (各卡) | finish µs (最小) "
        "| 有效 TFLOPS | MFMA busy | 时钟 GHz | L2↔内存 GB/卡 | L2↔内存 TB/s "
        "| xGMI GB/s/链路 | 每卡读 W 倍数 | MFMA 执行/有效 |"
    )
    print("|---|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for i, t in enumerate(rows):
        a = [tr[k][i] for k in tr]  # quant prep plan mega finish span
        span = max(x[5] for x in a)
        pre = sum(sorted(x[0] + x[1] + x[2] for x in a)[len(a) // 2 : len(a) // 2 + 1])
        mega = [x[3] for x in a]
        fin = min(x[4] for x in a)
        mmax = max(mega)
        m = model([t] * world)
        gui = pa[i]["GRBM_GUI_ACTIVE"] / ranks / 8  # per XCD cycles
        mfma = pa[i]["SQ_VALU_MFMA_BUSY_CYCLES"] / ranks
        util = mfma / (gui * 1216)
        mean_mega = sum(mega) / len(mega)
        clk = gui / (mean_mega * 1e-6) / 1e9
        fetch = pa[i]["FETCH_SIZE"] * 1024 / ranks
        write = pb[i]["WRITE_SIZE"] * 1024 / ranks
        act_reads = m["r"] * (2 * H + I)  # dispatch read + A read + a2 read
        wx = (fetch - act_reads) / (m["touched"] * WEXP)
        print(
            f"| {t} | {span:.0f} | {pre:.0f} | {min(mega):.0f}–{mmax:.0f} | {fin:.0f} "
            f"| {m['flops'] / mmax / 1e6:.0f} | {util:.0%} | {clk:.2f} "
            f"| {(fetch + write) / 1e9:.2f} | {(fetch + write) / mean_mega / 1e6:.2f} "
            f"| {m['link'] / mmax / 1e3:.1f} | {wx:.2f} | {mfma * 1024 / m['flops']:.2f} |"
        )
    print()


def issue():
    """SIMD cycle split of the hybrid mega kernel: MFMA busy (16 cycles per
    16x16x32 fp8 MFMA) and non-MFMA VALU (4 cycles per wave64 instruction)."""
    d = DATA
    print("### hybrid mega kernel: SIMD 周期分配\n")
    print("| case | MFMA 指令/卡 | 非 MFMA VALU / MFMA | MFMA busy | VALU busy | 其余 (等待) |")
    print("|---|---:|---:|---:|---:|---:|")
    for ep, w in (("ep4", 4), ("ep8", 8)):
        rows, ranks = pmc(f"{d}/{ep}v_hybrid_pmcC.sum")
        pa, _ = pmc(f"{d}/{ep}_hybrid_pmcA.sum")
        fix = {"ep4": (3, "ep4c2048"), "ep8": (2, "ep8c1024")}[ep]
        pa[fix[0]] = pmc(f"{d}/{fix[1]}_hybrid_pmcA.sum")[0][0]
        for i, t in enumerate((1024, 8192)):
            c = rows[i]
            mfma = c["SQ_INSTS_MFMA"] / ranks
            valu = (c["SQ_INSTS_VALU"] - c["SQ_INSTS_MFMA"]) / ranks
            a = pa[2 if t == 1024 else 5]
            simd = a["GRBM_GUI_ACTIVE"] / ranks / 8 * 1216
            mb = a["SQ_VALU_MFMA_BUSY_CYCLES"] / ranks / simd
            vb = mb * valu * 4 / (mfma * 16)
            print(
                f"| {ep} {t} | {mfma:.3g} | {valu / mfma:.2f} | {mb:.0%} | {vb:.0%} "
                f"| {1 - mb - vb:.0%} |"
            )
    print()


if __name__ == "__main__":
    for n in ("full_ep4_v41_uniform", "full_ep8_v41_uniform"):
        table(n)
    rows = [64, 256, 1024, 2048, 4096, 8192]
    breakdown("ep4", 4, rows)
    breakdown("ep8", 8, rows)
    issue()

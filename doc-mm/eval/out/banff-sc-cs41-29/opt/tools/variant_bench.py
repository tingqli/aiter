"""Diagnostic: hybrid mega kernel variants (DIAG_VARIANT) on exact_bench's routings.
  (empty)         the hybrid kernel as built
  mainonly        gate / down run main tasks only (needs main tasks only: --policy ...,1)
  mainonly_plain  mainonly without prefetch and -packed-fp32-ops (main's kernel options)
  nopf            the hybrid kernel without prefetch
  noattr          the hybrid kernel without -packed-fp32-ops
usage: DIAG_VARIANT=... python3 /tmp/variant_bench.py <bench args>"""
import os
import sys

sys.path.insert(0, "/tmp")
import exact_bench  # noqa: E402,F401  (routing patch)
import flydsl.compiler as flyc  # noqa: E402
import flydsl.expr as fx  # noqa: E402

from aiter.ops.flydsl.kernels.mega_moe_gfx942 import hybrid as H  # noqa: E402
from aiter.ops.flydsl.kernels.mega_moe_gfx942 import main as M  # noqa: E402
from aiter.ops.flydsl.kernels.mega_moe_gfx942.large_m import mega as L  # noqa: E402
from aiter.ops.flydsl.kernels.mega_moe_gfx942.mega import mega_kernel  # noqa: E402

V = os.environ.get("DIAG_VARIANT", "")


def build_kernel(*, I, swiglu_limit=0.0, wide=False, bcm1=2, bcm2=2, **shape):
    small = M.tasks(
        I=I, swiglu_limit=swiglu_limit, wide=wide, bcm1=bcm1, bcm2=bcm2, **shape
    )
    mg, md = small.gemm1, small.gemm2
    if V.startswith("mainonly"):

        @flyc.jit
        def gate(t, task, tile, expert):
            return mg(t, task >> 1, tile, expert)

        @flyc.jit
        def down(t, task, tile, expert):
            return md(t, task >> 1, tile, expert)

    else:
        big = L.tasks(
            I=I, swiglu_limit=swiglu_limit, wide=wide, block_m=M.BLOCK_M,
            a2s="pA2ScaleT", **shape,
        )
        lg, ld = big.gateup, big.down

        @flyc.jit
        def gate(t, task, tile, expert):
            taken = fx.Int32(-1)
            if (task & 1) != 0:
                taken = lg(t, task >> 1, tile, expert)
            else:
                taken = mg(t, task >> 1, tile, expert)
            return taken

        @flyc.jit
        def down(t, task, tile, expert):
            taken = fx.Int32(-1)
            if (task & 1) != 0:
                taken = ld(t, task >> 1, tile, expert)
            else:
                taken = md(t, task >> 1, tile, expert)
            return taken

    plain = V in ("mainonly_plain",)
    return mega_kernel(
        name=small.name.replace("a8w4_megamoe_ep_", "a8w4_megamoe_hybrid_", 1)
        + (f"_{V}" if V else ""),
        params=H.PARAMS,
        shared=small.shared,
        block_m=M.BLOCK_M,
        gate=gate,
        down=down,
        gate_tiles=small.gate_tiles,
        down_tiles=small.down_tiles,
        setup=small.setup,
        prefetch=not (plain or V == "nopf"),
        small_chunks=True,
        tasks=True,
        attrs=None if (plain or V == "noattr") else L.ATTRS,
        wide=wide,
        **shape,
    )


if V:
    H.build_kernel = build_kernel

if __name__ == "__main__":
    import bench_mega_moe_gfx942 as bench

    print(f"[variant] DIAG_VARIANT={V!r}", flush=True)
    sys.argv[0] = bench.__file__
    bench.main()

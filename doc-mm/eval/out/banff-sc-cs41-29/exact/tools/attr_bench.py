"""Diagnostic: exact_bench.py's routings plus compile-attribute variants (DIAG_ATTR):
  hyb_pk     the hybrid kernel WITHOUT large_M's "-packed-fp32-ops" (packed FP32 VALU
             allowed, as in the main kernel)
  main_nopk  the main kernel WITH "-packed-fp32-ops" (as the hybrid kernel has it)
usage: DIAG_ATTR=... python3 /tmp/attr_bench.py <bench args>
"""

import os
import sys

sys.path.insert(0, "/tmp")
import exact_bench  # noqa: E402,F401  (routing patch)
from aiter.ops.flydsl.kernels.mega_moe_gfx942 import hybrid as _hybrid  # noqa: E402
from aiter.ops.flydsl.kernels.mega_moe_gfx942 import main as _main  # noqa: E402
from aiter.ops.flydsl.kernels.mega_moe_gfx942 import mega as _mega  # noqa: E402
from aiter.ops.flydsl.kernels.mega_moe_gfx942.large_m import mega as _large  # noqa

MODE = os.environ.get("DIAG_ATTR", "")


class _Proxy:
    def __init__(self, mod, **over):
        self._mod, self._over = mod, over

    def __getattr__(self, name):
        if name in self._over:
            return self._over[name]
        return getattr(self._mod, name)


if "hyb_pk" in MODE:
    _hybrid.large = _Proxy(_large, ATTRS=None)

if "main_nopk" in MODE:

    def _build_main(*, I, swiglu_limit=0.0, wide=False, bcm1=2, bcm2=2, **shape):
        m = _main.tasks(
            I=I, swiglu_limit=swiglu_limit, wide=wide, bcm1=bcm1, bcm2=bcm2, **shape
        )
        return _mega.mega_kernel(
            name=m.name + "_nopk",
            params=_main.PARAMS,
            shared=m.shared,
            block_m=_main.BLOCK_M,
            gate=m.gemm1,
            down=m.gemm2,
            gate_tiles=m.gate_tiles,
            down_tiles=m.down_tiles,
            setup=m.setup,
            small_chunks=True,
            wide=wide,
            attrs=_large.ATTRS,
            **shape,
        )

    _main.build_kernel = _build_main

if __name__ == "__main__":
    import bench_mega_moe_gfx942 as bench

    print(f"[attr] DIAG_ATTR={MODE}", flush=True)
    sys.argv[0] = bench.__file__
    bench.main()

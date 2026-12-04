"""Diagnostic only (not part of the eval scripts): bench_mega_moe_gfx942.py with the
hybrid kernel's main (128-row) tasks built with W cache modifiers DIAG_BCM1 / DIAG_BCM2
(default 0 / 1 = what the main path's mega_big_k uses past big_tokens; the hybrid path
always builds them with 2 / 2 = nt). The main and large_M kernels are untouched.
Applied at import so the spawned ranks (which import this file as __mp_main__) get it.
usage: python3 /tmp/diag_bench.py <bench args>
"""

import os
import sys

REPO = "/sgl-workspace/aiter"
sys.path.insert(0, os.path.join(REPO, "op_tests/multigpu_tests"))

from aiter.ops.flydsl.kernels.mega_moe_gfx942 import hybrid as _hybrid  # noqa: E402
from aiter.ops.flydsl.kernels.mega_moe_gfx942 import main as _main  # noqa: E402

BCM1 = int(os.environ.get("DIAG_BCM1", "0"))
BCM2 = int(os.environ.get("DIAG_BCM2", "1"))


def _tasks(**kw):
    kw.setdefault("bcm1", BCM1)
    kw.setdefault("bcm2", BCM2)
    print(f"[diag] hybrid main.tasks bcm1={kw['bcm1']} bcm2={kw['bcm2']}", flush=True)
    return _main.tasks(**kw)


class _MainProxy:
    tasks = staticmethod(_tasks)

    def __getattr__(self, name):
        return getattr(_main, name)


_hybrid.main = _MainProxy()

if __name__ == "__main__":
    import bench_mega_moe_gfx942 as bench

    print(f"[diag] hybrid main tasks bcm1={BCM1} bcm2={BCM2}", flush=True)
    sys.argv[0] = bench.__file__
    bench.main()

"""Diagnostic: exact_bench.py's routings + hybrid main tasks with W cache modifiers
DIAG_BCM1 / DIAG_BCM2 (default 0 / 1). usage: python3 /tmp/bcm_exact_bench.py ..."""

import os
import sys

sys.path.insert(0, "/tmp")
import exact_bench  # noqa: E402,F401  (routing patch)
from aiter.ops.flydsl.kernels.mega_moe_gfx942 import hybrid as _hybrid  # noqa: E402
from aiter.ops.flydsl.kernels.mega_moe_gfx942 import main as _main  # noqa: E402

BCM1 = int(os.environ.get("DIAG_BCM1", "0"))
BCM2 = int(os.environ.get("DIAG_BCM2", "1"))


def _tasks(**kw):
    kw.setdefault("bcm1", BCM1)
    kw.setdefault("bcm2", BCM2)
    return _main.tasks(**kw)


class _MainProxy:
    tasks = staticmethod(_tasks)

    def __getattr__(self, name):
        return getattr(_main, name)


_hybrid.main = _MainProxy()

if __name__ == "__main__":
    import bench_mega_moe_gfx942 as bench

    print(f"[bcm] hybrid main tasks bcm1={BCM1} bcm2={BCM2}", flush=True)
    sys.argv[0] = bench.__file__
    bench.main()

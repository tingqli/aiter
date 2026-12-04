"""Diagnostic: exact_bench.py's routings with the main tasks built with one row variant
(ROWV = DIAG_ROWV, default 128): a smaller main / hybrid kernel (code-size / i-cache
test). usage: DIAG_ROWV=128 python3 /tmp/rowv_bench.py <bench args>"""

import os
import sys

sys.path.insert(0, "/tmp")
import exact_bench  # noqa: E402,F401  (routing patch)
from aiter.ops.flydsl.kernels.mega_moe_gfx942 import main as _main  # noqa: E402

_main.ROWV = tuple(int(x) for x in os.environ.get("DIAG_ROWV", "128").split(","))

if __name__ == "__main__":
    import bench_mega_moe_gfx942 as bench

    print(f"[rowv] main ROWV={_main.ROWV}", flush=True)
    sys.argv[0] = bench.__file__
    bench.main()

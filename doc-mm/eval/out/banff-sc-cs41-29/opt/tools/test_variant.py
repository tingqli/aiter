"""test_mega_moe_gfx942.py with host knobs patched at import (spawned ranks too):
DIAG_CACHE_W=0 -> HYBRID_CACHE_W=(); DIAG_TAIL=a,b -> HYBRID_TAIL_MIN[304]=(a,b)."""
import os, sys
sys.path.insert(0, "/sgl-workspace/aiter/op_tests/multigpu_tests")
from aiter.ops.flydsl.kernels.mega_moe_gfx942 import host
if os.environ.get("DIAG_CACHE_W") == "0":
    host.HYBRID_CACHE_W = ()
if os.environ.get("DIAG_TAIL"):
    host.HYBRID_TAIL_MIN = {**host.HYBRID_TAIL_MIN, 304: tuple(int(x) for x in os.environ["DIAG_TAIL"].split(","))}
import test_mega_moe_gfx942 as t
if __name__ == "__main__":
    print("[variant]", host.HYBRID_CACHE_W, host.HYBRID_TAIL_MIN, flush=True)
    sys.argv[0] = t.__file__
    t.main()

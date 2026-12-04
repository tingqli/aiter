"""Diagnostic (not part of the eval): bench_mega_moe_gfx942.py with two synthetic
routings that give EVERY expert exactly R rows, R = floor(n * WORLD * TOPK / E) for a
case of n rows per rank (pick n = ceil(E * R / (WORLD * TOPK))); unused route slots
are -1 (no route).
  --routing exact   each expert's R rows come evenly from all ranks
  --routing local   each expert's R rows come from its own rank only (no P2P traffic:
                    dispatch and combine stay in local memory)
Other routings: unchanged. Applied at import so the spawned ranks (which import this
file as __mp_main__) get it. usage: python3 /tmp/exact_bench.py <bench args>
"""

import os
import sys

import torch

sys.path.insert(0, "/sgl-workspace/aiter/op_tests/multigpu_tests")
import bench_mega_moe_gfx942 as bench  # noqa: E402

_orig_dist_ids = bench._dist_ids


def _exact_ids(mode):
    def ids(layer, n, gen):
        W, E, K = bench.WORLD, bench.E, bench.TOPK
        el = E // W
        rank = torch.distributed.get_rank()
        R = n * W * K // E
        routes = []
        if mode == "exact":
            for e in range(E):
                routes += [e] * (R // W + (rank < R % W))
        elif mode == "src0":  # rank 0 sends every route: R = n * TOPK // E
            if rank == 0:
                for e in range(E):
                    routes += [e] * (n * K // E)
        else:  # local
            for e in range(rank * el, (rank + 1) * el):
                routes += [e] * R
        assert len(routes) <= n * K, (len(routes), n, K)
        # column-major fill: an expert's routes (at most n) land in distinct rows
        flat = torch.full((n * K,), -1, dtype=torch.int64)
        flat[: len(routes)] = torch.tensor(routes, dtype=torch.int64)
        return flat.view(K, n).T.contiguous().cuda()

    return ids


def _dist_ids(routing):
    if routing in ("exact", "local", "src0"):
        return _exact_ids(routing)
    return _orig_dist_ids(routing)


bench._dist_ids = _dist_ids

if __name__ == "__main__":
    print(f"[exact] routing patch active, argv={' '.join(sys.argv[1:])}", flush=True)
    sys.argv[0] = bench.__file__
    bench.main()

"""API-drift shims of the a8w4_tp overlay (dsv41_flash_sglang_mm942.py): lib/commits.py copies this file into
the overlay package as _shims.py and points the overlay's calls listed in the recipe's Shims(...) here.

Each function reproduces, on this recipe's aiter, the behaviour that aiter has at the overlay's source
(luocheng25/aiter luocheng/moe-a8w4-shared). From amdgpu_serving dsv4.1-flash/mh/repro/devenv/overlay_shims/a8w4_tp.py.
"""

import torch
import torch.nn.functional as F


def gemm_a8w8_bpreshuffle(XQ, WQ, x_scale, w_scale, bias=None, dtype=torch.bfloat16, *args, **kwargs):
    """At the ref, ``WQ`` may be a K-padded preshuffled weight [N, K_w >= K]: XQ is zero-padded to K_w and the GEMM
    runs at K_w (gemm_op_a8w8._gemm_a8w8_bpreshuffle_into). The base takes a single K, so the a8w4 split shared
    expert's Down (XQ [M, I_padded], WQ [H, I_padded rounded up to 128]) would read WQ with the wrong K."""
    import aiter

    k, w_k = XQ.shape[-1], WQ.shape[-1]
    if w_k > k:
        XQ = F.pad(XQ.contiguous(), (0, w_k - k), value=0)
    return aiter.gemm_a8w8_bpreshuffle(XQ, WQ, x_scale, w_scale, bias, dtype, *args, **kwargs)

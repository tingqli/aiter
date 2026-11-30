# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2026, Advanced Micro Devices, Inc. All rights reserved.
"""MegaMoeTPConfig of aiter/ops/flydsl/mega_moe_tp.py as at luocheng25/aiter 584564c585 (mega-tp-a8w4-shared-M3),
alone: MegaMoeTPGfx942 imports nothing else from that module. Its MegaMoeTP (gfx950) imports aiter modules this
tree's aiter lacks (aiter.ops.communication.SdmaComm), so the private copy keeps only the configuration
(amd-recipe stacks/dsv4.1/aiter-0001-mmtp-compat.patch).
"""

from __future__ import annotations

from dataclasses import dataclass

from aiter import ActivationType


@dataclass(frozen=True)
class MegaMoeTPConfig:
    rank: int
    world_size: int
    model_dim: int
    inter_dim: int
    experts: int
    topk: int
    # The largest batch of one forward, in local tokens (ag_rs: this rank's rows; ar: the
    # replicated rows / world_size): set it to the caller's largest step, e.g. a scheduler's
    # max_num_batched_tokens / world_size; larger batches must be split by the caller. It
    # does not change the speed of smaller batches; it sizes the buffers: beyond what the
    # small-batch engine holds (2048 local tokens on 256 CUs) the big-M path is set up, e.g.
    # M3 tp4 ~0.5 GiB per rank at 1024, ~0.8 at 2048, ~2.8 at 4096, ~4.8 at 8192.
    max_local_tokens: int
    activation: ActivationType = ActivationType.Silu
    beta: float | None = None
    linear_beta: float | None = None
    swiglu_limit: float | None = None
    comm_mode: str = "ag_rs"
    comm_dtype: str = "fp8"
    ar_gather: str = "auto"
    schedule: str = "dynamic"
    act_dtype: str = "fp4"
    lb_min: int | None = None
    lb_mt: int | str | None = None
    lb_mt_small: int | None = None
    lb_small_max: int | None = None
    lb_npp: int | None = None
    lb_q: int | None = None
    # the fused tail's norm: GemmaRMSNorm (scale 1 + w) or RMSNorm (w), and its eps
    tail_eps: float = 1e-6
    tail_gemma: bool = True
    # global tokens from which forward runs the big-M kernel (None: the batches the small
    # engine cannot hold, i.e. (its capacity + 1) * world_size; 0: never)
    bigm_min_tokens: int | None = None
    # max_local_tokens is an upper bound: without a big-M path, lowered to what the small
    # engine holds (MegaMoeTP.max_local_tokens) instead of raising
    fit_max_local: bool = False


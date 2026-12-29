# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2026, Advanced Micro Devices, Inc. All rights reserved.
"""The main path's tasks in the mega kernel: GEMM1 and GEMM2 of 128-row blocks on
``tasks.py`` (W streamed into VGPRs). gemm1(b, n) waits for arrived[b], writes a2
through and counts done[b]; gemm2(b, n) waits for done[b] = I / 128 and adds its rows
times the route weight into out[token] of the source rank with BF16 atomics (with
``combine_dedup``, a token's rows here first into its pool when it has several:
``mega.COUNT_SHIFT``).
"""

from types import SimpleNamespace

import flydsl.compiler as flyc
import flydsl.expr as fx
from flydsl.expr import const_expr, gpu, range_constexpr, rocdl
from flydsl.expr.typing import T
from flydsl.expr.typing import Vector as Vec

from .atomic import (
    _atomic_add_at,
    _atomic_xchg_at,
    _pk_add_bf16_at,
    lane0_add,
    spin_ge,
)
from .comm import SCHED_EXPECTED, layout
from .hw import LDS_BYTES_MAX, NO_PACKED_FP32, _u
from .mega import COUNT_SHIFT, DEDUP_POINTERS, POINTERS, kernel_params, mega_kernel
from .mem import (
    _global_base_ptr1,
    _rsrc_of,
    get_element_ptr,
    global_typed_ptr,
    lds_vec_load,
    raw_load,
)
from .tasks import NI, NW, act_name, gemm1_task, gemm2_task, task_context, task_thread

BLOCK_M = 128
ARB = 128  # A bytes per row per K tile (one 128-K group)
# row variants of a task (the smallest one its rows fit): every 16 rows, so that a
# block's MFMA work follows its rows (DeepSeek-V4.1-Flash, uniform routing, 256 to 1024
# rows per rank on MI300X: 1-13% faster than 32 / 64 / 128 rows)
ROWV = (16, 32, 48, 64, 80, 96, 112, 128)
NO = 256  # gemm2 out cols per task
PF = 2  # W prefetch depth (K tiles)
# The kernel's arguments: the W exponents (the tails of the scale tensors) last.
PARAMS = kernel_params(POINTERS + ["pW1Exp", "pW2Exp"])
DEDUP_PARAMS = kernel_params(POINTERS + ["pW1Exp", "pW2Exp"] + DEDUP_POINTERS)
# tasks.py's names of the arguments it reads (as i64 addresses)
_TASK_ARGS = {
    "w1": "pW1",
    "w1s": "pW1Scale",
    "w1e": "pW1Exp",
    "w2": "pW2",
    "w2s": "pW2Scale",
    "w2e": "pW2Exp",
    "a2": "pA2",
    "a2s": "pA2Scale",
}


def tasks(
    *,
    I,
    swiglu_limit=0.0,
    wide=False,
    bcm1=2,
    bcm2=2,
    split=False,
    a1_token=False,
    act="silu",
    situ=(1.0, 1.0),
    combine_dedup=False,
    dispatch_dedup=False,
    **shape,
):
    """The main path's GEMM tasks for inter dim I -> SimpleNamespace(name, shared,
    setup, gemm1, gemm2, gate_tiles, down_tiles) for ``mega_kernel``; ``shape``:
    ``mega_kernel``'s layer arguments (H, topk, e_local, token_shift, producers, lag,
    xcds, npes). ``bcm1`` / ``bcm2``: gemm1 / gemm2 W load cache modifier (2 = nt).
    ``wide``: receive rows or a2 of 2 GiB or more: A of both GEMMs and the a2 stores
    from a 64-bit base per block. ``split``: tasks.py's (the ratio tables' loads all
    before their stores). ``a1_token``: x has one scale per token (else per 128-K
    group). ``act`` / ``situ``: GEMM1's activation (tasks.task_context's).
    ``combine_dedup``: gemm2 pools a token's rows here (pool_flush).
    ``dispatch_dedup`` (with ``combine_dedup``): gemm1 reads a row's x and scales at
    its token's x slot (``mega``)."""
    H, topk, e_local, npes = shape["H"], shape["topk"], shape["e_local"], shape["npes"]
    token_shift = shape["token_shift"]
    BM = BLOCK_M
    NG, ND = I // NI, H // NO  # gemm1 / gemm2 tiles per block
    G1N, G2N = H // 128, I // 128  # 128-K scale groups of gemm1 / gemm2
    G1X = 1 if a1_token else G1N  # x scales per row
    # bytes: f32 ratio tables [G][BM] + fin [BM] after the A buffers
    RATIO = 2 * BM * ARB
    LDS_BYTES = max(RATIO + (G1N + 1) * BM * 4, RATIO + (G2N + 1) * BM * 4, BM * NO * 2)
    RPS = 64 * NW // 32  # gemm2 scatter rows per pass (32 lanes x 2 cols per row)
    TOKEN_MASK = (1 << token_shift) - 1
    # combine_dedup: a pool per (source rank, token), a counter per 64 of its columns;
    # pool_flush takes the pools of FLUSH_PASSES scatter passes at once
    TCAP, GROUPS, G = 1 << token_shift, H // 64, NO // 64
    FLUSH_PASSES = 2
    X_SLOTS = npes << token_shift  # dispatch_dedup: x rows of every rank's tokens
    assert combine_dedup or not dispatch_dedup
    ARRIVED = layout(e_local, npes)["ARRIVED"]
    assert H % 512 == 0 and I % NI == 0 and H % NO == 0
    assert LDS_BYTES <= LDS_BYTES_MAX, LDS_BYTES
    limit = float(swiglu_limit)

    @fx.struct
    class Shared:
        ab: fx.Array[fx.Int32, LDS_BYTES // 4, 16]

    def setup(lds):
        return task_context(
            lds.ab.ptr,
            H,
            I,
            e_local,
            BM,
            ARB,
            PF,
            NO,
            ROWV,
            limit,
            LDS_BYTES,
            ACT=act,
            SITU=situ,
        )

    def task(t, block):
        """(tasks.py's arguments, thread, valid rows, first row, rows_cap) of a task."""
        a = {k: fx.Int64(fx.ptrtoint(t.a[v])) for k, v in _TASK_ARGS.items()}
        n_valid = _u(t.a["pSched"][SCHED_EXPECTED + block])
        return a, task_thread(t.tid, t.lane, t.wave), n_valid, block * BM, t.rows_cap

    def next_ticket(t):
        """(slot, after_k): ``after_k`` takes this workgroup's next ticket
        (``t.prefetch_hook``) once the K loop is done, so that its atomic's latency
        hides under the epilogue; the slot keeps it past the row variants."""
        slot = fx.make_rmem_tensor(fx.make_layout(1, 1), fx.Int32)
        slot.store(Vec.filled(1, -1, fx.Int32))
        hook, holder = t.prefetch_hook()

        def after_k():
            hook()
            slot.store(Vec.from_elements([holder[-1]], fx.Int32))

        return slot, after_k

    @flyc.jit
    def gemm1(t, block, nb, e):
        a, th, n_valid, bx_m, rows_cap = task(t, block)
        ra = fx.Int64(fx.ptrtoint(t.a["pRecvA"]))

        def x_row(row):  # dispatch_dedup: a row's x slot; padding: past the end
            sid = t.a["pDownIds"][bx_m + fx.min(row, n_valid - 1)]
            return (row < n_valid).select(sid & (X_SLOTS - 1), fx.Int32(X_SLOTS))

        def row_base16(row):  # sorted rows of the block; padding: past the end
            if const_expr(dispatch_dedup):
                return x_row(row) * (H // 16)
            if const_expr(wide):  # A's descriptor starts at the block
                return (row < n_valid).select(row * (H // 16), fx.Int32(BM * (H // 16)))
            return (row < n_valid).select(
                (bx_m + row) * (H // 16), rows_cap * (H // 16)
            )

        def srow_of(rr):  # a padding row's scales read past the end: 0
            if const_expr(dispatch_dedup):
                return x_row(rr) * G1X
            return (rr < n_valid).select((bx_m + rr) * G1X, rows_cap * G1X)

        def wait():  # every route of the block arrived
            if t.wave == 0:
                ws = fx.Int64(fx.ptrtoint(t.a["pWs"]))
                spin_ge(ws + fx.Int64((ARRIVED + block) * 4), n_valid, "one-as")
            gpu.barrier()

        def done():
            done_at = (SCHED_EXPECTED + t.a["num_blocks"] + block) * 4
            lane0_add(t.lane, t.sched + fx.Int64(done_at), 1)

        def a_src():
            if const_expr(dispatch_dedup):
                return ra, fx.Int64(X_SLOTS * H)
            return (
                (ra + fx.Int64(bx_m) * H if wide else ra),
                (fx.Int64(BM * H) if wide else fx.Int64(rows_cap) * H),
            )

        def scale_src():
            base = fx.Int64(fx.ptrtoint(t.a["pRecvScale"]))
            if const_expr(dispatch_dedup):
                return base, fx.Int64(X_SLOTS * G1X * 4)
            return base, fx.Int64(rows_cap) * (G1X * 4)

        taken, after_k = next_ticket(t)
        gemm1_task(
            t.state,
            a,
            e,
            n_valid,
            nb,
            bx_m,
            th,
            bcm=bcm1,
            a_src=a_src,
            row_base16=row_base16,
            scale_src=scale_src,
            srow_of=srow_of,
            wait=wait,
            split=split,
            done=done,
            wide=wide,
            after_k=after_k,
            per_row=a1_token,
        )
        return fx.Int32(taken.load()[0])

    @flyc.jit
    def gemm2(t, block, nb, e):
        a, th, n_valid, bx_m, rows_cap = task(t, block)
        tx = t.tid

        def row_base16(row):
            if const_expr(wide):  # A's descriptor starts at the block
                return row * (I // 16)
            return (bx_m + row) * (I // 16)

        def wait():  # every gemm1 task of the block done
            if t.wave == 0:
                done_at = (SCHED_EXPECTED + t.a["num_blocks"] + block) * 4
                spin_ge(t.sched + fx.Int64(done_at), NG, "agent-one-as")
            gpu.barrier()

        def weights(R, data, mi):
            """the route weights of this lane's rows (L//16)*4 + v of block mi."""
            row = bx_m + fx.Int32(mi * 16) + th[3] * 4
            rsrc = _rsrc_of(t.a["pRecvW"], rows_cap * 4)
            w = Vec(raw_load(T.vec(4, T.f32), rsrc, row * 4))
            return [w[v] for v in range(4)]

        def scatter(R, data):
            """rows of the bf16 LDS tile [R, NO] -> BF16x2 atomics into out[token] of
            the route's source rank (128 B per row per pass); with ``combine_dedup`` a
            row of another rank's token with more routes here into the token's pool
            instead (pool_flush then adds each pool once)."""
            tab = global_typed_ptr(fx.ptrtoint(t.a["pOutTable"]), T.i64, align=8)
            rid = t.a["pDownIds"]
            cs = (tx % 32) * 2
            rows = []
            for p in range_constexpr(-(-R // RPS)):
                rib = p * RPS + tx // 32
                sid = fx.Int32(rid[bx_m + fx.min(rib, fx.Int32(R - 1))])
                ok = (rib < R) & (rib < n_valid) & (sid >= 0)
                rank = ok.select((sid >> token_shift) & (npes - 1), fx.Int32(0))
                row_addr = (
                    fx.Int64(tab[rank])
                    + fx.Int64(sid & TOKEN_MASK) * (H * 2)
                    + fx.Int64((nb * NO + cs) * 2)
                )
                if const_expr(combine_dedup):
                    routes_here = ((sid >> COUNT_SHIFT) & 15) + 1
                    pooled = ok & (rank != t.a["me"]) & (routes_here > 1)
                    direct = ok & ((rank == t.a["me"]) | (routes_here == 1))
                    pool = rank * TCAP + (sid & TOKEN_MASK)
                    pool_addr = (
                        fx.Int64(fx.ptrtoint(t.a["pAcc"]))
                        + fx.Int64(pool) * (H * 2)
                        + fx.Int64((nb * NO + cs) * 2)
                    )
                    rows.append(
                        (rib, pool_addr, direct, (row_addr, pooled, pool, routes_here))
                    )
                else:
                    rows.append((rib, row_addr, ok, None))

            def add_row(rib, base):
                """This lane's 2 columns of each 64 of tile row ``rib`` into
                ``base``."""
                for s in range_constexpr(NO // 64):
                    pk = lds_vec_load(
                        t.state.lds_i32,
                        (rib * NO + cs + s * 64) * 2,
                        Vec.make_type(2, fx.BFloat16),
                        fx.BFloat16,
                        align=4,
                    )
                    # Agent scope though out may be another rank's: out is in the MORI
                    # heap, mapped uncached, so the add runs at the owning GPU's memory
                    # whatever the scope, and finish's flags (after this kernel
                    # completes) order it before out is read. At system scope LLVM
                    # expands this packed BF16 add into a compare-and-swap loop
                    # (gfx942, FlyDSL 0.5.5: 96 atomics -> 116 cmpswap with waits, +8%
                    # instructions).
                    fx.atomic_add(
                        get_element_ptr(_global_base_ptr1(base), s * 128),
                        pk,
                        syncscope="agent",
                    )

            if const_expr(not combine_dedup):
                for rib, row_addr, ok, _ in rows:
                    if ok:
                        add_row(rib, row_addr)
            else:
                # the pooled rows first: the one wait (before their counts) then
                # covers local adds only; the rows into out directly last, not waited
                for rib, pool_addr, _, (_, pooled, _, _) in rows:
                    if pooled:
                        add_row(rib, pool_addr)
                pool_flush(rows)
                for rib, _, direct, (row_addr, _, _, _) in rows:
                    if direct:
                        add_row(rib, row_addr)

        def pool_flush(rows):
            """Per pooled row and 64 columns, count this route's add in; the last of
            the token's routes here takes the pool (leaving it 0) and adds it into the
            source's out. Atomics only, at agent scope: the pools are local memory,
            mapped MTYPE_RW, whose L2 lines probes keep coherent. Three round trips: the
            adds, every count at once, the takes of FLUSH_PASSES passes at once."""
            rocdl.s_waitcnt(vmcnt=0)
            lane = tx % 64
            group = tx % 32  # lane g < G of a row's 32: the counter of its g-th 64
            cnt = fx.Int64(fx.ptrtoint(t.a["pAccCnt"]))

            def counter(pool):
                return cnt + fx.Int64(pool * GROUPS + nb * G + group) * 4

            seen = []
            for _, _, _, (_, pooled, pool, _) in rows:
                v = fx.Int32(-1)
                if pooled & (group < G):
                    v = _atomic_add_at(counter(pool), 1, "agent-one-as")
                seen.append(v)
            for first in range_constexpr(0, len(rows), FLUSH_PASSES):
                batch = list(
                    zip(
                        rows[first : first + FLUSH_PASSES],
                        seen[first : first + FLUSH_PASSES],
                    )
                )
                taken = []
                for (_, pool_addr, _, (row_addr, pooled, _, routes_here)), v in batch:
                    for s in range_constexpr(G):
                        last = pooled & (
                            fx.Int32(fx.gpu.shuffle_idx(v, (lane & 32) | s, 64))
                            == routes_here - 1
                        )
                        pair = fx.Int32(0)
                        if last:
                            pair = _atomic_xchg_at(
                                pool_addr + s * 128, 0, "agent-one-as"
                            )
                        taken.append((last, row_addr + s * 128, pair))
                for last, addr, pair in taken:
                    if last:
                        _pk_add_bf16_at(addr, pair)
                for (_, _, _, (_, pooled, pool, routes_here)), v in batch:
                    if pooled & (group < G) & (v == routes_here - 1):
                        _atomic_xchg_at(counter(pool), 0, "agent-one-as")

        taken, after_k = next_ticket(t)
        gemm2_task(
            t.state,
            a,
            e,
            n_valid,
            nb,
            bx_m,
            th,
            bcm=bcm2,
            a_src=lambda: (
                (a["a2"] + fx.Int64(bx_m) * I if wide else a["a2"]),
                (fx.Int64(BM * I) if wide else fx.Int64(rows_cap) * I),
            ),
            row_base16=row_base16,
            a2s_bytes=lambda: fx.Int64(rows_cap) * (G2N * 4),
            before=lambda R: None,
            wait=wait,
            split=split,
            weights=weights,
            scatter=scatter,
            raw_scales=True,
            after_k=after_k,
        )
        return fx.Int32(taken.load()[0])

    return SimpleNamespace(
        name=(
            f"a8w4_megamoe_ep_h{H}_i{I}_k{topk}_e{e_local}_t{token_shift}"
            f"_p{shape['producers']}_l{shape['lag']}_r{'x'.join(map(str, ROWV))}"
            f"_ni{NI}_no{NO}_pf{PF}"
            + ("" if (bcm1, bcm2) == (2, 2) else f"_bcm{bcm1}{bcm2}")
            + (f"_lim{limit:g}".replace(".", "p") if limit else "")
            + act_name(act, situ)
            + f"_x{shape['xcds']}_n{npes}"
            + ("_wide" if wide else "")
            + ("_a1t" if a1_token else "")
            + ("_dd" if dispatch_dedup else "_cd" if combine_dedup else "")
        ),
        shared=Shared,
        setup=setup,
        gemm1=gemm1,
        gemm2=gemm2,
        gate_tiles=NG,
        down_tiles=ND,
    )


def build_kernel(
    *,
    I,
    swiglu_limit=0.0,
    wide=False,
    bcm1=2,
    bcm2=2,
    a1_token=False,
    act="silu",
    situ=(1.0, 1.0),
    combine_dedup=False,
    dispatch_dedup=False,
    **shape,
):
    """The main path's mega kernel launcher (``tasks``' arguments)."""
    # split ratio loads: DeepSeek-V4.1-Flash, uniform routing, 256 to 1024 rows per
    # rank on MI300X, 0.2-1.5% faster (EP4 and EP8); the hybrid kernel's main tasks
    # keep them pass by pass (split: 2-3 VGPRs spilled).
    m = tasks(
        I=I,
        swiglu_limit=swiglu_limit,
        wide=wide,
        bcm1=bcm1,
        bcm2=bcm2,
        split=True,
        a1_token=a1_token,
        act=act,
        situ=situ,
        combine_dedup=combine_dedup,
        dispatch_dedup=dispatch_dedup,
        **shape,
    )
    return mega_kernel(
        name=m.name,
        params=DEDUP_PARAMS if combine_dedup else PARAMS,
        shared=m.shared,
        block_m=BLOCK_M,
        gate=m.gemm1,
        down=m.gemm2,
        gate_tiles=m.gate_tiles,
        down_tiles=m.down_tiles,
        setup=m.setup,
        prefetch=True,
        small_chunks=True,
        attrs=NO_PACKED_FP32,
        wide=wide,
        a1_token=a1_token,
        combine_dedup=combine_dedup,
        dispatch_dedup=dispatch_dedup,
        **shape,
    )

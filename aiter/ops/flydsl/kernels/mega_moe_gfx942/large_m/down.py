# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2026, Advanced Micro Devices, Inc. All rights reserved.

"""large_M's Down task: 256 sorted rows of a2 x 256 hidden columns of one expert, each
row times its routing weight added into its token's row of the source rank's out [Tcap,
H] (BF16) with global_atomic_pk_add_bf16; each wave transposes its tile through LDS so
that one atomic covers two rows x 128 contiguous bytes.
"""

import functools
from types import SimpleNamespace

import flydsl.compiler as flyc
import flydsl.expr as fx
from flydsl._mlir import ir
from flydsl._mlir.dialects import llvm
from flydsl.expr import const_expr, range_constexpr, rocdl
from flydsl.expr.typing import T
from flydsl.expr.typing import Vector as Vec

from ..atomic import _atomic_add_at, _atomic_xchg_at
from ..hw import _u as _uniform
from ..mega import COUNT_SHIFT
from ..mem import _global_base_ptr1, _load_i32, _rsrc_of, get_element_ptr, raw_load
from .kloop import (
    M_SLICES,
    N_SLICES,
    OOB_OFFSET,
    PACKET_ROWS,
    SORT_BLOCK_M,
    acc_index,
    k_loop,
    lds_addresses,
    slice_rows,
    sorted_ids,
    threads,
)
from .util import fd2_channel_factors, fd2_lane_offsets, pack_bf16x2_rne

TILE_N = 256
# Atomic epilogue transpose tile per wave: 16 rows x 32 dwords; a 34-dword pitch keeps
# writes and reads conflict free.
TRANSPOSE_PITCH = 34


@functools.cache
def down_task_emitter(
    hidden_dim, inter_dim, topk, e_local, remote_token_shift, wide=False, npes=0
):
    """One Down task -> SimpleNamespace(n_tiles, emit); emit(lds, pA, pB, pOut, pScaleA,
    pScaleB, pSortedIds, pSortedWeights, num_tokens, rows_cap, row0, n_tile, expert,
    tid, epilog_hook, rows, pools) runs N tile ``n_tile`` of the 256-row block from
    sorted row ``row0`` on (of ``rows_cap``). pOut: the ranks' out bases; a sorted ID
    holds its source rank above bit remote_token_shift. ``rows``: the block's valid rows.
    ``wide``: pA (a2) of 2 GiB or more, from a 64-bit base per block. ``npes`` (the
    combine dedup, ``main.tasks``' pool_flush on this tile): a row of another rank's
    token goes into the token's pool here (``pools``: pAcc, pAccCnt, me), the token's
    routes here (the sorted ID's count) counted per row and 64 columns; the last takes
    the pool and adds it into the source's out.
    """
    assert remote_token_shift > 0
    H, K = hidden_dim, inter_dim
    KB = K // 128
    n_tiles = H // TILE_N
    # 64-column groups of a wave: one LDS transpose each.
    col_groups = N_SLICES // 4
    wave_bytes = N_SLICES * 32
    dedup = npes > 0
    # the combine dedup: a counter per pool row and 64 columns, a wave's 64 columns
    assert not dedup or col_groups == 1, col_groups
    x_slots = npes << remote_token_shift

    @flyc.jit
    def emit_task(
        lds,
        pA,
        pB,
        pOut,
        pScaleA,
        pScaleB,
        pSortedIds,
        pSortedWeights,
        num_tokens,
        rows_cap,
        row0,
        n_tile,
        expert,
        tid,
        epilog_hook,
        rows,
        pools=None,
    ):
        lane, wave, group, wave_m, wave_n = threads(tid)
        route_ids, decode = sorted_ids(
            pSortedIds,
            rows_cap,
            row0,
            num_tokens,
            topk,
            **({"token_mask": x_slots - 1} if dedup else {}),
        )
        weight_rsrc = _rsrc_of(pSortedWeights, rows_cap * 4)
        a2_rows = rows_cap
        # M slice j covers block rows lane_rows[j].
        lane_rows = [row + lane % 16 for row in slice_rows(wave_m)]
        copy_row, copy_col = tid // 8, tid % 8  # this thread's A copy (with + 64 p)
        a_offsets, sa_offsets = [], []
        copy_rows = [copy_row + p * PACKET_ROWS for p in range_constexpr(4)]
        for row, fused in zip(copy_rows, route_ids(copy_rows)):
            _, a_valid = decode(fused)
            a_row = row if wide else row0 + row
            a_offsets.append(
                a_valid.select(a_row * K + copy_col * 16, fx.Int32(OOB_OFFSET))
            )
        for row, fused in zip(lane_rows, route_ids(lane_rows)):
            _, sa_valid = decode(fused)
            sa_row = row0 + row
            sa_offsets.append(sa_valid.select(sa_row * 4, fx.Int32(OOB_OFFSET)))

        if const_expr(wide):
            # a2 from the block's first row on (pA holds i32 words)
            a_row0 = fx.Int64(row0)
            a_rsrc = _rsrc_of(pA + a_row0 * (K // 4), SORT_BLOCK_M * K)
        else:
            a_rsrc = _rsrc_of(pA, a2_rows * K)
        scale_a_rsrc = _rsrc_of(pScaleA, a2_rows * (KB * 4))
        w_dwords = H * K // 8
        b_rsrc = _rsrc_of(
            pB
            + (
                fx.Int64(expert) * w_dwords
                + fx.Int64(n_tile) * (TILE_N * w_dwords // H)
            ),
            TILE_N * (K // 2),
        )
        # B packet q: 16-row group loader * 4 + q (wave n's N slices are its contiguous
        # columns): its wave-uniform W offset and its 32-row pair's scale dword
        loader = wave // 2
        fd2_voffsets = fd2_lane_offsets(wave, lane)
        loader_s = _uniform(loader)
        groups = [loader_s * 4 + q for q in range_constexpr(4)]
        w_soffsets = [g * 16 * (K // 2) for g in groups]
        # scale dwords from the task's first 32-row pair on
        sb_rsrc = _rsrc_of(
            pScaleB
            + (fx.Int64(expert) * H + fx.Int64(n_tile) * TILE_N) // 32 * (K // 4),
            TILE_N * K // 32,
        )
        s_soffsets = [g // 2 * K for g in groups]
        b_parity = [g % 2 for g in groups]
        addresses = lds_addresses(tid, lane, wave, wave_m, wave_n)
        accum, finish = k_loop(
            lds,
            K,
            group,
            addresses,
            a_rsrc,
            a_offsets,
            scale_a_rsrc,
            sa_offsets,
            a2_rows,
            b_rsrc,
            sb_rsrc,
            fd2_voffsets,
            w_soffsets,
            s_soffsets,
            b_parity,
            rows,
        )
        # after the K loop, which has no register left, and before the epilogue's asm
        # atomics, which LLVM's vmcnt waits do not count
        factors = fd2_channel_factors(
            pScaleB,
            rows=e_local * H,
            K=K,
            first_columns=[
                expert * H
                + n_tile * TILE_N
                + (wave_n * 4 + n_slice) * 16
                + lane // 16 * 4
                for n_slice in range_constexpr(N_SLICES)
            ],
        )
        epilog_hook()

        def weighted_words(m_slice, n_slice, weight):
            """BF16 of routing weight * this lane's 4 columns (row lane % 16)."""
            values = Vec(accum[None, acc_index(m_slice, n_slice)].load())
            return pack_bf16x2_rne(
                [
                    values[element] * (weight * factors[n_slice][element])
                    for element in range_constexpr(4)
                ]
            )

        # Output rows are reloaded here so the loads overlap the drain.
        out_ids = route_ids(lane_rows)
        weights = [
            fx.Float32(raw_load(T.f32, weight_rsrc, (row0 + row) * 4))
            for row in lane_rows
        ]

        def table_base(table_rsrc, rank_offset):
            return (
                fx.Uint64(fx.Uint32(_load_i32(table_rsrc, rank_offset + 4))) << 32
            ) | fx.Uint64(fx.Uint32(_load_i32(table_rsrc, rank_offset)))

        if const_expr(dedup):
            acc_base = fx.Int64(fx.ptrtoint(pools[0]))
        token_offsets = []
        row_lo, row_hi = [], []
        for fused in out_ids:
            out_token, out_valid = decode(fused)
            # 64-bit base of the token's row in its rank's out (-1: invalid row).
            table_rsrc = _rsrc_of(pOut, 64 * 8)
            rank_offset = out_valid.select(
                (out_token >> remote_token_shift) * 8, fx.Int32(OOB_OFFSET)
            )
            base = table_base(table_rsrc, rank_offset)
            address = base + fx.Uint64(
                fx.Uint32((out_token & ((1 << remote_token_shift) - 1)) * (H * 2))
            )
            if const_expr(dedup):
                # another rank's token: the adds go into its pool here (row: its x slot)
                remote = out_valid & ((out_token >> remote_token_shift) != pools[2])
                pool = fx.Uint64(acc_base) + fx.Uint64(fx.Uint32(out_token)) * (H * 2)
                address = remote.select(pool, address)
            row_lo.append(fx.Int32(fx.Uint32(address)))
            row_hi.append(fx.Int32(fx.Uint32(address >> 32)))
            token_offsets.append(out_valid.select(fx.Int32(0), fx.Int32(-1)))
        transpose = wave * (16 * TRANSPOSE_PITCH)
        write_base = transpose + lane % 16 * TRANSPOSE_PITCH + lane // 16 * 2
        read_base = transpose + lane // 32 * TRANSPOSE_PITCH + lane % 32
        column_base = n_tile * (TILE_N * 2) + wave_n * wave_bytes + lane % 32 * 4

        def flush():
            """dedup, after the adds (another rank's token's rows into its pool): per
            pooled row of this wave's 64 columns count this route's add in (a token with
            one route here: none), and if it was the token's last route here take each
            lane's pool pair and add it into the source's out. The row ids and the
            ranks' out bases are loaded again here, not held through the K loop's drain;
            the takes run a slice ahead of their adds, which LLVM sees, so that their
            waits do not wait for the adds into other ranks' memory."""
            table_rsrc = _rsrc_of(pOut, 64 * 8)
            # lane r < npes: rank r's out base
            rank_lo = _load_i32(table_rsrc, (lane & (npes - 1)) * 8)
            rank_hi = _load_i32(table_rsrc, (lane & (npes - 1)) * 8 + 4)
            ids = route_ids(lane_rows)
            rocdl.s_waitcnt(vmcnt=0)  # and the pool adds landed (asm: LLVM counts none)
            cnt_base = fx.Int64(fx.ptrtoint(pools[1]))
            group_col = n_tile * (TILE_N // 64) + wave_n
            quarter = lane // 16

            def pool_of(fused):
                """the row's pool (its token's x slot) if another rank's, else -1."""
                token, valid = decode(fused)
                remote = valid & ((token >> remote_token_shift) != pools[2])
                return remote.select(token, fx.Int32(-1))

            # a lane per row (lane % 16 of slice 4h + lane // 16): the counts
            lasts, resets = [], []
            for h in range_constexpr(M_SLICES // 4):
                fused = ids[4 * h + 3]
                for s in range_constexpr(2, -1, -1):
                    fused = (quarter == s).select(ids[4 * h + s], fused)
                pool = pool_of(fused)
                cnt = ((fused >> COUNT_SHIFT) & 15) + 1
                counted = (pool >= 0) & (cnt > 1)
                counter = cnt_base + fx.Int64(pool * (H // 64) + group_col) * 4
                old = fx.Int32(-1)
                if counted:
                    old = _atomic_add_at(counter, 1, "agent-one-as")
                done = old == cnt - 1
                last = (pool >= 0) & ((cnt == 1) | done)
                lasts.append(last.select(fx.Int32(1), fx.Int32(0)))
                resets.append((counted & done, counter))

            def take(j):
                """slice j's last rows' pool pairs (lanes 0-31 row 2i, 32-63 row 2i + 1
                of pair i) -> [(last, row's down id, pair)]."""
                taken = []
                for i in range_constexpr(8):
                    row = 2 * i + lane // 32
                    src = (j % 4) * 16 + row
                    last = fx.Int32(fx.gpu.shuffle_idx(lasts[j // 4], src, 64)) != 0
                    fused = fx.Int32(fx.gpu.shuffle_idx(ids[j], row, 64))
                    pair = fx.Int32(0)
                    if last:
                        at = (
                            acc_base
                            + fx.Int64(pool_of(fused)) * (H * 2)
                            + fx.Int64(column_base)
                        )
                        pair = _atomic_xchg_at(at, 0, "agent-one-as")
                    taken.append((last, fused, pair))
                return taken

            def push(taken):
                for last, fused, pair in taken:
                    # the source's out base before the branch: a bpermute reads 0
                    # from an inactive lane
                    token, _ = decode(fused)
                    rank = (token >> remote_token_shift) & (npes - 1)
                    lo = fx.Uint32(fx.gpu.shuffle_idx(rank_lo, rank, 64))
                    hi = fx.Uint32(fx.gpu.shuffle_idx(rank_hi, rank, 64))
                    if last:
                        local = token & ((1 << remote_token_shift) - 1)
                        address = (
                            fx.Int64((fx.Uint64(hi) << 32) | fx.Uint64(lo))
                            + fx.Int64(local) * (H * 2)
                            + fx.Int64(column_base)
                        )
                        fx.atomic_add(
                            get_element_ptr(_global_base_ptr1(address), 0),
                            Vec.from_elements([pair], fx.Int32).bitcast(fx.BFloat16),
                            syncscope="agent",
                        )

            ahead = take(0)
            for j in range_constexpr(1, M_SLICES):
                taken = take(j)
                push(ahead)
                ahead = taken
            push(ahead)
            for reset, counter in resets:
                if reset:
                    _atomic_xchg_at(counter, 0, "agent-one-as")

        finish()
        # LLVM does not count the asm atomics: retire every load first so no later vmcnt
        # wait covers them.
        rocdl.s_waitcnt(vmcnt=0)
        for j in range_constexpr(M_SLICES):
            # Atomic i covers rows 2i (lanes 0-31) and 2i + 1 (lanes 32-63) of slice j.
            row_offsets = [
                fx.Int32(fx.gpu.shuffle_idx(token_offsets[j], lane // 32 + 2 * i, 64))
                for i in range_constexpr(8)
            ]
            row_addresses = []
            for i in range_constexpr(8):
                source = lane // 32 + 2 * i
                lo = fx.Uint32(fx.gpu.shuffle_idx(row_lo[j], source, 64))
                hi = fx.Uint32(fx.gpu.shuffle_idx(row_hi[j], source, 64))
                row_addresses.append(
                    ((fx.Uint64(hi) << 32) | fx.Uint64(lo))
                    + fx.Uint64(fx.Uint32(column_base))
                )
            for c in range_constexpr(col_groups):
                for n_local in range_constexpr(4):
                    (lds.ab.ptr + (write_base + n_local * 8)).store(
                        Vec.from_elements(
                            weighted_words(j, c * 4 + n_local, weights[j]), fx.Int32
                        )
                    )
                # One opaque copy of all 8 LDS reads: one wait, and LLVM cannot sink a
                # read into its atomic's branch (which serializes 8 LDS round trips).
                # Raw asm: FlyDSL 0.5.3 has no stable opaque value; without it the
                # kernel has 125 more instructions (gfx942 compile-only probe).
                reads = [
                    lds.ab[read_base + 2 * i * TRANSPOSE_PITCH].ir_value()
                    for i in range_constexpr(8)
                ]
                copies = llvm.inline_asm(
                    ir.Type.parse("!llvm.struct<(" + ", ".join(["i32"] * 8) + ")>"),
                    reads,
                    "",
                    ",".join(["=v"] * 8 + [str(i) for i in range(8)]),
                    has_side_effects=True,
                )
                for i in range_constexpr(8):
                    value = fx.Int32(llvm.extractvalue(T.i32, copies, [i]))
                    if row_offsets[i] >= 0:
                        # Raw asm: the rows are 64-bit addresses on 8 ranks, one per
                        # lane, so no wave-uniform buffer resource
                        # (fx.rocdl.BufferAtomicPkAdd) covers them, and fx.atomic_add on
                        # a <2 x bf16> pointer fails an alignment assertion in FlyDSL
                        # 0.5.3 (compile-only probe). No sc1 (agent scope), as main.py's
                        # combine: out is in the uncached MORI heap.
                        llvm.inline_asm(
                            None,
                            [
                                (row_addresses[i] + fx.Uint64(c * 128)).ir_value(),
                                value.ir_value(),
                            ],
                            "global_atomic_pk_add_bf16 $0, $1, off",
                            "v,v",
                            has_side_effects=True,
                        )
        if const_expr(dedup):
            flush()

    return SimpleNamespace(n_tiles=n_tiles, emit=emit_task)

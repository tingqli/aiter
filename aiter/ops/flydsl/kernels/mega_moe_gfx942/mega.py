# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2026, Advanced Micro Devices, Inc. All rights reserved.
"""The persistent mega kernel of the main and hybrid paths: dispatch, GEMM1 and GEMM2
(with the combine) in one launch. Workgroups take tickets from 8 per-XCD queues, each an
eighth of the blocks: first producers (P2P-write this rank's routes in the plan's send
order, then add each to arrived[block] on its destination), then units of GEMM1(pair u)
and GEMM2(pair u - lag). A task waits only for lower tickets of its queue or producers,
which never wait, so the grid needs no co-residency. ``main.py`` and
``large_m/tasks.py`` supply the GEMM tasks (the hybrid path both).
"""

from types import SimpleNamespace

import flydsl.expr as fx
from flydsl.expr import const_expr, gpu, range_constexpr, rocdl
from flydsl.expr import math as fmath
from flydsl.expr.typing import T
from flydsl.expr.typing import Vector as Vec

from .atomic import (
    _atomic_add_at,
    _home_queue,
    _latomic_add,
    lane0_add,
    load_i32_global_agent,
)
from .comm import (
    QUEUES,
    SCHED_EXPECTED,
    SCHED_QEND,
    SCHED_TASKS,
    TASK_EXPERT_SHIFT,
    _valid_expert,
    layout,
    row_bits,
)
from .hw import _opaque_tx, _readlane, kernel_launcher, reload_kernargs
from .hw import _u as _uniform
from .mem import (
    _load_i32,
    _raw,
    _rsrc_of,
    _store,
    buffer_rsrc_at,
    raw_load,
    raw_store,
)

# Routes per producer wave between two signals.
CHUNK = 8
# sc0 nt sc1: written through, so a vmcnt wait covers visibility before the signal.
P2P_AUX = 19
# Past every descriptor used here; stays out of range after adding a tile-local offset.
OOB_OFFSET = 0x7FFF0000
# The combine dedup (``combine_dedup``): a receive row's down id holds, in bits
# [COUNT_SHIFT, COUNT_SHIFT + 4), how many of its token's routes the receiving rank
# has, less one. When it has several of another rank's token, its GEMM2 adds their
# rows into its pool row of the token (pAcc), counted per 64 columns (pAccCnt), and the
# last one adds the pool into the source's out once. Its arguments after the engine's.
COUNT_SHIFT = 20
DEDUP_POINTERS = ["pTopkIds", "pAcc", "pAccCnt"]
# The dispatch dedup (``dispatch_dedup``, with the combine dedup): a token's x row and
# scales go once to each rank that has routes of it, to its x slot there, receive row
# source << token_shift | token (the down id's low bits), which GEMM1 reads. Of the
# token's routes to a rank, the first in send order (the plan's route table) sends
# them, the down id and weight of every one of them, and then counts each in.
# The kernel's arguments every engine has (each lists them in its kernarg order).
POINTERS = (
    ["pRecvA", "pW1", "pA2", "pA2Scale", "pRecvScale", "pW1Scale", "pW2", "pW2Scale"]
    + ["pDownIds", "pRecvW", "pOutTable", "pExpertIds", "pNumValid", "pSched", "pWs"]
    + ["pX", "pXScale", "pTopkW", "pSendRoute", "pSendInfo", "pPeerA", "pPeerScale"]
    + ["pPeerIds", "pPeerW", "pPeerWs"]
)
SCALARS = ("num_routes", "num_tokens", "me", "num_blocks")


def kernel_params(pointers):
    """The kernel's arguments in kernarg order: ``pointers``, then the i32 scalars."""
    return tuple((n, fx.Pointer) for n in pointers) + tuple(
        (n, fx.Int32) for n in SCALARS
    )


def mega_grid(H, I, s_cap, block_m, producers):
    """Workgroups covering every task (each queue may add one empty pair partner)."""
    return producers + (H // 256 + I // 128) * (s_cap // block_m + QUEUES)


def mega_kernel(
    *,
    name,
    params,
    shared,
    block_m,
    gate,
    down,
    gate_tiles,
    down_tiles,
    H,
    topk,
    e_local,
    token_shift,
    producers,
    lag,
    xcds,
    npes,
    wide,
    setup=None,
    prefetch=False,
    small_chunks=False,
    tasks=False,
    attrs=None,
    a1_token=False,
    combine_dedup=False,
    dispatch_dedup=False,
):
    """The mega kernel's launcher (512 threads per workgroup, about one per CU).
    ``shared``: the LDS struct, whose i32 array ``ab`` words 0 .. 4 the ticket scan and
    the producers use between tasks. ``gate(t, block, tile, expert)`` / ``down``: the
    GEMM1 / GEMM2 task of a tile (``gate_tiles`` / ``down_tiles`` per block), ``t`` its
    arguments ``a``, ``tid`` / ``lane`` / ``wave``, ``lds``, ``sched``, ``rows_cap``,
    ``state`` (``setup(lds)``) and ``prefetch_hook()``; a task returns the ticket it
    took in its epilogue (-1: none). ``wide``: receive rows or a2 past 2 GiB.
    ``tasks`` (hybrid): a queue runs the tasks of sched's task list (``comm``) and
    ``block`` is a task (its first block * 2 + large), ``expert`` its first block's.
    ``a1_token``: x has one scale per token (else one per 128 columns).
    ``combine_dedup``: the producers write each route's count field (COUNT_SHIFT).
    ``dispatch_dedup`` (with ``combine_dedup``): they send x once per token and rank.
    """
    # A closure value: FlyDSL's cache key holds closure scalars but not the module
    # globals that nested functions read.
    info_row_bits = row_bits(npes * e_local, wide)
    ARRIVED = layout(e_local, npes)["ARRIVED"]
    unit = gate_tiles + down_tiles
    topk_shift = topk.bit_length() - 1
    topk_pow2 = 1 << topk_shift == topk
    e_shift = e_local.bit_length() - 1
    e_pow2 = 1 << e_shift == e_local
    assert 0 < topk <= 16 and H % 512 == 0 and H // 128 * 4 <= 16 * 64
    # the count field above the source rank's bits and below the slot's (bit 24)
    assert not combine_dedup or token_shift + (npes - 1).bit_length() <= COUNT_SHIFT
    assert combine_dedup or not dispatch_dedup
    x_slots = npes << token_shift  # dispatch_dedup: x rows of every rank's tokens
    assert not dispatch_dedup or x_slots * H <= OOB_OFFSET, (x_slots, H)
    block_shift = block_m.bit_length() - 1
    assert 1 << block_shift == block_m
    # an fp8 x row in 1 KiB parts, 16 B per lane; a 512 B last part on lanes 0-31
    x_parts = -(-H // 1024)
    tail_part = x_parts - 1 if H % 1024 else -1
    # a row's x scales: 16 B per lane, or per token one dword from lane 0
    scale_bytes = 4 if a1_token else H // 128 * 4
    scale_lanes = -(-scale_bytes // 16)
    queues = QUEUES
    assert producers % queues == 0
    queue_producers = producers // queues
    # Blocks of a queue go in pairs.
    pair = 2

    def mega_kernel(**args):
        # this task's arguments: re-read from the kernarg segment before every task
        a = dict(args)
        tid = fx.thread_idx.x
        lane = tid % 64
        wave = _uniform(tid // 64)
        lds = fx.SharedAllocator().allocate(shared).peek()
        state = setup(lds) if setup is not None else None
        sched = fx.Int64(fx.ptrtoint(a["pSched"]))
        rows_cap = a["num_blocks"] * block_m

        if const_expr(tasks):

            def queue_bounds():
                """Lane q <= 8: queue q's first task (lane 8: the last queue's end),
                from prep's task ends, in one load."""
                rsrc = _rsrc_of(a["pSched"], (SCHED_QEND + queues) * 4)
                at = (SCHED_QEND - 1 + lane) * 4
                return _load_i32(rsrc, (lane > 0).select(at, fx.Int32(OOB_OFFSET)))

            def queue_layout(queue, bounds):
                """(first task, 1, tasks) of a queue (``bounds``: queue_bounds())."""
                first = _readlane(bounds, queue)
                return first, 1, _readlane(bounds, queue + 1) - first

            # The home queue's, read once: a ticket taken during the previous task
            # (prefetch) then needs no load.
            home_first, _, home_own = queue_layout(
                _home_queue(xcds) & (queues - 1), queue_bounds()
            )

        else:
            valid_rows = _uniform(_load_i32(_rsrc_of(a["pNumValid"], 4), 0))
            blocks = (valid_rows + (block_m - 1)) // block_m
            blocks = (blocks < a["num_blocks"]).select(blocks, a["num_blocks"])

            def queue_bounds():
                """Not needed: a queue's blocks follow from valid_rows."""
                return fx.Int32(0)

            def queue_layout(queue, bounds=None):
                """(first block, block stride, blocks) of a queue."""
                first = blocks * queue // queues
                return first, 1, blocks * (queue + 1) // queues - first

        def queue_tickets(tasks_of_queue):
            return queue_producers + unit * pair * (
                (tasks_of_queue + (pair - 1)) // pair
            )

        def queue_tasks(queue, bounds=None):
            return queue_tickets(queue_layout(queue, bounds)[2])

        def take_ticket(after_task=False, prefetched=None):
            """(queue, ticket) of this workgroup's next task (ticket -1: all queues
            empty), with ``tasks`` also the queue's first task and tasks (wave 0's, so
            that a task does not load them again). ``prefetched``: wave 0's home-queue
            ticket taken during the previous task. Without one, untaken producer
            tickets of any queue come first: a GEMM1 may wait for every producer, which
            a grid on some XCDs only would otherwise never run."""
            if const_expr(after_task):
                # The previous task's last LDS reads are done.
                gpu.barrier()
            # Wave-uniform branches only around barriers (a lane-divergent one lets LLVM
            # move the barrier).
            if wave == 0:
                # This XCD's queue first (its blocks share the XCD's L2). Plain loads
                # find the open queues: once all are handed out, the leftover workgroups
                # exit without contending atomics, which slow the tasks still running.
                home = _home_queue(xcds) & (queues - 1)
                cand = home
                got = fx.Int32(-1)
                # (main / large_M: unused, but values the branch below can yield)
                pick_first, pick_own = fx.Int32(0), fx.Int32(0)
                if const_expr(tasks):
                    pick_first, pick_own = home_first, home_own
                if const_expr(prefetched is not None):
                    early = _uniform(prefetched)
                    if const_expr(tasks):
                        home_tickets = queue_tickets(home_own)
                    else:
                        home_tickets = queue_tasks(home)
                    got = (early < home_tickets).select(early, fx.Int32(-1))
                if got < 0:
                    bounds = queue_bounds()
                    open_mask = fx.Int32(0)
                    prod_mask = fx.Int32(0)
                    for q in range_constexpr(queues):
                        seen = _uniform(load_i32_global_agent(sched + q * 4))
                        bit = fx.Int32(1 << q)
                        open_mask = open_mask | (
                            seen < queue_tasks(fx.Int32(q), bounds)
                        ).select(bit, fx.Int32(0))
                        prod_mask = prod_mask | (seen < queue_producers).select(
                            bit, fx.Int32(0)
                        )
                    mask = (prod_mask != 0).select(prod_mask, open_mask)
                    tries = fx.Int32(0)
                    while (got < 0) & (tries < queues):
                        cand = (home + tries) & (queues - 1)
                        if ((mask >> cand) & 1) != 0:
                            taken = _uniform(
                                lane0_add(lane, sched + fx.Int64(cand * 4), 1)
                            )
                            got = (taken < queue_tasks(cand, bounds)).select(
                                taken, fx.Int32(-1)
                            )
                        tries = tries + 1
                    if const_expr(tasks):
                        pick_first, _, pick_own = queue_layout(cand, bounds)
                _store(lds.ab, 0, cand)
                _store(lds.ab, 1, got)
                if const_expr(tasks):
                    _store(lds.ab, 3, pick_first)
                    _store(lds.ab, 4, pick_own)
            rocdl.s_waitcnt(lgkmcnt=0)
            gpu.barrier()
            queue = _uniform(lds.ab[0])
            ticket = _uniform(lds.ab[1])
            if const_expr(tasks):
                first = _uniform(lds.ab[3])
                own = _uniform(lds.ab[4])
            rocdl.s_waitcnt(lgkmcnt=0)
            gpu.barrier()
            if const_expr(tasks):
                return queue, ticket, first, own
            return queue, ticket

        def produce(index):
            num_routes = a["num_routes"]
            x_rsrc = _rsrc_of(a["pX"], a["num_tokens"] * H)
            xs_rsrc = _rsrc_of(a["pXScale"], a["num_tokens"] * scale_bytes)
            w_rsrc = _rsrc_of(a["pTopkW"], num_routes * 4)
            route_rsrc = _rsrc_of(a["pSendRoute"], num_routes * 4)
            info_rsrc = _rsrc_of(a["pSendInfo"], num_routes * 4)
            if const_expr(combine_dedup and not dispatch_dedup):
                ids_rsrc = _rsrc_of(a["pTopkIds"], num_routes * 4)
            if const_expr(dispatch_dedup):
                # the send list, then the route table: (info, send position) by route
                pairs_rsrc = _rsrc_of(a["pSendInfo"], num_routes * 12)
            oob = fx.Int32(OOB_OFFSET)
            scale_lane = lane < scale_lanes
            # Lane r < npes holds the (lo, hi) halves of rank r's buffer bases.
            peer_lane = (lane & (npes - 1)) * 8
            bases = []
            for table in ("pPeerA", "pPeerScale", "pPeerIds", "pPeerW", "pPeerWs"):
                table_rsrc = _rsrc_of(a[table], npes * 8)
                bases.append(
                    (
                        _load_i32(table_rsrc, peer_lane),
                        _load_i32(table_rsrc, peer_lane + 4),
                    )
                )

            def peer_rsrc(which, rank, num_bytes, row=None):
                """rank's buffer ``which``; with ``row`` (wave uniform), from that row of
                H bytes on."""
                lo, hi = [fx.Uint32(_readlane(half, rank)) for half in bases[which]]
                base = (fx.Uint64(hi) << 32) | fx.Uint64(lo)
                if const_expr(row is not None):
                    base = base + fx.Uint64(row) * H
                return buffer_rsrc_at(base, num_bytes)

            def lane_value(values, j):
                return _readlane(values, fx.Int32(j))

            def token_slot(route):
                """(token, slot) of a route index token * topk + slot (route >= 0)."""
                if const_expr(topk_pow2):
                    return route >> topk_shift, route & (topk - 1)
                token = fx.Int32(fx.Uint32(route) // topk)
                return token, route - token * topk

            def expert_rank(expert):
                """Rank holding global expert ``expert`` (garbage for an id < 0)."""
                if const_expr(e_pow2):
                    return expert >> e_shift
                return fx.Int32(fx.Uint32(expert) // e_local)

            def in_part(ok, part):
                """``ok`` on the lanes holding bytes of x part ``part`` (a 512 B last
                part: lanes 0-31)."""
                if const_expr(part == tail_part):
                    return ok & (lane < 32)
                return ok

            def send_once(ok, token, dest, data, scales, weight, pair, position):
                """dispatch_dedup: a route's sends, if it is the first of its token's
                routes to ``dest`` in send order (at ``position``): x and its scales to
                the token's x slot there, and on lane k < topk the token's k-th route's
                down id and ``weight`` (``pair``: its info, send position) if it goes
                there too -> (owner, that lane's route goes there, its row, dest)."""
                info_k, pos_k = pair
                same = (
                    ok
                    & (lane < topk)
                    & (info_k >= 0)
                    & (expert_rank(info_k >> info_row_bits) == dest)
                )
                earlier = fx.Int64(rocdl.ballot(T.i64, _raw(same & (pos_k < position))))
                owner = ok & (earlier == fx.Int64(0))
                x_row = (a["me"] << token_shift) | token
                a_dst = peer_rsrc(0, dest, x_slots * H)
                for part in range_constexpr(x_parts):
                    a_off = lane * 16 + part * 1024 + x_row * H
                    raw_store(
                        data[part],
                        a_dst,
                        in_part(owner, part).select(a_off, oob),
                        aux=P2P_AUX,
                    )
                raw_store(
                    scales,
                    peer_rsrc(1, dest, x_slots * scale_bytes),
                    (owner & scale_lane).select(lane * 16 + x_row * scale_bytes, oob),
                    aux=P2P_AUX,
                )
                routes_here = fx.Int32(
                    fmath.ctpop(fx.Int64(rocdl.ballot(T.i64, _raw(same))))
                )
                sib_row = info_k & ((1 << info_row_bits) - 1)
                sib_off = (owner & same).select(sib_row * 4, oob)
                down_id = (x_row | (lane << 24)) | (
                    ((routes_here - 1) & 15) << COUNT_SHIFT
                )
                for which, value in ((2, down_id), (3, weight)):
                    raw_store(
                        value.ir_value(),
                        peer_rsrc(which, dest, rows_cap * 4),
                        sib_off,
                        aux=P2P_AUX,
                    )
                return owner, same, sib_row, dest

            def send_route(ok, token, slot, row, dest, data, scales, weight, expert_k):
                """A route's x row, scales, down id and weight to its receive ``row`` on
                ``dest`` (``expert_k``: combine_dedup's, lane k < topk the token's k-th
                expert)."""
                if const_expr(wide):
                    # a route not sent: an empty descriptor drops its stores
                    a_dst = peer_rsrc(
                        0, dest, ok.select(fx.Int32(H), fx.Int32(0)), row=row
                    )
                else:
                    a_dst = peer_rsrc(0, dest, rows_cap * H)
                for part in range_constexpr(x_parts):
                    a_off = lane * 16 + part * 1024
                    if const_expr(not wide):
                        # (a wide descriptor ends at the row)
                        a_off = in_part(ok, part).select(a_off + row * H, oob)
                    raw_store(data[part], a_dst, a_off, aux=P2P_AUX)
                raw_store(
                    scales,
                    peer_rsrc(1, dest, rows_cap * scale_bytes),
                    (ok & scale_lane).select(lane * 16 + row * scale_bytes, oob),
                    aux=P2P_AUX,
                )
                row_off = (ok & (lane == 0)).select(row * 4, oob)
                down_id = (a["me"] << token_shift | token) | (slot << 24)
                if const_expr(combine_dedup):
                    # the token's routes to this rank (the plan sends exactly the
                    # ones to a valid expert)
                    same = (
                        ok
                        & (lane < topk)
                        & _valid_expert(expert_k, npes * e_local)
                        & (expert_rank(expert_k) == dest)
                    )
                    routes_here = fx.Int32(
                        fmath.ctpop(fx.Int64(rocdl.ballot(T.i64, _raw(same))))
                    )
                    down_id = down_id | (((routes_here - 1) & 15) << COUNT_SHIFT)
                raw_store(
                    down_id.ir_value(),
                    peer_rsrc(2, dest, rows_cap * 4),
                    row_off,
                    aux=P2P_AUX,
                )
                raw_store(
                    weight.ir_value(),
                    peer_rsrc(3, dest, rows_cap * 4),
                    row_off,
                    aux=P2P_AUX,
                )

            # Producer workgroup ``index`` sends chunks index, index + producers, ... of
            # the send list (sorted by when the destinations need the routes), its waves
            # taking the next from LDS word 2. (One global counter measured the same;
            # retiring a chunk's stores under the next chunk's loads measured slower:
            # the first GEMM1s then run against more memory and power contention.)
            chunks = (num_routes + (CHUNK - 1)) // CHUNK
            span = CHUNK
            if const_expr(small_chunks):
                # Fewer than CHUNK routes per producer wave: every wave sends fewer.
                waves = producers * 8
                span = _uniform((num_routes + (waves - 1)) // waves)
                span = (span < CHUNK).select(span, fx.Int32(CHUNK))
                span = (span > 0).select(span, fx.Int32(1))
                chunks = (num_routes + (span - 1)) // span
            if wave == 0:
                _store(lds.ab, 2, 0)
            rocdl.s_waitcnt(lgkmcnt=0)
            gpu.barrier()

            def claim():
                taken = fx.Int32(0)
                if lane == 0:
                    taken = _latomic_add(lds.ab.ptr, 2, 1)
                return taken

            chunk = index + producers * _uniform(claim())
            while chunk < chunks:
                position = chunk * span + lane
                claimed = claim()
                mine = (lane < span) & (position < num_routes)
                offset = mine.select(position * 4, oob)
                routes = _load_i32(route_rsrc, offset)
                infos = _load_i32(info_rsrc, offset)
                send = mine & (infos >= 0)
                sends = send.select(fx.Int32(1), fx.Int32(0))
                # All loads of the chunk before any store: a store may alias a later
                # load for all LLVM knows.
                pending = []
                for j in range_constexpr(CHUNK):
                    route = lane_value(routes, j)
                    ok = lane_value(sends, j) != 0
                    token, slot = token_slot(route)
                    data = [
                        raw_load(
                            T.i32x4,
                            x_rsrc,
                            in_part(ok, part).select(
                                lane * 16 + part * 1024 + token * H, oob
                            ),
                        )
                        for part in range_constexpr(x_parts)
                    ]
                    scales = raw_load(
                        T.i32 if a1_token else T.i32x4,
                        xs_rsrc,
                        (ok & scale_lane).select(lane * 16 + token * scale_bytes, oob),
                    )
                    weight = _load_i32(w_rsrc, ok.select(route * 4, oob))
                    # combine_dedup: lane k < topk holds the token's k-th expert;
                    # dispatch_dedup: the token's k-th route's (info, send position)
                    # and weight
                    expert_k = None
                    if const_expr(combine_dedup and not dispatch_dedup):
                        expert_k = _load_i32(
                            ids_rsrc,
                            (ok & (lane < topk)).select((token * topk + lane) * 4, oob),
                        )
                    if const_expr(dispatch_dedup):
                        sib = ok & (lane < topk)
                        sib_route = token * topk + lane
                        pair = Vec(
                            raw_load(
                                T.vec(2, T.i32),
                                pairs_rsrc,
                                sib.select((num_routes + 2 * sib_route) * 4, oob),
                            )
                        )
                        expert_k = (fx.Int32(pair[0]), fx.Int32(pair[1]))
                        weight = _load_i32(w_rsrc, sib.select(sib_route * 4, oob))
                    pending.append(
                        (
                            route,
                            lane_value(infos, j),
                            ok,
                            token,
                            slot,
                            data,
                            scales,
                            weight,
                            expert_k,
                            lane_value(position, j) if dispatch_dedup else None,
                        )
                    )
                arrivals = []
                for (
                    route,
                    info,
                    ok,
                    token,
                    slot,
                    data,
                    scales,
                    weight,
                    expert_k,
                    position_j,
                ) in pending:
                    row = info & ((1 << info_row_bits) - 1)
                    dest = ok.select(expert_rank(info >> info_row_bits), fx.Int32(0))
                    if const_expr(dispatch_dedup):
                        arrivals.append(
                            send_once(
                                ok,
                                token,
                                dest,
                                data,
                                scales,
                                weight,
                                expert_k,
                                position_j,
                            )
                        )
                    else:
                        send_route(
                            ok, token, slot, row, dest, data, scales, weight, expert_k
                        )
                rocdl.s_waitcnt(vmcnt=0)
                if const_expr(dispatch_dedup):
                    for owner, same, sib_row, dest in arrivals:
                        if owner:
                            lo, hi = [
                                fx.Uint32(_readlane(half, dest)) for half in bases[4]
                            ]
                            arrived = fx.Int64(
                                (fx.Uint64(hi) << 32) | fx.Uint64(lo)
                            ) + fx.Int64((ARRIVED + (sib_row >> block_shift)) * 4)
                            if same:
                                _atomic_add_at(arrived, 1, "one-as")
                else:
                    expert = infos >> info_row_bits
                    source = expert_rank(expert) & (npes - 1)
                    ws_lo, ws_hi = [
                        fx.Uint32(fx.gpu.shuffle_idx(half, source, 64))
                        for half in bases[4]
                    ]
                    block_of_row = (infos & ((1 << info_row_bits) - 1)) // block_m
                    arrived = fx.Int64(
                        (fx.Uint64(ws_hi) << 32) | fx.Uint64(ws_lo)
                    ) + fx.Int64((ARRIVED + block_of_row) * 4)
                    if send:
                        _atomic_add_at(arrived, 1, "one-as")
                chunk = index + producers * _uniform(claimed)

        def prefetch_hook():
            """Epilog hook taking the home queue's next ticket (the task has no waits
            left) -> (hook, holder of wave 0's ticket). Without ``prefetch`` the hook
            takes none (holds -1): take_ticket would drop a ticket taken there."""
            holder = []

            def hook():
                taken = fx.Int32(-1)
                if const_expr(prefetch):
                    home = _home_queue(xcds) & (queues - 1)
                    queue_addr = sched + fx.Int64(home * 4)
                    if wave == 0:
                        # Read back at the next take_ticket (the epilogue's loads
                        # retire it).
                        taken = lane0_add(lane, queue_addr, 1)
                holder.append(taken)

            return hook, holder

        def run_task(queue, ticket, spread=None):
            """Runs a task -> the ticket prefetched during it (wave 0; -1: none).
            ``spread`` (tasks): the queue's (first task, tasks) from take_ticket."""
            next_ticket = fx.Int32(-1)
            if ticket < queue_producers:
                produce(queue * queue_producers + ticket)
            else:
                index = ticket - queue_producers
                if const_expr(tasks):
                    (first, own), stride = spread, 1
                else:
                    first, stride, own = queue_layout(queue)
                # Groups of ``pair`` blocks, their tasks alternating tile by tile: both
                # blocks of a group read each W tile at about the same time.
                groups = (own + (pair - 1)) // pair
                gate_tasks, down_tasks = pair * gate_tiles, pair * down_tiles
                group_tasks = gate_tasks + down_tasks
                lead = (groups < lag).select(groups, fx.Int32(lag))
                # GEMM1 of the first ``lead`` groups, then GEMM1(u) + GEMM2(u - lead).
                in_head = index < gate_tasks * lead
                mid = index - gate_tasks * lead
                unit_of = mid // group_tasks
                slot = mid - unit_of * group_tasks
                in_mid = mid < group_tasks * (groups - lead)
                tail = mid - group_tasks * (groups - lead)
                is_gate = in_head | (in_mid & (slot < gate_tasks))
                group = in_head.select(
                    index // gate_tasks,
                    in_mid.select(
                        lead + unit_of - (slot >= gate_tasks).select(lead, fx.Int32(0)),
                        groups - lead + tail // down_tasks,
                    ),
                )
                sub = in_head.select(
                    index % gate_tasks,
                    in_mid.select(
                        (slot < gate_tasks).select(slot, slot - gate_tasks),
                        tail % down_tasks,
                    ),
                )
                local = group * pair + sub % pair
                tile = sub // pair
                block = first + local * stride
                t = SimpleNamespace(
                    a=a,
                    tid=tid,
                    lane=lane,
                    wave=wave,
                    lds=lds,
                    sched=sched,
                    rows_cap=rows_cap,
                    state=state,
                    prefetch_hook=prefetch_hook,
                )
                # An odd last block leaves its pair partner's tasks empty.
                if local < own:
                    if const_expr(tasks):
                        # the task list entry: first block * 2 + large, the local
                        # expert above
                        nb = a["num_blocks"]
                        task_list = _rsrc_of(
                            a["pSched"], (SCHED_EXPECTED + (SCHED_TASKS + 1) * nb) * 4
                        )
                        at = SCHED_EXPECTED + SCHED_TASKS * nb + block
                        entry = _uniform(_load_i32(task_list, at * 4))
                        task = entry & ((1 << TASK_EXPERT_SHIFT) - 1)
                        expert = entry >> TASK_EXPERT_SHIFT
                    else:
                        task = block
                        expert = _uniform(
                            _load_i32(
                                _rsrc_of(a["pExpertIds"], a["num_blocks"] * 4),
                                block * 4,
                            )
                        )
                    if is_gate:
                        next_ticket = gate(t, task, tile, expert)
                    else:
                        next_ticket = down(t, task, tile, expert)
            return next_ticket

        def rebind():
            """Re-read the arguments and the thread id through values LLVM cannot see
            through: with the plain arguments LLVM hoists every task kind's address math
            out of the task loop (large_M: VGPR spills 2 -> 26, SGPR spills 56 -> 252;
            gfx942 compile-only probe)."""
            nonlocal tid, lane, wave, sched, rows_cap
            a.update(reload_kernargs(params, like=args))
            tid, lane, wave = _opaque_tx(fx.Int32(fx.thread_idx.x))
            sched = fx.Int64(fx.ptrtoint(a["pSched"]))
            rows_cap = a["num_blocks"] * block_m

        # ``prefetch``: the next ticket is taken in the task's epilogue, when the task
        # waits for nothing more (its atomic latency hides under the epilogue).
        if const_expr(tasks):
            queue, ticket, first, own = take_ticket()
            while ticket >= 0:
                rebind()
                next_ticket = run_task(queue, ticket, (first, own))
                queue, ticket, first, own = take_ticket(
                    True, next_ticket if prefetch else None
                )
        else:
            queue, ticket = take_ticket()
            while ticket >= 0:
                rebind()
                next_ticket = run_task(queue, ticket)
                queue, ticket = take_ticket(True, next_ticket if prefetch else None)

    return kernel_launcher(
        mega_kernel, params=list(params), name=name, threads=512, attrs=attrs
    )

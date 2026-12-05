"""Achievable ceilings on this MI300X box: FP8 GEMM (hipBLASLt via torch._scaled_mm),
HBM copy bandwidth, and RCCL all_to_all egress bandwidth per GPU on 4 and 8 GPUs."""
import os
import sys

import torch
import torch.distributed as dist
import torch.multiprocessing as mp


def timeit(fn, iters=20, warm=5):
    for _ in range(warm):
        fn()
    torch.cuda.synchronize()
    s, e = torch.cuda.Event(enable_timing=True), torch.cuda.Event(enable_timing=True)
    s.record()
    for _ in range(iters):
        fn()
    e.record()
    torch.cuda.synchronize()
    return s.elapsed_time(e) / iters * 1e-3


def single():
    torch.cuda.set_device(0)
    for M, N, K in ((24576, 4608, 5120), (49152, 4608, 5120), (24576, 5120, 2304), (8192, 8192, 8192)):
        a = torch.randn(M, K, device="cuda").to(torch.float8_e4m3fnuz)
        b = torch.randn(N, K, device="cuda").to(torch.float8_e4m3fnuz).t()
        one = torch.tensor(1.0, device="cuda")
        t = timeit(lambda: torch._scaled_mm(a, b, scale_a=one, scale_b=one, out_dtype=torch.bfloat16))
        print(f"fp8 gemm {M}x{N}x{K}: {2 * M * N * K / t / 1e12:.0f} TFLOPS", flush=True)
    for gb in (1, 4):
        x = torch.empty(gb << 30, dtype=torch.uint8, device="cuda")
        y = torch.empty_like(x)
        t = timeit(lambda: y.copy_(x))
        print(f"HBM copy {gb} GiB: {2 * x.numel() / t / 1e12:.2f} TB/s (read + write)", flush=True)
        t = timeit(lambda: x.view(torch.float32).sum())
        print(f"HBM read (sum) {gb} GiB: {x.numel() / t / 1e12:.2f} TB/s", flush=True)
        del x, y


def a2a(rank, world, port, mb):
    os.environ["MASTER_ADDR"], os.environ["MASTER_PORT"] = "localhost", str(port)
    torch.cuda.set_device(rank)
    dist.init_process_group("nccl", rank=rank, world_size=world, device_id=torch.device("cuda", rank))
    n = (mb << 20) // world * world
    x = torch.empty(n, dtype=torch.uint8, device="cuda")
    y = torch.empty_like(x)
    t = timeit(lambda: dist.all_to_all_single(y, x), iters=20, warm=5)
    egress = n * (world - 1) / world
    tt = torch.tensor([t], device="cuda")
    dist.all_reduce(tt, op=dist.ReduceOp.MAX)
    if rank == 0:
        print(f"all_to_all {world} GPUs, {mb} MiB per rank: {egress / tt.item() / 1e9:.0f} GB/s egress per GPU "
              f"({egress / tt.item() / 1e9 / (world - 1):.0f} per peer link)", flush=True)
    dist.destroy_process_group()


if __name__ == "__main__":
    if sys.argv[1] == "single":
        single()
    else:
        world, mb = int(sys.argv[2]), int(sys.argv[3])
        mp.spawn(a2a, args=(world, 29500 + world + mb % 100, mb), nprocs=world, join=True)

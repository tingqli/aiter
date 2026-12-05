import torch
dev = "cuda"
for (m, n, k) in [(24576, 4608, 5120), (8192, 8192, 8192)]:
    a = torch.randn(m, k, device=dev).to(torch.float8_e4m3fnuz)
    b = torch.randn(n, k, device=dev).to(torch.float8_e4m3fnuz).t()
    one = torch.ones((), device=dev)
    for _ in range(30):
        torch._scaled_mm(a, b, scale_a=one, scale_b=one, out_dtype=torch.bfloat16)
    torch.cuda.synchronize()
print("ok")

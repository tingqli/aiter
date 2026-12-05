import torch
x = torch.randn(1 << 24, device="cuda")
for _ in range(3):
    y = (x * 2).sum()
a = torch.randn(4096, 4096, device="cuda", dtype=torch.bfloat16)
for _ in range(3):
    b = a @ a
torch.cuda.synchronize()
print("ok", float(y))

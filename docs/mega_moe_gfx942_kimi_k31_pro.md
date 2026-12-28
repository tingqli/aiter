# MegaMoEGfx942 支持 Kimi-K3.1-Pro MoE 层：评估与计划

分支：`tq/megamoe-kimi31pro`。本文的结论来自读代码与计算；除 §11 的 checkpoint 扫描外，
尚未在 GPU 上编译或运行任何改动。

## 0. 摘要

Kimi-K3.1-Pro 的 MoE 层与 aiter 中已有的 "Kimi-K3" MoE 形状一致（latent MoE：H=3584、
I=3072、896 个专家、top-16、SiTUv2 β=4 / linear β=25、无 clamp；MegaMoEV2 在 gfx950 上已支持）。
checkpoint 的路由专家权重是 MXFP4（每 32 个一组，e8m0 scale），正好是 MegaMoEGfx942 的 a8w4
输入格式；dispatch / plan 协议也能容纳 896 个专家。挡路的是三处硬限制：

1. H=3584 不是 1024 的倍数；
2. top-k=16 > 8；
3. 激活只支持 SiLU。

另外需要确认部署容量（§5）。fd2 权重转换的 11-binade 限制已在真实 checkpoint 上全量检查，全部通过（§11）。

## 1. 模型 MoE 层规格

来源：Hugging Face `moonshotai/Kimi-K3.1-Pro` 的 `config.json`（`text_config`）与
`model.safetensors.index.json`。

| 项 | 值 |
|---|---|
| hidden_size | 7168 |
| routed_expert_hidden_size（kernel 的 H） | 3584 |
| moe_intermediate_size（I） | 3072 |
| num_experts / num_experts_per_token | 896 / 16 |
| num_shared_experts | 2（BF16，未量化，在 7168 维上） |
| MoE 层数 | 92（93 层，`first_k_dense_replace=1`） |
| hidden_act | `situ`，`activation_situ_beta=4.0`，`activation_situ_linear_beta=25.0`，无 swiglu_limit |
| 路由 | sigmoid，`noaux_tc`（`e_score_correction_bias`），`num_expert_group=1`，renormalize，`routed_scaling_factor=1.0` |
| latent | `routed_expert_down_proj`（7168→3584）、`routed_expert_norm`、`routed_expert_up_proj`（3584→7168），BF16 |
| 量化 | compressed-tensors `mxfp4-pack-quantized`，group 32，e8m0（uint8）scale；QAT 时激活为 MXFP8 |

checkpoint 中路由专家按专家分开存储：
`language_model.model.layers.{L}.block_sparse_moe.experts.{e}.w{1,3,2}.weight_{packed,scale}`，
w1 = gate、w3 = up（`weight_packed` [3072, 1792]、`weight_scale` [3072, 112]），
w2 = down（[3584, 1536]、[3584, 96]）。96 个 shard，共 1.56 TB，基本一个 shard 存一层 MoE
（约 14.8 GB packed + 0.93 GB scale）。

```mermaid
flowchart LR
  h["hidden 7168 bf16"] --> r["router fp32: sigmoid + bias, top-16"]
  h --> d["routed_expert_down_proj 7168→3584 + routed_expert_norm"]
  d --> k["MegaMoEGfx942: H=3584 I=3072 E=896 top-16 SiTUv2"]
  r --> k
  k --> u["routed_expert_up_proj 3584→7168"]
  h --> s["2 shared experts (bf16)"]
  u --> o(("+"))
  s --> o
```

## 2. 与当前 kernel 的差距

| 项 | K3.1-Pro | 当前 kernel | 判定 |
|---|---|---|---|
| H | 3584 | 4096 / 5120，要求 `H % 1024 == 0` | ✗（3584 % 1024 = 512） |
| I | 3072 | 2048 / 2304 | ✓ |
| 专家数 / EP8 每卡 | 896 / 112 | 最多 576 / 72 | ✓（prep：896+8 ≤ 1024 线程） |
| top-k | 16 | ≤ 8（assert） | ✗ |
| 激活 | SiTUv2，无 clamp | silu（可选 swiglu_limit） | ✗ |
| 权重 | MXFP4 g32 e8m0 | a8w4，寄存器内 fd2 解码到 FP8 | ✓（需验证 11-binade 限制） |
| 激活量化 | QAT 用 MXFP8 | e4m3fnuz + fp32 scale（per-1x128 / per-token） | 需精度验证 |
| 每卡 w1 | EP8 1.15 GiB；EP4 2.30 GiB | < 2 GiB（W 偏移为 i32） | EP8 ✓，EP4 ✗ |
| 路由 | 见 §1 | 在 kernel 外 | 不涉及 |

## 3. 必须的 kernel 改动

### A. 准入与接口（小）

- [protocol.py](../aiter/ops/flydsl/kernels/mega_moe_gfx942/protocol.py#L10)：`LAYERS` 增加
  `(3584, 3072): (896, (16,))`。`layer_takes` 允许多一半的冗余专家（+448），但 prep 只有
  1024 线程（[comm.py](../aiter/ops/flydsl/kernels/mega_moe_gfx942/comm.py#L307)），EP8 下冗余
  最多 120 个：收紧上限，或把 prep 改为多轮。
- [mega_moe.py](../aiter/ops/flydsl/kernels/mega_moe_gfx942/mega_moe.py#L54) 的 `eligible()` 与
  构造函数：增加 `act="situv2"`、`situ_beta`、`situ_linear_beta`，名字与
  [mega_moe_v2.py](../aiter/ops/flydsl/kernels/mega_moe/mega_moe_v2.py#L60) 一致。
- [host.py](../aiter/ops/flydsl/kernels/mega_moe_gfx942/host.py#L109) 的 `Layer`、
  [launcher key](../aiter/ops/flydsl/kernels/mega_moe_gfx942/host.py#L304)、small_M 的 `build`
  以及 kernel 名都带上 act 与 β（后缀沿用
  [situv2_name_suffix](../aiter/ops/flydsl/kernels/mega_moe/gemm_util.py#L1088) 的格式），否则
  SiLU 与 SiTU kernel 共用同一个 `functools.cache` 条目。

### B. SiTUv2 激活（中）

- [tasks.py](../aiter/ops/flydsl/kernels/mega_moe_gfx942/tasks.py#L248-L251)：GEMM1 epilogue
  （main 与 small_M 共用）。
- [large_m/gateup.py](../aiter/ops/flydsl/kernels/mega_moe_gfx942/large_m/gateup.py#L208)：hybrid
  路径 large_M 任务的 `silu_mul`。
- 使用 [act.py](../aiter/ops/flydsl/kernels/act.py#L99) 的
  `situ_mul(..., tanh=tanh_via_sigmoid_f32)`，与 MegaMoEV2 的 `situv2_mul_f32` 舍入顺序相同。
- 代价：每元素 3×exp2 + 3×rcp（SiLU 为 1+1），相对 K=3584 的 K-loop 占比小。风险是 VGPR：
  main kernel 已依赖 `_opaque_tx` / `reload_kernargs` 压住 spill，改完需 compile-only 检查。
- 好处：|a2| ≤ 4×25 = 100，有界，对 FP8 量化友好。

### C. H = 3584（中）

所有按 1 KiB 一段搬运 x 行的地方补 512 B 尾段：

- mega.py：放宽 [assert](../aiter/ops/flydsl/kernels/mega_moe_gfx942/mega.py#L112)，改 producer 的
  [读](../aiter/ops/flydsl/kernels/mega_moe_gfx942/mega.py#L344) 与
  [写](../aiter/ops/flydsl/kernels/mega_moe_gfx942/mega.py#L374)。**非 wide 模式必须显式 mask
  lane ≥ 32**：写的 descriptor 覆盖整块 `rows_cap*H`，越界 lane 会写进下一行（另一条 route）；
  wide 模式的 descriptor 只覆盖一行，越界写被硬件丢弃。
- [main.py](../aiter/ops/flydsl/kernels/mega_moe_gfx942/main.py#L85)：assert 放宽到 `H % 512`。
- small_m.py：[`CH = H // 1024`](../aiter/ops/flydsl/kernels/mega_moe_gfx942/small_m.py#L126) 向上
  取整；[`load_row` / `quant_row` / `quant_row_token`](../aiter/ops/flydsl/kernels/mega_moe_gfx942/small_m.py#L228-L270)
  的尾段要 mask（per-token 的 amax 跨 64 lane，不 mask 会读到下一行，scale 出错）；
  [`G1N == 8 * CH`](../aiter/ops/flydsl/kernels/mega_moe_gfx942/small_m.py#L134) 改为 `<=`。
- [large_m/tasks.py](../aiter/ops/flydsl/kernels/mega_moe_gfx942/large_m/tasks.py#L63)：
  `KB % 8 == 0` 不满足（KB=28）。每线程搬半行 14 个 scale = 3.5 个 dwordx4，只去掉 assert 会在
  trace 时越界（`parts[3]`），需补 dwordx2 尾段。

### D. top-k = 16（小，主要是放开与测试）

- 放开 [mega.py](../aiter/ops/flydsl/kernels/mega_moe_gfx942/mega.py#L112) 与
  [small_m.py](../aiter/ops/flydsl/kernels/mega_moe_gfx942/small_m.py#L138) 的 `topk <= 8`。
  位打包已核对：main 的 `slot << 24`、small_M 的 `(k<<24)|(me<<16)|t`、large_M 解码 `& 255`、
  `send_info` 的 19+10 bit 都够用。
- 随之变化的边界：[`tcap*topk` 上限](../aiter/ops/flydsl/kernels/mega_moe_gfx942/host.py#L212)
  使 mtpr 最大 8192（DeepSeek-V4-Flash 可到 16384）；mtpr > 2048 时接收行超过 2^19，进入 wide
  变体，wide 成为常规路径。

### E. 每卡 112 个专家（小，性能）

- small_M 的 [`locate()`](../aiter/ops/flydsl/kernels/mega_moe_gfx942/small_m.py#L371) 每个 unit
  线性扫描 111 个 LDS 值，改为二分（plan kernel 已有同样写法）。
- prep 中 `range_constexpr(E_LOCAL - 1)` 展开 111 次，编译时间与代码量变大，可接受。

## 4. 已核对、无需改动

- quant kernel 只要求 `H % 512`（3584 = 7 段）。
- K-loop：GEMM1 28 个 K tile、GEMM2 24 个，均 ≥ 8（4·PF）且被 4（2·PF）整除。
- fd2 scale 布局要求 K % 256：3584 = 14×256，3072 = 12×256；32 行 scale 配对：H、2I 均为 32 的倍数。
- 切块：NI=128 → 24 个 GEMM1 tile；NO=256 → 14 个 GEMM2 tile；large_M 相同。
- LDS：main / hybrid max(32768+29·512, 32768+25·512, 65536) = 65536（与现状相同，gfx942 上限）；
  prep 44,480 B；plan 40,768 B；small_M 41,184 B（MI308X 变体 17,376 B）。
- EP8 下 w1 为 1.23e9 B，i32 W 偏移够用；非 2 的幂的每卡专家数已由 DeepSeek-V4.1-Flash（48）覆盖。

## 5. 部署与容量前提

- 权重：每卡每层路由专家约 1.97 GB（fp4 + e8m0），92 层约 181 GB/卡。非路由部分（attention、
  2 个 BF16 shared expert、latent 投影等）估算约 128 GB，TP8 后约 16 GB/卡，合计约 197 GB/卡。
  - MI300X / MI308X 单机 8 卡放不下（约 205.8 GB/卡，仅剩约 9 GB）：需 2 节点 PP2，节点内仍是
    EP8，本 kernel 适用，因此 MI308X 的 80 CU 变体也要验证。
  - MI325X 单机 EP8 可行（256 GiB/卡，剩约 75 GB）。
  - EP4 放不下，且每卡 w1 超过 2 GiB，不支持。跨节点 EP16 不在本 kernel 范围内。
  - attention 若以 DP 复制，每卡超过 300 GB，MI325X 也放不下，只能 TP。
- 运行时缓冲区（EP8，top-16，最坏接收行 S = 8·mtpr·16 + 112·128）：

  | max_tok_per_rank | MORI 堆 | 显存 | DeepSeek-V4-Flash 对照 |
  |---|---|---|---|
  | 2048 | ~0.97 GiB | ~0.82 GiB | 0.42 / 0.21 GiB |
  | 8192 | ~3.7 GiB | ~3.2 GiB | — |

  small_M 给每个专家分固定槽：每卡 256 token 时约 1.0 GiB MORI 堆。`MORI_SHMEM_HEAP_SIZE` 需相应调大。

## 6. 数值风险与必做验证

1. **fd2 的 11-binade 限制**（[weights.py](../aiter/ops/flydsl/kernels/mega_moe_gfx942/weights.py#L40)）：
   同一输出通道内 scale 比最大值小 11 个 binade 以上且含非零 FP4 的 32 元素组，
   `prepare_weights` 直接拒绝。已对真实 checkpoint 92 层的 w1 / w3 / w2 全量扫描（§11）：最大 delta 为 4，
   没有越界组，也没有 NaN scale。
2. **激活量化格式**：QAT 用 MXFP8，这里是 e4m3fnuz + fp32 scale，需端到端评测。
3. **BF16 原子 combine**：main / hybrid 每个输出元素经 16 次 bf16 舍入（DeepSeek-V4-Flash 为 6 次），
   误差与非确定性放大；small_M 以 fp32 按 slot 顺序求和，不受影响。先量化误差，必要时考虑 fp32 累加。

## 7. 调参（不影响正确性）

每 token 计算量是 DeepSeek-V4-Flash 的 3.5 倍（1.06 vs 0.30 GFLOP），dispatch / combine 字节 2.3 倍。
用 [bench_mega_moe_gfx942.py](../op_tests/multigpu_tests/bench_mega_moe_gfx942.py#L49) `--tune` 重测：

- [`PRODUCERS, LAG`](../aiter/ops/flydsl/kernels/mega_moe_gfx942/host.py#L22)、
  [`HYBRID_TAIL_MIN`](../aiter/ops/flydsl/kernels/mega_moe_gfx942/host.py#L37)。
- [`big_tokens`](../aiter/ops/flydsl/kernels/mega_moe_gfx942/host.py#L326)：K3 为每卡 1792 token，
  对应每专家约 256 行（DeepSeek-V4-Flash 对应 96 行），阈值含义已变。
- [routes.py](../aiter/ops/flydsl/kernels/mega_moe_gfx942/routes.py#L68) 的 `_TUNED` 增加
  `(304, 8, 3584, 3072, 112, 16)`。
- bench 的 `LAYERS = 43` 按模型参数化（K3.1 为 92）。
- decode 受权重带宽限制：专家全命中时每卡每层读约 1.97 GB。

## 8. 测试

- [test_mega_moe_gfx942.py](../op_tests/multigpu_tests/test_mega_moe_gfx942.py#L57) 的 `MODELS`
  增加 `"Kimi-K3.1-Pro": (3584, 3072, 896, 16, "situv2", 0.0)`；
  [参考实现](../op_tests/multigpu_tests/test_mega_moe_gfx942.py#L202) 改用
  [situv2](../aiter/moev2/reference/torch_moe.py#L134)；构造时传 act 与 β。
- 作为 `--model` 可选项，不进默认 CI（多编译一套 kernel；fp32 参考权重每卡约 15 GB）。
- 必须覆盖：H 尾段（per_1x128 与 per_token 各一次）、wide 模式、hybrid 的 KB=28 scale 转置、
  small_M、NaN 行。

## 9. kernel 之外（sglang）

- 路由、latent 的 down / up 投影与 norm、shared expert 都在 kernel 外；kernel 输入输出均为 latent
  维度 `[T, 3584]` bf16。
- 当前 sglang 的 MegaMoE 接入只有 MegaMoEV2 与 MegaMoEGfx1250，没有 gfx942 分支。需新增：
  `gate_up=False` 的 a16w4 preshuffle → `MegaMoEGfx942.prepare_weights` →
  `MegaMoEGfx942(act="situv2", situ_beta=4.0, situ_linear_beta=25.0)`。
- small_M 要求 kernel 占满整卡，shared expert 不能放在另一个 stream 上与它并行。
- 可选优化：latent norm 与 FP8 quant 融合后走 `forward_prequant`。

## 10. 任务清单

- [x] 环境：FlyDSL 0.6.0（requirements.txt 的 pin），aiter 可 import
- [x] checkpoint 扫描：fd2 11-binade 与 e8m0 NaN（§11：全部通过）
- [x] 部署与测试目标：MI325X EP8（本机 8× MI325X，gfx942、304 CU、256 GiB）
- [x] A：准入与接口（§12）
- [x] D：top-k=16
- [x] C：H=3584 尾段
- [x] B：SiTUv2（含 compile-only spill 检查，§12）
- [x] E：small_M `locate()` 改为二分（Kimi small_M 快约 2%，DeepSeek-V4-Flash 不变，§12）
- [ ] 测试与精度：8 卡功能测试与 BF16 combine 误差估计已完成（§12）；端到端评测待 sglang 接入
- [x] 调参：`--tune` 已测（§12）；默认 RoutePolicy 与最优只差 0.4%，暂不加 `_TUNED` 行
- [ ] sglang 接入（§9）

## 11. Checkpoint 扫描（fd2 11-binade 检查）

工具：[scripts/check_mxfp4_fd2_checkpoint.py](../scripts/check_mxfp4_fd2_checkpoint.py)。

本机磁盘不足以存放 1.56 TB 的 checkpoint，因此不下载 shard：逐个 shard 用 HTTP range 请求读
safetensors 头和每个路由专家的 `weight_scale`（每 shard 约 0.93 GB），按
`weights._predelta` 的规则算每个输出通道的最大 scale code 与各组的差值 delta，只对含 delta > 11
的组的张量再读 `weight_packed`，检查这些组是否有非零 FP4 幅值。每个 shard 的结果追加到
`shards.jsonl`，重跑时跳过已完成的 shard。`--self-check` 在几个专家上把扫描规则与
`weights.prepare_weights`（aiter shuffle + fd2，GPU）对比：每通道最大 code 必须等于 `tail_exp`，
注入的越界组必须被两者同时拒绝。

```bash
python3 scripts/check_mxfp4_fd2_checkpoint.py --repo moonshotai/Kimi-K3.1-Pro --out <dir> --self-check
nohup python3 scripts/check_mxfp4_fd2_checkpoint.py --repo moonshotai/Kimi-K3.1-Pro --out <dir> > <dir>/scan.log 2>&1 &
python3 scripts/check_mxfp4_fd2_checkpoint.py --out <dir> --summary
```

自检（layer 1 的 4 个专家，gfx942，`prepare_weights` 经路径加载，因为本机 aiter 无法 import）：
w1（gate+up）与 w2 的每通道最大 code 都与 `tail_exp` 完全一致；注入的越界组被扫描与
`prepare_weights` 同时拒绝（各 1 个）。扫描速度约 13 s / shard（每 shard 读 0.93 GB、约 2690 个请求）。

结果（2026-12-28，全部 96 个 shard）：

- 92 个 MoE 层、247,296 个张量（w1 / w3 / w2 各 92×896），共读 85.2 GB、247,488 个请求，约 20 分钟。
- 没有任何组超过 delta 11，没有 e8m0 NaN：`prepare_weights` 接受每一层，不需要 flush 或改解码。
- delta 分布：0 占 52.44%，1 占 41.98%，2 占 5.58%，3 占 0.0001%；delta 4 只有 425 组（第 24、25、36
  层的 w2）。最大 delta 4，距上限 11 还有 7 个 binade。
- 各输出通道的最大 scale code 在 110–124（2^-17 到 2^-3），`_channel_factor` 只走正常数分支。

## 12. 实现记录

### 改动

- 准入：`protocol.LAYERS` 增加 `(3584, 3072): (896, (16,))`；`PREP_THREADS` 移到 protocol.py，
  `layer_takes` 把冗余专家限制在 count exchange 能处理的范围内（总专家数 ≤ 1016）。
- 接口：`MegaMoEGfx942(act="situv2", situ_beta, situ_linear_beta)`，与 MegaMoEV2 同名；situv2 拒绝
  `swiglu_limit > 0`，β 必须为正；silu 时 β 必须保持 (1, 1)。act 与 β 进入 `host.Layer`、所有 launcher
  key 和 kernel 名（`_situv2b4lb25`）。
- SiTUv2：`tasks.situv2_mul`（`act.situ_mul` + `tanh_via_sigmoid_f32`，编译期常数，与 MegaMoEV2 的
  `situv2_mul_f32` 相同），用于 main / small_M 的 GEMM1 epilogue 与 large_M 的 GateUp。
- H=3584：mega kernel 与 small_M 的 producer 按 1 KiB 搬 x 行，最后补一个 512 B 段（lane 0–31，显式
  mask；非 wide 模式下否则会写进下一行）；small_M 的尾段读入置 0，per-token amax 只看本行；large_M 的
  A scale 转置改为 dwordx4 + dwordx2（KB=28）。
- top-k=16：放开 mega.py 与 small_m.py 的上限（位打包已核对）。

### Compile-only 检查（gfx942，FlyDSL 0.6.0）

- DeepSeek-V4-Flash 的 13 个 kernel（main / hybrid 及 cached-W、small_M、quant、prep、plan、finish；
  per-1x128 与 per-token）改动前后 final ISA 逐字节相同。
- Kimi-K3.1-Pro 的全部 kernel 都能编译。寄存器与 DeepSeek-V4-Flash 对比（VGPR spill / SGPR spill /
  scratch 字节）：

  | kernel | DeepSeek-V4-Flash | Kimi-K3.1-Pro |
  |---|---|---|
  | main | 0 / 10 / 0 | 0 / 22 / 0 |
  | main，per-token | 0 / 16 / 0 | 0 / 21 / 0 |
  | main，wide（mtpr 4096） | — | 0 / 74 / 0 |
  | hybrid | 2 / 268 / 12 | 2 / 325 / 12 |
  | hybrid，wide（mtpr 4096） | — | 1 / 504 / 8 |
  | small_M | 0 / 0 / 0 | 0 / 0 / 0 |
  | prep | 0 / 40 / 0 | 0 / 361 / 0（指令 1796 → 5291，`E_LOCAL - 1` 次展开） |

  同样形状改用 SiLU 时 spill 数完全相同：SGPR spill 的增加来自形状（top-16、112 个本地专家），不是
  SiTUv2；SiTUv2 只多出约 1.1k（main）/ 1.7k（hybrid）条指令。

### 8 卡功能测试（8× MI325X，EP8）

`test_mega_moe_gfx942.py --model Kimi-K3.1-Pro --x-quant per_1x128 -g 0 -m 2048`：全部通过
（small_M、main、hybrid、hybrid pq、hybrid tails、2048 all_to_one 满容量），最大误差 0.236–0.274
（以行 RMS 计，阈值 0.5）。eager 时延：

| 用例 | small_M | main | hybrid |
|---|---|---|---|
| 每卡 (37, 1, 128, 5, 0, 100, 7, 77) 行 | 582 µs（3.38 TB/s） | — | — |
| 每卡 (300, 1, 37, 500, 0, 128, 450, 64) 行 | — | 713 µs（272 TFLOPS） | 721 µs |
| 每卡 2048 行，全部路由到 rank 0 | — | 19.7 ms | 15.9 ms |

完整默认用例 `test_mega_moe_gfx942.py --model Kimi-K3.1-Pro`（per-1x128 与 per-token，eager 与 CUDA
graph，hybrid tails，满容量 8192 all_to_one，即 wide kernel）：66 项检查全部通过，最大误差 0.236–0.286。
满容量 8192 all_to_one：main 84.3 ms，hybrid 72.0 ms。该测试里的个别时延波动较大（如 per-1x128 graph
main 1.84 ms，per-token 0.66 ms），时延以 bench 为准（§7）。

回归：同一改动下 CI 默认用例（DeepSeek-V4-Flash EP8，默认参数，含满容量 16384）66 项检查全部通过。

### small_M `locate()`

把按专家计数（111 次 LDS 读）换成二分（7 次）。`bench_mega_moe_gfx942.py --tune`，每卡 8 / 32 / 128 / 256
行，8 层、5 轮取中位数：

| 每卡行数 | Kimi 计数 | Kimi 二分 | DeepSeek-V4-Flash 计数 | DeepSeek-V4-Flash 二分 |
|---|---|---|---|---|
| 8 | 359 µs | 350 µs | 118 µs | 118 µs |
| 32 | 487 µs | 477 µs | 141 µs | 141 µs |
| 128 | 588 µs | 577 µs | 170 µs | 169 µs |
| 256 | 754 µs | 740 µs | 233 µs | 231 µs |

同一组数据里 main 与 hybrid 的时间波动在 0.3% 以内。改后两个模型的 8 卡测试（decode 用例、hybrid
tails、1024 满容量）各 30 项检查全部通过。

### 路径选择（`--tune`，uniform 路由，4 层，decode 容量 512）

每卡行数相同时（µs / 层）：

| 每卡行数 | small_M | main | hybrid |
|---|---|---|---|
| 8 | 357 | 385 | 406 |
| 128 | 586 | 618 | 641 |
| 256 | 752 | 762 | 783 |
| 512 | 1423 | 1041 | 1073 |
| 1024 | — | 2103 | 2251 |
| 2048 | — | 4137 | 3641 |
| 8192 | — | 12333 | 10388 |

- small_M 在每卡 256 行以内最快；main 在 512–1024 行最快；2048 行起 hybrid 快 12–16%。一卡 prefill、
  其余卡 decode 时 main 全部最快。
- 拟合结果 `RoutePolicy(256, hybrid_main_pct=25, hybrid_main_max=1536)`，比所有用例各自最优慢 0.2%；
  默认策略（304 CU 的 `_DEFAULT`）慢 0.4%。差距小，又只有 uniform 路由一组数据，所以暂不加
  `_TUNED` 行；等 sglang 接入后用记录的专家分布（`--routing dist:` / `--trace`）再调。sglang 不传
  counts 时不用 RoutePolicy（decode 走 small_M，extend 走 hybrid）。

### BF16 combine 误差（离线估计）

16 个路由贡献每次加法后舍入到 BF16（即 main / hybrid 的原子加），相对行 RMS：最大 0.058、
平均 0.0038；fp32 求和后舍入一次：最大 0.021、平均 0.0018。远小于 FP8 量化误差（8 卡测试最大
0.24–0.29），暂不需要 fp32 累加。

### 代码风格

black 26.10.1 与 ruff 0.16.0（CI 的 pin）检查所有改动与新增的 Python 文件，全部通过。

## 13. SDMA 交换（`sdma=True`）

参考 luocheng25/aiter `d4e097f35`：x 行和专家输出的和改由 SDMA 在 GEMM 期间跨卡搬运。该提交只支持
EP4（在 DeepSeek-V4.1-Flash 上测过），而 Kimi-K3.1-Pro 只能跑 EP8：EP4 时每卡 w1 为 2.3 GiB，超过
i32 偏移的 2 GiB 上限；1.56 TB 的权重也放不进 4×256 GB。所以要做两件事：把交换扩到 8 卡，并支持
H % 1024 = 512。

### 改动

分支 `tq/megamoe-kimi31pro-sdma`：先 cherry-pick `d4e097f35`（作者 Luo Cheng），再加本节的改动。
cherry-pick 与 Kimi 改动的冲突只在参数列表和 docstring，两边都保留。

- `exchange.py`：
  - board 与 counters 的偏移按 NPES 计算（`exchange_layout`）。NPES=4 时取值与原来相同。
  - pack_rows 与 sum_rows 每个 token 占 NPES 个 dword，EP8 时用两个 dwordx4 读写。
  - `_key` 的移位位数：EP4 为 4，EP8 为 5。最坏情况是 8 卡 × 131072 条路由全部发往同一张卡，
    再加上每个专家的补齐，每个 queue 最多 1040 个 block。
  - EP8 每卡有 7 条 SDMA queue，多于 pack kernel 的 wave 数（H/1024 向上取整，Kimi 为 4）。
    workgroup 0 的每个 wave 因此要依次写好几条 queue 的 packet；sum 结束时的空闲轮询也同样按
    wave 分摊。
  - H=3584：pack、sum、reset 的 wave 数向上取整。最后一个 wave 的高 32 个 lane 落在行的 buffer
    resource 之外，读到 0，写入被丢弃，不需要显式 mask。
- `main.py`、`large_m/tasks.py`、`host.py`：把 NPES 传给 exchange 的各个构造函数；`SdmaRows`
  按 NPES 分配 board 和 counters。
- `mega_moe.py`、测试与 bench：`sdma=True` 不再限定 4 卡，但仍只支持 x per 1x128。

### 硬件前提（本机 8× MI325X）

每卡有 16 个 SDMA engine：2 个 PCIe，14 个 xGMI。KFD 给每条 xGMI 链路推荐的 engine 互不相同
（每卡 7 个），所以 EP8 每卡 7 条 queue 能各占一个 engine。

### 已验证

以下“cherry-pick 后”指本节改动之前、只合入 `d4e097f35` 的那个提交。

- EP4，DeepSeek-V4.1-Flash（mtpr 1000 / 16384）：26 个 sdma kernel 的 final ISA 与 cherry-pick 后
  逐字节相同。这 26 个包括 main 与 hybrid（各含 cached-W）、plan、sort、pack、sum、reset。
- 默认路径（`sdma=False`）：Kimi 与 DeepSeek-V4-Flash 的 EP8 kernel（各 15 个）与 `7dbafc57e`
  逐字节相同。
- EP4 实跑（GPU 4–7）：`--world 4 --model DeepSeek-V4.1-Flash MiMo-V2.6-Flash --sdma 1`，
  216 项检查全部通过。cherry-pick 后的代码在 MI325X 上跑 DeepSeek-V4.1-Flash 也是 108 项全部通过。
- EP8 compile-only：Kimi（mtpr 1000，以及 8192 的 wide 版本）、DeepSeek-V4-Flash、DeepSeek-V4.1-Flash
  的 sdma kernel 全部能编译。寄存器使用如下，格式为 VGPR spill / SGPR spill / scratch 字节：

  | kernel | Kimi EP8 | 参考：DeepSeek-V4.1-Flash EP4 |
  |---|---|---|
  | main | 0 / 0 / 0 | 0 / 0 / 0 |
  | hybrid | 1 / 392 / 8（wide：2 / 250 / 12） | 3 / 236 / 16 |
  | pack | 4 / 7–8 / 20（只出现在 workgroup 0 写 packet 的路径；逐 token 打包没有 spill） | 0 / 0 / 0 |
  | sort | 0 / 218–222 / 0（VGPR 85） | 0 / 0 / 0（VGPR 41） |
  | sum | 0 / 33 / 0（VGPR 115） | 0 / 0 / 0（VGPR 55） |
  | reset | 0 / 0 / 0 | 0 / 0 / 0 |

### 8 卡实测（8× MI325X，EP8）

- 正确性：`--model Kimi-K3.1-Pro --sdma 1` 共 108 项检查全部通过，耗时 1 分 41 秒。最大误差
  0.236–0.279，默认路径为 0.236–0.286。其中包括 24 次连续调用，调用之间不等待；行数、输入和
  路径每次都变，每隔一次带 `add_in`。
- 回归：同一分支上 `--model Kimi-K3.1-Pro --sdma 0` 66 项、CI 默认用例（DeepSeek-V4-Flash EP8）
  66 项，全部通过。

### 性能（µs / 层，取最慢的卡）

连续调用：每个用例连续发 40 次调用，中间不同步，取中位数。默认路径跑 2 次、sdma 跑 3 次，
下表取各次的中位数。

| 每卡行数 | main 默认 | main sdma | 变化 | hybrid 默认 | hybrid sdma | 变化 |
|---|---|---|---|---|---|---|
| 128 | 592 | 683 | +15.5% | 611 | 696 | +13.9% |
| 256 | 698 | 761 | +9.0% | 725 | 828 | +14.3% |
| 512 | 957 | 1019 | +6.4% | 985 | 1050 | +6.6% |
| 1024 | 1866 | 1944 | +4.2% | 1901 | 1990 | +4.7% |
| 2048 | 3293 | 3360 | +2.0% | 2636 | 2788 | +5.8% |
| 3072 | 4505 | 4698 | +4.3% | 3787 | 3876 | +2.3% |
| 4096 | 5903 | 6149 | +4.2% | 4674 | 4885 | +4.5% |
| 6144 | 8616 | 8953 | +3.9% | 6829 | 7589 | +11.1% |
| 8192 | 11191 | 11817 | +5.6% | 9074 | 10037 | +10.6% |
| 4096，其余 7 卡各 2 | 1947 | 1497 | -23.1% | 1968 | 1520 | -22.7% |
| 8192，其余 7 卡各 2 | 3372 | 2623 | -22.2% | 3436 | 2743 | -20.2% |
| 4 卡 8192、4 卡 2 | 6300 | 6448 | +2.3% | 5730 | 5378 | -6.2% |

冷缓存：用 `bench_mega_moe_gfx942.py --model Kimi-K3.1-Pro --cases extend:N ... --configs main sglang
--layers 4 --mtp 0 --rounds 5`，加或不加 `--sdma`。每次调用前刷 cache、对齐各卡，8 份权重轮换使用。
hybrid 一列即 sglang 的 extend 调用（不传 counts）。默认与 sdma 各跑 3 次取平均，各次之间相差不超过 6.1%。

| 每卡行数 | main 默认 | main sdma | 变化 | hybrid 默认 | hybrid sdma | 变化 |
|---|---|---|---|---|---|---|
| 128 | 613 | 687 | +12.0% | 636 | 709 | +11.5% |
| 512 | 1041 | 1123 | +7.8% | 1065 | 1151 | +8.1% |
| 1024 | 2118 | 2200 | +3.9% | 2214 | 2301 | +4.0% |
| 2048 | 4224 | 3843 | -9.0% | 3619 | 3324 | -8.2% |
| 4096 | 6960 | 6701 | -3.7% | 6008 | 5734 | -4.6% |
| 8192 | 12484 | 12397 | -0.7% | 10431 | 10238 | -1.8% |
| 4096，其余 7 卡各 2 | 2001 | 1489 | -25.6% | 2018 | 1520 | -24.7% |
| 8192，其余 7 卡各 2 | 3622 | 2891 | -20.2% | 3715 | 3012 | -18.9% |
| 4 卡 8192、4 卡 2 | 7191 | 7263 | +1.0% | 6504 | 6026 | -7.3% |

分 kernel 时间：每卡 8192 行，hybrid，连续调用，rank 0。

| | 默认 | sdma |
|---|---|---|
| quant / sort + pack | 44 | 28 + 132 |
| prep + plan | 107 | 110 |
| mega kernel | 8909 | 9007 |
| finish / sum + reset | 63 | 647 + 93 |

结论：

- 各卡行数相同时 sdma 基本没有收益：连续调用 main 慢 2–6%，hybrid 在 6144–8192 行慢 10–11%；
  冷缓存时从 2048 行起快 1–9%，1024 行及以下慢 4–12%。
  - 原因：Kimi 的 GEMM 相对通信量重得多（每条路由的 GEMM 约 33 MFLOP，搬的 x 3.5 KB、输出
    7 KB），默认路径已经把通信藏在 GEMM 下面，开不开 sdma，mega kernel 的时间几乎一样。
  - sdma 多出来的开销有三块：前面的 sort + pack，约 160 µs（默认路径的 quant 只要 44 µs）；
    结尾的 sum，要等最后一批回传，8192 行的 hybrid 上各卡 470–680 µs（默认路径的 finish 约
    60 µs）；以及 reset，约 90 µs。
- 一卡 prefill、其余卡 decode 时，sdma 快 20–23%（冷缓存 19–26%）。此时 mega kernel 从
  2670–3262 µs 降到 1755 µs：x 每卡只发一次，输出改为普通拷贝回传，省掉了大量写往 prefill 卡的
  远程写和 BF16 原子加。
- 对照：同一个连续调用脚本在本机跑 DeepSeek-V4.1-Flash EP4，sdma 在 4096–8192 行快 12–19%，
  在不均情形快 30–35%，128 行慢 7–8%。这与参考提交在 MI300X 上的趋势一致，说明测法本身没有问题。
- 试过 `RETURN_KEYS=1`（每个 key 的输出和单独回传）：8192 行 hybrid 为 10001 µs，与取 2 时的
  10017 µs 相同，所以没改。
- 偶发卡顿：
  - 一次冷缓存 sdma 运行里，前三个用例（128–1024 行）每次调用 65–107 ms，之后恢复正常。
  - 一次连续调用 sdma 运行里，4 卡 8192、4 卡 2 的 main 为 9060 µs，另两次约 6420 µs。
  - 之后的 5 次 sdma 运行都没有再出现。dmesg 只有每次进程退出时、销毁 queue 时打印的
    "Failed to read SDMA queue counter"（7 条 queue × 8 卡）。原因还没查清，接入 sglang 之前
    需要做长时间的稳定性测试。
- 建议：Kimi 默认保持 `sdma=False`。sdma 只在各卡行数差别很大的 prefill 上有明显收益。
- Kimi 的 shared expert 作用在 7168 维的 hidden 上，不在 latent 空间，因此不能用 `add_in` 加到
  latent 输出里。

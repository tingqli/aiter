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

## 13. 去重（dispatch 与 combine，main 与 hybrid 路径）

分支：`tq/megamoe-kimi31pro-dedup`（基于 `tq/megamoe-kimi31pro`）。

### 动机

默认 dispatch 按路由发送：一个 token 有几条路由落在某张卡，它的 x（FP8 行与 scale）就发几次。默认
combine 也按路由：每条路由的 GEMM2 输出行（BF16）各自原子加回 token 所在卡的 out。

uniform 路由下，每个 token 的跨卡路由数与去重后的跨卡份数（每张有路由的卡一份）：

| 配置 | 有路由的卡 / token | 每张这样的卡的路由 | 跨卡路由 | 去重后跨卡份数 |
|---|---|---|---|---|
| Kimi-K3.1-Pro EP8（896 专家，top-16） | 7.07 | 2.26 | 14.00 | 6.19（44%） |
| DeepSeek-V4-Flash EP8（256，top-6） | 4.44 | 1.35 | 5.25 | 3.89（74%） |
| DeepSeek-V4.1-Flash EP4（384，top-6） | 3.30 | 1.82 | 4.50 | 2.47（55%） |

去重后，dispatch 与 combine 的跨卡流量都降到最后一列的比例。

### 协议

1. **Plan**（comm.py `compile_ep_plan(route_table=True)`）：在发送表之后，`pSendInfo` 按路由 r 再存两项：
   `[num_routes + 2r]` 是路由 r 的 info（专家与接收行），`[num_routes + 2r + 1]` 是它在发送表中的位置。
   `pSendInfo` 因此为 3 × routes 个 int。
2. **Dispatch**（mega.py `send_once`）：发送一条路由时，lane k < topk 读该 token 第 k 条路由的
   (info, 位置) 与权重。
   - 「同卡」= 第 k 条路由有效，且其专家在目标卡。
   - 同卡路由中发送位置最小的一条是 owner，只有它发送；其余同卡路由什么都不发。
   - owner 把 x 与 scale 写到目标卡上该 token 的 x slot（`me << token_shift | token`）。x slot 是接收
     缓冲的前 npes × 2^token_shift 行；host 断言接收行数不少于此。
   - owner 替每条同卡路由，把 down id 与权重写到该路由的接收行。down id 为
     `x_row | k << 24 | (c − 1) << 20`，c 是同卡路由数（`COUNT_SHIFT`）。
   - `s_waitcnt vmcnt(0)` 之后，owner 按每条同卡路由给目标卡的 `arrived[该行所在 block]` 加 1，所以
     每个 block 的计数与默认相同。
   - 编译期要求 token_shift + log2(npes) ≤ 20，且 x slot 在一个 buffer descriptor 的范围内。
3. **GEMM1**：
   - main 的 gemm1 按 `down_id & (X_SLOTS − 1)` 读 A 行与 A scale。
   - hybrid 的 large_M GateUp 以 down id 作 sorted id（token mask 为 X_SLOTS − 1）读 A。它的转置 A
     scale 仍按 sorted 行排；转置时按 down id 从 x slot 读 scale。
4. **Combine，main**（GEMM2 epilogue `scatter` / `pool_flush`）：
   - token 属于本卡，或 c = 1：照旧直接原子加进 out，放在最后、不等待。
   - 其余行先用 `global_atomic_pk_add_bf16` 加进本卡显存的 pool[源卡][token][H]，然后一次
     `s_waitcnt vmcnt(0)`。
   - 每 64 列一个计数器（pAccCnt），agent scope 的 atomic add 返回旧值。旧值 = c − 1 的路由就是该
     token 在本卡的最后一条：它用 xchg 取走 pool（置 0），以一次 pk_add 加进源卡的 out，再把计数器
     xchg 回 0。每 2 个 scatter pass（`FLUSH_PASSES`）的取走合并成一次往返。
   - pool 与计数器在调用之间恒为 0（最后一条路由清零），不需要每次 memset。
5. **Combine，hybrid 的 large_M Down**（large_m/down.py）：
   - 每行的加法目标在排空累加器之前就算好：另一卡的 token 加进它的 pool，否则加进 out。目标地址
     折进 `row_lo` / `row_hi`，加法循环不变，VGPR spill 与默认相同。
   - 循环之后 `flush()` 重新读行 id 与各卡 out 基址（lane r 存卡 r 的），`vmcnt(0)`，再每行每 64 列
     计数。
   - 最后一条路由取走 pool，加进源卡的 out。取走比加提前一个 slice；加用 LLVM 可见的 bf16x2
     `atomic_add`，这样取走的等待不必等前面跨卡的加。
6. **一致性**：
   - 同一次调用，所有卡必须都去重或都不去重：去重的卡把 x 发到 x slot，不去重的卡从接收行读 x。
   - pool 在本卡 VRAM，映射为 MTYPE_RW，L2 由 probe 保持跨 XCD 一致；原子都在 L2 执行。这与 kernel
     里已有的跨 XCD 等待是同一前提。

### 接口

- `MegaMoEGfx942(..., dedup=True)` 额外构建：
  - plan 的 route-table 版本；
  - main 与 hybrid 各自的去重 kernel，普通与 cached-W 各一个，名字带 `_dd`；
  - pool：world_size × 2^token_shift × H 个 BF16，外加 1/32 大小的计数器。Kimi EP8 mtpr 8192 为
    448 MiB + 14 MiB，DeepSeek-V4.1-Flash EP4 mtpr 8192 为 320 MiB + 10 MiB。
  - x slot 复用接收缓冲，不另占内存。
- 默认 `False`；默认 kernel 的 final ISA 不变。
- `forward` / `forward_prequant(..., dedup=None)`：
  - `None`：同时满足以下条件时启用：实例构建时开了去重；路径不是 small_M；传了 `counts`；
    `RoutePolicy.dedup(counts)` 成立，即最忙卡的行数 ≥ `dedup_pct`（默认 25）%。EP4 时最忙卡至少占
    25%，所以每次调用都启用；EP8 时只有不均衡的调用启用。
  - `True`：强制启用；在 small_M 上，或实例构建时未开启，抛 `ValueError`。
  - `False`：不用。
- 早先 main 路径的 `combine_dedup` 参数改名为 `dedup`，dispatch 与 combine 一起去重。

### Compile-only

- 默认 kernel 的 final ISA 与改动前逐字节相同：Kimi main / hybrid 6 个、DeepSeek-V4-Flash 4 个、
  DeepSeek-V4.1-Flash EP4 6 个。修完下面两个 bug 后，Kimi 的 6 个又比了一次，仍相同。
- 去重 kernel（VGPR / VGPR spill / SGPR spill / scratch / 指令数；cached-W 与普通版相同）：

  | kernel | 默认 | 去重 |
  |---|---|---|
  | Kimi main | 253 / 0 / 22 / 0 / 41594 | 255 / 0 / 194 / 0 / 47148 |
  | Kimi main，wide（mtpr 8192） | 254 / 0 / 74 / 0 / 41702 | 255 / 0 / 261 / 0 / 47356 |
  | Kimi hybrid | 256 / 2 / 325 / 12 / 50213 | 256 / 2 / 417 / 12 / 58518 |
  | Kimi hybrid，wide | 256 / 1 / 504 / 8 / 51025 | 256 / 2 / 454 / 12 / 58979 |
  | DeepSeek-V4.1-Flash EP4 main | 253 / 0 / 21 / 0 / 43869 | 255 / 0 / 194 / 0 / 49724 |
  | DeepSeek-V4.1-Flash EP4 hybrid | 256 / 2 / 321 / 12 / 51776 | 256 / 4 / 477 / 20 / 60905 |

### 正确性

- `test_mega_moe_gfx942.py --dedup` 测三条新路径：「main dedup」「hybrid dedup」（强制去重）与
  「counts」（传 counts，路径与去重都自动选）。
  - Kimi EP8、DeepSeek-V4-Flash EP8、`--world 4 --model DeepSeek-V4.1-Flash` 各 120 项检查全部通过。
  - 覆盖 eager 与 CUDA graph、per-1x128 与 per-token，以及满容量 all_to_one。
  - 拒绝用例「small_M 上强制去重」通过。
- 不带 `--dedup`：Kimi 66 项全部通过，含拒绝用例「实例未开启时强制去重」。
- 另与 FP32 参考对比，同一实例上逐次切换默认与去重，main 与 hybrid 全部通过：
  - Kimi EP8、DeepSeek-V4-Flash EP8、DeepSeek-V4.1-Flash EP4（mtpr 4096）；DeepSeek-V4.1-Flash EP4
    mtpr 16384（wide，12288 / 16384 行与不规则行数）。
  - 8 组各卡行数：均匀 1–4096、单卡 prefill、只有一卡有行、不规则含空卡；每组含 padding 行、无效 id
    与 NaN 行。再交替连续调用两遍。
  - 去重的最大 err/rms 比默认至多大 0.013（阈值 0.02）；无路由的行为 0，NaN 行保持非有限。
- 调试中修的两个 bug：
  - mega.py：route table 的 descriptor 变量被后面读 peer 表的循环同名覆盖，读到的全是 0。于是没有
    一条路由被当作同卡，也就没有 arrival，第一次去重调用就挂住。
  - large_m/down.py：`flush()` 里取源卡 out 基址的 `shuffle_idx`（ds_bpermute）放在了 `if last:`
    分支内。非活跃的源 lane 读回 0，基址成了 0；hybrid 从 1024 行起（开始有 large_M 任务）在低地址
    memory fault。改为分支前取。

### 性能

8× MI325X，uniform 路由，连续调用。每卡取逐次调用的中位数，再取最慢的卡；3 轮再取中位数，单位
µs / 层。路径取 `RoutePolicy` 会选的：最忙卡 ≥ 75% 时走 main，其余走 hybrid。

**EP4 DeepSeek-V4.1-Flash，与 SDMA 提交 7c8930dbf 对比**

在同一台机器上，用 7c8930dbf 的 worktree（`sdma=True`）跑同一组用例。默认列取自本分支；「SDMA vs 默认」
用那棵树自己的默认列，两者相差不到 2.6%（14 个用例中 11 个在 1.5% 以内）。最后一列是该提交信息中的
MI300X 结果。

| 各卡行数 | 路径 | 默认 | 去重 | SDMA | 去重 vs 默认 | SDMA vs 默认 | 去重 vs SDMA | MI300X SDMA vs 默认 |
|---|---|---|---|---|---|---|---|---|
| 128 | hybrid | 492 | 525 | 522 | +6.7% | +7.3% | +0.7% | +6.7% |
| 256 | hybrid | 540 | 540 | 566 | −0.1% | +6.1% | −4.6% | +5.6% |
| 512 | hybrid | 656 | 626 | 665 | −4.6% | +2.8% | −5.9% | +6.8% |
| 1024 | hybrid | 1029 | 845 | 873 | −17.9% | −14.8% | −3.3% | +1.2% |
| 2048 | hybrid | 1632 | 1525 | 1531 | −6.5% | −4.1% | −0.4% | +2.1% |
| 3072 | hybrid | 2337 | 2123 | 2129 | −9.2% | −9.2% | −0.3% | −13.7% |
| 4096 | hybrid | 2801 | 2415 | 2290 | −13.8% | −16.2% | +5.5% | −13.9% |
| 6144 | hybrid | 4075 | 3541 | 3573 | −13.1% | −12.0% | −0.9% | −7.9% |
| 8192 | hybrid | 5353 | 4604 | 4264 | −14.0% | −18.9% | +8.0% | −12.8% |
| 12288（mtpr 16384） | hybrid | 7586 | 6772 | 6189 | −10.7% | −18.4% | +9.4% | −12.6% |
| 16384（mtpr 16384） | hybrid | 10578 | 8926 | 8026 | −15.6% | −24.1% | +11.2% | −14.9% |
| 4096，2，2，2 | main | 1935 | 1384 | 1397 | −28.5% | −27.7% | −0.9% | −26.5% |
| 8192，2，2，2 | main | 3403 | 2425 | 2397 | −28.7% | −29.7% | +1.2% | −24.8% |
| 8192，8192，2，2 | hybrid | 4495 | 3221 | 3121 | −28.3% | −30.5% | +3.2% | −24.2% |

- 512 到 6144 行以及三个不均衡用例，去重与 SDMA 相差在 ±3.3% 内，或去重更快。只有 4096 行 SDMA
  快 5.5%。
- 8192 到 16384 行，SDMA 快 8–11%。
- 128 行两者都慢约 7%；304 CU 上 256 行及以下由 small_M 处理。
- 256 与 512 行，SDMA 慢 3–6%，去重持平或快 5%。
- 去重不限于 EP4 与 per-1x128，也不需要 SDMA 队列。
- 本机（MI325X）上 SDMA 在 1024 / 2048 行就已更快，MI300X 上则慢 1–2%。

**EP8，与 SDMA EP8 移植（`tq/megamoe-kimi31pro-sdma` 4991b76a8）对比**

SDMA 列来自之前在本机的测量；它与那次自己的默认列比较。

DeepSeek-V4-Flash：

| 各卡行数 | 路径 | 默认 | 去重 | SDMA | 去重 vs 默认 | SDMA vs 默认 | 去重 vs SDMA |
|---|---|---|---|---|---|---|---|
| 128 × 8 | hybrid | 192 | 198 | 229 | +2.9% | +21.2% | −13.4% |
| 512 × 8 | hybrid | 358 | 373 | 403 | +4.1% | +15.0% | −7.5% |
| 1024 × 8 | hybrid | 606 | 633 | 648 | +4.5% | +8.9% | −2.2% |
| 2048 × 8 | hybrid | 994 | 1043 | 1080 | +5.0% | +11.2% | −3.5% |
| 4096 × 8 | hybrid | 1574 | 1694 | 1713 | +7.6% | +8.3% | −1.1% |
| 8192 × 8 | hybrid | 2777 | 2981 | 2841 | +7.3% | +2.7% | +4.9% |
| 4096，其余 7 卡各 2 | main | 888 | 751 | 873 | −15.4% | −0.8% | −13.9% |
| 8192，其余 7 卡各 2 | main | 1629 | 1398 | 1368 | −14.2% | −15.7% | +2.1% |
| 4 卡 8192，4 卡 2 | hybrid | 2185 | 2144 | 1993 | −1.9% | −7.0% | +7.6% |

Kimi-K3.1-Pro：

| 各卡行数 | 路径 | 默认 | 去重 | SDMA | 去重 vs 默认 | SDMA vs 默认 | 去重 vs SDMA |
|---|---|---|---|---|---|---|---|
| 128 × 8 | hybrid | 622 | 622 | 681 | −0.1% | +14.7% | −8.7% |
| 512 × 8 | hybrid | 987 | 1024 | 1049 | +3.8% | +6.9% | −2.3% |
| 1024 × 8 | hybrid | 1912 | 1961 | 1985 | +2.6% | +4.8% | −1.2% |
| 2048 × 8 | hybrid | 2720 | 2863 | 2783 | +5.3% | +2.1% | +2.8% |
| 4096 × 8 | hybrid | 4703 | 4937 | 4860 | +5.0% | +3.7% | +1.6% |
| 8192 × 8 | hybrid | 9198 | 10033 | 9982 | +9.1% | +9.4% | +0.5% |
| 4096，其余 7 卡各 2 | main | 1958 | 1501 | 1500 | −23.4% | −23.0% | +0.0% |
| 8192，其余 7 卡各 2 | main | 3392 | 2684 | 2658 | −20.9% | −21.9% | +1.0% |
| 4 卡 8192，4 卡 2 | hybrid | 5758 | 5457 | 5366 | −5.2% | −6.9% | +1.7% |

- 各卡行数相同时，去重省下的流量本来就藏在 GEMM 后面；多出的 pool 往返等开销使它慢 0–9%。SDMA 也慢。
- 一卡 prefill 时，7 张卡的 combine 都挤向这张卡的入向链路，去重快 14–23%。它与 SDMA 相当；DSV4 的
  4096 一卡 prefill 时 SDMA 只快 0.8%，去重快 15%。

**EP8 不均衡程度（定 `dedup_pct`）**

| 各卡行数 | 最忙卡占比 | DSV4 hybrid | 去重 | 差 | Kimi hybrid | 去重 | 差 |
|---|---|---|---|---|---|---|---|
| 2048，其余 7 卡各 2 | 99% | 515 | 441 | −14.3% | 1182 | 935 | −20.9% |
| 1024，其余 7 卡各 2 | 99% | 320 | 285 | −11.0% | 765 | 686 | −10.4% |
| 2 卡 8192，6 卡 2 | 50% | 2043 | 1793 | −12.2% | 4847 | 3751 | −22.6% |
| 1024，1024，512，512，256，256，128，128 | 27% | 432 | 388 | −10.3% | 1018 | 1000 | −1.8% |
| 4 卡 4096，4 卡 2 | 25% | 1292 | 1320 | +2.2% | 2926 | 2909 | −0.6% |
| 8192，7 卡 4096 | 22% | 2156 | 2043 | −5.2% | 6209 | 6446 | +3.8% |
| 4 卡 4096，4 卡 2048 | 17% | 1400 | 1397 | −0.2% | 3897 | 4000 | +2.7% |
| 6 卡 4096，2 卡 2 | 17% | 1423 | 1462 | +2.7% | 3956 | 4146 | +4.8% |

99% 的两行走 main 时，去重快 12–21%。

**`dedup_pct`**：

- 最忙卡占比 ≥ 25% 时，去重除一处外都更快；例外是 DSV4 的 4 卡 4096 + 4 卡 2，hybrid 慢 2.2%。
- 占比 17–22% 时，−5% 到 +5%。
- 均匀分布（12.5%）时慢。

所以 `dedup_pct` 从 75 改为 25：EP4 每次调用都去重，EP8 在最忙卡 ≥ 25% 时去重。

**满容量，all_to_one**（测试中，eager，ms）：

| 配置 | main | main 去重 | hybrid | hybrid 去重 |
|---|---|---|---|---|
| Kimi EP8，mtpr 8192 | 86.8 | 76.7（−11.5%） | 70.9 | 64.2（−9.6%） |
| DeepSeek-V4-Flash EP8，mtpr 16384 | 52.0 | 46.3（−10.9%） | 42.1 | 36.6（−12.9%） |
| DeepSeek-V4.1-Flash EP4，mtpr 16384 | 38.6 | 33.4（−13.3%） | 35.2 | 26.9（−23.5%） |

### 未做

- hybrid 去重 kernel 的 SGPR spill 增加（Kimi 325 → 417）；DeepSeek-V4.1-Flash EP4 的 VGPR spill
  从 2 增至 4。
- 去重后，两卡 prefill 时 main 比 hybrid 最多快 6%：EP4 8192，8192，2，2 为 3049 vs 3221；EP8 Kimi
  2 卡 8192 为 3516 vs 3751。policy 在这些用例走 hybrid；去重时可单独调 `hybrid_main_pct`。
- EP4 每卡 8192 行以上，SDMA 仍快 8–11%。SDMA 的交换本身也去重（每个 (token, 卡) 一份 x、一行和），
  两者跨卡字节相同，这部分差距来自拷贝引擎（搬运不占 CU、与 GEMM 重叠）。总结与分析见
  [mega_moe_gfx942_dedup_vs_sdma.md](mega_moe_gfx942_dedup_vs_sdma.md)。
- `dedup_pct` 只用合成的 uniform 路由定过，需在 sglang 接入后用真实专家分布再调。
- MI300X / MI308X 未测。

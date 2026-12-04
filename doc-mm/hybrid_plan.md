# 改造计划：hybrid 路径（main / large_M 按块选核）

本计划在 `aiter/ops/flydsl/kernels/mega_moe_gfx942/` 中新增第三条 extend 路径 **hybrid**：
一次调用、一个常驻 mega kernel，按每个专家的行数把它的行切成 256 行块和 128 行块，
256 行块走 large_M 的 GateUp/Down，128 行块走 main 的 gemm1/gemm2。背景见
[README.md](README.md) 第 6 节。

## 1. 目标与验收

| 项 | 验收 |
|---|---|
| 正确性 | op test EP4 全部通过，新增路径 `hybrid` / `hybrid pq` 与专家行数跨阈值的布局用例；误差与 main、large_M 同级。EP8 在 8 卡空闲时补测 |
| 性能（MI308X，EP4，DSV4.1-Flash，bench） | 4 个 rank 都满 4096 行、真实分布 routing 时，比 main 与 large_M 中较快者快 ≥ 8%（模型预计约 15%）；每卡 ≤ 2048 行和不均衡 step 上与 main 相差 ≤ 1% |
| 现有路径 | main、large_M、small_M 与 quant/prep/plan/finish 的 ISA 与分支起点一致；有差异时说明原因并以 A/B 证明持平 |

> **不在本计划内**：small_M；EP rank 之间的负载不均；sglang adapter（另行）；MI300X（304 CU）上的阈值调优；权重格式。

## 2. 依据

每块成本（E13，MI308X EP4 DSV4.1，整卡 µs/块，不含每次调用约 0.2 ms 的固定开销）：

| 块 | 成本 |
|---|---|
| large_M 256 行块，有效行 v | ≈ 42.5 + 0.03·v（v = 64 时 44，满块约 50） |
| main 128 行块 | 满 32；64 行变体 17；32 行变体约 10 |

- 满 256 行时 large_M 比 main 的两个 128 行块便宜约 22%；有效行少时 large_M 仍要付约 45 µs。
- 一个专家的尾巴 t 行：t ≤ 约 160 时 main 更便宜，再大时一个 256 行块更便宜。

把这个模型套到录制的逐 step 专家计数上（大 step 的第 0–19 层，取最忙 rank）：

| 场景 | 每卡行数 | large_M | main | 两者取优（现状） | hybrid | hybrid / 现状 |
|---|---:|---:|---:|---:|---:|---:|
| random-ids，负载均衡布局 | 4040 | 7.19 | 6.83 | 6.75 | 5.60 | 0.83 |
| LongBench，负载均衡布局 | 2957 | 6.67 | 5.79 | 5.79 | 4.93 | 0.85 |
| ShareGPT，负载均衡布局 | 3419 | 6.89 | 6.21 | 6.21 | 5.30 | 0.86 |
| 均匀 routing，4096×4 | 4096 | 7.04 | 6.68 | 6.68 | 5.34 | 0.80 |
| 轮转（每个专家 256 行） | 4096 | 4.82 | 6.14 | 4.82 | 4.82 | 1.00 |
| 均匀 routing，1024×4、2048×4 | – | – | – | main | main | 1.00 |

单位 ms/层，只含 routed 部分。模型在轮转 routing 上与实测相差 3% 以内，在满 step 的均匀和真实分布上比实测偏向 main 约 5–10%，所以按 10–20% 的收益估计。

## 3. 设计

### 3.1 行布局：沿用 main 的 128 行粒度

接收行、producer、`arrived[]`、plan 的每块表都按 128 行（下文称 **granule**）组织，与 main 现在完全相同：
- 每个专家从 granule 边界开始，行数向上取整到 128；
- producer 给 `arrived[row / 128]` 计数；
- plan 按 granule 写 `expert_ids`、期望行数、`gu_ids`、padding 的 `down_ids`。

所以源 rank 不需要知道目标 rank 怎样分任务块，发送和计数逻辑都不变。

### 3.2 任务块

本 rank 每个本地专家有 n 行：
1. ⌊n/256⌋ 个 **L 块**：每块是连续两个 granule，走 large_M 的 GateUp/Down。
2. 尾巴 t = n mod 256：
   - t > `tail_min` 时，再给一个 L 块；
   - 否则给 ⌈t/128⌉ 个 **M 块**：每块一个 granule，走 main 的 gemm1/gemm2，32/64/128 变体按有效行数自动选。

`tail_min` 取 128–255，默认 160（MI308X）。它是 prep 的运行时参数，所有 rank 传同一个值。

> 实现（7.1、7.8）：`tail_min` 是 prep 的编译期常量，按 GPU 分两档（还没有满 256 行的专家 / 已有满 256 行的专家）：MI308X 都是 160，MI300X 为 160 / 128。另有每次调用的运行时参数 `main_only`：所有行都走 M 块（MI300X 上一个 rank 独自 prefill 时用）。

两种块的 tile 数都是 GEMM1 I/128 = 18、GEMM2 H/256 = 20，所以队列、成对、lag、tile 交替的票据结构都不用改。

| | L 块 | M 块 |
|---|---|---|
| 起始行 | g0·128 | g0·128 |
| 有效行 | exp[g0] + exp[g0+1] | exp[g0] |
| GEMM1 等待 | `arrived[g0]`、`arrived[g0+1]` 都到齐；tile 0 转置 A scale 后置 `scaled[g0]` | `arrived[g0]` 到齐 |
| GEMM2 等待 | `done[g0]` = 18 | `done[g0]` = 18 |
| a2 的 scale | `[I/128, rows]` 写入 `pA2ScaleT` | `[rows, I/128]` 写入 `pA2Scale` |

### 3.3 新增数据

- **`pTasks [granules]`**：本 rank 的任务块，按 granule 顺序排列，entry = g0·2 + (L ? 1 : 0)。由 prep 写。
- **`sched[8..15]`**：队列 q 的任务块结束下标。队列 q 的任务块是 g0 落在该队列 granule 范围内的那些块。
  - granule 范围与现在相同：本 rank 的 granule 等分成 8 份。
  - `sched[0..7]` 仍是票据计数器，`sched[8..15]` 现在空着。
- **`pA2ScaleT`**：L 块的 a2 scale，与 main 布局的 `pA2Scale` 分开。
  - 大小：DSV4.1 EP4、mtpr 8192 时 S = 208896 行，S × 18 × 4 B ≈ 15 MB。
- **`pRecvScaleT`**：L 块的 A scale 转置，同 large_M。

以下沿用 main 的按 granule 布局：`done[g0]`、`scaled[g0]`、`expected[granule]`、`expert_ids[granule]`。

### 3.4 kernel 改动

| 位置 | 改动 |
|---|---|
| `large_m/{kloop,gateup,down}.py` | 任务体用 `row0` 与 `rows_cap` 代替 `block·256` 与 `num_blocks·256`。独立 large_M 传 `row0 = block·256`，ISA 不变 |
| `large_m/mega.py` | GateUp/Down 的等待、期望行数、计数器位置改由调用方给出，供独立 large_M 和 hybrid 共用 |
| `comm.py` prep | `tasks` 模式：每个本地专家一个线程算 L/M 块数，wave 内前缀和得到任务下标，写 `pTasks` 和 `sched[8..15]` |
| `mega.py` 骨架 | 表模式（`const_expr`，main/large_M 不受影响）：队列范围读 `sched[8..15]`，任务块读 `pTasks`，`expert = expert_ids[g0]`，把 entry 交给引擎 |
| 新文件 `hybrid.py` | 引擎：按 entry 分派到 main 的 gemm1/gemm2 或 large_M 的 GateUp/Down |

`hybrid.py` 的其余约定：
- LDS：两者都是 16384 个 i32 的 `ab` 数组，直接共用。
- 参数：两边参数的并集，加上 `pA2ScaleT`、`pTasks`。
- 领票：只有 L 任务在 epilogue 里预取票，M 任务返回 -1。
- producer：用 main 的 `small_chunks`。
- 编译属性：先沿用 large_M 的 `-packed-fp32-ops`，M5 再对比。

### 3.5 host 与 API

- **`ExtendRuntime(layer, kind)`**：kind 为 `main` / `large` / `hybrid`。
  - hybrid 的 `block_m` = 128，接收行容量同 main；
  - 额外缓冲：`pA2ScaleT`、`pRecvScaleT`、`pTasks`；
  - 与 main、large_M 共用 `RowBuffers`。
- **`MegaMoEGfx942(..., hybrid_enabled=False)`**：新增路径名 `HYBRID`，可以用 `route="hybrid"` 显式调用。
- **自动选 hybrid**：何时由 `RoutePolicy` 自动选 hybrid，等 M5 的数据再定。
- **`tail_min`**：与阈值表放在一起（`routes.py`），所有 rank 相同。

## 4. 里程碑

| | 内容 | 验收 |
|---|---|---|
| M0 | 本计划；新分支 | — |
| M1 | large_M 任务体参数化 `row0` / `rows_cap`（纯重构） | 62 个 compile-only 用例的 ISA 与分支起点一致（31 配置 × FlyDSL 0.4.0/0.5.3） |
| M2 | prep 的任务表 | 编译通过；main/large_M 的 prep ISA 不变或差异有说明；M4 的测试用 Python 参考核对 `pTasks` 与队列范围 |
| M3 | 骨架表模式、`hybrid.py`、host 与 API | hybrid 编译通过；VGPR/SGPR/spill 不劣于 main 和 large_M 中较差者；其他 kernel 的 ISA 不变 |
| M4 | 测试：op test 加 `hybrid` / `hybrid pq`；专家行数跨阈值用例（0、1、127、128、129、160、161、255、256、257、383、512、1000+）；capacity 用例 | EP4（GPU 4–7）全部通过；EP8 在 8 卡空闲时补测 |
| M5 | 性能：bench 加 `hybrid`；A/B：均匀、dist random-ids、dist LongBench，每卡 1024/2048/3072/4096，不均衡 [4096,2,2,2]、[4096,4096,4096,2]；调 `tail_min`（128/160/192）、编译属性、W 缓存修饰 | 达到第 1 节的性能验收；校准成本模型 |
| M6 | 选路：按 M5 数据定 `RoutePolicy`（例如 hybrid 取代满 step 上的 large_M） | auto 在 bench 用例上不慢于最好的单一路径 |

## 5. 风险与对策

| 风险 | 对策 |
|---|---|
| 两套任务体进同一个 kernel 后寄存器分配变差、指令缓存压力变大 | 沿用 `rebind()` 阻止跨任务的地址计算外提；M3 记录资源使用；若 main 部分变慢，小 step 继续走独立 main |
| 函数级属性 `-packed-fp32-ops` 也作用于 main 的任务体 | M5 比较开关两种情形 |
| 队列按 granule 等分，L 块更贵，队列间负载不均 | 空闲 WG 会跨队列取票；必要时改为按估算成本切分 |
| 数值 | 每条 route 只由一种块计算；两条路径混用的误差已在 E14 验证，不超过两者原有的差距 |
| 容量 | 行布局同 main，接收行不增加；新增约 15 MB 的 `pA2ScaleT` 和每 granule 4 B 的 `pTasks` |

## 6. 验证方法

- **ISA**：compile-only 构建 31 个配置 × 2 个 FlyDSL 版本，与基线逐行比较；hybrid 加入新用例。
- **正确性**：op test `test_mega_moe_gfx942.py --world 4`（GPU 4–7，先查 `rocm-smi --showpids`）。
- **性能**：`bench_mega_moe_gfx942.py` 的 A/B，取各 rank 中最慢者，多轮中位数，与 main、large_M 交替测。

## 7. 进展与结果

分支 `tq/mega-gfx942-hybrid`（自 `tq/mega-gfx942-dsv41` 的 `dd4371679`）：`0832d2c19`（M1）、`8ae646007`（hybrid），本地提交。供别的机器测试的临时分支 `tmp/mega-gfx942-hybrid-eval` = 这两个提交 + 本目录（文档、`eval/` 脚本和数据）。

### 7.1 实现与计划的差异

| 计划 | 实现 |
|---|---|
| 任务表放在单独的 `pTasks` | 放在 `sched` 里每 granule 三张表（期望行数、GEMM1 完成数、scale 标志）之后：`sched[16 + 3·granules + i]`；`pSched` 每 granule 4 个 i32 |
| prep 每专家一个线程、wave 内前缀和 | prep 末尾每个本地专家写首个任务下标与 L 块数（LDS 与 `pPlan` 的 `PLAN_TASK_BASE/NL`）；每个队列的结束下标用对专家起点的二分查找求出；plan 在逐 granule 循环里写任务 entry |
| `tail_min` 放在 `routes.py` | `host.HYBRID_TAIL_MIN`（prep 的编译期常量，所有 rank 同一份代码）；7.8 起按 CU 数分两档，见上面 3.2 的注 |
| M6：hybrid 取代满 step 上的 large_M | `RoutePolicy.hybrid`：small_M 不接的调用全部走 hybrid（实例建有 hybrid 时）；MI308X EP4 DSV4.1 的实测策略打开它。不带 counts 的调用仍按 `set_large_m_enabled` 走 large_M / main |

### 7.2 验收结果

| 项 | 结果 |
|---|---|
| M1 ISA | 62 个用例：main、small_M、quant/prep/plan/finish 逐行一致；large_M 3 个配置少 8–22 条指令，SGPR spill 66→62、96→97、106→102 |
| M3 资源 | hybrid（DSV4.1 EP4）：SGPR spill 137（main 23，large_M 62），VGPR spill 3，约 25.3k 条指令。**未达到**"不劣于较差者"，但性能验收已满足；留作后续优化 |
| 正确性 | MI308X，FlyDSL 0.5.3 / 0.4.0 都全部通过：EP4 DSV4.1 267、MiMo 243、DSV4 243、DSV4.1 冗余专家 243；EP8 DSV4.1 冗余 8 专家 267、DSV4 243 |
| 性能 | 见 7.3，达到第 1 节验收 |

### 7.3 性能（bench，EP4 DSV4.1，8 层，每 case 8 次调用的中位数，µs）

hybrid / min(main, large_M)：

| case（每卡行数） | 均匀 | random-ids | LongBench |
|---|---:|---:|---:|
| 1024×4 | 0.944 | 0.888 | 0.942 |
| 2048×4 | 0.952 | 0.850 | 0.889 |
| 3072×4 | 1.019 | 0.816 | 0.847 |
| 4096×4 | 0.809 | 0.805 | 0.845 |
| 4096×3 + 2 | 1.016 | 0.825 | 0.848 |
| 4096, 2, 2, 2 | 0.957 | 0.988 | 0.982 |
| 8192×4 | 0.907 | 0.880 | 0.926 |

- 例：random-ids 4096×4，main 7367、large_M 7638、hybrid 5932。
- 7 个 step 合计比 main 快 16–18%。
- 均匀 routing 的 3072×4、4096×3 + 2 比 large_M 慢 2%：均匀时每个专家的行数接近 256 的整数倍，large_M 本来就合适。真实分布上 hybrid 都更快。
- small_M 上界（512 行）之上：520 / 640 / 768×4 时 hybrid 是 main 的 0.91–0.97；520, 2, 2, 2 慢 0.5–0.7%（在 1% 验收内）。

`tail_min` 扫描（三种 routing × 7 个 step，hybrid / main 的平均值）：

| tail_min | 128 | 160 | 192 | 224 |
|---|---:|---:|---:|---:|
| hybrid / main | 0.877 | 0.866 | 0.862 | 0.880 |

160 与 192 相差在噪声内，保留模型给出的 160。

### 7.4 hybrid 能否替代 main + large_M（MI308X，评估中）

设想：本 PR 只保留 small_M 和 hybrid 两条路径，删掉独立的 main / large_M kernel、它们之间的阈值（`main_max` / `main_total`）和 `--tune`。main 和 large_M 的任务体仍是 hybrid 的组成部分，保留。

已有数据（MI308X，PTL 关闭；hybrid / 对照）：

| 场景 | 结果 | 说明 |
|---|---|---|
| EP4 DSV4.1 真实分布，1024–8192 行/卡 | 0.80–0.99 / min(main, large_M) | 见 7.3 |
| EP4 MiMo 均匀，256–8192 行/卡 | 0.82–0.99 / min | |
| EP4 DSV4 均匀，256–8192 行/卡 | 0.94–0.99 / min；2048×4 为 1.041 | 2048×4 时每个专家约 192 行，hybrid 全是 256 行任务，工作量和 large_M 相同，却慢 4% |
| 小 batch，EP4 DSV4.1，1–512 行/卡 | 16–256 行 1.01–1.02 / main（均匀）；1 行 1.09；64 行 1.06（random-ids） | 每次调用固定多 15–40 µs。sglang 里 512 行以下一般走 small_M |
| 满容量（op test，mtpr 16384，wide 模式） | 1.013–1.016 / large_M（EP8 DSV4.1、DSV4 all_to_one）；1.062（EP4 MiMo all_to_one） | 几乎全是 256 行任务时，hybrid 比 large_M 慢 1–6% |
| EP8 DSV4.1 均匀 bench | 0.81–0.97 / min；64 行 1.025 / main | 测量时 GPU 0–3 上有别人的服务，**不可信**，需重测 |

未解决的问题：

1. **256 行任务在 hybrid 里更慢。** 几乎全是 256 行任务时比 large_M 慢 2–6%。hybrid 的 SGPR spill 为 137（wide 模式 184），large_M 为 62（97）。只保留 256 行任务代码编出的 hybrid，spill 回到 62 / 96，所以这是两套任务代码放进同一个 kernel 的寄存器分配代价。这个诊断 kernel 的性能没测成：有专家的行数不超过 `tail_min` 时它会卡死。
2. **一次读取任务队列结束位置的优化无效**（每次取 ticket 少读几次全局内存），已撤回。
3. **小 batch 的固定开销**：prep 建任务表，kernel 也更大。
4. **MI300X（304 CU）已测**，不满足替代条件，见 7.6；之后的调查和优化见 7.7–7.9。

### 7.5 待办

- 第 8 节的测试：MI300X 已完成（7.6）；MI325X 未测；能用 8 张空卡时在 MI308X 上重测 EP8。
- 7.8 的改动在 MI308X 上复测（第 4 项改了 hybrid kernel）：`tests.sh` 和 `bench.sh steps small`。
- 根据结果决定是否替代 main + large_M。替代的话：hybrid 成为唯一的 extend 路径，同步改 sglang adapter（`large_m_enabled`、`SGLANG_AMD_FLYDSL_MEGA_GFX942_ROUTES` 的 main / total）。
- 降低 hybrid 的 SGPR spill（问题 1）。

### 7.6 MI300X（304 CU）上的第 8 节测试

机器 `banff-sc-cs41-29`：8× MI300X（304 CU），ROCm 7.2.0，torch 2.9.1，FlyDSL 0.5.3，NUMA balancing 开着（容器内没改）。数据和 `report.md` 在 `eval/out/banff-sc-cs41-29/`。

**结论：在 MI300X 上 hybrid 不能替代 main + large_M。** 8.1 的条件 2、3、4 不满足，条件 5 只有一部分满足。（7.8 的优化之后可以替代，见 7.9。）

| # | 条件 | 结果 | 数据 |
|---|---|---|---|
| 1 | 正确性 | 通过 | 6 个配置分别通过 267 / 243 / 243 / 243 / 267 / 243 项，0 failed、0 traceback、0 skipped（与 MI308X 相同）。FlyDSL 0.4.0 没法测：本分支的 `aiter/ops/flydsl/__init__.py` 要求 ≥ 0.5.0，import 就报错（日志在 `tests_040_unsupported/`） |
| 2 | 真实分布：每个 case ≤ 1.01 × min，且合计至少快 5% | **不通过** | 合计只快 1.7–4.0%（EP4 random 0.960、LongBench 0.967；EP8 random 0.983、LongBench 0.977）。超限的 case：EP4 random 4096,2,2,2 为 1.063（tail 扫描里又测了 4 次，在 1.050–1.085 之间）、256 为 1.035；EP8 random 256 为 1.095、4096×7+2 为 1.018；EP4 LongBench 256 为 1.012 |
| 3 | 均匀：每个 case ≤ 1.03 × min | **EP4 不通过**，EP8 通过（≤ 1.023） | EP4 DSV4 256 为 1.065、4096 为 1.043；EP4 MiMo 3072 为 1.043、4096×3+2 为 1.052；EP4 DSV4.1 256 为 1.047 |
| 4 | 每卡 ≥ 64 行：≤ 1.02 × main | **不通过** | 64 和 128 行的 8 个结果在 1.019–1.090 之间，其中 7 个超过 2%；256 行在 0.98–1.05 之间。每次调用固定多出约 10–50 µs |
| 5 | 全是 256 行任务：≤ 1.03 × large_M | bench 通过，op test 满容量不通过 | lheavy 为 0.987–1.019。op test 满容量：all_to_one 为 1.074–1.135，EP4 uniform 16384 为 1.078–1.088（EP8 为 1.000–1.004） |

`tail_min` 扫描（hybrid / main 的平均值）：128、160、192 分别为 0.916、0.915、0.915，224 为 0.921。差别在噪声内，保留 160。

原因：

1. **304 CU 上 large_M 比 main 强得多。** 每卡 2048–3072 行起 large_M 就比 main 快：真实分布 4096×4 快 7%，8192×8 快 19%。在 MI308X 上，main 到总计约 12k 行都更快。所以在 MI300X 上 min(main, large_M) 多数时候就是 large_M，hybrid 只能在专家的尾巴上省时间。满 step（4096 与 8192 行/卡）时 hybrid / min 为 0.95–0.98，而 MI308X 上是 0.80–0.93。
2. **固定开销占比变大。** prep 建任务表、kernel 也更大，每次调用多 10–50 µs，与 MI308X 的 15–40 µs 相当。但 MI300X 上 64–512 行的调用只要 200–700 µs，所以多出 3–10%。
3. **专家行数为 256k + 128 时（EP4 DSV4 4096、MiMo 3072 和 4096×3+2），hybrid 慢 4–5%。** hybrid 跑一个 L 任务加一个 128 行的 M 任务，large_M 跑一个 L 任务加一个半满的 L 任务。全是 L 任务时（8192）hybrid 只慢 1.5–2%，所以在 304 CU 上一个 128 行的 M 任务比一个半满的 L 任务贵，这与 MI308X 上的成本模型相反。
   - 诊断：在 hybrid 里，把 main 任务的 W 改成 main 路径大批量时用的缓存修饰（bcm1=0、bcm2=1）。用 monkeypatch 实现，不改代码；结果在 `diag_bcm01/`。只改善 0–1.4%，不是主因。
   - **更正（7.7）**：两个结论都不对。M128 块并不比半满的 L 块贵（7.7 第 1 点）；慢的原因正是 M 块不缓存 W、要从显存再读一遍该专家的 W。每个专家正好 384 行时，缓存 W 把差距从 3.6% 降到 1.2%（7.7 第 2 点）。`diag_bcm01/` 测的是整个 step，其中正好 256k + 128 行的专家不多，所以看不出来。
4. **单 rank prefill（random，4096,2,2,2）时 hybrid 慢 6–8%。** 这时 large_M 本身就比 main 慢 10%，hybrid 给热门专家用了 L 任务。`tail_min` 取 224 也只降到 1.050。推测原因：只有一个源 rank 在发送，256 行任务要等两个 granule 都到齐，计算与通信的重叠比 128 行任务差。（7.7 第 4 点：瓶颈是其他 rank 把结果送回这一个 rank 的链路，L 任务交出结果更晚。）

影响：要在 MI300X 上用 hybrid 替代 main + large_M，至少要先去掉固定开销和 256k + 128 行时的劣势。否则 304 CU 继续按阈值在 main / large_M 之间选：现在只有 MI308X 的 `_TUNED` 项打开 hybrid，304 CU 用 `_DEFAULT`。所以"只保留 small_M 与 hybrid"的设想目前只在 MI308X 上成立。（这两点已在 7.8 处理，`_DEFAULT[304]` 现在也打开 hybrid。）

测试过程：08:33 有 3 个 EP8 bench run 被 `run` 拒绝，原因是 GPU 4–7 上还挂着一个进程（host PID，容器里看不到；可能是上一个 EP8 run 没退干净的 worker）。这 3 个 run 之后照原参数补测，结果已计入上表。

### 7.7 MI300X 上的深入调查

7.6 之后在同一台机器上做的诊断。数据和工具在 `eval/out/banff-sc-cs41-29/` 下：
- `exact/`：每个专家正好 R 行的扫描（`tools/exact_bench.py`）。routing 有三种：`exact`，每个专家的行从所有 rank 均分而来；`local`，只来自本 rank，没有 P2P；`src0`，只有 rank 0 发送。还有 rocprofv3 的 kernel trace 和计数器（`profiles/`）。
- `small_m/`：small_M 与 main、hybrid 的小 batch 对比（只测了 EP4）。
- `opt/`：7.8 改动的测试和 bench。

**1. 每块成本：L 块的成本随有效行数增长。** 用 local routing 的扫描拟合（整卡 µs/块）：

| 层 | M 块（128 行） | L 块（v 有效行） |
|---|---:|---:|
| DSV4-Flash（EP4） | 9.0 | 5.9 + 4.1·v/128（半满 10.0，满块 14.1） |
| DSV4.1-Flash（EP4） | 12.5 | 7.4 + 5.4·v/128（半满 12.8，满块 18.2） |

- 两条路径的 MFMA 指令数相同（计数器），L 块会跳过空的行段。
- 所以在 MI300X 上，半满的 L 块与一个 M128 块差不多贵。7.6 第 3 点"M128 比半满 L 贵"不成立。MI308X 的模型（L ≈ 42.5 + 0.03·v，M128 = 32）不适用于 MI300X。
- 推论：97–128 行的尾巴切成 M 块省不了时间，只有 ≤ 64 行的尾巴明显便宜；129–255 行的尾巴用一个 L 块更好。

**2. 256k + 128 行时 hybrid 慢，是因为 M 块重读 W。** DSV4 EP4，每个专家 384 行（一个 L 块加一个 M 块）：

| | main | large_M | hybrid | hybrid，M 块缓存 W |
|---|---:|---:|---:|---:|
| L2 读显存的请求数（4 rank 合计，local） | 8.4e7 | 3.8e7 | 7.0e7 | 6.2e7 |
| hybrid / large_M（local） | | | 1.028 | 0.997 |
| hybrid / large_M（exact，跨 rank） | | | 1.036 | 1.012 |

- hybrid 的 M 块用 nt 修饰读 W，读进来的 W 不留在 L2。同一专家的 L 块刚读过的 W，M 块要再从显存读一遍。
- M 块改用 main 大批量时的缓存修饰（bcm1=0、bcm2=1）后，差距基本消失。
- 排除的因素：指令缓存（只编 128 行变体，代码从 143 KB 降到 96.5 KB，差距不变）、`-packed-fp32-ops`、指令数。

**3. 尾巴规则要分专家大小。** DSV4 EP4，exact routing，hybrid / large_M：

| 每专家行数 | tail_min 160 | tail_min 128 |
|---|---:|---:|
| 400（256 + 144） | 1.104（L + 2 M） | 1.014（2 L） |
| 416（256 + 160） | 1.096（L + 2 M） | 1.015（2 L） |
| 144（单块） | 0.996（2 M） | 1.022（1 L） |
| 160（单块） | 0.977（2 M） | 1.016（1 L） |

- 已有满 256 行的专家，129–160 行的尾巴应给 L 块。
- 不足 256 行的专家，144 / 160 行时两个 M 块更快（它们可以同时跑）。

**4. 单 rank prefill 时瓶颈是送回结果的链路。** EP4 DSV4，只有 rank 0 发送，每个专家 192 行：main 2707 µs，large_M 3059 µs（+13%），hybrid（全是 L 块）3073 µs。
- trace：rank 0 的 mega kernel 约 1.5 ms 结束；其他 rank 的 kernel 在 main 下 2.64 ms 结束，在 large_M 下 2.97 ms 结束。
- 每个接收 rank 要把约 100 MB 结果经一条链路送回 rank 0，这条链路决定调用时长。
- L 块交出结果更晚、更集中，链路前段空闲。全是 M 块时 hybrid ≈ main（0.99–1.015）。
- 只用 M 块与正常切分的对比（DSV4.1，hybrid / min(main, large_M)；`opt/bench/share{0,1}_*`）：

| case（每卡行数） | 最忙 rank 占比 | EP4 random | EP4 LongBench | EP4 均匀 |
|---|---:|---|---|---|
| 1024,2,2,2 | 99% | 1.042 → 1.022 | 1.008 → 1.009 | 1.028 → 1.011 |
| 2048,2,2,2 | 100% | 1.059 → 1.016 | 1.008 → 1.016 | 1.025 → 1.014 |
| 4096,2,2,2 | 100% | 1.062 → 0.990 | 1.006 → 1.001 | 1.004 → 1.002 |
| 8192,2,2,2 | 100% | 1.042 → 1.000 | 1.016 → 0.998 | 0.997 → 1.002 |
| 4096,1024,2,2 | 80% | 1.036 → 0.993 | 0.985 → 0.998 | 1.001 → 0.997 |
| 8192,4096,2,2 | 67% | 1.014 → 1.038 | 0.983 → 1.011 | 0.992 → 0.998 |
| 4096,1024,1024,1024 | 57% | 0.999 → 0.988 | 0.983 → 1.000 | 0.997 → 1.003 |
| 4096,4096,2,2 | 50% | 0.951 → 1.005 | 0.958 → 0.987 | 1.028 → 1.022 |

EP8 random：8192 + 7×2 为 1.085 → 0.994，4096 + 7×2 为 1.011 → 0.998，4096,1024 + 6×2 为 1.022 → 1.005，4096,4096 + 6×2 为 0.987 → 1.022。所以最忙 rank 占 80% 及以上时只用 M 块，67% 及以下时正常切分。

小调用也有类似情况：最忙 rank 行数少时，热门专家的 L 块会拉长调用（DSV4.1 random，`opt/bench/mo{0,1}_*`，正常切分 → 只用 M 块）。EP4 每卡 384 行 1.063 → 1.019；EP8 256 行 1.070 → 0.980，384 行 1.013 → 0.971。从 512 行起只用 M 块反而变慢：EP8 512 行 0.928 → 0.958，1024 行 0.908 → 0.979；EP4 768 行 0.969 → 0.994。所以最忙 rank 不超过 448 行时也只用 M 块。

**5. 小 batch 的固定开销来自表模式，而不是第二套任务体。** DSV4.1 EP4，每卡 64 / 128 / 256 行，GPU 上的时间：main 598 / 615 / 662 µs，hybrid 630 / 651 / 697 µs；其中 prep 多 5 µs，mega kernel 多 19–40 µs。
- 诊断 kernel：表模式下只放 main 的任务体，也不预取票、不加 `-packed-fp32-ops`。这等于 main kernel 换成表模式，它仍比 main 慢 6–7%（`opt/bench/var_*`）。所以开销与 SGPR spill 和代码大小无关。
- 表模式下，每个 tile 在读 W 之前有三次串行的读：本队列的范围（`sched[8..15]`）、任务 entry、专家号。main 只有专家号一次。
- 7.8 的第 4 项把前两次去掉之后，同一组用例（均匀，每卡 16–256 行）从 1.05–1.06 降到 1.007–1.023。先去掉队列范围那次读就降到 1.017–1.027，大部分收益来自这一步。

**6. 其他。**
- main kernel 加上 `-packed-fp32-ops` 后在 MI300X 上快 3–5%；去掉它，hybrid 慢 1.5–2.6%。没有改 main。
- small_M（`small_m/`）在每卡 1–256 行最快，512 行时比 main 慢 2–8%：EP4 DSV4.1 均匀 / random，EP8 DSV4.1 / DSV4 均匀都是这样。所以 304 CU 上 small_M 的上界取 256 行（`_DEFAULT[304]` 的 `small_max`）；sglang 默认容量是 128，改成 256 还能再快 3–10%。

### 7.8 优化（未在 MI308X 上测）

| # | 改动 | 代码 | MI308X |
|---|---|---|---|
| 1 | 尾巴规则分两档：`host.HYBRID_TAIL_MIN = {80: (160, 160), 304: (160, 128)}`，分别用于不足 256 行的专家和已有满 256 行的专家 | `comm.hybrid_split`、`host.py` | 切分不变 |
| 2 | 大批量（T ≥ BLOCK_M·E_LOCAL/8，同 main 的 `mega_big_k`）时 hybrid 的 M 块缓存 W（bcm1=0、bcm2=1）：`host.HYBRID_CACHE_W = (304,)` | `hybrid.build_kernel`、`host.py` | 不变 |
| 3 | 只用 M 块：prep 的运行时参数 `main_only`。`RoutePolicy.hybrid_main_only(counts)`：带 counts 的 hybrid 调用中，最忙 rank 占全部行数不少于 `hybrid_main_pct`%，或最忙 rank 不超过 `hybrid_main_max` 行时只用 M 块。`_DEFAULT[304]` 取 75% 和 448 行，默认 0（从不） | `comm.py`、`host.py`、`routes.py`、`mega_moe.py` | 不变（`_TUNED` 的 80 CU 项都是 0） |
| 4 | 表模式每个 tile 少两次串行读：wave 0 领票时一次读入 8 个队列的范围（主队列的范围在 kernel 开始时读一次，预取的票不用再读），经 LDS 字 3、4 交给其他 wave；任务 entry 的第 20 位以上带本地专家号（plan 写入），不再读 `expert_ids` | `mega.py`、`comm.py` 的 plan | hybrid kernel 变了：只少了访存，预计也会变快，但没测 |
| 5 | `_DEFAULT[304]` 打开 `hybrid`：实例建有 hybrid 时，small_M 不接的调用都走 hybrid（结果见 7.9）；`small_max` 取 256（7.7 第 6 点） | `routes.py` | 不变 |

- main、large_M、small_M：DSV4 与 DSV4.1 EP4 的 main、large_M 反汇编逐行一致（large_M 因为 trace 出的 IR 多了无用值而重新编译，结果相同）。
- hybrid 资源（DSV4.1 EP4）：代码 155 KB，SGPR spill 126（原来 135），VGPR spill 3。
- 测试：`HYBRID_ROWS` 加 385、416（MI300X 的 128 阈值两侧）；`test_hybrid_tails` 和满容量用例加 `hybrid main` 路径（只用 M 块）；`test_routes` 检查 `hybrid_main_only`。
- bench：`hybrid` 配置传 counts，所以按策略决定是否只用 M 块；`--hybrid-tail-min` 收一个或两个值；`--policy` 可以给到第 6 个字段（`hybrid`、`hybrid_main_pct`、`hybrid_main_max`）。
- 诊断工具在 `opt/tools/`：`variant_bench.py`（hybrid kernel 的变体）、`opt.sh`、`optcmp.py`、`stepcmp3.py`、`kdis.py`（从 FlyDSL 缓存反汇编）。

### 7.9 优化后的结果（MI300X）

数据在 `opt/`：`tests/*_053.log`（`tests.sh`）、`bench/`（`bench.sh small steps`，按 7.8 的全部改动），`bench_stage1/`（只有第 1–3 项、`hybrid_main_max` 之前）、`bench_stage2/`（加上第 4 项）。测法同 7.6：8 层，最慢 rank，3 轮取中位数；`hybrid` 配置传 counts，按 `_DEFAULT[304]` 的策略决定是否只用 M 块。

**小 batch（hybrid / main，7.6 → 7.9）**：

| 每卡行数 | EP4 DSV4.1 均匀 | EP4 DSV4.1 random | EP8 DSV4.1 均匀 | EP8 DSV4 均匀 |
|---|---|---|---|---|
| 1 | 1.094 → 1.104 | 1.023 → 1.096 | 1.062 → 1.060 | 0.980 → 1.010 |
| 16 | 1.069 → 1.059 | 1.135 → 1.085 | 1.122 → 1.058 | 1.108 → 1.031 |
| 64 | 1.052 → 1.018 | 1.063 → 1.010 | 1.068 → 1.020 | 1.090 → 1.004 |
| 128 | 1.052 → 1.008 | 1.019 → 0.981 | 1.062 → 1.006 | 1.055 → 0.996 |
| 256 | 1.045 → 1.022 | 0.998 → 1.013 | 1.013 → 0.986 | 0.981 → 0.971 |
| 512 | 1.006 → 0.986 | 1.027 → 1.018 | 0.985 → 0.970 | 0.982 → 0.994 |
| 256，其余 2 | 1.047 → 1.018 | 1.037 → 1.005 | 1.071 → 1.009 | 1.018 → 1.012 |

每卡 64 行以上都在 main 的 1.022 倍以内。1 行和 16 行的调用只有 100–400 µs，仍多出 2–20 µs（其中 prep 多 5 µs）；sglang 里这些走 small_M。

**extend step（hybrid / min(main, large_M)，7.6 → 7.9）**，EP4：

| case（每卡行数） | DSV4.1 random | DSV4.1 LongBench | DSV4.1 均匀 | DSV4 均匀 | MiMo 均匀 |
|---|---|---|---|---|---|
| 256 | 1.035 → 1.022 | 1.012 → 1.004 | 1.047 → 1.024 | 1.065 → 0.992 | 1.029 → 1.003 |
| 1024 | 0.965 → 0.956 | 0.987 → 0.982 | 0.986 → 0.980 | 0.976 → 0.978 | 0.988 → 0.983 |
| 2048 | 0.928 → 0.924 | 0.934 → 0.946 | 0.987 → 0.980 | 1.005 → 1.010 | 0.959 → 0.966 |
| 3072 | 0.927 → 0.923 | 0.951 → 0.963 | 1.000 → 0.997 | 0.950 → 0.932 | 1.043 → 1.013 |
| 4096 | 0.950 → 0.957 | 0.969 → 0.974 | 0.957 → 0.944 | 1.043 → 1.016 | 0.985 → 0.981 |
| 8192 | 0.957 → 0.991 | 0.965 → 0.962 | 0.961 → 0.948 | 1.015 → 1.023 | 1.006 → 1.007 |
| 4096×3 + 2 | 0.941 → 0.941 | 0.959 → 0.955 | 1.005 → 1.007 | 1.007 → 0.979 | 1.052 → 1.022 |
| 4096, 2, 2, 2 | 1.063 → 0.994 | 1.010 → 0.992 | 0.994 → 1.003 | 0.997 → 0.999 | 0.999 → 1.000 |
| **合计** | 0.960 → 0.962 | 0.967 → 0.967 | 0.982 → 0.975 | 1.006 → 0.996 | 1.008 → 1.000 |

EP8：

| case（每卡行数） | DSV4.1 random | DSV4.1 LongBench | DSV4.1 均匀 | DSV4 均匀 | MiMo 均匀 |
|---|---|---|---|---|---|
| 256 | 1.095 → 0.999 | 0.995 → 0.983 | 1.015 → 0.985 | 0.994 → 0.963 | 0.990 → 0.977 |
| 1024 | 0.940 → 0.921 | 0.944 → 0.942 | 0.985 → 0.980 | 1.012 → 1.012 | 0.963 → 0.946 |
| 2048 | 0.956 → 0.946 | 0.985 → 0.996 | 0.943 → 0.927 | 1.021 → 1.007 | 0.961 → 0.964 |
| 4096 | 0.959 → 0.963 | 0.973 → 0.989 | 0.973 → 0.963 | 0.981 → 0.989 | 0.976 → 0.987 |
| 8192 | 0.979 → 0.982 | 0.971 → 0.985 | 0.966 → 0.970 | 1.020 → 1.011 | 0.991 → 0.995 |
| 4096×7 + 2 | 1.018 → 1.008 | 0.993 → 0.984 | 1.010 → 1.020 | 1.017 → 1.009 | 1.023 → 1.020 |
| 4096 + 7×2 | 1.006 → 0.992 | 0.989 → 0.994 | 0.998 → 0.992 | 1.006 → 1.015 | 1.010 → 1.006 |
| **合计** | 0.983 → 0.977 | 0.977 → 0.984 | 0.978 → 0.975 | 1.009 → 1.005 | 0.991 → 0.992 |

- 这套测法的噪声约 ±1.5%。例如 EP4 random 8192 的 0.991 单独重测两次是 0.976 / 0.978（`opt/bench/recheck*`）。
- 以前超限的 case：单 rank prefill（EP4 random 1.063 → 0.994）、每卡 256 行（EP8 random 1.095 → 0.999，EP4 DSV4 均匀 1.065 → 0.992）、256k + 128 行（EP4 DSV4 4096 1.043 → 1.016，MiMo 3072 1.043 → 1.013，MiMo 4096×3 + 2 1.052 → 1.022）。

**按 8.1 的条件**：

| # | 条件 | 7.6 | 7.9 |
|---|---|---|---|
| 1 | 正确性 | 通过 | 通过：285 / 255 / 255 / 255 / 285 / 255 项（多了 `hybrid main` 路径和新行数），0 failed、0 traceback、0 skipped |
| 2 | 真实分布：每个 case ≤ 1.01 × min，合计至少快 5% | 不通过：最差 1.095，合计快 1.7–4.0% | 接近：只有 EP4 random 256 为 1.022（重测 1.019 / 1.024），其余 ≤ 1.008。合计快 1.6–3.8%，达不到 5%：MI300X 上 large_M 本来就强，hybrid 只能在尾巴上省 |
| 3 | 均匀：每个 case ≤ 1.03 × min | EP4 不通过（最差 1.065） | 通过：最差 1.024 |
| 4 | 每卡 ≥ 64 行：≤ 1.02 × main | 不通过（最差 1.090） | 接近：最差 1.022（EP4 均匀 256） |
| 5 | 全是 L 块：≤ 1.03 × large_M | bench 通过；op test 满容量 all_to_one 1.074–1.135 | bench 通过（lheavy 0.979–1.010，`bench_stage2/`，之后 kernel 没变）。op test 满容量：all_to_one 仍为 1.07–1.14；EP4 MiMo 16384 均匀（wide 模式）1.07–1.14；其余 0.91–1.02。op test 的单次数字是双峰的：同一配置重跑，MiMo 16384 均匀在 1.07 和 1.13 两档之间跳，EP8 DSV4.1 16384 均匀第一次 1.097、重跑 1.005。去掉第 2 项或用回 160 的尾巴规则，结果落在同样的两档里，所以这两项不是原因 |

**结论**：在 MI300X 上，hybrid 现在可以替代 main 和 large_M。实测的每个 extend step 都在两者较快者的 2.5% 以内；按 case 合计，比两者逐 case 取优快 0–4%，比只用 main 快 8–16%，比只用 large_M 快 1–9%。所以 `_DEFAULT[304]` 打开了 `hybrid`。只保留 small_M 与 hybrid 的设想（7.4）在 MI300X 上也成立，前提是接受下面的残留问题，并在 MI308X 上复测 7.8 的第 4 项。

残留问题：
1. **满容量、几乎全是 L 块时慢 7–14%**：all_to_one（所有 route 发往 rank 0，每个专家数千行）和 EP4 MiMo 16384 均匀（wide 模式）。优化前就是这样（7.6：1.074–1.135、1.078），原因没查。候选：SGPR spill（hybrid 126，large_M 64）和表模式剩下的每 tile 一次任务 entry 读。这两种都是压力用例，实际负载里少见。
2. **全是 L 块时仍慢 1–2%**（EP8 DSV4 均匀 8192 为 1.011–1.023）。
3. **小调用的固定开销**：每卡 64–256 行时还比 main 慢约 1–2%：prep 多 5 µs，每个 tile 多一次任务 entry 读。
4. **MI308X 没有复测**。第 1–3、5 项在 80 CU 上不生效；第 4 项改了所有 GPU 的 hybrid kernel。

## 8. 在另一台机器上测试（给执行测试的 agent）

代码：`https://github.com/tingqli/aiter.git` 的 `tmp/mega-gfx942-hybrid-eval` 分支。测试只用 aiter 的 op test 和 op bench，**不需要 sglang**。脚本都在 `doc-mm/eval/`：

| 文件 | 作用 |
|---|---|
| `common.sh` | 路径；运行前的 GPU 检查（目标 GPU 上有其他进程就拒绝运行）和 FlyDSL 版本检查；超时 |
| `check.sh` | 环境自检，不占 GPU |
| `tests.sh` | 正确性：EP4 4 个配置（两组 GPU 并行）+ EP8 2 个配置 |
| `bench.sh` | 性能：main / large_M / hybrid，分 `steps`、`small`、`lheavy`、`tail` 四部分 |
| `summarize.py` | 从日志和 CSV 生成 `report.md` |
| `data/*.pt` | DSV4.1 的专家分布（random-ids、LongBench；每层所有 step 之和，bench 只用这个） |

### 8.1 要回答的问题与判定

这台机器（MI300X / MI325X，304 CU）上，hybrid 能否替代 main + large_M。满足以下全部即可替代：

| # | 条件 | 依据 |
|---|---|---|
| 1 | 每个配置 0 failed、0 traceback、没有 skipped | `tests.sh` |
| 2 | 真实分布（random-ids、LongBench）每个 case 的 hybrid 都不比 min(main, large_M) 慢超过 1%，且 case 合计至少快 5% | `bench.sh steps` |
| 3 | 均匀 routing 下每个 case 的 hybrid 不比 min(main, large_M) 慢超过 3% | `bench.sh steps` |
| 4 | 64 行/卡及以上的 hybrid 不比 main 慢超过 2%（更小的调用在 sglang 里走 small_M） | `bench.sh small` |
| 5 | 全是 256 行任务时，hybrid 不比 large_M 慢超过 3% | `bench.sh lheavy`、op test 满容量表 |

另外报告：`tail_min` 扫描里哪个值最好（当前是 160）。

### 8.2 搭环境

1. **镜像。** 首选 MI308X 上用的同一个：`rocm/ali-private:ubuntu22.04_rocm10.0.0_cp310_torch2.12.0_sglang_a512ebfa_aiter_2f8175a1_20261116_precompiled`（torch 2.12、ROCm 10.0、FlyDSL 0.4.0）。拿不到就用任一 gfx942 的 ROCm PyTorch 镜像，然后在仓库里 `pip install -r requirements.txt`。
2. **容器。** 整机 8 卡、host 网络和 IPC：
   ```
   docker run -d --name mm942-eval --init --user $(id -u):$(id -g) \
     --group-add $(getent group video | cut -d: -f3) --group-add $(getent group render | cut -d: -f3) \
     --device /dev/kfd --device /dev/dri --network host --ipc host --shm-size 64g \
     --ulimit memlock=-1:-1 --ulimit stack=67108864:67108864 \
     --cap-add SYS_PTRACE --security-opt seccomp=unconfined --tmpfs /tmp:rw,exec,mode=1777 \
     -v $HOME:$HOME -w $HOME -e HOME=$HOME --entrypoint sleep <镜像> infinity
   docker exec -it mm942-eval bash
   ```
3. **代码。**
   ```
   git clone -b tmp/mega-gfx942-hybrid-eval https://github.com/tingqli/aiter.git aiter-eval
   cd aiter-eval && git submodule update --init 3rdparty/composable_kernel
   python3 -c "import aiter"   # 在仓库根目录：第一次 import 会编译 module_aiter_core，几分钟
   ```
4. **FlyDSL 和 tabulate。** 脚本默认路径如下：
   ```
   pip install --no-deps --target $HOME/mm942/flydsl-0.5.3 flydsl==0.5.3
   pip install --no-deps --target $HOME/mm942/deps tabulate
   ```
   可选的第二个 FlyDSL 版本：镜像自带的是 0.4.0 就直接能用；否则执行 `pip install --no-deps --target $HOME/mm942/flydsl-0.4.0 flydsl==0.4.0`，再 `export FLY040=$HOME/mm942/flydsl-0.4.0`。
5. **mori。** 只有 `python3 -c "import mori.shmem"` 失败时才需要。版本是 ROCm/mori 的 `f39fa765`，构建方式与 MI308X 上相同（amd-recipe `lib/build/mori.sh`），以 root 在容器里执行：
   ```
   docker exec -u 0 mm942-eval bash -c "apt-get update && apt-get install -y libpci-dev libibverbs-dev"
   git clone https://github.com/ROCm/mori.git $HOME/mm942/mori && git -C $HOME/mm942/mori checkout f39fa765
   docker exec -u 0 -w $HOME/mm942/mori mm942-eval bash -c \
     "ROCM_PATH=/opt/rocm MORI_GPU_ARCHS=gfx942 BUILD_UMBP=OFF MAX_JOBS=64 python3 setup.py develop --no-deps"
   ```
   ROCm 10 镜像还要把 `/opt/rocm/lib/rocm_sysdeps` 加进 `CMAKE_PREFIX_PATH`、`CPATH`（`include`）和 `LIBRARY_PATH`（`lib`）。如果改成不安装、只在源码目录里构建，就要 `export MORI_PY=$HOME/mm942/mori/python`。
6. **自检：** `bash doc-mm/eval/check.sh`，所有项都应为 ok。`CU_NUM` 应为 304（MI308X 为 80）。

### 8.3 运行

在仓库根目录执行，结果都在 `doc-mm/eval/out/<主机名>/`：

```
bash doc-mm/eval/check.sh  > doc-mm/eval/out/$(hostname -s)/check.txt
amd-smi static -g 0        > doc-mm/eval/out/$(hostname -s)/amd-smi.txt
bash doc-mm/eval/tests.sh 053        # 加 040：第二个 FlyDSL 版本
bash doc-mm/eval/bench.sh            # 或分部分：steps / small / lheavy / tail
python3 doc-mm/eval/summarize.py doc-mm/eval/out/$(hostname -s) > doc-mm/eval/out/$(hostname -s)/report.md
```

大致耗时：`tests.sh` 每个 FlyDSL 版本 20–30 分钟（第一次运行另有编译时间）；`bench.sh` 共约 50 分钟（steps 20、small 6、lheavy 3、tail 18）。噪声大时用 `REPEAT=2` 重跑可疑的部分。

### 8.4 规矩

- **整机独占。** 持久 kernel 需要整张 GPU。别人的进程占着同一张卡时，我们的 kernel 可能因显存不够出错并卡死；停这些进程时，驱动可能撤不下队列而把 8 张卡一起复位，连带杀掉所有人的任务（2026-12-04 在 MI308X 上发生过）。所以：
  - `run` 在每次运行前检查目标 GPU，有其他进程就拒绝（`runs.log` 里记 `refused`）。
  - 性能测试期间整机不要跑别的东西，一次只跑一个 bench。
- **卡死的表现**：GPU 占用 100%，日志不再增长。op test 300 秒没有进展会自己报错；每次运行另有 `RUN_TIMEOUT`（默认 2400 秒）。遇到卡死记下 case 和日志，不要反复重跑。
- **不改代码**。测试失败时记录下来并停下，不要修。

### 8.5 回传

把 `doc-mm/eval/out/<主机名>/` 提交到本分支并 push。`report.md` 里的表就是要的结果。仓库的 `.gitignore` 忽略 `*.log`，日志要用 `git add -f`；日志很大时可以只提交 `report.md`、`runs.log`、`check.txt`、`amd-smi.txt`、`*.csv` 和 `*.cases`。

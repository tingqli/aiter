# MegaMoEGfx942：main 与 large_M 路径设计

代码：`aiter/ops/flydsl/kernels/mega_moe_gfx942/`。本文说明 EP4 / EP8 MoE 层在 gfx942
（MI300X / MI325X / MI308X）上的两条"大批量"路径：**main** 和 **large_M**。它们共用同一套
调用流程、行缓冲和常驻 mega kernel，只在 GEMM 任务的实现上不同。

- 数据格式（a8w4）：激活 FP8 e4m3fnuz，每 1×128 一个 f32 scale；权重 MXFP4，每 1×32 一个
  e8m0 scale，加载层时由 `weights.py` 一次性转成 kernel 用的 fd2 排布。
- 支持的层（`protocol.LAYERS`）：H=4096 / I=2048（256 专家，top-6 / top-8：DeepSeek-V4-Flash、
  MiMo-V2.6-Flash）与 H=5120 / I=2304（384 专家，top-6：DeepSeek-V4.1-Flash），可带冗余专家。

## 1. 三条路径怎么选

| 路径 | 适用 | 形态 |
|---|---|---|
| small_M（`small_m.py`） | decode 级小批量 | 单个 kernel，占满整卡；本文不展开 |
| **main**（`main.py`） | 中等批量 | 5 个 kernel / 次；128 行块；W 直接流入寄存器 |
| **large_M**（`large_m/`） | 大批量（prefill） | 5 个 kernel / 次；256 行块；A、W 都经 LDS |

`routes.RoutePolicy.pick` 按**所有 rank 的行数**选路（每个 rank 拿到同一份计数，所以选择一致）：
最忙 rank ≤ `small_max` 走 small_M；否则最忙 rank > `main_max` 或总行数 > `main_total` 走
large_M；其余走 main。阈值由 `bench_mega_moe_gfx942.py --tune` 实测，例如 MI308X 上
DeepSeek-V4.1-Flash EP4：small_M ≤ 512 行，main 到总计 14338 行，再往上 large_M。

## 2. 一次调用：5 个 kernel

![一次 forward 的 5 个 kernel](fig1_call.svg)

`host.ExtendRuntime.forward` 在当前 stream 上依次发射（main 与 large_M 相同，只是 mega kernel
不同）：

1. **quant**：x（bf16）→ FP8 + 每 1×128 的 scale（`max(amax, 2^-117) / 240`）；同时把 `out`
   清零，它是 combine 的累加目标。
2. **prep**（每 rank 1 个 1024 线程的 WG）：给本 rank 的每条路由编号（它在发往同一专家的路由中
   排第几）；把每专家计数写到所有 rank 的计数矩阵并互等 flag；算出每个专家在目标 rank 上占几行、
   从哪一块开始，以及每个目标 rank 的 8 个队列起点。
3. **plan**：算出每条路由在目标 rank 上的**行号**，并按"目标块在队列中的位置"排序发送表
   （`send_route` / `send_info`），让 producer 先发最早被用到的行；同时写出本 rank 每个块的专家号、
   期望行数和 padding 行。
4. **mega**（常驻 kernel，约每 CU 一个 WG）：producer 把行 P2P 写到目标 rank；GEMM1 产出 a2；
   GEMM2 乘上路由权重，用 BF16 原子加直接加回**源 rank** 的 `out`（dispatch、两段 GEMM、combine
   都在这一个 kernel 里）。
5. **finish**：通知所有 rank"我的远端原子加已完成"，等齐所有 rank，然后 epoch + 1。

跨 rank 的数据要么写穿（written through），要么放在不缓存的 MORI 对称堆里；flag 总在它保护的
写入完成之后再写，用系统级 load 轮询。

## 3. 目标 rank 上的行布局

![接收行布局](fig2_rows.svg)

- 每个 rank 有一组接收缓冲（MORI 对称堆，其他 rank 可直接写）：`recv_a [S, H]` FP8、
  `recv_scale [S, H/128]`、`down_ids [S]`（源 rank、token、slot）、`recv_w [S]`（路由权重）。
  `S` 按最坏情况分配（所有路由都发往本 rank，再加每专家一个不满的块），任何路由都不会被丢弃。
- 行按本地专家排列，每个专家从**块边界**开始（块 = main 128 行 / large_M 256 行），最后一块
  不满的部分是 padding。
- 一个专家内部，各源 rank 的行**交错**排列：源 s 的第 i 条路由在虚拟位置 `NPES·i + s`，某个源
  用完后后面的行向前压紧（`comm._mega_row`）。这样各源的数据几乎同时到齐，块不会等某一个源。
- 本 rank 的块被均分成 **8 个队列**（每个 XCD 一个；MI308X 只有 4 个 XCD，则每个 XCD 两个）。

## 4. mega kernel：常驻 WG + 票据队列

![一个队列的票据顺序](fig3_queue.svg)

共用骨架在 `mega.py`，GEMM 任务由 `main.py` 或 `large_m/mega.py` 提供。

- 每个 WG 512 线程（8 个 wave），循环"取票 → 执行任务"，直到所有队列取空。先取本 XCD 的
  队列（它的块共享这个 XCD 的 L2），空了再看别的队列。
- 每个队列的票号依次是：
  1. **producer**（每队列 2 个，共 16 个）：按发送表把本 rank 的行写到目标 rank，每发完一批
     就给目标 rank 的 `arrived[b]` 原子加 1。
  2. **GEMM 任务**：块两两成对（pair）。先做前 `lag = 2` 对的 GEMM1，之后每个单元做
     "第 u 对的 GEMM1 + 第 u−2 对的 GEMM2"，最后补完剩下的 GEMM2。一对里两个块的 tile 交替
     发放，让两块几乎同时读同一个 W tile，提高 L2 复用。
- 依赖靠计数器同步：GEMM1(b) 等 `arrived[b]` ≥ 块 b 的期望行数；GEMM2(b) 等 `done[b]` =
  GEMM1 的 tile 数（DeepSeek-V4.1-Flash：GEMM1 18 个 tile，GEMM2 20 个 tile）。等待用带 sleep
  的轮询，结束后只失效 L1。
- **不会死锁，也不需要所有 WG 同时驻留**：一个任务只等本队列票号更小的任务或 producer，而
  producer 从不等待。所以网格大小只取 `min(CU 数, 任务数)`。

## 5. 一条路由的数据流

![一条路由的数据流](fig4_flow.svg)

1. 源 rank 的 producer 把这条路由的 FP8 行、scale、`down_id`、权重写进目标 rank 的接收行，
   `s_waitcnt` 等写入完成后，再给目标 rank 的 `arrived[b]` 做系统级原子加。
2. 目标 rank 的 GEMM1 tile 等到 `arrived[b]` 到齐后计算 gate / up，做 SiLU(gate)·up（可选
   swiglu 截断），按每行 128 列量化成 FP8 的 a2（写穿，因为 GEMM2 可能在另一个 XCD），然后
   `done[b] += 1`。
3. GEMM2 tile 等 `done[b]` 到齐后计算，乘以通道因子和路由权重，再把结果用
   `global_atomic_pk_add_bf16` 加到源 rank 的 `out[token]`。同一 token 的 top-k 个结果在这里
   完成 combine。
4. finish 等所有 rank 的远端加都完成后，`out` 才对调用方有效。

## 6. GEMM 任务：main 与 large_M 的区别

![K 循环的数据通路](fig5_kloop.svg)

两条路径的 GEMM 都用 16×16×32 FP8 MFMA。W 的 MXFP4 在寄存器里用查表解码成 FP8，32-K 组
scale 折进查找表；每个输出通道的最大指数在 epilogue 里乘回（`w*_exp`）。

### main（`main.py`、`tasks.py`、`kloop.py`）

- 块 128 行。GEMM1 一个 tile = 128 个中间列（gate + up），GEMM2 一个 tile = 256 个输出列。
  按块的有效行数选 32 / 64 / 128 行变体，少算 padding 行。
- **W 不经 LDS**：每个 lane 用带 `nt` 的 `buffer_load_dwordx4` 直接把自己那 16 B W 读进寄存器，
  预取 2 个 K tile，在寄存器里解码后直接作为 MFMA 操作数。批量较大时（一个专家的行跨多个块、
  W 会被重读）换用缓存 W 的变体（`bcm1=0, bcm2=1`）。
- **A 经 LDS**：读进寄存器，写入两个 LDS 槽（双缓冲，16 B XOR swizzle），每次 `ds_read_b128`
  取出两个 MFMA 步的 A 片段，无 bank 冲突。
- **A 的 scale**：不为每个 128-K 组单独开累加器，而是在每个组边界把累加器乘以"前一组 scale /
  本组 scale"（LDS 比例表），最后乘上最后一组的 scale。
- GEMM2 的结果先写成 LDS 里的 BF16 tile，再由 scatter 每行每次用 BF16x2 原子加 128 B 到源 rank。

### large_M（`large_m/`）

- 块 256 行。GateUp tile = 256 行 × (128 gate + 128 up)；Down tile = 256 行 × 256 输出列。
  8 个 wave 排成 2×4 网格，每个 wave 负责 128 行 × 64 列。
- **A 和 W 都经 LDS**，每个 128-K 块各用 32 KiB：W（B 矩阵）在第 0 个 stage 读入、解码成 FP8
  写入 LDS，整个 K 块常驻（"held"）；A 每个 stage 流入一个 64 行的 packet，共 4 个 stage。有效
  行之外的 stage 跳过 MFMA。
- **A 的 scale**：每对 MFMA 先累加到部分和，下一对执行时把部分和乘以 A scale 再并入总累加器。
  块 b 的 GateUp 第 0 个 tile 先把这块的 A scale 转置成 `[K/128, 行]`（`recv_scale_t`），置
  `scaled[b]`，同块其他 tile 等这个 flag。
- Down 的 epilogue：每个 wave 先经 LDS 转置自己的结果，使一次 `global_atomic_pk_add_bf16`
  覆盖 2 行 × 128 个连续字节。
- WG 在当前任务的 epilogue 里就预取下一张票，把原子操作的延迟藏在 epilogue 之下。

### 对比

| | main | large_M |
|---|---|---|
| 块大小 | 128 行（32 / 64 / 128 行变体） | 256 行 |
| W 通路 | HBM → 寄存器（`nt`）→ 解码 → MFMA | HBM → 寄存器 → 解码 → LDS（整个 K 块常驻） |
| A 通路 | 寄存器 → LDS 双缓冲 → `ds_read_b128` | 寄存器 → LDS，每 stage 一个 64 行 packet |
| A scale | 每个 128-K 组边界乘 scale 比值 | 每对 MFMA 的部分和乘 scale |
| combine | LDS BF16 tile → 每行 128 B 原子加 | 每 wave LDS 转置 → 一次原子覆盖 2 行 × 128 B |
| 擅长 | 行数不多、每块 W 复用少 | 行数多、W 复用多 |

## 7. 容量与数值要点

- 显存：main 在 max_tok_per_rank = 2048 / 4096 / 8192 / 16384（EP8、top-6）时用 MORI 堆
  0.42 / 0.82 / 1.63 / 3.24 GiB，外加 0.21 / 0.41 / 0.81 / 1.62 GiB 普通显存；large_M 相近。
  kernel 寻址不到的容量会在分配前就被拒绝。
- 按行寻址的缓冲小于 2 GiB 时用 i32 字节偏移；超过时进入 `wide` 模式，按块取 64 位基址，
  `send_info` 打包更多行号位。
- 数值：GEMM 累加器按相邻 128-K 组 scale 的比值缩放（一行的 x scale 沿 K 方向下降不能超过约
  2^99）；所有 FP8 量化都用 `max(amax, 2^-117) / 240`。
- 权重：一个 32-K 组的 scale 若比同通道最大 scale 小 2^11 以上会解码成 0，所以这样的组只能全是 0；
  NaN scale 在加载时拒绝。

## 8. 代码地图

| 文件 | 内容 |
|---|---|
| `mega_moe.py` | 公共入口 `MegaMoEGfx942`：建实例、选路、`forward` |
| `routes.py` | 选路阈值 `RoutePolicy` |
| `host.py` | `ExtendRuntime`（main / large_M 的一次调用）、对称缓冲、launcher |
| `comm.py` | quant、prep、plan、finish 四个 kernel |
| `protocol.py` | 跨 kernel 共享的缓冲布局 |
| `mega.py` | mega kernel 骨架：票据队列、producer、任务调度 |
| `main.py`、`tasks.py`、`kloop.py` | main 的 GEMM1 / GEMM2 任务与 K 循环（small_M 也复用 `tasks.py`） |
| `large_m/mega.py`、`gateup.py`、`down.py`、`kloop.py`、`util.py` | large_M 的任务、K 循环与 fd2 加载 |
| `weights.py` | 权重转成 fd2 排布 |
| `atomic.py`、`mem.py`、`hw.py`、`cvt.py` | 原子与同步、访存、硬件细节、数值转换 |

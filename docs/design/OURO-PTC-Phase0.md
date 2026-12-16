# PTC Phase 0 运行时准入报告

**2026-12-15 · GO，仅限 Monty 1.7.0 的宿主管理方案。** 按 [PTC 设计 §7.1](OURO-PTC-Design.md#71-phase-0-先验证运行时)，四个目标平台均通过安装、受限计算、隔离、资源中断、取消回收和冷重建验证。**直接取消 Monty 协议任务为 NO-GO**。原生 Linux 的 8 个对照样本全部超过 1 秒。宿主管理是准入条件，任何平台均不得回退到直接取消或宿主 Python 执行。

下表记录 Phase 0 准入时的测量，当时尚未接入工具入口。当前探针与[生产适配器](../../ouro/adapters/monty.py)共用源码包装、运行限额映射、工作进程定位和回收逻辑。探针保留测量环境中的依赖版本，产品允许 `psutil>=7.2,<8`。项目环境未安装 Monty 时，导入 `ouro.bootstrap`、`ouro.cli` 和执行 `python -m ouro --version` 均正常。

## 实测依据

[最终 GitHub Actions 运行 49489301388](https://github.com/djsaber/OURO/actions/runs/49489301388) 的四个执行任务和[跨平台比对](https://github.com/djsaber/OURO/actions/runs/49489301388/job/152352584338) 全部成功。验证提交 [`7c7621e`](https://github.com/djsaber/OURO/commit/7c7621e8146cbcaf30f92e17bb7d26d6d5d7ec3e) 基于远端 `dev` 的 `993b997`，只包含工作流、探针和 §3.2 原样示例。本地 OURO 基线为 `780fa1c`。[首次四端运行 49488536140](https://github.com/djsaber/OURO/actions/runs/49488536140) 也已通过。以下表格采用精简回收逻辑并用首版限额长测后的最终结果。

| 实机任务 | Python | wheel 安装与运行 | 压力取消数 | 最慢一组 |
| --- | --- | --- | ---: | ---: |
| [Windows Server 2025 x64](https://github.com/djsaber/OURO/actions/runs/49489301388/job/152351708944) | 3.14.10 | 通过 | 1,024 | 15.580 ms |
| [Ubuntu x86_64，Linux 7.0.0-1020-azure](https://github.com/djsaber/OURO/actions/runs/49489301388/job/152351708930) | 3.14.4 | 通过 | 1,024 | 1.645 ms |
| [macOS 15.8.3 arm64](https://github.com/djsaber/OURO/actions/runs/49489301388/job/152351708853) | 3.14.10 | 通过 | 1,024 | 24.389 ms |
| [macOS 15.8.3 x86_64](https://github.com/djsaber/OURO/actions/runs/49489301388/job/152351708638) | 3.14.7 | 通过 | 1,024 | 33.410 ms |

[工作流](../../.github/workflows/ptc-phase0.yml) 在独立环境以 `--no-build` 安装，核对平台、机器架构、Python 3.14、Monty 包、客户端、运行时和可执行文件版本。单平台上传 `ptc-phase0-<平台>/ptc-phase0.json`，汇总任务读取同次运行的四份报告。两次运行的八个制品均已下载并核对 GitHub 提供的 SHA-256。

## 首版固定限额

| 限制 | 首版取值 | 实测依据与执行边界 |
| --- | --- | --- |
| 函数体 | UTF-8 16 KiB | 包装前按原文字节计，边界样本实际编译并执行 |
| 请求步数 | 32 | 完整重建 32 步，第 33 次暂停被拒绝。只接受受管的 `call` |
| 单步、累计交换 | 256 KiB、2 MiB | 计名称、参数、文本、完整 structured、标志和引用元数据。8 步等额负载刚好用尽总额 |
| 最终 JSON | UTF-8 64 KiB | 多字节字符的返回对象恰好达到边界。四项字节上限都验证了多 1 字节即拒绝 |
| 解释器堆、调用深度 | 16 MiB、64 层 | 大结果重建通过，超大列表和递归分别触发 `MemoryError` 与 `RecursionError` |
| 单段、单次重建 | 250 ms、1 s | 统一用执行期间的墙钟。独立收紧整次时限到 50 ms 后，回填后的死循环触发 feed 超时。暂停等待 1.1 s 后仍能正常完成 |
| 底层协议请求、休眠 | 2 s、0 s | 设置请求超时，拒绝同步和异步休眠。每个会话独占一个本地工作进程 |
| 取消 | 严格小于 1 s | 返回时进程已消失，任何一次超时或未回收均失败。禁止占用这 1 秒等待后台清理 |

最长一次 32 步重建为 78.501 ms，接近 2 MiB 的大结果最慢为 91.008 ms。首版保留 32 步与 2 MiB，避免无界放大每次重建的工作量。四次重建合计耗时单列，各次重建分别受计算限额约束。保留 250 ms 单段上限以截断死循环，1 s 总额约束跨多次暂停的累积计算。

本地另用首版原值交替执行受管请求和固定循环。Windows 在第 14 次回填后触发累计超时，最长单段 91.679 ms。WSL2 在第 20 次回填后触发，最长单段 58.344 ms。两者均由 Monty 报告累计执行超过 1 s，验证每次回填不会重置整次重建的时钟。

根据 [Monty 的限制范围](https://pydantic.dev/docs/monty/limitations/resource_limits/)，解释器堆上限不等于进程 RSS 上限，执行计时也不能替代编译前的源码限制或协议超时。工具自己的输出限制、实际媒体交付和模型上下文预算仍独立适用。测试使用引用元数据，未分配真实媒体或验证 Provider 交付。后续接入必须在宿主边界拒绝超额数据，恢复时沿用已结算的逻辑额度。

## 能力、隔离与确定性

- 同一条 `AsyncMonty` 路径执行示例、隔离、资源和重建测试。§3.2 成功分支执行 1 次 Glob 和 5 次 Read，汇总 4 份有效读取、1 次命中、1 次失败、2 份未完成。Glob 失败时提前返回，未再发起 Read。
- 容器、切片、字符串、条件、循环、排序、JSON 往返和 `re.findall` 四端一致。也验证了 `math.sqrt`、`collections.Counter`、`itertools.chain`、`functools.reduce`、`statistics.median`、`decimal.Decimal` 和 `csv.reader`。NumPy 导入请求宿主介入，未放行。单个表达式通过只证明这一操作可用。
- 按 [Monty 宿主边界](https://pydantic.dev/docs/monty/concepts/security/) 将 `datetime`、`random_start`、`sleep` 设为 `call_host`，进程与线程时钟读数为零。无文件挂载、OS 回调、宿主对象或自动恢复。对文件、路径、网络、环境、进程、宿主名称、其他函数、时间、熵、随机数及休眠的 14 个探针均在访问前暂停，未回填。打印被丢弃。只对合规的 `call(name, args)` 手工回填固定 JSON。
- 每个负载各运行 8 个全新 Python 宿主，`PYTHONHASHSEED` 为 0 至 7。通过字符串哈希核实种子生效，每次重建另起 Monty 进程。跨种子及跨平台按规范化 JSON 比较，保留数组次序。32 步调用名、参数、失败索引 `3/10/17/24/31`（从 0 计）、资源引用 `2/1`、`9/1`、`22/1` 与最终值一致。只验证固定语料，排除集合遍历及非约定导入。未将 AST 检查当作安全沙箱。
- 四端死循环分别在 260.625、252.139、255.017、258.050 ms 返回 `TimeoutError`，含建池成本。Linux 单独采用 CPU 时钟时为 252.187 ms。Windows 和两种 macOS 均显式拒绝 CPU 时钟。准入方案从一开始在四端使用相同的执行墙钟，满足 §7.1 的死循环中断要求。若要求独立的硬 CPU 配额或整进程内存上限，本轮结果不能证明该能力。

## 启动与重建成本

每格为**耗时中位数 / 最大值**（ms）和**工作进程 / Python 宿主峰值**（MiB）。从创建池计到目标暂停或完成，包含包装、编译、轨迹检查和 JSON 交换，不含 Python 启动、导包、关闭与用户等待。Windows 读峰值工作集，Linux 读 `VmHWM`，macOS 在回收后读 `ru_maxrss`。两个进程的峰值可能发生在不同时间。

| 负载 | Windows x64 | Linux x86_64 | macOS arm64 | macOS x86_64 |
| --- | --- | --- | --- | --- |
| 直接返回 42 | 9.09 / 9.76 · 8.29 / 33.26 | 1.85 / 2.01 · 16.55 / 35.19 | 3.74 / 5.73 · 5.81 / 32.14 | 7.30 / 9.96 · 4.03 / 26.82 |
| 32 步，5,137 字节 | 17.69 / 18.89 · 9.86 / 33.57 | 7.15 / 7.97 · 21.35 / 35.58 | 17.93 / 78.50 · 7.94 / 32.70 | 29.28 / 30.13 · 5.43 / 27.15 |
| 在第 32 步释放三次，第四次完成 | 64.55 / 66.07 · 9.83 / 34.01 | 23.04 / 24.25 · 21.97 / 35.67 | 57.13 / 82.09 · 7.97 / 32.56 | 114.39 / 122.43 · 5.49 / 27.38 |
| 32 步，含 8 份 252 KiB 结构化数据，共 2,069,513 字节 | 23.14 / 33.21 · 10.81 / 35.26 | 18.21 / 18.77 · 21.35 / 36.41 | 25.59 / 31.41 · 9.98 / 34.22 | 52.06 / 91.01 · 6.25 / 27.96 |

多轮等待只模拟在审批及两轮提问处释放、重建和核对轨迹。未接入 SQLite、实际工具、Hook 或模型协议。托管机器负载会影响尾部延迟，上表不作为生产服务的时延保证。

## 取消与回收

**单一回收者。** [探针](../../dev/benchmarks/ptc_monty.py) 只使用一条宿主管理路径。用 `asyncio.wait` 分开调用方与协议任务。取消时只中断一次，重复取消期间持续等待协议结束。只有主动中断引起且未超时的工作进程退出才按取消处理。中断被拒绝、底层超时或其他故障仍需报错。另用三次连续取消注入权限错误和协议故障，两种情形均只调用一次中断并传播对应错误。

- **启动**在本地同步创建工作进程后、首次 Configure 前取消交接。等待已开始的 checkout 完成后关闭，不进入程序。
- **计算**在首次 feed 或回填后观察到至少 25 ms 用户态 CPU 增量，且事件循环继续推进才取消。只中断该会话的直接子进程。Linux 在 checkout 时取得 pidfd，使用 `pidfd_send_signal`，其他目标平台使用 psutil 核对进程身份后终止。PID 身份或平台能力无法确认时不降级。
- **挂起**时直接关闭，不再回填。由 [Monty 的协议收尾路径](https://github.com/pydantic/monty/blob/v1.7.0/crates/monty-pool/src/checkout.rs#L2840-L2866) 回收退出状态，关闭会话和池后再向调用方传播取消。宿主不接管 SIGCHLD，不与运行库竞争 `waitpid`。
- **并发**每组同时保持五个会话，对前述四个目标各发两次取消。第五个会话必须继续回填并返回 42，无关子进程必须保留退出码 37。每组检查目标进程消失、无意外子进程、无遗留异步任务或未处理的事件循环异常。

每格为从发出取消到回收的**中位数 / 最大值**（ms）。独立场景各用 8 个新宿主，将计算限时单独设为 1.5 s，高于取消门槛以区分主动中断与自然超时。压力场景在同一宿主预热后连续执行 256 组，使用首版 250 ms / 1 s 限额。四端合计完成 256 次独立场景目标取消和 4,096 次压力取消，预热另计。

| 取消位置 | Windows x64 | Linux x86_64 | macOS arm64 | macOS x86_64 |
| --- | --- | --- | --- | --- |
| 启动交接 | 5.119 / 6.588 | 1.177 / 1.326 | 4.391 / 6.720 | 4.703 / 5.368 |
| 首次计算 | 2.208 / 2.481 | 0.560 / 0.609 | 1.190 / 1.816 | 2.330 / 12.460 |
| 回填后计算 | 2.135 / 2.236 | 0.647 / 0.771 | 1.277 / 1.633 | 2.414 / 3.177 |
| 挂起 | 2.498 / 3.022 | 0.560 / 0.600 | 1.000 / 1.340 | 1.692 / 1.938 |
| 五会话并发 | 3.224 / 3.504 | 1.199 / 1.391 | 1.664 / 2.967 | 3.516 / 4.511 |
| 同宿主并发长测 | 3.229 / 15.580 | 0.994 / 1.645 | 2.260 / 24.389 | 3.377 / 33.410 |
| 原生对照，直接取消 resume | 2.461 / 2.747 | **1,950.541 / 1,955.924** | 3.386 / 5.803 | 3.170 / 3.678 |

Linux 文件描述符数从预热到结束为 13 → 13，两个 macOS 均为 12 → 12。补充离线复跑中，本地 Windows 11 x64 / Python 3.14.6 和 WSL2 x86_64 / Python 3.14.8 均通过，压力取消最慢分别为 18.680 和 2.639 ms。WSL2 原生对照中位数为 1,950.450 ms。

### Linux 原生对照为何出现僵尸进程

在没有其他 Monty 活动的新宿主内观察指定 PID，最多等待 5 s。原生 Linux 8 次均在池关闭后约 2.2 ms 观察到僵尸，约 1.95 s 后消失。对照组的 `native_cleanup_ok=false` 随报告保留。直接取消路径的时延不影响已选方案的验收。

1. 直接取消 `resume()` 会让 [Python 绑定](https://github.com/pydantic/monty/blob/v1.7.0/crates/monty-python/src/async_driver.rs) 丢弃未完成的 Rust future。[会话收尾](https://github.com/pydantic/monty/blob/v1.7.0/crates/monty-pool/src/checkout.rs#L2274-L2290) 发现请求仍在执行，工作进程被丢弃，未进入 [Pool::close 等待的空闲列表](https://github.com/pydantic/monty/blob/v1.7.0/crates/monty-pool/src/pool.rs#L232-L269)。
2. [kill_on_drop](https://github.com/pydantic/monty/blob/v1.7.0/crates/monty-pool/src/worker.rs#L143-L181) 发出信号后，若首次非阻塞等待尚无退出状态，[Tokio pidfd 回收器](https://github.com/tokio-rs/tokio/blob/tokio-1.54.1/tokio/src/process/unix/pidfd_reaper.rs#L198-L211) 将进程放入[待回收队列](https://github.com/tokio-rs/tokio/blob/tokio-1.54.1/tokio/src/process/unix/orphan.rs#L70-L111)。入队本身不会唤醒驱动，[下一次驱动返回](https://github.com/tokio-rs/tokio/blob/tokio-1.54.1/tokio/src/runtime/process.rs#L31-L39)才有机会注册监听并扫描队列。
3. 前轮 WSL `strace` 记录了 SIGKILL、`wait4(..., WNOHANG) = 0`、SIGCHLD，约 1.92 s 后才注册监听并成功回收同一 PID。底层超时取 0.5、1、2、3 s 时，直接取消到 PID 消失分别约为 0.38、0.92、1.95、2.96 s。并发 I/O 可以提前唤醒驱动，故原生对照始终独立运行。

### Windows 句柄与线程增长

**测得增长主要来自线程池随负载扩容和延迟回收。** 没有发现按取消次数累积的会话进程或管道句柄。GitHub Windows 的预热句柄数为 197，第 1、32、256 组的句柄 / 线程数分别为 204 / 20、212 / 22、212 / 22，空闲 11 s 和 32 s 均为 177 / 10。Windows 验收要求冷却后句柄数不高于预热值，线程数不高于首组。每组的工作进程与异步任务仍须立即清零。

另在本地 Windows 11 x64 对探针自身做类型采样。按句柄类型、线程名和未命名线程的起始模块分组。下表的两个取消周期共用同一宿主与事件循环，持续约 214 s，共取消 4,096 个目标。正常结束与调低 Tokio 线程数分别用新宿主。诊断工具会改变少量基础句柄，只做同一采样条件下的比较。

| 样本 | 句柄总数 | 线程总数 | Tokio 活线程 | Thread / Event / File 句柄 |
| --- | ---: | ---: | ---: | ---: |
| 第一轮第 1 组 | 232 | 42 | 36 | 47 / 33 / 22 |
| 第一轮第 256 组 | 233 | 44 | 36 | 48 / 34 / 22 |
| 第一轮第 512 组 | 233 | 41 | 36 | 48 / 34 / 22 |
| 第一轮空闲 32 s | 210 | 33 | 28 | 33 / 26 / 22 |
| 第二轮第 512 组 | 232 | 39 | 36 | 48 / 33 / 22 |
| 第二轮空闲 32 s | 208 | 31 | 28 | 32 / 25 / 22 |
| 五会话正常结束 256 组 | 243 | 46 | 40 | 55 / 37 / 21 |
| 正常结束后空闲 32 s | 209 | 36 | 28 | 33 / 26 / 21 |
| 仅诊断进程设 `TOKIO_WORKER_THREADS=2`，取消 512 组 | 207 | 15 | 10 | 22 / 34 / 22 |
| 调低线程数后空闲 32 s | 184 | 7 | 2 | 7 / 26 / 22 |

1. [Tokio 对 Windows 子进程的管道封装](https://github.com/tokio-rs/tokio/blob/tokio-1.54.1/tokio/src/process/windows.rs#L193-L260) 使用阻塞 I/O 线程。[阻塞线程空闲期默认 10 s](https://github.com/tokio-rs/tokio/blob/tokio-1.54.1/tokio/src/runtime/blocking/pool.rs#L231)，各线程退场时点不必相同。正常关闭同样扩容，且两轮冷却后都回到与逻辑处理器数相同的 28 个 Tokio 线程。调到 2 时，与第一轮相同采样点相比，空闲线程和句柄各少 26 个。正式验收没有修改此环境变量。
2. 第一轮第 1 至 256 组，Tokio 活线程数未变，起始地址在 `ntdll.dll` 的线程从 4 增至 6，Thread 和 Event 句柄各增 1 个，ALPC Port 减 1 个。与 [Tokio 等待子进程退出](https://github.com/tokio-rs/tokio/blob/tokio-1.54.1/tokio/src/process/windows.rs#L118-L164) 所用的 [Windows 线程池等待](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-registerwaitforsingleobject)相符。仅凭起始模块不能把每个系统线程归属到具体调用。
3. 两轮中 File 句柄保持 22 个，抽样时没有残留 Process 句柄。第二轮冷却后的总数没有上升。保留长测、并发幸存会话及冷却后的断言，无需定期重启宿主、强制 GC 或增加第二个回收者。

## 仓库回归检查

本地 Windows 全量测试 4,072 项通过、7 项跳过。单独运行架构测试 119 项通过，探针通过 Ruff 检查和格式检查。未修改 `ouro/`、`tests/`、`pyproject.toml` 或 `uv.lock`。

同一验证分支还触发了[仓库通用 CI](https://github.com/djsaber/OURO/actions/runs/49489301492)。架构、Windows 和 macOS 任务通过。格式检查列出的 17 个文件与[远端基线](https://github.com/djsaber/OURO/actions/runs/49138763259/job/151158546431)相同。Ubuntu [第一次运行](https://github.com/djsaber/OURO/actions/runs/49489301492/job/152351967549)的 TUI 流式渲染断言失败，[重跑](https://github.com/djsaber/OURO/actions/runs/49489301492/job/152356206711)该断言通过，但菜单返回测试报告未关闭的异步 socket transport。两次各 1 项失败。通用 CI 未全绿，和独立运行的 PTC 专项结果分开记录。

## 复跑

在含 §3.2 示例的仓库根目录运行，输出文件须为新路径。缓存齐备后可加 `--offline`。

```sh
uv run --no-project --no-build --python 3.14 dev/benchmarks/ptc_monty.py --samples 8 --output ../ptc-phase0.json
```

探针只运行固定样本，无需 OURO home、模型、真实工具或凭据。设置 `--expect-platform` 可校验系统和架构。报告中的 `passed` 表示该平台的宿主管理方案通过，`native` 保存原生对照逐次结果。工作流在探针、工作流或示例文档发生变化的 push 和 PR 上运行，也声明了手动触发入口。更换运行时版本、执行策略、操作系统架构或扩大语言子集后应重新验证。

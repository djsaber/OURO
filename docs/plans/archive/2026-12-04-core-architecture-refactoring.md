# OURO 核心架构审查与分阶段重构方案

**OURO 采用本地模块化单体。** 运行用例在持久提交后直接把执行身份交给调度工作，执行者持有 Run 的能力租约和工具。普通引导消息在下一次模型请求准备上下文时提交，工具调用保留原决策的批准、执行和结果顺序。插件 API 和 worker 协议对该项边界给出明确版本；停用插件的配置按目标包和修订写入。

2026-12-04 归档。审查日期为 2026-12-03。第 1、2 节记录审查时的行为与源码证据，第 3–7 节给出目标、迁移和验收依据。实现基线取本地 `dev` 的 `9ecdba11`，外部兼容基线取最近的仓库标签 `v0.4.11`（`6752d353`）。审查发现与历史源码定位以该提交为准，设计依据为仓库的 `AGENTS.md`，实施结论见“任务状态”。[现行架构](../../architecture/README.md) · [已完成的重构](README.md)

## 任务状态

实施基线为 `9ecdba11`，插件发布基线为 `v0.4.11`。阶段 0–5 及本机集成交付于 2026-12-04 完成验收。

| 阶段 | 状态 | 已完成与验收证据 | 后续归属 |
| --- | --- | --- | --- |
| 0 · 固定双基线 | 已验收 | Windows 11 26300、CPython 3.14.6，各版本独立按锁文件装配。标签 8 项输入回归通过，Files/SQLite × 进程内/worker 四份待审批会话在旧宿主恢复，各执行一次工具。HEAD 的 13 项顺序回归通过。工具 24 组共 72 样本，单工具及问答恢复分别 5、9 次逻辑提交，点读分别 3/4/1、7/9/2。 | 原始样本已归档。 |
| 1 · 执行控制 | 已验收 | 启动和继续提交后按本次工作交接 Run 与历史代次，完成或失败唤醒同一个等待信号。Supervisor、会话调度、运行所有权与历史执行四组共 100 项通过。无关会话活动读取抛错后，模型仍被阻塞时取消返回并持久为 `aborted`。 | 已计入前台与后台受理对照。 |
| 2 · 插件契约 | 已验收 | SDK v8 / API 8.0.0、worker 5.0 与随仓消费者同步生效。152 项定向回归通过。四份标签会话副本经正式数据升级后拒绝旧 Driver 绑定，保留相同检查点及待交付输入，工具调用 0 次。独立的原版本副本均完成并消费输入，工具各执行 1 次。 | 已通过两种安装方式与跨版本恢复。 |
| 3a · Run 工具 | 已验收 | Run 执行者管理模型与程序化工具的协调器缓存和权限更新。运行设置、工具批次、资源与环境连续性 118 项通过。 | 见下方集成对照。 |
| 3b · 启动与恢复绑定 | 已验收 | 委派校验、租约和预算视图归 Run 执行者。168 项定向用例通过，其中取消夹具改接实际租约边界后复验。20 次主会话决策各调用一次 Agent 配置快照；基线/候选的快照中位 0.036/0.035 ms，等锁 0.339/0.319 ms，持锁 3.709/3.812 ms。保留锁内授权复核。 | 已计入集成与资源回收验收。 |
| 3c · 排队启动 | 已验收 | 删除排队启动的反向回调。98 项调度与边界回归通过。24 组工具提交、点读、并发峰值一致。ABBA 每臂 7 次，Files/Driver 串行 12 工具基线两臂中位为 194.56/210.06 ms，候选 189.62/202.19 ms；SQLite/Driver 单工具基线 12.59/18.70 ms，候选 11.71/12.59 ms。 | 见下方集成对照。 |
| 4 · 插件配置 | 已验收 | 两个管理实例在同一 home 交错操作。停用包配置与另一个包的安装均保留；同修订竞争、目标已启用、目标已移除均拒绝，三种拒绝均无成功审计。在线候选仍复核整个注册表。63 项配置、CLI/TUI 和目录回归中 62 项首轮通过，取消测试改在两条路径共有的原子写边界暂停，两种范围复验均通过。 | 已计入配置保存与插件规模对照。 |
| 5 · 工具请求 | 已验收 | 执行者把已有模型请求和最新会话记录直接交给工具协调器。响应正文、推理、continuation 与有序调用身份只在批次入口转换。工具、Driver、检查点及续行共 259 项定向回归通过。此切片新增公开接口、wire 字段和持久字段均为 0。 | 已计入双后端工具对照。 |
| 交付前复核 | 已验收 | 工具请求按 Run 身份读取最新会话，两种原生批次都使用 Driver 提供的检查点。宿主提供根 Run 预算，委派预算由执行者持有。工具、预算、恢复及插件配置 328 项通过；双后端 24 组共 288 个样本的提交、点读与并发计数完全一致。 | 最终源码通过下列平台与发行包门禁。 |
| 集成交付 | 已验收（Windows、Ubuntu/WSL） | Windows 全量 8,508 项通过、9 项跳过，覆盖率 90%；Ubuntu 全量 8,466 项通过、51 项跳过，覆盖率 89%。Ruff 及 1,167 个文件的格式检查通过，mypy 647 个源码文件通过。两平台编译、构建、基础和主题 wheel 安装均通过。基础隔离环境 414 项通过；UI Workbench 示例 114 项通过、1 项跳过。 | 交付分支为 `dev`。发版前盘点外部旧包及待恢复 Run。 |
| 终端绝对体验 | 最大延迟未达标 | Windows 基线与候选均超过 32 ms，SQLite 的部分轮次 P99 超过 16 ms。两平台双终端功能检查通过。 | 按现有 TUI 路线图继续定位尾延迟。macOS 和物理按键到屏幕的人工验收尚无本次实测。 |

命令与插件配置的集成复核暴露了构造时提前取得配置发布操作的问题。把调用推迟到实际发布后，Windows 定向 77 项、Linux 连同两项终端用例 79 项通过，随后两平台全量通过。24 组工具的候选/基线组内耗时中位数比值再取中位为 0.996。架构切片没有待处理的验收项；终端绝对目标及发布前的外部插件盘点见下表与第 7 节。

原始 JSONL、门禁输出及四份 `v0.4.11` 合成停驻会话保存在本地 `.ouro-dev/core-architecture-evidence/`。

### 集成交付对照

Windows 同机、CPython 3.14.6、69 个相同版本的发行包。两个 checkout 各用独立环境和合成 home，使用相同配置、离线 Provider 及存储卷。表内箭头由 `9ecdba11` 指向候选。跨版本恢复另用原标签、原插件及其独立会话副本。

| 实际入口 | 观测结果 |
| --- | --- |
| 模型与程序化工具批次 | 两后端共 24 组，每组预热 1 次、计入 3 次。单工具和等待恢复的逻辑提交维持 5/9，三类点读维持 3/4/1 和 7/9/2，并行上限为 2。追加 ABBA 每臂 9 次，Files/模型并行 4 工具两臂总耗时中位为基线 187.92/182.55 ms、候选 181.37/177.10 ms；SQLite/Driver 单工具为 12.02/11.95 与 10.96/12.11 ms。 |
| 交付前工具复测 | 同机依次运行基线、候选、候选、基线，每臂每组计入 3 次，共 288 个样本。24 组总耗时的组内中位数比值再取中位为 0.991。首轮 SQLite 的模型串行 12 工具和 Driver 并行 4 工具分别高出 40.7% 和 14.7%。单独反序交替复验，每臂预热 2 次、计入 11 次。模型串行中位 63.81 → 58.73 ms；Driver 并行中位 128.08 → 130.67 ms，四分位区间分别为 123.76–133.85 和 126.50–135.84 ms。两轮逻辑工作量一致。 |
| 空闲会话前台与后台受理 | 四条路径每版各 36 次。受理耗时中位，Files 前台 61.74 → 60.68 ms、后台 18.80 → 19.21 ms，SQLite 前台 23.57 → 22.45 ms、后台 15.29 → 14.39 ms。每次产生一个受理通知、两条会话消息，前台总提交 5 次、后台 6 次。SQLite 后台最终结果中位 88.54 → 90.67 ms，四分位区间 81.73–96.80 / 84.31–97.06 ms。 |
| 4,096 条历史重开与观察 | 首次可见内容帧中位，Files 252.97 → 246.71 ms、SQLite 245.91 → 235.77 ms。两后端的冷进入、重进及流式重进均读 201 条历史，保持一个订阅。Files 的恢复与单轮 Python 文件打开次数均为 6 和 17。单独交替复测 SQLite 恢复，每臂 5 次，基线中位 44.92/46.77 ms，候选 45.03/44.01 ms。 |
| 插件冷启动、稳态和退出 | 声明式、进程内、worker 各测 0/10/100 个用户插件，每组启动 2 次。100 个 worker 冷启动中位 13.13 → 13.25 s，实测活动 worker 均为 100；稳态命令 P50 为 0.361 → 0.429 ms，各次启动的基线 P50 范围 0.346–0.479 ms。20 次启停后，两版本的插件代次、worker 和加载模块残留均为 0；首次进程内探针结束时宿主句柄均净增 4，其余三组均为 0。 |
| 停用插件的实际配置保存 | 0/100 个其他插件、各 12 次保存。0 个时中位 20.62 → 21.61 ms，100 个时 47.39 → 41.72 ms；每次都仅写一次注册表、追加一次审计。并发拒绝时的零成功审计由独立功能用例验证。 |
| Windows 终端预算 | headless 双后端交替 ABBA，每臂每后端 4 轮。各轮 loop lag P99 再取中位，Files 15.08 → 15.09 ms、SQLite 15.40 → 15.96 ms。最大 loop lag 分别为 124.11 → 117.14 ms、132.82 → 124.19 ms。候选两后端的按键至 Composer P95 最高 8.19 ms，目标 50 ms。两个版本均有超过 16 ms 的 P99 样本和超过 32 ms 的最大值。另单测 SQLite，每版 12 轮，P99 的轮间中位 14.81 → 15.04 ms，双方各 1 轮超过 16 ms，最大延迟 161.53 → 141.04 ms，按键 P95 最高 8.80 → 8.20 ms。 |
| 实际终端与插件恢复 | Windows ConPTY、Ubuntu PTY 各在 Files/SQLite 提交合成输入，并由第二个终端打开已完成会话。持久顺序均为用户、助手工具请求、工具结果、助手答复。四份标签会话再次从原始副本出发，经正式升级后拒绝不兼容 Driver 绑定，工具执行 0 次；原版本的独立副本均以原身份收尾，各执行一次。 |

工具、会话、长历史、观察和插件负载分别由 `dev.benchmarks.tool_call_pipeline`、`session_pipeline`、`runtime_history`、`session_observation`、`plugin_scale` 与 `plugin_lifecycle` 提供。附加受理探针计时到真实持久受理回调和 Run 返回，断言会话消息顺序；保存探针经 `PluginService.configure` 提交。启动、稳态、受理回执和最终结果按各自边界计时。

## 1. 总体判断

**保留本地模块化单体，重构执行控制、决策绑定和插件变更的边界。** 一台个人电脑上的一次正常对话，需要接受用户输入，让一个执行者在会话上取得执行权，按当前授权调用模型和工具，将可恢复的事实写入本地，并让终端看到进展。这几项工作有不同的寿命。输入回执可以先于执行返回，运行锁在执行期间持有，工具的副作用可能跨过取消边界，界面订阅则允许随时断开。目前，同一张运行资源表由两个组件直接写入，宿主和已发布的 Driver API 都曾有权决定普通引导消息何时进入会话历史，单包配置又带着整份安装状态提交。这三种边界分别扩大了代码改动、外部插件升级和并发冲突的范围。

### 从入口追到结果

| 调用者与意图 | 当前路径及成功结果 | 需要保留的失败或副作用 |
| --- | --- | --- |
| CLI 用户直接等待回答，TUI 用户提交后继续操作 | CLI `run_prompt → RuntimeService.run`。TUI `submit_user_input → InputAdmissionService.accept → Supervisor` 派发。已有空闲会话的直接路径可合并受理与启动，后台路径先给持久回执，随后进入同一原生 Run 执行链。 | 稳定输入身份防止重复受理。策略拒绝不改变会话设置。放弃等待、撤回排队输入和显式中止是三种操作。[CLI 入口](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/cli/run.py#L41) · [TUI 入口](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/tui/controller.py#L573) · [输入受理与调度](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/supervisor.py#L341) |
| 默认循环或插件 Driver 调模型、执行工具、等待审批后继续 | `RunStartExecution → RunDriverExecution → NativeRunDriverContext`。模型请求经 `RunModelRequests`，模型发起与 Driver 发起的工具批次汇入 `ToolCallCoordinator`，经 `RunLifecycle` 提交事实并按源顺序发布结果。 | 预算不足、拒绝、暂停、工具返回错误和 Run 失败有各自语义。恢复以原 Run、批次、调用及尝试身份处理。已开始且结果未知的外部动作不能自动重放。[启动](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/runs/start.py#L105) · [Driver](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/runs/execution.py#L143) · [工具协调](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/tool_calls.py#L247) · [工具契约](../../specs/tools-and-interactions.md) |
| 插件作者增加能力，用户安装、启用、换版或停用 | 安装存储保留包与意图，生命周期管理器解析依赖并准备候选代次，按贡献清单适配，通过 Catalog 发布。执行者按决策或调用取得并释放能力视图。保存停用版本的配置只涉及本地记录。 | 未就绪候选、名称冲突、worker 退出、撤销时已有在途调用，各有不同的处理。恢复旧 Driver 还需取得当时的实现、配置与依赖。[管理用例](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/plugins/service.py) · [生命周期](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/plugins/lifecycle/runtime.py#L1002) · [旧 Driver 绑定](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/plugins/driver_contracts.py) |

### 变更历史揭示的边界

- `ouro/` 内受版本控制的 Python 文件，从基础框架 `922c625b` 的 47 个、引入可扩展插件平台 `2a227d58` 的 429 个，演进至本次基线的 629 个。功能范围也包含了多宿主、双存储、子 Agent、可恢复工具与插件执行。文件数描述规模，判断耦合还要看一次修改需要掌握哪些契约。
- 调整兄弟工具在部分调用等待时的推进方式（`4553fab3`）触及 18 个生产 Python 文件，共 42 个变更文件。等待态会影响恢复、权限和结果发布，影响多个边界有业务理由。引导消息（`steer`）则有两个独立的变更理由。默认循环修正了模型提出工具调用时的执行顺序，插件作者同时失去了一项可主动改变会话历史的操作。两者在同一提交发生，只有后者改变了 SDK 和 worker 的公开方法。`c26aadbc` 包含多项改动，共 56 个文件、其中 33 个生产 Python 文件，不能全部归因于 steering。仅 Driver 接口的差异就可以独立定位到 SDK、worker RPC、原生 Driver 和插件开发文档。[当前 Driver 协议](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/core/run_drivers.py) · [当前请求准备](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/runtime/service.py#L2094) · [工具等待规则](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/core/tool_batch_transitions.py)
- 也有改动停在合理位置。`b634662f` 的 UI Workbench 示例触及 39 个文件，生产 Python 文件为 0。`72992594` 的嵌套插件调用撤销修复触及 7 个文件，生产代码只改了 `plugins/invocation.py`。可继续沿用这些边界。[插件示例](../../../examples/plugins/README.md) · [调用作用域](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/plugins/invocation.py)
- 从 `9ecdba11` 向前取 100 个非合并提交，`application/tool_calls.py` 的 15 次修改中有 13 次也修改了 `runtime/service.py`，`supervisor.py` 的 11 次中有 9 次同时改了后者。插件应用服务的 13 次修改中有 11 次同时改了插件生命周期实现。计数按提交内路径去重，包含重构提交。它们用于选取下面的审查切片，因果关系由实际调用链判断。生产文件口径为 `ouro/`、`ouro_upgrade/`、`packages/tui-themes/src/` 下的 Python 文件。

## 2. 设计缺陷与优先级

P1 表示已有可观察的控制或兼容问题，应先修。P2 表示会持续放大真实变更成本，按下一个可交付用例切入。P3 只在相应扩展或性能需求出现时推进。

### A · P1　运行控制使用了允许丢失的观察通知

`RuntimeSupervisor` 把 `_on_event` 注册成普通 Host event sink。该回调既更新活动投影，也填写本地工作的 Run ID 并唤醒 `run_identified`、`execution_started`。recorder 可以在队列满、超时或回调抛错后停用该 sink。对尚未识别 Run ID 的运行中工作，`abort` 会等待 `run_identified`。存储中已经有执行目标，控制入口仍可能等不到它。[回调注册](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/supervisor.py#L301) · [取消等待](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/supervisor.py#L1148) · [通知处理](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/supervisor.py#L1389) · [sink 失败处理](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/events.py#L407)

**本次实测。** Windows、临时 Files home、仓库的可控 Provider。先处理另一会话的通知，再从 `submit_user_input` 提交新输入，等 Provider 明确进入等待后调用 `abort(session_id)`。每组一次。故障组只在前一会话的活动投影读取时注入一次 `OSError`，随后恢复正常读取。[复用的 Provider 和本地 Runtime](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/tests/application/test_supervisor.py#L37)

| 条件 | 模型等待时的持久 Run ID | 同时刻 Supervisor 查询 | 放行模型前的取消 | 取消返回 |
| --- | --- | --- | --- | --- |
| 正常投影 | 已存在 | 有 Run ID | 1 秒窗口内返回 | `aborted` |
| 前一会话投影读取失败 | 已存在 | 无 Run ID | 同一窗口内仍在等待 | 放行模型后为 `completed` |

此结果证明了故障条件可达。真实用户触发频率尚无数据。影响是一个会话的观察故障可以妨碍同宿主另一个会话的执行控制，直接涉及本地可控性、功能和响应性。应由持有执行权的用例在启动提交成功后把确切身份交给本地工作。观察层继续独立降级。恢复、终止和跨宿主查询仍以持久事实为准。

### B · P1　Driver 消费引导消息的契约已改变，插件版本仍沿用旧值

**执行顺序。** `c26aadbc` 的父提交在 `request_model()` 返回后先调用 `turns.consume_inputs()`。只要取到引导消息，就直接开始下一轮，跳过对这次响应中 `tool_calls` 的处理。当前默认 Driver 先处理模型提出的工具批次，包括等待审批和恢复。无工具响应才评估能否结束，待处理的引导消息可以让它继续请求模型。对于活动 Run，输入受理时即可持久入队。下一次模型请求通过预算检查后，宿主按队列策略选择输入、校验策略、提交会话消息，再组装上下文。若该 Run 结束前没有下一次模型请求，仍待交付的输入留在队列，按空闲会话的启动规则处理。[默认循环](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/core/inner_loop.py#L25) · [请求上下文准备](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/runtime/service.py#L2094) · [运行时语义](../../specs/runtime.md#run-driver-与原生端口) · [空闲会话与队列](../../specs/runtime.md#排队输入)

**旧插件能做什么。** 标签 `v0.4.11` 的 SDK 导出 `RunInput`、`RunInputs`。进程内 Driver 的 `context.inputs.consume()` 和 worker 的 `run.inputs.consume` 可以让宿主按队列策略消费输入、写入会话历史，并返回带来源的消息副本。纯代码 Driver 因而能在两次服务调用之间主动取到用户临时追加的指令，全程无需请求模型。该标签的原生实现还要求先处理悬而未决的模型工具响应。这说明旧接口有自己的用途，修正默认循环的抢占顺序本身不足以决定它的去留。可用 `git show v0.4.11:docs/development/plugin-development.md` 和 `git show v0.4.11:ouro/application/runs/drivers.py` 核对原承诺与实现。

**产品取舍。** 建议在新契约中退役主动消费普通 `steer` 的接口。本地个人智能体应让用户能预期一条补充指令会进入哪次对话。若任意 Driver 都能提前取走它，同一条输入何时进入历史就取决于插件的内部执行步骤。保留旧接口的待处理工具检查可以防止插入工具请求与结果之间，却仍允许在没有模型请求时消费。插件继续决定何时请求模型、是否采用模型提出的工具和何时结束 Run。用户若要立即停止工作，走现有的取消入口。

在标签和当前工作树的内置插件、示例及 `packages/` 中，未找到对旧消费方法的直接调用。明确的问题可由工具发起问答，用户主动发起的插件操作可用命令。两者都要求有明确的交互对象，无法等价覆盖纯代码 Driver 接收任意临时指令的旧用法。若核实有外部插件依赖这一用法，应给这些用户提供留在旧版本的路径。迁移到新版本前，再用其实际工作流验证是否需要面向特定 Driver 的输入。[Driver 自主决定工具的回归](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/tests/application/test_driver_inputs.py#L286) · [插件示例](../../../examples/plugins/README.md)

**发布风险（P1）。** `c26aadbc` 移除了上述 SDK 类型、进程内入口和 worker RPC，但标签与 HEAD 都声明 Plugin API `7.0.0`、worker 协议 `4.0`。符合旧版本声明的包可以通过当前准入，直到导入、首次调用或恢复停驻 Run 时才遇到缺失的能力。外部受影响的包数未知。按仓库的版本规则，建议在包含移除的发行中提升 Plugin API 主版本及 worker 协议版本，并在安装或加载时说明版本不匹配。版本严格的包即使没有调用该接口，也须验证新契约并更新声明。具体发布和恢复条件见第 5、7 节。[当前 SDK](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/sdk/plugins/run_drivers.py) · [worker 分发](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/plugins/worker/drivers.py#L55) · [版本声明](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/plugins/manifest.py#L21) · [版本准入](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/plugins/installation/package.py#L83) · [版本规则](../../specs/plugins.md#84-api-与协议版本规则)

### C · P2　一次 Run 的资源由多个组件共同写入

`RuntimeService` 有 36 个仅限关键字的构造参数、101 个直接定义的方法。结构问题可以从一个字段看清。`RunDriverExecution.resources` 保存 Run 资源，Driver 在模型决策时换绑快照，`RuntimeService` 的启动、等待恢复、预算读取、工具协调和异常清理也直接访问这张表。它还给自己构造的 `RunStartExecution` 提供回调，启动流程又经 Runtime 的 `_start_inputs` 返回 `run_start.execute`。增加绑定条件时，维护者需同时核对普通运行、预留启动、交互恢复和裸 Runtime。[资源定义](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/runtime/resources.py#L61) · [模型决策](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/runs/execution.py#L78) · [启动接线](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/runtime/service.py#L413) · [快照恢复](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/runtime/service.py#L2529)

另一个可定位的成本是，主会话的适用分支会在 `session_mutation` 内生成 Agent 目录，沿 `catalog_snapshot → config.snapshot` 读取本地 `agents.json`。锁内必须复核会话控制、历史代次和取消事实。配置读取与它们共享了锁的持有时间。这里确认的是 I/O 所在位置，尚无该段锁耗时结论。[锁内决策](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/runs/execution.py#L96) · [目录生成](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/agents/definitions.py#L222) · [配置读取](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/config/agents.py#L58)

建议把运行资源表及其创建、替换、释放收回现有 `RunDriverExecution`，让 `RunResources` 管理单个 Run 的租约与派生工具。启动、每轮决策和恢复有不同前置条件，各自保留具名入口。会话提交仍由 Run 用例负责。针对锁内读取先测竞争与读次数，再决定是否在锁外准备不可变配置值、锁内结合最新授权完成绑定。这样直接约束管线改动的影响面和性能风险。

### D · P2　插件配置用例把整份安装状态作为写入前提

对停用或未选中版本的配置保存，调用者提供插件 ID、包 digest、预期配置修订和新值。`ConfigurationStore` 却要求应用层读整份 `PluginStateDocument`、构造整份候选文档。`commit_candidate_state` 加锁后比较整个源文档。这对向共享 Catalog 发布候选有一致性价值，也把一次独立的本地保存与全部安装操作绑定在一起。[配置用例](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/plugins/configuration.py#L34) · [整份文档比较](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/plugins/installation/store.py#L190) · [规格中的两次并发检查](../../specs/plugin-configuration.md#73-编辑冲突)

**本次实测。** 两个静态管理实例使用同一临时 home。给停用的 `configuration-playground` 保存有效配置。单独操作返回 `saved`。在提交前安排第二个实例安装无依赖关系的 `declarative-skill`，保存返回 `PluginStateConflictError`。重读确认 B 已安装、A 的修订未变。两组预览均有效且范围为 `stored`。用户代价是一次与其目标无关的重试。[配置示例](../../../examples/plugins/configuration-playground/.ouro-plugin/plugin.json) · [独立 Skill](../../../examples/plugins/declarative-skill/.ouro-plugin/plugin.json)

建议先改 `stored` 路径。由存储适配器在已有文件锁内读取最新记录，按目标 digest、预期 revision 和生效范围判定，合入这一项并保留其他记录。目标被移除、目标修订过期、选版或启停变化导致必须在线发布时，返回相应冲突或重新走发布用例。活动目录继续校验依赖闭包、名称冲突、代次交接和发布期间的变更。现行规格明确要求条件提交，收窄无关变更的拒绝范围属于可见行为改进，应单独评审和交付。

### E · P2　端口的可见范围大于调用者的任务

`core` 已经与外层分离，SDK 也有独立导入边界。应用层则允许引用插件安装、配置、存储及工具等多个外层包。`PluginService` 直接依赖 `PluginInstaller`、`PluginPackageStore`、`PluginRuntimeResource`，既能离线安装和维护，也能让活动目录换代。`LocalApplication.from_runtime` 先构造 Supervisor 和 Agent 服务，再回填 Runtime 的扩展和插件的任务、模型能力。运行时确实存在双向协作，源码导入无环仍不足以说明启动顺序和释放责任。[依赖矩阵](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/tests/architecture/test_boundaries.py#L10) · [管理依赖](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/plugins/service.py#L44) · [本地装配](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/local_application.py#L249)

存储有同样的区别。`SessionRepository` 直接声明 56 个方法，`SessionStore` 还合并目录读取。18 个 application 文件从 `core.session_ports` 导入了 `SessionStore`。这说明可见能力过宽，并不证明每个调用都做了昂贵 I/O。`RunStartReader`、`RunOwnershipStore`、`ToolCallReader` 已经展示了更合适的粒度。Files 和 SQLite 共用事实准备和记录操作，各自拥有实际事务，已有明确替换边界。[会话端口](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/core/session_ports.py#L214) · [执行所有权端口](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/runs/ownership.py#L22) · [两个后端的共享实现](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/sessions/backends/records.py#L39)

从 D 的配置保存、C 的决策点读开始，让调用者只表达要完成的操作。保留组合根的具体类型和完整存储对象，只在业务调用处收窄依赖。双后端需要共同原子写入的消息、调用状态、Run 及事件继续经同一个 `SessionCommit`。按表拆仓储、为每个方法造接口都会增加接线，也容易割裂事务。本次执行依赖矩阵文件与显式导入循环文件的测试，共 19 项通过。它们验证源码依赖，运行控制另由 A 的故障场景验证。[提交规则](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/core/session_commits.py#L59) · [显式导入检查](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/tests/architecture/test_import_cycles.py)

### 可接受的复杂度与按需改进

| 现状 | 判断与进入条件 |
| --- | --- |
| 模型和程序化 Driver 都能发工具批次 | 两种来源对消息帧和决策绑定有不同承诺，共享尝试、审批、取消和按序发布合理。`request_model_tools` 已收到 `ModelToolBatchRequest`，却拆出正文、推理、模型响应和 continuation 再传给协调器。P3，在下一次修改模型结果结构时直接传已有结果对象，让协调器完成一次转换。无需增加管线框架。[请求](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/core/tool_requests.py) · [拆参位置](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/runs/execution.py#L213) · [结果帧构造](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/application/tool_calls.py#L247) |
| 16 类原生贡献在 Manifest、SDK、宿主准备值和协议端分别有表示 | 它们分别覆盖包声明、作者 API、已校验的本机值和不可信 wire 输入。新增现有类型的插件已经能局部完成。增加一种全新的 Host 原语才承担多端契约成本。P3，只在下一种真实贡献到来时收拢重复的宿主转换，继续用显式清单。[宿主清单](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/plugins/contributions/inventory.py) · [准备结果](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/plugins/contributions/models.py#L105) |
| 锁内复核、generation gate、lease、包 digest、调用 attempt、历史代次 | 分别决定谁可以写、谁还能调用、何时回收、恢复哪份代码、哪次副作用有确定结果及哪些授权仍有效。保留这些判断，也保留两个真实信任边界各自的校验。D 的问题有具体的无关拒绝作为证据。[会话连续性](../../architecture/session-continuity.md) · [代次调用控制](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/ouro/plugins/catalog/gates.py) |
| 协议编解码、Provider 鉴权、MCP、资源与 TUI 渲染各有专用实现 | 协议格式、凭据轮换、外部进程、附件引用和终端布局都有独立变化来源。保留这些适配器及各自的集成验证。Windows TUI 尾延迟已有单独待办，当前证据不足以将其归因于 Run 绑定。[协议接入](../../specs/provider-protocols.md) · [MCP](../../specs/mcp.md) · [响应性跟踪](../roadmap.md#tui-产品化增强) |

## 3. 重构原则

1. **先指定事实的所有者。** 会话存储回答“已经发生什么”，本地执行者回答“这项工作现在由谁控制”，订阅回答“用户已经看到哪里”。命令在提交成功后取得确切结果，观察者可以断开并按游标追赶。
2. **按承诺的寿命绑定。** 排队输入保留来源和目标。活动 Run 的普通引导在下一次模型请求准备上下文时交付。审批答复与取消分别作用于对应的等待或执行。新模型决策取得当前能力。响应带出的工具使用该决策的绑定，实际执行前复核当下授权。长期等待保存完成该操作所需的身份和检查点，释放进程资源。
3. **由使用方定义最小调用。** 直接函数适合一次操作。两种真正可替换的实现使用已有端口或策略。比如默认循环与插件 Driver 共享原生执行操作，插件管理界面只提交目标配置草稿。每个新接口都应能指出消失的调用步骤、隔离的变化和具体接线位置。
4. **在决定处校验。** 编辑时的预检帮助用户修正草稿，写入时的修订校验保护并发修改，调用时的授权保护副作用。相同目的、相同数据且仍在同一信任边界内的重复工作可以合并。比较范围由业务依赖确定。
5. **用一条纵向用例迁移。** 一次提交既能从正常入口走通，也能独立回退。新增适配的同时移走旧分支。目录改名、类数下降、删行数都不单独作为放行条件。

## 4. 目标架构

目标仍是一个本地宿主。图中的箭头表示运行时数据流。取消所需的身份随持久提交交给本地工作，观察者另从会话事实追赶进度。

```mermaid
flowchart LR
    H["CLI、TUI、嵌入宿主"] -->|提交或取消| S["本地工作与调度"]
    H -->|直接运行| R["Run 执行用例"]
    S -->|执行| R
    R -->|原子提交| F[("会话事实")]
    R -->|提交后交付 Run 身份| S
    R -->|调用| C["模型、工具与插件能力"]
    R -.->|提交通知| O["会话观察"]
    F -->|按游标提供事实| O
    O -->|活动与正文增量| H
```

现有模块可以逐个承担这些职责。

| 模块与已有落点 | 拥有的决策与状态 | 对外提供的能力 |
| --- | --- | --- |
| 会话事实与领域规则，`core` 的 Session、Run、Harness、ToolCall | 历史代次、合法状态转换、调用身份与结果、原子提交前提 | 纯转换及有限的提交请求。Files、SQLite 在本机事务中加载事实、执行同一决定并发布 |
| 输入与运行用例，`application/inputs`、`application/runs` | 受理、执行权交接、启动、暂停与恢复、终态结算 | 向 Host 返回输入回执、Run 结果或业务失败。向本地调度工作交付已提交的 Run 身份 |
| 单次决策与工具，`RunDriverExecution`、`RunResources`、`RunModelRequests`、`ToolCallCoordinator` | 本次可用能力、请求预算与工具选择、调用尝试、撤销和有序反馈 | 默认与扩展 Driver 都能请求模型、选择工具行动。模型请求用例负责在组装上下文前交付引导消息。进程内资源由执行用例统一释放 |
| 调度与观察，`RuntimeSupervisor`、`application/observations` | 调度拥有 FIFO、执行槽及本地工作。观察拥有游标、增量流、投影及订阅寿命 | 提交、等待、中止与独立的观察入口。Host 仍可使用现有门面 |
| 扩展宿主，`application/plugins`、`plugins`、公开 `sdk` | 管理用例决定安装意图与配置范围，插件宿主拥有候选、发布目录、调用资格和资源退役 | 对运行只暴露 `RuntimeExtensions` 所需能力，对插件提供有版本的领域操作 |
| 本地组合与适配，`local_application`、`local_configuration` 等 | 实现选择、启动依赖、完整关闭顺序。Host 负责参数与展示，适配器负责磁盘、HTTP、stdio 等具体 I/O | 全功能、裸 Runtime 和离线管理沿各自入口装配必要依赖。Agent、自动任务复用原生 Session/Run，各自保留派遣和领取规则 |

**源码依赖与运行时调用要分别检查。** CLI/TUI 指向应用用例，应用指向领域记录与所需端口。双后端、Provider、扩展实现依赖相应契约，具体实例在本地组合根选择。运行时模型请求可以经过绑定调用插件 Provider。插件再调用原生模型或工具时使用受调用作用域约束的 SDK/worker 端口。应用和 SDK 均无需反向导入具体 worker 客户端。先治理 C、D 涉及的实际引用，待最后一个消费者移走再收紧模块级 allowlist。[运行所需扩展能力](../../../ouro/application/runtime/extensions.py) · [原生端口](../../../ouro/plugins/native_ports.py) · [本地组合](../../../ouro/local_application.py)

### 插件作者与宿主维护者各自需要理解什么

- **增加插件。** 作者以 Manifest 声明所需贡献、依赖和权限。从现有 Tool、Skill、Provider、Driver 或服务契约选择能力。声明式资源由宿主准备，进程内 Python factory 在独立代次模块名下加载，worker 经 stdio 握手并转换为宿主贡献。已有贡献类型的第三方插件应可以只交付自身包。内置业务插件另有随产品发行的登记，两条路径沿用同一套贡献与权限规则。[插件指南](../../development/plugin-development.md) · [声明式示例](../../../examples/plugins/declarative-skill/.ouro-plugin/plugin.json) · [进程内命令示例](../../../examples/plugins/inprocess-command/inprocess_command_plugin.py)
- **改变激活状态。** 安装意图持久化在本地。候选准备成功后在既有生命周期协调下切换可用目录、控制调用资格、按代次交接服务与退役资源。保留启动时局部降级与显式变更事务各自的失败语义。旧 Driver 恢复检查它自身和相关依赖，普通新决策使用当前目录。进程内插件运行在用户信任的 Python 环境，worker 提供进程和故障隔离，两者的 OS 权限由本机账户决定。[加载与隔离规格](../../specs/plugins.md#7-runtime) · [目录租约](../../../ouro/plugins/catalog/snapshot.py) · [代次回收](../../../ouro/plugins/lifecycle/runtime.py)
- **改变宿主原语。** 先用插件作者能观察的输入、结果、错误、取消和恢复定义契约。传输映射由进程内与 worker 适配器承担，发布时校验真实旧消费者与新宿主的组合。新增内部阶段通常只改变执行用例。只有插件确实需要决定或观察该阶段时才扩展公开 API。沿用现有贡献清单、显式装配和直接调用，接线成本随实际扩展点增长。[SDK](../../../ouro/sdk/plugins/v8.py) · [贡献登记](../../../ouro/plugins/contributions/inventory.py) · [worker 适配](../../../ouro/plugins/worker/adapters.py)

## 5. 迁移与回退

阶段 1 与 2 均可从阶段 0 独立开始，分别解决 A 和 B。阶段 3 在运行控制与公开 Driver 语义确定后推进。阶段 4 的离线保存切片可独立交付。阶段 5 由下一项真实需求触发。

| 阶段与优先级 | 可独立交付的工作 | 退出条件与回退 |
| --- | --- | --- |
| 0 · 固定双基线 | 固定实施时的 HEAD、发布标签、依赖锁、解释器与独立临时 home。从标签的既有测试保留进程内和 worker 各一个主动消费输入的调用方，留存已停驻 Run 的副本。复用现有回归和基准，记录可见输出与持久事实。 | 在旧宿主上复现旧消费者的实际行为，在 HEAD 上复现请求边界的交付顺序。将预期修复和有意退役的公开能力分别记入差分基线。 |
| 1 · P1 交接控制身份 | 在原生启动提交成功与恢复执行的边界把 Run ID、历史代次和执行已开始的信号交给对应本地工作。复用工作的完成与取消状态，覆盖先取消后识别、预留工作以及提交失败。观察投递仍对慢消费者限流并保留补读。 | 活动投影失败或停用后，仍能从正常入口终止受控执行，其他会话可继续。先单独交付修复。回退执行交接这一片即可恢复原有接线，磁盘格式相同。 |
| 2 · P1 按新版本退役 Driver 主动消费接口 | 同步更新 Plugin API 主版本、版本化 SDK 入口、worker 协议、随仓插件清单、示例和开发指南。在发行说明列明被移除的方法、纯代码 Driver 失去的用法，以及仍可使用的定向问答与命令。按兼容组合验证包的版本范围、worker 精确协议和实际加载。 | 新宿主在执行前拒绝声明不兼容的包，已适配的进程内和 worker 插件能正常使用其余操作。升级前用原宿主、原插件与依赖完成受影响的停驻 Run，或由用户显式中止。在等价的会话副本演练回退到完整旧组合，核对检查点、待交付输入与工具执行次数。 |
| 3 · P2 收回 Run 决策资源 | 先迁移普通模型与其工具，再迁移程序化调用、预留与停驻恢复，最后移走 Runtime 外部对资源字典的直接写入。复用现有 Driver 和单调用尝试处理。保留 `RuntimeService.run`、Supervisor 回执、`LocalApplication.from_runtime` 和裸 Runtime 的正常入口。 | 同一用例在有插件、无插件、主/子会话下保持身份与权限。等待、异常、关闭释放原有锁与租约。每个入口切换后删除被取代的维护分支，回退粒度与入口一致。 |
| 4 · P2 缩小离线配置事务 | 先在 `ConfigurationStore` 边界表达“保存该包的此项配置修订”，把读最新记录、核对目标和写入留在原有文件事务。沿用既有原子写、审计和在线发布。之后按同一调用链缩小 `PluginService` 对安装和生命周期间内部状态的访问。 | A 的配置与无关 B 的安装都持久可见，竞争同一修订仍拒绝，选版/启停使提交范围变化时不误写。拒绝时没有假成功的审计或代次发布。回退调用接线与用例即可，原注册表布局可由旧程序重开。 |
| 5 · P3 随功能变更削薄接口 | 下次修改工具结果字段时直接复用已有请求对象。新 Host 复用已有用例和投影。出现一种现有贡献无法表达的真实原语时，才修改它的清单、协议及对应消费者。 | 用该真实改动检查第 7 节的影响面。如果只增加了转发对象或要求无关模块同步改单，终止该抽取，保留原实现。 |

所有切片沿用现有会话布局版本 47、SQLite schema 31 和插件注册表格式。遇到确实需要改变磁盘格式的需求，独立进入既有升级流程，验证备份、向前迁移和旧版本可读范围。切片对照使用独立 home 或相同初始数据的副本，涉及工具、模型、插件服务的外部副作用只执行一条实际路径。[布局版本](../../../ouro/sessions/layout.py) · [SQLite 版本](../../../ouro/sessions/backends/sqlite/store.py) · [数据升级契约](../../specs/data-upgrade.md)

## 6. 七项产品约束如何落实

| 产品约束 | 设计决定 | 验证方式 |
| --- | --- | --- |
| 本地优先的个人智能体 | 会话、配置、注册表、恢复事实继续由当前 home 持有。外部模型和 MCP 经配置调用。 | 临时 home 用 Faux 完成提交、重开和继续。两个宿主打开同一 home 验证执行权和撤销。 |
| 灵活、稳定、强大的插件 | 保留声明式、进程内、worker 及现有贡献种类，单独承诺作者 API、wire 协议与持久执行身份。 | 进程内与真实 stdio worker 都验证成功、拒绝、取消和恢复。新旧版本按声明准入，已退役的能力有明确版本边界。增加普通第三方插件时核心改动为 0。 |
| 核心轻量，边界清晰 | 执行控制直接交接，观察按订阅工作。事务、调度、决策资源各有一个所有者。 | 同一业务请求不增加提交、全历史读取、目录构建或常驻任务，查询可以从持久事实恢复。 |
| 可长期演进维护 | 以发布标签保护外部消费者，以 HEAD 保护当前实现。公共协议变更有独立决策。 | 用发布标签插件搭配候选宿主，用两个原生后端重开同一停驻场景，按真实变更记录触及模块。 |
| 原语直观易懂 | 沿用“提交输入、启动 Run、请求模型、调用工具、批准/回答、继续、取消、观察”。明确回执、Run 状态和订阅游标分别代表什么。 | 仅阅读用例及其直接契约，就能定位启动提交、权限裁决、副作用开始和终态结算。Host 不需要拼装内部先后顺序。 |
| 已有功能、性能保持 | 以 HEAD 保护请求顺序、回执时机、持久格式、可见消息和实际调用次数。旧标签另作公开插件契约基线。将缺陷修复和新主版本主动退役的能力列为预期差异。 | 兼容组合逐项差分，验证升级拒绝、旧 Run 收尾和回退。其余功能与工作量保持原标准，热路径同机交替比较尾延迟，详见下节。 |
| 控制工程与防御成本 | 沿用现有协议、作用域和事务。优先删除重复的状态写入、转换和与目标无关的冲突。 | 每次抽取需要指出哪个调用者少知道了什么、哪个旧分支可以删除，以及如何单独回退。没有现实消费者的抽取止于方案。 |

## 7. 验收标准与待确认项

### 本次已取得的基线

在 Windows 11 build 26300、CPython 3.14.6 上运行现有工具批次基准。每个“后端 × 来源 × 场景”预热 1 次、计入 3 次，共 8 组、24 个计入样本，使用独立临时 home。计时区间为接受批次至结果帧落盘。表中时间为 `batch_ms` 中位数，提交是该区间内基准记录的逻辑提交数。点读列依次记录 `load_tool_call / load_tool_call_state / load_tool_outcome` 三个方法的调用次数。[基准实现](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/dev/benchmarks/tool_call_pipeline.py#L79)

| 场景 | Files 模型 / Driver（ms） | SQLite 模型 / Driver（ms） | 每次逻辑提交 | 每次点读 |
| --- | ---: | ---: | ---: | --- |
| 单工具直接完成 | 76.17 / 66.99 | 12.61 / 13.22 | 5 | 3 / 4 / 1 |
| 单工具问答后恢复 | 159.51 / 135.51 | 53.28 / 57.96 | 9 | 7 / 9 / 2 |

这组计数在全部计入样本中一致。每组的三个耗时样本用于重放和量级参考。已执行 19 项架构检查和第 2 节的两个受控对照，并核对发布标签的 SDK 与 RPC 源码。另对 HEAD 运行了 4 个现有引导消息与 Driver 回归用例，参数化后 13 项通过，覆盖消息在模型或工具执行时到达、审批重启、预算暂停后交付，以及插件 Driver 自行放弃工具提案。插件迁移、整套回归及跨版本性能的实测结果见“任务状态”。[默认循环与预算回归](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/tests/application/test_queued_input_modes.py#L286) · [插件 Driver 回归](https://github.com/djsaber/OURO/blob/9ecdba11c56db1ba9058c8cf7f87c255e58ecf3b/tests/application/test_driver_inputs.py#L216)

### 分阶段放行条件

| 验收对象 | 可判定的条件与入口 |
| --- | --- |
| 运行身份与取消 | 在模型阻塞且已提交 Run 的情况下，让一次无关投影失败或让观察者退出。取消应在模型仍被阻塞时返回，目标 Run 持久为 `aborted`，执行权释放。相邻会话不受影响。再覆盖启动提交前取消、旧历史回答与跨进程中止。用事件或状态同步，不把本次 1 秒观察窗口设成产品 SLA。[监督测试](../../../tests/application/test_supervisor.py) · [所有权](../../../tests/application/test_run_ownership.py) |
| 引导消息与工具顺序 | 让输入在模型响应返回前或工具执行时到达。默认 Driver 保留原工具批次的审批、执行和结果，下一次可执行的模型请求按队列配置取得合格输入，同一条引导只进入会话历史一次。在等待审批时重启宿主并批准继续，会话消息依次为初始用户消息、助手的工具请求、工具结果、用户引导、助手答复，已批准的工具实际调用一次。若自定义 Driver 结束当前 Run，尚未交付的输入仍可在空闲会话按规则启动后续 Run。预算暂停不提前提交引导，普通引导不触发取消。[队列回归](../../../tests/application/test_queued_input_modes.py) · [审批与重启回归](../../../tests/application/test_driver_inputs.py) · [空闲会话规则](../../specs/runtime.md#排队输入) |
| 插件版本与恢复 | 旧进程内插件和旧 worker 在原宿主可调用旧契约。只声明旧 API 或旧 worker 协议的包在新宿主执行前收到相应的版本错误。已适配的插件在新宿主正常加载、请求模型、使用工具及恢复。用 Files/SQLite 的等价停驻副本核对兼容组合按原身份继续，不兼容组合可诊断且不替换 Driver 重跑。升级与停用后，旧回调不能取得新执行资格，在途资源按原约定收尾。[Driver 加载回归](../../../tests/application/test_driver_contract_loading.py) · [SDK 回归](../../../tests/plugins/test_run_driver_sdk.py) · [目录绑定](../../../tests/plugins/test_catalog_bindings.py) |
| 核心行为与数据 | 比较 CLI 打印/JSON 与退出码、TUI 回执/事件顺序、重试幂等、回滚历史代次、预算与用量、子 Agent 交付、任务恢复、附件与压缩。忽略非契约性的随机 ID/时间值，严格核对其引用关系、canonical 消息顺序、attempt 次数、迟到结果归属。未知副作用自动重放次数为 0。覆盖已有数据、磁盘失败、半途取消和跨宿主竞争。[运行规格](../../specs/runtime.md) · [工具回归](../../../tests/application/test_tool_call_batches.py) · [终态提交](../../../tests/application/test_run_terminal_commits.py) · [恢复夹具](../../../tests/upgrade/fixtures/README.md) |
| 变更影响面 | 同类型的第三方工具或命令只改插件包。替换 Provider 线协议实现只涉及对应适配与必要装配。改变活动投影只涉及观察与展示。改变模型决策内部绑定时 SDK、worker wire 和存储格式改动均为 0。一项规则在两个入口生效时只修改一处权威实现。真实跨契约变化在评审中列出所改的语义。 |
| 热路径与资源 | 对相关切片，在同机、相同依赖/配置/数据下交替运行基线和候选，分开冷启动与稳态。工具用 4/12 调用串并行、停驻恢复。会话用空闲前台、后台受理、4,096 条历史重开与观察追赶。插件用 0/10/100 个启动、稳态命令和反复启停。比较提交/点读、实际 handler 次数、并发峰值、首个可见输出、延迟分布及结束后的 worker/代次/句柄。相同语义的额外 I/O、重复副作用或残留资源阻断相应切片。先用基线对基线的重复测量确定耗时波动范围，记录后再交替测试候选。比较配对耗时与分位数，重复出现超出该范围的退化即退回，样本不足以区分则保留待验收。[工具与插件基准](../../../dev/benchmarks/README.md) · [会话重开](../../../dev/benchmarks/runtime_history.py) · [资源回收](../../../dev/benchmarks/plugin_lifecycle.py) |
| 终端与持续集成 | 沿用项目目标，1 ms ticker 的循环延迟 P99 ≤ 16 ms、最大值 ≤ 32 ms，按键至 Composer 更新 P95 ≤ 50 ms。现有路线图已记录 Windows headless 最大值超标及 SQLite P99 超标样本，实施时同时报告绝对目标和相对基线。只有对应平台与真实终端的检查通过才能宣布该体验达标。集成交付执行贡献指南的完整测试、静态检查和安装门禁。[性能规格](../../specs/performance.md) · [现存差距](../roadmap.md#tui-产品化增强) · [交付门禁](../../../CONTRIBUTING.md) |

### 已定契约与发布前待确认项

1. **外部插件的迁移范围。** 新契约为 API 8.0.0、worker 5.0。发版前需盘点是否有纯代码或服务型 Driver 用旧接口接收临时指令、哪些已安装包只声明旧版本、是否有绑定这些包且仍在等待的 Run。这决定升级说明、受影响用户的迁移窗口和旧环境的保留时间。
2. **插件配置的冲突语义。** 停用包的配置写入以目标包、预期修订与当前生效范围为条件，允许其他包独立变更。在线发布仍按完整候选注册表判断冲突。
3. **嵌入宿主使用面。** 仓库可核实 CLI、TUI、裸 Runtime 与本地组合根。外部项目是否直接构造 `RuntimeService`、使用哪些可选参数，需查实际集成。本次保留这些构造与运行入口。
4. **性能验收环境。** 确认实际使用的 Windows/POSIX 终端、典型插件数量与长会话规模。优先用现有离线负载判断本地成本，真实模型账户仅用于协议集成。稳定时延、跨平台分布和外部插件使用率均不能从本次本机样本推算。
